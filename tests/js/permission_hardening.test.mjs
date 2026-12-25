import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const source = fs.readFileSync(path.join(root, "browser_bridge/content.js"), "utf8");

const HOOK_CODE = `
  globalThis.__AG_TEST_HOOKS__ = {
    scanPermissionPrompt,
    answerPermission,
    findPermissionPrompt,
    analyzePermissionContainer,
    collectPermissionButtons,
    extractDeepText,
    extractReadableText,
    extractAnswer,
    normalizeToolName,
    extractPermissionTool,
    classifyPermissionButton,
    isPermissionActionLabel,
    permissionPromptFingerprint,
    sendPermissionClosedPayload,
    getActivePermission: () => activePermission,
    getPermissionClickFailures: () => permissionClickFailures,
    getPermissionResolveHistory: () => permissionResolveHistory,
    setAdvisorSession: (v) => { advisorSessionId = v; },
    setTracking: (v) => { tracking = v; },
    resetPermissionState: () => {
      activePermission = null;
      permissionCounter = 0;
      lastPermissionSeenAt = 0;
      permissionMissingSince = 0;
      permissionMissingKey = "";
      permissionResolveHistory.clear();
      permissionClickFailures.clear();
    },
  };
`;

const lastClose = source.lastIndexOf("})();");
assert.ok(lastClose > 0, "content.js should end with IIFE close");
const patchedSource = source.slice(0, lastClose) + HOOK_CODE + source.slice(lastClose);

function textNode(text) {
  return {
    nodeType: 3,
    nodeValue: text,
    textContent: text,
    childNodes: [],
  };
}

function makeElement(opts = {}) {
  const attrs = new Map(Object.entries(opts.attrs || {}));
  const el = {
    nodeType: opts.nodeType ?? 1,
    tagName: String(opts.tagName || "DIV").toUpperCase(),
    id: opts.id || "",
    isConnected: opts.isConnected !== false,
    disabled: Boolean(opts.disabled),
    innerText: opts.innerText ?? "",
    textContent: opts.textContent ?? "",
    value: opts.value ?? "",
    childNodes: opts.childNodes || [],
    shadowRoot: opts.shadowRoot || null,
    previousElementSibling: opts.previousElementSibling || null,
    parentElement: opts.parentElement || null,
    parentNode: opts.parentNode || null,
    className: opts.className || "",
    _attrs: attrs,
    _visible: opts.visible !== false,
    _rect: opts.rect || { width: 120, height: 24 },
    _clickHandler: opts.onClick || null,
    _clickCount: 0,
    _selectorChildren: opts.selectorChildren || null,
    _queryHandler: opts.querySelectorAll || null,
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    setAttribute(name, val) {
      attrs.set(name, String(val));
    },
    removeAttribute(name) {
      attrs.delete(name);
    },
    closest(selector) {
      if (opts.inAdvisorRoot && selector === "#ag-advisor-root") return {};
      if (typeof opts.closest === "function") return opts.closest(selector);
      return null;
    },
    matches(selector) {
      if (typeof opts.matches === "function") return opts.matches(selector);
      return false;
    },
    getBoundingClientRect() {
      return this._rect;
    },
    click() {
      this._clickCount += 1;
      if (this._clickHandler) this._clickHandler(this);
    },
    contains(other) {
      if (!other) return false;
      if (other === this) return true;
      if (this.childNodes.some((c) => c === other || (c && typeof c.contains === "function" && c.contains(other)))) {
        return true;
      }
      if (this.shadowRoot && this.shadowRoot.childNodes) {
        return this.shadowRoot.childNodes.some(
          (c) => c === other || (c && typeof c.contains === "function" && c.contains(other))
        );
      }
      return false;
    },
    querySelectorAll(selector) {
      if (this._selectorChildren && this._selectorChildren[selector]) {
        return this._selectorChildren[selector];
      }
      if (this._queryHandler) return this._queryHandler(selector);
      return [];
    },
    querySelector(selector) {
      const list = this.querySelectorAll(selector);
      return list && list.length ? list[0] : null;
    },
    appendChild(child) {
      this.childNodes.push(child);
      if (child && typeof child === "object") child.parentNode = this;
      return child;
    },
    addEventListener() {},
    removeEventListener() {},
  };
  for (const child of el.childNodes) {
    if (child && typeof child === "object" && !child.parentNode) child.parentNode = el;
  }
  return el;
}

