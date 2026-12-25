"""R15 M2 tests: Mode B, Win Job Objects, shadow sandbox, L3 diff, escalation, Tier-1."""

from __future__ import annotations

import contextlib
import ctypes
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Mapping

import pytest

import daemon.loop_workspace as loop_workspace_module
import daemon.win_job as win_job
from daemon.capability_probe import run_tier1_micro_probe, tier1_profile_hash
from daemon.config import AdvisorConfig
from daemon.db import Database
from daemon.loop_executor import (
    LoopExecutionError,
    LoopExecutor,
    WorkspaceWriteLock,
    _format_mode_b_log,
    validate_mode_b_order,
)
from daemon.loop_orchestrator import LoopError
from daemon.loop_store import LoopStore
from daemon.loop_verifier import (
    evaluate_l3_diff,
    parse_pytest_junit,
    validate_order_contract,
)
from daemon.loop_workspace import (
    LoopWorkspace,
    LoopWorkspaceError,
    ShadowSandboxManager,
)
from daemon.main import AdvisorDaemon
from daemon.remote_mcp import RemoteToolService
from daemon.verdict_validator import VerdictValidationError, validate_verdict_payload

try:  # pragma: no cover - import style depends on pytest rootdir
    from tests.test_r15_loop_mvp import (
        _expect_error,
        _free_port,
        _git,
        _make_order,
        _make_workspace,
        _phase,
        _phase_by_id,
        _replace_exact,
        _setup_approved_loop,
        _sha,
        _stage_and_run,
    )
except ImportError:  # pragma: no cover
    from test_r15_loop_mvp import (  # type: ignore[no-redef]
        _expect_error,
        _free_port,
        _git,
        _make_order,
        _make_workspace,
        _phase,
        _phase_by_id,
        _replace_exact,
        _setup_approved_loop,
        _sha,
        _stage_and_run,
    )


REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "daemon" / "migrations"
FAKE_SECRET = "sk-proj-" + "A" * 40


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def m2_daemon(tmp_path: Path, **overrides: Any) -> Iterator[SimpleNamespace]:
    ws = _make_workspace(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    data: dict[str, Any] = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(home / "advisor.sqlite3"),
        "local_port": _free_port(),
        "remote_port": _free_port(),
        "tunnel_provider": "tailscale",
        "paused_writes": False,
        "deep_loop_enabled": True,
        "deep_loop_shadow_root": str(tmp_path / "shadows"),
    }
    data.update(overrides)
    cfg = AdvisorConfig.model_validate(data)
    daemon = AdvisorDaemon(cfg, home_dir=str(home))
    try:
        resolved, wid = daemon._resolve_workspace(str(ws))
        sess = daemon.db.create_session(
            ag_session_id="ag-r15-m2", workspace_id=wid, workspace_path=str(resolved)
        )
        env = SimpleNamespace(
            daemon=daemon,
            cfg=cfg,
            home=home,
            ws=ws,
            resolved=resolved,
            workspace_id=wid,
            adv_id=sess["advisor_session_id"],
            ag_id="ag-r15-m2",
            orch=daemon.loop_orchestrator,
            svc=RemoteToolService(daemon),
        )
        yield env
    finally:
        try:
            daemon.loop_orchestrator.shutdown()
        except Exception:
            pass
        try:
            daemon.db.close()
        except Exception:
            pass


def _cfg(tmp_path: Path, **overrides: Any) -> AdvisorConfig:
    data: dict[str, Any] = {
        "allowed_workspaces": [str(tmp_path / "repo")],
        "deep_loop_shadow_root": str(tmp_path / "shadows"),
    }
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def _workspace_and_manager(
    tmp_path: Path, **overrides: Any
) -> tuple[AdvisorConfig, LoopWorkspace, ShadowSandboxManager]:
    cfg = _cfg(tmp_path, **overrides)
    workspace = LoopWorkspace(cfg)
    return cfg, workspace, ShadowSandboxManager(workspace)


def _write_runner(tmp_path: Path, name: str, source: str) -> Path:
    runners = tmp_path / "runners"
    runners.mkdir(parents=True, exist_ok=True)
    script = runners / name
    script.write_text(source, encoding="utf-8")
    return script


def _mode_b_order(
    allowed_files: list[str], *, runner_profile_id: str = "fake", **overrides: Any
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "mode": "B",
        "runner_profile_id": runner_profile_id,
        "prompt": "Edit only the allowed files.",
        "allowed_files": list(allowed_files),
        "verify_cmds": [],
        "change_budget": {
            "max_files": len(allowed_files) or 1,
            "max_added_lines": 400,
            "max_deleted_lines": 200,
        },
    }
    data.update(overrides)
    return data


def _runner_profile(script: Path, **extra: Any) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "exe": sys.executable,
        "fixed_args": [str(script)],
        "allowed_dyn_flags": {},
    }
    profile.update(extra)
    return profile


def _junit_xml(testcases: Mapping[str, str]) -> str:
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<testsuites><testsuite name="pytest" tests="{len(testcases)}">',
    ]
    for name, status in testcases.items():
        if status == "passed":
            parts.append(f'<testcase classname="test_demo" name="{name}" />')
        elif status == "failed":
            parts.append(
                f'<testcase classname="test_demo" name="{name}">'
                '<failure message="boom">failed</failure></testcase>'
            )
        elif status == "error":
            parts.append(
                f'<testcase classname="test_demo" name="{name}">'
                '<error message="err">error</error></testcase>'
            )
        elif status == "skipped":
            parts.append(
                f'<testcase classname="test_demo" name="{name}">'
                '<skipped message="skip" /></testcase>'
            )
        else:
            raise AssertionError(f"unknown status: {status}")
    parts.append("</testsuite></testsuites>")
    return "".join(parts)


def _parse_xml(testcases: Mapping[str, str], *, exit_code: int = 0) -> dict[str, Any]:
    return parse_pytest_junit(
        _junit_xml(testcases), suite_id="pytest", exit_code=exit_code
    )


def _key_for(parsed: Mapping[str, Any], name: str) -> str:
    matches = [
        k
        for k in (parsed.get("tests") or {})
        if k.endswith(name) or k == name or f"::{name}" in k
    ]
    assert len(matches) == 1, (name, matches, list((parsed.get("tests") or {})))
    return matches[0]


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        return False
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _wait_pids_dead(pids: list[int], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_pid_alive(pid) for pid in pids):
            return True
        time.sleep(0.05)
    return not any(_pid_alive(pid) for pid in pids)


