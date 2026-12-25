"""Tests for controlled planning-doc tools (write_planning_doc / list_planning_docs).

Covers path confinement, optimistic locking, size/UTF-8 limits, symlink rejection,
global Kill Switch enforcement, process_logs auditing, reuse of read_workspace_file,
and the MCP tools/list wire schema/annotations.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.main import AdvisorDaemon, create_remote_app  # noqa: E402
from daemon.remote_auth import compute_pkce_challenge  # noqa: E402
from daemon.remote_mcp import (  # noqa: E402
    MAX_PLANNING_DOC_BYTES,
    REMOTE_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    RemoteToolService,
    _blocked_write_in_message,
)
from daemon.tunnel_manager import TunnelManager  # noqa: E402

REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/test"
REMOTE_PORT = 28801


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def open_remote_daemon(tmp_path: Path) -> Iterator[tuple[AdvisorDaemon, Path, str]]:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    home = (tmp_path / "home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    config = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(workspace)],
            "db_path": str((tmp_path / "advisor.sqlite3").resolve()),
            "local_port": 28791,
            "remote_port": REMOTE_PORT,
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
        yield daemon, workspace, compute_workspace_id(workspace)
    finally:
        daemon.db.close()


def obtain_access_token(daemon: AdvisorDaemon, client: TestClient) -> str:
    registered = client.post(
        "/oauth/register",
        json={
            "client_name": "Planning Docs Test",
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
        "state": "planning-state",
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
    for line in response.text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            if payload:
                parsed = json.loads(payload)
                if isinstance(parsed, dict) and parsed.get("id") == expected_id:
                    return parsed
    raise AssertionError(f"unexpected MCP response: {response.text[:500]}")


def initialize_mcp_session(client: TestClient, access_token: str) -> str:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-planning-docs", "version": "1.0"},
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
        headers={**headers, "Mcp-Session-Id": session_id},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert initialized.status_code in (200, 202, 204), initialized.text
    return session_id


def mcp_headers(access_token: str, session_id: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return headers


def call_remote_tool(
    client: TestClient,
    access_token: str,
    session_id: str,
    name: str,
    arguments: dict[str, Any],
    *,
    request_id: int = 20,
) -> dict[str, Any]:
    response = client.post(
        "/mcp",
        headers=mcp_headers(access_token, session_id),
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    payload = parse_mcp_json_rpc(response, expected_id=request_id)
    assert "error" not in payload, payload
    result = payload["result"]
    assert not result.get("isError"), result
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for item in result.get("content", []):
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            try:
                parsed = json.loads(item["text"])
            except Exception:
                continue
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"unable to parse tool result: {result}")


def test_write_planning_doc_create_update_and_audit(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        content_v1 = "# Roadmap\n\n- phase 1\n"
        created = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/roadmap.md",
            content=content_v1,
        )
        assert created["ok"] is True, created
        assert created["created"] is True
        assert created["rel_path"] == "docs/planning/roadmap.md"
        assert created["before_sha256"] == ""
        assert created["sha256"] == _sha256_text(content_v1)
        assert created["bytes"] == len(content_v1.encode("utf-8"))
        target = workspace / "docs" / "planning" / "roadmap.md"
        assert target.read_text(encoding="utf-8") == content_v1

        # Nested phase plan creates only docs/planning/... subdirectories.
        nested = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/phases/phase-1.md",
            content="# Phase 1\n",
        )
        assert nested["ok"] is True, nested
        assert (workspace / "docs" / "planning" / "phases" / "phase-1.md").is_file()

        # process_logs audit stores before/after sha256 and path, never full content.
        logs = daemon.db.list_logs(workspace_id=wid, log_type="remote_call", limit=20)
        audit_rows = [row for row in logs if row["title"] == "write_planning_doc"]
        assert audit_rows
        details = [json.loads(row["detail_json"]) for row in audit_rows]
        create_detail = next(d for d in details if d["rel_path"] == "docs/planning/roadmap.md" and d["created"] is True)
        assert create_detail["before_sha256"] == ""
        assert create_detail["after_sha256"] == _sha256_text(content_v1)
        assert create_detail["bytes"] == len(content_v1.encode("utf-8"))
        assert all("Roadmap" not in row["detail_json"] for row in audit_rows)

        content_v2 = "# Roadmap v2\n\n- phase 1\n- phase 2\n"
        updated = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/roadmap.md",
            content=content_v2,
            expected_sha256=created["sha256"],
        )
        assert updated["ok"] is True, updated
        assert updated["created"] is False
        assert updated["before_sha256"] == _sha256_text(content_v1)
        assert updated["sha256"] == _sha256_text(content_v2)
        assert target.read_text(encoding="utf-8") == content_v2
        assert not any(p.name.endswith(".tmp") for p in target.parent.iterdir())


def test_write_planning_doc_optimistic_lock_conflict(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        target = workspace / "docs" / "planning" / "strategy.md"
        initial = "# Strategy v1\n"
        first = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/strategy.md",
            content=initial,
        )
        assert first["ok"] is True

        conflict = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/strategy.md",
            content="# Overwritten\n",
            expected_sha256="0" * 64,
        )
        assert conflict["ok"] is False
        assert conflict["error"] == "CONFLICT"
        assert conflict["current_sha256"] == _sha256_text(initial)
        assert target.read_text(encoding="utf-8") == initial

        # Manual edit changes disk hash; stale expected_sha256 is rejected with current hash.
        manual = "# Manually edited\n"
        target.write_text(manual, encoding="utf-8", newline="")
        stale = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/strategy.md",
            content="# Forced\n",
            expected_sha256=first["sha256"],
        )
        assert stale["ok"] is False
        assert stale["error"] == "CONFLICT"
        assert stale["current_sha256"] == _sha256_text(manual)
        assert target.read_text(encoding="utf-8") == manual

        # Matching current hash succeeds.
        fresh = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/strategy.md",
            content="# Accepted\n",
            expected_sha256=stale["current_sha256"],
        )
        assert fresh["ok"] is True
        assert fresh["before_sha256"] == _sha256_text(manual)
        assert target.read_text(encoding="utf-8") == "# Accepted\n"

        # expected_sha256 on a missing file also conflicts with current_sha256="".
        missing = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/new-doc.md",
            content="# New\n",
            expected_sha256="a" * 64,
        )
        assert missing["ok"] is False
        assert missing["error"] == "CONFLICT"
        assert missing["current_sha256"] == ""


@pytest.mark.parametrize(
    "rel_path",
    [
        "../escape.md",
        "docs/planning/../../escape.md",
        "docs/planning/sub/../../../escape.md",
        "docs/planning/notes.txt",
        "docs/other/plan.md",
        "roadmap.md",
        "docs/planning",
        "docs/planning/",
        "docs/planning/.md",
        "docs/planning/foo.md/",
    ],
)
def test_write_planning_doc_path_constraints(tmp_path: Path, rel_path: str) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        result = svc.write_planning_doc(
            workspace_id=wid,
            rel_path=rel_path,
            content="# should not write\n",
        )
        assert result["ok"] is False, result
        assert result["error"] in ("INVALID_PATH", "PATH_ESCAPE")
        assert not (workspace.parent / "escape.md").exists()
        assert not (workspace / "escape.md").exists()
        assert not (workspace / "docs" / "planning" / "notes.txt").exists()


def test_write_planning_doc_rejects_absolute_paths(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        absolute = workspace / "docs" / "planning" / "abs.md"
        for rel_path in (str(absolute), "C:/Windows/win.ini", "\\\\server\\share\\plan.md"):
            result = svc.write_planning_doc(
                workspace_id=wid,
                rel_path=rel_path,
                content="# abs\n",
            )
            assert result["ok"] is False, result
            assert result["error"] in ("INVALID_PATH", "PATH_ESCAPE")
        assert not absolute.exists()


def test_write_planning_doc_rejects_symlinks(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        planning = workspace / "docs" / "planning"
        planning.mkdir(parents=True, exist_ok=True)

        outside_file = tmp_path / "outside.md"
        outside_file.write_text("outside-secret", encoding="utf-8")
        file_link = planning / "link.md"
        try:
            os.symlink(str(outside_file), str(file_link))
        except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform privilege
            pytest.skip(f"symlink creation unavailable: {exc}")

        linked_file_res = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/link.md",
            content="evil\n",
        )
        assert linked_file_res["ok"] is False
        assert linked_file_res["error"] in ("SYMLINK_REJECTED", "SYMLINK_ESCAPE", "PATH_ESCAPE")
        assert outside_file.read_text(encoding="utf-8") == "outside-secret"

        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        dir_link = planning / "linked_dir"
        try:
            os.symlink(str(outside_dir), str(dir_link), target_is_directory=True)
        except (OSError, NotImplementedError) as exc:  # pragma: no cover
            pytest.skip(f"directory symlink creation unavailable: {exc}")

        linked_dir_res = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/linked_dir/new.md",
            content="evil\n",
        )
        assert linked_dir_res["ok"] is False
        assert linked_dir_res["error"] in ("SYMLINK_REJECTED", "SYMLINK_ESCAPE", "PATH_ESCAPE")
        assert not (outside_dir / "new.md").exists()


def test_write_planning_doc_size_and_encoding_limits(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        too_big = "a" * (MAX_PLANNING_DOC_BYTES + 1)
        result = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/too-big.md",
            content=too_big,
        )
        assert result["ok"] is False
        assert result["error"] == "PLANNING_DOC_TOO_LARGE"
        assert not (workspace / "docs" / "planning" / "too-big.md").exists()

        max_ok = "a" * MAX_PLANNING_DOC_BYTES
        exact = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/exact-64kb.md",
            content=max_ok,
        )
        assert exact["ok"] is True, exact
        assert exact["bytes"] == MAX_PLANNING_DOC_BYTES

        surrogate = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/surrogate.md",
            content="bad-\ud800-text",
        )
        assert surrogate["ok"] is False
        assert surrogate["error"] == "INVALID_CONTENT_ENCODING"
        assert not (workspace / "docs" / "planning" / "surrogate.md").exists()

        nul = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/nul.md",
            content="bad\x00text",
        )
        assert nul["ok"] is False
        assert nul["error"] == "INVALID_CONTENT"
        assert not (workspace / "docs" / "planning" / "nul.md").exists()


def test_write_planning_doc_kill_switch_and_unknown_workspace(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        daemon.kill_switch.set_paused(True)
        try:
            paused = svc.write_planning_doc(
                workspace_id=wid,
                rel_path="docs/planning/paused.md",
                content="# paused\n",
            )
        finally:
            daemon.kill_switch.set_paused(False)
        assert paused["ok"] is False
        assert paused["error"] == "WRITE_PAUSED"
        assert not (workspace / "docs" / "planning" / "paused.md").exists()

        blocked = _blocked_write_in_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "write_planning_doc",
                    "arguments": {
                        "workspace_id": wid,
                        "rel_path": "docs/planning/paused.md",
                        "content": "# paused\n",
                    },
                },
            }
        )
        assert blocked is not None and blocked["name"] == "write_planning_doc"
        read_allowed = _blocked_write_in_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "list_planning_docs", "arguments": {"workspace_id": wid}},
            }
        )
        assert read_allowed is None

        unknown = svc.write_planning_doc(
            workspace_id="not-a-real-workspace-id",
            rel_path="docs/planning/x.md",
            content="# x\n",
        )
        assert unknown["ok"] is False
        assert unknown["error"] == "WORKSPACE_NOT_ALLOWED"


def test_list_planning_docs_empty_and_metadata(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        empty = svc.list_planning_docs(workspace_id=wid)
        assert empty["ok"] is True
        assert empty["count"] == 0
        assert empty["files"] == []

        doc_a = "# A\n"
        doc_b = "# B\n\n- item\n"
        written_a = svc.write_planning_doc(
            workspace_id=wid, rel_path="docs/planning/a-roadmap.md", content=doc_a
        )
        written_b = svc.write_planning_doc(
            workspace_id=wid, rel_path="docs/planning/sub/b-phase.md", content=doc_b
        )
        assert written_a["ok"] and written_b["ok"]
        # Non-markdown and manual files are ignored.
        (workspace / "docs" / "planning" / "notes.txt").write_text("ignore me", encoding="utf-8")

        listed = svc.list_planning_docs(workspace_id=wid)
        assert listed["ok"] is True
        assert listed["count"] == 2
        by_path = {item["rel_path"]: item for item in listed["files"]}
        assert sorted(by_path) == ["docs/planning/a-roadmap.md", "docs/planning/sub/b-phase.md"]
        assert by_path["docs/planning/a-roadmap.md"]["size_bytes"] == len(doc_a.encode("utf-8"))
        assert by_path["docs/planning/a-roadmap.md"]["sha256"] == _sha256_text(doc_a)
        assert by_path["docs/planning/sub/b-phase.md"]["sha256"] == _sha256_text(doc_b)
        for item in listed["files"]:
            assert set(item) == {"rel_path", "size_bytes", "updated_at", "sha256"}
            datetime.fromisoformat(item["updated_at"])
            assert "content" not in item

        # Empty/missing-dir and populated listing calls are audited without content.
        logs = daemon.db.list_logs(workspace_id=wid, log_type="remote_call", limit=50)
        list_rows = [row for row in logs if row["title"] == "list_planning_docs"]
        assert list_rows
        details = [json.loads(row["detail_json"]) for row in list_rows]
        assert any(
            detail.get("count") == 0
            and detail.get("reason") == "missing_dir"
            and detail.get("dir") == "docs/planning"
            for detail in details
        )
        assert any(
            detail.get("count") == 2
            and detail.get("dir") == "docs/planning"
            and "reason" not in detail
            for detail in details
        )
        assert all("content" not in detail and "files" not in detail for detail in details)
        assert all("# A" not in row["detail_json"] and "# B" not in row["detail_json"] for row in list_rows)


def test_list_planning_docs_rejections_are_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        calls: list[tuple[Any, ...]] = []
        original_log = daemon.log

        def capture_log(*args: Any, **kwargs: Any) -> Any:
            calls.append(args)
            return original_log(*args, **kwargs)

        monkeypatch.setattr(daemon, "log", capture_log)
        rejected = svc.list_planning_docs(workspace_id="not-a-real-workspace-id")
        assert rejected["ok"] is False
        assert rejected["error"] == "WORKSPACE_NOT_ALLOWED"
        rejection_calls = [
            args
            for args in calls
            if len(args) >= 4 and args[2] == "list_planning_docs rejected"
        ]
        assert rejection_calls
        detail = rejection_calls[0][3]
        assert detail["error_code"] == "WORKSPACE_NOT_ALLOWED"
        assert detail["workspace_id"] == "not-a-real-workspace-id"


def test_read_workspace_file_reuses_planning_doc_reader(tmp_path: Path) -> None:
    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        svc = RemoteToolService(daemon)
        content = "# Roadmap\n\n- Step A\n- Step B\n"
        written = svc.write_planning_doc(
            workspace_id=wid,
            rel_path="docs/planning/roadmap.md",
            content=content,
        )
        assert written["ok"] is True
        read = svc.read_workspace_file(
            workspace_path=str(workspace),
            relative_path="docs/planning/roadmap.md",
            start_line=1,
            end_line=10,
        )
        assert read["ok"] is True, read
        assert read["relative_path"] == "docs/planning/roadmap.md"
        assert "<untrusted_data" in json.dumps(read)
        assert "Step A" in json.dumps(read)
        evidence_buffer = getattr(daemon, "_remote_tool_evidence", None)
        assert evidence_buffer is not None
        assert "Step A" in evidence_buffer.recent_text(wid)


def test_tools_list_annotations_and_flat_schema(tmp_path: Path) -> None:
    assert "write_planning_doc" in REMOTE_TOOL_NAMES
    assert "list_planning_docs" in REMOTE_TOOL_NAMES
    assert "write_planning_doc" in WRITE_TOOL_NAMES
    assert "list_planning_docs" not in WRITE_TOOL_NAMES

    with open_remote_daemon(tmp_path) as (daemon, workspace, wid):
        app = create_remote_app(daemon)
        with TestClient(app, base_url=f"http://127.0.0.1:{REMOTE_PORT}") as client:
            access_token = obtain_access_token(daemon, client)
            session_id = initialize_mcp_session(client, access_token)

            response = client.post(
                "/mcp",
                headers=mcp_headers(access_token, session_id),
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert response.status_code == 200, response.text
            payload = parse_mcp_json_rpc(response, expected_id=2)
            assert "error" not in payload, payload
            tools = payload["result"]["tools"]
            assert len(tools) == len(REMOTE_TOOL_NAMES) == 23
            by_name = {tool["name"]: tool for tool in tools}
            assert set(by_name) == set(REMOTE_TOOL_NAMES)

            expected_write_annotations = {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            }
            expected_list_annotations = {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            }
            assert by_name["write_planning_doc"]["annotations"] == expected_write_annotations
            assert by_name["list_planning_docs"]["annotations"] == expected_list_annotations
            for name in ("write_planning_doc", "list_planning_docs"):
                annotations = by_name[name]["annotations"]
                assert not any("_" in key for key in annotations), annotations

            write_schema = by_name["write_planning_doc"].get(
                "inputSchema"
            ) or by_name["write_planning_doc"].get("input_schema")
            assert isinstance(write_schema, dict)
            assert write_schema.get("type") == "object"
            write_props = write_schema["properties"]
            assert set(write_props) == {
                "workspace_id",
                "rel_path",
                "content",
                "expected_sha256",
            }
            assert set(write_schema.get("required", [])) == {"workspace_id", "rel_path", "content"}
            for prop_name, prop in write_props.items():
                assert prop.get("type") == "string", prop_name
                assert "anyOf" not in prop and "$ref" not in prop, prop
            assert write_props["expected_sha256"].get("default") == ""
            write_schema_text = json.dumps(write_schema)
            assert "anyOf" not in write_schema_text
            assert "$ref" not in write_schema_text

            list_schema = by_name["list_planning_docs"].get(
                "inputSchema"
            ) or by_name["list_planning_docs"].get("input_schema")
            assert isinstance(list_schema, dict)
            assert list_schema.get("type") == "object"
            list_props = list_schema["properties"]
            assert set(list_props) == {"workspace_id"}
            assert list_props["workspace_id"].get("type") == "string"
            assert "anyOf" not in json.dumps(list_schema)
            assert "$ref" not in json.dumps(list_schema)

            raw_text = response.text
            for camel_key in (
                "readOnlyHint",
                "destructiveHint",
                "idempotentHint",
                "openWorldHint",
            ):
                assert camel_key in raw_text

            # End-to-end tools/call via HTTP keeps the pause switch and atomic behavior.
            created = call_remote_tool(
                client,
                access_token,
                session_id,
                "write_planning_doc",
                {
                    "workspace_id": wid,
                    "rel_path": "docs/planning/from-gemini.md",
                    "content": "# From Gemini PWA\n",
                },
            )
            assert created["ok"] is True
            listed = call_remote_tool(
                client,
                access_token,
                session_id,
                "list_planning_docs",
                {"workspace_id": wid},
                request_id=21,
            )
            assert listed["ok"] is True
            assert listed["count"] == 1

            daemon.kill_switch.set_paused(True)
            try:
                paused_response = client.post(
                    "/mcp",
                    headers=mcp_headers(access_token, session_id),
                    json={
                        "jsonrpc": "2.0",
                        "id": 22,
                        "method": "tools/call",
                        "params": {
                            "name": "write_planning_doc",
                            "arguments": {
                                "workspace_id": wid,
                                "rel_path": "docs/planning/paused-http.md",
                                "content": "# paused\n",
                            },
                        },
                    },
                )
            finally:
                daemon.kill_switch.set_paused(False)
            assert paused_response.status_code == 403, paused_response.text
            assert "WRITE_PAUSED" in paused_response.text
            assert not (workspace / "docs" / "planning" / "paused-http.md").exists()
