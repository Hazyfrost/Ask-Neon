import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildOverlayAuthBinding,
  formatQueueNotice,
  nextQueueNotice,
  shouldAcceptOverlayMessage,
} from "../../ui/overlay/src/session_isolation.mjs";

const BOUND_A = { advisor_session_id: "adv_A", ag_session_id: "ag_A" };
const BOUND_B = { advisor_session_id: "adv_B", ag_session_id: "ag_B" };

test("buildOverlayAuthBinding sends explicit binding only with known ids", () => {
  assert.deepEqual(buildOverlayAuthBinding({ session: null }), {
    advisor_session_id: null,
    ag_session_id: null,
    session_binding: false,
  });
  assert.deepEqual(buildOverlayAuthBinding({ detectedAg: "ag_from_dom" }), {
    advisor_session_id: null,
    ag_session_id: "ag_from_dom",
    session_binding: true,
  });
  assert.deepEqual(
    buildOverlayAuthBinding({
      session: { advisor_session_id: "adv_A", ag_session_id: "ag_A" },
      detectedAg: "ag_A",
    }),
    {
      advisor_session_id: "adv_A",
      ag_session_id: "ag_A",
      session_binding: true,
    }
  );
  // DOM moved to another Antigravity conversation: drop stale advisor sid pair.
  assert.deepEqual(
    buildOverlayAuthBinding({
      session: { advisor_session_id: "adv_A", ag_session_id: "ag_A" },
      detectedAg: "ag_NEW",
    }),
    {
      advisor_session_id: null,
      ag_session_id: "ag_NEW",
      session_binding: true,
    }
  );
});

test("shouldAcceptOverlayMessage rejects cross-session traffic for bound overlays", () => {
  for (const msg of [
    { type: "gemini_stream_delta", advisor_session_id: "adv_B", ag_session_id: "ag_B", turn_id: "t1" },
    { type: "gemini_stream_delta", advisor_session_id: "adv_A", ag_session_id: "ag_B", turn_id: "t1" },
    { type: "turn_queue_update", ag_session_id: "ag_B", status: "queued" },
    { type: "dispatch_status", advisor_session_id: "adv_B", status: "dispatched" },
    { type: "overlay_command_ack", advisor_session_id: "adv_B", command: "user_send_to_gemini" },
  ]) {
    assert.equal(shouldAcceptOverlayMessage(msg, BOUND_A), false, JSON.stringify(msg));
  }
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "gemini_stream_delta", advisor_session_id: "adv_A", ag_session_id: "ag_A", turn_id: "t1" },
      BOUND_A
    ),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "gemini_stream_delta", ag_session_id: "ag_A" }, BOUND_A),
    true
  );
  // R18 supersedes the legacy fail-open behavior: an unrelated overlay_init for
  // another session is rejected so bound history is not clobbered.
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init", advisor_session_id: "adv_B" }, BOUND_A),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init", advisor_session_id: "adv_A" }, BOUND_A),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "shell_state_changed", shell_state: { mode: "pwa_shell" } }, BOUND_A),
    true
  );
  // R18 fail-closed: unbound overlays no longer receive session-scoped events.
  assert.equal(
    shouldAcceptOverlayMessage({ type: "gemini_stream_delta", advisor_session_id: "adv_B" }, {}),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init" }, {}),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "shell_state_changed" }, {}),
    true
  );
});

test("shouldAcceptOverlayMessage enforces session_nonce tuple when bound", () => {
  const boundWithNonce = { ...BOUND_A, session_nonce: "nonce_A" };
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "gemini_stream_delta", advisor_session_id: "adv_A", ag_session_id: "ag_A", session_nonce: "nonce_A" },
      boundWithNonce
    ),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "gemini_stream_delta", advisor_session_id: "adv_A", ag_session_id: "ag_A", session_nonce: "nonce_B" },
      boundWithNonce
    ),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "gemini_stream_delta", advisor_session_id: "adv_A", ag_session_id: "ag_A" },
      boundWithNonce
    ),
    false
  );
  // Global events remain acceptable without tuple ids.
  assert.equal(
    shouldAcceptOverlayMessage({ type: "shell_state_changed" }, boundWithNonce),
    true
  );
});

