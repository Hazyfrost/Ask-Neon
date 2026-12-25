"""R13: concurrent multi-conversation isolation and FIFO turn queue tests.

Covers bound overlay session isolation, serialized turn queue with busy guards,
stop/cancel/watchdog/disconnect recovery, bound resync/switch, per-turn soft
tool gate, background review queue ordering, stale-supersede race protection,
and hub sid/ag target filtering.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_overlay_shadow import (  # noqa: E402
    running_overlay_harness,
    ws_auth,
    ws_close_quiet,
    ws_connect,
    ws_recv,
)

from daemon.main import _WsHub  # noqa: E402

SENSITIVE_TYPES = {
    "dispatch_prompt",
    "dispatch_status",
    "gemini_stream_delta",
    "gemini_turn_complete",
    "gemini_turn_failed",
    "turn_queue_update",
    "turn_rejected",
    "proxy_stop_generation",
    "proxy_stop_ack",
    "proxy_upload_attachment",
    "proxy_upload_ack",
    "proxy_sessions_list",
    "proxy_switch_session",
    "set_gemini_ui",
    "activate_gemini_tab",
    "fork_gemini_chat",
    "reset_cloud_chat",
}


class Conn:
    """Small WS client wrapper with a backlog buffer for absence checks."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.buffer: list[dict[str, Any]] = []

    def send(self, payload: dict[str, Any]) -> None:
        self.ws.send(json.dumps(payload))

    def close(self) -> None:
        ws_close_quiet(self.ws)

    def wait_for(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 6.0,
        sink: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        for idx, msg in enumerate(self.buffer):
            if predicate(msg):
                self.buffer.pop(idx)
                if sink is not None:
                    sink.append(msg)
                return msg
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.02, deadline - time.monotonic())
            try:
                msg = ws_recv(self.ws, timeout=remaining)
            except TimeoutError:
                break
            if sink is not None:
                sink.append(msg)
            if predicate(msg):
                return msg
            self.buffer.append(msg)
        raise AssertionError(
            "timed out waiting for WS message; buffered="
            + repr(
                [
                    (m.get("type"), m.get("command"), m.get("turn_id"), m.get("status"))
                    for m in self.buffer
                ]
            )
        )

    def drain(self, timeout: float = 0.25) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                msg = ws_recv(self.ws, timeout=remaining)
            except TimeoutError:
                break
            self.buffer.append(msg)

    def all_buffered(self) -> list[dict[str, Any]]:
        return list(self.buffer)

    def assert_no_session_leak(
        self,
        forbidden_ids: set[str],
        *,
        timeout: float = 0.25,
        types: set[str] | None = None,
    ) -> None:
        self.drain(timeout)
        allowed_types = types if types is not None else SENSITIVE_TYPES
        bad: list[dict[str, Any]] = []
        for msg in self.buffer:
            if msg.get("type") not in allowed_types:
                continue
            ids = {msg.get("advisor_session_id"), msg.get("ag_session_id")}
            if ids & forbidden_ids:
                bad.append(msg)
        assert not bad, f"leaked messages for {forbidden_ids}: {bad[:3]}"

    def assert_no_match(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 0.2,
        label: str = "message",
    ) -> None:
        self.drain(timeout)
        for msg in self.buffer:
            assert not predicate(msg), f"unexpected {label}: {msg}"


