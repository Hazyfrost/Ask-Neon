import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  R45_OP_TIERS,
  opTierLabel,
  opTypeLabel,
  approvalStatusLabel,
  billingDomainLabel,
  desktopApprovalFromEvent,
  mergeDesktopApproval,
  resolveDesktopApproval,
  updateDesktopApprovalAfterDecision,
  mergeDesktopBinding,
  buildApprovalCard,
  buildDesktopDecisionPayload,
  formatBillingUsageBadge,
  buildHarnessStatusView,
} from "../../ui/overlay/src/r45_r46_logic.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");

test("r45/r46 logic labels and tiers", () => {
  assert.deepEqual(R45_OP_TIERS, ["T1", "T2", "T3"]);
  assert.equal(opTierLabel("t1"), "T1 低风险");
  assert.equal(opTierLabel("T2"), "T2 需本地确认");
  assert.equal(opTierLabel("T3"), "T3 高危拦截");
  assert.equal(opTierLabel(""), "未分级");
  assert.equal(opTypeLabel("direct_edit"), "桌面端编辑");
  assert.equal(opTypeLabel("create_file"), "新建文件");
  assert.equal(opTypeLabel("bootstrap_project"), "新建并绑定项目");
  assert.equal(opTypeLabel("rollback"), "回滚文件");
  assert.equal(opTypeLabel("custom"), "custom");
  assert.equal(approvalStatusLabel("pending_local_approval"), "等待本地确认");
  assert.equal(approvalStatusLabel("COMPLETED"), "已完成");
  assert.equal(approvalStatusLabel("REJECTED"), "已拒绝");
  assert.equal(approvalStatusLabel("EXPIRED"), "已过期");
  assert.equal(approvalStatusLabel(""), "未知");
  assert.equal(billingDomainLabel("antigravity_native"), "Antigravity 原生额度");
  assert.equal(billingDomainLabel("external_cheap"), "外部便宜通道");
  assert.equal(billingDomainLabel("external_mid"), "外部中档通道");
  assert.equal(billingDomainLabel("mystery"), "mystery");
  assert.equal(billingDomainLabel(""), "未知来源");
});

test("r45 approval card and list state transitions", () => {
  const card = buildApprovalCard({
    approval_id: "ap_1",
    workspace_id: "ws_1",
    workspace_path: "C:/work/demo",
    op_type: "direct_edit",
    op_tier: "T2",
    status: "PENDING_LOCAL_APPROVAL",
    request_json: JSON.stringify({ summary: "update README" }),
    preview_json: JSON.stringify({ diff_preview: "--- a/README.md\n+++ b/README.md\n+hello" }),
    expires_at: "2026-12-25T10:00:00Z",
  });
  assert.equal(card.approval_id, "ap_1");
  assert.equal(card.op_tier, "T2");
  assert.equal(card.op_tier_label, "T2 需本地确认");
  assert.equal(card.op_type_label, "桌面端编辑");
  assert.equal(card.status_label, "等待本地确认");
  assert.equal(card.summary, "update README");
  assert.ok(card.diff_preview.includes("+hello"));
  assert.equal(card.can_decide, true);
  assert.equal(card.is_t2, true);

  const createCard = buildApprovalCard({
    approval_id: "ap_2",
    op_type: "bootstrap_project",
    op_tier: "T2",
    status: "COMPLETED",
    request_json: { project_name: "new-proj", summary: "create project" },
  });
  assert.equal(createCard.op_type_label, "新建并绑定项目");
  assert.equal(createCard.can_decide, false);

  const fallback = buildApprovalCard({});
  assert.equal(fallback.approval_id, "");
  assert.equal(fallback.status, "PENDING_LOCAL_APPROVAL");
  assert.equal(fallback.can_decide, true);

  const fromEvent = desktopApprovalFromEvent({ approval: { approval_id: "ap_3", op_tier: "T1" } });
  assert.equal(fromEvent.approval_id, "ap_3");
  assert.equal(desktopApprovalFromEvent({ approval_id: "ap_4" }).approval_id, "ap_4");
  assert.equal(desktopApprovalFromEvent({}), null);

  let list = mergeDesktopApproval([], { approval_id: "ap_1", summary: "a" });
  list = mergeDesktopApproval(list, { approval_id: "ap_2", summary: "b" });
  list = mergeDesktopApproval(list, { approval_id: "ap_1", summary: "a2" });
  assert.equal(list.length, 2);
  assert.equal(list[0].approval_id, "ap_1");
  assert.equal(list[0].summary, "a2");

  const pendingResolve = resolveDesktopApproval(list, {
    approval: { approval_id: "ap_2", status: "PENDING_LOCAL_APPROVAL" },
  });
  assert.equal(pendingResolve.length, 2);
  const resolved = resolveDesktopApproval(list, { approval_id: "ap_1", status: "COMPLETED" });
  assert.deepEqual(resolved.map((x) => x.approval_id), ["ap_2"]);
  assert.equal(resolveDesktopApproval(list, {}).length, 2);

  const unchanged = updateDesktopApprovalAfterDecision(list, "ap_1", { ok: false });
  assert.equal(unchanged.length, 2);
  const updated = updateDesktopApprovalAfterDecision(list, "ap_1", { ok: true });
  assert.deepEqual(updated.map((x) => x.approval_id), ["ap_2"]);
});

