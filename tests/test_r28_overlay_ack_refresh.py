"""R28 backend tests: overlay action ack feedback, immediate state refresh, notifications."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from daemon.loop_orchestrator import LoopError
from test_r15_loop_mvp import _enter_deep, _phase, _plan, _start_loop
from r27_r30_support import daemon_env


def _overlay_cmd(env, payload: dict[str, Any]) -> dict[str, Any]:
    base = {
        "advisor_session_id": env.adv_id,
        "ag_session_id": env.ag_id,
        **payload,
    }
    return env.daemon._handle_overlay_command(base, "loop_command")


def test_r28_ack_feedback_refresh_notifications_and_state_rev(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _enter_deep(env)
        loop_id = _start_loop(env, "R28 feedback loop")

        broadcast_calls: list[dict[str, Any]] = []
        original_broadcast = env.orch.broadcast_loop_state

        def wrapped_broadcast(loop_run_id: str, *, reason: str = "", session_id: str | None = None):
            broadcast_calls.append(
                {"loop_run_id": loop_run_id, "reason": reason, "session_id": session_id}
            )
            return original_broadcast(loop_run_id, reason=reason, session_id=session_id)

        env.orch.broadcast_loop_state = wrapped_broadcast  # type: ignore[assignment]

        # 1) Read-only get_state ack: no broadcast, monotonic state_rev, feedback fields.
        rd = _overlay_cmd(
            env,
            {
                "action": "get_state",
                "loop_run_id": loop_id,
                "client_action_id": "read-1",
            },
        )
        assert rd["type"] == "overlay_command_ack"
        assert rd["ok"] is True
        assert rd["action"] == "get_state"
        assert rd["client_action_id"] == "read-1"
        assert rd["result_code"] == "OK"
        assert rd["summary"]
        assert rd["next_step"]
        assert isinstance(rd["state_rev"], int) and rd["state_rev"] >= 0
        assert broadcast_calls == [], "read-only action must not broadcast state refresh"
        rev1 = rd["state_rev"]

        # 2) Mutating action (set_collab_mode + start_loop) triggers immediate broadcast/refresh.
        mode_ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "client_action_id": "mode-1",
            },
        )
        assert mode_ack["ok"] is True
        assert mode_ack["action"] == "set_collab_mode"
        assert mode_ack["client_action_id"] == "mode-1"
        assert mode_ack["summary"] and mode_ack["next_step"]
        assert mode_ack["result_code"] == "OK"
        assert len(broadcast_calls) == 1
        assert broadcast_calls[0]["reason"] == "loop_command:set_collab_mode"

        start_ack = _overlay_cmd(
            env,
            {
                "action": "start_loop",
                "root_goal": "R28 started via overlay",
                "client_action_id": "start-1",
            },
        )
        assert start_ack["ok"] is True, start_ack
        assert start_ack["action"] == "start_loop"
        assert start_ack["client_action_id"] == "start-1"
        assert start_ack["loop_run_id"]
        assert start_ack["summary"] and start_ack["next_step"]
        assert start_ack["result_code"] == "OK"
        assert len(broadcast_calls) == 2
        assert broadcast_calls[1]["reason"] == "loop_command:start_loop"
        loop2 = start_ack["loop_run_id"]
        # state_rev is present and monotonic for this loop's events.
        st2 = env.orch.get_loop_state(loop2)
        assert isinstance(st2.get("state_rev"), int) and st2["state_rev"] >= 1
        assert start_ack["state_rev"] >= st2["state_rev"]

        # 3) Failure ack includes action/order/phase context, reason + next step, retryable flag.
        err_missing_order = _overlay_cmd(
            env,
            {
                "action": "confirm_order",
                "loop_run_id": loop_id,
                "client_action_id": "err-confirm",
            },
        )
        assert err_missing_order["ok"] is False
        assert err_missing_order["client_action_id"] == "err-confirm"
        assert err_missing_order["action"] == "confirm_order"
        assert err_missing_order["result_code"] == "ORDER_REQUIRED"
        assert err_missing_order["summary"]
        assert err_missing_order["error_detail"]
        assert err_missing_order["reason"]
        assert err_missing_order["next_step"]
        assert err_missing_order["retryable"] is False
        assert isinstance(err_missing_order["state_rev"], int)

        err_unknown = _overlay_cmd(
            env,
            {
                "action": "not_a_real_action",
                "loop_run_id": loop_id,
                "client_action_id": "err-unknown",
            },
        )
        assert err_unknown["ok"] is False
        assert err_unknown["result_code"] == "INVALID_ACTION"
        assert err_unknown["error_detail"]
        assert err_unknown["next_step"]
        assert err_unknown["retryable"] is False

        # 4) state_rev increases after backend events and remains consistent across ack + state.
        state_before = env.orch.get_loop_state(loop2)
        saved = env.orch.save_roadmap(loop2, _plan([_phase(1, "Feedback phase", ["app.py"])]))
        assert saved["ok"] is True
        state_after = env.orch.get_loop_state(loop2)
        assert int(state_after["state_rev"]) > int(state_before["state_rev"])
        rd_after = _overlay_cmd(
            env,
            {"action": "get_state", "loop_run_id": loop2, "client_action_id": "read-2"},
        )
        assert rd_after["ok"] is True
        assert rd_after["state_rev"] >= state_after["state_rev"] > rev1

        # 5) Background notification payload respects R19: no auto-open instruction, carries
        # level/title/message/action_hint/state_rev and monotonic revision.
        n1 = env.orch._emit_notification(
            loop2,
            level="success",
            title="阶段已完成",
            message="阶段 P1 已执行完成，等待审阅改动",
            action_hint="打开深度合作查看 Diff",
            phase_id="phase-1",
            event_kind="phase_report",
        )
        assert n1["type"] == "loop_notification"
        assert n1["level"] == "success"
        assert n1["title"] == "阶段已完成"
        assert "P1" in n1["message"]
        assert n1["action_hint"]
        assert n1["loop_run_id"] == loop2
        assert n1["phase_id"] == "phase-1"
        assert n1["event_kind"] == "phase_report"
        assert not n1.get("auto_open")
        assert not n1.get("open_panel")
        assert isinstance(n1["state_rev"], int) and n1["state_rev"] >= state_after["state_rev"]

        # Emit another event before the next notification so state_rev advances.
        saved2 = env.orch.save_roadmap(
            loop2, _plan([_phase(1, "Feedback phase revised", ["app.py"])])
        )
        assert saved2["ok"] is True
        n2 = env.orch._emit_notification(
            loop2,
            level="error",
            title="无人值守已暂停",
            message="需要人工处理",
            action_hint="查看阻塞原因",
            event_kind="autonomy_blocker",
        )
        assert n2["type"] == "loop_notification"
        assert n2["level"] == "error"
        assert n2["state_rev"] > n1["state_rev"]
        assert not n2.get("auto_open")
        assert not n2.get("open_panel")

        # 6) Pause/cancel autonomy via overlay command also returns structured feedback + refresh.
        # Enable via local HTTP-like issued_via directly (feature off by default would reject),
        # so use an error ack path for disabled autonomy to verify feedback shape.
        auto_ack = _overlay_cmd(
            env,
            {
                "action": "enable_autonomy",
                "loop_run_id": loop2,
                "client_action_id": "auto-off",
            },
        )
        assert auto_ack["ok"] is False
        assert auto_ack["result_code"] == "AUTONOMY_DISABLED"
        assert auto_ack["summary"]
        assert auto_ack["next_step"]
        assert auto_ack["client_action_id"] == "auto-off"
