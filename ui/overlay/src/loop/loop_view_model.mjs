export const R24_PANEL_MIN_WIDTH = 340;
export const R24_PANEL_MIN_HEIGHT = 320;
export const R24_PANEL_DEFAULT_WIDTH = 440;
export const R24_PANEL_DEFAULT_HEIGHT = 680;
export const R24_VIEWPORT_MARGIN = 16;
export const PANEL_SIZE_STORAGE_KEY = "ag-advisor-panel-size-v1";
export const RECONNECT_BACKOFF_MS = [1000, 2000, 5000, 10000];

export const ROADMAP_STATE_LABELS = Object.freeze({
  PLANNED: { label: "待开始", tone: "idle" },
  ORDER_PENDING_CONFIRM: { label: "待放行", tone: "pending" },
  ORDER_STAGED: { label: "待放行", tone: "pending" },
  EXECUTING: { label: "执行中", tone: "running" },
  TESTS_PASSED: { label: "待审改动", tone: "warn" },
  DIFF_GATE_PENDING: { label: "改动审阅中", tone: "pending" },
  WAIT_USER_ACCEPT: { label: "待验收", tone: "warn" },
  PHASE_ACCEPTED: { label: "已验收", tone: "ok" },
  STALE: { label: "基线过期", tone: "warn" },
  FAILED_RETRYABLE: { label: "失败可重试", tone: "danger" },
  ESCALATED: { label: "已升级排障", tone: "danger" },
  INTERRUPTED: { label: "已中断", tone: "warn" },
  CANCELLED: { label: "已取消", tone: "muted" },
  ROLLED_BACK: { label: "已回滚", tone: "muted" },
  SHADOW_SEEDING: { label: "沙箱准备中", tone: "pending" },
  MERGE_CONFLICT: { label: "合并冲突", tone: "danger" },
  MODE_B_ABORTED: { label: "沙箱已中止", tone: "danger" },
});

function normState(value) {
  return String(value == null ? "" : value).toUpperCase();
}

function normFiles(files) {
  const out = [];
  if (!Array.isArray(files)) return out;
  for (const item of files) {
    let raw = String(item == null ? "" : item).replace(/\\/g, "/").trim();
    while (raw.startsWith("./")) raw = raw.slice(2);
    if (raw && !out.includes(raw)) out.push(raw);
  }
  out.sort();
  return out;
}

function blockingCodes(loopState) {
  const list = Array.isArray(loopState?.blocking) ? loopState.blocking : [];
  return new Set(list.map((b) => String(b?.code || "")));
}

function pickCurrentPhase(loopState) {
  const phases = Array.isArray(loopState?.phases) ? loopState.phases : [];
  const currentId = loopState?.current_phase_id;
  const current = phases.find((p) => p && currentId && p.phase_id === currentId);
  if (current && normState(current.state) !== "PHASE_ACCEPTED") return current;
  return phases.find((p) => p && normState(p.state) !== "PHASE_ACCEPTED") || null;
}

export function stateMeta(state) {
  const key = normState(state) || "PLANNED";
  const found = ROADMAP_STATE_LABELS[key];
  if (found) return { label: found.label, tone: found.tone };
  return { label: key || "未知状态", tone: "muted" };
}

/**
 * R24 deterministic roadmap projection (pure, no AI summary).
 * Always returns nodes sorted by phase_seq then phase_id, each with a fixed
 * 3-line summary and dependency blocked_by info.
 */
export function buildRoadmapNodes(loopState) {
  const projectionNodes =
    loopState && loopState.roadmap_projection && Array.isArray(loopState.roadmap_projection.nodes)
      ? loopState.roadmap_projection.nodes
      : null;
  const source = Array.isArray(projectionNodes) ? projectionNodes : Array.isArray(loopState?.phases) ? loopState.phases : [];
  const decorated = source
    .filter((p) => p && typeof p === "object")
    .map((p, index) => ({
      raw: p,
      index,
      seq: Number(p.phase_seq) || 0,
      id: String(p.phase_id || ""),
    }));
  decorated.sort((a, b) => a.seq - b.seq || a.id.localeCompare(b.id) || a.index - b.index);
  const ordered = decorated.map((d) => d.raw);
  const bySeq = new Map();
  const byId = new Map();
  for (const p of ordered) {
    const seq = Number(p.phase_seq) || 0;
    if (!bySeq.has(seq)) bySeq.set(seq, p);
    if (p.phase_id) byId.set(String(p.phase_id), p);
  }
  return ordered.map((p) => {
    const seq = Number(p.phase_seq) || 0;
    const state = normState(p.state) || "PLANNED";
    const meta = stateMeta(state);
    const rawDeps = Array.isArray(p.depends_on) ? p.depends_on : [];
    const dependencies = [];
    for (const rawDep of rawDeps) {
      let depSeq = null;
      let depId = null;
      if (rawDep != null && typeof rawDep === "object") {
        if (rawDep.phase_seq != null) depSeq = Number(rawDep.phase_seq);
        if (rawDep.phase_id != null) depId = String(rawDep.phase_id);
      } else if (typeof rawDep === "number" || /^\d+$/.test(String(rawDep))) {
        depSeq = Number(rawDep);
      } else if (rawDep != null && String(rawDep).trim()) {
        depId = String(rawDep).trim();
      }
      const dep = (depSeq != null && bySeq.get(depSeq)) || (depId && byId.get(depId)) || null;
      const depSeqDisplay = depSeq != null ? depSeq : dep ? Number(dep.phase_seq) || 0 : null;
      if (!dep) {
        dependencies.push({
          phase_seq: depSeqDisplay,
          phase_id: depId,
          satisfied: false,
          text: `依赖阶段 P${depSeqDisplay == null ? "?" : depSeqDisplay} 不存在`,
        });
      } else {
        const satisfied = normState(dep.state) === "PHASE_ACCEPTED";
        const depSeqNum = Number(dep.phase_seq) || 0;
        dependencies.push({
          phase_seq: depSeqNum,
          phase_id: dep.phase_id || null,
          satisfied,
          text: satisfied ? `依赖阶段 P${depSeqNum} 已验收` : `等待阶段 P${depSeqNum} 验收`,
        });
      }
    }
    const blockedBy = dependencies.filter((d) => !d.satisfied).map((d) => d.text);
    const title = String(p.title || "").trim() || "未命名阶段";
    const objective = String(p.objective || "").trim() || "（未填写目标）";
    const allowedFiles = normFiles(p.allowed_files);
    const criteria = Array.isArray(p.acceptance_criteria) ? p.acceptance_criteria : [];
    const risk = String(p.risk_level || "low");
    const attemptCount = Number(p.attempt_count) || 0;
    const line1 = `阶段 P${seq} · ${title} · ${meta.label}`;
    const line2 = `目标：${objective}`;
    const line3 = `范围：${allowedFiles.length} 个文件 · 风险：${risk} · 验收项：${criteria.length} 项 · 尝试 ${attemptCount} 次`;
    return {
      phase_id: p.phase_id || null,
      phase_seq: seq,
      title,
      objective,
      state,
      state_label: meta.label,
      state_tone: meta.tone,
      lines: [line1, line2, line3],
      line1,
      line2,
      line3,
      blocked: blockedBy.length > 0,
      blocked_by: blockedBy,
      dependencies,
      mode_hint: p.mode_hint || "A",
      risk_level: risk,
      allowed_files: allowedFiles,
      allowed_files_count: allowedFiles.length,
      acceptance_criteria: criteria,
      acceptance_criteria_count: criteria.length,
      depends_on: rawDeps,
      max_changed_lines: p.max_changed_lines,
      verify_profile_id: p.verify_profile_id || null,
      attempt_count: attemptCount,
      generation: Number(p.generation) || 1,
      escalation_count: Number(p.escalation_count) || 0,
      notes: String(p.notes || ""),
      rollback_note: String(p.rollback_note || ""),
      latest_order: p.latest_order || null,
      latest_report: p.latest_report || null,
      latest_acceptance: p.latest_acceptance || null,
      review_task: p.review_task || null,
      created_at: p.created_at || null,
      updated_at: p.updated_at || null,
    };
  });
}

