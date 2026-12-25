# P0 Extension + Focus-Escape UI Contract v1

Scope: edit ONLY `browser_bridge/background.js`, `browser_bridge/content.js`, `ui/overlay/src/main.jsx` and generated `daemon/static/overlay/bundle.js` (via `npm run build`). Do NOT touch other files, do not edit `app.asar`, `scripts/patch_ag_workbench.py`, or Queengravity HUD. Read each target region first and reuse existing helpers/payload shapes.

## 1. `browser_bridge/background.js`
- Reuse `evaluateChatUrlBinding`, `resolveTargetTab`, `navigateTabTo`, `handleActivate`, `handleDispatch`, `applyLocalShellCommand`.
- `resolveTargetTab(tabId, targetUrl, opts)`: add `opts.require_visible` and `opts.defer_if_draft`.
  - If `require_visible` is true: before any navigation/rebind, check the PWA window/tab is visible (use existing window/tab API or PWA window tracking). If not visible, do not navigate; return `{ok:false, reason:"not_visible"}` (or existing result shape with `ok:false` and `reason`).
  - If `defer_if_draft` is true (default true for activate when not explicitly false) AND target URL differs from current bound/current URL: before `navigateTabTo`, query the tab for draft state by sending `{type:"AG_ADVISOR_QUERY_DRAFT_STATE"}` via existing `chrome.tabs.sendMessage` wrapper with callback/try-catch/timeout (if tab not ready/no receiver -> treat draft_protected false). If response has `draft_protected === true`: do NOT navigate and do NOT change stored binding; return `{ok:false, reason:"draft_protected", draft_len:..., composing:...}`.
  - Keep old behavior when flags absent/false.
- `handleActivate(msg)`: pass `require_visible: Boolean(msg.require_visible ?? msg.shell_visible ?? false)` and `defer_if_draft: msg.defer_if_draft !== false` into `resolveTargetTab`. On `{ok:false, reason:"draft_protected"}` notify daemon back (reuse existing WS send / `reportBridgeError` helper; if none, `sendJson` a bridge error message `{type:"bridge_error", code:"DRAFT_PROTECTED", advisor_session_id, message:"draft_protected"}`) and return without navigating. On `not_visible` similarly report `{code:"NOT_VISIBLE"}` without navigating.
- WS message dispatch: handle new daemon message `type === "shell_focus_escape"`: forward `{type:"AG_ADVISOR_SHELL_FOCUS_ESCAPE"}` to the controlled/active PWA shell tab(s) using existing tab messaging helper (guard missing tab / no receiver). Also accept `AG_ADVISOR_SHELL_FOCUS_ESCAPE` from runtime messages if background relays it.

## 2. `browser_bridge/content.js`
- `shellSkin` allowed values become `"dark" | "light" | "none" | "full"`. Boot/restore validation accepts `"full"`. Storage key remains `agShellSkin`.
- `applyShellUi()`: if not active/controlled -> remove `data-ag-shell` and `data-ag-skin` as today. If active and `shellSkin === "full"` -> remove `data-ag-shell` and `data-ag-skin` (native Gemini full interface, no skin). Otherwise existing behavior (`root.dataset.agShell = focus_css ? "focused" : "full"`; `root.dataset.agSkin = shellSkin` when dark/light/none).
- Runtime message listener: add `AG_ADVISOR_QUERY_DRAFT_STATE`: synchronously respond `{ok:true, draft_protected, draft_len, composing}` where `draft_protected` is true when active composer/editable input has non-empty text (trim or raw > 0) OR IME `composing` is true (track compositionstart/compositionend or check existing composing state); reuse the existing composer/draft detection logic where possible. Ensure no console errors when element missing (`draft_protected:false, draft_len:0, composing:false`).
- Runtime message listener: add `AG_ADVISOR_SHELL_FOCUS_ESCAPE`: set `shellSkin = "full"`, `shellState.focus_css = false`, persist `chrome.storage.local.set({agShellSkin: "full"})`, remove `data-ag-shell`/`data-ag-skin`, call `applyShellUi()`, and ensure the toolbar/menu reflects full/off state; respond `{ok:true}`.

## 3. `ui/overlay/src/main.jsx`
- In the overlay right-click/context menu, add an item "恢复完整 Gemini 界面" that calls the existing action runner with `shell_focus_escape` (match existing action invocation style, e.g. `runAction("shell_focus_escape")` / `shell_focus_escape` with `{focus_css:false}` as used by ack handling); close the menu afterward. Do not remove existing menu items.

## Verify
- `node --check browser_bridge/background.js` and `node --check browser_bridge/content.js` exit 0.
- `cd ui/overlay && npm run build` succeeds; `node --check daemon/static/overlay/bundle.js` exit 0.
- `python -m pytest tests/test_shell_follow_focus.py tests/test_overlay_shadow.py -q` exit 0.
- Report changed files, per-file summary, commands + exit codes, write-scope confirmation.
