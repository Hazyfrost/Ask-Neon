#!/usr/bin/env python3
"""Antigravity local Stdio MCP bridge.

This process is intentionally thin: it never opens SQLite and never performs
business logic. Every tool call is forwarded over HTTP to the local-only
daemon port (127.0.0.1:28799) using the runtime token from runtime.json.

If the daemon is offline or does not answer within 2 seconds, each tool
returns {"ok": false, "error": "ADVISOR_DAEMON_OFFLINE"} immediately so that
Antigravity is never blocked.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

try:  # mcp 2.x (installed in this environment)
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - compatibility with older mcp
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore


TOOL_TIMEOUT_SECONDS = 2.0
OFFLINE_RESPONSE: dict[str, Any] = {"ok": False, "error": "ADVISOR_DAEMON_OFFLINE"}


def runtime_path() -> Path:
    explicit = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("AG_ADVISOR_HOME")
    if home:
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def read_runtime() -> dict[str, Any] | None:
    """Read runtime.json freshly on each call so daemon restarts are picked up."""
    try:
        raw = runtime_path().read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("local_port")
    token = data.get("local_token")
    host = data.get("host", "127.0.0.1")
    if host != "127.0.0.1":
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    if not isinstance(token, str) or not token:
        return None
    return {"host": host, "port": port, "token": token}


def call_daemon(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    runtime = read_runtime()
    if runtime is None:
        return dict(OFFLINE_RESPONSE)

    url = f"http://127.0.0.1:{runtime['port']}/api/mcp/{endpoint}"
    timeout = httpx.Timeout(TOOL_TIMEOUT_SECONDS, connect=1.0)
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.post(
                url,
                json=payload,
                headers={
                    "Authorization": f"Bearer {runtime['token']}",
                    "Host": f"127.0.0.1:{runtime['port']}",
                },
            )
    except Exception:
        return dict(OFFLINE_RESPONSE)

    try:
        data = response.json()
    except Exception:
        return {
            "ok": False,
            "error": "ADVISOR_DAEMON_ERROR",
            "status": response.status_code,
        }
    if isinstance(data, dict):
        return data
    return {
        "ok": False,
        "error": "ADVISOR_DAEMON_ERROR",
        "status": response.status_code,
    }


def _safe_call(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return call_daemon(endpoint, payload)
    except Exception:
        return dict(OFFLINE_RESPONSE)


def _with_optional(base: dict[str, Any], optional: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in optional.items():
        if value is not None:
            out[key] = value
    return out


server = MCPServer(
    name="antigravity-advisor-stdio-bridge",
    instructions=(
        "Local bridge to the Antigravity Advisor daemon. All tools return JSON. "
        "DAEMON_OFFLINE means the local advisor daemon is not running."
    ),
)


@server.tool(
    name="advisor_push",
    description=(
        "Create a redacted review package for the current workspace snapshot and "
        "enqueue a review task for Gemini. Returns task_id, snapshot_hash, generation "
        "and optional cached_verdict."
    ),
)
def advisor_push(
    workspace_path: str,
    ag_session_id: str,
    execution_id: str,
    event_id: str,
    stage: str,
    intent: str,
    question: str = "",
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    return _safe_call(
        "advisor_push",
        {
            "workspace_path": workspace_path,
            "ag_session_id": ag_session_id,
            "execution_id": execution_id,
            "event_id": event_id,
            "stage": stage,
            "intent": intent,
            "question": question,
            "changed_files": list(changed_files or []),
        },
    )


@server.tool(
    name="advisor_pull",
    description=(
        "Poll for the verdict matching the current generation and execution_id. "
        "Re-checks the workspace snapshot before returning; drift forces STALE."
    ),
)
def advisor_pull(
    workspace_path: str,
    ag_session_id: str,
    execution_id: str,
    task_id: str | None = None,
    checkpoint_mode: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "workspace_path": workspace_path,
        "ag_session_id": ag_session_id,
        "execution_id": execution_id,
    }
    if task_id is not None:
        payload["task_id"] = task_id
    if checkpoint_mode is not None:
        payload["checkpoint_mode"] = checkpoint_mode
    return _safe_call("advisor_pull", payload)


@server.tool(
    name="advisor_shadow_push",
    description=(
        "Queue a side-channel shadow review checkpoint for the current workspace "
        "snapshot. Does not advance session.current_generation or supersede formal "
        "tasks; throttled by snapshot hash/interval and consumed by "
        "advisor_pull(checkpoint_mode='fast')."
    ),
)
def advisor_shadow_push(
    workspace_path: str,
    ag_session_id: str,
    execution_id: str,
    event_id: str,
    stage: str = "shadow:stream",
    intent: str = "",
    question: str = "",
    changed_files: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "workspace_path": workspace_path,
        "ag_session_id": ag_session_id,
        "execution_id": execution_id,
        "event_id": event_id,
        "stage": stage or "shadow:stream",
        "intent": intent or "",
        "question": question or "",
        "changed_files": list(changed_files or []),
        "force": bool(force),
    }
    return _safe_call("advisor_shadow_push", payload)


@server.tool(
    name="advisor_report_error",
    description=(
        "Package a test failure or runtime error (redacted and truncated) into a "
        "review task for Gemini."
    ),
)
def advisor_report_error(
    workspace_path: str,
    ag_session_id: str,
    execution_id: str,
    event_id: str,
    error_type: str,
    error_summary: str,
    logs_excerpt: str,
) -> dict[str, Any]:
    return _safe_call(
        "advisor_report_error",
        {
            "workspace_path": workspace_path,
            "ag_session_id": ag_session_id,
            "execution_id": execution_id,
            "event_id": event_id,
            "error_type": error_type,
            "error_summary": error_summary,
            "logs_excerpt": logs_excerpt,
        },
    )


@server.tool(
    name="advisor_fork_session",
    description=(
        "Link a new Antigravity session to its source session and return the latest "
        "curated (or deterministic local fallback) fork snapshot."
    ),
)
def advisor_fork_session(
    workspace_path: str,
    source_ag_session_id: str,
    target_ag_session_id: str,
    handoff_goal: str = "",
) -> dict[str, Any]:
    return _safe_call(
        "advisor_fork_session",
        {
            "workspace_path": workspace_path,
            "source_ag_session_id": source_ag_session_id,
            "target_ag_session_id": target_ag_session_id,
            "handoff_goal": handoff_goal,
        },
    )


@server.tool(
    name="advisor_memory",
    description=(
        "List or upsert cross-end shared project memory entries (long-term "
        "architecture constraints, rejected approaches, pitfalls)."
    ),
)
def advisor_memory(
    workspace_path: str,
    action: str,
    category: str | None = None,
    title: str | None = None,
    content: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"workspace_path": workspace_path, "action": action}
    if category is not None:
        payload["category"] = category
    if title is not None:
        payload["title"] = title
    if content is not None:
        payload["content"] = content
    return _safe_call("advisor_memory", payload)


@server.tool(
    name="advisor_status",
    description=(
        "Return whether the latest workspace snapshot_hash has a valid user-confirmed "
        "PASS verdict, plus pending task count and generation details."
    ),
)
def advisor_status(
    workspace_path: str,
    ag_session_id: str,
) -> dict[str, Any]:
    return _safe_call(
        "advisor_status",
        {"workspace_path": workspace_path, "ag_session_id": ag_session_id},
    )


@server.tool(
    name="advisor_loop_op",
    description=(
        "Deep collaboration loop op. op='read' supports get_state/get_recon/get_report/"
        "get_events/get_diff_gate/get_shadow_policy/get_handoff/list_snapshots/get_audit_gc/"
        "get_escalation/get_blind_review and other read actions. op='write' supports "
        "save_roadmap/stage_order/propose_accept_phase/approve_and_release/confirm_order/"
        "request_diff_gate/accept_phase/reject_phase/rollback_phase/cancel_phase/set_collab_mode/"
        "start_loop/save_roadmap/approve_roadmap/set_auto_policy/run_gc/snapshot/resume_loop "
        "and other local agent-control actions. Local valve keys (user_confirmed/auto_approved) "
        "are rejected; user-consent actions require conversation_authorized=true plus "
        "authorization_summary (one authorization per phase). Kill Switch blocks writes."
    ),
)
def advisor_loop_op(
    workspace_path: str,
    op: str,
    action: str,
    ag_session_id: str | None = None,
    advisor_session_id: str | None = None,
    loop_run_id: str | None = None,
    phase_id: str | None = None,
    report_id: str | None = None,
    bundle_id: str | None = None,
    shadow_id: str | None = None,
    since_event_id: int = 0,
    max_bytes: int | None = None,
    event_type: str | None = None,
    actor: str | None = None,
    limit: int | None = None,
    plan: dict[str, Any] | None = None,
    order: dict[str, Any] | None = None,
    diff_gate_verdict: str | None = None,
    order_id: str | None = None,
    roadmap_id: str | None = None,
    expected_version: int | str | None = None,
    expected_snapshot_hash: str | None = None,
    conversation_authorized: bool = False,
    authorization_summary: str = "",
    session_id: str | None = None,
    reason: str = "",
    root_goal: str | None = None,
    goal: str | None = None,
    mode: str | None = None,
    collab_mode: str | None = None,
    auto_policy_mode: str | None = None,
    max_retries: int | None = None,
    workspace_strategy: str | None = None,
    idempotency_key: str | None = None,
    trigger_reason: str | None = None,
    snapshot_id: str | None = None,
    resume_session_id: str | None = None,
    blind_review_session_id: str | None = None,
    require_blind: bool | None = None,
    conflict_policy: str | None = None,
    keep_dir: bool | None = None,
    selected_action: str | None = None,
    recovery_action: str | None = None,
    recommended_recovery: str | None = None,
    reset_streak: bool | None = None,
    widen_allowed_files: bool | None = None,
    allowed_files: list[str] | None = None,
    proposed_order_constraints: dict[str, Any] | None = None,
    next_mode_hint: str | None = None,
    note: str | None = None,
    suite_id: str | None = None,
    cmd_id: str | None = None,
    args: list[str] | None = None,
    timeout_s: int | None = None,
    dry_run: bool | None = None,
    global_gc: bool | None = None,
    flaky_acknowledged: bool | None = None,
) -> dict[str, Any]:
    payload = _with_optional(
        {
            "workspace_path": workspace_path,
            "op": op,
            "action": action,
            "conversation_authorized": bool(conversation_authorized),
            "authorization_summary": authorization_summary or "",
        },
        {
            "ag_session_id": ag_session_id,
            "advisor_session_id": advisor_session_id,
            "loop_run_id": loop_run_id,
            "phase_id": phase_id,
            "report_id": report_id,
            "bundle_id": bundle_id,
            "shadow_id": shadow_id,
            "max_bytes": max_bytes,
            "event_type": event_type,
            "actor": actor,
            "limit": limit,
            "plan": plan,
            "order": order,
            "diff_gate_verdict": diff_gate_verdict,
            "order_id": order_id,
            "roadmap_id": roadmap_id,
            "expected_version": expected_version,
            "expected_snapshot_hash": expected_snapshot_hash,
            "session_id": session_id,
            "reason": reason or None,
            "root_goal": root_goal,
            "goal": goal,
            "mode": mode,
            "collab_mode": collab_mode,
            "auto_policy_mode": auto_policy_mode,
            "max_retries": max_retries,
            "workspace_strategy": workspace_strategy,
            "idempotency_key": idempotency_key,
            "trigger_reason": trigger_reason,
            "snapshot_id": snapshot_id,
            "resume_session_id": resume_session_id,
            "blind_review_session_id": blind_review_session_id,
            "require_blind": require_blind,
            "conflict_policy": conflict_policy,
            "keep_dir": keep_dir,
            "selected_action": selected_action,
            "recovery_action": recovery_action,
            "recommended_recovery": recommended_recovery,
            "reset_streak": reset_streak,
            "widen_allowed_files": widen_allowed_files,
            "allowed_files": allowed_files,
            "proposed_order_constraints": proposed_order_constraints,
            "next_mode_hint": next_mode_hint,
            "note": note,
            "suite_id": suite_id,
            "cmd_id": cmd_id,
            "args": args,
            "timeout_s": timeout_s,
            "dry_run": dry_run,
            "global_gc": global_gc,
            "flaky_acknowledged": flaky_acknowledged,
        },
    )
    if since_event_id:
        payload["since_event_id"] = since_event_id
    return _safe_call("advisor_loop_op", payload)


@server.tool(
    name="advisor_control",
    description=(
        "Local agent-control surface for all basic Advisor operations: status/patch/"
        "diagnostics, sessions/inbox/queue/session_state/messages/pending_actions/switch_session/"
        "send_prompt/stop_generation/cancel_queued/review_now/deep_review/ag_forward/message_action/"
        "fork_sync/seal_reset/gemini model+thinking/UI state/open_console/cloud session list+snapshot/"
        "switch cloud session/upload_attachment, data grants, kill switch, hooks, permissions, tunnel, "
        "workspaces, handoffs, audit logs, remote PIN/tokens, login/browser window, and full loop "
        "read/write actions. Put action-specific arguments in params or common ids at top level. "
        "Local valve keys user_confirmed/auto_approved are rejected (403 REMOTE_MUTATION_FORBIDDEN). "
        "Mutating actions requiring consent need conversation_authorized=true plus a brief "
        "authorization_summary from the normal conversation."
    ),
)
def advisor_control(
    action: str,
    category: str = "auto",
    params: dict[str, Any] | None = None,
    workspace_path: str | None = None,
    advisor_session_id: str | None = None,
    ag_session_id: str | None = None,
    loop_run_id: str | None = None,
    phase_id: str | None = None,
    order_id: str | None = None,
    roadmap_id: str | None = None,
    expected_version: int | str | None = None,
    expected_snapshot_hash: str | None = None,
    session_id: str | None = None,
    conversation_authorized: bool = False,
    authorization_summary: str = "",
) -> dict[str, Any]:
    payload = _with_optional(
        {
            "action": action,
            "category": category or "auto",
            "conversation_authorized": bool(conversation_authorized),
            "authorization_summary": authorization_summary or "",
        },
        {
            "workspace_path": workspace_path,
            "advisor_session_id": advisor_session_id,
            "ag_session_id": ag_session_id,
            "loop_run_id": loop_run_id,
            "phase_id": phase_id,
            "order_id": order_id,
            "roadmap_id": roadmap_id,
            "expected_version": expected_version,
            "expected_snapshot_hash": expected_snapshot_hash,
            "session_id": session_id,
        },
    )
    if params is not None:
        if not isinstance(params, dict):
            return {
                "ok": False,
                "error": "INVALID_REQUEST",
                "message": "params must be a JSON object",
            }
        payload["params"] = dict(params)
    return _safe_call("advisor_control", payload)


if __name__ == "__main__":
    server.run("stdio")
