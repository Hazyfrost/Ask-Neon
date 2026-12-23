import React from "react";
import { DecisionBadge, decisionPointsForPhase } from "./LoopDecisionCard.jsx";

function toneClass(tone) {
  return `r24-tone-${tone || "default"}`;
}

export function LoopR24StatusBar({
  loopState,
  connectionInfo,
  progressText,
  loopIdShort,
  pending,
  roadmapView,
  onOpenRoadmap,
  onBackFromRoadmap,
  onOpenAdvanced,
  busy,
}) {
  const loopTitle = loopState?.loop_run_id || loopState?.loop?.loop_run_id || "";
  const tone = connectionInfo?.tone || "connecting";
  return (
    <div
      className="r24-status-bar r32-status-bar"
      data-loop-rev="r24"
      data-connection-tone={tone}
      title={connectionInfo?.detail || ""}
    >
      <div className="r32-status-line">
        <span className={`r24-status-dot ${toneClass(tone)}`} aria-hidden="true" />
        <span className="r24-status-title">
          {loopTitle ? `深度任务 ${loopIdShort || loopTitle.slice(0, 14)}` : "深度合作"}
        </span>
        {progressText ? <span className="r24-status-progress">{progressText}</span> : null}
        {pending ? <span className="r24-chip r24-chip-pending">待确认</span> : null}
        {loopState?.writes_paused ? <span className="r24-chip r24-chip-danger">急停中</span> : null}
        {loopState?.release_arm?.armed ? (
          <span className="r24-chip r24-chip-warn">待放行</span>
        ) : null}
        {loopState?.release_arm?.expired ? (
          <span className="r24-chip r24-chip-warn">待放行已过期</span>
        ) : null}
        {busy ? <span className="r24-chip r24-chip-pending">处理中…</span> : null}
        <span className="collab-bar-spacer" />
        <span className={`r24-conn-chip ${toneClass(tone)}`}>{connectionInfo?.label || "连接中"}</span>
        {connectionInfo?.tone !== "online" && connectionInfo?.detail ? (
          <span className="r24-connection-detail" role="status">
            {connectionInfo.detail}
          </span>
        ) : null}
        {connectionInfo?.upgradeHint ? (
          <span className="r24-upgrade-hint" role="status">
            {connectionInfo.upgradeHint}
          </span>
        ) : null}
        <button type="button" className="r24-link-btn" onClick={onOpenAdvanced}>
          更多 / 高级
        </button>
      </div>
    </div>
  );
}

export function LoopR24PrimaryCard({
  action,
  goalInput,
  onGoalInputChange,
  onAction,
  onOpenAdvanced,
  busy,
  connectionOnline,
  suggestedGoal,
  onUseSuggestedGoal,
}) {
  if (!action) return null;
  const tone = action.tone || "default";
  const isWait = action.kind === "wait" || action.kind === "wait_roadmap" || action.kind === "wait_plan_gate" || action.kind === "none";
  const disabled = Boolean(action.disabled || busy || (!connectionOnline && action.kind !== "wait" && !isWait));
  const disabledReason =
    action.disabledReason ||
    action.hint ||
    (busy ? "操作处理中，请稍候" : !connectionOnline ? "Daemon 离线/重连中，操作将在连接恢复后可用" : "当前操作暂不可用");
  return (
    <section className={`r24-primary-card ${toneClass(tone)}`} data-loop-pending-cta="true" data-primary-action={action.kind}>
      <div className="r24-primary-head">
        <span className="r24-primary-kicker">{isWait ? "当前进度" : "需要你确认"}</span>
        <span className={`r24-state-pill ${toneClass(tone)}`}>{action.label}</span>
      </div>
      {action.hint ? <div className="r24-primary-hint">{action.hint}</div> : null}
      {action.requiresInput === "loopGoal" ? (
        <div className="r24-goal-row">
          <input
            type="text"
            className="r24-input"
            placeholder="输入深度合作总目标（启动路线图状态机）"
            value={goalInput || ""}
            onChange={(e) => onGoalInputChange && onGoalInputChange(e.target.value)}
            disabled={busy}
          />
          {suggestedGoal ? (
            <button
              type="button"
              className="r24-link-btn r32-goal-chip"
              disabled={busy}
              onClick={() => onUseSuggestedGoal && onUseSuggestedGoal(suggestedGoal)}
            >
              使用最近一条消息
            </button>
          ) : null}
        </div>
      ) : null}
      <div className="r24-primary-actions">
        {action.kind === "advanced_recovery" ? (
          <button type="button" className="r24-btn r24-btn-primary" onClick={onOpenAdvanced}>
            {action.label}
          </button>
        ) : (
          <button
            type="button"
            className={`r24-btn ${tone === "warn" ? "r24-btn-warn" : tone === "danger" ? "r24-btn-danger" : "r24-btn-primary"}`}
            disabled={disabled || (action.requiresInput === "loopGoal" && !String(goalInput || "").trim())}
            title={disabled ? disabledReason : action.label}
            onClick={() => onAction && onAction(action)}
          >
            {busy ? "处理中…" : action.label}
          </button>
        )}
      </div>
      {disabled && !isWait ? (
        <div className="r24-inline-note" data-r24-disabled-reason="true">
          不可点原因：{disabledReason}
        </div>
      ) : null}
      {!connectionOnline && !isWait ? (
        <div className="r24-inline-note">连接尚未恢复，按钮已暂禁；恢复鉴权后才可执行本地确认。</div>
      ) : null}
    </section>
  );
}

