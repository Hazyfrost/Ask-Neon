"""Phase 2 acceptance tests: dual-port daemon, OAuth+PIN, console and dual MCP.

Run with:
    python -m pytest tests/test_dual_mcp.py -v -p no:cacheprovider
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from daemon.auth import LocalAuthManager, LockAcquisitionError  # noqa: E402
from daemon.config import AdvisorConfig  # noqa: E402
from daemon.main import AdvisorDaemon, create_local_app, create_remote_app  # noqa: E402
from daemon.remote_auth import compute_pkce_challenge, verify_pkce_s256  # noqa: E402
from daemon.remote_mcp import REMOTE_TOOL_NAMES  # noqa: E402
from daemon.tunnel_manager import (  # noqa: E402
    ProxyConfig,
    TunnelError,
    TunnelManager,
    TunnelNotInstalledError,
    _default_public_url_probe,
    _parse_windows_proxy_values,
    detect_system_proxy,
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("mcp").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
def free_port(exclude: set[int] | None = None) -> int:
    for _ in range(100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if not exclude or port not in exclude:
            return port
    raise RuntimeError("could not allocate a free local port")


def git_run(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


FAKE_SECRET = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"


def make_git_repo(base: Path) -> Path:
    repo = (base / "repo").resolve()
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init")
    git_run(repo, "config", "user.email", "advisor-test@example.com")
    git_run(repo, "config", "user.name", "Advisor Test")
    git_run(repo, "config", "core.autocrlf", "false")
    git_run(repo, "config", "core.symlinks", "true")
    (repo / "app.py").write_text(
        'def greet():\n    return "hello"\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo repo\n", encoding="utf-8")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "initial commit")
    (repo / "app.py").write_text(
        "import os\n"
        f'OPENAI_API_KEY = "{FAKE_SECRET}"\n\n'
        "def greet():\n"
        '    return "hello changed"\n',
        encoding="utf-8",
    )
    return repo


class RunningDaemon:
    """Starts a real AdvisorDaemon with local and remote uvicorn servers on free ports."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        paused: bool = False,
        extra_workspaces: list[Path] | None = None,
        tunnel_provider: Callable[[int, int], TunnelManager] | None = None,
    ) -> None:
        self.tmp_path = Path(tmp_path)
        self.repo = make_git_repo(self.tmp_path)
        self.home = (self.tmp_path / "home").resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "advisor.sqlite3"
        self.config_path = self.tmp_path / "config.json"

        self.local_port = free_port()
        self.remote_port = free_port(exclude={self.local_port})
        self.local_url = f"http://127.0.0.1:{self.local_port}"
        self.remote_url = f"http://127.0.0.1:{self.remote_port}"

        workspaces = [str(self.repo)]
        if extra_workspaces:
            workspaces.extend(str(p.resolve()) for p in extra_workspaces)
        config_doc: dict[str, Any] = {
            "allowed_workspaces": workspaces,
            "db_path": str(self.db_path),
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "paused_writes": paused,
        }
        self.config_path.write_text(json.dumps(config_doc, indent=2), encoding="utf-8")
        config = AdvisorConfig.model_validate(config_doc)

        if tunnel_provider is not None:
            tunnel_manager = tunnel_provider(self.local_port, self.remote_port)
        else:
            tunnel_manager = TunnelManager(
                local_port=self.local_port,
                remote_port=self.remote_port,
                which=lambda _name: None,
            )

        self.daemon = AdvisorDaemon(
            config,
            config_path=str(self.config_path),
            home_dir=str(self.home),
            tunnel_manager=tunnel_manager,
        )
        self.local_server: uvicorn.Server | None = None
        self.remote_server: uvicorn.Server | None = None
        self._threads: list[threading.Thread] = []
        self.local_token = ""
        self.runtime: dict[str, Any] = {}

    def start(self) -> "RunningDaemon":
        self.daemon.startup()
        local_app = create_local_app(self.daemon)
        remote_app = create_remote_app(self.daemon)

        self.local_server = uvicorn.Server(
            uvicorn.Config(
                local_app,
                host="127.0.0.1",
                port=self.local_port,
                log_level="critical",
                access_log=False,
                log_config=None,
            )
        )
        self.remote_server = uvicorn.Server(
            uvicorn.Config(
                remote_app,
                host="127.0.0.1",
                port=self.remote_port,
                log_level="critical",
                access_log=False,
                log_config=None,
            )
        )
        self._threads = [
            threading.Thread(
                target=self.local_server.run,
                name="advisor-test-local",
                daemon=True,
            ),
            threading.Thread(
                target=self.remote_server.run,
                name="advisor-test-remote",
                daemon=True,
            ),
        ]
        for thread in self._threads:
            thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.local_server.started and self.remote_server.started:
                break
            time.sleep(0.05)
        if not (self.local_server.started and self.remote_server.started):
            self.close()
            raise RuntimeError("daemon test servers did not start in time")

        self.runtime = json.loads((self.home / "runtime.json").read_text(encoding="utf-8"))
        self.local_token = self.runtime["local_token"]
        return self

    def close(self) -> None:
        shutdown_error: BaseException | None = None
        for server in (self.local_server, self.remote_server):
            if server is not None:
                server.should_exit = True
        deadline = time.monotonic() + 8.0
        for thread in self._threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        try:
            self.daemon.shutdown()
        except BaseException as exc:  # pragma: no cover - defensive cleanup
            shutdown_error = exc
        if shutdown_error is not None:
            raise shutdown_error


@contextlib.contextmanager
def running_daemon(tmp_path: Path, **kwargs: Any) -> Iterator[RunningDaemon]:
    rd = RunningDaemon(tmp_path, **kwargs)
    try:
        rd.start()
        yield rd
    finally:
        rd.close()


