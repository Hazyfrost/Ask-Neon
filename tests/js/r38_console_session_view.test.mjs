import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  FORBIDDEN_PANEL_KEYS,
  PANEL_READ_ACTIONS,
  PANEL_WRITE_CANONICAL,
  buildConfirmedWriteRequest,
  buildPanelActionToolArgs,
  buildPrepareRequest,
  canonicalWriteAction,
  collectSessionOptions,
  containsForbiddenPanelKey,
  createRequestGate,
  deriveAdminSummaryFields,
  deriveOfflineState,
  docBasename,
  filterDocsByDirectory,
  isPanelWriteAction,
  listDocDirectories,
  parseInlineTokens,
  parseMarkdownBlocks,
  sanitizeMarkdownUrl,
  validatePanelActionRequest,
} from "../../ui/overlay/src/panel_console.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const html = fs.readFileSync(path.join(root, "mcp_bridge/advisor_app.html"), "utf8");

function flattenInline(tokens) {
  let out = "";
  for (const token of Array.isArray(tokens) ? tokens : []) {
    if (!token || typeof token !== "object") continue;
    if (typeof token.value === "string") out += token.value;
    if (Array.isArray(token.children)) out += flattenInline(token.children);
  }
  return out;
}

test("R38 panel allowlist rejects unknown actions and unprotected writes", () => {
  assert.equal(PANEL_READ_ACTIONS.includes("snapshot"), true);
  assert.deepEqual(PANEL_WRITE_CANONICAL, [
    "workspace_add",
    "workspace_remove",
    "set_paused_writes",
    "bridge_refresh",
  ]);
  assert.equal(canonicalWriteAction("kill_switch"), "set_paused_writes");
  assert.equal(canonicalWriteAction("refresh_bridge"), "bridge_refresh");
  assert.equal(isPanelWriteAction("kill_switch"), true);
  assert.equal(isPanelWriteAction("console_summary"), false);

  const unknown = validatePanelActionRequest("delete_everything", {});
  assert.equal(unknown.ok, false);
  assert.equal(unknown.error, "APP_ACTION_NOT_ALLOWED");

  const readOk = validatePanelActionRequest("snapshot", {});
  assert.equal(readOk.ok, true);
  assert.equal(readOk.kind, "read");

  const panelOk = validatePanelActionRequest("console_summary", {});
  assert.equal(panelOk.ok, true);
  assert.equal(panelOk.kind, "panel");

  const noConfirm = validatePanelActionRequest("kill_switch", { paused: true });
  assert.equal(noConfirm.ok, false);
  assert.equal(noConfirm.error, "PANEL_CONFIRMATION_REQUIRED");

  const noNonce = validatePanelActionRequest("kill_switch", {
    paused: true,
    panel_confirmed: true,
  });
  assert.equal(noNonce.ok, false);
  assert.equal(noNonce.error, "PANEL_CONFIRMATION_REQUIRED");

  const blankNonce = validatePanelActionRequest("set_paused_writes", {
    paused: true,
    panel_confirmed: true,
    confirmation_nonce: "   ",
  });
  assert.equal(blankNonce.ok, false);
  assert.equal(blankNonce.error, "PANEL_CONFIRMATION_REQUIRED");

  const writeOk = validatePanelActionRequest("kill_switch", {
    paused: true,
    panel_confirmed: true,
    confirmation_nonce: "nonce-123",
  });
  assert.equal(writeOk.ok, true);
  assert.equal(writeOk.kind, "write");
  assert.equal(writeOk.canonicalAction, "set_paused_writes");

  const badParams = validatePanelActionRequest("snapshot", ["not", "object"]);
  assert.equal(badParams.ok, false);
  assert.equal(badParams.error, "INVALID_REQUEST");
});

test("R38 forbidden bypass keys are rejected recursively", () => {
  for (const key of FORBIDDEN_PANEL_KEYS) {
    assert.equal(containsForbiddenPanelKey({ [key]: true }), true, key);
    assert.equal(containsForbiddenPanelKey({ nested: { deeper: { [key]: 1 } } }), true, key);
  }
  assert.equal(containsForbiddenPanelKey({ list: [{ action: "x", force: true }] }), true);
  assert.equal(containsForbiddenPanelKey({ paused: true }), false);

  for (const key of ["valve", "consent", "force", "user_confirmed", "auto_approved", "conversation_authorized"]) {
    const res = validatePanelActionRequest("set_paused_writes", {
      paused: true,
      panel_confirmed: true,
      confirmation_nonce: "n-1",
      nested: { [key]: true },
    });
    assert.equal(res.ok, false, key);
    assert.equal(res.error, "APP_ACTION_FORBIDDEN_KEY", key);
  }
});