def wait_until(
    predicate: Callable[[], Any], *, timeout: float = 4.0, interval: float = 0.02
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("condition not met within timeout")


def make_sessions(
    h: Any, daemon: Any, names: tuple[str, ...] = ("A", "B", "C")
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        ag = f"ag-{name}"
        sess = daemon.fork_engine.ensure_session(str(h.repo), ag)
        sid = sess["advisor_session_id"]
        url = f"https://gemini.google.com/app/r13{name.lower()}chat123"
        daemon.bind_gemini_url(sid, url)
        fresh = daemon.db.get_session(sid) or dict(sess)
        out[name] = {
            "sid": sid,
            "ag": ag,
            "url": url,
            "session": dict(fresh),
        }
    return out


def connect_bridge(h: Any) -> Conn:
    conn = Conn(ws_auth(h, "pwa_bridge"))
    conn.wait_for(lambda m: m.get("type") == "auth_ok")
    conn.wait_for(lambda m: m.get("type") == "bridge_ready")
    return conn


def connect_overlay(
    h: Any,
    *,
    sid: str | None = None,
    ag: str | None = None,
    session_binding: bool = True,
    query: str | None = None,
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
    if session_binding:
        frame["session_binding"] = True
    if sid:
        frame["advisor_session_id"] = sid
    if ag:
        frame["ag_session_id"] = ag
    conn.send(frame)
    conn.wait_for(lambda m: m.get("type") == "auth_ok")
    init = conn.wait_for(lambda m: m.get("type") == "overlay_init")
    return conn, init


def overlay_ack(
    conn: Conn,
    payload: dict[str, Any],
    *,
    command: str | None = None,
    action: str | None = None,
    timeout: float = 6.0,
    **fields: Any,
) -> dict[str, Any]:
    command = command or payload.get("type")
    action = action if action is not None else payload.get("action")
    conn.send(payload)

    def _pred(msg: dict[str, Any]) -> bool:
        if msg.get("type") != "overlay_command_ack":
            return False
        if msg.get("command") != command:
            return False
        if action is not None and msg.get("action") != action:
            return False
        for key, value in fields.items():
            if msg.get(key) != value:
                return False
        return True

    return conn.wait_for(_pred, timeout=timeout)


def send_prompt(
    conn: Conn,
    sid: str,
    ag: str,
    text: str,
    *,
    ctype: str = "user_send_to_gemini",
) -> dict[str, Any]:
    return overlay_ack(
        conn,
        {
            "type": ctype,
            "advisor_session_id": sid,
            "ag_session_id": ag,
            "text": text,
        },
        command=ctype,
    )


def bridge_delta(
    bridge: Conn,
    sid: str,
    ag: str,
    turn_id: str,
    *,
    phase: str = "answer",
    delta: str = "",
    is_final: bool = False,
    **extra: Any,
) -> None:
    payload: dict[str, Any] = {
        "type": "gemini_stream_delta",
        "advisor_session_id": sid,
        "ag_session_id": ag,
        "turn_id": turn_id,
        "phase": phase,
        "delta": delta,
        "is_final": is_final,
    }
    payload.update(extra)
    bridge.send(payload)


def overlay_complete(bridge: Conn, sid: str, ag: str, turn_id: str, text: str) -> None:
    bridge_delta(
        bridge,
        sid,
        ag,
        turn_id,
        phase="answer",
        delta=text,
        is_final=True,
        final_thinking="thinking",
        final_answer=text,
    )


def ws_error_code(msg: dict[str, Any]) -> str:
    return str(msg.get("error") or msg.get("code") or "")


# ---------------------------------------------------------------------------
# 1. Concurrent multi-session queue + strict event isolation
# ---------------------------------------------------------------------------


def test_r13_concurrent_sessions_queue_and_isolation(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon)
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, init_b = connect_overlay(h, sid=sid_b, ag=ag_b)
        overlay_c, init_c = connect_overlay(h, sid=sid_c, ag=ag_c)
        try:
            for init, sid, ag in (
                (init_a, sid_a, ag_a),
                (init_b, sid_b, ag_b),
                (init_c, sid_c, ag_c),
            ):
                assert init["bound_session_id"] == sid
                assert init["advisor_session_id"] == sid
                assert init["active_session_id"] == sid
                assert init["ag_session_id"] == ag
                assert init["bridge_connected"] is True
                assert init["queue_length"] == 0

            # A dispatches a plain prompt.
            ack_a = send_prompt(overlay_a, sid_a, ag_a, "A question")
            assert ack_a["ok"] is True
            assert ack_a["status"] == "dispatched"
            turn_a = ack_a["turn_id"]
            assert turn_a
            disp_a = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a
            )
            assert disp_a["advisor_session_id"] == sid_a
            assert disp_a["ag_session_id"] == ag_a
            assert disp_a["mode"] == "user"
            assert disp_a["prompt"] == "A question"
            status_a = overlay_a.wait_for(
                lambda m: m.get("type") == "dispatch_status"
                and m.get("turn_id") == turn_a
            )
            assert status_a["status"] == "dispatched"
            assert status_a["advisor_session_id"] == sid_a
            overlay_b.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})
            overlay_c.assert_no_session_leak({sid_a, ag_a, sid_b, ag_b})

            # B queues behind A without reaching the bridge yet.
            ack_b = send_prompt(overlay_b, sid_b, ag_b, "B question")
            assert ack_b["ok"] is True
            assert ack_b["status"] == "queued"
            assert ack_b["queued"] is True
            assert ack_b["queue_position"] == 1
            assert ack_b["blocking_session_id"] == sid_a
            turn_b = ack_b["turn_id"]
            assert turn_b and turn_b != turn_a
            q_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "queued"
            )
            assert q_b["advisor_session_id"] == sid_b
            assert q_b["queue_position"] == 1
            assert q_b["queue_length"] == 1
            assert q_b["blocking_session_id"] == sid_a
            assert (q_b.get("active_turn") or {}).get("turn_id") == turn_a
            bridge.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_c.assert_no_session_leak({sid_a, ag_a, sid_b, ag_b})

            # A streams a delta: only A sees it.
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_a,
                phase="thinking",
                delta="A-think-1",
                is_final=False,
            )
            delta_a = overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_a
            )
            assert delta_a["delta"] == "A-think-1"
            assert delta_a["thinking"] == "A-think-1"
            overlay_b.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})
            overlay_c.assert_no_session_leak({sid_a, ag_a, sid_b, ag_b})

            # A completes; B is promoted and dispatched to the bridge.
            overlay_complete(bridge, sid_a, ag_a, turn_a, "A final")
            final_a = overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_a
                and m.get("is_final") is True
            )
            assert final_a["answer"] == "A final"
            done_a = overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_a
            )
            assert done_a["advisor_session_id"] == sid_a
            rel_a = overlay_a.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_a
                and m.get("status") == "completed"
            )
            assert rel_a["queue_position"] == 0

            promoted_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "promoted"
            )
            assert promoted_b["queue_position"] == 0
            assert promoted_b["queue_length"] == 0
            disp_b = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_b
            )
            assert disp_b["advisor_session_id"] == sid_b
            assert disp_b["prompt"] == "B question"
            snap = daemon._active_turn_snapshot()
            assert snap is not None
            assert snap["turn_id"] == turn_b
            assert snap["advisor_session_id"] == sid_b
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_c.assert_no_session_leak({sid_a, ag_a, sid_b, ag_b})

            # Terminal turn events are silently dropped (late/duplicate).
            overlay_a.drain(0.1)
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_a,
                delta="LATE-A",
                is_final=True,
            )
            bridge.send(
                {
                    "type": "gemini_turn_complete",
                    "advisor_session_id": sid_a,
                    "turn_id": turn_a,
                }
            )
            bridge.drain(0.2)
            assert not any(
                m.get("type") == "error" and ws_error_code(m) == "TERMINAL_TURN"
                for m in bridge.all_buffered()
            )
            overlay_a.drain(0.15)
            for msg in overlay_a.all_buffered():
                if msg.get("type") in (
                    "gemini_stream_delta",
                    "gemini_turn_complete",
                    "turn_rejected",
                ):
                    assert msg.get("turn_id") != turn_a or msg.get("type") != "turn_rejected"
                    assert "LATE-A" not in str(msg.get("delta") or "")
            assert daemon._active_turn_snapshot()["turn_id"] == turn_b

            # Wrong-owner stream event from A while B is active is rejected.
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_b,
                delta="HACK-OWNER",
                is_final=False,
            )
            err_owner = bridge.wait_for(
                lambda m: m.get("type") == "error"
                and ws_error_code(m) == "TURN_OWNER_MISMATCH"
            )
            assert err_owner
            rej_a = overlay_a.wait_for(
                lambda m: m.get("type") == "turn_rejected"
                and m.get("code") == "TURN_OWNER_MISMATCH"
            )
            assert rej_a["advisor_session_id"] == sid_a
            assert rej_a["active_session_id"] == sid_b
            assert rej_a["active_turn_id"] == turn_b
            overlay_b.assert_no_match(
                lambda m: m.get("type") == "gemini_stream_delta"
                and "HACK-OWNER" in str(m.get("delta") or ""),
                timeout=0.2,
                label="wrong-owner delta leak",
            )

            # Wrong turn id for active owner B is rejected without stream leak.
            bridge_delta(
                bridge,
                sid_b,
                ag_b,
                "turn_bogus_wrong",
                delta="HACK-TURN",
                is_final=False,
            )
            bridge.wait_for(
                lambda m: m.get("type") == "error"
                and ws_error_code(m) == "TURN_MISMATCH"
            )
            rej_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_rejected"
                and m.get("code") == "TURN_MISMATCH"
            )
            assert rej_b["advisor_session_id"] == sid_b
            assert rej_b["active_turn_id"] == turn_b
            overlay_b.assert_no_match(
                lambda m: m.get("type") == "gemini_stream_delta"
                and "HACK-TURN" in str(m.get("delta") or ""),
                timeout=0.2,
                label="wrong-turn delta leak",
            )
            assert daemon._active_turn_snapshot()["turn_id"] == turn_b

            # B completes; queue drains; C was silent throughout and can run.
            overlay_complete(bridge, sid_b, ag_b, turn_b, "B final")
            overlay_b.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_b
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_c.assert_no_session_leak({sid_a, ag_a, sid_b, ag_b})

            ack_c = send_prompt(overlay_c, sid_c, ag_c, "C question")
            assert ack_c["status"] == "dispatched"
            turn_c = ack_c["turn_id"]
            disp_c = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_c
            )
            assert disp_c["advisor_session_id"] == sid_c
            assert disp_c["prompt"] == "C question"
            overlay_complete(bridge, sid_c, ag_c, turn_c, "C final")
            overlay_c.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_c
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_b.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})
        finally:
            overlay_c.close()
            overlay_b.close()
            overlay_a.close()
            bridge.close()


