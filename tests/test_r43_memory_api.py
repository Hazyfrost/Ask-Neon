from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.memory_api import MemoryApiError, handle_memory_docs_request  # noqa: E402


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

    @property
    def ws_body(self) -> dict[str, str]:
        return {"workspace_path": str(self.workspace)}


def test_memory_docs_api_index_write_read_list(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path)
    body_text = "line\n" * 20
    created = handle_memory_docs_request(
        d,
        {
            **d.ws_body,
            "action": "write",
            "advisor_session_id": "adv-api",
            "kind": "plan",
            "title": "API plan",
            "summary": "summary for api plan",
            "body": body_text,
        },
    )
    assert created["ok"] is True
    doc = created["doc"]
    assert doc["doc_id"] == "S001-001"
    assert (d.workspace / doc["rel_path"]).is_file()

    idx = handle_memory_docs_request(d, {**d.ws_body, "action": "index"})
    assert idx["ok"] is True
    assert idx["size_bytes"] <= 4096
    assert "S001-001" in idx["content"]

    read = handle_memory_docs_request(d, {**d.ws_body, "action": "read", "doc_id": "S001-001"})
    assert read["ok"] is True
    assert "<untrusted_data" in read["content"]
    assert read["sha256"] == doc["sha256"]

    listed = handle_memory_docs_request(
        d, {**d.ws_body, "action": "list", "session_code": "S001"}
    )
    assert listed["ok"] is True
    assert listed["manifest"] is not None
    assert any(item["doc_id"] == "S001-001" for item in listed["docs"])

    for kind in ("req", "files", "idea", "plan", "exec", "decision"):
        res = handle_memory_docs_request(
            d,
            {
                **d.ws_body,
                "action": "write",
                "session_code": "S001",
                "kind": kind,
                "title": f"{kind} title",
                "summary": f"{kind} summary",
                "body": f"{kind} body\n",
            },
        )
        assert res["ok"] is True, (kind, res)


def test_memory_docs_api_conflict_and_errors(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path)
    created = handle_memory_docs_request(
        d,
        {
            **d.ws_body,
            "action": "write",
            "advisor_session_id": "adv-api",
            "kind": "plan",
            "title": "Conflict plan",
            "summary": "conflict summary",
            "body": "initial\n",
        },
    )
    doc_id = created["doc"]["doc_id"]
    sha = created["doc"]["sha256"]

    with pytest.raises(MemoryApiError) as exc_info:
        handle_memory_docs_request(
            d,
            {
                **d.ws_body,
                "action": "update",
                "doc_id": doc_id,
                "body": "changed\n",
                "expected_sha256": "bad",
            },
        )
    err = exc_info.value
    assert err.status_code == 409
    assert err.code == "CONFLICT"
    assert err.details.get("current_sha256")

    updated = handle_memory_docs_request(
        d,
        {
            **d.ws_body,
            "action": "update",
            "doc_id": doc_id,
            "body": "changed\n",
            "expected_sha256": sha,
        },
    )
    assert updated["ok"] is True
    assert updated["doc"]["sha256"] != sha

    with pytest.raises(MemoryApiError) as bad_ws:
        handle_memory_docs_request(
            d,
            {
                "workspace_path": str(tmp_path / "not-allowed"),
                "action": "index",
            },
        )
    assert bad_ws.value.status_code == 403
    assert bad_ws.value.code == "WORKSPACE_NOT_ALLOWED"

    with pytest.raises(MemoryApiError) as bad_action:
        handle_memory_docs_request(d, {**d.ws_body, "action": "bogus"})
    assert bad_action.value.status_code == 400
    assert bad_action.value.code == "INVALID_ACTION"


def test_memory_docs_api_switch(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path)
    first = handle_memory_docs_request(
        d, {**d.ws_body, "action": "switch", "advisor_session_id": "adv-1", "topic": "first"}
    )
    assert first["ok"] is True
    assert first["session"]["session_code"] == "S001"

    second = handle_memory_docs_request(
        d, {**d.ws_body, "action": "switch", "advisor_session_id": "adv-2", "topic": "second"}
    )
    assert second["ok"] is True
    assert second["session"]["session_code"] == "S002"

    again = handle_memory_docs_request(
        d, {**d.ws_body, "action": "switch", "advisor_session_id": "adv-1"}
    )
    assert again["ok"] is True
    assert again["session"]["session_code"] == "S001"
    assert compute_workspace_id(str(d.workspace)) == first["workspace_id"]


def test_bridge_advisor_memory_doc_calls_memory_endpoint(monkeypatch) -> None:
    import mcp_bridge.server as bridge

    captured: dict[str, object] = {}

    def fake_call(path, payload):
        captured["path"] = path
        captured["payload"] = payload
        return {"ok": True, "echo": payload.get("action")}

    monkeypatch.setattr(bridge, "call_daemon_path", fake_call)
    result = bridge.advisor_memory_doc(
        action="read",
        workspace_path="C:/ws",
        doc_id="S001-001",
        start_line=2,
        end_line=10,
        max_bytes=1024,
    )
    assert result == {"ok": True, "echo": "read"}
    assert captured["path"] == "/api/memory/docs"
    payload = captured["payload"]
    assert payload["action"] == "read"
    assert payload["doc_id"] == "S001-001"
    assert payload["start_line"] == 2
    assert payload["end_line"] == 10
    assert payload["max_bytes"] == 1024
    assert "session_code" not in payload
