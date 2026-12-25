"use strict";

// P2b: load the standalone binding-state UMD module (classic service worker).
// Falls back to the inlined helpers below when the module is unavailable.
try { importScripts("binding_state.js"); } catch (e) {}

// Antigravity Advisor - Gemini PWA companion bridge (MV3 service worker).
// Connects to the local daemon loopback port 28799 only (never 28800), keeps a
// role=pwa_bridge WebSocket open, and relays commands between the daemon and
// the Gemini PWA content script.
//
// P0/P1 routing guarantees:
// - Only tabs inside the Gemini PWA window (never normal browser windows) are
//   ever targeted. If no PWA window is available, PWA_WINDOW_NOT_FOUND is
//   reported to the daemon instead of silently falling back to Chrome tabs.
// - Every advisor_session_id is bound 1:1 to a specific Gemini chat URL / tab.
//   No routing or event attribution uses activeAdvisorSessionId as a fallback.
// - All tab navigation/creation is silent (active: false / no focus calls).

const DAEMON_BASE = "http://127.0.0.1:28799";
const DEFAULT_GEM_URL = "https://gemini.google.com/app";
const GEMINI_URL_RE = /^https:\/\/gemini\.google\.com\//i;
const CHAT_ID_RE = /\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{6,})/;
const HEARTBEAT_MS = 20000;
const TAB_TRANSITION_TTL_MS = 45000;
const FRESH_BIND_TTL_MS = 20000;
const DISPATCH_IDEMPOTENCY_MAX = 200;
const DISPATCH_IDEMPOTENCY_STORAGE_KEY = "submittedHandoffKeys";

let ws = null;
let authed = false;
let connecting = false;
let reconnectTimer = null;
let reconnectDelay = 1000;
let heartbeatTimer = null;
let handshakeInfo = null;
let localDaemonToken = "";
let activeAdvisorSessionId = null; // display only; never used for routing
let lastError = "";
let promptCounter = 0;
let pwaWindowId = null;
let shellState = null;
let authRequired = false;
let actionsSync = { advisor_session_id: "", ag_session_id: "", open_actions: [], data_grants: [], shell_visible: false, bridge_connected: false };
let lastShellControlledTabId = null;
let pwaWindowDiag = [];
let storedStateLoaded = false;
let lastDiagKey = "";
let lastDiagSentAt = 0;
let pwaOpChain = Promise.resolve();

const tabSessions = new Map(); // tabId -> advisor_session_id
const sessionTargets = new Map(); // advisor_session_id -> { tabId, windowId, chatUrl }
const tabTransitions = new Map(); // tabId -> { sid, expectedUrl, startedAt }
const pendingChatBinds = new Map(); // advisor_session_id -> gemini_chat_url
const lastBoundSent = new Map(); // advisor_session_id -> gemini_chat_url
const freshBindPending = new Map(); // advisor_session_id -> expiresAt for first-time chat URL binding
const bindErrorThrottle = new Map(); // key -> last reported timestamp
const submittedDispatchKeys = new Map(); // idempotency_key -> { task_id, handoff_id, ts_ms }
let dispatchIdempotencyLoaded = false;

// R16: single active turn lease + daemon bridge epoch guard.
let daemonBridgeEpoch = 0;
let activeTurnLease = null; // { advisor_session_id, ag_session_id, session_nonce, chat_id, turn_id, request_id, retry_of_turn_id, bridge_epoch, allow_create_chat, expected_chat_url, started_at }

function setDaemonBridgeEpoch(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return;
  const next = Math.floor(num);
  if (next !== daemonBridgeEpoch) {
    daemonBridgeEpoch = next;
    activeTurnLease = null;
  }
}

function clearActiveLeaseForTurn(turnId, sid) {
  if (!activeTurnLease) return;
  if (sid && activeTurnLease.advisor_session_id !== sid) return;
  if (!turnId || !activeTurnLease.turn_id || activeTurnLease.turn_id === turnId) {
    activeTurnLease = null;
  }
}

function leaseFieldsFromMsgOrPayload(source) {
  const src = source && typeof source === "object" ? source : {};
  const lease = activeTurnLease;
  const out = {};
  const epoch = Number(src.bridge_epoch);
  if (Number.isFinite(epoch) && epoch >= 0) out.bridge_epoch = Math.floor(epoch);
  else if (lease && Number.isFinite(Number(lease.bridge_epoch))) {
    out.bridge_epoch = Math.floor(Number(lease.bridge_epoch));
  } else if (daemonBridgeEpoch > 0) {
    out.bridge_epoch = daemonBridgeEpoch;
  }
  const nonce = typeof src.session_nonce === "string" ? src.session_nonce.trim().slice(0, 120) : "";
  if (nonce) out.session_nonce = nonce;
  else if (lease && lease.session_nonce) out.session_nonce = lease.session_nonce;
  const requestId = typeof src.request_id === "string" ? src.request_id.trim().slice(0, 120) : "";
  if (requestId) out.request_id = requestId;
  else if (lease && lease.request_id) out.request_id = lease.request_id;
  const retryOf = typeof src.retry_of_turn_id === "string" ? src.retry_of_turn_id.trim().slice(0, 120) : "";
  if (retryOf) out.retry_of_turn_id = retryOf;
  else if (lease && lease.retry_of_turn_id) out.retry_of_turn_id = lease.retry_of_turn_id;
  const chatId = typeof src.chat_id === "string" ? src.chat_id.trim().slice(0, 160) : "";
  if (chatId) out.chat_id = chatId;
  else if (lease && lease.chat_id) out.chat_id = lease.chat_id;
  const eventSeq = Number(src.event_seq);
  if (Number.isFinite(eventSeq) && eventSeq > 0) out.event_seq = Math.floor(eventSeq);
  if (typeof src.model === "string" && src.model.trim()) out.model = src.model.trim().slice(0, 80);
  if (typeof src.thinking_level === "string" && src.thinking_level.trim()) {
    out.thinking_level = src.thinking_level.trim().slice(0, 40);
  }
  return out;
}

function isStaleBridgeEpoch(source) {
  const epoch = Number(source && source.bridge_epoch);
  return (
    Number.isFinite(epoch) &&
    epoch > 0 &&
    daemonBridgeEpoch > 0 &&
    epoch < daemonBridgeEpoch
  );
}

function checkActiveLeaseOwnership(msg, sid, kind) {
  if (!activeTurnLease) return null;
  const lease = activeTurnLease;
  if (Date.now() - (lease.started_at || 0) > 180000) {
    activeTurnLease = null;
    return null;
  }
  if (lease.advisor_session_id && sid && lease.advisor_session_id !== sid) {
    return bridgeError(
      "TURN_BUSY",
      `${kind} rejected: another session (${lease.advisor_session_id}) owns the active turn`
    );
  }
  const msgNonce = typeof msg.session_nonce === "string" ? msg.session_nonce.trim() : "";
  if (msgNonce && lease.session_nonce && msgNonce !== lease.session_nonce) {
    return bridgeError("TURN_MISMATCH", `${kind} rejected: session_nonce mismatch`);
  }
  const msgTurn = typeof msg.turn_id === "string" ? msg.turn_id.trim() : "";
  if (msgTurn && lease.turn_id && msgTurn !== lease.turn_id) {
    return bridgeError("TURN_MISMATCH", `${kind} rejected: turn_id mismatch`);
  }
  const msgEpoch = Number(msg.bridge_epoch);
  if (
    Number.isFinite(msgEpoch) &&
    msgEpoch > 0 &&
    lease.bridge_epoch &&
    msgEpoch !== Number(lease.bridge_epoch)
  ) {
    return bridgeError("TURN_MISMATCH", `${kind} rejected: bridge_epoch mismatch`);
  }
  return null;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function withTimeout(promise, timeoutMs, label) {
  const ms = Math.max(1, Number(timeoutMs) || 1);
  let timer = null;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => {
      const err = new Error(`${label || "operation"}_timeout_${ms}ms`);
      err.code = "TIMEOUT";
      reject(err);
    }, ms);
  });
  return Promise.race([Promise.resolve(promise), guard]).finally(() => {
    if (timer !== null) clearTimeout(timer);
  });
}

function cleanSession(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed.slice(0, 200) : null;
}

function formatBridgeError(code, message) {
  const c = String(code || "BRIDGE_ERROR");
  const raw = message == null ? "" : String(message).trim();
  if (!raw || raw === c || raw.startsWith(`${c}:`)) return raw || c;
  return `${c}: ${raw}`;
}

// R7: normalize daemon shell state for the content script. Never focuses or
// creates a window here; this is pure data plumbing.
function normalizeShellState(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const mode = String(
    src.dialog_shell_mode || src.mode || (src.shell_state && src.shell_state.mode) || "overlay_proxy"
  );
  let visibility = String(
    src.window_visibility ||
      (src.shell_state && src.shell_state.window_visibility) ||
      (src.visible === true ? "visible_on_demand" : src.visible === false ? "hidden_ready" : "stopped")
  );
  if (["stopped", "hidden_ready", "visible_on_demand"].indexOf(visibility) < 0) visibility = "stopped";
  return {
    ...src,
    mode,
    dialog_shell_mode: src.dialog_shell_mode || mode,
    window_visibility: visibility,
    auth_required: src.auth_required === true,
    dom_health: src.dom_health === "degraded" ? "degraded" : "ok",
  };
}

// R7: passive auth detection from a tab URL only (no focus / no new windows).
function isAuthRequiredUrl(url) {
  return (
    typeof url === "string" &&
    /accounts\.google\.com|(?:^|\/)signin(?:\/|$)|sign-in/i.test(url)
  );
}

function pickModelPolicyFields(obj) {
  const out = {};
  if (!obj || typeof obj !== "object") return out;
  for (const key of [
    "model",
    "thinking",
    "actual_model",
    "actual_thinking",
    "target_model",
    "target_thinking",
    "model_auto_promoted",
    "model_policy_reason",
    "auto_new_model",
    "model_enforce_failed",
    "thinking_enforce_failed",
  ]) {
    const val = obj[key];
    if (val === undefined || val === null) continue;
    if (typeof val === "boolean") out[key] = val;
    else out[key] = String(val).slice(0, 120);
  }
  return out;
}

function extractRespError(resp, fallbackCode, fallbackMsg) {
  const fbCode = fallbackCode || "BRIDGE_ERROR";
  const rawCode = (resp && (resp.code || resp.error)) || fbCode;
  const code = String(rawCode).split(":")[0] || fbCode;
  const src = resp && typeof resp === "object" ? resp : null;
  let message = "";
  if (src) {
    const keys = ["message", "detail", "error"];
    for (const key of keys) {
      const val = src[key];
      if (typeof val === "string" && val.trim()) {
        message = val.trim();
        break;
      }
      if (val && typeof val === "object") {
        try {
          const serialized = JSON.stringify(val);
          if (serialized && serialized !== "{}") {
            message = serialized;
            break;
          }
        } catch (e) {}
      }
    }
  }
  if (!message) message = fallbackMsg || code;
  return { code, message };
}

function bridgeError(code, message) {
  const err = new Error(formatBridgeError(code, message));
  err.code = code;
  return err;
}

function isGeminiUrl(value) {
  return typeof value === "string" && GEMINI_URL_RE.test(value);
}

function extractChatId(url) {
  if (!isGeminiUrl(url)) return null;
  try {
    const parsed = new URL(url);
    const match = CHAT_ID_RE.exec(parsed.pathname || "");
    return match ? match[1] : null;
  } catch (e) {
    return null;
  }
}

function normalizedUrl(url) {
  if (!isGeminiUrl(url)) return "";
  try {
    const parsed = new URL(url);
    return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
  } catch (e) {
    return "";
  }
}

function isValidChatUrl(url) {
  return isGeminiUrl(url) && Boolean(extractChatId(url));
}

function matchesExpectedChatUrl(expectedUrl, currentUrl) {
  if (!expectedUrl) return true;
  if (!isGeminiUrl(currentUrl)) return false;
  const expId = extractChatId(expectedUrl);
  const curId = extractChatId(currentUrl);
  if (expId) return Boolean(curId && curId === expId);
  try {
    const expPath = new URL(expectedUrl).pathname.replace(/\/+$/, "");
    const curPath = new URL(currentUrl).pathname.replace(/\/+$/, "");
    if (/^(?:\/u\/\d+)?\/app$/i.test(expPath)) {
      return /^(?:\/u\/\d+)?\/app(?:\/[A-Za-z0-9_-]+)?$/i.test(curPath);
    }
    if (curId) return false;
    const expNorm = normalizedUrl(expectedUrl);
    const curNorm = normalizedUrl(currentUrl);
    if (expNorm && expNorm === curNorm) return true;
    return /\/app$/i.test(expPath) && /\/app$/i.test(curPath);
  } catch (e) {
    return false;
  }
}

function matchesTargetLandingUrl(expectedUrl, currentUrl) {
  if (!expectedUrl) return true;
  if (!isGeminiUrl(currentUrl)) return false;
  const expId = extractChatId(expectedUrl);
  if (expId) {
    const curId = extractChatId(currentUrl);
    return Boolean(curId && curId === expId);
  }
  if (extractChatId(currentUrl)) return false;
  return matchesExpectedChatUrl(expectedUrl, currentUrl);
}

function getDefaultGemUrl() {
  const candidate = handshakeInfo && handshakeInfo.default_gem_url;
  if (isGeminiUrl(candidate)) return candidate;
  return DEFAULT_GEM_URL;
}

function isSocketOpen() {
  return Boolean(ws && ws.readyState === WebSocket.OPEN);
}

function isBridgeReady() {
  return isSocketOpen() && authed;
}

function sendJson(obj) {
  if (!isSocketOpen()) return false;
  try {
    ws.send(JSON.stringify(obj));
    return true;
  } catch (e) {
    return false;
  }
}

async function loadDispatchIdempotency() {
  if (dispatchIdempotencyLoaded) return;
  dispatchIdempotencyLoaded = true;
  try {
    if (typeof chrome === "undefined" || !chrome.storage || !chrome.storage.local) return;
    const data = await chrome.storage.local.get({ [DISPATCH_IDEMPOTENCY_STORAGE_KEY]: [] });
    const raw = data && Array.isArray(data[DISPATCH_IDEMPOTENCY_STORAGE_KEY])
      ? data[DISPATCH_IDEMPOTENCY_STORAGE_KEY]
      : [];
    for (const item of raw.slice(-DISPATCH_IDEMPOTENCY_MAX)) {
      if (typeof item === "string" && item) {
        submittedDispatchKeys.set(item, { ts_ms: 0 });
      } else if (item && typeof item === "object" && typeof item.idempotency_key === "string" && item.idempotency_key) {
        submittedDispatchKeys.set(item.idempotency_key, {
          task_id: item.task_id || null,
          handoff_id: item.handoff_id || null,
          ts_ms: Number(item.ts_ms) || 0,
        });
      }
    }
  } catch (e) {}
}

function persistDispatchIdempotency() {
  try {
    if (typeof chrome === "undefined" || !chrome.storage || !chrome.storage.local) return;
    const entries = Array.from(submittedDispatchKeys.entries())
      .slice(-DISPATCH_IDEMPOTENCY_MAX)
      .map(([key, meta]) => ({
        idempotency_key: key,
        task_id: (meta && meta.task_id) || null,
        handoff_id: (meta && meta.handoff_id) || null,
        ts_ms: (meta && meta.ts_ms) || Date.now(),
      }));
    const pending = chrome.storage.local.set({ [DISPATCH_IDEMPOTENCY_STORAGE_KEY]: entries });
    if (pending && typeof pending.catch === "function") pending.catch(() => {});
  } catch (e) {}
}

function recordDispatchIdempotency(key, meta) {
  if (!key || typeof key !== "string") return;
  submittedDispatchKeys.delete(key);
  submittedDispatchKeys.set(key, meta || {});
  while (submittedDispatchKeys.size > DISPATCH_IDEMPOTENCY_MAX) {
    const oldest = submittedDispatchKeys.keys().next().value;
    submittedDispatchKeys.delete(oldest);
  }
  persistDispatchIdempotency();
}

