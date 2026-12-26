"""Win32 ctypes window shell manager for the Gemini PWA popover/dock shell.

All Win32 calls are best-effort and wrapped defensively; on non-Windows
platforms every method degrades to a no-op result instead of raising.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# Win32 constants
SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_RESTORE = 9

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002

MONITOR_DEFAULTTONEAREST = 2

# WinEvent hook constants (values from WinUser.h)
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
WM_QUIT = 0x0012
PM_REMOVE = 0x0001
QS_ALLINPUT = 0x04FF
WAIT_OBJECT_0 = 0x0000
WAIT_TIMEOUT = 0x0102

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36
DWMWCP_ROUND = 2

# DWM color attributes expect COLORREF (0x00BBGGRR).
DWM_CAPTION_COLOR = 0x1C1512  # #12151c
DWM_BORDER_COLOR = 0x362D2A  # #2a2d36
DWM_TEXT_COLOR = 0xEEE8E6  # #e6e8ee
DWM_LIGHT_CAPTION_COLOR = 0xFFFFFF  # #ffffff
DWM_LIGHT_BORDER_COLOR = 0xDED7D0  # #d0d7de
DWM_LIGHT_TEXT_COLOR = 0x28231F  # #1f2328

WORK_AREA_MARGIN = 8


def clamp_rect_to_work_area(
    rect: list[int] | tuple[int, ...],
    work_area: list[int] | tuple[int, ...],
    margin: int = 8,
) -> list[int]:
    """Clamp ``rect`` [l, t, r, b] inside ``work_area`` inset by ``margin``.

    Preserves the requested size when it fits, shrinking only when the rect is
    larger than the available work area and shifting it fully inside.
    """

    try:
        l, t, r, b = (int(round(float(v))) for v in rect)
        wl, wt, wr, wb = (int(round(float(v))) for v in work_area)
    except Exception:
        return [0, 0, 0, 0]
    if wr <= wl or wb <= wt:
        return [l, t, r, b]
    width = max(1, r - l)
    height = max(1, b - t)
    m = max(0, int(margin))
    if (wl + m) > (wr - m) or (wt + m) > (wb - m):
        m = 0
    min_l = wl + m
    min_t = wt + m
    max_r = wr - m
    max_b = wb - m
    max_w = max(1, max_r - min_l)
    max_h = max(1, max_b - min_t)
    width = min(width, max_w)
    height = min(height, max_h)
    if l < min_l:
        l = min_l
    if l + width > max_r:
        l = max_r - width
    if t < min_t:
        t = min_t
    if t + height > max_b:
        t = max_b - height
    return [int(l), int(t), int(l + width), int(t + height)]


def _anchor_screen_point(anchor: Any) -> tuple[int, int] | None:
    """Map a viewport-relative orb anchor to physical screen pixels."""

    if not isinstance(anchor, dict):
        return None
    try:
        x = float(anchor.get("x"))
        y = float(anchor.get("y"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    try:
        dpr = float(anchor.get("dpr", 1.0))
    except (TypeError, ValueError):
        dpr = 1.0
    if not math.isfinite(dpr):
        dpr = 1.0
    dpr = max(1.0, min(4.0, dpr))
    try:
        screen_x = float(anchor.get("screen_x", 0.0) or 0.0)
    except (TypeError, ValueError):
        screen_x = 0.0
    if not math.isfinite(screen_x):
        screen_x = 0.0
    try:
        screen_y = float(anchor.get("screen_y", 0.0) or 0.0)
    except (TypeError, ValueError):
        screen_y = 0.0
    if not math.isfinite(screen_y):
        screen_y = 0.0
    return (
        int(round((screen_x + x) * dpr)),
        int(round((screen_y + y) * dpr)),
    )


def _pick_chrome_main_window(
    candidates: Any,
    launch_pid: int = 0,
    baseline: Any = (),
) -> int:
    """Pick a real Chrome main window, ignoring helper/tiny windows."""

    baseline_hwnds: set[int] = set()
    try:
        for item in baseline or ():
            hwnd_b = _hwnd_int(item)
            if hwnd_b:
                baseline_hwnds.add(hwnd_b)
    except Exception:
        baseline_hwnds = set()
    try:
        launch_pid_i = int(launch_pid or 0)
    except Exception:
        launch_pid_i = 0
    best_hwnd = 0
    best_score = -1
    for candidate in candidates or ():
        hwnd = 0
        cls = ""
        title = ""
        pid = 0
        rect: list[int] | None = None
        if isinstance(candidate, dict):
            hwnd = _hwnd_int(candidate.get("hwnd", candidate.get("handle", 0)))
            cls = str(
                candidate.get("cls")
                or candidate.get("class_name")
                or candidate.get("class")
                or ""
            )
            title = str(candidate.get("title") or "")
            try:
                pid = int(candidate.get("pid", candidate.get("window_pid", 0)) or 0)
            except Exception:
                pid = 0
            raw_rect = candidate.get("rect")
            if isinstance(raw_rect, (list, tuple)) and len(raw_rect) >= 4:
                try:
                    rect = [int(raw_rect[0]), int(raw_rect[1]), int(raw_rect[2]), int(raw_rect[3])]
                except Exception:
                    rect = None
            elif candidate.get("width") is not None or candidate.get("height") is not None:
                try:
                    rect = [0, 0, int(candidate.get("width") or 0), int(candidate.get("height") or 0)]
                except Exception:
                    rect = None
        elif isinstance(candidate, (list, tuple)):
            seq = list(candidate)
            if not seq:
                continue
            hwnd = _hwnd_int(seq[0])
            if len(seq) >= 2:
                cls = str(seq[1] or "")
            if len(seq) >= 3:
                title = str(seq[2] or "")
            if len(seq) >= 5:
                try:
                    pid = int(seq[3] or 0)
                except Exception:
                    pid = 0
                raw_rect = seq[4]
                if isinstance(raw_rect, (list, tuple)) and len(raw_rect) >= 4:
                    try:
                        rect = [int(raw_rect[0]), int(raw_rect[1]), int(raw_rect[2]), int(raw_rect[3])]
                    except Exception:
                        rect = None
            elif len(seq) == 4:
                value = seq[3]
                if isinstance(value, (list, tuple)) and len(value) >= 4:
                    try:
                        rect = [int(value[0]), int(value[1]), int(value[2]), int(value[3])]
                    except Exception:
                        rect = None
                else:
                    try:
                        pid = int(value or 0)
                    except Exception:
                        pid = 0
        else:
            continue
        if not hwnd or hwnd in baseline_hwnds:
            continue
        if cls != "Chrome_WidgetWin_1":
            continue
        if rect is not None:
            width = int(rect[2]) - int(rect[0])
            height = int(rect[3]) - int(rect[1])
            if width < 200 or height < 200:
                continue
        gemini = "gemini" in title.lower()
        pid_match = bool(launch_pid_i and pid == launch_pid_i)
        if pid_match and gemini:
            score = 4
        elif pid_match:
            score = 3
        elif gemini:
            score = 2
        else:
            score = 1
        if score > best_score:
            best_score = score
            best_hwnd = hwnd
    return int(best_hwnd)


def dip_to_px(value_dip: float, dpi: int | float) -> int:
    """Convert device-independent pixels to physical pixels for ``dpi``."""

    try:
        dpi_value = float(dpi)
    except Exception:
        dpi_value = 96.0
    if dpi_value <= 0:
        dpi_value = 96.0
    try:
        return int(round(float(value_dip) * dpi_value / 96.0))
    except Exception:
        return 0


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


if IS_WINDOWS:
    try:
        from ctypes import wintypes

        class _MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM),
                ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD),
                ("pt", _POINT),
            ]

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        _user32 = ctypes.WinDLL("user32", use_last_error=True)
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

        _ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        _user32.EnumWindows.argtypes = [_ENUMPROC, wintypes.LPARAM]
        _user32.EnumWindows.restype = wintypes.BOOL
        _user32.IsWindow.argtypes = [wintypes.HWND]
        _user32.IsWindow.restype = wintypes.BOOL
        _user32.IsWindowVisible.argtypes = [wintypes.HWND]
        _user32.IsWindowVisible.restype = wintypes.BOOL
        _user32.IsIconic.argtypes = [wintypes.HWND]
        _user32.IsIconic.restype = wintypes.BOOL
        _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetClassNameW.restype = ctypes.c_int
        _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        _user32.GetWindowTextLengthW.restype = ctypes.c_int
        _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int
        _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        _user32.GetWindowRect.restype = wintypes.BOOL
        _user32.GetForegroundWindow.argtypes = []
        _user32.GetForegroundWindow.restype = wintypes.HWND
        _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.ShowWindow.restype = wintypes.BOOL
        _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        _user32.SetForegroundWindow.restype = wintypes.BOOL
        if hasattr(_user32, "AttachThreadInput"):
            _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
            _user32.AttachThreadInput.restype = wintypes.BOOL
        if hasattr(_user32, "BringWindowToTop"):
            _user32.BringWindowToTop.argtypes = [wintypes.HWND]
            _user32.BringWindowToTop.restype = wintypes.BOOL
        _user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        _user32.SetWindowPos.restype = wintypes.BOOL
        _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        _user32.MonitorFromWindow.restype = wintypes.HANDLE
        if hasattr(_user32, "MonitorFromPoint"):
            _user32.MonitorFromPoint.argtypes = [_POINT, wintypes.DWORD]
            _user32.MonitorFromPoint.restype = wintypes.HANDLE
        _user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL
        _user32.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND,
            wintypes.COLORREF,
            wintypes.BYTE,
            wintypes.DWORD,
        ]
        _user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        _user32.GetLayeredWindowAttributes.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.COLORREF),
            ctypes.POINTER(wintypes.BYTE),
            ctypes.POINTER(wintypes.DWORD),
        ]
        _user32.GetLayeredWindowAttributes.restype = wintypes.BOOL
        _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        _user32.GetAncestor.restype = wintypes.HWND
        _user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        _user32.GetCursorPos.restype = wintypes.BOOL

        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _kernel32.GetCurrentThreadId.argtypes = []
        _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        _WINEVENTPROC = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        _user32.SetWinEventHook.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            wintypes.HMODULE,
            _WINEVENTPROC,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.UINT,
        ]
        _user32.SetWinEventHook.restype = wintypes.HANDLE
        _user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        _user32.UnhookWinEvent.restype = wintypes.BOOL
        _user32.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        _user32.GetMessageW.restype = wintypes.LONG
        _user32.PeekMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        _user32.PeekMessageW.restype = wintypes.BOOL
        _user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        _user32.TranslateMessage.restype = wintypes.BOOL
        _user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        _user32.DispatchMessageW.restype = ctypes.c_ssize_t
        _user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        _user32.PostThreadMessageW.restype = wintypes.BOOL
        _user32.MsgWaitForMultipleObjects.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.BOOL,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        _user32.MsgWaitForMultipleObjects.restype = wintypes.DWORD

        if hasattr(_user32, "GetWindowLongPtrW"):
            _get_window_long = _user32.GetWindowLongPtrW
            _set_window_long = _user32.SetWindowLongPtrW
            _get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
            _get_window_long.restype = ctypes.c_ssize_t
            _set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            _set_window_long.restype = ctypes.c_ssize_t
        else:
            _get_window_long = _user32.GetWindowLongW
            _set_window_long = _user32.SetWindowLongW
            _get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
            _get_window_long.restype = ctypes.c_long
            _set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            _set_window_long.restype = ctypes.c_long

        _get_dpi_for_window = None
        if hasattr(_user32, "GetDpiForWindow"):
            _get_dpi_for_window = _user32.GetDpiForWindow
            _get_dpi_for_window.argtypes = [wintypes.HWND]
            _get_dpi_for_window.restype = wintypes.UINT

        _dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        _WIN_READY = True
    except Exception:
        _user32 = None
        _dwmapi = None
        _WIN_READY = False
else:
    _user32 = None
    _dwmapi = None
    _WIN_READY = False


# ---------------------------------------------------------------------------
# R7 overlay-proxy: pure helpers (testable without Win32)
# ---------------------------------------------------------------------------

HWND_BOTTOM = 1
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
STARTF_USESHOWWINDOW = 0x00000040

CACHE_SUBDIRS = (
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "GrShaderCache",
)
GEMINI_NOTIF_EXCEPTION = "https://gemini.google.com:443,*"
ENGINE_PID_MARKER_NAME = ".ag_engine_pid"


def _normalize_profile_path(path: Any) -> str:
    try:
        return os.path.normcase(
            os.path.abspath(os.path.expanduser(str(path or "")))
        ).rstrip("\\/")
    except Exception:
        return str(path or "").strip().lower().rstrip("\\/")


def _cmdline_has_profile(cmdline: Any, profile_dir: Any) -> bool:
    target = _normalize_profile_path(profile_dir)
    if not target:
        return False
    for arg in cmdline or []:
        token = str(arg or "").strip().strip('"')
        if token.lower().startswith("--user-data-dir="):
            value = token.split("=", 1)[1].strip().strip('"')
            if _normalize_profile_path(value) == target:
                return True
    return False


R7_LITE_GPU_FLAGS = (
    "--gpu-program-cache-size-kb=1024",
    "--disable-gpu-vsync",
    "--max-tiles-for-interest-area=64",
)
R7_TRIM_FEATURE_DISABLES = (
    "BackForwardCache",
    "SpareRendererForSitePerProcess",
    "Translate",
    "MediaRouter",
    "OptimizationHints",
    "AutofillServerCommunication",
    "InterestFeedContentSuggestions",
    "PaintHolding",
    "AudioServiceOutOfProcess",
)
R7_TRIM_SERVICE_FLAGS = (
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--no-pings",
    "--disable-speech-api",
    "--disable-breakpad",
    "--disable-print-preview",
    "--disable-spell-checking",
    "--disable-translate",
)
# R9: reduce renderer native/image/compositor caches while keeping hardware
# acceleration enabled (verified: gpu_compositing/rasterization/skia_graphite/
# webgl all remain enabled with hardware GPU devices).
R9_LOW_MEMORY_FLAGS = (
    "--enable-low-end-device-mode",
)


def build_r7_chrome_args(
    *,
    exe: str,
    target_url: str,
    profile_dir: str = "",
    profile_mode: str = "isolated",
    channel: str = "chrome",
    offx: int = -32000,
    offy: int = 0,
    gpu_mode: str = "lite",
    renderer_process_limit: int = 2,
    disable_site_isolation: bool = True,
    v8_heap_mb: int = 384,
    background_service_trim: bool = True,
) -> list[str]:
    """Build isolated Chromium launch args (R7 anti-throttle + R9 slimming)."""

    args: list[str] = [str(exe)]
    isolated = str(profile_mode or "") == "isolated"
    if isolated and profile_dir:
        args.append(f"--user-data-dir={profile_dir}")
    args += [
        f"--app={target_url}",
        "--window-size=1280,900",
        f"--window-position={int(offx)},{int(offy)}",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-notifications",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--hide-crash-restore-bubble",
        "--disable-session-crashed-bubble",
    ]
    features = ["CalculateNativeWinOcclusion"]
    if background_service_trim:
        features.extend(R7_TRIM_FEATURE_DISABLES)
    args.append("--disable-features=" + ",".join(features))
    if background_service_trim:
        args.extend(R7_TRIM_SERVICE_FLAGS)
        if isolated:
            args.extend(R9_LOW_MEMORY_FLAGS)
    mode = str(gpu_mode or "lite").strip().lower()
    if mode == "disabled":
        args.append("--disable-gpu")
    elif mode == "lite":
        args.extend(R7_LITE_GPU_FLAGS)
    if isolated:
        try:
            limit = int(renderer_process_limit)
        except Exception:
            limit = 2
        if 1 <= limit <= 8:
            args.append(f"--renderer-process-limit={limit}")
        if disable_site_isolation:
            args.append("--disable-site-isolation-trials")
    try:
        heap = int(v8_heap_mb)
    except Exception:
        heap = 0
    if heap > 0:
        args.append(f"--js-flags=--max-old-space-size={heap}")
    if str(channel or "") == "cft":
        bridge = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "browser_bridge"))
        args.append(f"--disable-extensions-except={bridge}")
        args.append(f"--load-extension={bridge}")
    return args


def _chrome_processes_for_profile(profile_dir: Any) -> list[dict[str, Any]]:
    """Best-effort live browser process lookup for the isolated profile."""

    target = _normalize_profile_path(profile_dir)
    if not target:
        return []
    try:
        import psutil  # type: ignore
    except Exception:
        return []
    found: list[dict[str, Any]] = []
    try:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                info = proc.info or {}
                name = str(info.get("name") or "").lower()
                if not any(tok in name for tok in ("chrome", "msedge", "chromium")):
                    continue
                cmdline = info.get("cmdline")
                if not cmdline:
                    try:
                        cmdline = proc.cmdline()
                    except Exception:
                        continue
                if any(str(a).startswith("--type=") for a in (cmdline or [])):
                    continue
                if _cmdline_has_profile(cmdline, target):
                    found.append({"pid": int(info.get("pid") or proc.pid), "name": name})
            except Exception:
                continue
    except Exception:
        return found
    return found


def _pid_matches_profile(pid: int, profile_dir: Any) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        import psutil  # type: ignore
    except Exception:
        # Without psutil, fall back to the cached marker (still verified by HWND PID).
        return True
    try:
        proc = psutil.Process(int(pid))
        name = str(proc.name() or "").lower()
        if not any(tok in name for tok in ("chrome", "msedge", "chromium")):
            return False
        cmdline = proc.cmdline()
        if any(str(a).startswith("--type=") for a in (cmdline or [])):
            return False
        return _cmdline_has_profile(cmdline, profile_dir)
    except Exception:
        return False


def _engine_pid_marker_path(profile_dir: Any) -> str:
    return os.path.join(str(profile_dir), ENGINE_PID_MARKER_NAME)


def _read_engine_pid_marker(profile_dir: Any) -> int:
    try:
        path = _engine_pid_marker_path(profile_dir)
        if not os.path.isfile(path):
            return 0
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            return int(data.get("pid") or 0)
        return int(raw or 0)
    except Exception:
        return 0


def _write_engine_pid_marker(profile_dir: Any, pid: int) -> bool:
    try:
        if not profile_dir or not pid:
            return False
        os.makedirs(str(profile_dir), exist_ok=True)
        path = _engine_pid_marker_path(profile_dir)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"pid": int(pid), "ts": time.time()}, handle)
        os.replace(tmp, path)
        return True
    except Exception:
        return False



def compute_offscreen_position(
    width: int,
    height: int,
    virtual_rect: Any = None,
    monitor_rects: Any = None,
) -> tuple[int, int]:
    """Return a safe offscreen (x, y) that never equals -32000 or overlaps a monitor."""

    try:
        w = max(1, int(width))
        h = max(1, int(height))
    except Exception:
        w, h = 1280, 900
    monitors: list[tuple[int, int, int, int]] = []
    for rect in (monitor_rects or []):
        try:
            l, t, r, b = (int(v) for v in rect)
            if r > l and b > t:
                monitors.append((l, t, r, b))
        except Exception:
            continue
    vleft = 0
    if virtual_rect:
        try:
            vleft = int(virtual_rect[0])
        except Exception:
            vleft = 0
    min_left = min([m[0] for m in monitors], default=vleft)
    x = min(vleft, min_left) - w - 2000
    y = 0
    for _ in range(32):
        x1, y1, x2, y2 = x, y, x + w, y + h
        overlap = any(
            not (x2 <= m[0] or x1 >= m[2] or y2 <= m[1] or y1 >= m[3])
            for m in monitors
        )
        if not overlap:
            break
        x -= w + 2000
    if x == -32000:
        x -= 1
    return int(x), int(y)


def patch_profile_preferences(profile_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Atomically merge notification/sound/media blocks into Default/Preferences."""

    try:
        default_dir = os.path.join(str(profile_dir), "Default")
        os.makedirs(default_dir, exist_ok=True)
        path = os.path.join(default_dir, "Preferences")
        data: dict[str, Any] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                try:
                    shutil.copyfile(path, path + ".bak")
                except Exception:
                    pass
                data = {}
        profile = data.get("profile")
        if not isinstance(profile, dict):
            profile = {}
            data["profile"] = profile
        dcv = profile.get("default_content_setting_values")
        if not isinstance(dcv, dict):
            dcv = {}
            profile["default_content_setting_values"] = dcv
        dcv["notifications"] = 2
        dcv["sound"] = 2
        # R9: hidden advisor never captures camera/microphone; block by default.
        dcv["media_stream_camera"] = 2
        dcv["media_stream_mic"] = 2
        content_settings = profile.get("content_settings")
        if not isinstance(content_settings, dict):
            content_settings = {}
            profile["content_settings"] = content_settings
        exceptions = content_settings.get("exceptions")
        if not isinstance(exceptions, dict):
            exceptions = {}
            content_settings["exceptions"] = exceptions
        notifications = exceptions.get("notifications")
        if not isinstance(notifications, dict):
            notifications = {}
            exceptions["notifications"] = notifications
        notifications[GEMINI_NOTIF_EXCEPTION] = {
            "last_modified": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "setting": 2,
        }
        # Suppress crash-restore / session-restore popups on the isolated engine.
        profile["exit_type"] = "Normal"
        profile["exited_cleanly"] = True
        session = data.get("session")
        if not isinstance(session, dict):
            session = {}
            data["session"] = session
        session["restore_on_startup"] = 5
        session["startup_urls"] = []
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
        return {"ok": True, "path": path, "patched": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def cleanup_profile_cache(
    profile_dir: str | os.PathLike[str],
    max_bytes: int = 500 * 1024 * 1024,
) -> dict[str, Any]:
    """Remove only known cache directories when total size exceeds max_bytes."""

    try:
        root = str(profile_dir)
        targets = [os.path.join(root, p.replace("/", os.sep)) for p in CACHE_SUBDIRS]

        def _size(path: str) -> int:
            total = 0
            for base, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(base, name))
                    except Exception:
                        pass
            return total

        total = sum(_size(p) for p in targets if os.path.isdir(p))
        if total <= max_bytes:
            return {"ok": True, "cleaned": False, "bytes": total}
        removed: list[str] = []
        for target in targets:
            if os.path.isdir(target):
                try:
                    shutil.rmtree(target)
                    removed.append(target)
                except Exception:
                    pass
        return {"ok": True, "cleaned": True, "bytes": total, "removed": removed}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def apply_hidden_style(hwnd: Any, width: int = 1280, height: int = 900) -> dict[str, Any]:
    """Make an owned HWND offscreen, toolwindow, no-activate, bottom z-order."""

    hwnd_i = _hwnd_int(hwnd)
    if not (_WIN_READY and _user32 is not None and hwnd_i):
        return {"ok": False, "hwnd": hwnd_i}
    try:
        offx, offy = compute_offscreen_position(width, height, _virtual_screen_rect())
        ex = int(_get_window_long(hwnd_i, GWL_EXSTYLE))
        ex = (ex | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW
        _set_window_long(hwnd_i, GWL_EXSTYLE, ex)
        ok = bool(
            _user32.SetWindowPos(
                hwnd_i,
                HWND_BOTTOM,
                offx,
                offy,
                width,
                height,
                SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        )
        return {"ok": ok, "hwnd": hwnd_i, "x": offx, "y": offy}
    except Exception as exc:
        return {"ok": False, "hwnd": hwnd_i, "error": str(exc)}


def apply_visible_style(
    hwnd: Any,
    rect: Any,
    topmost: bool = False,
) -> dict[str, Any]:
    """Restore an owned HWND to a screen rect without ever activating it."""

    hwnd_i = _hwnd_int(hwnd)
    if not (_WIN_READY and _user32 is not None and hwnd_i):
        return {"ok": False, "hwnd": hwnd_i}
    try:
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            left, top, right, bottom = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        else:
            left, top, right, bottom = 100, 100, 1380, 1000
        ex = int(_get_window_long(hwnd_i, GWL_EXSTYLE))
        ex = (ex | WS_EX_APPWINDOW) & ~(WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        _set_window_long(hwnd_i, GWL_EXSTYLE, ex)
        insert_after = HWND_TOPMOST if topmost else HWND_NOTOPMOST
        ok = bool(
            _user32.SetWindowPos(
                hwnd_i,
                insert_after,
                left,
                top,
                max(1, right - left),
                max(1, bottom - top),
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
            )
        )
        return {
            "ok": ok,
            "hwnd": hwnd_i,
            "rect": [left, top, right, bottom],
            "topmost": bool(topmost),
        }
    except Exception as exc:
        return {"ok": False, "hwnd": hwnd_i, "error": str(exc)}


def _activate_window(hwnd: Any) -> bool:
    """Best-effort foreground activation that also works across foreground locks."""

    hwnd_i = _hwnd_int(hwnd)
    if not (_WIN_READY and _user32 is not None and hwnd_i):
        return False
    cur_tid = 0
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
        cur_tid = int(kernel32.GetCurrentThreadId() or 0)
    except Exception:
        cur_tid = 0
    fg_tid = 0
    try:
        fg_hwnd = int(_user32.GetForegroundWindow() or 0)
        if fg_hwnd:
            from ctypes import wintypes
            fg_pid = wintypes.DWORD(0)
            fg_tid = int(
                _user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid)) or 0
            )
    except Exception:
        fg_tid = 0
    attach = getattr(_user32, "AttachThreadInput", None)
    attached = False
    if cur_tid and fg_tid and cur_tid != fg_tid and attach is not None:
        try:
            attached = bool(attach(cur_tid, fg_tid, True))
        except Exception:
            attached = False
    try:
        _user32.SetForegroundWindow(hwnd_i)
    except Exception:
        pass
    try:
        bring = getattr(_user32, "BringWindowToTop", None)
        if bring is not None:
            bring(hwnd_i)
    except Exception:
        pass
    if attached and attach is not None:
        try:
            attach(cur_tid, fg_tid, False)
        except Exception:
            pass
    try:
        return int(_user32.GetForegroundWindow() or 0) == hwnd_i
    except Exception:
        return False


def _foreground_window_hwnd() -> int:
    """Best-effort current foreground HWND (0 when unavailable)."""

    if not (_WIN_READY and _user32 is not None):
        return 0
    try:
        return _hwnd_int(_user32.GetForegroundWindow())
    except Exception:
        return 0


def _ensure_dpi_awareness() -> bool:
    """Best-effort process DPI awareness init; never raises.

    Tries Per-Monitor V2 first, then shcore per-monitor awareness, then the
    legacy system-DPI-aware API. Stops at the first success.
    """

    if not IS_WINDOWS:
        return False
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
    except Exception:
        return False
    try:
        user32 = getattr(windll, "user32", None)
    except Exception:
        user32 = None
    try:
        set_ctx = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if set_ctx is not None:
            pointer_bits = ctypes.sizeof(ctypes.c_void_p) * 8
            context = ctypes.c_void_p((-4) & ((1 << pointer_bits) - 1))
            if set_ctx(context):
                return True
    except Exception:
        pass
    try:
        shcore = getattr(windll, "shcore", None)
        set_awareness = getattr(shcore, "SetProcessDpiAwareness", None)
        if set_awareness is not None and set_awareness(2) == 0:
            return True
    except Exception:
        pass
    try:
        set_legacy = getattr(user32, "SetProcessDPIAware", None)
        if set_legacy is not None and set_legacy():
            return True
    except Exception:
        pass
    return False


if IS_WINDOWS:
    try:
        _ensure_dpi_awareness()
    except Exception:
        pass


def _hwnd_int(hwnd: Any) -> int:
    try:
        if hwnd is None:
            return 0
        return int(hwnd)
    except Exception:
        return 0


def _last_win_error() -> int:
    """Return the last Win32 error captured by ctypes, or 0 if unavailable."""

    try:
        getter = getattr(ctypes, "get_last_error", None)
        if getter is None:
            return 0
        return int(getter())
    except Exception:
        return 0


def is_window_alive(hwnd: Any) -> bool:
    """Return True only when ``hwnd`` is a live Win32 window handle."""

    try:
        hwnd_int = _hwnd_int(hwnd)
        if not (_WIN_READY and _user32 is not None and hwnd_int):
            return False
        return bool(_user32.IsWindow(hwnd_int))
    except Exception:
        return False


def _window_pid(hwnd: Any) -> int:
    """Return the owning process id for ``hwnd``, or 0 on failure."""

    try:
        hwnd_int = _hwnd_int(hwnd)
        if not (_WIN_READY and _user32 is not None and hwnd_int):
            return 0
        from ctypes import wintypes

        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd_int, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _window_rect(hwnd: int) -> list[int]:
    if not (_WIN_READY and hwnd):
        return []
    try:
        rect = _RECT()
        if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:
        pass
    return []


def _window_title(hwnd: int) -> str:
    if not (_WIN_READY and hwnd):
        return ""
    try:
        length = int(_user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value
    except Exception:
        return ""


def _window_class(hwnd: int) -> str:
    if not (_WIN_READY and hwnd):
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, buf, 256)
        return buf.value
    except Exception:
        return ""


def _dpi_for_window(hwnd: int) -> int:
    if not (_WIN_READY and hwnd):
        return 96
    try:
        if _get_dpi_for_window is not None:
            dpi = int(_get_dpi_for_window(hwnd))
            if dpi > 0:
                return dpi
    except Exception:
        pass
    return 96


def _monitor_work_area(hwnd: int) -> list[int] | None:
    if not (_WIN_READY and hwnd):
        return None
    try:
        monitor = _user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if monitor:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                work = info.rcWork
                return [int(work.left), int(work.top), int(work.right), int(work.bottom)]
    except Exception:
        pass
    return None


def _monitor_work_area_for_point(x: int, y: int, hwnd: int = 0) -> list[int] | None:
    """Return rcWork of the monitor containing physical point ``(x, y)``."""

    if _WIN_READY and _user32 is not None:
        try:
            monitor_from_point = getattr(_user32, "MonitorFromPoint", None)
            if monitor_from_point is not None:
                pt = _POINT(int(x), int(y))
                monitor = monitor_from_point(pt, MONITOR_DEFAULTTONEAREST)
                if monitor:
                    info = _MONITORINFO()
                    info.cbSize = ctypes.sizeof(_MONITORINFO)
                    if _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                        work = info.rcWork
                        if int(work.right) > int(work.left) and int(work.bottom) > int(work.top):
                            return [int(work.left), int(work.top), int(work.right), int(work.bottom)]
        except Exception:
            pass
    try:
        return _monitor_work_area(int(hwnd or 0))
    except Exception:
        return None


def _virtual_screen_rect() -> list[int] | None:
    """Return the rect that spans all monitors, or None."""

    if not (_WIN_READY and _user32 is not None):
        return None
    try:
        # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN
        left, top, width, height = (int(_user32.GetSystemMetrics(i)) for i in (76, 77, 78, 79))
        return [left, top, left + width, top + height] if width > 0 and height > 0 else None
    except Exception:
        return None


def _primary_monitor_rect() -> list[int] | None:
    """Return the primary monitor's full rcMonitor rect, or None."""

    if not (_WIN_READY and _user32 is not None):
        return None
    try:
        monitor_from_point = getattr(_user32, "MonitorFromPoint", None)
        if monitor_from_point is not None:
            monitor = monitor_from_point(_POINT(0, 0), MONITOR_DEFAULTTONEAREST)
            if monitor:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    rc = info.rcMonitor
                    if int(rc.right) > int(rc.left) and int(rc.bottom) > int(rc.top):
                        return [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)]
    except Exception:
        pass
    try:
        width = int(_user32.GetSystemMetrics(0))
        height = int(_user32.GetSystemMetrics(1))
        if width > 100 and height > 100:
            return [0, 0, width, height]
    except Exception:
        pass
    return None


