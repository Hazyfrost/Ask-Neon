"""Pure-logic tests for daemon.window_shell and shell config fields."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from daemon import window_shell
from daemon.config import AdvisorConfig
from daemon.window_shell import (
    WindowShellManager,
    clamp_rect_to_work_area,
    dip_to_px,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _base_config(**overrides):
    data = {"allowed_workspaces": ["C:/Users/Chirnelle/Projects/demo"]}
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_config_shell_defaults():
    cfg = _base_config()
    assert cfg.dialog_shell_mode == "overlay_proxy"
    assert cfg.shell_dock_mode == "popover"
    assert cfg.shell_topmost is False
    assert cfg.shell_focus_css is True
    assert cfg.shell_auto_show is False
    assert cfg.shell_dock_follow == "visible_only"
    assert cfg.shell_profile_mode == "isolated"
    assert cfg.shell_browser_channel == "auto"
    assert cfg.shell_hidden_mode == "offscreen_toolwindow"
    assert cfg.shell_block_notifications is True
    assert cfg.shell_inactive_opacity == 192
    assert cfg.shell_width == 450
    assert cfg.shell_height == 680
    assert cfg.shell_hide_taskbar is False
    assert cfg.chrome_executable == ""


def test_config_shell_overrides():
    cfg = _base_config(
        dialog_shell_mode="embedded_legacy",
        shell_dock_mode="dock_right",
        shell_topmost=False,
        shell_focus_css=False,
        shell_inactive_opacity=100,
        shell_width=500,
        shell_height=720,
        shell_hide_taskbar=True,
        chrome_executable="C:/Program Files/Google/Chrome/Application/chrome.exe",
    )
    assert cfg.dialog_shell_mode == "embedded_legacy"
    assert cfg.shell_dock_mode == "dock_right"
    assert cfg.shell_topmost is False
    assert cfg.shell_focus_css is False
    assert cfg.shell_inactive_opacity == 100
    assert cfg.shell_width == 500
    assert cfg.shell_height == 720
    assert cfg.shell_hide_taskbar is True
    assert cfg.chrome_executable.endswith("chrome.exe")


@pytest.mark.parametrize("value", [79, 256, 0, -1])
def test_config_inactive_opacity_bounds(value):
    with pytest.raises(ValidationError):
        _base_config(shell_inactive_opacity=value)


@pytest.mark.parametrize("value", ["pwa", "legacy", "invalid"])
def test_config_invalid_shell_mode(value):
    with pytest.raises(ValidationError):
        _base_config(dialog_shell_mode=value)


@pytest.mark.parametrize("value", ["dock", "right", "invalid"])
def test_config_invalid_dock_mode(value):
    with pytest.raises(ValidationError):
        _base_config(shell_dock_mode=value)


def test_config_strict_types_and_extra_forbid():
    with pytest.raises(ValidationError):
        _base_config(shell_topmost="true")
    with pytest.raises(ValidationError):
        _base_config(shell_focus_css=1)
    with pytest.raises(ValidationError):
        _base_config(shell_inactive_opacity="235")
    with pytest.raises(ValidationError):
        _base_config(unknown_shell_field=True)


def test_config_example_json_valid():
    raw = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert raw["dialog_shell_mode"] == "overlay_proxy"
    assert raw["shell_dock_mode"] == "popover"
    assert raw["shell_topmost"] is False
    assert raw["shell_focus_css"] is True
    assert raw["shell_inactive_opacity"] == 192
    assert raw["shell_width"] == 450
    assert raw["shell_height"] == 680
    assert raw["shell_hide_taskbar"] is False
    assert raw["chrome_executable"] == ""
    cfg = AdvisorConfig.model_validate(raw)
    assert cfg.dialog_shell_mode == "overlay_proxy"
    assert cfg.shell_dock_mode == "popover"
    assert cfg.shell_inactive_opacity == 192
    assert cfg.shell_auto_show is False
    assert cfg.shell_dock_follow == "visible_only"
    assert cfg.shell_block_notifications is True
    assert cfg.shell_width == 450
    assert cfg.shell_height == 680
    assert cfg.shell_hide_taskbar is False


# ----------------------------------------------------------------------
# Pure helpers: clamp_rect_to_work_area / dip_to_px
# ----------------------------------------------------------------------


def test_clamp_rect_inside_unchanged():
    work = [0, 0, 1920, 1040]
    rect = [100, 100, 560, 820]
    assert clamp_rect_to_work_area(rect, work) == [100, 100, 560, 820]


def test_clamp_rect_shifts_from_left_top():
    work = [0, 0, 1920, 1040]
    rect = [-50, -30, 410, 690]
    assert clamp_rect_to_work_area(rect, work) == [8, 8, 468, 728]


def test_clamp_rect_shifts_from_right_bottom():
    work = [0, 0, 1920, 1040]
    rect = [1700, 900, 2120, 1560]
    clamped = clamp_rect_to_work_area(rect, work)
    assert clamped == [1492, 372, 1912, 1032]
    assert clamped[2] <= 1920 - 8
    assert clamped[3] <= 1040 - 8


def test_clamp_rect_shrinks_when_larger_than_work_area():
    work = [100, 50, 600, 450]
    rect = [0, 0, 1200, 1200]
    clamped = clamp_rect_to_work_area(rect, work, margin=8)
    assert clamped == [108, 58, 592, 442]
    assert clamped[2] - clamped[0] == 484
    assert clamped[3] - clamped[1] == 384


def test_clamp_rect_custom_margin():
    work = [0, 0, 1000, 800]
    rect = [0, 0, 400, 300]
    assert clamp_rect_to_work_area(rect, work, margin=20) == [20, 20, 420, 320]


def test_clamp_rect_margin_larger_than_work_area():
    work = [0, 0, 100, 100]
    rect = [10, 10, 50, 50]
    assert clamp_rect_to_work_area(rect, work, margin=80) == [10, 10, 50, 50]


def test_clamp_rect_degenerate_work_area():
    rect = [10, 20, 110, 120]
    assert clamp_rect_to_work_area(rect, [0, 0, 0, 0]) == [10, 20, 110, 120]


@pytest.mark.parametrize(
    "value_dip,dpi,expected",
    [
        (460, 96, 460),
        (460, 120, 575),
        (460, 144, 690),
        (720, 96, 720),
        (720, 120, 900),
        (720, 144, 1080),
        (8, 96, 8),
        (8, 120, 10),
    ],
)
def test_dip_to_px(value_dip, dpi, expected):
    assert dip_to_px(value_dip, dpi) == expected


def test_dip_to_px_invalid_dpi_falls_back_to_96():
    assert dip_to_px(460, 0) == 460
    assert dip_to_px(460, -10) == 460
    assert dip_to_px(460, None) == 460


# ----------------------------------------------------------------------
# Manager: status / fallback / monkeypatched geometry
# ----------------------------------------------------------------------


def test_manager_constants():
    assert WindowShellManager.POPOVER_WIDTH_DIP == 460
    assert WindowShellManager.POPOVER_HEIGHT_DIP == 720
    assert WindowShellManager.DOCK_WIDTH_DIP == 460


def test_status_without_hwnd_defaults():
    mgr = WindowShellManager()
    st = mgr.status()
    assert set(st) == {"hwnd", "visible", "rect", "dpi", "dock_mode"}
    assert st["hwnd"] == 0
    assert st["visible"] is False
    assert st["rect"] == []
    assert st["dpi"] == 96
    assert st["dock_mode"] == "popover"


def test_non_windows_fallback(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    mgr = WindowShellManager()
    assert mgr.find_antigravity_window() is None
    assert mgr.find_gemini_pwa_window() is None
    assert mgr.open_or_focus_pwa(url="https://gemini.google.com/app")["ok"] is False
    assert mgr.open_or_focus_pwa(url="https://gemini.google.com/app")["launched"] is False
    assert mgr.position_shell()["ok"] is False
    assert mgr.hide_shell()["ok"] is False
    assert mgr.show_shell()["ok"] is False
    assert mgr.set_topmost(True)["ok"] is False
    assert mgr.focus_antigravity()["ok"] is False
    assert mgr.apply_shell_appearance(1234) is False
    mgr.start_focus_watch()
    mgr.stop_focus_watch()
    mgr.stop_focus_watch()
    assert mgr.status()["hwnd"] == 0


def test_set_opacity_validation(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    mgr = WindowShellManager()
    low = mgr.set_opacity(79)
    assert low["ok"] is False and low["alpha"] == 79
    high = mgr.set_opacity(256)
    assert high["ok"] is False and high["alpha"] == 256
    ok_range = mgr.set_opacity(80)
    assert ok_range["ok"] is False and ok_range["alpha"] == 80
    assert ok_range["readback"] == {}


def test_detect_chrome_executable_explicit(tmp_path):
    fake = tmp_path / "chrome.exe"
    fake.write_text("stub", encoding="utf-8")
    mgr = WindowShellManager(chrome_executable=str(fake))
    assert mgr.detect_chrome_executable() == str(fake)


def test_status_reads_tracked_hwnd(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(window_shell._user32, "IsWindowVisible", lambda hwnd: True)
    monkeypatch.setattr(
        window_shell,
        "_window_rect",
        lambda hwnd: [10, 20, 470, 740],
    )
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 120)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._dock_mode = "dock_right"
    st = mgr.status()
    assert st == {
        "hwnd": 4242,
        "visible": True,
        "rect": [10, 20, 470, 740],
        "dpi": 120,
        "dock_mode": "dock_right",
    }


def test_status_invalid_tracked_hwnd_clears_hwnd(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda hwnd: False)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 99
    st = mgr.status()
    assert st["hwnd"] == 0
    assert st["visible"] is False
    assert st["rect"] == []
    assert st["dpi"] == 96


def test_compute_shell_rect_dock_right_matches_ag(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_antigravity_window",
        lambda: {
            "hwnd": 7,
            "rect": [100, 100, 1500, 900],
            "dpi": 96,
            "title": "Antigravity",
        },
    )
    rect, dpi = mgr._compute_shell_rect(123, None, "dock_right")
    assert dpi == 96
    assert rect == [1050, 100, 1500, 900]


def test_compute_shell_rect_dock_right_clamped_to_work_area(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_antigravity_window",
        lambda: {
            "hwnd": 7,
            "rect": [0, -100, 400, 1500],
            "dpi": 96,
            "title": "Antigravity",
        },
    )
    rect, _dpi = mgr._compute_shell_rect(123, None, "dock_right")
    assert rect == [8, 8, 458, 1032]


def test_compute_shell_rect_popover_anchor_dpi_aware(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 120)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_antigravity_window",
        lambda: {
            "hwnd": 7,
            "rect": [0, 0, 1600, 1000],
            "dpi": 120,
            "title": "Antigravity",
        },
    )
    anchor = {
        "x": 100,
        "y": 80,
        "width": 60,
        "height": 40,
        "dpr": 1.25,
        "viewport_width": 1200,
        "viewport_height": 800,
    }
    rect, dpi = mgr._compute_shell_rect(123, anchor, "popover")
    assert dpi == 120
    width = dip_to_px(450, 120)
    height = dip_to_px(680, 120)
    assert rect[2] - rect[0] == width
    assert rect[3] - rect[1] == height
    assert rect[0] >= 8 and rect[1] >= 8
    assert rect[2] <= 1920 - 8 and rect[3] <= 1040 - 8
    # Anchor right edge in physical px is (100 + 60) * 1.25 = 200, + gap 10
    assert rect[0] == 210
    assert rect[1] == 100  # anchor y 80 * dpr 1.25 = 100, already inside margin


def test_compute_shell_rect_popover_falls_back_to_left(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_antigravity_window",
        lambda: {
            "hwnd": 7,
            "rect": [0, 0, 1920, 1040],
            "dpi": 96,
            "title": "Antigravity",
        },
    )
    anchor = {"x": 1500, "y": 100, "width": 100, "height": 30, "dpr": 1.0}
    rect, dpi = mgr._compute_shell_rect(123, anchor, "popover")
    assert dpi == 96
    assert rect[2] - rect[0] == 450
    assert rect[0] == 1500 - 8 - 450
    assert rect[1] == 100  # aligns with anchor top
    assert rect[2] <= 1920 - 8


def test_compute_shell_rect_popover_no_ag_no_anchor(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    monkeypatch.setattr(mgr, "find_antigravity_window", lambda: None)
    rect, dpi = mgr._compute_shell_rect(123, None, "popover")
    assert dpi == 96
    assert rect == [1920 - 8 - 450, 8, 1920 - 8, 8 + 680]


def test_focus_watch_stop_idempotent():
    mgr = WindowShellManager()
    mgr.stop_focus_watch()
    mgr.stop_focus_watch()
    mgr._inactive_opacity = 192
    assert mgr._inactive_opacity == 192


# ----------------------------------------------------------------------
# Process-aware window detection
# ----------------------------------------------------------------------


def _patch_window_env(monkeypatch, windows, rects, exes, visible=True):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindowVisible", lambda hwnd: visible)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(window_shell, "_enumerate_windows", lambda: list(windows))
    monkeypatch.setattr(window_shell, "_window_rect", lambda hwnd: rects.get(hwnd, []))
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(
        window_shell, "_window_process_exe", lambda hwnd: exes.get(hwnd, "")
    )


def test_find_antigravity_ignores_chrome_browser_and_picks_electron(monkeypatch):
    windows = [
        (263448, "Chrome_WidgetWin_1", "Antigravity × Gemini 顾问 · 本机管理台 - Google Chrome"),
        (1181932, "Chrome_WidgetWin_1", "Windows 11 一键夜间挂机模式脚本 - O..."),
    ]
    rects = {
        263448: [0, 0, 1400, 900],
        1181932: [100, 100, 1100, 800],
    }
    exes = {263448: "chrome.exe", 1181932: "antigravity.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes)
    result = WindowShellManager().find_antigravity_window()
    assert result is not None
    assert result["hwnd"] == 1181932
    assert result["title"].startswith("Windows 11")


def test_find_antigravity_ignores_chrome_antigravity_title_only(monkeypatch):
    windows = [
        (1, "Chrome_WidgetWin_1", "Antigravity - Google Chrome"),
        (2, "Chrome_WidgetWin_1", "Antigravity docs"),
    ]
    rects = {1: [0, 0, 1400, 900], 2: [0, 0, 1400, 900]}
    exes = {1: "chrome.exe", 2: "chrome.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes)
    assert WindowShellManager().find_antigravity_window() is None


def test_find_antigravity_fallback_exe_unknown_skips_google_chrome_title(monkeypatch):
    windows = [
        (10, "Chrome_WidgetWin_1", "Antigravity × Gemini - Google Chrome"),
        (11, "Chrome_WidgetWin_1", "Antigravity"),
    ]
    rects = {10: [0, 0, 1400, 900], 11: [0, 0, 900, 700]}
    exes = {}
    _patch_window_env(monkeypatch, windows, rects, exes)
    result = WindowShellManager().find_antigravity_window()
    assert result is not None
    assert result["hwnd"] == 11


def test_find_antigravity_ignores_small_windows(monkeypatch):
    windows = [
        (20, "Chrome_WidgetWin_1", "Antigravity"),
    ]
    rects = {20: [0, 0, 250, 150]}
    exes = {20: "antigravity.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes)
    assert WindowShellManager().find_antigravity_window() is None


def test_find_gemini_pwa_requires_chrome_exe(monkeypatch):
    windows = [
        (30, "Chrome_WidgetWin_1", "Gemini - Microsoft Edge"),
        (31, "Chrome_WidgetWin_1", "Gemini PWA"),
        (32, "Chrome_WidgetWin_1", "Gemini Chrome"),
    ]
    rects = {
        30: [0, 0, 460, 720],
        31: [10, 10, 470, 730],
        32: [20, 20, 480, 740],
    }
    exes = {30: "msedge.exe", 31: "chrome.exe", 32: "notepad.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes)
    result = WindowShellManager().find_gemini_pwa_window()
    assert result is not None
    assert result["hwnd"] == 31


def test_find_gemini_pwa_skips_non_chrome_gemini_title(monkeypatch):
    windows = [
        (40, "Chrome_WidgetWin_1", "Gemini PWA"),
        (41, "Chrome_WidgetWin_1", "Gemini - Electron"),
    ]
    rects = {40: [0, 0, 460, 720], 41: [0, 0, 460, 720]}
    exes = {40: "msedge.exe", 41: "antigravity.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes)
    assert WindowShellManager().find_gemini_pwa_window() is None


def test_find_gemini_pwa_tracked_requires_valid_exe_and_title(monkeypatch):
    windows = [
        (50, "Chrome_WidgetWin_1", "Gemini PWA"),
        (51, "Chrome_WidgetWin_1", "Gemini PWA - Google Chrome"),
    ]
    rects = {50: [0, 0, 460, 720], 51: [0, 0, 460, 720]}
    exes = {50: "antigravity.exe", 51: "chrome.exe"}
    _patch_window_env(monkeypatch, windows, rects, exes, visible=False)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 50
    assert mgr.find_gemini_pwa_window() is None
    mgr._pwa_hwnd = 51
    assert mgr.find_gemini_pwa_window() is None


def test_window_process_exe_invalid_hwnd_and_non_windows(monkeypatch):
    assert window_shell._window_process_exe(0) == ""
    monkeypatch.setattr(window_shell, "IS_WINDOWS", False)
    assert window_shell._window_process_exe(1234) == ""


# ----------------------------------------------------------------------
# Minimized restore regressions
# ----------------------------------------------------------------------


def test_open_or_focus_restores_minimized_before_position(monkeypatch):
    calls = []
    hwnd = 394902
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda h: True)
    monkeypatch.setattr(
        window_shell._user32,
        "ShowWindow",
        lambda h, cmd: calls.append(("ShowWindow", h, cmd)) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetWindowPos",
        lambda *args: calls.append(("SetWindowPos", args[0])) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetForegroundWindow",
        lambda h: calls.append(("SetForegroundWindow", h)) or True,
    )
    monkeypatch.setattr(window_shell, "_window_rect", lambda h: [10, 20, 470, 740])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_gemini_pwa_window",
        lambda: {"hwnd": hwnd, "rect": [0, 0, 1, 1], "dpi": 96, "title": "Gemini"},
    )
    monkeypatch.setattr(mgr, "apply_shell_appearance", lambda *a, **kw: True)
    monkeypatch.setattr(mgr, "find_antigravity_window", lambda: None)
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda h: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda h: [0, 0, 1920, 1040])

    res = mgr.open_or_focus_pwa(url="https://gemini.google.com/app", activate=True)

    assert res["ok"] is True
    assert res["launched"] is False
    restore_idx = calls.index(("ShowWindow", hwnd, window_shell.SW_RESTORE))
    pos_idx = next(i for i, c in enumerate(calls) if c[0] == "SetWindowPos")
    show_idx = calls.index(("ShowWindow", hwnd, window_shell.SW_SHOW))
    fg_idx = calls.index(("SetForegroundWindow", hwnd))
    assert restore_idx < pos_idx < show_idx < fg_idx


def test_show_shell_restores_minimized_window(monkeypatch):
    calls = []
    hwnd = 777
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda h: h == hwnd)
    monkeypatch.setattr(
        window_shell._user32,
        "ShowWindow",
        lambda h, cmd: calls.append((h, cmd)) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetForegroundWindow",
        lambda h: calls.append(("fg", h)) or True,
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = hwnd

    res = mgr.show_shell(activate=True)

    assert res["ok"] is True
    assert calls[0] == (hwnd, window_shell.SW_RESTORE)
    assert ("fg", hwnd) in calls
    assert (hwnd, window_shell.SW_SHOW) not in calls


def test_show_shell_non_minimized_keeps_show_noactivate(monkeypatch):
    calls = []
    hwnd = 778
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda h: False)
    monkeypatch.setattr(
        window_shell._user32,
        "ShowWindow",
        lambda h, cmd: calls.append((h, cmd)) or True,
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = hwnd

    res = mgr.show_shell(activate=False)

    assert res["ok"] is True
    assert calls == [(hwnd, window_shell.SW_SHOWNOACTIVATE)]


def test_status_minimized_visible_window_reports_not_visible(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(window_shell._user32, "IsWindowVisible", lambda hwnd: True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda hwnd: True)
    monkeypatch.setattr(window_shell, "_window_rect", lambda hwnd: [10, 20, 470, 740])
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 394902
    st = mgr.status()
    assert st == {
        "hwnd": 394902,
        "visible": False,
        "rect": [10, 20, 470, 740],
        "dpi": 96,
        "dock_mode": "popover",
    }


def test_dpi_awareness_prefers_per_monitor_v2(monkeypatch):
    import types

    calls = []

    def set_ctx(ctx):
        calls.append(("ctx", ctx))
        return 1

    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(
            SetProcessDpiAwarenessContext=set_ctx,
            SetProcessDPIAware=lambda: calls.append(("legacy",)) or 1,
        ),
        shcore=types.SimpleNamespace(
            SetProcessDpiAwareness=lambda level: calls.append(("shcore", level)) or 0
        ),
    )
    monkeypatch.setattr(window_shell, "IS_WINDOWS", True)
    monkeypatch.setattr(window_shell.ctypes, "windll", fake_windll, raising=False)

    assert window_shell._ensure_dpi_awareness() is True
    assert len(calls) == 1
    assert calls[0][0] == "ctx"
    assert calls[0][1] is not None


def test_dpi_awareness_falls_through_on_exceptions_or_failure(monkeypatch):
    import types

    def boom(*_args):
        raise OSError("unavailable")

    # 1) v2 raises -> shcore succeeds; legacy not called.
    calls = []
    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(
            SetProcessDpiAwarenessContext=boom,
            SetProcessDPIAware=lambda: calls.append("legacy") or 1,
        ),
        shcore=types.SimpleNamespace(
            SetProcessDpiAwareness=lambda level: calls.append(("shcore", level)) or 0
        ),
    )
    monkeypatch.setattr(window_shell, "IS_WINDOWS", True)
    monkeypatch.setattr(window_shell.ctypes, "windll", fake_windll, raising=False)
    assert window_shell._ensure_dpi_awareness() is True
    assert calls == [("shcore", 2)]

    # 2) v2 raises and shcore raises -> legacy succeeds.
    calls.clear()
    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(
            SetProcessDpiAwarenessContext=boom,
            SetProcessDPIAware=lambda: calls.append("legacy") or 1,
        ),
        shcore=types.SimpleNamespace(SetProcessDpiAwareness=boom),
    )
    monkeypatch.setattr(window_shell.ctypes, "windll", fake_windll, raising=False)
    assert window_shell._ensure_dpi_awareness() is True
    assert calls == ["legacy"]

    # 3) all APIs fail/raise -> returns False without raising.
    calls.clear()
    fake_windll = types.SimpleNamespace(
        user32=types.SimpleNamespace(
            SetProcessDpiAwarenessContext=lambda ctx: 0,
            SetProcessDPIAware=lambda: 0,
        ),
        shcore=types.SimpleNamespace(SetProcessDpiAwareness=lambda level: 1),
    )
    monkeypatch.setattr(window_shell.ctypes, "windll", fake_windll, raising=False)
    assert window_shell._ensure_dpi_awareness() is False

    # 4) missing APIs / missing windll -> returns False without raising.
    fake_windll = types.SimpleNamespace(user32=types.SimpleNamespace())
    monkeypatch.setattr(window_shell.ctypes, "windll", fake_windll, raising=False)
    assert window_shell._ensure_dpi_awareness() is False


def test_status_normal_visible_window_reports_visible(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda hwnd: True)
    monkeypatch.setattr(window_shell._user32, "IsWindowVisible", lambda hwnd: True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda hwnd: False)
    monkeypatch.setattr(window_shell, "_window_rect", lambda hwnd: [10, 20, 470, 740])
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 394902
    st = mgr.status()
    assert st["visible"] is True
    assert st["hwnd"] == 394902



# ----------------------------------------------------------------------
# Phase 2A-4: DWM attributes, custom geometry, state setters, taskbar
# ----------------------------------------------------------------------


def test_apply_dwm_attributes_returns_false_when_not_windows(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    assert window_shell.apply_dwm_attributes(1234) is False
    assert window_shell.apply_dwm_attributes(0, "light") is False


def test_apply_shell_appearance_delegates_theme(monkeypatch):
    calls = []
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell, "_dwmapi", object())
    monkeypatch.setattr(
        window_shell,
        "apply_dwm_attributes",
        lambda hwnd, theme="dark": calls.append((hwnd, theme)) or True,
    )
    mgr = WindowShellManager()
    assert mgr.apply_shell_appearance(99) is True
    assert mgr.apply_shell_appearance(99, "light") is True
    assert calls == [(99, "dark"), (99, "light")]


def test_custom_shell_dimensions_dpi_scaling(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 120)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 4000, 3000])
    mgr = WindowShellManager(shell_width=500, shell_height=720)
    monkeypatch.setattr(mgr, "find_antigravity_window", lambda: None)
    rect, dpi = mgr._compute_shell_rect(123, None, "popover")
    assert dpi == 120
    assert rect[2] - rect[0] == dip_to_px(500, 120)
    assert rect[3] - rect[1] == dip_to_px(720, 120)


def test_shell_dimensions_are_clamped():
    mgr = WindowShellManager(shell_width=100, shell_height=9999)
    assert mgr._shell_width_dip == 380
    assert mgr._shell_height_dip == 1400
    mgr2 = WindowShellManager(shell_width=5000, shell_height=10)
    assert mgr2._shell_width_dip == 900
    assert mgr2._shell_height_dip == 420


def test_dock_right_uses_configured_width_and_ag_height(monkeypatch):
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda hwnd: [0, 0, 1920, 1040])
    mgr = WindowShellManager(shell_width=500)
    monkeypatch.setattr(
        mgr,
        "find_antigravity_window",
        lambda: {"hwnd": 7, "rect": [100, 100, 1500, 900], "dpi": 96, "title": "AG"},
    )
    rect, _dpi = mgr._compute_shell_rect(123, None, "dock_right")
    assert rect == [1000, 100, 1500, 900]


def test_pinned_actions_theme_setters(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    mgr = WindowShellManager()
    assert mgr._pinned is False
    assert mgr._has_open_actions is False
    assert mgr._theme == "dark"
    assert mgr._inactive_opacity == 192
    mgr.set_pinned(True)
    mgr.set_has_open_actions(True)
    assert mgr._pinned is True
    assert mgr._has_open_actions is True
    mgr.set_theme("light")
    assert mgr._theme == "light"
    mgr.set_theme("bogus")
    assert mgr._theme == "dark"


def test_set_theme_applies_when_live_hwnd(monkeypatch):
    calls = []
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 1234
    monkeypatch.setattr(
        mgr,
        "apply_shell_appearance",
        lambda hwnd, theme="dark": calls.append((hwnd, theme)) or True,
    )
    mgr.set_theme("light")
    assert calls == [(1234, "light")]
    mgr.set_theme("auto")
    assert calls[-1] == (1234, "dark")


def test_set_opacity_lower_bound_80(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    mgr = WindowShellManager()
    invalid = mgr.set_opacity(79)
    assert invalid["ok"] is False and "error" in invalid
    ok = mgr.set_opacity(80)
    assert ok["ok"] is False and ok["alpha"] == 80
    assert "error" not in ok
    assert mgr.set_opacity(256)["ok"] is False


def test_is_solid_state_helper():
    assert window_shell._is_solid_state(True, False, False, False) is True
    assert window_shell._is_solid_state(False, True, False, False) is True
    assert window_shell._is_solid_state(False, False, True, False) is True
    assert window_shell._is_solid_state(False, False, False, True) is True
    assert window_shell._is_solid_state(False, False, False, False) is False


def test_start_focus_watch_clamps_opacity(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    mgr = WindowShellManager()
    mgr.start_focus_watch(inactive_opacity=10)
    mgr.stop_focus_watch()
    assert mgr._inactive_opacity == 80
    mgr.start_focus_watch(inactive_opacity=999)
    mgr.stop_focus_watch()
    assert mgr._inactive_opacity == 255


def test_taskbar_only_when_enabled_and_non_windows_noop(monkeypatch):
    mgr = WindowShellManager(shell_hide_taskbar=False)
    mgr._pwa_hwnd = 4321
    assert mgr.restore_taskbar() is False
    assert mgr._hide_taskbar_tab(4321) is False
    monkeypatch.setattr(window_shell, "IS_WINDOWS", False)
    mgr2 = WindowShellManager(shell_hide_taskbar=True)
    mgr2._pwa_hwnd = 4321
    assert mgr2._hide_taskbar_tab(4321) is False
    assert mgr2.restore_taskbar() is False
    mgr2.shutdown()


def test_open_or_focus_non_activate_minimized_uses_show_noactivate(monkeypatch):
    calls = []
    hwnd = 394903
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda h: True)
    monkeypatch.setattr(
        window_shell._user32,
        "ShowWindow",
        lambda h, cmd: calls.append(("ShowWindow", h, cmd)) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetWindowPos",
        lambda *args: calls.append(("SetWindowPos", args[0])) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetForegroundWindow",
        lambda h: calls.append(("SetForegroundWindow", h)) or True,
    )
    monkeypatch.setattr(window_shell, "_window_rect", lambda h: [10, 20, 470, 740])
    mgr = WindowShellManager()
    monkeypatch.setattr(
        mgr,
        "find_gemini_pwa_window",
        lambda: {"hwnd": hwnd, "rect": [0, 0, 1, 1], "dpi": 96, "title": "Gemini"},
    )
    monkeypatch.setattr(mgr, "apply_shell_appearance", lambda *a, **kw: True)
    monkeypatch.setattr(mgr, "find_antigravity_window", lambda: None)
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda h: 96)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda h: [0, 0, 1920, 1040])

    res = mgr.open_or_focus_pwa(url="https://gemini.google.com/app", activate=False)

    assert res["ok"] is True
    show_indices = [i for i, c in enumerate(calls) if c[0] == "ShowWindow"]
    assert len(show_indices) == 2
    assert calls[show_indices[0]] == ("ShowWindow", hwnd, window_shell.SW_SHOWNOACTIVATE)
    assert calls[show_indices[1]] == ("ShowWindow", hwnd, window_shell.SW_SHOWNOACTIVATE)
    pos_idx = next(i for i, c in enumerate(calls) if c[0] == "SetWindowPos")
    assert show_indices[0] < pos_idx < show_indices[1]
    assert not any(c[0] == "SetForegroundWindow" for c in calls)
    assert not any(
        c[0] == "ShowWindow" and c[-1] in (window_shell.SW_RESTORE, window_shell.SW_SHOW)
        for c in calls
    )


def test_show_shell_non_activate_minimized_uses_show_noactivate(monkeypatch):
    calls = []
    hwnd = 779
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsIconic", lambda h: h == hwnd)
    monkeypatch.setattr(
        window_shell._user32,
        "ShowWindow",
        lambda h, cmd: calls.append((h, cmd)) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetForegroundWindow",
        lambda h: calls.append(("fg", h)) or True,
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = hwnd

    res = mgr.show_shell(activate=False)

    assert res["ok"] is True
    assert calls == [(hwnd, window_shell.SW_SHOWNOACTIVATE)]
    assert not any(c[0] == "fg" for c in calls)


def test_position_shell_popover_non_activate_stores_anchor_noactivate(monkeypatch):
    calls = []
    hwnd = 9001
    anchor = {"x": 120.0, "y": 80.0, "width": 240.0, "dpr": 1.25}
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell._user32, "IsWindow", lambda h: True)
    monkeypatch.setattr(
        window_shell._user32,
        "SetWindowPos",
        lambda *args: calls.append(("SetWindowPos", args)) or True,
    )
    monkeypatch.setattr(
        window_shell._user32,
        "SetForegroundWindow",
        lambda h: calls.append(("SetForegroundWindow", h)) or True,
    )
    monkeypatch.setattr(window_shell, "_window_rect", lambda h: [0, 0, 300, 600])
    monkeypatch.setattr(window_shell, "_dpi_for_window", lambda h: 120)
    monkeypatch.setattr(window_shell, "_monitor_work_area", lambda h: [0, 0, 1920, 1040])
    mgr = WindowShellManager()
    mgr._pwa_hwnd = hwnd
    monkeypatch.setattr(mgr, "find_antigravity_window", lambda: None)

    res = mgr.position_shell(anchor=anchor, dock_mode="popover", activate=False)

    assert res["ok"] is True
    assert mgr.get_anchor() == anchor
    pos_calls = [c for c in calls if c[0] == "SetWindowPos"]
    assert len(pos_calls) == 1
    flags = pos_calls[0][1][6]
    assert flags & window_shell.SWP_NOACTIVATE
    assert not any(c[0] == "SetForegroundWindow" for c in calls)



# ----------------------------------------------------------------------
# WinEvent watcher (headless / pure-method behavior)
# ----------------------------------------------------------------------


class _FakeUser32:
    """Minimal stand-in used for watcher tests without a live Win32 API."""

    def __init__(self, **attrs):
        for key, value in attrs.items():
            setattr(self, key, value)

    def __getattr__(self, name):
        return lambda *args, **kwargs: 0


def test_winevent_watcher_safe_noop_without_win32(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", False)
    mgr = WindowShellManager()
    watcher = window_shell._WinEventWatcher(mgr)

    assert watcher.start() is False
    assert watcher.running is False
    watcher.stop()
    watcher._on_event(window_shell.EVENT_SYSTEM_FOREGROUND, 0, 0)
    watcher._on_tick()


def test_winevent_watcher_hook_failure_falls_back(monkeypatch):
    warnings = []
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(window_shell, "_user32", _FakeUser32())
    monkeypatch.setattr(window_shell, "_WINEVENTPROC", lambda fn: fn, raising=False)
    monkeypatch.setattr(
        window_shell,
        "_kernel32",
        _FakeUser32(GetCurrentThreadId=lambda: 42),
        raising=False,
    )
    mgr = WindowShellManager()
    mgr.set_log_hook(warnings.append)
    watcher = window_shell._WinEventWatcher(mgr)

    assert watcher.start() is False
    assert any("hook" in str(w).lower() for w in warnings)
    watcher.stop()


def test_winevent_minimize_flag_and_manual_hide(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell, "_user32", _FakeUser32(IsWindowVisible=lambda h: True)
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._dock_mode = "dock_right"
    mgr._inactive_translucent = False
    events = []
    mgr.hide_shell = lambda: events.append("hide")
    mgr.show_shell = lambda *, activate=False, **kwargs: events.append(("show", activate))
    mgr.position_shell = lambda **kw: events.append("position")
    watcher = window_shell._WinEventWatcher(mgr)

    watcher._on_event(window_shell.EVENT_SYSTEM_MINIMIZESTART, 0, 0)
    assert mgr._hidden_by_ag_minimize is True
    assert events == ["hide"]

    watcher._on_event(window_shell.EVENT_SYSTEM_MINIMIZEEND, 0, 0)
    assert mgr._hidden_by_ag_minimize is False
    assert events[1] == ("show", False)
    assert events[2] == "position"

    # A manual hide clears the flag, so a later minimize-end cannot restore.
    watcher._on_event(window_shell.EVENT_SYSTEM_MINIMIZESTART, 0, 0)
    mgr._hidden_by_ag_minimize = False
    before = len(events)
    watcher._on_event(window_shell.EVENT_SYSTEM_MINIMIZEEND, 0, 0)
    assert len(events) == before


def test_hide_shell_clears_minimize_flag(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell, "_user32", _FakeUser32(ShowWindow=lambda h, c: True)
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._hidden_by_ag_minimize = True

    mgr.hide_shell()

    assert mgr._hidden_by_ag_minimize is False


def test_winevent_locationchange_filters_and_throttles(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell, "_user32", _FakeUser32(IsWindowVisible=lambda h: True)
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._dock_mode = "dock_right"
    mgr._inactive_translucent = False
    repositions = []
    mgr.position_shell = lambda **kw: repositions.append(kw) or {"ok": True}
    mgr.find_antigravity_window = lambda: {"hwnd": 99}
    watcher = window_shell._WinEventWatcher(mgr)

    # Wrong hwnd / non-zero id_object are still filtered out.
    watcher._on_event(window_shell.EVENT_OBJECT_LOCATIONCHANGE, 100, 0)
    watcher._on_event(window_shell.EVENT_OBJECT_LOCATIONCHANGE, 99, 1)
    assert watcher._pending_move is False
    assert repositions == []

    # Leading edge: a valid move repositions on the very next tick after idle.
    watcher._on_event(window_shell.EVENT_OBJECT_LOCATIONCHANGE, 99, 0)
    assert watcher._pending_move is True
    watcher._on_tick()
    assert len(repositions) == 1
    assert repositions[0]["dock_mode"] == "dock_right"
    assert repositions[0]["activate"] is False
    assert watcher._pending_move is False


def test_winevent_locationchange_throttle_window(monkeypatch):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell, "_user32", _FakeUser32(IsWindowVisible=lambda h: True)
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._dock_mode = "dock_right"
    mgr._inactive_translucent = False
    repositions = []
    mgr.position_shell = lambda **kw: repositions.append(kw) or {"ok": True}
    mgr.find_antigravity_window = lambda: {"hwnd": 99}
    watcher = window_shell._WinEventWatcher(mgr)

    assert watcher._next_wait_ms() == 200

    watcher._on_event(window_shell.EVENT_OBJECT_LOCATIONCHANGE, 99, 0)
    assert watcher._pending_move is True
    assert watcher._next_wait_ms() <= 60
    watcher._on_tick()
    assert len(repositions) == 1
    assert watcher._pending_move is False
    assert watcher._next_wait_ms() == 200

    # Repeated events inside the throttle window stay pending, no reposition.
    watcher._on_event(window_shell.EVENT_OBJECT_LOCATIONCHANGE, 99, 0)
    watcher._on_tick()
    assert len(repositions) == 1
    assert watcher._pending_move is True

    # Trailing move applies once _last_reposition_at has aged past the window.
    watcher._last_reposition_at -= 1.0
    watcher._on_tick()
    assert len(repositions) == 2
    assert watcher._pending_move is False


@pytest.mark.parametrize(
    "pinned,has_actions,cursor_inside,fg_dialog,expected",
    [
        (False, False, False, False, 192),
        (True, False, False, False, 255),
        (False, True, False, False, 255),
        (False, False, True, False, 255),
        (False, False, False, True, 255),
    ],
)
def test_refresh_translucency_respects_solid_states(
    monkeypatch, pinned, has_actions, cursor_inside, fg_dialog, expected
):
    monkeypatch.setattr(window_shell, "_WIN_READY", True)
    monkeypatch.setattr(
        window_shell, "_user32", _FakeUser32(IsWindowVisible=lambda h: True)
    )
    monkeypatch.setattr(
        window_shell, "_cursor_in_window_rect", lambda hwnd: cursor_inside
    )
    monkeypatch.setattr(
        window_shell, "_is_foreground_or_owned_dialog", lambda hwnd, fg: fg_dialog
    )
    mgr = WindowShellManager()
    mgr._pwa_hwnd = 4242
    mgr._inactive_translucent = True
    mgr._inactive_opacity = 192
    mgr._current_alpha = 0  # sentinel so any desired alpha triggers set_opacity
    mgr._pinned = pinned
    mgr._has_open_actions = has_actions
    calls = []

    def _set_opacity(alpha):
        calls.append(alpha)
        mgr._current_alpha = alpha
        return {"ok": True}

    mgr.set_opacity = _set_opacity
    watcher = window_shell._WinEventWatcher(mgr)

    watcher._refresh_translucency()

    assert calls == [expected]
    assert mgr._current_alpha == expected
