export const R44_MEMORY_KINDS = ["req", "files", "idea", "plan", "exec", "decision"];

const MEMORY_KIND_LABELS = {
  req: "需求",
  files: "文件列表",
  idea: "想法",
  plan: "方案",
  exec: "执行日志",
  decision: "决策",
};

const LEAD_STATUS_LABELS = {
  RECEIVED: "已接收",
  CLASSIFIED: "已分级",
  QUEUED: "排队中",
  PENDING_USER_APPROVAL: "等待本地确认",
  REJECTED: "已拒绝",
  DISPATCHED: "已派发",
  RUNNING: "执行中",
  VERIFYING: "验证中",
  COMPLETED: "已完成",
  FAILED: "失败",
  TIMED_OUT: "超时",
  CANCELLED: "已取消",
  INTERRUPTED: "已中断",
};

const PERMISSION_TIER_LABELS = {
  T0: "T0 只读/白名单验证",
  T1: "T1 低风险改动",
  T2: "T2 需本地确认",
  T3: "T3 高危拦截",
};

export function memoryKindLabel(kind) {
  const key = String(kind || "");
  return MEMORY_KIND_LABELS[key] || String(kind || "未知");
}

export function leadStatusLabel(status) {
  const key = String(status || "").toUpperCase();
  return LEAD_STATUS_LABELS[key] || String(status || "UNKNOWN");
}

export function permissionTierLabel(tier) {
  const key = String(tier || "").toUpperCase();
  return PERMISSION_TIER_LABELS[key] || String(tier || "未知");
}

export function utf8ByteLength(text) {
  return new TextEncoder().encode(String(text || "")).length;
}

function asString(value) {
  return value === undefined || value === null ? "" : String(value);
}

function asNumber(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && n !== 0 ? n : fallback;
}

function truncateUtf8(text, maxBytes) {
  if (utf8ByteLength(text) <= maxBytes) return text;
  const suffix = "...";
  const budget = maxBytes - utf8ByteLength(suffix);
  const encoder = new TextEncoder();
  let used = 0;
  let out = "";
  for (const ch of text) {
    const size = encoder.encode(ch).length;
    if (used + size > budget) break;
    out += ch;
    used += size;
  }
  return out + suffix;
}

export function formatMemoryIndexView(raw) {
  const input = raw || {};
  const content = typeof input.content === "string" ? input.content : "";
  return {
    ok: input.ok !== false,
    workspace_id: asString(input.workspace_id),
    rel_path: asString(input.rel_path) || ".agent/memory/00_INDEX.md",
    size_bytes: asNumber(input.size_bytes, utf8ByteLength(content)),
    max_bytes: asNumber(input.max_bytes, 4096),
    content,
    preview: content.slice(0, 4000),
  };
}

export function formatMemoryDocList(raw) {
  const input = raw || {};
  const docs = Array.isArray(input.docs) ? input.docs : [];
  return docs.map((doc) => {
    const d = doc || {};
    const kind = asString(d.kind);
    return {
      doc_id: asString(d.doc_id),
      session_code: asString(d.session_code),
      kind,
      kind_label: memoryKindLabel(kind),
      title: asString(d.title),
      summary: asString(d.summary),
      status: asString(d.status),
      rel_path: asString(d.rel_path),
      est_tokens: Number(d.est_tokens) || 0,
      updated_at: asString(d.updated_at),
    };
  });
}

export function buildMemoryReadView(raw) {
  const input = raw || {};
  const kind = asString(input.kind);
  return {
    ok: input.ok !== false,
    doc_id: asString(input.doc_id),
    title: asString(input.title),
    kind,
    kind_label: memoryKindLabel(kind),
    start_line: Number(input.start_line) || 1,
    end_line: Number(input.end_line) || (Number(input.total_lines) || 1),
    total_lines: Number(input.total_lines) || 0,
    truncated: Boolean(input.truncated),
    est_tokens: Number(input.est_tokens) || 0,
    content: typeof input.content === "string" ? input.content : "",
  };
}

