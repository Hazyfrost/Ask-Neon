"""R45: controlled file operation engine tests."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from daemon.config import AdvisorConfig
from daemon.file_ops import FileOpError, WorkspaceFileOps, validate_safe_path


class _KillSwitch:
    def __init__(self, paused: bool = False) -> None:
        self.paused = paused

    def is_paused(self) -> bool:
        return self.paused


def _config(tmp_path: Path, **overrides) -> AdvisorConfig:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    data = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(tmp_path / "advisor.sqlite3"),
        "r45_desktop_lead_enabled": True,
        "r45_direct_file_read_enabled": True,
        "r45_direct_file_write_enabled": True,
    }
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def _ops(tmp_path: Path, **overrides) -> tuple[WorkspaceFileOps, _KillSwitch]:
    cfg = _config(tmp_path, **overrides)
    ks = _KillSwitch(False)
    ops = WorkspaceFileOps(
        cfg.allowed_workspaces[0],
        config=cfg,
        savepoint_root=tmp_path / "savepoints",
        kill_switch=ks,
    )
    return ops, ks


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("bad", ["../outside.txt", "/abs/path.txt", "C:/abs.txt", "a/../../b", "a\\..\\b", "", "a\x00b"])
def test_validate_safe_path_rejects_traversal_and_absolute(tmp_path: Path, bad: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(FileOpError) as exc:
        validate_safe_path(ws, bad)
    assert exc.value.code in {"PATH_ESCAPE", "INVALID_PATH"}


def test_sensitive_and_forbidden_write_paths_are_blocked(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    ws = Path(ops.root)
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(FileOpError) as exc:
        ops.read_range(".env")
    assert exc.value.code == "SENSITIVE_FILE"
    with pytest.raises(FileOpError) as exc2:
        ops.preview_patch([{"rel_path": "daemon/redactor.py", "operation": "create", "content": "x"}])
    assert exc2.value.code == "WRITE_FORBIDDEN"


def test_symlink_escape_blocked_when_supported(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    link = Path(ops.root) / "link.txt"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlink creation not permitted on this Windows account")
    with pytest.raises(FileOpError) as exc:
        ops.read_range("link.txt")
    assert exc.value.code == "PATH_ESCAPE"


def test_read_range_wraps_redacts_and_reports_sha(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    raw = "line1\nAPI_KEY=sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456\nline3\n"
    p = Path(ops.root) / "a.txt"
    p.write_bytes(raw.encode("utf-8"))
    res = ops.read_range("a.txt", start_line=2, end_line=3)
    assert res["ok"] is True
    assert res["sha256"] == _sha(raw.encode("utf-8"))
    assert res["redacted"] is True
    assert "<untrusted_data" in res["content"]
    assert "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456" not in res["content"]
    assert "line3" in res["content"]


def test_list_tree_and_search_skip_excluded_and_sensitive(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    ws = Path(ops.root)
    (ws / "src").mkdir()
    (ws / "src" / "good.py").write_text("needle = 1\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("needle\n", encoding="utf-8")
    (ws / ".env").write_text("needle=secret\n", encoding="utf-8")
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "x.js").write_text("needle\n", encoding="utf-8")
    listing = ops.list_tree("")
    rels = {e["rel_path"] for e in listing["entries"]}
    assert "src" in rels
    assert ".env" not in rels
    assert "node_modules" not in rels
    assert ".git" not in rels
    found = ops.search("needle")
    assert found["ok"] is True
    assert [h["rel_path"] for h in found["hits"]] == ["src/good.py"]
    assert "<untrusted_data" in found["content"]


def test_preview_apply_crlf_and_rollback_byte_exact(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    ws = Path(ops.root)
    original = b"a\r\nb\r\nc\r\n"
    target = ws / "crlf.txt"
    target.write_bytes(original)
    sha = _sha(original)
    changes = [
        {
            "rel_path": "crlf.txt",
            "operation": "replace",
            "expected_sha256": sha,
            "replacements": [{"target": "b", "replacement": "B", "expected_occurrences": 1}],
        }
    ]
    preview = ops.preview_patch(changes)
    assert preview["ok"] is True
    assert preview["summary"]["files"] == 1
    assert "<untrusted_data" in preview["files"][0]["diff"]
    applied = ops.apply_patch(changes, op_id="op_test1")
    assert applied["ok"] is True
    assert target.read_bytes() == b"a\r\nB\r\nc\r\n"
    assert (Path(applied["savepoint_dir"]) / "manifest.json").is_file()
    rolled = ops.rollback_op("op_test1")
    assert rolled["ok"] is True
    assert target.read_bytes() == original


def test_apply_requires_expected_sha_and_rejects_drift(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    target = Path(ops.root) / "f.txt"
    target.write_text("hello\n", encoding="utf-8")
    no_sha = [{"rel_path": "f.txt", "operation": "replace", "replacements": [{"target": "hello", "replacement": "hi"}]}]
    with pytest.raises(FileOpError) as exc:
        ops.apply_patch(no_sha)
    assert exc.value.code == "MISSING_EXPECTED_SHA"
    drift = [{**no_sha[0], "expected_sha256": "0" * 64}]
    with pytest.raises(FileOpError) as exc2:
        ops.apply_patch(drift)
    assert exc2.value.code == "FILE_HASH_DRIFT"
    assert exc2.value.status_code == 409
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_patch_limits_and_kill_switch(tmp_path: Path) -> None:
    ops, ks = _ops(tmp_path)
    ws = Path(ops.root)
    for i in range(6):
        (ws / f"f{i}.txt").write_text(f"v{i}\n", encoding="utf-8")
    too_many = [
        {"rel_path": f"f{i}.txt", "operation": "create", "content": "x"}
        for i in range(6)
    ]
    with pytest.raises(FileOpError) as exc:
        ops.preview_patch(too_many, max_files=5)
    assert exc.value.code == "PATCH_TOO_MANY_FILES"
    big_line = "x" * 10
    many_lines = "\n".join(big_line for _ in range(130))
    with pytest.raises(FileOpError) as exc2:
        ops.preview_patch(
            [{"rel_path": "new.txt", "operation": "create", "content": many_lines}],
            max_lines=120,
        )
    assert exc2.value.code == "PATCH_TOO_LARGE"
    ks.paused = True
    with pytest.raises(FileOpError) as exc3:
        ops.apply_patch([{"rel_path": "new.txt", "operation": "create", "content": "ok"}])
    assert exc3.value.code == "WRITE_PAUSED"
    assert (ws / "new.txt").exists() is False


def test_create_and_rollback_deletes_new_file(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path)
    new_file = Path(ops.root) / "created.txt"
    applied = ops.apply_patch(
        [{"rel_path": "created.txt", "operation": "create", "content": "new\n"}],
        op_id="op_create",
    )
    assert new_file.read_text(encoding="utf-8") == "new\n"
    ops.rollback_op(applied["op_id"])
    assert new_file.exists() is False


def test_atomic_apply_failure_rolls_back_previous_files(tmp_path: Path, monkeypatch) -> None:
    ops, _ = _ops(tmp_path)
    ws = Path(ops.root)
    a = ws / "a.txt"
    b = ws / "b.txt"
    a.write_text("A0\n", encoding="utf-8")
    b.write_text("B0\n", encoding="utf-8")
    changes = [
        {
            "rel_path": "a.txt",
            "operation": "replace",
            "expected_sha256": _sha(a.read_bytes()),
            "replacements": [{"target": "A0", "replacement": "A1"}],
        },
        {
            "rel_path": "b.txt",
            "operation": "replace",
            "expected_sha256": _sha(b.read_bytes()),
            "replacements": [{"target": "B0", "replacement": "B1"}],
        },
    ]
    calls = {"n": 0}
    orig = ops._atomic_write

    def flaky(target: Path, data: bytes) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated failure")
        orig(target, data)

    monkeypatch.setattr(ops, "_atomic_write", flaky)
    with pytest.raises(FileOpError) as exc:
        ops.apply_patch(changes)
    assert exc.value.code == "APPLY_ROLLBACK"
    assert a.read_text(encoding="utf-8") == "A0\n"
    assert b.read_text(encoding="utf-8") == "B0\n"
