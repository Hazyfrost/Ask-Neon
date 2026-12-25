from __future__ import annotations

import ast
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from daemon.git_context import GitContextBuilder, _FileRecord
from daemon.main import AdvisorDaemon
from daemon.proc_utils import git_hidden_env, hidden_subprocess_kwargs
from daemon.snapshot_manager import SnapshotEntry

ROOT = Path(__file__).resolve().parents[1]
SID = "adv_urgent_1"
AG = "ag-urgent-1"
CHAT = "https://gemini.google.com/app/abc123"


# ---------------------------------------------------------------------------
# P0-1: console window suppression for daemon subprocesses
# ---------------------------------------------------------------------------


def test_hidden_subprocess_kwargs_suppress_console_windows():
    kwargs = hidden_subprocess_kwargs()
    if os.name != "nt":
        assert kwargs == {}
        return
    flags = int(kwargs.get("creationflags") or 0)
    assert flags & subprocess.CREATE_NO_WINDOW
    assert not (flags & getattr(subprocess, "DETACHED_PROCESS", 0))
    assert not (flags & getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    startupinfo = kwargs.get("startupinfo")
    assert startupinfo is not None
    assert startupinfo.dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert startupinfo.wShowWindow == subprocess.SW_HIDE


def test_git_hidden_env_sets_non_interactive_locks_and_prompt_flags():
    base = {"PATH": "C:\\Windows\\System32"}
    env = git_hidden_env(base)
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["PATH"] == base["PATH"]
    assert base == {"PATH": "C:\\Windows\\System32"}


def test_daemon_subprocess_calls_use_hidden_creation_options():
    allowed_attrs = {"run", "Popen", "check_output", "call", "check_call"}
    violations: list[tuple[str, int, str]] = []
    for path in sorted((ROOT / "daemon").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
                and func.attr in allowed_attrs
            ):
                continue
            has_hidden_helper = any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and isinstance(kw.value.func, ast.Name)
                and kw.value.func.id == "hidden_subprocess_kwargs"
                for kw in node.keywords
            )
            has_explicit_flag = any(
                kw.arg in {"creationflags", "startupinfo"} for kw in node.keywords
            )
            if not (has_hidden_helper or has_explicit_flag):
                violations.append((path.name, node.lineno, func.attr))
    assert violations == []


# ---------------------------------------------------------------------------
# P0-2: inject-only acks release active turn immediately and safely
# ---------------------------------------------------------------------------


def _make_turn_daemon() -> AdvisorDaemon:
    d = object.__new__(AdvisorDaemon)
    d._sessions = {SID: {"advisor_session_id": SID, "ag_session_id": AG}}
    d._active_session_id = SID
    d.published_overlay: list[dict] = []
    d._overlay_publish = lambda msg: d.published_overlay.append(dict(msg))
    d._ws_error = lambda code, message, **kw: {
        "type": "ws_error",
        "error": code,
        "message": message,
        **kw,
    }
    d._ensure_turn_state()
    d.turn_dispatch_timeout_s = 15.0
    d.turn_stream_idle_timeout_s = 120.0
    d.turn_inject_only_timeout_s = 12.0
    d.turn_stop_timeout_s = 8.0
    d.timer_arms: list[tuple] = []
    d._arm_turn_timer_locked = lambda tid, timeout_s, reason: d.timer_arms.append(
        (tid, timeout_s, reason)
    )
    d.promoted: list[dict] = []
    d._promote_next_turn_if_idle = lambda **kw: d.promoted.append(dict(kw))
    d._publish_queue_notifications = lambda messages: d.published_overlay.extend(
        dict(m) for m in messages
    )
    return d


def _entry(turn_id: str, *, inject_only: bool = False, mode: str = "user") -> dict:
    return {
        "turn_id": turn_id,
        "advisor_session_id": SID,
        "ag_session_id": AG,
        "gemini_chat_url": CHAT,
        "mode": mode,
        "priority": 0,
        "task_id": None,
        "handoff_id": None,
        "inject_only": inject_only,
        "soft_tools_disabled": True,
        "payload_base": {"ok": True},
    }


def _activate(d: AdvisorDaemon, turn_id: str, *, inject_only: bool) -> dict:
    active = d._active_from_entry_locked(_entry(turn_id, inject_only=inject_only))
    active["has_bridge_activity"] = True
    active["started_at"] = time.time()
    active["last_event_at"] = active["started_at"]
    return active


def _ack(
    d: AdvisorDaemon,
    turn_id: str,
    *,
    inject_only: bool | None = True,
    ok: bool = True,
    stage: str = "INJECTED",
) -> dict | None:
    payload = {
        "type": "dispatch_ack",
        "advisor_session_id": SID,
        "ag_session_id": AG,
        "turn_id": turn_id,
        "stage": stage,
        "ok": ok,
        "mode": "user",
        "request_id": "req_urgent_1",
        "ts_ms": 1700000000000,
    }
    if inject_only is not None:
        payload["inject_only"] = bool(inject_only)
    return d._handle_bridge_command(payload, "dispatch_ack")


def test_inject_only_turn_uses_short_timer_and_releases_on_ack():
    d = _make_turn_daemon()
    _activate(d, "turn_t1", inject_only=True)
    assert d.timer_arms and d.timer_arms[0][0] == "turn_t1"
    assert d.timer_arms[0][1] == 12.0
    assert d._active_turn["inject_only"] is True

    res = _ack(d, "turn_t1", inject_only=True, stage="INJECTED")
    assert res and res["type"] == "bridge_ack" and res["ok"] is True
    assert d._active_turn is None
    assert "turn_t1" in d._turn_terminal_ids
    assert d.promoted and d.promoted[-1].get("promote") is True


