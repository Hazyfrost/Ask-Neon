"""Tests for bidirectional Antigravity <-> Gemini RelayBus (no local browser login required)."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.advisor_lead import AdvisorLeadManager
from daemon.config import AdvisorConfig, compute_hub_workspace_id
from daemon.db import Database
from daemon.directive_store import DirectiveStore
from daemon.main import AdvisorDaemon
from daemon.relay_bus import RelayBus


class _FakeKillSwitch:
    def is_paused(self) -> bool:
        return False


def _make_bus_daemon(tmp_path: Path) -> tuple[AdvisorDaemon, Path, str]:
    ws = tmp_path / "repo"
    ws.mkdir()
    cfg = AdvisorConfig(allowed_workspaces=[str(ws)], db_path=str(tmp_path / "adv.sqlite3"))
    db = Database(cfg.db_path)
    bus = RelayBus(db)
    d = AdvisorDaemon.__new__(AdvisorDaemon)
    d.config = cfg
    d.db = db
    d.relay_bus = bus
    d.directive_store = DirectiveStore(db)
    d.kill_switch = _FakeKillSwitch()
    d._overlay_publish = lambda *a, **kw: None  # type: ignore[method-assign]
    return d, ws, compute_hub_workspace_id(ws)


def test_bidirectional_upload_longpoll_and_secret_redaction(tmp_path: Path) -> None:
    d, ws, ws_id = _make_bus_daemon(tmp_path)

    # 1. Gemini starts long-polling waiting for Antigravity to upload a message
    gemini_result: dict[str, object] = {}

    def _gemini_waiter() -> None:
        t0 = time.monotonic()
        gemini_result["resp"] = d.handle_advisor_relay_op(
            {"action": "wait", "since_seq": 0, "wait_ms": 5000, "workspace_path": str(ws)},
            default_sender="gemini",
            default_recipient="antigravity",
        )
        gemini_result["elapsed"] = time.monotonic() - t0

    t = threading.Thread(target=_gemini_waiter)
    t.start()
    time.sleep(0.1)

    # 2. Antigravity locally uploads a message (with an accidental secret that must be redacted)
    sent = d.handle_advisor_relay_op(
        {
            "action": "send",
            "title": "Build finished",
            "body": "All tests green! accidental sk-0123456789abcdef0123456789abcdef",
            "workspace_path": str(ws),
        },
        default_sender="antigravity",
        default_recipient="gemini",
    )
    assert sent["ok"] is True
    assert "sk-0123456789abcdef" not in sent["message"]["body"]

    t.join(timeout=3.0)
    assert float(gemini_result["elapsed"]) < 2.0
    g_resp = gemini_result["resp"]
    assert isinstance(g_resp, dict)
    assert g_resp["ok"] is True
    assert g_resp["count"] == 1
    msg = g_resp["messages"][0]
    assert msg["sender"] == "antigravity"
    assert msg["recipient"] == "gemini"
    assert msg["workspace_id"] == ws_id
    assert "sk-0123456789abcdef" not in msg["body"]

    # 3. Gemini acknowledges and sends a reply back to Antigravity
    ack = d.handle_advisor_relay_op({"action": "ack", "message_ids": [msg["message_id"]]})
    assert ack["acked"] == 1

    reply = d.handle_advisor_relay_op(
        {
            "action": "send",
            "body": "Great, proceed to step 2.",
            "reply_to": msg["message_id"],
            "workspace_path": str(ws),
        },
        default_sender="gemini",
        default_recipient="antigravity",
    )
    assert reply["ok"] is True
    assert reply["message"]["sender"] == "gemini"
    assert reply["message"]["recipient"] == "antigravity"

    # 4. Antigravity polls its inbox and receives Gemini's reply
    ag_inbox = d.handle_advisor_relay_op(
        {"action": "poll", "unacked_only": True, "workspace_path": str(ws)},
        default_sender="antigravity",
        default_recipient="gemini",
    )
    assert ag_inbox["count"] == 1
    assert ag_inbox["messages"][0]["body"] == "Great, proceed to step 2."
    assert ag_inbox["messages"][0]["reply_to"] == msg["message_id"]


def test_directive_report_auto_mirrors_to_relay_bus(tmp_path: Path) -> None:
    d, ws, ws_id = _make_bus_daemon(tmp_path)
    d.db.create_session(
        advisor_session_id="adv_r1",
        ag_session_id="ag_r1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        session_nonce="n1",
    )
    d.directive_store.upsert_lead_session(
        "adv_r1",
        ag_session_id="ag_r1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        previous_architecture={},
        allowed_session_ids=["ag_r1"],
        hub_connected=True,
    )
    mgr = AdvisorLeadManager(d)
    row = d.directive_store.propose_directive(
        workspace_path=str(ws),
        workspace_id=ws_id,
        objective="Check relay mirror",
        advisor_session_id="adv_r1",
        ag_session_id="ag_r1",
    )
    did = str(row["directive_id"])
    d.directive_store.confirm_directive(did)
    d.directive_store.claim_directive(did, workspace_id=ws_id, allowed_ag_session_ids={"ag_r1"})

    mgr.report_directive(did, status="COMPLETED", summary="Mirrored report ok", modified_paths=["a.py"])

    g_poll = d.relay_bus.poll(recipient="gemini", unacked_only=True)
    assert g_poll["count"] == 1
    assert g_poll["messages"][0]["kind"] == "report"
    assert "Mirrored report ok" in g_poll["messages"][0]["body"]
