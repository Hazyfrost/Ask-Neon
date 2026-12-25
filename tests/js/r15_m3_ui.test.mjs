import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  LOOP_POLICY_MODES,
  LOOP_EVENT_FILTER_TYPES,
  formatLoopPolicyChip,
  buildLoopTimelineQuery,
  buildLoopEventsUrl,
  summarizeLoopMetrics,
  formatLoopBlindReviewBadge,
  buildLoopGCPreview,
  buildLoopM3ViewModel,
} from "../../ui/overlay/src/overlay_logic.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const mainJsx = fs.readFileSync(
  path.join(__dirname, "..", "..", "ui", "overlay", "src", "main.jsx"),
  "utf8"
);

test("policy chip defaults to manual and marks second confirmation requirement", () => {
  const chip = formatLoopPolicyChip(null);
  assert.equal(chip.mode, "manual");
  assert.equal(chip.is_auto, false);
  assert.equal(chip.next_mode, "auto_low_risk_a");
  assert.equal(chip.requires_confirmation, true);
  assert.equal(chip.label, "人工确认模式");
  assert.match(chip.confirm_text, /二次确认/);
  assert.match(chip.confirm_text, /user_confirmed=true/);
});

test("policy chip reports auto mode, config state and consecutive count", () => {
  const chip = formatLoopPolicyChip({
    auto_policy_mode: "auto_low_risk_a",
    auto_policy_enabled: true,
    auto_consecutive_count: 1,
    auto_policy_limits: { max_consecutive: 2 },
  });
  assert.equal(chip.mode, "auto_low_risk_a");
  assert.equal(chip.is_auto, true);
  assert.equal(chip.enabled, true);
  assert.equal(chip.tone, "yellow");
  assert.equal(chip.next_mode, "manual");
  assert.match(chip.label, /半自动 Mode A/);
  assert.match(chip.label, /配置已开/);
  assert.match(chip.label, /1\/2/);

  const disabled = formatLoopPolicyChip({
    policy: { auto_policy_mode: "auto_low_risk_a", auto_policy_enabled: false },
  });
  assert.equal(disabled.enabled, false);
  assert.equal(disabled.tone, "idle");
  assert.match(disabled.label, /配置关闭/);
  assert.deepEqual(LOOP_POLICY_MODES, ["manual", "auto_low_risk_a"]);
});

test("timeline query encodes filters and builds events URL", () => {
  const q = buildLoopTimelineQuery({
    event_type: "phase_accepted",
    actor: "user",
    phase_id: "ph 1",
    since_event_id: 5,
    limit: 5000,
  });
  assert.equal(q.params.event_type, "phase_accepted");
  assert.equal(q.params.actor, "user");
  assert.equal(q.params.phase_id, "ph 1");
  assert.equal(q.params.since_event_id, "5");
  assert.equal(q.params.limit, "1000");
  assert.equal(
    q.query,
    "event_type=phase_accepted&actor=user&phase_id=ph%201&since_event_id=5&limit=1000"
  );
  assert.equal(q.suffix, `?${q.query}`);
  assert.equal(
    buildLoopEventsUrl("loop 1", { event_type: "loop_gc_run", limit: 10 }),
    "/api/loops/loop%201/events?event_type=loop_gc_run&limit=10"
  );
  const empty = buildLoopTimelineQuery({});
  assert.equal(empty.query, "");
  assert.equal(empty.suffix, "");
  assert.equal(LOOP_EVENT_FILTER_TYPES.includes("order_auto_policy_denied"), true);
  assert.equal(LOOP_EVENT_FILTER_TYPES.includes("loop_gc_run"), true);
});

test("metrics summary formats local timings, retries and line counts", () => {
  const metrics = summarizeLoopMetrics({
    summary: {
      row_count: 2,
      seed_ms: 10,
      exec_ms: 20,
      verify_ms: 30,
      diff_gate_ms: 40,
      retry_count: 1,
      added_lines: 12,
      deleted_lines: 3,
      est_prompt_chars: 900,
    },
    total_duration_ms: 150,
  });
  assert.equal(metrics.total_ms, 100);
  assert.equal(metrics.total_duration_ms, 150);
  assert.match(metrics.text, /耗时 种子 10ms/);
  assert.match(metrics.text, /执行 20ms/);
  assert.match(metrics.text, /验证 30ms/);
  assert.match(metrics.text, /Diff Gate 40ms/);
  assert.match(metrics.text, /重试 1/);
  assert.match(metrics.text, /\+12\/-3 行/);

  const zero = summarizeLoopMetrics(null);
  assert.equal(zero.total_ms, 0);
  assert.match(zero.text, /重试 0/);
});

