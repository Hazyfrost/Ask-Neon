"""R18: cross-session overlay isolation, nonce binding and static UI checks.

Covers unbound overlay fail-closed init/commands, nonce tuple validation and
query/frame conflict closing, dual-session A/B event isolation with global
broadcast scoping, decoupled switch_session behavior, _WsHub target/nonce
filtering, and static R17/R18 UI markers in main.jsx + built bundle.js.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_overlay_shadow import (  # noqa: E402
    running_overlay_harness,
    ws_connect,
    ws_expect_close_code,
)

from test_r13_concurrency_isolation import (  # noqa: E402
    Conn,
    bridge_delta,
    connect_bridge,
    connect_overlay,
    make_sessions,
    overlay_ack,
    overlay_complete,
    wait_until,
)

from daemon.main import _WsHub  # noqa: E402


def close_quiet(conn: Any) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def send_prompt_with(
    conn: Conn,
    sid: str,
    ag: str,
    text: str,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "user_send_to_gemini",
        "advisor_session_id": sid,
        "ag_session_id": ag,
        "text": text,
    }
    payload.update(extra)
    return overlay_ack(conn, payload, command="user_send_to_gemini")


def connect_overlay_custom(
    h: Any,
    *,
    sid: str | None = None,
    ag: str | None = None,
    nonce: str | None = None,
    query: str | None = None,
    frame_binding: bool = True,
) -> tuple[Conn, dict[str, Any]]:
    url = f"ws://127.0.0.1:{h.local_port}/ws?role=ag_overlay"
    if query:
        url += "&" + query
    ws = ws_connect(url, open_timeout=3, close_timeout=1, proxy=None)
    conn = Conn(ws)
    frame: dict[str, Any] = {
        "type": "auth",
        "token": h.local_token,
        "protocol_version": 1,
    }
    if frame_binding and (sid or ag or nonce):
        frame["session_binding"] = True
    if sid:
        frame["advisor_session_id"] = sid
    if ag:
        frame["ag_session_id"] = ag
    if nonce:
        frame["session_nonce"] = nonce
    conn.send(frame)
    conn.wait_for(lambda m: m.get("type") == "auth_ok")
    init = conn.wait_for(lambda m: m.get("type") == "overlay_init")
    return conn, init


def expect_ws_close_4001(h: Any, *, query: str | None, frame_extra: dict[str, Any]) -> None:
    url = f"ws://127.0.0.1:{h.local_port}/ws?role=ag_overlay"
    if query:
        url += "&" + query
    ws = ws_connect(url, open_timeout=3, close_timeout=1, proxy=None)
    try:
        frame: dict[str, Any] = {
            "type": "auth",
            "token": h.local_token,
            "protocol_version": 1,
        }
        frame.update(frame_extra)
        ws.send(json.dumps(frame))
        ws_expect_close_code(ws, 4001, timeout=4.0)
    finally:
        try:
            ws.close()
        except Exception:
            pass


def assert_no_overlay_session_traffic(
    conn: Conn, forbidden_ids: set[str], *, timeout: float = 0.2
) -> None:
    conn.assert_no_session_leak(forbidden_ids, timeout=timeout)
    conn.assert_no_match(
        lambda m: m.get("type")
        in {
            "overlay_message",
            "overlay_message_update",
            "overlay_message_deleted",
            "engine_degraded",
        }
        and bool({m.get("advisor_session_id"), m.get("ag_session_id")} & forbidden_ids),
        timeout=timeout,
        label="overlay session message",
    )


# ---------------------------------------------------------------------------
# 1. Unbound overlay fail-closed init + commands
# ---------------------------------------------------------------------------


def test_r18_unbound_overlay_fail_closed_commands(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        unbound, init_u = connect_overlay(h, session_binding=False)
        try:
            assert init_u["advisor_session_id"] is None
            assert init_u["bound_session_id"] is None
            assert init_u["active_session_id"] is None
            assert init_u["ag_session_id"] is None
            assert init_u["session_nonce"] is None
            assert init_u["history_loaded"] is False
            assert init_u["history"] == []
            assert init_u["messages"] == []
            assert init_u["sessions"] == []
            assert init_u["sessions_summary"] == []
            assert init_u["queue_length"] == 0
            assert init_u["queue_position"] is None
            assert init_u["blocking_session_id"] is None
            assert init_u["active_turn"] is None
            assert init_u["queue_state"] == {
                "active_turn": None,
                "queued": [],
                "queue_length": 0,
            }
            assert init_u["actions"] == []
            assert init_u["shadow_checkpoints"] == []
            assert init_u["process_logs"] == []
            assert init_u["data_request_grants"] == []

            commands = (
                (
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid_a,
                        "ag_session_id": ag_a,
                        "text": "hijack from unbound",
                    },
                    "user_send_to_gemini",
                ),
                (
                    {
                        "type": "overlay_message_action",
                        "advisor_session_id": sid_a,
                        "ag_session_id": ag_a,
                        "action": "view_thinking",
                        "message_id": "whatever",
                    },
                    "overlay_message_action",
                ),
                (
                    {
                        "type": "proxy_stop_generation",
                        "advisor_session_id": sid_a,
                        "ag_session_id": ag_a,
                        "request_id": "unbound_stop",
                    },
                    "proxy_stop_generation",
                ),
                (
                    {
                        "type": "proxy_switch_session",
                        "advisor_session_id": sid_a,
                        "ag_session_id": ag_a,
                        "url": "https://gemini.google.com/app/hijack123",
                        "request_id": "unbound_switch",
                    },
                    "proxy_switch_session",
                ),
            )
            for payload, command in commands:
                ack = overlay_ack(unbound, payload, command=command)
                assert ack["ok"] is False, payload
                assert ack["error"] == "SESSION_UNBOUND", payload

            assert daemon.db.list_turn_queue(limit=100) == []
            assert daemon._turn_queue == []
            assert daemon.overlay_hub.store.get_messages(sid_a, limit=50) == []
            bridge.assert_no_match(
                lambda m: m.get("type")
                in {
                    "dispatch_prompt",
                    "proxy_stop_generation",
                    "proxy_switch_session",
                    "activate_gemini_tab",
                },
                timeout=0.2,
                label="unbound bridge command",
            )

            # Bound A traffic must never reach the unbound connection.
            ack_a = send_prompt_with(
                overlay_a, sid_a, ag_a, "A private", request_id="req_A_private"
            )
            assert ack_a["ok"] is True and ack_a["status"] == "dispatched"
            turn_a = ack_a["turn_id"]
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a,
                timeout=6.0,
            )
            bridge_delta(
                bridge, sid_a, ag_a, turn_a, phase="answer", delta="A secret",
                is_final=True, final_thinking="A secret thought", final_answer="A secret",
            )
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_a,
                timeout=6.0,
            )
            assert_no_overlay_session_traffic(unbound, {sid_a, ag_a})
        finally:
            close_quiet(unbound)
            close_quiet(overlay_a)
            close_quiet(bridge)


# ---------------------------------------------------------------------------
# 2. Nonce binding, wrong nonce fail-closed, query/frame conflict -> 4001
# ---------------------------------------------------------------------------


def test_r18_nonce_binding_and_query_conflicts(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        daemon._overlay_add_message(
            sid_a, role="user", kind="user_input", text="A history secret"
        )
        daemon._overlay_add_message(
            sid_b, role="user", kind="user_input", text="B history secret"
        )
        nonce_a = daemon._session_nonce_for(daemon.db.get_session(sid_a))
        nonce_b = daemon._session_nonce_for(daemon.db.get_session(sid_b))
        assert nonce_a and nonce_b and nonce_a != nonce_b
        conns: list[Conn] = []
        try:
            # 1. Explicit binding via query params only.
            query = (
                "session_binding=1"
                f"&advisor_session_id={sid_a}"
                f"&ag_session_id={ag_a}"
                f"&session_nonce={nonce_a}"
            )
            c_q, init_q = connect_overlay_custom(h, query=query, frame_binding=False)
            conns.append(c_q)
            assert init_q["advisor_session_id"] == sid_a
            assert init_q["bound_session_id"] == sid_a
            assert init_q["ag_session_id"] == ag_a
            assert init_q["session_nonce"] == nonce_a
            assert init_q["history_loaded"] is True
            assert any("A history secret" in str(m.get("text") or "") for m in init_q["history"])
            assert not any(
                "B history secret" in str(m.get("text") or "")
                for m in init_q["history"]
            )
            assert [s["advisor_session_id"] for s in init_q["sessions"]] == [sid_a]

            # 2. Explicit binding via auth frame tuple.
            c_f, init_f = connect_overlay_custom(
                h, sid=sid_a, ag=ag_a, nonce=nonce_a
            )
            conns.append(c_f)
            assert init_f["advisor_session_id"] == sid_a
            assert init_f["ag_session_id"] == ag_a
            assert init_f["session_nonce"] == nonce_a
            assert any("A history secret" in str(m.get("text") or "") for m in init_f["history"])
            assert not any(
                "B history secret" in str(m.get("text") or "")
                for m in init_f["history"]
            )

            # 3. Wrong nonce in auth frame -> fail-closed unbound init (no close).
            c_bad_frame, init_bad_frame = connect_overlay_custom(
                h, sid=sid_a, ag=ag_a, nonce="wrongnonce123"
            )
            conns.append(c_bad_frame)
            assert init_bad_frame["advisor_session_id"] is None
            assert init_bad_frame["bound_session_id"] is None
            assert init_bad_frame["ag_session_id"] is None
            assert init_bad_frame["session_nonce"] is None
            assert init_bad_frame["history_loaded"] is False
            assert init_bad_frame["history"] == []
            assert init_bad_frame["sessions"] == []
            bad_ack = overlay_ack(
                c_bad_frame,
                {"type": "user_send_to_gemini", "text": "blocked after nonce mismatch"},
                command="user_send_to_gemini",
            )
            assert bad_ack["ok"] is False
            assert bad_ack["error"] == "SESSION_UNBOUND"

            # 4. Wrong nonce in query -> fail-closed unbound init.
            bad_query = (
                "session_binding=1"
                f"&advisor_session_id={sid_a}"
                f"&ag_session_id={ag_a}"
                "&session_nonce=wrongnonce456"
            )
            c_bad_query, init_bad_query = connect_overlay_custom(
                h, query=bad_query, frame_binding=False
            )
            conns.append(c_bad_query)
            assert init_bad_query["advisor_session_id"] is None
            assert init_bad_query["ag_session_id"] is None
            assert init_bad_query["session_nonce"] is None
            assert init_bad_query["history_loaded"] is False
            assert init_bad_query["history"] == []

            # 5. Query vs auth frame nonce conflict -> close 4001.
            expect_ws_close_4001(
                h,
                query=f"advisor_session_id={sid_a}&session_nonce={nonce_a}",
                frame_extra={
                    "session_binding": True,
                    "advisor_session_id": sid_a,
                    "session_nonce": "conflicting_nonce",
                },
            )
            # 6. Query vs auth frame sid conflict -> close 4001.
            expect_ws_close_4001(
                h,
                query=f"advisor_session_id={sid_a}",
                frame_extra={
                    "session_binding": True,
                    "advisor_session_id": sid_b,
                },
            )
        finally:
            for conn in conns:
                close_quiet(conn)


# ---------------------------------------------------------------------------
# 3. Dual-session A/B event isolation + global broadcast + init scoping
# ---------------------------------------------------------------------------


def test_r18_dual_session_event_isolation_and_global_events(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B", "C"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, init_b = connect_overlay(h, sid=sid_b, ag=ag_b)
        unbound, init_u = connect_overlay(h, session_binding=False)
        conns: list[Any] = [overlay_a, overlay_b, unbound]
        try:
            assert [s["advisor_session_id"] for s in init_a["sessions"]] == [sid_a]
            assert [s["advisor_session_id"] for s in init_b["sessions"]] == [sid_b]
            assert init_u["sessions"] == []

            # --- A asks and completes ---
            ack_a = send_prompt_with(
                overlay_a, sid_a, ag_a, "A question", request_id="req_A"
            )
            assert ack_a["ok"] is True and ack_a["status"] == "dispatched"
            turn_a = ack_a["turn_id"]
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a,
                timeout=6.0,
            )
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_a,
                phase="thinking",
                delta="A thinking",
                is_final=False,
                model="gemini-2.5-pro",
                thinking_level="high",
            )
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_a
                and m.get("advisor_session_id") == sid_a,
                timeout=6.0,
            )
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_a,
                phase="answer",
                delta="A answer",
                is_final=True,
                final_thinking="A thinking",
                final_answer="A answer",
            )
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_a,
                timeout=6.0,
            )
            assert_no_overlay_session_traffic(overlay_b, {sid_a, ag_a})
            assert_no_overlay_session_traffic(unbound, {sid_a, ag_a})

            # --- B asks and completes ---
            ack_b = send_prompt_with(
                overlay_b, sid_b, ag_b, "B question", request_id="req_B"
            )
            assert ack_b["ok"] is True and ack_b["status"] == "dispatched"
            turn_b = ack_b["turn_id"]
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_b,
                timeout=6.0,
            )
            overlay_complete(bridge, sid_b, ag_b, turn_b, "B answer")
            overlay_b.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_b,
                timeout=6.0,
            )
            assert_no_overlay_session_traffic(overlay_a, {sid_b, ag_b})
            assert_no_overlay_session_traffic(unbound, {sid_b, ag_b})

            # Direct overlay_message push is also session-routed.
            daemon._overlay_add_message(
                sid_a, role="gemini", kind="chat", text="A direct push"
            )
            pushed = overlay_a.wait_for(
                lambda m: m.get("type") == "overlay_message"
                and m.get("advisor_session_id") == sid_a
                and (m.get("message") or {}).get("text") == "A direct push",
                timeout=4.0,
            )
            assert pushed["message"]["text"] == "A direct push"
            assert_no_overlay_session_traffic(overlay_b, {sid_a, ag_a})
            assert_no_overlay_session_traffic(unbound, {sid_a, ag_a})

            # Session-scoped event with no target is dropped (not broadcast).
            daemon._overlay_publish(
                {"type": "gemini_stream_delta", "delta": "unscoped orphan"}
            )
            time.sleep(0.15)
            for conn in (overlay_a, overlay_b, unbound):
                conn.assert_no_match(
                    lambda m: m.get("delta") == "unscoped orphan",
                    timeout=0.1,
                    label="unscoped session event",
                )

            # Target-filtered publish reaches only the bound owner.
            daemon._overlay_publish(
                {
                    "type": "gemini_stream_delta",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "delta": "targeted A only",
                }
            )
            overlay_a.wait_for(
                lambda m: m.get("delta") == "targeted A only", timeout=4.0
            )
            overlay_b.assert_no_match(
                lambda m: m.get("delta") == "targeted A only",
                timeout=0.15,
                label="targeted publish leak to B",
            )
            unbound.assert_no_match(
                lambda m: m.get("delta") == "targeted A only",
                timeout=0.15,
                label="targeted publish leak to unbound",
            )

            # Global event broadcasts to all overlay connections (incl. unbound).
            daemon._overlay_publish(
                {
                    "type": "shell_state_changed",
                    "shell_state": {"mode": "embedded_legacy"},
                }
            )
            for conn in (overlay_a, overlay_b, unbound):
                global_msg = conn.wait_for(
                    lambda m: m.get("type") == "shell_state_changed",
                    timeout=4.0,
                )
                assert global_msg["shell_state"]["mode"] == "embedded_legacy"

            # Fresh bound init only returns own session history; unbound none.
            overlay_a2, init_a2 = connect_overlay(h, sid=sid_a, ag=ag_a)
            overlay_b2, init_b2 = connect_overlay(h, sid=sid_b, ag=ag_b)
            unbound2, init_u2 = connect_overlay(h, session_binding=False)
            conns.extend([overlay_a2, overlay_b2, unbound2])
            hist_a_texts = [str(m.get("text") or "") for m in init_a2["history"]]
            hist_b_texts = [str(m.get("text") or "") for m in init_b2["history"]]
            assert any("A question" in t for t in hist_a_texts)
            assert any("A answer" in t for t in hist_a_texts)
            assert not any("B question" in t or "B answer" in t for t in hist_a_texts)
            assert any("B question" in t for t in hist_b_texts)
            assert any("B answer" in t for t in hist_b_texts)
            assert not any("A question" in t or "A answer" in t for t in hist_b_texts)
            assert init_u2["history"] == []
            assert init_u2["history_loaded"] is False
            assert init_u2["sessions"] == []
        finally:
            for conn in conns:
                close_quiet(conn)
            close_quiet(bridge)


# ---------------------------------------------------------------------------
# 4. switch_session decoupled from active turn + bridge navigation
# ---------------------------------------------------------------------------


def test_r18_switch_session_decoupled_and_init_scoping(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B", "C"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        daemon._overlay_add_message(
            sid_b, role="user", kind="user_input", text="B own history"
        )
        daemon._overlay_add_message(
            sid_c, role="user", kind="user_input", text="C own history"
        )
        bridge = connect_bridge(h)
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        conns: list[Any] = [overlay_a, bridge]
        try:
            nonce_a = init_a["session_nonce"]
            nonce_c = daemon._session_nonce_for(daemon.db.get_session(sid_c))
            assert nonce_a and nonce_c and nonce_a != nonce_c

            ack_a = send_prompt_with(
                overlay_a, sid_a, ag_a, "A active", request_id="req_switch_A"
            )
            assert ack_a["ok"] is True and ack_a["status"] == "dispatched"
            turn_a = ack_a["turn_id"]
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a,
                timeout=6.0,
            )
            bridge.drain(0.15)

            # Switch this overlay's observation context to C while A is active.
            overlay_a.send(
                {
                    "type": "switch_session",
                    "advisor_session_id": sid_c,
                    "ag_session_id": ag_c,
                    "session_nonce": nonce_c,
                }
            )
            init_c = overlay_a.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("switched") is True,
                timeout=4.0,
            )
            assert init_c["advisor_session_id"] == sid_c
            assert init_c["bound_session_id"] == sid_c
            assert init_c["ag_session_id"] == ag_c
            assert init_c["session_nonce"] == nonce_c
            assert init_c["blocked_by_other_session"] is True
            assert init_c["blocking_session_id"] == sid_a
            assert init_c["active_turn"] is None
            assert [s["advisor_session_id"] for s in init_c["sessions"]] == [sid_c]
            assert init_c["queue_state"]["queued"] == []
            hist_c = [str(m.get("text") or "") for m in init_c["history"]]
            assert any("C own history" in t for t in hist_c)
            assert not any(
                "B own history" in t or "A active" in t for t in hist_c
            )

            # A remains active; bridge receives no navigation/dispatch.
            active = daemon._active_turn
            assert isinstance(active, dict)
            assert active["turn_id"] == turn_a
            assert active["advisor_session_id"] == sid_a
            rows = daemon.db.list_turn_queue(limit=100)
            row_a = next(r for r in rows if r.get("turn_id") == turn_a)
            assert row_a["state"] in {"DISPATCHING", "ACTIVE"}
            bridge.assert_no_match(
                lambda m: m.get("type")
                in {
                    "activate_gemini_tab",
                    "proxy_switch_session",
                    "dispatch_prompt",
                    "fork_gemini_chat",
                    "reset_cloud_chat",
                    "set_gemini_ui",
                },
                timeout=0.2,
                label="switch_session bridge navigation",
            )

            # Bound C can send while A is active: queues with explicit scope.
            ack_c = send_prompt_with(
                overlay_a, sid_c, ag_c, "C while A active", request_id="req_c_queued"
            )
            assert ack_c["ok"] is True
            assert ack_c["status"] == "queued"
            assert ack_c["blocking_session_id"] == sid_a
            assert int(ack_c["queue_position"]) >= 1
            bridge.assert_no_match(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("advisor_session_id") == sid_c,
                timeout=0.2,
                label="C premature dispatch",
            )

            # Switch back to A: own active turn and own history only.
            overlay_a.send(
                {
                    "type": "switch_session",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "session_nonce": nonce_a,
                }
            )
            init_back = overlay_a.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("switched") is True,
                timeout=4.0,
            )
            assert init_back["advisor_session_id"] == sid_a
            assert init_back["ag_session_id"] == ag_a
            assert init_back["session_nonce"] == nonce_a
            assert init_back["blocked_by_other_session"] is False
            assert init_back["blocking_session_id"] == sid_a
            assert int(init_back["queue_position"]) == 0
            assert init_back["active_turn"] is not None
            assert init_back["active_turn"]["turn_id"] == turn_a
            assert init_back["active_turn"]["advisor_session_id"] == sid_a
            assert [s["advisor_session_id"] for s in init_back["sessions"]] == [sid_a]
            assert init_back["queue_state"]["queued"] == []
            hist_back = [str(m.get("text") or "") for m in init_back["history"]]
            assert any("A active" in t for t in hist_back)
            assert not any(
                "C own history" in t
                or "C while A active" in t
                or "B own history" in t
                for t in hist_back
            )

            # Completing A promotes C's queued turn on the bridge.
            overlay_complete(bridge, sid_a, ag_a, turn_a, "A done")
            disp_c = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("request_id") == "req_c_queued",
                timeout=6.0,
            )
            assert disp_c["advisor_session_id"] == sid_c
            assert disp_c["ag_session_id"] == ag_c
            assert disp_c["prompt"] == "C while A active"
            overlay_complete(bridge, sid_c, ag_c, disp_c["turn_id"], "C done")
        finally:
            for conn in conns:
                close_quiet(conn)


# ---------------------------------------------------------------------------
# 5. _WsHub target/nonce filter unit test
# ---------------------------------------------------------------------------


def test_r18_ws_hub_target_nonce_filter() -> None:
    class DummyLoop:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, tuple[Any, ...]]] = []

        def call_soon_threadsafe(self, fn: Any, *args: Any) -> None:
            self.calls.append((fn, args))

    hub = _WsHub()
    loop = DummyLoop()

    def subscribe(meta: dict[str, Any] | None = None, role: str = "ag_overlay") -> Any:
        sub_id, queue = hub.subscribe(loop, role=role)  # type: ignore[arg-type]
        if meta is not None:
            hub.set_sub_meta(sub_id, meta)
        return sub_id, queue

    _, q_a = subscribe(
        {
            "advisor_session_id": "adv_a",
            "ag_session_id": "ag_a",
            "session_nonce": "nonce_a",
            "binding_explicit": True,
            "session_binding": True,
        }
    )
    _, q_a_bad = subscribe(
        {
            "advisor_session_id": "adv_a",
            "ag_session_id": "ag_a",
            "session_nonce": "nonce_bad",
            "binding_explicit": True,
            "session_binding": True,
        }
    )
    _, q_b = subscribe(
        {
            "advisor_session_id": "adv_b",
            "ag_session_id": "ag_b",
            "session_nonce": "nonce_b",
            "binding_explicit": True,
            "session_binding": True,
        }
    )
    _, q_unbound = subscribe(None)
    _, q_legacy = subscribe(None, role="legacy")

    def flush() -> None:
        calls = list(loop.calls)
        loop.calls.clear()
        for fn, args in calls:
            fn(*args)

    def collect(queue: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while not queue.empty():
            out.append(queue.get_nowait())
        return out

    # Matching target + nonce reaches only the matching explicit binding.
    hub.publish(
        {"id": 1, "session_nonce": "nonce_a"},
        roles={"ag_overlay"},
        target_session_id="adv_a",
    )
    flush()
    assert collect(q_a) == [{"id": 1, "session_nonce": "nonce_a"}]
    assert collect(q_a_bad) == []
    assert collect(q_b) == []
    assert collect(q_unbound) == []
    assert collect(q_legacy) == []

    # Nonce mismatch filters an otherwise matching sid/ag subscriber.
    hub.publish(
        {"id": 2, "session_nonce": "nonce_bad"},
        roles={"ag_overlay"},
        target_session_id="adv_a",
    )
    flush()
    assert collect(q_a) == []
    assert collect(q_a_bad) == [{"id": 2, "session_nonce": "nonce_bad"}]
    assert collect(q_b) == []
    assert collect(q_unbound) == []

    # Global broadcast reaches all overlay subscriptions, not legacy.
    hub.publish({"id": 3}, roles={"ag_overlay"})
    flush()
    for queue in (q_a, q_a_bad, q_b, q_unbound):
        assert collect(queue) == [{"id": 3}]
    assert collect(q_legacy) == []


# ---------------------------------------------------------------------------
# 6. Static R17/R18 UI markers (main.jsx + built bundle.js)
# ---------------------------------------------------------------------------


def test_r18_static_overlay_ui_r17_r18_markers() -> None:
    root = Path(__file__).resolve().parent.parent
    main_path = root / "ui" / "overlay" / "src" / "main.jsx"
    bundle_path = root / "daemon" / "static" / "overlay" / "bundle.js"
    main_jsx = main_path.read_text(encoding="utf-8")
    bundle_js = bundle_path.read_text(encoding="utf-8")

    # --- R18: overlay fail-closed / nonce / history cache semantics ---
    assert re.search(
        r'if \(type !== "overlay_init"\)\s*\{\s*'
        r'if \(!shouldAcceptOverlayMessage\(msg, boundSessionRef\.current\)\) return;',
        main_jsx,
    )
    msg_idx = main_jsx.index('if (type === "overlay_message") {')
    msg_slice = main_jsx[msg_idx : msg_idx + 700]
    assert "if (!boundNow.advisor_session_id && !boundNow.ag_session_id) return;" in msg_slice
    assert msg_slice.index("if (!boundNow.advisor_session_id") < msg_slice.index(
        "setMessages((prev) => upsertMessage(prev, bubble));"
    )
    assert "const historyLoaded = msg.history_loaded !== false;" in main_jsx
    assert "const sameBoundSession = boundBeforeEmpty" in main_jsx
    hist_idx = main_jsx.index("if (historyLoaded) {")
    hist_slice = main_jsx[hist_idx : hist_idx + 400]
    assert "setMessages(incomingHistory);" in hist_slice
    assert "} else if (!sameBoundSession) {" in hist_slice
    assert "setMessages([]);" in hist_slice
    assert "history_loaded=false must keep the local cache for the same" in main_jsx
    assert "if (binding.session_nonce) authFrame.session_nonce = binding.session_nonce;" in main_jsx
    assert "session_nonce: boundNow.session_nonce" in main_jsx
    assert "session_nonce: current.session_nonce" in main_jsx
    assert "dangerouslySetInnerHTML" not in main_jsx
    assert not re.search(r"\.innerHTML\s*=", main_jsx)

    # --- R17: header menu, markdown, timestamp, model badge, bottom scroll ---
    assert 'className="web-window-btn header-menu-btn"' in main_jsx
    assert "⋯" in main_jsx
    assert 'className="header-menu"' in main_jsx
    assert "parseMarkdownBlocks(raw)" in main_jsx
    assert "renderMarkdownBlocks(blocks)" in main_jsx
    assert "renderMarkdownInline(parseInlineTokens(raw)" in main_jsx
    assert "formatMessageTimestamp(" in main_jsx
    assert 'className="bubble-ts"' in main_jsx
    assert 'title="消息时间（精确到秒）"' in main_jsx
    assert 'className="bubble-model-badge"' in main_jsx
    assert 'title="实际模型与思考强度"' in main_jsx
    assert "formatModelBadge(" in main_jsx
    assert "el.scrollTop = el.scrollHeight;" in main_jsx
    assert "el.scrollHeight - el.scrollTop - el.clientHeight < 120" in main_jsx
    assert "const applyPanelFollowDom = (x, y) => {" in main_jsx
    assert "applyPanelFollowDom(d.currX, d.currY);" in main_jsx
    assert "applyPanelFollowDom(next.x, next.y);" in main_jsx
    assert 'className="bubble-ctx-menu"' in main_jsx
    assert "clampMenuPosition(" in main_jsx
    for label in (
        "撤回",
        "撤回修改",
        "修改",
        "全选（全选对应消息）",
        "重试（重新生成回复）",
        "查看思考步骤",
    ):
        assert label in main_jsx
    assert 'className="thinking-modal"' in main_jsx
    assert "setThinkingModal({" in main_jsx
    assert "该消息未记录思考步骤" in main_jsx
    assert "uiCarbonUnavailableNotice" in main_jsx
    assert "不会绕过任何订阅限制" in main_jsx
    assert "model-unavailable-notice" in main_jsx

    # --- Built bundle includes R16/R17/R18 protocol + style markers ---
    for marker in (
        "history_loaded",
        "history_epoch",
        "session_nonce",
        "overlay_message_action",
        "withdraw_and_edit",
        "view_thinking",
        "bubble-model-badge",
        "bubble-ts",
        "bubble-ctx-menu",
        "header-menu-btn",
    ):
        assert marker in bundle_js, f"bundle.js missing marker: {marker}"
