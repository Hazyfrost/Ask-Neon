# P2a Polish Contract v1 (true 60ms drag follow + solid translucency)

Scope: edit ONLY `daemon/window_shell.py` and `tests/test_window_shell.py`. Preserve all existing behavior/tests. HARD 8-turn cap: edit early.

## 1. True throttled drag follow (`_WinEventWatcher`)
- Problem: `_on_event(EVENT_OBJECT_LOCATIONCHANGE, ...)` resets `_last_move_at` on every event (~L1008), so during continuous drag `_on_tick` never repositions until drag stops; `_loop` always waits `_TICK_SECONDS=0.2` (200ms).
- Fix:
  - Add `self._last_reposition_at = 0.0` (init ~L828) and keep `_pending_move = False`; `_on_event` LOCATIONCHANGE sets only `self._pending_move = True` (do NOT overwrite `_last_reposition_at`).
  - `_on_tick`: if `_pending_move` and `now - self._last_reposition_at >= self._MOVE_THROTTLE_SECONDS`: set `_pending_move = False`, set `_last_reposition_at = now`, call `self._reposition()`.
  - Add helper `def _next_wait_ms(self) -> int`: base `int(self._TICK_SECONDS * 1000)`; if `_pending_move`, compute `remaining = self._MOVE_THROTTLE_SECONDS - (time.monotonic() - self._last_reposition_at)` and return `max(10, min(base, int(max(0.0, remaining) * 1000)))`. Use it in `_loop` for `MsgWaitForMultipleObjects` timeout (~L918).
  - Result: first move after idle repositions immediately (leading edge on next pump/tick), continuous drag repositions at most every ~60ms, trailing move applies <=60ms after last event.
- Update existing `test_winevent_locationchange_filters_and_throttles` expectations to new leading-edge/throttle semantics (still asserts filtering of wrong hwnd/id_object and dock_right/activate=False). Add test: repeated LOCATIONCHANGE within <60ms does not reposition again until `_last_reposition_at` is advanced/aged >=0.06; `_next_wait_ms()` returns small (<=60ms) when pending, base (200) when not pending.

## 2. Translucency respects solid states
- `_refresh_translucency` (~L1056) currently uses only `focused`. Change to:
  - `fg_dialog = _is_foreground_or_owned_dialog(shell_hwnd, fg)` (existing try/except -> False)
  - `pointer_solid = bool(_cursor_in_window_rect(shell_hwnd))` (try/except -> False)
  - `solid = _is_solid_state(bool(getattr(owner, "_pinned", False)), bool(getattr(owner, "_has_open_actions", False)), pointer_solid, fg_dialog)`
  - `desired = 255 if solid else owner._inactive_opacity`
- Add focused unit tests (monkeypatch `_cursor_in_window_rect`, `_is_foreground_or_owned_dialog`, `_user32`/`_WIN_READY` True as existing watcher tests do): unfocused+not hovered+not pinned+no actions+not dialog -> `_inactive_opacity`; each of pinned=True / `_has_open_actions`=True / cursor inside -> opacity 255 (set_opacity called or `_current_alpha` 255).

## Verify
`python -m py_compile daemon/window_shell.py`; `python -m pytest tests/test_window_shell.py tests/test_shell_phase1.py tests/test_shell_follow_focus.py -q` (exit 0). Report files, summary, commands + exit codes, write scope.
