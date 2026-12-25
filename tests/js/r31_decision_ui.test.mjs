import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "../..");
const main = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const card = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopDecisionCard.jsx"), "utf8");
const r24 = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopR24.jsx"), "utf8");
const r29 = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopR27R30.jsx"), "utf8");
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");

test("R31 decision card renders options, rationale and explicit local confirmation", () => {
  for (const marker of [
    'data-r31-decision-panel="true"',
    'data-r31-decision-card="true"',
    'data-decision-option={oid}',
    'data-r31-decision-rationale="true"',
    'data-r31-resolve="true"',
    'data-r31-auto-recommend="true"',
    "确认该决策",
    "授权按推荐项执行",
    "仅本地悬浮窗可授权",
    "Agent 无法代替你自动确认或授权自动执行",
  ]) {
    assert.ok(card.includes(marker), `LoopDecisionCard.jsx missing ${marker}`);
  }
  assert.match(card, /autoConfirmArmed/);
  assert.match(card, /type="radio"/);
});

test("R31 main overlay wires resolve and local auto-recommend commands", () => {
  assert.match(main, /import \{ LoopDecisionCard \} from "\.\/loop\/LoopDecisionCard\.jsx"/);
  assert.match(main, /sendLoopScopedCommand\("resolve_decision_point"/);
  assert.match(main, /user_confirmed: true/);
  assert.match(main, /authorize_decision_auto_recommended/);
  assert.match(main, /DECISION_POINT_PENDING/);
  assert.match(main, /decision_points_enabled/);
});

test("R31 roadmap and 2D plan graph surface decision pending/decided badges", () => {
  for (const marker of [
    'data-roadmap-decision-badge={phasePending > 0 ? "pending" : "decided"}',
    "decisionPointsForPhase",
    "重大决策点",
  ]) {
    assert.ok(r24.includes(marker), `LoopR24.jsx missing ${marker}`);
  }
  for (const marker of [
    'data-r31-plan-graph-decisions="true"',
    "待决策 {decisionPending}",
    "已决策 {decisionDecided}",
  ]) {
    assert.ok(r29.includes(marker), `LoopR27R30.jsx missing ${marker}`);
  }
});

test("R31 built overlay bundle includes decision card markers", () => {
  for (const marker of [
    "data-r31-decision-panel",
    "data-r31-decision-card",
    "data-r31-resolve",
    "data-r31-auto-recommend",
    "authorize_decision_auto_recommended",
    "resolve_decision_point",
    "data-r31-plan-graph-decisions",
  ]) {
    assert.ok(bundle.includes(marker), `bundle.js missing ${marker}`);
  }
});
