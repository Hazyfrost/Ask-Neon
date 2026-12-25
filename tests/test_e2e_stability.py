"""Phase 4 acceptance tests: isolation, fork handoff, crash recovery, TTL, launcher.

Run with:
    python -m pytest tests/test_e2e_stability.py -v -p no:cacheprovider
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import importlib.util
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.contracts import PROTOCOL_VERSION, VerdictType, ReviewState  # noqa: E402
from daemon.main import AdvisorDaemon, create_local_app, create_remote_app  # noqa: E402
from daemon.remote_auth import compute_pkce_challenge  # noqa: E402
from daemon.tunnel_manager import TunnelManager  # noqa: E402
from ui.ws_client import AdvisorWsClient  # noqa: E402

_LAUNCHER_SPEC = importlib.util.spec_from_file_location(
    "advisor_start_launcher",
    PROJECT_ROOT / "scripts" / "start_advisor.py",
)
assert _LAUNCHER_SPEC is not None and _LAUNCHER_SPEC.loader is not None
launcher = importlib.util.module_from_spec(_LAUNCHER_SPEC)
_LAUNCHER_SPEC.loader.exec_module(launcher)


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


def make_repo(base: Path, name: str, marker: str) -> Path:
    repo = (base / name).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init")
    git_run(repo, "config", "user.email", "advisor-e2e@example.com")
    git_run(repo, "config", "user.name", "Advisor E2E")
    git_run(repo, "config", "core.autocrlf", "false")
    (repo / "app.py").write_text(
        f"# {marker}\ndef greet():\n    return \"{marker} original\"\n",
        encoding="utf-8",
    )
    (repo / f"{marker}_only.txt").write_text(
        f"{marker.upper()}_WORKSPACE_MARKER\n",
        encoding="utf-8",
    )
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "initial commit")
    (repo / "app.py").write_text(
        f"# {marker}\n"
        "import os\n"
        f'API_KEY = "sk-proj-{marker}SecretToken0123456789abcdef"\n\n'
        "def greet():\n"
        f'    return "{marker} changed"\n',
        encoding="utf-8",
    )
    return repo


def _headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def http_request(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    json_body: Any | None = None,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 12.0,
) -> httpx.Response:
    merged = _headers(token)
    if headers:
        merged.update(headers)
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        return client.request(
            method,
            f"http://127.0.0.1:{port}{path}",
            headers=merged,
            json=json_body,
            params=params,
        )


def local_get(
    rd: Any, path: str, *, params: dict[str, Any] | None = None
) -> httpx.Response:
    return http_request(
        rd.local_port, "GET", path, token=rd.local_token, params=params
    )


def local_post(rd: Any, path: str, body: Any | None = None) -> httpx.Response:
    return http_request(
        rd.local_port, "POST", path, token=rd.local_token, json_body=body or {}
    )


def wait_until(predicate: Any, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    try:
        return bool(predicate())
    except Exception:
        return False


def push_task(
    rd: Any,
    workspace_path: Path | str,
    *,
    ag_session_id: str,
    execution_id: str,
    event_id: str,
    stage: str = "pre_commit",
    intent: str = "Update implementation",
    question: str = "Is this safe?",
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    response = local_post(
        rd,
        "/api/mcp/advisor_push",
        {
            "workspace_path": str(workspace_path),
            "ag_session_id": ag_session_id,
            "execution_id": execution_id,
            "event_id": event_id,
            "stage": stage,
            "intent": intent,
            "question": question,
            "changed_files": changed_files or ["app.py"],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    return body


def register_oauth_client(remote_url: str, redirect_uri: str) -> dict[str, Any]:
    with httpx.Client(timeout=10.0, trust_env=False) as client:
        response = client.post(
            remote_url + "/oauth/register",
            json={
                "client_name": "e2e-client",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
    assert response.status_code == 201, response.text
    return response.json()


def perform_oauth_flow(remote_url: str, pin: str) -> str:
    redirect_uri = "http://127.0.0.1:8765/callback"
    state = "e2e-state"
    client = register_oauth_client(remote_url, redirect_uri)
    verifier = secrets.token_urlsafe(48)
    challenge = compute_pkce_challenge(verifier)
    params = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": "mcp",
    }
    with httpx.Client(timeout=10.0, trust_env=False) as http_client:
        auth_response = http_client.post(
            remote_url + "/oauth/authorize",
            data={**params, "pin": pin},
            follow_redirects=False,
        )
        assert auth_response.status_code in (302, 303), auth_response.text
        parsed = urlparse(auth_response.headers["location"])
        query = parse_qs(parsed.query)
        assert query["state"] == [state]
        code = query["code"][0]
        token_response = http_client.post(
            remote_url + "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client["client_id"],
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
    assert token_response.status_code == 200, token_response.text
    tokens = token_response.json()
    assert tokens.get("access_token")
    return str(tokens["access_token"])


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
    remote_url: str, access_token: str, tool_name: str, arguments: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15.0,
        trust_env=False,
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
    rd: Any,
    access_token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_error, data = asyncio.run(
        _mcp_call_async(rd.remote_url, access_token, tool_name, arguments or {})
    )
    assert not is_error, f"unexpected MCP error calling {tool_name}: {data}"
    return data


class FakeTunnel:
    def __init__(self, local_port: int, remote_port: int) -> None:
        self.local_port = local_port
        self.remote_port = remote_port
        self.running = True
        self.stop_calls = 0

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "available": True,
            "provider": "fake",
            "public_url": "https://fake-advisor.example" if self.running else None,
            "target_url": f"http://127.0.0.1:{self.remote_port}",
            "last_error": None,
        }

    def start(self) -> dict[str, Any]:
        self.running = True
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.stop_calls += 1
        self.running = False
        return self.status()


class RunningDaemon:
    """In-process dual-port daemon on free ports for fast end-to-end checks."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        workspaces: list[Path],
        ttl_interval: float | None = None,
        tunnel_provider: Any | None = None,
    ) -> None:
        self.tmp_path = Path(tmp_path)
        self.home = (self.tmp_path / "home").resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "advisor.sqlite3"
        self.config_path = self.tmp_path / "config.json"
        self.runtime_path = self.home / "runtime.json"
        self.local_port = free_port()
        self.remote_port = free_port(exclude={self.local_port})
        self.local_url = f"http://127.0.0.1:{self.local_port}"
        self.remote_url = f"http://127.0.0.1:{self.remote_port}"
        config_doc = {
            "allowed_workspaces": [str(p.resolve()) for p in workspaces],
            "db_path": str(self.db_path),
            "local_port": self.local_port,
            "remote_port": self.remote_port,
        }
        self.config_path.write_text(json.dumps(config_doc, indent=2), encoding="utf-8")
        config = AdvisorConfig.model_validate(config_doc)
        tunnel_manager = (
            tunnel_provider(self.local_port, self.remote_port)
            if tunnel_provider is not None
            else TunnelManager(
                local_port=self.local_port,
                remote_port=self.remote_port,
                which=lambda _name: None,
            )
        )
        self.daemon = AdvisorDaemon(
            config,
            config_path=str(self.config_path),
            home_dir=str(self.home),
            tunnel_manager=tunnel_manager,
        )
        if ttl_interval is not None:
            self.daemon.ttl_cleanup_interval_seconds = ttl_interval
        self.local_server: uvicorn.Server | None = None
        self.remote_server: uvicorn.Server | None = None
        self._threads: list[threading.Thread] = []
        self.local_token = ""
        self.runtime: dict[str, Any] = {}

    def start(self) -> "RunningDaemon":
        self.daemon.startup()
        self.local_server = uvicorn.Server(
            uvicorn.Config(
                create_local_app(self.daemon),
                host="127.0.0.1",
                port=self.local_port,
                log_level="critical",
                access_log=False,
                log_config=None,
            )
        )
        self.remote_server = uvicorn.Server(
            uvicorn.Config(
                create_remote_app(self.daemon),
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
                name="advisor-e2e-local",
                daemon=True,
            ),
            threading.Thread(
                target=self.remote_server.run,
                name="advisor-e2e-remote",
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
            raise RuntimeError("daemon servers did not start in time")
        self.runtime = launcher.read_runtime(self.runtime_path) or {}
        assert self.runtime.get("local_token")
        self.local_token = str(self.runtime["local_token"])
        return self

    def close(self) -> None:
        for server in (self.local_server, self.remote_server):
            if server is not None:
                server.should_exit = True
        deadline = time.monotonic() + 6.0
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self.daemon.shutdown()


@contextlib.contextmanager
def running_daemon(tmp_path: Path, **kwargs: Any) -> Iterator[RunningDaemon]:
    rd = RunningDaemon(tmp_path, **kwargs)
    try:
        rd.start()
        yield rd
    finally:
        rd.close()


class SubprocessDaemon:
    """Real ``python -m daemon.main`` child used for hard-kill/restart tests."""

    def __init__(self, tmp_path: Path, *, workspaces: list[Path]) -> None:
        self.tmp_path = Path(tmp_path)
        self.home = (self.tmp_path / "home").resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "advisor.sqlite3"
        self.config_path = self.tmp_path / "config.json"
        self.runtime_path = self.home / "runtime.json"
        self.local_port = free_port()
        self.remote_port = free_port(exclude={self.local_port})
        self.local_url = f"http://127.0.0.1:{self.local_port}"
        self.remote_url = f"http://127.0.0.1:{self.remote_port}"
        self.config_path.write_text(
            json.dumps(
                {
                    "allowed_workspaces": [str(p.resolve()) for p in workspaces],
                    "db_path": str(self.db_path),
                    "local_port": self.local_port,
                    "remote_port": self.remote_port,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self.proc: subprocess.Popen[str] | None = None
        self.tail: collections.deque[str] = collections.deque(maxlen=60)
        self.runtime: dict[str, Any] = {}
        self.local_token = ""

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["AG_ADVISOR_HOME"] = str(self.home)
        env.pop("AG_ADVISOR_RUNTIME_PATH", None)
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def start(self, *, timeout: float = 20.0, retries: int = 3) -> "SubprocessDaemon":
        last_error: str = ""
        for attempt in range(max(1, retries)):
            tail: collections.deque[str] = collections.deque(maxlen=60)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "daemon.main",
                    "--config",
                    str(self.config_path),
                ],
                cwd=str(PROJECT_ROOT),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

            def _drain() -> None:
                stream = proc.stdout
                if stream is None:
                    return
                try:
                    for line in iter(stream.readline, ""):
                        if not line:
                            break
                        tail.append(line.rstrip("\r\n")[:500])
                except Exception:
                    pass
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

            threading.Thread(target=_drain, daemon=True).start()
            self.proc = proc
            self.tail = tail
            deadline = time.monotonic() + timeout
            ready = False
            while time.monotonic() < deadline:
                if launcher.check_health(self.local_port, timeout=0.5) is not None:
                    ready = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if ready:
                runtime = launcher.read_runtime(self.runtime_path)
                if runtime and runtime.get("local_token"):
                    self.runtime = runtime
                    self.local_token = str(runtime["local_token"])
                    return self
                last_error = "healthz ready but runtime.json missing"
            else:
                last_error = (
                    f"attempt {attempt + 1} failed rc={proc.poll()} "
                    + " | ".join(list(tail)[-8:])
                )
            self.stop_force()
            time.sleep(0.4)
        raise RuntimeError(f"subprocess daemon did not become healthy: {last_error}")

    def kill_hard(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=6.0)
        except Exception:
            pass
        self.proc = None

    def stop_force(self) -> None:
        self.kill_hard()

    def __enter__(self) -> "SubprocessDaemon":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop_force()


# ---------------------------------------------------------------------------
# 1. /healthz contract, launcher helpers, and WS cursor edge cases
# ---------------------------------------------------------------------------
def test_healthz_contract_and_launcher_helpers(tmp_path: Path):
    repo = make_repo(tmp_path, "repo_health", "health")
    fake_tunnels: list[FakeTunnel] = []

    def tunnel_provider(local_port: int, remote_port: int) -> FakeTunnel:
        fake = FakeTunnel(local_port, remote_port)
        fake_tunnels.append(fake)
        return fake

    with running_daemon(
        tmp_path, workspaces=[repo], tunnel_provider=tunnel_provider
    ) as rd:
        health_resp = http_request(rd.local_port, "GET", "/healthz")
        assert health_resp.status_code == 200
        assert health_resp.headers.get("content-type", "").startswith("application/json")
        health_body = health_resp.json()
        assert health_body["ok"] is True
        assert health_body["protocol_version"] == PROTOCOL_VERSION
        assert isinstance(health_body.get("daemon_version"), str) and health_body["daemon_version"]
        assert isinstance(health_body.get("boot_id"), str) and health_body["boot_id"]
        assert "gemini_lead" in health_body.get("supported_collab_modes", [])
        assert health_body.get("features", {}).get("gemini_lead") is True

        # Host header validation still applies to /healthz.
        bad_host = http_request(
            rd.local_port,
            "GET",
            "/healthz",
            headers={"Host": f"evil.example:{rd.local_port}"},
        )
        assert bad_host.status_code == 403
        assert bad_host.json()["error"] == "INVALID_HOST"

        # /api/* still requires the local Bearer token.
        unauth_status = http_request(rd.local_port, "GET", "/api/status")
        assert unauth_status.status_code == 401
        assert unauth_status.json()["error"] == "UNAUTHORIZED"

        # Remote port must not expose /healthz or admin APIs.
        remote_health = http_request(rd.remote_port, "GET", "/healthz")
        assert remote_health.status_code == 404

        checked_health = launcher.check_health(rd.local_port)
        assert checked_health is not None
        assert checked_health["ok"] is True
        assert checked_health["protocol_version"] == PROTOCOL_VERSION
        assert launcher.check_health(rd.remote_port) is None
        assert launcher.check_health(free_port()) is None

        # Launcher exit cleanup calls the authenticated tunnel-stop endpoint.
        assert len(fake_tunnels) == 1 and fake_tunnels[0].running is True
        assert launcher.send_tunnel_stop(rd.local_port, rd.runtime_path) is True
        assert fake_tunnels[0].stop_calls >= 1
        assert fake_tunnels[0].running is False
        assert launcher.send_tunnel_stop(
            rd.local_port, tmp_path / "missing-runtime.json"
        ) is False

    # Cursor helper: authoritative full_resync may reset a stale same-boot cursor.
    client = AdvisorWsClient(url="ws://127.0.0.1:9/ws", token="tok", reconnect=False)
    client._update_cursor_from_message(
        {"type": "full_resync", "boot_id": "boot-a", "seq": 10}
    )
    assert client.last_boot_id == "boot-a" and client.last_seq == 10
    client._update_cursor_from_message(
        {"type": "task_created", "boot_id": "boot-a", "seq": 3}
    )
    assert client.last_seq == 10  # ordinary lower seq is ignored
    client._update_cursor_from_message(
        {"type": "full_resync", "boot_id": "boot-a", "seq": 4}
    )
    assert client.last_seq == 4  # full_resync is authoritative even when lower


# ---------------------------------------------------------------------------
# 2. Dual-workspace / dual-session isolation (zero cross-talk)
# ---------------------------------------------------------------------------
def test_dual_workspace_and_session_isolation(tmp_path: Path):
    repo_a = make_repo(tmp_path, "repo_alpha", "alpha")
    repo_b = make_repo(tmp_path, "repo_beta", "beta")

    with running_daemon(tmp_path, workspaces=[repo_a, repo_b]) as rd:
        # Same execution_id/event_id in two workspaces must stay isolated.
        push_a = push_task(
            rd,
            repo_a,
            ag_session_id="ag-alpha",
            execution_id="exec-shared",
            event_id="evt-shared",
            intent="Alpha workspace change",
            question="Alpha safe?",
        )
        push_b = push_task(
            rd,
            repo_b,
            ag_session_id="ag-beta",
            execution_id="exec-shared",
            event_id="evt-shared",
            intent="Beta workspace change",
            question="Beta safe?",
        )
        task_a = push_a["task_id"]
        task_b = push_b["task_id"]
        session_a = push_a["advisor_session_id"]
        session_b = push_b["advisor_session_id"]
        assert task_a != task_b
        assert session_a != session_b
        assert push_a["workspace_id"] != push_b["workspace_id"]
        assert push_a["review_state"] == ReviewState.PENDING_TRIGGER.value
        assert push_b["review_state"] == ReviewState.PENDING_TRIGGER.value

        # Distinct gemini_chat_url bindings per session; invalid URLs rejected.
        bad_bind = local_post(
            rd,
            f"/api/sessions/{session_a}/bind-gemini",
            {"gemini_chat_url": "https://evil.example/app/not-gemini"},
        )
        assert bad_bind.status_code in (400, 422)
        assert bad_bind.json()["ok"] is False

        url_a = "https://gemini.google.com/app/alpha-session"
        url_b = "https://gemini.google.com/app/beta-session"
        bind_a = local_post(
            rd, f"/api/sessions/{session_a}/bind-gemini", {"gemini_chat_url": url_a}
        )
        bind_b = local_post(
            rd, f"/api/sessions/{session_b}/bind-gemini", {"gemini_chat_url": url_b}
        )
        assert bind_a.status_code == 200 and bind_a.json()["ok"] is True
        assert bind_b.status_code == 200 and bind_b.json()["ok"] is True

        sessions_resp = local_get(rd, "/api/sessions")
        assert sessions_resp.status_code == 200
        sessions = {item["ag_session_id"]: item for item in sessions_resp.json()["sessions"]}
        assert set(sessions) == {"ag-alpha", "ag-beta"}
        assert sessions["ag-alpha"]["workspace_id"] == push_a["workspace_id"]
        assert sessions["ag-alpha"]["workspace_path"] == str(repo_a)
        assert sessions["ag-alpha"]["gemini_chat_url"] == url_a
        assert sessions["ag-beta"]["workspace_id"] == push_b["workspace_id"]
        assert sessions["ag-beta"]["workspace_path"] == str(repo_b)
        assert sessions["ag-beta"]["gemini_chat_url"] == url_b

        inbox = local_get(rd, "/api/inbox").json()
        inbox_by_task = {item["task_id"]: item for item in inbox["tasks"]}
        assert set(inbox_by_task) == {task_a, task_b}
        assert inbox_by_task[task_a]["workspace_id"] == push_a["workspace_id"]
        assert inbox_by_task[task_a]["gemini_chat_url"] == url_a
        assert inbox_by_task[task_b]["workspace_id"] == push_b["workspace_id"]
        assert inbox_by_task[task_b]["gemini_chat_url"] == url_b

        # Remote OAuth + MCP inbox/package isolation.
        pin = local_get(rd, "/api/remote/pin").json()["pin"]
        remote_token = perform_oauth_flow(rd.remote_url, pin)
        remote_inbox_a = mcp_call(
            rd, remote_token, "get_review_inbox", {"workspace_path": str(repo_a)}
        )
        remote_inbox_b = mcp_call(
            rd, remote_token, "get_review_inbox", {"workspace_path": str(repo_b)}
        )
        assert [item["task_id"] for item in remote_inbox_a["inbox"]] == [task_a]
        assert [item["task_id"] for item in remote_inbox_b["inbox"]] == [task_b]
        assert remote_inbox_a["inbox"][0]["workspace_id"] == push_a["workspace_id"]
        assert remote_inbox_b["inbox"][0]["workspace_id"] == push_b["workspace_id"]

        package_a = mcp_call(
            rd, remote_token, "get_review_package", {"task_id": task_a}
        )
        assert package_a["ok"] is True
        assert package_a["workspace_id"] == push_a["workspace_id"]
        assert package_a["review_state"] == ReviewState.GEMINI_READING.value
        rendered = str(package_a["rendered_text"])
        assert "alpha" in rendered
        assert "beta" not in rendered
        assert "alphaSecretToken" not in json.dumps(package_a)

        # B stays PENDING_TRIGGER after A was read.
        remote_inbox_b_after = mcp_call(
            rd, remote_token, "get_review_inbox", {"workspace_path": str(repo_b)}
        )
        assert remote_inbox_b_after["inbox"][0]["review_state"] == (
            ReviewState.PENDING_TRIGGER.value
        )

        # Local advisor_pull rejects cross-workspace / cross-session access.
        cross_ws_a = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_a),
                "ag_session_id": "ag-beta",
                "execution_id": "exec-shared",
            },
        )
        assert cross_ws_a.status_code == 403
        assert cross_ws_a.json()["error"] == "WORKSPACE_MISMATCH"

        cross_ws_b = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_b),
                "ag_session_id": "ag-alpha",
                "execution_id": "exec-shared",
            },
        )
        assert cross_ws_b.status_code == 403

        cross_task = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_b),
                "ag_session_id": "ag-beta",
                "execution_id": "exec-shared",
                "task_id": task_a,
            },
        )
        assert cross_task.status_code == 403
        assert cross_task.json()["error"] == "TASK_ACCESS_DENIED"

        pull_b = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_b),
                "ag_session_id": "ag-beta",
                "execution_id": "exec-shared",
            },
        )
        assert pull_b.status_code == 200
        assert pull_b.json()["task_id"] == task_b
        assert pull_b.json()["workspace_id"] == push_b["workspace_id"]
        assert pull_b.json()["pending"] is True

        # Verdict for A does not leak into B.
        submit_a = mcp_call(
            rd,
            remote_token,
            "submit_verdict",
            {
                "task_id": task_a,
                "snapshot_hash": push_a["snapshot_hash"],
                "verdict": "PASS",
                "summary_one_line": "Alpha change verified",
                "advice_for_ag": "Proceed with alpha only",
                "issues": [
                    {
                        "severity": "low",
                        "file": "app.py",
                        "line": 2,
                        "message": "Add a note for alpha",
                        "suggestion": "Document alpha behavior",
                    }
                ],
                "user_confirmed": True,
            },
        )
        assert submit_a["ok"] is True
        assert submit_a["accepted"] is True
        assert submit_a["review_state"] == ReviewState.READY.value

        pull_a = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_a),
                "ag_session_id": "ag-alpha",
                "execution_id": "exec-shared",
                "task_id": task_a,
            },
        )
        assert pull_a.status_code == 200
        assert pull_a.json()["verdict"] == VerdictType.PASS.value
        assert pull_a.json()["summary_one_line"] == "Alpha change verified"
        assert pull_a.json()["advice_for_ag"] == "Proceed with alpha only"

        pull_b_after = local_post(
            rd,
            "/api/mcp/advisor_pull",
            {
                "workspace_path": str(repo_b),
                "ag_session_id": "ag-beta",
                "execution_id": "exec-shared",
            },
        )
        assert pull_b_after.status_code == 200
        assert pull_b_after.json()["task_id"] == task_b
        assert pull_b_after.json()["has_verdict"] is False
        assert pull_b_after.json()["verdict"] is None
        assert pull_b_after.json()["pending"] is True

        # WS full_resync + explicit switch_session keep per-session URLs isolated.
        messages: list[dict[str, Any]] = []
        lock = threading.Lock()
        statuses: list[Any] = []
        errors: list[str] = []

        def on_message(message: dict[str, Any]) -> None:
            with lock:
                messages.append(message)

        ws_client = AdvisorWsClient(
            runtime_path=str(rd.runtime_path),
            reconnect=False,
            open_timeout=3.0,
            close_timeout=1.0,
            on_message=on_message,
            on_status=lambda status, detail=None: statuses.append(status),
            on_error=errors.append,
        )

        def seen() -> list[dict[str, Any]]:
            with lock:
                return list(messages)

        ws_client.start()
        try:
            assert ws_client.wait_connected(8.0), f"statuses={statuses} errors={errors}"
            assert wait_until(
                lambda: any(m.get("type") == "full_resync" for m in seen()), 8.0
            ), f"statuses={statuses} errors={errors}"
            resync = next(m for m in seen() if m.get("type") == "full_resync")
            ws_sessions = {s["ag_session_id"]: s for s in resync["sessions"]}
            assert ws_sessions["ag-alpha"]["gemini_chat_url"] == url_a
            assert ws_sessions["ag-beta"]["gemini_chat_url"] == url_b
            pending_ids = {item["task_id"] for item in resync["pending_tasks"]}
            assert pending_ids == {task_b}

            ws_client.send_command(
                {"type": "switch_session", "advisor_session_id": session_b}
            )
            assert wait_until(
                lambda: any(m.get("type") == "session_switched" for m in seen()), 8.0
            ), f"messages={seen()} errors={errors}"
            switched = next(m for m in seen() if m.get("type") == "session_switched")
            assert switched.get("advisor_session_id") == session_b
            assert switched.get("payload", {}).get("gemini_chat_url") == url_b
            assert rd.daemon.get_active_session_id() == session_b
            assert not errors, errors
        finally:
            ws_client.stop(timeout=3.0)