# ---------------------------------------------------------------------------
# 2. Busy isolation, cancel queued, stop flow, watchdog timeout
# ---------------------------------------------------------------------------


def test_r13_busy_isolation_and_stop_flow(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon)
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, _ = connect_overlay(h, sid=sid_b, ag=ag_b)
        overlay_c, _ = connect_overlay(h, sid=sid_c, ag=ag_c)
        try:
            ack_a = send_prompt(overlay_a, sid_a, ag_a, "A active")
            turn_a = ack_a["turn_id"]
            assert ack_a["status"] == "dispatched"
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a
            )

            # B cannot stop/upload/list/switch/model/fork/switch_session while A active.
            busy_stop = overlay_ack(
                overlay_b,
                {
                    "type": "proxy_stop_generation",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "request_id": "stop_b_1",
                },
                command="proxy_stop_generation",
                request_id="stop_b_1",
            )
            assert busy_stop["ok"] is False
            assert busy_stop["error"] == "SESSION_BUSY"
            assert busy_stop["blocking_session_id"] == sid_a
            assert busy_stop["active_turn_id"] == turn_a

            busy_upload = overlay_ack(
                overlay_b,
                {
                    "type": "proxy_upload_attachment",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "upload_id": "up_b_1",
                    "name": "note.txt",
                    "mime": "text/plain",
                    "size_bytes": 5,
                    "chunk_index": 0,
                    "chunk_total": 1,
                    "data_b64": "aGVsbG8=",
                },
                command="proxy_upload_attachment",
                upload_id="up_b_1",
            )
            assert busy_upload["ok"] is False
            assert busy_upload["error"] == "SESSION_BUSY"
            assert busy_upload["blocking_session_id"] == sid_a
            assert busy_upload["active_turn_id"] == turn_a

            busy_list = overlay_ack(
                overlay_b,
                {
                    "type": "proxy_sessions_list",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "request_id": "list_b_1",
                },
                command="proxy_sessions_list",
                request_id="list_b_1",
            )
            assert busy_list["ok"] is False and busy_list["error"] == "SESSION_BUSY"
            assert busy_list["blocking_session_id"] == sid_a

            busy_proxy_switch = overlay_ack(
                overlay_b,
                {
                    "type": "proxy_switch_session",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "request_id": "sw_b_1",
                    "url": "https://gemini.google.com/app/r13other123",
                },
                command="proxy_switch_session",
                request_id="sw_b_1",
            )
            assert busy_proxy_switch["ok"] is False
            assert busy_proxy_switch["error"] == "SESSION_BUSY"
            assert busy_proxy_switch["blocking_session_id"] == sid_a
            assert busy_proxy_switch["active_turn_id"] == turn_a

            busy_fork = overlay_ack(
                overlay_b,
                {
                    "type": "overlay_action",
                    "action": "fork_sync",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                },
                command="overlay_action",
                action="fork_sync",
            )
            assert busy_fork["ok"] is False and busy_fork["error"] == "SESSION_BUSY"
            assert busy_fork["blocking_session_id"] == sid_a
            assert busy_fork["active_turn_id"] == turn_a

            busy_model = overlay_ack(
                overlay_b,
                {
                    "type": "overlay_action",
                    "action": "set_gemini_model",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "model": "gemini-2.5-pro",
                },
                command="overlay_action",
                action="set_gemini_model",
            )
            assert busy_model["ok"] is False and busy_model["error"] == "SESSION_BUSY"
            assert busy_model["blocking_session_id"] == sid_a
            assert busy_model["active_turn_id"] == turn_a

            # R16 (intentionally supersedes R13 busy rejection): ag_overlay
            # switch_session only re-binds this overlay's observation context.
            # It never blocks on A's active turn, never stops A, and never
            # navigates the shared browser bridge.
            overlay_b.send(
                {
                    "type": "switch_session",
                    "ag_session_id": ag_c,
                }
            )
            switched_c = overlay_b.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_c
            )
            assert switched_c["bound_session_id"] == sid_c
            assert switched_c["ag_session_id"] == ag_c
            assert switched_c.get("switched") is True
            assert switched_c.get("blocked_by_other_session") is True
            assert switched_c.get("blocking_session_id") == sid_a
            # Restore overlay_b observation binding to B (still decoupled).
            overlay_b.send({"type": "switch_session", "ag_session_id": ag_b})
            switched_b = overlay_b.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_b
            )
            assert switched_b["bound_session_id"] == sid_b
            assert switched_b.get("switched") is True

            # No B-side operations reached the bridge.
            bridge.assert_no_session_leak(
                {sid_b, ag_b, sid_c, ag_c},
                timeout=0.3,
            )
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_a
            assert snap["state"] == "dispatching"

            # Queue B then C; cancel B shifts C into position 1.
            ack_b = send_prompt(overlay_b, sid_b, ag_b, "B queued")
            turn_b = ack_b["turn_id"]
            assert ack_b["status"] == "queued"
            assert ack_b["queue_position"] == 1
            overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "queued"
                and m.get("queue_position") == 1
                and m.get("queue_length") == 1
            )
            ack_c = send_prompt(overlay_c, sid_c, ag_c, "C queued")
            turn_c = ack_c["turn_id"]
            assert ack_c["status"] == "queued"
            assert ack_c["queue_position"] == 2
            assert ack_c["blocking_session_id"] == sid_a
            overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_c
                and m.get("status") == "queued"
                and m.get("queue_position") == 2
                and m.get("queue_length") == 2
            )
            bridge.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c}, timeout=0.2)

            cancel_b = overlay_ack(
                overlay_b,
                {
                    "type": "cancel_queued_prompt",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "turn_id": turn_b,
                },
                command="cancel_queued_prompt",
            )
            assert cancel_b["ok"] is True
            assert cancel_b["cancelled"] is True
            assert cancel_b["turn_id"] == turn_b
            assert cancel_b["queue_length"] == 1
            overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "cancelled"
            )
            overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_c
                and m.get("status") == "queued"
                and m.get("queue_position") == 1
                and m.get("queue_length") == 1
                and m.get("blocking_session_id") == sid_a
            )

            # A stops: bridge receives stop with active turn_id, state becomes stopping.
            stop_ack = overlay_ack(
                overlay_a,
                {
                    "type": "proxy_stop_generation",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "request_id": "stop_a_1",
                },
                command="proxy_stop_generation",
                request_id="stop_a_1",
            )
            assert stop_ack["ok"] is True
            assert stop_ack["turn_id"] == turn_a
            stop_cmd = bridge.wait_for(
                lambda m: m.get("type") == "proxy_stop_generation"
                and m.get("advisor_session_id") == sid_a
                and m.get("request_id") == "stop_a_1"
            )
            assert stop_cmd["turn_id"] == turn_a
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["state"] == "stopping"
            assert snap["turn_id"] == turn_a

            # Late A delta/complete while stopping are suppressed silently.
            overlay_a.drain(0.1)
            bridge_delta(bridge, sid_a, ag_a, turn_a, delta="STOPPED-LATE", is_final=True)
            bridge.send(
                {
                    "type": "gemini_turn_complete",
                    "advisor_session_id": sid_a,
                    "turn_id": turn_a,
                }
            )
            bridge.drain(0.2)
            assert not any(
                m.get("type") == "error" and ws_error_code(m) == "STOPPING_SUPPRESSED"
                for m in bridge.all_buffered()
            )
            overlay_a.drain(0.15)
            assert not any(
                m.get("type") in ("gemini_stream_delta", "gemini_turn_complete")
                and "STOPPED-LATE" in str(m.get("delta") or "")
                for m in overlay_a.all_buffered()
            )
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["state"] == "stopping"

            # Bridge proxy_stop_ack releases A and promotes C.
            bridge.send(
                {
                    "type": "proxy_stop_ack",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "request_id": "stop_a_1",
                    "turn_id": turn_a,
                    "ok": True,
                    "stopped": True,
                }
            )
            stop_resp = bridge.wait_for(
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "proxy_stop_ack"
                and m.get("request_id") == "stop_a_1"
            )
            assert stop_resp["ok"] is True and stop_resp["turn_id"] == turn_a
            stop_card = overlay_a.wait_for(
                lambda m: m.get("type") == "proxy_stop_ack"
                and m.get("turn_id") == turn_a
            )
            assert stop_card["ok"] is True and stop_card["stopped"] is True
            overlay_a.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_a
                and m.get("status") == "stopped"
            )
            promoted_c = overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_c
                and m.get("status") == "promoted"
            )
            assert promoted_c["queue_position"] == 0
            assert promoted_c["queue_length"] == 0
            disp_c = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_c
            )
            assert disp_c["advisor_session_id"] == sid_c
            assert disp_c["prompt"] == "C queued"
            assert daemon._active_turn_snapshot()["turn_id"] == turn_c
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_b.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})

            # Cancelling the active turn is rejected as TURN_ALREADY_ACTIVE.
            cancel_active = overlay_ack(
                overlay_c,
                {
                    "type": "cancel_queued_prompt",
                    "advisor_session_id": sid_c,
                    "ag_session_id": ag_c,
                    "turn_id": turn_c,
                },
                command="cancel_queued_prompt",
            )
            assert cancel_active["ok"] is False
            assert cancel_active["error"] == "TURN_ALREADY_ACTIVE"
            assert cancel_active["active_turn_id"] == turn_c

            # Dispatch timeout watchdog releases C, notifies timeout, idle again.
            released_tid = daemon._turn_watchdog_tick(now=time.time() + 1000.0)
            assert released_tid == turn_c
            assert daemon._active_turn_snapshot() is None
            timeout_msg = overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_c
                and m.get("status") == "timeout"
            )
            assert timeout_msg["queue_length"] == 0
            assert "超时" in str(timeout_msg.get("message") or "")
            overlay_a.assert_no_session_leak({sid_b, ag_b, sid_c, ag_c})
            overlay_b.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})
        finally:
            overlay_c.close()
            overlay_b.close()
            overlay_a.close()
            bridge.close()


