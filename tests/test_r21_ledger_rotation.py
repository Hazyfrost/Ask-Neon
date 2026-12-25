"""R21 S3 tests: State Ledger optimistic patches, budget compaction, sealing, rotation."""

from __future__ import annotations

from pathlib import Path

import pytest

from daemon.loop_context_slim import estimate_tokens_mixed
from daemon.loop_ledger import (
    LedgerError,
    apply_ledger_patch,
    compact_ledger_to_budget,
    seal_phase_summary,
)
from r27_r30_support import daemon_env


def test_r21_apply_ledger_patch_optimistic_lock_and_locked_decisions_guard() -> None:
    ledger = {
        "ledger_version": 1,
        "goal": "ship R21",
        "locked_decisions": ["no silent rebind", "never delete locked_decisions"],
        "milestones": ["m1"],
    }
    updated, applied = apply_ledger_patch(
        ledger,
        {
            "expected_ledger_version": 1,
            "milestones": ["m1", "m2"],
            "contracts": [{"name": "LoopAPI", "primary": True}],
        },
    )
    assert updated["ledger_version"] == 2
    assert updated["milestones"] == ["m1", "m2"]
    assert applied == ["milestones", "contracts"]
    assert ledger["ledger_version"] == 1  # original not mutated

    with pytest.raises(LedgerError) as conflict:
        apply_ledger_patch(
            ledger,
            {"expected_ledger_version": 0, "goal": "stale writer"},
        )
    assert conflict.value.code == "LEDGER_VERSION_CONFLICT"

    with pytest.raises(LedgerError) as missing:
        apply_ledger_patch(ledger, {"goal": "missing version"})
    assert missing.value.code == "LEDGER_VERSION_REQUIRED"

    with pytest.raises(LedgerError) as locked_change:
        apply_ledger_patch(
            ledger,
            {"expected_ledger_version": 1, "locked_decisions": ["dropped"]},
        )
    assert locked_change.value.code == "LOCKED_DECISIONS_REQUIRE_CONFIRM"

    with pytest.raises(LedgerError) as locked_delete:
        apply_ledger_patch(
            ledger,
            {"expected_ledger_version": 1, "locked_decisions": []},
        )
    assert locked_delete.value.code == "LOCKED_DECISIONS_REQUIRE_CONFIRM"

    confirmed, _ = apply_ledger_patch(
        ledger,
        {
            "expected_ledger_version": 1,
            "locked_decisions": ["no silent rebind", "new user-confirmed red line"],
        },
        user_confirmed=True,
    )
    assert confirmed["locked_decisions"][-1] == "new user-confirmed red line"
    assert confirmed["ledger_version"] == 2


