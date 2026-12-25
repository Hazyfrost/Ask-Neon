// Pure overlay UI logic shared by main.jsx and Node tests.

export const USE_CUSTOM_SELECT = true;
export const ORB_DRAG_THRESHOLD_PX = 4;

export function nextOptionIndex(current, count, key) {
  const total = Number.isFinite(count) ? Math.floor(count) : 0;
  if (total <= 0) return -1;
  const cur = Number.isFinite(current) ? Math.floor(current) : -1;
  if (key === "ArrowDown") return cur < 0 ? 0 : (cur + 1) % total;
  if (key === "ArrowUp") return cur < 0 ? total - 1 : (cur - 1 + total) % total;
  if (key === "Home") return 0;
  if (key === "End") return total - 1;
  return cur < total ? cur : -1;
}

export function computeSelectPlacement({
  buttonRect,
  menuHeight = 0,
  viewportHeight = 0,
  maxHeight = 180,
} = {}) {
  const top = Number(buttonRect && buttonRect.top) || 0;
  const bottom = Number(buttonRect && buttonRect.bottom);
  const bottomEdge = Number.isFinite(bottom) ? bottom : top;
  const viewport = Math.max(0, Number(viewportHeight) || 0);
  const wanted = Math.max(0, Math.min(Number(menuHeight) || 0, maxHeight));
  const spaceBelow = Math.max(0, viewport - bottomEdge - 8);
  const spaceAbove = Math.max(0, top - 8);
  const openUp = spaceBelow < wanted && spaceAbove > spaceBelow;
  const available = openUp ? spaceAbove : spaceBelow;
  return {
    openUp,
    maxHeight: Math.max(32, Math.min(maxHeight, available)),
  };
}

export function clampOrbToViewport(
  x,
  y,
  viewportW,
  viewportH,
  orbW = 42,
  orbH = 42,
  margin = 6
) {
  const width = Math.max(0, Number(viewportW) || 0);
  const height = Math.max(0, Number(viewportH) || 0);
  const ow = Math.max(0, Number(orbW) || 0);
  const oh = Math.max(0, Number(orbH) || 0);
  const m = Math.max(0, Number(margin) || 0);
  const maxX = Math.max(m, width - ow - m);
  const maxY = Math.max(m, height - oh - m);
  const rawX = Number.isFinite(Number(x)) ? Number(x) : m;
  const rawY = Number.isFinite(Number(y)) ? Number(y) : m;
  return {
    x: Math.min(maxX, Math.max(m, rawX)),
    y: Math.min(maxY, Math.max(m, rawY)),
  };
}

export function canAutoCollapsePanel({
  openDropdownId = null,
  isPointerInside = false,
  hasFocusWithin = false,
  isDragging = false,
  isPinned = false,
} = {}) {
  return !openDropdownId && !isPointerInside && !hasFocusWithin && !isDragging && !isPinned;
}

export function shouldClosePanelOnShellMode({ prevMode, nextMode, openDropdownId = null } = {}) {
  if (nextMode !== "pwa_shell") return false;
  if (prevMode === "pwa_shell") return false;
  if (openDropdownId) return false;
  return true;
}

export function classifyOverlayPointerDown({
  target,
  host = null,
  panel = null,
  orb = null,
  composedPath = null,
} = {}) {
  const path = Array.isArray(composedPath) ? composedPath : [];
  const retargetedToHost = !!(
    host &&
    (target === host || path.includes(host) || path[0] === host)
  );
  const closest = (selector) =>
    !!(target && typeof target.closest === "function" && target.closest(selector));
  const contains = (node) =>
    !!(node && target && typeof node.contains === "function" && node.contains(target));
  return {
    retargetedToHost,
    insidePanel: contains(panel),
    insideOrb: contains(orb),
    insideSelect: closest(".overlay-select"),
    insideMenu:
      closest(".menu") ||
      closest(".ctx-menu") ||
      closest(".header-menu") ||
      closest(".bubble-ctx-menu") ||
      closest(".thinking-modal"),
  };
}