def _merge_headers(rd: RunningDaemon, token: bool, extra: dict[str, str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {rd.local_token}"
    if extra:
        headers.update(extra)
    return headers


def api_get(
    rd: RunningDaemon,
    path: str,
    *,
    token: bool = True,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    follow_redirects: bool = False,
) -> httpx.Response:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.get(
            rd.local_url + path,
            headers=_merge_headers(rd, token, headers),
            params=params,
            follow_redirects=follow_redirects,
        )


def api_post(
    rd: RunningDaemon,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: bool = True,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = False,
) -> httpx.Response:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.post(
            rd.local_url + path,
            headers=_merge_headers(rd, token, headers),
            json=payload if payload is not None else {},
            follow_redirects=follow_redirects,
        )


def api_delete(
    rd: RunningDaemon,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: bool = True,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.request(
            "DELETE",
            rd.local_url + path,
            headers=_merge_headers(rd, token, headers),
            json=payload,
        )


def remote_get(
    rd: RunningDaemon,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.get(rd.remote_url + path, headers=headers, params=params)


def remote_post(
    rd: RunningDaemon,
    path: str,
    *,
    json_body: Any | None = None,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = False,
) -> httpx.Response:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.post(
            rd.remote_url + path,
            json=json_body,
            data=data,
            headers=headers,
            follow_redirects=follow_redirects,
        )


def raw_mcp_tool_call(
    rd: RunningDaemon,
    access_token: str | None,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    request_id: int = 1,
) -> httpx.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        return client.post(rd.remote_url + "/mcp", headers=headers, json=body)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, compute_pkce_challenge(verifier)


def register_oauth_client(
    rd: RunningDaemon,
    *,
    redirect_uri: str = "http://127.0.0.1:8765/callback",
    client_name: str = "pytest-client",
) -> dict[str, Any]:
    response = remote_post(
        rd,
        "/oauth/register",
        json_body={
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["redirect_uris"] == [redirect_uri]
    return data


def issue_authorization_code(
    rd: RunningDaemon,
    client_id: str,
    redirect_uri: str,
    challenge: str,
    *,
    state: str = "test-state",
    pin: str | None = None,
    scope: str = "mcp",
) -> tuple[str, str]:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": scope,
    }
    used_pin = pin if pin is not None else rd.daemon.remote_auth.get_pin()
    response = remote_post(
        rd,
        "/oauth/authorize",
        data={**params, "pin": used_pin},
        follow_redirects=False,
    )
    assert response.status_code in (302, 303), response.text
    location = response.headers["location"]
    parsed = urlparse(location)
    query = parse_qs(parsed.query)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == redirect_uri
    assert query["state"] == [state]
    return query["code"][0], location


def exchange_code_for_tokens(
    rd: RunningDaemon,
    *,
    client_id: str,
    code: str,
    redirect_uri: str,
    verifier: str,
) -> httpx.Response:
    return remote_post(
        rd,
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )


def perform_oauth_flow(
    rd: RunningDaemon,
    *,
    redirect_uri: str = "http://127.0.0.1:8765/callback",
    state: str = "test-state",
    client_name: str = "pytest-client",
) -> dict[str, Any]:
    client = register_oauth_client(rd, redirect_uri=redirect_uri, client_name=client_name)
    verifier, challenge = pkce_pair()
    client_id = client["client_id"]
    pin_used = rd.daemon.remote_auth.get_pin()
    code, location = issue_authorization_code(
        rd,
        client_id,
        redirect_uri,
        challenge,
        state=state,
        pin=pin_used,
    )
    token_response = exchange_code_for_tokens(
        rd,
        client_id=client_id,
        code=code,
        redirect_uri=redirect_uri,
        verifier=verifier,
    )
    assert token_response.status_code == 200, token_response.text
    tokens = token_response.json()
    return {
        "client": client,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "verifier": verifier,
        "challenge": challenge,
        "pin_used": pin_used,
        "code": code,
        "location": location,
        "tokens": tokens,
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
    }


def _parse_tool_result(result: Any) -> tuple[bool, dict[str, Any]]:
    is_error = bool(getattr(result, "is_error", getattr(result, "isError", False)))
    content = getattr(result, "content", None) or []
    if not content:
        structured = getattr(result, "structured_content", None)
        if isinstance(structured, dict):
            return is_error, structured
        return is_error, {}
    text = getattr(content[0], "text", "")
    try:
        parsed = json.loads(text)
    except Exception:
        return is_error, {"_raw_text": text}
    if not isinstance(parsed, dict):
        return is_error, {"_parsed": parsed}
    return is_error, parsed


async def _mcp_call_async(
    remote_url: str,
    access_token: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15.0,
    ) as http_client:
        async with streamable_http_client(
            remote_url + "/mcp", http_client=http_client
        ) as streams:
            read_stream, write_stream = streams
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                return _parse_tool_result(result)


def mcp_call(
    rd: RunningDaemon,
    access_token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_error, data = asyncio.run(
        _mcp_call_async(rd.remote_url, access_token, tool_name, arguments or {})
    )
    assert not is_error, f"unexpected MCP error calling {tool_name}: {data}"
    return data


async def _mcp_list_tools_async(remote_url: str, access_token: str) -> list[str]:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15.0,
    ) as http_client:
        async with streamable_http_client(
            remote_url + "/mcp", http_client=http_client
        ) as streams:
            read_stream, write_stream = streams
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                return [tool.name for tool in listed.tools]


def mcp_list_tools(rd: RunningDaemon, access_token: str) -> list[str]:
    return asyncio.run(_mcp_list_tools_async(rd.remote_url, access_token))


def local_push(
    rd: RunningDaemon,
    *,
    ag_session_id: str = "ag-session-1",
    execution_id: str = "exec-1",
    event_id: str = "event-1",
    stage: str = "pre_commit",
    intent: str = "Update greet implementation",
    question: str = "Is this change safe?",
    changed_files: list[str] | None = None,
) -> httpx.Response:
    return api_post(
        rd,
        "/api/mcp/advisor_push",
        {
            "workspace_path": str(rd.repo),
            "ag_session_id": ag_session_id,
            "execution_id": execution_id,
            "event_id": event_id,
            "stage": stage,
            "intent": intent,
            "question": question,
            "changed_files": changed_files or ["app.py"],
        },
    )


SIX_FORK_FIELDS = {
    "original_goal",
    "completed_work",
    "key_decisions_and_rejected",
    "important_files",
    "open_issues",
    "prior_advice_and_resolution",
}


def sample_fork_payload() -> dict[str, str]:
    return {
        "original_goal": "Ship the dual-port advisor daemon",
        "completed_work": "Implemented local and remote MCP servers",
        "key_decisions_and_rejected": "Rejected SSE; chose Streamable HTTP only",
        "important_files": "daemon/remote_mcp.py, daemon/remote_auth.py",
        "open_issues": "Real-device Gemini Custom App binding still pending",
        "prior_advice_and_resolution": "Applied WARN advice to remove token logging",
    }


# ---------------------------------------------------------------------------
# 1. Local auth, host check, console injection and single-instance lock
# ---------------------------------------------------------------------------
def test_runtime_auth_host_bearer_console_and_lock(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        runtime_path = rd.home / "runtime.json"
        assert runtime_path.exists()
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        assert runtime["host"] == "127.0.0.1"
        assert runtime["local_port"] == rd.local_port
        assert runtime["remote_port"] == rd.remote_port
        token = runtime["local_token"]
        assert len(token) == 64
        assert all(ch in "0123456789abcdefABCDEF" for ch in token)
        assert runtime["boot_id"]
        assert runtime["local_base_url"] == rd.local_url

        # /api/* requires Bearer token.
        missing = api_get(rd, "/api/status", token=False)
        assert missing.status_code == 401
        assert "Bearer" in missing.headers.get("www-authenticate", "")
        wrong = api_get(
            rd,
            "/api/status",
            token=False,
            headers={"Authorization": "Bearer " + "0" * 64},
        )
        assert wrong.status_code == 401
        assert wrong.json()["ok"] is False

        # Strict Host validation blocks DNS rebinding on all local routes.
        evil_api = api_get(
            rd,
            "/api/status",
            headers={"Host": "evil.example"},
        )
        assert evil_api.status_code == 403
        assert evil_api.json()["error"] == "INVALID_HOST"
        evil_console = api_get(
            rd,
            "/console",
            token=False,
            headers={"Host": "localhost:" + str(rd.local_port)},
        )
        assert evil_console.status_code == 403
        assert evil_console.json()["error"] == "INVALID_HOST"

        status = api_get(rd, "/api/status")
        assert status.status_code == 200
        data = status.json()
        assert data["ok"] is True
        assert data["daemon"]["running"] is True
        assert data["daemon"]["local_port"] == rd.local_port
        assert data["daemon"]["remote_port"] == rd.remote_port
        assert data["paused_writes"] is False
        assert len(data["pin"]) == 6 and data["pin"].isdigit()
        workspace_paths = [item["path"] for item in data["workspaces"]]
        assert str(rd.repo) in workspace_paths
        assert isinstance(data.get("bridge_connected"), bool)
        assert isinstance(data.get("overlay_connected"), bool)
        assert isinstance(data.get("queue_depth"), int)
        assert "active_turn" in data
        assert isinstance(data.get("queue_state"), dict)
        assert data["queue_state"].get("queue_length") == data["queue_depth"]

        root = api_get(rd, "/", token=False, follow_redirects=False)
        assert root.status_code in (302, 307, 308)
        assert root.headers["location"] == "/console"

        console = api_get(rd, "/console", token=False)
        assert console.status_code == 200
        assert "text/html" in console.headers.get("content-type", "")
        assert rd.local_token in console.text
        assert "/*__ADVISOR_BOOTSTRAP__*/ null" not in console.text
        assert "__ADVISOR_BOOTSTRAP__" in console.text
        assert "content-security-policy" in console.headers
        assert "cache-control" in console.headers

        # Second daemon process attempting the same home cannot acquire the lock.
        contender = LocalAuthManager(
            home_dir=rd.home,
            local_port=rd.local_port,
        )
        with pytest.raises(LockAcquisitionError):
            contender.acquire_lock()


# ---------------------------------------------------------------------------
# 2. OAuth 2.1 + PKCE + one-time PIN + refresh/rotation/revocation
# ---------------------------------------------------------------------------
def test_oauth_discovery_dcr_pin_pkce_refresh_and_revoke(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        # PKCE helper sanity.
        verifier, challenge = pkce_pair()
        assert len(verifier) >= 43
        assert verify_pkce_s256(verifier, challenge) is True
        assert verify_pkce_s256(verifier + "x", challenge) is False
        assert (
            compute_pkce_challenge("a" * 43)
            == base64.urlsafe_b64encode(hashlib.sha256(b"a" * 43).digest())
            .rstrip(b"=")
            .decode("ascii")
        )

        # Well-known discovery metadata (both protected-resource variants).
        for well_known in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            meta = remote_get(rd, well_known)
            assert meta.status_code == 200, meta.text
            meta_data = meta.json()
            assert meta_data["resource"] == rd.remote_url + "/mcp"
            assert rd.remote_url in meta_data["authorization_servers"]
            assert "header" in meta_data["bearer_methods_supported"]

        auth_meta = remote_get(rd, "/.well-known/oauth-authorization-server")
        assert auth_meta.status_code == 200
        auth_data = auth_meta.json()
        assert auth_data["authorization_endpoint"] == rd.remote_url + "/oauth/authorize"
        assert auth_data["token_endpoint"] == rd.remote_url + "/oauth/token"
        assert auth_data["registration_endpoint"] == rd.remote_url + "/oauth/register"
        assert "S256" in auth_data["code_challenge_methods_supported"]

        # /mcp requires a valid bearer token and advertises resource metadata.
        unauth = remote_get(rd, "/mcp")
        assert unauth.status_code == 401
        challenge_header = unauth.headers.get("www-authenticate", "")
        assert "Bearer" in challenge_header
        assert "resource_metadata=" in challenge_header
        assert "/.well-known/oauth-protected-resource" in challenge_header
        bad_token = remote_get(rd, "/mcp", headers={"Authorization": "Bearer invalid-token"})
        assert bad_token.status_code == 401

        # DCR validation.
        bad_dcr = remote_post(
            rd,
            "/oauth/register",
            json_body={"redirect_uris": ["javascript:alert(1)"]},
        )
        assert bad_dcr.status_code == 400
        assert bad_dcr.json()["error"] == "invalid_redirect_uri"
        missing_redirects = remote_post(rd, "/oauth/register", json_body={})
        assert missing_redirects.status_code == 400

        client = register_oauth_client(rd)
        client_id = client["client_id"]
        redirect_uri = "http://127.0.0.1:8765/callback"
        verifier, challenge = pkce_pair()
        authorize_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "oauth-state-1",
            "scope": "mcp",
        }

        # Authorize GET renders the PIN form without leaking the PIN.
        old_pin = rd.daemon.remote_auth.get_pin()
        authorize_page = remote_get(rd, "/oauth/authorize", params=authorize_params)
        assert authorize_page.status_code == 200
        assert 'name="pin"' in authorize_page.text
        assert f'value="{old_pin}"' not in authorize_page.text
        assert "/oauth/authorize" in authorize_page.text

        # Invalid authorize requests are rejected explicitly.
        unknown_client = remote_get(
            rd,
            "/oauth/authorize",
            params={**authorize_params, "client_id": "mcp_client_does_not_exist"},
        )
        assert unknown_client.status_code == 400
        bad_redirect = remote_get(
            rd,
            "/oauth/authorize",
            params={**authorize_params, "redirect_uri": "http://127.0.0.1:9999/evil"},
        )
        assert bad_redirect.status_code == 400

        # Wrong PIN does not consume or rotate the one-time PIN.
        wrong_pin = remote_post(
            rd,
            "/oauth/authorize",
            data={**authorize_params, "pin": "000000" if old_pin != "000000" else "111111"},
        )
        assert wrong_pin.status_code == 401
        assert wrong_pin.json()["error"] == "invalid_pin"
        assert rd.daemon.remote_auth.get_pin() == old_pin

        # Correct PIN issues code, rotates PIN and returns redirect with state.
        good_auth = remote_post(
            rd,
            "/oauth/authorize",
            data={**authorize_params, "pin": old_pin},
            follow_redirects=False,
        )
        assert good_auth.status_code in (302, 303)
        parsed_location = urlparse(good_auth.headers["location"])
        query = parse_qs(parsed_location.query)
        assert query["state"] == ["oauth-state-1"]
        code = query["code"][0]
        rotated_pin = rd.daemon.remote_auth.get_pin()
        assert rotated_pin != old_pin
        local_pin = api_get(rd, "/api/remote/pin").json()
        assert local_pin["pin"] == rotated_pin

        # Authorization code exchange with the wrong verifier fails and consumes code.
        bad_verifier = exchange_code_for_tokens(
            rd,
            client_id=client_id,
            code=code,
            redirect_uri=redirect_uri,
            verifier=secrets.token_urlsafe(48),
        )
        assert bad_verifier.status_code == 400
        assert bad_verifier.json()["error"] == "invalid_grant"
        replay = exchange_code_for_tokens(
            rd,
            client_id=client_id,
            code=code,
            redirect_uri=redirect_uri,
            verifier=verifier,
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # Correct code + PKCE succeeds.
        verifier2, challenge2 = pkce_pair()
        code2, _ = issue_authorization_code(
            rd,
            client_id,
            redirect_uri,
            challenge2,
            state="oauth-state-2",
            pin=rd.daemon.remote_auth.get_pin(),
        )
        token_resp = exchange_code_for_tokens(
            rd,
            client_id=client_id,
            code=code2,
            redirect_uri=redirect_uri,
            verifier=verifier2,
        )
        assert token_resp.status_code == 200, token_resp.text
        tokens = token_resp.json()
        assert tokens["token_type"].lower() == "bearer"
        assert tokens["expires_in"] > 0
        access1 = tokens["access_token"]
        refresh1 = tokens["refresh_token"]
        assert access1 and refresh1 and access1 != refresh1

        # Access token works on /mcp via official Streamable HTTP client.
        assert "get_review_inbox" in mcp_list_tools(rd, access1)

        # Refresh token rotation and single-use enforcement.
        refresh_resp = remote_post(
            rd,
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh1,
            },
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        tokens2 = refresh_resp.json()
        access2 = tokens2["access_token"]
        refresh2 = tokens2["refresh_token"]
        assert access2 != access1
        assert refresh2 != refresh1

        refresh_replay = remote_post(
            rd,
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh1,
            },
        )
        assert refresh_replay.status_code == 400
        assert refresh_replay.json()["error"] == "invalid_grant"

        # New access token works.
        inbox_after_refresh = mcp_call(rd, access2, "get_review_inbox", {})
        assert inbox_after_refresh["ok"] is True

        # OAuth revoke endpoint invalidates the access token.
        revoke_resp = remote_post(
            rd,
            "/oauth/revoke",
            data={"token": access2},
        )
        assert revoke_resp.status_code == 200
        assert revoke_resp.json() == {}
        revoked = remote_get(rd, "/mcp", headers={"Authorization": f"Bearer {access2}"})
        assert revoked.status_code == 401

        # Local admin revoke-all rotates PIN and invalidates outstanding tokens.
        admin_revoke = api_post(rd, "/api/remote/revoke", {"rotate_pin": True})
        assert admin_revoke.status_code == 200
        assert admin_revoke.json()["ok"] is True
        pin_after_revoke = rd.daemon.remote_auth.get_pin()
        assert pin_after_revoke != rotated_pin

        reset_pin = api_post(rd, "/api/remote/pin/reset", {"revoke_tokens": True})
        assert reset_pin.status_code == 200
        assert reset_pin.json()["ok"] is True
        assert reset_pin.json()["pin"] != pin_after_revoke
        assert len(reset_pin.json()["pin"]) == 6


# ---------------------------------------------------------------------------
# 3. Physical isolation: remote port can never reach local admin APIs
# ---------------------------------------------------------------------------
def test_remote_port_isolation_blocks_all_local_admin_endpoints(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        flow = perform_oauth_flow(rd)
        access_token = flow["access_token"]

        local_paths = [
            "/api/status",
            "/api/remote/pin",
            "/api/workspaces",
            "/api/audit/logs",
            "/api/tunnel/status",
            "/api/sessions",
            "/api/inbox",
            "/console",
            "/docs",
            "/openapi.json",
            "/redoc",
            "/sse",
            "/",
        ]
        auth_variants = (
            None,
            {"Authorization": f"Bearer {access_token}"},
            {"Authorization": f"Bearer {rd.local_token}"},
        )
        for path in local_paths:
            for headers in auth_variants:
                response = remote_get(rd, path, headers=headers)
                assert response.status_code == 404, (
                    f"{path} with headers={headers} returned {response.status_code}"
                )
                payload = response.json()
                assert payload.get("ok") is False
                assert payload.get("error") == "NOT_FOUND"
                assert "local_token" not in response.text
                assert "workspaces" not in payload

        post_paths = [
            "/api/mcp/advisor_push",
            "/api/mcp/advisor_pull",
            "/api/paused-writes",
            "/api/remote/revoke",
            "/api/tunnel/start",
            "/api/workspaces",
        ]
        for path in post_paths:
            response = remote_post(
                rd,
                path,
                json_body={"workspace_path": str(rd.repo)},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            assert response.status_code == 404
            assert response.json().get("error") == "NOT_FOUND"

        # Local port itself does not expose the remote MCP endpoint.
        local_mcp = api_get(rd, "/mcp", token=False)
        assert local_mcp.status_code == 404

        # Sanity: local admin endpoint still works on the local port.
        assert api_get(rd, "/api/status").status_code == 200
        assert remote_post(rd, "/api/paused-writes", json_body={"paused": True}).status_code == 404
        assert api_get(rd, "/api/status").json()["paused_writes"] is False


# ---------------------------------------------------------------------------
# 4. Remote Streamable HTTP MCP eight tools end-to-end
# ---------------------------------------------------------------------------
def test_streamable_http_six_tools_review_workflow(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        flow = perform_oauth_flow(rd)
        access_token = flow["access_token"]

        tool_names = mcp_list_tools(rd, access_token)
        assert len(tool_names) == len(REMOTE_TOOL_NAMES)
        assert set(tool_names) == set(REMOTE_TOOL_NAMES)

        push = local_push(rd)
        assert push.status_code == 200, push.text
        pushed = push.json()
        assert pushed["ok"] is True
        task_id = pushed["task_id"]
        snapshot_hash = pushed["snapshot_hash"]
        assert pushed["generation"] == 1
        assert pushed["review_state"] == "PENDING_TRIGGER"
        assert "cached_verdict" not in pushed
        assert FAKE_SECRET not in json.dumps(pushed)

        # get_review_inbox (read-only)
        inbox = mcp_call(
            rd,
            access_token,
            "get_review_inbox",
            {"workspace_path": str(rd.repo)},
        )
        assert inbox["ok"] is True
        assert inbox["count"] == 1
        inbox_item = inbox["inbox"][0]
        assert inbox_item["task_id"] == task_id
        assert inbox_item["review_state"] == "PENDING_TRIGGER"
        assert FAKE_SECRET not in json.dumps(inbox)

        # get_review_package transitions to GEMINI_READING and redacts secrets.
        package = mcp_call(
            rd,
            access_token,
            "get_review_package",
            {"task_id": task_id},
        )
        assert package["ok"] is True
        assert package["task_id"] == task_id
        assert package["snapshot_hash"] == snapshot_hash
        assert package["review_state"] == "GEMINI_READING"
        assert package["generation"] == 1
        assert "<untrusted_data nonce=\"" in package["rendered_text"]
        assert package["prompt_header"]
        assert package["nonce"]
        assert "[REDACTED:" in json.dumps(package)
        assert FAKE_SECRET not in json.dumps(package)
        assert isinstance(package.get("manifest"), dict)

        inbox_reading = mcp_call(
            rd,
            access_token,
            "get_review_inbox",
            {"workspace_path": str(rd.repo)},
        )
        assert inbox_reading["inbox"][0]["review_state"] == "GEMINI_READING"

        # read_workspace_file: sandboxed, line-limited and redacted.
        file_read = mcp_call(
            rd,
            access_token,
            "read_workspace_file",
            {
                "workspace_path": str(rd.repo),
                "relative_path": "app.py",
                "start_line": 1,
                "end_line": 4,
            },
        )
        assert file_read["ok"] is True
        assert file_read["relative_path"] == "app.py"
        assert file_read["line_count"] == 4
        assert "<untrusted_data" in json.dumps(file_read)
        assert FAKE_SECRET not in json.dumps(file_read)
        assert "[REDACTED:" in json.dumps(file_read)

        traversal = mcp_call(
            rd,
            access_token,
            "read_workspace_file",
            {
                "workspace_path": str(rd.repo),
                "relative_path": "../outside_secret.txt",
            },
        )
        assert traversal["ok"] is False
        assert traversal["error"] in ("PATH_ESCAPE", "INVALID_PATH")

        outside = rd.tmp_path / "outside_secret.txt"
        outside.write_text("outside-secret", encoding="utf-8")
        absolute = mcp_call(
            rd,
            access_token,
            "read_workspace_file",
            {
                "workspace_path": str(rd.repo),
                "relative_path": str(outside),
            },
        )
        assert absolute["ok"] is False
        assert absolute["error"] in ("PATH_ESCAPE", "INVALID_PATH")

        escape_link = rd.repo / "escape_link.txt"
        os.symlink(str(outside), str(escape_link))
        symlink_read = mcp_call(
            rd,
            access_token,
            "read_workspace_file",
            {
                "workspace_path": str(rd.repo),
                "relative_path": "escape_link.txt",
            },
        )
        assert symlink_read["ok"] is False
        assert symlink_read["error"] in ("SYMLINK_ESCAPE", "PATH_ESCAPE")
        os.unlink(escape_link)

        too_wide = mcp_call(
            rd,
            access_token,
            "read_workspace_file",
            {
                "workspace_path": str(rd.repo),
                "relative_path": "app.py",
                "start_line": 1,
                "end_line": 301,
            },
        )
        assert too_wide["ok"] is False
        assert too_wide["error"] in ("READ_RANGE_ERROR", "INVALID_RANGE")

        # Valid submit_verdict updates task to READY/PASS.
        issue = {
            "severity": "low",
            "file": "app.py",
            "line": 5,
            "message": "Consider adding a docstring",
            "suggestion": "Add a short docstring to greet()",
        }
        submit = mcp_call(
            rd,
            access_token,
            "submit_verdict",
            {
                "task_id": task_id,
                "snapshot_hash": snapshot_hash,
                "verdict": "PASS",
                "summary_one_line": "Change is safe and secrets are redacted",
                "advice_for_ag": "Proceed and add a docstring later",
                "issues": [issue],
                "user_confirmed": True,
            },
        )
        assert submit["ok"] is True
        assert submit["accepted"] is True
        assert submit["verdict"] == "PASS"
        assert submit["review_state"] == "READY"
        assert submit["is_stale"] is False
        assert submit["snapshot_hash"] == snapshot_hash

        # Local advisor_pull returns matching verdict.
        pull = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(rd.repo),
                "ag_session_id": "ag-session-1",
                "execution_id": "exec-1",
                "task_id": task_id,
            },
        )
        assert pull.status_code == 200, pull.text
        pulled = pull.json()
        assert pulled["ok"] is True
        assert pulled["verdict"] == "PASS"
        assert pulled["is_stale"] is False
        assert pulled["summary_one_line"] == "Change is safe and secrets are redacted"
        assert pulled["advice_for_ag"] == "Proceed and add a docstring later"
        assert pulled["issues"][0]["message"] == "Consider adding a docstring"
        assert pulled["user_confirmed"] is True
        assert pulled["snapshot_hash"] == snapshot_hash
        assert FAKE_SECRET not in json.dumps(pulled)

        # Local advisor_status reports valid PASS and zero pending tasks.
        status = api_post(
            rd,
            "/api/mcp/advisor_status",
            {"workspace_path": str(rd.repo), "ag_session_id": "ag-session-1"},
        )
        assert status.status_code == 200
        status_data = status.json()
        assert status_data["ok"] is True
        assert status_data["has_valid_pass"] is True
        assert status_data["valid_pass_task_id"] == task_id
        assert status_data["pending_count"] == 0
        assert status_data["snapshot_hash"] == snapshot_hash

        # Inbox is now empty because task is READY.
        inbox_empty = mcp_call(
            rd,
            access_token,
            "get_review_inbox",
            {"workspace_path": str(rd.repo)},
        )
        assert inbox_empty["count"] == 0

        # Audit logs exist and never contain raw secrets or tokens.
        logs = api_get(rd, "/api/audit/logs", params={"limit": 100})
        assert logs.status_code == 200
        logs_data = logs.json()
        assert logs_data["ok"] is True
        assert logs_data["count"] >= 1
        log_types = {entry["log_type"] for entry in logs_data["logs"]}
        assert "remote_call" in log_types
        assert "file_read" in log_types
        serialized_logs = json.dumps(logs_data)
        assert FAKE_SECRET not in serialized_logs
        assert access_token not in serialized_logs
        assert rd.local_token not in serialized_logs


# ---------------------------------------------------------------------------
# 4b. Remote MCP invalid verdicts are rejected, never downgraded to PASS
# ---------------------------------------------------------------------------
def test_remote_submit_verdict_rejects_invalid_enum_long_advice_and_unconfirmed(
    tmp_path: Path,
):
    with running_daemon(tmp_path) as rd:
        flow = perform_oauth_flow(rd)
        token = flow["access_token"]

        def push_task(event_id: str) -> dict[str, Any]:
            response = local_push(
                rd,
                execution_id="exec-" + event_id,
                event_id=event_id,
                stage="pre_commit",
            )
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["ok"] is True
            return data

        task_bad_enum = push_task("bad-enum")
        res_bad_enum = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task_bad_enum["task_id"],
                "snapshot_hash": task_bad_enum["snapshot_hash"],
                "verdict": "MAYBE",
                "summary_one_line": "invalid verdict",
                "advice_for_ag": "should be rejected",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert res_bad_enum["ok"] is False
        assert res_bad_enum["accepted"] is False
        assert res_bad_enum["verdict"] != "PASS"
        assert res_bad_enum["error_code"] == "VERDICT_NOT_ALLOWED"

        task_long = push_task("long-advice")
        res_long = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task_long["task_id"],
                "snapshot_hash": task_long["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "advice too long",
                "advice_for_ag": "x" * 2001,
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert res_long["ok"] is False
        assert res_long["accepted"] is False
        assert res_long["verdict"] != "PASS"
        assert res_long["error_code"] == "ADVICE_TOO_LONG"

        task_unconfirmed = push_task("unconfirmed")
        res_unconfirmed = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task_unconfirmed["task_id"],
                "snapshot_hash": task_unconfirmed["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "user has not confirmed",
                "advice_for_ag": "wait for confirmation",
                "issues": [],
                "user_confirmed": False,
            },
        )
        assert res_unconfirmed["ok"] is False
        assert res_unconfirmed["accepted"] is False
        assert res_unconfirmed["verdict"] != "PASS"
        assert res_unconfirmed["error_code"] == "USER_NOT_CONFIRMED"

        # None of the rejected tasks may report a valid PASS.
        status = api_post(
            rd,
            "/api/mcp/advisor_status",
            {"workspace_path": str(rd.repo), "ag_session_id": "ag-session-1"},
        ).json()
        assert status["has_valid_pass"] is False


# ---------------------------------------------------------------------------
# 5. Fork snapshot and shared project memory (remote + local)
# ---------------------------------------------------------------------------
def test_remote_fork_snapshot_and_project_memory(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        flow = perform_oauth_flow(rd)
        token = flow["access_token"]

        push = local_push(rd, ag_session_id="ag-fork-src", execution_id="exec-fork")
        assert push.status_code == 200
        ws = str(rd.repo)

        # get without curated snapshot returns deterministic local fallback.
        fallback_get = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "handoff_goal": "Continue advisor work",
            },
        )
        assert fallback_get["ok"] is True
        assert fallback_get["action"] == "get"
        fallback_snapshot = fallback_get["snapshot"]
        assert fallback_snapshot["source_type"] == "local_fallback"
        assert set(fallback_snapshot["payload"].keys()) == SIX_FORK_FIELDS
        assert all(
            isinstance(fallback_snapshot["payload"][field], str)
            for field in SIX_FORK_FIELDS
        )
        fallback_get_2 = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "handoff_goal": "Continue advisor work",
            },
        )
        assert fallback_get_2["fork_snapshot_id"] == fallback_get["fork_snapshot_id"]
        assert fallback_get_2["snapshot"]["payload"] == fallback_snapshot["payload"]

        # save validates the exact six fields.
        invalid_payload = sample_fork_payload()
        invalid_payload.pop("open_issues")
        bad_save = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "save",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "target_ag_session_id": "ag-fork-dst",
                "payload": invalid_payload,
            },
        )
        assert bad_save["ok"] is False
        assert bad_save["error"] in ("MISSING_FIELD", "INVALID_FORK_PAYLOAD")

        extra_payload = sample_fork_payload()
        extra_payload["unexpected_field"] = "nope"
        bad_extra = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "save",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "target_ag_session_id": "ag-fork-dst",
                "payload": extra_payload,
            },
        )
        assert bad_extra["ok"] is False
        assert bad_extra["error"] in ("UNKNOWN_FIELD", "INVALID_FORK_PAYLOAD")

        curated_payload = sample_fork_payload()
        saved = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "save",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "target_ag_session_id": "ag-fork-dst",
                "payload": curated_payload,
            },
        )
        assert saved["ok"] is True
        assert saved["action"] == "save"
        assert saved["fork_snapshot_id"].startswith("fork_")
        assert saved["snapshot"]["source_type"] == "gemini_curated"
        assert saved["payload"] == curated_payload

        curated_get = mcp_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
            },
        )
        assert curated_get["ok"] is True
        assert curated_get["fork_snapshot_id"] == saved["fork_snapshot_id"]
        assert curated_get["snapshot"]["payload"] == curated_payload
        assert curated_get["snapshot"]["source_type"] == "gemini_curated"

        # project_memory_op list/upsert + validation errors surfaced verbatim.
        initial_memories = mcp_call(
            rd,
            token,
            "project_memory_op",
            {"action": "list", "workspace_path": ws},
        )
        assert initial_memories["ok"] is True
        assert initial_memories["count"] == 0
        assert initial_memories["memories"] == []

        upsert = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "constraint",
                "title": "Daemon is the sole SQLite writer",
                "content": "Only daemon writes SQLite; bridge and UI use local HTTP.",
            },
        )
        assert upsert["ok"] is True
        memory = upsert["memory"]
        assert memory["category"] == "constraint"
        assert memory["source"] == "gemini"
        assert memory["title"] == "Daemon is the sole SQLite writer"
        memory_id = memory["mem_id"]

        listed = mcp_call(
            rd,
            token,
            "project_memory_op",
            {"action": "list", "workspace_path": ws, "category": "constraint"},
        )
        assert listed["ok"] is True
        assert listed["count"] == 1
        assert listed["memories"][0]["mem_id"] == memory_id

        # Redaction applies to stored memory content.
        secret_upsert = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "pitfall",
                "title": "Never store API keys",
                "content": f"Example leaked value {FAKE_SECRET} must be redacted.",
            },
        )
        assert secret_upsert["ok"] is True
        assert FAKE_SECRET not in json.dumps(secret_upsert)
        assert "[REDACTED:" in secret_upsert["memory"]["content"]

        noise = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "constraint",
                "title": "temp debug",
                "content": "临时调试 随便记一下",
            },
        )
        assert noise["ok"] is False
        assert noise["error"] == "TEMPORARY_NOISE"

        too_long = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "decision",
                "title": "Too long",
                "content": "y" * 601,
            },
        )
        assert too_long["ok"] is False
        assert too_long["error"] == "CONTENT_TOO_LONG"

        invalid_category = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "nonsense",
                "title": "Bad category",
                "content": "constraint",
            },
        )
        assert invalid_category["ok"] is False
        assert invalid_category["error"] == "INVALID_CATEGORY"

        deactivated = mcp_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "deactivate",
                "workspace_path": ws,
                "mem_id": memory_id,
            },
        )
        assert deactivated["ok"] is True
        listed_after = mcp_call(
            rd,
            token,
            "project_memory_op",
            {"action": "list", "workspace_path": ws},
        )
        assert all(item["mem_id"] != memory_id for item in listed_after["memories"])

        # Local advisor_fork_session also returns a deterministic snapshot and links sessions.
        fork_local = api_post(
            rd,
            "/api/mcp/advisor_fork_session",
            {
                "workspace_path": ws,
                "source_ag_session_id": "ag-fork-src",
                "target_ag_session_id": "ag-fork-new",
                "handoff_goal": "Continue from curated snapshot",
            },
        )
        assert fork_local.status_code == 200, fork_local.text
        fork_data = fork_local.json()
        assert fork_data["ok"] is True
        assert fork_data["fork_snapshot_id"] == saved["fork_snapshot_id"]
        assert fork_data["target_session"]["parent_ag_session_id"] == "ag-fork-src"


