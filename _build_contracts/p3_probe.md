# P3 Probe Parameterization Contract v1

Scope: edit ONLY `scripts/probe_pwa_shell.py`. Read the existing 1500-line script in slices first and preserve its existing probe coverage and working checks.

## Requirements
1. Remove hardcoded `ORIGINAL_PID=22256` and any hardcoded scratch paths (e.g. fixed `SCRATCH` / absolute user paths); derive defaults from `__file__` / cwd (e.g. default out-dir `artifacts/probe_pwa_shell`).
2. Add `argparse` CLI:
   - `--pid` (int, default 0 = auto-detect Antigravity process if existing logic supports, otherwise required/optional with clear message)
   - `--hwnd` (int, optional; default existing HWND discovery / PWA scan)
   - `--out-dir` (default `artifacts/probe_pwa_shell`)
   - `--daemon-url` (default `http://127.0.0.1:28799`)
   - `--record-manual` action (collect manual check results) supporting e.g. `--record-manual chinese_ime=pass --record-manual image_upload=fail --manual-note "..."` or repeatable `name=status[:note]`; accepted names `chinese_ime`, `image_upload`, `model_thinking_menu`, `narrow_scroll`; statuses `pass|fail|pending`. When `--record-manual` is given, update existing `phase0_probe_report.json` in out-dir (create if missing) without re-running destructive/heavy probes, attach `phase0_gemini_440.png` path if present, and exit 0. Document in `--help`.
3. DWM attribute checks:
   - Attributes 34/35/36 are Set-only: assert only `DwmSetWindowAttribute == S_OK`; if `DwmGetWindowAttribute` readback fails, record `readback: "set_only_expected"` (not a failure). If readback succeeds record value.
   - Attributes 33 (rounded corners) and 9 (dark/immersive mode) keep readback assertion (failure => check failed).
   - Optional 1px border color sampling if simple and safe; if not feasible skip cleanly.
4. Report `phase0_probe_report.json` in out-dir: JSON-serializable, no tokens/secrets, includes pid/hwnd/daemon_url/out_dir, PWA window recognition, DWM results, focus/activation, layered translucency feasibility verdict, `manual` section with the 4 checks (`status`, `note`, `updated_at`), and `screenshot` field pointing to `phase0_gemini_440.png` when present. Do not invent pass results for manual checks that were not recorded (use `pending`).
5. Keep existing tests/checks functional; guard Win32 calls so `--help` and `--record-manual` work without requiring live windows.

## Verify
- `python -m py_compile scripts/probe_pwa_shell.py` exit 0.
- `python scripts/probe_pwa_shell.py --help` exit 0 and shows all new flags.
- Report changed sections, commands + exit codes, write-scope confirmation.