# ---------------------------------------------------------------------------
# 3. Bridge disconnect/reconnect queue preservation + overlay disconnect
# ---------------------------------------------------------------------------


def test_r13_bridge_disconnect_reconnect_and_overlay_resilience(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        bridge1 = connect_bridge(h)
        overlay_a, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, _ = connect_overlay(h, sid=sid_b, ag=ag_b)
        bridge2: Conn | None = None
        overlay_b2: Conn | None = None
        try:
            ack_a = send_prompt(overlay_a, sid_a, ag_a, "A before disconnect")
            turn_a = ack_a["turn_id"]
            bridge1.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a
            )
            bridge_delta(
                bridge1,
                sid_a,
                ag_a,
                turn_a,
                delta="A streaming",
                is_final=False,
            )
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_a
            )
            ack_b = send_prompt(overlay_b, sid_b, ag_b, "B survives disconnect")
            turn_b = ack_b["turn_id"]
            assert ack_b["status"] == "queued" and ack_b["queue_position"] == 1
            overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "queued"
            )

            bridge1.close()
            bridge1 = None
            wait_until(
                lambda: not daemon.ws_hub.has_role("pwa_bridge")
                and daemon._active_turn_snapshot() is None
            )
            fail_a = overlay_a.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_a
                and m.get("status") == "failed"
            )
            assert fail_a["queue_length"] == 1
            assert "断开" in str(fail_a.get("message") or "")
            requeued_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "queued"
                and m.get("blocking_session_id") is None
            )
            assert requeued_b["queue_position"] == 1
            assert requeued_b["queue_length"] == 1

            # Reconnecting the bridge promotes the preserved queued turn.
            bridge2 = connect_bridge(h)
            promoted_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "promoted"
            )
            assert promoted_b["queue_position"] == 0
            disp_b = bridge2.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_b
            )
            assert disp_b["advisor_session_id"] == sid_b
            assert disp_b["prompt"] == "B survives disconnect"
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_b

            # Overlay WS disconnect does not release active turn.
            overlay_b.close()
            overlay_b = None
            time.sleep(0.2)
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_b
            overlay_b2, init_b2 = connect_overlay(h, sid=sid_b, ag=ag_b)
            assert init_b2["bound_session_id"] == sid_b
            assert init_b2["active_session_id"] == sid_b
            assert (init_b2.get("active_turn") or {}).get("turn_id") == turn_b
            assert init_b2["queue_length"] == 0

            # A sees none of B's queue/stream events.
            overlay_a.assert_no_session_leak({sid_b, ag_b})
            overlay_complete(bridge2, sid_b, ag_b, turn_b, "B final after reconnect")
            overlay_b2.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_b
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
            overlay_a.assert_no_session_leak({sid_b, ag_b})
        finally:
            if overlay_b2 is not None:
                overlay_b2.close()
            if overlay_b is not None:
                overlay_b.close()
            overlay_a.close()
            if bridge2 is not None:
                bridge2.close()
            if bridge1 is not None:
                bridge1.close()


