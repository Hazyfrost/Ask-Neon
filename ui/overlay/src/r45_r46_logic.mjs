// R45/R46 overlay presentation helpers (pure, no DOM/React dependencies).

export const R45_OP_TIERS = ["T1", "T2", "T3"];

const OP_TYPE_LABELS = {
  direct_edit: "桌面端编辑",
  edit_file: "桌面端编辑",
  create_file: "新建文件",
  bootstrap_project: "新建并绑定项目",
  rollback: "回滚文件",
  lead_cmd: "主导指令",
};

const TIER_LABELS = {
  T1: "T1 低风险",
  T2: "T2 需本地确认",
  T3: "T3 高危拦截",
};

const STATUS_LABELS = {
  PENDING_LOCAL_APPROVAL: "等待本地确认",
  COMPLETED: "已完成",
  APPLIED: "已应用",
  REJECTED: "已拒绝",
  FAILED: "失败",
  EXPIRED: "已过期",
  CANCELLED: "已取消",
};

const BILLING_LABELS = {
  antigravity_native: "Antigravity 原生额度",
  external_cheap: "外部便宜通道",
  external_mid: "外部中档通道",
};

function parseMaybeJson(value, fallback) {
  if (value && typeof value === "object") return value;
  if (typeof value === "string" && value.trim()) {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object") return parsed;
    } catch (e) {}
  }
  return fallback;
}