# ---------------------------------------------------------------------------
# 6. Kill switch (global write pause) blocks remote writes with HTTP 403
# ---------------------------------------------------------------------------
def test_kill_switch_blocks_remote_writes_and_allows_reads(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        flow = perform_oauth_flow(rd)
        token = flow["access_token"]
        ws = str(rd.repo)

        push = local_push(rd)
        assert push.status_code == 200
        pushed = push.json()
        task_id = pushed["task_id"]
        snapshot_hash = pushed["snapshot_hash"]

        paused = api_post(rd, "/api/paused-writes", {"paused": True})
        assert paused.status_code == 200
        assert paused.json() == {"ok": True, "paused_writes": True}
        assert api_get(rd, "/api/paused-writes").json()["paused_writes"] is True
        assert api_get(rd, "/api/status").json()["paused_writes"] is True
        assert json.loads(rd.config_path.read_text(encoding="utf-8"))["paused_writes"] is True

        # Unauthenticated request remains 401, not 403.
        no_auth = raw_mcp_tool_call(
            rd,
            None,
            "submit_verdict",
            {
                "task_id": task_id,
                "snapshot_hash": snapshot_hash,
                "verdict": "PASS",
                "summary_one_line": "blocked",
                "advice_for_ag": "",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert no_auth.status_code == 401

        blocked_submit = raw_mcp_tool_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task_id,
                "snapshot_hash": snapshot_hash,
                "verdict": "PASS",
                "summary_one_line": "should be blocked",
                "advice_for_ag": "no writes allowed",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert blocked_submit.status_code == 403, blocked_submit.text
        blocked_body = blocked_submit.json()
        assert blocked_body.get("ok") is False
        assert "WRITE_PAUSED" in json.dumps(blocked_body)

        blocked_fork = raw_mcp_tool_call(
            rd,
            token,
            "session_fork_snapshot",
            {
                "action": "save",
                "workspace_path": ws,
                "source_ag_session_id": "ag-session-1",
                "target_ag_session_id": "ag-new",
                "payload": sample_fork_payload(),
            },
        )
        assert blocked_fork.status_code == 403
        assert "WRITE_PAUSED" in blocked_fork.text

        blocked_memory = raw_mcp_tool_call(
            rd,
            token,
            "project_memory_op",
            {
                "action": "upsert",
                "workspace_path": ws,
                "category": "constraint",
                "title": "Blocked",
                "content": "Cannot write while paused",
            },
        )
        assert blocked_memory.status_code == 403
        assert "WRITE_PAUSED" in blocked_memory.text

        # Task was not mutated by blocked writes; read-only MCP still works.
        assert api_post(
            rd,
            "/api/mcp/advisor_status",
            {"workspace_path": ws, "ag_session_id": "ag-session-1"},
        ).json()["has_valid_pass"] is False
        inbox = mcp_call(rd, token, "get_review_inbox", {"workspace_path": ws})
        assert inbox["ok"] is True
        assert inbox["count"] == 1
        assert inbox["inbox"][0]["task_id"] == task_id

        # Unpause via alternate accepted body field; writes resume.
        console = {"Origin": rd.local_url}
        assert api_post(rd, "/api/paused-writes", {"paused_writes": False}).status_code == 403
        unpaused = api_post(rd, "/api/paused-writes", {"paused_writes": False}, headers=console)
        assert unpaused.status_code == 200
        assert unpaused.json() == {"ok": True, "paused_writes": False}
        assert json.loads(rd.config_path.read_text(encoding="utf-8"))["paused_writes"] is False

        accepted = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task_id,
                "snapshot_hash": snapshot_hash,
                "verdict": "PASS",
                "summary_one_line": "Resumed writes",
                "advice_for_ag": "Can proceed now",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert accepted["ok"] is True
        assert accepted["accepted"] is True
        assert accepted["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# 7. Old generation and execution_id are explicitly rejected
# ---------------------------------------------------------------------------
def test_old_generation_and_execution_rejected(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        first = local_push(
            rd,
            ag_session_id="ag-gen",
            execution_id="exec-1",
            event_id="evt-1",
        )
        assert first.status_code == 200
        task1 = first.json()
        assert task1["generation"] == 1

        # Replaying the exact same push tuple is idempotent.
        replay = local_push(
            rd,
            ag_session_id="ag-gen",
            execution_id="exec-1",
            event_id="evt-1",
        )
        assert replay.status_code == 200
        replay_data = replay.json()
        assert replay_data["task_id"] == task1["task_id"]
        assert replay_data["generation"] == 1
        assert replay_data.get("idempotent") is True

        # Change the workspace and push a new generation.
        app_file = rd.repo / "app.py"
        app_file.write_text(
            app_file.read_text(encoding="utf-8") + "\n# generation two\n",
            encoding="utf-8",
        )
        second = local_push(
            rd,
            ag_session_id="ag-gen",
            execution_id="exec-2",
            event_id="evt-2",
            stage="pre_commit",
        )
        assert second.status_code == 200
        task2 = second.json()
        assert task2["generation"] == 2
        assert task2["task_id"] != task1["task_id"]
        assert task2["snapshot_hash"] != task1["snapshot_hash"]

        flow = perform_oauth_flow(rd)
        token = flow["access_token"]
        ws = str(rd.repo)

        # Submitting a verdict for the superseded task is rejected, never PASS.
        submit_old = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task1["task_id"],
                "snapshot_hash": task1["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "old generation verdict",
                "advice_for_ag": "should not be accepted",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert submit_old["ok"] is False
        assert submit_old["accepted"] is False
        assert submit_old["verdict"] != "PASS"
        assert submit_old["error_code"] in ("GENERATION_STALE", "TASK_STALE")

        package_old = mcp_call(
            rd,
            token,
            "get_review_package",
            {"task_id": task1["task_id"]},
        )
        assert package_old["ok"] is False
        assert package_old["error_code"] in ("GENERATION_STALE", "TASK_STALE")
        assert "rendered_text" not in package_old

        # Local advisor_pull with old task_id or old execution explicitly reports STALE.
        pull_old_task = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": ws,
                "ag_session_id": "ag-gen",
                "execution_id": "exec-1",
                "task_id": task1["task_id"],
            },
        )
        assert pull_old_task.status_code == 200
        old_pull_data = pull_old_task.json()
        assert old_pull_data["is_stale"] is True
        assert old_pull_data["verdict"] == "STALE"
        assert old_pull_data["has_verdict"] is False
        assert old_pull_data["error_code"] == "GENERATION_STALE"

        pull_old_exec = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": ws,
                "ag_session_id": "ag-gen",
                "execution_id": "exec-1",
            },
        )
        assert pull_old_exec.status_code == 200
        old_exec_data = pull_old_exec.json()
        assert old_exec_data["task_id"] is None
        assert old_exec_data["message"] == "NO_MATCHING_TASK"
        assert old_exec_data["verdict"] != "PASS"

        # The current generation can be reviewed and pulled successfully.
        package_new = mcp_call(
            rd,
            token,
            "get_review_package",
            {"task_id": task2["task_id"]},
        )
        assert package_new["ok"] is True
        assert package_new["snapshot_hash"] == task2["snapshot_hash"]
        submitted = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task2["task_id"],
                "snapshot_hash": task2["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "Current generation approved",
                "advice_for_ag": "Go ahead",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert submitted["ok"] is True
        assert submitted["verdict"] == "PASS"

        pull_new = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": ws,
                "ag_session_id": "ag-gen",
                "execution_id": "exec-2",
                "task_id": task2["task_id"],
            },
        )
        assert pull_new.status_code == 200
        new_pull_data = pull_new.json()
        assert new_pull_data["ok"] is True
        assert new_pull_data["verdict"] == "PASS"
        assert new_pull_data["is_stale"] is False

        # Same task with the wrong execution_id cannot receive the verdict.
        pull_wrong_exec = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": ws,
                "ag_session_id": "ag-gen",
                "execution_id": "exec-1",
                "task_id": task2["task_id"],
            },
        )
        assert pull_wrong_exec.status_code == 200
        wrong_exec_data = pull_wrong_exec.json()
        assert wrong_exec_data["verdict"] == "STALE"
        assert wrong_exec_data["is_stale"] is True
        assert wrong_exec_data["error_code"] == "EXECUTION_ID_MISMATCH"

        # Explicit GENERATION_STALE from the validator when session generation advances
        # without rewriting the still-pending task.
        app_file.write_text(
            app_file.read_text(encoding="utf-8") + "\n# generation three\n",
            encoding="utf-8",
        )
        third = local_push(
            rd,
            ag_session_id="ag-gen",
            execution_id="exec-3",
            event_id="evt-3",
        )
        assert third.status_code == 200
        task3 = third.json()
        assert task3["generation"] == 3
        with rd.daemon.op_lock:
            session = rd.daemon.db.get_session_by_ag("ag-gen")
            rd.daemon.db.update_session_fields(
                session["advisor_session_id"],
                expected_version=int(session["version"]),
                current_generation=4,
            )
        stale_submit = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task3["task_id"],
                "snapshot_hash": task3["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "stale generation check",
                "advice_for_ag": "must not pass",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert stale_submit["ok"] is False
        assert stale_submit["accepted"] is False
        assert stale_submit["verdict"] != "PASS"
        assert stale_submit["error_code"] == "GENERATION_STALE"
        assert stale_submit["is_stale"] is True


# ---------------------------------------------------------------------------
# 8. Drifted snapshot_hash is rejected on submit, pull and package retrieval
# ---------------------------------------------------------------------------
def test_drifted_snapshot_hash_blocked_on_submit_pull_and_package(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        app_file = rd.repo / "app.py"
        ws = str(rd.repo)

        # Task 1 at snapshot A; then modify workspace to snapshot B before verdict.
        push1 = local_push(
            rd,
            ag_session_id="ag-drift",
            execution_id="exec-drift-1",
            event_id="evt-drift-1",
        )
        assert push1.status_code == 200
        task1 = push1.json()
        app_file.write_text(
            app_file.read_text(encoding="utf-8") + "\n# drift after push\n",
            encoding="utf-8",
        )

        flow = perform_oauth_flow(rd)
        token = flow["access_token"]

        stale_submit = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task1["task_id"],
                "snapshot_hash": task1["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "stale verdict attempt",
                "advice_for_ag": "should be rejected",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert stale_submit["ok"] is False
        assert stale_submit["accepted"] is False
        assert stale_submit["verdict"] != "PASS"
        assert stale_submit["is_stale"] is True
        assert stale_submit["error_code"] in (
            "SNAPSHOT_STALE",
            "SNAPSHOT_HASH_MISMATCH_AND_STALE",
            "SNAPSHOT_HASH_MISMATCH",
        )
        assert "app.py" in stale_submit.get("drifted_files", [])

        # Task 2 at snapshot B passes while fresh, then workspace drifts to C.
        push2 = local_push(
            rd,
            ag_session_id="ag-drift",
            execution_id="exec-drift-2",
            event_id="evt-drift-2",
        )
        assert push2.status_code == 200
        task2 = push2.json()
        assert task2["generation"] == 2
        package2 = mcp_call(rd, token, "get_review_package", {"task_id": task2["task_id"]})
        assert package2["ok"] is True
        submit2 = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": task2["task_id"],
                "snapshot_hash": task2["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "Fresh snapshot approved",
                "advice_for_ag": "Proceed with caution",
                "issues": [],
                "user_confirmed": True,
            },
        )
        assert submit2["ok"] is True
        assert submit2["verdict"] == "PASS"

        app_file.write_text(
            app_file.read_text(encoding="utf-8") + "\n# drift after ready\n",
            encoding="utf-8",
        )
        pull_drift = api_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": ws,
                "ag_session_id": "ag-drift",
                "execution_id": "exec-drift-2",
                "task_id": task2["task_id"],
            },
        )
        assert pull_drift.status_code == 200
        drift_data = pull_drift.json()
        assert drift_data["verdict"] == "STALE"
        assert drift_data["is_stale"] is True
        assert drift_data["has_verdict"] is False
        assert "app.py" in drift_data["drifted_files"]
        assert "Fresh snapshot approved" not in json.dumps(drift_data)

        status_after_drift = api_post(
            rd,
            "/api/mcp/advisor_status",
            {"workspace_path": ws, "ag_session_id": "ag-drift"},
        )
        assert status_after_drift.status_code == 200
        assert status_after_drift.json()["has_valid_pass"] is False

        # Task 3 at snapshot C; drift before get_review_package forcibly returns STALE.
        push3 = local_push(
            rd,
            ag_session_id="ag-drift",
            execution_id="exec-drift-3",
            event_id="evt-drift-3",
        )
        assert push3.status_code == 200
        task3 = push3.json()
        assert task3["generation"] == 3
        app_file.write_text(
            app_file.read_text(encoding="utf-8") + "\n# drift before package\n",
            encoding="utf-8",
        )
        package_drift = mcp_call(
            rd,
            token,
            "get_review_package",
            {"task_id": task3["task_id"]},
        )
        assert package_drift["ok"] is False
        assert package_drift["error_code"] in (
            "SNAPSHOT_STALE",
            "SNAPSHOT_HASH_MISMATCH_AND_STALE",
        )
        assert "rendered_text" not in package_drift