test("nextQueueNotice handles immediate queue ack and busy feedback", () => {
  const ack = {
    type: "overlay_command_ack",
    command: "user_send_to_gemini",
    ok: true,
    status: "queued",
    turn_id: "turn_B",
    queue_position: 1,
    queue_length: 1,
    blocking_session_id: "adv_A",
  };
  const notice = nextQueueNotice(null, ack, BOUND_B);
  assert.deepEqual(notice, {
    status: "queued",
    turn_id: "turn_B",
    queue_position: 1,
    queue_length: 1,
    blocking_session_id: "adv_A",
    blocking_other: true,
    message: "",
  });
  assert.match(formatQueueNotice(notice), /排队中/);
  assert.match(formatQueueNotice(notice), /第 1 位/);
  assert.match(formatQueueNotice(notice), /等待其他对话完成/);

  const queuedSelf = nextQueueNotice(
    null,
    { ...ack, blocking_session_id: "adv_B" },
    BOUND_B
  );
  assert.equal(queuedSelf.blocking_other, false);
  assert.match(formatQueueNotice(queuedSelf), /等待当前回复完成/);

  // Dispatched ack for the same turn clears the queued notice.
  assert.equal(
    nextQueueNotice(
      queuedSelf,
      { type: "overlay_command_ack", command: "user_send_to_gemini", ok: true, status: "dispatched", turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
});

test("nextQueueNotice hydrates overlay_init only for the bound session", () => {
  const init = {
    type: "overlay_init",
    advisor_session_id: "adv_B",
    ag_session_id: "ag_B",
    queue_state: {
      active_turn: { advisor_session_id: "adv_A", turn_id: "turn_A" },
      queued: [
        { type: "turn_queue_update", advisor_session_id: "adv_A", turn_id: "turn_A2", queue_position: 1, queue_length: 2 },
        { type: "turn_queue_update", advisor_session_id: "adv_B", turn_id: "turn_B", queue_position: 2, queue_length: 2 },
      ],
      queue_length: 2,
    },
  };
  const notice = nextQueueNotice({ status: "queued", turn_id: "stale" }, init, BOUND_B);
  assert.equal(notice.turn_id, "turn_B");
  assert.equal(notice.queue_position, 2);
  assert.equal(notice.blocking_other, true);
  assert.equal(notice.turn_id === "turn_A2", false);

  assert.equal(
    nextQueueNotice(null, { ...init, queue_state: { queued: [] } }, BOUND_B),
    null
  );
});

test("nextQueueNotice promotes, preserves active deltas, and clears on matching stream/turn end", () => {
  const queued = {
    status: "queued",
    turn_id: "turn_B",
    queue_position: 1,
    queue_length: 1,
    blocking_session_id: "adv_A",
    blocking_other: true,
    message: "",
  };
  const promoted = nextQueueNotice(
    queued,
    { type: "turn_queue_update", advisor_session_id: "adv_B", ag_session_id: "ag_B", status: "promoted", turn_id: "turn_B", queue_length: 0 },
    BOUND_B
  );
  assert.equal(promoted.status, "promoted");
  assert.match(formatQueueNotice(promoted), /正在发送/);

  // A delta of the old active turn A must not clear B's queued/promoted notice.
  const afterOtherDelta = nextQueueNotice(
    queued,
    { type: "gemini_stream_delta", advisor_session_id: "adv_B", turn_id: "turn_A", phase: "answer", delta: "x", is_final: true },
    BOUND_B
  );
  assert.equal(afterOtherDelta, queued);
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "gemini_stream_delta", advisor_session_id: "adv_B", turn_id: "turn_B", phase: "answer", delta: "x", is_final: false },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(promoted, { type: "gemini_stream_delta", advisor_session_id: "adv_B", turn_id: "turn_B" }, BOUND_B),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "gemini_turn_complete", advisor_session_id: "adv_B", turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
  // Completion of another turn does not clear a queued entry.
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "gemini_turn_complete", advisor_session_id: "adv_B", turn_id: "turn_OTHER" },
      BOUND_B
    ),
    queued
  );
});

