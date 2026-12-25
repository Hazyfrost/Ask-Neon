import React, { useMemo, useState } from "react";

const PENDING_STATUSES = new Set(["pending", "waiting_user"]);
const DECIDED_STATUSES = new Set(["decided", "auto_recommended_applied"]);

export function isPendingDecision(d) {
  return Boolean(d) && PENDING_STATUSES.has(String(d.status || ""));
}

export function isDecidedDecision(d) {
  return Boolean(d) && DECIDED_STATUSES.has(String(d.status || ""));
}

export function decisionPointsForPhase(decisionPoints, phaseSeq, minSeq = 1) {
  const list = Array.isArray(decisionPoints) ? decisionPoints : [];
  const seq = Number(phaseSeq || 0);
  const first = Number(minSeq || 1);
  return list.filter((d) => {
    if (!d) return false;
    const triggerSeq = Number(d.trigger_phase_seq || 0);
    if (triggerSeq === seq) return true;
    return triggerSeq === 0 && seq === first;
  });
}

export function DecisionBadge({ pendingCount = 0, decidedCount = 0, compact = false }) {
  const pending = Number(pendingCount || 0);
  const decided = Number(decidedCount || 0);
  if (pending <= 0 && decided <= 0) return null;
  if (pending > 0) {
    return (
      <span
        className="r24-chip r24-chip-warn r31-decision-badge"
        data-decision-badge="pending"
        data-decision-count={pending}
        title={`${pending} 个重大决策点待确认`}
      >
        {compact ? `决策 ${pending}` : `决策待确认 ${pending}`}
      </span>
    );
  }
  return (
    <span
      className="r24-chip r24-chip-ok r31-decision-badge"
      data-decision-badge="decided"
      data-decision-count={decided}
      title={`${decided} 个重大决策点已确认`}
    >
      {compact ? `已决 ${decided}` : `已决策 ${decided}`}
    </span>
  );
}

function optionLabel(opt) {
  return String(opt?.label || opt?.title || opt?.option_id || "").trim();
}

