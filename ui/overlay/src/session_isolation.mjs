// Pure helpers for per-conversation overlay session isolation (R13).

export function cleanSessionId(value, limit = 200) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed.slice(0, limit) : null;
}

function normalizeBound(bound) {
  const b = bound && typeof bound === "object" ? bound : {};
  return {
    advisor_session_id: cleanSessionId(
      b.advisor_session_id ?? b.advisorSessionId ?? b.sid
    ),
    ag_session_id: cleanSessionId(b.ag_session_id ?? b.agSessionId ?? b.ag),
    session_nonce: cleanSessionId(
      b.session_nonce ?? b.sessionNonce ?? b.ag_session_token,
      120
    ),
  };
}

export function buildOverlayAuthBinding({ session, detectedAg, lastAg, sessionNonce } = {}) {
  const s = session && typeof session === "object" ? session : {};
  const detected = cleanSessionId(detectedAg);
  const sessionAg = cleanSessionId(s.ag_session_id);
  const ag_session_id = detected || sessionAg || cleanSessionId(lastAg);
  let advisor_session_id = cleanSessionId(s.advisor_session_id);
  let nonce = cleanSessionId(sessionNonce ?? s.session_nonce, 120);
  if (detected && sessionAg && detected !== sessionAg) {
    // The Antigravity page moved to another conversation; do not pair the stale
    // advisor session id with the new ag_session_id.
    advisor_session_id = null;
    nonce = null;
  }
  const binding = {
    advisor_session_id,
    ag_session_id,
    session_binding: Boolean(advisor_session_id || ag_session_id),
  };
  if (nonce) binding.session_nonce = nonce;
  return binding;
}

const GLOBAL_OVERLAY_EVENT_TYPES = new Set([
  "overlay_resync_ack",
  "shell_state_changed",
  "permission_policy_changed",
  "paused_writes_changed",
  "tunnel_state_changed",
  "session_mode_changed",
  "orb_state_changed",
  "full_resync",
  "error",
  "overlay_actions_sync",
  "auth_ok",
  "pong",
  "bundle_version",
]);

// R24: transport/control frames carry no session data and must be processed even
// when the server's global active session differs from the bound session.
const GLOBAL_CONTROL_FRAME_TYPES = new Set(["auth_ok", "pong", "error", "bundle_version"]);

export function shouldAcceptOverlayMessage(msg, bound = {}) {
  if (!msg || typeof msg !== "object") return false;
  const type = String(msg.type || "");
  if (GLOBAL_CONTROL_FRAME_TYPES.has(type)) return true;
  const {
    advisor_session_id: boundSid,
    ag_session_id: boundAg,
    session_nonce: boundNonce,
  } = normalizeBound(bound);
  const isUnbound = !boundSid && !boundAg;
  const msgSid = cleanSessionId(msg.advisor_session_id);
  const msgAg = cleanSessionId(msg.ag_session_id);
  const msgNonce = cleanSessionId(
    msg.session_nonce ?? msg.sessionNonce ?? msg.ag_session_token,
    120
  );
  if (type === "overlay_init") {
    // R18: unbound connections only accept the server's own fail-closed init
    // (never a foreign session's history); bound connections reject unrelated
    // or sid-less inits so history cannot be clobbered or leaked.
    if (isUnbound) {
      return !msgSid && !msgAg && !msgNonce;
    }
    if (!msgSid && !msgAg) return false;
    if (boundSid && msgSid && msgSid !== boundSid) return false;
    if (boundAg && msgAg && msgAg !== boundAg) return false;
    if (!boundSid && boundAg && !msgAg) return false;
    if (boundSid && !msgSid) return false;
    if (boundNonce) {
      if (!msgNonce || msgNonce !== boundNonce) return false;
    }
    return true;
  }
  if (GLOBAL_OVERLAY_EVENT_TYPES.has(type)) {
    if (!msgSid && !msgAg && !msgNonce) return true;
    if (isUnbound) return false;
    if (boundSid && msgSid && msgSid !== boundSid) return false;
    if (boundAg && msgAg && msgAg !== boundAg) return false;
    const idMatch =
      (boundSid && msgSid && msgSid === boundSid) ||
      (boundAg && msgAg && msgAg === boundAg);
    if ((msgSid || msgAg) && !idMatch) {
      if (!boundNonce || !msgNonce || msgNonce !== boundNonce) return false;
    }
    if (boundNonce) {
      if ((msgSid || msgAg || msgNonce) && (!msgNonce || msgNonce !== boundNonce)) {
        return false;
      }
    } else if (msgNonce && (msgSid || msgAg) && !idMatch) {
      return false;
    }
    return true;
  }
  if (isUnbound) {
    // R18 fail-closed: unbound connections never accept session-scoped traffic.
    if (type === "overlay_command_ack" && !msgSid && !msgAg) return true;
    return false;
  }
  if (!msgSid && !msgAg) {
    // Direct command acks without session scope are safe; session-scoped events
    // without any tuple id are rejected.
    if (type === "overlay_command_ack" || type === "error") return true;
    return false;
  }
  if (boundSid && msgSid && msgSid !== boundSid) return false;
  if (boundAg && msgAg && msgAg !== boundAg) return false;
  if (boundNonce) {
    if (!msgNonce || msgNonce !== boundNonce) return false;
  }
  const matched =
    (boundSid && msgSid && msgSid === boundSid) ||
    (boundAg && msgAg && msgAg === boundAg);
  return Boolean(matched);
}