function makePrompt({ toolDisplay = "propose ag directive", labels = ["不允许", "允许一次", "始终允许"], onClick = null } = {}) {
  const promptText = `要允许 Gemini 使用“${toolDisplay}”吗？ ${labels.join(" ")}`;
  const container = makeElement({
    tagName: "DIV",
    attrs: { role: "dialog" },
    innerText: promptText,
    textContent: promptText,
  });
  const buttons = labels.map((label) => {
    const btn = makeElement({
      tagName: "BUTTON",
      innerText: label,
      textContent: label,
    });
    btn._clickHandler = () => {
      if (onClick) onClick({ label, button: btn, container });
    };
    return btn;
  });
  container._selectorChildren = { 'button, [role="button"]': buttons };
  return { container, buttons };
}

function createHarness() {
  const sent = [];
  const prompts = [];
  let mockNow = 1760000000000;
  let fastTimers = false;
  const pendingTimers = [];

  class TestDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(mockNow);
      else super(...args);
    }
    static now() {
      return mockNow;
    }
  }

  const sandbox = {
    console,
    URL,
    URLSearchParams,
    TextEncoder,
    TextDecoder,
    Promise,
    Date: TestDate,
    XPathResult: { ORDERED_NODE_SNAPSHOT_TYPE: 7 },
    location: {
      href: "https://gemini.google.com/app/testchat123",
      pathname: "/app/testchat123",
      hostname: "gemini.google.com",
      origin: "https://gemini.google.com",
      reload() {},
    },
    navigator: {
      userAgent: "node-test",
      standalone: false,
      permissions: { query: () => Promise.resolve({ state: "granted" }) },
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
    localStorage: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
    MutationObserver: class {
      observe() {}
      disconnect() {}
      takeRecords() {
        return [];
      }
    },
    chrome: {
      runtime: {
        sendMessage(payload) {
          sent.push(payload);
          if (payload && payload.type === "bridge_permission_prompt") {
            const p = payload.payload || {};
            return Promise.resolve({ ok: true, request_id: p.request_id, duplicate: false });
          }
          return Promise.resolve({ ok: true });
        },
        onMessage: { addListener() {} },
        getURL: (p) => `chrome-extension://test/${p}`,
        lastError: null,
      },
      storage: {
        local: {
          get(keys, cb) {
            if (typeof cb === "function") cb({});
            return Promise.resolve({});
          },
          set(obj, cb) {
            if (typeof cb === "function") cb();
            return Promise.resolve();
          },
        },
        onChanged: { addListener() {} },
      },
    },
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}), text: async () => "" }),
    getComputedStyle(el) {
      if (el && el._visible === false) {
        return { display: "none", visibility: "hidden", opacity: "0" };
      }
      return { display: "block", visibility: "visible", opacity: "1" };
    },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener() {},
    removeEventListener() {},
    setTimeout(fn, ms, ...args) {
      if (fastTimers) return setTimeout(fn, Math.min(Math.max(0, Number(ms) || 0), 2), ...args);
      pendingTimers.push({ fn, ms, args });
      return pendingTimers.length;
    },
    clearTimeout() {},
    setInterval() {
      return 0;
    },
    clearInterval() {},
    requestAnimationFrame(fn) {
      return setTimeout(fn, 0);
    },
    cancelAnimationFrame() {},
  };

  const document = {
    documentElement: makeElement({ tagName: "HTML" }),
    body: makeElement({ tagName: "BODY" }),
    head: makeElement({ tagName: "HEAD" }),
    addEventListener() {},
    removeEventListener() {},
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return prompts.slice();
    },
    getElementById() {
      return null;
    },
    createElement(tag) {
      return makeElement({ tagName: tag });
    },
    evaluate() {
      return { snapshotLength: 0, snapshotItem() { return null; } };
    },
  };
  sandbox.document = document;
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;

  vm.createContext(sandbox);
  vm.runInContext(patchedSource, sandbox, { filename: "browser_bridge/content.js" });
  fastTimers = true;

  const hooks = sandbox.__AG_TEST_HOOKS__;
  assert.ok(hooks, "test hooks should be installed");
  hooks.setAdvisorSession("adv_js_perm_test");

  return {
    hooks,
    sent,
    prompts,
    makePrompt,
    makeElement,
    textNode,
    now: () => mockNow,
    advanceNow: (ms) => {
      mockNow += ms;
    },
    reset: () => {
      hooks.resetPermissionState();
      prompts.length = 0;
      sent.length = 0;
      hooks.setTracking(null);
    },
  };
}

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 5));
}