test("nextQueueNotice clears on cancel and terminal queue updates", () => {
  const queued = {
    status: "queued",
    turn_id: "turn_B",
    queue_position: 1,
    queue_length: 1,
    blocking_session_id: "adv_A",
    blocking_other: true,
    message: "",
  };
  // Wait: turn_queue_update queued without sid would be dropped? Ensure reducer
  // rejects mismatched session updates and clears matching cancel acks.
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "overlay_command_ack", command: "cancel_queued_prompt", ok: true, cancelled: true, turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "overlay_command_ack", command: "cancel_queued_prompt", ok: true, cancelled: true, turn_id: "turn_OTHER" },
      BOUND_B
    ),
    queued
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "turn_queue_update", advisor_session_id: "adv_B", status: "timeout", turn_id: "turn_B", message: "超时" },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "turn_queue_update", advisor_session_id: "adv_B", status: "cancelled", turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "turn_queue_update", advisor_session_id: "adv_B", status: "failed", turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "dispatch_status", advisor_session_id: "adv_B", status: "dispatched", turn_id: "turn_B" },
      BOUND_B
    ),
    null
  );
  // Cross-session updates are ignored by the reducer too.
  assert.equal(
    nextQueueNotice(
      queued,
      { type: "turn_queue_update", advisor_session_id: "adv_A", status: "cancelled", turn_id: "turn_B" },
      BOUND_B
    ),
    queued
  );
});

test("buildOverlayAuthBinding carries and clears session_nonce with binding tuple", () => {
  assert.deepEqual(
    buildOverlayAuthBinding({
      session: { advisor_session_id: "adv_A", ag_session_id: "ag_A", session_nonce: "nonce_A" },
      detectedAg: "ag_A",
    }),
    {
      advisor_session_id: "adv_A",
      ag_session_id: "ag_A",
      session_binding: true,
      session_nonce: "nonce_A",
    }
  );
  assert.deepEqual(
    buildOverlayAuthBinding({
      session: { advisor_session_id: "adv_A", ag_session_id: "ag_A" },
      sessionNonce: "nonce_explicit",
    }),
    {
      advisor_session_id: "adv_A",
      ag_session_id: "ag_A",
      session_binding: true,
      session_nonce: "nonce_explicit",
    }
  );
  // DOM moved to another conversation: stale sid and nonce are dropped together.
  assert.deepEqual(
    buildOverlayAuthBinding({
      session: { advisor_session_id: "adv_A", ag_session_id: "ag_A", session_nonce: "nonce_A" },
      detectedAg: "ag_NEW",
    }),
    {
      advisor_session_id: null,
      ag_session_id: "ag_NEW",
      session_binding: true,
    }
  );
  const withoutNonce = buildOverlayAuthBinding({
    session: { advisor_session_id: "adv_A", ag_session_id: "ag_A" },
  });
  assert.equal("session_nonce" in withoutNonce, false);
});

test("shouldAcceptOverlayMessage enforces unbound fail-closed and init nonce matrix", () => {
  const boundWithNonce = { ...BOUND_A, session_nonce: "nonce_A" };
  const unbound = {};
  // Unbound only accepts the server's own sid/ag/nonce-less overlay_init.
  assert.equal(shouldAcceptOverlayMessage({ type: "overlay_init" }, unbound), true);
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init", advisor_session_id: "adv_A" }, unbound),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init", ag_session_id: "ag_A" }, unbound),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_init", session_nonce: "nonce_A" }, unbound),
    false
  );
  // Unbound rejects session-scoped events; direct ack/error without ids stay valid.
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_message", advisor_session_id: "adv_A" }, unbound),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_message", advisor_session_id: "adv_A", session_nonce: "nonce_A" },
      unbound
    ),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage({ type: "overlay_command_ack", command: "user_send_to_gemini" }, unbound),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_command_ack", command: "user_send_to_gemini", advisor_session_id: "adv_A" },
      unbound
    ),
    false
  );
  assert.equal(shouldAcceptOverlayMessage({ type: "error", error: "X" }, unbound), true);

  // Bound overlay_init requires matching tuple + nonce when bound nonce exists.
  assert.equal(
    shouldAcceptOverlayMessage(
      {
        type: "overlay_init",
        advisor_session_id: "adv_A",
        ag_session_id: "ag_A",
        session_nonce: "nonce_A",
      },
      boundWithNonce
    ),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_init", advisor_session_id: "adv_A", ag_session_id: "ag_A" },
      boundWithNonce
    ),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      {
        type: "overlay_init",
        advisor_session_id: "adv_A",
        ag_session_id: "ag_A",
        session_nonce: "nonce_B",
      },
      boundWithNonce
    ),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_init", ag_session_id: "ag_A", session_nonce: "nonce_A" },
      boundWithNonce
    ),
    false
  );
  // Bound session events with matching ag + nonce pass; wrong nonce fails.
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_message", ag_session_id: "ag_A", session_nonce: "nonce_A" },
      boundWithNonce
    ),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_message", ag_session_id: "ag_A", session_nonce: "nonce_BAD" },
      boundWithNonce
    ),
    false
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      { type: "overlay_message", ag_session_id: "ag_A" },
      boundWithNonce
    ),
    false
  );
  // Global events stay accepted unscoped, or scoped with matching tuple/nonce.
  assert.equal(
    shouldAcceptOverlayMessage({ type: "shell_state_changed", shell_state: {} }, boundWithNonce),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      {
        type: "shell_state_changed",
        advisor_session_id: "adv_A",
        ag_session_id: "ag_A",
        session_nonce: "nonce_A",
      },
      boundWithNonce
    ),
    true
  );
  assert.equal(
    shouldAcceptOverlayMessage(
      {
        type: "shell_state_changed",
        advisor_session_id: "adv_A",
        ag_session_id: "ag_A",
        session_nonce: "nonce_BAD",
      },
      boundWithNonce
    ),
    false
  );
});

