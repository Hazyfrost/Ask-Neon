"""R10 regression tests: prevent unexpected background web-window popups."""

from __future__ import annotations

import json
from types import SimpleNamespace

from daemon import window_shell as ws
from daemon.config import AdvisorConfig
from daemon.window_shell import (
    WindowShellManager,
    _cmdline_has_profile,
    _read_engine_pid_marker,
    _write_engine_pid_marker,
    patch_profile_preferences,
)


def _cfg(**overrides):
    data = {"allowed_workspaces": ["C:/Users/Chirnelle/Projects/demo"]}
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def _silent_mgr(**overrides):
    return WindowShellManager(config=_cfg(**overrides))


def test_profile_process_helpers_and_restore_suppression(tmp_path):
    profile = tmp_path / "profile"
    default = profile / "Default"
    default.mkdir(parents=True)
    (default / "Preferences").write_text(
        json.dumps({"profile": {"keep_me": 1}, "other_root": "ok"}), encoding="utf-8"
    )
    result = patch_profile_preferences(str(profile))
    assert result["ok"] is True
    data = json.loads((default / "Preferences").read_text(encoding="utf-8"))
    assert data["profile"]["keep_me"] == 1
    assert data["profile"]["exit_type"] == "Normal"
    assert data["profile"]["exited_cleanly"] is True
    assert data["session"]["restore_on_startup"] == 5
    assert data["session"]["startup_urls"] == []
    assert data["other_root"] == "ok"

    assert _cmdline_has_profile(
        ["chrome.exe", f'--user-data-dir="{profile}"'], profile
    )
    assert not _cmdline_has_profile(
        ["chrome.exe", f"--user-data-dir={tmp_path / 'other'}"], profile
    )
    assert _write_engine_pid_marker(str(profile), 4321) is True
    assert _read_engine_pid_marker(str(profile)) == 4321


def test_find_existing_adopts_visible_isolated_window_by_profile_pid(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 0
    mgr._pwa_pid = 0
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [888])
    monkeypatch.setattr(
        ws,
        "_enumerate_windows",
        lambda: [
            (101, "Chrome_WidgetWin_0", "Google Gemini"),
            (202, "Chrome_WidgetWin_1", "Google Gemini"),
            (303, "Chrome_WidgetWin_1", "Google Gemini"),
        ],
    )
    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [100, 100, 1380, 1000])
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 888 if hwnd == 202 else 999)
    monkeypatch.setattr(ws, "_get_window_long", lambda hwnd, index: 0)
    monkeypatch.setattr(ws, "_primary_monitor_rect", lambda: [0, 0, 2560, 1440])

    found = mgr._find_existing_hidden_engine_window()
    assert found == 202
    assert mgr._pwa_hwnd == 202
    assert mgr._pwa_pid == 888
    assert mgr.window_visibility() == "hidden_ready"

    # A visible normal-Chrome Gemini window must not be adopted when the
    # isolated profile PID set is known and different.
    mgr2 = _silent_mgr()
    monkeypatch.setattr(mgr2, "_profile_engine_pids", lambda: [777])
    found2 = mgr2._find_existing_hidden_engine_window()
    assert found2 == 0
    assert mgr2._pwa_hwnd == 0


def test_ensure_adopts_existing_visible_isolated_window_without_popen(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 0
    mgr._window_visibility = "stopped"
    hidden_calls = []
    monkeypatch.setattr(mgr, "_r7_apply_hidden", lambda hwnd: hidden_calls.append(hwnd) or {"ok": True})
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [888])
    monkeypatch.setattr(
        ws,
        "_enumerate_windows",
        lambda: [(202, "Chrome_WidgetWin_1", "Google Gemini")],
    )
    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [100, 100, 1380, 1000])
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 888)
    monkeypatch.setattr(ws, "_get_window_long", lambda hwnd, index: 0)
    monkeypatch.setattr(ws, "_primary_monitor_rect", lambda: [0, 0, 2560, 1440])
    monkeypatch.setattr(
        ws.subprocess,
        "Popen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("Popen must not be called")),
    )

    res = mgr.ensure_background_engine("https://gemini.google.com/app")
    assert res["ok"] is True
    assert res["launched"] is False
    assert res["hwnd"] == 202
    assert res["hidden"] is True
    assert hidden_calls == [202]
    assert mgr.window_visibility() == "hidden_ready"