# ---------------------------------------------------------------------------
# 4. Binding variants, legacy fallback, switch busy/idle, meta sync
# ---------------------------------------------------------------------------


def test_r13_bound_resync_switch_and_legacy_fallback(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon)
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        bridge = connect_bridge(h)

        # Frame binding with ag-only; server resolves missing advisor_session_id.
        overlay_a, init_a = connect_overlay(h, ag=ag_a)
        assert init_a["bound_session_id"] == sid_a
        assert init_a["advisor_session_id"] == sid_a
        assert init_a["active_session_id"] == sid_a
        assert init_a["ag_session_id"] == ag_a

        # Query-param binding with sid-only; server resolves missing ag_session_id.
        overlay_bq, init_bq = connect_overlay(
            h, query=f"session_binding=1&advisor_session_id={sid_b}"
        )
        assert init_bq["bound_session_id"] == sid_b
        assert init_bq["advisor_session_id"] == sid_b
        assert init_bq["active_session_id"] == sid_b
        assert init_bq["ag_session_id"] == ag_b

        # R18 (intentionally supersedes R13 legacy broadcast): unbound overlay
        # init is fail-closed (no global active session/history/nonce) and
        # never receives targeted session traffic.
        legacy = Conn(ws_auth(h, "ag_overlay"))
        legacy.wait_for(lambda m: m.get("type") == "auth_ok")
        legacy_init = legacy.wait_for(lambda m: m.get("type") == "overlay_init")
        assert legacy_init["type"] == "overlay_init"
        assert legacy_init.get("advisor_session_id") is None
        assert legacy_init.get("ag_session_id") is None
        assert legacy_init.get("active_session_id") is None
        assert legacy_init.get("history_loaded") is False
        assert not (legacy_init.get("history") or legacy_init.get("messages"))
        try:
            # Bound overlay cannot command another session.
            mismatch = overlay_ack(
                overlay_a,
                {
                    "type": "user_send_to_gemini",
                    "advisor_session_id": sid_b,
                    "ag_session_id": ag_b,
                    "text": "cross session hack",
                },
                command="user_send_to_gemini",
                ok=False,
            )
            assert mismatch["error"] == "SESSION_MISMATCH"
            bridge.assert_no_match(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("advisor_session_id") == sid_b,
                timeout=0.2,
                label="mismatch dispatch",
            )

            # A dispatches; bound A receives its own status while bound B and
            # unbound legacy receive no targeted session traffic (R18 fail-closed).
            ack_a = send_prompt(overlay_a, sid_a, ag_a, "A prompt")
            turn_a = ack_a["turn_id"]
            assert ack_a["status"] == "dispatched"
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a
            )
            a_status = overlay_a.wait_for(
                lambda m: m.get("type") == "dispatch_status"
                and m.get("advisor_session_id") == sid_a
                and m.get("turn_id") == turn_a
            )
            assert a_status["status"] == "dispatched"
            legacy.assert_no_match(
                lambda m: m.get("type")
                in ("dispatch_status", "dispatch_prompt", "gemini_stream_delta")
                and m.get("advisor_session_id") == sid_a,
                timeout=0.25,
                label="legacy unbound targeted event",
            )
            overlay_bq.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c})

            # R16 (intentionally supersedes R13 busy rejection): switch_session
            # during A's active turn re-binds only this overlay without stopping
            # A or navigating the shared bridge.
            overlay_bq.send({"type": "switch_session", "ag_session_id": ag_c})
            switched_c = overlay_bq.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_c
            )
            assert switched_c["bound_session_id"] == sid_c
            assert switched_c.get("switched") is True
            assert switched_c.get("blocked_by_other_session") is True
            assert switched_c.get("blocking_session_id") == sid_a
            bridge.assert_no_match(
                lambda m: m.get("type") == "activate_gemini_tab"
                and m.get("advisor_session_id") == sid_c,
                timeout=0.25,
                label="switch_session bridge navigation",
            )
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_a

            overlay_complete(bridge, sid_a, ag_a, turn_a, "A done")
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_a
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)

            # Idle switch_session updates binding and returns targeted init;
            # R16 keeps the shared bridge untouched (no tab activation).
            overlay_bq.send({"type": "switch_session", "ag_session_id": ag_b})
            init_b2 = overlay_bq.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_b
            )
            assert init_b2["bound_session_id"] == sid_b
            assert init_b2.get("switched") is True
            overlay_bq.send(
                {
                    "type": "switch_session",
                    "ag_session_id": ag_c,
                }
            )
            init_c = overlay_bq.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_c
            )
            assert init_c["bound_session_id"] == sid_c
            assert init_c["active_session_id"] == sid_c
            assert init_c["ag_session_id"] == ag_c
            bridge.assert_no_match(
                lambda m: m.get("type") == "activate_gemini_tab"
                and m.get("advisor_session_id") == sid_c,
                timeout=0.25,
                label="switch_session bridge navigation",
            )

            # Old bound session events no longer reach the switched overlay
            # or the unbound legacy client (R18 fail-closed).
            orphan_turn = "turn_orphan_b_1"
            bridge_delta(
                bridge,
                sid_b,
                ag_b,
                orphan_turn,
                delta="ghost from old B",
                is_final=True,
                final_answer="ghost from old B",
            )
            overlay_bq.assert_no_session_leak({sid_b, ag_b}, timeout=0.25)
            legacy.assert_no_session_leak({sid_b, ag_b}, timeout=0.25)

            # Prompt through switched overlay B->C works end to end.
            ack_c = send_prompt(overlay_bq, sid_c, ag_c, "C via switched overlay")
            turn_c = ack_c["turn_id"]
            assert ack_c["advisor_session_id"] == sid_c
            assert ack_c["status"] == "dispatched"
            disp_c = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_c
            )
            assert disp_c["advisor_session_id"] == sid_c
            overlay_complete(bridge, sid_c, ag_c, turn_c, "C done")
            overlay_bq.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_c
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
            overlay_bq.drain(0.35)
            overlay_bq.buffer.clear()

            # Unknown session switch updates binding; later session creation syncs meta.
            overlay_bq.send(
                {
                    "type": "switch_session",
                    "ag_session_id": "ag-NEW-R13",
                }
            )
            init_new = overlay_bq.wait_for(
                lambda m: m.get("type") == "overlay_init"
                and m.get("ag_session_id") == "ag-NEW-R13"
            )
            assert init_new["advisor_session_id"] is None
            assert init_new["bound_session_id"] is None
            assert init_new["active_session_id"] is None
            sess_new = daemon.fork_engine.ensure_session(str(h.repo), "ag-NEW-R13")
            sid_new = sess_new["advisor_session_id"]
            daemon.bind_gemini_url(
                sid_new, "https://gemini.google.com/app/r13newchat123"
            )
            ack_new = send_prompt(overlay_bq, sid_new, "ag-NEW-R13", "new session prompt")
            assert ack_new["ok"] is True
            assert ack_new["advisor_session_id"] == sid_new
            assert ack_new["ag_session_id"] == "ag-NEW-R13"
            turn_new = ack_new["turn_id"]
            disp_new = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_new
            )
            assert disp_new["advisor_session_id"] == sid_new
            overlay_complete(bridge, sid_new, "ag-NEW-R13", turn_new, "new done")
            overlay_bq.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_new
                and m.get("advisor_session_id") == sid_new
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
            overlay_bq.assert_no_session_leak({sid_a, ag_a, sid_c, ag_c}, timeout=0.2)
        finally:
            legacy.close()
            overlay_bq.close()
            overlay_a.close()
            bridge.close()


