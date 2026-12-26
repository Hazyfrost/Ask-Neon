"""R45 Phase 1-3 hardening tests: T2 limits, idempotency, T1 grant TTL/cap, locks, mutex, handshake."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from daemon.command_router import CommandRouter, CommandRouterError  # noqa: E402
from daemon.desktop_service import DesktopError, DesktopLeadService  # noqa: E402
from daemon.desktop_store import DesktopStore  # noqa: E402
from daemon.file_ops import FileOpError, WorkspaceFileOps  # noqa: E402
from daemon.loop_executor import WorkspaceWriteLock  # noqa: E402
from daemon.main import create_local_app  # noqa: E402
from daemon.project_bootstrap import ProjectBootstrapService  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402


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


def test_t2_edit_over_120_lines_creates_t2_approval_and_applies(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    cfg, _ = _r45_flags(tmp_path, r45_t1_max_lines=10, r45_t2_max_lines=300)
    with daemon_env(tmp_path / "env", extra_config=cfg) as env:
        ws = Path(env.resolved)
        big_text = "\n".join(f"line {i}" for i in range(1, 31)) + "\n"
        svc = RemoteToolService(env.daemon)
        res = svc.workspace_edit_op(
            action="create_file",
            workspace_path=str(ws),
            rel_path="big.txt",
            content=big_text,
            client_op_id="op-t2-001",
            summary="create 30-line T2 file",
        )
        assert res["ok"] is True
        assert res["status"] == "PENDING_LOCAL_APPROVAL"
        assert res["op_tier"] == "T2"
        aid = res["approval_id"]

        # Duplicate client_op_id must return the same approval without creating a second one.
        dup = svc.workspace_edit_op(
            action="create_file",
            workspace_path=str(ws),
            rel_path="big.txt",
            content=big_text,
            client_op_id="op-t2-001",
            summary="retry create 30-line T2 file",
        )
        assert dup["ok"] is True
        assert dup["approval_id"] == aid
        assert dup.get("deduplicated") is True

        client, headers = _local_client(env)
        decided = client.post(
            f"/api/desktop/approvals/{aid}/decide",
            headers=headers,
            json={"decision": "approve", "user_confirmed": True},
        )
        assert decided.status_code == 200
        assert (ws / "big.txt").read_text(encoding="utf-8") == big_text


def test_t1_session_grant_cap_revoke_and_confirm_guard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    cfg, _ = _r45_flags(tmp_path, r45_t1_allow_session_grant=False, r45_t1_max_consecutive_auto=2)
    with daemon_env(tmp_path / "env", extra_config=cfg) as env:
        ws = Path(env.resolved)
        client, headers = _local_client(env)
        bind = client.post(
            "/api/desktop/bindings",
            headers=headers,
            json={"action": "bind", "workspace_path": str(ws), "advisor_session_id": "adv_t1"},
        )
        assert bind.status_code == 200
        bid = bind.json()["binding"]["binding_id"]

        # Grant without user_confirmed must fail 403.
        denied = client.post(f"/api/desktop/bindings/{bid}/t1-grant", headers=headers, json={})
        assert denied.status_code == 403

        granted = client.post(
            f"/api/desktop/bindings/{bid}/t1-grant",
            headers=headers,
            json={"user_confirmed": True, "max_auto": 2, "ttl_s": 600},
        )
        assert granted.status_code == 200

        svc = RemoteToolService(env.daemon)
        r1 = svc.workspace_edit_op(
            action="create_file",
            workspace_path=str(ws),
            rel_path="a.txt",
            content="one\n",
            advisor_session_id="adv_t1",
        )
        assert r1["ok"] is True and r1["status"] == "COMPLETED"
        r2 = svc.workspace_edit_op(
            action="create_file",
            workspace_path=str(ws),
            rel_path="b.txt",
            content="two\n",
            advisor_session_id="adv_t1",
        )
        assert r2["ok"] is True and r2["status"] == "COMPLETED"
        # 3rd consecutive T1 exceeds cap=2 and must fall back to PENDING_LOCAL_APPROVAL.
        r3 = svc.workspace_edit_op(
            action="create_file",
            workspace_path=str(ws),
            rel_path="c.txt",
            content="three\n",
            advisor_session_id="adv_t1",
        )
        assert r3["ok"] is True and r3["status"] == "PENDING_LOCAL_APPROVAL"

        revoked = client.post(
            f"/api/desktop/bindings/{bid}/t1-grant",
            headers=headers,
            json={"action": "revoke"},
        )
        assert revoked.status_code == 200


def test_workspace_write_lock_blocks_concurrent_desktop_write(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    cfg, _ = _r45_flags(tmp_path, r45_t1_allow_session_grant=True, r45_t1_max_consecutive_auto=3)
    with daemon_env(tmp_path / "env", extra_config=cfg) as env:
        ws = Path(env.resolved)
        svc = DesktopLeadService(env.daemon)
        with mock.patch.object(WorkspaceWriteLock, "acquire", side_effect=TimeoutError("busy")):
            with pytest.raises(DesktopError) as exc_info:
                svc.request_write(
                    workspace_path=str(ws),
                    changes=[{"rel_path": "locked.txt", "operation": "create", "content": "x\n"}],
                )
        assert exc_info.value.code == "WORKSPACE_WRITE_LOCKED"
        assert exc_info.value.status_code == 409


def test_command_router_respects_desktop_active_writer_mutex(tmp_path: Path) -> None:
    cfg, _ = _r45_flags(tmp_path)
    with daemon_env(tmp_path / "env", extra_config=cfg) as env:
        ws = str(env.resolved)
        store = DesktopStore(env.daemon.db)
        binding = store.create_binding(
            advisor_session_id="adv_mux",
            ag_session_id="ag_mux",
            workspace_id=env.workspace_id,
            workspace_path=ws,
            project_root=ws,
            active_writer="local_user",
            created_by="local_user",
        )
        router = CommandRouter(env.daemon.db, env.cfg, kill_switch=env.daemon.kill_switch)
        with pytest.raises(CommandRouterError) as exc_user:
            router._desktop_writer_acquire(ws, "adv_mux")
        assert exc_user.value.code == "USER_TAKEN_OVER"
        assert exc_user.value.status_code == 423

        store.update_binding(binding["binding_id"], active_writer="gemini")
        with pytest.raises(CommandRouterError) as exc_gem:
            router._desktop_writer_acquire(ws, "adv_mux")
        assert exc_gem.value.code == "WORKSPACE_BUSY_BY_GEMINI"
        assert exc_gem.value.status_code == 409

        store.update_binding(binding["binding_id"], active_writer="none")
        assert router._desktop_writer_acquire(ws, "adv_mux") is True
        assert store.get_binding(binding["binding_id"])["active_writer"] == "antigravity"
        router._desktop_writer_release(ws, "adv_mux")
        assert store.get_binding(binding["binding_id"])["active_writer"] == "none"


def test_bootstrap_runtime_subdir_tier2_handshake_and_tier1_launcher(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    cfg, projects = _r45_flags(tmp_path, r45_project_runtime_subdir=".r45_runtime")
    with daemon_env(tmp_path / "env", extra_config=cfg) as env:
        launched_paths: list[str] = []
        bs = ProjectBootstrapService(
            env.daemon,
            gui_launcher=lambda path: (launched_paths.append(path) or True),
        )
        req = bs.request_bootstrap(
            project_name="demo-tier2",
            parent_path=str(projects),
            init_git=False,
            advisor_session_id="adv_boot2",
            open_antigravity=True,
        )
        approval = bs.store.get_approval(req["approval_id"])
        assert approval is not None
        res = bs.execute_bootstrap(approval)
        assert res["ok"] is True
        assert (projects / "demo-tier2" / ".r45_runtime").is_dir()
        assert res["ag_launch"]["mode"] == "tier2_window_handshake"
        assert res["ag_launch"]["launched"] is True
        assert launched_paths == [str(projects / "demo-tier2")]
        bid = res["binding"]["binding_id"]
        assert res["binding"]["binding_state"] == "pending_handshake"

        client, headers = _local_client(env)
        hs = client.post(
            f"/api/desktop/bindings/{bid}/handshake",
            headers=headers,
            json={"ag_session_id": "ag_new_conv_99", "workspace_path": str(projects / "demo-tier2")},
        )
        assert hs.status_code == 200
        assert hs.json()["binding"]["ag_session_id"] == "ag_new_conv_99"
        assert hs.json()["binding"]["binding_state"] == "active"

        # Tier 1 session_launcher returns ag_session_id directly.
        bs_t1 = ProjectBootstrapService(
            env.daemon,
            session_launcher=lambda path, name, desc: {"ag_session_id": f"ag_auto_{name}"},
        )
        req1 = bs_t1.request_bootstrap(
            project_name="demo-tier1",
            parent_path=str(projects),
            init_git=False,
            advisor_session_id="adv_boot1",
            runtime_subdir="runtime/files",
        )
        res1 = bs_t1.execute_bootstrap(bs_t1.store.get_approval(req1["approval_id"]))
        assert (projects / "demo-tier1" / "runtime" / "files").is_dir()
        assert res1["ag_launch"]["mode"] == "tier1_session_api"
        assert res1["binding"]["ag_session_id"] == "ag_auto_demo-tier1"
        assert res1["binding"]["binding_state"] == "active"


def test_atomic_write_windows_lock_retry_and_exhaustion(tmp_path: Path) -> None:
    target = tmp_path / "locked.txt"
    calls = {"n": 0}
    real_replace = os.replace

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("AV scanning lock")
        return real_replace(src, dst)

    with mock.patch("daemon.file_ops.os.replace", side_effect=flaky_replace):
        WorkspaceFileOps._atomic_write(target, b"ok-after-retry")
    assert target.read_bytes() == b"ok-after-retry"
    assert calls["n"] == 3

    with mock.patch("daemon.file_ops.os.replace", side_effect=PermissionError("stuck lock")):
        with pytest.raises(FileOpError) as exc_info:
            WorkspaceFileOps._atomic_write(target, b"never")
    assert exc_info.value.code == "WINDOWS_FILE_LOCKED"
    assert exc_info.value.status_code == 423