BROWSER_EXE_NAMES = frozenset(
    {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe"}
)


_PROC_EXE_DLLS: tuple[Any, Any] | None = None


def _get_proc_exe_dlls() -> tuple[Any, Any]:
    global _PROC_EXE_DLLS
    if _PROC_EXE_DLLS is not None:
        return _PROC_EXE_DLLS
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    _PROC_EXE_DLLS = (user32, kernel32)
    return _PROC_EXE_DLLS


def _window_process_exe(hwnd: int) -> str:
    """Return lowercase exe basename for ``hwnd``'s process, or ``""``."""

    if not IS_WINDOWS:
        return ""
    handle = None
    kernel32 = None
    try:
        hwnd_int = _hwnd_int(hwnd)
        if not hwnd_int:
            return ""
        from ctypes import wintypes

        user32, kernel32 = _get_proc_exe_dlls()
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd_int, ctypes.byref(pid))
        if not pid.value:
            return ""
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        path = ""
        for buf_len in (1024, 32768):
            size = wintypes.DWORD(buf_len)
            buf = ctypes.create_unicode_buffer(buf_len)
            if kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            ):
                path = buf.value
                break
            if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
                return ""
        if not path:
            return ""
        return path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    except Exception:
        return ""
    finally:
        if handle and kernel32 is not None:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _enumerate_windows() -> list[tuple[int, str, str]]:
    """Return [(hwnd, class_name, title)] for all top-level windows."""

    if not _WIN_READY:
        return []
    result: list[tuple[int, str, str]] = []
    try:
        callback_type = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t
        )
        if IS_WINDOWS and "wintypes" in globals():
            callback_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )

        def _cb(hwnd: Any, _lparam: Any) -> bool:
            hwnd_i = _hwnd_int(hwnd)
            if hwnd_i:
                result.append((hwnd_i, _window_class(hwnd_i), _window_title(hwnd_i)))
            return True

        cb = callback_type(_cb)
        _user32.EnumWindows(cb, 0)
    except Exception:
        pass
    return result


