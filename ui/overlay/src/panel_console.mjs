// R38 client-side logic for the Gemini Advisor plugin panel admin + per-session views.
// Pure data/state helpers only: no DOM access, no innerHTML, no network calls.
// The self-contained mcp_bridge/advisor_app.html mirrors these rules inline because
// MCP App resources are served as a single CSP-restricted HTML document.

export {
  sanitizeMarkdownUrl,
  parseInlineTokens,
  parseMarkdownBlocks,
  formatMessageTimestamp,
} from "./markdown.mjs";

export const PANEL_READ_ACTIONS = Object.freeze([
  "snapshot",
  "status",
  "health",
  "sessions",
  "pending_actions",
  "queue_state",
  "patch_status",
  "workspaces",
  "inbox",
  "get_state",
  "get_recon",
  "get_policy",
  "autonomy_status",
  "get_events",
  "get_metrics",
  "audit_logs",
  "perf_summary",
  "tunnel_status",
  "handoffs",
  "handoffs_status",
]);

export const PANEL_PANEL_ACTIONS = Object.freeze([
  "console_summary",
  "panel_summary",
  "admin_summary",
  "session_detail",
  "get_session_detail",
  "planning_doc",
  "read_planning_doc",
  "planning_docs",
  "list_planning_docs",
  "prepare_action",
  "prepare_panel_action",
]);

export const PANEL_WRITE_ALIASES = Object.freeze({
  workspace_add: "workspace_add",
  workspaces_add: "workspace_add",
  add_workspace: "workspace_add",
  workspace_remove: "workspace_remove",
  workspaces_remove: "workspace_remove",
  remove_workspace: "workspace_remove",
  set_paused_writes: "set_paused_writes",
  paused_writes: "set_paused_writes",
  kill_switch: "set_paused_writes",
  toggle_paused_writes: "set_paused_writes",
  toggle_kill_switch: "set_paused_writes",
  bridge_refresh: "bridge_refresh",
  refresh_bridge: "bridge_refresh",
});

export const PANEL_WRITE_ACTIONS = Object.freeze(Object.keys(PANEL_WRITE_ALIASES));
export const PANEL_WRITE_CANONICAL = Object.freeze([
  "workspace_add",
  "workspace_remove",
  "set_paused_writes",
  "bridge_refresh",
]);

export const FORBIDDEN_PANEL_KEYS = Object.freeze([
  "user_confirmed",
  "auto_approved",
  "conversation_authorized",
  "valve",
  "consent",
  "force",
]);

const READ_SET = new Set(PANEL_READ_ACTIONS);
const PANEL_SET = new Set(PANEL_PANEL_ACTIONS);
const WRITE_SET = new Set(PANEL_WRITE_ACTIONS);
const FORBIDDEN_SET = new Set(FORBIDDEN_PANEL_KEYS);

export function containsForbiddenPanelKey(value) {
  if (Array.isArray(value)) return value.some((item) => containsForbiddenPanelKey(item));
  if (!value || typeof value !== "object") return false;
  for (const [key, item] of Object.entries(value)) {
    if (FORBIDDEN_SET.has(String(key).toLowerCase())) return true;
    if (containsForbiddenPanelKey(item)) return true;
  }
  return false;
}

export function canonicalWriteAction(action) {
  const key = String(action || "").trim().toLowerCase();
  return PANEL_WRITE_ALIASES[key] || null;
}

export function isPanelWriteAction(action) {
  return canonicalWriteAction(action) !== null;
}

// Mirrors mcp_bridge/server.py advisor_app_action validation so the panel can
// surface the same allowlist / forbidden-key / confirmation errors locally.
export function validatePanelActionRequest(action, params) {
  const actionName = String(action || "snapshot").trim();
  const kind = READ_SET.has(actionName)
    ? "read"
    : PANEL_SET.has(actionName)
      ? "panel"
      : WRITE_SET.has(actionName)
        ? "write"
        : null;
  if (!kind) {
    return {
      ok: false,
      error: "APP_ACTION_NOT_ALLOWED",
      message: `action '${actionName}' is not allowed from the MCP App panel`,
    };
  }
  if (params !== undefined && params !== null && (typeof params !== "object" || Array.isArray(params))) {
    return {
      ok: false,
      error: "INVALID_REQUEST",
      message: "params must be a JSON object",
    };
  }
  const cleanParams = params && typeof params === "object" ? { ...params } : {};
  if (containsForbiddenPanelKey(cleanParams)) {
    return {
      ok: false,
      error: "APP_ACTION_FORBIDDEN_KEY",
      message: "valve or consent keys are not accepted from the MCP App panel",
    };
  }
  if (kind === "write") {
    const nonce = cleanParams.confirmation_nonce;
    if (
      cleanParams.panel_confirmed !== true ||
      typeof nonce !== "string" ||
      !nonce.trim()
    ) {
      return {
        ok: false,
        error: "PANEL_CONFIRMATION_REQUIRED",
        message:
          "panel write actions require explicit UI confirmation (panel_confirmed=true) " +
          "and a single-use confirmation_nonce from prepare_action",
      };
    }
  }
  return {
    ok: true,
    action: actionName,
    kind,
    canonicalAction: kind === "write" ? canonicalWriteAction(actionName) : null,
    params: cleanParams,
  };
}