# ---------------------------------------------------------------------------
# 5. Per-turn soft tool gate + background review queue ordering
# ---------------------------------------------------------------------------


def test_r13_per_turn_soft_gate_and_background_review_queue(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon)
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, _ = connect_overlay(h, sid=sid_b, ag=ag_b)
        overlay_c, _ = connect_overlay(h, sid=sid_c, ag=ag_c)
        try:
            # A plain prompt disables soft tools for this turn.
            ack_a = send_prompt(overlay_a, sid_a, ag_a, "plain question")
            turn_a = ack_a["turn_id"]
            assert ack_a["status"] == "dispatched"
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_a
            )
            assert daemon.remote_soft_tool_gate_active() is True

            # B tool prompt queues without mutating A's gate.
            ack_b = send_prompt(
                overlay_b,
                sid_b,
                ag_b,
                "/ag-advisor @antigravity-gemini-advisor-remote run tool",
            )
            turn_b = ack_b["turn_id"]
            assert ack_b["status"] == "queued"
            assert ack_b["queue_position"] == 1
            assert daemon.remote_soft_tool_gate_active() is True

            # Background review prompt queues behind user turns (priority 1).
            sess_c = daemon.db.get_session(sid_c) or dict(S["C"]["session"])
            review_admission = daemon._dispatch_prompt_async(
                session=dict(sess_c),
                prompt="[background review] check diff",
                mode="review",
            )
            assert isinstance(review_admission, dict)
            assert review_admission["queued"] is True
            assert review_admission["status"] == "queued"
            assert review_admission["queue_position"] == 2
            assert review_admission["blocking_session_id"] == sid_a
            turn_rev = review_admission["turn_id"]
            assert turn_rev and turn_rev not in (turn_a, turn_b)
            q_rev = overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_rev
                and m.get("status") == "queued"
            )
            assert q_rev["queue_position"] == 2
            assert q_rev["queue_length"] == 2
            assert q_rev["blocking_session_id"] == sid_a
            assert daemon.remote_soft_tool_gate_active() is True

            # A finishes -> B (priority 0) promoted with tools enabled.
            overlay_complete(bridge, sid_a, ag_a, turn_a, "plain done")
            overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_a
            )
            promoted_b = overlay_b.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_b
                and m.get("status") == "promoted"
            )
            assert promoted_b["queue_length"] == 1
            disp_b = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_b
            )
            assert disp_b["mode"] == "user"
            assert disp_b["prompt"].startswith("/ag-advisor")
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_b
            assert daemon.remote_soft_tool_gate_active() is False
            q_rev2 = overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_rev
                and m.get("status") == "queued"
                and m.get("queue_position") == 1
                and m.get("queue_length") == 1
            )
            assert q_rev2["blocking_session_id"] == sid_b
            bridge.assert_no_match(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_rev,
                timeout=0.2,
                label="early review dispatch",
            )

            # B finishes -> background review promoted/dispatched for session C.
            overlay_complete(bridge, sid_b, ag_b, turn_b, "tool done")
            overlay_b.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_b
            )
            promoted_rev = overlay_c.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_rev
                and m.get("status") == "promoted"
            )
            assert promoted_rev["queue_position"] == 0
            assert promoted_rev["queue_length"] == 0
            disp_rev = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_rev
            )
            assert disp_rev["mode"] == "review"
            assert disp_rev["advisor_session_id"] == sid_c
            assert disp_rev["prompt"] == "[background review] check diff"
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_rev
            assert daemon.remote_soft_tool_gate_active() is True
            overlay_a.assert_no_session_leak({sid_c, ag_c})
            overlay_b.assert_no_session_leak({sid_c, ag_c})

            overlay_complete(bridge, sid_c, ag_c, turn_rev, "review done")
            overlay_c.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_rev
            )
            wait_until(lambda: daemon._active_turn_snapshot() is None)
        finally:
            overlay_c.close()
            overlay_b.close()
            overlay_a.close()
            bridge.close()


