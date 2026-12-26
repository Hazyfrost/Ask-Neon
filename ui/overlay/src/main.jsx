import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  USE_CUSTOM_SELECT,
  ORB_DRAG_THRESHOLD_PX,
  nextOptionIndex,
  computeSelectPlacement,
  clampOrbToViewport,
  computeOrbToastPlacement,
  blockedQueueNoticeKey,
  canAutoCollapsePanel,
  classifyOverlayPointerDown,
  clampMenuPosition,
  buildLoopM2ViewModel,
  LOOP_EVENT_FILTER_TYPES,
  buildLoopM3ViewModel,
  buildLoopTimelineQuery,
  ORB_PULSE_MS,
  computeOrbCommState,
  formatUnreadBadge,
  loadUnreadCount,
  saveUnreadCount,
  orbAriaLabel,
} from "./overlay_logic.mjs";
import {
  normalizeWorkspaceInfo,
  workspaceErrorToast,
  workspaceSuccessToast,
} from "./workspace_whitelist.mjs";
import {
  buildOverlayAuthBinding,
  formatQueueNotice,
  nextQueueNotice,
  shouldAcceptOverlayMessage,
} from "./session_isolation.mjs";
import {
  formatMessageTimestamp,
  parseMarkdownBlocks,
  parseInlineTokens,
} from "./markdown.mjs";
import designTokensCss from "../../shared/design_tokens.css";
import { CLIENT_BUNDLE_VERSION, UI_REV_STORAGE_KEY } from "./bundle_version.mjs";
import {
  buildLeadConfirmCard,
  deriveLeadControlButtons,
  formatMemoryIndexView,
  formatMemoryDocList,
  buildMemoryReadView,
  formatLeadReceipt,
} from "./r43_r44_logic.mjs";
import {
  desktopApprovalFromEvent,
  mergeDesktopApproval,
  resolveDesktopApproval,
  updateDesktopApprovalAfterDecision,
  mergeDesktopBinding,
  buildApprovalCard,
  buildDesktopDecisionPayload,
} from "./r45_r46_logic.mjs";

const R44_CONTROL_ACTIONS = ["lead_pause", "lead_resume", "lead_takeover", "lead_handback", "lead_stop"];
import {
  buildRoadmapNodes,
  derivePrimaryLoopAction,
  collectPendingActions,
  formatForkSnapshotSixFields,
  canEnterConfirmStep,
  buildApprovalSummary,
  buildAcceptanceSummary,
  describeConnectionState,
  nextReconnectDelay,
  clampPanelSize,
  resizePanelRect,
  computeResizedPanelRect,
  loadPanelSize,
  savePanelSize,
  clampR28PanelSize,
  resizeR28PanelRect,
  computeR28PanelRect,
  loadR28PanelSize,
  saveR28PanelSize,
  computeR32PanelRect,
  resizeR32PanelRect,
  deriveR32LayoutMode,
  normalizeCollabMode,
  planCollabModeSelect,
  planDeepSwitchToggle,
  R32_DEEP_DEFAULT_WIDTH,
  R32_DEEP_DEFAULT_HEIGHT,
} from "./loop/loop_view_model.mjs";
import {
  LOOP_ACTION_TIMEOUT_MS,
  isReadOnlyLoopAction,
  createClientActionId,
  createPendingActionEntry,
  normalizeLoopAckFeedback,
  appendLoopActionHistory,
  shouldAcceptStateRev,
  nextLoopStateRev,
  makeTimeoutFeedback,
  summarizeLoopNotification,
  loadLoopActionHistory,
  saveLoopActionHistory,
} from "./loop/action_feedback.mjs";
import {
  LoopR24StatusBar,
  LoopR24PrimaryCard,
  LoopR24RoadmapView,
  LoopR24ConfirmModal,
  LoopR24Advanced,
} from "./loop/LoopR24.jsx";
import { LoopDecisionCard } from "./loop/LoopDecisionCard.jsx";
import { PendingActionBanner } from "./loop/PendingActionBanner.jsx";
import {
  LoopR28FeedbackBar,
  LoopR27AutonomyPanel,
  LoopR29PlanGraphPanel,
  LoopR30PlanReviewSection,
} from "./loop/LoopR27R30.jsx";

const BASE =
  (typeof window !== "undefined" && window.__AG_ADVISOR_BASE_URL__) ||
  "http://127.0.0.1:28799";

const CSS = `
:host { all: initial; }
* { box-sizing: border-box; }
.ag-root {
  color-scheme: dark;
  --ag-radius-panel: 14px;
  --ag-radius-card: 10px;
  --ag-radius-pill: 999px;
  --ag-panel-bg: rgba(18, 21, 28, 0.72);
  --ag-panel-solid: #12151c;
  --ag-bubble-gemini-bg: rgba(26, 31, 43, 0.70);
  --ag-bubble-gemini-solid: #1a1f2b;
  --ag-bubble-user-bg: rgba(29, 53, 87, 0.72);
  --ag-bubble-user-solid: #1d3557;
  --ag-bubble-ag-bg: rgba(31, 41, 58, 0.74);
  --ag-bubble-ag-solid: #1f293b;
  --ag-bubble-thinking-bg: rgba(22, 26, 40, 0.58);
  --ag-bubble-thinking-solid: #181d2c;
  --ag-bubble-system-bg: rgba(24, 28, 38, 0.52);
  --ag-bubble-system-solid: #1a1f2b;
  --ag-bubble-shadow-bg: rgba(52, 42, 20, 0.62);
  --ag-bubble-shadow-solid: #2a2114;
  --ag-action-bg: rgba(46, 34, 12, 0.74);
  --ag-action-solid: #2e220c;
  --ag-action-border: rgba(251, 191, 36, 0.44);
  --ag-input-bg: rgba(14, 17, 23, 0.65);
  --ag-input-solid: #0e1117;
  --ag-control-bg: rgba(15, 18, 25, 0.45);
  --ag-control-solid: #161b26;
  --ag-menu-bg: #141925;
  --ag-border: rgba(255, 255, 255, 0.12);
  --ag-border-strong: rgba(255, 255, 255, 0.22);
  --ag-shadow: 0 10px 28px rgba(0, 0, 0, 0.30);
  --ag-shadow-solid: 0 16px 42px rgba(0, 0, 0, 0.55);
  --ag-text-primary: #f1f5f9;
  --ag-text-secondary: #a3b0c2;
  --ag-text-muted: #7c8aa0;
  --ag-accent: #3b82f6;
  --ag-accent-hover: #2563eb;
  --ag-ok: #10b981;
  --ag-warn: #f59e0b;
  --ag-danger: #ef4444;
  --ag-thinking: #8b5cf6;
  position: fixed; inset: 0; pointer-events: none; z-index: 99999;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  color: var(--ag-text-primary); font-size: 13px; line-height: 1.5;
}
.ag-root[data-theme="light"] {
  color-scheme: light;
  --ag-panel-bg: rgba(248, 250, 252, 0.72);
  --ag-panel-solid: #ffffff;
  --ag-bubble-gemini-bg: rgba(241, 245, 249, 0.82);
  --ag-bubble-gemini-solid: #f1f5f9;
  --ag-bubble-user-bg: rgba(219, 234, 254, 0.85);
  --ag-bubble-user-solid: #dbeafe;
  --ag-bubble-ag-bg: rgba(254, 243, 199, 0.80);
  --ag-bubble-ag-solid: #fef3c7;
  --ag-bubble-thinking-bg: rgba(245, 243, 255, 0.70);
  --ag-bubble-thinking-solid: #f5f3ff;
  --ag-bubble-system-bg: rgba(241, 245, 249, 0.70);
  --ag-bubble-system-solid: #f8fafc;
  --ag-bubble-shadow-bg: rgba(254, 249, 195, 0.75);
  --ag-bubble-shadow-solid: #fef9c3;
  --ag-action-bg: rgba(254, 243, 199, 0.85);
  --ag-action-solid: #fffbeb;
  --ag-action-border: rgba(217, 119, 6, 0.40);
  --ag-input-bg: rgba(255, 255, 255, 0.80);
  --ag-input-solid: #ffffff;
  --ag-control-bg: rgba(248, 250, 252, 0.78);
  --ag-control-solid: #f8fafc;
  --ag-menu-bg: #ffffff;
  --ag-border: rgba(15, 23, 42, 0.12);
  --ag-border-strong: rgba(15, 23, 42, 0.22);
  --ag-shadow: 0 10px 28px rgba(15, 23, 42, 0.14);
  --ag-shadow-solid: 0 16px 42px rgba(15, 23, 42, 0.22);
  --ag-text-primary: #0f172a;
  --ag-text-secondary: #475569;
  --ag-text-muted: #64748b;
  --ag-accent: #2563eb;
  --ag-accent-hover: #1d4ed8;
  --ag-ok: #059669;
  --ag-warn: #d97706;
  --ag-danger: #dc2626;
  --ag-thinking: #7c3aed;
}
.orb {
  position: fixed; left: 0; top: 0; width: 42px; height: 42px; border-radius: 50%;
  transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0);
  will-change: transform;
  pointer-events: auto; cursor: grab; user-select: none; touch-action: none;
  background: radial-gradient(circle at 30% 25%, rgba(82, 96, 146, 0.96), rgba(18, 22, 38, 0.96));
  border: 1px solid rgba(255,255,255,0.24);
  box-shadow: 0 6px 22px rgba(0,0,0,0.38), 0 0 0 1px rgba(255,255,255,0.06) inset;
  display: flex; align-items: center; justify-content: center;
  transition: transform 140ms cubic-bezier(0.2, 0, 0, 1), opacity 140ms cubic-bezier(0.2, 0, 0, 1);
}
.orb:hover { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) scale(1.04); box-shadow: 0 8px 26px rgba(0,0,0,0.45), 0 0 14px rgba(96,165,250,0.35); }
.orb.dragging, .orb.orb-dragging { will-change: transform; transition: none; user-select: none; cursor: grabbing; }
.orb.collapsed { width: 22px; height: 22px; opacity: 0.86; }
.orb-label { font-size: 10px; font-weight: 700; letter-spacing: .3px; color: rgba(255,255,255,0.9); pointer-events: none; }
.orb-dot {
  position: absolute; right: -1px; bottom: -1px; width: 12px; height: 12px; border-radius: 50%;
  border: 2px solid rgba(12,15,24,0.92); background: #94a3b8;
}
.orb-state-idle .orb-dot { background: #94a3b8; }
.orb-state-pending .orb-dot { background: #22d3ee; animation: agPulse 1.5s infinite; }
.orb-state-reading .orb-dot { background: #60a5fa; box-shadow: 0 0 0 2px rgba(96,165,250,0.35); animation: agPulse .9s infinite; }
.orb-state-blocked .orb-dot { background: #f59e0b; animation: agPulse 1.1s infinite; }
.orb-state-offline .orb-dot { background: #ef4444; }
.orb-state-reading::after {
  content: ""; position: absolute; inset: -4px; border-radius: 50%;
  border: 2px solid transparent; border-top-color: rgba(96,165,250,0.85);
  animation: agSpin 1s linear infinite; pointer-events: none;
}
.orb-badge {
  position: absolute; top: -5px; right: -6px; min-width: 17px; height: 17px; padding: 0 4px;
  border-radius: 9px; background: #ef4444; color: #fff; font-size: 10px; line-height: 17px;
  text-align: center; font-weight: 700; pointer-events: none;
}
.orb-badge.orb-unread-dot { top: -2px; right: -2px; min-width: 10px; height: 10px; padding: 0; line-height: 10px; border: 1px solid rgba(255,255,255,0.85); box-shadow: 0 0 0 1px rgba(239,68,68,0.4); }
.orb-badge.orb-unread-dot.has-count { min-width: 17px; height: 17px; padding: 0 4px; line-height: 15px; }
.orb[data-comm="communicating"]::before { content: ""; position: absolute; inset: -5px; border-radius: 50%; border: 2px solid rgba(96,165,250,0.55); animation: agCommBreathe 2.2s ease-in-out infinite; pointer-events: none; }
.orb[data-comm="offline"] { border-color: rgba(248,113,113,0.65); }
.orb.orb-pulse { animation: agOrbShakeFlash 1000ms linear both; }
.orb.dragging.orb-pulse, .orb.orb-dragging.orb-pulse { animation: agOrbFlashOnly 1000ms ease-out both; }
.orb.orb-fallback { left: auto; top: auto; right: 18px; bottom: 18px; transform: none; pointer-events: auto; cursor: pointer; }
@keyframes agCommBreathe { 0%, 100% { opacity: 0.25; transform: scale(0.96); } 50% { opacity: 0.9; transform: scale(1.06); } }
@keyframes agOrbShakeFlash {
  0% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(0) rotate(0); filter: brightness(1); box-shadow: 0 6px 22px rgba(0,0,0,0.38), 0 0 0 1px rgba(255,255,255,0.06) inset; }
  12% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(-3px) rotate(-7deg); filter: brightness(1.45); }
  25% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(3px) rotate(7deg); }
  37% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(-2px) rotate(-5deg); }
  50% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(2px) rotate(5deg); filter: brightness(1.3); box-shadow: 0 0 0 10px rgba(248,113,113,0.25), 0 0 26px rgba(248,113,113,0.75); }
  65% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(-1px) rotate(-2deg); }
  80% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(1px) rotate(2deg); filter: brightness(1.15); }
  100% { transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) translateX(0) rotate(0); filter: brightness(1); box-shadow: 0 6px 22px rgba(0,0,0,0.38), 0 0 0 1px rgba(255,255,255,0.06) inset; }
}
@keyframes agOrbFlashOnly {
  0% { filter: brightness(1); box-shadow: 0 6px 22px rgba(0,0,0,0.38), 0 0 0 1px rgba(255,255,255,0.06) inset; }
  50% { filter: brightness(1.45); box-shadow: 0 0 0 10px rgba(248,113,113,0.25), 0 0 26px rgba(248,113,113,0.75); }
  100% { filter: brightness(1); box-shadow: 0 6px 22px rgba(0,0,0,0.38), 0 0 0 1px rgba(255,255,255,0.06) inset; }
}
.edge-tab {
  position: fixed; right: 0; top: 42%; width: 12px; height: 46px; border-radius: 8px 0 0 8px;
  pointer-events: auto; cursor: pointer; background: rgba(56,70,120,0.72);
  border: 1px solid rgba(255,255,255,0.18); border-right: none;
}
.panel {
  position: fixed; width: 396px; max-width: calc(100vw - 20px);
  max-height: min(78vh, 680px); display: flex; flex-direction: column;
  background-color: var(--ag-panel-bg);
  border: 1px solid var(--ag-border); border-radius: var(--ag-radius-panel);
  box-shadow: var(--ag-shadow); color: var(--ag-text-primary);
  overflow: hidden; pointer-events: auto; user-select: none;
  transition: transform 150ms cubic-bezier(0.2, 0, 0, 1), opacity 150ms cubic-bezier(0.2, 0, 0, 1);
}
.panel:hover, .panel:focus-within, .panel.is-active, .panel.is-pinned, .panel.has-pending-action {
  --ag-panel-bg: var(--ag-panel-solid);
  --ag-bubble-gemini-bg: var(--ag-bubble-gemini-solid);
  --ag-bubble-user-bg: var(--ag-bubble-user-solid);
  --ag-bubble-ag-bg: var(--ag-bubble-ag-solid);
  --ag-bubble-thinking-bg: var(--ag-bubble-thinking-solid);
  --ag-bubble-system-bg: var(--ag-bubble-system-solid);
  --ag-bubble-shadow-bg: var(--ag-bubble-shadow-solid);
  --ag-action-bg: var(--ag-action-solid);
  --ag-action-border: rgba(251, 191, 36, 0.55);
  --ag-input-bg: var(--ag-input-solid);
  --ag-control-bg: var(--ag-control-solid);
  --ag-border: rgba(255, 255, 255, 0.18);
  --ag-border-strong: rgba(255, 255, 255, 0.30);
  --ag-shadow: var(--ag-shadow-solid);
}
.panel-header {
  position: relative;
  height: 38px; padding: 0 8px 0 12px; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  border-bottom: 1px solid var(--ag-border); background: var(--ag-control-bg); flex-shrink: 0;
  transition: transform 160ms cubic-bezier(0.2, 0, 0, 1), opacity 160ms cubic-bezier(0.2, 0, 0, 1);
}
.panel-brand { display: flex; align-items: center; gap: 7px; min-width: 0; }
.panel-lamp { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: #94a3b8; }
.panel-lamp.lamp-offline { background: var(--ag-danger); }
.panel-lamp.lamp-blocked { background: var(--ag-warn); animation: agPulse 1.1s infinite; }
.panel-lamp.lamp-gemini_reading { background: #60a5fa; box-shadow: 0 0 0 3px rgba(96,165,250,0.24); animation: agPulse .9s infinite; }
.panel-lamp.lamp-pending_review { background: #22d3ee; animation: agPulse 1.5s infinite; }
.panel-title { font-size: 12.5px; font-weight: 700; letter-spacing: .3px; color: var(--ag-text-primary); }
.panel-status { font-size: 11px; color: var(--ag-text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.panel-header-actions { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
.panel-chip { font-size: 10px; font-weight: 600; padding: 2px 7px; border-radius: var(--ag-radius-pill); border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; }
.panel-chip.chip-auto { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.14); }
.panel-chip.chip-safe_auto { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.14); }
.panel-chip.chip-full_auto { color: #86efac; border-color: rgba(34,197,94,0.40); background: rgba(34,197,94,0.16); }
.panel-chip.chip-off { color: #cbd5e1; border-color: rgba(148,163,184,0.35); background: rgba(148,163,184,0.14); }
.panel-chip.chip-key_only { color: #bfdbfe; border-color: rgba(96,165,250,0.35); background: rgba(96,165,250,0.14); }
.panel-chip.chip-paused { color: #fde68a; border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.14); }
button.panel-chip { font-family: inherit; cursor: pointer; line-height: 1.4; }
button.panel-chip:focus-visible { outline: 2px solid rgba(96,165,250,0.65); outline-offset: 1px; }
.kill-switch-btn { font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: var(--ag-radius-pill); border: 1px solid rgba(248,113,113,0.45); background: rgba(248,113,113,0.14); color: #fca5a5; cursor: pointer; white-space: nowrap; font-family: inherit; }
.kill-switch-btn:hover { background: rgba(248,113,113,0.24); }
.kill-switch-btn.is-paused { background: rgba(239,68,68,0.88); color: #fff; border-color: rgba(239,68,68,0.95); box-shadow: 0 0 0 2px rgba(248,113,113,0.25); }
.kill-switch-btn:focus-visible { outline: 2px solid rgba(248,113,113,0.7); outline-offset: 1px; }
.handoff-state-chip { font-size: 10px; font-weight: 600; padding: 2px 6px; border-radius: var(--ag-radius-pill); border: 1px solid rgba(148,163,184,0.3); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; }
.handoff-state-chip.state-submitted, .handoff-state-chip.state-gemini_reading, .handoff-state-chip.state-delivered_to_ag { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.14); }
.handoff-state-chip.state-needs_manual, .handoff-state-chip.state-blocked_by_kill_switch { color: #fde68a; border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.14); }
.panel-close, .panel-pin-btn { width: 24px; height: 24px; border-radius: 7px; border: none; background: transparent; color: var(--ag-text-secondary); font-size: 14px; line-height: 1; cursor: pointer; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
.panel-close:hover, .panel-pin-btn:hover { background: rgba(255,255,255,0.10); color: var(--ag-text-primary); }
.panel-pin-btn.is-pinned { color: var(--ag-accent); background: rgba(59,130,246,0.18); box-shadow: 0 0 0 1px rgba(59,130,246,0.35) inset; }
.web-window-btn { font-size: 11px; font-weight: 600; padding: 3px 8px; border-radius: var(--ag-radius-pill); border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; cursor: pointer; flex-shrink: 0; }
.web-window-btn:hover { background: rgba(255,255,255,0.10); color: var(--ag-text-primary); }
.proxy-status { display: flex; flex-direction: column; gap: 4px; padding: 6px 10px; border-bottom: 1px solid var(--ag-border); background: rgba(15,23,42,0.55); }
.proxy-status-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.proxy-status-text { font-size: 11px; line-height: 1.35; color: var(--ag-text-secondary); }
.proxy-status-btn { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: var(--ag-radius-pill); border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; cursor: pointer; flex-shrink: 0; }
.proxy-status-btn:hover { background: rgba(255,255,255,0.10); color: var(--ag-text-primary); }
.bubble-stream {
  display: flex; flex-direction: column; gap: 10px; overflow-y: auto;
  max-height: min(48vh, 400px); padding: 12px; flex: 1 1 auto; min-height: 56px;
  scrollbar-width: thin; scrollbar-color: rgba(255,255,255,0.25) transparent;
}
.bubble-stream::-webkit-scrollbar { width: 6px; }
.bubble-stream::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.22); border-radius: 3px; }
.bubble {
  position: relative; border-radius: var(--ag-radius-card); padding: 9px 11px; font-size: 13px; line-height: 1.55;
  border: 1px solid var(--ag-border); background-color: var(--ag-bubble-gemini-bg);
  box-shadow: 0 2px 10px rgba(0,0,0,0.16);
  transition: transform 140ms cubic-bezier(0.2, 0, 0, 1), opacity 140ms cubic-bezier(0.2, 0, 0, 1);
}
.bubble.role-ag { background-color: var(--ag-bubble-ag-bg); border-left: 3px solid var(--ag-warn); align-self: flex-start; max-width: 94%; border-radius: 4px 10px 10px 10px; }
.bubble.role-user { background-color: var(--ag-bubble-user-bg); border-left: none; border-color: rgba(96,165,250,0.22); align-self: flex-end; max-width: 86%; border-radius: 10px 10px 3px 10px; }
.bubble.role-gemini { background-color: var(--ag-bubble-gemini-bg); border-left: 3px solid var(--ag-accent); align-self: stretch; max-width: 100%; border-radius: 4px 10px 10px 10px; }
.bubble.role-gemini.kind-thinking { background-color: var(--ag-bubble-thinking-bg); border-style: dashed; border-color: rgba(139,92,246,0.35); border-left: 3px dashed var(--ag-thinking); color: var(--ag-text-secondary); font-size: 12px; }
.bubble.role-gemini.kind-thinking.is-collapsed { align-self: flex-start; padding: 4px 10px; border-radius: 999px; max-width: 100%; }
.bubble.role-gemini.kind-verdict { border-left-color: var(--ag-warn); }
.bubble.role-gemini.kind-shadow_hint { background-color: var(--ag-bubble-shadow-bg); border-style: dotted; border-color: rgba(245,158,11,0.35); border-left: 3px dotted var(--ag-warn); color: #fde68a; }
.bubble.role-system { background-color: var(--ag-bubble-system-bg); border-color: transparent; border-radius: var(--ag-radius-pill); color: var(--ag-text-secondary); font-size: 11px; align-self: center; max-width: 94%; text-align: center; padding: 4px 10px; }
.bubble.role-system.kind-error { background-color: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.35); color: #fecaca; }
.bubble.streaming::after { content: " ▍"; opacity: .7; animation: agBlink 1s steps(2) infinite; }
.bubble-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 3px; font-size: 10px; color: var(--ag-text-secondary); }
.bubble-tag { font-weight: 700; text-transform: uppercase; letter-spacing: .4px; }
.bubble-head-actions { display: flex; align-items: center; gap: 6px; }
.bubble-toggle, .audit-toggle, .bubble-copy-btn {
  border: none; background: rgba(148,163,184,0.16); color: var(--ag-text-secondary); font-size: 10px;
  border-radius: 6px; padding: 1px 6px; cursor: pointer;
}
.bubble-toggle:hover, .audit-toggle:hover, .bubble-copy-btn:hover { background: rgba(148,163,184,0.28); color: var(--ag-text-primary); }
.bubble-copy-btn { opacity: 0; transition: opacity 120ms ease, transform 120ms ease; }
.bubble:hover .bubble-copy-btn, .bubble:focus-within .bubble-copy-btn, .bubble-copy-btn:focus-visible { opacity: 1; }
@media (hover: none) { .bubble-copy-btn { opacity: .8; } }
.thinking-capsule {
  border: 1px dashed rgba(139,92,246,0.45); background: rgba(139,92,246,0.10); color: #c4b5fd;
  font-size: 11px; border-radius: var(--ag-radius-pill); padding: 2px 9px; cursor: pointer;
}
.thinking-capsule:hover { background: rgba(139,92,246,0.22); color: var(--ag-text-primary); }
.bubble-text { white-space: pre-wrap; word-break: break-word; user-select: text !important; -webkit-user-select: text !important; }
.bubble-text.clamped { max-height: 132px; overflow: hidden; -webkit-mask-image: linear-gradient(180deg, #000 62%, transparent); mask-image: linear-gradient(180deg, #000 62%, transparent); }
.bubble-code {
  margin: 6px 0 2px; padding: 7px 9px; border-radius: 7px; background: rgba(0,0,0,0.28); border: 1px solid var(--ag-border);
  font-family: Consolas, "SFMono-Regular", Menlo, monospace; font-size: 11.5px; line-height: 1.5;
  overflow-x: auto; white-space: pre; user-select: text !important; -webkit-user-select: text !important;
}
.bubble-text code { font-family: Consolas, "SFMono-Regular", Menlo, monospace; font-size: 0.92em; background: rgba(148,163,184,0.16); padding: 1px 4px; border-radius: 4px; }
.audit-list { margin-top: 5px; padding-top: 5px; border-top: 1px solid var(--ag-border); font-size: 11px; color: var(--ag-text-secondary); display: flex; flex-direction: column; gap: 2px; }
.audit-item { display: flex; justify-content: space-between; gap: 8px; }
.action-card {
  margin: 0 10px 8px; border-radius: var(--ag-radius-card); padding: 9px 11px;
  background: var(--ag-action-bg); border: 1px solid var(--ag-action-border);
  box-shadow: 0 4px 18px rgba(0,0,0,0.22); flex-shrink: 0; user-select: text;
  transition: transform 140ms cubic-bezier(0.2, 0, 0, 1), opacity 140ms cubic-bezier(0.2, 0, 0, 1);
}
.action-title { font-size: 12.5px; font-weight: 600; margin-bottom: 7px; color: #fef3c7; }
.action-detail { font-size: 11px; color: #fde68a; opacity: .92; margin-bottom: 7px; white-space: pre-wrap; word-break: break-word; max-height: 132px; overflow-y: auto; }
.action-options { display: flex; flex-wrap: wrap; gap: 6px; }
.action-btn {
  border: 1px solid rgba(255,255,255,0.18); background: rgba(148,163,184,0.16); color: var(--ag-text-primary);
  border-radius: 8px; padding: 5px 10px; font-size: 12px; cursor: pointer;
}
.action-btn:hover { background: rgba(148,163,184,0.28); }
.grant-bar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px; padding: 5px 10px;
  border-top: 1px solid var(--ag-border); background: rgba(59,130,246,0.08); flex-shrink: 0;
  max-height: 68px; overflow-y: auto;
}
.grant-chip {
  display: inline-flex; align-items: center; gap: 6px; max-width: 100%; padding: 2px 4px 2px 8px;
  border-radius: var(--ag-radius-pill); border: 1px solid rgba(96,165,250,0.35);
  background: rgba(59,130,246,0.14); color: #bfdbfe; font-size: 10.5px;
}
.grant-chip-label { max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.grant-chip-meta { color: var(--ag-text-secondary); white-space: nowrap; font-size: 10px; }
.grant-revoke-btn {
  border: 1px solid rgba(248,113,113,0.40); background: rgba(239,68,68,0.14); color: #fecaca;
  border-radius: var(--ag-radius-pill); padding: 1px 7px; font-size: 10px; cursor: pointer;
}
.grant-revoke-btn:hover { background: rgba(239,68,68,0.26); color: #fff; }
.ui-bar {
  position: relative; z-index: 4;
  display: flex; align-items: center; flex-wrap: nowrap; gap: 8px; padding: 0 10px; min-height: 30px; height: 30px; overflow: visible;
  border-top: 1px solid var(--ag-border); background: var(--ag-control-bg); flex-shrink: 0;
  font-size: 11px; color: var(--ag-text-secondary);
  transition: transform 150ms ease, opacity 150ms ease;
}
.ui-label { font-size: 10px; text-transform: uppercase; letter-spacing: .4px; color: var(--ag-text-muted); white-space: nowrap; flex-shrink: 0; }
.ui-field { display: flex; align-items: center; gap: 4px; color: var(--ag-text-secondary); white-space: nowrap; flex-shrink: 0; }
.ui-select {
  max-width: 86px; background: rgba(148,163,184,0.12); color: var(--ag-text-primary);
  border: 1px solid var(--ag-border); border-radius: 7px; padding: 2px 5px; font-size: 11px; outline: none;
  color-scheme: dark;
}
.ag-root[data-theme="light"] .ui-select { color-scheme: light; }
.ui-select:focus-visible { border-color: var(--ag-accent); }
.overlay-select { position: relative; display: inline-flex; align-items: center; min-width: 0; max-width: 124px; }
.overlay-select-btn {
  display: inline-flex; align-items: center; justify-content: space-between; gap: 4px; max-width: 124px; min-width: 62px;
  background: rgba(148,163,184,0.12); color: var(--ag-text-primary);
  border: 1px solid var(--ag-border); border-radius: 7px; padding: 2px 6px; font-size: 11px;
  line-height: 1.35; outline: none; cursor: pointer; font-family: inherit;
}
.overlay-select-btn:hover { border-color: var(--ag-border-strong); background: rgba(148,163,184,0.18); }
.overlay-select-btn:focus-visible { border-color: var(--ag-accent); box-shadow: 0 0 0 2px rgba(59,130,246,0.28); }
.overlay-select-btn[aria-expanded="true"] { border-color: var(--ag-accent); }
.overlay-select-value { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.overlay-select-caret { font-size: 9px; color: var(--ag-text-secondary); flex-shrink: 0; }
.overlay-select-list {
  position: absolute; left: 0; top: calc(100% + 4px); z-index: 80;
  min-width: max(100%, 108px); max-width: 210px; margin: 0; padding: 4px; list-style: none;
  background: var(--ag-menu-bg); color: var(--ag-text-primary);
  border: 1px solid var(--ag-border-strong); border-radius: 8px;
  box-shadow: var(--ag-shadow-solid); overflow-y: auto; pointer-events: auto;
}
.overlay-select-list.is-up { top: auto; bottom: calc(100% + 4px); }
.overlay-select-option {
  padding: 4px 7px; border-radius: 6px; font-size: 11px; line-height: 1.35;
  color: var(--ag-text-primary); background: transparent; cursor: pointer; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis;
}
.overlay-select-option.is-active { background: rgba(148,163,184,0.22); }
.overlay-select-option[aria-selected="true"] { background: rgba(59,130,246,0.28); color: var(--ag-text-primary); font-weight: 600; }
.overlay-select-option[aria-selected="true"].is-active { background: rgba(59,130,246,0.40); }
.ag-root[data-theme="light"] .overlay-select-option.is-active { background: rgba(15,23,42,0.08); }
.ag-root[data-theme="light"] .overlay-select-option[aria-selected="true"] { background: rgba(37,99,235,0.16); color: var(--ag-text-primary); }
.ag-root[data-theme="light"] .overlay-select-option[aria-selected="true"].is-active { background: rgba(37,99,235,0.24); }
.ui-refresh {
  border: 1px solid var(--ag-border); background: rgba(148,163,184,0.10); color: var(--ag-text-secondary);
  border-radius: 7px; padding: 2px 7px; font-size: 11px; cursor: pointer; margin-left: auto; white-space: nowrap; flex-shrink: 0;
}
.ui-refresh:hover { background: rgba(148,163,184,0.20); color: var(--ag-text-primary); }
.ui-unavailable { color: var(--ag-text-muted); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1 1 auto; min-width: 0; }
.composer { padding: 8px 12px 10px; border-top: 1px solid var(--ag-border); display: flex; flex-direction: column; gap: 5px; flex-shrink: 0; }
.composer-row {
  display: flex; flex-direction: column; align-items: stretch; gap: 5px; padding: 8px 10px 6px; border-radius: 11px;
  background-color: var(--ag-input-bg); border: 1px solid var(--ag-border);
  transition: transform 140ms cubic-bezier(0.2, 0, 0, 1), opacity 140ms cubic-bezier(0.2, 0, 0, 1);
}
.composer-row:focus-within { border-color: var(--ag-accent); box-shadow: 0 0 0 2px rgba(59,130,246,0.25); }
.composer-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 28px; }
.composer-actions-left { display: flex; align-items: center; gap: 5px; min-width: 0; }
.mode-btn {
  flex-shrink: 0; border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-primary);
  border-radius: 7px; padding: 4px 8px; font-size: 11px; line-height: 1.35; cursor: pointer; white-space: nowrap;
  transition: transform 140ms ease, opacity 140ms ease;
}
.mode-btn:hover { background: rgba(148,163,184,0.22); }
.mode-btn.mode-gemini { color: #bfdbfe; border-color: rgba(96,165,250,0.32); background: rgba(59,130,246,0.16); }
.mode-btn.mode-ag { color: #fde68a; border-color: rgba(245,158,11,0.32); background: rgba(245,158,11,0.14); }
.history-btn {
  flex-shrink: 0; width: 24px; height: 24px; padding: 0; border-radius: 7px; border: 1px solid var(--ag-border);
  background: rgba(148,163,184,0.10); color: var(--ag-text-secondary); font-size: 11px; line-height: 1; cursor: pointer;
  display: flex; align-items: center; justify-content: center;
}
.history-btn:hover:not(:disabled) { background: rgba(148,163,184,0.22); color: var(--ag-text-primary); }
.history-btn:disabled { opacity: .35; cursor: default; }
.input-box {
  flex: 0 0 auto; width: 100%; min-width: 0; border: none; outline: none; resize: none; background: transparent;
  color: var(--ag-text-primary); font-family: inherit; font-size: 13px; line-height: 1.5;
  min-height: 38px; max-height: 110px; padding: 0 2px; overflow-y: auto;
  user-select: text !important; -webkit-user-select: text !important; cursor: text;
}
.input-box::placeholder { color: var(--ag-text-muted); opacity: 1; }
.input-mirror {
  position: absolute; left: -10000px; top: 0; visibility: hidden; pointer-events: none; z-index: -1;
  box-sizing: border-box; margin: 0; padding: 0 2px; border: none; min-height: 0; max-height: none;
  font-family: inherit; font-size: 13px; line-height: 1.5; letter-spacing: normal;
  white-space: pre-wrap; overflow-wrap: break-word; word-break: break-word;
  height: auto; overflow: hidden; width: 300px;
}
.send-btn {
  flex-shrink: 0; border: 1px solid transparent; background: var(--ag-accent); color: #fff;
  border-radius: 7px; padding: 0 12px; height: 28px; font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap;
  transition: transform 140ms ease, opacity 140ms ease;
}
.send-btn:hover { background: var(--ag-accent-hover); }
.send-btn:disabled { opacity: .45; cursor: not-allowed; }
.composer-hint { font-size: 10px; color: var(--ag-text-muted); padding: 0 2px; user-select: none; }
.bubble-toggle:focus-visible, .audit-toggle:focus-visible, .bubble-copy-btn:focus-visible, .thinking-capsule:focus-visible, .action-btn:focus-visible, .menu-btn:focus-visible, .send-btn:focus-visible, .mode-btn:focus-visible, .history-btn:focus-visible, .ui-refresh:focus-visible, .panel-close:focus-visible, .panel-pin-btn:focus-visible, .grant-revoke-btn:focus-visible, .ui-select:focus-visible, .overlay-select-btn:focus-visible {
  outline: 2px solid var(--ag-accent); outline-offset: 1px;
}
.menu {
  position: fixed; min-width: 240px; max-width: 300px; padding: 6px; border-radius: 12px; pointer-events: auto;
  background: var(--ag-menu-bg); border: 1px solid var(--ag-border-strong);
  box-shadow: 0 14px 38px rgba(0,0,0,0.55); display: flex; flex-direction: column; gap: 2px; user-select: none;
  max-height: calc(100vh - 16px); overflow-y: auto;
}
.menu-btn { text-align: left; background: transparent; border: 1px solid transparent; color: var(--ag-text-primary); border-radius: 7px; padding: 6px 8px; font-size: 12px; cursor: pointer; }
.menu-btn:hover { background: rgba(255,255,255,0.10); }
.menu-sep { height: 1px; background: var(--ag-border); margin: 3px 2px; }
.menu-meta { font-size: 10px; color: var(--ag-text-secondary); padding: 2px 8px; }
.ctx-menu {
  position: fixed; min-width: 152px; padding: 4px; border-radius: 10px; pointer-events: auto;
  background: #1e222e; border: 1px solid rgba(255,255,255,0.22); box-shadow: 0 12px 34px rgba(0,0,0,0.60);
  display: flex; flex-direction: column; gap: 2px; z-index: 2147483647; user-select: none;
}
.ctx-item {
  display: flex; align-items: center; justify-content: space-between; gap: 14px; width: 100%;
  border: none; background: transparent; color: var(--ag-text-primary); border-radius: 7px;
  padding: 6px 8px; font-size: 12.5px; text-align: left; cursor: pointer;
}
.ctx-item:hover:not(:disabled) { background: rgba(255,255,255,0.10); }
.ctx-item:disabled { opacity: .38; cursor: default; }
.ctx-item:focus-visible { outline: 2px solid var(--ag-accent); outline-offset: -2px; }
.ctx-shortcut { font-size: 10.5px; color: var(--ag-text-muted); }
.composer.is-dragover .composer-row { border-color: var(--ag-accent); box-shadow: 0 0 0 2px rgba(59,130,246,0.25); }
.composer-attachments { display: flex; flex-wrap: wrap; gap: 4px; }
.attachment-chip { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 2px 6px; border-radius: 6px; border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); font-size: 10px; color: var(--ag-text-secondary); }
.attachment-chip.is-error { color: #fecaca; border-color: rgba(248,113,113,0.45); background: rgba(239,68,68,0.14); }
.attachment-chip.is-uploaded { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.12); }
.attachment-chip-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 150px; }
.attachment-chip-remove { border: none; background: transparent; color: inherit; cursor: pointer; padding: 0 2px; font-size: 11px; line-height: 1; }
.attach-btn { font-size: 11px; padding: 3px 7px; border-radius: 7px; border: 1px solid var(--ag-border); background: rgba(148,163,184,0.10); color: var(--ag-text-secondary); cursor: pointer; white-space: nowrap; }
.attach-btn:hover:not(:disabled) { background: rgba(148,163,184,0.22); color: var(--ag-text-primary); }
.attach-btn:disabled { opacity: .45; cursor: default; }
.stop-btn { background: #b91c1c; border-color: rgba(248,113,113,0.5); }
.stop-btn:hover:not(:disabled) { background: #dc2626; }
.history-toggle-btn[aria-pressed="true"] { color: var(--ag-accent); border-color: rgba(96,165,250,0.45); background: rgba(59,130,246,0.18); }
.session-drawer { flex: 0 0 auto; max-height: 176px; overflow-y: auto; border-bottom: 1px solid var(--ag-border); padding: 6px 10px; display: flex; flex-direction: column; gap: 4px; background: rgba(15,23,42,0.25); }
.session-drawer-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; color: var(--ag-text-secondary); }
.session-drawer-btn { border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); border-radius: 6px; font-size: 10px; padding: 2px 6px; cursor: pointer; }
.session-drawer-btn:disabled { opacity: .45; cursor: default; }
.session-drawer-item { display: flex; flex-direction: column; align-items: flex-start; gap: 2px; width: 100%; text-align: left; padding: 5px 7px; border-radius: 7px; border: 1px solid transparent; background: transparent; color: var(--ag-text-primary); cursor: pointer; font-size: 11.5px; }
.session-drawer-item:hover:not(:disabled) { background: rgba(148,163,184,0.14); border-color: var(--ag-border); }
.session-drawer-item.is-active { border-color: var(--ag-accent); background: rgba(59,130,246,0.14); }
.session-drawer-item:disabled { opacity: .55; cursor: default; }
.session-drawer-empty { font-size: 11px; color: var(--ag-text-muted); padding: 4px 2px; }
.collab-bar { display: flex; align-items: center; gap: 6px; padding: 4px 10px; border-bottom: 1px solid var(--ag-border); background: rgba(15,23,42,0.35); flex-shrink: 0; flex-wrap: wrap; }
.collab-switch { display: inline-flex; border: 1px solid var(--ag-border); border-radius: var(--ag-radius-pill); overflow: hidden; background: rgba(148,163,184,0.10); }
.collab-seg { border: none; background: transparent; color: var(--ag-text-secondary); font-size: 10px; font-weight: 600; padding: 2px 8px; cursor: pointer; font-family: inherit; white-space: nowrap; }
.collab-seg:hover:not(:disabled) { color: var(--ag-text-primary); background: rgba(255,255,255,0.08); }
.collab-seg.is-active { background: rgba(59,130,246,0.28); color: #dbeafe; }
.collab-seg.is-active[aria-pressed="true"]:last-child { background: rgba(16,185,129,0.26); color: #a7f3d0; }
.collab-seg:disabled { opacity: .45; cursor: default; }
.collab-seg:focus-visible { outline: 2px solid rgba(96,165,250,0.65); outline-offset: -2px; }
.collab-badge { font-size: 10px; font-weight: 600; padding: 2px 6px; border-radius: var(--ag-radius-pill); border: 1px solid rgba(148,163,184,0.3); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; }
.collab-badge.is-running { color: #93c5fd; border-color: rgba(96,165,250,0.4); background: rgba(59,130,246,0.16); }
.collab-badge.is-pending { color: #fde68a; border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.16); }
.collab-badge.is-danger { color: #fca5a5; border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.16); }
.collab-bar-spacer { flex: 1 1 auto; }
.loop-drawer-toggle.is-open { color: var(--ag-accent); border-color: rgba(96,165,250,0.45); background: rgba(59,130,246,0.18); }
.loop-drawer { flex: 0 0 auto; overflow-y: auto; border-bottom: 1px solid var(--ag-border); padding: 8px 10px; display: flex; flex-direction: column; gap: 6px; background: rgba(15,23,42,0.38); scrollbar-width: thin; scrollbar-color: rgba(148,163,184,0.5) transparent; }
.loop-drawer::-webkit-scrollbar { width: 6px; }
.loop-drawer::-webkit-scrollbar-thumb { background: rgba(148,163,184,0.5); border-radius: 3px; }
.loop-pending-cta { border: 1px solid rgba(245,158,11,0.45); background: rgba(245,158,11,0.12); border-radius: 8px; padding: 6px 8px; display: flex; flex-direction: column; gap: 4px; }
.r23-pending-banner { border: 1px solid rgba(245,158,11,0.5); background: rgba(245,158,11,0.12); border-radius: 10px; padding: 8px 10px; display: flex; flex-direction: column; gap: 6px; margin: 6px 0; }
.r23-pending-banner-head { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; }
.r23-pending-banner-title { font-weight: 600; color: var(--r24-warn, #f0c36d); font-size: 13px; }
.r23-pending-banner-hint { font-size: 11.5px; opacity: 0.8; }
.r23-pending-banner-list { display: flex; flex-direction: column; gap: 6px; max-height: 240px; overflow: auto; scrollbar-width: thin; }
.r23-pending-item { border: 1px solid rgba(255,255,255,0.12); border-radius: 8px; padding: 6px 8px; display: flex; flex-direction: column; gap: 4px; background: rgba(0,0,0,0.14); }
.r23-pending-item-title { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 600; }
.r23-pending-code { font-size: 10.5px; padding: 1px 5px; border-radius: 6px; background: rgba(245,158,11,.2); color: #fcd34d; font-family: ui-monospace, monospace; }
.r23-pending-item-detail, .r23-pending-item-next { font-size: 12px; line-height: 1.45; word-break: break-word; }
.r23-pending-item-next { opacity: 0.86; color: var(--r24-warn, #f0c36d); }
.r23-pending-item-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.r23-pending-disabled-hints { display: flex; flex-direction: column; gap: 2px; }
.r23-pending-disabled-reason { font-size: 11.5px; line-height: 1.4; color: var(--r24-warn, #f0c36d); }
.loop-pending-title { font-size: 11px; font-weight: 700; color: #fde68a; }
.loop-pending-hint { font-size: 10.5px; color: var(--ag-text-secondary); line-height: 1.4; }
.loop-status-strip { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; font-size: 11px; color: var(--ag-text-primary); flex-wrap: wrap; }
.loop-status-main { font-weight: 700; }
.loop-status-meta { font-size: 10px; color: var(--ag-text-secondary); }
.loop-blocking-list { display: flex; flex-direction: column; gap: 2px; padding: 3px 6px; border-radius: 6px; border: 1px solid rgba(245,158,11,0.25); background: rgba(245,158,11,0.08); }
.loop-actions-row { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
.loop-start-row { display: flex; gap: 4px; align-items: center; }
.loop-input { flex: 1 1 auto; min-width: 0; font-size: 11px; padding: 4px 7px; border-radius: 6px; border: 1px solid var(--ag-border); background: var(--ag-input-bg); color: var(--ag-text-primary); font-family: inherit; }
.loop-input:focus { outline: 1px solid rgba(96,165,250,0.65); }
.loop-btn { border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); border-radius: 6px; font-size: 10px; font-weight: 600; padding: 3px 7px; cursor: pointer; font-family: inherit; white-space: nowrap; }
.loop-btn:hover:not(:disabled) { background: rgba(255,255,255,0.10); color: var(--ag-text-primary); }
.loop-btn:disabled { opacity: .45; cursor: default; }
.loop-btn.primary { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.14); }
.loop-btn.primary:hover:not(:disabled) { background: rgba(16,185,129,0.24); color: #d1fae5; }
.loop-btn.danger { color: #fca5a5; border-color: rgba(248,113,113,0.4); background: rgba(248,113,113,0.14); }
.loop-btn.danger:hover:not(:disabled) { background: rgba(248,113,113,0.24); color: #fee2e2; }
.loop-tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--ag-border); padding-bottom: 4px; }
.loop-tab { border: 1px solid transparent; background: transparent; color: var(--ag-text-secondary); font-size: 10px; font-weight: 600; padding: 3px 7px; border-radius: 6px; cursor: pointer; font-family: inherit; }
.loop-tab:hover { background: rgba(148,163,184,0.12); color: var(--ag-text-primary); }
.loop-tab.is-active { border-color: var(--ag-border); background: rgba(59,130,246,0.16); color: var(--ag-text-primary); }
.loop-panel-body { display: flex; flex-direction: column; gap: 5px; }
.loop-card { border: 1px solid var(--ag-border); border-radius: 8px; padding: 6px 8px; background: rgba(15,23,42,0.35); display: flex; flex-direction: column; gap: 3px; }
.loop-card-title { font-size: 11px; font-weight: 700; color: var(--ag-text-primary); }
.loop-card-line { font-size: 10.5px; color: var(--ag-text-secondary); line-height: 1.4; word-break: break-word; }
.loop-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.loop-phase { border: 1px solid var(--ag-border); border-radius: 8px; padding: 5px 7px; background: rgba(15,23,42,0.22); display: flex; flex-direction: column; gap: 3px; }
.loop-phase.is-current { border-color: rgba(96,165,250,0.5); background: rgba(59,130,246,0.10); }
.loop-phase-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; font-weight: 600; color: var(--ag-text-primary); }
.loop-state-pill { font-size: 9.5px; font-weight: 700; padding: 1px 5px; border-radius: var(--ag-radius-pill); border: 1px solid rgba(148,163,184,0.3); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); white-space: nowrap; }
.loop-state-pill.state-phase_accepted, .loop-state-pill.state-tests_passed { color: #a7f3d0; border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.14); }
.loop-state-pill.state-order_pending_confirm, .loop-state-pill.state-order_staged, .loop-state-pill.state-wait_user_accept, .loop-state-pill.state-diff_gate_pending { color: #fde68a; border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.14); }
.loop-state-pill.state-escalated, .loop-state-pill.state-failed_retryable, .loop-state-pill.state-rolled_back, .loop-state-pill.state-stale, .loop-state-pill.state-interrupted { color: #fca5a5; border-color: rgba(248,113,113,0.4); background: rgba(248,113,113,0.14); }
.loop-pre { margin: 3px 0 0; padding: 4px 6px; border-radius: 6px; border: 1px solid var(--ag-border); background: rgba(2,6,23,0.55); color: var(--ag-text-secondary); font-size: 9.5px; line-height: 1.35; white-space: pre-wrap; word-break: break-word; max-height: 110px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.loop-event { display: flex; flex-wrap: wrap; gap: 4px; align-items: baseline; font-size: 10px; padding: 2px 0; border-bottom: 1px dashed rgba(148,163,184,0.15); }
.loop-event-type { font-weight: 700; color: var(--ag-text-primary); }
.loop-event-meta { color: var(--ag-text-muted); }
.loop-event-summary { flex-basis: 100%; color: var(--ag-text-secondary); line-height: 1.35; word-break: break-word; }
.loop-state-pill.state-merge_conflict, .loop-state-pill.state-mode_b_aborted { color: #fca5a5; border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.16); }
.loop-state-pill.state-shadow_seeding, .loop-state-pill.state-shadow_seeded { color: #93c5fd; border-color: rgba(96,165,250,0.4); background: rgba(59,130,246,0.16); }
.loop-mode-b-off { border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.10); color: #fde68a; }
.loop-conflict-card { border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.10); }
.loop-escalation-card { border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.08); }
.loop-shadow-card { border-color: rgba(96,165,250,0.4); background: rgba(59,130,246,0.08); }
.loop-m3-card { border-color: rgba(96,165,250,0.35); }
.loop-blind-warning { color: #fde68a; border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.10); padding: 2px 5px; border-radius: 6px; }
.loop-gc-modal { border: 1px solid rgba(248,113,113,0.45); border-radius: 8px; padding: 6px 8px; background: rgba(15,23,42,0.55); display: flex; flex-direction: column; gap: 4px; }
.loop-l3-row { display: flex; align-items: flex-start; gap: 5px; font-size: 10px; line-height: 1.4; padding: 2px 5px; border-radius: 6px; border: 1px solid rgba(148,163,184,0.25); background: rgba(148,163,184,0.08); color: var(--ag-text-secondary); }
.loop-l3-dot { flex: 0 0 auto; width: 7px; height: 7px; margin-top: 3px; border-radius: 50%; background: rgba(148,163,184,0.6); }
.loop-l3-row.tone-green .loop-l3-dot { background: #34d399; }
.loop-l3-row.tone-yellow .loop-l3-dot { background: #fbbf24; }
.loop-l3-row.tone-red .loop-l3-dot { background: #f87171; }
.loop-l3-row.tone-green { border-color: rgba(16,185,129,0.35); }
.loop-l3-row.tone-yellow { border-color: rgba(245,158,11,0.35); }
.loop-l3-row.tone-red { border-color: rgba(248,113,113,0.4); }
.loop-btn.is-active { border-color: rgba(96,165,250,0.55); background: rgba(59,130,246,0.22); color: #dbeafe; }
.history-banner { flex: 0 0 auto; display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 4px 10px; border-bottom: 1px solid var(--ag-border); background: rgba(59,130,246,0.10); font-size: 11px; color: var(--ag-text-secondary); }
.history-banner-btn { border: 1px solid var(--ag-border); background: rgba(148,163,184,0.12); color: var(--ag-text-secondary); border-radius: 6px; font-size: 10px; padding: 2px 6px; cursor: pointer; white-space: nowrap; }
.toast {
  position: fixed; z-index: 2147483645; transform: translateY(-50%);
  padding: 8px 12px; border-radius: 14px; background: rgba(15, 20, 32, 0.68); border: 1px solid rgba(255,255,255,0.20);
  box-shadow: 0 10px 26px rgba(0,0,0,0.28), inset 0 1px 0 rgba(255,255,255,0.08); color: #f8fafc; font-size: 12px; line-height: 1.45;
  letter-spacing: .1px; pointer-events: none; max-width: min(80vw, 320px);
  backdrop-filter: blur(14px) saturate(1.25); -webkit-backdrop-filter: blur(14px) saturate(1.25);
  animation: agToastPop 160ms cubic-bezier(0.2, 0.8, 0.2, 1) both; transition: opacity 140ms ease;
  word-break: break-word; overflow-wrap: anywhere; white-space: normal;
}
.toast::after {
  content: ""; position: absolute; top: 50%; width: 10px; height: 10px;
  background: inherit; transform: translateY(-50%) rotate(45deg);
}
.toast[data-side="right"]::after {
  left: -5px; border-left: 1px solid rgba(255,255,255,0.20); border-bottom: 1px solid rgba(255,255,255,0.20);
}
.toast[data-side="left"]::after {
  right: -5px; border-right: 1px solid rgba(255,255,255,0.20); border-top: 1px solid rgba(255,255,255,0.20);
}
@keyframes agToastPop {
  from { opacity: 0; transform: translateY(-50%) scale(0.94); }
  to { opacity: 1; transform: translateY(-50%) scale(1); }
}
@media (prefers-reduced-motion: reduce) { .toast { animation: none; } }
@keyframes agPulse { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: .45; transform: scale(.82); } }
@keyframes agSpin { to { transform: rotate(360deg); } }
@keyframes agBlink { 50% { opacity: 0; } }
` + designTokensCss + `
/* ===== R5 v2 gray-white frosted glass overrides ===== */
.ag-root[data-theme="v2"] {
  color-scheme: light;
  font-family: var(--ag-font-sans);
  color: var(--ag-text-primary);
  font-size: var(--ag-type-base);
  line-height: var(--ag-leading-normal);
  --ag-panel-bg: var(--ag-surface-1);
  --ag-panel-solid: var(--ag-surface-1-solid);
  --ag-bubble-gemini-bg: var(--ag-surface-2);
  --ag-bubble-gemini-solid: var(--ag-surface-2-solid);
  --ag-bubble-user-bg: rgba(219, 234, 254, 0.78);
  --ag-bubble-user-solid: #e4eeff;
  --ag-bubble-ag-bg: rgba(254, 243, 199, 0.80);
  --ag-bubble-ag-solid: #fff7e0;
  --ag-bubble-thinking-bg: rgba(245, 243, 255, 0.76);
  --ag-bubble-thinking-solid: #f5f3ff;
  --ag-bubble-system-bg: var(--ag-surface-3);
  --ag-bubble-system-solid: var(--ag-surface-3-solid);
  --ag-bubble-shadow-bg: rgba(254, 249, 195, 0.78);
  --ag-bubble-shadow-solid: #fef9c3;
  --ag-action-bg: rgba(254, 243, 199, 0.82);
  --ag-action-solid: #fffbeb;
  --ag-action-border: rgba(217, 119, 6, 0.36);
  --ag-input-bg: var(--ag-surface-2);
  --ag-input-solid: var(--ag-surface-2-solid);
  --ag-control-bg: var(--ag-surface-1);
  --ag-control-solid: var(--ag-surface-1-solid);
  --ag-menu-bg: var(--ag-surface-2);
  --ag-border: var(--ag-border-color);
  --ag-border-strong: var(--ag-border-color-strong);
  --ag-shadow: var(--ag-shadow-panel);
  --ag-shadow-solid: var(--ag-shadow-panel);
}
.ag-root[data-theme="v2"][data-glass="on"] {
  --ag-glass-filter: blur(var(--ag-glass-blur)) saturate(1.25);
  --ag-glass-filter-sm: blur(var(--ag-glass-blur-sm)) saturate(1.2);
}
.ag-root[data-theme="v2"][data-glass="off"] {
  --ag-panel-bg: var(--ag-surface-1-solid);
  --ag-bubble-gemini-bg: var(--ag-surface-2-solid);
  --ag-bubble-user-bg: #e4eeff;
  --ag-bubble-ag-bg: #fff7e0;
  --ag-bubble-thinking-bg: #f5f3ff;
  --ag-bubble-system-bg: var(--ag-surface-3-solid);
  --ag-bubble-shadow-bg: #fef9c3;
  --ag-action-bg: #fffbeb;
  --ag-input-bg: var(--ag-surface-2-solid);
  --ag-control-bg: var(--ag-surface-1-solid);
  --ag-menu-bg: var(--ag-surface-2-solid);
}
.ag-root[data-theme="v2"] *,
.ag-root[data-theme="v2"] *::before,
.ag-root[data-theme="v2"] *::after {
  transition-property: transform, opacity;
  transition-duration: var(--ag-motion-base);
  transition-timing-function: var(--ag-motion-ease);
}
.ag-root[data-theme="v2"] .orb {
  background: radial-gradient(circle at 32% 28%, rgba(255,255,255,0.98), rgba(229,235,243,0.90) 58%, rgba(203,213,225,0.88));
  border: var(--ag-border-hairline-strong);
  box-shadow: 0 8px 22px rgba(15, 23, 42, 0.18), inset 0 1px 0 rgba(255, 255, 255, 0.88);
  backdrop-filter: var(--ag-glass-filter-sm);
  -webkit-backdrop-filter: var(--ag-glass-filter-sm);
}
.ag-root[data-theme="v2"] .orb:hover {
  transform: translate3d(var(--orb-x, 0px), var(--orb-y, 0px), 0) scale(1.05);
  box-shadow: 0 10px 26px rgba(15, 23, 42, 0.22), inset 0 1px 0 rgba(255, 255, 255, 0.92);
}
.ag-root[data-theme="v2"] .orb.dragging,
.ag-root[data-theme="v2"] .orb.orb-dragging {
  transition: none;
  will-change: transform;
}
.ag-root[data-theme="v2"] .orb-label {
  color: #1e293b;
  font-family: var(--ag-font-sans);
  font-size: var(--ag-type-sm);
  font-weight: 700;
}
.ag-root[data-theme="v2"] .orb-dot {
  border: 2px solid #f8fafc;
  background: var(--ag-status-idle);
  box-shadow: 0 0 0 1px var(--ag-border-color);
}
.ag-root[data-theme="v2"] .orb-state-idle .orb-dot { background: var(--ag-status-idle); }
.ag-root[data-theme="v2"] .orb-state-pending .orb-dot { background: var(--ag-status-pending); }
.ag-root[data-theme="v2"] .orb-state-reading .orb-dot { background: var(--ag-status-reading); box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.22); }
.ag-root[data-theme="v2"] .orb-state-blocked .orb-dot { background: var(--ag-status-blocked); }
.ag-root[data-theme="v2"] .orb-state-offline .orb-dot { background: var(--ag-status-offline); }
.ag-root[data-theme="v2"] .orb-state-reading::after { border-top-color: var(--ag-status-reading); }
.ag-root[data-theme="v2"] .orb-badge {
  background: var(--ag-status-danger);
  border: 2px solid #f8fafc;
  color: #ffffff;
  font-size: var(--ag-type-xs);
}
.ag-root[data-theme="v2"] .edge-tab {
  background: var(--ag-surface-2);
  border: var(--ag-border-hairline-strong);
  border-right: none;
  backdrop-filter: var(--ag-glass-filter-sm);
  -webkit-backdrop-filter: var(--ag-glass-filter-sm);
}
.ag-root[data-theme="v2"] .panel {
  background-color: var(--ag-panel-bg);
  border: var(--ag-border-hairline);
  border-radius: var(--ag-radius-panel);
  box-shadow: var(--ag-shadow-panel);
  backdrop-filter: var(--ag-glass-filter);
  -webkit-backdrop-filter: var(--ag-glass-filter);
}
.ag-root[data-theme="v2"] .panel:hover,
.ag-root[data-theme="v2"] .panel:focus-within,
.ag-root[data-theme="v2"] .panel.is-active,
.ag-root[data-theme="v2"] .panel.is-pinned,
.ag-root[data-theme="v2"] .panel.has-pending-action {
  --ag-panel-bg: rgba(249, 251, 254, 0.90);
  --ag-bubble-gemini-bg: var(--ag-surface-2);
  --ag-bubble-user-bg: rgba(219, 234, 254, 0.88);
  --ag-bubble-ag-bg: rgba(254, 243, 199, 0.88);
  --ag-bubble-thinking-bg: rgba(245, 243, 255, 0.84);
  --ag-bubble-system-bg: var(--ag-surface-3);
  --ag-bubble-shadow-bg: rgba(254, 249, 195, 0.86);
  --ag-action-bg: rgba(254, 243, 199, 0.90);
  --ag-action-border: rgba(217, 119, 6, 0.42);
  --ag-input-bg: var(--ag-surface-2);
  --ag-control-bg: var(--ag-surface-1);
  --ag-border: var(--ag-border-color);
  --ag-border-strong: var(--ag-border-color-strong);
  --ag-shadow: var(--ag-shadow-panel);
}
.ag-root[data-theme="v2"][data-glass="off"] .panel:hover,
.ag-root[data-theme="v2"][data-glass="off"] .panel:focus-within,
.ag-root[data-theme="v2"][data-glass="off"] .panel.is-active,
.ag-root[data-theme="v2"][data-glass="off"] .panel.is-pinned,
.ag-root[data-theme="v2"][data-glass="off"] .panel.has-pending-action {
  --ag-panel-bg: var(--ag-surface-1-solid);
  --ag-bubble-gemini-bg: var(--ag-surface-2-solid);
  --ag-bubble-user-bg: #e4eeff;
  --ag-bubble-ag-bg: #fff7e0;
  --ag-bubble-thinking-bg: #f5f3ff;
  --ag-bubble-system-bg: var(--ag-surface-3-solid);
  --ag-bubble-shadow-bg: #fef9c3;
  --ag-action-bg: #fffbeb;
  --ag-input-bg: var(--ag-surface-2-solid);
  --ag-control-bg: var(--ag-surface-1-solid);
}
.ag-root[data-theme="v2"] .panel-header {
  height: 40px;
  border-bottom: var(--ag-border-hairline);
  background: var(--ag-surface-3);
}
.ag-root[data-theme="v2"] .panel-brand { gap: 8px; }
.ag-root[data-theme="v2"] .panel-lamp {
  background: var(--ag-status-idle);
  box-shadow: 0 0 0 2px rgba(148, 163, 184, 0.22);
}
.ag-root[data-theme="v2"] .panel-lamp.lamp-offline { background: var(--ag-status-offline); }
.ag-root[data-theme="v2"] .panel-lamp.lamp-blocked { background: var(--ag-status-blocked); }
.ag-root[data-theme="v2"] .panel-lamp.lamp-gemini_reading { background: var(--ag-status-reading); box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.20); }
.ag-root[data-theme="v2"] .panel-lamp.lamp-pending_review { background: var(--ag-status-pending); }
.ag-root[data-theme="v2"] .panel-title { font-size: var(--ag-type-md); font-weight: 700; color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .panel-status { font-size: var(--ag-type-sm); color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .panel-chip {
  font-size: var(--ag-type-xs);
  padding: 2px 8px;
  border: var(--ag-border-hairline);
  background: var(--ag-surface-3);
  color: var(--ag-text-secondary);
}
.ag-root[data-theme="v2"] .panel-chip.chip-auto,
.ag-root[data-theme="v2"] .panel-chip.chip-safe_auto { color: var(--ag-status-ok); border-color: rgba(21, 128, 61, 0.28); background: rgba(220, 252, 231, 0.74); }
.ag-root[data-theme="v2"] .panel-chip.chip-full_auto { color: #14532d; border-color: rgba(22, 163, 74, 0.36); background: rgba(187, 247, 208, 0.80); }
.ag-root[data-theme="v2"] .panel-chip.chip-off { color: #475569; border-color: var(--ag-border-color); background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .panel-chip.chip-key_only { color: #1d4ed8; border-color: rgba(59, 108, 246, 0.30); background: rgba(219, 234, 254, 0.76); }
.ag-root[data-theme="v2"] .panel-chip.chip-paused { color: #92400e; border-color: rgba(217, 119, 6, 0.30); background: rgba(254, 243, 199, 0.80); }
.ag-root[data-theme="v2"] .kill-switch-btn { border: 1px solid rgba(220, 38, 38, 0.32); background: rgba(254, 226, 226, 0.76); color: #991b1b; }
.ag-root[data-theme="v2"] .kill-switch-btn:hover { background: rgba(254, 202, 202, 0.88); }
.ag-root[data-theme="v2"] .kill-switch-btn.is-paused { background: var(--ag-status-danger); color: #ffffff; border-color: var(--ag-status-danger); box-shadow: 0 0 0 2px rgba(220, 38, 38, 0.20); }
.ag-root[data-theme="v2"] .handoff-state-chip { border: var(--ag-border-hairline); background: var(--ag-surface-3); color: var(--ag-text-secondary); font-size: var(--ag-type-xs); }
.ag-root[data-theme="v2"] .handoff-state-chip.state-submitted,
.ag-root[data-theme="v2"] .handoff-state-chip.state-gemini_reading,
.ag-root[data-theme="v2"] .handoff-state-chip.state-delivered_to_ag { color: #166534; border-color: rgba(21, 128, 61, 0.28); background: rgba(220, 252, 231, 0.74); }
.ag-root[data-theme="v2"] .handoff-state-chip.state-needs_manual,
.ag-root[data-theme="v2"] .handoff-state-chip.state-blocked_by_kill_switch { color: #92400e; border-color: rgba(217, 119, 6, 0.30); background: rgba(254, 243, 199, 0.80); }
.ag-root[data-theme="v2"] .panel-close,
.ag-root[data-theme="v2"] .panel-pin-btn {
  border: var(--ag-border-hairline);
  border-radius: var(--ag-radius-control);
  background: var(--ag-surface-2);
  color: var(--ag-text-secondary);
}
.ag-root[data-theme="v2"] .panel-close:hover,
.ag-root[data-theme="v2"] .panel-pin-btn:hover { background: var(--ag-surface-hover); color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .panel-pin-btn.is-pinned { color: var(--ag-accent-text); background: var(--ag-accent-soft); box-shadow: none; border-color: rgba(59, 108, 246, 0.34); }
.ag-root[data-theme="v2"] .web-window-btn,
.ag-root[data-theme="v2"] .proxy-status-btn {
  border: var(--ag-border-hairline);
  background: var(--ag-surface-2);
  color: var(--ag-text-secondary);
}
.ag-root[data-theme="v2"] .web-window-btn:hover,
.ag-root[data-theme="v2"] .proxy-status-btn:hover { background: var(--ag-surface-hover); color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .proxy-status { border-bottom: var(--ag-border-hairline); background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .proxy-status-text { color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .bubble-stream { scrollbar-color: rgba(100, 116, 139, 0.38) transparent; }
.ag-root[data-theme="v2"] .bubble-stream::-webkit-scrollbar-thumb { background: rgba(100, 116, 139, 0.34); }
.ag-root[data-theme="v2"] .bubble {
  border: var(--ag-border-hairline);
  background-color: var(--ag-surface-2);
  color: var(--ag-text-primary);
  border-radius: var(--ag-radius-card);
  box-shadow: var(--ag-shadow-card);
}
.ag-root[data-theme="v2"] .bubble.role-ag { background-color: var(--ag-bubble-ag-bg); border-left: 3px solid var(--ag-status-blocked); border-radius: 4px 12px 12px 12px; }
.ag-root[data-theme="v2"] .bubble.role-user { background-color: var(--ag-bubble-user-bg); border-color: rgba(59, 108, 246, 0.22); border-radius: 12px 12px 4px 12px; }
.ag-root[data-theme="v2"] .bubble.role-gemini { background-color: var(--ag-surface-2); border-left: 3px solid var(--ag-accent); border-radius: 4px 12px 12px 12px; }
.ag-root[data-theme="v2"] .bubble.role-gemini.kind-thinking {
  background-color: var(--ag-bubble-thinking-bg);
  border-style: dashed;
  border-color: rgba(124, 58, 237, 0.32);
  border-left: 3px dashed var(--ag-thinking);
  color: var(--ag-text-secondary);
}
.ag-root[data-theme="v2"] .bubble.role-gemini.kind-verdict { border-left-color: var(--ag-status-warn); }
.ag-root[data-theme="v2"] .bubble.role-gemini.kind-shadow_hint {
  background-color: var(--ag-bubble-shadow-bg);
  border-color: rgba(180, 83, 9, 0.32);
  border-left: 3px dotted var(--ag-status-warn);
  color: #713f12;
}
.ag-root[data-theme="v2"] .bubble.role-system { background-color: var(--ag-surface-3); border-color: transparent; color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .bubble.role-system.kind-error { background-color: rgba(254, 226, 226, 0.86); border-color: rgba(220, 38, 38, 0.30); color: #991b1b; }
.ag-root[data-theme="v2"] .bubble-head { color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .bubble-toggle,
.ag-root[data-theme="v2"] .audit-toggle,
.ag-root[data-theme="v2"] .bubble-copy-btn {
  border: var(--ag-border-hairline);
  background: var(--ag-surface-3);
  color: var(--ag-text-secondary);
  border-radius: 6px;
}
.ag-root[data-theme="v2"] .bubble-toggle:hover,
.ag-root[data-theme="v2"] .audit-toggle:hover,
.ag-root[data-theme="v2"] .bubble-copy-btn:hover { background: var(--ag-surface-hover); color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .thinking-capsule { border: 1px dashed rgba(124, 58, 237, 0.42); background: rgba(245, 243, 255, 0.78); color: #5b21b6; }
.ag-root[data-theme="v2"] .thinking-capsule:hover { background: rgba(237, 233, 254, 0.92); color: #4c1d95; }
.ag-root[data-theme="v2"] .bubble-code { background: rgba(226, 232, 240, 0.72); border: var(--ag-border-hairline); color: #1e293b; border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .bubble-text code { background: rgba(15, 23, 42, 0.07); }
.ag-root[data-theme="v2"] .audit-list { border-top: var(--ag-border-hairline); color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .action-card {
  background: var(--ag-action-bg);
  border: 1px solid var(--ag-action-border);
  border-radius: var(--ag-radius-card);
  box-shadow: var(--ag-shadow-card);
}
.ag-root[data-theme="v2"] .action-title { color: #92400e; }
.ag-root[data-theme="v2"] .action-detail { color: #78350f; }
.ag-root[data-theme="v2"] .action-btn { border: var(--ag-border-hairline-strong); background: var(--ag-surface-2); color: var(--ag-text-primary); border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .action-btn:hover { background: var(--ag-surface-hover); }
.ag-root[data-theme="v2"] .grant-bar { border-top: var(--ag-border-hairline); background: rgba(219, 234, 254, 0.42); }
.ag-root[data-theme="v2"] .grant-chip { border: 1px solid rgba(59, 108, 246, 0.28); background: rgba(219, 234, 254, 0.68); color: #1e40af; }
.ag-root[data-theme="v2"] .grant-revoke-btn { border: 1px solid rgba(220, 38, 38, 0.28); background: rgba(254, 226, 226, 0.72); color: #991b1b; }
.ag-root[data-theme="v2"] .grant-revoke-btn:hover { background: rgba(254, 202, 202, 0.88); color: #7f1d1d; }
.ag-root[data-theme="v2"] .ui-bar { border-top: var(--ag-border-hairline); background: var(--ag-surface-3); color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .ui-label { color: var(--ag-text-muted); }
.ag-root[data-theme="v2"] .ui-field { color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .ui-select { color-scheme: light; background: var(--ag-surface-2); color: var(--ag-text-primary); border: var(--ag-border-hairline); border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .overlay-select-btn { background: var(--ag-surface-2); color: var(--ag-text-primary); border: var(--ag-border-hairline); border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .overlay-select-btn:hover { background: var(--ag-surface-hover); border-color: var(--ag-border-color-strong); }
.ag-root[data-theme="v2"] .overlay-select-btn:focus-visible { border-color: var(--ag-accent); box-shadow: 0 0 0 2px rgba(59, 108, 246, 0.24); }
.ag-root[data-theme="v2"] .overlay-select-list {
  background: var(--ag-surface-2);
  color: var(--ag-text-primary);
  border: var(--ag-border-hairline-strong);
  border-radius: var(--ag-radius-control);
  box-shadow: var(--ag-shadow-menu);
  backdrop-filter: var(--ag-glass-filter-sm);
  -webkit-backdrop-filter: var(--ag-glass-filter-sm);
}
.ag-root[data-theme="v2"] .overlay-select-option.is-active { background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .overlay-select-option[aria-selected="true"] { background: rgba(59, 108, 246, 0.14); color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .overlay-select-option[aria-selected="true"].is-active { background: rgba(59, 108, 246, 0.22); }
.ag-root[data-theme="v2"] .ui-refresh,
.ag-root[data-theme="v2"] .mode-btn,
.ag-root[data-theme="v2"] .history-btn,
.ag-root[data-theme="v2"] .attach-btn,
.ag-root[data-theme="v2"] .session-drawer-btn,
.ag-root[data-theme="v2"] .history-banner-btn {
  border: var(--ag-border-hairline);
  background: var(--ag-surface-2);
  color: var(--ag-text-secondary);
  border-radius: var(--ag-radius-control);
}
.ag-root[data-theme="v2"] .ui-refresh:hover,
.ag-root[data-theme="v2"] .mode-btn:hover,
.ag-root[data-theme="v2"] .history-btn:hover:not(:disabled),
.ag-root[data-theme="v2"] .attach-btn:hover:not(:disabled),
.ag-root[data-theme="v2"] .session-drawer-btn:hover:not(:disabled),
.ag-root[data-theme="v2"] .history-banner-btn:hover { background: var(--ag-surface-hover); color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .mode-btn.mode-gemini { color: #1d4ed8; border-color: rgba(59, 108, 246, 0.30); background: rgba(219, 234, 254, 0.72); }
.ag-root[data-theme="v2"] .mode-btn.mode-ag { color: #92400e; border-color: rgba(217, 119, 6, 0.30); background: rgba(254, 243, 199, 0.76); }
.ag-root[data-theme="v2"] .composer { border-top: var(--ag-border-hairline); }
.ag-root[data-theme="v2"] .composer-row {
  background-color: var(--ag-input-bg);
  border: var(--ag-border-hairline);
  border-radius: var(--ag-radius-card);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.72);
}
.ag-root[data-theme="v2"] .composer-row:focus-within { border-color: var(--ag-accent); box-shadow: 0 0 0 2px rgba(59, 108, 246, 0.20); }
.ag-root[data-theme="v2"] .input-box { color: var(--ag-text-primary); }
.ag-root[data-theme="v2"] .send-btn { background: var(--ag-accent); color: #ffffff; border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .send-btn:hover { background: var(--ag-accent-hover); }
.ag-root[data-theme="v2"] .stop-btn { background: var(--ag-status-danger); border-color: rgba(220, 38, 38, 0.5); }
.ag-root[data-theme="v2"] .history-toggle-btn[aria-pressed="true"] { color: var(--ag-accent-text); border-color: rgba(59, 108, 246, 0.34); background: var(--ag-accent-soft); }
.ag-root[data-theme="v2"] .menu {
  background: var(--ag-surface-2);
  border: var(--ag-border-hairline-strong);
  border-radius: var(--ag-radius-menu);
  box-shadow: var(--ag-shadow-menu);
  backdrop-filter: var(--ag-glass-filter);
  -webkit-backdrop-filter: var(--ag-glass-filter);
}
.ag-root[data-theme="v2"] .menu-btn { color: var(--ag-text-primary); border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .menu-btn:hover { background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .menu-sep { background: var(--ag-border-color); }
.ag-root[data-theme="v2"] .menu-meta { color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .ctx-menu {
  background: var(--ag-surface-2);
  border: var(--ag-border-hairline-strong);
  border-radius: var(--ag-radius-menu);
  box-shadow: var(--ag-shadow-menu);
  backdrop-filter: var(--ag-glass-filter-sm);
  -webkit-backdrop-filter: var(--ag-glass-filter-sm);
}
.ag-root[data-theme="v2"] .ctx-item { color: var(--ag-text-primary); border-radius: var(--ag-radius-control); }
.ag-root[data-theme="v2"] .ctx-item:hover:not(:disabled) { background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .ctx-shortcut { color: var(--ag-text-muted); }
.ag-root[data-theme="v2"] .session-drawer { border-bottom: var(--ag-border-hairline); background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .session-drawer-item:hover:not(:disabled) { background: var(--ag-surface-hover); border-color: var(--ag-border-color); }
.ag-root[data-theme="v2"] .session-drawer-item.is-active { border-color: var(--ag-accent); background: var(--ag-accent-soft); }
.ag-root[data-theme="v2"] .history-banner { border-bottom: var(--ag-border-hairline); background: rgba(219, 234, 254, 0.48); color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .attachment-chip { border: var(--ag-border-hairline); background: var(--ag-surface-3); color: var(--ag-text-secondary); }
.ag-root[data-theme="v2"] .attachment-chip.is-error { color: #991b1b; border-color: rgba(220, 38, 38, 0.32); background: rgba(254, 226, 226, 0.78); }
.ag-root[data-theme="v2"] .attachment-chip.is-uploaded { color: #166534; border-color: rgba(21, 128, 61, 0.28); background: rgba(220, 252, 231, 0.74); }
.ag-root[data-theme="v2"] .toast {
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(15, 23, 42, 0.14);
  border-radius: 14px;
  box-shadow: 0 10px 28px rgba(15, 23, 42, 0.18), inset 0 1px 0 rgba(255, 255, 255, 0.78);
  color: var(--ag-text-primary);
  backdrop-filter: blur(16px) saturate(1.3);
  -webkit-backdrop-filter: blur(16px) saturate(1.3);
}
.ag-root[data-theme="v2"] .toast[data-side="right"]::after {
  border-left-color: rgba(15, 23, 42, 0.14);
  border-bottom-color: rgba(15, 23, 42, 0.14);
}
.ag-root[data-theme="v2"] .toast[data-side="left"]::after {
  border-right-color: rgba(15, 23, 42, 0.14);
  border-top-color: rgba(15, 23, 42, 0.14);
}
.ag-root[data-theme="v2"][data-glass="off"] .panel,
.ag-root[data-theme="v2"][data-glass="off"] .menu,
.ag-root[data-theme="v2"][data-glass="off"] .ctx-menu,
.ag-root[data-theme="v2"][data-glass="off"] .overlay-select-list,
.ag-root[data-theme="v2"][data-glass="off"] .toast,
.ag-root[data-theme="v2"][data-glass="off"] .orb,
.ag-root[data-theme="v2"][data-glass="off"] .edge-tab {
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}
.ag-root[data-theme="v2"][data-glass="off"] .panel { background-color: var(--ag-surface-1-solid); }
.ag-root[data-theme="v2"][data-glass="off"] .orb {
  background: radial-gradient(circle at 32% 28%, #ffffff, #e5ebf3 58%, #cbd5e1);
}
.ag-root[data-theme="v2"][data-glass="off"] .edge-tab { background: var(--ag-surface-2-solid); }
.ag-root[data-theme="v2"][data-glass="off"] .menu,
.ag-root[data-theme="v2"][data-glass="off"] .ctx-menu,
.ag-root[data-theme="v2"][data-glass="off"] .overlay-select-list,
.ag-root[data-theme="v2"][data-glass="off"] .toast { background: var(--ag-surface-2-solid); }
.header-menu-btn { font-size: 14px; line-height: 1; padding: 2px 7px; min-width: 26px; }
.header-menu {
  position: absolute; top: 36px; right: 6px; min-width: 230px; max-width: 320px;
  max-height: min(72vh, 520px); overflow-y: auto; padding: 6px; border-radius: 12px;
  background: var(--ag-menu-bg); border: 1px solid var(--ag-border-strong);
  box-shadow: 0 14px 38px rgba(0,0,0,0.55); display: flex; flex-direction: column; gap: 2px;
  z-index: 40; pointer-events: auto; user-select: none;
}
.header-menu-label { font-size: 10px; color: var(--ag-text-muted); padding: 3px 8px 1px; letter-spacing: .3px; }
.bubble { cursor: context-menu; }
.bubble-ts { font-size: 10px; color: var(--ag-text-muted); font-variant-numeric: tabular-nums; white-space: nowrap; margin-left: 6px; }
.bubble-meta-right { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; justify-content: flex-end; }
.bubble-model-badge {
  font-size: 10px; line-height: 1.25; padding: 1px 6px; border-radius: 999px;
  border: 1px solid rgba(59,130,246,0.35); background: rgba(59,130,246,0.14);
  color: #bfdbfe; white-space: nowrap; max-width: 190px; overflow: hidden; text-overflow: ellipsis;
}
.ag-root[data-theme="light"] .bubble-model-badge { color: #1d4ed8; background: rgba(59,130,246,0.10); }
.bubble-ctx-menu {
  position: fixed; min-width: 172px; max-width: 240px; padding: 4px; border-radius: 10px; pointer-events: auto;
  background: var(--ag-menu-bg); border: 1px solid var(--ag-border-strong);
  box-shadow: 0 12px 34px rgba(0,0,0,0.60); display: flex; flex-direction: column; gap: 2px;
  z-index: 2147483646; user-select: none;
}
.bubble-ctx-item {
  text-align: left; background: transparent; border: none; color: var(--ag-text-primary);
  border-radius: 6px; padding: 6px 8px; font-size: 12px; cursor: pointer;
}
.bubble-ctx-item:hover { background: rgba(255,255,255,0.10); }
.bubble-ctx-item:disabled { opacity: .45; cursor: not-allowed; }
.thinking-modal {
  position: fixed; inset: 0; display: flex; align-items: center; justify-content: center;
  background: rgba(0,0,0,0.42); pointer-events: auto; z-index: 2147483645;
}
.thinking-modal-card {
  width: min(520px, calc(100vw - 32px)); max-height: min(70vh, 560px); display: flex; flex-direction: column;
  background: var(--ag-menu-bg); border: 1px solid var(--ag-border-strong); border-radius: 12px;
  box-shadow: 0 18px 46px rgba(0,0,0,0.62); overflow: hidden;
}
.thinking-modal-head {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 8px 12px; border-bottom: 1px solid var(--ag-border); font-size: 12px; font-weight: 600;
}
.thinking-modal-body {
  padding: 10px 12px; overflow-y: auto; white-space: pre-wrap; word-break: break-word;
  user-select: text !important; font-size: 12px; line-height: 1.55; color: var(--ag-text-primary);
}
.model-unavailable-notice { font-size: 10px; color: var(--ag-warn); margin-left: 4px; }
.model-auto-promoted-badge { font-size: 10.5px; padding: 1px 6px; border-radius: 999px; border: 1px solid rgba(122,167,255,0.45); color: #cfe0ff; background: rgba(122,167,255,0.14); white-space: nowrap; }
.model-enforce-error { display: inline-flex; align-items: center; gap: 6px; font-size: 10.5px; color: var(--ag-warn); min-width: 0; }
.model-enforce-error > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 340px; }
.edit-bar {
  display: flex; align-items: center; gap: 6px; padding: 6px 10px; border-top: 1px solid var(--ag-border);
  background: rgba(251,191,36,0.10); font-size: 11px; color: var(--ag-text-primary); flex-shrink: 0;
}
.edit-bar-label { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.edit-bar-btn {
  border: 1px solid var(--ag-border); background: rgba(148,163,184,0.16); color: var(--ag-text-primary);
  border-radius: 6px; padding: 2px 8px; font-size: 11px; cursor: pointer; white-space: nowrap;
}
.edit-bar-btn:hover { background: rgba(255,255,255,0.14); }
.queue-banner-warn { border-color: rgba(245,158,11,0.45); background: rgba(245,158,11,0.12); }
.bubble-text .md-h { margin: 4px 0 3px; font-weight: 700; line-height: 1.35; }
.bubble-text .md-h1 { font-size: 16px; }
.bubble-text .md-h2 { font-size: 14.5px; }
.bubble-text .md-h3 { font-size: 13.5px; }
.bubble-text .md-h4, .bubble-text .md-h5, .bubble-text .md-h6 { font-size: 13px; }
.bubble-text .md-p { margin: 2px 0; white-space: pre-wrap; }
.bubble-text .md-list { margin: 3px 0 3px 16px; padding: 0; }
.bubble-text .md-list li { margin: 1px 0; }
.bubble-text .md-quote { margin: 4px 0; padding: 2px 8px; border-left: 3px solid var(--ag-border-strong); color: var(--ag-text-secondary); font-style: italic; }
.bubble-text .md-hr { border: none; border-top: 1px solid var(--ag-border); margin: 6px 0; }
.bubble-text .md-table { border-collapse: collapse; margin: 4px 0; font-size: 11.5px; width: 100%; }
.bubble-text .md-table th, .bubble-text .md-table td { border: 1px solid var(--ag-border); padding: 2px 6px; text-align: left; vertical-align: top; }
.bubble-text .md-table th { background: rgba(148,163,184,0.14); }
.bubble-text .md-inline-code { font-family: Consolas, "SFMono-Regular", Menlo, monospace; font-size: 11.5px; background: rgba(148,163,184,0.20); border-radius: 4px; padding: 0 4px; }
.bubble-text .md-link { color: var(--ag-accent); text-decoration: underline; word-break: break-all; }
.bubble-text .md-code-lang { font-size: 10px; color: var(--ag-text-muted); margin-top: 4px; font-family: Consolas, "SFMono-Regular", Menlo, monospace; }
.ag-root[data-theme="v2"] .header-menu { background: var(--ag-surface-2); border: var(--ag-border-hairline-strong); box-shadow: var(--ag-shadow-menu); }
.ag-root[data-theme="v2"] .bubble-ctx-menu { background: var(--ag-surface-2); border: var(--ag-border-hairline-strong); box-shadow: var(--ag-shadow-menu); }
.ag-root[data-theme="v2"] .bubble-ctx-item:hover { background: var(--ag-surface-3); }
.ag-root[data-theme="v2"] .thinking-modal-card { background: var(--ag-surface-2); border: var(--ag-border-hairline-strong); }
.ag-root[data-theme="v2"] .edit-bar { background: var(--ag-surface-3); border-top: var(--ag-border-hairline); }
@media (prefers-reduced-motion: reduce) {
  .ag-root[data-theme="v2"] *,
  .ag-root[data-theme="v2"] *::before,
  .ag-root[data-theme="v2"] *::after {
    animation: none !important;
    transition: none !important;
  }
  .orb.orb-pulse { animation: none !important; box-shadow: 0 0 0 3px rgba(248,113,113,0.75), 0 0 18px rgba(248,113,113,0.55) !important; }
  .orb[data-comm="communicating"]::before { animation: none !important; opacity: 0.6; }
}
/* ===== R24 eye-friendly resizable panel + minimal staged UI ===== */
.ag-root[data-ui-rev="r24"] .panel {
  background: var(--r24-bg, #1b1f24) !important;
  color: var(--r24-text, #e8edf4) !important;
  border: 1px solid var(--r24-border, #39414d) !important;
  border-radius: 14px !important;
  box-shadow: var(--r24-shadow, 0 18px 48px rgba(0,0,0,0.45)) !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
  font-size: 14px;
  line-height: 1.65;
  letter-spacing: 0.01em;
  display: flex;
  flex-direction: column;
  min-width: 340px;
  min-height: 320px;
  overflow: hidden;
}
.ag-root[data-ui-rev="r24"] .panel .panel-header {
  background: var(--r24-surface, #232830);
  border-bottom: 1px solid var(--r24-border, #39414d);
  padding: 12px 14px;
}
.ag-root[data-ui-rev="r24"] .panel .panel-header .title,
.ag-root[data-ui-rev="r24"] .panel .panel-header .status-text { color: var(--r24-text, #e8edf4); font-size: 14px; }
.ag-root[data-ui-rev="r24"] .panel .collab-bar {
  background: var(--r24-surface, #232830);
  border-bottom: 1px solid var(--r24-border, #39414d);
  padding: 8px 12px;
  gap: 8px;
  flex-wrap: wrap;
}
.ag-root[data-ui-rev="r24"] .panel .collab-seg,
.ag-root[data-ui-rev="r24"] .panel .web-window-btn,
.ag-root[data-ui-rev="r24"] .r24-btn,
.ag-root[data-ui-rev="r24"] .r24-link-btn,
.ag-root[data-ui-rev="r24"] .r24-icon-btn {
  min-height: 36px;
  padding: 7px 12px;
  border-radius: 10px;
  font-size: 13.5px;
  line-height: 1.4;
  background: var(--r24-surface-2, #2a3039);
  color: var(--r24-text, #e8edf4);
  border: 1px solid var(--r24-border, #39414d);
  cursor: pointer;
}
.ag-root[data-ui-rev="r24"] .r24-btn-primary { background: var(--r24-accent, #7aa7ff); color: #10151c; border-color: transparent; font-weight: 700; }
.ag-root[data-ui-rev="r24"] .r24-btn-warn { background: var(--r24-warn, #f0c36d); color: #1b1a12; border-color: transparent; font-weight: 700; }
.ag-root[data-ui-rev="r24"] .r24-btn-danger { background: var(--r24-danger, #f28b82); color: #1d1212; border-color: transparent; font-weight: 700; }
.ag-root[data-ui-rev="r24"] .r24-link-btn { min-height: 30px; padding: 4px 9px; font-size: 12.5px; background: transparent; color: var(--r24-accent, #7aa7ff); }
.ag-root[data-ui-rev="r24"] button:focus-visible,
.ag-root[data-ui-rev="r24"] input:focus-visible,
.ag-root[data-ui-rev="r24"] summary:focus-visible { outline: 2px solid var(--r24-accent, #7aa7ff); outline-offset: 2px; }
.r24-drawer {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: var(--r24-bg, #1b1f24);
  color: var(--r24-text, #e8edf4);
  scrollbar-width: thin;
}
.r24-drawer::-webkit-scrollbar { width: 8px; }
.r24-drawer::-webkit-scrollbar-thumb { background: var(--r24-border, #39414d); border-radius: 8px; }
.r24-status-bar, .r24-primary-card, .r24-roadmap-view, .r24-advanced {
  background: var(--r24-surface, #232830);
  border: 1px solid var(--r24-border, #39414d);
  border-radius: var(--r24-radius, 12px);
  padding: 12px 14px;
}
.r24-status-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.r24-status-main { display: flex; align-items: center; gap: 8px; min-width: 0; font-weight: 650; }
.r24-status-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--r24-muted, #93a0b1); flex: none; }
.r24-status-bar[data-connection-tone="online"] .r24-status-dot { background: var(--r24-ok, #86d29a); }
.r24-status-bar[data-connection-tone="warn"] .r24-status-dot { background: var(--r24-warn, #f0c36d); }
.r24-status-bar[data-connection-tone="offline"] .r24-status-dot { background: var(--r24-danger, #f28b82); }
.r24-status-progress { color: var(--r24-text-secondary, #b7c2d0); font-size: 13px; font-weight: 500; }
.r24-status-actions { display: flex; gap: 6px; align-items: center; }
.r24-connection-line { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-top: 8px; }
.r24-conn-chip, .r24-chip {
  display: inline-flex; align-items: center; padding: 3px 9px; border-radius: 999px;
  font-size: 12px; line-height: 1.4; background: var(--r24-surface-3, #313844);
  color: var(--r24-text-secondary, #b7c2d0); border: 1px solid var(--r24-border, #39414d);
}
.r24-chip-pending, .r24-tone-pending { color: var(--r24-pending, #9ec1ff); border-color: var(--r24-pending, #9ec1ff); }
.r24-chip-warn, .r24-tone-warn { color: var(--r24-warn, #f0c36d); border-color: var(--r24-warn, #f0c36d); }
.r24-chip-danger, .r24-tone-danger { color: var(--r24-danger, #f28b82); border-color: var(--r24-danger, #f28b82); }
.r24-chip-ok, .r24-tone-ok, .r24-tone-online { color: var(--r24-ok, #86d29a); border-color: var(--r24-ok, #86d29a); }
.r24-connection-detail, .r24-inline-note { margin-top: 8px; color: var(--r24-warn, #f0c36d); font-size: 12.5px; line-height: 1.55; }
.r24-upgrade-hint { margin-top: 8px; padding: 8px 10px; border-radius: 10px; background: rgba(240,195,109,0.12); color: var(--r24-warn, #f0c36d); font-size: 12.5px; }
.r24-primary-card { border-color: var(--r24-accent, #7aa7ff); }
.r24-primary-card.r24-tone-warn { border-color: var(--r24-warn, #f0c36d); }
.r24-primary-card.r24-tone-danger { border-color: var(--r24-danger, #f28b82); }
.r24-primary-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.r24-primary-kicker { color: var(--r24-text-muted, #93a0b1); font-size: 12px; letter-spacing: 0.04em; }
.r24-state-pill { padding: 2px 10px; border-radius: 999px; font-size: 12.5px; border: 1px solid var(--r24-border, #39414d); background: var(--r24-surface-2, #2a3039); }
.r24-primary-hint { color: var(--r24-text-secondary, #b7c2d0); font-size: 13.5px; line-height: 1.6; }
.r24-goal-row { margin-top: 10px; }
.r24-input, .r24-drawer input[type="text"], .r24-drawer select, .r24-drawer textarea {
  width: 100%; box-sizing: border-box; background: var(--r24-surface-2, #2a3039);
  color: var(--r24-text, #e8edf4); border: 1px solid var(--r24-border, #39414d);
  border-radius: 10px; padding: 9px 11px; font-size: 13.5px; line-height: 1.5;
}
.r24-primary-actions { display: flex; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
.r24-empty { color: var(--r24-text-muted, #93a0b1); font-size: 13px; padding: 8px 0; }
.r24-roadmap-head { display: flex; justify-content: space-between; gap: 10px; align-items: flex-start; margin-bottom: 10px; flex-wrap: wrap; }
.r24-section-title { font-size: 15px; font-weight: 700; color: var(--r24-text, #e8edf4); }
.r24-section-sub { font-size: 12.5px; color: var(--r24-text-muted, #93a0b1); }
.r24-roadmap-meta { display: flex; gap: 6px; flex-wrap: wrap; }
.r24-stepper { display: flex; gap: 6px; overflow-x: auto; padding: 2px 0 10px; }
.r24-step { flex: none; display: inline-flex; gap: 6px; align-items: center; padding: 6px 10px; border-radius: 10px; background: var(--r24-surface-2, #2a3039); border: 1px solid var(--r24-border, #39414d); color: var(--r24-text, #e8edf4); cursor: pointer; font-size: 12.5px; }
.r24-step.is-active { border-color: var(--r24-accent, #7aa7ff); }
.r24-roadmap-list { display: flex; flex-direction: column; gap: 10px; }
.r24-phase-card { background: var(--r24-surface-2, #2a3039); border: 1px solid var(--r24-border, #39414d); border-radius: 12px; overflow: hidden; }
.r24-phase-card.r24-tone-warn { border-left: 3px solid var(--r24-warn, #f0c36d); }
.r24-phase-card.r24-tone-danger { border-left: 3px solid var(--r24-danger, #f28b82); }
.r24-phase-card.r24-tone-ok { border-left: 3px solid var(--r24-ok, #86d29a); }
.r24-phase-card.r24-tone-pending { border-left: 3px solid var(--r24-pending, #9ec1ff); }
.r24-phase-summary { display: flex; flex-direction: column; gap: 3px; width: 100%; text-align: left; background: transparent; color: var(--r24-text, #e8edf4); border: 0; padding: 11px 12px; cursor: pointer; font-size: 13.5px; line-height: 1.55; }
.r24-phase-line1 { font-weight: 650; color: var(--r24-text, #e8edf4); }
.r24-phase-line2 { color: var(--r24-text-secondary, #b7c2d0); font-size: 12.5px; }
.r24-phase-line3 { color: var(--r24-text-muted, #93a0b1); font-size: 12.5px; }
.r24-phase-expand-hint { color: var(--r24-accent, #7aa7ff); font-size: 12px; margin-top: 2px; }
.r24-phase-detail { border-top: 1px solid var(--r24-border, #39414d); padding: 10px 12px 12px; }
.r24-blocked-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
.r24-kv { display: grid; gap: 6px; margin: 0; }
.r24-kv > div { display: grid; grid-template-columns: 96px 1fr; gap: 8px; align-items: start; }
.r24-kv dt { color: var(--r24-text-muted, #93a0b1); font-size: 12.5px; }
.r24-kv dd { margin: 0; color: var(--r24-text, #e8edf4); font-size: 13px; line-height: 1.6; word-break: break-word; }
.r24-modal-backdrop { position: fixed; inset: 0; background: rgba(8, 11, 15, 0.62); z-index: 9999; display: flex; align-items: center; justify-content: center; padding: 16px; }
.r24-modal { width: min(520px, calc(100vw - 32px)); max-height: calc(100vh - 32px); overflow-y: auto; background: var(--r24-surface, #232830); color: var(--r24-text, #e8edf4); border: 1px solid var(--r24-border, #39414d); border-radius: 14px; box-shadow: var(--r24-shadow, 0 18px 48px rgba(0,0,0,0.45)); padding: 16px; display: flex; flex-direction: column; gap: 12px; font-size: 13.5px; line-height: 1.65; }
.r24-modal-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.r24-modal-title { font-size: 16px; font-weight: 700; }
.r24-modal-lead { margin: 0; color: var(--r24-text-secondary, #b7c2d0); }
.r24-modal-body { display: flex; flex-direction: column; gap: 10px; }
.r24-modal-footer { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.r24-modal-footer-spacer { flex: 1; }
.r24-warning-box { padding: 9px 11px; border-radius: 10px; background: rgba(240,195,109,0.12); border: 1px solid rgba(240,195,109,0.45); color: var(--r24-warn, #f0c36d); font-size: 12.5px; }
.r24-ok-box { padding: 9px 11px; border-radius: 10px; background: rgba(134,210,154,0.12); border: 1px solid rgba(134,210,154,0.4); color: var(--r24-ok, #86d29a); font-size: 12.5px; }
.r24-error-box { padding: 9px 11px; border-radius: 10px; background: rgba(242,139,130,0.14); border: 1px solid rgba(242,139,130,0.5); color: var(--r24-danger, #f28b82); font-size: 12.5px; }
.r24-ack-row { display: flex; gap: 8px; align-items: flex-start; color: var(--r24-text-secondary, #b7c2d0); font-size: 12.5px; }
.r24-file-list { display: flex; flex-wrap: wrap; gap: 6px; }
.r24-file-chip { padding: 2px 8px; border-radius: 8px; background: var(--r24-surface-3, #313844); font-size: 12px; }
.r24-subdetails summary { cursor: pointer; color: var(--r24-accent, #7aa7ff); font-size: 12.5px; }
.r24-file-detail-list { margin: 6px 0 0 18px; padding: 0; font-size: 12.5px; color: var(--r24-text-secondary, #b7c2d0); }
.r24-light-row { display: inline-flex; gap: 8px; flex-wrap: wrap; }
.r24-light-ok { color: var(--r24-ok, #86d29a); }
.r24-light-bad { color: var(--r24-danger, #f28b82); }
.r24-light-idle { color: var(--r24-muted, #93a0b1); }
.r24-advanced summary { cursor: pointer; list-style: none; display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--r24-text, #e8edf4); font-size: 13.5px; }
.r24-advanced-sub { color: var(--r24-text-muted, #93a0b1); font-size: 12px; }
.r24-advanced-body { margin-top: 10px; display: flex; flex-direction: column; gap: 10px; }
.r24-advanced-tools { display: flex; flex-direction: column; gap: 10px; }
.r24-advanced-grid { display: flex; flex-wrap: wrap; gap: 6px; }
.r24-tool-card { background: var(--r24-surface-2, #2a3039); border: 1px solid var(--r24-border, #39414d); border-radius: 10px; padding: 10px; font-size: 12.5px; color: var(--r24-text-secondary, #b7c2d0); }
.r24-resize-handle { position: absolute; right: 4px; bottom: 4px; width: 18px; height: 18px; cursor: nwse-resize; z-index: 30; touch-action: none; border-radius: 4px; background: linear-gradient(135deg, transparent 0 45%, var(--r24-muted, #93a0b1) 45% 55%, transparent 55% 70%, var(--r24-muted, #93a0b1) 70% 80%, transparent 80%); opacity: 0.75; }
.r24-resize-handle:hover { opacity: 1; }
@media (prefers-reduced-motion: reduce) { .ag-root[data-ui-rev="r24"] * { animation: none !important; transition: none !important; } }
/* ---- R28-R30 overlay enhancements ---- */
.ag-root[data-ui-rev="r24"] .r24-drawer { max-height: none; font-size: 14px; line-height: 1.6; overflow-y: auto; overscroll-behavior: contain; }
.ag-root[data-ui-rev="r24"] .r24-drawer * { scrollbar-width: thin; scrollbar-color: rgba(148,163,184,0.65) rgba(15,23,42,0.25); }
.ag-root[data-ui-rev="r24"] .r24-drawer ::-webkit-scrollbar { width: 10px; height: 10px; }
.ag-root[data-ui-rev="r24"] .r24-drawer ::-webkit-scrollbar-thumb { background: rgba(148,163,184,0.55); border-radius: 8px; }
.r28-drawer-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.r28-drawer-title { font-size: 15px; font-weight: 700; color: var(--r24-text, #e8edf4); }
.r28-view-tabs { display: flex; gap: 8px; flex-wrap: wrap; }
.r28-btn { min-height: 36px; font-size: 13.5px; line-height: 1.4; padding: 8px 12px; white-space: normal; }
.r28-btn.is-active { border-color: var(--r24-accent, #7aa7ff); box-shadow: 0 0 0 1px var(--r24-accent, #7aa7ff) inset; }
.r28-action-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.r28-card { background: var(--r24-surface, #232830); border: 1px solid var(--r24-border, #39414d); border-radius: var(--r24-radius, 12px); padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; color: var(--r24-text, #e8edf4); }
.r28-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.r28-card .r24-kv > div { grid-template-columns: 110px 1fr; }
.r28-card .r24-kv dd { font-size: 13.5px; line-height: 1.65; overflow-wrap: anywhere; }
.r28-card p, .r28-card li, .r28-card span, .r28-card div { overflow-wrap: anywhere; }
.r28-feedback-bar { border: 1px solid var(--r24-border, #39414d); border-radius: 12px; padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; background: var(--r24-surface, #232830); color: var(--r24-text, #e8edf4); font-size: 13.5px; line-height: 1.6; }
.r28-feedback-success { border-color: rgba(134,210,154,0.7); background: rgba(27,71,46,0.35); }
.r28-feedback-failed { border-color: rgba(242,139,130,0.75); background: rgba(92,31,31,0.35); }
.r28-feedback-timeout { border-color: rgba(240,195,109,0.75); background: rgba(90,61,18,0.35); }
.r28-feedback-pending { border-color: rgba(158,193,255,0.7); background: rgba(31,78,121,0.3); }
.r28-feedback-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.r28-feedback-badge { font-weight: 700; padding: 2px 9px; border-radius: 999px; border: 1px solid currentColor; font-size: 12.5px; }
.r28-feedback-action { font-weight: 650; }
.r28-feedback-chip { padding: 2px 8px; border-radius: 999px; background: rgba(148,163,184,0.16); border: 1px solid rgba(148,163,184,0.3); font-size: 12.5px; }
.r28-feedback-time { margin-left: auto; color: var(--r24-text-muted, #93a0b1); font-size: 12px; }
.r28-feedback-summary { font-size: 14px; font-weight: 650; }
.r28-feedback-next { color: var(--r24-text-secondary, #b7c2d0); font-size: 13px; }
.r28-feedback-meta { display: flex; flex-wrap: wrap; gap: 10px; color: var(--r24-text-secondary, #b7c2d0); font-size: 12.5px; }
.r28-feedback-error-detail { color: #ffc7c2; font-weight: 600; }
.r28-feedback-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.r28-feedback-history-wrap summary { cursor: pointer; color: var(--r24-accent, #7aa7ff); font-size: 13px; }
.r28-feedback-history { list-style: none; margin: 8px 0 0; padding: 0; display: flex; flex-direction: column; gap: 6px; max-height: 220px; overflow-y: auto; }
.r28-feedback-history li { display: grid; grid-template-columns: 52px minmax(90px, 1.2fr) minmax(120px, 2.4fr) auto; gap: 8px; align-items: start; padding: 6px 8px; border-radius: 8px; background: rgba(15,23,42,0.3); border: 1px solid rgba(148,163,184,0.18); font-size: 12.5px; line-height: 1.5; }
.r28-history-status { font-weight: 650; }
.r28-history-time { color: var(--r24-text-muted, #93a0b1); white-space: nowrap; }
.r27-note { color: var(--r24-text-secondary, #b7c2d0); font-size: 13px; line-height: 1.6; }
.r27-summary-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 8px; }
.r27-summary-grid > div { background: var(--r24-surface-2, #2a3039); border: 1px solid var(--r24-border, #39414d); border-radius: 10px; padding: 8px 10px; display: flex; flex-direction: column; gap: 2px; }
.r27-summary-grid span { color: var(--r24-text-muted, #93a0b1); font-size: 12px; }
.r27-summary-grid strong { font-size: 13.5px; font-weight: 650; overflow-wrap: anywhere; }
.r27-blockers { display: flex; flex-direction: column; gap: 8px; }
.r27-blocker-card { border: 1px solid rgba(242,139,130,0.65); background: rgba(92,31,31,0.28); border-radius: 10px; padding: 10px 12px; display: flex; flex-direction: column; gap: 4px; }
.r27-blocker-title { font-weight: 700; color: #ffd7d3; }
.r27-blocker-msg { font-size: 13.5px; line-height: 1.6; }
.r27-blocker-hint { font-size: 13px; color: var(--r24-text-secondary, #b7c2d0); }
.r29-toolbar { display: flex; flex-direction: column; gap: 8px; }
.r29-body { display: grid; grid-template-columns: minmax(0, 1fr) 300px; gap: 12px; align-items: start; }
.r29-canvas { position: relative; min-height: 380px; max-height: 520px; overflow: auto; border: 1px solid var(--r24-border, #39414d); border-radius: 10px; background: #12161c; cursor: grab; touch-action: none; }
.r29-canvas:active { cursor: grabbing; }
.r29-graph-transform { transform-origin: top left; min-width: 100%; min-height: 100%; }
.r29-svg-host svg { display: block; max-width: none; }
.r29-svg-host [data-node-id] { cursor: pointer; }
.r29-side { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.r29-node-detail { background: var(--r24-surface-2, #2a3039); border: 1px solid var(--r24-border, #39414d); border-radius: 10px; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }
.r29-meta-title { font-size: 12.5px; font-weight: 700; color: var(--r24-text-secondary, #b7c2d0); margin-bottom: 4px; }
.r29-meta-pre { margin: 0; padding: 8px; border-radius: 8px; background: #12161c; border: 1px solid var(--r24-border, #39414d); font-size: 12px; line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere; max-height: 180px; overflow: auto; color: #d6e2f0; }
.r29-node-chips { display: flex; flex-wrap: wrap; gap: 6px; max-height: 180px; overflow-y: auto; }
.r29-node-chip { border: 1px solid var(--r24-border, #39414d); background: var(--r24-surface-2, #2a3039); color: var(--r24-text, #e8edf4); border-radius: 8px; padding: 5px 8px; font-size: 12.5px; cursor: pointer; text-align: left; }
.r29-node-chip.is-active { border-color: var(--r24-accent, #7aa7ff); }
.r29-override-form { border: 1px dashed var(--r24-border, #39414d); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 10px; }
.r28-form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; }
.r29-override-form label, .r30-controls label { display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: var(--r24-text-secondary, #b7c2d0); }
.r30-controls { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; }
.r30-safety-note { font-size: 12.5px; color: var(--r24-text-muted, #93a0b1); line-height: 1.55; }
.r30-review-drawer { border: 1px solid var(--r24-border, #39414d); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 10px; background: var(--r24-surface-2, #2a3039); max-height: 560px; overflow-y: auto; }
.r30-review-meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 8px; }
.r30-review-meta > div { display: flex; flex-direction: column; gap: 2px; }
.r30-review-meta span { font-size: 12px; color: var(--r24-text-muted, #93a0b1); }
.r30-review-meta strong { font-size: 13px; overflow-wrap: anywhere; }
.r30-summary-line { font-size: 14px; font-weight: 650; line-height: 1.6; }
.r30-severity-title { font-size: 13px; font-weight: 700; margin: 6px 0; color: var(--r24-text-secondary, #b7c2d0); }
.r30-finding { border: 1px solid var(--r24-border, #39414d); border-left-width: 4px; border-radius: 8px; padding: 9px 11px; margin-bottom: 8px; display: flex; flex-direction: column; gap: 5px; background: rgba(15,23,42,0.26); }
.r30-severity-critical { border-left-color: #ff7b72; }
.r30-severity-high { border-left-color: #f0883e; }
.r30-severity-medium { border-left-color: #e3b341; }
.r30-severity-low { border-left-color: #79c0ff; }
.r30-finding-head { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 13px; }
.r30-finding-issue { font-size: 13.5px; line-height: 1.6; font-weight: 600; }
.r30-finding-line { font-size: 13px; line-height: 1.6; color: var(--r24-text-secondary, #b7c2d0); }
.r30-finding-line span { font-weight: 650; color: var(--r24-text, #e8edf4); }
.r30-questions ul { margin: 4px 0 0 18px; padding: 0; font-size: 13px; line-height: 1.6; }
.r30-review-history summary { cursor: pointer; color: var(--r24-accent, #7aa7ff); font-size: 13px; }
.r28-panel-maximized { border-radius: 14px; box-shadow: 0 22px 60px rgba(0,0,0,0.52); }
@media (max-width: 900px) { .r29-body { grid-template-columns: 1fr; } }

/* ===================== R32 compact workspace + switch + interjection ===================== */
.panel.r28-panel-v2 { display: flex; flex-direction: column; overflow: hidden; }
.r32-main { display: flex; flex-direction: column; flex: 1 1 auto; min-height: 0; overflow: hidden; }
.r32-workbench-pane, .r32-conversation-pane { display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden; }
.r32-conversation-pane { flex: 1 1 auto; }
.r32-main.is-daily .r32-workbench-pane { display: none; }
.r32-main.is-deep .r32-workbench-pane { display: none; }
.r32-main.is-gemini-lead .r32-workbench-pane { display: none; }
.r32-main.is-deep.has-workbench .r32-workbench-pane { display: flex; flex: 1 1 auto; }
.r32-main.is-deep.r32-narrow.has-workbench:not(.r32-chat-view) .r32-conversation-pane { display: none; }
.r32-main.is-deep.r32-narrow.r32-chat-view .r32-workbench-pane { display: none; }
.r32-main.is-deep.r32-narrow.r32-chat-view .r32-conversation-pane { display: flex; flex: 1 1 auto; }
.r32-main.is-deep.r32-wide.has-workbench { display: grid; grid-template-columns: minmax(420px, 56%) minmax(340px, 44%); grid-template-rows: minmax(0, 1fr); flex: 1 1 auto; min-height: 0; overflow: hidden; }
.r32-main.is-deep.r32-wide.has-workbench .r32-workbench-pane,
.r32-main.is-deep.r32-wide.has-workbench .r32-conversation-pane { display: flex; flex-direction: column; flex: 1 1 auto; height: 100%; min-height: 0; overflow: hidden; }
.r32-main.is-deep.r32-wide.has-workbench .r32-conversation-pane { border-left: 1px solid var(--r24-border, #39414d); }
.r32-conversation-pane .bubble-stream { flex: 1 1 auto; min-height: 0; max-height: none; padding: 8px 10px; gap: 8px; }
.r32-conversation-pane .proxy-status { position: static; flex-shrink: 0; margin: 0; padding: 4px 8px; font-size: 12px; }
.r32-conversation-pane .ui-bar { min-height: 24px; padding: 2px 8px; gap: 6px; font-size: 11.5px; flex-shrink: 0; }
.r32-global-ui-bar { height: auto; min-height: 30px; padding: 3px 10px; flex-wrap: wrap; row-gap: 4px; border-bottom: 1px solid var(--ag-border); }
.ui-policy-default, .ui-actual { font-size: 10px; color: var(--ag-text-muted); white-space: nowrap; flex-shrink: 0; }
.ui-policy-default { color: var(--ag-text-secondary); }
.r32-conversation-pane .composer { padding: 6px 8px; gap: 6px; flex-shrink: 0; }
.r32-conversation-pane .composer textarea, .r32-conversation-pane .composer .composer-input { font-size: 13.5px; line-height: 1.55; }

.r32-collab-bar { min-height: 34px; padding: 3px 10px; gap: 7px; }
.r32-mode-switch-wrap { display: inline-flex; align-items: center; gap: 6px; }
.r32-mode-segmented { display: inline-flex; align-items: center; gap: 4px; padding: 2px; border-radius: 10px; border: 1px solid var(--r24-border, #39414d); background: var(--r24-surface, #232830); overflow: visible; flex-wrap: wrap; }
.r32-mode-label { font-size: 12px; font-weight: 650; white-space: nowrap; color: var(--r24-text-secondary, #b7c2d0); margin: 0 2px; }
.r32-mode-btn { min-height: 24px; padding: 2px 8px; border-radius: 7px; border: 1px solid transparent; background: transparent; color: var(--r24-text-secondary, #b7c2d0); font-size: 12px; font-weight: 600; cursor: pointer; white-space: nowrap; }
.r32-mode-btn:hover:not(:disabled) { color: var(--r24-text, #e8edf4); background: rgba(122,167,255,0.10); }
.r32-mode-btn.is-active { background: var(--r24-accent-soft, rgba(122,167,255,0.16)); color: var(--r24-accent-text, #dbe8ff); border-color: var(--r24-accent, #7aa7ff); }
.r32-mode-btn[data-collab-mode-btn="gemini_lead"].is-active { background: rgba(167,139,250,0.18); color: #e9ddff; border-color: #a78bfa; }
.r32-mode-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.r32-mode-btn:focus-visible, .r32-tabs button:focus-visible, .r32-interjection-row textarea:focus-visible, .r32-bg-menu-btn:focus-visible { outline: 2px solid var(--r24-accent, #7aa7ff); outline-offset: 2px; }
.r32-gemini-lead-panel { display: flex; flex-direction: column; gap: 6px; padding: 6px 10px; border-bottom: 1px solid var(--r24-border, #39414d); background: linear-gradient(180deg, rgba(88,64,160,0.16), rgba(35,40,48,0.35)); flex-shrink: 0; max-height: 38%; overflow-y: auto; }
.r32-gemini-lead-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.r32-gemini-lead-boss { font-size: 12px; font-weight: 750; color: #e9ddff; background: rgba(167,139,250,0.2); border: 1px solid rgba(167,139,250,0.55); border-radius: 999px; padding: 1px 8px; white-space: nowrap; }
.r32-gemini-lead-chip { font-size: 11.5px; padding: 1px 6px; border-radius: 999px; border: 1px solid var(--r24-border, #39414d); color: var(--r24-text-secondary, #b7c2d0); white-space: nowrap; }
.r32-gemini-lead-chip.is-ok { color: #8ce99a; border-color: rgba(16,185,129,0.45); }
.r32-gemini-lead-chip.is-warn { color: #f8d477; border-color: rgba(245,158,11,0.5); }
.r32-gemini-lead-chip.is-danger { color: #ffb4ad; border-color: rgba(239,68,68,0.55); }
.r32-gemini-lead-report { font-size: 12px; color: var(--r24-text-secondary, #b7c2d0); background: rgba(0,0,0,0.18); border: 1px solid var(--r24-border, #39414d); border-radius: 8px; padding: 4px 8px; overflow-wrap: anywhere; }
.r32-gemini-lead-list { display: flex; flex-direction: column; gap: 6px; }
.r32-gemini-lead-empty { font-size: 12px; color: var(--r24-text-secondary, #b7c2d0); line-height: 1.5; }
.r32-gemini-lead-item { display: flex; flex-direction: column; gap: 4px; padding: 6px 8px; border-radius: 8px; border: 1px solid var(--r24-border, #39414d); background: rgba(15,23,42,0.28); }
.r32-gemini-lead-item.is-pending_local_confirmation { border-color: rgba(167,139,250,0.65); }
.r32-gemini-lead-item-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 11.5px; }
.r32-gemini-lead-kind, .r32-gemini-lead-status, .r32-gemini-lead-hops { border-radius: 999px; padding: 0 6px; border: 1px solid var(--r24-border, #39414d); white-space: nowrap; }
.r32-gemini-lead-status { color: #e9ddff; border-color: rgba(167,139,250,0.5); }
.r32-gemini-lead-objective { font-size: 12.5px; line-height: 1.5; overflow-wrap: anywhere; white-space: pre-wrap; }
.r32-gemini-lead-scope { font-size: 11.5px; color: var(--r24-text-secondary, #b7c2d0); overflow-wrap: anywhere; }
.r32-gemini-lead-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.r32-gemini-lead-wait { font-size: 11.5px; color: #8ce99a; }
.r32-bg-wrap { position: relative; display: inline-flex; }
.r32-bg-capsule { border: 1px solid var(--r24-warn, #f0c36d); cursor: pointer; white-space: nowrap; }
.r32-bg-menu { position: absolute; top: calc(100% + 6px); left: 0; z-index: 40; width: 230px; padding: 8px; border-radius: 10px; background: var(--r24-surface, #232830); border: 1px solid var(--r24-border-strong, #4b5565); box-shadow: var(--r24-shadow, 0 16px 40px rgba(0,0,0,0.42)); display: flex; flex-direction: column; gap: 6px; }
.r32-bg-menu-title { font-size: 12.5px; font-weight: 700; }
.r32-bg-menu-sub { font-size: 11.5px; color: var(--r24-text-secondary, #b7c2d0); line-height: 1.45; }
.r32-bg-menu-btn { min-height: 30px; padding: 4px 8px; border-radius: 7px; border: 1px solid var(--r24-border, #39414d); background: var(--r24-surface-2, #2a3039); color: var(--r24-text, #e8edf4); font-size: 12.5px; text-align: left; cursor: pointer; }
.r32-bg-menu-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.r32-bg-menu-btn.is-danger { color: #ffb4ad; border-color: rgba(242,139,130,0.5); }

.panel.r28-panel-v2 .r24-drawer { padding: 8px 10px; gap: 8px; max-height: none; flex: 1 1 auto; min-height: 0; overflow-y: auto; }
.r32-drawer-toolbar { min-height: 30px; padding: 0 2px; align-items: center; gap: 6px; }
.r32-drawer-toolbar .r28-drawer-title { font-size: 13px; font-weight: 650; }
.r32-compact-btn, .r28-btn.r32-compact-btn { min-height: 28px; padding: 3px 9px; font-size: 12.5px; border-radius: 8px; }
.ag-root[data-ui-rev="r24"] .r32-compact-btn, .ag-root[data-ui-rev="r24"] .r28-btn.r32-compact-btn { min-height: 28px; padding: 3px 9px; font-size: 12.5px; border-radius: 8px; }
.r32-status-bar { padding: 4px 8px; border-radius: 9px; background: var(--r24-surface, #232830); border: 1px solid var(--r24-border, #39414d); }
.r32-status-line { display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; }
.r32-status-line .r24-status-title { font-size: 12.5px; font-weight: 650; white-space: nowrap; min-width: 0; overflow: hidden; text-overflow: ellipsis; flex: 0 1 auto; }
.r32-status-line .r24-status-progress { font-size: 12px; white-space: nowrap; min-width: 0; overflow: hidden; text-overflow: ellipsis; flex: 0 1 auto; }
.r32-status-line .r24-chip { font-size: 11.5px; padding: 1px 6px; min-height: 20px; flex-shrink: 0; white-space: nowrap; }
.r32-status-line .r24-conn-chip { font-size: 11.5px; padding: 1px 6px; white-space: nowrap; flex-shrink: 0; }
.r32-status-line .r24-connection-detail, .r32-status-line .r24-upgrade-hint { max-width: 210px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 11.5px; }
.r32-status-line .r24-link-btn { min-height: 26px; padding: 2px 7px; font-size: 12px; white-space: nowrap; flex-shrink: 0; }
.ag-root[data-ui-rev="r24"] .r32-status-line .r24-link-btn { min-height: 26px; padding: 2px 7px; font-size: 12px; white-space: nowrap; flex-shrink: 0; }
.r33-ws-chip { font-size: 11.5px; padding: 2px 7px; min-height: 24px; white-space: nowrap; max-width: 220px; overflow: hidden; text-overflow: ellipsis; }
.r33-ws-chip:disabled, .menu-btn:disabled { opacity: .55; cursor: not-allowed; }
.r33-ws-path { font-family: Consolas, "SFMono-Regular", Menlo, monospace; font-size: 12.5px; line-height: 1.5; padding: 8px 10px; border-radius: 8px; border: 1px solid var(--r24-border, #39414d); background: rgba(0,0,0,.22); word-break: break-all; }
.r32-tabs { display: flex; align-items: center; gap: 4px; padding: 2px; border-radius: 10px; background: var(--r24-surface, #232830); border: 1px solid var(--r24-border, #39414d); min-height: 32px; }
.r32-tabs .r28-btn, .ag-root[data-ui-rev="r24"] .r32-tabs .r28-btn { min-height: 26px; padding: 2px 8px; font-size: 12.5px; border-radius: 7px; background: transparent; border-color: transparent; white-space: nowrap; }
.r32-tabs .r28-btn.is-active, .ag-root[data-ui-rev="r24"] .r32-tabs .r28-btn.is-active { background: var(--r24-accent-soft, rgba(122,167,255,0.16)); color: var(--r24-accent-text, #dbe8ff); border-color: var(--r24-accent, #7aa7ff); }
.r32-tabs .r32-critic-btn { border-color: var(--r24-border, #39414d); background: var(--r24-surface-2, #2a3039); }
.r32-chat-tab-hint { padding: 10px; border-radius: 10px; background: var(--r24-surface, #232830); border: 1px dashed var(--r24-border, #39414d); }
.r32-chat-backbar { display: flex; align-items: center; gap: 6px; padding: 4px 8px; border-bottom: 1px solid var(--r24-border, #39414d); background: var(--r24-surface, #232830); flex-shrink: 0; }
.r32-chat-back-title { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; color: var(--r24-text-secondary, #b7c2d0); }
.r32-wide .r32-chat-backbar { display: none; }

.panel.r28-panel-v2 .r24-primary-card,
.panel.r28-panel-v2 .r28-card,
.panel.r28-panel-v2 .r24-roadmap-view,
.panel.r28-panel-v2 .r24-advanced { padding: 8px 10px; border-radius: 10px; gap: 6px; }
.r24-primary-card[data-primary-action="none"] { display: none; }
.r24-primary-card .r24-primary-head { gap: 6px; align-items: center; }
.r24-primary-card .r24-primary-kicker { font-size: 11px; }
.r24-primary-card .r24-primary-hint { font-size: 12.5px; line-height: 1.5; margin: 0; }
.r24-primary-card .r24-primary-actions { margin-top: 2px; }
.r24-primary-card .r24-btn, .ag-root[data-ui-rev="r24"] .r24-primary-card .r24-btn { min-height: 32px; padding: 5px 11px; font-size: 13px; }
.r24-primary-card .r24-goal-row { display: flex; align-items: center; gap: 6px; }
.r24-primary-card .r24-input { min-height: 32px; font-size: 13px; padding: 4px 8px; }
.r32-goal-chip, .ag-root[data-ui-rev="r24"] .r32-goal-chip { min-height: 28px; padding: 3px 8px; font-size: 12px; white-space: nowrap; }
.r28-feedback-bar { padding: 6px 8px; gap: 6px; font-size: 12.5px; }
.panel.r28-panel-v2 .r28-feedback-bar { padding: 5px 8px; gap: 3px; border-radius: 9px; font-size: 12px; line-height: 1.45; }
.panel.r28-panel-v2 .r28-feedback-head { gap: 5px; }
.panel.r28-panel-v2 .r28-feedback-badge { font-size: 11px; padding: 1px 6px; }
.panel.r28-panel-v2 .r28-feedback-action { font-size: 12px; }
.panel.r28-panel-v2 .r28-feedback-chip { font-size: 11px; padding: 1px 6px; max-width: 170px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.panel.r28-panel-v2 .r28-feedback-time { font-size: 11px; }
.panel.r28-panel-v2 .r28-feedback-summary { font-size: 12.5px; }
.panel.r28-panel-v2 .r28-feedback-next { font-size: 11.5px; }
.panel.r28-panel-v2 .r28-feedback-meta { font-size: 11px; gap: 6px; }
.panel.r28-panel-v2 .r28-feedback-actions { gap: 5px; }
.panel.r28-panel-v2 .r28-feedback-actions .r24-btn { min-height: 26px; padding: 2px 8px; font-size: 12px; }
.panel.r28-panel-v2 .r28-feedback-history-wrap summary { font-size: 11.5px; }
.r24-advanced > summary, .r24-advanced .r24-advanced-summary { min-height: 30px; font-size: 12.5px; }
.r32-fold-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 8px; border: 1px dashed var(--r24-border, #39414d); border-radius: 8px; font-size: 12.5px; color: var(--r24-text-secondary, #b7c2d0); }

.r32-interjection-bar { display: flex; flex-direction: column; gap: 4px; flex-shrink: 0; padding: 5px 8px; border-radius: 10px; background: var(--r24-surface, #232830); border: 1px solid var(--r24-border, #39414d); margin-top: 4px; }
.r32-interjection-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 11.5px; color: var(--r24-text-secondary, #b7c2d0); }
.r32-interjection-ctx { color: var(--r24-text-muted, #93a0b1); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.r32-interjection-row { display: flex; align-items: flex-end; gap: 6px; }
.r32-interjection-row textarea { flex: 1 1 auto; min-height: 32px; max-height: 96px; resize: vertical; padding: 6px 8px; border-radius: 8px; border: 1px solid var(--r24-border, #39414d); background: var(--r24-bg, #1b1f24); color: var(--r24-text, #e8edf4); font: inherit; font-size: 13px; line-height: 1.45; }
.r32-interjection-bar.is-expanded textarea { min-height: 76px; }
.r32-wide .r32-interjection-bar, .r32-chat-view .r32-interjection-bar { display: none; }
.r32-wide .r32-chat-tab-hint { display: none; }

.bubble-text { font-size: 13.5px; line-height: 1.58; max-width: 62ch; }
.bubble.kind-loop_milestone { border-left: 3px solid var(--r24-accent, #7aa7ff); background: var(--r24-surface, #232830); padding: 7px 9px; }
.bubble.kind-loop_milestone .bubble-text { font-size: 13px; }
.bubble.kind-user_interjection { border-left: 3px solid var(--r24-warn, #f0c36d); }
.r32-milestone-collapsed { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.r32-wide .bubble { max-width: 560px; }

@media (prefers-reduced-motion: reduce) {
  .r32-mode-btn { transition: none; }
}
`;

function clampToWindow(x, y) {
  const w = window.innerWidth || 1280;
  const h = window.innerHeight || 800;
  return clampOrbToViewport(x, y, w, h, 42, 42, 6);
}

function applyOrbTransform(el, x, y) {
  if (!el || !el.style) return;
  try {
    el.style.setProperty("--orb-x", `${x}px`);
    el.style.setProperty("--orb-y", `${y}px`);
    el.style.transform = `translate3d(${x}px, ${y}px, 0)`;
  } catch (e) {}
}

function computePanelStyleFor(x, y) {
  const w = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const panelWidth = Math.min(396, w - 20);
  const left = Math.max(10, Math.min(w - panelWidth - 10, x + 20 - panelWidth > 10 ? x + 20 - panelWidth : x - 8));
  const above = y > vh * 0.48;
  const maxBase = Math.min(vh * 0.78, 680, vh - 20);
  if (above) {
    const bottom = Math.max(10, vh - y + 48);
    const maxHeight = Math.max(180, Math.min(maxBase, vh - bottom - 10));
    return { left, width: panelWidth, maxHeight, bottom };
  }
  const top = Math.max(10, Math.min(vh - 220, y + 48));
  const maxHeight = Math.max(180, Math.min(maxBase, vh - top - 10));
  return { left, width: panelWidth, maxHeight, top };
}

function makeRequestId(prefix = "req") {
  try {
    if (typeof crypto !== "undefined" && crypto && typeof crypto.randomUUID === "function") {
      return `${prefix}_${crypto.randomUUID()}`;
    }
  } catch (e) {}
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function orbAnchorFromRect(r) {
  return {
    x: r.left,
    y: r.top,
    width: r.width,
    height: r.height,
    dpr: window.devicePixelRatio || 1,
    screen_x: typeof window.screenX === "number" ? window.screenX : 0,
    screen_y: typeof window.screenY === "number" ? window.screenY : 0,
    viewport_width: window.innerWidth || 0,
    viewport_height: window.innerHeight || 0,
  };
}

function loadUiRev() {
  try {
    const raw = localStorage.getItem(UI_REV_STORAGE_KEY);
    if (raw === "r24" || raw === "legacy") return raw;
  } catch (e) {}
  return "r24";
}

function loadDesignTheme() {
  try {
    const raw = localStorage.getItem("ag-advisor-theme-v2");
    if (raw === "v2" || raw === "legacy" || raw === "light") return raw;
  } catch (e) {}
  return "v2";
}

function loadGlassMode() {
  try {
    if (typeof window !== "undefined" && window.matchMedia && window.matchMedia("(prefers-reduced-transparency: reduce)").matches) {
      return "off";
    }
    const raw = localStorage.getItem("ag-advisor-glass-v2");
    if (raw === "on" || raw === "off") return raw;
  } catch (e) {}
  return "on";
}

function saveOverlayUiPref(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {}
}

function loadOrbPos() {
  try {
    const raw = localStorage.getItem("ag-advisor-overlay-pos-v1");
    if (raw) {
      const parsed = JSON.parse(raw);
      if (typeof parsed.x === "number" && typeof parsed.y === "number") {
        return clampToWindow(parsed.x, parsed.y);
      }
    }
  } catch (e) {}
  return clampToWindow((window.innerWidth || 1280) - 68, (window.innerHeight || 800) - 92);
}

const STREAM_FLUSH_MS = 60;

function upsertMessage(list, incoming) {
  if (!incoming || typeof incoming !== "object") return list;
  const id = incoming.id || incoming.message_id;
  const sourceKey =
    incoming.source_event_id !== undefined && incoming.source_event_id !== null
      ? String(incoming.source_event_id)
      : "";
  const idx = list.findIndex((m) => {
    if (!m) return false;
    if (id && m.id === id) return true;
    return Boolean(
      sourceKey &&
        incoming.kind === "loop_milestone" &&
        m.kind === "loop_milestone" &&
        String(m.source_event_id ?? "") === sourceKey &&
        String(m.milestone_kind || "") === String(incoming.milestone_kind || "")
    );
  });
  if (idx < 0) return [...list, incoming];
  const copy = list.slice();
  const keepId = copy[idx].id || id;
  copy[idx] = { ...copy[idx], ...incoming, id: keepId };
  return copy;
}

const MAX_INLINE_ATTACHMENT_BYTES = 4 * 1024 * 1024;
const ATTACHMENT_CHUNK_CHARS = 1500000;

function formatAttachmentSize(bytes) {
  const value = Number(bytes || 0);
  if (!Number.isFinite(value) || value <= 0) return "";
  if (value < 1024) return `${value}B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)}KB`;
  return `${(value / (1024 * 1024)).toFixed(2)}MB`;
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const idx = raw.indexOf(",");
      resolve(idx >= 0 ? raw.slice(idx + 1) : raw);
    };
    reader.onerror = () => reject(reader.error || new Error("file_read_failed"));
    reader.readAsDataURL(file);
  });
}

function snapshotTurnsToMessages(turns, sid, title) {
  if (!Array.isArray(turns)) return [];
  return turns.map((t, i) => ({
    id: `hist_${sid || "s"}_${i}`,
    role: t && t.role === "user" ? "user" : t && t.role === "system" ? "system" : "gemini",
    kind: t && t.kind ? t.kind : t && t.role === "user" ? "user_input" : "answer",
    text: String((t && (t.text !== undefined ? t.text : t.answer)) || ""),
    streaming: false,
    history_snapshot: true,
    title: title || null,
  }));
}

function normalizeLog(msg) {
  const p = msg && typeof msg.payload === "object" && msg.payload ? msg.payload : msg;
  if (!p || typeof p !== "object") return null;
  if (!p.title && !p.log_type && !p.log_id) return null;
  return {
    log_id: p.log_id || `${Date.now()}-${Math.random()}`,
    advisor_session_id: p.advisor_session_id || msg.advisor_session_id || null,
    task_id: p.task_id || null,
    log_type: p.log_type || "",
    title: p.title || "",
    duration_ms: p.duration_ms || 0,
    detail: p.detail || null,
    created_at: p.created_at || msg.timestamp || new Date().toISOString(),
  };
}

function roleLabel(msg) {
  if (msg.role === "ag") return "AG";
  if (msg.role === "user") return msg.kind === "user_interjection" ? "你 · 插话" : "你";
  if (msg.role === "system") return "系统";
  if (msg.kind === "loop_milestone") return "Gemini · 里程碑";
  if (msg.kind === "thinking") return "Gemini · 思考";
  if (msg.kind === "verdict" || msg.kind === "verdict_rejected") return "Gemini · 裁决";
  if (msg.kind === "shadow_hint") return "Gemini · 影子预审";
  return "Gemini";
}

const R22_MODEL_FALLBACK_OPTIONS = ["Auto", "Helium", "Neon", "Carbon"];
const THINKING_PRESET_OPTIONS = ["off", "on", "low", "medium", "high"];

function cleanUiString(value) {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function cleanUiList(value) {
  if (!Array.isArray(value)) return [];
  const out = [];
  for (const item of value) {
    const text = cleanUiString(item);
    if (text && !out.includes(text)) out.push(text);
    if (out.length >= 24) break;
  }
  return out;
}

function normalizeUiState(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const controls = src.controls && typeof src.controls === "object" ? src.controls : {};
  return {
    available: Boolean(src.available),
    model: cleanUiString(src.model),
    models: cleanUiList(src.models),
    available_models: cleanUiList(src.available_models),
    recommended_model: cleanUiString(src.recommended_model),
    recommended_thinking: cleanUiString(src.recommended_thinking),
    model_auto_promoted: Boolean(src.model_auto_promoted),
    model_policy_reason: cleanUiString(src.model_policy_reason),
    thinking: cleanUiString(src.thinking),
    thinking_options: cleanUiList(src.thinking_options),
    controls: { model: Boolean(controls.model), thinking: Boolean(controls.thinking) },
    error: cleanUiString(src.error),
    requested_model: cleanUiString(src.requested_model),
    requested_thinking: cleanUiString(src.requested_thinking),
    updated_at: cleanUiString(src.updated_at),
    options_inspected: Boolean(src.options_inspected),
    unavailable_model_notice: cleanUiString(src.unavailable_model_notice),
    bypass_disallowed:
      src.bypass_disallowed === undefined ? true : Boolean(src.bypass_disallowed),
  };
}

function uiHasDiscoveredOptions(ui) {
  return Boolean(
    ui && (ui.options_inspected || ui.available || (ui.models && ui.models.length) || (ui.thinking_options && ui.thinking_options.length))
  );
}

function modelChoiceValues(ui) {
  const out = [];
  const add = (value) => {
    const text = cleanUiString(value);
    if (text && !out.includes(text)) out.push(text);
  };
  const discovered = [
    ...((ui && ui.available_models) || []),
    ...((ui && ui.models) || []),
  ];
  if (uiHasDiscoveredOptions(ui) && discovered.length) {
    // Only advertise models that the Gemini web UI actually lists.
    for (const m of discovered) add(m);
    if (ui.model && out.includes(ui.model)) add(ui.model);
    if (ui.requested_model && out.includes(ui.requested_model)) add(ui.requested_model);
    if (ui.recommended_model && discovered.some((m) => String(m).toLowerCase() === String(ui.recommended_model).toLowerCase())) {
      add(ui.recommended_model);
    }
    return out.length ? out : ["Neon"];
  }
  for (const value of [ui.model, ui.requested_model, ui.recommended_model, ...discovered, ...R22_MODEL_FALLBACK_OPTIONS]) {
    add(value);
  }
  return out.length ? out : ["Neon"];
}

function thinkingChoiceValues(ui) {
  const out = [];
  const add = (value) => {
    const text = cleanUiString(value);
    if (text && !out.includes(text)) out.push(text);
  };
  if (uiHasDiscoveredOptions(ui)) {
    for (const t of ui.thinking_options || []) add(t);
    add(ui.thinking);
    return out;
  }
  for (const value of [
    ui.thinking,
    ui.requested_thinking,
    ...(ui.thinking_options || []),
    ...THINKING_PRESET_OPTIONS,
  ]) {
    add(value);
  }
  return out;
}

function uiCarbonUnavailableNotice(ui) {
  if (!ui) return "";
  if (ui.unavailable_model_notice) return ui.unavailable_model_notice;
  if (!uiHasDiscoveredOptions(ui)) return "";
  const models = Array.isArray(ui.models) ? ui.models : [];
  const hasCarbon = models.some((m) => /carbon/i.test(String(m || "")));
  if (hasCarbon) return "";
  const wantsCarbon = /carbon/i.test(String(ui.requested_model || ""));
  if (wantsCarbon || models.length > 0) {
    return "Carbon 未在当前账号可用选项中提供（需要对应订阅/开通）；不会绕过任何订阅限制";
  }
  return "";
}

function renderMarkdownInline(tokens, keyPrefix) {
  return (tokens || []).map((t, idx) => {
    const key = `${keyPrefix}-${idx}`;
    if (!t) return null;
    if (t.type === "code") {
      return (
        <code className="md-inline-code" key={key}>
          {t.value}
        </code>
      );
    }
    if (t.type === "bold") {
      return <strong key={key}>{renderMarkdownInline(t.children, key)}</strong>;
    }
    if (t.type === "italic") {
      return <em key={key}>{renderMarkdownInline(t.children, key)}</em>;
    }
    if (t.type === "strike") {
      return <del key={key}>{renderMarkdownInline(t.children, key)}</del>;
    }
    if (t.type === "link") {
      return (
        <a
          className="md-link"
          key={key}
          href={t.href}
          target="_blank"
          rel="noopener noreferrer"
        >
          {renderMarkdownInline(t.children, key)}
        </a>
      );
    }
    return <React.Fragment key={key}>{t.value}</React.Fragment>;
  });
}

function renderMarkdownBlocks(blocks) {
  return (blocks || []).map((b, idx) => {
    const key = `md-${idx}`;
    if (!b) return null;
    if (b.type === "code") {
      return (
        <React.Fragment key={key}>
          {b.language ? <div className="md-code-lang">{b.language}</div> : null}
          <pre className="bubble-code">{b.text}</pre>
        </React.Fragment>
      );
    }
    if (b.type === "heading") {
      const level = Math.max(1, Math.min(6, Number(b.level) || 1));
      const Tag = `h${level}`;
      return (
        <Tag className={`md-h md-h${level}`} key={key}>
          {renderMarkdownInline(b.inline, key)}
        </Tag>
      );
    }
    if (b.type === "list") {
      const Tag = b.ordered ? "ol" : "ul";
      return (
        <Tag className="md-list" key={key}>
          {(b.items || []).map((item, i) => (
            <li key={`${key}-${i}`}>{renderMarkdownInline(item, `${key}-${i}`)}</li>
          ))}
        </Tag>
      );
    }
    if (b.type === "blockquote") {
      return (
        <blockquote className="md-quote" key={key}>
          {renderMarkdownInline(b.inline, key)}
        </blockquote>
      );
    }
    if (b.type === "hr") {
      return <hr className="md-hr" key={key} />;
    }
    if (b.type === "table") {
      return (
        <table className="md-table" key={key}>
          <thead>
            <tr>
              {(b.header || []).map((cell, i) => (
                <th key={`${key}-h-${i}`}>{renderMarkdownInline(cell, `${key}-h-${i}`)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {(b.rows || []).map((row, r) => (
              <tr key={`${key}-r-${r}`}>
                {(row || []).map((cell, c) => (
                  <td key={`${key}-r-${r}-${c}`}>
                    {renderMarkdownInline(cell, `${key}-r-${r}-${c}`)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      );
    }
    return (
      <div className="md-p" key={key}>
        {renderMarkdownInline(b.inline, key)}
      </div>
    );
  });
}

function renderMessageBody(text) {
  const raw = String(text || "");
  if (!raw) return null;
  try {
    const blocks = parseMarkdownBlocks(raw);
    if (blocks.length) return renderMarkdownBlocks(blocks);
    return renderMarkdownInline(parseInlineTokens(raw), "inline");
  } catch (e) {
    // Fail closed to inert escaped text (React escapes strings).
    return raw;
  }
}

function formatModelBadge(msg) {
  if (!msg || typeof msg !== "object") return "";
  if (msg.role !== "gemini") return "";
  const model = typeof msg.model === "string" ? msg.model.trim() : "";
  const thinking = typeof msg.thinking_level === "string" ? msg.thinking_level.trim() : "";
  if (!model && !thinking) return "";
  if (model && thinking) return `${model} · 思考 ${thinkingLabel(thinking)}`;
  if (model) return model;
  return `思考 ${thinkingLabel(thinking)}`;
}

function thinkingLabel(value) {
  const key = String(value || "").toLowerCase();
  if (key === "off") return "关闭";
  if (key === "on") return "开启";
  if (key === "low") return "低";
  if (key === "medium") return "中";
  if (key === "high") return "高";
  return String(value || "");
}

function normalizePolicy(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const rules = Array.isArray(src.rules) ? src.rules : [];
  return {
    rules,
    custom_count: Number.isFinite(Number(src.custom_count)) ? Number(src.custom_count) : rules.length,
    builtin_read_only_tools: Array.isArray(src.builtin_read_only_tools) ? src.builtin_read_only_tools : [],
    write_tools: Array.isArray(src.write_tools) ? src.write_tools : [],
  };
}

function normalizeGrants(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((g) => g && typeof g === "object" && (g.key || g.kind || g.prefix))
    .map((g) => ({
      key: String(g.key || ""),
      kind: g.kind === "prefix" ? "prefix" : "exact",
      prefix: typeof g.prefix === "string" ? g.prefix : null,
      label: typeof g.label === "string" ? g.label : "",
      remaining_bytes: Number(g.remaining_bytes || 0),
      max_uses: Number(g.max_uses || 0),
      uses: Number(g.uses || 0),
      expires_at: g.expires_at || null,
    }))
    .slice(0, 20);
}

function renderMessageBodyLegacy(text) {
  const raw = String(text || "");
  if (!raw.includes("```")) return raw;
  const segments = raw.split("```");
  if (segments.length === 1) return raw;
  return segments.map((seg, idx) => {
    if (idx % 2 === 1) {
      const withoutLang = seg.replace(/^[^\n]*\n/, "");
      return (
        <pre className="bubble-code" key={`code-${idx}`}>
          {withoutLang}
        </pre>
      );
    }
    return <React.Fragment key={`text-${idx}`}>{seg}</React.Fragment>;
  });
}

function detectAgSessionFromDom() {
  try {
    const match = String(window.location.pathname || "").match(/\/c\/([A-Za-z0-9_-]+)/);
    if (match && match[1]) return match[1];
  } catch (e) {}
  try {
    const selectors = [
      '[data-conversation-id][aria-selected="true"]',
      '[data-conversation-id].active',
      '[data-cascade-id].active',
      '[data-testid="conversation-view"][data-conversation-id]',
      '[data-conversation-id][data-state="open"]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el) {
        const id = el.getAttribute("data-conversation-id") || el.getAttribute("data-cascade-id");
        if (id) return id;
      }
    }
  } catch (e) {}
  return null;
}

const INPUT_MIN_HEIGHT = 38;
const INPUT_MAX_HEIGHT = 110;

function isPlainTypingKey(ev, composing) {
  if (!ev || composing) return false;
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return false;
  const key = ev.key;
  if (typeof key !== "string" || key.length !== 1) return false;
  if (key === "Escape" || key === "Tab" || key === "Enter") return false;
  return true;
}

function estimateInputLines(value, width) {
  const text = String(value || "");
  const contentWidth = Math.max(24, (Number(width) || 300) - 4);
  const paragraphs = text.split("\n");
  let total = 0;
  for (let p = 0; p < paragraphs.length; p++) {
    const line = paragraphs[p];
    if (!line) {
      total += 1;
      continue;
    }
    let px = 0;
    for (let i = 0; i < line.length; i++) {
      const code = line.charCodeAt(i);
      const wide =
        (code >= 0x1100 && code <= 0x115f) ||
        (code >= 0x2e80 && code <= 0xa4cf) ||
        (code >= 0xac00 && code <= 0xd7a3) ||
        (code >= 0xf900 && code <= 0xfaff) ||
        (code >= 0xfe30 && code <= 0xfe4f) ||
        (code >= 0xff00 && code <= 0xff60) ||
        (code >= 0xffe0 && code <= 0xffe6);
      px += wide ? 13 : 7.2;
    }
    total += Math.max(1, Math.ceil(px / contentWidth));
  }
  return total || 1;
}

const MessageStream = React.memo(function MessageStream({
  messages,
  logsByTask,
  hasSession,
  expandedAudit,
  expandedThinking,
  onToggleAudit,
  onToggleThinking,
  onCopyText,
  onBubbleContextMenu,
  streamScrollRef,
}) {
  const [expandedMilestones, setExpandedMilestones] = React.useState({});
  return (
    <div className="bubble-stream" ref={streamScrollRef}>
      {messages.length === 0 && (
        <div className="bubble role-system">
          {hasSession
            ? "暂无会话气泡。AG 推送任务或 Gemini 回复将实时显示在这里。"
            : "等待 Antigravity 会话活动… 在左键输入框可直接发给 Gemini 或让 AG 转发。"}
        </div>
      )}
      {messages.map((m, idx) => {
        if (!m || typeof m !== "object") return null;
        const id = m.id || m.message_id || `m-${idx}`;
        const roleClass = `role-${m.role || "system"}`;
        const kindClass = m.kind ? `kind-${m.kind}` : "";
        const taskLogs = m.task_id && logsByTask[m.task_id] ? logsByTask[m.task_id].slice(-6) : [];
        const auditOpen = !!expandedAudit[id];
        const messageText = String(m.text || "");
        const isThinking = m.role === "gemini" && m.kind === "thinking";
        const thinkingOpen = !!expandedThinking[id];
        const thinkingCollapsed = isThinking && !m.streaming && !thinkingOpen;
        const canCopy = !!messageText.trim() && !thinkingCollapsed && m.role !== "system";
        const errorKind = m.kind === "error" ? "kind-error" : "";
        const tsText = formatMessageTimestamp(
          m.created_at ?? m.timestamp ?? m.updated_at ?? m.time
        );
        const modelBadge = formatModelBadge(m);
        return (
          <div
            key={id}
            className={`bubble ${roleClass} ${kindClass} ${errorKind} ${thinkingCollapsed ? "is-collapsed" : ""} ${m.streaming ? "streaming" : ""}`}
            data-message-id={id}
            onContextMenu={(ev) => {
              if (typeof onBubbleContextMenu !== "function") return;
              ev.preventDefault();
              ev.stopPropagation();
              onBubbleContextMenu(ev, m, id);
            }}
          >
            <div className="bubble-head">
              {isThinking && !m.streaming ? (
                <button
                  type="button"
                  className="thinking-capsule"
                  aria-expanded={thinkingOpen}
                  onClick={() => onToggleThinking(id)}
                >
                  {thinkingOpen ? "思考过程 · 点击收起 ▴" : "思考过程 · 点击展开 ▾"}
                  {!thinkingOpen && messageText.length > 0 ? ` · ${messageText.length} 字` : ""}
                </button>
              ) : (
                <span className="bubble-tag">
                  {roleLabel(m)}
                  {m.verdict ? ` · ${m.verdict}` : ""}
                  {m.cached ? " · CACHED" : ""}
                </span>
              )}
              <div className="bubble-head-actions">
                <div className="bubble-meta-right">
                  {modelBadge ? (
                    <span className="bubble-model-badge" title="实际模型与思考强度">
                      {modelBadge}
                    </span>
                  ) : null}
                  {tsText ? (
                    <span className="bubble-ts" title="消息时间（精确到秒）">
                      {tsText}
                    </span>
                  ) : null}
                </div>
                {canCopy && (
                  <button
                    type="button"
                    className="bubble-copy-btn"
                    title="复制内容"
                    aria-label="复制内容"
                    onClick={() => onCopyText(messageText)}
                  >
                    复制
                  </button>
                )}
                {isThinking && m.streaming && (
                  <button
                    type="button"
                    className="bubble-toggle"
                    onClick={() => onToggleThinking(id)}
                  >
                    {thinkingOpen ? "收起思考 ▴" : "展开思考 ▾"}
                  </button>
                )}
                {m.kind === "loop_milestone" && (
                  <button
                    type="button"
                    className="bubble-toggle"
                    aria-expanded={!!expandedMilestones[id]}
                    onClick={() =>
                      setExpandedMilestones((prev) => ({ ...prev, [id]: !prev[id] }))
                    }
                  >
                    {expandedMilestones[id] ? "收起摘要 ▴" : "展开摘要 ▾"}
                  </button>
                )}
                {taskLogs.length > 0 && (
                  <button
                    type="button"
                    className="audit-toggle"
                    onClick={() => onToggleAudit(id)}
                  >
                    处理轨迹 {auditOpen ? "▴" : "▾"} ({taskLogs.length})
                  </button>
                )}
              </div>
            </div>
            {!thinkingCollapsed && (
              <div
                className={`bubble-text ${isThinking && m.streaming && !thinkingOpen && messageText.length > 280 ? "clamped" : ""} ${
                  m.kind === "loop_milestone" && !expandedMilestones[id] ? "r32-milestone-collapsed" : ""
                }`}
              >
                {renderMessageBody(messageText)}
              </div>
            )}
            {auditOpen && taskLogs.length > 0 && (
              <div className="audit-list">
                {taskLogs.map((log, i) => (
                  <div className="audit-item" key={log.log_id || `${id}-log-${i}`}>
                    <span>
                      {log.log_type ? `[${log.log_type}] ` : ""}
                      {log.title || ""}
                    </span>
                    <span>{log.duration_ms ? `${log.duration_ms}ms` : ""}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
});

function autoSubmitModeLabel(mode) {
  if (mode === "safe_auto") return "安全自动";
  if (mode === "full_auto" || mode === "auto") return "全自动";
  if (mode === "off") return "关闭";
  if (mode === "paused") return "暂停";
  if (mode === "key_only") return "仅关键";
  return "安全自动";
}

function handoffStateLabel(state) {
  const key = String(state || "").toUpperCase();
  const labels = {
    PENDING_DEBOUNCE: "等待合并",
    PACKAGING: "打包中",
    QUEUED: "排队中",
    DISPATCHED: "已派发",
    SUBMITTED: "已提交",
    GEMINI_READING: "Gemini 读取中",
    VERDICT_SUBMITTED: "结论已提交",
    DELIVERED_TO_AG: "已交付",
    SUPERSEDED: "已合并",
    RETRY_WAIT: "重试等待",
    NEEDS_MANUAL: "需人工",
    BLOCKED_BY_KILL_SWITCH: "已急停",
  };
  return labels[key] || key || "";
}

const PanelHeader = React.memo(function PanelHeader({
  lamp,
  statusText,
  autoSubmitMode,
  modeText,
  pausedWrites,
  handoffState,
  handoffStateText,
  handoffReason,
  onTogglePausedWrites,
  onCycleMode,
  panelPinned,
  onTogglePin,
  onClose,
  workspaceView,
  onWorkspaceClick,
  isOverlayProxy,
  webWindowLabel,
  onToggleWebWindow,
  onOpenLoginWindow,
  historyOpen,
  onToggleHistory,
  headerMenuOpen,
  onToggleHeaderMenu,
  onCloseHeaderMenu,
}) {
  const modeTitle = `Hooks 自动模式：${modeText}${handoffState ? ` · 最近交接：${handoffStateText}${handoffReason ? `（${handoffReason}）` : ""}` : ""}（点击切换）`;
  const runHeaderItem = (fn) => () => {
    try {
      if (typeof fn === "function") fn();
    } finally {
      if (typeof onCloseHeaderMenu === "function") onCloseHeaderMenu();
    }
  };
  return (
    <div className="panel-header">
      <div className="panel-brand">
        <span
          className={`panel-lamp lamp-${String(lamp || "IDLE").toLowerCase()}`}
        />
        <span className="panel-title">Advisor</span>
        <span className="panel-status" title={statusText}>
          {statusText}
        </span>
        {workspaceView && (
          <button
            type="button"
            className="web-window-btn r33-ws-chip"
            data-action="workspace-add-current-panel"
            data-workspace-status={workspaceView.status}
            disabled={!workspaceView.canConfirm}
            title={`${workspaceView.path || "当前会话未绑定工作区"} · ${
              workspaceView.disabledReason || workspaceView.label
            }`}
            onClick={onWorkspaceClick}
          >
            {`工作区：${workspaceView.label}`}
          </button>
        )}
        {pausedWrites && (
          <span className="handoff-state-chip state-paused" title="急停已开启">
            已急停
          </span>
        )}
      </div>
      <div className="panel-header-actions">
        <button
          type="button"
          className="web-window-btn header-menu-btn"
          title="更多操作"
          aria-label="更多操作"
          aria-haspopup="menu"
          aria-expanded={Boolean(headerMenuOpen)}
          onClick={onToggleHeaderMenu}
        >
          ⋯
        </button>
        <button
          type="button"
          className="panel-close"
          title="收起面板"
          onClick={onClose}
        >
          ×
        </button>
      </div>
      {headerMenuOpen && (
        <div
          className="header-menu"
          role="menu"
          aria-label="更多操作菜单"
          onPointerDown={(e) => e.stopPropagation()}
        >
          <button
            type="button"
            role="menuitem"
            className="menu-btn web-window-btn history-toggle-btn"
            title="历史会话"
            aria-label="历史会话"
            aria-pressed={Boolean(historyOpen)}
            onClick={runHeaderItem(onToggleHistory)}
          >
            历史
          </button>
          {isOverlayProxy && (
            <button
              type="button"
              role="menuitem"
              className="menu-btn web-window-btn login-window-btn"
              data-action="open-login-window"
              title="自动呼出浏览器窗口，用于手动登录 Google/Gemini"
              onClick={runHeaderItem(onOpenLoginWindow)}
            >
              登录
            </button>
          )}
          {isOverlayProxy && (
            <button
              type="button"
              role="menuitem"
              className="menu-btn web-window-btn"
              title={webWindowLabel}
              onClick={runHeaderItem(onToggleWebWindow)}
            >
              {webWindowLabel}
            </button>
          )}
          <div className="menu-sep" />
          <button
            type="button"
            role="menuitem"
            className={`menu-btn panel-chip mode-chip chip-${autoSubmitMode || "safe_auto"}`}
            title={modeTitle}
            onClick={runHeaderItem(onCycleMode)}
          >
            Hooks 模式：{modeText}
          </button>
          {handoffState && (
            <span
              className={`menu-meta handoff-state-chip state-${String(handoffState).toLowerCase()}`}
              title={handoffReason || handoffState}
            >
              最近交接：{handoffStateText}
            </span>
          )}
          <div className="menu-sep" />
          <button
            type="button"
            role="menuitem"
            className={`menu-btn kill-switch-btn ${pausedWrites ? "is-paused" : ""}`}
            title={pausedWrites ? "急停已开启：点击解除" : "急停：立即阻断全部自动交接"}
            aria-label="急停开关"
            aria-pressed={pausedWrites}
            onClick={runHeaderItem(onTogglePausedWrites)}
          >
            {pausedWrites ? "已急停（点击解除）" : "急停"}
          </button>
          <button
            type="button"
            role="menuitem"
            className={`menu-btn panel-pin-btn ${panelPinned ? "is-pinned" : ""}`}
            title={panelPinned ? "取消固定（恢复半透明）" : "固定面板（保持不透明）"}
            aria-label="固定面板"
            aria-pressed={panelPinned}
            onClick={runHeaderItem(onTogglePin)}
          >
            {panelPinned ? "📌 已固定" : "📌 固定面板"}
          </button>
        </div>
      )}
    </div>
  );
});

const Composer = React.memo(function Composer({
  panelOpen,
  inputOpen,
  inputRef,
  inputHistory,
  onSubmit,
  onOpenContextMenu,
  showToast,
  draftRef,
  apiRef,
  streaming,
  stopPending,
  onStopGeneration,
  attachments,
  onPickFiles,
  onRemoveAttachment,
}) {
  const [inputText, setInputText] = useState(() => {
    const draft = draftRef && draftRef.current ? draftRef.current : null;
    return draft ? String(draft.text || "") : "";
  });
  const [inputMode, setInputMode] = useState(() => {
    const draft = draftRef && draftRef.current ? draftRef.current : null;
    return draft && draft.mode === "ag" ? "ag" : "gemini";
  });
  const [historyPos, setHistoryPos] = useState(-1);
  const fileInputRef = useRef(null);
  const [dragOver, setDragOver] = useState(false);
  const attachmentList = Array.isArray(attachments) ? attachments : [];
  const uploadsPending = attachmentList.some((a) => a && a.status === "uploading");

  const mirrorRef = useRef(null);
  const composingRef = useRef(false);
  const lastHeightRef = useRef(0);
  const mirrorWidthRef = useRef(0);
  const valueRef = useRef(inputText);
  const prevValueRef = useRef(inputText);
  const lastEstimateRef = useRef(null);
  valueRef.current = inputText;

  const setDraftText = useCallback(
    (next) => {
      if (draftRef && draftRef.current) draftRef.current.text = next;
    },
    [draftRef]
  );

  const setDraftMode = useCallback(
    (next) => {
      if (draftRef && draftRef.current) draftRef.current.mode = next;
    },
    [draftRef]
  );

  const measureTextarea = useCallback(
    (value) => {
      const el = inputRef.current;
      const mirror = mirrorRef.current;
      if (!el || !mirror) return;
      if (!panelOpen || !inputOpen || composingRef.current) return;
      const width = mirrorWidthRef.current;
      if (!width) return;
      const text = String(value || "");
      mirror.textContent = text ? text + "\u200b" : "\u200b";
      const rawHeight = mirror.scrollHeight;
      const nextHeight = Math.min(INPUT_MAX_HEIGHT, Math.max(INPUT_MIN_HEIGHT, rawHeight));
      const prevHeight = lastHeightRef.current;
      if (!prevHeight || Math.abs(nextHeight - prevHeight) >= 2) {
        try {
          el.style.height = `${nextHeight}px`;
        } catch (e) {}
        lastHeightRef.current = nextHeight;
      }
      lastEstimateRef.current = estimateInputLines(text, width);
    },
    [inputRef, panelOpen, inputOpen]
  );

  const syncMirrorWidth = useCallback(() => {
    const el = inputRef.current;
    const mirror = mirrorRef.current;
    if (!el || !mirror) return;
    let width = 0;
    try {
      width = el.clientWidth;
    } catch (e) {}
    if (!width || width < 1) return;
    if (mirrorWidthRef.current !== width) {
      mirrorWidthRef.current = width;
      mirror.style.width = `${width}px`;
      lastEstimateRef.current = null;
      measureTextarea(valueRef.current);
    }
  }, [inputRef, measureTextarea]);

  useEffect(() => {
    if (!panelOpen || !inputOpen) return undefined;
    syncMirrorWidth();
    let observer = null;
    const el = inputRef.current;
    if (typeof ResizeObserver !== "undefined" && el) {
      try {
        observer = new ResizeObserver(() => syncMirrorWidth());
        observer.observe(el);
      } catch (e) {
        observer = null;
      }
    }
    window.addEventListener("resize", syncMirrorWidth);
    return () => {
      window.removeEventListener("resize", syncMirrorWidth);
      try {
        if (observer) observer.disconnect();
      } catch (e) {}
    };
  }, [panelOpen, inputOpen, inputRef, syncMirrorWidth]);

  useEffect(() => {
    valueRef.current = inputText;
    if (!panelOpen || !inputOpen || composingRef.current) {
      prevValueRef.current = inputText;
      return;
    }
    const prev = prevValueRef.current;
    prevValueRef.current = inputText;
    if (prev === inputText) return;
    const width = mirrorWidthRef.current;
    if (!width) {
      syncMirrorWidth();
      return;
    }
    const prevLines = lastEstimateRef.current;
    const nextLines = estimateInputLines(inputText, width);
    const newlineChanged =
      (prev.match(/\n/g) || []).length !== (inputText.match(/\n/g) || []).length;
    const cleared = !inputText || !prev;
    if (cleared || newlineChanged || prevLines === null || nextLines !== prevLines) {
      measureTextarea(inputText);
    }
  }, [inputText, panelOpen, inputOpen, measureTextarea, syncMirrorWidth]);

  const restoreInputSelection = (start, end) => {
    const el = inputRef.current;
    if (!el) return;
    try {
      el.focus();
      const len = String(el.value || "").length;
      const s = Math.max(0, Math.min(len, Number.isFinite(start) ? start : len));
      const e = Math.max(s, Math.min(len, Number.isFinite(end) ? end : s));
      el.setSelectionRange(s, e);
    } catch (err) {}
  };

  const applyInputEdit = (nextText, caret) => {
    setInputText(nextText);
    setDraftText(nextText);
    requestAnimationFrame(() => {
      requestAnimationFrame(() => restoreInputSelection(caret, caret));
    });
  };

  const navigateHistory = (direction) => {
    if (!inputHistory.length) return;
    let next = historyPos;
    if (direction < 0) {
      next = historyPos < 0 ? inputHistory.length - 1 : Math.max(0, historyPos - 1);
    } else if (historyPos >= 0) {
      next = historyPos + 1;
    } else {
      return;
    }
    if (next >= inputHistory.length) {
      setHistoryPos(-1);
      setInputText("");
      setDraftText("");
      return;
    }
    setHistoryPos(next);
    const value = inputHistory[next];
    setInputText(value);
    setDraftText(value);
  };

  const submitInput = () => {
    const text = inputText.trim();
    if (uploadsPending) {
      showToast("附件上传中，请稍候");
      return;
    }
    if (!text) return;
    const ok = onSubmit(text, inputMode);
    if (!ok) return;
    setInputText("");
    setDraftText("");
    setHistoryPos(-1);
  };

  const handleFileInputChange = (ev) => {
    const files = ev && ev.target && ev.target.files ? Array.from(ev.target.files) : [];
    if (files.length && onPickFiles) onPickFiles(files);
    try {
      if (ev && ev.target) ev.target.value = "";
    } catch (e) {}
  };

  const handlePasteFiles = (ev) => {
    const items =
      ev && ev.clipboardData && ev.clipboardData.items ? Array.from(ev.clipboardData.items) : [];
    const files = [];
    for (const item of items) {
      if (!item || item.kind !== "file") continue;
      try {
        const file = item.getAsFile();
        if (file) files.push(file);
      } catch (e) {}
    }
    if (files.length) {
      ev.preventDefault();
      if (onPickFiles) onPickFiles(files);
    }
  };

  const handleDropFiles = (ev) => {
    const files =
      ev && ev.dataTransfer && ev.dataTransfer.files ? Array.from(ev.dataTransfer.files) : [];
    setDragOver(false);
    if (files.length) {
      ev.preventDefault();
      if (onPickFiles) onPickFiles(files);
    }
  };

  const handleDragOver = (ev) => {
    if (!ev || !ev.dataTransfer) return;
    const types = Array.from(ev.dataTransfer.types || []);
    if (types.includes("Files")) {
      ev.preventDefault();
      ev.dataTransfer.dropEffect = "copy";
      if (!dragOver) setDragOver(true);
    }
  };

  const openInputContextMenu = (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    const el = inputRef.current;
    if (!el) return;
    const len = String(el.value || "").length;
    let start = typeof el.selectionStart === "number" ? el.selectionStart : 0;
    let end = typeof el.selectionEnd === "number" ? el.selectionEnd : start;
    start = Math.max(0, Math.min(len, Number.isFinite(start) ? start : 0));
    end = Math.max(start, Math.min(len, Number.isFinite(end) ? end : start));
    try {
      el.focus();
    } catch (err) {}
    const w = window.innerWidth || 1280;
    const h = window.innerHeight || 800;
    const x = Math.max(8, Math.min(ev.clientX, w - 168));
    const y = Math.max(8, Math.min(ev.clientY, h - 128));
    onOpenContextMenu({ x, y, start, end, hasSelection: end > start });
  };

  const handleContextAction = async (action, menuState) => {
    const el = inputRef.current;
    if (!el || !menuState) return;
    try {
      el.focus();
    } catch (err) {}

    const readRange = (allowMenuFallback) => {
      const len = String(valueRef.current || "").length;
      let start = typeof el.selectionStart === "number" ? el.selectionStart : NaN;
      let end = typeof el.selectionEnd === "number" ? el.selectionEnd : NaN;
      if (allowMenuFallback && start === end && menuState.hasSelection) {
        start = menuState.start;
        end = menuState.end;
      }
      if (!Number.isFinite(start)) start = Number.isFinite(menuState.start) ? menuState.start : 0;
      if (!Number.isFinite(end)) end = start;
      start = Math.max(0, Math.min(len, start));
      end = Math.max(start, Math.min(len, end));
      return { start, end };
    };

    if (action === "copy" || action === "cut") {
      const range = readRange(true);
      const value = String(valueRef.current || "");
      const selected = value.slice(range.start, range.end);
      if (!selected) return;
      let copied = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(selected);
          copied = true;
        }
      } catch (err) {}
      if (!copied) {
        try {
          el.focus();
          el.setSelectionRange(range.start, range.end);
          copied = document.execCommand("copy");
        } catch (err) {}
      }
      if (!copied) {
        showToast("复制失败，请按 Ctrl+C");
        return;
      }
      if (action === "cut") {
        const nextText = value.slice(0, range.start) + value.slice(range.end);
        applyInputEdit(nextText, range.start);
      } else {
        try {
          el.focus();
          el.setSelectionRange(range.start, range.end);
        } catch (err) {}
      }
      return;
    }

    if (action === "paste") {
      let pasted = "";
      let hasPasted = false;
      try {
        if (navigator.clipboard && navigator.clipboard.readText) {
          pasted = await navigator.clipboard.readText();
          hasPasted = true;
        }
      } catch (err) {}
      if (!hasPasted) {
        const fallbackRange = readRange(true);
        try {
          el.focus();
          el.setSelectionRange(fallbackRange.start, fallbackRange.end);
          hasPasted = document.execCommand("paste");
        } catch (err) {}
        if (hasPasted) {
          setTimeout(() => {
            const cur = inputRef.current;
            if (!cur) return;
            const nextValue = cur.value;
            setInputText(nextValue);
            setDraftText(nextValue);
          }, 0);
          return;
        }
      }
      if (!hasPasted) {
        showToast("无法读取剪贴板，请按 Ctrl+V 粘贴");
        return;
      }
      const insert = String(pasted || "");
      if (!insert) return;
      const value = String(valueRef.current || "");
      const range = readRange(true);
      const nextText = value.slice(0, range.start) + insert + value.slice(range.end);
      applyInputEdit(nextText, range.start + insert.length);
    }
  };

  const setTextFromExternal = (nextText) => {
    const value = String(nextText ?? "");
    setInputText(value);
    setDraftText(value);
    setHistoryPos(-1);
    requestAnimationFrame(() => {
      try {
        restoreInputSelection(value.length, value.length);
      } catch (err) {}
    });
  };

  useEffect(() => {
    if (!apiRef) return undefined;
    apiRef.current = { handleContextAction, setText: setTextFromExternal };
    return () => {
      if (
        apiRef.current &&
        (apiRef.current.handleContextAction === handleContextAction ||
          apiRef.current.setText === setTextFromExternal)
      ) {
        apiRef.current = null;
      }
    };
  });

  const onCompositionEnd = (ev) => {
    composingRef.current = false;
    const nextValue = ev && ev.target ? ev.target.value : valueRef.current;
    lastEstimateRef.current = estimateInputLines(nextValue, mirrorWidthRef.current || 300);
    measureTextarea(nextValue);
  };

  return (
    <div
      className={`composer ${dragOver ? "is-dragover" : ""}`}
      onDragOver={handleDragOver}
      onDragLeave={() => setDragOver(false)}
      onDrop={handleDropFiles}
    >
      <input
        ref={fileInputRef}
        type="file"
        multiple
        style={{ display: "none" }}
        onChange={handleFileInputChange}
      />
      {attachmentList.length > 0 && (
        <div className="composer-attachments">
          {attachmentList.map((att) => (
            <span
              key={att.id}
              className={`attachment-chip ${
                att.status === "error" ? "is-error" : att.status === "uploaded" ? "is-uploaded" : ""
              }`}
              title={att.error || att.name}
            >
              <span className="attachment-chip-name">
                {att.name} ·{" "}
                {att.status === "uploading"
                  ? "上传中…"
                  : att.status === "uploaded"
                  ? "已上传"
                  : att.status === "error"
                  ? `失败：${att.error || "未知错误"}`
                  : formatAttachmentSize(att.size_bytes)}
              </span>
              <button
                type="button"
                className="attachment-chip-remove"
                title="移除附件"
                onClick={() => onRemoveAttachment && onRemoveAttachment(att.id)}
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      <div className="composer-row">
        <textarea
          ref={inputRef}
          className="input-box"
          rows={1}
          value={inputText}
          placeholder={inputMode === "gemini" ? "输入追问，发送给 Gemini…" : "输入要求，让 AG 转发…"}
          onChange={(e) => {
            const next = e.target.value;
            setInputText(next);
            setDraftText(next);
            setHistoryPos(-1);
          }}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={onCompositionEnd}
          onContextMenu={openInputContextMenu}
          onPaste={handlePasteFiles}
          onKeyDown={(e) => {
            const composing = composingRef.current || (e.nativeEvent && e.nativeEvent.isComposing);
            if (e.key === "ArrowUp" && !e.shiftKey && !composing && (inputText === "" || historyPos >= 0)) {
              e.preventDefault();
              navigateHistory(-1);
              return;
            }
            if (e.key === "ArrowDown" && !e.shiftKey && !composing && historyPos >= 0) {
              e.preventDefault();
              navigateHistory(1);
              return;
            }
            if (e.key === "Enter" && !e.shiftKey && !composing) {
              e.preventDefault();
              submitInput();
              return;
            }
            if (isPlainTypingKey(e, composing)) {
              e.stopPropagation();
            }
          }}
          onKeyUp={(e) => {
            const composing = composingRef.current || (e.nativeEvent && e.nativeEvent.isComposing);
            if (isPlainTypingKey(e, composing)) {
              e.stopPropagation();
            }
          }}
          onKeyPress={(e) => {
            const composing = composingRef.current || (e.nativeEvent && e.nativeEvent.isComposing);
            if (e.key === "Process" || isPlainTypingKey(e, composing)) {
              e.stopPropagation();
            }
          }}
        />
        <div className="composer-actions">
          <div className="composer-actions-left">
            <button
              type="button"
              className="attach-btn"
              disabled={attachmentList.length >= 4}
              title="添加附件（也可粘贴截图或拖入文件，单文件 ≤4MB）"
              onClick={() => {
                try {
                  if (fileInputRef.current) fileInputRef.current.click();
                } catch (e) {}
              }}
            >
              ＋附件
            </button>
            <button
              type="button"
              className={`mode-btn ${inputMode === "ag" ? "mode-ag" : "mode-gemini"}`}
              title="切换发送模式"
              onClick={() => {
                const nextMode = inputMode === "gemini" ? "ag" : "gemini";
                setInputMode(nextMode);
                setDraftMode(nextMode);
              }}
            >
              {inputMode === "gemini" ? "发给 Gemini" : "让 AG 转发"}
            </button>
            <button
              type="button"
              className="history-btn"
              disabled={!inputHistory.length || (!!inputText.trim() && historyPos < 0)}
              title="上一条历史（输入框为空时）"
              onClick={() => navigateHistory(-1)}
            >
              ↑
            </button>
            <button
              type="button"
              className="history-btn"
              disabled={historyPos < 0}
              title="下一条历史"
              onClick={() => navigateHistory(1)}
            >
              ↓
            </button>
          </div>
          {streaming ? (
            <button
              type="button"
              className="send-btn stop-btn"
              disabled={stopPending}
              onClick={() => onStopGeneration && onStopGeneration()}
            >
              {stopPending ? "停止中…" : "停止 ■"}
            </button>
          ) : (
            <button
              type="button"
              className="send-btn"
              disabled={!inputText.trim() || uploadsPending}
              onClick={submitInput}
            >
              发送 ↵
            </button>
          )}
        </div>
      </div>
      <div className="composer-hint">Enter 发送 · Shift+Enter 换行 · Ctrl+V 粘贴截图 · 拖入文件（≤4MB） · ↑/↓ 历史</div>
      <div ref={mirrorRef} className="input-mirror" aria-hidden="true" />
    </div>
  );
});

function OverlaySelect({
  id,
  value,
  options,
  onChange,
  open = false,
  onOpenChange,
  ariaLabel,
  disabled = false,
}) {
  const opts = Array.isArray(options) ? options : [];
  const selectedIndex = Math.max(
    0,
    opts.findIndex((o) => String(o.value) === String(value))
  );
  const selected = opts[selectedIndex] || null;
  const btnRef = useRef(null);
  const [activeIndex, setActiveIndex] = useState(selectedIndex);
  const [placement, setPlacement] = useState({ openUp: false, maxHeight: 180 });

  useEffect(() => {
    if (!open) return;
    setActiveIndex(selectedIndex >= 0 ? selectedIndex : 0);
  }, [open, selectedIndex]);

  const updatePlacement = useCallback(() => {
    const el = btnRef.current;
    if (!el || typeof el.getBoundingClientRect !== "function") return;
    const rect = el.getBoundingClientRect();
    const wanted = Math.min(opts.length * 26 + 10, 180);
    setPlacement(
      computeSelectPlacement({
        buttonRect: rect,
        menuHeight: wanted,
        viewportHeight: window.innerHeight || 800,
        maxHeight: 180,
      })
    );
  }, [opts.length]);

  useLayoutEffect(() => {
    if (!open) return;
    updatePlacement();
    const onViewport = () => updatePlacement();
    window.addEventListener("resize", onViewport);
    window.addEventListener("scroll", onViewport, true);
    return () => {
      window.removeEventListener("resize", onViewport);
      window.removeEventListener("scroll", onViewport, true);
    };
  }, [open, updatePlacement]);

  const setOpen = useCallback(
    (nextOpen) => {
      if (disabled) return;
      if (typeof onOpenChange === "function") onOpenChange(id, nextOpen);
    },
    [disabled, id, onOpenChange]
  );

  const commit = useCallback(
    (idx) => {
      const opt = opts[idx];
      if (!opt) return;
      if (String(opt.value) !== String(value) && typeof onChange === "function") {
        onChange(opt.value);
      }
      setOpen(false);
      try {
        if (btnRef.current && btnRef.current.focus) btnRef.current.focus();
      } catch (e) {}
    },
    [opts, value, onChange, setOpen]
  );

  if (!USE_CUSTOM_SELECT) {
    return (
      <select
        className="ui-select"
        value={value}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={(e) => onChange && onChange(e.target.value)}
      >
        {opts.map((o) => (
          <option key={String(o.value)} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    );
  }

  const onButtonKeyDown = (ev) => {
    const key = ev.key;
    if (key === "ArrowDown" || key === "ArrowUp" || key === "Home" || key === "End") {
      ev.preventDefault();
      ev.stopPropagation();
      const next = nextOptionIndex(open ? activeIndex : selectedIndex, opts.length, key);
      if (!open) {
        setActiveIndex(next >= 0 ? next : 0);
        setOpen(true);
      } else if (next >= 0) {
        setActiveIndex(next);
      }
      return;
    }
    if (key === "Enter" || key === " " || key === "Spacebar") {
      ev.preventDefault();
      ev.stopPropagation();
      if (!open) {
        setActiveIndex(selectedIndex >= 0 ? selectedIndex : 0);
        setOpen(true);
      } else {
        commit(activeIndex);
      }
      return;
    }
    if (key === "Escape") {
      if (open) {
        ev.preventDefault();
        ev.stopPropagation();
        setOpen(false);
      }
      return;
    }
    if (key === "Tab" && open) setOpen(false);
  };

  return (
    <span className={`overlay-select ${open ? "is-open" : ""}`}>
      <button
        ref={btnRef}
        type="button"
        className="overlay-select-btn"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open ? "true" : "false"}
        aria-controls={`${id}-listbox`}
        aria-label={ariaLabel}
        aria-activedescendant={open && activeIndex >= 0 ? `${id}-opt-${activeIndex}` : undefined}
        disabled={disabled}
        onClick={(ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          setOpen(!open);
        }}
        onKeyDown={onButtonKeyDown}
      >
        <span className="overlay-select-value">{selected ? selected.label : value || ""}</span>
        <span className="overlay-select-caret" aria-hidden="true">▾</span>
      </button>
      {open && (
        <ul
          id={`${id}-listbox`}
          role="listbox"
          className={`overlay-select-list ${placement.openUp ? "is-up" : ""}`}
          style={{ maxHeight: `${placement.maxHeight}px` }}
          aria-label={ariaLabel}
          onPointerDown={(ev) => ev.preventDefault()}
          onMouseDown={(ev) => ev.preventDefault()}
        >
          {opts.map((opt, idx) => {
            const isSelected = String(opt.value) === String(value);
            const isActive = idx === activeIndex;
            return (
              <li
                key={String(opt.value)}
                id={`${id}-opt-${idx}`}
                role="option"
                aria-selected={isSelected ? "true" : "false"}
                className={`overlay-select-option ${isSelected ? "is-selected" : ""} ${isActive ? "is-active" : ""}`}
                onPointerEnter={() => setActiveIndex(idx)}
                onClick={(ev) => {
                  ev.preventDefault();
                  ev.stopPropagation();
                  commit(idx);
                }}
              >
                {opt.label}
              </li>
            );
          })}
        </ul>
      )}
    </span>
  );
}

function OverlayApp() {
  const [connection, setConnection] = useState("connecting");
  const [info, setInfo] = useState(null);
  const [session, setSession] = useState({
    advisor_session_id: null,
    ag_session_id: null,
    sessions: [],
    auto_submit_mode: "safe_auto",
    paused_writes: false,
    handoff_status: null,
    tunnel_running: false,
    remote_mcp_url: null,
    bridge_connected: false,
    default_gem_url: "https://gemini.google.com/app",
    workspace_info: null,
  });
  const [messages, setMessages] = useState([]);
  const [actions, setActions] = useState([]);
  const [logs, setLogs] = useState([]);
  const [shadowCheckpoints, setShadowCheckpoints] = useState([]);
  const [orbState, setOrbState] = useState("IDLE");
  const [pendingCount, setPendingCount] = useState(0);
  const [streaming, setStreaming] = useState(false);
  const [stopPending, setStopPending] = useState(false);
  const [queueNotice, setQueueNotice] = useState(null);
  const [attachments, setAttachments] = useState([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historySessions, setHistorySessions] = useState([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const [historySwitching, setHistorySwitching] = useState(false);
  const [historySnapshotTitle, setHistorySnapshotTitle] = useState("");
  const [panelOpen, setPanelOpen] = useState(false);
  const [inputOpen, setInputOpen] = useState(false);
  const [hidden, setHidden] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [unread, setUnread] = useState(0);
  const [alertSeq, setAlertSeq] = useState(0);
  const [isPulsing, setIsPulsing] = useState(false);
  const [designTheme, setDesignTheme] = useState(loadDesignTheme);
  const [glassMode, setGlassMode] = useState(loadGlassMode);
  const [pos, setPos] = useState(loadOrbPos);
  const [orbDragging, setOrbDragging] = useState(false);
  const [menu, setMenu] = useState(null);
  const [workspaceConfirmOpen, setWorkspaceConfirmOpen] = useState(false);
  const [workspaceBusy, setWorkspaceBusy] = useState(false);
  const [expandedAudit, setExpandedAudit] = useState({});
  const [expandedThinking, setExpandedThinking] = useState({});
  const [ctxMenu, setCtxMenu] = useState(null);
  const [panelActive, setPanelActive] = useState(false);
  const [openDropdownId, setOpenDropdownId] = useState(null);
  const [toast, setToast] = useState("");
  const [geminiUi, setGeminiUi] = useState(() => normalizeUiState(null));
  const [modelEnforceError, setModelEnforceError] = useState(null);
  const [permissionPolicy, setPermissionPolicy] = useState(() => normalizePolicy(null));
  const [panelPinned, setPanelPinned] = useState(false);
  const [dataGrants, setDataGrants] = useState([]);
  const [shellState, setShellState] = useState({ mode: "embedded_legacy" });
  const [overlayPatch, setOverlayPatch] = useState(null);
  const [patchHintDismissed, setPatchHintDismissed] = useState(false);
  const [headerMenuOpen, setHeaderMenuOpen] = useState(false);
  const [bubbleCtxMenu, setBubbleCtxMenu] = useState(null);
  const [thinkingModal, setThinkingModal] = useState(null);
  const [editTarget, setEditTarget] = useState(null);
  const [historyLoadWarning, setHistoryLoadWarning] = useState("");
  const [collabMode, setCollabMode] = useState("daily");
  const [advisorLead, setAdvisorLead] = useState(null);
  const [advisorDirectives, setAdvisorDirectives] = useState([]);
  const [advisorDirectiveBusy, setAdvisorDirectiveBusy] = useState("");
  const [geminiLeadLastReportPrompt, setGeminiLeadLastReportPrompt] = useState("");
  const [desktopApprovals, setDesktopApprovals] = useState([]);
  const [desktopBindings, setDesktopBindings] = useState([]);
  const [desktopApprovalBusy, setDesktopApprovalBusy] = useState("");
  const [deepLoopEnabled, setDeepLoopEnabled] = useState(true);
  const [activeLoopId, setActiveLoopId] = useState(null);
  const [loopState, setLoopState] = useState(null);
  const [loopDrawerOpen, setLoopDrawerOpen] = useState(false);
  const [loopTab, setLoopTab] = useState("roadmap");
  const [loopGoalInput, setLoopGoalInput] = useState("");
  const [loopResumeInput, setLoopResumeInput] = useState("");
  const [loopShadowDetail, setLoopShadowDetail] = useState(null);
  const [loopBundleDetail, setLoopBundleDetail] = useState(null);
  const [loopResetStreak, setLoopResetStreak] = useState(false);
  const [loopPolicy, setLoopPolicy] = useState(null);
  const [loopMetrics, setLoopMetrics] = useState(null);
  const [loopEvents, setLoopEvents] = useState(null);
  const [loopEventFilter, setLoopEventFilter] = useState({
    event_type: "",
    actor: "",
    phase_id: "",
    since_event_id: 0,
    limit: 200,
  });
  const [loopPolicyConfirmPending, setLoopPolicyConfirmPending] = useState(false);
  const [loopGCPreview, setLoopGCPreview] = useState(null);
  const [loopBlindReviewSession, setLoopBlindReviewSession] = useState("");
  const [uiRev, setUiRev] = useState(loadUiRev);
  const [panelSize, setPanelSize] = useState(loadR28PanelSize);
  const [viewportTick, setViewportTick] = useState(0);
  const [connDiag, setConnDiag] = useState({
    healthz: "unknown",
    authOk: false,
    authError: "",
    wsFailures: 0,
    authTimedOut: false,
    bundleVersion: "",
    bundleStale: false,
  });
  const [loopView, setLoopView] = useState("main");
  const [roadmapExpandedId, setRoadmapExpandedId] = useState(null);
  const [confirmStep, setConfirmStep] = useState("IDLE");
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmWarnAck, setConfirmWarnAck] = useState(false);
  const [confirmError, setConfirmError] = useState("");
  const [r24AdvancedOpen, setR24AdvancedOpen] = useState(false);
  const [panelMaximized, setPanelMaximized] = useState(false);
  const [loopFeedback, setLoopFeedback] = useState(null);
  const [loopActionHistory, setLoopActionHistory] = useState(() => loadLoopActionHistory());
  const [loopPendingActions, setLoopPendingActions] = useState([]);
  const [loopPlanGraph, setLoopPlanGraph] = useState(null);
  const [loopPlanReview, setLoopPlanReview] = useState(null);
  const [r32BgMenuOpen, setR32BgMenuOpen] = useState(false);
  const [r32R27Expanded, setR32R27Expanded] = useState(false);
  const [interjectionText, setInterjectionText] = useState("");
  const [interjectionExpanded, setInterjectionExpanded] = useState(false);
  const [loopMemoryEntries, setLoopMemoryEntries] = useState([]);
  const [loopMemoryBusy, setLoopMemoryBusy] = useState(false);
  const [loopMemoryLoading, setLoopMemoryLoading] = useState(false);
  const [r44Control, setR44Control] = useState({ paused: false, control_owner: "gemini", paused_writes: false });
  const [r44Commands, setR44Commands] = useState([]);
  const [r44MemoryIndex, setR44MemoryIndex] = useState(null);
  const [r44MemoryDocs, setR44MemoryDocs] = useState([]);
  const [r44MemoryRead, setR44MemoryRead] = useState(null);
  const [r44MemoryOpen, setR44MemoryOpen] = useState(false);
  const [r44Busy, setR44Busy] = useState(false);
  const [r44Notice, setR44Notice] = useState("");
  const [loopMemoryCategory, setLoopMemoryCategory] = useState("decision");
  const [loopMemoryTitle, setLoopMemoryTitle] = useState("");
  const [loopMemoryContent, setLoopMemoryContent] = useState("");
  const [loopForkSnapshot, setLoopForkSnapshot] = useState(null);
  const [loopForkBusy, setLoopForkBusy] = useState(false);
  const [loopWorkspaceList, setLoopWorkspaceList] = useState([]);
  const [loopWorkspaceListLoading, setLoopWorkspaceListLoading] = useState(false);

  // Antigravity 2.42.0's installWcvThreeLayerHoleReporter observes documentElement
  // (childList/subtree/attributes) but cannot see mutations inside the closed
  // ShadowRoot of #ag-advisor-root. Mirror overlay interactivity/surface state onto
  // the host element as light-DOM data attributes so the reporter notices changes.
  useEffect(() => {
    const interactiveOpen = Boolean(
      panelOpen ||
        inputOpen ||
        menu ||
        ctxMenu ||
        bubbleCtxMenu ||
        workspaceConfirmOpen ||
        headerMenuOpen ||
        thinkingModal ||
        loopDrawerOpen ||
        historyOpen ||
        r32BgMenuOpen ||
        openDropdownId ||
        r24AdvancedOpen
    );
    try {
      const host = document.getElementById("ag-advisor-root");
      if (!host) return;
      host.dataset.agOverlayInteractive = interactiveOpen ? "1" : "0";
      host.dataset.agOverlaySurfaceRev = `${interactiveOpen ? 1 : 0}:${collapsed ? 1 : 0}:${Math.round(pos.x)}:${Math.round(pos.y)}`;
    } catch (e) {}
  }, [panelOpen, inputOpen, menu, ctxMenu, bubbleCtxMenu, workspaceConfirmOpen, headerMenuOpen, thinkingModal, loopDrawerOpen, historyOpen, r32BgMenuOpen, openDropdownId, r24AdvancedOpen, collapsed, pos.x, pos.y]);

  const wsRef = useRef(null);
  const sendRef = useRef(() => false);
  const sessionRef = useRef(session);
  const workspaceBusyRef = useRef(false);
  const panelOpenRef = useRef(panelOpen);
  const lastAgRef = useRef(null);
  const bootRef = useRef(null);
  const dragRef = useRef(null);
  const streamScrollRef = useRef(null);
  const panelOpenedAtRef = useRef(0);
  const inputRef = useRef(null);
  const panelRef = useRef(null);
  const menuRef = useRef(null);
  const composerDraftRef = useRef({ text: "", mode: "gemini" });
  const composerApiRef = useRef(null);
  const toastTimerRef = useRef(null);
  const blockedHintShownKeysRef = useRef(new Set());
  const collapseTimerRef = useRef(null);
  const blurTimerRef = useRef(null);
  const shellStateRef = useRef(shellState);
  const openDropdownRef = useRef(null);
  const prevShellModeRef = useRef(null);
  const isPointerInsideRef = useRef(false);
  const hasFocusWithinRef = useRef(false);
  const orbRef = useRef(null);
  const pendingStreamRef = useRef(new Map());
  const streamFlushTimerRef = useRef(null);
  const latestStreamTurnRef = useRef(null);
  const terminalTurnsRef = useRef(new Set());
  const stopSuppressUntilRef = useRef(0);
  const stoppedTurnRef = useRef(null);
  const boundSessionRef = useRef({ advisor_session_id: null, ag_session_id: null, session_nonce: null });
  const pendingAgSwitchRef = useRef(null);
  const agSwitchCooldownUntilRef = useRef(0);
  const pendingSwitchTargetRef = useRef(null);
  const authSentBindingRef = useRef(null);
  const awaitingInitialInitRef = useRef(false);
  const historyEpochRef = useRef(0);
  const lastEventSeqByTurnRef = useRef(new Map());
  const bubbleCtxMenuRef = useRef(null);
  const headerMenuOpenRef = useRef(false);
  const thinkingModalRef = useRef(null);
  const editTargetRef = useRef(null);
  const pulseTimerRef = useRef(null);
  const lastAlertRef = useRef({ key: null, at: 0 });
  const panelSizeRef = useRef(panelSize);
  const loopPendingTimersRef = useRef(new Map());
  const loopPendingRef = useRef([]);
  const loopStateRevRef = useRef(0);
  const loopLastActionRef = useRef(null);
  const confirmBusyRef = useRef(false);
  const authOkResetRef = useRef(false);
  const authTimerRef = useRef(null);
  const connDiagRef = useRef(connDiag);

  sessionRef.current = session;
  panelOpenRef.current = panelOpen;
  panelSizeRef.current = panelSize;
  confirmBusyRef.current = confirmBusy;
  connDiagRef.current = connDiag;
  shellStateRef.current = shellState;
  openDropdownRef.current = openDropdownId;
  headerMenuOpenRef.current = headerMenuOpen;
  thinkingModalRef.current = thinkingModal;
  editTargetRef.current = editTarget;
  if (shellState && typeof shellState === "object") {
    prevShellModeRef.current = shellState.mode || prevShellModeRef.current;
  }
  useLayoutEffect(() => {
    if (!menu || !menuRef.current) return;
    try {
      const rect = menuRef.current.getBoundingClientRect();
      const w = window.innerWidth || 1280;
      const h = window.innerHeight || 800;
      const next = clampMenuPosition({
        x: menu.x,
        y: menu.y,
        width: rect.width,
        height: rect.height,
        viewportW: w,
        viewportH: h,
        margin: 8,
      });
      if (Math.abs(next.x - menu.x) > 0.5 || Math.abs(next.y - menu.y) > 0.5) {
        setMenu((cur) => (cur ? { ...cur, x: next.x, y: next.y } : cur));
      }
    } catch (e) {}
  }, [menu]);
  useLayoutEffect(() => {
    if (!bubbleCtxMenu || !bubbleCtxMenuRef.current) return;
    try {
      const rect = bubbleCtxMenuRef.current.getBoundingClientRect();
      const w = window.innerWidth || 1280;
      const h = window.innerHeight || 800;
      const next = clampMenuPosition({
        x: bubbleCtxMenu.x,
        y: bubbleCtxMenu.y,
        width: rect.width,
        height: rect.height,
        viewportW: w,
        viewportH: h,
        margin: 8,
      });
      if (
        Math.abs(next.x - bubbleCtxMenu.x) > 0.5 ||
        Math.abs(next.y - bubbleCtxMenu.y) > 0.5
      ) {
        setBubbleCtxMenu((cur) => (cur ? { ...cur, x: next.x, y: next.y } : cur));
      }
    } catch (e) {}
  }, [bubbleCtxMenu]);
  const isOverlayProxy = !!(shellState && shellState.mode === "overlay_proxy");
  const isPwaShell = !!(shellState && shellState.mode === "pwa_shell");
  const pwaShellHealthy = !!(isPwaShell && shellState.visible && shellState.shell_window_alive !== false && shellState.pwa_tab_bound !== false && session && session.bridge_connected);
  // Status only: never gates rendering/input in overlay_proxy mode.
  const engineHealthy = !!(session && session.bridge_connected && shellState.pwa_tab_bound !== false && !shellState.auth_required);
  // In overlay_proxy the daemon owns web-window visibility: an offscreen hidden
  // window still reports IsWindowVisible == true, so only "visible_on_demand"
  // means the web window is really on screen.
  const webWindowVisible = isOverlayProxy
    ? shellState.window_visibility === "visible_on_demand"
    : shellState.window_visibility === "visible_on_demand" || shellState.visible === true;
  const webWindowLabel = webWindowVisible
    ? "收起网页窗口"
    : shellState.auth_required
    ? "打开登录窗口"
    : "打开网页窗口";

  // Coalesce per-delta gemini_stream_delta updates into one React commit (~60ms).
  const flushStream = useCallback(() => {
    if (streamFlushTimerRef.current != null) {
      clearTimeout(streamFlushTimerRef.current);
      streamFlushTimerRef.current = null;
    }
    const pending = pendingStreamRef.current;
    if (!pending || pending.size === 0) return;
    const entries = Array.from(pending.values());
    pending.clear();
    const boundNow = boundSessionRef.current || {};
    if (!boundNow.advisor_session_id && !boundNow.ag_session_id) {
      // R18 fail-closed: unbound overlay never renders or auto-pops for session streams.
      return;
    }
    setMessages((prev) => entries.reduce((acc, b) => upsertMessage(acc, b), prev));
    if (entries.some((b) => b && b.streaming !== false)) setStreaming(true);
  }, []);

  useEffect(
    () => () => {
      if (streamFlushTimerRef.current != null) {
        clearTimeout(streamFlushTimerRef.current);
        streamFlushTimerRef.current = null;
      }
      if (pulseTimerRef.current != null) {
        clearTimeout(pulseTimerRef.current);
        pulseTimerRef.current = null;
      }
    },
    []
  );

  const showToast = useCallback((text) => {
    setToast(String(text || "").slice(0, 180));
    try {
      clearTimeout(toastTimerRef.current);
      toastTimerRef.current = setTimeout(() => setToast(""), 3200);
    } catch (e) {}
  }, []);

  const refreshDesktopState = useCallback(async (tokenOverride) => {
    const token = String(tokenOverride || "");
    if (!token) return;
    try {
      const headers = { Authorization: `Bearer ${token}` };
      const [approvalsRes, bindingsRes] = await Promise.all([
        fetch(`${BASE}/api/desktop/approvals?status=PENDING_LOCAL_APPROVAL`, { headers, cache: "no-store" }),
        fetch(`${BASE}/api/desktop/bindings`, { headers, cache: "no-store" }),
      ]);
      if (approvalsRes.ok) {
        const data = await approvalsRes.json();
        if (data && data.ok) setDesktopApprovals(Array.isArray(data.approvals) ? data.approvals : []);
      }
      if (bindingsRes.ok) {
        const data = await bindingsRes.json();
        if (data && data.ok) setDesktopBindings(Array.isArray(data.bindings) ? data.bindings : []);
      }
    } catch (e) {}
  }, []);

  const decideDesktopApproval = useCallback(
    async (approvalId, decision) => {
      const id = String(approvalId || "").trim();
      const token = String(info?.local_token || "");
      const payload = buildDesktopDecisionPayload(decision);
      if (!id || !token || !payload || desktopApprovalBusy) return;
      setDesktopApprovalBusy(id);
      try {
        const res = await fetch(`${BASE}/api/desktop/approvals/${encodeURIComponent(id)}/decide`, {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
          body: JSON.stringify(payload),
          cache: "no-store",
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data || data.ok !== true) {
          showToast(`桌面审批失败：${(data && (data.error || data.message)) || res.status}`);
          return;
        }
        setDesktopApprovals((prev) => updateDesktopApprovalAfterDecision(prev, id, data));
        showToast(payload.decision === "approve" ? "已批准并执行" : "已拒绝请求");
      } catch (e) {
        showToast("桌面审批请求失败");
      } finally {
        setDesktopApprovalBusy("");
      }
    },
    [info, desktopApprovalBusy, showToast]
  );

  const desktopBindingWriterAction = useCallback(
    async (bindingId, action) => {
      const id = String(bindingId || "").trim();
      const token = String(info?.local_token || "");
      const mode = action === "release" ? "release" : action === "handshake" ? "handshake" : "takeover";
      if (!id || desktopApprovalBusy) return;
      if (!token) {
        showToast("缺少本地令牌，请刷新悬浮窗或通过 Antigravity 对话执行");
        return;
      }
      const busyKey = `bind:${id}`;
      setDesktopApprovalBusy(busyKey);
      try {
        const bodyPayload =
          mode === "handshake"
            ? {
                ag_session_id: String(info?.ag_session_id || info?.session_id || "").trim(),
                workspace_path: String(info?.workspace_path || "").trim(),
              }
            : { user_confirmed: true, note: "overlay_local_confirmed" };
        const res = await fetch(`${BASE}/api/desktop/bindings/${encodeURIComponent(id)}/${mode}`, {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
          body: JSON.stringify(bodyPayload),
          cache: "no-store",
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data || data.ok !== true) {
          showToast(`桌面绑定操作失败：${(data && (data.error || data.message)) || res.status}`);
          return;
        }
        if (data.binding && typeof data.binding === "object") {
          setDesktopBindings((prev) => mergeDesktopBinding(prev, data.binding));
        }
        showToast(
          mode === "takeover"
            ? "已人工接管该工作区"
            : mode === "handshake"
            ? "已完成 Antigravity 会话握手绑定"
            : "已交还写入权"
        );
      } catch (e) {
        showToast("桌面绑定请求失败");
      } finally {
        setDesktopApprovalBusy("");
      }
    },
    [info, desktopApprovalBusy, showToast]
  );

  const copyTextToClipboard = useCallback(
    async (text) => {
      const value = String(text || "");
      if (!value) return false;
      let copied = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(value);
          copied = true;
        }
      } catch (e) {}
      if (!copied) {
        try {
          const ta = document.createElement("textarea");
          ta.value = value;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          copied = document.execCommand("copy");
          ta.remove();
        } catch (e) {}
      }
      showToast(copied ? "已复制" : "复制失败，请按 Ctrl+C");
      return copied;
    },
    [showToast]
  );

  const clearBlurTimer = useCallback(() => {
    try {
      clearTimeout(blurTimerRef.current);
    } catch (e) {}
    blurTimerRef.current = null;
  }, []);

  const focusStillInsidePanel = useCallback(() => {
    try {
      const panel = panelRef.current;
      const root = panel && panel.getRootNode ? panel.getRootNode() : null;
      const active = root && root.activeElement ? root.activeElement : document.activeElement;
      return !!(panel && active && panel.contains(active));
    } catch (e) {
      return false;
    }
  }, []);

  const send = useCallback((obj) => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== 1) return false;
    try {
      ws.send(JSON.stringify(obj));
      return true;
    } catch (e) {
      return false;
    }
  }, []);
  sendRef.current = send;

  const bumpUnread = useCallback((delta = 1) => {
    setUnread((u) => {
      const next = Math.min(99, Math.max(0, (Number(u) || 0) + delta));
      try {
        saveUnreadCount(boundSessionRef.current, next, typeof localStorage !== "undefined" ? localStorage : null);
      } catch (e) {}
      return next;
    });
  }, []);

  const triggerOrbAlert = useCallback(() => {
    try {
      if (pulseTimerRef.current) clearTimeout(pulseTimerRef.current);
    } catch (e) {}
    setAlertSeq((s) => s + 1);
    setIsPulsing(false);
    const start = () => setIsPulsing(true);
    try {
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(start);
      else setTimeout(start, 16);
    } catch (e) {
      start();
    }
    pulseTimerRef.current = setTimeout(() => {
      setIsPulsing(false);
      pulseTimerRef.current = null;
    }, ORB_PULSE_MS + 50);
  }, []);

  const notifyOrbMessage = useCallback(
    (key) => {
      const now = Date.now();
      const last = lastAlertRef.current || { key: null, at: 0 };
      if (key && last.key === key && now - last.at < 1600) return;
      lastAlertRef.current = { key: key || null, at: now };
      bumpUnread(1);
      triggerOrbAlert();
    },
    [bumpUnread, triggerOrbAlert]
  );

  const markSessionRead = useCallback(() => {
    setUnread(0);
    try {
      saveUnreadCount(boundSessionRef.current, 0, typeof localStorage !== "undefined" ? localStorage : null);
    } catch (e) {}
    const b = boundSessionRef.current || {};
    if (!b.advisor_session_id && !b.ag_session_id) return;
    try {
      sendRef.current({
        type: "overlay_mark_read",
        advisor_session_id: b.advisor_session_id || null,
        ag_session_id: b.ag_session_id || null,
        up_to_event_seq: 0,
      });
    } catch (e) {}
  }, []);

  const handleProxyAckError = useCallback((msg) => {
    if (!msg || typeof msg !== "object") return;
    if (msg.command === "switch_session") {
      pendingAgSwitchRef.current = null;
      pendingSwitchTargetRef.current = null;
      agSwitchCooldownUntilRef.current = Date.now() + 6000;
    }
    if (msg.command === "proxy_upload_attachment" && msg.upload_id) {
      setAttachments((prev) =>
        prev.map((a) =>
          a.id === msg.upload_id
            ? { ...a, status: "error", error: msg.message || msg.error || "上传失败" }
            : a
        )
      );
    } else if (msg.command === "proxy_sessions_list") {
      setHistoryLoading(false);
      setHistoryError(msg.message || msg.error || "读取历史会话失败");
    } else if (msg.command === "proxy_switch_session") {
      setHistorySwitching(false);
      setHistoryError(msg.message || msg.error || "切换历史会话失败");
    } else if (msg.command === "proxy_stop_generation") {
      setStopPending(false);
    }
  }, []);

  const isSuppressedStoppedTurn = useCallback((turnId) => {
    const id = typeof turnId === "string" ? turnId : "";
    const stopped = stoppedTurnRef.current;
    if (stopped) {
      if (!id || id === stopped) {
        if (Date.now() < stopSuppressUntilRef.current) return true;
        if (id === stopped) return true;
        stoppedTurnRef.current = null;
        return false;
      }
      stoppedTurnRef.current = null;
      stopSuppressUntilRef.current = 0;
      return false;
    }
    if (Date.now() < stopSuppressUntilRef.current) {
      const latest = latestStreamTurnRef.current;
      if (!id || !latest || id === latest) return true;
    }
    return false;
  }, []);

  const updateConnDiag = useCallback((patch) => {
    setConnDiag((prev) => {
      const next = { ...prev, ...(typeof patch === "function" ? patch(prev) : patch) };
      connDiagRef.current = next;
      return next;
    });
  }, []);

  const probeDaemonHealthz = useCallback(async () => {
    try {
      const res = await fetch(`${BASE}/healthz`, { method: "GET", cache: "no-store" });
      const ok = Boolean(res && res.ok);
      updateConnDiag({ healthz: ok ? "ok" : "offline" });
      return ok;
    } catch (e) {
      updateConnDiag({ healthz: "offline" });
      return false;
    }
  }, [updateConnDiag]);

  const checkBundleVersion = useCallback(
    (ver) => {
      const v = String(ver || "").trim();
      if (!v) return;
      updateConnDiag((prev) => ({ bundleVersion: v, bundleStale: v !== CLIENT_BUNDLE_VERSION }));
    },
    [updateConnDiag]
  );

  const changeUiRev = useCallback((next) => {
    const rev = next === "legacy" ? "legacy" : "r24";
    setUiRev(rev);
    saveOverlayUiPref(UI_REV_STORAGE_KEY, rev);
  }, []);

  const dismissLoopFeedback = useCallback(() => {
    setLoopFeedback(null);
  }, []);

  const recordLoopFeedback = useCallback((fb) => {
    if (!fb || typeof fb !== "object") return;
    const entry = { ...fb, updated_at: Date.now() };
    setLoopFeedback(entry);
    setLoopActionHistory((prev) => {
      const next = appendLoopActionHistory(prev, entry);
      saveLoopActionHistory(next);
      return next;
    });
  }, []);

  const clearLoopPendingTimer = useCallback((clientActionId) => {
    const key = String(clientActionId || "");
    if (!key) return;
    const timer = loopPendingTimersRef.current.get(key);
    if (timer) {
      clearTimeout(timer);
      loopPendingTimersRef.current.delete(key);
    }
  }, []);

  const completeLoopPending = useCallback(
    (clientActionId, fb) => {
      const id = String(clientActionId || (fb && fb.client_action_id) || "");
      if (id) {
        clearLoopPendingTimer(id);
        loopPendingRef.current = loopPendingRef.current.filter((item) => item.client_action_id !== id);
        setLoopPendingActions(loopPendingRef.current);
      }
      if (fb) recordLoopFeedback(fb);
    },
    [clearLoopPendingTimer, recordLoopFeedback]
  );

  const resolveLoopPendingId = useCallback((action, explicitId) => {
    const explicit = String(explicitId || "");
    if (explicit) return explicit;
    const list = loopPendingRef.current || [];
    const act = String(action || "");
    for (let i = list.length - 1; i >= 0; i -= 1) {
      if (list[i] && list[i].action === act) return String(list[i].client_action_id || "");
    }
    return "";
  }, []);

  const applyLoopStateFresh = useCallback((ls, revHint) => {
    if (!ls || typeof ls !== "object") return false;
    const incoming = Number(revHint ?? ls.state_rev ?? ls.latest_event_id ?? 0) || 0;
    if (!shouldAcceptStateRev(loopStateRevRef.current, incoming)) return false;
    loopStateRevRef.current = nextLoopStateRev(loopStateRevRef.current, incoming);
    setLoopState(ls);
    return true;
  }, []);

  const requestLoopStateRefresh = useCallback(() => {
    try {
      sendRef.current({
        type: "loop_command",
        action: "get_state",
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
      });
    } catch (e) {}
  }, []);

  const handleMessage = useCallback(
    (msg) => {
      if (!msg || typeof msg !== "object") return;
      const type = msg.type;
      if (msg.bundle_version) checkBundleVersion(msg.bundle_version);
      const msgSidRaw = msg.advisor_session_id || msg.bound_session_id || null;
      const msgAgRaw = msg.ag_session_id || null;
      const pendingSwitch = pendingSwitchTargetRef.current;
      const matchesPendingSwitch = (target) => {
        if (!target) return false;
        if (target.advisor_session_id && msgSidRaw && target.advisor_session_id === msgSidRaw) return true;
        if (target.ag_session_id && msgAgRaw && target.ag_session_id === msgAgRaw) return true;
        return false;
      };
      if (type !== "overlay_init") {
        if (!shouldAcceptOverlayMessage(msg, boundSessionRef.current)) return;
      } else {
        const boundBefore = boundSessionRef.current || {};
        const boundBeforeEmpty = !boundBefore.advisor_session_id && !boundBefore.ag_session_id;
        const authBinding = authSentBindingRef.current;
        const isSwitchInit = Boolean(msg.switched) || matchesPendingSwitch(pendingSwitch);
        const isInitialAuthInit =
          awaitingInitialInitRef.current &&
          ((!msgSidRaw && !msgAgRaw && boundBeforeEmpty) ||
            (authBinding &&
              Boolean(
                (authBinding.ag_session_id && authBinding.ag_session_id === msgAgRaw) ||
                  (authBinding.advisor_session_id && authBinding.advisor_session_id === msgSidRaw)
              )));
        const acceptedInit =
          isSwitchInit ||
          isInitialAuthInit ||
          shouldAcceptOverlayMessage(msg, boundBefore);
        if (!acceptedInit) return;
        pendingSwitchTargetRef.current = null;
      }
      if (type === "auth_ok") {
        authOkResetRef.current = true;
        if (authTimerRef.current) {
          clearTimeout(authTimerRef.current);
          authTimerRef.current = null;
        }
        updateConnDiag({ authOk: true, authTimedOut: false, authError: "", healthz: "ok" });
        setConnection("online");
        if (msg.boot_id) bootRef.current = msg.boot_id;
        setOrbState((prev) => (prev === "OFFLINE" ? "IDLE" : prev));
        return;
      }
      if (type === "advisor_directive_pending") {
        const incomingDirective =
          msg.directive && typeof msg.directive === "object" ? msg.directive : null;
        if (incomingDirective && incomingDirective.directiveId) {
          setAdvisorDirectives((prev) => {
            const list = Array.isArray(prev) ? prev : [];
            return [
              incomingDirective,
              ...list.filter((item) => item && item.directiveId !== incomingDirective.directiveId),
            ].slice(0, 20);
          });
        }
        if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
          setAdvisorLead(msg.advisor_lead);
        }
        return;
      }
      if (type === "desktop_approval_required") {
        const approval = desktopApprovalFromEvent(msg);
        if (approval) {
          setDesktopApprovals((prev) => mergeDesktopApproval(prev, approval));
          showToast("桌面端请求等待本地确认");
        }
        return;
      }
      if (type === "desktop_file_op_done" || type === "desktop_approval_decided") {
        setDesktopApprovals((prev) => resolveDesktopApproval(prev, msg));
        return;
      }
      if (type === "session_binding_changed") {
        const nextBinding = msg.binding && typeof msg.binding === "object" ? msg.binding : null;
        if (nextBinding) setDesktopBindings((prev) => mergeDesktopBinding(prev, nextBinding));
        return;
      }
      if (type === "collab_mode_changed") {
        const nextMode = normalizeCollabMode(msg.collab_mode);
        setCollabMode(nextMode);
        if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
          setAdvisorLead(msg.advisor_lead);
        }
        if (Array.isArray(msg.directives)) setAdvisorDirectives(msg.directives);
        if (msg.active_loop_id !== undefined) setActiveLoopId(msg.active_loop_id || null);
        if (msg.loop_state && typeof msg.loop_state === "object") {
          const lsNext = msg.loop_state;
          const revNext = Number(msg.state_rev ?? lsNext.state_rev ?? lsNext.latest_event_id ?? 0) || 0;
          if (applyLoopStateFresh(lsNext, revNext)) {
            if (lsNext.loop_run_id) setActiveLoopId(lsNext.loop_run_id);
            if (msg.collab_mode === undefined && lsNext.collab_mode) {
              setCollabMode(normalizeCollabMode(lsNext.collab_mode));
            }
            if (typeof lsNext.deep_loop_enabled === "boolean") setDeepLoopEnabled(lsNext.deep_loop_enabled);
          }
        } else if (Number(msg.state_rev) > 0) {
          loopStateRevRef.current = nextLoopStateRev(loopStateRevRef.current, Number(msg.state_rev));
        }
        setSession((prev) =>
          prev
            ? {
                ...prev,
                collab_mode: nextMode,
                active_loop_id: msg.active_loop_id !== undefined ? msg.active_loop_id || null : prev.active_loop_id,
              }
            : prev
        );
        if (nextMode === "gemini_lead" && msg.advisor_session_id) {
          try {
            sendRef.current?.({
              type: "loop_command",
              action: "list_directives",
              advisor_session_id: msg.advisor_session_id,
              ag_session_id: msg.ag_session_id,
            });
          } catch (e) {}
        }
        return;
      }
      if (type === "loop_notification") {
        const n = summarizeLoopNotification(msg);
        if (n.state_rev > 0) {
          loopStateRevRef.current = nextLoopStateRev(loopStateRevRef.current, n.state_rev);
        }
        const nFeedback = {
          client_action_id: `notif-${n.kind}-${n.state_rev || n.created_at}`,
          action: n.kind || "loop_notification",
          status: n.level === "error" ? "failed" : "success",
          ok: n.level !== "error",
          result_code: n.level === "error" ? "NOTIFICATION_ERROR" : "NOTIFICATION",
          summary: `${n.title}${n.summary ? "：" + n.summary : ""}`,
          next_step: n.action_hint || "打开深度合作面板查看最新状态",
          order_id: n.order_id || "",
          phase_id: n.phase_id || "",
          state_rev: n.state_rev || 0,
          error_detail: n.level === "error" ? n.summary : "",
          reason: n.level === "error" ? "notification_error" : "",
          retryable: false,
          updated_at: Date.now(),
        };
        recordLoopFeedback(nFeedback);
        const notifyKey = `loop:${n.kind}:${n.loop_run_id}:${n.phase_id}:${n.order_id}:${n.state_rev || msg.timestamp || ""}`;
        if (!panelOpenRef.current || document.hidden) {
          // R19: background loop notifications only bump orb/red-dot/history, never auto-open.
          notifyOrbMessage(notifyKey);
        } else {
          showToast(`${n.title}${n.summary ? "：" + n.summary : ""}`);
        }
        return;
      }
      if (type === "relay_message" || type === "directive_released") {
        const sender = String(msg.sender || msg.message?.sender || "").toLowerCase();
        if (type === "relay_message" && sender === "antigravity") {
          return;
        }
        const dirId = String(msg.directive_id || msg.directive?.directiveId || "").trim();
        const seqNum = msg.message?.seq;
        const msgId = String(msg.message?.message_id || msg.message?.id || dirId || Date.now());
        const summaryText = String(
          msg.summary ||
            msg.message?.title ||
            msg.message?.body ||
            msg.message?.text ||
            msg.directive?.objective ||
            (dirId ? `新指令 ${dirId}` : "收到 Gemini 新消息")
        )
          .trim()
          .slice(0, 140);
        const notifyKey = `relay:${msgId}`;
        notifyOrbMessage(notifyKey);
        showToast(dirId ? `Gemini 指令到达（${dirId}）：${summaryText}` : `Gemini 消息：${summaryText}`);
        try {
          const targetAg = String(msg.target_ag_session_id || msg.ag_session_id || "").trim();
          const currentAg = String(sessionRef.current?.ag_session_id || info?.ag_session_id || info?.session_id || "").trim();
          const sessionMatches = !targetAg || !currentAg || targetAg === currentAg;
          const autoWakeOn =
            Boolean(msg.auto_wake) || localStorage.getItem("ag_advisor_auto_wake_ag_chat") === "1";
          const fullAutoOn =
            Boolean(msg.auto_wake) || Boolean(advisorLeadRef?.current?.full_auto_mode ?? advisorLead?.full_auto_mode);
          const dedupeKey = dirId || msgId;
          if (sessionMatches && autoWakeOn && fullAutoOn && dedupeKey) {
            const w = window;
            const nowMs = Date.now();
            const seen = (w.__agAutoWakeSeen = w.__agAutoWakeSeen || new Set());
            const lastAt = Number(w.__agAutoWakeLastAt || 0);
            if (!seen.has(dedupeKey) && nowMs - lastAt >= 10000) {
              const box = document.querySelector(
                '[data-testid="agent-input-box"], .no-focus-agent-input, [role="combobox"][contenteditable="true"][aria-label="Message input"]'
              );
              const currentText = box ? String(box.textContent || box.value || "").trim() : "busy";
              if (box && !currentText) {
                seen.add(dedupeKey);
                w.__agAutoWakeLastAt = nowMs;
                const wakePrompt = dirId
                  ? `拉取并执行 ${dirId}`
                  : `读取并执行 ag_channel 最新消息${seqNum ? `（seq=${seqNum}）` : ""}`;
                if ("value" in box && typeof box.value === "string") {
                  box.focus();
                  box.value = wakePrompt;
                  box.dispatchEvent(new Event("input", { bubbles: true }));
                } else {
                  box.focus();
                  let inserted = false;
                  try {
                    inserted = document.execCommand("insertText", false, wakePrompt);
                  } catch (_e) {}
                  if (!inserted) {
                    box.textContent = wakePrompt;
                    box.dispatchEvent(new InputEvent("input", { bubbles: true, data: wakePrompt, inputType: "insertText" }));
                  }
                }
                const sendBtn = document.querySelector(
                  'button[data-testid="send-button"], button[aria-label*="Send" i], button[aria-label*="发送"]'
                );
                if (sendBtn && !sendBtn.disabled) {
                  sendBtn.click();
                } else {
                  box.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
                }
              }
            }
          }
        } catch (e) {}
        return;
      }
      if (type === "advisor_lead_updated" || type === "directive_reported") {
        if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
          setAdvisorLead(msg.advisor_lead);
        }
        if (Array.isArray(msg.directives)) {
          setAdvisorDirectives(msg.directives);
        }
        if (type === "directive_reported") {
          const promptText = String(msg.report_prompt || "").trim();
          if (promptText) setGeminiLeadLastReportPrompt(promptText);
          if (msg.auto_submit === true && promptText) {
            const cur = boundSessionRef.current || sessionRef.current || {};
            send({
              type: "user_send_to_gemini",
              text: promptText,
              request_id: makeRequestId("dirrep"),
              advisor_session_id: msg.advisor_session_id || cur.advisor_session_id,
              ag_session_id: cur.ag_session_id,
              session_nonce: cur.session_nonce || undefined,
            });
            showToast("全自动模式：已将执行回执自动发回 Web Gemini");
          } else {
            showToast("执行回执已到达，可点击「发回 Gemini」继续");
          }
        }
        return;
      }
      if (
        type === "loop_state_changed" ||
        type === "loop_order_staged" ||
        type === "loop_report_ready" ||
        type === "loop_escalation_alert" ||
        type === "loop_acceptance_required"
      ) {
        const ls = msg.loop_state && typeof msg.loop_state === "object" ? msg.loop_state : null;
        if (ls) {
          const incomingRev = Number(ls.state_rev ?? ls.latest_event_id ?? msg.state_rev ?? 0) || 0;
          if (!applyLoopStateFresh(ls, incomingRev)) return;
          if (ls.loop_run_id) setActiveLoopId(ls.loop_run_id);
          if (ls.collab_mode) setCollabMode(normalizeCollabMode(ls.collab_mode));
          if (typeof ls.deep_loop_enabled === "boolean") setDeepLoopEnabled(ls.deep_loop_enabled);
        }
        if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
          setAdvisorLead(msg.advisor_lead);
        }
        if (type === "loop_order_staged") showToast("新工单已就绪，等待本地确认");
        else if (type === "loop_report_ready") showToast("阶段执行汇报已生成");
        else if (type === "loop_escalation_alert") showToast("阶段连续失败，已升级排障");
        else if (type === "loop_acceptance_required") showToast("阶段验证通过，等待本地验收");
        if (
          type === "loop_order_staged" ||
          type === "loop_report_ready" ||
          type === "loop_escalation_alert" ||
          type === "loop_acceptance_required"
        ) {
          if (!panelOpenRef.current || document.hidden) {
            notifyOrbMessage(`loop:${type}:${msg.loop_run_id || ls?.loop_run_id || ""}:${msg.phase_id || ""}`);
          }
        }
        return;
      }
      if (type === "overlay_init") {
        const boundBefore = boundSessionRef.current || {};
        const sid = msg.bound_session_id || msg.advisor_session_id || msg.active_session_id || null;
        const ag = msg.ag_session_id || null;
        const nonce = msg.session_nonce || null;
        const historyLoaded = msg.history_loaded !== false;
        const boundBeforeEmpty = !boundBefore.advisor_session_id && !boundBefore.ag_session_id;
        const sameBoundSession = boundBeforeEmpty
          ? !sid && !ag
          : Boolean(
              (boundBefore.advisor_session_id && sid && boundBefore.advisor_session_id === sid) ||
                (boundBefore.ag_session_id && ag && boundBefore.ag_session_id === ag)
            );
        const incomingHistory = Array.isArray(msg.history)
          ? msg.history
          : Array.isArray(msg.messages)
          ? msg.messages
          : [];
        const nextBound = {
          advisor_session_id: sid,
          ag_session_id: ag,
          session_nonce: nonce,
        };
        boundSessionRef.current = nextBound;
        authSentBindingRef.current = null;
        awaitingInitialInitRef.current = false;
        historyEpochRef.current = Number(msg.history_epoch || 0);
        lastEventSeqByTurnRef.current.clear();
        lastAgRef.current = ag;
        pendingAgSwitchRef.current = null;
        agSwitchCooldownUntilRef.current = 0;
        stoppedTurnRef.current = null;
        stopSuppressUntilRef.current = 0;
        latestStreamTurnRef.current = null;
        terminalTurnsRef.current.clear();
        pendingStreamRef.current.clear();
        if (streamFlushTimerRef.current != null) {
          clearTimeout(streamFlushTimerRef.current);
          streamFlushTimerRef.current = null;
        }
        setQueueNotice(nextQueueNotice(null, msg, nextBound));
        setHistoryLoadWarning(
          historyLoaded
            ? ""
            : sid || ag
            ? sameBoundSession
              ? "历史记录暂不可读，已保留当前本地缓存"
              : "历史记录暂不可读，当前会话历史未能加载"
            : ""
        );
        const initCollabMode = normalizeCollabMode(msg.collab_mode);
        setCollabMode(initCollabMode);
        setAdvisorLead(msg.advisor_lead && typeof msg.advisor_lead === "object" ? msg.advisor_lead : null);
        if (!sameBoundSession) setAdvisorDirectives([]);
        setDeepLoopEnabled(msg.deep_loop_enabled !== false);
        setActiveLoopId(msg.active_loop_id || null);
        if (initCollabMode === "gemini_lead" && sid) {
          try {
            sendRef.current?.({
              type: "loop_command",
              action: "list_directives",
              advisor_session_id: sid,
              ag_session_id: ag,
            });
          } catch (e) {}
        }
        const initLoopState = msg.loop_state && typeof msg.loop_state === "object" ? msg.loop_state : null;
        loopStateRevRef.current = 0;
        if (!initLoopState) setLoopState(null);
        else {
          applyLoopStateFresh(
            initLoopState,
            Number(msg.state_rev ?? initLoopState.state_rev ?? initLoopState.latest_event_id ?? 0) || 0
          );
        }
        setSession({
          advisor_session_id: sid,
          ag_session_id: ag,
          session_nonce: nonce,
          history_loaded: historyLoaded,
          history_epoch: Number(msg.history_epoch || 0),
          sessions: Array.isArray(msg.sessions) ? msg.sessions : [],
          auto_submit_mode: msg.auto_submit_mode || "safe_auto",
          collab_mode: initCollabMode,
          active_loop_id: msg.active_loop_id || null,
          deep_loop_enabled: msg.deep_loop_enabled !== false,
          paused_writes: Boolean(msg.paused_writes || msg.handoff_status?.kill_switch),
          handoff_status: msg.handoff_status && typeof msg.handoff_status === "object" ? msg.handoff_status : null,
          tunnel_running: !!msg.tunnel_running,
          remote_mcp_url: msg.remote_mcp_url || null,
          bridge_connected: !!msg.bridge_connected,
          default_gem_url: msg.default_gem_url || "https://gemini.google.com/app",
          workspace_info: msg.workspace_info && typeof msg.workspace_info === "object" ? msg.workspace_info : null,
        });
        // R18: history_loaded=false must keep the local cache for the same
        // bound session instead of wiping messages; a real switch to a
        // different session never retains the previous session's bubbles.
        if (historyLoaded) {
          setMessages(incomingHistory);
        } else if (!sameBoundSession) {
          setMessages([]);
        }
        setActions(Array.isArray(msg.actions) ? msg.actions : []);
        setLogs(Array.isArray(msg.process_logs) ? msg.process_logs : []);
        setShadowCheckpoints(Array.isArray(msg.shadow_checkpoints) ? msg.shadow_checkpoints : []);
        setPendingCount(Number(msg.pending_count || msg.active_session?.pending_count || 0));
        setStreaming(false);
        setStopPending(false);
        setAttachments([]);
        if (!sameBoundSession) {
          for (const item of loopPendingRef.current || []) {
            if (item && item.client_action_id) clearLoopPendingTimer(item.client_action_id);
          }
          loopPendingRef.current = [];
          setLoopPendingActions([]);
          setLoopFeedback(null);
          setLoopMemoryEntries([]);
          setLoopMemoryTitle("");
          setLoopMemoryContent("");
          setLoopMemoryBusy(false);
          setLoopMemoryLoading(false);
          setLoopForkSnapshot(null);
          setLoopForkBusy(false);
          setLoopWorkspaceList([]);
          setLoopWorkspaceListLoading(false);
        }
        setHistoryOpen(false);
        setHistorySessions([]);
        setHistoryLoading(false);
        setHistoryError("");
        setHistorySwitching(false);
        setHistorySnapshotTitle("");
        setUnread(
          Math.max(
            loadUnreadCount(nextBound, typeof localStorage !== "undefined" ? localStorage : null),
            Number(msg.unread_state?.unread_count || 0)
          )
        );
        setOrbState(msg.active_session?.orb_state || "IDLE");
        setGeminiUi(normalizeUiState(msg.gemini_ui_state));
        setPermissionPolicy(
          normalizePolicy(
            msg.permission_policy || { rules: Array.isArray(msg.permission_rules) ? msg.permission_rules : [] }
          )
        );
        setDataGrants(normalizeGrants(msg.data_request_grants));
        const initShellState =
          msg.shell_state && typeof msg.shell_state === "object"
            ? msg.shell_state
            : { mode: "embedded_legacy" };
        prevShellModeRef.current = initShellState.mode || null;
        setShellState(initShellState);
        setOverlayPatch(
          msg.overlay_patch && typeof msg.overlay_patch === "object" ? msg.overlay_patch : null
        );
        setPatchHintDismissed(false);
        const blockedNoticeKey = blockedQueueNoticeKey(msg);
        if (blockedNoticeKey && !blockedHintShownKeysRef.current.has(blockedNoticeKey)) {
          const shown = blockedHintShownKeysRef.current;
          shown.add(blockedNoticeKey);
          if (shown.size > 32) {
            const oldest = shown.values().next().value;
            if (oldest) shown.delete(oldest);
          }
          showToast("其他对话仍在生成中；当前会话可独立查看，发送会排队等待");
        }
        return;
      }
      if (type === "overlay_actions_sync") {
        const incoming = Array.isArray(msg.open_actions) ? msg.open_actions : [];
        const incomingIds = new Set(incoming.map((c) => c && c.id).filter(Boolean));
        setActions((prev) => {
          const base = (Array.isArray(prev) ? prev : []).map((a) =>
            a && a.status === "open" && !incomingIds.has(a.id) ? { ...a, status: "resolved" } : a
          );
          const next = base.slice();
          for (const card of incoming) {
            if (!card || !card.id) continue;
            const idx = next.findIndex((a) => a && a.id === card.id);
            if (idx < 0) next.push(card);
            else next[idx] = { ...next[idx], ...card };
          }
          return next;
        });
        setDataGrants(normalizeGrants(msg.data_grants));
        setShellState((prev) => ({
          ...(prev && typeof prev === "object" ? prev : {}),
          visible: msg.shell_visible === true,
        }));
        if (typeof msg.bridge_connected === "boolean") {
          setSession((prev) => (prev ? { ...prev, bridge_connected: msg.bridge_connected } : prev));
        }
        return;
      }
      if (type === "overlay_message") {
        const bubble = msg.message || msg.bubble;
        if (!bubble) return;
        const boundNow = boundSessionRef.current || {};
        if (!boundNow.advisor_session_id && !boundNow.ag_session_id) return;
        setMessages((prev) => upsertMessage(prev, bubble));
        if (bubble.role === "gemini" || bubble.role === "system") {
          if (bubble.streaming !== true && (!panelOpenRef.current || document.hidden)) {
            notifyOrbMessage(bubble.turn_id ? `turn:${bubble.turn_id}` : bubble.id || `msg:${Date.now()}`);
          }
        }
        return;
      }
      if (type === "overlay_message_update") {
        const bubble = msg.message || msg.bubble;
        if (!bubble) return;
        setMessages((prev) => upsertMessage(prev, bubble));
        return;
      }
      if (type === "overlay_message_deleted") {
        const ids = new Set(
          (Array.isArray(msg.message_ids) ? msg.message_ids : [])
            .filter((x) => typeof x === "string" && x)
        );
        if (typeof msg.message_id === "string" && msg.message_id) ids.add(msg.message_id);
        const turnIds = new Set(
          (Array.isArray(msg.turn_ids) ? msg.turn_ids : [])
            .filter((x) => typeof x === "string" && x)
        );
        if (typeof msg.turn_id === "string" && msg.turn_id) turnIds.add(msg.turn_id);
        setMessages((prev) =>
          prev.filter((m) => {
            if (!m || typeof m !== "object") return false;
            const mid = m.id || m.message_id;
            if (mid && ids.has(mid)) return false;
            if (m.turn_id && turnIds.has(m.turn_id)) return false;
            return true;
          })
        );
        setThinkingModal((cur) => {
          if (!cur) return cur;
          if (cur.message_id && ids.has(cur.message_id)) return null;
          if (cur.turn_id && turnIds.has(cur.turn_id)) return null;
          return cur;
        });
        setQueueNotice((prev) => {
          if (!prev) return prev;
          if (prev.turn_id && (turnIds.has(prev.turn_id) || ids.has(prev.turn_id))) return null;
          if (prev.turn_id && msg.turn_id && prev.turn_id === msg.turn_id) return null;
          return prev;
        });
        return;
      }
      if (type === "shell_state_changed") {
        if (msg.shell_state && typeof msg.shell_state === "object") {
          const prevMode = prevShellModeRef.current ?? shellStateRef.current?.mode;
          setShellState(msg.shell_state);
          if (msg.shell_state.mode === "pwa_shell") {
            if (prevMode !== "pwa_shell" && !openDropdownRef.current) {
              setPanelOpen(false);
              setPanelActive(false);
              setOpenDropdownId(null);
            }
          }
          prevShellModeRef.current = msg.shell_state.mode || null;
        }
        return;
      }
      if (type === "gemini_stream_delta") {
        const boundNow = boundSessionRef.current || {};
        if (!boundNow.advisor_session_id && !boundNow.ag_session_id) return;
        if (isSuppressedStoppedTurn(msg.turn_id)) return;
        if (msg.turn_id) {
          // Ignore late/queued deltas for a turn that already completed or was stopped.
          if (terminalTurnsRef.current.has(msg.turn_id)) return;
          latestStreamTurnRef.current = msg.turn_id;
        }
        // R16: monotonic event_seq per turn drops duplicate/out-of-order deltas.
        if (msg.turn_id && msg.event_seq != null && Number.isFinite(Number(msg.event_seq))) {
          const seq = Number(msg.event_seq);
          const lastSeq = lastEventSeqByTurnRef.current.get(msg.turn_id);
          if (lastSeq !== undefined && seq <= lastSeq) return;
          lastEventSeqByTurnRef.current.set(msg.turn_id, seq);
          if (lastEventSeqByTurnRef.current.size > 64) {
            const firstKey = lastEventSeqByTurnRef.current.keys().next().value;
            lastEventSeqByTurnRef.current.delete(firstKey);
          }
        }
        setQueueNotice((prev) =>
          prev ? nextQueueNotice(prev, msg, boundSessionRef.current) : prev
        );
        const rawBubble =
          msg.bubble ||
          msg.message || {
            id: `${msg.turn_id || "turn"}:${msg.phase === "thinking" ? "thinking" : "answer"}`,
            role: "gemini",
            kind: msg.phase === "thinking" ? "thinking" : "answer",
            text: msg.delta || "",
            streaming: !msg.is_final,
            task_id: msg.task_id || null,
            turn_id: msg.turn_id,
            phase: msg.phase,
            created_at: msg.created_at || msg.timestamp || new Date().toISOString(),
            model: msg.model || null,
            thinking_level: msg.thinking_level || null,
            request_id: msg.request_id || null,
            retry_of_turn_id: msg.retry_of_turn_id || null,
          };
        const bubble = {
          ...rawBubble,
          model: rawBubble.model || msg.model || null,
          thinking_level: rawBubble.thinking_level || msg.thinking_level || null,
          request_id: rawBubble.request_id || msg.request_id || null,
          retry_of_turn_id: rawBubble.retry_of_turn_id || msg.retry_of_turn_id || null,
        };
        // Coalesce per-delta updates into one React commit (~60ms). Merge by bubble id,
        // preserving order/fields; never drop daemon-originated text.
        const pending = pendingStreamRef.current;
        const id = bubble.id || bubble.message_id;
        const key = id || `pending-${pending.size}`;
        pending.set(key, pending.has(key) ? { ...pending.get(key), ...bubble } : bubble);
        if (msg.is_final === true || bubble.streaming === false) {
          flushStream();
        } else {
          // Live stream delta must switch the send button to Stop even when the
          // panel had no pre-existing streaming snapshot (e.g. user-sent turn).
          setStreaming(true);
          if (streamFlushTimerRef.current == null) {
            streamFlushTimerRef.current = setTimeout(() => {
              streamFlushTimerRef.current = null;
              flushStream();
            }, STREAM_FLUSH_MS);
          }
        }
        return;
      }
      if (type === "gemini_turn_complete") {
        const turnId = msg.turn_id;
        if (isSuppressedStoppedTurn(turnId)) return;
        const stale = Boolean(
          turnId &&
            (terminalTurnsRef.current.has(turnId) ||
              (latestStreamTurnRef.current && latestStreamTurnRef.current !== turnId))
        );
        if (!stale) flushStream();
        if (turnId) {
          terminalTurnsRef.current.add(turnId);
          if (terminalTurnsRef.current.size > 32) {
            const first = terminalTurnsRef.current.values().next().value;
            terminalTurnsRef.current.delete(first);
          }
        }
        if (!stale) {
          setStreaming(false);
        }
        if (Array.isArray(msg.bubbles) && msg.bubbles.length) {
          setMessages((prev) => msg.bubbles.reduce((acc, b) => upsertMessage(acc, { ...b, streaming: false }), prev));
        } else if (turnId) {
          setMessages((prev) =>
            prev.map((m) => (m && m.turn_id === turnId ? { ...m, streaming: false } : m))
          );
        }
        setQueueNotice((prev) =>
          prev ? nextQueueNotice(prev, msg, boundSessionRef.current) : prev
        );
        if (!stale && (!panelOpenRef.current || document.hidden)) {
          notifyOrbMessage(turnId ? `turn:${turnId}` : `turn:${Date.now()}`);
        }
        return;
      }
      if (type === "action_required") {
        const card = msg.action || msg.card;
        if (card) {
          setActions((prev) => {
            const idx = prev.findIndex((a) => a && a.id === card.id);
            if (idx < 0) return [...prev, card];
            const copy = prev.slice();
            copy[idx] = { ...copy[idx], ...card };
            return copy;
          });
          if (shellStateRef.current?.mode !== "pwa_shell" && (!panelOpenRef.current || document.hidden)) {
            notifyOrbMessage("action:" + (card.id || Date.now()));
          }
        }
        return;
      }
      if (type === "action_resolved") {
        if (msg.card) {
          setActions((prev) =>
            prev.map((a) => (a && a.id === msg.card.id ? { ...a, ...msg.card } : a))
          );
        } else if (msg.action_id) {
          setActions((prev) =>
            prev.map((a) => (a && a.id === msg.action_id ? { ...a, status: msg.status || "resolved" } : a))
          );
        }
        return;
      }
      if (type === "overlay_command_ack") {
        // R16/R17 ack routing; shell auto-close remains gated on mode === "pwa_shell" below.
        if (msg.ok === false) {
          if (
            msg.model_enforce_failed ||
            msg.thinking_enforce_failed ||
            /MODEL_ENFORCE_FAILED|THINKING_ENFORCE_FAILED/.test(String(msg.error || msg.code || ""))
          ) {
            setModelEnforceError({
              code: msg.error || msg.code || "MODEL_ENFORCE_FAILED",
              message: msg.message || "Gemini 模型/思考强度切换失败，已中止发送",
              target_model: msg.target_model || null,
              target_thinking: msg.target_thinking || null,
              actual_model: msg.actual_model || null,
              actual_thinking: msg.actual_thinking || null,
            });
          }
          handleProxyAckError(msg);
          if (msg.command === "loop_command") {
            const actErr = String(msg.action || "");
            const pendingIdErr = resolveLoopPendingId(actErr, msg.client_action_id);
            const errFeedback = normalizeLoopAckFeedback(msg, {
              action: actErr,
              client_action_id: pendingIdErr,
              state_rev: Number(msg.state_rev || loopStateRevRef.current || 0) || 0,
              now: Date.now(),
            });
            completeLoopPending(pendingIdErr, errFeedback);
            confirmBusyRef.current = false;
            setConfirmBusy(false);
            setAdvisorDirectiveBusy("");
            if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
              setAdvisorLead(msg.advisor_lead);
            }
            setConfirmError(String(msg.message || msg.error || "操作失败"));
            showToast(`深度合作：${msg.message || msg.error || "操作失败"}`);
            return;
          }
          if (msg.action === "workspace_add_current" || msg.action === "add_current_workspace") {
            workspaceBusyRef.current = false;
            setWorkspaceBusy(false);
            if (msg.workspace_info && typeof msg.workspace_info === "object") {
              setSession((s) => ({ ...s, workspace_info: msg.workspace_info }));
            }
            setWorkspaceConfirmOpen(false);
            showToast(workspaceErrorToast(msg.error, msg.message));
            return;
          }
          if (
            ["project_memory_op", "project_memory_list", "project_memory_add", "project_memory_deactivate"].includes(
              String(msg.action || "")
            )
          ) {
            setLoopMemoryBusy(false);
            setLoopMemoryLoading(false);
            showToast(`项目记忆：${msg.message || msg.error || "操作失败"}`);
            return;
          }
          if (String(msg.action || "").startsWith("session_fork_snapshot")) {
            setLoopForkBusy(false);
            showToast(`接续快照：${msg.message || msg.error || "操作失败"}`);
            return;
          }
          if (String(msg.action || "").startsWith("lead_")) {
            setR44Busy(false);
            setR44Notice(String(msg.message || msg.error || "操作失败"));
            showToast(`主 Agent 控制：${msg.message || msg.error || "操作失败"}`);
            return;
          }
          if (msg.action === "list_workspaces" || msg.action === "get_workspaces") {
            setLoopWorkspaceListLoading(false);
            showToast(`白名单列表：${msg.message || msg.error || "刷新失败"}`);
            return;
          }
          if (msg.command === "overlay_message_action" || msg.command === "message_action") {
            showToast(`${msg.action || "操作"}失败：${msg.message || msg.error || "未知错误"}`);
          } else {
            showToast(`${msg.error || "操作失败"}${msg.message ? "：" + msg.message : ""}`);
          }
          return;
        }
        if (msg.command === "loop_command") {
          const act = String(msg.action || "");
          const ackRevHint = Number(msg.state_rev ?? msg.loop_state?.state_rev ?? msg.loop_state?.latest_event_id ?? 0) || 0;
          const prevStateRev = loopStateRevRef.current;
          const readOnlyAct = isReadOnlyLoopAction(act);
          if (!readOnlyAct) {
            const pendingId = resolveLoopPendingId(act, msg.client_action_id);
            const ackFb = normalizeLoopAckFeedback(msg, {
              action: act,
              client_action_id: pendingId,
              state_rev: ackRevHint || prevStateRev,
              now: Date.now(),
            });
            completeLoopPending(pendingId, ackFb);
          }
          if (msg.loop_state && typeof msg.loop_state === "object") {
            const lsAck = msg.loop_state;
            if (lsAck.bundle_version) checkBundleVersion(lsAck.bundle_version);
            const lsAckRev = Number(ackRevHint || lsAck.state_rev || lsAck.latest_event_id || 0) || 0;
            if (shouldAcceptStateRev(prevStateRev, lsAckRev)) {
              setLoopState(lsAck);
              if (lsAck.loop_run_id) setActiveLoopId(lsAck.loop_run_id);
              if (lsAck.collab_mode) {
                setCollabMode(normalizeCollabMode(lsAck.collab_mode));
              }
              if (typeof lsAck.deep_loop_enabled === "boolean") {
                setDeepLoopEnabled(lsAck.deep_loop_enabled);
              }
            }
          }
          loopStateRevRef.current = nextLoopStateRev(prevStateRev, ackRevHint);
          if (msg.loop_run_id) setActiveLoopId(msg.loop_run_id);
          if (msg.active_loop_id !== undefined) setActiveLoopId(msg.active_loop_id || null);
          if (msg.advisor_lead && typeof msg.advisor_lead === "object") {
            setAdvisorLead(msg.advisor_lead);
          }
          if (Array.isArray(msg.directives)) setAdvisorDirectives(msg.directives);
          if (act === "confirm_directive" || act === "reject_directive") {
            setAdvisorDirectiveBusy("");
          }
          if (act === "set_collab_mode" && msg.collab_mode) {
            const ackMode = normalizeCollabMode(msg.collab_mode);
            setCollabMode(ackMode);
            if (ackMode === "deep") {
              setLoopDrawerOpen(true);
              if (msg.auto_started) {
                setLoopGoalInput("");
              }
            } else {
              setLoopDrawerOpen(false);
              setLoopView("main");
              setR32BgMenuOpen(false);
            }
            if (ackMode === "gemini_lead") {
              try {
                sendRef.current?.({
                  type: "loop_command",
                  action: "list_directives",
                  advisor_session_id: msg.advisor_session_id || sessionRef.current.advisor_session_id,
                  ag_session_id: msg.ag_session_id || sessionRef.current.ag_session_id,
                });
              } catch (e) {}
            }
          }
          if (act === "start_loop" || act === "resume_loop") setCollabMode("deep");
          if (msg.collab_mode) {
            const ackSessionMode = normalizeCollabMode(msg.collab_mode);
            setSession((prev) =>
              prev
                ? {
                    ...prev,
                    collab_mode: ackSessionMode,
                    active_loop_id: msg.active_loop_id !== undefined ? msg.active_loop_id : prev.active_loop_id,
                  }
                : prev
            );
          }
          if (typeof msg.deep_loop_enabled === "boolean") setDeepLoopEnabled(msg.deep_loop_enabled);
          if (act === "get_shadow_diff") setLoopShadowDetail(msg);
          if (act === "get_escalation_bundle") {
            setLoopBundleDetail(msg);
            setLoopResetStreak(Boolean(msg?.gemini_recommendation?.suggest_reset_streak));
          }
          if (act === "get_policy" || act === "set_policy" || act === "set_auto_policy") {
            if (msg.auto_policy_mode || msg.policy || msg.auto_policy_enabled !== undefined) {
              setLoopPolicy(msg);
            }
            setLoopPolicyConfirmPending(false);
          }
          if (act === "get_metrics") setLoopMetrics(msg);
          if (act === "get_events") setLoopEvents(msg);
          if (act === "gc_preview" || act === "run_gc" || act === "gc") {
            setLoopGCPreview(msg);
          }
          if (["plan_graph_get", "get_plan_graph", "plan_graph_patch", "plan_graph_override"].includes(act)) {
            const pgNext = { ...msg };
            delete pgNext.loop_state;
            setLoopPlanGraph(pgNext);
          }
          if (
            ["autonomy_status", "enable_autonomy", "autonomy_enable", "pause_autonomy", "autonomy_pause", "resume_autonomy", "autonomy_resume", "cancel_autonomy", "autonomy_cancel", "revoke_autonomy", "autonomy_revoke"].includes(act)
          ) {
            if (msg.autonomy && typeof msg.autonomy === "object") {
              setLoopState((prev) => (prev ? { ...prev, autonomy: msg.autonomy } : prev));
            } else if ("status" in msg || "grant" in msg || "feature_enabled" in msg) {
              const autonomyView = {};
              for (const k of [
                "loop_run_id", "feature_enabled", "enabled", "active", "status",
                "grant", "active_grant", "plan_hash", "scope_hash", "plan_drift",
                "scope_drift", "requires_reauth", "kill_switch_active",
                "manager_running", "defaults", "blocker", "blockers",
              ]) {
                if (msg[k] !== undefined) autonomyView[k] = msg[k];
              }
              setLoopState((prev) =>
                prev ? { ...prev, autonomy: { ...(prev.autonomy || {}), ...autonomyView } } : prev
              );
            }
          }
          if (
            ["plan_review_status", "plan_review_run", "run_plan_review", "review_plan_quality", "plan_review_cancel", "cancel_plan_review", "plan_review_list", "list_plan_reviews", "plan_review_decision", "decide_plan_review", "plan_review_decide"].includes(act)
          ) {
            if (msg.plan_review && typeof msg.plan_review === "object") {
              setLoopPlanReview((prev) => ({ ...(prev || {}), ...msg.plan_review }));
            } else if (act === "plan_review_list" || act === "list_plan_reviews") {
              setLoopPlanReview((prev) => ({
                ...(prev || {}),
                ...(msg.status && typeof msg.status === "object" ? msg.status : {}),
                reviews: Array.isArray(msg.reviews) ? msg.reviews : [],
              }));
            } else {
              const reviewPatch = {};
              for (const k of [
                "enabled", "feature_enabled", "max_concurrent", "timeout_seconds",
                "default_reviewer_kind", "default_reviewer_role", "default_reviewer_provider",
                "write_tools", "running", "reviews",
              ]) {
                if (msg[k] !== undefined) reviewPatch[k] = msg[k];
              }
              let latestReviewPatch = null;
              if (msg.latest_review && typeof msg.latest_review === "object") {
                latestReviewPatch = msg.latest_review;
              } else if (msg.review && typeof msg.review === "object") {
                latestReviewPatch = msg.review;
              } else if (msg.review_id) {
                latestReviewPatch = msg;
              }
              setLoopPlanReview((prev) => {
                const nextPatch = { ...reviewPatch };
                if (latestReviewPatch) {
                  nextPatch.latest_review = { ...(prev?.latest_review || {}), ...latestReviewPatch };
                } else if (
                  (act === "plan_review_run" || act === "run_plan_review" || act === "review_plan_quality") &&
                  prev?.latest_review
                ) {
                  nextPatch.latest_review = {
                    ...prev.latest_review,
                    ...(msg.status ? { status: msg.status } : {}),
                  };
                }
                return { ...(prev || {}), ...nextPatch };
              });
            }
          }
          if (!readOnlyAct && !msg.loop_state && !["set_collab_mode", "start_loop", "resume_loop"].includes(act)) {
            requestLoopStateRefresh();
          }
          if (act === "trigger_blind_review" || act === "request_blind_review") {
            setLoopBlindReviewSession("");
          }
          if (["approve_and_release", "request_diff_gate", "accept_phase", "reject_phase"].includes(act)) {
            confirmBusyRef.current = false;
            setConfirmBusy(false);
            setConfirmStep("IDLE");
            setConfirmWarnAck(false);
            setConfirmError("");
          }
          const loopAckLabels = {
            approve_and_release: "已批准并放行",
            cancel_release_arm: "已撤销待放行",
            cancel_phase_authorization: "已撤销阶段授权",
            apply_shadow: "已放行并应用沙箱改动",
            discard_shadow: "已放弃沙箱改动",
            recover_escalation: "已提交升级恢复指令",
            refresh_baseline: "已刷新 L3 基线",
            probe_tier1: "已完成 Tier 1 能力探测",
            get_escalation_bundle: "已拉取升级诊断包",
            get_shadow_diff: "已拉取沙箱冲突详情",
            set_collab_mode:
              msg.collab_mode === "gemini_lead"
                ? "已开启 Gemini 主导，等待 Gemini 提出指令（需本地确认）"
                : msg.collab_mode === "deep"
                ? msg.auto_started
                  ? "深度合作已开启并自动启动任务"
                  : msg.resumed
                    ? "已回到深度合作（复用当前任务）"
                    : msg.needs_goal
                      ? "已开启深度合作，请输入本次任务目标"
                      : msg.auto_start_blocked === "KILL_SWITCH"
                        ? "Kill Switch 已激活：仅进入只读工作台"
                        : msg.auto_start_blocked
                          ? `深度合作已开启，但自动启动未完成：${msg.auto_start_blocked}`
                          : "已开启深度合作"
                : "已切换为日常咨询（后台深度任务继续运行）",
            start_loop: "深度合作已启动，请先审方案/保存路线图",
            approve_roadmap: "路线图已审批放行",
            confirm_order: "已放行当前工单执行",
            request_diff_gate: "已发起改动审查",
            accept_phase: "阶段已验收通过",
            reject_phase: "已打回当前阶段",
            rollback_phase: "已中止并回滚当前阶段",
            cancel_phase: "已取消当前阶段",
            snapshot: "已封存交接快照",
            seal_loop: "已封存交接快照",
            resume_loop: "已接续到深度合作",
            review_plan: "已发起方案审查",
            get_policy: "已刷新半自动策略",
            set_policy: "已切换半自动策略",
            confirm_directive: "已在本地确认放行指令",
            reject_directive: "已在本地拒绝指令",
            set_full_auto_mode: "已切换全自动授权模式",
            set_auto_policy: "已更新半自动策略（本地二次确认）",
            get_metrics: "已刷新阶段指标",
            get_events: "已刷新时间线事件",
            gc_preview: "已完成 GC 预览（未执行删除）",
            run_gc: "已执行 GC 清理",
            gc: "已执行 GC 清理",
            trigger_blind_review: "已发起独立盲审请求",
            request_blind_review: "已发起独立盲审请求",
            enable_autonomy: "无人值守已开启（本机）",
            autonomy_enable: "无人值守已开启（本机）",
            pause_autonomy: "无人值守已暂停",
            resume_autonomy: "无人值守已恢复",
            cancel_autonomy: "无人值守已取消",
            revoke_autonomy: "无人值守授权已撤销",
            plan_graph_get: "已刷新计划图",
            get_plan_graph: "已刷新计划图",
            plan_graph_patch: "计划图已更新",
            plan_graph_override: "计划图已手动覆盖",
            plan_review_run: "挑毛病审查已开始",
            plan_review_cancel: "挑毛病审查已取消",
            plan_review_decision: "已记录审查决定",
          };
          showToast(loopAckLabels[act] || `深度合作操作完成：${act}`);
          return;
        }
        if (String(msg.action || "").startsWith("lead_")) {
          const act = String(msg.action || "");
          const ctrl = msg.control && typeof msg.control === "object" ? msg.control : null;
          if (ctrl) {
            setR44Control(ctrl);
          } else if (typeof msg.paused === "boolean" || typeof msg.control_owner === "string" || typeof msg.paused_writes === "boolean") {
            setR44Control((prev) => ({
              ...prev,
              paused: typeof msg.paused === "boolean" ? msg.paused : prev.paused,
              control_owner: typeof msg.control_owner === "string" ? msg.control_owner : prev.control_owner,
              paused_writes: typeof msg.paused_writes === "boolean" ? msg.paused_writes : prev.paused_writes,
            }));
          }
          if (Array.isArray(msg.commands)) setR44Commands(msg.commands);
          if (msg.index && typeof msg.index === "object") setR44MemoryIndex(msg.index);
          else if (act === "lead_memory_index" && typeof msg.content === "string") setR44MemoryIndex(msg);
          if (Array.isArray(msg.docs)) setR44MemoryDocs(msg.docs);
          if (act === "lead_memory_read" && msg.doc_id) setR44MemoryRead(msg);
          if (msg.receipt && typeof msg.receipt === "object") setR44Notice(formatLeadReceipt(msg.receipt));
          setR44Busy(false);
          const leadToastLabels = {
            lead_takeover: "已切换为人工接管（已同步所有工作区绑定）",
            lead_handback: "已交还主导权给 Gemini（已解除本地锁定）",
            lead_stop: "已开启紧急急停（所有远程写操作已熔断）",
            lead_resume_writes: "已解除紧急急停（恢复远程写操作）",
            lead_pause: "已暂停自动执行",
            lead_resume: "已恢复自动执行",
            lead_confirm: "已确认执行该指令",
            lead_reject: "已拒绝该指令",
          };
          if (msg.ok === false) {
            showToast(`操作失败：${msg.message || msg.error || act}`);
          } else if (leadToastLabels[act]) {
            const syncSuffix =
              typeof msg.synced_bindings === "number" && msg.synced_bindings > 0
                ? `（同步 ${msg.synced_bindings} 条绑定）`
                : "";
            showToast(`${leadToastLabels[act]}${syncSuffix}`);
          }
          if (["lead_confirm", "lead_reject", "lead_stop", "lead_resume_writes", "lead_pause", "lead_resume", "lead_takeover", "lead_handback"].includes(act)) {
            try {
              sendRef.current?.({
                type: "overlay_action",
                action: "lead_status",
                advisor_session_id: sessionRef.current.advisor_session_id,
                ag_session_id: sessionRef.current.ag_session_id,
              });
              sendRef.current?.({
                type: "overlay_action",
                action: "lead_commands",
                advisor_session_id: sessionRef.current.advisor_session_id,
                ag_session_id: sessionRef.current.ag_session_id,
              });
            } catch (e) {}
          }
          return;
        }
        if (msg.command === "overlay_message_action" || msg.command === "message_action") {
          const act = String(msg.action || "");
          if (act === "view_thinking" || act === "get_thinking" || act === "thinking" || act === "show_thinking") {
            setThinkingModal({
              title: "思考步骤",
              text: String(msg.thinking || ""),
              has_thinking: Boolean(msg.has_thinking || String(msg.thinking || "").trim()),
              model: msg.model || null,
              thinking_level: msg.thinking_level || null,
              message_id: msg.message_id || null,
              turn_id: msg.turn_id || null,
            });
          } else if (act === "edit" && msg.prefill_only) {
            const oldText = String(msg.text || "");
            const targetEdit = {
              message_id: msg.message_id || null,
              turn_id: msg.turn_id || null,
              text: oldText,
              mode: "edit",
            };
            setEditTarget(targetEdit);
            editTargetRef.current = targetEdit;
            setPanelOpen(true);
            panelOpenRef.current = true;
            setInputOpen(true);
            setTimeout(() => {
              const api = composerApiRef.current;
              if (api && typeof api.setText === "function") api.setText(oldText);
            }, 0);
            showToast("已载入原消息，修改后发送将撤回旧消息并重新发送");
          } else if (act === "withdraw") {
            const ids = new Set(
              (Array.isArray(msg.deleted_message_ids) ? msg.deleted_message_ids : [])
                .filter((x) => typeof x === "string" && x)
            );
            if (msg.message_id) ids.add(msg.message_id);
            const tid = msg.turn_id || null;
            if (ids.size || tid) {
              setMessages((prev) =>
                prev.filter((m) => {
                  if (!m || typeof m !== "object") return false;
                  const mid = m.id || m.message_id;
                  if (mid && ids.has(mid)) return false;
                  if (tid && m.turn_id === tid) return false;
                  return true;
                })
              );
            }
            setEditTarget((cur) => (cur && cur.message_id && ids.has(cur.message_id) ? null : cur));
            showToast("已撤回消息");
          } else if (act === "withdraw_and_edit" && msg.edited) {
            setEditTarget(null);
            editTargetRef.current = null;
            setQueueNotice((prev) => nextQueueNotice(prev, msg, boundSessionRef.current));
            showToast(
              msg.status === "queued"
                ? `已撤回并重新发送（排队第 ${Number(msg.queue_position) || 1} 位）`
                : "已撤回旧消息并重新发送"
            );
          } else if (act === "retry" || act === "regenerate" || act === "resend") {
            setQueueNotice((prev) => nextQueueNotice(prev, msg, boundSessionRef.current));
            showToast(
              msg.status === "queued"
                ? `已提交重试，排队第 ${Number(msg.queue_position) || 1} 位`
                : "已提交重新生成回复请求"
            );
          }
          return;
        }
        if (Array.isArray(msg.data_request_grants)) {
          setDataGrants(normalizeGrants(msg.data_request_grants));
        }
        if (msg.shell_state && typeof msg.shell_state === "object") {
          const prevMode = prevShellModeRef.current ?? shellStateRef.current?.mode;
          setShellState(msg.shell_state);
          if (msg.shell_state.mode === "pwa_shell") {
            if (prevMode !== "pwa_shell" && !openDropdownRef.current) {
              setPanelOpen(false);
              setPanelActive(false);
              setOpenDropdownId(null);
            }
          }
          prevShellModeRef.current = msg.shell_state.mode || null;
        }
        if (
          msg.action === "set_shell_mode" ||
          msg.action === "toggle_shell_window" ||
          msg.action === "shell_focus_escape" ||
          msg.action === "shell_set_opacity"
        ) {
          if (shellStateRef.current?.mode === "pwa_shell" && !openDropdownRef.current) {
            setPanelOpen(false);
            setOpenDropdownId(null);
          }
        }
        if (msg.command === "overlay_action" && msg.action === "open_console" && msg.url) {
          try {
            window.open(msg.url, "_blank", "noopener,noreferrer");
          } catch (e) {}
        }
        if (
          msg.command === "overlay_action" &&
          (msg.action === "workspace_add_current" ||
            msg.action === "add_current_workspace" ||
            msg.action === "get_workspace_info" ||
            msg.action === "workspace_status")
        ) {
          const info = msg.workspace_info && typeof msg.workspace_info === "object" ? msg.workspace_info : null;
          if (info) setSession((s) => ({ ...s, workspace_info: info }));
          if (msg.action === "workspace_add_current" || msg.action === "add_current_workspace") {
            workspaceBusyRef.current = false;
            setWorkspaceBusy(false);
            setWorkspaceConfirmOpen(false);
            showToast(workspaceSuccessToast(info));
          }
        }
        if (msg.action === "list_workspaces" || msg.action === "get_workspaces") {
          if (Array.isArray(msg.workspaces)) setLoopWorkspaceList(msg.workspaces);
          const info = msg.workspace_info && typeof msg.workspace_info === "object" ? msg.workspace_info : null;
          if (info) setSession((s) => ({ ...s, workspace_info: info }));
          setLoopWorkspaceListLoading(false);
          showToast(`已只读刷新白名单清单（${Array.isArray(msg.workspaces) ? msg.workspaces.length : 0} 项）`);
          return;
        }
        if (
          ["project_memory_op", "project_memory_list", "project_memory_add", "project_memory_deactivate"].includes(
            String(msg.action || "")
          )
        ) {
          setLoopMemoryBusy(false);
          setLoopMemoryLoading(false);
          if (Array.isArray(msg.memories)) setLoopMemoryEntries(msg.memories);
          const memoryAction = String(msg.memory_action || "list").toLowerCase();
          if (memoryAction === "upsert") {
            setLoopMemoryTitle("");
            setLoopMemoryContent("");
            showToast("已新增项目记忆");
          } else if (memoryAction === "deactivate") {
            showToast("已停用项目记忆");
          } else {
            showToast(
              `已加载 ${Number(msg.count != null ? msg.count : Array.isArray(msg.memories) ? msg.memories.length : 0)} 条活跃项目记忆`
            );
          }
          return;
        }
        if (String(msg.action || "").startsWith("session_fork_snapshot")) {
          setLoopForkBusy(false);
          setLoopForkSnapshot(msg);
          const forkAction = String(msg.fork_action || "get").toLowerCase();
          showToast(forkAction === "save" ? "已封存当前阶段并生成六字段快照" : "已生成接续快照");
          return;
        }
        if (msg.action === "cycle_hooks_mode" && msg.auto_submit_mode) {
          setSession((s) => ({ ...s, auto_submit_mode: msg.auto_submit_mode }));
          showToast(`Hooks 模式：${msg.auto_submit_mode}`);
        }
        if (msg.handoff_status && typeof msg.handoff_status === "object") {
          setSession((s) => ({
            ...s,
            handoff_status: msg.handoff_status,
            paused_writes: Boolean(
              msg.handoff_status.kill_switch ?? msg.handoff_status.paused_writes ?? s.paused_writes
            ),
            auto_submit_mode: msg.handoff_status.auto_submit_mode || msg.auto_submit_mode || s.auto_submit_mode,
          }));
        }
        if (
          (msg.action === "set_hooks_mode" || msg.action === "hooks_mode" || msg.action === "cycle_hooks_mode") &&
          msg.auto_submit_mode
        ) {
          setSession((s) => ({ ...s, auto_submit_mode: msg.auto_submit_mode }));
          showToast(`Hooks 模式：${autoSubmitModeLabel(msg.auto_submit_mode)}`);
        }
        if (
          msg.action === "set_paused_writes" ||
          msg.action === "toggle_paused_writes" ||
          msg.action === "kill_switch" ||
          msg.action === "toggle_kill_switch" ||
          msg.action === "emergency_stop" ||
          msg.command === "set_paused_writes" ||
          msg.command === "toggle_paused_writes"
        ) {
          const pausedNow = Boolean(msg.paused_writes ?? msg.kill_switch);
          setSession((s) => ({ ...s, paused_writes: pausedNow }));
          showToast(pausedNow ? "已开启急停：自动交接已阻断" : "急停已解除：自动交接已恢复");
        }
        if (msg.action === "tunnel_toggle" || msg.action === "tunnel_start" || msg.action === "tunnel_stop") {
          setSession((s) => ({
            ...s,
            tunnel_running: !!msg.tunnel_running,
            remote_mcp_url: msg.remote_mcp_url || null,
          }));
          showToast(msg.tunnel_running ? "公网隧道已开启" : "公网隧道已关闭");
        }
        if (msg.action === "seal_reset") {
          showToast("已封存并重置云端对话绑定");
        }
        if (msg.action === "set_gemini_model" || msg.action === "set_gemini_thinking") {
          if (msg.gemini_ui_state) setGeminiUi(normalizeUiState(msg.gemini_ui_state));
          setModelEnforceError(null);
          showToast(
            msg.deferred
              ? "偏好已保存，将在下一轮发送前自动应用"
              : msg.bridge_connected
                ? "已请求 Gemini 网页调整模型/思考"
                : "偏好已保存，将在连接 Gemini 后生效"
          );
        }
        if (msg.action === "refresh_gemini_ui" || msg.action === "get_gemini_ui_state") {
          if (msg.gemini_ui_state) setGeminiUi(normalizeUiState(msg.gemini_ui_state));
          showToast(msg.bridge_connected ? "已请求读取 Gemini 模型/思考选项" : "Gemini PWA 伴生扩展离线，无法读取网页控件");
        }
        if (
          msg.action === "clear_permission_rules" ||
          msg.action === "revoke_permission_rule" ||
          msg.action === "list_permission_rules"
        ) {
          if (msg.permission_policy) setPermissionPolicy(normalizePolicy(msg.permission_policy));
          if (msg.action === "list_permission_rules") {
            showToast(`当前自定义自动授权规则：${Number(msg.permission_policy?.custom_count || 0)} 条`);
          } else {
            showToast(`已移除 ${Number(msg.removed || 0)} 条自动授权规则`);
          }
        }
        if (msg.action === "resolve_action" && msg.permission_decision) {
          const decision = msg.permission_decision;
          showToast(decision.decision === "deny" ? "已拒绝该工具授权" : "已发送工具授权决定");
        }
        if (msg.action === "resolve_action" && msg.data_request_result) {
          const dr = msg.data_request_result;
          if (dr.ok === false) {
            showToast(`数据请求失败：${dr.error || "未知错误"}`);
          } else if (dr.status === "DENIED") {
            showToast("已拒绝 Gemini 的数据读取请求");
          } else if (dr.status === "DELIVERED") {
            showToast(`已批准并发送数据（${(dr.included_files || []).length} 个文件）`);
          } else if (dr.status === "DELIVERY_FAILED") {
            showToast(`已批准但投递失败：${dr.error || "伴生扩展离线"}`);
          } else {
            showToast(`数据请求状态：${dr.status || "已处理"}`);
          }
        }
        if (msg.action === "revoke_data_grants") {
          const removed = Number(msg.removed || 0);
          showToast(removed > 0 ? `已撤销 ${removed} 项本会话数据读取授权` : "本会话没有可撤销的数据读取授权");
        }
        if (
          msg.command === "user_send_to_gemini" ||
          msg.command === "proxy_send_prompt" ||
          msg.command === "cancel_queued_prompt" ||
          msg.command === "cancel_queued_turn"
        ) {
          setQueueNotice((prev) => nextQueueNotice(prev, msg, boundSessionRef.current));
          if (
            (msg.command === "user_send_to_gemini" || msg.command === "proxy_send_prompt") &&
            msg.ok !== false &&
            msg.status === "queued"
          ) {
            const pos = Number(msg.queue_position) || 0;
            showToast(pos > 0 ? `已加入队列 · 第 ${pos} 位` : "已加入队列，等待当前对话完成");
          } else if (
            (msg.command === "cancel_queued_prompt" || msg.command === "cancel_queued_turn") &&
            msg.ok === true &&
            msg.cancelled !== false
          ) {
            showToast("已取消排队请求");
          }
        }
        return;
      }
      if (type === "gemini_ui_state") {
        const sid = msg.advisor_session_id;
        if (!sid || sid === sessionRef.current.advisor_session_id) {
          setGeminiUi(normalizeUiState(msg.state || msg));
        }
        return;
      }
      if (type === "permission_policy_changed") {
        setPermissionPolicy(
          normalizePolicy(
            msg.permission_policy || { rules: Array.isArray(msg.permission_rules) ? msg.permission_rules : [] }
          )
        );
        return;
      }
      if (type === "data_request_grants_updated") {
        const sid = msg.advisor_session_id;
        if (!sid || sid === sessionRef.current.advisor_session_id) {
          setDataGrants(normalizeGrants(msg.data_request_grants));
        }
        return;
      }
      if (type === "turn_queue_update") {
        setQueueNotice((prev) => nextQueueNotice(prev, msg, boundSessionRef.current));
        if (msg.status === "promoted") {
          showToast("已轮到当前对话，正在发送…");
        } else if (msg.status === "timeout" || msg.status === "failed") {
          showToast(
            msg.message || (msg.status === "timeout" ? "排队请求超时，已释放队列" : "排队请求发送失败")
          );
        } else if (msg.status === "superseded") {
          showToast("排队请求已被新的发送替代");
        }
        return;
      }
      if (type === "turn_rejected") {
        showToast(String(msg.message || msg.code || "已忽略不匹配的事件").slice(0, 160));
        return;
      }
      if (type === "dispatch_status") {
        setQueueNotice((prev) =>
          prev ? nextQueueNotice(prev, msg, boundSessionRef.current) : prev
        );
        if (msg.dispatched === false) {
          showToast("Gemini PWA 伴生扩展离线，消息已排队但未自动发送");
        }
        return;
      }
      if (type === "shadow_checkpoint") {
        if (msg.checkpoint) setShadowCheckpoints((prev) => [msg.checkpoint, ...prev].slice(0, 16));
        return;
      }
      if (type === "shadow_verdict_ready") {
        if (msg.bubble) setMessages((prev) => upsertMessage(prev, msg.bubble));
        if (msg.checkpoint) setShadowCheckpoints((prev) => [msg.checkpoint, ...prev].slice(0, 16));
        return;
      }
      if (type === "tunnel_state_changed") {
        setSession((s) => ({
          ...s,
          tunnel_running: !!msg.running,
          remote_mcp_url: msg.remote_mcp_url || null,
        }));
        return;
      }
      if (type === "session_mode_changed") {
        if (msg.advisor_session_id === sessionRef.current.advisor_session_id || !msg.advisor_session_id) {
          setSession((s) => ({ ...s, auto_submit_mode: msg.auto_submit_mode || s.auto_submit_mode }));
        }
        return;
      }
      if (type === "paused_writes_changed") {
        setSession((s) => ({
          ...s,
          paused_writes: Boolean(msg.paused_writes ?? msg.kill_switch ?? s.paused_writes),
          handoff_status:
            msg.handoff_status && typeof msg.handoff_status === "object" ? msg.handoff_status : s.handoff_status,
        }));
        return;
      }
      if (type === "handoff_status") {
        const sid = msg.advisor_session_id;
        if (!sid || sid === sessionRef.current.advisor_session_id) {
          setSession((s) => ({
            ...s,
            handoff_status: msg,
            paused_writes: typeof msg.kill_switch === "boolean" ? msg.kill_switch : s.paused_writes,
            auto_submit_mode: msg.auto_submit_mode || s.auto_submit_mode,
          }));
        }
        return;
      }
      if (type === "handoff_state_changed") {
        const sid = msg.advisor_session_id;
        if (!sid || sid === sessionRef.current.advisor_session_id) {
          setSession((s) => {
            const prev = s.handoff_status && typeof s.handoff_status === "object" ? s.handoff_status : {};
            return {
              ...s,
              handoff_status: {
                ...prev,
                ...msg,
                last_handoff: msg.handoff && typeof msg.handoff === "object" ? msg.handoff : msg,
              },
            };
          });
        }
        return;
      }
      if (type === "orb_state_changed") {
        const sid = msg.advisor_session_id;
        if (!sid || sid === sessionRef.current.advisor_session_id) {
          setOrbState(msg.state || msg.orb_state || "IDLE");
          if (typeof msg.pending_count === "number") setPendingCount(msg.pending_count);
        }
        return;
      }
      if (type === "session_switched") {
        // R18: global session_switched broadcasts must never mutate this
        // overlay's bound session. Per-connection switches use the direct
        // switch_session -> overlay_init response instead.
        return;
      }
      if (type === "workspace_status_changed") {
        const info = msg.workspace_info || msg.workspace;
        if (info && typeof info === "object") {
          const cur = sessionRef.current || {};
          const msgSid = info.advisor_session_id || msg.advisor_session_id;
          const msgAg = info.ag_session_id || msg.ag_session_id;
          const matchSid = !msgSid || !cur.advisor_session_id || msgSid === cur.advisor_session_id;
          const matchAg = !msgAg || !cur.ag_session_id || msgAg === cur.ag_session_id;
          if (matchSid && matchAg) setSession((s) => ({ ...s, workspace_info: info }));
        }
        return;
      }
      if (type === "process_log_appended") {
        const entry = normalizeLog(msg);
        if (entry) setLogs((prev) => [...prev.slice(-249), entry]);
        return;
      }
      if (type === "full_resync") {
        sendRef.current({ type: "overlay_resync" });
        return;
      }
      if (type === "task_state_changed" || type === "task_created" || type === "verdict_ready") {
        if (typeof msg.pending_count === "number") setPendingCount(msg.pending_count);
        return;
      }
      if (type === "proxy_stop_ack") {
        setStopPending(false);
        if (msg.ok) {
          const stoppedTurn = msg.turn_id || latestStreamTurnRef.current || null;
          stoppedTurnRef.current = stoppedTurn;
          stopSuppressUntilRef.current = Date.now() + 2500;
          if (streamFlushTimerRef.current != null) {
            clearTimeout(streamFlushTimerRef.current);
            streamFlushTimerRef.current = null;
          }
          pendingStreamRef.current.clear();
          setMessages((prev) =>
            prev.map((m) => {
              if (!m || !m.streaming) return m;
              if (!stoppedTurn || !m.turn_id || m.turn_id === stoppedTurn) {
                return { ...m, streaming: false };
              }
              return m;
            })
          );
          if (stoppedTurn) {
            terminalTurnsRef.current.add(stoppedTurn);
            if (terminalTurnsRef.current.size > 32) {
              const first = terminalTurnsRef.current.values().next().value;
              terminalTurnsRef.current.delete(first);
            }
          }
          setStreaming(false);
          setQueueNotice((prev) =>
            prev ? nextQueueNotice(prev, msg, boundSessionRef.current) : prev
          );
          showToast(msg.already_stopped ? "当前没有正在生成的回复" : "已停止生成");
        } else {
          showToast(`停止失败：${msg.message || msg.code || "unknown"}`);
        }
        return;
      }
      if (type === "proxy_upload_ack") {
        const uploadId = msg.upload_id || "";
        const ok = msg.ok === true;
        const errText = msg.error || msg.message || msg.code || "上传失败";
        setAttachments((prev) =>
          prev.map((a) =>
            a.id === uploadId
              ? { ...a, status: ok ? "uploaded" : "error", error: ok ? "" : errText }
              : a
          )
        );
        if (!ok) showToast(`附件上传失败：${errText}`);
        return;
      }
      if (type === "proxy_sessions_list") {
        setHistoryLoading(false);
        if (msg.ok === false) {
          const errText = msg.message || msg.error || msg.code || "读取历史会话失败";
          setHistoryError(errText);
          showToast(errText);
          return;
        }
        const list = Array.isArray(msg.sessions) ? msg.sessions : [];
        setHistorySessions(list);
        setHistoryError(list.length ? "" : msg.message || "未发现历史会话");
        return;
      }
      if (type === "proxy_session_snapshot") {
        setHistorySwitching(false);
        if (msg.ok === false) {
          const errText = msg.message || msg.error || msg.code || "切换历史会话失败";
          showToast(errText);
          setHistoryError(errText);
          return;
        }
        const title = msg.title || "历史会话";
        const sid = msg.session_id || msg.advisor_session_id || "hist";
        setMessages(snapshotTurnsToMessages(msg.turns, sid, title));
        setStreaming(false);
        setStopPending(false);
        setHistorySnapshotTitle(title);
        setHistoryOpen(false);
        showToast(`已切换到历史会话：${title}`);
        return;
      }
      if (type === "error" && msg.error) {
        if (msg.error !== "SESSION_NOT_FOUND") showToast(`Daemon 错误：${msg.error}`);
      }
    },
    [
      showToast,
      flushStream,
      handleProxyAckError,
      isSuppressedStoppedTurn,
      updateConnDiag,
      checkBundleVersion,
      recordLoopFeedback,
      completeLoopPending,
      resolveLoopPendingId,
      applyLoopStateFresh,
      requestLoopStateRefresh,
    ]
  );

  useEffect(() => {
    let stopped = false;
    let ws = null;
    let retry = 0;
    let timer = null;

    function schedule() {
      if (stopped) return;
      const delay = nextReconnectDelay(retry);
      retry = Math.min(retry + 1, 8);
      clearTimeout(timer);
      timer = setTimeout(connect, delay);
    }

    async function connect() {
      if (stopped) return;
      if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
      setConnection((prev) => (prev === "online" ? prev : "connecting"));
      probeDaemonHealthz();
      try {
        const res = await fetch(`${BASE}/overlay/handshake`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Advisor-Overlay": "1" },
          body: "{}",
          cache: "no-store",
        });
        if (!res.ok) throw new Error(`handshake ${res.status}`);
        const data = await res.json();
        if (!data || !data.ok || !data.local_token) throw new Error("invalid handshake");
        if (stopped) return;
        setInfo(data);
        try {
          void refreshDesktopState(data.local_token);
        } catch (e) {}
        if (data.shell_state && typeof data.shell_state === "object") {
          prevShellModeRef.current = data.shell_state.mode || null;
          setShellState(data.shell_state);
        }
        bootRef.current = data.boot_id || null;
        const url = data.ws_url_overlay || data.ws_url || `ws://127.0.0.1:${data.local_port}/ws?role=ag_overlay`;
        ws = new WebSocket(url);
        wsRef.current = ws;
        ws.onopen = () => {
          retry = 0;
          authOkResetRef.current = false;
          updateConnDiag({ authOk: false, authTimedOut: false });
          if (authTimerRef.current) clearTimeout(authTimerRef.current);
          authTimerRef.current = setTimeout(() => {
            if (!stopped && !authOkResetRef.current) {
              updateConnDiag((prev) => ({ ...prev, authTimedOut: true, authError: "AUTH_TIMEOUT" }));
              probeDaemonHealthz();
              try {
                ws.close();
              } catch (e) {}
            }
          }, 7000);
          try {
            const boundNow = boundSessionRef.current || {};
            const binding = buildOverlayAuthBinding({
              session: {
                ...(sessionRef.current || {}),
                advisor_session_id:
                  boundNow.advisor_session_id || sessionRef.current?.advisor_session_id || null,
                ag_session_id: boundNow.ag_session_id || sessionRef.current?.ag_session_id || null,
                session_nonce: boundNow.session_nonce || sessionRef.current?.session_nonce || null,
              },
              detectedAg: detectAgSessionFromDom(),
              lastAg: lastAgRef.current,
              sessionNonce: boundNow.session_nonce || sessionRef.current?.session_nonce || null,
            });
            authSentBindingRef.current = binding.session_binding ? binding : null;
            awaitingInitialInitRef.current = true;
            const authFrame = {
              type: "auth",
              token: data.local_token,
              protocol_version: 1,
              last_boot_id: data.boot_id || null,
              last_seq: 0,
            };
            if (binding.session_binding) {
              authFrame.session_binding = true;
              if (binding.advisor_session_id) authFrame.advisor_session_id = binding.advisor_session_id;
              if (binding.ag_session_id) authFrame.ag_session_id = binding.ag_session_id;
              if (binding.session_nonce) authFrame.session_nonce = binding.session_nonce;
            }
            ws.send(JSON.stringify(authFrame));
          } catch (e) {}
        };
        ws.onmessage = (ev) => {
          try {
            handleMessage(JSON.parse(ev.data));
          } catch (e) {}
        };
        ws.onerror = () => {};
        ws.onclose = () => {
          if (wsRef.current === ws) wsRef.current = null;
          awaitingInitialInitRef.current = false;
          authSentBindingRef.current = null;
          if (authTimerRef.current) {
            clearTimeout(authTimerRef.current);
            authTimerRef.current = null;
          }
          updateConnDiag((prev) => ({
            ...prev,
            authOk: false,
            authTimedOut: Boolean(prev.authTimedOut && !authOkResetRef.current),
            wsFailures: Number(prev.wsFailures || 0) + 1,
          }));
          setConnection("offline");
          setOrbState("OFFLINE");
          setStreaming(false);
          probeDaemonHealthz();
          if (!stopped) schedule();
        };
      } catch (e) {
        if (authTimerRef.current) {
          clearTimeout(authTimerRef.current);
          authTimerRef.current = null;
        }
        updateConnDiag((prev) => ({
          ...prev,
          authOk: false,
          wsFailures: Number(prev.wsFailures || 0) + 1,
        }));
        setConnection("offline");
        setOrbState("OFFLINE");
        probeDaemonHealthz();
        if (!stopped) schedule();
      }
    }

    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      if (authTimerRef.current) {
        clearTimeout(authTimerRef.current);
        authTimerRef.current = null;
      }
      try {
        if (ws) ws.close();
      } catch (e) {}
      wsRef.current = null;
    };
  }, [handleMessage, probeDaemonHealthz, updateConnDiag, refreshDesktopState]);

  useEffect(() => {
    saveR28PanelSize(undefined, panelSize);
  }, [panelSize]);

  useEffect(() => {
    return () => {
      for (const timer of loopPendingTimersRef.current.values()) clearTimeout(timer);
      loopPendingTimersRef.current.clear();
    };
  }, []);

  useEffect(() => {
    const onResize = () => {
      setViewportTick((t) => t + 1);
      setPanelSize((cur) =>
        clampR28PanelSize(cur, { width: window.innerWidth || 1280, height: window.innerHeight || 800 })
      );
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  useEffect(() => {
    if (confirmStep === "IDLE") return undefined;
    const onKey = (ev) => {
      if (ev.key === "Escape" && !confirmBusyRef.current) {
        ev.preventDefault();
        setConfirmStep("IDLE");
        setConfirmError("");
        setConfirmWarnAck(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [confirmStep]);

  useEffect(() => {
    function checkSession(force) {
      const detected = detectAgSessionFromDom();
      if (!detected) return;
      const bound = boundSessionRef.current || {};
      if (!force && detected === lastAgRef.current) return;
      if (detected === pendingAgSwitchRef.current) return;
      if (!force && Date.now() < agSwitchCooldownUntilRef.current) return;
      if (detected === bound.ag_session_id && detected === lastAgRef.current) return;
      const sent = sendRef.current({
        type: "switch_session",
        ag_session_id: detected,
        advisor_session_id: bound.advisor_session_id || undefined,
        session_nonce: bound.session_nonce || undefined,
        request_id: `agswitch_${Date.now()}`,
      });
      if (sent) {
        pendingSwitchTargetRef.current = { advisor_session_id: null, ag_session_id: detected };
        pendingAgSwitchRef.current = detected;
        if (shellStateRef.current?.mode === "pwa_shell" && !openDropdownRef.current) {
          setPanelOpen(false);
          setPanelActive(false);
          setOpenDropdownId(null);
        }
      }
    }
    const onLocation = () => setTimeout(() => checkSession(false), 60);
    const origPush = history.pushState;
    const origReplace = history.replaceState;
    try {
      history.pushState = function (...args) {
        const out = origPush.apply(this, args);
        onLocation();
        return out;
      };
      history.replaceState = function (...args) {
        const out = origReplace.apply(this, args);
        onLocation();
        return out;
      };
    } catch (e) {}
    window.addEventListener("popstate", onLocation);
    window.addEventListener("ag-advisor-location", onLocation);
    const onClick = (ev) => {
      try {
        if (ev && ev.isTrusted === false) return;
        const target = ev.target && ev.target.closest ? ev.target.closest("button, a, [role=button]") : null;
        if (!target) return;
        const text = `${target.getAttribute("aria-label") || ""} ${target.getAttribute("title") || ""} ${target.textContent || ""}`;
        if (/(交接|handoff|new conversation|new chat|新建对话|新对话)/i.test(text)) {
          setTimeout(() => checkSession(false), 900);
          setTimeout(() => checkSession(false), 1800);
        }
      } catch (e) {}
    };
    document.addEventListener("click", onClick, true);
    let observer = null;
    let observerTimer = null;
    let interval = null;
    let observing = false;
    const observerOptions = {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["data-conversation-id", "data-cascade-id", "aria-selected", "aria-current"],
    };
    const scheduleObserverCheck = () => {
      if (document.hidden) return;
      clearTimeout(observerTimer);
      observerTimer = setTimeout(() => {
        observerTimer = null;
        if (!document.hidden) checkSession(false);
      }, 700);
    };
    try {
      observer = new MutationObserver(() => scheduleObserverCheck());
    } catch (e) {
      observer = null;
    }
    const startObserver = () => {
      if (!observer || observing || document.hidden || !document.documentElement) return;
      try {
        observer.observe(document.documentElement, observerOptions);
        observing = true;
      } catch (e) {}
    };
    const stopObserver = () => {
      if (!observer || !observing) return;
      try {
        observer.disconnect();
      } catch (e) {}
      observing = false;
    };
    const startPolling = () => {
      if (interval || document.hidden) return;
      interval = setInterval(() => {
        if (!document.hidden) checkSession(false);
      }, 4500);
    };
    const stopPolling = () => {
      if (!interval) return;
      clearInterval(interval);
      interval = null;
    };
    const onVisibilityChange = () => {
      if (document.hidden) {
        clearTimeout(observerTimer);
        observerTimer = null;
        stopObserver();
        stopPolling();
        return;
      }
      startObserver();
      startPolling();
      checkSession(false);
    };
    if (!document.hidden) {
      startObserver();
      startPolling();
    }
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      clearTimeout(observerTimer);
      stopPolling();
      stopObserver();
      window.removeEventListener("popstate", onLocation);
      window.removeEventListener("ag-advisor-location", onLocation);
      document.removeEventListener("click", onClick, true);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      try {
        history.pushState = origPush;
        history.replaceState = origReplace;
      } catch (e) {}
    };
  }, []);

  useEffect(() => {
    if (panelOpen && !document.hidden) markSessionRead();
  }, [panelOpen, session && session.advisor_session_id, markSessionRead]);

  useEffect(() => {
    const clampNow = () => {
      if (dragRef.current) return;
      setPos((p) => {
        const next = clampToWindow(p.x, p.y);
        if (next.x !== p.x || next.y !== p.y) {
          try {
            localStorage.setItem("ag-advisor-overlay-pos-v1", JSON.stringify(next));
          } catch (e) {}
        }
        return next;
      });
    };
    const onVisibility = () => {
      clampNow();
      if (!document.hidden && panelOpenRef.current) markSessionRead();
    };
    const outOfViewTimer = setInterval(() => {
      try {
        const el = orbRef.current;
        if (!el) return;
        const r = el.getBoundingClientRect();
        const w = window.innerWidth || 1280;
        const h = window.innerHeight || 800;
        if (r.right <= 0 || r.bottom <= 0 || r.left >= w || r.top >= h || r.width === 0 || r.height === 0) clampNow();
      } catch (e) {}
    }, 2500);
    window.addEventListener("resize", clampNow);
    window.addEventListener("focus", clampNow);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(outOfViewTimer);
      window.removeEventListener("resize", clampNow);
      window.removeEventListener("focus", clampNow);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [markSessionRead]);

  useEffect(() => {
    const onKey = (ev) => {
      if (ev.altKey && (ev.key === "g" || ev.key === "G")) {
        ev.preventDefault();
        const next = !panelOpenRef.current;
        setPanelOpen(next);
        setPanelActive(next);
        if (!next) {
          setInputOpen(false);
          setPanelPinned(false);
          isPointerInsideRef.current = false;
          hasFocusWithinRef.current = false;
        }
        setMenu(null);
        setCtxMenu(null);
        setBubbleCtxMenu(null);
        setHeaderMenuOpen(false);
        setThinkingModal(null);
        setOpenDropdownId(null);
      } else if (ev.key === "Escape") {
        if (thinkingModalRef.current || bubbleCtxMenuRef.current) {
          ev.preventDefault();
          setThinkingModal(null);
          setBubbleCtxMenu(null);
          return;
        }
        if (headerMenuOpenRef.current) {
          ev.preventDefault();
          setHeaderMenuOpen(false);
          return;
        }
        if (menu || ctxMenu) {
          ev.preventDefault();
          setMenu(null);
          setCtxMenu(null);
          return;
        }
        if (openDropdownRef.current) {
          ev.preventDefault();
          ev.stopPropagation();
          setOpenDropdownId(null);
          return;
        }
        if (panelOpen && !panelPinned) {
          ev.preventDefault();
          setPanelOpen(false);
          setPanelActive(false);
          setInputOpen(false);
          setCtxMenu(null);
          setOpenDropdownId(null);
          isPointerInsideRef.current = false;
          hasFocusWithinRef.current = false;
        }
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [menu, ctxMenu, panelOpen, panelPinned]);

  useEffect(() => {
    const onPointerDown = (ev) => {
      const host = document.getElementById("ag-advisor-root");
      const path = typeof ev.composedPath === "function" ? ev.composedPath() : null;
      const hit = classifyOverlayPointerDown({
        target: ev.target,
        host,
        panel: panelRef.current,
        orb: orbRef.current,
        composedPath: path,
      });
      // Events originating inside the overlay's closed Shadow DOM are retargeted to
      // the host on window-level listeners; internal handling lives on .ag-root.
      if (hit.retargetedToHost) return;
      if (!hit.insideMenu) {
        setMenu(null);
        setCtxMenu(null);
        setBubbleCtxMenu(null);
        setHeaderMenuOpen(false);
        setThinkingModal(null);
      }
      if (openDropdownRef.current && !hit.insideSelect) {
        setOpenDropdownId(null);
      }
      if (hit.insidePanel) {
        isPointerInsideRef.current = true;
        return;
      }
      isPointerInsideRef.current = false;
      if (hit.insideSelect || hit.insideOrb || hit.insideMenu) return;
      // Global outside-panel pointerdown fallback: hard-close unless pinned.
      hasFocusWithinRef.current = false;
      clearBlurTimer();
      setOpenDropdownId(null);
      if (!panelPinned) {
        setPanelOpen(false);
        setPanelActive(false);
      }
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    return () => window.removeEventListener("pointerdown", onPointerDown, true);
  }, [panelPinned, clearBlurTimer]);

  useEffect(() => {
    if (!ctxMenu) return;
    const closeOnViewport = () => setCtxMenu(null);
    window.addEventListener("pointerdown", closeOnViewport, false);
    window.addEventListener("resize", closeOnViewport);
    window.addEventListener("blur", closeOnViewport);
    window.addEventListener("scroll", closeOnViewport, true);
    return () => {
      window.removeEventListener("pointerdown", closeOnViewport, false);
      window.removeEventListener("resize", closeOnViewport);
      window.removeEventListener("blur", closeOnViewport);
      window.removeEventListener("scroll", closeOnViewport, true);
    };
  }, [ctxMenu]);

  useEffect(() => {
    if (!bubbleCtxMenu && !headerMenuOpen) return undefined;
    const closeOnViewport = () => {
      if (bubbleCtxMenuRef.current) setBubbleCtxMenu(null);
      if (headerMenuOpenRef.current) setHeaderMenuOpen(false);
    };
    window.addEventListener("resize", closeOnViewport);
    window.addEventListener("blur", closeOnViewport);
    window.addEventListener("scroll", closeOnViewport, true);
    return () => {
      window.removeEventListener("resize", closeOnViewport);
      window.removeEventListener("blur", closeOnViewport);
      window.removeEventListener("scroll", closeOnViewport, true);
    };
  }, [bubbleCtxMenu, headerMenuOpen]);

  useEffect(() => {
    if (!panelOpen) return undefined;
    panelOpenedAtRef.current = Date.now();
    const jump = () => {
      const el = streamScrollRef.current;
      if (!el) return;
      try {
        el.scrollTop = el.scrollHeight;
      } catch (e) {}
    };
    jump();
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame(jump) : 0;
    const timer = setTimeout(jump, 80);
    return () => {
      if (raf && typeof cancelAnimationFrame === "function") cancelAnimationFrame(raf);
      clearTimeout(timer);
    };
  }, [panelOpen]);

  useEffect(() => {
    const el = streamScrollRef.current;
    if (!el || !panelOpen) return;
    try {
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
      if (nearBottom || Date.now() - panelOpenedAtRef.current < 1200) {
        el.scrollTop = el.scrollHeight;
      }
    } catch (e) {}
  }, [messages, actions, panelOpen]);

  const openActions = useMemo(
    () => actions.filter((a) => a && a.status === "open"),
    [actions]
  );

  const inputHistory = useMemo(
    () =>
      messages
        .map((m) => (m && m.role === "user" ? String(m.text || "").trim() : ""))
        .filter(Boolean)
        .slice(-30),
    [messages]
  );

  const resolveCard = (card, option) => {
    const optionId = typeof option === "string" ? option : option && option.id ? option.id : "";
    runAction("resolve_action", { action_id: card.id, option_id: optionId });
  };

  const openComposerContextMenu = useCallback((menuState) => {
    setMenu(null);
    setCtxMenu(menuState);
  }, []);

  const prefillComposerText = useCallback((text) => {
    const apply = () => {
      const api = composerApiRef.current;
      if (api && typeof api.setText === "function") {
        api.setText(text);
        return true;
      }
      return false;
    };
    if (apply()) return;
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame(apply) : 0;
    if (!raf) setTimeout(apply, 20);
    setTimeout(apply, 120);
    setTimeout(apply, 260);
  }, []);

  const sendMessageAction = useCallback(
    (action, target, extra = {}) => {
      if (connection !== "online") {
        showToast("Daemon 离线，无法执行操作");
        return false;
      }
      const current = boundSessionRef.current || sessionRef.current || {};
      if (!current.advisor_session_id && !current.ag_session_id) {
        showToast("当前会话尚未绑定，无法执行消息操作");
        return false;
      }
      const messageId = (target && (target.message_id || target.id)) || null;
      const turnId = (target && target.turn_id) || null;
      const ok = sendRef.current({
        type: "overlay_message_action",
        action,
        message_id: messageId,
        turn_id: turnId,
        advisor_session_id: current.advisor_session_id,
        ag_session_id: current.ag_session_id,
        session_nonce: current.session_nonce || undefined,
        request_id: makeRequestId("msgact"),
        ...(extra || {}),
      });
      if (!ok) {
        showToast("Daemon 离线，操作未发送");
        return false;
      }
      return true;
    },
    [connection, showToast]
  );

  const openBubbleContextMenu = useCallback((ev, message, id) => {
    if (!ev || !message) return;
    let x = Number(ev.clientX) || 12;
    let y = (Number(ev.clientY) || 12) + 6;
    try {
      const el =
        ev.currentTarget ||
        (ev.target && typeof ev.target.closest === "function" ? ev.target.closest(".bubble") : null);
      if (el && typeof el.getBoundingClientRect === "function") {
        const rect = el.getBoundingClientRect();
        x = rect.left + Math.min(24, Math.max(0, rect.width - 40));
        y = rect.bottom + 4;
      }
    } catch (e) {}
    setMenu(null);
    setCtxMenu(null);
    setHeaderMenuOpen(false);
    const isUser = message.role === "user";
    setBubbleCtxMenu({
      x,
      y,
      messageId: id || message.id || message.message_id || null,
      turnId: message.turn_id || null,
      requestId: message.request_id || null,
      role: message.role || "gemini",
      isUser,
      text: String(message.text || ""),
      thinking: String(message.thinking || ""),
      hasThinking: Boolean(message.has_thinking || message.thinking),
      model: message.model || null,
      thinking_level: message.thinking_level || null,
    });
  }, []);

  const selectBubbleText = useCallback(
    async (messageId, fallbackText) => {
      let selected = false;
      try {
        const rootNode = panelRef.current || document;
        if (rootNode && typeof rootNode.querySelectorAll === "function") {
          const nodes = rootNode.querySelectorAll("[data-message-id]");
          let targetEl = null;
          for (const node of nodes) {
            if (node && node.getAttribute && node.getAttribute("data-message-id") === String(messageId || "")) {
              targetEl = node.querySelector(".bubble-text") || node;
              break;
            }
          }
          if (targetEl) {
            const range = document.createRange();
            range.selectNodeContents(targetEl);
            const sel = window.getSelection ? window.getSelection() : null;
            if (sel) {
              sel.removeAllRanges();
              sel.addRange(range);
              selected = true;
            }
          }
        }
      } catch (e) {}
      if (selected) {
        showToast("已全选该消息内容");
        return;
      }
      const text = String(fallbackText || "");
      if (text) {
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            showToast("已复制该消息内容（无法建立选区）");
            return;
          }
        } catch (e) {}
      }
      showToast("无法全选该消息");
    },
    [showToast]
  );

  const beginEditMessage = useCallback(
    (menu) => {
      if (!menu) return;
      setBubbleCtxMenu(null);
      const target = {
        message_id: menu.messageId || null,
        turn_id: menu.turnId || null,
        text: menu.text || "",
        mode: "edit",
      };
      setEditTarget(target);
      editTargetRef.current = target;
      setPanelOpen(true);
      panelOpenRef.current = true;
      setInputOpen(true);
      setHeaderMenuOpen(false);
      prefillComposerText(menu.text || "");
      showToast("正在修改消息；发送后将撤回旧消息并重新发送");
    },
    [prefillComposerText, showToast]
  );

  const handleCancelEdit = useCallback(() => {
    setEditTarget(null);
    editTargetRef.current = null;
    try {
      const api = composerApiRef.current;
      if (api && typeof api.setText === "function") api.setText("");
    } catch (e) {}
    showToast("已取消修改");
  }, [showToast]);

  const handleBubbleMenuAction = useCallback(
    (action) => {
      const menu = bubbleCtxMenu;
      setBubbleCtxMenu(null);
      if (!menu) return;
      const target = {
        id: menu.messageId,
        message_id: menu.messageId,
        turn_id: menu.turnId,
        request_id: menu.requestId,
        role: menu.role,
      };
      if (action === "select_all") {
        selectBubbleText(menu.messageId, menu.text);
        return;
      }
      if (action === "view_thinking") {
        if (menu.thinking && String(menu.thinking).trim()) {
          setThinkingModal({
            title: "思考步骤",
            text: menu.thinking,
            has_thinking: true,
            model: menu.model,
            thinking_level: menu.thinking_level,
            message_id: menu.messageId,
            turn_id: menu.turnId,
          });
          return;
        }
        sendMessageAction("view_thinking", target);
        return;
      }
      if (action === "retry") {
        sendMessageAction("retry", target);
        return;
      }
      if (action === "withdraw") {
        sendMessageAction("withdraw", target);
        return;
      }
      if (action === "withdraw_and_edit") {
        if (sendMessageAction("withdraw", target)) {
          setEditTarget(null);
          editTargetRef.current = null;
          setPanelOpen(true);
          panelOpenRef.current = true;
          setInputOpen(true);
          prefillComposerText(menu.text || "");
          showToast("已撤回消息，可在输入框修改后重新发送");
        }
        return;
      }
      if (action === "edit") {
        if (menu.text) {
          beginEditMessage(menu);
        } else {
          sendMessageAction("edit", target);
        }
      }
    },
    [bubbleCtxMenu, selectBubbleText, sendMessageAction, beginEditMessage, prefillComposerText, showToast]
  );

  const handleComposerContextAction = useCallback(
    (action) => {
      const menuState = ctxMenu;
      setCtxMenu(null);
      const api = composerApiRef.current;
      if (!api || typeof api.handleContextAction !== "function") return;
      try {
        const result = api.handleContextAction(action, menuState);
        if (result && typeof result.catch === "function") result.catch(() => {});
      } catch (e) {}
    },
    [ctxMenu]
  );

  const handleToggleAudit = useCallback((id) => {
    setExpandedAudit((prev) => ({ ...prev, [id]: !prev[id] }));
  }, []);

  const handleToggleThinking = useCallback((id) => {
    setExpandedThinking((prev) => ({ ...prev, [id]: !prev[id] }));
  }, []);

  const handleTogglePin = useCallback(() => {
    clearBlurTimer();
    setPanelPinned((p) => !p);
    setPanelActive(true);
  }, [clearBlurTimer]);

  const handleClosePanel = useCallback(() => {
    clearBlurTimer();
    setPanelOpen(false);
    setPanelActive(false);
    setInputOpen(false);
    setPanelPinned(false);
    setMenu(null);
    setCtxMenu(null);
    setBubbleCtxMenu(null);
    setHeaderMenuOpen(false);
    setThinkingModal(null);
    setEditTarget(null);
    editTargetRef.current = null;
    setOpenDropdownId(null);
    isPointerInsideRef.current = false;
    hasFocusWithinRef.current = false;
  }, [clearBlurTimer]);

  const canAutoCollapse = useMemo(
    () =>
      canAutoCollapsePanel({
        openDropdownId,
        isPointerInside: isPointerInsideRef.current,
        hasFocusWithin: hasFocusWithinRef.current,
        isDragging: !!dragRef.current,
        isPinned: panelPinned,
      }),
    [openDropdownId, panelPinned, panelOpen, streaming, inputOpen, messages.length, ctxMenu, menu]
  );

  useEffect(() => {
    try {
      clearTimeout(collapseTimerRef.current);
    } catch (e) {}
    // Never auto-close the panel in overlay_proxy mode.
    if (isOverlayProxy) return;
    if (!panelOpen || !canAutoCollapse || streaming || openActions.length > 0 || inputOpen || ctxMenu || menu) return;
    collapseTimerRef.current = setTimeout(() => {
      if (
        !canAutoCollapsePanel({
          openDropdownId: openDropdownRef.current,
          isPointerInside: isPointerInsideRef.current,
          hasFocusWithin: hasFocusWithinRef.current,
          isDragging: !!dragRef.current,
          isPinned: panelPinned,
        })
      ) {
        return;
      }
      setPanelOpen(false);
      setPanelActive(false);
      setCtxMenu(null);
      setOpenDropdownId(null);
    }, 10000);
    return () => {
      try {
        clearTimeout(collapseTimerRef.current);
      } catch (e) {}
    };
  }, [panelOpen, panelPinned, streaming, openActions.length, inputOpen, messages.length, ctxMenu, menu, isOverlayProxy, canAutoCollapse]);

  const lamp = useMemo(() => {
    if (connection !== "online") return "OFFLINE";
    if (orbState === "BLOCKED") return "BLOCKED";
    if (openActions.some((a) => a.kind === "verdict_confirm" && a.detail && a.detail.verdict === "BLOCK")) {
      return "BLOCKED";
    }
    if (streaming || orbState === "GEMINI_READING") return "GEMINI_READING";
    if (pendingCount > 0 || openActions.length > 0 || orbState === "PENDING_REVIEW") return "PENDING_REVIEW";
    return "IDLE";
  }, [connection, orbState, streaming, pendingCount, openActions]);

  const lampClass =
    lamp === "BLOCKED"
      ? "orb-state-blocked"
      : lamp === "GEMINI_READING"
      ? "orb-state-reading"
      : lamp === "PENDING_REVIEW"
      ? "orb-state-pending"
      : lamp === "OFFLINE"
      ? "orb-state-offline"
      : "orb-state-idle";

  const onOrbPointerDown = (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const orbEl = orbRef.current;
    const pointerId = ev.pointerId;
    try {
      if (orbEl && typeof orbEl.setPointerCapture === "function") {
        orbEl.setPointerCapture(pointerId);
      }
    } catch (err) {}
    let startRect;
    try {
      startRect = orbEl ? orbEl.getBoundingClientRect() : null;
    } catch (err) {
      startRect = null;
    }
    if (!startRect || !startRect.width || !startRect.height) {
      startRect = { left: pos.x, top: pos.y, width: 42, height: 42 };
    }
    const origin = { x: pos.x, y: pos.y };
    const drag = {
      active: true,
      pointerId,
      startX: ev.clientX,
      startY: ev.clientY,
      originX: origin.x,
      originY: origin.y,
      currX: origin.x,
      currY: origin.y,
      lastX: ev.clientX,
      lastY: ev.clientY,
      rafId: 0,
      moved: false,
      vw: window.innerWidth || 1280,
      vh: window.innerHeight || 800,
      orbW: (orbEl && orbEl.offsetWidth) || 42,
      orbH: (orbEl && orbEl.offsetHeight) || 42,
      startRect,
      orbEl,
    };
    dragRef.current = drag;
    const shellAnchorActive = () => {
      const s = shellStateRef.current;
      return !!(
        s &&
        s.mode === "pwa_shell" &&
        s.visible &&
        s.shell_window_alive !== false &&
        s.dock_mode !== "dock_right"
      );
    };
    const sendAnchorOnce = (p) => {
      if (!shellAnchorActive()) return;
      const anchor = orbAnchorFromRect({
        left: startRect.left + (p.x - origin.x),
        top: startRect.top + (p.y - origin.y),
        width: startRect.width,
        height: startRect.height,
      });
      try {
        sendRef.current({
          type: "overlay_action",
          action: "shell_update_anchor",
          advisor_session_id: sessionRef.current.advisor_session_id,
          ag_session_id: sessionRef.current.ag_session_id,
          anchor,
        });
      } catch (err) {}
    };
    const applyPanelFollowDom = (x, y) => {
      const el = panelRef.current;
      if (!el || !el.style) return;
      try {
        const st = computePanelStyleFor(x, y);
        el.style.left = `${st.left}px`;
        el.style.width = `${st.width}px`;
        el.style.maxHeight = `${st.maxHeight}px`;
        if (st.top != null) {
          el.style.top = `${st.top}px`;
          el.style.bottom = "auto";
        } else {
          el.style.bottom = `${st.bottom}px`;
          el.style.top = "auto";
        }
      } catch (err) {}
    };
    const paintDrag = () => {
      const d = dragRef.current;
      if (!d || d !== drag) return;
      d.rafId = 0;
      applyOrbTransform(d.orbEl, d.currX, d.currY);
      applyPanelFollowDom(d.currX, d.currY);
    };
    const onMove = (e) => {
      const d = dragRef.current;
      if (!d || d !== drag || e.pointerId !== pointerId) return;
      d.lastX = e.clientX;
      d.lastY = e.clientY;
      const dx = e.clientX - d.startX;
      const dy = e.clientY - d.startY;
      if (!d.moved && Math.hypot(dx, dy) > ORB_DRAG_THRESHOLD_PX) {
        d.moved = true;
        setOrbDragging(true);
      }
      if (!d.moved) return;
      const next = clampOrbToViewport(
        d.originX + dx,
        d.originY + dy,
        d.vw,
        d.vh,
        d.orbW,
        d.orbH,
        6
      );
      d.currX = next.x;
      d.currY = next.y;
      if (typeof requestAnimationFrame === "function") {
        if (!d.rafId) d.rafId = requestAnimationFrame(paintDrag);
      } else {
        applyOrbTransform(d.orbEl, next.x, next.y);
        applyPanelFollowDom(next.x, next.y);
      }
    };
    const releaseCapture = () => {
      try {
        if (orbEl && typeof orbEl.releasePointerCapture === "function") {
          orbEl.releasePointerCapture(pointerId);
        }
      } catch (err) {}
    };
    const finish = (e) => {
      if (e && e.pointerId !== undefined && e.pointerId !== pointerId) return;
      const d = dragRef.current;
      if (d && d !== drag) return;
      dragRef.current = null;
      if (drag.rafId && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(drag.rafId);
        drag.rafId = 0;
      }
      releaseCapture();
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", finish);
      setOrbDragging(false);
      const finalPos = { x: drag.currX, y: drag.currY };
      if (drag.moved) {
        applyOrbTransform(orbEl, finalPos.x, finalPos.y);
        try {
          const st = computePanelStyleFor(finalPos.x, finalPos.y);
          if (panelRef.current && panelRef.current.style) {
            panelRef.current.style.left = `${st.left}px`;
            panelRef.current.style.width = `${st.width}px`;
            panelRef.current.style.maxHeight = `${st.maxHeight}px`;
            panelRef.current.style.top = st.top != null ? `${st.top}px` : "auto";
            panelRef.current.style.bottom = st.top != null ? "auto" : `${st.bottom}px`;
          }
        } catch (err) {}
        setPos(finalPos);
        sendAnchorOnce(finalPos);
        try {
          localStorage.setItem("ag-advisor-overlay-pos-v1", JSON.stringify(finalPos));
        } catch (err) {}
      } else if (e && e.type === "pointerup") {
        if (shellStateRef.current?.mode === "pwa_shell" && shellStateRef.current.shell_window_alive !== false && shellStateRef.current.pwa_tab_bound !== false && !(sessionRef.current && sessionRef.current.bridge_connected === false)) {
          const anchor = orbAnchorFromRect(
            orbRef.current
              ? orbRef.current.getBoundingClientRect()
              : { left: pos.x, top: pos.y, width: 44, height: 44 }
          );
          clearBlurTimer();
          setCtxMenu(null);
          setMenu(null);
          setInputOpen(false);
          runAction("toggle_shell_window", { anchor });
          return;
        }
        const next = !panelOpenRef.current;
        clearBlurTimer();
        setPanelOpen(next);
        setPanelActive(next);
        setCtxMenu(null);
        if (next) {
          setInputOpen(true);
          setUnread(0);
          setTimeout(() => {
            try {
              if (inputRef.current) inputRef.current.focus();
            } catch (err) {}
          }, 60);
        } else {
          setInputOpen(false);
          setPanelPinned(false);
          setOpenDropdownId(null);
          isPointerInsideRef.current = false;
          hasFocusWithinRef.current = false;
        }
      }
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", finish);
  };

  const onOrbContextMenu = (ev) => {
    ev.preventDefault();
    const w = window.innerWidth || 1280;
    const h = window.innerHeight || 800;
    const x = Math.min(Math.max(8, ev.clientX), w - 250);
    const y = Math.min(Math.max(8, ev.clientY), Math.max(8, h - 450));
    setCtxMenu(null);
    setMenu({ x, y });
    try {
      runAction("get_workspace_info");
    } catch (e) {}
  };

  const runAction = useCallback(
    (action, extra) => {
      const ok = sendRef.current({
        type: "overlay_action",
        action,
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
        ...(extra || {}),
      });
      if (!ok) showToast("Daemon 离线，操作未发送");
      return ok;
    },
    [showToast]
  );

  const leadAction = useCallback(
    (action, extra) => {
      setR44Busy(true);
      const ok = sendRef.current({
        type: "overlay_action",
        action,
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
        ...(extra || {}),
      });
      if (!ok) {
        setR44Busy(false);
        showToast("Daemon 离线，操作未发送");
      } else {
        setTimeout(() => {
          setR44Busy(false);
        }, 8000);
      }
      return ok;
    },
    [showToast]
  );

  useEffect(() => {
    if (!panelOpen || connection !== "online") return;
    try {
      sendRef.current?.({
        type: "overlay_action",
        action: "lead_status",
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
      });
      sendRef.current?.({
        type: "overlay_action",
        action: "lead_commands",
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
      });
    } catch (e) {}
  }, [panelOpen, connection]);

  const sendLoopCommand = useCallback(
    (action, extra) => {
      const readOnly = isReadOnlyLoopAction(action);
      let payloadExtra = { ...(extra || {}) };
      let clientActionId = "";
      if (!readOnly) {
        if (!payloadExtra.client_action_id) payloadExtra.client_action_id = createClientActionId(action);
        clientActionId = String(payloadExtra.client_action_id || "");
        const pendingEntry = createPendingActionEntry({
          client_action_id: clientActionId,
          action,
          extra: payloadExtra,
          created_at: Date.now(),
        });
        loopPendingRef.current = [
          ...loopPendingRef.current.filter((item) => item.client_action_id !== clientActionId),
          pendingEntry,
        ];
        setLoopPendingActions(loopPendingRef.current);
        loopLastActionRef.current = { action, extra: { ...payloadExtra } };
        setLoopFeedback({
          client_action_id: clientActionId,
          action,
          status: "pending",
          ok: true,
          result_code: "PENDING",
          summary: `正在执行：${action}…`,
          next_step: "等待 daemon 确认",
          order_id: String(payloadExtra.order_id || ""),
          phase_id: String(payloadExtra.phase_id || ""),
          state_rev: loopStateRevRef.current || 0,
          error_detail: "",
          reason: "",
          retryable: false,
          updated_at: Date.now(),
        });
        const timer = setTimeout(() => {
          loopPendingTimersRef.current.delete(clientActionId);
          if (!loopPendingRef.current.some((item) => item.client_action_id === clientActionId)) return;
          loopPendingRef.current = loopPendingRef.current.filter(
            (item) => item.client_action_id !== clientActionId
          );
          setLoopPendingActions(loopPendingRef.current);
          recordLoopFeedback(makeTimeoutFeedback(pendingEntry));
          showToast(`深度合作操作超时：${action}，请重试`);
        }, LOOP_ACTION_TIMEOUT_MS);
        loopPendingTimersRef.current.set(clientActionId, timer);
      }
      const ok = sendRef.current({
        type: "loop_command",
        action,
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
        ...payloadExtra,
      });
      if (!ok) {
        if (!readOnly && clientActionId) {
          const failFb = normalizeLoopAckFeedback(
            { ok: false, error: { code: "DAEMON_OFFLINE", message: "Daemon 离线，操作未发送" } },
            { action, client_action_id: clientActionId }
          );
          completeLoopPending(clientActionId, failFb);
        }
        showToast("Daemon 离线，操作未发送");
      }
      return ok;
    },
    [completeLoopPending, recordLoopFeedback, showToast]
  );

  // Explicit web-window control (overlay_proxy). Daemon requires explicit_user_action === true.
  const sendShellWindowCommand = useCallback(
    (action) => {
      let anchor;
      try {
        anchor = orbAnchorFromRect(
          orbRef.current
            ? orbRef.current.getBoundingClientRect()
            : { left: pos.x, top: pos.y, width: 44, height: 44 }
        );
      } catch (e) {}
      const ok = sendRef.current({
        type: "shell_window_command",
        action,
        explicit_user_action: true,
        advisor_session_id: sessionRef.current.advisor_session_id,
        ag_session_id: sessionRef.current.ag_session_id,
        ...(anchor ? { anchor } : {}),
      });
      if (!ok) showToast("Daemon 离线，操作未发送");
      return ok;
    },
    [showToast, pos.x, pos.y]
  );

  const handleToggleWebWindow = useCallback(() => {
    sendShellWindowCommand(webWindowVisible ? "hide" : "show");
  }, [sendShellWindowCommand, webWindowVisible]);

  const handleOpenWebWindow = useCallback(() => {
    sendShellWindowCommand("show");
  }, [sendShellWindowCommand]);

  const handleOpenLoginWindow = useCallback(() => {
    const ok = sendShellWindowCommand("show");
    if (ok) showToast("已呼出浏览器窗口，请完成登录");
    return ok;
  }, [sendShellWindowCommand, showToast]);

  const submitComposer = useCallback(
    (text, mode) => {
      if (!text) return false;
      if (connection !== "online") {
        showToast("Daemon 离线，无法发送");
        return false;
      }
      const currentSession = boundSessionRef.current || sessionRef.current || {};
      const edit = editTargetRef.current;
      let ok = false;
      if (edit && edit.message_id && mode === "gemini") {
        stopSuppressUntilRef.current = 0;
        stoppedTurnRef.current = null;
        terminalTurnsRef.current.clear();
        latestStreamTurnRef.current = null;
        setQueueNotice(null);
        ok = send({
          type: "overlay_message_action",
          action: "withdraw_and_edit",
          message_id: edit.message_id,
          turn_id: edit.turn_id || null,
          text,
          advisor_session_id: currentSession.advisor_session_id,
          ag_session_id: currentSession.ag_session_id,
          session_nonce: currentSession.session_nonce || undefined,
          request_id: makeRequestId("editreq"),
        });
        if (!ok) {
          showToast("Daemon 离线，消息未发送");
          return false;
        }
        setEditTarget(null);
        editTargetRef.current = null;
        setBubbleCtxMenu(null);
        setPanelOpen(true);
        return true;
      }
      if (mode === "gemini") {
        if (!currentSession.advisor_session_id && !currentSession.ag_session_id) {
          showToast("当前会话尚未绑定，无法发送");
          return false;
        }
        stopSuppressUntilRef.current = 0;
        stoppedTurnRef.current = null;
        terminalTurnsRef.current.clear();
        latestStreamTurnRef.current = null;
        setQueueNotice(null);
        const deepLoopActive =
          collabMode === "deep" &&
          Boolean(
            activeLoopId ||
              loopState?.loop_run_id ||
              loopState?.loop?.loop_run_id ||
              currentSession.active_loop_id
          );
        const interjectionLoopId = String(
          activeLoopId ||
            loopState?.loop_run_id ||
            loopState?.loop?.loop_run_id ||
            currentSession.active_loop_id ||
            ""
        );
        const interjectionPhaseId = loopState?.current_phase_id || undefined;
        const isInterjection = Boolean(deepLoopActive && interjectionLoopId);
        const requestId = makeRequestId("req");
        ok = send({
          type: "user_send_to_gemini",
          text,
          request_id: requestId,
          advisor_session_id: currentSession.advisor_session_id,
          ag_session_id: currentSession.ag_session_id,
          session_nonce: currentSession.session_nonce || undefined,
          ...(isInterjection
            ? {
                loop_run_id: interjectionLoopId,
                phase_id: interjectionPhaseId,
                interjection_mode: "advisory",
                interjection: true,
              }
            : {}),
        });
        if (ok) {
          setMessages((prev) =>
            upsertMessage(prev, {
              id: `user:${requestId}`,
              role: "user",
              kind: isInterjection ? "user_interjection" : "user_input",
              text,
              target: "gemini",
              request_id: requestId,
              ...(isInterjection
                ? {
                    loop_run_id: interjectionLoopId,
                    phase_id: interjectionPhaseId,
                    badge: "插话",
                  }
                : {}),
              created_at: new Date().toISOString(),
            })
          );
        }
      } else {
        ok = runAction("ag_forward", { text });
        if (ok && editTargetRef.current) {
          setEditTarget(null);
          editTargetRef.current = null;
        }
      }
      if (!ok) {
        showToast("Daemon 离线，消息未发送");
        return false;
      }
      setCtxMenu(null);
      setBubbleCtxMenu(null);
      setPanelOpen(true);
      return true;
    },
    [connection, showToast, send, runAction, collabMode, activeLoopId, loopState]
  );

  const uploadAttachmentFile = useCallback(
    async (file) => {
      if (!file) return;
      const current = sessionRef.current || {};
      if (connection !== "online") {
        showToast("Daemon 离线，无法上传附件");
        return;
      }
      const name = String(file.name || "attachment.bin").slice(0, 180);
      const mime = String(file.type || "").slice(0, 120);
      const size = Number(file.size || 0);
      const uploadId = `up_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
      if (!size) {
        showToast("附件内容为空");
        return;
      }
      if (size > MAX_INLINE_ATTACHMENT_BYTES) {
        setAttachments((prev) => [
          ...prev.slice(-3),
          {
            id: uploadId,
            name,
            mime,
            size_bytes: size,
            status: "error",
            error: "超过 4MB 代理上传上限，请打开网页窗口拖入",
          },
        ]);
        showToast("附件超过 4MB，请点击「打开网页窗口」直接拖入或粘贴");
        return;
      }
      setAttachments((prev) => [
        ...prev.slice(-3),
        { id: uploadId, name, mime, size_bytes: size, status: "uploading", error: "" },
      ]);
      try {
        const b64 = await readFileAsBase64(file);
        const chunkTotal = Math.max(1, Math.ceil(b64.length / ATTACHMENT_CHUNK_CHARS));
        if (chunkTotal > 32) throw new Error("attachment_too_many_chunks");
        let queued = true;
        for (let idx = 0; idx < chunkTotal; idx += 1) {
          const part = b64.slice(idx * ATTACHMENT_CHUNK_CHARS, (idx + 1) * ATTACHMENT_CHUNK_CHARS);
          const sent = sendRef.current({
            type: "proxy_upload_attachment",
            upload_id: uploadId,
            advisor_session_id: current.advisor_session_id,
            ag_session_id: current.ag_session_id,
            name,
            mime,
            size_bytes: size,
            chunk_index: idx,
            chunk_total: chunkTotal,
            data_b64: part,
            mode: "inline",
          });
          if (!sent) {
            queued = false;
            break;
          }
        }
        if (!queued) {
          setAttachments((prev) =>
            prev.map((a) =>
              a.id === uploadId ? { ...a, status: "error", error: "Daemon 离线，上传未发送" } : a
            )
          );
          showToast("Daemon 离线，附件未上传");
        }
      } catch (err) {
        const message = String((err && err.message) || err || "读取失败").slice(0, 160);
        setAttachments((prev) =>
          prev.map((a) => (a.id === uploadId ? { ...a, status: "error", error: message } : a))
        );
        showToast("读取附件失败");
      }
    },
    [connection, showToast]
  );

  const handlePickAttachmentFiles = useCallback(
    (fileList) => {
      const files = Array.from(fileList || []).slice(0, 4);
      if (!files.length) return;
      for (const file of files) uploadAttachmentFile(file);
    },
    [uploadAttachmentFile]
  );

  const handleRemoveAttachment = useCallback((uploadId) => {
    setAttachments((prev) => prev.filter((a) => a.id !== uploadId));
  }, []);

  const handleStopGeneration = useCallback(() => {
    if (!streaming) return;
    if (connection !== "online") {
      showToast("Daemon 离线，无法停止生成");
      return;
    }
    const current = sessionRef.current || {};
    const ok = sendRef.current({
      type: "proxy_stop_generation",
      advisor_session_id: current.advisor_session_id,
      ag_session_id: current.ag_session_id,
      turn_id: latestStreamTurnRef.current || null,
      request_id: `stop_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      explicit_user_action: true,
    });
    if (!ok) {
      showToast("Daemon 离线，停止请求未发送");
      return;
    }
    setStopPending(true);
    setTimeout(() => setStopPending(false), 3500);
  }, [streaming, connection, showToast]);

  const handleCancelQueuedPrompt = useCallback(() => {
    if (!queueNotice || !queueNotice.turn_id) return;
    if (connection !== "online") {
      showToast("Daemon 离线，无法取消排队");
      return;
    }
    const current = sessionRef.current || {};
    const ok = sendRef.current({
      type: "cancel_queued_prompt",
      turn_id: queueNotice.turn_id,
      advisor_session_id: current.advisor_session_id,
      ag_session_id: current.ag_session_id,
    });
    if (!ok) {
      showToast("Daemon 离线，取消排队请求未发送");
    }
  }, [queueNotice, connection, showToast]);

  const requestHistorySessions = useCallback(() => {
    if (connection !== "online") {
      showToast("Daemon 离线，无法读取历史会话");
      return false;
    }
    const current = sessionRef.current || {};
    const ok = sendRef.current({
      type: "proxy_sessions_list",
      advisor_session_id: current.advisor_session_id,
      ag_session_id: current.ag_session_id,
      request_id: `sessions_${Date.now()}`,
    });
    if (!ok) {
      showToast("Daemon 离线，读取历史失败");
      return false;
    }
    setHistoryLoading(true);
    setHistoryError("");
    return true;
  }, [connection, showToast]);

  const handleToggleHistory = useCallback(() => {
    const next = !historyOpen;
    setHistoryOpen(next);
    if (next) requestHistorySessions();
  }, [historyOpen, requestHistorySessions]);

  const handleSelectHistorySession = useCallback(
    (item) => {
      if (!item || !item.url) {
        showToast("历史会话地址无效");
        return;
      }
      if (streaming) {
        showToast("正在生成中，请先停止再切换历史会话");
        return;
      }
      if (connection !== "online") {
        showToast("Daemon 离线，无法切换");
        return;
      }
      const current = sessionRef.current || {};
      const ok = sendRef.current({
        type: "proxy_switch_session",
        session_id: item.session_id || item.id || null,
        url: item.url,
        advisor_session_id: current.advisor_session_id,
        ag_session_id: current.ag_session_id,
        request_id: `switch_${Date.now()}`,
        explicit_user_action: true,
      });
      if (!ok) {
        showToast("Daemon 离线，切换请求未发送");
        return;
      }
      setHistorySwitching(true);
      setHistoryError("");
    },
    [streaming, connection, showToast]
  );

  const handleDropdownOpenChange = useCallback((id, nextOpen) => {
    setOpenDropdownId((cur) => (nextOpen ? id : cur === id ? null : cur));
  }, []);

  const r32DeepSizeMigratedRef = useRef(false);
  useEffect(() => {
    if (uiRev !== "r24" || collabMode !== "deep" || panelMaximized || r32DeepSizeMigratedRef.current) return;
    r32DeepSizeMigratedRef.current = true;
    setPanelSize((prev) => {
      const width = Math.max(Number(prev?.width) || 0, R32_DEEP_DEFAULT_WIDTH);
      const height = Math.max(Number(prev?.height) || 0, R32_DEEP_DEFAULT_HEIGHT);
      if (width === Number(prev?.width) && height === Number(prev?.height)) return prev;
      const next = { width, height };
      saveR28PanelSize(undefined, next);
      return next;
    });
  }, [uiRev, collabMode, panelMaximized]);

  const panelStyle = useMemo(() => {
    if (uiRev === "r24") {
      return computeR32PanelRect({
        x: pos.x,
        y: pos.y,
        size: panelSize,
        viewport: { width: window.innerWidth || 1280, height: window.innerHeight || 800 },
        maximized: panelMaximized,
        collabMode: normalizeCollabMode(collabMode),
      });
    }
    return computePanelStyleFor(pos.x, pos.y);
  }, [pos, panelSize, uiRev, viewportTick, panelMaximized, collabMode]);

  const logsByTask = useMemo(() => {
    const map = {};
    for (const log of logs) {
      if (!log || !log.task_id) continue;
      if (!map[log.task_id]) map[log.task_id] = [];
      map[log.task_id].push(log);
    }
    return map;
  }, [logs]);

  const orderedMessages = useMemo(() => messages.slice(-120), [messages]);
  const menuTunnelLabel = session.tunnel_running ? "关闭公网隧道" : "开启公网隧道";
  const modelOptions = modelChoiceValues(geminiUi);
  const thinkingOptions = thinkingChoiceValues(geminiUi);
  const requestedModelOption = geminiUi.requested_model
    ? modelOptions.find((m) => String(m).toLowerCase() === String(geminiUi.requested_model).toLowerCase())
    : null;
  const requestedThinkingOption = geminiUi.requested_thinking
    ? thinkingOptions.find((t) => String(t).toLowerCase() === String(geminiUi.requested_thinking).toLowerCase())
    : null;
  const modelSelectValue = requestedModelOption || geminiUi.model || modelOptions[0] || "";
  const thinkingSelectValue = requestedThinkingOption || geminiUi.thinking || thinkingOptions[0] || "";
  const uiControlsAvailable = Boolean(
    geminiUi.controls?.model ||
      geminiUi.controls?.thinking ||
      geminiUi.model ||
      geminiUi.thinking ||
      geminiUi.available
  );
  const modeText = autoSubmitModeLabel(session.auto_submit_mode);
  const handoffStatus =
    session.handoff_status && typeof session.handoff_status === "object" ? session.handoff_status : null;
  const lastHandoff =
    handoffStatus?.last_handoff ||
    handoffStatus?.handoff ||
    (handoffStatus?.state ? handoffStatus : null);
  const handoffState = lastHandoff?.state || null;
  const handoffReason = lastHandoff?.last_error || lastHandoff?.reason || "";
  const handoffStateText = handoffState ? handoffStateLabel(handoffState) : "";
  const pausedWrites = Boolean(session.paused_writes || handoffStatus?.kill_switch || handoffStatus?.paused_writes);
  const workspaceConnected = connection !== "offline";
  const workspaceView = useMemo(
    () => normalizeWorkspaceInfo(session.workspace_info, { connected: workspaceConnected }),
    [session.workspace_info, workspaceConnected]
  );
  const confirmWorkspaceAdd = () => {
    if (workspaceBusyRef.current) return;
    const currentInfo = sessionRef.current?.workspace_info || {};
    const path = workspaceView.path || (typeof currentInfo.path === "string" ? currentInfo.path : "");
    if (!workspaceView.canConfirm || !path) {
      showToast(workspaceView.disabledReason || "当前工作区不可加入白名单");
      return;
    }
    workspaceBusyRef.current = true;
    setWorkspaceBusy(true);
    const sent = runAction("workspace_add_current", {
      expected_workspace_path: path,
      user_confirmed: true,
      client_action_id: `ws-add-${Date.now().toString(36)}`,
    });
    if (!sent) {
      workspaceBusyRef.current = false;
      setWorkspaceBusy(false);
      showToast("本地连接不可用，请等待重连（LOCAL_CONNECT_FAILED）");
    }
  };
  const connectionInfo = useMemo(
    () =>
      describeConnectionState({
        connection,
        healthz: connDiag.healthz,
        authOk: connection === "online" || Boolean(connDiag.authOk),
        authTimedOut: connDiag.authTimedOut,
        authError: connDiag.authError,
        wsFailures: connDiag.wsFailures,
        bundleStale: connDiag.bundleStale,
      }),
    [connection, connDiag]
  );
  const statusText =
    connection !== "online"
      ? connectionInfo.statusText
      : lamp === "BLOCKED"
      ? "存在阻塞项"
      : lamp === "GEMINI_READING"
      ? "Gemini 生成中…"
      : lamp === "PENDING_REVIEW"
      ? openActions.length > 0
        ? `待处理 ${openActions.length} 项`
        : "等待确认"
      : session.advisor_session_id
      ? "空闲"
      : "等待会话";
  const showAuthBanner = isOverlayProxy && shellState.auth_required === true;
  const showPatchHint =
    overlayPatch &&
    overlayPatch.state === "pending_close" &&
    !patchHintDismissed;
  const showBackendHint =
    isOverlayProxy &&
    !engineHealthy &&
    (!session?.bridge_connected ||
      shellState.pwa_tab_bound === false ||
      shellState.window_visibility === "stopped");
  const showDegradedHint = isOverlayProxy && shellState.dom_health === "degraded";
  const showProxyStatus = showAuthBanner || showBackendHint || showDegradedHint || showPatchHint;
  const effectiveCollabMode = normalizeCollabMode(collabMode);
  const loopPhases = Array.isArray(loopState?.phases) ? loopState.phases : [];
  const loopCurrentPhase =
    loopPhases.find((p) => p && p.phase_id === loopState?.current_phase_id) ||
    loopPhases.find((p) => p && String(p.state || "").toUpperCase() !== "PHASE_ACCEPTED") ||
    loopPhases[0] ||
    null;
  const loopCurrentState = String(
    loopCurrentPhase?.state || loopState?.loop?.status || ""
  ).toUpperCase();
  const loopTotal = Number(loopState?.progress?.total || loopPhases.length || 0);
  const loopAccepted = Number(loopState?.progress?.accepted || 0);
  const loopSeq = Number(
    loopCurrentPhase?.phase_seq ||
      loopState?.current_phase_seq ||
      (loopTotal ? Math.min(loopAccepted + 1, loopTotal) : 0)
  );
  const loopProgressText = loopTotal
    ? `P${loopSeq || loopAccepted}/${loopTotal} · ${loopCurrentState || "READY"}`
    : loopState?.loop_run_id
    ? "已启动"
    : "";
  const loopBlocking = Array.isArray(loopState?.blocking) ? loopState.blocking : [];
  const loopPendingConfirm =
    loopBlocking.some((b) =>
      [
        "ROADMAP_PENDING_APPROVAL",
        "ORDER_PENDING_USER_CONFIRM",
        "PHASE_AWAITING_DIFF_GATE_OR_ACCEPTANCE",
        "PHASE_WAITING_DIFF_GATE",
        "PHASE_AWAITING_USER_ACCEPTANCE",
        "DECISION_POINT_PENDING",
      ].includes(String(b?.code || ""))
    ) ||
    [
      "ORDER_PENDING_CONFIRM",
      "ORDER_STAGED",
      "TESTS_PASSED",
      "DIFF_GATE_PENDING",
      "WAIT_USER_ACCEPT",
    ].includes(loopCurrentState);
  const loopRunning =
    Boolean(loopState?.executor_busy) ||
    loopCurrentState === "EXECUTING" ||
    ["RUNNING", "EXECUTING"].includes(String(loopState?.loop?.status || "").toUpperCase());
  const loopHasActive = Boolean(activeLoopId || loopState?.loop_run_id || loopState?.loop);
  const geminiLeadPendingCount = Number(advisorLead?.pending_confirmations ?? 0) || 0;
  const geminiLeadLatestReport =
    advisorLead?.last_report && typeof advisorLead.last_report === "object"
      ? advisorLead.last_report
      : null;
  const geminiLeadVisibleDirectives = (Array.isArray(advisorDirectives) ? advisorDirectives : []).filter(
    (d) => {
      const st = String(d?.status || "");
      return st === "PENDING_LOCAL_CONFIRMATION" || st === "RELEASED";
    }
  );
  const loopIdShort = String(activeLoopId || loopState?.loop_run_id || "").slice(0, 14);
  const loopBlockingCodes = new Set(loopBlocking.map((b) => String(b?.code || "")));
  const planGateTask = loopState?.plan_gate_task || null;
  const planGateVerdict = String(planGateTask?.verdict || "").toUpperCase();
  const planGateReviewState = String(planGateTask?.review_state || "").toUpperCase();
  const planGateBlocked = planGateVerdict === "BLOCK";
  const planGatePassed = planGateVerdict === "PASS" || planGateVerdict === "WARN";
  const loopRoadmapPending = Boolean(loopState?.roadmap) && !loopState.roadmap.approved_by_user;
  const loopPlanReviewNeeded =
    loopHasActive && (loopBlockingCodes.has("ROADMAP_PENDING_APPROVAL") || loopRoadmapPending);
  const loopOrderPending =
    loopHasActive &&
    (loopBlockingCodes.has("ORDER_PENDING_USER_CONFIRM") ||
      ["ORDER_PENDING_CONFIRM", "ORDER_STAGED"].includes(loopCurrentState));
  const loopDiffPending =
    loopHasActive &&
    (loopBlockingCodes.has("PHASE_AWAITING_DIFF_GATE_OR_ACCEPTANCE") ||
      loopBlockingCodes.has("PHASE_WAITING_DIFF_GATE") ||
      ["DIFF_GATE_PENDING"].includes(loopCurrentState));
  const loopAcceptPending =
    loopHasActive &&
    (loopBlockingCodes.has("PHASE_AWAITING_USER_ACCEPTANCE") ||
      ["TESTS_PASSED", "WAIT_USER_ACCEPT"].includes(loopCurrentState));
  const loopDecisionPoints = Array.isArray(loopState?.decision_points) ? loopState.decision_points : [];
  const loopPendingDecisionCount =
    Number(loopState?.pending_decision_count || 0) ||
    loopDecisionPoints.filter((d) =>
      ["pending", "waiting_user"].includes(String(d?.status || ""))
    ).length;
  const loopDecisionsEnabled = loopState?.decision_points_enabled !== false;
  const loopShowPendingCta =
    loopHasActive &&
    (loopPlanReviewNeeded ||
      loopOrderPending ||
      loopDiffPending ||
      loopAcceptPending ||
      loopPendingConfirm ||
      loopPendingDecisionCount > 0);
  const loopM2 = useMemo(
    () =>
      buildLoopM2ViewModel(loopState, {
        ...(loopShadowDetail || {}),
        ...(loopBundleDetail
          ? {
              gemini_recommendation: loopBundleDetail.gemini_recommendation,
              bundle_id: loopBundleDetail.bundle_id,
              trigger_reason: loopBundleDetail.trigger_reason,
              recommended_recovery: loopBundleDetail.recommended_recovery,
              escalation_bundle: loopBundleDetail.bundle || loopBundleDetail.escalation_bundle,
              error_sig: loopBundleDetail.error_sig,
            }
          : {}),
      }),
    [loopState, loopShadowDetail, loopBundleDetail]
  );
  const loopM3 = useMemo(
    () =>
      buildLoopM3ViewModel(
        loopState,
        loopPolicy,
        loopMetrics,
        loopEvents,
        loopGCPreview
      ),
    [loopState, loopPolicy, loopMetrics, loopEvents, loopGCPreview]
  );
  const loopTimelineQueryInfo = useMemo(
    () => buildLoopTimelineQuery(loopEventFilter),
    [loopEventFilter]
  );

  const r24Connected = connection === "online";
  const r24Action = useMemo(
    () =>
      derivePrimaryLoopAction(loopState, {
        connected: r24Connected,
        deepLoopEnabled,
        collabMode: effectiveCollabMode,
        activeLoopId,
      }),
    [loopState, r24Connected, deepLoopEnabled, effectiveCollabMode, activeLoopId]
  );
  const r24Nodes = useMemo(() => buildRoadmapNodes(loopState), [loopState]);
  const r24Approval = useMemo(() => buildApprovalSummary(loopState), [loopState]);
  const r24Acceptance = useMemo(() => buildAcceptanceSummary(loopState), [loopState]);
  const pendingAggregate = useMemo(
    () =>
      collectPendingActions(loopState, {
        activeLoopId,
        connected: r24Connected,
        workspaceView,
        openActions,
        modeBDisabled: Boolean(loopM2?.order_is_mode_b && !loopM2?.strategy?.mode_b_enabled),
        modeBDisabledReason: loopM2?.mode_b_disabled_reason || "",
      }),
    [loopState, activeLoopId, r24Connected, workspaceView, openActions, loopM2]
  );
  const pendingActionCount = pendingAggregate.count;
  const latestUserGoal = useMemo(() => {
    for (let i = orderedMessages.length - 1; i >= 0; i -= 1) {
      const m = orderedMessages[i];
      if (!m || m.role !== "user" || m.kind === "user_interjection") continue;
      const t = String(m.text || "").trim();
      if (t) return t.slice(0, 2000);
    }
    return "";
  }, [orderedMessages]);
  const r27Autonomy =
    loopState?.autonomy && typeof loopState.autonomy === "object" ? loopState.autonomy : null;
  const r27Status = String(
    r27Autonomy?.status || (r27Autonomy?.active || r27Autonomy?.enabled ? "active" : "off")
  );
  const r27Active = Boolean(
    r27Autonomy &&
      (r27Autonomy.active ||
        r27Autonomy.enabled ||
        ["active", "paused_user", "paused_blocker"].includes(r27Status))
  );
  const r27FeatureDisabled = r27Autonomy?.feature_enabled === false;
  const r30Enabled = Boolean(
    loopState?.plan_review === true ||
      loopState?.plan_review?.enabled === true ||
      loopState?.plan_review?.feature_enabled === true ||
      loopPlanReview?.enabled === true ||
      loopPlanReview?.feature_enabled === true
  );
  const r30HasActivity = Boolean(
    loopPlanReview?.running ||
      loopPlanReview?.latest_review ||
      loopPlanReview?.latest ||
      loopState?.plan_review?.latest_review ||
      loopState?.plan_review?.latest ||
      loopState?.plan_review?.active
  );
  const r32LayoutMode = deriveR32LayoutMode({
    width: panelStyle.width || panelSize.width || 456,
    maximized: panelMaximized,
    collabMode: effectiveCollabMode,
  });

  const openR24Confirm = useCallback(
    (step) => {
      if (!canEnterConfirmStep(step, loopState, { activeLoopId })) {
        showToast("当前阶段尚不满足进入条件，不能越级操作");
        return;
      }
      setConfirmError("");
      setConfirmWarnAck(false);
      setConfirmBusy(false);
      confirmBusyRef.current = false;
      setConfirmStep(step);
      setLoopView("main");
    },
    [loopState, activeLoopId, showToast]
  );

  const closeR24Confirm = useCallback(() => {
    if (confirmBusyRef.current) return;
    setConfirmStep("IDLE");
    setConfirmError("");
    setConfirmWarnAck(false);
  }, []);

  const handleR24PrimaryAction = useCallback(
    (action) => {
      if (!action) return;
      const kind = action.kind;
      if (kind === "switch_deep") {
        sendLoopCommand("set_collab_mode", { mode: "deep" });
        return;
      }
      if (kind === "start_loop") {
        const goal = String(loopGoalInput || "").trim();
        if (!goal) {
          showToast("请先输入深度合作总目标");
          return;
        }
        if (sendLoopCommand("start_loop", { root_goal: goal })) setLoopGoalInput("");
        return;
      }
      if (kind === "review_plan") {
        sendLoopCommand("review_plan", {
          phase_id: action.phaseId || loopState?.current_phase_id || undefined,
        });
        return;
      }
      if (kind === "approve_and_release") {
        openR24Confirm("CONFIRM_PLAN_AND_RELEASE");
        return;
      }
      if (kind === "request_diff_gate") {
        openR24Confirm("CONFIRM_DIFF_GATE");
        return;
      }
      if (kind === "accept_phase") {
        openR24Confirm("CONFIRM_ACCEPT_PHASE");
        return;
      }
      if (kind === "cancel_release_arm") {
        sendLoopCommand("cancel_release_arm", {
          user_confirmed: true,
          roadmap_id: loopState?.roadmap?.roadmap_id || undefined,
        });
        return;
      }
      if (kind === "seal_loop") {
        sendLoopCommand("snapshot", {});
        return;
      }
      if (kind === "advanced_recovery") {
        setR24AdvancedOpen(true);
        return;
      }
      if (kind === "wait" || kind === "wait_roadmap" || kind === "wait_plan_gate" || kind === "none") return;
      if (action.command) sendLoopCommand(action.command, action.payload || {});
    },
    [loopGoalInput, loopState, openR24Confirm, sendLoopCommand, showToast]
  );

  const submitInterjection = useCallback(
    (rawText) => {
      const text = String(rawText || "").trim();
      if (!text) return false;
      if (connection !== "online") {
        showToast("Daemon 离线，无法插话");
        return false;
      }
      const currentSession = boundSessionRef.current || sessionRef.current || {};
      if (!currentSession.advisor_session_id && !currentSession.ag_session_id) {
        showToast("当前会话尚未绑定，无法插话");
        return false;
      }
      const loopId = String(
        activeLoopId ||
          loopState?.loop_run_id ||
          loopState?.loop?.loop_run_id ||
          currentSession.active_loop_id ||
          ""
      );
      if (!loopId) {
        showToast("当前没有进行中的深度任务，已按普通消息发送");
        return submitComposer(text, "gemini");
      }
      const phaseId = loopCurrentPhase?.phase_id || loopState?.current_phase_id || undefined;
      const requestId = makeRequestId("ireq");
      stopSuppressUntilRef.current = 0;
      stoppedTurnRef.current = null;
      terminalTurnsRef.current.clear();
      latestStreamTurnRef.current = null;
      setQueueNotice(null);
      const ok = send({
        type: "user_send_to_gemini",
        text,
        request_id: requestId,
        advisor_session_id: currentSession.advisor_session_id,
        ag_session_id: currentSession.ag_session_id,
        session_nonce: currentSession.session_nonce || undefined,
        loop_run_id: loopId,
        phase_id: phaseId,
        interjection_mode: "advisory",
        interjection: true,
      });
      if (ok) {
        setMessages((prev) =>
          upsertMessage(prev, {
            id: `user:${requestId}`,
            role: "user",
            kind: "user_interjection",
            text,
            target: "gemini",
            request_id: requestId,
            loop_run_id: loopId,
            phase_id: phaseId,
            badge: "插话",
            created_at: new Date().toISOString(),
          })
        );
        showToast("已插话：进入 Gemini 队列，不会打断当前生成");
      } else {
        showToast("Daemon 离线，插话未发送");
      }
      return ok;
    },
    [
      activeLoopId,
      connection,
      loopCurrentPhase,
      loopState,
      send,
      showToast,
      submitComposer,
    ]
  );

  const handleCollabModeSelect = useCallback(
    (targetMode) => {
      const draftText =
        String(composerDraftRef.current?.text || "").trim() || String(loopGoalInput || "").trim();
      const plan = planCollabModeSelect({
        targetMode,
        currentMode: effectiveCollabMode,
        deepLoopEnabled,
        loopHasActive: Boolean(activeLoopId || loopState?.loop_run_id || loopState?.loop),
        killSwitchActive: Boolean(loopState?.writes_paused),
        draftText,
        loopRunning: Boolean(
          loopState?.executor_busy ||
            ["RUNNING", "EXECUTING"].includes(String(loopState?.loop?.status || "").toUpperCase())
        ),
      });
      if (plan.action === "noop") return;
      if (plan.toast) showToast(plan.toast);
      if (plan.action === "blocked") return;
      if (plan.mode === "deep") {
        setPanelSize((prev) => {
          const next = {
            width: Math.max(Number(prev?.width) || 0, R32_DEEP_DEFAULT_WIDTH),
            height: Math.max(Number(prev?.height) || 0, R32_DEEP_DEFAULT_HEIGHT),
          };
          saveR28PanelSize(undefined, next);
          return next;
        });
        setLoopDrawerOpen(true);
        setLoopView("main");
        sendLoopCommand(plan.command, plan.payload || {});
        if (plan.clearDraft) {
          try {
            composerApiRef.current?.setText?.("");
          } catch (e) {}
          setLoopGoalInput("");
        }
        return;
      }
      if (plan.command) sendLoopCommand(plan.command, plan.payload || {});
      setLoopDrawerOpen(false);
      setLoopView("main");
      setR32BgMenuOpen(false);
    },
    [
      activeLoopId,
      deepLoopEnabled,
      effectiveCollabMode,
      loopGoalInput,
      loopState,
      sendLoopCommand,
      showToast,
    ]
  );

  const handleDeepSwitchToggle = useCallback(() => {
    handleCollabModeSelect(effectiveCollabMode === "deep" ? "daily" : "deep");
  }, [effectiveCollabMode, handleCollabModeSelect]);

  const executeR24Confirm = useCallback(() => {
    if (confirmBusyRef.current) return;
    if (!confirmStep || confirmStep === "IDLE") return;
    confirmBusyRef.current = true;
    setConfirmBusy(true);
    setConfirmError("");
    let sent = false;
    if (confirmStep === "CONFIRM_PLAN_AND_RELEASE") {
      const a = r24Approval;
      sent = sendLoopCommand("approve_and_release", {
        user_confirmed: true,
        roadmap_id: a.roadmapId || undefined,
        expected_version: a.expectedVersion,
        expected_snapshot_hash: a.expectedSnapshotHash || undefined,
        phase_id: a.targetPhaseId || undefined,
        order_id: a.stagedOrder?.order_id || undefined,
        source: "overlay_combined_btn",
        reason: "overlay_combined_confirm",
      });
    } else if (confirmStep === "CONFIRM_DIFF_GATE") {
      const pid = r24Acceptance.phaseId || loopState?.current_phase_id;
      sent = sendLoopCommand("request_diff_gate", { phase_id: pid });
    } else if (confirmStep === "CONFIRM_ACCEPT_PHASE") {
      const pid = r24Acceptance.phaseId || loopState?.current_phase_id;
      sent = sendLoopCommand("accept_phase", {
        phase_id: pid,
        user_confirmed: true,
        reason: "overlay_confirm_accept",
        diff_gate_verdict: r24Acceptance.diffGateVerdict || undefined,
      });
    }
    if (!sent) {
      confirmBusyRef.current = false;
      setConfirmBusy(false);
      setConfirmError("Daemon 离线或操作未发送，请检查连接后重试");
      return;
    }
    setTimeout(() => {
      if (confirmBusyRef.current) {
        confirmBusyRef.current = false;
        setConfirmBusy(false);
      }
    }, 15000);
  }, [confirmStep, r24Approval, r24Acceptance, loopState, sendLoopCommand]);

  const rejectR24Phase = useCallback(() => {
    if (confirmBusyRef.current) return;
    const pid = r24Acceptance.phaseId || loopState?.current_phase_id;
    if (!pid) return;
    confirmBusyRef.current = true;
    setConfirmBusy(true);
    setConfirmError("");
    const sent = sendLoopCommand("reject_phase", {
      phase_id: pid,
      user_confirmed: true,
      reason: "overlay_reject_phase",
    });
    if (!sent) {
      confirmBusyRef.current = false;
      setConfirmBusy(false);
      setConfirmError("Daemon 离线或操作未发送，请检查连接后重试");
    }
  }, [r24Acceptance, loopState, sendLoopCommand]);

  const resetPanelSize = useCallback(() => {
    const next =
      effectiveCollabMode === "deep"
        ? { width: R32_DEEP_DEFAULT_WIDTH, height: R32_DEEP_DEFAULT_HEIGHT }
        : clampR28PanelSize(
            {},
            { width: window.innerWidth || 1280, height: window.innerHeight || 800 }
          );
    setPanelSize(next);
    setPanelMaximized(false);
    saveR28PanelSize(undefined, next);
  }, [effectiveCollabMode]);

  const onPanelResizePointerDown = useCallback((ev) => {
    if (panelMaximized) return;
    if (ev.button != null && ev.button !== 0) return;
    ev.preventDefault();
    ev.stopPropagation();
    const startX = ev.clientX;
    const startY = ev.clientY;
    const start = { width: panelSizeRef.current.width, height: panelSizeRef.current.height };
    let latest = start;
    const onMove = (e) => {
      latest = resizeR32PanelRect(
        start,
        { dx: e.clientX - startX, dy: e.clientY - startY },
        { width: window.innerWidth || 1280, height: window.innerHeight || 800 },
        { collabMode: effectiveCollabMode }
      );
      setPanelSize(latest);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      saveR28PanelSize(undefined, latest);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  }, [panelMaximized, effectiveCollabMode]);

  const retryLastLoopAction = useCallback(() => {
    const last = loopLastActionRef.current;
    if (!last || !last.action) return;
    const extra = { ...(last.extra || {}) };
    delete extra.client_action_id;
    sendLoopCommand(last.action, extra);
  }, [sendLoopCommand]);

  const refreshLoopState = useCallback(() => {
    requestLoopStateRefresh();
  }, [requestLoopStateRefresh]);

  const sendLoopScopedCommand = useCallback(
    (action, extra = {}) =>
      sendLoopCommand(action, {
        loop_run_id: activeLoopId || loopState?.loop_run_id || "",
        ...(extra || {}),
      }),
    [activeLoopId, loopState, sendLoopCommand]
  );

  const openPlanGraph = useCallback(() => {
    const loopId = activeLoopId || loopState?.loop_run_id || "";
    setLoopView("plan_graph");
    setLoopDrawerOpen(true);
    sendLoopCommand("plan_graph_get", { loop_run_id: loopId, mode: "full" });
  }, [activeLoopId, loopState, sendLoopCommand]);

  const openR24Advanced = useCallback(() => {
    setLoopDrawerOpen(true);
    setLoopView("main");
    setR24AdvancedOpen(true);
    sendLoopCommand("get_state");
    if (loopHasActive) {
      sendLoopCommand("get_policy");
      sendLoopCommand("get_metrics");
      sendLoopCommand("get_events", loopEventFilter);
    }
  }, [loopHasActive, loopEventFilter, sendLoopCommand]);

  const handlePendingAction = useCallback(
    (act) => {
      if (!act || typeof act !== "object") return;
      if (act.disabled) {
        showToast(act.disabledReason || "当前操作暂不可用");
        return;
      }
      if (act.kind === "loop_command") {
        if (act.command) sendLoopCommand(act.command, act.payload || {});
        return;
      }
      if (act.kind === "open_modal") {
        if (act.modalStep) openR24Confirm(act.modalStep);
        return;
      }
      if (act.kind === "resolve_action") {
        runAction("resolve_action", {
          action_id: act.action_id,
          option_id: act.option_id || "deny",
        });
        return;
      }
      if (act.kind === "workspace_add") {
        if (workspaceView.canConfirm) setWorkspaceConfirmOpen(true);
        else showToast(act.disabledReason || workspaceView.disabledReason || "当前工作区不可加入白名单");
        return;
      }
      if (act.kind === "focus_decisions") {
        if (loopView !== "main") setLoopView("main");
        try {
          const el = document.querySelector("[data-r31-decision-panel]");
          if (el && typeof el.scrollIntoView === "function") {
            el.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        } catch (e) {}
        return;
      }
      if (act.kind === "open_advanced") {
        openR24Advanced();
      }
    },
    [loopView, openR24Advanced, openR24Confirm, runAction, sendLoopCommand, showToast, workspaceView]
  );

  const panelClass = `panel ${panelActive ? "is-active" : ""} ${
    panelPinned ? "is-pinned" : ""
  } ${openActions.length > 0 || streaming ? "has-pending-action" : ""} ${
    uiRev === "r24" ? "r28-panel-v2" : ""
  } ${panelMaximized ? "r28-panel-maximized is-maximized" : ""} ${
    effectiveCollabMode === "deep"
      ? "is-deep r32-deep"
      : effectiveCollabMode === "gemini_lead"
        ? "is-gemini-lead r32-gemini-lead"
        : "is-daily r32-daily"
  } ${r32LayoutMode === "deep_wide" ? "r32-wide" : "r32-narrow"}`.trim();

  const renderOpenActions = () =>
    openActions.map((card) => (
      <div className="action-card" key={card.id}>
        <div className="action-title">{card.title || "需要人工确认"}</div>
        {card.kind === "permission_confirm" && card.detail && (
          <div className="action-detail">
            {card.detail.write_tool ? "⚠ 写入/记忆类工具 · " : ""}
            {String(card.detail.prompt_text || "").slice(0, 220)}
          </div>
        )}
        {card.kind === "data_request" && card.detail && (
          <div className="action-detail">
            {card.detail.purpose ? `\n用途：${String(card.detail.purpose)}` : ""}
            {card.detail.reason ? `${card.detail.purpose ? "\n" : "\n"}原因：${String(card.detail.reason).slice(0, 260)}` : ""}
            {card.detail.targets_summary ? `\n范围：${String(card.detail.targets_summary).slice(0, 320)}` : ""}
            {card.detail.question ? `\n说明：${String(card.detail.question).slice(0, 220)}` : ""}
          </div>
        )}
        {card.kind === "plan_handoff" && card.detail && (
          <div className="action-detail">
            {card.detail.is_streaming === true && (
              <div style={{ color: "#f87171", marginBottom: 4 }}>⚠ 回复仍在生成中</div>
            )}
            {card.detail.url_drifted === true && (
              <div style={{ color: "#f87171", marginBottom: 4 }}>⚠ 当前对话与绑定会话不一致</div>
            )}
            <div style={{ opacity: 0.8, marginBottom: 4 }}>
              {`${card.detail.workspace_label || "未绑定工作区"} · ${
                card.detail.char_count != null ? card.detail.char_count : 0
              } 字符${
                card.detail.source
                  ? ` · ${
                      card.detail.source === "selection"
                        ? "选中文本"
                        : card.detail.source === "latest_reply"
                          ? "最新回复"
                          : card.detail.source
                    }`
                  : ""
              }`}
            </div>
            {card.detail.preview_text ? (
              <div style={{ whiteSpace: "pre-wrap", maxHeight: 140, overflowY: "auto" }}>
                {String(card.detail.preview_text)}
              </div>
            ) : null}
          </div>
        )}
        <div className="action-options">
          {(card.options || []).map((opt) => {
            const label = typeof opt === "string" ? opt : opt && opt.label ? opt.label : "确认";
            const oid = typeof opt === "string" ? opt : opt && opt.id ? opt.id : label;
            const isPrimary = typeof opt === "object" && opt && opt.primary === true;
            const degraded =
              card.kind === "plan_handoff" &&
              card.detail &&
              (card.detail.is_streaming === true || card.detail.url_drifted === true);
            return (
              <button
                type="button"
                className={`action-btn${isPrimary && degraded ? " action-btn-secondary" : ""}`}
                key={oid}
                style={isPrimary && degraded ? { opacity: 0.75 } : undefined}
                onClick={() => resolveCard(card, opt)}
              >
                {label}
              </button>
            );
          })}
          <button
            type="button"
            className="action-btn"
            onClick={() => runAction("dismiss_action", { action_id: card.id })}
          >
            忽略
          </button>
        </div>
      </div>
    ));

  const renderDataGrants = () =>
    dataGrants.length > 0 ? (
      <div className="grant-bar" role="status" aria-label="本会话数据读取授权">
        {dataGrants.map((g, idx) => {
          const grantKey = g.key || `${g.kind}-${g.prefix || g.label || idx}`;
          const label =
            g.kind === "prefix" && g.prefix
              ? `已放行目录: ${g.prefix}/*`
              : `已放行: ${g.label || g.prefix || "范围"}`;
          const kb = Math.max(0, Math.round(Number(g.remaining_bytes || 0) / 1024));
          return (
            <span
              className="grant-chip"
              key={grantKey}
              title={`${label} · 剩余 ${g.remaining_bytes || 0} 字节 · ${g.uses || 0}/${g.max_uses || 0} 次`}
            >
              <span className="grant-chip-label">{label}</span>
              <span className="grant-chip-meta">
                {kb}KB · {g.uses || 0}/{g.max_uses || 0}
              </span>
              <button
                type="button"
                className="grant-revoke-btn"
                title={g.key ? "撤销此授权" : "撤销本会话数据读取授权"}
                onClick={() => runAction("revoke_data_grants", g.key ? { grant_key: g.key } : undefined)}
              >
                撤销
              </button>
            </span>
          );
        })}
      </div>
    ) : null;

  const orbCommState = computeOrbCommState({
    streaming,
    orbState,
    connection,
    bridgeConnected: session ? session.bridge_connected : null,
    queued: Boolean(
      queueNotice &&
        (queueNotice.queued || Number(queueNotice.position || 0) > 0 || queueNotice.status === "queued")
    ),
  });
  const orbBadgeCount = Math.max(unread, openActions.length, pendingActionCount);
  const orbUnreadBadge = formatUnreadBadge(orbBadgeCount);
  const orbLabel = orbAriaLabel({ commState: orbCommState, unread: orbBadgeCount });
  const orbToastPlacement = toast
    ? computeOrbToastPlacement({
        orbX: pos.x,
        orbY: pos.y,
        orbW: collapsed ? 22 : 42,
        orbH: collapsed ? 22 : 42,
        viewportW: typeof window !== "undefined" ? window.innerWidth || 1280 : 1280,
        viewportH: typeof window !== "undefined" ? window.innerHeight || 800 : 800,
      })
    : null;

  return (
    <div className="ag-root" data-theme={designTheme} data-glass={glassMode} data-ui-rev={uiRev} onPointerDownCapture={(ev) => {
        const targetEl = ev.target && typeof ev.target.closest === "function" ? ev.target : null;
        if (!(targetEl && targetEl.closest(".header-menu, .header-menu-btn"))) {
          if (headerMenuOpenRef.current) setHeaderMenuOpen(false);
        }
        if (!(targetEl && targetEl.closest(".bubble-ctx-menu"))) {
          if (bubbleCtxMenuRef.current) setBubbleCtxMenu(null);
        }
        const hit = classifyOverlayPointerDown({
          target: ev.target,
          panel: panelRef.current,
          orb: orbRef.current,
        });
        if (!hit.insideMenu) {
          setMenu(null);
          setCtxMenu(null);
        }
        if (openDropdownRef.current && !hit.insideSelect) {
          setOpenDropdownId(null);
        }
        if (hit.insidePanel) {
          isPointerInsideRef.current = true;
          return;
        }
        isPointerInsideRef.current = false;
        if (hit.insideSelect || hit.insideOrb || hit.insideMenu) return;
        hasFocusWithinRef.current = false;
        clearBlurTimer();
        setOpenDropdownId(null);
        if (!panelPinned) {
          setPanelOpen(false);
          setPanelActive(false);
        }
      }}
    >
      <div
        className={`orb ${lampClass} ${collapsed ? "collapsed" : ""} ${orbDragging ? "dragging orb-dragging" : ""} ${isPulsing ? "orb-pulse" : ""}`}
        ref={orbRef}
        style={{
          "--orb-x": `${dragRef.current ? dragRef.current.currX : pos.x}px`,
          "--orb-y": `${dragRef.current ? dragRef.current.currY : pos.y}px`,
        }}
        data-alert-seq={alertSeq}
        data-alert={isPulsing ? "pulse" : "idle"}
        data-pulsing={isPulsing ? "true" : "false"}
        data-comm={orbCommState}
        data-unread-count={unread}
        data-pending-count={pendingActionCount}
        role="button"
        tabIndex={0}
        aria-label={orbLabel}
        onPointerDown={onOrbPointerDown}
        onKeyDown={(ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            const next = !panelOpenRef.current;
            setPanelOpen(next);
            setPanelActive(next);
            if (!next) {
              setInputOpen(false);
              setPanelPinned(false);
            }
          }
        }}
        onAnimationEnd={(ev) => {
          if (
            ev.target === ev.currentTarget &&
            (String(ev.animationName || "").includes("agOrbShakeFlash") ||
              String(ev.animationName || "").includes("agOrbFlashOnly"))
          ) {
            setIsPulsing(false);
            if (pulseTimerRef.current) {
              clearTimeout(pulseTimerRef.current);
              pulseTimerRef.current = null;
            }
          }
        }}
        onDoubleClick={(ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          setCollapsed((c) => !c);
        }}
        onContextMenu={onOrbContextMenu}
        title={
          isPwaShell
            ? `Advisor · ${lamp} · 左键切换外壳窗口 / 右键菜单 / 双击折叠 / Alt+G 开关面板`
            : `Advisor · ${lamp} · 左键对话 / 右键菜单 / 双击折叠 / Alt+G 开关面板`
        }
      >
        <span className="orb-label">AG</span>
        <span className="orb-dot" />
        {orbUnreadBadge && !panelOpen ? (
          <span
            className={`orb-badge orb-unread-dot${orbUnreadBadge.label ? " has-count" : ""}`}
            data-unread-badge="true"
            data-unread-count={orbUnreadBadge.count}
            data-pending-count={pendingActionCount}
            aria-label={orbUnreadBadge.aria}
          >
            {orbUnreadBadge.label}
          </span>
        ) : null}
      </div>

      {!hidden && !pwaShellHealthy && panelOpen && (
        <div
          className={panelClass}
          style={panelStyle}
          ref={panelRef}
          data-r28-panel-v2={uiRev === "r24" ? "true" : undefined}
          data-r28-view-mode={panelMaximized ? "maximized" : "normal"}
          data-r32-layout={r32LayoutMode}
          onPointerDown={() => {
            isPointerInsideRef.current = true;
            try { clearTimeout(collapseTimerRef.current); } catch (e) {}
            clearBlurTimer();
            setPanelActive(true);
          }}
          onPointerEnter={() => {
            isPointerInsideRef.current = true;
            try { clearTimeout(collapseTimerRef.current); } catch (e) {}
          }}
          onTouchStart={() => {
            isPointerInsideRef.current = true;
            clearBlurTimer();
            setPanelActive(true);
          }}
          onFocus={() => {
            clearBlurTimer();
            try { clearTimeout(collapseTimerRef.current); } catch (e) {}
            hasFocusWithinRef.current = true;
            setPanelActive(true);
          }}
          onPointerLeave={() => {
            isPointerInsideRef.current = false;
            if (!menu && !ctxMenu && !panelPinned && !focusStillInsidePanel() && !dragRef.current && !openDropdownRef.current) setPanelActive(false);
          }}
          onBlur={(e) => {
            clearBlurTimer();
            const related = e.relatedTarget;
            if (
              related &&
              ((panelRef.current && panelRef.current.contains(related)) ||
                (e.currentTarget && e.currentTarget.contains(related)))
            ) {
              hasFocusWithinRef.current = true;
              return;
            }
            hasFocusWithinRef.current = false;
            blurTimerRef.current = setTimeout(() => {
              if (focusStillInsidePanel() || isPointerInsideRef.current || openDropdownRef.current || dragRef.current || menu || ctxMenu || panelPinned) return;
              setPanelActive(false);
            }, 120);
          }}
        >
          {uiRev === "r24" && (
            <div
              className="r24-resize-handle"
              role="separator"
              aria-label="调整面板大小"
              title="拖拽调整面板大小（双击恢复默认）"
              onPointerDown={onPanelResizePointerDown}
              onDoubleClick={resetPanelSize}
            />
          )}
          <PanelHeader
            lamp={lamp}
            statusText={statusText}
            autoSubmitMode={session.auto_submit_mode}
            modeText={modeText}
            pausedWrites={pausedWrites}
            handoffState={handoffState}
            handoffStateText={handoffStateText}
            handoffReason={handoffReason}
            onTogglePausedWrites={() => runAction("toggle_paused_writes")}
            onCycleMode={() => runAction("cycle_hooks_mode")}
            panelPinned={panelPinned}
            onTogglePin={handleTogglePin}
            onClose={handleClosePanel}
            workspaceView={workspaceView}
            onWorkspaceClick={() => {
              if (workspaceView.canConfirm && !workspaceBusyRef.current) {
                setHeaderMenuOpen(false);
                setWorkspaceConfirmOpen(true);
              }
            }}
            isOverlayProxy={isOverlayProxy}
            webWindowLabel={webWindowLabel}
            onToggleWebWindow={handleToggleWebWindow}
            onOpenLoginWindow={handleOpenLoginWindow}
            historyOpen={historyOpen}
            onToggleHistory={handleToggleHistory}
            headerMenuOpen={headerMenuOpen}
            onToggleHeaderMenu={() => setHeaderMenuOpen((open) => !open)}
            onCloseHeaderMenu={() => setHeaderMenuOpen(false)}
          />
          <div
            className="r24-tool-card"
            data-r44-control-bar="true"
            style={{ marginTop: 8 }}
          >
            <div className="r24-section-title">主控开关（极简模式）</div>
            <div className="r24-inline-note" data-r44-status-line="true">
              {`主导权：${r44Control.control_owner === "local_user" ? "人工接管" : "Gemini 主导"} · 全自动：${advisorLead?.full_auto_mode ? "开" : "关"} · 急停：${r44Control.paused_writes ? "开" : "关"}${r44Notice ? " · " + r44Notice : ""}`}
            </div>
            <div className="r24-advanced-grid">
              <button
                type="button"
                className={`r24-btn${r44Control.control_owner === "local_user" ? " r24-btn-primary" : ""}`}
                data-r44-control-btn={r44Control.control_owner === "local_user" ? "lead_handback" : "lead_takeover"}
                disabled={r44Busy || connection !== "online"}
                onClick={() =>
                  leadAction(r44Control.control_owner === "local_user" ? "lead_handback" : "lead_takeover", {})
                }
              >
                {r44Busy
                  ? "处理中…"
                  : r44Control.control_owner === "local_user"
                    ? "交还 Gemini（解锁全部）"
                    : "人工接管"}
              </button>
              <button
                type="button"
                className={`r24-btn${r44Control.paused_writes ? " r24-btn-primary" : " r24-btn-danger"}`}
                data-r44-control-btn={r44Control.paused_writes ? "lead_resume_writes" : "lead_stop"}
                disabled={r44Busy || connection !== "online"}
                onClick={() =>
                  leadAction(r44Control.paused_writes ? "lead_resume_writes" : "lead_stop", {})
                }
              >
                {r44Busy ? "处理中…" : r44Control.paused_writes ? "解除急停" : "紧急急停"}
              </button>
              <button
                type="button"
                className={`r24-btn${advisorLead?.full_auto_mode ? " r24-btn-primary" : ""}`}
                data-r44-full-auto-toggle="true"
                disabled={connection !== "online"}
                onClick={() => {
                  const next = !Boolean(advisorLead?.full_auto_mode);
                  sendLoopCommand("set_full_auto_mode", { enabled: next });
                }}
              >
                {advisorLead?.full_auto_mode ? "全自动授权：开" : "全自动授权：关"}
              </button>
            </div>
            {r44Commands.length > 0 && (
              <div data-r44-command-list="true">
                {r44Commands.slice(0, 8).map((row) => {
                  const card = buildLeadConfirmCard(row);
                  return (
                    <div className="r24-tool-card" key={card.command_id} data-r44-command-card={card.command_id}>
                      <div className="r24-section-title">{`${card.command_id} · ${card.tier_label} · ${card.status_label}`}</div>
                      <div className="r24-inline-note">{card.summary}</div>
                      {card.files_count > 0 && (
                        <div className="r24-inline-note" data-r44-files="true">{`文件：${card.files.slice(0, 6).join(", ")}`}</div>
                      )}
                      {card.requires_confirm && (
                        <div data-r44-confirm-card="true">
                          <div className="r24-inline-note">{`需要本地确认：${card.title}${card.verify_label ? " · 验证：" + card.verify_label : ""}`}</div>
                          <div className="r24-advanced-grid">
                            <button
                              type="button"
                              className="r24-btn r24-btn-primary"
                              data-r44-confirm={card.command_id}
                              disabled={!card.can_confirm || r44Busy || connection !== "online"}
                              onClick={() => leadAction("lead_confirm", { command_id: card.command_id, user_confirmed: true })}
                            >
                              确认执行
                            </button>
                            <button
                              type="button"
                              className="r24-btn r24-btn-warn"
                              data-r44-reject={card.command_id}
                              disabled={!card.can_reject || r44Busy || connection !== "online"}
                              onClick={() => leadAction("lead_reject", { command_id: card.command_id, reason: "overlay_reject" })}
                            >
                              拒绝
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
            {r44MemoryOpen && (
              <div data-r44-memory-panel="true">
                <div className="r24-inline-note">
                  {r44MemoryIndex
                    ? (() => {
                        const idx = formatMemoryIndexView(r44MemoryIndex);
                        return `索引 ${idx.rel_path} · ${idx.size_bytes}/${idx.max_bytes} 字节 · 文档 ${r44MemoryDocs.length} 篇`;
                      })()
                    : `编号记忆文档 ${r44MemoryDocs.length} 篇`}
                </div>
                {formatMemoryDocList({ docs: r44MemoryDocs }).slice(0, 12).map((doc) => (
                  <div className="r24-tool-card" key={doc.doc_id} data-r44-memory-doc={doc.doc_id}>
                    <div className="r24-section-title">{`${doc.doc_id} · ${doc.kind_label} · ${doc.title}`}</div>
                    <div className="r24-inline-note">{doc.summary}</div>
                    <div className="r24-advanced-grid">
                      <button
                        type="button"
                        className="r24-btn"
                        data-r44-memory-read={doc.doc_id}
                        disabled={r44Busy || connection !== "online"}
                        onClick={() => leadAction("lead_memory_read", { doc_id: doc.doc_id, start_line: 1, end_line: 160 })}
                      >
                        读取（≤8KB）
                      </button>
                    </div>
                  </div>
                ))}
                {r44MemoryRead && (() => {
                  const view = buildMemoryReadView(r44MemoryRead);
                  return (
                    <div className="r24-tool-card" data-r44-memory-read-view={view.doc_id || "true"}>
                      <div className="r24-section-title">{`${view.doc_id} · ${view.kind_label} · 行 ${view.start_line}-${view.end_line}/${view.total_lines}`}</div>
                      <pre style={{ whiteSpace: "pre-wrap", maxHeight: 220, overflow: "auto" }}>{view.content}</pre>
                    </div>
                  );
                })()}
              </div>
            )}
          </div>
          <div
            className={`collab-bar r32-collab-bar ${
              effectiveCollabMode === "deep"
                ? "is-deep"
                : effectiveCollabMode === "gemini_lead"
                  ? "is-gemini-lead"
                  : "is-daily"
            }`}
            data-collab-mode={effectiveCollabMode}
            data-r32-switch-bar="true"
          >
            <div
              className="collab-switch r32-mode-switch-wrap r32-mode-segmented"
              role="radiogroup"
              aria-label="协作模式选择（日常咨询 / 深度合作 / Gemini 主导）"
            >
              <span className="r32-mode-label">
                {effectiveCollabMode === "deep"
                  ? "深度合作"
                  : effectiveCollabMode === "gemini_lead"
                    ? "Gemini 主导"
                    : "日常咨询"}
              </span>
              <button
                type="button"
                role="radio"
                aria-checked={effectiveCollabMode === "daily"}
                aria-label="日常咨询"
                className={`r32-mode-btn r32-daily-btn ${effectiveCollabMode === "daily" ? "is-active" : ""}`}
                data-collab-mode-btn="daily"
                data-r32-daily-switch="true"
                onClick={() => handleCollabModeSelect("daily")}
                title="日常咨询：仅对话与咨询，不自动推进任务"
              >
                日常
              </button>
              {deepLoopEnabled && (
                <button
                  type="button"
                  role="radio"
                  aria-checked={effectiveCollabMode === "deep"}
                  aria-label="深度合作"
                  className={`r32-mode-btn r32-deep-btn ${effectiveCollabMode === "deep" ? "is-active" : ""}`}
                  data-r32-deep-switch="true"
                  data-collab-mode-btn="deep"
                  onClick={() => handleCollabModeSelect("deep")}
                  title="深度合作：路线图 / 工单 / 自动推进"
                >
                  深度
                </button>
              )}
              <button
                type="button"
                role="radio"
                aria-checked={effectiveCollabMode === "gemini_lead"}
                aria-label="Gemini 主导"
                className={`r32-mode-btn r32-gemini-lead-btn ${effectiveCollabMode === "gemini_lead" ? "is-active" : ""}`}
                data-collab-mode-btn="gemini_lead"
                data-gemini-lead-btn="true"
                onClick={() => handleCollabModeSelect("gemini_lead")}
                title="Gemini 主导：Gemini 作为 BOSS 提出指令，需本地确认后由中层子代理执行；仅作用于当前会话及已登记的 fork"
              >
                Gemini 主导
              </button>
            </div>
            {loopHasActive && (
              <span
                className={`collab-badge ${loopRunning ? "is-running" : ""}`}
                title={`Loop ID: ${activeLoopId || loopState?.loop_run_id || ""}`}
              >
                {loopProgressText || "深度任务"}
              </span>
            )}
            {effectiveCollabMode !== "deep" && loopHasActive && (
              <div className="r32-bg-wrap">
                <button
                  type="button"
                  className={`collab-badge is-running r32-bg-capsule ${r32BgMenuOpen ? "is-open" : ""}`}
                  data-r32-bg-capsule="true"
                  aria-expanded={r32BgMenuOpen}
                  title="后台深度任务仍在运行，点击管理"
                  onClick={() => setR32BgMenuOpen((v) => !v)}
                >
                  后台运行中 · {String(loopProgressText || "深度任务").split(" · ")[0]}
                </button>
                {r32BgMenuOpen && (
                  <div className="r32-bg-menu" role="menu" data-r32-bg-menu="true">
                    <div className="r32-bg-menu-title">后台深度任务</div>
                    <div className="r32-bg-menu-sub">
                      {loopProgressText || "运行中"} · 关闭开关不会中止任务
                    </div>
                    <button
                      type="button"
                      role="menuitem"
                      className="r32-bg-menu-btn"
                      onClick={() => setR32BgMenuOpen(false)}
                    >
                      保持后台运行
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="r32-bg-menu-btn"
                      disabled={!r27Active}
                      onClick={() => {
                        sendLoopCommand("pause_autonomy", {
                          loop_run_id: activeLoopId || loopState?.loop_run_id || "",
                        });
                        setR32BgMenuOpen(false);
                      }}
                    >
                      暂停自动推进
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="r32-bg-menu-btn is-danger"
                      disabled={!loopState?.current_phase_id}
                      onClick={() => {
                        sendLoopCommand("cancel_phase", {
                          loop_run_id: activeLoopId || loopState?.loop_run_id || undefined,
                          phase_id: loopCurrentPhase?.phase_id || loopState?.current_phase_id || undefined,
                        });
                        setR32BgMenuOpen(false);
                      }}
                    >
                      取消当前阶段
                    </button>
                  </div>
                )}
              </div>
            )}
            {loopPendingConfirm && (
              <span className="collab-badge is-pending" title="当前步骤等待本地用户确认">
                待确认
              </span>
            )}
            {loopState?.writes_paused && (
              <span className="collab-badge is-danger" title="Kill Switch 急停已开启">
                急停中
              </span>
            )}
            <span className="collab-bar-spacer" />
            {effectiveCollabMode === "deep" && !loopDrawerOpen && (
              <button
                type="button"
                className={`web-window-btn loop-drawer-toggle ${loopDrawerOpen ? "is-open" : ""}`}
                aria-expanded={Boolean(loopDrawerOpen)}
                title="打开深度合作面板（路线图 / 报告 / 封存）"
                onClick={() => {
                  const nextOpen = !loopDrawerOpen;
                  setLoopDrawerOpen(nextOpen);
                  if (nextOpen) {
                    sendLoopCommand("get_state");
                    if (loopHasActive) {
                      sendLoopCommand("get_policy");
                      sendLoopCommand("get_metrics");
                      sendLoopCommand("get_events", loopEventFilter);
                    }
                  }
                }}
              >
                {loopDrawerOpen ? "收起深度" : "深度面板"}
              </button>
            )}
            {uiRev === "legacy" && (
              <button
                type="button"
                className="web-window-btn"
                title="切换回 R24 新版界面"
                onClick={() => changeUiRev("r24")}
              >
                新版界面
              </button>
            )}
          </div>
          <div
            className="ui-bar r32-global-ui-bar"
            data-r41-gemini-ui-bar="true"
            title={geminiUi.error || "Gemini 网页控件联动（最佳努力，网页未暴露时显示不可调）"}
          >
            <span className="ui-label">Gemini 网页</span>
            <span
              className="ui-policy-default"
              data-r41-default-policy="true"
              title="未手动指定时，发送前自动选择当前可用的最强模型与最高思考强度"
            >
              默认 {geminiUi.recommended_model || "Neon"} · {thinkingLabel(geminiUi.recommended_thinking || "High")}
            </span>
            {(geminiUi.model || geminiUi.thinking) && (
              <span className="ui-actual" data-r41-actual-ui="true">
                实际 {geminiUi.model || "-"} / {thinkingLabel(geminiUi.thinking || "-")}
              </span>
            )}
            {(geminiUi.model_auto_promoted || geminiUi.model_policy_reason === "auto_new_model") ? (
              <span
                className="model-auto-promoted-badge"
                data-r22-auto-promoted="true"
                title={`检测到网页新增模型，已自动优先选择：${geminiUi.model || geminiUi.recommended_model || ""}`}
              >
                自动升级 · {geminiUi.model || geminiUi.recommended_model || "新模型"}
              </span>
            ) : null}
            {modelEnforceError ? (
              <span className="model-enforce-error" data-r22-model-error="true" role="alert">
                <span title={modelEnforceError.message}>
                  {modelEnforceError.message}
                  {modelEnforceError.target_model ? `（目标 ${modelEnforceError.target_model}/${modelEnforceError.target_thinking || "High"}，实际 ${modelEnforceError.actual_model || "-"}/${modelEnforceError.actual_thinking || "-"}）` : ""}
                </span>
                <button
                  type="button"
                  className="ui-refresh"
                  onClick={() => {
                    setModelEnforceError(null);
                    runAction("set_gemini_model", { model: geminiUi.recommended_model || modelSelectValue });
                  }}
                >
                  重试
                </button>
              </span>
            ) : null}
            {uiCarbonUnavailableNotice(geminiUi) ? (
              <span className="model-unavailable-notice" title={uiCarbonUnavailableNotice(geminiUi)}>
                {uiCarbonUnavailableNotice(geminiUi)}
              </span>
            ) : null}
            {!uiControlsAvailable ? (
              <span className="ui-unavailable">模型/思考：网页不可调</span>
            ) : (
              <>
                {geminiUi.controls?.model || geminiUi.model ? (
                  <span className="ui-field">
                    模型
                    <OverlaySelect
                      id="model"
                      ariaLabel="Gemini 模型"
                      value={modelSelectValue}
                      options={modelOptions.map((m) => ({ value: m, label: m }))}
                      onChange={(v) => runAction("set_gemini_model", { model: v })}
                      open={openDropdownId === "model"}
                      onOpenChange={handleDropdownOpenChange}
                    />
                  </span>
                ) : (
                  <span className="ui-unavailable">模型：网页不可调</span>
                )}
                {geminiUi.controls?.thinking || geminiUi.thinking ? (
                  <span className="ui-field">
                    思考
                    <OverlaySelect
                      id="thinking"
                      ariaLabel="Gemini 思考深度"
                      value={thinkingSelectValue}
                      options={thinkingOptions.map((t) => ({ value: t, label: thinkingLabel(t) }))}
                      onChange={(v) => runAction("set_gemini_thinking", { thinking: v })}
                      open={openDropdownId === "thinking"}
                      onOpenChange={handleDropdownOpenChange}
                    />
                  </span>
                ) : (
                  <span className="ui-unavailable">思考：网页不可调</span>
                )}
              </>
            )}
            <button
              type="button"
              className="ui-refresh"
              title="读取 Gemini 网页当前模型/思考选项"
              onClick={() => runAction("refresh_gemini_ui", { inspect: true })}
            >
              ↻ 刷新
            </button>
          </div>
          {effectiveCollabMode === "gemini_lead" && (
            <div
              className="r32-gemini-lead-panel"
              data-gemini-lead-panel="true"
              aria-label="Gemini 主导状态与本地指令确认"
            >
              <div className="r32-gemini-lead-head">
                <span className="r32-gemini-lead-boss" data-gemini-lead-boss="true">
                  BOSS · Gemini 主导
                </span>
                <span
                  className={`r32-gemini-lead-chip ${advisorLead?.hub_connected ? "is-ok" : "is-warn"}`}
                  data-gemini-lead-hub={advisorLead?.hub_connected ? "connected" : "offline"}
                >
                  Hub {advisorLead?.hub_connected ? "已连接" : "未连接"}
                </span>
                <span
                  className="r32-gemini-lead-chip"
                  data-gemini-lead-pending={String(geminiLeadPendingCount)}
                >
                  待本地确认 {geminiLeadPendingCount}
                </span>
                {(advisorLead?.kill_switch || loopState?.writes_paused) && (
                  <span className="r32-gemini-lead-chip is-danger">
                    Kill Switch 已激活
                  </span>
                )}
                {advisorLead?.exit_pending && (
                  <span className="r32-gemini-lead-chip is-warn">退出待同步</span>
                )}
                <span className="collab-bar-spacer" />
                <button
                  type="button"
                  className={`r24-btn r28-btn r32-compact-btn ${advisorLead?.full_auto_mode ? "r24-btn-danger" : ""}`}
                  data-gemini-lead-full-auto="true"
                  data-full-auto-enabled={advisorLead?.full_auto_mode ? "true" : "false"}
                  onClick={() =>
                    sendLoopCommand("set_full_auto_mode", {
                      enabled: !Boolean(advisorLead?.full_auto_mode),
                    })
                  }
                  title="默认需要人工确认放行；开启全自动模式后，在 Kill Switch 未激活时将免本地授权自动放行指令与回执回传"
                >
                  {advisorLead?.full_auto_mode ? "全自动（免授权）" : "人工确认（默认）"}
                </button>
                <button
                  type="button"
                  className="r24-btn r28-btn r32-compact-btn"
                  data-gemini-lead-refresh="true"
                  onClick={() => sendLoopCommand("get_advisor_lead")}
                  title="刷新 Gemini 主导状态与待确认指令"
                >
                  刷新
                </button>
              </div>
              {geminiLeadLatestReport && (
                <div className="r32-gemini-lead-report" data-gemini-lead-last-report="true">
                  <span>
                    最近汇报：{String(geminiLeadLatestReport.summary || geminiLeadLatestReport.status || "已更新")}
                    {geminiLeadLatestReport.code ? `（${geminiLeadLatestReport.code}）` : ""}
                  </span>
                  {geminiLeadLastReportPrompt && (
                    <button
                      type="button"
                      className="r24-btn r28-btn r32-compact-btn"
                      data-gemini-lead-send-report="true"
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        submitComposer(geminiLeadLastReportPrompt, "gemini");
                        setGeminiLeadLastReportPrompt("");
                      }}
                    >
                      发回 Gemini
                    </button>
                  )}
                </div>
              )}
              <div className="r32-gemini-lead-list">
                {geminiLeadVisibleDirectives.length === 0 ? (
                  <div className="r32-gemini-lead-empty">
                    暂无待确认指令。Gemini 提出指令后会在此显示，需你在本地确认或拒绝；远端/MCP 无法代替本地确认。
                  </div>
                ) : (
                  geminiLeadVisibleDirectives.slice(0, 8).map((d) => {
                    const did = String(d?.directiveId || "");
                    const st = String(d?.status || "");
                    const pendingLocal = st === "PENDING_LOCAL_CONFIRMATION";
                    const busy = Boolean(advisorDirectiveBusy) || !did;
                    return (
                      <div
                        key={did}
                        className={`r32-gemini-lead-item is-${st.toLowerCase()}`}
                        data-gemini-lead-directive={did}
                        data-directive-status={st}
                      >
                        <div className="r32-gemini-lead-item-head">
                          <span className="r32-gemini-lead-kind">
                            {String(d?.kind || "task_packet")} · {String(d?.permissionMode || "plan")}
                          </span>
                          <span className="r32-gemini-lead-status">{st}</span>
                          <span className="r32-gemini-lead-hops">
                            {Number(d?.hopCount || 0)}/{Number(d?.maxHops || 0)} 跳
                          </span>
                        </div>
                        <div className="r32-gemini-lead-objective">
                          {String(d?.objective || "（无目标）")}
                        </div>
                        {(d?.writeDomain || (Array.isArray(d?.allowedPaths) && d.allowedPaths.length > 0)) && (
                          <div className="r32-gemini-lead-scope">
                            写域：{String(d?.writeDomain || "未指定")}
                            {Array.isArray(d?.allowedPaths) && d.allowedPaths.length > 0
                              ? ` · 路径：${d.allowedPaths.slice(0, 4).join(", ")}`
                              : ""}
                          </div>
                        )}
                        {pendingLocal && (
                          <div className="r32-gemini-lead-actions">
                            <button
                              type="button"
                              className="r24-btn r28-btn r24-btn-primary r32-compact-btn"
                              data-gemini-lead-confirm="true"
                              disabled={busy}
                              onClick={() => {
                                if (!did || advisorDirectiveBusy) return;
                                setAdvisorDirectiveBusy(did);
                                sendLoopCommand("confirm_directive", { directive_id: did });
                              }}
                            >
                              本地确认放行
                            </button>
                            <button
                              type="button"
                              className="r24-btn r28-btn r32-compact-btn"
                              data-gemini-lead-reject="true"
                              disabled={busy}
                              onClick={() => {
                                if (!did || advisorDirectiveBusy) return;
                                setAdvisorDirectiveBusy(did);
                                sendLoopCommand("reject_directive", {
                                  directive_id: did,
                                  reason: "overlay_user_rejected",
                                });
                              }}
                            >
                              拒绝
                            </button>
                          </div>
                        )}
                        {st === "RELEASED" && (
                          <div className="r32-gemini-lead-wait">
                            已放行，等待中层管理子代理认领执行…
                          </div>
                        )}
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          )}
          <div
            className={`r32-main ${
              effectiveCollabMode === "deep"
                ? "is-deep"
                : effectiveCollabMode === "gemini_lead"
                  ? "is-gemini-lead"
                  : "is-daily"
            } ${
              r32LayoutMode === "deep_wide" ? "r32-wide" : "r32-narrow"
            } ${loopView === "chat" ? "r32-chat-view" : ""} ${loopDrawerOpen ? "has-workbench" : ""}`}
            data-r32-main="true"
          >
            {(desktopApprovals.length > 0 || desktopBindings.length > 0) && (
              <div
                className="r45-desktop-approval-banner"
                data-r45-desktop-approvals={String(desktopApprovals.length)}
                data-r45-desktop-bindings={String(desktopBindings.length)}
                style={{ margin: "8px 10px", padding: "8px 10px", border: "1px solid #d97706", borderRadius: "8px", background: "rgba(120,53,15,0.12)", fontSize: "12px" }}
              >
                {desktopApprovals.slice(0, 3).map((rawApproval) => {
                  const card = buildApprovalCard(rawApproval);
                  if (!card.approval_id) return null;
                  const busy = desktopApprovalBusy === card.approval_id;
                  return (
                    <div
                      key={card.approval_id}
                      className="r45-desktop-approval-card"
                      data-r45-approval-id={card.approval_id}
                      data-r45-op-tier={card.op_tier}
                      data-r45-approval-status={card.status}
                      style={{ marginBottom: "6px", paddingBottom: "6px", borderBottom: "1px dashed rgba(217,119,6,0.4)" }}
                    >
                      <div className="r45-desktop-approval-head">
                        <strong>桌面端待确认 · {card.op_type_label}</strong>
                        <span> · {card.op_tier_label} · {card.status_label}</span>
                      </div>
                      <div className="r45-desktop-approval-summary">{card.summary}</div>
                      {card.workspace_path ? (
                        <div className="r45-desktop-approval-path" style={{ opacity: 0.8 }}>{card.workspace_path}</div>
                      ) : null}
                      {card.diff_preview ? (
                        <pre className="r45-desktop-diff" style={{ maxHeight: "120px", overflow: "auto", whiteSpace: "pre-wrap" }}>{card.diff_preview}</pre>
                      ) : null}
                      {card.can_decide ? (
                        <div className="r45-desktop-approval-actions">
                          <button
                            type="button"
                            className="r24-btn r28-btn r24-btn-primary r32-compact-btn"
                            data-r45-approve={card.approval_id}
                            disabled={busy}
                            onClick={() => decideDesktopApproval(card.approval_id, "approve")}
                          >
                            批准并执行
                          </button>
                          <button
                            type="button"
                            className="r24-btn r28-btn r32-compact-btn"
                            data-r45-reject={card.approval_id}
                            disabled={busy}
                            onClick={() => decideDesktopApproval(card.approval_id, "reject")}
                          >
                            拒绝
                          </button>
                        </div>
                      ) : null}
                    </div>
                  );
                })}
                {desktopBindings
                  .filter((b) => b?.binding_state === "pending_handshake")
                  .slice(0, 2)
                  .map((binding) => {
                  const bid = String(binding?.binding_id || "");
                  if (!bid) return null;
                  const writer = String(binding?.active_writer || "none");
                  return (
                    <div
                      key={bid}
                      className="r45-desktop-binding-item"
                      data-r45-binding-id={bid}
                      data-r45-active-writer={writer}
                      style={{ display: "flex", gap: "6px", alignItems: "center" }}
                    >
                      <span>待握手绑定 {bid.slice(0, 12)}</span>
                      <button
                        type="button"
                        className="r24-btn r28-btn r32-compact-btn"
                        data-r45-handshake={bid}
                        disabled={desktopApprovalBusy === `bind:${bid}`}
                        onClick={() => desktopBindingWriterAction(bid, "handshake")}
                      >
                        完成握手
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
            <aside className="r32-workbench-pane">
          {loopDrawerOpen && uiRev === "legacy" && (
            <div className="loop-drawer" data-loop-drawer="true">
              <div className="loop-status-strip">
                <span className="loop-status-main">
                  {loopState?.loop_run_id || activeLoopId
                    ? `深度任务 ${loopIdShort}${loopProgressText ? ` · ${loopProgressText}` : ""}`
                    : "尚未启动深度任务"}
                </span>
                <span className="loop-status-meta">
                  进度 {loopAccepted}/{loopTotal || 0}
                  {loopBlocking.length ? ` · 阻塞 ${loopBlocking.length}` : ""}
                  {loopState?.writes_paused ? " · 急停已开启" : ""}
                  {loopM2.strategy.label ? ` · ${loopM2.strategy.label}` : ""}
                </span>
              </div>
              {loopShowPendingCta && (
                <div className="loop-pending-cta" data-loop-pending-cta="true">
                  <div className="loop-pending-title">
                    待确认操作
                    {loopBlocking[0]?.code ? ` · ${loopBlocking[0].code}` : ""}
                  </div>
                  <div className="loop-pending-hint">
                    {loopPlanReviewNeeded
                      ? planGateBlocked
                        ? "Plan Gate 返回 BLOCK：请修改路线图并重新保存、审阅。"
                        : planGatePassed
                        ? "Plan Gate 已通过：请点击「审批路线图」锁定方案。"
                        : planGateReviewState && planGateReviewState !== "PENDING_TRIGGER"
                        ? `Plan Gate 审阅中（${planGateReviewState}）：完成后点击「审批路线图」。`
                        : "路线图待审阅：先点「审方案」触发 Plan Gate，等待 PASS/WARN 后点「审批路线图」。"
                      : loopOrderPending
                      ? "当前工单待放行：点击「放行执行」后开始执行。"
                      : loopDiffPending
                      ? "当前改动待 Diff Gate：先点「审改动」，通过后点「验收通过」。"
                      : "当前阶段待人工确认：请选择「验收通过」或「打回修正」。"}
                    {connection !== "online" ? "（Daemon 离线/重连中，操作将在连接恢复后可用）" : ""}
                  </div>
                  <div className="loop-actions-row">
                    {loopPlanReviewNeeded && (
                      <button
                        type="button"
                        className={`loop-btn ${!planGatePassed ? "primary" : ""}`}
                        disabled={!loopHasActive}
                        title="让 Gemini 先审方案（Plan Gate）"
                        onClick={() => sendLoopCommand("review_plan")}
                      >
                        {planGateBlocked || (planGateReviewState && planGateReviewState !== "PENDING_TRIGGER")
                          ? "重新审方案"
                          : "审方案"}
                      </button>
                    )}
                    {loopPlanReviewNeeded && (
                      <button
                        type="button"
                        className={`loop-btn ${planGatePassed ? "primary" : ""}`}
                        disabled={!loopHasActive || !planGatePassed}
                        title={
                          planGateBlocked
                            ? "Plan Gate 结论为 BLOCK，请先修改路线图并重新审阅"
                            : !planGatePassed
                            ? "请先点击「审方案」并等待 Plan Gate 返回 PASS/WARN"
                            : "本地确认审批路线图"
                        }
                        onClick={() => sendLoopCommand("approve_roadmap", { user_confirmed: true })}
                      >
                        审批路线图
                      </button>
                    )}
                    {loopOrderPending && (
                      <button
                        type="button"
                        className="loop-btn primary"
                        disabled={
                          !loopHasActive ||
                          (loopM2.order_is_mode_b && !loopM2.strategy.mode_b_enabled)
                        }
                        title={
                          loopM2.order_is_mode_b && !loopM2.strategy.mode_b_enabled
                            ? loopM2.mode_b_disabled_reason || "Mode B 已关闭，请拆分为 Mode A"
                            : "本地确认并放行当前工单执行"
                        }
                        onClick={() => sendLoopCommand("confirm_order", { user_confirmed: true })}
                      >
                        放行执行
                      </button>
                    )}
                    {loopDiffPending && (
                      <button
                        type="button"
                        className="loop-btn primary"
                        disabled={!loopHasActive}
                        title="拉取完整改动并请求 Diff Gate"
                        onClick={() => sendLoopCommand("request_diff_gate")}
                      >
                        审改动
                      </button>
                    )}
                    {loopAcceptPending && (
                      <>
                        <button
                          type="button"
                          className="loop-btn primary"
                          disabled={!loopHasActive}
                          title="本地确认验收当前阶段"
                          onClick={() => sendLoopCommand("accept_phase", { user_confirmed: true })}
                        >
                          验收通过
                        </button>
                        <button
                          type="button"
                          className="loop-btn"
                          disabled={!loopHasActive}
                          title="本地确认打回当前阶段修正"
                          onClick={() => sendLoopCommand("reject_phase", { user_confirmed: true })}
                        >
                          打回修正
                        </button>
                      </>
                    )}
                  </div>
                  <div className="loop-pending-hint">
                    更多操作（封存、接续、回滚、路线图与阶段列表）可在面板内向下滚动查看。
                  </div>
                </div>
              )}
              {loopBlocking.length > 0 && (
                <div className="loop-blocking-list">
                  {loopBlocking.slice(0, 3).map((b, i) => (
                    <div className="loop-card-line" key={`${b?.code || "block"}-${i}`}>
                      阻塞：{b?.code}
                      {b?.message ? ` — ${b.message}` : ""}
                    </div>
                  ))}
                </div>
              )}
              {!loopM2.strategy.mode_b_enabled && (
                <div className="loop-card loop-mode-b-off" data-mode-b-disabled="true">
                  <div className="loop-card-line">
                    {loopM2.mode_b_disabled_reason || "Mode B 已关闭，请拆分为 Mode A"}
                  </div>
                </div>
              )}
              {loopM2.conflict_card.show && (
                <div className="loop-card loop-conflict-card" data-loop-conflict="true">
                  <div className="loop-card-title">
                    沙箱合并冲突（MERGE_CONFLICT）
                    {loopM2.conflict_card.shadow_id
                      ? ` · ${loopM2.conflict_card.shadow_id}`
                      : ""}
                  </div>
                  {loopM2.conflict_card.artifact_path && (
                    <div className="loop-card-line loop-mono">
                      冲突文件：{loopM2.conflict_card.artifact_path}
                    </div>
                  )}
                  {loopM2.conflict_card.conflicts.length > 0 ? (
                    loopM2.conflict_card.conflicts.slice(0, 5).map((c, i) => (
                      <div className="loop-card-line loop-mono" key={`${c.path || "c"}-${i}`}>
                        {c.path || "(unknown)"} — {c.reason}
                        {c.diff3_summary ? ` · ${c.diff3_summary}` : ""}
                      </div>
                    ))
                  ) : (
                    <div className="loop-card-line">
                      冲突批次已拒绝应用，主工作区保持零写入；可查看详情或放弃沙箱改动。
                    </div>
                  )}
                  <div className="loop-actions-row">
                    <button
                      type="button"
                      className="loop-btn"
                      onClick={() =>
                        sendLoopCommand("get_shadow_diff", {
                          shadow_id: loopM2.conflict_card.shadow_id,
                        })
                      }
                    >
                      查看详情
                    </button>
                    <button
                      type="button"
                      className="loop-btn danger"
                      disabled={!loopM2.conflict_card.can_discard}
                      onClick={() =>
                        sendLoopCommand("discard_shadow", {
                          shadow_id: loopM2.conflict_card.shadow_id,
                          user_confirmed: true,
                        })
                      }
                    >
                      放弃本次沙箱改动
                    </button>
                  </div>
                </div>
              )}
              {loopM2.escalation_card.show && (
                <div className="loop-card loop-escalation-card" data-loop-escalation="true">
                  <div className="loop-card-title">
                    升级恢复（ESCALATED）
                    {loopM2.escalation_card.bundle_id
                      ? ` · ${loopM2.escalation_card.bundle_id}`
                      : ""}
                  </div>
                  <div className="loop-card-line">
                    触发：{loopM2.escalation_card.trigger_reason || "-"} · 错误签名：{" "}
                    {loopM2.escalation_card.error_sig || "-"} · 同错连击{" "}
                    {loopM2.escalation_card.same_error_streak} · 升级次数{" "}
                    {loopM2.escalation_card.escalation_count}/
                    {loopM2.escalation_card.max_escalations_per_phase}
                    {loopM2.escalation_card.cap_reached ? " · 已达上限" : ""}
                  </div>
                  <div className="loop-card-line">
                    Gemini 建议：{loopM2.escalation_card.recommended_label}
                    {loopM2.escalation_card.suggested_next_mode
                      ? ` · 建议模式 ${loopM2.escalation_card.suggested_next_mode}`
                      : ""}
                  </div>
                  {loopM2.escalation_card.diagnosis_summary && (
                    <div className="loop-card-line">
                      诊断：{loopM2.escalation_card.diagnosis_summary}
                    </div>
                  )}
                  {loopM2.escalation_card.cap_reached && (
                    <div className="loop-card-line">
                      已达升级上限：仅允许回滚重规划或人工接管。
                    </div>
                  )}
                  <div className="loop-actions-row">
                    <button
                      type="button"
                      className="loop-btn primary"
                      disabled={
                        !loopM2.escalation_card.bundle_id ||
                        !loopM2.escalation_card.allowed_actions.includes(
                          loopM2.escalation_card.recommended_recovery
                        )
                      }
                      title={
                        loopM2.escalation_card.cap_reached &&
                        !loopM2.escalation_card.allowed_actions.includes(
                          loopM2.escalation_card.recommended_recovery
                        )
                          ? "已达升级上限，请回滚重规划或人工接管"
                          : "按 Gemini 建议生成修正工单（需本地二次确认）"
                      }
                      onClick={() =>
                        sendLoopCommand("recover_escalation", {
                          bundle_id: loopM2.escalation_card.bundle_id,
                          user_confirmed: true,
                          selected_action: loopM2.escalation_card.recommended_recovery,
                          reset_streak: Boolean(loopResetStreak),
                        })
                      }
                    >
                      按建议生成修正工单（需二次确认）
                    </button>
                    <button
                      type="button"
                      className={`loop-btn ${loopResetStreak ? "is-active" : ""}`}
                      aria-pressed={loopResetStreak}
                      onClick={() => setLoopResetStreak((v) => !v)}
                    >
                      重置连错计数{loopResetStreak ? "：开" : "：关"}
                    </button>
                    <button
                      type="button"
                      className="loop-btn danger"
                      disabled={!loopM2.escalation_card.bundle_id}
                      onClick={() =>
                        sendLoopCommand("recover_escalation", {
                          bundle_id: loopM2.escalation_card.bundle_id,
                          user_confirmed: true,
                          selected_action: "hand_off_to_user",
                        })
                      }
                    >
                      人工接管
                    </button>
                    <button
                      type="button"
                      className="loop-btn"
                      disabled={!loopM2.escalation_card.bundle_id}
                      onClick={() =>
                        sendLoopCommand("get_escalation_bundle", {
                          bundle_id: loopM2.escalation_card.bundle_id,
                        })
                      }
                    >
                      拉取诊断包
                    </button>
                  </div>
                </div>
              )}
              <div className="loop-card loop-m3-card" data-loop-m3="true">
                <div className="loop-actions-row">
                  <button
                    type="button"
                    className="loop-btn"
                    data-loop-policy-chip="true"
                    title={loopM3.policy_chip.confirm_text}
                    onClick={() => {
                      if (loopM3.policy_chip.is_auto) {
                        sendLoopCommand("set_policy", { mode: "manual", user_confirmed: false });
                        return;
                      }
                      setLoopPolicyConfirmPending(true);
                    }}
                  >
                    策略：{loopM3.policy_chip.label}
                  </button>
                  <button
                    type="button"
                    className="loop-btn"
                    disabled={!loopHasActive}
                    onClick={() => sendLoopCommand("get_policy")}
                  >
                    刷新策略
                  </button>
                  <button
                    type="button"
                    className="loop-btn"
                    disabled={!loopHasActive}
                    onClick={() => sendLoopCommand("get_metrics")}
                  >
                    刷新指标
                  </button>
                </div>
                {loopPolicyConfirmPending && (
                  <div className="loop-card-line" data-loop-policy-confirm="true">
                    {loopM3.policy_chip.confirm_text}
                    <div className="loop-actions-row">
                      <button
                        type="button"
                        className="loop-btn primary"
                        disabled={!loopHasActive}
                        onClick={() => {
                          sendLoopCommand("set_auto_policy", {
                            mode: "auto_low_risk_a",
                            user_confirmed: true,
                          });
                          setLoopPolicyConfirmPending(false);
                        }}
                      >
                        确认开启低风险半自动连跑（二次确认）
                      </button>
                      <button
                        type="button"
                        className="loop-btn"
                        onClick={() => setLoopPolicyConfirmPending(false)}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
                {loopM3.blind_review_badge.show && (
                  <div
                    className={`loop-card-line ${
                      loopM3.blind_review_badge.show_degraded_warning
                        ? "loop-blind-warning"
                        : ""
                    }`}
                    data-loop-blind-badge="true"
                  >
                    盲审：{loopM3.blind_review_badge.label}
                    {loopM3.blind_review_badge.task_id
                      ? ` · 任务 ${loopM3.blind_review_badge.task_id}`
                      : ""}
                    {loopM3.blind_review_badge.warning
                      ? ` · ${loopM3.blind_review_badge.warning}`
                      : ""}
                  </div>
                )}
                <div className="loop-card-line" data-loop-metrics-summary="true">
                  {loopM3.metrics_summary.text}
                </div>
                <div className="loop-actions-row">
                  <select
                    className="loop-input"
                    aria-label="事件类型筛选"
                    value={loopEventFilter.event_type}
                    onChange={(e) =>
                      setLoopEventFilter((prev) => ({ ...prev, event_type: e.target.value }))
                    }
                  >
                    {LOOP_EVENT_FILTER_TYPES.map((t) => (
                      <option key={t || "all"} value={t}>
                        {t || "全部事件"}
                      </option>
                    ))}
                  </select>
                  <input
                    className="loop-input"
                    placeholder="actor"
                    value={loopEventFilter.actor}
                    onChange={(e) =>
                      setLoopEventFilter((prev) => ({ ...prev, actor: e.target.value }))
                    }
                  />
                  <input
                    className="loop-input"
                    placeholder="phase_id"
                    value={loopEventFilter.phase_id}
                    onChange={(e) =>
                      setLoopEventFilter((prev) => ({ ...prev, phase_id: e.target.value }))
                    }
                  />
                  <button
                    type="button"
                    className="loop-btn"
                    disabled={!loopHasActive}
                    onClick={() => sendLoopCommand("get_events", loopEventFilter)}
                  >
                    刷新时间线
                  </button>
                </div>
                <div className="loop-card-line loop-mono" data-loop-timeline-query="true">
                  时间线查询：{loopTimelineQueryInfo.query || "(无筛选)"} · 共{" "}
                  {loopM3.timeline_count} 条
                </div>
                {loopM3.timeline_events.slice(0, 5).map((ev, idx) => (
                  <div
                    className="loop-card-line loop-mono"
                    key={`${ev?.event_id || idx}-${ev?.event_type || "ev"}`}
                  >
                    #{ev?.event_id || "-"} {ev?.event_type || "event"} ·{" "}
                    {ev?.actor || "-"}
                    {ev?.phase_id ? ` · ${ev.phase_id}` : ""}
                    {ev?.created_at ? ` · ${ev.created_at}` : ""}
                  </div>
                ))}
                <div className="loop-actions-row">
                  <input
                    className="loop-input"
                    placeholder="独立盲审会话 ID（可选）"
                    value={loopBlindReviewSession}
                    onChange={(e) => setLoopBlindReviewSession(e.target.value)}
                  />
                  <button
                    type="button"
                    className="loop-btn"
                    disabled={!loopHasActive}
                    onClick={() => {
                      const blindSid = loopBlindReviewSession.trim();
                      sendLoopCommand(
                        "trigger_blind_review",
                        blindSid ? { blind_review_session_id: blindSid } : {}
                      );
                    }}
                  >
                    发起独立盲审
                  </button>
                  <button
                    type="button"
                    className="loop-btn"
                    disabled={!loopHasActive}
                    onClick={() => sendLoopCommand("gc_preview", { dry_run: true })}
                  >
                    GC 预览
                  </button>
                </div>
                {loopM3.gc_modal.show && (
                  <div className="loop-gc-modal" data-loop-gc-modal="true">
                    <div className="loop-card-title">{loopM3.gc_modal.label}</div>
                    <div className="loop-card-line">
                      候选 {loopM3.gc_modal.candidate_count} · 已保护跳过{" "}
                      {loopM3.gc_modal.skipped_protected_count} · 删除{" "}
                      {loopM3.gc_modal.deleted_count} · 释放{" "}
                      {loopM3.gc_modal.reclaimed_bytes} 字节
                    </div>
                    {loopM3.gc_modal.candidates.slice(0, 5).map((c, i) => (
                      <div className="loop-card-line loop-mono" key={`${c?.path || c?.shadow_id || "gc"}-${i}`}>
                        {c?.path || c?.shadow_id || JSON.stringify(c)}
                      </div>
                    ))}
                    {loopM3.gc_modal.errors.length > 0 && (
                      <div className="loop-card-line">
                        错误：{loopM3.gc_modal.errors.slice(0, 3).join("；")}
                      </div>
                    )}
                    <div className="loop-card-line">{loopM3.gc_modal.confirm_text}</div>
                    <div className="loop-actions-row">
                      <button
                        type="button"
                        className="loop-btn danger"
                        disabled={
                          !loopM3.gc_modal.can_execute ||
                          loopM3.gc_modal.candidate_count === 0
                        }
                        onClick={() =>
                          sendLoopCommand("run_gc", {
                            dry_run: false,
                            user_confirmed: true,
                          })
                        }
                      >
                        {loopM3.gc_modal.confirm_label}
                      </button>
                      <button
                        type="button"
                        className="loop-btn"
                        onClick={() => setLoopGCPreview(null)}
                      >
                        关闭
                      </button>
                    </div>
                  </div>
                )}
              </div>
              <div className="loop-actions-row">
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="让 Gemini 先审方案（Plan Gate）"
                  onClick={() => sendLoopCommand("review_plan")}
                >
                  审方案
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="拉取完整改动并请求 Diff Gate"
                  onClick={() => sendLoopCommand("request_diff_gate")}
                >
                  审改动
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="封存当前状态为交接快照"
                  onClick={() => sendLoopCommand("snapshot", { trigger_reason: "manual" })}
                >
                  封存
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  title="接续已有深度任务"
                  onClick={() => {
                    const id = (loopResumeInput || activeLoopId || loopState?.loop_run_id || "").trim();
                    if (!id) {
                      showToast("请输入要接续的 Loop ID");
                      return;
                    }
                    sendLoopCommand("resume_loop", { loop_run_id: id });
                  }}
                >
                  接续
                </button>
              </div>
              <div className="loop-actions-row">
                <button
                  type="button"
                  className="loop-btn primary"
                  disabled={!loopHasActive}
                  title="本地确认审批路线图"
                  onClick={() => sendLoopCommand("approve_roadmap", { user_confirmed: true })}
                >
                  审批路线图
                </button>
                <button
                  type="button"
                  className="loop-btn primary"
                  disabled={
                    !loopHasActive ||
                    (loopM2.order_is_mode_b && !loopM2.strategy.mode_b_enabled)
                  }
                  title={
                    loopM2.order_is_mode_b && !loopM2.strategy.mode_b_enabled
                      ? loopM2.mode_b_disabled_reason || "Mode B 已关闭，请拆分为 Mode A"
                      : "本地确认并放行当前工单执行"
                  }
                  onClick={() => sendLoopCommand("confirm_order", { user_confirmed: true })}
                >
                  放行执行
                </button>
                <button
                  type="button"
                  className="loop-btn primary"
                  disabled={!loopHasActive}
                  title="本地确认验收当前阶段"
                  onClick={() => sendLoopCommand("accept_phase", { user_confirmed: true })}
                >
                  验收通过
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="本地确认打回当前阶段修正"
                  onClick={() => sendLoopCommand("reject_phase", { user_confirmed: true })}
                >
                  打回修正
                </button>
                <button
                  type="button"
                  className="loop-btn danger"
                  disabled={!loopHasActive}
                  title="本地确认中止并回滚当前阶段"
                  onClick={() => sendLoopCommand("rollback_phase", { user_confirmed: true })}
                >
                  中止并回滚
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="本地确认后刷新 L3 测试基线"
                  onClick={() => sendLoopCommand("refresh_baseline", { user_confirmed: true })}
                >
                  刷新基线
                </button>
                <button
                  type="button"
                  className="loop-btn"
                  disabled={!loopHasActive}
                  title="探测本机 Tier 1 执行器能力（只读）"
                  onClick={() => sendLoopCommand("probe_tier1")}
                >
                  Tier1 探测
                </button>
              </div>
              {!loopHasActive && deepLoopEnabled && (
                <div className="loop-start-row">
                  <input
                    type="text"
                    className="loop-input"
                    placeholder="输入深度合作总目标（启动路线图状态机）"
                    value={loopGoalInput}
                    onChange={(e) => setLoopGoalInput(e.target.value)}
                  />
                  <button
                    type="button"
                    className="loop-btn primary"
                    disabled={!loopGoalInput.trim()}
                    onClick={() => {
                      const goal = loopGoalInput.trim();
                      if (!goal) return;
                      sendLoopCommand("start_loop", { root_goal: goal });
                      setLoopGoalInput("");
                    }}
                  >
                    启动深度合作
                  </button>
                </div>
              )}
              <div className="loop-tabs" role="tablist" aria-label="深度合作视图">
                <button
                  type="button"
                  role="tab"
                  className={`loop-tab ${loopTab === "roadmap" ? "is-active" : ""}`}
                  aria-selected={loopTab === "roadmap"}
                  onClick={() => setLoopTab("roadmap")}
                >
                  路线图
                </button>
                <button
                  type="button"
                  role="tab"
                  className={`loop-tab ${loopTab === "report" ? "is-active" : ""}`}
                  aria-selected={loopTab === "report"}
                  onClick={() => setLoopTab("report")}
                >
                  当前工单报告
                </button>
                <button
                  type="button"
                  role="tab"
                  className={`loop-tab ${loopTab === "snapshots" ? "is-active" : ""}`}
                  aria-selected={loopTab === "snapshots"}
                  onClick={() => setLoopTab("snapshots")}
                >
                  封存时间线
                </button>
              </div>
              {loopTab === "roadmap" && (
                <div className="loop-panel-body">
                  {!loopState?.roadmap ? (
                    <div className="session-drawer-empty">
                      尚无路线图。深度模式下由 Gemini 保存路线图后在此审批放行。
                    </div>
                  ) : (
                    <>
                      <div className="loop-card">
                        <div className="loop-card-title">
                          路线图 {loopState.roadmap.roadmap_id || ""} · v{loopState.roadmap.version || 1} ·{" "}
                          {loopState.roadmap.status || "DRAFT"}
                        </div>
                        <div className="loop-card-line">
                          目标：{loopState.roadmap.root_goal || loopState.loop?.root_goal || "-"}
                        </div>
                        <div className="loop-card-line">
                          本地审批：{loopState.roadmap.approved_by_user ? "已放行" : "待审批"}
                          {loopState.plan_gate_task
                            ? ` · Plan Gate: ${
                                loopState.plan_gate_task.verdict ||
                                loopState.plan_gate_task.review_state ||
                                "PENDING"
                              }`
                            : ""}
                        </div>
                        {loopState.roadmap.notes && (
                          <div className="loop-card-line">备注：{loopState.roadmap.notes}</div>
                        )}
                        <div className="loop-actions-row">
                          <button
                            type="button"
                            className="loop-btn primary"
                            disabled={
                              Boolean(loopState.roadmap.approved_by_user) ||
                              loopState.plan_gate_task?.verdict === "BLOCK"
                            }
                            title="用户本地确认审批路线图"
                            onClick={() => sendLoopCommand("approve_roadmap", { user_confirmed: true })}
                          >
                            审批路线图
                          </button>
                        </div>
                      </div>
                      {loopPhases.map((p) => {
                        const pst = String(p?.state || "PLANNED").toUpperCase();
                        const order = p?.latest_order || null;
                        const rep = p?.latest_report || null;
                        const isCurrent = p?.phase_id === loopState.current_phase_id;
                        return (
                          <div
                            className={`loop-phase ${isCurrent ? "is-current" : ""}`}
                            key={p?.phase_id || p?.phase_seq}
                          >
                            <div className="loop-phase-head">
                              <span>
                                阶段 {p?.phase_seq} · {p?.title || p?.phase_id}
                              </span>
                              <span className={`loop-state-pill state-${pst.toLowerCase()}`}>{pst}</span>
                            </div>
                            {p?.objective && <div className="loop-card-line">{p.objective}</div>}
                            <div className="loop-card-line loop-mono">
                              范围：{(p?.allowed_files || []).join(", ") || "-"}
                              {order?.order_id ? ` · 工单：${order.order_id}` : ""}
                              {rep?.status ? ` · 最近报告：${rep.status}` : ""}
                            </div>
                            {(pst === "ORDER_PENDING_CONFIRM" || pst === "ORDER_STAGED") && (
                              <div className="loop-actions-row">
                                <button
                                  type="button"
                                  className="loop-btn primary"
                                  disabled={
                                    !loopM2.strategy.mode_b_enabled &&
                                    String(order?.mode || "").toUpperCase() === "B"
                                  }
                                  title={
                                    !loopM2.strategy.mode_b_enabled &&
                                    String(order?.mode || "").toUpperCase() === "B"
                                      ? loopM2.mode_b_disabled_reason || "Mode B 已关闭，请拆分为 Mode A"
                                      : "本地确认后放行该工单执行"
                                  }
                                  onClick={() =>
                                    sendLoopCommand("confirm_order", {
                                      phase_id: p?.phase_id,
                                      order_id: order?.order_id,
                                      user_confirmed: true,
                                    })
                                  }
                                >
                                  放行执行
                                </button>
                                <button
                                  type="button"
                                  className="loop-btn danger"
                                  title="取消该阶段"
                                  onClick={() =>
                                    sendLoopCommand("cancel_phase", { phase_id: p?.phase_id })
                                  }
                                >
                                  取消阶段
                                </button>
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </>
                  )}
                </div>
              )}
              {loopTab === "report" && (
                <div className="loop-panel-body">
                  {!loopCurrentPhase ? (
                    <div className="session-drawer-empty">暂无当前阶段。</div>
                  ) : (
                    <div className="loop-card">
                      <div className="loop-card-title">
                        当前阶段 P{loopCurrentPhase.phase_seq} ·{" "}
                        {loopCurrentPhase.title || loopCurrentPhase.phase_id} ·{" "}
                        {String(loopCurrentPhase.state || "PLANNED").toUpperCase()}
                      </div>
                      {loopCurrentPhase.latest_order && (
                        <div className="loop-order-box">
                          <div className="loop-card-line">
                            工单：{loopCurrentPhase.latest_order.order_id || "-"} ·{" "}
                            {String(loopCurrentPhase.latest_order.status || "STAGED").toUpperCase()}
                            {loopCurrentPhase.latest_order.confirmed_by_user
                              ? " · 已本地确认"
                              : " · 待本地确认"}
                          </div>
                          {loopCurrentPhase.latest_order.summary && (
                            <div className="loop-card-line">
                              {loopCurrentPhase.latest_order.summary}
                            </div>
                          )}
                          {loopCurrentPhase.latest_order.notes_for_executor && (
                            <div className="loop-card-line">
                              执行说明：{loopCurrentPhase.latest_order.notes_for_executor}
                            </div>
                          )}
                          {Array.isArray(loopCurrentPhase.latest_order.verify_cmds) &&
                            loopCurrentPhase.latest_order.verify_cmds.length > 0 && (
                              <div className="loop-card-line loop-mono">
                                验证：
                                {loopCurrentPhase.latest_order.verify_cmds
                                  .map((c) => (typeof c === "string" ? c : JSON.stringify(c)))
                                  .join(" | ")}
                              </div>
                            )}
                        </div>
                      )}
                      {loopCurrentPhase.latest_report ? (
                        <div className="loop-report-box">
                          <div className="loop-card-line">
                            报告：{loopCurrentPhase.latest_report.report_id || "-"} · 状态{" "}
                            {loopCurrentPhase.latest_report.status || "-"} · 尝试 #
                            {loopCurrentPhase.latest_report.attempt_no || 1}
                            {loopCurrentPhase.latest_report.verify_exit_code != null
                              ? ` · exit ${loopCurrentPhase.latest_report.verify_exit_code}`
                              : ""}
                          </div>
                          {(loopCurrentPhase.latest_report.l3_status ||
                            loopCurrentPhase.latest_report.l3_counts ||
                            loopCurrentPhase.latest_report.l3_passed != null) && (
                            <div
                              className={`loop-l3-row tone-${loopM2.l3.tone}`}
                              data-l3-tone={loopM2.l3.tone}
                              data-l3-status={loopM2.l3.status}
                            >
                              <span className="loop-l3-dot" aria-hidden="true" />
                              <span>
                                L3：{String(loopM2.l3.status || "none").toUpperCase()} ·{" "}
                                {loopM2.l3.text}
                              </span>
                            </div>
                          )}
                          {loopCurrentPhase.latest_report.failure_reason && (
                            <div className="loop-card-line">
                              失败原因：{loopCurrentPhase.latest_report.failure_reason}
                            </div>
                          )}
                          {loopCurrentPhase.latest_report.suggested_next && (
                            <div className="loop-card-line">
                              建议下一步：{loopCurrentPhase.latest_report.suggested_next}
                            </div>
                          )}
                          {Array.isArray(loopCurrentPhase.latest_report.changed_files) &&
                            loopCurrentPhase.latest_report.changed_files.length > 0 && (
                              <div className="loop-card-line loop-mono">
                                改动文件：
                                {loopCurrentPhase.latest_report.changed_files
                                  .map((f) =>
                                    f?.path
                                      ? `${f.path}${
                                          f.added_lines != null
                                            ? ` (+${f.added_lines}/-${f.deleted_lines ?? 0})`
                                            : ""
                                        }`
                                      : ""
                                  )
                                  .filter(Boolean)
                                  .join(", ")}
                              </div>
                            )}
                          {loopCurrentPhase.latest_report.log_excerpt_redacted && (
                            <pre className="loop-pre">
                              {loopCurrentPhase.latest_report.log_excerpt_redacted}
                            </pre>
                          )}
                          {loopCurrentPhase.latest_report.diff_excerpt_redacted && (
                            <pre className="loop-pre">
                              {loopCurrentPhase.latest_report.diff_excerpt_redacted}
                            </pre>
                          )}
                        </div>
                      ) : (
                        <div className="session-drawer-empty">当前阶段尚无执行报告。</div>
                      )}
                      {loopM2.shadow && (
                        <div
                          className="loop-card loop-shadow-card"
                          data-shadow-status={loopM2.shadow_status}
                        >
                          <div className="loop-card-title">
                            沙箱影子副本 · {loopM2.shadow.shadow_id || loopM2.shadow_id || "-"} ·{" "}
                            {String(loopM2.shadow_status || "unknown").toUpperCase()}
                          </div>
                          <div className="loop-card-line loop-mono">
                            基线：{
                              loopM2.shadow.base_snapshot_hash ||
                              loopState?.baseline_snapshot_hash ||
                              "-"
                            }
                            {loopM2.shadow.file_count != null
                              ? ` · 文件 ${loopM2.shadow.file_count}`
                              : ""}
                            {loopM2.shadow.total_bytes != null
                              ? ` · ${loopM2.shadow.total_bytes} B`
                              : ""}
                          </div>
                          {!loopM2.strategy.mode_b_enabled && (
                            <div className="loop-card-line">
                              {loopM2.mode_b_disabled_reason || "Mode B 已关闭，请拆分为 Mode A"}
                            </div>
                          )}
                          {loopM2.shadow_status === "apply_ready" && (
                            <div className="loop-actions-row">
                              <button
                                type="button"
                                className="loop-btn primary"
                                disabled={!loopM2.can_apply_shadow}
                                title={
                                  !loopM2.strategy.mode_b_enabled
                                    ? loopM2.mode_b_disabled_reason ||
                                      "Mode B 已关闭，请拆分为 Mode A"
                                    : !loopM2.can_apply_shadow
                                    ? "当前不满足沙箱应用条件"
                                    : "本地确认后应用沙箱改动到主工作区"
                                }
                                onClick={() =>
                                  sendLoopCommand("apply_shadow", {
                                    shadow_id: loopM2.shadow_id,
                                    user_confirmed: true,
                                  })
                                }
                              >
                                放行沙箱改动（本地确认）
                              </button>
                              <button
                                type="button"
                                className="loop-btn danger"
                                onClick={() =>
                                  sendLoopCommand("discard_shadow", {
                                    shadow_id: loopM2.shadow_id,
                                    user_confirmed: true,
                                  })
                                }
                              >
                                放弃本次沙箱改动
                              </button>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
              {loopTab === "snapshots" && (
                <div className="loop-panel-body">
                  <div className="loop-card">
                    <div className="loop-card-title">最新封存快照</div>
                    {loopState?.latest_snapshot ? (
                      <>
                        <div className="loop-card-line loop-mono">
                          {loopState.latest_snapshot.snapshot_id || "-"} ·{" "}
                          {loopState.latest_snapshot.trigger_reason || "manual"}
                        </div>
                        <div className="loop-card-line">
                          哈希：
                          {String(loopState.latest_snapshot.base_snapshot_hash || "").slice(0, 24) ||
                            "-"}{" "}
                          · {loopState.latest_snapshot.created_at || ""}
                        </div>
                      </>
                    ) : (
                      <div className="session-drawer-empty">
                        尚未封存。阶段完成后可点击「封存」生成交接快照。
                      </div>
                    )}
                    <div className="loop-start-row">
                      <input
                        type="text"
                        className="loop-input"
                        placeholder="Loop ID（新窗口接续时填写）"
                        value={loopResumeInput}
                        onChange={(e) => setLoopResumeInput(e.target.value)}
                      />
                      <button
                        type="button"
                        className="loop-btn"
                        disabled={!deepLoopEnabled}
                        onClick={() => {
                          const id = (
                            loopResumeInput ||
                            activeLoopId ||
                            loopState?.loop_run_id ||
                            ""
                          ).trim();
                          if (!id) {
                            showToast("请输入 Loop ID");
                            return;
                          }
                          sendLoopCommand("resume_loop", { loop_run_id: id });
                        }}
                      >
                        接续
                      </button>
                    </div>
                  </div>
                  <div className="loop-card">
                    <div className="loop-card-title">
                      事件时间线（最近{" "}
                      {Array.isArray(loopState?.events) ? loopState.events.length : 0} 条）
                    </div>
                    {(Array.isArray(loopState?.events) ? loopState.events.slice().reverse() : []).map(
                      (ev, idx) => {
                        const evPayload =
                          ev?.payload && typeof ev.payload === "object" ? ev.payload : {};
                        const evText =
                          evPayload.summary ||
                          evPayload.message ||
                          evPayload.reason ||
                          evPayload.root_goal ||
                          evPayload.error_code ||
                          "";
                        return (
                          <div className="loop-event" key={`${ev?.event_id ?? idx}`}>
                            <span className="loop-event-type">
                              {ev?.event_type || ev?.type || "event"}
                            </span>
                            <span className="loop-event-meta">{ev?.created_at || ""}</span>
                            {ev?.to_state && (
                              <span className="loop-event-meta"> → {ev.to_state}</span>
                            )}
                            {evText && <div className="loop-event-summary">{String(evText)}</div>}
                          </div>
                        );
                      }
                    )}
                    {(!loopState?.events || loopState.events.length === 0) && (
                      <div className="session-drawer-empty">暂无事件。</div>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
          {loopDrawerOpen && uiRev !== "legacy" && (
            <div className="loop-drawer r24-drawer" data-loop-drawer="true" data-loop-rev="r24" data-r28-panel-v2="true">
              <div className="r28-drawer-toolbar r32-drawer-toolbar" data-r28-drawer-toolbar="true">
                <span className="r28-drawer-title">深度合作工作台</span>
                <div className="r28-action-row">
                  <button
                    type="button"
                    className="r24-btn r28-btn r32-compact-btn"
                    data-r28-maximize-toggle="true"
                    aria-pressed={panelMaximized ? "true" : "false"}
                    title="切换放大 / 独立视图（可拖拽调整大小）"
                    onClick={() => setPanelMaximized((v) => !v)}
                  >
                    {panelMaximized ? "还原" : "放大"}
                  </button>
                  <button
                    type="button"
                    className="r24-btn r28-btn r32-compact-btn"
                    data-r32-collapse-workbench="true"
                    title="收起深度工作台"
                    onClick={() => setLoopDrawerOpen(false)}
                  >
                    收起
                  </button>
                </div>
              </div>
              <LoopR24StatusBar
                loopState={loopState}
                connectionInfo={connectionInfo}
                progressText={loopProgressText}
                loopIdShort={loopIdShort}
                pending={
                  loopPendingConfirm ||
                  Boolean(r24Action && r24Action.requiresModal && r24Action.kind !== "wait")
                }
                roadmapView={loopView === "roadmap"}
                onOpenRoadmap={() => {
                  setLoopView("roadmap");
                  sendLoopCommand("get_state");
                }}
                onBackFromRoadmap={() => setLoopView("main")}
                onOpenAdvanced={openR24Advanced}
                busy={Boolean(loopState?.executor_busy)}
              />
              <div className="r28-view-tabs r32-tabs" data-r28-view-tabs="true" role="tablist" aria-label="深度工作台视图">
                <button
                  type="button"
                  role="tab"
                  aria-selected={loopView === "main"}
                  className={`r24-btn r28-btn ${loopView === "main" ? "is-active" : ""}`}
                  data-r28-view-tab="main"
                  data-r32-tab="main"
                  onClick={() => setLoopView("main")}
                >
                  工作台
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={loopView === "chat"}
                  className={`r24-btn r28-btn ${loopView === "chat" ? "is-active" : ""}`}
                  data-r28-view-tab="chat"
                  data-r32-tab="chat"
                  onClick={() => {
                    setLoopView("chat");
                    setLoopDrawerOpen(true);
                  }}
                >
                  对话{orderedMessages.length ? ` (${orderedMessages.length})` : ""}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={loopView === "roadmap"}
                  className={`r24-btn r28-btn ${loopView === "roadmap" ? "is-active" : ""}`}
                  data-r28-view-tab="roadmap"
                  data-r32-tab="roadmap"
                  disabled={!loopState?.roadmap}
                  onClick={() => {
                    setLoopView("roadmap");
                    if (loopHasActive) sendLoopCommand("get_state");
                  }}
                >
                  路线图
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={loopView === "plan_graph"}
                  className={`r24-btn r28-btn ${loopView === "plan_graph" ? "is-active" : ""}`}
                  data-r28-view-tab="plan_graph"
                  data-r29-open-graph="true"
                  data-r29-open-graph-tab="true"
                  data-r32-tab="plan_graph"
                  onClick={openPlanGraph}
                >
                  2D 图
                </button>
                <span className="collab-bar-spacer" />
                {r30Enabled && loopHasActive ? (
                  <button
                    type="button"
                    className="r24-btn r28-btn r32-compact-btn r32-critic-btn"
                    data-r32-critic-trigger="true"
                    title="挑毛病：隔离上下文审查方案（不会自动修改计划）"
                    onClick={() => sendLoopScopedCommand("plan_review_run", { reviewer_kind: "subagent_hub" })}
                  >
                    挑毛病
                  </button>
                ) : null}
              </div>
              <LoopR28FeedbackBar
                feedback={loopFeedback}
                history={loopActionHistory}
                pendingCount={loopPendingActions.length}
                pendingActions={loopPendingActions}
                onRetry={retryLastLoopAction}
                onDismiss={dismissLoopFeedback}
                onRefresh={refreshLoopState}
              />
              {pendingAggregate.count > 0 ? (
                <PendingActionBanner
                  pending={pendingAggregate}
                  busy={loopPendingActions.length > 0 || workspaceBusy}
                  onAction={handlePendingAction}
                />
              ) : null}
              {loopView === "chat" ? (
                <div className="r32-chat-tab-hint" data-r32-chat-tab-hint="true">
                  <div className="r24-section-title">对话与插话</div>
                  <div className="r24-section-sub">
                    对话显示在右侧/下方；可直接输入插话，不会打断当前生成，也不会伪造用户确认。
                  </div>
                </div>
              ) : loopView === "plan_graph" ? (
                <LoopR29PlanGraphPanel
                  loopState={loopState}
                  planGraph={loopPlanGraph}
                  pending={loopPendingActions.length > 0 || Boolean(loopState?.executor_busy)}
                  onCommand={sendLoopScopedCommand}
                  onClose={() => setLoopView("main")}
                />
              ) : loopView === "roadmap" ? (
                <LoopR24RoadmapView
                  loopState={loopState}
                  nodes={r24Nodes}
                  expandedId={roadmapExpandedId}
                  onToggleExpand={(pid) =>
                    setRoadmapExpandedId((cur) => (cur === pid ? null : pid))
                  }
                  onBack={() => setLoopView("main")}
                  progress={loopProgressText}
                />
              ) : (
                <>
                  {loopHasActive && loopDecisionsEnabled && loopDecisionPoints.length > 0 ? (
                    <LoopDecisionCard
                      decisions={loopDecisionPoints}
                      pendingCount={loopPendingDecisionCount}
                      enabled={loopDecisionsEnabled}
                      busy={loopPendingActions.length > 0}
                      onResolve={(decisionId, optionId, rationale, decision) =>
                        sendLoopScopedCommand("resolve_decision_point", {
                          decision_id: decisionId,
                          option_id: optionId,
                          rationale: rationale || "",
                          user_confirmed: true,
                          roadmap_version: decision?.roadmap_version,
                        })
                      }
                      onAutoRecommend={(decisionId) =>
                        sendLoopScopedCommand("authorize_decision_auto_recommended", {
                          decision_id: decisionId,
                          user_confirmed: true,
                        })
                      }
                    />
                  ) : null}
                  <LoopR24PrimaryCard
                    action={r24Action}
                    goalInput={loopGoalInput}
                    onGoalInputChange={setLoopGoalInput}
                    onAction={handleR24PrimaryAction}
                    onOpenAdvanced={openR24Advanced}
                    busy={Boolean(loopState?.executor_busy)}
                    connectionOnline={r24Connected}
                    suggestedGoal={latestUserGoal}
                    onUseSuggestedGoal={(g) => setLoopGoalInput(g)}
                  />
                  {loopHasActive && (r27Active || r32R27Expanded) ? (
                    <LoopR27AutonomyPanel
                      loopState={loopState}
                      pending={loopPendingActions.length > 0}
                      onCommand={sendLoopScopedCommand}
                    />
                  ) : null}
                  {loopHasActive && r30Enabled && r30HasActivity ? (
                    <LoopR30PlanReviewSection
                      loopState={loopState}
                      planReview={loopPlanReview}
                      pending={loopPendingActions.length > 0}
                      onCommand={sendLoopScopedCommand}
                    />
                  ) : null}
                  <LoopR24Advanced
                    open={r24AdvancedOpen}
                    onToggle={(next) => {
                      setR24AdvancedOpen(next);
                      if (next) {
                        sendLoopCommand("get_state");
                        if (loopHasActive) {
                          sendLoopCommand("get_policy");
                          sendLoopCommand("get_metrics");
                          sendLoopCommand("get_events", loopEventFilter);
                        }
                        setLoopWorkspaceListLoading(true);
                        runAction("list_workspaces");
                        if (workspaceView.allowed) {
                          setLoopMemoryLoading(true);
                          runAction("project_memory_op", { op: "list" });
                        }
                      }
                    }}
                    hint="策略、时间线、恢复、封存与旧版界面"
                  >
                    <div className="r24-advanced-tools">
                      {loopHasActive && !r27Active && !r32R27Expanded ? (
                        <div className="r32-fold-row" data-r32-r27-trigger="true">
                          <span>{r27FeatureDisabled ? "无人值守（R27）：已在配置中禁用" : "无人值守（R27）：未开启"}</span>
                          <button
                            type="button"
                            className="r24-btn r28-btn r32-compact-btn"
                            onClick={() => setR32R27Expanded(true)}
                          >
                            {r27FeatureDisabled ? "查看状态" : "配置无人值守"}
                          </button>
                        </div>
                      ) : null}
                      <div className="r24-advanced-grid">
                        <button type="button" className="r24-btn" onClick={() => sendLoopCommand("get_state")}>刷新状态</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("get_policy")}>刷新策略</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("get_metrics")}>刷新指标</button>
                        <button type="button" className="r24-btn" onClick={() => sendLoopCommand("probe_tier1")}>探测 Gemini</button>
                        <button type="button" className="r24-btn" data-r29-open-graph-advanced="true" onClick={openPlanGraph}>打开 2D 计划图</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopScopedCommand("plan_review_status")}>刷新挑毛病审查</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopScopedCommand("autonomy_status")}>刷新无人值守</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("snapshot", { trigger_reason: "manual" })}>封存快照</button>
                        <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("refresh_baseline", { user_confirmed: true })}>刷新基线</button>
                      </div>
                      <div className="r24-tool-card loop-m3-card" data-loop-m3="true">
                        <div className="r24-advanced-grid">
                          <button
                            type="button"
                            className="r24-btn"
                            data-loop-policy-chip="true"
                            title={loopM3.policy_chip.confirm_text}
                            onClick={() => {
                              if (loopM3.policy_chip.is_auto) {
                                sendLoopCommand("set_policy", { mode: "manual", user_confirmed: false });
                                return;
                              }
                              setLoopPolicyConfirmPending(true);
                            }}
                          >
                            策略：{loopM3.policy_chip.label}
                          </button>
                          <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("trigger_blind_review", loopBlindReviewSession.trim() ? { blind_review_session_id: loopBlindReviewSession.trim() } : {})}>发起独立盲审</button>
                          <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("gc_preview", { dry_run: true })}>GC 预览</button>
                        </div>
                        {loopPolicyConfirmPending && (
                          <div className="r24-inline-note" data-loop-policy-confirm="true">
                            {loopM3.policy_chip.confirm_text}
                            <div className="r24-advanced-grid">
                              <button
                                type="button"
                                className="r24-btn r24-btn-warn"
                                disabled={!loopHasActive}
                                onClick={() => {
                                  sendLoopCommand("set_auto_policy", { mode: "auto_low_risk_a", user_confirmed: true });
                                  setLoopPolicyConfirmPending(false);
                                }}
                              >
                                确认开启低风险半自动连跑（二次确认）
                              </button>
                              <button type="button" className="r24-btn" onClick={() => setLoopPolicyConfirmPending(false)}>取消</button>
                            </div>
                          </div>
                        )}
                        {loopM3.blind_review_badge.show && (
                          <div className="r24-inline-note" data-loop-blind-badge="true">
                            盲审：{loopM3.blind_review_badge.label}
                            {loopM3.blind_review_badge.task_id ? ` · 任务 ${loopM3.blind_review_badge.task_id}` : ""}
                            {loopM3.blind_review_badge.warning ? ` · ${loopM3.blind_review_badge.warning}` : ""}
                          </div>
                        )}
                        <div data-loop-metrics-summary="true">{loopM3.metrics_summary.text}</div>
                        <div className="r24-advanced-grid">
                          <input
                            type="text"
                            className="r24-input"
                            placeholder="独立盲审会话 ID（可选）"
                            value={loopBlindReviewSession}
                            onChange={(e) => setLoopBlindReviewSession(e.target.value)}
                          />
                        </div>
                      </div>
                      {loopM3.gc_modal.show && (
                        <div className="r24-tool-card loop-gc-modal" data-loop-gc-modal="true">
                          <div className="r24-section-title">{loopM3.gc_modal.label}</div>
                          <div>
                            候选 {loopM3.gc_modal.candidate_count} · 已保护跳过 {loopM3.gc_modal.skipped_protected_count} · 删除 {loopM3.gc_modal.deleted_count} · 释放 {loopM3.gc_modal.reclaimed_bytes} 字节
                          </div>
                          {loopM3.gc_modal.candidates.slice(0, 5).map((c, i) => (
                            <div className="loop-mono" key={`${c?.path || c?.shadow_id || "gc"}-${i}`}>
                              {c?.path || c?.shadow_id || JSON.stringify(c)}
                            </div>
                          ))}
                          {loopM3.gc_modal.errors.length > 0 && (
                            <div>错误：{loopM3.gc_modal.errors.slice(0, 3).join("；")}</div>
                          )}
                          <div>{loopM3.gc_modal.confirm_text}</div>
                          <div className="r24-advanced-grid">
                            <button
                              type="button"
                              className="r24-btn r24-btn-danger"
                              disabled={!loopM3.gc_modal.can_execute || loopM3.gc_modal.candidate_count === 0}
                              onClick={() => sendLoopCommand("run_gc", { dry_run: false, user_confirmed: true })}
                            >
                              {loopM3.gc_modal.confirm_label}
                            </button>
                            <button type="button" className="r24-btn" onClick={() => setLoopGCPreview(null)}>关闭</button>
                          </div>
                        </div>
                      )}
                      <div className="r24-tool-card">
                        <div className="r24-section-title">时间线</div>
                        <div className="r24-advanced-grid">
                          <select
                            aria-label="事件类型筛选"
                            value={loopEventFilter.event_type}
                            onChange={(e) => setLoopEventFilter((prev) => ({ ...prev, event_type: e.target.value }))}
                          >
                            {LOOP_EVENT_FILTER_TYPES.map((t) => (
                              <option key={t || "all"} value={t}>{t || "全部事件"}</option>
                            ))}
                          </select>
                          <input
                            type="text"
                            placeholder="actor"
                            value={loopEventFilter.actor}
                            onChange={(e) => setLoopEventFilter((prev) => ({ ...prev, actor: e.target.value }))}
                          />
                          <input
                            type="text"
                            placeholder="phase_id"
                            value={loopEventFilter.phase_id}
                            onChange={(e) => setLoopEventFilter((prev) => ({ ...prev, phase_id: e.target.value }))}
                          />
                          <button type="button" className="r24-btn" disabled={!loopHasActive} onClick={() => sendLoopCommand("get_events", loopEventFilter)}>刷新时间线</button>
                        </div>
                        <div className="loop-mono" data-loop-timeline-query="true">
                          时间线查询：{loopTimelineQueryInfo.query || "(无筛选)"} · 共 {"*"}
                          {loopM3.timeline_count} 条
                        </div>
                        {loopM3.timeline_events.slice(0, 5).map((ev, idx) => (
                          <div className="loop-mono" key={`${ev?.event_id || idx}-${ev?.event_type || "ev"}`}>
                            #{ev?.event_id || "-"} {ev?.event_type || "event"} · {ev?.actor || "-"}
                            {ev?.phase_id ? ` · ${ev.phase_id}` : ""}
                            {ev?.created_at ? ` · ${ev.created_at}` : ""}
                          </div>
                        ))}
                      </div>
                      {loopM2.conflict_card.show && (
                        <div className="r24-tool-card" data-r24-adv="conflict">
                          <div className="r24-section-title">
                            冲突文件{loopM2.conflict_card.shadow_id ? ` · ${loopM2.conflict_card.shadow_id}` : ""}
                          </div>
                          {loopM2.conflict_card.artifact_path && (
                            <div>冲突文件：{loopM2.conflict_card.artifact_path}</div>
                          )}
                          {loopM2.conflict_card.conflicts.slice(0, 5).map((c, i) => (
                            <div className="loop-mono" key={`${c?.path || c?.file || "conflict"}-${i}`}>
                              {c?.path || c?.file || JSON.stringify(c)}
                            </div>
                          ))}
                          <div className="r24-advanced-grid">
                            <button
                              type="button"
                              className="r24-btn"
                              onClick={() => sendLoopCommand("get_shadow_diff", { shadow_id: loopM2.conflict_card.shadow_id })}
                            >
                              查看详情
                            </button>
                            <button
                              type="button"
                              className="r24-btn r24-btn-danger"
                              disabled={!loopM2.conflict_card.can_discard}
                              onClick={() => sendLoopCommand("discard_shadow", { shadow_id: loopM2.conflict_card.shadow_id, user_confirmed: true })}
                            >
                              放弃本次沙箱改动
                            </button>
                          </div>
                        </div>
                      )}
                      {loopM2.escalation_card.show && (
                        <div className="r24-tool-card loop-escalation-card" data-loop-escalation="true">
                          <div className="r24-section-title">
                            升级恢复（ESCALATED）{loopM2.escalation_card.bundle_id ? ` · ${loopM2.escalation_card.bundle_id}` : ""}
                          </div>
                          <div>
                            触发：{loopM2.escalation_card.trigger_reason || "-"} · 错误签名：{loopM2.escalation_card.error_sig || "-"} · 同错连击 {loopM2.escalation_card.same_error_streak} · 升级次数 {loopM2.escalation_card.escalation_count}/{loopM2.escalation_card.max_escalations_per_phase}
                            {loopM2.escalation_card.cap_reached ? " · 已达上限" : ""}
                          </div>
                          <div>
                            Gemini 建议：{loopM2.escalation_card.recommended_label}
                            {loopM2.escalation_card.suggested_next_mode ? ` · 建议模式 ${loopM2.escalation_card.suggested_next_mode}` : ""}
                          </div>
                          {loopM2.escalation_card.diagnosis_summary && (<div>诊断：{loopM2.escalation_card.diagnosis_summary}</div>)}
                          {loopM2.escalation_card.cap_reached && (<div>已达升级上限：仅允许回滚重规划或人工接管。</div>)}
                          <div className="r24-advanced-grid">
                            <button
                              type="button"
                              className="r24-btn r24-btn-primary"
                              disabled={!loopM2.escalation_card.bundle_id || !loopM2.escalation_card.allowed_actions.includes(loopM2.escalation_card.recommended_recovery)}
                              onClick={() => sendLoopCommand("recover_escalation", { bundle_id: loopM2.escalation_card.bundle_id, user_confirmed: true, selected_action: loopM2.escalation_card.recommended_recovery, reset_streak: Boolean(loopResetStreak) })}
                            >
                              按建议生成修正工单（需二次确认）
                            </button>
                            <button
                              type="button"
                              className={`r24-btn ${loopResetStreak ? "is-active" : ""}`}
                              aria-pressed={loopResetStreak}
                              onClick={() => setLoopResetStreak((v) => !v)}
                            >
                              重置连错计数{loopResetStreak ? "：开" : "：关"}
                            </button>
                            <button
                              type="button"
                              className="r24-btn r24-btn-danger"
                              disabled={!loopM2.escalation_card.bundle_id}
                              onClick={() => sendLoopCommand("recover_escalation", { bundle_id: loopM2.escalation_card.bundle_id, user_confirmed: true, selected_action: "hand_off_to_user" })}
                            >
                              人工接管
                            </button>
                            <button
                              type="button"
                              className="r24-btn"
                              disabled={!loopM2.escalation_card.bundle_id}
                              onClick={() => sendLoopCommand("get_escalation_bundle", { bundle_id: loopM2.escalation_card.bundle_id })}
                            >
                              拉取诊断包
                            </button>
                          </div>
                        </div>
                      )}
                      {loopM2.shadow && loopM2.shadow_status === "apply_ready" && (
                        <div className="r24-tool-card" data-shadow-status={loopM2.shadow_status}>
                          <div className="r24-section-title">
                            沙箱影子副本 · {loopM2.shadow.shadow_id || loopM2.shadow_id || "-"}
                          </div>
                          <div className="r24-advanced-grid">
                            <button
                              type="button"
                              className="r24-btn r24-btn-primary"
                              disabled={!loopM2.can_apply_shadow}
                              onClick={() => sendLoopCommand("apply_shadow", { shadow_id: loopM2.shadow_id, user_confirmed: true })}
                            >
                              放行沙箱改动（本地确认）
                            </button>
                            <button
                              type="button"
                              className="r24-btn r24-btn-danger"
                              onClick={() => sendLoopCommand("discard_shadow", { shadow_id: loopM2.shadow_id, user_confirmed: true })}
                            >
                              放弃本次沙箱改动
                            </button>
                          </div>
                        </div>
                      )}
                      <div className="r24-tool-card" data-r23-memory-panel="true">
                        <div className="r24-section-title">项目记忆（project_memory_op）</div>
                        <div className="r24-inline-note" data-r23-memory-workspace="true">
                          {workspaceView.allowed
                            ? `当前工作区：${workspaceView.basename || workspaceView.path || "-"} · 仅显示活跃条目`
                            : workspaceView.disabledReason || "当前工作区尚未加入白名单，无法读写项目记忆"}
                        </div>
                        <div className="r24-advanced-grid">
                          <button
                            type="button"
                            className="r24-btn"
                            data-r23-memory-refresh="true"
                            disabled={!workspaceView.allowed || loopMemoryLoading || connection !== "online"}
                            title={
                              !workspaceView.allowed
                                ? workspaceView.disabledReason || "当前工作区尚未加入白名单"
                                : connection !== "online"
                                  ? "Daemon 离线/重连中，连接恢复后可用"
                                  : "刷新活跃项目记忆"
                            }
                            onClick={() => {
                              if (!workspaceView.allowed) return;
                              setLoopMemoryLoading(true);
                              runAction("project_memory_op", { op: "list" });
                            }}
                          >
                            {loopMemoryLoading ? "加载中…" : "刷新项目记忆"}
                          </button>
                        </div>
                        {loopMemoryEntries.length > 0 ? (
                          <div data-r23-memory-list="true">
                            {loopMemoryEntries.slice(0, 20).map((mem) => (
                              <div
                                className="r24-tool-card"
                                key={mem.mem_id}
                                data-r23-memory-item={mem.mem_id}
                              >
                                <div className="r24-section-title">
                                  [{mem.category}] {mem.title}
                                </div>
                                <div data-r23-memory-content="true">{mem.content}</div>
                                <div className="r24-advanced-grid">
                                  <button
                                    type="button"
                                    className="r24-btn r24-btn-warn"
                                    data-r23-memory-deactivate={mem.mem_id}
                                    disabled={loopMemoryBusy || !workspaceView.allowed}
                                    title={
                                      !workspaceView.allowed
                                        ? workspaceView.disabledReason || "当前工作区尚未加入白名单"
                                        : "一键停用该条活跃记忆"
                                    }
                                    onClick={() => {
                                      if (!workspaceView.allowed) return;
                                      setLoopMemoryBusy(true);
                                      runAction("project_memory_op", {
                                        op: "deactivate",
                                        mem_id: mem.mem_id,
                                      });
                                    }}
                                  >
                                    一键停用
                                  </button>
                                </div>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <div className="r24-inline-note" data-r23-memory-empty="true">
                            暂无活跃项目记忆。可在下方快捷新增（≤600 字符）。
                          </div>
                        )}
                        <div className="r24-advanced-grid">
                          <select
                            aria-label="记忆分类"
                            value={loopMemoryCategory}
                            onChange={(e) => setLoopMemoryCategory(e.target.value)}
                            disabled={loopMemoryBusy}
                          >
                            <option value="constraint">constraint（约束）</option>
                            <option value="decision">decision（决策）</option>
                            <option value="pitfall">pitfall（坑点）</option>
                            <option value="glossary">glossary（术语）</option>
                          </select>
                          <input
                            type="text"
                            className="r24-input"
                            placeholder="标题（≤120 字符）"
                            value={loopMemoryTitle}
                            maxLength={120}
                            onChange={(e) => setLoopMemoryTitle(e.target.value)}
                          />
                        </div>
                        <textarea
                          className="r24-input"
                          rows={2}
                          placeholder="内容（≤600 字符）"
                          value={loopMemoryContent}
                          maxLength={600}
                          onChange={(e) => setLoopMemoryContent(e.target.value)}
                        />
                        <div className="r24-inline-note" data-r23-memory-limit="true">
                          已输入 {loopMemoryContent.length}/600 字符
                        </div>
                        <button
                          type="button"
                          className="r24-btn r24-btn-primary"
                          data-r23-memory-add="true"
                          disabled={
                            loopMemoryBusy ||
                            !workspaceView.allowed ||
                            !loopMemoryTitle.trim() ||
                            !loopMemoryContent.trim()
                          }
                          title={
                            !workspaceView.allowed
                              ? workspaceView.disabledReason || "当前工作区尚未加入白名单"
                              : !loopMemoryTitle.trim() || !loopMemoryContent.trim()
                                ? "请填写标题和内容（内容 ≤600 字符）"
                                : "快捷新增项目记忆"
                          }
                          onClick={() => {
                            if (!workspaceView.allowed || loopMemoryBusy) return;
                            if (!loopMemoryTitle.trim() || !loopMemoryContent.trim()) return;
                            setLoopMemoryBusy(true);
                            runAction("project_memory_op", {
                              op: "upsert",
                              category: loopMemoryCategory,
                              title: loopMemoryTitle.trim(),
                              content: loopMemoryContent.trim(),
                            });
                          }}
                        >
                          {loopMemoryBusy ? "处理中…" : "新增项目记忆"}
                        </button>
                      </div>
                      <div className="r24-tool-card" data-r23-fork-panel="true">
                        <div className="r24-section-title">封存 / 接续（session_fork_snapshot）</div>
                        <div className="r24-inline-note" data-r23-fork-note="true">
                          六字段接续摘要仅由本地显式操作生成；不会静默改绑现有对话。
                        </div>
                        <div className="r24-advanced-grid">
                          <button
                            type="button"
                            className="r24-btn r24-btn-primary"
                            data-r23-fork-seal="true"
                            disabled={loopForkBusy || !workspaceView.allowed || connection !== "online"}
                            title={
                              !workspaceView.allowed
                                ? workspaceView.disabledReason || "当前工作区尚未加入白名单"
                                : connection !== "online"
                                  ? "Daemon 离线/重连中，连接恢复后可用"
                                  : "封存当前阶段并生成六字段接续快照"
                            }
                            onClick={() => {
                              if (!workspaceView.allowed) return;
                              setLoopForkBusy(true);
                              runAction("session_fork_snapshot", { op: "seal" });
                            }}
                          >
                            {loopForkBusy ? "处理中…" : "封存当前阶段"}
                          </button>
                          <button
                            type="button"
                            className="r24-btn"
                            data-r23-fork-continue="true"
                            disabled={loopForkBusy || !workspaceView.allowed || connection !== "online"}
                            title={
                              !workspaceView.allowed
                                ? workspaceView.disabledReason || "当前工作区尚未加入白名单"
                                : connection !== "online"
                                  ? "Daemon 离线/重连中，连接恢复后可用"
                                  : "生成接续快照（六字段摘要）"
                            }
                            onClick={() => {
                              if (!workspaceView.allowed) return;
                              setLoopForkBusy(true);
                              runAction("session_fork_snapshot", { op: "get" });
                            }}
                          >
                            生成接续快照
                          </button>
                          <button
                            type="button"
                            className="r24-btn"
                            data-r23-fork-copy="true"
                            disabled={!loopForkSnapshot}
                            title={
                              !loopForkSnapshot ? "请先点击「生成接续快照」" : "复制六字段摘要到剪贴板"
                            }
                            onClick={() => {
                              if (!loopForkSnapshot) return;
                              const summary = formatForkSnapshotSixFields(loopForkSnapshot);
                              try {
                                if (navigator.clipboard && navigator.clipboard.writeText) {
                                  navigator.clipboard.writeText(summary).then(
                                    () => showToast("已复制六字段接续摘要"),
                                    () => showToast("复制失败，请手动选择文本")
                                  );
                                } else {
                                  showToast("当前环境不支持剪贴板复制");
                                }
                              } catch (e) {
                                showToast("复制失败，请手动选择文本");
                              }
                            }}
                          >
                            复制六字段摘要
                          </button>
                        </div>
                        {loopForkSnapshot ? (
                          <div
                            className="loop-mono"
                            data-r23-fork-summary="true"
                            style={{ whiteSpace: "pre-wrap" }}
                          >
                            {formatForkSnapshotSixFields(loopForkSnapshot)}
                          </div>
                        ) : (
                          <div className="r24-inline-note" data-r23-fork-empty="true">
                            尚未生成快照。可点击「封存当前阶段」或「生成接续快照」。
                          </div>
                        )}
                      </div>
                      <div className="r24-tool-card" data-r23-whitelist-panel="true">
                        <div className="r24-section-title">工作区白名单（只读核对）</div>
                        <div
                          className="r24-inline-note"
                          data-r23-whitelist-current="true"
                          data-current-workspace-status={workspaceView.status}
                        >
                          当前会话匹配态：{workspaceView.label} · {workspaceView.path || "未绑定工作区"}
                          {workspaceView.allowed ? " · 已匹配白名单" : " · 未匹配白名单"}
                        </div>
                        <div className="r24-advanced-grid">
                          <button
                            type="button"
                            className="r24-btn"
                            data-r23-whitelist-refresh="true"
                            disabled={loopWorkspaceListLoading || connection !== "online"}
                            title={
                              connection !== "online"
                                ? "Daemon 离线/重连中，连接恢复后可用"
                                : "只读刷新 allowed_workspaces 清单"
                            }
                            onClick={() => {
                              setLoopWorkspaceListLoading(true);
                              runAction("list_workspaces");
                            }}
                          >
                            {loopWorkspaceListLoading ? "刷新中…" : "刷新白名单清单"}
                          </button>
                        </div>
                        {loopWorkspaceList.length > 0 ? (
                          <ul data-r23-whitelist-list="true">
                            {loopWorkspaceList.map((ws, idx) => (
                              <li
                                key={ws.path || idx}
                                data-r23-whitelist-item={ws.path || idx}
                                data-current-match={ws.current ? "true" : "false"}
                              >
                                <span className="loop-mono">{ws.path || "-"}</span>
                                {ws.current ? " · 当前会话匹配" : ""}
                                {ws.exists === false ? " · 目录不存在" : ""}
                              </li>
                            ))}
                          </ul>
                        ) : (
                          <div className="r24-inline-note" data-r23-whitelist-empty="true">
                            {loopWorkspaceListLoading
                              ? "加载白名单中…"
                              : "尚未加载白名单清单；点击刷新进行只读核对。"}
                          </div>
                        )}
                      </div>
                      <div className="r24-tool-card">
                        <div className="r24-section-title">放行、授权与恢复</div>
                        <div className="r24-advanced-grid">
                          <button
                            type="button"
                            className="r24-btn r24-btn-warn"
                            disabled={!loopState?.release_arm?.armed}
                            onClick={() => sendLoopCommand("cancel_release_arm", { user_confirmed: true, roadmap_id: loopState?.roadmap?.roadmap_id || undefined })}
                          >
                            撤销待放行令牌
                          </button>
                          <button
                            type="button"
                            className="r24-btn"
                            disabled={!loopState?.phase_authorization?.active}
                            onClick={() => sendLoopCommand("cancel_phase_authorization", { phase_id: loopState?.phase_authorization?.phase_id || undefined, user_confirmed: true, reason: "overlay_cancel_phase_authorization" })}
                          >
                            撤销当前阶段授权
                          </button>
                          <button
                            type="button"
                            className="r24-btn r24-btn-danger"
                            disabled={!loopHasActive}
                            onClick={() => sendLoopCommand("rollback_phase", { user_confirmed: true })}
                          >
                            回滚当前阶段
                          </button>
                          <button
                            type="button"
                            className="r24-btn r24-btn-danger"
                            disabled={!loopHasActive || !loopState?.current_phase_id}
                            onClick={() => sendLoopCommand("cancel_phase", { phase_id: loopState?.current_phase_id })}
                          >
                            取消当前阶段
                          </button>
                          <button
                            type="button"
                            className="r24-btn"
                            disabled={!loopHasActive}
                            onClick={() => sendLoopCommand("resume_loop", { loop_run_id: activeLoopId || loopState?.loop_run_id })}
                          >
                            续跑当前任务
                          </button>
                        </div>
                      </div>
                      <div className="r24-advanced-grid">
                        <button type="button" className="r24-btn" onClick={() => changeUiRev("legacy")}>切换旧版界面</button>
                        <button type="button" className="r24-btn" onClick={() => setLoopDrawerOpen(false)}>收起深度面板</button>
                      </div>
                    </div>
                  </LoopR24Advanced>
                </>
              )}
            </div>
          )}
            {loopDrawerOpen && loopHasActive && loopView !== "chat" && (
              <div
                className={`r32-interjection-bar ${interjectionExpanded ? "is-expanded" : ""}`}
                data-r32-interjection-bar="true"
              >
                <div className="r32-interjection-head">
                  <span>插话给 Gemini</span>
                  <span className="r32-interjection-ctx">
                    {loopHasActive
                      ? `附带当前阶段 ${loopProgressText || "上下文"} · 仅作建议`
                      : "不会打断当前生成，仅作建议上下文"}
                  </span>
                </div>
                <div className="r32-interjection-row">
                  <textarea
                    rows={interjectionExpanded ? 3 : 1}
                    value={interjectionText}
                    onChange={(e) => setInterjectionText(e.target.value)}
                    onFocus={() => setInterjectionExpanded(true)}
                    onBlur={() => {
                      if (!interjectionText.trim()) setInterjectionExpanded(false);
                    }}
                    placeholder="插话给 Gemini（附带当前阶段 P1 上下文）…"
                    aria-label="插话给 Gemini"
                    disabled={!loopHasActive}
                  />
                  <button
                    type="button"
                    className="r24-btn r28-btn r24-btn-primary r32-compact-btn"
                    disabled={!interjectionText.trim() || !loopHasActive}
                    onClick={() => {
                      const ok = submitInterjection(interjectionText);
                      if (ok) {
                        setInterjectionText("");
                        setInterjectionExpanded(false);
                      }
                    }}
                  >
                    发送插话
                  </button>
                </div>
              </div>
            )}
            </aside>
            <section className="r32-conversation-pane" data-r32-conversation-pane="true">
          {effectiveCollabMode === "deep" && loopHasActive && loopDrawerOpen && loopView === "chat" && (
            <div className="r32-chat-backbar" data-r32-chat-backbar="true">
              <button type="button" className="r24-btn r28-btn r32-compact-btn" onClick={() => setLoopView("main")}>
                ← 工作台
              </button>
              <span className="r32-chat-back-title">对话 · Gemini 发言与里程碑</span>
              <button
                type="button"
                className="r24-btn r28-btn r32-compact-btn"
                onClick={() => setPanelMaximized((v) => !v)}
              >
                {panelMaximized ? "还原" : "放大"}
              </button>
            </div>
          )}
          {confirmStep !== "IDLE" && (
            <LoopR24ConfirmModal
              step={confirmStep}
              approval={r24Approval}
              acceptance={r24Acceptance}
              warnAck={confirmWarnAck}
              onWarnAckChange={setConfirmWarnAck}
              onConfirm={executeR24Confirm}
              onCancel={closeR24Confirm}
              onBack={closeR24Confirm}
              onReject={rejectR24Phase}
              busy={confirmBusy}
              error={confirmError}
            />
          )}
          {showProxyStatus && (
            <div className="proxy-status">
              {showPatchHint && (
                <div className="proxy-status-row patch-hint-row">
                  <span className="proxy-status-text">
                    检测到 Antigravity {overlayPatch?.ag_version || "新版本"} 未打补丁：运行期间不自动关闭；退出后将自动恢复，或确认后走离线安装重开
                  </span>
                  <button
                    type="button"
                    className="proxy-status-btn"
                    onClick={() => setPatchHintDismissed(true)}
                  >
                    知道了
                  </button>
                </div>
              )}
              {showAuthBanner && (
                <div className="proxy-status-row">
                  <span className="proxy-status-text">后台需登录</span>
                  <button
                    type="button"
                    className="proxy-status-btn"
                    onClick={() => sendShellWindowCommand("show")}
                  >
                    打开登录窗口
                  </button>
                </div>
              )}
              {showBackendHint && (
                <div className="proxy-status-row">
                  <span className="proxy-status-text">
                    后台浏览器未连接：首次请点「打开网页窗口」完成登录并加载扩展（或检查后台）
                  </span>
                </div>
              )}
              {showDegradedHint && (
                <div className="proxy-status-row">
                  <span className="proxy-status-text">网页适配降级，可打开网页窗口直接操作</span>
                  <button
                    type="button"
                    className="proxy-status-btn"
                    onClick={() => sendShellWindowCommand("show")}
                  >
                    打开网页窗口
                  </button>
                </div>
              )}
            </div>
          )}
          {historyOpen && (
            <div className="session-drawer">
              <div className="session-drawer-head">
                <span>
                  历史会话{historySessions.length ? `（${historySessions.length}）` : ""}
                  {historySwitching ? " · 切换中…" : ""}
                </span>
                <button
                  type="button"
                  className="session-drawer-btn"
                  onClick={requestHistorySessions}
                  disabled={historyLoading || historySwitching}
                >
                  {historyLoading ? "读取中…" : "刷新"}
                </button>
              </div>
              {historyLoading && !historySessions.length && (
                <div className="session-drawer-empty">正在读取 Gemini 侧边栏会话…</div>
              )}
              {!historyLoading && !historySessions.length && (
                <div className="session-drawer-empty">{historyError || "未发现历史会话"}</div>
              )}
              {historySessions.map((item) => (
                <button
                  key={item.id || item.session_id || item.url}
                  type="button"
                  className={`session-drawer-item ${item.active ? "is-active" : ""}`}
                  disabled={historySwitching}
                  title={item.url}
                  onClick={() => handleSelectHistorySession(item)}
                >
                  <span>{item.title || item.id || "历史会话"}</span>
                </button>
              ))}
            </div>
          )}
          {historyLoadWarning && (
            <div className="history-banner queue-banner-warn" role="status" data-history-warning="true">
              <span>{historyLoadWarning}</span>
              <button
                type="button"
                className="history-banner-btn"
                onClick={() => setHistoryLoadWarning("")}
              >
                知道了
              </button>
            </div>
          )}
          {queueNotice && (
            <div className="history-banner queue-banner" data-queue-status={queueNotice.status || ""}>
              <span>{formatQueueNotice(queueNotice, boundSessionRef.current)}</span>
              {queueNotice.status === "queued" && queueNotice.turn_id && (
                <button
                  type="button"
                  className="history-banner-btn"
                  onClick={handleCancelQueuedPrompt}
                >
                  取消排队
                </button>
              )}
            </div>
          )}
          {historySnapshotTitle && (
            <div className="history-banner">
              <span>历史快照：{historySnapshotTitle}</span>
              <button
                type="button"
                className="history-banner-btn"
                onClick={() => setHistorySnapshotTitle("")}
              >
                隐藏
              </button>
            </div>
          )}
          <MessageStream
            messages={orderedMessages}
            logsByTask={logsByTask}
            hasSession={!!session.advisor_session_id}
            expandedAudit={expandedAudit}
            expandedThinking={expandedThinking}
            onToggleAudit={handleToggleAudit}
            onToggleThinking={handleToggleThinking}
            onCopyText={copyTextToClipboard}
            onBubbleContextMenu={openBubbleContextMenu}
            streamScrollRef={streamScrollRef}
          />

          {openActions.length > 0 && renderOpenActions()}

          {renderDataGrants()}


          {inputOpen && editTarget && (
            <div className="edit-bar" role="status">
              <span className="edit-bar-label" title={editTarget.text || ""}>
                正在修改消息：发送后将撤回旧消息并重新发送
              </span>
              <button type="button" className="edit-bar-btn" onClick={handleCancelEdit}>
                取消修改
              </button>
            </div>
          )}

          {inputOpen && (
            <Composer
              panelOpen={panelOpen}
              inputOpen={inputOpen}
              inputRef={inputRef}
              inputHistory={inputHistory}
              onSubmit={submitComposer}
              onOpenContextMenu={openComposerContextMenu}
              showToast={showToast}
              draftRef={composerDraftRef}
              apiRef={composerApiRef}
              streaming={streaming}
              stopPending={stopPending}
              onStopGeneration={handleStopGeneration}
              attachments={attachments}
              onPickFiles={handlePickAttachmentFiles}
              onRemoveAttachment={handleRemoveAttachment}
            />
          )}
            </section>
          </div>
        </div>
      )}

      {isPwaShell && !pwaShellHealthy && (openActions.length > 0 || dataGrants.length > 0) && (
        <div
          style={{
            position: "fixed",
            right: 12,
            bottom: 12,
            width: 320,
            maxWidth: "calc(100vw - 24px)",
            maxHeight: "55vh",
            overflowY: "auto",
            pointerEvents: "auto",
            zIndex: 2147483600,
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          {openActions.length > 0 && renderOpenActions()}
          {renderDataGrants()}
        </div>
      )}

      {!hidden && menu && (
        <div
          ref={menuRef}
          className="menu"
          style={{ left: menu.x, top: menu.y }}
          onPointerDown={(e) => e.stopPropagation()}
        >
          <div className="menu-meta" data-r33-workspace-meta="true" title={workspaceView.path || ""}>
            {`目录：${workspaceView.basename || "未绑定"} · ${workspaceView.label}`}
          </div>
          <button
            type="button"
            className="menu-btn"
            data-action="workspace-add-current"
            data-workspace-status={workspaceView.status}
            disabled={!workspaceView.canConfirm || workspaceBusy}
            title={
              workspaceView.canConfirm
                ? `将当前会话工作区加入白名单：${workspaceView.path}`
                : workspaceView.disabledReason || workspaceView.label
            }
            onClick={() => {
              setMenu(null);
              if (workspaceView.canConfirm && !workspaceBusyRef.current) setWorkspaceConfirmOpen(true);
            }}
          >
            {workspaceBusy ? "正在加入白名单…" : workspaceView.actionLabel}
          </button>
          {workspaceView.path && (
            <div
              className="menu-meta"
              data-r33-workspace-path="true"
              title={workspaceView.path}
              style={{ wordBreak: "break-all", maxWidth: 320 }}
            >
              {workspaceView.path}
            </div>
          )}
          {workspaceView.disabledReason && workspaceView.status !== "allowed" && (
            <div className="menu-meta" data-r33-workspace-reason="true">
              {workspaceView.disabledReason}
            </div>
          )}
          <div className="menu-sep" />
          <button
            type="button"
            className="menu-btn"
            data-action="open-login-window"
            title="自动呼出隔离浏览器窗口，供手动登录 Google/Gemini"
            onClick={() => {
              handleOpenLoginWindow();
              setMenu(null);
            }}
          >
            登录（呼出浏览器窗口）
          </button>
          <div className="menu-sep" />
          {isPwaShell && (
            <>
              <div className="menu-meta">
                {`PWA 外壳 · ${shellState.dock_mode === "dock_right" ? "右侧抽屉" : "悬浮旁"} · ${
                  shellState.topmost ? "置顶" : "不置顶"
                } · 专注样式${shellState.focus_css ? "开" : "关"}`}
              </div>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("set_shell_mode", {
                    dock_mode: shellState.dock_mode === "dock_right" ? "popover" : "dock_right",
                    anchor: orbAnchorFromRect(
                      orbRef.current
                        ? orbRef.current.getBoundingClientRect()
                        : { left: pos.x, top: pos.y, width: 44, height: 44 }
                    ),
                  });
                  setMenu(null);
                }}
              >
                切换停靠（悬浮旁/右侧抽屉）
              </button>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("set_shell_mode", { topmost: !shellState.topmost });
                  setMenu(null);
                }}
              >
                置顶：{shellState.topmost ? "开" : "关"}
              </button>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("set_shell_mode", { focus_css: !shellState.focus_css });
                  setMenu(null);
                }}
              >
                专注壳样式：{shellState.focus_css ? "开" : "关"}
              </button>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("shell_set_opacity", {
                    enabled: !(shellState.inactive_translucent !== false),
                    inactive_translucent: !(shellState.inactive_translucent !== false),
                  });
                  setMenu(null);
                }}
              >
                失焦半透明：{shellState.inactive_translucent !== false ? "开" : "关"}
              </button>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("shell_focus_escape");
                  setMenu(null);
                }}
              >
                恢复完整 Gemini 界面
              </button>
              <button
                type="button"
                className="menu-btn"
                onClick={() => {
                  runAction("set_shell_mode", { mode: "embedded_legacy" });
                  setMenu(null);
                }}
              >
                切回内嵌面板
              </button>
              <div className="menu-sep" />
            </>
          )}
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              const next = glassMode === "on" ? "off" : "on";
              setGlassMode(next);
              saveOverlayUiPref("ag-advisor-glass-v2", next);
              setMenu(null);
            }}
          >
            毛玻璃效果：{glassMode === "on" ? "开（灰白毛玻璃）" : "关（不透明降级）"}
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              const next = designTheme === "v2" ? "legacy" : "v2";
              setDesignTheme(next);
              saveOverlayUiPref("ag-advisor-theme-v2", next);
              setMenu(null);
            }}
          >
            界面外观：{designTheme === "v2" ? "V2 灰白毛玻璃" : "旧版外观"}
          </button>
          <div className="menu-sep" />
          <div className="menu-meta">
            {connection === "online" ? "Daemon 在线" : "Daemon 离线"}
            {" · "}
            {session.tunnel_running ? "隧道开" : "隧道关"}
            {" · Hooks: "}
            {modeText}
            {" · 规则 "}
            {permissionPolicy.custom_count || 0}
          </div>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("review_now");
              setMenu(null);
            }}
          >
            ① 立即审阅当前改动
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("deep_review");
              setMenu(null);
            }}
          >
            ② 深度审阅当前改动
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("tunnel_toggle");
              setMenu(null);
            }}
          >
            ③ {menuTunnelLabel}
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("fork_sync");
              setMenu(null);
            }}
          >
            ④ 强制同步/Fork 当前会话到 Gemini
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("seal_reset");
              setMenu(null);
            }}
          >
            ⑤ 一键封存并重置云端对话
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("cycle_hooks_mode");
              setMenu(null);
            }}
          >
            ⑥ 切换 Hooks 自动模式（当前：{modeText}）
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("set_hooks_mode", { mode: "safe_auto" });
              setMenu(null);
            }}
          >
            Hooks 模式：安全自动（合并防抖 + 限额保护）
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("set_hooks_mode", { mode: "full_auto" });
              setMenu(null);
            }}
          >
            Hooks 模式：全自动
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("set_hooks_mode", { mode: "off" });
              setMenu(null);
            }}
          >
            Hooks 模式：关闭（仅手动）
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("toggle_paused_writes");
              setMenu(null);
            }}
          >
            急停开关（当前：{pausedWrites ? "已急停" : "正常"}）
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("refresh_gemini_ui", { inspect: true });
              setMenu(null);
            }}
          >
            ⑦ 刷新 Gemini 模型/思考选项
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              if (!permissionPolicy.custom_count) {
                showToast("当前没有自定义自动授权规则");
                setMenu(null);
                return;
              }
              runAction("clear_permission_rules");
              setMenu(null);
            }}
          >
            ⑧ 清空自定义自动授权规则（{permissionPolicy.custom_count || 0}）
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("revoke_data_grants");
              setMenu(null);
            }}
          >
            ⑨ 撤销本会话数据读取授权
          </button>
          <div className="menu-sep" />
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              runAction("open_console");
              setMenu(null);
            }}
          >
            打开本机管理台
          </button>
          <button
            type="button"
            className="menu-btn"
            onClick={() => {
              setCollapsed((c) => !c);
              setMenu(null);
            }}
          >
            {collapsed ? "展开悬浮球" : "折叠为小球"}
          </button>
        </div>
      )}

      {!hidden && ctxMenu && (
        <div
          className="ctx-menu"
          role="menu"
          style={{ left: ctxMenu.x, top: ctxMenu.y }}
          onPointerDown={(e) => e.stopPropagation()}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
          }}
        >
          <button
            type="button"
            role="menuitem"
            className="ctx-item"
            disabled={!ctxMenu.hasSelection}
            onClick={() => handleComposerContextAction("cut")}
          >
            <span>剪切</span>
            <span className="ctx-shortcut">Ctrl+X</span>
          </button>
          <button
            type="button"
            role="menuitem"
            className="ctx-item"
            disabled={!ctxMenu.hasSelection}
            onClick={() => handleComposerContextAction("copy")}
          >
            <span>复制</span>
            <span className="ctx-shortcut">Ctrl+C</span>
          </button>
          <button
            type="button"
            role="menuitem"
            className="ctx-item"
            onClick={() => handleComposerContextAction("paste")}
          >
            <span>粘贴</span>
            <span className="ctx-shortcut">Ctrl+V</span>
          </button>
        </div>
      )}

      {!hidden && bubbleCtxMenu && (
        <div
          ref={bubbleCtxMenuRef}
          className="bubble-ctx-menu"
          role="menu"
          aria-label="消息操作菜单"
          style={{ left: bubbleCtxMenu.x, top: bubbleCtxMenu.y }}
          onPointerDown={(e) => e.stopPropagation()}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
          }}
        >
          {bubbleCtxMenu.isUser ? (
            <>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("withdraw")}
              >
                撤回
              </button>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("withdraw_and_edit")}
              >
                撤回修改
              </button>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("edit")}
              >
                修改
              </button>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("select_all")}
              >
                全选（全选对应消息）
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("retry")}
              >
                重试（重新生成回复）
              </button>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("select_all")}
              >
                全选（全选对应消息）
              </button>
              <button
                type="button"
                role="menuitem"
                className="bubble-ctx-item"
                onClick={() => handleBubbleMenuAction("view_thinking")}
              >
                查看思考步骤
              </button>
            </>
          )}
        </div>
      )}

      {!hidden && thinkingModal && (
        <div
          className="thinking-modal"
          role="dialog"
          aria-modal="true"
          aria-label="思考步骤"
          onPointerDown={(e) => {
            e.stopPropagation();
            if (e.target === e.currentTarget) setThinkingModal(null);
          }}
          onContextMenu={(e) => {
            e.preventDefault();
            e.stopPropagation();
          }}
        >
          <div className="thinking-modal-card">
            <div className="thinking-modal-head">
              <span>
                思考步骤
                {formatModelBadge({ model: thinkingModal.model, thinking_level: thinkingModal.thinking_level })
                  ? ` · ${formatModelBadge({ model: thinkingModal.model, thinking_level: thinkingModal.thinking_level })}`
                  : ""}
              </span>
              <button
                type="button"
                className="panel-close"
                aria-label="关闭思考步骤"
                onClick={() => setThinkingModal(null)}
              >
                ×
              </button>
            </div>
            <div className="thinking-modal-body">
              {thinkingModal.has_thinking && String(thinkingModal.text || "").trim()
                ? String(thinkingModal.text)
                : "该消息未记录思考步骤"}
            </div>
          </div>
        </div>
      )}

      {workspaceConfirmOpen && (
        <div
          className="r24-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label="将当前工作区加入白名单"
          data-r33-confirm="true"
          onClick={(e) => {
            if (e.target === e.currentTarget && !workspaceBusy) setWorkspaceConfirmOpen(false);
          }}
        >
          <div className="r24-modal" onClick={(e) => e.stopPropagation()}>
            <div className="r24-modal-head">
              <div className="r24-modal-title">将当前工作区加入白名单</div>
              <button
                type="button"
                className="web-window-btn"
                data-action="workspace-confirm-close"
                disabled={workspaceBusy}
                onClick={() => setWorkspaceConfirmOpen(false)}
              >
                关闭
              </button>
            </div>
            <div className="r24-modal-body">
              <p className="r24-modal-lead">
                确认后会把当前绑定会话的工作区绝对路径写入 allowed_workspaces，并即时热更新。
              </p>
              <div className="r33-ws-path" data-r33-confirm-path="true">
                {workspaceView.path || "（未绑定工作区）"}
              </div>
              <div className="menu-meta">仅开放受控读取与审阅，脱敏与安全路径规则保持生效</div>
              {workspaceView.basename && (
                <div className="menu-meta" data-r33-confirm-basename="true">
                  {`将放行目录：${workspaceView.basename}`}
                </div>
              )}
            </div>
            <div className="r24-modal-footer">
              <div className="r24-modal-footer-spacer" />
              <button
                type="button"
                className="web-window-btn"
                data-action="workspace-confirm-cancel"
                disabled={workspaceBusy}
                onClick={() => setWorkspaceConfirmOpen(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="web-window-btn r33-confirm-btn"
                data-action="workspace-add-confirm"
                disabled={workspaceBusy || !workspaceView.canConfirm}
                onClick={confirmWorkspaceAdd}
              >
                {workspaceBusy ? "正在加入白名单…" : "确认加入"}
              </button>
            </div>
          </div>
        </div>
      )}

      {toast && orbToastPlacement && (
        <div
          className="toast orb-toast"
          data-orb-toast="true"
          data-side={orbToastPlacement.side}
          role="status"
          aria-live="polite"
          style={{
            top: `${orbToastPlacement.top}px`,
            left: orbToastPlacement.left != null ? `${orbToastPlacement.left}px` : "auto",
            right: orbToastPlacement.right != null ? `${orbToastPlacement.right}px` : "auto",
            maxWidth: `${orbToastPlacement.maxWidth}px`,
          }}
        >
          {toast}
        </div>
      )}
    </div>
  );
}

class OverlayErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { failed: false };
  }
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidCatch(error) {
    try {
      console.error("[AgAdvisor] overlay crashed, showing fallback orb", error);
    } catch (e) {}
  }
  render() {
    if (this.state.failed) {
      return (
        <div
          className="orb orb-fallback"
          data-orb-fallback="true"
          role="button"
          tabIndex={0}
          title="Advisor 悬浮球恢复模式：点击重试"
          onClick={() => {
            this.setState({ failed: false });
            try {
              if (typeof window.__AG_ADVISOR_MOUNT__ === "function") window.__AG_ADVISOR_MOUNT__();
            } catch (e) {}
          }}
        >
          <span className="orb-label">AG</span>
        </div>
      );
    }
    return this.props.children;
  }
}

let mountedHost = null;
let mountedRoot = null;
const remountTimestamps = [];

function mount() {
  try {
    if (!document.body) return false;
    const existing = document.getElementById("ag-advisor-root");
    if (existing && existing === mountedHost && existing.isConnected) {
      window.__AG_ADVISOR_OVERLAY_LOADED__ = true;
      return true;
    }
    const now = Date.now();
    while (remountTimestamps.length && now - remountTimestamps[0] > 10000) remountTimestamps.shift();
    if (remountTimestamps.length >= 3) return false;
    if (existing) {
      try {
        existing.remove();
      } catch (e) {}
    }
    try {
      if (mountedRoot) mountedRoot.unmount();
    } catch (e) {}
    mountedRoot = null;
    const host = document.createElement("div");
    host.id = "ag-advisor-root";
    host.style.position = "fixed";
    host.style.inset = "0";
    host.style.pointerEvents = "none";
    host.style.zIndex = "99999";
    host.dataset.agAdvisorHost = "1";
    document.body.appendChild(host);
    const shadow = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = CSS;
    shadow.appendChild(style);
    const container = document.createElement("div");
    shadow.appendChild(container);
    mountedRoot = createRoot(container);
    mountedRoot.render(
      <OverlayErrorBoundary>
        <OverlayApp />
      </OverlayErrorBoundary>
    );
    mountedHost = host;
    window.__AG_ADVISOR_OVERLAY_LOADED__ = true;
    window.__AG_ADVISOR_OVERLAY_LOAD_FAILED__ = false;
    remountTimestamps.push(now);
    return true;
  } catch (e) {
    return false;
  }
}

function ensureMounted() {
  try {
    const host = document.getElementById("ag-advisor-root");
    if (!host || !host.isConnected || (mountedHost && host !== mountedHost && mountedHost.isConnected)) {
      if (host && mountedHost && host !== mountedHost) {
        try {
          host.remove();
        } catch (e) {}
      }
      if (!mountedHost || !mountedHost.isConnected || host !== mountedHost) {
        mountedHost = null;
        mount();
      }
    }
  } catch (e) {}
}

window.__AG_ADVISOR_MOUNT__ = ensureMounted;
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mount);
} else {
  mount();
}
try {
  setInterval(ensureMounted, 2000);
  window.addEventListener("focus", ensureMounted);
  window.addEventListener("resize", ensureMounted);
  document.addEventListener("visibilitychange", ensureMounted);
} catch (e) {}
