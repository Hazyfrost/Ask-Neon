import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import DefaultAGBindingState from "../../browser_bridge/binding_state.js";

const require = createRequire(import.meta.url);
const dir = path.dirname(fileURLToPath(import.meta.url));
const AG = require(path.join(dir, "..", "..", "browser_bridge", "binding_state.js"));

const A = "https://gemini.google.com/app/abc123XYZ";
const B = "https://gemini.google.com/u/0/app/def456UVW";
const C = "https://gemini.google.com/app/ghi789RST";
const A_ALT = "https://gemini.google.com/u/0/app/abc123XYZ";

const INVALID_MSG = "无效 Gemini 对话地址";
const REBIND_MSG =
  "当前标签页已切换到其他 Gemini 对话（如日常对话），已阻止改绑；本会话仍只绑定原对话。";

test("UMD: default import, createRequire and browser global expose the same API", () => {
  assert.equal(typeof AG.BindingStateMachine, "function");
  assert.equal(typeof DefaultAGBindingState.BindingStateMachine, "function");
  assert.equal(DefaultAGBindingState.BindingStateMachine, AG.BindingStateMachine);
  assert.equal(globalThis.AGBindingState, AG);
});

test("evaluateChatUrlBinding matches background.js codes/reasons", () => {
  assert.deepEqual(AG.evaluateChatUrlBinding("s1", "not-a-url"), {
    ok: false,
    code: "INVALID_CHAT_URL",
    message: INVALID_MSG,
  });
  assert.deepEqual(AG.evaluateChatUrlBinding("s1", B, { boundUrl: A, hasTarget: true }), {
    ok: false,
    code: "CHAT_REBIND_BLOCKED",
    message: REBIND_MSG,
  });
  const same = AG.evaluateChatUrlBinding("s1", A_ALT, { boundUrl: A, hasTarget: true });
  assert.equal(same.ok, true);
  assert.equal(same.same_chat, true);
  assert.deepEqual(AG.evaluateChatUrlBinding("s1", A, { boundUrl: null, hasTarget: false }), {
    ok: true,
    ignored: true,
    reason: "session_target_missing",
  });
  assert.deepEqual(
    AG.evaluateChatUrlBinding("s1", A, { boundUrl: null, hasTarget: true, freshBindPending: false }),
    { ok: true, ignored: true, reason: "no_pending_fresh_bind" },
  );
  assert.deepEqual(
    AG.evaluateChatUrlBinding("s1", A, { boundUrl: null, hasTarget: true, freshBindPending: true }),
    { ok: true, fresh: true },
  );
});

test("evaluate: exact bound chat (incl. /u/0/ variant)", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.equal(sm.evaluate(A, A), "bound");
  assert.equal(sm.evaluate(A_ALT, A), "bound");
});

test("evaluate: drifted chat", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.equal(sm.evaluate(B, A), "drifted");
});

test("evaluate: ignored_for_url, then a third URL re-drifts", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.equal(sm.ignoreCurrent(B, A), "ignored_for_url");
  assert.equal(sm.evaluate(B, A), "ignored_for_url");
  assert.equal(sm.evaluate(C, A), "drifted");
});

test("evaluate: non-Gemini / empty / login redirect -> inactive", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.equal(sm.evaluate("", A), "inactive");
  assert.equal(sm.evaluate("https://example.com/app/abc123XYZ", A), "inactive");
  assert.equal(sm.evaluate("https://gemini.google.com/u/0/login", A), "inactive");
  assert.equal(sm.evaluate("https://accounts.google.com/v3/signin", A), "inactive");
});

test("onActivate: drifted target prompts, never auto-navigates", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: B, currentUrl: A }), {
    action: "prompt",
    state: "drifted",
  });
});

test("onActivate: DRAFT_PROTECTED defers and never overwrites the draft", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.deepEqual(
    sm.onActivate({
      boundUrl: A,
      targetUrl: B,
      currentUrl: A,
      deferIfDraft: true,
      draftProtected: true,
    }),
    { action: "defer", state: "deferred_draft" },
  );
});

test("onActivate: ignored URL stays ignored (no explicit return)", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  sm.ignoreForUrl(B, A);
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: B, currentUrl: B }), {
    action: "stay_ignored",
    state: "ignored_for_url",
  });
});

test("returnToBound clears ignore and navigates; third URL drifts again", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  sm.ignoreForUrl(B, A);
  assert.deepEqual(sm.returnToBound(), {
    action: "navigate",
    targetUrl: A,
    clearIgnore: true,
  });
  assert.equal(sm.evaluate(B, A), "drifted");
});

test("onActivate: explicit return-to-bound API navigates and clears ignore", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  sm.ignoreForUrl(B, A);
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: B, explicitReturn: true }), {
    action: "navigate",
    targetUrl: A,
    clearIgnore: true,
  });
  assert.equal(sm.evaluate(B, A), "drifted");
});

test("onActivate: non-Gemini / empty / login target or bound -> inactive noop", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: "", currentUrl: A }), {
    action: "noop",
    state: "inactive",
  });
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: "https://example.com/x", currentUrl: A }), {
    action: "noop",
    state: "inactive",
  });
  assert.deepEqual(
    sm.onActivate({ boundUrl: A, targetUrl: "https://gemini.google.com/u/0/login", currentUrl: A }),
    { action: "noop", state: "inactive" },
  );
  assert.deepEqual(
    sm.onActivate({ boundUrl: A, targetUrl: "https://accounts.google.com/v3/signin", currentUrl: A }),
    { action: "noop", state: "inactive" },
  );
  assert.deepEqual(sm.onActivate({ boundUrl: "", targetUrl: A, currentUrl: A }), {
    action: "noop",
    state: "inactive",
  });
});

test("onActivate: requireVisible with visible===false -> wait", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.deepEqual(
    sm.onActivate({ boundUrl: A, targetUrl: B, requireVisible: true, visible: false }),
    { action: "wait", state: "not_visible" },
  );
  // Priority: visibility gate wins over target==bound.
  assert.deepEqual(
    sm.onActivate({ boundUrl: A, targetUrl: A, requireVisible: true, visible: false }),
    { action: "wait", state: "not_visible" },
  );
});

test("onActivate: target equals bound -> stay", () => {
  const sm = new AG.BindingStateMachine({ boundUrl: A });
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: A, currentUrl: A }), {
    action: "stay",
    state: "bound",
  });
  assert.deepEqual(sm.onActivate({ boundUrl: A, targetUrl: A_ALT }), {
    action: "stay",
    state: "bound",
  });
});
