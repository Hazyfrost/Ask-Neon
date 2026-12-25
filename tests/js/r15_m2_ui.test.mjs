import test from "node:test";
import assert from "node:assert/strict";
import {
  LOOP_RECOVERY_ACTIONS,
  summarizeLoopL3,
  formatLoopStrategyBadge,
  buildLoopM2ViewModel,
} from "../../ui/overlay/src/overlay_logic.mjs";

test("strategy badge defaults to Mode B disabled with explicit reason", () => {
  const badge = formatLoopStrategyBadge({});
  assert.equal(badge.strategy, "inplace_savepoint");
  assert.equal(badge.mode_b_enabled, false);
  assert.equal(badge.strategy_label, "Savepoint 原地");
  assert.match(badge.label, /Savepoint/);
  assert.match(badge.label, /Mode B 关/);
  assert.match(badge.disabled_reason, /Mode B/);
});

test("strategy badge reports shadow_copy and Mode B enabled", () => {
  const badge = formatLoopStrategyBadge({
    workspace_strategy: "shadow_copy",
    mode_b_enabled: true,
    executor_profile: { mode_b_available: true },
  });
  assert.equal(badge.strategy, "shadow_copy");
  assert.equal(badge.strategy_label, "Shadow 沙箱");
  assert.equal(badge.mode_b_enabled, true);
  assert.equal(badge.mode_b_available, true);
  assert.equal(badge.disabled_reason, "");
  assert.match(badge.label, /Shadow/);
});

test("L3 summary tones: pass green, flaky yellow, regression red", () => {
  const pass = summarizeLoopL3({
    l3_status: "pass",
    l3_counts: { still_failing: 2, new_regressions: 0, fixed_tests: 1, missing_tests: 0 },
  });
  assert.equal(pass.tone, "green");
  assert.equal(pass.status, "pass");
  assert.equal(pass.metrics.baseline_failing, 2);
  assert.equal(pass.metrics.new_regressions, 0);
  assert.equal(pass.metrics.fixed, 1);
  assert.match(pass.text, /基线失败 2/);
  assert.match(pass.text, /本轮新增 0/);

  const flaky = summarizeLoopL3({
    l3_status: "warn_flaky",
    l3_counts: { still_failing: 0, new_regressions: 0, flaky_tests: 1 },
  });
  assert.equal(flaky.tone, "yellow");
  assert.equal(flaky.metrics.flaky, 1);

  const reg = summarizeLoopL3({
    l3_status: "fail_regression",
    l3_counts: { new_regressions: 2, missing_tests: 1 },
  });
  assert.equal(reg.tone, "red");
  assert.equal(reg.metrics.new_regressions, 2);
  assert.equal(reg.metrics.missing, 1);
});

test("L3 summary reads l3_diff and legacy l3_passed fallbacks", () => {
  const fromDiff = summarizeLoopL3({
    l3_status: "collection_error",
    l3_diff: { still_failing: 1, fixed_tests: 3, new_regressions: 0 },
  });
  assert.equal(fromDiff.tone, "red");
  assert.equal(fromDiff.metrics.baseline_failing, 1);
  assert.equal(fromDiff.metrics.fixed, 3);

  const legacyPass = summarizeLoopL3({ l3_passed: true });
  assert.equal(legacyPass.tone, "green");
  assert.equal(legacyPass.status, "pass");

  const legacyFail = summarizeLoopL3({ l3_passed: false });
  assert.equal(legacyFail.tone, "red");

  const none = summarizeLoopL3(null);
  assert.equal(none.tone, "idle");
  assert.equal(none.status, "none");
});

test("conflict card forces can_apply=false and exposes conflict details", () => {
  const longSummary = "x".repeat(1500);
  const vm = buildLoopM2ViewModel(
    {
      current_phase_id: "p1",
      workspace_strategy: "shadow_copy",
      mode_b_enabled: true,
      phases: [
        {
          phase_id: "p1",
          state: "MERGE_CONFLICT",
          latest_shadow: {
            shadow_id: "sh-1",
            status: "merge_conflict",
            conflict_artifact_path: "C:/tmp/conflict.json",
          },
        },
      ],
    },
    {
      conflicts: [
        { path: "a.py", reason: "both_modified", diff3_summary: longSummary },
      ],
    }
  );
  assert.equal(vm.conflict_card.show, true);
  assert.equal(vm.conflict_card.shadow_id, "sh-1");
  assert.equal(vm.conflict_card.artifact_path, "C:/tmp/conflict.json");
  assert.equal(vm.conflict_card.can_apply, false);
  assert.equal(vm.conflict_card.can_discard, true);
  assert.equal(vm.conflict_card.conflicts.length, 1);
  assert.equal(vm.conflict_card.conflicts[0].path, "a.py");
  assert.equal(vm.conflict_card.conflicts[0].reason, "both_modified");
  assert.equal(vm.conflict_card.conflicts[0].diff3_summary.length, 1000);
  assert.equal(vm.can_apply_shadow, false);
});

