# P1 UI (Toolbar / Macros / Diff / Translucency / Status Lights) Contract v1

Scope: edit ONLY `browser_bridge/background.js`, `browser_bridge/content.js`, `ui/overlay/src/main.jsx` and generated `daemon/static/overlay/bundle.js` (via `npm run build`). Depends on P0 extension flags and P1 daemon contract; preserve all existing behavior.

## `browser_bridge/background.js`
- Keep `localDaemonToken` module variable (initialized `""`); in `connectBridge` (around L747+) after handshake sets `handshakeInfo`, also store `handshakeInfo.local_token`/`localToken`/`token` field (inspect actual key name in handshake response) into `localDaemonToken`; never log it. Clear on auth failure only if needed.
- On WS `shell_state_update` (or wherever daemon shell_state is relayed to content): also cache macros in `chrome.storage.local.set({agShellMacrosCache: msg.shell_state.shell_prompt_macros || []})`. Keep existing forwarding to tabs unchanged.
- Runtime message listener: add `AG_ADVISOR_GET_WORKDIR_DIFF`: sender content passes `{advisor_session_id}`; background does async fetch `POST http://127.0.0.1:28799/api/shell/workdir_diff` with headers `Content-Type: application/json`, `Authorization: Bearer ${localDaemonToken}` and body `{advisor_session_id}`; respond `{ok, has_changes, diff, truncated, stat, files, workspace_name, error}`; return `true` to keep sendResponse channel open. If token missing return `{ok:false, error:"NO_TOKEN"}` (or try re-handshake if trivial).
- In `AG_ADVISOR_SHELL_CMD` relay allowlist (around L1718-1830) ensure actions `shell_set_opacity`, `shell_focus_escape` and payload fields `enabled`, `inactive_translucent`, `opacity` are forwarded to daemon (`overlay_action` / existing bridge path) without dropping fields; preserve existing fields.

## `browser_bridge/content.js`
- Extract state from shell_state: `macros = shellState.shell_prompt_macros || []` (fallback `chrome.storage.local.get("agShellMacrosCache")` at boot/refresh), `inactiveTranslucent = shellState.inactive_translucent !== false`, `statusLights = shellState.status_lights || null`.
- Toolbar (injected in controlled PWA page only; existing shell toolbar builder around L3540-3599):
  - Status lights: replace/augment current single `ag-dot` with 3 tiny 6px dots (daemon/tunnel/approval) inside a compact container with title tooltips and classes; colors via inline style or CSS: daemon ok=#3fb950 / reconnecting=#d29922 / offline=#f85149; tunnel running=#3fb950 / disabled=#8b949e / error=#f85149; approval idle=#484f58 / pending=#d29922 (pulse animation) / paused=#f0883e. Clicking approval light when `has_open_actions` or approval_count>0 focuses/scrolls existing approval card if visible.
  - Macro dropdown `select` (or compact button + menu) populated with `document.createElement` + `textContent` (NEVER innerHTML with config strings). Options from macros; on change: replace `{{session_name}}` with current session name (from shellState or active session label) and `{{workspace_name}}` with workspace basename if available (only these static placeholders); call existing fillInput helper: if composer already has non-empty text append `\n\n` + result else set; do not auto-send. If `macro.attach_diff` true, fetch diff via the same runtime message flow below and append wrapped markdown code block before/with macro; reset select to placeholder after.
  - 📎 Diff button: call `chrome.runtime.sendMessage({type:"AG_ADVISOR_GET_WORKDIR_DIFF", advisor_session_id: currentAdvisorSessionId}, cb)`; wrap returned diff in markdown code fence ```` ```diff\n<diff>\n``` ```` (if truncated, include truncation note already in diff/stat); append via fillInput (`\n\n` if existing text, matching existing draft append behavior) without auto-send; if `has_changes` false show existing toast/notice ("工作区无改动"); on error show toast.
  - Inactive translucent toggle button/icon: toggles `!inactiveTranslucent` via `sendShellCmd("shell_set_opacity", {enabled: !inactiveTranslucent})`; update local state optimistically or on next shell_state; label/title "失焦半透明：开/关".
  - Preserve existing shortcuts/menus (review_changes, review_plan, freeze, resume, skins, toggle_focus, drawer/topmost/rebind/mismatch). Update toolbar rendering on shell_state updates (`AG_ADVISOR_SET_SHELL_STATE`) to refresh lights/macros/translucency.

## `ui/overlay/src/main.jsx`
- Right-click/context menu: add toggle item "失焦半透明" reflecting `shellState.inactive_translucent` (default true) that invokes existing action runner `shell_set_opacity` with `{enabled: !shellState.inactive_translucent}` (match existing overlay_action invocation); close menu after click. Keep P0 "恢复完整 Gemini 界面" item.

## Verify
- `node --check browser_bridge/background.js`, `node --check browser_bridge/content.js` exit 0.
- `cd ui/overlay && npm run build`; `node --check daemon/static/overlay/bundle.js`.
- `python -m pytest tests/test_shell_phase1.py tests/test_overlay_shadow.py -q` (if phase1 test exists yet; at least overlay tests).
- Report files, per-file summary, commands + exit codes, write scope.
