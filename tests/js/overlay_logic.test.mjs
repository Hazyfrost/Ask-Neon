import test from "node:test";
import assert from "node:assert/strict";
import {
  USE_CUSTOM_SELECT,
  nextOptionIndex,
  computeSelectPlacement,
  clampOrbToViewport,
  canAutoCollapsePanel,
  shouldClosePanelOnShellMode,
  classifyOverlayPointerDown,
  clampMenuPosition,
  computeOrbToastPlacement,
  blockedQueueNoticeKey,
} from "../../ui/overlay/src/overlay_logic.mjs";

test("custom select flag defaults on for rollback path", () => {
  assert.equal(USE_CUSTOM_SELECT, true);
});

test("nextOptionIndex wraps and supports Home/End", () => {
  assert.equal(nextOptionIndex(-1, 3, "ArrowDown"), 0);
  assert.equal(nextOptionIndex(2, 3, "ArrowDown"), 0);
  assert.equal(nextOptionIndex(0, 3, "ArrowUp"), 2);
  assert.equal(nextOptionIndex(-1, 3, "ArrowUp"), 2);
  assert.equal(nextOptionIndex(1, 3, "Home"), 0);
  assert.equal(nextOptionIndex(0, 3, "End"), 2);
  assert.equal(nextOptionIndex(1, 0, "ArrowDown"), -1);
  assert.equal(nextOptionIndex(5, 3, "Tab"), -1);
});

test("computeSelectPlacement auto-flips upward near bottom edge", () => {
  const below = computeSelectPlacement({
    buttonRect: { top: 100, bottom: 130 },
    menuHeight: 160,
    viewportHeight: 800,
  });
  assert.equal(below.openUp, false);
  assert.ok(below.maxHeight >= 160);
  const above = computeSelectPlacement({
    buttonRect: { top: 740, bottom: 770 },
    menuHeight: 160,
    viewportHeight: 800,
  });
  assert.equal(above.openUp, true);
  assert.ok(above.maxHeight >= 160);
});

test("clampOrbToViewport keeps orb within bounds and handles small viewports", () => {
  assert.deepEqual(clampOrbToViewport(-50, -20, 1280, 800), { x: 6, y: 6 });
  assert.deepEqual(clampOrbToViewport(5000, 5000, 1280, 800), { x: 1232, y: 752 });
  assert.deepEqual(clampOrbToViewport(100, 100, 30, 30), { x: 6, y: 6 });
  const custom = clampOrbToViewport(2, 2, 400, 300, 22, 22, 8);
  assert.deepEqual(custom, { x: 8, y: 8 });
});

test("canAutoCollapsePanel respects every guard", () => {
  assert.equal(canAutoCollapsePanel({}), true);
  assert.equal(canAutoCollapsePanel({ openDropdownId: "model" }), false);
  assert.equal(canAutoCollapsePanel({ isPointerInside: true }), false);
  assert.equal(canAutoCollapsePanel({ hasFocusWithin: true }), false);
  assert.equal(canAutoCollapsePanel({ isDragging: true }), false);
  assert.equal(canAutoCollapsePanel({ isPinned: true }), false);
});

test("shouldClosePanelOnShellMode only closes on pwa_shell edge without dropdown", () => {
  assert.equal(shouldClosePanelOnShellMode({ prevMode: "overlay_proxy", nextMode: "pwa_shell" }), true);
  assert.equal(
    shouldClosePanelOnShellMode({ prevMode: "overlay_proxy", nextMode: "pwa_shell", openDropdownId: "model" }),
    false
  );
  assert.equal(shouldClosePanelOnShellMode({ prevMode: "pwa_shell", nextMode: "pwa_shell" }), false);
  assert.equal(shouldClosePanelOnShellMode({ prevMode: "pwa_shell", nextMode: "overlay_proxy" }), false);
  assert.equal(shouldClosePanelOnShellMode({ prevMode: "overlay_proxy", nextMode: "overlay_proxy" }), false);
});

