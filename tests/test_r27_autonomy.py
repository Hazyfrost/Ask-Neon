"""R27 tests: optional unattended autonomy grant, driver chain, audit, guards."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from daemon.agent_control import AgentControl, AgentControlError
from daemon.loop_autonomy import (
    AUTONOMY_AUTH_SOURCE,
    grant_view,
)
from daemon.loop_blocker_classifier import BLOCKER_CLASSES
from daemon.loop_orchestrator import LoopError
from daemon.remote_mcp import REMOTE_TOOL_NAMES, RemoteToolService
from test_r15_loop_mvp import (
    _enter_deep,
    _expect_error,
    _make_order,
    _phase,
    _phase_by_id,
    _plan,
    _replace_exact,
    _start_loop,
    _submit_gate_verdict,
    _wait_idle,
)
from r27_r30_support import daemon_env, wait_until

APP_ORIGINAL = "def add(a, b):\n    return a + b\n"
APP_WITH_MUL = (
    "def add(a, b):\n"
    "    return a + b\n"
    "\n"
    "def mul(a, b):\n"
    "    return a * b\n"
)


def _plan_phase_with_order(env, *, title: str = "Add mul", seq: int = 1, **overrides: Any) -> dict[str, Any]:
    edits = [
        _replace_exact(
            env.ws,
            "app.py",
            APP_ORIGINAL,
            APP_WITH_MUL,
        )
    ]
    return _phase(
        seq,
        title,
        ["app.py"],
        edits=edits,
        verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        **overrides,
    )


def _prepare_saved_loop(env, phases: list[dict[str, Any]], *, pass_plan: bool = True):
    _enter_deep(env)
    loop_id = _start_loop(env, "R27 autonomy test")
    saved = env.orch.save_roadmap(loop_id, _plan(phases, root_goal="R27 autonomy test"))
    assert saved["ok"] is True, saved
    rm = saved["roadmap_id"]
    task = saved["plan_gate_task_id"]
    if pass_plan:
        resp, _ = _submit_gate_verdict(
            env,
            task,
            verdict="PASS",
            gate_type="plan",
            target_id=rm,
            recommendation="approve",
            advice="plan passed",
        )
        assert resp["verdict"] == "PASS"
    return loop_id, rm, saved


def _drive_autonomy(env, loop_id: str, *, max_ticks: int = 200) -> None:
    """Manually drive ticks without background wake for deterministic tests."""
    for _ in range(max_ticks):
        st = env.orch.get_autonomy_status(loop_id)
        status = st.get("status")
        if status in ("completed", "cancelled", "revoked", "superseded", "paused_blocker"):
            return
        if status != "active":
            return
        ticked = env.orch.autonomy_tick(loop_id)
        if ticked:
            env.orch.executor.wait_for_idle(20)
        else:
            # Wait for a running phase to finish, then tick again.
            env.orch.executor.wait_for_idle(20)
            time.sleep(0.02)
    raise AssertionError(
        f"autonomy did not reach terminal/blocker state; status={env.orch.get_autonomy_status(loop_id)}"
    )


def _expect_loop_error(fn, *, code: str, status: int | None = None) -> LoopError:
    with pytest.raises(LoopError) as ei:
        fn()
    err = ei.value
    assert err.code == code, f"expected {code}, got {err.code}: {err.message}"
    if status is not None:
        assert err.status_code == status, f"expected status {status}, got {err.status_code}"
    return err


def test_r27_default_disabled_and_grant_lifecycle(tmp_path: Path) -> None:
    # Flag defaults false; enabling must be refused.
    with daemon_env(tmp_path / "off") as env:
        loop_id, _rm, _saved = _prepare_saved_loop(env, [_phase(1, "Simple", ["app.py"])])
        _expect_loop_error(lambda: env.orch.enable_autonomy(loop_id), code="AUTONOMY_DISABLED", status=403)
        assert env.orch.autonomy_tick(loop_id) is False
        st = env.orch.get_autonomy_status(loop_id)
        assert st["feature_enabled"] is False
        assert st["active"] is False

    with daemon_env(tmp_path / "on", extra_config={"r27_unattended_enabled": True}) as env:
        loop_id, _rm, saved = _prepare_saved_loop(env, [_phase(1, "Simple", ["app.py"])])
        env.orch.autonomy_manager.wake = lambda *a, **k: None  # type: ignore[assignment]

        # Invalid transmission channel and mismatched authorized hashes are rejected.
        _expect_loop_error(
            lambda: env.orch.enable_autonomy(loop_id, issued_via="remote_mcp"),
            code="AUTONOMY_ISSUED_VIA_INVALID",
            status=400,
        )
        _expect_loop_error(
            lambda: env.orch.enable_autonomy(loop_id, authorized_plan_hash="deadbeef"),
            code="AUTONOMY_HASH_MISMATCH",
            status=409,
        )
        _expect_loop_error(
            lambda: env.orch.enable_autonomy(loop_id, keep_checkpoints=["unknown_checkpoint"]),
            code="AUTONOMY_CHECKPOINT_INVALID",
            status=400,
        )

        enabled = env.orch.enable_autonomy(loop_id, reason="test local enable")
        assert enabled["ok"] is True
        grant_id = enabled["grant_id"]
        assert grant_id.startswith("agrant_")
        grant = enabled["grant"]
        assert grant["status"] == "active"
        assert enabled["autonomy"]["active"] is True
        assert enabled["loop_state"]["state_rev"] >= 0

        # Duplicate enable is rejected while active; pause is immediate and idempotent.
        _expect_loop_error(lambda: env.orch.enable_autonomy(loop_id), code="AUTONOMY_ALREADY_ACTIVE", status=409)
        paused = env.orch.pause_autonomy(loop_id, reason="user pause")
        assert paused["ok"] is True
        assert paused["grant"]["status"] == "paused_user"
        paused_again = env.orch.pause_autonomy(loop_id, reason="again")
        assert paused_again.get("already_paused") is True
        assert env.orch.autonomy_tick(loop_id) is False
        _expect_loop_error(lambda: env.orch.enable_autonomy(loop_id), code="AUTONOMY_PAUSED_USE_RESUME", status=409)

        resumed = env.orch.resume_autonomy(loop_id, reason="resume")
        assert resumed["ok"] is True
        assert resumed["grant"]["status"] == "active"

        cancelled = env.orch.cancel_autonomy(loop_id, reason="stop")
        assert cancelled["ok"] is True
        assert cancelled["grant"]["status"] == "cancelled"
        assert cancelled["autonomy"]["active"] is False
        assert env.orch.autonomy_tick(loop_id) is False

        # A new grant may be created after terminal cancellation; revoke is also terminal.
        second = env.orch.enable_autonomy(loop_id, reason="second grant")
        assert second["grant_id"] != grant_id
        revoked = env.orch.revoke_autonomy(loop_id, reason="revoke")
        assert revoked["grant"]["status"] == "revoked"
        assert revoked["autonomy"]["active"] is False


def test_r27_unattended_chain_runs_plan_gate_to_accept_with_audit(tmp_path: Path) -> None:
    with daemon_env(tmp_path, extra_config={"r27_unattended_enabled": True}) as env:
        phase = _plan_phase_with_order(env)
        loop_id, rm, saved = _prepare_saved_loop(env, [phase])
        env.orch.autonomy_manager.wake = lambda *a, **k: None  # type: ignore[assignment]

        enabled = env.orch.enable_autonomy(loop_id, reason="run preset plan unattended")
        grant_id = enabled["grant_id"]

        _drive_autonomy(env, loop_id)

        st = env.orch.get_autonomy_status(loop_id)
        assert st["status"] == "completed", st
        assert st["active"] is False
        final_grant = grant_view(env.orch.store.get_latest_autonomy_grant(loop_id)) or {}
        assert final_grant["grant_id"] == grant_id
        assert final_grant["status"] == "completed"
        assert (final_grant.get("progress") or {}).get("accepted_phases") == 1
        assert (final_grant.get("progress") or {}).get("steps", 0) >= 5

        state = env.orch.get_loop_state(loop_id)
        phase_row = _phase_by_id(state, state["phases"][0]["phase_id"])
        assert phase_row["state"] == "PHASE_ACCEPTED"
        assert state["roadmap"]["status"] == "approved"
        # Workspace edit actually ran.
        assert (env.ws / "app.py").read_text(encoding="utf-8") == APP_WITH_MUL

        conn = sqlite3.connect(env.cfg.db_path)
        conn.row_factory = sqlite3.Row
        try:
            roadmap_row = conn.execute(
                "SELECT * FROM loop_roadmaps WHERE roadmap_id = ?", (rm,)
            ).fetchone()
            assert roadmap_row["status"] == "approved"
            assert int(roadmap_row["approved_by_user"] or 0) == 0

            orders = conn.execute(
                "SELECT * FROM loop_orders WHERE loop_run_id = ?", (loop_id,)
            ).fetchall()
            assert orders, "expected at least one staged order"
            order = orders[0]
            assert int(order["confirmed_by_user"] or 0) == 0
            assert order["auth_source"] == AUTONOMY_AUTH_SOURCE
            assert order["auth_grant_id"] == grant_id

            acc = conn.execute(
                "SELECT * FROM loop_acceptances WHERE phase_id = ?", (phase_row["phase_id"],)
            ).fetchone()
            assert acc is not None
            assert int(acc["user_confirmed"] or 0) == 0
            assert acc["auth_source"] == AUTONOMY_AUTH_SOURCE
            assert acc["auth_grant_id"] == grant_id
            assert acc["actor"] == "autonomy_driver"

            events = conn.execute(
                "SELECT event_type, payload_json FROM loop_events WHERE loop_run_id = ? ORDER BY event_id",
                (loop_id,),
            ).fetchall()
            event_types = {r["event_type"] for r in events}
            assert "autonomy_enabled" in event_types
            assert "autonomy_completed" in event_types
            step_events = [r for r in events if r["event_type"] == "autonomy_step_advanced"]
            assert step_events
            for row in step_events:
                payload = json.loads(row["payload_json"] or "{}")
                assert payload.get("auth_source") == AUTONOMY_AUTH_SOURCE
                assert payload.get("auth_grant_id") == grant_id
            # Never forge user confirmation flags.
            for row in events:
                payload = json.loads(row["payload_json"] or "{}")
                if row["event_type"].startswith("autonomy_"):
                    assert payload.get("user_confirmed") is not True
                    assert payload.get("confirmed_by_user") is not True
                    assert payload.get("auto_approved") is not True
        finally:
            conn.close()


def test_r27_drift_scope_checkpoints_kill_switch_and_blocker_classes(tmp_path: Path) -> None:
    assert len(BLOCKER_CLASSES) == 9
    assert set(BLOCKER_CLASSES) == {
        "AUTH_OR_CREDENTIAL_MISSING",
        "PRIVILEGE_OR_RISK_ESCALATION",
        "SCOPE_OR_PLAN_DRIFT",
        "DESTRUCTIVE_OR_IRREVERSIBLE",
        "AMBIGUITY_OR_CONFLICT",
        "RETRY_BUDGET_EXHAUSTED",
        "SECURITY_OR_POLICY_BLOCK",
        "USER_CHECKPOINT_HIT",
        "MAJOR_DECISION_REQUIRED",
    }

    with daemon_env(tmp_path, extra_config={"r27_unattended_enabled": True}) as env:
        loop_id, _rm, _saved = _prepare_saved_loop(env, [_phase(1, "No edits", ["app.py"])])
        env.orch.autonomy_manager.wake = lambda *a, **k: None  # type: ignore[assignment]

        enabled = env.orch.enable_autonomy(loop_id)
        grant_id = enabled["grant_id"]
        grant_row = env.orch.store.get_latest_autonomy_grant(loop_id)
        assert grant_row is not None

        # Scope violation helpers: expanded allowed files / risk escalation detected.
        expanded = env.orch._autonomy_scope_violation(
            grant_row,
            [
                {
                    "phase_id": "p_x",
                    "allowed_files_json": json.dumps(["other.py"]),
                    "risk_level": "low",
                    "mode_hint": "A",
                }
            ],
        )
        assert expanded and expanded["kind"] == "allowed_files_expanded"
        escalated = env.orch._autonomy_scope_violation(
            grant_row,
            [
                {
                    "phase_id": "p_x",
                    "allowed_files_json": json.dumps(["app.py"]),
                    "risk_level": "high",
                    "mode_hint": "A",
                }
            ],
        )
        assert escalated and escalated["kind"] == "risk_escalated"
        order_expanded = env.orch._autonomy_scope_violation(
            grant_row,
            [],
            {"allowed_files": ["block.py"], "mode": "A", "risk_level": "low"},
        )
        assert order_expanded and order_expanded["kind"] == "allowed_files_expanded"

        # Tick 1 approves roadmap automatically after Plan Gate PASS; tick 2 hits no-order blocker.
        for _ in range(6):
            st = env.orch.get_autonomy_status(loop_id)
            if st["status"] != "active":
                break
            env.orch.autonomy_tick(loop_id)
            env.orch.executor.wait_for_idle(10)
        st = env.orch.get_autonomy_status(loop_id)
        assert st["status"] == "paused_blocker", st
        blocker = (st.get("grant") or {}).get("blocker") or {}
        assert blocker.get("blocker_class") == "AMBIGUITY_OR_CONFLICT"
        assert blocker.get("code") == "NO_STAGED_ORDER"
        assert blocker.get("requires_reauth") is not True
        assert blocker.get("human_action_hint")

        # paused_blocker without reauth is resumable (new roadmap with executable edits avoids same blocker).
        resumed = env.orch.resume_autonomy(loop_id, confirm_checkpoint="high_risk_accept")
        assert resumed["ok"] is True
        assert resumed["grant"]["status"] == "active"
        confirmed_keys = (resumed["grant"].get("progress") or {}).get("confirmed_checkpoint_keys") or []
        assert "high_risk_accept" in confirmed_keys

        # Plan changes while active -> drift supersedes grant and requires local re-auth.
        saved2 = env.orch.save_roadmap(
            loop_id,
            _plan([_phase(1, "Changed plan", ["app.py"], notes="changed after grant")]),
        )
        assert saved2["ok"] is True
        env.orch.autonomy_tick(loop_id)
        drifted = env.orch.get_autonomy_status(loop_id)
        assert drifted["status"] == "superseded", drifted
        drift_blocker = (drifted.get("grant") or {}).get("blocker") or {}
        assert drift_blocker.get("blocker_class") == "SCOPE_OR_PLAN_DRIFT"
        assert drift_blocker.get("code") == "PLAN_OR_SCOPE_DRIFT"
        assert drift_blocker.get("requires_reauth") is True
        _expect_loop_error(
            lambda: env.orch.resume_autonomy(loop_id),
            code="AUTONOMY_REAUTH_REQUIRED",
            status=409,
        )

        # New local grant works for the new plan hash; kill switch immediately revokes it.
        enabled2 = env.orch.enable_autonomy(loop_id, reason="reauth new plan")
        assert enabled2["ok"] is True
        assert enabled2["grant_id"] != grant_id
        env.orch.on_kill_switch_changed(True)
        after_kill = env.orch.get_autonomy_status(loop_id)
        assert after_kill["status"] == "revoked", after_kill
        assert after_kill["active"] is False
        kill_blocker = (after_kill.get("grant") or {}).get("blocker") or {}
        assert kill_blocker.get("blocker_class") == "SECURITY_OR_POLICY_BLOCK"
        assert kill_blocker.get("code") == "KILL_SWITCH_ACTIVE"

        # Checkpoint hold: a high-risk phase pauses before acceptance when checkpoint is kept.
        with daemon_env(tmp_path / "checkpoint", extra_config={"r27_unattended_enabled": True}) as env2:
            high_phase = _plan_phase_with_order(env2, risk_level="high")
            loop2, _rm2, _saved2 = _prepare_saved_loop(env2, [high_phase])
            env2.orch.autonomy_manager.wake = lambda *a, **k: None  # type: ignore[assignment]
            env2.orch.enable_autonomy(
                loop2,
                keep_checkpoints=["high_risk_accept"],
            )
            _drive_autonomy(env2, loop2)
            st2 = env2.orch.get_autonomy_status(loop2)
            # High risk may have been escalated to critical or stayed high; either way checkpoint holds.
            assert st2["status"] == "paused_blocker", st2
            b2 = (st2.get("grant") or {}).get("blocker") or {}
            assert b2.get("blocker_class") == "USER_CHECKPOINT_HIT"
            assert b2.get("code") == "CHECKPOINT_HIGH_RISK_ACCEPT"
            assert b2.get("recoverable") is True

        # 8-class error mapping sanity check from the driver.
        mapping = {
            "PLAN_GATE_BLOCKED": "AMBIGUITY_OR_CONFLICT",
            "PLAN_OR_SCOPE_DRIFT": "SCOPE_OR_PLAN_DRIFT",
            "MERGE_CONFLICT": "DESTRUCTIVE_OR_IRREVERSIBLE",
            "KILL_SWITCH_ACTIVE": "SECURITY_OR_POLICY_BLOCK",
            "PRIVILEGE_OR_RISK_ESCALATION": "PRIVILEGE_OR_RISK_ESCALATION",
            "RETRY_BUDGET_EXHAUSTED": "RETRY_BUDGET_EXHAUSTED",
            "AUTH_TOKEN_MISSING": "AUTH_OR_CREDENTIAL_MISSING",
        }
        for code, expected in mapping.items():
            got_class, _reauth = env.orch._autonomy_error_to_blocker(code)
            assert got_class == expected


def test_r27_agent_and_remote_surfaces_are_local_only_for_grant_control(tmp_path: Path) -> None:
    with daemon_env(
        tmp_path,
        extra_config={
            "r27_unattended_enabled": True,
            "r29_plan_graph_enabled": True,
            "r30_plan_review_enabled": True,
        },
    ) as env:
        loop_id, _rm, _saved = _prepare_saved_loop(env, [_plan_phase_with_order(env)])
        env.orch.autonomy_manager.wake = lambda *a, **k: None  # type: ignore[assignment]
        ctrl = AgentControl(env.daemon)

        def expect_agent(fn, *, status: int, code: str) -> AgentControlError:
            with pytest.raises(AgentControlError) as ei:
                fn()
            err = ei.value
            assert err.status_code == status, f"{err.status_code} {err.code} {err.message}"
            assert err.code == code, f"expected {code}, got {err.code}: {err.message}"
            return err

        # Local-only autonomy grant mutations are rejected on agent surface.
        for action in ("enable_autonomy", "resume_autonomy", "revoke_autonomy", "update_autonomy_scope"):
            expect_agent(
                lambda a=action: ctrl.handle(
                    {
                        "action": a,
                        "advisor_session_id": env.adv_id,
                        "loop_run_id": loop_id,
                        "params": {},
                    }
                ),
                status=403,
                code="AUTONOMY_LOCAL_ONLY",
            )
        # Local-only review decision and graph override.
        for action in ("plan_review_decision", "plan_graph_override"):
            expect_agent(
                lambda a=action: ctrl.handle(
                    {
                        "action": a,
                        "advisor_session_id": env.adv_id,
                        "loop_run_id": loop_id,
                        "params": {},
                    }
                ),
                status=403,
                code="ACTION_NOT_ALLOWED",
            )
        # Agent surface cannot supply user_confirmed/auto_approved flags.
        expect_agent(
            lambda: ctrl.handle(
                {
                    "action": "confirm_order",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "params": {"user_confirmed": True},
                }
            ),
            status=403,
            code="REMOTE_MUTATION_FORBIDDEN",
        )

        # Agent may read autonomy status and pause/cancel, but never enable/resume.
        status_res = ctrl.handle(
            {
                "action": "autonomy_status",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        assert status_res["ok"] is True
        assert status_res["feature_enabled"] is True

        enabled = env.orch.enable_autonomy(loop_id)
        assert enabled["ok"] is True
        paused = ctrl.handle(
            {
                "action": "pause_autonomy",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"reason": "agent cannot continue safely"},
            }
        )
        assert paused["ok"] is True
        assert paused["grant"]["status"] == "paused_user"
        # Agent cannot resume via confirm/auto flag either.
        expect_agent(
            lambda: ctrl.handle(
                {
                    "action": "resume_autonomy",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "params": {"auto_approved": True},
                }
            ),
            status=403,
            code="AUTONOMY_LOCAL_ONLY",
        )
        cancelled = ctrl.handle(
            {
                "action": "cancel_autonomy",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"reason": "agent cancels"},
            }
        )
        assert cancelled["ok"] is True
        assert cancelled["grant"]["status"] == "cancelled"

        # Remote MCP tool catalog stays at 12 tools and cannot enable/resume/revoke.
        assert len(REMOTE_TOOL_NAMES) == 23
        assert "enable_autonomy" not in REMOTE_TOOL_NAMES
        svc = RemoteToolService(env.daemon)
        assert svc is not None
        denied = env.svc.loop_write_op(
            action="enable_autonomy",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert denied.get("ok") is False
        assert (denied.get("error") or denied.get("error_code")) == "ACTION_NOT_ALLOWED"
        denied_resume = env.svc.loop_write_op(
            action="resume_autonomy",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert denied_resume.get("ok") is False
        assert (denied_resume.get("error") or denied_resume.get("error_code")) == "ACTION_NOT_ALLOWED"
        # Extra flag injection is rejected over remote MCP as well.
        injected = env.svc.loop_write_op(
            action="pause_autonomy",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            user_confirmed=True,
        )
        assert injected.get("ok") is False
        assert (injected.get("error") or injected.get("error_code")) == "REMOTE_MUTATION_FORBIDDEN"

        # Remote read of autonomy status works and remote pause is allowed on active grant.
        status_read = env.svc.loop_read_op(
            action="autonomy_status",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert status_read.get("ok") is True
        assert status_read.get("feature_enabled") is True
        enabled2 = env.orch.enable_autonomy(loop_id)
        assert enabled2["ok"] is True
        remote_pause = env.svc.loop_write_op(
            action="pause_autonomy",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            reason="remote pause allowed",
        )
        assert remote_pause.get("ok") is True
        assert remote_pause["grant"]["status"] == "paused_user"