# ---------------------------------------------------------------------------
# 6. Supersede race protection + turn_id passthrough
# ---------------------------------------------------------------------------


def test_r13_supersede_race_and_turn_id_passthrough(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A",))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        bridge = connect_bridge(h)
        overlay_a, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        orig_deliver = daemon._deliver_entry
        gate = threading.Event()
        entered: list[str] = []

        def delayed_deliver(entry: dict[str, Any], *, from_queue: bool = False) -> Any:
            entered.append(str(entry.get("turn_id")))
            gate.wait(3.0)
            return orig_deliver(entry, from_queue=from_queue)

        daemon._deliver_entry = delayed_deliver  # type: ignore[method-assign]
        try:
            ack_1 = send_prompt(overlay_a, sid_a, ag_a, "first prompt")
            turn_1 = ack_1["turn_id"]
            assert ack_1["status"] == "dispatched"
            # Second prompt arrives before first delivery publishes: supersedes turn 1.
            ack_2 = send_prompt(overlay_a, sid_a, ag_a, "second prompt")
            turn_2 = ack_2["turn_id"]
            assert ack_2["status"] == "dispatched"
            assert turn_2 != turn_1
            wait_until(lambda: len(entered) >= 1)
            gap = overlay_a.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_1
                and m.get("status") == "superseded"
            )
            assert gap["queue_position"] == 0
        finally:
            gate.set()
            daemon._deliver_entry = orig_deliver  # type: ignore[method-assign]

        try:
            disp = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_2
            )
            assert disp["prompt"] == "second prompt"
            assert disp["advisor_session_id"] == sid_a
            status = overlay_a.wait_for(
                lambda m: m.get("type") == "dispatch_status"
                and m.get("turn_id") == turn_2
            )
            assert status["status"] == "dispatched"
            # Superseded first turn must never be delivered to the bridge.
            bridge.drain(0.3)
            assert not any(
                m.get("type") == "dispatch_prompt" and m.get("turn_id") == turn_1
                for m in bridge.all_buffered()
            )
            overlay_a.assert_no_match(
                lambda m: m.get("type") == "dispatch_status"
                and m.get("turn_id") == turn_1,
                timeout=0.2,
                label="stale dispatch_status",
            )
            snap = daemon._active_turn_snapshot()
            assert snap is not None and snap["turn_id"] == turn_2
            assert snap["state"] == "dispatching"

            # dispatch_ack carries turn_id and activates streaming state.
            bridge.send(
                {
                    "type": "dispatch_ack",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "turn_id": turn_2,
                    "mode": "user",
                    "ok": True,
                    "stage": "SUBMITTED",
                }
            )
            wait_until(
                lambda: (daemon._active_turn_snapshot() or {}).get("state")
                == "streaming"
            )
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_2,
                phase="answer",
                delta="stream-token",
                is_final=False,
            )
            delta = overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_2
            )
            assert delta["delta"] == "stream-token"
            assert delta["task_id"] is None

            # Stale superseded turn event is dropped silently.
            bridge_delta(
                bridge,
                sid_a,
                ag_a,
                turn_1,
                delta="GHOST-SUPERSEDED",
                is_final=True,
            )
            bridge.drain(0.2)
            overlay_a.drain(0.15)
            assert not any(
                m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_1
                and "GHOST-SUPERSEDED" in str(m.get("delta") or "")
                for m in overlay_a.all_buffered()
            )
            assert daemon._active_turn_snapshot()["turn_id"] == turn_2

            overlay_complete(bridge, sid_a, ag_a, turn_2, "second done")
            done = overlay_a.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_2
            )
            assert done["advisor_session_id"] == sid_a
            wait_until(lambda: daemon._active_turn_snapshot() is None)
        finally:
            overlay_a.close()
            bridge.close()


