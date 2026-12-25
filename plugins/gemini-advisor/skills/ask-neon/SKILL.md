---
name: ask-neon
description: Use the Ask-Neon (R36) file-backed handoff, atomic tickets, progress/resume workflow and CLI when consulting Neon/Gemini for planning, debugging or review.
---

# Ask-Neon Context Guard (R36)

Use this skill whenever consulting Neon/Gemini for planning, debugging or review.
The main Agent is a thin dispatcher: Neon produces large plans/diffs, files are the
state bus, and only a compact receipt (≤300 tokens by default) returns to the main
Agent.

## Commands

```powershell
# Render prompt templates (plan / debug / review); auto-injects redacted docs/planning/* project fact base
# Use --workspace <dir> to point at the repo and --no-project-context to disable injection
python scripts/ask_neon.py prompt --mode plan --task "拆分 R38 实现"
python scripts/ask_neon.py prompt --mode debug --error "<exact traceback>" --snippet "<suspect function>"

# File-backed handoff: writes .agent/plans/plan-<timestamp>.md (or --topic stable file), prints compact JSON receipt
python scripts/ask_neon.py handoff --mode plan --workspace . --input reply.md
python scripts/ask_neon.py handoff --mode debug --workspace . --text "<short answer>"

# Stable topic overwrite requires the previous sha256 (optimistic lock; CONFLICT returns current_sha256)
python scripts/ask_neon.py handoff --mode plan --workspace . --topic wave1-plan --input reply.md --expected-sha256 <sha256>

# End-to-end runner: ASK_NEON_CMD or --runner-cmd receives the prompt on stdin and returns Neon's raw reply
# Without a runner, `run` returns RUNNER_NOT_CONFIGURED; use --print-prompt to preview the injected prompt
python scripts/ask_neon.py run --mode plan --workspace . --task "拆分 R38 实现" --runner-cmd "<command>"
python scripts/ask_neon.py run --mode plan --workspace . --task "拆分 R38 实现" --print-prompt

# Atomic ticket validation / export and lint
python scripts/ask_neon.py tickets .agent/plans/plan-<timestamp>.md --workspace .
python scripts/ask_neon.py lint .agent/tasks/01-<slug>.md

# Progress state + lossless resume (after each ticket, or before /clear or a new session)
python scripts/ask_neon.py progress --workspace . --goal "R38" --ticket-id 01-panel --status in_progress \
  --changed-files "mcp_bridge/server.py,ui/panel.jsx" --verify-cmd "pytest tests/test_r38.py" --verify-result "passed" \
  --next-ticket .agent/tasks/02-next.md
python scripts/ask_neon.py resume --workspace . --json
```

## Hard rules

- **Plan mode**: complex tasks must be split into multiple atomic tickets
  `.agent/tasks/NN-<slug>.md`; never return one monolithic long document. Each ticket
  uses the exact format:
  ```markdown
  ## Ticket 01: <slug>
  - order_id: 01-<slug>
  - allowed_files: path/a.py, path/b.py
  - verify: pytest tests/test_x.py
  - goal: one-line outcome
  - contract: interface contract / pseudocode-level change intent
  - steps:
    1. ...
  ```
  Each ticket touches **1–3 files**, is ≤120 lines, has one executable `verify`
  command, and never pastes unmodified source dumps (>30 fenced lines), long
  `方案 A/B/C` / `Option A/B/C` comparisons, or basic-concept explanations.
- **Debug mode**: send only the exact traceback + suspect function/snippet + one-line
  problem statement. Output is capped at ≤300 characters (receipt also ≤300 tokens),
  with no replanning/refactoring. Use `review` mode for concise blocking findings.
- **Handoff**: full Neon replies are redacted (`daemon.redactor.redact_secrets`) and
  atomically written to `.agent/plans/` with frontmatter metadata (mode/model/thinking/
  created_at/session/turn). Default tool output is the compact receipt (path, sha256,
  summary, next step, ticket paths) capped at 300 tokens (configurable 200–400).
  `--full` explicitly inlines the redacted full text; default never does.
- **Topic overwrite / optimistic lock**: use `--topic <name>` for a stable path
  `.agent/plans/plan-<slug>.md`. Overwriting an existing explicit/topic target requires
  `--expected-sha256 <current sha256>`; mismatch or missing lock returns `CONFLICT` with
  `current_sha256`, preserving human edits.
- **Project fact base**: `prompt` and `run` auto-read `docs/planning/00_PROJECT_BRIEF.md`,
  `01_CURRENT_PHASE.md`, `02_FILE_INDEX.md` from `--workspace`, redact secrets, bound
  the injected size, and append them to the prompt in all modes; `--no-project-context`
  disables this for a one-off call. For R40 freshness/refresh, run
  `python scripts/sync_planning_docs.py --workspace <dir> --mode check`
  (exit 0 ready, 2 missing/stale, 1 error), then `--mode init` to create missing docs
  and `--mode refresh` after file changes; `get_project_context` / `advisor_status`
  expose read-only `planning_freshness` (and `advisor_sync_planning` wraps the same
  check/init/refresh flow). Auto output stays inside `AG_AUTO` fences; human text and
  previously written file roles outside/inside are preserved.
- **Paths & security**: targets must stay inside the workspace (no `..`, absolute escape,
  or symlinks); files are written atomically via same-directory temp + `os.replace`.
- **Progress / resume**: update `.agent/progress.md` (5–10 lines: goal, current ticket,
  status, changed files/commit, verify command/result, blockers, next ticket, updated
  time) after every ticket. When context is halfway full, start a fresh session and feed
  `resume` output (progress + next ticket only) so work continues losslessly.
- **MCP bridge**: `advisor_control` `messages` automatically applies the same handoff to
  long Gemini/assistant answers in the session workspace. `params={"full": true}` inlines
  explicitly; `params={"handoff": false}` disables it; optional `params` keys `topic`,
  `plan_path`, `expected_sha256`, `handoff_mode` are supported.
- **Isolation**: with sub-agent support, delegate only the current atomic ticket (1–3
  files) to a fresh subagent and require a one-line PASS/FAIL + changed-file report.
  Without subagents, reset the session after each committed ticket using
  `.agent/progress.md` + the next ticket.
