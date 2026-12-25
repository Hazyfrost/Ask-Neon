"""R44: local lead API, routes and overlay control hook tests."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon.config import AdvisorConfig, compute_workspace_id
from daemon.db import Database
from daemon.lead_api import LeadApiError, handle_lead_request


class FakeKillSwitch:
    def __init__(self, paused: bool = False) -> None:
        self.paused = bool(paused)

    def is_paused(self) -> bool:
        return self.paused

    def set_paused(self, paused: bool) -> bool:
        self.paused = bool(paused)
        return self.paused


@pytest.fixture()
def env(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db_path = tmp_path / "advisor.sqlite3"
    db = Database(db_path)
    cfg = AdvisorConfig.model_validate({
        "allowed_workspaces": [str(ws)],
        "db_path": str(db_path),
        "r44_gemini_lead_enabled": True,
        "r43_session_memory_enabled": True,
        "r44_allow_t0_auto": True,
        "r44_execution_channel": "local_queue",
        "r44_receipt_max_bytes": 1536,
    })
    ws_id = compute_workspace_id(ws)
    db.create_session(
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        session_nonce="nonce123",
        gemini_chat_id="chat1",
        collab_mode="gemini_lead",
    )
    kill = FakeKillSwitch(False)
    paused_calls: list[bool] = []

    def set_paused_writes(paused: bool) -> bool:
        paused_calls.append(bool(paused))
        kill.set_paused(bool(paused))
        return bool(paused)

    daemon = SimpleNamespace(
        db=db,
        config=cfg,
        kill_switch=kill,
        op_lock=threading.Lock(),
        loop_orchestrator=None,
        fact_gate=None,
        set_paused_writes=set_paused_writes,
    )
    binding = {
        "advisor_session_id": "adv_1",
        "ag_session_id": "ag_1",
        "session_nonce": "nonce123",
        "workspace_id": ws_id,
        "gemini_chat_id": "chat1",
    }
    yield SimpleNamespace(
        tmp_path=tmp_path,
        ws=ws,
        ws_id=ws_id,
        cfg=cfg,
        db=db,
        kill=kill,
        paused_calls=paused_calls,
        daemon=daemon,
        binding=binding,
    )
    db.close()


def _compact_bytes(payload: dict) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _dispatch(
    env,
    command_kind: str,
    client_cmd_id: str,
    *,
    local_ui: bool = True,
    **extra,
) -> dict:
    body = dict(env.binding)
    body["command_kind"] = command_kind
    body["client_cmd_id"] = client_cmd_id
    body.update(extra)
    return handle_lead_request(env.daemon, body, local_ui=local_ui)


def test_runtime_cached_and_reconciles_interrupted(env):
    env.db.create_lead_command(
        command_id="lc_seed",
        idempotency_key="idem_seed",
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        session_nonce="nonce123",
        workspace_id=env.ws_id,
        gemini_chat_id="chat1",
        command_kind="inspect_and_report",
        permission_tier="T0",
        status="DISPATCHED",
        payload={"target": "daemon/db.py"},
    )
    env.db.update_lead_command("lc_seed", status="RUNNING")

    first = handle_lead_request(env.daemon, {"action": "list"}, local_ui=True)
    router_id = id(env.daemon._r44_router)
    bridge_id = id(env.daemon._r44_bridge)
    assert first["ok"] is True
    row = env.db.get_lead_command("lc_seed")
    assert row["status"] == "INTERRUPTED"
    events_after_first = env.db.list_lead_command_events("lc_seed")

    second = handle_lead_request(env.daemon, {"action": "list"}, local_ui=True)
    assert id(env.daemon._r44_router) == router_id
    assert id(env.daemon._r44_bridge) == bridge_id
    assert second["ok"] is True
    assert env.db.get_lead_command("lc_seed")["status"] == "INTERRUPTED"
    assert len(env.db.list_lead_command_events("lc_seed")) == len(events_after_first)


def test_dispatch_compact_receipt_and_remote_guards(env):
    receipt = _dispatch(
        env,
        "inspect_and_report",
        "cc_t0",
        local_ui=False,
        summary="inspect db",
        payload={"target": "daemon/db.py"},
    )
    assert receipt["ok"] is True
    assert receipt["status"] == "QUEUED"
    assert receipt["permission_tier"] == "T0"
    assert _compact_bytes(receipt) <= 1536

    spoof_body = dict(env.binding)
    spoof_body["command_kind"] = "inspect_and_report"
    spoof_body["client_cmd_id"] = "cc_spoof"
    spoof_body["user_confirmed"] = True
    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(env.daemon, spoof_body, local_ui=False)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "COMMAND_FORBIDDEN"

    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(
            env.daemon,
            {"action": "confirm", "command_id": "lc_x", "user_confirmed": True},
            local_ui=False,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "LOCAL_UI_REQUIRED"

    pending = _dispatch(
        env,
        "start_deep_loop",
        "cc_loop",
        local_ui=True,
        payload={"root_goal": "finish r44"},
    )
    assert pending["status"] == "PENDING_USER_APPROVAL"
    assert pending["permission_tier"] == "T2"
    confirmed = handle_lead_request(
        env.daemon,
        {"action": "confirm", "user_confirmed": True},
        local_ui=True,
        command_id=pending["command_id"],
    )
    assert confirmed["status"] == "QUEUED"
    assert confirmed["user_confirmed"] is True
    row = env.db.get_lead_command(pending["command_id"])
    assert row["user_confirmed"] == 1


def test_local_report_and_pull_next(env):
    view = _dispatch(
        env,
        "inspect_and_report",
        "cc_worker",
        local_ui=True,
        payload={"target": "daemon/db.py"},
    )
    cid = view["command_id"]
    assert view["status"] == "QUEUED"

    pulled = handle_lead_request(
        env.daemon, {"action": "pull_next", "workspace_id": env.ws_id}, local_ui=True
    )
    assert pulled["ok"] is True
    assert pulled["command"]["command_id"] == cid
    assert pulled["command"]["status"] == "RUNNING"

    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(
            env.daemon,
            {"action": "report", "command_id": cid, "exit_code": 0},
            local_ui=False,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "LOCAL_UI_REQUIRED"

    long_log = "line-log-" + ("x" * 5000)
    receipt = handle_lead_request(
        env.daemon,
        {
            "action": "report",
            "command_id": cid,
            "report": {
                "exit_code": 0,
                "full_log": long_log,
                "verify_summary": "ok " + ("y" * 2000),
                "changed_files": ["daemon/db.py"],
                "diff_stat": "+1/-1",
                "post_snapshot_hash": "snap_after",
            },
        },
        local_ui=True,
    )
    assert receipt["status"] == "COMPLETED"
    assert _compact_bytes(receipt) <= 1536
    doc_id = receipt["exec_memory_doc_id"]
    assert doc_id
    doc = env.db.get_memory_doc(doc_id)
    assert doc is not None
    assert doc["kind"] == "exec"


def test_control_endpoints_pause_resume_takeover_handback_stop(env):
    res = handle_lead_request(env.daemon, {"action": "pause"}, local_ui=True)
    assert res["paused"] is True
    res = handle_lead_request(env.daemon, {"action": "resume"}, local_ui=True)
    assert res["paused"] is False

    res = handle_lead_request(env.daemon, {"action": "takeover"}, local_ui=True)
    assert res["control_owner"] == "local_user"
    with pytest.raises(LeadApiError) as exc_info:
        _dispatch(
            env,
            "update_memory_doc",
            "cc_takeover_write",
            local_ui=True,
            payload={"kind": "idea", "title": "blocked", "body": "blocked"},
        )
    assert exc_info.value.status_code == 423
    assert exc_info.value.code == "USER_TAKEN_OVER"

    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(env.daemon, {"action": "handback"}, local_ui=True)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "SNAPSHOT_HASH_REQUIRED"

    res = handle_lead_request(
        env.daemon, {"action": "handback", "snapshot_hash": "snap1"}, local_ui=True
    )
    assert res["control_owner"] == "gemini"

    queued = _dispatch(
        env,
        "inspect_and_report",
        "cc_stop_queue",
        local_ui=True,
        payload={"target": "daemon/db.py"},
    )
    assert queued["status"] == "QUEUED"

    res = handle_lead_request(env.daemon, {"action": "stop"}, local_ui=True)
    assert res["ok"] is True
    assert res["paused_writes"] is True
    assert env.kill.is_paused() is True
    assert env.paused_calls and env.paused_calls[-1] is True
    row = env.db.get_lead_command(queued["command_id"])
    assert row["status"] == "CANCELLED"
    assert row["error_code"] == "KILL_SWITCH"


def test_get_and_list_parse_json(env):
    view = _dispatch(
        env,
        "inspect_and_report",
        "cc_parse",
        local_ui=True,
        payload={"target": "daemon/db.py"},
    )
    cid = view["command_id"]

    got = handle_lead_request(env.daemon, {"action": "get"}, local_ui=True, command_id=cid)
    assert got["ok"] is True
    assert isinstance(got["command"]["payload"], dict)
    assert isinstance(got["command"]["result"], dict)
    assert "payload_json" not in got["command"]
    assert "result_json" not in got["command"]
    assert got["events"]
    assert isinstance(got["events"][0]["detail"], dict)
    assert "detail_json" not in got["events"][0]
    assert got["receipt"]["command_id"] == cid

    listed = handle_lead_request(env.daemon, {"action": "list"}, local_ui=True)
    assert listed["ok"] is True
    assert any(c["command_id"] == cid for c in listed["commands"])
    assert set(listed["control"]) >= {"paused", "control_owner", "paused_writes"}

    remote = handle_lead_request(
        env.daemon, {"action": "get"}, local_ui=False, command_id=cid
    )
    assert remote["ok"] is True
    assert "receipt" in remote
    assert "command" not in remote

    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(
            env.daemon, {"action": "get"}, local_ui=True, command_id="lc_missing"
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "COMMAND_NOT_FOUND"

    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(env.daemon, {"action": "bogus"}, local_ui=True)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_ACTION"


@pytest.mark.parametrize(
    "body",
    [
        {"action": "pause"},
        {"action": "resume"},
        {"action": "takeover"},
        {"action": "handback", "snapshot_hash": "snap1"},
        {"action": "stop"},
        {"action": "confirm", "command_id": "lc_x", "user_confirmed": True},
        {"action": "reject", "command_id": "lc_x"},
        {"action": "report", "command_id": "lc_x"},
        {"action": "pull_next", "workspace_id": "x"},
    ],
)
def test_control_requires_local_ui(env, body):
    with pytest.raises(LeadApiError) as exc_info:
        handle_lead_request(env.daemon, body, local_ui=False)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "LOCAL_UI_REQUIRED"