function DecisionItem({ decision, busy, onResolve, onAutoRecommend }) {
  const did = String(decision?.decision_id || "");
  const options = Array.isArray(decision?.options) ? decision.options : [];
  const recommended = options.find((o) => Boolean(o?.recommended));
  const recId = String(recommended?.option_id || "");
  const [selected, setSelected] = useState(recId || String(options[0]?.option_id || ""));
  const [rationale, setRationale] = useState("");
  const [autoConfirmArmed, setAutoConfirmArmed] = useState(false);
  const pending = isPendingDecision(decision);
  const chosenId = String(decision?.chosen_option_id || "");
  const chosenOpt = options.find((o) => String(o?.option_id || "") === chosenId);
  const triggerSeq = Number(decision?.trigger_phase_seq || 0);
  const triggerText = triggerSeq > 0 ? `P${triggerSeq} 前` : "批准计划前";

  return (
    <article
      className="r24-phase-card r31-decision-card"
      data-r31-decision-card="true"
      data-decision-id={did}
      data-decision-status={String(decision?.status || "")}
    >
      <div className="r24-phase-summary" style={{ cursor: "default", alignItems: "stretch" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
          <strong className="r24-phase-line1">{String(decision?.title || did || "重大决策点")}</strong>
          <span className="r24-chip r24-chip-warn">{String(decision?.category || "major")}</span>
          <span className="r24-chip">{triggerText}</span>
          <span className={`r24-chip ${pending ? "r24-chip-warn" : "r24-chip-ok"}`}>
            {pending ? "待确认" : "已决策"}
          </span>
        </div>
        {decision?.context ? <span className="r24-phase-line2">背景：{decision.context}</span> : null}
        {decision?.why_now ? <span className="r24-phase-line3">为何现在决定：{decision.why_now}</span> : null}
        {decision?.late_change_cost ? (
          <span className="r24-phase-line3">后期修改代价：{decision.late_change_cost}</span>
        ) : null}
      </div>
      {!pending ? (
        <div className="r24-phase-detail" data-r31-decision-decided="true">
          <div className="r24-phase-line2">
            已选：{optionLabel(chosenOpt) || chosenId || "—"}
            {chosenId ? `（${chosenId}）` : ""}
            {decision?.decided_by ? ` · 由 ${decision.decided_by} 确认` : ""}
          </div>
          {decision?.decision_rationale ? (
            <div className="r24-phase-line3">理由：{decision.decision_rationale}</div>
          ) : null}
        </div>
      ) : (
        <div className="r24-phase-detail r31-decision-options">
          <div role="radiogroup" aria-label={`${did} 选项`} style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            {options.map((opt) => {
              const oid = String(opt?.option_id || "");
              const checked = selected === oid;
              return (
                <label
                  key={oid}
                  className="r31-decision-option"
                  data-decision-option={oid}
                  style={{ display: "flex", gap: 6, alignItems: "flex-start", cursor: "pointer" }}
                >
                  <input
                    type="radio"
                    name={`decision-${did}`}
                    value={oid}
                    checked={checked}
                    onChange={() => {
                      setSelected(oid);
                      setAutoConfirmArmed(false);
                    }}
                  />
                  <span>
                    <strong>{optionLabel(opt)}</strong>
                    {opt?.recommended ? (
                      <span className="r24-chip r24-chip-ok" style={{ marginLeft: 4 }}>推荐</span>
                    ) : null}
                    {opt?.summary || opt?.description ? (
                      <span className="r24-phase-line3"> — {opt.summary || opt.description}</span>
                    ) : null}
                    {opt?.tradeoffs ? (
                      <span className="r24-phase-line3"> · 取舍：{opt.tradeoffs}</span>
                    ) : null}
                  </span>
                </label>
              );
            })}
          </div>
          <textarea
            className="r31-decision-rationale"
            data-r31-decision-rationale="true"
            rows={2}
            placeholder="确认理由（可选，将写入审计记录）"
            value={rationale}
            onChange={(e) => setRationale(e.target.value)}
            style={{ width: "100%", marginTop: 6, resize: "vertical" }}
          />
          <div className="r28-action-row" style={{ marginTop: 6, display: "flex", gap: 6, flexWrap: "wrap" }}>
            <button
              type="button"
              className="r24-btn r28-btn"
              data-r31-resolve="true"
              disabled={Boolean(busy) || !selected}
              title={!selected ? "请先选择一个选项" : "确认后将立即解除该决策点阻塞"}
              onClick={() => {
                if (!selected) return;
                if (typeof onResolve === "function") {
                  onResolve(did, selected, rationale, decision);
                }
              }}
            >
              确认该决策
            </button>
            {recId ? (
              <button
                type="button"
                className={`r24-btn r28-btn ${autoConfirmArmed ? "r24-btn-danger" : ""}`}
                data-r31-auto-recommend="true"
                data-auto-recommend-armed={autoConfirmArmed ? "true" : "false"}
                disabled={Boolean(busy)}
                title="仅本地悬浮窗可授权；首次点击后需再次确认，按推荐项自动执行并写入审计"
                onClick={() => {
                  if (!autoConfirmArmed) {
                    setAutoConfirmArmed(true);
                    return;
                  }
                  setAutoConfirmArmed(false);
                  if (typeof onAutoRecommend === "function") {
                    onAutoRecommend(did, decision);
                  }
                }}
              >
                {autoConfirmArmed
                  ? "再次点击确认：按推荐项自动执行"
                  : `授权按推荐项执行（${optionLabel(recommended) || recId}）`}
              </button>
            ) : null}
          </div>
          <div className="r24-phase-line3" style={{ marginTop: 4 }}>
            决策需你本人确认；Agent 无法代替你自动确认或授权自动执行。
          </div>
        </div>
      )}
    </article>
  );
}

export function LoopDecisionCard({
  decisions = [],
  pendingCount = 0,
  enabled = true,
  busy = false,
  onResolve,
  onAutoRecommend,
  title = "重大决策点",
}) {
  const list = useMemo(() => (Array.isArray(decisions) ? decisions.filter(Boolean) : []), [decisions]);
  const pending = useMemo(() => list.filter(isPendingDecision), [list]);
  const decided = useMemo(() => list.filter(isDecidedDecision), [list]);
  const [showDecided, setShowDecided] = useState(false);
  const effectivePending = Number(pendingCount || 0) || pending.length;
  if (!enabled) return null;
  if (list.length === 0) return null;
  if (pending.length === 0 && effectivePending <= 0) {
    if (decided.length === 0) return null;
    return (
      <details className="r31-decision-summary" data-r31-decision-summary="true">
        <summary className="r24-section-sub">
          重大决策点：已全部确认（{decided.length}）
        </summary>
        <div style={{ display: "flex", flexDirection: "column", gap: 4, marginTop: 4 }}>
          {decided.map((d) => (
            <DecisionItem key={d.decision_id} decision={d} busy={busy} />
          ))}
        </div>
      </details>
    );
  }
  return (
    <section
      className="r31-decision-panel"
      data-r31-decision-panel="true"
      data-decision-pending-count={effectivePending}
      aria-label={title}
    >
      <div className="r24-section-title" style={{ display: "flex", gap: 6, alignItems: "center" }}>
        <span>{title}</span>
        <DecisionBadge pendingCount={effectivePending} decidedCount={0} />
      </div>
      <div className="r24-section-sub">
        以下节点属于后期难以更改的关键走向，需你明确选择后才会继续。
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 4 }}>
        {pending.map((d) => (
          <DecisionItem
            key={`${d.decision_id}-${d.roadmap_version || 0}`}
            decision={d}
            busy={busy}
            onResolve={onResolve}
            onAutoRecommend={onAutoRecommend}
          />
        ))}
      </div>
      {decided.length > 0 ? (
        <div style={{ marginTop: 4 }}>
          <button
            type="button"
            className="r24-link-btn"
            data-r31-toggle-decided="true"
            onClick={() => setShowDecided((v) => !v)}
          >
            {showDecided ? "收起已确认决策" : `查看已确认（${decided.length}）`}
          </button>
          {showDecided ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 4, marginTop: 4 }}>
              {decided.map((d) => (
                <DecisionItem key={`done-${d.decision_id}`} decision={d} busy={busy} />
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

export default LoopDecisionCard;
