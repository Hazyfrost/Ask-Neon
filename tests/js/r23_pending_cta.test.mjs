import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  collectPendingActions,
  formatForkSnapshotSixFields,
  PENDING_ACTION_CODES,
} from "../../ui/overlay/src/loop/loop_view_model.mjs";
import {
  formatPendingElapsed,
  describeDisabledAction,
} from "../../ui/overlay/src/loop/action_feedback.mjs";
import { normalizeWorkspaceInfo } from "../../ui/overlay/src/workspace_whitelist.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "../..");
const src = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const bannerSrc = fs.readFileSync(
  path.join(root, "ui/overlay/src/loop/PendingActionBanner.jsx"),
  "utf8"
);
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");

test("R23 deep panel exposes a top pending-action CTA before blocking/policy details", () => {
  const ctaIdx = src.indexOf('data-loop-pending-cta="true"');
  const blockingIdx = src.indexOf('className="loop-blocking-list"');
  assert.ok(ctaIdx > 0, "main.jsx missing pending CTA marker");
  assert.ok(blockingIdx > 0, "main.jsx missing blocking list");
  assert.ok(ctaIdx < blockingIdx, "pending CTA must render above blocking details");
  assert.match(src, /待确认操作/);
  assert.match(src, /先点「审方案」触发 Plan Gate/);
  assert.match(src, /Plan Gate 已通过：请点击「审批路线图」锁定方案/);
  assert.match(src, /当前工单待放行：点击「放行执行」后开始执行/);
});

test("R23 pending CTA keeps explicit local confirmation commands and disabled hints", () => {
  for (const command of [
    'sendLoopCommand("review_plan")',
    'sendLoopCommand("approve_roadmap", { user_confirmed: true })',
    'sendLoopCommand("confirm_order", { user_confirmed: true })',
    'sendLoopCommand("request_diff_gate")',
    'sendLoopCommand("accept_phase", { user_confirmed: true })',
    'sendLoopCommand("reject_phase", { user_confirmed: true })',
  ]) {
    assert.ok(src.includes(command), `main.jsx missing ${command}`);
  }
  assert.match(src, /请先点击「审方案」并等待 Plan Gate 返回 PASS\/WARN/);
  assert.match(src, /Plan Gate 结论为 BLOCK，请先修改路线图并重新审阅/);
});

test("R23 unified aggregator maps all 7 pending blocker classes and exact count", () => {
  const ws = normalizeWorkspaceInfo(
    {
      path: "C:\\work\\repo",
      status: "can_add",
      can_add: true,
      exists: true,
      source: "session_bound",
    },
    { connected: true }
  );
  const aggregate = collectPendingActions(
    {
      loop_run_id: "loop-1",
      roadmap: { approved_by_user: false, status: "draft" },
      plan_gate_task: { verdict: "PASS", review_state: "COMPLETED" },
      phases: [
        {
          phase_id: "p1",
          phase_seq: 1,
          state: "WAIT_USER_ACCEPT",
          latest_order: { order_id: "ord-1", status: "STAGED" },
        },
      ],
      blocking: [
        { code: "ROADMAP_PENDING_APPROVAL" },
        { code: "ORDER_PENDING_USER_CONFIRM" },
        { code: "PHASE_AWAITING_USER_ACCEPTANCE" },
        { code: "PHASE_ESCALATED" },
        { code: "DECISION_POINT_PENDING" },
      ],
      decision_points: [
        { decision_id: "dp_db", title: "数据库迁移方式", status: "pending", summary: "后期难改" },
      ],
    },
    {
      activeLoopId: "loop-1",
      connected: true,
      workspaceView: ws,
      openActions: [
        {
          id: "act-data-1",
          kind: "data_request",
          title: "Gemini 请求读取源码",
          detail: { purpose: "审阅方案", reason: "需要对照接口", targets_summary: "src/" },
          options: ["allow_once", "deny"],
        },
      ],
    }
  );

  assert.equal(aggregate.count, 7);
  for (const code of Object.values(PENDING_ACTION_CODES)) {
    assert.ok(aggregate.codes.includes(code), `missing pending code ${code}`);
  }
  const roadmap = aggregate.items.find((i) => i.code === "ROADMAP_PENDING_APPROVAL");
  assert.ok(roadmap.actions.some((a) => a.command === "review_plan"));
  assert.ok(roadmap.actions.some((a) => a.kind === "open_modal" && a.modalStep === "CONFIRM_PLAN_AND_RELEASE"));
  const order = aggregate.items.find((i) => i.code === "ORDER_PENDING_CONFIRM");
  assert.equal(order.actions[0].command, "confirm_order");
  assert.equal(order.actions[0].payload.user_confirmed, true);
  const accept = aggregate.items.find((i) => i.code === "PHASE_PENDING_ACCEPT");
  assert.ok(accept.actions.some((a) => a.modalStep === "CONFIRM_ACCEPT_PHASE"));
  const escalation = aggregate.items.find((i) => i.code === "ESCALATION_PENDING");
  assert.ok(escalation.actions.some((a) => a.kind === "open_advanced"));
  const decision = aggregate.items.find((i) => i.code === "DECISION_POINT_PENDING");
  assert.ok(decision.actions.some((a) => a.kind === "focus_decisions"));
  const dataReq = aggregate.items.find((i) => i.code === "DATA_REQUEST_PENDING");
  assert.ok(dataReq.actions.some((a) => a.kind === "resolve_action" && a.option_id === "allow_once"));
  assert.ok(dataReq.actions.some((a) => a.kind === "resolve_action" && a.option_id === "deny"));
  const workspace = aggregate.items.find((i) => i.code === "WORKSPACE_NOT_ALLOWED");
  assert.ok(workspace.actions.some((a) => a.kind === "workspace_add" && a.requiresConfirm === true));
});