def test_ensure_prevents_duplicate_spawn_when_process_alive_without_window(monkeypatch):
    mgr = _silent_mgr()
    mgr._ENGINE_WAIT_SECONDS = 0.0
    mgr._pwa_hwnd = 0
    monkeypatch.setattr(mgr, "_find_existing_hidden_engine_window", lambda: 0)
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [888])
    monkeypatch.setattr(
        ws.subprocess,
        "Popen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("Popen must not be called")),
    )

    res = mgr.ensure_background_engine("https://gemini.google.com/app")
    assert res["ok"] is True
    assert res["launched"] is False
    assert res["skipped"] == "engine_process_existing"
    assert res["pids"] == [888]


def test_ensure_launch_flags_marker_and_immediate_hide(monkeypatch, tmp_path):
    mgr = _silent_mgr(
        shell_profile_mode="isolated",
        shell_user_data_dir=str(tmp_path),
    )
    mgr._pwa_hwnd = 0
    hidden_calls = []
    events = []
    monkeypatch.setattr(
        mgr,
        "_r7_apply_hidden",
        lambda hwnd: hidden_calls.append(hwnd) or events.append(("hidden", hwnd)) or {"ok": True},
    )

    class _FakeUser32:
        @staticmethod
        def ShowWindow(hwnd, cmd):
            events.append(("show", hwnd, cmd))
            return 1

    monkeypatch.setattr(ws, "_user32", _FakeUser32)
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(mgr, "_find_existing_hidden_engine_window", lambda: 0)
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [])
    monkeypatch.setattr(mgr, "_r7_browser_channel", lambda: ("C:/fake/chrome.exe", "cft"))
    enum_calls = {"n": 0}

    def fake_enum():
        enum_calls["n"] += 1
        if enum_calls["n"] == 1:
            return []
        return [(555, "Chrome_WidgetWin_1", "Google Gemini")]

    monkeypatch.setattr(ws, "_enumerate_windows", fake_enum)
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 777)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [0, 0, 1280, 900])
    launched = {}

    def fake_popen(args, startupinfo=None):
        launched["args"] = list(args)
        launched["startupinfo"] = startupinfo
        return SimpleNamespace(pid=777)

    monkeypatch.setattr(ws.subprocess, "Popen", fake_popen)

    res = mgr.ensure_background_engine("https://gemini.google.com/app")
    assert res["ok"] is True
    assert res["launched"] is True
    assert res["hwnd"] == 555
    args = launched["args"]
    assert "--hide-crash-restore-bubble" in args
    assert "--disable-session-crashed-bubble" in args
    assert any(a.startswith("--user-data-dir=") for a in args)
    assert 555 in hidden_calls
    assert _read_engine_pid_marker(str(tmp_path)) == 777
    si = launched["startupinfo"]
    assert si is not None
    assert bool(si.dwFlags & ws.STARTF_USESHOWWINDOW)
    assert si.wShowWindow == ws.SW_HIDE
    show_events = [i for i, e in enumerate(events) if e[0] == "show"]
    hidden_events = [i for i, e in enumerate(events) if e[0] == "hidden" and e[1] == 555]
    assert show_events and hidden_events
    assert min(hidden_events) < show_events[0]
    assert events[show_events[0]] == ("show", 555, ws.SW_SHOWNOACTIVATE)