# ---------------------------------------------------------------------------
# 9. Real Stdio subprocess calls all 6 Antigravity tools (+ offline behavior)
# ---------------------------------------------------------------------------
def _stdio_params(rd: RunningDaemon, runtime_path: Path | None = None) -> StdioServerParameters:
    env = dict(os.environ)
    env.pop("AG_ADVISOR_HOME", None)
    env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime_path or (rd.home / "runtime.json"))
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(PROJECT_ROOT)
        if not existing_pythonpath
        else str(PROJECT_ROOT) + os.pathsep + existing_pythonpath
    )
    return StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_ROOT / "mcp_bridge" / "server.py")],
        env=env,
        cwd=str(PROJECT_ROOT),
    )


def test_real_stdio_bridge_all_six_tools_and_offline_timeout(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        ws = str(rd.repo)
        params = _stdio_params(rd)

        async def _phase_one() -> dict[str, Any]:
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    names = [tool.name for tool in listed.tools]

                    async def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
                        result = await session.call_tool(name, args)
                        is_error, data = _parse_tool_result(result)
                        assert not is_error, f"tool {name} returned error: {data}"
                        return data

                    push = await call(
                        "advisor_push",
                        {
                            "workspace_path": ws,
                            "ag_session_id": "ag-session-1",
                            "execution_id": "exec-1",
                            "event_id": "evt-1",
                            "stage": "pre_commit",
                            "intent": "Bridge push test",
                            "question": "Any issue?",
                            "changed_files": ["app.py"],
                        },
                    )
                    replay = await call(
                        "advisor_push",
                        {
                            "workspace_path": ws,
                            "ag_session_id": "ag-session-1",
                            "execution_id": "exec-1",
                            "event_id": "evt-1",
                            "stage": "pre_commit",
                            "intent": "Bridge push test",
                            "question": "Any issue?",
                            "changed_files": ["app.py"],
                        },
                    )
                    mem_upsert = await call(
                        "advisor_memory",
                        {
                            "workspace_path": ws,
                            "action": "upsert",
                            "category": "decision",
                            "title": "Use Streamable HTTP",
                            "content": "Remote MCP must use Streamable HTTP and never SSE.",
                        },
                    )
                    mem_list = await call(
                        "advisor_memory",
                        {
                            "workspace_path": ws,
                            "action": "list",
                            "category": "decision",
                        },
                    )
                    status = await call(
                        "advisor_status",
                        {"workspace_path": ws, "ag_session_id": "ag-session-1"},
                    )
                    report = await call(
                        "advisor_report_error",
                        {
                            "workspace_path": ws,
                            "ag_session_id": "ag-session-1",
                            "execution_id": "exec-err",
                            "event_id": "evt-err",
                            "error_type": "TEST_FAILED",
                            "error_summary": "tests failed with exit code 1",
                            "logs_excerpt": "AssertionError: expected 1 == 2",
                        },
                    )
                    fork = await call(
                        "advisor_fork_session",
                        {
                            "workspace_path": ws,
                            "source_ag_session_id": "ag-session-1",
                            "target_ag_session_id": "ag-session-2",
                            "handoff_goal": "Continue fixing tests",
                        },
                    )
                    pending_pull = await call(
                        "advisor_pull",
                        {
                            "workspace_path": ws,
                            "ag_session_id": "ag-session-1",
                            "execution_id": "exec-err",
                            "task_id": report["task_id"],
                        },
                    )
                    return {
                        "names": names,
                        "push": push,
                        "replay": replay,
                        "mem_upsert": mem_upsert,
                        "mem_list": mem_list,
                        "status": status,
                        "report": report,
                        "fork": fork,
                        "pending_pull": pending_pull,
                    }

        phase1 = asyncio.run(_phase_one())
        expected_tools = {
            "advisor_push",
            "advisor_pull",
            "advisor_shadow_push",
            "advisor_report_error",
            "advisor_fork_session",
            "advisor_memory",
            "advisor_loop_op",
            "advisor_control",
            "advisor_status",
            "advisor_open_panel",
            "advisor_app_action",
            "advisor_fact_gate",
            "advisor_sync_planning",
            # REQ-010 Gemini lead bridge tools.
            "propose_ag_directive",
            "get_boss_facts",
            "advisor_message_op",
            "advisor_memory_doc",
            "advisor_lead_command",
        }
        assert len(phase1["names"]) == 18
        assert set(phase1["names"]) == expected_tools

        push_data = phase1["push"]
        assert push_data["ok"] is True
        assert push_data["task_id"]
        assert push_data["snapshot_hash"]
        assert push_data["generation"] == 1

        replay_data = phase1["replay"]
        assert replay_data["ok"] is True
        assert replay_data["task_id"] == push_data["task_id"]
        assert replay_data["generation"] == 1
        assert replay_data.get("idempotent") is True

        assert phase1["mem_upsert"]["ok"] is True
        assert "Use Streamable HTTP" in json.dumps(phase1["mem_upsert"])
        assert phase1["mem_list"]["ok"] is True
        assert any(
            item.get("title") == "Use Streamable HTTP"
            for item in phase1["mem_list"].get("memories", [])
        )

        status_data = phase1["status"]
        assert status_data["ok"] is True
        assert status_data["has_valid_pass"] is False
        assert status_data["pending_count"] >= 1
        assert status_data["snapshot_hash"] == push_data["snapshot_hash"]

        report_data = phase1["report"]
        assert report_data["ok"] is True
        assert report_data["task_id"]
        assert report_data["task_id"] != push_data["task_id"]
        assert report_data["generation"] == 2
        assert report_data.get("error_type") == "TEST_FAILED"

        fork_data = phase1["fork"]
        assert fork_data["ok"] is True
        assert fork_data["fork_snapshot_id"].startswith("fork_")
        assert set(fork_data["snapshot"]["payload"].keys()) == SIX_FORK_FIELDS
        assert fork_data["target_session"]["parent_ag_session_id"] == "ag-session-1"

        pending_pull = phase1["pending_pull"]
        assert pending_pull["ok"] is True
        assert pending_pull["pending"] is True
        assert pending_pull["has_verdict"] is False
        assert pending_pull["is_stale"] is False

        # Submit a valid verdict through the remote Streamable HTTP MCP tool.
        flow = perform_oauth_flow(rd)
        token = flow["access_token"]
        package = mcp_call(
            rd,
            token,
            "get_review_package",
            {"task_id": report_data["task_id"]},
        )
        assert package["ok"] is True
        submit = mcp_call(
            rd,
            token,
            "submit_verdict",
            {
                "task_id": report_data["task_id"],
                "snapshot_hash": report_data["snapshot_hash"],
                "verdict": "WARN",
                "summary_one_line": "Test failure needs a targeted fix",
                "advice_for_ag": "Fix the assertion mismatch and re-run tests",
                "issues": [
                    {
                        "severity": "medium",
                        "file": "app.py",
                        "line": 5,
                        "message": "Test expectation mismatch",
                        "suggestion": "Update implementation or test",
                    }
                ],
                "user_confirmed": True,
            },
        )
        assert submit["ok"] is True
        assert submit["verdict"] == "WARN"

        # Second bridge subprocess pulls the WARN verdict and updates status.
        async def _phase_two() -> tuple[dict[str, Any], dict[str, Any]]:
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    pull_result = await session.call_tool(
                        "advisor_pull",
                        {
                            "workspace_path": ws,
                            "ag_session_id": "ag-session-1",
                            "execution_id": "exec-err",
                            "task_id": report_data["task_id"],
                        },
                    )
                    status_result = await session.call_tool(
                        "advisor_status",
                        {"workspace_path": ws, "ag_session_id": "ag-session-1"},
                    )
                    _, pull_payload = _parse_tool_result(pull_result)
                    _, status_payload = _parse_tool_result(status_result)
                    return pull_payload, status_payload

        pull_payload, status_after = asyncio.run(_phase_two())
        assert pull_payload["ok"] is True
        assert pull_payload["verdict"] == "WARN"
        assert pull_payload["is_stale"] is False
        assert pull_payload["summary_one_line"] == "Test failure needs a targeted fix"
        assert pull_payload["user_confirmed"] is True
        assert pull_payload["issues"][0]["message"] == "Test expectation mismatch"
        # WARN is not a valid PASS green light.
        assert status_after["ok"] is True
        assert status_after["has_valid_pass"] is False

        # Offline daemon (dead local port) returns ADVISOR_DAEMON_OFFLINE within 2s.
        closed_port = free_port()
        offline_runtime = rd.tmp_path / "offline_runtime.json"
        offline_runtime.write_text(
            json.dumps(
                {
                    "protocol_version": 1,
                    "host": "127.0.0.1",
                    "local_port": closed_port,
                    "remote_port": rd.remote_port,
                    "local_token": "0" * 64,
                }
            ),
            encoding="utf-8",
        )
        offline_params = _stdio_params(rd, runtime_path=offline_runtime)

        async def _offline_call() -> tuple[dict[str, Any], float]:
            started = time.monotonic()
            async with stdio_client(offline_params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        "advisor_status",
                        {"workspace_path": ws, "ag_session_id": "ag-session-1"},
                    )
                    _, payload = _parse_tool_result(result)
                    return payload, time.monotonic() - started

        offline_payload, elapsed = asyncio.run(_offline_call())
        assert offline_payload == {"ok": False, "error": "ADVISOR_DAEMON_OFFLINE"}
        assert elapsed < 2.5


# ---------------------------------------------------------------------------
# 10. Tunnel manager refuses local port forever and supports fake providers
# ---------------------------------------------------------------------------
def test_tunnel_manager_port_guards_and_fake_providers():
    local_port = 28799
    remote_port = 28800

    tm = TunnelManager(
        local_port=local_port,
        remote_port=remote_port,
        which=lambda _name: None,
    )
    with pytest.raises(TunnelError) as forbid_local:
        tm.validate_tunnel_port(local_port)
    assert forbid_local.value.code == "FORBIDDEN_TUNNEL_TARGET"
    with pytest.raises(TunnelError) as forbid_other:
        tm.validate_tunnel_port(29222)
    assert forbid_other.value.code == "INVALID_TUNNEL_TARGET"
    tm.validate_tunnel_port(remote_port)

    status = tm.status()
    assert status["running"] is False
    assert status["available"] is False
    assert status["target_url"] == f"http://127.0.0.1:{remote_port}"
    assert str(local_port) not in status["target_url"]

    with pytest.raises(TunnelNotInstalledError) as not_installed:
        tm.start()
    assert not_installed.value.code == "TUNNEL_NOT_INSTALLED"

    # Fake tailscale provider: only remote port is ever targeted.
    tailscale_calls: list[list[str]] = []

    def fake_runner(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        tailscale_calls.append(list(cmd))
        args = cmd[1:]
        if args == ["funnel", "--bg", str(remote_port)]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if args == ["status", "--json"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"Self": {"DNSName": "demo.tailnet.ts.net."}}),
                stderr="",
            )
        if args == ["funnel", "off"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected tailscale call: {cmd}")

    tailscale_tm = TunnelManager(
        local_port=local_port,
        remote_port=remote_port,
        which=lambda name: "/fake/tailscale" if name == "tailscale" else None,
        runner=fake_runner,
    )
    started = tailscale_tm.start()
    assert started["running"] is True
    assert started["provider"] == "tailscale"
    assert started["public_url"] == "https://demo.tailnet.ts.net"
    assert started["target_url"] == f"http://127.0.0.1:{remote_port}"
    flattened_calls = [" ".join(call) for call in tailscale_calls]
    assert any(str(remote_port) in call for call in flattened_calls)
    assert all(str(local_port) not in call for call in flattened_calls)
    assert any("funnel --bg" in call for call in flattened_calls)
    stopped = tailscale_tm.stop()
    assert stopped["running"] is False
    assert ["funnel", "off"] in [call[1:] for call in tailscale_calls]

    # Fake cloudflared provider: reports trycloudflare URL and stops cleanly.
    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = io.StringIO(
                "INF starting connector\n"
                "INF https://demo-test.trycloudflare.com ready\n"
            )
            self.stderr = io.StringIO("")
            self.terminated = False
            self.killed = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            self.killed = True
            self.terminated = True

    cloudflared_cmds: list[list[str]] = []
    fake_processes: list[FakeProcess] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProcess:
        cloudflared_cmds.append(list(cmd))
        proc = FakeProcess()
        fake_processes.append(proc)
        return proc

    cloudflared_tm = TunnelManager(
        local_port=local_port,
        remote_port=remote_port,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=fake_popen,
        start_timeout=2.0,
        verify_timeout=1.0,
        public_url_probe=lambda _url, _timeout: (True, "ok"),
        proxy_detector=lambda: ProxyConfig(source="direct"),
        proxy_watch_interval=0.0,
    )
    cf_started = cloudflared_tm.start()
    assert cf_started["running"] is True
    assert cf_started["provider"] == "cloudflared"
    assert cf_started["public_url"] == "https://demo-test.trycloudflare.com"
    assert cloudflared_cmds
    cf_cmd = cloudflared_cmds[0]
    assert "tunnel" in cf_cmd and "--url" in cf_cmd
    assert "--protocol" in cf_cmd and "http2" in cf_cmd
    assert f"http://127.0.0.1:{remote_port}" in cf_cmd
    assert all(str(local_port) not in part for part in cf_cmd)
    cf_stopped = cloudflared_tm.stop()
    assert cf_stopped["running"] is False
    assert fake_processes[0].terminated is True


def test_tunnel_manager_never_reports_unreachable_public_url():
    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = io.StringIO(
                "INF starting connector\n"
                "INF https://dead-host.trycloudflare.com ready\n"
            )
            self.stderr = io.StringIO("")
            self.terminated = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            self.terminated = True

    fake_processes: list[FakeProcess] = []
    probe_calls: list[str] = []

    def fake_popen(_cmd: list[str], **kwargs: Any) -> FakeProcess:
        proc = FakeProcess()
        fake_processes.append(proc)
        return proc

    def failing_probe(url: str, _timeout: float) -> tuple[bool, str]:
        probe_calls.append(url)
        return False, "NXDOMAIN: name does not resolve"

    tm = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=fake_popen,
        start_timeout=2.0,
        verify_timeout=0.2,
        public_url_probe=failing_probe,
    )
    with pytest.raises(TunnelError) as exc_info:
        tm.start()
    assert exc_info.value.code == "TUNNEL_START_FAILED"
    assert "not reachable" in str(exc_info.value)
    assert "NXDOMAIN" in str(exc_info.value)
    assert probe_calls == ["https://dead-host.trycloudflare.com"]
    assert fake_processes and fake_processes[0].terminated is True
    status = tm.status()
    assert status["running"] is False
    assert status["public_url"] is None
    assert status["last_error"] and "not reachable" in status["last_error"]


