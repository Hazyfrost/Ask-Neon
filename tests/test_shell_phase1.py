"""Phase-1 shell: config validation, translucency, workspace diff, snapshot."""

from __future__ import annotations

import os
import subprocess
import threading
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from daemon.config import AdvisorConfig, ShellPromptMacroConfig
from daemon.main import AdvisorDaemon
from daemon.window_shell import WindowShellManager
from daemon.workspace_diff import collect_redacted_workdir_diff


def _cfg(**overrides: object) -> AdvisorConfig:
    data: dict[str, object] = {"allowed_workspaces": [os.getcwd()]}
    data.update(overrides)
    return AdvisorConfig(**data)


# ---------------------------------------------------------------- config
def test_macro_defaults_and_valid_entries():
    cfg = _cfg()
    assert cfg.shell_inactive_translucent is True
    assert cfg.shell_prompt_macros == []
    cfg = _cfg(
        shell_prompt_macros=[
            {"id": "review_changes", "label": " Review ", "template": "  Review it  "}
        ]
    )
    macro = cfg.shell_prompt_macros[0]
    assert macro.id == "review_changes"
    assert macro.label == "Review"
    assert macro.template == "  Review it  "
    assert macro.attach_diff is False


def test_macro_slices_truncates_and_rejects_bad_entries():
    many = [
        {"id": f"m{i}", "label": f"L{i}", "template": "t"} for i in range(20)
    ]
    assert len(_cfg(shell_prompt_macros=many).shell_prompt_macros) == 12
    long = _cfg(
        shell_prompt_macros=[{"id": "m", "label": "L", "template": "x" * 2500}]
    )
    assert len(long.shell_prompt_macros[0].template) == 2000
    with pytest.raises(ValidationError):
        _cfg(shell_prompt_macros=[{"id": "m", "label": "L", "template": "t", "extra": 1}])
    with pytest.raises(ValidationError):
        _cfg(shell_prompt_macros=[{"id": "bad id!", "label": "L", "template": "t"}])
    with pytest.raises(ValidationError):
        _cfg(
            shell_prompt_macros=[
                {"id": "dup", "label": "L", "template": "t"},
                {"id": "dup", "label": "L2", "template": "t"},
            ]
        )


# ---------------------------------------------------------- window_shell
def test_enter_full_escape_preserves_dock_mode():
    sh = WindowShellManager()
    sh._dock_mode = "dock_right"
    sh.status = lambda: {"visible": True}
    calls: list[dict] = []
    sh.position_shell = lambda **kw: calls.append(kw)
    sh.set_topmost = lambda *a, **k: None
    sh.enter_full_escape()
    assert len(calls) == 1
    assert calls[0]["dock_mode"] == "dock_right"
    assert calls[0]["anchor"] is None

    sh2 = WindowShellManager()
    sh2._dock_mode = "popover"
    sh2.status = lambda: {"visible": True}
    calls2: list[dict] = []
    sh2.position_shell = lambda **kw: calls2.append(kw)
    sh2.set_topmost = lambda *a, **k: None
    sh2.enter_full_escape()
    assert len(calls2) == 1
    assert calls2[0]["dock_mode"] == "popover"
    assert sh2.get_anchor() == calls2[0]["anchor"]


def test_set_inactive_translucent_forces_and_applies_alpha(monkeypatch):
    sh = WindowShellManager()
    calls: list[int] = []
    monkeypatch.setattr(sh, "set_opacity", lambda a: calls.append(int(a)) or {"ok": True})
    res = sh.set_inactive_translucent(False)
    assert calls == [255]
    assert res == {"ok": True, "inactive_translucent": False, "inactive_opacity": 192}
    calls.clear()
    res = sh.set_inactive_translucent(True, 9999)
    assert res["inactive_translucent"] is True
    assert res["inactive_opacity"] == 255
    res = sh.set_inactive_translucent(True, 100)
    assert res["inactive_opacity"] == 100


# --------------------------------------------------------- workspace_diff
def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )


def _init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def test_workspace_diff_redacts_and_excludes_env(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    (repo / "app.py").write_text(
        "API_KEY = 'supersecretvalue123456'\nx = 2\n", encoding="utf-8"
    )
    (repo / ".env").write_text("SECRET_TOKEN=abcdefghijklmnop\n", encoding="utf-8")
    _git(repo, "add", ".env")
    (repo / "id_rsa").write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nSUPERSECRETPRIVATEKEYDATA\n",
        encoding="utf-8",
    )
    _git(repo, "add", "id_rsa")
    (repo / "cert.pem").write_text("-----BEGIN CERTIFICATE-----\nCERTDATA\n", encoding="utf-8")
    _git(repo, "add", "cert.pem")
    result = collect_redacted_workdir_diff(str(repo))
    assert result["error"] is None
    assert result["has_changes"] is True
    assert "supersecretvalue123456" not in result["diff"]
    assert "SUPERSECRETPRIVATEKEYDATA" not in result["diff"]
    assert "BEGIN CERTIFICATE" not in result["diff"]
    assert all(".env" not in f for f in result["files"])
    assert all("id_rsa" not in f and "cert.pem" not in f for f in result["files"])


def test_workspace_diff_truncates_and_clean_repo(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "big.txt").write_text("a" * 20000 + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    result = collect_redacted_workdir_diff(str(repo), max_bytes=12000)
    assert result["has_changes"] is True
    assert result["truncated"] is True
    assert result["stat"]
    _git(repo, "commit", "-qm", "big")
    clean = collect_redacted_workdir_diff(str(repo))
    assert clean["has_changes"] is False
    assert clean["diff"] == ""


def test_workspace_diff_non_git(tmp_path):
    result = collect_redacted_workdir_diff(str(tmp_path))
    assert result["has_changes"] is False
    assert result["error"]


# -------------------------------------------------------------- snapshot
def test_snapshot_status_lights_and_macros():
    cfg = _cfg(
        shell_prompt_macros=[{"id": "review_changes", "label": "Review", "template": "t"}]
    )
    fake = SimpleNamespace(
        _shell_lock=threading.RLock(),
        _shell_state={"inactive_translucent": False},
        _pending_chat_sync=None,
        config=cfg,
        window_shell=None,
        started=True,
        ws_hub=SimpleNamespace(has_role=lambda role: False),
        tunnel_manager=SimpleNamespace(status=lambda: {"running": False}),
        kill_switch=SimpleNamespace(is_paused=lambda: False),
        get_active_session_id=lambda: "sid",
        _open_actions_for_session=lambda sid: [{"id": "a1"}],
        _shell_bound_chat_url=lambda sid: None,
        _coerce_shell_opacity=lambda value: 192 if value is None else int(value),
    )
    snap = AdvisorDaemon._shell_state_snapshot(fake)
    assert snap["inactive_translucent"] is False
    assert "session_name" in snap
    assert "workspace_name" in snap
    assert snap["shell_prompt_macros"][0]["id"] == "review_changes"
    lights = snap["status_lights"]
    assert lights["daemon"] == "reconnecting"
    assert lights["tunnel"] == "disabled"
    assert lights["approval"] == "pending"
    assert lights["approval_count"] == 1



def test_workspace_diff_preserves_leading_b_in_path(tmp_path):
    repo = _init_repo(tmp_path)
    build = repo / "build"
    build.mkdir()
    (build / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add build app")
    (build / "app.py").write_text("print('v2')\n", encoding="utf-8")

    result = collect_redacted_workdir_diff(str(repo))

    assert result["error"] is None
    assert "build/app.py" in result["files"]
