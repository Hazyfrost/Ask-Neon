"use strict";

// Antigravity Advisor - Gemini PWA content script.
// Injected on https://gemini.google.com/app* (and /u/*/app*). It fills and
// sends prompts dispatched by the daemon, observes the latest Gemini response,
// streams thinking/answer deltas back through the background bridge, reports
// chat URLs for session binding, and surfaces manual-confirmation prompts.

(function () {
  if (window.__AG_ADVISOR_BRIDGE_CONTENT__) return;
  window.__AG_ADVISOR_BRIDGE_CONTENT__ = true;

  const CHAT_ID_RE = /\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{6,})/;
  const STREAM_DEBOUNCE_MS = 60;
  const SOFT_REFRESH_MAX_NODES = 12000;
  const SOFT_REFRESH_MAX_NODES_MIN = 10000;
  const SOFT_REFRESH_MAX_NODES_MAX = 12000;
  let softRefreshMaxNodes = SOFT_REFRESH_MAX_NODES;
  const SOFT_REFRESH_IDLE_MS = 180000;
  // R9: avoid reload loops if the freshly loaded page still exceeds the DOM threshold.
  const SOFT_REFRESH_COOLDOWN_MS = 600000;
  let softRefreshPending = false;
  let lastDomActivityAt = Date.now();
  let lastSoftRefreshAt = 0;
  try {
    const storedRefreshAt = Number(sessionStorage.getItem("ag_soft_refresh_at") || "0");
    if (Number.isFinite(storedRefreshAt) && storedRefreshAt > 0) {
      lastSoftRefreshAt = storedRefreshAt;
    }
  } catch (e) {}

  let advisorSessionId = null;
  let activeTaskId = null;
  let pendingSend = null;
  let sendPromptInFlight = false;
  let tracking = null;
  let seenAssistantKey = null;
  let trackingChatId = null;
  let trackingEpoch = 0;
  let advisorSessionNonce = null;
  let bridgeEpoch = 0;
  let activeRequestId = null;
  let retryOfTurnId = null;
  let eventSeqCounter = 0;
  let activeTurnModel = null;
  let activeTurnThinking = null;
  let turnEpoch = 0;
  let lastFailedKey = null;
  let lastFailedAt = 0;
  let lastManualSendAt = 0;
  let lastFinalized = null;
  let baselineInitialized = false;
  let stopSuppress = false;
  let turnCounter = 0;
  let scanTimer = null;
  let lastReportedUrl = "";
  let lastReportedAt = 0;
  const processedRequests = new Set();
  const processedIdempotencyKeys = new Set();
  const elementIdMap = new WeakMap();
  let elementIdCounter = 0;

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function cleanSession(value) {
    if (typeof value !== "string") return null;
    const trimmed = value.trim();
    return trimmed ? trimmed.slice(0, 200) : null;
  }

  function isGeminiUrl(url) {
    return typeof url === "string" && /^https:\/\/gemini\.google\.com\//i.test(url);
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

  const GEMINI_APP_CHAT_ID_RE = /\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{6,})(?:\/|$)/;

  function extractGeminiChatId(url) {
    if (typeof url !== "string" || !url.trim()) return null;
    try {
      const base =
        typeof location !== "undefined" && location && location.href ? location.href : undefined;
      const parsed = new URL(url, base);
      if (!/^gemini\.google\.com$/i.test(parsed.hostname || "")) return null;
      const path = parsed.pathname || "";
      if (!/^(?:\/u\/\d+)?\/app(?:\/|$)/i.test(path)) return null;
      const match = GEMINI_APP_CHAT_ID_RE.exec(path);
      return match ? match[1] : null;
    } catch (e) {
      return null;
    }
  }

  function normalizedGemUrl(url) {
    if (!isGeminiUrl(url)) return "";
    try {
      const parsed = new URL(url);
      return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
    } catch (e) {
      return "";
    }
  }

  function expectedChatUrlFrom(msg) {
    const raw =
      msg && typeof msg.expected_chat_url === "string"
        ? msg.expected_chat_url
        : msg && typeof msg.gemini_chat_url === "string"
        ? msg.gemini_chat_url
        : "";
    const trimmed = raw.trim();
    return isValidChatUrl(trimmed) ? trimmed : "";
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
      if (/^(\/u\/\d+)?\/app$/i.test(expPath)) {
        return /^(\/u\/\d+)?\/app(\/[^/]+)?$/i.test(curPath);
      }
      if (curId) return false;
      const expNorm = normalizedGemUrl(expectedUrl);
      const curNorm = normalizedGemUrl(currentUrl);
      if (expNorm && expNorm === curNorm) return true;
      return false;
    } catch (e) {
      return false;
    }
  }

  function pwaDisplayMode() {
    try {
      const modes = ["standalone", "minimal-ui", "window-controls-overlay"];
      for (const mode of modes) {
        if (window.matchMedia && window.matchMedia(`(display-mode: ${mode})`).matches) {
          return { is_pwa: true, mode };
        }
      }
      if (window.navigator && window.navigator.standalone === true) {
        return { is_pwa: true, mode: "standalone" };
      }
    } catch (e) {}
    return { is_pwa: false, mode: "browser" };
  }

  function sendRuntime(payload) {
    try {
      if (!chrome || !chrome.runtime || !chrome.runtime.sendMessage) return Promise.resolve(null);
      return chrome.runtime.sendMessage(payload).catch(() => null);
    } catch (e) {
      return Promise.resolve(null);
    }
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    try {
      const style = window.getComputedStyle(el);
      if (!style || style.display === "none" || style.visibility === "hidden" || style.opacity === "0") {
        return false;
      }
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    } catch (e) {
      return false;
    }
  }

  function isValidChatUrl(url) {
    if (typeof url !== "string") return false;
    if (!/^https:\/\/gemini\.google\.com\//i.test(url)) return false;
    try {
      const parsed = new URL(url);
      return CHAT_ID_RE.test(parsed.pathname || "");
    } catch (e) {
      return false;
    }
  }

  function reportChatUrl(force) {
    const href = location.href;
    if (!isValidChatUrl(href)) return;
    const now = Date.now();
    if (!force && href === lastReportedUrl) return;
    if (!force && now - lastReportedAt < 700) return;
    const prevChatId = lastReportedUrl ? extractChatId(lastReportedUrl) : null;
    const curChatId = extractChatId(href);
    if (prevChatId && curChatId && curChatId !== prevChatId) {
      if (tracking || pendingSend) {
        abortTracking("navigated_away");
      } else {
        resetStreamState();
      }
    }
    lastReportedUrl = href;
    lastReportedAt = now;
    sendRuntime({
      type: "bridge_chat_url",
      url: href,
      advisor_session_id: advisorSessionId,
    });
  }

  // -------------------------------------------------------------------------
  // Gemini web UI controls (best-effort model / thinking linkage)
  // -------------------------------------------------------------------------

  const MODE_NAMES = ["Auto", "Helium", "Neon", "Carbon"];
  const THINKING_NAMES = ["Low", "Medium", "High"];
  const NON_MODEL_LABEL_RE = /^(?:thinking(?:\s+(?:level|strength))?|low|medium|high|off|on|send|attach|attachment|upload|microphone|camera|settings|help|search|copy|share|everyday(?:\s+help)?)$/i;
  const MODEL_CONTROL_RE = /(模型|model|gemini\s*(pro|flash|ultra|advanced|helium|hydrogen|neon|carbon)|(?:mode|model)\s*(?:picker|switcher|selector)|模式选择|当前模式|模式)/i;
  const MODEL_EXCLUDE_RE = /(发送|send|附件|attach|上传|upload|麦克风|microphone|mic\b|摄像头|camera|登录|sign\s*in|设置|settings|帮助|help|搜索|search|复制|copy|分享|share)/i;
  const MODE_PICKER_RE = /(mode\s*(?:picker|switcher|selector)|模式选择|选择模式|当前模式|currently\s+(?:gemini\s+)?(?:auto|everyday\s+help|helium|hydrogen|neon|carbon)\b|currently\s+(?:gemini\s+)?(?:low|medium|high)\b)/i;
  const THINKING_CONTROL_RE = /(思考|thinking|deep\s*think|深思|延长思考)/i;
  const THINKING_OPTION_RE = /(思考|thinking|deep\s*think|深思)/i;
  const THINKING_TRIGGER_RE = /(thinking\s*level|thinking\s*strength|思考等级|思考级别|推理强度)/i;
  let lastKnownUi = { models: [], thinking_options: [], model: null, thinking: null };
  let lastUiReportKey = "";
  let lastUiReportAt = 0;
  let uiOpBusy = false;
  let cachedModePickerEl = null;
  let cachedModePickerMissAt = 0;

  function cleanText(value, maxLen) {
    const limit = typeof maxLen === "number" ? maxLen : 120;
    if (typeof value !== "string") return "";
    const text = value.replace(/\s+/g, " ").trim();
    return text ? text.slice(0, limit) : "";
  }

  function accessibleText(el) {
    if (!el || !el.getAttribute) return "";
    const aria = cleanText(el.getAttribute("aria-label"), 120);
    const title = cleanText(el.getAttribute("title"), 120);
    const text = cleanText(el.innerText || el.textContent || "", 120);
    return [aria, title, text].filter(Boolean).join(" | ");
  }

  function optionLabel(el) {
    const text = cleanText(el.innerText || el.textContent || "", 120);
    if (text) return text;
    return cleanText(el.getAttribute("aria-label") || el.getAttribute("title") || "", 120);
  }

  function isInteractiveVisible(el) {
    if (!el || !isVisible(el)) return false;
    if (el.closest && el.closest("#ag-advisor-root")) return false;
    if (el.disabled === true) return false;
    if (el.getAttribute && el.getAttribute("aria-disabled") === "true") return false;
    return true;
  }

  function capitalizeWord(value) {
    const text = String(value || "").trim();
    if (!text) return "";
    return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
  }

  function canonicalModelName(label) {
    const text = cleanText(label, 120);
    if (!text) return null;
    const m = /\b(helium|hydrogen|neon|carbon)\b/i.exec(text);
    return m ? capitalizeWord(m[1]) : null;
  }

  function canonicalOptionModel(label) {
    const model = canonicalModelName(label);
    if (model) return model;
    const raw = cleanText(label, 120);
    if (!raw || isThinkingTriggerLabel(raw) || NON_MODEL_LABEL_RE.test(raw)) return null;
    if (/^\s*auto\b/i.test(raw)) return "Auto";
    if (/\b(low|medium|high)\b/i.test(raw)) return null;
    let cleaned = raw.replace(/^(?:everyday\s+help|everyday|help|advanced|pro|plus|gemini)\s+/i, "");
    cleaned = cleaned.replace(/\s+/g, " ").replace(/^[\-:：|,\s]+|[\-:：|,\s]+$/g, "");
    if (!cleaned || NON_MODEL_LABEL_RE.test(cleaned)) return null;
    return cleaned.length <= 60 ? cleaned : cleaned.slice(0, 60).trim();
  }

  function canonicalThinkingName(label) {
    const text = cleanText(label, 120);
    if (!text) return null;
    const m = /\b(low|medium|high)\b/i.exec(text);
    return m ? capitalizeWord(m[1]) : null;
  }

  function isThinkingTriggerLabel(label) {
    return THINKING_TRIGGER_RE.test(String(label || ""));
  }

  function parseModePickerLabel(raw) {
    const text = cleanText(raw, 160);
    if (!text) return { model: null, thinking: null };
    let rest = text;
    const cur = /currently\s+(.+)$/i.exec(text);
    if (cur) {
      rest = cur[1];
    } else {
      rest = text.replace(/open\s+(?:mode|model)\s+picker/ig, " ");
    }
    rest = rest.split("|")[0];
    let thinking = null;
    const tm = /\b(low|medium|high)\b/i.exec(rest);
    if (tm) {
      thinking = capitalizeWord(tm[1]);
      rest = rest.replace(/\b(low|medium|high)\b/ig, " ");
    }
    const mm = /\b(helium|hydrogen|neon|carbon)\b/i.exec(rest);
    if (mm) return { model: capitalizeWord(mm[1]), thinking };
    if (/^\s*auto\b/i.test(rest)) return { model: "Auto", thinking };
    let cleaned = rest
      .replace(/\bgemini\b/ig, " ")
      .replace(/^(?:everyday\s+help|everyday|help)\b/ig, " ")
      .replace(/\b(open|mode|model|picker|currently|current|selected|select)\b/ig, " ")
      .replace(/[,\uFF0C:：|]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    if (cleaned && NON_MODEL_LABEL_RE.test(cleaned.replace(/\b(?:low|medium|high)\b/ig, "").trim())) cleaned = "";
    const model = cleaned && cleaned.length <= 60 ? cleaned : null;
    return { model, thinking };
  }

  function findModePickerControl() {
    if (cachedModePickerEl && cachedModePickerEl.isConnected && isInteractiveVisible(cachedModePickerEl)) {
      const cachedLabel = accessibleText(cachedModePickerEl);
      if (MODE_PICKER_RE.test(cachedLabel)) return cachedModePickerEl;
    }
    cachedModePickerEl = null;
    if (cachedModePickerMissAt && Date.now() - cachedModePickerMissAt < 600) return null;
    const selectors = [
      'button[aria-label*="mode picker" i]',
      '[role="button"][aria-label*="mode picker" i]',
      '[aria-label*="mode picker" i]',
      'button[aria-label*="模式选择" i]',
      'button[aria-label*="选择模式" i]',
      'button[aria-label*="当前模式" i]',
      '[role="button"][aria-label*="模式选择" i]',
      '[role="button"][aria-label*="当前模式" i]',
      '[aria-label*="模式选择" i]',
      '[aria-label*="当前模式" i]',
    ];
    for (const sel of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(sel));
      } catch (e) {
        continue;
      }
      for (const el of nodes) {
        if (!isInteractiveVisible(el)) continue;
        const label = accessibleText(el);
        if (!label || MODEL_EXCLUDE_RE.test(label)) continue;
        if (!MODE_PICKER_RE.test(label)) continue;
        cachedModePickerEl = el;
        cachedModePickerMissAt = 0;
        return el;
      }
    }
    let candidates = [];
    try {
      candidates = Array.from(document.querySelectorAll('button, [role="button"], [aria-haspopup="menu"]'));
    } catch (e) {
      cachedModePickerMissAt = Date.now();
      return null;
    }
    for (const el of candidates) {
      if (!isInteractiveVisible(el)) continue;
      const label = accessibleText(el);
      if (!label || label.length > 120 || MODEL_EXCLUDE_RE.test(label)) continue;
      if (!MODE_PICKER_RE.test(label)) continue;
      cachedModePickerEl = el;
      cachedModePickerMissAt = 0;
      return el;
    }
    cachedModePickerMissAt = Date.now();
    return null;
  }

  function findModelControl() {
    const modeEl = findModePickerControl();
    if (modeEl) return modeEl;
    const selectors = [
      '[data-test-id*="model" i]',
      '[data-testid*="model" i]',
      'button[aria-label*="模型"]',
      'button[aria-label*="model" i]',
      '[role="combobox"][aria-label*="模型"]',
      '[role="combobox"][aria-label*="model" i]',
      'mat-select[aria-label*="模型"]',
      'mat-select[aria-label*="model" i]',
      '[role="button"][aria-label*="模型"]',
      '[role="button"][aria-label*="model" i]',
    ];
    for (const sel of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(sel));
      } catch (e) {
        continue;
      }
      for (const el of nodes) {
        if (!isInteractiveVisible(el)) continue;
        const label = accessibleText(el);
        if (!label || MODEL_EXCLUDE_RE.test(label)) continue;
        return el;
      }
    }
    let fallback = null;
    let candidates = [];
    try {
      candidates = Array.from(document.querySelectorAll('button, [role="button"], [role="combobox"], mat-select'));
    } catch (e) {
      return null;
    }
    for (const el of candidates) {
      if (!isInteractiveVisible(el)) continue;
      const label = accessibleText(el);
      if (!label || label.length > 90) continue;
      if (!MODEL_CONTROL_RE.test(label) || MODEL_EXCLUDE_RE.test(label)) continue;
      if (el.getAttribute("aria-haspopup") || /model/i.test(el.getAttribute("data-test-id") || "")) return el;
      if (!fallback) fallback = el;
    }
    return fallback;
  }

  function findThinkingControl() {
    const selectors = [
      'button[data-test-id*="think" i]',
      '[role="button"][data-test-id*="think" i]',
      'button[aria-label*="思考"]',
      'button[aria-label*="thinking" i]',
      '[role="button"][aria-label*="思考"]',
      '[role="button"][aria-label*="thinking" i]',
      '[role="switch"][aria-label*="思考"]',
      '[role="switch"][aria-label*="thinking" i]',
      '[role="checkbox"][aria-label*="思考"]',
      '[role="checkbox"][aria-label*="thinking" i]',
    ];
    for (const sel of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(sel));
      } catch (e) {
        continue;
      }
      for (const el of nodes) {
        if (!isInteractiveVisible(el)) continue;
        const label = accessibleText(el);
        if (!label || label.length > 100) continue;
        return el;
      }
    }
    let candidates = [];
    try {
      candidates = Array.from(document.querySelectorAll('button, [role="button"], [role="switch"], [role="checkbox"], [role="combobox"], mat-select'));
    } catch (e) {
      return null;
    }
    for (const el of candidates) {
      if (!isInteractiveVisible(el)) continue;
      const label = accessibleText(el);
      if (!label || label.length > 100) continue;
      if (!THINKING_CONTROL_RE.test(label) || MODEL_EXCLUDE_RE.test(label)) continue;
      return el;
    }
    return null;
  }

  function toggleStateOf(el) {
    if (!el || !el.getAttribute) return null;
    const pressed = el.getAttribute("aria-pressed");
    const checked = el.getAttribute("aria-checked");
    const state = el.getAttribute("data-state");
    const val = [pressed, checked, state].filter(Boolean).join(" ").toLowerCase();
    if (!val) return null;
    if (/(true|checked|on|active|selected|open)/.test(val)) return "on";
    if (/(false|unchecked|off|inactive)/.test(val)) return "off";
    return null;
  }

  function currentModelLabel(el) {
    if (!el) return null;
    const text = cleanText(el.innerText || el.textContent || "", 80);
    if (text && !/^(打开|选择|切换|open|select|switch)/i.test(text)) return text || null;
    const aria = cleanText(el.getAttribute("aria-label"), 80);
    return aria || text || null;
  }

  function readModePickerActualState() {
    const modeEl = findModePickerControl();
    if (modeEl) {
      const raw = cleanText(modeEl.getAttribute("aria-label"), 160) || accessibleText(modeEl);
      const parsed = parseModePickerLabel(raw);
      return {
        raw,
        model: parsed.model || canonicalModelName(raw) || canonicalOptionModel(raw) || null,
        thinking: parsed.thinking || canonicalThinkingName(raw) || null,
      };
    }
    const modelEl = findModelControl();
    const thinkingEl = findThinkingControl();
    const label = modelEl ? currentModelLabel(modelEl) || accessibleText(modelEl) : "";
    const tState = thinkingEl ? toggleStateOf(thinkingEl) : null;
    const tText = thinkingEl
      ? cleanText(
          thinkingEl.getAttribute("aria-label") || thinkingEl.innerText || thinkingEl.textContent || "",
          80
        )
      : "";
    return {
      raw: cleanText(label) || cleanText(tText) || "",
      model: canonicalModelName(label) || canonicalOptionModel(label) || label || null,
      thinking: canonicalThinkingName(tText) || tText || tState || null,
    };
  }

  function uiStateMatchesExpected(wantedModel, wantedThinking, actual) {
    if (!actual) return false;
    const wm = String(wantedModel || "").trim();
    if (wm) {
      const am = actual.model ? String(actual.model).trim() : "";
      if (!am) return false;
      const wNorm = canonicalModelName(wm) || canonicalOptionModel(wm) || normalizeMatchText(wm);
      const aNorm = canonicalModelName(am) || canonicalOptionModel(am) || normalizeMatchText(am);
      if (!wNorm || !aNorm || wNorm.toLowerCase() !== aNorm.toLowerCase()) return false;
    }
    const wt = String(wantedThinking || "").trim();
    if (wt) {
      const at = actual.thinking ? String(actual.thinking).trim() : "";
      if (!at) return false;
      const wNorm = (canonicalThinkingName(wt) || normalizeMatchText(wt)).toLowerCase();
      const aNorm = (canonicalThinkingName(at) || normalizeMatchText(at)).toLowerCase();
      if (!wNorm || !aNorm || wNorm !== aNorm) return false;
    }
    return true;
  }

  function readControlsState() {
    const modeEl = findModePickerControl();
    const modelEl = modeEl || findModelControl();
    const thinkingEl = modeEl || findThinkingControl();
    let model = null;
    let thinking = null;
    if (modeEl) {
      const rawLabel = cleanText(modeEl.getAttribute("aria-label"), 160) || accessibleText(modeEl);
      const parsed = parseModePickerLabel(rawLabel);
      if (parsed.model) {
        model = parsed.model;
        lastKnownUi.model = parsed.model;
      } else if (lastKnownUi.model) {
        model = lastKnownUi.model;
      }
      if (parsed.thinking) {
        thinking = parsed.thinking;
        lastKnownUi.thinking = parsed.thinking;
      } else if (lastKnownUi.thinking) {
        thinking = lastKnownUi.thinking;
      }
    } else {
      model = currentModelLabel(modelEl);
      if (thinkingEl) {
        const tState = toggleStateOf(thinkingEl);
        thinking =
          tState ||
          cleanText(thinkingEl.getAttribute("aria-label") || thinkingEl.innerText || thinkingEl.textContent || "", 80) ||
          null;
      }
    }
    return { modeEl, modelEl, thinkingEl, model, thinking };
  }

  let notificationPermissionProbe = null;
  try {
    if (typeof navigator !== "undefined" && navigator.permissions && navigator.permissions.query) {
      navigator.permissions
        .query({ name: "notifications" })
        .then((status) => {
          try {
            if (status && typeof status.state === "string" && status.state) {
              notificationPermissionProbe = status.state;
            }
            if (status && typeof status.addEventListener === "function") {
              status.addEventListener("change", () => {
                try {
                  if (status.state) notificationPermissionProbe = String(status.state);
                } catch (e) {}
              });
            }
          } catch (e) {}
        })
        .catch(() => {});
    }
  } catch (e) {}

  function readNotificationPermission() {
    try {
      if (typeof Notification !== "undefined" && Notification.permission) {
        return String(Notification.permission);
      }
    } catch (e) {}
    try {
      const root = document.documentElement;
      const attr = root && root.getAttribute("data-ag-notif-permission");
      if (attr) return String(attr).slice(0, 24);
    } catch (e) {}
    return notificationPermissionProbe;
  }

  function buildUiState(extra) {
    const snap = readControlsState();
    const defaultModels = snap.modeEl ? MODE_NAMES.slice() : [];
    const defaultThinking = snap.modeEl ? THINKING_NAMES.slice() : [];
    const rawModels = lastKnownUi.models.length ? lastKnownUi.models : defaultModels;
    const rawThinking = lastKnownUi.thinking_options.length
      ? lastKnownUi.thinking_options
      : defaultThinking;
    const models = [];
    const addModel = (name) => {
      const text = String(name || "").trim();
      if (!text) return;
      if (models.some((m) => m.toLowerCase() === text.toLowerCase())) return;
      models.push(text);
    };
    if (snap.modeEl) {
      for (const name of rawModels) addModel(name);
    } else {
      for (const name of rawModels) addModel(name);
    }
    const thinkingOptions = [];
    const addThinking = (name) => {
      const text = String(name || "").trim();
      if (!text) return;
      if (thinkingOptions.some((t) => t.toLowerCase() === text.toLowerCase())) return;
      thinkingOptions.push(text);
    };
    if (snap.modeEl) {
      for (const name of rawThinking) addThinking(name);
    } else {
      for (const name of rawThinking) addThinking(name);
    }
    let composerOk = false;
    let sendBtnOk = false;
    let stopBtnOk = false;
    let generating = false;
    try {
      composerOk = Boolean(findInput());
      sendBtnOk = Boolean(findSendButton());
      generating = Boolean(isGenerating());
      stopBtnOk = Boolean(findStopControl()) || generating;
    } catch (e) {}
    return {
      available: Boolean(snap.modelEl || snap.thinkingEl),
      model: snap.model,
      models: models.slice(0, 24),
      thinking: snap.thinking,
      thinking_options: thinkingOptions.slice(0, 24),
      controls: { model: Boolean(snap.modelEl), thinking: Boolean(snap.thinkingEl) },
      composer_ok: composerOk,
      send_btn_ok: sendBtnOk,
      model_menu_ok: Boolean(snap.modelEl),
      thinking_ok: Boolean(snap.thinkingEl),
      stop_btn_ok: stopBtnOk,
      generating,
      visibility_state: (() => {
        try {
          return document.visibilityState || null;
        } catch (e) {
          return null;
        }
      })(),
      has_focus: (() => {
        try {
          return Boolean(document.hasFocus());
        } catch (e) {
          return null;
        }
      })(),
      dom_nodes: (() => {
        try {
          return document.getElementsByTagName("*").length;
        } catch (e) {
          return null;
        }
      })(),
      notification_permission: readNotificationPermission(),
      options_inspected:
        lastKnownUi.models.length > 0 || lastKnownUi.thinking_options.length > 0,
      unavailable_model_notice:
        models.length > 0 && !models.some((m) => /carbon/i.test(m))
          ? "Carbon 未在当前 Gemini 账号的可用选项中提供（可能需要 Ultra 订阅），不会绕过订阅限制。"
          : null,
      bypass_disallowed: true,
      chat_url: location.href,
      session_url: location.href,
      ts_ms: Date.now(),
      source: "dom",
      updated_at: new Date().toISOString(),
      ...(extra || {}),
    };
  }

  function normalizeMatchText(value) {
    return String(value || "").toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, "");
  }

  function closeMenusEscape() {
    try {
      document.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Escape",
          code: "Escape",
          keyCode: 27,
          which: 27,
          bubbles: true,
          cancelable: true,
        })
      );
    } catch (e) {}
  }

  async function closeControlMenu(control) {
    closeMenusEscape();
    await sleep(80);
    let stillVisible = false;
    try {
      stillVisible = Array.from(
        document.querySelectorAll(
          '[role="option"], [role="menuitem"], [role="menuitemradio"], [role="radio"], mat-option'
        )
      ).some((el) => isVisible(el));
    } catch (e) {}
    if (stillVisible && control) {
      try {
        control.click();
      } catch (e) {}
      await sleep(80);
    }
  }

  function collectMenuOptions(control) {
    const selectors = [
      '[role="menuitem"]',
      '[role="menuitemradio"]',
      '[role="menuitemcheckbox"]',
      '[role="option"]',
      '[role="radio"]',
      'mat-option',
      '.cdk-overlay-pane [role="button"]',
      '.cdk-overlay-pane button',
      '[role="listbox"] button',
      '[role="menu"] button',
    ];
    const seenEls = new Set();
    const seenLabels = new Set();
    const out = [];
    for (const sel of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(sel));
      } catch (e) {
        continue;
      }
      for (const el of nodes) {
        if (!el || el === control || seenEls.has(el)) continue;
        if (!isInteractiveVisible(el)) continue;
        const label = optionLabel(el);
        if (!label || label.length > 120) continue;
        if (seenLabels.has(label)) continue;
        seenEls.add(el);
        seenLabels.add(label);
        out.push({
          el,
          label,
          selected: Boolean(
            el.getAttribute("aria-checked") === "true" ||
              el.getAttribute("aria-selected") === "true" ||
              el.getAttribute("aria-current") ||
              el.getAttribute("data-selected") === "true"
          ),
        });
        if (out.length >= 40) return out;
      }
    }
    return out;
  }

  function isThinkingSubmenuTrigger(opt) {
    return Boolean(opt && opt.label && isThinkingTriggerLabel(opt.label));
  }

  function menuHasThinkingOptions(options) {
    return (options || []).some((opt) => {
      const label = opt && opt.label ? opt.label : "";
      if (!label || isThinkingTriggerLabel(label)) return false;
      return Boolean(canonicalThinkingName(label));
    });
  }

  async function expandThinkingSubmenu(trigger) {
    const el = trigger && trigger.el ? trigger.el : trigger;
    if (!el) return;
    const fireMouse = (type) => {
      try {
        el.dispatchEvent(
          new MouseEvent(type, { bubbles: type !== "mouseenter", cancelable: true, view: window })
        );
      } catch (e) {}
    };
    try {
      el.dispatchEvent(new PointerEvent("pointerenter", { bubbles: false, cancelable: true }));
      el.dispatchEvent(new PointerEvent("pointerover", { bubbles: true, cancelable: true }));
    } catch (e) {}
    fireMouse("mouseenter");
    fireMouse("mouseover");
    fireMouse("mousemove");
    await sleep(200);
    if (!menuHasThinkingOptions(collectMenuOptions(null))) {
      try {
        el.click();
      } catch (e) {}
      await sleep(220);
    }
  }

  async function listMenuOptions(control) {
    if (!control) return [];
    try {
      control.click();
    } catch (e) {
      return [];
    }
    await sleep(170);
    const options = collectMenuOptions(control);
    const trigger = options.find(isThinkingSubmenuTrigger);
    if (trigger) {
      await expandThinkingSubmenu(trigger);
      const expanded = collectMenuOptions(control);
      const seenLabels = new Set(options.map((o) => o.label));
      for (const opt of expanded) {
        if (!seenLabels.has(opt.label)) {
          seenLabels.add(opt.label);
          options.push(opt);
        }
      }
    }
    return options;
  }

  function pickOption(options, wanted) {
    const target = normalizeMatchText(wanted);
    if (!target) return null;
    let partial = null;
    for (const opt of options) {
      const label = normalizeMatchText(opt.label);
      if (!label) continue;
      if (label === target) return opt;
      if (label.includes(target) || (target.length >= 2 && target.includes(label))) {
        if (!partial) partial = opt;
      }
    }
    return partial;
  }

  async function inspectGeminiUi() {
    if (uiOpBusy) return buildUiState({ busy: true });
    uiOpBusy = true;
    try {
      const snap = readControlsState();
      const models = [];
      const thinkingOptions = [];
      let thinkingFromMenu = null;
      if (snap.modelEl) {
        const menuOpts = await listMenuOptions(snap.modelEl);
        for (const opt of menuOpts) {
          const label = opt && opt.label ? opt.label : "";
          if (!label) continue;
          if (isThinkingTriggerLabel(label) || NON_MODEL_LABEL_RE.test(String(label).trim())) continue;
          const tName = isThinkingTriggerLabel(label) ? null : canonicalThinkingName(label);
          if (tName) {
            if (!thinkingOptions.some((t) => t.toLowerCase() === tName.toLowerCase())) {
              thinkingOptions.push(tName);
            }
            if (opt.selected) thinkingFromMenu = tName;
            continue;
          }
          const mName = canonicalOptionModel(label);
          if (mName) {
            if (!models.some((m) => m.toLowerCase() === mName.toLowerCase())) {
              models.push(mName);
            }
            if (opt.selected) lastKnownUi.model = mName;
            continue;
          }
          if (THINKING_OPTION_RE.test(label)) {
            if (!thinkingOptions.some((t) => t.toLowerCase() === label.toLowerCase())) {
              thinkingOptions.push(label);
            }
          } else if (
            !isThinkingTriggerLabel(label) &&
            !NON_MODEL_LABEL_RE.test(label.trim()) &&
            !models.some((m) => m.toLowerCase() === label.toLowerCase())
          ) {
            models.push(label);
          }
        }
        await closeControlMenu(snap.modelEl);
      }
      if (snap.thinkingEl && snap.thinkingEl !== snap.modelEl) {
        const toggle = toggleStateOf(snap.thinkingEl);
        const role = String(snap.thinkingEl.getAttribute("role") || "").toLowerCase();
        const isToggle = toggle !== null || ["switch", "checkbox", "menuitemcheckbox"].includes(role);
        if (!isToggle) {
          const menuOpts = await listMenuOptions(snap.thinkingEl);
          for (const opt of menuOpts) {
            const label = opt && opt.label ? opt.label : "";
            if (!label) continue;
            const tName = canonicalThinkingName(label);
            const value = tName || label;
            if (!thinkingOptions.some((t) => t.toLowerCase() === value.toLowerCase())) {
              thinkingOptions.push(value);
            }
            if (opt.selected && tName) thinkingFromMenu = tName;
          }
          await closeControlMenu(snap.thinkingEl);
        }
        if (isToggle) {
          for (const label of ["off", "on"]) {
            if (!thinkingOptions.includes(label)) thinkingOptions.push(label);
          }
        }
      }
      if (models.length) lastKnownUi.models = models.slice(0, 16);
      if (thinkingOptions.length) lastKnownUi.thinking_options = thinkingOptions.slice(0, 16);
      if (thinkingFromMenu) lastKnownUi.thinking = thinkingFromMenu;
      return buildUiState({ inspected: true });
    } finally {
      uiOpBusy = false;
      reportUiState(true);
    }
  }

  function stateMatchesThinking(current, wanted) {
    if (!wanted) return true;
    const cur = String(current || "").trim().toLowerCase();
    const want = String(wanted).trim().toLowerCase();
    if (!cur) return false;
    if (["on", "off", "true", "false"].includes(want)) {
      const wantOn = want === "on" || want === "true";
      const curOn = cur === "on" || cur === "true" || /(开启|已开启|启用|打开|enabled)/i.test(cur);
      const curOff = cur === "off" || cur === "false" || /(关闭|已关闭|停用|禁用|disabled)/i.test(cur);
      return wantOn ? curOn : curOff;
    }
    const curNorm = normalizeMatchText(cur);
    const wantNorm = normalizeMatchText(want);
    return curNorm === wantNorm || (curNorm.length > 0 && curNorm.includes(wantNorm));
  }

  const MODE_MENU_ITEM_SELECTOR =
    '[role="menuitemradio"], [role="radio"], [role="menuitem"], [role="option"]';

  function menuItemText(el) {
    return accessibleText(el) || optionLabel(el);
  }

  function visibleMenuItems() {
    let nodes = [];
    try {
      nodes = Array.from(document.querySelectorAll(MODE_MENU_ITEM_SELECTOR));
    } catch (e) {
      return [];
    }
    return nodes.filter((el) => isInteractiveVisible(el));
  }

  function visibleOverlayRadios() {
    let nodes = [];
    try {
      nodes = Array.from(
        document.querySelectorAll('[role="radio"], [role="menuitemradio"]')
      );
    } catch (e) {
      return [];
    }
    return nodes.filter((el) => isInteractiveVisible(el));
  }

  function hasOpenMenuOrSubmenu() {
    try {
      const panes = Array.from(document.querySelectorAll(".cdk-overlay-pane")).filter((el) =>
        isVisible(el)
      );
      if (panes.length) return true;
    } catch (e) {}
    return visibleMenuItems().length > 0;
  }

  async function applyUiPrefs(prefs) {
    const wantedModelRaw = prefs && typeof prefs.model === "string" ? prefs.model.trim() : "";
    const wantedThinkingRaw = prefs && typeof prefs.thinking === "string" ? prefs.thinking.trim() : "";
    const wantedModel = wantedModelRaw ? canonicalOptionModel(wantedModelRaw) || wantedModelRaw : "";
    const wantedThinking = wantedThinkingRaw ? canonicalThinkingName(wantedThinkingRaw) || wantedThinkingRaw : "";
    if (uiOpBusy) {
      return {
        ok: false,
        code: "UI_BUSY",
        message: "ui operation already in progress",
        detail: null,
        error: "UI_BUSY",
        state: buildUiState(),
        errors: ["UI_BUSY"],
      };
    }
    if (!wantedModel && !wantedThinking) {
      const state = buildUiState();
      return { ok: true, applied: {}, state, errors: [] };
    }
    try {
      const currentActual = readModePickerActualState();
      if (uiStateMatchesExpected(wantedModel, wantedThinking, currentActual)) {
        try { reportUiState(true); } catch (e) {}
        return {
          ok: true,
          applied: { model: false, thinking: false },
          already_applied: true,
          state: buildUiState(),
          errors: [],
          target_model: wantedModel || null,
          target_thinking: wantedThinking || null,
          actual_model: currentActual.model || null,
          actual_thinking: currentActual.thinking || null,
        };
      }
    } catch (e) {}
    uiOpBusy = true;
    const applied = { model: false, thinking: false };
    const errors = [];
    let menuOpened = false;
    try {
      const snap = readControlsState();
      const pickerEl = snap.modeEl || snap.modelEl;
      if (!pickerEl) {
        errors.push(wantedModel ? "UI_MODEL_CONTROL_UNAVAILABLE" : "UI_THINKING_CONTROL_UNAVAILABLE");
      } else {
        try {
          pickerEl.click();
          menuOpened = true;
        } catch (e) {
          errors.push("UI_CLICK_FAILED");
        }
        let level1 = [];
        for (let i = 0; i < 8; i += 1) {
          await sleep(50);
          level1 = visibleMenuItems();
          if (level1.length) break;
        }
        const modelOptions = [];
        const seenModels = new Set();
        for (const el of level1) {
          const label = menuItemText(el);
          if (!label || isThinkingTriggerLabel(label)) continue;
          const mName = canonicalOptionModel(label);
          if (!mName) continue;
          if (!seenModels.has(mName.toLowerCase())) {
            seenModels.add(mName.toLowerCase());
            modelOptions.push({ el, label });
          }
        }
        if (modelOptions.length) {
          lastKnownUi.models = modelOptions
            .map((o) => canonicalOptionModel(o.label) || o.label)
            .slice(0, 16);
        }
        if (wantedModel) {
          const picked = pickOption(modelOptions, wantedModel);
          if (!picked) {
            errors.push("UI_MODEL_OPTION_NOT_FOUND");
          } else {
            try {
              picked.el.click();
              applied.model = true;
            } catch (e) {
              errors.push("UI_CLICK_FAILED");
            }
            await sleep(180);
          }
        }
        if (wantedThinking) {
          let items = visibleMenuItems();
          if (!items.length && menuOpened) {
            try {
              pickerEl.click();
            } catch (e) {}
            for (let i = 0; i < 8; i += 1) {
              await sleep(50);
              items = visibleMenuItems();
              if (items.length) break;
            }
          }
          const triggerEl = items.find((el) => isThinkingTriggerLabel(menuItemText(el))) || null;
          if (!triggerEl) {
            errors.push("UI_THINKING_CONTROL_UNAVAILABLE");
          } else {
            const existingRadios = new Set(visibleOverlayRadios());
            try {
              triggerEl.dispatchEvent(
                new PointerEvent("pointerenter", { bubbles: false, cancelable: true })
              );
            } catch (e) {
              try {
                triggerEl.dispatchEvent(
                  new MouseEvent("mouseenter", { bubbles: true, cancelable: true })
                );
              } catch (e2) {}
            }
            try {
              triggerEl.click();
            } catch (e) {}
            let radios = [];
            for (let i = 0; i < 12; i += 1) {
              await sleep(50);
              radios = visibleOverlayRadios().filter((el) => !existingRadios.has(el));
              if (radios.length) break;
            }
            if (!radios.length) {
              radios = visibleOverlayRadios().filter((el) => {
                const label = menuItemText(el);
                return Boolean(canonicalThinkingName(label) || THINKING_OPTION_RE.test(label));
              });
            }
            const thinkingOptions = [];
            const seenThinking = new Set();
            for (const el of radios) {
              const label = menuItemText(el);
              if (!label) continue;
              const tName = canonicalThinkingName(label);
              if (tName) {
                if (!seenThinking.has(tName.toLowerCase())) {
                  seenThinking.add(tName.toLowerCase());
                  thinkingOptions.push({ el, label: tName });
                }
              } else if (THINKING_OPTION_RE.test(label) && !seenThinking.has(label.toLowerCase())) {
                seenThinking.add(label.toLowerCase());
                thinkingOptions.push({ el, label });
              }
            }
            if (thinkingOptions.length) {
              lastKnownUi.thinking_options = thinkingOptions
                .map((o) => o.label)
                .slice(0, 16);
            }
            const pickedThinking = pickOption(thinkingOptions, wantedThinking);
            if (!pickedThinking) {
              errors.push("UI_THINKING_OPTION_NOT_FOUND");
            } else {
              try {
                pickedThinking.el.click();
                applied.thinking = true;
              } catch (e) {
                errors.push("UI_CLICK_FAILED");
              }
              await sleep(180);
            }
          }
        }
      }
    } catch (e) {
      errors.push("UI_APPLY_FAILED");
    } finally {
      try {
        if (menuOpened && hasOpenMenuOrSubmenu()) closeMenusEscape();
      } catch (e) {}
      uiOpBusy = false;
    }
    let actual = readModePickerActualState();
    const confirmDeadline = Date.now() + 3000;
    while (!uiStateMatchesExpected(wantedModel, wantedThinking, actual) && Date.now() < confirmDeadline) {
      await sleep(150);
      try {
        actual = readModePickerActualState();
      } catch (e) {}
    }
    let state = null;
    try {
      state = buildUiState(errors.length ? { error: errors[0] } : {});
    } catch (e) {
      state = null;
    }
    try {
      reportUiState(true);
    } catch (e) {}
    const mismatchModel = Boolean(
      wantedModel && !uiStateMatchesExpected(wantedModel, "", actual)
    );
    const mismatchThinking = Boolean(
      wantedThinking && !uiStateMatchesExpected("", wantedThinking, actual)
    );
    if (errors.length === 0 && !uiStateMatchesExpected(wantedModel, wantedThinking, actual)) {
      const failCode = mismatchModel ? "MODEL_ENFORCE_FAILED" : "THINKING_ENFORCE_FAILED";
      return {
        ok: false,
        ui_state_mismatch: true,
        code: failCode,
        error: failCode,
        message:
          "Gemini 网页模型/思考强度未能切换到目标值，已中止发送：" +
          `target=${wantedModel || "-"}/${wantedThinking || "-"} ` +
          `actual=${actual.model || "-"}/${actual.thinking || "-"}`,
        target_model: wantedModel || null,
        target_thinking: wantedThinking || null,
        actual_model: actual.model || null,
        actual_thinking: actual.thinking || null,
        expected: { model: wantedModel || null, thinking: wantedThinking || null },
        actual: {
          model: actual.model || null,
          thinking: actual.thinking || null,
          label: actual.raw || "",
        },
        applied,
        state,
        errors: [failCode],
      };
    }
    const unavailableNotice =
      errors.includes("UI_MODEL_OPTION_NOT_FOUND") && /carbon/i.test(wantedModel)
        ? "Carbon 未在当前账号可用选项中提供（可能需要 Ultra 订阅），不会绕过订阅限制。"
        : null;
    if (errors.length) {
      const failCode = errors.includes("UI_MODEL_OPTION_NOT_FOUND") && wantedModel
        ? "MODEL_ENFORCE_FAILED"
        : errors.includes("UI_THINKING_OPTION_NOT_FOUND") && wantedThinking
        ? "THINKING_ENFORCE_FAILED"
        : errors[0];
      return {
        ok: false,
        code: failCode,
        error: failCode,
        message: `Gemini 网页控件设置失败：${errors.join(",")}`,
        target_model: wantedModel || null,
        target_thinking: wantedThinking || null,
        actual_model: actual.model || null,
        actual_thinking: actual.thinking || null,
        applied,
        state,
        errors,
        unavailable_notice: unavailableNotice,
      };
    }
    return {
      ok: true,
      applied,
      state,
      errors,
      target_model: wantedModel || null,
      target_thinking: wantedThinking || null,
      actual_model: actual.model || null,
      actual_thinking: actual.thinking || null,
      unavailable_notice: unavailableNotice,
      code: null,
      error: null,
    };
  }

  async function discoverGeminiModels() {
    try {
      const state = await inspectGeminiUi();
      return Array.isArray(state && state.models) ? state.models : [];
    } catch (e) {
      return [];
    }
  }

  async function setGeminiModel(model) {
    return applyUiPrefs({ model });
  }

  async function setGeminiThinking(thinking) {
    return applyUiPrefs({ thinking });
  }

  function reportUiState(force) {
    if (!advisorSessionId) return;
    const state = buildUiState();
    const key = JSON.stringify([
      state.available,
      state.model,
      state.thinking,
      state.controls,
      state.models,
      state.thinking_options,
      state.composer_ok,
      state.send_btn_ok,
      state.model_menu_ok,
      state.thinking_ok,
      state.stop_btn_ok,
      state.generating,
      state.chat_url || "",
      state.error || "",
    ]);
    const now = Date.now();
    if (!force && key === lastUiReportKey && now - lastUiReportAt < 15000) return;
    lastUiReportKey = key;
    lastUiReportAt = now;
    sendRuntime({
      type: "bridge_gemini_ui_state",
      payload: { advisor_session_id: advisorSessionId, chat_url: location.href, state },
    });
  }

  // -------------------------------------------------------------------------
  // Gemini web tool permission prompts (conservative detection / answering)
  // -------------------------------------------------------------------------

  const PERMISSION_TEXT_RE = /(要允许|是否允许|允许.{0,40}(?:使用|调用|访问)|allow\s+gemini\s+to\s+(?:use|call|access)|permission\s+(?:to\s+)?(?:use|call|access))/i;
  const PERMISSION_BLOCK_RE = /(captcha|验证码|密码|password|付款|支付|订阅|手机号|登录|sign\s*in|log\s*in|verify\s+your|安全验证|两步验证|terms\s+of\s+service|隐私政策|privacy\s+policy)/i;
  const PERMISSION_QUESTION_RE = /(要允许|是否允许|允许.{0,40}(?:使用|调用|访问)|allow\s+gemini\s+to\s+(?:use|call|access)|permission\s+(?:to\s+)?(?:use|call|access))/i;
  const PERMISSION_ACTION_LABEL_MAX_CHARS = 40;
  const PERMISSION_CONTAINER_MAX_CHARS = 2500;
  const PERMISSION_CLOSE_GRACE_MS = 2500;
  const PERMISSION_CLICK_MAX_ATTEMPTS = 3;
  const PERMISSION_FAILURE_COOLDOWN_MS = 60000;
  const PERMISSION_PROMPT_MAX_SENDS = 2;
  const PERMISSION_PROMPT_RESEND_MS = 3000;
  let activePermission = null;
  let permissionCounter = 0;
  let lastPermissionSeenAt = 0;
  let permissionMissingSince = 0;
  let permissionMissingKey = "";
  const PERMISSION_AUTO_RESOLVE_WINDOW_MS = 60000;
  const PERMISSION_AUTO_RESOLVE_MAX_PER_WINDOW = 6;
  const permissionResolveHistory = new Map();
  const permissionClickFailures = new Map();

  function normalizeToolName(raw) {
    return String(raw || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9_\u4e00-\u9fff]+/g, "_")
      .replace(/_+/g, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 80);
  }

  function extractPermissionTool(text) {
    const raw = String(text || "");
    const quoted = [
      /要允许\s*[^“"「'']{0,24}[“"「'']([^”"」'']{2,80})[”"」'']/i,
      /允许[^“"「'']{0,40}[“"「'']([^”"」'']{2,80})[”"」'']/i,
      /(?:use|call|access)\s*[“"「'']([^”"」'']{2,80})[”"」'']/i,
    ];
    for (const re of quoted) {
      const match = re.exec(raw);
      if (match && match[1] && cleanText(match[1]).length >= 2) return cleanText(match[1], 80);
    }
    const plain = [
      /允许\s*Gemini\s*(?:使用|调用|访问)\s*([A-Za-z0-9_.\- ]{2,80})/i,
      /allow\s+gemini\s+to\s+(?:use|call|access)\s+([A-Za-z0-9_.\- ]{2,80})/i,
    ];
    for (const re of plain) {
      const match = re.exec(raw);
      if (match && match[1]) return cleanText(match[1], 80);
    }
    return "";
  }

  function classifyPermissionButton(label) {
    const text = cleanText(label, 100);
    if (!text) return "other";
    if (/(始终允许|总是允许|一直允许|永远允许|always\s*allow|allow\s*always|always\s*permit)/i.test(text)) return "always_allow";
    if (/(拒绝|不允许|不同意|取消|deny|block|disallow|cancel|not\s*now|no\s*thanks)/i.test(text)) return "deny";
    if (/(仅此一次|只此一次|允许|同意|批准|allow|approve|continue|confirm|yes|ok)/i.test(text)) return "allow_once";
    return "other";
  }

  function isPermissionActionLabel(label) {
    const text = cleanText(label, 100);
    if (!text || text.length > PERMISSION_ACTION_LABEL_MAX_CHARS) return false;
    if (/[?？]\s*$/.test(text)) return false;
    if (PERMISSION_QUESTION_RE.test(text)) return false;
    if (/[“”"「」'']/.test(text) && !/^(允许|拒绝|不同意|始终|总是|always|allow|deny|block|disallow)/i.test(text)) {
      return false;
    }
    return classifyPermissionButton(text) !== "other";
  }

  function collectPermissionButtons(container) {
    if (!container || !container.querySelectorAll) return [];
    let nodes = [];
    try {
      nodes = Array.from(container.querySelectorAll('button, [role="button"]'));
    } catch (e) {
      return [];
    }
    const out = [];
    const seen = new Set();
    for (const el of nodes) {
      if (!isInteractiveVisible(el)) continue;
      const label = cleanText(
        el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("title") || "",
        100
      );
      if (!label || seen.has(label)) continue;
      if (!isPermissionActionLabel(label)) continue;
      const kind = classifyPermissionButton(label);
      if (kind === "other") continue;
      seen.add(label);
      out.push({ el, label, kind });
      if (out.length >= 8) break;
    }
    return out;
  }

  function isPermissionContainer(el) {
    if (!el || !isVisible(el)) return false;
    if (el.closest && el.closest("#ag-advisor-root")) return false;
    return true;
  }

  function permissionPromptFingerprint(found) {
    if (!found) return "";
    const labels = (found.buttons || [])
      .map((b) => `${String(b.kind || "other")}:${cleanText(b.label, 60)}`)
      .sort()
      .join("|");
    return `${found.tool_name || ""}|${labels}`;
  }

  function analyzePermissionContainer(container) {
    if (!isPermissionContainer(container)) return null;
    let rawText = "";
    try {
      rawText = String(container.innerText || container.textContent || "");
    } catch (e) {
      rawText = "";
    }
    if (!rawText || rawText.length > PERMISSION_CONTAINER_MAX_CHARS) return null;
    const text = cleanText(rawText, PERMISSION_CONTAINER_MAX_CHARS);
    if (!text) return null;
    if (!PERMISSION_TEXT_RE.test(text) || PERMISSION_BLOCK_RE.test(text)) return null;
    const buttons = collectPermissionButtons(container);
    if (buttons.length < 2) return null;
    const hasAllow = buttons.some((b) => b.kind === "allow_once" || b.kind === "always_allow");
    const hasDeny = buttons.some((b) => b.kind === "deny");
    if (!hasAllow || !hasDeny) return null;
    const toolDisplay = extractPermissionTool(text);
    const toolName = normalizeToolName(toolDisplay);
    if (!toolDisplay || !toolName) return null;
    const info = {
      container,
      tool_display: toolDisplay,
      tool_name: toolName,
      prompt_text: text.slice(0, 1000),
      buttons,
      text_length: text.length,
    };
    info.fingerprint = permissionPromptFingerprint(info);
    info.key = `${info.tool_name}|${info.fingerprint}`;
    return info;
  }

  function findPermissionPrompt() {
    const selectors = [
      '[role="dialog"]',
      '[role="alertdialog"]',
      '[role="alert"]',
      'mat-dialog-container',
      '.cdk-overlay-pane',
      '[data-test-id*="permission" i]',
      '[data-test-id*="confirm" i]',
      '[class*="permission" i]',
      '[class*="dialog" i]',
      '[class*="modal" i]',
    ];
    const seen = new Set();
    let best = null;
    const consider = (node) => {
      if (!node || seen.has(node)) return;
      seen.add(node);
      const info = analyzePermissionContainer(node);
      if (info && (!best || info.text_length < best.text_length)) best = info;
    };
    for (const sel of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(sel));
      } catch (e) {
        continue;
      }
      for (const node of nodes) consider(node);
    }
    if (!best) {
      try {
        const xpath =
          "//text()[contains(., '要允许') or contains(., 'Allow Gemini') or contains(., 'allow Gemini') or contains(., '是否允许')]";
        const snapshot = document.evaluate(xpath, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
        const count = Math.min(snapshot.snapshotLength, 24);
        for (let i = 0; i < count; i += 1) {
          const textNode = snapshot.snapshotItem(i);
          let el = textNode && textNode.parentElement;
          for (let depth = 0; el && depth < 8; depth += 1, el = el.parentElement) {
            consider(el);
          }
        }
      } catch (e) {}
    }
    return best;
  }

  function sendPermissionPromptPayload(found) {
    if (!activePermission || !found) return;
    if ((activePermission.sendAttempts || 0) >= PERMISSION_PROMPT_MAX_SENDS) return;
    activePermission.sendAttempts = (activePermission.sendAttempts || 0) + 1;
    activePermission.lastSendAt = Date.now();
    const payload = {
      advisor_session_id: advisorSessionId,
      chat_url: location.href,
      request_id: activePermission.request_id,
      tool_name: activePermission.tool_name,
      tool_display: activePermission.tool_display,
      prompt_text: activePermission.prompt_text,
      buttons: found.buttons.map((b) => ({ label: b.label, kind: b.kind })),
      fingerprint: activePermission.fingerprint,
      turn_id: activePermission.turn_id || null,
      turn_request_id: activePermission.turn_request_id || null,
      still_visible: true,
      silent: true,
    };
    sendRuntime({ type: "bridge_permission_prompt", payload }).then((resp) => {
      if (
        resp &&
        (resp.ok || resp.duplicate) &&
        activePermission &&
        activePermission.request_id === payload.request_id
      ) {
        if (typeof resp.request_id === "string" && resp.request_id.trim()) {
          activePermission.request_id = resp.request_id.trim();
        }
        activePermission.sent = true;
      }
    });
  }

  function sendPermissionClosedPayload(prev, reason) {
    if (!prev || !prev.sent) return;
    sendRuntime({
      type: "bridge_permission_prompt_resolved",
      payload: {
        advisor_session_id: advisorSessionId,
        chat_url: location.href,
        request_id: prev.request_id,
        tool_name: prev.tool_name,
        fingerprint: prev.fingerprint || null,
        reason: reason || "prompt_closed",
        ok: true,
        still_visible: false,
      },
    });
  }

  function permissionPromptBlocking() {
    if (activePermission) return true;
    const now = Date.now();
    if (lastPermissionSeenAt && now - lastPermissionSeenAt < 1800) return true;
    if (permissionMissingSince && now - permissionMissingSince < PERMISSION_CLOSE_GRACE_MS) return true;
    return false;
  }

  function scanPermissionPrompt() {
    if (uiOpBusy) return;
    if (!isGeminiUrl(location.href)) return;
    let found = null;
    try {
      found = findPermissionPrompt();
    } catch (e) {
      found = null;
    }
    const now = Date.now();
    if (!found) {
      if (activePermission) {
        const key = activePermission.key || "";
        if (permissionMissingKey !== key) {
          permissionMissingKey = key;
          permissionMissingSince = now;
        }
        if (now - (permissionMissingSince || now) >= PERMISSION_CLOSE_GRACE_MS) {
          const prev = activePermission;
          activePermission = null;
          permissionMissingKey = "";
          permissionMissingSince = 0;
          permissionClickFailures.delete(prev.key || "");
          sendPermissionClosedPayload(prev, "prompt_closed");
        }
      }
      return;
    }
    lastPermissionSeenAt = now;
    permissionMissingSince = 0;
    permissionMissingKey = "";
    const key = found.key || `${found.tool_name}|${found.fingerprint}`;
    if (activePermission && activePermission.key === key) {
      activePermission.container = found.container;
      activePermission.buttons = found.buttons;
      activePermission.tool_display = found.tool_display;
      if (!activePermission.sent && (activePermission.sendAttempts || 0) < PERMISSION_PROMPT_MAX_SENDS) {
        const lastSend = activePermission.lastSendAt || 0;
        if (!lastSend || now - lastSend >= PERMISSION_PROMPT_RESEND_MS) {
          sendPermissionPromptPayload(found);
        }
      }
      return;
    }
    if (activePermission) {
      const prev = activePermission;
      activePermission = null;
      sendPermissionClosedPayload(prev, "prompt_changed");
    }
    const failState = permissionClickFailures.get(key);
    if (failState && failState.cooldownUntil && now < failState.cooldownUntil) {
      return;
    }
    const recentResolutions = (permissionResolveHistory.get(key) || []).filter(
      (ts) => now - ts < PERMISSION_AUTO_RESOLVE_WINDOW_MS
    );
    if (recentResolutions.length) permissionResolveHistory.set(key, recentResolutions);
    else permissionResolveHistory.delete(key);
    if (recentResolutions.length >= PERMISSION_AUTO_RESOLVE_MAX_PER_WINDOW) {
      permissionClickFailures.set(key, {
        count: (failState && failState.count) || 0,
        cooldownUntil: now + PERMISSION_FAILURE_COOLDOWN_MS,
        circuitOpen: true,
      });
      if (!failState || !failState.circuitOpen) {
        sendRuntime({
          type: "bridge_permission_prompt_resolved",
          payload: {
            advisor_session_id: advisorSessionId,
            chat_url: location.href,
            request_id: null,
            tool_name: found.tool_name,
            fingerprint: found.fingerprint || null,
            reason: "circuit_open",
            ok: false,
            still_visible: true,
            code: "PERMISSION_CIRCUIT_OPEN",
          },
        });
      }
      return;
    }
    const requestId = `perm_${Date.now()}_${++permissionCounter}`;
    activePermission = {
      key,
      fingerprint: found.fingerprint,
      request_id: requestId,
      tool_name: found.tool_name,
      tool_display: found.tool_display,
      prompt_text: found.prompt_text,
      buttons: found.buttons,
      container: found.container,
      sent: false,
      sendAttempts: 0,
      lastSendAt: 0,
      clickAttempts: 0,
      turn_id: tracking && tracking.turnId ? tracking.turnId : pendingSend && pendingSend.turnId ? pendingSend.turnId : null,
      turn_request_id: activeRequestId || null,
    };
    sendPermissionPromptPayload(found);
  }

  async function answerPermission(msg) {
    const expectedUrl = expectedChatUrlFrom(msg);
    if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
      return {
        ok: false,
        code: "CHAT_MISMATCH",
        message: "chat URL mismatch",
        detail: { expected_chat_url: expectedUrl, chat_url: location.href },
      };
    }
    const requestId = typeof msg.request_id === "string" ? msg.request_id.trim() : "";
    if (!requestId) {
      return { ok: false, code: "INVALID_REQUEST", message: "request_id is required", detail: null };
    }
    let current = null;
    try {
      current = findPermissionPrompt();
    } catch (e) {
      current = null;
    }
    if (!current) {
      return {
        ok: false,
        code: "PERMISSION_PROMPT_GONE",
        message: "permission prompt is no longer visible",
        detail: null,
      };
    }
    if (!activePermission) {
      return {
        ok: false,
        code: "PERMISSION_PROMPT_UNTRACKED",
        message: "permission prompt was not reported",
        detail: null,
      };
    }
    if (activePermission.request_id !== requestId) {
      return {
        ok: false,
        code: "PERMISSION_PROMPT_CHANGED",
        message: "active permission prompt changed",
        detail: null,
      };
    }
    if (msg.tool_name) {
      const expectedTool = normalizeToolName(msg.tool_name);
      const seenTool = normalizeToolName(activePermission.tool_name || current.tool_name);
      if (expectedTool && seenTool && expectedTool !== seenTool) {
        return {
          ok: false,
          code: "PERMISSION_TOOL_MISMATCH",
          message: "permission tool changed",
          detail: null,
        };
      }
    }
    const key = activePermission.key || "";
    const priorFailure = permissionClickFailures.get(key);
    if (priorFailure && priorFailure.cooldownUntil && Date.now() < priorFailure.cooldownUntil) {
      return {
        ok: false,
        code: "PERMISSION_BREAKER_OPEN",
        message: "permission retry cooldown is active",
        request_id: requestId,
        still_visible: true,
        cooldown_until: priorFailure.cooldownUntil,
        detail: { tool_name: activePermission.tool_name, fingerprint: activePermission.fingerprint || null },
      };
    }
    const decision = msg.decision === "deny" ? "deny" : "allow";
    const remember = Boolean(msg.remember);
    const resolvedKey = activePermission.key || `${current.tool_name}|${current.fingerprint || ""}`;
    const buttons = current.buttons || [];
    let chosen = null;
    const explicit = cleanText(msg.button_label, 100);
    if (explicit) {
      chosen =
        buttons.find((b) => cleanText(b.label, 100) === explicit) ||
        buttons.find((b) => normalizeMatchText(b.label) === normalizeMatchText(explicit)) ||
        null;
    }
    if (!chosen && decision === "deny") chosen = buttons.find((b) => b.kind === "deny") || null;
    if (!chosen && decision === "allow") {
      if (remember) {
        chosen = buttons.find((b) => b.kind === "always_allow") || buttons.find((b) => b.kind === "allow_once") || null;
      } else {
        chosen = buttons.find((b) => b.kind === "allow_once") || buttons.find((b) => b.kind === "always_allow") || null;
      }
    }
    if (!chosen) {
      return {
        ok: false,
        code: "PERMISSION_BUTTON_NOT_FOUND",
        message: "permission button not found",
        detail: { decision, available_buttons: buttons.map((b) => b.label) },
        decision,
        available_buttons: buttons.map((b) => b.label),
      };
    }
    if (decision === "allow" && !(chosen.kind === "allow_once" || chosen.kind === "always_allow")) {
      return {
        ok: false,
        code: "PERMISSION_ACTION_MISMATCH",
        message: "selected button does not allow the tool",
        request_id: requestId,
        decision,
        clicked_label: chosen.label,
        clicked_kind: chosen.kind,
        still_visible: true,
        detail: { available_buttons: buttons.map((b) => b.label) },
      };
    }
    if (decision === "deny" && chosen.kind !== "deny") {
      return {
        ok: false,
        code: "PERMISSION_ACTION_MISMATCH",
        message: "selected button does not deny the tool",
        request_id: requestId,
        decision,
        clicked_label: chosen.label,
        clicked_kind: chosen.kind,
        still_visible: true,
        detail: { available_buttons: buttons.map((b) => b.label) },
      };
    }
    activePermission.clickAttempts = (activePermission.clickAttempts || 0) + 1;
    try {
      chosen.el.click();
    } catch (e) {
      return {
        ok: false,
        code: "PERMISSION_CLICK_FAILED",
        message: "click failed",
        request_id: requestId,
        decision,
        clicked_label: chosen.label,
        clicked_kind: chosen.kind,
        still_visible: true,
        detail: null,
      };
    }
    let stillVisible = null;
    for (let i = 0; i < 4; i += 1) {
      await sleep(120);
      try {
        stillVisible = findPermissionPrompt();
      } catch (e) {
        stillVisible = null;
      }
      if (!stillVisible) break;
    }
    const resolvedAt = Date.now();
    const history = (permissionResolveHistory.get(resolvedKey) || []).filter(
      (ts) => resolvedAt - ts < PERMISSION_AUTO_RESOLVE_WINDOW_MS
    );
    history.push(resolvedAt);
    permissionResolveHistory.set(resolvedKey, history);
    if (!stillVisible) {
      activePermission = null;
      permissionClickFailures.delete(key);
      return {
        ok: true,
        resolved: true,
        request_id: requestId,
        decision,
        remember,
        clicked_label: chosen.label,
        clicked_kind: chosen.kind,
        still_visible: false,
        chat_url: location.href,
      };
    }
    const state = permissionClickFailures.get(key) || { count: 0, cooldownUntil: 0 };
    state.count = (state.count || 0) + 1;
    const clickAttempts = activePermission ? activePermission.clickAttempts || 0 : 1;
    const threshold = Math.max(
      PERMISSION_CLICK_MAX_ATTEMPTS,
      Math.min(history.length, PERMISSION_AUTO_RESOLVE_MAX_PER_WINDOW)
    );
    if (
      clickAttempts >= PERMISSION_CLICK_MAX_ATTEMPTS ||
      state.count >= threshold ||
      history.length >= PERMISSION_AUTO_RESOLVE_MAX_PER_WINDOW
    ) {
      state.cooldownUntil = resolvedAt + PERMISSION_FAILURE_COOLDOWN_MS;
      state.circuitOpen = true;
      sendRuntime({
        type: "bridge_permission_prompt_resolved",
        payload: {
          advisor_session_id: advisorSessionId,
          chat_url: location.href,
          request_id: requestId,
          tool_name: activePermission ? activePermission.tool_name : current.tool_name,
          fingerprint: activePermission ? activePermission.fingerprint || null : current.fingerprint || null,
          reason: "circuit_open",
          ok: false,
          still_visible: true,
          code: "PERMISSION_CIRCUIT_OPEN",
        },
      });
    }
    permissionClickFailures.set(key, state);
    if (activePermission) activePermission.sent = true;
    return {
      ok: false,
      resolved: false,
      code: "PERMISSION_STILL_VISIBLE",
      message: "permission prompt is still visible after click",
      request_id: requestId,
      decision,
      remember,
      clicked_label: chosen.label,
      clicked_kind: chosen.kind,
      still_visible: true,
      breaker_open: resolvedAt < (state.cooldownUntil || 0),
      click_attempts: clickAttempts,
      chat_url: location.href,
      detail: { available_buttons: buttons.map((b) => b.label), fingerprint: current.fingerprint || null },
    };
  }

  // -------------------------------------------------------------------------
  // Input + send controls
  // -------------------------------------------------------------------------

  const INPUT_SELECTORS = [
    "rich-textarea div.ql-editor[contenteditable=\"true\"]",
    "rich-textarea [contenteditable=\"true\"]",
    "div.ql-editor[contenteditable=\"true\"]",
    "div[contenteditable=\"true\"][role=\"textbox\"]",
    "div[contenteditable=\"true\"][data-placeholder]",
    "div[contenteditable=\"true\"]",
    "textarea[placeholder]",
    "textarea",
  ];

  function findInput() {
    for (const selector of INPUT_SELECTORS) {
      let nodes;
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        const node = nodes[i];
        if (isVisible(node)) return node;
      }
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      "button[aria-label*=\"Send\" i]",
      "button[aria-label*=\"发送\"]",
      "button[aria-label*=\"Submit\" i]",
      "button[data-testid=\"send-button\"]",
      "[data-testid=\"send-button\"]",
      "button.send-button",
      "button[mattooltip*=\"Send\" i]",
    ];
    let disabledCandidate = null;
    for (const selector of selectors) {
      let nodes;
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        const node = nodes[i];
        if (!isVisible(node)) continue;
        const button = node.closest ? node.closest("button") || node : node;
        if (!isVisible(button)) continue;
        if (isDisabled(button)) {
          disabledCandidate = disabledCandidate || button;
          continue;
        }
        return button;
      }
    }
    try {
      const icon = document.querySelector("mat-icon[fonticon=\"send\"]");
      if (icon && isVisible(icon)) {
        const button = icon.closest("button");
        if (button && isVisible(button) && !isDisabled(button)) return button;
      }
    } catch (e) {}
    return disabledCandidate;
  }

  function isDisabled(el) {
    try {
      return Boolean(
        el.disabled === true ||
          el.getAttribute("aria-disabled") === "true" ||
          el.classList.contains("disabled")
      );
    } catch (e) {
      return false;
    }
  }

  const STOP_LABEL_RE = /^(?:Stop response|Stop generating|Stop|停止回答|停止生成|停止)$/i;
  const NON_GENERATION_STOP_RE = /朗读|听|录音|语音|音频|audio|listen|speak|mic|voice|dictat|read aloud/i;
  const STOP_TESTID_SELECTOR =
    '[data-testid="stop-button"], [data-testid="stop-generating-button"], [data-test-id="stop-button"], [data-test-id="stop-generating-button"]';

  function findComposerRoot() {
    const input = findInput();
    if (!input) return null;
    try {
      const form = input.closest ? input.closest("form") : null;
      if (form && form.querySelector && form.querySelector('button, [role="button"]')) return form;
    } catch (e) {}
    let node = input.parentElement;
    for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
      try {
        if (node.querySelector && node.querySelector('button, [role="button"]')) return node;
      } catch (e) {}
    }
    return null;
  }

  function stopLabelParts(el) {
    if (!el) return [];
    const raw = [
      el.getAttribute ? el.getAttribute("aria-label") : "",
      el.getAttribute ? el.getAttribute("title") : "",
      el.textContent || "",
    ];
    const parts = [];
    for (const value of raw) {
      const normalized = String(value || "").replace(/\s+/g, " ").trim();
      if (normalized && !parts.includes(normalized)) parts.push(normalized);
    }
    return parts;
  }

  function isStopControlVisibleEnabled(el) {
    try {
      if (!el || !el.isConnected) return false;
      if (isDisabled(el)) return false;
      const style = window.getComputedStyle(el);
      if (!style || style.visibility === "hidden" || style.display === "none") return false;
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      let visibleByRect = Boolean(rect && rect.width > 0 && rect.height > 0);
      if (!visibleByRect && el.getClientRects) {
        const rects = el.getClientRects();
        visibleByRect = Boolean(rects && rects.length && rects[0].width > 0 && rects[0].height > 0);
      }
      return visibleByRect;
    } catch (e) {
      return false;
    }
  }

  function isGenerationStopControl(el) {
    if (!isStopControlVisibleEnabled(el)) return false;
    const parts = stopLabelParts(el);
    const name = parts.join(" ");
    const idBits = [
      el.id || "",
      el.getAttribute ? el.getAttribute("data-testid") || "" : "",
      el.getAttribute ? el.getAttribute("data-test-id") || "" : "",
    ].join(" ");
    if (NON_GENERATION_STOP_RE.test(`${name} ${idBits}`)) return false;
    try {
      if (el.matches && el.matches(STOP_TESTID_SELECTOR)) return true;
    } catch (e) {}
    return parts.some((part) => STOP_LABEL_RE.test(part));
  }

  function findStopControl() {
    const root = findComposerRoot();
    const scope = root || document;
    try {
      const nodes = Array.from(
        scope.querySelectorAll(`button, [role="button"], ${STOP_TESTID_SELECTOR}`)
      );
      for (const node of nodes) {
        const button = node.closest ? node.closest('button, [role="button"]') || node : node;
        if (isGenerationStopControl(button)) return button;
      }
    } catch (e) {}
    return null;
  }

  function isGenerating() {
    try {
      const busy = document.querySelector(
        "model-response[aria-busy=\"true\"], [data-test-id=\"model-response\"][aria-busy=\"true\"]"
      );
      if (busy && isVisible(busy)) return true;
    } catch (e) {}
    return Boolean(findStopControl());
  }

  function holdStreamAfterStop() {
    stopSuppress = true;
    tracking = null;
    pendingSend = null;
    lastFinalized = null;
    trackingChatId = null;
    trackingEpoch = turnEpoch;
    try {
      const latest = getLatestAssistantElement();
      seenAssistantKey = latest ? elementKey(latest) : seenAssistantKey;
    } catch (e) {}
  }

  // R7.1: proxy stop generation, attachment injection and session history helpers.
  async function triggerStopGeneration(msg) {
    const chatUrl = location.href;
    const requestedTurnId =
      msg && typeof msg.turn_id === "string" && msg.turn_id.trim()
        ? msg.turn_id.trim().slice(0, 120)
        : null;
    const activeTurnId =
      (tracking && tracking.turnId) || (pendingSend && pendingSend.turnId) || null;
    const turnId = requestedTurnId || activeTurnId || null;
    if (requestedTurnId && activeTurnId && requestedTurnId !== activeTurnId) {
      return {
        ok: false,
        stopped: false,
        already_stopped: false,
        code: "TURN_MISMATCH",
        message: "stop turn mismatch",
        turn_id: requestedTurnId,
        active_turn_id: activeTurnId,
        chat_url: chatUrl,
      };
    }
    if (!isGeminiUrl(chatUrl)) {
      return {
        ok: false,
        stopped: false,
        code: "NOT_GEMINI",
        message: "当前页面不是 Gemini",
        turn_id: turnId,
        chat_url: chatUrl,
      };
    }
    let control = findStopControl();
    if (!control && !isGenerating()) {
      holdStreamAfterStop();
      return {
        ok: true,
        stopped: false,
        already_stopped: true,
        code: "NOT_GENERATING",
        turn_id: turnId,
        chat_url: chatUrl,
      };
    }
    if (control) {
      try {
        control.click();
      } catch (e) {
        try {
          control.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, view: window }));
        } catch (e2) {}
      }
    } else {
      try {
        closeMenusEscape();
      } catch (e) {}
    }
    const deadline = Date.now() + 2500;
    while (Date.now() < deadline) {
      await sleep(150);
      const stillControl = findStopControl();
      const stillGenerating = Boolean(stillControl) || isGenerating();
      if (!stillGenerating) {
        holdStreamAfterStop();
        return { ok: true, stopped: true, code: "STOPPED", turn_id: turnId, chat_url: location.href };
      }
      if (control && !isStopControlVisibleEnabled(control) && !stillControl) {
        holdStreamAfterStop();
        return { ok: true, stopped: true, code: "STOPPED", turn_id: turnId, chat_url: location.href };
      }
    }
    return {
      ok: false,
      stopped: false,
      code: control ? "STOP_TIMEOUT" : "STOP_CONTROL_NOT_FOUND",
      message: control ? "点击停止后页面仍在生成" : "未找到停止生成按钮",
      turn_id: turnId,
      chat_url: location.href,
    };
  }

  function findUploadInput() {
    const scopes = [];
    const composer = findComposerRoot();
    if (composer) scopes.push(composer);
    scopes.push(document);
    for (const scope of scopes) {
      let inputs = [];
      try {
        inputs = Array.from(scope.querySelectorAll('input[type="file"]'));
      } catch (e) {}
      const usable = inputs.filter((el) => el && !el.disabled);
      if (usable.length) return usable[usable.length - 1];
    }
    return null;
  }

  function decodeBase64ToBytes(raw) {
    const bin = atob(String(raw || ""));
    const len = bin.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i += 1) bytes[i] = bin.charCodeAt(i);
    return bytes;
  }

  function injectAttachmentFile(meta) {
    const chatUrl = location.href;
    if (!isGeminiUrl(chatUrl)) {
      return { ok: false, code: "NOT_GEMINI", message: "当前页面不是 Gemini", chat_url: chatUrl };
    }
    const name = String((meta && meta.name) || "attachment.bin").slice(0, 180);
    const mime = String((meta && meta.mime) || "application/octet-stream").slice(0, 120);
    let bytes;
    try {
      bytes = decodeBase64ToBytes(meta && meta.data_b64);
    } catch (e) {
      return { ok: false, code: "INVALID_BASE64", message: "附件数据编码无效", chat_url: chatUrl };
    }
    if (!bytes.length) {
      return { ok: false, code: "INVALID_UPLOAD_DATA", message: "附件内容为空", chat_url: chatUrl };
    }
    if (bytes.length > 4 * 1024 * 1024) {
      return { ok: false, code: "UPLOAD_TOO_LARGE", message: "附件超过 4MB 代理上传上限", chat_url: chatUrl };
    }
    let file;
    try {
      file = new File([bytes], name, { type: mime, lastModified: Date.now() });
    } catch (e) {
      return { ok: false, code: "UPLOAD_FAILED", message: "无法创建附件对象", chat_url: chatUrl };
    }
    const input = findUploadInput();
    if (input) {
      try {
        const dt = new DataTransfer();
        dt.items.add(file);
        input.files = dt.files;
        input.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
        input.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
        return { ok: true, method: "input_change", code: "UPLOAD_INJECTED", chat_url: chatUrl };
      } catch (e) {}
    }
    if (/^image\//i.test(mime)) {
      try {
        const dt = new DataTransfer();
        dt.items.add(file);
        const target = findInput() || findComposerRoot() || document.activeElement || document.body;
        const ev = new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: dt });
        if (!ev.clipboardData || !ev.clipboardData.files || !ev.clipboardData.files.length) {
          try {
            Object.defineProperty(ev, "clipboardData", { value: dt });
          } catch (e2) {}
        }
        target.dispatchEvent(ev);
        return { ok: true, method: "clipboard_paste", code: "UPLOAD_INJECTED", chat_url: chatUrl };
      } catch (e) {}
    }
    return {
      ok: false,
      code: "UPLOAD_DEGRADED",
      message: "未找到 Gemini 上传控件，请点击「打开网页窗口」直接拖入或粘贴",
      chat_url: chatUrl,
    };
  }

  function canonicalSessionUrl(raw) {
    if (typeof raw !== "string" || !raw.trim()) return null;
    try {
      const parsed = new URL(raw, location.href);
      if (!/^gemini\.google\.com$/i.test(parsed.hostname || "")) return null;
      const cid = extractGeminiChatId(parsed.href);
      if (!cid) return null;
      return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
    } catch (e) {
      return null;
    }
  }

  function scrapeSessionList() {
    const chatUrl = location.href;
    const activeId = extractGeminiChatId(chatUrl);
    const sessions = [];
    const seen = new Set();
    const anchors = [];
    const seenAnchors = new Set();
    const selectors = ['a[href*="/app/"]', 'a[href*="/chat/"]', 'nav a[href*="gemini.google.com"]'];
    for (const selector of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      for (const node of nodes) {
        if (!node || seenAnchors.has(node)) continue;
        seenAnchors.add(node);
        try {
          if (node.closest && node.closest("#ag-advisor-root")) continue;
        } catch (e) {}
        anchors.push(node);
      }
    }
    for (const anchor of anchors) {
      const href = anchor.href || anchor.getAttribute("href") || "";
      const canonical = canonicalSessionUrl(href);
      if (!canonical) continue;
      const cid = extractGeminiChatId(canonical);
      if (!cid || seen.has(cid)) continue;
      seen.add(cid);
      const titleRaw =
        anchor.getAttribute("aria-label") ||
        anchor.getAttribute("title") ||
        anchor.innerText ||
        anchor.textContent ||
        "";
      const title = String(titleRaw).replace(/\s+/g, " ").trim().slice(0, 120) || "未命名会话";
      if (/^(new chat|新对话|新聊天|settings|设置|help|帮助)$/i.test(title)) continue;
      sessions.push({
        id: cid,
        session_id: cid,
        url: canonical,
        title,
        active: Boolean(activeId && cid === activeId),
      });
      if (sessions.length >= 40) break;
    }
    return {
      ok: true,
      chat_url: chatUrl,
      active_id: activeId || null,
      sessions,
      degraded: sessions.length === 0,
      message: sessions.length === 0 ? "未在侧边栏发现历史会话链接" : null,
    };
  }

  function waitForSnapshotReady(timeoutMs) {
    const deadline = Date.now() + Math.max(200, Number(timeoutMs) || 1800);
    return new Promise((resolve) => {
      const check = () => {
        let hasConversation = false;
        try {
          hasConversation = Boolean(
            document.querySelector(
              "user-query, .user-query, .user-query-container, [data-message-author-role='user'], model-response, .model-response-text, [data-message-author-role='assistant']"
            )
          );
        } catch (e) {}
        if (hasConversation) return resolve(true);
        if (Date.now() >= deadline) return resolve(false);
        setTimeout(check, 180);
      };
      check();
    });
  }

  function extractFullSessionSnapshot(sessionId) {
    const chatUrl = location.href;
    const items = [];
    let userNodes = [];
    const userSelectors = [
      "user-query",
      ".user-query",
      ".user-query-container",
      "[data-message-author-role='user']",
    ];
    for (const selector of userSelectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(selector)).filter((el) => isVisible(el));
      } catch (e) {
        continue;
      }
      const withText = nodes.filter((el) => String(el.innerText || el.textContent || "").trim().length > 0);
      if (withText.length) {
        userNodes = withText;
        break;
      }
    }
    let assistantNodes = [];
    try {
      assistantNodes = listAssistantResponseElements();
    } catch (e) {
      assistantNodes = [];
    }
    for (const node of userNodes) items.push({ el: node, role: "user" });
    for (const node of assistantNodes) items.push({ el: node, role: "gemini" });
    items.sort((a, b) => {
      if (a.el === b.el) return 0;
      try {
        const pos = a.el.compareDocumentPosition(b.el);
        return pos & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
      } catch (e) {
        return 0;
      }
    });
    const turns = [];
    for (const item of items) {
      if (item.role === "user") {
        const text = cleanBlockText(item.el.innerText || item.el.textContent || "")
          .trim()
          .slice(0, 4000);
        if (text) turns.push({ role: "user", kind: "user_input", text });
        continue;
      }
      let thinking = "";
      let answer = "";
      try {
        thinking = extractThinking(item.el) || "";
        answer = extractAnswer(item.el, thinking) || "";
      } catch (e) {}
      const cleanThinking = String(thinking || "").trim().slice(0, 12000);
      const cleanAnswer = String(answer || "").trim().slice(0, 20000);
      if (cleanThinking) turns.push({ role: "gemini", kind: "thinking", text: cleanThinking });
      if (cleanAnswer) turns.push({ role: "gemini", kind: "answer", text: cleanAnswer });
      if (turns.length >= 40) break;
    }
    let trimmed = turns.slice(-40);
    while (trimmed.length > 1 && trimmed.reduce((sum, t) => sum + t.text.length, 0) > 120000) {
      trimmed = trimmed.slice(1);
    }
    let activeModel = null;
    let activeThinking = null;
    try {
      const ui = buildUiState();
      activeModel = ui && ui.model ? String(ui.model).slice(0, 80) : null;
      activeThinking = ui && ui.thinking ? String(ui.thinking).slice(0, 80) : null;
    } catch (e) {}
    let title = "";
    try {
      const list = scrapeSessionList();
      const active = (list.sessions || []).find((s) => s.active);
      if (active && active.title) title = active.title;
    } catch (e) {}
    if (!title) {
      title =
        String(document.title || "")
          .replace(/^Gemini\s*[-–|]?\s*/i, "")
          .trim()
          .slice(0, 120) || "历史会话";
    }
    return {
      ok: true,
      session_id: String(sessionId || "").trim() || extractGeminiChatId(chatUrl) || null,
      chat_url: chatUrl,
      title,
      turns: trimmed,
      active_model: activeModel,
      active_thinking: activeThinking,
    };
  }

  async function switchSessionById(sessionId, url) {
    const targetUrl = canonicalSessionUrl(url || "");
    if (targetUrl && !matchesExpectedChatUrl(targetUrl, location.href)) {
      let clicked = false;
      try {
        const cid = extractGeminiChatId(targetUrl);
        const anchors = Array.from(document.querySelectorAll('a[href*="/app/"], a[href*="/chat/"]'));
        const match = anchors.find((a) => {
          const c = canonicalSessionUrl(a.href || a.getAttribute("href") || "");
          return c && extractGeminiChatId(c) === cid;
        });
        if (match) {
          match.click();
          clicked = true;
        }
      } catch (e) {}
      if (!clicked) {
        return {
          ok: false,
          code: "CHAT_MISMATCH",
          message: "页面尚未切换到目标历史会话",
          session_id: sessionId || null,
          chat_url: location.href,
          turns: [],
        };
      }
      const deadline = Date.now() + 8000;
      while (Date.now() < deadline && !matchesExpectedChatUrl(targetUrl, location.href)) {
        await sleep(160);
      }
      if (!matchesExpectedChatUrl(targetUrl, location.href)) {
        return {
          ok: false,
          code: "CHAT_MISMATCH",
          message: "点击历史会话后页面地址未匹配",
          session_id: sessionId || null,
          chat_url: location.href,
          turns: [],
        };
      }
    }
    await waitForSnapshotReady(1800);
    return extractFullSessionSnapshot(sessionId);
  }


  const RESPONSE_ERROR_TEXT_RE = /Something went wrong|An error occurred|出了点问题|发生错误|内容被拦截|重试/i;
  const RESPONSE_ERROR_SELECTORS = [
    '[role="alert"]',
    '[data-test-id*="error" i]',
    '[data-testid*="error" i]',
    '[data-test-id*="retry" i]',
    '[data-testid*="retry" i]',
    'button[aria-label*="Retry" i]',
    'button[aria-label*="重试"]',
    '[role="button"][aria-label*="Retry" i]',
    '[role="button"][aria-label*="重试"]',
  ];
  const RESPONSE_ERROR_EXCLUDE_SELECTOR = [
    "#ag-advisor-root",
    "user-query",
    ".user-query",
    ".user-query-container",
    ".user-message",
    ".query-content",
    "[data-message-author-role=\"user\"]",
    "textarea",
    "input",
    "[contenteditable=\"true\"]",
  ].join(", ");

  function findConversationRoot() {
    const selectors = [
      "main",
      "[role=\"main\"]",
      "conversation",
      "chat-window",
      "infinite-scroller",
      ".conversation-container",
    ];
    for (const selector of selectors) {
      let nodes = [];
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        if (isVisible(nodes[i])) return nodes[i];
      }
    }
    return null;
  }

  function isExcludedErrorNode(el) {
    if (!el) return true;
    try {
      if (el.closest && el.closest(RESPONSE_ERROR_EXCLUDE_SELECTOR)) return true;
    } catch (e) {}
    return false;
  }

  function detectResponseError() {
    try {
      const root = findConversationRoot() || document.body;
      if (!root) return false;
      for (const selector of RESPONSE_ERROR_SELECTORS) {
        let nodes = [];
        try {
          nodes = Array.from(root.querySelectorAll(selector));
        } catch (e) {
          continue;
        }
        for (const node of nodes) {
          if (!isVisible(node) || isExcludedErrorNode(node)) continue;
          const text = String(node.innerText || node.textContent || "").trim();
          if (selector === '[role="alert"]' || RESPONSE_ERROR_TEXT_RE.test(text)) return true;
          if (/retry|重试/i.test(selector)) return true;
        }
      }
      if (typeof document.createTreeWalker !== "function" || typeof NodeFilter === "undefined") {
        return false;
      }
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
      let node = walker.nextNode();
      let checked = 0;
      while (node && checked < 500) {
        checked += 1;
        const value = String(node.nodeValue || "").trim();
        if (value && value.length <= 300 && RESPONSE_ERROR_TEXT_RE.test(value)) {
          const parent = node.parentElement;
          if (parent && isVisible(parent) && !isExcludedErrorNode(parent)) return true;
        }
        node = walker.nextNode();
      }
    } catch (e) {}
    return false;
  }

  function fillInput(input, text) {
    input.focus();
    const tagName = String(input.tagName || "").toUpperCase();
    if (tagName === "TEXTAREA" || tagName === "INPUT") {
      const proto = tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value");
      if (setter && typeof setter.set === "function") {
        setter.set.call(input, text);
      } else {
        input.value = text;
      }
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    }
    try {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(input);
      if (selection) {
        selection.removeAllRanges();
        selection.addRange(range);
      }
      let inserted = false;
      try {
        inserted = document.execCommand("insertText", false, text);
      } catch (e) {
        inserted = false;
      }
      const current = String(input.innerText || input.textContent || "");
      const probe = text.trim().slice(0, 24);
      if (!inserted || (probe && !current.includes(probe))) {
        // Fallback for editors that ignore execCommand.
        try {
          input.innerText = text;
        } catch (e) {
          input.textContent = text;
        }
        try {
          input.dispatchEvent(
            new InputEvent("input", {
              bubbles: true,
              cancelable: false,
              inputType: "insertText",
              data: text,
            })
          );
        } catch (e) {
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }
      return true;
    } catch (e) {
      return false;
    }
  }

  function clearInputText(input) {
    try {
      if (!input) return false;
      input.focus();
      const tagName = String(input.tagName || "").toUpperCase();
      if (tagName === "TEXTAREA" || tagName === "INPUT") {
        return fillInput(input, "");
      }
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(input);
      if (selection) {
        selection.removeAllRanges();
        selection.addRange(range);
      }
      try {
        document.execCommand("delete", false);
      } catch (e) {}
      let current = String(input.innerText || input.textContent || "").trim();
      if (current) {
        try {
          input.innerText = "";
        } catch (e) {
          input.textContent = "";
        }
        try {
          input.dispatchEvent(
            new InputEvent("input", {
              bubbles: true,
              cancelable: false,
              inputType: "deleteContentBackward",
              data: null,
            })
          );
        } catch (e) {
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        current = String(input.innerText || input.textContent || "").trim();
      }
      return !current;
    } catch (e) {
      return false;
    }
  }

  function dispatchEnterKey(input) {
    try {
      input.focus();
      const opts = {
        key: "Enter",
        code: "Enter",
        keyCode: 13,
        which: 13,
        bubbles: true,
        cancelable: true,
      };
      input.dispatchEvent(new KeyboardEvent("keydown", opts));
      input.dispatchEvent(new KeyboardEvent("keypress", opts));
      input.dispatchEvent(new KeyboardEvent("keyup", opts));
      return true;
    } catch (e) {
      return false;
    }
  }

  function readPromptInputText(el) {
    if (!el) return "";
    try {
      const tag = String(el.tagName || "").toUpperCase();
      if (tag === "TEXTAREA" || tag === "INPUT") return String(el.value || "");
      return String(el.innerText || el.textContent || "");
    } catch (e) {
      return "";
    }
  }

  function promptSubmitConfirmation(input, originalText) {
    try {
      if (findStopControl() || isGenerating()) {
        return { confirmed: true, reason: "generating" };
      }
      if (!input || !input.isConnected) {
        return { confirmed: true, reason: "composer_replaced" };
      }
      const current = readPromptInputText(input).trim();
      if (!current || current !== String(originalText || "").trim()) {
        return { confirmed: true, reason: current ? "input_changed" : "input_cleared" };
      }
    } catch (e) {}
    return { confirmed: false, reason: null };
  }

  async function waitForPromptSubmitConfirmation(input, originalText, timeoutMs) {
    const deadline = Date.now() + Math.max(200, Number(timeoutMs) || 1500);
    while (Date.now() < deadline) {
      const check = promptSubmitConfirmation(input, originalText);
      if (check.confirmed) return check;
      await sleep(100);
    }
    return promptSubmitConfirmation(input, originalText);
  }

  async function handleSendPrompt(msg) {
    const requestId = typeof msg.request_id === "string" ? msg.request_id : `req_${Date.now()}`;
    const turnId =
      typeof msg.turn_id === "string" && msg.turn_id.trim()
        ? msg.turn_id.trim().slice(0, 120)
        : null;
    const agSessionId =
      typeof msg.ag_session_id === "string" && msg.ag_session_id.trim()
        ? msg.ag_session_id.trim().slice(0, 120)
        : null;
    const idemKey =
      typeof msg.idempotency_key === "string" && msg.idempotency_key.trim()
        ? msg.idempotency_key.trim().slice(0, 256)
        : null;
    const idemMeta = (stage = "SUBMITTED") => ({
      idempotency_key: idemKey,
      handoff_id: msg.handoff_id || null,
      task_id: msg.task_id || null,
      turn_id: turnId,
      ag_session_id: agSessionId,
      stage,
      ts_ms: Date.now(),
    });
    if (idemKey && processedIdempotencyKeys.has(idemKey)) {
      return { ok: true, duplicate: true, request_id: requestId, ...idemMeta() };
    }
    if (processedRequests.has(requestId)) {
      return { ok: true, duplicate: true, request_id: requestId, ...idemMeta() };
    }
    const sid = cleanSession(msg.advisor_session_id);
    const expectedUrl = expectedChatUrlFrom(msg);
    const expectedChatId = extractGeminiChatId(expectedUrl || location.href);
    if (!expectedChatId && msg.allow_create_chat === false) {
      return {
        ok: false,
        code: "CHAT_BINDING_REQUIRED",
        message: "bound Gemini chat is required because allow_create_chat is false",
        detail: null,
        ...idemMeta("FAILED"),
      };
    }
    advisorSessionNonce =
      typeof msg.session_nonce === "string" && msg.session_nonce.trim()
        ? msg.session_nonce.trim().slice(0, 120)
        : advisorSessionNonce;
    if (Number.isFinite(Number(msg.bridge_epoch))) bridgeEpoch = Number(msg.bridge_epoch);
    activeRequestId = requestId;
    retryOfTurnId =
      typeof msg.retry_of_turn_id === "string" && msg.retry_of_turn_id.trim()
        ? msg.retry_of_turn_id.trim().slice(0, 120)
        : null;
    eventSeqCounter = 0;
    if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
      return {
        ok: false,
        code: "CHAT_MISMATCH",
        message: "chat URL mismatch",
        detail: { expected_chat_url: expectedUrl, chat_url: location.href },
        ...idemMeta("FAILED"),
      };
    }
    if (sid) advisorSessionId = sid;
    const text = typeof msg.prompt === "string" ? msg.prompt : "";
    if (!text.trim()) {
      return { ok: false, code: "empty_prompt", message: "prompt is empty", detail: null, ...idemMeta("FAILED") };
    }
    if (sendPromptInFlight) {
      return {
        ok: false,
        code: "SEND_IN_FLIGHT",
        message: "another prompt send is in progress",
        detail: null,
        ...idemMeta("FAILED"),
      };
    }
    sendPromptInFlight = true;
    try {
      return await sendPromptCore();
    } finally {
      sendPromptInFlight = false;
    }

    async function sendPromptCore() {
    // Wait for the page/input to become ready (SPA navigation can lag).
    let input = null;
    for (let i = 0; i < 30; i += 1) {
      input = findInput();
      if (input) break;
      await sleep(250);
    }
    if (!input) {
      return { ok: false, code: "input_not_found", message: "input not found", detail: null, ...idemMeta("FAILED") };
    }

    if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
      return {
        ok: false,
        code: "CHAT_MISMATCH",
        message: "chat URL mismatch",
        detail: { expected_chat_url: expectedUrl, chat_url: location.href },
        expected_chat_url: expectedUrl,
        chat_url: location.href,
        ...idemMeta("FAILED"),
      };
    }
    let uiResult = null;
    const policy = msg.model_policy && typeof msg.model_policy === "object" ? msg.model_policy : null;
    const strictPolicy = policy ? policy.strict !== false : true;
    const uiPrefs = msg.ui_prefs && typeof msg.ui_prefs === "object" ? Object.assign({}, msg.ui_prefs) : {};
    if (policy && strictPolicy) {
      if (!uiPrefs.model && policy.target_model) uiPrefs.model = policy.target_model;
      if (!uiPrefs.thinking && policy.target_thinking) uiPrefs.thinking = policy.target_thinking;
    }
    if (uiPrefs.model || uiPrefs.thinking) {
      try {
        uiResult = await applyUiPrefs(uiPrefs);
      } catch (e) {
        uiResult = {
          ok: false,
          code: "UI_APPLY_FAILED",
          message: "ui apply failed",
          detail: null,
          state: null,
        };
      }
      input = findInput() || input;
      if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
        return { ok: false, code: "CHAT_MISMATCH", message: "chat URL mismatch", detail: null, ...idemMeta("FAILED") };
      }
      const enforcedOk = Boolean(uiResult && uiResult.ok);
      const afterApply = enforcedOk
        ? {
            model: uiResult.actual_model || (uiResult.state && uiResult.state.model) || null,
            thinking: uiResult.actual_thinking || (uiResult.state && uiResult.state.thinking) || null,
          }
        : {
            model: (uiResult && (uiResult.actual_model || (uiResult.actual && uiResult.actual.model))) || null,
            thinking: (uiResult && (uiResult.actual_thinking || (uiResult.actual && uiResult.actual.thinking))) || null,
          };
      const modelMismatch = Boolean(
        uiPrefs.model && normalizeMatchText(canonicalOptionModel(afterApply.model) || afterApply.model || "") !== normalizeMatchText(canonicalOptionModel(uiPrefs.model) || uiPrefs.model)
      );
      const thinkingMismatch = Boolean(
        uiPrefs.thinking && normalizeMatchText(canonicalThinkingName(afterApply.thinking) || afterApply.thinking || "") !== normalizeMatchText(canonicalThinkingName(uiPrefs.thinking) || uiPrefs.thinking)
      );
      if (!enforcedOk || modelMismatch || thinkingMismatch) {
        if (strictPolicy || !policy) {
          const rawCode = String((uiResult && (uiResult.code || uiResult.error)) || "");
          const failCode = modelMismatch || /MODEL|UI_MODEL/.test(rawCode)
            ? "MODEL_ENFORCE_FAILED"
            : thinkingMismatch || /THINKING|UI_THINKING/.test(rawCode)
            ? "THINKING_ENFORCE_FAILED"
            : rawCode || "MODEL_ENFORCE_FAILED";
          const failMessage =
            (uiResult && uiResult.message) ||
            `模型/思考强制校验失败，已中止发送：target=${uiPrefs.model || "-"}/${uiPrefs.thinking || "-"} actual=${afterApply.model || "-"}/${afterApply.thinking || "-"}`;
          return {
            ok: false,
            code: failCode,
            error: failCode,
            message: failMessage,
            detail: {
              target_model: uiPrefs.model || null,
              target_thinking: uiPrefs.thinking || null,
              actual_model: afterApply.model || null,
              actual_thinking: afterApply.thinking || null,
              expected: { model: uiPrefs.model || null, thinking: uiPrefs.thinking || null },
              actual: { model: afterApply.model || null, thinking: afterApply.thinking || null },
              applied: uiResult ? uiResult.applied : null,
              raw_code: rawCode || null,
            },
            target_model: uiPrefs.model || null,
            target_thinking: uiPrefs.thinking || null,
            actual_model: afterApply.model || null,
            actual_thinking: afterApply.thinking || null,
            model_enforce_failed: failCode === "MODEL_ENFORCE_FAILED",
            thinking_enforce_failed: failCode === "THINKING_ENFORCE_FAILED",
            ...idemMeta("FAILED"),
          };
        }
      }
    }
    // Draft protection: never overwrite or auto-send over an active user draft.
    try {
      const draftEl = input;
      let draftText = "";
      let draftTag = "";
      if (draftEl) {
        draftTag = String(draftEl.tagName || "").toUpperCase();
        if (draftTag === "TEXTAREA" || draftTag === "INPUT") {
          draftText = draftEl.value || "";
        } else {
          draftText = draftEl.innerText || draftEl.textContent || "";
        }
      }
      draftText = String(draftText).trim();
      const activeEl = document.activeElement;
      const isEditorActive = !!(draftEl && (activeEl === draftEl || (activeEl && draftEl.contains && draftEl.contains(activeEl))));
      const isEditorEditable = !!(draftEl && (draftTag === "TEXTAREA" || draftTag === "INPUT" || draftEl.isContentEditable));
      // Allow an idempotent retry when the pending draft is the exact same text
      // (e.g. a prior submit attempt timed out after injecting the prompt).
      // Without this, the composer stays focused and blocks its own retry as a
      // "user draft" indefinitely.
      const normalizeDraftText = (value) => String(value || "").replace(/\s+/g, " ").trim();
      const normalizedIncoming = normalizeDraftText(text);
      const normalizedDraft = normalizeDraftText(draftText);
      const sameAsIncoming = Boolean(
        normalizedIncoming && normalizedDraft && normalizedIncoming === normalizedDraft
      );
      if (draftText && isEditorActive && isEditorEditable && !sameAsIncoming) {
        shellPendingPrompt = { msg: msg };
        shellDraftReason = "当前编辑器有用户草稿（" + draftText.length + " 字符）";
        try {
          shellShowPendingNotice();
        } catch (e) {}
        return {
          ok: false,
          code: "DRAFT_PROTECTED",
          message: "editor contains user draft",
          detail: { composing: Boolean(isEditorActive && isEditorEditable), len: draftText.length },
          ...idemMeta("FAILED"),
        };
      }
    } catch (e) {}
    shellDraftReason = "";
    try {
      const snapUi = readControlsState();
      if (snapUi && snapUi.model) activeTurnModel = String(snapUi.model).slice(0, 80);
      if (snapUi && snapUi.thinking) activeTurnThinking = String(snapUi.thinking).slice(0, 40);
    } catch (e) {}
    armPendingSend(turnId, sid, msg.task_id || null);
    activeTaskId = msg.task_id || null;
    if (!fillInput(input, text)) {
      pendingSend = null;
      return { ok: false, code: "fill_failed", message: "fill input failed", detail: null, ...idemMeta("FAILED") };
    }
    const injectedAtMs = Date.now();
    try {
      sendRuntime({
        type: "bridge_dispatch_stage",
        payload: {
          advisor_session_id: advisorSessionId || sid,
          ag_session_id: agSessionId,
          turn_id: turnId,
          chat_url: location.href,
          mode: msg.mode || null,
          inject_only: msg.inject_only === true,
          stage: "INJECTED",
          request_id: requestId,
          retry_of_turn_id: retryOfTurnId,
          bridge_epoch: bridgeEpoch,
          session_nonce: advisorSessionNonce,
          idempotency_key: idemKey,
          handoff_id: msg.handoff_id || null,
          task_id: msg.task_id || null,
          injected_at_ms: injectedAtMs,
          ts_ms: injectedAtMs,
        },
      });
    } catch (e) {}
    if (msg.inject_only === true) {
      await sleep(150);
      const clearTarget = findInput() || input;
      const cleared = clearInputText(clearTarget);
      pendingSend = null;
      activeTaskId = null;
      return {
        ok: true,
        request_id: requestId,
        method: "inject_only",
        chat_url: location.href,
        injected_only: true,
        cleared: Boolean(cleared),
        injected_at_ms: injectedAtMs,
        submitted_confirmed: false,
        submit_confirmation: "inject_only",
        ...idemMeta("INJECTED"),
      };
    }
    await sleep(160);

    let clicked = false;
    let method = "button";
    for (let attempt = 0; attempt < 30; attempt += 1) {
      const button = findSendButton();
      if (button && !isDisabled(button)) {
        try {
          button.click();
          clicked = true;
          method = "button";
          break;
        } catch (e) {}
      }
      await sleep(120);
    }
    if (!clicked) {
      clicked = dispatchEnterKey(input);
      method = "enter_key";
    }
    if (!clicked) {
      pendingSend = null;
      return { ok: false, code: "send_button_failed", message: "send button failed", detail: null, ...idemMeta("FAILED") };
    }
    const clickedAtMs = Date.now();
    const confirmation = await waitForPromptSubmitConfirmation(input, text, 5000);
    if (!confirmation || !confirmation.confirmed) {
      pendingSend = null;
      return {
        ok: false,
        code: "SUBMIT_UNCONFIRMED",
        message: "send click did not confirm submission",
        detail: {
          clicked: true,
          method: method,
          waited_ms: Math.max(0, Date.now() - clickedAtMs),
          composer_ok: Boolean(findInput()),
          generating: Boolean(isGenerating()),
          chat_url: location.href,
        },
        chat_url: location.href,
        ...idemMeta("FAILED"),
      };
    }
    const postSubmitUrl = location.href || "";
    if (expectedChatId) {
      const postChatId = extractGeminiChatId(postSubmitUrl);
      if (!postChatId || postChatId !== expectedChatId) {
        pendingSend = null;
        return {
          ok: false,
          code: "SILENT_NEW_CHAT_DETECTED",
          message: "Gemini silently switched to a new chat after submit",
          detail: { expected_chat_id: expectedChatId, chat_url: postSubmitUrl },
          expected_chat_url: expectedUrl,
          chat_url: postSubmitUrl,
          ...idemMeta("FAILED"),
        };
      }
    }
    processedRequests.add(requestId);
    if (processedRequests.size > 120) {
      const first = processedRequests.values().next().value;
      processedRequests.delete(first);
    }
    if (idemKey) {
      processedIdempotencyKeys.add(idemKey);
      if (processedIdempotencyKeys.size > 200) {
        const firstIdem = processedIdempotencyKeys.values().next().value;
        processedIdempotencyKeys.delete(firstIdem);
      }
    }
    const confirmedAtMs = Date.now();
    return {
      ok: true,
      request_id: requestId,
      method: method,
      chat_url: location.href,
      ui_applied: uiResult ? uiResult.applied : null,
      ui_state: uiResult ? uiResult.state : null,
      model: (uiResult && (uiResult.actual_model || (uiResult.state && uiResult.state.model))) || activeTurnModel || null,
      thinking: (uiResult && (uiResult.actual_thinking || (uiResult.state && uiResult.state.thinking))) || activeTurnThinking || null,
      actual_model: (uiResult && uiResult.actual_model) || activeTurnModel || null,
      actual_thinking: (uiResult && uiResult.actual_thinking) || activeTurnThinking || null,
      model_auto_promoted: Boolean(policy && policy.model_auto_promoted),
      auto_new_model: Boolean(policy && policy.auto_new_model),
      model_policy_reason: (policy && policy.model_reason) || null,
      submitted_confirmed: true,
      submit_confirmation: confirmation.reason || "confirmed",
      submitted_at_ms: confirmedAtMs,
      injected_at_ms: injectedAtMs,
      ...idemMeta("SUBMITTED"),
    };
    }
  }

  // -------------------------------------------------------------------------
  // Assistant turn discovery / extraction
  // -------------------------------------------------------------------------

  function elementKey(el) {
    if (!el) return null;
    try {
      if (el.id) return `id:${el.id}`;
      for (const attr of ["data-turn-id", "data-response-id", "data-message-id", "data-test-id"]) {
        const value = el.getAttribute(attr);
        if (value) return `${attr}:${value}`;
      }
      if (!elementIdMap.has(el)) {
        elementIdCounter += 1;
        elementIdMap.set(el, `el:${elementIdCounter}`);
      }
      return elementIdMap.get(el);
    } catch (e) {
      return "el:unknown";
    }
  }

  function getLatestAssistantElement() {
    const groups = [
      "model-response",
      "message-content.model-response-text",
      "[data-message-author-role=\"assistant\"]",
      ".model-response-text",
      ".response-container .markdown",
      "message-content",
    ];
    for (const selector of groups) {
      let nodes;
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      const matches = nodes.filter((node) => {
        if (!isVisible(node)) return false;
        const text = String(node.innerText || node.textContent || "").trim();
        if (text.length > 0) return true;
        try {
          return Boolean(node.querySelector("model-thoughts, .thoughts, [class*=\"thought\" i], details"));
        } catch (e) {
          return false;
        }
      });
      if (matches.length) return matches[matches.length - 1];
    }
    return null;
  }

  const NOISE_LINE_RE =
    /^(show thinking|hide thinking|thinking|thinking process|思考过程|显示思考过程|隐藏思考过程|gemini said|gemini 说|copy|copy code|复制|复制代码|good response|bad response|share|share & export|modify response|more|thumb up|thumb down|listen|regenerate|stop|stop generating|send|analysis|analyzing|show more)$/i;

  function isConnectorNoiseText(text) {
    const compact = String(text || "").replace(/\s+/g, " ").trim();
    if (!compact) return false;
    if (/^connecting to\b.*\b(mcp|connector)\b/i.test(compact)) return true;
    return compact.length < 140 && /^connecting to\b/i.test(compact);
  }

  function cleanBlockText(raw) {
    let text = String(raw || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    text = text.replace(/^(?:gemini said|gemini 说)\s+/i, "");
    const lines = text.split("\n");
    const kept = [];
    for (const line of lines) {
      const trimmed = line.trim();
      if (NOISE_LINE_RE.test(trimmed)) continue;
      if (isConnectorNoiseText(trimmed)) continue;
      kept.push(line.replace(/[ \t]+$/g, ""));
    }
    return kept.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  }

  const STRONG_ANSWER_SELECTOR = "message-content, .model-response-text, .response-content";
  const THINKING_LABEL_RE =
    /(thinking|thought|思考|推理|reasoning|show thinking|hide thinking|显示思考|隐藏思考)/i;

  function isStrongAnswerNode(node, el) {
    if (!node || node === el) return false;
    try {
      return Boolean(node.matches && node.matches(STRONG_ANSWER_SELECTOR));
    } catch (e) {
      return false;
    }
  }

  function containsAnswerSurface(node, el) {
    if (!node || !node.querySelectorAll) return false;
    try {
      const roots = Array.from(node.querySelectorAll(STRONG_ANSWER_SELECTOR));
      for (const root of roots) {
        if (!isStrongAnswerNode(root, el) || root === node) continue;
        // A real thinking block is never an ancestor of the answer surface,
        // except for an answer surface nested inside an explicit inner thought.
        const innerThought = root.closest && root.closest("model-thoughts, .thoughts, .thought-body");
        if (innerThought && innerThought !== node && node.contains(innerThought)) continue;
        return true;
      }
    } catch (e) {}
    return false;
  }

  function hasThinkingLabel(node) {
    try {
      if (node.matches && node.matches("model-thoughts, .thoughts, .thought-body")) return true;
      const summary = node.querySelector && node.querySelector("summary");
      const label = [
        summary && (summary.innerText || summary.textContent || ""),
        node.getAttribute && node.getAttribute("aria-label"),
        node.getAttribute && node.getAttribute("data-test-id"),
        node.className && String(node.className),
      ]
        .filter(Boolean)
        .join(" ");
      return THINKING_LABEL_RE.test(label);
    } catch (e) {
      return false;
    }
  }

  function isValidThinkingNode(node, el) {
    if (!node || node === el) return false;
    if (!isVisible(node)) return false;
    // Some layouts wrap the whole model response in <details> or a broad
    // "thought" container. Never extract a wrapper that owns the answer body.
    if (containsAnswerSurface(node, el)) return false;
    try {
      if (node.matches("model-thoughts, .thoughts, .thought-container, .thought-body")) return true;
      if (node.tagName && String(node.tagName).toLowerCase() === "details") {
        return hasThinkingLabel(node);
      }
      const cls = String(node.className || "");
      if (!/thought/i.test(cls)) return false;
      // Broad class-based fallbacks are only accepted when they look like a
      // thinking block and do not contain answer roots.
      return hasThinkingLabel(node) || !node.querySelector(STRONG_ANSWER_SELECTOR);
    } catch (e) {
      return false;
    }
  }

  function collectThinkingNodes(el) {
    if (!el) return [];
    const candidates = [];
    const push = (node) => {
      if (node && !candidates.includes(node)) candidates.push(node);
    };
    const queryInto = (selector, root) => {
      try {
        if (root && root.matches && root.matches(selector)) push(root);
        if (root && root.querySelectorAll) {
          for (const node of root.querySelectorAll(selector)) push(node);
        }
      } catch (e) {}
    };
    queryInto("model-thoughts, .thoughts, .thought-body", el);
    queryInto(".thought-container", el);
    queryInto("details", el);
    if (!candidates.length) {
      queryInto("[class*=\"thought\" i]", el);
    }
    if (!candidates.length) {
      // Some layouts render thinking in an adjacent block before the response.
      let sibling = el.previousElementSibling;
      let hops = 0;
      while (sibling && hops < 2 && !candidates.length) {
        queryInto(
          "model-thoughts, .thoughts, .thought-body, .thought-container, [class*=\"thought\" i]",
          sibling
        );
        sibling = sibling.previousElementSibling;
        hops += 1;
      }
    }
    const valid = candidates.filter((node) => isValidThinkingNode(node, el));
    return valid.filter((node) => !valid.some((other) => other !== node && other.contains(node)));
  }

  function extractThinking(el) {
    const nodes = collectThinkingNodes(el);
    if (!nodes.length) return "";
    const parts = [];
    for (const node of nodes) {
      const text = cleanBlockText(node.innerText || node.textContent || "");
      if (text) parts.push(text);
    }
    return cleanBlockText(parts.join("\n"));
  }

  function looksLikePermissionPromptText(value) {
    const text = String(value || "").trim();
    if (!text || text.length > PERMISSION_CONTAINER_MAX_CHARS) return false;
    if (!PERMISSION_TEXT_RE.test(text) || PERMISSION_BLOCK_RE.test(text)) return false;
    const hasAllow = /(允许|allow|approve|同意|确认)/i.test(text);
    const hasDeny = /(拒绝|不允许|deny|disallow|block|cancel|取消)/i.test(text);
    return hasAllow && hasDeny;
  }

  function extractDeepText(node, depth) {
    if (!node || depth > 28) return "";
    const nodeType = node.nodeType;
    if (nodeType === 3) return String(node.nodeValue || "");
    if (nodeType !== 1 && nodeType !== 9 && nodeType !== 11) return "";
    let tag = "";
    try {
      tag = String(node.tagName || "").toUpperCase();
    } catch (e) {
      tag = "";
    }
    if (
      tag === "SCRIPT" ||
      tag === "STYLE" ||
      tag === "NOSCRIPT" ||
      tag === "SVG" ||
      tag === "TEXTAREA" ||
      tag === "TEMPLATE" ||
      tag === "BUTTON" ||
      tag === "MAT-ICON"
    ) {
      return "";
    }
    if (node.id === "ag-advisor-root") return "";
    if (tag === "BR") return "\n";
    if (node.shadowRoot) {
      let shadowText = "";
      try {
        shadowText = extractDeepText(node.shadowRoot, depth + 1);
      } catch (e) {
        shadowText = "";
      }
      if (shadowText && shadowText.trim()) return shadowText;
    }
    const parts = [];
    const children = node.childNodes || [];
    for (let i = 0; i < children.length; i += 1) {
      const piece = extractDeepText(children[i], depth + 1);
      if (piece) parts.push(piece);
    }
    let out = parts.join("");
    const block =
      tag === "P" ||
      tag === "DIV" ||
      tag === "PRE" ||
      tag === "LI" ||
      tag === "TR" ||
      tag === "CODE-BLOCK" ||
      tag === "H1" ||
      tag === "H2" ||
      tag === "H3" ||
      tag === "H4" ||
      tag === "BLOCKQUOTE";
    if (block && out && !out.endsWith("\n")) out += "\n";
    return out;
  }

  function extractReadableText(node) {
    if (!node) return "";
    let visible = "";
    try {
      visible = String(node.innerText || node.textContent || "");
    } catch (e) {
      visible = "";
    }
    let deep = "";
    try {
      deep = extractDeepText(node, 0);
    } catch (e) {
      deep = "";
    }
    if (!deep || !deep.trim()) return visible;
    if (!visible || !visible.trim()) return deep;
    const visibleTrim = visible.trim();
    const deepTrim = deep.trim();
    if (deepTrim === visibleTrim) return visible;
    const deepHasCodeMarkers = /```|<code|code-block/i.test(deep);
    if (deepTrim.length > visibleTrim.length + 16 || deepHasCodeMarkers) {
      return deep;
    }
    return visible;
  }

  function extractAnswer(el, thinkingText) {
    if (!el) return "";
    const thoughtNodes = collectThinkingNodes(el);
    const insideThinking = (node) => {
      try {
        return thoughtNodes.some((t) => t === node || t.contains(node));
      } catch (e) {
        return false;
      }
    };
    let roots = [];
    try {
      roots = Array.from(
        el.querySelectorAll("message-content, .model-response-text, .response-content, .markdown")
      ).filter((node) => {
        if (!isVisible(node)) return false;
        if (insideThinking(node)) return false;
        return true;
      });
    } catch (e) {
      roots = [];
    }
    // Prefer outermost roots and drop nested duplicates.
    roots = roots.filter((node) => !roots.some((other) => other !== node && other.contains(node)));
    const rootTexts = roots
      .map((node) => cleanBlockText(extractReadableText(node)))
      .filter((text) => text && !looksLikePermissionPromptText(text));
    const substantive = rootTexts.filter((text) => !isConnectorNoiseText(text));
    let answer = "";
    if (substantive.length) {
      answer = cleanBlockText(substantive.join("\n"));
    } else if (rootTexts.length) {
      answer = cleanBlockText(rootTexts.join("\n"));
    } else {
      let raw = extractReadableText(el);
      for (const node of thoughtNodes) {
        const thoughtText = String(node.innerText || node.textContent || "").trim();
        if (thoughtText && raw.includes(thoughtText)) {
          raw = raw.replace(thoughtText, "");
        }
      }
      answer = cleanBlockText(raw);
    }
    const cleanThinking = cleanBlockText(thinkingText || "");
    if (cleanThinking && answer.includes(cleanThinking)) {
      answer = cleanBlockText(answer.replace(cleanThinking, ""));
    }
    if (isConnectorNoiseText(answer)) return "";
    if (looksLikePermissionPromptText(answer)) return "";
    return answer;
  }

  function snapshotElement(el) {
    const key = elementKey(el);
    const thinking = extractThinking(el);
    const answer = extractAnswer(el, thinking);
    return { el, key, thinking, answer };
  }

  // -------------------------------------------------------------------------
  // Streaming state machine
  // -------------------------------------------------------------------------

  const ASSISTANT_RESPONSE_SELECTORS = [
    "model-response",
    "[data-message-author-role=\"assistant\"]",
    "message-content.model-response-text",
    ".model-response-text",
    ".response-container .markdown",
  ];

  function listAssistantResponseElements() {
    for (const selector of ASSISTANT_RESPONSE_SELECTORS) {
      let nodes;
      try {
        nodes = Array.from(document.querySelectorAll(selector));
      } catch (e) {
        continue;
      }
      const matches = nodes.filter((node) => {
        try {
          return isVisible(node);
        } catch (e) {
          return false;
        }
      });
      if (matches.length) return matches;
    }
    return [];
  }

  function assistantResponseFingerprint(info) {
    if (!info) return "";
    const answer = String(info.answer || "");
    return `${info.key || ""}:${answer.length}:${answer.slice(0, 80)}`;
  }

  function captureAssistantBaseline() {
    const containers = listAssistantResponseElements();
    const latest = containers.length ? containers[containers.length - 1] : null;
    const snap = latest ? snapshotElement(latest) : null;
    return {
      count: containers.length,
      lastKey: snap ? snap.key : null,
      fingerprint: snap ? assistantResponseFingerprint(snap) : "",
      answer: snap ? snap.answer : "",
      thinking: snap ? snap.thinking : "",
    };
  }

  function armPendingSend(turnId, sessionId, taskId) {
    const latest = getLatestAssistantElement();
    const snap = latest ? snapshotElement(latest) : null;
    stopSuppress = false;
    const baseline = captureAssistantBaseline();
    pendingSend = {
      key: snap ? snap.key : null,
      answer: snap ? snap.answer : "",
      thinking: snap ? snap.thinking : "",
      baselineCount: baseline.count,
      baselineLastKey: baseline.lastKey,
      baselineFingerprint: baseline.fingerprint,
      at: Date.now(),
      chatId: extractGeminiChatId(location.href),
      turnEpoch: turnEpoch,
      turnId:
        typeof turnId === "string" && turnId.trim() ? turnId.trim().slice(0, 120) : null,
      lockedTurnId: Boolean(typeof turnId === "string" && turnId.trim()),
      sessionId: typeof sessionId === "string" && sessionId.trim() ? sessionId.trim().slice(0, 200) : null,
      taskId: taskId || null,
    };
    tracking = null;
    baselineInitialized = true;
    seenAssistantKey = snap ? snap.key : null;
    activeTaskId = taskId || null;
  }

  function startTracking(info, generating, turnIdOverride) {
    turnCounter += 1;
    try {
      const uiSnap = readControlsState();
      if (uiSnap && uiSnap.model) activeTurnModel = String(uiSnap.model).slice(0, 80);
      if (uiSnap && uiSnap.thinking) activeTurnThinking = String(uiSnap.thinking).slice(0, 40);
    } catch (e) {}
    const overrideTurnId =
      typeof turnIdOverride === "string" && turnIdOverride.trim()
        ? turnIdOverride.trim().slice(0, 120)
        : null;
    trackingChatId = extractGeminiChatId(location.href);
    trackingEpoch = turnEpoch;
    tracking = {
      key: info.key,
      el: info.el || null,
      turnId: overrideTurnId || `turn_${Date.now().toString(36)}_${turnCounter}`,
      lockedTurnId: Boolean(overrideTurnId),
      turnEpoch: turnEpoch,
      chatId: trackingChatId,
      thinking: "",
      answer: "",
      lastProgressAt: Date.now(),
      lastChangedAt: Date.now(),
      lastSeenThinking: info.thinking || "",
      lastSeenAnswer: info.answer || "",
      stableScans: 0,
      sawText: false,
      sawGenerating: Boolean(generating),
      finalized: false,
      emittedAny: false,
      startedAt: Date.now(),
      stalledEmitted: false,
      containerVerified: true,
    };
    seenAssistantKey = info.key;
    flushTracking(info, generating, Date.now());
  }

  function resumeTracking(info, generating) {
    if (!lastFinalized) return false;
    trackingChatId = extractGeminiChatId(location.href);
    trackingEpoch = turnEpoch;
    tracking = {
      key: info.key,
      el: info.el || null,
      turnId: lastFinalized.turnId,
      lockedTurnId: Boolean(lastFinalized.lockedTurnId),
      turnEpoch: turnEpoch,
      chatId: trackingChatId,
      thinking: lastFinalized.thinking || "",
      answer: lastFinalized.answer || "",
      lastProgressAt: Date.now(),
      lastChangedAt: Date.now(),
      lastSeenThinking: lastFinalized.thinking || "",
      lastSeenAnswer: lastFinalized.answer || "",
      stableScans: 0,
      sawText: Boolean(lastFinalized.thinking || lastFinalized.answer),
      sawGenerating: Boolean(generating),
      finalized: false,
      emittedAny: true,
      startedAt: Date.now(),
      stalledEmitted: false,
      containerVerified: true,
    };
    seenAssistantKey = info.key;
    lastFinalized = null;
    flushTracking(info, generating, Date.now());
    return true;
  }

  function normalizeCmpText(value) {
    return String(value || "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function normalizedGrowsFrom(oldText, newText) {
    const oldN = normalizeCmpText(oldText);
    const newN = normalizeCmpText(newText);
    if (!oldN || !newN || newN.length <= oldN.length) return false;
    if (newN.startsWith(oldN)) return true;
    const anchor = oldN.slice(0, Math.min(oldN.length, 48));
    return anchor.length >= 12 && newN.startsWith(anchor);
  }

  function looksLikeContinuation(oldT, oldA, newT, newA) {
    return (
      normalizedGrowsFrom(oldA, newA) ||
      normalizedGrowsFrom(oldT, newT) ||
      normalizedGrowsFrom(oldA, newT) ||
      normalizedGrowsFrom(oldT, newA)
    );
  }

  function isSameResponseContinuation(tr, info) {
    if (!tr || !info) return false;
    try {
      if (tr.el && tr.el.isConnected && info.el) {
        if (tr.el === info.el || tr.el.contains(info.el) || info.el.contains(tr.el)) {
          return true;
        }
      }
    } catch (e) {}
    const oldT = normalizeCmpText(tr.thinking);
    const oldA = normalizeCmpText(tr.answer);
    const newT = normalizeCmpText(info.thinking);
    const newA = normalizeCmpText(info.answer);
    if (!oldT && !oldA) return true;
    if (oldA && newA && (newA === oldA || newA.startsWith(oldA))) return true;
    if (oldT && newT && (newT === oldT || newT.startsWith(oldT))) return true;
    if (oldT && newA && (newA === oldT || newA.startsWith(oldT))) return true;
    if (oldA && newT && (newT === oldA || newT.startsWith(oldA))) return true;
    if (oldT && !newT && oldA && newA && newA.startsWith(oldA)) return true;
    if (!oldA && newA && oldT && (newA === oldT || newA.startsWith(oldT) || newA.includes(oldT))) {
      return true;
    }
    if (oldA && !newA && newT && oldT && (newT.startsWith(oldT) || newT.includes(oldA))) {
      return true;
    }
    return looksLikeContinuation(oldT, oldA, newT, newA);
  }

  function isDuplicateOfLastFinalized(info) {
    if (!lastFinalized || !info) return false;
    if (Date.now() - (lastFinalized.at || 0) > 300000) return false;
    const newT = normalizeCmpText(info.thinking);
    const newA = normalizeCmpText(info.answer);
    if (!newT && !newA) return false;
    return newT === lastFinalized.normThinking && newA === lastFinalized.normAnswer;
  }

  function resetStreamState() {
    stopSuppress = false;
    tracking = null;
    pendingSend = null;
    seenAssistantKey = null;
    baselineInitialized = false;
    lastFinalized = null;
    trackingChatId = null;
    trackingEpoch = turnEpoch;
    lastFailedKey = null;
    lastFailedAt = 0;
  }

  function abortTracking(reason) {
    const tr = tracking;
    const ps = pendingSend;
    if (!tr && !ps) return null;
    const turnId = tr ? tr.turnId : (ps && ps.turnId) || null;
    const epoch = tr && tr.turnEpoch != null ? tr.turnEpoch : turnEpoch;
    const taskId = activeTaskId || (ps && ps.taskId) || null;
    const normalizedReason = reason || "aborted";
    try {
      const latest = getLatestAssistantElement();
      seenAssistantKey = latest ? elementKey(latest) : seenAssistantKey;
    } catch (e) {}
    tracking = null;
    pendingSend = null;
    trackingChatId = null;
    trackingEpoch = turnEpoch;
    baselineInitialized = false;
    lastFinalized = null;
    sendRuntime({
      type: "bridge_tracking_aborted",
      payload: {
        advisor_session_id: advisorSessionId,
        chat_url: location.href,
        turn_id: turnId,
        task_id: taskId,
        reason: normalizedReason,
        request_id: activeRequestId,
        retry_of_turn_id: retryOfTurnId,
        bridge_epoch: bridgeEpoch,
        session_nonce: advisorSessionNonce,
        event_seq: (eventSeqCounter += 1),
        turn_epoch: epoch,
      },
    });
    return { turn_id: turnId, task_id: taskId, reason: normalizedReason, turn_epoch: epoch };
  }

  function emitTurnFailed(reason) {
    if (!tracking) return null;
    const current = tracking;
    const normalizedReason = reason || "thinking_only_empty";
    const payload = {
      advisor_session_id: advisorSessionId,
      chat_url: location.href,
      turn_id: current.turnId,
      task_id: activeTaskId || null,
      reason: normalizedReason,
      thinking_len: String(current.thinking || current.lastSeenThinking || "").length,
      answer_len: String(current.answer || current.lastSeenAnswer || "").length,
      request_id: activeRequestId,
      retry_of_turn_id: retryOfTurnId,
      bridge_epoch: bridgeEpoch,
      session_nonce: advisorSessionNonce,
      model: activeTurnModel,
      thinking_level: activeTurnThinking,
      event_seq: (eventSeqCounter += 1),
      turn_epoch: current.turnEpoch != null ? current.turnEpoch : trackingEpoch,
    };
    seenAssistantKey = current.key || seenAssistantKey;
    lastFailedKey = current.key || null;
    lastFailedAt = Date.now();
    tracking = null;
    trackingChatId = null;
    sendRuntime({ type: "bridge_turn_failed", payload });
    return payload;
  }

  function sendStreamDelta(phase, delta, isFinal, finalSnapshot) {
    if (!tracking) return;
    try {
      const liveChatId = extractGeminiChatId(location.href);
      if (tracking.chatId != null && liveChatId !== tracking.chatId) {
        abortTracking("navigated_away");
        return;
      }
    } catch (e) {}
    const payload = {
      advisor_session_id: advisorSessionId,
      chat_url: location.href,
      turn_id: tracking.turnId,
      phase: phase,
      delta: delta,
      is_final: Boolean(isFinal),
      task_id: activeTaskId,
      request_id: activeRequestId,
      retry_of_turn_id: retryOfTurnId,
      bridge_epoch: bridgeEpoch,
      session_nonce: advisorSessionNonce,
      model: activeTurnModel,
      thinking_level: activeTurnThinking,
      event_seq: (eventSeqCounter += 1),
      turn_epoch: tracking.turnEpoch != null ? tracking.turnEpoch : trackingEpoch,
    };
    if (finalSnapshot && typeof finalSnapshot === "object") {
      if (typeof finalSnapshot.thinking === "string") {
        payload.final_thinking = finalSnapshot.thinking;
      }
      if (typeof finalSnapshot.answer === "string") {
        payload.final_answer = finalSnapshot.answer;
      }
    }
    sendRuntime({ type: "bridge_stream", payload });
  }

  function appendPhaseDelta(phase, current) {
    if (!tracking) return null;
    const committed = tracking[phase];
    if (!current || current === committed) return null;
    if (current.startsWith(committed)) {
      const delta = current.slice(committed.length);
      if (!delta) return null;
      tracking[phase] = current;
      return delta;
    }
    // Text diverged (UI noise/collapse). Never resend/retract because the
    // daemon appends deltas; wait until the new text extends what was sent.
    return null;
  }

  function flushTracking(info, generating, now) {
    if (!tracking) return;
    if (info.key !== tracking.key) return;
    let progressed = false;

    if (!tracking.thinking && info.thinking) {
      const delta = appendPhaseDelta("thinking", info.thinking);
      if (delta) {
        sendStreamDelta("thinking", delta, false);
        progressed = true;
        tracking.emittedAny = true;
      }
    } else if (info.thinking) {
      const delta = appendPhaseDelta("thinking", info.thinking);
      if (delta) {
        sendStreamDelta("thinking", delta, false);
        progressed = true;
        tracking.emittedAny = true;
      }
    }

    if (!tracking.answer && info.answer) {
      const delta = appendPhaseDelta("answer", info.answer);
      if (delta) {
        sendStreamDelta("answer", delta, false);
        progressed = true;
        tracking.emittedAny = true;
      }
    } else if (info.answer) {
      const delta = appendPhaseDelta("answer", info.answer);
      if (delta) {
        sendStreamDelta("answer", delta, false);
        progressed = true;
        tracking.emittedAny = true;
      }
    }

    const rawChanged =
      info.thinking !== (tracking.lastSeenThinking || "") ||
      info.answer !== (tracking.lastSeenAnswer || "");
    if (rawChanged) {
      tracking.lastSeenThinking = info.thinking || "";
      tracking.lastSeenAnswer = info.answer || "";
      tracking.lastChangedAt = now;
      tracking.stableScans = 0;
    } else {
      tracking.stableScans = (tracking.stableScans || 0) + 1;
    }
    if (generating) tracking.sawGenerating = true;
    if (tracking.thinking || tracking.answer) tracking.sawText = true;
    if (progressed || rawChanged) tracking.lastProgressAt = now;
  }

  function finalizeTracking(reason) {
    if (!tracking || tracking.finalized) return;
    if (isGenerating()) return;
    if (permissionPromptBlocking()) return;
    tracking.finalized = true;
    const current = tracking;
    let finalThinking = current.thinking;
    let finalAnswer = current.answer;
    try {
      if (current.el && current.el.isConnected) {
        const fresh = snapshotElement(current.el);
        if (fresh && fresh.key === current.key) {
          if (fresh.thinking) finalThinking = fresh.thinking;
          if (fresh.answer) finalAnswer = fresh.answer;
        }
      }
    } catch (e) {}
    if (String(finalAnswer || "").trim()) {
      try {
        const uiSnap = readControlsState();
        if (uiSnap && uiSnap.model) activeTurnModel = String(uiSnap.model).slice(0, 80);
        if (uiSnap && uiSnap.thinking) activeTurnThinking = String(uiSnap.thinking).slice(0, 40);
      } catch (e) {}
      // Send the final full snapshot so the overlay reconciles to the exact
      // text rendered on the Gemini page instead of keeping streamed deltas.
      sendStreamDelta("answer", "", true, {
        thinking: finalThinking,
        answer: finalAnswer,
      });
      lastFinalized = {
        turnId: current.turnId,
        lockedTurnId: Boolean(current.lockedTurnId),
        key: current.key,
        thinking: finalThinking,
        answer: finalAnswer,
        normThinking: normalizeCmpText(finalThinking),
        normAnswer: normalizeCmpText(finalAnswer),
        at: Date.now(),
      };
    }
    tracking = null;
    reportChatUrl(false);
  }

  function scan() {
    const latest = getLatestAssistantElement();
    const generating = isGenerating();
    const now = Date.now();
    let navAborted = false;
    if (tracking) {
      const currentId = extractGeminiChatId(location.href);
      if (trackingChatId === null && currentId !== null) {
        trackingChatId = currentId;
      } else if (currentId !== trackingChatId) {
        abortTracking("navigated_away");
        navAborted = true;
      }
    } else if (pendingSend) {
      const currentId = extractGeminiChatId(location.href);
      if (pendingSend.chatId == null && currentId !== null) {
        pendingSend.chatId = currentId;
      } else if (pendingSend.chatId != null && currentId !== pendingSend.chatId) {
        abortTracking("navigated_away");
        navAborted = true;
      }
    }
    reportChatUrl(false);
    if (navAborted) return;
    if (stopSuppress) return;
    if (permissionPromptBlocking()) {
      if (tracking) {
        tracking.lastChangedAt = now;
        tracking.lastProgressAt = Math.max(tracking.lastProgressAt || 0, now);
        tracking.stableScans = 0;
        tracking.stalledEmitted = false;
      }
      return;
    }

    if (!baselineInitialized) {
      baselineInitialized = true;
      seenAssistantKey = latest ? elementKey(latest) : null;
      return;
    }

    if (!tracking) {
      if (pendingSend) {
        const containers = listAssistantResponseElements();
        const latestContainer = containers.length ? containers[containers.length - 1] : null;
        const latestSnap = latestContainer ? snapshotElement(latestContainer) : null;
        const baselineSameText = Boolean(
          latestSnap &&
            String(latestSnap.answer || "") === String(pendingSend.answer || "") &&
            String(latestSnap.thinking || "") === String(pendingSend.thinking || "")
        );
        const hasNew =
          pendingSend.baselineCount == null ||
          containers.length > pendingSend.baselineCount ||
          Boolean(
            latestSnap &&
              !baselineSameText &&
              (latestSnap.answer || latestSnap.thinking || generating)
          );
        if (!hasNew && !generating && now - pendingSend.at > 120000) {
          pendingSend = null;
        } else {
          if (!hasNew) return;
          const pendingLatest = containers.length ? containers[containers.length - 1] : latest;
          if (pendingLatest) {
            const info = snapshotElement(pendingLatest);
            if (info.answer || info.thinking || generating || info.key !== pendingSend.key) {
              const pendingTurnId = pendingSend.turnId || null;
              const pendingTaskId = pendingSend.taskId || null;
              pendingSend = null;
              if (pendingTaskId) activeTaskId = pendingTaskId;
              startTracking(info, generating, pendingTurnId);
            }
          }
          return;
        }
      }
      // Pick up a brand-new assistant response even when triggered manually.
      if (latest) {
        const key = elementKey(latest);
        const info = snapshotElement(latest);
        if (lastFailedKey && key === lastFailedKey && Date.now() - lastFailedAt < 120000) {
          seenAssistantKey = key;
          return;
        }
        if (seenAssistantKey === null) {
          if (info.answer || info.thinking || generating) {
            startTracking(info, generating);
          } else {
            seenAssistantKey = key;
          }
          return;
        }
        if (key === seenAssistantKey) {
          // A previously finalized response may keep growing after a brief
          // pause without the generating indicator; resume the same turn.
          if (lastFinalized && lastFinalized.key === key && Date.now() - lastFinalized.at < 120000) {
            if (
              looksLikeContinuation(
                lastFinalized.thinking,
                lastFinalized.answer,
                info.thinking,
                info.answer
              )
            ) {
              resumeTracking(info, generating);
              return;
            }
          }
          return;
        }
        if (isDuplicateOfLastFinalized(info)) {
          seenAssistantKey = key;
          return;
        }
        if (lastFinalized && Date.now() - lastFinalized.at < 120000) {
          if (
            looksLikeContinuation(
              lastFinalized.thinking,
              lastFinalized.answer,
              info.thinking,
              info.answer
            )
          ) {
            resumeTracking(info, generating);
            return;
          }
        }
        if (info.answer || info.thinking || generating) {
          startTracking(info, generating);
        } else {
          seenAssistantKey = key;
        }
      }
      return;
    }

    if (latest) {
      const info = snapshotElement(latest);
      if (info.key !== tracking.key) {
        if (isSameResponseContinuation(tracking, info)) {
          tracking.key = info.key;
          tracking.el = latest;
          seenAssistantKey = info.key;
          flushTracking(info, generating, now);
        } else {
          const preserveTurnId = Boolean(generating || tracking.lockedTurnId);
          const previousTurnId = tracking.turnId;
          finalizeTracking("new_turn");
          if (preserveTurnId && previousTurnId) {
            startTracking(info, generating, previousTurnId);
          } else {
            startTracking(info, generating);
          }
        }
      } else {
        tracking.el = latest;
        flushTracking(info, generating, now);
      }
    }

    if (tracking) {
      const lastChange = Math.max(tracking.lastProgressAt || 0, tracking.lastChangedAt || 0);
      const idle = Date.now() - lastChange;
      const stableFor = Date.now() - (tracking.lastChangedAt || lastChange);
      const elapsed = Date.now() - (tracking.startedAt || lastChange);
      if (!generating && stableFor >= 3000 && (tracking.stableScans || 0) >= 2) {
        const errorDetected = detectResponseError();
        const thinkingText = String(tracking.thinking || tracking.lastSeenThinking || "").trim();
        const containerExists = Boolean((tracking.el && tracking.el.isConnected) || latest);
        const thinkingOnlyEmpty =
          Boolean(tracking.containerVerified) &&
          !tracking.answer &&
          Boolean(thinkingText || containerExists);
        if (errorDetected || thinkingOnlyEmpty) {
          emitTurnFailed(errorDetected ? "error_banner" : "thinking_only_empty");
          return;
        }
      }
      if (elapsed >= 90000 && !tracking.stalledEmitted) {
        tracking.stalledEmitted = true;
        sendRuntime({
          type: "bridge_stream_stalled",
          payload: {
            advisor_session_id: advisorSessionId,
            chat_url: location.href,
            turn_id: tracking.turnId,
            task_id: activeTaskId,
            elapsed_ms: elapsed,
            turn_epoch: tracking.turnEpoch != null ? tracking.turnEpoch : trackingEpoch,
          },
        });
      } else if (
        !generating &&
        tracking.containerVerified &&
        Boolean(tracking.answer) &&
        tracking.sawText &&
        idle >= 1000 &&
        stableFor >= 1000 &&
        (tracking.stableScans || 0) >= 2
      ) {
        finalizeTracking("idle");
      } else if (!tracking.sawText && pendingSend === null && idle >= 45000 && !generating) {
        tracking = null;
      }
    }
  }

  function scheduleScan() {
    if (scanTimer) return;
    scanTimer = setTimeout(() => {
      scanTimer = null;
      try {
        scan();
      } catch (e) {}
    }, STREAM_DEBOUNCE_MS);
  }

  function isComposerSendClickTarget(target) {
    if (!target || !target.closest) return false;
    if (target.closest("#ag-advisor-root")) return false;
    const el = target.closest('button, [role="button"]');
    if (!el || isDisabled(el)) return false;
    const root = findComposerRoot();
    if (root && !root.contains(el)) return false;
    const sendBtn = findSendButton();
    if (sendBtn && (sendBtn === el || sendBtn.contains(el) || el.contains(sendBtn))) return true;
    try {
      if (
        el.matches &&
        el.matches(
          'button[data-testid="send-button"], [data-testid="send-button"], button[aria-label*="Send" i], button[aria-label*="发送"], button[aria-label*="Submit" i]'
        )
      ) {
        return true;
      }
    } catch (e) {}
    const label = accessibleText(el);
    return /^(?:send|发送|提交)/i.test(label) && !/stop|停止/i.test(label);
  }

  function isComposerSubmitTarget(target) {
    if (!target || !target.closest) return false;
    const form = target.closest("form");
    if (!form) return false;
    const input = findInput();
    if (input && form.contains(input)) return true;
    const root = findComposerRoot();
    return Boolean(root && (root === form || root.contains(form) || form.contains(root)));
  }

  function isFocusInComposerInput(target) {
    const input = findInput();
    const active = document.activeElement;
    const candidates = [target, active];
    for (const node of candidates) {
      if (!node) continue;
      if (node.closest && node.closest("#ag-advisor-root")) continue;
      if (input && (node === input || (input.contains && input.contains(node)))) return true;
      if (node.isContentEditable) {
        const root = findComposerRoot();
        if (input && input.contains(node)) return true;
        if (root && root.contains(node)) return true;
      }
    }
    return false;
  }

  function handleTrustedManualSend() {
    const now = Date.now();
    if (now - lastManualSendAt < 150) return;
    lastManualSendAt = now;
    turnEpoch += 1;
    if (tracking) abortTracking("manual_send");
    armPendingSend();
  }

  function installManualSendListeners() {
    if (!document || typeof document.addEventListener !== "function") return;
    document.addEventListener(
      "submit",
      (ev) => {
        try {
          if (!ev || ev.isTrusted !== true) return;
          if (!isComposerSubmitTarget(ev.target)) return;
          handleTrustedManualSend();
        } catch (e) {}
      },
      true
    );
    document.addEventListener(
      "click",
      (ev) => {
        try {
          if (!ev || ev.isTrusted !== true) return;
          if (!isComposerSendClickTarget(ev.target)) return;
          handleTrustedManualSend();
        } catch (e) {}
      },
      true
    );
    document.addEventListener(
      "keydown",
      (ev) => {
        try {
          if (!ev || ev.isTrusted !== true) return;
          if (ev.key !== "Enter" || ev.shiftKey || ev.isComposing) return;
          if (!isFocusInComposerInput(ev.target)) return;
          handleTrustedManualSend();
        } catch (e) {}
      },
      true
    );
  }

  // -------------------------------------------------------------------------
  // Messaging from background
  // -------------------------------------------------------------------------

  try {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (!msg || typeof msg !== "object") return false;
      if (msg.type === "AG_ADVISOR_SET_SESSION") {
        const sid = cleanSession(msg.advisor_session_id);
        if (typeof msg.session_nonce === "string" && msg.session_nonce.trim()) {
          advisorSessionNonce = msg.session_nonce.trim().slice(0, 120);
        }
        const expectedUrl = expectedChatUrlFrom(msg);
        if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
          sendResponse({
            ok: false,
            code: "CHAT_MISMATCH",
            message: "chat URL mismatch",
            detail: { expected_chat_url: expectedUrl, chat_url: location.href },
            expected_chat_url: expectedUrl,
            chat_url: location.href,
          });
          return false;
        }
        if (sid && sid !== advisorSessionId) resetStreamState();
        if (sid) advisorSessionId = sid;
        if (msg.request_url_report) reportChatUrl(true);
        if (sid) setTimeout(() => { try { reportUiState(true); scanPermissionPrompt(); } catch (e) {} }, 350);
        sendResponse({ ok: true, advisor_session_id: advisorSessionId });
        return false;
      }
      if (msg.type === "AG_ADVISOR_CLEAR_SESSION") {
        if (!msg.advisor_session_id || msg.advisor_session_id === advisorSessionId) {
          advisorSessionId = null;
          resetStreamState();
        }
        sendResponse({ ok: true });
        return false;
      }
      if (msg.type === "AG_ADVISOR_PING") {
        const mode = pwaDisplayMode();
        sendResponse({
          ok: true,
          href: location.href,
          is_pwa: mode.is_pwa,
          standalone: mode.is_pwa,
          display_mode: mode.mode,
        });
        return false;
      }
      if (msg.type === "AG_ADVISOR_SET_SOFT_REFRESH") {
        const requested = Number(msg.max_nodes);
        if (Number.isFinite(requested)) {
          softRefreshMaxNodes = Math.min(
            SOFT_REFRESH_MAX_NODES_MAX,
            Math.max(SOFT_REFRESH_MAX_NODES_MIN, Math.floor(requested))
          );
        }
        sendResponse({ ok: true, soft_refresh_max_nodes: softRefreshMaxNodes });
        return false;
      }
      if (msg.type === "AG_ADVISOR_GET_BRIDGE_DIAG") {
        let domNodes = null;
        try {
          domNodes = document.getElementsByTagName("*").length;
        } catch (e) {}
        sendResponse({
          ok: true,
          href: location.href,
          dom_nodes: domNodes,
          soft_refresh_max_nodes: softRefreshMaxNodes,
          soft_refresh_idle_ms: SOFT_REFRESH_IDLE_MS,
          visibility_state: (() => {
            try {
              return document.visibilityState || null;
            } catch (e) {
              return null;
            }
          })(),
          has_focus: (() => {
            try {
              return Boolean(document.hasFocus());
            } catch (e) {
              return null;
            }
          })(),
          advisor_session_id: advisorSessionId,
        });
        return false;
      }
      if (msg.type === "AG_ADVISOR_GET_UI_STATE") {
        const expectedUrl = expectedChatUrlFrom(msg);
        if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
          sendResponse({ ok: false, code: "CHAT_MISMATCH", message: "chat URL mismatch", detail: null });
          return false;
        }
        const sid = cleanSession(msg.advisor_session_id);
        if (sid) advisorSessionId = sid;
        if (msg.inspect === false) {
          sendResponse({ ok: true, state: buildUiState(), advisor_session_id: advisorSessionId });
          return false;
        }
        inspectGeminiUi()
          .then((state) => sendResponse({ ok: true, state, advisor_session_id: advisorSessionId }))
          .catch((err) =>
            sendResponse({
              ok: false,
              code: "UI_STATE_FAILED",
              message: String((err && err.message) || err || "ui_state_failed").slice(0, 200),
              detail: null,
              state: buildUiState({ error: "UI_STATE_FAILED" }),
            })
          );
        return true;
      }
      if (msg.type === "AG_ADVISOR_SET_UI_STATE") {
        const expectedUrl = expectedChatUrlFrom(msg);
        if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
          sendResponse({ ok: false, code: "CHAT_MISMATCH", message: "chat URL mismatch", detail: null });
          return false;
        }
        const sid = cleanSession(msg.advisor_session_id);
        if (sid) advisorSessionId = sid;
        applyUiPrefs({ model: msg.model, thinking: msg.thinking })
          .then((resp) => sendResponse({ ...resp, advisor_session_id: advisorSessionId }))
          .catch((err) =>
            sendResponse({
              ok: false,
              code: "UI_APPLY_FAILED",
              message: String((err && err.message) || err || "ui_apply_failed").slice(0, 200),
              detail: null,
              state: buildUiState({ error: "UI_APPLY_FAILED" }),
            })
          );
        return true;
      }
      if (msg.type === "AG_ADVISOR_ANSWER_PERMISSION") {
        answerPermission(msg)
          .then((resp) => sendResponse(resp))
          .catch((err) =>
            sendResponse({
              ok: false,
              code: "PERMISSION_ANSWER_FAILED",
              message: String((err && err.message) || err || "permission_answer_failed").slice(0, 200),
              detail: null,
            })
          );
        return true;
      }
      if (msg.type === "AG_ADVISOR_SEND_PROMPT") {
        handleSendPrompt(msg)
          .then((resp) => sendResponse(resp))
          .catch((err) =>
            sendResponse({
              ok: false,
              code: "SEND_FAILED",
              message: String((err && err.message) || err || "send_failed").slice(0, 200),
              detail: null,
              turn_id: msg.turn_id || null,
            })
          );
        return true;
      }
      if (msg.type === "AG_ADVISOR_STOP_GENERATION") {
        triggerStopGeneration(msg)
          .then((resp) =>
            sendResponse({
              ...resp,
              turn_id: (resp && resp.turn_id) || msg.turn_id || null,
              advisor_session_id: advisorSessionId,
            })
          )
          .catch((err) =>
            sendResponse({
              ok: false,
              stopped: false,
              code: "STOP_FAILED",
              message: String((err && err.message) || err || "stop_failed").slice(0, 200),
              chat_url: location.href,
              turn_id: msg.turn_id || null,
              advisor_session_id: advisorSessionId,
            })
          );
        return true;
      }
      if (msg.type === "AG_ADVISOR_UPLOAD_ATTACHMENT") {
        let resp;
        try {
          resp = injectAttachmentFile(msg);
        } catch (err) {
          resp = {
            ok: false,
            code: "UPLOAD_FAILED",
            message: String((err && err.message) || err || "upload_failed").slice(0, 200),
            chat_url: location.href,
          };
        }
        sendResponse({
          ...resp,
          upload_id: msg.upload_id || null,
          advisor_session_id: advisorSessionId,
        });
        return false;
      }
      if (msg.type === "AG_ADVISOR_GET_SESSIONS") {
        let resp;
        try {
          resp = scrapeSessionList();
        } catch (err) {
          resp = {
            ok: false,
            code: "SESSIONS_FAILED",
            message: String((err && err.message) || err || "sessions_failed").slice(0, 200),
            sessions: [],
            chat_url: location.href,
          };
        }
        sendResponse({ ...resp, advisor_session_id: advisorSessionId });
        return false;
      }
      if (msg.type === "AG_ADVISOR_GET_SESSION_SNAPSHOT") {
        const expectedUrl = expectedChatUrlFrom(msg);
        if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
          sendResponse({
            ok: false,
            code: "CHAT_MISMATCH",
            message: "chat URL mismatch",
            chat_url: location.href,
            turns: [],
            advisor_session_id: advisorSessionId,
          });
          return false;
        }
        waitForSnapshotReady(600).then(() => {
          let resp;
          try {
            resp = extractFullSessionSnapshot(msg.session_id || null);
          } catch (err) {
            resp = {
              ok: false,
              code: "SNAPSHOT_FAILED",
              message: String((err && err.message) || err || "snapshot_failed").slice(0, 200),
              turns: [],
              chat_url: location.href,
            };
          }
          sendResponse({ ...resp, advisor_session_id: advisorSessionId });
        });
        return true;
      }
      if (msg.type === "AG_ADVISOR_SWITCH_SESSION") {
        const expectedUrl = expectedChatUrlFrom(msg);
        if (expectedUrl && !matchesExpectedChatUrl(expectedUrl, location.href)) {
          sendResponse({
            ok: false,
            code: "CHAT_MISMATCH",
            message: "chat URL mismatch",
            chat_url: location.href,
            turns: [],
            advisor_session_id: advisorSessionId,
          });
          return false;
        }
        switchSessionById(msg.session_id || null, msg.url || expectedUrl)
          .then((resp) => sendResponse({ ...resp, advisor_session_id: advisorSessionId }))
          .catch((err) =>
            sendResponse({
              ok: false,
              code: "SWITCH_FAILED",
              message: String((err && err.message) || err || "switch_failed").slice(0, 200),
              chat_url: location.href,
              turns: [],
              advisor_session_id: advisorSessionId,
            })
          );
        return true;
      }
      return false;
    });
  } catch (e) {}

  function monitorDomBloatAndSoftRefresh(now) {
    try {
      const ts = typeof now === "number" ? now : Date.now();
      if (softRefreshPending) return false;
      if (pendingSend || sendPromptInFlight) {
        lastDomActivityAt = ts;
        return false;
      }
      if (typeof shellDetectStreaming === "function" && shellDetectStreaming()) {
        lastDomActivityAt = ts;
        return false;
      }
      // Never reload while the user has an unfinished draft in the composer.
      try {
        if (typeof findInput === "function") {
          const input = findInput();
          if (input) {
            const draft = typeof input.value === "string" ? input.value : input.textContent || "";
            if (String(draft).trim()) {
              lastDomActivityAt = ts;
              return false;
            }
          }
        }
      } catch (e) {}
      if (lastSoftRefreshAt > 0 && ts - lastSoftRefreshAt < SOFT_REFRESH_COOLDOWN_MS) return false;
      const nodeCount = document.getElementsByTagName("*").length;
      if (nodeCount < softRefreshMaxNodes) return false;
      if (ts - lastDomActivityAt < SOFT_REFRESH_IDLE_MS) return false;
      if (!isGeminiUrl(location.href)) return false;
      softRefreshPending = true;
      lastSoftRefreshAt = ts;
      try {
        sessionStorage.setItem("ag_soft_refresh_at", String(ts));
      } catch (e) {}
      try {
        console.debug("[ag-advisor] dom soft refresh", {
          advisor_session_id: advisorSessionId || null,
          node_count: nodeCount,
        });
      } catch (e) {}
      setTimeout(() => {
        try {
          location.reload();
        } catch (e) {}
      }, 80);
      return true;
    } catch (e) {
      return false;
    }
  }

  // -------------------------------------------------------------------------
  // Boot observers
  // -------------------------------------------------------------------------

  try {
    installManualSendListeners();
    const observer = new MutationObserver((mutations) => {
      try {
        let externalMutation = false;
        for (const mutation of mutations || []) {
          const target = mutation && mutation.target;
          let inAdvisorUi = false;
          try {
            const el = target && target.nodeType === 1 ? target : (target && target.parentElement) || null;
            inAdvisorUi = Boolean(el && el.closest && el.closest("#ag-advisor-root"));
          } catch (e) {}
          if (!inAdvisorUi) {
            externalMutation = true;
            break;
          }
        }
        // R9: our own overlay updates must not keep resetting the idle timer.
        if (externalMutation) {
          lastDomActivityAt = Date.now();
          scheduleScan();
        }
      } catch (e) {
        lastDomActivityAt = Date.now();
        scheduleScan();
      }
    });
    if (document.documentElement) {
      observer.observe(document.documentElement, {
        childList: true,
        subtree: true,
        characterData: true,
      });
    }
    let lastIdleScanAt = 0;
    setInterval(() => {
      try {
        if (!tracking && !pendingSend) {
          const now = Date.now();
          if (now - lastIdleScanAt < 2000) return;
          lastIdleScanAt = now;
        }
        scan();
      } catch (e) {}
    }, 420);
    setInterval(() => {
      try {
        scanPermissionPrompt();
      } catch (e) {}
    }, 700);
    setInterval(() => {
      try {
        reportUiState(false);
      } catch (e) {}
    }, 2500);
    setInterval(() => {
      try {
        monitorDomBloatAndSoftRefresh();
      } catch (e) {}
    }, 30000);
    window.addEventListener("popstate", () => {
      reportChatUrl(false);
      lastUiReportKey = "";
      try {
        reportUiState(true);
        scanPermissionPrompt();
      } catch (e) {}
      scheduleScan();
    });
    window.addEventListener("hashchange", () => {
      reportChatUrl(false);
      lastUiReportKey = "";
      try {
        reportUiState(true);
        scanPermissionPrompt();
      } catch (e) {}
      scheduleScan();
    });
  } catch (e) {}

  setTimeout(() => {
    try {
      sendRuntime({ type: "bridge_request_session" }).then((resp) => {
        if (resp && resp.ok && resp.advisor_session_id && !advisorSessionId) {
          const expectedUrl = expectedChatUrlFrom(resp);
          if (!expectedUrl || matchesExpectedChatUrl(expectedUrl, location.href)) {
            const sid = cleanSession(resp.advisor_session_id);
            if (sid) advisorSessionId = sid;
          }
        }
        const latest = getLatestAssistantElement();
        baselineInitialized = true;
        seenAssistantKey = latest ? elementKey(latest) : null;
        scan();
        try {
          reportUiState(true);
          scanPermissionPrompt();
        } catch (e) {}
      });
    } catch (e) {}
  }, 500);

  // -------------------------------------------------------------------------
  // Shell module (PWA shell toolbar / skin / quick prompts / pending / nav guard)
  // -------------------------------------------------------------------------
  var SHELL_QUICK_PROMPTS = {
    review_changes: "/ag-advisor @antigravity-gemini-advisor-remote 审改动：请审查当前 Antigravity 会话的未提交改动（git diff），列出风险与建议",
    review_plan: "/ag-advisor @antigravity-gemini-advisor-remote 审方案：请评审当前 Antigravity 会话中的方案与取舍，指出遗漏与更优替代",
    freeze: "/ag-advisor @antigravity-gemini-advisor-remote 封存：请将当前会话状态封存为快照并等待下一步指令",
    resume: "/ag-advisor @antigravity-gemini-advisor-remote 接续：请接续上一个 Antigravity 交接会话，等待我的下一条指令",
  };
  var SHELL_TOOLBAR_CSS = `
    :host{position:fixed;inset:0;pointer-events:none;z-index:950;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-size:12px;line-height:1.4}
    .ag-bar{position:fixed;top:0;left:0;right:0;height:28px;display:flex;align-items:center;gap:6px;padding:0 8px;background:#111827;color:#e5e7eb;border-bottom:1px solid rgba(148,163,184,.35);box-sizing:border-box;pointer-events:auto}
    .ag-dot{flex:0 0 auto;width:8px;height:8px;border-radius:50%;background:#22c55e}
    .ag-dot[data-state="idle"]{background:#6b7280}
    .ag-dot[data-state="ready"]{background:#22c55e}
    .ag-dot[data-state="pending"]{background:#f59e0b}
    .ag-dot[data-state="busy"]{background:#3b82f6}
    .ag-dot[data-state="warn"]{background:#ef4444}
    .ag-dot[data-state="offline"]{background:#6b7280}
    .ag-lights{display:inline-flex;align-items:center;gap:3px;flex:0 0 auto}
    .ag-light{width:6px;height:6px;border-radius:50%;display:inline-block;background:#484f58}
    .ag-light[data-role="daemon"][data-state="ok"]{background:#3fb950}
    .ag-light[data-role="daemon"][data-state="reconnecting"]{background:#d29922}
    .ag-light[data-role="daemon"][data-state="offline"]{background:#f85149}
    .ag-light[data-role="tunnel"][data-state="running"]{background:#3fb950}
    .ag-light[data-role="tunnel"][data-state="disabled"]{background:#8b949e}
    .ag-light[data-role="tunnel"][data-state="error"]{background:#f85149}
    .ag-light[data-role="approval"][data-state="idle"]{background:#484f58}
    .ag-light[data-role="approval"][data-state="pending"]{background:#d29922;animation:agPulse 1s ease-in-out infinite}
    .ag-light[data-role="approval"][data-state="paused"]{background:#f0883e}
    .ag-light[data-role="approval"]{cursor:pointer}
    @keyframes agPulse{0%,100%{opacity:1}50%{opacity:.35}}
    .ag-macro-select{flex:0 0 auto;max-width:120px;border:1px solid rgba(148,163,184,.45);background:#1f2937;color:#e5e7eb;border-radius:4px;padding:1px 4px;font-size:11px;line-height:1.3;cursor:pointer}
    .ag-session{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#93c5fd;font-weight:600}
    .ag-btn{flex:0 0 auto;border:1px solid rgba(148,163,184,.45);background:#1f2937;color:#e5e7eb;border-radius:4px;padding:2px 8px;font-size:12px;line-height:1.3;cursor:pointer;white-space:nowrap}
    .ag-btn:hover{background:#374151}
    .ag-btn.ag-active{background:#1d4ed8;border-color:#93c5fd;color:#fff}
    .ag-menu{position:fixed;top:30px;right:8px;min-width:190px;max-width:calc(100vw - 16px);z-index:980;background:#111827;color:#e5e7eb;border:1px solid rgba(148,163,184,.45);border-radius:6px;padding:4px;display:flex;flex-direction:column;gap:2px;pointer-events:auto;box-shadow:0 8px 24px rgba(0,0,0,.45);max-height:calc(100vh - 40px);overflow-y:auto;box-sizing:border-box}
    .ag-menu-label{flex:0 0 auto;padding:2px 8px;font-size:11px;color:#9ca3af}
    .ag-menu-item{flex:0 0 auto;text-align:left;border:0;background:transparent;color:#e5e7eb;border-radius:4px;padding:4px 8px;font-size:12px;cursor:pointer;white-space:nowrap}
    .ag-menu-item:hover{background:#374151}
    .ag-menu-item.ag-active{background:#1d4ed8;color:#fff}
    .ag-menu-sep{flex:0 0 auto;height:1px;background:rgba(148,163,184,.3);margin:2px 0}
    .ag-notice-slot{position:fixed;top:28px;left:8px;right:8px;pointer-events:auto;height:auto;display:flex;flex-wrap:wrap;align-items:center;gap:4px 6px;padding:4px 8px;background:#78350f;color:#fde68a;border:1px solid rgba(148,163,184,.35);border-radius:0 0 6px 6px;box-sizing:border-box}
    .ag-notice-text{min-width:0;max-width:100%;overflow-wrap:anywhere}
    .ag-card-dock{position:fixed;left:10px;right:10px;bottom:104px;z-index:980;max-height:220px;overflow-y:auto;pointer-events:auto;display:flex;flex-direction:column;gap:6px}
    .ag-card{background:rgba(17,24,39,.92);color:#e5e7eb;border:1px solid rgba(148,163,184,.45);border-radius:6px;padding:6px 8px;display:flex;flex-direction:column;gap:4px;pointer-events:auto;box-sizing:border-box}
    .ag-card-warning{color:#f87171;font-size:11px;font-weight:600;line-height:1.35}
    .ag-card-title{font-size:12px;font-weight:600;color:#f3f4f6;overflow-wrap:anywhere}
    .ag-card-preview{font-size:11px;color:#cbd5e1;white-space:pre-wrap;overflow-wrap:anywhere;max-height:96px;overflow-y:auto;background:rgba(0,0,0,.28);border:1px solid rgba(148,163,184,.25);border-radius:4px;padding:3px 5px;box-sizing:border-box}
    .ag-card-actions{display:flex;flex-wrap:wrap;gap:4px}
    .ag-btn-primary{flex:0 0 auto;border:1px solid #93c5fd;background:#1d4ed8;color:#fff;border-radius:4px;padding:2px 8px;font-size:12px;line-height:1.3;cursor:pointer;white-space:nowrap}
    .ag-btn-primary:hover{background:#2563eb}
    .ag-btn-primary:disabled{opacity:.55;cursor:default}
    .ag-btn-secondary{flex:0 0 auto;border:1px solid rgba(148,163,184,.45);background:#1f2937;color:#cbd5e1;border-radius:4px;padding:2px 8px;font-size:12px;line-height:1.3;cursor:pointer;white-space:nowrap}
    .ag-btn-secondary:hover{background:#374151}
    .ag-btn-secondary:disabled{opacity:.55;cursor:default}
    .ag-card-grants{display:flex;flex-wrap:wrap;align-items:center;gap:4px}
    .ag-grant-pill{display:inline-flex;align-items:center;gap:4px;max-width:100%;background:rgba(17,24,39,.92);color:#cbd5e1;border:1px solid rgba(148,163,184,.4);border-radius:999px;padding:1px 6px;font-size:11px;line-height:1.4;pointer-events:auto;box-sizing:border-box}
    .ag-grant-pill > span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .ag-grant-pill button{flex:0 0 auto;border:1px solid rgba(148,163,184,.45);background:#1f2937;color:#e5e7eb;border-radius:999px;padding:0 6px;font-size:11px;line-height:1.4;cursor:pointer;white-space:nowrap}
    .ag-grant-pill button:hover{background:#374151}
    /* R5 v2 gray-white frosted glass toolbar / menu / status lamps */
    :host([data-theme="v2"]){color-scheme:light}
    :host([data-theme="v2"]) .ag-bar{height:34px;padding:0 10px;gap:8px;background:var(--ag-surface-1,rgba(244,246,250,.86));color:var(--ag-text-primary,#172033);border-bottom:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25));-webkit-backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25));box-shadow:0 2px 10px rgba(15,23,42,.08)}
    :host([data-theme="v2"]) .ag-session{color:var(--ag-accent-text,#1d4ed8);font-family:var(--ag-font-sans,system-ui,sans-serif);font-size:var(--ag-type-sm,11px);font-weight:600}
    :host([data-theme="v2"]) .ag-dot{width:9px;height:9px;border:1px solid var(--ag-border-color,rgba(15,23,42,.12));background:var(--ag-status-idle,#94a3b8);box-shadow:0 0 0 2px rgba(255,255,255,.72)}
    :host([data-theme="v2"]) .ag-dot[data-state="idle"]{background:var(--ag-status-idle,#94a3b8)}
    :host([data-theme="v2"]) .ag-dot[data-state="ready"]{background:var(--ag-status-ok,#15803d)}
    :host([data-theme="v2"]) .ag-dot[data-state="pending"]{background:var(--ag-status-pending,#0284c7)}
    :host([data-theme="v2"]) .ag-dot[data-state="busy"]{background:var(--ag-status-reading,#2563eb)}
    :host([data-theme="v2"]) .ag-dot[data-state="warn"]{background:var(--ag-status-danger,#dc2626)}
    :host([data-theme="v2"]) .ag-dot[data-state="offline"]{background:var(--ag-status-offline,#dc2626)}
    :host([data-theme="v2"]) .ag-lights{gap:5px;padding:2px 6px;border-radius:var(--ag-radius-pill,999px);background:var(--ag-surface-3,rgba(233,237,243,.78));border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12))}
    :host([data-theme="v2"]) .ag-light{width:7px;height:7px;border:1px solid rgba(255,255,255,.8);background:var(--ag-status-idle,#94a3b8)}
    :host([data-theme="v2"]) .ag-light[data-role="daemon"][data-state="ok"]{background:var(--ag-status-ok,#15803d)}
    :host([data-theme="v2"]) .ag-light[data-role="daemon"][data-state="reconnecting"]{background:var(--ag-status-warn,#b45309)}
    :host([data-theme="v2"]) .ag-light[data-role="daemon"][data-state="offline"]{background:var(--ag-status-offline,#dc2626)}
    :host([data-theme="v2"]) .ag-light[data-role="tunnel"][data-state="running"]{background:var(--ag-status-ok,#15803d)}
    :host([data-theme="v2"]) .ag-light[data-role="tunnel"][data-state="disabled"]{background:var(--ag-status-idle,#94a3b8)}
    :host([data-theme="v2"]) .ag-light[data-role="tunnel"][data-state="error"]{background:var(--ag-status-danger,#dc2626)}
    :host([data-theme="v2"]) .ag-light[data-role="approval"][data-state="idle"]{background:var(--ag-status-idle,#94a3b8)}
    :host([data-theme="v2"]) .ag-light[data-role="approval"][data-state="pending"]{background:var(--ag-status-blocked,#d97706)}
    :host([data-theme="v2"]) .ag-light[data-role="approval"][data-state="paused"]{background:var(--ag-status-warn,#b45309)}
    :host([data-theme="v2"]) .ag-macro-select,:host([data-theme="v2"]) .ag-btn{border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));background:var(--ag-surface-2,rgba(252,253,255,.88));color:var(--ag-text-primary,#172033);border-radius:var(--ag-radius-control,8px);font-size:var(--ag-type-sm,11px);line-height:1.35}
    :host([data-theme="v2"]) .ag-btn:hover{background:var(--ag-surface-hover,rgba(255,255,255,.94))}
    :host([data-theme="v2"]) .ag-btn.ag-active{background:var(--ag-accent-soft,rgba(59,108,246,.12));border-color:rgba(59,108,246,.36);color:var(--ag-accent-text,#1d4ed8)}
    :host([data-theme="v2"]) .ag-menu{top:36px;right:10px;min-width:200px;padding:6px;background:var(--ag-surface-2,rgba(252,253,255,.92));color:var(--ag-text-primary,#172033);border:var(--ag-border-hairline-strong,1px solid rgba(15,23,42,.22));border-radius:var(--ag-radius-menu,12px);box-shadow:var(--ag-shadow-menu,0 12px 32px rgba(15,23,42,.18));backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25));-webkit-backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25))}
    :host([data-theme="v2"]) .ag-menu-label{color:var(--ag-text-muted,#6b7280);font-size:var(--ag-type-xs,10px)}
    :host([data-theme="v2"]) .ag-menu-item{color:var(--ag-text-primary,#172033);border-radius:var(--ag-radius-control,8px);padding:5px 8px}
    :host([data-theme="v2"]) .ag-menu-item:hover{background:var(--ag-surface-3,rgba(233,237,243,.78))}
    :host([data-theme="v2"]) .ag-menu-item.ag-active{background:var(--ag-accent-soft,rgba(59,108,246,.12));color:var(--ag-accent-text,#1d4ed8)}
    :host([data-theme="v2"]) .ag-menu-sep{background:var(--ag-border-color,rgba(15,23,42,.12))}
    :host([data-theme="v2"]) .ag-notice-slot{top:34px;border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));border-top:0;background:rgba(254,243,199,.90);color:#78350f;border-radius:0 0 var(--ag-radius-card,12px) var(--ag-radius-card,12px)}
    :host([data-theme="v2"]) .ag-card{background:var(--ag-surface-2,rgba(252,253,255,.90));color:var(--ag-text-primary,#172033);border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));border-radius:var(--ag-radius-card,12px);box-shadow:var(--ag-shadow-card,0 2px 10px rgba(15,23,42,.07));backdrop-filter:var(--ag-glass-filter-sm,blur(12px) saturate(1.2));-webkit-backdrop-filter:var(--ag-glass-filter-sm,blur(12px) saturate(1.2))}
    :host([data-theme="v2"]) .ag-card-title{color:var(--ag-text-primary,#172033);font-size:var(--ag-type-md,12.5px)}
    :host([data-theme="v2"]) .ag-card-warning{color:var(--ag-status-danger,#dc2626)}
    :host([data-theme="v2"]) .ag-card-preview{background:var(--ag-surface-3-solid,#e9edf3);color:var(--ag-text-secondary,#4b5568);border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));border-radius:var(--ag-radius-control,8px)}
    :host([data-theme="v2"]) .ag-btn-primary{background:var(--ag-accent,#3b6cf6);border-color:rgba(59,108,246,.42);border-radius:var(--ag-radius-control,8px);color:#fff}
    :host([data-theme="v2"]) .ag-btn-primary:hover{background:var(--ag-accent-hover,#2958dc)}
    :host([data-theme="v2"]) .ag-btn-secondary,:host([data-theme="v2"]) .ag-grant-pill button{border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12));background:var(--ag-surface-2,rgba(252,253,255,.88));color:var(--ag-text-primary,#172033);border-radius:var(--ag-radius-control,8px)}
    :host([data-theme="v2"]) .ag-grant-pill{background:var(--ag-surface-2,rgba(252,253,255,.88));color:var(--ag-text-primary,#172033);border:var(--ag-border-hairline,1px solid rgba(15,23,42,.12))}
    :host([data-theme="v2"][data-glass="on"]) .ag-bar,:host([data-theme="v2"][data-glass="on"]) .ag-menu,:host([data-theme="v2"][data-glass="on"]) .ag-card{backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25));-webkit-backdrop-filter:var(--ag-glass-filter,blur(18px) saturate(1.25))}
    :host([data-theme="v2"][data-glass="off"]) .ag-bar,:host([data-theme="v2"][data-glass="off"]) .ag-menu,:host([data-theme="v2"][data-glass="off"]) .ag-card{backdrop-filter:none;-webkit-backdrop-filter:none;background:var(--ag-surface-1-solid,#f4f6fa)}
    :host([data-theme="v2"][data-glass="off"]) .ag-menu,:host([data-theme="v2"][data-glass="off"]) .ag-card{background:var(--ag-surface-2-solid,#fcfdff)}
    :host([data-theme="v2"]) .ag-btn,:host([data-theme="v2"]) .ag-menu-item,:host([data-theme="v2"]) .ag-light{transition-property:transform,opacity;transition-duration:var(--ag-motion-base,140ms);transition-timing-function:var(--ag-motion-ease,ease)}
    @media (prefers-reduced-motion:reduce){:host([data-theme="v2"]) *,:host([data-theme="v2"]) *::before,:host([data-theme="v2"]) *::after{animation:none!important;transition:none!important}}
  `;
  var shellState = null;
  var shellControlled = false;
  var shellSkin = "dark";
  var shellGlass = "on";
  var shellImeComposing = false;
  var shellPendingPrompt = null;
  var shellMismatchDismissedFor = "";
  var shellToolbarHost = null;
  var shellToolbarShadow = null;
  var shellNoticeText = "";
  var shellPatchHintText = "";
  var shellPatchHintKey = "";
  var shellPatchHintDismissed = false;
  var shellNoticeTimer = null;
  var shellLastUrl = "";
  var shellSendingPending = false;
  var shellDraftReason = "";
  var shellMenuOpen = false;
  var shellAutoMinimal = false;
  var shellSelfCheckTimer = null;
  var shellSelfCheckFails = 0;
  var shellEditorSeen = false;
  var shellSelfCheckPolls = 0;
  var shellResizeBound = false;
  var shellThemeMetaOriginal = "";
  var shellThemeMetaHad = false;
  var shellThemeMetaCaptured = false;
  var shellLastSentTheme = "";
  var shellActionsSync = { open_actions: [], data_grants: [] };
  var shellCardBottom = 104;
  var shellInputResizeObserver = null;
  var shellInputResizeTarget = null;
  var shellResizeThrottleTimer = null;
  var shellHandoffBusy = false;
  var shellCardPendingIds = {};
  var shellPromptMacros = [];
  var shellInactiveTranslucent = true;
  var shellStatusLights = null;

  function shellActive() {
    try {
      if (shellControlled !== true) return false;
      if (!shellState || shellState.mode !== "pwa_shell") return false;
      const mode = pwaDisplayMode();
      return !!(mode && mode.is_pwa === true);
    } catch (e) {
      return false;
    }
  }

  function shellResolveGlass() {
    try {
      if (typeof window !== "undefined" && window.matchMedia && window.matchMedia("(prefers-reduced-transparency: reduce)").matches) {
        return "off";
      }
      const stored = window.localStorage ? window.localStorage.getItem("ag-advisor-glass-v2") : null;
      if (stored === "on" || stored === "off") return stored;
    } catch (e) {}
    return "on";
  }

  function shellSyncThemeColor(active) {
    try {
      if (!shellThemeMetaCaptured) {
        shellThemeMetaCaptured = true;
        const existing = document.querySelector('meta[name="theme-color"]');
        shellThemeMetaHad = !!existing;
        shellThemeMetaOriginal = existing ? existing.getAttribute("content") || "" : "";
      }
      let meta = document.querySelector('meta[name="theme-color"]');
      const useSkin = !!active && shellActive() && (shellSkin === "dark" || shellSkin === "light");
      if (useSkin) {
        if (!meta) {
          meta = document.createElement("meta");
          meta.setAttribute("name", "theme-color");
          (document.head || document.documentElement).appendChild(meta);
        }
        meta.setAttribute("content", shellSkin === "dark" ? "#12151c" : "#ffffff");
      } else if (meta) {
        if (shellThemeMetaHad) {
          meta.setAttribute("content", shellThemeMetaOriginal);
        } else if (meta.parentNode) {
          meta.parentNode.removeChild(meta);
        }
      }
    } catch (e) {}
  }

  function shellSyncThemeToDaemon(active) {
    try {
      if (!active || !shellActive()) {
        shellLastSentTheme = "";
        return;
      }
      const theme = shellSkin === "dark" || shellSkin === "light" ? shellSkin : "auto";
      if (shellLastSentTheme === theme) return;
      shellLastSentTheme = theme;
      sendShellCmd("set_shell_mode", { theme: theme });
    } catch (e) {}
  }

  function shellClearSelfCheckTimer() {
    if (shellSelfCheckTimer) {
      try {
        clearTimeout(shellSelfCheckTimer);
      } catch (e) {}
      shellSelfCheckTimer = null;
    }
  }

  function shellScheduleSelfCheck(delay) {
    try {
      if (!shellActive() || !shellState || !shellState.focus_css || shellAutoMinimal) {
        shellClearSelfCheckTimer();
        return;
      }
      shellClearSelfCheckTimer();
      shellSelfCheckTimer = setTimeout(() => {
        shellSelfCheckTimer = null;
        shellRunSelfCheck();
      }, typeof delay === "number" ? delay : 300);
    } catch (e) {}
  }

  function shellArmSelfCheck(delay) {
    try {
      shellSelfCheckPolls = 0;
      shellScheduleSelfCheck(typeof delay === "number" ? delay : 300);
    } catch (e) {}
  }

  function shellRunSelfCheck() {
    try {
      if (!shellActive() || !shellState || !shellState.focus_css || shellAutoMinimal) return;
      const editor = findInput();
      if (!editor) {
        if (!shellEditorSeen && shellSelfCheckPolls < 20) {
          shellSelfCheckPolls += 1;
          shellScheduleSelfCheck(500);
        }
        return;
      }
      if (editor.isConnected === false) return;
      shellSelfCheckPolls = 0;
      if (!shellEditorSeen) {
        shellEditorSeen = true;
        shellScheduleSelfCheck(300);
        return;
      }
      const rect = editor.getBoundingClientRect();
      const bad = !rect || rect.width < 120 || rect.height < 20;
      let covered = false;
      if (rect && !bad) {
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        if (hit) {
          if (hit.id === "ag-advisor-shell-host" || hit === shellToolbarHost) {
            covered = true;
          } else if (hit.closest && hit.closest("#ag-advisor-shell-host")) {
            covered = true;
          }
        }
      }
      if (bad || covered) {
        shellSelfCheckFails += 1;
        if (shellSelfCheckFails >= 2) {
          shellSelfCheckFails = 0;
          shellAutoMinimal = true;
          applyShellUi();
          return;
        }
        shellScheduleSelfCheck(500);
        return;
      }
      shellSelfCheckFails = 0;
    } catch (e) {}
  }

  function shellBindResize() {
    try {
      if (shellResizeBound) return;
      shellResizeBound = true;
      window.addEventListener("resize", () => {
        try {
          if (shellActive() && shellState && shellState.focus_css && !shellAutoMinimal) shellArmSelfCheck(300);
        } catch (e) {}
      });
    } catch (e) {}
  }

  function shellNavMismatch() {
    try {
      if (!shellState || !shellState.bound_chat_url) return false;
      // P2b: use the UMD binding-state module when available; keep the inline
      // chat-id comparison below as the fallback with identical behavior.
      const AGBindingState = globalThis.AGBindingState;
      if (AGBindingState && typeof AGBindingState.BindingStateMachine === "function") {
        const sm = new AGBindingState.BindingStateMachine({
          boundUrl: shellState.bound_chat_url,
        });
        const st = sm.evaluate(location.href, shellState.bound_chat_url);
        if (st === "drifted" || st === "ignored_for_url") return true;
        if (st === "bound" || st === "inactive") return false;
      }
      const curId = extractChatId(location.href);
      const boundId = extractChatId(shellState.bound_chat_url);
      return !!(curId && boundId && curId !== boundId);
    } catch (e) {
      return false;
    }
  }

  function shellRefreshActionsSync() {
    try {
      if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.sendMessage) return;
      chrome.runtime.sendMessage({ type: "AG_ADVISOR_GET_ACTIONS_SYNC" }, (resp) => {
        try {
          void chrome.runtime.lastError;
        } catch (e) {}
        try {
          if (resp && resp.ok === true) {
            shellActionsSync.open_actions = Array.isArray(resp.open_actions) ? resp.open_actions : [];
            shellActionsSync.data_grants = Array.isArray(resp.data_grants) ? resp.data_grants : [];
            if (shellActive()) applyShellUi();
          }
        } catch (e) {}
      });
    } catch (e) {}
  }

  function shellCardDockTeardown() {
    try {
      if (shellResizeThrottleTimer) {
        clearTimeout(shellResizeThrottleTimer);
        shellResizeThrottleTimer = null;
      }
    } catch (e) {}
    try {
      if (shellInputResizeObserver) shellInputResizeObserver.disconnect();
    } catch (e) {}
    shellInputResizeObserver = null;
    shellInputResizeTarget = null;
  }

  function shellFindInputContainer() {
    try {
      return document.querySelector("input-container, .input-area-container, input-area, [data-test-id='input-area']");
    } catch (e) {
      return null;
    }
  }

  function shellComputeCardBottom() {
    try {
      const target = shellFindInputContainer();
      if (target && typeof target.getBoundingClientRect === "function") {
        const rect = target.getBoundingClientRect();
        if (rect && isFinite(rect.top)) {
          return Math.max(104, Math.round(window.innerHeight - rect.top + 10));
        }
      }
    } catch (e) {}
    return 104;
  }

  function shellScheduleCardBottom() {
    try {
      if (shellResizeThrottleTimer) return;
      shellResizeThrottleTimer = setTimeout(() => {
        shellResizeThrottleTimer = null;
        try {
          if (!shellActive()) return;
          const dock = shellToolbarShadow ? shellToolbarShadow.querySelector(".ag-card-dock") : null;
          if (!dock) return;
          shellCardBottom = shellComputeCardBottom();
          dock.style.bottom = shellCardBottom + "px";
        } catch (e) {}
      }, 100);
    } catch (e) {}
  }

  function shellEnsureInputResizeObserver() {
    try {
      const target = shellFindInputContainer();
      if (shellInputResizeObserver && shellInputResizeTarget === target) return;
      if (shellInputResizeObserver) {
        try {
          shellInputResizeObserver.disconnect();
        } catch (e) {}
        shellInputResizeObserver = null;
        shellInputResizeTarget = null;
      }
      if (!target || typeof ResizeObserver === "undefined") return;
      shellInputResizeTarget = target;
      shellInputResizeObserver = new ResizeObserver(() => {
        try {
          if (!shellActive()) return;
          shellScheduleCardBottom();
        } catch (e) {}
      });
      shellInputResizeObserver.observe(target);
    } catch (e) {}
  }

  function shellExtractLatestReplyMarkdown() {
    try {
      const selectors = ["model-response", "message-content", ".model-response-text", ".response-content"];
      let container = null;
      for (const sel of selectors) {
        let nodes = [];
        try {
          nodes = Array.from(document.querySelectorAll(sel));
        } catch (e) {
          nodes = [];
        }
        for (let i = nodes.length - 1; i >= 0; i--) {
          const node = nodes[i];
          if (!node) continue;
          let rect = null;
          try {
            rect = node.getBoundingClientRect();
          } catch (e) {}
          const style = window.getComputedStyle ? window.getComputedStyle(node) : null;
          if (style && (style.display === "none" || style.visibility === "hidden")) continue;
          if (rect && (rect.width <= 0 || rect.height <= 0)) continue;
          if (!(node.textContent || "").trim()) continue;
          container = node;
          break;
        }
        if (container) break;
      }
      if (!container) return "";
      const blocks = [];
      const walk = (el) => {
        if (!el || el.nodeType !== 1) return;
        const tag = (el.tagName || "").toLowerCase();
        if (tag === "pre") {
          const txt = (el.textContent || "").replace(/^\n+|\n+$/g, "");
          if (txt.trim()) blocks.push("```\n" + txt + "\n```");
          return;
        }
        if (/^h[1-6]$/.test(tag)) {
          const txt = (el.textContent || "").trim();
          if (txt) blocks.push("#".repeat(Number(tag[1])) + " " + txt);
          return;
        }
        if (tag === "li") {
          const txt = (el.textContent || "").trim();
          if (txt) blocks.push("- " + txt);
          return;
        }
        if (tag === "p") {
          const txt = (el.innerText || el.textContent || "").trim();
          if (txt) blocks.push(txt);
          return;
        }
        let hasBlock = false;
        try {
          hasBlock = !!el.querySelector("pre, h1, h2, h3, h4, h5, h6, li, p");
        } catch (e) {}
        if (hasBlock) {
          for (const child of Array.from(el.children || [])) walk(child);
          return;
        }
        const txt = (el.innerText || el.textContent || "").trim();
        if (txt) blocks.push(txt);
      };
      const topChildren = Array.from(container.children || []);
      if (topChildren.length) {
        for (const child of topChildren) walk(child);
      } else {
        walk(container);
      }
      const md = blocks.join("\n\n").trim();
      if (md) return md;
      return (container.innerText || container.textContent || "").trim();
    } catch (e) {
      return "";
    }
  }

  function shellDetectStreaming() {
    try {
      if (typeof isGenerating === "function" && isGenerating()) return true;
    } catch (e) {}
    try {
      if (typeof findStopControl === "function" && findStopControl()) return true;
    } catch (e) {}
    return false;
  }

  function shellBuildPreviewText(text) {
    try {
      const lines = String(text || "")
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter((line) => line.length > 0)
        .slice(0, 5);
      return lines.join("\n").slice(0, 500);
    } catch (e) {
      return "";
    }
  }

  function shellRenderToolbar() {
    try {
      const shadow = shellToolbarShadow;
      if (!shadow) return;
      while (shadow.firstChild) shadow.removeChild(shadow.firstChild);
      const styleEl = document.createElement("style");
      styleEl.textContent = SHELL_TOOLBAR_CSS;
      shadow.appendChild(styleEl);
      const mismatch = shellNavMismatch() && shellMismatchDismissedFor !== location.href;
      const bar = document.createElement("div");
      bar.className = "ag-bar";
      const lights = document.createElement("span");
      lights.className = "ag-lights";
      const mkLight = (role, state, title) => {
        const l = document.createElement("span");
        l.className = "ag-light";
        l.dataset.role = role;
        l.dataset.state = state;
        l.title = title;
        return l;
      };
      const sl = shellStatusLights && typeof shellStatusLights === "object" ? shellStatusLights : {};
      let daemonState = sl.daemon || "ok";
      if (daemonState !== "ok" && daemonState !== "reconnecting" && daemonState !== "offline") daemonState = "ok";
      if (!shellState) daemonState = "offline";
      else if (shellState.bridge_connected === false && daemonState === "ok") daemonState = "reconnecting";
      let tunnelState = sl.tunnel || "disabled";
      if (tunnelState === "on" || tunnelState === "active") tunnelState = "running";
      if (tunnelState !== "running" && tunnelState !== "disabled" && tunnelState !== "error") tunnelState = "disabled";
      let approvalState = sl.approval || "idle";
      if (approvalState !== "idle" && approvalState !== "pending" && approvalState !== "paused") approvalState = "idle";
      const openActionCount = shellActionsSync && Array.isArray(shellActionsSync.open_actions) ? shellActionsSync.open_actions.length : 0;
      const hasApprovals = !!(sl.has_open_actions) || openActionCount > 0 || (typeof sl.approval_count === "number" && sl.approval_count > 0);
      if (approvalState === "idle" && hasApprovals) approvalState = "pending";
      lights.appendChild(mkLight("daemon", daemonState, "Daemon: " + daemonState));
      lights.appendChild(mkLight("tunnel", tunnelState, "Tunnel: " + tunnelState));
      const approvalLight = mkLight("approval", approvalState, "审批: " + approvalState + (hasApprovals ? " (" + openActionCount + ")" : ""));
      approvalLight.addEventListener("click", (ev) => {
        try { ev.preventDefault(); ev.stopPropagation(); } catch (e) {}
        if (hasApprovals) shellFocusApprovalCard();
      });
      lights.appendChild(approvalLight);
      bar.appendChild(lights);
      const sessionEl = document.createElement("span");
      sessionEl.className = "ag-session";
      const sid = typeof advisorSessionId === "string" ? advisorSessionId : "";
      sessionEl.textContent = "AG: " + (sid ? sid.slice(0, 12) : "未绑定");
      bar.appendChild(sessionEl);
      if (shellPromptMacros.length) {
        const macroSelect = document.createElement("select");
        macroSelect.className = "ag-macro-select";
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "快捷口令";
        macroSelect.appendChild(placeholder);
        shellPromptMacros.forEach((macro, idx) => {
          const opt = document.createElement("option");
          opt.value = String(idx);
          opt.textContent = String((macro && (macro.label || macro.name || macro.title)) || ("口令 " + (idx + 1)));
          macroSelect.appendChild(opt);
        });
        macroSelect.addEventListener("change", () => {
          const v = macroSelect.value;
          macroSelect.value = "";
          if (v === "") return;
          const macro = shellPromptMacros[Number(v)];
          if (macro) shellRunMacro(macro);
        });
        bar.appendChild(macroSelect);
      }
      const addBarBtn = (label, action, opts) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ag-btn" + (opts && opts.className ? " " + opts.className : "");
        if (opts && opts.ariaLabel) btn.setAttribute("aria-label", opts.ariaLabel);
        if (opts && opts.title) btn.title = opts.title;
        if (opts && opts.active) btn.classList.add("ag-active");
        if (action) btn.dataset.shellAction = action;
        btn.textContent = label;
        btn.addEventListener("click", (ev) => {
          try {
            ev.preventDefault();
            ev.stopPropagation();
          } catch (e) {}
          if (opts && typeof opts.onClick === "function") {
            opts.onClick(ev);
            return;
          }
          shellMenuOpen = false;
          shellHandleAction(action);
          if (shellActive()) applyShellUi();
        });
        bar.appendChild(btn);
        return btn;
      };
      addBarBtn("📌", "pin", {
        className: "ag-pin",
        title: "置顶/锁定",
        active: !!(shellState && shellState.pinned),
        onClick: () => {
          if (!shellState) return;
          const nextPinned = !shellState.pinned;
          const nextTopmost = nextPinned ? true : shellState.topmost;
          shellState = Object.assign({}, shellState, { pinned: nextPinned, topmost: nextTopmost });
          shellMenuOpen = false;
          applyShellUi();
          sendShellCmd("set_shell_mode", { pinned: nextPinned, topmost: nextTopmost });
        },
      });
      addBarBtn("📎", "", {
        title: "附加工作区改动 (diff)",
        ariaLabel: "附加工作区改动",
        onClick: () => { shellInsertDiff(); },
      });
      addBarBtn(shellInactiveTranslucent ? "◐" : "◑", "", {
        title: "失焦半透明：" + (shellInactiveTranslucent ? "开" : "关"),
        active: !!shellInactiveTranslucent,
        onClick: () => {
          const next = !shellInactiveTranslucent;
          shellInactiveTranslucent = next;
          applyShellUi();
          sendShellCmd("shell_set_opacity", { enabled: next, inactive_translucent: next });
        },
      });
      addBarBtn("交付 AG", "phase2b_handoff", {});
      addBarBtn("⋯", "", {
        ariaLabel: "更多操作",
        title: "更多操作",
        active: !!shellMenuOpen,
        onClick: () => {
          shellMenuOpen = !shellMenuOpen;
          if (shellActive()) applyShellUi();
        },
      });
      shadow.appendChild(bar);
      if (shellMenuOpen) {
        const menu = document.createElement("div");
        menu.className = "ag-menu";
        const addMenuLabel = (text) => {
          const el = document.createElement("div");
          el.className = "ag-menu-label";
          el.textContent = text;
          menu.appendChild(el);
        };
        const addSep = () => {
          const el = document.createElement("div");
          el.className = "ag-menu-sep";
          menu.appendChild(el);
        };
        const addItem = (label, action, active) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "ag-menu-item" + (active ? " ag-active" : "");
          btn.dataset.shellAction = action;
          btn.textContent = label;
          btn.addEventListener("click", (ev) => {
            try {
              ev.preventDefault();
              ev.stopPropagation();
            } catch (e) {}
            shellMenuOpen = false;
            shellHandleAction(action);
            if (shellActive()) applyShellUi();
          });
          menu.appendChild(btn);
        };
        addMenuLabel("快捷口令");
        addItem("审改动", "review_changes");
        addItem("审方案", "review_plan");
        addItem("封存", "freeze");
        addItem("接续", "resume");
        addSep();
        addMenuLabel("外观");
        addItem((shellSkin === "dark" ? "● " : "") + "深色", "skin_dark", shellSkin === "dark");
        addItem((shellSkin === "light" ? "● " : "") + "浅色", "skin_light", shellSkin === "light");
        addItem((shellSkin === "none" ? "● " : "") + "无", "skin_none", shellSkin === "none");
        addItem("毛玻璃：" + (shellGlass === "on" ? "开" : "关"), "toggle_glass", shellGlass === "on");
        addItem("专注/完整", "toggle_focus", !!(shellState && shellState.focus_css));
        addSep();
        addMenuLabel("窗口");
        addItem("悬浮旁/右侧抽屉", "drawer", !!(shellState && shellState.dock_mode === "dock_right"));
        addItem("置顶", "topmost", !!(shellState && shellState.topmost));
        addItem("转AG", "focus_ag");
        addItem("回绑定", "rebind");
        addItem("忽略偏离", "dismiss_mismatch");
        shadow.appendChild(menu);
      }
      const slot = document.createElement("div");
      slot.className = "ag-notice-slot";
      const noticeEntries = [];
      let pendingText = "";
      if (shellPendingPrompt) {
        pendingText = "有 AG 消息待发送" + (shellDraftReason ? "（" + shellDraftReason + "）" : "");
        noticeEntries.push({
          text: pendingText,
          actions: [["发送待处理", "send_pending"], ["丢弃", "discard_pending"]],
        });
      }
      if (mismatch) {
        noticeEntries.push({
          text: "已偏离绑定对话",
          actions: [["回绑定", "rebind"], ["忽略", "dismiss_mismatch"]],
        });
      }
      if (shellAutoMinimal && shellState && shellState.focus_css && shellActive()) {
        noticeEntries.push({
          text: "已自动切换为精简模式以保障输入",
          actions: [["重试完整皮肤", "retry_focused_skin"]],
        });
      }
      if (shellNoticeText && shellNoticeText !== pendingText) {
        noticeEntries.push({ text: shellNoticeText, actions: [] });
      }
      if (shellPatchHintText && !shellPatchHintDismissed) {
        noticeEntries.push({
          text: shellPatchHintText,
          actions: [["知道了", "dismiss_patch_hint"]],
        });
      }
      if (!noticeEntries.length) {
        slot.style.display = "none";
      } else {
        slot.style.display = "flex";
        for (const entry of noticeEntries) {
          const txt = document.createElement("span");
          txt.className = "ag-notice-text";
          txt.textContent = entry.text;
          slot.appendChild(txt);
          for (const pair of entry.actions) {
            const b = document.createElement("button");
            b.type = "button";
            b.className = "ag-btn";
            b.dataset.shellAction = pair[1];
            b.textContent = pair[0];
            b.addEventListener("click", (ev) => {
              try {
                ev.preventDefault();
                ev.stopPropagation();
              } catch (e) {}
              shellMenuOpen = false;
              shellHandleAction(pair[1]);
              if (shellActive()) applyShellUi();
            });
            slot.appendChild(b);
          }
        }
      }
      shadow.appendChild(slot);
      const dock = document.createElement("div");
      dock.className = "ag-card-dock";
      const visibleCards = shellActive()
        ? (Array.isArray(shellActionsSync.open_actions) ? shellActionsSync.open_actions : []).filter(
            (card) => card && card.status === "open"
          )
        : [];
      const visibleGrants = shellActive() && Array.isArray(shellActionsSync.data_grants) ? shellActionsSync.data_grants : [];
      if (visibleCards.length || visibleGrants.length) {
        dock.style.display = "flex";
        shellCardBottom = shellComputeCardBottom();
        dock.style.bottom = shellCardBottom + "px";
        shellEnsureInputResizeObserver();
        for (const card of visibleCards) {
          const cardEl = document.createElement("div");
          cardEl.className = "ag-card";
          cardEl.dataset.kind = String(card.kind || "");
          const detail = card.detail && typeof card.detail === "object" ? card.detail : {};
          const isPlan = card.kind === "plan_handoff";
          const degraded = isPlan && (detail.is_streaming === true || detail.url_drifted === true);
          if (detail.is_streaming === true) {
            const warn = document.createElement("div");
            warn.className = "ag-card-warning";
            warn.textContent = "⚠ 回复仍在生成中";
            cardEl.appendChild(warn);
          }
          if (detail.url_drifted === true) {
            const warn = document.createElement("div");
            warn.className = "ag-card-warning";
            warn.textContent = "⚠ 当前对话与绑定会话不一致";
            cardEl.appendChild(warn);
          }
          const titleEl = document.createElement("div");
          titleEl.className = "ag-card-title";
          titleEl.textContent = String(card.title || (isPlan ? "交付 AG 确认" : "AG 待确认操作"));
          cardEl.appendChild(titleEl);
          const previewEl = document.createElement("div");
          previewEl.className = "ag-card-preview";
          if (isPlan) {
            const sourceRaw = detail.source ? String(detail.source) : "";
            let sourceLabel = detail.source_label ? String(detail.source_label) : "";
            if (!sourceLabel && sourceRaw === "selection") sourceLabel = "选中文本";
            if (!sourceLabel && sourceRaw === "latest_reply") sourceLabel = "最新回复";
            if (!sourceLabel && sourceRaw) sourceLabel = sourceRaw;
            const metaParts = [];
            metaParts.push(detail.workspace_label ? String(detail.workspace_label) : "未绑定工作区");
            metaParts.push((detail.char_count != null ? detail.char_count : 0) + " 字符");
            if (sourceLabel) metaParts.push(sourceLabel);
            const metaEl = document.createElement("div");
            metaEl.textContent = metaParts.join(" · ");
            cardEl.appendChild(metaEl);
            previewEl.textContent = detail.preview_text != null ? String(detail.preview_text) : "";
            previewEl.style.whiteSpace = "pre-wrap";
            cardEl.appendChild(previewEl);
          } else {
            let fallbackJson = "";
            try {
              fallbackJson = JSON.stringify(detail);
            } catch (e) {
              fallbackJson = "";
            }
            const summary = String(
              detail.summary_one_line || detail.reason || detail.prompt_text || detail.tool_display || fallbackJson || ""
            ).slice(0, 240);
            previewEl.textContent = summary;
            cardEl.appendChild(previewEl);
          }
          const actionsEl = document.createElement("div");
          actionsEl.className = "ag-card-actions";
          const cardId = card.id != null ? String(card.id) : "";
          const options = Array.isArray(card.options) ? card.options : [];
          const hasExplicitPrimary = options.some(
            (opt) => opt && (opt.primary === true || opt.is_primary === true || opt.default === true)
          );
          const invokeCardCmd = (btn, cmd, extra) => {
            if (shellCardPendingIds[cardId]) return;
            shellCardPendingIds[cardId] = true;
            btn.disabled = true;
            sendShellCmd(cmd, extra).then((resp) => {
              delete shellCardPendingIds[cardId];
              try {
                if (resp && resp.ok === false) {
                  shellNotice(String(resp.error || resp.message || "操作失败"));
                }
              } catch (e) {}
              shellRefreshActionsSync();
            });
          };
          if (options.length) {
            options.forEach((option, idx) => {
              if (!option || typeof option !== "object") return;
              const btn = document.createElement("button");
              btn.type = "button";
              const isPrimary =
                option.primary === true ||
                option.is_primary === true ||
                option.default === true ||
                (!hasExplicitPrimary && idx === 0);
              btn.className = "ag-btn-primary";
              btn.textContent = String(option.label || option.id || "选项");
              if (isPrimary && degraded) {
                btn.className = "ag-btn-secondary";
                btn.dataset.degraded = "1";
                btn.title =
                  detail.url_drifted === true
                    ? "当前对话与绑定会话不一致，确认可能不准确"
                    : "回复仍在生成中，确认可能不准确";
              }
              btn.addEventListener("click", (ev) => {
                try {
                  ev.preventDefault();
                  ev.stopPropagation();
                } catch (e) {}
                invokeCardCmd(btn, "resolve_action", { action_id: card.id, option_id: option.id });
              });
              actionsEl.appendChild(btn);
            });
          } else {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "ag-btn-secondary";
            btn.textContent = "忽略";
            btn.addEventListener("click", (ev) => {
              try {
                ev.preventDefault();
                ev.stopPropagation();
              } catch (e) {}
              invokeCardCmd(btn, "dismiss_action", { action_id: card.id });
            });
            actionsEl.appendChild(btn);
          }
          cardEl.appendChild(actionsEl);
          dock.appendChild(cardEl);
        }
        if (visibleGrants.length) {
          const grantsEl = document.createElement("div");
          grantsEl.className = "ag-card-grants";
          for (const grant of visibleGrants) {
            if (!grant || typeof grant !== "object") continue;
            const pill = document.createElement("span");
            pill.className = "ag-grant-pill";
            const labelEl = document.createElement("span");
            const pathsLabel = Array.isArray(grant.paths) ? grant.paths.join(", ") : "";
            labelEl.textContent = String(
              grant.label || grant.title || grant.key || grant.summary || pathsLabel || "数据授权"
            );
            pill.appendChild(labelEl);
            const revokeBtn = document.createElement("button");
            revokeBtn.type = "button";
            revokeBtn.textContent = "撤销";
            revokeBtn.addEventListener("click", (ev) => {
              try {
                ev.preventDefault();
                ev.stopPropagation();
              } catch (e) {}
              revokeBtn.disabled = true;
              sendShellCmd("revoke_data_grants", grant.key ? { grant_key: grant.key } : {}).then(() => {
                shellRefreshActionsSync();
              });
            });
            pill.appendChild(revokeBtn);
            grantsEl.appendChild(pill);
          }
          dock.appendChild(grantsEl);
        }
      } else {
        dock.style.display = "none";
        shellCardDockTeardown();
      }
      shadow.appendChild(dock);
    } catch (e) {}
  }

  function shellSyncShellStateExtras() {
    try {
      if (shellState && typeof shellState === "object") {
        if (Array.isArray(shellState.shell_prompt_macros)) shellPromptMacros = shellState.shell_prompt_macros;
        shellInactiveTranslucent = shellState.inactive_translucent !== false;
        shellStatusLights = shellState.status_lights || null;
      }
    } catch (e) {}
  }

  function shellFocusApprovalCard() {
    try {
      const card = document.querySelector(".ag-card-dock .ag-card");
      if (card) {
        try { card.scrollIntoView({ block: "nearest", behavior: "smooth" }); } catch (e) {}
        card.style.outline = "2px solid #d29922";
        setTimeout(() => { try { card.style.outline = ""; } catch (e) {} }, 1500);
      } else {
        shellNotice("当前没有可见的审批卡片");
      }
    } catch (e) {}
  }

  function shellAppendToInput(text) {
    try {
      const input = findInput();
      if (!input) { shellNotice("未找到输入框"); return false; }
      const tag = String(input.tagName || "").toUpperCase();
      const existing = (tag === "TEXTAREA" || tag === "INPUT")
        ? (input.value || "")
        : (input.innerText || input.textContent || "");
      const final = existing && existing.trim() ? existing + "\n\n" + text : text;
      if (!fillInput(input, final)) { shellNotice("写入输入框失败"); return false; }
      shellNotice("已填入输入框，请确认后发送");
      return true;
    } catch (e) {
      shellNotice("写入输入框失败");
      return false;
    }
  }

  function shellFetchWorkdirDiff(cb) {
    try {
      if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.sendMessage) {
        if (cb) cb(null);
        return;
      }
      chrome.runtime.sendMessage(
        { type: "AG_ADVISOR_GET_WORKDIR_DIFF", advisor_session_id: advisorSessionId },
        (resp) => {
          try { void chrome.runtime.lastError; } catch (e) {}
          if (cb) cb(resp || null);
        }
      );
    } catch (e) {
      if (cb) cb(null);
    }
  }

  function shellInsertDiff() {
    shellFetchWorkdirDiff((resp) => {
      try {
        if (!resp || !resp.ok) {
          shellNotice(String((resp && resp.error) || "获取改动失败"));
          return;
        }
        if (!resp.has_changes) { shellNotice("工作区无改动"); return; }
        const body = "```diff\n" + String(resp.diff || "").replace(/\s+$/, "") + "\n```";
        shellAppendToInput(body);
      } catch (e) {
        shellNotice("获取改动失败");
      }
    });
  }

  function shellRunMacro(macro) {
    try {
      let text = String((macro && (macro.template || macro.prompt || macro.text || macro.body || macro.content)) || "");
      const sessionName = String((shellState && (shellState.session_name || shellState.session_label)) || advisorSessionId || "");
      let workspaceName = "";
      if (shellState && typeof shellState.workspace_name === "string") {
        const parts = shellState.workspace_name.replace(/\\/g, "/").split("/").filter(Boolean);
        workspaceName = parts.length ? parts[parts.length - 1] : "";
      }
      text = text.replace(/\{\{session_name\}\}/g, sessionName).replace(/\{\{workspace_name\}\}/g, workspaceName);
      if (macro.attach_diff === true) {
        shellFetchWorkdirDiff((resp) => {
          let body = text;
          if (resp && resp.ok && resp.diff) {
            const fence = "```diff\n" + String(resp.diff).replace(/\s+$/, "") + "\n```";
            body = body ? body + "\n\n" + fence : fence;
          }
          shellAppendToInput(body);
        });
      } else {
        shellAppendToInput(text);
      }
    } catch (e) {
      shellNotice("填入口令失败");
    }
  }

  function applyShellUi() {
    try {
      const root = document.documentElement;
      if (!root) return;
      if (!shellActive()) {
        try {
          root.removeAttribute("data-ag-shell");
          root.removeAttribute("data-ag-skin");
          root.removeAttribute("data-theme");
          root.removeAttribute("data-glass");
        } catch (e) {}
        try {
          const stray = document.getElementById("ag-advisor-shell-host");
          if (stray && stray.parentNode) stray.parentNode.removeChild(stray);
          const oldStray = document.getElementById("ag-advisor-shell-toolbar");
          if (oldStray && oldStray.parentNode) oldStray.parentNode.removeChild(oldStray);
        } catch (e) {}
        shellClearSelfCheckTimer();
        shellSelfCheckFails = 0;
        shellSelfCheckPolls = 0;
        shellEditorSeen = false;
        shellAutoMinimal = false;
        shellLastSentTheme = "";
        shellSyncThemeColor(false);
        shellMenuOpen = false;
        shellToolbarHost = null;
        shellToolbarShadow = null;
        shellCardDockTeardown();
        return;
      }
      if (shellSkin === "full") {
        try {
          root.removeAttribute("data-ag-shell");
          root.removeAttribute("data-ag-skin");
          root.removeAttribute("data-theme");
          root.removeAttribute("data-glass");
        } catch (e) {}
        shellClearSelfCheckTimer();
        shellSelfCheckFails = 0;
        shellSelfCheckPolls = 0;
        shellEditorSeen = false;
        shellAutoMinimal = false;
        shellLastSentTheme = "";
        shellSyncThemeColor(false);
        shellMenuOpen = false;
        shellToolbarHost = null;
        shellToolbarShadow = null;
        shellCardDockTeardown();
        return;
      }
      if (!shellState.focus_css) {
        root.dataset.agShell = "full";
        shellClearSelfCheckTimer();
        shellSelfCheckFails = 0;
        shellSelfCheckPolls = 0;
        shellEditorSeen = false;
      } else if (shellAutoMinimal) {
        root.dataset.agShell = "minimal";
        shellClearSelfCheckTimer();
      } else {
        root.dataset.agShell = "focused";
        if (!shellEditorSeen && !shellSelfCheckTimer) shellArmSelfCheck(300);
      }
      root.dataset.agSkin = shellSkin;
      const v2Active = shellSkin !== "none" && shellSkin !== "full";
      if (v2Active) {
        shellGlass = shellResolveGlass();
        root.setAttribute("data-theme", "v2");
        root.setAttribute("data-glass", shellGlass);
      } else {
        try {
          root.removeAttribute("data-theme");
          root.removeAttribute("data-glass");
        } catch (e) {}
      }
      shellSyncThemeColor(true);
      shellSyncThemeToDaemon(true);
      if (!shellToolbarHost || !shellToolbarHost.isConnected || !shellToolbarShadow) {
        if (shellToolbarHost && shellToolbarHost.parentNode) {
          try {
            shellToolbarHost.parentNode.removeChild(shellToolbarHost);
          } catch (e) {}
        }
        shellToolbarHost = null;
        shellToolbarShadow = null;
        const host = document.createElement("div");
        host.id = "ag-advisor-shell-host";
        try {
          shellToolbarShadow = host.attachShadow({ mode: "closed" });
        } catch (e) {
          shellToolbarShadow = null;
        }
        if (!shellToolbarShadow) return;
        shellToolbarHost = host;
        (document.body || root).appendChild(host);
      }
      if (shellToolbarHost) {
        if (v2Active) {
          shellToolbarHost.dataset.theme = "v2";
          shellToolbarHost.dataset.glass = shellGlass;
        } else {
          try {
            delete shellToolbarHost.dataset.theme;
            delete shellToolbarHost.dataset.glass;
          } catch (e) {}
        }
      }
      shellSyncShellStateExtras();
      shellRenderToolbar();
    } catch (e) {}
  }

  function shellNotice(msg) {
    try {
      shellNoticeText = msg || "";
      if (shellNoticeTimer) {
        try {
          clearTimeout(shellNoticeTimer);
        } catch (e) {}
        shellNoticeTimer = null;
      }
      if (shellNoticeText) {
        shellNoticeTimer = setTimeout(() => {
          shellNoticeTimer = null;
          shellNoticeText = "";
          if (shellActive()) applyShellUi();
        }, 2500);
      }
      if (shellActive()) applyShellUi();
    } catch (e) {}
  }

  function shellShowPendingNotice() {
    try {
      if (shellActive()) applyShellUi();
    } catch (e) {}
  }

  function shellApplyQuickPrompt(text) {
    try {
      const input = findInput();
      if (!input) {
        shellNotice("未找到输入框");
        return;
      }
      if (!fillInput(input, text)) {
        shellNotice("写入输入框失败");
        return;
      }
      shellNotice("已填入输入框，请确认后发送");
    } catch (e) {
      shellNotice("未找到输入框");
    }
  }

  function sendShellCmd(action, extra) {
    return new Promise((resolve) => {
      try {
        if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.sendMessage) {
          resolve(null);
          return;
        }
        const payload = {
          type: "AG_ADVISOR_SHELL_CMD",
          action: action,
          advisor_session_id: advisorSessionId,
          chat_url: location.href,
        };
        if (extra && typeof extra === "object") {
          for (const k in extra) {
            if (Object.prototype.hasOwnProperty.call(extra, k) && k !== "type" && k !== "action") {
              payload[k] = extra[k];
            }
          }
        }
        chrome.runtime.sendMessage(payload, (resp) => {
          try {
            void chrome.runtime.lastError;
          } catch (e) {}
          try {
            if (resp && resp.shell_state) {
              shellState = resp.shell_state;
              applyShellUi();
            }
          } catch (e) {}
          shellRefreshActionsSync();
          resolve(resp || null);
        });
      } catch (e) {
        resolve(null);
      }
    });
  }

  function shellRefreshState() {
    return new Promise((resolve) => {
      try {
        if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.sendMessage) {
          resolve(null);
          return;
        }
        chrome.runtime.sendMessage({ type: "AG_ADVISOR_GET_SHELL_STATE" }, (resp) => {
          try {
            void chrome.runtime.lastError;
          } catch (e) {}
          try {
            if (resp && resp.ok) {
              shellControlled = resp.controlled === true;
              shellState = resp.shell_state || null;
              applyShellUi();
            }
          } catch (e) {}
          resolve(resp || null);
        });
      } catch (e) {
        resolve(null);
      }
    });
  }

  function shellHandleAction(action) {
    try {
      if (action === "review_changes") {
        shellApplyQuickPrompt(SHELL_QUICK_PROMPTS.review_changes);
        return;
      }
      if (action === "review_plan") {
        shellApplyQuickPrompt(SHELL_QUICK_PROMPTS.review_plan);
        return;
      }
      if (action === "freeze") {
        shellApplyQuickPrompt(SHELL_QUICK_PROMPTS.freeze);
        return;
      }
      if (action === "resume") {
        shellApplyQuickPrompt(SHELL_QUICK_PROMPTS.resume);
        return;
      }
      if (action === "phase2b_handoff") {
        try {
          if (shellHandoffBusy) return;
          let text = "";
          let source = "";
          try {
            const sel = window.getSelection ? window.getSelection() : null;
            text = sel ? String(sel.toString() || "").trim() : "";
          } catch (e) {
            text = "";
          }
          if (text) {
            source = "selection";
          } else {
            text = shellExtractLatestReplyMarkdown();
            source = "latest_reply";
          }
          if (!text) {
            shellNotice("未找到可交付的回复或选中文本");
            return;
          }
          shellHandoffBusy = true;
          const isStreaming = shellDetectStreaming();
          const urlDrifted = !!shellNavMismatch();
          const previewText = shellBuildPreviewText(text);
          const agSessionId = typeof advisorSessionId === "string" ? advisorSessionId : "";
          sendShellCmd("request_plan_handoff", {
            text: text,
            source: source,
            preview_text: previewText,
            is_streaming: isStreaming,
            url_drifted: urlDrifted,
            ag_session_id: agSessionId,
          }).then((resp) => {
            shellHandoffBusy = false;
            try {
              if (resp && resp.ok) {
                shellNotice("已生成交付确认卡");
              } else {
                shellNotice(String((resp && (resp.error || resp.message)) || "生成交付确认卡失败"));
              }
            } catch (e) {}
            shellRefreshActionsSync();
          });
        } catch (e) {
          shellHandoffBusy = false;
          shellNotice("生成交付确认卡失败");
        }
        return;
      }
      if (action === "dismiss_patch_hint") {
        shellPatchHintDismissed = true;
        shellPatchHintText = "";
        if (shellActive()) applyShellUi();
        return;
      }
      if (action === "discard_pending") {
        shellPendingPrompt = null;
        shellDraftReason = "";
        shellNoticeText = "";
        applyShellUi();
        return;
      }
      if (action === "toggle_glass") {
        shellGlass = shellGlass === "on" ? "off" : "on";
        try {
          if (window.localStorage) window.localStorage.setItem("ag-advisor-glass-v2", shellGlass);
        } catch (e) {}
        try {
          if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
            chrome.storage.local.set({ agShellGlass: shellGlass });
          }
        } catch (e) {}
        if (shellActive()) applyShellUi();
        return;
      }
      if (action === "skin_dark" || action === "skin_light" || action === "skin_none") {
        const skin = action.slice(5);
        shellSkin = skin;
        try {
          if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
            chrome.storage.local.set({ agShellSkin: shellSkin });
          }
        } catch (e) {}
        applyShellUi();
        if (shellActive() && shellState && shellState.focus_css && !shellAutoMinimal) shellArmSelfCheck(300);
        return;
      }
      if (action === "cycle_skin") {
        const order = ["dark", "light", "none"];
        let idx = order.indexOf(shellSkin);
        if (idx < 0) idx = 0;
        shellSkin = order[(idx + 1) % order.length];
        try {
          if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
            chrome.storage.local.set({ agShellSkin: shellSkin });
          }
        } catch (e) {}
        applyShellUi();
        if (shellActive() && shellState && shellState.focus_css && !shellAutoMinimal) shellArmSelfCheck(300);
        return;
      }
      if (action === "toggle_focus") {
        if (!shellState) return;
        const nextFocus = !shellState.focus_css;
        shellState = Object.assign({}, shellState, { focus_css: nextFocus });
        applyShellUi();
        sendShellCmd("toggle_focus_css", { focus_css: nextFocus });
        return;
      }
      if (action === "topmost") {
        if (!shellState) return;
        const nextTop = !shellState.topmost;
        shellState = Object.assign({}, shellState, { topmost: nextTop });
        applyShellUi();
        sendShellCmd("set_shell_mode", { topmost: nextTop });
        return;
      }
      if (action === "drawer") {
        if (!shellState) return;
        const nextDock = shellState.dock_mode === "dock_right" ? "popover" : "dock_right";
        shellState = Object.assign({}, shellState, { dock_mode: nextDock });
        applyShellUi();
        sendShellCmd("set_shell_mode", { dock_mode: nextDock });
        return;
      }
      if (action === "focus_ag") {
        sendShellCmd("focus_antigravity");
        return;
      }
      if (action === "rebind") {
        const bound = shellState && typeof shellState.bound_chat_url === "string" ? shellState.bound_chat_url : "";
        if (/^https:\/\/gemini\.google\.com\//i.test(bound)) {
          let curId = "";
          let boundId = "";
          try {
            curId = extractChatId(location.href) || "";
          } catch (e) {}
          try {
            boundId = extractChatId(bound) || "";
          } catch (e) {}
          if (bound !== location.href || (curId && boundId && curId !== boundId)) {
            window.location.href = bound;
            return;
          }
        }
        shellRefreshState();
        return;
      }
      if (action === "dismiss_mismatch") {
        shellMismatchDismissedFor = location.href;
        applyShellUi();
        return;
      }
      if (action === "retry_focused_skin") {
        shellAutoMinimal = false;
        shellSelfCheckFails = 0;
        shellEditorSeen = false;
        applyShellUi();
        shellArmSelfCheck(300);
        return;
      }
      if (action === "send_pending") {
        if (!shellPendingPrompt || shellSendingPending) return;
        shellSendingPending = true;
        const pending = shellPendingPrompt;
        const payload = pending && pending.msg ? pending.msg : pending;
        Promise.resolve()
          .then(() => handleSendPrompt(payload))
          .then((resp) => {
            shellSendingPending = false;
            if (resp && resp.ok) {
              shellPendingPrompt = null;
              shellDraftReason = "";
              if (shellActive()) applyShellUi();
            } else if (resp && resp.code === "DRAFT_PROTECTED") {
              shellShowPendingNotice();
              if (shellActive()) applyShellUi();
            } else {
              shellNotice((resp && (resp.message || resp.error)) || "发送失败");
              if (shellActive()) applyShellUi();
            }
          })
          .catch(() => {
            shellSendingPending = false;
            shellNotice("发送失败");
            if (shellActive()) applyShellUi();
          });
        return;
      }
    } catch (e) {}
  }

  function shellHandleUrlMaybeChanged(refresh) {
    try {
      const href = location.href;
      if (href !== shellLastUrl) {
        shellLastUrl = href;
        if (shellMismatchDismissedFor !== href) shellMismatchDismissedFor = "";
        if (shellActive()) {
          applyShellUi();
          if (shellState && shellState.focus_css && !shellAutoMinimal) shellArmSelfCheck(300);
        }
      }
      if (refresh && shellControlled) shellRefreshState();
    } catch (e) {}
  }

  function shellBoot() {
    try {
      try {
        if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
          chrome.storage.local.get({ agShellMacrosCache: [] }, (res) => {
            try { void chrome.runtime.lastError; } catch (e) {}
            try {
              if (!shellPromptMacros.length && res && Array.isArray(res.agShellMacrosCache)) {
                shellPromptMacros = res.agShellMacrosCache;
                if (shellActive()) applyShellUi();
              }
            } catch (e) {}
          });
        }
      } catch (e) {}
      try {
        if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
          chrome.storage.local.get({ agShellSkin: "dark", agShellGlass: "on" }, (res) => {
            try {
              void chrome.runtime.lastError;
            } catch (e) {}
            try {
              let skin = res && typeof res.agShellSkin === "string" ? res.agShellSkin : "dark";
              if (skin !== "dark" && skin !== "light" && skin !== "none" && skin !== "full") skin = "dark";
              shellSkin = skin;
              if (res && (res.agShellGlass === "on" || res.agShellGlass === "off")) {
                try {
                  if (window.localStorage) window.localStorage.setItem("ag-advisor-glass-v2", res.agShellGlass);
                } catch (e) {}
              }
              if (shellActive()) applyShellUi();
            } catch (e) {}
          });
        }
      } catch (e) {}
      try {
        shellLastUrl = location.href;
      } catch (e) {}
      try {
        document.addEventListener("compositionstart", () => { shellImeComposing = true; }, true);
        document.addEventListener("compositionend", () => { shellImeComposing = false; }, true);
      } catch (e) {}
      shellRefreshState();
      shellRefreshActionsSync();
      shellBindResize();
      try {
        document.addEventListener(
          "keydown",
          (ev) => {
            try {
              if (ev && ev.key === "Escape" && shellMenuOpen) {
                shellMenuOpen = false;
                if (shellActive()) applyShellUi();
              }
            } catch (e) {}
          },
          true
        );
        document.addEventListener(
          "click",
          (ev) => {
            try {
              if (!shellMenuOpen) return;
              if (shellToolbarHost && ev && ev.target === shellToolbarHost) return;
              shellMenuOpen = false;
              if (shellActive()) applyShellUi();
            } catch (e) {}
          },
          true
        );
      } catch (e) {}
      try {
        window.addEventListener("focus", () => {
          try {
            shellHandleUrlMaybeChanged(false);
            if (shellActive()) applyShellUi();
          } catch (e) {}
        });
        window.addEventListener("popstate", () => shellHandleUrlMaybeChanged(true));
        window.addEventListener("hashchange", () => shellHandleUrlMaybeChanged(true));
        window.addEventListener("load", () => shellHandleUrlMaybeChanged(true));
        window.addEventListener("resize", () => {
          try {
            if (!shellActive()) return;
            const dock = shellToolbarShadow ? shellToolbarShadow.querySelector(".ag-card-dock") : null;
            if (!dock) return;
            shellCardBottom = shellComputeCardBottom();
            dock.style.bottom = shellCardBottom + "px";
          } catch (e) {}
        });
      } catch (e) {}
      try {
        setInterval(() => {
          try {
            if (!shellActive()) return;
            shellHandleUrlMaybeChanged(false);
          } catch (e) {}
        }, 1000);
      } catch (e) {}
    } catch (e) {}
  }

  try {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      try {
        if (!msg || typeof msg !== "object") return false;
        if (msg.type === "AG_ADVISOR_SET_SHELL_STATE") {
          shellControlled = msg.controlled === true;
          shellState = msg.shell_state || null;
          const patchState = msg.shell_state && msg.shell_state.overlay_patch;
          if (patchState && patchState.state === "pending_close") {
            const patchKey = String(patchState.ag_version || "") + ":" + String(patchState.asar_sha256_short || "");
            if (patchKey !== shellPatchHintKey) {
              shellPatchHintKey = patchKey;
              shellPatchHintDismissed = false;
              shellPatchHintText =
                "检测到 Antigravity " + (patchState.ag_version || "新版本") +
                " 未打补丁：运行期间不自动关闭；退出后将自动恢复，或确认后走离线安装重开";
            }
          } else if (shellPatchHintKey) {
            shellPatchHintKey = "";
            shellPatchHintDismissed = false;
            shellPatchHintText = "";
          }
          shellSyncShellStateExtras();
          applyShellUi();
          shellRefreshActionsSync();
          try {
            sendResponse({ ok: true });
          } catch (e) {}
          return false;
        }
        if (msg.type === "AG_ADVISOR_ACTIONS_SYNC") {
          shellActionsSync.open_actions = Array.isArray(msg.open_actions) ? msg.open_actions : [];
          shellActionsSync.data_grants = Array.isArray(msg.data_grants) ? msg.data_grants : [];
          if (shellActive()) applyShellUi();
          try {
            sendResponse({ ok: true });
          } catch (e) {}
          return false;
        }
        if (msg.type === "AG_ADVISOR_GET_SHELL_STATE") {
          try {
            sendResponse({ ok: true, shell_state: shellState, controlled: shellControlled });
          } catch (e) {}
          return false;
        }
        if (msg.type === "AG_ADVISOR_QUERY_DRAFT_STATE") {
          let draftText = "";
          let composing = false;
          try {
            const input = findInput();
            if (input) {
              const tag = String(input.tagName || "").toUpperCase();
              draftText = tag === "TEXTAREA" || tag === "INPUT"
                ? input.value || ""
                : input.innerText || input.textContent || "";
            }
            composing = shellImeComposing === true;
          } catch (e) {}
          const draftLen = String(draftText || "").trim().length;
          try {
            sendResponse({
              ok: true,
              draft_protected: draftLen > 0 || composing,
              draft_len: draftLen,
              composing: composing,
            });
          } catch (e) {}
          return false;
        }
        if (msg.type === "AG_ADVISOR_SHELL_FOCUS_ESCAPE") {
          shellSkin = "full";
          try { if (shellState) shellState.focus_css = false; } catch (e) {}
          try {
            if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
              chrome.storage.local.set({ agShellSkin: "full" });
            }
          } catch (e) {}
          try {
            const root = document.documentElement;
            if (root) {
              root.removeAttribute("data-ag-shell");
              root.removeAttribute("data-ag-skin");
              root.removeAttribute("data-theme");
              root.removeAttribute("data-glass");
            }
          } catch (e) {}
          shellMenuOpen = false;
          try { applyShellUi(); } catch (e) {}
          try { sendResponse({ ok: true }); } catch (e) {}
          return false;
        }
        return false;
      } catch (e) {
        return false;
      }
    });
  } catch (e) {}

  try {
    setTimeout(shellBoot, 700);
  } catch (e) {}
})();