def test_proxy_detection_normalization_and_sanitization(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "daemon.tunnel_manager._read_windows_system_proxy",
        lambda: (None, None, None, None),
    )
    direct = detect_system_proxy({})
    assert direct.source == "direct"
    assert direct.summary() == {"url": None, "source": "direct"}

    cfg = detect_system_proxy(
        {
            "HTTPS_PROXY": "127.0.0.1:7897",
            "HTTP_PROXY": "http://127.0.0.1:7898",
            "NO_PROXY": "localhost; .internal,127.*",
        }
    )
    assert cfg.source == "env:HTTPS_PROXY"
    assert cfg.https_url == "http://127.0.0.1:7897"
    assert cfg.http_url == "http://127.0.0.1:7898"
    assert cfg.no_proxy == "localhost,.internal"
    child = cfg.child_env(
        {
            "PATH": "C:/bin",
            "https_proxy": "http://127.0.0.1:1",
            "ALL_PROXY": "socks5://127.0.0.1:2",
            "NO_PROXY": "old.example",
        }
    )
    assert child["PATH"] == "C:/bin"
    assert child["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert child["HTTP_PROXY"] == "http://127.0.0.1:7898"
    assert "ALL_PROXY" not in child
    assert "old.example" not in child["NO_PROXY"]
    assert {"localhost", "127.0.0.1", "::1"}.issubset(set(child["NO_PROXY"].split(",")))
    if os.name == "nt":
        assert "https_proxy" not in child
    else:
        assert child["https_proxy"] == child["HTTPS_PROXY"]

    secret_cfg = ProxyConfig(
        https_url="http://user:super-secret@127.0.0.1:7897/path",
        source="env:HTTPS_PROXY",
    )
    summary = secret_cfg.summary()
    assert summary == {"url": "http://127.0.0.1:7897", "source": "env:HTTPS_PROXY"}
    assert "secret" not in json.dumps(summary)
    assert secret_cfg.probe_proxy_map() == {
        "https": "http://user:super-secret@127.0.0.1:7897"
    }

    socks = detect_system_proxy({"ALL_PROXY": "socks5://127.0.0.1:1080"})
    assert socks.source == "env:ALL_PROXY"
    assert socks.all_url == "socks5://127.0.0.1:1080"
    assert socks.probe_proxy_map() == {}
    socks_env = socks.child_env({})
    assert socks_env["HTTP_PROXY"] == "socks5://127.0.0.1:1080"
    assert socks_env["HTTPS_PROXY"] == "socks5://127.0.0.1:1080"
    assert socks_env["ALL_PROXY"] == "socks5://127.0.0.1:1080"

    http_url, https_url, all_url, no_proxy = _parse_windows_proxy_values(
        "127.0.0.1:7897", "localhost;127.*;10.*;*.internal;<local>"
    )
    assert http_url == "http://127.0.0.1:7897"
    assert https_url == "http://127.0.0.1:7897"
    assert all_url is None
    assert no_proxy == "localhost,.internal"
    http2, https2, all2, _ = _parse_windows_proxy_values(
        "http=127.0.0.1:7897;https=127.0.0.1:7898;socks=127.0.0.1:7899"
    )
    assert http2 == "http://127.0.0.1:7897"
    assert https2 == "http://127.0.0.1:7898"
    assert all2 is None
    socks_http, socks_https, socks_all, _ = _parse_windows_proxy_values(
        "socks=127.0.0.1:7891"
    )
    assert (socks_http, socks_https, socks_all) == (
        None,
        None,
        "socks5://127.0.0.1:7891",
    )

    monkeypatch.setattr(
        "daemon.tunnel_manager._read_windows_system_proxy",
        lambda: (
            "http://127.0.0.1:7897",
            "http://127.0.0.1:7897",
            None,
            "localhost,.local",
        ),
    )
    sys_cfg = detect_system_proxy({})
    assert sys_cfg.source == "windows_system_proxy"
    assert sys_cfg.https_url == "http://127.0.0.1:7897"
    assert sys_cfg.no_proxy == "localhost,.local"


def test_default_public_url_probe_follows_detected_proxy(monkeypatch: pytest.MonkeyPatch):
    captured_proxies: list[dict[str, str]] = []

    class FakeResponse:
        status = 200

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

        def read(self, _count: int) -> bytes:
            return json.dumps(
                {"resource": "https://probe-test.trycloudflare.com/mcp"}
            ).encode("utf-8")

    class FakeOpener:
        def open(self, _request: Any, timeout: float | None = None) -> FakeResponse:
            return FakeResponse()

    def fake_build_opener(handler: Any) -> FakeOpener:
        captured_proxies.append(dict(handler.proxies))
        return FakeOpener()

    configs = iter(
        [
            ProxyConfig(
                https_url="http://127.0.0.1:7897",
                source="windows_system_proxy",
            ),
            ProxyConfig(source="direct"),
        ]
    )
    monkeypatch.setattr(
        "daemon.tunnel_manager.detect_system_proxy", lambda: next(configs)
    )
    monkeypatch.setattr("urllib.request.build_opener", fake_build_opener)

    ok, detail = _default_public_url_probe(
        "https://probe-test.trycloudflare.com", 1.0
    )
    assert ok is True and detail == "ok"
    ok2, detail2 = _default_public_url_probe(
        "https://probe-test.trycloudflare.com", 1.0
    )
    assert ok2 is True and detail2 == "ok"
    assert captured_proxies == [{"https": "http://127.0.0.1:7897"}, {}]


def test_tunnel_manager_passes_detected_proxy_to_cloudflared():
    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = io.StringIO(
                "INF starting connector\n"
                "INF https://proxy-pass.trycloudflare.com ready\n"
            )
            self.stderr = io.StringIO("")
            self.terminated = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            self.terminated = True

    captured_envs: list[dict[str, str]] = []

    def fake_popen(
        _cmd: list[str], *, env: dict[str, str] | None = None
    ) -> FakeProcess:
        captured_envs.append(dict(env or {}))
        return FakeProcess()

    proxy = ProxyConfig(
        http_url="http://user:pw@127.0.0.1:7897",
        https_url="http://user:pw@127.0.0.1:7897",
        no_proxy="localhost;<local>;127.*",
        source="windows_system_proxy",
    )
    tm = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=fake_popen,
        start_timeout=1.0,
        verify_timeout=0.2,
        public_url_probe=lambda _url, _timeout: (True, "ok"),
        proxy_detector=lambda: proxy,
        proxy_watch_interval=0.0,
    )
    started = tm.start()
    assert started["running"] is True
    assert captured_envs
    env = captured_envs[0]
    assert env["HTTPS_PROXY"] == "http://user:pw@127.0.0.1:7897"
    assert env["HTTP_PROXY"] == "http://user:pw@127.0.0.1:7897"
    assert {"localhost", "127.0.0.1", "::1"}.issubset(
        set(env["NO_PROXY"].split(","))
    )
    assert started["proxy"] == {
        "url": "http://127.0.0.1:7897",
        "source": "windows_system_proxy",
    }
    assert "pw" not in json.dumps(started["proxy"])
    stopped = tm.stop()
    assert stopped["running"] is False