function makeAction(kind, label, hint, extra = {}) {
  return {
    kind,
    label,
    hint,
    tone: extra.tone || "default",
    disabled: Boolean(extra.disabled),
    command: extra.command || null,
    payload: extra.payload || null,
    requiresModal: Boolean(extra.requiresModal),
    modalStep: extra.modalStep || null,
    requiresInput: extra.requiresInput || null,
    phaseId: extra.phaseId || null,
    unique: true,
  };
}

/**
 * Single primary action for the minimal R24 surface. Never suggests a parallel
 * approve/release/accept trio; Plan Gate BLOCK/STALE/not-passed never yields
 * approve_and_release.
 */
export function derivePrimaryLoopAction(loopState, opts = {}) {
  const offline = opts.connected === false;
  const finish = (action) => {
    if (!offline || action.disabled || action.kind === "wait" || action.kind === "none") return action;
    return {
      ...action,
      disabled: true,
      hint: `${action.hint || ""}${action.hint ? " " : ""}（连接恢复后可用）`.trim(),
    };
  };
  const hasActive = Boolean(
    loopState && (loopState.loop_run_id || loopState.loop) || opts.activeLoopId
  );
  if (!hasActive) {
    if (opts.deepLoopEnabled === false) {
      return finish(makeAction("none", "深度合作已禁用", "deep_loop_enabled=false", { disabled: true }));
    }
    if (opts.collabMode && opts.collabMode !== "deep") {
      return finish(
        makeAction("switch_deep", "切换到深度合作", "当前为日常咨询模式；切换到深度合作后开始任务", {
          tone: "primary",
          command: "set_collab_mode",
          payload: { mode: "deep" },
        })
      );
    }
    return finish(
      makeAction("start_loop", "开始深度任务", "输入目标并由本地确认启动（Tier-0 探测）", {
        tone: "primary",
        command: "start_loop",
        requiresInput: "loopGoal",
      })
    );
  }
  const roadmap = loopState && loopState.roadmap ? loopState.roadmap : null;
  if (!roadmap) {
    return finish(
      makeAction("wait_roadmap", "等待 Gemini 提交路线图", "深度任务已启动；Gemini 保存路线图后在此审阅", {
        disabled: true,
      })
    );
  }
  const nodes = buildRoadmapNodes(loopState);
  const phase = pickCurrentPhase(loopState) || null;
  const phaseId = phase && phase.phase_id ? phase.phase_id : null;
  const state = phase ? normState(phase.state) || "PLANNED" : "";
  const codes = blockingCodes(loopState);
  const approved = Boolean(roadmap.approved_by_user) || String(roadmap.status || "").toLowerCase() === "approved";
  const task = loopState && loopState.plan_gate_task ? loopState.plan_gate_task : null;
  const verdict = normState(task && task.verdict);
  const reviewState = normState(task && task.review_state);
  const planGatePassed = verdict === "PASS" || verdict === "WARN";
  const planGateBlocked = verdict === "BLOCK";
  const planGateStale = verdict === "STALE";
  const arm = loopState && loopState.release_arm ? loopState.release_arm : null;
  const stagedOrder =
    phase &&
    phase.latest_order &&
    String(phase.latest_order.status || "").toLowerCase() === "staged"
      ? phase.latest_order
      : null;
  const orderPending =
    state === "ORDER_PENDING_CONFIRM" ||
    state === "ORDER_STAGED" ||
    codes.has("ORDER_PENDING_USER_CONFIRM") ||
    Boolean(stagedOrder);

  if (!approved) {
    if (planGateBlocked) {
      return finish(
        makeAction("review_plan", "重新审方案", "Plan Gate 返回 BLOCK：请修改路线图并重新审阅", {
          tone: "warn",
          command: "review_plan",
          phaseId,
        })
      );
    }
    if (planGateStale) {
      return finish(
        makeAction("review_plan", "重新审方案", "Plan Gate 结论已过期（STALE）：请重新审阅", {
          tone: "warn",
          command: "review_plan",
          phaseId,
        })
      );
    }
    if (!planGatePassed) {
      if (task && reviewState && reviewState !== "PENDING_TRIGGER") {
        return finish(
          makeAction("wait_plan_gate", "等待方案审阅", `Plan Gate 审阅中（${reviewState}）`, {
            disabled: true,
            phaseId,
          })
        );
      }
      return finish(
        makeAction("review_plan", "审方案", "先审阅方案（Plan Gate）；PASS/WARN 后才能批准并放行", {
          tone: "primary",
          command: "review_plan",
          phaseId,
        })
      );
    }
    return finish(
      makeAction(
        "approve_and_release",
        "批准并放行",
        orderPending
          ? "本地一次确认：批准路线图并立即放行当前待确认工单"
          : "本地一次确认：批准路线图；下一份合规工单提交时自动放开执行（一次有效）",
        {
          tone: "primary",
          command: "approve_and_release",
          requiresModal: true,
          modalStep: "CONFIRM_PLAN_AND_RELEASE",
          phaseId,
        }
      )
    );
  }
  // Approved roadmap
  const armExpired = Boolean(arm && arm.expired);
  const armArmed = Boolean(arm && arm.armed);
  if (orderPending) {
    return finish(
      makeAction("approve_and_release", "批准并放行", "本地一次确认：放行当前待确认工单并开始执行", {
        tone: "primary",
        command: "approve_and_release",
        requiresModal: true,
        modalStep: "CONFIRM_PLAN_AND_RELEASE",
        phaseId,
      })
    );
  }
  if (armArmed) {
    return finish(
      makeAction("cancel_release_arm", "撤销待放行", `已批准并等待下一份合规工单自动执行（有效期至 ${arm.expires_at || "30 分钟内"}）`, {
        tone: "warn",
        command: "cancel_release_arm",
        payload: { user_confirmed: true, roadmap_id: roadmap.roadmap_id || null },
        phaseId,
      })
    );
  }
  if (armExpired) {
    return finish(
      makeAction("approve_and_release", "重新批准并放行", "上次待放行已过期；重新本地确认后等待合规工单自动执行", {
        tone: "primary",
        command: "approve_and_release",
        requiresModal: true,
        modalStep: "CONFIRM_PLAN_AND_RELEASE",
        phaseId,
      })
    );
  }
  if (!phase) {
    return finish(
      makeAction("seal_loop", "封存交接", "全部阶段已验收：封存交接快照并结束本轮深度任务", {
        tone: "primary",
        command: "snapshot",
        phaseId: null,
      })
    );
  }
  if (state === "EXECUTING" || state === "SHADOW_SEEDING" || loopState.executor_busy) {
    return finish(
      makeAction("wait", "正在执行…", "阶段执行中；完成后会提示审阅改动", { disabled: true, phaseId })
    );
  }
  if (state === "TESTS_PASSED" || codes.has("PHASE_AWAITING_DIFF_GATE_OR_ACCEPTANCE")) {
    return finish(
      makeAction("request_diff_gate", "审阅改动", "改动已通过本地测试：确认后拉取 Diff 并请求 Diff Gate", {
        tone: "primary",
        command: "request_diff_gate",
        requiresModal: true,
        modalStep: "CONFIRM_DIFF_GATE",
        phaseId,
      })
    );
  }
  if (state === "DIFF_GATE_PENDING" || codes.has("PHASE_WAITING_DIFF_GATE")) {
    return finish(
      makeAction("wait", "等待改动审阅", "Diff Gate 审阅中；完成后进入人工验收", { disabled: true, phaseId })
    );
  }
  if (state === "WAIT_USER_ACCEPT" || codes.has("PHASE_AWAITING_USER_ACCEPTANCE")) {
    return finish(
      makeAction("accept_phase", "验收阶段", "逐项核对 L1/L2/L3、Diff 统计与警告后验收或打回", {
        tone: "primary",
        command: "accept_phase",
        requiresModal: true,
        modalStep: "CONFIRM_ACCEPT_PHASE",
        phaseId,
      })
    );
  }
  if (
    state === "MERGE_CONFLICT" ||
    state === "ESCALATED" ||
    state === "INTERRUPTED" ||
    state === "MODE_B_ABORTED" ||
    state === "FAILED_RETRYABLE" ||
    state === "STALE"
  ) {
    return finish(
      makeAction("advanced_recovery", "需要恢复处理", "请展开「更多 / 高级」处理冲突、升级恢复或重新提交工单", {
        tone: "warn",
        disabled: false,
        phaseId,
      })
    );
  }
  return finish(
    makeAction("wait", "等待 Gemini 提交工单", "路线图已批准；Gemini 提交合规工单后按当前策略放行", {
      disabled: true,
      phaseId,
    })
  );
}

