# P2b Binding State Machine Contract v1

Scope: edit ONLY new `browser_bridge/binding_state.js`, `browser_bridge/manifest.json`, `browser_bridge/background.js`, `browser_bridge/content.js`, new `tests/js/binding_state.test.mjs`, new `tests/test_binding_state_js.py`. Preserve all P0/P1 features. Edit early (12-turn cap).

## 1. `browser_bridge/binding_state.js` (new UMD module)
- UMD wrapper: Node CommonJS `module.exports` + browser global `globalThis.AGBindingState` (works when imported by `node --test` .mjs via `import` default or `createRequire`; test accordingly).
- Export `evaluateChatUrlBinding` extracted faithfully from `background.js` (~L423-515 + helpers it uses such as Gemini URL normalization / chat id extraction). Copy required pure helpers into module so it is standalone; semantics MUST match existing behavior exactly (bound exact chat match, drifted, inactive/non-Gemini/login).
- Export `BindingStateMachine`:
  - `constructor(opts)` optional `{ignoredUrl, boundUrl}`.
  - `evaluate(currentUrl, boundUrl)` -> `"bound" | "drifted" | "ignored_for_url" | "inactive"` (inactive for empty/non-Gemini/login/accounts.google.com redirect URLs; ignored_for_url when drifted current matches recorded ignored URL key; third new URL still drifted).
  - `ignoreCurrent(currentUrl, boundUrl)` / `ignoreForUrl(...)`: store ignored URL key, return state `"ignored_for_url"`.
  - `returnToBound()`: clear ignored; return `{action:"navigate", targetUrl:<boundUrl>, clearIgnore:true}`.
  - `onActivate({boundUrl, targetUrl, currentUrl, requireVisible, visible, deferIfDraft, draftProtected})`: decisions in priority order:
    - non-Gemini/empty/login target or bound -> `{action:"noop", state:"inactive"}`;
    - `requireVisible && visible === false` -> `{action:"wait", state:"not_visible"}`;
    - target equals bound -> `{action:"stay", state:"bound"}`;
    - drifted target and `deferIfDraft && draftProtected` -> `{action:"defer", state:"deferred_draft"}` (never overwrite draft);
    - drifted target and not ignored -> `{action:"prompt", state:"drifted"}` (never auto navigate);
    - ignored_for_url (current matches ignored url and no explicit return) -> stays `{action:"stay_ignored", state:"ignored_for_url"}`;
    - new third URL -> drifted prompt again;
    - explicit return-to-bound API -> navigate + clear ignore.
  - Also expose `normalizeUrl` / `isGeminiChatUrl` helpers if useful.

## 2. `browser_bridge/manifest.json`
- `content_scripts[0].js`: `["binding_state.js", "content.js"]`.

## 3. `browser_bridge/background.js`
- Top: `try { importScripts("binding_state.js"); } catch (e) {}` (classic SW). If `globalThis.AGBindingState && AGBindingState.evaluateChatUrlBinding` exists, make existing `evaluateChatUrlBinding` delegate to it; keep existing fallback function body if module absent. Do not break P0/P1 behavior (`require_visible`/`defer_if_draft`, draft query, diff fetch, token).
- Optional minimal use of `BindingStateMachine` for drifted/ignored checks if low risk; no behavior regressions.

## 4. `browser_bridge/content.js`
- Minimal safe integration: if `globalThis.AGBindingState && AGBindingState.BindingStateMachine` exists, instantiate/use it in shell mismatch/rebind/dismiss paths (or at least in `shellNavMismatch()` comparison) with existing behavior as fallback; do not regress existing UI (回绑定/忽略 actions remain). Only do simple edits; keep syntax valid.

## 5. Tests
- `tests/js/binding_state.test.mjs` with `node:test` + `node:assert/strict`: options listed in contract: exact bound; drifted; ignored_for_url; third URL re-drifted; DRAFT_PROTECTED -> deferred_draft; returnToBound clears ignore & navigates; non-Gemini/empty/login redirect -> inactive noop; require_visible -> wait; target equals bound -> stay. Use realistic Gemini URLs `https://gemini.google.com/app/<id>` / `/u/0/app/<id>`.
- `tests/test_binding_state_js.py`: subprocess runs `node --test tests/js/binding_state.test.mjs` with cwd repo root; assert exit 0; skip if `shutil.which("node") is None`.

## Verify
- `node --check browser_bridge/binding_state.js`, `node --check browser_bridge/background.js`, `node --check browser_bridge/content.js` exit 0.
- `node --test tests/js/binding_state.test.mjs` exit 0.
- `python -m pytest tests/test_binding_state_js.py tests/test_shell_follow_focus.py -q` exit 0.
- Report files, per-file summary, commands + exit codes, write scope.