export function LoopR24RoadmapView({
  loopState,
  nodes,
  expandedId,
  onToggleExpand,
  onBack,
  progress,
}) {
  const arm = loopState?.release_arm || null;
  const approved = Boolean(loopState?.roadmap?.approved_by_user) || String(loopState?.roadmap?.status || "").toLowerCase() === "approved";
  const decisionPoints = Array.isArray(loopState?.decision_points) ? loopState.decision_points : [];
  const minPhaseSeq = nodes.length
    ? Math.min(...(nodes.map((n) => Number(n.phase_seq || 0)).filter((v) => v > 0).length ? nodes.map((n) => Number(n.phase_seq || 0)).filter((v) => v > 0) : [1]))
    : 1;
  const allDecisionPending = decisionPoints.filter((d) =>
    ["pending", "waiting_user"].includes(String(d?.status || ""))
  ).length;
  const allDecisionDecided = decisionPoints.filter((d) =>
    ["decided", "auto_recommended_applied"].includes(String(d?.status || ""))
  ).length;
  return (
    <section className="r24-roadmap-view" data-loop-roadmap="true">
      <div className="r24-roadmap-head">
        <div>
          <div className="r24-section-title">方案路线图</div>
          <div className="r24-section-sub">
            算法生成 · 点击任意阶段查看完整信息
          </div>
        </div>
        <div className="r24-roadmap-meta">
          <span className={`r24-chip ${approved ? "r24-chip-ok" : "r24-chip-warn"}`}>
            {approved ? "已批准" : "待批准"}
          </span>
          <DecisionBadge pendingCount={allDecisionPending} decidedCount={allDecisionDecided} compact />
          {progress ? <span className="r24-chip">{progress}</span> : null}
          {arm?.armed ? <span className="r24-chip r24-chip-warn">待放行</span> : null}
        </div>
      </div>
      {nodes.length > 0 ? (
        <div className="r24-stepper" aria-label="阶段索引">
          {nodes.map((n) => (
            <button
              type="button"
              key={`step-${n.phase_id || n.phase_seq}`}
              className={`r24-step ${toneClass(n.state_tone)} ${expandedId === n.phase_id ? "is-active" : ""}`}
              onClick={() => onToggleExpand && onToggleExpand(n.phase_id)}
              title={n.line1}
            >
              <span className="r24-step-seq">P{n.phase_seq}</span>
              <span className="r24-step-label">{n.state_label}</span>
            </button>
          ))}
        </div>
      ) : (
        <div className="r24-empty">路线图尚未生成。请等待 Gemini 提交路线图。</div>
      )}
      <div className="r24-roadmap-list">
        {nodes.map((n) => {
          const expanded = expandedId === n.phase_id;
          const phaseDecisions = decisionPointsForPhase(decisionPoints, n.phase_seq, minPhaseSeq);
          const phasePending = phaseDecisions.filter((d) =>
            ["pending", "waiting_user"].includes(String(d?.status || ""))
          ).length;
          const phaseDecided = phaseDecisions.filter((d) =>
            ["decided", "auto_recommended_applied"].includes(String(d?.status || ""))
          ).length;
          return (
            <article
              key={n.phase_id || `phase-${n.phase_seq}`}
              className={`r24-phase-card ${toneClass(n.state_tone)} ${expanded ? "is-expanded" : ""}`}
              data-phase-id={n.phase_id || ""}
              data-phase-state={n.state}
            >
              <button
                type="button"
                className="r24-phase-summary"
                aria-expanded={expanded}
                onClick={() => onToggleExpand && onToggleExpand(n.phase_id)}
              >
                <span className="r24-phase-line1">{n.line1}</span>
                <span className="r24-phase-line2">{n.line2}</span>
                <span className="r24-phase-line3">{n.line3}</span>
                {n.blocked_by.length > 0 ? (
                  <span className="r24-blocked-row">
                    {n.blocked_by.map((b, idx) => (
                      <span className="r24-chip r24-chip-warn" key={`${b}-${idx}`}>
                        {b}
                      </span>
                    ))}
                  </span>
                ) : null}
                {phaseDecisions.length > 0 ? (
                  <span
                    className="r24-blocked-row"
                    data-roadmap-decision-badge={phasePending > 0 ? "pending" : "decided"}
                    data-phase-seq={n.phase_seq}
                  >
                    <DecisionBadge pendingCount={phasePending} decidedCount={phaseDecided} compact />
                  </span>
                ) : null}
                <span className="r24-phase-expand-hint">{expanded ? "收起完整信息" : "查看完整"}</span>
              </button>
              {expanded ? (
                <div className="r24-phase-detail">
                  <dl className="r24-kv">
                    <div><dt>阶段</dt><dd>P{n.phase_seq} · {n.phase_id || "-"}</dd></div>
                    <div><dt>状态</dt><dd>{n.state_label}（{n.state}）</dd></div>
                    <div><dt>模式 / 风险</dt><dd>{n.mode_hint} / {n.risk_level}</dd></div>
                    <div><dt>允许文件（{n.allowed_files_count}）</dt><dd>{n.allowed_files.length ? n.allowed_files.join("、") : "（未列出）"}</dd></div>
                    <div><dt>验收标准（{n.acceptance_criteria_count}）</dt><dd>{n.acceptance_criteria.length ? n.acceptance_criteria.join("；") : "（未填写）"}</dd></div>
                    <div><dt>依赖</dt><dd>{n.dependencies.length ? n.dependencies.map((d) => d.text).join("；") : "无"}</dd></div>
                    <div><dt>尝试 / 升级</dt><dd>{n.attempt_count} / {n.escalation_count}</dd></div>
                    <div><dt>变更预算</dt><dd>{n.max_changed_lines != null ? `${n.max_changed_lines} 行` : "-"}</dd></div>
                    <div><dt>最近工单</dt><dd>{n.latest_order ? `${n.latest_order.order_id || "-"} · ${n.latest_order.status || "-"}` : "无"}</dd></div>
                    <div><dt>最近报告</dt><dd>{n.latest_report ? `${n.latest_report.report_id || "-"} · ${n.latest_report.status || "-"}` : "无"}</dd></div>
                    <div><dt>最近验收</dt><dd>{n.latest_acceptance ? `${n.latest_acceptance.decision || n.latest_acceptance.status || "-"}` : "无"}</dd></div>
                    {n.notes ? <div><dt>备注</dt><dd>{n.notes}</dd></div> : null}
                    {n.rollback_note ? <div><dt>回滚说明</dt><dd>{n.rollback_note}</dd></div> : null}
                    {phaseDecisions.length > 0 ? (
                      <div>
                        <dt>重大决策点（{phaseDecisions.length}）</dt>
                        <dd>
                          {phaseDecisions
                            .map((d) => {
                              const pending = ["pending", "waiting_user"].includes(String(d?.status || ""));
                              const state = pending
                                ? "待确认"
                                : `已选 ${d?.chosen_label || d?.chosen_option_id || d?.status || "已决策"}`;
                              return `${d?.title || d?.decision_id}（${state}）`;
                            })
                            .join("；")}
                        </dd>
                      </div>
                    ) : null}
                  </dl>
                </div>
              ) : null}
            </article>
          );
        })}
      </div>
      {onBack ? (
        <div className="r24-modal-footer">
          <button type="button" className="r24-btn" onClick={onBack}>
            ← 返回任务
          </button>
        </div>
      ) : null}
    </section>
  );
}

