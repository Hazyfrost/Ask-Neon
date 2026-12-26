"""Secret files, protected files and project boundaries for model-driven access."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(PROJECT_ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from daemon.config import WorkspaceNotAllowedError  # noqa: E402
from daemon.desktop_service import DesktopLeadService  # noqa: E402
from daemon.file_ops import FileOpError, validate_safe_path  # noqa: E402
from daemon.path_policy import enclosing_project, is_forbidden_write, is_secret_path  # noqa: E402
from daemon.redactor import redact_secrets  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from daemon.snapshot_manager import SensitivePathError  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402

R45 = {
    "r45_desktop_lead_enabled": True,
    "r45_direct_file_read_enabled": True,
    "r45_direct_file_write_enabled": True,
}


@pytest.mark.parametrize(
    "path",
    [
        ".env", "app/.env.local", "prod.env", ".git/config", "a/.SSH/known_hosts", "certs/server.PEM",
        "id_ed25519.pub", ".npmrc", "gcp-credentials.json", "client_secret.json",
        # Names Windows opens as .git/config and .env.
        ".git./config", ".git /config", ".env::$DATA", ".env.",
    ],
)
def test_secret_paths(path: str) -> None:
    assert is_secret_path(path)


@pytest.mark.parametrize(
    "path", ["src/app.py", "tests/test_secrets.py", "docs/tokens.md", ".github/workflows/ci.yml", "environment.ts"]
)
def test_ordinary_paths(path: str) -> None:
    assert not is_secret_path(path)


def test_forbidden_writes() -> None:
    for path in ("hooks/x.py", "HOOKS/x.py", "hooks./x.py", "config.json", "daemon/redactor.py", "daemon/migrations/1.sql"):
        assert is_forbidden_write(path), path
    for path in ("src/hooks/useThing.ts", "daemon/redactor_notes.py", "myconfig.json"):
        assert not is_forbidden_write(path), path


def test_write_ban_survives_a_deeper_workspace_root(tmp_path: Path) -> None:
    (tmp_path / "proj" / "hooks").mkdir(parents=True)
    allowed = [str(tmp_path)]
    with pytest.raises(FileOpError) as refused:
        validate_safe_path(tmp_path / "proj" / "hooks", "run.py", for_write=True, allowed_roots=allowed)
    assert refused.value.code == "WRITE_FORBIDDEN"
    validate_safe_path(tmp_path / "proj", "src/hooks/run.py", for_write=True, allowed_roots=allowed)
    with pytest.raises(FileOpError):
        validate_safe_path(tmp_path / "proj", "src/a.py.", for_write=True)


def test_enclosing_project(tmp_path: Path) -> None:
    (tmp_path / "proj" / ".git").mkdir(parents=True)
    (tmp_path / "proj" / "pkg").mkdir()
    (tmp_path / "loose" / "sub").mkdir(parents=True)
    allowed = [str(tmp_path)]
    assert enclosing_project(tmp_path / "proj" / "pkg", allowed) == tmp_path / "proj"
    assert enclosing_project(tmp_path / "proj", allowed) is None
    assert enclosing_project(tmp_path / "loose" / "sub", allowed) is None
    # Listing a package explicitly makes it a workspace of its own.
    assert enclosing_project(tmp_path / "proj" / "pkg", [*allowed, str(tmp_path / "proj" / "pkg")]) is None


def test_subdirectories_do_not_escape_the_project_rules(tmp_path: Path) -> None:
    with daemon_env(tmp_path / "env", extra_config=R45) as env:
        ws = Path(env.resolved)
        if not (ws / ".git").exists():
            subprocess.run(["git", "init", "-q", str(ws)], check=True)
        (ws / "pkg").mkdir()
        svc = RemoteToolService(env.daemon)
        with pytest.raises(WorkspaceNotAllowedError):
            env.daemon.config.ensure_allowed_workspace(ws / ".git")
        inside_git = svc.workspace_edit_op(
            action="create_file", workspace_path=str(ws / ".git"), rel_path="hooks/pre-commit", content="x"
        )
        assert inside_git["error_code"] == "WORKSPACE_NOT_ALLOWED"
        package = svc.workspace_edit_op(
            action="create_file", workspace_path=str(ws / "pkg"), rel_path="a.py", content="x"
        )
        assert package["error_code"] == "WORKSPACE_NOT_PROJECT_ROOT"


def test_remote_calls_cannot_end_a_takeover(tmp_path: Path) -> None:
    with daemon_env(tmp_path / "env", extra_config=R45) as env:
        ws = str(env.resolved)
        desktop = DesktopLeadService(env.daemon)
        binding_id = desktop.bind_session(advisor_session_id=env.adv_id, workspace_path=ws)["binding"]["binding_id"]
        desktop.takeover_binding(binding_id, user_confirmed=True)
        svc = RemoteToolService(env.daemon)
        for call in (
            {"action": "bind", "workspace_path": ws, "advisor_session_id": env.adv_id},
            {"action": "bind", "workspace_path": ws, "advisor_session_id": "someone-else"},
            {"action": "switch", "workspace_path": ws, "binding_id": binding_id},
            {"action": "archive", "binding_id": binding_id},
        ):
            res = svc.project_session_op(**call)
            assert res["ok"] is False and res["error_code"] == "USER_TAKEN_OVER", (call, res)
        assert desktop.store.get_binding(binding_id)["active_writer"] == "local_user"
        desktop.release_binding(binding_id, user_confirmed=True)
        assert svc.project_session_op(action="bind", workspace_path=ws, advisor_session_id=env.adv_id)["ok"]


def test_remote_file_read_refuses_secrets(tmp_path: Path) -> None:
    with daemon_env(tmp_path / "env") as env:
        ws = Path(env.resolved)
        (ws / ".env").write_text("DB=hunter2\n", encoding="utf-8")
        (ws / "notes.txt").symlink_to(ws / ".env")
        for name in (".env", "notes.txt"):
            with pytest.raises(SensitivePathError):
                env.daemon.snapshot_manager.read_workspace_file(ws, name)


# Assembled at run time so that secret scanners do not flag this file.
_LONG = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
_KEY = "PRIVATE " + "KEY"
SECRETS = {
    "stripe": ("sk_" + "live_" + _LONG, _LONG),
    "slack": ("xox" + "b-1234567890-" + _LONG, _LONG),
    "gitlab": ("glpat" + "-" + _LONG, _LONG),
    "npm": ("npm" + "_" + _LONG, _LONG),
    "huggingface": ("hf" + "_" + _LONG, _LONG),
    "google_oauth": ("GOCSPX" + "-" + _LONG, _LONG),
    "url_password": ("postgres://app:hunter2pw@db.local/x", "hunter2pw"),
    "basic_auth": ("Authorization: Basic dXNlcjpodW50ZXIy", "dXNlcjpodW50ZXIy"),
    "azure": ("DefaultEndpointsProtocol=https;AccountKey=" + _LONG + "==;", _LONG),
    "yaml_unquoted": ("db:\n  password: hunter2abc\n", "hunter2abc"),
    "ini_lowercase": ("aws_secret_access_key = " + _LONG, _LONG),
    "diff_yaml": ("+  api_key: " + _LONG, _LONG),
    "json_prefixed_key": ('{"dbPassword": "hunter2"}', "hunter2"),
    "json_private_key": (f'"k": "-----BEGIN {_KEY}-----\\nMIIabc123\\n-----END {_KEY}-----\\n"', "MIIabc123"),
    "cut_off_private_key": (f"-----BEGIN RSA {_KEY}-----\n{_LONG}\n{_LONG}\n", _LONG),
}


@pytest.mark.parametrize("name", SECRETS)
def test_redacts(name: str) -> None:
    text, secret = SECRETS[name]
    assert secret not in redact_secrets(text)


@pytest.mark.parametrize(
    "code",
    [
        "token = get_token(1)\n",
        "password: str\n",
        "secret = settings.secret_v2\n",
        "max_tokens: 4096\n",
        'url = "https://example.com:8080/a@b"\n',
        "for token in tokens2:\n",
    ],
)
def test_leaves_code_alone(code: str) -> None:
    assert redact_secrets(code) == code
