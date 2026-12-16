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
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "workspace_path": workspace_path,
        "ag_session_id": ag_session_id,
        "execution_id": execution_id,
    }
    if task_id is not None:
        payload["task_id"] = task_id
    return _safe_call("advisor_pull", payload)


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


if __name__ == "__main__":
    server.run("stdio")