function makeQueuedNotice(msg, bound) {
  const turnId = cleanSessionId(msg.turn_id, 120);
  const position = Math.max(0, Math.floor(Number(msg.queue_position) || 0));
  const length = Math.max(position, Math.floor(Number(msg.queue_length) || 0));
  const blocking = cleanSessionId(msg.blocking_session_id);
  const blockingOther = Boolean(
    blocking && blocking !== bound.advisor_session_id && blocking !== bound.ag_session_id
  );
  return {
    status: "queued",
    turn_id: turnId,
    queue_position: position,
    queue_length: length,
    blocking_session_id: blocking,
    blocking_other: blockingOther,
    message: typeof msg.message === "string" ? msg.message.slice(0, 240) : "",
  };
}

function findBoundQueueEntry(queueState, bound) {
  const list = queueState && Array.isArray(queueState.queued) ? queueState.queued : [];
  const matches = list.filter((item) => shouldAcceptOverlayMessage(item, bound));
  if (!matches.length) return null;
  matches.sort(
    (a, b) => (Number(a.queue_position) || 9999) - (Number(b.queue_position) || 9999)
  );
  const entry = matches[0];
  const active = queueState && queueState.active_turn;
  if (
    entry &&
    !cleanSessionId(entry.blocking_session_id) &&
    active &&
    typeof active === "object"
  ) {
    const activeSession = active.advisor_session_id || active.ag_session_id || null;
    if (activeSession) {
      return { ...entry, blocking_session_id: activeSession };
    }
  }
  return entry;
}

