# P2a WinEventWatcher Contract v1

Scope: edit ONLY `daemon/window_shell.py`, `tests/test_window_shell.py`, `daemon/workspace_diff.py`, `tests/test_shell_phase1.py` (append one test). Do NOT restart daemon. Read existing focus-watch/ctypes regions in slices first; edit early.

## 1. Small fix `daemon/workspace_diff.py`
- Line ~106 `parts[-1].lstrip("b/")` is buggy (strips leading 'b' from paths like build/...). Replace with `parts[-1].removeprefix("b/")` (inspect exact code; also handle quoted paths minimally if present). Append test in `tests/test_shell_phase1.py`: temp git repo with changed file `build/app.py` -> `files` contains `"build/app.py"`.

## 2. `WinEventWatcher` in `daemon/window_shell.py`
- Inspect existing focus watch (`start_focus_watch`, `stop_focus_watch`, `_focus_watch_loop`, `shutdown`) and ctypes/Win32 setup; reuse existing opacity/transparency helper and positioning logic.
- Implement dedicated daemon thread with Win32 message pump (`GetMessageW`, `TranslateMessage`, `DispatchMessageW`); callbacks via `ctypes.WINFUNCTYPE` stored on instance attributes (avoid GC); `SetWinEventHook` with `WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS` (define if missing). Guard all Win32 calls when not `_WIN_READY`.
- Events:
  - `EVENT_SYSTEM_FOREGROUND (0x0003)`: immediately refresh inactive translucency/focus state (call existing helper).
  - `EVENT_OBJECT_LOCATIONCHANGE (0x800B)`: only when `hwnd == ag_hwnd` and `idObject == 0`; trailing-edge throttle ~60ms (e.g. timer/loop or timestamp in callback + worker loop) then reposition shell via `position_shell(...)` ONLY when `self._dock_mode == "dock_right"` and visible (activate=False).
  - `EVENT_SYSTEM_MINIMIZESTART (0x0016)`: if dock_right and visible -> hide shell no-activate and set `self._hidden_by_ag_minimize = True`.
  - `EVENT_SYSTEM_MINIMIZEEND (0x0017)`: if `_hidden_by_ag_minimize` true -> clear flag and restore shell no-activate (`show_shell(activate=False)` + reposition); never override manual user hide (e.g. hide_shell clears `_hidden_by_ag_minimize`).
- When visible + unfocused + inactive translucency enabled: ~200ms low-frequency pointer/hover check (in watcher loop or existing loop) to update transparency; stop polling when condition false.
- Wire start into `start_focus_watch` and stop into `stop_focus_watch`/`shutdown`; keep existing `_focus_watch_loop` polling fallback: if any `SetWinEventHook` returns 0 -> warning + fallback polling. Cleanup: `PostThreadMessageW(tid, WM_QUIT, 0, 0)`, join thread, `UnhookWinEvent` each hook. Must be safe no-op without live hwnd (tests headless).
- Append tests in `tests/test_window_shell.py` (monkeypatch Win32 if feasible) covering watcher safe no-op/fallback and manual-hide/minimize flag behavior via pure methods where Win32 unavailable. Preserve existing tests.

## Verify
`python -m pytest tests/test_window_shell.py tests/test_shell_phase1.py -q` + `python -m py_compile daemon/window_shell.py daemon/workspace_diff.py`. Report files, summary, commands + exit codes, write scope.
