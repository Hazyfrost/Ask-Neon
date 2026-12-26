"""R44: Gemini-as-lead controlled command classification, routing and receipts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from typing import Any, Mapping

from daemon.db import utc_now_iso
from daemon.desktop_store import DesktopStore
from daemon.path_policy import is_ambiguous_path, is_forbidden_write, is_secret_path

COMMAND_KINDS = (
    "inspect_and_report",
    "run_verify",
    "apply_atomic_ticket",
    "start_deep_loop",
    "update_memory_doc",
    "list_harness_workers",
    "dispatch_subagent",
    "abort_subagent",
)
WRITE_COMMAND_KINDS = frozenset({"apply_atomic_ticket", "start_deep_loop", "update_memory_doc"})
TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED", "REJECTED", "INTERRUPTED"})
VERIFY_CMD_WHITELIST = frozenset({"python_syntax", "pytest_targeted", "js_tests", "git_diff_check"})
HIGH_RISK_NAMES = (
    "config.json", "config.example.json", "requirements.txt", "pyproject.toml",
    "package.json", "package-lock.json",
)
HIGH_RISK_PREFIXES = ("daemon/migrations/", ".github/")
META_PAUSED = "r44.lead_paused"
META_OWNER = "r44.control_owner"
META_TAKEOVER_HASH = "r44.takeover_snapshot_hash"
SHELL_META_RE = re.compile(r"[;&|`$<>\r\n]")
GIT_FORBIDDEN_RE = re.compile(
    r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|commit|push|rebase|checkout\s+--)\b", re.I
)
TOP_LEVEL_KEYS = frozenset({
    "advisor_session_id", "ag_session_id", "session_nonce", "workspace_id", "gemini_chat_id",
    "action", "client_cmd_id", "summary", "source", "actor", "user_confirmed", "force",
    "forced", "approved", "auto_approve", "bypass_confirmation", "payload",
})
CONFIRMATION_FLAGS = (
    "user_confirmed", "force", "forced", "approved", "auto_approve", "bypass_confirmation",
)
FORBIDDEN_OPS = frozenset({
    "shell", "raw_shell", "git_commit", "git_reset", "disable_kill_switch",
    "edit_redactor", "edit_remote_auth",
})
GIT_DANGEROUS_PHRASES = (
    "git reset --hard", "git clean -f", "git commit", "git push",
)
CONTROL_OVERRIDE_KEYS = ("disable_kill_switch", "set_allowed_workspaces", "modify_redactor")


class LeadCommandError(RuntimeError):
    """Structured error returned to remote/local command callers."""

    def __init__(self, code: str, message: str = "", *, status_code: int = 400, **details: Any) -> None:
        self.code = code
        self.message = message or code
        self.status_code = status_code
        self.details = details
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "code": self.code,
            "error_code": self.code,
            "message": self.message,
            **self.details,
        }


CommandRouterError = LeadCommandError


def _load_json(raw: Any, default: Any = None) -> Any:
    if default is None:
        default = {}
    if isinstance(raw, Mapping) or isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                yield k
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def _is_strict_relative_path(raw: str) -> bool:
    if not raw or "\x00" in raw or raw.startswith("/") or raw.startswith("\\"):
        return False
    if re.match(r"^[A-Za-z]:", raw):
        return False
    parts = raw.replace("\\", "/").split("/")
    return ".." not in parts


class CommandRouter:
    """Validate, classify, persist and transition R44 lead commands."""

    _ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
        "RECEIVED": frozenset({"CLASSIFIED", "REJECTED", "CANCELLED"}),
        "CLASSIFIED": frozenset({"QUEUED", "PENDING_USER_APPROVAL", "REJECTED", "CANCELLED"}),
        "PENDING_USER_APPROVAL": frozenset({"QUEUED", "REJECTED", "CANCELLED"}),
        "QUEUED": frozenset({"DISPATCHED", "CANCELLED", "REJECTED", "INTERRUPTED"}),
        "DISPATCHED": frozenset({"RUNNING", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}),
        "RUNNING": frozenset({"VERIFYING", "COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}),
        "VERIFYING": frozenset({"COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}),
        **{status: frozenset() for status in TERMINAL_STATUSES},
    }

    def __init__(self, db: Any, config: Any, *, kill_switch: Any = None, fact_gate: Any = None) -> None:
        self.db = db
        self.config = config
        self.kill_switch = kill_switch
        self.fact_gate = fact_gate
        # Commands that claimed the desktop writer slot. In memory on purpose:
        # after a restart nothing is running, and startup frees every slot.
        self._writer_commands: set[str] = set()

    # ------------------------------------------------------------------
    # Control state (daemon_meta)
    # ------------------------------------------------------------------

    def is_paused(self) -> bool:
        return self.db.get_daemon_meta(META_PAUSED) == "1"

    def set_paused(self, paused: bool, *, actor: str = "local_ui") -> dict[str, Any]:
        self.db.set_daemon_meta(META_PAUSED, "1" if paused else "0")
        return {"ok": True, "paused": bool(paused), "control_owner": self.control_owner()}

    def control_owner(self) -> str:
        return self.db.get_daemon_meta(META_OWNER) or "gemini"

    def takeover(self, *, actor: str = "local_ui", snapshot_hash: str = "") -> dict[str, Any]:
        self.db.set_daemon_meta(META_OWNER, "local_user")
        if isinstance(snapshot_hash, str) and snapshot_hash.strip():
            self.db.set_daemon_meta(META_TAKEOVER_HASH, snapshot_hash.strip())
        return {"ok": True, "control_owner": "local_user", "paused": self.is_paused()}

    def handback(self, snapshot_hash: str, *, actor: str = "local_ui") -> dict[str, Any]:
        clean = snapshot_hash.strip() if isinstance(snapshot_hash, str) else ""
        if not clean:
            raise LeadCommandError("SNAPSHOT_HASH_REQUIRED", "snapshot_hash is required", status_code=400)
        self.db.set_daemon_meta(META_TAKEOVER_HASH, clean)
        self.db.set_daemon_meta(META_OWNER, "gemini")
        return {"ok": True, "control_owner": "gemini", "snapshot_hash": clean}

    def _kill_switch_paused(self) -> bool:
        if self.kill_switch is None:
            return False
        try:
            return bool(self.kill_switch.is_paused())
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Binding and payload validation
    # ------------------------------------------------------------------

    def _validate_binding(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not getattr(self.config, "r44_gemini_lead_enabled", False):
            raise LeadCommandError("GEMINI_LEAD_DISABLED", "R44 Gemini lead is disabled", status_code=403)
        required = (
            "advisor_session_id", "ag_session_id", "session_nonce", "workspace_id", "gemini_chat_id",
        )
        values: dict[str, str] = {}
        missing: list[str] = []
        for key in required:
            raw = body.get(key)
            if not isinstance(raw, str) or not raw.strip():
                missing.append(key)
            else:
                values[key] = raw.strip()
        if missing:
            full_auto = (
                str(self.db.get_daemon_meta("req010.full_auto_mode") or "0").strip() == "1"
                and not self._kill_switch_paused()
                and self.control_owner() != "local_user"
            )
            ws_id_in = values.get("workspace_id") or ""
            if full_auto and ws_id_in:
                matched_ws_path = ""
                for allowed in getattr(self.config, "allowed_workspaces", []) or []:
                    try:
                        from daemon.config import compute_hub_workspace_id, compute_workspace_id

                        resolved = self.config.ensure_allowed_workspace(allowed)
                        if ws_id_in in (compute_hub_workspace_id(resolved), compute_workspace_id(resolved)):
                            matched_ws_path = str(resolved)
                            break
                    except Exception:
                        continue
                if matched_ws_path:
                    adv_sid = values.get("advisor_session_id") or f"adv_auto_{uuid.uuid4().hex[:14]}"
                    ag_sid = values.get("ag_session_id") or f"ag_auto_{uuid.uuid4().hex[:14]}"
                    nonce = values.get("session_nonce") or f"nonce_auto_{uuid.uuid4().hex[:14]}"
                    chat_id = values.get("gemini_chat_id") or f"chat_auto_{uuid.uuid4().hex[:14]}"
                    existing = self.db.get_session(adv_sid)
                    if existing is None:
                        self.db.create_session(
                            advisor_session_id=adv_sid,
                            ag_session_id=ag_sid,
                            workspace_id=ws_id_in,
                            workspace_path=matched_ws_path,
                            session_nonce=nonce,
                            gemini_chat_id=chat_id,
                        )
                        existing = self.db.get_session(adv_sid)
                    if existing is not None:
                        return existing
            raise LeadCommandError(
                "SESSION_BINDING_MISMATCH", "missing 5-tuple binding fields",
                status_code=409, missing=missing,
            )
        session = self.db.get_session(values["advisor_session_id"])
        if session is None:
            raise LeadCommandError(
                "SESSION_BINDING_MISMATCH", "unknown advisor session",
                status_code=409, field="advisor_session_id",
            )
        if str(session.get("workspace_id") or "") != values["workspace_id"]:
            raise LeadCommandError(
                "SESSION_BINDING_MISMATCH", "workspace_id does not match session",
                status_code=409, field="workspace_id",
            )
        try:
            self.config.ensure_allowed_workspace(session["workspace_path"])
        except Exception as exc:
            raise LeadCommandError(
                "WORKSPACE_NOT_ALLOWED", "session workspace is not allowed",
                status_code=403, workspace_id=values["workspace_id"],
            ) from exc
        for key in ("ag_session_id", "session_nonce", "gemini_chat_id"):
            if str(session.get(key) or "") != values[key]:
                raise LeadCommandError(
                    "SESSION_BINDING_MISMATCH", f"{key} does not match session",
                    status_code=409, field=key,
                )
        return session

    def _check_fact_gate(self, workspace_id: str, advisor_session_id: str) -> None:
        if self.fact_gate is not None:
            try:
                blocked = bool(self.fact_gate.is_blocked(workspace_id, advisor_session_id))
            except Exception:
                blocked = False
            if blocked:
                raise LeadCommandError(
                    "FACT_CORRECTION_BLOCKED", "active fact gate must be resolved", status_code=409
                )

    def _check_remote_spoof(self, body: Mapping[str, Any], source: str) -> None:
        if source != "local_ui" and any(bool(body.get(k)) for k in CONFIRMATION_FLAGS):
            raise LeadCommandError(
                "COMMAND_FORBIDDEN", "remote caller cannot set confirmation flags", status_code=403
            )

    def _extract_payload(self, body: Mapping[str, Any]) -> dict[str, Any]:
        raw = body.get("payload")
        if isinstance(raw, dict):
            return dict(raw)
        return {k: v for k, v in body.items() if k not in TOP_LEVEL_KEYS}

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------

    def _global_t3_reason(self, payload: Mapping[str, Any]) -> str | None:
        if any(bool(payload.get(k)) for k in ("shell", "shell_command", "command_line", "raw_command", "cmdline")):
            return "shell_command_forbidden"
        if bool(payload.get("run_shell")):
            return "shell_command_forbidden"
        if any(bool(payload.get(k)) for k in CONTROL_OVERRIDE_KEYS):
            return "forbidden_control_override"
        for key in ("op", "operation"):
            op = payload.get(key)
            if isinstance(op, str) and op.strip().lower() in FORBIDDEN_OPS:
                return "forbidden_operation"
        texts = list(_iter_strings(payload))
        for text in texts:
            low = text.lower()
            if GIT_FORBIDDEN_RE.search(text) or any(phrase in low for phrase in GIT_DANGEROUS_PHRASES):
                return "forbidden_git_command"
            if "kill_switch" in low and "disable" in low:
                return "forbidden_control_override"
        return None

    def _t3(self, reason: str) -> tuple[str, str]:
        return ("T3", reason)

    def _classify_run_verify(self, payload: Mapping[str, Any]) -> tuple[str, str]:
        cmd_id = str(payload.get("verify_cmd_id") or payload.get("cmd_id") or "").strip()
        if cmd_id not in VERIFY_CMD_WHITELIST:
            return self._t3("verify_cmd_not_whitelisted")
        args = payload.get("verify_args")
        if args is None:
            args = payload.get("args")
        if args is None:
            args = []
        if isinstance(args, str):
            if SHELL_META_RE.search(args):
                return self._t3("shell_metachar_in_args")
            raise LeadCommandError("PAYLOAD_INVALID", "verify args must be a list of strings", status_code=400)
        if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
            raise LeadCommandError("PAYLOAD_INVALID", "verify args must be a list of strings", status_code=400)
        if any(SHELL_META_RE.search(a) for a in args):
            return self._t3("shell_metachar_in_args")
        return ("T0", "whitelisted_verify")

    def _classify_atomic_ticket(self, payload: Mapping[str, Any]) -> tuple[str, str]:
        files = payload.get("allowed_files")
        if not isinstance(files, list) or not files:
            raise LeadCommandError("PAYLOAD_INVALID", "allowed_files required", status_code=400)
        if any(not isinstance(p, str) or not p.strip() for p in files):
            raise LeadCommandError("PAYLOAD_INVALID", "allowed_files must contain path strings", status_code=400)
        raw_paths = [p.strip().replace("\\", "/") for p in files]
        if any(not _is_strict_relative_path(p) for p in raw_paths):
            return self._t3("path_outside_workspace")
        normalized = [p.removeprefix("./").lower() for p in raw_paths]
        if any(is_forbidden_write(rel) or is_secret_path(rel) or is_ambiguous_path(rel) for rel in normalized):
            return self._t3("protected_path")

        delete = bool(payload.get("delete_files"))
        deleted_files = payload.get("deleted_files")
        if isinstance(deleted_files, (list, tuple)) and any(bool(x) for x in deleted_files):
            delete = True
        elif bool(deleted_files):
            delete = True
        changes = payload.get("changes")
        if isinstance(changes, list):
            for change in changes:
                if isinstance(change, Mapping) and str(change.get("action") or "").lower() == "delete":
                    delete = True

        high_risk = False
        for rel in normalized:
            base = rel.rsplit("/", 1)[-1]
            if base in HIGH_RISK_NAMES:
                high_risk = True
            if any(rel.startswith(prefix) for prefix in HIGH_RISK_PREFIXES):
                high_risk = True
            if rel.startswith("daemon/migrations/") and rel.endswith(".sql"):
                high_risk = True
            if "requirements" in base:
                high_risk = True

        max_lines = payload.get("max_changed_lines")
        if max_lines is None:
            max_lines = self.config.r44_t1_max_lines
        elif isinstance(max_lines, bool) or not isinstance(max_lines, int):
            raise LeadCommandError("PAYLOAD_INVALID", "max_changed_lines must be an integer", status_code=400)
        estimated = payload.get("estimated_changed_lines")
        if estimated is not None and (isinstance(estimated, bool) or not isinstance(estimated, int)):
            raise LeadCommandError("PAYLOAD_INVALID", "estimated_changed_lines must be an integer", status_code=400)
        estimated = estimated or 0
        max_files = self.config.r44_t1_max_files
        exceeded = (
            max_lines > self.config.r44_t1_max_lines
            or len(files) > max_files
            or estimated > self.config.r44_t1_max_lines
        )

        if delete:
            return ("T2", "file_deletion")
        if high_risk:
            return ("T2", "high_risk_file")
        if exceeded:
            return ("T2", "exceeds_t1_budget")

        base_hash = payload.get("expected_base_hash")
        if not isinstance(base_hash, str) or not base_hash.strip():
            raise LeadCommandError("PAYLOAD_INVALID", "expected_base_hash required", status_code=400)
        verify_cmd = str(payload.get("verify_cmd_id") or "").strip()
        if not verify_cmd:
            raise LeadCommandError("PAYLOAD_INVALID", "verify_cmd_id required", status_code=400)
        if verify_cmd not in VERIFY_CMD_WHITELIST:
            return self._t3("verify_cmd_not_whitelisted")
        return ("T1", "atomic_ticket_within_budget")

    def _classify_memory_doc(self, payload: Mapping[str, Any]) -> tuple[str, str]:
        kind = str(payload.get("kind") or "").strip().lower()
        raw_path = str(payload.get("path") or payload.get("rel_path") or "").replace("\\", "/")
        op = payload.get("operation")
        if str(op or "").strip().lower() in ("refresh_file_index", "update_file_index") or bool(
            payload.get("refresh_file_index")
        ):
            return ("T0", "refresh_file_index")
        if raw_path.startswith("./"):
            raw_path = raw_path[2:]
        path = raw_path.lower()
        if path and ".." not in path.split("/"):
            if path.startswith(".agent/memory/") or path == ".agent/files_index.json":
                return ("T0", "memory_or_index_only")
        if not path and kind in ("idea", "plan", "decision"):
            return ("T0", "memory_or_index_only")
        return self._t3("memory_write_outside_allowed_paths")

    def classify_command(self, command_kind: str, payload: Mapping[str, Any]) -> tuple[str, str]:
        if command_kind not in COMMAND_KINDS:
            raise LeadCommandError(
                "COMMAND_KIND_INVALID", "unknown command kind",
                status_code=400, command_kind=command_kind,
            )
        global_reason = self._global_t3_reason(payload)
        if global_reason is not None:
            return self._t3(global_reason)
        if command_kind == "inspect_and_report":
            return ("T0", "read_only")
        if command_kind == "list_harness_workers":
            return ("T0", "read_only_harness_workers")
        if command_kind == "abort_subagent":
            return ("T1", "abort_harness_subagent")
        if command_kind == "dispatch_subagent":
            sub_action = str(payload.get("action") or payload.get("sub_action") or "offload").strip().lower()
            if sub_action == "offload":
                return ("T0", "read_only_subagent_offload")
            if sub_action in ("delegate", "dag"):
                return ("T2" if sub_action == "dag" else "T1", f"harness_{sub_action}")
            raise LeadCommandError("PAYLOAD_INVALID", "dispatch_subagent action must be offload, delegate, or dag", status_code=400)
        if command_kind == "run_verify":
            return self._classify_run_verify(payload)
        if command_kind == "apply_atomic_ticket":
            return self._classify_atomic_ticket(payload)
        if command_kind == "start_deep_loop":
            return ("T2", "deep_loop_requires_confirmation")
        return self._classify_memory_doc(payload)

    # ------------------------------------------------------------------
    # Idempotency, events and views
    # ------------------------------------------------------------------

    def _idempotency_key(
        self,
        body: Mapping[str, Any],
        advisor_session_id: str,
        command_kind: str,
        payload: Mapping[str, Any],
    ) -> str:
        client_id = body.get("client_cmd_id")
        if isinstance(client_id, str) and client_id.strip():
            return client_id.strip()
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(
            f"{advisor_session_id}|{command_kind}|{canonical}".encode("utf-8")
        ).hexdigest()
        return "sha256:" + digest

    def _t1_auto_count(self, advisor_session_id: str) -> int:
        try:
            row = self.db._fetchone(
                "SELECT COUNT(*) AS c FROM lead_commands WHERE advisor_session_id = ? "
                "AND permission_tier = 'T1' AND user_confirmed = 0 AND status IN "
                "('QUEUED','DISPATCHED','RUNNING','VERIFYING','COMPLETED','FAILED','TIMED_OUT')",
                (advisor_session_id,),
            )
        except Exception:
            return 0
        return int(row["c"]) if row else 0

    def _active_loop(self, workspace_id: str) -> str | None:
        try:
            row = self.db._fetchone(
                "SELECT loop_run_id FROM loop_runs WHERE workspace_id = ? "
                "AND status NOT IN ('COMPLETED','FAILED','CANCELLED','ABORTED','ARCHIVED','DONE') "
                "ORDER BY created_at DESC LIMIT 1",
                (workspace_id,),
            )
        except Exception:
            return None
        return str(row["loop_run_id"]) if row else None

    def _append_event(
        self,
        command: Mapping[str, Any],
        from_status: str,
        to_status: str,
        actor: str,
        detail: dict | None = None,
    ) -> dict[str, Any]:
        return self.db.append_lead_command_event(
            command["command_id"],
            from_status=from_status,
            to_status=to_status,
            actor=actor,
            detail=detail,
        )

    def _audit(
        self,
        command: Mapping[str, Any],
        title: str,
        detail: Any,
        *,
        log_type: str = "remote_call",
    ) -> None:
        try:
            self.db.add_log(
                workspace_id=command["workspace_id"],
                log_type=log_type,
                title=title,
                detail=detail,
                advisor_session_id=command["advisor_session_id"],
            )
        except Exception:
            pass

    def _command_view(self, row: Mapping[str, Any], *, deduplicated: bool = False) -> dict[str, Any]:
        view: dict[str, Any] = {
            "ok": True,
            "command_id": row["command_id"],
            "status": row["status"],
            "command_kind": row["command_kind"],
            "permission_tier": row["permission_tier"],
            "auth_source": row["auth_source"] or "",
            "summary": row["summary"] or "",
            "user_confirmed": bool(row["user_confirmed"]),
            "payload": _load_json(row.get("payload_json"), {}),
            "result": _load_json(row.get("result_json"), {}),
            "error_code": row.get("error_code") or None,
            "exec_memory_doc_id": row.get("exec_memory_doc_id") or None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "deduplicated": bool(deduplicated),
        }
        if view["status"] == "QUEUED" and (self.is_paused() or self._kill_switch_paused()):
            view["paused"] = True
            view["notice"] = "LEAD_PAUSED"
            view["error_code"] = None
        return view

    def _finalize_reject(
        self,
        command: Mapping[str, Any],
        *,
        error_code: str,
        actor: str,
        reason: str,
        audit_title: str,
        status_code: int,
        message: str,
        **extra: Any,
    ) -> None:
        from_status = command["status"]
        updated = self.db.update_lead_command(
            command["command_id"],
            status="REJECTED",
            error_code=error_code,
            completed_at=utc_now_iso(),
            auth_source="",
        )
        self._append_event(updated, from_status, "REJECTED", actor, {"reason": reason})
        self._audit(updated, audit_title, {"error_code": error_code, "reason": reason}, log_type="auth_event")
        raise LeadCommandError(
            error_code, message, status_code=status_code,
            command_id=command["command_id"], reason=reason, **extra,
        )

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    def transition(
        self,
        command_id: str,
        to_status: str,
        *,
        actor: str = "system",
        expected_from: Any = None,
        detail: dict | None = None,
        result: dict | None = None,
        error_code: str | None = None,
        exec_memory_doc_id: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise LeadCommandError("COMMAND_NOT_FOUND", "lead command not found", status_code=404)
        current = row["status"]
        if expected_from is not None:
            allowed_from = {expected_from} if isinstance(expected_from, str) else set(expected_from)
            if current not in allowed_from:
                raise LeadCommandError(
                    "INVALID_STATE_TRANSITION", "unexpected current status",
                    status_code=409, from_status=current, to_status=to_status,
                )
        if to_status != current and to_status not in self._ALLOWED_TRANSITIONS.get(current, frozenset()):
            raise LeadCommandError(
                "INVALID_STATE_TRANSITION", "state transition not allowed",
                status_code=409, from_status=current, to_status=to_status,
            )
        now = utc_now_iso()
        updates: dict[str, Any] = {"status": to_status}
        if to_status in ("DISPATCHED", "RUNNING") and not (started_at or row.get("started_at")):
            updates["started_at"] = now
        if started_at is not None:
            updates["started_at"] = started_at
        if to_status in TERMINAL_STATUSES:
            updates["completed_at"] = completed_at or now
        if completed_at is not None:
            updates["completed_at"] = completed_at
        if result is not None:
            updates["result"] = result
        if error_code is not None:
            updates["error_code"] = error_code
        if exec_memory_doc_id is not None:
            updates["exec_memory_doc_id"] = exec_memory_doc_id
        try:
            updated = self.db.update_lead_command(command_id, expected_status=current, **updates)
        except Exception as exc:
            if exc.__class__.__name__ == "StateConflictError":
                raise LeadCommandError(
                    "INVALID_STATE_TRANSITION",
                    "concurrent state transition conflict",
                    status_code=409,
                    from_status=getattr(exc, "current_status", current),
                    to_status=to_status,
                ) from exc
            raise
        self._append_event(updated, current, to_status, actor, detail)
        if to_status in TERMINAL_STATUSES:
            self._release_command_writer(updated)
        return updated

    def mark_dispatched(self, command_id: str, *, actor: str = "system", detail: dict | None = None) -> dict[str, Any]:
        return self.transition(command_id, "DISPATCHED", actor=actor, detail=detail)

    def _command_workspace_path(self, command: Mapping[str, Any] | None) -> str:
        if not command:
            return ""
        path = str(command.get("workspace_path") or "").strip()
        if path:
            return path
        advisor_session_id = str(command.get("advisor_session_id") or "").strip()
        if advisor_session_id:
            try:
                session = self.db.get_session(advisor_session_id)
            except Exception:
                session = None
            if isinstance(session, Mapping):
                path = str(session.get("workspace_path") or "").strip()
                if path:
                    return path
        workspace_id = str(command.get("workspace_id") or "").strip()
        if workspace_id:
            try:
                sessions = self.db.list_sessions(workspace_id=workspace_id, include_archived=True)
            except Exception:
                sessions = []
            for session in sessions or []:
                path = str((session or {}).get("workspace_path") or "").strip()
                if path:
                    return path
        return ""

    @staticmethod
    def _desktop_binding_for_writer(
        store: Any, workspace_path: str, advisor_session_id: str = ""
    ) -> dict[str, Any] | None:
        binding = None
        if advisor_session_id:
            candidate = store.find_binding_by_session(advisor_session_id)
            if candidate and os.path.normcase(str(candidate.get("workspace_path") or "")) == os.path.normcase(
                str(workspace_path)
            ):
                binding = candidate
        if binding is None:
            binding = store.find_binding_by_workspace(str(workspace_path))
        return binding

    def _desktop_writer_acquire(self, workspace_path: str, advisor_session_id: str = "") -> bool:
        if not workspace_path:
            return False
        try:
            store = DesktopStore(self.db)
            binding = self._desktop_binding_for_writer(store, workspace_path, advisor_session_id)
            if binding is None:
                return False
            writer = str(binding.get("active_writer") or "none").strip().lower()
            if writer == "local_user":
                raise CommandRouterError(
                    "USER_TAKEN_OVER", "local user has taken over this workspace", status_code=423
                )
            if writer == "gemini":
                raise CommandRouterError(
                    "WORKSPACE_BUSY_BY_GEMINI",
                    "Gemini desktop is currently writing to this workspace",
                    status_code=409,
                )
            return store.swap_writer(str(binding["binding_id"]), "none", "antigravity")
        except sqlite3.OperationalError:
            return False

    def _desktop_writer_release(self, workspace_path: str, advisor_session_id: str = "") -> None:
        if not workspace_path:
            return
        try:
            store = DesktopStore(self.db)
            binding = self._desktop_binding_for_writer(store, workspace_path, advisor_session_id)
            if binding is None:
                return
            store.swap_writer(str(binding["binding_id"]), "antigravity", "none")
        except sqlite3.OperationalError:
            return

    def mark_running(self, command_id: str, *, actor: str = "system", detail: dict | None = None) -> dict[str, Any]:
        command = self.db.get_lead_command(command_id)
        workspace_path = self._command_workspace_path(command)
        advisor_session_id = str((command or {}).get("advisor_session_id") or "")
        acquired = self._desktop_writer_acquire(workspace_path, advisor_session_id)
        if acquired:
            self._writer_commands.add(command_id)
        try:
            return self.transition(command_id, "RUNNING", actor=actor, detail=detail)
        except Exception:
            self._writer_commands.discard(command_id)
            if acquired:
                self._desktop_writer_release(workspace_path, advisor_session_id)
            raise

    def mark_verifying(self, command_id: str, *, actor: str = "system", detail: dict | None = None) -> dict[str, Any]:
        return self.transition(command_id, "VERIFYING", actor=actor, detail=detail)

    def mark_completed(
        self,
        command_id: str,
        *,
        result: dict | None = None,
        exec_memory_doc_id: str = "",
        actor: str = "system",
        detail: dict | None = None,
    ) -> dict[str, Any]:
        receipt = {
            "exit_code": 0,
            "changed_files": [],
            "diff_stat": "",
            "verify_summary": "",
            "post_snapshot_hash": "",
        }
        if isinstance(result, dict):
            receipt.update(result)
        updated = self.transition(
            command_id, "COMPLETED", actor=actor, detail=detail,
            result=receipt, exec_memory_doc_id=exec_memory_doc_id,
        )
        return updated

    def mark_failed(
        self,
        command_id: str,
        *,
        error_code: str = "EXECUTION_FAILED",
        summary: str = "",
        result: dict | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        if summary:
            self.db.update_lead_command(command_id, summary=summary)
        updated = self.transition(
            command_id, "FAILED", actor=actor,
            error_code=error_code, result=result, detail={"error_code": error_code},
        )
        return updated

    def mark_timed_out(
        self,
        command_id: str,
        *,
        error_code: str = "COMMAND_TIMEOUT",
        result: dict | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        updated = self.transition(
            command_id, "TIMED_OUT", actor=actor,
            error_code=error_code, result=result, detail={"error_code": error_code},
        )
        return updated

    def mark_cancelled(self, command_id: str, *, reason: str = "", actor: str = "system") -> dict[str, Any]:
        updated = self.transition(
            command_id, "CANCELLED", actor=actor,
            error_code="USER_CANCELLED", detail={"reason": reason},
        )
        return updated

    def _release_command_writer(self, command: Mapping[str, Any]) -> None:
        """Give the workspace back, if it was this command that claimed it."""

        command_id = str(command.get("command_id") or "")
        if command_id not in self._writer_commands:
            return
        self._writer_commands.discard(command_id)
        self._desktop_writer_release(
            self._command_workspace_path(command), str(command.get("advisor_session_id") or "")
        )

    def mark_interrupted(self, command_id: str, *, reason: str = "daemon_restart") -> dict[str, Any]:
        updated = self.transition(
            command_id, "INTERRUPTED", actor="system", detail={"reason": reason},
        )
        return updated

    # ------------------------------------------------------------------
    # Submission
    # ------------------------------------------------------------------

    def submit_command(
        self,
        body: Mapping[str, Any] | None,
        *,
        source: str = "remote_mcp",
        actor: str = "gemini",
    ) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise LeadCommandError("PAYLOAD_INVALID", "body must be an object", status_code=400)
        if not getattr(self.config, "r44_gemini_lead_enabled", False):
            raise LeadCommandError("GEMINI_LEAD_DISABLED", "R44 Gemini lead is disabled", status_code=403)
        self._validate_binding(body)
        advisor_session_id = str(body["advisor_session_id"]).strip()
        workspace_id = str(body["workspace_id"]).strip()
        self._check_fact_gate(workspace_id, advisor_session_id)
        self._check_remote_spoof(body, source)

        command_kind = body.get("command_kind") or body.get("action")
        if not isinstance(command_kind, str) or command_kind.strip() not in COMMAND_KINDS:
            raise LeadCommandError(
                "COMMAND_KIND_INVALID", "unknown command kind",
                status_code=400, command_kind=command_kind,
            )
        command_kind = command_kind.strip()
        payload = self._extract_payload(body)

        idem_key = self._idempotency_key(body, advisor_session_id, command_kind, payload)
        existing = self.db.get_lead_command_by_idempotency(idem_key)
        if existing is not None:
            return self._command_view(existing, deduplicated=True)

        summary = str(body.get("summary") or "")[:200]
        tier, reason = self.classify_command(command_kind, payload)
        command_id = "lc_" + uuid.uuid4().hex[:16]
        try:
            created = self.db.create_lead_command(
                command_id=command_id,
                idempotency_key=idem_key,
                advisor_session_id=advisor_session_id,
                ag_session_id=str(body["ag_session_id"]).strip(),
                session_nonce=str(body["session_nonce"]).strip(),
                workspace_id=workspace_id,
                gemini_chat_id=str(body["gemini_chat_id"]).strip(),
                command_kind=command_kind,
                permission_tier=tier,
                status="RECEIVED",
                summary=summary,
                payload=payload,
                user_confirmed=False,
                auth_source=source,
            )
        except sqlite3.IntegrityError:
            existing = self.db.get_lead_command_by_idempotency(idem_key)
            if existing is not None:
                return self._command_view(existing, deduplicated=True)
            raise

        self._append_event(created, "", "RECEIVED", actor)
        classified = self.db.update_lead_command(command_id, status="CLASSIFIED")
        self._append_event(classified, "RECEIVED", "CLASSIFIED", actor, {"permission_tier": tier, "reason": reason})

        if tier == "T3":
            self._finalize_reject(
                classified,
                error_code="COMMAND_FORBIDDEN",
                actor=actor,
                reason=reason,
                audit_title="R44 forbidden command rejected",
                status_code=403,
                message=f"command forbidden: {reason}",
                permission_tier="T3",
            )

        if self.control_owner() == "local_user" and (command_kind in WRITE_COMMAND_KINDS or tier != "T0"):
            self._finalize_reject(
                classified,
                error_code="USER_TAKEN_OVER",
                actor=actor,
                reason="local_user_takeover",
                audit_title="R44 command rejected during local takeover",
                status_code=423,
                message="local user has taken over",
            )

        if self._kill_switch_paused() and (command_kind in WRITE_COMMAND_KINDS or tier in ("T1", "T2")):
            self._finalize_reject(
                classified,
                error_code="PAUSED_WRITES",
                actor=actor,
                reason="kill_switch_paused",
                audit_title="R44 command rejected by kill switch",
                status_code=423,
                message="writes paused by kill switch",
            )

        if command_kind in WRITE_COMMAND_KINDS:
            loop_id = self._active_loop(workspace_id)
            if loop_id:
                self._finalize_reject(
                    classified,
                    error_code="LOOP_ACTIVE_ROUTE_VIA_LOOP",
                    actor=actor,
                    reason="active_deep_loop",
                    audit_title="R44 write command rejected while deep loop active",
                    status_code=409,
                    message="active deep loop owns writes",
                    loop_run_id=loop_id,
                )

        full_auto = (
            str(self.db.get_daemon_meta("req010.full_auto_mode") or "0").strip() == "1"
            and not self._kill_switch_paused()
            and self.control_owner() != "local_user"
        )
        if full_auto and tier in ("T0", "T1", "T2"):
            next_status = "QUEUED"
            next_reason = f"{tier.lower()}_full_auto"
        elif tier == "T2":
            next_status = "PENDING_USER_APPROVAL"
            next_reason = "t2_requires_local_confirmation"
        elif tier == "T1":
            auto = bool(getattr(self.config, "r44_allow_t1_with_session_auth", False)) and (
                self._t1_auto_count(advisor_session_id) < int(self.config.r44_t1_max_consecutive_auto)
            )
            if auto:
                next_status, next_reason = "QUEUED", "t1_session_auth_auto"
            elif getattr(self.config, "r44_allow_t1_with_session_auth", False):
                next_status, next_reason = "PENDING_USER_APPROVAL", "t1_auto_limit_reached"
            else:
                next_status, next_reason = "PENDING_USER_APPROVAL", "t1_requires_local_confirmation"
        else:
            if getattr(self.config, "r44_allow_t0_auto", False):
                next_status, next_reason = "QUEUED", "t0_auto"
            else:
                next_status, next_reason = "PENDING_USER_APPROVAL", "t0_requires_local_confirmation"

        updated = self.db.update_lead_command(
            command_id,
            status=next_status,
            auth_source=(source if next_status == "QUEUED" else ""),
        )
        self._append_event(updated, "CLASSIFIED", next_status, actor, {"reason": next_reason})
        return self._command_view(updated, deduplicated=False)

    # ------------------------------------------------------------------
    # Local confirmation and rejection
    # ------------------------------------------------------------------

    def confirm_command(
        self,
        command_id: str,
        *,
        user_confirmed: bool,
        actor: str = "local_ui",
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise LeadCommandError("COMMAND_NOT_FOUND", "lead command not found", status_code=404)
        if not user_confirmed:
            raise LeadCommandError(
                "USER_CONFIRMATION_REQUIRED", "local user confirmation required", status_code=400
            )
        if row["status"] != "PENDING_USER_APPROVAL":
            if row["status"] in ("QUEUED", "DISPATCHED", "RUNNING", "VERIFYING", "COMPLETED") and row["user_confirmed"] == 1:
                return self._command_view(row)
            raise LeadCommandError(
                "INVALID_STATE_TRANSITION", "command is not awaiting approval",
                status_code=409, from_status=row["status"], to_status="QUEUED",
            )
        if row["command_kind"] in WRITE_COMMAND_KINDS and self._kill_switch_paused():
            raise LeadCommandError("PAUSED_WRITES", "writes paused by kill switch", status_code=423)
        if self.is_paused():
            raise LeadCommandError("LEAD_PAUSED", "lead command queue is paused", status_code=423)
        if row["command_kind"] in WRITE_COMMAND_KINDS:
            loop_id = self._active_loop(row["workspace_id"])
            if loop_id:
                raise LeadCommandError(
                    "LOOP_ACTIVE_ROUTE_VIA_LOOP", "active deep loop owns writes",
                    status_code=409, loop_run_id=loop_id,
                )
        updated = self.db.update_lead_command(
            command_id,
            user_confirmed=True,
            auth_source="local_user_confirmed",
            status="QUEUED",
        )
        self._append_event(updated, "PENDING_USER_APPROVAL", "QUEUED", actor, {"user_confirmed": True})
        self._audit(updated, "R44 command locally confirmed", {"user_confirmed": True}, log_type="auth_event")
        return self._command_view(updated)

    def reject_command(
        self,
        command_id: str,
        *,
        actor: str = "local_ui",
        reason: str = "",
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise LeadCommandError("COMMAND_NOT_FOUND", "lead command not found", status_code=404)
        if row["status"] != "PENDING_USER_APPROVAL":
            raise LeadCommandError(
                "INVALID_STATE_TRANSITION", "command is not awaiting approval",
                status_code=409, from_status=row["status"], to_status="REJECTED",
            )
        updated = self.transition(
            command_id, "REJECTED", actor=actor,
            error_code="USER_REJECTED", detail={"reason": reason},
        )
        self._audit(updated, "R44 command rejected by local user", {"reason": reason}, log_type="auth_event")
        return self._command_view(updated)

    # ------------------------------------------------------------------
    # Receipt builder
    # ------------------------------------------------------------------

    def build_receipt(self, command: Mapping[str, Any], *, max_bytes: int | None = None) -> dict[str, Any]:
        limit = int(max_bytes or getattr(self.config, "r44_receipt_max_bytes", 1536))
        result = _load_json(command.get("result_json"), {})
        if not isinstance(result, dict):
            result = {}
        base: dict[str, Any] = {
            "ok": command["status"] == "COMPLETED",
            "command_id": command["command_id"],
            "status": command["status"],
            "permission_tier": command["permission_tier"],
            "auth_source": command.get("auth_source") or "",
            "exit_code": result.get("exit_code"),
            "changed_files": result.get("changed_files") or [],
            "diff_stat": result.get("diff_stat", ""),
            "verify_summary": result.get("verify_summary", ""),
            "post_snapshot_hash": result.get("post_snapshot_hash", ""),
            "exec_memory_doc_id": command.get("exec_memory_doc_id") or result.get("exec_memory_doc_id") or "",
            "error_code": command.get("error_code") or None,
        }
        encoded = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        while len(encoded) > limit:
            truncated = False
            for field in ("verify_summary", "diff_stat", "post_snapshot_hash"):
                value = base.get(field)
                if isinstance(value, str) and len(value) > 1:
                    base[field] = value[: len(value) // 2]
                    truncated = True
                    break
            if truncated:
                encoded = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                continue
            if isinstance(base["changed_files"], list) and base["changed_files"]:
                base["changed_files"] = base["changed_files"][:-1]
                encoded = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                continue
            for key in ("verify_summary", "diff_stat", "post_snapshot_hash", "changed_files"):
                base[key] = "" if key != "changed_files" else []
            encoded = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > limit:
                for key, value in list(base.items()):
                    if isinstance(value, str) and len(value) > 1:
                        base[key] = value[:1]
                encoded = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            break
        return json.loads(encoded.decode("utf-8"))
