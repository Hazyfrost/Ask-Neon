import React, { useEffect, useMemo, useRef, useState } from "react";
import { formatPendingElapsed } from "./action_feedback.mjs";

// R27 / R28 / R29 / R30 overlay UI sections.
// Kept in a dedicated module so the existing R24 primary-action card stays
// untouched and all new features are optional / additive.

const STATUS_LABELS = {
  pending: "待执行",
  success: "成功",
  failed: "失败",
  timeout: "超时",
};

function formatShortTime(value) {
  const n = Number(value || 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  try {
    return new Date(n).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch (e) {
    return "";
  }
}

function parseMaybeJson(value) {
  if (!value) return null;
  if (typeof value === "object") return value;
  if (typeof value !== "string") return null;
  try {
    return JSON.parse(value);
  } catch (e) {
    return null;
  }
}

// ---------------------------------------------------------------------------
// R28: persistent action feedback bar + 20-entry local history
// ---------------------------------------------------------------------------
export function LoopR28FeedbackBar({
  feedback = null,
  history = [],
  pendingCount = 0,
  pendingActions = [],
  onRetry,
  onDismiss,
  onRefresh,
}) {
  const rows = Array.isArray(history) ? history.slice(0, 20) : [];
  const fb = feedback && typeof feedback === "object" ? feedback : null;
  const status = fb ? String(fb.status || (fb.ok ? "success" : "failed")) : "idle";
  const isPending = status === "pending" || pendingCount > 0;
  const [elapsedNow, setElapsedNow] = useState(() => Date.now());
  useEffect(() => {
    if (!isPending) return undefined;
    setElapsedNow(Date.now());
    const timer = setInterval(() => setElapsedNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [isPending, pendingCount, fb?.client_action_id, fb?.status]);
  if (!fb && rows.length === 0 && !pendingCount) return null;
  const tone = isPending ? "pending" : status === "success" ? "success" : status === "timeout" ? "timeout" : "failed";
  const canRetry = Boolean(fb && fb.retryable && !isPending && onRetry);
  const elapsedSource = Array.isArray(pendingActions) && pendingActions.length
    ? pendingActions
    : status === "pending" && fb?.updated_at
      ? [{ created_at: fb.updated_at }]
      : [];
  const elapsedText = isPending ? formatPendingElapsed(elapsedSource, elapsedNow) : "";
  return (
    <section
      className={`r28-feedback-bar r28-feedback-${tone}`}
      data-r28-feedback="true"
      data-feedback-status={status}
      data-feedback-tone={tone}
      role="status"
      aria-live="polite"
    >
      <div className="r28-feedback-head">
        <span className="r28-feedback-badge">{STATUS_LABELS[status] || (isPending ? "处理中" : "反馈")}</span>
        {fb?.action ? <span className="r28-feedback-action" data-r28-feedback-action="true">{fb.action}</span> : null}
        {fb?.order_id ? (
          <span className="r28-feedback-chip" data-r28-feedback-order="true">订单 {fb.order_id}</span>
        ) : null}
        {fb?.phase_id ? (
          <span className="r28-feedback-chip" data-r28-feedback-phase="true">阶段 {fb.phase_id}</span>
        ) : null}
        {pendingCount > 0 ? <span className="r28-feedback-chip">进行中 {pendingCount}</span> : null}
        {elapsedText ? (
          <span className="r28-feedback-chip r28-feedback-elapsed" data-r28-feedback-elapsed="true">
            {elapsedText}
          </span>
        ) : null}
        {fb?.updated_at ? <span className="r28-feedback-time">{formatShortTime(fb.updated_at)}</span> : null}
      </div>
      {fb ? (
        <>
          <div className="r28-feedback-summary" data-r28-feedback-summary="true">
            {fb.summary || (isPending ? "正在执行，等待确认…" : fb.error_detail || "操作完成")}
          </div>
          {fb.next_step ? (
            <div className="r28-feedback-next" data-r28-feedback-next="true">
              下一步：{fb.next_step}
            </div>
          ) : null}
          <div className="r28-feedback-meta">
            {fb.result_code ? <span>结果码：{fb.result_code}</span> : null}
            {fb.state_rev ? <span data-r28-feedback-rev="true">状态版本：{fb.state_rev}</span> : null}
            {!fb.ok && fb.error_detail && fb.error_detail !== fb.summary ? (
              <span className="r28-feedback-error-detail" data-r28-feedback-error="true">
                原因：{fb.error_detail}
              </span>
            ) : null}
            {!fb.ok && fb.reason ? <span>分类：{fb.reason}</span> : null}
          </div>
        </>
      ) : null}
      <div className="r28-feedback-actions">
        {canRetry ? (
          <button type="button" className="r24-btn r28-btn" data-r28-feedback-retry="true" onClick={onRetry}>
            重试
          </button>
        ) : null}
        {onRefresh ? (
          <button type="button" className="r24-btn r28-btn" data-r28-feedback-refresh="true" onClick={onRefresh}>
            刷新最新状态
          </button>
        ) : null}
        {fb && onDismiss ? (
          <button type="button" className="r24-btn r28-btn" data-r28-feedback-dismiss="true" onClick={onDismiss}>
            收起反馈
          </button>
        ) : null}
      </div>
      {rows.length > 0 ? (
        <details className="r28-feedback-history-wrap" data-r28-feedback-history="true">
          <summary>最近操作记录（最多 20 条 · 当前 {rows.length} 条）</summary>
          <ul className="r28-feedback-history">
            {rows.map((item, idx) => (
              <li
                key={`${item.client_action_id || "hist"}-${idx}`}
                data-r28-history-item="true"
                data-history-status={item.status || ""}
                data-history-id={item.client_action_id || ""}
              >
                <span className="r28-history-status">{STATUS_LABELS[item.status] || item.status || "记录"}</span>
                <span className="r28-history-action">{item.action || "操作"}</span>
                <span className="r28-history-summary">{item.summary || item.error_detail || ""}</span>
                <span className="r28-history-time">{formatShortTime(item.updated_at || item.created_at)}</span>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}

// ---------------------------------------------------------------------------
// R27: one-click local-only unattended mode panel
// ---------------------------------------------------------------------------
export function LoopR27AutonomyPanel({ loopState = null, pending = false, onCommand }) {
  const loopId = loopState?.loop_run_id || "";
  const autonomy =
    loopState && loopState.autonomy && typeof loopState.autonomy === "object" ? loopState.autonomy : null;
  const grant = autonomy?.active_grant || autonomy?.grant || null;
  const featureEnabled = autonomy ? autonomy.feature_enabled !== false : true;
  const status = String(autonomy?.status || (autonomy?.active || autonomy?.enabled ? "active" : "off"));
  const pausedUser = status === "paused_user";
  const pausedBlocker = status === "paused_blocker";
  const paused = pausedUser || pausedBlocker;
  const terminal = ["completed", "cancelled", "revoked", "superseded"].includes(status);
  const active = status === "active" || paused || (Boolean(autonomy?.active || autonomy?.enabled) && !terminal);
  const needsReauth = Boolean(autonomy?.requires_reauth || autonomy?.plan_drift || autonomy?.scope_drift);
  const blocked = pausedBlocker || needsReauth;
  const drift = needsReauth;
  const canPause = status === "active";
  const canResume = pausedUser || (pausedBlocker && !needsReauth);
  const statusLabel = {
    active: "运行中",
    paused_user: "已暂停",
    paused_blocker: "已阻塞",
    completed: "已完成",
    cancelled: "已取消",
    revoked: "已撤销",
    superseded: "已失效",
    off: "未开启",
  }[status] || status;
  const blockerRaw = autonomy?.blocker || grant?.blocker || (Array.isArray(autonomy?.blockers) ? autonomy.blockers[0] : null);
  const blockers = Array.isArray(autonomy?.blockers) && autonomy.blockers.length ? autonomy.blockers : blockerRaw ? [blockerRaw] : [];
  const defaults = autonomy?.defaults && typeof autonomy.defaults === "object" ? autonomy.defaults : {};
  const grantId = grant?.grant_id || grant?.id || autonomy?.grant_id || "";
  const killSwitch = Boolean(autonomy?.kill_switch_active || loopState?.writes_paused);
  const canCommand = Boolean(loopId) && !pending && featureEnabled;
  const run = (action, extra) => {
    if (!canCommand || typeof onCommand !== "function") return;
    onCommand(action, { loop_run_id: loopId, ...(extra || {}) });
  };
  return (
    <section
      className={`r28-card r27-autonomy-panel${active ? " is-active" : ""}${blocked ? " is-blocked" : ""}`}
      data-r27-autonomy-panel="true"
      data-r27-local-only="true"
      data-r27-status={status}
      data-r27-active={active ? "true" : "false"}
    >
      <div className="r28-card-head">
        <div>
          <div className="r24-section-title">无人值守（R27）</div>
          <div className="r24-section-sub">仅本机可一键授权：自动审批/放行/执行/验收直到完成或遇到人工阻塞</div>
        </div>
        <span className={`r24-state-pill ${status === "active" ? "r24-tone-ok" : "r24-tone-default"}`}>
          {statusLabel}
        </span>
      </div>
      <div className="r27-note" data-r27-feature-state={featureEnabled ? "enabled" : "disabled"}>
        本地一键授权，不会伪造用户确认字段；Agent / 远程 MCP 只能查询、暂停或取消，不能开启、恢复或扩大范围。
      </div>
      {!featureEnabled ? (
        <div className="r24-warning-box" data-r27-disabled-hint="true">
          无人值守功能已在配置中关闭（需本地设置 r27_unattended_enabled=true）。
        </div>
      ) : null}
      {killSwitch ? (
        <div className="r24-error-box" data-r27-kill-switch="true">
          Kill Switch 已激活：所有自动写入已暂停，授权不会越过急停。
        </div>
      ) : null}
      {drift || autonomy?.requires_reauth ? (
        <div className="r24-warning-box" data-r27-reauth="true">
          计划或范围哈希已变化：原授权已失效，需要在本机重新开启无人值守。
        </div>
      ) : null}
      {blockers.length > 0 ? (
        <div className="r27-blockers" data-r27-blockers="true">
          {blockers.map((blk, idx) => {
            const cls = String(
              blk?.blocker_class || blk?.class || blk?.code || blk?.kind || "needs_human"
            );
            return (
              <div
                className="r27-blocker-card"
                key={`${cls}-${idx}`}
                data-r27-blocker-class={cls}
                data-r27-blocker-severity={blk?.severity || "high"}
              >
                <div className="r27-blocker-title">
                  需要人工处理：{blk?.human_label || blk?.title || cls}
                </div>
                <div className="r27-blocker-msg">{blk?.message || blk?.detail || blk?.reason || "自动流程已暂停"}</div>
                {blk?.human_hint || blk?.action_hint || blk?.hint ? (
                  <div className="r27-blocker-hint">
                    建议：{blk?.human_hint || blk?.action_hint || blk?.hint}
                  </div>
                ) : null}
                {blk?.requires_reauth || autonomy?.requires_reauth ? (
                  <div className="r24-chip r24-chip-warn">需要本地重新授权</div>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
      <div className="r27-summary-grid">
        <div>
          <span>状态</span>
          <strong>{status}</strong>
        </div>
        <div>
          <span>授权</span>
          <strong>{grantId || "—"}</strong>
        </div>
        <div>
          <span>最大阶段</span>
          <strong>{defaults.max_phases ?? "—"}</strong>
        </div>
        <div>
          <span>每阶段重试</span>
          <strong>{defaults.max_retries_per_phase ?? "—"}</strong>
        </div>
        <div>
          <span>时限(分)</span>
          <strong>{defaults.max_minutes ?? "—"}</strong>
        </div>
        <div>
          <span>检查点</span>
          <strong>{grant?.checkpoint || autonomy?.current_phase || "—"}</strong>
        </div>
      </div>
      <div className="r28-action-row">
        {status === "active" ? (
          <button
            type="button"
            className="r24-btn r24-btn-warn r28-btn"
            data-r27-autonomy-toggle="true"
            data-r27-action="pause"
            disabled={!canCommand || !canPause}
            onClick={() => run("pause_autonomy", { reason: "overlay_toggle" })}
          >
            {pending ? "处理中…" : "暂停无人值守"}
          </button>
        ) : paused ? (
          <button
            type="button"
            className="r24-btn r24-btn-primary r28-btn"
            data-r27-autonomy-toggle="true"
            data-r27-action="resume"
            disabled={!canCommand || !canResume}
            onClick={() => run("resume_autonomy", { reason: "overlay_one_click_resume" })}
          >
            {pending ? "处理中…" : needsReauth ? "需本机重新授权（新建授权）" : "恢复无人值守"}
          </button>
        ) : (
          <button
            type="button"
            className="r24-btn r24-btn-primary r28-btn"
            data-r27-autonomy-toggle="true"
            data-r27-action="enable"
            disabled={!canCommand}
            onClick={() => run("enable_autonomy", { reason: needsReauth ? "overlay_reauth" : "overlay_one_click" })}
          >
            {pending ? "处理中…" : needsReauth ? "重新授权并启用（本机）" : "一键无人值守（本机）"}
          </button>
        )}
        <button
          type="button"
          className="r24-btn r28-btn"
          data-r27-action="resume"
          disabled={!canCommand || !canResume}
          onClick={() => run("resume_autonomy", { reason: "overlay_resume" })}
        >
          恢复
        </button>
        <button
          type="button"
          className="r24-btn r28-btn"
          data-r27-action="cancel"
          disabled={!canCommand || !active}
          onClick={() => run("cancel_autonomy", { reason: "overlay_cancel" })}
        >
          取消运行
        </button>
        <button
          type="button"
          className="r24-btn r24-btn-danger r28-btn"
          data-r27-action="revoke"
          disabled={!canCommand || !grantId || terminal}
          onClick={() => run("revoke_autonomy", { reason: "overlay_revoke" })}
        >
          撤销授权
        </button>
        <button
          type="button"
          className="r24-btn r28-btn"
          data-r27-action="status"
          disabled={pending && !loopId}
          onClick={() => loopId && typeof onCommand === "function" && onCommand("autonomy_status", { loop_run_id: loopId })}
        >
          刷新无人值守状态
        </button>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// R29: 2D plan graph view (pan/zoom, node inspection, mode switch, SVG export,
// manual override). Daemon SVG is sanitized XML; fail-open when disabled.
// ---------------------------------------------------------------------------
const R29_STATUS_OPTIONS = ["pending", "in_progress", "blocked", "in_review", "done", "skipped", "failed"];

function normalizeGraphNodes(view) {
  const raw = view?.nodes || view?.graph?.nodes || [];
  if (Array.isArray(raw)) return raw;
  if (raw && typeof raw === "object") return Object.values(raw);
  return [];
}

function nodeIdOf(node) {
  if (!node || typeof node !== "object") return "";
  const core = node.core && typeof node.core === "object" ? node.core : node;
  return String(core.node_id || core.id || node.node_id || node.id || "");
}

export function LoopR29PlanGraphPanel({
  loopState = null,
  planGraph = null,
  pending = false,
  onCommand,
  onClose,
}) {
  const loopId = loopState?.loop_run_id || "";
  const [mode, setMode] = useState("full");
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [selectedNodeId, setSelectedNodeId] = useState("");
  const [overrideOpen, setOverrideOpen] = useState(false);
  const [overrideForm, setOverrideForm] = useState({
    node_id: "",
    title: "",
    status: "pending",
    method: "",
    reason: "",
  });
  const dragRef = useRef(null);

  const view = planGraph?.view && typeof planGraph.view === "object" ? planGraph.view : planGraph || {};
  const nodes = useMemo(() => normalizeGraphNodes(view), [view]);
  const edges = Array.isArray(view?.edges) ? view.edges : [];
  const groups = Array.isArray(view?.groups) ? view.groups : [];
  const disabled = Boolean(planGraph && (planGraph.disabled === true || planGraph.error === "PLAN_GRAPH_DISABLED"));
  const svg = String(planGraph?.svg || planGraph?.svg_markup || "");
  const summary = planGraph?.summary || view?.summary || null;
  const reason = String(planGraph?.reason || planGraph?.message || planGraph?.error || "");
  const selectedNode = selectedNodeId
    ? nodes.find((n) => nodeIdOf(n) === selectedNodeId || String(n?.core?.node_id || "") === selectedNodeId)
    : null;
  const selectedCore = selectedNode?.core && typeof selectedNode.core === "object" ? selectedNode.core : selectedNode || null;
  const selectedMeta =
    selectedNode?.meta && typeof selectedNode.meta === "object"
      ? selectedNode.meta
      : selectedCore?.meta && typeof selectedCore.meta === "object"
        ? selectedCore.meta
        : {};
  const hiddenCount =
    Number(view?.suppressed_nodes ?? view?.hidden_count ?? view?.collapsed_count ?? summary?.suppressed_nodes ?? summary?.hidden_count ?? 0) || 0;
  const totalNodes = Number(view?.total_nodes ?? summary?.total_nodes ?? nodes.length) || nodes.length;
  const structHash = String(planGraph?.struct_hash || planGraph?.structural_hash || "");
  const decisionOverview =
    view?.decision_points && typeof view.decision_points === "object" ? view.decision_points : {};
  const decisionItems = Array.isArray(decisionOverview.items) ? decisionOverview.items : [];
  const decisionPending = Number(view?.pending_decision_count ?? decisionOverview.pending_count ?? 0) || 0;
  const decisionDecided = Number(decisionOverview.decided_count ?? 0) || 0;

  const send = (action, extra) => {
    if (typeof onCommand !== "function") return;
    onCommand(action, { loop_run_id: loopId, ...(extra || {}) });
  };
  const refresh = (nextMode = mode, extra = {}) => {
    send("plan_graph_get", {
      mode: nextMode,
      focus: selectedNodeId || undefined,
      ...extra,
    });
  };
  const switchMode = (nextMode) => {
    setMode(nextMode);
    refresh(nextMode);
  };
  const selectNode = (nodeId) => {
    const id = String(nodeId || "");
    if (!id) return;
    setSelectedNodeId(id);
    const node = nodes.find((n) => nodeIdOf(n) === id);
    const core = node?.core && typeof node.core === "object" ? node.core : node || {};
    setOverrideForm((prev) => ({
      ...prev,
      node_id: id,
      title: String(core.title || core.name || prev.title || ""),
      status: String(core.status || prev.status || "pending"),
      method: String(core.method || core.detail || core.description || prev.method || ""),
    }));
  };
  const onCanvasPointerDown = (ev) => {
    if (ev.button != null && ev.button !== 0) return;
    dragRef.current = {
      startX: ev.clientX,
      startY: ev.clientY,
      originX: pan.x,
      originY: pan.y,
    };
    try {
      ev.currentTarget.setPointerCapture?.(ev.pointerId);
    } catch (e) {}
  };
  const onCanvasPointerMove = (ev) => {
    const d = dragRef.current;
    if (!d) return;
    setPan({ x: d.originX + (ev.clientX - d.startX), y: d.originY + (ev.clientY - d.startY) });
  };
  const onCanvasPointerUp = () => {
    dragRef.current = null;
  };
  const onCanvasClick = (ev) => {
    const el = ev.target && ev.target.closest ? ev.target.closest("[data-node-id]") : null;
    if (el) {
      const id = el.getAttribute("data-node-id");
      if (id) selectNode(id);
    }
  };
  const exportSvg = () => {
    if (!svg) return;
    try {
      const blob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `plan-graph-${loopId || "loop"}.svg`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {}
  };
  const submitOverride = (ev) => {
    ev.preventDefault?.();
    if (!overrideForm.node_id) return;
    const clean = {
      node_id: overrideForm.node_id,
      status: overrideForm.status || undefined,
      title: overrideForm.title || undefined,
      method: overrideForm.method || undefined,
      reason: overrideForm.reason || "manual override from overlay",
    };
    send("plan_graph_override", {
      override: clean,
      ...clean,
      reason: clean.reason,
    });
  };

  return (
    <section
      className="r28-card r29-plan-graph-panel"
      data-r29-plan-graph="true"
      data-r29-view-mode={mode}
      data-r29-disabled={disabled ? "true" : "false"}
    >
      <div className="r28-card-head">
        <div>
          <div className="r24-section-title">2D 计划图（R29）</div>
          <div className="r24-section-sub">
            由程序自动生成：节点 {totalNodes}
            {hiddenCount > 0 ? ` · 折叠 ${hiddenCount}` : ""}
            {structHash ? ` · 结构 ${structHash.slice(0, 10)}` : ""}
          </div>
        </div>
        <div className="r28-action-row">
          {onClose ? (
            <button type="button" className="r24-btn r28-btn" data-r29-close="true" onClick={onClose}>
              返回工作台
            </button>
          ) : null}
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-refresh="true"
            disabled={pending || !loopId}
            onClick={() => refresh(mode)}
          >
            刷新计划图
          </button>
        </div>
      </div>
      {disabled ? (
        <div className="r24-warning-box" data-r29-fail-open="true">
          计划图已关闭或暂不可用（fail-open，不影响主流程）{reason ? `：${reason}` : ""}
        </div>
      ) : null}
      {decisionPending > 0 || decisionDecided > 0 ? (
        <div
          className="r31-plan-graph-decisions"
          data-r31-plan-graph-decisions="true"
          data-decision-pending-count={decisionPending}
          style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center", padding: "2px 6px" }}
        >
          <span className="r24-chip r24-chip-warn">待决策 {decisionPending}</span>
          <span className="r24-chip r24-chip-ok">已决策 {decisionDecided}</span>
          {decisionItems.slice(0, 4).map((d) => (
            <span
              key={String(d?.decision_id || "")}
              className={`r24-chip ${d?.pending ? "r24-chip-warn" : "r24-chip-ok"}`}
              data-plan-decision-id={String(d?.decision_id || "")}
              data-plan-decision-status={String(d?.status || "")}
            >
              {String(d?.title || d?.decision_id || "")} · {d?.pending ? "待确认" : "已决策"}
            </span>
          ))}
        </div>
      ) : null}
      <div className="r29-toolbar">
        <div className="r28-action-row">
          <button
            type="button"
            className={`r24-btn r28-btn ${mode === "full" ? "is-active" : ""}`}
            data-r29-mode="full"
            disabled={pending || !loopId}
            onClick={() => switchMode("full")}
          >
            完整视图
          </button>
          <button
            type="button"
            className={`r24-btn r28-btn ${mode === "collapse_done" ? "is-active" : ""}`}
            data-r29-mode="collapse_done"
            disabled={pending || !loopId}
            onClick={() => switchMode("collapse_done")}
          >
            折叠已完成
          </button>
          <button
            type="button"
            className={`r24-btn r28-btn ${mode === "focus" ? "is-active" : ""}`}
            data-r29-mode="focus"
            disabled={pending || !loopId}
            onClick={() => switchMode("focus")}
          >
            聚焦 ±2 跳
          </button>
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-zoom-out="true"
            onClick={() => setZoom((z) => Math.max(0.4, Math.round((z - 0.1) * 10) / 10))}
          >
            缩小
          </button>
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-zoom-reset="true"
            onClick={() => {
              setZoom(1);
              setPan({ x: 0, y: 0 });
            }}
          >
            {Math.round(zoom * 100)}%
          </button>
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-zoom-in="true"
            onClick={() => setZoom((z) => Math.min(2.4, Math.round((z + 0.1) * 10) / 10))}
          >
            放大
          </button>
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-export-svg="true"
            disabled={!svg}
            onClick={exportSvg}
          >
            导出 SVG
          </button>
          <button
            type="button"
            className="r24-btn r28-btn"
            data-r29-override-toggle="true"
            onClick={() => setOverrideOpen((v) => !v)}
          >
            {overrideOpen ? "收起手动覆盖" : "手动覆盖节点"}
          </button>
        </div>
      </div>
      <div className="r29-body">
        <div
          className="r29-canvas"
          data-r29-pan-surface="true"
          onPointerDown={onCanvasPointerDown}
          onPointerMove={onCanvasPointerMove}
          onPointerUp={onCanvasPointerUp}
          onPointerCancel={onCanvasPointerUp}
          onClick={onCanvasClick}
        >
          {svg ? (
            <div
              className="r29-graph-transform"
              data-r29-graph-transform="true"
              style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
            >
              <div
                className="r29-svg-host"
                data-r29-svg-host="true"
                // Daemon renders and XML-escapes sanitized SVG; fail-open empty on error.
                dangerouslySetInnerHTML={{ __html: svg }}
              />
            </div>
          ) : (
            <div className="r24-empty" data-r29-empty="true">
              {pending ? "正在生成计划图…" : "暂无可显示的计划图（保存路线图或刷新后生成）"}
            </div>
          )}
        </div>
        <aside className="r29-side" data-r29-side="true">
          {selectedNodeId ? (
            <div className="r29-node-detail" data-r29-node-detail="true" data-r29-node-id={selectedNodeId}>
              <div className="r24-section-title">节点详情：{selectedCore?.title || selectedNodeId}</div>
              <div className="r24-section-sub">ID：{selectedNodeId}</div>
              {selectedCore ? (
                <dl className="r24-kv">
                  <div><dt>状态</dt><dd>{String(selectedCore.status || "—")}</dd></div>
                  <div><dt>阶段/分组</dt><dd>{String(selectedCore.group || selectedCore.phase_id || selectedCore.phase || "—")}</dd></div>
                  <div><dt>方法</dt><dd>{String(selectedCore.method || selectedCore.detail || selectedCore.description || "—")}</dd></div>
                  <div><dt>依赖</dt><dd>{Array.isArray(selectedCore.depends_on) ? selectedCore.depends_on.join(", ") || "—" : String(selectedCore.depends_on || "—")}</dd></div>
                </dl>
              ) : null}
              <div className="r29-meta-title">附加信息 (meta)</div>
              <pre className="r29-meta-pre" data-r29-node-meta="true">
                {JSON.stringify(selectedMeta || {}, null, 2)}
              </pre>
              {selectedCore?.meta && typeof selectedCore.meta === "object" ? (
                <pre className="r29-meta-pre" data-r29-node-core-meta="true">
                  {JSON.stringify(selectedCore.meta, null, 2)}
                </pre>
              ) : null}
            </div>
          ) : (
            <div className="r24-empty" data-r29-select-hint="true">
              点击图中的节点查看核心信息与 meta。拖拽画布平移，使用按钮缩放。
            </div>
          )}
          {nodes.length > 0 ? (
            <div className="r29-node-shortcuts">
              <div className="r29-meta-title">节点列表</div>
              <div className="r29-node-chips">
                {nodes.map((n) => {
                  const id = nodeIdOf(n);
                  if (!id) return null;
                  const core = n.core && typeof n.core === "object" ? n.core : n;
                  return (
                    <button
                      key={id}
                      type="button"
                      className={`r29-node-chip${selectedNodeId === id ? " is-active" : ""}`}
                      data-r29-node-shortcut={id}
                      onClick={() => selectNode(id)}
                    >
                      {core.title || id}
                    </button>
                  );
                })}
              </div>
            </div>
          ) : null}
          {edges.length > 0 ? (
            <div className="r24-section-sub" data-r29-edge-count={edges.length}>依赖边：{edges.length}</div>
          ) : null}
          {groups.length > 0 ? (
            <div className="r24-section-sub" data-r29-group-count={groups.length}>分组/泳道：{groups.length}</div>
          ) : null}
        </aside>
      </div>
      {overrideOpen ? (
        <form className="r29-override-form" data-r29-override-form="true" onSubmit={submitOverride}>
          <div className="r24-section-title">手动覆盖计划图节点</div>
          <div className="r28-form-grid">
            <label>
              <span>节点 ID</span>
              <input
                type="text"
                value={overrideForm.node_id}
                onChange={(e) => setOverrideForm((f) => ({ ...f, node_id: e.target.value }))}
                placeholder="选择节点或输入 node_id"
              />
            </label>
            <label>
              <span>标题</span>
              <input
                type="text"
                value={overrideForm.title}
                onChange={(e) => setOverrideForm((f) => ({ ...f, title: e.target.value }))}
              />
            </label>
            <label>
              <span>状态</span>
              <select
                value={overrideForm.status}
                onChange={(e) => setOverrideForm((f) => ({ ...f, status: e.target.value }))}
              >
                {R29_STATUS_OPTIONS.map((s) => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
            </label>
            <label>
              <span>原因</span>
              <input
                type="text"
                value={overrideForm.reason}
                onChange={(e) => setOverrideForm((f) => ({ ...f, reason: e.target.value }))}
                placeholder="记录手动覆盖原因"
              />
            </label>
          </div>
          <label className="r29-override-method">
            <span>方法 / 说明</span>
            <textarea
              rows={2}
              value={overrideForm.method}
              onChange={(e) => setOverrideForm((f) => ({ ...f, method: e.target.value }))}
            />
          </label>
          <div className="r28-action-row">
            <button
              type="submit"
              className="r24-btn r24-btn-primary r28-btn"
              data-r29-override-submit="true"
              disabled={pending || !loopId || !overrideForm.node_id}
            >
              提交手动覆盖（本机）
            </button>
            <button type="button" className="r24-btn r28-btn" onClick={() => setOverrideOpen(false)}>
              取消
            </button>
          </div>
        </form>
      ) : null}
    </section>
  );
}

// ---------------------------------------------------------------------------
// R30: optional adversarial plan review (isolated context, read-only report)
// ---------------------------------------------------------------------------
const SEVERITY_ORDER = ["critical", "high", "medium", "low"];
const SEVERITY_LABELS = { critical: "严重", high: "高", medium: "中", low: "低" };
const REVIEW_RUNNING_STATUSES = ["queued", "pending", "running", "in_progress", "started"];
const REVIEW_COMPLETED_STATUSES = ["completed", "complete", "done", "succeeded", "success", "finished"];

export function LoopR30PlanReviewSection({
  loopState = null,
  planReview = null,
  pending = false,
  onCommand,
}) {
  const loopId = loopState?.loop_run_id || "";
  const stateInfo =
    loopState?.plan_review && typeof loopState.plan_review === "object" ? loopState.plan_review : null;
  const info =
    planReview && typeof planReview === "object"
      ? { ...(stateInfo || {}), ...planReview }
      : stateInfo || {};
  const enabled = Boolean(
    info.enabled === true ||
      info.feature_enabled === true ||
      (info.enabled === undefined && loopState?.plan_review === true)
  );
  const [reviewerKind, setReviewerKind] = useState(() => String(info.default_reviewer_kind || "subagent_hub"));
  const [reviewerRole, setReviewerRole] = useState(() => String(info.default_reviewer_role || "plan-critic"));
  const [reviewerProvider, setReviewerProvider] = useState(() => String(info.default_reviewer_provider || ""));
  const latest = info.latest_review || info.latest || info.review || null;
  const reviews = Array.isArray(info.reviews) ? info.reviews : Array.isArray(planReview?.reviews) ? planReview.reviews : [];
  const reviewStatus = String(latest?.status || "none");
  const running = REVIEW_RUNNING_STATUSES.includes(reviewStatus) || Boolean(info.running);
  const canDecide =
    Boolean(latest?.review_id) &&
    REVIEW_COMPLETED_STATUSES.includes(reviewStatus) &&
    !pending;
  const report = parseMaybeJson(latest?.report || latest?.report_json || latest?.result) || null;
  const findings = Array.isArray(report?.findings) ? report.findings : [];
  const openQuestions = Array.isArray(report?.open_questions) ? report.open_questions : [];
  const assumptions = Array.isArray(report?.unverified_assumptions) ? report.unverified_assumptions : [];
  const grouped = SEVERITY_ORDER.map((sev) => ({
    severity: sev,
    items: findings.filter((f) => String(f?.severity || "medium").toLowerCase() === sev),
  })).filter((g) => g.items.length > 0);
  const other = findings.filter(
    (f) => !SEVERITY_ORDER.includes(String(f?.severity || "medium").toLowerCase())
  );
  const decision = String(latest?.decision || latest?.user_decision || "");
  const canCommand = Boolean(loopId) && !pending;

  const runReview = () => {
    if (!canCommand || !enabled || typeof onCommand !== "function") return;
    const extra = { loop_run_id: loopId, reviewer_kind: reviewerKind };
    if (reviewerKind !== "main_agent") {
      if (reviewerRole) extra.reviewer_role = reviewerRole;
      if (reviewerProvider) extra.reviewer_provider = reviewerProvider;
    }
    onCommand("plan_review_run", extra);
  };
  const cancelReview = () => {
    if (!canCommand || typeof onCommand !== "function") return;
    onCommand("plan_review_cancel", { loop_run_id: loopId, review_id: latest?.review_id || undefined });
  };
  const decide = (value) => {
    if (!canDecide || typeof onCommand !== "function") return;
    onCommand("plan_review_decision", {
      loop_run_id: loopId,
      review_id: latest?.review_id,
      decision: value,
    });
  };

  return (
    <section
      className="r28-card r30-review-section"
      data-r30-plan-review="true"
      data-r30-enabled={enabled ? "true" : "false"}
      data-r30-review-status={reviewStatus}
    >
      <div className="r28-card-head">
        <div>
          <div className="r24-section-title">挑毛病审查（R30 · 可选）</div>
          <div className="r24-section-sub">
            隔离上下文、只读、仅发送脱敏后的高层方案；不会自动修改计划，由你决定采纳或忽略
          </div>
        </div>
        <span className={`r24-state-pill ${running ? "r24-tone-pending" : latest ? "r24-tone-default" : "r24-tone-default"}`}>
          {running ? "审查中" : latest ? reviewStatus : "未开始"}
        </span>
      </div>
      {!enabled ? (
        <div className="r24-warning-box" data-r30-disabled-hint="true">
          挑毛病审查未启用（需配置 r30_plan_review_enabled=true）。
        </div>
      ) : null}
      <div className="r30-controls">
        <label>
          <span>审查者类型</span>
          <select
            value={reviewerKind}
            data-r30-reviewer-kind="true"
            disabled={pending || running}
            onChange={(e) => setReviewerKind(e.target.value)}
          >
            <option value="subagent_hub">subagent hub 隔离 subagent</option>
            <option value="main_agent">主 Agent</option>
          </select>
        </label>
        <label>
          <span>角色</span>
          <input
            type="text"
            value={reviewerRole}
            data-r30-reviewer-role="true"
            disabled={pending || running || reviewerKind === "main_agent"}
            placeholder="plan-critic"
            onChange={(e) => setReviewerRole(e.target.value)}
          />
        </label>
        <label>
          <span>Provider（可选）</span>
          <input
            type="text"
            value={reviewerProvider}
            data-r30-reviewer-provider="true"
            disabled={pending || running || reviewerKind === "main_agent"}
            placeholder="默认"
            onChange={(e) => setReviewerProvider(e.target.value)}
          />
        </label>
      </div>
      <div className="r28-action-row">
        <button
          type="button"
          className="r24-btn r24-btn-primary r28-btn"
          data-r30-review-trigger="true"
          disabled={!canCommand || !enabled || running}
          onClick={runReview}
        >
          {running ? "审查进行中…" : pending ? "处理中…" : "挑毛病审查"}
        </button>
        {running ? (
          <button
            type="button"
            className="r24-btn r24-btn-warn r28-btn"
            data-r30-review-cancel="true"
            disabled={!canCommand}
            onClick={cancelReview}
          >
            取消审查
          </button>
        ) : null}
        <button
          type="button"
          className="r24-btn r28-btn"
          data-r30-review-refresh="true"
          disabled={!canCommand}
          onClick={() => loopId && onCommand?.("plan_review_status", { loop_run_id: loopId })}
        >
          刷新审查状态
        </button>
        <button
          type="button"
          className="r24-btn r28-btn"
          data-r30-review-list="true"
          disabled={!canCommand}
          onClick={() => loopId && onCommand?.("plan_review_list", { loop_run_id: loopId, limit: 20 })}
        >
          查看历史审查
        </button>
      </div>
      <div className="r30-safety-note" data-r30-read-only-note="true">
        审查者无写入工具，不接受指令注入/引导参数；超时或失败会自动放行，不阻塞计划。
      </div>
      {latest ? (
        <div
          className="r30-review-drawer"
          data-r30-review-drawer="true"
          data-r30-review-id={latest.review_id || latest.id || ""}
          data-r30-review-readonly="true"
        >
          <div className="r30-review-meta">
            <div><span>审查 ID</span><strong>{latest.review_id || latest.id || "—"}</strong></div>
            <div><span>审查者</span><strong>{latest.reviewer_kind || "—"}{latest.reviewer_id ? ` · ${latest.reviewer_id}` : ""}</strong></div>
            <div><span>计划哈希</span><strong>{String(report?.plan_hash || latest.plan_hash || "—").slice(0, 20)}</strong></div>
            <div><span>风险</span><strong>{String(report?.overall_risk || latest.overall_risk || "—")}</strong></div>
            <div><span>当前决定</span><strong data-r30-current-decision={decision || "none"}>{decision || "未决定"}</strong></div>
          </div>
          {latest.error || latest.error_detail ? (
            <div className="r24-warning-box" data-r30-review-error="true">
              审查失败/超时（fail-open）：{latest.error || latest.error_detail}
            </div>
          ) : null}
          {report ? (
            <>
              <div className="r30-summary-line" data-r30-summary="true">
                {report.summary_one_line || "（无一句话总结）"}
              </div>
              {grouped.map((group) => (
                <div className="r30-severity-group" key={group.severity} data-r30-severity-group={group.severity}>
                  <div className="r30-severity-title">
                    {SEVERITY_LABELS[group.severity] || group.severity} · {group.items.length} 条
                  </div>
                  {group.items.map((f, idx) => (
                    <article
                      className={`r30-finding r30-severity-${group.severity}`}
                      key={f.id || `${group.severity}-${idx}`}
                      data-r30-finding-id={f.id || ""}
                      data-r30-finding-severity={group.severity}
                      data-r30-finding-category={f.category || ""}
                    >
                      <div className="r30-finding-head">
                        <strong>{f.id ? `${f.id} · ` : ""}{f.category || "finding"}</strong>
                        {f.target_phase ? <span className="r24-chip">阶段 {f.target_phase}</span> : null}
                      </div>
                      <div className="r30-finding-issue">{f.issue || ""}</div>
                      {f.rationale ? <div className="r30-finding-line"><span>理由：</span>{f.rationale}</div> : null}
                      {f.suggestion ? <div className="r30-finding-line"><span>建议：</span>{f.suggestion}</div> : null}
                    </article>
                  ))}
                </div>
              ))}
              {other.length > 0 ? (
                <div className="r30-severity-group">
                  {other.map((f, idx) => (
                    <article className="r30-finding" key={f.id || `other-${idx}`} data-r30-finding-id={f.id || ""}>
                      <div className="r30-finding-head"><strong>{f.id ? `${f.id} · ` : ""}{f.category || "finding"}</strong></div>
                      <div className="r30-finding-issue">{f.issue || ""}</div>
                    </article>
                  ))}
                </div>
              ) : null}
              <div className="r30-questions">
                <div className="r29-meta-title">待确认问题（open_questions）</div>
                {openQuestions.length ? (
                  <ul data-r30-open-questions="true">
                    {openQuestions.map((q, i) => <li key={i}>{typeof q === "string" ? q : JSON.stringify(q)}</li>)}
                  </ul>
                ) : (
                  <div className="r24-section-sub">无</div>
                )}
              </div>
              <div className="r30-questions">
                <div className="r29-meta-title">未验证假设（unverified_assumptions）</div>
                {assumptions.length ? (
                  <ul data-r30-unverified-assumptions="true">
                    {assumptions.map((a, i) => <li key={i}>{typeof a === "string" ? a : JSON.stringify(a)}</li>)}
                  </ul>
                ) : (
                  <div className="r24-section-sub">无</div>
                )}
              </div>
            </>
          ) : (
            <div className="r24-empty" data-r30-no-report="true">
              {running ? "审查进行中，完成后会通知并展示报告…" : "暂无审查报告"}
            </div>
          )}
          <div className="r28-action-row">
            <button
              type="button"
              className={`r24-btn r28-btn ${decision === "adopted" ? "r24-btn-primary is-active" : ""}`}
              data-r30-review-decision="adopted"
              disabled={!canDecide || decision === "adopted"}
              onClick={() => decide("adopted")}
            >
              采纳建议（仅记录，不自动改计划）
            </button>
            <button
              type="button"
              className={`r24-btn r28-btn ${decision === "dismissed" ? "r24-btn-warn is-active" : ""}`}
              data-r30-review-decision="dismissed"
              disabled={!canDecide || decision === "dismissed"}
              onClick={() => decide("dismissed")}
            >
              忽略本次审查
            </button>
          </div>
        </div>
      ) : null}
      {reviews.length > 1 ? (
        <details className="r30-review-history">
          <summary>历史审查（{reviews.length}）</summary>
          <ul>
            {reviews.slice(0, 10).map((r) => (
              <li key={r.review_id || r.id} data-r30-history-review={r.review_id || r.id || ""}>
                {r.review_id || r.id} · {r.status || ""} · {r.overall_risk || ""} · {r.decision || "未决定"}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}