def test_tunnel_manager_auto_restarts_cloudflared_on_proxy_change():
    class FakeProcess:
        def __init__(self, url: str) -> None:
            self.stdout = io.StringIO(
                f"INF starting connector\nINF {url} ready\n"
            )
            self.stderr = io.StringIO("")
            self.terminated = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            self.terminated = True

    state = {
        "proxy": ProxyConfig(
            http_url="http://127.0.0.1:7897",
            https_url="http://127.0.0.1:7897",
            source="windows_system_proxy",
        )
    }
    urls = iter(
        [
            "https://proxy-one.trycloudflare.com",
            "https://proxy-two.trycloudflare.com",
        ]
    )
    envs: list[dict[str, str]] = []
    processes: list[FakeProcess] = []

    def fake_popen(
        _cmd: list[str], *, env: dict[str, str] | None = None
    ) -> FakeProcess:
        envs.append(dict(env or {}))
        proc = FakeProcess(next(urls))
        processes.append(proc)
        return proc

    events: list[dict[str, Any]] = []
    tm = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=fake_popen,
        start_timeout=2.0,
        verify_timeout=0.5,
        public_url_probe=lambda _url, _timeout: (True, "ok"),
        proxy_detector=lambda: state["proxy"],
        proxy_watch_interval=0.05,
        state_callback=events.append,
    )
    started = tm.start()
    assert started["public_url"] == "https://proxy-one.trycloudflare.com"
    assert envs[0]["HTTPS_PROXY"] == "http://127.0.0.1:7897"

    state["proxy"] = ProxyConfig(
        http_url="http://127.0.0.1:7898",
        https_url="http://127.0.0.1:7898",
        source="windows_system_proxy",
    )
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and not events:
        time.sleep(0.02)
    assert len(processes) >= 2
    assert processes[0].terminated is True
    assert envs[1]["HTTPS_PROXY"] == "http://127.0.0.1:7898"
    assert events, "expected state callback after automatic proxy restart"
    latest = events[-1]
    assert latest["running"] is True
    assert latest["public_url"] == "https://proxy-two.trycloudflare.com"
    assert latest["proxy"] == {
        "url": "http://127.0.0.1:7898",
        "source": "windows_system_proxy",
    }
    status = tm.status()
    assert status["running"] is True
    assert status["public_url"] == "https://proxy-two.trycloudflare.com"
    assert status["proxy"]["url"] == "http://127.0.0.1:7898"
    stopped = tm.stop()
    assert stopped["running"] is False
    assert processes[-1].terminated is True


