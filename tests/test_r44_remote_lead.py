from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402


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
                "r44_gemini_lead_enabled": enabled,
                "r43_session_memory_enabled": True,
                "r44_execution_channel": "local_queue",
            }
        )
        self.db = Database(self.config.db_path)
        self.op_lock = threading.RLock()
        self.kill_switch = _KillSwitch()
        self.logs: list[tuple[str, object]] = []

    def log(self, workspace_id, log_type, title, detail=None, **kwargs) -> None:  # noqa: ANN001
        self.logs.append((title, detail))
        try:
            self.db.add_log(
                workspace_id=str(workspace_id or "workspace_unknown"),
                log_type=log_type,
                title=str(title),
                detail=detail,
                duration_ms=int(kwargs.get("duration_ms") or 0),
            )
        except Exception:
            pass


def _setup_daemon(tmp_path: Path, *, enabled: bool = True) -> _StubDaemon:
    d = _StubDaemon(tmp_path, enabled=enabled)
    ws_id = d.config.workspace_id_for(d.workspace)
    d.db.create_session(
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        workspace_id=ws_id,
        workspace_path=str(d.workspace),
        session_nonce="nonce123",
        gemini_chat_id="chat_abc",
        collab_mode="gemini_lead",
    )
    return d


def test_remote_dispatch_t0_receipt_and_status_list(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    res = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="r1",
        target="daemon/db.py",
    )
    assert res["ok"] is True, res
    assert res["status"] == "QUEUED", res
    command_id = res["command_id"]
    assert command_id
    compact = json.dumps(res, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(compact) <= 1536

    status_res = remote.lead_command_op(
        "status", ws, advisor_session_id="adv_1", command_id=command_id
    )
    assert status_res["ok"] is True, status_res
    assert status_res["receipt"]["status"] == "QUEUED"

    list_res = remote.lead_command_op("list", ws, advisor_session_id="adv_1")
    assert list_res["ok"] is True, list_res
    assert list_res["count"] == 1
    assert list_res["commands"][0]["command_id"] == command_id

    events_res = remote.lead_command_op("events", ws, command_id=command_id)
    assert events_res["ok"] is True, events_res
    to_statuses = [ev["to_status"] for ev in events_res["events"]]
    assert "RECEIVED" in to_statuses
    assert "CLASSIFIED" in to_statuses
    assert "QUEUED" in to_statuses

    assert d.logs
    assert any("lead_command_op" in str(title) for title, _ in d.logs)


def test_remote_binding_workspace_and_disabled_errors(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    bad_nonce = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="wrong",
        command_kind="inspect_and_report",
        client_cmd_id="b1",
    )
    assert bad_nonce["ok"] is False
    assert bad_nonce["error_code"] == "SESSION_BINDING_MISMATCH"
    assert bad_nonce.get("status_code") == 409

    other = (tmp_path / "other").resolve()
    other.mkdir(parents=True, exist_ok=True)
    outside = remote.lead_command_op(
        "dispatch",
        str(other),
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="w1",
    )
    assert outside["ok"] is False
    assert outside["error_code"] == "WORKSPACE_NOT_ALLOWED"
    assert outside.get("status_code") == 403

    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir(parents=True, exist_ok=True)
    dis = _StubDaemon(disabled_dir, enabled=False)
    dis_ws = str(dis.workspace)
    dis_ws_id = dis.config.workspace_id_for(dis.workspace)
    dis.db.create_session(
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        workspace_id=dis_ws_id,
        workspace_path=dis_ws,
        session_nonce="nonce123",
        gemini_chat_id="chat_abc",
        collab_mode="gemini_lead",
    )
    dis_remote = RemoteToolService(dis)
    disabled = dis_remote.lead_command_op(
        "dispatch",
        dis_ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="d1",
    )
    assert disabled["ok"] is False
    assert disabled["error_code"] == "GEMINI_LEAD_DISABLED"
    assert disabled.get("status_code") == 403

    no_session = remote.lead_command_op(
        "dispatch",
        ws,
        command_kind="inspect_and_report",
        client_cmd_id="n1",
    )
    assert no_session["ok"] is False
    assert no_session["error_code"] == "SESSION_BINDING_MISMATCH"
    assert no_session.get("status_code") == 409


def test_remote_t3_blocked_and_audited(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    rejected = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="apply_atomic_ticket",
        client_cmd_id="t3-1",
        allowed_files=["daemon/redactor.py"],
        expected_base_hash="b",
        verify_cmd_id="pytest_targeted",
    )
    assert rejected["ok"] is False
    assert rejected["error_code"] == "COMMAND_FORBIDDEN"
    assert rejected.get("status_code") == 403
    rows = d.db.list_lead_commands()
    assert rows[0]["status"] == "REJECTED"

    auth_logs = d.db._fetchall("SELECT log_type, title FROM process_logs")
    assert any(row["log_type"] == "auth_event" for row in auth_logs), auth_logs

    raw_shell = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="run_verify",
        client_cmd_id="t3-2",
        verify_cmd_id="raw_shell",
    )
    assert raw_shell["ok"] is False
    assert raw_shell["error_code"] == "COMMAND_FORBIDDEN"
    assert raw_shell.get("status_code") == 403