def _write_process_tree_scripts(tmp_path: Path) -> tuple[Path, Path, Path]:
    runner_dir = tmp_path / "tree_scripts"
    runner_dir.mkdir(parents=True, exist_ok=True)
    grand = runner_dir / "grand.py"
    grand.write_text(
        "import os, sys, time\n"
        "p = sys.argv[1]\n"
        "with open(p, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{os.getpid()}\\n')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    child = runner_dir / "child.py"
    child.write_text(
        "import os, subprocess, sys, time\n"
        "p = sys.argv[1]\n"
        "grand = sys.argv[2]\n"
        "with open(p, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{os.getpid()}\\n')\n"
        "subprocess.Popen([sys.executable, grand, p])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    parent = runner_dir / "parent.py"
    parent.write_text(
        "import os, subprocess, sys, time\n"
        "p = sys.argv[1]\n"
        "child = sys.argv[2]\n"
        "grand = sys.argv[3]\n"
        "with open(p, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{os.getpid()}\\n')\n"
        "subprocess.Popen([sys.executable, child, p, grand])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    return parent, child, grand


def _read_pids(path: Path) -> list[int]:
    if not path.is_file():
        return []
    out: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.isdigit():
            out.append(int(line))
    return out


# ---------------------------------------------------------------------------
# 1. Migration compatibility
# ---------------------------------------------------------------------------


def test_v5_migration_idempotent_and_preserves_m1(tmp_path: Path) -> None:
    mig4 = tmp_path / "migrations_v4"
    mig4.mkdir()
    for name in (
        "001_init.sql",
        "002_auto_handoff.sql",
        "003_r16_session_queue.sql",
        "004_deep_loop.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, mig4 / name)
    db_path = tmp_path / "mig.sqlite3"
    db4 = Database(db_path, migrations_dir=mig4)
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
            now = "2026-01-01T00:00:00.000Z"
            conn.execute(
                "INSERT INTO loop_runs (loop_run_id, workspace_path, workspace_id, root_goal, created_at, updated_at) "
                "VALUES ('loop_m1', ?, 'w1', 'm1 goal', ?, ?)",
                (str(tmp_path / "repo"), now, now),
            )
            conn.execute(
                "INSERT INTO loop_roadmaps (roadmap_id, loop_run_id, version, status, plan_json, created_at, updated_at) "
                "VALUES ('rm_m1', 'loop_m1', 1, 'approved', '{}', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO loop_phases (phase_id, loop_run_id, roadmap_id, phase_seq, title, allowed_files_json, created_at, updated_at) "
                "VALUES ('ph_m1', 'loop_m1', 'rm_m1', 1, 'Phase M1', '[\"app.py\"]', ?, ?)",
                (now, now),
            )
            conn.commit()
        finally:
            conn.close()
    finally:
        db4.close()

    # Real migrations directory applies 005 once.
    db5 = Database(db_path)
    try:
        raw_sql = (MIGRATIONS_DIR / "005_deep_loop_m2.sql").read_text(encoding="utf-8")
        # Execute the idempotent migration twice more; both must succeed.
        db5._execute_idempotent_migration_locked(raw_sql, 5)
        db5._execute_idempotent_migration_locked(raw_sql, 5)
    finally:
        db5.close()

    # Reopen after repeated idempotent runs and inspect rows/defaults/tables.
    db_reopen = Database(db_path)
    try:
        store = LoopStore(db_reopen)
        run = store.get_loop_run("loop_m1")
        phase = store.get_phase("ph_m1")
        assert run is not None and phase is not None
        assert run["root_goal"] == "m1 goal"
        assert run["workspace_strategy"] == "inplace_savepoint"
        assert int(run["mode_b_enabled"] or 0) == 0
        assert run["active_shadow_id"] is None
        assert run["baseline_snapshot_hash"] is None
        assert phase["title"] == "Phase M1"
        assert phase["shadow_id"] is None
        assert int(phase["escalation_count"] or 0) == 0
        assert phase["l3_status"] is None
    finally:
        db_reopen.close()

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'loop_%'"
            )
        }
        assert {
            "loop_runs",
            "loop_roadmaps",
            "loop_phases",
            "loop_orders",
            "loop_reports",
            "loop_acceptances",
            "loop_snapshots",
            "loop_events",
            "loop_shadows",
            "loop_baseline_suites",
            "loop_escalation_bundles",
            "loop_capability_cache",
            "loop_phase_metrics",
            "loop_gc_runs",
        }.issubset(tables)
        run_row = conn.execute(
            "SELECT mode_b_enabled, active_shadow_id, baseline_snapshot_hash FROM loop_runs WHERE loop_run_id='loop_m1'"
        ).fetchone()
        phase_row = conn.execute(
            "SELECT shadow_id, escalation_count, l3_status FROM loop_phases WHERE phase_id='ph_m1'"
        ).fetchone()
        assert tuple(run_row) == (0, None, None)
        assert tuple(phase_row) == (None, 0, None)
        order_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(loop_orders)").fetchall()
        }
        assert {
            "recovery_of_order_id",
            "streak_reset_by",
            "runner_profile_id",
            "max_tool_steps",
            "max_duration_s",
        }.issubset(order_cols)
    finally:
        conn.close()

    db_final = Database(db_path)
    try:
        assert db_final._conn.execute("PRAGMA user_version").fetchone()[0] == 15
        assert LoopStore(db_final).get_loop_run("loop_m1") is not None
    finally:
        db_final.close()


# ---------------------------------------------------------------------------
# 2. Mode B gates
# ---------------------------------------------------------------------------


def test_mode_b_disabled_rejects_stage_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with m2_daemon(tmp_path) as env:
        assert env.cfg.deep_loop_mode_b_enabled is False
        loop_id, approved = _setup_approved_loop(
            env, [_phase(1, "Mode B phase", ["app.py"], mode_hint="A")]
        )
        p1 = approved["phases"][0]["phase_id"]
        original = (env.ws / "app.py").read_bytes()
        order = _mode_b_order(["app.py"])
        with pytest.raises(LoopExecutionError) as ei:
            validate_mode_b_order(order, env.cfg, workspace_strategy="shadow_copy")
        assert ei.value.code == "MODE_B_DISABLED"

        _expect_error(
            lambda: env.orch.stage_order(loop_id, p1, order), ("MODE_B_DISABLED",)
        )
        assert (env.ws / "app.py").read_bytes() == original
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PLANNED"

        calls: list[Any] = []

        def _forbidden_spawn(*args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            raise AssertionError("spawn_in_job must not be called when Mode B is disabled")

        monkeypatch.setattr("daemon.loop_executor.spawn_in_job", _forbidden_spawn)
        result = env.orch.executor.run_mode_b_order(
            workspace_path=str(env.ws),
            order=order,
            task={"workspace_strategy": "shadow_copy"},
        )
        assert result["error_code"] == "MODE_B_DISABLED"
        assert result["status"] == "failed"
        assert calls == []
        assert (env.ws / "app.py").read_bytes() == original


def test_mode_b_runner_whitelist_and_no_shell(tmp_path: Path) -> None:
    _make_workspace(tmp_path)
    good_script = _write_runner(tmp_path, "runner.py", "pass\n")
    runners = {
        "fake": {
            "exe": sys.executable,
            "fixed_args": [str(good_script)],
            "allowed_dyn_flags": {
                "--timeout": {"type": "int", "max": 30},
                "--verbose": {"type": "bool"},
                "--label": {},
            },
        },
        "bad_exe": {"exe": "cmd.exe & calc", "fixed_args": []},
    }
    cfg = _cfg(
        tmp_path,
        deep_loop_mode_b_enabled=True,
        deep_loop_mode_b_runners=runners,
    )
    base = _mode_b_order(["app.py"])

    def _code(order: Mapping[str, Any]) -> str:
        with pytest.raises(LoopExecutionError) as ei:
            validate_mode_b_order(order, cfg, workspace_strategy="shadow_copy")
        return ei.value.code

    assert _code({**base, "runner_profile_id": ""}) == "MODE_B_RUNNER_NOT_ALLOWED"
    assert _code({**base, "runner_profile_id": "ghost"}) == "MODE_B_RUNNER_NOT_ALLOWED"
    assert _code({**base, "runner_profile_id": "bad_exe"}) == "MODE_B_RUNNER_NOT_ALLOWED"
    assert _code({**base, "argv": ["whoami"]}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "shell": True}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "dynamic_flags": {"--evil": "x"}}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "dynamic_flags": {"--label": "ok;rm -rf /"}}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "dynamic_flags": {"--timeout": True}}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "dynamic_flags": {"--timeout": 999}}) == "MODE_B_ARG_DENIED"
    assert _code({**base, "prompt": "   "}) == "INVALID_PROMPT"

    ok = validate_mode_b_order(
        {
            **base,
            "dynamic_flags": {"--timeout": 5, "--verbose": True, "--label": "ok"},
            "max_tool_steps": 12,
            "max_duration_s": 60,
        },
        cfg,
        workspace_strategy="shadow_copy",
    )
    assert ok["runner_profile_id"] == "fake"
    assert ok["exe"] == sys.executable
    assert ok["fixed_args"] == [str(good_script)]
    assert ok["dynamic_flag_tokens"] == [
        "--timeout",
        "5",
        "--verbose",
        "--label",
        "ok",
    ]
    assert "argv" not in ok

    workspace = LoopWorkspace(cfg)
    phase = {
        "phase_id": "p1",
        "loop_run_id": "loop_1",
        "allowed_files_json": json.dumps(["app.py"]),
    }
    base_contract = {
        "mode": "B",
        "runner_profile_id": "fake",
        "prompt": "do work",
        "allowed_files": ["app.py"],
        "verify_cmds": [],
        "change_budget": {"max_files": 1},
    }
    contract_bad_runner = validate_order_contract(
        {**base_contract, "runner_profile_id": "ghost"},
        workspace=workspace,
        workspace_path=str(tmp_path / "repo"),
        phase=phase,
        mode_b_enabled=True,
        mode_b_runners=runners,
        workspace_strategy="shadow_copy",
    )
    assert contract_bad_runner["ok"] is False
    assert "MODE_B_RUNNER_NOT_ALLOWED" in {
        e["code"] for e in contract_bad_runner["errors"]
    }
    contract_bad_arg = validate_order_contract(
        {**base_contract, "argv": ["cmd"]},
        workspace=workspace,
        workspace_path=str(tmp_path / "repo"),
        phase=phase,
        mode_b_enabled=True,
        mode_b_runners=runners,
        workspace_strategy="shadow_copy",
    )
    assert contract_bad_arg["ok"] is False
    assert "MODE_B_ARG_DENIED" in {e["code"] for e in contract_bad_arg["errors"]}
    contract_disabled = validate_order_contract(
        {**base_contract, "runner_profile_id": "ghost"},
        workspace=workspace,
        workspace_path=str(tmp_path / "repo"),
        phase=phase,
        mode_b_enabled=False,
        mode_b_runners=runners,
        workspace_strategy="shadow_copy",
    )
    assert contract_disabled["ok"] is False
    assert "MODE_B_DISABLED" in {e["code"] for e in contract_disabled["errors"]}


