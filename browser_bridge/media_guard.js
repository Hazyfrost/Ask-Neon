"use strict";

// R9 memory slimming: the hidden advisor only needs Gemini text/attachment flows,
// but Gemini probes media devices on load, which spawns an out-of-process
// video_capture.mojom.VideoCaptureService utility process (~56 MB RSS / ~57 MB
// private). Run in the MAIN world at document_start so page scripts observe a
// permission-denied mediaDevices stub and never ask the browser for devices.
(function () {
  try {
    var deny = function () {
      return Promise.reject(new DOMException("Permission denied", "NotAllowedError"));
    };
    var emptyList = function () {
      return Promise.resolve([]);
    };
    var md = navigator.mediaDevices;
    if (!md) return;
    try {
      Object.defineProperty(md, "enumerateDevices", {
        value: emptyList,
        configurable: true,
        writable: true,
      });
    } catch (e) {
      try {
        md.enumerateDevices = emptyList;
      } catch (e2) {}
    }
    try {
      Object.defineProperty(md, "getUserMedia", {
        value: deny,
        configurable: true,
        writable: true,
      });
    } catch (e) {
      try {
        md.getUserMedia = deny;
      } catch (e2) {}
    }
    try {
      Object.defineProperty(md, "getDisplayMedia", {
        value: deny,
        configurable: true,
        writable: true,
      });
    } catch (e) {
      try {
        md.getDisplayMedia = deny;
      } catch (e2) {}
    }
  } catch (e) {}
})();