export function buildPanelActionToolArgs(action, params) {
  return { action: String(action || "snapshot"), params: params && typeof params === "object" ? { ...params } : {} };
}

export function buildPrepareRequest(action, params) {
  const canonical = canonicalWriteAction(action);
  return buildPanelActionToolArgs("prepare_action", {
    action: canonical || String(action || "").trim(),
    params: params && typeof params === "object" ? { ...params } : {},
  });
}

export function buildConfirmedWriteRequest(action, params, nonce) {
  const canonical = canonicalWriteAction(action) || String(action || "").trim();
  return buildPanelActionToolArgs(canonical, {
    ...(params && typeof params === "object" ? params : {}),
    panel_confirmed: true,
    confirmation_nonce: String(nonce || ""),
  });
}

// Monotonic request gate for session/doc switching. Any response whose token
// is not the latest issued token for the currently selected session is stale
// and must be dropped without touching the visible view.
export function createRequestGate() {
  let seq = 0;
  return {
    next(sessionId, scope) {
      seq += 1;
      return {
        seq,
        sessionId: String(sessionId || ""),
        scope: String(scope || ""),
      };
    },
    isCurrent(token, currentSessionId, currentScope) {
      if (!token || typeof token !== "object") return false;
      if (token.seq !== seq) return false;
      return (
        token.sessionId === String(currentSessionId || "") &&
        token.scope === String(currentScope || "")
      );
    },
    invalidate() {
      seq += 1;
    },
    sequence() {
      return seq;
    },
  };
}

export function collectSessionOptions(sessionsPayload, statusPayload) {
  const rawList = Array.isArray(sessionsPayload)
    ? sessionsPayload
    : sessionsPayload && Array.isArray(sessionsPayload.sessions)
      ? sessionsPayload.sessions
      : [];
  const options = [];
  const seen = new Set();
  for (const item of rawList) {
    if (!item || typeof item !== "object") continue;
    const id = String(item.advisor_session_id || item.advisorSessionId || item.session_id || "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    options.push({
      id,
      agSessionId: item.ag_session_id || "",
      workspacePath: item.workspace_path || item.workspacePath || "",
      title: item.title || "",
      geminiChatUrl: item.gemini_chat_url || "",
      pendingCount: item.pending_count,
      collabMode: item.collab_mode || "",
      activeLoopId: item.active_loop_id || "",
      raw: item,
    });
  }
  const status = statusPayload && typeof statusPayload === "object" ? statusPayload : {};
  const activeId = String(status.active_session_id || "").trim();
  if (activeId && !seen.has(activeId)) {
    const info = status.workspace_info && typeof status.workspace_info === "object" ? status.workspace_info : {};
    options.unshift({
      id: activeId,
      agSessionId: "",
      workspacePath: info.workspace_path || "",
      title: "",
      geminiChatUrl: "",
      pendingCount: status.pending_count,
      collabMode: "",
      activeLoopId: "",
      raw: {},
    });
    seen.add(activeId);
  }
  const defaultSelectedId = activeId || (options.length ? options[0].id : "");
  return { options, activeId, defaultSelectedId };
}

export function deriveOfflineState(snapshot) {
  const s = snapshot && typeof snapshot === "object" ? snapshot : {};
  const offline =
    s.daemon_online === false ||
    s.daemon_online === "false" ||
    s.error === "ADVISOR_DAEMON_OFFLINE";
  return {
    offline,
    canWrite: !offline && s.ok !== false,
    consoleFallback: true,
    consoleUrl: typeof s.console_url === "string" ? s.console_url : "",
  };
}

