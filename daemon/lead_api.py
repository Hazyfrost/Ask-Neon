"""R44: local/remote lead command API handlers and control hooks."""

from __future__ import annotations

import json
import threading
from typing import Any

from daemon.command_router import CommandRouter, LeadCommandError
from daemon.db import RecordNotFoundError
from daemon.subagent_hub_bridge import BridgeError, LeadExecutionBridge

_RUNTIME_LOCK = threading.Lock()
_RUNTIME_FALLBACK: dict[int, tuple[CommandRouter, LeadExecutionBridge]] = {}

_ACTION_ALIASES = {
    "lead_status": "control_status",
    "lead_pause": "pause",
    "lead_resume": "resume",
    "lead_takeover": "takeover",
    "lead_handback": "handback",
    "lead_stop": "stop",
    "lead_resume_writes": "resume_writes",
    "lead_commands": "list",
    "lead_confirm": "confirm",
    "lead_reject": "reject",
}

_MEMORY_ALIASES = {
    "lead_memory_index": "index",
    "lead_memory_list": "list",
    "lead_memory_read": "read_doc",
}

_CONTROL_ACTIONS = frozenset({
    "control", "pause", "resume", "stop", "emergency_stop", "resume_writes",
    "takeover", "handback", "control_status",
})


def sync_desktop_bindings_owner(daemon: Any, owner: str) -> int:
    """Keep R45 desktop_bindings.active_writer in sync with R44 control_owner."""
    synced = 0
    try:
        from daemon.desktop_service import DesktopLeadService

        svc = DesktopLeadService(daemon)
        bindings = svc.list_bindings(include_archived=False, limit=100)
        for b in bindings:
            bid = str(b.get("binding_id") or "").strip()
            if not bid:
                continue
            cur_writer = str(b.get("active_writer") or "none")
            ag_id = str(b.get("ag_session_id") or "")
            if owner == "gemini":
                if cur_writer == "local_user":
                    if ag_id.startswith("ag_"):
                        svc.archive_binding(bid)
                    else:
                        svc.release_takeover(bid, user_confirmed=True, note="unified_handback")
                    synced += 1
            elif owner == "local_user":
                if not ag_id.startswith("ag_") and cur_writer != "local_user":
                    svc.takeover_binding(bid, user_confirmed=True, note="unified_takeover")
                    synced += 1
    except Exception:
        pass
    return synced


class LeadApiError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = message or str(code)
        self.details = dict(details)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "error_code": self.code,
            "message": self.message,
            "status_code": self.status_code,
        }
        payload.update(self.details)
        return payload


def get_lead_runtime(daemon: Any) -> tuple[CommandRouter, LeadExecutionBridge]:
    router = getattr(daemon, "_r44_router", None)
    bridge = getattr(daemon, "_r44_bridge", None)
    if router is not None and bridge is not None:
        return router, bridge
    with _RUNTIME_LOCK:
        router = getattr(daemon, "_r44_router", None)
        bridge = getattr(daemon, "_r44_bridge", None)
        if router is not None and bridge is not None:
            return router, bridge
        cached = _RUNTIME_FALLBACK.get(id(daemon))
        if cached is not None:
            return cached

        fact_gate = getattr(daemon, "fact_gate", None)
        if fact_gate is None:
            try:
                from daemon.fact_gate import FactGateService

                fact_gate = FactGateService(daemon)
            except Exception:
                fact_gate = None

        kill_switch = getattr(daemon, "kill_switch", None)
        router = CommandRouter(
            daemon.db,
            daemon.config,
            kill_switch=kill_switch,
            fact_gate=fact_gate,
        )
        advisor_home = getattr(getattr(daemon, "local_auth", None), "home_dir", None)

        def _receipt_secret() -> str:
            from daemon.harness_ledger import load_receipt_secret

            return load_receipt_secret(advisor_home)

        bridge = LeadExecutionBridge(
            daemon.db,
            daemon.config,
            router,
            loop_orchestrator=getattr(daemon, "loop_orchestrator", None),
            kill_switch=kill_switch,
            receipt_secret=_receipt_secret,
        )
        try:
            bridge.reconcile_interrupted()
        except Exception:
            pass

        stored = False
        try:
            setattr(daemon, "_r44_router", router)
            setattr(daemon, "_r44_bridge", bridge)
            stored = (
                getattr(daemon, "_r44_router", None) is router
                and getattr(daemon, "_r44_bridge", None) is bridge
            )
        except Exception:
            stored = False
        if not stored:
            _RUNTIME_FALLBACK[id(daemon)] = (router, bridge)
        return router, bridge


