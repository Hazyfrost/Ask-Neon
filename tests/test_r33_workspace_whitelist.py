"""R33 backend tests: current-session workspace whitelist add, guards, and feedback."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from daemon.config import compute_workspace_id, normalize_workspace_path
from daemon.main import ApiError, PushBody, create_local_app
from r27_r30_support import daemon_env


def _overlay_action(env, payload: dict, *, sid: str | None = None, ag_id: str | None = None) -> dict:
    base = {
        "type": "overlay_action",
        "advisor_session_id": env.adv_id if sid is None else sid,
        "ag_session_id": env.ag_id if ag_id is None else ag_id,
        **payload,
    }
    return env.daemon._handle_overlay_command(base, "overlay_action")


def _make_session(env, tmp_path: Path, name: str, *, path: Path | None = None):
    ws = path if path is not None else (tmp_path / name)
    if path is None:
        ws.mkdir(parents=True, exist_ok=True)
    normalized = normalize_workspace_path(str(ws))
    sess = env.daemon.db.create_session(
        ag_session_id=f"ag-{name}",
        workspace_id=compute_workspace_id(normalized),
        workspace_path=normalized,
    )
    return sess, normalized


def test_r33_status_info_and_add_from_overlay(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        sess, normalized = _make_session(env, tmp_path, "r33-new")
        sid = sess["advisor_session_id"]
        ag = sess["ag_session_id"]
        events: list[dict] = []
        original_publish = env.daemon._overlay_publish
        env.daemon._overlay_publish = lambda message, **kwargs: events.append(message)
        try:
            info = env.daemon.resolve_session_workspace_info(sid, ag)
            assert info["status"] == "can_add"
            assert info["can_add"] is True
            assert info["allowed"] is False
            assert os.path.normcase(info["path"]) == os.path.normcase(normalized)
            assert info["source"] == "session_bound"

            status_ack = _overlay_action(env, {"action": "get_workspace_info"}, sid=sid, ag_id=ag)
            assert status_ack["ok"] is True
            assert status_ack["workspace_info"]["path"] == normalized

            unconfirmed = _overlay_action(
                env,
                {"action": "workspace_add_current", "expected_workspace_path": normalized, "user_confirmed": False},
                sid=sid,
                ag_id=ag,
            )
            assert unconfirmed["ok"] is False
            assert unconfirmed["error"] == "LOCAL_CONFIRM_REQUIRED"
            assert os.path.normcase(normalized) not in {os.path.normcase(p) for p in env.daemon.config.allowed_workspaces}

            mismatch = _overlay_action(
                env,
                {
                    "action": "workspace_add_current",
                    "expected_workspace_path": str(env.resolved),
                    "user_confirmed": True,
                },
                sid=sid,
                ag_id=ag,
            )
            assert mismatch["ok"] is False
            assert mismatch["error"] == "WORKSPACE_PATH_MISMATCH"
            assert mismatch["workspace_info"]["status"] == "can_add"

            added = _overlay_action(
                env,
                {
                    "action": "workspace_add_current",
                    "expected_workspace_path": normalized,
                    "user_confirmed": True,
                    "client_action_id": "r33-confirm-1",
                },
                sid=sid,
                ag_id=ag,
            )
            assert added["ok"] is True, added
            assert added["client_action_id"] == "r33-confirm-1"
            assert added["workspace_info"]["status"] == "allowed"
            assert added["workspace_info"]["allowed"] is True
            assert added["workspace_info"]["can_add"] is False
            assert os.path.normcase(normalized) in {
                os.path.normcase(p) for p in env.daemon.config.allowed_workspaces
            }
            assert any(
                os.path.normcase(item["path"]) == os.path.normcase(normalized)
                for item in env.daemon.workspaces_payload()
            )
            logs = env.daemon.list_audit_logs(limit=200).get("logs", [])
            assert any("workspace added to whitelist" in json.dumps(row, ensure_ascii=False) for row in logs)
            assert any(
                msg.get("type") == "workspace_status_changed" and msg.get("workspace_info", {}).get("status") == "allowed"
                for msg in events
            )

            dup = _overlay_action(
                env,
                {"action": "workspace_add_current", "expected_workspace_path": normalized, "user_confirmed": True},
                sid=sid,
                ag_id=ag,
            )
            assert dup["ok"] is False
            assert dup["error"] == "WORKSPACE_ALREADY_ALLOWED"
            assert dup["workspace_info"]["status"] == "allowed"
            assert dup["workspace_info"]["can_add"] is False
        finally:
            env.daemon._overlay_publish = original_publish


def test_r33_edge_states_and_guards(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        unbound = env.daemon.resolve_session_workspace_info("missing-session-id")
        assert unbound["status"] == "unbound"
        assert unbound["can_add"] is False
        assert unbound["reason_code"] == "WORKSPACE_UNBOUND"
        with pytest.raises(ApiError) as exc_info:
            env.daemon.workspace_add_current(advisor_session_id="missing-session-id", user_confirmed=True)
        assert exc_info.value.code == "WORKSPACE_UNBOUND"

        missing_sess, missing_path = _make_session(
            env, tmp_path, "r33-missing", path=tmp_path / "does-not-exist"
        )
        missing_info = env.daemon.resolve_session_workspace_info(missing_sess["advisor_session_id"])
        assert missing_info["status"] == "path_missing"
        assert missing_info["can_add"] is False
        assert missing_info["reason_code"] == "WORKSPACE_PATH_MISSING"
        with pytest.raises(ApiError) as exc_info:
            env.daemon.workspace_add_current(
                advisor_session_id=missing_sess["advisor_session_id"],
                expected_workspace_path=missing_path,
                user_confirmed=True,
            )
        assert exc_info.value.code == "WORKSPACE_PATH_MISSING"

        root = os.path.abspath(os.sep)
        broad_sess = env.daemon.db.create_session(
            ag_session_id="ag-r33-broad",
            workspace_id="ws-r33-broad",
            workspace_path=root,
        )
        broad_info = env.daemon.resolve_session_workspace_info(broad_sess["advisor_session_id"])
        assert broad_info["can_add"] is False
        assert broad_info["reason_code"] == "WORKSPACE_TOO_BROAD"
        with pytest.raises(ApiError) as exc_info:
            env.daemon.workspace_add_current(
                advisor_session_id=broad_sess["advisor_session_id"],
                expected_workspace_path=root,
                user_confirmed=True,
            )
        assert exc_info.value.code == "WORKSPACE_TOO_BROAD"

        sess, normalized = _make_session(env, tmp_path, "r33-kill")
        env.daemon.kill_switch.set_paused(True)
        try:
            ack = _overlay_action(
                env,
                {"action": "workspace_add_current", "expected_workspace_path": normalized, "user_confirmed": True},
                sid=sess["advisor_session_id"],
                ag_id=sess["ag_session_id"],
            )
            assert ack["ok"] is False
            assert ack["error"] == "KILL_SWITCH_ACTIVE"
        finally:
            env.daemon.kill_switch.set_paused(False)

        rejected_ws = (tmp_path / "r33-rejected").resolve()
        rejected_ws.mkdir()
        push = PushBody(
            workspace_path=str(rejected_ws),
            ag_session_id="ag-r33-rejected",
            execution_id="exec-r33",
            event_id="evt-r33",
            stage="plan",
            intent="test",
            question="test?",
        )
        with pytest.raises(ApiError) as exc_info:
            env.daemon.mcp_advisor_push(push)
        assert exc_info.value.code == "WORKSPACE_NOT_ALLOWED"
        rejected_info = env.daemon.resolve_session_workspace_info(ag_session_id="ag-r33-rejected")
        assert rejected_info["source"] == "last_rejected_push"
        assert rejected_info["status"] == "can_add"
        assert rejected_info["can_add"] is True
        assert os.path.normcase(rejected_info["path"]) == os.path.normcase(normalize_workspace_path(str(rejected_ws)))


def test_r33_local_http_add_current_endpoint(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        sess, normalized = _make_session(env, tmp_path, "r33-http")
        app = create_local_app(env.daemon)
        client = TestClient(app, base_url=f"http://127.0.0.1:{env.cfg.local_port}")
        auth = {"Authorization": f"Bearer {env.daemon.local_auth.local_token}"}
        body = {
            "advisor_session_id": sess["advisor_session_id"],
            "ag_session_id": sess["ag_session_id"],
            "expected_workspace_path": normalized,
            "user_confirmed": True,
            "client_action_id": "qt-http-1",
        }
        no_header = client.post("/api/workspaces/add-current", json=body, headers=auth)
        assert no_header.status_code == 403
        assert no_header.json()["error"] == "LOCAL_UI_REQUIRED"

        added = client.post(
            "/api/workspaces/add-current",
            json=body,
            headers={**auth, "X-Advisor-Local-UI": "qt-orb"},
        )
        assert added.status_code == 200, added.text
        payload = added.json()
        assert payload["ok"] is True
        assert payload["workspace_info"]["status"] == "allowed"
        assert payload["workspace_path"] == normalized
        assert os.path.normcase(normalized) in {
            os.path.normcase(p) for p in env.daemon.config.allowed_workspaces
        }
        duplicate = client.post(
            "/api/workspaces/add-current",
            json=body,
            headers={**auth, "X-Advisor-Local-UI": "qt-orb"},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"] == "WORKSPACE_ALREADY_ALLOWED"