export function buildLeadConfirmCard(command) {
  const cmd = command || {};
  const payload = cmd.payload || {};
  const commandId = asString(cmd.command_id);
  const commandKind = asString(cmd.command_kind || cmd.kind);
  const summary = asString(cmd.summary);
  const instruction = asString(
    payload.instruction_body || payload.instruction || cmd.instruction_body || cmd.instruction,
  );
  const tier = asString(cmd.permission_tier || cmd.tier || "T0").toUpperCase() || "T0";
  const status = asString(cmd.status).toUpperCase();
  const rawFiles = cmd.allowed_files ?? payload.allowed_files;
  const files = Array.isArray(rawFiles) ? rawFiles.map((f) => asString(f)) : [];
  const maxChanged = cmd.max_changed_lines ?? payload.max_changed_lines;
  const verifyCmdId = asString(payload.verify_cmd_id || cmd.verify_cmd_id);
  const confirmed = Boolean(cmd.user_confirmed);
  const requiresConfirm = status === "PENDING_USER_APPROVAL";
  return {
    command_id: commandId,
    command_kind: commandKind,
    summary,
    instruction,
    tier,
    tier_label: permissionTierLabel(tier),
    status,
    status_label: leadStatusLabel(status),
    files,
    files_count: files.length,
    max_changed_lines: Number(maxChanged) || 0,
    verify_label: verifyCmdId,
    confirmed,
    requires_confirm: requiresConfirm,
    can_confirm: requiresConfirm && !confirmed,
    can_reject: requiresConfirm && !confirmed,
    title: requiresConfirm
      ? `等待本地确认：${summary || commandId}`
      : `命令 ${commandId}（${leadStatusLabel(status)}）`,
  };
}

export function deriveLeadControlButtons(control) {
  const input = control || {};
  const owner = asString(input.control_owner) || "gemini";
  const manual = owner === "local_user";
  const killSwitch = Boolean(input.paused_writes);
  const paused = Boolean(input.paused);
  return [
    {
      id: "lead_pause",
      action: "lead_pause",
      label: "暂停自动执行",
      enabled: !paused && !killSwitch,
      danger: false,
    },
    {
      id: "lead_resume",
      action: "lead_resume",
      label: "恢复自动执行",
      enabled: paused && !killSwitch,
      danger: false,
    },
    {
      id: "lead_takeover",
      action: "lead_takeover",
      label: "人工接管",
      enabled: !manual,
      danger: false,
    },
    {
      id: "lead_handback",
      action: "lead_handback",
      label: "交还 Gemini",
      enabled: manual,
      danger: false,
    },
    {
      id: "lead_stop",
      action: "lead_stop",
      label: "急停",
      enabled: true,
      danger: true,
    },
  ];
}

export function summarizeLeadCommands(raw) {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw && raw.commands) ? raw.commands : [];
  return list.map((row) => {
    const cmd = row || {};
    const payload = cmd.payload || {};
    const rawFiles = cmd.allowed_files ?? payload.allowed_files;
    const files = Array.isArray(rawFiles) ? rawFiles.map((f) => asString(f)) : [];
    const tier = asString(cmd.permission_tier || cmd.tier || "T0").toUpperCase() || "T0";
    const status = asString(cmd.status).toUpperCase();
    return {
      command_id: asString(cmd.command_id),
      command_kind: asString(cmd.command_kind || cmd.kind),
      summary: asString(cmd.summary),
      status,
      status_label: leadStatusLabel(status),
      tier,
      tier_label: permissionTierLabel(tier),
      user_confirmed: Boolean(cmd.user_confirmed),
      files,
      error_code: asString(cmd.error_code),
      updated_at: asString(cmd.updated_at),
    };
  });
}

export function formatLeadReceipt(receipt) {
  const r = receipt || {};
  const status = asString(r.status).toUpperCase() || "-";
  const command = asString(r.command_id || r.command) || "-";
  const tier = (asString(r.permission_tier || r.tier).toUpperCase()) || "-";
  const auth = asString(r.auth_status || r.authorization || r.auth) || "-";
  const exit =
    r.exit_code === undefined || r.exit_code === null || r.exit_code === ""
      ? "-"
      : String(r.exit_code);
  const rawFiles = r.files ?? r.allowed_files;
  const files = Array.isArray(rawFiles) ? rawFiles.map((f) => asString(f)).filter(Boolean) : [];
  const filesPart = files.length > 0 ? `${files.length}:${files.join(",")}` : "0";
  const diff = asString(r.diff_stat || r.diff) || "-";
  const verify = asString(r.verify_summary || r.verify) || "-";
  const execDoc = asString(r.exec_doc || r.exec_doc_id) || "-";
  const error = asString(r.error_code || r.error) || "-";
  const line =
    `status=${status} | command=${command} | tier=${tier} | auth=${auth} | exit=${exit} | ` +
    `files=${filesPart} | diff=${diff} | verify=${verify} | exec_doc=${execDoc} | error=${error}`;
  return truncateUtf8(line, 600);
}
