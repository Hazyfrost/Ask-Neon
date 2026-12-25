# R7 Fix2 Contract — Web Window Show/Anchor/Selection Hardening

Scope: fix real-machine bug where clicking "打开网页窗口" switches state/button but the isolated Chrome window does not reliably appear on screen.

## Root causes to fix
1. `ensure_background_engine` picks any `Chrome_WidgetWin*` for `launch_pid` (can select invisible helper `Chrome_WidgetWin_0`), and cannot adopt an existing hidden Gemini window after daemon restart.
2. UI `orbAnchorFromRect()` sends viewport-relative CSS `{x,y,width,height,dpr,viewport_width,viewport_height}` without `screen_x/screen_y`; daemon `_r7_visible_rect()` ignores `dpr`/`screen_x`, ignores `width/height`, does not clamp to monitor work area, and `show_web_window` prefers stale cached `self._visible_rect` over a fresh anchor. Result: 1280x900 placed partly/wholly off-screen (e.g. `[1428,796,2708,1696]` on 2560x1440).
3. `show_web_window` never calls `ShowWindow` unless `shell_hidden_mode=="sw_hide"`, ignores `activate`, and sets `visible_on_demand` even when `apply_visible_style` fails.
4. `_apply_shell_mode_payload` calls `hide_web_window(explicit_user_action=False)` on every `overlay_proxy` settings update (e.g. anchor/dock/opacity changes), which can hide an explicitly opened window.

## Required changes
### `daemon/window_shell.py`
- Add pure helper `_anchor_screen_point(anchor) -> tuple[int,int] | None`: returns physical point from `(screen_x + x) * dpr`, `(screen_y + y) * dpr`; `dpr` default 1.0 clamped 1.0..4.0; if `screen_x/y` absent treat as 0; return None if anchor not dict/no numeric x,y.
- Add helper `_monitor_work_area_for_point(x, y, hwnd=0) -> list[int] | None`: use `MonitorFromPoint`/`_POINT` + `GetMonitorInfoW` (guarded, never raises), fallback `_monitor_work_area(hwnd)`.
- Rewrite `_r7_visible_rect(anchor, work_area=None)`:
  - default window size 1280x900 (ignore orb `width/height`); compute anchor physical point via above; if no anchor use default `[100,100,1380,1000]`.
  - Place 1280x900 adjacent to anchor point so anchor remains visible when possible: if work area valid, compare anchor to work center (right half -> align right edge to `ax-16`, else left edge to `ax+16`; bottom half -> align bottom edge to `ay-16`, else top edge to `ay+16`); without work area, pick up-left/right-down fallback.
  - Always clamp result to `work_area` via `clamp_rect_to_work_area(rect, work_area, WORK_AREA_MARGIN)` when work area provided.
- `show_web_window`:
  - If `anchor` dict present -> compute fresh clamped rect from anchor with work area from `_monitor_work_area_for_point`/`_monitor_work_area(hwnd)`; else if `self._visible_rect` -> clamp cached rect to work area; else default `_r7_visible_rect(None, work)`.
  - Always call `ShowWindow(hwnd, SW_SHOWNOACTIVATE)` (guarded; if `IsIconic` true use `SW_RESTORE` or `SW_SHOWNOACTIVATE` guarded) after `apply_visible_style` regardless of `_shell_hidden_mode`.
  - Honor `activate` only when `explicit_user_action` is True: best-effort `_user32.SetForegroundWindow(hwnd)` guarded.
  - Only set `_window_visibility="visible_on_demand"`, `_visible_rect`, `_topmost` when `apply_visible_style` returns `ok=True`; on failure return `{**result, "window_visibility": current, "error": ...}` without faking visible.
  - Keep `apply_visible_style` flags adding `SWP_SHOWWINDOW` (`SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED`); keep existing return dict keys.
