"""REQ-010: Gemini-lead directive bridge + local confirmation hard gate tests."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from daemon.advisor_lead import AdvisorHubError, HubAdvisorClient
from daemon.db import Database
from daemon.directive_store import (
    FACTS_MAX_ROWS_PER_WORKSPACE,
    DirectiveError,
    now_utc,
    parse_iso,
    to_iso,
)
from daemon.loop_orchestrator import LoopError
from daemon.main import ApiError, create_local_app
from daemon.remote_mcp import (
    REMOTE_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    _blocked_write_in_message,
)
from r27_r30_support import daemon_env

FAKE_BEARER = "Bearer abcdefghijklmnop123456"
FAKE_BEARER_TOKEN = "abcdefghijklmnop123456"


class FakeHubClient:
    """Deterministic in-process Hub advisor bridge double (no network)."""

    def __init__(self) -> None:
        self.workspace_id = ""
        self.previous_architecture: dict[str, Any] = {
            "hadOverride": False,
            "sessionArchitecture": "daily",
        }
        self.enter_calls: list[tuple[str, str]] = []
        self.exit_calls: list[tuple[str, str, Any]] = []
        self.fork_calls: list[tuple[str, str, str]] = []
        self.wake_calls: list[tuple[str, str]] = []
        self.fail_enter: AdvisorHubError | None = None
        self.fail_exit: AdvisorHubError | None = None
        self.fail_fork: AdvisorHubError | None = None
        self.fail_wake: AdvisorHubError | None = None

    def lead_enter(self, session_id: str, workspace_path: str) -> dict[str, Any]:
        self.enter_calls.append((session_id, workspace_path))
        if self.fail_enter is not None:
            raise self.fail_enter
        return {
            "ok": True,
            "workspaceId": self.workspace_id,
            "architectureMode": "boss",
            "factsPushed": True,
            "factsId": "facts-hub-1",
            "scope": {"allowedSessionIds": [session_id]},
            "previousArchitecture": dict(self.previous_architecture),
        }

    def lead_exit(
        self,
        session_id: str,
        workspace_path: str,
        previous_architecture: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.exit_calls.append((session_id, workspace_path, previous_architecture))
        if self.fail_exit is not None:
            raise self.fail_exit
        return {
            "ok": True,
            "restored": True,
            "restoredSessions": [session_id],
            "bridgeEnabled": False,
            "activeScopes": [],
        }

    def lead_register_fork(
        self, parent_session_id: str, fork_session_id: str, workspace_path: str
    ) -> dict[str, Any]:
        self.fork_calls.append((parent_session_id, fork_session_id, workspace_path))
        if self.fail_fork is not None:
            raise self.fail_fork
        return {
            "ok": True,
            "registered": True,
            "alreadyRegistered": False,
            "workspaceId": self.workspace_id,
            "scope": {"allowedSessionIds": [parent_session_id, fork_session_id]},
            "previousArchitecture": dict(self.previous_architecture),
        }

    def wake(self, directive_id: str, workspace_path: str) -> dict[str, Any]:
        self.wake_calls.append((directive_id, workspace_path))
        if self.fail_wake is not None:
            raise self.fail_wake
        return {"ok": True, "woke": True, "reason": ""}


def _install_fake(env: Any) -> FakeHubClient:
    fake = FakeHubClient()
    fake.workspace_id = env.hub_workspace_id
    env.daemon.advisor_lead.client = fake
    return fake


def _overlay_cmd(env: Any, payload: dict[str, Any], ctype: str = "loop_command") -> dict[str, Any]:
    base = {
        "advisor_session_id": env.adv_id,
        "ag_session_id": env.ag_id,
        **payload,
    }
    return env.daemon._handle_overlay_command(base, ctype)


def _propose_body(env: Any, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "action": "propose_ag_directive",
        "workspace_path": str(env.ws),
        "objective": "Implement the next task packet",
    }
    body.update(overrides)
    return body


def _auth_headers(env: Any) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {env.daemon.local_auth.local_token}",
        "Origin": f"http://127.0.0.1:{env.cfg.local_port}",
    }


def test_req010_migration_and_store_propose_validation(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _install_fake(env)
        db = env.daemon.db
        assert db.schema_version == 15
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == 15
        tables = {
            row["name"]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for name in (
            "advisor_directives",
            "advisor_directive_reports",
            "advisor_boss_facts",
            "advisor_lead_sessions",
        ):
            assert name in tables

        store = env.daemon.directive_store
        ws_path, ws_id = str(env.resolved), env.workspace_id

        row = store.propose_directive(
            workspace_path=ws_path,
            workspace_id=ws_id,
            objective=f"Safe task {FAKE_BEARER}",
            acceptance_criteria=["pytest passes"],
            allowed_paths=["src/app.py"],
            budget={"api_key": "fake-secret-value", "note": "ok"},
            ttl_seconds=600,
        )
        assert row["status"] == "PENDING_LOCAL_CONFIRMATION"
        assert int(row["confirmed_by_user"]) == 0
        assert int(row["allow_shell"]) == 0
        assert row["kind"] == "task_packet"
        assert row["target_driver"] == "api_agent"
        assert row["permission_mode"] == "plan"
        assert row["write_domain"] == "."
        assert FAKE_BEARER_TOKEN not in str(row["objective"])
        assert "[REDACTED:" in str(row["objective"])
        stored_budget = json.loads(row["budget_json"])
        assert stored_budget["api_key"] == "[REDACTED:SECRET_VALUE]"
        public = store.to_public_directive(row)
        assert public["allowShell"] is False
        assert public["confirmedByUser"] is False
        assert public["status"] == "PENDING_LOCAL_CONFIRMATION"
        assert public["allowedPaths"] == ["src/app.py"]
        assert public["acceptanceCriteria"] == ["pytest passes"]

        # TTL clamping: min 30s, max 3600s.
        row_min = store.propose_directive(
            workspace_path=ws_path,
            workspace_id=ws_id,
            objective="min ttl",
            ttl_seconds=1,
        )
        min_delta = (
            parse_iso(row_min["expires_at"]) - parse_iso(row_min["created_at"])
        ).total_seconds()
        assert min_delta == 30
        row_max = store.propose_directive(
            workspace_path=ws_path,
            workspace_id=ws_id,
            objective="max ttl",
            ttl_seconds=999999,
        )
        max_delta = (
            parse_iso(row_max["expires_at"]) - parse_iso(row_max["created_at"])
        ).total_seconds()
        assert max_delta == 3600

        def expect(code: str, status: int, **kwargs: Any) -> None:
            with pytest.raises(DirectiveError) as ei:
                store.propose_directive(
                    workspace_path=ws_path,
                    workspace_id=ws_id,
                    **kwargs,
                )
            assert ei.value.code == code, (ei.value.code, ei.value.message)
            assert ei.value.status_code == status

        expect("UNSUPPORTED_KIND", 400, objective="x", kind="order_release")
        expect("TARGET_DRIVER_FORBIDDEN", 403, objective="x", target_driver="shell")
        expect("INVALID_PERMISSION_MODE", 400, objective="x", permission_mode="bypassPermissions")
        expect("INVALID_OBJECTIVE", 400, objective="   ")
        expect("FORBIDDEN_PATH", 400, objective="x", write_domain="../escape")
        expect("FORBIDDEN_PATH", 400, objective="x", allowed_paths=["/etc/passwd"])
        expect("FORBIDDEN_PATH", 400, objective="x", allowed_paths=["../outside"])
        expect("FORBIDDEN_PATH", 400, objective="x", allowed_paths=["."])
        expect("HOP_LIMIT_EXCEEDED", 400, objective="x", hop_count=0)
        expect("HOP_LIMIT_EXCEEDED", 400, objective="x", hop_count=4, max_hops=3)
        expect("BUDGET_TOO_LARGE", 400, objective="x", budget={"blob": "x" * 2500})
        expect(
            "TOO_MANY_CRITERIA",
            400,
            objective="x",
            acceptance_criteria=[f"c{i}" for i in range(21)],
        )


def test_req010_migration_upgrade_from_v10_preserves_sessions_and_fks(tmp_path: Path) -> None:
    migrations_src = Path(__file__).resolve().parents[1] / "daemon" / "migrations"
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    for path in sorted(migrations_src.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= 10:
            shutil.copy2(path, migrations_dir / path.name)
    db_path = tmp_path / "upgrade.sqlite3"
    now = to_iso(now_utc())
    with Database(db_path, migrations_dir=migrations_dir) as db:
        assert db.schema_version == 10
        db._conn.execute(
            "INSERT INTO sessions (advisor_session_id, ag_session_id, workspace_id, "
            "workspace_path, title, created_at, updated_at, collab_mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "adv-legacy",
                "ag-legacy",
                "ws-legacy",
                str(tmp_path),
                "Legacy session",
                now,
                now,
                "deep",
            ),
        )
        db._conn.execute(
            "INSERT INTO tasks (task_id, advisor_session_id, workspace_id, ag_session_id, "
            "execution_id, event_id, generation, trigger_type, stage, review_state, "
            "snapshot_hash, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "task-legacy",
                "adv-legacy",
                "ws-legacy",
                "ag-legacy",
                "exec-1",
                "evt-1",
                1,
                "mcp",
                "pre_commit",
                "READY",
                "hash-1",
                now,
                now,
            ),
        )
        db._conn.execute(
            "INSERT INTO session_messages (message_id, advisor_session_id, role, content, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("msg-legacy", "adv-legacy", "user", "hello", now, now),
        )
        db._conn.commit()

    shutil.copy2(
        migrations_src / "011_req010_gemini_lead.sql",
        migrations_dir / "011_req010_gemini_lead.sql",
    )
    with Database(db_path, migrations_dir=migrations_dir) as db:
        assert db.schema_version == 11
        assert int(db._conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        session = db._conn.execute(
            "SELECT advisor_session_id, title, collab_mode FROM sessions WHERE ag_session_id = ?",
            ("ag-legacy",),
        ).fetchone()
        assert session["advisor_session_id"] == "adv-legacy"
        assert session["title"] == "Legacy session"
        assert session["collab_mode"] == "deep"
        assert int(
            db._conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE advisor_session_id = ?",
                ("adv-legacy",),
            ).fetchone()[0]
        ) == 1
        assert int(
            db._conn.execute(
                "SELECT COUNT(*) FROM session_messages WHERE advisor_session_id = ?",
                ("adv-legacy",),
            ).fetchone()[0]
        ) == 1
        assert db._conn.execute("PRAGMA foreign_key_check").fetchall() == []
        db._conn.execute(
            "UPDATE sessions SET collab_mode = ? WHERE advisor_session_id = ?",
            ("gemini_lead", "adv-legacy"),
        )
        db._conn.commit()
        assert db._conn.execute(
            "SELECT collab_mode FROM sessions WHERE advisor_session_id = ?",
            ("adv-legacy",),
        ).fetchone()[0] == "gemini_lead"
        with pytest.raises(Exception):
            db._conn.execute(
                "UPDATE sessions SET collab_mode = ? WHERE advisor_session_id = ?",
                ("bogus_mode", "adv-legacy"),
            )
        db._conn.rollback()


def test_req010_enter_exit_scope_fork_and_rollback(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        fake = _install_fake(env)
        # An unrelated session in the same workspace must never be affected.
        other = env.daemon.db.create_session(
            ag_session_id="ag-req010-other",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        other_adv = other["advisor_session_id"]
        other_set = env.orch.set_session_mode(other_adv, "deep", actor="user")
        assert other_set["collab_mode"] == "deep"

        # Agents can never switch into gemini_lead (local user only).
        with pytest.raises(LoopError) as ai:
            env.orch.set_session_mode(env.adv_id, "gemini_lead", actor="conversation_agent")
        assert ai.value.code == "MODE_NOT_ALLOWED"
        assert ai.value.status_code == 403
        with pytest.raises(LoopError) as wi:
            env.orch.handle_write_op(
                "set_collab_mode",
                agent_surface=True,
                mode="gemini_lead",
                advisor_session_id=env.adv_id,
                ag_session_id=env.ag_id,
                workspace_path=str(env.ws),
            )
        assert wi.value.code == "MODE_NOT_ALLOWED"
        assert wi.value.status_code == 403
        assert fake.enter_calls == []

        ack = _overlay_cmd(
            env,
            {
                "action": "set_collab_mode",
                "mode": "gemini_lead",
                "auto_start_if_idle": True,
                "initial_goal": "must not auto-start in gemini_lead",
            },
        )
        assert ack["ok"] is True, ack
        assert ack["collab_mode"] == "gemini_lead"
        assert ack["auto_started"] is False
        assert ack["summary"] == "已开启 Gemini 主导"
        assert ack["next_step"] == "Gemini 将提出指令，需你在本地确认后执行"
        assert ack["advisor_lead"]["active"] is True
        assert ack["advisor_lead"]["hub_boss"] is True
        assert ack["advisor_lead"]["hub_connected"] is True
        assert ack["hub_lead"]["hub_boss"] is True
        assert fake.enter_calls == [(env.ag_id, str(env.resolved))]
        sess = env.daemon.db.get_session(env.adv_id)
        assert sess["collab_mode"] == "gemini_lead"
        assert not sess.get("active_loop_id")
        lead_row = env.daemon.directive_store.get_lead_session(env.adv_id)
        assert lead_row is not None
        assert lead_row["status"] == "active"
        assert int(lead_row["hub_connected"]) == 1
        assert env.daemon.db.get_session(other_adv)["collab_mode"] == "deep"

        # Fork session joins the active lead scope.
        fork = env.daemon.db.create_session(
            ag_session_id="ag-req010-fork",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        fork_adv = fork["advisor_session_id"]
        reg = env.daemon._register_lead_fork_best_effort(
            env.ag_id, "ag-req010-fork", workspace_path=str(env.ws)
        )
        assert reg["registered"] is True
        assert reg["collab_mode"] == "gemini_lead"
        assert fake.fork_calls == [(env.ag_id, "ag-req010-fork", str(env.resolved))]
        assert env.daemon.db.get_session(fork_adv)["collab_mode"] == "gemini_lead"
        scope = env.daemon.advisor_lead.get_status(env.daemon.db.get_session(env.adv_id))
        assert scope["active"] is True
        assert env.ag_id in scope["scope_session_ids"]
        assert "ag-req010-fork" in scope["scope_session_ids"]

        with pytest.raises(DirectiveError) as oi:
            env.daemon.advisor_lead.propose_directive(
                workspace_path=str(env.ws),
                objective="out of scope",
                ag_session_id="ag-req010-other",
            )
        assert oi.value.code == "SESSION_OUT_OF_SCOPE"
        assert oi.value.status_code == 403
        with pytest.raises(DirectiveError) as oi2:
            env.daemon.advisor_lead.propose_directive(
                workspace_path=str(env.ws),
                objective="out of scope",
                advisor_session_id=other_adv,
            )
        assert oi2.value.code == "SESSION_OUT_OF_SCOPE"

        # Exit restores Hub previous architecture and reverts scope forks only.
        daily_ack = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "daily"})
        assert daily_ack["ok"] is True
        assert daily_ack["collab_mode"] == "daily"
        assert fake.exit_calls and fake.exit_calls[0][0] == env.ag_id
        assert fake.exit_calls[0][1] == str(env.resolved)
        assert fake.exit_calls[0][2] == {"hadOverride": False, "architecture": "daily"}
        exit_lead = daily_ack["hub_lead"]
        assert exit_lead["had_lead"] is True
        assert exit_lead["hub_exit_ok"] is True
        assert exit_lead["exit_pending"] is False
        assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "daily"
        assert env.daemon.db.get_session(fork_adv)["collab_mode"] == "daily"
        assert env.daemon.db.get_session(other_adv)["collab_mode"] == "deep"
        assert env.daemon.directive_store.get_lead_session(env.adv_id)["status"] == "exited"
        assert env.daemon.directive_store.get_lead_session(fork_adv)["status"] == "exited"
        with pytest.raises(DirectiveError) as ni:
            env.daemon.advisor_lead.propose_directive(
                workspace_path=str(env.ws), objective="after exit"
            )
        assert ni.value.code == "LEAD_SCOPE_NOT_FOUND"
        assert ni.value.status_code == 409

    # Rollback when persisting the local session mode fails after Hub enter.
    with daemon_env(tmp_path / "rollback") as env2:
        fake2 = _install_fake(env2)
        original_update = env2.orch._update_session

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("session update failed")

        env2.orch._update_session = _boom
        try:
            with pytest.raises(RuntimeError):
                env2.orch.set_session_mode(env2.adv_id, "gemini_lead", actor="user")
        finally:
            env2.orch._update_session = original_update
        assert fake2.enter_calls == [(env2.ag_id, str(env2.resolved))]
        assert len(fake2.exit_calls) == 1
        assert fake2.exit_calls[0][2] == {"hadOverride": False, "architecture": "daily"}
        assert env2.daemon.db.get_session(env2.adv_id)["collab_mode"] == "daily"
        assert env2.daemon.directive_store.get_lead_session(env2.adv_id)["status"] == "exited"

    # Hub exit failure keeps local mode usable but marks exit_pending for reconcile.
    with daemon_env(tmp_path / "exit_pending") as env3:
        fake3 = _install_fake(env3)
        enter3 = _overlay_cmd(env3, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter3["ok"] is True
        fake3.fail_exit = AdvisorHubError("HUB_OFFLINE", "hub offline", status_code=503)
        daily3 = _overlay_cmd(env3, {"action": "set_collab_mode", "mode": "daily"})
        assert daily3["ok"] is True
        assert daily3["collab_mode"] == "daily"
        assert daily3["hub_lead"]["had_lead"] is True
        assert daily3["hub_lead"]["hub_exit_ok"] is False
        assert daily3["hub_lead"]["exit_pending"] is True
        assert daily3["hub_lead"]["error_code"] == "HUB_OFFLINE"
        assert env3.daemon.db.get_session(env3.adv_id)["collab_mode"] == "daily"
        status3 = env3.daemon.advisor_lead.get_status(
            env3.daemon.db.get_session(env3.adv_id)
        )
        assert status3["active"] is False
        assert status3["exit_pending"] is True
        assert env3.daemon.directive_store.get_lead_session(env3.adv_id)["status"] == "exit_pending"
        fake3.fail_exit = None
        reconciled = env3.daemon.advisor_lead.reconcile_pending_exits()
        assert any(
            item.get("advisor_session_id") == env3.adv_id and item.get("ok")
            for item in reconciled
        )
        assert env3.daemon.directive_store.get_lead_session(env3.adv_id)["status"] == "exited"
        status3b = env3.daemon.advisor_lead.get_status(
            env3.daemon.db.get_session(env3.adv_id)
        )
        assert status3b["active"] is False
        assert status3b["exit_pending"] is False

    # gemini_lead does not require the optional deep-loop feature flag.
    with daemon_env(tmp_path / "deep_disabled", deep_loop_enabled=False) as env4:
        _install_fake(env4)
        ack4 = _overlay_cmd(env4, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert ack4["ok"] is True
        assert ack4["collab_mode"] == "gemini_lead"
        assert env4.daemon.db.get_session(env4.adv_id)["collab_mode"] == "gemini_lead"


def test_req010_hub_offline_fail_closed(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _install_fake(env)
        deep = env.orch.set_session_mode(env.adv_id, "deep", actor="user")
        assert deep["ok"] is True
        assert deep["collab_mode"] == "deep"

        env.daemon.advisor_lead.client = HubAdvisorClient(runtime_provider=lambda: None)
        with pytest.raises(LoopError) as ei:
            env.orch.set_session_mode(env.adv_id, "gemini_lead", actor="user")
        assert ei.value.code == "HUB_UNAVAILABLE"
        assert ei.value.status_code == 503
        assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "deep"
        assert env.daemon.directive_store.get_lead_session(env.adv_id) is None

        ack = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert ack["ok"] is False
        assert ack["error"] == "HUB_UNAVAILABLE"
        assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "deep"
        assert env.daemon.directive_store.get_lead_session(env.adv_id) is None


def test_req010_directive_lifecycle_confirm_wake_claim_report_reject(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        fake = _install_fake(env)
        enter = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter["ok"] is True
        manager = env.daemon.advisor_lead

        proposed = env.daemon.handle_advisor_directive_op(_propose_body(env))
        assert proposed["ok"] is True
        assert proposed["pending_local_confirmation"] is True
        assert proposed["released"] is False
        d1 = proposed["directive"]
        d1_id = d1["directiveId"]
        assert d1_id.startswith("dir_")
        assert d1["status"] == "PENDING_LOCAL_CONFIRMATION"
        assert d1["confirmedByUser"] is False
        assert d1["allowShell"] is False
        assert d1["kind"] == "task_packet"
        assert d1["targetDriver"] == "api_agent"
        assert d1["permissionMode"] == "plan"
        assert d1["writeDomain"] == "."
        assert d1["allowedPaths"] == []
        assert d1["sessionId"] == env.ag_id
        assert d1["workspacePath"] == str(env.resolved)
        assert d1["originSurface"] == "local_bridge"
        assert d1["hopCount"] == 1
        assert d1["maxHops"] == 3

        # Pending directives are not released and cannot be fetched/claimed.
        assert manager.next_directive(str(env.ws)) is None
        with pytest.raises(DirectiveError) as ci:
            manager.claim_directive(d1_id)
        assert ci.value.code == "CLAIM_CONFLICT"

        # Forged lifecycle/confirmation keys are rejected (top-level and nested).
        with pytest.raises(ApiError) as fi:
            env.daemon.handle_advisor_directive_op(
                _propose_body(env, confirmedByUser=True)
            )
        assert fi.value.code == "FORGED_CONFIRMATION_FORBIDDEN"
        assert fi.value.status_code == 400
        with pytest.raises(ApiError) as fi2:
            env.daemon.handle_advisor_directive_op(
                _propose_body(env, budget={"status": "RELEASED"})
            )
        assert fi2.value.code == "FORGED_CONFIRMATION_FORBIDDEN"
        assert fi2.value.status_code == 400
        with pytest.raises(ApiError) as fi3:
            env.daemon.handle_advisor_directive_op(
                _propose_body(env, release=True)
            )
        assert fi3.value.code == "FORGED_CONFIRMATION_FORBIDDEN"
        assert fi3.value.status_code == 400

        # Explicit local overlay confirmation releases + wakes Hub once.
        confirm_ack = _overlay_cmd(
            env, {"action": "confirm_directive", "directive_id": d1_id}
        )
        assert confirm_ack["ok"] is True, confirm_ack
        assert confirm_ack["directive"]["status"] == "RELEASED"
        assert confirm_ack["directive"]["confirmedByUser"] is True
        assert confirm_ack["wake_sent"] is True
        assert confirm_ack["wake"]["ok"] is True
        assert fake.wake_calls == [(d1_id, str(env.resolved))]

        # Double-confirm is rejected.
        confirm_again = _overlay_cmd(
            env, {"action": "confirm_directive", "directive_id": d1_id}
        )
        assert confirm_again["ok"] is False
        assert confirm_again["error"] == "INVALID_STATE"

        released = manager.next_directive(str(env.ws))
        assert released is not None
        assert released["directiveId"] == d1_id
        assert released["status"] == "RELEASED"
        assert released["confirmedByUser"] is True
        assert released["allowShell"] is False

        claimed = manager.claim_directive(d1_id)
        assert claimed["ok"] is True
        assert claimed["directive"]["status"] == "CLAIMED"
        assert claimed["directive"]["confirmedByUser"] is True
        with pytest.raises(DirectiveError) as cc:
            manager.claim_directive(d1_id)
        assert cc.value.code == "CLAIM_CONFLICT"
        assert cc.value.status_code == 409
        assert manager.next_directive(str(env.ws)) is None

        reported = manager.report_directive(
            d1_id,
            status="COMPLETED",
            code="OK",
            summary=f"finished {FAKE_BEARER}",
            modified_paths=["src/app.py"],
        )
        assert reported["ok"] is True
        assert reported["directive"]["status"] == "COMPLETED"
        latest = env.daemon.directive_store.latest_report(
            workspace_id=env.hub_workspace_id, advisor_session_id=env.adv_id
        )
        assert latest is not None
        assert latest["directiveId"] == d1_id
        assert latest["status"] == "COMPLETED"
        assert latest["modifiedPaths"] == ["src/app.py"]
        assert FAKE_BEARER_TOKEN not in str(latest["summary"])
        assert "[REDACTED:" in str(latest["summary"])
        with pytest.raises(DirectiveError) as rr:
            manager.report_directive(d1_id, status="FAILED")
        assert rr.value.code == "ALREADY_TERMINAL"
        assert rr.value.status_code == 409

        # Claimed directive rejects absolute/traversal report paths and stays CLAIMED.
        p2 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="second directive")
        )["directive"]
        d2_id = p2["directiveId"]
        assert manager.confirm_directive(d2_id)["directive"]["status"] == "RELEASED"
        assert manager.claim_directive(d2_id)["directive"]["status"] == "CLAIMED"
        with pytest.raises(DirectiveError) as pi:
            manager.report_directive(
                d2_id, status="COMPLETED", modified_paths=["../escape.py"]
            )
        assert pi.value.code == "FORBIDDEN_PATH"
        assert pi.value.status_code == 400
        assert env.daemon.directive_store.get_directive(d2_id)["status"] == "CLAIMED"

        # Reject flow on pending directive.
        p3 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="third directive")
        )["directive"]
        d3_id = p3["directiveId"]
        rejected = manager.reject_directive(d3_id, reason="too risky")
        assert rejected["ok"] is True
        assert rejected["directive"]["status"] == "REJECTED"
        assert rejected["directive"]["rejectReason"] == "too risky"
        assert rejected["directive"].get("rejectedAt")
        with pytest.raises(DirectiveError) as rc:
            manager.confirm_directive(d3_id)
        assert rc.value.code == "INVALID_STATE"
        assert rc.value.status_code == 409
        with pytest.raises(DirectiveError) as rj:
            manager.reject_directive(d3_id, reason="again")
        assert rj.value.code == "ALREADY_TERMINAL"
        assert rj.value.status_code == 409

        # Wake failure still leaves the directive locally released (no hidden retry loop).
        p4 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="wake offline")
        )["directive"]
        d4_id = p4["directiveId"]
        fake.fail_wake = AdvisorHubError("HUB_OFFLINE", "hub offline", status_code=503)
        wake_fail = manager.confirm_directive(d4_id)
        assert wake_fail["ok"] is True
        assert wake_fail["directive"]["status"] == "RELEASED"
        assert wake_fail["wake_sent"] is False
        assert wake_fail["wake"]["ok"] is False
        assert wake_fail["wake"]["error"] == "HUB_OFFLINE"
        fake.fail_wake = None

        # Kill Switch blocks propose/next/claim/confirm with 403 WRITE_PAUSED.
        p5 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="pending before pause")
        )["directive"]
        d5_id = p5["directiveId"]
        env.daemon.set_paused_writes(True)
        try:
            assert env.daemon.kill_switch.is_paused()
            with pytest.raises(DirectiveError) as kp:
                manager.propose_directive(workspace_path=str(env.ws), objective="paused")
            assert kp.value.code == "WRITE_PAUSED"
            assert kp.value.status_code == 403
            with pytest.raises(DirectiveError) as kn:
                manager.next_directive(str(env.ws))
            assert kn.value.code == "WRITE_PAUSED"
            assert kn.value.status_code == 403
            with pytest.raises(DirectiveError) as kc:
                manager.claim_directive(d4_id)
            assert kc.value.code == "WRITE_PAUSED"
            assert kc.value.status_code == 403
            with pytest.raises(DirectiveError) as kf:
                manager.confirm_directive(d5_id)
            assert kf.value.code == "WRITE_PAUSED"
            assert kf.value.status_code == 403
            overlay_paused = _overlay_cmd(
                env, {"action": "confirm_directive", "directive_id": d5_id}
            )
            assert overlay_paused["ok"] is False
            assert overlay_paused["error"] == "WRITE_PAUSED"
        finally:
            env.daemon.set_paused_writes(False)
        assert env.daemon.kill_switch.is_paused() is False


def test_req010_fork_directive_and_loop_write_gate(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _install_fake(env)
        enter = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter["ok"] is True
        fork = env.daemon.db.create_session(
            ag_session_id="ag-req010-fork",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        fork_adv = fork["advisor_session_id"]
        reg = env.daemon._register_lead_fork_best_effort(
            env.ag_id, "ag-req010-fork", workspace_path=str(env.ws)
        )
        assert reg["registered"] is True

        manager = env.daemon.advisor_lead
        fork_directive = manager.propose_directive(
            workspace_path=str(env.ws),
            objective="Fork-scoped task",
            advisor_session_id=fork_adv,
            ag_session_id="ag-req010-fork",
            permission_mode="acceptEdits",
            allowed_paths=["src/fork.py"],
            write_domain="src",
        )
        assert fork_directive["ag_session_id"] == "ag-req010-fork"
        local = manager.store.to_local_directive(fork_directive)
        assert local["sessionId"] == "ag-req010-fork"
        assert local["permissionMode"] == "acceptEdits"
        assert local["writeDomain"] == "src"
        assert local["allowedPaths"] == ["src/fork.py"]
        d_id = fork_directive["directive_id"]
        assert manager.confirm_directive(d_id)["directive"]["status"] == "RELEASED"
        nxt = manager.next_directive(str(env.ws))
        assert nxt is not None and nxt["directiveId"] == d_id
        assert nxt["sessionId"] == "ag-req010-fork"
        claimed = manager.claim_directive(d_id)
        assert claimed["directive"]["status"] == "CLAIMED"

        # loop_write_op is hard-gated to deep mode (gemini_lead rejected).
        with pytest.raises(LoopError) as we:
            env.orch.handle_write_op(
                "save_roadmap",
                advisor_session_id=env.adv_id,
                workspace_path=str(env.ws),
            )
        assert we.value.code == "MODE_MISMATCH"
        assert we.value.status_code == 409
        remote_res = env.svc.loop_write_op(
            "save_roadmap",
            workspace_path=str(env.ws),
            advisor_session_id=env.adv_id,
            ag_session_id=env.ag_id,
        )
        assert remote_res["ok"] is False
        assert remote_res["error"] == "MODE_MISMATCH"
        assert remote_res["status"] == 409


def test_req010_remote_mcp_and_facts_redaction_ttl_cap(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _install_fake(env)
        enter = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter["ok"] is True
        manager = env.daemon.advisor_lead

        assert len(REMOTE_TOOL_NAMES) == 24
        assert "propose_ag_directive" in REMOTE_TOOL_NAMES
        assert "get_boss_facts" in REMOTE_TOOL_NAMES
        assert "ag_channel_op" in REMOTE_TOOL_NAMES
        assert "propose_ag_directive" in WRITE_TOOL_NAMES
        assert "get_boss_facts" not in WRITE_TOOL_NAMES
        blocked = _blocked_write_in_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "propose_ag_directive", "arguments": {}},
            }
        )
        assert blocked is not None and blocked["name"] == "propose_ag_directive"
        assert (
            _blocked_write_in_message(
                {
                    "method": "tools/call",
                    "params": {"name": "get_boss_facts", "arguments": {}},
                }
            )
            is None
        )

        # Remote MCP can only create a pending directive (never release/confirm).
        remote_prop = env.svc.propose_ag_directive(
            workspace_path=str(env.ws), objective="Remote proposal"
        )
        assert remote_prop["ok"] is True
        assert remote_prop["pending_local_confirmation"] is True
        assert remote_prop["released"] is False
        assert remote_prop["origin_surface"] == "remote_mcp"
        assert remote_prop["workspace_id"] == env.hub_workspace_id
        assert remote_prop["directive"]["status"] == "PENDING_LOCAL_CONFIRMATION"
        assert remote_prop["directive"]["originSurface"] == "remote_mcp"
        assert remote_prop["directive"]["allowShell"] is False
        assert remote_prop["directive"]["workspacePath"] == "<workspace>"
        assert str(env.resolved) not in json.dumps(remote_prop)

        forged = env.svc.propose_ag_directive(
            workspace_path=str(env.ws),
            objective="Forged remote",
            confirmedByUser=True,
        )
        assert forged["ok"] is False
        assert forged["error"] == "FORGED_CONFIRMATION_FORBIDDEN"
        forged_nested = env.svc.propose_ag_directive(
            workspace_path=str(env.ws),
            objective="Forged nested",
            budget={"status": "RELEASED"},
        )
        assert forged_nested["ok"] is False
        assert forged_nested["error"] == "FORGED_CONFIRMATION_FORBIDDEN"
        assert forged_nested.get("status") == 400
        forged_release = env.svc.propose_ag_directive(
            workspace_path=str(env.ws),
            objective="Forged release",
            release=True,
        )
        assert forged_release["ok"] is False
        assert forged_release["error"] == "FORGED_CONFIRMATION_FORBIDDEN"
        forged_force = env.svc.propose_ag_directive(
            workspace_path=str(env.ws),
            objective="Forged force release",
            force_release=True,
        )
        assert forged_force["ok"] is False
        assert forged_force["error"] == "FORGED_CONFIRMATION_FORBIDDEN"

        # Facts ingestion redacts secrets and clamps TTL to 3600s max.
        ttl_res = manager.ingest_facts(
            {
                "workspace": {"workspacePath": str(env.ws)},
                "meta": {"factsId": "facts-ttl-max", "ttlSec": 999999},
                "api_key": "fake-secret-value",
                "note": FAKE_BEARER,
            }
        )
        assert ttl_res["ok"] is True
        assert ttl_res["workspaceId"] == env.hub_workspace_id
        latest_facts = manager.get_boss_facts(workspace_id=env.hub_workspace_id)
        assert latest_facts["ok"] is True
        facts = latest_facts["facts"]
        assert facts["api_key"] == "[REDACTED:SECRET_VALUE]"
        assert FAKE_BEARER_TOKEN not in str(facts["note"])
        assert "[REDACTED:BEARER_TOKEN]" in str(facts["note"])
        delta = (
            parse_iso(latest_facts["expiresAt"]) - parse_iso(latest_facts["storedAt"])
        ).total_seconds()
        assert delta == 3600
        # Remote service reads the redacted facts payload.
        remote_facts = env.svc.get_boss_facts(workspace_path=str(env.ws))
        assert remote_facts["ok"] is True
        assert remote_facts["workspace_id"] == env.hub_workspace_id
        assert remote_facts["workspace_path"] == "<workspace>"
        assert remote_facts["facts"]["api_key"] == "[REDACTED:SECRET_VALUE]"
        assert FAKE_BEARER_TOKEN not in json.dumps(remote_facts["facts"])
        assert str(env.resolved) not in json.dumps(remote_facts)
        assert str(env.ws) not in json.dumps(remote_facts["facts"])
        from daemon.redactor import redact_value

        cleaned_payload = redact_value(
            {
                "workspacePath": str(env.resolved),
                "note": f"see {tmp_path / 'alice' / 'secret.txt'} and Bearer {FAKE_BEARER_TOKEN}",
            },
            workspace_paths=[str(env.resolved)],
        )
        assert cleaned_payload["workspacePath"] == "<workspace>"
        assert "alice" not in json.dumps(cleaned_payload)
        assert FAKE_BEARER_TOKEN not in json.dumps(cleaned_payload)

        min_facts = manager.ingest_facts(
            {
                "workspace": {"workspacePath": str(env.ws)},
                "meta": {"factsId": "facts-ttl-min", "ttlSec": 1},
            }
        )
        assert min_facts["ok"] is True
        min_latest = manager.get_boss_facts(workspace_id=env.hub_workspace_id)
        min_delta = (
            parse_iso(min_latest["expiresAt"]) - parse_iso(min_latest["storedAt"])
        ).total_seconds()
        assert min_delta == 30
        # Expired facts are never returned.
        expired = env.daemon.directive_store.get_latest_facts(
            workspace_id=env.hub_workspace_id, now_iso="2099-01-01T00:00:00+00:00"
        )
        assert expired is None

        # Per-workspace facts row cap prunes old rows.
        base = now_utc()
        for i in range(FACTS_MAX_ROWS_PER_WORKSPACE + 5):
            ts = to_iso(base + timedelta(seconds=i + 1))
            env.daemon.directive_store.store_facts(
                {
                    "workspace": {"workspacePath": str(env.ws), "workspaceId": env.hub_workspace_id},
                    "meta": {"factsId": f"facts-cap-{i}", "ttlSec": 600},
                    "seq": i,
                },
                workspace_path=str(env.resolved),
                workspace_id=env.hub_workspace_id,
                now_iso=ts,
            )
        count = env.daemon.directive_store._fetchone(
            "SELECT COUNT(*) AS cnt FROM advisor_boss_facts WHERE workspace_id = ?",
            (env.hub_workspace_id,),
        )
        assert count is not None and int(count["cnt"]) == FACTS_MAX_ROWS_PER_WORKSPACE
        capped = manager.get_boss_facts(workspace_id=env.hub_workspace_id)
        assert capped["factsId"] == f"facts-cap-{FACTS_MAX_ROWS_PER_WORKSPACE + 4}"

        # Kill Switch blocks remote propose with 403 WRITE_PAUSED.
        env.daemon.set_paused_writes(True)
        try:
            paused_res = env.svc.propose_ag_directive(
                workspace_path=str(env.ws), objective="paused remote"
            )
            assert paused_res["ok"] is False
            assert paused_res["error"] == "WRITE_PAUSED"
            assert paused_res["status"] == 403
        finally:
            env.daemon.set_paused_writes(False)


def test_req010_local_http_routes_auth(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        fake = _install_fake(env)
        enter = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter["ok"] is True
        app = create_local_app(env.daemon)
        base_url = f"http://127.0.0.1:{env.cfg.local_port}"
        headers = _auth_headers(env)
        with TestClient(app, base_url=base_url) as client:
            # Auth / origin middleware.
            no_auth = client.get("/api/v1/directives/inbox")
            assert no_auth.status_code == 401
            assert no_auth.json()["error"] == "UNAUTHORIZED"
            bad_origin = client.get(
                "/api/v1/directives/inbox",
                headers={
                    "Authorization": headers["Authorization"],
                    "Origin": "http://evil.example",
                },
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["error"] == "INVALID_ORIGIN"

            # MCP bridge route (propose via local bridge surface).
            prop = client.post(
                "/api/mcp/advisor_directive_op",
                headers=headers,
                json=_propose_body(
                    env,
                    action="propose_ag_directive",
                    permission_mode="acceptEdits",
                    allowed_paths=["src/http.py"],
                ),
            )
            assert prop.status_code == 200, prop.text
            prop_body = prop.json()
            assert prop_body["ok"] is True
            assert prop_body["pending_local_confirmation"] is True
            assert prop_body["released"] is False
            assert prop_body["directive"]["originSurface"] == "local_bridge"
            d1_id = prop_body["directive"]["directiveId"]

            forged = client.post(
                "/api/mcp/advisor_directive_op",
                headers=headers,
                json=_propose_body(env, confirmedByUser=True),
            )
            assert forged.status_code == 400
            assert forged.json()["error"] == "FORGED_CONFIRMATION_FORBIDDEN"

            inbox = client.get(
                f"/api/v1/directives/inbox?workspace_id={env.hub_workspace_id}&advisor_session_id={env.adv_id}",
                headers=headers,
            )
            assert inbox.status_code == 200
            inbox_body = inbox.json()
            assert inbox_body["ok"] is True
            assert any(d["directiveId"] == d1_id for d in inbox_body["directives"])
            assert inbox_body["advisor_lead"]["active"] is True
            assert inbox_body["advisor_lead"]["pending_confirmations"] >= 1

            # Nothing is released before local confirmation.
            assert (
                client.get(
                    "/api/v1/directives/next",
                    params={"workspace_path": str(env.ws)},
                    headers=headers,
                ).status_code
                == 204
            )

            facts = client.post(
                "/api/v1/directives/facts",
                headers=headers,
                json={
                    "workspace": {"workspacePath": str(env.ws)},
                    "meta": {"factsId": "facts-http-1", "ttlSec": 600},
                    "note": FAKE_BEARER,
                },
            )
            assert facts.status_code == 200
            assert facts.json()["ok"] is True
            assert facts.json()["factsId"] == "facts-http-1"
            assert facts.json()["workspaceId"] == env.hub_workspace_id

            confirm = client.post(
                f"/api/v1/directives/{d1_id}/confirm", headers=headers
            )
            assert confirm.status_code == 200, confirm.text
            assert confirm.json()["ok"] is True
            assert confirm.json()["directive"]["status"] == "RELEASED"
            assert confirm.json()["directive"]["confirmedByUser"] is True
            assert any(call[0] == d1_id for call in fake.wake_calls)

            nxt = client.get(
                "/api/v1/directives/next",
                params={"workspace_path": str(env.ws)},
                headers=headers,
            )
            assert nxt.status_code == 200, nxt.text
            nxt_body = nxt.json()
            assert nxt_body["ok"] is True
            assert nxt_body["directive"]["directiveId"] == d1_id
            assert nxt_body["directive"]["status"] == "RELEASED"
            assert nxt_body["directive"]["allowShell"] is False
            assert nxt_body["directive"]["allowedPaths"] == ["src/http.py"]
            assert nxt_body["directive"]["permissionMode"] == "acceptEdits"

            claim = client.post(f"/api/v1/directives/{d1_id}/claim", headers=headers, json={})
            assert claim.status_code == 200, claim.text
            assert claim.json()["directive"]["status"] == "CLAIMED"
            claim2 = client.post(f"/api/v1/directives/{d1_id}/claim", headers=headers, json={})
            assert claim2.status_code == 409
            assert claim2.json()["error"] == "CLAIM_CONFLICT"

            report = client.post(
                f"/api/v1/directives/{d1_id}/report",
                headers=headers,
                json={
                    "status": "COMPLETED",
                    "code": "OK",
                    "summary": f"done {FAKE_BEARER}",
                    "modifiedPaths": ["src/http.py"],
                },
            )
            assert report.status_code == 200, report.text
            assert report.json()["ok"] is True
            assert report.json()["directive"]["status"] == "COMPLETED"
            report2 = client.post(
                f"/api/v1/directives/{d1_id}/report",
                headers=headers,
                json={"status": "FAILED"},
            )
            assert report2.status_code == 409
            assert report2.json()["error"] == "ALREADY_TERMINAL"

            # Reject via HTTP route.
            prop2 = client.post(
                "/api/mcp/advisor_directive_op",
                headers=headers,
                json=_propose_body(env, objective="http reject"),
            )
            assert prop2.status_code == 200
            d2_id = prop2.json()["directive"]["directiveId"]
            reject = client.post(
                f"/api/v1/directives/{d2_id}/reject",
                headers=headers,
                json={"reason": "http_nope"},
            )
            assert reject.status_code == 200
            assert reject.json()["directive"]["status"] == "REJECTED"
            assert reject.json()["directive"]["rejectReason"] == "http_nope"

            inbox2 = client.get(
                f"/api/v1/directives/inbox?workspace_id={env.hub_workspace_id}",
                headers=headers,
            )
            assert inbox2.status_code == 200
            body2 = inbox2.json()
            assert body2["ok"] is True
            assert body2["advisor_lead"]["active"] is True
            by_id = {d["directiveId"]: d for d in body2["directives"]}
            assert by_id[d1_id]["status"] == "COMPLETED"
            assert by_id[d2_id]["status"] == "REJECTED"

        # Overlay commands: list_directives / get_advisor_lead / confirm / reject.
        prop3 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="overlay confirm")
        )
        d3_id = prop3["directive"]["directiveId"]
        listed = _overlay_cmd(env, {"action": "list_directives"})
        assert listed["ok"] is True
        assert listed["advisor_lead"]["active"] is True
        assert any(d["directiveId"] == d3_id for d in listed["directives"])
        lead_info = _overlay_cmd(env, {"action": "get_advisor_lead"})
        assert lead_info["ok"] is True
        assert lead_info["advisor_lead"]["active"] is True
        missing = _overlay_cmd(env, {"action": "confirm_directive"})
        assert missing["ok"] is False
        assert missing["error"] == "DIRECTIVE_ID_REQUIRED"
        confirmed = _overlay_cmd(
            env, {"action": "confirm_directive", "directive_id": d3_id}
        )
        assert confirmed["ok"] is True
        assert confirmed["directive"]["status"] == "RELEASED"
        assert confirmed["wake_sent"] is True

        prop4 = env.daemon.handle_advisor_directive_op(
            _propose_body(env, objective="overlay reject")
        )
        d4_id = prop4["directive"]["directiveId"]
        rejected = _overlay_cmd(
            env,
            {
                "action": "reject_directive",
                "directive_id": d4_id,
                "reason": "overlay_user_rejected",
            },
        )
        assert rejected["ok"] is True
        assert rejected["directive"]["status"] == "REJECTED"
        assert rejected["directive"]["rejectReason"] == "overlay_user_rejected"


def test_req010_ambiguity_guards_session_and_workspace_required(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        _install_fake(env)
        enter = _overlay_cmd(env, {"action": "set_collab_mode", "mode": "gemini_lead"})
        assert enter["ok"] is True
        manager = env.daemon.advisor_lead

        fork = env.daemon.db.create_session(
            ag_session_id="ag-req010-fork2",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        reg = env.daemon._register_lead_fork_best_effort(
            env.ag_id, "ag-req010-fork2", workspace_path=str(env.ws)
        )
        assert reg["registered"] is True and fork["advisor_session_id"]
        with pytest.raises(DirectiveError) as se:
            manager.propose_directive(workspace_path=str(env.ws), objective="ambiguous session")
        assert se.value.code == "SESSION_REQUIRED"
        assert se.value.status_code == 400

        from daemon.config import compute_hub_workspace_id

        ws2 = tmp_path / "ws2"
        ws2.mkdir()
        env.daemon.config.allowed_workspaces.append(str(ws2))
        resolved2 = env.daemon.config.ensure_allowed_workspace(str(ws2))
        env.daemon.directive_store.upsert_lead_session(
            "adv-req010-ws2",
            ag_session_id="ag-req010-ws2",
            workspace_id=compute_hub_workspace_id(resolved2),
            workspace_path=str(resolved2),
            previous_architecture={"hadOverride": False, "architecture": "daily"},
            allowed_session_ids=["ag-req010-ws2"],
        )
        with pytest.raises(DirectiveError) as we:
            manager.propose_directive(objective="ambiguous workspace")
        assert we.value.code == "WORKSPACE_REQUIRED"
        assert we.value.status_code == 400