test("R23 aggregator adds disabled reasons, offline gating, elapsed timer and timeout retry helper", () => {
  const ws = normalizeWorkspaceInfo(
    {
      path: "C:\\work\\repo",
      status: "can_add",
      can_add: true,
      exists: true,
      source: "session_bound",
    },
    { connected: true }
  );
  const offline = collectPendingActions(
    {
      loop_run_id: "loop-2",
      roadmap: { approved_by_user: false },
      plan_gate_task: { verdict: "" },
      blocking: [{ code: "ROADMAP_PENDING_APPROVAL" }],
    },
    { activeLoopId: "loop-2", connected: false, workspaceView: ws }
  );
  const roadmap = offline.items.find((i) => i.code === "ROADMAP_PENDING_APPROVAL");
  const approve = roadmap.actions.find((a) => a.key === "approve_and_release");
  assert.equal(approve.disabled, true);
  assert.match(approve.disabledReason, /Daemon 离线|PASS\/WARN/);
  const workspace = offline.items.find((i) => i.code === "WORKSPACE_NOT_ALLOWED");
  assert.equal(workspace.actions[0].disabled, true);
  assert.match(workspace.actions[0].disabledReason, /离线|不可/);

  assert.equal(formatPendingElapsed([{ created_at: 1000 }], 1400), "");
  assert.equal(formatPendingElapsed([{ created_at: 1000 }], 3300), "已等待 2s");
  const hint = describeDisabledAction(
    { disabled: true, disabledReason: "等待 Plan Gate 返回 PASS 后可批准", nextStep: "先审方案" }
  );
  assert.equal(hint.disabled, true);
  assert.match(hint.reason, /等待 Plan Gate/);
  assert.equal(describeDisabledAction({}, { online: false }).disabled, true);
});

test("R23 fork summary exposes six deterministic fields and UI markers", () => {
  const text = formatForkSnapshotSixFields({
    fork_snapshot_id: "fork-1",
    source_type: "manual",
    payload: {
      original_goal: "实现 R23",
      completed_work: ["方案", "实现"],
      key_decisions_and_rejected: "保留本地确认",
      important_files: "daemon/main.py",
      open_issues: "无",
      prior_advice_and_resolution: "采纳",
    },
  });
  for (const label of [
    "原始目标",
    "已完成工作",
    "关键决策与已否决方案",
    "重要文件",
    "未决问题",
    "既往建议与处理",
  ]) {
    assert.ok(text.includes(label), `missing fork field ${label}`);
  }
  assert.ok(bannerSrc.includes("data-r23-pending-banner"));
  assert.ok(bannerSrc.includes("data-r23-disabled-reason"));
  for (const marker of [
    "pendingActions={loopPendingActions}",
    "PendingActionBanner",
    "data-pending-count={pendingActionCount}",
    "data-r23-memory-panel",
    "data-r23-memory-add",
    "data-r23-memory-deactivate",
    "data-r23-fork-panel",
    "data-r23-fork-seal",
    "data-r23-fork-continue",
    "data-r23-fork-copy",
    "data-r23-whitelist-panel",
    "data-r23-whitelist-list",
  ]) {
    assert.ok(src.includes(marker), `main.jsx missing R23 marker ${marker}`);
  }
  assert.ok(bannerSrc.includes("data-r23-disabled-reason"));
  assert.match(src, /openR24Advanced\(\)/);
  assert.match(src, /list_workspaces/);
  assert.match(src, /project_memory_op/);
  assert.match(src, /session_fork_snapshot/);
});

test("R23 built overlay bundle includes pending CTA, feedback elapsed and advanced tool markers", () => {
  const feedbackSrc = fs.readFileSync(
    path.join(root, "ui/overlay/src/loop/action_feedback.mjs"),
    "utf8"
  );
  assert.ok(feedbackSrc.includes("已等待"), "action_feedback.mjs missing elapsed label");
  for (const marker of [
    "data-loop-pending-cta",
    "scrollbar-width",
    "review_plan",
    "approve_roadmap",
    "confirm_order",
    "request_diff_gate",
    "accept_phase",
    "reject_phase",
    "data-r23-pending-banner",
    "data-r23-disabled-reason",
    "data-r23-memory-panel",
    "data-r23-fork-panel",
    "data-r23-whitelist-panel",
    "data-r28-feedback-elapsed",
  ]) {
    assert.ok(bundle.includes(marker), `bundle.js missing ${marker}`);
  }
});
