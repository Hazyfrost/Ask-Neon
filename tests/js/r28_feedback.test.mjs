import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  LOOP_ACTION_TIMEOUT_MS,
  MAX_LOOP_ACTION_HISTORY,
  LOOP_FEEDBACK_STORAGE_KEY,
  isReadOnlyLoopAction,
  createClientActionId,
  createPendingActionEntry,
  buildLoopActionExtra,
  normalizeLoopAckFeedback,
  makeTimeoutFeedback,
  appendLoopActionHistory,
  updateLoopActionHistory,
  shouldAcceptStateRev,
  nextLoopStateRev,
  summarizeLoopNotification,
  loadLoopActionHistory,
  saveLoopActionHistory,
} from "../../ui/overlay/src/loop/action_feedback.mjs";
import {
  R28_PANEL_DEFAULT_WIDTH,
  R28_PANEL_DEFAULT_HEIGHT,
  R28_PANEL_MIN_WIDTH,
  R28_PANEL_MIN_HEIGHT,
  R28_PANEL_MAX_DEFAULT_WIDTH,
  R28_PANEL_MAX_DEFAULT_HEIGHT,
  R28_PANEL_STORAGE_KEY,
  R28_VIEWPORT_MARGIN,
  R28_INDEPENDENT_MAX_WIDTH,
  R28_INDEPENDENT_MAX_HEIGHT,
  clampR28PanelSize,
  resizeR28PanelRect,
  computeR28PanelRect,
  loadR28PanelSize,
  saveR28PanelSize,
} from "../../ui/overlay/src/loop/loop_view_model.mjs";
import { CLIENT_BUNDLE_VERSION } from "../../ui/overlay/src/bundle_version.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");

function mockStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
    removeItem(key) {
      map.delete(key);
    },
    dump() {
      return Object.fromEntries(map.entries());
    },
  };
}

test("R28 action feedback helpers: pending -> success/failed/timeout", () => {
  assert.equal(LOOP_ACTION_TIMEOUT_MS, 15000);
  assert.equal(MAX_LOOP_ACTION_HISTORY, 20);
  assert.ok(isReadOnlyLoopAction("get_state"));
  assert.ok(isReadOnlyLoopAction("get_plan_graph"));
  assert.ok(isReadOnlyLoopAction("plan_review_list"));
  assert.equal(isReadOnlyLoopAction("confirm_order"), false);
  assert.equal(isReadOnlyLoopAction("plan_review_run"), false);

  const id1 = createClientActionId("confirm_order", 1700000000000, 0.123456);
  const id2 = createClientActionId("confirm_order", 1700000000000, 0.123456);
  assert.equal(id1, id2);
  assert.match(id1, /^act-confirm_order-[0-9a-z]+-[0-9a-z]{6}$/);
  const weird = createClientActionId("bad action/name", 1700000000000, 0.5);
  assert.match(weird, /^act-bad_action_name-/);

  const extra = buildLoopActionExtra("confirm_order", {
    order_id: "ord_1",
    undefined_field: undefined,
    phase_id: "ph_1",
  });
  assert.equal(extra.order_id, "ord_1");
  assert.equal(extra.phase_id, "ph_1");
  assert.equal("undefined_field" in extra, false);
  assert.ok(extra.client_action_id);
  const extraWithId = buildLoopActionExtra("confirm_order", { client_action_id: "act-explicit" });
  assert.equal(extraWithId.client_action_id, "act-explicit");

  const pending = createPendingActionEntry({
    client_action_id: "act-1",
    action: "confirm_order",
    extra: { order_id: "ord_1" },
    created_at: 1000,
    timeoutMs: 5000,
  });
  assert.equal(pending.status, "pending");
  assert.equal(pending.timeout_at, 6000);
  assert.deepEqual(pending.extra, { order_id: "ord_1" });

  const success = normalizeLoopAckFeedback(
    {
      type: "overlay_command_ack",
      ack: {
        ok: true,
        client_action_id: "act-success",
        action: "confirm_order",
        result_code: "OK",
        summary: "订单 ord_1 已确认并开始执行",
        next_step: "等待阶段执行与验证",
        order_id: "ord_1",
        phase_id: "ph_1",
        state_rev: 12,
      },
    },
    { now: 2000 }
  );
  assert.equal(success.status, "success");
  assert.equal(success.ok, true);
  assert.equal(success.client_action_id, "act-success");
  assert.equal(success.action, "confirm_order");
  assert.equal(success.result_code, "OK");
  assert.equal(success.summary, "订单 ord_1 已确认并开始执行");
  assert.equal(success.next_step, "等待阶段执行与验证");
  assert.equal(success.order_id, "ord_1");
  assert.equal(success.phase_id, "ph_1");
  assert.equal(success.state_rev, 12);
  assert.equal(success.error_detail, "");
  assert.equal(success.reason, "");
  assert.equal(success.retryable, false);
  assert.equal(success.updated_at, 2000);

  const failed = normalizeLoopAckFeedback(
    {
      type: "overlay_command_ack",
      ok: false,
      client_action_id: "act-fail",
      action: "confirm_order",
      result_code: "ORDER_REQUIRED",
      error_detail: "order_id is required",
      reason: "ORDER_REQUIRED",
      summary: "缺少订单，无法确认",
      next_step: "请先暂存订单后重试",
      state_rev: 9,
      retryable: false,
    },
    { now: 3000 }
  );
  assert.equal(failed.status, "failed");
  assert.equal(failed.ok, false);
  assert.equal(failed.result_code, "ORDER_REQUIRED");
  assert.equal(failed.error_detail, "order_id is required");
  assert.equal(failed.reason, "ORDER_REQUIRED");
  assert.equal(failed.next_step, "请先暂存订单后重试");
  assert.equal(failed.state_rev, 9);
  assert.equal(failed.retryable, false);

  const nestedError = normalizeLoopAckFeedback({
    ok: false,
    action: "start_loop",
    error: { code: "SESSION_REQUIRED", message: "session missing", detail: "no active session" },
  });
  assert.equal(nestedError.result_code, "SESSION_REQUIRED");
  assert.equal(nestedError.reason, "SESSION_REQUIRED");
  assert.equal(nestedError.error_detail, "no active session");
  assert.equal(nestedError.retryable, true);

  const timeout = makeTimeoutFeedback(
    { client_action_id: "act-slow", action: "start_loop" },
    4000
  );
  assert.equal(timeout.status, "timeout");
  assert.equal(timeout.ok, false);
  assert.equal(timeout.result_code, "CLIENT_TIMEOUT");
  assert.equal(timeout.retryable, true);
  assert.equal(timeout.updated_at, 4000);
  assert.match(timeout.summary, /操作超时/);
  assert.match(timeout.error_detail, /15 秒/);
});