function sendDispatchAck(msg, ok, extra) {
  const details = extra && typeof extra === "object" ? extra : {};
  const rawStage = details.stage ? String(details.stage).trim().toUpperCase().slice(0, 40) : "";
  const tsNum = Number(details.ts_ms);
  const payload = {
    type: "dispatch_ack",
    advisor_session_id: cleanSession((msg && msg.advisor_session_id) || details.advisor_session_id),
    task_id: details.task_id || (msg && msg.task_id) || null,
    handoff_id: details.handoff_id || (msg && msg.handoff_id) || null,
    idempotency_key: details.idempotency_key || (msg && msg.idempotency_key) || null,
    stage: rawStage || (ok ? "SUBMITTED" : "FAILED"),
    ts_ms: Number.isFinite(tsNum) && tsNum > 0 ? Math.floor(tsNum) : Date.now(),
    ok: Boolean(ok),
    duplicate: Boolean(details.duplicate),
    ...pickModelPolicyFields(details),
  };
  const rawTurn = details.turn_id || (msg && msg.turn_id);
  if (typeof rawTurn === "string" && rawTurn.trim()) {
    payload.turn_id = rawTurn.trim().slice(0, 120);
  }
  const rawAg = details.ag_session_id || (msg && msg.ag_session_id);
  if (typeof rawAg === "string" && rawAg.trim()) {
    payload.ag_session_id = rawAg.trim().slice(0, 120);
  }
  if (details.mode) payload.mode = String(details.mode).slice(0, 40);
  else if (msg && msg.mode) payload.mode = String(msg.mode).slice(0, 40);
  if (details.code) payload.code = String(details.code).slice(0, 120);
  if (details.error) payload.error = String(details.error).slice(0, 400);
  if (details.method) payload.method = String(details.method).slice(0, 60);
  if (details.chat_url) payload.chat_url = String(details.chat_url).slice(0, 1024);
  if (details.request_id) payload.request_id = String(details.request_id).slice(0, 120);
  if (details.inject_only === true) payload.inject_only = true;
  if (details.bridge_epoch != null && Number.isFinite(Number(details.bridge_epoch))) {
    payload.bridge_epoch = Math.floor(Number(details.bridge_epoch));
  } else if (msg && msg.bridge_epoch != null && Number.isFinite(Number(msg.bridge_epoch))) {
    payload.bridge_epoch = Math.floor(Number(msg.bridge_epoch));
  }
  if (details.session_nonce) payload.session_nonce = String(details.session_nonce).slice(0, 120);
  else if (msg && msg.session_nonce) payload.session_nonce = String(msg.session_nonce).slice(0, 120);
  if (details.chat_id) payload.chat_id = String(details.chat_id).slice(0, 160);
  else if (msg && msg.chat_id) payload.chat_id = String(msg.chat_id).slice(0, 160);
  if (details.retry_of_turn_id) {
    payload.retry_of_turn_id = String(details.retry_of_turn_id).slice(0, 120);
  }
  if (details.event_seq != null && Number.isFinite(Number(details.event_seq))) {
    payload.event_seq = Math.floor(Number(details.event_seq));
  }
  for (const key of [
    "submitted_confirmed",
    "submit_confirmation",
    "submitted_at_ms",
    "injected_at_ms",
  ]) {
    if (details[key] !== undefined && details[key] !== null) payload[key] = details[key];
  }
  return sendJson(payload);
}

function updateBadge() {
  try {
    if (!chrome.action) return;
    const ready = isBridgeReady();
    chrome.action.setBadgeText({ text: ready ? "ON" : "!" });
    chrome.action.setBadgeBackgroundColor({ color: ready ? "#16a34a" : "#dc2626" });
  } catch (e) {
    // badges are cosmetic
  }
}

// ---------------------------------------------------------------------------
// Persistent PWA window lock
// ---------------------------------------------------------------------------

async function loadStoredState() {
  if (storedStateLoaded) return;
  storedStateLoaded = true;
  try {
    const data = await chrome.storage.local.get({ pwaWindowId: null });
    const id = Number(data && data.pwaWindowId);
    if (pwaWindowId == null && Number.isFinite(id) && id > 0) {
      pwaWindowId = Math.trunc(id);
    }
  } catch (e) {}
}

async function setPwaWindowId(id) {
  pwaWindowId = id;
  try {
    await chrome.storage.local.set({ pwaWindowId: id });
  } catch (e) {}
}

async function getTabSafe(tabId) {
  try {
    return await chrome.tabs.get(tabId);
  } catch (e) {
    return null;
  }
}

async function pingGeminiTab(tab) {
  if (!tab || tab.id == null) return null;
  try {
    const result = await Promise.race([
      chrome.tabs.sendMessage(tab.id, { type: "AG_ADVISOR_PING" }),
      sleep(800).then(() => null),
    ]);
    return result && typeof result === "object" ? result : null;
  } catch (e) {
    return null;
  }
}

function windowTypeOf(win) {
  return String((win && win.type) || "normal").toLowerCase();
}

async function scanPwaWindows() {
  await loadStoredState();
  let wins = [];
  try {
    wins = await chrome.windows.getAll({ populate: true });
  } catch (e) {
    wins = [];
  }
  const entries = [];
  const diagnostics = [];
  for (const win of wins) {
    if (!win || win.id == null) continue;
    const tabs = Array.isArray(win.tabs) ? win.tabs : [];
    const geminiTabs = tabs.filter((tab) => tab && isGeminiUrl(tab.url || ""));
    const diag = {
      window_id: win.id,
      window_type: windowTypeOf(win),
      focused: Boolean(win.focused),
      tab_count: tabs.length,
      gemini_tab_count: geminiTabs.length,
      gemini_tabs: geminiTabs.slice(0, 8).map((tab) => ({
        tab_id: tab.id,
        active: Boolean(tab.active),
        status: tab.status || null,
        chat_id: extractChatId(tab.url || ""),
        url: String(tab.url || "").slice(0, 300),
      })),
    };
    diagnostics.push(diag);
    for (const tab of geminiTabs) {
      entries.push({ win, tab, diag });
    }
  }
  const pings = await Promise.all(entries.map((entry) => pingGeminiTab(entry.tab)));
  const byWindow = new Map();
  entries.forEach((entry, idx) => {
    const ping = pings[idx];
    const id = entry.win.id;
    let rec = byWindow.get(id);
    if (!rec) {
      rec = { win: entry.win, diag: entry.diag, anyPwaMode: false };
      byWindow.set(id, rec);
    }
    if (ping && ping.ok && (ping.is_pwa === true || ping.standalone === true)) {
      rec.anyPwaMode = true;
    }
  });

  const candidates = [];
  for (const rec of byWindow.values()) {
    const win = rec.win;
    const type = windowTypeOf(win);
    if (type === "devtools") continue;
    if (type === "normal" && !rec.anyPwaMode) {
      // Never fall back to an ordinary browser window/tab.
      continue;
    }
    let score = 0;
    if (pwaWindowId != null && win.id === pwaWindowId) score += 100;
    if (type === "app") score += 50;
    else if (type === "panel") score += 40;
    if (rec.anyPwaMode) score += 30;
    if (type === "popup") score += 20;
    if (type === "normal" && !rec.anyPwaMode) score = 0;
    if (score <= 0) continue;
    candidates.push({ win, diag: rec.diag, score });
  }
  candidates.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    const af = Boolean(a.win.focused);
    const bf = Boolean(b.win.focused);
    if (af !== bf) return bf ? 1 : -1;
    return (a.win.id || 0) - (b.win.id || 0);
  });

  pwaWindowDiag = diagnostics;
  const chosen = candidates.length ? candidates[0] : null;
  const chosenId = chosen ? chosen.win.id : null;
  if (chosenId != null && chosenId !== pwaWindowId) {
    await setPwaWindowId(chosenId);
  }
  return {
    window: chosen ? chosen.win : null,
    pwaWindowId: chosenId,
    diagnostics,
    candidate_windows: candidates.map((c) => ({
      window_id: c.win.id,
      window_type: windowTypeOf(c.win),
      score: c.score,
    })),
  };
}

function sendPwaDiagnostics(scan, force) {
  if (!isBridgeReady() || !scan) return;
  const summary = scan.diagnostics.map((d) => ({
    window_id: d.window_id,
    window_type: d.window_type,
    focused: d.focused,
    tab_count: d.tab_count,
    gemini_tab_count: d.gemini_tab_count,
  }));
  const key = JSON.stringify({ id: scan.pwaWindowId, s: summary });
  const now = Date.now();
  if (!force && key === lastDiagKey && now - lastDiagSentAt < 30000) return;
  lastDiagKey = key;
  lastDiagSentAt = now;
  sendJson({
    type: "bridge_pwa_windows",
    pwa_window_id: scan.pwaWindowId,
    candidate_windows: scan.candidate_windows,
    windows: scan.diagnostics,
  });
}

async function refreshPwaDiagnostics(force) {
  if (!isBridgeReady()) return null;
  const scan = await scanPwaWindows();
  sendPwaDiagnostics(scan, force);
  return scan;
}

async function getPwaWindowContext() {
  const scan = await scanPwaWindows();
  if (!scan.window) {
    sendPwaDiagnostics(scan, true);
    throw bridgeError(
      "PWA_WINDOW_NOT_FOUND",
      "未检测到已安装的 Gemini PWA 独立窗口（已忽略普通浏览器标签页）；请先打开 Gemini PWA 应用窗口"
    );
  }
  return scan;
}

// ---------------------------------------------------------------------------
// Strict session <-> tab/chat mapping
// ---------------------------------------------------------------------------

function chatOwnerSid(url) {
  const cid = extractChatId(url);
  if (!cid) return null;
  for (const [sid, target] of sessionTargets.entries()) {
    if (target && target.chatUrl && extractChatId(target.chatUrl) === cid) return sid;
  }
  for (const [sid, bound] of lastBoundSent.entries()) {
    if (bound && extractChatId(bound) === cid) return sid;
  }
  return null;
}

function markFreshBindPending(sid) {
  if (sid) freshBindPending.set(sid, Date.now() + FRESH_BIND_TTL_MS);
}

function clearFreshBindPending(sid) {
  if (sid) freshBindPending.delete(sid);
}

function isFreshBindPending(sid) {
  if (!sid) return false;
  const expiresAt = freshBindPending.get(sid);
  if (!expiresAt) return false;
  if (Date.now() > expiresAt) {
    freshBindPending.delete(sid);
    return false;
  }
  return true;
}

// Strict 1:1 guard: once a session is bound to a Gemini chat, a mapped tab
// navigating to a different chat (e.g. the user's personal/daily conversation)
// must NEVER silently rebind the session to it. First-time binding is only
// accepted for a short window after an authorized fresh-chat dispatch/fork/reset.
function evaluateChatUrlBinding(sid, url) {
  // P2b: delegate to the standalone module when present; keep the inline
  // implementation below as the fallback for classic SW without the module.
  try {
    const AGBindingState = globalThis.AGBindingState;
    if (AGBindingState && typeof AGBindingState.evaluateChatUrlBinding === "function") {
      const target = sessionTargets.get(sid);
      return AGBindingState.evaluateChatUrlBinding(sid, url, {
        target: target || null,
        boundUrl: target && isValidChatUrl(target.chatUrl) ? target.chatUrl : null,
        hasTarget: Boolean(target),
        freshBindPending: isFreshBindPending(sid),
      });
    }
  } catch (e) {}
  if (!sid || !isValidChatUrl(url)) {
    return { ok: false, code: "INVALID_CHAT_URL", message: "无效的 Gemini 对话地址" };
  }
  const target = sessionTargets.get(sid);
  const boundUrl = target && isValidChatUrl(target.chatUrl) ? target.chatUrl : null;
  const newId = extractChatId(url);
  if (boundUrl) {
    const boundId = extractChatId(boundUrl);
    if (boundId && newId && boundId !== newId) {
      return {
        ok: false,
        code: "CHAT_REBIND_BLOCKED",
        message: "当前标签页已切换到其他 Gemini 对话（如日常对话），已阻止改绑；本会话仍只绑定原对话。",
      };
    }
    return { ok: true, same_chat: Boolean(boundId && newId && boundId === newId) };
  }
  if (!target) {
    return { ok: true, ignored: true, reason: "session_target_missing" };
  }
  if (!isFreshBindPending(sid)) {
    return { ok: true, ignored: true, reason: "no_pending_fresh_bind" };
  }
  return { ok: true, fresh: true };
}

function mapSessionTab(sid, tab, chatUrl) {
  if (!sid || !tab || tab.id == null) return;
  const existingSid = tabSessions.get(tab.id);
  if (existingSid && existingSid !== sid) {
    const oldTarget = sessionTargets.get(existingSid);
    if (oldTarget && oldTarget.tabId === tab.id) sessionTargets.delete(existingSid);
  }
  const prevTarget = sessionTargets.get(sid);
  if (
    prevTarget &&
    prevTarget.tabId != null &&
    prevTarget.tabId !== tab.id &&
    tabSessions.get(prevTarget.tabId) === sid
  ) {
    tabSessions.delete(prevTarget.tabId);
  }
  tabSessions.set(tab.id, sid);
  sessionTargets.set(sid, {
    tabId: tab.id,
    windowId: tab.windowId != null ? tab.windowId : pwaWindowId,
    chatUrl: chatUrl && isValidChatUrl(chatUrl) ? chatUrl : null,
  });
}

function clearTransitionIfMatches(tabId, sid) {
  const tr = tabTransitions.get(tabId);
  if (tr && tr.sid === sid) tabTransitions.delete(tabId);
}

function getActiveTransition(tabId) {
  const tr = tabTransitions.get(tabId);
  if (!tr) return null;
  if (Date.now() - (tr.startedAt || 0) > TAB_TRANSITION_TTL_MS) {
    tabTransitions.delete(tabId);
    return null;
  }
  return tr;
}

async function queryWindowTabs(windowId) {
  try {
    return await chrome.tabs.query({ windowId });
  } catch (e) {
    return [];
  }
}

async function tryCreatePwaTab(pwaId, url) {
  try {
    const created = await chrome.tabs.create({
      windowId: pwaId,
      url: url || getDefaultGemUrl(),
      active: false,
    });
    if (!created || created.id == null) return null;
    if (created.windowId !== pwaId) {
      try {
        await chrome.tabs.remove(created.id);
      } catch (e) {}
      return null;
    }
    return created;
  } catch (e) {
    return null;
  }
}

async function navigateTabTo(tabId, url) {
  try {
    await chrome.tabs.update(tabId, { url });
  } catch (e) {
    throw bridgeError("TAB_NAVIGATION_FAILED", String((e && e.message) || e || "navigate_failed"));
  }
}

async function waitForTabUrl(tabId, expectedUrl, timeoutMs) {
  const deadline = Date.now() + (timeoutMs || 20000);
  let last = null;
  while (Date.now() < deadline) {
    last = await getTabSafe(tabId);
    if (
      last &&
      last.status === "complete" &&
      isGeminiUrl(last.url || "") &&
      matchesTargetLandingUrl(expectedUrl, last.url || "")
    ) {
      return last;
    }
    await sleep(200);
  }
  return last || (await getTabSafe(tabId));
}

// Query the content script for an active user draft. Any failure (tab not
// ready, no receiver, timeout) is treated as "no draft" so activation is
// never blocked by a flaky/unloaded content script.
function queryDraftState(tabId) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      resolve(
        value || { ok: false, draft_protected: false, draft_len: 0, composing: false }
      );
    };
    if (tabId == null || !chrome.tabs || typeof chrome.tabs.sendMessage !== "function") {
      finish(null);
      return;
    }
    const timer = setTimeout(() => finish(null), 1500);
    try {
      chrome.tabs.sendMessage(tabId, { type: "AG_ADVISOR_QUERY_DRAFT_STATE" }, (resp) => {
        try { void chrome.runtime.lastError; } catch (e) {}
        clearTimeout(timer);
        if (resp && resp.draft_protected === true) {
          finish({
            ok: true,
            draft_protected: true,
            draft_len: typeof resp.draft_len === "number" ? resp.draft_len : 0,
            composing: resp.composing === true,
          });
          return;
        }
        finish({ ok: false, draft_protected: false, draft_len: 0, composing: false });
      });
    } catch (e) {
      clearTimeout(timer);
      finish(null);
    }
  });
}

async function isPwaWindowVisible() {
  try {
    if (!chrome.windows || typeof chrome.windows.get !== "function") return true;
    if (pwaWindowId == null) return true;
    const win = await chrome.windows.get(pwaWindowId);
    if (!win) return false;
    if (win.state === "minimized") return false;
    return true;
  } catch (e) {
    return true;
  }
}

