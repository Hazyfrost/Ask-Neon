import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  R28_PANEL_DEFAULT_WIDTH,
  R28_PANEL_DEFAULT_HEIGHT,
  R28_VIEWPORT_MARGIN,
  R32_DEEP_DEFAULT_WIDTH,
  R32_DEEP_DEFAULT_HEIGHT,
  R32_DEEP_MIN_WIDTH,
  R32_DEEP_MIN_HEIGHT,
  R32_WIDE_BREAKPOINT,
  R32_INDEPENDENT_MAX_WIDTH,
  R32_INDEPENDENT_MAX_HEIGHT,
  deriveR32LayoutMode,
  clampR32PanelSize,
  resizeR32PanelRect,
  computeR32PanelRect,
  planDeepSwitchToggle,
} from "../../ui/overlay/src/loop/loop_view_model.mjs";
import { CLIENT_BUNDLE_VERSION } from "../../ui/overlay/src/bundle_version.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const src = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const loopR24 = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopR24.jsx"), "utf8");
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");
const manifest = JSON.parse(
  fs.readFileSync(path.join(root, "daemon/static/overlay/manifest.json"), "utf8"),
);

test("R32 layout mode differentiates daily, deep narrow, and deep wide", () => {
  assert.equal(deriveR32LayoutMode({ width: 1200, maximized: true, collabMode: "daily" }), "daily");
  assert.equal(deriveR32LayoutMode({ width: R32_DEEP_DEFAULT_WIDTH, collabMode: "deep" }), "deep_narrow");
  assert.equal(deriveR32LayoutMode({ width: R32_WIDE_BREAKPOINT - 1, collabMode: "deep" }), "deep_narrow");
  assert.equal(deriveR32LayoutMode({ width: R32_WIDE_BREAKPOINT, collabMode: "deep" }), "deep_wide");
  assert.equal(
    deriveR32LayoutMode({ width: R32_DEEP_DEFAULT_WIDTH, maximized: true, collabMode: "deep" }),
    "deep_wide",
  );
  assert.equal(deriveR32LayoutMode(), "daily");
});

test("R32 deep panel sizing defaults to 480x720, clamps to deep minimums, and expands for wide/maximized", () => {
  const viewport = { width: 1280, height: 900 };
  const margin = R28_VIEWPORT_MARGIN;

  assert.deepEqual(
    clampR32PanelSize({}, viewport, { collabMode: "deep" }),
    { width: R32_DEEP_DEFAULT_WIDTH, height: R32_DEEP_DEFAULT_HEIGHT },
  );
  assert.deepEqual(
    clampR32PanelSize({ width: 100, height: 100 }, viewport, { collabMode: "deep" }),
    { width: R32_DEEP_MIN_WIDTH, height: R32_DEEP_MIN_HEIGHT },
  );
  assert.deepEqual(
    clampR32PanelSize({ width: 5000, height: 5000 }, viewport, { collabMode: "deep" }),
    { width: 1280 - margin * 2, height: 900 - margin * 2 },
  );
  assert.deepEqual(
    clampR32PanelSize({}, viewport, { collabMode: "daily" }),
    { width: R28_PANEL_DEFAULT_WIDTH, height: R28_PANEL_DEFAULT_HEIGHT },
  );

  assert.deepEqual(
    resizeR32PanelRect({ width: 480, height: 720 }, { dx: 100, dy: 50 }, viewport, { collabMode: "deep" }),
    { width: 580, height: 770 },
  );
  assert.deepEqual(
    resizeR32PanelRect({ width: 480, height: 720 }, { dx: -999, dy: -999 }, viewport, { collabMode: "deep" }),
    { width: R32_DEEP_MIN_WIDTH, height: R32_DEEP_MIN_HEIGHT },
  );

  const below = computeR32PanelRect({
    x: 100,
    y: 50,
    size: {},
    viewport,
    maximized: false,
    collabMode: "deep",
  });
  assert.equal(below.width, R32_DEEP_DEFAULT_WIDTH);
  assert.equal(below.height, R32_DEEP_DEFAULT_HEIGHT);
  assert.equal(below.placement, "below");
  assert.equal(below.maximized, false);

  const above = computeR32PanelRect({
    x: 100,
    y: 820,
    size: {},
    viewport,
    maximized: false,
    collabMode: "deep",
  });
  assert.equal(above.placement, "above");
  assert.equal(above.width, R32_DEEP_DEFAULT_WIDTH);
  assert.equal(above.height, R32_DEEP_DEFAULT_HEIGHT);

  const maxRect = computeR32PanelRect({
    x: 100,
    y: 50,
    size: {},
    viewport: { width: 1920, height: 1080 },
    maximized: true,
    collabMode: "deep",
  });
  assert.equal(maxRect.width, R32_INDEPENDENT_MAX_WIDTH);
  assert.equal(maxRect.height, R32_INDEPENDENT_MAX_HEIGHT);
  assert.equal(maxRect.placement, "center");
  assert.equal(maxRect.maximized, true);
  assert.equal(maxRect.left, Math.round((1920 - R32_INDEPENDENT_MAX_WIDTH) / 2));
  assert.equal(maxRect.top, Math.round((1080 - R32_INDEPENDENT_MAX_HEIGHT) / 2));

  const daily = computeR32PanelRect({ x: 100, y: 50, size: {}, viewport, maximized: false, collabMode: "daily" });
  assert.equal(daily.width, R28_PANEL_DEFAULT_WIDTH);
  assert.equal(daily.height, R28_PANEL_DEFAULT_HEIGHT);
});