/**
 * Stage gating: prevents skipping directly to later confirmation steps.
 */
export function canEnterConfirmStep(step, loopState, opts = {}) {
  const s = normState(step || "IDLE");
  if (!s || s === "IDLE") return true;
  const hasActive = Boolean(loopState && (loopState.loop_run_id || loopState.loop) || opts.activeLoopId);
  if (!hasActive) return false;
  const roadmap = loopState && loopState.roadmap ? loopState.roadmap : null;
  if (!roadmap) return false;
  const approved = Boolean(roadmap.approved_by_user) || String(roadmap.status || "").toLowerCase() === "approved";
  const phase = pickCurrentPhase(loopState) || null;
  const state = phase ? normState(phase.state) : "";
  const codes = blockingCodes(loopState);
  const task = loopState && loopState.plan_gate_task ? loopState.plan_gate_task : null;
  const verdict = normState(task && task.verdict);
  const planGatePassed = verdict === "PASS" || verdict === "WARN";
  if (s === "CONFIRM_PLAN_AND_RELEASE") {
    if (!approved) return planGatePassed;
    const stagedOrder =
      phase && phase.latest_order && String(phase.latest_order.status || "").toLowerCase() === "staged";
    const orderPending =
      state === "ORDER_PENDING_CONFIRM" ||
      state === "ORDER_STAGED" ||
      codes.has("ORDER_PENDING_USER_CONFIRM") ||
      Boolean(stagedOrder);
    if (orderPending) return true;
    const arm = loopState && loopState.release_arm ? loopState.release_arm : null;
    if (arm && arm.armed) return false;
    return true;
  }
  if (!approved) return false;
  if (s === "CONFIRM_DIFF_GATE") {
    return state === "TESTS_PASSED" || codes.has("PHASE_AWAITING_DIFF_GATE_OR_ACCEPTANCE");
  }
  if (s === "CONFIRM_ACCEPT_PHASE") {
    return state === "WAIT_USER_ACCEPT" || codes.has("PHASE_AWAITING_USER_ACCEPTANCE");
  }
  return false;
}

