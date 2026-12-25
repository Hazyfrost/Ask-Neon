# P2c E2E Verify Script Contract v1

Scope: create ONLY new `scripts/e2e_pwa_shell_verify.py`. Do not edit other files.

## Requirements
- CLI via argparse: `--out-dir` (default `artifacts/e2e_pwa_shell`), `--daemon-url` (default `http://127.0.0.1:28799`), `--cpu-sample-seconds` (float, default 30; 0 disables CPU sampling; alias `--skip-cpu-sample` optional), `--record-manual` repeatable `name=status[:note]` where names among `narrow_440_chinese_ime`, `paste_image_upload`, `model_thinking_menu`, `drag_follow_60ms`, `minimize_follow` and status `pass|fail|pending`; when `--record-manual` given, update existing report in out-dir without re-running automated probes and exit 0. `--help` documents everything.
- Output `e2e_report.json` in out-dir: `{generated_at, updated_at, daemon_url, out_dir, mode, automated: {...}, manual: {...}, summary: {automated_passed, automated_failed, automated_skipped, manual_passed, manual_failed, manual_pending}}`. JSON-serializable, no secrets/tokens.
- Automated section (honest; if unavailable mark `{"status":"skipped","reason":...}`, never fabricate pass):
  1. `hidden_session_switch_no_navigate`: run focused pytest node `tests/test_shell_follow_focus.py::test_hidden_session_switch_defers_without_activate_ws` via subprocess (`sys.executable -m pytest ... -q`) and record exit code.
  2. `expand_sync`: run focused pytest node `tests/test_shell_follow_focus.py::test_flush_when_expanded_publishes_and_clears_pending` recording exit code.
  3. `approval_cards_roundtrip`: run focused pytest node `tests/test_overlay_shadow.py::test_overlay_commands_bridge_stream_and_session_switch` (it already uses embedded_legacy override) AND (`tests/test_shell_phase1.py`) for approval/snapshot coverage; if live daemon reachable optionally GET `{daemon_url}/healthz` (skip gracefully on failure, never fatal). Record command + exit code.
  4. `legacy_pwa_shell_roundtrip`: run focused pytest on `tests/test_window_shell.py` and record exit code.
  5. `cpu_regression_sample`: if `--cpu-sample-seconds > 0`, sample current process CPU via `time.process_time()` over the interval plus if daemon PID discoverable (from daemon-url? optional, skip gracefully) record `{status:"passed", sample_seconds, cpu_seconds, cpu_percent, note}`; do not sleep if record-manual mode.
  Use `sys.executable -m pytest ... -q` subprocesses with cwd = repo root (parent of scripts dir), timeout ~120s each; capture returncode + short tail.
- Manual section defaults for the 5 checks: `{status:"pending", note:"", updated_at:null}`; `--record-manual name=status[:note]` updates matching entry `updated_at=iso now`, preserves others, recomputes summary. Include manual checklist descriptions in report (e.g. `manual_guide` dict mapping check->what to verify at 440px).
- Keep script deterministic; ensure out-dir auto-created; temp files avoided.

## Verify
`python -m py_compile scripts/e2e_pwa_shell_verify.py`; `python scripts/e2e_pwa_shell_verify.py --help`; run `--record-manual` into temp out-dir and inspect JSON keys; optionally run with `--cpu-sample-seconds 0 --out-dir <temp>` once to ensure automated section completes reasonably (<4 min) and prints summary. Report commands + exit codes, write scope.
