import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  buildRoadmapNodes,
  derivePrimaryLoopAction,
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
  PANEL_SIZE_STORAGE_KEY,
  R24_PANEL_MIN_WIDTH,
  R24_PANEL_MIN_HEIGHT,
  R24_PANEL_DEFAULT_WIDTH,
  RECONNECT_BACKOFF_MS,
} from "../../ui/overlay/src/loop/loop_view_model.mjs";
import { CLIENT_BUNDLE_VERSION } from "../../ui/overlay/src/bundle_version.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "../..");
const mainSrc = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const r24Src = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopR24.jsx"), "utf8");
const tokensCss = fs.readFileSync(path.join(root, "ui/shared/design_tokens.css"), "utf8");
const manifest = JSON.parse(
  fs.readFileSync(path.join(root, "daemon/static/overlay/manifest.json"), "utf8")
);
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");

function basePhase(seq, overrides = {}) {
  return {
    phase_id: `ph_${seq}`,
    phase_seq: seq,
    title: `Phase ${seq}`,
    objective: `Objective ${seq}`,
    state: "PLANNED",
    mode_hint: "A",
    risk_level: "low",
    allowed_files: ["app.py"],
    acceptance_criteria: ["tests pass"],
    attempt_count: 0,
    depends_on: [],
    ...overrides,
  };
}

function baseLoop(overrides = {}) {
  return {
    loop_run_id: "loop_test",
    loop: { loop_run_id: "loop_test", status: "RUNNING", root_goal: "Ship feature" },
    roadmap: {
      roadmap_id: "rm_1",
      version: 2,
      status: "draft",
      approved_by_user: false,
      snapshot_hash: "snap_abc",
      root_goal: "Ship feature",
    },
    phases: [basePhase(1)],
    current_phase_id: "ph_1",
    plan_gate_task: { verdict: "PASS", review_state: "READY" },
    release_arm: { armed: false, expired: false },
    blocking: [],
    ...overrides,
  };
}

test("R24 deterministic roadmap nodes: fixed 3-line algorithm projection, no AI summary", () => {
  const state = {
    phases: [
      basePhase(2, {
        phase_id: "ph_2",
        title: "Second",
        state: "PLANNED",
        depends_on: [1],
        allowed_files: ["z.py", "a.py"],
        attempt_count: 2,
      }),
      basePhase(1, {
        phase_id: "ph_1",
        title: "First",
        state: "PHASE_ACCEPTED",
        objective: "Do first",
        allowed_files: ["b.py", "a.py"],
      }),
    ],
  };
  const nodes = buildRoadmapNodes(state);
  assert.equal(nodes.length, 2);
  assert.deepEqual(
    nodes.map((n) => n.phase_id),
    ["ph_1", "ph_2"]
  );
  const first = nodes[0];
  assert.equal(first.lines.length, 3);
  assert.equal(first.line1, "阶段 P1 · First · 已验收");
  assert.equal(first.line2, "目标：Do first");
  assert.match(first.line3, /范围：2 个文件 · 风险：low · 验收项：1 项 · 尝试 0 次/);
  assert.deepEqual(first.allowed_files, ["a.py", "b.py"]);
  assert.equal(first.blocked, false);
  assert.equal("summary" in first, false);
  assert.equal("ai_summary" in first, false);

  const second = nodes[1];
  assert.equal(second.lines.length, 3);
  assert.equal(second.blocked, false, "dependency P1 accepted must satisfy P2");
  assert.equal(second.dependencies[0].satisfied, true);
  assert.equal(second.attempt_count, 2);

  const blocked = buildRoadmapNodes({
    phases: [basePhase(1), basePhase(2, { depends_on: [1] })],
  });
  assert.equal(blocked[1].blocked, true);
  assert.deepEqual(blocked[1].blocked_by, ["等待阶段 P1 验收"]);

  const missing = buildRoadmapNodes({ phases: [basePhase(2, { depends_on: [99] })] });
  assert.equal(missing[0].blocked, true);
  assert.match(missing[0].blocked_by[0], /依赖阶段 P99 不存在/);
});

