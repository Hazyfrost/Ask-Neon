"""Window focus/minimize tracking and Gemini PWA launch helpers.

All Win32 calls are wrapped in defensive ``try/except`` blocks: if window
enumeration or hooks fail (non-Windows, restricted desktop, changed APIs), the
orb degrades gracefully to a global always-on-top window instead of crashing.
"""

from __future__ import annotations

import ctypes
import os
import sys
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_ANTIGRAVITY_KEYWORD = "Antigravity"
DEFAULT_GEMINI_KEYWORD = "Gemini"

SW_SHOW = 5
SW_RESTORE = 9
SW_SHOWNOACTIVATE = 4


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    is_minimized: bool = False
    is_visible: bool = True
    pid: int = 0


def _load_user32() -> Any | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return user32
    except Exception:
        return None


def title_matches(title: str, keyword: str) -> bool:
    if not isinstance(title, str) or not isinstance(keyword, str):
        return False
    needle = keyword.strip().casefold()
    if not needle:
        return False
    return needle in title.casefold()


def enumerate_windows() -> list[WindowInfo]:
    """Enumerate visible/minimized titled top-level windows.

    Never raises: returns an empty list on non-Windows or if Win32 calls fail
    (callers treat empty/None as "cannot determine" and degrade gracefully).
    """

    user32 = _load_user32()
    if user32 is None:
        return []
    result: list[WindowInfo] = []
    try:
        from ctypes import wintypes

        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindow(hwnd):
                    return True
                visible = bool(user32.IsWindowVisible(hwnd))
                iconic = bool(user32.IsIconic(hwnd))
                if not visible and not iconic:
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(min(length + 1, 1024))
                user32.GetWindowTextW(hwnd, buf, len(buf))
                title = buf.value.strip()
                if not title:
                    return True
                pid_value = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_value))
                result.append(
                    WindowInfo(
                        hwnd=int(hwnd),
                        title=title,
                        is_minimized=iconic,
                        is_visible=visible,
                        pid=int(pid_value.value),
                    )
                )
            except Exception:
                pass
            return True

        callback = enum_proc_type(_callback)
        user32.EnumWindows(callback, 0)
    except Exception:
        return []
    return result


def find_windows(
    keyword: str,
    *,
    enumerator: Callable[[], Iterable[WindowInfo] | None] | None = None,
) -> list[WindowInfo] | None:
    """Return matching windows, or None if enumeration failed/was unreachable."""

    enum_fn = enumerator or enumerate_windows
    try:
        windows = enum_fn()
    except Exception:
        return None
    if windows is None:
        return None
    matches: list[WindowInfo] = []
    try:
        for item in windows:
            if isinstance(item, WindowInfo):
                if title_matches(item.title, keyword):
                    matches.append(item)
            elif isinstance(item, dict):
                title = str(item.get("title") or "")
                if title_matches(title, keyword):
                    matches.append(
                        WindowInfo(
                            hwnd=int(item.get("hwnd") or 0),
                            title=title,
                            is_minimized=bool(item.get("is_minimized")),
                            is_visible=bool(item.get("is_visible", True)),
                            pid=int(item.get("pid") or 0),
                        )
                    )
    except Exception:
        return None
    return matches


def should_show_for_keyword(
    keyword: str = DEFAULT_ANTIGRAVITY_KEYWORD,
    *,
    enumerator: Callable[[], Iterable[WindowInfo] | None] | None = None,
) -> bool:
    """Decide orb visibility from Antigravity windows.

    - If enumeration fails or no matching window is present, degrade to
      always-on-top (return True).
    - If matching windows exist and all are minimized, return False.
    - Otherwise return True.
    """

    matches = find_windows(keyword, enumerator=enumerator)
    if not matches:
        return True
    return any(not window.is_minimized for window in matches)


def focus_window(hwnd: int) -> bool:
    user32 = _load_user32()
    if user32 is None or not hwnd:
        return False
    try:
        from ctypes import wintypes

        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        if not user32.IsWindow(hwnd):
            return False
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        ok = bool(user32.SetForegroundWindow(hwnd))
        if not ok:
            user32.ShowWindow(hwnd, SW_SHOW)
        return ok
    except Exception:
        return False


