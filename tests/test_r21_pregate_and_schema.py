"""R21 S1 tests: migration 010, config flags, deterministic pre-gate, batching, GC hooks."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from daemon.config import AdvisorConfig
from daemon.db import Database
from daemon.loop_gc import LoopGC
from daemon.loop_policy import evaluate_batch_readiness
from daemon.loop_verifier import run_deterministic_pre_gate


R21_FLAGS = (
    "r21_pre_gate_enabled",
    "r21_batching_enabled",
    "r21_compact_output_enabled",
    "r21_shadow_measure_only",
    "r21_input_slim_enabled",
    "r21_pull_files_enabled",
    "r21_ledger_enabled",
    "r21_phase_session_rotate_enabled",
)


def test_r21_migration_schema_and_config_defaults(tmp_path: Path) -> None:
    db = Database(tmp_path / "advisor.sqlite3")
    try:
        assert db.schema_version == 15
        tables = {
            row["name"]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for name in (
            "loop_state_ledgers",
            "loop_context_archives",
            "loop_review_pulls",
            "loop_repo_map_cache",
        ):
            assert name in tables, f"missing table {name}"
        phase_cols = {
            row["name"]
            for row in db._conn.execute("PRAGMA table_info(loop_phases)").fetchall()
        }
        for col in (
            "batch_group_id",
            "review_round",
            "pre_gate_status",
            "active_review_slot_hash",
            "sealed_summary",
            "needs_session_rotate",
        ):
            assert col in phase_cols, f"missing loop_phases column {col}"
        idx_names = {
            row["name"]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_lca_phase_kind" in idx_names
        assert "idx_lrp_task_round" in idx_names
        pull_uniques = [
            row
            for row in db._conn.execute("PRAGMA index_list(loop_review_pulls)").fetchall()
            if int(row["unique"]) == 1
        ]
        assert pull_uniques, "loop_review_pulls should have UNIQUE(gate_task_id, request_key)"
    finally:
        db.close()

    cfg = AdvisorConfig(allowed_workspaces=[str(tmp_path)])
    for flag in R21_FLAGS:
        assert getattr(cfg, flag) is False, f"{flag} must default False"

    example = json.loads(
        (Path(__file__).resolve().parents[1] / "config.example.json").read_text(encoding="utf-8")
    )
    for flag in R21_FLAGS:
        assert example.get(flag) is False, f"config.example.json missing false flag {flag}"


def _make_pre_gate_workspace(root: Path) -> None:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / "daemon").mkdir(exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "ui").mkdir(exist_ok=True)
    (root / "daemon" / "foo.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    (root / "tests" / "test_foo.py").write_text("def test_foo():\n    assert True\n", encoding="utf-8")
    (root / "ui" / "app.js").write_text("export function app() { return 1; }\n", encoding="utf-8")
    (root / "ui" / "app.test.mjs").write_text("// js test\n", encoding="utf-8")
    (root / "ui" / "types.ts").write_text("export const x: number = 1;\n", encoding="utf-8")
    (root / "tsconfig.json").write_text("{}", encoding="utf-8")


def test_r21_deterministic_pre_gate_runs_tools_and_fails_closed(tmp_path: Path) -> None:
    _make_pre_gate_workspace(tmp_path)
    changed = [
        "daemon/foo.py",
        "tests/test_foo.py",
        "ui/app.js",
        "ui/app.test.mjs",
        "ui/types.ts",
    ]
    calls: list[list[str]] = []

    def fake_runner(argv: list[str], cwd: str, timeout: int) -> dict:
        calls.append(list(argv))
        return {"exit_code": 0, "stdout": "ok", "stderr": "", "timed_out": False}

    def tool_lookup(name: str) -> str | None:
        return f"tool-{name}"

    ok_result = run_deterministic_pre_gate(
        tmp_path, changed, runner=fake_runner, tool_lookup=tool_lookup
    )
    assert ok_result["ok"] is True
    assert ok_result["status"] == "PASS"
    assert ok_result["reason_code"] is None
    names = {c["name"] for c in ok_result["checks"]}
    for expected in (
        "git_diff_check",
        "ruff",
        "mypy",
        "eslint",
        "tsc",
        "related_pytest",
        "related_node_test",
    ):
        assert expected in names, f"missing pre-gate check {expected}"
    joined = [" ".join(call) for call in calls]
    assert any("diff --check" in cmd for cmd in joined)
    assert any("pytest" in cmd and "tests/test_foo.py" in cmd for cmd in joined)
    assert any("--test" in cmd and "ui/app.test.mjs" in cmd for cmd in joined)

    # Missing tools are marked skipped_tool_missing and do not fail the gate.
    missing = run_deterministic_pre_gate(
        tmp_path, changed, runner=fake_runner, tool_lookup=lambda _name: None
    )
    assert missing["ok"] is True
    by_name = {c["name"]: c for c in missing["checks"]}
    assert by_name["ruff"]["status"] == "skipped_tool_missing"
    assert by_name["mypy"]["status"] == "skipped_tool_missing"
    assert by_name["eslint"]["status"] == "skipped_tool_missing"
    assert by_name["tsc"]["status"] == "skipped_tool_missing"

    # Any failing tool returns PRE_GATE_FAILED without consuming Gemini.
    def failing_runner(argv: list[str], cwd: str, timeout: int) -> dict:
        if argv and "ruff" in Path(str(argv[0])).name.lower():
            return {"exit_code": 1, "stdout": "", "stderr": "F401 unused import", "timed_out": False}
        return {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False}

    failed = run_deterministic_pre_gate(
        tmp_path, changed, runner=failing_runner, tool_lookup=tool_lookup
    )
    assert failed["ok"] is False
    assert failed["status"] == "PRE_GATE_FAILED"
    assert failed["reason_code"] == "PRE_GATE_FAILED"
    assert "ruff" in failed["failed_checks"]


def test_r21_batch_readiness_high_risk_semantic_and_forced_thresholds() -> None:
    high = evaluate_batch_readiness(
        {}, ["daemon/migrations/010_x.sql"], diff_lines=1
    )
    assert high.ready is True
    assert high.reason_code == "BATCH_HIGH_RISK_IMMEDIATE"
    assert high.high_risk_files == ("daemon/migrations/010_x.sql",)

    code_only = evaluate_batch_readiness({}, ["daemon/feature.py"], diff_lines=10)
    assert code_only.ready is False
    assert code_only.reason_code == "BATCH_WAITING_TESTS"

    semantic = evaluate_batch_readiness(
        {}, ["daemon/feature.py", "tests/test_feature.py"], diff_lines=20
    )
    assert semantic.ready is True
    assert semantic.reason_code == "BATCH_SEMANTIC_READY"
    assert semantic.source_files == ("daemon/feature.py",)
    assert semantic.test_files == ("tests/test_feature.py",)

    docs = evaluate_batch_readiness({}, ["README.md"], diff_lines=20)
    assert docs.ready is True
    assert docs.reason_code == "BATCH_NON_CODE_READY"

    forced_files = evaluate_batch_readiness(
        {}, [f"pkg/m{i}.py" for i in range(6)], diff_lines=10
    )
    assert forced_files.ready is True
    assert forced_files.reason_code == "BATCH_FORCE_THRESHOLD"
    assert forced_files.forced_threshold is True

    forced_lines = evaluate_batch_readiness({}, ["pkg/m.py"], diff_lines=250)
    assert forced_lines.ready is True
    assert forced_lines.reason_code == "BATCH_FORCE_THRESHOLD"

    waived = evaluate_batch_readiness(
        {"tests_not_applicable": True}, ["pkg/m.py"], diff_lines=10
    )
    assert waived.ready is True
    assert waived.reason_code == "BATCH_TESTS_WAIVED"


def test_r21_gc_collects_expired_excess_context_archives_and_source_wiring(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    rows = [
        {"archive_id": f"arc{i}", "loop_run_id": "loop1", "phase_id": "p1", "created_at": old, "byte_size": 10, "content_path_or_blob": "blob:abc"}
        for i in range(4)
    ]
    rows.append(
        {
            "archive_id": "arc-recent",
            "loop_run_id": "loop1",
            "phase_id": "p2",
            "created_at": now.isoformat().replace("+00:00", "Z"),
            "byte_size": 5,
            "content_path_or_blob": "blob:def",
        }
    )

    class _FakeStore:
        def _fetchall(self, sql: str, params=()):
            return rows

    gc = object.__new__(LoopGC)
    gc.store = _FakeStore()
    gc.shadow_root = tmp_path / "shadow"
    gc.shadow_root.mkdir(parents=True, exist_ok=True)
    skipped: dict[str, int] = {}
    candidates = gc._collect_context_archive_candidates(
        cutoff=now - timedelta(days=14), keep=3, skipped=skipped
    )
    assert len(candidates) == 1
    assert candidates[0]["kind"] == "context_archive"
    assert candidates[0]["id"] == "arc3"
    assert skipped.get("context_archive_kept", 0) == 4

    root = Path(__file__).resolve().parents[1]
    orch = (root / "daemon" / "loop_orchestrator.py").read_text(encoding="utf-8")
    gc_src = (root / "daemon" / "loop_gc.py").read_text(encoding="utf-8")
    for marker in (
        "PRE_GATE_FAILED",
        "BATCH_NOT_READY",
        "evaluate_batch_readiness",
        "need_files_contract",
        "r21_slim_stats",
        "loop_context_archives",
        "needs_session_rotate",
        "seal_phase_summary",
    ):
        assert marker in orch, f"orchestrator missing {marker}"
    assert "context_archive" in gc_src
    assert "deep_loop_gc_dry_run_default" in gc_src