let sharedHarness = null;
function freshHarness() {
  if (!sharedHarness) sharedHarness = createHarness();
  sharedHarness.reset();
  return sharedHarness;
}

test("extractDeepText/extractAnswer preserve code blocks and shadowRoot text and skip permission popup text", () => {
  const h = freshHarness();
  const codeBlock = h.makeElement({
    tagName: "CODE-BLOCK",
    innerText: "",
    textContent: "",
    childNodes: [h.textNode("const answer = 42;\nconsole.log(answer);")],
  });
  const shadowHost = h.makeElement({ tagName: "CUSTOM-CODE", innerText: "", textContent: "" });
  shadowHost.shadowRoot = {
    nodeType: 11,
    childNodes: [h.textNode("shadow_code_line")],
  };
  const answerRoot = h.makeElement({
    tagName: "MESSAGE-CONTENT",
    innerText: "",
    textContent: "",
    childNodes: [h.textNode("real answer"), codeBlock, shadowHost],
  });
  const popupText = "要允许 Gemini 使用“propose ag directive”吗？ 不允许 允许一次 始终允许";
  const popupRoot = h.makeElement({
    tagName: "MESSAGE-CONTENT",
    innerText: popupText,
    textContent: popupText,
  });
  const assistant = h.makeElement({ tagName: "MODEL-RESPONSE" });
  assistant.querySelectorAll = (selector) => {
    if (selector.includes("message-content")) return [answerRoot, popupRoot];
    return [];
  };

  const deep = h.hooks.extractDeepText(answerRoot, 0);
  assert.match(deep, /real answer/);
  assert.match(deep, /const answer = 42;/);
  assert.match(deep, /shadow_code_line/);

  const readable = h.hooks.extractReadableText(answerRoot);
  assert.match(readable, /const answer = 42;/);
  assert.match(readable, /shadow_code_line/);

  const answer = h.hooks.extractAnswer(assistant, "");
  assert.match(answer, /real answer/);
  assert.match(answer, /const answer = 42;/);
  assert.match(answer, /shadow_code_line/);
  assert.doesNotMatch(answer, /要允许 Gemini 使用/);
  assert.doesNotMatch(answer, /不允许/);
});

