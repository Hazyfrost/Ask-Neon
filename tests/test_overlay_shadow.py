"""Acceptance tests for the embedded Antigravity overlay, shadow pre-review,
PWA bridge protocol, hardened seal_cloud_chat, remote limits and auto tunnel.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import httpx
import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.origin_guard import bundled_extension_id
from daemon.config import AdvisorConfig  # noqa: E402
from daemon.main import (  # noqa: E402
    AdvisorDaemon,
    ApiError,
    PullBody,
    PushBody,
    ShadowPushBody,
    create_local_app,
)
from daemon.overlay_hub import OverlayStore, ShadowCheckpointCache  # noqa: E402
from daemon.remote_mcp import (  # noqa: E402
    MAX_REMOTE_BODY_BYTES,
    REMOTE_TOOL_NAMES,
    RemoteGuardMiddleware,
    RemoteToolService,
    _BodyTooLargeError,
    _read_http_body,
)
from daemon.tunnel_manager import TunnelManager  # noqa: E402


def free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def make_git_repo(base: Path) -> Path:
    repo = (base / "repo").resolve()
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init")
    git_run(repo, "config", "user.email", "advisor-overlay-test@example.com")
    git_run(repo, "config", "user.name", "Advisor Overlay Test")
    git_run(repo, "config", "core.autocrlf", "false")
    (repo / "app.py").write_text('def greet():\n    return "hello"\n', encoding="utf-8")
    (repo / "README.md").write_text("# Demo repo\n", encoding="utf-8")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "initial commit")
    (repo / "app.py").write_text(
        'def greet():\n    return "hello changed"\n', encoding="utf-8"
    )
    return repo


class StubTunnelManager:
    def __init__(self, public_url: str = "https://demo-advisor.trycloudflare.com") -> None:
        self.public_url = public_url
        self.running = False
        self.local_port = 0
        self.remote_port = 0
        self.start_calls = 0
        self.stop_calls = 0

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "status": "running" if self.running else "stopped",
            "provider": "cloudflare" if self.running else None,
            "public_url": self.public_url if self.running else None,
            "remote_port": self.remote_port,
            "target_url": f"http://127.0.0.1:{self.local_port}",
            "available": True,
            "providers": {"tailscale": None, "cloudflared": "stub"},
            "last_error": None,
        }

    def start(self) -> dict[str, Any]:
        self.start_calls += 1
        self.running = True
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.stop_calls += 1
        self.running = False
        return self.status()


class OverlayHarness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        serve: bool = True,
        config_overrides: dict[str, Any] | None = None,
        tunnel: StubTunnelManager | None = None,
    ) -> None:
        self.tmp_path = Path(tmp_path)
        self.serve = serve
        self.repo = make_git_repo(self.tmp_path)
        self.home = (self.tmp_path / "home").resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.local_port = free_port()
        self.remote_port = free_port()
        while self.remote_port == self.local_port:
            self.remote_port = free_port()
        self.local_url = f"http://127.0.0.1:{self.local_port}"
        self.tunnel = tunnel or StubTunnelManager()
        self.tunnel.local_port = self.local_port
        self.tunnel.remote_port = self.remote_port
        doc: dict[str, Any] = {
            "allowed_workspaces": [str(self.repo)],
            "db_path": str((self.home / "advisor.sqlite3").resolve()),
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "tunnel_idle_timeout_minutes": 0,
            "auto_start_tunnel_on_push": False,
        }
        doc.update(config_overrides or {})
        self.config_path = self.tmp_path / "config.json"
        self.config_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        self.config = AdvisorConfig.model_validate(doc)
        self.daemon = AdvisorDaemon(
            self.config,
            config_path=str(self.config_path),
            home_dir=str(self.home),
            tunnel_manager=self.tunnel,  # type: ignore[arg-type]
        )
        self.server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.local_token = ""
        self._clients: list[httpx.Client] = []

    def start(self) -> "OverlayHarness":
        self.daemon.startup()
        if self.serve:
            app = create_local_app(self.daemon)
            self.server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=self.local_port,
                    log_level="critical",
                    access_log=False,
                    log_config=None,
                )
            )
            self._thread = threading.Thread(
                target=self.server.run, name="advisor-overlay-test-local", daemon=True
            )
            self._thread.start()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not self.server.started:
                time.sleep(0.03)
            if not self.server.started:
                self.close()
                raise RuntimeError("local test server did not start")
        runtime = json.loads((self.home / "runtime.json").read_text(encoding="utf-8"))
        self.local_token = str(runtime["local_token"])
        return self

    def client(self) -> httpx.Client:
        client = httpx.Client(base_url=self.local_url, trust_env=False, timeout=10.0)
        self._clients.append(client)
        return client

    def auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.local_token}"}
        if extra:
            headers.update(extra)
        return headers

    def close(self) -> None:
        for client in self._clients:
            try:
                client.close()
            except Exception:
                pass
        if self.server is not None:
            self.server.should_exit = True
            if self._thread is not None:
                self._thread.join(timeout=8.0)
        self.daemon.shutdown()


@contextlib.contextmanager
def running_overlay_harness(tmp_path: Path, **kwargs: Any) -> Iterator[OverlayHarness]:
    harness = OverlayHarness(tmp_path, **kwargs)
    try:
        harness.start()
        yield harness
    finally:
        harness.close()


def ws_open(h: OverlayHarness, role: str | None = "ag_overlay") -> Any:
    url = f"ws://127.0.0.1:{h.local_port}/ws"
    if role is not None:
        url += f"?role={role}"
    return ws_connect(url, open_timeout=3, close_timeout=1, proxy=None)


def ws_close_quiet(ws: Any) -> None:
    try:
        ws.close()
    except Exception:
        pass


def ws_recv(ws: Any, timeout: float = 5.0) -> dict[str, Any]:
    raw = ws.recv(timeout=float(timeout))
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    msg = json.loads(raw)
    assert isinstance(msg, dict)
    return msg


def ws_auth(h: OverlayHarness, role: str, **extra: Any) -> Any:
    ws = ws_open(h, role)
    frame: dict[str, Any] = {
        "type": "auth",
        "token": h.local_token,
        "protocol_version": 1,
    }
    if extra:
        frame.update(extra)
    ws.send(json.dumps(frame))
    return ws


def ws_collect_until(
    ws: Any,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 6.0,
    sink: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout
    seen: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            msg = ws_recv(ws, timeout=remaining)
        except TimeoutError:
            break
        seen.append(msg)
        if sink is not None:
            sink.append(msg)
        if predicate(msg):
            return msg, seen
    raise AssertionError(
        "timed out waiting for WS message; saw types="
        + repr([(m.get("type"), m.get("command")) for m in seen])
    )


def ws_expect_close_code(ws: Any, expected: int = 4001, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            ws_recv(ws, timeout=remaining)
        except ConnectionClosed as exc:
            code = getattr(exc, "code", None)
            if code is None:
                code = getattr(getattr(exc, "rcvd", None), "code", None)
            assert code == expected, f"expected close {expected}, got {code}"
            return
        except TimeoutError:
            break
    raise AssertionError("WebSocket did not close with the expected code")


def six_field_payload(marker: str) -> dict[str, str]:
    return {
        "original_goal": f"{marker} original goal",
        "completed_work": f"{marker} completed work",
        "key_decisions_and_rejected": f"{marker} decisions",
        "important_files": f"{marker} files",
        "open_issues": f"{marker} issues",
        "prior_advice_and_resolution": f"{marker} advice",
    }


def add_verdict_task(
    daemon: AdvisorDaemon,
    session: dict[str, Any],
    *,
    task_id: str,
    verdict: str = "PASS",
    summary: str = "ok",
) -> dict[str, Any]:
    daemon.db.create_task(
        advisor_session_id=session["advisor_session_id"],
        workspace_id=session["workspace_id"],
        ag_session_id=session["ag_session_id"],
        execution_id=f"exec-{task_id}",
        event_id=f"evt-{task_id}",
        generation=int(session["current_generation"]),
        trigger_type="manual",
        stage="review",
        snapshot_hash=f"hash-{task_id}",
        review_state="READY",
        intent=summary,
        task_id=task_id,
    )
    return daemon.db.update_task(
        task_id,
        review_state="READY",
        verdict=verdict,
        verdict_json={
            "summary_one_line": summary,
            "advice_for_ag": "keep history",
            "issues": [],
        },
        user_confirmed=1,
    )


def parse_ws_headers(scope: dict[str, Any]) -> dict[str, str]:
    return {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in scope.get("headers", [])
    }


# ---------------------------------------------------------------------------
# Handshake, static assets, WS roles and bridge manifest
# ---------------------------------------------------------------------------


def test_overlay_handshake_static_assets_and_ws_roles(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        client = h.client()

        # Static overlay assets exist and never embed the runtime token.
        manifest_resp = client.get("/overlay/manifest.json")
        assert manifest_resp.status_code == 200
        manifest = manifest_resp.json()
        assert manifest["roles"] == ["ag_overlay", "pwa_bridge"]
        assert manifest["handshake_endpoint"] == "/overlay/handshake"

        loader_resp = client.get("/overlay/loader.js")
        assert loader_resp.status_code == 200
        assert "__AG_ADVISOR_OVERLAY_LOADER__" in loader_resp.text
        assert "ag-advisor-overlay-bundle" in loader_resp.text
        bundle_resp = client.get("/overlay/bundle.js")
        assert bundle_resp.status_code == 200
        assert len(bundle_resp.content) > 50000
        assert h.local_token.encode("utf-8") not in loader_resp.content
        assert h.local_token.encode("utf-8") not in bundle_resp.content
        assert client.get("/overlay/missing.js").status_code == 404

        # Local admin auth / host guards remain intact.
        assert client.get("/api/status").status_code == 401
        status_resp = client.get("/api/status", headers=h.auth_headers())
        assert status_resp.status_code == 200
        assert status_resp.json()["ok"] is True
        bad_host = client.get("/healthz", headers={"Host": "evil.example"})
        assert bad_host.status_code == 403
        assert bad_host.json()["error"] == "INVALID_HOST"

        # Handshake rejects missing/foreign origins and missing custom headers.
        no_origin = client.post(
            "/overlay/handshake", json={}, headers={"X-Advisor-Overlay": "1"}
        )
        assert no_origin.status_code == 403
        assert no_origin.json()["error"] == "INVALID_ORIGIN"

        evil_origin = client.post(
            "/overlay/handshake",
            json={},
            headers={"Origin": "https://evil.example", "X-Advisor-Overlay": "1"},
        )
        assert evil_origin.status_code == 403
        assert evil_origin.json()["error"] == "INVALID_ORIGIN"

        # A dev server or a foreign extension is not an Advisor UI.
        for foreign in ("http://localhost:3000", "chrome-extension://abcdefghijklmnop"):
            denied = client.post(
                "/overlay/handshake",
                json={},
                headers={"Origin": foreign, "X-Advisor-Overlay": "1"},
            )
            assert denied.status_code == 403, foreign
            assert h.local_token not in denied.text

        missing_header = client.post(
            "/overlay/handshake",
            json={},
            headers={"Origin": f"http://127.0.0.1:{h.local_port}"},
        )
        assert missing_header.status_code == 403
        assert missing_header.json()["error"] == "OVERLAY_HANDSHAKE_FORBIDDEN"

        opt_ok = client.options(
            "/overlay/handshake", headers={"Origin": f"http://127.0.0.1:{h.local_port}"}
        )
        assert opt_ok.status_code == 204
        assert opt_ok.headers["access-control-allow-origin"] == f"http://127.0.0.1:{h.local_port}"
        assert client.options(
            "/overlay/handshake", headers={"Origin": "https://evil.example"}
        ).status_code == 403

        for origin, header_name in (
            (f"http://127.0.0.1:{h.local_port}", "X-Advisor-Overlay"),
            ("vscode-file://vscode-app", "X-Advisor-Overlay"),
            (f"chrome-extension://{bundled_extension_id()}", "X-Advisor-Bridge"),
        ):
            resp = client.post(
                "/overlay/handshake",
                json={},
                headers={"Origin": origin, header_name: "1"},
            )
            assert resp.status_code == 200, (origin, resp.text)
            body = resp.json()
            assert body["ok"] is True
            assert body["local_token"] == h.local_token
            assert body["local_port"] == h.local_port
            assert body["remote_port"] == h.remote_port
            assert body["boot_id"] == h.daemon.boot_id
            assert body["protocol_version"] == 1
            assert body["ws_url_overlay"].endswith("/ws?role=ag_overlay")
            assert body["ws_url_bridge"].endswith("/ws?role=pwa_bridge")
            assert body["tunnel_running"] is False
            assert body["bridge_connected"] is False
            assert body["overlay_connected"] is False
            assert resp.headers["access-control-allow-origin"] == origin

        # Invalid WS role / auth are rejected with 4001.
        bad_role = ws_open(h, "admin")
        try:
            ws_expect_close_code(bad_role, 4001)
        finally:
            ws_close_quiet(bad_role)

        bad_token = ws_open(h, "ag_overlay")
        try:
            bad_token.send(
                json.dumps({"type": "auth", "token": "definitely-wrong", "protocol_version": 1})
            )
            ws_expect_close_code(bad_token, 4001)
        finally:
            ws_close_quiet(bad_token)

        non_auth = ws_open(h, "pwa_bridge")
        try:
            non_auth.send(json.dumps({"hello": "not-auth"}))
            ws_expect_close_code(non_auth, 4001)
        finally:
            ws_close_quiet(non_auth)

        # Legacy role keeps the existing handshake shape (auth_ok + full_resync).
        legacy = ws_auth(h, "legacy")
        try:
            auth_ok = ws_recv(legacy)
            assert auth_ok["type"] == "auth_ok"
            assert auth_ok["boot_id"] == h.daemon.boot_id
            resync = ws_recv(legacy)
            assert resync["type"] == "full_resync"
            legacy.send(json.dumps({"type": "no_such_command"}))
            err, _ = ws_collect_until(
                legacy, lambda m: m.get("type") == "error"
            )
            assert err["error"] == "UNKNOWN_COMMAND"
        finally:
            ws_close_quiet(legacy)

        overlay = ws_auth(h, "ag_overlay")
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init = ws_recv(overlay)
            assert init["type"] == "overlay_init"
            assert init["protocol_version"] == 1
            assert init["bridge_connected"] is False
            assert init["auto_start_tunnel_on_push"] is False
            assert "sessions" in init and "history" in init and "actions" in init
            assert "shadow_checkpoints" in init and "process_logs" in init

            assert ws_recv(bridge)["type"] == "auth_ok"
            ready = ws_recv(bridge)
            assert ready["type"] == "bridge_ready"
            assert ready["protocol_version"] == 1

            assert h.daemon.ws_hub.has_role("ag_overlay") is True
            assert h.daemon.ws_hub.has_role("pwa_bridge") is True
            assert h.daemon.ws_hub.role_counts().get("legacy", 0) == 0

            # Handshake now reflects connected roles.
            body2 = client.post(
                "/overlay/handshake",
                json={},
                headers={"Origin": f"http://127.0.0.1:{h.local_port}", "X-Advisor-Overlay": "1"},
            ).json()
            assert body2["overlay_connected"] is True
            assert body2["bridge_connected"] is True
        finally:
            ws_close_quiet(bridge)
            ws_close_quiet(overlay)

        # Overlay bridge manifest / source sanity.
        ext_dir = PROJECT_ROOT / "browser_bridge"
        ext = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        assert ext["manifest_version"] == 3
        assert set(ext["permissions"]) >= {"tabs", "storage", "alarms", "scripting"}
        assert sorted(ext["host_permissions"]) == sorted(
            ["http://127.0.0.1:28799/*", "https://gemini.google.com/*"]
        )
        assert ext["background"]["service_worker"] == "background.js"
        assert ext["content_scripts"][0]["js"] == ["binding_state.js", "content.js"]
        assert any(
            "gemini.google.com/app" in pattern
            for pattern in ext["content_scripts"][0]["matches"]
        )
        bg = (ext_dir / "background.js").read_text(encoding="utf-8")
        assert "role=pwa_bridge" in bg
        assert "/overlay/handshake" in bg
        assert "X-Advisor-Bridge" in bg
        assert "activate_gemini_tab" in bg and "fork_gemini_chat" in bg
        content_js = (ext_dir / "content.js").read_text(encoding="utf-8")
        assert "AG_ADVISOR_SEND_PROMPT" in content_js
        assert "bridge_stream" in content_js
        # Plain-text heuristic action cards were removed: only structured
        # prompts (permission dialog / explicit confirmation) may create cards.
        assert "bridge_action_required" not in content_js
        assert "gemini_question" not in content_js
        assert "maybeEmitActionRequired" not in content_js
        assert "bridge_permission_prompt" in content_js
        assert "PERMISSION_AUTO_RESOLVE_WINDOW_MS" in content_js
        assert "PERMISSION_AUTO_RESOLVE_MAX_PER_WINDOW" in content_js
        assert "permissionResolveHistory" in content_js
        assert "final_thinking" in content_js and "final_answer" in content_js
        assert "isSameResponseContinuation" in content_js
        assert "gemini_stream_delta" in bg
        assert "gemini_turn_complete" in bg
        assert "action_required" in bg
        assert "final_thinking" in bg and "final_answer" in bg
        src = (PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx").read_text(
            encoding="utf-8"
        )
        assert 'attachShadow({ mode: "closed" })' in src
        assert "ag-advisor-overlay-pos-v1" in src


# ---------------------------------------------------------------------------
# Overlay commands, session switch activate/fork, streaming and action cards
# ---------------------------------------------------------------------------


def test_overlay_commands_bridge_stream_and_session_switch(tmp_path: Path) -> None:
    # Legacy overlay immediate-activate path runs in embedded_legacy;
    # pwa_shell hidden-deferral is covered by test_shell_follow_focus.
    with running_overlay_harness(
        tmp_path, config_overrides={"dialog_shell_mode": "embedded_legacy"}
    ) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess_a = daemon.fork_engine.ensure_session(ws_repo, "ag-A")
        sid_a = sess_a["advisor_session_id"]
        url_b = "https://gemini.google.com/app/switchtest123"
        sess_b = daemon.fork_engine.ensure_session(ws_repo, "ag-B")
        sid_b = sess_b["advisor_session_id"]
        daemon.bind_gemini_url(sid_b, url_b)
        sess_c = daemon.fork_engine.ensure_session(
            ws_repo, "ag-C", parent_ag_session_id="ag-A"
        )
        sid_c = sess_c["advisor_session_id"]
        sess_d = daemon.fork_engine.ensure_session(
            ws_repo, "ag-D", parent_ag_session_id="ag-missing-parent"
        )
        sid_d = sess_d["advisor_session_id"]
        sess_e = daemon.fork_engine.ensure_session(ws_repo, "ag-E")
        sid_e = sess_e["advisor_session_id"]

        # R18: bind overlay explicitly to A so targeted session events reach it.
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid_a, ag_session_id="ag-A")
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # --- R16 (supersedes old switch_session bridge navigation):
            # switch_session only re-binds this overlay's observation context.
            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-B"}))
            init_b, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_b,
            )
            assert init_b["active_session_id"] == sid_b
            assert init_b["bridge_connected"] is True
            assert init_b.get("switched") is True

            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-C"}))
            init_c, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_c,
            )
            assert init_c["active_session_id"] == sid_c
            assert init_c.get("switched") is True

            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-D"}))
            init_d, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_d,
            )
            assert init_d["active_session_id"] == sid_d
            assert init_d.get("switched") is True

            # --- explicit fork_sync retains bridge activation/fork behavior.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "fork_sync",
                        "advisor_session_id": sid_d,
                    }
                )
            )
            fork_d, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "fork_gemini_chat"
                and m.get("advisor_session_id") == sid_d,
            )
            assert fork_d["parent_ag_session_id"] == "ag-missing-parent"
            assert fork_d["parent_gemini_url"] is None
            assert fork_d["fork_snapshot_id"]

            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-C"}))
            init_c2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_c,
            )
            assert init_c2["active_session_id"] == sid_c
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "fork_sync",
                        "advisor_session_id": sid_c,
                    }
                )
            )
            fork_c, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "fork_gemini_chat"
                and m.get("advisor_session_id") == sid_c,
            )
            assert fork_c["target_ag_session_id"] == "ag-C"
            assert fork_c["parent_ag_session_id"] == "ag-A"
            assert fork_c["fork_snapshot_id"]
            assert "/ag-advisor" in fork_c["continue_prompt"]
            assert "ag-A" in fork_c["continue_prompt"]

            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-B"}))
            init_b2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_b,
            )
            assert init_b2["active_session_id"] == sid_b
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "fork_sync",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            sync_seen: list[dict[str, Any]] = []
            activate, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "activate_gemini_tab"
                and m.get("advisor_session_id") == sid_b,
                sink=sync_seen,
            )
            assert activate["gemini_chat_url"] == url_b
            assert activate["ag_session_id"] == "ag-B"
            sync_disp = next(
                (
                    m
                    for m in sync_seen
                    if m.get("type") == "dispatch_prompt"
                    and m.get("advisor_session_id") == sid_b
                    and m.get("mode") == "sync"
                ),
                None,
            )
            if sync_disp is None:
                sync_disp, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "dispatch_prompt"
                    and m.get("advisor_session_id") == sid_b
                    and m.get("mode") == "sync",
                )
            sync_turn = sync_disp.get("turn_id")
            if sync_turn:
                bridge.send(
                    json.dumps(
                        {
                            "type": "gemini_turn_complete",
                            "advisor_session_id": sid_b,
                            "turn_id": sync_turn,
                            "final_answer": "sync helper done",
                        }
                    )
                )
                ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "gemini_turn_complete"
                    and m.get("turn_id") == sync_turn,
                )

            # --- user_send_to_gemini adds user bubble + dispatches prompt to bridge
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid_b,
                        "text": "请检查当前改动的风险",
                    }
                )
            )
            ack_user, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "user_send_to_gemini",
            )
            assert ack_user["ok"] is True
            assert ack_user["advisor_session_id"] == sid_b
            assert ack_user["prompt"] == "请检查当前改动的风险"
            assert ack_user["mode"] == "user"
            dispatched, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("mode") == "user"
                and "请检查当前改动的风险" in str(m.get("prompt") or ""),
            )
            assert dispatched["advisor_session_id"] == sid_b
            turn_1 = dispatched.get("turn_id")
            assert isinstance(turn_1, str) and turn_1
            assert ack_user.get("turn_id") == turn_1
            stored = daemon.overlay_hub.store.get_messages(sid_b)
            assert any(
                m.get("role") == "user" and "请检查当前改动的风险" in m.get("text", "")
                for m in stored
            )

            # --- bridge streams thinking + answer deltas to overlay
            for phase, delta, final in (
                ("thinking", "思考片段1", False),
                ("thinking", "片段2", False),
                ("answer", "最终答复", False),
                ("answer", "（完）", True),
            ):
                bridge.send(
                    json.dumps(
                        {
                            "type": "gemini_stream_delta",
                            "advisor_session_id": sid_b,
                            "turn_id": turn_1,
                            "phase": phase,
                            "delta": delta,
                            "is_final": final,
                        }
                    )
                )
            done, stream_msgs = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_1,
            )
            deltas = [
                m for m in stream_msgs if m.get("type") == "gemini_stream_delta"
            ]
            assert len(deltas) == 4
            assert deltas[-1]["thinking"] == "思考片段1片段2"
            assert deltas[-1]["answer"] == "最终答复（完）"
            assert deltas[-1]["is_final"] is True
            assert done["advisor_session_id"] == sid_b
            assert all(b.get("streaming") is False for b in done.get("bubbles", []))
            msgs_after_stream = daemon.overlay_hub.store.get_messages(sid_b)
            assert any(m.get("kind") == "thinking" for m in msgs_after_stream)
            assert any(m.get("kind") == "answer" for m in msgs_after_stream)

            # --- final snapshot reconciles streamed deltas to the page text
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid_b,
                        "turn_id": "turn-stream-2",
                        "phase": "thinking",
                        "delta": "草稿思考",
                        "is_final": False,
                    }
                )
            )
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid_b,
                        "turn_id": "turn-stream-2",
                        "phase": "answer",
                        "delta": "草稿答复",
                        "is_final": False,
                    }
                )
            )
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid_b,
                        "turn_id": "turn-stream-2",
                        "phase": "answer",
                        "delta": "",
                        "is_final": True,
                        "final_thinking": "与网页一致的思考",
                        "final_answer": "与网页一致的最终答复",
                    }
                )
            )
            done2, stream_msgs2 = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == "turn-stream-2",
            )
            deltas2 = [
                m
                for m in stream_msgs2
                if m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == "turn-stream-2"
            ]
            assert deltas2[-1]["thinking"] == "与网页一致的思考"
            assert deltas2[-1]["answer"] == "与网页一致的最终答复"
            assert all(b.get("streaming") is False for b in done2.get("bubbles", []))
            reconciled = {b.get("kind"): b for b in done2.get("bubbles", [])}
            assert reconciled["thinking"]["text"] == "与网页一致的思考"
            assert reconciled["answer"]["text"] == "与网页一致的最终答复"

            # --- action_required from bridge pops card; overlay resolves it
            bridge.send(
                json.dumps(
                    {
                        "type": "action_required",
                        "advisor_session_id": sid_b,
                        "kind": "manual_confirm",
                        "title": "是否继续删除旧分支？",
                        "options": ["继续", "取消"],
                    }
                )
            )
            bridge_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "action_required",
            )
            assert bridge_ack["ok"] is True
            action_id = bridge_ack["action_id"]
            card_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and m.get("action_id") == action_id,
            )
            assert card_msg["title"] == "是否继续删除旧分支？"
            assert [o["id"] for o in card_msg["options"]] == ["option_1", "option_2"]
            # An option id that was never offered by the card is rejected.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid_b,
                        "action_id": action_id,
                        "option_id": "confirm",
                    }
                )
            )
            bad_option_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action_id") == action_id,
            )
            assert bad_option_ack["ok"] is False
            assert bad_option_ack["error"] == "INVALID_OPTION"
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid_b,
                        "action_id": action_id,
                        "option_id": "option_1",
                    }
                )
            )
            resolve_seen: list[dict[str, Any]] = []
            ack_resolve, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action_id") == action_id,
                sink=resolve_seen,
            )
            assert ack_resolve["ok"] is True
            assert ack_resolve["status"] == "resolved"
            resolved_event = next(
                (
                    m
                    for m in resolve_seen
                    if m.get("type") == "action_resolved"
                    and m.get("action_id") == action_id
                ),
                None,
            )
            if resolved_event is None:
                resolved_event, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "action_resolved"
                    and m.get("action_id") == action_id,
                )
            assert resolved_event["status"] == "resolved"
            cards = daemon.overlay_hub.store.get_actions(sid_b)
            assert any(c["id"] == action_id and c["status"] == "resolved" for c in cards)

            # --- legacy heuristic gemini_question cards are ignored
            actions_before_heuristic = len(daemon.overlay_hub.store.get_actions(sid_b))
            bridge.send(
                json.dumps(
                    {
                        "type": "action_required",
                        "advisor_session_id": sid_b,
                        "kind": "gemini_question",
                        "title": "是否继续？",
                        "options": [{"id": "confirm", "label": "确认继续"}],
                    }
                )
            )
            heuristic_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "action_required"
                and m.get("ignored") is True,
            )
            assert heuristic_ack["ok"] is True
            assert heuristic_ack["ignored"] is True
            assert heuristic_ack["reason"] == "heuristic_action_ignored"
            assert len(daemon.overlay_hub.store.get_actions(sid_b)) == actions_before_heuristic

            # --- ag_forward creates a formal manual task
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "ag_forward",
                        "advisor_session_id": sid_b,
                        "text": "让 AG 补全单元测试",
                    }
                )
            )
            ack_fwd, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "ag_forward",
            )
            assert ack_fwd["ok"] is True
            fwd_task_id = ack_fwd["task_id"]
            assert fwd_task_id
            fwd_task = daemon.db.get_task(fwd_task_id)
            assert fwd_task is not None
            assert fwd_task["stage"] == "manual:ag_forward"
            assert fwd_task["review_state"] == "PENDING_TRIGGER"
            assert "让 AG 补全单元测试" in (fwd_task["intent"] or "")
            assert ack_fwd["mode"] == "ag_forward"

            # --- review_now / deep_review create formal manual tasks
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "review_now",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_review, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "review_now",
            )
            assert ack_review["ok"] is True and ack_review["task_id"]
            review_task = daemon.db.get_task(ack_review["task_id"])
            assert review_task is not None and review_task["stage"] == "manual:review"

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "deep_review",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_deep, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "deep_review",
            )
            assert ack_deep["ok"] is True and ack_deep["task_id"]
            deep_task = daemon.db.get_task(ack_deep["task_id"])
            assert deep_task is not None and deep_task["stage"] == "manual:deep_review"

            # --- cycle_hooks_mode persists auto_submit_mode
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "cycle_hooks_mode",
                        "advisor_session_id": sid_b,
                        "mode": "paused",
                    }
                )
            )
            ack_mode, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "cycle_hooks_mode",
            )
            assert ack_mode["ok"] is True
            assert ack_mode["auto_submit_mode"] == "paused"
            assert daemon.db.get_session(sid_b)["auto_submit_mode"] == "paused"
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "cycle_hooks_mode",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_mode2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "cycle_hooks_mode"
                and m.get("auto_submit_mode") == "auto",
            )
            assert ack_mode2["previous_mode"] == "paused"
            assert daemon.db.get_session(sid_b)["auto_submit_mode"] == "auto"

            # --- tunnel_toggle stops and starts via stub
            assert h.tunnel.running is True
            stops_before = h.tunnel.stop_calls
            starts_before = h.tunnel.start_calls
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "tunnel_stop",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_stop, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "tunnel_stop",
            )
            assert ack_stop["ok"] is True
            assert ack_stop["tunnel_running"] is False
            assert h.tunnel.stop_calls == stops_before + 1
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "tunnel_toggle",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_start, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "tunnel_toggle",
            )
            assert ack_start["ok"] is True
            assert ack_start["tunnel_running"] is True
            assert h.tunnel.start_calls == starts_before + 1

            # --- seal_reset on a clean sealed session clears cloud binding
            url_e = "https://gemini.google.com/app/sealreset123"
            daemon.bind_gemini_url(sid_e, url_e)
            time.sleep(0.02)
            daemon.fork_engine.save_fork_snapshot(
                ws_repo, "ag-E", six_field_payload("SEAL_RESET_E")
            )
            # R18: bind overlay to E to issue E's seal_reset (cross-session cmds rejected).
            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-E"}))
            ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_e,
            )
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "seal_reset",
                        "advisor_session_id": sid_e,
                    }
                )
            )
            ack_seal, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "seal_reset",
            )
            assert ack_seal["ok"] is True
            assert ack_seal["result"] == {"ok": True, "safe_to_delete_cloud_chat": True}
            assert daemon.db.get_session(sid_e)["gemini_chat_url"] is None
            reset_msg, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "reset_cloud_chat"
                and m.get("advisor_session_id") == sid_e,
            )
            assert reset_msg["reason"] == "seal_cloud_chat"

            # R18: switch observation binding back to B for the remaining B checks.
            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-B"}))
            ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_b,
            )

            # --- fork_sync is rejected while a turn is active, then succeeds once idle
            active_now = daemon._active_turn_snapshot()
            if active_now and active_now.get("advisor_session_id") == sid_b:
                overlay.send(
                    json.dumps(
                        {
                            "type": "overlay_action",
                            "action": "fork_sync",
                            "advisor_session_id": sid_b,
                        }
                    )
                )
                busy_sync, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "overlay_command_ack"
                    and m.get("command") == "overlay_action"
                    and m.get("action") == "fork_sync",
                )
                assert busy_sync["ok"] is False
                assert busy_sync["error"] == "SESSION_BUSY"
                for _ in range(8):
                    snap = daemon._active_turn_snapshot()
                    if snap is None:
                        break
                    if snap.get("advisor_session_id") != sid_b:
                        break
                    bridge.send(
                        json.dumps(
                            {
                                "type": "gemini_turn_complete",
                                "advisor_session_id": sid_b,
                                "turn_id": snap["turn_id"],
                            }
                        )
                    )
                    deadline = time.time() + 2.0
                    while time.time() < deadline:
                        cur = daemon._active_turn_snapshot()
                        if cur is None or cur.get("turn_id") != snap["turn_id"]:
                            break
                        time.sleep(0.02)
                assert daemon._active_turn_snapshot() is None
            # --- fork_sync on a bound session activates the tab
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "fork_sync",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_sync, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action"
                and m.get("action") == "fork_sync",
            )
            assert ack_sync["ok"] is True
            assert ack_sync["mode"] == "activate_tab"
        finally:
            ws_close_quiet(bridge)
            ws_close_quiet(overlay)

        # Unknown action is rejected explicitly.
        overlay2 = ws_auth(h, "ag_overlay", advisor_session_id=sid_b)
        try:
            assert ws_recv(overlay2)["type"] == "auth_ok"
            assert ws_recv(overlay2)["type"] == "overlay_init"
            overlay2.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "not_a_real_action",
                        "advisor_session_id": sid_b,
                    }
                )
            )
            ack_bad, _ = ws_collect_until(
                overlay2,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "overlay_action",
            )
            assert ack_bad["ok"] is False
            assert ack_bad["error"] == "UNKNOWN_ACTION"
        finally:
            ws_close_quiet(overlay2)


# ---------------------------------------------------------------------------
# Shadow pre-review: throttling, hidden from formal lists, fast pull, verdict
# ---------------------------------------------------------------------------


def test_shadow_push_fast_pull_and_no_formal_interference(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path, serve=False) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-shadow-1")
        sid = sess["advisor_session_id"]
        ws_id = sess["workspace_id"]
        gen0 = int(sess["current_generation"])

        body = ShadowPushBody(
            workspace_path=ws_repo,
            ag_session_id="ag-shadow-1",
            execution_id="exec-shadow-1",
            event_id="evt-shadow-1",
            stage="stream",
            intent="shadow risk check",
            changed_files=["app.py"],
        )
        resp = daemon.mcp_advisor_shadow_push(body)
        assert resp["ok"] is True
        assert resp["throttled"] is False
        assert resp["shadow"] is True and resp["shadow_only"] is True
        assert resp["shadow_status"] == "running"
        assert resp["shadow_running"] is True and resp["shadow_ready"] is False
        assert resp["generation"] == gen0 and resp["current_generation"] == gen0
        assert "app.py" in resp["risk_hints"]
        assert "files_changed:1" in resp["risk_hints"]
        assert isinstance(resp["latency_ms"], int)
        shadow_task_id = resp["task_id"]
        hash1 = resp["snapshot_hash"]
        assert shadow_task_id and hash1

        # Generation is untouched.
        assert int(daemon.db.get_session(sid)["current_generation"]) == gen0
        row = daemon.db.get_task(shadow_task_id)
        assert row is not None
        assert row["stage"] == "shadow:stream"
        assert row["review_state"] == "PENDING_TRIGGER"
        assert int(row["generation"]) == gen0

        # Hidden from every formal list/counter/inbox.
        assert daemon.db.list_tasks(advisor_session_id=sid) == []
        all_rows = daemon.db.list_tasks(advisor_session_id=sid, include_shadow=True)
        assert [r["task_id"] for r in all_rows] == [shadow_task_id]
        assert daemon.db.count_pending_tasks(workspace_id=ws_id) == 0
        assert daemon.db.count_pending_tasks(workspace_id=ws_id, include_shadow=True) == 1
        assert daemon.list_inbox_payload()["count"] == 0
        assert daemon.get_status()["pending_count"] == 0
        service = RemoteToolService(daemon)
        assert service.get_review_inbox()["count"] == 0

        # Same snapshot hash is never re-dispatched (even with force).
        repeat = daemon.mcp_advisor_shadow_push(
            ShadowPushBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-1",
                execution_id="exec-shadow-repeat",
                event_id="evt-shadow-repeat",
                force=True,
            )
        )
        assert repeat["throttled"] is True
        assert repeat["reason"] == "snapshot_unchanged"
        assert repeat["task_id"] == shadow_task_id
        assert repeat["shadow_running"] is True
        assert repeat["generation"] == gen0

        # Fast pull while running hits the in-memory cache.
        fast_running = daemon.mcp_advisor_pull(
            PullBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-1",
                execution_id="exec-anything",
                checkpoint_mode="fast",
            )
        )
        assert fast_running["ok"] is True
        assert fast_running["review_state"] == "SHADOW_RUNNING"
        assert fast_running["cache_hit"] is True
        assert fast_running["has_verdict"] is False
        assert fast_running["pending"] is True
        assert fast_running["shadow_running"] is True and fast_running["shadow_ready"] is False
        assert fast_running["task_id"] == shadow_task_id
        assert fast_running["snapshot_hash"] == hash1
        assert isinstance(fast_running["latency_ms"], int)

        # Full pull must not expose a shadow task as a formal task.
        with pytest.raises(ApiError) as exc_info:
            daemon.mcp_advisor_pull(
                PullBody(
                    workspace_path=ws_repo,
                    ag_session_id="ag-shadow-1",
                    execution_id="exec-shadow-1",
                    task_id=shadow_task_id,
                )
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "SHADOW_TASK_NOT_FORMAL"
        # Formal pull by execution_id does not match shadow tasks either.
        formal_miss = daemon.mcp_advisor_pull(
            PullBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-1",
                execution_id="exec-shadow-1",
            )
        )
        assert formal_miss["task_id"] is None
        assert formal_miss["message"] == "NO_MATCHING_TASK"

        # Completing the first shadow task populates the verdict cache and
        # streams a shadow_hint bubble without touching formal WS events.
        verdict = service.submit_verdict(
            task_id=shadow_task_id,
            snapshot_hash=hash1,
            verdict="WARN",
            summary_one_line="shadow warns about input validation",
            advice_for_ag="validate inputs",
            issues=[
                {
                    "severity": "medium",
                    "file": "app.py",
                    "line": 2,
                    "message": "potential risk in greet",
                    "suggestion": "add checks",
                }
            ],
            user_confirmed=True,
        )
        assert verdict["ok"] is True and verdict["accepted"] is True
        assert verdict["verdict"] == "WARN"
        assert verdict["review_state"] == "READY"

        entry = daemon.overlay_hub.shadow.get(sid, hash1)
        assert entry is not None
        assert entry["status"] == "ready"
        assert entry["shadow_verdict"] == "WARN"
        assert entry["summary"] == "shadow warns about input validation"
        assert entry["risk_hints"][0] == "shadow_verdict:WARN"
        assert any("potential risk in greet" in hint for hint in entry["risk_hints"])
        messages = daemon.overlay_hub.store.get_messages(sid)
        assert any(
            m.get("kind") == "shadow_hint" and m.get("shadow") is True for m in messages
        )

        fast_ready = daemon.mcp_advisor_pull(
            PullBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-1",
                execution_id="exec-anything",
                task_id=shadow_task_id,
                checkpoint_mode="fast",
            )
        )
        assert fast_ready["ok"] is True
        assert fast_ready["review_state"] == "SHADOW_READY"
        assert fast_ready["cache_hit"] is True
        assert fast_ready["has_verdict"] is False
        assert fast_ready["verdict"] == "WARN"
        assert fast_ready["shadow_verdict"] == "WARN"
        assert fast_ready["shadow_ready"] is True and fast_ready["shadow_running"] is False
        assert fast_ready["summary_one_line"] == "shadow warns about input validation"
        assert fast_ready["issues"] and fast_ready["issues"][0]["file"] == "app.py"
        assert isinstance(fast_ready["latency_ms"], int)

        # Shadow verdict journal row is flagged and hidden from legacy projection.
        events = daemon.db.list_events(boot_id=daemon.boot_id, after_seq=0, limit=1000)
        shadow_verdict_rows = [
            ev
            for ev in events
            if ev.get("event_type") == "verdict_submitted"
            and json.loads(ev.get("payload_json") or "{}").get("shadow") is True
        ]
        assert shadow_verdict_rows
        assert daemon._translate_journal_row(shadow_verdict_rows[-1]) is None

        # A new snapshot within the 15s throttle window is throttled unless forced.
        (h.repo / "app.py").write_text(
            'def greet():\n    return "shadow hash two"\n', encoding="utf-8"
        )
        throttled = daemon.mcp_advisor_shadow_push(
            ShadowPushBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-1",
                execution_id="exec-shadow-2",
                event_id="evt-shadow-2",
            )
        )
        assert throttled["throttled"] is True
        assert throttled["reason"] == "throttled"
        assert throttled["generation"] == gen0

        # Second session: shadow task neither advances generation nor gets
        # staled when a formal push arrives, and formal push stays in gen0.
        sess2 = daemon.fork_engine.ensure_session(ws_repo, "ag-shadow-2")
        sid2 = sess2["advisor_session_id"]
        gen2 = int(sess2["current_generation"])
        (h.repo / "app.py").write_text(
            'def greet():\n    return "session two shadow"\n', encoding="utf-8"
        )
        shadow2 = daemon.mcp_advisor_shadow_push(
            ShadowPushBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-2",
                execution_id="exec-s2-shadow",
                event_id="evt-s2-shadow",
                intent="shadow session 2",
            )
        )
        assert shadow2["generation"] == gen2
        s2_shadow_id = shadow2["task_id"]
        assert int(daemon.db.get_session(sid2)["current_generation"]) == gen2

        formal = daemon.mcp_advisor_push(
            PushBody(
                workspace_path=ws_repo,
                ag_session_id="ag-shadow-2",
                execution_id="exec-s2-formal",
                event_id="evt-s2-formal",
                stage="review",
                intent="formal review session 2",
            ),
            auto_dispatch=False,
        )
        assert formal["ok"] is True
        assert formal["generation"] == gen2
        assert int(daemon.db.get_session(sid2)["current_generation"]) == gen2
        assert daemon.db.get_task(s2_shadow_id)["review_state"] == "PENDING_TRIGGER"
        formal_list = daemon.db.list_tasks(advisor_session_id=sid2)
        assert [t["task_id"] for t in formal_list] == [formal["task_id"]]
        assert len(daemon.db.list_tasks(advisor_session_id=sid2, include_shadow=True)) == 2

        # Shadow push colliding with a formal task's unique execution/event ID
        # returns 409 TASK_ID_CONFLICT (needs a fresh snapshot + force).
        (h.repo / "app.py").write_text(
            'def greet():\n    return "conflict snapshot"\n', encoding="utf-8"
        )
        with pytest.raises(ApiError) as conflict_info:
            daemon.mcp_advisor_shadow_push(
                ShadowPushBody(
                    workspace_path=ws_repo,
                    ag_session_id="ag-shadow-2",
                    execution_id="exec-s2-formal",
                    event_id="evt-s2-formal",
                    force=True,
                )
            )
        assert conflict_info.value.status_code == 409
        assert conflict_info.value.code == "TASK_ID_CONFLICT"

        # Remote tool list remains exactly the twelve controlled tools.
        assert len(REMOTE_TOOL_NAMES) == 24
        assert "advisor_shadow_push" not in REMOTE_TOOL_NAMES


# ---------------------------------------------------------------------------
# In-memory overlay hubs (unit coverage for ring buffer, stream and actions)
# ---------------------------------------------------------------------------


def test_shadow_cache_and_overlay_store_unit() -> None:
    cache = ShadowCheckpointCache(max_entries=3, dispatch_interval_seconds=15.0)
    assert cache.should_dispatch("s1", "h1", now=100.0) == (True, "ok")
    cache.mark_dispatch("s1", "h1", now=100.0)
    assert cache.should_dispatch("s1", "h2", now=105.0) == (False, "throttled")
    assert cache.should_dispatch("s1", "h2", now=105.0, force=True) == (True, "forced")
    assert cache.should_dispatch("s1", "h2", now=116.0) == (True, "ok")
    assert cache.should_dispatch("s2", "h2", now=100.0) == (True, "ok")

    running = cache.set_running("s1", "h1", task_id="t1", risk_hints=["f.py"])
    assert running["status"] == "running"
    assert cache.should_dispatch("s1", "h1", now=9999.0, force=True) == (
        False,
        "snapshot_unchanged",
    )
    assert cache.get("s1", "h1")["task_id"] == "t1"
    ready = cache.set_ready_by_task(
        "t1",
        verdict="BLOCK",
        risk_hints=["issue msg"],
        summary="summary",
        issues=[{"message": "issue msg"}],
    )
    assert ready is not None
    assert ready["status"] == "ready"
    assert ready["shadow_verdict"] == "BLOCK"
    assert ready["risk_hints"][0] == "shadow_verdict:BLOCK"
    assert cache.set_ready_by_task("missing", verdict="PASS") is None
    assert cache.should_dispatch("s1", "h1", now=9999.0) == (False, "snapshot_unchanged")

    for idx in range(5):
        cache.upsert_entry(
            "s1", f"ring{idx}", status="running", task_id=f"ring-task-{idx}"
        )
    entries = cache.list("s1")
    assert len(entries) == 3
    assert [e["snapshot_hash"] for e in entries] == ["ring4", "ring3", "ring2"]
    assert cache.latest("s1")["snapshot_hash"] == "ring4"
    # Trimmed task index falls back / disappears cleanly.
    assert cache.set_ready_by_task("t1", verdict="PASS") is None
    cache.clear_session("s1")
    assert cache.list("s1") == []

    store = OverlayStore()
    d1 = store.apply_stream_delta(
        "s", turn_id="turn1", phase="thinking", delta="abc", task_id="task1"
    )
    assert d1["thinking"] == "abc"
    d2 = store.apply_stream_delta("s", turn_id="turn1", phase="thinking", delta="def")
    assert d2["thinking"] == "abcdef"
    d3 = store.apply_stream_delta(
        "s", turn_id="turn1", phase="answer", delta="ans", is_final=True
    )
    assert d3["thinking"] == "abcdef" and d3["answer"] == "ans"
    assert d3["bubble"]["streaming"] is False
    completed = store.mark_turn_complete("s", "turn1")
    assert completed is not None
    assert len(completed["bubbles"]) == 2
    assert all(b["streaming"] is False for b in completed["bubbles"])
    assert store.mark_turn_complete("s", "missing") is None

    card = store.add_action(
        "s", kind="verdict_confirm", title="WARN?", task_id="task1", options=["ok"]
    )
    assert store.get_actions("s")[0]["id"] == card["id"]
    resolved = store.resolve_action("s", card["id"], status="resolved")
    assert resolved is not None and resolved["status"] == "resolved"
    assert store.resolve_action("s", "missing") is None
    assert len(store.get_messages("s")) >= 2
    store.clear_session("s")
    assert store.get_messages("s") == []
    assert store.get_actions("s") == []


# ---------------------------------------------------------------------------
# Hardened seal_cloud_chat (cross-session snapshot / old snapshot / stale tasks)
# ---------------------------------------------------------------------------


def test_seal_cloud_chat_session_scoped_snapshot_and_stale_pending_tasks(
    tmp_path: Path,
) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        client = h.client()
        ws_repo = str(h.repo)
        headers = h.auth_headers()

        # Cross-session snapshot in the same workspace is not accepted.
        sess_a = daemon.fork_engine.ensure_session(ws_repo, "ag-seal-A")
        daemon.fork_engine.save_fork_snapshot(ws_repo, "ag-seal-A", six_field_payload("A"))
        sess_b = daemon.fork_engine.ensure_session(ws_repo, "ag-seal-B")
        sid_b = sess_b["advisor_session_id"]
        url_b = "https://gemini.google.com/app/crosssession1"
        daemon.bind_gemini_url(sid_b, url_b)
        before_b = daemon.db.get_session(sid_b)
        assert before_b is not None
        resp_cross = client.post(
            f"/api/sessions/{sid_b}/seal_cloud_chat", json={}, headers=headers
        )
        assert resp_cross.status_code == 409, resp_cross.text
        assert resp_cross.json()["error"] == "SNAPSHOT_NOT_SAVED"
        after_b = daemon.db.get_session(sid_b)
        assert after_b is not None
        assert after_b["gemini_chat_url"] == url_b
        assert int(after_b["current_generation"]) == int(before_b["current_generation"])

        # Session C: latest snapshot older than latest task is rejected; after a
        # fresh snapshot, seal succeeds and stales pending tasks only.
        sess_c = daemon.fork_engine.ensure_session(ws_repo, "ag-seal-C")
        sid_c = sess_c["advisor_session_id"]
        ws_id_c = sess_c["workspace_id"]
        url_c = "https://gemini.google.com/app/oldersnapshot1"
        daemon.bind_gemini_url(sid_c, url_c)
        gen_c_before = int(daemon.db.get_session(sid_c)["current_generation"])
        time.sleep(0.02)
        daemon.fork_engine.save_fork_snapshot(ws_repo, "ag-seal-C", six_field_payload("C1"))

        # Create one READY task, one PENDING_TRIGGER task and one GEMINI_READING task.
        ready_task = add_verdict_task(
            daemon,
            daemon.db.get_session(sid_c) or sess_c,
            task_id="task-seal-ready",
            verdict="WARN",
            summary="SEAL_KEEP_SUMMARY",
        )
        for label, state in (("pending", "PENDING_TRIGGER"), ("reading", "GEMINI_READING")):
            daemon.db.create_task(
                advisor_session_id=sid_c,
                workspace_id=ws_id_c,
                ag_session_id="ag-seal-C",
                execution_id=f"exec-stale-{label}",
                event_id=f"evt-stale-{label}",
                generation=gen_c_before,
                trigger_type="mcp",
                stage="review",
                snapshot_hash=f"hash-stale-{label}",
                review_state=state,
                intent=f"stale {label}",
                task_id=f"task-seal-{label}",
            )
        # Seed a shadow cache entry that seal should clear.
        daemon.overlay_hub.shadow.upsert_entry(
            sid_c, "hash-shadow-c", status="ready", task_id="task-shadow-c", shadow_verdict="PASS"
        )

        time.sleep(0.02)
        resp_old = client.post(
            f"/api/sessions/{sid_c}/seal_cloud_chat", json={}, headers=headers
        )
        assert resp_old.status_code == 409, resp_old.text
        assert resp_old.json()["error"] == "SNAPSHOT_NOT_SAVED"
        still_c = daemon.db.get_session(sid_c)
        assert still_c is not None and still_c["gemini_chat_url"] == url_c
        assert int(still_c["current_generation"]) == gen_c_before
        assert daemon.db.get_task("task-seal-pending")["review_state"] == "PENDING_TRIGGER"

        # Save a fresh snapshot after the latest task, then seal.
        time.sleep(0.02)
        snapshot_c2 = daemon.fork_engine.save_fork_snapshot(
            ws_repo, "ag-seal-C", six_field_payload("C2")
        )
        resp_ok = client.post(
            f"/api/sessions/{sid_c}/seal_cloud_chat", json={}, headers=headers
        )
        assert resp_ok.status_code == 200, resp_ok.text
        assert resp_ok.json() == {"ok": True, "safe_to_delete_cloud_chat": True}

        sealed = daemon.db.get_session(sid_c)
        assert sealed is not None
        assert sealed["gemini_chat_url"] is None
        assert int(sealed["current_generation"]) == gen_c_before + 1
        for label in ("pending", "reading"):
            row = daemon.db.get_task(f"task-seal-{label}")
            assert row is not None
            assert row["review_state"] == "STALE"
            assert row["verdict"] == "STALE"
            assert row["verdict_json"] is None
            assert row["user_confirmed"] == 0
            assert row["error_msg"] == "CLOUD_CHAT_SEALED"
        kept_ready = daemon.db.get_task("task-seal-ready")
        assert kept_ready is not None
        assert kept_ready["review_state"] == "READY"
        assert kept_ready["verdict"] == "WARN"
        assert "SEAL_KEEP_SUMMARY" in str(kept_ready["verdict_json"])
        assert daemon.db.get_fork_snapshot(snapshot_c2["snapshot_id"]) is not None
        assert daemon.overlay_hub.shadow.list(sid_c) == []
        # History still contains all tasks.
        all_ids = {t["task_id"] for t in daemon.db.list_tasks(advisor_session_id=sid_c)}
        assert {"task-seal-ready", "task-seal-pending", "task-seal-reading"} <= all_ids

        # Force bypass still works for a fresh unbound session.
        sess_f = daemon.fork_engine.ensure_session(ws_repo, "ag-seal-F")
        sid_f = sess_f["advisor_session_id"]
        daemon.bind_gemini_url(sid_f, "https://gemini.google.com/app/forceseal1")
        gen_f_before = int(daemon.db.get_session(sid_f)["current_generation"])
        resp_force = client.post(
            f"/api/sessions/{sid_f}/seal_cloud_chat",
            json={"force": True},
            headers=headers,
        )
        assert resp_force.status_code == 200, resp_force.text
        assert resp_force.json() == {"ok": True, "safe_to_delete_cloud_chat": True}
        assert daemon.db.get_session(sid_f)["gemini_chat_url"] is None
        assert int(daemon.db.get_session(sid_f)["current_generation"]) == gen_f_before + 1


# ---------------------------------------------------------------------------
# Remote guard body cap + read_workspace_file hardening
# ---------------------------------------------------------------------------


class _DummyRemoteAuth:
    def verify_access_token(self, token: str | None) -> dict[str, Any] | None:
        if token == "good-token":
            return {"sub": "test"}
        return None


class _DummyKillSwitch:
    def is_paused(self) -> bool:
        return False


class _DummyRemoteDaemon:
    def __init__(self) -> None:
        self.remote_auth = _DummyRemoteAuth()
        self.kill_switch = _DummyKillSwitch()
        self.logs: list[Any] = []

    def _public_url(self) -> None:
        return None

    def _audit_workspace_id(self) -> str:
        return "workspace_dummy"

    def log(self, *args: Any, **kwargs: Any) -> None:
        self.logs.append((args, kwargs))


def _http_scope(path: str, method: str = "POST", headers: dict[str, str] | None = None) -> dict[str, Any]:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "scheme": "http",
        "server": ("127.0.0.1", 28800),
        "client": ("127.0.0.1", 45678),
        "root_path": "",
        "headers": raw_headers,
    }


def _run_asgi(middleware: Any, scope: dict[str, Any], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    queue = list(messages)

    async def receive() -> dict[str, Any]:
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    asyncio.run(middleware(scope, receive, send))
    return sent


def _response_parts(sent: list[dict[str, Any]]) -> tuple[int, dict[str, str], dict[str, Any]]:
    start = next(m for m in sent if m.get("type") == "http.response.start")
    body_msg = next(m for m in sent if m.get("type") == "http.response.body")
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])
    }
    return int(start["status"]), headers, json.loads(body_msg["body"].decode("utf-8"))


def test_remote_guard_body_cap_and_read_file_limits(tmp_path: Path) -> None:
    # _read_http_body unit behavior.
    async def read_body(messages: list[dict[str, Any]], max_bytes: int) -> bytes:
        queue = list(messages)

        async def receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        return await _read_http_body(receive, max_bytes=max_bytes)

    small = asyncio.run(
        read_body(
            [
                {"type": "http.request", "body": b"abc", "more_body": True},
                {"type": "http.request", "body": b"def", "more_body": False},
            ],
            max_bytes=10,
        )
    )
    assert small == b"abcdef"
    with pytest.raises(_BodyTooLargeError):
        asyncio.run(
            read_body(
                [
                    {"type": "http.request", "body": b"123456", "more_body": True},
                    {"type": "http.request", "body": b"78901", "more_body": False},
                ],
                max_bytes=10,
            )
        )

    dummy = _DummyRemoteDaemon()
    inner_calls: list[dict[str, Any]] = []

    async def inner_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        body = await _read_http_body(receive, max_bytes=MAX_REMOTE_BODY_BYTES)
        inner_calls.append({"scope": scope, "body": body})
        payload = json.dumps({"ok": True, "echo_len": len(body)}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    middleware = RemoteGuardMiddleware(inner_app, dummy)
    auth = {"authorization": "Bearer good-token", "content-type": "application/json"}

    # Content-Length beyond 2MB is rejected with 413 before reading the body.
    far_too_large = MAX_REMOTE_BODY_BYTES + 1
    sent = _run_asgi(
        middleware,
        _http_scope("/mcp", "POST", {**auth, "content-length": str(far_too_large)}),
        [{"type": "http.request", "body": b"", "more_body": False}],
    )
    status, _headers, body = _response_parts(sent)
    assert status == 413
    assert body["error"] == "PAYLOAD_TOO_LARGE"
    assert body["error_code"] == "PAYLOAD_TOO_LARGE"
    assert inner_calls == []

    # Chunked body without Content-Length exceeding 2MB also gets 413.
    chunk = b"a" * (600 * 1024)
    sent = _run_asgi(
        middleware,
        _http_scope("/mcp", "POST", auth),
        [
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": False},
        ],
    )
    status, _headers, body = _response_parts(sent)
    assert status == 413
    assert body["error"] == "PAYLOAD_TOO_LARGE"
    assert inner_calls == []

    # Valid small body is read and replayed intact to the inner app.
    sent = _run_asgi(
        middleware,
        _http_scope("/mcp", "POST", auth),
        [{"type": "http.request", "body": b'{"jsonrpc":"2.0"}', "more_body": False}],
    )
    status, _headers, body = _response_parts(sent)
    assert status == 200 and body["ok"] is True
    assert inner_calls and inner_calls[-1]["body"] == b'{"jsonrpc":"2.0"}'

    # Path isolation / auth remain intact on the remote guard.
    sent = _run_asgi(
        middleware,
        _http_scope("/api/status", "GET", {"authorization": "Bearer good-token"}),
        [],
    )
    status, _headers, body = _response_parts(sent)
    assert status == 404 and body["error"] == "NOT_FOUND"

    sent = _run_asgi(middleware, _http_scope("/mcp", "POST", {}), [])
    status, headers, body = _response_parts(sent)
    assert status == 401 and body["error"] == "UNAUTHORIZED"
    assert "oauth-protected-resource" in headers.get("www-authenticate", "")

    # read_workspace_file hardening on each limit.
    with running_overlay_harness(tmp_path, serve=False) as h:
        repo = h.repo
        (repo / "binary.bin").write_bytes(b"\x00\x01\x02\x03" * 32)
        (repo / "big.txt").write_text("x" * 100 + "\n" + "y" * 100, encoding="utf-8")
        (repo / "big.txt").write_text(
            ("0123456789" * 10 + "\n") * 22000, encoding="utf-8"
        )
        (repo / "longline.txt").write_text("z" * 8500 + "\n", encoding="utf-8")
        (repo / "hugeout.txt").write_text(
            ("y" * 2000 + "\n") * 160, encoding="utf-8"
        )
        (repo / "ok.txt").write_text("hello\nworld\n", encoding="utf-8")
        (repo / "many.txt").write_text(
            "\n".join(f"line {idx}" for idx in range(320)) + "\n", encoding="utf-8"
        )
        fake_secret = "sk-" + "proj-" + ("AbCdEf123456" * 3)
        (repo / "deploy-notes.txt").write_text(
            f"API_KEY = '{fake_secret}'\n", encoding="utf-8"
        )
        service = RemoteToolService(h.daemon)
        ws_repo = str(repo)

        cases = [
            ("binary.bin", "BINARY_FILE"),
            ("big.txt", "FILE_TOO_LARGE"),
            ("longline.txt", "LINE_TOO_LONG"),
            ("hugeout.txt", "OUTPUT_TOO_LARGE"),
        ]
        for rel, expected in cases:
            result = service.read_workspace_file(ws_repo, rel)
            assert result["ok"] is False, (rel, result)
            assert result["error"] == expected, (rel, result)
            assert result["error_code"] == expected

        ok = service.read_workspace_file(ws_repo, "ok.txt")
        assert ok["ok"] is True
        assert ok["line_count"] == 2
        assert "hello\nworld" in ok["content"]

        bounded = service.read_workspace_file(ws_repo, "many.txt")
        assert bounded["ok"] is True
        assert bounded["line_count"] == h.daemon.config.max_read_lines
        assert bounded["end_line"] == h.daemon.config.max_read_lines
        too_many = service.read_workspace_file(
            ws_repo, "many.txt", 1, h.daemon.config.max_read_lines + 1
        )
        assert too_many["ok"] is False and too_many["error"] == "READ_RANGE_ERROR"
        secret = service.read_workspace_file(ws_repo, "deploy-notes.txt")
        assert secret["ok"] is True
        assert fake_secret not in secret["content"]
        assert "[REDACTED" in secret["content"]

        # Every remote tool call records remote activity for tunnel idling.
        calls_before = getattr(h.daemon, "_remote_activity_calls", None)
        mark_calls = {"n": 0}
        original = h.daemon.record_remote_activity

        def wrapped() -> None:
            mark_calls["n"] += 1
            original()

        h.daemon.record_remote_activity = wrapped  # type: ignore[method-assign]
        service.get_review_inbox()
        service.read_workspace_file(ws_repo, "ok.txt")
        service.project_memory_op("list", ws_repo)
        assert mark_calls["n"] == 3
        _ = calls_before


# ---------------------------------------------------------------------------
# auto_start_tunnel_on_push config behavior
# ---------------------------------------------------------------------------


def test_auto_start_tunnel_on_push_toggle(tmp_path: Path) -> None:
    # Default false: a formal push does not start the tunnel.
    with running_overlay_harness(tmp_path / "off", serve=False) as h_off:
        h_off.daemon.fork_engine.ensure_session(str(h_off.repo), "ag-auto-off")
        resp = h_off.daemon.mcp_advisor_push(
            PushBody(
                workspace_path=str(h_off.repo),
                ag_session_id="ag-auto-off",
                execution_id="exec-auto-off",
                event_id="evt-auto-off",
                stage="review",
                intent="auto off",
            ),
            auto_dispatch=False,
        )
        assert resp["ok"] is True
        time.sleep(0.25)
        assert h_off.tunnel.start_calls == 0
        assert h_off.tunnel.running is False

    # Enabled: a formal push asynchronously starts the tunnel.
    with running_overlay_harness(
        tmp_path / "on",
        serve=False,
        config_overrides={"auto_start_tunnel_on_push": True},
    ) as h_on:
        assert h_on.daemon.config.auto_start_tunnel_on_push is True
        h_on.daemon.fork_engine.ensure_session(str(h_on.repo), "ag-auto-on")
        resp2 = h_on.daemon.mcp_advisor_push(
            PushBody(
                workspace_path=str(h_on.repo),
                ag_session_id="ag-auto-on",
                execution_id="exec-auto-on",
                event_id="evt-auto-on",
                stage="review",
                intent="auto on",
            ),
            auto_dispatch=False,
        )
        assert resp2["ok"] is True
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and h_on.tunnel.start_calls < 1:
            time.sleep(0.05)
        assert h_on.tunnel.start_calls >= 1
        assert h_on.tunnel.running is True
        # Tunnel initiation is logged as a local remote_call event.
        logs = h_on.daemon.db.list_logs(workspace_id=resp2["workspace_id"], log_type="remote_call", limit=50)
        assert any("tunnel started" in str(row.get("title", "")).lower() for row in logs)


# ---------------------------------------------------------------------------
# Launcher defaults and config example
# ---------------------------------------------------------------------------


def test_launcher_overlay_defaults_and_patch_watch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import start_advisor

    parser = start_advisor.build_parser()
    defaults = parser.parse_args([])
    assert not hasattr(defaults, "legacy_ui")
    assert defaults.no_ui is False
    with pytest.raises(SystemExit):
        parser.parse_args(["--legacy-ui"])
    assert parser.parse_args(["--no-ui"]).no_ui is True
    assert parser.parse_args(["--headless"]).no_ui is True

    monkeypatch.setenv("AG_ADVISOR_DISABLE_AG_PATCH_WATCH", "1")
    assert start_advisor._overlay_patch_disabled() is True
    assert start_advisor._overlay_patch_preflight() == "disabled"
    monkeypatch.delenv("AG_ADVISOR_DISABLE_AG_PATCH_WATCH", raising=False)
    assert start_advisor._overlay_patch_disabled() is False

    example = json.loads((PROJECT_ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert example["auto_start_tunnel_on_push"] is False
    assert example["tunnel_idle_timeout_minutes"] == 30


# ---------------------------------------------------------------------------
# P0/P1: PWA window lock, silent background routing, strict 1:1 session binding
# ---------------------------------------------------------------------------


def test_bridge_static_pwa_lock_silent_and_strict_binding_guards() -> None:
    import re

    ext_dir = PROJECT_ROOT / "browser_bridge"
    bg = (ext_dir / "background.js").read_text(encoding="utf-8")
    content_js = (ext_dir / "content.js").read_text(encoding="utf-8")

    # PWA-only window discovery: exclude ordinary browser windows, surface
    # PWA_WINDOW_NOT_FOUND instead of silently falling back to a browser tab.
    assert "chrome.windows.getAll" in bg
    assert "PWA_WINDOW_NOT_FOUND" in bg
    assert "AG_ADVISOR_PING" in bg and "is_pwa" in bg
    assert "display-mode:" in content_js
    assert '"normal" && !rec.anyPwaMode' in bg

    # Strict 1:1 session binding + pre-send URL verification.
    for token in (
        "expected_chat_url",
        "CHAT_MISMATCH",
        "CHAT_ALREADY_BOUND",
        "SESSION_ID_REQUIRED",
        "bridge_pwa_windows",
    ):
        assert token in bg, token
    for token in (
        "expected_chat_url",
        "CHAT_MISMATCH",
        "matchesExpectedChatUrl",
        "chat_url: location.href",
    ):
        assert token in content_js, token

    # No active-session fallback for routing / event attribution.
    assert "|| activeAdvisorSessionId" not in bg

    # Silent background operation: no focus stealing or active-tab activation.
    assert not re.search(r"focused\s*:\s*true", bg)
    assert not re.search(r"active\s*:\s*true", bg)
    assert "chrome.windows.update" not in bg
    assert "window.focus" not in content_js


def test_bridge_pwa_binding_conflict_and_strict_session_events(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess_a = daemon.fork_engine.ensure_session(ws_repo, "ag-pwa-A")
        sess_b = daemon.fork_engine.ensure_session(ws_repo, "ag-pwa-B")
        sid_a = sess_a["advisor_session_id"]
        sid_b = sess_b["advisor_session_id"]
        assert sess_a.get("gemini_chat_url") is None
        # A child/handoff session must never inherit the parent's Gemini chat URL.
        child = daemon.fork_engine.ensure_session(
            ws_repo, "ag-pwa-child", parent_ag_session_id="ag-pwa-A"
        )
        assert child.get("gemini_chat_url") is None

        url_a = "https://gemini.google.com/app/pwa-chat-A1"
        daemon.bind_gemini_url(sid_a, url_a)
        with pytest.raises(ApiError) as excinfo:
            daemon.bind_gemini_url(
                sid_b, "https://gemini.google.com/u/0/app/pwa-chat-A1?hl=zh-CN"
            )
        assert excinfo.value.code == "CHAT_ALREADY_BOUND"
        # Same session may re-bind the same chat identity (e.g. /u/0 variant).
        rebind = daemon.bind_gemini_url(
            sid_a, "https://gemini.google.com/u/0/app/pwa-chat-A1?hl=en"
        )
        assert rebind["ok"] is True
        url_norm = rebind["session"]["gemini_chat_url"]

        # R18: overlay binds explicitly to its own session so strict targeted
        # events reach it while unbound overlays stay fail-closed.
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid_a)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # PWA window diagnostics are accepted without a session and cached.
            bridge.send(
                json.dumps(
                    {
                        "type": "bridge_pwa_windows",
                        "pwa_window_id": 77,
                        "windows": [
                            {
                                "window_id": 77,
                                "window_type": "app",
                                "tab_count": 1,
                                "gemini_tab_count": 1,
                            }
                        ],
                        "candidate_windows": [
                            {"window_id": 77, "window_type": "app", "score": 80}
                        ],
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "bridge_pwa_windows",
            )
            assert ack["ok"] is True
            assert ack["pwa_window_id"] == 77
            assert daemon._bridge_pwa_windows["pwa_window_id"] == 77

            # Stateful bridge events require an explicit session id.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "turn_id": "t-no-sid",
                        "phase": "answer",
                        "delta": "x",
                    }
                )
            )
            err_no_sid, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error"
                and m.get("command") == "gemini_stream_delta",
            )
            assert err_no_sid["error"] == "SESSION_ID_REQUIRED"

            # Stream for a different Gemini chat URL is rejected as cross-talk.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid_a,
                        "gemini_chat_url": "https://gemini.google.com/app/other-chat-999",
                        "turn_id": "t-wrong",
                        "phase": "answer",
                        "delta": "x",
                    }
                )
            )
            err_chat, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error"
                and m.get("command") == "gemini_stream_delta",
            )
            assert err_chat["error"] == "CHAT_SESSION_MISMATCH"

            # Binding a chat owned by another session is rejected with context.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid_b,
                        "gemini_chat_url": url_norm,
                    }
                )
            )
            err_bind, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error"
                and m.get("command") == "gemini_chat_bound",
            )
            assert err_bind["error"] == "CHAT_ALREADY_BOUND"
            assert err_bind["advisor_session_id"] == sid_b

            # Matching stream is accepted and delivered to the overlay.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid_a,
                        "gemini_chat_url": url_norm,
                        "turn_id": "t-ok",
                        "phase": "answer",
                        "delta": "hello",
                        "is_final": True,
                    }
                )
            )
            complete, seen = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == "t-ok",
            )
            assert complete["advisor_session_id"] == sid_a
            assert any(
                m.get("type") == "gemini_stream_delta"
                and m.get("advisor_session_id") == sid_a
                for m in seen
            )

            # Duplicate bind for the same chat identity is idempotent.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid_a,
                        "gemini_chat_url": url_norm,
                    }
                )
            )
            ack_bind, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_chat_bound",
            )
            assert ack_bind["ok"] is True
            assert ack_bind["gemini_chat_url"] == url_norm

            # Dispatch payload carries explicit session, chat URL, expected URL
            # and silent=true so the extension never focuses/navigates visibly.
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid_a,
                        "text": "检查 PWA 静默路由",
                    }
                )
            )
            dispatched, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("mode") == "user"
                and "PWA" in str(m.get("prompt") or ""),
            )
            assert dispatched["advisor_session_id"] == sid_a
            assert dispatched["gemini_chat_url"] == url_norm
            assert dispatched["expected_chat_url"] == url_norm
            assert dispatched["silent"] is True
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def _ws_collect_all(
    ws: Any,
    predicates: list[Callable[[dict[str, Any]], bool]],
    *,
    timeout: float = 6.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect one message for each predicate (in any arrival order)."""
    pending = list(predicates)
    matched: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            msg = ws_recv(ws, timeout=remaining)
        except TimeoutError:
            break
        seen.append(msg)
        for idx, pred in enumerate(list(pending)):
            if pred(msg):
                matched.append(msg)
                pending.pop(idx)
                break
    if pending:
        missing = len(pending)
        raise AssertionError(
            f"timed out waiting for {missing} WS message(s); "
            + "saw types="
            + repr([(m.get("type"), m.get("command"), m.get("request_id")) for m in seen])
        )
    return matched, seen