def test_implicit_launch_releases_stolen_foreground(monkeypatch, tmp_path):
    mgr = _silent_mgr(
        shell_profile_mode="isolated",
        shell_user_data_dir=str(tmp_path),
    )
    mgr._pwa_hwnd = 0
    state = {"fg": 4242, "events": []}

    class _FakeUser32:
        @staticmethod
        def GetForegroundWindow():
            return state["fg"]

        @staticmethod
        def ShowWindow(hwnd, cmd):
            state["events"].append(("show", hwnd, cmd))
            if cmd == ws.SW_HIDE and state["fg"] == hwnd:
                state["fg"] = 0
            return 1

        @staticmethod
        def SetForegroundWindow(hwnd):
            state["events"].append(("foreground", hwnd))
            if hwnd == 4242:
                state["fg"] = 4242
                return 1
            return 0

        @staticmethod
        def BringWindowToTop(hwnd):
            state["events"].append(("bring", hwnd))
            return 1

        @staticmethod
        def IsWindow(hwnd):
            return 1 if hwnd in (4242, 555) else 0

        @staticmethod
        def IsIconic(hwnd):
            return 0

        @staticmethod
        def GetWindowThreadProcessId(hwnd, pid_ptr):
            import ctypes

            ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = (
                777 if hwnd == 555 else 1234
            )
            return 1

    monkeypatch.setattr(ws, "_user32", _FakeUser32)
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(
        ws,
        "apply_hidden_style",
        lambda hwnd: state["events"].append(("hidden", hwnd)) or {"ok": True},
    )
    monkeypatch.setattr(mgr, "_find_existing_hidden_engine_window", lambda: 0)
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [])
    monkeypatch.setattr(mgr, "_r7_browser_channel", lambda: ("C:/fake/chrome.exe", "cft"))
    enum_calls = {"n": 0}

    def fake_enum():
        enum_calls["n"] += 1
        if enum_calls["n"] == 1:
            return []
        return [(555, "Chrome_WidgetWin_1", "Google Gemini")]

    monkeypatch.setattr(ws, "_enumerate_windows", fake_enum)
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 777 if hwnd == 555 else 1234)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [0, 0, 1280, 900])

    def fake_popen(args, startupinfo=None):
        # Simulate Chromium activating its first app window despite SW_HIDE.
        state["fg"] = 555
        return SimpleNamespace(pid=777)

    monkeypatch.setattr(ws.subprocess, "Popen", fake_popen)

    res = mgr.ensure_background_engine("https://gemini.google.com/app")
    assert res["ok"] is True
    assert res["launched"] is True
    assert res["hwnd"] == 555
    assert state["fg"] == 4242
    events = state["events"]
    assert ("hidden", 555) in events
    hide_i = events.index(("show", 555, ws.SW_HIDE))
    fg_i = events.index(("foreground", 4242))
    noact_i = events.index(("show", 555, ws.SW_SHOWNOACTIVATE))
    assert hide_i < fg_i < noact_i
    assert events.index(("hidden", 555)) < hide_i


def test_explicit_hide_releases_stolen_foreground(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 555
    mgr._pre_show_fg_hwnd = 4242
    state = {"fg": 555, "events": []}

    class _FakeUser32:
        @staticmethod
        def GetForegroundWindow():
            return state["fg"]

        @staticmethod
        def ShowWindow(hwnd, cmd):
            state["events"].append(("show", hwnd, cmd))
            if cmd == ws.SW_HIDE and state["fg"] == hwnd:
                state["fg"] = 0
            return 1

        @staticmethod
        def SetForegroundWindow(hwnd):
            state["events"].append(("foreground", hwnd))
            if hwnd == 4242:
                state["fg"] = 4242
                return 1
            return 0

        @staticmethod
        def BringWindowToTop(hwnd):
            state["events"].append(("bring", hwnd))
            return 1

        @staticmethod
        def IsWindow(hwnd):
            return 1 if hwnd in (4242, 555) else 0

        @staticmethod
        def IsIconic(hwnd):
            return 0

        @staticmethod
        def GetWindowThreadProcessId(hwnd, pid_ptr):
            import ctypes

            ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = (
                777 if hwnd == 555 else 1234
            )
            return 1

    monkeypatch.setattr(ws, "_user32", _FakeUser32)
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 777 if hwnd == 555 else 1234)
    monkeypatch.setattr(
        ws,
        "apply_hidden_style",
        lambda hwnd: state["events"].append(("hidden", hwnd)) or {"ok": True},
    )

    res = mgr.hide_web_window(explicit_user_action=True)
    assert res["ok"] is True
    assert res["window_visibility"] == "hidden_ready"
    assert state["fg"] == 4242
    events = state["events"]
    assert ("hidden", 555) in events
    hide_i = events.index(("show", 555, ws.SW_HIDE))
    fg_i = events.index(("foreground", 4242))
    noact_i = events.index(("show", 555, ws.SW_SHOWNOACTIVATE))
    assert hide_i < fg_i < noact_i
    assert mgr._pre_show_fg_hwnd == 0