export function buildApprovalSummary(loopState) {
  const roadmap = loopState && loopState.roadmap ? loopState.roadmap : {};
  const nodes = buildRoadmapNodes(loopState);
  const currentId = loopState && loopState.current_phase_id;
  const phase =
    nodes.find((n) => currentId && n.phase_id === currentId) ||
    nodes.find((n) => n.state !== "PHASE_ACCEPTED") ||
    nodes[0] ||
    null;
  const task = loopState && loopState.plan_gate_task ? loopState.plan_gate_task : {};
  const verdict = normState(task.verdict);
  const reviewState = normState(task.review_state);
  const stagedOrder =
    phase && phase.latest_order && String(phase.latest_order.status || "").toLowerCase() === "staged"
      ? phase.latest_order
      : null;
  const riskLevel = phase ? String(phase.risk_level || "low") : "low";
  const planGatePassed = verdict === "PASS" || verdict === "WARN";
  return {
    roadmapId: roadmap.roadmap_id || null,
    expectedVersion: roadmap.version != null ? Number(roadmap.version) : null,
    expectedSnapshotHash: roadmap.snapshot_hash || null,
    approved: Boolean(roadmap.approved_by_user) || String(roadmap.status || "").toLowerCase() === "approved",
    planGateVerdict: verdict || null,
    planGateReviewState: reviewState || null,
    planGatePassed,
    planGateBlocked: verdict === "BLOCK",
    planGateStale: verdict === "STALE",
    warn: verdict === "WARN",
    targetPhaseId: phase ? phase.phase_id : null,
    phaseSeq: phase ? phase.phase_seq : null,
    phaseTitle: phase ? phase.title : "",
    phaseState: phase ? phase.state : "",
    fileCount: phase ? phase.allowed_files_count : 0,
    allowedFiles: phase ? phase.allowed_files : [],
    riskLevel,
    highRisk: riskLevel === "high",
    needsHighRiskAck: riskLevel === "high" || verdict === "WARN",
    stagedOrder,
    hasStagedOrder: Boolean(stagedOrder),
    goal: roadmap.root_goal || (loopState && loopState.loop && loopState.loop.root_goal) || "",
    phasesTotal: nodes.length,
    phasesAccepted: nodes.filter((n) => n.state === "PHASE_ACCEPTED").length,
  };
}

export function buildAcceptanceSummary(loopState) {
  const phase = pickCurrentPhase(loopState) || null;
  const report = phase && phase.latest_report ? phase.latest_report : null;
  const ll = (report && report.l1_l2_l3_status) || {};
  const diffStatRaw = (report && report.diff_stat) || {};
  const changedFiles = report && Array.isArray(report.changed_files) ? report.changed_files : [];
  const l3Diff = (report && report.l3_diff) || {};
  const l3Counts = ll.l3_counts || {};
  const warnings = [];
  if (ll.l1_passed === false) warnings.push("L1 未通过");
  if (ll.l2_passed === false) warnings.push("L2 未通过");
  if (ll.l3_passed === false) warnings.push("L3 未通过");
  const newRegressions = Number(l3Diff.new_regressions ?? l3Counts.new_regressions ?? 0) || 0;
  const stillFailing = Number(l3Diff.still_failing ?? l3Counts.still_failing ?? 0) || 0;
  const missingTests = Number(l3Diff.missing_tests ?? l3Counts.missing_tests ?? 0) || 0;
  const flakyTests = Number(l3Diff.flaky_tests ?? l3Counts.flaky_tests ?? 0) || 0;
  if (newRegressions > 0) warnings.push(`L3 新增回归 ${newRegressions} 项`);
  if (stillFailing > 0) warnings.push(`仍有 ${stillFailing} 项测试未通过`);
  if (missingTests > 0) warnings.push(`缺失测试 ${missingTests} 项`);
  if (flakyTests > 0) warnings.push(`不稳定测试 ${flakyTests} 项`);
  if (report && report.failure_reason) warnings.push(`失败原因：${report.failure_reason}`);
  if (report && report.l3_passed === false) warnings.push("L3 基线校验未通过");
  const state = phase ? normState(phase.state) : "";
  const codes = blockingCodes(loopState);
  const acceptReady = state === "WAIT_USER_ACCEPT" || codes.has("PHASE_AWAITING_USER_ACCEPTANCE");
  const reviewTask = phase && phase.review_task ? phase.review_task : null;
  const diffGateVerdict = normState(
    (reviewTask && reviewTask.verdict) ||
      (phase && (phase.diff_gate_verdict || phase.review_verdict)) ||
      (report && (report.diff_gate_verdict || report.review_verdict)) ||
      ""
  );
  const diffAdded = Number(diffStatRaw.added ?? diffStatRaw.added_lines ?? 0) || 0;
  const diffDeleted = Number(diffStatRaw.deleted ?? diffStatRaw.deleted_lines ?? 0) || 0;
  const diffFiles = Number(diffStatRaw.files ?? diffStatRaw.changed_files ?? changedFiles.length) || 0;
  const light = (v) => (v === true ? "通过" : v === false ? "未通过" : "未知");
  return {
    phaseId: phase ? phase.phase_id : null,
    phaseSeq: phase ? phase.phase_seq : null,
    title: phase ? phase.title : "",
    state,
    ready: acceptReady,
    canAccept: acceptReady,
    canReject: Boolean(phase),
    reportId: report ? report.report_id : null,
    reportStatus: report ? report.status : null,
    attemptNo: report ? report.attempt_no : null,
    l1Passed: ll.l1_passed ?? null,
    l2Passed: ll.l2_passed ?? null,
    l3Passed: ll.l3_passed ?? null,
    l3Status: ll.l3_status || (report && report.l3_status) || null,
    l1Label: light(ll.l1_passed),
    l2Label: light(ll.l2_passed),
    l3Label: light(ll.l3_passed),
    diffGateVerdict: diffGateVerdict || null,
    diffGateTaskId: phase ? phase.review_task_id || null : null,
    diffStat: { added: diffAdded, deleted: diffDeleted, files: diffFiles },
    changedFiles: changedFiles.slice(0, 20),
    l3Diff: { newRegressions, stillFailing, missingTests, flakyTests },
    warnings,
    acceptanceCriteria: phase && Array.isArray(phase.acceptance_criteria) ? phase.acceptance_criteria : [],
    allowedFiles: phase && Array.isArray(phase.allowed_files) ? phase.allowed_files : [],
    riskLevel: phase ? phase.risk_level || "low" : "low",
    report,
  };
}