def test_p2_static_ui_and_permission_guards() -> None:
    import re

    ext_dir = PROJECT_ROOT / "browser_bridge"
    bg = (ext_dir / "background.js").read_text(encoding="utf-8")
    content_js = (ext_dir / "content.js").read_text(encoding="utf-8")
    main_py = (PROJECT_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")

    for token in (
        "AG_ADVISOR_GET_UI_STATE",
        "AG_ADVISOR_SET_UI_STATE",
        "AG_ADVISOR_ANSWER_PERMISSION",
        "UI_MODEL_CONTROL_UNAVAILABLE",
        "UI_THINKING_CONTROL_UNAVAILABLE",
        "PERMISSION_BLOCK_RE",
        "captcha",
        "bridge_gemini_ui_state",
        "bridge_permission_prompt",
        "bridge_permission_prompt_resolved",
        "findModelControl",
        "findThinkingControl",
    ):
        assert token in content_js, token
    for token in (
        "set_gemini_ui",
        "get_gemini_ui_state",
        "permission_decision",
        "bridge_permission_prompt",
        "bridge_gemini_ui_state",
        "permission_prompt_resolved",
        "reportMappedUiStates",
    ):
        assert token in bg, token
    for token in (
        "_SAFE_READONLY_REMOTE_TOOLS",
        "_WRITE_REMOTE_TOOLS",
        "_PERMISSION_POLICY_FILENAME",
        "permission_policy.json",
        "policy:read_only",
        "policy:custom",
        "always_allow_tool",
        "set_gemini_model",
        "set_gemini_thinking",
        "permission_prompt_resolved",
    ):
        assert token in main_py, token
    # Memory/write tools must not be in the built-in silent read-only allowlist.
    assert "project_memory_op" not in re.search(
        r"_SAFE_READONLY_REMOTE_TOOLS\s*=\s*frozenset\([^)]*\)", main_py, re.S
    ).group(0)
    # New UI/permission paths keep silent, sandbox-safe behavior.
    assert not re.search(r"focused\s*:\s*true", bg)
    assert not re.search(r"active\s*:\s*true", bg)
    assert "window.focus" not in content_js


def test_p2_gemini_ui_controls_state_sync_and_dispatch_prefs(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-ui-ctrl")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/ui-chat-01"
        daemon.bind_gemini_url(sid, url)
        # R18: bind overlay explicitly to session for targeted UI state sync.
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init = ws_recv(overlay)
            assert init["type"] == "overlay_init"
            assert "gemini_ui_state" in init and "permission_policy" in init
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "set_gemini_model",
                        "advisor_session_id": sid,
                        "model": "2.5 Pro",
                    }
                )
            )
            cmd, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "set_gemini_ui" and m.get("model") == "2.5 Pro",
            )
            assert cmd["advisor_session_id"] == sid
            assert cmd["gemini_chat_url"] == url
            assert cmd["silent"] is True
            ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "set_gemini_model",
            )
            assert ack["ok"] is True and ack["queued"] is True
            assert ack["gemini_ui_state"]["requested_model"] == "2.5 Pro"

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": {
                            "available": True,
                            "model": "2.5 Pro",
                            "models": ["2.5 Pro", "2.5 Flash"],
                            "thinking": "on",
                            "thinking_options": ["on", "off"],
                            "controls": {"model": True, "thinking": True},
                        },
                    }
                )
            )
            state_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_ui_state"
                and m.get("advisor_session_id") == sid
                and (m.get("state") or {}).get("model") == "2.5 Pro",
            )
            assert state_msg["state"]["thinking"] == "on"
            assert state_msg["state"]["requested_model"] == "2.5 Pro"
            ack_state, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack" and m.get("command") == "gemini_ui_state",
            )
            assert ack_state["ok"] is True

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "set_gemini_thinking",
                        "advisor_session_id": sid,
                        "thinking": "high",
                    }
                )
            )
            cmd2, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "set_gemini_ui" and m.get("thinking") == "high",
            )
            assert cmd2["model"] is None
            ack2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "set_gemini_thinking",
            )
            assert ack2["gemini_ui_state"]["requested_thinking"] == "high"

            # Strict explicit session requirement for UI state events.
            bridge.send(json.dumps({"type": "gemini_ui_state", "state": {"available": True, "model": "x"}}))
            err, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error" and m.get("command") == "gemini_ui_state",
            )
            assert err["error"] == "SESSION_ID_REQUIRED"

            # Dispatch carries stored UI prefs so content applies them before sending.
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "继续检查 UI 控件",
                    }
                )
            )
            dispatched, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt" and m.get("mode") == "user",
            )
            assert dispatched["ui_prefs"]["model"] == "2.5 Pro"
            # R22 canonicalizes the highest thinking target to title-case.
            assert dispatched["ui_prefs"]["thinking"] == "High"

            # Fresh overlay init rehydrates actual + requested UI state.
            overlay2 = ws_auth(h, "ag_overlay", advisor_session_id=sid)
            try:
                assert ws_recv(overlay2)["type"] == "auth_ok"
                init2 = ws_recv(overlay2)
                assert init2["type"] == "overlay_init"
                assert init2["gemini_ui_state"]["model"] == "2.5 Pro"
                assert init2["gemini_ui_state"]["requested_thinking"] == "high"
                assert "rules" in init2["permission_policy"]
            finally:
                ws_close_quiet(overlay2)
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_p2_permission_prompt_layered_allowlist_revoke_and_resolution(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-perm-1")
        sid = sess["advisor_session_id"]
        workspace_id = str(sess.get("workspace_id") or daemon._audit_workspace_id())
        url = "https://gemini.google.com/app/perm-chat-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # Built-in read-only tool is auto-allowed silently, without a card.
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-ro-1",
                        "tool_name": "read workspace file",
                        "prompt_text": "要允许 Gemini 使用“read workspace file”吗？",
                        "buttons": [
                            {"label": "仅此一次", "kind": "allow_once"},
                            {"label": "始终允许", "kind": "always_allow"},
                            {"label": "拒绝", "kind": "deny"},
                        ],
                    }
                )
            )
            matched, _ = _ws_collect_all(
                bridge,
                [
                    lambda m: m.get("type") == "permission_decision"
                    and m.get("request_id") == "perm-ro-1",
                    lambda m: m.get("type") == "bridge_ack"
                    and m.get("command") == "permission_prompt"
                    and m.get("request_id") == "perm-ro-1",
                ],
            )
            decision = next(m for m in matched if m.get("type") == "permission_decision")
            ro_ack = next(m for m in matched if m.get("type") == "bridge_ack")
            assert decision["decision"] == "allow"
            assert decision["remember"] is False
            assert decision["source"] == "policy:read_only"
            assert ro_ack["auto_allowed"] is True
            assert daemon.overlay_hub.store.get_actions(sid) == []

            # Write/memory tool requires explicit confirmation via overlay card.
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-mem-1",
                        "tool_name": "project memory op",
                        "prompt_text": "要允许 Gemini 使用“project memory op”吗？",
                        "buttons": [
                            {"label": "仅此一次", "kind": "allow_once"},
                            {"label": "始终允许", "kind": "always_allow"},
                            {"label": "拒绝", "kind": "deny"},
                        ],
                    }
                )
            )
            card_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and m.get("kind") == "permission_confirm",
            )
            card = card_msg["card"]
            assert card_msg["advisor_session_id"] == sid
            assert card["detail"]["tool_name"] == "project_memory_op"
            assert card["detail"]["write_tool"] is True
            assert [o["id"] for o in card["options"]] == ["allow_once", "always_allow_tool", "deny"]
            mem_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "permission_prompt"
                and m.get("request_id") == "perm-mem-1",
            )
            assert mem_ack["auto_allowed"] is False and mem_ack["action_id"] == card["id"]

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid,
                        "action_id": card["id"],
                        "option_id": "always_allow_tool",
                    }
                )
            )
            dec_mem, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "permission_decision"
                and m.get("request_id") == "perm-mem-1",
            )
            assert dec_mem["decision"] == "allow" and dec_mem["remember"] is True
            assert dec_mem["source"] == "overlay_card"
            res_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "resolve_action"
                and m.get("action_id") == card["id"],
            )
            assert res_ack["ok"] is True
            assert res_ack["permission_decision"]["remember"] is True
            assert res_ack["permission_policy"]["custom_count"] == 1
            assert res_ack["permission_policy"]["rules"][0]["tool_name"] == "project_memory_op"
            assert res_ack["permission_policy"]["rules"][0]["workspace_id"] == workspace_id
            policy_file = daemon.home_dir / "permission_policy.json"
            assert policy_file.is_file()
            assert "project_memory_op" in policy_file.read_text(encoding="utf-8")
            assert daemon.overlay_hub.store.get_actions(sid)[-1]["status"] == "resolved"

            # Same tool later is auto-allowed under the scoped rule, with no new card.
            actions_before = len(daemon.overlay_hub.store.get_actions(sid))
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-mem-2",
                        "tool_name": "project memory op",
                        "prompt_text": "要允许 Gemini 使用“project memory op”吗？",
                        "buttons": [{"label": "仅此一次", "kind": "allow_once"}],
                    }
                )
            )
            dec2, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "permission_decision"
                and m.get("request_id") == "perm-mem-2",
            )
            assert dec2["decision"] == "allow" and dec2["remember"] is True
            assert dec2["source"] == "policy:custom"
            assert len(daemon.overlay_hub.store.get_actions(sid)) == actions_before

            # A different write tool still asks; prompt closure resolves its card.
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-verdict-1",
                        "tool_name": "submit verdict",
                        "prompt_text": "要允许 Gemini 使用“submit verdict”吗？",
                        "buttons": [
                            {"label": "允许", "kind": "allow_once"},
                            {"label": "拒绝", "kind": "deny"},
                        ],
                    }
                )
            )
            verdict_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and m.get("kind") == "permission_confirm"
                and (m.get("detail") or {}).get("request_id") == "perm-verdict-1",
            )
            vcard = verdict_msg["card"]
            assert vcard["detail"]["tool_name"] == "submit_verdict"
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt_resolved",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-verdict-1",
                        "decision": "deny",
                        "ok": True,
                        "reason": "prompt_closed",
                    }
                )
            )
            resolved_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_resolved"
                and m.get("action_id") == vcard["id"],
            )
            assert resolved_msg["status"] == "resolved"
            assert daemon.overlay_hub.store.get_actions(sid)[-1]["status"] == "resolved"

            # Revoke custom rules; same tool must ask again.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "clear_permission_rules",
                        "advisor_session_id": sid,
                    }
                )
            )
            clear_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "clear_permission_rules",
            )
            assert clear_ack["ok"] is True and clear_ack["removed"] == 1
            assert clear_ack["permission_policy"]["custom_count"] == 0
            assert daemon._find_permission_rule(workspace_id, "project_memory_op") is None
            actions_before = len(daemon.overlay_hub.store.get_actions(sid))
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-mem-3",
                        "tool_name": "project memory op",
                        "prompt_text": "要允许 Gemini 使用“project memory op”吗？",
                        "buttons": [{"label": "仅此一次", "kind": "allow_once"}],
                    }
                )
            )
            card3_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and (m.get("detail") or {}).get("request_id") == "perm-mem-3",
            )
            assert card3_msg["card"]["kind"] == "permission_confirm"
            assert len(daemon.overlay_hub.store.get_actions(sid)) == actions_before + 1

            # Strict session + cross-chat guards.
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "request_id": "perm-x",
                        "tool_name": "submit verdict",
                    }
                )
            )
            err, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error" and m.get("command") == "permission_prompt",
            )
            assert err["error"] == "SESSION_ID_REQUIRED"
            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt",
                        "advisor_session_id": sid,
                        "gemini_chat_url": "https://gemini.google.com/app/other-chat-zzz",
                        "request_id": "perm-y",
                        "tool_name": "read workspace file",
                    }
                )
            )
            err2, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error"
                and m.get("command") == "permission_prompt"
                and m.get("advisor_session_id") == sid,
            )
            assert err2["error"] == "CHAT_SESSION_MISMATCH"
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_strict_session_chat_rebind_blocked_daemon_and_bridge_guards(tmp_path: Path) -> None:
    ext_dir = PROJECT_ROOT / "browser_bridge"
    bg = (ext_dir / "background.js").read_text(encoding="utf-8")

    # Bridge guards: bound chats cannot be silently rebound to another chat
    # (e.g. the user's personal daily Gemini conversation).
    assert "CHAT_REBIND_BLOCKED" in bg
    assert "no_pending_fresh_bind" in bg
    assert "freshBindPending" in bg
    assert bg.count("evaluateChatUrlBinding(") >= 3
    assert "matchesTargetLandingUrl(targetUrl, item.url" in bg

    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sess = daemon.fork_engine.ensure_session(str(h.repo), "ag-norebind-1")
        sid = sess["advisor_session_id"]
        bound = "https://gemini.google.com/app/advisor-bound-01"
        daily = "https://gemini.google.com/app/personal-daily-99"
        daemon.bind_gemini_url(sid, bound)

        # Daemon refuses to rebind a bound session to a different Gemini chat.
        with pytest.raises(ApiError) as excinfo:
            daemon.bind_gemini_url(sid, daily)
        assert excinfo.value.code == "CHAT_REBIND_FORBIDDEN"
        assert "advisor-bound-01" in (daemon.db.get_session(sid) or {}).get("gemini_chat_url", "")

        # Same chat identity (e.g. /u/0 variant) is still allowed.
        same = daemon.bind_gemini_url(
            sid, "https://gemini.google.com/u/0/app/advisor-bound-01?hl=en"
        )
        assert same["ok"] is True
        assert "advisor-bound-01" in (daemon.db.get_session(sid) or {}).get("gemini_chat_url", "")

        # Bridge WS bind attempt to a daily chat is rejected as well.
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid,
                        "gemini_chat_url": daily,
                    }
                )
            )
            err, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "error"
                and m.get("command") == "gemini_chat_bound",
            )
            assert err["error"] == "CHAT_REBIND_FORBIDDEN"
            assert "advisor-bound-01" in (daemon.db.get_session(sid) or {}).get(
                "gemini_chat_url", ""
            )
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)

        # Sealing clears the binding; a fresh Gemini chat may then bind.
        daemon.seal_cloud_chat(sid, force=True)
        assert (daemon.db.get_session(sid) or {}).get("gemini_chat_url") is None
        fresh = daemon.bind_gemini_url(sid, "https://gemini.google.com/app/fresh-chat-after-seal")
        assert fresh["ok"] is True
        assert "fresh-chat-after-seal" in (daemon.db.get_session(sid) or {}).get(
            "gemini_chat_url", ""
        )