def test_remote_rejects_forged_confirmation(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    confirmed = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="f1",
        user_confirmed=True,
    )
    assert confirmed["ok"] is False
    assert confirmed["error_code"] == "COMMAND_FORBIDDEN"
    assert confirmed.get("status_code") == 403

    forced = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="f2",
        force=True,
    )
    assert forced["ok"] is False
    assert forced["error_code"] == "COMMAND_FORBIDDEN"
    assert forced.get("status_code") == 403

    forged_payload = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="start_deep_loop",
        client_cmd_id="f3",
        payload_json=json.dumps({"user_confirmed": True, "root_goal": "x"}),
    )
    assert forged_payload["ok"] is False
    assert forged_payload["error_code"] == "COMMAND_FORBIDDEN"
    assert forged_payload.get("status_code") == 403


def test_remote_t2_pending_and_confirm_not_available(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    pending = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="start_deep_loop",
        client_cmd_id="t2-1",
        root_goal="do x",
    )
    assert pending["ok"] is True, pending
    assert pending["status"] == "PENDING_USER_APPROVAL"
    assert pending["permission_tier"] == "T2"
    command_id = pending["command_id"]

    confirm = remote.lead_command_op(
        "confirm",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_id=command_id,
    )
    assert confirm["ok"] is False
    assert confirm["error_code"] in ("INVALID_ACTION", "LOCAL_UI_REQUIRED")

    row = d.db.get_lead_command(command_id)
    assert row["status"] == "PENDING_USER_APPROVAL"
    assert row["user_confirmed"] == 0


def test_kill_switch_blocks_remote_dispatch(tmp_path: Path) -> None:
    d = _setup_daemon(tmp_path)
    remote = RemoteToolService(d)
    ws = str(d.workspace)

    d.kill_switch.paused = True
    res = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id="adv_1",
        session_nonce="nonce123",
        command_kind="inspect_and_report",
        client_cmd_id="k1",
    )
    assert res["ok"] is False


def test_create_session_reuse_backfills_gemini_chat_id_for_lead_command(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path)
    d.config = d.config.model_copy(update={"r45_desktop_lead_enabled": True})
    ws = str(d.workspace)
    ws_id = d.config.workspace_id_for(d.workspace)
    d.db.create_session(
        advisor_session_id="adv_existing",
        ag_session_id="53c681aa-0000-4000-8000-000000000001",
        workspace_id=ws_id,
        workspace_path=ws,
        session_nonce="nonce_existing",
        gemini_chat_id=None,
    )
    remote = RemoteToolService(d)

    created = remote.project_session_op(
        action="create_session",
        workspace_path=ws,
        ag_session_id="53c681aa-0000-4000-8000-000000000001",
    )
    assert created["ok"] is True, created
    assert created["advisor_session_id"] == "adv_existing"
    assert created["gemini_chat_id"]
    persisted = d.db.get_session("adv_existing")
    assert persisted is not None
    assert persisted["gemini_chat_id"] == created["gemini_chat_id"]

    dispatched = remote.lead_command_op(
        "dispatch",
        ws,
        advisor_session_id=created["advisor_session_id"],
        ag_session_id=created["ag_session_id"],
        session_nonce=created["session_nonce"],
        gemini_chat_id=created["gemini_chat_id"],
        command_kind="list_harness_workers",
        client_cmd_id="reused-chat-id-1",
    )
    assert dispatched.get("error_code") != "SESSION_BINDING_MISMATCH", dispatched
    assert dispatched["ok"] is True, dispatched


def test_remote_gemini_claim_control_hands_over_session(tmp_path: Path) -> None:
    d = _StubDaemon(tmp_path)
    ws = str(d.workspace)
    ws_id = d.config.workspace_id_for(d.workspace)
    d.db.create_session(
        advisor_session_id="adv_claim",
        ag_session_id="53c681aa-0000-4000-8000-000000000099",
        workspace_id=ws_id,
        workspace_path=ws,
        session_nonce="nonce_claim",
        gemini_chat_id=None,
        collab_mode="daily",
    )
    from daemon.lead_api import handle_lead_request

    handle_lead_request(d, {"action": "takeover"}, local_ui=True)
    remote = RemoteToolService(d)

    # 1. Blocked by default when allow_remote_gemini_claim_control=False
    denied = remote.project_session_op(
        action="claim_control",
        workspace_path=ws,
        advisor_session_id="adv_claim",
    )
    assert denied["ok"] is False and denied["error_code"] == "REMOTE_CLAIM_CONTROL_DISABLED"

    # 2. Blocked by Kill Switch even when enabled
    d.config = d.config.model_copy(update={"allow_remote_gemini_claim_control": True})
    d.kill_switch.paused = True
    paused = remote.project_session_op(
        action="claim_control",
        workspace_path=ws,
        advisor_session_id="adv_claim",
    )
    assert paused["ok"] is False

    # 3. Succeeds when enabled and Kill Switch is OFF
    d.kill_switch.paused = False
    claimed = remote.project_session_op(
        action="claim_control",
        workspace_path=ws,
        advisor_session_id="adv_claim",
    )
    assert claimed["ok"] is True, claimed
    assert claimed["control_owner"] == "gemini"
    assert claimed["advisor_session_id"] == "adv_claim"
    assert claimed["gemini_chat_id"]
    sess = d.db.get_session("adv_claim")
    assert sess is not None and sess["collab_mode"] == "gemini_lead"
