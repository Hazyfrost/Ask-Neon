"""R46: config defaults, migrations, ledger, turbo grants, BOSS state and receipt verification."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon.boss_state import build_boss_state, read_boss_state, sync_boss_state
from daemon.command_router import CommandRouter
from daemon.config import AdvisorConfig, compute_workspace_id
from daemon.db import Database
from daemon.harness_ledger import HarnessLedger, compute_receipt_sha256
from daemon.subagent_hub_bridge import LeadExecutionBridge

TEST_RECEIPT_SECRET = "r46-test-receipt-secret"


def _config(tmp_path: Path, **overrides) -> AdvisorConfig:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    data = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(tmp_path / "advisor.sqlite3"),
    }
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def test_r46_and_r45_config_defaults(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    assert cfg.r46_native_subagent_enabled is False
    assert cfg.r46_native_routing_mode == "external_cheap_first"
    assert cfg.r46_native_escalation_enabled is False
    assert cfg.r46_native_require_prior_failure is True
    assert cfg.r46_native_min_cheap_attempts == 2
    assert cfg.r46_native_try_external_mid_before_native is True
    assert cfg.r46_native_allowed_tier == "pro"
    assert cfg.r46_native_max_concurrency == 1
    assert cfg.r46_native_max_per_command == 1
    assert cfg.r46_native_max_per_session == 2
    assert cfg.r46_native_max_per_day == 5
    assert cfg.r46_native_quota_share_cap == 0.15
    assert cfg.r46_boss_strict_mode is True
    assert cfg.r46_boss_allow_gemini_exception is False
    assert cfg.r46_turbo_enabled is False
    assert cfg.r45_desktop_lead_enabled is False
    assert cfg.r45_direct_file_read_enabled is False
    assert cfg.r45_direct_file_write_enabled is False
    assert cfg.r45_project_bootstrap_enabled is False
    assert cfg.r45_allowed_project_roots == []
    assert cfg.r45_t1_allow_session_grant is False
    assert cfg.r45_t1_max_files == 3
    assert cfg.r45_t1_max_lines == 120
    assert cfg.r45_approval_ttl_s == 300
    assert cfg.r45_max_read_bytes == 8192
    assert cfg.r45_max_edit_bytes == 32768


def test_migrations_14_15_schema_and_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "advisor.sqlite3"
    with Database(db_path) as db:
        assert db.schema_version == 15
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("harness_execution_ledger", "turbo_grants", "session_workspace_bindings", "desktop_approvals", "workspace_file_ops"):
            assert table in tables
        ledger_cols = {r[1] for r in conn.execute("PRAGMA table_info(harness_execution_ledger)")}
        assert {"billing_domain", "actor_role", "harness_task_id", "tier", "exit_code", "token_usage_json", "receipt_sha256", "fallback_from"} <= ledger_cols
        # billing_domain is no longer restricted to R47-only values.
        conn.execute(
            "INSERT INTO harness_execution_ledger (workspace_id, billing_domain, created_at) VALUES ('w', 'antigravity_native', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO harness_execution_ledger (workspace_id, billing_domain, created_at) VALUES ('w', 'external_mid', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    with Database(db_path) as reopened:
        assert reopened.schema_version == 15


def test_harness_ledger_usage_receipt_and_turbo_grants(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    db = Database(cfg.db_path)
    try:
        ledger = HarnessLedger(db)
        sha = compute_receipt_sha256(
            task_id="cmd_1", worker_id="w_native", billing_domain="antigravity_native", post_snapshot_hash="abc",
            daemon_secret=TEST_RECEIPT_SECRET,
        )
        row = ledger.record_execution({
            "workspace_id": "ws_1",
            "lead_command_id": "cmd_1",
            "billing_domain": "antigravity_native",
            "worker_id": "w_native",
            "harness_task_id": "cmd_1",
            "tier": "pro",
            "actor_role": "gemini_lead",
            "exit_code": 0,
            "status": "COMPLETED",
            "token_usage": {"total": 123},
            "tokens_in": 100,
            "tokens_out": 23,
            "est_cost_usd": 0.01,
            "duration_ms": 50,
            "receipt_sha256": sha,
        })
        assert row["ledger_id"] > 0
        ledger.record_execution({
            "workspace_id": "ws_1",
            "billing_domain": "external_cheap",
            "worker_id": "free_1",
            "status": "COMPLETED",
        })
        usage = ledger.usage_breakdown(workspace_id="ws_1")
        assert usage["total"] == 2
        assert usage["native_tasks"] == 1
        assert usage["external_cheap_tasks"] == 1
        assert usage["native_share"] == pytest.approx(0.5)
        rows = ledger.list_executions(workspace_id="ws_1", billing_domain="antigravity_native")
        assert len(rows) == 1
        assert rows[0]["token_usage_json"] == json.dumps({"total": 123})
        assert rows[0]["actor_role"] == "gemini_lead"

        ok = ledger.verify_receipt(sha, task_id="cmd_1", worker_id="w_native", billing_domain="antigravity_native")
        assert ok["ok"] is True
        assert ledger.verify_receipt("0" * 64)["code"] == "RECEIPT_MISMATCH"
        assert ledger.verify_receipt("not-a-sha")["code"] == "RECEIPT_MISSING"
        assert ledger.verify_receipt(sha, task_id="other")["code"] == "RECEIPT_MISMATCH"
        assert ledger.verify_receipt(sha, billing_domain="external_cheap")["code"] == "RECEIPT_MISMATCH"

        grant = ledger.create_turbo_grant(workspace_id="ws_1", scope="task", max_ttl_min=999)
        assert grant["max_ttl_min"] == 240
        active = ledger.get_active_turbo_grant(workspace_id="ws_1")
        assert active and active["grant_id"] == grant["grant_id"]
        revoked = ledger.revoke_turbo_grant(grant["grant_id"])
        assert revoked and revoked["revoked_at"]
        assert ledger.get_active_turbo_grant(workspace_id="ws_1") is None
        assert ledger.revoke_turbo_grant(grant["grant_id"]) is None
    finally:
        db.close()


def test_boss_state_sync_and_exception(tmp_path: Path) -> None:
    cfg = _config(tmp_path, r46_boss_strict_mode=True, r46_boss_allow_gemini_exception=False)
    path = tmp_path / "boss_state.json"
    daily = sync_boss_state(cfg, collab_mode="daily", advisor_session_id="adv", path=path)
    assert daily["active"] is False
    lead = sync_boss_state(
        cfg,
        collab_mode="gemini_lead",
        advisor_session_id="adv",
        ag_session_id="ag",
        workspace_path=str(tmp_path / "ws"),
        path=path,
    )
    assert lead["active"] is True
    assert lead["architecture_mode"] == "boss"
    assert read_boss_state(path)["advisor_session_id"] == "adv"
    deep = build_boss_state(cfg, collab_mode="deep")
    assert deep["active"] is False


def _bridge_env(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = Database(tmp_path / "db.sqlite3")
    cfg = _config(
        tmp_path,
        r44_gemini_lead_enabled=True,
        r43_session_memory_enabled=True,
        r44_allow_t0_auto=True,
        r44_execution_channel="auto",
    )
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
    binding = {
        "advisor_session_id": "adv_1",
        "ag_session_id": "ag_1",
        "session_nonce": "nonce123",
        "workspace_id": ws_id,
        "gemini_chat_id": "chat1",
    }
    return ws, db, cfg, binding


def test_bridge_verifies_native_receipt_and_blocks_tampered_receipt(tmp_path: Path) -> None:
    ws, db, cfg, binding = _bridge_env(tmp_path)
    try:
        ledger = HarnessLedger(db)
        router = CommandRouter(db, cfg)
        shared_sha: dict[str, str] = {}

        def submit(cc_id: str) -> str:
            view = router.submit_command(
                {
                    **binding,
                    "command_kind": "inspect_and_report",
                    "client_cmd_id": cc_id,
                    "summary": "native receipt test",
                },
                source="remote_mcp",
            )
            return view["command_id"]

        def dispatcher_ok(task: dict) -> dict:
            cid = str(task.get("command_id") or "")
            sha = compute_receipt_sha256(
                task_id=cid, worker_id="w_native", billing_domain="antigravity_native",
                daemon_secret=TEST_RECEIPT_SECRET,
            )
            shared_sha["sha"] = sha
            ledger.record_execution({
                "workspace_id": binding["workspace_id"],
                "lead_command_id": cid,
                "billing_domain": "antigravity_native",
                "worker_id": "w_native",
                "harness_task_id": cid,
                "tier": "pro",
                "actor_role": "gemini_lead",
                "status": "COMPLETED",
                "receipt_sha256": sha,
            })
            return {
                "exit_code": 0,
                "stdout": "ok",
                "stderr": "",
                "receipt_sha256": sha,
                "billing_domain": "antigravity_native",
                "worker_id": "w_native",
                "tier": "pro",
                "task_id": cid,
            }

        bridge = LeadExecutionBridge(
            db, cfg, CommandRouter(db, cfg), hub_probe=lambda: True, hub_dispatcher=dispatcher_ok,
            hub_state_path=str(tmp_path / "hub-state.json"), harness_ledger=ledger,
            receipt_secret=TEST_RECEIPT_SECRET,
        )
        cid = submit("cc_ok")
        receipt = bridge.execute_command(cid)
        assert receipt["status"] == "COMPLETED", receipt
        row = db.get_lead_command(cid)
        result = json.loads(row["result_json"])
        assert result["receipt_verified"] is True
        assert result["billing_domain"] == "antigravity_native"

        def dispatcher_bad(task: dict) -> dict:
            return {
                "exit_code": 0,
                "stdout": "pretend ok",
                "stderr": "",
                "receipt_sha256": "f" * 64,
                "billing_domain": "antigravity_native",
                "worker_id": "w_native",
                "task_id": str(task.get("command_id") or ""),
            }

        bridge_bad = LeadExecutionBridge(
            db, cfg, CommandRouter(db, cfg), hub_probe=lambda: True, hub_dispatcher=dispatcher_bad,
            hub_state_path=str(tmp_path / "hub-state.json"), harness_ledger=ledger,
            receipt_secret=TEST_RECEIPT_SECRET,
        )
        cid2 = submit("cc_bad")
        receipt_bad = bridge_bad.execute_command(cid2)
        assert receipt_bad["status"] == "FAILED", receipt_bad
        row2 = db.get_lead_command(cid2)
        assert row2["error_code"] == "RECEIPT_MISMATCH"
        result2 = json.loads(row2["result_json"])
        assert result2["receipt_verified"] is False
    finally:
        db.close()