test("R38 write request builders wrap prepare_action and confirmed nonce payloads", () => {
  const prep = buildPrepareRequest("kill_switch", { paused: true });
  assert.deepEqual(prep, {
    action: "prepare_action",
    params: { action: "set_paused_writes", params: { paused: true } },
  });
  const prepAdd = buildPrepareRequest("workspaces_add", { path: "C:\\work\\repo" });
  assert.equal(prepAdd.params.action, "workspace_add");

  const confirmed = buildConfirmedWriteRequest("kill_switch", { paused: false }, "nonce-xyz");
  assert.equal(confirmed.action, "set_paused_writes");
  assert.deepEqual(confirmed.params, {
    paused: false,
    panel_confirmed: true,
    confirmation_nonce: "nonce-xyz",
  });
  assert.equal(validatePanelActionRequest(confirmed.action, confirmed.params).ok, true);

  const args = buildPanelActionToolArgs("snapshot", {});
  assert.deepEqual(args, { action: "snapshot", params: {} });
});

test("R38 request gate drops stale session/document responses", () => {
  const gate = createRequestGate();
  const tokenA1 = gate.next("sess-a", "detail");
  const tokenB1 = gate.next("sess-b", "detail");
  assert.equal(gate.isCurrent(tokenA1, "sess-b", "detail"), false);
  assert.equal(gate.isCurrent(tokenB1, "sess-b", "detail"), true);

  const tokenB2 = gate.next("sess-b", "detail");
  assert.equal(gate.isCurrent(tokenB1, "sess-b", "detail"), false);
  assert.equal(gate.isCurrent(tokenB2, "sess-b", "detail"), true);

  const tokenDoc = gate.next("sess-b", "doc");
  assert.equal(gate.isCurrent(tokenDoc, "sess-b", "doc"), true);
  assert.equal(gate.isCurrent(tokenDoc, "sess-b", "docs"), false);
  assert.equal(gate.isCurrent(tokenDoc, "sess-a", "doc"), false);

  gate.invalidate();
  assert.equal(gate.isCurrent(tokenDoc, "sess-b", "doc"), false);
  const tokenCanceled = gate.next("sess-c", "detail");
  gate.invalidate();
  assert.equal(gate.isCurrent(tokenCanceled, "sess-c", "detail"), false);
  assert.equal(gate.isCurrent(null, "sess-c", "detail"), false);
});

test("R38 session selector defaults to active session and keeps workspace metadata", () => {
  const payload = {
    sessions: [
      {
        advisor_session_id: "adv-b",
        ag_session_id: "ag-b",
        workspace_path: "C:\\work\\b",
        title: "B",
        pending_count: 1,
      },
      {
        advisor_session_id: "adv-a",
        ag_session_id: "ag-a",
        workspace_path: "C:\\work\\a",
        title: "A",
        pending_count: 0,
      },
    ],
  };
  const status = { active_session_id: "adv-a", pending_count: 0 };
  const collected = collectSessionOptions(payload, status);
  assert.equal(collected.activeId, "adv-a");
  assert.equal(collected.defaultSelectedId, "adv-a");
  assert.equal(collected.options.length, 2);
  assert.equal(collected.options[0].id, "adv-b");
  assert.equal(collected.options[0].workspacePath, "C:\\work\\b");
  assert.equal(collected.options[1].workspacePath, "C:\\work\\a");

  const withActiveOnly = collectSessionOptions([], {
    active_session_id: "adv-new",
    workspace_info: { workspace_path: "C:\\work\\new" },
  });
  assert.equal(withActiveOnly.options.length, 1);
  assert.equal(withActiveOnly.defaultSelectedId, "adv-new");
  assert.equal(withActiveOnly.options[0].workspacePath, "C:\\work\\new");

  const empty = collectSessionOptions({ sessions: [] }, {});
  assert.deepEqual(empty.options, []);
  assert.equal(empty.defaultSelectedId, "");
});

