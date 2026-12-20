"use strict";

// R7 overlay proxy: silent isolated browser engine must never surface web
// notifications. Runs in the MAIN world at document_start so page scripts
// see a denied Notification API before they can request permission.
(function () {
  try {
    function DeniedNotification() {}
    DeniedNotification.permission = "denied";
    DeniedNotification.requestPermission = function () {
      return Promise.resolve("denied");
    };
    try {
      Object.defineProperty(window, "Notification", {
        value: DeniedNotification,
        configurable: false,
        writable: false,
      });
    } catch (e) {
      // Already locked by the page/runtime; nothing more we can do.
    }
    var markPermission = function () {
      try {
        if (document.documentElement) {
          document.documentElement.setAttribute("data-ag-notif-permission", "denied");
        }
      } catch (e) {}
    };
    markPermission();
    try {
      if (!document.documentElement) {
        document.addEventListener("DOMContentLoaded", markPermission, { once: true });
      }
    } catch (e) {}
  } catch (e) {}

  try {
    var proto = window.ServiceWorkerRegistration && window.ServiceWorkerRegistration.prototype;
    if (proto && typeof proto.showNotification === "function") {
      try {
        Object.defineProperty(proto, "showNotification", {
          value: function () {
            return Promise.resolve();
          },
          configurable: false,
          writable: false,
        });
      } catch (e) {}
    }
  } catch (e) {}
})();
