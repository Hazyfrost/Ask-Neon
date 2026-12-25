"""R45: project bootstrap and session-workspace binding tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from daemon.config import AdvisorConfig
from daemon.db import Database
from daemon.desktop_store import DesktopStore
from daemon.project_bootstrap import ProjectBootstrapError, ProjectBootstrapService


class _KillSwitch:
    def __init__(self) -> None:
        self.paused = False

    def is_paused(self) -> bool:
        return self.paused


def _env(tmp_path: Path, **overrides):
    ws = tmp_path / "ws"
    ws.mkdir()
    projects = tmp_path / "projects"
    projects.mkdir()
    db_path = tmp_path / "advisor.sqlite3"
    config_data = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(db_path),
        "r45_desktop_lead_enabled": True,
        "r45_direct_file_read_enabled": True,
        "r45_direct_file_write_enabled": True,
        "r45_project_bootstrap_enabled": True,
        "r45_allowed_project_roots": [str(projects)],
    }
    config_data.update(overrides)
    cfg = AdvisorConfig.model_validate(config_data)
    db = Database(db_path)
    ks = _KillSwitch()
    svc = ProjectBootstrapService(config=cfg, db=db, store=DesktopStore(db), kill_switch=ks)
    return cfg, db, ks, svc, projects, ws


def test_bootstrap_requires_flags_and_validates_inputs(tmp_path: Path) -> None:
    cfg, db, _ks, svc, projects, _ws = _env(tmp_path)
    try:
        res = svc.request_bootstrap(project_name="demo-app", parent_path=str(projects), init_git=False)
        assert res["ok"] is True
        assert res["status"] == "PENDING_LOCAL_APPROVAL"
        assert res["approval"]["op_tier"] == "T2"
        assert res["approval"]["op_type"] == "project_bootstrap"
        assert not (projects / "demo-app").exists()

        for bad_name in ["../evil", "a/b", ".hidden", "CON", "bad name"]:
            with pytest.raises(ProjectBootstrapError) as exc:
                svc.request_bootstrap(project_name=bad_name, parent_path=str(projects), init_git=False)
            assert exc.value.code == "INVALID_PROJECT_NAME"

        outside = tmp_path / "outside"
        outside.mkdir()
        with pytest.raises(ProjectBootstrapError) as exc2:
            svc.request_bootstrap(project_name="demo", parent_path=str(outside), init_git=False)
        assert exc2.value.code == "PROJECT_ROOT_NOT_ALLOWED"

        with pytest.raises(ProjectBootstrapError) as exc3:
            svc.request_bootstrap(project_name="demo", parent_path="relative/path", init_git=False)
        assert exc3.value.code == "INVALID_PARENT_PATH"

        cfg_off = cfg.model_copy(update={"r45_project_bootstrap_enabled": False})
        svc_off = ProjectBootstrapService(config=cfg_off, db=db, store=DesktopStore(db))
        with pytest.raises(ProjectBootstrapError) as exc4:
            svc_off.request_bootstrap(project_name="demo", parent_path=str(projects), init_git=False)
        assert exc4.value.code == "R45_PROJECT_BOOTSTRAP_DISABLED"
    finally:
        db.close()


def test_execute_bootstrap_creates_project_whitelists_and_binds(tmp_path: Path) -> None:
    cfg, db, _ks, svc, projects, _ws = _env(tmp_path)
    calls: list[tuple[str, str]] = []
    svc.memory_service_factory = lambda root, ws_id: calls.append((root, ws_id))
    try:
        res = svc.request_bootstrap(
            project_name="newproj",
            parent_path=str(projects),
            init_git=False,
            advisor_session_id="adv_1",
            ag_session_id="ag_1",
        )
        approval = svc.store.get_approval(res["approval_id"])
        assert approval and approval["status"] == "PENDING_LOCAL_APPROVAL"
        out = svc.execute_bootstrap(approval)
        assert out["ok"] is True
        target = projects / "newproj"
        assert target.is_dir()
        assert any(Path(p).name == "newproj" for p in cfg.allowed_workspaces)
        assert calls and calls[0][0] == str(target)
        binding = svc.store.get_binding(out["binding"]["binding_id"])
        assert binding["workspace_path"] == str(target)
        assert binding["advisor_session_id"] == "adv_1"
        assert binding["active_writer"] == "none"

        with pytest.raises(ProjectBootstrapError) as exc:
            svc.request_bootstrap(project_name="newproj", parent_path=str(projects), init_git=False)
        assert exc.value.code == "PROJECT_ALREADY_EXISTS"
    finally:
        db.close()


def test_bind_switch_archive_and_kill_switch(tmp_path: Path) -> None:
    cfg, db, ks, svc, projects, ws = _env(tmp_path)
    try:
        first = svc.bind_session(advisor_session_id="adv_1", workspace_path=str(ws), active_writer="none")
        bid = first["binding"]["binding_id"]
        second_ws = ws / "sub"
        second_ws.mkdir()
        switched = svc.switch_binding(bid, str(second_ws))
        assert switched["binding"]["workspace_path"] == str(second_ws)
        assert switched["binding"]["workspace_id"] == cfg.workspace_id_for(second_ws)

        rebound = svc.bind_session(advisor_session_id="adv_1", workspace_path=str(ws), active_writer="gemini")
        assert svc.store.get_binding(bid)["binding_state"] == "archived"
        assert rebound["binding"]["active_writer"] == "gemini"
        archived = svc.archive_binding(rebound["binding"]["binding_id"])
        assert archived["binding"]["binding_state"] == "archived"
        with pytest.raises(ProjectBootstrapError) as exc:
            svc.archive_binding("bind_missing")
        assert exc.value.code == "BINDING_NOT_FOUND"

        ks.paused = True
        with pytest.raises(ProjectBootstrapError) as exc2:
            svc.request_bootstrap(project_name="pausedproj", parent_path=str(projects), init_git=False)
        assert exc2.value.code == "WRITE_PAUSED"
    finally:
        db.close()