test("R24 single primary action never offers parallel approve/release/accept", () => {
  assert.equal(
    derivePrimaryLoopAction(null, { collabMode: "daily", deepLoopEnabled: true }).kind,
    "switch_deep"
  );
  const start = derivePrimaryLoopAction(null, { collabMode: "deep", deepLoopEnabled: true });
  assert.equal(start.kind, "start_loop");
  assert.equal(start.requiresInput, "loopGoal");

  const noRoadmap = derivePrimaryLoopAction(
    { loop_run_id: "loop_1", loop: { loop_run_id: "loop_1" } },
    { collabMode: "deep" }
  );
  assert.equal(noRoadmap.kind, "wait_roadmap");

  const noGate = derivePrimaryLoopAction(
    baseLoop({ plan_gate_task: { verdict: "", review_state: "PENDING_TRIGGER" } })
  );
  assert.equal(noGate.kind, "review_plan");

  const block = derivePrimaryLoopAction(
    baseLoop({ plan_gate_task: { verdict: "BLOCK", review_state: "READY" } })
  );
  assert.equal(block.kind, "review_plan");
  assert.match(block.hint, /BLOCK/);

  const stale = derivePrimaryLoopAction(
    baseLoop({ plan_gate_task: { verdict: "STALE", review_state: "READY" } })
  );
  assert.equal(stale.kind, "review_plan");
  assert.match(stale.hint, /STALE/);

  const pass = derivePrimaryLoopAction(baseLoop());
  assert.equal(pass.kind, "approve_and_release");
  assert.equal(pass.label, "批准并放行");
  assert.equal(pass.requiresModal, true);
  assert.equal(pass.modalStep, "CONFIRM_PLAN_AND_RELEASE");
  assert.equal(pass.unique, true);

  const warn = derivePrimaryLoopAction(
    baseLoop({ plan_gate_task: { verdict: "WARN", review_state: "READY" } })
  );
  assert.equal(warn.kind, "approve_and_release");

  const approvedBase = baseLoop({
    roadmap: {
      roadmap_id: "rm_1",
      version: 2,
      status: "approved",
      approved_by_user: true,
      snapshot_hash: "snap_abc",
    },
  });

  const armed = derivePrimaryLoopAction(
    baseLoop({
      ...approvedBase,
      release_arm: { armed: true, expired: false, expires_at: "2026-12-19T12:00:00Z" },
    })
  );
  assert.equal(armed.kind, "cancel_release_arm");

  const staged = derivePrimaryLoopAction(
    baseLoop({
      ...approvedBase,
      phases: [
        basePhase(1, {
          state: "ORDER_STAGED",
          latest_order: { order_id: "ord_1", status: "staged" },
        }),
      ],
    })
  );
  assert.equal(staged.kind, "approve_and_release");
  assert.match(staged.hint, /放行当前待确认工单并开始执行/);

  const testsPassed = derivePrimaryLoopAction(
    baseLoop({ ...approvedBase, phases: [basePhase(1, { state: "TESTS_PASSED" })] })
  );
  assert.equal(testsPassed.kind, "request_diff_gate");
  assert.equal(testsPassed.modalStep, "CONFIRM_DIFF_GATE");

  const accept = derivePrimaryLoopAction(
    baseLoop({ ...approvedBase, phases: [basePhase(1, { state: "WAIT_USER_ACCEPT" })] })
  );
  assert.equal(accept.kind, "accept_phase");
  assert.equal(accept.modalStep, "CONFIRM_ACCEPT_PHASE");

  const executing = derivePrimaryLoopAction(
    baseLoop({ ...approvedBase, phases: [basePhase(1, { state: "EXECUTING" })] })
  );
  assert.equal(executing.kind, "wait");

  const done = derivePrimaryLoopAction(
    baseLoop({ ...approvedBase, phases: [basePhase(1, { state: "PHASE_ACCEPTED" })] })
  );
  assert.equal(done.kind, "seal_loop");

  const offline = derivePrimaryLoopAction(baseLoop(), { connected: false });
  assert.equal(offline.disabled, true);
  assert.match(offline.hint, /连接恢复后可用/);
});