function clip(value, max = 4000) {
  const text = String(value == null ? "" : value);
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

export function opTierLabel(tier) {
  const key = String(tier || "").trim().toUpperCase();
  if (!key) return "未分级";
  return TIER_LABELS[key] || key;
}

export function opTypeLabel(opType) {
  const key = String(opType || "").trim().toLowerCase();
  if (!key) return "桌面操作";
  return OP_TYPE_LABELS[key] || key;
}

export function approvalStatusLabel(status) {
  const key = String(status || "").trim().toUpperCase();
  if (!key) return "未知";
  return STATUS_LABELS[key] || key;
}

export function billingDomainLabel(domain) {
  const key = String(domain || "").trim().toLowerCase();
  if (!key) return "未知来源";
  return BILLING_LABELS[key] || key;
}

export function desktopApprovalFromEvent(msg) {
  if (!msg || typeof msg !== "object") return null;
  const approval = msg.approval && typeof msg.approval === "object" ? msg.approval : null;
  if (approval && approval.approval_id) return approval;
  if (msg.approval_id) return msg;
  return null;
}

export function mergeDesktopApproval(list, approval) {
  const rows = Array.isArray(list) ? list : [];
  if (!approval || typeof approval !== "object" || !approval.approval_id) return rows;
  const id = String(approval.approval_id);
  const merged = [approval, ...rows.filter((item) => item && String(item.approval_id || "") !== id)];
  return merged.slice(0, 20);
}

export function resolveDesktopApproval(list, msg) {
  const rows = Array.isArray(list) ? list : [];
  const data = msg && typeof msg === "object" ? msg : {};
  const approval = data.approval && typeof data.approval === "object" ? data.approval : null;
  const id = String(
    (approval && approval.approval_id) || data.approval_id || ""
  ).trim();
  if (!id) return rows;
  const finalStatus = String(
    (approval && approval.status) || data.status || "COMPLETED"
  ).toUpperCase();
  const pendingLike = finalStatus === "PENDING_LOCAL_APPROVAL";
  if (pendingLike) {
    return approval ? mergeDesktopApproval(rows, approval) : rows;
  }
  return rows.filter((item) => item && String(item.approval_id || "") !== id);
}

export function updateDesktopApprovalAfterDecision(list, approvalId, response) {
  const rows = Array.isArray(list) ? list : [];
  const id = String(approvalId || "").trim();
  if (!id) return rows;
  const ok = Boolean(response && response.ok === true);
  if (!ok) return rows;
  return rows.filter((item) => item && String(item.approval_id || "") !== id);
}

export function mergeDesktopBinding(list, binding) {
  const rows = Array.isArray(list) ? list : [];
  if (!binding || typeof binding !== "object" || !binding.binding_id) return rows;
  if (String(binding.binding_state || "").toLowerCase() === "archived") {
    return rows.filter((item) => item && String(item.binding_id || "") !== String(binding.binding_id));
  }
  const id = String(binding.binding_id);
  return [
    binding,
    ...rows.filter((item) => item && String(item.binding_id || "") !== id),
  ].slice(0, 20);
}

export function buildApprovalCard(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const request = parseMaybeJson(src.request_json, {});
  const preview = parseMaybeJson(src.preview_json, {});
  const opType = String(src.op_type || request.op_type || "").trim();
  const tier = String(src.op_tier || request.op_tier || "T1").trim().toUpperCase();
  const status = String(src.status || "PENDING_LOCAL_APPROVAL").trim().toUpperCase();
  const diff =
    preview.diff_preview ||
    preview.unified_diff ||
    preview.diff ||
    (typeof src.preview_json === "string" ? parseMaybeJson(src.preview_json, {}).diff_preview : "") ||
    "";
  const summary =
    request.summary ||
    preview.summary ||
    request.description ||
    request.project_name ||
    opTypeLabel(opType);
  return {
    approval_id: String(src.approval_id || ""),
    workspace_id: String(src.workspace_id || ""),
    workspace_path: clip(src.workspace_path || request.workspace_path || "", 600),
    op_type: opType,
    op_type_label: opTypeLabel(opType),
    op_tier: tier,
    op_tier_label: opTierLabel(tier),
    status,
    status_label: approvalStatusLabel(status),
    summary: clip(summary, 500),
    diff_preview: clip(diff, 4000),
    expires_at: String(src.expires_at || ""),
    can_decide: status === "PENDING_LOCAL_APPROVAL",
    is_t2: tier === "T2",
  };
}

export function buildDesktopDecisionPayload(decision) {
  const normalized = String(decision || "").trim().toLowerCase();
  if (normalized !== "approve" && normalized !== "reject") {
    return null;
  }
  return { decision: normalized, user_confirmed: true, decided_by: "local_user" };
}

export function formatBillingUsageBadge(status) {
  const payload = status && typeof status === "object" ? status : {};
  const usage = payload.usage && typeof payload.usage === "object" ? payload.usage : {};
  const total = Number(usage.total || 0);
  const nativeTasks = Number(usage.native_tasks || 0);
  const share = total > 0 ? Math.round((nativeTasks / total) * 100) : 0;
  const activeTurbo = payload.active_turbo && typeof payload.active_turbo === "object" ? payload.active_turbo : null;
  const text = `执行 ${total} 次 · 原生 ${nativeTasks} 次 (${share}%)`;
  return {
    text,
    total,
    native_tasks: nativeTasks,
    native_share_pct: share,
    active_turbo_scope: activeTurbo ? String(activeTurbo.scope || "") : "",
    active_turbo_expires_at: activeTurbo ? String(activeTurbo.expires_at || "") : "",
    by_domain: (usage.by_billing_domain && typeof usage.by_billing_domain === "object" && !Array.isArray(usage.by_billing_domain))
      ? Object.entries(usage.by_billing_domain).map(([domain, count]) => ({
          domain,
          label: billingDomainLabel(domain),
          count: Number(count || 0),
        }))
      : [],
  };
}

export function buildHarnessStatusView(payload) {
  const status = payload && typeof payload === "object" ? payload : {};
  const r46 = status.r46 && typeof status.r46 === "object" ? status.r46 : {};
  const r45 = status.r45 && typeof status.r45 === "object" ? status.r45 : {};
  return {
    usage_badge: formatBillingUsageBadge(status),
    boss_state: status.boss_state && typeof status.boss_state === "object" ? status.boss_state : null,
    native_enabled: Boolean(r46.native_subagent_enabled),
    routing_mode: String(r46.native_routing_mode || "external_cheap_first"),
    boss_strict: r46.boss_strict_mode !== false,
    turbo_enabled: Boolean(r46.turbo_enabled),
    desktop_lead_enabled: Boolean(r45.desktop_lead_enabled),
    direct_read_enabled: Boolean(r45.direct_file_read_enabled),
    direct_write_enabled: Boolean(r45.direct_file_write_enabled),
    project_bootstrap_enabled: Boolean(r45.project_bootstrap_enabled),
  };
}
