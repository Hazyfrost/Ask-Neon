import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  R44_MEMORY_KINDS,
  memoryKindLabel,
  leadStatusLabel,
  permissionTierLabel,
  utf8ByteLength,
  formatMemoryIndexView,
  formatMemoryDocList,
  buildMemoryReadView,
  buildLeadConfirmCard,
  deriveLeadControlButtons,
  summarizeLeadCommands,
  formatLeadReceipt,
} from "../../ui/overlay/src/r43_r44_logic.mjs";
import { CLIENT_BUNDLE_VERSION } from "../../ui/overlay/src/bundle_version.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");

test("logic: r43 memory kind and labels", () => {
  assert.deepEqual(R44_MEMORY_KINDS, ["req", "files", "idea", "plan", "exec", "decision"]);
  assert.equal(memoryKindLabel("req"), "需求");
  assert.equal(memoryKindLabel("files"), "文件列表");
  assert.equal(memoryKindLabel("idea"), "想法");
  assert.equal(memoryKindLabel("plan"), "方案");
  assert.equal(memoryKindLabel("exec"), "执行日志");
  assert.equal(memoryKindLabel("decision"), "决策");
  assert.equal(memoryKindLabel("unknown_kind"), "unknown_kind");
  assert.equal(memoryKindLabel(""), "未知");

  const expectedStatuses = {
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
  for (const [status, label] of Object.entries(expectedStatuses)) {
    assert.equal(leadStatusLabel(status), label);
    assert.equal(leadStatusLabel(status.toLowerCase()), label);
  }
  assert.equal(leadStatusLabel("weird"), "weird");
  assert.equal(leadStatusLabel(""), "UNKNOWN");

  assert.equal(permissionTierLabel("T0"), "T0 只读/白名单验证");
  assert.equal(permissionTierLabel("T1"), "T1 低风险改动");
  assert.equal(permissionTierLabel("T2"), "T2 需本地确认");
  assert.equal(permissionTierLabel("T3"), "T3 高危拦截");
  assert.equal(permissionTierLabel("T9"), "T9");
  assert.equal(permissionTierLabel(""), "未知");
});

test("logic: r43 memory index list and read view models", () => {
  const content = "line1\nline2\n";
  const index = formatMemoryIndexView({
    workspace_id: "ws1",
    size_bytes: 12,
    max_bytes: 8192,
    content,
  });
  assert.equal(index.ok, true);
  assert.equal(index.workspace_id, "ws1");
  assert.equal(index.rel_path, ".agent/memory/00_INDEX.md");
  assert.equal(index.size_bytes, 12);
  assert.equal(index.max_bytes, 8192);
  assert.equal(index.content, content);
  assert.equal(index.preview, content.slice(0, 4000));

  const defaults = formatMemoryIndexView({});
  assert.equal(defaults.size_bytes, 0);
  assert.equal(defaults.max_bytes, 4096);
  assert.equal(defaults.content, "");
  assert.equal(formatMemoryIndexView({ ok: false }).ok, false);

  const docs = formatMemoryDocList({
    docs: [
      {
        doc_id: "d1",
        session_code: "S1",
        kind: "plan",
        title: "Plan A",
        summary: "sum",
        status: "active",
        rel_path: "docs/plan.md",
        est_tokens: 42,
        updated_at: "2026-01-01",
      },
      null,
    ],
  });
  assert.equal(docs.length, 2);
  assert.equal(docs[0].kind_label, "方案");
  assert.equal(docs[0].est_tokens, 42);
  assert.equal(docs[1].doc_id, "");
  assert.equal(docs[1].est_tokens, 0);
  assert.equal(docs[1].kind_label, "未知");
  assert.deepEqual(formatMemoryDocList({}), []);

  const read = buildMemoryReadView({
    doc_id: "d1",
    title: "T",
    kind: "exec",
    start_line: 5,
    end_line: 10,
    total_lines: 20,
    truncated: true,
    est_tokens: 7,
    content: "hello",
  });
  assert.equal(read.kind_label, "执行日志");
  assert.equal(read.start_line, 5);
  assert.equal(read.end_line, 10);
  assert.equal(read.total_lines, 20);
  assert.equal(read.truncated, true);
  assert.equal(read.est_tokens, 7);
  assert.equal(read.content, "hello");

  const readDefaults = buildMemoryReadView({});
  assert.equal(readDefaults.ok, true);
  assert.equal(readDefaults.start_line, 1);
  assert.equal(readDefaults.end_line, 1);
  assert.equal(readDefaults.total_lines, 0);
  assert.equal(readDefaults.truncated, false);
  assert.equal(readDefaults.content, "");
  assert.equal(buildMemoryReadView({ total_lines: 33 }).end_line, 33);
});

test("logic: r44 confirm card for T2 pending vs T0/T3", () => {
  const pending = buildLeadConfirmCard({
    command_id: "cmd-1",
    command_kind: "edit",
    summary: "修改两个文件",
    permission_tier: "t2",
    status: "pending_user_approval",
    user_confirmed: false,
    allowed_files: ["daemon/x.py", "tests/x.py"],
    payload: { verify_cmd_id: "v1", max_changed_lines: 50, instruction_body: "do it" },
  });
  assert.equal(pending.requires_confirm, true);
  assert.equal(pending.can_confirm, true);
  assert.equal(pending.can_reject, true);
  assert.equal(pending.files_count, 2);
  assert.equal(pending.tier, "T2");
  assert.ok(pending.tier_label.includes("T2"));
  assert.ok(pending.title.includes("等待本地确认"));
  assert.equal(pending.confirmed, false);
  assert.equal(pending.instruction, "do it");
  assert.equal(pending.max_changed_lines, 50);
  assert.equal(pending.verify_label, "v1");
  assert.equal(pending.status_label, "等待本地确认");

  const queued = buildLeadConfirmCard({
    command_id: "cmd-2",
    status: "queued",
    user_confirmed: true,
    tier: "t0",
  });
  assert.equal(queued.requires_confirm, false);
  assert.equal(queued.can_confirm, false);
  assert.equal(queued.tier, "T0");
  assert.equal(queued.confirmed, true);
  assert.ok(queued.title.includes("cmd-2"));

  const rejected = buildLeadConfirmCard({
    command_id: "cmd-3",
    status: "REJECTED",
    permission_tier: "T3",
  });
  assert.equal(rejected.can_confirm, false);
  assert.equal(rejected.can_reject, false);
  assert.equal(rejected.tier, "T3");
  assert.ok(rejected.tier_label.includes("T3"));

  const fallback = buildLeadConfirmCard({
    command_id: "cmd-4",
    kind: "edit",
    status: "PENDING_USER_APPROVAL",
    payload: {
      allowed_files: ["a.py"],
      instruction: "fallback instr",
      max_changed_lines: 12,
      verify_cmd_id: "v2",
    },
  });
  assert.equal(fallback.command_kind, "edit");
  assert.deepEqual(fallback.files, ["a.py"]);
  assert.equal(fallback.files_count, 1);
  assert.equal(fallback.instruction, "fallback instr");
  assert.equal(fallback.max_changed_lines, 12);
  assert.equal(fallback.verify_label, "v2");
  assert.equal(fallback.tier, "T0");
});

test("logic: r44 control buttons pause takeover handback stop states", () => {
  const byId = (buttons) => Object.fromEntries(buttons.map((b) => [b.id, b]));

  const base = deriveLeadControlButtons({ paused: false, control_owner: "gemini", paused_writes: false });
  const b = byId(base);
  assert.equal(base.length, 5);
  assert.equal(b.lead_pause.enabled, true);
  assert.equal(b.lead_pause.action, "lead_pause");
  assert.equal(b.lead_resume.enabled, false);
  assert.equal(b.lead_takeover.enabled, true);
  assert.equal(b.lead_handback.enabled, false);
  assert.equal(b.lead_stop.enabled, true);
  assert.equal(b.lead_stop.danger, true);
  assert.equal(b.lead_stop.action, "lead_stop");
  assert.equal(b.lead_pause.danger, false);

  const paused = byId(deriveLeadControlButtons({ paused: true }));
  assert.equal(paused.lead_pause.enabled, false);
  assert.equal(paused.lead_resume.enabled, true);
  assert.equal(paused.lead_takeover.enabled, true);

  const manual = byId(deriveLeadControlButtons({ control_owner: "local_user" }));
  assert.equal(manual.lead_takeover.enabled, false);
  assert.equal(manual.lead_handback.enabled, true);

  const kill = byId(
    deriveLeadControlButtons({ paused: true, control_owner: "local_user", paused_writes: true }),
  );
  assert.equal(kill.lead_pause.enabled, false);
  assert.equal(kill.lead_resume.enabled, false);
  assert.equal(kill.lead_stop.enabled, true);
  assert.equal(kill.lead_stop.danger, true);
});

test("logic: r44 command summaries and compact receipt", () => {
  const rows = [
    {
      command_id: "c1",
      command_kind: "edit",
      summary: "edit files",
      status: "completed",
      permission_tier: "t1",
      user_confirmed: 1,
      allowed_files: ["a.py"],
      updated_at: "now",
    },
    {
      command_id: "c2",
      status: "failed",
      payload: { allowed_files: ["b.py", "c.py"] },
      error_code: "E_BOOM",
    },
  ];
  const fromObj = summarizeLeadCommands({ commands: rows });
  assert.equal(fromObj.length, 2);
  assert.equal(fromObj[0].status_label, "已完成");
  assert.equal(fromObj[0].tier, "T1");
  assert.ok(fromObj[0].tier_label.includes("T1"));
  assert.equal(fromObj[0].user_confirmed, true);
  assert.deepEqual(fromObj[0].files, ["a.py"]);
  assert.equal(fromObj[0].updated_at, "now");
  assert.equal(fromObj[1].tier, "T0");
  assert.deepEqual(fromObj[1].files, ["b.py", "c.py"]);
  assert.equal(fromObj[1].error_code, "E_BOOM");

  const fromArr = summarizeLeadCommands(rows);
  assert.deepEqual(fromArr, fromObj);
  assert.deepEqual(summarizeLeadCommands(null), []);

  const receipt = formatLeadReceipt({
    status: "COMPLETED",
    command_id: "c1",
    tier: "t2",
    exit_code: 0,
    files: ["a.py", "b.py"],
    diff_stat: "+1 -2",
    verify_summary: "ok",
    exec_doc: "d9",
  });
  assert.ok(receipt.includes("status=COMPLETED"));
  assert.ok(receipt.includes("command=c1"));
  assert.ok(receipt.includes("tier=T2"));
  assert.ok(receipt.includes("exec_doc=d9"));
  assert.ok(receipt.includes("files=2:a.py,b.py"));
  assert.ok(receipt.includes("exit=0"));

  const sparse = formatLeadReceipt({});
  assert.ok(sparse.includes("status=-"));
  assert.ok(sparse.includes("command=-"));

  const huge = formatLeadReceipt({
    status: "COMPLETED",
    command_id: "c-long",
    tier: "T2",
    files: Array.from({ length: 100 }, (_, i) => `dir/file_${i}.py`),
    diff_stat: "x".repeat(400),
    verify_summary: "y".repeat(600),
  });
  assert.ok(utf8ByteLength(huge) <= 600);
  assert.ok(huge.endsWith("..."));
});

test("ui: r43 r44 source markers present", () => {
  const mainJsx = fs.readFileSync(path.join(root, "ui/overlay/src/main.jsx"), "utf8");
  for (const marker of [
    "./r43_r44_logic.mjs",
    "data-r44-control-bar",
    "data-r44-memory-panel",
    "data-r44-confirm-card",
    "lead_status",
    "lead_confirm",
    "lead_reject",
    "lead_memory_index",
    "lead_memory_read",
    "lead_pause",
    "lead_resume",
    "lead_takeover",
    "lead_handback",
    "lead_stop",
  ]) {
    assert.ok(mainJsx.includes(marker), `main.jsx missing ${marker}`);
  }

  const html = fs.readFileSync(path.join(root, "mcp_bridge/advisor_app.html"), "utf8");
  for (const marker of [
    "r44-panel",
    "r44-status-line",
    "r44-command-list",
    "r44-memory-list",
    "r44-memory-body",
    "btn-r44-refresh",
    "btn-r44-pause",
    "btn-r44-takeover",
    "btn-r44-stop",
    "btn-r44-memory-refresh",
    "advisor_lead_command",
  ]) {
    assert.ok(html.includes(marker), `advisor_app.html missing ${marker}`);
  }
  // The panel calls tools the model can call too, so it must not offer these.
  for (const decision of ["lead_confirm", "lead_resume", "lead_handback", "user_confirmed: true"]) {
    assert.ok(!html.includes(decision), `advisor_app.html still offers ${decision}`);
  }

  const serverPy = fs.readFileSync(path.join(root, "mcp_bridge/server.py"), "utf8");
  for (const marker of ["advisor_lead_command", "advisor_memory_doc"]) {
    assert.ok(serverPy.includes(marker), `server.py missing ${marker}`);
  }

  const daemonPy = fs.readFileSync(path.join(root, "daemon/main.py"), "utf8");
  for (const marker of ["overlay_lead_action", "lead_memory_index", "lead_confirm"]) {
    assert.ok(daemonPy.includes(marker), `daemon/main.py missing ${marker}`);
  }
});

test("ui: advisor app html csp invariants", () => {
  const html = fs.readFileSync(path.join(root, "mcp_bridge/advisor_app.html"), "utf8");
  assert.ok(!html.includes("innerHTML"));
  assert.ok(!html.includes("eval("));
  assert.ok(!html.includes("document.write"));
  assert.ok(!html.includes("https://"));
  assert.equal(html.split("http://").length - 1, 1);
  assert.ok(html.includes("advisor_app_action"));
  assert.ok(html.includes("ui/open-link"));
  assert.ok(html.includes("textContent"));
});

test("ui: bundle version and built markers", () => {
  const manifest = JSON.parse(
    fs.readFileSync(path.join(root, "daemon/static/overlay/manifest.json"), "utf8"),
  );
  assert.equal(manifest.bundle_version, CLIENT_BUNDLE_VERSION);

  const bundle = fs.readFileSync(path.join(root, "daemon/static/overlay/bundle.js"), "utf8");
  for (const marker of ["data-r44-control-bar", "data-r44-memory-panel", "data-r44-confirm-card"]) {
    assert.ok(bundle.includes(marker), `bundle.js missing ${marker}`);
  }

  const mainJsxPath = path.join(root, "ui/overlay/src/main.jsx");
  const bundlePath = path.join(root, "daemon/static/overlay/bundle.js");
  assert.ok(fs.statSync(mainJsxPath).size > 0);
  assert.ok(fs.statSync(bundlePath).size > 0);
});
