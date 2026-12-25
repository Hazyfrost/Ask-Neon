import React from "react";

function actionToneClass(tone) {
  if (tone === "primary") return "r24-btn r24-btn-primary";
  if (tone === "warn") return "r24-btn r24-btn-warn";
  if (tone === "danger") return "r24-btn r24-btn-danger";
  return "r24-btn";
}

/**
 * R23 single top pending-action banner.
 * Aggregates all 7 blocking states; disabled buttons always explain why inline
 * and via title tooltip, and actions still require an explicit local click.
 */
export function PendingActionBanner({ pending, busy = false, onAction }) {
  const items = pending && Array.isArray(pending.items) ? pending.items : [];
  const count = Number(pending && pending.count != null ? pending.count : items.length) || 0;
  if (!items.length) return null;
  return (
    <section
      className="r23-pending-banner"
      data-r23-pending-banner="true"
      data-pending-count={count}
      aria-label="待确认操作"
      role="region"
    >
      <div className="r23-pending-banner-head">
        <div className="r23-pending-banner-title">
          待确认操作 <span data-r23-pending-count="true">{count}</span> 项
        </div>
        <div className="r23-pending-banner-hint">
          仅在本地显式点击后执行；Agent 无法代你确认本地阀门
        </div>
      </div>
      <div className="r23-pending-banner-list">
        {items.map((item) => {
          const actions = Array.isArray(item.actions) ? item.actions : [];
          const disabledHints = actions
            .filter((act) => act && act.disabled && act.disabledReason)
            .map((act) => act.disabledReason);
          const hintList = Array.from(
            new Set([...(item.disabledReason ? [item.disabledReason] : []), ...disabledHints])
          );
          return (
            <div
              className="r23-pending-item"
              key={item.key || item.code}
              data-pending-code={item.code || ""}
              data-pending-item={item.key || item.code || ""}
            >
              <div className="r23-pending-item-main">
                <div className="r23-pending-item-title">
                  <span className="r23-pending-code">{item.code || "PENDING"}</span>
                  <span>{item.title}</span>
                </div>
                {item.detail ? (
                  <div className="r23-pending-item-detail">{item.detail}</div>
                ) : null}
                {item.nextStep ? (
                  <div className="r23-pending-item-next">下一步：{item.nextStep}</div>
                ) : null}
              </div>
              <div className="r23-pending-item-actions">
                {actions.map((act, idx) => {
                  const isDisabled = Boolean(act.disabled || busy);
                  const reason =
                    act.disabledReason || (busy ? "操作处理中，请稍候" : "当前操作不可用");
                  return (
                    <button
                      key={`${item.key || item.code}-${act.key || act.label || idx}`}
                      type="button"
                      className={actionToneClass(act.tone)}
                      data-r23-pending-action={act.command || act.kind || act.label || "action"}
                      data-r23-action-key={act.key || ""}
                      disabled={isDisabled}
                      title={isDisabled ? `${reason} · 下一步：${item.nextStep || "请按提示处理"}` : act.requiresConfirm ? "需要本地显式确认" : act.label}
                      onClick={() => onAction && onAction(act, item)}
                    >
                      {act.label}
                    </button>
                  );
                })}
              </div>
              {hintList.length > 0 ? (
                <div className="r23-pending-disabled-hints" data-r23-disabled-reason="true">
                  {hintList.map((hint, idx) => (
                    <div className="r23-pending-disabled-reason" key={`${hint}-${idx}`}>
                      不可点原因：{hint}
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}

export default PendingActionBanner;
