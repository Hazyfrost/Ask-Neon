// R28 pure overlay feedback / ack / notification / state_rev helpers.
// No DOM or framework dependencies so they can be unit-tested with node --test.

export const LOOP_ACTION_TIMEOUT_MS = 15000;
export const MAX_LOOP_ACTION_HISTORY = 20;
export const LOOP_FEEDBACK_STORAGE_KEY = "ag-advisor-loop-feedback-v1";

export const LOOP_READ_ONLY_ACTIONS = Object.freeze([
  "get_state",
  "get_recon",
  "get_events",
  "list_loops",
  "get_report",
  "get_escalation_bundle",
  "get_shadow_diff",
  "get_timeline",
  "get_roadmap",
  "get_phase",
  "list_orders",
  "get_order",
  "list_acceptances",
  "get_gc_status",
  "gc_preview",
  "get_metrics",
  "get_policy",
  "review_plan",
  "autonomy_status",
  "plan_review_status",
  "plan_review_list",
  "list_plan_reviews",
  "get_plan_graph",
  "plan_graph_get",
  "list_directives",
  "get_advisor_lead",
]);

export function isReadOnlyLoopAction(action) {
  return LOOP_READ_ONLY_ACTIONS.includes(String(action || ""));
}

export function createClientActionId(action, now = Date.now(), rand = Math.random()) {
  const safeAction = String(action || "action").replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 32);
  const ts = Number.isFinite(Number(now)) ? Math.floor(Number(now)) : Date.now();
  const suffix = Math.floor(Math.max(0, Math.min(0.999999, Number(rand) || 0)) * 1e9)
    .toString(36)
    .padStart(6, "0");
  return `act-${safeAction}-${ts.toString(36)}-${suffix}`;
}

export function createPendingActionEntry({
  client_action_id,
  action,
  extra = null,
  created_at = Date.now(),
  timeoutMs = LOOP_ACTION_TIMEOUT_MS,
} = {}) {
  const created = Number.isFinite(Number(created_at)) ? Number(created_at) : Date.now();
  const timeout = Number.isFinite(Number(timeoutMs)) ? Number(timeoutMs) : LOOP_ACTION_TIMEOUT_MS;
  return {
    client_action_id: String(client_action_id || ""),
    action: String(action || ""),
    extra: extra && typeof extra === "object" ? { ...extra } : null,
    status: "pending",
    created_at: created,
    timeout_at: created + Math.max(1, timeout),
  };
}

export function buildLoopActionExtra(action, extra = {}) {
  const clean = {};
  if (extra && typeof extra === "object") {
    for (const [k, v] of Object.entries(extra)) {
      if (v !== undefined) clean[k] = v;
    }
  }
  clean.client_action_id =
    clean.client_action_id || createClientActionId(action);
  return clean;
}