test("R28 action history keeps newest-first, updates in place, caps at 20 and persists", () => {
  let history = [];
  for (let i = 1; i <= 25; i += 1) {
    history = appendLoopActionHistory(history, {
      client_action_id: `act-${i}`,
      action: "get_state",
      status: "success",
    });
  }
  assert.equal(history.length, 20);
  assert.equal(history[0].client_action_id, "act-25");
  assert.equal(history[19].client_action_id, "act-6");

  const updated = appendLoopActionHistory(history, {
    client_action_id: "act-25",
    status: "failed",
    summary: "updated",
  });
  assert.equal(updated.length, 20);
  assert.equal(updated[0].status, "failed");
  assert.equal(updated[0].summary, "updated");

  const history2 = updateLoopActionHistory(updated, "act-24", {
    status: "timeout",
    error_detail: "timed out",
  });
  assert.equal(history2.length, 20);
  assert.equal(history2.find((x) => x.client_action_id === "act-24").status, "timeout");
  assert.equal(history2.find((x) => x.client_action_id === "act-24").action, "get_state");

  const storage = mockStorage();
  assert.equal(saveLoopActionHistory(history, storage), true);
  const raw = JSON.parse(storage.getItem(LOOP_FEEDBACK_STORAGE_KEY));
  assert.equal(raw.length, 20);
  assert.equal(loadLoopActionHistory(storage).length, 20);

  const corrupt = mockStorage({ [LOOP_FEEDBACK_STORAGE_KEY]: "{not-json" });
  assert.deepEqual(loadLoopActionHistory(corrupt), []);
  const nonArray = mockStorage({ [LOOP_FEEDBACK_STORAGE_KEY]: JSON.stringify({ ok: true }) });
  assert.deepEqual(loadLoopActionHistory(nonArray), []);

  const custom = mockStorage();
  assert.equal(saveLoopActionHistory([{ client_action_id: "x" }], custom, "custom-key"), true);
  assert.equal(loadLoopActionHistory(custom, "custom-key")[0].client_action_id, "x");
  assert.deepEqual(loadLoopActionHistory(null), []);
  assert.equal(saveLoopActionHistory([], null), false);
});