async function resolveTargetTab(sid, requestedUrl, options) {
  const opts = options || {};
  const forceFresh = Boolean(opts.forceFresh);
  if (opts.require_visible && !(await isPwaWindowVisible())) {
    return { ok: false, reason: "not_visible" };
  }
  const scan = await getPwaWindowContext();
  const pwaId = scan.window.id;
  let tabs = (await queryWindowTabs(pwaId)).filter((tab) => tab && tab.id != null);
  const existingTarget = sessionTargets.get(sid);
  const targetUrl = forceFresh
    ? getDefaultGemUrl()
    : isGeminiUrl(requestedUrl)
    ? requestedUrl
    : existingTarget && isValidChatUrl(existingTarget.chatUrl)
    ? existingTarget.chatUrl
    : getDefaultGemUrl();
  let tab = null;

  if (!forceFresh) {
    if (existingTarget && existingTarget.tabId != null) {
      const live = tabs.find((item) => item.id === existingTarget.tabId);
      if (live) tab = live;
      else sessionTargets.delete(sid);
    }
    if (!tab && isGeminiUrl(requestedUrl)) {
      const match = tabs.find((item) => {
        const owner = tabSessions.get(item.id);
        return (
          (!owner || owner === sid) &&
          matchesTargetLandingUrl(requestedUrl, item.url || "")
        );
      });
      if (match) tab = match;
    }
    if (!tab) {
      // Only reuse an unowned tab when it already matches the target URL
      // (same chat, or an empty /app tab for a fresh chat). Never grab a tab
      // that is showing another conversation (e.g. the user's daily Gemini chat).
      tab =
        tabs.find(
          (item) =>
            isGeminiUrl(item.url || "") &&
            !tabSessions.has(item.id) &&
            matchesTargetLandingUrl(targetUrl, item.url || "")
        ) || null;
    }
  }

  // chrome.tabs.create on a single-tab `--app` window spawns a transient normal
  // window (and steals focus) before being removed; reuse the existing tab there.
  const appWindowWithTabs = windowTypeOf(scan.window) === "app" && tabs.length > 0;
  if (!tab && !appWindowWithTabs) {
    const created = await tryCreatePwaTab(pwaId, targetUrl);
    if (created && created.id != null) {
      tab = created;
      tabs = tabs.concat([created]);
    }
  }

  if (!tab) {
    // Typical for single-tab PWA app windows: reuse a tab in that same PWA
    // window but navigate it silently to this session's exact chat URL.
    // R16: never steal a tab that belongs to another session or chat.
    const ownedByOther = (item) => {
      if (!item || item.id == null) return false;
      const owner = tabSessions.get(item.id);
      const ownerChat = chatOwnerSid(item.url || "");
      return Boolean((owner && owner !== sid) || (ownerChat && ownerChat !== sid));
    };
    const reusable = tabs.filter((item) => item && item.id != null && !ownedByOther(item));
    tab =
      reusable.find((item) => isGeminiUrl(item.url || "")) ||
      reusable.find((item) => item && item.id != null) ||
      null;
    if (!tab) {
      throw bridgeError(
        "PWA_TAB_UNAVAILABLE",
        "Gemini PWA 窗口中没有可用的未占用标签页（已阻止抢占其他会话的对话标签页）"
      );
    }
  }

  if (tab.windowId !== pwaId) {
    const liveCheck = await getTabSafe(tab.id);
    if (!liveCheck || liveCheck.windowId !== pwaId) {
      try {
        await chrome.tabs.remove(tab.id);
      } catch (e) {}
      throw bridgeError("PWA_WINDOW_NOT_FOUND", "目标标签页不在 Gemini PWA 窗口内");
    }
    tab = liveCheck;
  }

  if (opts.defer_if_draft) {
    const liveForDraft = await getTabSafe(tab.id);
    const currentUrl = (liveForDraft && liveForDraft.url) || tab.url || "";
    const needsNavigate = !liveForDraft || !matchesTargetLandingUrl(targetUrl, currentUrl);
    if (needsNavigate && currentUrl) {
      const draftState = await queryDraftState(tab.id);
      if (draftState && draftState.draft_protected) {
        return {
          ok: false,
          reason: "draft_protected",
          draft_len: draftState.draft_len,
          composing: draftState.composing,
        };
      }
    }
  }

  // Map the tab to this session BEFORE navigation so URL updates can never be
  // attributed to the previous session.
  mapSessionTab(sid, tab, null);
  tabTransitions.set(tab.id, { sid, expectedUrl: targetUrl, startedAt: Date.now() });
  try {
    let live = await getTabSafe(tab.id);
    if (
      !live ||
      live.windowId !== pwaId ||
      !isGeminiUrl(live.url || "") ||
      !matchesTargetLandingUrl(targetUrl, live.url || "")
    ) {
      await navigateTabTo(tab.id, targetUrl);
      live = await waitForTabUrl(tab.id, targetUrl, 20000);
    } else {
      live = await waitForTabUrl(tab.id, targetUrl, 5000);
    }
    live = live || (await getTabSafe(tab.id));
    if (!live || live.windowId !== pwaId) {
      throw bridgeError("PWA_WINDOW_NOT_FOUND", "Gemini PWA 标签页在导航后不可用");
    }
    if (!matchesTargetLandingUrl(targetUrl, live.url || "")) {
      const liveUrlNow = String(live.url || "");
      if (/accounts\.google\.com|servicelogin|\/signin/i.test(liveUrlNow)) {
        throw bridgeError("AUTH_REQUIRED", `Gemini 登录态失效: ${liveUrlNow || "(empty)"}`);
      }
      if (!extractChatId(targetUrl)) {
        if (extractChatId(liveUrlNow)) {
          throw bridgeError(
            "CHAT_NOT_FRESH",
            `期望新建对话，实际进入了已有对话 ${liveUrlNow}`
          );
        }
        throw bridgeError(
          "CHAT_NAV_MISMATCH",
          `期望 Gemini 地址 ${targetUrl}，实际为 ${liveUrlNow || "(empty)"}`
        );
      }
      const liveIdNow = extractChatId(liveUrlNow);
      if (!liveIdNow) {
        throw bridgeError(
          "CHAT_NAV_MISMATCH",
          `期望 Gemini 对话 ${targetUrl}，实际停留在 ${liveUrlNow || "(empty)"}`
        );
      }
      throw bridgeError(
        "CHAT_BIND_MISMATCH",
        `期望 Gemini 地址 ${targetUrl}，实际为 ${liveUrlNow}`
      );
    }
    const chatUrl = isValidChatUrl(live.url || "")
      ? live.url
      : isValidChatUrl(targetUrl)
      ? targetUrl
      : null;
    mapSessionTab(sid, live, chatUrl);
    tabTransitions.set(tab.id, { sid, expectedUrl: targetUrl, startedAt: Date.now() });
    return { tab: live, pwaId, expectedUrl: targetUrl, chatUrl };
  } catch (err) {
    clearTransitionIfMatches(tab.id, sid);
    throw err;
  }
}

function enqueuePwaOp(taskFn, timeoutMs) {
  const guardMs = Math.max(1000, Number(timeoutMs) || 45000);
  const next = withTimeout(pwaOpChain.then(taskFn, taskFn), guardMs, "pwa_op").catch(
    (err) => {
      if (err && err.code === "TIMEOUT") {
        throw bridgeError(
          "PWA_OP_TIMEOUT",
          `pwa_op_timeout:${guardMs}ms`
        );
      }
      throw err;
    }
  );
  pwaOpChain = next.catch(() => {});
  return next;
}

// ---------------------------------------------------------------------------
// WebSocket connection to local daemon (port 28799 only)
// ---------------------------------------------------------------------------

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
}

function sendBridgeHealth(reason) {
  try {
    if (!isBridgeReady()) return false;
    const emit = (bound, url) => {
      try {
        sendJson({
          type: "bridge_health",
          advisor_session_id: cleanSession(activeAdvisorSessionId) || null,
          pwa_window_id: pwaWindowId,
          pwa_tab_bound: !!bound,
          pwa_tab_url: bound ? url || null : null,
          app_window_present: pwaWindowId != null,
          auth_required: authRequired,
          reason,
          timestamp: Date.now(),
        });
      } catch (e) {}
    };
    const tabId = getControlledTabId();
    if (tabId == null || tabId == undefined) {
      emit(false, null);
      return true;
    }
    try {
      chrome.tabs.get(tabId, (tab) => {
        try {
          if (chrome.runtime.lastError) {
            emit(false, null);
            return;
          }
          const url = (tab && tab.url) || "";
          const bound = !!(tab && url && isGeminiUrl(url));
          authRequired = isAuthRequiredUrl(url);
          emit(bound, url);
        } catch (e) {}
      });
    } catch (e) {
      emit(false, null);
    }
    return true;
  } catch (e) {
    return false;
  }
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(() => {
    if (isSocketOpen() && authed) {
      sendJson({ type: "bridge_heartbeat" });
      try {
        sendBridgeHealth("heartbeat");
      } catch (e) {}
    }
  }, HEARTBEAT_MS);
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = reconnectDelay;
  reconnectDelay = Math.min(15000, Math.round(reconnectDelay * 1.5));
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectBridge();
  }, delay);
}

async function connectBridge() {
  if (isSocketOpen() || connecting) return;
  connecting = true;
  try {
    const response = await fetch(`${DAEMON_BASE}/overlay/handshake`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Advisor-Bridge": "1",
      },
      body: "{}",
      cache: "no-store",
    });
    if (!response.ok) {
      throw new Error(`handshake_${response.status}`);
    }
    const data = await response.json();
    if (!data || !data.ok || typeof data.local_token !== "string" || !data.local_token) {
      throw new Error("handshake_invalid");
    }
    handshakeInfo = {
      local_port: data.local_port,
      boot_id: data.boot_id,
      default_gem_url: data.default_gem_url,
      ephemeral_chat_mode: data.ephemeral_chat_mode,
      ws_url_bridge: data.ws_url_bridge,
    };
    localDaemonToken = data.local_token;
    const wsUrl =
      typeof data.ws_url_bridge === "string" && data.ws_url_bridge
        ? data.ws_url_bridge
        : `ws://127.0.0.1:${data.local_port || 28799}/ws?role=pwa_bridge`;
    const socket = new WebSocket(wsUrl);
    ws = socket;
    authed = false;
    socket.onopen = () => {
      if (ws !== socket) return;
      connecting = false;
      reconnectDelay = 1000;
      lastError = "";
      try {
        socket.send(
          JSON.stringify({
            type: "auth",
            token: data.local_token,
            protocol_version: data.protocol_version || 1,
            last_boot_id: data.boot_id || null,
            last_seq: 0,
          })
        );
      } catch (e) {
        lastError = "auth_send_failed";
      }
      startHeartbeat();
    };
    socket.onmessage = (event) => {
      if (ws !== socket) return;
      handleServerMessage(event.data);
    };
    socket.onerror = () => {
      if (ws === socket) lastError = "ws_error";
    };
    socket.onclose = () => {
      if (ws !== socket) return;
      const wasReady = authed;
      stopHeartbeat();
      authed = false;
      ws = null;
      connecting = false;
      lastBoundSent.clear();
      updateBadge();
      if (wasReady) lastError = "bridge_disconnected";
      scheduleReconnect();
    };
  } catch (err) {
    connecting = false;
    lastError = String((err && err.message) || err || "connect_failed").slice(0, 160);
    scheduleReconnect();
  }
}

function setActiveSession(sessionId) {
  const sid = cleanSession(sessionId);
  if (sid) activeAdvisorSessionId = sid;
}