export function clampMenuPosition({
  x = 0,
  y = 0,
  width = 0,
  height = 0,
  viewportW = 0,
  viewportH = 0,
  margin = 8,
} = {}) {
  const vw = Math.max(0, Number(viewportW) || 0);
  const vh = Math.max(0, Number(viewportH) || 0);
  const mw = Math.max(0, Number(width) || 0);
  const mh = Math.max(0, Number(height) || 0);
  const m = Math.max(0, Number(margin) || 0);
  const maxX = Math.max(m, vw - mw - m);
  const maxY = Math.max(m, vh - mh - m);
  const rawX = Number.isFinite(Number(x)) ? Number(x) : m;
  const rawY = Number.isFinite(Number(y)) ? Number(y) : m;
  return {
    x: Math.min(maxX, Math.max(m, rawX)),
    y: Math.min(maxY, Math.max(m, rawY)),
  };
}

// ---------------------------------------------------------------------------
// R15 M2 minimal deep-loop UI model helpers (pure, shared with Node tests)
// ---------------------------------------------------------------------------

export const LOOP_RECOVERY_ACTIONS = Object.freeze([
  "retry_with_new_order",
  "split_to_mode_a",
  "rollback_and_replan",
  "widen_allowed_files_request",
  "refresh_baseline_request",
  "hand_off_to_user",
]);

export function summarizeLoopL3(report) {
  const src = report && typeof report === "object" ? report : {};
  const rawCounts =
    src.l3_counts && typeof src.l3_counts === "object" ? src.l3_counts : {};
  const rawDiff = src.l3_diff && typeof src.l3_diff === "object" ? src.l3_diff : {};
  const counts = { ...rawDiff, ...rawCounts };
  const status = String(src.l3_status || (src.l3 && src.l3.status) || "").toLowerCase();
  const metrics = {
    baseline_failing: Number(counts.still_failing || 0) || 0,
    new_regressions: Number(counts.new_regressions || 0) || 0,
    fixed: Number(counts.fixed_tests || 0) || 0,
    missing: Number(counts.missing_tests || 0) || 0,
    flaky: Number(counts.flaky_tests || 0) || 0,
  };
  let tone = "idle";
  let code = status || "none";
  if (status === "pass") {
    tone = "green";
  } else if (status === "warn_flaky") {
    tone = "yellow";
  } else if (
    ["fail_regression", "missing_tests", "collection_error", "baseline_missing"].includes(
      status
    )
  ) {
    tone = "red";
  } else if (src.l3_passed === true) {
    tone = "green";
    code = status || "pass";
  } else if (src.l3_passed === false) {
    tone = "red";
    code = status || "fail";
  }
  return {
    status: code,
    tone,
    metrics,
    text: `L3 基线失败 ${metrics.baseline_failing} · 本轮新增 ${metrics.new_regressions} · 已修复 ${metrics.fixed} · 缺测 ${metrics.missing} · Flaky ${metrics.flaky}`,
  };
}

export function formatLoopStrategyBadge(loopState) {
  const st = loopState && typeof loopState === "object" ? loopState : {};
  const loop = st.loop && typeof st.loop === "object" ? st.loop : {};
  const strategy = String(
    st.workspace_strategy || loop.workspace_strategy || "inplace_savepoint"
  );
  const enabled =
    st.mode_b_enabled === true || loop.mode_b_enabled === true || loop.mode_b_enabled === 1;
  const profile =
    (st.executor_profile && typeof st.executor_profile === "object"
      ? st.executor_profile
      : null) ||
    (loop.executor_profile && typeof loop.executor_profile === "object"
      ? loop.executor_profile
      : {});
  const available =
    profile.mode_b_available === undefined ? null : Boolean(profile.mode_b_available);
  return {
    strategy,
    strategy_label: strategy === "shadow_copy" ? "Shadow 沙箱" : "Savepoint 原地",
    mode_b_enabled: enabled,
    mode_b_available: available,
    label: `${strategy === "shadow_copy" ? "Shadow" : "Savepoint"} · Mode B ${
      enabled ? "开" : "关"
    }`,
    disabled_reason: enabled
      ? ""
      : "Mode B 已关闭（deep_loop_mode_b_enabled=false），请拆分为 Mode A",
  };
}