# ---------------------------------------------------------------------------
# 3. Fork handoff drill (old session snapshot -> new session inherits)
# ---------------------------------------------------------------------------
SIX_FORK_FIELDS = {
    "original_goal",
    "completed_work",
    "key_decisions_and_rejected",
    "important_files",
    "open_issues",
    "prior_advice_and_resolution",
}


def test_fork_handoff_drill(tmp_path: Path):
    repo = make_repo(tmp_path, "repo_fork", "fork")
    curated_payload = {
        "original_goal": "Ship SPEC v3.1 dual-port MCP advisor with zero cross-talk",
        "completed_work": "Implemented local engine, remote MCP, hooks filter and orb UI",
        "key_decisions_and_rejected": (
            "Decision: daemon is the sole SQLite writer. "
            "Rejected suggestion: let hooks write SQLite directly (breaks zero-trust single writer)."
        ),
        "important_files": "daemon/main.py, daemon/remote_mcp.py, ui/orb_widget.py",
        "open_issues": "Real-device Gemini PWA binding and tunnel install still pending",
        "prior_advice_and_resolution": (
            "Applied WARN advice to redact secrets. "
            "Rejected advice: silently downgrade STALE verdict to PASS."
        ),
    }
    with running_daemon(tmp_path, workspaces=[repo]) as rd:
        # Old Gemini session has work in progress.
        old_push = push_task(
            rd,
            repo,
            ag_session_id="ag-fork-old",
            execution_id="exec-old",
            event_id="evt-old",
            intent="Old session work before handoff",
        )
        assert old_push["review_state"] == ReviewState.PENDING_TRIGGER.value

        pin = local_get(rd, "/api/remote/pin").json()["pin"]
        remote_token = perform_oauth_flow(rd.remote_url, pin)

        # Old session saves a curated six-field snapshot targeting the new session.
        saved = mcp_call(
            rd,
            remote_token,
            "session_fork_snapshot",
            {
                "action": "save",
                "workspace_path": str(repo),
                "source_ag_session_id": "ag-fork-old",
                "target_ag_session_id": "ag-fork-new",
                "payload": curated_payload,
            },
        )
        assert saved["ok"] is True
        assert saved["action"] == "save"
        assert saved["fork_snapshot_id"].startswith("fork_")
        assert saved["snapshot"]["source_type"] == "gemini_curated"
        assert set(saved["payload"].keys()) == SIX_FORK_FIELDS
        assert saved["payload"] == curated_payload

        # New session inherits through advisor_fork_session (parent + snapshot link).
        fork_resp = local_post(
            rd,
            "/api/mcp/advisor_fork_session",
            {
                "workspace_path": str(repo),
                "source_ag_session_id": "ag-fork-old",
                "target_ag_session_id": "ag-fork-new",
                "handoff_goal": "Continue Phase 4 from the old session context",
            },
        )
        assert fork_resp.status_code == 200, fork_resp.text
        fork_body = fork_resp.json()
        assert fork_body["ok"] is True
        assert fork_body["fork_snapshot_id"] == saved["fork_snapshot_id"]
        assert fork_body["target_session"]["ag_session_id"] == "ag-fork-new"
        assert fork_body["target_session"]["parent_ag_session_id"] == "ag-fork-old"
        assert fork_body["target_session"]["fork_snapshot_id"] == saved["fork_snapshot_id"]

        sessions = {
            item["ag_session_id"]: item
            for item in local_get(rd, "/api/sessions").json()["sessions"]
        }
        new_session = sessions["ag-fork-new"]
        assert new_session["parent_ag_session_id"] == "ag-fork-old"
        assert new_session["fork_snapshot_id"] == saved["fork_snapshot_id"]
        inherited = new_session["fork_snapshot"]
        assert inherited["source_type"] == "gemini_curated"
        assert set(inherited["payload"].keys()) == SIX_FORK_FIELDS
        assert "Rejected suggestion" in inherited["payload"]["key_decisions_and_rejected"]
        assert "Rejected advice" in inherited["payload"]["prior_advice_and_resolution"]
        assert inherited["payload"]["key_decisions_and_rejected"] == (
            curated_payload["key_decisions_and_rejected"]
        )

        # Remote get on the old session returns the exact six-field curated payload.
        got = mcp_call(
            rd,
            remote_token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": str(repo),
                "source_ag_session_id": "ag-fork-old",
                "handoff_goal": "Continue Phase 4",
            },
        )
        assert got["ok"] is True
        assert got["action"] == "get"
        assert got["fork_snapshot_id"] == saved["fork_snapshot_id"]
        assert got["source_type"] == "gemini_curated"
        assert got["payload"] == curated_payload
        assert "Rejected suggestion" in got["payload"]["key_decisions_and_rejected"]

        # New session remains an independent task owner after the fork.
        new_push = push_task(
            rd,
            repo,
            ag_session_id="ag-fork-new",
            execution_id="exec-new",
            event_id="evt-new",
            intent="New session continues work",
        )
        assert new_push["advisor_session_id"] == new_session["advisor_session_id"]
        assert new_push["advisor_session_id"] != old_push["advisor_session_id"]
        assert new_push["generation"] == 1

        # Deterministic local fallback for sessions without a curated snapshot.
        fallback_push = push_task(
            rd,
            repo,
            ag_session_id="ag-fork-fallback",
            execution_id="exec-fallback",
            event_id="evt-fallback",
            intent="Fallback session",
        )
        assert fallback_push["review_state"] == ReviewState.PENDING_TRIGGER.value
        fb1 = mcp_call(
            rd,
            remote_token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": str(repo),
                "source_ag_session_id": "ag-fork-fallback",
                "handoff_goal": "Continue deterministic fallback",
            },
        )
        fb2 = mcp_call(
            rd,
            remote_token,
            "session_fork_snapshot",
            {
                "action": "get",
                "workspace_path": str(repo),
                "source_ag_session_id": "ag-fork-fallback",
                "handoff_goal": "Continue deterministic fallback",
            },
        )
        assert fb1["ok"] is True and fb2["ok"] is True
        assert fb1["source_type"] == "local_fallback"
        assert fb1["fork_snapshot_id"] == fb2["fork_snapshot_id"]
        assert fb1["fork_snapshot_id"].startswith("fork_fb_")
        assert set(fb1["payload"].keys()) == SIX_FORK_FIELDS
        assert fb1["payload"] == fb2["payload"]


