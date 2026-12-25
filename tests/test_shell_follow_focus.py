"""Pure-logic tests for the shell follow-focus fix (contract v1).

Covers:
  * ``WindowShellManager._position_hwnd`` anchor-caching semantics.
  * ``AdvisorDaemon._update_shell_anchor`` decisions on a lightweight fake self.
  * ``overlay_action`` shell_update_anchor routing (valid + INVALID_ANCHOR).
"""

from __future__ import annotations

import threading
import types

import pytest

from daemon import window_shell
from daemon.main import AdvisorDaemon
from daemon.window_shell import WindowShellManager

ANCHOR_A = {"x": 10, "y": 20, "w": 30, "h": 40}
ANCHOR_B = {"x": 50, "y": 60, "w": 70, "h": 80}


class _FakeHub:
    """Minimal ws_hub stand-in that records published payloads."""

    def __init__(self, roles=()):
        self._roles = set(roles)
        self.published = []

    def publish(self, payload, roles=None):
        self.published.append((payload, roles))

    def has_role(self, role):
        return role in self._roles


class _FakeShell:
    """Minimal window_shell stand-in for AdvisorDaemon._update_shell_anchor."""

    def __init__(
        self,
        *,
        visible=True,
        status_exc=None,
        position_exc=None,
        set_anchor_exc=None,
        position_result=None,
    ):
        self.visible = visible
        self.status_exc = status_exc
        self.position_exc = position_exc
        self.set_anchor_exc = set_anchor_exc
        self._position_result = (
            position_result if position_result is not None
            else {"ok": True, "rect": [1, 2, 3, 4]}
        )
        self.anchor = None
        self.set_anchor_calls = []
        self.position_calls = []
        self.topmost_calls = []
        self.full_escape_calls = []

    def set_topmost(self, topmost, **kwargs):
        self.topmost_calls.append(topmost)
        return {"ok": True, "topmost": bool(topmost)}

    def enter_full_escape(self):
        self.full_escape_calls.append(True)
        return {"ok": True}

    def set_anchor(self, anchor):
        if self.set_anchor_exc is not None:
            raise self.set_anchor_exc
        self.set_anchor_calls.append(anchor)
        self.anchor = dict(anchor) if isinstance(anchor, dict) else None

    def get_anchor(self):
        return dict(self.anchor) if isinstance(self.anchor, dict) else None

    def status(self):
        if self.status_exc is not None:
            raise self.status_exc
        return {"visible": self.visible, "hwnd": 4242 if self.visible else 0}

    def position_shell(self, **kwargs):
        self.position_calls.append(kwargs)
        if self.position_exc is not None:
            raise self.position_exc
        return self._position_result


class _FakeDaemon:
    """Lightweight ``self`` for calling AdvisorDaemon methods unbound."""

    def __init__(self, shell, *, mode="pwa_shell", dock_mode="popover", topmost=True):
        self._shell_lock = threading.Lock()
        self._shell_state = {
            "mode": mode,
            "dock_mode": dock_mode,
            "topmost": topmost,
        }
        self.window_shell = shell
        self.ws_hub = _FakeHub(("pwa_bridge",))
        self._active_session_id = None
        self._overlay_pending_ag_session_id = None
        self.broadcast_calls = 0
        self._update_calls = []
        self._update_result = {
            "ok": True,
            "applied": True,
            "skipped": False,
            "rect": [1, 2, 3, 4],
        }

    def get_active_session_id(self):
        return self._active_session_id

    def _broadcast_shell_state(self):
        self.broadcast_calls += 1
        return dict(self._shell_state)

    # Methods used by AdvisorDaemon._handle_overlay_command ------------------
    _overlay_binding_meta = staticmethod(AdvisorDaemon._overlay_binding_meta)
    _overlay_binding_nonce = staticmethod(AdvisorDaemon._overlay_binding_nonce)
    _resolve_overlay_command_session = AdvisorDaemon._resolve_overlay_command_session

    def _overlay_ack(self, command, *, ok=True, **fields):
        return {
            "type": "overlay_command_ack",
            "ok": bool(ok),
            "command": command,
            **fields,
        }

    def _resolve_overlay_session(self, payload, *, create_if_missing=False):
        return {}

    def _update_shell_anchor(self, anchor):
        self._update_calls.append(anchor)
        return self._update_result


def _prepared_manager(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell,
        "_user32",
        types.SimpleNamespace(
            SetWindowPos=lambda *args: 1,
            SetForegroundWindow=lambda *args: 1,
        ),
        raising=False,
    )
    monkeypatch.setattr(window_shell, "_window_rect", lambda hwnd: None, raising=False)
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "_compute_shell_rect",
        lambda hwnd, anchor, dock_mode: ([0, 0, 100, 100], 96),
        raising=False,
    )
    return mgr


# ----------------------------------------------------------------------
# 1. WindowShellManager._position_hwnd anchor caching
# ----------------------------------------------------------------------


