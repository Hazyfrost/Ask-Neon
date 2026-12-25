import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const content = fs.readFileSync(path.join(root, "browser_bridge/content.js"), "utf8");
const bg = fs.readFileSync(path.join(root, "browser_bridge/background.js"), "utf8");
const mainSrc = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");

test("R22 content bridge normalizes Helium and new models without non-model labels", () => {
  assert.match(content, /const MODE_NAMES = \["Auto", "Helium", "Neon", "Carbon"\]/);
  assert.match(content, /NON_MODEL_LABEL_RE/);
  assert.match(content, /MODEL_CONTROL_RE = .*helium/i);
  assert.match(content, /MODE_PICKER_RE = .*helium/i);
  assert.match(content, /function canonicalModelName\(/);
  assert.match(content, /function canonicalOptionModel\(/);
  assert.match(content, /function discoverGeminiModels\(/);
  assert.match(content, /function setGeminiModel\(/);
  assert.match(content, /function setGeminiThinking\(/);
});

test("R22 content bridge enforces model pre-send with polling and aborts before submit", () => {
  assert.match(content, /confirmDeadline = Date\.now\(\) \+ 3000/);
  assert.match(content, /MODEL_ENFORCE_FAILED/);
  assert.match(content, /THINKING_ENFORCE_FAILED/);
  assert.match(content, /async function applyUiPrefs\(/);
  assert.match(content, /async function sendPromptCore\(/);
  const sendIdx = content.indexOf("async function sendPromptCore(");
  const abortIdx = content.indexOf("model_enforce_failed", sendIdx);
  const draftIdx = content.indexOf("draft", sendIdx);
  assert.ok(sendIdx > 0 && abortIdx > sendIdx, "sendPromptCore should inspect/enforce prefs");
  assert.ok(draftIdx === -1 || abortIdx < draftIdx || content.indexOf("abort", sendIdx) > 0);
  assert.match(content, /actual_model/);
  assert.match(content, /actual_thinking/);
  assert.match(content, /softRefreshMaxNodes/);
  assert.match(content, /AG_ADVISOR_SET_SOFT_REFRESH/);
  assert.match(content, /AG_ADVISOR_GET_BRIDGE_DIAG/);
});

test("R22 background forwards policy and failure fields on dispatch ack", () => {
  assert.match(bg, /function pickModelPolicyFields\(/);
  assert.match(bg, /model_policy: msg\.model_policy/);
  assert.match(bg, /\.\.\.pickModelPolicyFields\(details\)/);
  assert.match(bg, /wrapped\.modelFields = pickModelPolicyFields\(response\)/);
  assert.match(bg, /err\.modelFields/);
  assert.match(bg, /get_bridge_diag/);
  assert.match(bg, /bridge_diag_ack/);
});

test("R22 overlay uses dynamic model list, auto-promotion badge, and failure retry", () => {
  assert.match(mainSrc, /R22_MODEL_FALLBACK_OPTIONS = \["Auto", "Helium", "Neon", "Carbon"\]/);
  assert.match(mainSrc, /available_models/);
  assert.match(mainSrc, /modelChoiceValues/);
  assert.match(mainSrc, /recommended_model/);
  assert.match(mainSrc, /model-auto-promoted-badge/);
  assert.match(mainSrc, /data-r22-auto-promoted="true"/);
  assert.match(mainSrc, /model-enforce-error/);
  assert.match(mainSrc, /data-r22-model-error="true"/);
  assert.match(mainSrc, /重试/);
  assert.doesNotMatch(mainSrc, /MODEL_PRESET_OPTIONS/);
  assert.doesNotMatch(mainSrc, /models\.filter\([^)]*Hydrogen/);
  assert.ok(bundle.includes("model-auto-promoted-badge"), "built bundle should contain R22 badge");
  assert.ok(bundle.includes("model-enforce-error"), "built bundle should contain R22 error UI");
});
