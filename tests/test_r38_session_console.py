"""R38: plugin panel admin console + per-session data/plan/roadmap views.

Covers action allowlist/forbidden keys, local token + strict Origin checks,
remote MCP isolation, sanitized admin summary/snapshot, panel-confirmed write
flow with audits, per-session detail isolation, read-only planning docs,
offline degradation, and static XSS/security constraints in the MCP App HTML.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from daemon.origin_guard import bundled_extension_id
from daemon.main import create_local_app, create_remote_app  # noqa: E402
from daemon.panel_console import MAX_PLANNING_DOC_BYTES  # noqa: E402
from daemon.remote_mcp import REMOTE_TOOL_NAMES  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402

EXPECTED_WRITES = ["bridge_refresh", "set_paused_writes", "workspace_add", "workspace_remove"]


def _local_client(env):
    return TestClient(
        create_local_app(env.daemon),
        base_url=f"http://127.0.0.1:{env.cfg.local_port}",
    )


def _origin(env) -> str:
    return f"http://127.0.0.1:{env.cfg.local_port}"


def _headers(env, *, origin: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {env.daemon.local_auth.local_token}"}
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _panel_post(client: TestClient, headers: dict[str, str], action: str, params: dict | None = None, **extra):
    body = {"action": action, "params": dict(params or {})}
    body.update(extra)
    return client.post("/api/mcp/panel_action", json=body, headers=headers)


def _prepare(client: TestClient, headers: dict[str, str], action: str, params: dict | None = None) -> dict:
    res = _panel_post(
        client,
        headers,
        "prepare_action",
        {"action": action, "params": dict(params or {})},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True
    assert data["requires_second_confirmation"] is True
    assert data["confirmation_nonce"]
    return data


def test_r38_bridge_allowlist_forbidden_keys_annotations_and_sanitization(monkeypatch) -> None:
    import mcp_bridge.server as bridge

    calls: list[tuple[str, dict]] = []

    def fake_safe(endpoint: str, payload: dict) -> dict:
        calls.append((endpoint, dict(payload)))
        if endpoint == "advisor_control" and payload.get("action") == "status":
            return {
                "ok": True,
                "daemon_online": True,
                "pin": "123456",
                "local_token": "secret-token",
                "active_tokens": 1,
                "daemon": {"running": True},
                "bridge_connected": True,
                "workspace_info": {},
            }
        if endpoint == "advisor_control" and payload.get("action") == "sessions":
            return {
                "ok": True,
                "sessions": [
                    {"advisor_session_id": "adv-1", "workspace_path": "C:/ws", "pin": "777777"}
                ],
            }
        if endpoint == "advisor_control" and payload.get("action") == "pending_actions":
            return {"ok": True, "actions": [], "count": 0}
        return {
            "ok": True,
            "pin": "654321",
            "local_token": "secret-token",
            "nested": {"token": "tok-value", "safe": "yes"},
        }

    monkeypatch.setattr(bridge, "_safe_call", fake_safe)

    denied = bridge.advisor_app_action("send_prompt", {"text": "hi"})
    assert denied["ok"] is False and denied["error"] == "APP_ACTION_NOT_ALLOWED"
    assert calls == []

    missing_confirm = bridge.advisor_app_action("workspace_add", {"path": "C:/ws"})
    assert missing_confirm["error"] == "PANEL_CONFIRMATION_REQUIRED" and calls == []

    missing_nonce = bridge.advisor_app_action(
        "set_paused_writes", {"paused": True, "panel_confirmed": True}
    )
    assert missing_nonce["error"] == "PANEL_CONFIRMATION_REQUIRED" and calls == []

    for key in ("valve", "consent", "force", "user_confirmed", "auto_approved", "conversation_authorized"):
        blocked = bridge.advisor_app_action(
            "prepare_action", {"action": "kill_switch", "params": {key: True}}
        )
        assert blocked["error"] == "APP_ACTION_FORBIDDEN_KEY", key
    top_blocked = bridge.advisor_app_action("status", {"force": True})
    assert top_blocked["error"] == "APP_ACTION_FORBIDDEN_KEY"
    assert calls == []

    snap = bridge.advisor_app_action("snapshot", {})
    snap_text = json.dumps(snap)
    assert snap["daemon_online"] is True
    assert snap["status"]["active_tokens"] == 1
    assert "123456" not in snap_text and "777777" not in snap_text
    assert "secret-token" not in snap_text and '"pin"' not in snap_text
    assert "local_token" not in snap_text

    detail = bridge.advisor_app_action("session_detail", {"advisor_session_id": "adv-1"})
    assert calls[-1] == (
        "panel_action",
        {"action": "session_detail", "params": {"advisor_session_id": "adv-1"}},
    )
    detail_text = json.dumps(detail)
    assert "654321" not in detail_text and "tok-value" not in detail_text
    assert detail["nested"]["safe"] == "yes" and "token" not in detail["nested"]

    prep = bridge.advisor_app_action(
        "prepare_action", {"action": "kill_switch", "params": {"paused": True}}
    )
    assert prep["ok"] is True
    assert calls[-1][0] == "panel_action" and calls[-1][1]["action"] == "prepare_action"

    wrote = bridge.advisor_app_action(
        "set_paused_writes",
        {"paused": True, "panel_confirmed": True, "confirmation_nonce": "nonce-1"},
    )
    assert wrote["ok"] is True
    assert calls[-1] == (
        "panel_action",
        {
            "action": "set_paused_writes",
            "params": {"paused": True, "panel_confirmed": True, "confirmation_nonce": "nonce-1"},
        },
    )

    before = len(calls)
    for action in (
        "session_detail",
        "planning_doc",
        "planning_docs",
        "console_summary",
        "prepare_action",
        "workspace_add",
        "workspace_remove",
        "bridge_refresh",
        "refresh_bridge",
    ):
        out = bridge.advisor_control(action)
        assert out["ok"] is False and out["error"] == "APP_ACTION_NOT_ALLOWED", action
    assert len(calls) == before

    tool = bridge.server._tool_manager._tools["advisor_app_action"]
    assert tool.meta == {"ui": {"visibility": ["app"]}}
    ann = tool.annotations
    assert ann.read_only_hint is False
    assert ann.destructive_hint is False
    assert ann.idempotent_hint is True
    assert ann.open_world_hint is False
    alias_dump = ann.model_dump(by_alias=True, exclude_none=True)
    assert alias_dump.get("readOnlyHint") is False
    assert alias_dump.get("destructiveHint") is False
    assert alias_dump.get("idempotentHint") is True
    assert alias_dump.get("openWorldHint") is False


def test_r38_local_token_origin_and_remote_surface_isolation(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        client = _local_client(env)
        good = _headers(env)
        valid_origin = _origin(env)

        assert client.get("/api/status").status_code == 401
        assert client.get(f"/api/sessions/{env.adv_id}/detail").status_code == 401
        assert client.post("/api/mcp/panel_action", json={"action": "console_summary"}, headers={}).status_code == 401
        assert client.get("/api/paused-writes").status_code == 401
        assert client.get("/api/workspaces").status_code == 401
        assert client.get("/api/sessions", headers={"Authorization": "Bearer wrong"}).status_code == 401

        evil_origins = [
            "https://evil.example",
            "http://localhost:28799",
            "null",
            f"http://127.0.0.1:{env.cfg.local_port + 1}",
        ]
        for evil in evil_origins:
            bad_headers = {**good, "Origin": evil}
            res = client.post(
                "/api/mcp/panel_action",
                json={"action": "console_summary", "params": {}},
                headers=bad_headers,
            )
            assert res.status_code == 403 and res.json()["error"] == "INVALID_ORIGIN", evil
            res = client.get(f"/api/sessions/{env.adv_id}/detail", headers=bad_headers)
            assert res.status_code == 403 and res.json()["error"] == "INVALID_ORIGIN", evil
            res = client.get("/api/paused-writes", headers=bad_headers)
            assert res.status_code == 403 and res.json()["error"] == "INVALID_ORIGIN", evil
            res = client.post("/api/tunnel/stop", headers=bad_headers)
            assert res.status_code == 403 and res.json()["error"] == "INVALID_ORIGIN", evil

        ok_headers = {**good, "Origin": valid_origin}
        res = client.post(
            "/api/mcp/panel_action",
            json={"action": "console_summary", "params": {}},
            headers=ok_headers,
        )
        assert res.status_code == 200 and res.json()["ok"] is True
        res = client.get(f"/api/sessions/{env.adv_id}/detail", headers=ok_headers)
        assert res.status_code == 200 and res.json()["ok"] is True
        res = client.get("/api/paused-writes", headers=ok_headers)
        assert res.status_code == 200 and res.json()["ok"] is True

        ext_headers = {**good, "Origin": f"chrome-extension://{bundled_extension_id()}"}
        res = client.get(f"/api/sessions/{env.adv_id}/detail", headers=ext_headers)
        assert res.status_code == 403 and res.json()["error"] == "INVALID_ORIGIN"
        res = client.post("/api/shell/workdir_diff", json={}, headers=ext_headers)
        assert res.json().get("error") != "INVALID_ORIGIN"

        remote_app = create_remote_app(env.daemon)
        remote_client = TestClient(
            remote_app, base_url=f"http://127.0.0.1:{env.cfg.remote_port}"
        )
        for path in (
            "/api/mcp/panel_action",
            f"/api/sessions/{env.adv_id}/detail",
            f"/api/sessions/{env.adv_id}/planning-doc",
            "/api/paused-writes",
            "/api/workspaces",
            "/api/audit/logs",
        ):
            if path == "/api/mcp/panel_action":
                rr = remote_client.post(
                    path, json={"action": "console_summary", "params": {}}, headers=good
                )
            else:
                rr = remote_client.get(path, headers=good)
            assert rr.status_code in (404, 405), (path, rr.status_code, rr.text[:200])
            assert rr.status_code != 200

        assert "advisor_app_action" not in REMOTE_TOOL_NAMES
        for name in EXPECTED_WRITES + ["session_detail", "planning_doc", "planning_docs", "console_summary"]:
            assert name not in REMOTE_TOOL_NAMES


def test_r38_console_summary_sanitized_and_metadata_complete(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        client = _local_client(env)
        headers = {**_headers(env), "Origin": _origin(env)}
        res = _panel_post(client, headers, "console_summary", {})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["ok"] is True
        raw_pin = env.daemon.remote_auth.get_pin()
        raw_text = json.dumps(data)
        assert raw_pin and raw_pin not in raw_text
        assert '"pin"' not in raw_text
        assert "local_token" not in raw_text
        assert str(env.daemon.local_auth.local_token) not in raw_text
        assert data["daemon"]["local_port"] == env.cfg.local_port
        assert data["daemon"]["remote_port"] == env.cfg.remote_port
        assert "tunnel" in data and "remote_mcp_url" in data
        assert data["default_gem_url"] is not None
        assert "ephemeral_chat_mode" in data
        assert "tunnel_idle_timeout_minutes" in data
        assert isinstance(data["paused_writes"], bool)
        assert "pending_count" in data and "sessions_count" in data
        assert data["auth_meta"]["pin_configured"] is True
        assert data["auth_meta"]["pin_length"] == len(raw_pin)
        assert "active_tokens" in data["auth_meta"]
        assert "registered_clients" in data["auth_meta"]
        assert isinstance(data["sessions"], list)
        assert isinstance(data["inbox"], dict)
        assert data["bridge"]["connected"] in (True, False)
        assert data["allowed_panel_writes"] == EXPECTED_WRITES

        detail = client.get(
            f"/api/sessions/{env.adv_id}/detail",
            headers={**_headers(env), "Origin": _origin(env)},
        )
        assert detail.status_code == 200, detail.text
        dd = detail.json()
        for key in (
            "session_meta",
            "binding",
            "workspace_info",
            "queue_state",
            "pending_actions",
            "pending_reviews",
            "task_history",
            "handoff_history",
            "audit_logs",
            "deep_collab",
            "decisions",
            "plan_reviews",
            "plan_graph",
            "planning_docs",
            "generated_at",
        ):
            assert key in dd, key
        assert dd["advisor_session_id"] == env.adv_id
        assert raw_pin not in json.dumps(dd)
        assert str(env.daemon.local_auth.local_token) not in json.dumps(dd)


def test_r38_panel_write_flow_confirmation_and_audits(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        client = _local_client(env)
        headers = {**_headers(env), "Origin": _origin(env)}
        new_ws = (tmp_path / "extra_ws").resolve()
        new_ws.mkdir()

        prep = _prepare(client, headers, "workspace_add", {"path": str(new_ws)})
        assert prep["action"] == "workspace_add"
        nonce = prep["confirmation_nonce"]
        assert str(new_ws) not in json.dumps(env.daemon.workspaces_payload())

        no_confirm = _panel_post(client, headers, "workspace_add", {"path": str(new_ws)})
        assert no_confirm.status_code == 403
        assert no_confirm.json()["error"] == "PANEL_CONFIRMATION_REQUIRED"

        mismatch = _panel_post(
            client,
            headers,
            "workspace_add",
            {
                "path": str(tmp_path),
                "panel_confirmed": True,
                "confirmation_nonce": nonce,
            },
        )
        assert mismatch.status_code == 403
        assert mismatch.json()["error"] == "PANEL_CONFIRMATION_MISMATCH"
        reused = _panel_post(
            client,
            headers,
            "workspace_add",
            {
                "path": str(new_ws),
                "panel_confirmed": True,
                "confirmation_nonce": nonce,
            },
        )
        assert reused.status_code == 403
        assert reused.json()["error"] == "PANEL_CONFIRMATION_INVALID"

        prep2 = _prepare(client, headers, "workspace_add", {"path": str(new_ws)})
        nonce2 = prep2["confirmation_nonce"]
        ok_add = _panel_post(
            client,
            headers,
            "workspace_add",
            {
                "path": str(new_ws),
                "panel_confirmed": True,
                "confirmation_nonce": nonce2,
            },
        )
        assert ok_add.status_code == 200, ok_add.text
        assert ok_add.json()["ok"] is True
        assert any(
            item.get("path") == str(new_ws).replace("\\", "/")
            or item.get("path") == str(new_ws)
            for item in env.daemon.workspaces_payload()
        )
        repeat = _panel_post(
            client,
            headers,
            "workspace_add",
            {
                "path": str(new_ws),
                "panel_confirmed": True,
                "confirmation_nonce": nonce2,
            },
        )
        assert repeat.status_code == 403
        assert repeat.json()["error"] == "PANEL_CONFIRMATION_INVALID"

        prep_remove = _prepare(client, headers, "workspace_remove", {"path": str(new_ws)})
        ok_remove = _panel_post(
            client,
            headers,
            "workspaces_remove",
            {
                "path": str(new_ws),
                "panel_confirmed": True,
                "confirmation_nonce": prep_remove["confirmation_nonce"],
            },
        )
        assert ok_remove.status_code == 200 and ok_remove.json()["ok"] is True

        prep_kill = _prepare(client, headers, "kill_switch", {"paused": True})
        assert prep_kill["action"] == "set_paused_writes"
        ok_kill = _panel_post(
            client,
            headers,
            "set_paused_writes",
            {
                "paused": True,
                "panel_confirmed": True,
                "confirmation_nonce": prep_kill["confirmation_nonce"],
            },
        )
        assert ok_kill.status_code == 200, ok_kill.text
        assert ok_kill.json()["paused_writes"] is True
        assert env.daemon.kill_switch.is_paused() is True

        prep_resume = _prepare(client, headers, "toggle_kill_switch", {"paused": False})
        ok_resume = _panel_post(
            client,
            headers,
            "set_paused_writes",
            {
                "paused": False,
                "panel_confirmed": True,
                "confirmation_nonce": prep_resume["confirmation_nonce"],
            },
        )
        assert ok_resume.status_code == 200 and ok_resume.json()["paused_writes"] is False

        prep_bridge = _prepare(client, headers, "bridge_refresh", {})
        ok_bridge = _panel_post(
            client,
            headers,
            "bridge_refresh",
            {"panel_confirmed": True, "confirmation_nonce": prep_bridge["confirmation_nonce"]},
        )
        assert ok_bridge.status_code == 200, ok_bridge.text
        bdata = ok_bridge.json()
        assert bdata["ok"] is True and bdata["action"] == "bridge_refresh"
        assert bdata["pushed"] is False and bdata["bridge_connected"] is False
        assert isinstance(bdata["bridge_epoch"], int)

        denied_tunnel = _panel_post(
            client,
            headers,
            "prepare_action",
            {"action": "tunnel_start", "params": {}},
        )
        assert denied_tunnel.status_code == 403
        assert denied_tunnel.json()["error"] == "APP_ACTION_NOT_ALLOWED"
        denied_tunnel_exec = _panel_post(
            client,
            headers,
            "tunnel_stop",
            {"panel_confirmed": True, "confirmation_nonce": "x"},
        )
        assert denied_tunnel_exec.status_code == 403
        assert denied_tunnel_exec.json()["error"] == "APP_ACTION_NOT_ALLOWED"

        denied_valve = _panel_post(
            client,
            headers,
            "prepare_action",
            {"action": "kill_switch", "params": {"force": True}},
        )
        assert denied_valve.status_code == 403
        assert denied_valve.json()["error"] == "APP_ACTION_FORBIDDEN_KEY"
        top_valve = _panel_post(client, _headers(env), "console_summary", user_confirmed=True)
        assert top_valve.status_code == 403
        assert top_valve.json()["error"] == "APP_ACTION_FORBIDDEN_KEY"
        top_unknown = _panel_post(client, _headers(env), "console_summary", force=True)
        assert top_unknown.status_code in (400, 422)

        logs_res = client.get("/api/audit/logs", params={"limit": 200}, headers=headers)
        assert logs_res.status_code == 200, logs_res.text
        logs_payload = logs_res.json()
        logs_text = json.dumps(logs_payload, ensure_ascii=False)
        for expected in (
            "panel admin: workspace_add",
            "panel admin: workspace_remove",
            "panel admin: set_paused_writes",
            "panel admin: bridge_refresh",
        ):
            assert expected in logs_text, expected

        def _flatten_strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for key, item in value.items():
                    yield str(key)
                    yield from _flatten_strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from _flatten_strings(item)

        all_strings = list(_flatten_strings(logs_payload))
        assert any(s.replace("\\", "/") == new_ws.as_posix() for s in all_strings)
        assert nonce2 not in logs_text
        assert prep_kill["confirmation_nonce"] not in logs_text
        assert str(env.daemon.local_auth.local_token) not in logs_text
        assert env.daemon.remote_auth.get_pin() not in logs_text


def _git_init_workspace(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "r38@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "R38 Tester"], check=True)
    (path / "README.txt").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init r38"], check=True)


def test_r38_session_detail_isolation_plan_and_roadmap_lists(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ws_a = env.ws
        ws_b = (tmp_path / "repo_b").resolve()
        _git_init_workspace(ws_b)
        env.daemon.add_workspace(str(ws_b))
        resolved_b, wid_b = env.daemon._resolve_workspace(str(ws_b))
        session_b = env.daemon.db.create_session(
            ag_session_id="ag-r38-b", workspace_id=wid_b, workspace_path=str(resolved_b)
        )
        adv_b = session_b["advisor_session_id"]
        assert adv_b != env.adv_id

        (ws_a / "docs" / "planning").mkdir(parents=True, exist_ok=True)
        (ws_a / "docs" / "planning" / "roadmap.md").write_text("# Roadmap A\n\n- phase A\n", encoding="utf-8")
        (ws_a / "docs" / "planning" / "stages").mkdir(parents=True, exist_ok=True)
        (ws_a / "docs" / "planning" / "stages" / "p1.md").write_text("# Phase A1\n", encoding="utf-8")
        (ws_b / "docs" / "planning").mkdir(parents=True, exist_ok=True)
        (ws_b / "docs" / "planning" / "roadmap.md").write_text("# Roadmap B only\n", encoding="utf-8")

        mode = env.orch.set_session_mode(env.adv_id, "deep")
        assert mode["ok"] is True
        started = env.orch.start_loop(env.adv_id, "R38 session A isolated goal")
        assert started["ok"] is True
        loop_a = started["loop"]["loop_run_id"]

        env.daemon.log(env.workspace_id, "auth_event", "session A only marker", {"marker": "A"}, advisor_session_id=env.adv_id)
        env.daemon.log(wid_b, "auth_event", "session B only marker", {"marker": "B"}, advisor_session_id=adv_b)

        client = _local_client(env)
        headers = {**_headers(env), "Origin": _origin(env)}
        active_before = env.daemon.get_active_session_id()
        sess_a_before = env.daemon.db.get_session(env.adv_id)
        sess_b_before = env.daemon.db.get_session(adv_b)

        res_a = client.get(f"/api/sessions/{env.adv_id}/detail", headers=headers)
        res_b = client.get(f"/api/sessions/{adv_b}/detail", headers=headers)
        assert res_a.status_code == 200, res_a.text
        assert res_b.status_code == 200, res_b.text
        data_a, data_b = res_a.json(), res_b.json()

        assert data_a["advisor_session_id"] == env.adv_id
        assert data_b["advisor_session_id"] == adv_b
        assert Path(data_a["workspace_info"].get("workspace_path") or ws_a).resolve() == ws_a.resolve()
        assert Path(data_b["workspace_info"].get("workspace_path") or ws_b).resolve() == ws_b.resolve()
        assert data_a["loop_state"] is not None
        assert data_a["active_loop"] is not None
        assert data_b["loop_state"] is None
        assert data_b["active_loop"] is None
        assert data_b["decisions"]["decisions"] == []
        assert data_b["plan_reviews"]["reviews"] == []
        assert data_b["plan_graph"]["ok"] is False
        assert data_a["decisions"]["loop_run_id"] in (loop_a, None) or data_a["binding"].get("active_loop_id") in (loop_a, None)
        assert data_a["plan_graph"].get("svg") is None and data_a["plan_graph"].get("state") is None
        assert "plan_graph_meta" in data_a and "roadmap_nodes" in data_a and "plan_reviews" in data_a

        files_a = [f["rel_path"] for f in data_a["planning_docs"]["files"]]
        files_b = [f["rel_path"] for f in data_b["planning_docs"]["files"]]
        assert files_a == ["docs/planning/roadmap.md", "docs/planning/stages/p1.md"]
        assert files_b == ["docs/planning/roadmap.md"]
        for item in data_a["planning_docs"]["files"]:
            assert set(item.keys()) >= {"rel_path", "size_bytes", "updated_at", "sha256"}
            assert "content" not in item

        logs_a = json.dumps(data_a["audit_logs"], ensure_ascii=False)
        logs_b = json.dumps(data_b["audit_logs"], ensure_ascii=False)
        assert "session A only marker" in logs_a and "session B only marker" not in logs_a
        assert "session B only marker" in logs_b and "session A only marker" not in logs_b

        doc_b = client.get(
            f"/api/sessions/{adv_b}/planning-doc",
            params={"rel_path": "docs/planning/roadmap.md"},
            headers=headers,
        )
        assert doc_b.status_code == 200 and "# Roadmap B only" in doc_b.json()["content"]
        doc_a = client.get(
            f"/api/sessions/{env.adv_id}/planning-doc",
            params={"rel_path": "docs/planning/roadmap.md"},
            headers=headers,
        )
        assert doc_a.status_code == 200 and "# Roadmap A" in doc_a.json()["content"]

        panel_detail_b = _panel_post(client, headers, "session_detail", {"advisor_session_id": adv_b})
        assert panel_detail_b.status_code == 200
        assert panel_detail_b.json()["advisor_session_id"] == adv_b
        panel_list_b = _panel_post(client, headers, "planning_docs", {"advisor_session_id": adv_b})
        assert panel_list_b.status_code == 200
        assert [f["rel_path"] for f in panel_list_b.json()["files"]] == ["docs/planning/roadmap.md"]

        assert env.daemon.get_active_session_id() == active_before
        assert env.daemon.db.get_session(env.adv_id)["gemini_chat_url"] == sess_a_before["gemini_chat_url"]
        assert env.daemon.db.get_session(adv_b)["gemini_chat_url"] == sess_b_before["gemini_chat_url"]
        assert env.daemon.db.get_session(env.adv_id)["active_loop_id"] == sess_a_before["active_loop_id"]
        assert env.daemon.db.get_session(adv_b)["active_loop_id"] == sess_b_before["active_loop_id"]

        missing = client.get("/api/sessions/does-not-exist/detail", headers=headers)
        assert missing.status_code == 404 and missing.json()["error"] == "SESSION_NOT_FOUND"


def test_r38_planning_doc_read_only_constraints(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ws = env.resolved
        planning = ws / "docs" / "planning"
        planning.mkdir(parents=True, exist_ok=True)
        secret_line = "Authorization: Bearer abcdefghijklmnopqrstuvwx123456"
        raw_content = "# 路线图\n\n- 阶段一\n\n" + secret_line + "\n"
        roadmap = planning / "roadmap.md"
        roadmap.write_text(raw_content, encoding="utf-8")
        raw_bytes = roadmap.read_bytes()
        (planning / "stages").mkdir(exist_ok=True)
        (planning / "stages" / "s1.md").write_text("# 阶段 S1\n\n内容\n", encoding="utf-8")
        (planning / "ignore.txt").write_text("not markdown\n", encoding="utf-8")
        (ws / "src").mkdir(exist_ok=True)
        (ws / "src" / "secret.py").write_text("API_KEY = 'business-source-must-not-leak'\n", encoding="utf-8")
        (planning / "bad.md").write_bytes(b"\xff\xfe\x00bad")
        (planning / "big.md").write_text("a" * (MAX_PLANNING_DOC_BYTES + 1), encoding="utf-8")

        client = _local_client(env)
        headers = {**_headers(env), "Origin": _origin(env)}
        url = f"/api/sessions/{env.adv_id}/planning-doc"

        ok = client.get(url, params={"rel_path": "docs/planning/roadmap.md"}, headers=headers)
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["ok"] is True
        assert body["rel_path"] == "docs/planning/roadmap.md"
        assert body["directory"] == "docs/planning"
        assert body["size_bytes"] == len(raw_bytes)
        assert body["sha256"] == hashlib.sha256(raw_bytes).hexdigest()
        assert "# 路线图" in body["content"]
        assert "[REDACTED:BEARER_TOKEN]" in body["content"]
        assert "abcdefghijklmnopqrstuvwx123456" not in body["content"]
        assert "business-source-must-not-leak" not in json.dumps(body)

        nested = _panel_post(
            client,
            headers,
            "planning_doc",
            {"advisor_session_id": env.adv_id, "rel_path": "docs/planning/stages/s1.md"},
        )
        assert nested.status_code == 200, nested.text
        assert nested.json()["content"].startswith("# 阶段 S1")
        assert nested.json()["directory"] == "docs/planning/stages"

        listing = _panel_post(client, headers, "planning_docs", {"advisor_session_id": env.adv_id})
        assert listing.status_code == 200, listing.text
        ldata = listing.json()
        rel_paths = [item["rel_path"] for item in ldata["files"]]
        assert "docs/planning/roadmap.md" in rel_paths
        assert "docs/planning/stages/s1.md" in rel_paths
        assert "docs/planning/ignore.txt" not in rel_paths
        assert "src/secret.py" not in rel_paths
        for item in ldata["files"]:
            assert set(item.keys()) == {"rel_path", "size_bytes", "updated_at", "sha256"}
            assert "content" not in item

        invalid_paths = [
            "../outside.md",
            "docs/planning/../secret.md",
            "docs/other/a.md",
            "src/secret.py",
            "docs/planning/a.txt",
            "docs/planning/.md",
            str(roadmap),
            "docs\\planning\\..\\secret.md",
        ]
        for bad in invalid_paths:
            res = client.get(url, params={"rel_path": bad}, headers=headers)
            assert res.status_code == 403, (bad, res.status_code, res.text)
            assert res.json()["error"] == "INVALID_PATH", (bad, res.text)

        missing = client.get(url, params={"rel_path": "docs/planning/nope.md"}, headers=headers)
        assert missing.status_code == 404 and missing.json()["error"] == "FILE_NOT_FOUND"

        too_big = client.get(url, params={"rel_path": "docs/planning/big.md"}, headers=headers)
        assert too_big.status_code == 413
        assert too_big.json()["error"] == "PLANNING_DOC_TOO_LARGE"

        bad_utf8 = client.get(url, params={"rel_path": "docs/planning/bad.md"}, headers=headers)
        assert bad_utf8.status_code == 400
        assert bad_utf8.json()["error"] == "INVALID_CONTENT_ENCODING"

        # Workspace without docs/planning -> empty listing + empty states, no error.
        ws_empty = (tmp_path / "repo_empty").resolve()
        _git_init_workspace(ws_empty)
        env.daemon.add_workspace(str(ws_empty))
        resolved_e, wid_e = env.daemon._resolve_workspace(str(ws_empty))
        session_e = env.daemon.db.create_session(
            ag_session_id="ag-r38-empty", workspace_id=wid_e, workspace_path=str(resolved_e)
        )
        adv_e = session_e["advisor_session_id"]
        empty_list = _panel_post(client, headers, "planning_docs", {"advisor_session_id": adv_e})
        assert empty_list.status_code == 200, empty_list.text
        edata = empty_list.json()
        assert edata["ok"] is True and edata["count"] == 0 and edata["files"] == []
        assert edata["status"] == "directory_missing"
        empty_doc = client.get(
            f"/api/sessions/{adv_e}/planning-doc",
            params={"rel_path": "docs/planning/roadmap.md"},
            headers=headers,
        )
        assert empty_doc.status_code == 404 and empty_doc.json()["error"] == "FILE_NOT_FOUND"
        empty_detail = client.get(f"/api/sessions/{adv_e}/detail", headers=headers)
        assert empty_detail.status_code == 200
        assert empty_detail.json()["planning_docs"]["files"] == []
        assert empty_detail.json()["planning_docs"]["status"] == "directory_missing"

        # Foreign (non-whitelisted) workspace session never exposes planning content.
        foreign = (tmp_path / "foreign").resolve()
        (foreign / "docs" / "planning").mkdir(parents=True)
        (foreign / "docs" / "planning" / "roadmap.md").write_text("# Foreign Secret\n", encoding="utf-8")
        from daemon.config import compute_workspace_id

        foreign_sess = env.daemon.db.create_session(
            ag_session_id="ag-r38-foreign",
            workspace_id=compute_workspace_id(foreign),
            workspace_path=str(foreign),
        )
        adv_f = foreign_sess["advisor_session_id"]
        foreign_list = _panel_post(client, headers, "planning_docs", {"advisor_session_id": adv_f})
        assert foreign_list.status_code == 200
        assert foreign_list.json()["files"] == []
        assert foreign_list.json()["status"] == "workspace_not_allowed"
        foreign_doc = client.get(
            f"/api/sessions/{adv_f}/planning-doc",
            params={"rel_path": "docs/planning/roadmap.md"},
            headers=headers,
        )
        assert foreign_doc.status_code == 403
        assert foreign_doc.json()["error"] == "WORKSPACE_NOT_ALLOWED"
        assert "Foreign Secret" not in foreign_doc.text


def test_r38_planning_doc_rejects_symlinks(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ws = env.resolved
        planning = ws / "docs" / "planning"
        planning.mkdir(parents=True, exist_ok=True)
        outside_file = ws / "outside_secret.md"
        outside_file.write_text("# Outside secret\n", encoding="utf-8")
        outside_dir = ws / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "leak.md").write_text("# Leaked\n", encoding="utf-8")
        file_link = planning / "linked.md"
        dir_link = planning / "linked_dir"
        try:
            os.symlink(str(outside_file), str(file_link))
            os.symlink(str(outside_dir), str(dir_link), target_is_directory=True)
        except OSError as exc:  # pragma: no cover - Windows without symlink privilege
            pytest.skip(f"symlink creation unavailable: {exc}")

        client = _local_client(env)
        headers = {**_headers(env), "Origin": _origin(env)}
        url = f"/api/sessions/{env.adv_id}/planning-doc"
        res_file = client.get(url, params={"rel_path": "docs/planning/linked.md"}, headers=headers)
        assert res_file.status_code == 403
        assert res_file.json()["error"] == "SYMLINK_REJECTED"
        res_dir = client.get(url, params={"rel_path": "docs/planning/linked_dir/leak.md"}, headers=headers)
        assert res_dir.status_code == 403
        assert res_dir.json()["error"] == "SYMLINK_REJECTED"
        listing = _panel_post(client, headers, "planning_docs", {"advisor_session_id": env.adv_id})
        assert listing.status_code == 200
        assert listing.json()["files"] == []
        assert "Outside secret" not in res_file.text and "Leaked" not in res_dir.text


def test_r38_offline_degradation_and_html_security(monkeypatch) -> None:
    import mcp_bridge.server as bridge

    calls: list[tuple[str, dict]] = []

    def offline_safe(endpoint: str, payload: dict) -> dict:
        calls.append((endpoint, dict(payload)))
        return dict(bridge.OFFLINE_RESPONSE)

    monkeypatch.setattr(bridge, "_safe_call", offline_safe)
    snap = bridge.advisor_app_action("snapshot", {})
    assert snap["ok"] is True
    assert snap["daemon_online"] is False
    assert snap["error"] == "ADVISOR_DAEMON_OFFLINE"
    assert snap["console_url"] == "http://127.0.0.1:28799"
    assert snap["status"] == {} and snap["sessions"] == {} and snap["pending_actions"] == {}
    assert len(calls) == 1
    calls.clear()
    offline_detail = bridge.advisor_app_action("session_detail", {"advisor_session_id": "adv-1"})
    assert offline_detail["ok"] is False
    assert offline_detail["error"] == "ADVISOR_DAEMON_OFFLINE"

    html = bridge.advisor_panel_html()
    assert "http://" in html and html.count("http://") == 1
    assert "https://" not in html
    assert "innerHTML" not in html
    assert "dangerouslySetInnerHTML" not in html
    assert "eval(" not in html
    assert "document.write" not in html
    assert "<iframe" not in html
    assert "textContent" in html
    assert '<div id="offline-banner"' in html
    assert "daemon_online === false" in html
    assert "打开管理台" in html
    assert "http://127.0.0.1:28799" in html
    assert "Bearer " not in html
    assert "local_token" not in html
    for required in (
        'id="session-select"',
        'id="tab-detail"',
        'id="tab-plan"',
        'id="tab-roadmap"',
        'id="session-panel-detail"',
        'id="session-panel-plan"',
        'id="session-panel-roadmap"',
        "详细数据",
        "方案",
        "路线图",
        "管理台",
        "Kill Switch",
        'id="admin-summary-body"',
        'id="admin-whitelist-body"',
        'id="admin-audit-body"',
        'id="admin-perf-body"',
        'id="btn-kill-switch"',
        'id="btn-bridge-refresh"',
        'id="roadmap-dir-select"',
        'id="roadmap-doc-list"',
        'id="confirm-modal"',
        'id="btn-confirm-ok"',
        'id="btn-confirm-cancel"',
        "createRequestGate",
        "validatePanelActionRequest",
    ):
        assert required in html, required
    assert html.index('window.addEventListener("message"') < html.index("initialize();")
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    assert "http://" not in script.replace("http://127.0.0.1:28799", "", 1)
    assert "ANY_RAW_HTML_SINK" not in html
    assert "outerHTML" not in html
    assert "insertAdjacentHTML" not in html