export function describeConnectionState(input = {}) {
  const connection = String(input.connection || "connecting");
  const healthz = input.healthz == null ? null : String(input.healthz);
  const authOk = Boolean(input.authOk) || connection === "online";
  const authTimedOut = Boolean(input.authTimedOut);
  const authError = String(input.authError || "");
  const wsFailures = Number(input.wsFailures || 0);
  const bundleStale = Boolean(input.bundleStale);
  const healthOk = healthz === "ok" || healthz === "healthy" || input.connected === true;
  const healthDown = healthz === "offline" || healthz === "down" || healthz === "error";
  const upgradeHint = bundleStale
    ? "前端界面版本较旧：请刷新悬浮窗（或在高级中切换回旧版再切回）以加载最新界面。"
    : "";
  if (authOk) {
    return {
      tone: "online",
      label: "在线",
      statusText: "在线",
      detail: "Daemon 在线，WebSocket 已鉴权",
      healthz: healthz || "ok",
      canRetry: false,
      upgradeHint,
    };
  }
  if (healthOk && !healthDown) {
    if (authTimedOut) {
      return {
        tone: "warn",
        label: "鉴权超时",
        statusText: "WS/鉴权异常",
        detail: `Daemon 在线，但 WebSocket 鉴权超时${authError ? `（${authError}）` : "（可能是会话绑定不匹配）"}，正在重连`,
        healthz: "ok",
        canRetry: true,
        upgradeHint,
      };
    }
    if (wsFailures >= 2) {
      return {
        tone: "warn",
        label: "WS 异常",
        statusText: "WS 异常",
        detail: `Daemon 在线，但 WebSocket 已断开 ${wsFailures} 次${authError ? `（${authError}）` : ""}，正在重连`,
        healthz: "ok",
        canRetry: true,
        upgradeHint,
      };
    }
    return {
      tone: "connecting",
      label: "连接中",
      statusText: "连接中…",
      detail: `Daemon 在线，正在连接/鉴权${wsFailures ? `（第 ${wsFailures} 次重试）` : ""}`,
      healthz: "ok",
      canRetry: true,
      upgradeHint,
    };
  }
  if (healthDown) {
    return {
      tone: "offline",
      label: "Daemon 离线",
      statusText: "Daemon 离线",
      detail: `无法访问 Daemon /healthz${authError ? `（${authError}）` : ""}`,
      healthz: "offline",
      canRetry: true,
      upgradeHint,
    };
  }
  if (connection === "offline") {
    return {
      tone: "offline",
      label: "Daemon 离线",
      statusText: "Daemon 离线",
      detail: `Daemon 连接失败${authError ? `（${authError}）` : ""}`,
      healthz: healthz || "unknown",
      canRetry: true,
      upgradeHint,
    };
  }
  return {
    tone: "connecting",
    label: "连接中",
    statusText: "连接中…",
    detail: `正在连接 Daemon${authError ? `（${authError}）` : ""}`,
    healthz: healthz || "unknown",
    canRetry: true,
    upgradeHint,
  };
}

export function nextReconnectDelay(attempt, opts = {}) {
  const idx = Math.max(0, Math.min(RECONNECT_BACKOFF_MS.length - 1, Math.floor(Number(attempt) || 0)));
  const base = RECONNECT_BACKOFF_MS[idx];
  const jitterRatio = opts.jitterRatio == null ? 0.2 : Number(opts.jitterRatio) || 0;
  const random = typeof opts.random === "function" ? opts.random : Math.random;
  const roll = Math.max(0, Math.min(1, Number(random()) || 0));
  const factor = 1 + (roll * 2 - 1) * jitterRatio;
  const raw = Math.round(base * factor);
  const maxDelay = opts.maxDelayMs == null ? 12000 : Number(opts.maxDelayMs) || 12000;
  return Math.max(200, Math.min(maxDelay, raw));
}