function handleServerMessage(raw) {
  let msg;
  try {
    msg = JSON.parse(raw);
  } catch (e) {
    return;
  }
  if (!msg || typeof msg !== "object") return;
  const type = msg.type;
  if (type === "auth_ok") {
    authed = true;
    lastError = "";
    setDaemonBridgeEpoch(msg.bridge_epoch);
    const sid = cleanSession(msg.advisor_session_id || msg.gemini_session_id);
    if (sid) setActiveSession(sid);
    updateBadge();
    flushPendingBinds();
    refreshPwaDiagnostics(true).catch(() => {});
    remindBoundTabs().catch(() => {});
    enforceSingleGeminiTab("bridge_ready").catch(() => {});
    reportMappedUiStates().catch(() => {});
    requestShellState();
    try {
      sendBridgeHealth("auth_ok");
    } catch (e) {}
    return;
  }
  if (type === "bridge_ready") {
    authed = true;
    lastError = "";
    setDaemonBridgeEpoch(msg.bridge_epoch);
    const sid = cleanSession(msg.active_session_id);
    if (sid) setActiveSession(sid);
    actionsSync = {
      advisor_session_id:
        msg.advisor_session_id || sid || actionsSync.advisor_session_id || "",
      ag_session_id: msg.ag_session_id || actionsSync.ag_session_id || "",
      open_actions: Array.isArray(msg.open_actions) ? msg.open_actions : [],
      data_grants: Array.isArray(msg.data_grants) ? msg.data_grants : [],
      shell_visible: !!msg.shell_visible,
      bridge_connected: !!msg.bridge_connected,
    };
    try {
      sendTabMessageSafe(getControlledTabId(), {
        type: "AG_ADVISOR_ACTIONS_SYNC",
        ...actionsSync,
      });
    } catch (e) {}
    updateBadge();
    flushPendingBinds();
    refreshPwaDiagnostics(true)
      .then(() => {
        syncUiStateOnReady(msg).catch(() => {});
      })
      .catch(() => {});
    remindBoundTabs().catch(() => {});
    enforceSingleGeminiTab("bridge_ready").catch(() => {});
    reportMappedUiStates().catch(() => {});
    requestShellState();
    try {
      sendBridgeHealth("bridge_ready");
    } catch (e) {}
    return;
  }
  if (type === "activate_gemini_tab") {
    handleActivate(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "shell_focus_escape") {
    try {
      const controlled = getControlledTabId();
      if (controlled != null) {
        sendTabMessageSafe(controlled, { type: "AG_ADVISOR_SHELL_FOCUS_ESCAPE" });
      }
      for (const target of sessionTargets.values()) {
        if (target && target.tabId != null && target.windowId === pwaWindowId && target.tabId !== controlled) {
          sendTabMessageSafe(target.tabId, { type: "AG_ADVISOR_SHELL_FOCUS_ESCAPE" });
        }
      }
    } catch (e) {}
    return;
  }
  if (type === "dispatch_prompt") {
    handleDispatch(msg).catch((err) =>
      reportBridgeError(msg.advisor_session_id, err, {
        turn_id: msg.turn_id,
        ag_session_id: msg.ag_session_id,
      })
    );
    return;
  }
  if (type === "fork_gemini_chat") {
    handleFork(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "reset_cloud_chat" || type === "clear_cloud_chat") {
    handleReset(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "set_gemini_ui" || type === "get_gemini_ui_state" || type === "request_gemini_ui_state") {
    handleUiStateCommand(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "get_bridge_diag") {
    handleBridgeDiag(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "permission_decision") {
    handlePermissionDecision(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "proxy_stop_generation") {
    handleStopGeneration(msg).catch((err) =>
      reportBridgeError(msg.advisor_session_id, err, {
        turn_id: msg.turn_id,
        ag_session_id: msg.ag_session_id,
      })
    );
    return;
  }
  if (type === "proxy_upload_attachment") {
    handleUploadAttachment(msg).catch((err) =>
      reportBridgeError(msg.advisor_session_id, err, {
        turn_id: msg.turn_id,
        ag_session_id: msg.ag_session_id,
      })
    );
    return;
  }
  if (type === "proxy_sessions_list") {
    handleSessionsList(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "proxy_switch_session") {
    handleSwitchSession(msg).catch((err) => reportBridgeError(msg.advisor_session_id, err));
    return;
  }
  if (type === "error") {
    const errCode = typeof msg.error === "string" ? msg.error : "DAEMON_ERROR";
    const cmd = typeof msg.command === "string" ? msg.command : "";
    const sid = cleanSession(msg.advisor_session_id);
    const text = typeof msg.message === "string" ? msg.message : "";
    lastError = `${errCode}${text ? ": " + text.slice(0, 200) : ""}`;
    if (
      sid &&
      ["gemini_chat_bound", "bind_gemini_url", "bind_gemini_chat"].includes(cmd)
    ) {
      const badUrl = typeof msg.gemini_chat_url === "string" ? msg.gemini_chat_url : "";
      lastBoundSent.delete(sid);
      pendingChatBinds.delete(sid);
      const target = sessionTargets.get(sid);
      if (target && badUrl && normalizedUrl(target.chatUrl || "") === normalizedUrl(badUrl)) {
        target.chatUrl = null;
      }
    }
    return;
  }
  if (
    type === "bridge_shell_state" ||
    type === "shell_state_update" ||
    type === "shell_state_changed"
  ) {
    if (msg.shell_state && typeof msg.shell_state === "object") shellState = normalizeShellState(msg.shell_state);
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        chrome.storage.local.set({ agShellMacrosCache: (shellState && shellState.shell_prompt_macros) || [] });
      }
    } catch (e) {}
    pushShellStateToControlledTab();
    return;
  }
  if (type === "overlay_actions_sync") {
    actionsSync = {
      advisor_session_id: msg.advisor_session_id || "",
      ag_session_id: msg.ag_session_id || "",
      open_actions: Array.isArray(msg.open_actions) ? msg.open_actions : [],
      data_grants: Array.isArray(msg.data_grants) ? msg.data_grants : [],
      shell_visible: !!msg.shell_visible,
      bridge_connected: !!msg.bridge_connected,
    };
    shellState = normalizeShellState({
      ...(shellState || {}),
      visible: actionsSync.shell_visible,
      window_visibility: actionsSync.shell_visible ? "visible_on_demand" : "hidden_ready",
    });
    try {
      sendTabMessageSafe(getControlledTabId(), {
        type: "AG_ADVISOR_ACTIONS_SYNC",
        ...actionsSync,
      });
    } catch (e) {}
    return;
  }
  if (type === "bridge_ack") return;
}

// ---------------------------------------------------------------------------
// Content script transport and command handlers
// ---------------------------------------------------------------------------

async function sendToContent(tabId, message, options) {
  const opts = options || {};
  const retries = typeof opts.retries === "number" ? opts.retries : 25;
  const delayMs = typeof opts.delayMs === "number" ? opts.delayMs : 300;
  const inject = opts.inject !== false;
  const isPromptSend = Boolean(message && message.type === "AG_ADVISOR_SEND_PROMPT");
  const attemptTimeoutMs =
    typeof opts.attemptTimeoutMs === "number"
      ? opts.attemptTimeoutMs
      : isPromptSend
      ? 10000
      : 3000;
  const totalTimeoutMs =
    typeof opts.totalTimeoutMs === "number"
      ? opts.totalTimeoutMs
      : isPromptSend
      ? 12000
      : 6000;
  const deadline = Date.now() + Math.max(1, totalTimeoutMs);
  let lastMessage = "";
  for (let i = 0; i < retries; i += 1) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    const waitMs = Math.max(1, Math.min(attemptTimeoutMs, remaining));
    try {
      const response = await withTimeout(
        chrome.tabs.sendMessage(tabId, message),
        waitMs,
        "content_message"
      );
      if (response !== undefined) return response;
    } catch (err) {
      lastMessage = String((err && err.message) || err || "send_failed").slice(0, 140);
    }
    if (i === 2 && inject) {
      const injectRemaining = deadline - Date.now();
      if (injectRemaining > 0) {
        try {
          await withTimeout(
            chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] }),
            Math.min(3000, injectRemaining),
            "content_inject"
          );
        } catch (e) {}
      }
    }
    const sleepFor = Math.min(delayMs, Math.max(0, deadline - Date.now()));
    if (sleepFor > 0) await sleep(sleepFor);
    if (Date.now() >= deadline) break;
  }
  throw bridgeError(
    "CONTENT_UNREACHABLE",
    `content_unreachable${lastMessage ? ": " + lastMessage : ""}`
  );
}

async function setContentSession(tabId, sid, expectedUrl, sessionNonce) {
  const sessionMsg = {
    type: "AG_ADVISOR_SET_SESSION",
    advisor_session_id: sid,
    expected_chat_url: expectedUrl && isValidChatUrl(expectedUrl) ? expectedUrl : null,
  };
  if (typeof sessionNonce === "string" && sessionNonce.trim()) {
    sessionMsg.session_nonce = sessionNonce.trim().slice(0, 120);
  }
  const resp = await sendToContent(
    tabId,
    sessionMsg,
    { retries: 8, delayMs: 250, attemptTimeoutMs: 1500, totalTimeoutMs: 4000 }
  );
  if (!resp || resp.ok !== true) {
    const err = extractRespError(resp, "SET_SESSION_FAILED", "content_rejected_session");
    throw bridgeError(err.code, err.message);
  }
  return resp;
}

async function handleDispatch(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) {
    throw bridgeError("SESSION_ID_REQUIRED", "dispatch_prompt 缺少 advisor_session_id");
  }
  if (isStaleBridgeEpoch(msg)) {
    if (Boolean(msg.idempotency_key || msg.handoff_id || String(msg.mode || "") === "user")) {
      sendDispatchAck(msg, false, {
        code: "STALE_BRIDGE_EPOCH",
        error: "dispatch rejected: stale bridge_epoch",
        bridge_epoch: daemonBridgeEpoch,
      });
    }
    return { ok: false, error: "STALE_BRIDGE_EPOCH" };
  }
  await loadDispatchIdempotency();
  const idempotencyKey =
    typeof msg.idempotency_key === "string" && msg.idempotency_key.trim()
      ? msg.idempotency_key.trim().slice(0, 256)
      : null;
  const injectOnly = msg.inject_only === true;
  const dispatchTurnId =
    typeof msg.turn_id === "string" && msg.turn_id.trim()
      ? msg.turn_id.trim().slice(0, 120)
      : null;
  const dispatchAgSid =
    typeof msg.ag_session_id === "string" && msg.ag_session_id.trim()
      ? msg.ag_session_id.trim().slice(0, 120)
      : null;
  const isUserDispatch = String(msg.mode || "") === "user";
  const sessionNonce =
    typeof msg.session_nonce === "string" && msg.session_nonce.trim()
      ? msg.session_nonce.trim().slice(0, 120)
      : null;
  const msgBridgeEpoch = Number.isFinite(Number(msg.bridge_epoch))
    ? Math.max(0, Math.floor(Number(msg.bridge_epoch)))
    : daemonBridgeEpoch;
  const daemonRequestId =
    typeof msg.request_id === "string" && msg.request_id.trim()
      ? msg.request_id.trim().slice(0, 120)
      : null;
  const msgChatId =
    typeof msg.chat_id === "string" && msg.chat_id.trim()
      ? msg.chat_id.trim().slice(0, 160)
      : null;
  const allowCreateChat = msg.allow_create_chat !== false;
  const shouldAck = Boolean(idempotencyKey || msg.handoff_id || isUserDispatch);
  if (idempotencyKey && submittedDispatchKeys.has(idempotencyKey)) {
    if (shouldAck) {
      sendDispatchAck(msg, true, {
        duplicate: true,
        idempotency_key: idempotencyKey,
        task_id: msg.task_id || null,
        handoff_id: msg.handoff_id || null,
        request_id: daemonRequestId,
        bridge_epoch: msgBridgeEpoch,
        session_nonce: sessionNonce,
        chat_id: msgChatId,
        turn_id: dispatchTurnId,
        ag_session_id: dispatchAgSid,
      });
    }
    return {
      ok: true,
      duplicate: true,
      idempotency_key: idempotencyKey,
      task_id: msg.task_id || null,
      turn_id: dispatchTurnId,
      request_id: daemonRequestId,
      session_nonce: sessionNonce,
      bridge_epoch: msgBridgeEpoch,
      chat_url: null,
    };
  }
  return enqueuePwaOp(async () => {
    if (idempotencyKey && submittedDispatchKeys.has(idempotencyKey)) {
      if (shouldAck) {
        sendDispatchAck(msg, true, {
          duplicate: true,
          idempotency_key: idempotencyKey,
          task_id: msg.task_id || null,
          handoff_id: msg.handoff_id || null,
          request_id: daemonRequestId,
          bridge_epoch: msgBridgeEpoch,
          session_nonce: sessionNonce,
          chat_id: msgChatId,
          turn_id: dispatchTurnId,
          ag_session_id: dispatchAgSid,
        });
      }
      return {
        ok: true,
        duplicate: true,
        idempotency_key: idempotencyKey,
        task_id: msg.task_id || null,
        turn_id: dispatchTurnId,
        request_id: daemonRequestId,
        session_nonce: sessionNonce,
        bridge_epoch: msgBridgeEpoch,
        chat_url: null,
      };
    }
    setActiveSession(sid);
    const requested = isGeminiUrl(msg.gemini_chat_url)
      ? msg.gemini_chat_url
      : isGeminiUrl(msg.expected_chat_url)
      ? msg.expected_chat_url
      : null;
    const expectedTargetChatId = extractChatId(requested) || msgChatId || null;
    let tabId = null;
    let freshPendingSet = false;
    try {
      if (!expectedTargetChatId && !allowCreateChat && !injectOnly) {
        throw bridgeError(
          "CHAT_BINDING_REQUIRED",
          "未绑定 Gemini 对话且禁止静默新建对话；请先绑定对话或显式允许新建"
        );
      }
      const resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
      tabId = resolved.tab.id;
      await setContentSession(tabId, sid, resolved.expectedUrl, sessionNonce);
      try { pushShellStateToControlledTab(); } catch (e) {}
      // Navigation is verified and the content script is bound; allow the new
      // chat URL that Gemini assigns after sending to be reported/bound.
      clearTransitionIfMatches(tabId, sid);
      activeTurnLease = {
        advisor_session_id: sid,
        ag_session_id: dispatchAgSid,
        session_nonce: sessionNonce,
        chat_id: msgChatId || extractChatId(resolved.expectedUrl || "") || null,
        turn_id: dispatchTurnId,
        request_id: daemonRequestId,
        retry_of_turn_id:
          typeof msg.retry_of_turn_id === "string" && msg.retry_of_turn_id.trim()
            ? msg.retry_of_turn_id.trim().slice(0, 120)
            : null,
        bridge_epoch: msgBridgeEpoch,
        allow_create_chat: allowCreateChat,
        expected_chat_url: resolved.expectedUrl || null,
        started_at: Date.now(),
      };
      if (!extractChatId(resolved.expectedUrl) && !isValidChatUrl(resolved.chatUrl || "")) {
        markFreshBindPending(sid);
        freshPendingSet = true;
      }
      const requestId = `req_${Date.now()}_${++promptCounter}`;
      const response = await sendToContent(tabId, {
        type: "AG_ADVISOR_SEND_PROMPT",
        request_id: daemonRequestId || requestId,
        prompt: typeof msg.prompt === "string" ? msg.prompt : "",
        advisor_session_id: sid,
        ag_session_id: dispatchAgSid,
        turn_id: dispatchTurnId,
        retry_of_turn_id: msg.retry_of_turn_id || null,
        bridge_epoch: msgBridgeEpoch,
        session_nonce: sessionNonce,
        chat_id: msgChatId,
        allow_create_chat: allowCreateChat,
        mode: msg.mode || "review",
        task_id: msg.task_id || null,
        idempotency_key: idempotencyKey,
        handoff_id: msg.handoff_id || null,
        auto_submit_mode: msg.auto_submit_mode || null,
        stage: msg.stage || null,
        inject_only: injectOnly,
        expected_chat_url: resolved.expectedUrl,
        silent: true,
        ui_prefs: msg.ui_prefs && typeof msg.ui_prefs === "object" ? msg.ui_prefs : null,
        model_policy: msg.model_policy && typeof msg.model_policy === "object" ? msg.model_policy : null,
      });
      if (!response || !response.ok) {
        const err = extractRespError(response, "PROMPT_SEND_FAILED", "prompt_send_failed");
        const wrapped = bridgeError(err.code, err.message);
        wrapped.modelFields = pickModelPolicyFields(response);
        if (!wrapped.modelFields.model_enforce_failed && /MODEL_ENFORCE|UI_MODEL/.test(String(err.code || ""))) {
          wrapped.modelFields.model_enforce_failed = true;
        }
        if (!wrapped.modelFields.thinking_enforce_failed && /THINKING_ENFORCE|UI_THINKING/.test(String(err.code || ""))) {
          wrapped.modelFields.thinking_enforce_failed = true;
        }
        throw wrapped;
      }
      if (injectOnly) {
        if (response.ui_state) {
          reportUiState(sid, response.ui_state.chat_url || resolved.chatUrl || null, response.ui_state, tabId);
        }
        if (shouldAck) {
          sendDispatchAck(msg, true, {
            duplicate: Boolean(response && response.duplicate),
            idempotency_key: idempotencyKey,
            task_id: (response && response.task_id) || msg.task_id || null,
            handoff_id: (response && response.handoff_id) || msg.handoff_id || null,
            method: response && response.method,
            chat_url: response && response.chat_url,
            request_id: response && response.request_id,
            injected_at_ms: response && response.injected_at_ms,
            submitted_confirmed: false,
            submit_confirmation: "inject_only",
            inject_only: true,
            stage: "INJECTED",
            bridge_epoch: msgBridgeEpoch,
            session_nonce: sessionNonce,
            chat_id: msgChatId,
            request_id: (response && response.request_id) || daemonRequestId,
          });
        }
        clearActiveLeaseForTurn(dispatchTurnId, sid);
        return response;
      }
      if (response.ui_state) {
        reportUiState(sid, response.ui_state.chat_url || resolved.chatUrl || null, response.ui_state, tabId);
      }
      const returnedUrl = isValidChatUrl(response.chat_url || "") ? response.chat_url : null;
      const expectedChatIdForSend = extractChatId(resolved.expectedUrl) || msgChatId || null;
      if (
        returnedUrl &&
        expectedChatIdForSend &&
        extractChatId(returnedUrl) !== expectedChatIdForSend
      ) {
        clearActiveLeaseForTurn(dispatchTurnId, sid);
        throw bridgeError(
          "SILENT_NEW_CHAT_DETECTED",
          `检测到 Gemini 静默切换到新对话: ${returnedUrl}（预期 ${expectedChatIdForSend}）`
        );
      }
      if (expectedChatIdForSend) {
        const liveNow = (await getTabSafe(tabId)) || resolved.tab;
        const liveNowChatId = extractChatId((liveNow && liveNow.url) || "");
        if (liveNowChatId && liveNowChatId !== expectedChatIdForSend) {
          clearActiveLeaseForTurn(dispatchTurnId, sid);
          throw bridgeError(
            "SILENT_NEW_CHAT_DETECTED",
            `检测到 Gemini 静默切换到新对话: ${(liveNow && liveNow.url) || ""}`
          );
        }
      }
      const finalUrl = returnedUrl || resolved.chatUrl;
      if (finalUrl) {
        const owner = chatOwnerSid(finalUrl);
        if (owner && owner !== sid) {
          throw bridgeError("CHAT_ALREADY_BOUND", "该 Gemini 对话已绑定到其他会话");
        }
        const live = (await getTabSafe(tabId)) || resolved.tab;
        mapSessionTab(sid, { ...live, id: tabId, windowId: live.windowId }, finalUrl);
        try { pushShellStateToControlledTab(); } catch (e) {}
        queueChatBind(sid, finalUrl);
        clearFreshBindPending(sid);
        freshPendingSet = false;
      }
      try { pushShellStateToControlledTab(); } catch (e) {}
      if (idempotencyKey) {
        recordDispatchIdempotency(idempotencyKey, {
          task_id: (response && response.task_id) || msg.task_id || null,
          handoff_id: (response && response.handoff_id) || msg.handoff_id || null,
          ts_ms: Date.now(),
        });
      }
      if (shouldAck) {
        sendDispatchAck(msg, true, {
          duplicate: Boolean(response && response.duplicate),
          idempotency_key: idempotencyKey,
          task_id: (response && response.task_id) || msg.task_id || null,
          handoff_id: (response && response.handoff_id) || msg.handoff_id || null,
          method: response && response.method,
          chat_url: response && response.chat_url,
          request_id: response && response.request_id,
          submitted_confirmed: response && response.submitted_confirmed,
          submit_confirmation: response && response.submit_confirmation,
          submitted_at_ms: response && response.submitted_at_ms,
          injected_at_ms: response && response.injected_at_ms,
          ...pickModelPolicyFields(response),
        });
      }
      return response;
    } catch (err) {
      if (freshPendingSet) clearFreshBindPending(sid);
      clearActiveLeaseForTurn(dispatchTurnId, sid);
      if (shouldAck) {
        sendDispatchAck(msg, false, {
          idempotency_key: idempotencyKey,
          task_id: msg.task_id || null,
          handoff_id: msg.handoff_id || null,
          inject_only: injectOnly,
          code: (err && err.code) || "DISPATCH_FAILED",
          error: (err && err.message) || String(err),
          ...(err && err.modelFields ? err.modelFields : {}),
          bridge_epoch: msgBridgeEpoch,
          session_nonce: sessionNonce,
          chat_id: msgChatId,
          retry_of_turn_id: msg.retry_of_turn_id || null,
          turn_id: dispatchTurnId,
          ag_session_id: dispatchAgSid,
          request_id: daemonRequestId,
        });
      }
      throw err;
    } finally {
      if (tabId != null) clearTransitionIfMatches(tabId, sid);
    }
  });
}

async function handleActivate(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) {
    throw bridgeError("SESSION_ID_REQUIRED", "activate_gemini_tab 缺少 advisor_session_id");
  }
  const url = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
  if (!url) return { ok: true, skipped: true };
  return enqueuePwaOp(async () => {
    const resolved = await resolveTargetTab(sid, url, {
      forceFresh: false,
      require_visible: Boolean(msg.require_visible ?? msg.shell_visible ?? false),
      defer_if_draft: msg.defer_if_draft !== false,
    });
    if (resolved && resolved.ok === false) {
      const reason = resolved.reason || "not_visible";
      const code = reason === "draft_protected" ? "DRAFT_PROTECTED" : "NOT_VISIBLE";
      const text = reason === "draft_protected" ? "draft_protected" : "not_visible";
      try {
        sendJson({
          type: "bridge_error",
          advisor_session_id: sid,
          code,
          message: text,
          draft_len: resolved.draft_len || 0,
          composing: resolved.composing === true,
        });
      } catch (e) {}
      return { ok: false, reason };
    }
    setActiveSession(sid);
    const tabId = resolved.tab.id;
    try {
      try {
        await setContentSession(tabId, sid, resolved.expectedUrl);
      } catch (e) {}
      try { pushShellStateToControlledTab(); } catch (e) {}
      const live = (await getTabSafe(tabId)) || resolved.tab;
      if (!matchesExpectedChatUrl(url, live.url || "")) {
        throw bridgeError(
          "CHAT_BIND_MISMATCH",
          `激活目标与绑定地址不一致: ${live.url || "(empty)"}`
        );
      }
      if (isValidChatUrl(live.url || "")) {
        const owner = chatOwnerSid(live.url);
        if (owner && owner !== sid) {
          throw bridgeError("CHAT_ALREADY_BOUND", "该 Gemini 对话已绑定到其他会话");
        }
        mapSessionTab(sid, live, live.url);
        try { pushShellStateToControlledTab(); } catch (e) {}
        queueChatBind(sid, live.url);
      }
      try { pushShellStateToControlledTab(); } catch (e) {}
      return { ok: true, tab_id: tabId, window_id: resolved.pwaId, chat_url: live.url || url };
    } finally {
      clearTransitionIfMatches(tabId, sid);
    }
  });
}

