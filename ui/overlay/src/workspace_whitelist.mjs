export const WORKSPACE_STATUS_LABELS = {
  allowed: "已放行",
  can_add: "可加入",
  path_missing: "路径不存在",
  unbound: "未绑定目录",
  offline: "服务离线",
};

export const WORKSPACE_ERROR_LABELS = {
  LOCAL_CONFIRM_REQUIRED: "需要本地点击确认后才能加入白名单",
  LOCAL_UI_REQUIRED: "仅允许本地界面发起该操作",
  KILL_SWITCH_ACTIVE: "Kill Switch 已开启，暂不能修改白名单",
  WORKSPACE_UNBOUND: "当前会话未绑定工作区目录",
  WORKSPACE_PATH_MISMATCH: "工作区路径已变化，请刷新后重试",
  WORKSPACE_PATH_MISSING: "当前会话工作区目录不存在",
  WORKSPACE_TOO_BROAD: "目录范围过大，拒绝加入白名单",
  WORKSPACE_ALREADY_ALLOWED: "该目录已在白名单中",
  WORKSPACE_EXISTS: "该目录已在白名单中",
  CONFIG_PERSIST_FAILED: "配置保存失败，请重试",
};

export function basenameOfPath(value) {
  const text = String(value || "").trim().replace(/[\\/]+$/, "");
  if (!text) return "";
  const parts = text.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : text;
}

export function workspaceStatusLabel(status) {
  return WORKSPACE_STATUS_LABELS[status] || WORKSPACE_STATUS_LABELS.unbound;
}

export function normalizeWorkspaceInfo(raw, { connected = true } = {}) {
  const source = raw && typeof raw === "object" ? raw : {};
  const path = typeof source.path === "string" && source.path.trim() ? source.path.trim() : null;
  const basename = basenameOfPath(path);
  const rawStatus = typeof source.status === "string" ? source.status : "unbound";
  const base = {
    path,
    basename,
    source: source.source || "none",
    status: rawStatus,
    allowed: Boolean(source.allowed),
    can_add: Boolean(source.can_add),
    exists: Boolean(source.exists),
    reason_code: source.reason_code || null,
    reason_message: source.reason_message || "",
    last_rejected_at: source.last_rejected_at || null,
  };

  if (connected === false) {
    return {
      ...base,
      status: "offline",
      allowed: base.allowed,
      can_add: false,
      canConfirm: false,
      label: workspaceStatusLabel("offline"),
      actionLabel: "服务离线，无法加入白名单",
      disabledReason: "Daemon 离线，恢复连接后可重试",
      detail: path ? `目录：${path}` : "等待服务恢复连接",
    };
  }

  if (base.status === "allowed" || base.allowed) {
    return {
      ...base,
      status: "allowed",
      allowed: true,
      can_add: false,
      canConfirm: false,
      label: workspaceStatusLabel("allowed"),
      actionLabel: "已在白名单",
      disabledReason: "当前工作区已在白名单中",
      detail: path || "",
    };
  }

  if (base.status === "path_missing") {
    return {
      ...base,
      can_add: false,
      canConfirm: false,
      label: workspaceStatusLabel("path_missing"),
      actionLabel: "路径不存在，无法加入白名单",
      disabledReason: base.reason_message || "当前会话绑定的工作区目录不存在",
      detail: path || "",
    };
  }

  if (base.status === "can_add" && base.can_add) {
    return {
      ...base,
      canConfirm: true,
      label: workspaceStatusLabel("can_add"),
      actionLabel: "将当前工作区加入白名单",
      disabledReason: "",
      detail: path || "",
    };
  }

  if (base.status === "can_add" && !base.can_add) {
    return {
      ...base,
      canConfirm: false,
      label: "不可加入",
      actionLabel: "目录不可加入白名单",
      disabledReason: base.reason_message || "该目录不允许加入白名单",
      detail: path || "",
    };
  }

  return {
    ...base,
    status: "unbound",
    can_add: false,
    canConfirm: false,
    label: workspaceStatusLabel("unbound"),
    actionLabel: "未绑定工作区",
    disabledReason: base.reason_message || "当前会话未绑定工作区目录",
    detail: "",
  };
}

export function workspaceConfirmModel(info) {
  const path = info && typeof info.path === "string" ? info.path.trim() : "";
  return {
    title: "将当前工作区加入白名单",
    path,
    basename: basenameOfPath(path),
    note: "仅开放受控读取与审阅，脱敏与安全路径规则保持生效",
    confirmLabel: "确认加入",
    cancelLabel: "取消",
  };
}

export function workspaceSuccessToast(rawInfo) {
  const info = rawInfo && typeof rawInfo === "object" ? rawInfo : {};
  const name = basenameOfPath(info.path) || "当前工作区";
  return `已放行 ${name}，白名单已热更新`;
}

export function workspaceErrorToast(code, message) {
  const key = String(code || "UNKNOWN_ERROR").trim() || "UNKNOWN_ERROR";
  const label = WORKSPACE_ERROR_LABELS[key] || String(message || "加入白名单失败");
  return `${label}（${key}）`;
}
