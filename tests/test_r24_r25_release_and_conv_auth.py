"""R24/R25 tests: combined approve-and-release, release arm, and phase-scoped conversation auth."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from daemon.db import Database
from daemon.loop_orchestrator import LoopError
from daemon.loop_store import LoopStore
from test_r15_loop_mvp import (
    _enter_deep,
    _expect_error,
    _make_order,
    _phase,
    _phase_by_id,
    _plan,
    _replace_exact,
    _sha,
    _start_loop,
    _submit_gate_verdict,
    _wait_idle,
    r15_daemon,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _prepared_loop(env, phases, *, goal="Implement math helpers", pass_plan=True):
    _enter_deep(env)
    loop_id = _start_loop(env, goal)
    saved = env.orch.save_roadmap(loop_id, _plan(phases, root_goal=goal))
    assert saved["ok"] is True
    rm = saved["roadmap_id"]
    task = saved.get("plan_gate_task_id")
    assert rm and task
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
    return loop_id, saved


def _app_replace_order(env):
    return _make_order(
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


def test_r24_migration_007_creates_phase_grants_and_release_arm_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "r24_mig.sqlite3"
    db = Database(db_path)
    try:
        assert db.schema_version == 15
        tables = {
            row[0]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "loop_phase_grants" in tables
        rm_cols = {row[1] for row in db._conn.execute("PRAGMA table_info(loop_roadmaps)")}
        assert {
            "release_armed",
            "armed_phase_id",
            "armed_roadmap_version",
            "armed_scope_hash",
            "armed_idempotency_key",
            "armed_at",
            "armed_expires_at",
            "armed_risk_level",
            "armed_allowed_files_json",
            "armed_base_scope_hash",
            "armed_result_json",
        }.issubset(rm_cols)
        grant_cols = {
            row[1] for row in db._conn.execute("PRAGMA table_info(loop_phase_grants)")
        }
        assert {
            "grant_id",
            "loop_run_id",
            "roadmap_id",
            "phase_id",
            "phase_seq",
            "status",
            "source",
            "actor",
            "summary",
            "allowed_actions_json",
            "user_confirmed",
            "granted_at",
            "granted_by_session",
            "consumed_at",
            "revoked_at",
            "revoked_reason",
            "audit_json",
        }.issubset(grant_cols)
    finally:
        db.close()

    reopened = Database(db_path)
    try:
        assert reopened.schema_version == 15
        assert LoopStore(reopened).list_phase_grants("loop_missing") == []
    finally:
        reopened.close()


def test_r24_approve_and_release_gating_branches_idempotency_and_cancel_arm(
    tmp_path: Path,
) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, saved = _prepared_loop(
            env,
            [
                _phase(1, "Add mul", ["app.py"]),
                _phase(2, "Follow up", ["app.py"], depends_on=[1]),
            ],
            pass_plan=False,
        )
        rm = saved["roadmap_id"]
        task = saved["plan_gate_task_id"]
        state = env.orch.get_loop_state(loop_id)
        version = state["roadmap"]["version"]
        snap = state["roadmap"]["snapshot_hash"]
        assert snap

        _expect_error(
            lambda: env.orch.approve_and_release_roadmap(
                loop_id, roadmap_id=rm, user_confirmed=False
            ),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        _expect_error(
            lambda: env.orch.approve_and_release_roadmap(
                loop_id, roadmap_id=rm, user_confirmed=True
            ),
            ("PLAN_GATE_NOT_READY",),
        )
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

        _expect_error(
            lambda: env.orch.approve_and_release_roadmap(
                loop_id,
                roadmap_id=rm,
                expected_version=version + 5,
                user_confirmed=True,
            ),
            ("ROADMAP_VERSION_CONFLICT",),
        )
        _expect_error(
            lambda: env.orch.approve_and_release_roadmap(
                loop_id,
                roadmap_id=rm,
                expected_snapshot_hash="definitely-mismatch",
                user_confirmed=True,
            ),
            ("ROADMAP_SNAPSHOT_MISMATCH",),
        )

        # Branch 1: no staged order -> approve + one-time 30-minute release arm.
        res = env.orch.approve_and_release_roadmap(
            loop_id,
            roadmap_id=rm,
            expected_version=version,
            expected_snapshot_hash=snap,
            user_confirmed=True,
            reason="combined test",
        )
        assert res["ok"] is True
        assert res["result"] == "approved_waiting_order"
        assert res["release_armed"] is True
        assert res["release_arm"]["armed"] is True
        assert res["release_arm"]["expires_at"]
        assert res["roadmap"]["status"] == "approved"
        assert res["roadmap"]["approved_by_user"] is True
        assert res["order_pending_confirm"] is True

        replay = env.orch.approve_and_release_roadmap(
            loop_id,
            roadmap_id=rm,
            expected_version=version,
            expected_snapshot_hash=snap,
            user_confirmed=True,
        )
        assert replay.get("idempotent_replay") is True
        assert replay["result"] == "approved_waiting_order"

        _expect_error(
            lambda: env.orch.cancel_release_arm(
                loop_id, roadmap_id=rm, user_confirmed=False
            ),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        cancelled = env.orch.cancel_release_arm(
            loop_id, roadmap_id=rm, user_confirmed=True
        )
        assert cancelled["cancelled"] is True
        assert cancelled["release_arm"]["armed"] is False
        again = env.orch.cancel_release_arm(
            loop_id, roadmap_id=rm, user_confirmed=True
        )
        assert again["cancelled"] is False
        assert again["result"] == "not_armed"

        # Branch 2: staged order present -> approve + immediate atomic release.
        p1 = next(p["phase_id"] for p in res["phases"] if p["phase_seq"] == 1)
        staged = env.orch.stage_order(loop_id, p1, _app_replace_order(env))
        assert staged["ok"] is True
        order_id = staged["order_id"]
        released = env.orch.approve_and_release_roadmap(
            loop_id,
            roadmap_id=rm,
            expected_version=version,
            expected_snapshot_hash=snap,
            order_id=order_id,
            user_confirmed=True,
            reason="atomic release",
        )
        assert released["ok"] is True
        assert released["result"] == "approved_and_started"
        assert released["order_id"] == order_id
        assert released["order_pending_confirm"] is False
        assert released["released_by_combined_approval"] is True
        _wait_idle(env)
        after = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(after, p1)["state"] == "TESTS_PASSED"
        assert (after.get("release_arm") or {}).get("armed") is False

        replay_started = env.orch.approve_and_release_roadmap(
            loop_id,
            roadmap_id=rm,
            expected_version=version,
            expected_snapshot_hash=snap,
            order_id=order_id,
            user_confirmed=True,
        )
        assert replay_started.get("idempotent_replay") is True
        assert replay_started["result"] == "approved_and_started"


def test_r25_conversation_authorization_grant_reuse_phase_boundary_and_revocation(
    tmp_path: Path,
) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, saved = _prepared_loop(
            env,
            [
                _phase(1, "Add mul", ["app.py"]),
                _phase(2, "Follow up", ["app.py"], depends_on=[1]),
            ],
            pass_plan=True,
        )
        rm = saved["roadmap_id"]
        state = env.orch.get_loop_state(loop_id)
        p1 = next(p["phase_id"] for p in state["phases"] if p["phase_seq"] == 1)
        p2 = next(p["phase_id"] for p in state["phases"] if p["phase_seq"] == 2)
        version = state["roadmap"]["version"]
        snap = state["roadmap"]["snapshot_hash"]

        # Unauthorized remote/service call still rejected with authorization hint.
        svc_err = env.svc.loop_write_op(
            action="approve_and_release",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
        )
        assert svc_err["ok"] is False
        assert svc_err["error_code"] == "ACTION_NOT_ALLOWED"
        assert svc_err.get("requires_conversation_authorization") is True
        auth_req = svc_err.get("authorization_request") or {}
        assert auth_req.get("policy") == "one_authorization_per_phase"
        assert auth_req.get("pending_action") == "approve_and_release"
        assert auth_req.get("phase_id") == p1

        # Stale valve keys are still rejected at the contract boundary.
        _expect_error(
            lambda: env.orch.handle_write_op(
                "approve_and_release",
                loop_run_id=loop_id,
                advisor_session_id=env.adv_id,
                conversation_authorized=True,
                authorization_summary="x",
                user_confirmed=True,
            ),
            ("REMOTE_MUTATION_FORBIDDEN",),
        )
        _expect_error(
            lambda: env.orch.handle_write_op(
                "approve_and_release",
                loop_run_id=loop_id,
                advisor_session_id=env.adv_id,
                conversation_authorized=True,
            ),
            ("AUTHORIZATION_SUMMARY_REQUIRED",),
        )
        err, codes = _expect_error(
            lambda: env.orch.handle_write_op(
                "approve_and_release",
                loop_run_id=loop_id,
                advisor_session_id=env.adv_id,
            ),
            ("ACTION_NOT_ALLOWED",),
        )
        assert "ACTION_NOT_ALLOWED" in codes
        assert (err.details or {}).get("requires_conversation_authorization") is True

        # No-loop state also exposes the phase_authorization shape.
        _enter_deep(env)
        fresh_loop = _start_loop(env, "no roadmap yet")
        no_rm = env.orch.get_loop_state(fresh_loop)
        assert no_rm["phase_authorization"]["policy"] == "one_authorization_per_phase"
        assert no_rm["phase_authorization"]["has_active_grant"] is False

        # Authorized combined call in normal conversation: service plumbing works.
        out = env.svc.loop_write_op(
            action="approve_and_release",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            roadmap_id=rm,
            expected_version=version,
            expected_snapshot_hash=snap,
            phase_id=p1,
            conversation_authorized=True,
            authorization_summary="阶段 P1：批准并放行 1 个文件，风险 low，同阶段后续操作不再重复授权",
        )
        assert out["ok"] is True, out
        assert out["result"] == "approved_waiting_order"
        assert out["conversation_authorized"] is True
        assert out["requires_user_confirmation"] is False
        grant = out["phase_authorization_grant"]
        assert grant["status"] == "ACTIVE" and grant["active"] is True
        assert grant["phase_id"] == p1
        assert grant["source"] == "antigravity_conversation"
        assert set(grant["allowed_actions"]) >= {
            "approve_and_release",
            "confirm_order",
            "request_diff_gate",
            "accept_phase",
        }
        assert out["phase_authorization"]["has_active_grant"] is True
        assert out["phase_authorization"]["grant"]["grant_id"] == grant["grant_id"]

        # Staging the order consumes the release arm; phase grant stays active.
        staged = env.orch.stage_order(loop_id, p1, _app_replace_order(env))
        assert staged["ok"] is True
        _wait_idle(env)
        st = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(st, p1)["state"] == "TESTS_PASSED"
        assert (st.get("release_arm") or {}).get("armed") is False
        assert st["phase_authorization"]["has_active_grant"] is True

        # Same-phase reuse: request_diff_gate needs no fresh authorization/summary.
        dg = env.orch.handle_write_op(
            "request_diff_gate",
            loop_run_id=loop_id,
            phase_id=p1,
            advisor_session_id=env.adv_id,
        )
        assert dg["ok"] is True
        assert dg["conversation_authorized"] is True
        assert dg["requires_user_confirmation"] is False
        assert dg["task_id"]
        _submit_gate_verdict(
            env,
            dg["task_id"],
            verdict="PASS",
            gate_type="diff",
            target_id=p1,
            recommendation="approve",
            advice="diff ok",
        )

        # Same-phase reuse: accept_phase consumes the phase grant.
        acc = env.orch.handle_write_op(
            "accept_phase",
            loop_run_id=loop_id,
            phase_id=p1,
            advisor_session_id=env.adv_id,
            diff_gate_verdict="PASS",
        )
        assert acc["ok"] is True
        assert acc["phase_id"] == p1
        assert isinstance(acc.get("phase_authorization_closed"), list)
        assert len(acc["phase_authorization_closed"]) >= 1
        st_accepted = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(st_accepted, p1)["state"] == "PHASE_ACCEPTED"
        assert st_accepted["phase_authorization"]["has_active_grant"] is False
        consumed = env.orch.store.get_latest_phase_grant(
            loop_id, rm, p1, active_only=False
        )
        assert consumed["status"] == "CONSUMED"
        assert consumed["consumed_at"]

        # Crossing to P2 requires fresh authorization.
        err_p2, _ = _expect_error(
            lambda: env.orch.handle_write_op(
                "request_diff_gate",
                loop_run_id=loop_id,
                phase_id=p2,
                advisor_session_id=env.adv_id,
            ),
            ("ACTION_NOT_ALLOWED",),
        )
        req_p2 = (err_p2.details or {}).get("authorization_request") or {}
        assert req_p2.get("phase_id") == p2
        assert req_p2.get("has_active_grant") is False

        out2 = env.orch.handle_write_op(
            "approve_and_release",
            loop_run_id=loop_id,
            advisor_session_id=env.adv_id,
            phase_id=p2,
            conversation_authorized=True,
            authorization_summary="阶段 P2：新阶段重新授权放行",
        )
        assert out2["ok"] is True
        assert out2["phase_id"] == p2
        grant2 = out2["phase_authorization_grant"]
        assert grant2["phase_id"] == p2 and grant2["active"] is True

        # Scope/risk change invalidates the active phase grant.
        env.orch.store.update_phase(
            p2,
            allowed_files_json=json.dumps(["app.py", "other.py"]),
            risk_level="high",
        )
        _expect_error(
            lambda: env.orch.handle_write_op(
                "request_diff_gate",
                loop_run_id=loop_id,
                phase_id=p2,
                advisor_session_id=env.adv_id,
            ),
            ("ACTION_NOT_ALLOWED",),
        )
        stale_grant = env.orch.store.get_latest_phase_grant(
            loop_id, rm, p2, active_only=False
        )
        assert stale_grant["status"] == "REVOKED"
        assert stale_grant["revoked_reason"] == "SCOPE_OR_RISK_CHANGED"

        # Fresh authorization -> cancel_release_arm revokes the phase grant too.
        out3 = env.orch.handle_write_op(
            "approve_and_release",
            loop_run_id=loop_id,
            advisor_session_id=env.adv_id,
            phase_id=p2,
            conversation_authorized=True,
            authorization_summary="阶段 P2：再次授权以测试撤销",
        )
        assert out3["ok"] is True
        gid3 = out3["phase_authorization_grant"]["grant_id"]
        cancel = env.orch.cancel_release_arm(loop_id, user_confirmed=True)
        assert cancel["cancelled"] is True
        assert len(cancel["phase_authorization_revoked"]) >= 1
        assert env.orch.store.get_phase_grant(gid3)["status"] == "REVOKED"

        # Explicit revoke_phase_authorization requires local confirmation.
        out4 = env.orch.handle_write_op(
            "approve_and_release",
            loop_run_id=loop_id,
            advisor_session_id=env.adv_id,
            phase_id=p2,
            conversation_authorized=True,
            authorization_summary="阶段 P2：再次授权以测试显式撤销",
        )
        assert out4["ok"] is True
        _expect_error(
            lambda: env.orch.revoke_phase_authorization(
                loop_id, phase_id=p2, user_confirmed=False
            ),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        revoked = env.orch.revoke_phase_authorization(
            loop_id, phase_id=p2, user_confirmed=True, reason="manual revoke"
        )
        assert revoked["ok"] is True
        assert revoked["revoked_count"] >= 1
        assert revoked["phase_authorization"]["has_active_grant"] is False
        _expect_error(
            lambda: env.orch.handle_write_op(
                "request_diff_gate",
                loop_run_id=loop_id,
                phase_id=p2,
                advisor_session_id=env.adv_id,
            ),
            ("ACTION_NOT_ALLOWED",),
        )

        # Kill switch still blocks conversation-authorized writes.
        env.daemon.kill_switch.set_paused(True)
        try:
            _expect_error(
                lambda: env.orch.handle_write_op(
                    "approve_and_release",
                    loop_run_id=loop_id,
                    advisor_session_id=env.adv_id,
                    phase_id=p2,
                    conversation_authorized=True,
                    authorization_summary="kill switch check",
                ),
                ("WRITES_PAUSED",),
            )
        finally:
            env.daemon.kill_switch.set_paused(False)


def test_r25_confirm_order_conversation_auth_creates_phase_grant(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        _enter_deep(env)
        loop_id = _start_loop(env)
        saved = env.orch.save_roadmap(loop_id, _plan([_phase(1, "Add mul", ["app.py"])]))
        approved = env.orch.approve_roadmap(
            loop_id, roadmap_id=saved["roadmap_id"], user_confirmed=True
        )
        p1 = approved["phases"][0]["phase_id"]
        staged = env.orch.stage_order(loop_id, p1, _app_replace_order(env))
        assert staged["ok"] is True
        order_id = staged["order_id"]

        _expect_error(
            lambda: env.orch.handle_write_op(
                "confirm_order",
                loop_run_id=loop_id,
                order_id=order_id,
                advisor_session_id=env.adv_id,
            ),
            ("ACTION_NOT_ALLOWED",),
        )
        out = env.orch.handle_write_op(
            "confirm_order",
            loop_run_id=loop_id,
            order_id=order_id,
            advisor_session_id=env.adv_id,
            conversation_authorized=True,
            authorization_summary="阶段 P1：确认放行当前工单执行",
        )
        assert out["ok"] is True
        assert out["conversation_authorized"] is True
        assert out["requires_user_confirmation"] is False
        grant = out["phase_authorization_grant"]
        assert grant["phase_id"] == p1 and grant["active"] is True
        assert "confirm_order" in grant["allowed_actions"]
        _wait_idle(env)
        st = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(st, p1)["state"] == "TESTS_PASSED"
        assert st["phase_authorization"]["has_active_grant"] is True


def test_r24_r25_static_bridge_and_mcp_wiring() -> None:
    main_src = (REPO_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    for marker in (
        'elif action == "approve_and_release":',
        'elif action == "cancel_release_arm":',
        'elif action == "cancel_phase_authorization":',
        "orch.approve_and_release_roadmap(",
        "orch.cancel_release_arm(",
        "orch.revoke_phase_authorization(",
        "bundle_version",
    ):
        assert marker in main_src, f"main.py missing {marker}"

    mcp_src = (REPO_ROOT / "daemon" / "remote_mcp.py").read_text(encoding="utf-8")
    for marker in (
        "conversation_authorized",
        "authorization_summary",
        "expected_snapshot_hash",
    ):
        assert marker in mcp_src, f"remote_mcp.py missing {marker}"