export function LoopR24ConfirmModal({
  step,
  approval,
  acceptance,
  warnAck,
  onWarnAckChange,
  onConfirm,
  onCancel,
  onBack,
  onReject,
  busy,
  error,
}) {
  if (!step || step === "IDLE") return null;
  const isPlan = step === "CONFIRM_PLAN_AND_RELEASE";
  const isDiff = step === "CONFIRM_DIFF_GATE";
  const isAccept = step === "CONFIRM_ACCEPT_PHASE";
  const title = isPlan ? "确认批准并放行" : isDiff ? "确认审阅改动" : "确认验收阶段";
  const needsAck = Boolean(
    (isPlan && approval?.needsHighRiskAck) ||
      (isAccept && acceptance && Array.isArray(acceptance.warnings) && acceptance.warnings.length > 0)
  );
  const confirmDisabled = Boolean(busy || (needsAck && !warnAck));
  const confirmLabel = isPlan
    ? approval?.hasStagedOrder
      ? "确认批准并立即放行"
      : "确认批准并放行"
    : isDiff
    ? "确认审阅改动"
    : "确认验收通过";
  return (
    <div className="r24-modal-backdrop" role="presentation" onMouseDown={(e) => e.target === e.currentTarget && onCancel && onCancel()}>
      <div className="r24-modal" role="dialog" aria-modal="true" aria-label={title} data-confirm-step={step}>
        <div className="r24-modal-head">
          <div className="r24-modal-title">{title}</div>
          <button type="button" className="r24-icon-btn" aria-label="关闭" onClick={onCancel} disabled={busy}>
            ✕
          </button>
        </div>
        <div className="r24-modal-body">
          {isPlan && approval ? (
            <>
              <p className="r24-modal-lead">
                审批与放行已合并为一次本地确认。确认后立即锁定路线图；放行权限仅对当前目标阶段的一次合规工单有效。
              </p>
              <dl className="r24-kv">
                <div><dt>总目标</dt><dd>{approval.goal || "（未填写）"}</dd></div>
                <div><dt>路线图</dt><dd>v{approval.expectedVersion ?? "-"} · {approval.roadmapId || "-"}</dd></div>
                <div><dt>Plan Gate</dt><dd>{approval.planGateVerdict || "未返回"}{approval.planGateReviewState ? `（${approval.planGateReviewState}）` : ""}</dd></div>
                <div><dt>目标阶段</dt><dd>P{approval.phaseSeq ?? "-"} · {approval.phaseTitle || "未命名阶段"}</dd></div>
                <div><dt>状态</dt><dd>{approval.phaseState || "-"}</dd></div>
                <div><dt>允许文件 / 风险</dt><dd>{approval.fileCount} 个文件 · {approval.riskLevel}</dd></div>
                <div><dt>放行方式</dt><dd>{approval.hasStagedOrder ? `立即放行工单 ${approval.stagedOrder?.order_id || "-"}（${approval.stagedOrder?.mode || "A"}）` : "写入一次有效放行令牌（30 分钟）；合规工单提交时自动执行，可在执行前撤销"}</dd></div>
              </dl>
              {approval.allowedFiles.length ? (
                <div className="r24-file-list">
                  {approval.allowedFiles.map((f) => (
                    <span className="r24-file-chip" key={f}>{f}</span>
                  ))}
                </div>
              ) : null}
              {approval.warn || approval.highRisk ? (
                <div className="r24-warning-box">
                  {approval.warn ? <div>Plan Gate 结论为 WARN，请确认已理解上述风险与范围。</div> : null}
                  {approval.highRisk ? <div>目标阶段被标记为高风险或包含高风险文件。</div> : null}
                </div>
              ) : null}
            </>
          ) : null}
          {isDiff && approval ? (
            <>
              <p className="r24-modal-lead">将拉取完整 Diff 并请求 Diff Gate；本步骤不会修改文件、放行工单或验收阶段。</p>
              <dl className="r24-kv">
                <div><dt>目标阶段</dt><dd>P{approval.phaseSeq ?? "-"} · {approval.phaseTitle || "未命名阶段"}</dd></div>
                <div><dt>当前状态</dt><dd>{approval.phaseState || "-"}</dd></div>
                <div><dt>允许文件</dt><dd>{approval.fileCount} 个</dd></div>
                <div><dt>风险</dt><dd>{approval.riskLevel}</dd></div>
              </dl>
            </>
          ) : null}
          {isAccept && acceptance ? (
            <>
              <p className="r24-modal-lead">只验收当前阶段，不会自动开启下一阶段或合并改动。请先核对警告与改动统计。</p>
              <dl className="r24-kv">
                <div><dt>目标阶段</dt><dd>P{acceptance.phaseSeq ?? "-"} · {acceptance.title || "未命名阶段"}</dd></div>
                <div><dt>报告 / 状态</dt><dd>{acceptance.reportId || "-"} · {acceptance.reportStatus || "-"}（第 {acceptance.attemptNo ?? "-"} 次尝试）</dd></div>
                <div><dt>L1 / L2 / L3</dt><dd><span className="r24-light-row"><span className={acceptance.l1Passed === true ? "r24-light-ok" : acceptance.l1Passed === false ? "r24-light-bad" : "r24-light-idle"}>L1 {acceptance.l1Label}</span><span className={acceptance.l2Passed === true ? "r24-light-ok" : acceptance.l2Passed === false ? "r24-light-bad" : "r24-light-idle"}>L2 {acceptance.l2Label}</span><span className={acceptance.l3Passed === true ? "r24-light-ok" : acceptance.l3Passed === false ? "r24-light-bad" : "r24-light-idle"}>L3 {acceptance.l3Label}</span></span></dd></div>
                <div><dt>Diff Gate</dt><dd>{acceptance.diffGateVerdict || (acceptance.diffGateTaskId ? `等待/查看任务 ${acceptance.diffGateTaskId}` : "未返回")}</dd></div>
                <div><dt>Diff 统计</dt><dd>+{acceptance.diffStat.added} / -{acceptance.diffStat.deleted} · {acceptance.diffStat.files} 个文件</dd></div>
                <div><dt>风险</dt><dd>{acceptance.riskLevel}</dd></div>
              </dl>
              {acceptance.warnings.length > 0 ? (
                <div className="r24-warning-box" role="alert">
                  {acceptance.warnings.map((w, idx) => (
                    <div key={`${w}-${idx}`}>⚠ {w}</div>
                  ))}
                </div>
              ) : (
                <div className="r24-ok-box">未发现额外警告。</div>
              )}
              {acceptance.changedFiles.length > 0 ? (
                <details className="r24-subdetails">
                  <summary>查看改动文件（{acceptance.changedFiles.length}）</summary>
                  <ul className="r24-file-detail-list">
                    {acceptance.changedFiles.map((f, idx) => (
                      <li key={`${f.path || "f"}-${idx}`}>
                        {f.path || "-"} {f.status ? `· ${f.status}` : ""} {f.added_lines != null || f.deleted_lines != null ? `(+${f.added_lines || 0}/-${f.deleted_lines || 0})` : ""}
                      </li>
                    ))}
                  </ul>
                </details>
              ) : null}
              {acceptance.acceptanceCriteria.length > 0 ? (
                <details className="r24-subdetails">
                  <summary>验收标准（{acceptance.acceptanceCriteria.length}）</summary>
                  <ul className="r24-file-detail-list">
                    {acceptance.acceptanceCriteria.map((c, idx) => (
                      <li key={idx}>{typeof c === "string" ? c : c?.text || c?.description || JSON.stringify(c)}</li>
                    ))}
                  </ul>
                </details>
              ) : null}
            </>
          ) : null}
          {error ? <div className="r24-error-box" role="alert">{error}</div> : null}
          {needsAck ? (
            <label className="r24-ack-row">
              <input
                type="checkbox"
                checked={Boolean(warnAck)}
                onChange={(e) => onWarnAckChange && onWarnAckChange(e.target.checked)}
                disabled={busy}
              />
              <span>{isPlan ? "我已核对 WARN / 高风险范围，确认批准并放行" : "我已查看以上警告，确认验收通过"}</span>
            </label>
          ) : null}
        </div>
        <div className="r24-modal-footer">
          {onBack ? (
            <button type="button" className="r24-btn" onClick={onBack} disabled={busy}>
              ← 返回上一步
            </button>
          ) : null}
          <span className="r24-modal-footer-spacer" />
          <button type="button" className="r24-btn" onClick={onCancel} disabled={busy}>
            取消
          </button>
          {isAccept ? (
            <button type="button" className="r24-btn r24-btn-danger" onClick={onReject} disabled={busy || !acceptance?.canReject}>
              打回修正
            </button>
          ) : null}
          <button
            type="button"
            className="r24-btn r24-btn-primary"
            onClick={onConfirm}
            disabled={confirmDisabled || (isAccept && !acceptance?.canAccept)}
          >
            {busy ? "处理中…" : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}

export function LoopR24Advanced({ open, onToggle, children, hint }) {
  return (
    <details
      className="r24-advanced"
      open={Boolean(open)}
      onToggle={(e) => onToggle && onToggle(Boolean(e.currentTarget.open))}
    >
      <summary className="r24-advanced-summary">
        <span>更多 / 高级</span>
        <span className="r24-advanced-sub">{hint || "策略、时间线、恢复、封存与旧版界面"}</span>
      </summary>
      <div className="r24-advanced-body" data-r24-advanced-body="true">
        {open ? children : null}
      </div>
    </details>
  );
}