def test_stream_final_snapshot_reconcile_and_action_dedupe() -> None:
    store = OverlayStore()
    store.apply_stream_delta("s", turn_id="t1", phase="thinking", delta="草稿思考")
    store.apply_stream_delta("s", turn_id="t1", phase="answer", delta="草稿答复")
    final = store.apply_stream_delta(
        "s",
        turn_id="t1",
        phase="answer",
        delta="",
        is_final=True,
        final_thinking="网页思考最终版",
        final_answer="网页答复最终版",
    )
    assert final["thinking"] == "网页思考最终版"
    assert final["answer"] == "网页答复最终版"
    assert final["bubble"]["streaming"] is False
    done = store.mark_turn_complete("s", "t1")
    assert done is not None
    by_kind = {b["kind"]: b for b in done["bubbles"]}
    assert by_kind["thinking"]["text"] == "网页思考最终版"
    assert by_kind["answer"]["text"] == "网页答复最终版"
    assert all(b["streaming"] is False for b in done["bubbles"])
    # replace=True overwrites the phase instead of appending.
    replaced = store.apply_stream_delta(
        "s", turn_id="t2", phase="answer", delta="唯一回复", replace=True
    )
    assert replaced["answer"] == "唯一回复"
    assert len([m for m in store.get_messages("s") if m.get("turn_id") == "t2"]) == 1

    card1 = store.add_action(
        "s",
        kind="manual_confirm",
        title="是否继续？",
        task_id="task1",
        options=[{"id": "option_1", "label": "继续"}],
        detail={"excerpt": "是否继续？"},
    )
    card1_dup = store.add_action(
        "s",
        kind="manual_confirm",
        title="是否继续？",
        task_id="task1",
        options=[{"id": "option_1", "label": "继续"}],
        detail={"excerpt": "是否继续？"},
    )
    assert card1_dup["id"] == card1["id"]
    card2 = store.add_action(
        "s",
        kind="manual_confirm",
        title="另一件事？",
        task_id="task1",
        options=[{"id": "option_1", "label": "继续"}],
    )
    assert card2["id"] != card1["id"]

    content_js = (PROJECT_ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    assert "final_thinking" in content_js and "final_answer" in content_js
    assert "isSameResponseContinuation" in content_js
    assert "lastFinalized" in content_js and "resumeTracking" in content_js
    assert "maybeEmitActionRequired" not in content_js
    assert "gemini_question" not in content_js
    main_py = (PROJECT_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    assert 'kind == "gemini_question"' in main_py
    assert "INVALID_OPTION" in main_py
    assert "final_thinking" in main_py and "replace_text" in main_py


def test_p2_request_more_data_two_phase_approval_redaction_scope_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import daemon.main as daemon_main_module

    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        repo = h.repo
        (repo / "service.py").write_text(
            'API_KEY = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"\nprint("ok")\n',
            encoding="utf-8",
        )
        (repo / "notes.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        (repo / ".env").write_text("OPENAI_API_KEY=supersecretvalue123\n", encoding="utf-8")
        (repo / "big.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary")
        (repo / "sub").mkdir()
        (repo / "sub" / "mod.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
        outside = (tmp_path / "outside.txt").resolve()
        outside.write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")
        symlink_ok = True
        try:
            os.symlink(outside, repo / "escape_link.txt")
        except OSError:
            symlink_ok = False

        sess = daemon.fork_engine.ensure_session(str(repo), "ag-dr-1")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/dr-chat-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"
            service = RemoteToolService(daemon)

            def _card_for_request(request_id: str, session_id: str | None = None) -> dict[str, Any]:
                card, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "action_required"
                    and m.get("kind") == "data_request"
                    and (m.get("detail") or {}).get("request_id") == request_id
                    and (session_id is None or m.get("advisor_session_id") == session_id),
                )
                return card

            def _resolve_card(
                card: dict[str, Any],
                option_id: str | None,
                *,
                action: str = "resolve_action",
                session_id: str | None = None,
            ) -> dict[str, Any]:
                payload: dict[str, Any] = {
                    "type": "overlay_action",
                    "action": action,
                    "advisor_session_id": session_id or sid,
                    "action_id": card["action_id"],
                }
                if option_id is not None:
                    payload["option_id"] = option_id
                overlay.send(json.dumps(payload))
                ack, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "overlay_command_ack"
                    and m.get("action") == action
                    and m.get("action_id") == card["action_id"],
                )
                return ack

            def _wait_denied(request_id: str) -> dict[str, Any]:
                msg, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "dispatch_prompt"
                    and m.get("mode") == "data_denied"
                    and request_id in (m.get("prompt") or ""),
                )
                return msg

            # --- validation guards before creating any pending request
            not_allowed = service.request_more_data(
                workspace_path=str(tmp_path), reason="x", paths=["a"], advisor_session_id=sid
            )
            assert not_allowed["ok"] is False and not_allowed["error"] == "WORKSPACE_NOT_ALLOWED"
            traversal = service.request_more_data(
                workspace_path=str(repo), reason="x", paths=["../outside.txt"], advisor_session_id=sid
            )
            assert traversal["ok"] is False and traversal["error"] == "INVALID_PATH"
            if symlink_ok:
                escape = service.request_more_data(
                    workspace_path=str(repo), reason="x", paths=["escape_link.txt"], advisor_session_id=sid
                )
                assert escape["ok"] is False and escape["error"] == "SYMLINK_ESCAPE"
            sensitive_only = service.request_more_data(
                workspace_path=str(repo), reason="x", paths=[".env"], advisor_session_id=sid
            )
            assert sensitive_only["ok"] is False and sensitive_only["error"] == "SENSITIVE_PATH_BLOCKED"
            assert ".env" in sensitive_only["excluded_sensitive"]
            no_reason = service.request_more_data(
                workspace_path=str(repo), reason="   ", paths=["README.md"], advisor_session_id=sid
            )
            assert no_reason["ok"] is False and no_reason["error"] == "REASON_REQUIRED"
            no_targets = service.request_more_data(
                workspace_path=str(repo), reason="x", advisor_session_id=sid
            )
            assert no_targets["ok"] is False and no_targets["error"] == "NO_TARGETS"
            bad_range = service.request_more_data(
                workspace_path=str(repo),
                reason="x",
                paths=["notes.txt"],
                line_ranges={"notes.txt": [0, 2]},
                advisor_session_id=sid,
            )
            assert bad_range["ok"] is False and bad_range["error"] == "INVALID_RANGE"
            no_chat = daemon.fork_engine.ensure_session(str(repo), "ag-dr-nochat")
            missing_binding = service.request_more_data(
                workspace_path=str(repo),
                reason="x",
                paths=["README.md"],
                advisor_session_id=no_chat["advisor_session_id"],
            )
            assert missing_binding["ok"] is False and missing_binding["error"] == "CHAT_BINDING_MISSING"

            # --- pending request -> overlay card -> allow_once -> DATA_RESPONSE
            pending = service.request_more_data(
                workspace_path=str(repo),
                reason="Need source and notes for review",
                paths=["service.py", "notes.txt", ".env", "big.png"],
                globs=["sub/*.py"],
                line_ranges={"notes.txt": [2, 3]},
                question="verify behavior",
                max_bytes=4096,
                advisor_session_id=sid,
            )
            assert pending["ok"] is True
            assert pending["status"] == "PENDING_USER_APPROVAL"
            assert pending["approved_by_user"] is False
            assert pending["delivered"] is False
            assert pending["max_bytes"] == 4096
            assert ".env" in pending["excluded_sensitive"]
            assert pending["deduplicated"] is False
            req_id = pending["request_id"]
            assert req_id.startswith("dr_")
            card_msg = _card_for_request(req_id)
            assert [opt["id"] for opt in card_msg["options"]] == [
                "allow_once",
                "allow_scope_session",
                "deny",
            ]
            assert card_msg["detail"]["targets_summary"].startswith("files: service.py, notes.txt")
            assert card_msg["detail"]["reason"] == "Need source and notes for review"

            dup = service.request_more_data(
                workspace_path=str(repo),
                reason="Need source and notes for review",
                paths=["service.py", "notes.txt", ".env", "big.png"],
                globs=["sub/*.py"],
                line_ranges={"notes.txt": [2, 3]},
                question="verify behavior",
                max_bytes=4096,
                advisor_session_id=sid,
            )
            assert dup["ok"] is True and dup["deduplicated"] is True and dup["request_id"] == req_id
            status_before = service.get_data_request_status(
                req_id, workspace_path=str(repo), advisor_session_id=sid
            )
            assert status_before["ok"] is True and status_before["status"] == "PENDING_USER_APPROVAL"
            assert status_before["included_files"] == []
            wrong_sid = service.get_data_request_status(
                req_id,
                workspace_path=str(repo),
                advisor_session_id=no_chat["advisor_session_id"],
            )
            assert wrong_sid["ok"] is False and wrong_sid["error"] == "SESSION_SCOPE_MISMATCH"

            ack = _resolve_card(card_msg, "allow_once")
            assert ack["ok"] is True
            dr = ack["data_request_result"]
            assert dr["ok"] is True and dr["status"] == "DELIVERED"
            assert dr["decision"] == "allow_once"
            assert dr["approved_by_user"] is True and dr["auto_approved"] is False
            assert {f["path"] for f in dr["included_files"]} == {"service.py", "notes.txt", "sub/mod.py"}
            assert any(
                f["path"] == "big.png" and f["error"] == "BinaryFileError"
                for f in dr["skipped_files"]
            )
            assert ".env" in dr["excluded_sensitive"]
            dispatched, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt" and m.get("mode") == "data_response",
            )
            assert dispatched["advisor_session_id"] == sid
            assert dispatched["gemini_chat_url"] == url
            assert dispatched["expected_chat_url"] == url
            prompt = dispatched["prompt"]
            assert f"【DATA_RESPONSE request_id={req_id} approved_by_user=true scope=allow_once" in prompt
            assert "<untrusted_data nonce=" in prompt
            assert f'source="data_request:{req_id}"' in prompt
            assert "=== FILE: service.py" in prompt
            assert "[REDACTED:" in prompt
            assert "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456" not in prompt
            assert "supersecretvalue123" not in prompt
            assert "=== FILE: .env" not in prompt
            assert "=== FILE: sub/mod.py" in prompt
            assert "=== FILE: notes.txt (lines 2-3) ===" in prompt
            assert "line2\nline3" in prompt
            assert "line1" not in prompt and "line4" not in prompt
            assert "PNG" not in prompt
            assert "escape_link.txt" not in prompt
            status_after = service.get_data_request_status(
                req_id, workspace_path=str(repo), advisor_session_id=sid
            )
            assert status_after["status"] == "DELIVERED" and status_after["delivered"] is True
            assert "content" not in status_after
            assert "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456" not in json.dumps(status_after)
            assert "line2" not in json.dumps(status_after)
            assert daemon.remote_soft_tool_gate_active() is False

            # --- deny and dismiss both send DATA_DENIED and do not leak files
            pending2 = service.request_more_data(
                workspace_path=str(repo),
                reason="Need README",
                paths=["README.md"],
                advisor_session_id=sid,
            )
            assert pending2["status"] == "PENDING_USER_APPROVAL"
            card2 = _card_for_request(pending2["request_id"])
            ack2 = _resolve_card(card2, "deny")
            assert ack2["ok"] is True and ack2["data_request_result"]["status"] == "DENIED"
            assert ack2["data_request_result"]["approved_by_user"] is False
            denied_dispatch = _wait_denied(pending2["request_id"])
            assert f"【DATA_DENIED request_id={pending2['request_id']} approved_by_user=false" in denied_dispatch["prompt"]
            assert "=== FILE:" not in denied_dispatch["prompt"]

            pending3 = service.request_more_data(
                workspace_path=str(repo),
                reason="Need README again",
                paths=["README.md"],
                advisor_session_id=sid,
            )
            card3 = _card_for_request(pending3["request_id"])
            ack3 = _resolve_card(card3, None, action="dismiss_action")
            assert ack3["ok"] is True and ack3["data_request_result"]["status"] == "DENIED"
            assert ack3["data_request_result"]["decision"] == "dismissed"
            _wait_denied(pending3["request_id"])

            # --- session-scope grant auto-approves identical scope and can be revoked
            grant_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Grant scope test",
                paths=["sub/mod.py"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            card_grant = _card_for_request(grant_req["request_id"])
            ack_grant = _resolve_card(card_grant, "allow_scope_session")
            assert ack_grant["ok"] is True
            gdr = ack_grant["data_request_result"]
            assert gdr["status"] == "DELIVERED" and gdr["decision"] == "allow_scope_session"
            assert gdr["auto_approved"] is False
            assert 0 < gdr["path_budget_remaining"] < 262144
            ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("mode") == "data_response"
                and grant_req["request_id"] in (m.get("prompt") or ""),
            )
            actions_before = len(daemon.overlay_hub.store.get_actions(sid))
            auto_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Grant scope test",
                paths=["sub/mod.py"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert auto_req["ok"] is True and auto_req["status"] == "DELIVERED"
            assert auto_req["auto_approved"] is True and auto_req["decision"] == "allow_scope_session"
            assert auto_req["approved_by_user"] is True
            assert len(daemon.overlay_hub.store.get_actions(sid)) == actions_before
            auto_dispatch, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "dispatch_prompt"
                and m.get("mode") == "data_response"
                and auto_req["request_id"] in (m.get("prompt") or ""),
            )
            assert "=== FILE: sub/mod.py" in auto_dispatch["prompt"]
            assert "scope=allow_scope_session" in auto_dispatch["prompt"]

            diff_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Different scope",
                paths=["README.md"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert diff_req["status"] == "PENDING_USER_APPROVAL" and diff_req["approved_by_user"] is False
            card_diff = _card_for_request(diff_req["request_id"])
            assert _resolve_card(card_diff, "deny")["ok"] is True
            _wait_denied(diff_req["request_id"])

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "revoke_data_grants",
                        "advisor_session_id": sid,
                    }
                )
            )
            revoke_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "revoke_data_grants",
            )
            assert revoke_ack["ok"] is True and revoke_ack["removed"] >= 1
            after_revoke = service.request_more_data(
                workspace_path=str(repo),
                reason="Grant scope test",
                paths=["sub/mod.py"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert after_revoke["status"] == "PENDING_USER_APPROVAL"
            assert after_revoke["approved_by_user"] is False
            card_after_revoke = _card_for_request(after_revoke["request_id"])
            assert _resolve_card(card_after_revoke, "deny")["ok"] is True
            _wait_denied(after_revoke["request_id"])

            # --- max_bytes is clamped server-side
            clamp_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Clamp check",
                paths=["notes.txt"],
                max_bytes=10_000_000,
                advisor_session_id=sid,
            )
            assert clamp_req["ok"] is True and clamp_req["max_bytes"] == 65536
            card_clamp = _card_for_request(clamp_req["request_id"])
            assert _resolve_card(card_clamp, "deny")["ok"] is True
            _wait_denied(clamp_req["request_id"])

            # --- bound-chat change between request and approval blocks delivery
            sess_rebind = daemon.fork_engine.ensure_session(str(repo), "ag-dr-rebind")
            sid_rebind = sess_rebind["advisor_session_id"]
            daemon.bind_gemini_url(sid_rebind, "https://gemini.google.com/app/dr-rebind-old")
            # R18: rebind overlay observation context to the session under test so
            # its targeted action_required card is delivered to this overlay.
            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-dr-rebind"}))
            ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_rebind,
            )
            rebind_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Rebind guard",
                paths=["README.md"],
                advisor_session_id=sid_rebind,
            )
            card_rebind = _card_for_request(rebind_req["request_id"], session_id=sid_rebind)
            daemon.seal_cloud_chat(sid_rebind, force=True)
            daemon.bind_gemini_url(sid_rebind, "https://gemini.google.com/app/dr-rebind-new")
            ack_rebind = _resolve_card(card_rebind, "allow_once", session_id=sid_rebind)
            assert ack_rebind["ok"] is True
            assert ack_rebind["data_request_result"]["status"] == "DELIVERY_FAILED"
            assert ack_rebind["data_request_result"]["error"] == "CHAT_BINDING_CHANGED"
            try:
                stray = ws_recv(bridge, timeout=0.35)
            except TimeoutError:
                stray = None
            assert not (
                stray
                and stray.get("type") == "dispatch_prompt"
                and rebind_req["request_id"] in (stray.get("prompt") or "")
            )

            # --- Kill Switch blocks request_more_data but not status polling
            daemon.kill_switch.set_paused(True)
            try:
                paused = service.request_more_data(
                    workspace_path=str(repo),
                    reason="Paused",
                    paths=["README.md"],
                    advisor_session_id=sid,
                )
                assert paused["ok"] is False and paused["error"] == "WRITE_PAUSED"
                still_status = service.get_data_request_status(
                    req_id, workspace_path=str(repo), advisor_session_id=sid
                )
                assert still_status["ok"] is True and still_status["status"] == "DELIVERED"
            finally:
                daemon.kill_switch.set_paused(False)

            # --- pending limit (per session) with a fresh session
            sess_limits = daemon.fork_engine.ensure_session(str(repo), "ag-dr-limits")
            sid_limits = sess_limits["advisor_session_id"]
            daemon.bind_gemini_url(sid_limits, "https://gemini.google.com/app/dr-limits-chat")
            monkeypatch.setattr(daemon_main_module, "DATA_REQUEST_MAX_CREATES_PER_WINDOW", 100)
            for i in range(3):
                r = service.request_more_data(
                    workspace_path=str(repo),
                    reason=f"pending-{i}",
                    paths=["README.md"],
                    advisor_session_id=sid_limits,
                )
                assert r["ok"] is True and r["status"] == "PENDING_USER_APPROVAL"
            fourth = service.request_more_data(
                workspace_path=str(repo),
                reason="pending-3",
                paths=["README.md"],
                advisor_session_id=sid_limits,
            )
            assert fourth["ok"] is False and fourth["error"] == "TOO_MANY_PENDING_REQUESTS"

            # --- rate limit with another fresh session
            sess_rate = daemon.fork_engine.ensure_session(str(repo), "ag-dr-rate")
            sid_rate = sess_rate["advisor_session_id"]
            daemon.bind_gemini_url(sid_rate, "https://gemini.google.com/app/dr-rate-chat")
            monkeypatch.setattr(daemon_main_module, "DATA_REQUEST_MAX_CREATES_PER_WINDOW", 2)
            for i in range(2):
                r = service.request_more_data(
                    workspace_path=str(repo),
                    reason=f"rate-{i}",
                    paths=["README.md"],
                    advisor_session_id=sid_rate,
                )
                assert r["ok"] is True
            rate = service.request_more_data(
                workspace_path=str(repo),
                reason="rate-3",
                paths=["README.md"],
                advisor_session_id=sid_rate,
            )
            assert rate["ok"] is False and rate["error"] == "RATE_LIMITED"

            # --- TTL expiry marks pending request/card expired and refuses late approval
            sess_exp = daemon.fork_engine.ensure_session(str(repo), "ag-dr-exp")
            sid_exp = sess_exp["advisor_session_id"]
            daemon.bind_gemini_url(sid_exp, "https://gemini.google.com/app/dr-exp-chat")
            # R18: bind overlay to the expiry-test session before requesting a card.
            overlay.send(json.dumps({"type": "switch_session", "ag_session_id": "ag-dr-exp"}))
            ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_init"
                and m.get("advisor_session_id") == sid_exp,
            )
            monkeypatch.setattr(daemon_main_module, "DATA_REQUEST_TTL_SECONDS", 0.0)
            exp_req = service.request_more_data(
                workspace_path=str(repo),
                reason="expire me",
                paths=["README.md"],
                advisor_session_id=sid_exp,
            )
            assert exp_req["ok"] is True and exp_req["status"] == "PENDING_USER_APPROVAL"
            time.sleep(0.02)
            exp_status = service.get_data_request_status(
                exp_req["request_id"], workspace_path=str(repo), advisor_session_id=sid_exp
            )
            assert exp_status["ok"] is True and exp_status["status"] == "EXPIRED"
            exp_card = _card_for_request(exp_req["request_id"], session_id=sid_exp)
            exp_ack = _resolve_card(exp_card, "allow_once", session_id=sid_exp)
            assert exp_ack["ok"] is False and exp_ack["error"] == "DATA_REQUEST_EXPIRED"
            assert any(
                c["id"] == exp_card["action_id"] and c["status"] == "expired"
                for c in daemon.overlay_hub.store.get_actions(sid_exp)
            )
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_p2_data_scope_prefix_grants_budget_revoke_and_overlay_sync(tmp_path: Path) -> None:
    import daemon.main as daemon_main_module

    assert daemon_main_module._derive_data_scope_prefixes(["pkg/a.py"], []) == ["pkg"]
    assert daemon_main_module._derive_data_scope_prefixes([], ["pkg/*.py"]) == ["pkg"]
    assert daemon_main_module._derive_data_scope_prefixes(["pkg/deep/a.py"], ["pkg/*.py"]) == ["pkg"]
    assert daemon_main_module._derive_data_scope_prefixes(["pkg/a.py", "other/b.py"], []) == []
    assert daemon_main_module._derive_data_scope_prefixes(["root.txt"], []) == []
    assert daemon_main_module._derive_data_scope_prefixes([], ["*.py"]) == []
    assert daemon_main_module._derive_data_scope_prefixes(["pkg2/a.py", "pkg/b.py"], []) == []
    assert daemon_main_module._data_request_matches_prefix(["pkg/a.py"], [], "pkg") is True
    assert daemon_main_module._data_request_matches_prefix(["pkg2/a.py"], [], "pkg") is False
    assert daemon_main_module._data_request_matches_prefix(["root.txt"], [], "") is False
    assert daemon_main_module._data_request_matches_prefix([], ["pkg/*.py"], "pkg") is True
    assert daemon_main_module._data_request_matches_prefix([], ["other/*.py"], "pkg") is False

    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        repo = h.repo
        (repo / "pkg").mkdir()
        (repo / "pkg" / "a.py").write_text("alpha = 1\n", encoding="utf-8")
        (repo / "pkg" / "b.py").write_text("beta = 2\n", encoding="utf-8")
        (repo / "pkg" / "nested").mkdir()
        (repo / "pkg" / "nested" / "c.py").write_text("gamma = 3\n", encoding="utf-8")
        (repo / "pkg" / "token.json").write_text('{"token": "do-not-leak"}\n', encoding="utf-8")
        (repo / "other").mkdir()
        (repo / "other" / "d.py").write_text("delta = 4\n", encoding="utf-8")
        (repo / "root_a.txt").write_text("root-a\n", encoding="utf-8")
        (repo / "root_b.txt").write_text("root-b\n", encoding="utf-8")

        sess = daemon.fork_engine.ensure_session(str(repo), "ag-dr-prefix")
        sid = sess["advisor_session_id"]
        daemon.bind_gemini_url(sid, "https://gemini.google.com/app/dr-prefix-chat")
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init_msg = ws_recv(overlay)
            assert init_msg["type"] == "overlay_init"
            assert init_msg.get("data_request_grants") == []
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"
            service = RemoteToolService(daemon)

            def _wait_card(request_id: str) -> dict[str, Any]:
                card, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "action_required"
                    and m.get("kind") == "data_request"
                    and (m.get("detail") or {}).get("request_id") == request_id,
                )
                return card

            def _resolve(card: dict[str, Any], option_id: str) -> dict[str, Any]:
                overlay.send(
                    json.dumps(
                        {
                            "type": "overlay_action",
                            "action": "resolve_action",
                            "advisor_session_id": sid,
                            "action_id": card["action_id"],
                            "option_id": option_id,
                        }
                    )
                )
                ack, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "overlay_command_ack"
                    and m.get("action") == "resolve_action"
                    and m.get("action_id") == card["action_id"],
                )
                return ack

            def _wait_bridge(mode: str, request_id: str) -> dict[str, Any]:
                msg, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "dispatch_prompt"
                    and m.get("mode") == mode
                    and request_id in (m.get("prompt") or ""),
                )
                return msg

            bad_purpose = service.request_more_data(
                workspace_path=str(repo),
                reason="bad purpose",
                paths=["pkg/a.py"],
                purpose="not-a-real-purpose",
                advisor_session_id=sid,
            )
            assert bad_purpose["ok"] is False and bad_purpose["error"] == "INVALID_REQUEST"

            # Manual allow_scope creates both exact and parent-directory prefix grants.
            first = service.request_more_data(
                workspace_path=str(repo),
                reason="Review package helper",
                paths=["pkg/a.py"],
                purpose="code_review",
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert first["ok"] is True and first["status"] == "PENDING_USER_APPROVAL"
            assert first["purpose"] == "code_review"
            first_card = _wait_card(first["request_id"])
            assert first_card["detail"]["purpose"] == "code_review"
            first_ack = _resolve(first_card, "allow_scope_session")
            assert first_ack["ok"] is True
            assert first_ack["data_request_result"]["status"] == "DELIVERED"
            ack_grants = first_ack.get("data_request_grants") or []
            assert any(g["kind"] == "prefix" and g["prefix"] == "pkg" for g in ack_grants)
            assert any(g["kind"] == "exact" for g in ack_grants)
            _wait_bridge("data_response", first["request_id"])
            actions_before = len(daemon.overlay_hub.store.get_actions(sid))

            # Same prefix but different file auto-approves, does not add a card, and consumes grant budget/uses.
            second = service.request_more_data(
                workspace_path=str(repo),
                reason="Second helper",
                paths=["pkg/b.py"],
                purpose="bug_diagnosis",
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert second["ok"] is True and second["status"] == "DELIVERED"
            assert second["auto_approved"] is True
            assert len(daemon.overlay_hub.store.get_actions(sid)) == actions_before
            second_dispatch = _wait_bridge("data_response", second["request_id"])
            assert "=== FILE: pkg/b.py" in second_dispatch["prompt"]
            grant_event, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "data_request_grants_updated",
            )
            prefix_after_second = next(
                g for g in grant_event["data_request_grants"] if g["kind"] == "prefix" and g["prefix"] == "pkg"
            )
            assert prefix_after_second["uses"] == 1
            assert 0 < prefix_after_second["remaining_bytes"] < 262144
            assert second["path_budget_remaining"] == prefix_after_second["remaining_bytes"]

            # Nested file under the prefix also auto-approves and increments uses again.
            third = service.request_more_data(
                workspace_path=str(repo),
                reason="Nested helper",
                paths=["pkg/nested/c.py"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            assert third["ok"] is True and third["status"] == "DELIVERED" and third["auto_approved"] is True
            _wait_bridge("data_response", third["request_id"])
            grants_after_third = daemon.list_data_grants(sid)
            prefix_after_third = next(g for g in grants_after_third if g["kind"] == "prefix" and g["prefix"] == "pkg")
            assert prefix_after_third["uses"] == 2
            assert prefix_after_third["remaining_bytes"] < prefix_after_second["remaining_bytes"]

            # Sensitive files remain blocked even under an allow_scope prefix.
            sensitive = service.request_more_data(
                workspace_path=str(repo),
                reason="Try token file",
                paths=["pkg/token.json"],
                advisor_session_id=sid,
            )
            assert sensitive["ok"] is False and sensitive["error"] == "SENSITIVE_PATH_BLOCKED"
            assert "pkg/token.json" in sensitive["excluded_sensitive"]

            # File outside the prefix still requires approval.
            outside_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Outside prefix",
                paths=["other/d.py"],
                advisor_session_id=sid,
            )
            assert outside_req["ok"] is True and outside_req["status"] == "PENDING_USER_APPROVAL"
            denied_card = _wait_card(outside_req["request_id"])
            assert _resolve(denied_card, "deny")["ok"] is True
            _wait_bridge("data_denied", outside_req["request_id"])

            # Root-level allow_scope does not grant the workspace root; other root files still need approval.
            root_req = service.request_more_data(
                workspace_path=str(repo),
                reason="Root file",
                paths=["root_a.txt"],
                max_bytes=2048,
                advisor_session_id=sid,
            )
            root_card = _wait_card(root_req["request_id"])
            root_ack = _resolve(root_card, "allow_scope_session")
            assert root_ack["ok"] is True
            root_grants = daemon.list_data_grants(sid)
            assert not any(g["kind"] == "prefix" and g["prefix"] == "" for g in root_grants)
            _wait_bridge("data_response", root_req["request_id"])
            other_root = service.request_more_data(
                workspace_path=str(repo),
                reason="Other root file",
                paths=["root_b.txt"],
                advisor_session_id=sid,
            )
            assert other_root["ok"] is True and other_root["status"] == "PENDING_USER_APPROVAL"
            other_root_card = _wait_card(other_root["request_id"])
            assert _resolve(other_root_card, "deny")["ok"] is True
            _wait_bridge("data_denied", other_root["request_id"])

            # Fresh overlay init includes active grants.
            overlay2 = ws_auth(h, "ag_overlay", advisor_session_id=sid)
            try:
                assert ws_recv(overlay2)["type"] == "auth_ok"
                init2 = ws_recv(overlay2)
                assert init2["type"] == "overlay_init"
                assert any(g["kind"] == "prefix" and g["prefix"] == "pkg" for g in init2.get("data_request_grants") or [])
            finally:
                ws_close_quiet(overlay2)

            # Revoking only the prefix grant removes it while keeping exact grants.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "revoke_data_grants",
                        "advisor_session_id": sid,
                        "grant_key": "prefix:pkg",
                    }
                )
            )
            revoke_prefix_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "revoke_data_grants",
            )
            assert revoke_prefix_ack["ok"] is True and revoke_prefix_ack["removed"] == 1
            remaining_grants = revoke_prefix_ack.get("data_request_grants") or []
            assert not any(g["key"] == "prefix:pkg" for g in remaining_grants)
            assert any(g["kind"] == "exact" for g in remaining_grants)
            after_prefix_revoke = service.request_more_data(
                workspace_path=str(repo),
                reason="Needs approval after revoke",
                paths=["pkg/nested/c.py"],
                advisor_session_id=sid,
            )
            assert after_prefix_revoke["ok"] is True and after_prefix_revoke["status"] == "PENDING_USER_APPROVAL"
            after_revoke_card = _wait_card(after_prefix_revoke["request_id"])
            assert _resolve(after_revoke_card, "deny")["ok"] is True
            _wait_bridge("data_denied", after_prefix_revoke["request_id"])

            # Fork/session switch gets a distinct advisor session id with no inherited grants.
            forked = daemon.fork_engine.fork_session(str(repo), "ag-dr-prefix", "ag-dr-prefix-fork")
            sid_fork = forked["target_session"]["advisor_session_id"]
            assert sid_fork != sid
            assert daemon.list_data_grants(sid_fork) == []

            # Revoke-all clears every remaining grant for the session.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "revoke_data_grants",
                        "advisor_session_id": sid,
                    }
                )
            )
            revoke_all_ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "revoke_data_grants",
            )
            assert revoke_all_ack["ok"] is True and revoke_all_ack["removed"] >= 1
            assert revoke_all_ack.get("data_request_grants") == []
            assert daemon.list_data_grants(sid) == []
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