function boolLabel(value, yesText, noText) {
  if (value === undefined || value === null || value === "") return "—";
  return value ? yesText : noText;
}

// Normalized top-of-admin status rows. Raw PIN/token fields are never read.
export function deriveAdminSummaryFields(summary) {
  const s = summary && typeof summary === "object" ? summary : {};
  const daemon = s.daemon && typeof s.daemon === "object" ? s.daemon : {};
  const tunnel = s.tunnel && typeof s.tunnel === "object" ? s.tunnel : {};
  const auth = s.auth_meta && typeof s.auth_meta === "object" ? s.auth_meta : {};
  const bridge = s.bridge && typeof s.bridge === "object" ? s.bridge : {};
  const localPort = daemon.local_port !== undefined ? daemon.local_port : s.local_port;
  const remotePort = daemon.remote_port !== undefined ? daemon.remote_port : s.remote_port;
  const tunnelRunning = tunnel.running === true || s.tunnel_online === true;
  const tunnelUrl = s.remote_mcp_url || tunnel.public_url || "";
  const pinConfigured = auth.pin_configured !== undefined ? auth.pin_configured : auth.configured;
  const authBits = [];
  if (pinConfigured !== undefined) authBits.push(`PIN ${pinConfigured ? `已配置(${Number(auth.pin_length) || 0}位)` : "未配置"}`);
  if (auth.active_tokens !== undefined) authBits.push(`活动令牌 ${auth.active_tokens}`);
  if (auth.registered_clients !== undefined) authBits.push(`客户端 ${auth.registered_clients}`);
  if (auth.ws_auth_timeout_seconds !== undefined) authBits.push(`WS 超时 ${auth.ws_auth_timeout_seconds}s`);
  return [
    {
      key: "daemon",
      label: "守护进程",
      value: daemon.running === false ? "离线" : `在线${daemon.pid ? ` · PID ${daemon.pid}` : ""}`,
    },
    {
      key: "ports",
      label: "双端口",
      value: localPort !== undefined || remotePort !== undefined ? `本机 ${localPort || "—"} / 远程 ${remotePort || "—"}` : "—",
    },
    {
      key: "tunnel_status",
      label: "隧道状态",
      value: tunnelRunning ? "运行中" : "未运行",
    },
    {
      key: "tunnel_url",
      label: "隧道 URL",
      value: tunnelUrl || "—",
    },
    {
      key: "auth_meta",
      label: "PIN/授权元信息",
      value: authBits.length ? authBits.join(" · ") : "—",
    },
    {
      key: "pending_count",
      label: "待审数",
      value: s.pending_count !== undefined ? String(s.pending_count) : "—",
    },
    {
      key: "sessions_count",
      label: "会话数",
      value: s.sessions_count !== undefined ? String(s.sessions_count) : "—",
    },
    {
      key: "default_gem_url",
      label: "默认 Gemini",
      value: s.default_gem_url || "—",
    },
    {
      key: "ephemeral_chat_mode",
      label: "临时模式",
      value: boolLabel(s.ephemeral_chat_mode, "开启", "关闭"),
    },
    {
      key: "tunnel_idle_timeout_minutes",
      label: "隧道闲置超时",
      value:
        s.tunnel_idle_timeout_minutes !== undefined
          ? `${s.tunnel_idle_timeout_minutes} 分钟`
          : "—",
    },
    {
      key: "bridge",
      label: "Bridge 刷新",
      value: bridge.connected ? `已连接 · epoch ${bridge.epoch ?? 0}` : "未连接",
    },
  ];
}

export function listDocDirectories(files) {
  const dirs = new Set();
  for (const file of Array.isArray(files) ? files : []) {
    const rel = file && typeof file.rel_path === "string" ? file.rel_path : "";
    if (!rel) continue;
    const idx = rel.lastIndexOf("/");
    if (idx > 0) dirs.add(rel.slice(0, idx));
  }
  return Array.from(dirs).sort();
}

export function filterDocsByDirectory(files, directory) {
  const list = Array.isArray(files) ? files : [];
  const dir = String(directory || "").trim();
  if (!dir || dir === "__all__") return list.slice();
  return list.filter((file) => {
    const rel = file && typeof file.rel_path === "string" ? file.rel_path : "";
    return rel === dir || rel.startsWith(dir + "/");
  });
}

export function docBasename(relPath) {
  const rel = String(relPath || "");
  const idx = rel.lastIndexOf("/");
  return idx >= 0 ? rel.slice(idx + 1) : rel;
}