async function handleFork(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) {
    throw bridgeError("SESSION_ID_REQUIRED", "fork_gemini_chat 缺少 advisor_session_id");
  }
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    // Drop any stale target for this session; never reuse a parent Gemini chat
    // in place. The new child chat starts at the fresh-chat URL (/app).
    for (const [tabId, mapped] of Array.from(tabSessions.entries())) {
      if (mapped === sid) tabSessions.delete(tabId);
    }
    sessionTargets.delete(sid);
    lastBoundSent.delete(sid);
    pendingChatBinds.delete(sid);
    const resolved = await resolveTargetTab(sid, getDefaultGemUrl(), { forceFresh: true });
    const tabId = resolved.tab.id;
    let freshPendingSet = false;
    try {
      const live = (await getTabSafe(tabId)) || resolved.tab;
      if (extractChatId(live.url || "")) {
        throw bridgeError(
          "CHAT_NOT_FRESH",
          "Fork 目标不是全新的 Gemini 对话，已阻止复用父会话聊天"
        );
      }
      await setContentSession(tabId, sid, getDefaultGemUrl());
      // Fresh-chat navigation is verified; let the newly created chat URL be
      // bound to the child session once Gemini updates it.
      clearTransitionIfMatches(tabId, sid);
      const prompt = typeof msg.continue_prompt === "string" ? msg.continue_prompt : "";
      if (prompt.trim()) {
        markFreshBindPending(sid);
        freshPendingSet = true;
        const requestId = `fork_${Date.now()}_${++promptCounter}`;
        const response = await sendToContent(tabId, {
          type: "AG_ADVISOR_SEND_PROMPT",
          request_id: requestId,
          prompt,
          advisor_session_id: sid,
          ag_session_id: msg.ag_session_id || null,
          mode: "fork",
          task_id: null,
          turn_id:
            typeof msg.turn_id === "string" && msg.turn_id.trim()
              ? msg.turn_id.trim().slice(0, 120)
              : null,
          fork_snapshot_id: msg.fork_snapshot_id || null,
          expected_chat_url: getDefaultGemUrl(),
          silent: true,
          ui_prefs: msg.ui_prefs && typeof msg.ui_prefs === "object" ? msg.ui_prefs : null,
          model_policy: msg.model_policy && typeof msg.model_policy === "object" ? msg.model_policy : null,
        });
        if (!response || !response.ok) {
          const err = extractRespError(
            response,
            "FORK_PROMPT_SEND_FAILED",
            "fork_prompt_send_failed"
          );
          throw bridgeError(err.code, err.message);
        }
        const returnedUrl = isValidChatUrl(response.chat_url || "")
          ? response.chat_url
          : null;
        if (returnedUrl) {
          const owner = chatOwnerSid(returnedUrl);
          if (owner && owner !== sid) {
            throw bridgeError("CHAT_ALREADY_BOUND", "Fork 对话地址已绑定到其他会话");
          }
          const latest = (await getTabSafe(tabId)) || live;
          mapSessionTab(sid, latest, returnedUrl);
          queueChatBind(sid, returnedUrl);
          clearFreshBindPending(sid);
          freshPendingSet = false;
        }
      }
      return { ok: true, tab_id: tabId, window_id: resolved.pwaId };
    } catch (err) {
      if (freshPendingSet) clearFreshBindPending(sid);
      throw err;
    } finally {
      clearTransitionIfMatches(tabId, sid);
    }
  });
}

async function handleReset(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  return enqueuePwaOp(async () => {
    if (!sid) {
      tabSessions.clear();
      sessionTargets.clear();
      tabTransitions.clear();
      lastBoundSent.clear();
      pendingChatBinds.clear();
      return { ok: true };
    }
    for (const [tabId, mapped] of Array.from(tabSessions.entries())) {
      if (mapped === sid) tabSessions.delete(tabId);
    }
    sessionTargets.delete(sid);
    lastBoundSent.delete(sid);
    pendingChatBinds.delete(sid);
    const explicitUrl = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
    const targetUrl = explicitUrl || getDefaultGemUrl();
    const forceFresh = Boolean(msg.open_new_chat) || !explicitUrl;
    let resolved;
    try {
      resolved = await resolveTargetTab(sid, targetUrl, { forceFresh });
    } catch (err) {
      if (err && err.code === "PWA_WINDOW_NOT_FOUND") {
        return { ok: true, skipped: true, reason: "PWA_WINDOW_NOT_FOUND" };
      }
      throw err;
    }
    const tabId = resolved.tab.id;
    try {
      mapSessionTab(sid, resolved.tab, resolved.chatUrl);
      if (!extractChatId(resolved.expectedUrl) && !isValidChatUrl(resolved.chatUrl || "")) {
        markFreshBindPending(sid);
      }
      try {
        await sendToContent(
          tabId,
          { type: "AG_ADVISOR_CLEAR_SESSION", advisor_session_id: sid },
          { retries: 5, delayMs: 250 }
        );
      } catch (e) {}
      try {
        await setContentSession(tabId, sid, resolved.expectedUrl);
      } catch (e) {}
      return {
        ok: true,
        tab_id: tabId,
        window_id: resolved.pwaId,
        chat_url: resolved.tab.url || null,
      };
    } finally {
      clearTransitionIfMatches(tabId, sid);
    }
  });
}

function reportBridgeError(sessionId, err, extra) {
  const meta = extra && typeof extra === "object" ? extra : {};
  const code = (err && err.code) || "BRIDGE_ERROR";
  const raw = String((err && err.message) || err || "bridge_error").slice(0, 400);
  const message = formatBridgeError(code, raw);
  lastError = message;
  const sid = cleanSession(sessionId);
  if (isBridgeReady() && sid) {
    const payload = {
      type: "bridge_error",
      advisor_session_id: sid,
      code: String(code),
      message,
    };
    const rawTurn = meta.turn_id || (err && err.turn_id);
    if (typeof rawTurn === "string" && rawTurn.trim()) {
      payload.turn_id = rawTurn.trim().slice(0, 120);
    }
    const rawAg = meta.ag_session_id || (err && err.ag_session_id);
    if (typeof rawAg === "string" && rawAg.trim()) {
      payload.ag_session_id = rawAg.trim().slice(0, 120);
    }
    sendJson(payload);
  }
}

function sanitizeStringList(list, maxItems) {
  const out = [];
  if (!Array.isArray(list)) return out;
  for (const item of list) {
    if (typeof item !== "string") continue;
    const value = item.trim().slice(0, 80);
    if (!value || out.includes(value)) continue;
    out.push(value);
    if (out.length >= maxItems) break;
  }
  return out;
}

function sanitizeUiState(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const model = typeof src.model === "string" && src.model.trim() ? src.model.trim().slice(0, 80) : null;
  const thinking =
    typeof src.thinking === "string" && src.thinking.trim() ? src.thinking.trim().slice(0, 80) : null;
  const controls = src.controls && typeof src.controls === "object" ? src.controls : {};
  const available =
    typeof src.available === "boolean"
      ? src.available
      : Boolean(model || thinking || controls.model || controls.thinking);
  const optBool = (key, fallback) =>
    typeof src[key] === "boolean" ? src[key] : fallback;
  const rawTs = Number(src.ts_ms);
  const tsMs = src.ts_ms != null && Number.isFinite(rawTs) && rawTs > 0 ? Math.floor(rawTs) : null;
  const rawTabId = src.tab_id;
  const tabNum = rawTabId != null ? Number(rawTabId) : NaN;
  const tabId = rawTabId != null && Number.isInteger(tabNum) ? tabNum : null;
  return {
    available,
    model,
    models: sanitizeStringList(src.models, 24),
    thinking,
    thinking_options: sanitizeStringList(src.thinking_options, 24),
    controls: { model: Boolean(controls.model), thinking: Boolean(controls.thinking) },
    composer_ok: optBool("composer_ok", null),
    send_btn_ok: optBool("send_btn_ok", null),
    model_menu_ok: optBool("model_menu_ok", Boolean(controls.model)),
    thinking_ok: optBool("thinking_ok", Boolean(controls.thinking)),
    stop_btn_ok: optBool("stop_btn_ok", null),
    generating: optBool("generating", null),
    visibility_state:
      typeof src.visibility_state === "string" && src.visibility_state.trim()
        ? src.visibility_state.trim().slice(0, 24)
        : null,
    has_focus: optBool("has_focus", null),
    dom_nodes:
      src.dom_nodes != null && Number.isInteger(Number(src.dom_nodes)) && Number(src.dom_nodes) >= 0
        ? Number(src.dom_nodes)
        : null,
    notification_permission:
      typeof src.notification_permission === "string" && src.notification_permission.trim()
        ? src.notification_permission.trim().slice(0, 24)
        : null,
    options_inspected: optBool("options_inspected", false),
    unavailable_model_notice:
      typeof src.unavailable_model_notice === "string" && src.unavailable_model_notice.trim()
        ? src.unavailable_model_notice.trim().slice(0, 240)
        : null,
    bypass_disallowed: true,
    ts_ms: tsMs,
    tab_id: tabId,
    session_url: typeof src.session_url === "string" ? src.session_url.slice(0, 500) : null,
    error: typeof src.error === "string" && src.error.trim() ? src.error.trim().slice(0, 160) : null,
    chat_url: typeof src.chat_url === "string" ? src.chat_url.slice(0, 500) : null,
    source: typeof src.source === "string" ? src.source.slice(0, 40) : "dom",
    updated_at: new Date().toISOString(),
  };
}

function buildUnavailableUiState(resp) {
  const code =
    resp && (resp.code || resp.error) ? String(resp.code || resp.error) : "UI_CONTROL_UNAVAILABLE";
  return sanitizeUiState({ available: false, error: code, controls: { model: false, thinking: false } });
}

function reportUiState(sid, chatUrl, rawState, tabId) {
  if (!isBridgeReady()) return false;
  const state = sanitizeUiState(rawState);
  if (state.tab_id == null && tabId != null) {
    const numTab = Number(tabId);
    if (Number.isInteger(numTab)) state.tab_id = numTab;
  }
  const target = sessionTargets.get(sid);
  const initialUrl = isValidChatUrl(chatUrl || "") ? chatUrl : null;
  const stateUrl = isValidChatUrl(state.chat_url || "") ? state.chat_url : null;
  const finalUrl = initialUrl || stateUrl || (target && target.chatUrl) || null;
  return sendJson({
    type: "gemini_ui_state",
    advisor_session_id: sid,
    gemini_chat_url: finalUrl,
    state,
    timestamp: new Date().toISOString(),
  });
}

async function reportMappedUiStates() {
  for (const [sid, target] of Array.from(sessionTargets.entries())) {
    if (!target || target.tabId == null) continue;
    try {
      const resp = await sendToContent(
        target.tabId,
        {
          type: "AG_ADVISOR_GET_UI_STATE",
          advisor_session_id: sid,
          expected_chat_url: target.chatUrl || null,
          inspect: false,
        },
        { retries: 1, delayMs: 100, inject: false }
      );
      if (resp && resp.ok && resp.state) {
        reportUiState(sid, target.chatUrl || resp.state.chat_url || null, resp.state, target.tabId);
      }
    } catch (e) {}
  }
}

let lastReadyUiSyncSid = null;
let lastReadyUiSyncAt = 0;

async function syncUiStateOnReady(msg) {
  const sid = cleanSession(
    msg && (msg.active_session_id || msg.advisor_session_id || msg.gemini_session_id)
  );
  if (!sid) return { ok: false, reason: "no_active_session" };
  const now = Date.now();
  if (sid === lastReadyUiSyncSid && now - lastReadyUiSyncAt < 1500) {
    return { ok: true, throttled: true };
  }
  lastReadyUiSyncSid = sid;
  lastReadyUiSyncAt = now;
  let chatUrl =
    msg && typeof msg.gemini_chat_url === "string" && isValidChatUrl(msg.gemini_chat_url)
      ? msg.gemini_chat_url
      : null;
  if (!chatUrl && msg && Array.isArray(msg.sessions_summary)) {
    const entry = msg.sessions_summary.find(
      (item) =>
        item &&
        (item.advisor_session_id === sid || item.session_id === sid) &&
        typeof item.gemini_chat_url === "string" &&
        isValidChatUrl(item.gemini_chat_url)
    );
    if (entry) chatUrl = entry.gemini_chat_url;
  }
  if (!chatUrl) {
    const target = sessionTargets.get(sid);
    if (target && target.chatUrl && isValidChatUrl(target.chatUrl)) chatUrl = target.chatUrl;
  }
  if (!chatUrl) return { ok: false, reason: "no_bound_chat_url" };
  try {
    const response = await handleUiStateCommand({
      type: "get_gemini_ui_state",
      advisor_session_id: sid,
      gemini_chat_url: chatUrl,
      inspect: false,
    });
    return { ok: Boolean(response && response.ok), state: response && response.state };
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e || "ui_sync_failed") };
  }
}

async function handleUiStateCommand(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "set_gemini_ui 缺少 advisor_session_id");
  const isSet = msg.type === "set_gemini_ui";
  if (isSet) {
    const leaseErr = checkActiveLeaseOwnership(msg, sid, "set_gemini_ui");
    if (leaseErr) throw leaseErr;
  }
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    const requested = isGeminiUrl(msg.gemini_chat_url)
      ? msg.gemini_chat_url
      : isGeminiUrl(msg.expected_chat_url)
      ? msg.expected_chat_url
      : null;
    const resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
    const tabId = resolved.tab.id;
    try {
      await setContentSession(tabId, sid, resolved.expectedUrl, msg.session_nonce);
      clearTransitionIfMatches(tabId, sid);
      const response = await sendToContent(
        tabId,
        isSet
          ? {
              type: "AG_ADVISOR_SET_UI_STATE",
              advisor_session_id: sid,
              expected_chat_url: resolved.expectedUrl,
              model: typeof msg.model === "string" ? msg.model.slice(0, 80) : null,
              thinking: typeof msg.thinking === "string" ? msg.thinking.slice(0, 80) : null,
            }
          : {
              type: "AG_ADVISOR_GET_UI_STATE",
              advisor_session_id: sid,
              expected_chat_url: resolved.expectedUrl,
              inspect: msg.inspect !== false,
            },
        { retries: 6, delayMs: 220 }
      );
      const state = response && response.state ? response.state : buildUnavailableUiState(response);
      const live = (await getTabSafe(tabId)) || resolved.tab;
      reportUiState(sid, (state && state.chat_url) || resolved.chatUrl || live.url || null, state, tabId);
      return response || { ok: false, code: "UI_STATE_EMPTY", state: sanitizeUiState(state) };
    } finally {
      clearTransitionIfMatches(tabId, sid);
    }
  });
}

async function handleBridgeDiag(msg) {
  let tabs = [];
  try {
    if (typeof chrome !== "undefined" && chrome && chrome.tabs && typeof chrome.tabs.query === "function") {
      tabs = await chrome.tabs.query({});
    }
  } catch (e) {}
  const tabRows = [];
  for (const tab of tabs) {
    if (!tab) continue;
    const url = String(tab.url || tab.pendingUrl || "");
    const gemini = /gemini\.google\.com/i.test(url);
    tabRows.push({
      tab_id: tab.id != null ? tab.id : null,
      window_id: tab.windowId != null ? tab.windowId : null,
      active: Boolean(tab.active),
      title: String(tab.title || "").slice(0, 80),
      gemini,
      url_kind: gemini ? "gemini" : (url ? "other" : "blank"),
    });
  }
  let contentDiag = null;
  try {
    const controlled = getControlledTabId();
    if (controlled != null) {
      contentDiag = await sendToContent(
        controlled,
        { type: "AG_ADVISOR_GET_BRIDGE_DIAG" },
        { retries: 2, delayMs: 120, attemptTimeoutMs: 900, totalTimeoutMs: 2000 }
      );
    }
  } catch (e) {
    contentDiag = null;
  }
  const payload = {
    type: "bridge_diag_ack",
    ok: true,
    advisor_session_id: cleanSession(msg && msg.advisor_session_id),
    tab_count: tabRows.length,
    gemini_tab_count: tabRows.filter((t) => t.gemini).length,
    tabs: tabRows.slice(0, 30),
    controlled_tab_id: getControlledTabId(),
    mapped_session_count: sessionTargets.size,
    content: contentDiag,
    soft_refresh_max_nodes: (contentDiag && contentDiag.soft_refresh_max_nodes) || 12000,
    ts_ms: Date.now(),
  };
  sendJson(payload);
  return payload;
}