test("R24 confirm stage gating prevents skipping to later approval/acceptance steps", () => {
  const blocked = baseLoop({ plan_gate_task: { verdict: "BLOCK", review_state: "READY" } });
  assert.equal(canEnterConfirmStep("IDLE", blocked), true);
  assert.equal(canEnterConfirmStep("CONFIRM_PLAN_AND_RELEASE", blocked), false);
  assert.equal(canEnterConfirmStep("CONFIRM_PLAN_AND_RELEASE", baseLoop()), true);

  const approved = baseLoop({
    roadmap: {
      roadmap_id: "rm_1",
      version: 2,
      status: "approved",
      approved_by_user: true,
    },
    phases: [basePhase(1, { state: "TESTS_PASSED" })],
  });
  assert.equal(canEnterConfirmStep("CONFIRM_PLAN_AND_RELEASE", approved), true);
  assert.equal(canEnterConfirmStep("CONFIRM_DIFF_GATE", approved), true);
  assert.equal(canEnterConfirmStep("CONFIRM_ACCEPT_PHASE", approved), false);

  const waiting = baseLoop({
    ...approved,
    phases: [basePhase(1, { state: "WAIT_USER_ACCEPT" })],
  });
  assert.equal(canEnterConfirmStep("CONFIRM_DIFF_GATE", waiting), false);
  assert.equal(canEnterConfirmStep("CONFIRM_ACCEPT_PHASE", waiting), true);
  assert.equal(canEnterConfirmStep("CONFIRM_ACCEPT_PHASE", null), false);
});

test("R24 approval and acceptance summaries expose only human-review essentials", () => {
  const highRisk = baseLoop({
    plan_gate_task: { verdict: "WARN", review_state: "READY" },
    phases: [
      basePhase(1, {
        state: "ORDER_STAGED",
        risk_level: "high",
        allowed_files: ["auth.py", "app.py"],
        latest_order: { order_id: "ord_9", status: "staged", mode: "A" },
      }),
    ],
  });
  const ap = buildApprovalSummary(highRisk);
  assert.equal(ap.roadmapId, "rm_1");
  assert.equal(ap.expectedVersion, 2);
  assert.equal(ap.expectedSnapshotHash, "snap_abc");
  assert.equal(ap.planGateVerdict, "WARN");
  assert.equal(ap.planGatePassed, true);
  assert.equal(ap.warn, true);
  assert.equal(ap.highRisk, true);
  assert.equal(ap.needsHighRiskAck, true);
  assert.equal(ap.hasStagedOrder, true);
  assert.equal(ap.stagedOrder.order_id, "ord_9");
  assert.equal(ap.fileCount, 2);
  assert.deepEqual(ap.allowedFiles, ["app.py", "auth.py"]);
  assert.equal(ap.goal, "Ship feature");

  const acceptance = baseLoop({
    roadmap: {
      roadmap_id: "rm_1",
      version: 2,
      status: "approved",
      approved_by_user: true,
    },
    phases: [
      basePhase(1, {
        state: "WAIT_USER_ACCEPT",
        risk_level: "med",
        acceptance_criteria: ["criterion A"],
        latest_report: {
          report_id: "rep_1",
          status: "passed",
          attempt_no: 2,
          l1_l2_l3_status: { l1_passed: true, l2_passed: true, l3_passed: false },
          diff_stat: { added_lines: 12, deleted_lines: 3, files: 2 },
          changed_files: [{ path: "app.py", status: "M", added_lines: 10, deleted_lines: 2 }],
          l3_diff: { new_regressions: 2, still_failing: 1, missing_tests: 0, flaky_tests: 1 },
          diff_gate_verdict: "PASS",
        },
      }),
    ],
  });
  const acc = buildAcceptanceSummary(acceptance);
  assert.equal(acc.phaseId, "ph_1");
  assert.equal(acc.ready, true);
  assert.equal(acc.canAccept, true);
  assert.equal(acc.canReject, true);
  assert.equal(acc.l1Passed, true);
  assert.equal(acc.l3Passed, false);
  assert.equal(acc.l3Label, "未通过");
  assert.equal(acc.diffGateVerdict, "PASS");
  assert.deepEqual(acc.diffStat, { added: 12, deleted: 3, files: 2 });
  assert.equal(acc.changedFiles.length, 1);
  assert.ok(acc.warnings.includes("L3 未通过"));
  assert.ok(acc.warnings.includes("L3 新增回归 2 项"));
  assert.ok(acc.warnings.includes("仍有 1 项测试未通过"));
  assert.ok(acc.warnings.includes("不稳定测试 1 项"));
  assert.deepEqual(acc.acceptanceCriteria, ["criterion A"]);
});

