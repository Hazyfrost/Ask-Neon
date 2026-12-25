---
name: gemini-advisor
description: Use the Gemini Advisor L1 MCP App panel and local advisor bridge inside Antigravity without patching app.asar.
---

# Gemini Advisor (L1 MCP App)

Gemini Advisor can run as an official Antigravity MCP App plugin (L1 path). It does
not require patching `app.asar` or injecting a renderer preload, so it remains usable
when Electron ASAR integrity fuses are enabled or Antigravity updates.

## Open the panel

- Call the MCP tool `advisor_open_panel` to open the `Gemini Advisor` panel in an
  auxiliary pane or global surface.
- The panel is a self-contained MCP App resource (`ui://advisor/panel.html`). It renders
  daemon/bridge/tunnel/overlay-patch pills, the active session, workspace whitelist,
  pending actions, and shows an offline banner when the local daemon is unavailable.
- The panel refreshes data only through the app-only `advisor_app_action` tool using a
  fixed read-only action allowlist. Valve or consent keys are rejected.

## Local bridge

- All bridge tools forward to the local-only daemon at `http://127.0.0.1:28799` using
  `~/.ag-advisor/runtime.json`; if the daemon is offline, tools return
  `ADVISOR_DAEMON_OFFLINE` quickly instead of blocking Antigravity.
- Existing local bridge tools remain available for review, loop, memory, and
  agent-control operations, plus `advisor_fact_gate` for the mandatory
  reality-check / fact-correction gate.

## Reality check & fact gate

- Keep `docs/planning/00_PROJECT_BRIEF.md`, `01_CURRENT_PHASE.md`, and
  `02_FILE_INDEX.md` current. Gemini Web reads them zero-popup via remote
  `get_project_context` / `search_workspace`; unverified symbols or channels must
  be labeled `[待本地核实]`.
- Pass optional `file_manifest` (`path`/`name`/`role`/`key_exports`) to
  `advisor_push` or `advisor_control` uploads; missing entries fall back to
  `02_FILE_INDEX.md` and otherwise are marked `unannotated`.
- If a plan contains factual errors, do not edit around them: call
  `advisor_fact_gate` with `action="open"` and structured items
  `[{claim, evidence, impact, expected_fix}]`. Implementation/approval writes are
  hard-blocked with `FACT_CORRECTION_BLOCKED` until Gemini confirms corrections
  and `advisor_fact_gate(action="confirm", no_factual_conflict=true,
  confirmation_text=..., revised_plan_summary=...)` is recorded. Never fabricate
  confirmation.

## Gemini lead mode (REQ-010)

- In a session switched to `gemini_lead` (Gemini 主导), Gemini acts as the lead planner and
  the Antigravity main agent becomes the middle manager: it must not edit files directly; it
  decomposes `task_packet` directives, dispatches subagents, verifies, and reports back.
- Call `get_boss_facts` first for redacted local facts, then `propose_ag_directive` with a
  `task_packet` (workspace-relative `write_domain`/`allowed_paths`, `allowShell=false`,
  `allowWriteEdits=false` by default).
- Remote proposals only create `PENDING_LOCAL_CONFIRMATION`; never try to self-confirm or forge
  `confirmedByUser`/`status`/`release`/`confirmedAt`/`claimToken` fields. Only the local
  overlay/console user can confirm or reject.
- In `gemini_lead`, `loop_write_op` is rejected with `MODE_MISMATCH` (use deep collaboration for
  loop writes). Stay within the current session and its registered forks; never expose local
  absolute paths or secrets in facts, directives, or reports.

## Install as a plugin

Copy this `plugins/gemini-advisor` directory into the user plugin directory
(`%USERPROFILE%\.gemini\config\plugins\gemini-advisor`). When loaded directly from
the repository, `${PLUGIN_ROOT}/../..` resolves to the repository root; if copied,
set `mcp_config.json` `PYTHONPATH` to the repository root absolute path (or use a
directory junction pointing to the repo's `plugins\gemini-advisor`).