test("R32 deep switch plan handles disabled, existing loop, kill switch, auto-start, workbench, and background states", () => {
  const disabled = planDeepSwitchToggle({ enabled: true, deepLoopEnabled: false });
  assert.equal(disabled.action, "blocked");
  assert.equal(disabled.mode, "daily");
  assert.match(disabled.toast, /禁用/);
  assert.equal(disabled.command, undefined);

  const existing = planDeepSwitchToggle({
    enabled: true,
    loopHasActive: true,
    killSwitchActive: true,
    draftText: "new task",
  });
  assert.equal(existing.action, "enter_existing");
  assert.equal(existing.mode, "deep");
  assert.equal(existing.command, "set_collab_mode");
  assert.deepEqual(existing.payload, { mode: "deep" });
  assert.equal(existing.openDrawer, true);
  assert.equal(existing.resumed, true);

  const readonly = planDeepSwitchToggle({ enabled: true, killSwitchActive: true, draftText: "goal" });
  assert.equal(readonly.action, "enter_readonly");
  assert.equal(readonly.mode, "deep");
  assert.deepEqual(readonly.payload, { mode: "deep" });
  assert.match(readonly.toast, /Kill Switch/);

  const auto = planDeepSwitchToggle({ enabled: true, draftText: "  修复深度面板布局  " });
  assert.equal(auto.action, "auto_start");
  assert.equal(auto.mode, "deep");
  assert.equal(auto.command, "set_collab_mode");
  assert.deepEqual(auto.payload, {
    mode: "deep",
    auto_start_if_idle: true,
    initial_goal: "修复深度面板布局",
  });
  assert.equal(auto.openDrawer, true);
  assert.equal(auto.clearDraft, true);

  const longAuto = planDeepSwitchToggle({ enabled: true, draftText: "x".repeat(4500) });
  assert.equal(longAuto.action, "auto_start");
  assert.equal(longAuto.payload.initial_goal.length, 4000);

  const workbench = planDeepSwitchToggle({ enabled: true, draftText: "   " });
  assert.equal(workbench.action, "enter_workbench");
  assert.equal(workbench.mode, "deep");
  assert.deepEqual(workbench.payload, { mode: "deep" });
  assert.equal(workbench.focusGoalInput, true);
  assert.equal(workbench.openDrawer, true);
  assert.match(workbench.toast, /输入本次任务目标/);

  const leaveBackground = planDeepSwitchToggle({ enabled: false, loopRunning: true });
  assert.equal(leaveBackground.action, "leave_background");
  assert.equal(leaveBackground.mode, "daily");
  assert.deepEqual(leaveBackground.payload, { mode: "daily" });
  assert.equal(leaveBackground.keepLoopRunning, true);

  const leaveActiveBackground = planDeepSwitchToggle({ enabled: false, loopHasActive: true });
  assert.equal(leaveActiveBackground.action, "leave_background");
  assert.equal(leaveActiveBackground.keepLoopRunning, true);

  const leaveDaily = planDeepSwitchToggle({ enabled: false });
  assert.equal(leaveDaily.action, "leave_daily");
  assert.equal(leaveDaily.mode, "daily");
  assert.equal(leaveDaily.keepLoopRunning, false);
});

