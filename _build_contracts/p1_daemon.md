# P1 Config + Daemon + Workspace Diff Contract v1

Scope: edit ONLY `daemon/config.py`, `config.example.json`, `daemon/window_shell.py`, `daemon/main.py`, new `daemon/workspace_diff.py`, new `tests/test_shell_phase1.py`, and `tests/test_overlay_shadow.py` (one-line harness config override only). Do NOT restart/kill running daemon. Read target regions in slices; batch edits.

## 0. P0 follow-up fixes (do FIRST)
- `daemon/window_shell.py` `enter_full_escape`: currently calls `position_shell` twice (popover then dock_right). Fix to preserve existing `self._dock_mode`: choose `dock_mode = self._dock_mode if self._dock_mode in ("popover","dock_right") else "popover"`, `anchor = self.get_anchor() if dock_mode == "popover" else None`, call `position_shell(anchor=anchor, dock_mode=dock_mode, topmost=False, activate=False)` ONCE when visible. Add test in `tests/test_shell_phase1.py` (mock position_shell capturing kwargs / visible status) asserting dock_mode preserved.
- `tests/test_overlay_shadow.py` `test_overlay_commands_bridge_stream_and_session_switch` (~L577): change `running_overlay_harness(tmp_path)` to `running_overlay_harness(tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"})` with short comment: this legacy overlay immediate-activate test runs in embedded_legacy; pwa_shell hidden-deferral is tested in test_shell_follow_focus. Do not change assertions.

## 1. `daemon/config.py` + `config.example.json`
- Add `ShellPromptMacroConfig(BaseModel)` with `model_config = ConfigDict(extra="forbid", strict=True)`: `id: str`, `label: str`, `template: str`, `attach_diff: bool = False`.
- Add to `AdvisorConfig`: `shell_prompt_macros: list[ShellPromptMacroConfig] = Field(default_factory=list)`; `shell_inactive_translucent: bool = True`.
- Validator for `shell_prompt_macros`: reject non-list/invalid entries via ValueError; trim each macro (strip id/label; require non-empty id <=40 chars matching safe pattern `[A-Za-z0-9_-]+`, non-empty label <=60 chars, non-empty template); truncate template to 2000 chars; slice list to first 12; extra unknown fields must fail validation (extra="forbid"). Deduplicate/keep first on duplicate id or reject duplicates with ValueError (pick reject duplicates).
- Update `config.example.json` adding `"shell_inactive_translucent": true` and `"shell_prompt_macros": [...]` example (1-2 sample macros using such as `review_changes` etc., keep valid schema).

## 2. `daemon/window_shell.py`
- Inspect existing opacity/focus-watch code and reuse its layer-alpha helper. Add `self._inactive_translucent = True` in `__init__`.
- Add `set_inactive_translucent(self, enabled: bool, opacity: int | None = None) -> dict`: update `self._inactive_translucent = bool(enabled)`; if `opacity` not None clamp 80..255 and store as `_inactive_opacity` (match existing attr names); if disabled, force current alpha to 255 via existing layered-window alpha call (no-op safely if no live hwnd); if enabled, re-apply current inactive transparency when window currently visible and not focused (reuse existing helper). Return `{"ok": True, "inactive_translucent": ..., "inactive_opacity": ...}`.

## 3. New `daemon/workspace_diff.py`
- `collect_redacted_workdir_diff(workspace_path: str, *, max_bytes: int = 12000, redactor=None) -> dict`.
- Run `git -C <path> diff --no-color --no-ext-diff --staged` and `git ... diff --no-color --no-ext-diff` with pathspec exclusions for sensitive files: `.env`, `.env.*`, `*.pem`, `*.key`, `*secrets.*` (pass `-- .` plus `:(exclude)...` pathspecs; verify git accepts on Windows; if exclusion fails fall back to filtering file sections in Python). Combine staged+unstaged. Skip binary diffs (no `--binary`; filter `Binary files ... differ` sections optional).
- Apply existing redactor (inspect `daemon/redactor.py` for its redact function/class; instantiate default if None; if unavailable, apply conservative regex redaction for API keys/tokens/Bearer/private keys) to final diff text.
- Return dict `{"has_changes": bool, "diff": str, "truncated": bool, "stat": str, "files": list[str], "error": str|None}`. If no changes: `has_changes=False, diff=""`, files=[]. If combined diff bytes/chars exceed `max_bytes` (12000): compute `git diff --stat` (staged+unstaged) into `stat`, take first 10000 chars of redacted diff + `\n... [diff truncated: N chars total; showing first 10000]\n` and set `truncated=True`. Do not raise on non-git dir: return `has_changes=False, error=...`.