def test_tunnel_manager_proxy_restart_failure_is_reported_and_stops_watcher():
    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = io.StringIO(
                "INF starting connector\n"
                "INF https://proxy-fail-one.trycloudflare.com ready\n"
            )
            self.stderr = io.StringIO("")
            self.terminated = False

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            self.terminated = True

    state = {
        "proxy": ProxyConfig(
            https_url="http://127.0.0.1:7897",
            source="windows_system_proxy",
        )
    }
    attempts = 0

    def fake_popen(
        _cmd: list[str], *, env: dict[str, str] | None = None
    ) -> FakeProcess:
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            raise OSError("proxy port closed")
        return FakeProcess()

    events: list[dict[str, Any]] = []
    tm = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=fake_popen,
        start_timeout=2.0,
        verify_timeout=0.5,
        public_url_probe=lambda _url, _timeout: (True, "ok"),
        proxy_detector=lambda: state["proxy"],
        proxy_watch_interval=0.05,
        state_callback=events.append,
    )
    tm.start()
    state["proxy"] = ProxyConfig(
        https_url="http://127.0.0.1:7899",
        source="windows_system_proxy",
    )
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and not events:
        time.sleep(0.02)
    assert attempts == 2
    assert events and events[-1]["running"] is False
    assert events[-1]["public_url"] is None
    assert "auto-restart failed" in (events[-1]["last_error"] or "")
    status = tm.status()
    assert status["running"] is False
    assert status["public_url"] is None
    assert "auto-restart failed" in (status["last_error"] or "")
    time.sleep(0.15)
    assert attempts == 2
    tm.stop()