def apply_dwm_attributes(hwnd: int, theme: str = "dark") -> bool:
    """Best-effort DWM dark/light titlebar, corners and colors; never raises."""

    hwnd = _hwnd_int(hwnd)
    if not (_WIN_READY and _dwmapi is not None and hwnd):
        return False
    light = str(theme or "").strip().lower() == "light"
    ok = False
    try:
        dark = ctypes.c_int(0 if light else 1)
        for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            try:
                hr = _dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)
                )
                if hr == 0:
                    ok = True
            except Exception:
                pass
        corner = ctypes.c_int(DWMWCP_ROUND)
        try:
            if (
                _dwmapi.DwmSetWindowAttribute(
                    hwnd,
                    DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(corner),
                    ctypes.sizeof(corner),
                )
                == 0
            ):
                ok = True
        except Exception:
            pass
        if light:
            colors = (
                (DWMWA_CAPTION_COLOR, DWM_LIGHT_CAPTION_COLOR),
                (DWMWA_BORDER_COLOR, DWM_LIGHT_BORDER_COLOR),
                (DWMWA_TEXT_COLOR, DWM_LIGHT_TEXT_COLOR),
            )
        else:
            colors = (
                (DWMWA_CAPTION_COLOR, DWM_CAPTION_COLOR),
                (DWMWA_BORDER_COLOR, DWM_BORDER_COLOR),
                (DWMWA_TEXT_COLOR, DWM_TEXT_COLOR),
            )
        for attr, color in colors:
            try:
                val = ctypes.c_uint32(color)
                if (
                    _dwmapi.DwmSetWindowAttribute(
                        hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
                    )
                    == 0
                ):
                    ok = True
            except Exception:
                pass
        try:
            if _user32 is not None:
                _user32.SetWindowPos(
                    hwnd,
                    0,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
        except Exception:
            pass
    except Exception:
        return False
    return ok


def _is_foreground_or_owned_dialog(hwnd: int, fg: int) -> bool:
    """True if fg is hwnd or an owned dialog of the same process as hwnd."""

    try:
        hwnd_int = _hwnd_int(hwnd)
        fg_int = _hwnd_int(fg)
        if not (hwnd_int and fg_int and _WIN_READY and _user32 is not None):
            return False
        if fg_int == hwnd_int:
            return True
        owner = _hwnd_int(_user32.GetAncestor(fg_int, 3))
        if owner != hwnd_int:
            return False
        from ctypes import wintypes

        fg_pid = wintypes.DWORD(0)
        hwnd_pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(fg_int, ctypes.byref(fg_pid))
        _user32.GetWindowThreadProcessId(hwnd_int, ctypes.byref(hwnd_pid))
        return int(fg_pid.value) != 0 and int(fg_pid.value) == int(hwnd_pid.value)
    except Exception:
        return False


def _cursor_in_window_rect(hwnd: int) -> bool:
    """True if the cursor is inside hwnd's window rect; best-effort False."""

    try:
        hwnd_int = _hwnd_int(hwnd)
        if not (hwnd_int and _WIN_READY and _user32 is not None):
            return False
        pt = _POINT()
        if not _user32.GetCursorPos(ctypes.byref(pt)):
            return False
        rect = _window_rect(hwnd_int)
        if not rect or len(rect) < 4:
            return False
        x = int(pt.x)
        y = int(pt.y)
        return rect[0] <= x < rect[2] and rect[1] <= y < rect[3]
    except Exception:
        return False


def _is_solid_state(
    pinned: bool,
    has_open_actions: bool,
    pointer_solid: bool,
    foreground_or_owned_dialog: bool,
) -> bool:
    """Pure helper: shell must stay fully opaque when any solid condition holds."""

    return bool(pinned or has_open_actions or pointer_solid or foreground_or_owned_dialog)


def _taskbar_tab_op(hwnd: int, hide: bool) -> bool:
    """Best-effort ITaskbarList DeleteTab/AddTab via ctypes; never raises."""

    if not IS_WINDOWS:
        return False
    hwnd_int = _hwnd_int(hwnd)
    if not hwnd_int:
        return False
    ole32 = None
    com_initialized = False
    obj = ctypes.c_void_p()
    try:
        from ctypes import wintypes
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        def _make_guid(raw: str) -> _GUID:
            guid = _GUID()
            ctypes.memmove(ctypes.byref(guid), uuid.UUID(raw).bytes_le, 16)
            return guid

        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        hr_com = ole32.CoInitializeEx(None, 0x2)
        unsigned_hr = int(hr_com) & 0xFFFFFFFF
        if unsigned_hr in (0, 1):
            com_initialized = True
        clsid = _make_guid("56FDF344-FD6D-11d0-958A-006097C9A090")
        iid = _make_guid("56FDF342-FD6D-11d0-958A-006097C9A090")
        hr = ole32.CoCreateInstance(
            ctypes.cast(ctypes.byref(clsid), ctypes.c_void_p),
            None,
            1,
            ctypes.cast(ctypes.byref(iid), ctypes.c_void_p),
            ctypes.byref(obj),
        )
        if int(hr) != 0 or not obj.value:
            return False
        vtable_ptr = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0]
        entries = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))
        release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(entries[2])
        hr_init_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(entries[3])
        add_tab_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p
        )(entries[4])
        delete_tab_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p
        )(entries[5])
        try:
            hr_init_fn(obj)
        except Exception:
            pass
        fn = delete_tab_fn if hide else add_tab_fn
        result = fn(obj, ctypes.c_void_p(hwnd_int))
        try:
            release_fn(obj)
        except Exception:
            pass
        return int(result) == 0
    except Exception:
        return False
    finally:
        if com_initialized and ole32 is not None:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