# ---------------------------------------------------------------------------
# Phase 2B-1: claim_action, plan handoff, resolve idempotency and bridge sync
# ---------------------------------------------------------------------------


def test_p2b1_overlay_store_claim_action_claims_once() -> None:
    store = OverlayStore()
    card = store.add_action(
        "sess-claim",
        kind="manual_confirm",
        title="确认继续？",
        options=[{"id": "confirm", "label": "确认"}],
    )
    claimed, first = store.claim_action("sess-claim", card["id"], new_status="resolved")
    assert first is True
    assert claimed is not None
    assert claimed["id"] == card["id"]
    assert claimed["status"] == "resolved"
    again, second = store.claim_action("sess-claim", card["id"], new_status="resolved")
    assert second is False
    assert again is not None
    assert again["id"] == card["id"]
    assert again["status"] == "resolved"
    missing, missing_claimed = store.claim_action(
        "sess-claim", "act_does_not_exist", new_status="resolved"
    )
    assert missing is None
    assert missing_claimed is False


def test_p2b1_plan_handoff_bridge_resolve_idempotency_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-plan-1")
        sid = sess["advisor_session_id"]
        ag_id = sess["ag_session_id"]

        shell_calls: list[bool] = []
        orig_set_open = daemon.window_shell.set_has_open_actions

        def spy_set_open(value: bool) -> None:
            shell_calls.append(bool(value))
            orig_set_open(value)

        monkeypatch.setattr(daemon.window_shell, "set_has_open_actions", spy_set_open)

        push_bodies: list[Any] = []

        def fake_push(body: Any, auto_dispatch: bool = False, **kwargs: Any) -> dict[str, Any]:
            push_bodies.append(body)
            return {
                "task_id": f"task-plan-{len(push_bodies)}",
                "snapshot_hash": "hash-plan",
                "cached_verdict": {},
                "generation": 1,
                "advisor_session_id": sid,
            }

        monkeypatch.setattr(daemon, "mcp_advisor_push", fake_push)

        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid, ag_session_id=ag_id)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init_msg = ws_recv(overlay)
            assert init_msg["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            ready = ws_recv(bridge)
            assert ready["type"] == "bridge_ready"
            assert ready["bridge_connected"] is True

            def _sync_ok(
                msg: dict[str, Any],
                action_id: str | None = None,
                *,
                require_empty: bool = False,
            ) -> bool:
                if msg.get("type") != "overlay_actions_sync":
                    return False
                if msg.get("advisor_session_id") != sid:
                    return False
                if "data_grants" not in msg or "shell_visible" not in msg:
                    return False
                if msg.get("bridge_connected") is not True:
                    return False
                open_actions = msg.get("open_actions")
                if not isinstance(open_actions, list):
                    return False
                if action_id is not None and not any(
                    isinstance(a, dict) and a.get("id") == action_id for a in open_actions
                ):
                    return False
                if require_empty and open_actions:
                    return False
                return True

            def _send_handoff(
                text: str, *, source: str = "selection", **extra: Any
            ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
                payload: dict[str, Any] = {
                    "type": "request_plan_handoff",
                    "advisor_session_id": sid,
                    "text": text,
                    "workspace_label": "demo-repo",
                    "source": source,
                    "preview_text": text[:120],
                    "is_streaming": False,
                    "url_drifted": False,
                }
                payload.update(extra)
                bridge.send(json.dumps(payload))
                ack, seen = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "bridge_ack"
                    and m.get("command") == "request_plan_handoff",
                )
                assert ack["ok"] is True
                return ack, seen

            plan_text = "方案：修改 app.py，补充参数校验并增加单元测试。"
            handoff_ack, bridge_seen = _send_handoff(plan_text)
            action_id = handoff_ack["action_id"]
            card = handoff_ack["card"]
            assert card["kind"] == "plan_handoff"
            assert card["title"] == "确认交付方案给 Antigravity"
            assert [o["id"] for o in card["options"]] == [
                "confirm_execute",
                "confirm_context_only",
                "cancel",
            ]
            detail = card["detail"]
            for key in (
                "ag_session_id",
                "workspace_label",
                "preview_text",
                "char_count",
                "source",
                "is_streaming",
                "url_drifted",
            ):
                assert key in detail
            assert detail["ag_session_id"] == ag_id
            assert detail["workspace_label"] == "demo-repo"
            assert detail["preview_text"] == plan_text[:120]
            assert detail["char_count"] == len(plan_text)
            assert detail["source"] == "selection"
            assert detail["is_streaming"] is False
            assert detail["url_drifted"] is False

            store_card = next(
                c
                for c in daemon.overlay_hub.store.get_actions(sid, limit=100)
                if c["id"] == action_id
            )
            assert store_card["status"] == "open"

            bridge_sync = next((m for m in bridge_seen if _sync_ok(m, action_id)), None)
            if bridge_sync is None:
                bridge_sync, _ = ws_collect_until(bridge, lambda m: _sync_ok(m, action_id))
            card_event, overlay_seen = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and m.get("action_id") == action_id
                and m.get("kind") == "plan_handoff",
            )
            assert card_event["title"] == "确认交付方案给 Antigravity"
            overlay_sync = next((m for m in overlay_seen if _sync_ok(m, action_id)), None)
            if overlay_sync is None:
                overlay_sync, _ = ws_collect_until(
                    overlay, lambda m: _sync_ok(m, action_id)
                )
            assert overlay_sync["open_actions"]

            assert daemon._shell_state["has_open_actions"] is True
            assert daemon.window_shell._has_open_actions is True
            assert True in shell_calls and shell_calls[-1] is True

            # confirm_execute forwards once and resolves idempotently.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid,
                        "action_id": action_id,
                        "option_id": "confirm_execute",
                    }
                )
            )
            resolve_pred = (
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "resolve_action"
                and m.get("action_id") == action_id
            )
            first_ack, _ = ws_collect_until(overlay, resolve_pred)
            assert first_ack["ok"] is True
            assert first_ack.get("already_resolved") is False
            assert first_ack.get("status") == "resolved"
            assert len(push_bodies) == 1
            push_body = push_bodies[0]
            assert push_body.stage == "manual:plan_handoff"
            assert "请按以下方案执行" in push_body.intent
            assert plan_text in push_body.intent
            assert plan_text in push_body.question
            assert "暂不改代码" not in push_body.intent

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid,
                        "action_id": action_id,
                        "option_id": "confirm_execute",
                    }
                )
            )
            second_ack, _ = ws_collect_until(overlay, resolve_pred)
            assert second_ack["ok"] is True
            assert second_ack.get("already_resolved") is True
            assert len(push_bodies) == 1

            # confirm_context_only via bridge resolve_action forwards context-only text.
            context_text = "参考方案：先补充测试，不要改动实现。"
            handoff2_ack, _ = _send_handoff(context_text, source="latest_reply")
            action_id2 = handoff2_ack["action_id"]
            bridge.send(
                json.dumps(
                    {
                        "type": "resolve_action",
                        "advisor_session_id": sid,
                        "action_id": action_id2,
                        "option_id": "confirm_context_only",
                    }
                )
            )
            context_ack, context_seen = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "resolve_action"
                and m.get("action_id") == action_id2,
            )
            assert context_ack["ok"] is True
            assert context_ack.get("already_resolved") is False
            assert context_ack.get("status") == "resolved"
            assert len(push_bodies) == 2
            ctx_body = push_bodies[-1]
            assert "仅供参考，暂不改代码" in ctx_body.intent
            assert context_text in ctx_body.intent
            assert context_text in ctx_body.question
            ctx_sync = next((m for m in context_seen if _sync_ok(m)), None)
            assert ctx_sync is not None
            assert isinstance(ctx_sync.get("open_actions"), list)
            assert isinstance(ctx_sync.get("data_grants"), list)

            # cancel sets status cancelled and broadcasts an empty open_actions sync.
            cancel_text = "待取消的方案：不执行。"
            handoff3_ack, _ = _send_handoff(cancel_text)
            action_id3 = handoff3_ack["action_id"]
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "resolve_action",
                        "advisor_session_id": sid,
                        "action_id": action_id3,
                        "option_id": "cancel",
                    }
                )
            )
            cancel_ack, cancel_seen = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "resolve_action"
                and m.get("action_id") == action_id3,
            )
            assert cancel_ack["ok"] is True
            assert cancel_ack.get("status") == "cancelled"
            cancel_card = next(
                c
                for c in daemon.overlay_hub.store.get_actions(sid, limit=100)
                if c["id"] == action_id3
            )
            assert cancel_card["status"] == "cancelled"
            cancel_syncs = [m for m in cancel_seen if _sync_ok(m)]
            assert cancel_syncs
            assert cancel_syncs[-1]["open_actions"] == []
            assert daemon._shell_state["has_open_actions"] is False
            assert daemon.window_shell._has_open_actions is False
            assert shell_calls[-1] is False

            # Bridge revoke_data_grants is accepted and broadcasts sync state.
            bridge.send(
                json.dumps(
                    {
                        "type": "revoke_data_grants",
                        "advisor_session_id": sid,
                    }
                )
            )
            revoke_ack, revoke_seen = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "revoke_data_grants",
            )
            assert revoke_ack["ok"] is True
            assert revoke_ack["advisor_session_id"] == sid
            assert "removed" in revoke_ack
            assert isinstance(revoke_ack.get("data_grants"), list)
            assert isinstance(revoke_ack.get("open_actions"), list)
            revoke_syncs = [m for m in revoke_seen if _sync_ok(m)]
            assert revoke_syncs
            assert isinstance(revoke_syncs[-1].get("data_grants"), list)
            assert isinstance(revoke_syncs[-1].get("open_actions"), list)
        finally:
            ws_close_quiet(bridge)
            ws_close_quiet(overlay)


