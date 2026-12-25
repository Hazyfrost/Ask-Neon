"""R32 backend tests: single deep switch auto-start, interjections, milestones."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from r27_r30_support import daemon_env


def _overlay_cmd(env, payload: dict[str, Any], ctype: str = "loop_command") -> dict[str, Any]:
    base = {
        "advisor_session_id": env.adv_id,
        "ag_session_id": env.ag_id,
        **payload,
    }
    return env.daemon._handle_overlay_command(base, ctype)


def _milestones(env) -> list[dict[str, Any]]:
    msgs = env.daemon.overlay_hub.store.get_messages(env.adv_id, limit=500)
    return [m for m in msgs if m.get("kind") == "loop_milestone"]


def test_r32_switch_auto_start_idempotent_empty_and_background(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        # Empty goal: switch enters deep workbench but never blindly starts from old chat.
        empty_ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "   ",
                "client_action_id": "r32-empty-goal",
            },
        )
        assert empty_ack["ok"] is True, empty_ack
        assert empty_ack["collab_mode"] == "deep"
        assert empty_ack["needs_goal"] is True
        assert empty_ack["auto_started"] is False
        assert not empty_ack.get("loop_run_id")
        sess = env.daemon.db.get_session(env.adv_id)
        assert sess and sess.get("collab_mode") == "deep"
        assert not sess.get("active_loop_id")

        # Draft goal present: single atomic command starts Phase 0 loop (no auto approvals).
        start_ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "补齐 R32 自动深度合作",
                "client_action_id": "r32-auto-start",
            },
        )
        assert start_ack["ok"] is True, start_ack
        assert start_ack["auto_started"] is True
        assert start_ack["resumed"] is False
        loop_id = start_ack["loop_run_id"]
        assert loop_id
        assert start_ack["loop_state"]["loop_run_id"] == loop_id
        assert start_ack["loop_state"]["roadmap"] in (None, {})
        assert start_ack["state_rev"] >= 1

        # Reopening / toggling on with an active loop is idempotent: no duplicate loop.
        reuse_ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "不应创建第二个任务",
                "client_action_id": "r32-reuse",
            },
        )
        assert reuse_ack["ok"] is True
        assert reuse_ack["resumed"] is True
        assert reuse_ack["auto_started"] is False
        assert reuse_ack["loop_run_id"] == loop_id
        runs = [
            r
            for r in env.orch.store.list_loop_runs(limit=50)
            if r.get("advisor_session_id") == env.adv_id
        ]
        assert len(runs) == 1, runs

        # Turning switch off returns to daily view without killing/aborting background loop.
        daily_ack = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "daily"})
        assert daily_ack["ok"] is True
        assert daily_ack["collab_mode"] == "daily"
        assert daily_ack["active_loop_id"] == loop_id
        assert env.orch.store.get_loop_run(loop_id) is not None
        sess2 = env.daemon.db.get_session(env.adv_id)
        assert sess2 and sess2.get("collab_mode") == "daily"
        assert sess2.get("active_loop_id") == loop_id
        # No roadmap / phase was auto-approved by switch.
        state = env.orch.get_loop_state(loop_id)
        assert not (state.get("roadmap") or {}).get("approved_by_user")


def test_r32_switch_kill_switch_and_disabled_guards(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        env.daemon.kill_switch.set_paused(True)
        try:
            ack = _overlay_cmd(
                env,
                {
                    "action": "set_collab_mode",
                    "mode": "deep",
                    "auto_start_if_idle": True,
                    "initial_goal": "急停期间不能自动启动",
                },
            )
            assert ack["ok"] is True
            assert ack["collab_mode"] == "deep"
            assert ack["auto_started"] is False
            assert ack["auto_start_blocked"] == "KILL_SWITCH"
            assert not ack.get("loop_run_id")
        finally:
            env.daemon.kill_switch.set_paused(False)

    with daemon_env(tmp_path / "disabled", deep_loop_enabled=False) as env2:
        ack2 = _overlay_cmd(
            env2,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "disabled",
            },
        )
        assert ack2["ok"] is False
        assert ack2.get("error") == "LOOP_DISABLED"
        sess = env2.daemon.db.get_session(env2.adv_id)
        assert sess and sess.get("collab_mode") == "daily"


def test_r32_interjection_writes_conversation_event_notes_and_queues(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "R32 插话测试任务",
            },
        )
        assert ack["ok"] is True and ack["auto_started"] is True
        loop_id = ack["loop_run_id"]

        captured: list[dict[str, Any]] = []

        def fake_dispatch(**kwargs: Any) -> dict[str, Any]:
            captured.append(dict(kwargs))
            return {
                "queued": True,
                "status": "queued",
                "queue_position": 1,
                "blocking_session_id": "blocking-turn",
                "turn_id": "turn_r32_queued",
                "deduplicated": False,
                "waiting_bridge": False,
            }

        env.daemon._dispatch_prompt_async = fake_dispatch  # type: ignore[assignment]

        text = "先把兼容性测试补上再改 UI 布局，不要直接放行"
        interj_ack = _overlay_cmd(
            env,
            {
                "type": "user_send_to_gemini",
                "text": text,
                "request_id": "ireq_r32_1",
                "loop_run_id": loop_id,
                "phase_id": "phase_demo_1",
                "interjection_mode": "advisory",
                "interjection": True,
            },
            ctype="user_send_to_gemini",
        )
        assert interj_ack["ok"] is True, interj_ack
        assert interj_ack["interjection"] is True
        assert interj_ack["interjection_applied"] is True
        assert interj_ack["interjection_mode"] == "advisory"
        assert interj_ack["loop_run_id"] == loop_id
        assert interj_ack["phase_id"] == "phase_demo_1"
        assert interj_ack["queue_position"] == 1
        assert interj_ack["status"] == "queued"

        # User interjection is visible in conversation list with its badge/context.
        msgs = env.daemon.overlay_hub.store.get_messages(env.adv_id, limit=200)
        user_msgs = [
            m
            for m in msgs
            if m.get("role") == "user" and m.get("id") == "user:ireq_r32_1"
        ]
        assert len(user_msgs) == 1
        assert user_msgs[0]["kind"] == "user_interjection"
        assert user_msgs[0]["text"] == text
        assert user_msgs[0]["loop_run_id"] == loop_id
        assert user_msgs[0]["phase_id"] == "phase_demo_1"
        assert user_msgs[0].get("badge") == "插话"

        # Queued FIFO dispatch receives advisory prefix and never carries write commands.
        assert len(captured) == 1
        prompt = captured[0]["prompt"]
        assert text in prompt
        assert "仅作建议上下文" in prompt
        assert "user_confirmed" not in prompt

        # Loop event + pending user notes recorded as advisory only.
        events = env.orch.store.list_recent_events_by_type(loop_id, "user_interjection")
        assert events
        event = env.orch._parse_event_row(events[-1])
        assert event is not None
        assert event["actor"] == "user"
        assert event["phase_id"] == "phase_demo_1"
        assert event["payload"]["advisory"] is True
        assert event["payload"]["text"] == text
        assert "user_confirmed" not in event["payload"]

        notes = env.orch.get_pending_user_notes(loop_id, phase_id="phase_demo_1")
        assert len(notes) == 1
        assert notes[0]["text"] == text

        # Keep last 3 notes, each clipped to <=500 chars.
        for idx in range(4):
            env.orch.record_user_interjection(
                loop_id,
                f"插话-{idx}-" + ("很长的内容" * 140),
                phase_id="phase_demo_1",
                source_request_id=f"ireq_extra_{idx}",
            )
        notes2 = env.orch.get_pending_user_notes(loop_id, phase_id="phase_demo_1")
        assert len(notes2) == 3
        assert all(len(n["text"]) <= 500 for n in notes2)
        assert "插话-3-" in notes2[-1]["text"]

        # Gate context includes pending user notes; blind review deliberately strips them.
        pushed: list[Any] = []

        def fake_push(body: Any, auto_dispatch: bool = False) -> dict[str, Any]:
            pushed.append(body)
            return {"task_id": f"task_r32_{len(pushed)}"}

        env.daemon.mcp_advisor_push = fake_push  # type: ignore[assignment]
        loop_row = env.orch.store.get_loop_run(loop_id)
        assert loop_row is not None
        session = env.daemon.db.get_session(env.adv_id)
        assert session is not None
        task_id = env.orch._create_gate_task(
            loop_row,
            session,
            gate_type="plan",
            phases_plan=[],
        )
        assert task_id
        q1 = pushed[-1].question
        assert "pending_user_notes" in q1
        assert "插话-3-" in q1
        task_id_blind = env.orch._create_gate_task(
            loop_row,
            session,
            gate_type="plan",
            phases_plan=[],
            blind_review=True,
        )
        assert task_id_blind
        q2 = pushed[-1].question
        assert "pending_user_notes" not in q2
        assert "插话-3-" not in q2


def test_r32_milestones_in_conversation_deduped_and_emit_mapping(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "deep",
                "auto_start_if_idle": True,
                "initial_goal": "R32 里程碑测试",
            },
        )
        loop_id = ack["loop_run_id"]
        assert loop_id
        # Clear any loop_started milestone if present.
        before = len(_milestones(env))

        kinds = ["plan_gate", "diff_gate", "phase_result", "plan_review", "r27_blocker"]
        for idx, kind in enumerate(kinds):
            env.orch.publish_loop_milestone(
                loop_id,
                milestone_kind=kind,
                title=f"里程碑 {kind}",
                message=f"摘要 {kind}",
                phase_id=f"phase_{idx}",
                source_event_id=100 + idx,
            )
        assert len(_milestones(env)) == before + 5

        # Same source event + kind dedupes (no duplicate conversation card).
        env.orch.publish_loop_milestone(
            loop_id,
            milestone_kind="plan_gate",
            title="重复",
            message="不应重复添加",
            source_event_id=100,
        )
        assert len(_milestones(env)) == before + 5

        # Notification event kinds are mirrored as key milestone cards.
        env.orch._emit_notification(
            loop_id,
            level="success",
            title="阶段执行完成，等待验收",
            message="阶段 L1/L2/L3 通过",
            phase_id="phase_1",
            event_kind="phase_report_ready",
            state_rev=201,
        )
        env.orch._emit_notification(
            loop_id,
            level="info",
            title="方案挑毛病审查完成",
            message="发现 2 个中风险问题",
            event_kind="plan_review",
            state_rev=202,
        )
        env.orch._emit_notification(
            loop_id,
            level="error",
            title="无人值守已暂停：needs_human",
            message="需要人工确认范围",
            event_kind="autonomy_blocker",
            state_rev=203,
        )
        env.orch._emit_notification(
            loop_id,
            level="success",
            title="无人值守自动执行已完成",
            message="计划内阶段已全部验收",
            event_kind="autonomy",
            state_rev=204,
        )
        all_msgs = _milestones(env)
        assert len(all_msgs) == before + 9
        all_kinds = {str(m.get("milestone_kind") or "") for m in all_msgs}
        assert {"plan_gate", "diff_gate", "phase_result", "plan_review", "r27_blocker", "r27_complete"} <= all_kinds
        assert all(m.get("role") == "gemini" for m in all_msgs)

        # Dedupe by source_event_id across different kinds is not collapsed; within kind is.
        env.orch._emit_notification(
            loop_id,
            level="success",
            title="阶段执行完成，等待验收",
            message="阶段 L1/L2/L3 通过",
            phase_id="phase_1",
            event_kind="phase_report_ready",
            state_rev=201,
        )
        assert len(_milestones(env)) == before + 9
