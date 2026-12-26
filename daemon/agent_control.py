"""R26 local agent-control surface.

This module powers the local-only ``/api/mcp/advisor_control`` endpoint used by the
Antigravity stdio MCP bridge. It lets the local Antigravity agent perform all basic
Advisor operations indirectly (consult/chat controls, sessions, attachments, cloud
chat binding, system/status/tunnel/workspaces, audit/permissions/data grants, and the
full deep-collaboration loop) without touching the overlay UI.

Security model:
- Only reachable on the loopback local port with the local Bearer token (the same
  middleware that protects every ``/api/*`` route); the remote Gemini MCP surface is
  unchanged and still exposes exactly its original tools.
- Local valve keys (``user_confirmed`` / ``auto_approved``) are rejected. Mutating
  operations that need user consent require explicit ``conversation_authorized=True``
  plus a brief ``authorization_summary`` from the normal conversation (R25 model).
"""

from __future__ import annotations

import base64
import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from daemon.attachments import (
    MAX_CHUNK_BASE64_CHARS,
    MAX_INLINE_UPLOAD_BYTES,
    MAX_UPLOAD_CHUNKS,
    AttachmentError,
    validate_attachment_meta,
)
from daemon.auto_handoff import handoff_summary
from daemon.config import WorkspaceNotAllowedError, compute_workspace_id
from daemon.contracts import PROTOCOL_VERSION
from daemon.loop_orchestrator import (
    AGENT_LOOP_READ_ACTIONS,
    AGENT_LOOP_WRITE_ACTIONS,
    AGENT_LOOP_WRITE_ALIASES,
    LoopError,
)
from daemon.project_context import (
    ProjectContextError,
    collect_submitted_files,
    load_file_index,
    normalize_file_manifest,
)
from daemon.redactor import redact_secrets, redact_value
from daemon.tunnel_manager import TunnelError, TunnelNotInstalledError


_COMMON_CONTEXT_KEYS = (
    "workspace_path",
    "advisor_session_id",
    "ag_session_id",
    "loop_run_id",
    "phase_id",
    "order_id",
    "roadmap_id",
    "expected_version",
    "expected_snapshot_hash",
    "session_id",
    "file_manifest",
)
_META_KEYS = frozenset(
    {
        "category",
        "params",
        "user_confirmed",
        "auto_approved",
        "conversation_authorized",
        "authorization_summary",
    }
)
_LOOP_WRITE_ALLOWED_KEYS = frozenset(
    {
        "workspace_path",
        "loop_run_id",
        "phase_id",
        "plan",
        "order",
        "diff_gate_verdict",
        "order_id",
        "roadmap_id",
        "expected_version",
        "expected_snapshot_hash",
        "conversation_authorized",
        "authorization_summary",
        "advisor_session_id",
        "ag_session_id",
        "session_id",
        "reason",
        "root_goal",
        "goal",
        "mode",
        "collab_mode",
        "auto_policy_mode",
        "max_retries",
        "workspace_strategy",
        "idempotency_key",
        "trigger_reason",
        "snapshot_id",
        "resume_session_id",
        "blind_review_session_id",
        "require_blind",
        "conflict_policy",
        "keep_dir",
        "bundle_id",
        "shadow_id",
        "selected_action",
        "recovery_action",
        "recommended_recovery",
        "reset_streak",
        "widen_allowed_files",
        "allowed_files",
        "proposed_order_constraints",
        "next_mode_hint",
        "note",
        "suite_id",
        "cmd_id",
        "args",
        "timeout_s",
        "dry_run",
        "global_gc",
        "flaky_acknowledged",
        "patch",
        "stage",
        "override",
        "reviewer_kind",
        "reviewer_id",
        "reviewer_role",
        "reviewer_provider",
        "review_id",
        "decision",
        "decision_id",
        "option_id",
        "client_action_id",
    }
)
_LOOP_READ_ALLOWED_KEYS = frozenset(
    {
        "workspace_path",
        "loop_run_id",
        "phase_id",
        "report_id",
        "bundle_id",
        "shadow_id",
        "since_event_id",
        "max_bytes",
        "event_type",
        "actor",
        "limit",
        "advisor_session_id",
        "ag_session_id",
    }
)

# Canonical non-loop action names plus convenient aliases. Kept in one place so error
# hints stay discoverable for the agent.
_NON_LOOP_ACTIONS = tuple(
    sorted(
        {
            # status / diagnostics
            "status",
            "overview",
            "get_status",
            "daemon_status",
            "health",
            "healthz",
            "patch_status",
            "get_patch_status",
            "perf_summary",
            "get_perf_summary",
            # sessions / history
            "sessions",
            "sessions_list",
            "list_sessions",
            "get_sessions",
            "session_state",
            "get_session",
            "get_session_state",
            "switch_session",
            "select_session",
            "activate_session",
            "messages",
            "get_messages",
            "session_messages",
            "pending_actions",
            "list_actions",
            "inbox",
            "list_inbox",
            "get_inbox",
            "mark_read",
            "overlay_mark_read",
            "queue_state",
            "queue_status",
            "get_queue_state",
            # chat / consult
            "send_prompt",
            "ask_gemini",
            "send_message",
            "proxy_send_prompt",
            "stop_generation",
            "stop",
            "cancel_queued",
            "cancel_queued_turn",
            "cancel_queued_prompt",
            "review_now",
            "review",
            "deep_review",
            "deep",
            "ag_forward",
            "ask_ag_forward",
            "message_action",
            "retry_message",
            "edit_message",
            "withdraw_message",
            "view_thinking",
            "fork_sync",
            "seal_cloud_chat",
            "seal_cloud_chat_reset",
            "seal_reset",
            "reset_cloud_chat",
            "set_gemini_model",
            "set_gemini_thinking",
            "get_gemini_ui_state",
            "gemini_ui_state",
            "refresh_gemini_ui",
            "open_console",
            "bind_gemini_chat",
            "bind_gemini",
            "bind_gemini_url",
            "cloud_sessions_list",
            "proxy_sessions_list",
            "list_cloud_sessions",
            "cloud_session_snapshot",
            "get_cloud_session_snapshot",
            "switch_cloud_session",
            "proxy_switch_session",
            "upload_attachment",
            "attach_file",
            "proxy_upload_attachment",
            # data grants / action cards
            "data_grants",
            "list_data_grants",
            "revoke_data_grants",
            "clear_data_grants",
            "revoke_data_grant",
            "resolve_action",
            "confirm_action",
            "apply_card_action",
            "dismiss_action",
            # kill switch / hooks / permission policy
            "kill_switch_status",
            "paused_writes_status",
            "get_paused_writes",
            "get_kill_switch",
            "set_paused_writes",
            "kill_switch",
            "emergency_stop",
            "pause_writes",
            "toggle_paused_writes",
            "toggle_kill_switch",
            "hooks_status",
            "get_hooks_mode",
            "get_auto_submit_mode",
            "set_auto_submit_mode",
            "set_hooks_mode",
            "hooks_mode",
            "cycle_hooks_mode",
            "permission_policy",
            "permission_rules",
            "list_permission_rules",
            "get_permission_policy",
            "get_permission_rules",
            "clear_permission_rules",
            "revoke_permission_rule",
            "remove_permission_rule",
            # system / config
            "tunnel_status",
            "get_tunnel_status",
            "tunnel_start",
            "tunnel_stop",
            "workspaces",
            "list_workspaces",
            "workspaces_list",
            "get_workspaces",
            "workspaces_add",
            "add_workspace",
            "workspaces_remove",
            "remove_workspace",
            "handoffs",
            "handoffs_status",
            "list_handoffs",
            "get_handoffs",
            "audit_logs",
            "get_audit_logs",
            "list_audit_logs",
            "audit_logs_cleanup",
            "cleanup_logs",
            "pin_reset",
            "remote_pin_reset",
            "reset_remote_pin",
            "revoke_remote_tokens",
            "remote_tokens_revoke",
            "open_login_window",
            "show_browser_window",
        }
    )
)
_ALL_KNOWN_ACTIONS = tuple(
    sorted(
        set(_NON_LOOP_ACTIONS)
        | set(AGENT_LOOP_READ_ACTIONS)
        | set(AGENT_LOOP_WRITE_ACTIONS)
        | set(AGENT_LOOP_WRITE_ALIASES.keys())
    )
)
_AGENT_LOCAL_ONLY_AUTONOMY_ACTIONS = frozenset(
    {
        "enable_autonomy",
        "autonomy_enable",
        "resume_autonomy",
        "autonomy_resume",
        "revoke_autonomy",
        "autonomy_revoke",
        "update_autonomy_scope",
        "autonomy_update_scope",
    }
)
_AGENT_LOCAL_ONLY_OTHER_ACTIONS = frozenset(
    {
        "plan_review_decision",
        "decide_plan_review",
        "plan_review_decide",
        "plan_graph_override",
        "workspaces_add",
        "add_workspace",
        "workspace_add_current",
        "add_current_workspace",
        "remote_pin_get",
        "get_remote_pin",
        "pin_get",
        "lead_resume",
        "lead_handback",
    }
)