test("R38 offline state disables writes but keeps web console fallback", () => {
  const offline = deriveOfflineState({
    daemon_online: false,
    error: "ADVISOR_DAEMON_OFFLINE",
    console_url: "http://127.0.0.1:28799",
  });
  assert.equal(offline.offline, true);
  assert.equal(offline.canWrite, false);
  assert.equal(offline.consoleFallback, true);
  assert.equal(offline.consoleUrl, "http://127.0.0.1:28799");

  const stringOffline = deriveOfflineState({ daemon_online: "false" });
  assert.equal(stringOffline.offline, true);
  assert.equal(stringOffline.canWrite, false);

  const online = deriveOfflineState({ daemon_online: true, ok: true });
  assert.equal(online.offline, false);
  assert.equal(online.canWrite, true);
});

test("R38 admin summary exposes required status rows without raw PIN or tokens", () => {
  const rows = deriveAdminSummaryFields({
    daemon: { running: true, pid: 4321, local_port: 28799, remote_port: 28800 },
    tunnel: { running: true, public_url: "https://tunnel.example.invalid" },
    auth_meta: {
      pin_configured: true,
      pin_length: 6,
      active_tokens: 2,
      registered_clients: 1,
      ws_auth_timeout_seconds: 30,
    },
    bridge: { connected: true, epoch: 7 },
    pending_count: 3,
    sessions_count: 5,
    default_gem_url: "https://gemini.google.com/app",
    ephemeral_chat_mode: false,
    tunnel_idle_timeout_minutes: 20,
    remote_mcp_url: "https://tunnel.example.invalid/mcp",
    pin: "123456",
    local_token: "SECRET_LOCAL_TOKEN",
  });
  const labels = rows.map((row) => row.label);
  for (const expected of [
    "守护进程",
    "双端口",
    "隧道状态",
    "隧道 URL",
    "PIN/授权元信息",
    "待审数",
    "会话数",
    "默认 Gemini",
    "临时模式",
    "隧道闲置超时",
  ]) {
    assert.equal(labels.includes(expected), true, expected);
  }
  const byKey = Object.fromEntries(rows.map((row) => [row.key, row]));
  assert.equal(byKey.daemon.value, "在线 · PID 4321");
  assert.equal(byKey.ports.value, "本机 28799 / 远程 28800");
  assert.equal(byKey.tunnel_status.value, "运行中");
  assert.equal(byKey.tunnel_url.value, "https://tunnel.example.invalid/mcp");
  assert.equal(byKey.pending_count.value, "3");
  assert.equal(byKey.sessions_count.value, "5");
  assert.equal(byKey.ephemeral_chat_mode.value, "关闭");
  assert.equal(byKey.tunnel_idle_timeout_minutes.value, "20 分钟");
  assert.equal(byKey.auth_meta.value.includes("PIN 已配置(6位)"), true);
  assert.equal(byKey.auth_meta.value.includes("活动令牌 2"), true);
  const serialized = JSON.stringify(rows);
  assert.equal(serialized.includes("123456"), false);
  assert.equal(serialized.includes("SECRET_LOCAL_TOKEN"), false);
});

test("R38 markdown URL sanitizer and block parser are XSS-safe", () => {
  for (const unsafe of [
    "javascript:alert(1)",
    "JavaScript:alert(1)",
    " java\tscript:alert(1)",
    "%6aavascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "//evil.example/x",
    "http://example.com/\nSet-Cookie:x",
    "",
  ]) {
    assert.equal(sanitizeMarkdownUrl(unsafe), null, unsafe);
  }
  assert.equal(
    sanitizeMarkdownUrl("https://example.com/docs?a=1"),
    "https://example.com/docs?a=1"
  );
  assert.equal(
    sanitizeMarkdownUrl("http://127.0.0.1:28799/console"),
    "http://127.0.0.1:28799/console"
  );

  const malicious = [
    "# 路线图",
    "",
    "<script>alert(1)</script>",
    "",
    "[bad](javascript:alert(1)) [ok](https://example.com/doc)",
    "",
    "- 阶段一",
    "- 阶段二",
    "",
    "```js",
    "const x = '<img src=x onerror=alert(1)>';",
    "```",
    "",
    "| 里程碑 | 状态 |",
    "|---|---|",
    "| R38 | 完成 |",
  ].join("\n");
  const blocks = parseMarkdownBlocks(malicious);
  const types = blocks.map((block) => block.type);
  assert.equal(types.includes("heading"), true);
  assert.equal(types.includes("list"), true);
  assert.equal(types.includes("code"), true);
  assert.equal(types.includes("table"), true);
  assert.equal(types.includes("html"), false);

  const links = [];
  const visit = (tokens) => {
    for (const token of Array.isArray(tokens) ? tokens : []) {
      if (!token) continue;
      if (token.type === "link") links.push(token.href);
      if (Array.isArray(token.children)) visit(token.children);
    }
  };
  for (const block of blocks) {
    visit(block.inline);
    visit(block.items);
    visit(block.header);
    for (const row of block.rows || []) visit(row);
  }
  assert.equal(links.length, 1);
  assert.equal(links[0], "https://example.com/doc");

  const rawParagraph = flattenInline(parseInlineTokens("<img src=x onerror=alert(1)>"));
  assert.equal(rawParagraph, "<img src=x onerror=alert(1)>");
  const jsLinkTokens = parseInlineTokens("[bad](javascript:alert(1))");
  assert.equal(jsLinkTokens.some((token) => token.type === "link"), false);
  assert.equal(flattenInline(jsLinkTokens).includes("javascript:alert(1)"), true);

  const codeBlock = blocks.find((block) => block.type === "code");
  assert.equal(codeBlock.text.includes("<img src=x onerror=alert(1)>"), true);
});