export function nextQueueNotice(prev, msg, bound = {}) {
  if (!msg || typeof msg !== "object") return prev || null;
  const current = prev && typeof prev === "object" ? prev : null;
  const boundState = normalizeBound(bound);
  if (!shouldAcceptOverlayMessage(msg, boundState)) return current;
  const type = msg.type;

  if (type === "overlay_init") {
    const queueState =
      msg.queue_state && typeof msg.queue_state === "object" ? msg.queue_state : null;
    if (!queueState) return null;
    const entry = findBoundQueueEntry(queueState, boundState);
    return entry ? makeQueuedNotice(entry, boundState) : null;
  }

  if (type === "overlay_command_ack") {
    const cmd = msg.command;
    if (cmd === "user_send_to_gemini" || cmd === "proxy_send_prompt") {
      if (msg.ok === false) return current;
      const status = typeof msg.status === "string" ? msg.status : "";
      if (
        status === "queued" ||
        (Number(msg.queue_position) > 0 && status !== "dispatched")
      ) {
        return makeQueuedNotice(msg, boundState);
      }
      if (status === "dispatched" || status === "bridge_offline") {
        const tid = cleanSessionId(msg.turn_id, 120);
        if (current && (!current.turn_id || !tid || current.turn_id === tid)) return null;
        return current;
      }
      return current;
    }
    if (cmd === "overlay_message_action" || cmd === "message_action") {
      if (msg.ok === false) return current;
      const action = String(msg.action || "").toLowerCase();
      if (action === "retry" || action === "withdraw_and_edit") {
        const status = typeof msg.status === "string" ? msg.status : "";
        if (
          status === "queued" ||
          (Number(msg.queue_position) > 0 && status !== "dispatched")
        ) {
          return makeQueuedNotice(msg, boundState);
        }
        if (status === "dispatched" || status === "bridge_offline") {
          const tid = cleanSessionId(msg.turn_id, 120);
          if (current && (!current.turn_id || !tid || current.turn_id === tid)) return null;
          return current;
        }
        return current;
      }
      if (action === "withdraw") {
        const tid = cleanSessionId(msg.turn_id, 120);
        if (current && (!current.turn_id || !tid || current.turn_id === tid)) return null;
        return current;
      }
      return current;
    }
    if (cmd === "cancel_queued_prompt" || cmd === "cancel_queued_turn") {
      if (msg.ok === true && msg.cancelled !== false) {
        const tid = cleanSessionId(msg.turn_id, 120);
        if (current && (!current.turn_id || !tid || current.turn_id === tid)) return null;
      }
      return current;
    }
    return current;
  }

  if (type === "turn_queue_update") {
    const status = typeof msg.status === "string" ? msg.status : "";
    if (status === "queued") return makeQueuedNotice(msg, boundState);
    if (status === "promoted") {
      const tid = cleanSessionId(msg.turn_id, 120);
      return {
        status: "promoted",
        turn_id: tid || (current && current.turn_id) || null,
        queue_position: 0,
        queue_length: Math.max(0, Math.floor(Number(msg.queue_length) || 0)),
        blocking_session_id: null,
        blocking_other: false,
        message: typeof msg.message === "string" ? msg.message.slice(0, 240) : "",
      };
    }
    if (
      status === "dispatched" ||
      status === "completed" ||
      status === "cancelled" ||
      status === "timeout" ||
      status === "failed" ||
      status === "superseded"
    ) {
      if (!current) return null;
      const tid = cleanSessionId(msg.turn_id, 120);
      if (!tid || !current.turn_id || tid === current.turn_id) return null;
      return current;
    }
    return current;
  }

  if (type === "dispatch_status") {
    if (!current) return null;
    const tid = cleanSessionId(msg.turn_id, 120);
    if (!tid || !current.turn_id || tid === current.turn_id) return null;
    return current;
  }

  if (type === "gemini_stream_delta") {
    if (!current) return null;
    const tid = cleanSessionId(msg.turn_id, 120);
    if (current.turn_id && tid && tid !== current.turn_id) return current;
    if (current.status === "promoted") return null;
    if (tid && current.turn_id && tid === current.turn_id) return null;
    return current;
  }

  if (type === "gemini_turn_complete") {
    if (!current) return null;
    const tid = cleanSessionId(msg.turn_id, 120);
    if (current.turn_id && tid && tid !== current.turn_id) return current;
    if (current.status === "promoted") return null;
    if (current.turn_id && tid && tid === current.turn_id) return null;
    if (!current.turn_id || !tid) return null;
    return current;
  }

  if (type === "proxy_stop_ack" && msg.ok && current) {
    if (current.status === "promoted") return null;
    const tid = cleanSessionId(msg.turn_id, 120);
    if (current.turn_id && tid && tid === current.turn_id) return null;
    return current;
  }

  if (type === "turn_rejected" && current) {
    const tid = cleanSessionId(msg.turn_id, 120);
    if (tid && current.turn_id && tid === current.turn_id) return null;
    return current;
  }

  return current;
}

export function formatQueueNotice(notice) {
  if (!notice || typeof notice !== "object") return "";
  if (notice.status === "queued") {
    const pos = Math.max(0, Math.floor(Number(notice.queue_position) || 0));
    const len = Math.max(pos, Math.floor(Number(notice.queue_length) || 0));
    const parts = [];
    if (pos > 0) {
      parts.push(`排队中 · 第 ${pos} 位${len > pos ? ` / 共 ${len} 个` : ""}`);
    } else {
      parts.push("排队中");
    }
    if (notice.blocking_other) parts.push("等待其他对话完成");
    else if (notice.blocking_session_id) parts.push("等待当前回复完成");
    return parts.join(" · ");
  }
  if (notice.status === "promoted") return "已轮到当前对话，正在发送…";
  if (typeof notice.message === "string" && notice.message.trim()) {
    return notice.message.trim().slice(0, 200);
  }
  return "";
}
