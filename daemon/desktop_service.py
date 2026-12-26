"""R45 desktop lead service: controlled reads, write approvals, bindings and audit."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from daemon.config import WorkspaceNotAllowedError, compute_workspace_id, normalize_workspace_path
from daemon.desktop_store import DesktopStore
from daemon.file_ops import FileOpError, WorkspaceFileOps, default_savepoint_root
from daemon.harness_ledger import HarnessLedger
from daemon.loop_executor import LoopExecutionError, WorkspaceWriteLock
from daemon.path_policy import enclosing_project, paths_overlap
from daemon.project_bootstrap import ProjectBootstrapError, ProjectBootstrapService


READ_OPS = frozenset({"list_tree", "read_range", "search", "stat", "git_status"})


class DesktopError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.details = details or {}
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": self.code,
            "error_code": self.code,
            "message": self.message,
            "status_code": self.status_code,
            **self.details,
        }


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _public_approval(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["request"] = _parse_json(out.pop("request_json", None), {})
    out["preview"] = _parse_json(out.pop("preview_json", None), {})
    return out


class DesktopLeadService:
    """Facade used by remote MCP tools and local override/approval HTTP routes."""

    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        self.config = daemon.config
        self.db = daemon.db
        self._lock = threading.RLock()
        self._ops: dict[str, WorkspaceFileOps] = {}
        self._store: DesktopStore | None = None
        self._ledger: HarnessLedger | None = None
        self._bootstrap: ProjectBootstrapService | None = None
        self._t1_auto_counts: dict[tuple[str, str], int] = {}
        self._t1_session_grants: dict[str, dict[str, Any]] = {}

    # -- lazy collaborators ------------------------------------------------
    @property
    def store(self) -> DesktopStore:
        if self._store is None:
            self._store = DesktopStore(self.db)
        return self._store

    @property
    def ledger(self) -> HarnessLedger:
        if self._ledger is None:
            self._ledger = HarnessLedger(self.db)
        return self._ledger

    @property
    def bootstrap(self) -> ProjectBootstrapService:
        if self._bootstrap is None:
            self._bootstrap = ProjectBootstrapService(
                self.daemon,
                config=self.config,
                db=self.db,
                store=self.store,
                persist_config=self._persist_allowed_workspaces,
                memory_service_factory=getattr(self.daemon, "memory_service_factory", None),
                kill_switch=getattr(self.daemon, "kill_switch", None),
            )
        return self._bootstrap

    def _persist_allowed_workspaces(self, paths: list[str]) -> None:
        apply_fn = getattr(self.daemon, "_apply_config_changes", None)
        if callable(apply_fn):
            try:
                apply_fn(allowed_workspaces=list(paths))
                return
            except Exception:
                pass
        self.config.allowed_workspaces = list(paths)

    # -- helpers -----------------------------------------------------------
    def _log(self, workspace_id: str, log_type: str, title: str, detail: Any = None, **kw: Any) -> None:
        try:
            self.daemon.log(workspace_id, log_type, title, detail, **kw)
        except Exception:
            pass

    def _publish(self, message: dict[str, Any], *, target_session_id: str | None = None) -> None:
        try:
            self.daemon._overlay_publish(
                message,
                target_session_id=target_session_id,
                broadcast=not bool(target_session_id),
            )
        except Exception:
            pass

    def _paused(self) -> bool:
        if bool(getattr(self.config, "paused_writes", False)):
            return True
        ks = getattr(self.daemon, "kill_switch", None)
        try:
            return bool(ks.is_paused()) if ks is not None else False
        except Exception:
            return False

    def _require_enabled(self, *, read: bool = False, write: bool = False) -> None:
        if not bool(getattr(self.config, "r45_desktop_lead_enabled", False)):
            raise DesktopError("R45_DESKTOP_LEAD_DISABLED", "r45_desktop_lead_enabled is false", 403)
        if read and not bool(getattr(self.config, "r45_direct_file_read_enabled", False)):
            raise DesktopError("R45_DIRECT_READ_DISABLED", "r45_direct_file_read_enabled is false", 403)
        if write and not bool(getattr(self.config, "r45_direct_file_write_enabled", False)):
            raise DesktopError("R45_DIRECT_WRITE_DISABLED", "r45_direct_file_write_enabled is false", 403)

    def _resolve_workspace(
        self,
        *,
        workspace_path: Any = None,
        workspace_id: Any = None,
    ) -> tuple[Path, str]:
        raw_path = str(workspace_path or "").strip()
        raw_id = str(workspace_id or "").strip()
        if not raw_path and raw_id:
            mapping: dict[str, str] = {}
            for path in list(getattr(self.config, "allowed_workspaces", []) or []):
                try:
                    mapping[compute_workspace_id(path)] = path
                except Exception:
                    continue
            candidate = mapping.get(raw_id)
            if candidate is None:
                for key, val in mapping.items():
                    if key.lower() == raw_id.lower():
                        candidate = val
                        break
            if candidate is None:
                raise DesktopError("WORKSPACE_NOT_ALLOWED", f"workspace_id not allowed: {raw_id}", 403)
            raw_path = candidate
        if not raw_path:
            raise DesktopError("WORKSPACE_REQUIRED", "workspace_path or workspace_id is required", 400)
        try:
            resolved = self.config.ensure_allowed_workspace(raw_path)
        except WorkspaceNotAllowedError as exc:
            raise DesktopError("WORKSPACE_NOT_ALLOWED", str(exc), 403) from exc
        project = enclosing_project(resolved, self.config.allowed_workspaces)
        if project is not None:
            raise DesktopError(
                "WORKSPACE_NOT_PROJECT_ROOT",
                f"use the project root as workspace_path and make rel_path relative to it: {project}",
                403,
            )
        ws_path = normalize_workspace_path(resolved)
        return Path(ws_path), compute_workspace_id(ws_path)

    def _file_ops(self, resolved: Path) -> WorkspaceFileOps:
        key = os.path.normcase(str(resolved))
        with self._lock:
            ops = self._ops.get(key)
            if ops is None:
                savepoint_root = getattr(self.daemon, "_desktop_savepoint_root", None)
                if savepoint_root is None:
                    savepoint_root = os.environ.get("AG_ADVISOR_SAVEPOINT_ROOT") or default_savepoint_root()
                ops = WorkspaceFileOps(
                    resolved,
                    config=self.config,
                    savepoint_root=Path(savepoint_root),
                    kill_switch=getattr(self.daemon, "kill_switch", None),
                )
                self._ops[key] = ops
            return ops

    def _active_binding(
        self,
        *,
        workspace_path: str,
        advisor_session_id: str = "",
    ) -> dict[str, Any] | None:
        binding = None
        if advisor_session_id:
            candidate = self.store.find_binding_by_session(advisor_session_id)
            if candidate and os.path.normcase(str(candidate.get("workspace_path") or "")) == os.path.normcase(workspace_path):
                binding = candidate
        if binding is None:
            binding = self.store.find_binding_by_workspace(workspace_path)
        return binding

    def ensure_not_taken_over(
        self,
        *,
        workspace_path: Any = None,
        binding_id: str = "",
        advisor_session_id: str = "",
    ) -> None:
        """Refuse while the user holds this workspace, session or binding.

        Looks at every active binding, not just the newest: a binding created
        later, or for a directory above or below, must not hide a takeover.
        """

        for binding in self.store.list_taken_over_bindings():
            held = str(binding.get("workspace_path") or "")
            if (
                (binding_id and binding.get("binding_id") == binding_id)
                or (advisor_session_id and binding.get("advisor_session_id") == advisor_session_id)
                or (workspace_path and held and paths_overlap(held, str(workspace_path)))
            ):
                raise DesktopError(
                    "USER_TAKEN_OVER",
                    "the local user has taken over this workspace",
                    423,
                    {
                        "binding_id": binding.get("binding_id"),
                        "advisor_session_id": binding.get("advisor_session_id"),
                        "ag_session_id": binding.get("ag_session_id"),
                        "taken_over_at": binding.get("updated_at"),
                        "active_writer": "local_user",
                        "recovery_hint": "Release local takeover in the Overlay or POST /api/desktop/bindings/{binding_id}/release.",
                    },
                )

    def _check_writer_gate(self, resolved: Path, advisor_session_id: str = "") -> dict[str, Any] | None:
        self.ensure_not_taken_over(workspace_path=resolved)
        binding = self._active_binding(workspace_path=str(resolved), advisor_session_id=advisor_session_id)
        if binding is None:
            return None
        writer = str(binding.get("active_writer") or "none").strip().lower()
        if writer == "antigravity":
            raise DesktopError(
                "WORKSPACE_BUSY_BY_ANTIGRAVITY",
                "Antigravity is currently the active writer for this workspace",
                409,
                {"binding_id": binding.get("binding_id"), "active_writer": writer},
            )
        if writer == "local_user":
            raise DesktopError(
                "USER_TAKEN_OVER",
                "local user has taken over this workspace; Gemini writes are blocked",
                423,
                {"binding_id": binding.get("binding_id"), "active_writer": writer},
            )
        return binding

    # -- R45 Phase 1B helpers ---------------------------------------------
    def _t1_limits(self) -> tuple[int, int, int, int]:
        max_t1_files = max(1, int(getattr(self.config, "r45_t1_max_files", 3) or 3))
        max_t1_lines = max(1, int(getattr(self.config, "r45_t1_max_lines", 120) or 120))
        max_t2_files = max(max_t1_files, int(getattr(self.config, "r45_t2_max_files", 10) or 10))
        max_t2_lines = max(max_t1_lines, int(getattr(self.config, "r45_t2_max_lines", 600) or 600))
        return max_t1_files, max_t1_lines, max_t2_files, max_t2_lines

    @staticmethod
    def _dedup_response(existing: Mapping[str, Any]) -> dict[str, Any]:
        status = str(existing.get("status") or "")
        return {
            "ok": True,
            "deduplicated": True,
            "status": status,
            "approval_required": status == "PENDING_LOCAL_APPROVAL",
            "approval_id": existing.get("approval_id"),
            "op_tier": existing.get("op_tier"),
            "approval": _public_approval(existing),
        }

    @contextmanager
    def _workspace_write_lock(self, workspace_path: Any) -> Iterator[None]:
        raw = str(workspace_path or "").strip()
        lock_cm: Any = (
            WorkspaceWriteLock(raw, timeout_s=3.0) if raw else nullcontext()
        )
        try:
            with lock_cm:
                yield
        except (TimeoutError, LoopExecutionError) as exc:
            raise DesktopError(
                "WORKSPACE_WRITE_LOCKED",
                f"workspace write lock is busy: {raw}",
                409,
                {"workspace_path": raw, "original_error": getattr(exc, "message", str(exc))},
            ) from exc

    def _active_t1_grant(self, binding_id: str) -> dict[str, Any] | None:
        bid = str(binding_id or "").strip()
        if not bid:
            return None
        now = time.time()
        with self._lock:
            grant = self._t1_session_grants.get(bid)
            if grant is None:
                return None
            if float(grant.get("expires_at") or 0.0) <= now:
                self._t1_session_grants.pop(bid, None)
                return None
            return dict(grant)

    def _t1_error_circuit_open(self, workspace_id: str) -> bool:
        threshold = max(1, int(getattr(self.config, "r45_error_circuit_threshold", 3) or 3))
        try:
            latest_rows = self.store.list_file_ops(workspace_id=workspace_id, limit=1)
            if not latest_rows:
                return False
            latest = latest_rows[0]
            if str(latest.get("status") or "") != "FAILED":
                return False
            error_code = str(latest.get("error_code") or "").strip()
            if not error_code:
                return False
            return self.store.count_recent_consecutive_errors(workspace_id, error_code) >= threshold
        except Exception:
            return False

    def grant_t1_session(
        self,
        binding_id: str,
        *,
        user_confirmed: Any = False,
        ttl_s: int | None = None,
        max_auto: int | None = None,
    ) -> dict[str, Any]:
        if user_confirmed is not True:
            raise DesktopError(
                "LOCAL_CONFIRM_REQUIRED",
                "explicit local user confirmation (user_confirmed=true) is required",
                403,
            )
        bid = str(binding_id or "").strip()
        if not bid:
            raise DesktopError("INVALID_ARGUMENT", "binding_id is required", 400)
        binding = self.store.get_binding(bid)
        if binding is None:
            raise DesktopError("BINDING_NOT_FOUND", f"binding not found: {bid}", 404)
        default_ttl = int(getattr(self.config, "r45_t1_grant_ttl_s", 1800) or 1800)
        ttl = max(1, int(ttl_s)) if ttl_s is not None else max(1, default_ttl)
        default_max = int(getattr(self.config, "r45_t1_max_consecutive_auto", 3) or 0)
        limit = max(0, int(max_auto)) if max_auto is not None else max(0, default_max)
        now = time.time()
        expires_at = now + ttl
        grant = {
            "binding_id": bid,
            "expires_at": expires_at,
            "expires_at_iso": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
            "ttl_s": ttl,
            "max_auto": limit,
            "used": 0,
        }
        with self._lock:
            self._t1_session_grants[bid] = dict(grant)
        self._log(
            str(binding.get("workspace_id") or "workspace_unknown"),
            "auth_event",
            "desktop t1 session grant created",
            {"binding_id": bid, "ttl_s": ttl, "max_auto": limit},
            advisor_session_id=str(binding.get("advisor_session_id") or "") or None,
        )
        return {"ok": True, "binding_id": bid, "grant": grant}

    def revoke_t1_session(self, binding_id: str) -> dict[str, Any]:
        bid = str(binding_id or "").strip()
        if not bid:
            raise DesktopError("INVALID_ARGUMENT", "binding_id is required", 400)
        with self._lock:
            existed = self._t1_session_grants.pop(bid, None) is not None
        return {"ok": True, "binding_id": bid, "revoked": existed}

    # -- reads -------------------------------------------------------------
    def request_read(
        self,
        *,
        op: str = "read_range",
        workspace_path: Any = None,
        workspace_id: Any = None,
        rel_path: Any = None,
        rel_dir: Any = None,
        path_prefix: str = "",
        query: str = "",
        glob: str = "",
        start_line: int = 1,
        end_line: int | None = None,
        max_hits: int = 20,
        max_lines: int | None = None,
        regex: bool = False,
        case_sensitive: bool = False,
        advisor_session_id: str = "",
        ag_session_id: str = "",
    ) -> dict[str, Any]:
        self._require_enabled(read=True)
        op_name = str(op or "read_range").strip().lower()
        if op_name not in READ_OPS:
            raise DesktopError("INVALID_OP", f"unsupported read op: {op_name}", 400)
        resolved, ws_id = self._resolve_workspace(workspace_path=workspace_path, workspace_id=workspace_id)
        ops = self._file_ops(resolved)
        try:
            if op_name == "read_range":
                result = ops.read_range(
                    str(rel_path or ""),
                    start_line=start_line,
                    end_line=end_line,
                    max_lines=max_lines,
                )
                rels = [result.get("rel_path") or str(rel_path)]
            elif op_name == "stat":
                result = ops.stat(str(rel_path or ""))
                rels = [result.get("rel_path") or str(rel_path)]
            elif op_name == "list_tree":
                result = ops.list_tree(str(rel_dir or ""))
                rels = [str(rel_dir or "")]
            elif op_name == "search":
                result = ops.search(
                    query,
                    path_prefix=str(path_prefix or ""),
                    glob=str(glob or ""),
                    max_hits=max_hits,
                    regex=bool(regex),
                    case_sensitive=bool(case_sensitive),
                )
                rels = [str(path_prefix or "")]
            else:
                result = ops.git_status()
                rels = []
        except FileOpError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        op_id = f"op_{uuid.uuid4().hex[:16]}"
        try:
            self.store.record_file_op(
                op_id=op_id,
                op_kind=f"read_{op_name}",
                workspace_path=str(resolved),
                workspace_id=ws_id,
                advisor_session_id=str(advisor_session_id or ""),
                ag_session_id=str(ag_session_id or ""),
                rel_paths=[str(r) for r in rels if r is not None],
                status="COMPLETED",
            )
        except Exception:
            pass
        return {
            "ok": True,
            "op": op_name,
            "workspace_path": str(resolved),
            "workspace_id": ws_id,
            "result": result,
        }

    # -- writes ------------------------------------------------------------
    def preview_write(
        self,
        *,
        workspace_path: Any = None,
        workspace_id: Any = None,
        changes: Any = None,
    ) -> dict[str, Any]:
        self._require_enabled(write=True)
        resolved, ws_id = self._resolve_workspace(workspace_path=workspace_path, workspace_id=workspace_id)
        ops = self._file_ops(resolved)
        _max_t1_files, _max_t1_lines, max_t2_files, max_t2_lines = self._t1_limits()
        try:
            preview = ops.preview_patch(
                changes if isinstance(changes, list) else [],
                max_files=max_t2_files,
                max_lines=max_t2_lines,
            )
        except FileOpError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        return {
            "ok": True,
            "workspace_path": str(resolved),
            "workspace_id": ws_id,
            "preview": preview,
        }

    def request_write(
        self,
        *,
        workspace_path: Any = None,
        workspace_id: Any = None,
        changes: Any = None,
        op_tier: str | None = None,
        summary: str = "",
        advisor_session_id: str = "",
        ag_session_id: str = "",
        source: str = "remote",
        client_op_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_enabled(write=True)
        if self._paused():
            raise DesktopError("WRITE_PAUSED", "kill switch is paused; file writes are blocked", 423)
        tier_req = str(op_tier or "").strip().upper()
        if tier_req == "T3":
            raise DesktopError("TIER_FORBIDDEN", "T3 workspace writes are always forbidden", 403)
        if tier_req not in ("", "T1", "T2"):
            raise DesktopError("INVALID_TIER", "op_tier must be T1 or T2", 400)
        resolved, ws_id = self._resolve_workspace(workspace_path=workspace_path, workspace_id=workspace_id)
        client_op = str(client_op_id or "").strip()
        if client_op:
            existing = self.store.find_approval_by_client_op(
                client_op, workspace_id=ws_id, op_type="workspace_edit"
            )
            if existing is not None:
                return self._dedup_response(existing)
        adv_sid = str(advisor_session_id or "")
        binding = self._check_writer_gate(resolved, advisor_session_id=adv_sid)
        binding_id = str(binding.get("binding_id") or "") if binding else ""
        ops = self._file_ops(resolved)
        change_list = changes if isinstance(changes, list) else []
        max_t1_files, max_t1_lines, max_t2_files, max_t2_lines = self._t1_limits()
        max_files_hard = max_t2_files
        max_lines_preview = max_t2_lines
        try:
            preview = ops.preview_patch(change_list, max_files=max_files_hard, max_lines=max_lines_preview)
        except FileOpError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        # Pin optimistic-lock hashes from the preview so apply rejects later drift.
        preview_files = preview.get("files") or []
        pinned_changes: list[dict[str, Any]] = []
        for idx, item in enumerate(change_list):
            if not isinstance(item, dict):
                pinned_changes.append(item)
                continue
            entry = dict(item)
            operation = str(entry.get("operation") or "replace").lower()
            before_sha = str((preview_files[idx] if idx < len(preview_files) else {}).get("before_sha256") or "")
            if operation == "replace" and before_sha and not str(entry.get("expected_sha256") or "").strip():
                entry["expected_sha256"] = before_sha
            pinned_changes.append(entry)
        change_list = pinned_changes
        summary_norm = preview.get("summary") or {}
        n_files = int(summary_norm.get("files") or 0)
        changed_lines = int(summary_norm.get("additions") or 0) + int(summary_norm.get("deletions") or 0)
        tier = "T1" if (n_files <= max_t1_files and changed_lines <= max_t1_lines) else "T2"
        if tier_req == "T2":
            tier = "T2"

        max_auto = max(0, int(getattr(self.config, "r45_t1_max_consecutive_auto", 3) or 0))
        grant = self._active_t1_grant(binding_id) if binding_id else None
        grant_ok = bool(
            grant is not None
            and int(grant.get("used") or 0) < int(grant.get("max_auto") or 0)
        )
        session_ok = bool(
            bool(getattr(self.config, "r45_t1_allow_session_grant", False))
            and max_auto > 0
            and self._t1_auto_counts.get((ws_id, adv_sid), 0) < max_auto
        )
        full_auto = (
            str(self.db.get_daemon_meta("req010.full_auto_mode") or "0").strip() == "1"
            and not self._paused()
        )
        auto_t1 = (
            (tier == "T1" and not self._t1_error_circuit_open(ws_id) and (grant_ok or session_ok))
            or (full_auto and tier in ("T1", "T2"))
        )
        op_id = f"op_{uuid.uuid4().hex[:16]}"
        if auto_t1:
            result = self._execute_write(
                workspace_path=str(resolved),
                workspace_id=ws_id,
                changes=change_list,
                advisor_session_id=adv_sid,
                ag_session_id=str(ag_session_id or ""),
                op_tier=tier,
                op_id=op_id,
                max_files=max_t2_files,
                max_lines=max_t2_lines,
            )
            with self._lock:
                key = (ws_id, adv_sid)
                self._t1_auto_counts[key] = self._t1_auto_counts.get(key, 0) + 1
                if grant is not None and binding_id:
                    current_grant = self._t1_session_grants.get(binding_id)
                    if current_grant is not None and current_grant.get("expires_at") == grant.get("expires_at"):
                        current_grant["used"] = int(current_grant.get("used") or 0) + 1
            return result

        request = {
            "action": "apply_workspace_edit",
            "changes": change_list,
            "summary": str(summary or "")[:300],
            "op_id": op_id,
            "max_files": max_t2_files,
            "max_lines": max_t2_lines,
            "client_op_id": client_op_id,
            "source": str(source or "remote"),
            "workspace_id": ws_id,
        }
        approval = self.store.create_approval(
            op_type="workspace_edit",
            op_tier=tier,
            workspace_id=ws_id,
            workspace_path=str(resolved),
            advisor_session_id=str(advisor_session_id or ""),
            ag_session_id=str(ag_session_id or ""),
            request_json=json.dumps(request, ensure_ascii=False),
            preview_json=json.dumps(preview, ensure_ascii=False),
            ttl_s=int(getattr(self.config, "r45_approval_ttl_s", 300) or 300),
        )
        self._publish(
            {
                "type": "desktop_approval_required",
                "step": "desktop_approval_required",
                "approval_id": approval.get("approval_id"),
                "op_type": "workspace_edit",
                "op_tier": tier,
                "workspace_path": str(resolved),
                "workspace_id": ws_id,
                "advisor_session_id": str(advisor_session_id or ""),
                "ag_session_id": str(ag_session_id or ""),
                "preview": preview,
                "approval": _public_approval(approval),
            },
            target_session_id=str(advisor_session_id or "") or None,
        )
        return {
            "ok": True,
            "status": "PENDING_LOCAL_APPROVAL",
            "approval_required": True,
            "approval_id": approval.get("approval_id"),
            "op_tier": tier,
            "workspace_path": str(resolved),
            "workspace_id": ws_id,
            "preview": preview,
            "approval": _public_approval(approval),
            "message": "awaiting explicit local user approval in the overlay",
        }

    def request_rollback(
        self,
        *,
        workspace_path: Any = None,
        workspace_id: Any = None,
        op_id: str = "",
        advisor_session_id: str = "",
        ag_session_id: str = "",
    ) -> dict[str, Any]:
        self._require_enabled(write=True)
        if self._paused():
            raise DesktopError("WRITE_PAUSED", "kill switch is paused; rollback is blocked", 423)
        resolved, ws_id = self._resolve_workspace(workspace_path=workspace_path, workspace_id=workspace_id)
        self._check_writer_gate(resolved, advisor_session_id=str(advisor_session_id or ""))
        safe_op = str(op_id or "").strip()
        if not safe_op:
            raise DesktopError("INVALID_OP_ID", "op_id is required", 400)
        request = {
            "action": "rollback_workspace_edit",
            "op_id": safe_op,
            "workspace_id": ws_id,
        }
        preview = {"action": "rollback", "op_id": safe_op, "workspace_path": str(resolved)}
        approval = self.store.create_approval(
            op_type="workspace_rollback",
            op_tier="T2",
            workspace_id=ws_id,
            workspace_path=str(resolved),
            advisor_session_id=str(advisor_session_id or ""),
            ag_session_id=str(ag_session_id or ""),
            request_json=json.dumps(request, ensure_ascii=False),
            preview_json=json.dumps(preview, ensure_ascii=False),
            ttl_s=int(getattr(self.config, "r45_approval_ttl_s", 300) or 300),
        )
        self._publish(
            {
                "type": "desktop_approval_required",
                "step": "desktop_approval_required",
                "approval_id": approval.get("approval_id"),
                "op_type": "workspace_rollback",
                "op_tier": "T2",
                "workspace_path": str(resolved),
                "workspace_id": ws_id,
                "advisor_session_id": str(advisor_session_id or ""),
                "ag_session_id": str(ag_session_id or ""),
                "preview": preview,
            },
            target_session_id=str(advisor_session_id or "") or None,
        )
        return {
            "ok": True,
            "status": "PENDING_LOCAL_APPROVAL",
            "approval_required": True,
            "approval_id": approval.get("approval_id"),
            "op_tier": "T2",
            "workspace_path": str(resolved),
            "workspace_id": ws_id,
            "preview": preview,
            "approval": _public_approval(approval),
            "message": "awaiting explicit local user approval for rollback",
        }

    def _execute_write(
        self,
        *,
        workspace_path: str,
        workspace_id: str,
        changes: list[dict[str, Any]],
        advisor_session_id: str,
        ag_session_id: str,
        op_tier: str,
        op_id: str,
        max_files: int,
        max_lines: int,
    ) -> dict[str, Any]:
        if self._paused():
            raise DesktopError("WRITE_PAUSED", "kill switch is paused; file writes are blocked", 423)
        resolved = Path(workspace_path)
        self._check_writer_gate(resolved, advisor_session_id=advisor_session_id)
        ops = self._file_ops(resolved)
        with self._workspace_write_lock(workspace_path):
            # Again, because the user may have taken over while we waited.
            binding = self._check_writer_gate(resolved, advisor_session_id=advisor_session_id)
            binding_id = str(binding.get("binding_id") or "") if binding else ""
            switched_writer = bool(binding_id) and self.store.swap_writer(binding_id, "none", "gemini")
            if binding_id and not switched_writer:
                self._check_writer_gate(resolved, advisor_session_id=advisor_session_id)
            try:
                try:
                    self.store.record_file_op(
                        op_id=op_id,
                        op_kind="workspace_edit",
                        workspace_path=workspace_path,
                        workspace_id=workspace_id,
                        advisor_session_id=advisor_session_id,
                        ag_session_id=ag_session_id,
                        rel_paths=[str(c.get("rel_path") or c.get("path") or "") for c in changes if isinstance(c, dict)],
                        status="STARTED",
                    )
                except Exception:
                    pass
                try:
                    applied = ops.apply_patch(changes, op_id=op_id, max_files=max_files, max_lines=max_lines)
                except FileOpError as exc:
                    try:
                        self.store.update_file_op(op_id, status="FAILED", error_code=exc.code, finished_at=datetime.now(timezone.utc).isoformat())
                    except Exception:
                        pass
                    raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
                files = applied.get("files") or []
                rel_paths = [str(f.get("rel_path") or "") for f in files]
                before_join = ",".join(str(f.get("before_sha256") or "") for f in files)[:500]
                after_join = ",".join(str(f.get("after_sha256") or "") for f in files)[:500]
                try:
                    self.store.update_file_op(
                        op_id,
                        rel_paths_json=json.dumps(rel_paths, ensure_ascii=False),
                        before_sha256=before_join,
                        after_sha256=after_join,
                        diff_stat=str(applied.get("diff_stat") or ""),
                        savepoint_dir=str(applied.get("savepoint_dir") or ""),
                        status="COMPLETED",
                        error_code="",
                        finished_at=datetime.now(timezone.utc).isoformat(),
                    )
                except Exception:
                    pass
                self._publish(
                    {
                        "type": "desktop_file_op_done",
                        "step": "desktop_file_op_done",
                        "op_id": op_id,
                        "op_tier": op_tier,
                        "workspace_path": workspace_path,
                        "workspace_id": workspace_id,
                        "advisor_session_id": advisor_session_id,
                        "ag_session_id": ag_session_id,
                        "rel_paths": rel_paths,
                        "diff_stat": str(applied.get("diff_stat") or ""),
                        "files": files,
                    },
                    target_session_id=advisor_session_id or None,
                )
                return {
                    "ok": True,
                    "status": "COMPLETED",
                    "approval_required": False,
                    "executed": True,
                    "op_id": op_id,
                    "op_tier": op_tier,
                    "workspace_path": workspace_path,
                    "workspace_id": workspace_id,
                    "result": applied,
                }
            finally:
                if switched_writer:
                    try:
                        # Only our own hold: a takeover during the write must stay.
                        self.store.swap_writer(binding_id, "gemini", "none")
                    except Exception:
                        pass

    # -- local approval decisions -----------------------------------------
    def list_approvals(
        self,
        *,
        status: str | None = None,
        workspace_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = self.store.list_approvals(status=status, workspace_id=workspace_id, limit=limit)
        return [_public_approval(r) for r in rows if r]

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return _public_approval(self.store.get_approval(str(approval_id or "")))

    def _force_approval_status(self, approval_id: str, status: str, note: str = "") -> None:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self.db._lock:
                self.db._conn.execute(
                    "UPDATE desktop_approvals SET status = ?, decision_note = CASE WHEN ? != '' THEN ? ELSE decision_note END, decided_at = COALESCE(decided_at, ?) WHERE approval_id = ?",
                    (status, note, note[:500], now, str(approval_id)),
                )
                self.db._conn.commit()
        except Exception:
            pass

    def local_decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        user_confirmed: Any = False,
        note: str = "",
        decided_by: str = "local_user",
    ) -> dict[str, Any]:
        if user_confirmed is not True:
            raise DesktopError(
                "LOCAL_CONFIRM_REQUIRED",
                "explicit local user confirmation (user_confirmed=true) is required",
                403,
            )
        aid = str(approval_id or "").strip()
        if not aid:
            raise DesktopError("INVALID_ARGUMENT", "approval_id is required", 400)
        decision_norm = str(decision or "").strip().lower()
        if decision_norm not in ("approve", "reject"):
            raise DesktopError("INVALID_DECISION", "decision must be approve or reject", 400)
        approval = self.store.get_approval(aid)
        if approval is None:
            raise DesktopError("APPROVAL_NOT_FOUND", f"approval not found: {aid}", 404)
        if approval.get("status") != "PENDING_LOCAL_APPROVAL":
            raise DesktopError(
                "APPROVAL_NOT_PENDING",
                f"approval is not pending (status={approval.get('status')})",
                409,
            )
        if decision_norm == "reject":
            updated = self.store.decide_approval(aid, status="REJECTED", decided_by=str(decided_by or "local_user"), note=str(note or ""))
            if updated is None:
                raise DesktopError("APPROVAL_CONFLICT", "approval was already decided", 409)
            self._log(
                str(approval.get("workspace_id") or "workspace_unknown"),
                "auth_event",
                "desktop approval rejected",
                {"approval_id": aid, "op_type": approval.get("op_type")},
                advisor_session_id=str(approval.get("advisor_session_id") or "") or None,
            )
            self._publish(
                {
                    "type": "desktop_approval_decided",
                    "step": "desktop_approval_decided",
                    "approval_id": aid,
                    "decision": decision_norm,
                    "status": "REJECTED",
                    "workspace_id": str(approval.get("workspace_id") or ""),
                    "workspace_path": str(approval.get("workspace_path") or ""),
                    "op_type": str(approval.get("op_type") or ""),
                },
                target_session_id=str(approval.get("advisor_session_id") or "") or None,
            )
            return {"ok": True, "status": "REJECTED", "approval": _public_approval(updated)}

        if self._paused():
            raise DesktopError("WRITE_PAUSED", "kill switch is paused; approval cannot execute", 423)

        claimed = self.store.decide_approval(aid, status="APPROVED", decided_by=str(decided_by or "local_user"), note=str(note or ""))
        if claimed is None or claimed.get("status") != "APPROVED":
            raise DesktopError("APPROVAL_CONFLICT", "approval was already decided", 409)

        op_type = str(approval.get("op_type") or "")
        ws_event_id = str(approval.get("workspace_id") or "")
        ws_event_path = str(approval.get("workspace_path") or "")
        try:
            request = _parse_json(approval.get("request_json"), {})
            if not isinstance(request, dict):
                request = {}
            if op_type == "workspace_edit":
                result = self._execute_write(
                    workspace_path=str(approval.get("workspace_path") or request.get("workspace_path") or ""),
                    workspace_id=str(approval.get("workspace_id") or request.get("workspace_id") or ""),
                    changes=request.get("changes") if isinstance(request.get("changes"), list) else [],
                    advisor_session_id=str(approval.get("advisor_session_id") or ""),
                    ag_session_id=str(approval.get("ag_session_id") or ""),
                    op_tier=str(approval.get("op_tier") or "T2"),
                    op_id=str(request.get("op_id") or f"op_{uuid.uuid4().hex[:16]}"),
                    max_files=int(request.get("max_files") or max(1, self._t1_limits()[2])),
                    max_lines=int(request.get("max_lines") or max(1, self._t1_limits()[3])),
                )
            elif op_type == "workspace_rollback":
                ws_path = str(approval.get("workspace_path") or "")
                resolved, ws_id = self._resolve_workspace(workspace_path=ws_path)
                with self._workspace_write_lock(str(resolved)):
                    self._check_writer_gate(resolved, advisor_session_id=str(approval.get("advisor_session_id") or ""))
                    ops = self._file_ops(resolved)
                    try:
                        restored = ops.rollback_op(str(request.get("op_id") or ""))
                    except FileOpError as exc:
                        raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
                result = {
                    "ok": True,
                    "status": "COMPLETED",
                    "executed": True,
                    "op_id": str(request.get("op_id") or ""),
                    "workspace_path": str(resolved),
                    "workspace_id": ws_id,
                    "result": restored,
                }
                ws_event_id = ws_id
                ws_event_path = str(resolved)
            elif op_type == "project_bootstrap":
                ws_path = str(approval.get("workspace_path") or request.get("root_path") or "")
                with self._workspace_write_lock(ws_path):
                    try:
                        result = self.bootstrap.execute_bootstrap(approval)
                    except ProjectBootstrapError as exc:
                        raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
            else:
                raise DesktopError("UNSUPPORTED_APPROVAL_TYPE", f"unsupported op_type: {op_type}", 400)
        except Exception as exc:
            err_code = getattr(exc, "code", "APPROVAL_EXECUTION_FAILED")
            self._force_approval_status(aid, "FAILED", note=f"{err_code}: {exc}")
            raise

        final_status = "COMPLETED"
        if isinstance(result, dict):
            ws_event_id = str(result.get("workspace_id") or ws_event_id)
            ws_event_path = str(result.get("workspace_path") or ws_event_path)
        adv_sid = str(approval.get("advisor_session_id") or "")
        with self._lock:
            self._t1_auto_counts[(ws_event_id, adv_sid)] = 0
        self._force_approval_status(aid, final_status, note="")
        self._log(
            str(approval.get("workspace_id") or "workspace_unknown"),
            "auth_event",
            "desktop approval executed",
            {"approval_id": aid, "op_type": op_type, "status": final_status},
            advisor_session_id=adv_sid or None,
        )
        self._publish(
            {
                "type": "desktop_approval_decided",
                "step": "desktop_approval_decided",
                "approval_id": aid,
                "decision": decision_norm,
                "status": final_status,
                "workspace_id": ws_event_id,
                "workspace_path": ws_event_path,
                "op_type": op_type,
            },
            target_session_id=adv_sid or None,
        )
        return {
            "ok": True,
            "status": final_status,
            "approval_id": aid,
            "op_type": op_type,
            "result": result,
            "approval": self.get_approval(aid),
        }

    # -- bindings / bootstrap facade --------------------------------------
    def _publish_binding_changed(self, binding: Any) -> None:
        if not isinstance(binding, dict):
            return
        self._publish(
            {
                "type": "session_binding_changed",
                "step": "session_binding_changed",
                "binding": binding,
                "active_writer": str(binding.get("active_writer") or ""),
                "advisor_session_id": str(binding.get("advisor_session_id") or ""),
                "ag_session_id": str(binding.get("ag_session_id") or ""),
            },
            target_session_id=str(binding.get("advisor_session_id") or "") or None,
        )

    def request_bootstrap(self, **kwargs: Any) -> dict[str, Any]:
        client_op_id = kwargs.pop("client_op_id", None)
        client_op = str(client_op_id or "").strip()
        if client_op:
            existing = self.store.find_approval_by_client_op(client_op, op_type="project_bootstrap")
            if existing is not None:
                return self._dedup_response(existing)
        try:
            result = self.bootstrap.request_bootstrap(**kwargs)
        except ProjectBootstrapError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        if client_op and isinstance(result, dict):
            aid = str(result.get("approval_id") or "")
            approval = self.store.get_approval(aid) if aid else None
            if approval is not None:
                payload = _parse_json(approval.get("request_json"), {})
                if isinstance(payload, dict):
                    payload["client_op_id"] = client_op
                    try:
                        with self.db._lock:
                            self.db._conn.execute(
                                "UPDATE desktop_approvals SET request_json = ? WHERE approval_id = ?",
                                (json.dumps(payload, ensure_ascii=False), aid),
                            )
                            self.db._conn.commit()
                        refreshed = self.store.get_approval(aid)
                        if refreshed is not None:
                            result = {**result, "approval": refreshed}
                    except Exception:
                        pass
        return result

    def bind_session(self, **kwargs: Any) -> dict[str, Any]:
        try:
            result = self.bootstrap.bind_session(**kwargs)
        except ProjectBootstrapError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        self._publish_binding_changed(result.get("binding") if isinstance(result, dict) else None)
        return result

    def switch_binding(self, binding_id: str, workspace_path: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = self.bootstrap.switch_binding(binding_id, workspace_path, **kwargs)
        except ProjectBootstrapError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        self._publish_binding_changed(result.get("binding") if isinstance(result, dict) else None)
        return result

    def archive_binding(self, binding_id: str) -> dict[str, Any]:
        try:
            result = self.bootstrap.archive_binding(binding_id)
        except ProjectBootstrapError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        self._publish_binding_changed(result.get("binding") if isinstance(result, dict) else None)
        return result

    def list_bindings(self, *, include_archived: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_bindings(include_archived=include_archived, limit=limit)

    def takeover_binding(
        self,
        binding_id: str,
        *,
        user_confirmed: Any = False,
        note: str = "",
        actor: str = "local_user",
    ) -> dict[str, Any]:
        if user_confirmed is not True:
            raise DesktopError("LOCAL_CONFIRM_REQUIRED", "explicit local user confirmation is required", 403)
        bid = str(binding_id or "").strip()
        existing = self.store.get_binding(bid)
        if existing is None:
            raise DesktopError("BINDING_NOT_FOUND", f"binding not found: {bid}", 404)
        updated = self.store.update_binding(bid, active_writer="local_user")
        self._log(
            str(existing.get("workspace_id") or "workspace_unknown"),
            "auth_event",
            "desktop workspace takeover",
            {"binding_id": bid, "note": str(note or "")[:300]},
            advisor_session_id=str(existing.get("advisor_session_id") or "") or None,
        )
        self._publish(
            {
                "type": "session_binding_changed",
                "step": "session_binding_changed",
                "binding": updated,
                "active_writer": "local_user",
                "advisor_session_id": str(existing.get("advisor_session_id") or ""),
                "ag_session_id": str(existing.get("ag_session_id") or ""),
            },
            target_session_id=str(existing.get("advisor_session_id") or "") or None,
        )
        return {"ok": True, "binding": updated, "active_writer": "local_user"}

    def release_binding(self, binding_id: str, *, user_confirmed: Any = False) -> dict[str, Any]:
        if user_confirmed is not True:
            raise DesktopError("LOCAL_CONFIRM_REQUIRED", "explicit local user confirmation is required", 403)
        bid = str(binding_id or "").strip()
        existing = self.store.get_binding(bid)
        if existing is None:
            raise DesktopError("BINDING_NOT_FOUND", f"binding not found: {bid}", 404)
        updated = self.store.update_binding(bid, active_writer="none")
        self._publish(
            {
                "type": "session_binding_changed",
                "step": "session_binding_changed",
                "binding": updated,
                "active_writer": "none",
                "advisor_session_id": str(existing.get("advisor_session_id") or ""),
                "ag_session_id": str(existing.get("ag_session_id") or ""),
            },
            target_session_id=str(existing.get("advisor_session_id") or "") or None,
        )
        return {"ok": True, "binding": updated, "active_writer": "none"}

    def complete_handshake(
        self,
        binding_id: str,
        ag_session_id: str,
        *,
        workspace_path: str = "",
    ) -> dict[str, Any]:
        try:
            result = self.bootstrap.complete_handshake(
                binding_id,
                ag_session_id,
                workspace_path=workspace_path,
            )
        except ProjectBootstrapError as exc:
            raise DesktopError(exc.code, exc.message, exc.status_code, exc.details) from exc
        binding = result.get("binding") if isinstance(result, dict) else None
        if isinstance(binding, Mapping):
            self._publish_binding_changed(binding)
        return result


__all__ = ["DesktopError", "DesktopLeadService", "READ_OPS"]
