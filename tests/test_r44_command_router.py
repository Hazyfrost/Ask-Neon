"""R44: Gemini-as-lead command router and DB storage tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon.command_router import CommandRouter, LeadCommandError
from daemon.config import AdvisorConfig
from daemon.db import Database, utc_now_iso


class FakeFactGate:
    def __init__(self, blocked: bool = True) -> None:
        self.blocked = blocked

    def is_blocked(self, workspace_id: str, advisor_session_id: str) -> bool:
        return self.blocked


class FakeKillSwitch:
    def __init__(self, paused: bool = True) -> None:
        self.paused = paused

    def is_paused(self) -> bool:
        return self.paused


@pytest.fixture()
def env(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db_path = tmp_path / "advisor.sqlite3"
    cfg = AdvisorConfig.model_validate({
        "allowed_workspaces": [str(ws)],
        "db_path": str(db_path),
        "r44_gemini_lead_enabled": True,
    })
    db = Database(db_path)
    ws_id = cfg.workspace_id_for(ws)
    binding = {
        "advisor_session_id": "adv_1",
        "ag_session_id": "ag_1",
        "session_nonce": "nonce123",
        "workspace_id": ws_id,
        "gemini_chat_id": "chat_abc",
    }
    db.create_session(
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        session_nonce="nonce123",
        gemini_chat_id="chat_abc",
        collab_mode="gemini_lead",
    )
    router = CommandRouter(db, cfg)
    yield SimpleNamespace(
        tmp_path=tmp_path, ws=ws, ws_id=ws_id, cfg=cfg, db=db,
        binding=binding, router=router,
    )
    db.close()


def _body(env, command_kind: str, **extra):
    body = dict(env.binding)
    body["command_kind"] = command_kind
    body.update(extra)
    return body


def _err(exc_info, code: str, status_code: int) -> LeadCommandError:
    err = exc_info.value
    assert isinstance(err, LeadCommandError)
    assert err.code == code
    assert err.status_code == status_code
    return err


def _t1_payload(**extra):
    data = {
        "allowed_files": ["daemon/db.py"],
        "expected_base_hash": "base123",
        "verify_cmd_id": "pytest_targeted",
    }
    data.update(extra)
    return data


def test_submit_t0_inspect_queued_and_idempotent(env):
    body = _body(env, "inspect_and_report", client_cmd_id="c1", target="daemon/db.py")
    view = env.router.submit_command(body)
    assert view["ok"] is True
    assert view["status"] == "QUEUED"
    assert view["permission_tier"] == "T0"
    assert view["auth_source"] == "remote_mcp"
    assert view["payload"]["target"] == "daemon/db.py"
    cid = view["command_id"]
    events = env.db.list_lead_command_events(cid)
    assert [e["to_status"] for e in events] == ["RECEIVED", "CLASSIFIED", "QUEUED"]
    assert events[0]["from_status"] == ""
    assert len(env.db.list_lead_commands()) == 1

    again = env.router.submit_command(body)
    assert again["command_id"] == cid
    assert again["deduplicated"] is True
    assert len(env.db.list_lead_commands()) == 1

    auto_body = _body(env, "inspect_and_report", target="daemon/db.py")
    auto_view = env.router.submit_command(auto_body)
    assert auto_view["command_id"] != cid
    assert auto_view["deduplicated"] is False
    auto_again = env.router.submit_command(dict(auto_body))
    assert auto_again["command_id"] == auto_view["command_id"]
    assert auto_again["deduplicated"] is True
    assert len(env.db.list_lead_commands()) == 2

    other = env.router.submit_command(_body(env, "inspect_and_report", target="daemon/config.py"))
    assert other["command_id"] not in (cid, auto_view["command_id"])
    assert other["deduplicated"] is False
    assert len(env.db.list_lead_commands()) == 3


def test_disabled_and_binding_errors(env, tmp_path: Path):
    disabled = env.cfg.model_copy(update={"r44_gemini_lead_enabled": False})
    with pytest.raises(LeadCommandError) as exc:
        CommandRouter(env.db, disabled).submit_command(_body(env, "inspect_and_report"))
    _err(exc, "GEMINI_LEAD_DISABLED", 403)

    for field, bad in (
        ("session_nonce", "wrong_nonce"),
        ("ag_session_id", "ag_wrong"),
        ("gemini_chat_id", "chat_wrong"),
        ("workspace_id", "ws_wrong"),
    ):
        with pytest.raises(LeadCommandError) as exc:
            env.router.submit_command(_body(env, "inspect_and_report", **{field: bad}))
        _err(exc, "SESSION_BINDING_MISMATCH", 409)

    other_root = tmp_path / "other"
    other_root.mkdir()
    restricted = env.cfg.model_copy(update={"allowed_workspaces": [str(other_root)]})
    with pytest.raises(LeadCommandError) as exc:
        CommandRouter(env.db, restricted).submit_command(_body(env, "inspect_and_report"))
    _err(exc, "WORKSPACE_NOT_ALLOWED", 403)


def test_fact_gate_blocks(env):
    router = CommandRouter(env.db, env.cfg, fact_gate=FakeFactGate(True))
    with pytest.raises(LeadCommandError) as exc:
        router.submit_command(_body(env, "inspect_and_report"))
    _err(exc, "FACT_CORRECTION_BLOCKED", 409)


def test_t3_forbidden_rejected_and_audited(env):
    bad_cases = [
        _body(env, "apply_atomic_ticket", allowed_files=["daemon/redactor.py"]),
        _body(env, "run_verify", verify_cmd_id="raw_shell"),
        _body(env, "inspect_and_report", shell="rm -rf /"),
        _body(env, "inspect_and_report", note="please git commit this"),
        _body(env, "update_memory_doc", path="daemon/main.py", kind="idea"),
    ]
    for body in bad_cases:
        with pytest.raises(LeadCommandError) as exc:
            env.router.submit_command(body)
        _err(exc, "COMMAND_FORBIDDEN", 403)

    rows = env.db.list_lead_commands(status="REJECTED")
    assert len(rows) == len(bad_cases)
    assert all(r["error_code"] == "COMMAND_FORBIDDEN" for r in rows)
    logs = env.db._fetchall(
        "SELECT * FROM process_logs WHERE workspace_id = ? AND log_type = 'auth_event'",
        (env.ws_id,),
    )
    assert len(logs) >= len(bad_cases)
    assert any("R44 forbidden command rejected" in str(r["title"]) for r in logs)


def test_t2_requires_local_confirmation(env):
    cases = [
        _body(env, "apply_atomic_ticket", client_cmd_id="t2_files", **_t1_payload(
            allowed_files=["a.py", "b.py", "c.py", "d.py"],
        )),
        _body(env, "apply_atomic_ticket", client_cmd_id="t2_cfg", **_t1_payload(
            allowed_files=["package.json"],
        )),
        _body(env, "start_deep_loop", client_cmd_id="t2_loop", root_goal="do work"),
    ]
    views = []
    for body in cases:
        view = env.router.submit_command(body)
        assert view["status"] == "PENDING_USER_APPROVAL"
        views.append(view)
    assert env.db.list_lead_commands(status="QUEUED") == []

    cid = views[0]["command_id"]
    with pytest.raises(LeadCommandError) as exc:
        env.router.confirm_command(cid, user_confirmed=False)
    _err(exc, "USER_CONFIRMATION_REQUIRED", 400)

    confirmed = env.router.confirm_command(cid, user_confirmed=True, actor="local_ui")
    assert confirmed["status"] == "QUEUED"
    assert confirmed["user_confirmed"] is True
    assert confirmed["auth_source"] == "local_user_confirmed"

    rejected = env.router.reject_command(views[1]["command_id"], actor="local_ui", reason="no")
    assert rejected["status"] == "REJECTED"
    assert rejected["error_code"] == "USER_REJECTED"


def test_t1_default_pending_and_auto_with_limit(env, tmp_path: Path):
    body = _body(env, "apply_atomic_ticket", client_cmd_id="t1_default", **_t1_payload())
    view = env.router.submit_command(body)
    assert view["permission_tier"] == "T1"
    assert view["status"] == "PENDING_USER_APPROVAL"

    auto_cfg = env.cfg.model_copy(update={
        "r44_allow_t1_with_session_auth": True,
        "r44_t1_max_consecutive_auto": 2,
    })
    router = CommandRouter(env.db, auto_cfg)
    statuses = []
    for i in range(3):
        out = router.submit_command(
            _body(env, "apply_atomic_ticket", client_cmd_id=f"t1_auto_{i}", **_t1_payload())
        )
        statuses.append(out["status"])
    assert statuses == ["QUEUED", "QUEUED", "PENDING_USER_APPROVAL"]


def test_remote_cannot_forge_confirmation(env):
    with pytest.raises(LeadCommandError) as exc:
        env.router.submit_command(_body(env, "inspect_and_report", user_confirmed=True))
    _err(exc, "COMMAND_FORBIDDEN", 403)
    with pytest.raises(LeadCommandError) as exc:
        env.router.submit_command(_body(env, "inspect_and_report", force=True))
    _err(exc, "COMMAND_FORBIDDEN", 403)
    assert env.db.list_lead_commands() == []


def test_pause_takeover_kill_switch(env):
    assert env.router.set_paused(True) == {"ok": True, "paused": True, "control_owner": "gemini"}
    assert env.router.is_paused() is True
    queued = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="paused_1"))
    assert queued["status"] == "QUEUED"
    assert queued["paused"] is True
    assert queued["notice"] == "LEAD_PAUSED"

    pending = env.router.submit_command(_body(env, "start_deep_loop", client_cmd_id="paused_2", root_goal="g"))
    assert pending["status"] == "PENDING_USER_APPROVAL"
    with pytest.raises(LeadCommandError) as exc:
        env.router.confirm_command(pending["command_id"], user_confirmed=True)
    _err(exc, "LEAD_PAUSED", 423)
    env.router.set_paused(False)

    assert env.router.takeover()["control_owner"] == "local_user"
    with pytest.raises(LeadCommandError) as exc:
        env.router.submit_command(_body(env, "update_memory_doc", client_cmd_id="takeover_write", kind="idea"))
    _err(exc, "USER_TAKEN_OVER", 423)
    still_ok = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="takeover_read"))
    assert still_ok["status"] == "QUEUED"

    with pytest.raises(LeadCommandError) as exc:
        env.router.handback("")
    _err(exc, "SNAPSHOT_HASH_REQUIRED", 400)
    assert env.router.handback("snap_x")["control_owner"] == "gemini"
    write_ok = env.router.submit_command(_body(env, "update_memory_doc", client_cmd_id="after_handback", kind="idea"))
    assert write_ok["status"] == "QUEUED"

    ks_router = CommandRouter(env.db, env.cfg, kill_switch=FakeKillSwitch(True))
    with pytest.raises(LeadCommandError) as exc:
        ks_router.submit_command(_body(env, "update_memory_doc", client_cmd_id="ks_write", kind="idea"))
    _err(exc, "PAUSED_WRITES", 423)
    ks_read = ks_router.submit_command(_body(env, "inspect_and_report", client_cmd_id="ks_read"))
    assert ks_read["status"] == "QUEUED"


def test_active_loop_blocks_writes(env):
    now = utc_now_iso()
    with env.db._lock, env.db._conn:
        env.db._conn.execute(
            "INSERT INTO loop_runs (loop_run_id, workspace_path, workspace_id, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ACTIVE', ?, ?)",
            ("loop_1", str(env.ws), env.ws_id, now, now),
        )
    with pytest.raises(LeadCommandError) as exc:
        env.router.submit_command(_body(env, "apply_atomic_ticket", client_cmd_id="loop_write", **_t1_payload()))
    err = _err(exc, "LOOP_ACTIVE_ROUTE_VIA_LOOP", 409)
    assert err.details["loop_run_id"] == "loop_1"
    read = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="loop_read"))
    assert read["status"] == "QUEUED"


def test_state_machine_and_receipt_truncation(env):
    view = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="sm_1"))
    cid = view["command_id"]
    assert env.router.mark_dispatched(cid)["status"] == "DISPATCHED"
    assert env.router.mark_running(cid)["status"] == "RUNNING"
    assert env.router.mark_verifying(cid)["status"] == "VERIFYING"
    completed = env.router.mark_completed(
        cid,
        result={"verify_summary": "x" * 5000, "changed_files": ["daemon/db.py"], "exit_code": 0},
    )
    assert completed["status"] == "COMPLETED"
    receipt = env.router.build_receipt(completed)
    assert len(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 1536
    assert receipt["status"] == "COMPLETED"
    assert receipt["ok"] is True

    fresh = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="sm_2"))
    with pytest.raises(LeadCommandError) as exc:
        env.router.mark_completed(fresh["command_id"])
    _err(exc, "INVALID_STATE_TRANSITION", 409)
    env.router.mark_dispatched(fresh["command_id"])
    env.router.mark_running(fresh["command_id"])
    assert env.router.mark_interrupted(fresh["command_id"], reason="daemon_restart")["status"] == "INTERRUPTED"


def test_db_events_and_listing(env):
    a = env.router.submit_command(_body(env, "inspect_and_report", client_cmd_id="list_a"))
    b = env.router.submit_command(_body(env, "start_deep_loop", client_cmd_id="list_b", root_goal="g"))
    assert len(env.db.list_lead_commands()) == 2
    assert [r["command_id"] for r in env.db.list_lead_commands(status="QUEUED")] == [a["command_id"]]
    assert [r["command_id"] for r in env.db.list_lead_commands(status="PENDING_USER_APPROVAL")] == [b["command_id"]]
    assert len(env.db.list_lead_commands(workspace_id=env.ws_id, advisor_session_id="adv_1")) == 2
    assert env.db.list_lead_commands(advisor_session_id="adv_other") == []
    assert env.db.list_lead_commands(limit=1)[0]["command_id"] == b["command_id"]

    events = env.db.list_lead_command_events(b["command_id"])
    ids = [e["event_id"] for e in events]
    assert ids == sorted(ids)
    assert [e["to_status"] for e in events] == ["RECEIVED", "CLASSIFIED", "PENDING_USER_APPROVAL"]
