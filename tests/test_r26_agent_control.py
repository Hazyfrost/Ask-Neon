"""R26 tests: local agent-control surface (advisor_control + expanded advisor_loop_op)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from daemon.agent_control import AgentControl, AgentControlError
from daemon.main import create_local_app
from test_r15_loop_mvp import (
    _enter_deep,
    _make_order,
    _phase,
    _phase_by_id,
    _plan,
    _replace_exact,
    _start_loop,
    _submit_gate_verdict,
    _wait_idle,
    r15_daemon,
)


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


def _expect_agent_error(fn, *, status: int, code: str) -> AgentControlError:
    with pytest.raises(AgentControlError) as ei:
        fn()
    err = ei.value
    assert err.status_code == status, f"expected status {status}, got {err.status_code}: {err.code} {err.message}"
    assert err.code == code, f"expected code {code}, got {err.code}: {err.message}"
    return err


def test_r26_http_control_status_sessions_upload_and_security_guards(tmp_path: Path) -> None:
    with r15_daemon(tmp_path, startup=True) as env:
        runtime = json.loads((env.home / "runtime.json").read_text(encoding="utf-8"))
        headers = {"Authorization": f"Bearer {runtime['local_token']}"}
        client = TestClient(
            create_local_app(env.daemon),
            base_url=f"http://127.0.0.1:{env.cfg.local_port}",
        )
        try:
            health = client.post("/api/mcp/advisor_control", json={"action": "health"}, headers=headers)
            assert health.status_code == 200, health.text
            assert health.json()["ok"] is True
            assert health.json()["daemon_online"] is True

            status = client.post("/api/mcp/advisor_control", json={"action": "status"}, headers=headers)
            assert status.status_code == 200, status.text
            status_data = status.json()
            assert "active_session_id" in status_data
            assert "bridge_connected" in status_data
            assert "queue_state" in status_data

            workspaces = client.post(
                "/api/mcp/advisor_control", json={"action": "workspaces"}, headers=headers
            )
            assert workspaces.status_code == 200, workspaces.text
            assert workspaces.json()["ok"] is True
            assert any(
                item.get("path") == env.cfg.allowed_workspaces[0]
                for item in workspaces.json()["workspaces"]
            )

            sessions = client.post(
                "/api/mcp/advisor_control", json={"action": "sessions"}, headers=headers
            )
            assert sessions.status_code == 200, sessions.text
            assert sessions.json()["ok"] is True

            state = client.post(
                "/api/mcp/advisor_control",
                json={"action": "session_state", "advisor_session_id": env.adv_id},
                headers=headers,
            )
            assert state.status_code == 200, state.text
            state_data = state.json()
            assert state_data["ok"] is True
            assert state_data["session"]["advisor_session_id"] == env.adv_id
            assert "queue_state" in state_data["session"]

            messages = client.post(
                "/api/mcp/advisor_control",
                json={"action": "messages", "advisor_session_id": env.adv_id, "params": {"limit": 10}},
                headers=headers,
            )
            assert messages.status_code == 200, messages.text
            assert messages.json()["ok"] is True
            assert isinstance(messages.json()["messages"], list)

            queue = client.post(
                "/api/mcp/advisor_control", json={"action": "queue_state"}, headers=headers
            )
            assert queue.status_code == 200, queue.text
            assert queue.json()["ok"] is True
            assert queue.json()["queue_length"] == 0

            hooks = client.post(
                "/api/mcp/advisor_control",
                json={"action": "hooks_status", "advisor_session_id": env.adv_id},
                headers=headers,
            )
            assert hooks.status_code == 200, hooks.text
            assert hooks.json()["ok"] is True
            assert hooks.json()["auto_submit_mode"]

            perms = client.post(
                "/api/mcp/advisor_control", json={"action": "permission_rules"}, headers=headers
            )
            assert perms.status_code == 200, perms.text
            assert perms.json()["ok"] is True

            handoffs = client.post(
                "/api/mcp/advisor_control", json={"action": "handoffs"}, headers=headers
            )
            assert handoffs.status_code == 200, handoffs.text
            assert handoffs.json()["ok"] is True

            tunnel = client.post(
                "/api/mcp/advisor_control", json={"action": "tunnel_status"}, headers=headers
            )
            assert tunnel.status_code == 200, tunnel.text
            assert tunnel.json()["ok"] is True

            pin = client.post(
                "/api/mcp/advisor_control", json={"action": "remote_pin_get"}, headers=headers
            )
            assert pin.status_code == 403, pin.text
            assert pin.json()["local_only"] is True

            invalid = client.post(
                "/api/mcp/advisor_control", json={"action": "no_such_action"}, headers=headers
            )
            assert invalid.status_code == 400, invalid.text
            assert invalid.json()["error"] == "INVALID_ACTION"

            # Local valve keys must be rejected both at top level and inside params.
            top_valve = client.post(
                "/api/mcp/advisor_control",
                json={"action": "approve_and_release", "user_confirmed": True},
                headers=headers,
            )
            assert top_valve.status_code == 403, top_valve.text
            assert top_valve.json()["error"] == "REMOTE_MUTATION_FORBIDDEN"
            assert "user_confirmed" in top_valve.json().get("forbidden_keys", [])

            nested_valve = client.post(
                "/api/mcp/advisor_control",
                json={"action": "set_paused_writes", "params": {"auto_approved": True}},
                headers=headers,
            )
            assert nested_valve.status_code == 403, nested_valve.text
            assert nested_valve.json()["error"] == "REMOTE_MUTATION_FORBIDDEN"
            assert "auto_approved" in nested_valve.json().get("forbidden_keys", [])

            unknown_key = client.post(
                "/api/mcp/advisor_control",
                json={
                    "action": "save_roadmap",
                    "advisor_session_id": env.adv_id,
                    "workspace_path": str(env.ws),
                    "params": {"bogus": 1},
                },
                headers=headers,
            )
            assert unknown_key.status_code == 400, unknown_key.text
            assert unknown_key.json()["error"] == "INVALID_REQUEST"
            assert "bogus" in unknown_key.json().get("unexpected_keys", [])

            no_auth = client.post(
                "/api/mcp/advisor_control",
                json={"action": "audit_logs_cleanup"},
                headers=headers,
            )
            assert no_auth.status_code == 403, no_auth.text
            assert no_auth.json()["error"] == "ACTION_NOT_ALLOWED"
            assert no_auth.json().get("requires_conversation_authorization") is True
            assert no_auth.json()["authorization_request"]["policy"] == "conversation_explicit_authorization"

            no_summary = client.post(
                "/api/mcp/advisor_control",
                json={
                    "action": "audit_logs_cleanup",
                    "conversation_authorized": True,
                    "authorization_summary": "",
                },
                headers=headers,
            )
            assert no_summary.status_code == 400, no_summary.text
            assert no_summary.json()["error"] == "AUTHORIZATION_SUMMARY_REQUIRED"

            escape = client.post(
                "/api/mcp/advisor_control",
                json={
                    "action": "upload_attachment",
                    "advisor_session_id": env.adv_id,
                    "workspace_path": str(env.ws),
                    "params": {"path": str(tmp_path / "outside.txt")},
                },
                headers=headers,
            )
            assert escape.status_code == 403, escape.text
            assert escape.json()["error"] == "PATH_ESCAPE"

            upload = client.post(
                "/api/mcp/advisor_control",
                json={
                    "action": "upload_attachment",
                    "advisor_session_id": env.adv_id,
                    "workspace_path": str(env.ws),
                    "params": {"path": "app.py", "mime": "text/plain"},
                },
                headers=headers,
            )
            assert upload.status_code == 200, upload.text
            upload_data = upload.json()
            assert upload_data["ok"] is False
            assert upload_data["error"] == "BRIDGE_OFFLINE"

            tunnel_start = client.post(
                "/api/mcp/advisor_control", json={"action": "tunnel_start"}, headers=headers
            )
            assert tunnel_start.status_code == 403, tunnel_start.text
            assert tunnel_start.json()["error"] == "ACTION_NOT_ALLOWED"

            pause = client.post(
                "/api/mcp/advisor_control",
                json={"action": "set_paused_writes", "params": {"paused": True}},
                headers=headers,
            )
            assert pause.status_code == 200, pause.text
            assert pause.json()["paused_writes"] is True
            assert env.daemon.kill_switch.is_paused() is True

            resume_denied = client.post(
                "/api/mcp/advisor_control",
                json={"action": "set_paused_writes", "params": {"paused": False}},
                headers=headers,
            )
            assert resume_denied.status_code == 403, resume_denied.text
            assert resume_denied.json()["error"] == "ACTION_NOT_ALLOWED"

            # Not even with the user's say-so: releasing is done in the local UI.
            resume = client.post(
                "/api/mcp/advisor_control",
                json={
                    "action": "set_paused_writes",
                    "params": {"paused": False},
                    "conversation_authorized": True,
                    "authorization_summary": "恢复写入：用户在对话中确认解除急停",
                },
                headers=headers,
            )
            assert resume.status_code == 403, resume.text
            assert resume.json()["local_only"] is True
            assert env.daemon.kill_switch.is_paused() is True
            env.daemon.set_paused_writes(False)

            # Local loop_op bridge keeps working for read and write.
            enter = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "write",
                    "action": "set_collab_mode",
                    "workspace_path": str(env.ws),
                    "advisor_session_id": env.adv_id,
                    "mode": "deep",
                },
                headers=headers,
            )
            assert enter.status_code == 200, enter.text
            assert enter.json()["collab_mode"] == "deep"

            start = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "write",
                    "action": "start_loop",
                    "workspace_path": str(env.ws),
                    "advisor_session_id": env.adv_id,
                    "root_goal": "HTTP loop via local agent bridge",
                },
                headers=headers,
            )
            assert start.status_code == 200, start.text
            loop_id = start.json()["loop"]["loop_run_id"]
            assert loop_id

            read_state = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "read",
                    "action": "get_state",
                    "workspace_path": str(env.ws),
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                },
                headers=headers,
            )
            assert read_state.status_code == 200, read_state.text
            assert read_state.json()["loop_run_id"] == loop_id

            # Local loop_op still rejects local valve keys.
            valve_write = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "write",
                    "action": "approve_and_release",
                    "workspace_path": str(env.ws),
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "user_confirmed": True,
                },
                headers=headers,
            )
            assert valve_write.status_code == 403, valve_write.text
            assert valve_write.json()["error"] == "REMOTE_MUTATION_FORBIDDEN"
        finally:
            try:
                env.daemon.kill_switch.set_paused(False)
            except Exception:
                pass


def test_r26_agent_control_full_loop_grant_reuse_and_abort(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        ctrl = AgentControl(env.daemon)

        entered = ctrl.handle(
            {
                "action": "set_collab_mode",
                "advisor_session_id": env.adv_id,
                "workspace_path": str(env.ws),
                "params": {"mode": "deep"},
            }
        )
        assert entered["ok"] is True
        assert entered["collab_mode"] == "deep"

        started = ctrl.handle(
            {
                "action": "start_loop",
                "advisor_session_id": env.adv_id,
                "workspace_path": str(env.ws),
                "params": {"root_goal": "Implement full R26 loop"},
            }
        )
        assert started["ok"] is True
        assert started["collab_mode"] == "deep"
        loop_id = started["loop"]["loop_run_id"]

        state = ctrl.handle(
            {
                "action": "get_state",
                "category": "loop_read",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        assert state["ok"] is True
        assert state["loop_run_id"] == loop_id

        saved = ctrl.handle(
            {
                "action": "save_roadmap",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {
                    "plan": _plan(
                        [
                            _phase(1, "Add mul", ["app.py"]),
                            _phase(2, "Follow up", ["app.py"], depends_on=[1]),
                        ],
                        root_goal="Implement full R26 loop",
                    )
                },
            }
        )
        assert saved["ok"] is True
        rm = saved["roadmap_id"]
        gate_task = saved["plan_gate_task_id"]
        assert rm and gate_task

        verdict, _ = _submit_gate_verdict(
            env,
            gate_task,
            verdict="PASS",
            gate_type="plan",
            target_id=rm,
            recommendation="approve",
            advice="plan passed via agent control test",
        )
        assert verdict["verdict"] == "PASS"

        state = ctrl.handle(
            {
                "action": "get_state",
                "category": "loop_read",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        p1 = next(p["phase_id"] for p in state["phases"] if p["phase_seq"] == 1)
        p2 = next(p["phase_id"] for p in state["phases"] if p["phase_seq"] == 2)
        version = state["roadmap"]["version"]
        snap = state["roadmap"]["snapshot_hash"]

        events = ctrl.handle(
            {
                "action": "get_events",
                "category": "loop_read",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"limit": 10},
            }
        )
        assert events["ok"] is True
        assert events["action"] == "get_events"
        assert isinstance(events.get("events", []), list)

        err = _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "approve_and_release",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "roadmap_id": rm,
                    "phase_id": p1,
                    "expected_version": version,
                    "expected_snapshot_hash": snap,
                }
            ),
            status=403,
            code="ACTION_NOT_ALLOWED",
        )
        assert err.details.get("requires_conversation_authorization") is True
        auth_req = err.details.get("authorization_request") or {}
        assert auth_req.get("policy") == "one_authorization_per_phase"
        assert auth_req.get("pending_action") == "approve_and_release"
        assert auth_req.get("phase_id") == p1

        _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "approve_and_release",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "roadmap_id": rm,
                    "phase_id": p1,
                    "expected_version": version,
                    "expected_snapshot_hash": snap,
                    "conversation_authorized": True,
                    "authorization_summary": "",
                }
            ),
            status=400,
            code="AUTHORIZATION_SUMMARY_REQUIRED",
        )

        valve = _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "approve_and_release",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "params": {"user_confirmed": True},
                }
            ),
            status=403,
            code="REMOTE_MUTATION_FORBIDDEN",
        )
        assert "user_confirmed" in valve.details.get("forbidden_keys", [])

        combined = ctrl.handle(
            {
                "action": "approve_and_release",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "roadmap_id": rm,
                "phase_id": p1,
                "expected_version": version,
                "expected_snapshot_hash": snap,
                "conversation_authorized": True,
                "authorization_summary": "阶段 P1：批准并放行 1 个文件，风险 low，同阶段后续操作不再重复授权",
            }
        )
        assert combined["ok"] is True
        assert combined["result"] == "approved_waiting_order"
        assert combined["conversation_authorized"] is True
        assert combined["requires_user_confirmation"] is False
        grant = combined["phase_authorization_grant"]
        assert grant["status"] == "ACTIVE" and grant["active"] is True
        assert grant["source"] == "antigravity_conversation"
        assert set(grant["allowed_actions"]) >= {
            "approve_and_release",
            "confirm_order",
            "request_diff_gate",
            "accept_phase",
        }

        # Stage the order via agent control (no local valve needed).
        staged = ctrl.handle(
            {
                "action": "stage_order",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "phase_id": p1,
                "params": {"order": _app_replace_order(env)},
            }
        )
        assert staged["ok"] is True
        _wait_idle(env)
        after_run = ctrl.handle(
            {
                "action": "get_state",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        assert _phase_by_id(after_run, p1)["state"] == "TESTS_PASSED"

        # Same-phase grant reuse: no fresh conversation auth or summary.
        diff_gate = ctrl.handle(
            {
                "action": "request_diff_gate",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "phase_id": p1,
            }
        )
        assert diff_gate["ok"] is True
        assert diff_gate["conversation_authorized"] is True
        assert diff_gate["requires_user_confirmation"] is False
        assert diff_gate["task_id"]
        _submit_gate_verdict(
            env,
            diff_gate["task_id"],
            verdict="PASS",
            gate_type="diff",
            target_id=p1,
            recommendation="approve",
            advice="diff ok",
        )

        accepted = ctrl.handle(
            {
                "action": "accept_phase",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "phase_id": p1,
                "params": {"diff_gate_verdict": "PASS"},
            }
        )
        assert accepted["ok"] is True
        assert accepted["phase_id"] == p1
        assert accepted["phase_authorization_closed"]
        after_accept = ctrl.handle(
            {
                "action": "get_state",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        assert _phase_by_id(after_accept, p1)["state"] == "PHASE_ACCEPTED"
        assert after_accept["phase_authorization"]["has_active_grant"] is False

        # Crossing to P2 requires fresh authorization.
        _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "request_diff_gate",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "phase_id": p2,
                }
            ),
            status=403,
            code="ACTION_NOT_ALLOWED",
        )
        p2_auth = ctrl.handle(
            {
                "action": "approve_and_release",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "phase_id": p2,
                "conversation_authorized": True,
                "authorization_summary": "阶段 P2：新阶段重新授权放行",
            }
        )
        assert p2_auth["ok"] is True
        assert p2_auth["phase_authorization_grant"]["phase_id"] == p2

        # Explicit revoke is a safety action: allowed directly and clears the active grant.
        revoked = ctrl.handle(
            {
                "action": "revoke_phase_authorization",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "phase_id": p2,
            }
        )
        assert revoked["ok"] is True
        assert revoked["revoked_count"] >= 1
        assert revoked["requires_user_confirmation"] is False
        assert revoked["phase_authorization"]["has_active_grant"] is False

        _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "reject_phase",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "phase_id": p2,
                }
            ),
            status=403,
            code="ACTION_NOT_ALLOWED",
        )
        cancel_phase = _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "cancel_phase",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "phase_id": p2,
                    "conversation_authorized": True,
                    "authorization_summary": "阶段 P2：取消当前阶段并返回可选状态",
                }
            ),
            status=409,
            code="PHASE_STATE_CONFLICT",
        )
        assert "PLANNED" in cancel_phase.message

        # Kill switch still blocks conversation-authorized writes.
        env.daemon.kill_switch.set_paused(True)
        try:
            _expect_agent_error(
                lambda: ctrl.handle(
                    {
                        "action": "approve_and_release",
                        "advisor_session_id": env.adv_id,
                        "loop_run_id": loop_id,
                        "conversation_authorized": True,
                        "authorization_summary": "kill switch check",
                    }
                ),
                status=423,
                code="WRITES_PAUSED",
            )
        finally:
            env.daemon.kill_switch.set_paused(False)


def test_r26_explicit_auth_actions_gc_and_remote_mcp_boundary(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        ctrl = AgentControl(env.daemon)
        _enter_deep(env)
        loop_id = _start_loop(env, "R26 policy and remote guard")

        # Direct no-auth actions work.
        preview = ctrl.handle(
            {
                "action": "run_gc",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"dry_run": True},
            }
        )
        assert preview["ok"] is True
        assert preview.get("dry_run") is True

        plan_gate = ctrl.handle(
            {
                "action": "save_roadmap",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {
                    "plan": _plan(
                        [_phase(1, "Policy phase", ["app.py"])],
                        root_goal="R26 policy and remote guard",
                    )
                },
            }
        )
        assert plan_gate["ok"] is True
        requested_gate = ctrl.handle(
            {
                "action": "request_plan_gate",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
            }
        )
        assert requested_gate["ok"] is True
        assert requested_gate["action"] == "request_plan_gate"
        assert requested_gate.get("task_id") or requested_gate.get("plan_gate_task_id")

        # Explicit-auth actions require conversation authorization + summary.
        _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "set_auto_policy",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "params": {"auto_policy_mode": "manual"},
                }
            ),
            status=403,
            code="ACTION_NOT_ALLOWED",
        )
        _expect_agent_error(
            lambda: ctrl.handle(
                {
                    "action": "run_gc",
                    "advisor_session_id": env.adv_id,
                    "loop_run_id": loop_id,
                    "params": {"dry_run": False},
                }
            ),
            status=403,
            code="ACTION_NOT_ALLOWED",
        )
        policy_out = ctrl.handle(
            {
                "action": "set_auto_policy",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"auto_policy_mode": "manual"},
                "conversation_authorized": True,
                "authorization_summary": "将自动策略设为手动模式，符合当前用户要求",
            }
        )
        assert policy_out["ok"] is True
        assert policy_out["conversation_authorized"] is True
        assert policy_out["requires_user_confirmation"] is False

        # Remote MCP surface remains restricted: new local actions and extra keys are rejected.
        remote_new_action = env.svc.loop_write_op(
            action="set_collab_mode",
            workspace_path=str(env.ws),
            advisor_session_id=env.adv_id,
            conversation_authorized=True,
            authorization_summary="remote should not get new local surface",
        )
        assert remote_new_action["ok"] is False
        assert remote_new_action["error_code"] in ("ACTION_NOT_ALLOWED", "REMOTE_MUTATION_FORBIDDEN")

        remote_extra = env.svc.loop_write_op(
            action="save_roadmap",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            advisor_session_id=env.adv_id,
            conversation_authorized=True,
            authorization_summary="remote extra guard",
            user_confirmed=True,
        )
        assert remote_extra["ok"] is False
        assert remote_extra["error_code"] == "REMOTE_MUTATION_FORBIDDEN"
        assert remote_extra.get("status") == 403
        assert "user_confirmed" in remote_extra.get("forbidden_keys", [])

        remote_strategy_extra = env.svc.loop_write_op(
            action="save_roadmap",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            advisor_session_id=env.adv_id,
            workspace_strategy="inplace_savepoint",
            widen_allowed_files=True,
        )
        assert remote_strategy_extra["ok"] is False
        assert remote_strategy_extra["error_code"] == "REMOTE_MUTATION_FORBIDDEN"
        assert set(remote_strategy_extra.get("forbidden_keys", [])) >= {
            "workspace_strategy",
            "widen_allowed_files",
        }


def test_r26_stdio_bridge_advisor_control_and_loop_payload_forwarding(monkeypatch) -> None:
    import importlib

    mod = importlib.import_module("mcp_bridge.server")
    captured: list[tuple[str, dict]] = []

    def fake_safe_call(endpoint: str, payload: dict) -> dict:
        captured.append((endpoint, dict(payload)))
        return {"ok": True}

    monkeypatch.setattr(mod, "_safe_call", fake_safe_call)

    out = mod.advisor_control(
        "approve_and_release",
        category="loop_write",
        params={"roadmap_id": "rm1", "user_confirmed": True},
        workspace_path="C:/ws",
        advisor_session_id="adv1",
        loop_run_id="loop1",
        phase_id="p1",
        conversation_authorized=True,
        authorization_summary="阶段 P1 授权",
    )
    assert out == {"ok": True}
    endpoint, payload = captured[-1]
    assert endpoint == "advisor_control"
    assert payload["action"] == "approve_and_release"
    assert payload["category"] == "loop_write"
    assert payload["workspace_path"] == "C:/ws"
    assert payload["advisor_session_id"] == "adv1"
    assert payload["loop_run_id"] == "loop1"
    assert payload["phase_id"] == "p1"
    assert payload["conversation_authorized"] is True
    assert payload["authorization_summary"] == "阶段 P1 授权"
    assert payload["params"] == {"roadmap_id": "rm1", "user_confirmed": True}

    captured.clear()
    out2 = mod.advisor_loop_op(
        "C:/ws",
        "write",
        "approve_and_release",
        advisor_session_id="adv1",
        loop_run_id="loop1",
        phase_id="p1",
        roadmap_id="rm1",
        expected_version=3,
        expected_snapshot_hash="abc",
        conversation_authorized=True,
        authorization_summary="阶段 P1 授权",
        widen_allowed_files=False,
        dry_run=False,
    )
    assert out2 == {"ok": True}
    endpoint2, payload2 = captured[-1]
    assert endpoint2 == "advisor_loop_op"
    assert payload2["op"] == "write"
    assert payload2["roadmap_id"] == "rm1"
    assert payload2["expected_version"] == 3
    assert payload2["expected_snapshot_hash"] == "abc"
    assert payload2["conversation_authorized"] is True
    assert payload2["authorization_summary"] == "阶段 P1 授权"
    assert payload2["widen_allowed_files"] is False
    assert payload2["dry_run"] is False
    assert "user_confirmed" not in payload2