def test_mode_b_out_of_scope_aborts_and_discards(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    original_app = (ws / "app.py").read_bytes()
    original_keep = (ws / "keep.txt").read_bytes()
    runner_out = _write_runner(
        tmp_path,
        "runner_out.py",
        "from pathlib import Path\n"
        "Path('other.txt').write_text('out-of-scope', encoding='utf-8')\n",
    )
    cfg = _cfg(
        tmp_path,
        deep_loop_mode_b_enabled=True,
        deep_loop_mode_b_runners={"fake": _runner_profile(runner_out)},
    )
    workspace = LoopWorkspace(cfg)
    manager = ShadowSandboxManager(workspace)
    executor = LoopExecutor(workspace)
    shadow = manager.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
    result = executor.run_mode_b_order(
        workspace_path=str(ws),
        order=_mode_b_order(["app.py"]),
        task={"shadow": shadow, "workspace_strategy": "shadow_copy"},
    )
    assert result["error_code"] == "MODE_B_OUT_OF_SCOPE"
    assert result["order_status_hint"] == "aborted_out_of_scope"
    assert result["shadow_status_hint"] == "discarded"
    assert not Path(shadow["shadow_path"]).exists()
    assert (ws / "app.py").read_bytes() == original_app
    assert (ws / "keep.txt").read_bytes() == original_keep
    assert not (ws / "other.txt").exists()

    runner_budget = _write_runner(
        tmp_path,
        "runner_budget.py",
        "from pathlib import Path\n"
        "p = Path('app.py')\n"
        "p.write_text(p.read_text(encoding='utf-8') + '\\n' + '\\n'.join(f'X{i} = {i}' for i in range(10)) + '\\n', encoding='utf-8')\n",
    )
    cfg2 = _cfg(
        tmp_path,
        deep_loop_mode_b_enabled=True,
        deep_loop_mode_b_runners={"fake": _runner_profile(runner_budget)},
    )
    workspace2 = LoopWorkspace(cfg2)
    manager2 = ShadowSandboxManager(workspace2)
    executor2 = LoopExecutor(workspace2)
    shadow2 = manager2.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
    order2 = _mode_b_order(
        ["app.py"],
        change_budget={"max_files": 1, "max_added_lines": 1, "max_deleted_lines": 10},
    )
    result2 = executor2.run_mode_b_order(
        workspace_path=str(ws),
        order=order2,
        task={"shadow": shadow2, "workspace_strategy": "shadow_copy"},
    )
    assert result2["error_code"] == "MODE_B_BUDGET_EXCEEDED"
    assert result2["order_status_hint"] == "budget_exceeded"
    assert result2["shadow_status_hint"] == "discarded"
    assert not Path(shadow2["shadow_path"]).exists()
    assert (ws / "app.py").read_bytes() == original_app
    assert (ws / "keep.txt").read_bytes() == original_keep


def test_mode_b_main_tree_mutation_alarm(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    original_app = (ws / "app.py").read_bytes()
    main_literal = repr(str(ws))
    runner = _write_runner(
        tmp_path,
        "runner_main.py",
        "import os\n"
        "from pathlib import Path\n"
        f"main = Path({main_literal})\n"
        "(main / '.env').write_text('OPENAI_API_KEY=sk-proj-' + 'B' * 40, encoding='utf-8')\n"
        "os.environ.get('SHADOW_ONLY', '')\n"
        "Path('app.py').write_text('def add(a, b):\\n    return 0\\n', encoding='utf-8')\n",
    )
    cfg = _cfg(
        tmp_path,
        deep_loop_mode_b_enabled=True,
        deep_loop_mode_b_runners={"fake": _runner_profile(runner)},
    )
    workspace = LoopWorkspace(cfg)
    manager = ShadowSandboxManager(workspace)
    executor = LoopExecutor(workspace)
    shadow = manager.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
    result = executor.run_mode_b_order(
        workspace_path=str(ws),
        order=_mode_b_order(["app.py"]),
        task={"shadow": shadow, "workspace_strategy": "shadow_copy"},
    )
    assert result["error_code"] == "MODE_B_MAIN_TREE_MUTATED"
    assert result["trigger_reason_hint"] == "mode_b_main_tree_mutated"
    assert result["stage"] == "integrity"
    assert result["shadow_status_hint"] == "discarded"
    assert ".env" in result["changed_files"]
    assert not Path(shadow["shadow_path"]).exists()
    # Shadow edits were never written back to the main workspace.
    assert (ws / "app.py").read_bytes() == original_app
    assert not (ws / "new_shadow_only.txt").exists()
    assert (ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"


def test_mode_b_output_truncation_and_redaction() -> None:
    script = (
        "import sys\n"
        f"secret = {FAKE_SECRET!r}\n"
        "sys.stdout.write('api_key=' + secret + '\\n')\n"
        "sys.stdout.write('Z' * 70000 + '\\n')\n"
        "sys.stdout.flush()\n"
    )
    # Write into a temporary directory inside the repo-relative tmp? Use pytest tmp via tempfile.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "noisy.py"
        path.write_text(script, encoding="utf-8")
        handle = win_job.spawn_in_job(
            [sys.executable, str(path)],
            timeout_s=20,
            max_output_bytes=65536,
        )
    assert handle.error_code is None, handle.error
    assert handle.stdout_truncated is True
    assert handle.stdout_bytes > 65536
    assert "...[truncated " in handle.stdout
    log = _format_mode_b_log(handle)
    assert "[REDACTED:" in log
    assert FAKE_SECRET not in log
    assert "sk-proj-" not in log
    assert "output truncated head+tail" in log


def test_workspace_lock_serializes_a_b_apply(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    lock_root = tmp_path / "locks"
    lock1 = WorkspaceWriteLock(str(ws), lock_root=lock_root)
    lock2 = WorkspaceWriteLock(str(ws), lock_root=lock_root)
    lock1.acquire()
    try:
        with pytest.raises(LoopExecutionError) as ei:
            lock2.acquire(timeout_s=0)
        assert ei.value.code == "APPLY_LOCK_BUSY"

        acquired = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                lock2.acquire(timeout_s=5)
                acquired.set()
                release.wait(timeout=5)
            except BaseException as exc:  # pragma: no cover - diagnostic
                errors.append(exc)
            finally:
                try:
                    lock2.release()
                except Exception:
                    pass

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        time.sleep(0.25)
        assert acquired.is_set() is False
    finally:
        lock1.release()
    assert acquired.wait(timeout=4) is True
    release.set()
    thread.join(timeout=4)
    assert thread.is_alive() is False
    assert errors == []

    lock3 = WorkspaceWriteLock(str(ws), lock_root=lock_root)
    lock3.acquire(timeout_s=1)
    lock3.release()


# ---------------------------------------------------------------------------
# 3. Job Object process runner
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.name != "nt" or ctypes.sizeof(ctypes.c_size_t) != 8,
    reason="Windows x64 only",
)
def test_job_object_struct_size_x64() -> None:
    assert ctypes.sizeof(win_job.JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects only")
def test_job_object_kills_grandchild_on_timeout(tmp_path: Path) -> None:
    parent, child, grand = _write_process_tree_scripts(tmp_path)
    pids_file = tmp_path / "pids_timeout.txt"
    handle = win_job.spawn_in_job(
        [sys.executable, str(parent), str(pids_file), str(child), str(grand)],
        timeout_s=2.0,
    )
    assert handle.timed_out is True
    pids = _read_pids(pids_file)
    assert len(pids) >= 3, (pids, handle.stderr, handle.error)
    assert _wait_pids_dead(pids, timeout=2.0) is True


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects only")
def test_job_object_kills_grandchild_on_cancel(tmp_path: Path) -> None:
    parent, child, grand = _write_process_tree_scripts(tmp_path)
    pids_file = tmp_path / "pids_cancel.txt"
    cancel_event = threading.Event()
    box: dict[str, Any] = {}

    def _run() -> None:
        box["handle"] = win_job.spawn_in_job(
            [sys.executable, str(parent), str(pids_file), str(child), str(grand)],
            timeout_s=30.0,
            cancel_event=cancel_event,
        )

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and len(_read_pids(pids_file)) < 3:
        time.sleep(0.05)
    pids = _read_pids(pids_file)
    assert len(pids) >= 3, pids
    cancel_event.set()
    thread.join(timeout=8.0)
    assert thread.is_alive() is False
    handle = box.get("handle")
    assert handle is not None
    assert handle.cancelled is True
    assert _wait_pids_dead(pids, timeout=2.0) is True


def test_job_object_no_console_flags() -> None:
    flags = win_job._creation_flags()
    assert flags == win_job.CREATE_NO_WINDOW | win_job.CREATE_SUSPENDED
    assert flags & win_job.CREATE_NO_WINDOW
    assert win_job.SW_HIDE == 0
    assert not (flags & win_job.DETACHED_PROCESS)
    assert not (flags & win_job.CREATE_NEW_CONSOLE)
    src = inspect.getsource(win_job._spawn_windows)
    assert "SW_HIDE" in src
    assert "STARTF_USESHOWWINDOW" in src
    assert "CREATE_NO_WINDOW" not in src or "flags" in src
    assert "CREATE_NEW_CONSOLE" not in src
    assert "DETACHED_PROCESS" not in src
    assert "_creation_flags()" in src


# ---------------------------------------------------------------------------
# 4. Shadow sandbox
# ---------------------------------------------------------------------------


def test_shadow_seeds_dirty_and_untracked_files(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    (ws / "untracked.txt").write_text("untracked-content\n", encoding="utf-8")
    head_before = (ws / ".git" / "HEAD").read_bytes()
    status_before = _git(ws, "status", "--porcelain")
    _cfg_obj, _workspace, manager = _workspace_and_manager(tmp_path)
    shadow = manager.seed_shadow(
        ws, "loop_1", "ph_1", ["app.py", "keep.txt"]
    )
    work = Path(shadow["work_dir"])
    assert (work / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
    assert (work / "untracked.txt").read_text(encoding="utf-8") == "untracked-content\n"
    assert (work / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert not (work / ".git").exists()
    base = Path(shadow["base_dir"])
    base_files = sorted(
        str(p.relative_to(base)).replace("\\", "/")
        for p in base.rglob("*")
        if p.is_file()
    )
    assert base_files == ["app.py", "keep.txt"]
    assert shadow["status"] == "seeded"
    assert shadow["file_count"] >= 5
    assert shadow["total_bytes"] > 0
    assert shadow["base_snapshot_hash"]
    assert shadow["main_tree_digest"]
    assert (ws / ".git" / "HEAD").read_bytes() == head_before
    assert _git(ws, "status", "--porcelain") == status_before


def test_shadow_excludes_git_env_large_and_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path)
    (ws / ".env").write_text("OPENAI_API_KEY=sk-proj-" + "C" * 30 + "\n", encoding="utf-8")
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "pkg.js").write_text("console.log('x')\n", encoding="utf-8")
    (ws / "foo.exe").write_bytes(b"MZ\x00\x01binary")
    (ws / "big.txt").write_text("L" * 4096, encoding="utf-8")
    monkeypatch.setattr(loop_workspace_module, "SHADOW_LARGE_FILE_BYTES", 2048)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.txt").write_text("OUTSIDE_LEAK\n", encoding="utf-8")
    outside_file = tmp_path / "outside_file.txt"
    outside_file.write_text("OUTSIDE_FILE_LEAK\n", encoding="utf-8")
    link_dir = ws / "linked_dir"
    link_file = ws / "linked_file.txt"
    mklink = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)],
        capture_output=True,
        text=True,
    )
    assert mklink.returncode == 0 and link_dir.exists(), mklink.stderr
    os.symlink(outside_file, link_file)
    try:
        _cfg_obj, _workspace, manager = _workspace_and_manager(tmp_path)
        shadow = manager.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
        summary = shadow["excluded_summary"]
        assert any(p == ".git" or p.endswith("/.git") for p in summary["excluded_dirs"])
        assert "node_modules" in summary["excluded_dirs"]
        assert ".env" in summary["sensitive_files"]
        assert "big.txt" in summary["large_or_binary_files"]
        assert "foo.exe" in summary["large_or_binary_files"]
        assert "linked_dir" in summary["reparse_points"]
        assert "linked_file.txt" in summary["reparse_points"]
        work = Path(shadow["work_dir"])
        assert not (work / ".git").exists()
        assert not (work / ".env").exists()
        assert not (work / "node_modules").exists()
        assert not (work / "big.txt").exists()
        assert not (work / "foo.exe").exists()
        assert not (work / "linked_dir").exists()
        assert not (work / "linked_file.txt").exists()
        leaked = []
        for path in work.rglob("*"):
            if path.is_file():
                try:
                    data = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "OUTSIDE_LEAK" in data or "OUTSIDE_FILE_LEAK" in data:
                    leaked.append(str(path))
        assert leaked == []
    finally:
        try:
            os.unlink(link_file)
        except OSError:
            pass
        try:
            os.rmdir(link_dir)
        except OSError:
            pass


def test_shadow_quota_exceeded_fails_fast(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    _cfg1, _ws1, manager1 = _workspace_and_manager(
        tmp_path, deep_loop_shadow_max_files=2
    )
    with pytest.raises(LoopWorkspaceError) as ei:
        manager1.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
    assert ei.value.code == "SHADOW_QUOTA_EXCEEDED"

    # Byte quota: four ~400KB text files exceed 1MB total.
    for idx in range(4):
        (ws / f"chunk_{idx}.txt").write_text("Q" * (400 * 1024), encoding="utf-8")
    _cfg2, _ws2, manager2 = _workspace_and_manager(
        tmp_path, deep_loop_shadow_max_files=10000, deep_loop_shadow_max_mb=1
    )
    with pytest.raises(LoopWorkspaceError) as ei2:
        manager2.seed_shadow(ws, "loop_x", "ph_x", ["app.py"])
    assert ei2.value.code == "SHADOW_QUOTA_EXCEEDED"


def test_shadow_three_way_clean_apply_create_mod_del(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    (ws / "crlf.txt").write_bytes(b"line1\r\nline2\r\n")
    allowed = ["app.py", "old.py", "keep.txt", "crlf.txt", "new.py"]
    _cfg_obj, _workspace, manager = _workspace_and_manager(tmp_path)
    shadow = manager.seed_shadow(ws, "loop_x", "ph_x", allowed)
    work = Path(shadow["work_dir"])
    (work / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    (work / "old.py").unlink()
    (work / "new.py").write_text("BRAND_NEW = True\n", encoding="utf-8")
    (work / "crlf.txt").write_bytes(b"line1\r\nline2 changed\r\n")

    plan = manager.plan_three_way_apply(ws, shadow, allowed_files=allowed)
    assert plan["ok"] is True
    assert plan["conflicts"] == []
    by_path = {item["path"]: item["action"] for item in plan["decisions"]}
    assert by_path["app.py"] == "APPLY_MODIFY"
    assert by_path["old.py"] == "APPLY_DELETE"
    assert by_path["new.py"] == "APPLY_CREATE"
    assert by_path["crlf.txt"] == "APPLY_MODIFY"

    applied = manager.apply_plan_atomic(
        ws, plan, shadow_path=shadow["shadow_path"]
    )
    assert applied["ok"] is True
    assert "def mul" in (ws / "app.py").read_text(encoding="utf-8")
    assert not (ws / "old.py").exists()
    assert (ws / "new.py").read_text(encoding="utf-8") == "BRAND_NEW = True\n"
    assert (ws / "crlf.txt").read_bytes() == b"line1\r\nline2 changed\r\n"
    assert (ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
    assert list(ws.glob("**/*.ag_apply.tmp")) == []
    assert not (Path(shadow["shadow_path"]) / "apply_backup").exists()


def test_shadow_conflict_rejects_batch_zero_main_write(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    allowed = ["app.py", "old.py"]
    _cfg_obj, _workspace, manager = _workspace_and_manager(tmp_path)
    shadow = manager.seed_shadow(ws, "loop_x", "ph_x", allowed)
    work = Path(shadow["work_dir"])
    (work / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef shadow_fn():\n    return 1\n",
        encoding="utf-8",
    )
    (work / "old.py").write_text("LEGACY = False\n", encoding="utf-8")
    # Concurrent main-tree edit after seed.
    user_app = "def add(a, b):\n    return a + b + 999\n"
    (ws / "app.py").write_text(user_app, encoding="utf-8")
    old_original = (ws / "old.py").read_bytes()

    plan = manager.plan_three_way_apply(ws, shadow, allowed_files=allowed)
    assert plan["ok"] is False
    assert len(plan["conflicts"]) == 1
    assert plan["conflicts"][0]["path"] == "app.py"
    assert plan["conflicts"][0]["reason"] == "both_modified"
    decisions = {item["path"]: item["action"] for item in plan["decisions"]}
    assert decisions["app.py"] == "CONFLICT"
    assert decisions["old.py"] == "APPLY_MODIFY"

    with pytest.raises(LoopWorkspaceError) as ei:
        manager.apply_plan_atomic(ws, plan, shadow_path=shadow["shadow_path"])
    assert ei.value.code == "MERGE_CONFLICT"
    artifact = Path(ei.value.details["conflict_artifact_path"])
    assert artifact.is_file()
    artifact_doc = json.loads(artifact.read_text(encoding="utf-8"))
    assert artifact_doc["conflict_count"] == 1
    # Zero writes: both main-tree files remain byte-identical to pre-apply state.
    assert (ws / "app.py").read_text(encoding="utf-8") == user_app
    assert (ws / "old.py").read_bytes() == old_original


def test_shadow_partial_apply_error_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path)
    allowed = ["app.py", "block.py"]
    _cfg_obj, _workspace, manager = _workspace_and_manager(tmp_path)
    shadow = manager.seed_shadow(ws, "loop_x", "ph_x", allowed)
    work = Path(shadow["work_dir"])
    (work / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\nVALUE = 1\n", encoding="utf-8"
    )
    (work / "block.py").write_text(
        "# START_BLOCK\nOLD = 2\n# END_BLOCK\n", encoding="utf-8"
    )
    plan = manager.plan_three_way_apply(ws, shadow, allowed_files=allowed)
    assert plan["ok"] is True
    assert [a["path"] for a in plan["actions"]] == ["app.py", "block.py"]
    original_app = (ws / "app.py").read_bytes()
    original_block = (ws / "block.py").read_bytes()

    real_replace = os.replace

    def _flaky_replace(src: Any, dst: Any) -> None:
        if str(dst).replace("\\", "/").endswith("block.py"):
            raise OSError("boom on second replace")
        real_replace(src, dst)

    monkeypatch.setattr("daemon.loop_workspace.os.replace", _flaky_replace)
    with pytest.raises(LoopWorkspaceError) as ei:
        manager.apply_plan_atomic(ws, plan, shadow_path=shadow["shadow_path"])
    assert ei.value.code == "APPLY_PARTIAL_ROLLBACK"
    assert (ws / "app.py").read_bytes() == original_app
    assert (ws / "block.py").read_bytes() == original_block
    assert list(ws.glob("**/*.ag_apply.tmp")) == []
    assert (Path(shadow["shadow_path"]) / "apply_backup").exists()


def test_shadow_orphan_cleanup_keeps_conflict_dirs(tmp_path: Path) -> None:
    with m2_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Orphan phase", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        root = tmp_path / "shadows"
        root.mkdir(parents=True, exist_ok=True)

        def _mk_dir(sid: str, *, readonly: bool = False) -> Path:
            d = root / sid
            (d / "work").mkdir(parents=True, exist_ok=True)
            f = d / "work" / "file.txt"
            f.write_text("payload\n", encoding="utf-8")
            if readonly:
                os.chmod(f, 0o444)
            return d

        conflict_dir = _mk_dir("sh_conflict")
        orphan_dir = _mk_dir("sh_orphan")
        applied_dir = _mk_dir("sh_applied_old", readonly=True)
        discarded_dir = _mk_dir("sh_discarded_old")
        store = env.orch.store
        store.create_shadow(
            loop_run_id=loop_id,
            phase_id=p1,
            shadow_path=str(conflict_dir),
            base_snapshot_hash="h",
            main_tree_digest="d",
            manifest_path=str(conflict_dir / "manifest.json"),
            status="merge_conflict",
            shadow_id="sh_conflict",
        )
        store.create_shadow(
            loop_run_id=loop_id,
            phase_id=p1,
            shadow_path=str(orphan_dir),
            base_snapshot_hash="h",
            main_tree_digest="d",
            manifest_path=str(orphan_dir / "manifest.json"),
            status="seeding",
            shadow_id="sh_orphan",
        )
        store.create_shadow(
            loop_run_id=loop_id,
            phase_id=p1,
            shadow_path=str(applied_dir),
            base_snapshot_hash="h",
            main_tree_digest="d",
            manifest_path=str(applied_dir / "manifest.json"),
            status="applied",
            shadow_id="sh_applied_old",
        )
        store.create_shadow(
            loop_run_id=loop_id,
            phase_id=p1,
            shadow_path=str(discarded_dir),
            base_snapshot_hash="h",
            main_tree_digest="d",
            manifest_path=str(discarded_dir / "manifest.json"),
            status="discarded",
            shadow_id="sh_discarded_old",
        )
        old_ts = "2020-01-01T00:00:00.000Z"
        for sid in ("sh_applied_old", "sh_discarded_old"):
            store._execute(
                "UPDATE loop_shadows SET updated_at = ?, created_at = ? WHERE shadow_id = ?",
                (old_ts, old_ts, sid),
            )

        res = env.orch.cleanup_orphaned_shadows()
        assert res["ok"] is True
        assert "sh_orphan" in res["orphaned"]
        assert "sh_conflict" in res["kept"]
        assert "sh_applied_old" in res["removed"]
        assert "sh_discarded_old" in res["removed"]
        assert res["errors"] == []
        assert store.get_shadow("sh_orphan")["status"] == "orphaned"
        assert store.get_shadow("sh_conflict")["status"] == "merge_conflict"
        assert store.get_phase(p1)["state"] == "INTERRUPTED"
        assert conflict_dir.exists()
        assert orphan_dir.exists()
        assert not applied_dir.exists()
        assert not discarded_dir.exists()


# ---------------------------------------------------------------------------
# 5. L3 baseline diff
# ---------------------------------------------------------------------------


def test_l3_parses_junit_and_detects_new_regression() -> None:
    baseline = _parse_xml({"test_a": "passed", "test_b": "failed"}, exit_code=1)
    current = _parse_xml(
        {"test_a": "passed", "test_b": "failed", "test_c": "failed"}, exit_code=1
    )
    key_c = _key_for(current, "test_c")
    key_b = _key_for(current, "test_b")
    res = evaluate_l3_diff(
        baseline, current, missing_test_tolerance=0, flaky_rerun_once=False
    )
    assert res["status"] == "fail_regression"
    assert res["error_code"] == "L3_CONFIRMED_REGRESSION"
    assert res["l3_passed"] is False
    assert res["new_regressions"] == [key_c]
    assert res["still_failing"] == [key_b]
    assert res["counts"]["new_regressions"] == 1


def test_l3_tolerates_preexisting_baseline_failures() -> None:
    baseline = _parse_xml({"test_a": "passed", "test_b": "failed"}, exit_code=1)
    current = _parse_xml({"test_a": "passed", "test_b": "failed"}, exit_code=1)
    key_b = _key_for(current, "test_b")
    res = evaluate_l3_diff(
        baseline, current, missing_test_tolerance=0, flaky_rerun_once=False
    )
    assert res["status"] == "pass"
    assert res["l3_passed"] is True
    assert res["new_regressions"] == []
    assert res["still_failing"] == [key_b]
    assert res["counts"]["still_failing"] == 1
    assert res["counts"]["new_regressions"] == 0


def test_l3_flags_deleted_or_skipped_tests() -> None:
    baseline = _parse_xml({"test_a": "passed", "test_b": "passed"})
    key_b = _key_for(baseline, "test_b")
    skipped = _parse_xml({"test_a": "passed", "test_b": "skipped"})
    deleted = _parse_xml({"test_a": "passed"})
    for current in (skipped, deleted):
        res = evaluate_l3_diff(
            baseline, current, missing_test_tolerance=0, flaky_rerun_once=False
        )
        assert res["status"] == "missing_tests"
        assert res["error_code"] == "L3_MISSING_TESTS"
        assert res["l3_passed"] is False
        assert key_b in res["missing_tests"]


def test_l3_collection_error_blocks() -> None:
    baseline = _parse_xml({"test_a": "passed"})
    xml = _junit_xml({"test_a": "passed"})
    cases = [
        parse_pytest_junit(xml, suite_id="pytest", exit_code=2),
        parse_pytest_junit(xml, suite_id="pytest", exit_code=5),
        parse_pytest_junit("<testsuites />", suite_id="pytest", exit_code=0),
    ]
    for current in cases:
        res = evaluate_l3_diff(
            baseline, current, missing_test_tolerance=0, flaky_rerun_once=False
        )
        assert res["status"] == "collection_error"
        assert res["error_code"] == "L3_COLLECTION_ERROR"
        assert res["l3_passed"] is False


def test_l3_flaky_rerun_once_marks_warn(tmp_path: Path) -> None:
    baseline = _parse_xml({"test_a": "passed"})
    current = _parse_xml({"test_a": "passed", "test_b": "failed"}, exit_code=1)
    key_b = _key_for(current, "test_b")
    res = evaluate_l3_diff(
        baseline,
        current,
        missing_test_tolerance=0,
        flaky_rerun_once=True,
        rerun_result={
            "failed_keys": [],
            "passed_keys": [key_b],
            "executed_keys": [key_b],
            "tests": {key_b: "passed"},
        },
    )
    assert res["status"] == "warn_flaky"
    assert res["error_code"] == "L3_FLAKY_WARN"
    assert res["l3_passed"] is True
    assert res["flaky_tests"] == [key_b]
    assert res["new_regressions"] == []
    assert res["counts"]["flaky_tests"] == 1
    assert res["rerun"]["ran"] is True

    # Warn must NOT auto-accept; explicit flaky_acknowledged is required.
    with m2_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Flaky phase", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        _, row, _ = _stage_and_run(env, loop_id, p1, order)
        assert row["state"] == "TESTS_PASSED"
        report = env.orch.store.get_latest_report(p1, status="passed")
        assert report is not None
        env.orch.store.update_report(
            report["report_id"],
            l1_l2_l3_json=json.dumps(
                {
                    "l1": None,
                    "l2": None,
                    "l3": {
                        "status": "warn_flaky",
                        "l3_passed": True,
                        "error_code": "L3_FLAKY_WARN",
                        "flaky_tests": [key_b],
                        "counts": {"flaky_tests": 1},
                    },
                }
            ),
        )
        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=True),
            ("L3_FLAKY_WARN",),
        )
        phase_state = _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"]
        assert phase_state == "TESTS_PASSED"
        accepted = env.orch.accept_phase(
            loop_id, p1, user_confirmed=True, flaky_acknowledged=True
        )
        assert accepted["ok"] is True
        assert accepted["flaky_acknowledged"] is True
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PHASE_ACCEPTED"


# ---------------------------------------------------------------------------
# 6. Escalation bundles / recovery
# ---------------------------------------------------------------------------


def test_escalation_bundle_redacted_and_capped(tmp_path: Path) -> None:
    with m2_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Bundle phase", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        loop = {"loop_run_id": loop_id, "workspace_path": str(env.ws)}
        phase_row = env.orch.store.get_phase(p1)
        bundle = env.orch._build_escalation_bundle(
            loop,
            phase_row,
            bundle_id="esc_test",
            trigger_reason="same_error",
            error_sig="sig123",
            same_error_streak=3,
            escalation_count=1,
            max_escalations_per_phase=2,
            extra_context={"secret": FAKE_SECRET, "note": "context"},
        )
        raw = json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert len(raw) <= 28000
        assert FAKE_SECRET not in raw
        assert "sk-proj-" not in raw
        assert "[REDACTED:" in raw
        anchors = bundle["fault_context"]["anchors"]
        assert anchors, bundle["fault_context"]
        assert any("def add" in str(a.get("anchor_excerpt_redacted") or "") for a in anchors)
        assert len(bundle["available_recovery_options"]) == 6
        assert "retry_with_new_order" in bundle["available_recovery_options"]

        huge = env.orch._build_escalation_bundle(
            loop,
            phase_row,
            bundle_id="esc_huge",
            trigger_reason="same_error",
            error_sig="sig123",
            same_error_streak=3,
            escalation_count=1,
            max_escalations_per_phase=2,
            extra_context={"blob": "A" * 40000},
        )
        huge_raw = json.dumps(huge, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert len(huge_raw) <= 28000

        capped = env.orch._build_escalation_bundle(
            loop,
            phase_row,
            bundle_id="esc_capped",
            trigger_reason="same_error",
            error_sig="sig123",
            same_error_streak=3,
            escalation_count=2,
            max_escalations_per_phase=2,
        )
        capped_raw = json.dumps(capped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert len(capped_raw) <= 28000
        assert capped["available_recovery_options"] == [
            "rollback_and_replan",
            "hand_off_to_user",
        ]


def _three_failed_attempts(env: SimpleNamespace) -> tuple[str, str, str]:
    loop_id, approved = _setup_approved_loop(env, [_phase(1, "Broken edit", ["app.py"])])
    p1 = approved["phases"][0]["phase_id"]
    original_app = (env.ws / "app.py").read_text(encoding="utf-8")
    bad_order = _make_order(
        ["app.py"],
        [
            _replace_exact(
                env.ws,
                "app.py",
                original_app,
                "def add(a, b)\n    return a + b\n",
            )
        ],
        verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
    )
    for attempt in range(1, 4):
        _, row, _ = _stage_and_run(env, loop_id, p1, bad_order)
        assert row["state"] == ("FAILED_RETRYABLE" if attempt < 3 else "ESCALATED")
        assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app
    bundles = env.orch.store.list_escalation_bundles(p1)
    assert bundles, "escalation bundle must be persisted"
    return loop_id, p1, str(bundles[0]["bundle_id"])


def test_escalation_loop_action_and_cap(tmp_path: Path) -> None:
    base_payload = {
        "task_id": "task_esc",
        "snapshot_hash": "a" * 64,
        "verdict": "WARN",
        "summary_one_line": "Escalation review",
        "advice_for_ag": "Retry with a narrower order",
        "issues": [],
        "user_confirmed": True,
    }
    valid = validate_verdict_payload(
        {
            **base_payload,
            "loop_action": {
                "gate_type": "escalation",
                "target_id": "p1",
                "accept_recommendation": "escalate",
                "recommended_recovery": "retry_with_new_order",
                "diagnosis_summary": "verify failed twice",
                "root_cause_hypothesis": "bad edit",
                "suggest_reset_streak": True,
                "proposed_order_constraints": {"notes": "retry carefully"},
            },
        }
    )
    assert valid.loop_action is not None
    assert valid.loop_action["recommended_recovery"] == "retry_with_new_order"

    with pytest.raises(VerdictValidationError) as ei:
        validate_verdict_payload(
            {
                **base_payload,
                "loop_action": {
                    "gate_type": "escalation",
                    "target_id": "p1",
                    "accept_recommendation": "escalate",
                    "recommended_recovery": "evil_cmd",
                },
            }
        )
    assert ei.value.code == "INVALID_LOOP_ACTION"

    with pytest.raises(VerdictValidationError) as ei2:
        validate_verdict_payload(
            {
                **base_payload,
                "loop_action": {
                    "gate_type": "escalation",
                    "target_id": "p1",
                    "accept_recommendation": "escalate",
                    "diagnosis_summary": "powershell -enc AAA",
                },
            }
        )
    assert ei2.value.code == "INVALID_LOOP_ACTION"

    with m2_daemon(tmp_path, deep_loop_max_escalations_per_phase=1) as env:
        loop_id, p1, bundle_id = _three_failed_attempts(env)
        phase_row = env.orch.store.get_phase(p1)
        assert int(phase_row["escalation_count"] or 0) >= 1
        err, codes = _expect_error(
            lambda: env.orch.recover_escalation(
                loop_id,
                bundle_id,
                user_confirmed=True,
                action="retry_with_new_order",
            ),
            ("ESCALATION_CAP_REACHED",),
        )
        assert err.details.get("allowed_actions") == [
            "rollback_and_replan",
            "hand_off_to_user",
        ]
        recovered = env.orch.recover_escalation(
            loop_id,
            bundle_id,
            user_confirmed=True,
            action="rollback_and_replan",
        )
        assert recovered["ok"] is True
        assert recovered["action"] == "rollback_and_replan"
        assert recovered["phase"]["state"] == "ORDER_PENDING_CONFIRM"


def test_recovery_order_requires_user_confirm(tmp_path: Path) -> None:
    with m2_daemon(tmp_path, deep_loop_max_escalations_per_phase=5) as env:
        loop_id, p1, bundle_id = _three_failed_attempts(env)
        count_before = int(env.orch.store.get_phase(p1)["escalation_count"] or 0)
        prev_order = env.orch.store.get_latest_order(p1)
        assert prev_order is not None
        prev_version = int(prev_order.get("order_version") or 0)

        _expect_error(
            lambda: env.orch.recover_escalation(
                loop_id,
                bundle_id,
                user_confirmed=False,
                action="retry_with_new_order",
            ),
            ("RECOVERY_CONFIRM_REQUIRED",),
        )
        _expect_error(
            lambda: env.orch.recover_escalation(
                loop_id,
                bundle_id,
                user_confirmed=True,
                action="widen_allowed_files_request",
                widen_allowed_files=True,
                allowed_files=[".git/config"],
            ),
            ("RECOVERY_PROTECTED_PATH",),
        )

        remote_recover = env.svc.loop_write_op(
            action="recover_escalation",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
            user_confirmed=True,
        )
        assert remote_recover["ok"] is False
        assert remote_recover["error_code"] == "REMOTE_MUTATION_FORBIDDEN"

        remote_confirm = env.svc.loop_write_op(
            action="confirm_order",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
        )
        assert remote_confirm["ok"] is False
        assert remote_confirm["error_code"] == "ACTION_NOT_ALLOWED"

        recovered = env.orch.recover_escalation(
            loop_id,
            bundle_id,
            user_confirmed=True,
            action="retry_with_new_order",
            reset_streak=True,
        )
        assert recovered["ok"] is True
        assert recovered["order_version"] == prev_version + 1
        assert recovered["recovery_of_order_id"] == prev_order["order_id"]
        assert recovered["streak_reset_by"] == "user"
        assert recovered["mode"] == "A"
        assert recovered["phase"]["state"] == "ORDER_PENDING_CONFIRM"
        stored_order = env.orch.store.get_order(recovered["order_id"])
        assert stored_order is not None
        assert stored_order["recovery_of_order_id"] == prev_order["order_id"]
        assert stored_order["streak_reset_by"] == "user"
        assert int(stored_order["order_version"]) == prev_version + 1
        bundle_row = env.orch.store.get_escalation_bundle(bundle_id)
        assert bundle_row["resolution_action"] == "retry_with_new_order"
        assert int(env.orch.store.get_phase(p1)["escalation_count"] or 0) == count_before


# ---------------------------------------------------------------------------
# 7. Tier-1 micro probe
# ---------------------------------------------------------------------------


def test_tier1_disabled_by_default_and_cached(tmp_path: Path) -> None:
    _make_workspace(tmp_path)
    disabled_cfg = _cfg(tmp_path)
    assert disabled_cfg.deep_loop_tier1_probe_enabled is False
    probe_calls: list[Any] = []
    cache_calls: list[Any] = []

    def _probe(bundle: Any, timeout: float, cancel: Any) -> Any:
        probe_calls.append((bundle, timeout))
        return {"ok": True, "new_text": "    return a + b"}

    def _cache_get(key: str) -> Any:
        cache_calls.append(("get", key))
        return None

    def _cache_put(key: str, tier: str, probe: Any) -> None:
        cache_calls.append(("put", key, tier))

    off = run_tier1_micro_probe(
        disabled_cfg,
        {"executor_tier": "deterministic_only"},
        probe_fn=_probe,
        cache_get=_cache_get,
        cache_put=_cache_put,
    )
    assert off["enabled"] is False
    assert off["skipped"] is True
    assert off["invoked"] == 0
    assert off["cached"] is False
    assert off["reason"] == "tier1_probe_disabled"
    assert probe_calls == []
    assert cache_calls == []

    enabled_cfg = _cfg(tmp_path, deep_loop_tier1_probe_enabled=True)
    cache: dict[str, Any] = {}
    put_calls: list[Any] = []

    def _cget(key: str) -> Any:
        return cache.get(key)

    def _cput(key: str, tier: str, probe: Any) -> None:
        put_calls.append((key, tier))
        cache[key] = {"executor_tier": tier, "probe_json": json.dumps(probe)}

    first = run_tier1_micro_probe(
        enabled_cfg,
        None,
        executor_id="agy",
        model_name="test-model",
        probe_fn=_probe,
        cache_get=_cget,
        cache_put=_cput,
    )
    expected_hash = tier1_profile_hash("agy", "test-model")
    assert first["profile_hash"] == expected_hash
    assert first["enabled"] is True
    assert first["cached"] is False
    assert first["invoked"] == 1
    assert first["tier"] == "medium"
    assert first["executor_tier"] == "medium"
    assert put_calls == [(expected_hash, "medium")]

    def _must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("probe_fn must not run on cache hit")

    second = run_tier1_micro_probe(
        enabled_cfg,
        None,
        executor_id="agy",
        model_name="test-model",
        probe_fn=_must_not_run,
        cache_get=_cget,
        cache_put=_cput,
    )
    assert second["cached"] is True
    assert second["invoked"] == 0
    assert second["tier"] == "medium"
    assert second["reason"] == "cache_hit"
    assert len(put_calls) == 1

    def _slow_probe(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.5)
        return {"ok": True, "new_text": "    return a + b"}

    timed = run_tier1_micro_probe(
        enabled_cfg,
        None,
        executor_id="agy",
        model_name="slow-model",
        probe_fn=_slow_probe,
        timeout_s=0.1,
    )
    assert timed["timed_out"] is True
    assert timed["fallback_reason"] == "tier1_probe_timeout"
    assert timed["tier"] == "deterministic_only"
    assert timed["executor_tier"] == "deterministic_only"