def test_show_web_window_does_not_show_when_apply_fails(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 4242
    mgr._window_visibility = "hidden_ready"
    calls = {"show": [], "foreground": []}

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
    monkeypatch.setattr(
        ws,
        "apply_visible_style",
        lambda hwnd, rect, topmost=False: {"ok": False, "hwnd": hwnd, "error": "style_failed"},
    )

    res = mgr.show_web_window(explicit_user_action=True, activate=True)
    assert res["ok"] is False
    assert calls["show"] == []
    assert calls["foreground"] == []
    assert mgr.window_visibility() == "hidden_ready"


def test_shutdown_hides_visible_silent_engine(monkeypatch):
    mgr = _silent_mgr()
    mgr._pwa_hwnd = 555
    mgr._window_visibility = "visible_on_demand"
    hidden_calls = []
    monkeypatch.setattr(mgr, "_r7_apply_hidden", lambda hwnd: hidden_calls.append(hwnd) or {"ok": True})
    monkeypatch.setattr(ws, "is_window_alive", lambda hwnd: True)
    mgr.shutdown()
    assert hidden_calls == [555]
    assert mgr.window_visibility() == "hidden_ready"


def test_winevent_watcher_ignores_minimize_events_in_silent_mode(monkeypatch):
    mgr = _silent_mgr()
    mgr._dock_mode = "dock_right"
    mgr._pwa_hwnd = 123
    mgr._hidden_by_ag_minimize = False
    watcher = ws._WinEventWatcher(mgr)
    hide_calls = []
    show_calls = []
    monkeypatch.setattr(mgr, "hide_shell", lambda *a, **k: hide_calls.append(True))
    monkeypatch.setattr(mgr, "show_shell", lambda *a, **k: show_calls.append(True))
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(
        ws, "_user32", SimpleNamespace(IsWindowVisible=lambda hwnd: True), raising=False
    )

    watcher._on_event(ws.EVENT_SYSTEM_MINIMIZESTART, 123, 0)
    assert hide_calls == []
    assert mgr._hidden_by_ag_minimize is False

    mgr._hidden_by_ag_minimize = True
    watcher._on_event(ws.EVENT_SYSTEM_MINIMIZEEND, 123, 0)
    assert show_calls == []
    assert mgr._hidden_by_ag_minimize is False


def _capture_events(mgr):
    events = []
    mgr.set_log_hook(lambda event, detail: events.append((event, detail)))
    return events


def test_trigger_source_logging_blocks_and_throttles_implicit_calls():
    mgr = _silent_mgr()
    events = _capture_events(mgr)

    res = mgr.show_web_window(explicit_user_action=False, trigger_source="bg_poll")
    assert res == {"ok": False, "skipped": "silent_guard"}
    assert len(events) == 1
    event, detail = events[0]
    assert event == "window_shell_trigger"
    assert detail["action"] == "show_web_window"
    assert detail["trigger_source"] == "bg_poll"
    assert detail["explicit_user_action"] is False
    assert detail["outcome"] == "blocked"
    assert detail["reason"] == "silent_guard"
    assert detail["silent_mode"] is True

    # Repeated identical implicit calls are throttled.
    mgr.show_web_window(explicit_user_action=False, trigger_source="bg_poll")
    assert len(events) == 1

    # A different source is still logged immediately.
    mgr.show_web_window(explicit_user_action=False, trigger_source="ws_reconnect")
    assert len(events) == 2
    assert events[1][1]["trigger_source"] == "ws_reconnect"

    # All other guarded entry points record their action + source.
    cases = [
        ("position_shell", {"trigger_source": "anchor_sync"}),
        ("sync_dock", {"trigger_source": "dock_sync"}),
        ("set_topmost", {"topmost": True, "trigger_source": "state_push"}),
        (
            "open_or_focus_pwa",
            {
                "url": "https://gemini.google.com/app",
                "trigger_source": "command",
            },
        ),
        ("show_shell", {"trigger_source": "restore"}),
    ]
    for method, kwargs in cases:
        out = getattr(mgr, method)(explicit_user_action=False, **kwargs)
        assert out == {"ok": False, "skipped": "silent_guard"}
    actions = [(d["action"], d["trigger_source"], d["outcome"]) for _, d in events[2:]]
    assert actions == [
        ("position_shell", "anchor_sync", "blocked"),
        ("sync_dock", "dock_sync", "blocked"),
        ("set_topmost", "state_push", "blocked"),
        ("open_or_focus_pwa", "command", "blocked"),
        ("show_shell", "restore", "blocked"),
    ]


def test_trigger_source_logging_hook_failure_is_swallowed(monkeypatch):
    mgr = _silent_mgr()

    def _boom(event, detail):
        raise RuntimeError("hook_broken")

    mgr.set_log_hook(_boom)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(a))
    res = mgr.show_web_window(explicit_user_action=False, trigger_source="bg")
    assert res == {"ok": False, "skipped": "silent_guard"}
    assert printed, "hook failure should fall back to structured print"