def test_position_hwnd_caches_popover_anchor(monkeypatch):
    mgr = _prepared_manager(monkeypatch)
    assert mgr.get_anchor() is None

    result = mgr._position_hwnd(
        1234,
        anchor=ANCHOR_A,
        dock_mode="popover",
        topmost=True,
        activate=False,
    )

    assert result["ok"] is True
    assert mgr.get_anchor() == ANCHOR_A


def test_position_hwnd_dock_right_leaves_cache_unchanged(monkeypatch):
    mgr = _prepared_manager(monkeypatch)
    mgr.set_anchor(ANCHOR_A)

    result = mgr._position_hwnd(
        1234,
        anchor=ANCHOR_B,
        dock_mode="dock_right",
        topmost=True,
        activate=False,
    )

    assert result["ok"] is True
    assert mgr.get_anchor() == ANCHOR_A


# ----------------------------------------------------------------------
# 2. AdvisorDaemon._update_shell_anchor decisions
# ----------------------------------------------------------------------


@pytest.mark.parametrize("topmost", [True, False])
def test_update_shell_anchor_applies_when_visible_pwa_popover(topmost):
    shell = _FakeShell(visible=True)
    fake = _FakeDaemon(shell, topmost=topmost)

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {
        "ok": True,
        "applied": True,
        "skipped": False,
        "rect": [1, 2, 3, 4],
    }
    assert shell.set_anchor_calls == [ANCHOR_A]
    assert len(shell.position_calls) == 1
    assert shell.position_calls[0] == {
        "anchor": ANCHOR_A,
        "dock_mode": "popover",
        "topmost": topmost,
        "activate": False,
        "trigger_source": "update_shell_anchor",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"visible": False},
        {"dock_mode": "dock_right"},
        {"mode": "embedded_legacy"},
    ],
    ids=["hidden", "dock_right", "embedded_legacy"],
)
def test_update_shell_anchor_skips_but_caches_when_not_applicable(kwargs):
    shell = _FakeShell(visible=kwargs.get("visible", True))
    fake = _FakeDaemon(
        shell,
        mode=kwargs.get("mode", "pwa_shell"),
        dock_mode=kwargs.get("dock_mode", "popover"),
    )

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {"ok": True, "applied": False, "skipped": True, "rect": []}
    assert shell.set_anchor_calls == [ANCHOR_A]
    assert shell.position_calls == []


def test_update_shell_anchor_status_exception_is_safe():
    shell = _FakeShell(status_exc=RuntimeError("status down"))
    fake = _FakeDaemon(shell)

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {"ok": True, "applied": False, "skipped": True, "rect": []}
    assert shell.position_calls == []


def test_update_shell_anchor_set_anchor_exception_is_safe():
    shell = _FakeShell(set_anchor_exc=RuntimeError("set down"))
    fake = _FakeDaemon(shell)

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {"ok": False, "applied": False, "skipped": False, "rect": []}
    assert shell.position_calls == []


def test_update_shell_anchor_position_exception_is_safe():
    shell = _FakeShell(visible=True, position_exc=RuntimeError("position down"))
    fake = _FakeDaemon(shell)

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {"ok": False, "applied": False, "skipped": False, "rect": []}


def test_update_shell_anchor_non_dict_position_result_is_failure():
    shell = _FakeShell(visible=True, position_result="bad")
    fake = _FakeDaemon(shell)

    result = AdvisorDaemon._update_shell_anchor(fake, ANCHOR_A)

    assert result == {"ok": False, "applied": False, "skipped": False, "rect": []}


# ----------------------------------------------------------------------
# 3. overlay_action shell_update_anchor routing
# ----------------------------------------------------------------------


def test_overlay_shell_update_anchor_valid_and_invalid():
    fake = _FakeDaemon(_FakeShell())

    ok = AdvisorDaemon._handle_overlay_command(
        fake,
        {"action": "shell_update_anchor", "anchor": ANCHOR_A},
        "overlay_action",
    )
    assert ok["ok"] is True
    assert ok["action"] == "shell_update_anchor"
    assert ok["command"] == "overlay_action"
    assert fake._update_calls == [ANCHOR_A]

    bad = AdvisorDaemon._handle_overlay_command(
        fake,
        {"action": "shell_update_anchor", "anchor": "not-a-dict"},
        "overlay_action",
    )
    assert bad["ok"] is False
    assert bad["error"] == "INVALID_ANCHOR"
    assert bad["action"] == "shell_update_anchor"
    assert fake._update_calls == [ANCHOR_A]


# ----------------------------------------------------------------------
# 4. Deferred chat-sync (hidden shell) + flush on expand
# ----------------------------------------------------------------------