def test_normal_injected_ack_does_not_release_active_turn():
    d = _make_turn_daemon()
    _activate(d, "turn_n1", inject_only=False)
    res = _ack(d, "turn_n1", inject_only=False, stage="INJECTED")
    assert res and res["ok"] is True
    assert d._active_turn is not None
    assert d._active_turn["turn_id"] == "turn_n1"
    assert "turn_n1" not in d._turn_terminal_ids


def test_legacy_injected_ack_without_flag_releases_inject_only_turn():
    d = _make_turn_daemon()
    _activate(d, "turn_legacy", inject_only=True)
    res = _ack(d, "turn_legacy", inject_only=None, stage="INJECTED")
    assert res and res["ok"] is True
    assert d._active_turn is None
    assert "turn_legacy" in d._turn_terminal_ids


def test_failed_ack_releases_inject_only_turn():
    d = _make_turn_daemon()
    _activate(d, "turn_fail", inject_only=True)
    res = _ack(d, "turn_fail", inject_only=True, ok=False, stage="FAILED")
    assert res and res["ok"] is True
    assert d._active_turn is None
    assert "turn_fail" in d._turn_terminal_ids


def test_stale_late_inject_only_ack_cannot_release_next_turn():
    d = _make_turn_daemon()
    _activate(d, "turn_a", inject_only=True)
    assert _ack(d, "turn_a", inject_only=True, stage="INJECTED") is not None
    assert d._active_turn is None

    _activate(d, "turn_b", inject_only=False)
    res = _ack(d, "turn_a", inject_only=True, stage="INJECTED")
    assert res is None
    assert d._active_turn is not None
    assert d._active_turn["turn_id"] == "turn_b"


def test_inject_only_watchdog_releases_within_12s_when_no_ack():
    d = _make_turn_daemon()
    active = _activate(d, "turn_w1", inject_only=True)
    base = active["started_at"]
    active["last_event_at"] = base
    assert d._turn_watchdog_tick(now=base + 11.0) is None
    assert d._active_turn is not None
    released = d._turn_watchdog_tick(now=base + 12.5)
    assert released == "turn_w1"
    assert d._active_turn is None
    assert "turn_w1" in d._turn_terminal_ids
    assert any(
        msg.get("status") == "timeout" and msg.get("turn_id") == "turn_w1"
        for msg in d.published_overlay
    )


def test_bridge_disconnect_releases_inject_only_turn():
    d = _make_turn_daemon()
    _activate(d, "turn_d1", inject_only=True)
    d._on_pwa_bridge_disconnected()
    assert d._active_turn is None
    assert "turn_d1" in d._turn_terminal_ids
    assert any(
        msg.get("status") == "failed" and msg.get("turn_id") == "turn_d1"
        for msg in d.published_overlay
    )


# ---------------------------------------------------------------------------
# P1: per-file git context cache
# ---------------------------------------------------------------------------


def test_git_context_per_file_cache_hits_and_clone_isolation():
    builder = object.__new__(GitContextBuilder)
    builder.config = SimpleNamespace(
        git_context=SimpleNamespace(max_single_file_tokens=50000, hunk_context_lines=3)
    )
    builder._record_cache = {}
    builder._record_cache_lock = threading.Lock()
    builder._record_cache_max = 8
    calls: list[tuple[str, str]] = []

    def fake_prepare(root: Path, workspace_id: str, entry: SnapshotEntry) -> _FileRecord:
        calls.append((workspace_id, entry.path))
        return _FileRecord(entry=entry, category="source", priority=0, diff_text="+x")

    builder._prepare_record_uncached = fake_prepare  # type: ignore[method-assign]
    root = Path("C:/tmp/workspace")
    entry = SnapshotEntry(
        path="a.py", status=" M", staged_sha="a" * 40, working_sha256="b" * 64
    )
    first = builder._prepare_record(root, "ws1", entry)
    second = builder._prepare_record(root, "ws1", entry)
    assert len(calls) == 1
    assert len(builder._record_cache) == 1

    first.truncation_reasons.append("mutated")
    first.omitted = True
    third = builder._prepare_record(root, "ws1", entry)
    assert len(calls) == 1
    assert third.omitted is False
    assert third.truncation_reasons == []

    changed = SnapshotEntry(
        path="a.py", status=" M", staged_sha="a" * 40, working_sha256="c" * 64
    )
    builder._prepare_record(root, "ws1", changed)
    assert len(calls) == 2
    assert second.entry.path == "a.py"


# ---------------------------------------------------------------------------
# R13/R7.1 follow-up: keep dispatched turn_id sticky across DOM re-keying and
# avoid treating the unchanged prior answer as a new pending-send response.
# ---------------------------------------------------------------------------


def test_content_js_preserves_locked_turn_id_and_ignores_stale_baseline():
    content = (ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    assert "lockedTurnId: Boolean(overrideTurnId)" in content
    assert "lockedTurnId: Boolean(current.lockedTurnId)" in content
    assert "lockedTurnId: Boolean(lastFinalized.lockedTurnId)" in content
    assert "const preserveTurnId = Boolean(generating || tracking.lockedTurnId);" in content
    assert "startTracking(info, generating, previousTurnId);" in content
    assert "const baselineSameText = Boolean(" in content
    assert "!baselineSameText &&" in content
    assert "lockedTurnId: Boolean(typeof turnId === \"string\" && turnId.trim())" in content
