"""R44: execution bridge between Gemini-lead commands and local/hub workers."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from daemon.command_router import CommandRouter, LeadCommandError, TERMINAL_STATUSES
from daemon.config import AdvisorConfig, compute_workspace_id
from daemon.db import Database, RecordNotFoundError
from daemon.loop_verifier import build_verify_argv
from daemon.loop_workspace import LoopWorkspace
from daemon.proc_utils import hidden_subprocess_kwargs
from daemon.redactor import redact_secrets
from daemon.session_memory import MemoryTooLargeError, SessionMemoryService
from daemon.win_job import spawn_in_job

DEFAULT_HUB_STATE_PATH = Path.home() / ".gemini" / "antigravity" / "hub" / "hub-state.json"
DEFAULT_HUB_MCP_CONFIG_PATH = Path.home() / ".gemini" / "config" / "mcp_config.json"


class BridgeError(RuntimeError):
    """Structured error for execution bridge callers."""

    def __init__(self, code: str, message: str = "", *, status_code: int = 400, **details: Any) -> None:
        self.code = code
        self.message = message or code
        self.status_code = status_code
        self.details = details
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.code,
            "code": self.code,
            "message": self.message,
            "status_code": self.status_code,
            **self.details,
        }


class LeadExecutionBridge:
    """Dispatch, execute and finalize R44 lead commands."""

    def __init__(
        self,
        db: Database,
        config: AdvisorConfig,
        router: CommandRouter,
        *,
        memory_service_factory: Callable[..., Any] | None = None,
        hub_state_path: str | os.PathLike[str] | None = None,
        hub_probe: Callable[[], bool] | None = None,
        hub_dispatcher: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        hub_mcp_config_path: str | None = None,
        loop_orchestrator: Any = None,
        kill_switch: Any = None,
        harness_ledger: Any = None,
        receipt_secret: str | Callable[[], str] | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.router = router
        self.memory_service_factory = memory_service_factory
        self.hub_state_path = Path(hub_state_path) if hub_state_path is not None else DEFAULT_HUB_STATE_PATH
        self.hub_probe = hub_probe
        self.hub_dispatcher = hub_dispatcher
        self.hub_mcp_config_path = hub_mcp_config_path
        self.loop_orchestrator = loop_orchestrator
        self.kill_switch = kill_switch
        self.harness_ledger = harness_ledger
        self.receipt_secret = receipt_secret
        self._active_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}

    # ------------------------------------------------------------------
    # Kill switch / channel selection
    # ------------------------------------------------------------------

    def _harness_ledger(self) -> Any:
        if self.harness_ledger is not None:
            return self.harness_ledger
        try:
            from daemon.harness_ledger import HarnessLedger

            return HarnessLedger(self.db)
        except Exception:
            return None

    def _receipt_secret(self) -> str:
        source = self.receipt_secret
        try:
            if callable(source):
                return str(source() or "")
            if source is not None:
                return str(source)
            from daemon.harness_ledger import load_receipt_secret

            return load_receipt_secret()
        except Exception:
            return ""

    def _kill_switch_paused(self) -> bool:
        if self.kill_switch is None:
            return False
        try:
            return bool(self.kill_switch.is_paused())
        except Exception:
            return False

    def is_paused(self) -> bool:
        return self._kill_switch_paused() or bool(self.router.is_paused())

    def hub_online(self) -> bool:
        if callable(self.hub_probe):
            try:
                return bool(self.hub_probe())
            except Exception:
                return False
        try:
            from daemon.advisor_lead import discover_hub_runtime

            rt = discover_hub_runtime()
            if rt is not None:
                return True
        except Exception:
            pass
        try:
            raw = self.hub_state_path.read_text(encoding="utf-8")
            state = json.loads(raw)
            if not isinstance(state, Mapping):
                return False
            busy = state.get("busyChannels")
            if isinstance(busy, list) and busy:
                return False
            workers = state.get("workers")
            if not isinstance(workers, list):
                nested = state.get("state")
                if isinstance(nested, Mapping) and isinstance(nested.get("workers"), list):
                    workers = nested["workers"]
                else:
                    workers = []
            now_ms = int(time.time() * 1000)
            for worker in workers:
                if not isinstance(worker, Mapping):
                    continue
                if worker.get("routable") is False:
                    continue
                if str(worker.get("state") or "") in ("ERROR", "DISABLED"):
                    continue
                in_flight = worker.get("inFlight") or 0
                max_concurrency = worker.get("maxConcurrency") or 1
                try:
                    if int(in_flight) >= int(max_concurrency):
                        continue
                except (TypeError, ValueError):
                    continue
                cooldown = worker.get("cooldownUntilMs")
                if cooldown is not None:
                    try:
                        if int(cooldown) > now_ms:
                            continue
                    except (TypeError, ValueError):
                        continue
                return True
            return False
        except Exception:
            return False

    def choose_channel(self, command: Mapping[str, Any] | None = None) -> str:
        mode = str(getattr(self.config, "r44_execution_channel", "auto") or "auto")
        if mode == "local_queue":
            return "local_queue"
        return "subagent_hub" if self.hub_online() else "local_queue"

    # ------------------------------------------------------------------
    # Process runner and verify helper
    # ------------------------------------------------------------------

    def run_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        timeout_s: float,
        cancel_event: threading.Event | None = None,
        max_output_bytes: int = 65536,
    ) -> dict[str, Any]:
        try:
            handle = spawn_in_job(
                list(argv),
                cwd=cwd,
                timeout_s=timeout_s,
                cancel_event=cancel_event,
                max_output_bytes=max_output_bytes,
            )
            return {
                "exit_code": handle.exit_code,
                "stdout": redact_secrets(handle.stdout or ""),
                "stderr": redact_secrets(handle.stderr or ""),
                "timed_out": bool(handle.timed_out),
                "cancelled": bool(handle.cancelled),
                "duration_ms": int(handle.duration_ms or 0),
                "stdout_truncated": bool(handle.stdout_truncated),
                "stderr_truncated": bool(handle.stderr_truncated),
            }
        except Exception as exc:
            raise BridgeError("ARGV_EXEC_FAILED", f"failed to run argv: {exc}", status_code=500, error=str(exc)) from exc

    def execute_verify_command(
        self,
        cmd_id: str,
        args: Sequence[str] | None,
        *,
        workspace_path: str,
        timeout_s: float = 60.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        workspace = LoopWorkspace(self.config)
        try:
            argv = build_verify_argv(
                cmd_id, list(args or []), workspace=workspace, workspace_path=workspace_path
            )
        except Exception as exc:
            raise BridgeError("VERIFY_ARGV_INVALID", str(exc), status_code=400) from exc
        return self.run_argv(argv, cwd=workspace_path, timeout_s=timeout_s, cancel_event=cancel_event)

    # ------------------------------------------------------------------
    # Active run registry
    # ------------------------------------------------------------------

    def _register_cancel(self, command_id: str) -> threading.Event:
        ev = threading.Event()
        with self._active_lock:
            self._cancel_events[command_id] = ev
        return ev

    def _unregister_cancel(self, command_id: str) -> None:
        with self._active_lock:
            self._cancel_events.pop(command_id, None)

    def cancel_all(self, reason: str = "KILL_SWITCH") -> dict[str, Any]:
        with self._active_lock:
            events = list(self._cancel_events.values())
        for ev in events:
            ev.set()
        cancelled_queued = 0
        for row in self.db.list_lead_commands(status="QUEUED"):
            try:
                self.router.transition(
                    row["command_id"], "CANCELLED", actor="local_ui",
                    detail={"reason": reason}, error_code=reason,
                )
                cancelled_queued += 1
            except (LeadCommandError, RecordNotFoundError):
                continue
        return {"ok": True, "cancelled_queued": cancelled_queued, "signalled_active": len(events)}

    # ------------------------------------------------------------------
    # Exec doc persistence
    # ------------------------------------------------------------------

    def _memory_service(self, workspace_path: str, workspace_id: str) -> Any:
        if self.memory_service_factory is not None:
            return self.memory_service_factory(workspace_path, workspace_id)
        return SessionMemoryService(
            self.db,
            workspace_path,
            workspace_id=workspace_id,
            config=self.config,
            paused_check=lambda: bool(self.kill_switch.is_paused()) if self.kill_switch is not None else False,
        )

    def persist_exec_doc(
        self,
        command: Mapping[str, Any],
        full_text: str,
        *,
        status: str,
    ) -> str:
        if not getattr(self.config, "r43_session_memory_enabled", False):
            return ""
        if self._kill_switch_paused():
            return ""
        advisor_session_id = str(command.get("advisor_session_id") or "")
        session = self.db.get_session(advisor_session_id) if advisor_session_id else None
        if session is None:
            return ""
        workspace_path = str(session.get("workspace_path") or "")
        workspace_id = str(command.get("workspace_id") or session.get("workspace_id") or "")
        if not workspace_path or not workspace_id:
            return ""
        try:
            svc = self._memory_service(workspace_path, workspace_id)
            sess = svc.ensure_session(advisor_session_id, topic="R44 exec log")
            title = f"R44 {command['command_id']} {command['command_kind']} {status}"[:60]
            summary = f"{status} exit={command.get('exit_code', '')} cmd={command['command_id']}"[:120]
            max_doc_bytes = int(getattr(self.config, "r43_max_doc_bytes", 32768))
            body = redact_secrets(full_text or "")[:max_doc_bytes]
            try:
                doc = svc.create_doc(
                    session_code=sess["session_code"],
                    kind="exec",
                    title=title,
                    summary=summary,
                    body=body,
                    advisor_session_id=advisor_session_id,
                    updated_by="r44_bridge",
                )
            except MemoryTooLargeError:
                body = body[: max(0, max_doc_bytes - 200)]
                doc = svc.create_doc(
                    session_code=sess["session_code"],
                    kind="exec",
                    title=title,
                    summary=summary,
                    body=body,
                    advisor_session_id=advisor_session_id,
                    updated_by="r44_bridge",
                )
            return str(doc["doc_id"])
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------

    def _finalize(
        self,
        command_id: str,
        *,
        status: str,
        exit_code: int | None,
        stdout: str = "",
        stderr: str = "",
        changed_files: Sequence[str] | None = None,
        diff_stat: str = "",
        verify_summary: str = "",
        post_snapshot_hash: str = "",
        error_code: str = "",
        full_log: str | None = None,
        exec_memory_doc_id: str = "",
        r46_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise BridgeError("COMMAND_NOT_FOUND", f"lead command not found: {command_id}", status_code=404)
        session = self.db.get_session(str(row.get("advisor_session_id") or ""))
        workspace_path = str(session.get("workspace_path") or "") if session else ""
        full = full_log if full_log is not None else "\n".join(
            p for p in (str(stdout or ""), str(stderr or "")) if p
        )
        full_with_header = "\n".join([
            f"command_id={command_id}",
            f"kind={row['command_kind']}",
            f"status={status}",
            f"exit_code={exit_code}",
            redact_secrets(str(full or "")),
        ])
        doc_id = exec_memory_doc_id or self.persist_exec_doc(row, full_with_header, status=status)
        payload_meta = self._payload(row)
        meta: dict[str, Any] = dict(payload_meta)
        if isinstance(r46_meta, Mapping):
            for _k in (
                "receipt_sha256", "billing_domain", "tier", "worker_id", "provider_id",
                "model_slug", "task_id", "actor_role", "token_usage", "tokens_in",
                "tokens_out", "est_cost_usd", "duration_ms", "fallback_from",
            ):
                if r46_meta.get(_k) not in (None, ""):
                    meta[_k] = r46_meta.get(_k)
        receipt_sha = str(meta.get("receipt_sha256") or "").strip().lower()
        billing_domain = str(meta.get("billing_domain") or "").strip()
        worker_id = str(meta.get("worker_id") or "").strip()
        provider_id = str(meta.get("provider_id") or "").strip()
        model_slug = str(meta.get("model_slug") or "").strip()
        tier = str(meta.get("tier") or "").strip()
        task_id_val = str(meta.get("task_id") or command_id)
        actor_role = str(meta.get("actor_role") or "gemini_lead").strip()
        r46_fields: dict[str, Any] = {}
        ledger = self._harness_ledger() if (receipt_sha or billing_domain) else None
        receipt_verified = False
        receipt_in_ledger = False
        if status == "COMPLETED" and (receipt_sha or billing_domain == "antigravity_native"):
            if ledger is None:
                status = "FAILED"
                error_code = "RECEIPT_LEDGER_UNAVAILABLE"
                r46_fields["receipt_verified"] = False
                r46_fields["receipt_error"] = "LEDGER_UNAVAILABLE"
            else:
                # Receipts are bound to this command: a receipt issued for another
                # command must not complete this one.
                verification = ledger.verify_receipt(
                    receipt_sha,
                    task_id=command_id,
                    worker_id=worker_id or None,
                    billing_domain=billing_domain or None,
                )
                receipt_in_ledger = bool(verification.get("ok"))
                if not receipt_in_ledger:
                    # Not in this daemon's ledger: accept a Hub receipt signed with
                    # the shared secret. A COMPLETED command needs verify exit 0.
                    from daemon.harness_ledger import verify_signed_receipt

                    verification = verify_signed_receipt(
                        receipt_sha,
                        task_id=command_id,
                        worker_id=worker_id,
                        billing_domain=billing_domain,
                        post_snapshot_hash=str(post_snapshot_hash or ""),
                        verify_exit_code=0,
                        daemon_secret=self._receipt_secret(),
                    )
                if verification.get("ok"):
                    receipt_verified = True
                    r46_fields["receipt_verified"] = True
                    r46_fields["receipt_via"] = "ledger" if receipt_in_ledger else "signature"
                    if receipt_in_ledger:
                        r46_fields["receipt_ledger_id"] = verification.get("ledger_id")
                    else:
                        task_id_val = command_id
                else:
                    status = "FAILED"
                    error_code = str(verification.get("code") or "RECEIPT_MISMATCH")
                    r46_fields["receipt_verified"] = False
                    r46_fields["receipt_error"] = error_code
        if ledger is not None and (billing_domain or receipt_sha or tier or str(meta.get("actor_role") or "")):
            if not (status == "COMPLETED" and receipt_in_ledger):
                try:
                    ledger.record_execution({
                        "workspace_id": str(row.get("workspace_id") or ""),
                        "lead_command_id": command_id,
                        "task_kind": "lead_command",
                        "billing_domain": billing_domain or "external_cheap",
                        "provider_id": provider_id,
                        "worker_id": worker_id,
                        "model_slug": model_slug,
                        "tokens_in": int(meta.get("tokens_in") or 0),
                        "tokens_out": int(meta.get("tokens_out") or 0),
                        "est_cost_usd": float(meta.get("est_cost_usd") or 0.0),
                        "duration_ms": int(meta.get("duration_ms") or 0),
                        "status": status,
                        "actor_role": actor_role,
                        "harness_task_id": task_id_val,
                        "tier": tier,
                        "exit_code": exit_code,
                        "token_usage": meta.get("token_usage") if isinstance(meta.get("token_usage"), Mapping) else {},
                        "receipt_sha256": receipt_sha if receipt_verified else "",
                        "fallback_from": str(meta.get("fallback_from") or ""),
                    })
                except Exception:
                    pass
        result: dict[str, Any] = {
            "exit_code": exit_code,
            "changed_files": list(changed_files or []),
            "diff_stat": str(diff_stat or ""),
            "verify_summary": str(verify_summary or "")[:400],
            "post_snapshot_hash": str(post_snapshot_hash or ""),
            "exec_memory_doc_id": doc_id,
        }
        if billing_domain:
            result["billing_domain"] = billing_domain
        if tier:
            result["tier"] = tier
        if worker_id:
            result["worker_id"] = worker_id
        if provider_id:
            result["provider_id"] = provider_id
        if model_slug:
            result["model_slug"] = model_slug
        if receipt_sha:
            result["receipt_sha256"] = receipt_sha
        if r46_fields:
            result.update(r46_fields)
        if status == "COMPLETED":
            self.router.mark_completed(
                command_id, result=result, exec_memory_doc_id=doc_id, actor="r44_bridge"
            )
        elif status == "TIMED_OUT":
            self.router.mark_timed_out(
                command_id, error_code=error_code or "COMMAND_TIMEOUT", result=result, actor="r44_bridge"
            )
        elif status == "CANCELLED":
            self.router.mark_cancelled(
                command_id, reason=error_code or "CANCELLED", actor="r44_bridge"
            )
            self.db.update_lead_command(
                command_id,
                result=result,
                error_code=error_code or "CANCELLED",
                exec_memory_doc_id=doc_id or None,
            )
        elif status == "FAILED":
            self.router.mark_failed(
                command_id, error_code=error_code or "EXECUTION_FAILED", result=result, actor="r44_bridge"
            )
        elif status == "INTERRUPTED":
            self.router.transition(
                command_id, "INTERRUPTED", actor="r44_bridge",
                error_code=error_code or "DAEMON_RESTART_INTERRUPTED",
                result=result, exec_memory_doc_id=doc_id or None,
            )
        else:
            raise BridgeError("INVALID_FINAL_STATUS", f"unsupported status: {status}", status_code=500)
        updated = self.db.get_lead_command(command_id)
        assert updated is not None
        return self.router.build_receipt(updated)

    # ------------------------------------------------------------------
    # Default local executors
    # ------------------------------------------------------------------

    @staticmethod
    def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
        raw = row.get("payload_json")
        if isinstance(raw, Mapping):
            return dict(raw)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                pass
        return {}

    def _default_inspect(
        self,
        row: Mapping[str, Any],
        workspace_path: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        payload = self._payload(row)
        files = payload.get("files")
        root = Path(workspace_path).resolve()
        parts: list[str] = []
        if isinstance(files, list) and files:
            for rel in files[:10]:
                if not isinstance(rel, str) or not rel.strip():
                    continue
                target = (root / rel).resolve()
                try:
                    inside = target.is_relative_to(root)
                except (OSError, ValueError):
                    inside = False
                if not inside or not target.is_file():
                    continue
                try:
                    content = "\n".join(target.read_text(encoding="utf-8", errors="replace").splitlines()[:200])
                    parts.append(f"--- {rel} ---\n{content}")
                except OSError:
                    continue
        else:
            try:
                status = self.run_argv(
                    ["git", "status", "--porcelain"],
                    cwd=workspace_path,
                    timeout_s=15.0,
                    cancel_event=cancel_event,
                )
                diff = self.run_argv(
                    ["git", "diff", "--stat"],
                    cwd=workspace_path,
                    timeout_s=15.0,
                    cancel_event=cancel_event,
                )
                if status["exit_code"] == 0 or diff["exit_code"] == 0:
                    parts.extend(p for p in (status.get("stdout"), diff.get("stdout")) if p)
                else:
                    raise RuntimeError("git unavailable")
            except Exception:
                try:
                    parts = sorted(os.listdir(workspace_path))[:100]
                except OSError:
                    parts = []
        return {
            "exit_code": 0,
            "stdout": redact_secrets("\n".join(parts))[:28000],
            "stderr": "",
            "changed_files": [],
            "diff_stat": "",
            "verify_summary": "inspect ok",
            "post_snapshot_hash": "",
        }

    def _default_update_memory_doc(
        self,
        row: Mapping[str, Any],
        workspace_path: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        payload = self._payload(row)
        kind = str(payload.get("kind") or "").strip().lower()
        op = str(payload.get("operation") or "").strip().lower()
        if op in ("refresh_file_index", "update_file_index") or bool(payload.get("refresh_file_index")) or not kind:
            return {
                "exit_code": 0,
                "stdout": "file index refresh requested",
                "stderr": "",
                "changed_files": [],
                "diff_stat": "",
                "verify_summary": "index refresh ok",
                "post_snapshot_hash": "",
            }
        if kind not in ("idea", "plan", "decision"):
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"unsupported memory kind: {kind}",
                "error_code": "MEMORY_KIND_INVALID",
            }
        if not getattr(self.config, "r43_session_memory_enabled", False):
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": "session memory is disabled",
                "error_code": "SESSION_MEMORY_DISABLED",
            }
        advisor_session_id = str(row.get("advisor_session_id") or "")
        workspace_id = str(row.get("workspace_id") or "")
        try:
            svc = self._memory_service(workspace_path, workspace_id)
            sess = svc.ensure_session(advisor_session_id, topic="R44 memory update")
            doc = svc.create_doc(
                session_code=sess["session_code"],
                kind=kind,
                title=str(payload.get("title") or f"R44 update {row['command_id']}")[:60],
                summary=str(payload.get("summary") or payload.get("title") or "r44 memory update")[:100],
                body=str(payload.get("body") or payload.get("content") or ""),
                advisor_session_id=advisor_session_id,
                updated_by="r44_bridge",
            )
            doc_id = str(doc["doc_id"])
            return {
                "exit_code": 0,
                "stdout": f"memory doc {doc_id} created",
                "stderr": "",
                "changed_files": [],
                "diff_stat": "",
                "verify_summary": doc_id,
                "post_snapshot_hash": "",
            }
        except Exception as exc:
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": str(exc),
                "error_code": "MEMORY_DOC_FAILED",
            }

    def _timeout_for_tier(self, row: Mapping[str, Any]) -> int:
        tier = str(row.get("permission_tier") or "T0")
        if tier == "T1":
            return int(getattr(self.config, "r44_t1_timeout_s", 180))
        if tier == "T2":
            return int(getattr(self.config, "r44_t2_timeout_s", 300))
        return int(getattr(self.config, "r44_t0_timeout_s", 60))

    def _run_builtin(
        self,
        command_row: Mapping[str, Any],
        *,
        channel: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        kind = str(command_row.get("command_kind") or "")
        session = self.db.get_session(str(command_row.get("advisor_session_id") or ""))
        workspace_path = str(session.get("workspace_path") or "") if session else ""
        payload = self._payload(command_row)
        if kind == "inspect_and_report":
            return self._default_inspect(command_row, workspace_path, cancel_event)
        if kind == "update_memory_doc":
            return self._default_update_memory_doc(command_row, workspace_path, cancel_event)
        if kind == "run_verify":
            cmd_id = str(payload.get("verify_cmd_id") or payload.get("cmd_id") or "")
            args = payload.get("verify_args")
            if args is None:
                args = payload.get("args")
            try:
                res = self.execute_verify_command(
                    cmd_id,
                    args,
                    workspace_path=workspace_path,
                    timeout_s=float(getattr(self.config, "r44_t0_timeout_s", 60)),
                    cancel_event=cancel_event,
                )
            except BridgeError as exc:
                return {
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": exc.message,
                    "error_code": exc.code,
                }
            exit_code = res.get("exit_code")
            return {
                "exit_code": exit_code,
                "stdout": res.get("stdout", ""),
                "stderr": res.get("stderr", ""),
                "timed_out": bool(res.get("timed_out")),
                "cancelled": bool(res.get("cancelled")),
                "verify_summary": f"{cmd_id} exit={exit_code}",
            }
        if kind == "start_deep_loop":
            if self.loop_orchestrator is None:
                return {
                    "exit_code": 1,
                    "stderr": "loop orchestrator unavailable",
                    "error_code": "LOOP_ORCHESTRATOR_UNAVAILABLE",
                }
            try:
                starter = getattr(self.loop_orchestrator, "start_loop", self.loop_orchestrator)
                res = starter(
                    str(command_row.get("advisor_session_id") or ""),
                    root_goal=str(payload.get("root_goal") or command_row.get("summary") or "R44 deep loop"),
                    workspace_path=workspace_path,
                )
                return {
                    "exit_code": 0,
                    "stdout": json.dumps(res, ensure_ascii=False, default=str)[:2000] if res else "deep loop started",
                    "verify_summary": "deep loop started",
                }
            except Exception as exc:
                return {
                    "exit_code": 1,
                    "stderr": str(exc),
                    "error_code": "LOOP_START_FAILED",
                }
        if kind == "list_harness_workers":
            try:
                workers = self.list_harness_workers()
                return {
                    "exit_code": 0,
                    "stdout": json.dumps(workers, ensure_ascii=False, default=str)[:3500],
                    "verify_summary": f"workers={workers.get('workerCount', len(workers.get('workers') or []))}",
                }
            except BridgeError as exc:
                return {"exit_code": 1, "stderr": exc.message, "error_code": exc.code}
        if kind == "abort_subagent":
            try:
                res = self.abort_harness_task(
                    task_id=str(payload.get("task_id") or payload.get("taskId") or ""),
                    run_id=str(payload.get("run_id") or payload.get("runId") or ""),
                )
                return {
                    "exit_code": 0,
                    "stdout": json.dumps(res, ensure_ascii=False, default=str)[:1500],
                    "verify_summary": "abort ok",
                }
            except BridgeError as exc:
                return {"exit_code": 1, "stderr": exc.message, "error_code": exc.code}
        if kind == "dispatch_subagent":
            sub_action = str(payload.get("action") or payload.get("sub_action") or "offload").strip().lower()
            task = {
                "command_id": str(command_row.get("command_id") or ""),
                "workspace_path": workspace_path,
                "action": sub_action,
                "prompt": str(payload.get("prompt") or command_row.get("summary") or ""),
                "payload": payload,
                "timeout_s": float(payload.get("timeout_s") or 120.0),
            }
            return self._default_hub_dispatch(task, cancel_event=cancel_event)
        if kind == "apply_atomic_ticket":
            return {
                "exit_code": 2,
                "stderr": "atomic ticket requires an executor",
                "error_code": "EXECUTOR_REQUIRED",
            }
        return {
            "exit_code": 1,
            "stderr": f"unsupported command kind: {kind}",
            "error_code": "COMMAND_KIND_UNSUPPORTED",
        }

    # ------------------------------------------------------------------
    # Hub dispatch
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_exec_result(res: dict | None) -> dict[str, Any]:
        raw = dict(res or {})
        exit_code = raw.get("exit_code")
        if exit_code is not None and not isinstance(exit_code, bool):
            try:
                exit_code = int(exit_code)
            except (TypeError, ValueError):
                exit_code = 1
        elif isinstance(exit_code, bool):
            exit_code = 0 if exit_code else 1
        return {
            "exit_code": exit_code,
            "stdout": str(raw.get("stdout") or ""),
            "stderr": str(raw.get("stderr") or ""),
            "changed_files": [str(x) for x in (raw.get("changed_files") or [])],
            "diff_stat": str(raw.get("diff_stat") or ""),
            "verify_summary": str(raw.get("verify_summary") or ""),
            "post_snapshot_hash": str(raw.get("post_snapshot_hash") or ""),
            "timed_out": bool(raw.get("timed_out")),
            "cancelled": bool(raw.get("cancelled")),
            "error_code": str(raw.get("error_code") or ""),
            "full_log": raw.get("full_log"),
            "receipt_sha256": str(raw.get("receipt_sha256") or ""),
            "billing_domain": str(raw.get("billing_domain") or ""),
            "tier": str(raw.get("tier") or ""),
            "worker_id": str(raw.get("worker_id") or ""),
            "provider_id": str(raw.get("provider_id") or ""),
            "model_slug": str(raw.get("model_slug") or ""),
            "task_id": str(raw.get("task_id") or ""),
            "actor_role": str(raw.get("actor_role") or ""),
            "token_usage": raw.get("token_usage") if isinstance(raw.get("token_usage"), Mapping) else {},
            "tokens_in": raw.get("tokens_in"),
            "tokens_out": raw.get("tokens_out"),
            "est_cost_usd": raw.get("est_cost_usd"),
            "duration_ms": raw.get("duration_ms"),
            "fallback_from": str(raw.get("fallback_from") or ""),
        }

    def _build_hub_prompt(self, row: Mapping[str, Any]) -> str:
        payload = self._payload(row)
        summary = str(row.get("summary") or "")
        encoded = json.dumps(payload, ensure_ascii=False, default=str)[:4000]
        return (
            f"R44 lead command {row['command_id']} ({row['command_kind']}).\n"
            f"Summary: {summary}\n"
            f"Payload: {encoded}\n"
            "Work inside the assigned workspace_path only. Follow payload.allowed_files and verify rules. "
            "Do not run raw shell commands. Reply with a concise result including changed files, "
            "diff stat, verification summary and post_snapshot_hash. Never include secrets."
        )

    def _hub_argv(self, workspace_path: str) -> list[str]:
        cfg_path = Path(self.hub_mcp_config_path) if self.hub_mcp_config_path else DEFAULT_HUB_MCP_CONFIG_PATH
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") or data.get("servers") or {}
        server = servers.get("subagent-hub") if isinstance(servers, Mapping) else None
        if not isinstance(server, Mapping) or not server.get("command"):
            raise BridgeError("HUB_MCP_CONFIG_INVALID", "subagent-hub server config missing", status_code=500)
        return [str(server["command"])] + [str(a) for a in (server.get("args") or [])]

    @staticmethod
    def _kill_process(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
            proc.kill()
        except Exception:
            pass

    @staticmethod
    def _read_lines(proc: subprocess.Popen[str], out: queue.Queue[str | None]) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                out.put(line)
        except Exception:
            pass
        finally:
            out.put(None)

    def _read_until_id(
        self,
        proc: subprocess.Popen[str],
        lines: queue.Queue[str | None],
        target_id: int,
        *,
        timeout_s: float,
        cancel_event: threading.Event | None,
    ) -> tuple[dict[str, Any] | None, str, bool, bool]:
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return None, "cancelled", False, True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "timed_out", True, False
            try:
                line = lines.get(timeout=min(0.05, remaining))
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    return None, "process exited", False, False
                continue
            if line is None:
                return None, "process exited", False, False
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(msg, dict) and msg.get("id") == target_id:
                return msg, "", False, False

    def _hub_http_request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> tuple[int, dict[str, Any]] | None:
        try:
            from daemon.advisor_lead import discover_hub_runtime
            import urllib.error
            import urllib.request

            rt = discover_hub_runtime()
            if rt is None:
                return None
            url = f"{rt.base_url}{path}"
            headers = {
                "Authorization": f"Bearer {rt.token}",
                "Accept": "application/json",
            }
            data = None
            if payload is not None:
                data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(req, timeout=max(1.0, float(timeout_s))) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw.strip() else {}
                    return int(resp.status), parsed if isinstance(parsed, dict) else {"raw": parsed}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    parsed = {"error": raw}
                return int(exc.code), parsed if isinstance(parsed, dict) else {"raw": parsed}
        except Exception:
            return None

    def list_harness_workers(self, session_id: str | None = None) -> dict[str, Any]:
        qs = f"?sessionId={session_id}" if session_id else ""
        resp = self._hub_http_request("GET", f"/_hub/advisor/lead/workers{qs}", timeout_s=10.0)
        if resp is None:
            raise BridgeError("HUB_OFFLINE", "Subject Harness Hub is offline", status_code=503)
        status, body = resp
        if status >= 400:
            raise BridgeError(str(body.get("code") or "HUB_ERROR"), str(body.get("error") or f"HTTP {status}"), status_code=status)
        return body

    def abort_harness_task(self, *, task_id: str = "", run_id: str = "") -> dict[str, Any]:
        resp = self._hub_http_request(
            "POST",
            "/_hub/advisor/lead/abort",
            {"taskId": task_id, "runId": run_id},
            timeout_s=15.0,
        )
        if resp is None:
            raise BridgeError("HUB_OFFLINE", "Subject Harness Hub is offline", status_code=503)
        status, body = resp
        if status >= 400:
            raise BridgeError(str(body.get("code") or "HUB_ERROR"), str(body.get("error") or f"HTTP {status}"), status_code=status)
        return body

    def _direct_hub_http_dispatch(
        self,
        task: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        command_id = str(task.get("command_id") or f"lcmd_{uuid.uuid4().hex[:12]}")
        payload = task.get("payload") if isinstance(task.get("payload"), Mapping) else {}
        sub_action = str(task.get("action") or payload.get("action") or "delegate").strip().lower()
        if sub_action not in ("offload", "delegate", "dag"):
            sub_action = "delegate"
        body: dict[str, Any] = {
            "leadCommandId": command_id,
            "action": sub_action,
            "cwd": str(task.get("workspace_path") or ""),
            "prompt": str(task.get("prompt") or payload.get("prompt") or ""),
        }
        for src_k, dst_k in (
            ("files", "files"),
            ("permission_mode", "permissionMode"),
            ("permissionMode", "permissionMode"),
            ("engine", "engine"),
            ("tier", "tier"),
            ("thinking_level", "thinkingLevel"),
            ("thinkingLevel", "thinkingLevel"),
            ("session_id", "sessionId"),
            ("dag", "dag"),
            ("tasks", "tasks"),
            ("goal", "goal"),
        ):
            if src_k in payload and payload[src_k] is not None:
                body[dst_k] = payload[src_k]
        resp = self._hub_http_request(
            "POST",
            "/_hub/advisor/lead/dispatch",
            body,
            timeout_s=float(task.get("timeout_s") or 120.0),
        )
        if resp is None:
            return None
        status, data = resp
        if status == 404:
            return None
        if status >= 400 or not data.get("ok"):
            return {
                "exit_code": 1,
                "stderr": str(data.get("error") or f"Hub HTTP {status}"),
                "error_code": str(data.get("code") or "HUB_DISPATCH_FAILED"),
            }
        text = str(data.get("text") or data.get("output") or "")
        return {
            "exit_code": 0,
            "stdout": text or json.dumps(data, ensure_ascii=False, default=str)[:3000],
            "verify_summary": f"hub:{sub_action} ok",
            "task_id": str(data.get("taskId") or data.get("runId") or ""),
            "provider_id": str(data.get("provider") or data.get("providerId") or ""),
            "model_slug": str(data.get("model") or ""),
            "receipt_sha256": str(data.get("receiptSha256") or ""),
        }

    def _default_hub_dispatch(
        self,
        task: Mapping[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        direct = self._direct_hub_http_dispatch(task)
        if direct is not None:
            return direct
        workspace_path = str(task.get("workspace_path") or "")
        prompt = str(task.get("prompt") or "")
        timeout_s = float(task.get("timeout_s") or 60.0)
        proc: subprocess.Popen[str] | None = None
        try:
            argv = self._hub_argv(workspace_path)
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                # Nothing reads it, and a full pipe would block the hub.
                "stderr": subprocess.DEVNULL,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": workspace_path,
            }
            proc = subprocess.Popen(argv, **kwargs, **hidden_subprocess_kwargs())
            assert proc.stdin is not None
            lines: queue.Queue[str | None] = queue.Queue()
            reader = threading.Thread(target=self._read_lines, args=(proc, lines), daemon=True)
            reader.start()

            init_msg = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "ag-advisor-r44-bridge", "version": "1.0"},
                },
            }
            proc.stdin.write(json.dumps(init_msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            init_resp, err, timed_out, cancelled = self._read_until_id(
                proc, lines, 1, timeout_s=15.0, cancel_event=cancel_event
            )
            if timed_out:
                self._kill_process(proc)
                return {"timed_out": True}
            if cancelled:
                self._kill_process(proc)
                return {"cancelled": True}
            if init_resp is None:
                raise RuntimeError(f"hub initialize failed: {err}")

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            call_msg = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "delegate_heavy_subagent",
                    "arguments": {
                        "cwd": workspace_path,
                        "permission_mode": "bypassPermissions",
                        "thinking_level": "low",
                        "files": [],
                        "prompt": prompt,
                    },
                },
            }
            proc.stdin.write(json.dumps(call_msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            call_resp, err, timed_out, cancelled = self._read_until_id(
                proc, lines, 3, timeout_s=timeout_s, cancel_event=cancel_event
            )
            if timed_out:
                self._kill_process(proc)
                return {"timed_out": True}
            if cancelled:
                self._kill_process(proc)
                return {"cancelled": True}
            if call_resp is None:
                raise RuntimeError(f"hub tools/call failed: {err}")
            if isinstance(call_resp.get("error"), Mapping):
                return {
                    "exit_code": 1,
                    "stderr": str(call_resp["error"]),
                    "error_code": "HUB_DISPATCH_FAILED",
                }
            result = call_resp.get("result")
            texts: list[str] = []
            is_error = False
            if isinstance(result, Mapping):
                is_error = bool(result.get("isError"))
                content = result.get("content")
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, Mapping) and item.get("type") == "text":
                            texts.append(str(item.get("text") or ""))
            text = redact_secrets("\n".join(texts))
            if is_error:
                return {"exit_code": 1, "stdout": text, "stderr": text, "error_code": "HUB_DISPATCH_FAILED"}
            return {
                "exit_code": 0,
                "stdout": text,
                "stderr": "",
                "verify_summary": text[-300:],
            }
        except Exception as exc:
            if proc is not None:
                self._kill_process(proc)
            return {"exit_code": 1, "stderr": str(exc), "error_code": "HUB_DISPATCH_FAILED"}
        finally:
            if proc is not None:
                try:
                    proc.stdin.close()  # type: ignore[union-attr]
                except Exception:
                    pass

    def _dispatch_hub(
        self,
        row: Mapping[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        session = self.db.get_session(str(row.get("advisor_session_id") or ""))
        workspace_path = str(session.get("workspace_path") or "") if session else ""
        task: dict[str, Any] = {
            "command_id": row["command_id"],
            "command_kind": row["command_kind"],
            "workspace_path": workspace_path,
            "timeout_s": self._timeout_for_tier(row),
            "prompt": self._build_hub_prompt(row),
            "summary": row.get("summary") or "",
        }
        if callable(self.hub_dispatcher):
            raw = self.hub_dispatcher(task)
            if isinstance(raw, Mapping) and isinstance(raw.get("result"), Mapping):
                merged = dict(raw)
                merged.update(raw["result"])
                return self._normalize_exec_result(merged)
            return self._normalize_exec_result(raw if isinstance(raw, Mapping) else None)
        return self._normalize_exec_result(self._default_hub_dispatch(task, cancel_event))

    # ------------------------------------------------------------------
    # Execute / dispatch / report
    # ------------------------------------------------------------------

    def execute_command(
        self,
        command_id: str,
        *,
        executor: Callable[..., Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise BridgeError("COMMAND_NOT_FOUND", f"lead command not found: {command_id}", status_code=404)
        if row["status"] in TERMINAL_STATUSES:
            return self.router.build_receipt(row)
        if row["status"] != "QUEUED":
            raise BridgeError("COMMAND_NOT_QUEUED", f"status={row['status']}", status_code=409)
        if self.is_paused():
            receipt = self.router.build_receipt(row)
            receipt["paused"] = True
            receipt["notice"] = "LEAD_PAUSED"
            return receipt
        session = self.db.get_session(str(row.get("advisor_session_id") or ""))
        if session is None:
            raise BridgeError("SESSION_NOT_FOUND", "session not found for lead command", status_code=400)
        workspace_path = str(session.get("workspace_path") or "")
        if not workspace_path:
            raise BridgeError("SESSION_NOT_FOUND", "session workspace_path missing", status_code=400)
        channel = self.choose_channel(row)
        if channel == "local_queue" and executor is None:
            return self.router.build_receipt(row)
        self.router.mark_dispatched(command_id, actor="r44_bridge", detail={"channel": channel})
        self.router.mark_running(command_id, actor="r44_bridge")
        if cancel_event is None:
            ev = self._register_cancel(command_id)
        else:
            ev = cancel_event
            with self._active_lock:
                self._cancel_events[command_id] = ev
        try:
            if executor is not None:
                res = executor(row, channel, ev)
            elif channel == "subagent_hub" and str(row.get("command_kind") or "") not in (
                "list_harness_workers",
                "abort_subagent",
                "dispatch_subagent",
            ):
                res = self._dispatch_hub(row, cancel_event=ev)
            else:
                res = self._run_builtin(row, channel=channel, cancel_event=ev)
        finally:
            self._unregister_cancel(command_id)
        normalized = self._normalize_exec_result(res if isinstance(res, Mapping) else None)
        if normalized["cancelled"] or ev.is_set():
            status = "CANCELLED"
            error_code = normalized["error_code"] or "CANCELLED"
        elif normalized["timed_out"]:
            status = "TIMED_OUT"
            error_code = normalized["error_code"] or "COMMAND_TIMEOUT"
        elif normalized["error_code"]:
            status = "FAILED"
            error_code = normalized["error_code"]
        elif normalized["exit_code"] not in (0, None):
            status = "FAILED"
            error_code = (
                ("VERIFY_FAILED" if row["command_kind"] == "run_verify" else "EXECUTION_FAILED")
                if not normalized["error_code"] else normalized["error_code"]
            )
        else:
            status = "COMPLETED"
            error_code = ""
        return self._finalize(
            command_id,
            status=status,
            exit_code=normalized["exit_code"],
            stdout=normalized["stdout"],
            stderr=normalized["stderr"],
            changed_files=normalized["changed_files"],
            diff_stat=normalized["diff_stat"],
            verify_summary=normalized["verify_summary"],
            post_snapshot_hash=normalized["post_snapshot_hash"],
            error_code=error_code,
            full_log=normalized["full_log"],
            r46_meta=normalized,
        )

    def process_pending(
        self,
        *,
        workspace_id: str | None = None,
        executor: Callable[..., Any] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        queued = list(reversed(self.db.list_lead_commands(status="QUEUED", workspace_id=workspace_id)))
        receipts: list[dict[str, Any]] = []
        for row in queued:
            if len(receipts) >= limit:
                break
            if self.is_paused():
                break
            if self.choose_channel(row) == "local_queue" and executor is None:
                continue
            receipts.append(self.execute_command(row["command_id"], executor=executor))
        return receipts

    def pull_next(self, workspace_id: str) -> dict[str, Any] | None:
        if self.is_paused() or self.router.control_owner() == "local_user":
            return None
        queued = self.db.list_lead_commands(workspace_id=workspace_id, status="QUEUED")
        if not queued:
            return None
        oldest = queued[-1]
        command_id = oldest["command_id"]
        self.router.mark_dispatched(command_id, actor="local_worker", detail={"channel": "local_queue"})
        self.router.mark_running(command_id, actor="local_worker")
        return self.db.get_lead_command(command_id)

    def report_result(
        self,
        command_id: str,
        report: Mapping[str, Any] | None,
        *,
        actor: str = "local_worker",
    ) -> dict[str, Any]:
        row = self.db.get_lead_command(command_id)
        if row is None:
            raise BridgeError("COMMAND_NOT_FOUND", f"lead command not found: {command_id}", status_code=404)
        if row["status"] in TERMINAL_STATUSES:
            return self.router.build_receipt(row)
        data: dict[str, Any] = dict(report or {})
        try:
            exit_code = int(data.get("exit_code", 1))
        except (TypeError, ValueError):
            exit_code = 1
        verify_exit = data.get("verify_exit_code")
        error_code = str(data.get("error_code") or "")
        timed_out = bool(data.get("timed_out"))
        cancelled = bool(data.get("cancelled"))
        stdout = str(data.get("stdout") or "")
        stderr = str(data.get("stderr") or "")
        full_log = data.get("full_log") or "\n".join(p for p in (stdout, stderr) if p)
        if cancelled:
            status = "CANCELLED"
            error_code = error_code or "CANCELLED"
        elif timed_out:
            status = "TIMED_OUT"
            error_code = error_code or "COMMAND_TIMEOUT"
        elif verify_exit not in (None, 0):
            status = "FAILED"
            error_code = "VERIFY_FAILED"
        elif exit_code != 0:
            status = "FAILED"
            error_code = error_code or "EXECUTION_FAILED"
        else:
            status = "COMPLETED"
            error_code = ""
        return self._finalize(
            command_id,
            status=status,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            changed_files=data.get("changed_files"),
            diff_stat=str(data.get("diff_stat") or ""),
            verify_summary=str(data.get("verify_summary") or ""),
            post_snapshot_hash=str(data.get("post_snapshot_hash") or ""),
            error_code=error_code,
            full_log=full_log,
            exec_memory_doc_id=str(data.get("exec_memory_doc_id") or ""),
            r46_meta=data,
        )

    def reconcile_interrupted(self) -> dict[str, Any]:
        count = 0
        for status in ("DISPATCHED", "RUNNING", "VERIFYING"):
            for row in self.db.list_lead_commands(status=status):
                try:
                    # The writer slot these held was freed when the daemon started.
                    self.router.transition(
                        row["command_id"], "INTERRUPTED", actor="startup_reconcile",
                        error_code="DAEMON_RESTART_INTERRUPTED",
                        detail={"reason": "daemon_restart"},
                    )
                    count += 1
                except (LeadCommandError, RecordNotFoundError):
                    continue
        with self._active_lock:
            self._cancel_events.clear()
        return {"ok": True, "interrupted": count}


__all__ = ["BridgeError", "LeadExecutionBridge", "compute_workspace_id"]
