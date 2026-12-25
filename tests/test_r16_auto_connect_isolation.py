"""R16: multi-session auto-connect, offline queue recovery and isolation tests.

Covers silent background engine auto-connect (single-flight, no focus steal),
backoff degradation to ENGINE_DEGRADED with persisted notices, offline queue TTL
and ISO expires_at persistence, daemon restart recovery of in-flight/queued rows
and persisted overlay history (model/thinking_level/thinking), request_id
idempotency, overlay message actions, bridge epoch/stop barrier/terminal guards,
and strict Gemini chat binding rules.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_overlay_shadow import (  # noqa: E402
    OverlayHarness,
    running_overlay_harness,
)

from test_r13_concurrency_isolation import (  # noqa: E402
    Conn,
    bridge_delta,
    connect_bridge,
    connect_overlay,
    make_sessions,
    overlay_ack,
    overlay_complete,
    send_prompt,
    wait_until,
)

from daemon.main import ApiError  # noqa: E402


class RecordingWindowShell:
    """Minimal window_shell stub recording silent auto-connect calls."""

    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        gate: threading.Event | None = None,
    ) -> None:
        self.result = dict(result) if result is not None else {"ok": True, "launched": True}
        self.gate = gate
        self.launch_calls: list[tuple[str, dict[str, Any]]] = []
        self.show_calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def ensure_background_engine(self, url: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.launch_calls.append((url, dict(kwargs)))
        if self.gate is not None:
            self.gate.wait(timeout=4.0)
        return dict(self.result)

    def show_web_window(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.show_calls.append(dict(kwargs))
        return {"ok": True, "shown": True}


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


def close_quiet(conn: Any) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 1. Offline queue + silent auto-connect single-flight + FIFO promotion
# ---------------------------------------------------------------------------


def test_r16_offline_queue_auto_connect_single_flight_and_fifo(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        original_shell = daemon.window_shell
        gate = threading.Event()
        gate.clear()
        fake_shell = RecordingWindowShell(gate=gate)
        daemon.window_shell = fake_shell
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        overlay_b, init_b = connect_overlay(h, sid=sid_b, ag=ag_b)
        bridge: Conn | None = None
        try:
            assert init_a["bridge_connected"] is False
            assert init_b["bridge_connected"] is False

            ack1 = send_prompt_with(
                overlay_a, sid_a, ag_a, "offline A1", request_id="req_a1"
            )
            assert ack1["ok"] is True
            assert ack1["status"] == "waiting_bridge"
            assert ack1["waiting_bridge"] is True
            wait_until(lambda: len(fake_shell.launch_calls) >= 1, timeout=4.0)

            # While the auto-connect thread is blocked, extra offline prompts
            # must share the single-flight launch attempt.
            ack2 = send_prompt_with(
                overlay_b, sid_b, ag_b, "offline B2", request_id="req_b2"
            )
            ack3 = send_prompt_with(
                overlay_a, sid_a, ag_a, "offline A3", request_id="req_a3"
            )
            assert ack2["ok"] is True and ack2["status"] == "waiting_bridge"
            assert ack3["ok"] is True and ack3["status"] == "waiting_bridge"
            time.sleep(0.1)
            assert len(fake_shell.launch_calls) == 1
            url, launch_kwargs = fake_shell.launch_calls[0]
            assert "gemini.google.com" in url
            assert launch_kwargs.get("explicit_user_action") is False
            assert str(launch_kwargs.get("trigger_source") or "").startswith(
                "r16_auto_connect:"
            )
            assert fake_shell.show_calls == []
            assert daemon._auto_connect_inflight is True

            # Connecting the bridge resets auto-connect and promotes FIFO.
            bridge = connect_bridge(h)
            gate.set()
            daemon._wait_auto_connect_idle(timeout=4.0)
            assert len(fake_shell.launch_calls) == 1
            assert fake_shell.show_calls == []

            expected = (
                ("offline A1", sid_a, ag_a, "req_a1", overlay_a),
                ("offline B2", sid_b, ag_b, "req_b2", overlay_b),
                ("offline A3", sid_a, ag_a, "req_a3", overlay_a),
            )
            for prompt_text, sid, ag, req_id, session_overlay in expected:
                disp = bridge.wait_for(
                    lambda m, p=prompt_text: m.get("type") == "dispatch_prompt"
                    and m.get("prompt") == p,
                    timeout=6.0,
                )
                assert disp["advisor_session_id"] == sid
                assert disp["ag_session_id"] == ag
                assert disp["request_id"] == req_id
                assert disp["mode"] == "user"
                turn_id = disp["turn_id"]
                assert turn_id
                overlay_complete(bridge, sid, ag, turn_id, f"done {prompt_text}")
                session_overlay.wait_for(
                    lambda m, t=turn_id: m.get("type") == "gemini_turn_complete"
                    and m.get("turn_id") == t,
                    timeout=6.0,
                )
        finally:
            gate.set()
            close_quiet(bridge)
            close_quiet(overlay_a)
            close_quiet(overlay_b)
            daemon.window_shell = original_shell


# ---------------------------------------------------------------------------
# 2. Auto-connect backoff degradation + persistence + recovery
# ---------------------------------------------------------------------------


def test_r16_auto_connect_backoff_degraded_and_recovery(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A",))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        original_shell = daemon.window_shell
        fake_shell = RecordingWindowShell(result={"ok": False, "error": "launch_failed"})
        daemon.window_shell = fake_shell
        daemon.auto_connect_backoff_s = [0.0, 0.0, 0.0]
        daemon.max_auto_connect_attempts = 2
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        bridge: Conn | None = None
        try:
            assert init_a["bridge_connected"] is False
            ack = send_prompt_with(
                overlay_a, sid_a, ag_a, "degraded prompt", request_id="req_deg"
            )
            assert ack["ok"] is True and ack["status"] == "waiting_bridge"
            daemon._wait_auto_connect_idle(timeout=5.0)
            wait_until(lambda: daemon._engine_degraded is True, timeout=3.0)
            assert len(fake_shell.launch_calls) == 2
            attempts = [item.get("attempt") for item in daemon._auto_connect_history[:2]]
            assert attempts == [0, 1]
            assert all(
                call[1].get("explicit_user_action") is False
                for call in fake_shell.launch_calls
            )
            assert fake_shell.show_calls == []

            degraded = overlay_a.wait_for(
                lambda m: m.get("type") == "engine_degraded", timeout=4.0
            )
            assert degraded["code"] == "ENGINE_DEGRADED"
            assert degraded["advisor_session_id"] == sid_a
            assert degraded["attempts"] == 2
            assert "自动唤醒失败" in str(degraded.get("message") or "")

            wait_until(
                lambda: any(
                    "ENGINE_DEGRADED" in str(m.get("text") or "")
                    for m in daemon.overlay_hub.store.get_messages(sid_a, limit=100)
                ),
                timeout=3.0,
            )
            db_msgs = daemon.db.list_session_messages(sid_a, limit=100)
            assert any(
                "ENGINE_DEGRADED" in str(m.get("content") or "") for m in db_msgs
            )
            waiting_entries = daemon._waiting_bridge_entries()
            assert len(waiting_entries) == 1
            assert waiting_entries[0]["prompt"] == "degraded prompt"
            rows = daemon.db.list_turn_queue(limit=100)
            deg_row = next(r for r in rows if r.get("request_id") == "req_deg")
            assert deg_row["state"] == "WAITING_BRIDGE"

            # Degraded state prevents duplicate launch loops.
            ack2 = send_prompt_with(
                overlay_a, sid_a, ag_a, "while degraded", request_id="req_deg2"
            )
            assert ack2["ok"] is True and ack2["status"] == "waiting_bridge"
            time.sleep(0.1)
            assert len(fake_shell.launch_calls) == 2

            # Reconnecting the bridge resets degraded state and promotes FIFO.
            bridge = connect_bridge(h)
            wait_until(lambda: daemon._engine_degraded is False, timeout=3.0)
            assert int(daemon._auto_connect_attempt) == 0
            disp1 = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("request_id") == "req_deg",
                timeout=6.0,
            )
            assert disp1["prompt"] == "degraded prompt"
            assert disp1["advisor_session_id"] == sid_a
            overlay_complete(bridge, sid_a, ag_a, disp1["turn_id"], "degraded done")
            disp2 = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("request_id") == "req_deg2",
                timeout=6.0,
            )
            assert disp2["prompt"] == "while degraded"
            assert len(fake_shell.launch_calls) == 2
        finally:
            close_quiet(bridge)
            close_quiet(overlay_a)
            daemon.window_shell = original_shell


# ---------------------------------------------------------------------------
# 3. Offline TTL + ISO expires_at persistence + watchdog BRIDGE_UNAVAILABLE
# ---------------------------------------------------------------------------


def test_r16_offline_ttl_iso_persistence_and_watchdog(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A",))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        daemon._trigger_auto_connect = lambda *args, **kwargs: False  # type: ignore[method-assign]
        overlay_a, init_a = connect_overlay(h, sid=sid_a, ag=ag_a)
        try:
            assert init_a["bridge_connected"] is False
            # Numeric/ISO decoding helpers.
            assert daemon._decode_turn_expires_at(1700000000) == 1700000000.0
            assert daemon._decode_turn_expires_at("1700000000") == 1700000000.0
            encoded = daemon._encode_turn_expires_at(1700000000)
            assert isinstance(encoded, str)
            assert daemon._decode_turn_expires_at(encoded) == 1700000000.0

            ack = send_prompt_with(
                overlay_a, sid_a, ag_a, "ttl prompt", request_id="req_ttl"
            )
            assert ack["ok"] is True and ack["status"] == "waiting_bridge"
            rows = daemon.db.list_turn_queue(limit=100)
            row = next(r for r in rows if r.get("request_id") == "req_ttl")
            assert row["state"] == "WAITING_BRIDGE"
            raw_expires = row.get("expires_at")
            assert isinstance(raw_expires, str) and raw_expires.strip()
            assert "T" in raw_expires  # ISO-8601 persisted instead of silent drop
            decoded = daemon._decode_turn_expires_at(raw_expires)
            assert isinstance(decoded, float)
            assert decoded > time.time()

            future = time.time() + 1000.0
            daemon._turn_watchdog_tick(now=future)
            rows_after = daemon.db.list_turn_queue(limit=100)
            failed_row = next(r for r in rows_after if r.get("request_id") == "req_ttl")
            assert failed_row["state"] == "FAILED"
            assert failed_row["error_code"] == "BRIDGE_UNAVAILABLE"
            assert failed_row["completed_at"]

            update = overlay_a.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == failed_row["turn_id"]
                and m.get("status") == "failed",
                timeout=4.0,
            )
            assert (
                update.get("error_code") == "BRIDGE_UNAVAILABLE"
                or update.get("code") == "BRIDGE_UNAVAILABLE"
            )
            wait_until(
                lambda: any(
                    "BRIDGE_UNAVAILABLE" in str(m.get("text") or "")
                    for m in daemon.overlay_hub.store.get_messages(sid_a, limit=100)
                ),
                timeout=3.0,
            )
            assert daemon._waiting_bridge_entries() == []
            assert daemon._turn_queue == []
        finally:
            close_quiet(overlay_a)


# ---------------------------------------------------------------------------
# 4. Daemon restart recovery: queue states + persisted history
# ---------------------------------------------------------------------------


def test_r16_restart_recovery_queue_and_history(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    h1 = OverlayHarness(
        d1, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    )
    h1.start()
    conns: list[Any] = []
    try:
        daemon1 = h1.daemon
        S = make_sessions(h1, daemon1, names=("A", "B", "C"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]
        sid_c, ag_c = S["C"]["sid"], S["C"]["ag"]
        bridge = connect_bridge(h1)
        conns.append(bridge)
        overlay_a, _ = connect_overlay(h1, sid=sid_a, ag=ag_a)
        overlay_b, _ = connect_overlay(h1, sid=sid_b, ag=ag_b)
        overlay_c, _ = connect_overlay(h1, sid=sid_c, ag=ag_c)
        conns.extend([overlay_a, overlay_b, overlay_c])

        # Completed turn with model/thinking_level/thinking persisted.
        ack_hist = send_prompt_with(
            overlay_a, sid_a, ag_a, "history Q", request_id="req_hist"
        )
        assert ack_hist["ok"] is True and ack_hist["status"] == "dispatched"
        turn_hist = ack_hist["turn_id"]
        bridge.wait_for(
            lambda m: m.get("type") == "dispatch_prompt"
            and m.get("turn_id") == turn_hist
        )
        bridge_delta(
            bridge,
            sid_a,
            ag_a,
            turn_hist,
            phase="thinking",
            delta="step by step ",
            is_final=False,
            model="gemini-2.5-pro",
            thinking_level="high",
        )
        bridge_delta(
            bridge,
            sid_a,
            ag_a,
            turn_hist,
            phase="answer",
            delta="final answer",
            is_final=True,
            final_thinking="step by step reasoning",
            final_answer="final answer",
            model="gemini-2.5-pro",
            thinking_level="high",
        )
        overlay_a.wait_for(
            lambda m: m.get("type") == "gemini_turn_complete"
            and m.get("turn_id") == turn_hist,
            timeout=6.0,
        )
        store_bubbles = daemon1.overlay_hub.store.get_messages(sid_a, limit=400)
        ans_bubble = next(
            b for b in store_bubbles if b.get("id") == f"{turn_hist}:answer"
        )
        assert ans_bubble.get("model") == "gemini-2.5-pro"
        assert ans_bubble.get("thinking_level") == "high"
        assert ans_bubble.get("thinking") == "step by step reasoning"
        db_hist_rows = daemon1.db.list_session_messages(sid_a, limit=100)
        assert any(
            r.get("turn_id") == turn_hist
            and r.get("thinking") == "step by step reasoning"
            for r in db_hist_rows
        )

        # Disconnect bridge while idle, then queue A2 and C offline. Reconnecting
        # promotes A2 (FIFO head) while C remains WAITING_BRIDGE.
        close_quiet(bridge)
        conns.remove(bridge)
        wait_until(lambda: not daemon1.ws_hub.has_role("pwa_bridge"), timeout=3.0)
        ack_active = send_prompt_with(
            overlay_a, sid_a, ag_a, "active A2", request_id="req_active2"
        )
        assert ack_active["ok"] is True
        assert ack_active["status"] == "waiting_bridge"
        turn_active = ack_active["turn_id"]
        ack_c = send_prompt_with(
            overlay_c, sid_c, ag_c, "offline C", request_id="req_wait_c"
        )
        assert ack_c["ok"] is True
        assert ack_c["status"] == "waiting_bridge"
        bridge = connect_bridge(h1)
        conns.append(bridge)
        bridge.wait_for(
            lambda m: m.get("type") == "dispatch_prompt"
            and m.get("turn_id") == turn_active,
            timeout=6.0,
        )

        # B queued behind active A2 while bridge is still connected.
        ack_b = send_prompt_with(
            overlay_b, sid_b, ag_b, "queued B", request_id="req_queued_b"
        )
        assert ack_b["ok"] is True
        assert ack_b["status"] == "queued"

        # Simulate daemon restart while A2 is in flight and bridge is connected:
        # in-memory state vanishes, DB row stays DISPATCHING/ACTIVE.
        daemon1.shutdown()
    finally:
        for conn in conns:
            close_quiet(conn)
        h1.close()

    h2 = OverlayHarness(
        d2,
        config_overrides={
            "db_path": str((h1.home / "advisor.sqlite3").resolve()),
            "allowed_workspaces": [str(h1.repo)],
            "dialog_shell_mode": "embedded_legacy",
        },
    )
    h2.start()
    conns2: list[Any] = []
    try:
        daemon2 = h2.daemon
        overlay_a2, init_a2 = connect_overlay(h2, sid=sid_a, ag=ag_a)
        conns2.append(overlay_a2)
        assert init_a2["bound_session_id"] == sid_a
        assert init_a2["history_loaded"] is True
        history = init_a2["history"]
        assert any(
            m.get("role") == "user" and "history Q" in str(m.get("text") or "")
            for m in history
        )
        restored_gemini = [
            m
            for m in history
            if m.get("turn_id") == turn_hist and m.get("role") == "gemini"
        ]
        assert restored_gemini
        assert any(
            m.get("model") == "gemini-2.5-pro"
            and m.get("thinking_level") == "high"
            and m.get("thinking") == "step by step reasoning"
            for m in restored_gemini
        )
        # Bound init scoping: only this session and its own queue entries.
        assert len(init_a2["sessions"]) == 1
        assert init_a2["sessions"][0]["advisor_session_id"] == sid_a
        assert init_a2["queue_state"]["queued"] == []
        assert init_a2["queue_state"]["active_turn"] is None
        assert init_a2["active_turn"] is None

        rows = daemon2.db.list_turn_queue(limit=200)
        by_req = {r.get("request_id"): r for r in rows}
        assert by_req["req_hist"]["state"] == "COMPLETE"
        assert by_req["req_active2"]["state"] == "INTERRUPTED"
        assert by_req["req_active2"]["error_code"] == "DAEMON_RESTART"
        assert by_req["req_active2"]["completed_at"]
        assert by_req["req_queued_b"]["state"] == "QUEUED"
        assert by_req["req_wait_c"]["state"] == "WAITING_BRIDGE"

        restored_queue = list(daemon2._turn_queue)
        assert [e.get("prompt") for e in restored_queue] == [
            "offline C",
            "queued B",
        ]
        entry_c = restored_queue[0]
        entry_b = restored_queue[1]
        assert entry_b.get("waiting_bridge") is False
        assert entry_c.get("waiting_bridge") is True
        assert isinstance(entry_c.get("expires_at"), float)
        assert entry_c["expires_at"] > time.time()

        # Unbound overlay init remains fail-closed after restart.
        unbound, init_u = connect_overlay(h2, session_binding=False)
        conns2.append(unbound)
        assert init_u["advisor_session_id"] is None
        assert init_u["bound_session_id"] is None
        assert init_u["ag_session_id"] is None
        assert init_u["session_nonce"] is None
        assert init_u["history_loaded"] is False
        assert init_u["history"] == []
        assert init_u["messages"] == []
        assert init_u["sessions"] == []
        assert init_u["sessions_summary"] == []
        assert init_u["queue_state"] == {
            "active_turn": None,
            "queued": [],
            "queue_length": 0,
        }
        assert init_u["queue_length"] == 0
        assert init_u["active_turn"] is None
        assert init_u["blocking_session_id"] is None

        # Reconnecting the bridge promotes restored QUEUED/WAITING_BRIDGE entries
        # in original FIFO order.
        bridge2 = connect_bridge(h2)
        conns2.append(bridge2)
        # h2 restores entries from the same DB; original FIFO order is C then B.
        disp_c = bridge2.wait_for(
            lambda m: m.get("type") == "dispatch_prompt"
            and m.get("request_id") == "req_wait_c",
            timeout=6.0,
        )
        assert disp_c["prompt"] == "offline C"
        overlay_complete(bridge2, sid_c, ag_c, disp_c["turn_id"], "C restored done")
        disp_b = bridge2.wait_for(
            lambda m: m.get("type") == "dispatch_prompt"
            and m.get("request_id") == "req_queued_b",
            timeout=6.0,
        )
        assert disp_b["prompt"] == "queued B"
        overlay_complete(bridge2, sid_b, ag_b, disp_b["turn_id"], "B restored done")
    finally:
        for conn in conns2:
            close_quiet(conn)
        h2.close()


# ---------------------------------------------------------------------------
# 5. request_id idempotency + overlay_message_action flows
# ---------------------------------------------------------------------------


def test_r16_request_id_dedup_and_message_actions(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A",))
        sid, ag = S["A"]["sid"], S["A"]["ag"]
        bridge = connect_bridge(h)
        overlay, _ = connect_overlay(h, sid=sid, ag=ag)
        try:
            payload1 = {
                "type": "user_send_to_gemini",
                "advisor_session_id": sid,
                "ag_session_id": ag,
                "text": "original prompt",
                "request_id": "req_dedup_1",
            }
            ack1 = overlay_ack(overlay, payload1, command="user_send_to_gemini")
            assert ack1["ok"] is True and ack1["status"] == "dispatched"
            assert ack1["request_id"] == "req_dedup_1"
            assert not ack1.get("deduplicated")
            turn1 = ack1["turn_id"]
            disp1 = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn1,
                timeout=6.0,
            )
            assert disp1["prompt"] == "original prompt"

            ack1b = overlay_ack(overlay, dict(payload1), command="user_send_to_gemini")
            assert ack1b["ok"] is True
            assert ack1b["turn_id"] == turn1
            assert ack1b["deduplicated"] is True
            bridge.assert_no_match(
                lambda m: m.get("type") == "dispatch_prompt"
                and (m.get("turn_id") == turn1 or m.get("prompt") == "original prompt"),
                timeout=0.25,
                label="duplicate dispatch",
            )
            dedup_rows = [
                r
                for r in daemon.db.list_turn_queue(limit=200)
                if r.get("request_id") == "req_dedup_1"
            ]
            assert len(dedup_rows) == 1

            bridge_delta(
                bridge,
                sid,
                ag,
                turn1,
                phase="thinking",
                delta="thinking chunk",
                is_final=False,
                model="gemini-2.5-pro",
                thinking_level="high",
            )
            bridge_delta(
                bridge,
                sid,
                ag,
                turn1,
                phase="answer",
                delta="answer text",
                is_final=True,
                final_thinking="detailed hidden reasoning",
                final_answer="answer text",
                model="gemini-2.5-pro",
                thinking_level="high",
            )
            done1 = overlay.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn1,
                timeout=6.0,
            )
            assert done1["model"] == "gemini-2.5-pro"
            assert done1["thinking_level"] == "high"
            bubbles_after = daemon.overlay_hub.store.get_messages(sid, limit=400)
            ans_bubble = next(
                b for b in bubbles_after if b.get("id") == f"{turn1}:answer"
            )
            assert ans_bubble.get("thinking") == "detailed hidden reasoning"

            # view_thinking
            vt = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "advisor_session_id": sid,
                    "ag_session_id": ag,
                    "action": "view_thinking",
                    "message_id": f"{turn1}:answer",
                },
                command="overlay_message_action",
            )
            assert vt["ok"] is True
            assert vt["action"] == "view_thinking"
            assert vt["has_thinking"] is True
            assert vt["thinking"] == "detailed hidden reasoning"
            assert vt["model"] == "gemini-2.5-pro"
            assert vt["thinking_level"] == "high"
            assert vt["session_nonce"] == daemon._session_nonce_for(
                daemon.db.get_session(sid)
            )

            # retry on a user message is invalid.
            bad_retry = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "retry",
                    "message_id": "user:req_dedup_1",
                },
                command="overlay_message_action",
            )
            assert bad_retry["ok"] is False
            assert bad_retry["error"] == "INVALID_TARGET"

            # retry on gemini answer creates a new turn tied to retry_of_turn_id.
            ack_retry = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "retry",
                    "message_id": f"{turn1}:answer",
                },
                command="overlay_message_action",
            )
            assert ack_retry["ok"] is True
            assert ack_retry["action"] == "retry"
            assert ack_retry["retry_of_turn_id"] == turn1
            assert ack_retry["source_message_id"] == f"{turn1}:answer"
            turn2 = ack_retry["turn_id"]
            req2 = ack_retry["request_id"]
            assert turn2 and turn2 != turn1
            disp_retry = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn2,
                timeout=6.0,
            )
            assert disp_retry["prompt"] == "original prompt"
            assert disp_retry["retry_of_turn_id"] == turn1
            overlay_complete(bridge, sid, ag, turn2, "retried answer")
            overlay.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn2,
                timeout=6.0,
            )

            # edit without new text -> prefill_only (non-destructive).
            ack_edit = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "edit",
                    "message_id": f"{turn2}:answer",
                },
                command="overlay_message_action",
            )
            assert ack_edit["ok"] is True
            assert ack_edit["action"] == "edit"
            assert ack_edit["prefill_only"] is True
            assert ack_edit["text"] == "original prompt"
            assert any(
                b.get("turn_id") == turn2
                for b in daemon.overlay_hub.store.get_messages(sid, limit=400)
            )

            # withdraw_and_edit with empty text rejected.
            empty_edit = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "withdraw_and_edit",
                    "message_id": f"{turn2}:answer",
                    "text": "   ",
                },
                command="overlay_message_action",
            )
            assert empty_edit["ok"] is False
            assert empty_edit["error"] == "EMPTY_EDIT_TEXT"

            # withdraw_and_edit with text atomically deletes old turn and resends.
            ack_we = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "withdraw_and_edit",
                    "message_id": f"{turn2}:answer",
                    "text": "edited prompt",
                },
                command="overlay_message_action",
            )
            assert ack_we["ok"] is True
            assert ack_we["action"] == "withdraw_and_edit"
            assert ack_we["edited"] is True
            assert ack_we["retry_of_turn_id"] == turn2
            assert ack_we["status"] == "dispatched"
            turn3 = ack_we["turn_id"]
            req3 = ack_we["request_id"]
            assert turn3 and turn3 != turn2 and req3 != req2
            disp3 = bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn3,
                timeout=6.0,
            )
            assert disp3["prompt"] == "edited prompt"
            assert disp3["retry_of_turn_id"] == turn2

            deleted_evt = overlay.wait_for(
                lambda m: m.get("type") == "overlay_message_deleted"
                and m.get("turn_id") == turn2,
                timeout=4.0,
            )
            assert deleted_evt["action"] == "withdraw_and_edit"
            assert len(deleted_evt["message_ids"]) >= 1
            assert daemon.overlay_hub.store.get_message(sid, f"user:{req2}") is None
            remaining_store = daemon.overlay_hub.store.get_messages(sid, limit=400)
            assert not any(
                b.get("turn_id") == turn2 and b.get("role") == "gemini"
                for b in remaining_store
            )
            assert not any(
                r.get("turn_id") == turn2
                for r in daemon.db.list_session_messages(sid, limit=200)
            )

            overlay_complete(bridge, sid, ag, turn3, "edited answer")
            overlay.wait_for(
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn3,
                timeout=6.0,
            )

            # withdraw removes the whole turn's bubbles + DB messages.
            ack_w = overlay_ack(
                overlay,
                {
                    "type": "overlay_message_action",
                    "action": "withdraw",
                    "message_id": f"user:{req3}",
                },
                command="overlay_message_action",
            )
            assert ack_w["ok"] is True
            assert ack_w["action"] == "withdraw"
            assert f"user:{req3}" in ack_w["deleted_message_ids"]
            deleted_evt3 = overlay.wait_for(
                lambda m: m.get("type") == "overlay_message_deleted"
                and m.get("turn_id") == turn3,
                timeout=4.0,
            )
            assert f"user:{req3}" in deleted_evt3["message_ids"]
            assert all(
                b.get("turn_id") != turn3
                for b in daemon.overlay_hub.store.get_messages(sid, limit=400)
            )
        finally:
            close_quiet(overlay)
            close_quiet(bridge)


# ---------------------------------------------------------------------------
# 6. Bridge epoch / stop barrier / terminal turn guards
# ---------------------------------------------------------------------------


def test_r16_bridge_epoch_stop_barrier_and_terminal_turn(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A",))
        sid, ag = S["A"]["sid"], S["A"]["ag"]
        bridge = connect_bridge(h)
        overlay, _ = connect_overlay(h, sid=sid, ag=ag)
        try:
            ack = send_prompt_with(overlay, sid, ag, "stop me", request_id="req_stop")
            assert ack["ok"] is True and ack["status"] == "dispatched"
            turn_id = ack["turn_id"]
            bridge.wait_for(
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("turn_id") == turn_id,
                timeout=6.0,
            )

            # Stale bridge_epoch is silently dropped by the gate and WS path.
            stale = daemon._gate_bridge_turn(
                kind="gemini_stream_delta",
                sid=sid,
                ag=ag,
                turn_id=turn_id,
                payload={"bridge_epoch": int(daemon._bridge_epoch) - 1},
            )
            assert stale["ok"] is False
            assert stale["silent"] is True
            assert stale["code"] == "STALE_BRIDGE_EPOCH"
            bridge_delta(
                bridge,
                sid,
                ag,
                turn_id,
                phase="answer",
                delta="stale chunk",
                is_final=False,
                bridge_epoch=int(daemon._bridge_epoch) - 1,
            )
            time.sleep(0.15)
            overlay.assert_no_match(
                lambda m: m.get("type") == "gemini_stream_delta"
                and "stale chunk" in str(m.get("delta") or ""),
                label="stale bridge_epoch delta",
            )
            assert not any(
                "stale chunk" in str(b.get("text") or "")
                for b in daemon.overlay_hub.store.get_messages(sid, limit=200)
            )

            # Current bridge_epoch delta is accepted.
            bridge_delta(
                bridge,
                sid,
                ag,
                turn_id,
                phase="answer",
                delta="live chunk",
                is_final=False,
                bridge_epoch=int(daemon._bridge_epoch),
            )
            overlay.wait_for(
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_id
                and m.get("delta") == "live chunk",
                timeout=4.0,
            )

            # Stop request puts turn in stopping barrier state.
            stop_ack = overlay_ack(
                overlay,
                {
                    "type": "proxy_stop_generation",
                    "advisor_session_id": sid,
                    "ag_session_id": ag,
                    "request_id": "stop_req_1",
                },
                command="proxy_stop_generation",
            )
            assert stop_ack["ok"] is True
            assert stop_ack["turn_id"] == turn_id
            stop_cmd = bridge.wait_for(
                lambda m: m.get("type") == "proxy_stop_generation"
                and m.get("turn_id") == turn_id,
                timeout=4.0,
            )
            assert stop_cmd["explicit_user_action"] is True

            stopping_gate = daemon._gate_bridge_turn(
                kind="gemini_stream_delta",
                sid=sid,
                ag=ag,
                turn_id=turn_id,
                payload={},
            )
            assert stopping_gate["ok"] is False
            assert stopping_gate["silent"] is True
            assert stopping_gate["code"] == "STOPPING_SUPPRESSED"
            bridge_delta(
                bridge,
                sid,
                ag,
                turn_id,
                phase="answer",
                delta="late stopping chunk",
                is_final=False,
            )
            time.sleep(0.15)
            overlay.assert_no_match(
                lambda m: m.get("type") == "gemini_stream_delta"
                and "late stopping chunk" in str(m.get("delta") or ""),
                label="stopping delta",
            )

            # proxy_stop_ack finalizes the turn as CANCELLED and notifies overlay.
            bridge.send(
                {
                    "type": "proxy_stop_ack",
                    "advisor_session_id": sid,
                    "ag_session_id": ag,
                    "turn_id": turn_id,
                    "request_id": "stop_req_1",
                    "ok": True,
                    "stopped": True,
                }
            )
            stop_event = overlay.wait_for(
                lambda m: m.get("type") == "proxy_stop_ack"
                and m.get("turn_id") == turn_id,
                timeout=4.0,
            )
            assert stop_event["ok"] is True
            overlay.wait_for(
                lambda m: m.get("type") == "turn_queue_update"
                and m.get("turn_id") == turn_id
                and m.get("status") == "stopped",
                timeout=4.0,
            )
            rows = daemon.db.list_turn_queue(limit=100)
            row = next(r for r in rows if r.get("turn_id") == turn_id)
            assert row["state"] == "CANCELLED"
            assert row["error_code"] == "STOPPED"
            assert row["completed_at"]

            # Late events after terminal state are silently ignored.
            terminal_gate = daemon._gate_bridge_turn(
                kind="gemini_stream_delta",
                sid=sid,
                ag=ag,
                turn_id=turn_id,
                payload={},
            )
            assert terminal_gate["ok"] is False
            assert terminal_gate["silent"] is True
            assert terminal_gate["code"] == "TERMINAL_TURN"
            bridge_delta(
                bridge,
                sid,
                ag,
                turn_id,
                phase="answer",
                delta="after terminal",
                is_final=False,
            )
            time.sleep(0.15)
            overlay.assert_no_match(
                lambda m: m.get("type") == "gemini_stream_delta"
                and "after terminal" in str(m.get("delta") or ""),
                label="terminal delta",
            )
        finally:
            close_quiet(overlay)
            close_quiet(bridge)


# ---------------------------------------------------------------------------
# 7. Strict chat binding + explicit proxy_switch_session rebind
# ---------------------------------------------------------------------------


def test_r16_gemini_binding_strict_and_explicit_rebind(tmp_path: Path) -> None:
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        S = make_sessions(h, daemon, names=("A", "B"))
        sid_a, ag_a = S["A"]["sid"], S["A"]["ag"]
        sid_b, ag_b = S["B"]["sid"], S["B"]["ag"]

        with pytest.raises(ApiError) as exc_rebind:
            daemon.bind_gemini_url(
                sid_a, "https://gemini.google.com/app/otherchat999"
            )
        assert exc_rebind.value.code == "CHAT_REBIND_FORBIDDEN"

        with pytest.raises(ApiError) as exc_bound:
            daemon.bind_gemini_url(sid_b, S["A"]["url"])
        assert exc_bound.value.code == "CHAT_REBIND_FORBIDDEN"

        fresh = daemon.fork_engine.ensure_session(str(h.repo), "ag-unbound-auto")
        sid_u = fresh["advisor_session_id"]
        with pytest.raises(ApiError) as exc_taken:
            daemon.bind_gemini_url(sid_u, S["A"]["url"])
        assert exc_taken.value.code == "CHAT_ALREADY_BOUND"
        row_session = daemon.db.get_session(sid_u)
        assert row_session is not None
        assert not row_session.get("gemini_chat_id")
        assert not row_session.get("gemini_chat_url")
        res = daemon._submit_dispatch(
            sync=True,
            session=dict(row_session),
            prompt="auto review",
            mode="review",
        )
        assert res.get("ok") is False
        assert res.get("error") == "CHAT_BINDING_REQUIRED"
        assert res.get("code") == "CHAT_BINDING_REQUIRED"
        assert res.get("status") == "rejected"
        assert [
            r
            for r in daemon.db.list_turn_queue(limit=200)
            if r.get("advisor_session_id") == sid_u
        ] == []

        bridge = connect_bridge(h)
        overlay, _ = connect_overlay(h, sid=sid_a, ag=ag_a)
        try:
            before = daemon.db.get_session(sid_a)
            epoch_before = int(before.get("history_epoch") or 1)
            new_url = "https://gemini.google.com/app/explicitswitch777"
            ack = overlay_ack(
                overlay,
                {
                    "type": "proxy_switch_session",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "url": new_url,
                    "request_id": "switch_explicit_1",
                },
                command="proxy_switch_session",
            )
            assert ack["ok"] is True
            assert ack["advisor_session_id"] == sid_a
            nav = bridge.wait_for(
                lambda m: m.get("type") == "proxy_switch_session"
                and m.get("url") == new_url,
                timeout=4.0,
            )
            assert nav["explicit_user_action"] is True
            after = daemon.db.get_session(sid_a)
            assert after.get("gemini_chat_url") == new_url
            assert int(after.get("history_epoch") or 0) == epoch_before + 1

            conflict = overlay_ack(
                overlay,
                {
                    "type": "proxy_switch_session",
                    "advisor_session_id": sid_a,
                    "ag_session_id": ag_a,
                    "url": S["B"]["url"],
                    "request_id": "switch_explicit_2",
                },
                command="proxy_switch_session",
            )
            assert conflict["ok"] is False
            assert conflict["error"] == "CHAT_ALREADY_BOUND"
        finally:
            close_quiet(overlay)
            close_quiet(bridge)
