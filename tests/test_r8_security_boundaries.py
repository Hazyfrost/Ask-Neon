from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import daemon.attachments as attachments_module
from daemon.attachments import (
    AttachmentError,
    MAX_INLINE_UPLOAD_BYTES,
    MAX_PENDING_UPLOADS,
    append_upload_chunk,
    validate_attachment_meta,
)
from daemon.config import AdvisorConfig, WorkspaceNotAllowedError
from daemon.snapshot_manager import (
    InvalidPathError,
    SnapshotManager,
    SymlinkEscapeError,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "core.autocrlf", "false")
    return repo


def _config(tmp_path: Path, allowed: list[Path]) -> AdvisorConfig:
    return AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(path) for path in allowed],
            "db_path": str(tmp_path / "advisor.sqlite3"),
        }
    )


def test_workspace_whitelist_blocks_traversal_prefix_and_dir_symlink_escape(
    tmp_path: Path,
):
    repo = _init_repo(tmp_path, "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    sibling = tmp_path / "repo_other"
    sibling.mkdir()
    subdir = repo / "src"
    subdir.mkdir()
    config = _config(tmp_path, [repo])

    assert config.ensure_allowed_workspace(subdir) == Path(os.path.realpath(str(subdir)))
    for blocked in (
        outside,
        repo / ".." / "outside",
        repo / ".." / "repo_other",
        sibling,
        repo / "missing",
    ):
        with pytest.raises(WorkspaceNotAllowedError):
            config.ensure_allowed_workspace(blocked)

    outside_secret = outside / "secret.txt"
    outside_secret.write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")
    manager = SnapshotManager(config)
    with pytest.raises(InvalidPathError):
        manager.read_workspace_file(repo, "../outside/secret.txt")

    dir_link = repo / "escape_dir"
    try:
        os.symlink(str(outside), str(dir_link), target_is_directory=True)
    except (OSError, NotImplementedError):
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dir_link), str(outside)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0:
            pytest.skip(f"directory symlink/junction unavailable: {proc.stderr.strip()}")
    try:
        with pytest.raises(WorkspaceNotAllowedError):
            config.ensure_allowed_workspace(dir_link)
        with pytest.raises(SymlinkEscapeError):
            manager.read_workspace_file(repo, "escape_dir/secret.txt")
    finally:
        try:
            os.rmdir(dir_link)
        except OSError:
            try:
                dir_link.unlink()
            except OSError:
                pass

    if os.name == "nt":
        junction = repo / "escape_junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode == 0 and junction.exists():
            try:
                with pytest.raises(WorkspaceNotAllowedError):
                    config.ensure_allowed_workspace(junction)
                with pytest.raises(SymlinkEscapeError):
                    manager.read_workspace_file(repo, "escape_junction/secret.txt")
            finally:
                try:
                    os.rmdir(junction)
                except OSError:
                    pass


def test_sensitive_file_paths_blocked_for_explicit_data_requests():
    from daemon.main import _is_sensitive_data_path

    for blocked in (
        ".env",
        "config/.env.local",
        "id_rsa",
        "keys/id_ed25519",
        ".git/config",
        ".ssh/config",
        "certs/server.pem",
        "keys/private.key",
        "pkg/token.json",
        "credentials.json",
    ):
        assert _is_sensitive_data_path(blocked) is True, blocked
    for allowed in (
        "src/app.py",
        "docs/notes.md",
        "tests/test_core_engine.py",
        "config/app.json",
    ):
        assert _is_sensitive_data_path(allowed) is False, allowed


def test_attachment_mime_extension_cross_check_and_4mb_limit():
    for name, mime in (
        ("evil.exe", "image/png"),
        ("notes.txt", "image/png"),
        ("pic.png", "text/plain"),
        ("report.pdf", "image/png"),
        ("script.ps1", "text/plain"),
    ):
        with pytest.raises(AttachmentError) as exc:
            validate_attachment_meta(name, mime, 10)
        assert exc.value.code == "UNSUPPORTED_MEDIA_TYPE", (name, mime)

    assert validate_attachment_meta("notes.md", "text/plain", 10) == (
        "notes.md",
        "text/markdown",
        10,
    )
    assert validate_attachment_meta("attachment.bin", "image/png", 10) == (
        "attachment.bin",
        "image/png",
        10,
    )
    with pytest.raises(AttachmentError) as exc:
        validate_attachment_meta("big.png", "image/png", MAX_INLINE_UPLOAD_BYTES + 1)
    assert exc.value.code == "UPLOAD_TOO_LARGE"
    assert MAX_INLINE_UPLOAD_BYTES == 4 * 1024 * 1024
    assert not hasattr(attachments_module, "MAX_ATTACHMENT_BYTES")


def test_upload_buffers_cleanup_and_pending_cap_without_disk_staging():
    buffers: dict[str, dict] = {}
    base = dict(
        session_id="adv_r8_test",
        upload_id="bad",
        name="a.txt",
        mime="text/plain",
        size_bytes=3,
        chunk_total=2,
        chunk_index=0,
        data_b64="YWJj",
        now=1000.0,
    )
    assert append_upload_chunk(buffers, **base) == (False, None)
    assert "adv_r8_test:bad" in buffers
    with pytest.raises(AttachmentError) as exc:
        append_upload_chunk(buffers, **{**base, "chunk_index": 1, "data_b64": "!!!!"})
    assert exc.value.code == "INVALID_BASE64"
    assert buffers == {}

    for idx in range(MAX_PENDING_UPLOADS):
        append_upload_chunk(
            buffers,
            **{**base, "upload_id": f"p{idx}", "now": 1000.0 + idx * 0.1},
        )
    assert len(buffers) == MAX_PENDING_UPLOADS
    append_upload_chunk(buffers, **{**base, "upload_id": "pnew", "now": 1002.0})
    assert len(buffers) == MAX_PENDING_UPLOADS
    assert "adv_r8_test:p0" not in buffers
    assert "adv_r8_test:pnew" in buffers
