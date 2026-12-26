"""R45: remote MCP tools, local approval routes, bindings and kill switch tests."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from daemon.desktop_service import DesktopError, DesktopLeadService  # noqa: E402
from daemon.main import create_local_app  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _local_client(env):
    app = create_local_app(env.daemon)
    origin = f"http://127.0.0.1:{env.cfg.local_port}"
    client = TestClient(app, base_url=origin)
    headers = {"Authorization": f"Bearer {env.daemon.local_auth.local_token}", "Origin": origin}
    return client, headers


def _r45_flags(tmp_path: Path, **extra):
    projects = tmp_path / "projects"
    projects.mkdir(exist_ok=True)
    cfg = {
        "r45_desktop_lead_enabled": True,
        "r45_direct_file_read_enabled": True,
        "r45_direct_file_write_enabled": True,
        "r45_project_bootstrap_enabled": True,
        "r45_allowed_project_roots": [str(projects)],
    }
    cfg.update(extra)
    return cfg, projects


def test_remote_read_requires_flags_and_wraps_content(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        svc = RemoteToolService(env.daemon)
        res_disabled = svc.workspace_read_op(
            action="read_range", workspace_path=str(env.resolved), rel_path="hello.txt"
        )
        assert res_disabled["ok"] is False
        assert res_disabled["error_code"] == "R45_DESKTOP_LEAD_DISABLED"

    with daemon_env(tmp_path / "enabled", extra_config=_r45_flags(tmp_path)[0]) as env:
        ws = Path(env.resolved)
        (ws / "alpha.txt").write_text(
            "line1\nKEY=sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456\n", encoding="utf-8"
        )
        (ws / ".env").write_text("SECRET=hidden\n", encoding="utf-8")
        svc = RemoteToolService(env.daemon)
        res = svc.workspace_read_op(
            action="read_range", workspace_path=str(ws), rel_path="alpha.txt"
        )
        assert res["ok"] is True
        assert "<untrusted_data" in res["result"]["content"]
        assert "AbCdEf" not in res["result"]["content"]
        assert res["result"]["sha256"]

        blocked = svc.workspace_read_op(action="read_range", workspace_path=str(ws), rel_path=".env")
        assert blocked["ok"] is False
        assert blocked["error_code"] == "SENSITIVE_FILE"

        outside = tmp_path / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        escaped = svc.workspace_read_op(
            action="read_range", workspace_path=str(ws), rel_path="../outside.txt"
        )
        assert escaped["ok"] is False
        assert escaped["error_code"] == "PATH_ESCAPE"


def test_remote_write_requires_local_approval_and_applies_after_confirm(tmp_path: Path) -> None:
    flags, _projects = _r45_flags(tmp_path)
    with daemon_env(tmp_path / "env", extra_config=flags) as env:
        ws = Path(env.resolved)
        target = ws / "app.py"
        target.write_text("print('hello')\n", encoding="utf-8")
        svc = RemoteToolService(env.daemon)
        client, auth = _local_client(env)

        forged = svc.workspace_edit_op(
            action="apply_patch",
            workspace_path=str(ws),
            rel_path="app.py",
            expected_sha256=_sha(target.read_bytes()),
            replacements=[{"target": "hello", "replacement": "bye"}],
            user_confirmed=True,
        )
        assert forged["ok"] is False
        assert forged["error_code"] == "CONFIRMATION_FORBIDDEN"
        assert target.read_text(encoding="utf-8") == "print('hello')\n"

        preview = svc.workspace_edit_op(
            action="preview_patch",
            workspace_path=str(ws),
            rel_path="app.py",
            replacements=[{"target": "hello", "replacement": "bye"}],
        )
        assert preview["ok"] is True
        assert preview["preview"]["summary"]["files"] == 1

        pending = svc.workspace_edit_op(
            action="apply_patch",
            workspace_path=str(ws),
            rel_path="app.py",
            expected_sha256=_sha(target.read_bytes()),
            replacements=[{"target": "hello", "replacement": "bye"}],
            advisor_session_id=env.adv_id,
        )
        assert pending["ok"] is True
        assert pending["status"] == "PENDING_LOCAL_APPROVAL"
        assert pending["op_tier"] == "T1"
        approval_id = pending["approval_id"]
        assert target.read_text(encoding="utf-8") == "print('hello')\n"

        status = svc.workspace_edit_op(action="approval_status", approval_id=approval_id)
        assert status["ok"] is True
        assert status["approval"]["status"] == "PENDING_LOCAL_APPROVAL"

        listed = client.get("/api/desktop/approvals", params={"status": "PENDING_LOCAL_APPROVAL"}, headers=auth)
        assert listed.status_code == 200, listed.text
        assert any(a["approval_id"] == approval_id for a in listed.json()["approvals"])

        no_confirm = client.post(
            f"/api/desktop/approvals/{approval_id}/decide",
            json={"decision": "approve", "user_confirmed": False},
            headers=auth,
        )
        assert no_confirm.status_code == 403, no_confirm.text
        assert no_confirm.json()["error"] == "LOCAL_CONFIRM_REQUIRED"
        assert target.read_text(encoding="utf-8") == "print('hello')\n"

        ok = client.post(
            f"/api/desktop/approvals/{approval_id}/decide",
            json={"decision": "approve", "user_confirmed": True},
            headers=auth,
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["ok"] is True
        assert body["status"] == "COMPLETED"
        assert target.read_text(encoding="utf-8") == "print('bye')\n"
        assert body["approval"]["status"] == "COMPLETED"

        again = client.post(
            f"/api/desktop/approvals/{approval_id}/decide",
            json={"decision": "approve", "user_confirmed": True},
            headers=auth,
        )
        assert again.status_code == 409, again.text

        ops = env.daemon.db._conn.execute("SELECT * FROM workspace_file_ops").fetchall()
        assert any(str(row["op_kind"]) == "workspace_edit" and row["status"] == "COMPLETED" for row in ops)


def test_reject_approval_leaves_file_unchanged(tmp_path: Path) -> None:
    flags, _ = _r45_flags(tmp_path)
    with daemon_env(tmp_path / "env", extra_config=flags) as env:
        ws = Path(env.resolved)
        target = ws / "x.txt"
        target.write_text("a\n", encoding="utf-8")
        svc = RemoteToolService(env.daemon)
        pending = svc.workspace_edit_op(
            action="apply_patch",
            workspace_path=str(ws),
            changes=[{
                "rel_path": "x.txt",
                "operation": "replace",
                "expected_sha256": _sha(target.read_bytes()),
                "replacements": [{"target": "a", "replacement": "b"}],
            }],
        )
        assert pending["status"] == "PENDING_LOCAL_APPROVAL"
        client, auth = _local_client(env)
        rej = client.post(
            f"/api/desktop/approvals/{pending['approval_id']}/decide",
            json={"decision": "reject", "user_confirmed": True, "note": "no"},
            headers=auth,
        )
        assert rej.status_code == 200, rej.text
        assert rej.json()["status"] == "REJECTED"
        assert target.read_text(encoding="utf-8") == "a\n"


def test_active_writer_conflicts_takeover_release_and_kill_switch(tmp_path: Path) -> None:
    flags, _ = _r45_flags(tmp_path)
    with daemon_env(tmp_path / "env", extra_config=flags) as env:
        ws = Path(env.resolved)
        target = ws / "k.txt"
        target.write_text("v1\n", encoding="utf-8")
        client, auth = _local_client(env)
        svc = DesktopLeadService(env.daemon)

        # Bind with Antigravity as active writer.
        created = client.post(
            "/api/desktop/bindings",
            json={
                "action": "bind",
                "advisor_session_id": env.adv_id,
                "ag_session_id": env.ag_id,
                "workspace_path": str(ws),
                "active_writer": "antigravity",
            },
            headers=auth,
        )
        assert created.status_code == 200, created.text
        binding_id = created.json()["binding"]["binding_id"]

        busy = client.post(
            "/api/mcp/workspace_edit_op",
            json={
                "action": "apply_patch",
                "workspace_path": str(ws),
                "rel_path": "k.txt",
                "expected_sha256": _sha(target.read_bytes()),
                "replacements": [{"target": "v1", "replacement": "v2"}],
            },
            headers=auth,
        )
        assert busy.status_code == 200, busy.text
        assert busy.json()["ok"] is False
        assert busy.json()["error_code"] == "WORKSPACE_BUSY_BY_ANTIGRAVITY"

        no_confirm = client.post(
            f"/api/desktop/bindings/{binding_id}/takeover",
            json={"user_confirmed": False},
            headers=auth,
        )
        assert no_confirm.status_code == 403
        takeover = client.post(
            f"/api/desktop/bindings/{binding_id}/takeover",
            json={"user_confirmed": True, "note": "manual"},
            headers=auth,
        )
        assert takeover.status_code == 200, takeover.text
        assert takeover.json()["binding"]["active_writer"] == "local_user"

        taken = client.post(
            "/api/mcp/workspace_edit_op",
            json={
                "action": "apply_patch",
                "workspace_path": str(ws),
                "rel_path": "k.txt",
                "expected_sha256": _sha(target.read_bytes()),
                "replacements": [{"target": "v1", "replacement": "v2"}],
            },
            headers=auth,
        )
        assert taken.json()["ok"] is False
        assert taken.json()["error_code"] == "USER_TAKEN_OVER"

        released = client.post(
            f"/api/desktop/bindings/{binding_id}/release",
            json={"user_confirmed": True},
            headers=auth,
        )
        assert released.status_code == 200, released.text
        assert released.json()["binding"]["active_writer"] == "none"

        pending = client.post(
            "/api/mcp/workspace_edit_op",
            json={
                "action": "apply_patch",
                "workspace_path": str(ws),
                "rel_path": "k.txt",
                "expected_sha256": _sha(target.read_bytes()),
                "replacements": [{"target": "v1", "replacement": "v2"}],
            },
            headers=auth,
        ).json()
        assert pending["status"] == "PENDING_LOCAL_APPROVAL"

        env.daemon.kill_switch.set_paused(True)
        blocked_write = client.post(
            "/api/mcp/workspace_edit_op",
            json={
                "action": "apply_patch",
                "workspace_path": str(ws),
                "rel_path": "k.txt",
                "expected_sha256": _sha(target.read_bytes()),
                "replacements": [{"target": "v1", "replacement": "v2"}],
            },
            headers=auth,
        ).json()
        assert blocked_write["ok"] is False
        assert blocked_write["error_code"] == "WRITE_PAUSED"
        blocked_decide = client.post(
            f"/api/desktop/approvals/{pending['approval_id']}/decide",
            json={"decision": "approve", "user_confirmed": True},
            headers=auth,
        )
        assert blocked_decide.status_code == 423, blocked_decide.text
        env.daemon.kill_switch.set_paused(False)
        assert target.read_text(encoding="utf-8") == "v1\n"

        with __import__("pytest").raises(DesktopError) as exc:
            svc.request_write(
                workspace_path=str(ws),
                changes=[{"rel_path": "k.txt", "operation": "create", "content": "x"}],
                op_tier="T3",
            )
        assert exc.value.code == "TIER_FORBIDDEN"


def test_project_session_op_bootstrap_approval_bind_switch_archive(tmp_path: Path) -> None:
    flags, projects = _r45_flags(tmp_path)
    with daemon_env(tmp_path / "env", extra_config=flags) as env:
        svc = RemoteToolService(env.daemon)
        forged = svc.project_session_op(
            action="bootstrap_project",
            project_name="demo",
            parent_path=str(projects),
            init_git=False,
            user_confirmed=True,
        )
        assert forged["ok"] is False
        assert forged["error_code"] == "CONFIRMATION_FORBIDDEN"

        outside = tmp_path / "outside"
        outside.mkdir()
        bad = svc.project_session_op(
            action="bootstrap_project", project_name="demo", parent_path=str(outside), init_git=False
        )
        assert bad["ok"] is False
        assert bad["error_code"] == "PROJECT_ROOT_NOT_ALLOWED"

        requested = svc.project_session_op(
            action="bootstrap_project",
            project_name="demo",
            parent_path=str(projects),
            init_git=False,
            advisor_session_id=env.adv_id,
            ag_session_id=env.ag_id,
        )
        assert requested["ok"] is True
        assert requested["status"] == "PENDING_LOCAL_APPROVAL"
        approval_id = requested["approval_id"]
        target = projects / "demo"
        assert not target.exists()

        client, auth = _local_client(env)
        decided = client.post(
            f"/api/desktop/approvals/{approval_id}/decide",
            json={"decision": "approve", "user_confirmed": True},
            headers=auth,
        )
        assert decided.status_code == 200, decided.text
        body = decided.json()
        assert body["status"] == "COMPLETED"
        assert target.is_dir()
        assert any(Path(p).name == "demo" for p in env.daemon.config.allowed_workspaces)
        binding_id = body["result"]["binding"]["binding_id"]

        listed = svc.project_session_op(action="list")
        assert listed["ok"] is True
        assert listed["count"] >= 1

        switched = svc.project_session_op(
            action="switch", binding_id=binding_id, workspace_path=str(env.resolved)
        )
        assert switched["ok"] is True
        assert switched["binding"]["workspace_path"] == "<workspace>"
        stored = svc._desktop_service().store.get_binding(binding_id)
        assert stored is not None and stored["workspace_path"] == str(env.resolved)

        archived = svc.project_session_op(action="archive", binding_id=binding_id)
        assert archived["ok"] is True
        assert archived["binding"]["binding_state"] == "archived"

        # After bootstrap added the project to the whitelist, read op works on it.
        (target / "note.txt").write_text("ok\n", encoding="utf-8")
        read_back = svc.workspace_read_op(action="read_range", workspace_path=str(target), rel_path="note.txt")
        assert read_back["ok"] is True


def test_harness_status_route_reports_flags_and_usage(tmp_path: Path) -> None:
    flags, _ = _r45_flags(tmp_path)
    extra = {**flags, "r46_turbo_enabled": True}
    with daemon_env(tmp_path / "env", extra_config=extra) as env:
        client, auth = _local_client(env)
        res = client.get("/api/harness/status", headers=auth)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["r46"]["boss_strict_mode"] is True
        assert body["r45"]["desktop_lead_enabled"] is True
        assert "boss_state_path" in body

        no_confirm = client.post("/api/harness/turbo/grant", json={"scope": "task"}, headers=auth)
        assert no_confirm.status_code == 403
        granted = client.post(
            "/api/harness/turbo/grant",
            json={"user_confirmed": True, "scope": "task", "max_ttl_min": 5},
            headers=auth,
        )
        assert granted.status_code == 200, granted.text
        grant_id = granted.json()["grant"]["grant_id"]
        revoked = client.post(f"/api/harness/turbo/{grant_id}/revoke", headers=auth)
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["grant"]["revoked_at"]
