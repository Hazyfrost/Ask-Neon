"""R43 session memory service tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from daemon.db import Database
from daemon.session_memory import (
    KINDS,
    MANIFEST_SCHEMA,
    MAX_LINES_PER_READ,
    MemoryConflictError,
    MemoryDisabledError,
    MemoryPathError,
    MemoryPausedError,
    MemoryTooLargeError,
    SessionMemoryService,
    parse_doc_markdown,
    render_doc_markdown,
    sha256_bytes,
    sid8,
    slugify,
)

OPENAI_SECRET = "sk-abcdefghijklmnopqrstuvwxyz123456"
QUOTED_SECRET = 'api_key = "supersecret123"'


def _make(tmp_path: Path, **kwargs) -> SessionMemoryService:
    db = Database(tmp_path / "advisor.sqlite3")
    kwargs.setdefault("enabled", True)
    return SessionMemoryService(db, tmp_path, workspace_id="ws1", **kwargs)


def _seed(tmp_path: Path, **kwargs):
    svc = _make(tmp_path, **kwargs)
    session = svc.ensure_session("advisor-session-001", topic="initial topic")
    return svc, session


def test_create_session_and_doc_layout(tmp_path):
    svc, session = _seed(tmp_path)
    row = svc.create_doc(
        session_code=session["session_code"],
        kind="req",
        title="Capture requirements",
        summary="Collect R43 requirements",
        body="Line one\nLine two\n",
        refs=["S001-000"],
    )
    assert row["doc_id"] == "S001-001"
    assert row["rel_path"].startswith(".agent/memory/sessions/S001_")
    doc_path = tmp_path / row["rel_path"]
    assert doc_path.is_file()

    meta, body = parse_doc_markdown(doc_path.read_text(encoding="utf-8"))
    for key in (
        "doc_id",
        "session_code",
        "advisor_session_id",
        "kind",
        "title",
        "status",
        "summary",
        "refs",
        "superseded_by",
        "updated_at",
    ):
        assert key in meta
    assert meta["doc_id"] == "S001-001"
    assert meta["refs"] == ["S001-000"]
    assert body.strip() == "Line one\nLine two"

    index_md = tmp_path / ".agent/memory/00_INDEX.md"
    index_json = tmp_path / ".agent/memory/00_index.json"
    assert index_md.is_file() and index_json.is_file()
    assert index_md.stat().st_size <= 4096
    assert index_json.stat().st_size <= 4096
    assert "S001-001" in index_md.read_text(encoding="utf-8")

    manifest = svc.read_manifest("S001")
    assert manifest["schema"] == MANIFEST_SCHEMA
    assert any(doc["doc_id"] == "S001-001" for doc in manifest["docs"])

    read = svc.read_doc("S001-001")
    assert read["ok"] is True
    assert "Line one" in read["content"]
    assert "<untrusted_data" in read["content"]
    assert read["sha256"] == sha256_bytes(doc_path.read_bytes())


def test_concurrent_create_doc_no_collision(tmp_path):
    svc, session = _seed(tmp_path)
    code = session["session_code"]

    def worker(i: int):
        return svc.create_doc(
            session_code=code,
            kind="idea",
            title=f"Concurrent idea {i}",
            summary="parallel write",
            body=f"body {i}\n",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(worker, range(8)))

    doc_ids = [row["doc_id"] for row in rows]
    rel_paths = [row["rel_path"] for row in rows]
    assert len(set(doc_ids)) == 8
    assert len(set(rel_paths)) == 8
    for row in rows:
        assert (tmp_path / row["rel_path"]).is_file()
        assert svc.db.get_memory_doc(row["doc_id"]) is not None


def test_optimistic_lock_conflict(tmp_path):
    svc, session = _seed(tmp_path)
    row = svc.create_doc(
        session_code=session["session_code"],
        kind="plan",
        title="Initial plan",
        summary="draft",
        body="original body\n",
    )
    with pytest.raises(MemoryConflictError) as excinfo:
        svc.write_doc(row["doc_id"], body="updated", expected_sha256="deadbeef")
    err = excinfo.value
    assert err.status_code == 409
    assert err.code == "CONFLICT"
    assert err.current_sha256 == row["sha256"]

    updated = svc.write_doc(
        row["doc_id"], body="updated", expected_sha256=row["sha256"]
    )
    assert updated["sha256"] != row["sha256"]
    doc_path = tmp_path / row["rel_path"]
    assert sha256_bytes(doc_path.read_bytes()) == updated["sha256"]
    _, body = parse_doc_markdown(doc_path.read_text(encoding="utf-8"))
    assert body.strip() == "updated"
    assert "updated" in svc.read_doc(row["doc_id"], wrap_untrusted=False)["content"]


def test_path_escape_rejected(tmp_path):
    with pytest.raises(MemoryPathError):
        _make(tmp_path, memory_root_rel="../outside", enabled=True)

    svc, session = _seed(tmp_path)
    row = svc.create_doc(
        session_code=session["session_code"],
        kind="req",
        title="Safe doc",
        summary="safe",
        body="safe body\n",
    )
    with svc.db._conn:
        svc.db._conn.execute(
            "UPDATE memory_docs SET rel_path = ? WHERE doc_id = ?",
            ("../evil.md", row["doc_id"]),
        )
    with pytest.raises(MemoryPathError) as excinfo:
        svc.read_doc(row["doc_id"])
    assert excinfo.value.status_code == 400


def test_redaction(tmp_path):
    svc, session = _seed(tmp_path)
    long_summary = f"{OPENAI_SECRET} {QUOTED_SECRET} context"
    row = svc.create_doc(
        session_code=session["session_code"],
        kind="exec",
        title=f"Run {OPENAI_SECRET}",
        summary=long_summary,
        body=f"{OPENAI_SECRET}\n{QUOTED_SECRET}\nnormal text\n",
    )
    raw_text = (tmp_path / row["rel_path"]).read_text(encoding="utf-8")
    read = svc.read_doc(row["doc_id"], wrap_untrusted=False)
    for content in (raw_text, read["content"]):
        assert OPENAI_SECRET not in content
        assert "supersecret123" not in content
        assert "[REDACTED" in content

    found = svc.search(keyword="Run")
    assert found["count"] >= 1
    assert all(len(item["summary"]) <= 160 for item in found["results"])


def test_doc_size_limit(tmp_path):
    svc, session = _seed(tmp_path)
    with pytest.raises(MemoryTooLargeError) as excinfo:
        svc.create_doc(
            session_code=session["session_code"],
            kind="files",
            title="Huge doc",
            summary="too large",
            body="x" * 40000,
        )
    assert excinfo.value.status_code == 413
    assert svc.db.get_memory_doc("S001-001") is None


def test_bounded_read_truncation(tmp_path):
    svc, session = _seed(tmp_path)
    body = "\n".join(f"line-{i:03d} content padding" for i in range(1, 301)) + "\n"
    row = svc.create_doc(
        session_code=session["session_code"],
        kind="exec",
        title="Three hundred lines",
        summary="long output",
        body=body,
    )
    limited = svc.read_doc(
        row["doc_id"], start_line=1, end_line=300, max_bytes=500, wrap_untrusted=False
    )
    assert len(limited["content"].encode("utf-8")) <= 500
    assert limited["truncated"] is True
    assert limited["total_lines"] == 300

    default = svc.read_doc(row["doc_id"], wrap_untrusted=False)
    assert default["end_line"] == MAX_LINES_PER_READ
    assert len(default["content"].splitlines()) <= MAX_LINES_PER_READ
    assert default["truncated"] is True


def test_index_size_bound(tmp_path):
    svc, session = _seed(tmp_path)
    long_topic = ("topic-" + "a" * 40 + " ") * 8
    svc.db.update_memory_session("S001", topic=long_topic)
    for i in range(12):
        svc.create_doc(
            session_code=session["session_code"],
            kind=KINDS[i % len(KINDS)],
            title=("T" * 50) + f" doc {i}",
            summary=("S" * 100) + f" sum{i}",
            body=f"body {i}\n",
        )
    index_md = tmp_path / ".agent/memory/00_INDEX.md"
    index_json = tmp_path / ".agent/memory/00_index.json"
    assert index_md.stat().st_size <= 4096
    assert index_json.stat().st_size <= 4096
    assert "S001-001" in index_md.read_text(encoding="utf-8")


def test_search_and_disabled_and_paused(tmp_path):
    svc, session = _seed(tmp_path)
    svc.create_doc(
        session_code=session["session_code"],
        kind="decision",
        title="Choose storage engine",
        summary=("Z" * 90) + " unique-marker",
        body="We chose SQLite.\n",
    )
    result = svc.search("unique-marker")
    assert result["ok"] is True
    assert result["count"] == 1
    assert len(result["results"][0]["summary"]) <= 160

    disabled = _make(tmp_path, enabled=False, paused_check=lambda: True)
    with pytest.raises(MemoryDisabledError) as excinfo:
        disabled.create_doc(
            session_code="S001",
            kind="req",
            title="Blocked",
            summary="blocked",
            body="blocked",
        )
    assert excinfo.value.status_code == 403

    paused = _make(tmp_path, enabled=True, paused_check=lambda: True)
    with pytest.raises(MemoryPausedError) as excinfo:
        paused.create_doc(
            session_code="S001",
            kind="req",
            title="Paused",
            summary="paused",
            body="paused",
        )
    assert excinfo.value.status_code == 409


def test_helpers():
    assert slugify("Hello, World!! 123") == "hello_world_123"
    assert slugify("!!!") == "doc"
    assert sid8("") == "legacy"
    assert sid8("ab!cd-efghijkl") == "abcdefgh"
    meta = {
        "doc_id": "S001-001",
        "session_code": "S001",
        "advisor_session_id": "adv1",
        "kind": "req",
        "title": "Title",
        "status": "active",
        "summary": "Sum",
        "refs": ["S001-000"],
        "superseded_by": "",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    assert parse_doc_markdown(render_doc_markdown(meta, "body\r\nline2"))[1] == "body\nline2\n"
