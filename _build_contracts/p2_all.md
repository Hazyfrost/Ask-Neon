# P2 WinEventWatcher + Binding State Machine + E2E Contract v1

Scope: edit `daemon/window_shell.py`, `browser_bridge/binding_state.js` (new), `browser_bridge/manifest.json`, `browser_bridge/background.js`, `browser_bridge/content.js`, `tests/js/binding_state.test.mjs` (new), `tests/test_binding_state_js.py` (new), `scripts/e2e_pwa_shell_verify.py` (new), `tests/test_window_shell.py` (append). Do not edit other files. Preserve all prior edits (including P0/P1/P2? and recent `enter_full_escape`).

## 0. Fix from P0 review (`daemon/window_shell.py`)
- `enter_full_escape` currently calls `position_shell` twice (popover then dock_right), always ending in dock_right. Fix: use `self._dock_mode` (`"dock_right"` vs `"popover"`); anchor = `self.get_anchor()` only when dock_mode=="popover" else None; call `position_shell(anchor=anchor, dock_mode=self._dock_mode, topmost=False, activate=False)` ONCE when visible. Add a test verifying dock_mode preserved (e.g., fake position_shell capturing args / visible status).

## 1. `WinEventWatcher` in `daemon/window_shell.py`
- Dedicated daemon thread with Win32 message pump (`GetMessageW`/`TranslateMessage`/`DispatchMessageW`); callbacks created via `ctypes.WINFUNCTYPE` and stored on instance attributes to prevent GC. Use `SetWinEventHook(..., WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)`; inspect existing ctypes setup and reuse helpers.
- Events:
  - `EVENT_SYSTEM_FOREGROUND (0x0003)`: immediately refresh inactive translucency/focus state (reuse existing focus-watch logic).
  - `EVENT_OBJECT_LOCATIONCHANGE (0x800B)`: only when `hwnd == ag_hwnd` and `idObject == 0`; trailing-edge throttle ~60ms then reposition shell via `position_shell` ONLY when `self._dock_mode == "dock_right"` and visible (no-activate).
  - `EVENT_SYSTEM_MINIMIZESTART (0x0016)`: if dock_right and visible -> hide shell no-activate and set `self._hidden_by_ag_minimize = True`.
  - `EVENT_SYSTEM_MINIMIZEEND (0x0017)`: if `_hidden_by_ag_minimize` true -> clear flag and restore shell no-activate (`show_shell(activate=False)` / reposition); never override manual user hide (manual hide should clear `_hidden_by_ag_minimize`).
- When visible + unfocused + inactive translucency enabled: low-frequency ~200ms pointer/hover detection timer to update transparency (only while active conditions hold).
- Wire start into existing `start_focus_watch` and stop into `stop_focus_watch`/`shutdown`; keep existing polling `_focus_watch_loop` as fallback: if any `SetWinEventHook` returns 0, log warning, fall back to polling. Cleanup: `PostThreadMessageW(tid, WM_QUIT, 0, 0)`, join thread, `UnhookWinEvent` each hook. Must be safe/no-op when no live hwnd or non-Windows (tests run headless).
- Append tests in `tests/test_window_shell.py` for watcher lifecycle/fallback with monkeypatched Win32 functions if feasible (and enter_full_escape dock_mode test).