export function buildLoopM2ViewModel(loopState, detail) {
  const st = loopState && typeof loopState === "object" ? loopState : {};
  const phases = Array.isArray(st.phases) ? st.phases : [];
  const current =
    phases.find((p) => p && p.phase_id === st.current_phase_id) ||
    phases.find(
      (p) => p && String(p.state || "").toUpperCase() !== "PHASE_ACCEPTED"
    ) ||
    phases[0] ||
    null;
  const phaseState = String(current?.state || st.loop?.status || "").toUpperCase();
  const strategy = formatLoopStrategyBadge(st);
  const report = current?.latest_report || null;
  const l3 = summarizeLoopL3(report);
  const shadow = current?.latest_shadow || st.latest_shadow || null;
  const shadowId =
    shadow?.shadow_id || current?.shadow_id || st.active_shadow_id || null;
  const shadowStatus = String(shadow?.status || "").toLowerCase();
  const detailObj = detail && typeof detail === "object" ? detail : {};
  const rawConflicts = Array.isArray(detailObj.conflicts) ? detailObj.conflicts : [];
  const conflicts = rawConflicts.slice(0, 20).map((c) => ({
    path: String((c && c.path) || ""),
    reason: String((c && c.reason) || "conflict"),
    diff3_summary: String((c && c.diff3_summary) || "").slice(0, 1000),
  }));
  const isConflict = phaseState === "MERGE_CONFLICT" || shadowStatus === "merge_conflict";
  const conflictCard = {
    show: isConflict,
    shadow_id: shadowId,
    artifact_path:
      shadow?.conflict_artifact_path || detailObj.conflict_artifact_path || null,
    conflicts,
    has_details: conflicts.length > 0,
    can_apply: false,
    can_discard: Boolean(shadowId),
  };
  const bundle =
    current?.latest_escalation_bundle || st.latest_escalation_bundle || null;
  const recSource =
    current?.latest_escalation_bundle &&
    typeof current.latest_escalation_bundle === "object"
      ? current.latest_escalation_bundle
      : {};
  const detailRec =
    detailObj.gemini_recommendation && typeof detailObj.gemini_recommendation === "object"
      ? detailObj.gemini_recommendation
      : {};
  const recommended = String(
    recSource.recommended_recovery ||
      detailRec.recommended_recovery ||
      detailObj.recommended_recovery ||
      ""
  ).trim();
  const escCount = Number(current?.escalation_count ?? 0) || 0;
  const maxEsc =
    Number(
      st.max_escalations_per_phase ??
        bundle?.max_escalations_per_phase ??
        recSource?.max_escalations_per_phase ??
        2
    ) || 2;
  const capReached = escCount >= maxEsc;
  const bundleId = bundle?.bundle_id || detailObj.bundle_id || null;
  const escalationShow = Boolean(
    phaseState === "ESCALATED" ||
      (bundleId && !bundle?.resolution_action && phaseState !== "PHASE_ACCEPTED")
  );
  const escalationCard = {
    show: escalationShow,
    bundle_id: bundleId,
    trigger_reason:
      bundle?.trigger_reason || detailObj.trigger_reason || detailObj.bundle?.trigger_reason || "",
    error_sig:
      current?.last_error_sig || report?.error_sig || detailObj.error_sig || "",
    same_error_streak:
      Number(
        current?.same_error_streak ?? report?.same_error_streak ?? 0
      ) || 0,
    escalation_count: escCount,
    max_escalations_per_phase: maxEsc,
    cap_reached: capReached,
    recommended_recovery: recommended || "retry_with_new_order",
    has_recommendation: Boolean(recommended),
    recommended_label: recommended || "待 Gemini 建议",
    diagnosis_summary:
      recSource.diagnosis_summary || detailRec.diagnosis_summary || "",
    suggest_reset_streak:
      recSource.suggest_reset_streak ?? detailRec.suggest_reset_streak ?? false,
    suggested_next_mode:
      recSource.recommended_next_mode || detailRec.next_mode_hint || null,
    allowed_actions: capReached
      ? ["rollback_and_replan", "hand_off_to_user"]
      : LOOP_RECOVERY_ACTIONS.slice(),
    resolved: Boolean(bundle?.resolution_action),
  };
  const orderMode = String(current?.latest_order?.mode || "").toUpperCase();
  const modeBPassBlocked =
    !strategy.mode_b_enabled &&
    (orderMode === "B" || shadowStatus === "apply_ready" || isConflict);
  const canApplyShadow = Boolean(
    strategy.mode_b_enabled &&
      shadowStatus === "apply_ready" &&
      shadowId &&
      !isConflict &&
      !modeBPassBlocked
  );
  return {
    current_phase: current,
    phase_state: phaseState,
    strategy,
    l3,
    conflict_card: conflictCard,
    escalation_card: escalationCard,
    shadow,
    shadow_id: shadowId,
    shadow_status: shadowStatus,
    can_apply_shadow: canApplyShadow,
    mode_b_pass_blocked: modeBPassBlocked,
    mode_b_disabled_reason: strategy.disabled_reason,
    order_is_mode_b: orderMode === "B",
  };
}