test("escalation card exposes recommendation, streak and cap-restricted actions", () => {
  const vm = buildLoopM2ViewModel({
    current_phase_id: "p1",
    max_escalations_per_phase: 2,
    phases: [
      {
        phase_id: "p1",
        state: "ESCALATED",
        escalation_count: 2,
        last_error_sig: "AssertionError: boom",
        same_error_streak: 3,
        latest_escalation_bundle: {
          bundle_id: "b-1",
          trigger_reason: "same_error_streak",
          recommended_recovery: "retry_with_new_order",
          diagnosis_summary: "stale import",
          suggest_reset_streak: true,
          recommended_next_mode: "A",
        },
      },
    ],
  });
  const card = vm.escalation_card;
  assert.equal(card.show, true);
  assert.equal(card.bundle_id, "b-1");
  assert.equal(card.trigger_reason, "same_error_streak");
  assert.equal(card.error_sig, "AssertionError: boom");
  assert.equal(card.same_error_streak, 3);
  assert.equal(card.escalation_count, 2);
  assert.equal(card.max_escalations_per_phase, 2);
  assert.equal(card.cap_reached, true);
  assert.equal(card.recommended_recovery, "retry_with_new_order");
  assert.equal(card.diagnosis_summary, "stale import");
  assert.equal(card.suggest_reset_streak, true);
  assert.equal(card.suggested_next_mode, "A");
  assert.deepEqual(card.allowed_actions, ["rollback_and_replan", "hand_off_to_user"]);
  assert.equal(LOOP_RECOVERY_ACTIONS.includes("split_to_mode_a"), true);
  assert.equal(card.allowed_actions.includes("retry_with_new_order"), false);
});

test("escalation card uses bundle detail when phase lacks inline data", () => {
  const vm = buildLoopM2ViewModel(
    {
      current_phase_id: "p1",
      phases: [{ phase_id: "p1", state: "ESCALATED", escalation_count: 1 }],
    },
    {
      bundle_id: "b-2",
      trigger_reason: "budget_exceeded",
      recommended_recovery: "split_to_mode_a",
      gemini_recommendation: {
        recommended_recovery: "split_to_mode_a",
        diagnosis_summary: "too broad",
        suggest_reset_streak: true,
      },
      error_sig: "budget",
    }
  );
  assert.equal(vm.escalation_card.show, true);
  assert.equal(vm.escalation_card.bundle_id, "b-2");
  assert.equal(vm.escalation_card.cap_reached, false);
  assert.equal(vm.escalation_card.allowed_actions.length, LOOP_RECOVERY_ACTIONS.length);
  assert.equal(vm.escalation_card.recommended_recovery, "split_to_mode_a");
  assert.equal(vm.escalation_card.diagnosis_summary, "too broad");
  assert.equal(vm.escalation_card.suggest_reset_streak, true);
});

test("Mode B pass blocked and shadow apply disabled when Mode B is off", () => {
  const disabledVm = buildLoopM2ViewModel({
    current_phase_id: "p1",
    mode_b_enabled: false,
    workspace_strategy: "shadow_copy",
    phases: [
      {
        phase_id: "p1",
        state: "ORDER_PENDING_CONFIRM",
        latest_order: { mode: "B", order_id: "o-1" },
        latest_shadow: { shadow_id: "sh-9", status: "apply_ready" },
      },
    ],
  });
  assert.equal(disabledVm.order_is_mode_b, true);
  assert.equal(disabledVm.mode_b_pass_blocked, true);
  assert.equal(disabledVm.can_apply_shadow, false);
  assert.match(disabledVm.mode_b_disabled_reason, /Mode B/);

  const enabledVm = buildLoopM2ViewModel({
    current_phase_id: "p1",
    mode_b_enabled: true,
    workspace_strategy: "shadow_copy",
    phases: [
      {
        phase_id: "p1",
        state: "ORDER_PENDING_CONFIRM",
        latest_order: { mode: "B", order_id: "o-1" },
        latest_shadow: { shadow_id: "sh-9", status: "apply_ready" },
      },
    ],
  });
  assert.equal(enabledVm.order_is_mode_b, true);
  assert.equal(enabledVm.mode_b_pass_blocked, false);
  assert.equal(enabledVm.can_apply_shadow, true);
  assert.equal(enabledVm.shadow_id, "sh-9");
  assert.equal(enabledVm.conflict_card.show, false);
  assert.equal(enabledVm.escalation_card.show, false);
});