## 4. `daemon/main.py`
- HTTP route `POST /api/shell/workdir_diff` in `create_local_app` (existing middleware already validates Host + Bearer): Pydantic/body parse `{"advisor_session_id": str}`; look up session via existing db (`self.db.get_session` or storage helper used elsewhere), 404 JSON if missing; get `workspace_path`; validate it is inside `config.allowed_workspaces` (use existing helper if present); run `collect_redacted_workdir_diff` via `await asyncio.to_thread(...)`; return JSON `{"ok": True, "has_changes": ..., "diff": ..., "truncated": ..., "stat": ..., "files": ..., "workspace_name": os.path.basename(ws)}`.
- `_shell_state_snapshot`: add:
  - `"inactive_translucent"`: from `_shell_state.get("inactive_translucent")` else `config.shell_inactive_translucent`.
  - `"shell_prompt_macros"`: list of `{id,label,template,attach_diff}` from `config.shell_prompt_macros`.
  - `"status_lights"`: `{"daemon": "ok"|"reconnecting"|"offline", "tunnel": "running"|"disabled"|"error", "approval": "idle"|"pending"|"paused", "approval_count": int}`. Derive: daemon = "ok" if `ws_hub.has_role("pwa_bridge")` else ("reconnecting" if server running else "offline" — inspect existing bridge health fields; use `has_role("pwa_bridge")` -> ok, else reconnecting/offline based on `_bridge_pwa_health` or last handshake); tunnel from existing `tunnel_manager.status()` fields (`running` -> running, else enabled/error/disabled safely); approval: `config.paused_writes`/state paused -> "paused", else if open actions count (`_open_actions_for_session(active)` or state `has_open_actions`/`open_actions`) > 0 -> "pending" with count, else "idle". Keep total open count across active session.
- `shell_set_opacity` action branch: accept `{"enabled": bool, "opacity": int?}` plus legacy `{"opacity": int}`. For enabled: update state `inactive_translucent`, clamp opacity 80..255, call `window_shell.set_inactive_translucent(enabled, opacity)`; update `_shell_state`; broadcast `_broadcast_shell_state()`; persist atomically to `config.json` ONLY if `self.config_path`/existing config file path attr exists (inspect how config path is stored): write temp file in same dir then `os.replace`, updating only `shell_inactive_translucent` / `shell_inactive_opacity` keys preserving all other existing JSON keys; never write defaults at startup. Return ack with ok, shell_state, inactive_translucent/opacity. Also ensure `bridge_shell_cmd` path supports this action/payload if it proxies shell commands (inspect existing branch).
- Initialize `self._shell_state["inactive_translucent"]` from config default at init (where existing `_shell_state` initialized) without writing config back.

## 5. Tests `tests/test_shell_phase1.py`
- Config: valid macros accepted; >12 sliced; template >2000 truncated; extra field rejected; `shell_inactive_translucent` default True.
- `window_shell.set_inactive_translucent(False)` forces alpha 255 (mock/fake Win32 layered calls like existing window_shell tests or monkeypatch helper), `enabled=True` applies configured alpha.
- `workspace_diff`: create temp git repo with a changed file and a `.env` file/secret -> diff redacts secret and excludes `.env`; large diff > max_bytes -> `truncated=True` and `stat` non-empty; clean repo -> `has_changes=False`.
- Snapshot: `status_lights` keys/values and `shell_prompt_macros` / `inactive_translucent` present (reuse minimal fake or test via config-only helper if feasible).

## Verify
`python -m pytest tests/test_shell_phase1.py tests/test_config.py -q` (adapt existing config test file name if any) + `python -m py_compile daemon/config.py daemon/workspace_diff.py daemon/main.py daemon/window_shell.py`. Report files, summary, command + exit codes, write scope.
