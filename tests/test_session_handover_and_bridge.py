"""Regression tests for session handover (migrate_chat + deep inheritance) and mcp_bridge timeout classification."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from daemon.config import AdvisorConfig
from daemon.db import Database
from daemon.fork_engine import ForkEngine, ForkError
from daemon.snapshot_manager import SnapshotManager
from mcp_bridge import server as bridge_server


def _build_fork_engine(tmp_path: Path) -> tuple[ForkEngine, Database, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "README.md").write_text("# demo\n", encoding="utf-8")
    cfg = AdvisorConfig(
        db_path=str(tmp_path / "advisor.sqlite3"),
        allowed_workspaces=[str(ws)],
    )
    db = Database(cfg.db_path)
    snap = SnapshotManager(cfg)
    engine = ForkEngine(db, snap, config=cfg)
    return engine, db, ws


def test_fork_session_migrate_chat_and_inherit_deep_mode(tmp_path: Path) -> None:
    engine, db, ws = _build_fork_engine(tmp_path)
    try:
        src = engine.ensure_session(ws, "ag-old-001")
        chat_url = "https://gemini.google.com/app/c466260b89e22146"
        db.update_session_fields(
            src["advisor_session_id"],
            expected_version=int(src["version"]),
            gemini_chat_url=chat_url,
            collab_mode="deep",
            preferred_model="gemini-pro",
            preferred_thinking="high",
            active_loop_id="loop_123456",
        )

        res = engine.fork_session(
            ws,
            "ag-old-001",
            "ag-new-002",
            handoff_goal="Continue in a fresh Antigravity session",
            migrate_chat=True,
        )

        assert res["chat_migrated"] is True
        assert res["migrated_chat_url"] == chat_url
        assert res["inherited_collab_mode"] == "deep"

        src_after = db.get_session_by_ag("ag-old-001")
        tgt_after = db.get_session_by_ag("ag-new-002")
        assert src_after is not None and tgt_after is not None

        # Source is archived and unbound so 1:1 chat uniqueness is preserved.
        assert src_after["gemini_chat_url"] is None
        assert src_after["gemini_chat_id"] is None
        assert src_after["chat_binding_state"] == "unbound"
        assert src_after["archived_at"] is not None
        assert src_after["active_loop_id"] is None

        # Target seamlessly inherits chat binding, deep mode, active loop, and preferences.
        assert tgt_after["gemini_chat_url"] == chat_url
        assert tgt_after["gemini_chat_id"] == "c466260b89e22146"
        assert tgt_after["chat_binding_state"] == "bound"
        assert tgt_after["collab_mode"] == "deep"
        assert tgt_after["preferred_model"] == "gemini-pro"
        assert tgt_after["preferred_thinking"] == "high"
        assert tgt_after["active_loop_id"] == "loop_123456"
        assert tgt_after["parent_ag_session_id"] == "ag-old-001"
    finally:
        db.close()


def test_fork_session_migrate_chat_rejects_conflicting_target_chat(tmp_path: Path) -> None:
    engine, db, ws = _build_fork_engine(tmp_path)
    try:
        src = engine.ensure_session(ws, "ag-old-a")
        tgt = engine.ensure_session(ws, "ag-new-b")
        db.update_session_fields(
            src["advisor_session_id"],
            expected_version=int(src["version"]),
            gemini_chat_url="https://gemini.google.com/app/aaaaaaaaaaaaaaaa",
        )
        db.update_session_fields(
            tgt["advisor_session_id"],
            expected_version=int(tgt["version"]),
            gemini_chat_url="https://gemini.google.com/app/bbbbbbbbbbbbbbbb",
        )
        with pytest.raises(ForkError, match="already bound"):
            engine.fork_session(ws, "ag-old-a", "ag-new-b", migrate_chat=True)
    finally:
        db.close()


def test_fork_session_default_keeps_chat_unbound_but_inherits_deep(tmp_path: Path) -> None:
    engine, db, ws = _build_fork_engine(tmp_path)
    try:
        src = engine.ensure_session(ws, "ag-old-def")
        chat_url = "https://gemini.google.com/app/1111222233334444"
        db.update_session_fields(
            src["advisor_session_id"],
            expected_version=int(src["version"]),
            gemini_chat_url=chat_url,
            collab_mode="deep",
        )

        res = engine.fork_session(ws, "ag-old-def", "ag-new-def")
        assert res["chat_migrated"] is False
        assert res["inherited_collab_mode"] == "deep"
        assert db.get_session_by_ag("ag-old-def")["gemini_chat_url"] == chat_url  # type: ignore[index]
        assert db.get_session_by_ag("ag-new-def")["gemini_chat_url"] is None  # type: ignore[index]
        assert db.get_session_by_ag("ag-new-def")["collab_mode"] == "deep"  # type: ignore[index]
    finally:
        db.close()


def test_mcp_bridge_distinguishes_read_timeout_from_offline() -> None:
    fake_rt = {"host": "127.0.0.1", "port": 28799, "token": "tok"}

    class _ReadTimeoutClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("read timed out")

    class _ConnectTimeoutClient(_ReadTimeoutClient):
        def post(self, *args, **kwargs):
            raise httpx.ConnectTimeout("connect timed out")

    with patch.object(bridge_server, "read_runtime", return_value=fake_rt):
        with patch.object(bridge_server.httpx, "Client", _ReadTimeoutClient):
            res_timeout = bridge_server.call_daemon("advisor_status", {})
        assert res_timeout["ok"] is False
        assert res_timeout["error"] == "ADVISOR_DAEMON_TIMEOUT"

        with patch.object(bridge_server.httpx, "Client", _ConnectTimeoutClient):
            res_offline = bridge_server.call_daemon("advisor_status", {})
        assert res_offline["ok"] is False
        assert res_offline["error"] == "ADVISOR_DAEMON_OFFLINE"


def test_fork_session_auto_resolves_latest_bound_session(tmp_path: Path) -> None:
    engine, db, ws = _build_fork_engine(tmp_path)
    try:
        s_unbound = engine.ensure_session(ws, "ag-unbound")
        s_bound = engine.ensure_session(ws, "ag-bound-main")
        chat_url = "https://gemini.google.com/app/abcdef1234567890"
        db.update_session_fields(
            s_bound["advisor_session_id"],
            expected_version=int(s_bound["version"]),
            gemini_chat_url=chat_url,
            collab_mode="deep",
        )
        assert s_unbound is not None

        res = engine.fork_session(
            ws,
            "",
            "ag-fresh-next",
            migrate_chat=True,
        )
        assert res["chat_migrated"] is True
        assert res["migrated_chat_url"] == chat_url
        assert res["target_session"]["parent_ag_session_id"] == "ag-bound-main"
        assert res["target_session"]["collab_mode"] == "deep"
    finally:
        db.close()


def test_fork_session_resolves_by_source_title(tmp_path: Path) -> None:
    engine, db, ws = _build_fork_engine(tmp_path)
    try:
        s1 = engine.ensure_session(ws, "ag-title-1")
        chat_url = "https://gemini.google.com/app/9988776655443322"
        db.update_session_fields(
            s1["advisor_session_id"],
            expected_version=int(s1["version"]),
            title="REQ-058 TRAE 低占用优化",
            gemini_chat_url=chat_url,
            collab_mode="deep",
        )

        res = engine.fork_session(
            ws,
            "",
            "ag-title-2",
            source_title="trae 低占用",
            migrate_chat=True,
        )
        assert res["chat_migrated"] is True
        assert res["target_session"]["parent_ag_session_id"] == "ag-title-1"
        assert res["target_session"]["gemini_chat_url"] == chat_url

        with pytest.raises(ForkError, match="matching title"):
            engine.fork_session(ws, "", "ag-title-3", source_title="nonexistent-session-name")
    finally:
        db.close()