test("R28 state_rev monotonic guard and background notification summary", () => {
  assert.equal(shouldAcceptStateRev(5, 4), false);
  assert.equal(shouldAcceptStateRev(5, 5), true);
  assert.equal(shouldAcceptStateRev(5, 6), true);
  assert.equal(shouldAcceptStateRev(0, 3), true);
  assert.equal(shouldAcceptStateRev(5, 0), true);
  assert.equal(shouldAcceptStateRev(undefined, 2), true);

  assert.equal(nextLoopStateRev(5, 4), 5);
  assert.equal(nextLoopStateRev(0, 3), 3);
  assert.equal(nextLoopStateRev(3, 9), 9);
  assert.equal(nextLoopStateRev(7, 0), 7);

  const note = summarizeLoopNotification({
    type: "loop_notification",
    event_kind: "plan_review_completed",
    level: "warning",
    title: "方案挑毛病审查完成",
    message: "发现 1 条高风险问题",
    action_hint: "查看审查报告并决定采纳或忽略",
    loop_run_id: "loop_1",
    phase_id: "ph_1",
    order_id: "ord_1",
    review_id: "rev_1",
    state_rev: 31,
    created_at: 1700000000000,
  });
  assert.equal(note.kind, "plan_review_completed");
  assert.equal(note.level, "warning");
  assert.equal(note.title, "方案挑毛病审查完成");
  assert.equal(note.summary, "发现 1 条高风险问题");
  assert.equal(note.action_hint, "查看审查报告并决定采纳或忽略");
  assert.equal(note.loop_run_id, "loop_1");
  assert.equal(note.phase_id, "ph_1");
  assert.equal(note.order_id, "ord_1");
  assert.equal(note.review_id, "rev_1");
  assert.equal(note.state_rev, 31);
  assert.equal(note.created_at, 1700000000000);
  assert.equal("auto_open" in note, false);
});

test("R28 panel sizing v2 defaults, bounds, maximize, resize and persistence", () => {
  assert.ok(R28_PANEL_DEFAULT_WIDTH >= 420 && R28_PANEL_DEFAULT_WIDTH <= 480);
  assert.ok(R28_PANEL_DEFAULT_HEIGHT >= 640 && R28_PANEL_DEFAULT_HEIGHT <= 720);
  assert.ok(R28_PANEL_MIN_WIDTH <= R28_PANEL_DEFAULT_WIDTH);
  assert.ok(R28_PANEL_MIN_HEIGHT <= R28_PANEL_DEFAULT_HEIGHT);
  assert.ok(R28_PANEL_MAX_DEFAULT_WIDTH >= R28_PANEL_DEFAULT_WIDTH);
  assert.ok(R28_PANEL_MAX_DEFAULT_HEIGHT >= R28_PANEL_DEFAULT_HEIGHT);
  assert.equal(R28_VIEWPORT_MARGIN, 16);
  assert.equal(R28_PANEL_STORAGE_KEY, "ag-advisor-panel-size-v2");

  assert.deepEqual(clampR28PanelSize({}, { width: 1280, height: 900 }), {
    width: 456,
    height: 680,
  });
  assert.deepEqual(clampR28PanelSize({ width: 100, height: 100 }, { width: 1280, height: 900 }), {
    width: 420,
    height: 640,
  });
  assert.deepEqual(clampR28PanelSize({ width: 5000, height: 5000 }, { width: 1440, height: 960 }), {
    width: 1408,
    height: 928,
  });
  const tiny = clampR28PanelSize({}, { width: 360, height: 480 });
  assert.ok(tiny.width <= 360 - R28_VIEWPORT_MARGIN * 2);
  assert.ok(tiny.height <= 480 - R28_VIEWPORT_MARGIN * 2);

  assert.deepEqual(
    resizeR28PanelRect({ width: 456, height: 680 }, { dx: 100, dy: -100 }, { width: 1280, height: 900 }),
    { width: 556, height: 640 }
  );
  assert.deepEqual(
    resizeR28PanelRect({ width: 456, height: 680 }, { dx: 200, dy: 300 }, { width: 1280, height: 900 }),
    { width: 656, height: 900 - 32 }
  );

  const maxRect = computeR28PanelRect({
    size: { width: 456, height: 680 },
    viewport: { width: 1600, height: 1000 },
    maximized: true,
  });
  assert.equal(maxRect.maximized, true);
  assert.equal(maxRect.placement, "center");
  assert.equal(maxRect.width, R28_INDEPENDENT_MAX_WIDTH);
  assert.equal(maxRect.height, R28_INDEPENDENT_MAX_HEIGHT);
  assert.equal(maxRect.left, Math.round((1600 - R28_INDEPENDENT_MAX_WIDTH) / 2));
  assert.equal(maxRect.top, Math.round((1000 - R28_INDEPENDENT_MAX_HEIGHT) / 2));

  const smallMax = computeR28PanelRect({
    size: { width: 456, height: 680 },
    viewport: { width: 400, height: 500 },
    maximized: true,
  });
  assert.equal(smallMax.width, 400 - 32);
  assert.equal(smallMax.height, 500 - 32);
  assert.ok(smallMax.left >= R28_VIEWPORT_MARGIN);
  assert.ok(smallMax.top >= R28_VIEWPORT_MARGIN);

  const below = computeR28PanelRect({
    x: 300,
    y: 100,
    size: { width: 456, height: 680 },
    viewport: { width: 1280, height: 900 },
  });
  assert.equal(below.placement, "below");
  assert.equal(below.maximized, false);
  assert.equal(below.width, 456);
  assert.equal(below.height, 680);
  assert.equal(below.top, 148);
  assert.equal(below.left, 292);
  assert.equal(below.maxHeight, 900 - 148 - 16);

  const above = computeR28PanelRect({
    x: 300,
    y: 800,
    size: { width: 456, height: 680 },
    viewport: { width: 1280, height: 900 },
  });
  assert.equal(above.placement, "above");
  assert.equal(above.bottom, 148);
  assert.equal(above.width, 456);
  assert.equal(above.height, 680);
  assert.equal(above.maxHeight, 900 - 148 - 16);

  const storage = mockStorage();
  assert.equal(saveR28PanelSize(storage, { width: 470, height: 700 }), true);
  assert.deepEqual(JSON.parse(storage.getItem(R28_PANEL_STORAGE_KEY)), {
    width: 470,
    height: 700,
  });
  assert.deepEqual(loadR28PanelSize(storage), { width: 470, height: 700 });

  const corrupt = mockStorage({ [R28_PANEL_STORAGE_KEY]: "{bad" });
  assert.deepEqual(loadR28PanelSize(corrupt), { width: 456, height: 680 });
  assert.deepEqual(loadR28PanelSize(null), { width: 456, height: 680 });
  assert.equal(saveR28PanelSize(null, { width: 470, height: 700 }), false);
});

