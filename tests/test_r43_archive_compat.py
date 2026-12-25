from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.loop_gc import LoopGC  # noqa: E402
from daemon.session_memory import SessionMemoryService  # noqa: E402


def _make(tmp_path: Path, **kwargs) -> tuple[SessionMemoryService, Database]:
    db = Database(tmp_path / "advisor.sqlite3")
    cfg = AdvisorConfig.model_validate(
        {"allowed_workspaces": [str(tmp_path)], "r43_session_memory_enabled": True}
    )
    svc = SessionMemoryService(
        db,
        tmp_path,
        workspace_id=compute_workspace_id(str(tmp_path)),
        config=cfg,
        **kwargs,
    )
    return svc, db


def _restore_writable(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            try:
                os.chmod(path, 0o666)
            except OSError:
                pass


def test_archive_session_summary_readonly_and_index(tmp_path: Path) -> None:
    svc, db = _make(tmp_path)
    try:
        session = svc.ensure_session("adv-archive", topic="Archive test")
        d1 = svc.create_doc(
            session_code=session["session_code"],
            kind="plan",
            title="Plan A",
            summary="first summary",
            body="plan body\n",
        )
        d2 = svc.create_doc(
            session_code=session["session_code"],
            kind="req",
            title="Req B",
            summary="second summary",
            body="req body\n",
        )
        result = svc.archive_session("S001")
        assert result["ok"] is True
        assert result["status"] == "archived"
        summary_rel = result["summary_rel_path"]
        assert summary_rel.startswith(".agent/memory/archive/S001_")
        summary_path = tmp_path / summary_rel
        assert summary_path.is_file()
        summary_bytes = summary_path.read_bytes()
        assert len(summary_bytes) <= 1536
        summary_text = summary_bytes.decode("utf-8")
        assert "S001-001" in summary_text and "S001-002" in summary_text
        assert "Plan A" in summary_text and "Req B" in summary_text
        assert not os.access(summary_path, os.W_OK)

        assert db.get_memory_session("S001")["status"] == "archived"
        assert db.get_memory_doc(d1["doc_id"])["status"] == "archived"
        assert db.get_memory_doc(d2["doc_id"])["status"] == "archived"
        for doc in (d1, d2):
            doc_path = tmp_path / doc["rel_path"]
            assert doc_path.is_file()
            assert not os.access(doc_path, os.W_OK)
            assert (os.stat(doc_path).st_mode & stat.S_IWRITE) == 0

        manifest = svc.read_manifest("S001")
        assert manifest["status"] == "archived"
        index = svc.read_index()
        index_json = json.loads((tmp_path / ".agent/memory/00_index.json").read_text(encoding="utf-8"))
        assert all(s["session_code"] != "S001" for s in index_json["active_sessions"])
        assert any(s["session_code"] == "S001" for s in index_json["archived_sessions"])
        assert "Archived Sessions" in index["content"]
    finally:
        _restore_writable(tmp_path / ".agent")
        db.close()


def test_auto_archive_threshold(tmp_path: Path) -> None:
    svc, db = _make(tmp_path, auto_archive_doc_threshold=2)
    try:
        sess = svc.ensure_session("adv-auto", topic="Auto archive")
        for i in range(3):
            svc.create_doc(
                session_code=sess["session_code"],
                kind="idea",
                title=f"Idea {i}",
                summary=f"summary {i}",
                body=f"body {i}\n",
            )
        assert db.get_memory_session("S001")["status"] == "archived"
        summary_files = list((tmp_path / ".agent/memory/archive").glob("S001_*.summary.md"))
        assert len(summary_files) == 1
    finally:
        _restore_writable(tmp_path / ".agent")
        db.close()


def test_memory_import_cli_idempotent(tmp_path: Path) -> None:
    plans = tmp_path / ".agent" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    plan1 = plans / "plan-one.md"
    plan2 = plans / "plan-two.md"
    plan1.write_text("# Plan One\ncontent one\n", encoding="utf-8")
    plan2.write_text("# Plan Two\ncontent two\n", encoding="utf-8")
    db_path = tmp_path / "import.sqlite3"
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "ask_neon.py"),
        "memory-import",
        "--workspace",
        str(tmp_path),
        "--db",
        str(db_path),
    ]
    first = subprocess.run(cmd, capture_output=True, text=True, cwd=str(PROJECT_ROOT))
    assert first.returncode == 0, first.stderr or first.stdout
    payload1 = json.loads(first.stdout.strip().splitlines()[-1])
    assert payload1["ok"] is True
    assert payload1["imported"] == 2
    assert plan1.read_text(encoding="utf-8") == "# Plan One\ncontent one\n"
    assert plan2.read_text(encoding="utf-8") == "# Plan Two\ncontent two\n"
    legacy_dir = tmp_path / ".agent" / "memory" / "sessions" / "S000_legacy"
    docs = list(legacy_dir.glob("*.md"))
    assert len(docs) == 2
    for path in docs:
        assert not os.access(path, os.W_OK)

    second = subprocess.run(cmd, capture_output=True, text=True, cwd=str(PROJECT_ROOT))
    assert second.returncode == 0, second.stderr or second.stdout
    payload2 = json.loads(second.stdout.strip().splitlines()[-1])
    assert payload2["ok"] is True
    assert payload2["imported"] == 0
    assert payload2["skipped"] == 2
    assert plan1.is_file() and plan2.is_file()
    _restore_writable(tmp_path / ".agent")


class _FakeStore:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []

    def _fetchall(self, sql: str, params: tuple = ()):
        return []

    def _execute(self, sql: str, params: tuple = ()):
        self.executed.append((sql, params))
        return 1

    def list_shadows(self, limit: int = 5000):
        return []


def test_loop_gc_memory_archive_dry_run_and_delete(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    archive_dir = ws / ".agent" / "memory" / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    summary = archive_dir / "S001_adv1.summary.md"
    summary.write_text("# Archived Session S001\n", encoding="utf-8")
    old = time.time() - 30 * 86400
    os.utime(summary, (old, old))
    savepoints = tmp_path / "savepoints"
    shadows = tmp_path / "shadows"
    savepoints.mkdir()
    shadows.mkdir()
    cfg = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(ws)],
            "deep_loop_gc_enabled": True,
            "deep_loop_gc_dry_run_default": True,
            "deep_loop_gc_retention_days": 7,
        }
    )
    workspace = SimpleNamespace(savepoint_root=str(savepoints), shadow_root=str(shadows))
    store = _FakeStore()
    gc = LoopGC(
        config=cfg,
        store=store,
        workspace=workspace,
        shadow_manager=SimpleNamespace(),
        lock_path=tmp_path / "gc.lock",
    )
    preview = gc.run(dry_run=True)
    assert any(c["kind"] == "memory_archive" for c in preview["candidates"])
    assert summary.exists()
    real = gc.run(dry_run=False, user_confirmed=True)
    assert any(c["kind"] == "memory_archive" for c in real["deleted"])
    assert not summary.exists()