test("GC preview distinguishes dry-run preview from confirmed deletion", () => {
  const preview = buildLoopGCPreview({
    dry_run: true,
    candidates: [
      { kind: "shadow", id: "sh_old", path: "C:/tmp/sh" },
      { kind: "savepoint", id: "C:/tmp/sp/manifest.json", path: "C:/tmp/sp" },
    ],
    skipped_protected_count: 4,
    deleted_count: 0,
    reclaimed_bytes: 0,
    errors: [],
  });
  assert.equal(preview.show, true);
  assert.equal(preview.dry_run, true);
  assert.equal(preview.preview_only, true);
  assert.equal(preview.candidate_count, 2);
  assert.equal(preview.can_execute, true);
  assert.equal(preview.requires_confirmation, true);
  assert.equal(preview.requires_user_confirmation, false);
  assert.match(preview.label, /GC 预览：2 个候选（尚未删除）/);
  assert.match(preview.confirm_text, /二次确认/);
  assert.equal(preview.confirm_label, "确认执行真实删除");

  const done = buildLoopGCPreview({
    dry_run: false,
    candidates: [],
    deleted_count: 3,
    reclaimed_bytes: 2048,
    errors: [],
  });
  assert.equal(done.dry_run, false);
  assert.equal(done.can_execute, false);
  assert.match(done.label, /GC 已执行：删除 3 项，释放 2048 字节/);

  const empty = buildLoopGCPreview(null);
  assert.equal(empty.show, false);
});

test("blind review badge surfaces high-risk required, completed and degraded states", () => {
  const degraded = formatLoopBlindReviewBadge({
    risk_level: "high",
    blind_review_required: true,
    blind_review_warning: "已按 warn_only 降级",
  });
  assert.equal(degraded.show, true);
  assert.equal(degraded.required, true);
  assert.equal(degraded.degraded, true);
  assert.equal(degraded.completed, false);
  assert.equal(degraded.tone, "yellow");
  assert.match(degraded.label, /盲审降级/);
  assert.match(degraded.label, /人工新开会话/);
  assert.equal(degraded.show_degraded_warning, true);
  assert.match(degraded.warning, /warn_only/);

  const completed = formatLoopBlindReviewBadge({
    blind_review_required: true,
    blind_review_task_id: "task_blind_1",
    blind_review_session_id: "sess-blind",
  });
  assert.equal(completed.completed, true);
  assert.equal(completed.tone, "green");
  assert.match(completed.label, /盲审完成/);
  assert.equal(completed.task_id, "task_blind_1");
  assert.equal(completed.session_id, "sess-blind");

  const pending = formatLoopBlindReviewBadge({ risk_level: "high" });
  assert.equal(pending.show, true);
  assert.equal(pending.required, false);
  assert.equal(pending.tone, "yellow");
  assert.match(pending.label, /高风险盲审待完成/);

  const normal = formatLoopBlindReviewBadge({ risk_level: "low" });
  assert.equal(normal.show, false);
  assert.equal(normal.label, "未要求盲审");
});

test("M3 view model aggregates policy, timeline, metrics, GC and blind badge", () => {
  const vm = buildLoopM3ViewModel(
    {
      current_phase_id: "p1",
      phases: [
        {
          phase_id: "p1",
          state: "DIFF_GATE_PENDING",
          risk_level: "high",
          blind_review_required: true,
          blind_review_task_id: "task_blind_1",
          blind_review_session_id: "sess-blind",
        },
      ],
    },
    { auto_policy_mode: "manual", auto_policy_enabled: false },
    { summary: { row_count: 1, seed_ms: 2, exec_ms: 3 } },
    {
      events: [
        { event_id: 1, event_type: "order_confirmed" },
        { event_id: 2, event_type: "diff_gate_requested" },
      ],
    },
    { dry_run: true, candidates: [{ id: "c1" }] }
  );
  assert.equal(vm.policy_chip.mode, "manual");
  assert.equal(vm.timeline_count, 2);
  assert.equal(vm.timeline_events.length, 2);
  assert.equal(vm.metrics_summary.row_count, 1);
  assert.match(vm.metrics_summary.text, /种子 2ms/);
  assert.equal(vm.gc_modal.show, true);
  assert.equal(vm.gc_modal.candidate_count, 1);
  assert.equal(vm.blind_review_badge.completed, true);
  assert.equal(vm.blind_review_badge.tone, "green");
});

test("overlay main wires M3 policy confirm, timeline, metrics, GC modal and blind review", () => {
  for (const marker of [
    "data-loop-m3",
    "data-loop-policy-chip",
    "data-loop-policy-confirm",
    "data-loop-blind-badge",
    "data-loop-metrics-summary",
    "data-loop-timeline-query",
    "data-loop-gc-modal",
    "set_auto_policy",
    "auto_low_risk_a",
    "user_confirmed: true",
    "二次确认",
    "get_policy",
    "get_metrics",
    "get_events",
    "gc_preview",
    "run_gc",
    "trigger_blind_review",
    "blind_review_session_id",
  ]) {
    assert.equal(
      mainJsx.includes(marker),
      true,
      `main.jsx missing M3 marker: ${marker}`
    );
  }
  assert.match(mainJsx, /sendLoopCommand\("gc_preview", \{ dry_run: true \}\)/);
  assert.match(mainJsx, /sendLoopCommand\("run_gc", \{\s*dry_run: false,\s*user_confirmed: true,/);
});