test("R28-R30 overlay UI markers, CSS fix and rebuilt bundle contract", () => {
  const mainSrc = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
  const r27r30Src = fs.readFileSync(path.join(root, "ui/overlay/src/loop/LoopR27R30.jsx"), "utf8");
  const manifest = JSON.parse(
    fs.readFileSync(path.join(root, "daemon/static/overlay/manifest.json"), "utf8")
  );
  const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");

  // R28 fixed drawer sizing, toolbar, feedback bar + history + notification banner.
  assert.match(mainSrc, /data-r28-panel-v2="true"/);
  assert.match(mainSrc, /data-r28-drawer-toolbar/);
  assert.match(mainSrc, /data-r28-maximize-toggle/);
  assert.match(mainSrc, /data-r29-open-graph/);
  assert.equal(/\.loop-drawer\s*\{[^}]*max-height:\s*330px/s.test(mainSrc), false);
  assert.match(mainSrc, /summarizeLoopNotification/);
  assert.match(mainSrc, /nextLoopStateRev/);
  for (const marker of [
    "data-r28-feedback",
    "data-r28-feedback-action",
    "data-r28-feedback-order",
    "data-r28-feedback-phase",
    "data-r28-feedback-summary",
    "data-r28-feedback-next",
    "data-r28-feedback-retry",
    "data-r28-feedback-refresh",
    "data-r28-feedback-dismiss",
    "data-r28-feedback-history",
    "data-r28-history-item",
  ]) {
    assert.ok(r27r30Src.includes(marker), `missing R28 marker: ${marker}`);
  }

  // R27/R29/R30 optional panels in overlay component.
  for (const marker of [
    "data-r27-autonomy-panel",
    "data-r27-local-only",
    "data-r27-autonomy-toggle",
    "data-r27-action=\"pause\"",
    "data-r27-action=\"resume\"",
    "data-r27-action=\"enable\"",
    "data-r27-action=\"cancel\"",
    "data-r27-action=\"revoke\"",
    "data-r29-plan-graph",
    "data-r29-export-svg",
    "data-r29-override-toggle",
    "data-r29-pan-surface",
    "data-r29-graph-transform",
    "data-r30-plan-review=\"true\"",
    "data-r30-reviewer-kind",
    "data-r30-reviewer-role",
    "data-r30-reviewer-provider",
    "data-r30-review-trigger",
    "data-r30-review-cancel",
    "data-r30-review-refresh",
    "data-r30-review-list",
    "data-r30-review-readonly",
    "data-r30-current-decision",
    "data-r30-finding-id",
    "data-r30-review-decision=\"adopted\"",
    "data-r30-review-decision=\"dismissed\"",
  ]) {
    assert.ok(r27r30Src.includes(marker), `missing R27-R30 marker: ${marker}`);
  }

  // Built bundle and manifest are in sync and carry the compiled UI markers.
  assert.equal(manifest.bundle_version, CLIENT_BUNDLE_VERSION);
  assert.ok(bundle.includes(CLIENT_BUNDLE_VERSION));
  for (const marker of [
    "data-r28-feedback",
    "data-r27-autonomy-panel",
    "data-r29-plan-graph",
    "data-r30-plan-review",
  ]) {
    assert.ok(bundle.includes(marker), `bundle missing marker: ${marker}`);
  }
});