// ---------------------------------------------------------------------------
// R15 M3 minimal deep-loop UI model helpers (policy / timeline / metrics / GC / blind review)
// ---------------------------------------------------------------------------

export const LOOP_POLICY_MODES = Object.freeze(["manual", "auto_low_risk_a"]);
export const LOOP_EVENT_FILTER_TYPES = Object.freeze([
  "",
  "loop_order_staged",
  "order_auto_policy_denied",
  "order_confirmed",
  "loop_report_ready",
  "diff_gate_requested",
  "phase_accepted",
  "phase_stale",
  "loop_policy_changed",
  "loop_gc_run",
]);

export function formatLoopPolicyChip(policy) {
  const raw = policy && typeof policy === "object" ? policy : {};
  const source =
    raw.policy && typeof raw.policy === "object" ? raw.policy : raw;
  const modeRaw = String(
    source.auto_policy_mode || source.mode || "manual"
  ).toLowerCase();
  const mode = LOOP_POLICY_MODES.includes(modeRaw) ? modeRaw : "manual";
  const isAuto = mode === "auto_low_risk_a";
  const enabled = Boolean(
    source.auto_policy_enabled ?? source.enabled ?? raw.auto_policy_enabled
  );
  const limits =
    source.auto_policy_limits && typeof source.auto_policy_limits === "object"
      ? source.auto_policy_limits
      : {};
  const consecutive =
    Number(source.auto_consecutive_count ?? raw.auto_consecutive_count ?? 0) || 0;
  const maxConsecutive =
    Number(
      limits.max_consecutive ??
        source.max_consecutive ??
        raw.max_consecutive ??
        2
    ) || 2;
  return {
    mode,
    is_auto: isAuto,
    enabled,
    requires_confirmation: isAuto ? false : true,
    confirm_text:
      "开启低风险 Mode A 半自动连跑需要二次确认（user_confirmed=true）；仍保留 Kill Switch、Diff Gate 与人工验收。",
    label: isAuto
      ? `半自动 Mode A · ${enabled ? "配置已开" : "配置关闭"} · ${consecutive}/${maxConsecutive}`
      : "人工确认模式",
    tone: isAuto ? (enabled ? "yellow" : "idle") : "green",
    next_mode: isAuto ? "manual" : "auto_low_risk_a",
    auto_consecutive_count: consecutive,
    max_consecutive: maxConsecutive,
  };
}

