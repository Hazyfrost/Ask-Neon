"""R44: execution bridge tests (channel selection, hub/local exec, timeout, verify)."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon.command_router import CommandRouter
from daemon.config import AdvisorConfig, compute_workspace_id
from daemon.db import Database
from daemon.subagent_hub_bridge import BridgeError, LeadExecutionBridge


@pytest.fixture()
def env(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hello", encoding="utf-8")
    db = Database(tmp_path / "db.sqlite3")
    cfg = AdvisorConfig.model_validate({
        "allowed_workspaces": [str(ws)],
        "r44_gemini_lead_enabled": True,
        "r43_session_memory_enabled": True,
        "r44_allow_t0_auto": True,
        "r44_execution_channel": "auto",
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
    router = CommandRouter(db, cfg)
    counter = {"n": 0}
    hub_calls: list[dict] = []
    probe_state = {"online": False}

    def fake_probe() -> bool:
        return probe_state["online"]

    def fake_hub(task: dict) -> dict:
        hub_calls.append(dict(task))
        return {
            "exit_code": 0,
            "stdout": "x" * 8000,
            "stderr": "",
            "changed_files": ["a.py"],
            "diff_stat": "+2/-1",
            "verify_summary": "10 passed",
        }

    unset = object()

    def make_bridge(config=None, probe=unset, dispatcher=None) -> LeadExecutionBridge:
        selected_probe = fake_probe if probe is unset else probe
        return LeadExecutionBridge(
            db,
            config or cfg,
            CommandRouter(db, config or cfg),
            hub_probe=selected_probe,
            hub_dispatcher=dispatcher if dispatcher is not None else fake_hub,
            hub_state_path=str(tmp_path / "hub-state.json"),
        )

    binding = {
        "advisor_session_id": "adv_1",
        "ag_session_id": "ag_1",
        "session_nonce": "nonce123",
        "workspace_id": ws_id,
        "gemini_chat_id": "chat1",
    }

    def submit(command_kind: str, *, source: str = "remote_mcp", **overrides) -> dict:
        counter["n"] += 1
        body = dict(binding)
        body["command_kind"] = command_kind
        body["client_cmd_id"] = overrides.pop("client_cmd_id", f"cc_{counter['n']}")
        body.update(overrides)
        return CommandRouter(db, cfg).submit_command(body, source=source)

    yield SimpleNamespace(
        tmp_path=tmp_path, ws=ws, ws_id=ws_id, cfg=cfg, db=db,
        router=router, probe_state=probe_state, fake_hub=fake_hub, hub_calls=hub_calls,
        make_bridge=make_bridge, submit=submit,
    )
    db.close()


def _receipt_bytes(receipt: dict) -> int:
    return len(json.dumps(receipt, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _hub_state(env, busy: bool) -> None:
    state = {
        "busyChannels": ["x"] if busy else [],
        "workers": [
            {"state": "IDLE", "inFlight": 0, "maxConcurrency": 1, "routable": True},
        ],
    }
    (env.tmp_path / "hub-state.json").write_text(json.dumps(state), encoding="utf-8")


def _exec_doc_text(env, doc_id: str) -> str:
    row = env.db.get_memory_doc(doc_id)
    assert row is not None
    assert row["kind"] == "exec"
    assert row["rel_path"].startswith(".agent/memory/")
    path = env.ws / row["rel_path"]
    assert path.is_file()
    return path.read_text(encoding="utf-8")


def test_channel_selection_auto_and_override(env):
    bridge = env.make_bridge(probe=None)
    _hub_state(env, busy=False)
    assert bridge.hub_online() is True
    assert bridge.choose_channel() == "subagent_hub"

    _hub_state(env, busy=True)
    assert bridge.hub_online() is False
    assert bridge.choose_channel() == "local_queue"

    local_cfg = env.cfg.model_copy(update={"r44_execution_channel": "local_queue"})
    assert env.make_bridge(config=local_cfg, probe=None).choose_channel() == "local_queue"

    hub_cfg = env.cfg.model_copy(update={"r44_execution_channel": "subagent_hub"})
    assert env.make_bridge(config=hub_cfg, probe=None).choose_channel() == "local_queue"

    probe_bridge = env.make_bridge(probe=lambda: True)
    assert probe_bridge.choose_channel() == "subagent_hub"


def test_hub_execute_persists_exec_doc_and_compact_receipt(env):
    env.probe_state["online"] = True
    bridge = env.make_bridge()
    view = env.submit("inspect_and_report", summary="inspect hub")
    cid = view["command_id"]
    row = env.db.get_lead_command(cid)
    assert row is not None and row["status"] == "QUEUED"

    receipt = bridge.execute_command(cid)
    assert receipt["status"] == "COMPLETED"
    assert receipt["ok"] is True
    assert _receipt_bytes(receipt) <= 1536
    doc_id = receipt.get("exec_memory_doc_id")
    assert doc_id

    row = env.db.get_lead_command(cid)
    assert row["exec_memory_doc_id"] == doc_id
    assert row["status"] == "COMPLETED"

    text = _exec_doc_text(env, doc_id)
    assert "x" * 1000 in text
    docs = env.db.list_memory_docs(workspace_id=env.ws_id)
    assert any(d["doc_id"] == doc_id and d["kind"] == "exec" for d in docs)
    assert len(env.hub_calls) == 1


def test_local_queue_pull_report_and_receipt(env):
    bridge = env.make_bridge(probe=lambda: False)
    view = env.submit("inspect_and_report", summary="inspect local")
    cid = view["command_id"]

    receipt = bridge.execute_command(cid)
    assert receipt["status"] == "QUEUED"
    assert env.db.get_lead_command(cid)["status"] == "QUEUED"

    pulled = bridge.pull_next(env.ws_id)
    assert pulled is not None
    assert pulled["command_id"] == cid
    assert pulled["status"] == "RUNNING"

    receipt2 = bridge.report_result(
        pulled["command_id"],
        {
            "exit_code": 0,
            "full_log": "y" * 6000,
            "verify_summary": "ok",
            "changed_files": ["b.py"],
        },
    )
    assert receipt2["status"] == "COMPLETED"
    assert _receipt_bytes(receipt2) <= 1536
    doc_id = receipt2.get("exec_memory_doc_id")
    assert doc_id
    text = _exec_doc_text(env, doc_id)
    assert "y" * 1000 in text


def test_timeout_kills_child_process(env):
    bridge = env.make_bridge(probe=lambda: False)

    t0 = time.monotonic()
    res = bridge.run_argv(
        [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(30)"],
        cwd=str(env.ws),
        timeout_s=0.5,
    )
    elapsed = time.monotonic() - t0
    assert res["timed_out"] is True
    assert elapsed < 6.0
    assert res["exit_code"] is not None

    ev = threading.Event()
    threading.Timer(0.2, ev.set).start()
    t1 = time.monotonic()
    res2 = bridge.run_argv(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(env.ws),
        timeout_s=10,
        cancel_event=ev,
    )
    elapsed2 = time.monotonic() - t1
    assert res2["cancelled"] is True
    assert elapsed2 < 3.0


def test_run_verify_whitelisted_and_unsafe_args(env):
    (env.ws / "mod.py").write_text("print('ok')\n", encoding="utf-8")
    bridge = env.make_bridge(probe=lambda: False)

    res = bridge.execute_verify_command("python_syntax", ["mod.py"], workspace_path=str(env.ws))
    assert res["exit_code"] == 0

    with pytest.raises((BridgeError, ValueError)) as exc:
        bridge.execute_verify_command(
            "python_syntax", ["mod.py; echo hi"], workspace_path=str(env.ws)
        )
    err = exc.value
    if isinstance(err, BridgeError):
        assert err.status_code == 400
        assert "VERIFY" in err.code


def test_builtin_inspect_and_update_memory_doc(env):
    (env.ws / "note.txt").write_text("note body", encoding="utf-8")
    bridge = env.make_bridge(probe=lambda: False)
    run_builtin = lambda row, channel, ev: bridge._run_builtin(row, channel=channel, cancel_event=ev)

    view = env.submit("inspect_and_report", summary="inspect builtin")
    receipt = bridge.execute_command(view["command_id"], executor=run_builtin)
    assert receipt["status"] == "COMPLETED"
    doc_id = receipt.get("exec_memory_doc_id")
    assert doc_id
    text = _exec_doc_text(env, doc_id)
    assert "note.txt" in text or "git" in text.lower()

    mem_view = env.submit(
        "update_memory_doc",
        kind="idea",
        title="T",
        summary="S",
        body="idea body",
    )
    assert mem_view["status"] == "QUEUED"
    mem_receipt = bridge.execute_command(mem_view["command_id"], executor=run_builtin)
    assert mem_receipt["status"] == "COMPLETED"
    assert re.search(r"S\d+-\d+", str(mem_receipt.get("verify_summary") or ""))
    docs = env.db.list_memory_docs(workspace_id=env.ws_id)
    idea_docs = [d for d in docs if d["kind"] == "idea"]
    assert idea_docs
    assert any(re.fullmatch(r"S\d+-\d+", d["doc_id"]) for d in idea_docs)


def test_executor_timeout_cancel_failure_statuses(env):
    bridge = env.make_bridge(probe=lambda: False)
    cases = [
        ({"timed_out": True}, "TIMED_OUT", "COMMAND_TIMEOUT"),
        ({"cancelled": True}, "CANCELLED", None),
        ({"exit_code": 2, "stdout": "bad"}, "FAILED", "EXECUTION_FAILED"),
        (
            {"exit_code": 1, "error_code": "HUB_DISPATCH_FAILED", "stderr": "x"},
            "FAILED",
            "HUB_DISPATCH_FAILED",
        ),
    ]
    for payload, expected_status, expected_error in cases:
        view = env.submit("inspect_and_report", summary=f"case {expected_status}")
        cid = view["command_id"]
        receipt = bridge.execute_command(cid, executor=lambda row, channel, ev, p=payload: p)
        assert receipt["status"] == expected_status
        if expected_error is not None:
            assert receipt["error_code"] == expected_error
        assert _receipt_bytes(receipt) <= 1536


def test_reconcile_interrupted_and_emergency_stop(env):
    bridge = env.make_bridge(probe=lambda: False)
    first = env.submit("inspect_and_report", summary="first")["command_id"]
    second = env.submit("inspect_and_report", summary="second")["command_id"]

    env.db.update_lead_command(first, status="RUNNING")
    result = bridge.reconcile_interrupted()
    assert result["interrupted"] >= 1
    row1 = env.db.get_lead_command(first)
    assert row1["status"] == "INTERRUPTED"
    assert row1["error_code"] == "DAEMON_RESTART_INTERRUPTED"
    row2 = env.db.get_lead_command(second)
    assert row2["status"] == "QUEUED"

    cancelled = bridge.cancel_all("KILL_SWITCH")
    assert cancelled["ok"] is True
    row2 = env.db.get_lead_command(second)
    assert row2["status"] == "CANCELLED"
    assert row2["error_code"] == "KILL_SWITCH"

    ev = bridge._register_cancel("test-active")
    res = bridge.cancel_all("KILL_SWITCH")
    assert res["signalled_active"] >= 1
    assert ev.is_set()
    bridge._unregister_cancel("test-active")

    class FakeKillSwitch:
        def is_paused(self) -> bool:
            return True

    calls: list[str] = []

    def recording_executor(row, channel, ev):
        calls.append(row["command_id"])
        return {"exit_code": 0, "stdout": "should not run"}

    fresh = env.submit("inspect_and_report", summary="fresh")["command_id"]
    ks_bridge = LeadExecutionBridge(
        env.db,
        env.cfg,
        CommandRouter(env.db, env.cfg),
        hub_probe=lambda: False,
        hub_dispatcher=env.fake_hub,
        hub_state_path=str(env.tmp_path / "hub-state.json"),
        kill_switch=FakeKillSwitch(),
    )
    receipt = ks_bridge.execute_command(fresh, executor=recording_executor)
    assert receipt["status"] == "QUEUED"
    assert calls == []
    assert env.db.get_lead_command(fresh)["status"] == "QUEUED"


def test_r41_preferences_untouched(env):
    with env.db._lock, env.db._conn:
        env.db._conn.execute(
            "UPDATE sessions SET preferred_model = ?, preferred_thinking = ? "
            "WHERE advisor_session_id = ?",
            ("m1", "high", "adv_1"),
        )
    session = env.db.get_session("adv_1")
    assert session["preferred_model"] == "m1"
    assert session["preferred_thinking"] == "high"

    bridge = env.make_bridge(probe=lambda: False)
    view = env.submit("inspect_and_report", summary="prefs")
    receipt = bridge.execute_command(
        view["command_id"], executor=lambda row, channel, ev: {"exit_code": 0, "stdout": "ok"}
    )
    assert receipt["status"] == "COMPLETED"

    session = env.db.get_session("adv_1")
    assert session["preferred_model"] == "m1"
    assert session["preferred_thinking"] == "high"


def test_process_pending_routes_hub_and_skips_local(env):
    env.probe_state["online"] = False
    bridge = env.make_bridge()
    first = env.submit("inspect_and_report", summary="pending1")["command_id"]
    second = env.submit("inspect_and_report", summary="pending2")["command_id"]

    receipts = bridge.process_pending(workspace_id=env.ws_id)
    assert receipts == []
    assert env.db.get_lead_command(first)["status"] == "QUEUED"
    assert env.db.get_lead_command(second)["status"] == "QUEUED"

    env.probe_state["online"] = True
    dispatcher_calls: list[dict] = []

    def dispatcher(task: dict) -> dict:
        dispatcher_calls.append(dict(task))
        return {"exit_code": 0, "stdout": "ok", "stderr": "", "verify_summary": "ok"}

    hub_bridge = env.make_bridge(dispatcher=dispatcher)
    receipts = hub_bridge.process_pending(workspace_id=env.ws_id)
    assert len(receipts) == 2
    assert all(r["status"] == "COMPLETED" for r in receipts)
    assert all(_receipt_bytes(r) <= 1536 for r in receipts)
    assert len(dispatcher_calls) == 2