- `ensure_background_engine`:
  - Add pure selector `_pick_chrome_main_window(candidates, launch_pid, baseline=())` (or method) that only accepts `cls == "Chrome_WidgetWin_1"` (never `_0`), skips 0x0/tiny (<200x200) rects and baseline hwnds; priority: pid==launch_pid & title contains "gemini" > pid==launch_pid > new title gemini > new main window.
  - Add `_find_existing_hidden_engine_window()`: enumerate `Chrome_WidgetWin_1` with title containing "gemini" and exstyle having `WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE` both set OR rect fully outside primary monitor; adopt it if no tracked hwnd (handles Chrome singleton/handoff after daemon restart).
  - Existing-hwnd branch: validate hwnd is `Chrome_WidgetWin_1` (if tracked hwnd is `Chrome_WidgetWin_0`, re-scan existing hidden engine window/pid's main window and replace); if `self._window_visibility == "visible_on_demand"` do NOT re-hide; otherwise keep hidden and set `hidden_ready`.
  - Launch polling: take baseline snapshot before Popen; poll up to 8s for new `Chrome_WidgetWin_1` (allow new main window even if `_window_pid != launch_pid` for Chrome singleton handoff); wait ~0.5s for title if blank before accepting; store actual window pid in `_pwa_pid`/`_launched_pid`; only `_r7_apply_hidden` if not `visible_on_demand`.
- Do not change bare constructor defaults or legacy pwa_shell behavior.

### `daemon/main.py`
- `_apply_shell_mode_payload`: in overlay_proxy block, do NOT call `hide_web_window(explicit_user_action=False)` when already in overlay_proxy or when `window_shell.window_visibility() == "visible_on_demand"` (only hide on transition into overlay_proxy from another mode); keep `_schedule_background_engine()` and `stop_focus_watch()` behavior safe.
- `_handle_shell_window_command` show/open_url: pass `topmost` from payload if bool, and `activate=True` (explicit already validated True) to `show_web_window`.

### `ui/overlay/src/main.jsx` + bundle
- `orbAnchorFromRect(r)`: add `screen_x: typeof window.screenX === "number" ? window.screenX : 0`, `screen_y: typeof window.screenY === "number" ? window.screenY : 0` (keep all existing keys). Rebuild `daemon/static/overlay/bundle.js` via `npm run build` in `ui/overlay` (or existing build script) and verify `node --check daemon/static/overlay/bundle.js`.
- If UI tests assert exact `orbAnchorFromRect` fields update `tests/test_r7_overlay_ui_static.py` accordingly (keep prior assertions).

### Tests (`tests/test_r7_overlay_proxy.py`)
Add targeted regression tests:
1. `status()` returns `visible=False` when silent R7 and visibility != `visible_on_demand` even if fake `IsWindowVisible` returns True; `visible=True` when `visible_on_demand`.
2. `_r7_visible_rect` with `{"x":1428,"y":796,"dpr":1.25,"screen_x":0,"screen_y":0}` + work `[0,0,2560,1440]` yields 1280x900 rect fully inside work area (left/top>=0, right<=2560, bottom<=1440).
3. `show_web_window` with fresh anchor updates rect even if `_visible_rect` cached; sets `visible_on_demand` only when `apply_visible_style` ok; failure keeps hidden/previous state.
4. `_pick_chrome_main_window` ignores `Chrome_WidgetWin_0` / tiny windows and prefers `Chrome_WidgetWin_1` + Gemini title + launch pid.
5. `_find_existing_hidden_engine_window` adopts hidden Gemini main window if candidate fake has hidden exstyle.
Keep existing tests passing; use monkeypatch for Win32 (no live browser in tests).

## Verification (worker must run)
- `python -m py_compile daemon/window_shell.py daemon/main.py`
- `npm run build` in `ui/overlay` (and `node --check daemon/static/overlay/bundle.js` from repo root)
- `python -m pytest tests/test_r7_overlay_proxy.py tests/test_r7_overlay_ui_static.py tests/test_window_shell.py tests/test_shell_follow_focus.py tests/test_shell_phase1.py -q --disable-warnings`
- `git diff --check`
Return modified paths + summary; do not touch unrelated files.