class _SyncFakeDaemon:
    """``self`` stand-in for the real (unbound) chat-sync helpers."""

    def __init__(
        self, *, visible=False, active_session_id="S1", sessions=None, mode="pwa_shell"
    ):
        self._shell_lock = threading.Lock()
        self._shell_state = {
            "mode": mode,
            "dock_mode": "popover",
            "topmost": True,
            "focus_css": True,
            "inactive_opacity": 192,
        }
        self.config = types.SimpleNamespace(
            dialog_shell_mode=mode,
            shell_dock_mode="popover",
            shell_topmost=True,
            shell_focus_css=True,
            shell_inactive_opacity=192,
        )
        self.window_shell = _FakeShell(visible=visible)
        self.ws_hub = _FakeHub(("pwa_bridge",))
        self._bridge_pwa_health = {}
        self._active_session_id = active_session_id
        self._overlay_pending_ag_session_id = f"AG-{active_session_id}"
        self._sessions = sessions or {}
        self.db = types.SimpleNamespace(get_session=lambda sid: self._sessions.get(sid))
        self._pending_chat_sync = None
        self.activate_calls = []

    def _shell_is_expanded_now(self):
        return AdvisorDaemon._shell_is_expanded_now(self)

    def _activate_gemini_tab_payload(self, session_id, chat_url, reason):
        return AdvisorDaemon._activate_gemini_tab_payload(
            self, session_id, chat_url, reason
        )

    def _broadcast_shell_state(self):
        return AdvisorDaemon._broadcast_shell_state(self)

    def _shell_state_snapshot(self):
        return AdvisorDaemon._shell_state_snapshot(self)

    def _coerce_shell_opacity(self, value):
        return 192

    def _shell_bound_chat_url(self, session, fallback_app_url=False):
        return None

    def get_active_session_id(self):
        return self._active_session_id

    def _activate_cloud_chat_for_session(self, session):
        self.activate_calls.append(session)


def _activate_ws(fake):
    return [
        payload
        for payload, _roles in fake.ws_hub.published
        if payload.get("type") == "activate_gemini_tab"
    ]


def test_hidden_session_switch_defers_without_activate_ws():
    fake = _SyncFakeDaemon(visible=False)

    dispatched = AdvisorDaemon._dispatch_or_defer_chat_sync(
        fake, "S1", "https://gemini.google.com/chat/aaa", "session_switch"
    )

    assert dispatched is False
    assert _activate_ws(fake) == []
    pending = fake._pending_chat_sync
    assert pending["session_id"] == "S1"
    assert pending["chat_url"] == "https://gemini.google.com/chat/aaa"
    assert pending["source"] == "session_switch"
    assert pending["generation"] == 0
    assert fake._shell_state_snapshot()["has_pending_sync"] is True


def test_hidden_switches_keep_only_latest_with_increasing_generation():
    fake = _SyncFakeDaemon(visible=False)

    for sid, url in (("A", "url-a"), ("B", "url-b"), ("C", "url-c")):
        assert (
            AdvisorDaemon._dispatch_or_defer_chat_sync(fake, sid, url, "session_switch")
            is False
        )

    pending = fake._pending_chat_sync
    assert pending["session_id"] == "C"
    assert pending["chat_url"] == "url-c"
    assert pending["generation"] == 2
    assert _activate_ws(fake) == []


def test_flush_when_expanded_publishes_and_clears_pending():
    fake = _SyncFakeDaemon(visible=False)
    AdvisorDaemon._dispatch_or_defer_chat_sync(
        fake, "S1", "https://gemini.google.com/chat/aaa", "session_switch"
    )
    assert fake._shell_state_snapshot()["has_pending_sync"] is True

    fake.window_shell.visible = True
    flushed = AdvisorDaemon._flush_pending_chat_sync(fake)

    assert flushed == "S1"
    assert fake._pending_chat_sync is None
    payloads = _activate_ws(fake)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["gemini_chat_url"] == "https://gemini.google.com/chat/aaa"
    assert payload["shell_visible"] is True
    assert payload["defer_if_draft"] is True
    assert payload["silent"] is True
    assert fake._shell_state_snapshot()["has_pending_sync"] is False


def test_flush_when_queued_session_not_active_keeps_pending():
    fake = _SyncFakeDaemon(visible=False, active_session_id="S1")
    AdvisorDaemon._dispatch_or_defer_chat_sync(fake, "S1", "url-a", "session_switch")
    fake._active_session_id = "OTHER"
    fake.window_shell.visible = True

    flushed = AdvisorDaemon._flush_pending_chat_sync(fake)

    assert flushed is None
    assert fake._pending_chat_sync["session_id"] == "S1"
    assert _activate_ws(fake) == []


def test_shell_focus_escape_forces_state_and_publishes_ws():
    shell = _FakeShell()
    fake = _FakeDaemon(shell)

    ack = AdvisorDaemon._handle_overlay_command(
        fake, {"action": "shell_focus_escape"}, "overlay_action"
    )

    assert ack["ok"] is True
    assert fake._shell_state["focus_css"] is False
    assert fake._shell_state["topmost"] is False
    assert shell.topmost_calls == [False]
    assert len(shell.full_escape_calls) == 1
    escapes = [
        payload
        for payload, _roles in fake.ws_hub.published
        if payload.get("type") == "shell_focus_escape"
    ]
    assert len(escapes) == 1
    assert "created_at" in escapes[0]
    assert fake.broadcast_calls >= 1