export function normalizeLoopAckFeedback(msg = {}, context = {}) {
  const source = msg && typeof msg === "object" ? msg : {};
  const ack = source.ack && typeof source.ack === "object" ? source.ack : source;
  const ok = source.ok !== false && ack.ok !== false && !source.error;
  const status = ok ? "success" : "failed";
  const errorObj = source.error && typeof source.error === "object" ? source.error : {};
  const clientActionId = String(
    ack.client_action_id || ack.clientActionId || source.client_action_id || context.client_action_id || ""
  );
  const action = String(ack.action || source.action || context.action || "");
  const resultCode = String(
    ack.result_code || ack.resultCode || source.result_code || (ok ? "OK" : errorObj.code || "ERROR")
  );
  const summary = String(
    ack.summary ||
      source.summary ||
      (ok ? `操作成功：${action || "已完成"}` : errorObj.message || source.message || "操作失败")
  );
  const nextStep = String(
    ack.next_step || ack.nextStep || source.next_step || (ok ? "已刷新最新状态" : "请查看错误原因后重试")
  );
  const orderId = String(ack.order_id || ack.orderId || source.order_id || context.order_id || "");
  const phaseId = String(ack.phase_id || ack.phaseId || source.phase_id || context.phase_id || "");
  const rawStateRev = Number(ack.state_rev ?? source.state_rev ?? context.state_rev ?? 0);
  const stateRev = Number.isFinite(rawStateRev) && rawStateRev > 0 ? Math.floor(rawStateRev) : 0;
  const detail = String(
    ack.error_detail ||
      ack.errorDetail ||
      source.error_detail ||
      errorObj.detail ||
      errorObj.message ||
      source.message ||
      (!ok ? summary : "")
  );
  const reason = String(ack.reason || source.reason || errorObj.code || "");
  const retryable =
    typeof ack.retryable === "boolean"
      ? ack.retryable
      : typeof source.retryable === "boolean"
        ? source.retryable
        : !ok;
  const now = Number.isFinite(Number(context.now)) ? Number(context.now) : Date.now();
  return {
    client_action_id: clientActionId,
    action,
    status,
    ok,
    result_code: resultCode,
    summary,
    next_step: nextStep,
    order_id: orderId,
    phase_id: phaseId,
    state_rev: stateRev,
    error_detail: ok ? "" : detail,
    reason: ok ? "" : reason,
    retryable: ok ? false : retryable,
    updated_at: now,
  };
}

export function makeTimeoutFeedback(pending = {}, now = Date.now()) {
  const action = String(pending.action || "");
  return {
    client_action_id: String(pending.client_action_id || ""),
    action,
    status: "timeout",
    ok: false,
    result_code: "CLIENT_TIMEOUT",
    summary: `操作超时：${action || "未知操作"}`,
    next_step: "请检查连接后重试，或点击刷新获取最新状态",
    order_id: "",
    phase_id: "",
    state_rev: 0,
    error_detail: `在 ${Math.max(1, Math.round(LOOP_ACTION_TIMEOUT_MS / 1000))} 秒内未收到确认`,
    reason: "timeout",
    retryable: true,
    updated_at: Number.isFinite(Number(now)) ? Number(now) : Date.now(),
  };
}

export function appendLoopActionHistory(
  history,
  entry,
  max = MAX_LOOP_ACTION_HISTORY
) {
  const limit = Math.max(1, Number(max) || MAX_LOOP_ACTION_HISTORY);
  const current = Array.isArray(history) ? history.slice() : [];
  const id = entry && entry.client_action_id ? String(entry.client_action_id) : "";
  let next = current;
  if (id) {
    const existingIndex = current.findIndex((item) => item && item.client_action_id === id);
    if (existingIndex >= 0) {
      const copy = current.slice();
      copy[existingIndex] = { ...copy[existingIndex], ...entry };
      next = copy;
    } else {
      next = [entry, ...current];
    }
  } else {
    next = [entry, ...current];
  }
  return next.slice(0, limit);
}

export function updateLoopActionHistory(history, clientActionId, patch = {}) {
  const current = Array.isArray(history) ? history : [];
  const id = String(clientActionId || "");
  if (!id) return current;
  return appendLoopActionHistory(
    current,
    { client_action_id: id, ...(patch && typeof patch === "object" ? patch : {}) },
    Math.max(MAX_LOOP_ACTION_HISTORY, current.length)
  ).slice(0, Math.max(MAX_LOOP_ACTION_HISTORY, current.length));
}

export function shouldAcceptStateRev(current, incoming) {
  const next = Number(incoming);
  if (!Number.isFinite(next) || next <= 0) return true;
  const cur = Number(current);
  if (!Number.isFinite(cur) || cur <= 0) return true;
  return next >= cur;
}

export function nextLoopStateRev(current, incoming) {
  const cur = Number(current);
  const next = Number(incoming);
  const safeCur = Number.isFinite(cur) && cur > 0 ? cur : 0;
  const safeNext = Number.isFinite(next) && next > 0 ? Math.floor(next) : 0;
  return Math.max(safeCur, safeNext);
}

