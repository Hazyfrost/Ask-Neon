(function () {
  "use strict";
  try {
    if (window.__AG_ADVISOR_OVERLAY_LOADER__) {
      return;
    }
    window.__AG_ADVISOR_OVERLAY_LOADER__ = true;
    var current = document.currentScript;
    var base = "http://127.0.0.1:28799";
    try {
      if (current && current.src) {
        var parsed = new URL(current.src, window.location.href);
        if (parsed.protocol === "http:" || parsed.protocol === "https:") {
          base = parsed.origin;
        }
      }
    } catch (e) {
      base = "http://127.0.0.1:28799";
    }
    window.__AG_ADVISOR_BASE_URL__ = base;

    var MAX_LOAD_ATTEMPTS = 5;
    var attempt = 0;
    var domWaits = 0;
    var loading = false;
    function markLoadFailed() {
      if (!window.__AG_ADVISOR_OVERLAY_LOADED__) {
        window.__AG_ADVISOR_OVERLAY_LOAD_FAILED__ = true;
      }
    }
    function loadBundle() {
      if (loading || window.__AG_ADVISOR_OVERLAY_LOADED__) {
        return;
      }
      if (attempt >= MAX_LOAD_ATTEMPTS) {
        markLoadFailed();
        return;
      }
      if (!document.documentElement && !document.head && !document.body) {
        if (domWaits < 5) {
          domWaits += 1;
          setTimeout(loadBundle, 500);
        } else {
          markLoadFailed();
        }
        return;
      }
      loading = true;
      attempt += 1;
      try {
        var script = document.createElement("script");
        script.id = "ag-advisor-overlay-bundle";
        script.src = base + "/overlay/bundle.js?v=" + Date.now();
        script.async = true;
        script.dataset.agAdvisorBundle = "1";
        script.onload = function () {
          loading = false;
        };
        script.onerror = function () {
          loading = false;
          try {
            script.remove();
          } catch (e) {}
          if (attempt >= MAX_LOAD_ATTEMPTS) {
            markLoadFailed();
            return;
          }
          var delay = Math.min(15000, 800 * Math.pow(1.6, Math.min(attempt, 10)));
          setTimeout(loadBundle, delay);
        };
        (document.head || document.documentElement || document.body).appendChild(script);
      } catch (e) {
        loading = false;
        if (attempt >= MAX_LOAD_ATTEMPTS) {
          markLoadFailed();
          return;
        }
        setTimeout(loadBundle, Math.min(15000, 1000 * attempt));
      }
    }

    function ensureOverlayAlive() {
      try {
        if (window.__AG_ADVISOR_OVERLAY_LOADED__) {
          if (!document.getElementById("ag-advisor-root")) {
            if (typeof window.__AG_ADVISOR_MOUNT__ === "function") {
              window.__AG_ADVISOR_MOUNT__();
            } else {
              window.__AG_ADVISOR_OVERLAY_LOADED__ = false;
              attempt = 0;
              loadBundle();
            }
          }
          return;
        }
        if (document.visibilityState === "hidden") return;
        if (window.__AG_ADVISOR_OVERLAY_LOAD_FAILED__) {
          window.__AG_ADVISOR_OVERLAY_LOAD_FAILED__ = false;
          attempt = 0;
        }
        if (!loading && attempt < MAX_LOAD_ATTEMPTS) loadBundle();
      } catch (e) {}
    }

    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        setTimeout(loadBundle, 120);
      });
    } else {
      setTimeout(loadBundle, 120);
    }
    try {
      setInterval(ensureOverlayAlive, 2500);
      window.addEventListener("focus", ensureOverlayAlive);
      window.addEventListener("resize", ensureOverlayAlive);
      document.addEventListener("visibilitychange", ensureOverlayAlive);
    } catch (e) {}
  } catch (e) {
    // Offline daemon or sandbox error must never break Antigravity startup.
  }
})();