export function clampPanelSize(size = {}, viewport = {}) {
  const vw = Number(viewport.width || viewport.vw || (typeof window !== "undefined" ? window.innerWidth : 1280)) || 1280;
  const vh = Number(viewport.height || viewport.vh || (typeof window !== "undefined" ? window.innerHeight : 800)) || 800;
  const margin = R24_VIEWPORT_MARGIN;
  const maxW = Math.max(240, vw - margin * 2);
  const maxH = Math.max(220, vh - margin * 2);
  const minW = Math.min(R24_PANEL_MIN_WIDTH, maxW);
  const minH = Math.min(R24_PANEL_MIN_HEIGHT, maxH);
  const defaultH = Math.min(R24_PANEL_DEFAULT_HEIGHT, Math.max(minH, Math.round(vh * 0.72)));
  const rawW = Number(size && size.width);
  const rawH = Number(size && size.height);
  const width = Math.max(minW, Math.min(maxW, Number.isFinite(rawW) && rawW > 0 ? rawW : R24_PANEL_DEFAULT_WIDTH));
  const height = Math.max(minH, Math.min(maxH, Number.isFinite(rawH) && rawH > 0 ? rawH : defaultH));
  return { width: Math.round(width), height: Math.round(height) };
}

export function resizePanelRect(startSize, delta, viewport = {}) {
  const start = startSize && typeof startSize === "object" ? startSize : {};
  const d = delta && typeof delta === "object" ? delta : {};
  const width = Math.max(1, (Number(start.width) || R24_PANEL_DEFAULT_WIDTH) + (Number(d.dx) || 0));
  const height = Math.max(1, (Number(start.height) || R24_PANEL_DEFAULT_HEIGHT) + (Number(d.dy) || 0));
  return clampPanelSize({ width, height }, viewport);
}

export function computeResizedPanelRect({ x = 0, y = 0, size = {}, viewport = {} } = {}) {
  const vw = Number(viewport.width || viewport.vw || (typeof window !== "undefined" ? window.innerWidth : 1280)) || 1280;
  const vh = Number(viewport.height || viewport.vh || (typeof window !== "undefined" ? window.innerHeight : 800)) || 800;
  const margin = R24_VIEWPORT_MARGIN;
  const clamped = clampPanelSize(size, { width: vw, height: vh });
  const width = Math.min(clamped.width, Math.max(240, vw - margin * 2));
  const height = Math.min(clamped.height, Math.max(220, vh - margin * 2));
  const preferredLeft = x + 20 - width > margin ? x + 20 - width : x - 8;
  const left = Math.max(margin, Math.min(vw - width - margin, preferredLeft));
  const below = y <= vh * 0.48;
  if (below) {
    const top = Math.max(margin, Math.min(vh - height - margin, y + 48));
    const avail = Math.max(220, vh - top - margin);
    const finalHeight = Math.max(Math.min(R24_PANEL_MIN_HEIGHT, avail), Math.min(height, avail));
    return { left, width, top, height: finalHeight, maxHeight: avail, placement: "below" };
  }
  const bottom = Math.max(margin, vh - y + 48);
  const avail = Math.max(220, vh - bottom - margin);
  const finalHeight = Math.max(Math.min(R24_PANEL_MIN_HEIGHT, avail), Math.min(height, avail));
  return { left, width, bottom, height: finalHeight, maxHeight: avail, placement: "above" };
}

export function loadPanelSize(storage) {
  const vw = typeof window !== "undefined" ? window.innerWidth || 1280 : 1280;
  const vh = typeof window !== "undefined" ? window.innerHeight || 800 : 800;
  const fallback = clampPanelSize(
    { width: R24_PANEL_DEFAULT_WIDTH, height: R24_PANEL_DEFAULT_HEIGHT },
    { width: vw, height: vh }
  );
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return fallback;
    const raw = store.getItem(PANEL_SIZE_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object") {
      return clampPanelSize(parsed, { width: vw, height: vh });
    }
  } catch (e) {}
  return fallback;
}

export function savePanelSize(storage, size) {
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return false;
    const clamped = clampPanelSize(size, {
      width: typeof window !== "undefined" ? window.innerWidth || 1280 : 1280,
      height: typeof window !== "undefined" ? window.innerHeight || 800 : 800,
    });
    store.setItem(PANEL_SIZE_STORAGE_KEY, JSON.stringify(clamped));
    return true;
  } catch (e) {
    return false;
  }
}

// ---------------------------------------------------------------------------
// R28 panel sizing v2: larger, eye-friendly default (~456x680, 420-480 x
// 640-720), viewport adaptive, maximized / independent view, persisted v2.
// Legacy R24 helpers above stay untouched for backwards compatibility.
// ---------------------------------------------------------------------------
export const R28_PANEL_DEFAULT_WIDTH = 456;
export const R28_PANEL_DEFAULT_HEIGHT = 680;
export const R28_PANEL_MIN_WIDTH = 420;
export const R28_PANEL_MIN_HEIGHT = 640;
export const R28_PANEL_MAX_DEFAULT_WIDTH = 480;
export const R28_PANEL_MAX_DEFAULT_HEIGHT = 720;
export const R28_PANEL_STORAGE_KEY = "ag-advisor-panel-size-v2";
export const R28_VIEWPORT_MARGIN = 16;
export const R28_INDEPENDENT_MAX_WIDTH = 1120;
export const R28_INDEPENDENT_MAX_HEIGHT = 860;

function r28Viewport(viewport = {}) {
  const vw = Number(viewport.width || viewport.vw || (typeof window !== "undefined" ? window.innerWidth : 1280)) || 1280;
  const vh = Number(viewport.height || viewport.vh || (typeof window !== "undefined" ? window.innerHeight : 800)) || 800;
  return { vw, vh };
}

