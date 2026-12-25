"use strict";

const statusEl = document.getElementById("status");
const portEl = document.getElementById("port");
const sessionEl = document.getElementById("session");
const pwaWindowEl = document.getElementById("pwa-window");
const gemUrlEl = document.getElementById("gem-url");
const errorEl = document.getElementById("error");
const reconnectBtn = document.getElementById("reconnect");

function render(status) {
  if (!status || typeof status !== "object") {
    statusEl.textContent = "无法读取状态";
    statusEl.className = "status offline";
    return;
  }
  const connected = Boolean(status.connected);
  statusEl.textContent = connected ? "已连接本地 Daemon" : status.connecting ? "连接中…" : "未连接（将自动重试）";
  statusEl.className = `status ${connected ? "online" : "offline"}`;
  portEl.textContent = String(status.local_port || 28799);
  sessionEl.textContent = status.active_session_id || "-";
  const pwaId = status.pwa_window_id;
  const windows = Array.isArray(status.pwa_windows) ? status.pwa_windows : [];
  pwaWindowEl.textContent =
    pwaId != null
      ? `已锁定窗口 #${pwaId}（检测到 ${windows.length} 个窗口）`
      : "未检测到 Gemini PWA 独立窗口";
  gemUrlEl.textContent = status.default_gem_url || "https://gemini.google.com/app";
  errorEl.textContent = status.last_error || "-";
}

async function refresh() {
  try {
    const resp = await chrome.runtime.sendMessage({ type: "bridge_get_status" });
    render(resp);
  } catch (err) {
    render({ connected: false, last_error: String((err && err.message) || err || "error") });
  }
}

reconnectBtn.addEventListener("click", async () => {
  try {
    const resp = await chrome.runtime.sendMessage({ type: "bridge_connect" });
    render(resp);
  } catch (err) {
    render({ connected: false, last_error: String((err && err.message) || err || "error") });
  }
});

refresh();
chrome.runtime
  .sendMessage({ type: "bridge_scan_pwa" })
  .then(render)
  .catch(() => {});
setInterval(refresh, 1500);
