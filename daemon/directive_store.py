"""REQ-010: local SQLite store for Gemini-lead directives, reports, facts, and scopes.

This module is intentionally offline (no network I/O, no background timers).
AdvisorLeadManager owns Hub HTTP calls and the one-shot wake notification.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from daemon.db import Database
from daemon.redactor import redact_secrets, redact_text, redact_value

DIRECTIVE_KINDS = frozenset({"task_packet"})
PERMISSION_MODES = frozenset({"plan", "acceptEdits"})
TARGET_DRIVERS = frozenset({"api_agent"})
REPORT_STATUSES = frozenset({"COMPLETED", "FAILED", "ABORTED"})
TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "ABORTED", "REJECTED", "EXPIRED"})
AGENT_SURFACE_ALLOWED_MODES = frozenset({"daily", "deep"})
COLLAB_MODES = ("daily", "deep", "gemini_lead")
DIRECTIVE_MAX_TTL_SECONDS = 3600
DIRECTIVE_DEFAULT_TTL_SECONDS = 600
FACTS_MAX_BYTES = 131072
FACTS_MAX_TTL_SECONDS = 3600
FACTS_MIN_TTL_SECONDS = 30
FACTS_MAX_ROWS_PER_WORKSPACE = 20
MAX_REPORT_SUMMARY_CHARS = 10000
MAX_ACCEPTANCE_CRITERIA = 20
MAX_ALLOWED_PATHS = 100
MAX_MODIFIED_PATHS = 200

_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_CODE_RE = re.compile(r"[^A-Za-z0-9_.\-: ]+")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
FORGED_CONFIRMATION_KEYS = frozenset(
    {
        "confirmedbyuser",
        "confirmed_by_user",
        "confirmedat",
        "confirmed_at",
        "released",
        "release",
        "forcerelease",
        "force_release",
        "claimtoken",
        "claim_token",
        "status",
    }
)


class DirectiveError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 400,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status_code = int(status_code)
        self.details = dict(details or {})


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def utc_now_iso() -> str:
    return to_iso(now_utc())


def parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_collab_mode(value: Any) -> str:
    clean = str(value or "").strip().lower()
    if clean in ("gemini_lead", "gemini-lead", "gemini lead", "lead"):
        return "gemini_lead"
    if clean == "deep":
        return "deep"
    return "daily"


def _redact_text(value: Any, max_len: int) -> str:
    raw = "" if value is None else str(value)
    cleaned = redact_secrets(raw.strip())
    cleaned = CONTROL_CHAR_RE.sub("", cleaned)
    return cleaned[:max_len]


def _safe_rel_path(value: Any, *, allow_dot: bool = False) -> str:
    if not isinstance(value, str):
        raise DirectiveError("INVALID_PATHS", "path must be a string", status_code=400)
    raw = value.strip().replace("\\", "/")
    if not raw or "\x00" in raw or CONTROL_CHAR_RE.search(raw):
        raise DirectiveError("INVALID_PATHS", "path is empty or contains control characters", status_code=400)
    if raw.startswith("/") or _DRIVE_RE.match(raw) or os.path.isabs(raw):
        raise DirectiveError("FORBIDDEN_PATH", "path must be workspace-relative", status_code=400)
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise DirectiveError("FORBIDDEN_PATH", "path must not escape the workspace", status_code=400)
    if not parts:
        if allow_dot:
            return "."
        raise DirectiveError("FORBIDDEN_PATH", "path must not be the workspace root", status_code=400)
    return "/".join(parts)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sanitize_json_value(
    value: Any,
    depth: int = 0,
    workspace_paths: Iterable[str] | None = None,
) -> Any:
    """Recursively redact strings/secret-looking fields and bound nesting."""
    if depth > 12:
        return "[TRUNCATED]"
    if isinstance(value, str):
        cleaned = redact_text(value, workspace_paths=workspace_paths)
        return cleaned[:20000]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, item in list(value.items())[:200]:
            key = str(raw_key)[:120]
            if re.search(r"(token|secret|password|api[_-]?key|authorization|cookie)", key, re.I):
                out[key] = "[REDACTED:SECRET_VALUE]" if item else item
            else:
                out[key] = _sanitize_json_value(item, depth + 1, workspace_paths=workspace_paths)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item, depth + 1, workspace_paths=workspace_paths) for item in list(value)[:200]]
    return redact_text(str(value), workspace_paths=workspace_paths)[:2000]


def _loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (ValueError, TypeError):
        return default


class DirectiveStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Low-level DB helpers
    # ------------------------------------------------------------------
    def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                row = self.db._conn.execute(sql, tuple(params)).fetchone()
                return dict(row) if row is not None else None

    def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                rows = self.db._conn.execute(sql, tuple(params)).fetchall()
                return [dict(row) for row in rows]

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(sql, tuple(params))
                    return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------
    @staticmethod
    def to_public_directive(row: Mapping[str, Any]) -> dict[str, Any]:
        """Serialize a stored directive into the Hub AdvisorDirectiveV1 camelCase shape."""
        criteria = _loads(row.get("acceptance_criteria_json"), [])
        if not isinstance(criteria, list):
            criteria = []
        allowed_paths = _loads(row.get("allowed_paths_json"), [])
        if not isinstance(allowed_paths, list):
            allowed_paths = []
        budget = _loads(row.get("budget_json"), {})
        if not isinstance(budget, dict):
            budget = {}
        out: dict[str, Any] = {
            "version": 1,
            "directiveId": str(row.get("directive_id") or ""),
            "chainId": str(row.get("chain_id") or row.get("directive_id") or ""),
            "hopCount": int(row.get("hop_count") or 1),
            "maxHops": int(row.get("max_hops") or 3),
            "status": str(row.get("status") or "PENDING_LOCAL_CONFIRMATION"),
            "workspacePath": str(row.get("workspace_path") or ""),
            "sessionId": str(row.get("ag_session_id") or ""),
            "kind": str(row.get("kind") or "task_packet"),
            "writeDomain": str(row.get("write_domain") or "."),
            "allowedPaths": [str(p) for p in allowed_paths],
            "permissionMode": str(row.get("permission_mode") or "plan"),
            "allowShell": False,
            "objective": str(row.get("objective") or ""),
            "acceptanceCriteria": [str(c) for c in criteria],
            "confirmedByUser": bool(int(row.get("confirmed_by_user") or 0)),
            "createdAt": str(row.get("created_at") or ""),
            "updatedAt": str(row.get("updated_at") or ""),
            "expiresAt": str(row.get("expires_at") or ""),
        }
        if row.get("snapshot_hash"):
            out["snapshotHash"] = str(row.get("snapshot_hash"))
        if row.get("confirmed_at"):
            out["confirmedAt"] = str(row.get("confirmed_at"))
        if row.get("target_driver"):
            out["targetDriver"] = str(row.get("target_driver"))
        if budget:
            out["budget"] = budget
        if row.get("claimed_at"):
            out["claimedAt"] = str(row.get("claimed_at"))
        return out

    @staticmethod
    def to_local_directive(row: Mapping[str, Any]) -> dict[str, Any]:
        pub = DirectiveStore.to_public_directive(row)
        pub["originSurface"] = str(row.get("origin_surface") or "")
        if row.get("rejected_at"):
            pub["rejectedAt"] = str(row.get("rejected_at"))
        if row.get("reject_reason"):
            pub["rejectReason"] = str(row.get("reject_reason"))
        if row.get("report_status"):
            pub["reportStatus"] = str(row.get("report_status"))
        return pub

    # ------------------------------------------------------------------
    # Directive lifecycle
    # ------------------------------------------------------------------
    def _expire_if_needed(self, row: Mapping[str, Any], now_iso: str) -> bool:
        if str(row.get("status") or "") not in (
            "PENDING_LOCAL_CONFIRMATION",
            "RELEASED",
        ):
            return False
        expires = parse_iso(row.get("expires_at"))
        now_dt = parse_iso(now_iso)
        if expires is None or now_dt is None or expires > now_dt:
            return False
        self._execute(
            "UPDATE advisor_directives SET status = 'EXPIRED', terminal_at = ?, updated_at = ? "
            "WHERE directive_id = ? AND status IN ('PENDING_LOCAL_CONFIRMATION', 'RELEASED')",
            (now_iso, now_iso, str(row["directive_id"])),
        )
        return True

    def expire_stale(self, now_iso: str | None = None) -> int:
        now = now_iso or utc_now_iso()
        return self._execute(
            "UPDATE advisor_directives SET status = 'EXPIRED', terminal_at = ?, updated_at = ? "
            "WHERE status IN ('PENDING_LOCAL_CONFIRMATION', 'RELEASED') AND expires_at <= ?",
            (now, now, now),
        )

    def get_directive(self, directive_id: str) -> dict[str, Any] | None:
        clean = str(directive_id or "").strip()
        if not clean:
            return None
        return self._fetchone(
            "SELECT * FROM advisor_directives WHERE directive_id = ?",
            (clean,),
        )

    def propose_directive(
        self,
        *,
        workspace_path: str,
        workspace_id: str,
        objective: str,
        acceptance_criteria: Iterable[Any] | None = None,
        permission_mode: str = "plan",
        write_domain: str = ".",
        allowed_paths: Iterable[Any] | None = None,
        advisor_session_id: str = "",
        ag_session_id: str = "",
        snapshot_hash: str = "",
        chain_id: str = "",
        hop_count: int = 1,
        max_hops: int = 3,
        budget: Mapping[str, Any] | None = None,
        ttl_seconds: int = DIRECTIVE_DEFAULT_TTL_SECONDS,
        origin_surface: str = "remote_mcp",
        kind: str = "task_packet",
        target_driver: str = "api_agent",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        kind_clean = str(kind or "").strip().lower()
        if kind_clean not in DIRECTIVE_KINDS:
            raise DirectiveError(
                "UNSUPPORTED_KIND",
                "Phase 1 only supports kind='task_packet'",
                status_code=400,
            )
        driver_clean = str(target_driver or "api_agent").strip().lower()
        if driver_clean not in TARGET_DRIVERS:
            raise DirectiveError(
                "TARGET_DRIVER_FORBIDDEN",
                "Only sandboxed targetDriver='api_agent' is allowed",
                status_code=403,
            )
        perm = str(permission_mode or "plan").strip()
        if perm not in PERMISSION_MODES:
            raise DirectiveError(
                "INVALID_PERMISSION_MODE",
                "permissionMode must be 'plan' or 'acceptEdits'",
                status_code=400,
            )
        obj_clean = _redact_text(objective, 4000)
        if not obj_clean:
            raise DirectiveError("INVALID_OBJECTIVE", "objective must be non-empty", status_code=400)

        raw_criteria = [] if acceptance_criteria is None else list(acceptance_criteria)
        if len(raw_criteria) > MAX_ACCEPTANCE_CRITERIA:
            raise DirectiveError(
                "TOO_MANY_CRITERIA",
                f"acceptanceCriteria supports at most {MAX_ACCEPTANCE_CRITERIA} entries",
                status_code=400,
            )
        criteria: list[str] = []
        for item in raw_criteria:
            if not isinstance(item, str):
                raise DirectiveError(
                    "INVALID_CRITERIA",
                    "acceptanceCriteria entries must be strings",
                    status_code=400,
                )
            cleaned = _redact_text(item, 1000)
            if cleaned:
                criteria.append(cleaned)

        domain_clean = _safe_rel_path(write_domain if write_domain is not None else ".", allow_dot=True)
        raw_paths = [] if allowed_paths is None else list(allowed_paths)
        if len(raw_paths) > MAX_ALLOWED_PATHS:
            raise DirectiveError(
                "TOO_MANY_ALLOWED_PATHS",
                f"allowedPaths supports at most {MAX_ALLOWED_PATHS} entries",
                status_code=400,
            )
        paths: list[str] = []
        for item in raw_paths:
            rel = _safe_rel_path(item, allow_dot=False)
            if rel not in paths:
                paths.append(rel)

        if isinstance(ttl_seconds, bool):
            ttl_seconds = DIRECTIVE_DEFAULT_TTL_SECONDS
        try:
            ttl = int(ttl_seconds)
        except (TypeError, ValueError):
            ttl = DIRECTIVE_DEFAULT_TTL_SECONDS
        ttl = max(30, min(DIRECTIVE_MAX_TTL_SECONDS, ttl))

        if isinstance(max_hops, bool):
            max_hops = 3
        try:
            max_hops_int = int(max_hops)
        except (TypeError, ValueError):
            max_hops_int = 3
        max_hops_int = max(1, min(3, max_hops_int))
        if isinstance(hop_count, bool):
            hop_count = 1
        try:
            hop_int = int(hop_count)
        except (TypeError, ValueError):
            hop_int = 1
        if hop_int < 1 or hop_int > max_hops_int:
            raise DirectiveError(
                "HOP_LIMIT_EXCEEDED",
                f"hopCount must be between 1 and {max_hops_int}",
                status_code=400,
            )

        safe_budget = _sanitize_json_value(dict(budget or {}))
        if not isinstance(safe_budget, dict):
            safe_budget = {}
        if len(_canonical_json(safe_budget).encode("utf-8")) > 2000:
            raise DirectiveError("BUDGET_TOO_LARGE", "budget payload is too large", status_code=400)

        snap_clean = _redact_text(snapshot_hash, 128)
        advisor_sid = str(advisor_session_id or "").strip()[:128]
        ag_sid = str(ag_session_id or "").strip()[:128]
        if advisor_sid and not ag_sid:
            session_row = self.db.get_session(advisor_sid)
            if session_row is not None:
                ag_sid = str(session_row.get("ag_session_id") or "").strip()[:128]
        if ag_sid and not advisor_sid:
            session_row = self.db.get_session_by_ag(ag_sid)
            if session_row is not None:
                advisor_sid = str(session_row.get("advisor_session_id") or "").strip()[:128]

        now_str = now_iso or utc_now_iso()
        now_dt = parse_iso(now_str) or now_utc()
        expires_str = to_iso(now_dt + timedelta(seconds=ttl))
        directive_id = "dir_" + uuid.uuid4().hex[:24]
        chain_clean = str(chain_id or "").strip()[:128] or ("chain_" + uuid.uuid4().hex[:16])
        origin_clean = str(origin_surface or "remote_mcp").strip()[:40] or "remote_mcp"
        ws_path_clean = str(workspace_path)
        ws_id_clean = str(workspace_id)

        self._execute(
            "INSERT INTO advisor_directives ("
            "directive_id, chain_id, hop_count, max_hops, status, workspace_id, workspace_path, "
            "advisor_session_id, ag_session_id, kind, permission_mode, allow_shell, objective, "
            "acceptance_criteria_json, write_domain, allowed_paths_json, target_driver, budget_json, "
            "snapshot_hash, origin_surface, confirmed_by_user, created_at, updated_at, expires_at"
            ") VALUES (?, ?, ?, ?, 'PENDING_LOCAL_CONFIRMATION', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
            (
                directive_id,
                chain_clean,
                hop_int,
                max_hops_int,
                ws_id_clean,
                ws_path_clean,
                advisor_sid,
                ag_sid,
                kind_clean,
                perm,
                obj_clean,
                json.dumps(criteria, ensure_ascii=False),
                domain_clean,
                json.dumps(paths, ensure_ascii=False),
                driver_clean,
                json.dumps(safe_budget, ensure_ascii=False, sort_keys=True),
                snap_clean,
                origin_clean,
                now_str,
                now_str,
                expires_str,
            ),
        )
        row = self.get_directive(directive_id)
        assert row is not None
        return row

    def confirm_directive(
        self,
        directive_id: str,
        *,
        paused: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if paused:
            raise DirectiveError(
                "WRITE_PAUSED",
                "Kill Switch is active; directive confirmation is paused",
                status_code=403,
            )
        clean = str(directive_id or "").strip()
        if not clean:
            raise DirectiveError("INVALID_DIRECTIVE", "directive_id is required", status_code=400)
        now = now_iso or utc_now_iso()
        row = self.get_directive(clean)
        if row is None:
            raise DirectiveError("DIRECTIVE_NOT_FOUND", f"directive not found: {clean}", status_code=404)
        if self._expire_if_needed(row, now):
            raise DirectiveError("DIRECTIVE_EXPIRED", "directive has expired", status_code=410)
        status = str(row.get("status") or "")
        if status != "PENDING_LOCAL_CONFIRMATION":
            raise DirectiveError(
                "INVALID_STATE",
                f"directive cannot be confirmed from status {status}",
                status_code=409,
            )
        count = self._execute(
            "UPDATE advisor_directives SET status = 'RELEASED', confirmed_by_user = 1, "
            "confirmed_at = ?, updated_at = ? "
            "WHERE directive_id = ? AND status = 'PENDING_LOCAL_CONFIRMATION' AND expires_at > ?",
            (now, now, clean, now),
        )
        if count != 1:
            refreshed = self.get_directive(clean)
            if refreshed is not None and str(refreshed.get("status")) == "EXPIRED":
                raise DirectiveError("DIRECTIVE_EXPIRED", "directive has expired", status_code=410)
            raise DirectiveError("CONFIRM_CONFLICT", "directive state changed before confirmation", status_code=409)
        updated = self.get_directive(clean)
        assert updated is not None
        return updated

    def reject_directive(
        self,
        directive_id: str,
        *,
        reason: str = "",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean = str(directive_id or "").strip()
        if not clean:
            raise DirectiveError("INVALID_DIRECTIVE", "directive_id is required", status_code=400)
        now = now_iso or utc_now_iso()
        row = self.get_directive(clean)
        if row is None:
            raise DirectiveError("DIRECTIVE_NOT_FOUND", f"directive not found: {clean}", status_code=404)
        status = str(row.get("status") or "")
        if status in TERMINAL_STATUSES:
            raise DirectiveError(
                "ALREADY_TERMINAL",
                f"directive is already terminal ({status})",
                status_code=409,
            )
        if status != "PENDING_LOCAL_CONFIRMATION":
            raise DirectiveError(
                "INVALID_STATE",
                f"directive cannot be rejected from status {status}",
                status_code=409,
            )
        reason_clean = _redact_text(reason, 500)
        count = self._execute(
            "UPDATE advisor_directives SET status = 'REJECTED', rejected_at = ?, reject_reason = ?, "
            "terminal_at = ?, updated_at = ? WHERE directive_id = ? AND status = 'PENDING_LOCAL_CONFIRMATION'",
            (now, reason_clean, now, now, clean),
        )
        if count != 1:
            raise DirectiveError("REJECT_CONFLICT", "directive state changed before rejection", status_code=409)
        updated = self.get_directive(clean)
        assert updated is not None
        return updated

    def list_inbox(
        self,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 50,
        now_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        now = now_iso or utc_now_iso()
        self.expire_stale(now)
        where: list[str] = []
        params: list[Any] = []
        if workspace_id:
            where.append("workspace_id = ?")
            params.append(str(workspace_id))
        if advisor_session_id:
            where.append("advisor_session_id = ?")
            params.append(str(advisor_session_id))
        if statuses:
            cleaned = [str(s).strip().upper() for s in statuses if str(s).strip()]
            if cleaned:
                placeholders = ",".join("?" for _ in cleaned)
                where.append(f"status IN ({placeholders})")
                params.extend(cleaned)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        lim = max(1, min(200, int(limit or 50)))
        rows = self._fetchall(
            f"SELECT * FROM advisor_directives{clause} ORDER BY created_at DESC LIMIT ?",
            (*params, lim),
        )
        return [self.to_local_directive(row) for row in rows]

    def next_released(
        self,
        *,
        workspace_id: str,
        allowed_ag_session_ids: Iterable[str],
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        now = now_iso or utc_now_iso()
        self.expire_stale(now)
        allowed = {str(s).strip() for s in allowed_ag_session_ids if str(s or "").strip()}
        rows = self._fetchall(
            "SELECT * FROM advisor_directives WHERE workspace_id = ? AND status = 'RELEASED' "
            "AND expires_at > ? ORDER BY created_at ASC LIMIT 50",
            (str(workspace_id), now),
        )
        for row in rows:
            ag_sid = str(row.get("ag_session_id") or "").strip()
            if not ag_sid or ag_sid not in allowed:
                continue
            if not bool(int(row.get("confirmed_by_user") or 0)):
                continue
            return self.to_public_directive(row)
        return None

    def claim_directive(
        self,
        directive_id: str,
        *,
        workspace_id: str,
        allowed_ag_session_ids: Iterable[str],
        claimed_at: str | None = None,
        paused: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if paused:
            raise DirectiveError(
                "WRITE_PAUSED",
                "Kill Switch is active; directive claims are paused",
                status_code=403,
            )
        clean = str(directive_id or "").strip()
        if not clean:
            raise DirectiveError("INVALID_DIRECTIVE", "directive_id is required", status_code=400)
        now = now_iso or utc_now_iso()
        row = self.get_directive(clean)
        if row is None:
            raise DirectiveError("CLAIM_CONFLICT", "directive does not exist or was already claimed", status_code=409)
        if self._expire_if_needed(row, now):
            raise DirectiveError("DIRECTIVE_EXPIRED", "directive has expired", status_code=410)
        if str(row.get("workspace_id") or "") != str(workspace_id):
            raise DirectiveError("WORKSPACE_MISMATCH", "directive belongs to another workspace", status_code=403)
        allowed = {str(s).strip() for s in allowed_ag_session_ids if str(s or "").strip()}
        ag_sid = str(row.get("ag_session_id") or "").strip()
        if not ag_sid or ag_sid not in allowed:
            raise DirectiveError(
                "SESSION_OUT_OF_SCOPE",
                "directive session is outside active Gemini-lead scope",
                status_code=403,
            )
        if str(row.get("status") or "") != "RELEASED":
            raise DirectiveError("CLAIM_CONFLICT", "directive is not in RELEASED state", status_code=409)
        if not bool(int(row.get("confirmed_by_user") or 0)):
            raise DirectiveError("UNCONFIRMED_DIRECTIVE", "directive lacks local user confirmation", status_code=409)
        claim_ts = now
        parsed_claim = parse_iso(claimed_at) if claimed_at else None
        if parsed_claim is not None:
            claim_ts = to_iso(parsed_claim)
        count = self._execute(
            "UPDATE advisor_directives SET status = 'CLAIMED', claimed_at = ?, claimed_by = 'hub_bridge', "
            "updated_at = ? WHERE directive_id = ? AND status = 'RELEASED' AND expires_at > ?",
            (claim_ts, now, clean, now),
        )
        if count != 1:
            raise DirectiveError("CLAIM_CONFLICT", "directive was already claimed", status_code=409)
        updated = self.get_directive(clean)
        assert updated is not None
        return updated

    def report_directive(
        self,
        directive_id: str,
        *,
        status: str,
        code: str = "",
        summary: str = "",
        modified_paths: Iterable[Any] | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        clean = str(directive_id or "").strip()
        if not clean:
            raise DirectiveError("INVALID_DIRECTIVE", "directive_id is required", status_code=400)
        status_clean = str(status or "").strip().upper()
        if status_clean not in REPORT_STATUSES:
            raise DirectiveError(
                "INVALID_REPORT_STATUS",
                "report status must be COMPLETED, FAILED, or ABORTED",
                status_code=400,
            )
        if summary is not None and not isinstance(summary, str):
            raise DirectiveError("INVALID_REPORT_SUMMARY", "summary must be a string", status_code=400)
        code_clean = _CODE_RE.sub("", _redact_text(code, 80)) if code else ""
        summary_clean = _redact_text(summary or "", MAX_REPORT_SUMMARY_CHARS)
        paths: list[str] = []
        if modified_paths is not None:
            if not isinstance(modified_paths, (list, tuple)):
                raise DirectiveError("INVALID_PATHS", "modifiedPaths must be a list", status_code=400)
            if len(modified_paths) > MAX_MODIFIED_PATHS:
                raise DirectiveError(
                    "TOO_MANY_MODIFIED_PATHS",
                    f"modifiedPaths supports at most {MAX_MODIFIED_PATHS} entries",
                    status_code=400,
                )
            for item in modified_paths:
                rel = _safe_rel_path(item, allow_dot=False)
                if rel not in paths:
                    paths.append(rel)

        now = now_iso or utc_now_iso()
        row = self.get_directive(clean)
        if row is None:
            raise DirectiveError("DIRECTIVE_NOT_FOUND", f"directive not found: {clean}", status_code=404)
        current_status = str(row.get("status") or "")
        if current_status in TERMINAL_STATUSES:
            raise DirectiveError(
                "ALREADY_TERMINAL",
                f"directive is already terminal ({current_status})",
                status_code=409,
            )
        if current_status != "CLAIMED":
            raise DirectiveError(
                "DIRECTIVE_NOT_CLAIMED",
                "directive must be CLAIMED before reporting",
                status_code=409,
            )
        report_id = "rep_" + uuid.uuid4().hex[:24]
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(
                        "UPDATE advisor_directives SET status = ?, report_status = ?, terminal_at = ?, "
                        "updated_at = ? WHERE directive_id = ? AND status = 'CLAIMED'",
                        (status_clean, status_clean, now, now, clean),
                    )
                    if int(cur.rowcount) != 1:
                        raise DirectiveError(
                            "ALREADY_TERMINAL",
                            "directive state changed before report could be recorded",
                            status_code=409,
                        )
                    self.db._conn.execute(
                        "INSERT INTO advisor_directive_reports "
                        "(report_id, directive_id, status, code, summary, modified_paths_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            report_id,
                            clean,
                            status_clean,
                            code_clean,
                            summary_clean,
                            json.dumps(paths, ensure_ascii=False),
                            now,
                        ),
                    )
        updated = self.get_directive(clean)
        assert updated is not None
        return {"reportId": report_id, "directive": self.to_public_directive(updated)}

    def latest_report(
        self,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> dict[str, Any] | None:
        where: list[str] = []
        params: list[Any] = []
        if workspace_id:
            where.append("d.workspace_id = ?")
            params.append(str(workspace_id))
        if advisor_session_id:
            where.append("d.advisor_session_id = ?")
            params.append(str(advisor_session_id))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        row = self._fetchone(
            "SELECT r.report_id, r.directive_id, r.status, r.code, r.summary, r.modified_paths_json, "
            "r.created_at FROM advisor_directive_reports r "
            "JOIN advisor_directives d ON d.directive_id = r.directive_id"
            f"{clause} ORDER BY r.created_at DESC LIMIT 1",
            tuple(params),
        )
        if row is None:
            return None
        return {
            "reportId": row["report_id"],
            "directiveId": row["directive_id"],
            "status": row["status"],
            "code": row["code"] or "",
            "at": row["created_at"],
            "summary": _redact_text(row.get("summary") or "", 200),
            "modifiedPaths": _loads(row.get("modified_paths_json"), []),
        }

    # ------------------------------------------------------------------
    # Boss facts
    # ------------------------------------------------------------------
    def store_facts(
        self,
        payload: Any,
        *,
        workspace_path: str = "",
        workspace_id: str = "",
        advisor_session_id: str = "",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise DirectiveError("INVALID_FACTS", "facts body must be a JSON object", status_code=400)
        raw_ws_obj = payload.get("workspace") if isinstance(payload.get("workspace"), Mapping) else {}
        raw_runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
        raw_ws_path = str(
            workspace_path
            or raw_ws_obj.get("workspacePath")
            or payload.get("workspacePath")
            or payload.get("workspace_path")
            or raw_runtime.get("workspacePath")
            or ""
        )
        safe_payload = _sanitize_json_value(dict(payload), workspace_paths=[raw_ws_path] if raw_ws_path else [])
        encoded = _canonical_json(safe_payload)
        if len(encoded.encode("utf-8")) > FACTS_MAX_BYTES:
            raise DirectiveError("FACTS_TOO_LARGE", "facts payload exceeds size limit", status_code=413)
        meta = safe_payload.get("meta") if isinstance(safe_payload.get("meta"), dict) else {}
        ws_obj = safe_payload.get("workspace") if isinstance(safe_payload.get("workspace"), dict) else {}
        runtime = safe_payload.get("runtime") if isinstance(safe_payload.get("runtime"), dict) else {}
        ws_path = raw_ws_path
        ws_id = str(
            workspace_id
            or ws_obj.get("workspaceId")
            or safe_payload.get("workspaceId")
            or safe_payload.get("workspace_id")
            or runtime.get("workspaceId")
            or ""
        )
        adv_sid = str(
            advisor_session_id
            or safe_payload.get("advisor_session_id")
            or safe_payload.get("advisorSessionId")
            or safe_payload.get("sessionId")
            or ws_obj.get("sessionId")
            or ""
        )[:128]
        now = now_iso or utc_now_iso()
        now_dt = parse_iso(now) or now_utc()
        facts_id = _redact_text(meta.get("factsId") or "", 128) or (
            "facts_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
        )
        computed_sha = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        facts_sha = _redact_text(meta.get("factsSha256") or "", 128) or computed_sha
        try:
            ttl = int(meta.get("ttlSec") or 600)
        except (TypeError, ValueError):
            ttl = 600
        if isinstance(meta.get("ttlSec"), bool):
            ttl = 600
        ttl = max(FACTS_MIN_TTL_SECONDS, min(FACTS_MAX_TTL_SECONDS, ttl))
        expires_at = to_iso(now_dt + timedelta(seconds=ttl))
        self._execute(
            "INSERT INTO advisor_boss_facts "
            "(facts_id, workspace_id, workspace_path, advisor_session_id, facts_sha256, facts_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(facts_id) DO UPDATE SET workspace_id=excluded.workspace_id, "
            "workspace_path=excluded.workspace_path, advisor_session_id=excluded.advisor_session_id, "
            "facts_sha256=excluded.facts_sha256, facts_json=excluded.facts_json, "
            "created_at=excluded.created_at, expires_at=excluded.expires_at",
            (facts_id, ws_id, ws_path, adv_sid, facts_sha, encoded, now, expires_at),
        )
        # Prune expired rows and bound retained rows per workspace.
        self._execute("DELETE FROM advisor_boss_facts WHERE expires_at <= ?", (now,))
        if ws_id:
            stale = self._fetchall(
                "SELECT facts_id FROM advisor_boss_facts WHERE workspace_id = ? "
                "ORDER BY created_at DESC LIMIT -1 OFFSET ?",
                (ws_id, FACTS_MAX_ROWS_PER_WORKSPACE),
            )
            for item in stale:
                self._execute("DELETE FROM advisor_boss_facts WHERE facts_id = ?", (item["facts_id"],))
        return {
            "ok": True,
            "factsId": facts_id,
            "factsSha256": facts_sha,
            "expiresAt": expires_at,
            "workspaceId": ws_id,
        }

    def get_latest_facts(
        self,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        now = now_iso or utc_now_iso()
        where = ["expires_at > ?"]
        params: list[Any] = [now]
        if workspace_id:
            where.append("(workspace_id = ? OR workspace_id = '')")
            params.append(str(workspace_id))
        if advisor_session_id:
            where.append("(advisor_session_id = ? OR advisor_session_id = '')")
            params.append(str(advisor_session_id))
        order = "created_at DESC"
        order_params: list[Any] = []
        if workspace_id:
            order = "(workspace_id = ?) DESC, " + order
            order_params.append(str(workspace_id))
        if advisor_session_id:
            order = "(advisor_session_id = ?) DESC, " + order
            order_params.append(str(advisor_session_id))
        row = self._fetchone(
            "SELECT * FROM advisor_boss_facts WHERE "
            + " AND ".join(where)
            + " ORDER BY "
            + order
            + " LIMIT 1",
            tuple(params) + tuple(order_params),
        )
        if row is None:
            return None
        facts = _loads(row.get("facts_json"), None)
        if not isinstance(facts, dict):
            return None
        facts = redact_value(facts, workspace_paths=[str(row.get("workspace_path") or "")])
        return {
            "facts": facts,
            "factsId": row.get("facts_id"),
            "factsSha256": row.get("facts_sha256"),
            "workspaceId": row.get("workspace_id") or None,
            "workspacePath": row.get("workspace_path") or "",
            "advisorSessionId": row.get("advisor_session_id") or "",
            "expiresAt": row.get("expires_at"),
            "storedAt": row.get("created_at"),
        }

    def count_prunable_facts(self) -> int:
        rows = self._fetchall("SELECT facts_id FROM advisor_boss_facts ORDER BY created_at DESC LIMIT -1 OFFSET 100")
        return len(rows)

    # ------------------------------------------------------------------
    # Lead session scope
    # ------------------------------------------------------------------
    def upsert_lead_session(
        self,
        advisor_session_id: str,
        *,
        ag_session_id: str,
        workspace_id: str,
        workspace_path: str,
        previous_architecture: Mapping[str, Any],
        allowed_session_ids: Iterable[str],
        parent_advisor_session_id: str = "",
        hub_connected: bool = True,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        adv_sid = str(advisor_session_id or "").strip()
        if not adv_sid:
            raise DirectiveError("INVALID_SESSION", "advisor_session_id is required", status_code=400)
        now = now_iso or utc_now_iso()
        scope_ids: list[str] = []
        for item in allowed_session_ids or []:
            sid = str(item or "").strip()
            if sid and sid not in scope_ids:
                scope_ids.append(sid)
        if ag_session_id and ag_session_id not in scope_ids:
            scope_ids.append(str(ag_session_id))
        self._execute(
            "INSERT INTO advisor_lead_sessions "
            "(advisor_session_id, ag_session_id, workspace_id, workspace_path, parent_advisor_session_id, "
            "session_ids_json, previous_architecture_json, status, hub_connected, entered_at, exited_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, '', ?) "
            "ON CONFLICT(advisor_session_id) DO UPDATE SET "
            "ag_session_id=excluded.ag_session_id, workspace_id=excluded.workspace_id, "
            "workspace_path=excluded.workspace_path, parent_advisor_session_id=excluded.parent_advisor_session_id, "
            "session_ids_json=excluded.session_ids_json, previous_architecture_json=excluded.previous_architecture_json, "
            "status='active', hub_connected=excluded.hub_connected, exited_at='', updated_at=excluded.updated_at",
            (
                adv_sid,
                str(ag_session_id or ""),
                str(workspace_id or ""),
                str(workspace_path or ""),
                str(parent_advisor_session_id or ""),
                json.dumps(scope_ids, ensure_ascii=False),
                _canonical_json(_sanitize_json_value(dict(previous_architecture or {}))),
                1 if hub_connected else 0,
                now,
                now,
            ),
        )
        row = self.get_lead_session(adv_sid)
        assert row is not None
        return row

    def get_lead_session(self, advisor_session_id: str) -> dict[str, Any] | None:
        clean = str(advisor_session_id or "").strip()
        if not clean:
            return None
        return self._fetchone(
            "SELECT * FROM advisor_lead_sessions WHERE advisor_session_id = ?",
            (clean,),
        )

    def list_active_lead_sessions(
        self,
        *,
        workspace_id: str | None = None,
        include_exit_pending: bool = False,
    ) -> list[dict[str, Any]]:
        statuses = ["active", "exit_pending"] if include_exit_pending else ["active"]
        placeholders = ",".join("?" for _ in statuses)
        params: list[Any] = list(statuses)
        if workspace_id:
            return self._fetchall(
                f"SELECT * FROM advisor_lead_sessions WHERE status IN ({placeholders}) AND workspace_id = ? "
                "ORDER BY entered_at ASC",
                (*params, str(workspace_id)),
            )
        return self._fetchall(
            f"SELECT * FROM advisor_lead_sessions WHERE status IN ({placeholders}) ORDER BY entered_at ASC",
            tuple(params),
        )

    def list_exit_pending(self, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit or 20)))
        return self._fetchall(
            "SELECT * FROM advisor_lead_sessions WHERE status = 'exit_pending' ORDER BY updated_at ASC LIMIT ?",
            (lim,),
        )

    def update_lead_scope(self, advisor_session_id: str, allowed_session_ids: Iterable[str]) -> dict[str, Any] | None:
        row = self.get_lead_session(advisor_session_id)
        if row is None:
            return None
        scope_ids: list[str] = []
        for item in allowed_session_ids or []:
            sid = str(item or "").strip()
            if sid and sid not in scope_ids:
                scope_ids.append(sid)
        self._execute(
            "UPDATE advisor_lead_sessions SET session_ids_json = ?, updated_at = ? WHERE advisor_session_id = ?",
            (json.dumps(scope_ids, ensure_ascii=False), utc_now_iso(), str(advisor_session_id)),
        )
        return self.get_lead_session(advisor_session_id)

    def mark_lead_exit_pending(self, advisor_session_id: str, *, now_iso: str | None = None) -> None:
        now = now_iso or utc_now_iso()
        self._execute(
            "UPDATE advisor_lead_sessions SET status = 'exit_pending', hub_connected = 0, updated_at = ? "
            "WHERE advisor_session_id = ? AND status IN ('active', 'exit_pending')",
            (now, str(advisor_session_id)),
        )

    def mark_lead_exited(self, advisor_session_ids: Iterable[str], *, now_iso: str | None = None) -> None:
        now = now_iso or utc_now_iso()
        for advisor_sid in advisor_session_ids:
            clean = str(advisor_sid or "").strip()
            if not clean:
                continue
            self._execute(
                "UPDATE advisor_lead_sessions SET status = 'exited', hub_connected = 0, exited_at = ?, updated_at = ? "
                "WHERE advisor_session_id = ?",
                (now, now, clean),
            )

    def lead_status_summary(
        self,
        *,
        advisor_session_id: str | None = None,
        workspace_id: str | None = None,
        kill_switch: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        now = now_iso or utc_now_iso()
        self.expire_stale(now)
        row = self.get_lead_session(advisor_session_id) if advisor_session_id else None
        if row is None and workspace_id:
            active_rows = self.list_active_lead_sessions(workspace_id=workspace_id, include_exit_pending=True)
            row = active_rows[0] if active_rows else None
        status = str(row.get("status") or "") if row is not None else ""
        active = status == "active"
        is_exit_pending = status == "exit_pending"
        ws_id = str((row or {}).get("workspace_id") or workspace_id or "")
        adv_sid = str((row or {}).get("advisor_session_id") or advisor_session_id or "")
        ag_sid = str((row or {}).get("ag_session_id") or "")
        scope_ids = _loads((row or {}).get("session_ids_json"), [])
        if not isinstance(scope_ids, list):
            scope_ids = []
        scope_clean = [str(s) for s in scope_ids if str(s or "").strip()]
        if ag_sid and ag_sid not in scope_clean:
            scope_clean.append(ag_sid)

        # Counts scoped to workspace (and session when available).
        count_where = ["workspace_id = ?"]
        count_params: list[Any] = [ws_id] if ws_id else ["__none__"]
        if not ws_id:
            count_where = ["1 = 0"]
        pending_confirm = 0
        released_count = 0
        claimed_count = 0
        if ws_id:
            counts_rows = self._fetchall(
                "SELECT status, COUNT(*) AS cnt FROM advisor_directives WHERE " + " AND ".join(count_where) + " GROUP BY status",
                tuple(count_params),
            )
            by_status = {str(r["status"]): int(r["cnt"]) for r in counts_rows}
            pending_confirm = int(by_status.get("PENDING_LOCAL_CONFIRMATION", 0))
            released_count = int(by_status.get("RELEASED", 0))
            claimed_count = int(by_status.get("CLAIMED", 0))
        last_report = self.latest_report(workspace_id=ws_id or None, advisor_session_id=adv_sid or None)
        hub_boss = bool(active and ws_id)
        return {
            "active": active,
            "status": status or "inactive",
            "hub_boss": hub_boss,
            "hub_connected": bool(active and row is not None and int(row.get("hub_connected") or 0) == 1),
            "exit_pending": is_exit_pending,
            "workspace_id": ws_id or None,
            "advisor_session_id": adv_sid or None,
            "ag_session_id": ag_sid or None,
            "scope_session_ids": scope_clean,
            "pending_confirmations": pending_confirm,
            "released_directives": released_count,
            "claimed_directives": claimed_count,
            "kill_switch": bool(kill_switch),
            "last_report": last_report,
            "entered_at": str((row or {}).get("entered_at") or "") or None,
        }
