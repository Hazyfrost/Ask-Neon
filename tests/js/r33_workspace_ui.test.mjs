import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  basenameOfPath,
  normalizeWorkspaceInfo,
  workspaceConfirmModel,
  workspaceErrorToast,
  workspaceStatusLabel,
  workspaceSuccessToast,
} from "../../ui/overlay/src/workspace_whitelist.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const mainSrc = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");
const orbPy = fs.readFileSync(path.join(root, "ui/orb_widget.py"), "utf8");
const appPy = fs.readFileSync(path.join(root, "ui/app.py"), "utf8");

test("R33 workspace view model covers statuses, disabled reasons, and offline mode", () => {
  const allowed = normalizeWorkspaceInfo({
    path: "C:\\work\\repo",
    status: "allowed",
    allowed: true,
    can_add: false,
  });
  assert.equal(allowed.label, "已放行");
  assert.equal(allowed.actionLabel, "已在白名单");
  assert.equal(allowed.canConfirm, false);
  assert.equal(allowed.basename, "repo");
  assert.match(allowed.disabledReason, /已在白名单/);

  const canAdd = normalizeWorkspaceInfo({
    path: "C:\\work\\other",
    status: "can_add",
    can_add: true,
  });
  assert.equal(canAdd.label, "可加入");
  assert.equal(canAdd.canConfirm, true);
  assert.equal(canAdd.actionLabel, "将当前工作区加入白名单");
  assert.equal(canAdd.disabledReason, "");

  const missing = normalizeWorkspaceInfo({
    path: "C:\\gone",
    status: "path_missing",
    can_add: false,
    reason_message: "目录不存在",
  });
  assert.equal(missing.label, "路径不存在");
  assert.equal(missing.canConfirm, false);
  assert.match(missing.disabledReason, /目录不存在/);

  const unbound = normalizeWorkspaceInfo(null);
  assert.equal(unbound.label, "未绑定目录");
  assert.equal(unbound.path, null);
  assert.equal(unbound.canConfirm, false);

  const tooBroad = normalizeWorkspaceInfo({
    path: "C:\\",
    status: "can_add",
    can_add: false,
    reason_code: "WORKSPACE_TOO_BROAD",
    reason_message: "目录范围过大",
  });
  assert.equal(tooBroad.label, "不可加入");
  assert.equal(tooBroad.canConfirm, false);
  assert.match(tooBroad.disabledReason, /范围过大/);

  const offline = normalizeWorkspaceInfo(
    { path: "C:\\work\\other", status: "can_add", can_add: true },
    { connected: false },
  );
  assert.equal(offline.status, "offline");
  assert.equal(offline.label, "服务离线");
  assert.equal(offline.canConfirm, false);
  assert.match(offline.disabledReason, /离线/);
  assert.equal(workspaceStatusLabel("allowed"), "已放行");
  assert.equal(basenameOfPath("C:\\a\\b\\"), "b");
});

test("R33 confirmation, success and error feedback are explicit and include error codes", () => {
  const confirm = workspaceConfirmModel({ path: "C:\\work\\repo" });
  assert.equal(confirm.title, "将当前工作区加入白名单");
  assert.equal(confirm.path, "C:\\work\\repo");
  assert.equal(confirm.basename, "repo");
  assert.match(confirm.note, /脱敏/);
  assert.equal(workspaceSuccessToast({ path: "C:\\work\\repo" }), "已放行 repo，白名单已热更新");
  assert.match(workspaceErrorToast("WORKSPACE_PATH_MISSING", "missing"), /目录不存在/);
  assert.match(workspaceErrorToast("WORKSPACE_PATH_MISSING", "missing"), /WORKSPACE_PATH_MISSING/);
  assert.match(workspaceErrorToast("KILL_SWITCH_ACTIVE", "paused"), /Kill Switch/);
  assert.match(workspaceErrorToast("WORKSPACE_ALREADY_ALLOWED", "dup"), /已在白名单/);
  assert.match(workspaceErrorToast("WORKSPACE_PATH_MISMATCH", "changed"), /路径已变化/);
});

test("R33 overlay wires orb menu, panel chip, confirm modal, and ack feedback", () => {
  assert.match(mainSrc, /from "\.\/workspace_whitelist\.mjs"/);
  assert.match(mainSrc, /workspace_info: msg\.workspace_info/);
  assert.match(mainSrc, /type === "workspace_status_changed"/);
  assert.match(mainSrc, /runAction\("get_workspace_info"\)/);
  assert.match(mainSrc, /data-action="workspace-add-current"/);
  assert.match(mainSrc, /data-action="workspace-add-current-panel"/);
  assert.match(mainSrc, /data-r33-confirm="true"/);
  assert.match(mainSrc, /data-r33-confirm-path="true"/);
  assert.match(mainSrc, /expected_workspace_path: path/);
  assert.match(mainSrc, /user_confirmed: true/);
  assert.match(mainSrc, /workspaceErrorToast\(msg\.error, msg\.message\)/);
  assert.match(mainSrc, /workspaceSuccessToast\(info\)/);
  assert.match(mainSrc, /服务离线|离线/);
  assert.ok(bundle.includes("workspace_add_current"), "built bundle should include R33 action");
  assert.ok(bundle.includes("workspace-add-current"), "built bundle should include R33 UI entry");
});

test("R33 legacy Qt orb exposes workspace state, confirmation, and local header", () => {
  assert.match(orbPy, /workspace_add_current_requested = Signal\(\)/);
  assert.match(orbPy, /def set_workspace_info\(/);
  assert.match(orbPy, /setData\("workspace_add_current"\)/);
  assert.match(orbPy, /当前工作区/);
  assert.match(orbPy, /已放行/);
  assert.match(orbPy, /服务离线/);
  assert.match(appPy, /workspace_add_current_requested\.connect\(self\._handle_workspace_add_current\)/);
  assert.match(appPy, /def _handle_workspace_add_current\(/);
  assert.match(appPy, /QMessageBox\(self\.orb\)/);
  assert.match(appPy, /setInformativeText\(f"\{path\}/);
  assert.match(appPy, /"\/api\/workspaces\/add-current"/);
  assert.match(appPy, /"X-Advisor-Local-UI": "qt-orb"/);
  assert.match(appPy, /"user_confirmed": True/);
  assert.match(appPy, /已放行 \{name\}，白名单已热更新/);
});
