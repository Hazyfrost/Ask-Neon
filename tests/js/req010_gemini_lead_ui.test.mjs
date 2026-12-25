import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  normalizeCollabMode,
  planCollabModeSelect,
  derivePrimaryLoopAction,
  deriveR32LayoutMode,
} from "../../ui/overlay/src/loop/loop_view_model.mjs";
import { isReadOnlyLoopAction } from "../../ui/overlay/src/loop/action_feedback.mjs";
import { CLIENT_BUNDLE_VERSION } from "../../ui/overlay/src/bundle_version.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const src = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");
const manifest = JSON.parse(
  fs.readFileSync(path.join(root, "daemon/static/overlay/manifest.json"), "utf8"),
);

test("REQ-010 normalizeCollabMode preserves daily/deep/gemini_lead aliases", () => {
  assert.equal(normalizeCollabMode("daily"), "daily");
  assert.equal(normalizeCollabMode("deep"), "deep");
  assert.equal(normalizeCollabMode("gemini_lead"), "gemini_lead");
  assert.equal(normalizeCollabMode("gemini-lead"), "gemini_lead");
  assert.equal(normalizeCollabMode("  Gemini Lead "), "gemini_lead");
  assert.equal(normalizeCollabMode("lead"), "gemini_lead");
  assert.equal(normalizeCollabMode(""), "daily");
  assert.equal(normalizeCollabMode(null), "daily");
  assert.equal(normalizeCollabMode("unknown"), "daily");
});

test("REQ-010 planCollabModeSelect handles all third-mode transitions without auto-start or drawer", () => {
  assert.equal(
    planCollabModeSelect({ targetMode: "gemini_lead", currentMode: "gemini_lead" }).action,
    "noop",
  );
  assert.equal(planCollabModeSelect({ targetMode: "daily", currentMode: "daily" }).action, "noop");

  for (const currentMode of ["daily", "deep"]) {
    const enter = planCollabModeSelect({
      targetMode: "gemini_lead",
      currentMode,
      deepLoopEnabled: false,
      draftText: "should not auto start",
    });
    assert.equal(enter.action, "enter_gemini_lead");
    assert.equal(enter.mode, "gemini_lead");
    assert.equal(enter.command, "set_collab_mode");
    assert.deepEqual(enter.payload, { mode: "gemini_lead" });
    assert.equal(enter.openDrawer, false);
    assert.equal(enter.closeDrawer, true);
    assert.equal(enter.fromMode, currentMode);
    assert.equal(enter.clearDraft, undefined);
  }

  const leaveToDaily = planCollabModeSelect({
    targetMode: "daily",
    currentMode: "gemini_lead",
    loopHasActive: true,
  });
  assert.equal(leaveToDaily.action, "leave_background");
  assert.equal(leaveToDaily.mode, "daily");
  assert.deepEqual(leaveToDaily.payload, { mode: "daily" });
  assert.equal(leaveToDaily.keepLoopRunning, true);

  const deepFromGemini = planCollabModeSelect({
    targetMode: "deep",
    currentMode: "gemini_lead",
    draftText: " goal ",
  });
  assert.equal(deepFromGemini.action, "auto_start");
  assert.equal(deepFromGemini.mode, "deep");
  assert.deepEqual(deepFromGemini.payload, {
    mode: "deep",
    auto_start_if_idle: true,
    initial_goal: "goal",
  });
  assert.equal(deepFromGemini.openDrawer, true);
  assert.equal(deepFromGemini.clearDraft, true);
  assert.equal(deepFromGemini.fromMode, "gemini_lead");

  const blocked = planCollabModeSelect({
    targetMode: "deep",
    currentMode: "gemini_lead",
    deepLoopEnabled: false,
  });
  assert.equal(blocked.action, "blocked");
});

test("REQ-010 derivePrimaryLoopAction shows Gemini lead idle even when deep_loop_enabled=false", () => {
  const idle = derivePrimaryLoopAction(null, {
    collabMode: "gemini_lead",
    deepLoopEnabled: false,
  });
  assert.equal(idle.kind, "gemini_lead_idle");
  assert.equal(idle.label, "Gemini 主导中");
  assert.equal(idle.disabled, true);

  const dailyDisabled = derivePrimaryLoopAction(null, {
    collabMode: "daily",
    deepLoopEnabled: false,
  });
  assert.equal(dailyDisabled.kind, "none");
  assert.equal(dailyDisabled.label, "深度合作已禁用");

  const daily = derivePrimaryLoopAction(null, { collabMode: "daily", deepLoopEnabled: true });
  assert.equal(daily.kind, "switch_deep");
  assert.equal(daily.command, "set_collab_mode");

  // Non-deep modes keep the compact standalone layout bucket.
  assert.equal(deriveR32LayoutMode({ width: 1280, collabMode: "gemini_lead" }), "daily");
});

test("REQ-010 directive overlay actions are classified for read-only vs pending tracking", () => {
  assert.equal(isReadOnlyLoopAction("list_directives"), true);
  assert.equal(isReadOnlyLoopAction("get_advisor_lead"), true);
  assert.equal(isReadOnlyLoopAction("confirm_directive"), false);
  assert.equal(isReadOnlyLoopAction("reject_directive"), false);
  assert.equal(isReadOnlyLoopAction("set_collab_mode"), false);
});

test("REQ-010 overlay source exposes three-state selector and local confirmation panel", () => {
  for (const marker of [
    'data-collab-mode={effectiveCollabMode}',
    'data-collab-mode-btn="daily"',
    'data-collab-mode-btn="deep"',
    'data-collab-mode-btn="gemini_lead"',
    'data-gemini-lead-btn="true"',
    'data-gemini-lead-panel="true"',
    'data-gemini-lead-boss="true"',
    "BOSS · Gemini 主导",
    "待本地确认",
    "本地确认放行",
    "confirm_directive",
    "reject_directive",
    "get_advisor_lead",
    "list_directives",
    "Gemini 主导",
    "Hub ",
    "Kill Switch",
    "最近汇报",
  ]) {
    assert.ok(src.includes(marker), `main.jsx missing REQ-010 marker: ${marker}`);
  }
  assert.ok(src.includes("{effectiveCollabMode === \"gemini_lead\" && ("));
  assert.ok(!src.includes("effectiveCollabMode === \"deep\" ? \"is-deep\" : \"is-daily\""));
  assert.ok(
    src.indexOf("data-gemini-lead-panel") < src.indexOf('data-r32-main="true"'),
    "Gemini lead panel should render above the main surface",
  );
});

test("REQ-010 built overlay bundle and manifest are in sync and include Gemini lead markers", () => {
  assert.equal(CLIENT_BUNDLE_VERSION, "r40-req010-20261222-1");
  assert.equal(manifest.bundle_version, CLIENT_BUNDLE_VERSION);
  for (const marker of [
    CLIENT_BUNDLE_VERSION,
    "data-collab-mode-btn",
    "data-gemini-lead-btn",
    "data-gemini-lead-panel",
    "data-gemini-lead-boss",
    "data-gemini-lead-confirm",
    "data-gemini-lead-reject",
    "confirm_directive",
    "reject_directive",
    "list_directives",
    "get_advisor_lead",
  ]) {
    assert.ok(bundle.includes(marker), `bundle.js missing REQ-010 marker: ${marker}`);
  }
});
