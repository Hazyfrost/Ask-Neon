from __future__ import annotations

import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest

from daemon.config import AdvisorConfig
from daemon.main import AdvisorDaemon


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def r19_env(tmp_path: Path) -> Iterator[SimpleNamespace]:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("r19 fixture\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    cfg = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(ws)],
            "db_path": str(home / "advisor.sqlite3"),
            "local_port": _free_port(),
            "remote_port": _free_port(),
            "tunnel_provider": "tailscale",
            "paused_writes": False,
        }
    )
    daemon = AdvisorDaemon(cfg, home_dir=str(home))
    try:
        resolved, wid = daemon._resolve_workspace(str(ws))
        sess = daemon.db.create_session(
            ag_session_id="ag-r19",
            workspace_id=wid,
            workspace_path=str(resolved),
        )
        env = SimpleNamespace(
            daemon=daemon,
            adv_id=sess["advisor_session_id"],
            ag_id="ag-r19",
        )
        yield env
    finally:
        try:
            daemon.loop_orchestrator.shutdown()
        except Exception:
            pass
        try:
            daemon.db.close()
        except Exception:
            pass


def test_r19_overlay_mark_read_snapshot_and_fail_closed(r19_env: SimpleNamespace) -> None:
    daemon = r19_env.daemon
    adv_id = r19_env.adv_id
    ag_id = r19_env.ag_id

    init0 = daemon.build_overlay_init_message(advisor_session_id=adv_id)
    assert init0["unread_state"] == {
        "advisor_session_id": adv_id,
        "last_read_event_seq": 0,
        "marked_at": None,
    }

    ack = daemon._handle_overlay_command(
        {
            "type": "overlay_mark_read",
            "advisor_session_id": adv_id,
            "ag_session_id": ag_id,
            "up_to_event_seq": 42,
        },
        "overlay_mark_read",
    )
    assert ack["ok"] is True
    assert ack["command"] == "overlay_mark_read"
    assert ack["advisor_session_id"] == adv_id
    assert ack["ag_session_id"] == ag_id
    assert ack["unread_count"] == 0
    assert ack["last_read_event_seq"] == 42
    snap = daemon._overlay_unread_snapshot(adv_id)
    assert snap["last_read_event_seq"] == 42
    assert isinstance(snap["marked_at"], str) and snap["marked_at"]

    init1 = daemon.build_overlay_init_message(advisor_session_id=adv_id)
    assert init1["unread_state"]["last_read_event_seq"] == 42
    assert init1["unread_state"]["marked_at"] == snap["marked_at"]

    # Invalid sequence values fall back to zero.
    for bad in (-1, True, "99", None):
        ack_bad = daemon._handle_overlay_command(
            {
                "type": "overlay_mark_read",
                "advisor_session_id": adv_id,
                "ag_session_id": ag_id,
                "up_to_event_seq": bad,
            },
            "overlay_mark_read",
        )
        assert ack_bad["ok"] is True
        assert ack_bad["last_read_event_seq"] == 0
        assert daemon._overlay_unread_snapshot(adv_id)["last_read_event_seq"] == 0

    # An unbound overlay WS connection must fail closed and not mutate marks.
    before = daemon._overlay_unread_snapshot(adv_id)
    unbound = daemon._handle_overlay_command(
        {"type": "overlay_mark_read", "up_to_event_seq": 7},
        "overlay_mark_read",
        sub_id=999999,
    )
    assert unbound["ok"] is False
    assert unbound["error"] == "SESSION_UNBOUND"
    assert daemon._overlay_unread_snapshot(adv_id) == before
    assert daemon._overlay_unread_marks.get(adv_id) == {
        "last_read_event_seq": 0,
        "marked_at": before["marked_at"],
    }


def test_r19_source_markers_present() -> None:
    root = Path(__file__).resolve().parent.parent
    main_py = (root / "daemon" / "main.py").read_text(encoding="utf-8")
    for needle in (
        "overlay_mark_read",
        "overlay_unread_update",
        "_overlay_unread_snapshot",
        '"unread_state": self._overlay_unread_snapshot',
    ):
        assert needle in main_py
    loader = (root / "daemon" / "static" / "overlay" / "loader.js").read_text(encoding="utf-8")
    assert "ensureOverlayAlive" in loader
    assert "setInterval(ensureOverlayAlive, 2500)" in loader
