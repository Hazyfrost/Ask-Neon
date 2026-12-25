"""R16 identity tuple, durable turn-queue states and validation helpers.

Pure stdlib helpers shared by the daemon scheduler, bridge validation and
regression tests. Nothing in this module performs I/O or touches the network.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

# Durable turn queue FSM (R16 §3).
STATE_WAITING_BRIDGE = "WAITING_BRIDGE"
STATE_QUEUED = "QUEUED"
STATE_DISPATCHING = "DISPATCHING"
STATE_ACTIVE = "ACTIVE"
STATE_CANCELLING = "CANCELLING"
STATE_COMPLETE = "COMPLETE"
STATE_FAILED = "FAILED"
STATE_CANCELLED = "CANCELLED"
STATE_INTERRUPTED = "INTERRUPTED"
STATE_SUPERSEDED = "SUPERSEDED"

TURN_QUEUE_STATES = frozenset(
    {
        STATE_WAITING_BRIDGE,
        STATE_QUEUED,
        STATE_DISPATCHING,
        STATE_ACTIVE,
        STATE_CANCELLING,
        STATE_COMPLETE,
        STATE_FAILED,
        STATE_CANCELLED,
        STATE_INTERRUPTED,
        STATE_SUPERSEDED,
    }
)
QUEUE_RESUMABLE_STATES = (STATE_WAITING_BRIDGE, STATE_QUEUED)
QUEUE_IN_FLIGHT_STATES = (STATE_DISPATCHING, STATE_ACTIVE, STATE_CANCELLING)
QUEUE_TERMINAL_STATES = (
    STATE_COMPLETE,
    STATE_FAILED,
    STATE_CANCELLED,
    STATE_INTERRUPTED,
    STATE_SUPERSEDED,
)

# Gemini chat URLs are normalized to /app/<chat_id>. Bare /app or login URLs
# never yield a chat id: a bound session must never silently land on a new chat.
_CHAT_ID_PATH_RE = re.compile(r"/app/([A-Za-z0-9_-]+)")
_CHAT_ID_BARE_RE = re.compile(r"^/?app/([A-Za-z0-9_-]+)")
_HOST_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")

# Auto-connect watchdog backoff schedule (seconds) and max attempts (R16 §4).
AUTO_CONNECT_BACKOFF_SECONDS: tuple[float, ...] = (0.0, 5.0, 15.0, 30.0, 60.0)
MAX_AUTO_CONNECT_ATTEMPTS = len(AUTO_CONNECT_BACKOFF_SECONDS)

# Offline WAITING_BRIDGE queue TTL bounds (R16 §4): never silently dropped.
DEFAULT_OFFLINE_QUEUE_TTL_SECONDS = 150.0
DEFAULT_CANCEL_BARRIER_TIMEOUT_SECONDS = 5.0

# Generic legacy state names that existed before the R16 FSM.
_LEGACY_STATE_MAP = {
    "queued": STATE_QUEUED,
    "waiting_bridge": STATE_WAITING_BRIDGE,
    "dispatching": STATE_DISPATCHING,
    "active": STATE_ACTIVE,
    "streaming": STATE_ACTIVE,
    "stopping": STATE_CANCELLING,
    "cancelling": STATE_CANCELLING,
    "complete": STATE_COMPLETE,
    "completed": STATE_COMPLETE,
    "failed": STATE_FAILED,
    "cancelled": STATE_CANCELLED,
    "canceled": STATE_CANCELLED,
    "interrupted": STATE_INTERRUPTED,
    "superseded": STATE_SUPERSEDED,
}


def new_session_nonce() -> str:
    """Return a fresh 10-char random nonce (persisted per session)."""

    return uuid.uuid4().hex[:10]


def new_request_id() -> str:
    """Return a fresh frontend idempotency request id."""

    return f"req_{uuid.uuid4().hex[:16]}"


def normalize_chat_id(value: Any) -> str | None:
    """Normalize a chat id or URL/path into the bare chat id (no /app/)."""

    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    match = _CHAT_ID_PATH_RE.search(raw)
    if match:
        return match.group(1)
    match = _CHAT_ID_BARE_RE.match(raw)
    if match:
        return match.group(1)
    # A plain id (no scheme / slash / query) is accepted as-is.
    if "/" not in raw and "?" not in raw and "#" not in raw and ":" not in raw:
        return raw
    return None


def extract_chat_id_from_url(url: Any) -> str | None:
    """Extract the Gemini chat id from a gemini.google.com/app/<id> URL."""

    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    match = _CHAT_ID_PATH_RE.search(raw)
    if match:
        return match.group(1)
    return None


def canonical_chat_url(chat_id: str | None) -> str | None:
    """Build the canonical Gemini chat URL for a chat id."""

    cid = normalize_chat_id(chat_id)
    if not cid:
        return None
    return f"https://gemini.google.com/app/{cid}"


def normalize_queue_state(state: Any, *, default: str = STATE_QUEUED) -> str:
    """Map legacy lowercase or new uppercase states to the R16 FSM."""

    if not isinstance(state, str) or not state.strip():
        return default
    raw = state.strip()
    if raw in TURN_QUEUE_STATES:
        return raw
    mapped = _LEGACY_STATE_MAP.get(raw.lower())
    return mapped or default


def backoff_delay_for_attempt(attempt_index: int) -> float:
    """Watchdog auto-connect delay for 0-based attempt index (0,5,15,30,60s)."""

    try:
        idx = max(0, int(attempt_index))
    except (TypeError, ValueError):
        idx = 0
    if idx < len(AUTO_CONNECT_BACKOFF_SECONDS):
        return float(AUTO_CONNECT_BACKOFF_SECONDS[idx])
    return float(AUTO_CONNECT_BACKOFF_SECONDS[-1])


def session_identity(session: dict[str, Any] | None) -> dict[str, Any]:
    """Derive the canonical identity tuple for a session row."""

    if not isinstance(session, dict):
        return {
            "advisor_session_id": None,
            "ag_session_id": None,
            "session_nonce": None,
            "gemini_chat_id": None,
            "gemini_chat_url": None,
            "chat_binding_state": "unbound",
            "history_epoch": 0,
        }
    chat_id = extract_chat_id_from_url(session.get("gemini_chat_url"))
    if not chat_id:
        chat_id = normalize_chat_id(session.get("gemini_chat_id"))
    url = session.get("gemini_chat_url")
    if not url and chat_id:
        url = canonical_chat_url(chat_id)
    binding_state = session.get("chat_binding_state") or ("bound" if chat_id else "unbound")
    try:
        history_epoch = int(session.get("history_epoch") or 1)
    except (TypeError, ValueError):
        history_epoch = 1
    return {
        "advisor_session_id": session.get("advisor_session_id"),
        "ag_session_id": session.get("ag_session_id"),
        "session_nonce": session.get("session_nonce"),
        "gemini_chat_id": chat_id,
        "gemini_chat_url": url,
        "chat_binding_state": binding_state,
        "history_epoch": history_epoch,
    }


def payload_chat_id(payload: dict[str, Any] | None) -> str | None:
    """Extract a chat id from a bridge/overlay payload."""

    if not isinstance(payload, dict):
        return None
    for key in ("chat_id", "gemini_chat_id"):
        cid = normalize_chat_id(payload.get(key))
        if cid:
            return cid
    for key in ("chat_url", "gemini_chat_url", "expected_chat_url", "url"):
        cid = extract_chat_id_from_url(payload.get(key))
        if cid:
            return cid
    return None


def validate_bridge_tuple(
    payload: dict[str, Any] | None,
    *,
    expected_sid: str | None = None,
    expected_ag: str | None = None,
    expected_nonce: str | None = None,
    expected_chat_id: str | None = None,
    current_bridge_epoch: int | None = None,
) -> dict[str, Any]:
    """Validate the R16 identity tuple carried by a bridge/overlay envelope.

    Returns ``{"ok": bool, "code": str, "reason": str, "silent": bool}``.
    Epoch mismatches are silent drops (audit + drop without releasing the
    active lock) so a stale bridge tab can never corrupt the current turn.
    """

    if not isinstance(payload, dict):
        return {"ok": False, "code": "INVALID_ENVELOPE", "reason": "payload_not_dict", "silent": True}

    epoch_raw = payload.get("bridge_epoch")
    if epoch_raw is not None and current_bridge_epoch is not None:
        try:
            epoch_val = int(epoch_raw)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "code": "STALE_BRIDGE_EPOCH",
                "reason": "invalid_bridge_epoch",
                "silent": True,
            }
        if epoch_val != int(current_bridge_epoch):
            return {
                "ok": False,
                "code": "STALE_BRIDGE_EPOCH",
                "reason": f"epoch {epoch_val} != current {int(current_bridge_epoch)}",
                "silent": True,
            }

    if expected_sid:
        got_sid = payload.get("advisor_session_id") or payload.get("session_id")
        if got_sid and str(got_sid) != str(expected_sid):
            return {
                "ok": False,
                "code": "SESSION_MISMATCH",
                "reason": f"advisor_session_id {got_sid} != {expected_sid}",
                "silent": False,
            }
    if expected_ag:
        got_ag = payload.get("ag_session_id")
        if got_ag and str(got_ag) != str(expected_ag):
            return {
                "ok": False,
                "code": "SESSION_MISMATCH",
                "reason": f"ag_session_id {got_ag} != {expected_ag}",
                "silent": False,
            }
    if expected_nonce:
        got_nonce = payload.get("session_nonce")
        if got_nonce and str(got_nonce) != str(expected_nonce):
            return {
                "ok": False,
                "code": "SESSION_MISMATCH",
                "reason": "session_nonce_mismatch",
                "silent": False,
            }
    if expected_chat_id:
        got_chat = payload_chat_id(payload)
        if got_chat and str(got_chat) != str(expected_chat_id):
            return {
                "ok": False,
                "code": "CHAT_SESSION_MISMATCH",
                "reason": f"chat_id {got_chat} != {expected_chat_id}",
                "silent": False,
            }
    return {"ok": True, "code": "OK", "reason": "", "silent": False}