class _WinEventWatcher:
    """Win32 WinEvent-hook watcher for the PWA dock shell.

    Runs a dedicated daemon thread with a Win32 message pump. Every Win32 call
    is guarded by ``_WIN_READY`` so this is a safe no-op off Windows. When the
    hooks cannot be installed, ``WindowShellManager``'s polling loop stays the
    fallback.
    """

    _TICK_SECONDS = 0.2
    _MOVE_THROTTLE_SECONDS = 0.06

    def __init__(self, owner: Any) -> None:
        self._owner = owner
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._hooks: list[Any] = []
        self._callbacks: list[Any] = []
        self._last_reposition_at = 0.0
        self._pending_move = False
        self._last_hover_at = 0.0
        self._cached_ag_hwnd = 0
        self._cached_ag_hwnd_at = 0.0

    @property
    def running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def start(self) -> bool:
        """Start the watcher; return True only when a hook is active."""
        if not (_WIN_READY and _user32 is not None):
            return False
        with self._owner._lock:
            if self.running:
                return True
            self._stop = threading.Event()
            self._hooks = []
            self._callbacks = []
            self._thread_id = 0
            thread = threading.Thread(
                target=self._loop,
                args=(self._stop,),
                name="window-shell-winevent",
                daemon=True,
            )
            self._thread = thread
        thread.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and self._thread.is_alive():
            if self._hooks or self._thread_id:
                break
            time.sleep(0.005)
        return bool(self._hooks)

    def stop(self) -> None:
        stop_event = self._stop
        thread = self._thread
        thread_id = self._thread_id
        with self._owner._lock:
            self._stop = None
            self._thread = None
        if stop_event is not None:
            stop_event.set()
        if thread_id and _WIN_READY and _user32 is not None:
            try:
                _user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        self._unhook()

    def _unhook(self) -> None:
        if _WIN_READY and _user32 is not None:
            for hook in self._hooks:
                try:
                    _user32.UnhookWinEvent(hook)
                except Exception:
                    pass
        self._hooks = []

    def _warn(self, message: str) -> None:
        hook = getattr(self._owner, "_log_hook", None)
        if callable(hook):
            try:
                hook(message)
            except Exception:
                pass

    def _loop(self, stop_event: threading.Event) -> None:
        if not (_WIN_READY and _user32 is not None):
            return
        try:
            self._thread_id = int(_kernel32.GetCurrentThreadId())
        except Exception:
            self._thread_id = 0
        self._install_hooks()
        if not self._hooks:
            self._warn("WinEvent hooks unavailable; using focus polling fallback")
            return
        msg = _MSG()
        while not stop_event.is_set():
            try:
                wait = _user32.MsgWaitForMultipleObjects(
                    0, None, False, self._next_wait_ms(), QS_ALLINPUT
                )
            except Exception:
                wait = WAIT_TIMEOUT
            if wait == WAIT_TIMEOUT:
                self._on_tick()
                continue
            if wait != WAIT_OBJECT_0:
                self._on_tick()
                continue
            # A message is queued, so GetMessageW will not block here.
            try:
                got = _user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
            except Exception:
                got = -1
            if got <= 0:  # WM_QUIT (0) or error (-1)
                break
            try:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            except Exception:
                pass
            while not stop_event.is_set():
                try:
                    if not _user32.PeekMessageW(
                        ctypes.byref(msg), 0, 0, 0, PM_REMOVE
                    ):
                        break
                except Exception:
                    break
                if msg.message == WM_QUIT:
                    stop_event.set()
                    break
                try:
                    _user32.TranslateMessage(ctypes.byref(msg))
                    _user32.DispatchMessageW(ctypes.byref(msg))
                except Exception:
                    pass
            self._on_tick()
        self._unhook()

    def _install_hooks(self) -> None:
        if not (_WIN_READY and _user32 is not None):
            return
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS

        def _proc(_hook, event, hwnd, id_object, _id_child, _thread, _time):
            try:
                self._on_event(int(event), _hwnd_int(hwnd), int(id_object))
            except Exception:
                pass

        try:
            callback = _WINEVENTPROC(_proc)
        except Exception:
            return
        self._callbacks = [callback]  # keep the callback alive for the hook lifetime
        for event_id in (
            EVENT_SYSTEM_FOREGROUND,
            EVENT_OBJECT_LOCATIONCHANGE,
            EVENT_SYSTEM_MINIMIZESTART,
            EVENT_SYSTEM_MINIMIZEEND,
        ):
            try:
                handle = _user32.SetWinEventHook(
                    event_id, event_id, 0, callback, 0, 0, flags
                )
            except Exception:
                handle = 0
            if handle:
                self._hooks.append(handle)
            else:
                self._warn("SetWinEventHook failed for event 0x%04X" % event_id)

    def _on_event(self, event: int, hwnd: int, id_object: int) -> None:
        owner = self._owner
        if event == EVENT_SYSTEM_FOREGROUND:
            self._refresh_translucency()
        elif event == EVENT_OBJECT_LOCATIONCHANGE:
            if id_object != 0:
                return
            now_mono = time.monotonic()
            cached = self._cached_ag_hwnd
            if cached and (now_mono - self._cached_ag_hwnd_at) < 5.0:
                valid = True
                if _WIN_READY:
                    try:
                        valid = bool(_user32.IsWindow(cached))
                    except Exception:
                        valid = False
                if valid:
                    if hwnd == cached:
                        self._pending_move = True
                    return
                self._cached_ag_hwnd = 0
            elif not cached and self._cached_ag_hwnd_at > 0.0 and (now_mono - self._cached_ag_hwnd_at) < 2.0:
                return
            try:
                ag = owner.find_antigravity_window()
            except Exception:
                ag = None
            ag_hwnd = _hwnd_int(ag.get("hwnd")) if ag else 0
            self._cached_ag_hwnd = ag_hwnd
            self._cached_ag_hwnd_at = now_mono
            if not ag_hwnd or hwnd != ag_hwnd:
                return
            self._pending_move = True
        elif event == EVENT_SYSTEM_MINIMIZESTART:
            if getattr(owner, "_silent_mode", False):
                return
            if owner._dock_mode != "dock_right":
                return
            shell_hwnd = _hwnd_int(owner._pwa_hwnd)
            if not (
                _WIN_READY and shell_hwnd and _user32.IsWindowVisible(shell_hwnd)
            ):
                return
            try:
                owner.hide_shell()
            except Exception:
                pass
            owner._hidden_by_ag_minimize = True
        elif event == EVENT_SYSTEM_MINIMIZEEND:
            if getattr(owner, "_silent_mode", False):
                owner._hidden_by_ag_minimize = False
                return
            if not getattr(owner, "_hidden_by_ag_minimize", False):
                return
            owner._hidden_by_ag_minimize = False
            try:
                owner.show_shell(activate=False, trigger_source="winevent_restore")
            except Exception:
                pass
            self._reposition()

    def _next_wait_ms(self) -> int:
        """Message-pump timeout, shortened while a move is pending."""

        base = int(self._TICK_SECONDS * 1000)
        if not self._pending_move:
            return base
        remaining = self._MOVE_THROTTLE_SECONDS - (
            time.monotonic() - self._last_reposition_at
        )
        return max(10, min(base, int(max(0.0, remaining) * 1000)))

    def _on_tick(self) -> None:
        owner = self._owner
        now = time.monotonic()
        if self._pending_move and (
            now - self._last_reposition_at >= self._MOVE_THROTTLE_SECONDS
        ):
            self._pending_move = False
            self._last_reposition_at = now
            self._reposition()
        if not owner._inactive_translucent:
            return
        if (now - self._last_hover_at) < self._TICK_SECONDS:
            return
        self._last_hover_at = now
        shell_hwnd = _hwnd_int(owner._pwa_hwnd)
        if not (_WIN_READY and shell_hwnd and _user32.IsWindowVisible(shell_hwnd)):
            return
        try:
            fg = _hwnd_int(_user32.GetForegroundWindow())
        except Exception:
            return
        if not _is_foreground_or_owned_dialog(shell_hwnd, fg):
            self._refresh_translucency()

    def _refresh_translucency(self) -> None:
        owner = self._owner
        if not owner._inactive_translucent:
            try:
                owner.set_opacity(255)
            except Exception:
                pass
            return
        shell_hwnd = _hwnd_int(owner._pwa_hwnd)
        if not (_WIN_READY and shell_hwnd and _user32.IsWindowVisible(shell_hwnd)):
            return
        try:
            fg = _hwnd_int(_user32.GetForegroundWindow())
            fg_dialog = _is_foreground_or_owned_dialog(shell_hwnd, fg)
        except Exception:
            fg_dialog = False
        try:
            pointer_solid = bool(_cursor_in_window_rect(shell_hwnd))
        except Exception:
            pointer_solid = False
        solid = _is_solid_state(
            bool(getattr(owner, "_pinned", False)),
            bool(getattr(owner, "_has_open_actions", False)),
            pointer_solid,
            fg_dialog,
        )
        desired = 255 if solid else owner._inactive_opacity
        if desired != owner._current_alpha:
            try:
                owner.set_opacity(desired)
            except Exception:
                pass

    def _reposition(self) -> None:
        owner = self._owner
        if owner._dock_mode != "dock_right":
            return
        shell_hwnd = _hwnd_int(owner._pwa_hwnd)
        if not (_WIN_READY and shell_hwnd and _user32.IsWindowVisible(shell_hwnd)):
            return
        try:
            owner.position_shell(
                anchor=None,
                dock_mode="dock_right",
                topmost=owner._topmost,
                activate=False,
                trigger_source="winevent_dock_reposition",
            )
        except Exception:
            pass


