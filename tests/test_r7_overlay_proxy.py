"""R7 overlay-proxy contract tests (pure/targeted; no live Win32 browser)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon import window_shell as ws
from daemon.config import AdvisorConfig
from daemon.main import AdvisorDaemon as Daemon
from daemon.window_shell import (
    WindowShellManager,
    cleanup_profile_cache,
    compute_offscreen_position,
    patch_profile_preferences,
)


def _cfg(**overrides):
    data = {"allowed_workspaces": ["C:/Users/Chirnelle/Projects/demo"]}
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def _silent_mgr(**overrides):
    return WindowShellManager(config=_cfg(**overrides))


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


def test_config_r7_defaults():
    cfg = _cfg()
    assert cfg.dialog_shell_mode == "overlay_proxy"
    assert cfg.shell_topmost is False
    assert cfg.shell_auto_show is False
    assert cfg.shell_dock_follow == "visible_only"
    assert cfg.shell_profile_mode == "isolated"
    assert cfg.shell_browser_channel == "auto"
    assert cfg.shell_hidden_mode == "offscreen_toolwindow"
    assert cfg.shell_block_notifications is True


def test_bare_constructor_keeps_legacy_behavior():
    mgr = WindowShellManager()
    assert mgr._r7_active is False
    assert mgr._silent_mode is False
    assert mgr._dialog_shell_mode == "pwa_shell"
    assert set(mgr.status()) == {"hwnd", "visible", "rect", "dpi", "dock_mode"}
    assert mgr.status()["dock_mode"] == "popover"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_compute_offscreen_position_avoids_monitors():
    monitors = [(-1920, 0, 0, 1080), (0, 0, 1920, 1080)]
    x, y = compute_offscreen_position(1280, 900, (0, 0, 1920, 1080), monitors)
    assert x != -32000 and y != -32000
    for left, top, right, bottom in monitors:
        overlap = not (x + 1280 <= left or x >= right or y + 900 <= top or y >= bottom)
        assert overlap is False


def test_patch_profile_preferences_preserves_keys_and_blocks_notifications(tmp_path):
    default = tmp_path / "Default"
    default.mkdir()
    (default / "Preferences").write_text(
        json.dumps({"profile": {"keep_me": 1}, "other_root": "ok"}), encoding="utf-8"
    )
    result = patch_profile_preferences(str(tmp_path))
    assert result["ok"] is True
    data = json.loads((default / "Preferences").read_text(encoding="utf-8"))
    assert data["other_root"] == "ok"
    assert data["profile"]["keep_me"] == 1
    dcv = data["profile"]["default_content_setting_values"]
    assert dcv["notifications"] == 2
    assert dcv["sound"] == 2
    exceptions = data["profile"]["content_settings"]["exceptions"]["notifications"]
    entry = exceptions["https://gemini.google.com:443,*"]
    assert entry["setting"] == 2
    assert "last_modified" in entry


def test_cleanup_profile_cache_only_removes_cache_dirs(tmp_path):
    cache_dirs = ("Default/Cache", "Default/Code Cache", "Default/GPUCache", "GrShaderCache")
    keep_dirs = (
        "Default/Cookies",
        "Default/Login Data",
        "Default/Local Storage",
        "Default/IndexedDB",
        "Default/Preferences",
        "Default/Extensions",
    )
    for rel in cache_dirs + keep_dirs:
        d = tmp_path / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "blob").write_text("x", encoding="utf-8")

    result = cleanup_profile_cache(str(tmp_path), max_bytes=0)
    assert result["ok"] is True
    assert result["cleaned"] is True
    for rel in cache_dirs:
        assert not (tmp_path / rel).exists()
    for rel in keep_dirs:
        assert (tmp_path / rel).exists()

    small = tmp_path / "small"
    (small / "Default" / "Cache").mkdir(parents=True)
    (small / "Default" / "Cache" / "blob").write_text("x", encoding="utf-8")
    assert cleanup_profile_cache(str(small), max_bytes=10**9)["cleaned"] is False


# ---------------------------------------------------------------------------
# Focus guard: silent paths never touch Win32 show/foreground/topmost
# ---------------------------------------------------------------------------


class _Recorder:
    # Win32 calls that would betray an implicit show/focus/topmost/dock side effect.
    _SENSITIVE = frozenset({
        "ShowWindow", "SetWindowPos", "SetForegroundWindow", "BringWindowToTop",
        "SetWindowLongW", "ShowOwnedPopups", "SetActiveWindow", "ShowWindowAsync",
    })

    def __init__(self):
        self.calls = []  # (thread_id, name, args, kwargs)
        self.thread_id = threading.get_ident()

    def __getattr__(self, name):
        def _call(*args, **kwargs):
            self.calls.append((threading.get_ident(), name, args, kwargs))
            return True

        return _call

    def sensitive_calls(self):
        """Sensitive Win32 calls made from the test thread only.

        Lingering background threads from earlier tests legitimately call
        GetClassNameW/EnumWindows through this recorder; ignore those.
        """
        return [
            call for call in self.calls
            if call[0] == self.thread_id and call[1] in self._SENSITIVE
        ]


def test_silent_guard_blocks_implicit_show_focus_topmost_dock(monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(ws, "_user32", recorder, raising=False)
    mgr = _silent_mgr()
    assert mgr._silent_mode is True

    assert mgr.show_web_window().get("skipped") == "silent_guard"
    assert mgr.set_topmost(True).get("skipped") == "silent_guard"
    assert mgr.position_shell().get("skipped") == "silent_guard"
    assert mgr.sync_dock().get("skipped") == "silent_guard"
    assert recorder.sensitive_calls() == []


def test_explicit_show_is_not_blocked_and_hide_is_always_allowed(monkeypatch):
    mgr = _silent_mgr()
    monkeypatch.setattr(
        mgr,
        "ensure_background_engine",
        lambda *a, **k: {"ok": False, "hwnd": 0, "hidden": True},
    )
    shown = mgr.show_web_window(explicit_user_action=True, url="https://gemini.google.com/app")
    assert shown.get("skipped") != "silent_guard"

    hidden = mgr.hide_web_window(explicit_user_action=True)
    assert hidden["ok"] is True
    assert hidden.get("skipped") != "silent_guard"
    assert mgr.window_visibility() == "stopped"


# ---------------------------------------------------------------------------
# Daemon snapshot / shell_window_command
# ---------------------------------------------------------------------------


def _fake_daemon(auth_required=True):
    daemon = Daemon.__new__(Daemon)
    daemon.config = _cfg()
    daemon._shell_state = {}
    daemon._shell_lock = threading.RLock()
    daemon._pending_chat_sync = None
    daemon._bridge_pwa_health = {"auth_required": auth_required, "dom_health": "degraded"}
    daemon.ws_hub = SimpleNamespace(has_role=lambda role: False)
    daemon._started = False

    def _auto_show_guard(**kwargs):
        raise AssertionError("auth_required/dom_health must never auto-show the web window")

    daemon.window_shell = SimpleNamespace(
        status=lambda: {
            "hwnd": 4242,
            "visible": False,
            "rect": [],
            "dpi": 96,
            "dock_mode": "popover",
        },
        window_visibility=lambda: "hidden_ready",
        show_web_window=_auto_show_guard,
        hide_web_window=lambda **kwargs: {"ok": True, "window_visibility": "stopped"},
    )
    return daemon


def test_shell_state_snapshot_has_r7_fields_and_never_auto_shows():
    daemon = _fake_daemon(auth_required=True)
    snap = daemon._shell_state_snapshot()
    assert snap["mode"] == "overlay_proxy"
    assert snap["dialog_shell_mode"] == "overlay_proxy"
    assert snap["window_visibility"] == "hidden_ready"
    assert snap["auth_required"] is True
    assert snap["dom_health"] == "degraded"
    assert snap["topmost"] is False


def test_shell_window_command_requires_explicit_user_action():
    daemon = _fake_daemon(auth_required=False)
    daemon._shell_state_snapshot = lambda: {"mode": "overlay_proxy"}

    def _ack(ctype, **kwargs):
        return kwargs

    daemon._overlay_ack = _ack
    daemon._broadcast_shell_state = lambda: {"mode": "overlay_proxy"}

    rejected = daemon._handle_shell_window_command({"action": "show"}, "shell_window_command")
    assert rejected["ok"] is False
    assert rejected["error"] == "EXPLICIT_USER_ACTION_REQUIRED"

    rejected_topmost = daemon._handle_shell_window_command(
        {"action": "toggle_topmost"}, "shell_window_command"
    )
    assert rejected_topmost["error"] == "EXPLICIT_USER_ACTION_REQUIRED"

    allowed_hide = daemon._handle_shell_window_command(
        {"action": "hide", "explicit_user_action": True}, "shell_window_command"
    )
    assert allowed_hide["ok"] is True
    assert allowed_hide["action"] == "hide"


def test_shell_window_command_show_passes_activate_and_topmost():
    daemon = _fake_daemon(auth_required=False)
    daemon._shell_state = {"mode": "overlay_proxy"}
    daemon._shell_state_snapshot = lambda: {"mode": "overlay_proxy"}
    daemon._shell_bound_chat_url = lambda *args, **kwargs: "https://gemini.google.com/app"
    daemon._overlay_ack = lambda ctype, **kwargs: kwargs
    daemon._broadcast_shell_state = lambda: {"mode": "overlay_proxy"}
    seen = {}

    def _show(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "hwnd": 4242}

    daemon.window_shell.show_web_window = _show
    res = daemon._handle_shell_window_command(
        {
            "action": "show",
            "explicit_user_action": True,
            "anchor": {"x": 10, "y": 20, "dpr": 1},
            "topmost": True,
        },
        "shell_window_command",
    )
    assert res["ok"] is True
    assert seen["explicit_user_action"] is True
    assert seen["activate"] is True
    assert seen["topmost"] is True


def test_apply_shell_mode_payload_does_not_rehide_visible_window():
    daemon = _fake_daemon(auth_required=False)
    hidden_calls = []
    scheduled = []
    vis_box = {"value": "visible_on_demand"}
    daemon.window_shell = SimpleNamespace(
        window_visibility=lambda: vis_box["value"],
        hide_web_window=lambda **kwargs: hidden_calls.append(kwargs) or {"ok": True},
        stop_focus_watch=lambda: None,
        set_topmost=lambda *a, **k: None,
        set_pinned=lambda *a, **k: None,
        set_theme=lambda *a, **k: None,
    )
    daemon._schedule_background_engine = lambda: scheduled.append(True)

    daemon._shell_state = {
        "mode": "overlay_proxy", "topmost": False, "pinned": False, "theme": "dark"
    }
    ok, code, msg = daemon._apply_shell_mode_payload({"mode": "overlay_proxy"})
    assert (ok, code, msg) == (True, None, None)
    assert hidden_calls == []
    assert scheduled

    daemon._shell_state = {
        "mode": "pwa_shell", "topmost": False, "pinned": False, "theme": "dark"
    }
    vis_box["value"] = "hidden_ready"
    ok, code, msg = daemon._apply_shell_mode_payload({"mode": "overlay_proxy"})
    assert (ok, code, msg) == (True, None, None)
    assert len(hidden_calls) == 1

    daemon._shell_state = {
        "mode": "overlay_proxy", "topmost": False, "pinned": False, "theme": "dark"
    }
    ok, code, msg = daemon._apply_shell_mode_payload({"mode": "overlay_proxy"})
    assert (ok, code, msg) == (True, None, None)
    assert len(hidden_calls) == 1


# ---------------------------------------------------------------------------
# Fix2: window anchoring / engine selection / explicit show visibility
# ---------------------------------------------------------------------------


def test_status_reports_hidden_unless_visible_on_demand(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 4242
    mgr._window_visibility = "hidden_ready"

    class _Win32:
        @staticmethod
        def IsWindowVisible(hwnd):
            return 1

        @staticmethod
        def IsIconic(hwnd):
            return 0

    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(ws, "_user32", _Win32)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [-2624, 0, -1600, 720])
    monkeypatch.setattr(ws, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 123)
    monkeypatch.setattr(mgr, "_log_dead_hwnd", lambda *args, **kwargs: None)

    assert mgr.status()["visible"] is False
    mgr._window_visibility = "visible_on_demand"
    assert mgr.status()["visible"] is True


def test_r7_visible_rect_scales_dpr_and_clamps_inside_work_area():
    assert ws._anchor_screen_point(
        {"x": 100, "y": 50, "dpr": 2, "screen_x": 10, "screen_y": 20}
    ) == (220, 140)
    assert ws._anchor_screen_point({"x": 10, "y": 20, "dpr": 99}) == (40, 80)
    assert ws._anchor_screen_point("bad") is None

    rect = WindowShellManager._r7_visible_rect(
        {"x": 1428, "y": 796, "dpr": 1.25, "screen_x": 0, "screen_y": 0},
        [0, 0, 2560, 1440],
    )
    assert rect[2] - rect[0] == 1280
    assert rect[3] - rect[1] == 900
    assert rect[0] >= 0 and rect[1] >= 0
    assert rect[2] <= 2560 and rect[3] <= 1440


def test_show_web_window_uses_fresh_anchor_and_only_marks_visible_on_success(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 4242
    mgr._visible_rect = [10, 10, 1290, 910]
    mgr._window_visibility = "hidden_ready"
    calls = {"show": [], "foreground": [], "apply": []}

    class _Win32:
        @staticmethod
        def IsIconic(hwnd):
            return 0

        @staticmethod
        def ShowWindow(hwnd, cmd):
            calls["show"].append((hwnd, cmd))
            return 1

        @staticmethod
        def SetForegroundWindow(hwnd):
            calls["foreground"].append(hwnd)
            return 1

    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(ws, "_user32", _Win32)
    monkeypatch.setattr(ws, "_monitor_work_area", lambda hwnd: [0, 0, 2560, 1440])
    monkeypatch.setattr(
        ws, "_monitor_work_area_for_point", lambda x, y, hwnd=0: [0, 0, 2560, 1440]
    )

    def _ok_apply(hwnd, rect, topmost=False):
        calls["apply"].append((hwnd, list(rect), bool(topmost)))
        return {"ok": True, "hwnd": hwnd, "rect": list(rect), "topmost": bool(topmost)}

    monkeypatch.setattr(ws, "apply_visible_style", _ok_apply)
    anchor = {"x": 1428, "y": 796, "dpr": 1.25, "screen_x": 0, "screen_y": 0}
    shown = mgr.show_web_window(explicit_user_action=True, anchor=anchor, activate=True)
    assert shown["ok"] is True
    assert mgr.window_visibility() == "visible_on_demand"
    rect = calls["apply"][0][1]
    assert rect != [10, 10, 1290, 910]
    assert rect[2] - rect[0] == 1280
    assert rect[3] - rect[1] == 900
    assert 0 <= rect[0] and rect[2] <= 2560
    assert 0 <= rect[1] and rect[3] <= 1440
    assert (4242, ws.SW_SHOWNOACTIVATE) in calls["show"]
    assert calls["foreground"] == [4242]

    mgr._window_visibility = "hidden_ready"
    monkeypatch.setattr(
        ws,
        "apply_visible_style",
        lambda hwnd, rect, topmost=False: {"ok": False, "hwnd": hwnd, "error": "style_failed"},
    )
    failed = mgr.show_web_window(explicit_user_action=True, anchor=anchor, activate=True)
    assert failed["ok"] is False
    assert failed.get("error")
    assert failed["window_visibility"] == "hidden_ready"
    assert mgr.window_visibility() == "hidden_ready"


def test_pick_chrome_main_window_filters_helpers_and_prefers_gemini_launch_pid():
    candidates = [
        {"hwnd": 10, "cls": "Chrome_WidgetWin_0", "title": "Google Gemini", "pid": 77, "rect": [0, 0, 1280, 900]},
        {"hwnd": 11, "cls": "Chrome_WidgetWin_1", "title": "Google Gemini", "pid": 77, "rect": [0, 0, 100, 80]},
        {"hwnd": 12, "cls": "Chrome_WidgetWin_1", "title": "New Tab", "pid": 99, "rect": [0, 0, 1280, 900]},
        {"hwnd": 13, "cls": "Chrome_WidgetWin_1", "title": "Google Gemini", "pid": 88, "rect": [0, 0, 1280, 900]},
        {"hwnd": 14, "cls": "Chrome_WidgetWin_1", "title": "Google Gemini", "pid": 77, "rect": [0, 0, 1280, 900]},
    ]
    assert ws._pick_chrome_main_window(candidates, 77) == 14
    assert WindowShellManager._pick_chrome_main_window(candidates, 77) == 14
    assert ws._pick_chrome_main_window(candidates, 77, baseline=(14,)) == 13
    assert ws._pick_chrome_main_window(candidates[2:4], 77) == 13
    tuples = [
        (20, "Chrome_WidgetWin_0", "Google Gemini", 77, [0, 0, 1280, 900]),
        (21, "Chrome_WidgetWin_1", "Google Gemini", 77, [0, 0, 50, 50]),
        (22, "Chrome_WidgetWin_1", "Google Gemini", 77, [0, 0, 1280, 900]),
    ]
    assert ws._pick_chrome_main_window(tuples, 77) == 22


def test_find_existing_hidden_engine_window_adopts_hidden_gemini_main(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 0
    mgr._pwa_pid = 0
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [])

    monkeypatch.setattr(
        ws,
        "_enumerate_windows",
        lambda: [
            (101, "Chrome_WidgetWin_0", "Google Gemini"),
            (202, "Chrome_WidgetWin_1", "Google Gemini"),
            (303, "Chrome_WidgetWin_1", "Other Window"),
        ],
    )
    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [-2624, 0, -1600, 720])
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 888)
    monkeypatch.setattr(
        ws,
        "_get_window_long",
        lambda hwnd, index: ws.WS_EX_TOOLWINDOW | ws.WS_EX_NOACTIVATE,
    )
    monkeypatch.setattr(ws, "_primary_monitor_rect", lambda: [0, 0, 2560, 1440])

    found = mgr._find_existing_hidden_engine_window()
    assert found == 202
    assert mgr._pwa_hwnd == 202
    assert mgr._pwa_pid == 888
    assert mgr.window_visibility() == "hidden_ready"

    mgr2 = _silent_mgr()
    monkeypatch.setattr(mgr2, "_profile_engine_pids", lambda: [])
    monkeypatch.setattr(ws, "_get_window_long", lambda hwnd, index: 0)
    found2 = mgr2._find_existing_hidden_engine_window()
    assert found2 == 202
    assert mgr2._pwa_hwnd == 202