test("permission prompt scanning rejects question labels and reuses one request id", async () => {
  const h = freshHarness();
  h.hooks.setTracking({ turnId: "turn_page_hard_js" });
  assert.equal(h.hooks.isPermissionActionLabel("要允许 Gemini 使用“propose ag directive”吗？"), false);
  assert.equal(h.hooks.normalizeToolName("propose ag directive"), "propose_ag_directive");
  assert.equal(h.hooks.classifyPermissionButton("始终允许"), "always_allow");

  const labels = [
    "要允许 Gemini 使用“propose ag directive”吗？",
    "不允许",
    "允许一次",
    "始终允许",
  ];
  const prompt = h.makePrompt({ labels });
  h.prompts.push(prompt.container);

  const info = h.hooks.analyzePermissionContainer(prompt.container);
  assert.ok(info);
  assert.equal(info.tool_name, "propose_ag_directive");
  assert.deepEqual(Array.from(info.buttons.map((b) => b.kind)), ["deny", "allow_once", "always_allow"]);
  assert.equal(info.buttons.length, 3);
  assert.ok(info.fingerprint.includes("propose_ag_directive"));
  assert.ok(info.key.includes(info.fingerprint));
  assert.equal(h.hooks.permissionPromptFingerprint(info), info.fingerprint);

  h.hooks.scanPermissionPrompt();
  await flushMicrotasks();
  const firstPrompts = h.sent.filter((m) => m.type === "bridge_permission_prompt");
  assert.equal(firstPrompts.length, 1);
  const payload = firstPrompts[0].payload;
  assert.equal(payload.advisor_session_id, "adv_js_perm_test");
  assert.equal(payload.tool_name, "propose_ag_directive");
  assert.equal(payload.turn_id, "turn_page_hard_js");
  assert.equal(payload.still_visible, true);
  assert.equal(payload.buttons.length, 3);
  assert.ok(payload.request_id.startsWith("perm_"));
  const active = h.hooks.getActivePermission();
  assert.ok(active);
  assert.equal(active.request_id, payload.request_id);
  assert.equal(active.sent, true);

  h.hooks.scanPermissionPrompt();
  h.hooks.scanPermissionPrompt();
  await flushMicrotasks();
  assert.equal(h.sent.filter((m) => m.type === "bridge_permission_prompt").length, 1);
  assert.equal(h.hooks.getActivePermission().request_id, payload.request_id);
  assert.ok(prompt.buttons.every((b) => b._clickCount === 0), "scanner must never auto-click buttons");
});

test("answerPermission detects still-visible popup and opens circuit breaker after bounded retries", async () => {
  const h = freshHarness();
  h.hooks.setTracking({ turnId: "turn_still_visible" });
  const prompt = h.makePrompt({ labels: ["要允许吗？", "不允许", "允许一次", "始终允许"] });
  h.prompts.push(prompt.container);
  h.hooks.scanPermissionPrompt();
  await flushMicrotasks();
  const active = h.hooks.getActivePermission();
  assert.ok(active);
  const requestId = active.request_id;
  const [questionBtn, denyBtn, allowBtn, alwaysBtn] = prompt.buttons;

  const mismatch = await h.hooks.answerPermission({
    request_id: requestId,
    decision: "deny",
    tool_name: "write_planning_doc",
    chat_url: "https://gemini.google.com/app/testchat123",
  });
  assert.equal(mismatch.ok, false);
  assert.equal(mismatch.code, "PERMISSION_TOOL_MISMATCH");
  assert.ok(prompt.buttons.every((b) => b._clickCount === 0));

  const call = () =>
    h.hooks.answerPermission({
      request_id: requestId,
      decision: "deny",
      tool_name: "propose_ag_directive",
      chat_url: "https://gemini.google.com/app/testchat123",
    });

  const first = await call();
  assert.equal(first.ok, false);
  assert.equal(first.code, "PERMISSION_STILL_VISIBLE");
  assert.equal(first.resolved, false);
  assert.equal(first.still_visible, true);
  assert.equal(first.breaker_open, false);
  assert.equal(first.click_attempts, 1);
  assert.equal(first.clicked_kind, "deny");
  assert.equal(first.clicked_label, "不允许");
  assert.equal(denyBtn._clickCount, 1);
  assert.equal(questionBtn._clickCount, 0);
  assert.equal(allowBtn._clickCount, 0);
  assert.equal(alwaysBtn._clickCount, 0);

  const second = await call();
  assert.equal(second.code, "PERMISSION_STILL_VISIBLE");
  assert.equal(second.breaker_open, false);
  assert.equal(second.click_attempts, 2);
  assert.equal(denyBtn._clickCount, 2);
  assert.equal(questionBtn._clickCount, 0);

  const third = await call();
  assert.equal(third.code, "PERMISSION_STILL_VISIBLE");
  assert.equal(third.breaker_open, true);
  assert.equal(third.click_attempts, 3);
  assert.equal(denyBtn._clickCount, 3);

  const circuitMsgs = h.sent.filter(
    (m) =>
      m.type === "bridge_permission_prompt_resolved" &&
      m.payload &&
      m.payload.reason === "circuit_open"
  );
  assert.equal(circuitMsgs.length, 1);
  assert.equal(circuitMsgs[0].payload.code, "PERMISSION_CIRCUIT_OPEN");
  assert.equal(circuitMsgs[0].payload.ok, false);
  assert.equal(circuitMsgs[0].payload.still_visible, true);
  assert.equal(circuitMsgs[0].payload.request_id, requestId);

  const fourth = await call();
  assert.equal(fourth.ok, false);
  assert.equal(fourth.code, "PERMISSION_BREAKER_OPEN");
  assert.equal(fourth.still_visible, true);
  assert.equal(denyBtn._clickCount, 3, "breaker must prevent further clicks");
  assert.equal(questionBtn._clickCount, 0);

  h.hooks.scanPermissionPrompt();
  assert.equal(denyBtn._clickCount, 3);
});