test("classifyOverlayPointerDown separates host-retargeted events from page clicks", () => {
  const host = { id: "ag-advisor-root" };
  const retargeted = classifyOverlayPointerDown({
    target: host,
    host,
    composedPath: [host, {}, {}],
  });
  assert.equal(retargeted.retargetedToHost, true);
  assert.equal(retargeted.insidePanel, false);
  assert.equal(classifyOverlayPointerDown({ target: host, host }).retargetedToHost, true);

  const pageTarget = { closest: () => null };
  const external = classifyOverlayPointerDown({
    target: pageTarget,
    host,
    composedPath: [pageTarget, {}],
  });
  assert.equal(external.retargetedToHost, false);
  assert.equal(external.insidePanel, false);
  assert.equal(external.insideSelect, false);
  assert.equal(external.insideMenu, false);

  const panelTarget = { closest: () => null };
  const selectOption = { closest: (sel) => (sel === ".overlay-select" ? {} : null) };
  const panelEl = { contains: (t) => t === panelTarget || t === selectOption };
  const emptyEl = { contains: () => false };
  const selectHit = classifyOverlayPointerDown({ target: selectOption, panel: panelEl, orb: emptyEl });
  assert.equal(selectHit.insidePanel, true);
  assert.equal(selectHit.insideSelect, true);
  assert.equal(selectHit.insideOrb, false);

  const menuTarget = { closest: (sel) => (sel === ".menu" ? {} : null) };
  const menuHit = classifyOverlayPointerDown({ target: menuTarget, panel: panelEl, orb: emptyEl });
  assert.equal(menuHit.insidePanel, false);
  assert.equal(menuHit.insideMenu, true);

  const orbEl = { contains: (t) => t === panelTarget };
  const orbHit = classifyOverlayPointerDown({ target: panelTarget, panel: emptyEl, orb: orbEl });
  assert.equal(orbHit.insideOrb, true);
  assert.equal(orbHit.insidePanel, false);
});

test("clampMenuPosition keeps tall context menus inside the viewport", () => {
  const fitted = clampMenuPosition({ x: 850, y: 270, width: 250, height: 618, viewportW: 1100, viewportH: 720, margin: 8 });
  assert.deepEqual(fitted, { x: 842, y: 94 });
  const alreadyInside = clampMenuPosition({ x: 300, y: 120, width: 250, height: 300, viewportW: 1100, viewportH: 720, margin: 8 });
  assert.deepEqual(alreadyInside, { x: 300, y: 120 });
  const oversize = clampMenuPosition({ x: -20, y: -10, width: 250, height: 900, viewportW: 1100, viewportH: 720, margin: 8 });
  assert.deepEqual(oversize, { x: 8, y: 8 });
});

test("computeOrbToastPlacement anchors a bubble near the orb and flips sides", () => {
  const right = computeOrbToastPlacement({ orbX: 100, orbY: 200, viewportW: 1100, viewportH: 720 });
  assert.equal(right.side, "right");
  assert.equal(right.left, 154);
  assert.equal(right.right, null);
  assert.equal(right.top, 221);
  assert.equal(right.maxWidth, 300);
  const left = computeOrbToastPlacement({ orbX: 1000, orbY: 700, viewportW: 1100, viewportH: 720 });
  assert.equal(left.side, "left");
  assert.equal(left.left, null);
  assert.equal(left.right, 112);
  assert.equal(left.top, 690);
  assert.ok(left.maxWidth >= 72 && left.maxWidth <= 300);
  const tiny = computeOrbToastPlacement({ orbX: 4, orbY: 4, viewportW: 180, viewportH: 120 });
  assert.equal(tiny.top, 30);
  assert.ok(tiny.maxWidth >= 72);
});

test("blockedQueueNoticeKey dedupes the same blocking turn and changes on new turn", () => {
  const base = {
    switched: true,
    blocked_by_other_session: true,
    blocking_session_id: "adv_a",
    active_turn: { turn_id: "turn_1" },
  };
  assert.equal(blockedQueueNoticeKey(base), "blocked:adv_a:turn_1");
  assert.equal(blockedQueueNoticeKey({ ...base, active_turn: { turn_id: "turn_2" } }), "blocked:adv_a:turn_2");
  assert.equal(blockedQueueNoticeKey({ ...base, active_turn: null, queue_state: { active_turn: { turn_id: "turn_3" } } }), "blocked:adv_a:turn_3");
  assert.equal(blockedQueueNoticeKey({ ...base, switched: false }), "");
  assert.equal(blockedQueueNoticeKey({ ...base, blocked_by_other_session: false }), "");
  assert.equal(blockedQueueNoticeKey({ ...base, blocking_session_id: "" }), "");
});
