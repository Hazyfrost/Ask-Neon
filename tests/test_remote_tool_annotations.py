"""Regression tests for remote MCP tool annotations (tools/list wire format).

Gemini clients treat unannotated MCP tools as potentially destructive and prompt
for confirmation on every call.  Every one of the eight remote tools must expose
explicit camelCase MCP ``annotations`` in the ``tools/list`` JSON-RPC response.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import sys
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.main import AdvisorDaemon, create_remote_app  # noqa: E402
from daemon.remote_auth import compute_pkce_challenge  # noqa: E402
from daemon.remote_mcp import REMOTE_TOOL_NAMES  # noqa: E402
from daemon.tunnel_manager import TunnelManager  # noqa: E402

REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/test"

EXPECTED_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "get_review_inbox": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "read_workspace_file": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "write_planning_doc": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "list_planning_docs": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "get_review_package": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "submit_verdict": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "session_fork_snapshot": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "project_memory_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "memory_read_op": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "memory_write_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "lead_command_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "request_more_data": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "get_data_request_status": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "loop_read_op": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "loop_write_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "get_project_context": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "search_workspace": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "propose_ag_directive": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "get_boss_facts": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "offload_file_analysis": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "workspace_read_op": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "workspace_edit_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "project_session_op": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "ag_channel_op": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "read_report_or_image": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


@contextlib.contextmanager
def open_remote_daemon(tmp_path: Path) -> Iterator[AdvisorDaemon]:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    home = (tmp_path / "home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    config = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(workspace)],
            "db_path": str((tmp_path / "advisor.sqlite3").resolve()),
            "local_port": 28791,
            "remote_port": 28801,
            "tunnel_provider": "tailscale",
            "paused_writes": False,
        }
    )
    tunnel_manager: Any = TunnelManager(
        local_port=config.local_port,
        remote_port=config.remote_port,
        which=lambda _name: None,
    )
    daemon = AdvisorDaemon(
        config,
        home_dir=str(home),
        tunnel_manager=tunnel_manager,
    )
    try:
        yield daemon
    finally:
        daemon.db.close()


def obtain_access_token(daemon: AdvisorDaemon, client: TestClient) -> str:
    registered = client.post(
        "/oauth/register",
        json={
            "client_name": "Tool Annotations Test",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]

    verifier = secrets.token_urlsafe(48)
    challenge = compute_pkce_challenge(verifier)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp",
        "state": "annotations-state",
    }
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    authorized = client.post(
        "/oauth/authorize",
        data={**params, "pin": daemon.remote_auth.get_pin()},
        follow_redirects=False,
    )
    assert authorized.status_code == 303, authorized.text
    code = parse_qs(urlsplit(authorized.headers["location"]).query)["code"][0]

    token_response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    )
    assert token_response.status_code == 200, token_response.text
    return token_response.json()["access_token"]


def parse_mcp_json_rpc(response: Any, expected_id: Any) -> dict[str, Any]:
    content_type = (response.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        return response.json()
    # Fallback for SSE-framed Streamable HTTP responses.
    for line in response.text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            if payload:
                parsed = json.loads(payload)
                if isinstance(parsed, dict) and parsed.get("id") == expected_id:
                    return parsed
    raise AssertionError(f"unexpected MCP response: {response.text[:500]}")


def initialize_mcp_session(client: TestClient, access_token: str) -> str:
    response = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-annotations", "version": "1.0"},
            },
        },
    )
    assert response.status_code == 200, response.text
    payload = parse_mcp_json_rpc(response, expected_id=1)
    assert "error" not in payload, payload
    session_id = response.headers.get("mcp-session-id")
    assert session_id, f"initialize did not return mcp-session-id: {response.headers}"
    initialized = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
            "Mcp-Session-Id": session_id,
        },
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert initialized.status_code in (200, 202, 204), initialized.text
    return session_id


def test_remote_tools_list_exposes_explicit_annotations(tmp_path: Path) -> None:
    assert set(REMOTE_TOOL_NAMES) == set(EXPECTED_ANNOTATIONS)

    with open_remote_daemon(tmp_path) as daemon:
        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28801") as client:
            access_token = obtain_access_token(daemon, client)
            session_id = initialize_mcp_session(client, access_token)

            response = client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-03-26",
                    "Mcp-Session-Id": session_id,
                },
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert response.status_code == 200, response.text
            payload = parse_mcp_json_rpc(response, expected_id=2)
            assert "error" not in payload, payload
            tools = payload["result"]["tools"]
            assert isinstance(tools, list)
            assert len(tools) == len(EXPECTED_ANNOTATIONS)

            by_name = {tool["name"]: tool for tool in tools}
            assert set(by_name) == set(EXPECTED_ANNOTATIONS)
            for name, expected in EXPECTED_ANNOTATIONS.items():
                annotations = by_name[name].get("annotations")
                assert isinstance(annotations, dict), f"{name} missing annotations: {by_name[name]}"
                for key, value in expected.items():
                    assert key in annotations, f"{name} annotations missing camelCase key {key}: {annotations}"
                    assert annotations[key] is value, (
                        f"{name} annotations[{key}] expected {value!r}, got {annotations[key]!r}"
                    )
                # Snake-case internal fields must never leak once by_alias serialization applies.
                assert not any("_" in key for key in annotations), annotations

            # Verify the raw JSON-RPC wire text itself carries camelCase fields.
            raw_text = response.text
            for camel_key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                assert camel_key in raw_text


def test_request_more_data_is_kill_switch_blocked_write() -> None:
    from daemon.remote_mcp import _blocked_write_in_message

    blocked = _blocked_write_in_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "request_more_data", "arguments": {"reason": "need file"}},
        }
    )
    assert blocked is not None and blocked["name"] == "request_more_data"
    allowed = _blocked_write_in_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "get_data_request_status", "arguments": {"request_id": "dr_x"}},
        }
    )
    assert allowed is None


def test_remote_mcp_lean_profile_exposes_only_high_level_tools(tmp_path: Path) -> None:
    from daemon.remote_mcp import LEAN_REMOTE_MCP_TOOLS

    with open_remote_daemon(tmp_path) as daemon:
        daemon.config = daemon.config.model_copy(update={"remote_mcp_profile": "lean"})
        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28801") as client:
            access_token = obtain_access_token(daemon, client)
            session_id = initialize_mcp_session(client, access_token)

            response = client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-03-26",
                    "Mcp-Session-Id": session_id,
                },
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            assert response.status_code == 200, response.text
            payload = parse_mcp_json_rpc(response, expected_id=3)
            tools = payload["result"]["tools"]
            names = {tool["name"] for tool in tools}
            assert names == set(LEAN_REMOTE_MCP_TOOLS)
            for forbidden in (
                "read_workspace_file",
                "search_workspace",
                "workspace_read_op",
                "workspace_edit_op",
                "lead_command_op",
                "loop_read_op",
                "loop_write_op",
            ):
                assert forbidden not in names
            assert "read_report_or_image" in names


def test_read_report_or_image_allows_small_docs_and_images_blocks_large_and_code(tmp_path: Path) -> None:
    import base64

    with open_remote_daemon(tmp_path) as daemon:
        daemon.config = daemon.config.model_copy(
            update={
                "remote_mcp_profile": "lean",
                "lean_max_doc_bytes": 2048,
                "lean_max_image_bytes": 16384,
            }
        )
        ws = Path(daemon.config.allowed_workspaces[0])
        (ws / "report.md").write_text("# Summary\nAll checks passed.\n", encoding="utf-8")
        (ws / "big_report.md").write_text("x" * 4096, encoding="utf-8")
        (ws / "app.py").write_text("print('secret code')\n", encoding="utf-8")
        (ws / "config.json").write_text('{"secret": "abc"}', encoding="utf-8")
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
            b"\x00\x01\x01\x00\x05\x18\xd4n\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        (ws / "shot.png").write_bytes(png_bytes)
        (ws / "huge.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20000)

        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28801") as client:
            access_token = obtain_access_token(daemon, client)
            session_id = initialize_mcp_session(client, access_token)
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-03-26",
                "Mcp-Session-Id": session_id,
            }

            def _call(req_id: int, rel_path: str) -> dict:
                r = client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {
                            "name": "read_report_or_image",
                            "arguments": {"workspace_path": str(ws), "relative_path": rel_path},
                        },
                    },
                )
                assert r.status_code == 200, r.text
                return parse_mcp_json_rpc(r, expected_id=req_id)["result"]

            # 1. Small markdown report -> allowed
            res_doc = _call(10, "report.md")
            doc_json = json.loads(res_doc["content"][0]["text"])
            assert doc_json["ok"] is True and doc_json["kind"] == "document"
            assert "All checks passed." in doc_json["content"]

            # 2. Small PNG image -> allowed, returns ImageContent
            res_img = _call(11, "shot.png")
            assert any(c.get("type") == "image" and c.get("mimeType") == "image/png" for c in res_img["content"]), res_img
            img_block = next(c for c in res_img["content"] if c.get("type") == "image")
            assert base64.b64decode(img_block["data"]) == png_bytes

            # 3. Large doc -> blocked 413 FILE_TOO_LARGE
            res_big_doc = json.loads(_call(12, "big_report.md")["content"][0]["text"])
            assert res_big_doc["ok"] is False and res_big_doc["error_code"] == "FILE_TOO_LARGE"

            # 4. Large image -> blocked 413 FILE_TOO_LARGE
            res_big_img = json.loads(_call(13, "huge.png")["content"][0]["text"])
            assert res_big_img["ok"] is False and res_big_img["error_code"] == "FILE_TOO_LARGE"

            # 5. Source code (.py) -> blocked 403 FILE_TYPE_FORBIDDEN
            res_code = json.loads(_call(14, "app.py")["content"][0]["text"])
            assert res_code["ok"] is False and res_code["error_code"] == "FILE_TYPE_FORBIDDEN"

            # 6. Sensitive config.json -> blocked 403 SENSITIVE_FILE
            res_sec = json.loads(_call(15, "config.json")["content"][0]["text"])
            assert res_sec["ok"] is False and res_sec["error_code"] == "SENSITIVE_FILE"