def test_tunnel_manager_configured_provider_is_strict():
    launched: list[list[str]] = []

    def unexpected_popen(cmd: list[str], **kwargs: Any) -> Any:
        launched.append(list(cmd))
        raise AssertionError("cloudflared must not launch when tailscale is configured")

    tm_tailscale = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/cloudflared" if name == "cloudflared" else None,
        popen_factory=unexpected_popen,
        preferred="tailscale",
    )
    assert tm_tailscale.status()["configured_provider"] == "tailscale"
    assert tm_tailscale.status()["available"] is False
    with pytest.raises(TunnelNotInstalledError) as exc_tailscale:
        tm_tailscale.start()
    assert exc_tailscale.value.code == "TUNNEL_NOT_INSTALLED"
    assert "tailscale" in str(exc_tailscale.value)
    assert launched == []

    tailscale_calls: list[list[str]] = []

    def fake_runner(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        tailscale_calls.append(list(cmd))
        raise AssertionError("tailscale must not run when cloudflared is configured")

    tm_cloudflared = TunnelManager(
        local_port=28799,
        remote_port=28800,
        which=lambda name: "/fake/tailscale" if name == "tailscale" else None,
        runner=fake_runner,
        preferred="cloudflared",
    )
    assert tm_cloudflared.status()["configured_provider"] == "cloudflared"
    assert tm_cloudflared.status()["available"] is False
    with pytest.raises(TunnelNotInstalledError) as exc_cloudflared:
        tm_cloudflared.start()
    assert exc_cloudflared.value.code == "TUNNEL_NOT_INSTALLED"
    assert "cloudflared" in str(exc_cloudflared.value)
    assert tailscale_calls == []


def test_daemon_uses_configured_tunnel_provider(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    home = (tmp_path / "home").resolve()
    home.mkdir()
    config = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(repo)],
            "db_path": str(home / "advisor.sqlite3"),
            "local_port": 28799,
            "remote_port": 28800,
            "tunnel_provider": "tailscale",
        }
    )
    daemon = AdvisorDaemon(config, home_dir=str(home))
    try:
        assert daemon.tunnel_manager._preferred == "tailscale"
        assert daemon.tunnel_manager.status()["configured_provider"] == "tailscale"
    finally:
        daemon.db.close()


def test_daemon_tunnel_proxy_auto_state_emits_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with running_daemon(tmp_path) as rd:
        logged: list[tuple[Any, ...]] = []
        events: list[tuple[str, Any]] = []

        def fake_log(
            workspace_id: str,
            log_type: str,
            title: str,
            detail: Any = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            logged.append((workspace_id, log_type, title, detail))
            return {}

        def fake_emit(event_type: str, payload: Any = None, **_kwargs: Any) -> None:
            events.append((event_type, payload))

        monkeypatch.setattr(rd.daemon, "log", fake_log)
        monkeypatch.setattr(rd.daemon, "emit_event", fake_emit)
        rd.daemon._on_tunnel_auto_state(
            {
                "running": True,
                "provider": "cloudflared",
                "public_url": "https://auto-new.trycloudflare.com",
                "remote_port": rd.remote_port,
                "proxy": {
                    "url": "http://127.0.0.1:7898",
                    "source": "windows_system_proxy",
                },
                "last_error": None,
            }
        )
        assert events and events[0][0] == "tunnel_state_changed"
        payload = events[0][1]
        assert payload["auto_restarted"] is True
        assert payload["running"] is True
        assert payload["provider"] == "cloudflared"
        assert payload["remote_mcp_url"] == "https://auto-new.trycloudflare.com/mcp"
        assert payload["proxy"]["url"] == "http://127.0.0.1:7898"
        assert payload["error"] is None
        assert logged and logged[0][1] == "remote_call"
        assert "auto-restarted" in logged[0][2]

        events.clear()
        logged.clear()
        rd.daemon._on_tunnel_auto_state(
            {
                "running": False,
                "provider": None,
                "public_url": None,
                "remote_port": rd.remote_port,
                "proxy": {"url": None, "source": "direct"},
                "last_error": "tunnel auto-restart failed after proxy change: refused",
            }
        )
        assert events and events[0][0] == "tunnel_state_changed"
        payload = events[0][1]
        assert payload["running"] is False
        assert payload["public_url"] is None
        assert payload["remote_mcp_url"] is None
        assert payload["auto_restarted"] is True
        assert "refused" in (payload["error"] or "")
        assert logged and "failed" in logged[0][2]


def test_admin_console_endpoints_workspaces_tunnel_logs_and_bind(tmp_path: Path):
    with running_daemon(tmp_path) as rd:
        # PIN endpoint and reset.
        pin_resp = api_get(rd, "/api/remote/pin")
        assert pin_resp.status_code == 200
        old_pin = pin_resp.json()["pin"]
        assert len(old_pin) == 6 and old_pin.isdigit()
        reset = api_post(rd, "/api/remote/pin/reset", {"revoke_tokens": True})
        assert reset.status_code == 200
        new_pin = reset.json()["pin"]
        assert new_pin != old_pin

        # Paused toggle rejects empty payload and persists config.
        bad_pause = api_post(rd, "/api/paused-writes", {})
        assert bad_pause.status_code == 400
        assert bad_pause.json()["error"] in ("INVALID_REQUEST", "REQUEST_REQUIRED")
        pause_on = api_post(rd, "/api/paused-writes", {"paused": True})
        assert pause_on.status_code == 200 and pause_on.json()["paused_writes"] is True
        assert json.loads(rd.config_path.read_text(encoding="utf-8"))["paused_writes"] is True
        pause_off = api_post(
            rd, "/api/paused-writes", {"paused_writes": False}, headers={"Origin": rd.local_url}
        )
        assert pause_off.status_code == 200 and pause_off.json()["paused_writes"] is False

        # Workspace whitelist add/list/duplicate/remove/last-guard + config persistence.
        repo2 = (tmp_path / "repo2").resolve()
        repo2.mkdir()
        added = api_post(rd, "/api/workspaces", {"path": str(repo2)})
        assert added.status_code == 200, added.text
        paths = [item["path"] for item in added.json()["workspaces"]]
        assert str(rd.repo) in paths and str(repo2) in paths
        saved_cfg = json.loads(rd.config_path.read_text(encoding="utf-8"))
        saved_paths = [str(Path(p).resolve()) for p in saved_cfg["allowed_workspaces"]]
        assert str(repo2) in [p.lower() for p in saved_paths] or str(repo2) in saved_paths

        duplicate = api_post(rd, "/api/workspaces", {"path": str(repo2)})
        assert duplicate.status_code == 409
        assert duplicate.json()["error"] == "WORKSPACE_EXISTS"
        relative = api_post(rd, "/api/workspaces", {"path": "relative/path"})
        assert relative.status_code == 400
        assert relative.json()["error"] == "WORKSPACE_PATH_NOT_ABSOLUTE"
        missing_dir = api_post(
            rd, "/api/workspaces", {"path": str((tmp_path / "missing-dir").resolve())}
        )
        assert missing_dir.status_code == 400
        assert missing_dir.json()["error"] == "WORKSPACE_NOT_FOUND"

        removed = api_delete(rd, "/api/workspaces", {"path": str(repo2)})
        assert removed.status_code == 200, removed.text
        remaining_paths = [item["path"] for item in removed.json()["workspaces"]]
        assert str(repo2) not in remaining_paths and str(rd.repo) in remaining_paths
        cannot_remove_last = api_delete(rd, "/api/workspaces", {"path": str(rd.repo)})
        assert cannot_remove_last.status_code == 400
        assert cannot_remove_last.json()["error"] == "CANNOT_REMOVE_LAST_WORKSPACE"

        # Push task to create session/task, then bind Gemini URL and inspect console payloads.
        pushed = local_push(rd, ag_session_id="ag-admin", execution_id="exec-admin")
        assert pushed.status_code == 200
        push_data = pushed.json()
        task_id = push_data["task_id"]
        advisor_session_id = push_data["advisor_session_id"]

        bad_bind = api_post(
            rd,
            f"/api/sessions/{advisor_session_id}/bind-gemini",
            {"gemini_chat_url": "http://evil.example/app/123"},
        )
        assert bad_bind.status_code == 400
        assert bad_bind.json()["error"] == "INVALID_GEMINI_URL"
        valid_url = "https://gemini.google.com/app/abc123"
        good_bind = api_post(
            rd,
            f"/api/sessions/{advisor_session_id}/bind-gemini",
            {"gemini_chat_url": valid_url},
        )
        assert good_bind.status_code == 200, good_bind.text
        assert good_bind.json()["session"]["gemini_chat_url"] == valid_url

        sessions = api_get(rd, "/api/sessions")
        assert sessions.status_code == 200
        sessions_data = sessions.json()
        assert sessions_data["ok"] is True
        matching_sessions = [
            item
            for item in sessions_data["sessions"]
            if item["advisor_session_id"] == advisor_session_id
        ]
        assert len(matching_sessions) == 1
        session_item = matching_sessions[0]
        assert session_item["gemini_chat_url"] == valid_url
        assert session_item["latest_task"]["task_id"] == task_id
        assert session_item["has_valid_pass"] is False

        inbox = api_get(rd, "/api/inbox")
        assert inbox.status_code == 200
        inbox_data = inbox.json()
        assert inbox_data["ok"] is True
        assert any(item["task_id"] == task_id for item in inbox_data["tasks"])

        # Audit logs + TTL cleanup deletes an artificially aged log.
        logs_resp = api_get(rd, "/api/audit/logs", params={"limit": 100})
        assert logs_resp.status_code == 200
        logs_data = logs_resp.json()
        assert logs_data["ok"] is True
        assert logs_data["count"] >= 1
        oldest_log_id = logs_data["logs"][-1]["log_id"]
        con = sqlite3.connect(str(rd.db_path), timeout=5)
        try:
            con.execute(
                "UPDATE process_logs SET created_at = ? WHERE log_id = ?",
                ("2000-01-01T00:00:00+00:00", oldest_log_id),
            )
            con.commit()
        finally:
            con.close()
        cleanup = api_post(rd, "/api/audit/logs/cleanup", {})
        assert cleanup.status_code == 200
        cleanup_data = cleanup.json()
        assert cleanup_data["ok"] is True
        assert cleanup_data["deleted_count"] >= 1
        after_cleanup = api_get(rd, "/api/audit/logs", params={"limit": 500}).json()
        assert all(entry["log_id"] != oldest_log_id for entry in after_cleanup["logs"])

        # Tunnel status/start/stop admin endpoints with no provider installed.
        tunnel_status = api_get(rd, "/api/tunnel/status")
        assert tunnel_status.status_code == 200
        tunnel_data = tunnel_status.json()
        assert tunnel_data["ok"] is True
        assert tunnel_data["tunnel"]["running"] is False
        assert tunnel_data["tunnel"]["available"] is False
        assert tunnel_data["remote_mcp_url"] is None
        assert tunnel_data["tunnel"]["target_url"] == f"http://127.0.0.1:{rd.remote_port}"
        assert str(rd.local_port) not in tunnel_data["tunnel"]["target_url"]
        status_payload = api_get(rd, "/api/status").json()
        assert status_payload["remote_local_mcp_url"] == rd.remote_url + "/mcp"

        start_tunnel = api_post(rd, "/api/tunnel/start", {})
        assert start_tunnel.status_code == 503
        assert start_tunnel.json()["error"] == "TUNNEL_NOT_INSTALLED"
        stop_tunnel = api_post(rd, "/api/tunnel/stop", {})
        assert stop_tunnel.status_code == 200
        assert stop_tunnel.json()["ok"] is True
        assert stop_tunnel.json()["tunnel"]["running"] is False
