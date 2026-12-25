from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daemon.command_router import CommandRouter, LeadCommandError
from daemon.config import AdvisorConfig
from daemon.db import Database, StateConflictError
from daemon.plan_reviewer import SubprocessReviewerBackend
from daemon.remote_auth import OAuthError, RemoteAuthManager
from daemon.window_shell import EVENT_OBJECT_LOCATIONCHANGE, _WinEventWatcher


def test_plan_reviewer_rejects_non_http_scheme() -> None:
    reviewer = SubprocessReviewerBackend(endpoint="file:///C:/Windows/win.ini")
    with pytest.raises(ValueError, match="unsupported reviewer endpoint scheme"):
        reviewer._run_http({"prompt": "hi"}, timeout=2.0)


def test_remote_auth_register_client_rate_limit_and_cap(tmp_path: Path) -> None:
    now = [1000.0]
    mgr = RemoteAuthManager(
        state_path=tmp_path / "oauth.json",
        clock=lambda: now[0],
    )
    mgr.REGISTER_RATE_MAX = 5
    mgr.MAX_REGISTERED_CLIENTS = 3
    for i in range(5):
        mgr.register_client({"redirect_uris": [f"https://example.com/cb/{i}"], "client_name": f"c{i}"})
        now[0] += 0.1
    assert len(mgr._clients) == 3
    with pytest.raises(OAuthError) as exc_info:
        mgr.register_client({"redirect_uris": ["https://example.com/cb/over"], "client_name": "over"})
    assert exc_info.value.status_code == 429


def test_remote_mcp_no_duplicate_session_memory_method() -> None:
    src = Path("daemon/remote_mcp.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "RemoteToolService":
            defs = [b.lineno for b in node.body if isinstance(b, ast.FunctionDef) and b.name == "_session_memory"]
            assert len(defs) == 1, f"expected 1 _session_memory definition, found {defs}"
            return
    pytest.fail("RemoteToolService not found")


def test_command_router_cas_conflict_returns_409(tmp_path: Path) -> None:
    db = Database(tmp_path / "advisor.sqlite3")
    try:
        db.create_session(
            advisor_session_id="s1",
            ag_session_id="ag1",
            workspace_id="ws1",
            workspace_path=str(tmp_path),
            session_nonce="nonce-cas",
        )
        cmd = db.create_lead_command(
            command_id="cmd-cas-1",
            idempotency_key="idem-cas-1",
            advisor_session_id="s1",
            ag_session_id="ag1",
            session_nonce="nonce-cas",
            workspace_id="ws1",
            gemini_chat_id="chat-cas-1",
            command_kind="inspect_and_report",
            summary="test cas",
            permission_tier="T1",
            status="RUNNING",
        )
        assert cmd["status"] == "RUNNING"
        with pytest.raises(StateConflictError):
            db.update_lead_command("cmd-cas-1", status="COMPLETED", expected_status="CANCELLED")

        cfg = AdvisorConfig(allowed_workspaces=[str(tmp_path)], db_path=str(tmp_path / "advisor.sqlite3"))
        router = CommandRouter(db, cfg)
        orig_update = db.update_lead_command

        def _racy_update(command_id: str, **kwargs):
            # Simulate concurrent cancel landing before worker writes COMPLETED
            orig_update(command_id, status="CANCELLED")
            return orig_update(command_id, **kwargs)

        with patch.object(db, "update_lead_command", side_effect=_racy_update):
            with pytest.raises(LeadCommandError) as exc_info:
                router.transition("cmd-cas-1", "COMPLETED", actor="worker")
        assert exc_info.value.status_code == 409
        assert db.get_lead_command("cmd-cas-1")["status"] == "CANCELLED"
    finally:
        db.close()


def test_winevent_watcher_caches_ag_hwnd_on_locationchange() -> None:
    owner = MagicMock()
    owner.find_antigravity_window.return_value = {"hwnd": 4242}
    watcher = _WinEventWatcher(owner)
    with patch("daemon.window_shell._WIN_READY", False):
        watcher._on_event(EVENT_OBJECT_LOCATIONCHANGE, 9999, 0)
        watcher._on_event(EVENT_OBJECT_LOCATIONCHANGE, 8888, 0)
        watcher._on_event(EVENT_OBJECT_LOCATIONCHANGE, 4242, 0)
    assert owner.find_antigravity_window.call_count == 1
    assert watcher._pending_move is True