class WindowShellManager:
    """Manage the Gemini PWA window as an external popover/dock shell."""

    POPOVER_WIDTH_DIP = 460
    POPOVER_HEIGHT_DIP = 720
    DOCK_WIDTH_DIP = 460

    def __init__(
        self,
        *,
        chrome_executable: str = "",
        shell_width: int = 450,
        shell_height: int = 680,
        shell_hide_taskbar: bool = False,
        log_hook: Any = None,
        config: Any = None,
        dialog_shell_mode: str | None = None,
        shell_auto_show: bool | None = None,
        shell_topmost: bool | None = None,
        shell_dock_follow: str | None = None,
        shell_profile_mode: str | None = None,
        shell_user_data_dir: str | None = None,
        shell_browser_channel: str | None = None,
        shell_hidden_mode: str | None = None,
        shell_block_notifications: bool | None = None,
        shell_gpu_mode: str | None = None,
        shell_renderer_process_limit: int | None = None,
        shell_disable_site_isolation: bool | None = None,
        shell_v8_heap_mb: int | None = None,
        shell_background_service_trim: bool | None = None,
    ) -> None:
        self._chrome_executable = chrome_executable or ""
        # --- R7 overlay-proxy option resolution ---------------------------
        def _opt(name: str, given: Any, fallback: Any) -> Any:
            if given is not None:
                return given
            if config is not None:
                return getattr(config, name, fallback)
            return fallback

        r7_active = config is not None or dialog_shell_mode is not None or any(
            value is not None
            for value in (
                shell_auto_show, shell_topmost, shell_dock_follow,
                shell_profile_mode, shell_user_data_dir, shell_browser_channel,
                shell_hidden_mode, shell_block_notifications,
                shell_gpu_mode, shell_renderer_process_limit,
                shell_disable_site_isolation, shell_v8_heap_mb,
                shell_background_service_trim,
            )
        )
        self._r7_active = bool(r7_active)
        self._dialog_shell_mode = str(_opt("dialog_shell_mode", dialog_shell_mode, "pwa_shell"))
        self._shell_auto_show = bool(_opt("shell_auto_show", shell_auto_show, False))
        self._r7_topmost = bool(_opt("shell_topmost", shell_topmost, True))
        self._shell_dock_follow = str(_opt("shell_dock_follow", shell_dock_follow, "visible_only"))
        self._shell_profile_mode = str(_opt("shell_profile_mode", shell_profile_mode, "isolated"))
        self._shell_user_data_dir = str(_opt("shell_user_data_dir", shell_user_data_dir, ""))
        self._shell_browser_channel = str(_opt("shell_browser_channel", shell_browser_channel, "auto"))
        self._shell_hidden_mode = str(_opt("shell_hidden_mode", shell_hidden_mode, "offscreen_toolwindow"))
        self._shell_block_notifications = bool(
            _opt("shell_block_notifications", shell_block_notifications, True)
        )
        gpu_mode = str(_opt("shell_gpu_mode", shell_gpu_mode, "lite") or "lite").strip().lower()
        self._shell_gpu_mode = gpu_mode if gpu_mode in ("disabled", "lite", "full") else "lite"
        try:
            self._shell_renderer_process_limit = max(
                1, min(8, int(_opt("shell_renderer_process_limit", shell_renderer_process_limit, 2)))
            )
        except Exception:
            self._shell_renderer_process_limit = 2
        self._shell_disable_site_isolation = bool(
            _opt("shell_disable_site_isolation", shell_disable_site_isolation, True)
        )
        try:
            self._shell_v8_heap_mb = max(
                0, min(2048, int(_opt("shell_v8_heap_mb", shell_v8_heap_mb, 384)))
            )
        except Exception:
            self._shell_v8_heap_mb = 384
        self._shell_background_service_trim = bool(
            _opt("shell_background_service_trim", shell_background_service_trim, True)
        )
        self._silent_mode = self._r7_active and self._dialog_shell_mode == "overlay_proxy"
        self._window_visibility = "stopped"
        self._launched_pid = 0
        self._visible_rect: list[int] | None = None
        self._pre_show_fg_hwnd = 0
        # ---
        self._log_hook = log_hook
        self._trigger_log_last: dict[tuple[str, str, str, str], float] = {}
        self._pwa_hwnd = 0
        self._pwa_pid = 0
        self._last_dead_hwnd = 0
        self._last_dead_log_at = 0.0
        self._dock_mode = "popover"
        self._topmost = self._r7_topmost
        self._current_alpha = 255
        self._lock = threading.RLock()
        self._engine_lock = threading.Lock()
        self._focus_stop: threading.Event | None = None
        self._focus_thread: threading.Thread | None = None
        self._inactive_opacity = 192
        self._inactive_translucent = True
        self._hidden_by_ag_minimize = False
        self._winevent_watcher: _WinEventWatcher | None = None
        try:
            width = max(380, min(900, int(shell_width)))
        except Exception:
            width = 450
        try:
            height = max(420, min(1400, int(shell_height)))
        except Exception:
            height = 680
        self._shell_width_dip = width
        self._shell_height_dip = height
        self._hide_taskbar = bool(shell_hide_taskbar)
        self._taskbar_hidden = False
        self._pinned = False
        self._has_open_actions = False
        self._theme = "dark"
        self._pointer_inside = False
        self._pointer_left_at = 0.0
        self._anchor: dict[str, Any] | None = None

    # ---- R7 overlay-proxy: silent engine + explicit-only windows ---------

    def _record_trigger_event(
        self,
        action: str,
        *,
        trigger_source: str = "",
        explicit_user_action: bool = False,
        outcome: str = "ok",
        reason: str = "",
        extra: dict[str, Any] | None = None,
        throttle_seconds: float = 0.0,
    ) -> None:
        """Log window-shell trigger-source events without ever raising."""
        try:
            now = time.monotonic()
            src = str(trigger_source or "unspecified")[:120]
            key = (str(action)[:80], src, str(outcome)[:40], str(reason)[:120])
            throttle = max(0.0, float(throttle_seconds or 0.0))
            if throttle > 0.0:
                last = self._trigger_log_last.get(key)
                if last is not None and (now - last) < throttle:
                    return
                if len(self._trigger_log_last) > 256:
                    self._trigger_log_last.clear()
                self._trigger_log_last[key] = now
            try:
                pid = int(getattr(self, "_pwa_pid", 0) or 0)
            except Exception:
                pid = 0
            detail: dict[str, Any] = {
                "action": key[0],
                "trigger_source": src,
                "explicit_user_action": bool(explicit_user_action),
                "outcome": key[2],
                "reason": key[3],
                "silent_mode": bool(self._silent_mode),
                "window_visibility": str(getattr(self, "_window_visibility", "unknown")),
                "hwnd": _hwnd_int(getattr(self, "_pwa_hwnd", 0)),
                "pid": pid,
                "thread": threading.current_thread().name,
            }
            if isinstance(extra, dict):
                for k, value in list(extra.items())[:12]:
                    ek = str(k)[:40]
                    if not ek or ek in detail:
                        continue
                    if isinstance(value, bool) or isinstance(value, int):
                        detail[ek] = value
                    elif isinstance(value, float):
                        detail[ek] = round(value, 3)
                    elif value is not None:
                        detail[ek] = str(value)[:160]
            hook = self._log_hook
            if hook is not None:
                try:
                    hook("window_shell_trigger", detail)
                    return
                except Exception:
                    pass
            print(
                "[window_shell] trigger action=%s source=%s explicit=%s outcome=%s reason=%s silent=%s vis=%s hwnd=%s pid=%s"
                % (
                    detail["action"],
                    detail["trigger_source"],
                    detail["explicit_user_action"],
                    detail["outcome"],
                    detail["reason"],
                    detail["silent_mode"],
                    detail["window_visibility"],
                    detail["hwnd"],
                    detail["pid"],
                )
            )
        except Exception:
            pass

    def _silent_guard(
        self,
        explicit_user_action: bool,
        *,
        action: str = "unknown",
        trigger_source: str = "",
    ) -> dict[str, Any] | None:
        """Block implicit focus/show/topmost/dock calls in silent overlay mode."""
        if self._silent_mode:
            if not bool(explicit_user_action) and not self._shell_auto_show:
                self._record_trigger_event(
                    action,
                    trigger_source=trigger_source,
                    explicit_user_action=explicit_user_action,
                    outcome="blocked",
                    reason="silent_guard",
                    throttle_seconds=5.0,
                )
                return {"ok": False, "skipped": "silent_guard"}
            if self._shell_auto_show and not bool(explicit_user_action):
                outcome, reason = "allowed_auto_show", "shell_auto_show"
            else:
                outcome, reason = "allowed_explicit", "explicit_user_action"
            self._record_trigger_event(
                action,
                trigger_source=trigger_source,
                explicit_user_action=explicit_user_action,
                outcome=outcome,
                reason=reason,
            )
        return None

    def window_visibility(self) -> str:
        with self._lock:
            return str(self._window_visibility)

    def _r7_profile_dir(self) -> str:
        if self._shell_user_data_dir:
            return os.path.abspath(os.path.expanduser(self._shell_user_data_dir))
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(local, "AgAdvisor", "browser_profile")

    @staticmethod
    def _cft_executable_works(path: str) -> bool:
        """Return True when a CfT binary exists and answers --version cleanly."""
        if not path or not os.path.isfile(path):
            return False
        try:
            proc = subprocess.run(
                [path, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            return False
        if proc.returncode != 0:
            return False
        text = f"{proc.stdout or ''} {proc.stderr or ''}".strip()
        return bool(text) and (any(ch.isdigit() for ch in text) or "chrome" in text.lower())

    @staticmethod
    def _find_cft_executable() -> str:
        candidates = [
            os.environ.get("CHROME_FOR_TESTING_EXECUTABLE", ""),
            shutil.which("chrome-for-testing") or "",
        ]
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.extend(
                [
                    os.path.join(local, "AgAdvisor", "cft", "chrome-win64", "chrome.exe"),
                    os.path.join(local, "Google", "Chrome for Testing", "chrome-win64", "chrome.exe"),
                    os.path.join(local, "Google", "Chrome for Testing", "chrome.exe"),
                ]
            )
        for path in candidates:
            if path and os.path.isfile(path):
                lowered = os.path.abspath(path).lower()
                if (
                    "chrome for testing" in lowered
                    or "chrome-for-testing" in lowered
                    or "cft" in lowered
                ) and WindowShellManager._cft_executable_works(path):
                    return os.path.abspath(path)
        return ""

    @staticmethod
    def _find_edge_executable() -> str:
        candidates = [
            os.environ.get("EDGE_EXECUTABLE", ""),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return os.path.abspath(path)
        return ""

    def _r7_browser_channel(self) -> tuple[str, str]:
        """Return (executable, channel); auto: configured/chrome -> cft -> chrome -> edge."""
        channel = self._shell_browser_channel
        configured = str(self._chrome_executable or "")
        chrome = self.detect_chrome_executable() if channel in ("auto", "chrome") else None
        cft = self._find_cft_executable() if channel in ("auto", "cft") else None
        edge = self._find_edge_executable() if channel in ("auto", "edge") else None
        if channel == "cft":
            return (cft or "", "cft")
        if channel == "edge":
            return (edge or "", "edge")
        if channel == "chrome":
            return (configured or chrome or "", "chrome")
        if configured:
            return (configured, "chrome")
        if cft:
            return (cft, "cft")
        if chrome:
            return (chrome, "chrome")
        return (edge or "", "edge")

    @staticmethod
    def _r7_visible_rect(anchor: Any, work_area: Any = None) -> list[int]:
        default_rect = [100, 100, 1380, 1000]
        valid_work: list[int] | None = None
        if isinstance(work_area, (list, tuple)) and len(work_area) >= 4:
            try:
                wl, wt, wr, wb = (int(round(float(v))) for v in work_area[:4])
                if wr > wl and wb > wt:
                    valid_work = [wl, wt, wr, wb]
            except Exception:
                valid_work = None
        point = _anchor_screen_point(anchor)
        if point is None:
            rect = default_rect
            if valid_work is not None:
                return clamp_rect_to_work_area(rect, valid_work, WORK_AREA_MARGIN)
            return rect
        ax, ay = point
        width, height, gap = 1280, 900, 16
        if valid_work is not None:
            wl, wt, wr, wb = valid_work
            center_x = (wl + wr) / 2.0
            center_y = (wt + wb) / 2.0
            if ax >= center_x:
                right = ax - gap
                left = right - width
            else:
                left = ax + gap
                right = left + width
            if ay >= center_y:
                bottom = ay - gap
                top = bottom - height
            else:
                top = ay + gap
                bottom = top + height
            return clamp_rect_to_work_area([left, top, right, bottom], valid_work, WORK_AREA_MARGIN)
        if ax >= width and ay >= height:
            return [ax - gap - width, ay - gap - height, ax - gap, ay - gap]
        return [ax + gap, ay + gap, ax + gap + width, ay + gap + height]

    def _r7_apply_hidden(self, hwnd: int) -> dict[str, Any]:
        result = apply_hidden_style(hwnd)
        if self._shell_hidden_mode == "sw_hide" and _WIN_READY and _user32 is not None:
            try:
                _user32.ShowWindow(hwnd, SW_HIDE)
            except Exception:
                pass
        return result

    def _release_stolen_hidden_foreground(
        self,
        hwnd: int,
        *,
        prior_fg: int = 0,
        explicit_user_action: bool = False,
        helper_pid: int = 0,
    ) -> bool:
        """Release Windows foreground if a silently hidden engine stole it.

        Chromium can briefly activate its first app window during startup even
        with STARTUPINFO(SW_HIDE). Return focus to the previously active window,
        then restore the offscreen no-activate engine window. Explicit user
        actions are never modified.
        """

        if explicit_user_action or not (_WIN_READY and _user32 is not None):
            return False
        engine_hwnd = _hwnd_int(hwnd)
        if not engine_hwnd:
            return False
        fg = _foreground_window_hwnd()
        if not fg:
            return False
        engine_pid = _window_pid(engine_hwnd) or int(helper_pid or 0)
        fg_pid = 0 if fg == engine_hwnd else _window_pid(fg)
        if fg != engine_hwnd and not (engine_pid and fg_pid == engine_pid):
            return False
        released = False
        try:
            _user32.ShowWindow(engine_hwnd, SW_HIDE)
            released = True
        except Exception:
            pass
        prior_hwnd = _hwnd_int(prior_fg)
        if (
            released
            and prior_hwnd
            and prior_hwnd != engine_hwnd
            and is_window_alive(prior_hwnd)
            and _window_pid(prior_hwnd) != engine_pid
        ):
            try:
                _activate_window(prior_hwnd)
            except Exception:
                pass
        if self._shell_hidden_mode != "sw_hide":
            try:
                _user32.ShowWindow(engine_hwnd, SW_SHOWNOACTIVATE)
            except Exception:
                pass
        if _foreground_window_hwnd() == engine_hwnd:
            try:
                _user32.ShowWindow(engine_hwnd, SW_HIDE)
            except Exception:
                pass
        return released

    @staticmethod
    def _pick_chrome_main_window(
        candidates: Any, launch_pid: int = 0, baseline: Any = ()
    ) -> int:
        return _pick_chrome_main_window(candidates, launch_pid, baseline)

    def _engine_profile_dir(self) -> str:
        if self._shell_profile_mode == "isolated":
            try:
                return self._r7_profile_dir()
            except Exception:
                return ""
        return ""

    def _profile_engine_pids(self) -> list[int]:
        profile = self._engine_profile_dir()
        pids: list[int] = []
        if profile:
            try:
                for item in _chrome_processes_for_profile(profile):
                    try:
                        pid = int(item.get("pid") if isinstance(item, dict) else item)
                    except Exception:
                        continue
                    if pid > 0 and pid not in pids:
                        pids.append(pid)
            except Exception:
                pass
            try:
                marker = _read_engine_pid_marker(profile)
            except Exception:
                marker = 0
            if marker and marker not in pids and _pid_matches_profile(marker, profile):
                pids.append(marker)
        with self._lock:
            tracked = int(self._launched_pid or 0)
        if tracked and tracked not in pids:
            if not profile or _pid_matches_profile(tracked, profile):
                pids.append(tracked)
        return pids

    def _adopt_engine_window(self, hwnd_i: int, pid: int) -> int:
        with self._lock:
            self._pwa_hwnd = int(hwnd_i)
            self._pwa_pid = int(pid or 0)
            if self._window_visibility != "visible_on_demand":
                self._window_visibility = "hidden_ready"
        return int(hwnd_i)

    def _find_existing_hidden_engine_window(self) -> int:
        """Adopt an isolated-profile Gemini window (visible or hidden), or legacy hidden window."""

        with self._lock:
            tracked = _hwnd_int(self._pwa_hwnd)
        if tracked and is_window_alive(tracked):
            tracked_cls = _window_class(tracked)
            if tracked_cls in ("", "Chrome_WidgetWin_1"):
                return 0
        profile_pids = set(self._profile_engine_pids())
        primary = _primary_monitor_rect()
        try:
            windows = _enumerate_windows()
        except Exception:
            return 0
        fallback: tuple[int, int] | None = None
        for hwnd, cls, title in windows:
            hwnd_i = _hwnd_int(hwnd)
            if not hwnd_i or cls != "Chrome_WidgetWin_1":
                continue
            if not is_window_alive(hwnd_i):
                continue
            pid = _window_pid(hwnd_i)
            if profile_pids and pid in profile_pids:
                rect = _window_rect(hwnd_i)
                if len(rect) >= 4 and (rect[2] - rect[0]) >= 200 and (rect[3] - rect[1]) >= 200:
                    return self._adopt_engine_window(hwnd_i, pid)
                continue
            if "gemini" not in str(title or "").lower():
                continue
            rect = _window_rect(hwnd_i)
            ex = 0
            try:
                get_long = globals().get("_get_window_long")
                if get_long is not None:
                    ex = int(get_long(hwnd_i, GWL_EXSTYLE))
            except Exception:
                ex = 0
            hidden_ex = bool(ex & WS_EX_TOOLWINDOW) and bool(ex & WS_EX_NOACTIVATE)
            outside = False
            if len(rect) >= 4:
                if primary is not None:
                    outside = (
                        rect[2] <= primary[0] or rect[0] >= primary[2]
                        or rect[3] <= primary[1] or rect[1] >= primary[3]
                    )
                else:
                    outside = rect[2] <= 0 or rect[3] <= 0 or rect[0] < -200 or rect[1] < -200
            if hidden_ex or outside:
                if profile_pids and pid not in profile_pids:
                    continue
                fallback = (hwnd_i, pid)
                break
        if fallback is not None:
            return self._adopt_engine_window(fallback[0], fallback[1])
        return 0

    def ensure_background_engine(
        self,
        url: str,
        *,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        if not self._silent_mode:
            result: dict[str, Any] = {
                "ok": False,
                "launched": False,
                "hwnd": 0,
                "hidden": True,
                "skipped": "not_overlay_proxy",
            }
        else:
            with self._engine_lock:
                result = self._ensure_background_engine_locked(
                    url, explicit_user_action=explicit_user_action
                )
        self._log_background_engine_result(
            result,
            explicit_user_action=explicit_user_action,
            trigger_source=trigger_source,
        )
        return result

    def _log_background_engine_result(
        self,
        result: Any,
        *,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> None:
        data = result if isinstance(result, dict) else {}
        ok = bool(data.get("ok"))
        skipped = str(data.get("skipped") or "")
        hidden = bool(data.get("hidden", True))
        if skipped == "silent_guard":
            outcome, reason = "blocked", skipped
        elif skipped:
            outcome, reason = "skipped", skipped
        elif not ok:
            outcome = "failed"
            reason = str(data.get("error") or "background_engine_failed")
        elif bool(data.get("launched")):
            outcome = "background_launched"
            reason = "hidden" if hidden else "visible_on_demand"
        else:
            outcome = "background_adopted"
            reason = "hidden" if hidden else "visible_on_demand"
        try:
            result_pid = int(data.get("pid") or 0)
        except Exception:
            result_pid = 0
        extra = {
            "ok": ok,
            "launched": bool(data.get("launched")),
            "hidden": hidden,
            "skipped": skipped,
            "result_hwnd": _hwnd_int(data.get("hwnd") or 0),
            "result_pid": result_pid,
            "result_window_visibility": str(data.get("window_visibility") or ""),
        }
        self._record_trigger_event(
            "ensure_background_engine",
            trigger_source=trigger_source,
            explicit_user_action=explicit_user_action,
            outcome=outcome,
            reason=reason,
            extra=extra,
            throttle_seconds=2.0 if outcome in ("blocked", "skipped") else 0.0,
        )

    def _ensure_background_engine_locked(
        self, url: str, *, explicit_user_action: bool = False
    ) -> dict[str, Any]:
        """Launch (or re-hide) the isolated background browser silently."""
        if not self._silent_mode:
            return {"ok": False, "launched": False, "hwnd": 0, "hidden": True,
                    "skipped": "not_overlay_proxy"}
        target_url = str(url or "https://gemini.google.com/app")
        with self._lock:
            tracked_hwnd = _hwnd_int(self._pwa_hwnd)
            tracked_pid = int(self._launched_pid or 0)
        valid_tracked = False
        hwnd = 0
        if tracked_hwnd and is_window_alive(tracked_hwnd):
            pid_ok = (not tracked_pid) or (_window_pid(tracked_hwnd) == tracked_pid)
            if pid_ok:
                cls = _window_class(tracked_hwnd)
                if cls in ("", "Chrome_WidgetWin_1"):
                    valid_tracked = True
                    hwnd = tracked_hwnd
                else:
                    replacement = self._find_existing_hidden_engine_window()
                    if not replacement and tracked_pid:
                        candidates: list[tuple[Any, ...]] = []
                        try:
                            for h_i, c_i, t_i in _enumerate_windows():
                                if c_i != "Chrome_WidgetWin_1":
                                    continue
                                p_i = _window_pid(h_i)
                                if p_i != tracked_pid:
                                    continue
                                candidates.append((h_i, c_i, t_i, p_i, _window_rect(h_i)))
                        except Exception:
                            candidates = []
                        replacement = _pick_chrome_main_window(candidates, tracked_pid, ())
                    if replacement:
                        hwnd = replacement
                        valid_tracked = True
                        with self._lock:
                            self._pwa_hwnd = hwnd
                            self._pwa_pid = _window_pid(hwnd) or tracked_pid
                    else:
                        with self._lock:
                            self._pwa_hwnd = 0
                            self._pwa_pid = 0
        if valid_tracked and hwnd:
            with self._lock:
                if self._window_visibility == "visible_on_demand":
                    return {"ok": True, "launched": False, "hwnd": hwnd,
                            "hidden": False, "window_visibility": "visible_on_demand"}
                self._r7_apply_hidden(hwnd)
                self._window_visibility = "hidden_ready"
                self._release_stolen_hidden_foreground(
                    hwnd, explicit_user_action=explicit_user_action
                )
            return {"ok": True, "launched": False, "hwnd": hwnd, "hidden": True,
                    "window_visibility": "hidden_ready"}

        adopted = self._find_existing_hidden_engine_window()
        if adopted:
            with self._lock:
                if self._window_visibility == "visible_on_demand":
                    return {"ok": True, "launched": False, "hwnd": adopted,
                            "hidden": False, "window_visibility": "visible_on_demand"}
                self._r7_apply_hidden(adopted)
                self._window_visibility = "hidden_ready"
                self._release_stolen_hidden_foreground(
                    adopted, explicit_user_action=explicit_user_action
                )
            return {"ok": True, "launched": False, "hwnd": adopted, "hidden": True,
                    "window_visibility": "hidden_ready"}

        # R10: if the isolated profile already has a browser process but its
        # window is not mapped yet, never spawn a duplicate Chrome singleton
        # (which would forward and surface a visible window). Wait briefly.
        existing_pids = self._profile_engine_pids()
        if existing_pids:
            wait_deadline = time.monotonic() + float(getattr(self, "_ENGINE_WAIT_SECONDS", 2.0))
            adopted_existing = 0
            while time.monotonic() < wait_deadline:
                adopted_existing = self._find_existing_hidden_engine_window()
                if adopted_existing:
                    break
                time.sleep(0.1)
            if adopted_existing:
                with self._lock:
                    if self._window_visibility == "visible_on_demand":
                        return {"ok": True, "launched": False, "hwnd": adopted_existing,
                                "hidden": False, "window_visibility": "visible_on_demand",
                                "adopted_existing_process": True}
                    self._r7_apply_hidden(adopted_existing)
                    self._window_visibility = "hidden_ready"
                    self._release_stolen_hidden_foreground(
                        adopted_existing, explicit_user_action=explicit_user_action
                    )
                return {"ok": True, "launched": False, "hwnd": adopted_existing, "hidden": True,
                        "window_visibility": "hidden_ready",
                        "adopted_existing_process": True}
            if not explicit_user_action:
                return {
                    "ok": True, "launched": False, "hwnd": 0, "hidden": True,
                    "skipped": "engine_process_existing", "pids": existing_pids,
                }

        profile_dir = self._r7_profile_dir()
        if self._shell_profile_mode == "isolated":
            if self._shell_block_notifications:
                patch_profile_preferences(profile_dir)
            cleanup_profile_cache(profile_dir)
        exe, channel = self._r7_browser_channel()
        if not exe:
            return {"ok": False, "launched": False, "hwnd": 0, "hidden": True,
                    "error": "browser_not_found"}
        offx, offy = compute_offscreen_position(1280, 900, _virtual_screen_rect())
        args = build_r7_chrome_args(
            exe=exe,
            target_url=target_url,
            profile_dir=profile_dir,
            profile_mode=self._shell_profile_mode,
            channel=channel,
            offx=offx,
            offy=offy,
            gpu_mode=self._shell_gpu_mode,
            renderer_process_limit=self._shell_renderer_process_limit,
            disable_site_isolation=self._shell_disable_site_isolation,
            v8_heap_mb=self._shell_v8_heap_mb,
            background_service_trim=self._shell_background_service_trim,
        )
        prior_fg = _foreground_window_hwnd() if not explicit_user_action else 0
        baseline = {h for h, _cls, _title in _enumerate_windows()}
        try:
            startupinfo = None
            if IS_WINDOWS:
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= STARTF_USESHOWWINDOW
                # Start hidden: SW_SHOWNOACTIVATE still lets Chromium activate its
                # first app window on Windows (focus flicker). Show it offscreen
                # with SW_SHOWNOACTIVATE only after WS_EX_NOACTIVATE is applied.
                startupinfo.wShowWindow = SW_HIDE
            proc = subprocess.Popen(args, startupinfo=startupinfo)
            launch_pid = int(getattr(proc, "pid", 0) or 0)
        except Exception as exc:
            return {"ok": False, "launched": False, "hwnd": 0, "hidden": True,
                    "error": str(exc)}
        if self._shell_profile_mode == "isolated":
            _write_engine_pid_marker(profile_dir, launch_pid)
        new_hwnd = 0
        blank_hwnd = 0
        blank_seen_at: float | None = None
        hidden_applied_hwnd = 0
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            candidates: list[tuple[int, str, str, int, list[int]]] = []
            try:
                for hwnd_i, cls, title in _enumerate_windows():
                    if hwnd_i in baseline:
                        continue
                    if cls != "Chrome_WidgetWin_1":
                        continue
                    candidates.append((hwnd_i, cls, title, _window_pid(hwnd_i), _window_rect(hwnd_i)))
            except Exception:
                candidates = []
            picked = _pick_chrome_main_window(candidates, launch_pid, baseline)
            if picked:
                if picked != hidden_applied_hwnd:
                    try:
                        self._r7_apply_hidden(picked)
                    except Exception:
                        pass
                    self._release_stolen_hidden_foreground(
                        picked,
                        prior_fg=prior_fg,
                        explicit_user_action=explicit_user_action,
                        helper_pid=launch_pid,
                    )
                    if (
                        self._shell_hidden_mode != "sw_hide"
                        and _WIN_READY
                        and _user32 is not None
                    ):
                        try:
                            _user32.ShowWindow(picked, SW_SHOWNOACTIVATE)
                        except Exception:
                            pass
                    hidden_applied_hwnd = picked
                picked_title = ""
                for hwnd_i, _cls, title, _pid, _rect in candidates:
                    if int(hwnd_i) == int(picked):
                        picked_title = str(title or "")
                        break
                if picked_title.strip():
                    new_hwnd = picked
                    break
                now = time.monotonic()
                if blank_hwnd != picked:
                    blank_hwnd = picked
                    blank_seen_at = now
                elif blank_seen_at is not None and (now - blank_seen_at) >= 0.5:
                    new_hwnd = picked
                    break
            else:
                blank_hwnd = 0
                blank_seen_at = None
                hidden_applied_hwnd = 0
            time.sleep(0.15)
        if not new_hwnd:
            return {"ok": True, "launched": True, "hwnd": 0, "hidden": True,
                    "skipped": "hwnd_not_found", "pid": launch_pid}
        actual_pid = _window_pid(new_hwnd) or launch_pid
        if self._shell_profile_mode == "isolated":
            _write_engine_pid_marker(profile_dir, actual_pid)
        with self._lock:
            self._pwa_hwnd = new_hwnd
            self._pwa_pid = actual_pid
            self._launched_pid = actual_pid
            if self._window_visibility == "visible_on_demand":
                vis = "visible_on_demand"
                hidden = False
            else:
                vis = "hidden_ready"
                self._window_visibility = "hidden_ready"
                self._r7_apply_hidden(new_hwnd)
                self._release_stolen_hidden_foreground(
                    new_hwnd,
                    prior_fg=prior_fg,
                    explicit_user_action=explicit_user_action,
                    helper_pid=actual_pid,
                )
                hidden = True
        return {"ok": True, "launched": True, "hwnd": new_hwnd,
                "hidden": hidden, "pid": actual_pid, "window_visibility": vis}

    def show_web_window(
        self,
        *,
        explicit_user_action: bool = False,
        anchor: dict[str, Any] | None = None,
        activate: bool = False,
        url: str | None = None,
        topmost: bool | None = None,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="show_web_window",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        target_url = str(url or "https://gemini.google.com/app")
        with self._lock:
            hwnd = _hwnd_int(self._pwa_hwnd)
            cached_rect = list(self._visible_rect) if self._visible_rect else None
        if not hwnd or not is_window_alive(hwnd):
            launched = self.ensure_background_engine(
                target_url,
                explicit_user_action=bool(explicit_user_action),
                trigger_source=trigger_source or "show_web_window_launch",
            )
            hwnd = _hwnd_int(launched.get("hwnd") or 0)
            if not hwnd:
                return {"ok": False, "hwnd": 0, "hidden": True,
                        "error": "background_engine_unavailable", "engine": launched}
        work_area: list[int] | None = None
        if isinstance(anchor, dict):
            point = _anchor_screen_point(anchor)
            if point is not None:
                work_area = _monitor_work_area_for_point(point[0], point[1], hwnd)
            if work_area is None:
                work_area = _monitor_work_area(hwnd)
            rect = self._r7_visible_rect(anchor, work_area)
        else:
            work_area = _monitor_work_area(hwnd)
            if cached_rect:
                rect = cached_rect
                if work_area:
                    rect = clamp_rect_to_work_area(rect, work_area, WORK_AREA_MARGIN)
            else:
                rect = self._r7_visible_rect(None, work_area)
        want_topmost = self._r7_topmost if topmost is None else bool(topmost)
        result = apply_visible_style(hwnd, rect, topmost=want_topmost)
        apply_ok = bool(isinstance(result, dict) and result.get("ok"))
        if not apply_ok:
            with self._lock:
                current_visibility = str(self._window_visibility)
            failure = dict(result) if isinstance(result, dict) else {"ok": False, "hwnd": hwnd}
            failure["ok"] = False
            if not failure.get("error"):
                failure["error"] = "apply_visible_style_failed"
            failure["window_visibility"] = current_visibility
            if self._silent_mode:
                self._record_trigger_event(
                    "show_web_window",
                    trigger_source=trigger_source or "show_web_window",
                    explicit_user_action=explicit_user_action,
                    outcome="failed",
                    reason=str(failure["error"]),
                    extra={
                        "hwnd": hwnd,
                        "topmost": want_topmost,
                        "activate": bool(activate),
                    },
                )
            return failure
        if _WIN_READY and _user32 is not None:
            try:
                show_cmd = SW_SHOWNOACTIVATE
                try:
                    if _user32.IsIconic(hwnd):
                        show_cmd = SW_RESTORE
                except Exception:
                    show_cmd = SW_SHOWNOACTIVATE
                _user32.ShowWindow(hwnd, show_cmd)
            except Exception:
                pass
        if activate and explicit_user_action:
            try:
                if _WIN_READY and _user32 is not None:
                    fg_before = _foreground_window_hwnd()
                    eng_pid = _window_pid(hwnd)
                    if (
                        fg_before
                        and fg_before != hwnd
                        and not (eng_pid and _window_pid(fg_before) == eng_pid)
                    ):
                        with self._lock:
                            self._pre_show_fg_hwnd = _hwnd_int(fg_before)
            except Exception:
                pass
            try:
                _activate_window(hwnd)
            except Exception:
                pass
        with self._lock:
            self._window_visibility = "visible_on_demand"
            self._visible_rect = list(result.get("rect") or rect)
            self._topmost = want_topmost
        if self._silent_mode:
            self._record_trigger_event(
                "show_web_window",
                trigger_source=trigger_source or "show_web_window",
                explicit_user_action=explicit_user_action,
                outcome="shown",
                reason=(
                    "explicit_activate"
                    if (activate and explicit_user_action)
                    else "shown_no_activate"
                ),
                extra={
                    "hwnd": hwnd,
                    "topmost": want_topmost,
                    "activate": bool(activate and explicit_user_action),
                    "rect": list(result.get("rect") or rect),
                },
            )
        return {**result, "window_visibility": "visible_on_demand"}

    def hide_web_window(self, *, explicit_user_action: bool = False) -> dict[str, Any]:
        with self._lock:
            hwnd = _hwnd_int(self._pwa_hwnd)
            prior_fg = _hwnd_int(self._pre_show_fg_hwnd)
            self._pre_show_fg_hwnd = 0
        if not hwnd or not is_window_alive(hwnd):
            with self._lock:
                self._window_visibility = "stopped"
            return {"ok": True, "hwnd": 0, "hidden": True, "idempotent": True,
                    "window_visibility": "stopped"}
        result = self._r7_apply_hidden(hwnd)
        try:
            self._release_stolen_hidden_foreground(
                hwnd, prior_fg=prior_fg, explicit_user_action=False
            )
        except Exception:
            pass
        try:
            self.stop_focus_watch()
        except Exception:
            pass
        with self._lock:
            self._window_visibility = "hidden_ready"
            self._topmost = False
        return {**result, "window_visibility": "hidden_ready"}

    def sync_dock(
        self,
        *,
        anchor: dict[str, Any] | None = None,
        dock_mode: str = "popover",
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="sync_dock",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        if self._silent_mode and self._window_visibility != "visible_on_demand":
            self._record_trigger_event(
                "sync_dock",
                trigger_source=trigger_source,
                explicit_user_action=explicit_user_action,
                outcome="blocked",
                reason="not_visible_on_demand",
                throttle_seconds=5.0,
            )
            return {"ok": False, "skipped": "silent_guard"}
        return self.position_shell(
            anchor=anchor,
            dock_mode=dock_mode,
            topmost=self._r7_topmost,
            activate=False,
            explicit_user_action=explicit_user_action,
            trigger_source=trigger_source or "sync_dock",
        )

    def set_log_hook(self, hook: Any) -> None:
        self._log_hook = hook

    def set_anchor(self, anchor: dict[str, Any] | None) -> None:
        with self._lock:
            self._anchor = dict(anchor) if isinstance(anchor, dict) else None

    def get_anchor(self) -> dict[str, Any] | None:
        with self._lock:
            anchor = self._anchor
            return dict(anchor) if isinstance(anchor, dict) else None

    def _log_dead_hwnd(self, hwnd: int, reason: str) -> None:
        """Log an invalid PWA hwnd once per transition or at most every 60s."""

        try:
            hwnd_int = _hwnd_int(hwnd)
            now = time.monotonic()
            if (
                hwnd_int == self._last_dead_hwnd
                and (now - self._last_dead_log_at) < 60.0
            ):
                return
            self._last_dead_hwnd = hwnd_int
            self._last_dead_log_at = now
            try:
                pid = int(self._pwa_pid or 0)
            except Exception:
                pid = 0
            detail = {
                "hwnd": hwnd_int,
                "last_error": _last_win_error(),
                "pid": pid,
                "reason": str(reason),
            }
            hook = self._log_hook
            if hook is not None:
                try:
                    hook("window_shell_invalid_hwnd", detail)
                    return
                except Exception:
                    pass
            print(
                "[window_shell] invalid_hwnd hwnd=%s pid=%s last_error=%s reason=%s"
                % (
                    detail["hwnd"],
                    detail["pid"],
                    detail["last_error"],
                    detail["reason"],
                )
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Discovery helpers
    # ------------------------------------------------------------------

    def detect_chrome_executable(self) -> str | None:
        if self._chrome_executable:
            try:
                if os.path.isfile(self._chrome_executable):
                    return self._chrome_executable
            except Exception:
                pass
        candidates: list[str] = []
        try:
            for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                base = os.environ.get(env_key)
                if base:
                    candidates.append(
                        os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
                    )
        except Exception:
            pass
        candidates.append(
            "C:/Program Files/Google/Chrome/Application/chrome.exe"
        )
        candidates.append(
            "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"
        )
        try:
            for name in ("chrome", "chrome.exe", "google-chrome", "google-chrome-stable"):
                found = shutil.which(name)
                if found:
                    candidates.append(found)
        except Exception:
            pass
        for candidate in candidates:
            try:
                if candidate and os.path.isfile(candidate):
                    return candidate
            except Exception:
                continue
        return None

    def find_antigravity_window(self) -> dict[str, Any] | None:
        if not _WIN_READY:
            return None
        try:
            best: dict[str, Any] | None = None
            best_score: tuple[int, int] | None = None
            for hwnd, cls, title in _enumerate_windows():
                if not title or "google chrome" in title.lower():
                    continue
                try:
                    if not _user32.IsWindowVisible(hwnd):
                        continue
                except Exception:
                    continue
                rect = _window_rect(hwnd)
                if not rect:
                    continue
                width = rect[2] - rect[0]
                height = rect[3] - rect[1]
                if width < 300 or height < 200:
                    continue
                exe = _window_process_exe(hwnd)
                if exe in BROWSER_EXE_NAMES:
                    continue
                low_exe = exe.lower()
                low_title = title.lower()
                if "antigravity" in low_exe:
                    tier = 3
                elif cls.startswith("Chrome_WidgetWin") and (
                    (exe and exe not in BROWSER_EXE_NAMES)
                    or "electron" in low_exe
                    or "electron" in low_title
                ):
                    tier = 2
                elif "antigravity" in low_title:
                    tier = 1
                else:
                    continue
                info = {
                    "hwnd": hwnd,
                    "rect": rect,
                    "dpi": _dpi_for_window(hwnd),
                    "title": title,
                }
                area = max(0, width) * max(0, height)
                score = (tier, area)
                if best_score is None or score > best_score:
                    best = info
                    best_score = score
            return best
        except Exception:
            return None

    def _is_gemini_pwa_title(self, title: str) -> bool:
        if not title:
            return False
        low = title.lower()
        if "google chrome" in low:
            return False
        return "gemini" in low

    def find_gemini_pwa_window(self) -> dict[str, Any] | None:
        if not _WIN_READY:
            return None
        try:
            windows = [
                (hwnd, cls, title)
                for hwnd, cls, title in _enumerate_windows()
                if cls == "Chrome_WidgetWin_1" or cls.startswith("Chrome_WidgetWin")
            ]
            # Prefer the tracked hwnd if still valid.
            tracked = self._pwa_hwnd
            if tracked:
                for hwnd, _cls, title in windows:
                    if hwnd == tracked:
                        try:
                            if not _user32.IsWindow(hwnd):
                                continue
                            exe = _window_process_exe(hwnd)
                            if exe and exe != "chrome.exe":
                                continue
                            if "google chrome" in (title or "").lower():
                                continue
                            rect = _window_rect(hwnd)
                            if rect:
                                return {
                                    "hwnd": hwnd,
                                    "rect": rect,
                                    "dpi": _dpi_for_window(hwnd),
                                    "title": title,
                                }
                        except Exception:
                            pass
            for hwnd, _cls, title in windows:
                if not self._is_gemini_pwa_title(title):
                    continue
                exe = _window_process_exe(hwnd)
                if exe and exe != "chrome.exe":
                    continue
                rect = _window_rect(hwnd)
                if not rect:
                    continue
                return {
                    "hwnd": hwnd,
                    "rect": rect,
                    "dpi": _dpi_for_window(hwnd),
                    "title": title,
                }
            return None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Appearance / geometry
    # ------------------------------------------------------------------

    def apply_shell_appearance(self, hwnd: int, theme: str = "dark") -> bool:
        """Best-effort DWM appearance for the shell; never fails open."""

        return apply_dwm_attributes(hwnd, theme)

    def _compute_shell_rect(
        self,
        hwnd: int,
        anchor: dict[str, Any] | None,
        dock_mode: str,
    ) -> tuple[list[int], int]:
        dpi = _dpi_for_window(hwnd)
        work = _monitor_work_area(hwnd) or [0, 0, 1280, 720]
        ag = self.find_antigravity_window()
        ag_rect = ag["rect"] if ag else None

        if dock_mode == "dock_right":
            width = dip_to_px(self._shell_width_dip, dpi)
            if ag_rect:
                rect = [ag_rect[2] - width, ag_rect[1], ag_rect[2], ag_rect[3]]
            else:
                rect = [
                    work[2] - WORK_AREA_MARGIN - width,
                    work[1] + WORK_AREA_MARGIN,
                    work[2] - WORK_AREA_MARGIN,
                    work[3] - WORK_AREA_MARGIN,
                ]
            return clamp_rect_to_work_area(rect, work, margin=WORK_AREA_MARGIN), dpi

        width = dip_to_px(self._shell_width_dip, dpi)
        height = dip_to_px(self._shell_height_dip, dpi)
        gap = dip_to_px(8, dpi)
        rect: list[int] | None = None

        if anchor:
            try:
                dpr = float(anchor.get("dpr") or 1.0)
            except Exception:
                dpr = 1.0
            if dpr <= 0:
                dpr = 1.0
            try:
                ax = float(anchor.get("x") or 0.0)
                ay = float(anchor.get("y") or 0.0)
                aw = float(anchor.get("width") or 0.0)
            except Exception:
                ax = ay = aw = 0.0
            base_l = ag_rect[0] if ag_rect else work[0]
            base_t = ag_rect[1] if ag_rect else work[1]
            al = int(round(base_l + ax * dpr))
            at = int(round(base_t + ay * dpr))
            ar = int(round(al + max(0.0, aw) * dpr))
            if ag_rect:
                # Keep anchor within the Antigravity window bounds.
                al = min(max(al, ag_rect[0]), max(ag_rect[0], ag_rect[2] - 1))
                ar = min(max(ar, al), ag_rect[2])
            left = ar + gap
            top = at
            if left + width > work[2] - WORK_AREA_MARGIN:
                left = al - gap - width
            rect = [left, top, left + width, top + height]
        elif ag_rect:
            # Attach to the right edge of the Antigravity window.
            left = ag_rect[2] - width
            rect = [left, ag_rect[1], left + width, ag_rect[1] + height]
        else:
            left = work[2] - WORK_AREA_MARGIN - width
            top = work[1] + WORK_AREA_MARGIN
            rect = [left, top, left + width, top + height]

        return clamp_rect_to_work_area(rect, work, margin=WORK_AREA_MARGIN), dpi

    def _position_hwnd(
        self,
        hwnd: int,
        *,
        anchor: dict[str, Any] | None,
        dock_mode: str,
        topmost: bool,
        activate: bool,
    ) -> dict[str, Any]:
        hwnd = _hwnd_int(hwnd)
        if not (_WIN_READY and hwnd):
            return {
                "ok": False,
                "hwnd": hwnd,
                "rect": [],
                "dpi": 96,
                "dock_mode": dock_mode,
            }
        try:
            rect, dpi = self._compute_shell_rect(hwnd, anchor, dock_mode)
            insert_after = HWND_TOPMOST if topmost else HWND_NOTOPMOST
            flags = 0 if activate else SWP_NOACTIVATE
            ok = bool(
                _user32.SetWindowPos(
                    hwnd,
                    insert_after,
                    rect[0],
                    rect[1],
                    max(1, rect[2] - rect[0]),
                    max(1, rect[3] - rect[1]),
                    flags,
                )
            )
            actual = _window_rect(hwnd) or rect
            self._dock_mode = dock_mode
            self._topmost = bool(topmost)
            if ok and dock_mode == "popover" and isinstance(anchor, dict):
                self.set_anchor(anchor)
            if activate:
                try:
                    _user32.SetForegroundWindow(hwnd)
                except Exception:
                    pass
            return {
                "ok": ok,
                "hwnd": hwnd,
                "rect": actual if actual else rect,
                "dpi": dpi,
                "dock_mode": dock_mode,
            }
        except Exception as exc:
            return {
                "ok": False,
                "hwnd": hwnd,
                "rect": [],
                "dpi": 96,
                "dock_mode": dock_mode,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # Public shell lifecycle
    # ------------------------------------------------------------------

    def open_or_focus_pwa(
        self,
        *,
        url: str,
        anchor: dict[str, Any] | None = None,
        dock_mode: str = "popover",
        topmost: bool = True,
        activate: bool = True,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="open_or_focus_pwa",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        if not _WIN_READY:
            return {
                "ok": False,
                "hwnd": 0,
                "rect": [],
                "dpi": 96,
                "dock_mode": dock_mode,
                "error": "window shell requires Windows",
                "launched": False,
            }
        launched = False
        try:
            existing = self.find_gemini_pwa_window()
            hwnd = existing["hwnd"] if existing else 0
            if not hwnd:
                exe = self.detect_chrome_executable()
                if not exe:
                    return {
                        "ok": False,
                        "hwnd": 0,
                        "rect": [],
                        "dpi": 96,
                        "dock_mode": dock_mode,
                        "error": "Chrome executable not found",
                        "launched": False,
                    }
                baseline = {
                    h
                    for h, cls, _title in _enumerate_windows()
                    if cls == "Chrome_WidgetWin_1" or cls.startswith("Chrome_WidgetWin")
                }
                args = [
                    exe,
                    "--profile-directory=Default",
                    f"--app={url}",
                    f"--window-size={self._shell_width_dip},{self._shell_height_dip}",
                ]
                try:
                    subprocess.Popen(
                        args,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception as exc:
                    return {
                        "ok": False,
                        "hwnd": 0,
                        "rect": [],
                        "dpi": 96,
                        "dock_mode": dock_mode,
                        "error": f"failed to launch Chrome: {exc}",
                        "launched": False,
                    }
                launched = True
                deadline = time.monotonic() + 8.0
                fallback_candidates: list[int] = []
                while time.monotonic() < deadline:
                    try:
                        for h, cls, title in _enumerate_windows():
                            if h in baseline:
                                continue
                            if not (
                                cls == "Chrome_WidgetWin_1"
                                or cls.startswith("Chrome_WidgetWin")
                            ):
                                continue
                            if self._is_gemini_pwa_title(title):
                                hwnd = h
                                break
                            if h not in fallback_candidates:
                                fallback_candidates.append(h)
                    except Exception:
                        pass
                    if hwnd:
                        break
                    time.sleep(0.15)
                if not hwnd and fallback_candidates:
                    hwnd = fallback_candidates[-1]
                if not hwnd:
                    return {
                        "ok": False,
                        "hwnd": 0,
                        "rect": [],
                        "dpi": 96,
                        "dock_mode": dock_mode,
                        "error": "timed out waiting for Gemini PWA window",
                        "launched": True,
                    }
            with self._lock:
                self._pwa_hwnd = hwnd
                self._pwa_pid = _window_pid(hwnd)
            self.apply_shell_appearance(hwnd)
            try:
                if _user32.IsIconic(hwnd):
                    _user32.ShowWindow(
                        hwnd, SW_RESTORE if activate else SW_SHOWNOACTIVATE
                    )
            except Exception:
                pass
            positioned = self._position_hwnd(
                hwnd,
                anchor=anchor,
                dock_mode=dock_mode,
                topmost=topmost,
                activate=False,
            )
            try:
                if activate:
                    _user32.ShowWindow(hwnd, SW_SHOW)
                    _user32.SetForegroundWindow(hwnd)
                else:
                    _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            except Exception:
                pass
            if self._hide_taskbar:
                try:
                    self._hide_taskbar_tab(hwnd)
                except Exception:
                    pass
            return {
                "ok": bool(positioned.get("ok")),
                "hwnd": hwnd,
                "rect": positioned.get("rect", []),
                "dpi": positioned.get("dpi", 96),
                "dock_mode": positioned.get("dock_mode", dock_mode),
                "error": positioned.get("error"),
                "launched": launched,
            }
        except Exception as exc:
            return {
                "ok": False,
                "hwnd": _hwnd_int(self._pwa_hwnd),
                "rect": [],
                "dpi": 96,
                "dock_mode": dock_mode,
                "error": str(exc),
                "launched": launched,
            }

    def position_shell(
        self,
        *,
        anchor: dict[str, Any] | None = None,
        dock_mode: str = "popover",
        topmost: bool = True,
        activate: bool = False,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="position_shell",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        hwnd = _hwnd_int(self._pwa_hwnd)
        if not (_WIN_READY and hwnd and _user32.IsWindow(hwnd)):
            return {
                "ok": False,
                "hwnd": hwnd,
                "rect": [],
                "dpi": 96,
                "dock_mode": dock_mode,
            }
        return self._position_hwnd(
            hwnd,
            anchor=anchor,
            dock_mode=dock_mode,
            topmost=topmost,
            activate=activate,
        )

    def hide_shell(self) -> dict[str, Any]:
        self._hidden_by_ag_minimize = False
        hwnd = _hwnd_int(self._pwa_hwnd)
        if not (_WIN_READY and hwnd):
            return {"ok": False, "hwnd": hwnd}
        try:
            ok = bool(_user32.ShowWindow(hwnd, SW_HIDE))
            return {"ok": ok, "hwnd": hwnd}
        except Exception:
            return {"ok": False, "hwnd": hwnd}

    def show_shell(
        self,
        *,
        activate: bool = False,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="show_shell",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        hwnd = _hwnd_int(self._pwa_hwnd)
        if not (_WIN_READY and hwnd):
            return {"ok": False, "hwnd": hwnd}
        try:
            if activate:
                if _user32.IsIconic(hwnd):
                    ok = bool(_user32.ShowWindow(hwnd, SW_RESTORE))
                else:
                    ok = bool(_user32.ShowWindow(hwnd, SW_SHOW))
                try:
                    _user32.SetForegroundWindow(hwnd)
                except Exception:
                    pass
            else:
                ok = bool(_user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE))
            if self._hide_taskbar:
                try:
                    self._hide_taskbar_tab(hwnd)
                except Exception:
                    pass
            return {"ok": ok, "hwnd": hwnd}
        except Exception:
            return {"ok": False, "hwnd": hwnd}

    def set_topmost(
        self,
        topmost: bool,
        *,
        explicit_user_action: bool = False,
        trigger_source: str = "",
    ) -> dict[str, Any]:
        guard = self._silent_guard(
            explicit_user_action,
            action="set_topmost",
            trigger_source=trigger_source,
        )
        if guard:
            return guard
        hwnd = _hwnd_int(self._pwa_hwnd)
        if not (_WIN_READY and hwnd):
            return {"ok": False, "hwnd": hwnd, "topmost": bool(topmost)}
        try:
            insert_after = HWND_TOPMOST if topmost else HWND_NOTOPMOST
            ok = bool(
                _user32.SetWindowPos(
                    hwnd,
                    insert_after,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )
            )
            if ok:
                self._topmost = bool(topmost)
            return {"ok": ok, "hwnd": hwnd, "topmost": bool(topmost)}
        except Exception:
            return {"ok": False, "hwnd": hwnd, "topmost": bool(topmost)}

    def enter_full_escape(self) -> dict[str, Any]:
        """Relax the shell to a wide, non-topmost, focus-neutral layout."""
        with self._lock:
            self._topmost = False
            try:
                self._shell_width_dip = max(960, min(1600, int(self._shell_width_dip)))
            except Exception:
                self._shell_width_dip = 960
        hwnd = _hwnd_int(self._pwa_hwnd)
        if _WIN_READY and hwnd and _user32.IsWindow(hwnd):
            self.set_topmost(False, trigger_source="enter_full_escape")
        try:
            status = self.status()
        except Exception:
            status = {}
        if isinstance(status, dict) and status.get("visible"):
            # Reposition without stealing focus, preserving the active dock mode.
            dock_mode = (
                self._dock_mode
                if self._dock_mode in ("popover", "dock_right")
                else "popover"
            )
            anchor = self.get_anchor() if dock_mode == "popover" else None
            self.position_shell(
                anchor=anchor,
                dock_mode=dock_mode,
                topmost=False,
                activate=False,
                trigger_source="enter_full_escape",
            )
        return {"ok": True, "topmost": False, "shell_width_dip": self._shell_width_dip}

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = bool(pinned)

    def set_has_open_actions(self, value: bool) -> None:
        self._has_open_actions = bool(value)

    def set_theme(self, theme: str) -> None:
        self._theme = "light" if str(theme or "").strip().lower() == "light" else "dark"
        if _WIN_READY:
            hwnd = _hwnd_int(self._pwa_hwnd)
            if hwnd:
                try:
                    self.apply_shell_appearance(hwnd, self._theme)
                except Exception:
                    pass

    def _hide_taskbar_tab(self, hwnd: int) -> bool:
        if not self._hide_taskbar:
            return False
        hwnd_int = _hwnd_int(hwnd)
        if not hwnd_int:
            return False
        ok = _taskbar_tab_op(hwnd_int, hide=True)
        if ok:
            self._taskbar_hidden = True
        return ok

    def restore_taskbar(self) -> bool:
        if not self._hide_taskbar:
            return False
        hwnd = _hwnd_int(self._pwa_hwnd)
        if not hwnd:
            self._taskbar_hidden = False
            return False
        ok = _taskbar_tab_op(hwnd, hide=False)
        if ok:
            self._taskbar_hidden = False
        return ok

    def shutdown(self) -> None:
        try:
            with self._lock:
                hwnd = _hwnd_int(self._pwa_hwnd)
                visibility = str(self._window_visibility)
            if hwnd and is_window_alive(hwnd) and self._silent_mode:
                try:
                    self._r7_apply_hidden(hwnd)
                except Exception:
                    pass
                if visibility != "stopped":
                    with self._lock:
                        self._window_visibility = "hidden_ready"
                        self._topmost = False
        except Exception:
            pass
        try:
            watcher = getattr(self, "_winevent_watcher", None)
            if watcher is not None:
                watcher.stop()
        except Exception:
            pass
        try:
            self.stop_focus_watch()
        except Exception:
            pass
        try:
            self.restore_taskbar()
        except Exception:
            pass

    def set_opacity(self, alpha: int) -> dict[str, Any]:
        hwnd = _hwnd_int(self._pwa_hwnd)
        try:
            alpha_int = int(alpha)
        except Exception:
            return {
                "ok": False,
                "alpha": alpha,
                "readback": {},
                "error": "alpha must be an integer",
            }
        if alpha_int < 80 or alpha_int > 255:
            return {
                "ok": False,
                "alpha": alpha_int,
                "readback": {},
                "error": "alpha must be within 80..255",
            }
        if not (_WIN_READY and hwnd):
            return {"ok": False, "alpha": alpha_int, "readback": {}}
        readback: dict[str, Any] = {}
        ok = False
        try:
            exstyle = int(_get_window_long(hwnd, GWL_EXSTYLE))
            if alpha_int < 255 and not (exstyle & WS_EX_LAYERED):
                new_exstyle = exstyle | WS_EX_LAYERED
                try:
                    _set_window_long(hwnd, GWL_EXSTYLE, new_exstyle)
                except Exception:
                    pass
            try:
                ok = bool(
                    _user32.SetLayeredWindowAttributes(
                        hwnd, 0, alpha_int, LWA_ALPHA
                    )
                )
            except Exception:
                ok = False
            # Verified readback of extended style and layered attributes.
            try:
                new_exstyle = int(_get_window_long(hwnd, GWL_EXSTYLE))
            except Exception:
                new_exstyle = exstyle
            readback["exstyle"] = new_exstyle
            readback["layered"] = bool(new_exstyle & WS_EX_LAYERED)
            try:
                color = wintypes.COLORREF(0)
                out_alpha = wintypes.BYTE(0)
                flags = wintypes.DWORD(0)
                if _user32.GetLayeredWindowAttributes(
                    hwnd,
                    ctypes.byref(color),
                    ctypes.byref(out_alpha),
                    ctypes.byref(flags),
                ):
                    readback["alpha"] = int(out_alpha.value)
                    readback["color_key"] = int(color.value)
                    readback["flags"] = int(flags.value)
            except Exception as exc:
                readback["error"] = str(exc)
            if ok and "alpha" not in readback:
                readback["alpha"] = alpha_int
            self._current_alpha = alpha_int
        except Exception as exc:
            readback["error"] = str(exc)
        return {"ok": ok, "alpha": alpha_int, "readback": readback}

    def set_inactive_translucent(
        self, enabled: bool, opacity: int | None = None
    ) -> dict[str, Any]:
        """Enable or disable inactive-window translucency (best effort)."""
        self._inactive_translucent = bool(enabled)
        if opacity is not None:
            try:
                value = int(opacity)
            except Exception:
                value = self._inactive_opacity
            self._inactive_opacity = max(80, min(255, value))
        if not self._inactive_translucent:
            try:
                self.set_opacity(255)
            except Exception:
                pass
        else:
            try:
                hwnd = _hwnd_int(self._pwa_hwnd)
                if _WIN_READY and hwnd and _user32.IsWindowVisible(hwnd):
                    fg = _hwnd_int(_user32.GetForegroundWindow())
                    if not _is_foreground_or_owned_dialog(hwnd, fg):
                        self.set_opacity(self._inactive_opacity)
            except Exception:
                pass
        return {
            "ok": True,
            "inactive_translucent": bool(self._inactive_translucent),
            "inactive_opacity": int(self._inactive_opacity),
        }

    def focus_antigravity(self) -> dict[str, Any]:
        if not _WIN_READY:
            return {"ok": False, "hwnd": 0}
        try:
            ag = self.find_antigravity_window()
            if not ag:
                return {"ok": False, "hwnd": 0}
            hwnd = _hwnd_int(ag["hwnd"])
            try:
                if _user32.IsIconic(hwnd):
                    _user32.ShowWindow(hwnd, SW_RESTORE)
            except Exception:
                pass
            ok = bool(_user32.SetForegroundWindow(hwnd))
            return {"ok": ok, "hwnd": hwnd}
        except Exception:
            return {"ok": False, "hwnd": 0}

    # ------------------------------------------------------------------
    # Focus / dock follower
    # ------------------------------------------------------------------

    def start_focus_watch(self, *, inactive_opacity: int = 192) -> None:
        if self._silent_mode and (
            self._window_visibility != "visible_on_demand"
            or self._shell_dock_follow == "off"
        ):
            return
        if not _WIN_READY:
            return
        try:
            opacity = int(inactive_opacity)
        except Exception:
            opacity = 192
        self._inactive_opacity = max(80, min(255, opacity))
        with self._lock:
            if (
                self._focus_thread is not None
                and self._focus_thread.is_alive()
                and self._focus_stop is not None
                and not self._focus_stop.is_set()
            ):
                return
            stop_event = threading.Event()
            self._focus_stop = stop_event
            thread = threading.Thread(
                target=self._focus_watch_loop,
                args=(stop_event,),
                name="window-shell-focus-watch",
                daemon=True,
            )
            self._focus_thread = thread
            thread.start()
        # WinEvent hooks give immediate foreground/move/minimize updates; the
        # polling loop above remains the fallback when hooks are unavailable.
        try:
            if self._winevent_watcher is None:
                self._winevent_watcher = _WinEventWatcher(self)
            self._winevent_watcher.start()
        except Exception:
            pass

    def _focus_watch_loop(self, stop_event: threading.Event) -> None:
        last_ag_rect: list[int] | None = None
        last_dock_check = 0.0
        while not stop_event.is_set():
            if self._silent_mode and (
                self._window_visibility != "visible_on_demand"
                or self._shell_dock_follow == "visible_only" and self._window_visibility != "visible_on_demand"
            ):
                return
            try:
                hwnd = _hwnd_int(self._pwa_hwnd)
                if hwnd and _user32.IsWindow(hwnd) and _user32.IsWindowVisible(hwnd):
                    fg = _hwnd_int(_user32.GetForegroundWindow())
                    now = time.monotonic()
                    if _cursor_in_window_rect(hwnd):
                        self._pointer_inside = True
                        self._pointer_left_at = 0.0
                    else:
                        if self._pointer_left_at <= 0:
                            self._pointer_left_at = now
                        self._pointer_inside = False
                    pointer_solid = self._pointer_inside or (
                        self._pointer_left_at > 0
                        and (now - self._pointer_left_at) < 0.3
                    )
                    fg_dialog = _is_foreground_or_owned_dialog(hwnd, fg)
                    solid = _is_solid_state(
                        self._pinned,
                        self._has_open_actions,
                        pointer_solid,
                        fg_dialog,
                    )
                    desired = 255 if solid else self._inactive_opacity
                    if desired != self._current_alpha:
                        self.set_opacity(desired)
                    if self._dock_mode == "dock_right":
                        if now - last_dock_check >= 0.15:
                            last_dock_check = now
                            ag = self.find_antigravity_window()
                            ag_rect = ag["rect"] if ag else None
                            if ag_rect != last_ag_rect:
                                last_ag_rect = ag_rect
                                self.position_shell(
                                    anchor=None,
                                    dock_mode="dock_right",
                                    topmost=self._topmost,
                                    activate=False,
                                    trigger_source="focus_watch_dock",
                                )
                    elif self._dock_mode == "popover":
                        cached_anchor = self.get_anchor()
                        if cached_anchor and now - last_dock_check >= 0.15:
                            last_dock_check = now
                            ag = self.find_antigravity_window()
                            ag_rect = ag["rect"] if ag else None
                            if ag_rect is not None and ag_rect != last_ag_rect:
                                last_ag_rect = ag_rect
                                self.position_shell(
                                    anchor=cached_anchor,
                                    dock_mode="popover",
                                    topmost=self._topmost,
                                    activate=False,
                                    trigger_source="focus_watch_popover",
                                )
            except Exception:
                pass
            stop_event.wait(0.05)

    def stop_focus_watch(self) -> None:
        try:
            watcher = self._winevent_watcher
            if watcher is not None:
                watcher.stop()
        except Exception:
            pass
        with self._lock:
            stop_event = self._focus_stop
            thread = self._focus_thread
            self._focus_stop = None
            self._focus_thread = None
        try:
            if stop_event is not None:
                stop_event.set()
        except Exception:
            pass
        try:
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        hwnd = _hwnd_int(self._pwa_hwnd)
        visible = False
        rect: list[int] = []
        dpi = 96
        if hwnd and is_window_alive(hwnd):
            try:
                visible = bool(_user32.IsWindowVisible(hwnd)) and not bool(
                    _user32.IsIconic(hwnd)
                )
                rect = _window_rect(hwnd)
                dpi = _dpi_for_window(hwnd)
            except Exception:
                visible = False
                rect = []
            self._pwa_pid = _window_pid(hwnd)
        elif hwnd:
            self._log_dead_hwnd(hwnd, "status_window_gone")
            with self._lock:
                self._pwa_hwnd = 0
            self._pwa_pid = 0
            hwnd = 0
            visible = False
            rect = []
        if (
            self._r7_active
            and self._silent_mode
            and self._window_visibility != "visible_on_demand"
        ):
            # Offscreen hidden windows still report IsWindowVisible == True.
            visible = False
        return {
            "hwnd": hwnd,
            "visible": visible,
            "rect": rect,
            "dpi": dpi,
            "dock_mode": self._dock_mode,
        }