# ---------------------------------------------------------------------------
# 4. TTL cleanup (automatic 3-day scheduler + manual endpoint)
# ---------------------------------------------------------------------------
def _parse_detail(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("detail_json")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def test_ttl_cleanup_automatic_and_manual(tmp_path: Path):
    repo = make_repo(tmp_path, "repo_ttl", "ttl")
    rd = RunningDaemon(tmp_path, workspaces=[repo], ttl_interval=0.15)
    try:
        rd.start()
        assert rd.daemon.config.log_ttl_days == 3
        ttl_thread = rd.daemon._ttl_thread
        assert ttl_thread is not None and ttl_thread.is_alive()

        workspace_id = rd.daemon.workspaces_payload()[0]["workspace_id"]
        old_log = rd.daemon.log(workspace_id, "timing", "ttl old log", {"marker": "old"})
        new_log = rd.daemon.log(workspace_id, "timing", "ttl fresh log", {"marker": "new"})
        old_event = rd.daemon.db.append_event(
            boot_id="ttl-old-boot", event_type="ttl_old_event", payload={"raw": "old"}
        )
        recent_event = rd.daemon.db.append_event(
            boot_id="ttl-new-boot", event_type="ttl_new_event", payload={"raw": "new"}
        )
        old_ts = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        con = sqlite3.connect(str(rd.db_path), timeout=5)
        try:
            con.execute(
                "UPDATE process_logs SET created_at = ? WHERE log_id = ?",
                (old_ts, old_log["log_id"]),
            )
            con.execute(
                "UPDATE event_journal SET created_at = ? WHERE seq = ?",
                (old_ts, old_event["seq"]),
            )
            con.execute(
                "UPDATE event_journal SET created_at = ? WHERE seq = ?",
                (recent_ts, recent_event["seq"]),
            )
            con.commit()
        finally:
            con.close()

        # The background scheduler deletes 4-day-old logs/event payloads but keeps fresh ones.
        assert wait_until(
            lambda: all(
                row["log_id"] != old_log["log_id"]
                for row in rd.daemon.db.list_logs(limit=1000)
            ),
            6.0,
        ), "automatic TTL cleanup did not remove the aged log"
        logs_after = rd.daemon.db.list_logs(limit=1000)
        assert any(row["log_id"] == new_log["log_id"] for row in logs_after)
        assert rd.daemon.db.list_events(boot_id="ttl-old-boot") == []
        assert len(rd.daemon.db.list_events(boot_id="ttl-new-boot")) == 1

        def audit_seen() -> bool:
            for row in rd.daemon.db.list_logs(limit=1000):
                if row.get("title") != "expired logs cleaned":
                    continue
                detail = _parse_detail(row)
                if int(detail.get("deleted_count") or 0) >= 1 and int(
                    detail.get("deleted_events_count") or 0
                ) >= 1:
                    return True
            return False

        assert wait_until(audit_seen, 4.0), "automatic cleanup did not write audit detail"
        assert rd.daemon._last_ttl_cleanup is not None

        # Stop the background scheduler before the manual cleanup check so a
        # periodic tick cannot race and delete the manually aged log first.
        rd.daemon._stop_ttl_cleanup_thread()
        assert not ttl_thread.is_alive()

        # Manual cleanup endpoint still works and remains authenticated.
        manual_old = rd.daemon.log(
            workspace_id, "timing", "manual old log", {"marker": "manual-old"}
        )
        con = sqlite3.connect(str(rd.db_path), timeout=5)
        try:
            con.execute(
                "UPDATE process_logs SET created_at = ? WHERE log_id = ?",
                (old_ts, manual_old["log_id"]),
            )
            con.commit()
        finally:
            con.close()
        cleanup = local_post(rd, "/api/audit/logs/cleanup", {})
        assert cleanup.status_code == 200, cleanup.text
        cleanup_data = cleanup.json()
        assert cleanup_data["ok"] is True
        assert cleanup_data["deleted_count"] >= 1
        assert "deleted_events_count" in cleanup_data
        assert cleanup_data["log_ttl_days"] == 3
        assert all(
            row["log_id"] != manual_old["log_id"]
            for row in rd.daemon.db.list_logs(limit=1000)
        )
        assert any(row["log_id"] == new_log["log_id"] for row in rd.daemon.db.list_logs(limit=1000))
    finally:
        rd.close()
    assert ttl_thread is not None and not ttl_thread.is_alive()


# ---------------------------------------------------------------------------
# 5. Hard-kill/restart recovery + WS boot_id/last_seq/full_resync catch-up
# ---------------------------------------------------------------------------
def test_hard_kill_restart_ws_catchup_and_recovery(tmp_path: Path):
    repo = make_repo(tmp_path, "repo_restart", "restart")
    rd = SubprocessDaemon(tmp_path, workspaces=[repo])
    ws_client: AdvisorWsClient | None = None
    try:
        rd.start()
        old_boot_id = str(rd.runtime["boot_id"])
        old_pid = int(rd.runtime["pid"])

        messages: list[dict[str, Any]] = []
        lock = threading.Lock()
        statuses: list[Any] = []
        errors: list[str] = []

        def on_message(message: dict[str, Any]) -> None:
            with lock:
                messages.append(message)

        def seen() -> list[dict[str, Any]]:
            with lock:
                return list(messages)

        ws_client = AdvisorWsClient(
            runtime_path=str(rd.runtime_path),
            reconnect=True,
            open_timeout=2.0,
            close_timeout=1.0,
            recv_timeout=0.2,
            on_message=on_message,
            on_status=lambda status, detail=None: statuses.append((status, detail)),
            on_error=errors.append,
        )
        ws_client.start()
        assert ws_client.wait_connected(10.0), f"statuses={statuses} errors={errors}"
        assert wait_until(
            lambda: any(m.get("type") == "full_resync" for m in seen()), 10.0
        ), f"statuses={statuses} errors={errors}"
        assert ws_client.last_boot_id == old_boot_id

        pending_task = push_task(
            rd,
            repo,
            ag_session_id="ag-restart-pending",
            execution_id="exec-pending",
            event_id="evt-pending",
            intent="Pending task should survive restart",
        )
        reading_task = push_task(
            rd,
            repo,
            ag_session_id="ag-restart-reading",
            execution_id="exec-reading",
            event_id="evt-reading",
            intent="In-flight reading task should become ERROR",
        )
        pin = local_get(rd, "/api/remote/pin").json()["pin"]
        remote_token = perform_oauth_flow(rd.remote_url, pin)
        package = mcp_call(
            rd,
            remote_token,
            "get_review_package",
            {"task_id": reading_task["task_id"]},
        )
        assert package["review_state"] == ReviewState.GEMINI_READING.value

        def task_id_of(message: dict[str, Any]) -> Any:
            payload = message.get("payload")
            if isinstance(payload, dict) and payload.get("task_id"):
                return payload.get("task_id")
            return message.get("task_id")

        assert wait_until(
            lambda: {
                pending_task["task_id"],
                reading_task["task_id"],
            }.issubset(
                {
                    task_id_of(m)
                    for m in seen()
                    if m.get("type") == "task_created"
                }
            ),
            10.0,
        ), f"statuses={statuses} errors={errors}"

        # Same-boot reconnect uses last_boot_id + last_seq replay (no lost events).
        ws_client.stop(timeout=3.0)
        old_seq = ws_client.last_seq
        missed_task = push_task(
            rd,
            repo,
            ag_session_id="ag-restart-missed",
            execution_id="exec-missed",
            event_id="evt-missed",
            intent="Event emitted while WS was disconnected",
        )
        before_resume = len(seen())
        ws_client.start()
        assert ws_client.wait_connected(10.0), f"statuses={statuses} errors={errors}"
        assert wait_until(
            lambda: any(
                m.get("type") == "task_created"
                and task_id_of(m) == missed_task["task_id"]
                for m in seen()[before_resume:]
            ),
            10.0,
        ), f"statuses={statuses} errors={errors}"
        resumed = seen()[before_resume:]
        assert any(m.get("type") == "auth_ok" for m in resumed)
        assert not any(m.get("type") == "full_resync" for m in resumed)
        assert ws_client.last_boot_id == old_boot_id
        assert ws_client.last_seq >= old_seq + 1

        # Hard-kill the daemon process (no graceful shutdown).
        before_kill = len(seen())
        rd.kill_hard()
        assert wait_until(lambda: not ws_client.is_connected, 6.0), (
            f"client did not notice hard kill; statuses={statuses} errors={errors}"
        )

        # Restart on the same config/DB/ports. The existing client must reconnect
        # automatically, send old boot_id + last_seq, receive auth_ok + full_resync.
        rd.start(retries=3)
        new_boot_id = str(rd.runtime["boot_id"])
        assert new_boot_id != old_boot_id
        assert int(rd.runtime["pid"]) != old_pid
        assert wait_until(
            lambda: ws_client.is_connected
            and ws_client.last_boot_id == new_boot_id,
            20.0,
        ), f"statuses={statuses} errors={errors}"
        assert wait_until(
            lambda: any(
                m.get("type") == "full_resync"
                and m.get("boot_id") == new_boot_id
                for m in seen()[before_kill:]
            ),
            10.0,
        ), f"statuses={statuses} errors={errors}"
        after_restart = seen()[before_kill:]
        assert any(
            m.get("type") == "auth_ok" and m.get("boot_id") == new_boot_id
            for m in after_restart
        )
        full_resync = next(
            m
            for m in after_restart
            if m.get("type") == "full_resync" and m.get("boot_id") == new_boot_id
        )
        recovered_pending = {
            item["task_id"] for item in full_resync.get("pending_tasks", [])
        }
        assert pending_task["task_id"] in recovered_pending
        assert missed_task["task_id"] in recovered_pending
        assert reading_task["task_id"] not in recovered_pending

        # Recovery state: pending task untouched, in-flight task explicitly ERROR.
        con = sqlite3.connect(str(rd.db_path), timeout=5)
        con.row_factory = sqlite3.Row
        try:
            rows = {
                row["task_id"]: dict(row)
                for row in con.execute(
                    "SELECT task_id, review_state, verdict, verdict_json, user_confirmed, error_msg "
                    "FROM tasks WHERE task_id IN (?, ?, ?)",
                    (
                        pending_task["task_id"],
                        reading_task["task_id"],
                        missed_task["task_id"],
                    ),
                ).fetchall()
            }
        finally:
            con.close()
        for kept_id in (pending_task["task_id"], missed_task["task_id"]):
            kept = rows[kept_id]
            assert kept["review_state"] == ReviewState.PENDING_TRIGGER.value
            assert kept["verdict"] is None
            assert kept["error_msg"] is None
        recovered = rows[reading_task["task_id"]]
        assert recovered["review_state"] == ReviewState.ERROR.value
        assert recovered["verdict"] == VerdictType.ERROR.value
        assert recovered["verdict_json"] is None
        assert int(recovered["user_confirmed"]) == 0
        assert recovered["error_msg"] == "INTERRUPTED_BY_DAEMON_RESTART"

        # Full resync carries the recovery audit trail as well as pending tasks.
        recent_logs = full_resync.get("recent_logs") or []
        assert any(
            "startup recovered hanging tasks" in str(log.get("title") or "")
            for log in recent_logs
        ), f"recent_logs={[log.get('title') for log in recent_logs]}"
    finally:
        if ws_client is not None:
            ws_client.stop(timeout=3.0)
        rd.stop_force()


# ---------------------------------------------------------------------------
# 6. Windows one-click launcher: single instance + clean shutdown
# ---------------------------------------------------------------------------
def _force_kill_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8.0,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def test_launcher_single_instance_and_no_residual_processes(tmp_path: Path):
    repo = make_repo(tmp_path, "repo_launcher", "launch")
    home = (tmp_path / "launcher_home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    local_port = free_port()
    remote_port = free_port(exclude={local_port})
    config_path = tmp_path / "launcher_config.json"
    config_path.write_text(
        json.dumps(
            {
                "allowed_workspaces": [str(repo)],
                "db_path": str(home / "advisor.sqlite3"),
                "local_port": local_port,
                "remote_port": remote_port,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["AG_ADVISOR_HOME"] = str(home)
    env.pop("AG_ADVISOR_RUNTIME_PATH", None)
    env.pop("AG_ADVISOR_CONFIG", None)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    script_path = PROJECT_ROOT / "scripts" / "start_advisor.py"
    runtime_path = home / "runtime.json"

    proc_a: subprocess.Popen[str] | None = None
    proc_b: subprocess.Popen[str] | None = None
    daemon_pid: int | None = None
    try:
        proc_a = subprocess.Popen(
            [
                sys.executable,
                str(script_path),
                "--config",
                str(config_path),
                "--no-ui",
                "--health-timeout",
                "20",
                "--exit-after",
                "4",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert wait_until(
            lambda: launcher.check_health(local_port, timeout=0.4) is not None, 20.0
        ), "launcher did not bring up /healthz in time"
        runtime = launcher.read_runtime(runtime_path)
        assert runtime is not None
        assert runtime["local_port"] == local_port
        assert isinstance(runtime["pid"], int)
        daemon_pid = int(runtime["pid"])
        boot_id = str(runtime["boot_id"])
        assert launcher.is_pid_alive(daemon_pid)

        # A second launcher detects the healthy single instance and exits cleanly
        # without spawning another daemon or changing runtime.json.
        proc_b = subprocess.Popen(
            [
                sys.executable,
                str(script_path),
                "--config",
                str(config_path),
                "--no-ui",
                "--health-timeout",
                "5",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        out_b, _ = proc_b.communicate(timeout=12)
        assert proc_b.returncode == 0, out_b
        assert "already running" in out_b.lower()
        runtime_after_b = launcher.read_runtime(runtime_path)
        assert runtime_after_b is not None
        assert int(runtime_after_b["pid"]) == daemon_pid
        assert runtime_after_b["boot_id"] == boot_id
        assert launcher.is_pid_alive(daemon_pid)

        # Launcher A exits via --exit-after and must clean up daemon children.
        out_a, _ = proc_a.communicate(timeout=30)
        assert proc_a.returncode == 0, out_a
        assert "healthy" in out_a.lower(), out_a
        assert wait_until(lambda: not launcher.is_pid_alive(daemon_pid), 8.0), (
            f"daemon pid {daemon_pid} still alive after launcher exit; output={out_a}"
        )
        assert wait_until(
            lambda: launcher.check_health(local_port, timeout=0.3) is None, 6.0
        )
        assert launcher.check_health(remote_port, timeout=0.3) is None
    finally:
        for proc in (proc_b, proc_a):
            if proc is not None and proc.poll() is None:
                try:
                    _force_kill_pid(proc.pid)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5.0)
                except Exception:
                    pass
        if daemon_pid is not None and launcher.is_pid_alive(daemon_pid):
            _force_kill_pid(daemon_pid)

    # Missing config fails explicitly with exit code 2 and spawns nothing.
    bad_run = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--config",
            str(tmp_path / "does-not-exist.json"),
            "--no-ui",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert bad_run.returncode == 2
    assert "CONFIG_ERROR" in bad_run.stderr
