/*
 * P2b - Binding state machine (standalone UMD module).
 *
 * Pure, dependency-free logic shared by the MV3 service worker (classic
 * importScripts) and the Gemini PWA content script. Node CommonJS consumers
 * get `module.exports`; browser/classic-script consumers get the
 * `globalThis.AGBindingState` global.
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.AGBindingState = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  // Faithful copies of the pure helpers in background.js.
  var GEMINI_URL_RE = /^https:\/\/gemini\.google\.com\//i;
  var CHAT_ID_RE = /\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{6,})/;

  function isGeminiUrl(value) {
    return typeof value === "string" && GEMINI_URL_RE.test(value);
  }

  function extractChatId(url) {
    if (!isGeminiUrl(url)) return null;
    try {
      var parsed = new URL(url);
      var match = CHAT_ID_RE.exec(parsed.pathname || "");
      return match ? match[1] : null;
    } catch (e) {
      return null;
    }
  }

  function normalizeUrl(url) {
    if (!isGeminiUrl(url)) return "";
    try {
      var parsed = new URL(url);
      return parsed.origin + parsed.pathname.replace(/\/+$/, "");
    } catch (e) {
      return "";
    }
  }

  function isValidChatUrl(url) {
    return isGeminiUrl(url) && Boolean(extractChatId(url));
  }

  // Alias used by the state machine / callers.
  function isGeminiChatUrl(url) {
    return isValidChatUrl(url);
  }

  // Empty, non-Gemini, accounts.google.com redirects and login URLs cannot
  // represent an active bound chat.
  function isInactiveUrl(url) {
    if (!isGeminiUrl(url)) return true;
    try {
      var parsed = new URL(url);
      if (/accounts\.google\.com$/i.test(parsed.hostname)) return true;
      if (/\/login(?:\/|$)/i.test(parsed.pathname)) return true;
    } catch (e) {
      return true;
    }
    return false;
  }

  // Stable key used for "ignored for this URL" tracking. A chat id uniquely
  // identifies a conversation, so prefer it over the full normalized URL.
  function bindingKey(url) {
    if (typeof url !== "string" || !url) return "";
    var id = extractChatId(url);
    if (id) return "id:" + id;
    var normalized = normalizeUrl(url);
    return normalized ? "url:" + normalized : "";
  }

  // URL-only classification: "bound" (exact chat match), "drifted", "inactive".
  function classifyBinding(url, boundUrl) {
    if (isInactiveUrl(url)) return "inactive";
    var bound = typeof boundUrl === "string" && boundUrl ? boundUrl : "";
    if (!bound || isInactiveUrl(bound)) return "inactive";
    var urlId = extractChatId(url);
    var boundId = extractChatId(bound);
    if (urlId && boundId) {
      return urlId === boundId ? "bound" : "drifted";
    }
    return normalizeUrl(url) === normalizeUrl(bound) ? "bound" : "drifted";
  }

  /*
   * Faithful extraction of background.js evaluateChatUrlBinding (L424-449).
   * The original reads per-session state (sessionTargets / freshBindPending);
   * here those inputs are supplied via `ctx` so the function is standalone.
   * Result object shape/codes/reasons match the original exactly.
   *
   *   evaluateChatUrlBinding(sid, url, {
   *     boundUrl,          // target.chatUrl (valid chat URL) or null
   *     hasTarget,         // Boolean(sessionTargets.get(sid))
   *     freshBindPending,  // isFreshBindPending(sid)
   *     target             // optional: target object with .chatUrl
   *   })
   */
  function evaluateChatUrlBinding(sid, url, ctx) {
    ctx = ctx || {};
    if (ctx.target && typeof ctx.target === "object") {
      if (ctx.boundUrl === undefined) ctx.boundUrl = ctx.target.chatUrl;
      if (ctx.hasTarget === undefined) ctx.hasTarget = true;
    }
    var boundUrl = ctx.boundUrl === undefined ? null : ctx.boundUrl;
    var hasTarget = ctx.hasTarget !== undefined ? ctx.hasTarget : Boolean(boundUrl);
    var freshPending = Boolean(ctx.freshBindPending);

    if (!sid || !isValidChatUrl(url)) {
      return { ok: false, code: "INVALID_CHAT_URL", message: "无效 Gemini 对话地址" };
    }

    var bound = isValidChatUrl(boundUrl) ? boundUrl : null;
    var newId = extractChatId(url);
    if (bound) {
      var boundId = extractChatId(bound);
      if (boundId && newId && boundId !== newId) {
        return {
          ok: false,
          code: "CHAT_REBIND_BLOCKED",
          message:
            "当前标签页已切换到其他 Gemini 对话（如日常对话），已阻止改绑；本会话仍只绑定原对话。",
        };
      }
      return { ok: true, same_chat: Boolean(boundId && newId && boundId === newId) };
    }
    if (!hasTarget) {
      return { ok: true, ignored: true, reason: "session_target_missing" };
    }
    if (!freshPending) {
      return { ok: true, ignored: true, reason: "no_pending_fresh_bind" };
    }
    return { ok: true, fresh: true };
  }

  function BindingStateMachine(opts) {
    opts = opts || {};
    this.boundUrl = typeof opts.boundUrl === "string" ? opts.boundUrl : "";
    this.ignoredUrl = "";
    this.ignoredKey = "";
    var seed = opts.ignoredUrl || opts.ignoredKey || "";
    if (seed) {
      this.ignoredUrl = seed;
      this.ignoredKey = bindingKey(seed);
    }
  }

  BindingStateMachine.prototype.evaluate = function (currentUrl, boundUrl) {
    var bound = typeof boundUrl === "string" && boundUrl ? boundUrl : this.boundUrl;
    var state = classifyBinding(currentUrl, bound);
    if (
      state === "drifted" &&
      this.ignoredKey &&
      this.ignoredKey === bindingKey(currentUrl)
    ) {
      return "ignored_for_url";
    }
    return state;
  };

  BindingStateMachine.prototype.ignoreCurrent = function (currentUrl, boundUrl) {
    return this.ignoreForUrl(currentUrl, boundUrl);
  };

  BindingStateMachine.prototype.ignoreForUrl = function (currentUrl) {
    if (typeof currentUrl === "string" && currentUrl) {
      this.ignoredUrl = currentUrl;
      this.ignoredKey = bindingKey(currentUrl);
    }
    return "ignored_for_url";
  };

  BindingStateMachine.prototype.clearIgnore = function () {
    this.ignoredUrl = "";
    this.ignoredKey = "";
  };

  BindingStateMachine.prototype.returnToBound = function (boundUrl) {
    var target = typeof boundUrl === "string" && boundUrl ? boundUrl : this.boundUrl;
    this.clearIgnore();
    return { action: "navigate", targetUrl: target, clearIgnore: true };
  };

  /*
   * onActivate: decide what to do when the advisor tries to activate a chat.
   * Decision priority (per contract):
   *   1. inactive target/bound            -> noop / inactive
   *   2. requireVisible && visible===false-> wait / not_visible
   *   3. target equals bound              -> stay / bound
   *   4. drifted + draft protected        -> defer / deferred_draft
   *   5. ignored URL                      -> stay_ignored / ignored_for_url
   *   6. any other drifted target         -> prompt / drifted (never auto-nav)
   * Explicit return-to-bound opts short-circuit to a navigate + clear ignore.
   */
  BindingStateMachine.prototype.onActivate = function (opts) {
    opts = opts || {};
    var boundInput = opts.boundUrl;
    // Honor an explicitly provided boundUrl even when empty: an empty bound
    // URL is "inactive", not a request to fall back to the instance default.
    var bound = Object.prototype.hasOwnProperty.call(opts, "boundUrl")
      ? (typeof boundInput === "string" ? boundInput : "")
      : this.boundUrl;
    var targetUrl = typeof opts.targetUrl === "string" ? opts.targetUrl : "";
    var currentUrl = typeof opts.currentUrl === "string" ? opts.currentUrl : "";

    if (opts.explicitReturn === true || opts.action === "return_to_bound") {
      return this.returnToBound(bound);
    }

    // 1. inactive
    if (isInactiveUrl(targetUrl) || isInactiveUrl(bound)) {
      return { action: "noop", state: "inactive" };
    }

    // 2. visibility gate
    if (opts.requireVisible && opts.visible === false) {
      return { action: "wait", state: "not_visible" };
    }

    var targetKey = bindingKey(targetUrl);
    var boundKey = bindingKey(bound);

    // 3. already on the bound chat
    if (targetKey && targetKey === boundKey) {
      return { action: "stay", state: "bound" };
    }

    // 4. never overwrite a protected draft
    if (opts.deferIfDraft && opts.draftProtected) {
      return { action: "defer", state: "deferred_draft" };
    }

    // 5. user asked to ignore this URL (no explicit return)
    var ignoredHit =
      this.ignoredKey &&
      ((currentUrl && this.ignoredKey === bindingKey(currentUrl)) ||
        (targetUrl && this.ignoredKey === targetKey));
    if (ignoredHit) {
      return { action: "stay_ignored", state: "ignored_for_url" };
    }

    // 6. drifted: prompt only, never auto-navigate (incl. new third URL)
    return { action: "prompt", state: "drifted" };
  };

  return {
    evaluateChatUrlBinding: evaluateChatUrlBinding,
    BindingStateMachine: BindingStateMachine,
    classifyBinding: classifyBinding,
    isInactiveUrl: isInactiveUrl,
    isGeminiUrl: isGeminiUrl,
    isGeminiChatUrl: isGeminiChatUrl,
    isValidChatUrl: isValidChatUrl,
    extractChatId: extractChatId,
    normalizeUrl: normalizeUrl,
    bindingKey: bindingKey,
  };
});