# ---------------------------------------------------------------------------
# 7. _WsHub sid/ag target filter (unit)
# ---------------------------------------------------------------------------


def test_r13_ws_hub_session_target_filter() -> None:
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

    _, q_ab = subscribe(
        {
            "advisor_session_id": "adv_a",
            "ag_session_id": "ag_a",
            "binding_explicit": True,
        }
    )
    _, q_ag = subscribe({"ag_session_id": "ag_only", "binding_explicit": True})
    _, q_sid = subscribe({"advisor_session_id": "adv_only", "binding_explicit": True})
    _, q_unbound = subscribe(None)
    _, q_empty_explicit = subscribe({"binding_explicit": True})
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

    # R18 (intentionally supersedes R13 unbound fan-out): targeted publishes
    # never reach unbound overlays; only explicitly bound matching targets do.
    hub.publish({"id": 1}, roles={"ag_overlay"}, target_session_id="adv_a")
    flush()
    assert collect(q_ab) == [{"id": 1}]
    assert collect(q_ag) == []
    assert collect(q_sid) == []
    assert collect(q_unbound) == []
    assert collect(q_empty_explicit) == []
    assert collect(q_legacy) == []

    hub.publish({"id": 2}, roles={"ag_overlay"}, target_session_id="ag_only")
    flush()
    assert collect(q_ab) == []
    assert collect(q_ag) == [{"id": 2}]
    assert collect(q_sid) == []
    assert collect(q_unbound) == []
    assert collect(q_empty_explicit) == []
    assert collect(q_legacy) == []

    hub.publish({"id": 3}, roles={"ag_overlay"}, target_session_id="ag_a")
    flush()
    assert collect(q_ab) == [{"id": 3}]
    assert collect(q_ag) == []
    assert collect(q_unbound) == []

    hub.publish({"id": 4}, roles={"ag_overlay"}, target_session_id="adv_only")
    flush()
    assert collect(q_ab) == []
    assert collect(q_ag) == []
    assert collect(q_sid) == [{"id": 4}]
    assert collect(q_unbound) == []

    # Global broadcast reaches every overlay including explicit unbound placeholder.
    hub.publish({"id": 5}, roles={"ag_overlay"})
    flush()
    for queue in (q_ab, q_ag, q_sid, q_unbound, q_empty_explicit):
        assert collect(queue) == [{"id": 5}]
    assert collect(q_legacy) == []