class AgentControlError(Exception):
    """Structured error mapped to ApiError by the local HTTP wrapper."""

    def __init__(self, status_code: int, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.status_code = int(status_code)
        self.code = code
        self.message = message or code
        self.details = details


class AgentControl:
    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def handle(self, body: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            return self._handle(body or {})
        except AgentControlError:
            raise
        except LoopError as exc:
            raise AgentControlError(
                exc.status_code, exc.code, exc.message, **exc.details
            ) from exc
        except Exception as exc:
            if hasattr(exc, "status_code") and hasattr(exc, "code"):
                extra = getattr(exc, "extra", None)
                if not isinstance(extra, Mapping):
                    extra = getattr(exc, "details", None)
                if not isinstance(extra, Mapping):
                    extra = {}
                raise AgentControlError(
                    int(getattr(exc, "status_code", 400)),
                    str(getattr(exc, "code", "ERROR")),
                    str(getattr(exc, "message", str(exc))),
                    **dict(extra),
                ) from exc
            raise

    def _handle(self, body: Mapping[str, Any]) -> dict[str, Any]:
        action_raw = str(body.get("action") or "").strip().lower()
        if not action_raw:
            raise AgentControlError(400, "INVALID_ACTION", "action is required")
        if action_raw in _AGENT_LOCAL_ONLY_AUTONOMY_ACTIONS:
            raise AgentControlError(
                403,
                "AUTONOMY_LOCAL_ONLY",
                f"action {action_raw!r} requires local user control; agent surface only supports "
                "autonomy status/pause/cancel",
                local_only=True,
                requested_action=action_raw,
            )
        if action_raw in _AGENT_LOCAL_ONLY_OTHER_ACTIONS:
            raise AgentControlError(
                403,
                "ACTION_NOT_ALLOWED",
                f"action {action_raw!r} requires local user control",
                local_only=True,
                requested_action=action_raw,
            )
        category = str(body.get("category") or "auto").strip().lower() or "auto"
        raw_params = body.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
        else:
            raise AgentControlError(400, "INVALID_REQUEST", "params must be a JSON object")

        forbidden: list[str] = []
        if body.get("user_confirmed") is not None:
            forbidden.append("user_confirmed")
        if body.get("auto_approved") is not None:
            forbidden.append("auto_approved")
        if "user_confirmed" in params:
            forbidden.append("user_confirmed")
        if "auto_approved" in params:
            forbidden.append("auto_approved")
        if forbidden:
            raise AgentControlError(
                403,
                "REMOTE_MUTATION_FORBIDDEN",
                "agent control cannot set local valve keys user_confirmed/auto_approved; "
                "use conversation_authorized + authorization_summary instead",
                forbidden_keys=sorted(set(forbidden)),
                allowed_actions=list(_ALL_KNOWN_ACTIONS),
            )

        ctx: dict[str, Any] = dict(params)
        for key in _COMMON_CONTEXT_KEYS:
            if ctx.get(key) is None and body.get(key) is not None:
                ctx[key] = body.get(key)
        ctx.pop("user_confirmed", None)
        ctx.pop("auto_approved", None)
        authorized = (
            body.get("conversation_authorized") is True
            or params.get("conversation_authorized") is True
        )
        summary_raw = params.get("authorization_summary")
        if not isinstance(summary_raw, str) or not summary_raw.strip():
            summary_raw = body.get("authorization_summary")
        if not isinstance(summary_raw, str):
            summary_raw = ""
        ctx["conversation_authorized"] = authorized
        ctx["authorization_summary"] = summary_raw
        ctx.pop("category", None)
        ctx.pop("params", None)

        # R31: authorizing auto-recommended execution is strictly local-UI-only.
        if action_raw in (
            "authorize_decision_auto_recommended",
            "authorize_decision_auto_recommend",
            "decision_auto_recommended",
            "auto_recommend_decision",
        ):
            raise AgentControlError(
                403,
                "DECISION_AUTO_LOCAL_ONLY",
                "authorizing auto-recommended execution for a decision point is local-UI-only; "
                "remote agents/MCP cannot call it",
                allowed_actions=list(AGENT_LOOP_WRITE_ACTIONS),
            )

        # Route loop read / write operations (or auto-detect by action name).
        if category == "loop_read":
            if action_raw not in AGENT_LOOP_READ_ACTIONS:
                raise AgentControlError(
                    400,
                    "INVALID_ACTION",
                    f"unsupported loop_read action: {action_raw!r}",
                    allowed_actions=list(AGENT_LOOP_READ_ACTIONS),
                )
            return self._loop_read(action_raw, ctx)
        if category == "loop_write":
            return self._loop_write(action_raw, ctx)
        if category in ("loop", "auto", "read", "control", "status", "chat", "session", "config", "system", "ui"):
            if action_raw in AGENT_LOOP_READ_ACTIONS:
                return self._loop_read(action_raw, ctx)
            if action_raw in AGENT_LOOP_WRITE_ACTIONS or action_raw in AGENT_LOOP_WRITE_ALIASES:
                return self._loop_write(action_raw, ctx)
            if category == "loop":
                raise AgentControlError(
                    400,
                    "INVALID_ACTION",
                    f"unsupported loop action: {action_raw!r}",
                    allowed_actions=list(_ALL_KNOWN_ACTIONS),
                )
        if action_raw in AGENT_LOOP_READ_ACTIONS:
            return self._loop_read(action_raw, ctx)
        if action_raw in AGENT_LOOP_WRITE_ACTIONS or action_raw in AGENT_LOOP_WRITE_ALIASES:
            return self._loop_write(action_raw, ctx)
        if action_raw in _NON_LOOP_ACTIONS:
            return self._control(action_raw, ctx)
        raise AgentControlError(
            400,
            "INVALID_ACTION",
            f"unsupported advisor control action: {action_raw!r}",
            allowed_actions=list(_ALL_KNOWN_ACTIONS),
            categories=["auto", "loop_read", "loop_write", "status", "chat", "session", "config", "system"],
        )

    # ------------------------------------------------------------------
    # Loop delegation
    # ------------------------------------------------------------------
    def _loop_read(self, action: str, ctx: Mapping[str, Any]) -> dict[str, Any]:
        unknown = sorted(
            k for k in ctx.keys()
            if k not in _LOOP_READ_ALLOWED_KEYS and k not in _META_KEYS
        )
        if unknown:
            raise AgentControlError(
                400,
                "INVALID_REQUEST",
                "unknown loop_read params",
                unexpected_keys=unknown,
                allowed_actions=list(AGENT_LOOP_READ_ACTIONS),
            )
        orch = self.daemon.loop_orchestrator
        kwargs: dict[str, Any] = {
            "workspace_path": ctx.get("workspace_path"),
            "loop_run_id": ctx.get("loop_run_id"),
            "phase_id": ctx.get("phase_id"),
            "report_id": ctx.get("report_id"),
            "bundle_id": ctx.get("bundle_id"),
            "shadow_id": ctx.get("shadow_id"),
            "since_event_id": ctx.get("since_event_id") or 0,
            "max_bytes": ctx.get("max_bytes"),
            "event_type": ctx.get("event_type"),
            "actor": ctx.get("actor"),
            "limit": ctx.get("limit") if ctx.get("limit") is not None else 200,
            "advisor_session_id": ctx.get("advisor_session_id"),
            "ag_session_id": ctx.get("ag_session_id"),
        }
        return orch.handle_read_op(action, **kwargs)

    def _loop_write(self, action: str, ctx: Mapping[str, Any]) -> dict[str, Any]:
        unknown = sorted(k for k in ctx.keys() if k not in _LOOP_WRITE_ALLOWED_KEYS)
        if unknown:
            raise AgentControlError(
                400,
                "INVALID_REQUEST",
                "unknown loop_write params",
                unexpected_keys=unknown,
                allowed_actions=list(AGENT_LOOP_WRITE_ACTIONS),
            )
        self._enforce_fact_gate(action, ctx)
        orch = self.daemon.loop_orchestrator
        kwargs = {key: ctx.get(key) for key in _LOOP_WRITE_ALLOWED_KEYS if key in ctx}
        kwargs["agent_surface"] = True
        kwargs["conversation_authorized"] = ctx.get("conversation_authorized") is True
        kwargs["authorization_summary"] = str(ctx.get("authorization_summary") or "")
        return orch.handle_write_op(action, **kwargs)

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_ctx(ctx: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(ctx)
        for key in _META_KEYS:
            out.pop(key, None)
        return out

    def _resolve_session(
        self,
        ctx: Mapping[str, Any],
        *,
        required: bool = True,
        create_if_missing: bool = False,
    ) -> dict[str, Any] | None:
        payload: dict[str, Any] = {}
        for key in ("advisor_session_id", "ag_session_id", "workspace_path"):
            value = ctx.get(key)
            if isinstance(value, str) and value.strip():
                payload[key] = value.strip()
        try:
            session = self.daemon._resolve_overlay_session(
                payload, create_if_missing=create_if_missing
            )
        except Exception:
            session = None
        if session is None and required:
            raise AgentControlError(
                404,
                "SESSION_NOT_FOUND",
                "no advisor session resolved; pass advisor_session_id or ag_session_id",
            )
        return session

    def _overlay_payload(
        self,
        ctx: Mapping[str, Any],
        *,
        session: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self._clean_ctx(ctx)
        if isinstance(session, Mapping):
            sid = session.get("advisor_session_id")
            ag = session.get("ag_session_id")
            ws = session.get("workspace_path")
            if sid:
                payload["advisor_session_id"] = sid
            if ag:
                payload["ag_session_id"] = ag
            if ws and not payload.get("workspace_path"):
                payload["workspace_path"] = ws
        if extra:
            payload.update(extra)
        return payload

    def _overlay_command(
        self,
        ctype: str,
        ctx: Mapping[str, Any],
        *,
        session: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self._overlay_payload(ctx, session=session, extra=extra)
        res = self.daemon._handle_overlay_command(payload, ctype)
        return res if isinstance(res, dict) else {"ok": bool(res)}

    def _overlay_action(
        self,
        name: str,
        ctx: Mapping[str, Any],
        *,
        session: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self._overlay_payload(ctx, session=session, extra=extra)
        payload["action"] = name
        res = self.daemon._handle_overlay_command(payload, "overlay_action")
        out = res if isinstance(res, dict) else {"ok": bool(res)}
        out.setdefault("action", name)
        return out

    def _require_auth(self, ctx: Mapping[str, Any], action: str, **target: Any) -> str:
        if ctx.get("conversation_authorized") is not True:
            request = {
                "policy": "conversation_explicit_authorization",
                "pending_action": action,
                "requested_action": action,
                **{k: v for k, v in target.items() if v is not None},
            }
            raise AgentControlError(
                403,
                "ACTION_NOT_ALLOWED",
                f"action {action!r} requires explicit user authorization in conversation "
                "(conversation_authorized=true + authorization_summary)",
                requires_conversation_authorization=True,
                requested_action=action,
                authorization_request=request,
            )
        summary = redact_secrets(str(ctx.get("authorization_summary") or "")).strip()[:800]
        if not summary:
            raise AgentControlError(
                400,
                "AUTHORIZATION_SUMMARY_REQUIRED",
                "conversation_authorized=true requires authorization_summary briefly "
                "describing action, target, scope/files, risk, and consequence",
            )
        return summary

    def _audit(
        self,
        action: str,
        *,
        sid: str | None = None,
        detail: Mapping[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> None:
        try:
            self.daemon.log(
                workspace_id or self.daemon._audit_workspace_id(),
                "auth_event",
                f"agent control: {action}"[:160],
                redact_value(
                    {
                        "agent_surface": "antigravity_mcp",
                        "action": action,
                        **dict(detail or {}),
                    }
                ),
                advisor_session_id=sid,
            )
        except Exception:
            pass

    def _enforce_fact_gate(self, action: str, ctx: Mapping[str, Any]) -> None:
        gate_service = getattr(self.daemon, "fact_gate", None)
        if gate_service is None or not hasattr(gate_service, "get_blocking_gate"):
            return
        session = self._resolve_session(ctx, required=False)
        raw_ws = ctx.get("workspace_path") or (session or {}).get("workspace_path")
        if not isinstance(raw_ws, str) or not raw_ws.strip():
            return
        try:
            workspace_id = compute_workspace_id(raw_ws.strip())
        except Exception:
            return
        sid = (
            (session or {}).get("advisor_session_id")
            or ctx.get("advisor_session_id")
            or None
        )
        gate = gate_service.get_blocking_gate(workspace_id, sid)
        if not gate:
            return
        raise AgentControlError(
            409,
            "FACT_CORRECTION_BLOCKED",
            "implementation/approval is blocked until Gemini confirms the structured fact-correction report "
            "and submits a revised conflict-free plan",
            action=action,
            gate_id=gate.get("gate_id"),
            status=gate.get("status"),
            workspace_id=workspace_id,
            advisor_session_id=sid,
            items=list(gate.get("items") or []),
            report_text=gate.get("report_text") or "",
            prompt_text=gate.get("prompt_text") or "",
        )

    def _queue_payload(self) -> dict[str, Any]:
        daemon = self.daemon
        daemon._ensure_turn_state()
        with daemon._turn_lock:
            active = daemon._active_turn_snapshot_locked()
            raw_queue = list(getattr(daemon, "_turn_queue", []) or [])[:50]
            queue: list[dict[str, Any]] = []
            for entry in raw_queue:
                if not isinstance(entry, Mapping):
                    continue
                queue.append(
                    {
                        "turn_id": entry.get("turn_id"),
                        "advisor_session_id": entry.get("advisor_session_id"),
                        "ag_session_id": entry.get("ag_session_id"),
                        "state": entry.get("state"),
                        "mode": entry.get("mode"),
                        "request_id": entry.get("request_id"),
                        "priority": entry.get("priority", 1),
                        "created_at": entry.get("created_at"),
                    }
                )
            total = len(getattr(daemon, "_turn_queue", []) or [])
        return {
            "ok": True,
            "active_turn": active,
            "queue": queue,
            "queue_length": total,
            "bridge_connected": daemon.ws_hub.has_role("pwa_bridge"),
        }

    def _session_state_payload(self, session: Mapping[str, Any], ctx: Mapping[str, Any]) -> dict[str, Any]:
        daemon = self.daemon
        sid = str(session.get("advisor_session_id") or "")
        ag = session.get("ag_session_id")
        loop_state: dict[str, Any] | None = None
        try:
            loop_state = daemon.loop_orchestrator.get_loop_state(
                ctx.get("loop_run_id") or session.get("active_loop_id"),
                session_id=sid,
                workspace_path=session.get("workspace_path"),
                max_bytes=64000,
            )
        except Exception:
            loop_state = None
        try:
            pending_actions = daemon.overlay_hub.store.get_actions(sid, limit=50)
        except Exception:
            pending_actions = []
        state: dict[str, Any] = {
            "advisor_session_id": sid,
            "ag_session_id": ag,
            "workspace_id": session.get("workspace_id"),
            "workspace_path": session.get("workspace_path"),
            "title": session.get("title"),
            "gemini_chat_url": session.get("gemini_chat_url"),
            "current_generation": session.get("current_generation"),
            "auto_submit_mode": session.get("auto_submit_mode") or daemon.auto_handoff.default_mode(),
            "collab_mode": session.get("collab_mode") or "daily",
            "active_loop_id": session.get("active_loop_id"),
            "observed_exec_state": session.get("observed_exec_state"),
            "version": session.get("version"),
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
            "is_active_session": daemon.get_active_session_id() == sid,
            "bridge_connected": daemon.ws_hub.has_role("pwa_bridge"),
            "paused_writes": daemon.kill_switch.is_paused(),
            "data_request_grants": daemon.list_data_grants(sid),
            "pending_actions": pending_actions,
            "handoff_status": daemon.auto_handoff.status(sid),
            "loop_state": loop_state,
            "phase_authorization": (loop_state or {}).get("phase_authorization") if isinstance(loop_state, dict) else None,
            "queue_state": self._queue_payload(),
        }
        return {"ok": True, "session": state, **state}

    # ------------------------------------------------------------------
    # Non-loop control actions
    # ------------------------------------------------------------------
    def _control(self, action: str, ctx: Mapping[str, Any]) -> dict[str, Any]:
        daemon = self.daemon

        # ---- status / diagnostics (read-only) ----
        if action in ("status", "overview", "get_status", "daemon_status"):
            out = dict(daemon.get_status())
            out["active_session_id"] = daemon.get_active_session_id()
            out["bridge_connected"] = daemon.ws_hub.has_role("pwa_bridge")
            out["active_turn"] = daemon._active_turn_snapshot()
            out["queue_state"] = self._queue_payload()
            return out
        if action in ("health", "healthz"):
            return {
                "ok": True,
                "daemon_online": True,
                "protocol_version": PROTOCOL_VERSION,
                "paused_writes": daemon.kill_switch.is_paused(),
                "bridge_connected": daemon.ws_hub.has_role("pwa_bridge"),
            }
        if action in ("patch_status", "get_patch_status"):
            return daemon.get_patch_status()
        if action in ("perf_summary", "get_perf_summary"):
            try:
                summary = daemon.perf_tracer.summary()
            except Exception as exc:
                raise AgentControlError(500, "PERF_SUMMARY_FAILED", str(exc)) from exc
            return summary if isinstance(summary, dict) else {"ok": True, "summary": summary}

        # ---- sessions / history / queue ----
        if action in ("sessions", "sessions_list", "list_sessions", "get_sessions"):
            return daemon.list_sessions_payload()
        if action in ("inbox", "list_inbox", "get_inbox"):
            return daemon.list_inbox_payload()
        if action in ("queue_state", "queue_status", "get_queue_state"):
            return self._queue_payload()
        if action in ("session_state", "get_session", "get_session_state"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._session_state_payload(session, ctx)
        if action in ("messages", "get_messages", "session_messages"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            try:
                limit = max(1, min(int(ctx.get("limit") or 50), 300))
            except Exception:
                limit = 50
            try:
                msgs = daemon.overlay_hub.store.get_messages(sid, limit=limit)
            except Exception as exc:
                raise AgentControlError(500, "MESSAGES_READ_FAILED", str(exc)) from exc
            return {
                "ok": True,
                "advisor_session_id": sid,
                "ag_session_id": session.get("ag_session_id"),
                "messages": redact_value(msgs),
                "count": len(msgs),
            }
        if action in ("pending_actions", "list_actions"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            try:
                limit = max(1, min(int(ctx.get("limit") or 50), 100))
            except Exception:
                limit = 50
            try:
                actions = daemon.overlay_hub.store.get_actions(sid, limit=limit)
            except Exception as exc:
                raise AgentControlError(500, "ACTIONS_READ_FAILED", str(exc)) from exc
            return {
                "ok": True,
                "advisor_session_id": sid,
                "actions": redact_value(actions),
                "count": len(actions),
            }
        if action in ("switch_session", "select_session", "activate_session"):
            created = False
            session: dict[str, Any] | None = None
            if ctx.get("create") is True:
                ag_ref = str(
                    ctx.get("ag_session_id")
                    or ctx.get("new_ag_session_id")
                    or ctx.get("advisor_session_id")
                    or ""
                ).strip()
                raw_ws = ctx.get("workspace_path")
                if not ag_ref:
                    raise AgentControlError(
                        400, "INVALID_REQUEST", "ag_session_id is required when create=true"
                    )
                if not isinstance(raw_ws, str) or not raw_ws.strip():
                    allowed = list(getattr(daemon.config, "allowed_workspaces", []) or [])
                    raw_ws = allowed[0] if allowed else None
                if not raw_ws:
                    raise AgentControlError(400, "WORKSPACE_REQUIRED", "workspace_path is required")
                try:
                    resolved_ws = daemon.config.ensure_allowed_workspace(raw_ws)
                except WorkspaceNotAllowedError as exc:
                    raise AgentControlError(403, "WORKSPACE_NOT_ALLOWED", str(exc)) from exc
                try:
                    session = daemon.fork_engine.ensure_session(str(resolved_ws), ag_ref)
                except Exception as exc:
                    raise AgentControlError(400, "SESSION_CREATE_FAILED", str(exc)) from exc
                created = True
            else:
                session = self._resolve_session(ctx, required=True)
            assert session is not None
            with daemon.op_lock:
                daemon._active_session_id = session["advisor_session_id"]
                daemon._overlay_pending_ag_session_id = session.get("ag_session_id")
                try:
                    daemon.emit_event(
                        "session_switched",
                        {
                            "advisor_session_id": session["advisor_session_id"],
                            "ag_session_id": session["ag_session_id"],
                            "gemini_chat_url": session.get("gemini_chat_url"),
                            "active_session_id": session["advisor_session_id"],
                        },
                        workspace_id=session.get("workspace_id"),
                        advisor_session_id=session["advisor_session_id"],
                    )
                except Exception:
                    pass
            out = {
                "ok": True,
                "created": created,
                "active_session_id": session["advisor_session_id"],
                "advisor_session_id": session["advisor_session_id"],
                "ag_session_id": session.get("ag_session_id"),
                "workspace_id": session.get("workspace_id"),
                "workspace_path": session.get("workspace_path"),
                "gemini_chat_url": session.get("gemini_chat_url"),
                "collab_mode": session.get("collab_mode") or "daily",
                "active_loop_id": session.get("active_loop_id"),
            }
            self._audit(action, sid=session["advisor_session_id"], detail={"created": created})
            return out
        if action in ("mark_read", "overlay_mark_read"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._overlay_command("overlay_mark_read", ctx, session=session)

        # ---- chat / consult ----
        if action in ("send_prompt", "ask_gemini", "send_message", "proxy_send_prompt"):
            session = self._resolve_session(ctx, required=False, create_if_missing=True)
            res = self._overlay_command("user_send_to_gemini", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(
                    action,
                    sid=res.get("advisor_session_id") or (session or {}).get("advisor_session_id"),
                    detail={
                        "request_id": res.get("request_id"),
                        "turn_id": res.get("turn_id"),
                        "queued": res.get("queued"),
                    },
                )
            return res
        if action in ("stop_generation", "stop"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._overlay_command("proxy_stop_generation", ctx, session=session)
        if action in ("cancel_queued", "cancel_queued_turn", "cancel_queued_prompt"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._overlay_command("cancel_queued_turn", ctx, session=session)
        if action in ("review_now", "review", "deep_review", "deep"):
            name = "deep_review" if action in ("deep_review", "deep") else "review_now"
            session = self._resolve_session(ctx, required=False, create_if_missing=True)
            res = self._overlay_action(name, ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(name, sid=res.get("advisor_session_id"), detail={"task_id": res.get("task_id")})
            return res
        if action in ("ag_forward", "ask_ag_forward"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._overlay_action("ag_forward", ctx, session=session)
        if action in (
            "message_action",
            "retry_message",
            "edit_message",
            "withdraw_message",
            "view_thinking",
        ):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            if action == "message_action":
                msg_action = str(
                    ctx.get("message_action") or ctx.get("op") or ctx.get("action") or ""
                ).strip().lower()
                if not msg_action:
                    raise AgentControlError(
                        400, "INVALID_REQUEST", "message_action or op is required for message_action"
                    )
            else:
                msg_action = action.replace("_message", "").replace("view_thinking", "view_thinking")
                if action == "view_thinking":
                    msg_action = "view_thinking"
            return self._overlay_command(
                "overlay_message_action", ctx, session=session, extra={"action": msg_action}
            )
        if action == "fork_sync":
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            self._require_auth(ctx, "fork_sync", advisor_session_id=session.get("advisor_session_id"))
            res = self._overlay_action("fork_sync", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(action, sid=session.get("advisor_session_id"))
            return res
        if action in ("seal_cloud_chat", "seal_cloud_chat_reset", "seal_reset", "reset_cloud_chat"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            self._require_auth(ctx, "seal_cloud_chat", advisor_session_id=session.get("advisor_session_id"))
            res = self._overlay_action("seal_reset", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit("seal_cloud_chat", sid=session.get("advisor_session_id"))
            return res
        if action in ("set_gemini_model", "set_gemini_thinking"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            res = self._overlay_action(action, ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(
                    action,
                    sid=session.get("advisor_session_id"),
                    detail={"model": ctx.get("model"), "thinking": ctx.get("thinking")},
                )
            return res
        if action in ("get_gemini_ui_state", "gemini_ui_state", "refresh_gemini_ui"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            return self._overlay_action(action, ctx, session=session)
        if action == "open_console":
            return self._overlay_action("open_console", ctx)
        if action in ("bind_gemini_chat", "bind_gemini", "bind_gemini_url"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            url = ctx.get("gemini_chat_url") or ctx.get("url") or ctx.get("chat_url")
            if not isinstance(url, str) or not url.strip():
                raise AgentControlError(400, "INVALID_REQUEST", "gemini_chat_url (or url) is required")
            allow_rebind = ctx.get("allow_rebind") is True
            if allow_rebind:
                self._require_auth(ctx, "bind_gemini_chat:rebind", advisor_session_id=sid)
            res = daemon.bind_gemini_url(sid, url.strip(), allow_rebind=allow_rebind)
            self._audit("bind_gemini_chat", sid=sid, detail={"allow_rebind": allow_rebind})
            return res if isinstance(res, dict) else {"ok": True, "session": res}
        if action in ("cloud_sessions_list", "proxy_sessions_list", "list_cloud_sessions"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            request_id = str(ctx.get("request_id") or f"agent_sessions_{uuid.uuid4().hex[:10]}")[:120]
            try:
                with daemon._agent_bridge_lock:
                    prev = (daemon._agent_bridge_cache.get(sid) or {}).get("proxy_sessions_list")
                    prev_ts = float(prev.get("received_at") or 0.0) if isinstance(prev, dict) else 0.0
            except Exception:
                prev_ts = 0.0
            started_at = time.time()
            res = self._overlay_command(
                "proxy_sessions_list", ctx, session=session, extra={"request_id": request_id}
            )
            if isinstance(res, dict) and res.get("ok") and res.get("queued"):
                try:
                    wait_s = float(ctx.get("wait_timeout_s") or 0.6)
                except Exception:
                    wait_s = 0.6
                deadline = time.time() + max(0.0, min(wait_s, 2.0))
                while time.time() < deadline:
                    try:
                        with daemon._agent_bridge_lock:
                            entry = (daemon._agent_bridge_cache.get(sid) or {}).get("proxy_sessions_list")
                    except Exception:
                        entry = None
                    if isinstance(entry, dict):
                        recv_ts = float(entry.get("received_at") or 0.0)
                        if recv_ts > prev_ts and recv_ts >= started_at - 0.01:
                            cached = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
                            return {
                                "ok": bool(cached.get("ok", True)),
                                "queued": False,
                                "cached": True,
                                "request_id": request_id,
                                "advisor_session_id": sid,
                                "ag_session_id": session.get("ag_session_id"),
                                "bridge_connected": True,
                                "sessions": cached.get("sessions", []),
                                "chat_url": cached.get("chat_url"),
                                "code": cached.get("code"),
                                "message": cached.get("message"),
                                "created_at": cached.get("created_at"),
                            }
                    time.sleep(0.05)
            return res
        if action in ("cloud_session_snapshot", "get_cloud_session_snapshot"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            try:
                with daemon._agent_bridge_lock:
                    entry = (daemon._agent_bridge_cache.get(sid) or {}).get("proxy_session_snapshot")
            except Exception:
                entry = None
            if not isinstance(entry, dict) or not isinstance(entry.get("payload"), dict):
                return {
                    "ok": False,
                    "error": "SNAPSHOT_NOT_AVAILABLE",
                    "message": "no cached cloud session snapshot for this session yet",
                }
            payload = dict(entry["payload"])
            payload["ok"] = bool(payload.get("ok", True))
            payload["cached"] = True
            return payload
        if action in ("switch_cloud_session", "proxy_switch_session"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            self._require_auth(ctx, "switch_cloud_session", advisor_session_id=session.get("advisor_session_id"))
            res = self._overlay_command("proxy_switch_session", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(
                    "switch_cloud_session",
                    sid=session.get("advisor_session_id"),
                    detail={"url": res.get("url")},
                )
            return res
        if action in ("upload_attachment", "attach_file", "proxy_upload_attachment"):
            return self._upload_attachment(ctx)

        # ---- data grants / action cards ----
        if action in ("data_grants", "list_data_grants"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            return {
                "ok": True,
                "advisor_session_id": sid,
                "data_request_grants": daemon.list_data_grants(sid),
            }
        if action in ("revoke_data_grants", "clear_data_grants", "revoke_data_grant"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            res = self._overlay_action("revoke_data_grants", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit("revoke_data_grants", sid=session.get("advisor_session_id"), detail={"removed": res.get("removed")})
            return res
        if action in ("resolve_action", "confirm_action", "apply_card_action"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            self._require_auth(ctx, "resolve_action", advisor_session_id=session.get("advisor_session_id"))
            res = self._overlay_action("resolve_action", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(
                    "resolve_action",
                    sid=session.get("advisor_session_id"),
                    detail={"action_id": ctx.get("action_id") or ctx.get("card_id") or ctx.get("id"), "option_id": ctx.get("option_id") or ctx.get("option")},
                )
            return res
        if action == "dismiss_action":
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            res = self._overlay_action("dismiss_action", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit("dismiss_action", sid=session.get("advisor_session_id"))
            return res

        # ---- kill switch / hooks / permissions ----
        if action in ("kill_switch_status", "paused_writes_status", "get_paused_writes", "get_kill_switch"):
            session = self._resolve_session(ctx, required=False)
            sid = (session or {}).get("advisor_session_id")
            paused = daemon.kill_switch.is_paused()
            return {
                "ok": True,
                "paused_writes": paused,
                "kill_switch": paused,
                "advisor_session_id": sid if sid else ctx.get("advisor_session_id"),
                "handoff_status": daemon.auto_handoff.status(sid if sid else ctx.get("advisor_session_id")),
            }
        if action in ("set_paused_writes", "kill_switch", "emergency_stop", "pause_writes", "toggle_paused_writes", "toggle_kill_switch"):
            if action in ("toggle_paused_writes", "toggle_kill_switch"):
                target_paused = not daemon.kill_switch.is_paused()
            else:
                raw_paused = ctx.get("paused")
                if raw_paused is None:
                    raw_paused = ctx.get("paused_writes")
                if raw_paused is None:
                    target_paused = True
                elif isinstance(raw_paused, bool):
                    target_paused = raw_paused
                else:
                    raise AgentControlError(400, "INVALID_REQUEST", "paused must be a bool")
            if target_paused is False:
                raise AgentControlError(
                    403,
                    "ACTION_NOT_ALLOWED",
                    "an agent can engage the Kill Switch but only the user can release it, "
                    "in the overlay or local console",
                    local_only=True,
                    requested_action=action,
                )
            session = self._resolve_session(ctx, required=False)
            sid = (session or {}).get("advisor_session_id") or ctx.get("advisor_session_id")
            paused_out = daemon.set_paused_writes(bool(target_paused))
            self._audit(action, sid=sid, detail={"paused_writes": paused_out})
            return {
                "ok": True,
                "action": action,
                "advisor_session_id": sid,
                "paused_writes": paused_out,
                "kill_switch": paused_out,
                "handoff_status": daemon.auto_handoff.status(sid),
            }
        if action in ("hooks_status", "get_hooks_mode", "get_auto_submit_mode"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            sid = str(session["advisor_session_id"])
            mode = session.get("auto_submit_mode") or daemon.auto_handoff.default_mode()
            return {
                "ok": True,
                "advisor_session_id": sid,
                "auto_submit_mode": mode,
                "handoff_status": daemon.auto_handoff.status(sid),
            }
        if action in ("set_auto_submit_mode", "set_hooks_mode", "hooks_mode", "cycle_hooks_mode"):
            session = self._resolve_session(ctx, required=True)
            assert session is not None
            self._require_auth(ctx, "set_auto_submit_mode", advisor_session_id=session.get("advisor_session_id"))
            res = self._overlay_action("set_hooks_mode", ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(
                    "set_auto_submit_mode",
                    sid=session.get("advisor_session_id"),
                    detail={"auto_submit_mode": res.get("auto_submit_mode")},
                )
            return res
        if action in ("permission_policy", "permission_rules", "list_permission_rules", "get_permission_policy", "get_permission_rules"):
            policy = daemon._permission_policy_payload()
            return {
                "ok": True,
                "permission_policy": policy,
                "permission_rules": policy.get("rules", []),
            }
        if action in ("clear_permission_rules", "revoke_permission_rule", "remove_permission_rule"):
            session = self._resolve_session(ctx, required=False)
            res = self._overlay_action(action, ctx, session=session)
            if isinstance(res, dict) and res.get("ok"):
                self._audit(action, sid=(session or {}).get("advisor_session_id"), detail={"removed": res.get("removed")})
            return res

        # ---- system / config ----
        if action in ("tunnel_status", "get_tunnel_status"):
            status = daemon.tunnel_manager.status()
            public_url = status.get("public_url") if status.get("running") else None
            return {
                "ok": True,
                "tunnel": status,
                "remote_mcp_url": f"{public_url}/mcp" if public_url else None,
            }
        if action == "tunnel_start":
            self._require_auth(ctx, "tunnel_start")
            try:
                res = daemon.start_tunnel()
            except TunnelNotInstalledError as exc:
                raise AgentControlError(503, getattr(exc, "code", "TUNNEL_NOT_INSTALLED"), str(exc)) from exc
            except TunnelError as exc:
                raise AgentControlError(502, getattr(exc, "code", "TUNNEL_ERROR"), str(exc)) from exc
            self._audit("tunnel_start")
            return res if isinstance(res, dict) else {"ok": True, "tunnel": res}
        if action == "tunnel_stop":
            try:
                res = daemon.stop_tunnel()
            except TunnelNotInstalledError as exc:
                raise AgentControlError(503, getattr(exc, "code", "TUNNEL_NOT_INSTALLED"), str(exc)) from exc
            except TunnelError as exc:
                raise AgentControlError(502, getattr(exc, "code", "TUNNEL_ERROR"), str(exc)) from exc
            self._audit("tunnel_stop")
            return res if isinstance(res, dict) else {"ok": True, "tunnel": res}
        if action in ("workspaces", "list_workspaces", "workspaces_list", "get_workspaces"):
            return {"ok": True, "workspaces": daemon.workspaces_payload()}
        if action in ("workspaces_add", "add_workspace"):
            self._require_auth(ctx, action)
            raw_path = ctx.get("path") or ctx.get("workspace_path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise AgentControlError(400, "INVALID_REQUEST", "path is required")
            workspaces = daemon.add_workspace(raw_path)
            self._audit(action, detail={"workspace_path": raw_path})
            return {"ok": True, "workspaces": workspaces}
        if action in ("workspaces_remove", "remove_workspace"):
            self._require_auth(ctx, action)
            raw_path = ctx.get("path") or ctx.get("workspace_path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise AgentControlError(400, "INVALID_REQUEST", "path is required")
            workspaces = daemon.remove_workspace(raw_path)
            self._audit(action, detail={"workspace_path": raw_path})
            return {"ok": True, "workspaces": workspaces}
        if action in ("handoffs", "handoffs_status", "list_handoffs", "get_handoffs"):
            sid = ctx.get("advisor_session_id")
            sid = sid.strip() if isinstance(sid, str) and sid.strip() else None
            status = daemon.auto_handoff.status(sid)
            try:
                safe_limit = max(1, min(int(ctx.get("limit") or 50), 200))
                rows = daemon.db.list_handoffs(advisor_session_id=sid, limit=safe_limit)
                items = [handoff_summary(row) for row in rows]
            except Exception:
                items = []
            return {"ok": True, "status": status, "handoffs": items, **status}
        if action in ("audit_logs", "get_audit_logs", "list_audit_logs"):
            try:
                limit = max(1, min(int(ctx.get("limit") or 200), 1000))
            except Exception:
                limit = 200
            return daemon.list_audit_logs(
                limit=limit,
                log_type=ctx.get("log_type") or None,
                workspace_id=ctx.get("workspace_id") or None,
                task_id=ctx.get("task_id") or None,
                advisor_session_id=ctx.get("advisor_session_id") or None,
            )
        if action in ("audit_logs_cleanup", "cleanup_logs"):
            self._require_auth(ctx, action)
            res = daemon.cleanup_logs()
            self._audit(action)
            return res if isinstance(res, dict) else {"ok": True, "result": res}
        if action in ("pin_reset", "remote_pin_reset", "reset_remote_pin"):
            self._require_auth(ctx, "remote_pin_reset")
            result = dict(daemon.remote_auth.reset_pin(revoke_tokens=bool(ctx.get("revoke_tokens", False))))
            result.pop("pin", None)
            self._audit("remote_pin_reset", detail={"revoke_tokens": bool(ctx.get("revoke_tokens", False))})
            return {"ok": True, **result}
        if action in ("revoke_remote_tokens", "remote_tokens_revoke"):
            result = dict(daemon.remote_auth.revoke_all_tokens(rotate_pin=bool(ctx.get("rotate_pin", False))))
            result.pop("pin", None)
            self._audit("revoke_remote_tokens", detail={"rotate_pin": bool(ctx.get("rotate_pin", False))})
            return {"ok": True, **result}
        if action in ("open_login_window", "show_browser_window"):
            self._require_auth(ctx, action)
            payload = {"action": "show", "explicit_user_action": True}
            res = daemon._handle_overlay_command(payload, "shell_window_command")
            self._audit(action)
            return res if isinstance(res, dict) else {"ok": bool(res)}

        if action in (
            "lead_status", "lead_pause", "lead_stop",
            "lead_takeover", "lead_commands",
        ):
            from daemon.lead_api import LeadApiError, handle_lead_request

            mapping = {
                "lead_status": "control_status",
                "lead_pause": "pause",
                "lead_stop": "stop",
                "lead_takeover": "takeover",
                "lead_commands": "list",
            }
            payload = dict(ctx)
            payload["action"] = mapping[action]
            try:
                res = handle_lead_request(self.daemon, payload, local_ui=True)
            except LeadApiError as exc:
                raise AgentControlError(
                    exc.status_code, exc.code, exc.message, **exc.details
                ) from exc
            self._audit(
                action,
                sid=ctx.get("advisor_session_id"),
                detail={
                    "control_owner": (res or {}).get("control_owner")
                    if isinstance(res, dict)
                    else None
                },
            )
            return res

        raise AgentControlError(
            400,
            "INVALID_ACTION",
            f"unsupported advisor control action: {action!r}",
            allowed_actions=list(_ALL_KNOWN_ACTIONS),
        )

    # ------------------------------------------------------------------
    # Attachment upload from an allowed workspace file
    # ------------------------------------------------------------------
    def _upload_attachment(self, ctx: Mapping[str, Any]) -> dict[str, Any]:
        daemon = self.daemon
        session = self._resolve_session(ctx, required=True)
        assert session is not None
        sid = str(session["advisor_session_id"])
        raw_path = ctx.get("path") or ctx.get("file_path") or ctx.get("source_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise AgentControlError(400, "INVALID_REQUEST", "path (file_path) is required")
        raw_ws = session.get("workspace_path") or ctx.get("workspace_path")
        if not isinstance(raw_ws, str) or not raw_ws.strip():
            raise AgentControlError(400, "WORKSPACE_NOT_FOUND", "session has no workspace")
        try:
            workspace_root = Path(daemon.config.ensure_allowed_workspace(raw_ws))
        except WorkspaceNotAllowedError as exc:
            raise AgentControlError(403, "WORKSPACE_NOT_ALLOWED", str(exc)) from exc
        root_resolved = workspace_root.resolve()
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise AgentControlError(
                403, "PATH_ESCAPE", "attachment path must stay inside the session workspace"
            ) from exc
        except OSError as exc:
            raise AgentControlError(400, "INVALID_PATH", str(exc)) from exc
        if not resolved.exists():
            raise AgentControlError(404, "FILE_NOT_FOUND", f"file not found: {resolved}")
        if not resolved.is_file():
            raise AgentControlError(400, "INVALID_UPLOAD_DATA", "attachment path must be a file")
        try:
            size = resolved.stat().st_size
        except OSError as exc:
            raise AgentControlError(400, "FILE_READ_FAILED", str(exc)) from exc
        if size <= 0:
            raise AgentControlError(400, "INVALID_UPLOAD_DATA", "attachment file is empty")
        if size > MAX_INLINE_UPLOAD_BYTES:
            raise AgentControlError(
                413,
                "UPLOAD_TOO_LARGE",
                "attachment exceeds the 4MB inline upload limit; open the browser window to attach larger files",
            )
        try:
            raw = resolved.read_bytes()
        except OSError as exc:
            raise AgentControlError(400, "FILE_READ_FAILED", str(exc)) from exc
        name = ctx.get("name") or resolved.name
        mime = ctx.get("mime")
        try:
            clean_name, clean_mime, declared_size = validate_attachment_meta(
                name, mime, len(raw)
            )
        except AttachmentError as exc:
            raise AgentControlError(400, exc.code, exc.message) from exc
        b64 = base64.b64encode(raw).decode("ascii")
        chunk_size = max(4, int(MAX_CHUNK_BASE64_CHARS) - (int(MAX_CHUNK_BASE64_CHARS) % 4))
        # Keep chunks comfortably under the 2MB base64 per-chunk cap and 4-char aligned.
        chunk_size = min(chunk_size, 2_000_000 - (2_000_000 % 4))
        chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)] or [""]
        if len(chunks) > MAX_UPLOAD_CHUNKS:
            raise AgentControlError(413, "UPLOAD_TOO_LARGE", "attachment requires too many chunks")
        upload_id = str(ctx.get("upload_id") or f"agent_{uuid.uuid4().hex[:12]}")[:80]
        mode = str(ctx.get("mode") or "inline").strip().lower()
        if mode != "inline":
            raise AgentControlError(
                400,
                "UPLOAD_DEGRADED",
                "large-file proxy upload is unavailable; open the browser window to attach directly",
            )
        relative_path = resolved.relative_to(root_resolved).as_posix()
        uploaded_at = str(ctx.get("uploaded_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        try:
            raw_manifest = ctx.get("file_manifest")
            if raw_manifest is not None:
                explicit_manifest = normalize_file_manifest(
                    raw_manifest, workspace_root=root_resolved
                )
            else:
                explicit_manifest = []
            submitted_manifest = collect_submitted_files(
                root_resolved,
                file_manifest=explicit_manifest,
                attachments=[
                    {
                        "path": relative_path,
                        "name": clean_name,
                        "role": ctx.get("role"),
                        "key_exports": ctx.get("key_exports"),
                        "uploaded_at": uploaded_at,
                    }
                ],
                uploaded_at=uploaded_at,
                file_index=load_file_index(root_resolved),
            )
        except ProjectContextError as exc:
            raise AgentControlError(400, exc.code, exc.message) from exc
        current_entry = next(
            (
                item
                for item in submitted_manifest
                if str(item.get("path") or "").casefold() == relative_path.casefold()
            ),
            submitted_manifest[0] if submitted_manifest else {},
        )
        final: dict[str, Any] | None = None
        for index, chunk in enumerate(chunks):
            ack = self._overlay_command(
                "proxy_upload_attachment",
                ctx,
                session=session,
                extra={
                    "upload_id": upload_id,
                    "name": clean_name,
                    "mime": clean_mime,
                    "size_bytes": declared_size,
                    "chunk_index": index,
                    "chunk_total": len(chunks),
                    "data_b64": chunk,
                    "mode": "inline",
                    "relative_path": relative_path,
                    "file_manifest": submitted_manifest,
                },
            )
            if not isinstance(ack, dict):
                final = {"ok": False, "error": "UPLOAD_FAILED"}
                break
            final = ack
            if not ack.get("ok"):
                break
        out = final or {"ok": False, "error": "UPLOAD_FAILED"}
        if isinstance(out, dict):
            out = dict(out)
            out.setdefault("relative_path", relative_path)
            out.setdefault("role", current_entry.get("role") or "unannotated")
            out.setdefault("file_manifest", submitted_manifest)
        try:
            workspace_id = compute_workspace_id(str(root_resolved))
        except Exception:
            workspace_id = None
        self._audit(
            "upload_attachment",
            sid=sid,
            workspace_id=workspace_id,
            detail={
                "path": str(resolved),
                "relative_path": relative_path,
                "name": clean_name,
                "role": current_entry.get("role") or "unannotated",
                "key_exports": current_entry.get("key_exports"),
                "uploaded_at": uploaded_at,
                "file_manifest": submitted_manifest,
                "mime": clean_mime,
                "size_bytes": declared_size,
                "chunks": len(chunks),
                "redacted": out.get("redacted") if isinstance(out, dict) else None,
            },
        )
        return out