export function buildLoopTimelineQuery(filters) {
  const f = filters && typeof filters === "object" ? filters : {};
  const pairs = [];
  if (f.event_type) pairs.push(["event_type", String(f.event_type).trim()]);
  if (f.actor) pairs.push(["actor", String(f.actor).trim()]);
  if (f.phase_id) pairs.push(["phase_id", String(f.phase_id).trim()]);
  const since = Number(f.since_event_id ?? 0) || 0;
  if (since > 0) pairs.push(["since_event_id", String(Math.floor(since))]);
  if (f.limit !== undefined && f.limit !== null && f.limit !== "") {
    const lim = Math.max(1, Math.min(Number(f.limit) || 200, 1000));
    pairs.push(["limit", String(lim)]);
  }
  const params = {};
  const parts = [];
  for (const [key, value] of pairs) {
    if (!value) continue;
    params[key] = value;
    parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(value)}`);
  }
  const query = parts.join("&");
  return { params, query, suffix: query ? `?${query}` : "" };
}

export function buildLoopEventsUrl(loopRunId, filters) {
  const id = encodeURIComponent(String(loopRunId || ""));
  const { suffix } = buildLoopTimelineQuery(filters);
  return `/api/loops/${id}/events${suffix}`;
}

export function summarizeLoopMetrics(metricsPayload) {
  const raw =
    metricsPayload && typeof metricsPayload === "object" ? metricsPayload : {};
  const summary =
    raw.summary && typeof raw.summary === "object" ? raw.summary : raw;
  const seedMs = Number(summary.seed_ms ?? 0) || 0;
  const execMs = Number(summary.exec_ms ?? 0) || 0;
  const verifyMs = Number(summary.verify_ms ?? 0) || 0;
  const diffGateMs = Number(summary.diff_gate_ms ?? 0) || 0;
  const totalTimedMs =
    Number(summary.total_timed_ms ?? seedMs + execMs + verifyMs + diffGateMs) ||
    seedMs + execMs + verifyMs + diffGateMs;
  const retryCount = Number(summary.retry_count ?? 0) || 0;
  const addedLines = Number(summary.added_lines ?? 0) || 0;
  const deletedLines = Number(summary.deleted_lines ?? 0) || 0;
  const estPromptChars = Number(summary.est_prompt_chars ?? 0) || 0;
  const rowCount = Number(summary.row_count ?? 0) || 0;
  return {
    row_count: rowCount,
    seed_ms: seedMs,
    exec_ms: execMs,
    verify_ms: verifyMs,
    diff_gate_ms: diffGateMs,
    total_ms: totalTimedMs,
    total_duration_ms: Number(raw.total_duration_ms ?? totalTimedMs) || totalTimedMs,
    retry_count: retryCount,
    added_lines: addedLines,
    deleted_lines: deletedLines,
    est_prompt_chars: estPromptChars,
    text: `耗时 种子 ${seedMs}ms · 执行 ${execMs}ms · 验证 ${verifyMs}ms · Diff Gate ${diffGateMs}ms · 重试 ${retryCount} · 变更 +${addedLines}/-${deletedLines} 行`,
  };
}

export function formatLoopBlindReviewBadge(source) {
  const raw = source && typeof source === "object" ? source : {};
  const phase =
    raw.current_phase && typeof raw.current_phase === "object"
      ? raw.current_phase
      : raw.phase && typeof raw.phase === "object"
        ? raw.phase
        : raw;
  const required = Boolean(
    phase.blind_review_required === true ||
      phase.blind_review_required === 1 ||
      raw.blind_review_required === true ||
      raw.blind_review_required === 1
  );
  const taskId = phase.blind_review_task_id || raw.blind_review_task_id || null;
  const sessionId =
    phase.blind_review_session_id || raw.blind_review_session_id || null;
  const completed = Boolean(
    phase.blind_review === true ||
      raw.blind_review === true ||
      (taskId && sessionId)
  );
  const riskHigh = String(phase.risk_level || raw.risk_level || "").toLowerCase() === "high";
  const degraded = Boolean(
    phase.blind_review_degraded ||
      raw.blind_review_degraded ||
      (Boolean(phase.blind_review_warning || raw.blind_review_warning) && !completed)
  );
  const warning = String(
    phase.blind_review_warning || raw.blind_review_warning || ""
  ).trim();
  const warningText =
    warning ||
    (degraded
      ? "未提供独立盲审会话；已按 warn_only 降级，请人工新开会话完成盲审。"
      : "");
  const show = Boolean(required || completed || degraded || riskHigh || warningText);
  let tone = "idle";
  let label = "未要求盲审";
  if (completed) {
    tone = "green";
    label = "独立会话盲审完成";
  } else if (degraded) {
    tone = "yellow";
    label = "盲审降级：需人工新开会话";
  } else if (required || riskHigh) {
    tone = "yellow";
    label = "高风险盲审待完成";
  }
  return {
    show,
    required,
    completed,
    degraded,
    tone,
    label,
    warning: warningText,
    show_degraded_warning: Boolean(degraded && warningText),
    task_id: taskId,
    session_id: sessionId,
  };
}

export function buildLoopGCPreview(gcResult, options = {}) {
  const raw = gcResult && typeof gcResult === "object" ? gcResult : null;
  const opts = options && typeof options === "object" ? options : {};
  const candidates = Array.isArray(raw?.candidates) ? raw.candidates : [];
  const dryRun = raw ? raw.dry_run !== false : true;
  const deletedCount = Number(raw?.deleted_count ?? 0) || 0;
  const reclaimedBytes = Number(raw?.reclaimed_bytes ?? 0) || 0;
  const skippedProtected = Number(raw?.skipped_protected_count ?? 0) || 0;
  const errors = Array.isArray(raw?.errors) ? raw.errors : [];
  const show = opts.show === undefined ? Boolean(raw) : Boolean(opts.show);
  const confirmed = Boolean(opts.userConfirmed);
  return {
    show,
    dry_run: dryRun,
    candidates,
    candidate_count: candidates.length,
    deleted_count: deletedCount,
    reclaimed_bytes: reclaimedBytes,
    skipped_protected_count: skippedProtected,
    errors,
    requires_confirmation: true,
    requires_user_confirmation: !dryRun && !confirmed,
    confirmed,
    can_execute: Boolean(dryRun && candidates.length > 0 && !confirmed),
    preview_only: dryRun,
    label: dryRun
      ? `GC 预览：${candidates.length} 个候选（尚未删除）`
      : `GC 已执行：删除 ${deletedCount} 项，释放 ${reclaimedBytes} 字节`,
    confirm_text:
      "真实删除必须二次确认（user_confirmed=true）；仅清理超期 applied/discarded 与旧版已验收 savepoint。",
    confirm_label: "确认执行真实删除",
  };
}

export const ORB_PULSE_MS = 1000;
export const ORB_UNREAD_STORAGE_PREFIX = "ag-advisor-unread-v1:";

export function unreadStorageKey(binding) {
  const b = binding && typeof binding === "object" ? binding : {};
  const sid = String(b.advisor_session_id || b.ag_session_id || "").trim();
  return sid ? ORB_UNREAD_STORAGE_PREFIX + sid : null;
}

export function clampUnreadCount(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return Math.min(99, Math.floor(n));
}

export function formatUnreadBadge(count) {
  const n = clampUnreadCount(count);
  if (n <= 0) return null;
  const label = n === 1 ? "" : n > 9 ? "9+" : String(n);
  return {
    count: n,
    label,
    dot: n === 1,
    aria: `${n} 条未读消息`,
  };
}

export function computeOrbCommState(input = {}) {
  const src = input && typeof input === "object" ? input : {};
  const state = String(src.orbState || "").toLowerCase();
  if (src.connection === "offline" || src.bridgeConnected === false) return "offline";
  if (
    src.streaming === true ||
    src.queued === true ||
    state.includes("reading") ||
    state.includes("pending_review") ||
    state.includes("pending")
  ) {
    return "communicating";
  }
  return "idle";
}

export function orbAriaLabel(input = {}) {
  const src = input && typeof input === "object" ? input : {};
  const comm = String(src.commState || "idle");
  const commLabel =
    comm === "communicating" ? "正在与 Neon 沟通" : comm === "offline" ? "连接离线" : "空闲";
  const unread = clampUnreadCount(src.unread);
  const unreadLabel = unread > 0 ? `，${unread} 条未读消息` : "";
  return `Advisor 悬浮球，${commLabel}${unreadLabel}；点击打开面板`;
}

export function loadUnreadCount(binding, storage = null) {
  const key = unreadStorageKey(binding);
  if (!key || !storage || typeof storage.getItem !== "function") return 0;
  try {
    return clampUnreadCount(storage.getItem(key));
  } catch (e) {
    return 0;
  }
}

export function saveUnreadCount(binding, value, storage = null) {
  const key = unreadStorageKey(binding);
  if (!key || !storage || typeof storage.setItem !== "function") return;
  try {
    storage.setItem(key, String(clampUnreadCount(value)));
  } catch (e) {}
}

export function buildLoopM3ViewModel(
  loopState,
  policy,
  metricsPayload,
  eventsPayload,
  gcPreview
) {
  const st = loopState && typeof loopState === "object" ? loopState : {};
  const phases = Array.isArray(st.phases) ? st.phases : [];
  const current =
    phases.find((p) => p && p.phase_id === st.current_phase_id) ||
    phases.find((p) => p && String(p.state || "").toUpperCase() !== "PHASE_ACCEPTED") ||
    phases[0] ||
    null;
  const events = Array.isArray(eventsPayload?.events)
    ? eventsPayload.events
    : Array.isArray(eventsPayload)
      ? eventsPayload
      : [];
  return {
    policy_chip: formatLoopPolicyChip(policy || st),
    timeline_events: events.slice(0, 100),
    timeline_count: events.length,
    metrics_summary: summarizeLoopMetrics(metricsPayload || {}),
    gc_modal: buildLoopGCPreview(gcPreview || null),
    blind_review_badge: formatLoopBlindReviewBadge(current || st),
  };
}

export function computeOrbToastPlacement({
  orbX = 0,
  orbY = 0,
  orbW = 42,
  orbH = 42,
  viewportW = 1280,
  viewportH = 800,
  margin = 8,
  gap = 12,
  maxWidth = 300,
} = {}) {
  const vw = Math.max(1, Number(viewportW) || 0);
  const vh = Math.max(1, Number(viewportH) || 0);
  const ox = Number.isFinite(Number(orbX)) ? Number(orbX) : 0;
  const oy = Number.isFinite(Number(orbY)) ? Number(orbY) : 0;
  const ow = Math.max(1, Number(orbW) || 42);
  const oh = Math.max(1, Number(orbH) || 42);
  const g = Math.max(0, Number(gap) || 0);
  const m = Math.max(0, Number(margin) || 0);
  const leftSpace = Math.max(0, ox - g - m);
  const rightSpace = Math.max(0, vw - (ox + ow) - g - m);
  const side = rightSpace >= leftSpace ? "right" : "left";
  const available = side === "right" ? rightSpace : leftSpace;
  const width = Math.max(72, Math.min(Math.max(72, Number(maxWidth) || 300), available || 220));
  const top = Math.max(30, Math.min(vh - 30, oy + oh / 2));
  return {
    side,
    top: Math.round(top),
    maxWidth: Math.round(width),
    left: side === "right" ? Math.round(ox + ow + g) : null,
    right: side === "left" ? Math.round(vw - (ox - g)) : null,
  };
}

export function blockedQueueNoticeKey(init = {}) {
  const msg = init && typeof init === "object" ? init : {};
  if (!msg.switched || !msg.blocked_by_other_session) return "";
  const blocking = String(msg.blocking_session_id || "").trim();
  if (!blocking) return "";
  const active =
    (msg.active_turn && typeof msg.active_turn === "object" ? msg.active_turn : null) ||
    (msg.queue_state &&
    typeof msg.queue_state === "object" &&
    msg.queue_state.active_turn &&
    typeof msg.queue_state.active_turn === "object"
      ? msg.queue_state.active_turn
      : null);
  const turnId = active ? String(active.turn_id || active.request_id || "").trim() : "";
  return `blocked:${blocking}:${turnId || "active"}`;
}
