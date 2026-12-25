"""R15 M3 tests: semi-auto policy, blind review, metrics, timeline and safe GC."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from daemon.config import AdvisorConfig
from daemon.db import Database
from daemon.loop_gc import LoopGC, LoopGCError
from daemon.loop_orchestrator import LoopError, LoopOrchestrator
from daemon.loop_policy import AUTO_POLICY_MODES, evaluate_auto_order
from daemon.loop_store import LoopStore
from daemon.main import AdvisorDaemon
from daemon.remote_mcp import RemoteToolService
from test_r15_loop_mvp import (
    _expect_error,
    _free_port,
    _make_order,
    _make_workspace,
    _phase,
    _phase_by_id,
    _plan,
    _replace_exact,
    _setup_approved_loop,
    _sha,
    _stage_and_run,
    _submit_gate_verdict,
    _wait_idle,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "daemon" / "migrations"


@contextlib.contextmanager
def _m3_daemon(
    tmp_path: Path, *, config_overrides: dict[str, Any] | None = None
) -> Iterator[SimpleNamespace]:
    """Isolated daemon with temp LOCALAPPDATA, shadow root and M3 flags."""

    tmp_path.mkdir(parents=True, exist_ok=True)
    ws = _make_workspace(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    local_app = tmp_path / "localappdata"
    local_app.mkdir()
    prev_local = os.environ.get("LOCALAPPDATA")
    os.environ["LOCALAPPDATA"] = str(local_app)
    cfg_data: dict[str, Any] = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(home / "advisor.sqlite3"),
        "local_port": _free_port(),
        "remote_port": _free_port(),
        "tunnel_provider": "tailscale",
        "deep_loop_enabled": True,
        "deep_loop_shadow_root": str(tmp_path / "shadows"),
    }
    cfg_data.update(config_overrides or {})
    daemon: AdvisorDaemon | None = None
    try:
        cfg = AdvisorConfig.model_validate(cfg_data)
        daemon = AdvisorDaemon(cfg, home_dir=str(home))
        resolved, wid = daemon._resolve_workspace(str(ws))
        sess = daemon.db.create_session(
            ag_session_id="ag-m3", workspace_id=wid, workspace_path=str(resolved)
        )
        env = SimpleNamespace(
            daemon=daemon,
            cfg=cfg,
            home=home,
            ws=ws,
            resolved=resolved,
            workspace_id=wid,
            adv_id=sess["advisor_session_id"],
            ag_id="ag-m3",
            orch=daemon.loop_orchestrator,
            svc=RemoteToolService(daemon),
        )
        yield env
    finally:
        if daemon is not None:
            try:
                daemon.loop_orchestrator.shutdown()
            except Exception:
                pass
            try:
                daemon.db.close()
            except Exception:
                pass
        if prev_local is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = prev_local


def _edit_app(env: SimpleNamespace, new_tail: str) -> dict[str, Any]:
    old = "def add(a, b):\n    return a + b\n"
    new = old + new_tail
    return _replace_exact(env.ws, "app.py", old, new)


# ---------------------------------------------------------------------------
# 1. 006 migration and pure policy
# ---------------------------------------------------------------------------


def test_migration_006_upgrade_from_v5_preserves_m1_m2_and_is_idempotent(
    tmp_path: Path,
) -> None:
    mig5 = tmp_path / "migrations_v5"
    mig5.mkdir()
    for name in (
        "001_init.sql",
        "002_auto_handoff.sql",
        "003_r16_session_queue.sql",
        "004_deep_loop.sql",
        "005_deep_loop_m2.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, mig5 / name)
    db_path = tmp_path / "mig_v5.sqlite3"
    db5 = Database(db_path, migrations_dir=mig5)
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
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
        db5.close()

    raw_sql = (MIGRATIONS_DIR / "006_deep_loop_m3.sql").read_text(encoding="utf-8")
    db6 = Database(db_path)
    try:
        assert db6.schema_version == 15
        # Explicitly re-run the additive migration; it must stay idempotent.
        db6._execute_idempotent_migration_locked(raw_sql, 6)
        db6._execute_idempotent_migration_locked(raw_sql, 6)
        store = LoopStore(db6)
        run = store.get_loop_run("loop_m1")
        phase = store.get_phase("ph_m1")
        assert run is not None and phase is not None
        assert run["root_goal"] == "m1 goal"
        assert run["auto_policy_mode"] == "manual"
        assert int(run["auto_consecutive_count"] or 0) == 0
        assert int(run["total_duration_ms"] or 0) == 0
        assert phase["title"] == "Phase M1"
        assert int(phase["blind_review_required"] or 0) == 0
        assert phase["blind_review_task_id"] is None
        assert phase["blind_review_session_id"] is None
        assert phase["cost_summary_json"] in ("{}", "{}", "")
    finally:
        db6.close()

    reopened = Database(db_path)
    try:
        assert reopened.schema_version == 15
        conn = reopened._conn
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'loop_%'"
            )
        }
        assert {"loop_phase_metrics", "loop_gc_runs"}.issubset(tables)
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_loop_%'"
            )
        }
        assert {
            "idx_loop_events_filter",
            "idx_loop_phase_metrics_run",
            "idx_loop_phase_metrics_phase",
            "idx_loop_gc_runs_created",
        }.issubset(indexes)
        run_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(loop_runs)").fetchall()
        }
        assert {"auto_policy_mode", "auto_consecutive_count", "total_duration_ms"}.issubset(
            run_cols
        )
        phase_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(loop_phases)").fetchall()
        }
        assert {
            "blind_review_required",
            "blind_review_task_id",
            "blind_review_session_id",
            "cost_summary_json",
        }.issubset(phase_cols)
        order_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(loop_orders)").fetchall()
        }
        assert {"auto_approved", "auto_policy_reason", "duration_ms"}.issubset(order_cols)
    finally:
        reopened.close()


def test_auto_policy_pure_rules_cover_every_denial_code() -> None:
    assert AUTO_POLICY_MODES == ("manual", "auto_low_risk_a")
    base: dict[str, Any] = {
        "enabled": True,
        "kill_switch": False,
        "mode": "A",
        "risk_level": "low",
        "allowed_files": ["app.py"],
        "declared_files": 1,
        "declared_lines": 10,
        "max_files": 3,
        "max_lines": 80,
        "verify_cmds": [{"cmd_id": "python_syntax", "args": ["app.py"]}],
        "builtin_verify_ids": {"python_syntax"},
        "auto_consecutive_count": 0,
        "max_consecutive": 2,
        "is_recovery": False,
        "is_expansion": False,
    }
    ok = evaluate_auto_order(**base)
    assert ok.allow is True
    assert ok.reason_code == "AUTO_ELIGIBLE"
    assert ok.to_dict()["allow"] is True
    assert all(c["passed"] for c in ok.to_dict()["checks"])

    def denied(expected: str, **overrides: Any) -> None:
        params = dict(base)
        params.update(overrides)
        decision = evaluate_auto_order(**params)
        assert decision.allow is False
        assert decision.reason_code == expected
        assert any(c["passed"] is False and c["reason_code"] == expected for c in decision.checks)

    denied("AUTO_POLICY_DISABLED", enabled=False)
    denied("WRITE_PAUSED", kill_switch=True)
    denied("AUTO_POLICY_DENIED_RECOVERY", is_recovery=True)
    denied("AUTO_POLICY_DENIED_EXPANSION", is_expansion=True)
    denied("AUTO_POLICY_DENIED_MODE", mode="B")
    denied("AUTO_POLICY_DENIED_RISK", risk_level="high")
    denied("AUTO_POLICY_DENIED_PROTECTED_PATH", allowed_files=["config.json"])
    denied("AUTO_POLICY_DENIED_PROTECTED_PATH", allowed_files=[])
    denied("AUTO_POLICY_BUDGET_EXCEEDED", declared_lines=81)
    denied("AUTO_POLICY_BUDGET_EXCEEDED", declared_files=4)
    denied(
        "AUTO_POLICY_DENIED_VERIFY_CMD",
        verify_cmds=[{"cmd_id": "unknown_cmd", "args": []}],
    )
    denied("AUTO_POLICY_STREAK_LIMIT", auto_consecutive_count=2, max_consecutive=2)
    denied("AUTO_POLICY_STREAK_LIMIT", auto_consecutive_count=0, max_consecutive=0)


# ---------------------------------------------------------------------------
# 2. Orchestrator semi-auto + metrics + timeline filters
# ---------------------------------------------------------------------------


def test_auto_mode_a_auto_flow_metrics_events_and_remote_valves(tmp_path: Path) -> None:
    with _m3_daemon(
        tmp_path,
        config_overrides={
            "deep_loop_auto_mode_a_enabled": True,
            "deep_loop_auto_mode_a_max_consecutive": 2,
            "deep_loop_auto_mode_a_max_files": 3,
            "deep_loop_auto_mode_a_max_lines": 80,
        },
    ) as env:
        loop_id, approved = _setup_approved_loop(
            env, [_phase(1, "Add mul", ["app.py"], max_changed_lines=40)]
        )
        p1 = approved["phases"][0]["phase_id"]

        # Policy chip default is manual; enabling auto requires local confirmation.
        initial_policy = env.orch.get_loop_policy(loop_id)
        assert initial_policy["auto_policy_mode"] == "manual"
        assert initial_policy["auto_policy_enabled"] is True
        _expect_error(
            lambda: env.orch.set_auto_policy(loop_id, "auto_low_risk_a", user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        policy = env.orch.set_auto_policy(loop_id, "auto_low_risk_a", user_confirmed=True)
        assert policy["auto_policy_mode"] == "auto_low_risk_a"
        assert policy["auto_policy_enabled"] is True
        assert policy["changed"] is True
        assert policy["auto_consecutive_count"] == 0

        # Remote MCP cannot set local valves, policy, GC or blind exemptions.
        order1 = _make_order(
            ["app.py"],
            [_edit_app(env, "\ndef mul(a, b):\n    return a * b\n")],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        for action in ("set_auto_policy", "run_gc", "trigger_blind_review"):
            bad = env.svc.loop_write_op(
                action=action,
                workspace_path=str(env.ws),
                loop_run_id=loop_id,
                advisor_session_id=env.adv_id,
            )
            assert bad["ok"] is False
            assert (bad.get("error_code") or bad.get("error")) == "ACTION_NOT_ALLOWED"
        smuggled = env.svc.loop_write_op(
            action="stage_order",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
            order=dict(order1),
            auto_approved=True,
            advisor_session_id=env.adv_id,
        )
        assert smuggled["ok"] is False
        assert (smuggled.get("error_code") or smuggled.get("error")) == "REMOTE_MUTATION_FORBIDDEN"
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PLANNED"

        staged = env.orch.stage_order(loop_id, p1, order1)
        assert staged["ok"] is True
        assert staged["auto_approved"] is True
        assert staged["requires_user_confirmation"] is False
        assert staged["order_pending_confirm"] is False
        assert staged["auto_policy_reason"] == "AUTO_ELIGIBLE"
        assert staged["auto_policy_decision"]["allow"] is True
        order_id = staged["order_id"]
        _wait_idle(env)

        state = env.orch.get_loop_state(loop_id)
        phase = _phase_by_id(state, p1)
        # Auto approval never auto-accepts; human/diff-gate acceptance remains.
        assert phase["state"] == "TESTS_PASSED"
        order_row = env.orch.store.get_order(order_id)
        assert int(order_row["auto_approved"] or 0) == 1
        assert order_row["auto_policy_reason"] == "AUTO_ELIGIBLE"
        assert int(order_row["confirmed_by_user"] or 0) == 0
        assert int(order_row["duration_ms"] or 0) >= 0
        assert env.orch.get_loop_policy(loop_id)["auto_consecutive_count"] == 1
        assert "def mul" in (env.ws / "app.py").read_text(encoding="utf-8")

        metrics = env.orch.get_loop_metrics(loop_id)
        assert metrics["ok"] is True
        summary = metrics["summary"]
        assert summary["row_count"] >= 1
        assert summary["added_lines"] >= 1
        assert summary["deleted_lines"] == 0
        assert summary["seed_ms"] >= 0
        assert summary["exec_ms"] >= 0
        assert summary["verify_ms"] >= 0
        assert summary["diff_gate_ms"] == 0
        assert summary["est_prompt_chars"] > 0
        assert metrics["total_duration_ms"] >= summary["seed_ms"] + summary["exec_ms"]
        assert metrics["total_duration_ms"] == summary["total_timed_ms"] or metrics[
            "total_duration_ms"
        ] >= metrics["total_timed_ms"]
        assert metrics["by_phase"] and metrics["by_phase"][0]["phase_id"] == p1
        assert metrics["loop"]["auto_policy_mode"] == "auto_low_risk_a"

        # Timeline filters across event_type / actor / phase_id and pagination.
        confirmed_events = env.orch.list_loop_events(
            loop_id, event_type="order_confirmed"
        )
        assert confirmed_events["events_returned"] >= 1
        assert all(e["event_type"] == "order_confirmed" for e in confirmed_events["events"])
        assert any(e["actor"] == "auto_policy" for e in confirmed_events["events"])
        phase_events = env.orch.list_loop_events(loop_id, phase_id=p1)
        assert phase_events["events_returned"] >= 1
        assert all(e["phase_id"] == p1 for e in phase_events["events"])
        policy_events = env.orch.list_loop_events(loop_id, event_type="loop_policy_changed")
        assert policy_events["events_returned"] >= 1
        first_id = confirmed_events["events"][0]["event_id"]
        paged = env.orch.list_loop_events(loop_id, since_event_id=first_id, limit=2)
        assert all(int(e["event_id"]) > int(first_id) for e in paged["events"])
        assert paged["filters"]["since_event_id"] == int(first_id)

        # Remote read op exposes read-only M3 views inside untrusted envelope.
        read_events = env.svc.loop_read_op(
            action="get_events",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            event_type="order_confirmed",
            limit=10,
        )
        assert read_events["ok"] is True
        assert read_events.get("untrusted_data_notice")
        assert read_events["events_returned"] >= 1
        read_metrics = env.svc.loop_read_op(
            action="get_metrics",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert read_metrics["ok"] is True
        assert read_metrics["summary"]["row_count"] >= 1
        read_policy = env.svc.loop_read_op(
            action="get_policy",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert read_policy["ok"] is True
        assert read_policy["auto_policy_mode"] == "auto_low_risk_a"


def test_auto_policy_denials_disabled_risk_budget_kill_switch(tmp_path: Path) -> None:
    # Default config: auto flag is off -> stage falls back to ORDER_PENDING_CONFIRM.
    with _m3_daemon(tmp_path / "disabled") as env:
        loop_id, approved = _setup_approved_loop(
            env, [_phase(1, "Low risk", ["app.py"], max_changed_lines=40)]
        )
        p1 = approved["phases"][0]["phase_id"]
        env.orch.set_auto_policy(loop_id, "auto_low_risk_a", user_confirmed=True)
        order = _make_order(
            ["app.py"],
            [_edit_app(env, "\ndef sub(a, b):\n    return a - b\n")],
        )
        staged = env.orch.stage_order(loop_id, p1, order)
        assert staged["auto_approved"] is False
        assert staged["requires_user_confirmation"] is True
        assert staged["auto_policy_reason"] == "AUTO_POLICY_DISABLED"
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "ORDER_PENDING_CONFIRM"
        assert "def sub" not in (env.ws / "app.py").read_text(encoding="utf-8")

    # Enabled config: high-risk and oversized budget still deny auto, kill switch blocks writes.
    with _m3_daemon(
        tmp_path / "enabled",
        config_overrides={"deep_loop_auto_mode_a_enabled": True},
    ) as env:
        loop_id, approved = _setup_approved_loop(
            env,
            [
                _phase(
                    1,
                    "High risk",
                    ["app.py"],
                    risk_level="high",
                    max_changed_lines=40,
                ),
                _phase(2, "Big budget", ["block.py"], max_changed_lines=200),
            ],
        )
        by_seq = {p["phase_seq"]: p["phase_id"] for p in approved["phases"]}
        env.orch.set_auto_policy(loop_id, "auto_low_risk_a", user_confirmed=True)
        high_order = _make_order(
            ["app.py"],
            [_edit_app(env, "\ndef high(a):\n    return a\n")],
        )
        high = env.orch.stage_order(loop_id, by_seq[1], high_order)
        assert high["auto_approved"] is False
        assert high["auto_policy_reason"] == "AUTO_POLICY_DENIED_RISK"
        assert _phase_by_id(env.orch.get_loop_state(loop_id), by_seq[1])["state"] == "ORDER_PENDING_CONFIRM"

        big_order = _make_order(
            ["block.py"],
            [
                _replace_exact(
                    env.ws,
                    "block.py",
                    "# START_BLOCK\nOLD = 1\n# END_BLOCK\n",
                    "# START_BLOCK\nOLD = 2\n# END_BLOCK\n",
                )
            ],
        )
        # Test policy denial without relying on blocked dependency: phase 2 depends not set.
        big = env.orch.stage_order(loop_id, by_seq[2], big_order)
        assert big["auto_approved"] is False
        assert big["auto_policy_reason"] == "AUTO_POLICY_BUDGET_EXCEEDED"

        # Kill switch blocks staging outright (no writes or auto confirmation).
        env.daemon.kill_switch.set_paused(True)
        try:
            _expect_error(
                lambda: env.orch.stage_order(
                    loop_id,
                    by_seq[2],
                    _make_order(["block.py"], [{"op": "create_file", "file": "x.py", "new_text": "X=1\n"}]),
                ),
                ("WRITE_PAUSED", "WRITES_PAUSED"),
            )
        finally:
            env.daemon.kill_switch.set_paused(False)


# ---------------------------------------------------------------------------
# 3. Blind review high-risk gates
# ---------------------------------------------------------------------------


def test_blind_review_strip_helper_recursive() -> None:
    cleaned = LoopOrchestrator._strip_blind_review_fields(
        {
            "gate_type": "diff",
            "notes_for_executor": "author secret",
            "planning_context": {"why": "author reasoning"},
            "author_dialogue": ["chat"],
            "nested": {
                "keep": "ok",
                "self_defense": "rationale",
                "items": [{"planning_dialogue": "x", "value": 1}],
            },
        }
    )
    assert cleaned == {
        "gate_type": "diff",
        "nested": {"keep": "ok", "items": [{"value": 1}]},
    }


def test_blind_review_warn_only_same_session_and_degraded_accept(tmp_path: Path) -> None:
    with _m3_daemon(
        tmp_path,
        config_overrides={
            "deep_loop_blind_review_high_risk": True,
            "deep_loop_blind_review_mode": "warn_only",
        },
    ) as env:
        loop_id, approved = _setup_approved_loop(
            env,
            [_phase(1, "High risk change", ["app.py"], risk_level="high", max_changed_lines=60)],
        )
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [_edit_app(env, "\ndef high(a):\n    return a + 1\n")],
        )
        _, phase, _ = _stage_and_run(env, loop_id, p1, order)
        assert phase["state"] == "TESTS_PASSED"

        # Same-session blind review is forbidden even in warn_only.
        _expect_error(
            lambda: env.orch.request_diff_gate(
                loop_id, p1, blind_review_session_id=env.adv_id
            ),
            ("BLIND_REVIEW_SAME_SESSION_FORBIDDEN",),
        )
        req = env.orch.request_diff_gate(loop_id, p1)
        assert req["ok"] is True and req["task_id"]
        assert req["gate_mode"] == "diff"
        assert req["blind_review_required"] is True
        assert req["blind_review"] is False
        assert req["blind_review_degraded"] is True
        assert "warn_only" in (req.get("blind_review_warning") or "")
        ph = _phase_by_id(env.orch.get_loop_state(loop_id), p1)
        assert ph["blind_review_required"] is True
        assert ph["blind_review_task_id"] is None
        assert ph["blind_review_session_id"] is None

        _submit_gate_verdict(
            env,
            req["task_id"],
            verdict="PASS",
            gate_type="diff",
            target_id=p1,
            recommendation="approve",
        )
        accepted = env.orch.accept_phase(loop_id, p1, user_confirmed=True, reason="warn only")
        assert accepted["ok"] is True
        assert accepted["blind_review_required"] is True
        assert accepted["blind_review_degraded"] is True
        assert accepted["blind_review_warning"]
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PHASE_ACCEPTED"


def test_blind_review_require_independent_session_and_strips_context(tmp_path: Path) -> None:
    with _m3_daemon(
        tmp_path,
        config_overrides={
            "deep_loop_blind_review_high_risk": True,
            "deep_loop_blind_review_mode": "require",
        },
    ) as env:
        loop_id, approved = _setup_approved_loop(
            env,
            [_phase(1, "High risk change", ["app.py"], risk_level="high", max_changed_lines=60)],
        )
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [_edit_app(env, "\ndef high(a):\n    return a + 2\n")],
        )
        _, phase, _ = _stage_and_run(env, loop_id, p1, order)
        assert phase["state"] == "TESTS_PASSED"

        # Acceptance without an independent blind review is blocked in require mode.
        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=True),
            ("BLIND_REVIEW_REQUIRED_HIGH_RISK",),
        )
        _expect_error(
            lambda: env.orch.request_diff_gate(loop_id, p1),
            ("BLIND_REVIEW_SESSION_UNAVAILABLE",),
        )
        _expect_error(
            lambda: env.orch.request_diff_gate(
                loop_id, p1, blind_review_session_id="session-does-not-exist"
            ),
            ("BLIND_REVIEW_SESSION_UNAVAILABLE",),
        )
        _expect_error(
            lambda: env.orch.request_diff_gate(
                loop_id, p1, blind_review_session_id=env.adv_id
            ),
            ("BLIND_REVIEW_SAME_SESSION_FORBIDDEN",),
        )

        blind = env.daemon.db.create_session(
            ag_session_id="ag-blind-reviewer",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        blind_sid = blind["advisor_session_id"]
        assert blind_sid != env.adv_id
        captured: dict[str, Any] = {}

        def fake_push(body: Any, auto_dispatch: bool = True) -> dict[str, Any]:
            captured["body"] = body
            return {"task_id": "task_blind_1"}

        env.daemon.mcp_advisor_push = fake_push  # type: ignore[method-assign]
        trig = env.orch.trigger_blind_review(
            loop_id, p1, blind_review_session_id=blind_sid
        )
        assert trig["ok"] is True
        assert trig["triggered_blind_review"] is True
        assert trig["gate_mode"] == "blind_review"
        assert trig["blind_review"] is True
        assert trig["blind_review_degraded"] is False
        assert trig["blind_review_task_id"] == "task_blind_1"
        assert trig["blind_review_session_id"] == blind_sid
        body = captured["body"]
        assert body.ag_session_id == "ag-blind-reviewer"
        assert body.execution_id.endswith(":blind")
        assert body.event_id.endswith(":blind")
        assert '"gate_mode"' in body.question and "blind_review" in body.question
        assert "notes_for_executor" not in body.question
        assert "planning_context" not in body.question
        assert "BEGIN UNTRUSTED DATA" in body.question
        ph = _phase_by_id(env.orch.get_loop_state(loop_id), p1)
        assert ph["blind_review_required"] is True
        assert ph["blind_review_task_id"] == "task_blind_1"
        assert ph["blind_review_session_id"] == blind_sid

        again = env.orch.trigger_blind_review(
            loop_id, p1, blind_review_session_id=blind_sid
        )
        assert again["ok"] is True
        assert again["gate_mode"] == "blind_review"
        assert again["blind_review"] is True


# ---------------------------------------------------------------------------
# 4. Safe GC (dry-run default, protections, confirmation, path safety)
# ---------------------------------------------------------------------------


def _setup_gc_store(env: SimpleNamespace) -> tuple[str, list[str]]:
    store = env.orch.store
    loop = store.create_loop_run(
        workspace_path=str(env.ws),
        workspace_id=env.workspace_id,
        root_goal="gc test",
        advisor_session_id=env.adv_id,
    )
    loop_id = str(loop["loop_run_id"])
    rm = store.create_roadmap(loop_id, {"root_goal": "gc test", "phases": []})
    roadmap_id = str(rm["roadmap_id"])
    phase_ids: list[str] = []
    for seq in range(1, 5):
        ph = store.create_phase(
            loop_run_id=loop_id,
            roadmap_id=roadmap_id,
            phase_seq=seq,
            title=f"GC phase {seq}",
            allowed_files=["app.py"],
        )
        phase_ids.append(str(ph["phase_id"]))
    return loop_id, phase_ids


def _make_savepoint(root: Path, name: str, *, readonly: bool = False) -> Path:
    sp_dir = root / name
    sp_dir.mkdir(parents=True, exist_ok=True)
    manifest = sp_dir / "manifest.json"
    manifest.write_text('{"files": ["app.py"]}', encoding="utf-8")
    extra = sp_dir / "app.py.bak"
    extra.write_bytes(b"backup-payload" * 32)
    if readonly:
        os.chmod(extra, stat.S_IREAD)
    return manifest


def test_gc_dry_run_default_protections_confirmation_and_audit(tmp_path: Path) -> None:
    with _m3_daemon(
        tmp_path,
        config_overrides={
            "deep_loop_gc_enabled": True,
            "deep_loop_gc_dry_run_default": True,
            "deep_loop_gc_savepoint_keep": 1,
            "deep_loop_gc_retention_days": 7,
        },
    ) as env:
        store = env.orch.store
        loop_id, phase_ids = _setup_gc_store(env)
        p_old, p_keep_new, p_active, p_snap = phase_ids
        savepoints = Path(env.orch.workspace.savepoint_root)
        shadows = Path(env.orch.workspace.shadow_root)
        savepoints.mkdir(parents=True, exist_ok=True)
        shadows.mkdir(parents=True, exist_ok=True)

        # --- shadow scenarios ---
        old_applied_dir = shadows / "sh_old_applied"
        old_applied_dir.mkdir()
        ro_file = old_applied_dir / "work.txt"
        ro_file.write_bytes(b"old-applied-shadow" * 64)
        os.chmod(ro_file, stat.S_IREAD)
        old_discarded_dir = shadows / "sh_old_discarded"
        old_discarded_dir.mkdir()
        (old_discarded_dir / "work.txt").write_bytes(b"old-discarded" * 64)
        protected_dir = shadows / "sh_protected_conflict"
        protected_dir.mkdir()
        (protected_dir / "work.txt").write_text("keep conflict", encoding="utf-8")
        active_shadow_dir = shadows / "sh_active_ref"
        active_shadow_dir.mkdir()
        (active_shadow_dir / "work.txt").write_text("keep active", encoding="utf-8")
        fresh_dir = shadows / "sh_fresh"
        fresh_dir.mkdir()
        (fresh_dir / "work.txt").write_text("keep fresh", encoding="utf-8")

        def add_shadow(
            sid: str, path: Path, status: str, *, old: bool
        ) -> None:
            store.create_shadow(
                loop_run_id=loop_id,
                phase_id=p_active,
                shadow_path=str(path),
                base_snapshot_hash="base",
                main_tree_digest="digest",
                manifest_path=str(path / "manifest.json"),
                status=status,
                shadow_id=sid,
            )
            stamp = (
                "2020-01-01T00:00:00.000Z"
                if old
                else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            )
            store._execute(
                "UPDATE loop_shadows SET created_at = ?, updated_at = ? WHERE shadow_id = ?",
                (stamp, stamp, sid),
            )

        add_shadow("sh_old_applied", old_applied_dir, "applied", old=True)
        add_shadow("sh_old_discarded", old_discarded_dir, "discarded", old=True)
        add_shadow("sh_protected_conflict", protected_dir, "merge_conflict", old=True)
        add_shadow("sh_active_ref", active_shadow_dir, "applied", old=True)
        add_shadow("sh_fresh", fresh_dir, "applied", old=False)
        store.update_loop_run(loop_id, active_shadow_id="sh_active_ref")

        # --- savepoint scenarios ---
        sp_old_manifest = _make_savepoint(savepoints, "sp_old", readonly=True)
        sp_keep_new_manifest = _make_savepoint(savepoints, "sp_keep_new")
        sp_active_manifest = _make_savepoint(savepoints, "sp_active")
        sp_snap_manifest = _make_savepoint(savepoints, "sp_snap")

        def set_phase(pid: str, state: str, ref: Path, stamp: str) -> None:
            store._execute(
                "UPDATE loop_phases SET state = ?, savepoint_ref = ?, created_at = ?, updated_at = ? "
                "WHERE phase_id = ?",
                (state, str(ref), stamp, stamp, pid),
            )

        set_phase(p_old, "PHASE_ACCEPTED", sp_old_manifest, "2020-01-01T00:00:00.000Z")
        set_phase(p_keep_new, "PHASE_ACCEPTED", sp_keep_new_manifest, "2024-01-01T00:00:00.000Z")
        set_phase(p_active, "WAIT_USER_ACCEPT", sp_active_manifest, "2020-01-01T00:00:00.000Z")
        set_phase(p_snap, "PHASE_ACCEPTED", sp_snap_manifest, "2020-01-01T00:00:00.000Z")
        store._execute(
            "INSERT INTO loop_snapshots (snapshot_id, loop_run_id, advisor_session_id, trigger_reason, "
            "base_snapshot_hash, snapshot_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "snap_gc_1",
                loop_id,
                env.adv_id,
                "manual",
                "base",
                json.dumps({"savepoint_ref": str(sp_snap_manifest)}),
                "2026-01-01T00:00:00.000Z",
            ),
        )

        # Default orchestrator GC is dry-run and emits loop_gc_run event.
        preview = env.orch.run_gc(loop_id)
        assert preview["ok"] is True
        assert preview["dry_run"] is True
        assert preview["deleted_count"] == 0
        assert preview["reclaimed_bytes"] == 0
        cand_ids = {c["id"] for c in preview["candidates"]}
        assert "sh_old_applied" in cand_ids
        assert "sh_old_discarded" in cand_ids
        assert str(sp_old_manifest) in cand_ids
        for protected_id in (
            "sh_protected_conflict",
            "sh_active_ref",
            "sh_fresh",
            str(sp_keep_new_manifest),
            str(sp_active_manifest),
            str(sp_snap_manifest),
        ):
            assert protected_id not in cand_ids
        breakdown = preview["skipped_breakdown"]
        assert breakdown["protected_status"] >= 1
        assert breakdown["active_ref"] >= 1
        assert breakdown["active_phase_ref"] >= 1
        assert breakdown["savepoint_keep"] >= 1
        assert breakdown["not_expired"] >= 1
        # Nothing was deleted in dry-run.
        assert old_applied_dir.exists() and old_discarded_dir.exists() and sp_old_manifest.parent.exists()
        assert protected_dir.exists() and active_shadow_dir.exists() and fresh_dir.exists()
        assert sp_snap_manifest.parent.exists() and sp_active_manifest.parent.exists()
        gc_events = env.orch.list_loop_events(loop_id, event_type="loop_gc_run")
        assert gc_events["events_returned"] >= 1
        assert gc_events["events"][-1]["payload"].get("dry_run") is True
        audit_runs = store.list_gc_runs(limit=5)
        assert any(str(r.get("gc_run_id")) == preview["gc_run_id"] for r in audit_runs)

        # Real deletion without explicit confirmation is refused.
        gc = LoopGC(
            config=env.cfg,
            store=store,
            workspace=env.orch.workspace,
            shadow_manager=env.orch.shadow_manager,
            lock_path=tmp_path / "gc.lock",
        )
        with pytest.raises(LoopGCError) as ei:
            gc.run(dry_run=False, user_confirmed=False)
        assert ei.value.code == "USER_CONFIRMATION_REQUIRED"
        assert old_applied_dir.exists() and sp_old_manifest.parent.exists()

        # Confirmed real deletion removes expired applied/discarded shadows and old savepoint only.
        real = gc.run(dry_run=False, user_confirmed=True)
        assert real["dry_run"] is False
        assert real["deleted_count"] >= 3
        assert real["reclaimed_bytes"] > 0
        assert not old_applied_dir.exists()
        assert not old_discarded_dir.exists()
        assert not sp_old_manifest.parent.exists()
        assert protected_dir.exists()
        assert active_shadow_dir.exists()
        assert fresh_dir.exists()
        assert sp_keep_new_manifest.parent.exists()
        assert sp_active_manifest.parent.exists()
        assert sp_snap_manifest.parent.exists()
        assert not (tmp_path / "gc.lock").exists()


def test_gc_path_escape_lock_busy_and_disabled(tmp_path: Path) -> None:
    with _m3_daemon(tmp_path) as env:
        store = env.orch.store
        loop_id, phase_ids = _setup_gc_store(env)
        phase_id = phase_ids[0]
        shadows = Path(env.orch.workspace.shadow_root)
        savepoints = Path(env.orch.workspace.savepoint_root)
        shadows.mkdir(parents=True, exist_ok=True)
        savepoints.mkdir(parents=True, exist_ok=True)

        outside = tmp_path / "outside_gc"
        outside.mkdir()
        (outside / "secret.txt").write_text("do not delete", encoding="utf-8")
        store.create_shadow(
            loop_run_id=loop_id,
            phase_id=phase_id,
            shadow_path=str(outside),
            base_snapshot_hash="base",
            main_tree_digest="digest",
            manifest_path=str(outside / "manifest.json"),
            status="applied",
            shadow_id="sh_outside",
        )
        store._execute(
            "UPDATE loop_shadows SET created_at = ?, updated_at = ? WHERE shadow_id = ?",
            ("2020-01-01T00:00:00.000Z", "2020-01-01T00:00:00.000Z", "sh_outside"),
        )
        lock_path = tmp_path / "gc.lock"
        gc = LoopGC(
            config=env.cfg,
            store=store,
            workspace=env.orch.workspace,
            shadow_manager=env.orch.shadow_manager,
            lock_path=lock_path,
        )
        with pytest.raises(LoopGCError) as ei:
            gc.run(dry_run=True)
        assert ei.value.code == "GC_PATH_OUTSIDE_ROOT"
        assert outside.exists()
        assert not lock_path.exists()

        with pytest.raises(LoopGCError) as ei2:
            gc._safe_candidate_path(shadows, str(outside))
        assert ei2.value.code == "GC_PATH_OUTSIDE_ROOT"
        try:
            link = shadows / "link_out"
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            with pytest.raises(LoopGCError) as ei3:
                gc._safe_candidate_path(shadows, str(link / "secret.txt"))
            assert ei3.value.code == "GC_PATH_OUTSIDE_ROOT"

        # Independent lock file blocks concurrent GC runs.
        lock_path.write_text("busy", encoding="utf-8")
        with pytest.raises(LoopGCError) as ei4:
            gc.run(dry_run=True)
        assert ei4.value.code == "GC_LOCK_BUSY"
        lock_path.unlink()

        env.cfg.deep_loop_gc_enabled = False
        with pytest.raises(LoopGCError) as ei5:
            gc.run(dry_run=True)
        assert ei5.value.code == "GC_DISABLED"