## 2. `browser_bridge/binding_state.js` + integration
- New UMD module (browser global `globalThis.AGBindingState`, CommonJS `module.exports`) exporting `evaluateChatUrlBinding(...)` (extract existing logic from `background.js` around L423-515 with identical semantics: compare normalized Gemini conversation URLs) and `BindingStateMachine`.
- `BindingStateMachine` API (usable standalone + in content/background):
  - Constructor/options optional initial `{ignoredUrl, boundUrl}`.
  - `evaluate(currentUrl, boundUrl)` -> state: `"bound"` exact normalized match; `"drifted"` if both Gemini chat URLs and differ and not ignored; `"ignored_for_url"` if current differs from bound but equals ignoredUrl (or bound+current key matches ignored); `"inactive"` if current or bound is non-Gemini / empty / login redirect (accounts.google.com / serviceLogin / signin; no action).
  - `ignoreCurrent()` / `ignoreForUrl(currentUrl, boundUrl)`: records ignored URL key; returns state `"ignored_for_url"`.
  - `returnToBound()`: clears ignored URL; returns `{action:"navigate", targetUrl: boundUrl}` decision.
  - `onActivate({boundUrl, targetUrl, requireVisible, visible, deferIfDraft, draftProtected})`: if non-Gemini/empty/login target or bound -> `{action:"noop", state:"inactive"}`; if `requireVisible && visible === false` -> `{action:"wait", state:"not_visible"}`; if target equals current bound -> `{action:"stay", state:"bound"}`; if target drifted and `deferIfDraft && draftProtected` -> `{action:"defer", state:"deferred_draft"}`; if drifted and not ignored -> `{action:"prompt", state:"drifted"}` (NEVER auto tabs.update); if ignored for current URL -> `{action:"stay_ignored", state:"ignored_for_url"}`; if a new third URL appears -> back to `"drifted"` (prompt again); user explicit return-to-bound -> `{action:"navigate", state:"bound_navigating", clearIgnore:true, targetUrl:boundUrl}`.
- `manifest.json`: `content_scripts[0].js` = `["binding_state.js", "content.js"]` (binding_state.js first).
- `background.js`: load module via `importScripts("binding_state.js");` at top (classic MV3 SW); replace/delegate its local `evaluateChatUrlBinding` to `self.AGBindingState.evaluateChatUrlBinding` with fallback if missing. Keep P0 require_visible/defer_if_draft behavior consistent (draft_protected -> deferred/report DRAFT_PROTECTED).
- `content.js`: use `globalThis.AGBindingState.BindingStateMachine` when available (create instance per binding), keep behavior: on drifted show only "回到绑定对话/忽略本次" prompt, ignoring sends ignore state, returning clears ignore + navigates, switch_session/Fork sync only in expanded state. Do not break existing features.

## 3. Tests JS
- `tests/js/binding_state.test.mjs` using `node:test` + `node:assert/strict`: exact bound; drifted; ignored_for_url; third URL re-drifted; DRAFT_PROTECTED -> deferred_draft; returnToBound clears ignore & navigates; non-Gemini/empty/login redirect -> inactive noop.
- `tests/test_binding_state_js.py`: runs `node --test tests/js/binding_state.test.mjs` via subprocess (cwd repo root); skip cleanly if node not found (`shutil.which("node") is None`).

## 4. `scripts/e2e_pwa_shell_verify.py` (new)
- CLI `--out-dir` default `artifacts/e2e_pwa_shell`, `--daemon-url` default `http://127.0.0.1:28799`, `--cpu-sample-seconds` default 30 (0/--skip-cpu-sample allowed), `--record-manual name=status[:note]` repeatable, `--help`. Outputs `e2e_report.json` in out-dir.
- Automated section (honest results, mark skipped with reason if environment unavailable; never fake pass):
  - hidden session switch emits no navigateTabTo; expand triggers sync (drive daemon-side logic with test doubles or in-process imports similar to tests/test_shell_follow_focus.py; or capture via WS fake).
  - verdict_confirm/data_request approval cards round-trip ack check (via daemon in-process or protocol test).
  - legacy <-> pwa_shell mode switch leaves no residual shell attrs/state (verify shell_state snapshot flags).
  - optional CPU regression sample over `--cpu-sample-seconds` on current process or daemon PID if discoverable: record cpu_time_delta/percent/config; skip gracefully if not applicable.
- Manual section entries: `narrow_440_chinese_ime`, `paste_image_upload`, `model_thinking_menu`, `drag_follow_60ms`, `minimize_follow`, each `{status:"pending|pass|fail", note, updated_at}`; `--record-manual` updates existing report without rerunning auto probes; include timestamp, daemon_url, overall summary.

## Verify
- `node --check browser_bridge/binding_state.js browser_bridge/background.js browser_bridge/content.js` (run individually; node --check takes one file per call).
- `node --test tests/js/binding_state.test.mjs`.
- `python -m pytest tests/test_window_shell.py tests/test_binding_state_js.py tests/test_shell_follow_focus.py -q`.
- `python -m py_compile scripts/e2e_pwa_shell_verify.py` and `python scripts/e2e_pwa_shell_verify.py --help`.
- Report files, per-file summary, commands + exit codes, write scope.
