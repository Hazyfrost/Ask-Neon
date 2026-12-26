import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { evaluateHookPayload, renderHookDecision } from "../../hooks/boss_guard_hook.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const HOOK = path.resolve(HERE, "../../hooks/boss_guard_hook.mjs");

const ACTIVE_STATE = {
  version: 1,
  active: true,
  collab_mode: "gemini_lead",
  architecture_mode: "boss",
  boss_strict_mode: true,
  allow_gemini_exception: false,
};

test("BOSS strict hook blocks main-agent implementation tools", () => {
  for (const tool of ["write_file", "edit_file", "run_command", "apply_edits", "delete_file"]) {
    const decision = evaluateHookPayload({ hook_event_name: "PreToolUse", tool_name: tool }, ACTIVE_STATE);
    assert.equal(decision.allowed, false, tool);
    assert.equal(decision.code, "BOSS_MAIN_AGENT_IMPLEMENTATION_FORBIDDEN");
    const rendered = JSON.parse(renderHookDecision(decision));
    assert.equal(rendered.decision, "block");
    assert.equal(rendered.hookSpecificOutput.permissionDecision, "deny");
  }
});

test("BOSS strict hook reads Antigravity's nested toolCall", () => {
  const call = (name) => ({ event: "PreToolUse", toolCall: { name, args: {} } });
  assert.equal(evaluateHookPayload(call("edit_file"), ACTIVE_STATE).allowed, false);
  assert.equal(evaluateHookPayload(call("read_file"), ACTIVE_STATE).allowed, true);
});

test("BOSS strict hook allows read, reporting, scheduling and dispatch tools", () => {
  for (const tool of [
    "read_file",
    "read_slices",
    "delegate_heavy_subagent",
    "offload_fast_task",
    "boss_manager_report",
    "boss_manager_claim",
    "propose_ag_directive",
    "get_worker_capabilities",
    "schedule",
  ]) {
    const decision = evaluateHookPayload({ event: "PreToolUse", tool_name: tool }, ACTIVE_STATE);
    assert.equal(decision.allowed, true, tool);
    assert.equal(decision.code, "READ_OR_DISPATCH_ALLOWED");
  }
});

test("BOSS hook inactive or exception hatch allows everything", () => {
  assert.equal(evaluateHookPayload({ tool_name: "write_file" }, { active: false }).allowed, true);
  assert.equal(
    evaluateHookPayload({ tool_name: "write_file" }, { ...ACTIVE_STATE, allow_gemini_exception: true }).allowed,
    true,
  );
  assert.equal(
    evaluateHookPayload({ hook_event_name: "PostToolUse", tool_name: "write_file" }, ACTIVE_STATE).allowed,
    true,
  );
  assert.equal(
    evaluateHookPayload(
      { hook_event_name: "PreToolUse", tool_name: "write_file" },
      ACTIVE_STATE,
      { AG_ADVISOR_ACTOR_ROLE: "gemini_lead" },
    ).allowed,
    true,
  );
});

test("BOSS hook CLI reads boss_state and emits deny JSON", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "boss-hook-"));
  const statePath = path.join(dir, "boss_state.json");
  fs.writeFileSync(statePath, JSON.stringify(ACTIVE_STATE), "utf8");
  const res = spawnSync(
    process.execPath,
    [HOOK],
    {
      input: JSON.stringify({ hook_event_name: "PreToolUse", tool_name: "write_file", tool_input: { path: "x" } }),
      encoding: "utf8",
      env: { ...process.env, AG_ADVISOR_BOSS_STATE: statePath, AG_ADVISOR_BOSS_GUARD_LOG: path.join(dir, "hook.log") },
    },
  );
  assert.equal(res.status, 0, res.stderr);
  const out = JSON.parse(res.stdout.trim());
  assert.equal(out.decision, "block");
  assert.equal(out.hookSpecificOutput.permissionDecision, "deny");

  fs.writeFileSync(statePath, JSON.stringify({ ...ACTIVE_STATE, active: false }), "utf8");
  const res2 = spawnSync(
    process.execPath,
    [HOOK],
    {
      input: JSON.stringify({ hook_event_name: "PreToolUse", tool_name: "write_file" }),
      encoding: "utf8",
      env: { ...process.env, AG_ADVISOR_BOSS_STATE: statePath, AG_ADVISOR_BOSS_GUARD_LOG: path.join(dir, "hook.log") },
    },
  );
  assert.equal(res2.status, 0, res2.stderr);
  assert.deepEqual(JSON.parse(res2.stdout.trim()), {});
  fs.rmSync(dir, { recursive: true, force: true });
});