def test_fix_contract_v1_static_guards():
    def _read(rel: str) -> str:
        return (PROJECT_ROOT / rel).read_text(encoding="utf-8", errors="ignore")

    expected_tokens = {
        "browser_bridge/content.js": [
            "ui_state_mismatch",
            "uiStateMatchesExpected",
            "readModePickerActualState",
            "baselineCount",
            "containerVerified",
            "stalledEmitted",
            "bridge_stream_stalled",
            "isValidChatUrl(trimmed)",
            "listAssistantResponseElements",
        ],
        "browser_bridge/background.js": [
            "sendBridgeHealth",
            "bridge_health",
            "bridge_tab_removed",
            "bridge_window_removed",
            "bridge_stream_stalled",
            "gemini_stream_stalled",
            "isValidChatUrl(chatUrl)",
            "isValidChatUrl(expectedUrl)",
            "matchesTargetLandingUrl",
        ],
        "ui/overlay/src/main.jsx": [
            "shell_window_alive",
            "pwa_tab_bound",
            "!== false",
            "pwaShellHealthy",
        ],
        "daemon/static/overlay/bundle.js": [
            "shell_window_alive",
            "pwa_tab_bound",
        ],
        "daemon/main.py": [
            "_is_bare_gemini_app_url",
            "tool_mode",
            "use_skill",
            "bridge_health",
            "bridge_tab_removed",
            "bridge_window_removed",
            "gemini_stream_stalled",
            "shell_window_alive",
            "pwa_tab_bound",
        ],
        "daemon/window_shell.py": ["is_window_alive"],
        "daemon/remote_mcp.py": [
            "mcp_http_request",
            "x-accel-buffering",
            "no-cache, no-transform",
        ],
    }

    for rel_path, tokens in expected_tokens.items():
        text = _read(rel_path)
        missing = [tok for tok in tokens if tok not in text]
        assert not missing, f"{rel_path} missing tokens: {missing}"


