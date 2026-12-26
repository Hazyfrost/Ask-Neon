"""Who may obtain the local token, and who may approve on the user's behalf."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from daemon.agent_control import AgentControl, AgentControlError  # noqa: E402
from daemon.main import create_local_app  # noqa: E402
from daemon.origin_guard import OriginGuard, bundled_extension_id  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402

AG_EXE = "/opt/Antigravity/Antigravity.exe"


def _guard(listener=None, **kwargs) -> OriginGuard:
    return OriginGuard(local_port=28799, listener_lookup=lambda port: listener, **kwargs)


def test_only_our_own_surfaces_are_recognised() -> None:
    guard = _guard()
    assert guard.classify("http://127.0.0.1:28799") == "console"
    assert guard.classify("vscode-file://vscode-app") == "overlay"
    assert guard.classify(f"chrome-extension://{bundled_extension_id()}") == "bridge"
    for foreign in (
        None,
        "",
        "null",
        "https://evil.example",
        "http://localhost:28799",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:bad",
        "http://127.0.0.1:28799.evil.example",
        "chrome-extension://abcdefghijklmnop",
    ):
        assert guard.classify(foreign) is None, foreign
    assert _guard(trusted_extension_ids=["abcdefghijklmnop"]).classify(
        "chrome-extension://abcdefghijklmnop"
    ) == "bridge"


@pytest.mark.parametrize(
    ("listener", "expected"),
    [
        ((AG_EXE, []), "overlay"),
        (("/opt/Antigravity/resources/bin/language_server.exe", [AG_EXE]), "overlay"),
        # A dev server started from Antigravity's terminal is still a dev server.
        (("/usr/bin/node", [AG_EXE]), None),
        # The user's projects live below a directory called "antigravity" too.
        (("/home/u/.gemini/antigravity/scratch/app/.venv/bin/python", []), None),
        (None, None),
    ],
)
def test_loopback_port_is_judged_by_its_listener(listener, expected) -> None:
    assert _guard(listener).classify("http://127.0.0.1:51234") == expected


def test_lookup_failure_is_a_rejection() -> None:
    def broken(port: int):
        raise ImportError("psutil")

    guard = OriginGuard(local_port=28799, listener_lookup=broken)
    assert guard.classify("http://127.0.0.1:51234") is None


@pytest.fixture()
def page_port():
    """A listening socket owned by this process, standing in for a page's server."""

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield sock.getsockname()[1]


def test_real_listener_lookup(page_port: int) -> None:
    origin = f"http://127.0.0.1:{page_port}"
    assert OriginGuard(local_port=28799).classify(origin) is None
    exe_dir = os.path.dirname(os.path.realpath(sys.executable))
    trusted = OriginGuard(local_port=28799, trusted_overlay_exe_dirs=[exe_dir])
    assert trusted.classify(origin) == "overlay"


def _flags(tmp_path: Path) -> dict:
    return {
        "r45_desktop_lead_enabled": True,
        "r45_direct_file_read_enabled": True,
        "r45_direct_file_write_enabled": True,
        "trusted_overlay_exe_dirs": [os.path.dirname(os.path.realpath(sys.executable))],
    }


