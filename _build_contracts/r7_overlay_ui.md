# R7 Overlay UI Contract v1

Scope: `ui/overlay/src/main.jsx` + build artifact `daemon/static/overlay/bundle.js` (via `npm run build` in `ui/overlay`) + new lightweight static test `tests/test_r7_overlay_ui_static.py`. Do NOT edit daemon/backend/browser_bridge or existing tests. Source of truth design: `C:\Users\Chirnelle\.gemini\antigravity\brain\a075a6eb-2174-4980-bf41-913b2e3a2b25\gemini_r7_plan.md` sections 1.3-1.4, 5.1.

## Hard constraints
- Keep black/dark overlay visual language and existing closed shadow DOM; no redesign. Do not break existing message shapes (`user_send_to_gemini`, `gemini_stream_delta`, `gemini_turn_complete`, `action_required`, approval cards, macros, copy/collapse/thinking UI, `runAction`). Keep existing text strings needed by tests (`attachShadow({ mode: "closed" })`, `ag-advisor-overlay-pos-v1`, etc.).
- Never auto-close the panel in `overlay_proxy` mode. Existing legacy `pwa_shell` behavior may remain.

## 1. Mode decoupling (`ui/overlay/src/main.jsx`)
- Add `const isOverlayProxy = !!(shellState && shellState.mode === "overlay_proxy");`
- Keep `isPwaShell = shellState.mode === "pwa_shell"`; `pwaShellHealthy` remains for legacy.
- `engineHealthy = !!(session && session.bridge_connected && shellState.pwa_tab_bound !== false && !shellState.auth_required)` (status only; never gates rendering/input in overlay_proxy).
- In `overlay_proxy`: panel/message stream/composer ALWAYS rendered when panel open regardless of `shellState.visible`, `shell_window_alive`, `pwa_tab_bound`, `bridge_connected`, `auth_required`. Ensure `shell_state_changed` and `overlay_command_ack` handlers do NOT `setPanelOpen(false)` / `setPanelActive(false)` when current mode is `overlay_proxy` (only legacy `pwa_shell` branch). Orb click in non-pwa_shell already toggles panel; preserve; orb drag/anchor behavior preserve.
- Initial shellState fallback: include `mode: "overlay_proxy"`? Keep receiving WS handshake; no need change bootstrap if it comes from daemon init. Do not assume mode before init if legacy connection; fallback existing behavior safe.

## 2. Explicit web-window control + silent status
- Add a compact button in panel header/top bar (e.g. next to mode/refresh controls; inspect `PanelHeader`/ui-bar) visible in `overlay_proxy`:
  - label: if `window_visibility === "visible_on_demand"` (or `shellState.visible` true) -> `收起网页窗口`; else if `shellState.auth_required` -> `打开登录窗口`; else `打开网页窗口`.
  - click sends explicit WS command: `sendRef.current({ type: "shell_window_command", action: visible ? "hide" : "show", explicit_user_action: true, advisor_session_id, ag_session_id, anchor? })` (daemon validates `explicit_user_action === true`). If send fails show toast. Do not use implicit show; no `topmost: true` assumption. Hide action may also pass explicit_user_action true.
  - Keep pwa_shell existing toggle/menu behavior untouched.
- Add silent status banner/strip inside panel (only when actionable in `overlay_proxy`, compact, non-blocking):
  - `shellState.auth_required === true` -> "后台需登录" with button opening web window (`打开登录窗口`) sending explicit show.
  - `!engineHealthy` (bridge disconnected / tab not bound / backend stopped) -> concise hint "后台浏览器未连接：首次请点「打开网页窗口」完成登录并加载扩展（或检查后台）"; show when `shellState.mode === "overlay_proxy"` and (`!session?.bridge_connected` or `pwa_tab_bound === false` or `window_visibility === "stopped"`), but do not hide composer/stream. If `window_visibility === "hidden_ready"` and connected, optionally subtle status only via header lamp/status text (no noisy banner).
  - `dom_health === "degraded"` -> hint "网页适配降级，可打开网页窗口直接操作" + explicit show button.
  - Composer remains visible/typable; on send when Daemon online it sends `user_send_to_gemini` as before (daemon accepts `proxy_send_prompt` alias too). Do not disable input solely on `pwaShellHealthy`; keep existing submit guard only for daemon offline.

## 3. Low-latency streaming coalescing
- Refactor `gemini_stream_delta` handling to avoid per-delta full rerender storms: maintain refs `pendingStreamRef` (map keyed by bubble id) or queue + single flush timer `streamFlushTimerRef` (~60ms, `STREAM_FLUSH_MS = 60`). Each incoming delta merges/updates pending entry (preserve order, fields like `bubble`/`message`/`delta`/`is_final`/`turn_id`/`phase`/`task_id`; use same fallback bubble shape as current code). Schedule one timer if none; on flush apply all pending bubbles in one `setMessages(prev => ...)` pass using `upsertMessage`; update streaming/unread/panel open once per flush. If delta `is_final` or `gemini_turn_complete` arrives, flush pending immediately (clear timer) before final handling; on `gemini_turn_complete` clear timer and apply pending then final bubbles/finalize streaming false. Cleanup timer on unmount. Avoid calling `setPanelOpen(true)` if already true (use `panelOpenRef.current`). Keep `streamScrollRef` auto-scroll behavior working after flush.
- Do not alter daemon-originated stream schema or drop any text. This directly targets R7.1 low-latency/no jank.

## 4. Verification & build
- Run `npm run build` in `ui/overlay` to regenerate `daemon/static/overlay/bundle.js`; verify bundle contains new UI strings and is parseable (`node --check daemon/static/overlay/bundle.js`).
- Add `tests/test_r7_overlay_ui_static.py`: static assertions on `ui/overlay/src/main.jsx` and built bundle for `overlay_proxy`, explicit `shell_window_command`/`explicit_user_action`, `打开网页窗口`/`收起网页窗口`, 60ms stream flush markers, and no auto-close of overlay_proxy panel on `shell_state_changed`. Keep lightweight (just read files).
- Run `python -m pytest tests/test_r7_overlay_ui_static.py tests/test_overlay_shadow.py -q --disable-warnings` (if test_overlay_shadow too slow, at minimum run new test + tail failures; report honestly). Do NOT run full pytest (main agent does).
- Report: modified paths, added test, commands + exit codes, any failures/write-scope confirmation.
