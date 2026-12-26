#!/usr/bin/env node
// R46 BOSS strict guard hook (PreToolUse).
// Reads one hook JSON payload from stdin, checks ~/.ag-advisor/boss_state.json,
// and denies Antigravity main-agent implementation tools while allowing read,
// reporting, scheduling, management and Subject Harness dispatch tools.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const MAX_STDIN_BYTES = 2 * 1024 * 1024;

const ALLOW_PATTERNS = [
  /read_file/i,
  /read_slices/i,
  /search/i,
  /find/i,
  /list/i,
  /status/i,
  /get_/i,
  /inspect/i,
  /view/i,
  /grep/i,
  /glob/i,
  /stat/i,
  /diff/i,
  /outline/i,
  /delegate_heavy_subagent/i,
  /offload_fast_task/i,
  /submit_and_wait/i,
  /abort_subagent/i,
  /get_task_status/i,
  /harness/i,
  /native_subagent/i,
  /boss_manager/i,
  /advisor_/i,
  /schedule/i,
  /dispatch/i,
  /report/i,
  /claim/i,
  /propose_ag_directive/i,
  /write_planning_doc/i,
  /memory_write_op/i,
  /session_fork_snapshot/i,
];

const WRITE_PATTERNS = [
  /write_file/i,
  /write_to_file/i,
  /edit_file/i,
  /apply_edits?/i,
  /create_file/i,
  /replace_file/i,
  /delete_file/i,
  /move_file/i,
  /run_command/i,
  /shell/i,
  /terminal/i,
  /powershell/i,
  /bash/i,
  /exec/i,
  /patch/i,
  /mkdir/i,
  /rmdir/i,
];

function defaultStatePath(env = process.env) {
  const explicit = String(env.AG_ADVISOR_BOSS_STATE || "").trim();
  if (explicit) return path.resolve(explicit.replace(/^~(?=$|[\\/])/, os.homedir()));
  const home = String(env.AG_ADVISOR_HOME || "").trim() || path.join(os.homedir(), ".ag-advisor");
  return path.join(home, "boss_state.json");
}

function readState(options = {}) {
  const file = options.statePath ? path.resolve(options.statePath) : defaultStatePath(options.env || process.env);
  try {
    if (!fs.existsSync(file)) return {};
    const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function extractToolName(payload) {
  if (!payload || typeof payload !== "object") return "";
  // Antigravity nests the call: {"toolCall": {"name": ..., "args": ...}}.
  const candidates = [
    payload.toolCall?.name, payload.tool_name, payload.toolName, payload.name, payload.tool, payload.action,
  ];
  for (const c of candidates) {
    if (typeof c === "string" && c.trim()) return c.trim();
  }
  return "";
}

function extractEventName(payload) {
  if (!payload || typeof payload !== "object") return "";
  const candidates = [payload.hook_event_name, payload.hookEventName, payload.event, payload.event_name, payload.type];
  for (const c of candidates) {
    if (typeof c === "string" && c.trim()) return c.trim();
  }
  return "";
}

function isWriteTool(toolName) {
  const name = String(toolName || "").trim();
  if (!name) return false;
  if (ALLOW_PATTERNS.some((re) => re.test(name))) return false;
  if (WRITE_PATTERNS.some((re) => re.test(name))) return true;
  return /^(write|edit|apply|create|delete|remove|move|rename|run_|exec|shell)/i.test(name);
}

export function evaluateHookPayload(payload, state, env = process.env) {
  if (!state || state.active !== true || state.boss_strict_mode === false) {
    return { allowed: true, code: "BOSS_INACTIVE" };
  }
  const event = extractEventName(payload);
  if (event && !/pre[_-]?tool[_-]?use|pretooluse/i.test(event)) {
    return { allowed: true, code: "NOT_PRE_TOOL_USE" };
  }
  if (state.allow_gemini_exception === true) {
    return { allowed: true, code: "BOSS_EXCEPTION_ESCAPE_HATCH" };
  }
  const actor = String(
    env.AG_ADVISOR_ACTOR_ROLE || payload?.actor_role || payload?.actorRole || "ag_boss_manager",
  ).toLowerCase();
  if (["gemini_lead", "gemini-lead", "local_user", "user", "system"].includes(actor)) {
    return { allowed: true, code: "ACTOR_ALLOWED" };
  }
  const toolName = extractToolName(payload);
  if (!toolName) return { allowed: true, code: "FAIL_OPEN_NO_TOOL" };
  if (!isWriteTool(toolName)) {
    return { allowed: true, code: "READ_OR_DISPATCH_ALLOWED" };
  }
  return {
    allowed: false,
    code: "BOSS_MAIN_AGENT_IMPLEMENTATION_FORBIDDEN",
    reason:
      `BOSS strict mode blocks main-agent implementation tool '${toolName}'. ` +
      "Only report, schedule, manage and dispatch (e.g. delegate_heavy_subagent) are allowed.",
  };
}

export function renderHookDecision(decision) {
  if (decision.allowed) return "{}";
  const reason = String(decision.reason || decision.code || "blocked by BOSS guard");
  return JSON.stringify({
    decision: "block",
    reason,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: reason,
    },
  });
}

function logBestEffort(message, env = process.env) {
  try {
    const file = env.AG_ADVISOR_BOSS_GUARD_LOG || path.join(path.dirname(defaultStatePath(env)), "boss_guard_hook.log");
    fs.appendFileSync(file, `${new Date().toISOString()} ${String(message).slice(0, 500)}\n`, "utf8");
  } catch {
    /* best effort */
  }
}

function runMain() {
  let raw = "";
  try {
    raw = fs.readFileSync(0, "utf8").slice(0, MAX_STDIN_BYTES);
  } catch {
    raw = "";
  }
  let payload = {};
  try {
    payload = raw.trim() ? JSON.parse(raw) : {};
  } catch {
    payload = {};
  }
  const state = readState();
  const decision = evaluateHookPayload(payload, state);
  if (!decision.allowed) logBestEffort(`${decision.code} ${extractToolName(payload)}`);
  process.stdout.write(renderHookDecision(decision) + "\n");
}

function isMain() {
  try {
    const self = path.resolve(fileURLToPath(import.meta.url)).toLowerCase();
    const argv = path.resolve(process.argv[1] || "").toLowerCase();
    return self === argv;
  } catch {
    return false;
  }
}

if (isMain()) runMain();