function sendProxyStopAck(msg, sid, result, err) {
  const ok = !err && Boolean(result && result.ok);
  const payload = {
    type: "proxy_stop_ack",
    advisor_session_id: sid || null,
    turn_id:
      typeof msg.turn_id === "string" && msg.turn_id.trim()
        ? msg.turn_id.trim().slice(0, 120)
        : result && result.turn_id
        ? String(result.turn_id).trim().slice(0, 120)
        : null,
    ag_session_id:
      typeof msg.ag_session_id === "string" && msg.ag_session_id.trim()
        ? msg.ag_session_id.trim().slice(0, 120)
        : null,
    request_id: typeof msg.request_id === "string" ? msg.request_id.slice(0, 120) : null,
    ok,
    stopped: Boolean(result && result.stopped),
    already_stopped: Boolean(result && result.already_stopped),
    code: err ? (err.code || "STOP_FAILED") : (result && result.code) || (ok ? null : "STOP_FAILED"),
    message: err
      ? String((err && err.message) || err || "stop_failed").slice(0, 300)
      : (result && result.message) || null,
    chat_url: (result && result.chat_url) || null,
    ...leaseFieldsFromMsgOrPayload(msg),
    timestamp: Date.now(),
  };
  sendJson(payload);
  return payload;
}

async function handleStopGeneration(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "proxy_stop_generation 缺少 advisor_session_id");
  const leaseErr = checkActiveLeaseOwnership(msg, sid, "proxy_stop_generation");
  if (leaseErr) {
    sendProxyStopAck(msg, sid, null, leaseErr);
    throw leaseErr;
  }
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    let tabId = null;
    try {
      const requested = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
      const resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
      tabId = resolved.tab.id;
      await setContentSession(tabId, sid, resolved.expectedUrl);
      const response = await sendToContent(
        tabId,
        {
          type: "AG_ADVISOR_STOP_GENERATION",
          advisor_session_id: sid,
          ag_session_id: msg.ag_session_id || null,
          turn_id:
            typeof msg.turn_id === "string" && msg.turn_id.trim()
              ? msg.turn_id.trim().slice(0, 120)
              : null,
          expected_chat_url: resolved.expectedUrl,
        },
        { retries: 4, delayMs: 160 }
      );
      sendProxyStopAck(msg, sid, response || null, null);
      clearActiveLeaseForTurn(msg.turn_id || null, sid);
      return response;
    } catch (err) {
      sendProxyStopAck(msg, sid, null, err);
      throw err;
    } finally {
      if (tabId != null) clearTransitionIfMatches(tabId, sid);
    }
  });
}

function sendProxyUploadAck(msg, sid, result, err) {
  const ok = !err && Boolean(result && result.ok);
  const payload = {
    type: "proxy_upload_ack",
    advisor_session_id: sid || null,
    turn_id:
      typeof msg.turn_id === "string" && msg.turn_id.trim()
        ? msg.turn_id.trim().slice(0, 120)
        : result && result.turn_id
        ? String(result.turn_id).trim().slice(0, 120)
        : null,
    ag_session_id:
      typeof msg.ag_session_id === "string" && msg.ag_session_id.trim()
        ? msg.ag_session_id.trim().slice(0, 120)
        : null,
    upload_id: typeof msg.upload_id === "string" ? msg.upload_id.slice(0, 80) : null,
    name: typeof msg.name === "string" ? msg.name.slice(0, 180) : null,
    mime: typeof msg.mime === "string" ? msg.mime.slice(0, 120) : null,
    size_bytes: typeof msg.size_bytes === "number" ? msg.size_bytes : null,
    ok,
    code: err ? (err.code || "UPLOAD_FAILED") : (result && result.code) || (ok ? null : "UPLOAD_FAILED"),
    error: err
      ? String((err && err.message) || err || "upload_failed").slice(0, 300)
      : (result && (result.message || result.error)) || null,
    message: result && result.message ? String(result.message).slice(0, 300) : null,
    method: result && result.method ? String(result.method).slice(0, 80) : null,
    chat_url: (result && result.chat_url) || null,
    ...leaseFieldsFromMsgOrPayload(msg),
    timestamp: Date.now(),
  };
  sendJson(payload);
  return payload;
}

async function handleUploadAttachment(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "proxy_upload_attachment 缺少 advisor_session_id");
  const leaseErr = checkActiveLeaseOwnership(msg, sid, "proxy_upload_attachment");
  if (leaseErr) {
    sendProxyUploadAck(msg, sid, null, leaseErr);
    throw leaseErr;
  }
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    let tabId = null;
    try {
      const requested = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
      const resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
      tabId = resolved.tab.id;
      await setContentSession(tabId, sid, resolved.expectedUrl);
      const response = await sendToContent(
        tabId,
        {
          type: "AG_ADVISOR_UPLOAD_ATTACHMENT",
          upload_id: typeof msg.upload_id === "string" ? msg.upload_id.slice(0, 80) : null,
          advisor_session_id: sid,
          ag_session_id: msg.ag_session_id || null,
          turn_id:
            typeof msg.turn_id === "string" && msg.turn_id.trim()
              ? msg.turn_id.trim().slice(0, 120)
              : null,
          expected_chat_url: resolved.expectedUrl,
          name: typeof msg.name === "string" ? msg.name.slice(0, 180) : "attachment.bin",
          mime: typeof msg.mime === "string" ? msg.mime.slice(0, 120) : "application/octet-stream",
          size_bytes: typeof msg.size_bytes === "number" ? msg.size_bytes : null,
          data_b64: typeof msg.data_b64 === "string" ? msg.data_b64 : "",
          mode: "inline",
        },
        { retries: 6, delayMs: 220 }
      );
      sendProxyUploadAck(msg, sid, response || null, null);
      return response;
    } catch (err) {
      sendProxyUploadAck(msg, sid, null, err);
      throw err;
    } finally {
      if (tabId != null) clearTransitionIfMatches(tabId, sid);
    }
  });
}

function sendProxySessionsList(msg, sid, result, err) {
  const payload = {
    type: "proxy_sessions_list",
    advisor_session_id: sid || null,
    request_id: typeof msg.request_id === "string" ? msg.request_id.slice(0, 120) : null,
    ok: !err && Boolean(result && result.ok !== false),
    code: err ? (err.code || "SESSIONS_FAILED") : (result && result.code) || null,
    message: err
      ? String((err && err.message) || err || "sessions_failed").slice(0, 300)
      : (result && result.message) || null,
    chat_url: (result && result.chat_url) || null,
    sessions: result && Array.isArray(result.sessions) ? result.sessions.slice(0, 40) : [],
    timestamp: Date.now(),
  };
  sendJson(payload);
  return payload;
}

async function handleSessionsList(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "proxy_sessions_list 缺少 advisor_session_id");
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    let tabId = null;
    try {
      const requested = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
      const resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
      tabId = resolved.tab.id;
      await setContentSession(tabId, sid, resolved.expectedUrl);
      const response = await sendToContent(
        tabId,
        {
          type: "AG_ADVISOR_GET_SESSIONS",
          advisor_session_id: sid,
          expected_chat_url: resolved.expectedUrl,
        },
        { retries: 5, delayMs: 200 }
      );
      sendProxySessionsList(
        msg,
        sid,
        {
          ...(response || {}),
          ok: response ? response.ok !== false : false,
          chat_url: (response && response.chat_url) || resolved.expectedUrl,
        },
        null
      );
      return response;
    } catch (err) {
      sendProxySessionsList(msg, sid, null, err);
      throw err;
    } finally {
      if (tabId != null) clearTransitionIfMatches(tabId, sid);
    }
  });
}

function sendProxySessionSnapshot(msg, sid, result, err) {
  const payload = {
    type: "proxy_session_snapshot",
    advisor_session_id: sid || null,
    request_id: typeof msg.request_id === "string" ? msg.request_id.slice(0, 120) : null,
    ok: !err && Boolean(result && result.ok),
    code: err ? (err.code || "SWITCH_FAILED") : (result && result.code) || null,
    message: err
      ? String((err && err.message) || err || "switch_failed").slice(0, 300)
      : (result && result.message) || null,
    session_id:
      (typeof msg.session_id === "string" && msg.session_id.slice(0, 120)) ||
      (result && result.session_id) ||
      null,
    url: typeof msg.url === "string" ? msg.url.slice(0, 2048) : null,
    chat_url: (result && result.chat_url) || null,
    title: result && result.title ? String(result.title).slice(0, 200) : null,
    turns: result && Array.isArray(result.turns) ? result.turns.slice(-40) : [],
    active_model: result && result.active_model ? String(result.active_model).slice(0, 80) : null,
    active_thinking: result && result.active_thinking ? String(result.active_thinking).slice(0, 80) : null,
    timestamp: Date.now(),
  };
  sendJson(payload);
  return payload;
}

async function handleSwitchSession(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "proxy_switch_session 缺少 advisor_session_id");
  if (!isValidChatUrl(msg.url || "")) {
    throw bridgeError("INVALID_GEMINI_URL", "proxy_switch_session 需要有效的 Gemini 对话地址");
  }
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    let tabId = null;
    try {
      const targetUrl = msg.url;
      const resolved = await resolveTargetTab(sid, targetUrl, { forceFresh: false });
      tabId = resolved.tab.id;
      await setContentSession(tabId, sid, resolved.expectedUrl);
      clearTransitionIfMatches(tabId, sid);
      const finalUrl = resolved.chatUrl || resolved.expectedUrl || targetUrl;
      const owner = chatOwnerSid(finalUrl);
      if (owner && owner !== sid) {
        throw bridgeError("CHAT_ALREADY_BOUND", "该 Gemini 对话已属于其他会话，已阻止跨会话绑定");
      }
      queueChatBind(sid, finalUrl);
      clearFreshBindPending(sid);
      const response = await sendToContent(
        tabId,
        {
          type: "AG_ADVISOR_SWITCH_SESSION",
          advisor_session_id: sid,
          session_id: typeof msg.session_id === "string" ? msg.session_id.slice(0, 120) : null,
          url: finalUrl,
          expected_chat_url: resolved.expectedUrl,
        },
        { retries: 12, delayMs: 250 }
      );
      if (response && response.ok && response.chat_url && isValidChatUrl(response.chat_url)) {
        const live = (await getTabSafe(tabId)) || resolved.tab;
        mapSessionTab(sid, live, response.chat_url);
        queueChatBind(sid, response.chat_url);
      }
      sendProxySessionSnapshot(msg, sid, response || null, null);
      return response;
    } catch (err) {
      sendProxySessionSnapshot(msg, sid, null, err);
      throw err;
    } finally {
      if (tabId != null) clearTransitionIfMatches(tabId, sid);
    }
  });
}

function sendPermissionResolved(sid, msg, ok, clickedLabel, errorCode, extra) {
  if (!isBridgeReady()) return false;
  const info = extra && typeof extra === "object" ? extra : {};
  const stillVisible = info.still_visible === true;
  return sendJson({
    type: "permission_prompt_resolved",
    advisor_session_id: sid,
    gemini_chat_url: isValidChatUrl(msg.gemini_chat_url || "") ? msg.gemini_chat_url : null,
    request_id: typeof msg.request_id === "string" ? msg.request_id : null,
    tool_name: typeof msg.tool_name === "string" ? msg.tool_name : null,
    fingerprint: typeof info.fingerprint === "string" ? info.fingerprint : null,
    decision: msg.decision === "deny" ? "deny" : "allow",
    ok: Boolean(ok),
    resolved: Boolean(ok) && !stillVisible,
    still_visible: stillVisible,
    clicked_label: clickedLabel || null,
    clicked_kind: typeof info.clicked_kind === "string" ? info.clicked_kind : null,
    code: typeof info.code === "string" ? info.code : null,
    error: errorCode || info.error || null,
  });
}

async function handlePermissionDecision(msg) {
  const sid = cleanSession(msg.advisor_session_id);
  if (!sid) throw bridgeError("SESSION_ID_REQUIRED", "permission_decision 缺少 advisor_session_id");
  return enqueuePwaOp(async () => {
    setActiveSession(sid);
    const requested = isGeminiUrl(msg.gemini_chat_url) ? msg.gemini_chat_url : null;
    let resolved;
    try {
      resolved = await resolveTargetTab(sid, requested, { forceFresh: false });
    } catch (err) {
      sendPermissionResolved(sid, msg, false, null, (err && err.code) || "PWA_WINDOW_NOT_FOUND", {
        still_visible: true,
        code: (err && err.code) || "PWA_WINDOW_NOT_FOUND",
      });
      throw err;
    }
    const tabId = resolved.tab.id;
    try {
      const live = (await getTabSafe(tabId)) || resolved.tab;
      if (!matchesExpectedChatUrl(resolved.expectedUrl, live.url || "")) {
        sendPermissionResolved(sid, msg, false, null, "CHAT_BIND_MISMATCH", {
          still_visible: true,
          code: "CHAT_BIND_MISMATCH",
        });
        throw bridgeError("CHAT_BIND_MISMATCH", `permission target chat mismatch: ${live.url || "(empty)"}`);
      }
      const response = await sendToContent(
        tabId,
        {
          type: "AG_ADVISOR_ANSWER_PERMISSION",
          advisor_session_id: sid,
          expected_chat_url: resolved.expectedUrl || live.url || null,
          request_id: typeof msg.request_id === "string" ? msg.request_id : null,
          tool_name: typeof msg.tool_name === "string" ? msg.tool_name : null,
          decision: msg.decision === "deny" ? "deny" : "allow",
          remember: Boolean(msg.remember),
          button_label: typeof msg.button_label === "string" ? msg.button_label.slice(0, 100) : null,
        },
        { retries: 4, delayMs: 200 }
      );
      const ok =
        Boolean(response && response.ok) &&
        Boolean(response && response.still_visible !== true) &&
        Boolean(response && response.code !== "PERMISSION_STILL_VISIBLE");
      const legacyOk = Boolean(response && response.ok);
      sendPermissionResolved(
        sid,
        msg,
        ok,
        legacyOk ? response.clicked_label || null : null,
        ok ? null : (response && (response.code || response.error)) || "PERMISSION_ANSWER_FAILED",
        {
          still_visible: response ? Boolean(response.still_visible) : true,
          clicked_kind: response && response.clicked_kind ? response.clicked_kind : null,
          code: response && response.code ? response.code : null,
          error: response && response.error ? response.error : null,
          fingerprint: response && response.fingerprint ? response.fingerprint : null,
        }
      );
      return response;
    } finally {
      clearTransitionIfMatches(tabId, sid);
    }
  });
}

function reportBindErrorOnce(sid, code, message) {
  const key = `${sid}|${code}|${message}`;
  const now = Date.now();
  if (now - (bindErrorThrottle.get(key) || 0) < 8000) return;
  if (bindErrorThrottle.size >= 200) {
    for (const [k, ts] of bindErrorThrottle.entries()) {
      if (now - ts >= 60000) bindErrorThrottle.delete(k);
    }
    while (bindErrorThrottle.size >= 200) {
      const oldest = bindErrorThrottle.keys().next().value;
      if (oldest === undefined) break;
      bindErrorThrottle.delete(oldest);
    }
  }
  bindErrorThrottle.set(key, now);
  reportBridgeError(sid, bridgeError(code, message));
}

function queueChatBind(sessionId, url) {
  const sid = cleanSession(sessionId);
  if (!sid || !isValidChatUrl(url)) return;
  const owner = chatOwnerSid(url);
  if (owner && owner !== sid) {
    reportBindErrorOnce(
      sid,
      "CHAT_ALREADY_BOUND",
      "该 Gemini 对话已属于其他会话，已阻止跨会话绑定"
    );
    return;
  }
  if (lastBoundSent.get(sid) === url && !pendingChatBinds.has(sid)) return;
  if (pendingChatBinds.get(sid) === url) return;
  pendingChatBinds.set(sid, url);
  flushPendingBinds();
}

function flushPendingBinds() {
  if (!isBridgeReady()) return;
  for (const [sid, url] of Array.from(pendingChatBinds.entries())) {
    if (lastBoundSent.get(sid) === url) {
      pendingChatBinds.delete(sid);
      continue;
    }
    if (sendJson({ type: "gemini_chat_bound", advisor_session_id: sid, gemini_chat_url: url })) {
      lastBoundSent.set(sid, url);
      pendingChatBinds.delete(sid);
    }
  }
}

async function remindBoundTabs() {
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  } catch (e) {
    return;
  }
  for (const tab of tabs) {
    if (!tab || tab.id == null) continue;
    const sid = tabSessions.get(tab.id);
    if (!sid) continue;
    if (pwaWindowId != null && tab.windowId !== pwaWindowId) continue;
    const target = sessionTargets.get(sid);
    const expected =
      target && target.tabId === tab.id ? target.chatUrl || null : null;
    try {
      await sendToContent(
        tab.id,
        {
          type: "AG_ADVISOR_SET_SESSION",
          advisor_session_id: sid,
          expected_chat_url: expected,
          request_url_report: true,
        },
        { retries: 1, delayMs: 100, inject: false }
      );
    } catch (e) {}
  }
}