test("genuine prompt closure clears without granting a decision and successful click resolves", async () => {
  const h = freshHarness();
  h.hooks.setTracking({ turnId: "turn_closure" });
  const prompt1 = h.makePrompt({ labels: ["不允许", "允许一次", "始终允许"] });
  h.prompts.push(prompt1.container);
  h.hooks.scanPermissionPrompt();
  await flushMicrotasks();
  const active1 = h.hooks.getActivePermission();
  assert.ok(active1);
  assert.equal(h.sent.filter((m) => m.type === "bridge_permission_prompt").length, 1);

  // Popup disappears on its own: first missing scan starts the grace window.
  h.prompts.length = 0;
  h.hooks.scanPermissionPrompt();
  assert.equal(h.hooks.getActivePermission().request_id, active1.request_id);
  h.advanceNow(3000);
  h.hooks.scanPermissionPrompt();
  assert.equal(h.hooks.getActivePermission(), null);
  const closedMsgs = h.sent.filter(
    (m) =>
      m.type === "bridge_permission_prompt_resolved" &&
      m.payload &&
      m.payload.reason === "prompt_closed"
  );
  assert.equal(closedMsgs.length, 1);
  assert.equal(closedMsgs[0].payload.ok, true);
  assert.equal(closedMsgs[0].payload.still_visible, false);
  assert.ok(!("decision" in closedMsgs[0].payload), "genuine closure must not claim a decision");
  assert.equal(prompt1.buttons[0]._clickCount, 0);

  // Explicit click that removes the popup resolves the pending request.
  h.hooks.resetPermissionState();
  h.sent.length = 0;
  h.hooks.setTracking({ turnId: "turn_resolve" });
  const prompt2 = h.makePrompt({
    labels: ["不允许", "允许一次", "始终允许"],
    onClick: ({ container }) => {
      const idx = h.prompts.indexOf(container);
      if (idx >= 0) h.prompts.splice(idx, 1);
    },
  });
  h.prompts.push(prompt2.container);
  h.hooks.scanPermissionPrompt();
  await flushMicrotasks();
  const active2 = h.hooks.getActivePermission();
  assert.ok(active2);
  const resolved = await h.hooks.answerPermission({
    request_id: active2.request_id,
    decision: "deny",
    tool_name: "propose_ag_directive",
    chat_url: "https://gemini.google.com/app/testchat123",
  });
  assert.equal(resolved.ok, true);
  assert.equal(resolved.resolved, true);
  assert.equal(resolved.still_visible, false);
  assert.equal(resolved.clicked_kind, "deny");
  assert.equal(resolved.clicked_label, "不允许");
  assert.equal(resolved.request_id, active2.request_id);
  assert.equal(prompt2.buttons[0]._clickCount, 1);
  assert.equal(h.hooks.getActivePermission(), null);
});