def _parse_json_field(raw: Any) -> Any:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return raw
    return raw


def _command_public(row: Any) -> dict[str, Any]:
    out = dict(row)
    payload_raw = out.pop("payload_json", None)
    result_raw = out.pop("result_json", None)
    out["payload"] = _parse_json_field(payload_raw)
    out["result"] = _parse_json_field(result_raw)
    return out


def _event_public(ev: Any) -> dict[str, Any]:
    out = dict(ev)
    detail_raw = out.pop("detail_json", None)
    out["detail"] = _parse_json_field(detail_raw)
    return out


def _compact_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _fit_receipt(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    out = dict(payload)
    max_bytes = int(limit or 1536)
    while _compact_bytes(out) > max_bytes:
        truncated = False
        for field in ("summary", "verify_summary", "diff_stat", "auth_source"):
            value = out.get(field)
            if isinstance(value, str) and len(value) > 1:
                out[field] = value[: max(1, len(value) // 2)]
                truncated = True
                break
        if not truncated:
            break
    if _compact_bytes(out) > max_bytes:
        for key in ("summary", "diff_stat", "verify_summary"):
            out.pop(key, None)
            if _compact_bytes(out) <= max_bytes:
                break
    return out


def _kill_switch_paused(daemon: Any) -> bool:
    kill_switch = getattr(daemon, "kill_switch", None)
    if kill_switch is None:
        return False
    try:
        return bool(kill_switch.is_paused())
    except Exception:
        return False


def _handle_memory_alias(daemon: Any, body: dict[str, Any], target_action: str) -> dict[str, Any]:
    from daemon.memory_api import MemoryApiError, handle_memory_docs_request

    advisor_session_id = body.get("advisor_session_id")
    if not isinstance(advisor_session_id, str) or not advisor_session_id.strip():
        raise LeadApiError(400, "INVALID_ARGUMENT", "advisor_session_id is required")
    session = daemon.db.get_session(advisor_session_id.strip())
    if session is None:
        raise LeadApiError(404, "SESSION_NOT_FOUND", "advisor session not found")
    session_ws = session.get("workspace_path")
    workspace_path = body.get("workspace_path") or session_ws
    if not isinstance(workspace_path, str) or not workspace_path.strip():
        raise LeadApiError(400, "INVALID_ARGUMENT", "session has no workspace_path")
    mbody = dict(body)
    mbody["action"] = target_action
    mbody["workspace_path"] = workspace_path
    try:
        return handle_memory_docs_request(daemon, mbody)
    except MemoryApiError as exc:
        raise LeadApiError(exc.status_code, exc.code, exc.message, **exc.details) from exc


def handle_lead_request(
    daemon: Any,
    body: Any,
    *,
    local_ui: bool = False,
    command_id: str | None = None,
) -> dict[str, Any]:
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise LeadApiError(400, "INVALID_ARGUMENT", "request body must be a JSON object")

    router, bridge = get_lead_runtime(daemon)

    action = str(body.get("action") or ("dispatch" if not command_id else "get")).strip().lower()

    if action in _MEMORY_ALIASES:
        return _handle_memory_alias(daemon, body, _MEMORY_ALIASES[action])

    action = _ACTION_ALIASES.get(action, action)
    if action == "confirm":
        command_id = command_id or body.get("command_id")

    try:
        if action == "dispatch":
            dispatch_body = dict(body)
            if command_id:
                dispatch_body["command_id"] = command_id
            dispatch_body.pop("source", None)
            dispatch_body.pop("actor", None)
            source = "local_ui" if local_ui else "remote_mcp"
            actor = "local_ui" if local_ui else "gemini"
            view = router.submit_command(dispatch_body, source=source, actor=actor)
            row = daemon.db.get_lead_command(view["command_id"])
            if (
                row is not None
                and row.get("status") == "QUEUED"
                and row.get("command_kind") in ("list_harness_workers", "abort_subagent", "dispatch_subagent")
                and not bridge.is_paused()
            ):
                if row.get("command_kind") in ("list_harness_workers", "abort_subagent"):
                    try:
                        bridge.execute_command(view["command_id"])
                        row = daemon.db.get_lead_command(view["command_id"]) or row
                    except Exception:
                        pass
                else:
                    import threading as _threading

                    def _bg_exec(cid: str = str(view["command_id"])) -> None:
                        try:
                            bridge.execute_command(cid)
                        except Exception:
                            pass

                    _threading.Thread(target=_bg_exec, daemon=True, name=f"r44-hub-{view['command_id'][:8]}").start()
            if local_ui:
                return view
            out = router.build_receipt(row)
            out.update(
                {
                    "ok": True,
                    "permission_tier": row["permission_tier"],
                    "summary": row["summary"] or "",
                    "user_confirmed": bool(row["user_confirmed"]),
                }
            )
            if view.get("deduplicated"):
                out["deduplicated"] = True
            if view.get("paused"):
                out["paused"] = True
                out["notice"] = view.get("notice") or "LEAD_PAUSED"
            elif view.get("notice"):
                out["notice"] = view.get("notice")
            out["error_code"] = row.get("error_code") or view.get("error_code")
            limit = int(getattr(router.config, "r44_receipt_max_bytes", 1536))
            return _fit_receipt(out, limit)

        if action in ("confirm", "reject"):
            if not local_ui:
                raise LeadApiError(403, "LOCAL_UI_REQUIRED", "confirmation must come from local UI")
            cid = command_id or body.get("command_id")
            if action == "confirm":
                if body.get("user_confirmed") is not True:
                    raise LeadApiError(
                        400, "USER_CONFIRMATION_REQUIRED", "local user confirmation required"
                    )
                return router.confirm_command(
                    str(cid or ""), user_confirmed=True, actor="local_ui"
                )
            return router.reject_command(
                str(cid or ""), actor="local_ui", reason=str(body.get("reason") or "")
            )

        if action == "report":
            if not local_ui:
                raise LeadApiError(403, "LOCAL_UI_REQUIRED", "reporting must come from local UI")
            cid = command_id or body.get("command_id")
            raw_report = body.get("report")
            if isinstance(raw_report, dict):
                report = dict(raw_report)
            else:
                report = {
                    k: v for k, v in body.items() if k not in ("action", "command_id")
                }
            return bridge.report_result(str(cid or ""), report, actor="local_worker")

        if action == "pull_next":
            if not local_ui:
                raise LeadApiError(403, "LOCAL_UI_REQUIRED", "pull_next must come from local UI")
            ws = str(body.get("workspace_id") or "")
            row = bridge.pull_next(ws)
            return {"ok": True, "command": _command_public(row) if row else None}

        if action in ("status", "get"):
            cid = command_id or body.get("command_id")
            row = daemon.db.get_lead_command(str(cid or ""))
            if row is None:
                raise LeadApiError(404, "COMMAND_NOT_FOUND", "lead command not found")
            receipt = router.build_receipt(row)
            if not local_ui:
                return {"ok": True, "receipt": receipt}
            events = [
                _event_public(ev)
                for ev in daemon.db.list_lead_command_events(row["command_id"])
            ]
            return {
                "ok": True,
                "command": _command_public(row),
                "events": events,
                "receipt": receipt,
            }

        if action == "list":
            raw_limit = body.get("limit")
            limit = None
            if raw_limit is not None:
                if isinstance(raw_limit, bool):
                    raise ValueError("limit must be an integer")
                limit = int(raw_limit)
            rows = daemon.db.list_lead_commands(
                workspace_id=body.get("workspace_id") or None,
                advisor_session_id=body.get("advisor_session_id") or None,
                status=body.get("status") or None,
                limit=limit,
            )
            return {
                "ok": True,
                "commands": [_command_public(r) for r in rows],
                "control": {
                    "paused": router.is_paused(),
                    "control_owner": router.control_owner(),
                    "paused_writes": _kill_switch_paused(daemon),
                },
            }

        if action == "events":
            cid = command_id or body.get("command_id")
            row = daemon.db.get_lead_command(str(cid or ""))
            if row is None:
                raise LeadApiError(404, "COMMAND_NOT_FOUND", "lead command not found")
            events = [
                _event_public(ev)
                for ev in daemon.db.list_lead_command_events(row["command_id"])
            ]
            return {"ok": True, "events": events}

        if action in _CONTROL_ACTIONS:
            ctrl = (
                action
                if action != "control"
                else str(body.get("control_action") or body.get("op") or "").strip().lower()
            )
            if ctrl == "pause":
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "pause must come from local UI")
                return router.set_paused(True, actor="local_ui")
            if ctrl == "resume":
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "resume must come from local UI")
                return router.set_paused(False, actor="local_ui")
            if ctrl == "takeover":
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "takeover must come from local UI")
                out = router.takeover(
                    actor="local_ui", snapshot_hash=str(body.get("snapshot_hash") or "")
                )
                out["synced_bindings"] = sync_desktop_bindings_owner(daemon, "local_user")
                return out
            if ctrl == "handback":
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "handback must come from local UI")
                snap_hash = str(body.get("snapshot_hash") or "").strip() or "local_ui_handback"
                out = router.handback(snap_hash, actor="local_ui")
                out["synced_bindings"] = sync_desktop_bindings_owner(daemon, "gemini")
                return out
            if ctrl == "resume_writes":
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "resume_writes must come from local UI")
                daemon_pause = getattr(daemon, "set_paused_writes", None)
                kill_switch = getattr(daemon, "kill_switch", None)
                if callable(daemon_pause):
                    daemon_pause(False)
                elif kill_switch is not None and callable(getattr(kill_switch, "set_paused", None)):
                    kill_switch.set_paused(False)
                return {
                    "ok": True,
                    "paused_writes": _kill_switch_paused(daemon),
                    "control_owner": router.control_owner(),
                }
            if ctrl in ("stop", "emergency_stop"):
                if not local_ui:
                    raise LeadApiError(403, "LOCAL_UI_REQUIRED", "stop must come from local UI")
                paused = False
                daemon_pause = getattr(daemon, "set_paused_writes", None)
                kill_switch = getattr(daemon, "kill_switch", None)
                if callable(daemon_pause):
                    daemon_pause(True)
                    paused = True
                elif kill_switch is not None and callable(getattr(kill_switch, "set_paused", None)):
                    kill_switch.set_paused(True)
                    paused = True
                else:
                    paused = router._kill_switch_paused()
                res = bridge.cancel_all("KILL_SWITCH")
                return {
                    "ok": True,
                    "paused_writes": bool(paused) if paused else router._kill_switch_paused(),
                    **res,
                    "control_owner": router.control_owner(),
                }
            if ctrl in ("status", "control_status"):
                return {
                    "ok": True,
                    "paused": router.is_paused(),
                    "control_owner": router.control_owner(),
                    "paused_writes": _kill_switch_paused(daemon),
                }
            raise LeadApiError(400, "INVALID_ACTION", f"unknown lead control action: {ctrl!r}")

        raise LeadApiError(400, "INVALID_ACTION", f"unknown lead action: {action!r}")
    except LeadApiError:
        raise
    except LeadCommandError as exc:
        raise LeadApiError(
            exc.status_code, exc.code, exc.message, **exc.details
        ) from exc
    except BridgeError as exc:
        raise LeadApiError(
            getattr(exc, "status_code", 400),
            exc.code,
            getattr(exc, "message", str(exc)),
            **getattr(exc, "details", {}),
        ) from exc
    except RecordNotFoundError as exc:
        raise LeadApiError(404, "COMMAND_NOT_FOUND", str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise LeadApiError(400, "INVALID_ARGUMENT", str(exc)) from exc


__all__ = ["LeadApiError", "get_lead_runtime", "handle_lead_request"]
