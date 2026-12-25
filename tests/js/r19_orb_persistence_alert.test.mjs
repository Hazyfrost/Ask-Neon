import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  ORB_PULSE_MS,
  ORB_UNREAD_STORAGE_PREFIX,
  unreadStorageKey,
  clampUnreadCount,
  formatUnreadBadge,
  computeOrbCommState,
  orbAriaLabel,
  loadUnreadCount,
  saveUnreadCount,
} from "../../ui/overlay/src/overlay_logic.mjs";

const ROOT = path.resolve(fileURLToPath(new URL("../../", import.meta.url)));

function readRepo(rel) {
  return fs.readFileSync(path.join(ROOT, rel), "utf8");
}

function makeStorage() {
  const map = new Map();
  return {
    map,
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      map.set(k, String(v));
    },
  };
}

test("R19 unread badge formatting and clamp", () => {
  assert.equal(ORB_PULSE_MS, 1000);
  assert.equal(clampUnreadCount(-1), 0);
  assert.equal(clampUnreadCount("abc"), 0);
  assert.equal(clampUnreadCount(150), 99);
  assert.equal(formatUnreadBadge(0), null);
  const one = formatUnreadBadge(1);
  assert.equal(one.dot, true);
  assert.equal(one.label, "");
  assert.equal(one.count, 1);
  const nine = formatUnreadBadge(9);
  assert.equal(nine.dot, false);
  assert.equal(nine.label, "9");
  const many = formatUnreadBadge(12);
  assert.equal(many.label, "9+");
  assert.match(many.aria, /12/);
});

test("R19 per-session unread storage isolation and cap", () => {
  assert.equal(unreadStorageKey({}), null);
  assert.equal(unreadStorageKey({ advisor_session_id: " adv-a " }), `${ORB_UNREAD_STORAGE_PREFIX}adv-a`);
  assert.equal(unreadStorageKey({ ag_session_id: "ag-b" }), `${ORB_UNREAD_STORAGE_PREFIX}ag-b`);
  const storage = makeStorage();
  const a = { advisor_session_id: "adv-a" };
  const b = { advisor_session_id: "adv-b" };
  saveUnreadCount(a, 3, storage);
  saveUnreadCount(b, 200, storage);
  assert.equal(loadUnreadCount(a, storage), 3);
  assert.equal(loadUnreadCount(b, storage), 99);
  saveUnreadCount(a, 0, storage);
  assert.equal(loadUnreadCount(a, storage), 0);
  assert.equal(loadUnreadCount(b, storage), 99);
  assert.equal(loadUnreadCount(a, null), 0);
});

test("R19 storage errors degrade safely", () => {
  const brokenGet = { getItem() { throw new Error("denied"); } };
  const brokenSet = { setItem() { throw new Error("denied"); } };
  assert.equal(loadUnreadCount({ advisor_session_id: "x" }, brokenGet), 0);
  assert.doesNotThrow(() => saveUnreadCount({ advisor_session_id: "x" }, 5, brokenSet));
});

test("R19 comm state and aria label reflect collaboration status", () => {
  assert.equal(computeOrbCommState({ connection: "offline", streaming: true }), "offline");
  assert.equal(computeOrbCommState({ bridgeConnected: false }), "offline");
  assert.equal(computeOrbCommState({ streaming: true }), "communicating");
  assert.equal(computeOrbCommState({ queued: true }), "communicating");
  assert.equal(computeOrbCommState({ orbState: "reading_files" }), "communicating");
  assert.equal(computeOrbCommState({ orbState: "pending_review" }), "communicating");
  assert.equal(computeOrbCommState({ orbState: "idle" }), "idle");
  assert.match(orbAriaLabel({ commState: "communicating", unread: 4 }), /4/);
  assert.match(orbAriaLabel({ commState: "offline", unread: 0 }), /离线/);
});

test("R19 overlay source keeps orb persistent, non-intrusive alerts, and self-healing mount", () => {
  const src = readRepo("ui/overlay/src/main.jsx");
  for (const needle of [
    "overlay_mark_read",
    "data-comm={orbCommState}",
    "data-alert=",
    "data-pulsing=",
    "data-unread-count={unread}",
    "data-unread-badge=\"true\"",
    "orb-pulse",
    "agOrbShakeFlash 1000ms",
    "prefers-reduced-motion: reduce",
    "OverlayErrorBoundary",
    "ensureMounted",
    "setInterval(ensureMounted, 2000)",
    "window.__AG_ADVISOR_MOUNT__ = ensureMounted",
  ]) {
    assert.ok(src.includes(needle), `main.jsx missing ${needle}`);
  }
  assert.ok(!src.includes("setHidden(true)"), "orb must never be hidden");
  assert.ok(!src.includes("{hidden ? ("), "legacy edge-tab replacement must be removed");
});

test("R19 loader watchdog and built bundle expose recovery + alert paths", () => {
  const loader = readRepo("daemon/static/overlay/loader.js");
  for (const needle of [
    "ensureOverlayAlive",
    "setInterval(ensureOverlayAlive, 2500)",
    "window.__AG_ADVISOR_MOUNT__",
    "ag-advisor-root",
  ]) {
    assert.ok(loader.includes(needle), `loader.js missing ${needle}`);
  }
  const bundle = readRepo("daemon/static/overlay/bundle.js");
  for (const needle of ["orb-pulse", "overlay_mark_read", "data-comm", "orb-fallback"]) {
    assert.ok(bundle.includes(needle), `bundle missing ${needle}`);
  }
});