def test_overlay_can_approve_a_remote_edit_end_to_end(tmp_path: Path, page_port: int) -> None:
    with daemon_env(tmp_path / "env", extra_config=_flags(tmp_path)) as env:
        client = TestClient(
            create_local_app(env.daemon), base_url=f"http://127.0.0.1:{env.cfg.local_port}"
        )
        origin = f"http://127.0.0.1:{page_port}"
        handshake = client.post(
            "/overlay/handshake", json={}, headers={"Origin": origin, "X-Advisor-Overlay": "1"}
        )
        assert handshake.status_code == 200, handshake.text
        bearer = {"Authorization": f"Bearer {handshake.json()['local_token']}"}

        target = Path(env.resolved) / "app.py"
        target.write_text("print('hello')\n", encoding="utf-8")
        remote = RemoteToolService(env.daemon)
        pending = remote.workspace_edit_op(
            action="apply_patch",
            workspace_path=str(env.resolved),
            rel_path="app.py",
            expected_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
            replacements=[{"target": "hello", "replacement": "bye"}],
            advisor_session_id=env.adv_id,
        )
        decide = f"/api/desktop/approvals/{pending['approval_id']}/decide"
        decision = {"decision": "approve", "user_confirmed": True}

        # Holding the token is not enough: the model's MCP bridge holds it too.
        without_ui = client.post(decide, json=decision, headers=bearer)
        assert without_ui.status_code == 403
        assert without_ui.json()["error"] == "UI_SURFACE_REQUIRED"
        assert target.read_text(encoding="utf-8") == "print('hello')\n"

        # What a browser does for a cross-origin call with an Authorization header.
        preflight = client.options(
            decide,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == origin
        assert "authorization" in preflight.headers["access-control-allow-headers"].lower()

        ui = {**bearer, "Origin": origin}
        listed = client.get("/api/desktop/approvals?status=PENDING_LOCAL_APPROVAL", headers=ui)
        assert listed.headers["access-control-allow-origin"] == origin
        assert [a["approval_id"] for a in listed.json()["approvals"]] == [pending["approval_id"]]

        approved = client.post(decide, json=decision, headers=ui)
        assert approved.status_code == 200, approved.text
        assert target.read_text(encoding="utf-8") == "print('bye')\n"

        # The overlay's reach stays limited to the desktop approval routes.
        assert client.get("/api/status", headers=ui).status_code == 403


def test_websocket_checks_origin_and_role(tmp_path: Path) -> None:
    with daemon_env(tmp_path / "env") as env:
        client = TestClient(
            create_local_app(env.daemon), base_url=f"http://127.0.0.1:{env.cfg.local_port}"
        )
        host = f"127.0.0.1:{env.cfg.local_port}"
        bridge = f"chrome-extension://{bundled_extension_id()}"
        auth = {"type": "auth", "token": env.daemon.local_auth.local_token, "protocol_version": 1}
        for origin, role in (
            ("http://localhost:3000", "ag_overlay"),
            ("chrome-extension://abcdefghijklmnop", "pwa_bridge"),
            (bridge, "ag_overlay"),
        ):
            headers = {"Host": host, "Origin": origin}
            with client.websocket_connect(f"/ws?role={role}", headers=headers) as ws:
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.send_json(auth)
                    ws.receive_json()
                assert closed.value.code == 4001
        headers = {"Host": host, "Origin": bridge}
        with client.websocket_connect("/ws?role=pwa_bridge", headers=headers) as ws:
            ws.send_json(auth)
            assert ws.receive_json()["type"] == "auth_ok"


def test_model_facing_tools_cannot_take_user_decisions(tmp_path: Path) -> None:
    with daemon_env(tmp_path / "env", paused_writes=True) as env:
        control = AgentControl(env.daemon)
        claims = {"conversation_authorized": True, "authorization_summary": "user said ok"}
        for body in (
            {"action": "set_paused_writes", "params": {"paused": False, **claims}},
            {"action": "toggle_kill_switch", "params": claims},
            {"action": "lead_resume", "params": claims},
            {"action": "lead_handback", "params": claims},
            {"action": "remote_pin_get", "params": claims},
        ):
            with pytest.raises(AgentControlError) as refused:
                control.handle(body)
            assert refused.value.code == "ACTION_NOT_ALLOWED", body
        assert env.daemon.kill_switch.is_paused() is True
        pin = env.daemon.remote_auth.get_pin()
        reset = control.handle({"action": "pin_reset", "params": claims})
        assert reset["ok"] is True
        assert env.daemon.remote_auth.get_pin() not in json.dumps(reset)
        assert env.daemon.remote_auth.get_pin() != pin

        client = TestClient(
            create_local_app(env.daemon), base_url=f"http://127.0.0.1:{env.cfg.local_port}"
        )
        bearer = {"Authorization": f"Bearer {env.daemon.local_auth.local_token}"}
        for body in (
            {"action": "lead_confirm", "command_id": "lc_x", "user_confirmed": True},
            {"action": "lead_resume"},
            {"action": "control", "control_action": "handback"},
        ):
            res = client.post("/api/lead/control", json=body, headers=bearer)
            assert res.status_code == 403 and res.json()["error"] == "UI_SURFACE_REQUIRED", body
        assert client.post("/api/lead/control", json={"action": "lead_status"}, headers=bearer).json()["ok"]