def test_trigger_source_logging_records_explicit_auto_and_escape_paths(monkeypatch):
    mgr = _silent_mgr()
    events = _capture_events(mgr)

    out = mgr.set_topmost(True, explicit_user_action=True, trigger_source="overlay_click")
    assert out.get("skipped") != "silent_guard"
    assert events[-1][1]["action"] == "set_topmost"
    assert events[-1][1]["trigger_source"] == "overlay_click"
    assert events[-1][1]["outcome"] == "allowed_explicit"
    assert events[-1][1]["reason"] == "explicit_user_action"

    mgr._shell_auto_show = True
    out = mgr.show_shell(explicit_user_action=False, trigger_source="auto_cfg")
    assert out.get("skipped") != "silent_guard"
    assert events[-1][1]["outcome"] == "allowed_auto_show"
    assert events[-1][1]["reason"] == "shell_auto_show"
    mgr._shell_auto_show = False

    # Explicit sync_dock while hidden still hits the visibility gate and logs it.
    out = mgr.sync_dock(explicit_user_action=True, trigger_source="overlay_dock")
    assert out == {"ok": False, "skipped": "silent_guard"}
    assert events[-2][1]["outcome"] == "allowed_explicit"
    assert events[-1][1]["outcome"] == "blocked"
    assert events[-1][1]["reason"] == "not_visible_on_demand"
    assert events[-1][1]["trigger_source"] == "overlay_dock"

    # enter_full_escape must not show/topmost; implicit guarded calls carry source.
    monkeypatch.setattr(ws, "_WIN_READY", True)
    monkeypatch.setattr(ws, "_user32", SimpleNamespace(IsWindow=lambda hwnd: True))
    mgr._pwa_hwnd = 123
    monkeypatch.setattr(mgr, "status", lambda: {"visible": True})
    mgr.enter_full_escape()
    pairs = [(d["action"], d["trigger_source"], d["outcome"]) for _, d in events]
    assert ("set_topmost", "enter_full_escape", "blocked") in pairs
    assert ("position_shell", "enter_full_escape", "blocked") in pairs