def test_fix_contract_v1_prefix_pending_and_health(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sid = daemon.fork_engine.ensure_session(str(h.repo), "ag-fix-v1")[
            "advisor_session_id"
        ]

        bare_url = "https://gemini.google.com/app"
        pending = daemon.bind_gemini_url(sid, bare_url)
        assert pending.get("ok") is True
        assert pending.get("pending") is True
        assert (daemon.db.get_session(sid) or {}).get("gemini_chat_url") is None

        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # A1: prefix routing over overlay.
            for payload, expected_prompt in (
                (
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "纯咨询问题",
                    },
                    "纯咨询问题",
                ),
                (
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "审阅一下",
                        "tool_mode": True,
                    },
                    "/ag-advisor @antigravity-gemini-advisor-remote 审阅一下",
                ),
                (
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "/ag-advisor 自定义指令",
                    },
                    "/ag-advisor 自定义指令",
                ),
            ):
                overlay.send(json.dumps(payload))
                ack, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "overlay_command_ack"
                    and m.get("command") == "user_send_to_gemini",
                )
                assert ack["ok"] is True
                assert ack["prompt"] == expected_prompt

            # A2: bare /app stays pending; real chat URL binds; bare /app keeps real.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid,
                        "gemini_chat_url": bare_url,
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_chat_bound",
            )
            assert ack["ok"] is True
            assert ack["pending"] is True
            assert (daemon.db.get_session(sid) or {}).get("gemini_chat_url") is None

            real_url = "https://gemini.google.com/app/fix-bound-chat-01"
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid,
                        "gemini_chat_url": real_url,
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_chat_bound",
            )
            assert ack["ok"] is True
            assert "fix-bound-chat-01" in (
                (daemon.db.get_session(sid) or {}).get("gemini_chat_url") or ""
            )

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_chat_bound",
                        "advisor_session_id": sid,
                        "gemini_chat_url": bare_url,
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_chat_bound",
            )
            assert ack["ok"] is True
            assert ack["pending"] is True
            assert "fix-bound-chat-01" in (
                (daemon.db.get_session(sid) or {}).get("gemini_chat_url") or ""
            )

            # A3: bridge_health + bridge_window_removed shell state.
            bridge.send(
                json.dumps(
                    {
                        "type": "bridge_health",
                        "advisor_session_id": sid,
                        "pwa_window_id": 77,
                        "pwa_tab_bound": True,
                        "pwa_tab_url": real_url,
                        "app_window_present": True,
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "bridge_health",
            )
            assert ack["ok"] is True
            shell_state = ack["shell_state"]
            assert shell_state["pwa_tab_bound"] is True
            assert "shell_window_alive" in shell_state

            bridge.send(
                json.dumps(
                    {
                        "type": "bridge_window_removed",
                        "tabId": None,
                        "windowId": 77,
                        "was_controlled": True,
                        "reason": "window_removed",
                    }
                )
            )
            ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "bridge_window_removed",
            )
            assert ack["ok"] is True
            shell_state = ack["shell_state"]
            assert shell_state["pwa_tab_bound"] is False
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_fix_contract_v1_remote_guard_sse_headers():
    async def inner_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"data: ok\n\n",
                "more_body": False,
            }
        )

    dummy = _DummyRemoteDaemon()
    middleware = RemoteGuardMiddleware(inner_app, dummy)
    sent = _run_asgi(
        middleware,
        _http_scope(
            "/mcp",
            "GET",
            {
                "authorization": "Bearer good-token",
                "accept": "text/event-stream",
            },
        ),
        [{"type": "http.request", "body": b"", "more_body": False}],
    )
    start = next(item for item in sent if item["type"] == "http.response.start")
    assert start["status"] == 200
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start["headers"]
    }
    assert headers["content-type"] == "text/event-stream"
    cache_control = headers["cache-control"].lower()
    assert "no-cache" in cache_control
    assert "no-transform" in cache_control
    assert headers["x-accel-buffering"] == "no"
    body = b"".join(
        item.get("body", b"")
        for item in sent
        if item["type"] == "http.response.body"
    )
    assert body == b"data: ok\n\n"
    assert any("mcp_http_request" in str(item) for item in dummy.logs)


# ---------------------------------------------------------------------------
# Fix Contract v2 (P0 hardening): static guards, gate, budget, SSE, handlers
# ---------------------------------------------------------------------------