export function clampR28PanelSize(size = {}, viewport = {}) {
  const { vw, vh } = r28Viewport(viewport);
  const margin = R28_VIEWPORT_MARGIN;
  const maxW = Math.max(240, vw - margin * 2);
  const maxH = Math.max(220, vh - margin * 2);
  const minW = Math.min(R28_PANEL_MIN_WIDTH, maxW);
  const minH = Math.min(R28_PANEL_MIN_HEIGHT, maxH);
  const rawW = Number(size && size.width);
  const rawH = Number(size && size.height);
  const wantW = Number.isFinite(rawW) && rawW > 0 ? rawW : R28_PANEL_DEFAULT_WIDTH;
  const wantH = Number.isFinite(rawH) && rawH > 0 ? rawH : R28_PANEL_DEFAULT_HEIGHT;
  const width = Math.max(minW, Math.min(maxW, wantW));
  const height = Math.max(minH, Math.min(maxH, wantH));
  return { width: Math.round(width), height: Math.round(height) };
}

export function resizeR28PanelRect(startSize, delta, viewport = {}) {
  const start = startSize && typeof startSize === "object" ? startSize : {};
  const d = delta && typeof delta === "object" ? delta : {};
  const width = Math.max(1, (Number(start.width) || R28_PANEL_DEFAULT_WIDTH) + (Number(d.dx) || 0));
  const height = Math.max(1, (Number(start.height) || R28_PANEL_DEFAULT_HEIGHT) + (Number(d.dy) || 0));
  return clampR28PanelSize({ width, height }, viewport);
}

export function computeR28PanelRect({ x = 0, y = 0, size = {}, viewport = {}, maximized = false } = {}) {
  const { vw, vh } = r28Viewport(viewport);
  const margin = R28_VIEWPORT_MARGIN;
  if (maximized) {
    const width = Math.max(300, Math.min(R28_INDEPENDENT_MAX_WIDTH, vw - margin * 2));
    const height = Math.max(280, Math.min(R28_INDEPENDENT_MAX_HEIGHT, vh - margin * 2));
    return {
      left: Math.round(Math.max(margin, (vw - width) / 2)),
      top: Math.round(Math.max(margin, (vh - height) / 2)),
      width: Math.round(width),
      height: Math.round(height),
      maxHeight: Math.round(height),
      placement: "center",
      maximized: true,
    };
  }
  const clamped = clampR28PanelSize(size, { width: vw, height: vh });
  const width = Math.min(clamped.width, Math.max(240, vw - margin * 2));
  const height = Math.min(clamped.height, Math.max(220, vh - margin * 2));
  const preferredLeft = x + 20 - width > margin ? x + 20 - width : x - 8;
  const left = Math.max(margin, Math.min(vw - width - margin, preferredLeft));
  const below = y <= vh * 0.48;
  if (below) {
    const top = Math.max(margin, Math.min(vh - height - margin, y + 48));
    const avail = Math.max(220, vh - top - margin);
    const finalHeight = Math.max(Math.min(R28_PANEL_MIN_HEIGHT, avail), Math.min(height, avail));
    return { left, width, top, height: finalHeight, maxHeight: avail, placement: "below", maximized: false };
  }
  const bottom = Math.max(margin, vh - y + 48);
  const avail = Math.max(220, vh - bottom - margin);
  const finalHeight = Math.max(Math.min(R28_PANEL_MIN_HEIGHT, avail), Math.min(height, avail));
  return { left, width, bottom, height: finalHeight, maxHeight: avail, placement: "above", maximized: false };
}

export function loadR28PanelSize(storage) {
  const { vw, vh } = r28Viewport({});
  const fallback = clampR28PanelSize(
    { width: R28_PANEL_DEFAULT_WIDTH, height: R28_PANEL_DEFAULT_HEIGHT },
    { width: vw, height: vh }
  );
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return fallback;
    const raw = store.getItem(R28_PANEL_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object") {
      return clampR28PanelSize(parsed, { width: vw, height: vh });
    }
  } catch (e) {}
  return fallback;
}

export function saveR28PanelSize(storage, size) {
  try {
    const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
    if (!store) return false;
    const { vw, vh } = r28Viewport({});
    const clamped = clampR28PanelSize(size, { width: vw, height: vh });
    store.setItem(R28_PANEL_STORAGE_KEY, JSON.stringify(clamped));
    return true;
  } catch (e) {
    return false;
  }
}

export const clampPanelSizeV2 = clampR28PanelSize;
export const resizePanelRectV2 = resizeR28PanelRect;
export const loadPanelSizeV2 = loadR28PanelSize;
export const savePanelSizeV2 = saveR28PanelSize;

// ---------------------------------------------------------------------------
// R32 layout + single deep switch helpers. Existing R28 helpers stay intact.
// ---------------------------------------------------------------------------
export const R32_DEEP_DEFAULT_WIDTH = 480;
export const R32_DEEP_DEFAULT_HEIGHT = 720;
export const R32_DEEP_MIN_WIDTH = 400;
export const R32_DEEP_MIN_HEIGHT = 480;
export const R32_WIDE_BREAKPOINT = 840;
export const R32_INDEPENDENT_MAX_WIDTH = 1120;
export const R32_INDEPENDENT_MAX_HEIGHT = 800;

export function deriveR32LayoutMode({ width = 456, maximized = false, collabMode = "daily" } = {}) {
  if (collabMode !== "deep") return "daily";
  const w = Number(width) || 456;
  if (maximized || w >= R32_WIDE_BREAKPOINT) return "deep_wide";
  return "deep_narrow";
}