def test_trigger_source_logging_ensure_background_engine(monkeypatch):
    mgr = _silent_mgr()
    events = _capture_events(mgr)
    monkeypatch.setattr(
        mgr,
        "_ensure_background_engine_locked",
        lambda url, *, explicit_user_action=False: {
            "ok": True,
            "launched": True,
            "hwnd": 777,
            "hidden": True,
            "pid": 9001,
            "window_visibility": "hidden_ready",
        },
    )
    res = mgr.ensure_background_engine(
        "https://gemini.google.com/app",
        explicit_user_action=False,
        trigger_source="schedule_background_engine",
    )
    assert res["ok"] is True and res["launched"] is True and res["hwnd"] == 777
    assert len(events) == 1
    event, detail = events[0]
    assert event == "window_shell_trigger"
    assert detail["action"] == "ensure_background_engine"
    assert detail["trigger_source"] == "schedule_background_engine"
    assert detail["outcome"] == "background_launched"
    assert detail["reason"] == "hidden"
    assert detail["launched"] is True
    assert detail["hidden"] is True
    assert detail["result_hwnd"] == 777
    assert detail["result_pid"] == 9001
    assert detail["result_window_visibility"] == "hidden_ready"

    monkeypatch.setattr(
        mgr,
        "_ensure_background_engine_locked",
        lambda url, *, explicit_user_action=False: {
            "ok": False,
            "launched": False,
            "hwnd": 0,
            "hidden": True,
            "skipped": "not_overlay_proxy",
        },
    )
    mgr.ensure_background_engine(
        "https://gemini.google.com/app",
        explicit_user_action=False,
        trigger_source="background_retry",
    )
    assert events[-1][1]["outcome"] == "skipped"
    assert events[-1][1]["reason"] == "not_overlay_proxy"
    assert events[-1][1]["trigger_source"] == "background_retry"


def test_daemon_window_shell_log_hook_records_trigger_events():
    from daemon.main import AdvisorDaemon

    calls = []

    class _FakeLogDaemon:
        def _audit_workspace_id(self):
            return "ws_audit"

        def log(self, workspace_id, log_type, title, detail=None, **kwargs):
            calls.append((workspace_id, log_type, title, detail))

    detail = {
        "action": "show_web_window",
        "trigger_source": "shell_window_command",
        "outcome": "blocked",
    }
    AdvisorDaemon._on_window_shell_log(_FakeLogDaemon(), "window_shell_trigger", detail)
    assert calls == [("ws_audit", "auth_event", "shell: window_shell_trigger", detail)]

    class _BrokenLogDaemon(_FakeLogDaemon):
        def log(self, *args, **kwargs):
            raise RuntimeError("db unavailable")

    # Logging failure must never propagate back into window_shell.
    AdvisorDaemon._on_window_shell_log(_BrokenLogDaemon(), "window_shell_trigger", detail)


def test_r10_trigger_source_wiring_in_sources():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    main_src = (root / "daemon" / "main.py").read_text(encoding="utf-8")
    shell_src = (root / "daemon" / "window_shell.py").read_text(encoding="utf-8")

    assert "_shell_hook(self._on_window_shell_log)" in main_src
    assert "def _on_window_shell_log" in main_src
    for source in (
        "shell_state_update",
        "apply_shell_mode_payload",
        "update_shell_anchor",
        "shell_window_command",
        "overlay_toggle_shell_window",
        "overlay_command",
        "overlay_escape",
        "schedule_background_engine",
    ):
        assert (
            f'trigger_source="{source}"' in main_src
            or f'trigger_source"] = "{source}"' in main_src
        )
    assert '"window_shell_trigger"' in shell_src
    for source in (
        "enter_full_escape",
        "focus_watch_dock",
        "focus_watch_popover",
        "winevent_restore",
        "winevent_dock_reposition",
    ):
        assert f'trigger_source="{source}"' in shell_src