def focus_window_by_keyword(
    keyword: str = DEFAULT_GEMINI_KEYWORD,
    *,
    enumerator: Callable[[], Iterable[WindowInfo] | None] | None = None,
    focus_fn: Callable[[int], bool] | None = None,
) -> bool:
    matches = find_windows(keyword, enumerator=enumerator)
    if not matches:
        return False
    candidates = sorted(
        matches,
        key=lambda item: (
            0 if (item.is_visible and not item.is_minimized) else 1,
            0 if not item.is_minimized else 1,
        ),
    )
    target = candidates[0]
    if not target.hwnd:
        return False
    focus = focus_fn or focus_window
    try:
        return bool(focus(target.hwnd))
    except Exception:
        return False


def sanitize_gemini_url(url: Any) -> str:
    if not isinstance(url, str):
        return DEFAULT_GEMINI_URL
    candidate = url.strip()
    if not candidate or len(candidate) > 2048:
        return DEFAULT_GEMINI_URL
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return DEFAULT_GEMINI_URL
    try:
        parsed = urlsplit(candidate)
    except Exception:
        return DEFAULT_GEMINI_URL
    if parsed.scheme.lower() != "https":
        return DEFAULT_GEMINI_URL
    if parsed.username is not None or parsed.password is not None:
        return DEFAULT_GEMINI_URL
    try:
        if parsed.port is not None:
            return DEFAULT_GEMINI_URL
    except Exception:
        return DEFAULT_GEMINI_URL
    if (parsed.hostname or "").lower() != "gemini.google.com":
        return DEFAULT_GEMINI_URL
    if not parsed.path.startswith("/"):
        return DEFAULT_GEMINI_URL
    return candidate


def open_gemini_url(
    url: Any = None,
    *,
    focus_existing: bool = True,
    keyword: str = DEFAULT_GEMINI_KEYWORD,
    enumerator: Callable[[], Iterable[WindowInfo] | None] | None = None,
    focus_fn: Callable[[int], bool] | None = None,
    opener: Callable[[str], Any] | None = None,
) -> str:
    """Focus an existing Gemini PWA window or open ``url`` (validated)."""

    safe_url = sanitize_gemini_url(url)
    if focus_existing and focus_window_by_keyword(
        keyword,
        enumerator=enumerator,
        focus_fn=focus_fn,
    ):
        return "focused"
    open_fn = opener or webbrowser.open
    try:
        opened = open_fn(safe_url)
    except Exception:
        return "failed"
    return "opened" if opened is not False else "failed"


class WindowTracker:
    """Polls Antigravity's minimize state via a Qt-friendly callback."""

    def __init__(
        self,
        keyword: str = DEFAULT_ANTIGRAVITY_KEYWORD,
        *,
        on_change: Callable[[bool], None] | None = None,
        enumerator: Callable[[], Iterable[WindowInfo] | None] | None = None,
        interval: float = 0.4,
    ) -> None:
        self.keyword = keyword
        self.on_change = on_change
        self._enumerator = enumerator
        self.interval = float(interval)
        self._last_should_show: bool | None = None

    def should_show(self) -> bool:
        return should_show_for_keyword(self.keyword, enumerator=self._enumerator)

    def poll_once(self) -> bool:
        current = self.should_show()
        if current != self._last_should_show:
            self._last_should_show = current
            callback = self.on_change
            if callback is not None:
                try:
                    callback(current)
                except Exception:
                    pass
        return current

    poll = poll_once


def get_win32_style_helper() -> dict[str, int] | None:
    """Small helper used by the orb to apply Win32 extended styles."""

    if os.name != "nt":
        return None
    return {
        "GWL_EXSTYLE": -20,
        "WS_EX_NOACTIVATE": 0x08000000,
        "WS_EX_TOOLWINDOW": 0x00000080,
    }