test("R38 roadmap directory helpers filter docs without path escapes", () => {
  const files = [
    { rel_path: "docs/planning/roadmap.md", size_bytes: 10 },
    { rel_path: "docs/planning/stages/s1.md", size_bytes: 20 },
    { rel_path: "docs/planning/stages/deep/s2.md", size_bytes: 30 },
  ];
  assert.deepEqual(listDocDirectories(files), [
    "docs/planning",
    "docs/planning/stages",
    "docs/planning/stages/deep",
  ]);
  assert.equal(filterDocsByDirectory(files, "docs/planning/stages").length, 2);
  assert.equal(filterDocsByDirectory(files, "__all__").length, 3);
  assert.equal(docBasename("docs/planning/stages/s1.md"), "s1.md");
  assert.equal(docBasename("roadmap.md"), "roadmap.md");
  assert.deepEqual(listDocDirectories([]), []);
});

test("R38 panel HTML enforces static security and admin/session UI contract", () => {
  assert.equal(html.includes("innerHTML"), false);
  assert.equal(html.includes("dangerouslySetInnerHTML"), false);
  assert.equal(html.includes("eval("), false);
  assert.equal(html.includes("document.write"), false);
  assert.equal(html.includes("<iframe"), false);
  assert.equal(html.includes("outerHTML"), false);
  assert.equal(html.includes("insertAdjacentHTML"), false);
  assert.equal(html.includes("https://"), false);
  assert.equal(html.split("http://").length - 1, 1);
  assert.equal(html.includes("http://127.0.0.1:28799"), true);
  assert.equal(html.includes("Bearer "), false);
  assert.equal(html.includes("local_token"), false);
  assert.equal(html.includes("textContent"), true);

  for (const required of [
    'id="session-select"',
    'id="tab-detail"',
    'id="tab-plan"',
    'id="tab-roadmap"',
    'id="session-panel-detail"',
    'id="session-panel-plan"',
    'id="session-panel-roadmap"',
    "详细数据",
    "方案",
    "路线图",
    "管理台",
    "Kill Switch",
    'id="admin-summary-body"',
    'id="admin-whitelist-body"',
    'id="admin-audit-body"',
    'id="admin-perf-body"',
    'id="btn-kill-switch"',
    'id="btn-bridge-refresh"',
    'id="roadmap-dir-select"',
    'id="roadmap-doc-list"',
    'id="confirm-modal"',
    'id="btn-confirm-ok"',
    'id="btn-confirm-cancel"',
    'id="offline-banner"',
    "打开管理台",
    "createRequestGate",
    "validatePanelActionRequest",
    "sanitizeMarkdownUrl",
    "renderMarkdown",
    "appendInline",
    "requestPanelWrite",
    "confirmPanelWrite",
  ]) {
    assert.equal(html.includes(required), true, required);
  }
  assert.equal(html.indexOf('window.addEventListener("message"') < html.indexOf("initialize();"), true);
  assert.equal(html.includes('"ui/open-link"'), true);
  assert.equal(html.includes('"ui/notifications/initialized"'), true);
  assert.equal(html.includes("ui/notifications/tool-result"), true);
});