test("R24 connection tri-state distinguishes online / WS-auth failure / offline", () => {
  const online = describeConnectionState({ connection: "online", healthz: "ok", authOk: true });
  assert.equal(online.tone, "online");
  assert.equal(online.statusText, "在线");

  const pending = describeConnectionState({
    connection: "connecting",
    healthz: "ok",
    authOk: false,
    wsFailures: 0,
  });
  assert.equal(pending.tone, "connecting");
  assert.notEqual(pending.statusText, "Daemon 离线");

  const authTimeout = describeConnectionState({
    connection: "offline",
    healthz: "ok",
    authOk: false,
    authTimedOut: true,
    authError: "AUTH_TIMEOUT",
  });
  assert.equal(authTimeout.tone, "warn");
  assert.equal(authTimeout.label, "鉴权超时");
  assert.equal(authTimeout.statusText, "WS/鉴权异常");
  assert.match(authTimeout.detail, /AUTH_TIMEOUT/);

  const wsBroken = describeConnectionState({
    connection: "connecting",
    healthz: "ok",
    wsFailures: 3,
  });
  assert.equal(wsBroken.tone, "warn");
  assert.equal(wsBroken.label, "WS 异常");

  const offline = describeConnectionState({ connection: "offline", healthz: "offline" });
  assert.equal(offline.tone, "offline");
  assert.equal(offline.label, "Daemon 离线");
  assert.equal(offline.statusText, "Daemon 离线");

  const stale = describeConnectionState({
    connection: "online",
    healthz: "ok",
    authOk: true,
    bundleStale: true,
  });
  assert.match(stale.upgradeHint, /刷新悬浮窗/);
});

test("R24 reconnect backoff and eye-friendly resizable persisted panel geometry", () => {
  assert.equal(nextReconnectDelay(0, { jitterRatio: 0 }), RECONNECT_BACKOFF_MS[0]);
  assert.equal(nextReconnectDelay(1, { jitterRatio: 0 }), 2000);
  assert.equal(nextReconnectDelay(2, { jitterRatio: 0 }), 5000);
  assert.equal(nextReconnectDelay(3, { jitterRatio: 0 }), 10000);
  assert.equal(nextReconnectDelay(99, { jitterRatio: 0 }), 10000);
  assert.equal(nextReconnectDelay(0, { jitterRatio: 0.2, random: () => 0 }), 800);
  assert.equal(nextReconnectDelay(0, { jitterRatio: 0.2, random: () => 1 }), 1200);

  const viewport = { width: 1280, height: 800 };
  assert.deepEqual(clampPanelSize({ width: 100, height: 50 }, viewport), {
    width: R24_PANEL_MIN_WIDTH,
    height: R24_PANEL_MIN_HEIGHT,
  });
  assert.deepEqual(clampPanelSize({ width: 5000, height: 5000 }, viewport), {
    width: 1248,
    height: 768,
  });
  assert.deepEqual(clampPanelSize({}, viewport), {
    width: R24_PANEL_DEFAULT_WIDTH,
    height: 576,
  });
  assert.deepEqual(resizePanelRect({ width: 440, height: 600 }, { dx: 60, dy: -40 }, viewport), {
    width: 500,
    height: 560,
  });
  assert.deepEqual(resizePanelRect({ width: 440, height: 600 }, { dx: -9999, dy: -9999 }, viewport), {
    width: R24_PANEL_MIN_WIDTH,
    height: R24_PANEL_MIN_HEIGHT,
  });

  const below = computeResizedPanelRect({ x: 120, y: 40, size: { width: 440, height: 600 }, viewport });
  assert.equal(below.placement, "below");
  assert.ok(below.left >= 16);
  assert.ok(below.top >= 16);
  assert.ok(below.height <= below.maxHeight);

  const above = computeResizedPanelRect({
    x: 1000,
    y: 700,
    size: { width: 440, height: 600 },
    viewport,
  });
  assert.equal(above.placement, "above");
  assert.ok(above.left >= 16 && above.left + above.width <= 1280 - 16);
  assert.ok(above.bottom >= 16);

  const map = new Map();
  const storage = {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, v),
  };
  assert.equal(savePanelSize(storage, { width: 520, height: 640 }), true);
  assert.ok(map.has(PANEL_SIZE_STORAGE_KEY));
  const loaded = loadPanelSize(storage);
  assert.deepEqual(loaded, { width: 520, height: 640 });
  map.set(PANEL_SIZE_STORAGE_KEY, "not-json");
  const fallback = loadPanelSize(storage);
  assert.ok(fallback.width >= R24_PANEL_MIN_WIDTH);
  assert.equal(loadPanelSize({ getItem: () => { throw new Error("blocked"); } }).width > 0, true);
  assert.equal(savePanelSize({ setItem: () => { throw new Error("blocked"); } }, {}), false);
});