def test_r21_compact_ledger_trims_in_order_and_never_drops_locked() -> None:
    locked = ["LOCKED_RED_LINE_" + ("x" * 80)]
    big_ledger = {
        "ledger_version": 3,
        "goal": "goal " + ("g" * 100),
        "locked_decisions": locked,
        "milestones": [f"old milestone {i} " + ("m" * 120) for i in range(12)],
        "contracts": [
            {"name": f"secondary_{i}", "signature": "def x()", "description": "d" * 200}
            for i in range(8)
        ]
        + [{"name": "primary_contract", "primary": True, "signature": "def core(a: int) -> str"}],
        "acceptance_criteria": [f"验收标准第 {i} 条。" + ("a" * 100) for i in range(8)],
    }
    before = estimate_tokens_mixed(
        __import__("json").dumps(big_ledger, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
    assert before > 800
    compacted = compact_ledger_to_budget(big_ledger, max_tokens=800)
    assert "error" not in compacted
    assert compacted["locked_decisions"] == locked
    tokens = estimate_tokens_mixed(
        __import__("json").dumps(compacted, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
    assert tokens <= 800
    assert compacted.get("milestones") == [] or len(compacted.get("milestones") or []) < 12
    assert any(c.get("name") == "primary_contract" for c in compacted.get("contracts") or [])

    huge_locked = {
        "ledger_version": 1,
        "locked_decisions": ["红" * 1000],
        "milestones": ["m" * 500],
        "contracts": [{"name": "x", "description": "d" * 300}],
    }
    overflow = compact_ledger_to_budget(huge_locked, max_tokens=100)
    assert overflow["error"] == "LEDGER_BUDGET_OVERFLOW"
    assert overflow.get("overflow") is True
    assert overflow["locked_decisions"] == huge_locked["locked_decisions"]


def test_r21_seal_phase_summary_deterministic_and_truncated() -> None:
    ledger = {"ledger_version": 2, "locked_decisions": ["keep me"], "phase_summaries": {}}
    sealed = seal_phase_summary(
        ledger,
        "p1",
        ["line1", "line2", "line3", "line4", "line5", "line6"],
        "hash-abc",
    )
    assert sealed["ledger_version"] == 3
    assert sealed["last_phase_id"] == "p1"
    assert sealed["last_snapshot_hash"] == "hash-abc"
    assert sealed["phase_summaries"]["p1"]["summary"] == ["line1", "line2", "line3", "line4", "line5"]
    assert sealed["phase_summaries"]["p1"]["snapshot_hash"] == "hash-abc"
    assert sealed["locked_decisions"] == ["keep me"]
    assert ledger["ledger_version"] == 2


def test_r21_orchestrator_ledger_hooks_seal_and_decision_rotation_flag(tmp_path: Path) -> None:
    with daemon_env(
        tmp_path,
        extra_config={
            "r21_ledger_enabled": True,
            "r21_phase_session_rotate_enabled": True,
        },
    ) as env:
        assert env.cfg.r21_ledger_enabled is True
        env.orch._r21_record_locked_decision(
            "loop-r21",
            {"decision_id": "dp_db_mode"},
            option_id="sqlite_wal",
            option_label="SQLite WAL",
            rationale="single writer",
        )
        ledger = env.orch._r21_load_ledger("loop-r21")
        assert ledger["ledger_version"] == 1
        assert any(str(x).startswith("dp_db_mode=sqlite_wal") for x in ledger.get("locked_decisions", []))

        phase_row = {
            "phase_id": "phase-1",
            "phase_seq": 1,
            "title": "实现 R21",
            "generation": 1,
        }
        report_row = {
            "report_id": "rep-1",
            "changed_files_json": '["daemon/loop_ledger.py", "tests/test_r21_ledger_rotation.py"]',
        }
        updated_phase, meta = env.orch._r21_seal_phase_after_accept(
            "loop-r21",
            phase_row,
            report_row,
            current_hash="a" * 64,
            verdict="PASS",
            updated_phase={"phase_id": "phase-1", "generation": 1, "needs_session_rotate": 0},
        )
        assert meta is not None
        assert meta["last_phase_id"] == "phase-1"
        assert meta["last_snapshot_hash"] == "a" * 64
        sealed_ledger = env.orch._r21_load_ledger("loop-r21")
        assert sealed_ledger["phase_summaries"]["phase-1"]["snapshot_hash"] == "a" * 64
        assert "阶段 1" in sealed_ledger["phase_summaries"]["phase-1"]["summary"][0]
        assert any(str(x).startswith("dp_db_mode=sqlite_wal") for x in sealed_ledger.get("locked_decisions", []))
        assert env.orch._r21_flag("r21_phase_session_rotate_enabled") is True

        # Default-off daemon gets legacy behavior: no ledger writes.
        assert env.cfg.r21_pre_gate_enabled is False


def test_r21_rotation_is_flag_only_and_never_rebinds_chat(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    orch = (root / "daemon" / "loop_orchestrator.py").read_text(encoding="utf-8")
    assert "r21_phase_session_rotate_enabled" in orch
    assert "Flag-only marker; never silently rebind gemini_chat_url here." in orch
    assert "needs_session_rotate" in orch
    assert "sealed_summary" in orch or "seal_phase_summary" in orch
    assert "loop_state_ledgers" in orch
    # R15/R21 regression guard: old legacy attempt-based retry slice remains explicit.
    assert "attempts[:2]" in orch