async function enforceSingleGeminiTab(reason) {
  try {
    const scan = await getPwaWindowContext();
    const pwaId = scan && scan.window && scan.window.id != null ? scan.window.id : pwaWindowId;
    if (pwaId == null) return { ok: false, skipped: "no_pwa_window" };
    const tabs = (await queryWindowTabs(pwaId)).filter((tab) => tab && tab.id != null);
    if (tabs.length <= 1) return { ok: true, kept: tabs[0] ? tabs[0].id : null, closed: [] };
    const ids = new Set(tabs.map((tab) => tab.id));
    let keep = null;
    const activeTarget = activeAdvisorSessionId
      ? sessionTargets.get(activeAdvisorSessionId)
      : null;
    if (
      activeTarget &&
      (activeTarget.windowId == null || activeTarget.windowId === pwaId) &&
      ids.has(activeTarget.tabId)
    ) {
      keep = activeTarget.tabId;
    }
    if (keep == null) {
      for (const [, target] of sessionTargets.entries()) {
        if (
          target &&
          (target.windowId == null || target.windowId === pwaId) &&
          ids.has(target.tabId)
        ) {
          keep = target.tabId;
          break;
        }
      }
    }
    if (keep == null) {
      const geminiTabs = tabs.filter((tab) => isGeminiUrl(tab.url || tab.pendingUrl || ""));
      const pick =
        geminiTabs.find((tab) => tab.active) ||
        geminiTabs[0] ||
        tabs.find((tab) => tab.active) ||
        tabs[0];
      keep = pick ? pick.id : null;
    }
    if (keep == null) return { ok: true, kept: null, closed: [] };
    const closed = [];
    for (const tab of tabs) {
      if (tab.id === keep) continue;
      try {
        await chrome.tabs.remove(tab.id);
        closed.push(tab.id);
        tabSessions.delete(tab.id);
        tabTransitions.delete(tab.id);
      } catch (e) {}
    }
    if (closed.length) {
      try {
        sendBridgeHealth("single_tab_cleanup");
      } catch (e) {}
    }
    return { ok: true, kept: keep, closed, reason: reason || "enforce_single" };
  } catch (e) {
    return { ok: false, error: String((e && e.message) || e || "error").slice(0, 160) };
  }
}

function getStatus() {
  return {
    ok: true,
    connected: isBridgeReady(),
    socket_open: isSocketOpen(),
    authed,
    connecting,
    active_session_id: activeAdvisorSessionId,
    pwa_window_id: pwaWindowId,
    pwa_windows: pwaWindowDiag.map((d) => ({
      window_id: d.window_id,
      window_type: d.window_type,
      focused: d.focused,
      tab_count: d.tab_count,
      gemini_tab_count: d.gemini_tab_count,
    })),
    local_port: handshakeInfo && handshakeInfo.local_port ? handshakeInfo.local_port : 28799,
    default_gem_url: getDefaultGemUrl(),
    last_error: lastError,
    tracked_tabs: tabSessions.size,
    shell_state: shellState,
  };
}

function resolveMappedSidForTab(tabId, payloadSid) {
  const mappedSid = tabId != null ? cleanSession(tabSessions.get(tabId)) : null;
  if (!mappedSid) return { error: "TAB_NOT_MAPPED" };
  const claimedSid = cleanSession(payloadSid);
  if (claimedSid && claimedSid !== mappedSid) return { error: "SESSION_TAB_MISMATCH" };
  return { sid: mappedSid };
}

function chatUrlMatchesTarget(sid, chatUrl) {
  if (!isValidChatUrl(chatUrl)) return true;
  const target = sessionTargets.get(sid);
  if (!target || !target.chatUrl) return true;
  const expectedId = extractChatId(target.chatUrl);
  const actualId = extractChatId(chatUrl);
  if (!expectedId || !actualId) return true;
  return expectedId === actualId;
}

function sendTabMessageSafe(tabId, payload) {
  try {
    if (tabId == null || !chrome.tabs || typeof chrome.tabs.sendMessage !== "function") return;
    chrome.tabs.sendMessage(tabId, payload, () => {
      try {
        void chrome.runtime.lastError;
      } catch (e) {}
    });
  } catch (e) {}
}

function getControlledTabId() {
  try {
    if (pwaWindowId == null) return null;
    const activeSid = cleanSession(activeAdvisorSessionId);
    const preferred = activeSid ? sessionTargets.get(activeSid) : null;
    if (preferred && preferred.tabId != null && preferred.windowId === pwaWindowId) {
      return preferred.tabId;
    }
    for (const target of sessionTargets.values()) {
      if (target && target.tabId != null && target.windowId === pwaWindowId) {
        return target.tabId;
      }
    }
    return null;
  } catch (e) {
    return null;
  }
}

function isControlledSender(sender) {
  try {
    if (!sender || !sender.tab || sender.tab.id == null) return false;
    if (
      pwaWindowId != null &&
      sender.tab.windowId != null &&
      sender.tab.windowId !== pwaWindowId
    ) {
      return false;
    }
    return sender.tab.id === getControlledTabId();
  } catch (e) {
    return false;
  }
}

function pickTurnEpoch(payload) {
  const value = payload && payload.turn_epoch;
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? Math.trunc(num) : 0;
}

function pushShellStateToControlledTab(explicitTabId) {
  try {
    const controlled = explicitTabId != null ? explicitTabId : getControlledTabId();
    if (controlled != null) {
      sendTabMessageSafe(controlled, {
        type: "AG_ADVISOR_SET_SHELL_STATE",
        shell_state: shellState,
        controlled: true,
      });
    }
    if (lastShellControlledTabId != null && lastShellControlledTabId !== controlled) {
      sendTabMessageSafe(lastShellControlledTabId, {
        type: "AG_ADVISOR_SET_SHELL_STATE",
        shell_state: shellState,
        controlled: false,
      });
    }
    lastShellControlledTabId = controlled;
  } catch (e) {}
}

function requestShellState() {
  try {
    if (isBridgeReady()) sendJson({ type: "bridge_get_shell_state" });
  } catch (e) {}
  try {
    pushShellStateToControlledTab();
  } catch (e) {}
}

function applyLocalShellCommand(action, msg) {
  try {
    const source = msg && typeof msg === "object" ? msg : {};
    let next =
      shellState && typeof shellState === "object" ? { ...shellState } : {};
    let changed = false;
    if (action === "toggle_focus_css") {
      if (typeof source.focus_css === "boolean") {
        next.focus_css = source.focus_css;
      } else if (typeof next.focus_css === "boolean") {
        next.focus_css = !next.focus_css;
      } else {
        next.focus_css = true;
      }
      changed = true;
    } else if (action === "set_shell_mode") {
      for (const key of ["pinned", "dock_mode", "topmost", "focus_css", "mode", "theme"]) {
        if (source[key] !== undefined) {
          next[key] = source[key];
          changed = true;
        }
      }
    }
    if (changed) {
      shellState = next;
      pushShellStateToControlledTab();
    }
  } catch (e) {}
}