def test_p0_v2_static_guards() -> None:
    import re

    ext_dir = PROJECT_ROOT / "browser_bridge"
    content_js = (ext_dir / "content.js").read_text(encoding="utf-8")
    bg = (ext_dir / "background.js").read_text(encoding="utf-8")
    daemon_py = (PROJECT_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")

    # §1 pendingSend expiry gated on !generating && no new container, and
    # expiry falls through to manual discovery instead of returning.
    assert re.search(
        r"const hasNew\s*=\s*[^;]*containers\.length\s*>\s*pendingSend\.baselineCount",
        content_js,
    )
    assert re.search(
        r"if \(!hasNew && !generating && now - pendingSend\.at > 120000\) \{\s*"
        r"pendingSend = null;\s*\}\s*else \{",
        content_js,
    )
    # seenAssistantKey === null branch starts tracking when snapshot has content.
    assert re.search(
        r"if \(seenAssistantKey === null\) \{\s*"
        r"if \(info\.answer \|\| info\.thinking \|\| generating\) \{\s*"
        r"startTracking\(info, generating\);\s*\}\s*else \{\s*"
        r"seenAssistantKey = key;\s*\}\s*return;",
        content_js,
    )

    # §2a Stop control scoped to composer, anchored labels, exclusion regex.
    assert "function findStopControl()" in content_js
    assert re.search(
        r"function findStopControl\(\) \{\s*const root = findComposerRoot\(\);\s*"
        r"const scope = root \|\| document;",
        content_js,
    )
    assert "const STOP_LABEL_RE = /^(?:Stop response|Stop generating|Stop|停止回答|停止生成|停止)$/i;" in content_js
    assert "朗读|听|录音|语音|音频|audio|listen|speak|mic|voice|dictat|read aloud" in content_js
    assert "NON_GENERATION_STOP_RE.test" in content_js
    assert "function isStopControlVisibleEnabled" in content_js
    assert "isGenerationStopControl(button)" in content_js
    assert 'model-response[aria-busy=\\"true\\"]' in content_js or 'model-response[aria-busy="true"]' in content_js
    shell_match = re.search(r"function shellDetectStreaming\(\) \{(.*?)\n  \}", content_js, re.S)
    assert shell_match, "shellDetectStreaming function not found"
    shell_body = shell_match.group(1)
    assert 'button[aria-label*="Stop"' not in shell_body
    assert 'button[aria-label*="停止"]' not in shell_body
    assert "findStopControl()" in shell_body
    assert re.search(r'function isGenerating\(\) \{.*?findStopControl\(\)', content_js, re.S)

    # §2b chat id extraction, stale tracking/nav abort, turn epoch, trusted manual send.
    for token in (
        "function extractGeminiChatId(url)",
        "trackingChatId",
        'abortTracking("navigated_away")',
        'abortTracking("manual_send")',
        "turnEpoch += 1",
        "ev.isTrusted !== true",
        "function handleTrustedManualSend()",
        "function installManualSendListeners()",
        "turn_epoch:",
        "pendingSend.chatId",
    ):
        assert token in content_js, token
    assert content_js.count("isTrusted !== true") >= 3
    # Capture-phase document listeners for trusted manual send events.
    assert re.search(r'document\.addEventListener\(\s*"submit".*?\},\s*true\s*\)', content_js, re.S)
    assert re.search(r'document\.addEventListener\(\s*"click".*?\},\s*true\s*\)', content_js, re.S)
    assert re.search(r'document\.addEventListener\(\s*"keydown".*?\},\s*true\s*\)', content_js, re.S)

    # §3 turn failure detection + emission.
    for token in (
        "function detectResponseError()",
        "function emitTurnFailed(reason)",
        "bridge_turn_failed",
        '"error_banner"',
        '"thinking_only_empty"',
        "stableFor >= 3000",
        "tracking.containerVerified",
    ):
        assert token in content_js, token

    # §2b/§3 background controlled-sender guard + new event forwarding.
    for token in (
        "function isControlledSender(sender)",
        "UNCONTROLLED_TAB",
        'type === "bridge_turn_failed"',
        'type === "bridge_tracking_aborted"',
        'type: "gemini_turn_failed"',
        'type: "gemini_tracking_aborted"',
    ):
        assert token in bg, token
    assert bg.count("isControlledSender(sender)") >= 8
    failed_branch = bg[bg.find('if (type === "bridge_turn_failed")'):bg.find('if (type === "bridge_tracking_aborted")')]
    assert "isControlledSender(sender)" in failed_branch
    assert 'type: "gemini_turn_failed"' in failed_branch
    assert "thinking_len" in failed_branch and "answer_len" in failed_branch
    aborted_branch = bg[bg.find('if (type === "bridge_tracking_aborted")'):bg.find('if (type === "bridge_action_required")')]
    assert "isControlledSender(sender)" in aborted_branch
    assert 'type: "gemini_tracking_aborted"' in aborted_branch
    assert "chat_url" in aborted_branch and "turn_epoch" in aborted_branch
    request_session_branch = bg[
        bg.find('if (type === "bridge_request_session")') : bg.find('if (type === "bridge_stream")')
    ]
    assert "isControlledSender(sender)" in request_session_branch
    assert 'error: "UNCONTROLLED_TAB"' in request_session_branch

    # §3/§4 daemon strict session command set + handlers.
    strict_match = re.search(r"strict_session_commands = \{(.*?)\}", daemon_py, re.S)
    assert strict_match
    strict_body = strict_match.group(1)
    for token in ('"gemini_turn_failed"', '"gemini_tracking_aborted"'):
        assert token in strict_body, token
    assert 'if ctype == "gemini_turn_failed":' in daemon_py
    assert 'if ctype == "gemini_tracking_aborted":' in daemon_py
    assert "Gemini 本轮未返回正文" in daemon_py
    assert "gemini_tracking_aborted" in daemon_py


def test_p0_v2_daemon_soft_tool_gate_and_remote_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sid = daemon.fork_engine.ensure_session(str(h.repo), "ag-p0-gate")[
            "advisor_session_id"
        ]
        assert daemon.remote_soft_tool_gate_active() is False

        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            # R16/R13: connect bridge so user prompts dispatch and update the
            # per-turn soft tool gate synchronously (offline queue covered separately).
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # Plain user chat disables remote tools.
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "普通咨询问题",
                    }
                )
            )
            ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "user_send_to_gemini",
            )
            assert ack["ok"] is True
            assert daemon.remote_soft_tool_gate_active() is True

            # Explicit /ag-advisor prefix re-enables tools.
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "/ag-advisor 检查风险",
                    }
                )
            )
            ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("command") == "user_send_to_gemini",
            )
            assert ack["ok"] is True
            assert ack["prompt"].startswith("/ag-advisor")
            assert daemon.remote_soft_tool_gate_active() is False

            # tool_mode / use_skill opt-in re-enables tools even for plain text.
            for extra in ({"tool_mode": True}, {"use_skill": True}):
                overlay.send(
                    json.dumps(
                        {
                            "type": "user_send_to_gemini",
                            "advisor_session_id": sid,
                            "text": "审阅当前改动",
                            **extra,
                        }
                    )
                )
                ack, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "overlay_command_ack"
                    and m.get("command") == "user_send_to_gemini",
                )
                assert ack["ok"] is True
                assert ack["prompt"].startswith("/ag-advisor")
                assert daemon.remote_soft_tool_gate_active() is False
        finally:
            ws_close_quiet(bridge)
            ws_close_quiet(overlay)

        # Direct helper semantics.
        assert daemon._set_remote_soft_tool_gate("plain text") is False
        assert daemon.remote_soft_tool_gate_active() is True
        assert daemon._set_remote_soft_tool_gate("/ag-advisor x") is True
        assert daemon.remote_soft_tool_gate_active() is False
        assert daemon._set_remote_soft_tool_gate("plain", {"tool_mode": True}) is True
        assert daemon.remote_soft_tool_gate_active() is False

        # RemoteToolService soft gate: read-only tools stay usable; write tools stay gated.
        (h.repo / "gate.txt").write_text("hello\n", encoding="utf-8")
        daemon._remote_soft_tools_disabled = True
        original_log = daemon.log
        calls: list[tuple[Any, Any]] = []

        def capture_log(*args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            return original_log(*args, **kwargs)

        monkeypatch.setattr(daemon, "log", capture_log)
        read_calls = {"n": 0}
        real_read = daemon.snapshot_manager.read_workspace_file

        def guarded_read(*args: Any, **kwargs: Any) -> Any:
            read_calls["n"] += 1
            return real_read(*args, **kwargs)

        monkeypatch.setattr(daemon.snapshot_manager, "read_workspace_file", guarded_read)
        service = RemoteToolService(daemon)
        assert service.soft_gate_blocks("read_workspace_file") is False
        assert service.soft_gate_blocks("get_review_inbox") is False
        assert service.soft_gate_blocks("write_planning_doc") is True
        gated_read = service.read_workspace_file(str(h.repo), "gate.txt")
        assert gated_read["ok"] is True
        assert "hello" in gated_read["content"]
        gated_inbox = service.get_review_inbox()
        assert gated_inbox["ok"] is True
        assert read_calls["n"] == 1
        gated_write = service.write_planning_doc(
            workspace_id=daemon._audit_workspace_id(),
            rel_path="docs/planning/gate.md",
            content="# blocked\n",
        )
        assert gated_write["ok"] is False
        assert gated_write["error"]["code"] == "TOOLS_DISABLED_FOR_TURN"
        assert gated_write["error_code"] == "TOOLS_DISABLED_FOR_TURN"
        assert "instruction" in gated_write["error"]
        assert "Do not call more tools" in gated_write["error"]["instruction"]
        logged_titles = [args[2] for args, _ in calls if len(args) >= 3]
        assert logged_titles.count("TOOLS_DISABLED_FOR_TURN") >= 1

        # Gate off: tools work normally again.
        daemon._remote_soft_tools_disabled = False
        (h.repo / "gate-off.txt").write_text("hello again\n", encoding="utf-8")
        ok_read = service.read_workspace_file(str(h.repo), "gate-off.txt")
        assert ok_read["ok"] is True, ok_read
        assert "hello again" in ok_read["content"]
        ok_inbox = service.get_review_inbox()
        assert ok_inbox["ok"] is True, ok_inbox


def test_p0_v2_read_budget_duplicate_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with running_overlay_harness(tmp_path, serve=False) as h:
        daemon = h.daemon
        daemon._remote_soft_tools_disabled = False
        ws_repo = str(h.repo)
        (h.repo / "budget.txt").write_text(
            "".join(f"line-{idx}\n" for idx in range(1, 80)), encoding="utf-8"
        )
        other = h.repo / "other.txt"
        other.write_text("".join(f"other-{idx}\n" for idx in range(1, 40)), encoding="utf-8")

        original_log = daemon.log
        calls: list[tuple[Any, Any]] = []

        def capture_log(*args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            return original_log(*args, **kwargs)

        monkeypatch.setattr(daemon, "log", capture_log)

        # Exact duplicate (same path/range) is rejected and logged.
        service = RemoteToolService(daemon)
        first = service.read_workspace_file(ws_repo, "budget.txt", 1, 5)
        assert first["ok"] is True
        dup = service.read_workspace_file(ws_repo, "budget.txt", 1, 5)
        assert dup["ok"] is False
        assert dup["error"] == "REPEAT_READ_BLOCKED"
        assert dup["error_code"] == "REPEAT_READ_BLOCKED"
        rejection_details = [
            args[3]
            for args, _ in calls
            if len(args) >= 4 and args[2] == "read_workspace_file rejected"
        ]
        repeat_details = [
            detail
            for detail in rejection_details
            if isinstance(detail, dict) and detail.get("error_code") == "REPEAT_READ_BLOCKED"
        ]
        assert repeat_details
        for detail in repeat_details:
            assert detail.get("window_sec", 0) > 0
            assert isinstance(detail.get("first_read_age_sec"), (int, float))
            assert detail["first_read_age_sec"] >= 0
            assert detail.get("repeat_count", 0) >= 1
            assert detail.get("budget_used", 0) >= 1
            assert detail.get("budget_max") == 20
        alias_dup = service.read_workspace_file(ws_repo, "./budget.txt", 1, 5)
        assert alias_dup["ok"] is False
        assert alias_dup["error_code"] == "REPEAT_READ_BLOCKED"
        repeat_details_all = [
            args[3]
            for args, _ in calls
            if len(args) >= 4
            and args[2] == "read_workspace_file rejected"
            and isinstance(args[3], dict)
            and args[3].get("error_code") == "REPEAT_READ_BLOCKED"
        ]
        assert max(int(detail.get("repeat_count", 0)) for detail in repeat_details_all) >= 2

        # Different range / different path within budget succeed.
        diff_range = service.read_workspace_file(ws_repo, "budget.txt", 6, 10)
        assert diff_range["ok"] is True
        diff_file = service.read_workspace_file(ws_repo, "other.txt", 1, 5)
        assert diff_file["ok"] is True

        # Fresh service: 21 distinct valid reads -> 21st rejected READ_BUDGET_EXCEEDED.
        calls.clear()
        service2 = RemoteToolService(daemon)
        for idx in range(1, 21):
            res = service2.read_workspace_file(ws_repo, "budget.txt", idx, idx)
            assert res["ok"] is True, (idx, res)
        over = service2.read_workspace_file(ws_repo, "budget.txt", 21, 21)
        assert over["ok"] is False
        assert over["error"] == "READ_BUDGET_EXCEEDED"
        assert over["error_code"] == "READ_BUDGET_EXCEEDED"
        assert any(
            len(args) >= 4
            and args[2] == "read_workspace_file rejected"
            and isinstance(args[3], dict)
            and args[3].get("error_code") == "READ_BUDGET_EXCEEDED"
            for args, _ in calls
        )
        budget_details = [
            args[3]
            for args, _ in calls
            if len(args) >= 4
            and args[2] == "read_workspace_file rejected"
            and isinstance(args[3], dict)
            and args[3].get("error_code") == "READ_BUDGET_EXCEEDED"
        ]
        budget_detail = budget_details[-1]
        assert budget_detail.get("budget_used") == 20
        assert budget_detail.get("budget_max") == 20
        assert budget_detail.get("window_sec", 0) > 0
        assert isinstance(budget_detail.get("retry_after_sec"), (int, float))
        assert budget_detail["retry_after_sec"] > 0
        assert isinstance(over.get("retry_after_sec"), (int, float))
        assert over["retry_after_sec"] > 0


def test_p0_v2_sse_heartbeat_boundary_partial_cleanup_and_non_sse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import daemon.remote_mcp as remote_mcp

    monkeypatch.setattr(remote_mcp, "SSE_HEARTBEAT_INTERVAL_SEC", 0.03)
    monkeypatch.setattr(remote_mcp, "SSE_HEARTBEAT_POLL_SEC", 0.005)
    keepalive = b": keepalive\n\n"
    scope = _http_scope(
        "/mcp",
        "GET",
        {"authorization": "Bearer good-token", "accept": "text/event-stream"},
    )
    messages = [{"type": "http.request", "body": b"", "more_body": False}]
    dummy = _DummyRemoteDaemon()

    # Heartbeat fires only at event boundaries and never mid-frame.
    sent: list[dict[str, Any]] = []
    snaps: dict[str, list[bytes]] = {}

    def body_list() -> list[bytes]:
        return [m.get("body", b"") for m in sent if m.get("type") == "http.response.body"]

    async def inner_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b"data: partial", "more_body": True})
        await asyncio.sleep(0.12)
        snaps["mid_frame"] = body_list()
        await send({"type": "http.response.body", "body": b"\n\n", "more_body": True})
        await asyncio.sleep(0.12)
        snaps["after_frame"] = body_list()
        await send(
            {"type": "http.response.body", "body": b"data: done\n\n", "more_body": False}
        )
        await asyncio.sleep(0.09)
        snaps["after_close"] = body_list()

    middleware = RemoteGuardMiddleware(inner_app, dummy)

    async def run_capture() -> None:
        queue = list(messages)

        async def receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await asyncio.wait_for(middleware(scope, receive, send), timeout=5.0)

    asyncio.run(run_capture())

    assert snaps["mid_frame"] == [b"data: partial"] or keepalive not in snaps["mid_frame"]
    # Mid-frame no keepalive was injected between partial and frame terminator.
    assert keepalive not in snaps["mid_frame"]
    after = snaps["after_frame"]
    assert keepalive in after
    assert after.index(b"\n\n") < after.index(keepalive)
    # Stream closed: final frame is last, no heartbeat after final body.
    closed_bodies = snaps["after_close"]
    assert closed_bodies[-1] == b"data: done\n\n"
    assert keepalive not in closed_bodies[closed_bodies.index(b"data: done\n\n") + 1 :]
    # Headers hardening intact.
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]
    }
    assert headers["content-type"] == "text/event-stream"
    assert "no-cache" in headers["cache-control"].lower()
    assert "no-transform" in headers["cache-control"].lower()
    assert headers["x-accel-buffering"] == "no"

    # Error/exception cleanup: no hang, exception propagates.
    async def failing_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b"data: x\n\n", "more_body": True})
        raise RuntimeError("stream boom")

    failing_mw = RemoteGuardMiddleware(failing_app, dummy)

    async def run_failing() -> None:
        queue = list(messages)

        async def receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            pass

        await asyncio.wait_for(failing_mw(scope, receive, send), timeout=3.0)

    with pytest.raises(RuntimeError, match="stream boom"):
        asyncio.run(run_failing())

    # Non-SSE JSON response: no heartbeat frames injected, body unchanged.
    def make_non_sse() -> tuple[RemoteGuardMiddleware, list[dict[str, Any]]]:
        non_sse_sent: list[dict[str, Any]] = []

        async def json_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"ok":', "more_body": True})
            await asyncio.sleep(0.1)
            await send({"type": "http.response.body", "body": b"true}", "more_body": False})

        return RemoteGuardMiddleware(json_app, dummy), non_sse_sent

    non_sse_mw, non_sse_sent = make_non_sse()
    post_scope = _http_scope(
        "/mcp",
        "POST",
        {"authorization": "Bearer good-token", "content-type": "application/json"},
    )

    async def run_non_sse() -> None:
        queue = [
            {"type": "http.request", "body": b"{}", "more_body": False},
        ]

        async def receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            non_sse_sent.append(msg)

        await asyncio.wait_for(non_sse_mw(post_scope, receive, send), timeout=5.0)

    asyncio.run(run_non_sse())
    json_bodies = [
        m.get("body", b"") for m in non_sse_sent if m.get("type") == "http.response.body"
    ]
    assert json_bodies and all(keepalive not in body for body in json_bodies)
    assert b"".join(json_bodies) == b'{"ok":true}'


def test_p0_v2_sse_keepalive_before_first_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import daemon.remote_mcp as remote_mcp

    monkeypatch.setattr(remote_mcp, "SSE_HEARTBEAT_INTERVAL_SEC", 0.03)
    monkeypatch.setattr(remote_mcp, "SSE_HEARTBEAT_POLL_SEC", 0.005)
    keepalive = b": keepalive\n\n"
    scope = _http_scope(
        "/mcp",
        "GET",
        {"authorization": "Bearer good-token", "accept": "text/event-stream"},
    )
    sent: list[dict[str, Any]] = []

    async def idle_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await asyncio.sleep(0.12)
        await send(
            {"type": "http.response.body", "body": b"data: first\n\n", "more_body": False}
        )

    async def run_capture() -> None:
        queue = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive() -> dict[str, Any]:
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        middleware = RemoteGuardMiddleware(idle_app, _DummyRemoteDaemon())
        await asyncio.wait_for(middleware(scope, receive, send), timeout=5.0)

    asyncio.run(run_capture())
    bodies = [m.get("body", b"") for m in sent if m.get("type") == "http.response.body"]
    first_frame = bodies.index(b"data: first\n\n")
    assert keepalive in bodies[:first_frame]


def test_p0_v2_daemon_turn_failed_and_tracking_aborted_handlers(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-p0-handlers")
        sid = sess["advisor_session_id"]
        bound_url = "https://gemini.google.com/app/p0-bound-chat-01"
        daemon.bind_gemini_url(sid, bound_url)
        before = daemon.db.get_session(sid)
        assert before is not None

        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # Strict session required for both events.
            for ctype in ("gemini_turn_failed", "gemini_tracking_aborted"):
                bridge.send(json.dumps({"type": ctype, "turn_id": "turn-no-sid"}))
                err, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "error" and m.get("command") == ctype,
                )
                assert err["error"] == "SESSION_ID_REQUIRED"

            # gemini_turn_failed: ack ok, auth_event log, system message,
            # no bound URL change / not marked complete.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_turn_failed",
                        "advisor_session_id": sid,
                        "turn_id": "turn-fail-1",
                        "task_id": "task-fail-1",
                        "reason": "error_banner",
                        "thinking_len": 12,
                        "answer_len": 0,
                        "chat_url": "https://gemini.google.com/app/other-chat-99",
                    }
                )
            )
            ack_fail, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_turn_failed",
            )
            assert ack_fail["ok"] is True
            assert ack_fail["turn_id"] == "turn-fail-1"
            assert ack_fail["advisor_session_id"] == sid
            assert "timestamp" in ack_fail
            after_fail = daemon.db.get_session(sid)
            assert after_fail is not None
            assert after_fail["gemini_chat_url"] == before["gemini_chat_url"]
            assert int(after_fail["current_generation"]) == int(before["current_generation"])
            fail_logs = [
                row
                for row in daemon.db.list_logs(advisor_session_id=sid, limit=100)
                if row.get("title") == "gemini_turn_failed"
            ]
            assert fail_logs, "missing gemini_turn_failed auth_event log"
            fail_row = fail_logs[0]
            assert fail_row.get("log_type") == "auth_event"
            fail_text = str(fail_row)
            assert "error_banner" in fail_text
            assert "thinking_len" in fail_text and "answer_len" in fail_text
            messages = daemon.overlay_hub.store.get_messages(sid)
            assert any(
                "本轮未返回正文" in str(m.get("text", ""))
                and "error_banner" in str(m.get("text", ""))
                for m in messages
            )

            # gemini_tracking_aborted: ack ok, auth_event log sanitized,
            # overlay publish, no binding mutation.
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_tracking_aborted",
                        "advisor_session_id": sid,
                        "turn_id": "turn-abort-1",
                        "task_id": "task-abort-1",
                        "reason": "navigated_away",
                        "chat_url": "https://gemini.google.com/app/other-chat-99?x=1#frag",
                        "turn_epoch": 3,
                    }
                )
            )
            abort_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_tracking_aborted"
                and m.get("advisor_session_id") == sid,
            )
            assert abort_msg["turn_id"] == "turn-abort-1"
            assert abort_msg["reason"] == "navigated_away"
            assert abort_msg["ag_session_id"] == sess["ag_session_id"]
            ack_abort, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_tracking_aborted",
            )
            assert ack_abort["ok"] is True
            assert ack_abort["turn_id"] == "turn-abort-1"
            assert ack_abort["reason"] == "navigated_away"
            assert "timestamp" in ack_abort
            after_abort = daemon.db.get_session(sid)
            assert after_abort is not None
            assert after_abort["gemini_chat_url"] == before["gemini_chat_url"]
            abort_logs = [
                row
                for row in daemon.db.list_logs(advisor_session_id=sid, limit=100)
                if row.get("title") == "gemini_tracking_aborted"
            ]
            assert abort_logs, "missing gemini_tracking_aborted auth_event log"
            abort_row = abort_logs[0]
            assert abort_row.get("log_type") == "auth_event"
            abort_text = str(abort_row)
            assert "navigated_away" in abort_text
            assert "other-chat-99" in abort_text
            assert "?x=1" not in abort_text and "#frag" not in abort_text
            # No turn_failed system message was added for tracking_aborted.
            assert not any(
                "turn-abort-1" in str(m.get("text", "")) for m in messages
            )
        finally:
            ws_close_quiet(bridge)
            ws_close_quiet(overlay)


