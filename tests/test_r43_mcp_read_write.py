from __future__ import annotations

import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from daemon.session_memory import SessionMemoryService  # noqa: E402


class _KillSwitch:
    def __init__(self) -> None:
        self.paused = False

    def is_paused(self) -> bool:
        return bool(self.paused)


class _StubDaemon:
    def __init__(self, root: Path, *, enabled: bool = True) -> None:
        self.workspace = (root / "ws").resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.config = AdvisorConfig.model_validate(
            {
                "allowed_workspaces": [str(self.workspace)],
                "db_path": str((root / "advisor.sqlite3").resolve()),
                "r43_session_memory_enabled": enabled,
            }
        )
        self.db = Database(self.config.db_path)
        self.op_lock = threading.RLock()
        self.kill_switch = _KillSwitch()
        self.logs: list[tuple[str, object]] = []

    def log(self, workspace_id, log_type, title, detail=None, **kwargs) -> None:  # noqa: ANN001
        self.logs.append((title, detail))


def _memory(d: _StubDaemon) -> SessionMemoryService:
    return SessionMemoryService(
        d.db,
        d.workspace,
        workspace_id=compute_workspace_id(str(d.workspace)),
        config=d.config,
    )


def test_memory_read_op_index_manifest_read_search(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path, enabled=True)
    remote = RemoteToolService(d)
    mem = _memory(d)
    session = mem.ensure_session("adv-test", topic="R43 test")
    body = "\n".join(f"line {i}" for i in range(300)) + "\n"
    mem.create_doc(
        session_code=session["session_code"],
        kind="plan",
        title="Plan doc",
        summary="short summary",
        body=body,
    )
    ws = str(d.workspace)

    idx = remote.memory_read_op("index", ws)
    assert idx["ok"] is True, idx
    assert len(idx["content"].encode("utf-8")) <= 4096
    assert "S001-001" in idx["content"]

    manifest = remote.memory_read_op("session_list", ws, session_code="S001")
    assert manifest["ok"] is True, manifest
    assert manifest["manifest"]["docs"][0]["doc_id"] == "S001-001"

    read = remote.memory_read_op("read_doc", ws, doc_id="S001-001", max_bytes=100000)
    assert read["ok"] is True, read
    assert "<untrusted_data" in read["content"]
    assert "</untrusted_data>" in read["content"]
    assert read["truncated"] is True
    wrapped_body = read["content"].split(">\n", 1)[1].rsplit("\n</untrusted_data>", 1)[0]
    assert len(wrapped_body.encode("utf-8")) <= 8192

    search = remote.memory_read_op("search", ws, keyword="Plan")
    assert search["ok"] is True, search
    assert search["count"] >= 1
    assert all(len(item["summary"]) <= 160 for item in search["results"])


def test_memory_write_op_guards_and_conflict(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path, enabled=True)
    remote = RemoteToolService(d)
    mem = _memory(d)
    mem.ensure_session("adv-test", topic="R43 write test")
    ws = str(d.workspace)

    bad_kind = remote.memory_write_op(
        "create", ws, session_code="S001", kind="req", title="Bad", summary="bad", body="bad"
    )
    assert bad_kind["ok"] is False
    assert bad_kind["error_code"] == "R43_KIND_FORBIDDEN"
    assert bad_kind.get("status_code") == 403

    created = remote.memory_write_op(
        "create",
        ws,
        session_code="S001",
        kind="plan",
        title="Remote plan",
        summary="remote plan summary",
        body="plan body\n",
    )
    assert created["ok"] is True, created
    row = created["doc"]
    doc_id = row["doc_id"]
    sha = row["sha256"]

    conflict = remote.memory_write_op(
        "update", ws, doc_id=doc_id, body="changed\n", expected_sha256="deadbeef"
    )
    assert conflict["ok"] is False
    assert conflict["error_code"] == "CONFLICT"
    assert conflict.get("status_code") == 409
    assert conflict.get("current_sha256")

    updated = remote.memory_write_op(
        "update", ws, doc_id=doc_id, body="changed\n", expected_sha256=sha
    )
    assert updated["ok"] is True, updated
    assert updated["doc"]["sha256"] != sha

    exec_doc = mem.create_doc(
        session_code="S001", kind="exec", title="Exec doc", summary="exec", body="exec\n"
    )
    forbidden_update = remote.memory_write_op(
        "update",
        ws,
        doc_id=exec_doc["doc_id"],
        body="nope\n",
        expected_sha256=exec_doc["sha256"],
    )
    assert forbidden_update["ok"] is False
    assert forbidden_update["error_code"] == "R43_KIND_FORBIDDEN"

    too_large = remote.memory_write_op(
        "create",
        ws,
        session_code="S001",
        kind="idea",
        title="Huge",
        summary="huge",
        body="x" * 33000,
    )
    assert too_large["ok"] is False
    assert too_large["error_code"] == "R43_DOC_TOO_LARGE"
    assert too_large.get("status_code") == 413

    d.kill_switch.paused = True
    paused = remote.memory_write_op(
        "create", ws, session_code="S001", kind="idea", title="Paused", summary="paused", body="x"
    )
    assert paused["ok"] is False
    assert remote.memory_read_op("index", ws)["ok"] is True
    d.kill_switch.paused = False

    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir(parents=True, exist_ok=True)
    dis = _StubDaemon(disabled_dir, enabled=False)
    dis_remote = RemoteToolService(dis)
    disabled_res = dis_remote.memory_write_op(
        "create", str(dis.workspace), session_code="S001", kind="idea", title="X", summary="x", body="x"
    )
    assert disabled_res["ok"] is False
    assert disabled_res["error_code"] == "R43_MEMORY_DISABLED"
    assert disabled_res.get("status_code") == 403