export function clampR32PanelSize(size = {}, viewport = {}, { collabMode = "daily" } = {}) {
  const deep = collabMode === "deep";
  const { vw, vh } = r28Viewport(viewport);
  const margin = R28_VIEWPORT_MARGIN;
  const maxW = Math.max(240, vw - margin * 2);
  const maxH = Math.max(220, vh - margin * 2);
  const minW = Math.min(deep ? R32_DEEP_MIN_WIDTH : R28_PANEL_MIN_WIDTH, maxW);
  const minH = Math.min(deep ? R32_DEEP_MIN_HEIGHT : R28_PANEL_MIN_HEIGHT, maxH);
  const rawW = Number(size && size.width);
  const rawH = Number(size && size.height);
  const wantW = Number.isFinite(rawW) && rawW > 0 ? rawW : deep ? R32_DEEP_DEFAULT_WIDTH : R28_PANEL_DEFAULT_WIDTH;
  const wantH = Number.isFinite(rawH) && rawH > 0 ? rawH : deep ? R32_DEEP_DEFAULT_HEIGHT : R28_PANEL_DEFAULT_HEIGHT;
  return {
    width: Math.round(Math.max(minW, Math.min(maxW, wantW))),
    height: Math.round(Math.max(minH, Math.min(maxH, wantH))),
  };
}

export function resizeR32PanelRect(startSize, delta, viewport = {}, { collabMode = "daily" } = {}) {
  const deep = collabMode === "deep";
  const start = startSize && typeof startSize === "object" ? startSize : {};
  const d = delta && typeof delta === "object" ? delta : {};
  const { vw, vh } = r28Viewport(viewport);
  const margin = R28_VIEWPORT_MARGIN;
  const maxW = Math.max(240, vw - margin * 2);
  const maxH = Math.max(220, vh - margin * 2);
  const minW = Math.min(deep ? R32_DEEP_MIN_WIDTH : R28_PANEL_MIN_WIDTH, maxW);
  const minH = Math.min(deep ? R32_DEEP_MIN_HEIGHT : R28_PANEL_MIN_HEIGHT, maxH);
  const baseW = Number(start.width) || (deep ? R32_DEEP_DEFAULT_WIDTH : R28_PANEL_DEFAULT_WIDTH);
  const baseH = Number(start.height) || (deep ? R32_DEEP_DEFAULT_HEIGHT : R28_PANEL_DEFAULT_HEIGHT);
  const width = Math.max(minW, Math.min(maxW, baseW + (Number(d.dx) || 0)));
  const height = Math.max(minH, Math.min(maxH, baseH + (Number(d.dy) || 0)));
  return { width: Math.round(width), height: Math.round(height) };
}

export function computeR32PanelRect({ x = 0, y = 0, size = {}, viewport = {}, maximized = false, collabMode = "daily" } = {}) {
  if (collabMode !== "deep") {
    return computeR28PanelRect({ x, y, size, viewport, maximized });
  }
  const { vw, vh } = r28Viewport(viewport);
  const margin = R28_VIEWPORT_MARGIN;
  if (maximized) {
    const width = Math.max(300, Math.min(R32_INDEPENDENT_MAX_WIDTH, vw - margin * 2));
    const height = Math.max(280, Math.min(R32_INDEPENDENT_MAX_HEIGHT, vh - margin * 2));
    return {
      left: Math.round(Math.max(margin, (vw - width) / 2)),
      top: Math.round(Math.max(margin, (vh - height) / 2)),
      width: Math.round(width),
      height: Math.round(height),
      maxHeight: Math.round(height),
      placement: "center",
      maximized: true,
    };
  }
  const clamped = clampR32PanelSize(size, { width: vw, height: vh }, { collabMode: "deep" });
  const width = Math.min(clamped.width, Math.max(240, vw - margin * 2));
  const height = Math.min(clamped.height, Math.max(220, vh - margin * 2));
  const preferredLeft = x + 20 - width > margin ? x + 20 - width : x - 8;
  const left = Math.max(margin, Math.min(vw - width - margin, preferredLeft));
  const below = y <= vh * 0.48;
  if (below) {
    const top = Math.max(margin, Math.min(vh - height - margin, y + 48));
    const avail = Math.max(220, vh - top - margin);
    const finalHeight = Math.max(Math.min(R32_DEEP_MIN_HEIGHT, avail), Math.min(height, avail));
    return { left, width, top, height: finalHeight, maxHeight: avail, placement: "below", maximized: false };
  }
  const bottom = Math.max(margin, vh - y + 48);
  const avail = Math.max(220, vh - bottom - margin);
  const finalHeight = Math.max(Math.min(R32_DEEP_MIN_HEIGHT, avail), Math.min(height, avail));
  return { left, width, bottom, height: finalHeight, maxHeight: avail, placement: "above", maximized: false };
}

export function planDeepSwitchToggle({
  enabled = false,
  deepLoopEnabled = true,
  loopHasActive = false,
  killSwitchActive = false,
  draftText = "",
  loopRunning = false,
} = {}) {
  if (enabled) {
    if (deepLoopEnabled === false) {
      return {
        action: "blocked",
        mode: "daily",
        toast: "深度合作已在配置中禁用",
      };
    }
    const goal = String(draftText || "").trim();
    if (loopHasActive) {
      return {
        action: "enter_existing",
        mode: "deep",
        command: "set_collab_mode",
        payload: { mode: "deep" },
        openDrawer: true,
        resumed: true,
      };
    }
    if (killSwitchActive) {
      return {
        action: "enter_readonly",
        mode: "deep",
        command: "set_collab_mode",
        payload: { mode: "deep" },
        openDrawer: true,
        toast: "Kill Switch 已激活：仅进入只读工作台",
      };
    }
    if (goal) {
      return {
        action: "auto_start",
        mode: "deep",
        command: "set_collab_mode",
        payload: { mode: "deep", auto_start_if_idle: true, initial_goal: goal.slice(0, 4000) },
        openDrawer: true,
        clearDraft: true,
      };
    }
    return {
      action: "enter_workbench",
      mode: "deep",
      command: "set_collab_mode",
      payload: { mode: "deep" },
      openDrawer: true,
      focusGoalInput: true,
      toast: "已进入深度合作：输入本次任务目标后开始",
    };
  }
  return {
    action: loopRunning || loopHasActive ? "leave_background" : "leave_daily",
    mode: "daily",
    command: "set_collab_mode",
    payload: { mode: "daily" },
    keepLoopRunning: Boolean(loopRunning || loopHasActive),
  };
}