def test_p2_r6_granular_ui_state_staleness_and_reconnect_probe(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sess = daemon.fork_engine.ensure_session(str(h.repo), "ag-r6-ui-sync")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/r6-ui-chat-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init = ws_recv(overlay)
            assert init["type"] == "overlay_init"
            ui0 = init["gemini_ui_state"]
            assert ui0["available"] is False
            assert ui0["stale"] is True
            assert ui0["age_ms"] is None
            assert ui0["ttl_ms"] == 30000
            assert ui0["error"] == "尚未收到 Gemini 网页控件状态"
            assert ws_recv(bridge)["type"] == "auth_ok"
            ready = ws_recv(bridge)
            assert ready["type"] == "bridge_ready"
            assert ready["gemini_chat_url"] == url
            assert ready["request_ui_state"] is True

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": {
                            "available": True,
                            "model": "Hydrogen",
                            "models": ["Hydrogen", "Neon", "Carbon"],
                            "thinking": "High",
                            "thinking_options": ["Low", "Medium", "High"],
                            "controls": {"model": True, "thinking": True},
                            "composer_ok": True,
                            "send_btn_ok": True,
                            "model_menu_ok": True,
                            "thinking_ok": True,
                            "stop_btn_ok": False,
                            "generating": False,
                            "tab_id": 42,
                            "session_url": url,
                            "ts_ms": 1790000000000,
                        },
                    }
                )
            )
            msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_ui_state"
                and m.get("advisor_session_id") == sid
                and (m.get("state") or {}).get("model") == "Hydrogen"
                and (m.get("state") or {}).get("composer_ok") is True,
            )
            st = msg["state"]
            assert st["available"] is True
            assert st["composer_ok"] is True and st["send_btn_ok"] is True
            assert st["model_menu_ok"] is True and st["thinking_ok"] is True
            assert st["stop_btn_ok"] is False and st["generating"] is False
            assert st["tab_id"] == 42
            assert st["session_url"] == url
            assert st["ts_ms"] == 1790000000000
            assert st["stale"] is False
            assert isinstance(st["age_ms"], int) and 0 <= st["age_ms"] < 5000
            assert st["degraded"] is False and st["degraded_controls"] == []
            ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack" and m.get("command") == "gemini_ui_state",
            )
            assert daemon.build_bridge_ready_message()["request_ui_state"] is False

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": {
                            "available": True,
                            "model": "Hydrogen",
                            "models": ["Hydrogen"],
                            "thinking": None,
                            "thinking_options": ["Low", "Medium", "High"],
                            "controls": {"model": True, "thinking": False},
                            "composer_ok": False,
                            "send_btn_ok": False,
                            "model_menu_ok": True,
                            "thinking_ok": False,
                            "stop_btn_ok": False,
                            "generating": False,
                        },
                    }
                )
            )
            msg2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_ui_state"
                and m.get("advisor_session_id") == sid
                and (m.get("state") or {}).get("composer_ok") is False,
            )
            st2 = msg2["state"]
            assert st2["degraded"] is True
            assert set(st2["degraded_controls"]) == {"composer_ok", "send_btn_ok", "thinking_ok"}
            ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack" and m.get("command") == "gemini_ui_state",
            )

            overlay2 = ws_auth(h, "ag_overlay", advisor_session_id=sid)
            try:
                assert ws_recv(overlay2)["type"] == "auth_ok"
                init2 = ws_recv(overlay2)
                assert init2["type"] == "overlay_init"
                assert init2["gemini_ui_state"]["available"] is True
                assert init2["gemini_ui_state"]["stale"] is False
            finally:
                ws_close_quiet(overlay2)

            with daemon._gemini_ui_lock:
                daemon._gemini_ui_received_at[sid] = time.time() - 31.0
            stale_payload = daemon._gemini_ui_state_payload(sid)
            assert stale_payload["stale"] is True
            assert stale_payload["age_ms"] >= 30000
            assert daemon.build_bridge_ready_message()["request_ui_state"] is True

            overlay3 = ws_auth(h, "ag_overlay", advisor_session_id=sid)
            try:
                assert ws_recv(overlay3)["type"] == "auth_ok"
                init3 = ws_recv(overlay3)
                assert init3["type"] == "overlay_init"
                assert init3["gemini_ui_state"]["stale"] is True
            finally:
                ws_close_quiet(overlay3)
            probe, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "get_gemini_ui_state"
                and m.get("advisor_session_id") == sid,
            )
            assert probe["gemini_chat_url"] == url
            assert probe["inspect"] is False
            assert probe["silent"] is True
            assert probe["reason"] == "overlay_init"
            throttled = daemon.request_gemini_ui_state(sid, reason="test", min_interval_s=5.0)
            assert throttled["ok"] is True and throttled["queued"] is False
            assert throttled["reason"] == "throttled"
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_p2_r6_normal_browser_bridge_is_excluded_when_pwa_app_connected(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sess = daemon.fork_engine.ensure_session(str(h.repo), "ag-r6-multi-bridge")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/r6-multi-bridge-01"
        daemon.bind_gemini_url(sid, url)
        app_bridge = ws_auth(h, "pwa_bridge")
        normal_bridge = ws_auth(h, "pwa_bridge")
        overlay = None
        try:
            assert ws_recv(app_bridge)["type"] == "auth_ok"
            assert ws_recv(app_bridge)["type"] == "bridge_ready"
            app_bridge.send(
                json.dumps(
                    {
                        "type": "bridge_pwa_windows",
                        "pwa_window_id": 77,
                        "windows": [
                            {
                                "window_id": 77,
                                "window_type": "app",
                                "tab_count": 1,
                                "gemini_tab_count": 1,
                            }
                        ],
                    }
                )
            )
            app_ack, _ = ws_collect_until(
                app_bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "bridge_pwa_windows",
            )
            assert app_ack["ok"] is True and app_ack["pwa_window_id"] == 77
            assert daemon._bridge_pwa_windows["pwa_window_id"] == 77

            assert ws_recv(normal_bridge)["type"] == "auth_ok"
            assert ws_recv(normal_bridge)["type"] == "bridge_ready"
            # Old extension in a normal browser window reports normal windows
            # plus an unrelated sign-in popup with no Gemini tab.
            normal_bridge.send(
                json.dumps(
                    {
                        "type": "bridge_pwa_windows",
                        "pwa_window_id": None,
                        "windows": [
                            {
                                "window_id": 88,
                                "window_type": "normal",
                                "tab_count": 13,
                                "gemini_tab_count": 1,
                            },
                            {
                                "window_id": 89,
                                "window_type": "popup",
                                "tab_count": 1,
                                "gemini_tab_count": 0,
                            },
                        ],
                    }
                )
            )
            time.sleep(0.15)
            assert daemon._bridge_pwa_windows["pwa_window_id"] == 77
            assert daemon.ws_hub.has_role("pwa_bridge") is True
            assert daemon.ws_hub.role_counts().get("pwa_bridge") == 1

            # A normal-browser client cannot overwrite UI state.
            normal_bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": {
                            "available": True,
                            "model": "OldExtensionModel",
                            "thinking": "Low",
                            "controls": {"model": True, "thinking": True},
                        },
                    }
                )
            )
            time.sleep(0.15)
            assert daemon._gemini_ui_state_payload(sid)["model"] is None

            app_bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": {
                            "available": True,
                            "model": "Hydrogen",
                            "models": ["Hydrogen", "Neon", "Carbon"],
                            "thinking": "High",
                            "thinking_options": ["Low", "Medium", "High"],
                            "controls": {"model": True, "thinking": True},
                            "composer_ok": True,
                            "send_btn_ok": True,
                            "model_menu_ok": True,
                            "thinking_ok": True,
                            "stop_btn_ok": False,
                            "generating": False,
                            "tab_id": 77,
                            "session_url": url,
                            "ts_ms": 1790000000123,
                        },
                    }
                )
            )
            ws_collect_until(
                app_bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_ui_state",
            )
            st = daemon._gemini_ui_state_payload(sid)
            assert st["model"] == "Hydrogen" and st["composer_ok"] is True
            assert st["tab_id"] == 77 and st["session_url"] == url

            # Overlay-triggered probes only reach the controlled PWA app client.
            overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
            assert ws_recv(overlay)["type"] == "auth_ok"
            init = ws_recv(overlay)
            assert init["type"] == "overlay_init"
            assert init["gemini_ui_state"]["available"] is True
            overlay.send(
                json.dumps(
                    {
                        "type": "user_send_to_gemini",
                        "advisor_session_id": sid,
                        "text": "R6 multi-bridge guard",
                    }
                )
            )
            dispatched, _ = ws_collect_until(
                app_bridge,
                lambda m: m.get("type") == "dispatch_prompt"
                and "R6 multi-bridge guard" in str(m.get("prompt") or ""),
            )
            assert dispatched["advisor_session_id"] == sid
            try:
                leaked = ws_recv(normal_bridge, timeout=0.4)
            except TimeoutError:
                leaked = None
            assert leaked is None

            # Closing the app client marks the bridge offline even while the
            # filtered normal-browser client stays connected.
            ws_close_quiet(app_bridge)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and daemon.ws_hub.has_role("pwa_bridge"):
                time.sleep(0.05)
            assert daemon.ws_hub.has_role("pwa_bridge") is False
        finally:
            if overlay is not None:
                ws_close_quiet(overlay)
            ws_close_quiet(app_bridge)
            ws_close_quiet(normal_bridge)


def _r41_ui_state(model: str, thinking: str) -> dict[str, Any]:
    return {
        "available": True,
        "model": model,
        "models": ["Auto", "Helium", "Neon", "Carbon"],
        "thinking": thinking,
        "thinking_options": ["Low", "Medium", "High"],
        "controls": {"model": True, "thinking": True},
        "composer_ok": True,
        "send_btn_ok": True,
        "model_menu_ok": True,
        "thinking_ok": True,
    }


def test_r41_model_thinking_deep_and_gemini_lead_default_persist_and_deferred(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        sess = daemon.fork_engine.ensure_session(str(h.repo), "ag-r41-model")
        sid = sess["advisor_session_id"]
        ag_sid = sess["ag_session_id"]
        url = "https://gemini.google.com/app/r41-chat-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        prev_active = getattr(daemon, "_active_turn", None)
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            init = ws_recv(overlay)
            assert init["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            # Both deep cooperation and Gemini lead default to strongest model + highest thinking.
            for mode in ("deep", "gemini_lead"):
                row = daemon.db.get_session(sid)
                assert row is not None
                daemon.db.update_session_fields(
                    sid, expected_version=int(row["version"]), collab_mode=mode
                )
                bridge.send(
                    json.dumps(
                        {
                            "type": "gemini_ui_state",
                            "advisor_session_id": sid,
                            "gemini_chat_url": url,
                            "state": _r41_ui_state("Helium", "Low"),
                        }
                    )
                )
                msg, _ = ws_collect_until(
                    overlay,
                    lambda m: m.get("type") == "gemini_ui_state"
                    and m.get("advisor_session_id") == sid
                    and (m.get("state") or {}).get("model") == "Helium",
                )
                st = msg["state"]
                assert st["recommended_model"] == "Neon"
                assert st["recommended_thinking"] == "High"
                assert st["model_policy"]["target_model"] == "Neon"
                assert st["model_policy"]["target_thinking"] == "High"
                assert st["requested_model"] is None
                assert st["requested_thinking"] is None
                ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "bridge_ack"
                    and m.get("command") == "gemini_ui_state",
                )
                entry = daemon._prepare_dispatch_entry(
                    {
                        "session": daemon.db.get_session(sid),
                        "advisor_session_id": sid,
                        "ag_session_id": ag_sid,
                        "prompt": f"R41 默认策略 {mode}",
                        "mode": "user",
                    }
                )
                payload = entry["payload_base"]
                assert payload["requested_model"] == "Neon"
                assert payload["requested_thinking"] == "High"
                assert payload["model_policy"]["target_model"] == "Neon"
                assert payload["model_policy"]["target_thinking"] == "High"

            # Explicit user preference is saved, applied to the bridge, and persisted.
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "set_gemini_model",
                        "advisor_session_id": sid,
                        "model": "Carbon",
                    }
                )
            )
            cmd, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "set_gemini_ui" and m.get("model") == "Carbon",
            )
            assert cmd["thinking"] is None
            ack, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "set_gemini_model",
            )
            assert ack["ok"] is True and ack["queued"] is True
            assert ack.get("deferred") is False
            assert ack["gemini_ui_state"]["requested_model"] == "Carbon"
            assert ack["gemini_ui_state"]["model_policy"]["target_model"] == "Carbon"

            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "set_gemini_thinking",
                        "advisor_session_id": sid,
                        "thinking": "Medium",
                    }
                )
            )
            cmd2, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "set_gemini_ui" and m.get("thinking") == "Medium",
            )
            assert cmd2["model"] is None
            ack2, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "set_gemini_thinking",
            )
            assert ack2["ok"] is True and ack2["queued"] is True
            assert ack2["gemini_ui_state"]["requested_thinking"] == "Medium"
            assert ack2["gemini_ui_state"]["model_policy"]["target_thinking"] == "Medium"

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_ui_state",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "state": _r41_ui_state("Carbon", "Medium"),
                    }
                )
            )
            ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_ui_state"
                and m.get("advisor_session_id") == sid
                and (m.get("state") or {}).get("model") == "Carbon"
                and (m.get("state") or {}).get("thinking") == "Medium",
            )
            ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_ui_state",
            )

            # Simulated daemon restart: memory prefs are restored from SQLite,
            # and both modes dispatch with the user's saved model/thinking.
            with daemon._gemini_ui_lock:
                daemon._gemini_ui_prefs.pop(sid, None)
            restored = daemon._gemini_ui_state_payload(sid)
            assert restored["requested_model"] == "Carbon"
            assert restored["requested_thinking"] == "Medium"
            assert restored["model_policy"]["target_model"] == "Carbon"
            assert restored["model_policy"]["target_thinking"] == "Medium"
            for mode in ("deep", "gemini_lead"):
                row = daemon.db.get_session(sid)
                assert row is not None
                daemon.db.update_session_fields(
                    sid, expected_version=int(row["version"]), collab_mode=mode
                )
                entry = daemon._prepare_dispatch_entry(
                    {
                        "session": daemon.db.get_session(sid),
                        "advisor_session_id": sid,
                        "ag_session_id": ag_sid,
                        "prompt": f"R41 偏好 {mode}",
                        "mode": "user",
                    }
                )
                payload = entry["payload_base"]
                assert payload["requested_model"] == "Carbon"
                assert payload["requested_thinking"] == "Medium"
                assert payload["model_policy"]["target_model"] == "Carbon"
                assert payload["model_policy"]["target_thinking"] == "Medium"

            # Same-session active generation: save preference without touching the page;
            # it is applied automatically on the next dispatch.
            with daemon._turn_lock:
                daemon._active_turn = {
                    "turn_id": "turn_r41_active",
                    "advisor_session_id": sid,
                    "ag_session_id": ag_sid,
                    "state": "dispatching",
                }
            overlay.send(
                json.dumps(
                    {
                        "type": "overlay_action",
                        "action": "set_gemini_model",
                        "advisor_session_id": sid,
                        "model": "Neon",
                    }
                )
            )
            ack3, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "overlay_command_ack"
                and m.get("action") == "set_gemini_model",
            )
            assert ack3["ok"] is True
            assert ack3.get("deferred") is True
            assert ack3.get("queued") is False
            assert ack3["gemini_ui_state"]["requested_model"] == "Neon"
            with pytest.raises(AssertionError):
                ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "set_gemini_ui" and m.get("model") == "Neon",
                    timeout=0.4,
                )
        finally:
            with daemon._turn_lock:
                daemon._active_turn = prev_active
            with daemon._gemini_ui_lock:
                daemon._gemini_ui_prefs.pop(sid, None)
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_r41_overlay_global_model_bar_source() -> None:
    src = (PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    norm = src.replace("\r\n", "\n")
    assert 'data-r41-gemini-ui-bar="true"' in src
    assert 'data-r41-default-policy="true"' in src
    assert 'data-r41-actual-ui="true"' in src
    assert ".r32-global-ui-bar" in src
    assert "{inputOpen && (\n            <div className=\"ui-bar\"" not in norm
    assert norm.count('className="ui-bar') == 1
    bar_idx = norm.index('data-r41-gemini-ui-bar="true"')
    lead_idx = norm.index('className="r32-gemini-lead-panel"')
    assert bar_idx < lead_idx
    bundle = (PROJECT_ROOT / "daemon" / "static" / "overlay" / "bundle.js").read_text(
        encoding="utf-8"
    )
    assert "data-r41-gemini-ui-bar" in bundle



def test_permission_hardening_wait_dedup_failures_breaker_and_queue_reconcile(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-perm-hard-1")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/perm-hard-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            turn_id = "turn_page_hard_1"
            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "turn_id": turn_id,
                        "phase": "answer",
                        "delta": "real answer",
                        "is_final": False,
                    }
                )
            )
            stream_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_stream_delta"
                and m.get("turn_id") == turn_id,
            )
            assert stream_msg["answer"] == "real answer"
            row = daemon.db.get_turn_queue(turn_id)
            assert row is not None and row["state"] == "ACTIVE"
            assert "reconciled_from_bridge_event" in str(row.get("payload_json") or "")

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_stream_delta",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "turn_id": turn_id,
                        "phase": "answer",
                        "delta": "要允许 Gemini 使用“propose ag directive”吗？ 不允许 允许一次 始终允许",
                    }
                )
            )
            popup_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_stream_delta"
                and m.get("ignored") is True,
            )
            assert popup_ack.get("reason") == "permission_prompt_text"

            prompt_payload = {
                "type": "permission_prompt",
                "advisor_session_id": sid,
                "gemini_chat_url": url,
                "request_id": "perm-hard-1",
                "turn_id": turn_id,
                "tool_name": "propose ag directive",
                "prompt_text": "要允许 Gemini 使用“propose ag directive”吗？",
                "buttons": [
                    {"label": "不允许", "kind": "deny"},
                    {"label": "允许一次", "kind": "allow_once"},
                    {"label": "始终允许", "kind": "always_allow"},
                ],
            }
            bridge.send(json.dumps(prompt_payload))
            card_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "action_required"
                and m.get("kind") == "permission_confirm"
                and (m.get("detail") or {}).get("request_id") == "perm-hard-1",
            )
            card = card_msg["card"]
            created_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "permission_prompt"
                and m.get("request_id") == "perm-hard-1"
                and m.get("auto_allowed") is False,
            )
            assert created_ack["action_id"] == card["id"]
            assert card["detail"]["tool_name"] == "propose_ag_directive"
            assert card["detail"]["turn_id"] == turn_id
            assert daemon._permission_blocks_completion(sid, turn_id) is True
            actions_before = len(daemon.overlay_hub.store.get_actions(sid))

            bridge.send(json.dumps(prompt_payload))
            dup_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "permission_prompt"
                and m.get("duplicate") is True
                and m.get("request_id") == "perm-hard-1",
            )
            assert dup_ack["action_id"] == card["id"]
            assert dup_ack["auto_allowed"] is False
            assert len(daemon.overlay_hub.store.get_actions(sid)) == actions_before

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_turn_complete",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "turn_id": turn_id,
                    }
                )
            )
            wait_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "gemini_turn_complete"
                and m.get("waiting_permission") is True,
            )
            assert wait_ack.get("ignored") is True
            assert daemon.db.get_turn_queue(turn_id)["state"] == "ACTIVE"

            fail_ack = None
            for _ in range(3):
                bridge.send(
                    json.dumps(
                        {
                            "type": "permission_prompt_resolved",
                            "advisor_session_id": sid,
                            "gemini_chat_url": url,
                            "request_id": "perm-hard-1",
                            "ok": False,
                            "still_visible": True,
                            "clicked_kind": "deny",
                            "clicked_label": "不允许",
                            "code": "PERMISSION_STILL_VISIBLE",
                            "reason": "click_failed",
                        }
                    )
                )
                fail_ack, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "bridge_ack"
                    and m.get("command") == "permission_prompt_resolved"
                    and m.get("request_id") == "perm-hard-1"
                    and m.get("ok") is False,
                )
                assert fail_ack["resolved"] is False
                assert fail_ack["still_visible"] is True
            assert fail_ack is not None and fail_ack.get("breaker_open") is True
            assert daemon._permission_blocks_completion(sid, turn_id) is True
            open_actions = [
                a for a in daemon.overlay_hub.store.get_actions(sid) if a.get("id") == card["id"]
            ]
            assert open_actions and open_actions[0]["status"] == "open"

            bridge.send(json.dumps(prompt_payload))
            breaker_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "permission_prompt"
                and m.get("breaker_open") is True,
            )
            assert breaker_ack.get("duplicate") is True

            bridge.send(
                json.dumps(
                    {
                        "type": "permission_prompt_resolved",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "request_id": "perm-hard-1",
                        "decision": "deny",
                        "ok": True,
                        "still_visible": False,
                        "clicked_kind": "deny",
                        "clicked_label": "不允许",
                    }
                )
            )
            ok_ack, _ = ws_collect_until(
                bridge,
                lambda m: m.get("type") == "bridge_ack"
                and m.get("command") == "permission_prompt_resolved"
                and m.get("request_id") == "perm-hard-1"
                and m.get("ok") is True,
            )
            assert ok_ack["resolved"] is True
            assert daemon._permission_blocks_completion(sid, turn_id) is False

            bridge.send(
                json.dumps(
                    {
                        "type": "gemini_turn_complete",
                        "advisor_session_id": sid,
                        "gemini_chat_url": url,
                        "turn_id": turn_id,
                    }
                )
            )
            done_msg, _ = ws_collect_until(
                overlay,
                lambda m: m.get("type") == "gemini_turn_complete"
                and m.get("turn_id") == turn_id,
            )
            assert done_msg["advisor_session_id"] == sid
            row2 = daemon.db.get_turn_queue(turn_id)
            assert row2 is not None and row2["state"] == "COMPLETE"
            messages = daemon.overlay_hub.store.get_messages(sid, limit=50)
            assert not any("要允许 Gemini 使用" in str(m.get("text") or "") for m in messages)
            assert any("real answer" in str(m.get("text") or "") for m in messages)
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)


def test_permission_card_isolation_expiry_validation_and_mode_switch_cleanup(tmp_path: Path) -> None:
    with running_overlay_harness(tmp_path) as h:
        daemon = h.daemon
        ws_repo = str(h.repo)
        sess = daemon.fork_engine.ensure_session(ws_repo, "ag-perm-iso-1")
        sid = sess["advisor_session_id"]
        url = "https://gemini.google.com/app/perm-iso-01"
        daemon.bind_gemini_url(sid, url)
        overlay = ws_auth(h, "ag_overlay", advisor_session_id=sid)
        bridge = ws_auth(h, "pwa_bridge")
        try:
            assert ws_recv(overlay)["type"] == "auth_ok"
            assert ws_recv(overlay)["type"] == "overlay_init"
            assert ws_recv(bridge)["type"] == "auth_ok"
            assert ws_recv(bridge)["type"] == "bridge_ready"

            def send_prompt(
                turn_id: str, request_id: str, tool_display: str = "propose ag directive"
            ) -> dict[str, Any]:
                bridge.send(
                    json.dumps(
                        {
                            "type": "permission_prompt",
                            "advisor_session_id": sid,
                            "gemini_chat_url": url,
                            "request_id": request_id,
                            "turn_id": turn_id,
                            "tool_name": tool_display,
                            "prompt_text": f"要允许 Gemini 使用“{tool_display}”吗？",
                            "buttons": [
                                {"label": "不允许", "kind": "deny"},
                                {"label": "允许一次", "kind": "allow_once"},
                            ],
                        }
                    )
                )
                ack, _ = ws_collect_until(
                    bridge,
                    lambda m: m.get("type") == "bridge_ack"
                    and m.get("command") == "permission_prompt"
                    and m.get("request_id") == request_id
                    and m.get("auto_allowed") is False,
                )
                assert ack["ok"] is True
                return ack["card"]

            def card_status(card_id: str) -> str:
                for action in daemon.overlay_hub.store.get_actions(sid, limit=100):
                    if action.get("id") == card_id:
                        return str(action.get("status") or "")
                return ""

            session = daemon.db.get_session(sid) or sess
            card1 = send_prompt("turn_iso_1", "perm-iso-1")
            assert card1["detail"]["tool_name"] == "propose_ag_directive"
            assert daemon._permission_blocks_completion(sid, "turn_iso_1") is True
            # A prompt/card bound to another turn invalidates the old card.
            assert daemon._expire_stale_permission_cards(sid, turn_id="turn_iso_other") >= 1
            assert card_status(card1["id"]) == "expired"
            assert daemon._permission_blocks_completion(sid, "turn_iso_1") is False
            stale_err = daemon._validate_permission_card(session, card1)
            assert stale_err is not None and stale_err["ok"] is False
            assert stale_err["error"] in ("PERMISSION_CARD_STALE", "PERMISSION_CARD_EXPIRED")

            # Tool metadata mismatch is rejected and the bogus card is expired.
            card2 = send_prompt("turn_iso_2", "perm-iso-2")
            tampered = json.loads(json.dumps(card2, ensure_ascii=False))
            tampered["detail"]["tool_name"] = "write_planning_doc"
            mismatch = daemon._validate_permission_card(session, tampered)
            assert mismatch is not None and mismatch["ok"] is False
            assert mismatch["error"] == "PERMISSION_CARD_MISMATCH"
            assert card_status(card2["id"]) == "expired"

            # Time-based expiry invalidates card and clears the turn wait.
            card3 = send_prompt("turn_iso_2", "perm-iso-3")
            assert daemon._expire_stale_permission_cards(
                sid, turn_id="turn_iso_2", now_ts=time.time() + 86400.0
            ) >= 1
            assert card_status(card3["id"]) == "expired"
            assert daemon._permission_blocks_completion(sid, "turn_iso_2") is False
            expired_err = daemon._validate_permission_card(session, card3)
            assert expired_err is not None and expired_err["ok"] is False

            # Mode switch revokes pending permission cards/waits for the session.
            card4 = send_prompt("turn_iso_3", "perm-iso-4")
            assert daemon._permission_blocks_completion(sid, "turn_iso_3") is True
            mode_result = daemon.loop_orchestrator.set_session_mode(sid, "deep", actor="user")
            assert mode_result["collab_mode"] == "deep"
            assert card_status(card4["id"]) == "expired"
            assert daemon._permission_blocks_completion(sid, "turn_iso_3") is False
            with daemon._permission_lock:
                assert sid not in daemon._permission_turn_wait
                assert not any(
                    isinstance(rec, dict) and rec.get("advisor_session_id") == sid
                    for rec in daemon._permission_pending.values()
                )
        finally:
            ws_close_quiet(overlay)
            ws_close_quiet(bridge)
