"""Tests for R39 persistent project context, workspace search and fact-correction gate.

Covers zero-popup read-only context/search tools, manifest/review-package injection,
redaction, budget truncation preserving redline sections, and the hard fact-correction
block/clear workflow.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.main import (  # noqa: E402
    AdvisorDaemon,
    AgentControlBody,
    ApiError,
    FactGateBody,
    PushBody,
    create_remote_app,
)
from daemon.project_context import (  # noqa: E402
    DEFAULT_CONTEXT_MAX_CHARS,
    ProjectContextError,
    build_context_doc_payload,
    load_file_index,
    normalize_file_manifest,
    parse_file_index_markdown,
    search_workspace_impl,
)
from daemon.remote_auth import compute_pkce_challenge  # noqa: E402
from daemon.remote_mcp import (  # noqa: E402
    READ_ONLY_TOOL_ANNOTATIONS,
    REMOTE_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    RemoteToolService,
)
from daemon.tunnel_manager import TunnelManager  # noqa: E402

REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/test"
REMOTE_PORT = 28801


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@contextlib.contextmanager
def open_daemon(tmp_path: Path) -> Iterator[tuple[AdvisorDaemon, Path, str]]:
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
    daemon = AdvisorDaemon(config, home_dir=str(home), tunnel_manager=tunnel_manager)
    try:
        yield daemon, workspace, compute_workspace_id(workspace)
    finally:
        daemon.db.close()


def _init_git_repo(repo: Path) -> None:
    _git_run(repo, "init")
    _git_run(repo, "config", "user.email", "test@example.com")
    _git_run(repo, "config", "user.name", "Test User")
    _git_run(repo, "config", "core.autocrlf", "false")


# ---------------------------------------------------------------------------
# Remote MCP auth helpers (copied compactly from planning docs test style)
# ---------------------------------------------------------------------------
def obtain_access_token(daemon: AdvisorDaemon, client: TestClient) -> str:
    registered = client.post(
        "/oauth/register",
        json={
            "client_name": "Reality Check Test",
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
        "state": "reality-state",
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
                "clientInfo": {"name": "pytest-reality-check", "version": "1.0"},
            },
        },
    )
    assert response.status_code == 200, response.text
    payload = parse_mcp_json_rpc(response, expected_id=1)
    assert "error" not in payload, payload
    session_id = response.headers.get("mcp-session-id")
    assert session_id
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


# ---------------------------------------------------------------------------
# get_project_context
# ---------------------------------------------------------------------------
def test_get_project_context_reads_three_docs_and_tolerates_missing(tmp_path: Path) -> None:
    with open_daemon(tmp_path) as (daemon, workspace, wid):
        brief = "# Brief\n\n## 硬性红线\n- 永远不要开放源码写入\n"
        phase = "# Phase\n\n当前阶段：R39 现实核查。\n"
        index = (
            "# File Index\n\n"
            "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
            "|---|---|---|---|\n"
            "| src/contextUsagePreload.ts | 预加载上下文用量 | contextUsagePreload | context |\n"
        )
        _write(workspace / "docs/planning/00_PROJECT_BRIEF.md", brief)
        _write(workspace / "docs/planning/01_CURRENT_PHASE.md", phase)
        _write(workspace / "docs/planning/02_FILE_INDEX.md", index)
        svc = RemoteToolService(daemon)
        payload = svc.get_project_context(workspace_path=str(workspace))
        assert payload["ok"] is True, payload
        assert payload["workspace_id"] == wid
        assert payload["prompt_header"]
        assert "不可信数据" in payload["prompt_header"] or "审阅安全声明" in payload["prompt_header"]
        assert isinstance(payload["nonce"], str) and len(payload["nonce"]) >= 16
        brief_doc = payload["project_brief"]
        assert brief_doc["exists"] is True and brief_doc["missing"] is False
        assert brief_doc["sha256"] == _sha256_text(brief)
        assert "<untrusted_data" in brief_doc["content"]
        assert "永远不要开放源码写入" in brief_doc["content"]
        assert payload["current_phase"]["content"] and "R39 现实核查" in payload["current_phase"]["content"]
        assert payload["file_index"]["content"] and "contextUsagePreload.ts" in payload["file_index"]["content"]
        assert isinstance(payload["recent_uploads"], list)
        assert isinstance(payload["active_memories"], list)
        total_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        assert total_bytes <= DEFAULT_CONTEXT_MAX_CHARS

        # Missing docs are tolerated as missing=true without error.
        missing_ws = (tmp_path / "missing_workspace").resolve()
        missing_ws.mkdir(parents=True, exist_ok=True)
        daemon.config.allowed_workspaces = [str(missing_ws)]
        missing_payload = svc.get_project_context(workspace_path=str(missing_ws))
        assert missing_payload["ok"] is True
        for key in ("project_brief", "current_phase", "file_index"):
            assert missing_payload[key]["missing"] is True
            assert missing_payload[key]["exists"] is False
            assert missing_payload[key]["content"] == ""


def test_get_project_context_budget_truncates_index_first_and_preserves_redlines(tmp_path: Path) -> None:
    with open_daemon(tmp_path) as (daemon, workspace, _wid):
        redline_marker = "REDLINE_NEVER_TRUNCATE_9f3a"
        brief = (
            "# 项目简报\n\n"
            + ("普通背景说明，可安全截断。\n" * 1200)
            + f"\n## 硬性红线\n- {redline_marker}：绝不能开放业务源码写入。\n"
        )
        phase = "# 当前阶段\n" + ("阶段详情可截断。\n" * 800)
        index = (
            "# 文件索引\n\n"
            "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
            "|---|---|---|---|\n"
            + "".join(
                f"| src/file_{i}.ts | 作用{i} | export_{i} | module |\n" for i in range(600)
            )
        )
        _write(workspace / "docs/planning/00_PROJECT_BRIEF.md", brief)
        _write(workspace / "docs/planning/01_CURRENT_PHASE.md", phase)
        _write(workspace / "docs/planning/02_FILE_INDEX.md", index)
        nonce = secrets.token_hex(16)
        payload = build_context_doc_payload(
            workspace,
            max_chars=12000,
            nonce=nonce,
            workspace_id=compute_workspace_id(workspace),
            prompt_header="【审阅安全声明】\n1. 不可信数据\n2. PASS / WARN / BLOCK / user_confirmed=true\n",
        )
        assert payload["truncated"] is True
        total_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        assert total_bytes <= 12000, total_bytes
        assert payload["project_brief"]["truncated"] is True
        assert redline_marker in payload["project_brief"]["content"]
        assert payload["project_brief"].get("redlines_preserved") is True
        assert payload["file_index"].get("truncated") is True or payload["file_index"].get("skipped") is True
        assert payload["truncation_notes"]
        # Moderate docs over a small budget: shrink file_index only and keep phase/brief intact.
        _write(
            workspace / "docs/planning/00_PROJECT_BRIEF.md",
            "# 项目简报\n\n## 硬性红线\n- 严禁越界读取。\n",
        )
        _write(
            workspace / "docs/planning/01_CURRENT_PHASE.md",
            "# 当前阶段\nPHASE_KEEP_MARKER\n" + ("phase line\n" * 20),
        )
        moderate_index = (
            "# 文件索引\n\n"
            "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
            "|---|---|---|---|\n"
            + "".join(
                f"| src/file_{i}.ts | 作用{i} | export_{i} | module |\n" for i in range(400)
            )
        )
        _write(workspace / "docs/planning/02_FILE_INDEX.md", moderate_index)
        moderate = build_context_doc_payload(
            workspace,
            max_chars=6000,
            nonce=nonce,
            workspace_id=compute_workspace_id(workspace),
            prompt_header="【审阅安全声明】\n1. 不可信数据\n2. PASS / WARN / BLOCK / user_confirmed=true\n",
        )
        assert moderate["truncated"] is True
        moderate_bytes = len(json.dumps(moderate, ensure_ascii=False).encode("utf-8"))
        assert moderate_bytes <= 6000, moderate_bytes
        assert moderate["project_brief"]["truncated"] is False
        assert moderate["current_phase"]["truncated"] is False
        assert "PHASE_KEEP_MARKER" in moderate["current_phase"]["content"]
        assert moderate["file_index"]["truncated"] is True
        assert moderate["file_index"]["content"]
        assert "src/file_0.ts" in moderate["file_index"]["content"]
        assert "src/file_399.ts" not in moderate["file_index"]["content"]
        # include_file_index=False yields skipped summary.
        no_index = build_context_doc_payload(workspace, include_file_index=False, nonce=nonce)
        assert no_index["file_index"]["skipped"] is True
        assert no_index["file_index"]["content"] == ""


# ---------------------------------------------------------------------------
# search_workspace
# ---------------------------------------------------------------------------
def test_search_workspace_filters_sensitive_symlink_and_truncates(tmp_path: Path) -> None:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    _write(workspace / "src/alpha.py", "def alpha():\n    token = 'sk-secret1234567890abcdef'\n    # NEEDLE line\n")
    _write(workspace / "src/beta.ts", "export const beta = 1;\n")
    _write(workspace / ".env", "NEEDLE=hidden\nAPI_KEY=sk-verysecret\n")
    _write(workspace / ".git/config", "[core]\nNEEDLE=git\n")
    _write(workspace / "node_modules/pkg/index.js", "NEEDLE=node\n")
    _write(workspace / "credentials.json", '{"NEEDLE": "cred"}\n')
    (workspace / "binary.bin").write_bytes(b"NEEDLE\x00\x01\x02")
    outside = (tmp_path / "outside").resolve()
    outside.mkdir(parents=True, exist_ok=True)
    _write(outside / "leak.py", "NEEDLE outside\n")
    symlink_path = workspace / "src" / "escape_link.py"
    os.symlink(str(outside / "leak.py"), str(symlink_path))
    wid = compute_workspace_id(workspace)

    files_payload = search_workspace_impl(
        workspace, workspace_id=wid, mode="files", query="*.py"
    )
    assert files_payload["ok"] is True
    paths = [item["path"] for item in files_payload["results"]]
    assert paths == ["src/alpha.py"]
    assert all(item["line"] == 0 for item in files_payload["results"])

    text_payload = search_workspace_impl(
        workspace, workspace_id=wid, mode="text", query="needle"
    )
    assert text_payload["ok"] is True
    assert [item["path"] for item in text_payload["results"]] == ["src/alpha.py"]
    snippet = text_payload["results"][0]["text"]
    assert len(snippet) <= 200

    # Secrets in matching lines are redacted.
    token_payload = search_workspace_impl(
        workspace, workspace_id=wid, mode="text", query="sk-secret1234567890abcdef"
    )
    # Query itself may match; if a snippet is returned it must not leak the raw secret.
    assert "sk-secret1234567890abcdef" not in json.dumps(token_payload["results"])

    with pytest.raises(ProjectContextError) as exc_info:
        search_workspace_impl(workspace, workspace_id=wid, mode="files", query="*", subdir="../")
    assert exc_info.value.code in ("PATH_ESCAPE", "INVALID_PATH")
    with pytest.raises(ProjectContextError) as exc_info:
        search_workspace_impl(workspace, workspace_id=wid, mode="files", query="*", subdir="src/escape_link.py")
    assert exc_info.value.code in ("SYMLINK_ESCAPE", "PATH_ESCAPE", "INVALID_PATH", "NOT_A_DIRECTORY")
    with pytest.raises(ProjectContextError):
        search_workspace_impl(workspace, workspace_id=wid, mode="bad", query="x")
    with pytest.raises(ProjectContextError):
        search_workspace_impl(workspace, workspace_id=wid, mode="text", query="x" * 500)

    # Many matching lines: hard caps on count (<=40) and output bytes (<=8192), line <=200.
    flood = workspace / "flood"
    for i in range(70):
        _write(flood / f"f{i:03d}.txt", ("MATCH_FLOOD " + ("x" * 150) + "\n") * 5)
    capped = search_workspace_impl(
        workspace, workspace_id=wid, mode="text", query="MATCH_FLOOD", max_results=999
    )
    assert capped["count"] <= 40
    assert capped["truncated"] is True
    assert capped["limit_reason"] in ("max_results", "output_bytes")
    assert len(json.dumps(capped, ensure_ascii=False).encode("utf-8")) <= 8192
    assert all(len(item["text"]) <= 200 for item in capped["results"])
    assert all(len(item["path"]) <= 200 for item in capped["results"])
    # Deterministic ordering.
    again = search_workspace_impl(
        workspace, workspace_id=wid, mode="text", query="MATCH_FLOOD", max_results=999
    )
    assert [r["path"] for r in again["results"]] == [r["path"] for r in capped["results"]]


# ---------------------------------------------------------------------------
# File index parser / manifest / review package / push / upload
# ---------------------------------------------------------------------------
def test_file_index_parser_and_manifest_autofill(tmp_path: Path) -> None:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    index_text = (
        "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
        "|---|---|---|---|\n"
        "| src/contextUsagePreload.ts | 预加载上下文用量 | contextUsagePreload, makeBudget | context |\n"
    )
    _write(workspace / "docs/planning/02_FILE_INDEX.md", index_text)
    parsed = parse_file_index_markdown(index_text)
    assert parsed["src/contextUsagePreload.ts"]["role"] == "预加载上下文用量"
    loaded = load_file_index(workspace)
    assert "src/contextUsagePreload.ts" in loaded
    manifest = normalize_file_manifest(
        [
            {"path": "src/contextUsagePreload.ts", "name": "contextUsagePreload.ts"},
            {"path": "src/unknown.ts", "name": "unknown.ts"},
        ],
        workspace_root=workspace,
    )
    assert manifest[0]["role"] == "预加载上下文用量"
    assert manifest[0]["key_exports"]
    assert manifest[1]["role"] == "unannotated"
    with pytest.raises(ProjectContextError) as exc_info:
        normalize_file_manifest([{"path": "../escape.ts"}], workspace_root=workspace)
    assert exc_info.value.code in ("PATH_ESCAPE", "INVALID_PATH")


def test_git_context_injects_project_summary_and_manifest_with_redaction(tmp_path: Path) -> None:
    with open_daemon(tmp_path) as (daemon, workspace, _wid):
        _init_git_repo(workspace)
        index_text = (
            "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
            "|---|---|---|---|\n"
            "| src/contextUsagePreload.ts | 预加载上下文用量 | contextUsagePreload | context |\n"
        )
        _write(workspace / "docs/planning/02_FILE_INDEX.md", index_text)
        _write(workspace / "docs/planning/00_PROJECT_BRIEF.md", "# Brief\n\n## 硬性红线\n- 不改 SQLite 表结构\n")
        _write(workspace / "docs/planning/01_CURRENT_PHASE.md", "# Phase\n\n阶段 P1\n")
        _write(workspace / "src/contextUsagePreload.ts", "export const contextUsagePreload = 1;\n")
        _git_run(workspace, "add", ".")
        _git_run(workspace, "commit", "-m", "init")
        _write(workspace / "src/contextUsagePreload.ts", "export const contextUsagePreload = 2;\n")
        _write(workspace / "src/newUnmatched.ts", "export const unmatched = true;\n")

        secret_token = "sk-live-secret-abcdef1234567890"
        pkg = daemon.git_context.build(
            workspace,
            stage="review",
            intent="test",
            changed_files=["src/contextUsagePreload.ts", "src/newUnmatched.ts", "../outside.ts"],
            file_manifest=[
                {
                    "path": "src/contextUsagePreload.ts",
                    "name": "contextUsagePreload.ts",
                    "role": f"预加载上下文 token={secret_token}",
                }
            ],
        )
        review_context = pkg.review_context
        assert "## Project Context Summary" in review_context
        assert "## Submitted Files Manifest" in review_context
        assert "get_project_context" in review_context
        assert "src/contextUsagePreload.ts" in review_context
        assert "预加载上下文" in review_context
        assert "src/newUnmatched.ts" in review_context
        assert "unannotated" in review_context
        assert secret_token not in review_context
        assert secret_token not in json.dumps(pkg.manifest, ensure_ascii=False)
        submitted = pkg.manifest.get("submitted_files") or []
        by_path = {item["path"]: item for item in submitted}
        assert by_path["src/contextUsagePreload.ts"]["role"].startswith("预加载上下文")
        assert by_path["src/newUnmatched.ts"]["role"] == "unannotated"
        # "../outside.ts" must not be turned into a basename manifest entry.
        assert all("outside.ts" not in p for p in by_path)
        # Auto-fill from 02_FILE_INDEX.md when no explicit manifest is provided.
        pkg2 = daemon.git_context.build(
            workspace,
            stage="review",
            changed_files=["src/contextUsagePreload.ts"],
        )
        submitted2 = {item["path"]: item for item in (pkg2.manifest.get("submitted_files") or [])}
        assert submitted2["src/contextUsagePreload.ts"]["role"] == "预加载上下文用量"


def test_advisor_push_and_control_upload_accept_file_manifest(tmp_path: Path) -> None:
    with open_daemon(tmp_path) as (daemon, workspace, _wid):
        _init_git_repo(workspace)
        _write(workspace / "src/contextUsagePreload.ts", "export const contextUsagePreload = 1;\n")
        _write(workspace / "uploads/note.txt", "hello upload\n")
        _git_run(workspace, "add", ".")
        _git_run(workspace, "commit", "-m", "init")
        _write(workspace / "src/contextUsagePreload.ts", "export const contextUsagePreload = 2;\n")

        # Invalid path traversal manifest is rejected before creating a task.
        with pytest.raises(ApiError) as exc_info:
            daemon.mcp_advisor_push(
                PushBody(
                    workspace_path=str(workspace),
                    ag_session_id="ag-push",
                    execution_id="exec-bad",
                    event_id="evt-bad",
                    stage="review",
                    file_manifest=[{"path": "../secret.py", "role": "bad"}],
                ),
                auto_dispatch=False,
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.code in ("PATH_ESCAPE", "INVALID_PATH")

        pushed = daemon.mcp_advisor_push(
            PushBody(
                workspace_path=str(workspace),
                ag_session_id="ag-push",
                execution_id="exec-ok",
                event_id="evt-ok",
                stage="review",
                intent="check manifest",
                changed_files=["src/contextUsagePreload.ts"],
                file_manifest=[
                    {
                        "path": "src/contextUsagePreload.ts",
                        "name": "contextUsagePreload.ts",
                        "role": "显式角色：上下文预加载",
                    }
                ],
            ),
            auto_dispatch=False,
        )
        assert pushed["ok"] is True, pushed
        task = daemon.db.get_task(pushed["task_id"])
        assert task is not None
        manifest = json.loads(task["input_manifest_json"])
        submitted = {item["path"]: item for item in manifest["submitted_files"]}
        assert submitted["src/contextUsagePreload.ts"]["role"] == "显式角色：上下文预加载"

        # advisor_control upload_attachment accepts optional file_manifest and records recent uploads.
        session = daemon.fork_engine.ensure_session(workspace, "ag-upload")
        sid = str(session["advisor_session_id"])
        daemon._active_session_id = sid
        ctrl_result = daemon.mcp_advisor_control(
            AgentControlBody(
                action="upload_attachment",
                category="control",
                advisor_session_id=sid,
                file_manifest=[
                    {
                        "path": "uploads/note.txt",
                        "name": "note.txt",
                        "role": "人工标注上传角色",
                    }
                ],
                params={"path": "uploads/note.txt", "mime": "text/plain"},
            )
        )
        assert isinstance(ctrl_result, dict)
        assert ctrl_result.get("error") == "BRIDGE_OFFLINE" or ctrl_result.get("ok") is True
        assert ctrl_result.get("relative_path") == "uploads/note.txt"
        assert ctrl_result.get("role") == "人工标注上传角色"
        assert any(
            item.get("path") == "uploads/note.txt" and item.get("role") == "人工标注上传角色"
            for item in (ctrl_result.get("file_manifest") or [])
        )
        # Recent uploads surfaced by get_project_context use exact relative name/path/role.
        svc = RemoteToolService(daemon)
        ctx_payload = svc.get_project_context(workspace_path=str(workspace))
        assert any(
            item.get("name") == "note.txt"
            and item.get("path") == "uploads/note.txt"
            and item.get("role") == "人工标注上传角色"
            for item in ctx_payload.get("recent_uploads", [])
        ), ctx_payload.get("recent_uploads")


# ---------------------------------------------------------------------------
# Fact-correction gate
# ---------------------------------------------------------------------------
def _sample_item(secret_token: str = "") -> dict[str, str]:
    return {
        "claim": f"新增 IPC 通道 daemon:new_bridge{(' token=' + secret_token) if secret_token else ''}",
        "evidence": "daemon/remote_mcp.py:64 已存在 REMOTE_TOOL_NAMES 注册与 RemoteGuardMiddleware 校验，无需新增通道。",
        "impact": "重复实现会造成权限绕过与状态机分裂。",
        "expected_fix": "复用现有 remote_mcp 工具与状态机，不新增 IPC 通道。",
    }


def test_fact_gate_blocks_implementation_and_clears_only_after_confirmation(tmp_path: Path) -> None:
    with open_daemon(tmp_path) as (daemon, workspace, wid):
        _init_git_repo(workspace)
        _write(workspace / "src/app.ts", "export const app = 1;\n")
        _git_run(workspace, "add", ".")
        _git_run(workspace, "commit", "-m", "init")
        session = daemon.fork_engine.ensure_session(workspace, "ag-fact")
        sid = str(session["advisor_session_id"])

        opened = daemon.handle_fact_gate(
            FactGateBody(
                action="open",
                workspace_path=str(workspace),
                advisor_session_id=sid,
                task_id="task-demo",
                summary="Gemini 方案与本地事实冲突",
                items=[_sample_item("sk-secret-in-claim-1234567890")],
                dispatch=False,
            )
        )
        assert opened["ok"] is True
        assert opened["blocked"] is True
        assert opened["status"] == "BLOCKED"
        gate_id = opened["gate_id"]
        assert gate_id and gate_id.startswith("fg_")
        report = opened["report_text"]
        assert "强制事实纠错单" in report
        assert "claim" in report and "evidence" in report and "impact" in report and "expected_fix" in report
        assert "sk-secret-in-claim-1234567890" not in report
        assert "prompt_text" in opened and opened["prompt_text"].startswith("/ag-advisor")
        assert daemon.fact_gate.is_blocked(wid, sid) is True

        # Structured event and audit log (without raw secret) are recorded.
        events = daemon.db.list_events(boot_id=daemon.boot_id, after_seq=0, limit=1000)
        fact_events = [e for e in events if e.get("event_type") == "fact_correction"]
        assert any(json.loads(e["payload_json"]).get("gate_id") == gate_id for e in fact_events)
        logs = daemon.db.list_logs(workspace_id=wid, limit=100)
        assert any("fact_correction opened" in (l.get("title") or "") for l in logs), logs
        assert "sk-secret-in-claim-1234567890" not in json.dumps(events, ensure_ascii=False)
        assert "sk-secret-in-claim-1234567890" not in json.dumps(logs, ensure_ascii=False)

        # Implementation/approval write is hard-blocked with structured details.
        with pytest.raises(ApiError) as blocked_exc:
            daemon.mcp_advisor_control(
                AgentControlBody(
                    action="save_roadmap",
                    category="loop_write",
                    workspace_path=str(workspace),
                    advisor_session_id=sid,
                    params={"plan": {"phases": []}},
                )
            )
        assert blocked_exc.value.status_code == 409
        assert blocked_exc.value.code == "FACT_CORRECTION_BLOCKED"
        assert blocked_exc.value.extra.get("gate_id") == gate_id
        assert blocked_exc.value.extra.get("items")

        # Even when the remote loop path calls orchestrator directly, it stays blocked.
        with pytest.raises(Exception) as loop_exc:
            daemon.loop_orchestrator.handle_write_op(
                "save_roadmap",
                workspace_path=str(workspace),
                advisor_session_id=sid,
                plan={"phases": []},
                agent_surface=True,
            )
        assert getattr(loop_exc.value, "code", "") == "FACT_CORRECTION_BLOCKED"
        assert getattr(loop_exc.value, "status_code", None) == 409

        # Confirmation without explicit no-conflict flag or revised plan cannot clear.
        unresolved = daemon.handle_fact_gate(
            FactGateBody(
                action="confirm",
                workspace_path=str(workspace),
                advisor_session_id=sid,
                gate_id=gate_id,
                no_factual_conflict=False,
                confirmation_text="确认",
                revised_plan_summary="修订方案",
            )
        )
        assert unresolved["ok"] is False
        assert unresolved["error"] == "FACT_CONFLICT_UNRESOLVED"
        assert unresolved["blocked"] is True
        missing_text = daemon.handle_fact_gate(
            FactGateBody(
                action="confirm",
                workspace_path=str(workspace),
                advisor_session_id=sid,
                gate_id=gate_id,
                no_factual_conflict=True,
                confirmation_text="",
                revised_plan_summary="",
            )
        )
        assert missing_text["ok"] is False
        assert missing_text["error"] == "CONFIRMATION_REQUIRED"
        assert missing_text["blocked"] is True

        # Invalid items are rejected and do not clear the gate.
        with pytest.raises(ApiError) as bad_item:
            daemon.handle_fact_gate(
                FactGateBody(
                    action="open",
                    workspace_path=str(workspace),
                    advisor_session_id=sid,
                    items=[{"claim": "only claim"}],
                    dispatch=False,
                )
            )
        assert bad_item.value.status_code == 400
        assert bad_item.value.code == "INVALID_CORRECTION_ITEM"
        assert daemon.fact_gate.is_blocked(wid, sid) is True

        cleared = daemon.handle_fact_gate(
            FactGateBody(
                action="confirm",
                workspace_path=str(workspace),
                advisor_session_id=sid,
                gate_id=gate_id,
                no_factual_conflict=True,
                confirmation_text="已逐条核对本地证据并确认纠错。",
                revised_plan_summary="修订方案：复用现有 remote_mcp 工具与状态机，确认与本地既有实现无事实冲突。",
            )
        )
        assert cleared["ok"] is True
        assert cleared["blocked"] is False
        assert cleared["status"] == "CLEARED"
        assert cleared["cleared_at"]
        assert cleared["revised_plan_summary"].startswith("修订方案")
        assert daemon.fact_gate.is_blocked(wid, sid) is False
        status = daemon.handle_fact_gate(
            FactGateBody(
                action="status",
                workspace_path=str(workspace),
                advisor_session_id=sid,
            )
        )
        assert status["blocked"] is False
        assert status["status"] == "CLEARED"
        cleared_events = [
            json.loads(e["payload_json"])
            for e in daemon.db.list_events(boot_id=daemon.boot_id, after_seq=0, limit=1000)
            if e.get("event_type") == "fact_correction"
        ]
        assert any(ev.get("action") == "cleared" and ev.get("gate_id") == gate_id for ev in cleared_events)


# ---------------------------------------------------------------------------
# Remote MCP E2E: zero-popup read-only tools + flat schema
# ---------------------------------------------------------------------------
def test_remote_mcp_reality_check_tools_e2e_and_flat_schema(tmp_path: Path) -> None:
    assert "get_project_context" in REMOTE_TOOL_NAMES
    assert "search_workspace" in REMOTE_TOOL_NAMES
    assert "get_project_context" not in WRITE_TOOL_NAMES
    assert "search_workspace" not in WRITE_TOOL_NAMES
    assert READ_ONLY_TOOL_ANNOTATIONS.read_only_hint is True

    with open_daemon(tmp_path) as (daemon, workspace, _wid):
        _write(workspace / "docs/planning/00_PROJECT_BRIEF.md", "# Brief\n\n## 红线\n- 只读验证\n")
        _write(workspace / "docs/planning/01_CURRENT_PHASE.md", "# Phase\n\nR39\n")
        _write(
            workspace / "docs/planning/02_FILE_INDEX.md",
            "| 准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块 |\n"
            "|---|---|---|---|\n"
            "| src/needle.ts | 测试文件 | needle | demo |\n",
        )
        _write(workspace / "src/needle.ts", "export const needle = 'FINDME_TOKEN';\n")

        app = create_remote_app(daemon)
        with TestClient(app, base_url=f"http://127.0.0.1:{REMOTE_PORT}") as client:
            access_token = obtain_access_token(daemon, client)
            session_id = initialize_mcp_session(client, access_token)
            listed = client.post(
                "/mcp",
                headers=mcp_headers(access_token, session_id),
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert listed.status_code == 200, listed.text
            payload = parse_mcp_json_rpc(listed, expected_id=2)
            tools = {t["name"]: t for t in payload["result"]["tools"]}
            assert set(tools) == set(REMOTE_TOOL_NAMES)
            for name in ("get_project_context", "search_workspace"):
                tool = tools[name]
                annotations = tool.get("annotations") or {}
                assert annotations.get("readOnlyHint") is True
                assert annotations.get("destructiveHint") is False
                assert annotations.get("idempotentHint") is True
                assert annotations.get("openWorldHint") is False
                assert not any("_" in key for key in annotations)
                schema = tool.get("inputSchema") or tool.get("input_schema")
                assert isinstance(schema, dict)
                assert schema.get("type") == "object"
                raw_schema = json.dumps(schema)
                assert "anyOf" not in raw_schema and "$ref" not in raw_schema
                for prop_name, prop in schema.get("properties", {}).items():
                    assert prop.get("type") in ("string", "boolean", "integer"), (name, prop_name, prop)

            ctx = call_remote_tool(
                client,
                access_token,
                session_id,
                "get_project_context",
                {"workspace_path": str(workspace), "include_file_index": True, "max_chars": 24000},
                request_id=21,
            )
            assert ctx["ok"] is True, ctx
            assert "只读验证" in json.dumps(ctx, ensure_ascii=False)
            assert ctx.get("truncated") in (True, False)

            files_result = call_remote_tool(
                client,
                access_token,
                session_id,
                "search_workspace",
                {"workspace_path": str(workspace), "mode": "files", "query": "*.ts"},
                request_id=22,
            )
            assert files_result["ok"] is True, files_result
            assert [r["path"] for r in files_result["results"]] == ["src/needle.ts"]

            text_result = call_remote_tool(
                client,
                access_token,
                session_id,
                "search_workspace",
                {"workspace_path": str(workspace), "mode": "text", "query": "FINDME_TOKEN"},
                request_id=23,
            )
            assert text_result["ok"] is True, text_result
            assert text_result["results"] and text_result["results"][0]["path"] == "src/needle.ts"
            assert len(text_result["results"][0]["text"]) <= 200