export function summarizeLoopNotification(msg = {}) {
  const source = msg && typeof msg === "object" ? msg : {};
  const kind = String(source.event_kind || source.event_type || source.notification_type || source.kind || "loop_notification");
  const level = String(source.level || source.severity || "info");
  const loopRunId = String(source.loop_run_id || source.loop?.loop_run_id || "");
  const title = String(
    source.title ||
      (level === "error" ? "深度任务失败" : level === "warn" ? "深度任务需要关注" : "深度任务更新")
  );
  const summary = String(
    source.summary || source.message || source.detail || source.text || `${kind}${loopRunId ? ` · ${loopRunId}` : ""}`
  );
  return {
    kind,
    level,
    loop_run_id: loopRunId,
    title,
    summary,
    action_hint: String(source.action_hint || ""),
    phase_id: String(source.phase_id || ""),
    order_id: String(source.order_id || ""),
    review_id: String(source.review_id || ""),
    state_rev: Number(source.state_rev) > 0 ? Math.floor(Number(source.state_rev)) : Number(source.latest_event_id) || 0,
    created_at: Number(source.created_at || source.timestamp || source.ts * 1000) || Date.now(),
  };
}

export function loadLoopActionHistory(storage, key = LOOP_FEEDBACK_STORAGE_KEY) {
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return [];
    const raw = store.getItem(key);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.slice(0, MAX_LOOP_ACTION_HISTORY);
  } catch (e) {
    return [];
  }
}

export function saveLoopActionHistory(history, storage, key = LOOP_FEEDBACK_STORAGE_KEY) {
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return false;
    const rows = Array.isArray(history) ? history.slice(0, MAX_LOOP_ACTION_HISTORY) : [];
    store.setItem(key, JSON.stringify(rows));
    return true;
  } catch (e) {
    return false;
  }
}

export const LOOP_ELAPSED_DISPLAY_THRESHOLD_MS = 1000;

/**
 * R23 loading elapsed helper: show "已等待 Xs" only after >1s for pending buttons.
 */
export function formatPendingElapsed(pending, now = Date.now(), fallbackStartedAt = 0) {
  const list = Array.isArray(pending)
    ? pending
    : pending && typeof pending === "object"
      ? [pending]
      : [];
  if (!list.length) return "";
  const starts = list
    .map((item) =>
      Number(item && (item.created_at || item.started_at || item.updated_at) || fallbackStartedAt || 0)
    )
    .filter((n) => Number.isFinite(n) && n > 0);
  if (!starts.length) return "";
  const startedAt = Math.min(...starts);
  const current = Number.isFinite(Number(now)) ? Number(now) : Date.now();
  const elapsed = Math.max(0, current - startedAt);
  if (elapsed < LOOP_ELAPSED_DISPLAY_THRESHOLD_MS) return "";
  return `已等待 ${Math.floor(elapsed / 1000)}s`;
}

/**
 * R23 unified disabled-reason resolver (tooltip + inline hint + next step).
 */
export function describeDisabledAction(action = {}, { online = true, busy = false } = {}) {
  const src = action && typeof action === "object" ? action : {};
  if (busy) {
    return {
      disabled: true,
      reason: src.disabledReason || "操作处理中，请稍候",
      nextStep: src.nextStep || "等待当前操作确认返回",
    };
  }
  if (online === false && !src.keepEnabledWhenOffline) {
    return {
      disabled: true,
      reason: src.disabledReason || "Daemon 离线/重连中，操作将在连接恢复后可用",
      nextStep: src.nextStep || "连接恢复后重试",
    };
  }
  const disabled = Boolean(src.disabled);
  return {
    disabled,
    reason: disabled ? src.disabledReason || src.hint || "当前操作暂不可用" : "",
    nextStep: disabled ? src.nextStep || "请按提示完成前置步骤" : "",
  };
}