test("R24/R25 overlay source and built bundle expose minimal R24 surface with legacy fallback", () => {
  assert.equal(manifest.bundle_version, CLIENT_BUNDLE_VERSION);
  assert.ok(mainSrc.includes("data-ui-rev={uiRev}"));
  assert.ok(mainSrc.includes("r24-drawer"));
  assert.ok(mainSrc.includes('data-loop-rev="r24"'));
  assert.ok(mainSrc.includes('uiRev === "legacy"'));
  assert.ok(mainSrc.includes('changeUiRev("legacy")'));
  assert.ok(mainSrc.includes("r24-resize-handle"));
  assert.ok(mainSrc.includes("onPanelResizePointerDown"));
  assert.ok(mainSrc.includes("probeDaemonHealthz"));
  assert.ok(mainSrc.includes("checkBundleVersion"));
  assert.ok(mainSrc.includes("AUTH_TIMEOUT"));
  assert.ok(mainSrc.includes("nextReconnectDelay"));

  assert.ok(mainSrc.includes("LoopR24StatusBar"));
  assert.ok(mainSrc.includes("LoopR24PrimaryCard"));
  assert.ok(mainSrc.includes("LoopR24RoadmapView"));
  assert.ok(mainSrc.includes("LoopR24ConfirmModal"));
  assert.ok(mainSrc.includes("LoopR24Advanced"));
  assert.ok(mainSrc.includes('sendLoopCommand("approve_and_release"'));
  assert.ok(mainSrc.includes('sendLoopCommand("cancel_release_arm"'));
  assert.ok(mainSrc.includes('sendLoopCommand("cancel_phase_authorization"'));
  assert.ok(mainSrc.includes("data-loop-m3"));
  assert.ok(mainSrc.includes("data-loop-timeline-query"));
  assert.ok(mainSrc.includes("data-loop-gc-modal"));

  assert.ok(r24Src.includes('data-loop-pending-cta="true"'));
  assert.ok(r24Src.includes('data-loop-roadmap="true"'));
  assert.ok(r24Src.includes("aria-expanded={expanded}"));
  assert.ok(r24Src.includes("data-confirm-step={step}"));
  assert.ok(r24Src.includes("审批与放行已合并为一次本地确认"));
  assert.ok(r24Src.includes("← 返回上一步"));
  assert.ok(r24Src.includes("打回修正"));
  assert.ok(r24Src.includes("收起完整信息"));
  assert.ok(r24Src.includes("更多 / 高级"));
  assert.ok(r24Src.includes("算法生成"));

  // R24 surface renders a single primary action handler (no parallel trio).
  const primaryBlock = r24Src.slice(
    r24Src.indexOf('className="r24-primary-actions"'),
    r24Src.indexOf("export function LoopR24RoadmapView")
  );
  assert.equal((primaryBlock.match(/onAction && onAction\(action\)/g) || []).length, 1);
  assert.equal(primaryBlock.includes("approve_roadmap"), false);
  assert.equal(primaryBlock.includes("confirm_order"), false);
  assert.equal(primaryBlock.includes("request_diff_gate"), false);
  assert.equal(primaryBlock.includes("accept_phase"), false);

  assert.ok(tokensCss.includes('[data-ui-rev="r24"]'));
  assert.ok(tokensCss.includes("--r24-surface"));
  assert.ok(tokensCss.includes("--r24-text-secondary"));

  for (const marker of [
    "data-ui-rev",
    "r24-drawer",
    "approve_and_release",
    "cancel_release_arm",
    "cancel_phase_authorization",
    "data-loop-rev",
    "r24-advanced",
    "data-confirm-step",
    "data-loop-pending-cta",
    "data-loop-roadmap",
    "ag-advisor-ui-rev",
    CLIENT_BUNDLE_VERSION,
  ]) {
    assert.ok(bundle.includes(marker), `bundle.js missing ${marker}`);
  }
});