async function handleRuntimeMessage(msg, sender) {
  const type = msg.type;
  const tabId = sender && sender.tab && sender.tab.id != null ? sender.tab.id : null;
  if (type === "AG_ADVISOR_SHELL_FOCUS_ESCAPE") {
    try {
      const controlled = getControlledTabId();
      if (controlled != null && controlled !== tabId) {
        sendTabMessageSafe(controlled, { type: "AG_ADVISOR_SHELL_FOCUS_ESCAPE" });
      }
    } catch (e) {}
    return { ok: true };
  }
  if (type === "AG_ADVISOR_GET_SHELL_STATE") {
    if (pwaWindowId == null) {
      try {
        await refreshPwaDiagnostics(true).catch(() => {});
      } catch (e) {}
    }
    if (isBridgeReady() && !shellState) {
      try {
        sendJson({ type: "bridge_get_shell_state" });
      } catch (e) {}
    }
    return {
      ok: true,
      shell_state: shellState,
      controlled: isControlledSender(sender),
    };
  }
  if (type === "AG_ADVISOR_GET_ACTIONS_SYNC") {
    return { ok: true, ...actionsSync };
  }
  if (type === "AG_ADVISOR_GET_WORKDIR_DIFF") {
    if (!localDaemonToken) return { ok: false, error: "NO_TOKEN" };
    const sid = msg.advisor_session_id || cleanSession(tabSessions.get(tabId)) || null;
    try {
      const resp = await fetch(`${DAEMON_BASE}/api/shell/workdir_diff`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${localDaemonToken}`,
        },
        body: JSON.stringify({ advisor_session_id: sid }),
        cache: "no-store",
      });
      if (!resp.ok) return { ok: false, error: `HTTP_${resp.status}` };
      const data = await resp.json();
      return {
        ok: !data || data.ok !== false,
        has_changes: !!(data && data.has_changes),
        diff: (data && data.diff) || "",
        truncated: !!(data && data.truncated),
        stat: (data && data.stat) || "",
        files: Array.isArray(data && data.files) ? data.files : [],
        workspace_name: (data && data.workspace_name) || "",
        error: (data && data.error) || null,
      };
    } catch (e) {
      return { ok: false, error: String((e && e.message) || e || "FETCH_FAILED") };
    }
  }
  if (type === "AG_ADVISOR_SHELL_CMD") {
    const rawAction =
      typeof msg.action === "string"
        ? msg.action
        : msg.payload &&
            typeof msg.payload === "object" &&
            typeof msg.payload.action === "string"
          ? msg.payload.action
          : "";
    const action = rawAction.trim();
    if (!action) return { ok: false, error: "invalid_action", shell_state: shellState };
    if (
      action === "request_plan_handoff" ||
      action === "resolve_action" ||
      action === "dismiss_action" ||
      action === "revoke_data_grants"
    ) {
      if (!isBridgeReady()) {
        return {
          ok: false,
          queued: false,
          shell_state: shellState,
          error: "bridge_offline",
        };
      }
      const data =
        msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
      const sid =
        data.advisor_session_id ||
        data.sid ||
        msg.advisor_session_id ||
        actionsSync.advisor_session_id ||
        "";
      const directPayload = { type: action, advisor_session_id: sid };
      for (const key of [
        "action_id",
        "card_id",
        "id",
        "option_id",
        "text",
        "content",
        "source",
        "preview_text",
        "is_streaming",
        "url_drifted",
        "ag_session_id",
        "task_id",
        "grant_key",
        "key",
      ]) {
        const value = data[key] !== undefined ? data[key] : msg[key];
        if (value !== undefined) directPayload[key] = value;
      }
      if (
        (action === "resolve_action" || action === "dismiss_action") &&
        directPayload.action_id === undefined
      ) {
        const cardId = data.card_id !== undefined ? data.card_id : msg.card_id;
        const fallbackId = data.id !== undefined ? data.id : msg.id;
        const derived = cardId || fallbackId;
        if (derived) directPayload.action_id = derived;
      }
      let sent = false;
      try {
        sent = !!sendJson(directPayload);
      } catch (e) {
        sent = false;
      }
      return {
        ok: !!sent,
        queued: !!sent,
        shell_state: shellState,
        error: sent ? null : "bridge_offline",
      };
    }
    if (!isBridgeReady()) {
      return { ok: false, error: "bridge_offline", shell_state: shellState };
    }
    const mappedSid = tabId != null ? cleanSession(tabSessions.get(tabId)) : null;
    const sid = mappedSid || cleanSession(activeAdvisorSessionId) || null;
    const payload = {
      type: "bridge_shell_cmd",
      action,
      advisor_session_id: sid,
    };
    for (const key of [
      "pinned",
      "dock_mode",
      "topmost",
      "focus_css",
      "mode",
      "theme",
      "inactive_opacity",
      "anchor",
      "enabled",
      "inactive_translucent",
      "opacity",
    ]) {
      if (msg[key] !== undefined) payload[key] = msg[key];
    }
    let sent = false;
    try {
      sent = !!sendJson(payload);
    } catch (e) {
      sent = false;
    }
    try {
      applyLocalShellCommand(action, msg);
    } catch (e) {}
    return {
      ok: sent,
      queued: sent,
      shell_state: shellState,
      error: sent ? null : "bridge_offline",
    };
  }
  if (type === "AG_ADVISOR_STATUS" || type === "bridge_get_status") {
    return getStatus();
  }
  if (type === "bridge_scan_pwa") {
    await refreshPwaDiagnostics(true).catch(() => {});
    return getStatus();
  }
  if (type === "bridge_connect") {
    connectBridge();
    return getStatus();
  }
  if (type === "bridge_request_session") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const sid = tabId != null ? cleanSession(tabSessions.get(tabId)) : null;
    if (!sid) {
      return { ok: false, advisor_session_id: null, connected: isBridgeReady() };
    }
    const target = sessionTargets.get(sid);
    const expected =
      target && target.tabId === tabId ? target.chatUrl || null : null;
    return {
      ok: true,
      advisor_session_id: sid,
      expected_chat_url: expected,
      connected: isBridgeReady(),
    };
  }
  if (type === "bridge_stream") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    const transition = tabId != null ? getActiveTransition(tabId) : null;
    if (
      transition &&
      !matchesExpectedChatUrl(transition.expectedUrl, chatUrl || "")
    ) {
      return { ok: false, error: "CHAT_MISMATCH_TRANSITION" };
    }
    if (!chatUrlMatchesTarget(sid, chatUrl)) {
      return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const streamPayload = {
      type: "gemini_stream_delta",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      turn_id: payload.turn_id,
      phase: payload.phase === "thinking" ? "thinking" : "answer",
      delta: typeof payload.delta === "string" ? payload.delta : "",
      is_final: Boolean(payload.is_final),
      task_id: payload.task_id || null,
      ...leaseFieldsFromMsgOrPayload(payload),
    };
    const streamTurnEpoch = pickTurnEpoch(payload);
    if (streamTurnEpoch > 0) streamPayload.turn_epoch = streamTurnEpoch;
    if (typeof payload.final_thinking === "string") {
      streamPayload.final_thinking = payload.final_thinking.slice(0, 40000);
    }
    if (typeof payload.final_answer === "string") {
      streamPayload.final_answer = payload.final_answer.slice(0, 40000);
    }
    if (payload.is_final) clearActiveLeaseForTurn(payload.turn_id, sid);
    const sent = sendJson(streamPayload);
    return { ok: sent };
  }
  if (type === "bridge_stream_stalled") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    const transition = tabId != null ? getActiveTransition(tabId) : null;
    if (
      transition &&
      !matchesExpectedChatUrl(transition.expectedUrl, chatUrl || "")
    ) {
      return { ok: false, error: "CHAT_MISMATCH_TRANSITION" };
    }
    if (!chatUrlMatchesTarget(sid, chatUrl)) {
      return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const sent = sendJson({
      type: "gemini_stream_stalled",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      turn_id: payload.turn_id,
      task_id: payload.task_id || null,
      elapsed_ms: Number(payload.elapsed_ms) || 0,
      ...leaseFieldsFromMsgOrPayload(payload),
      turn_epoch: pickTurnEpoch(payload),
    });
    return { ok: sent };
  }
  if (type === "bridge_turn_complete") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) {
      return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const sent = sendJson({
      type: "gemini_turn_complete",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      turn_id: payload.turn_id,
      task_id: payload.task_id || null,
      ...leaseFieldsFromMsgOrPayload(payload),
      turn_epoch: pickTurnEpoch(payload),
    });
    clearActiveLeaseForTurn(payload.turn_id, sid);
    return { ok: sent };
  }
  if (type === "bridge_turn_failed") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url.trim().slice(0, 512) : "";
    const transition = tabId != null ? getActiveTransition(tabId) : null;
    if (
      transition &&
      isValidChatUrl(chatUrl) &&
      !matchesExpectedChatUrl(transition.expectedUrl, chatUrl)
    ) {
      return { ok: false, error: "CHAT_MISMATCH_TRANSITION" };
    }
    if (isValidChatUrl(chatUrl) && !chatUrlMatchesTarget(sid, chatUrl)) {
      return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const reason =
      typeof payload.reason === "string" && payload.reason.trim()
        ? payload.reason.trim().slice(0, 80)
        : "thinking_only_empty";
    const sent = sendJson({
      type: "gemini_turn_failed",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      turn_id: payload.turn_id,
      task_id: payload.task_id || null,
      reason,
      thinking_len: Math.max(0, Math.trunc(Number(payload.thinking_len) || 0)),
      answer_len: Math.max(0, Math.trunc(Number(payload.answer_len) || 0)),
      ...leaseFieldsFromMsgOrPayload(payload),
      turn_epoch: pickTurnEpoch(payload),
    });
    clearActiveLeaseForTurn(payload.turn_id, sid);
    return { ok: sent };
  }
  if (type === "bridge_tracking_aborted") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const reason =
      typeof payload.reason === "string" && payload.reason.trim()
        ? payload.reason.trim().slice(0, 64)
        : "aborted";
    const rawChatUrl = typeof payload.chat_url === "string" ? payload.chat_url.trim() : "";
    const chatUrl = rawChatUrl ? rawChatUrl.slice(0, 512) : null;
    const turnId = typeof payload.turn_id === "string" ? payload.turn_id.trim().slice(0, 120) : null;
    const taskId = typeof payload.task_id === "string" ? payload.task_id.trim().slice(0, 120) : null;
    const sent = sendJson({
      type: "gemini_tracking_aborted",
      advisor_session_id: sid,
      turn_id: turnId,
      task_id: taskId,
      reason,
      chat_url: chatUrl,
      ...leaseFieldsFromMsgOrPayload(payload),
      turn_epoch: pickTurnEpoch(payload),
    });
    clearActiveLeaseForTurn(turnId, sid);
    return { ok: sent };
  }
  if (type === "bridge_action_required") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) {
      return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const sent = sendJson({
      type: "action_required",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      kind: payload.kind || "manual_confirm",
      title: payload.title || "Gemini 需要人工确认",
      options: Array.isArray(payload.options) ? payload.options : [],
      detail: payload.detail && typeof payload.detail === "object" ? payload.detail : {},
      task_id: payload.task_id || null,
      ...leaseFieldsFromMsgOrPayload(payload),
      turn_epoch: pickTurnEpoch(payload),
    });
    return { ok: sent };
  }
  if (type === "bridge_chat_url") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const url = typeof msg.url === "string" ? msg.url : "";
    if (!isValidChatUrl(url)) return { ok: true, ignored: true };
    const mappedSid = tabId != null ? cleanSession(tabSessions.get(tabId)) : null;
    if (!mappedSid) return { ok: true, ignored: true, reason: "unmapped_tab" };
    const claimedSid = cleanSession(msg.advisor_session_id);
    if (claimedSid && claimedSid !== mappedSid) {
      return { ok: false, error: "SESSION_TAB_MISMATCH" };
    }
    const transition = tabId != null ? getActiveTransition(tabId) : null;
    if (transition && !matchesExpectedChatUrl(transition.expectedUrl, url)) {
      return { ok: true, ignored: true, reason: "transition_mismatch" };
    }
    const owner = chatOwnerSid(url);
    if (owner && owner !== mappedSid) {
      reportBindErrorOnce(
        mappedSid,
        "CHAT_ALREADY_BOUND",
        "该 Gemini 对话已属于其他会话，已阻止跨会话绑定"
      );
      return { ok: false, error: "CHAT_ALREADY_BOUND" };
    }
    const binding = evaluateChatUrlBinding(mappedSid, url);
    if (!binding.ok) {
      reportBindErrorOnce(mappedSid, binding.code, binding.message);
      return { ok: false, error: binding.code };
    }
    if (binding.ignored) {
      return { ok: true, ignored: true, reason: binding.reason };
    }
    const liveTab = await getTabSafe(tabId);
    if (pwaWindowId != null && liveTab && liveTab.windowId !== pwaWindowId) {
      return { ok: true, ignored: true, reason: "not_in_pwa_window" };
    }
    mapSessionTab(
      mappedSid,
      { id: tabId, windowId: liveTab ? liveTab.windowId : pwaWindowId, url },
      url
    );
    if (binding.same_chat) return { ok: true, unchanged: true };
    queueChatBind(mappedSid, url);
    clearFreshBindPending(mappedSid);
    return { ok: true };
  }
  if (type === "bridge_error") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const sid = cleanSession(msg.advisor_session_id) || (tabId != null ? cleanSession(tabSessions.get(tabId)) : null);
    if (sid) {
      reportBridgeError(sid, bridgeError(msg.code || "CONTENT_ERROR", String(msg.message || "content_error")), {
        turn_id: msg.turn_id,
        ag_session_id: msg.ag_session_id,
      });
    }
    return { ok: true };
  }
  if (type === "bridge_dispatch_stage") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    if (isStaleBridgeEpoch(payload)) return { ok: false, error: "STALE_BRIDGE_EPOCH" };
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    if (tabId != null && pwaWindowId != null) {
      const live = await getTabSafe(tabId);
      if (live && live.windowId != null && live.windowId !== pwaWindowId) {
        return { ok: true, ignored: true, reason: "not_in_pwa_window" };
      }
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const stage = String(payload.stage || "INJECTED").trim().toUpperCase().slice(0, 40) || "INJECTED";
    const ackMsg = {
      advisor_session_id: payload.advisor_session_id || sid,
      ag_session_id: payload.ag_session_id || null,
      turn_id: payload.turn_id || null,
      task_id: payload.task_id || null,
      handoff_id: payload.handoff_id || null,
      idempotency_key: payload.idempotency_key || null,
      mode: payload.mode || null,
      inject_only: payload.inject_only === true,
    };
    const sent = sendDispatchAck(ackMsg, true, {
      turn_id: payload.turn_id || null,
      ag_session_id: payload.ag_session_id || null,
      stage,
      mode: payload.mode || null,
      inject_only: payload.inject_only === true,
      idempotency_key: payload.idempotency_key || null,
      handoff_id: payload.handoff_id || null,
      task_id: payload.task_id || null,
      request_id: payload.request_id || null,
      chat_url: chatUrl || null,
      method: payload.method || null,
      injected_at_ms: payload.injected_at_ms || payload.ts_ms || null,
      ts_ms: payload.ts_ms || null,
      bridge_epoch: payload.bridge_epoch || daemonBridgeEpoch,
      session_nonce: payload.session_nonce || null,
      chat_id: payload.chat_id || null,
      retry_of_turn_id: payload.retry_of_turn_id || null,
    });
    return { ok: sent };
  }
  if (type === "bridge_gemini_ui_state") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    if (tabId != null && pwaWindowId != null) {
      const live = await getTabSafe(tabId);
      if (live && live.windowId != null && live.windowId !== pwaWindowId) {
        return { ok: true, ignored: true, reason: "not_in_pwa_window" };
      }
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const target = sessionTargets.get(sid);
    const state = sanitizeUiState(payload.state && typeof payload.state === "object" ? payload.state : payload);
    if (state.tab_id == null && tabId != null) {
      const numTab = Number(tabId);
      if (Number.isInteger(numTab)) state.tab_id = numTab;
    }
    const url = isValidChatUrl(chatUrl) ? chatUrl : (target && target.chatUrl) || null;
    const sent = sendJson({
      type: "gemini_ui_state",
      advisor_session_id: sid,
      gemini_chat_url: url,
      state,
      timestamp: new Date().toISOString(),
    });
    return { ok: sent };
  }
  if (type === "bridge_permission_prompt") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    if (
      pwaWindowId != null &&
      sender &&
      sender.tab &&
      sender.tab.windowId != null &&
      sender.tab.windowId !== pwaWindowId
    ) {
      return { ok: true, ignored: true, reason: "not_in_pwa_window" };
    }
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const toolName = typeof payload.tool_name === "string" ? payload.tool_name.trim().slice(0, 80) : "";
    if (!toolName) return { ok: false, error: "INVALID_PERMISSION_PROMPT" };
    const requestId =
      typeof payload.request_id === "string" && payload.request_id.trim()
        ? payload.request_id.trim().slice(0, 120)
        : `perm_${Date.now()}`;
    const buttons = Array.isArray(payload.buttons)
      ? payload.buttons
          .slice(0, 10)
          .map((item) => ({
            label: item && typeof item.label === "string" ? item.label.slice(0, 100) : "",
            kind: item && typeof item.kind === "string" ? item.kind.slice(0, 32) : "other",
          }))
          .filter((item) => item.label)
      : [];
    const sent = sendJson({
      type: "permission_prompt",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      request_id: requestId,
      tool_name: toolName,
      tool_display: typeof payload.tool_display === "string" ? payload.tool_display.slice(0, 120) : toolName,
      prompt_text: typeof payload.prompt_text === "string" ? payload.prompt_text.slice(0, 1200) : "",
      buttons,
      fingerprint: typeof payload.fingerprint === "string" ? payload.fingerprint.slice(0, 240) : null,
      turn_id: typeof payload.turn_id === "string" ? payload.turn_id.slice(0, 120) : null,
      turn_request_id: typeof payload.turn_request_id === "string" ? payload.turn_request_id.slice(0, 120) : null,
      still_visible: payload.still_visible !== false,
      timestamp: new Date().toISOString(),
    });
    return { ok: sent };
  }
  if (type === "bridge_permission_prompt_resolved") {
    if (!isControlledSender(sender)) return { ok: false, error: "UNCONTROLLED_TAB" };
    const payload = msg.payload && typeof msg.payload === "object" ? msg.payload : msg;
    const resolved = resolveMappedSidForTab(tabId, payload.advisor_session_id);
    if (resolved.error) return { ok: false, error: resolved.error };
    const sid = resolved.sid;
    const chatUrl = typeof payload.chat_url === "string" ? payload.chat_url : "";
    if (!chatUrlMatchesTarget(sid, chatUrl)) return { ok: false, error: "CHAT_SESSION_MISMATCH" };
    if (!isBridgeReady()) return { ok: false, error: "bridge_offline" };
    const sent = sendJson({
      type: "permission_prompt_resolved",
      advisor_session_id: sid,
      gemini_chat_url: isValidChatUrl(chatUrl) ? chatUrl : null,
      request_id: typeof payload.request_id === "string" ? payload.request_id : null,
      tool_name: typeof payload.tool_name === "string" ? payload.tool_name : null,
      fingerprint: typeof payload.fingerprint === "string" ? payload.fingerprint : null,
      reason: typeof payload.reason === "string" ? payload.reason : "prompt_closed",
      ok: Boolean(payload.ok !== false),
      still_visible: payload.still_visible === true,
      clicked_label: typeof payload.clicked_label === "string" ? payload.clicked_label : null,
      clicked_kind: typeof payload.clicked_kind === "string" ? payload.clicked_kind : null,
      code: typeof payload.code === "string" ? payload.code : null,
      decision: typeof payload.decision === "string" ? payload.decision : null,
    });
    return { ok: sent };
  }
  return { ok: false, error: "unknown_message" };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;
  handleRuntimeMessage(msg, sender)
    .then((resp) => sendResponse(resp))
    .catch((err) =>
      sendResponse({
        ok: false,
        code: (err && err.code) || "BRIDGE_ERROR",
        error: String((err && err.message) || err || "error").slice(0, 240),
      })
    );
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  try {
    chrome.alarms.create("advisor-bridge-watchdog", { periodInMinutes: 1 });
  } catch (e) {}
  connectBridge();
});

chrome.runtime.onStartup.addListener(() => {
  try {
    chrome.alarms.create("advisor-bridge-watchdog", { periodInMinutes: 1 });
  } catch (e) {}
  connectBridge();
});

try {
  chrome.alarms.create("advisor-bridge-watchdog", { periodInMinutes: 1 });
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (!alarm || alarm.name !== "advisor-bridge-watchdog") return;
    enforceSingleGeminiTab("watchdog").catch(() => {});
    if (!isBridgeReady()) connectBridge();
    else {
      sendJson({ type: "bridge_heartbeat" });
      try {
        sendBridgeHealth("alarm");
      } catch (e) {}
    }
  });
} catch (e) {}

chrome.tabs.onRemoved.addListener((tabId, removeInfo) => {
  try {
    let matchedTarget = null;
    for (const [, target] of Array.from(sessionTargets.entries())) {
      if (target && target.tabId === tabId) {
        matchedTarget = target;
        break;
      }
    }
    const isWindowClosing = Boolean(removeInfo && removeInfo.isWindowClosing);
    const windowId =
      (removeInfo && removeInfo.windowId != null ? removeInfo.windowId : null) ??
      (matchedTarget && matchedTarget.windowId != null ? matchedTarget.windowId : null);
    const wasControlled =
      tabSessions.has(tabId) ||
      Boolean(matchedTarget) ||
      (isWindowClosing && pwaWindowId != null && pwaWindowId === removeInfo.windowId);
    tabSessions.delete(tabId);
    tabTransitions.delete(tabId);
    for (const [sid, target] of Array.from(sessionTargets.entries())) {
      if (target && target.tabId === tabId) sessionTargets.delete(sid);
    }
    if (wasControlled) {
      try {
        if (isBridgeReady()) {
          sendJson({
            type: "bridge_tab_removed",
            advisor_session_id: cleanSession(activeAdvisorSessionId) || null,
            tabId,
            windowId,
            was_controlled: true,
            isWindowClosing,
            reason: isWindowClosing ? "window_closing" : "tab_removed",
            timestamp: Date.now(),
          });
        }
      } catch (e) {}
    }
    try {
      sendBridgeHealth("tab_removed");
    } catch (e) {}
  } catch (e) {}
});

if (chrome.windows && chrome.windows.onRemoved) {
  chrome.windows.onRemoved.addListener((windowId) => {
    try {
      let matchedTargetTabId = null;
      let wasControlled = pwaWindowId != null && pwaWindowId === windowId;
      for (const [, target] of Array.from(sessionTargets.entries())) {
        if (target && target.windowId === windowId) {
          wasControlled = true;
          if (matchedTargetTabId == null && target.tabId != null) matchedTargetTabId = target.tabId;
        }
      }
      for (const [sid, target] of Array.from(sessionTargets.entries())) {
        if (target && target.windowId === windowId) {
          if (target.tabId != null) {
            tabSessions.delete(target.tabId);
            tabTransitions.delete(target.tabId);
          }
          sessionTargets.delete(sid);
        }
      }
      let pwaCleared = false;
      if (pwaWindowId === windowId) {
        pwaWindowId = null;
        pwaWindowDiag = [];
        pwaCleared = true;
        try {
          chrome.storage.local.remove("pwaWindowId");
        } catch (e) {}
      }
      if (wasControlled) {
        try {
          if (isBridgeReady()) {
            sendJson({
              type: "bridge_window_removed",
              advisor_session_id: cleanSession(activeAdvisorSessionId) || null,
              tabId: matchedTargetTabId != null ? matchedTargetTabId : null,
              windowId,
              was_controlled: true,
              reason: "window_removed",
              timestamp: Date.now(),
            });
          }
        } catch (e) {}
      }
      try {
        sendBridgeHealth("window_removed");
      } catch (e) {}
      if (pwaCleared) {
        sendJson({ type: "bridge_pwa_windows", pwa_window_id: null, windows: [], candidate_windows: [] });
      }
    } catch (e) {}
  });
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (!changeInfo) return;
  const url = (changeInfo && changeInfo.url) || (tab && tab.url) || "";
  if (!isGeminiUrl(url) || !isValidChatUrl(url)) return;
  if (changeInfo.status === "loading") return;
  if (!changeInfo.url && changeInfo.status !== "complete") return;
  const sid = cleanSession(tabSessions.get(tabId));
  if (!sid) return;
  if (pwaWindowId != null && tab && tab.windowId !== pwaWindowId) return;
  const transition = getActiveTransition(tabId);
  if (transition && !matchesExpectedChatUrl(transition.expectedUrl, url)) return;
  const owner = chatOwnerSid(url);
  if (owner && owner !== sid) {
    reportBindErrorOnce(sid, "CHAT_ALREADY_BOUND", "该 Gemini 对话已属于其他会话，已阻止跨会话绑定");
    return;
  }
  const binding = evaluateChatUrlBinding(sid, url);
  if (!binding.ok) {
    reportBindErrorOnce(sid, binding.code, binding.message);
    return;
  }
  if (binding.ignored) return;
  mapSessionTab(
    sid,
    { id: tabId, windowId: tab && tab.windowId != null ? tab.windowId : pwaWindowId, url },
    url
  );
  if (binding.same_chat) return;
  queueChatBind(sid, url);
  clearFreshBindPending(sid);
});

// Connect immediately when the service worker starts.
loadStoredState().finally(() => connectBridge());

try {
  if (chrome.tabs && chrome.tabs.onActivated) {
    chrome.tabs.onActivated.addListener(() => {
      try {
        setTimeout(() => {
          try {
            pushShellStateToControlledTab();
          } catch (e) {}
          try {
            sendBridgeHealth("tab_activated");
          } catch (e) {}
        }, 50);
      } catch (e) {}
    });
  }
} catch (e) {}

try {
  if (chrome.windows && chrome.windows.onFocusChanged) {
    chrome.windows.onFocusChanged.addListener((windowId) => {
      try {
        if (pwaWindowId != null && windowId === pwaWindowId) {
          refreshPwaDiagnostics(false).catch(() => {});
          pushShellStateToControlledTab();
          try {
            sendBridgeHealth("window_focus");
          } catch (e) {}
        }
      } catch (e) {}
    });
  }
} catch (e) {}

try {
  if (chrome.tabs && chrome.tabs.onUpdated) {
    chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
      try {
        if (!changeInfo || changeInfo.status !== "complete") return;
        const url = changeInfo.url || (tab && tab.url) || "";
        if (!isGeminiUrl(url)) return;
        refreshPwaDiagnostics(false).catch(() => {});
        pushShellStateToControlledTab();
        try {
          sendBridgeHealth("tab_updated");
        } catch (e) {}
      } catch (e) {}
    });
  }
} catch (e) {}

try {
  if (chrome.windows && chrome.windows.onCreated) {
    chrome.windows.onCreated.addListener(() => {
      try {
        refreshPwaDiagnostics(true).catch(() => {});
        try {
          sendBridgeHealth("window_created");
        } catch (e) {}
      } catch (e) {}
    });
  }
} catch (e) {}