test("R32 overlay source has three-state collab selector, Gemini lead panel, larger 2D panel shells, compact tabs, and interjection bar", () => {
  for (const marker of [
    'data-r32-switch-bar="true"',
    'data-r32-deep-switch="true"',
    'role="radiogroup"',
    'aria-checked={effectiveCollabMode === "deep"}',
    'aria-checked={effectiveCollabMode === "gemini_lead"}',
    'onClick={() => handleCollabModeSelect("gemini_lead")}',
    'data-collab-mode-btn="gemini_lead"',
    'data-gemini-lead-panel="true"',
    'data-gemini-lead-boss="true"',
    "BOSS · Gemini 主导",
    "planCollabModeSelect({",
    "computeR32PanelRect({",
    "r32DeepSizeMigratedRef",
    "R32_DEEP_DEFAULT_WIDTH",
    "resizeR32PanelRect(",
    'data-r32-bg-capsule="true"',
    'data-r32-bg-menu="true"',
    "后台运行中 ·",
    "保持后台运行",
    "暂停自动推进",
    "取消当前阶段",
    'data-r32-layout={r32LayoutMode}',
    'data-r32-main="true"',
    'className="r32-workbench-pane"',
    'data-r32-conversation-pane="true"',
    'data-r32-tab="main"',
    'data-r32-tab="chat"',
    'data-r32-tab="roadmap"',
    'data-r32-tab="plan_graph"',
    'data-r32-chat-backbar="true"',
    "← 工作台",
    "对话 · Gemini 发言与里程碑",
    'data-r32-interjection-bar="true"',
    "插话给 Gemini",
    "发送插话",
    "submitInterjection",
    'kind: "user_interjection"',
    "你 · 插话",
    "Gemini · 里程碑",
    "展开摘要",
    "收起摘要",
    "r32-milestone-collapsed",
    "dismissLoopFeedback",
  ]) {
    assert.ok(src.includes(marker), `main.jsx missing R32 marker: ${marker}`);
  }

  assert.match(src, /\.r32-main\.is-deep\.r32-wide\.has-workbench\s*\{[^}]*grid-template-columns:\s*minmax\(420px,\s*56%\)\s+minmax\(340px,\s*44%\)/s);
  assert.match(src, /\.r32-wide\s+\.r32-interjection-bar,\s*\.r32-chat-view\s+\.r32-interjection-bar\s*\{\s*display:\s*none;\s*\}/);
  assert.match(src, /\.r32-interjection-row\s+textarea\s*\{[^}]*min-height:\s*32px;[^}]*max-height:\s*96px;/s);
  assert.match(src, /\.r32-mode-segmented\s*\{[^}]*border-radius:\s*10px;/s);
  assert.match(src, /\.r32-chat-backbar\s*\{[^}]*display:\s*flex;/s);
  assert.match(src, /\.ag-root\[data-ui-rev="r24"\] \.r32-tabs \.r28-btn\s*\{[^}]*min-height:\s*26px;/s);
  assert.match(src, /\.panel\.r28-panel-v2 \.r28-feedback-bar\s*\{[^}]*gap:\s*3px;/s);
  assert.ok(
    src.indexOf("incoming.kind === \"loop_milestone\"") > 0 &&
      src.indexOf("source_event_id") > 0 &&
      src.indexOf("milestone_kind") > 0,
    "milestone dedupe by source_event_id + milestone_kind missing",
  );
  assert.ok(
    !src.includes("r27Active || r27FeatureDisabled || r32R27Expanded"),
    "disabled R27 card must stay hidden in main workbench",
  );
  assert.ok(src.includes("{loopHasActive && (r27Active || r32R27Expanded) ? ("), "R27 active-only render guard missing");
  assert.ok(src.includes("r27FeatureDisabled ? \"无人值守（R27）：已在配置中禁用\""), "R27 disabled fold label missing");
  assert.ok(
    src.includes('{loopDrawerOpen && loopHasActive && loopView !== "chat" && ('),
    "interjection bar must render outside the scrollable drawer",
  );
  assert.ok(
    src.indexOf("data-r32-interjection-bar") < src.indexOf('data-r32-conversation-pane="true"'),
    "interjection bar should live in the workbench pane, not the conversation pane",
  );
  assert.ok(loopR24.includes("data-loop-rev=\"r24\""), "LoopR24 status bar marker missing");
  assert.ok(loopR24.includes("r32-status-bar"), "LoopR24 compact status bar class missing");
  assert.ok(loopR24.includes("suggestedGoal"), "LoopR24 suggested goal chip missing");
});

test("R32 bundle and manifest stay in sync and include R32 runtime markers", () => {
  assert.equal(manifest.bundle_version, CLIENT_BUNDLE_VERSION);
  assert.equal(CLIENT_BUNDLE_VERSION, "r40-req010-20261222-1");
  for (const marker of [
    CLIENT_BUNDLE_VERSION,
    "data-r32-deep-switch",
    "data-r32-switch-bar",
    "data-collab-mode-btn",
    "data-gemini-lead-panel",
    "data-gemini-lead-boss",
    "data-gemini-lead-confirm",
    "data-r32-interjection-bar",
    "data-r32-bg-capsule",
    "data-r32-bg-menu",
    "data-r32-layout",
    "data-r32-main",
    "r32-workbench-pane",
    "r32-conversation-pane",
    "r32-chat-view",
    "loop_milestone",
    "user_interjection",
    "r32-milestone-collapsed",
    "data-r28-view-tab",
    "data-r29-open-graph-tab",
    "data-loop-pending-cta",
  ]) {
    assert.ok(bundle.includes(marker), `bundle.js missing marker: ${marker}`);
  }
});