test("nextQueueNotice handles overlay_message_action retry/withdraw_and_edit/withdraw", () => {
  const retryQueued = {
    type: "overlay_command_ack",
    command: "overlay_message_action",
    action: "retry",
    ok: true,
    status: "queued",
    advisor_session_id: "adv_B",
    ag_session_id: "ag_B",
    turn_id: "turn_R",
    queue_position: 2,
    queue_length: 2,
    blocking_session_id: "adv_A",
  };
  const queued = nextQueueNotice(null, retryQueued, BOUND_B);
  assert.deepEqual(queued, {
    status: "queued",
    turn_id: "turn_R",
    queue_position: 2,
    queue_length: 2,
    blocking_session_id: "adv_A",
    blocking_other: true,
    message: "",
  });
  assert.match(formatQueueNotice(queued), /排队中/);
  assert.match(formatQueueNotice(queued), /第 2 位/);
  assert.match(formatQueueNotice(queued), /等待其他对话完成/);

  const withdrawEditQueued = nextQueueNotice(
    queued,
    {
      ...retryQueued,
      action: "withdraw_and_edit",
      turn_id: "turn_WE",
      queue_position: 1,
      blocking_session_id: "adv_B",
    },
    BOUND_B
  );
  assert.equal(withdrawEditQueued.turn_id, "turn_WE");
  assert.equal(withdrawEditQueued.blocking_other, false);
  assert.match(formatQueueNotice(withdrawEditQueued), /等待当前回复完成/);

  // Failed action ack keeps the current notice; queue_position>0 also queues
  // even when status is not literally "queued".
  assert.equal(
    nextQueueNotice(queued, { ...retryQueued, ok: false, status: "failed" }, BOUND_B),
    queued
  );
  const queuedByPosition = nextQueueNotice(
    null,
    { ...retryQueued, status: "accepted", turn_id: "turn_POS", queue_position: 1 },
    BOUND_B
  );
  assert.equal(queuedByPosition.turn_id, "turn_POS");

  // Dispatched/bridge_offline clears a matching notice, preserves other turns.
  assert.equal(
    nextQueueNotice(
      queued,
      { ...retryQueued, status: "dispatched", turn_id: "turn_R", queue_position: 0 },
      BOUND_B
    ),
    null
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { ...retryQueued, status: "dispatched", turn_id: "turn_OTHER", queue_position: 0 },
      BOUND_B
    ),
    queued
  );
  assert.equal(
    nextQueueNotice(
      queued,
      { ...retryQueued, action: "withdraw_and_edit", status: "bridge_offline", turn_id: "turn_R", queue_position: 0 },
      BOUND_B
    ),
    null
  );

  // Withdraw clears only the matching turn notice.
  const withdrawAck = {
    type: "overlay_command_ack",
    command: "overlay_message_action",
    action: "withdraw",
    ok: true,
    advisor_session_id: "adv_B",
    ag_session_id: "ag_B",
  };
  assert.equal(
    nextQueueNotice(queued, { ...withdrawAck, turn_id: "turn_R" }, BOUND_B),
    null
  );
  assert.equal(
    nextQueueNotice(queued, { ...withdrawAck, turn_id: "turn_OTHER" }, BOUND_B),
    queued
  );
  // Terminal queue update for the queued retry turn clears the notice.
  assert.equal(
    nextQueueNotice(
      queued,
      {
        type: "turn_queue_update",
        advisor_session_id: "adv_B",
        ag_session_id: "ag_B",
        status: "failed",
        turn_id: "turn_R",
      },
      BOUND_B
    ),
    null
  );
});
