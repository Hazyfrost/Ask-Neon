# P0 Daemon Contract v1 (neon_phase_gaps_plan P0)

Scope: edit ONLY `daemon/main.py`, `daemon/window_shell.py`, `tests/test_shell_follow_focus.py` (append tests). Do not restart/kill the running daemon. Do not touch other files. Inspect existing code around each function before editing and preserve prior no-activate/follow fixes and existing payload shapes.

## 1. `daemon/main.py`
- `__init__` (near `_shell_lock/_shell_state`): add `self._pending_chat_sync = None` (single-slot dict). Use the existing shell lock consistently.
- Helper `_shell_is_expanded_now(self) -> bool`: if shell mode != `"pwa_shell"` return `True`; otherwise call fresh `window_shell.status()` and return `bool(status.get("visible") and status.get("hwnd"))`; on missing module/exception fail-open `True`.
- Helper `_dispatch_or_defer_chat_sync(self, session_id, chat_url, source) -> bool` (True=dispatched, False=deferred):
  - expanded: clear `_pending_chat_sync = None`; publish existing `activate_gemini_tab` WS payload to `pwa_bridge` (reuse existing payload fields from `_activate_cloud_chat_for_session` / `fork_sync`) adding `shell_visible=True`, `defer_if_draft=True`, `silent=True`; return True.
  - hidden: overwrite `_pending_chat_sync = {"session_id": session_id, "chat_url": chat_url or "", "source": source, "generation": prev_gen+1 (0 if none), "queued_at": time.monotonic()}`; call `_broadcast_shell_state()`; do NOT publish `activate_gemini_tab`; return False.
- Helper `_flush_pending_chat_sync(self) -> str | None`:
  - peek pending; None -> return None. If not expanded -> None. If `pending["session_id"] != self.get_active_session_id()` -> return None and KEEP pending.
  - pop pending (None); if `pending["chat_url"]` publish `activate_gemini_tab` with same existing payload + `shell_visible=True, defer_if_draft=True, silent=True`; if empty, look up session (`db.get_session` or existing equivalent) and call `_activate_cloud_chat_for_session` without double-publishing/requeueing (pass a flag or handle inline). Broadcast shell state; return the flushed session_id.
- `_activate_cloud_chat_for_session`: gemini_url branch routes through `_dispatch_or_defer_chat_sync(session_id, chat_url, "session_switch")`. No-URL fork branch: when hidden, defer via helper with empty `chat_url` and do NOT fork/publish; when expanded preserve old behavior. Other direct WS activate publishes should add `defer_if_draft=True, silent=True, shell_visible=True`.
- `fork_sync`: gemini_url branch routes through helper with source `"fork_sync"`. If deferred: skip dispatch_prompt/add_message, ack `ok=True, mode="deferred", queued=True, deferred=True, bridge_connected=<current>, gemini_chat_url=<url>`. If dispatched: keep existing prompt flow but no duplicate publish.
- `toggle_shell_window`: after successful open + `start_focus_watch`, `flushed = self._flush_pending_chat_sync()`; only if not flushed send the existing `shell_toggle` activate payload; add `shell_visible=True, defer_if_draft=True` to that payload.
- `_shell_state_snapshot`: add `"has_pending_sync": bool(self._pending_chat_sync)`.
- `shell_focus_escape` (ensure overlay_action branch exists and works, alongside existing handling): force `focus_css=False` and `topmost=False` in `_shell_state`; call `window_shell.set_topmost(False)` and `window_shell.enter_full_escape()` when available; publish to `pwa_bridge` `{"type":"shell_focus_escape","advisor_session_id":<active id>,"ag_session_id":<bound/current ag id if available>,"created_at":time.time()}`; `_broadcast_shell_state()`; return ack `ok=True`.

## 2. `daemon/window_shell.py`
- Add `enter_full_escape(self)`: `self._topmost = False`; set `self._shell_width_dip = max(960, min(1600, self._shell_width_dip))`; if live hwnd valid call `set_topmost(False)`; if currently visible, reposition using existing popover logic with cached anchor (read existing anchor attribute) and dock_right with anchor `None`, calling `position_shell(..., activate=False)` (adapt to actual signature; must not steal focus).

## 3. Tests (append to `tests/test_shell_follow_focus.py`, reuse existing fakes/patterns)
1. Hidden session switch publishes NO `activate_gemini_tab` WS.
2. Hidden A→B→C switches keep only C queued, generation increases.
3. Expanding/flush publishes `activate_gemini_tab` with `shell_visible`/`defer_if_draft`, clears pending, snapshot `has_pending_sync` False.
4. Flush when queued session != active session does NOT publish and keeps pending.
Also cover `shell_focus_escape` publishing `shell_focus_escape` WS + forcing focus_css/topmost False if feasible with existing fakes.

## Verify
Run `python -m pytest tests/test_shell_follow_focus.py tests/test_window_shell.py -q` (exit 0). Report: changed files, per-file summary, test command + exit code, write-scope confirmation.