test("r45 bindings and decision payloads", () => {
  let rows = mergeDesktopBinding([], { binding_id: "b1", active_writer: "none" });
  rows = mergeDesktopBinding(rows, { binding_id: "b2", active_writer: "antigravity" });
  rows = mergeDesktopBinding(rows, { binding_id: "b1", active_writer: "local_user" });
  assert.equal(rows.length, 2);
  assert.equal(rows[0].active_writer, "local_user");
  rows = mergeDesktopBinding(rows, { binding_id: "b1", binding_state: "archived" });
  assert.deepEqual(rows.map((x) => x.binding_id), ["b2"]);
  assert.equal(mergeDesktopBinding(rows, {}) === rows, true);

  assert.deepEqual(buildDesktopDecisionPayload("approve"), {
    decision: "approve",
    user_confirmed: true,
    decided_by: "local_user",
  });
  assert.deepEqual(buildDesktopDecisionPayload("REJECT"), {
    decision: "reject",
    user_confirmed: true,
    decided_by: "local_user",
  });
  assert.equal(buildDesktopDecisionPayload("force"), null);
  assert.equal(buildDesktopDecisionPayload(""), null);
});

test("r46 harness status and billing usage badges", () => {
  const badge = formatBillingUsageBadge({
    usage: {
      total: 4,
      native_tasks: 1,
      by_billing_domain: { antigravity_native: 1, external_cheap: 3 },
    },
    active_turbo: { scope: "task", expires_at: "2026-12-25T11:00:00Z" },
  });
  assert.equal(badge.total, 4);
  assert.equal(badge.native_tasks, 1);
  assert.equal(badge.native_share_pct, 25);
  assert.equal(badge.active_turbo_scope, "task");
  assert.equal(badge.by_domain.length, 2);
  assert.equal(badge.by_domain[1].label, "外部便宜通道");
  assert.ok(badge.text.includes("执行 4 次"));

  const view = buildHarnessStatusView({
    usage: { total: 2, native_tasks: 0, by_billing_domain: {} },
    r46: {
      native_subagent_enabled: true,
      native_routing_mode: "external_cheap_first",
      boss_strict_mode: true,
      turbo_enabled: false,
    },
    r45: {
      desktop_lead_enabled: true,
      direct_file_read_enabled: true,
      direct_file_write_enabled: false,
      project_bootstrap_enabled: true,
    },
  });
  assert.equal(view.usage_badge.total, 2);
  assert.equal(view.native_enabled, true);
  assert.equal(view.routing_mode, "external_cheap_first");
  assert.equal(view.boss_strict, true);
  assert.equal(view.turbo_enabled, false);
  assert.equal(view.desktop_lead_enabled, true);
  assert.equal(view.direct_read_enabled, true);
  assert.equal(view.direct_write_enabled, false);
  assert.equal(view.project_bootstrap_enabled, true);

  const defaultsView = buildHarnessStatusView({});
  assert.equal(defaultsView.boss_strict, true);
  assert.equal(defaultsView.routing_mode, "external_cheap_first");
  assert.equal(defaultsView.desktop_lead_enabled, false);
});

test("r45/r46 overlay source and built bundle expose desktop approval markers", () => {
  const mainSrc = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
  const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");
  for (const marker of [
    "desktop_approval_required",
    "desktop_file_op_done",
    "session_binding_changed",
    "r45-desktop-approval-banner",
    "data-r45-approval-id",
    "data-r45-desktop-bindings",
  ]) {
    assert.ok(mainSrc.includes(marker), `main.jsx missing marker ${marker}`);
    assert.ok(bundle.includes(marker), `bundle.js missing marker ${marker}`);
  }
});
