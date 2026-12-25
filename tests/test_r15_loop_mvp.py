"""R15 M1 deep collaboration loop tests (Mode A deterministic MVP)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Mapping

import pytest
from fastapi.testclient import TestClient

from daemon.config import AdvisorConfig
from daemon.loop_orchestrator import UNTRUSTED_DATA_NOTICE, LoopError
from daemon.main import AdvisorDaemon, create_local_app
from daemon.remote_mcp import RemoteToolService


def _git(ws: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(ws), capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "repo"
    ws.mkdir()
    _git(ws, "init")
    _git(ws, "config", "user.email", "r15@example.com")
    _git(ws, "config", "user.name", "R15 Tester")
    (ws / "app.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (ws / "block.py").write_text(
        "# START_BLOCK\nOLD = 1\n# END_BLOCK\n", encoding="utf-8"
    )
    (ws / "old.py").write_text("LEGACY = True\n", encoding="utf-8")
    (ws / "keep.txt").write_text("original\n", encoding="utf-8")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "initial r15 fixture")
    # Unrelated dirty user change that must survive every loop operation.
    (ws / "keep.txt").write_text("user-dirty-change\n", encoding="utf-8")
    return ws


@contextlib.contextmanager
def r15_daemon(
    tmp_path: Path,
    *,
    deep_loop_enabled: bool = True,
    paused_writes: bool = False,
    startup: bool = False,
) -> Iterator[SimpleNamespace]:
    ws = _make_workspace(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    cfg = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(ws)],
            "db_path": str(home / "advisor.sqlite3"),
            "local_port": _free_port(),
            "remote_port": _free_port(),
            "tunnel_provider": "tailscale",
            "paused_writes": paused_writes,
            "deep_loop_enabled": deep_loop_enabled,
        }
    )
    daemon = AdvisorDaemon(cfg, home_dir=str(home))
    started = False
    try:
        if startup:
            daemon.startup()
            started = True
        resolved, wid = daemon._resolve_workspace(str(ws))
        sess = daemon.db.create_session(
            ag_session_id="ag-r15", workspace_id=wid, workspace_path=str(resolved)
        )
        env = SimpleNamespace(
            daemon=daemon,
            cfg=cfg,
            home=home,
            ws=ws,
            resolved=resolved,
            workspace_id=wid,
            adv_id=sess["advisor_session_id"],
            ag_id="ag-r15",
            orch=daemon.loop_orchestrator,
            svc=RemoteToolService(daemon),
        )
        yield env
    finally:
        if started:
            daemon.shutdown()
        else:
            try:
                daemon.loop_orchestrator.shutdown()
            except Exception:
                pass
            try:
                daemon.db.close()
            except Exception:
                pass


def _phase(seq: int, title: str, files: list[str], **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "phase_seq": seq,
        "title": title,
        "objective": f"Objective for {title}",
        "mode_hint": "A",
        "risk_level": "low",
        "allowed_files": list(files),
        "max_changed_lines": 200,
        "acceptance_criteria": ["phase verification passes"],
        "rollback_note": "restore the phase savepoint",
        "depends_on": [],
        "notes": "",
    }
    data.update(overrides)
    return data


def _plan(
    phases: list[dict[str, Any]],
    *,
    root_goal: str = "Implement math helpers",
    **overrides: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "root_goal": root_goal,
        "assumptions": [],
        "global_constraints": ["preserve unrelated dirty files"],
        "workspace_strategy": "inplace_savepoint",
        "phases": phases,
        "notes": "r15 test roadmap",
    }
    data.update(overrides)
    return data


def _make_order(
    allowed_files: list[str],
    edits: list[dict[str, Any]],
    verify_cmds: list[Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "mode": "A",
        "allowed_files": list(allowed_files),
        "verify_cmds": list(verify_cmds) if verify_cmds is not None else [],
        "edits": list(edits),
        "summary": "deterministic test order",
        "notes_for_executor": "r15 test order",
    }
    data.update(overrides)
    return data


def _replace_exact(
    ws: Path, file: str, old_text: str, new_text: str
) -> dict[str, Any]:
    return {
        "op": "replace_exact",
        "file": file,
        "expected_file_sha256": _sha(ws / file),
        "old_text": old_text,
        "new_text": new_text,
    }


def _error_codes(exc: LoopError) -> set[str]:
    codes = {str(exc.code or "")}
    details = exc.details if isinstance(getattr(exc, "details", None), Mapping) else {}
    errs = details.get("errors") if isinstance(details, Mapping) else None
    if isinstance(errs, list):
        for item in errs:
            if isinstance(item, Mapping) and item.get("code"):
                codes.add(str(item["code"]))
    return {c for c in codes if c}


def _expect_error(fn: Any, expected_substrings: tuple[str, ...] = ()) -> tuple[LoopError, set[str]]:
    with pytest.raises(LoopError) as ei:
        fn()
    codes = _error_codes(ei.value)
    if expected_substrings:
        assert any(
            any(sub in code for code in codes) for sub in expected_substrings
        ), f"expected one of {expected_substrings}, got {sorted(codes)}: {ei.value}"
    return ei.value, codes


def _enter_deep(env: SimpleNamespace) -> str:
    res = env.orch.set_session_mode(env.adv_id, "deep")
    assert res["collab_mode"] == "deep"
    assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "deep"
    return env.adv_id


def _start_loop(env: SimpleNamespace, goal: str = "Implement math helpers") -> str:
    started = env.orch.start_loop(env.adv_id, goal)
    assert started["ok"] is True
    loop = started["loop"]
    assert loop["root_goal"] == goal
    assert loop["workspace_strategy"] == "inplace_savepoint"
    return loop["loop_run_id"]


def _setup_approved_loop(
    env: SimpleNamespace,
    phases: list[dict[str, Any]],
    *,
    goal: str = "Implement math helpers",
) -> tuple[str, dict[str, Any]]:
    _enter_deep(env)
    loop_id = _start_loop(env, goal)
    saved = env.orch.save_roadmap(loop_id, _plan(phases, root_goal=goal))
    assert saved["ok"] is True
    approved = env.orch.approve_roadmap(
        loop_id, roadmap_id=saved["roadmap_id"], user_confirmed=True
    )
    assert approved["ok"] is True
    return loop_id, approved


def _phase_by_id(state: Mapping[str, Any], phase_id: str) -> dict[str, Any]:
    for phase in state.get("phases") or []:
        if phase.get("phase_id") == phase_id:
            return dict(phase)
    raise AssertionError(f"phase not found in state: {phase_id}")


def _wait_idle(env: SimpleNamespace) -> None:
    assert env.orch.executor.wait_for_idle(20) is True


def _stage_and_run(
    env: SimpleNamespace,
    loop_id: str,
    phase_id: str,
    order: Mapping[str, Any],
    *,
    via_remote: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if via_remote:
        staged = env.svc.loop_write_op(
            action="stage_order",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=phase_id,
            order=dict(order),
        )
        assert staged["ok"] is True, staged
    else:
        staged = env.orch.stage_order(loop_id, phase_id, dict(order))
        assert staged["ok"] is True, staged
    order_id = staged["order_id"]
    confirmed = env.orch.confirm_order(loop_id, order_id, user_confirmed=True)
    assert confirmed["ok"] is True, confirmed
    _wait_idle(env)
    state = env.orch.get_loop_state(loop_id)
    return order_id, _phase_by_id(state, phase_id), state


def _package_snapshot_hash(obj: Any) -> str:
    if isinstance(obj, Mapping):
        raw = obj.get("snapshot_hash")
        if isinstance(raw, str) and raw:
            return raw
        for value in obj.values():
            found = _package_snapshot_hash(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _package_snapshot_hash(value)
            if found:
                return found
    return ""


def _submit_gate_verdict(
    env: SimpleNamespace,
    task_id: str,
    *,
    verdict: str,
    gate_type: str,
    target_id: str,
    recommendation: str,
    advice: str = "gate advice",
    issues: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    pkg = env.svc.get_review_package(task_id=task_id)
    snap = _package_snapshot_hash(pkg)
    assert snap, f"review package missing snapshot_hash: {sorted(pkg.keys())}"
    resp = env.svc.submit_verdict(
        task_id=task_id,
        snapshot_hash=snap,
        verdict=verdict,
        summary_one_line=f"{verdict} for {gate_type}",
        advice_for_ag=advice,
        issues=issues or [],
        user_confirmed=True,
        loop_action={
            "gate_type": gate_type,
            "target_id": target_id,
            "accept_recommendation": recommendation,
        },
    )
    assert resp.get("accepted") is True, resp
    return resp, pkg


# ---------------------------------------------------------------------------
# 1. Migration, mode switch, Tier-0 recon and guard rails
# ---------------------------------------------------------------------------


def test_migration_v4_mode_switch_tier0_and_guards(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        assert env.cfg.deep_loop_enabled is True
        sess = env.daemon.db.get_session(env.adv_id)
        assert sess is not None
        assert sess["collab_mode"] == "daily"
        assert sess["active_loop_id"] is None

        import sqlite3

        conn = sqlite3.connect(env.cfg.db_path)
        try:
            # R15 M3 migration bumps schema to v6; R24 migration 007 bumps to v7; REQ-010 migration 011 bumps to v11; R43/R44 migration 012 bumps to v12; R47 migration 013 bumps to v13; R45/R46 migrations 014/015 bump to v15.
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'loop_%'"
                )
            }
        finally:
            conn.close()
        assert {
            "loop_runs",
            "loop_roadmaps",
            "loop_phases",
            "loop_orders",
            "loop_reports",
            "loop_acceptances",
            "loop_snapshots",
            "loop_events",
        }.issubset(tables)

        # Daily session cannot use loop_write_op.
        with pytest.raises(LoopError) as ei:
            env.orch.handle_write_op(
                "save_roadmap",
                workspace_path=str(env.ws),
                advisor_session_id=env.adv_id,
                plan=_plan([_phase(1, "Add mul", ["app.py"])]),
            )
        assert ei.value.code == "MODE_MISMATCH"

        env.orch.set_session_mode(env.adv_id, "deep")
        assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "deep"

        with pytest.raises(LoopError) as bad_mode:
            env.orch.set_session_mode(env.adv_id, "invalid-mode")
        assert bad_mode.value.code in ("INVALID_MODE", "MODE_INVALID") or "MODE" in bad_mode.value.code

        loop_id = _start_loop(env, "Add math helpers")
        assert loop_id.startswith("loop_")
        state = env.orch.get_loop_state(loop_id)
        assert state["ok"] is True
        assert state["loop"]["loop_run_id"] == loop_id
        assert state["collab_mode"] == "deep"
        assert state["active_loop_id"] == loop_id
        assert state["untrusted_data_notice"] == UNTRUSTED_DATA_NOTICE
        assert state["writes_paused"] is False
        assert state["deep_loop_enabled"] is True

        recon = env.svc.loop_read_op(
            action="get_recon", workspace_path=str(env.ws), loop_run_id=loop_id
        )
        assert recon["ok"] is True
        assert recon["untrusted_data_notice"] == UNTRUSTED_DATA_NOTICE
        assert recon["data_envelope"] == "untrusted_workspace_data"
        assert isinstance(recon["executor_profile"], Mapping)
        assert "executor_tier" in recon["executor_profile"]
        assert isinstance(recon["baseline_test"], Mapping)
        assert "project_memory_text" in recon
        assert "project_memory_items" in recon
        assert isinstance(recon["workdir_diff"], Mapping)
        assert recon["workdir_diff"]["has_changes"] is True
        assert "#" not in loop_id and " " not in loop_id

        # Tier-0 start must not mutate workspace files.
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
        assert (env.ws / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"


def test_deep_loop_disabled_returns_loop_disabled(tmp_path: Path) -> None:
    with r15_daemon(tmp_path, deep_loop_enabled=False) as env:
        assert env.daemon.db.get_session(env.adv_id)["collab_mode"] == "daily"
        _expect_error(
            lambda: env.orch.set_session_mode(env.adv_id, "deep"),
            ("LOOP_DISABLED",),
        )
        _expect_error(
            lambda: env.orch.start_loop(env.adv_id, "should fail"),
            ("LOOP_DISABLED",),
        )
        res = env.svc.loop_read_op(action="get_state", workspace_path=str(env.ws))
        assert res["ok"] is False
        assert res["error_code"] == "LOOP_DISABLED"


# ---------------------------------------------------------------------------
# 2. Roadmap validation and Plan Gate (BLOCK -> revise -> approve)
# ---------------------------------------------------------------------------


def test_roadmap_validation_errors(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        _enter_deep(env)
        loop_id = _start_loop(env)

        cases: list[tuple[dict[str, Any], tuple[str, ...]]] = [
            (
                _plan([_phase(1, "Add mul", ["app.py"], unexpected_phase_field=1)]),
                ("UNKNOWN_FIELD",),
            ),
            (
                _plan([_phase(1, "Add mul", ["daemon/loop_verifier.py"])]),
                ("PROTECTED_PATH_BLOCKED", "PROTECTED_PATH"),
            ),
            (
                _plan([_phase(1, "Add mul", [".env"])]),
                ("SENSITIVE_PATH_BLOCKED", "SENSITIVE_PATH"),
            ),
            (
                _plan([_phase(1, "Add mul", ["app.py"], mode_hint="B")]),
                ("MODE_B_DISABLED", "MODE_B"),
            ),
            (
                _plan([_phase(1, "Add mul", ["app.py"]), _phase(3, "Third", ["old.py"])]),
                ("PHASE_SEQ", "CONTIGUOUS", "UNKNOWN", "INVALID"),
            ),
            (
                _plan([_phase(1, "First", ["app.py"], depends_on=[2]), _phase(2, "Second", ["old.py"])]),
                ("DEPENDS_ON", "DEPENDENCY", "INVALID"),
            ),
            (
                _plan([_phase(1, "Add mul", ["*.py"])]),
                ("WILDCARD", "INVALID_PATH", "PATH"),
            ),
            (
                _plan([_phase(1, "Add mul", ["app.py"])], unexpected_top_field=True),
                ("UNKNOWN_FIELD",),
            ),
        ]
        for bad_plan, expected in cases:
            _expect_error(lambda p=bad_plan: env.orch.save_roadmap(loop_id, p), expected)

        # No roadmap row should have been accepted for bad plans.
        state = env.orch.get_loop_state(loop_id)
        assert state["roadmap"] is None


def test_plan_gate_block_revise_approve_and_cache_isolation(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        _enter_deep(env)
        loop_id = _start_loop(env)
        plan = _plan([_phase(1, "Add mul", ["app.py"])])
        saved = env.orch.save_roadmap(loop_id, plan)
        rm1 = saved["roadmap_id"]
        task1 = saved["plan_gate_task_id"]
        assert rm1 and task1

        again = env.orch.request_plan_gate(loop_id)
        assert again["ok"] is True
        assert again.get("already_requested") is True

        pkg = env.svc.get_review_package(task_id=task1)
        loop_ctx = pkg.get("loop_context")
        assert isinstance(loop_ctx, Mapping)
        assert loop_ctx["gate_type"] == "plan"
        assert loop_ctx["target_id"] == rm1
        assert loop_ctx.get("untrusted_data_notice") == UNTRUSTED_DATA_NOTICE
        assert loop_ctx.get("expected_loop_action", {}).get("gate_type") == "plan"

        # Invalid loop_action is rejected without marking the task READY.
        bad = env.svc.submit_verdict(
            task_id=task1,
            snapshot_hash=_package_snapshot_hash(pkg),
            verdict="BLOCK",
            summary_one_line="bad loop action",
            advice_for_ag="bad",
            issues=[],
            user_confirmed=True,
            loop_action={"gate_type": "plan"},
        )
        assert bad["accepted"] is False
        assert "LOOP_ACTION" in str(bad.get("error_code") or bad.get("error") or "")
        assert env.daemon.db.get_task(task1)["review_state"] != "READY"

        block_resp, _ = _submit_gate_verdict(
            env,
            task1,
            verdict="BLOCK",
            gate_type="plan",
            target_id=rm1,
            recommendation="revise",
            advice="Revise roadmap",
            issues=[{"severity": "high", "file": "app.py", "message": "missing mul phase"}],
        )
        assert block_resp["verdict"] == "BLOCK"
        assert block_resp.get("loop_action", {}).get("target_id") == rm1

        _expect_error(
            lambda: env.orch.approve_roadmap(loop_id, roadmap_id=rm1, user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        _expect_error(
            lambda: env.orch.approve_roadmap(loop_id, roadmap_id=rm1, user_confirmed=True),
            ("PLAN_GATE_BLOCKED",),
        )

        # Re-saving a revised roadmap with unchanged workspace snapshot must not
        # inherit the previous roadmap's cached BLOCK verdict.
        saved2 = env.orch.save_roadmap(
            loop_id, _plan([_phase(1, "Add mul", ["app.py"], notes="revised")])
        )
        rm2 = saved2["roadmap_id"]
        task2 = saved2["plan_gate_task_id"]
        assert rm2 != rm1
        assert task2 and task2 != task1
        task2_row = env.daemon.db.get_task(task2)
        assert task2_row["verdict"] != "BLOCK"
        assert task2_row["review_state"] != "READY"

        approved = env.orch.approve_roadmap(loop_id, roadmap_id=rm2, user_confirmed=True)
        assert approved["ok"] is True
        assert approved["roadmap"]["status"] == "approved"
        assert len(approved["phases"]) == 1
        state = env.orch.get_loop_state(loop_id)
        assert state["next_action"] == "stage_order"
        assert not any(b.get("code") == "PLAN_GATE_BLOCKED" for b in state.get("blocking") or [])


# ---------------------------------------------------------------------------
# 3. Mode A deterministic ops + two-phase Diff Gate / acceptance flow
# ---------------------------------------------------------------------------


def test_mode_a_two_phases_ops_diff_gate_and_acceptance(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(
            env,
            [
                _phase(1, "Add helpers", ["app.py", "block.py", "new_helper.py"]),
                _phase(2, "Remove legacy", ["old.py"], depends_on=[1]),
            ],
        )
        by_seq = {p["phase_seq"]: p["phase_id"] for p in approved["phases"]}
        p1, p2 = by_seq[1], by_seq[2]

        order2 = _make_order(
            ["old.py"],
            [
                {
                    "op": "delete_file",
                    "file": "old.py",
                    "expected_file_sha256": _sha(env.ws / "old.py"),
                }
            ],
        )
        _expect_error(
            lambda: env.orch.stage_order(loop_id, p2, order2),
            ("DEPENDENCY_NOT_ACCEPTED",),
        )

        order1 = _make_order(
            ["app.py", "block.py", "new_helper.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                ),
                {
                    "op": "replace_block_by_anchor",
                    "file": "block.py",
                    "expected_file_sha256": _sha(env.ws / "block.py"),
                    "start_anchor": "# START_BLOCK",
                    "end_anchor": "# END_BLOCK",
                    "new_text": "# START_BLOCK\nNEW = 42\n# END_BLOCK",
                },
                {
                    "op": "create_file",
                    "file": "new_helper.py",
                    "new_text": "def triple(x):\n    return x * 3\n",
                },
            ],
            verify_cmds=[
                {
                    "cmd_id": "python_syntax",
                    "args": ["app.py", "block.py", "new_helper.py"],
                }
            ],
        )

        # Stage through remote MCP while in deep mode; local human confirms.
        staged = env.svc.loop_write_op(
            action="stage_order",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
            order=order1,
        )
        assert staged["ok"] is True, staged
        assert staged["requires_user_confirmation"] is True
        order_id = staged["order_id"]
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "ORDER_PENDING_CONFIRM"
        assert "def mul" not in (env.ws / "app.py").read_text(encoding="utf-8")

        _expect_error(
            lambda: env.orch.confirm_order(loop_id, order_id, user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        assert "def mul" not in (env.ws / "app.py").read_text(encoding="utf-8")

        confirmed = env.orch.confirm_order(loop_id, order_id, user_confirmed=True)
        assert confirmed["ok"] is True
        _wait_idle(env)

        state = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(state, p1)["state"] == "TESTS_PASSED"
        assert any(
            b.get("code") == "PHASE_AWAITING_DIFF_GATE_OR_ACCEPTANCE"
            for b in state.get("blocking") or []
        )
        assert state["next_action"] == "request_diff_gate_or_accept"

        report = env.svc.loop_read_op(
            action="get_report",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
        )
        rep = report["report"]
        assert rep["status"] == "passed"
        assert rep["verify_exit_code"] == 0
        assert not rep.get("restored_from_savepoint")
        assert "def mul" in (env.ws / "app.py").read_text(encoding="utf-8")
        assert "NEW = 42" in (env.ws / "block.py").read_text(encoding="utf-8")
        assert (env.ws / "new_helper.py").read_text(encoding="utf-8") == (
            "def triple(x):\n    return x * 3\n"
        )
        assert (env.ws / "old.py").exists()
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"

        # Local user opens Diff Gate; idempotent on repeat.
        req = env.orch.request_diff_gate(loop_id, p1)
        assert req["ok"] is True and req["task_id"]
        diff_task = req["task_id"]
        again = env.orch.request_diff_gate(loop_id, p1)
        assert again["ok"] is True
        assert again.get("already_requested") is True
        assert again["task_id"] == diff_task

        diff_pkg = env.svc.get_review_package(task_id=diff_task)
        diff_ctx = diff_pkg.get("loop_context") or {}
        assert diff_ctx.get("gate_type") == "diff"
        assert diff_ctx.get("target_id") == p1
        assert diff_ctx.get("untrusted_data_notice") == UNTRUSTED_DATA_NOTICE

        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=True),
            ("DIFF_GATE_PENDING",),
        )
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "DIFF_GATE_PENDING"

        resp, _ = _submit_gate_verdict(
            env,
            diff_task,
            verdict="PASS",
            gate_type="diff",
            target_id=p1,
            recommendation="approve",
            advice="diff is clean",
        )
        assert resp["verdict"] == "PASS"
        accepted = env.orch.accept_phase(loop_id, p1, user_confirmed=True, reason="ok")
        assert accepted["ok"] is True
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PHASE_ACCEPTED"
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"

        # Phase 2 depends on accepted phase 1; delete_file op + WARN diff gate.
        _, p2_row, _ = _stage_and_run(env, loop_id, p2, order2)
        assert p2_row["state"] == "TESTS_PASSED"
        assert not (env.ws / "old.py").exists()
        req2 = env.orch.request_diff_gate(loop_id, p2)
        diff_task2 = req2["task_id"]
        resp2, _ = _submit_gate_verdict(
            env,
            diff_task2,
            verdict="WARN",
            gate_type="diff",
            target_id=p2,
            recommendation="approve",
            advice="minor style note only",
        )
        assert resp2["verdict"] == "WARN"
        acc2 = env.orch.accept_phase(loop_id, p2, user_confirmed=True)
        assert acc2["ok"] is True

        final = env.orch.get_loop_state(loop_id)
        assert final["progress"]["total"] == 2
        assert final["progress"]["accepted"] == 2
        assert final["next_action"] == "seal_or_complete"
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"


# ---------------------------------------------------------------------------
# 4. Failure restore, same-error streak -> escalation, Diff Gate BLOCK
# ---------------------------------------------------------------------------


def test_failed_order_restores_savepoint_and_escalates_then_recovers(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Broken edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        original_app = (env.ws / "app.py").read_text(encoding="utf-8")
        bad_order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b)\n    return a + b\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )

        states = []
        for attempt in range(1, 4):
            _, row, st = _stage_and_run(env, loop_id, p1, bad_order)
            expected_state = "FAILED_RETRYABLE" if attempt < 3 else "ESCALATED"
            assert row["state"] == expected_state, row
            assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app
            assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
            report = env.svc.loop_read_op(
                action="get_report",
                workspace_path=str(env.ws),
                loop_run_id=loop_id,
                phase_id=p1,
            )
            rep = report["report"]
            assert rep["status"] == "failed"
            assert bool(rep.get("restored_from_savepoint")) is True
            assert rep["same_error_streak"] == attempt
            assert rep.get("error_sig")
            states.append(st)

        escalated_state = states[-1]
        assert _phase_by_id(escalated_state, p1)["same_error_streak"] >= 3
        assert any(
            b.get("code") == "PHASE_ESCALATED"
            for b in escalated_state.get("blocking") or []
        )
        events = env.orch.store.list_events(loop_id, limit=200)
        event_types = {str(ev.get("event_type") or "") for ev in events}
        assert "loop_escalation_alert" in event_types
        assert "loop_report_ready" in event_types

        esc_task = _phase_by_id(escalated_state, p1).get("review_task_id")
        assert esc_task
        esc_pkg = env.svc.get_review_package(task_id=esc_task)
        esc_ctx = esc_pkg.get("loop_context") or {}
        assert esc_ctx.get("gate_type") == "escalation"
        assert esc_ctx.get("target_id") == p1
        assert esc_ctx.get("untrusted_data_notice") == UNTRUSTED_DATA_NOTICE

        good_order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef square(x):\n    return x * x\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        _, good_row, _ = _stage_and_run(env, loop_id, p1, good_order)
        assert good_row["state"] == "TESTS_PASSED"
        assert "def square" in (env.ws / "app.py").read_text(encoding="utf-8")
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"


def test_diff_gate_block_prevents_acceptance(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        _, row, _ = _stage_and_run(env, loop_id, p1, order)
        assert row["state"] == "TESTS_PASSED"

        req = env.orch.request_diff_gate(loop_id, p1)
        diff_task = req["task_id"]
        resp, _ = _submit_gate_verdict(
            env,
            diff_task,
            verdict="BLOCK",
            gate_type="diff",
            target_id=p1,
            recommendation="rollback",
            advice="logic defect",
            issues=[{"severity": "high", "file": "app.py", "message": "wrong result"}],
        )
        assert resp["verdict"] == "BLOCK"

        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=True),
            ("DIFF_GATE_BLOCKED",),
        )
        prop = env.svc.loop_write_op(
            action="propose_accept_phase",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
        )
        assert prop["ok"] is False
        assert prop["error_code"] == "DIFF_GATE_BLOCKED"
        state = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(state, p1)["state"] == "DIFF_GATE_PENDING"
        assert not any(
            a.get("decision") == "accepted" and a.get("user_confirmed")
            for a in env.orch.store.list_acceptances(p1)
        )


# ---------------------------------------------------------------------------
# 5. Stale snapshot, rollback, propose/reject/cancel
# ---------------------------------------------------------------------------


def test_acceptance_stale_rollback_reject_cancel_and_propose(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        original_app = (env.ws / "app.py").read_text(encoding="utf-8")
        updated_app = (
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n"
        )

        def order_current() -> dict[str, Any]:
            return _make_order(
                ["app.py"],
                [_replace_exact(env.ws, "app.py", original_app, updated_app)],
                verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
            )

        _, row, _ = _stage_and_run(env, loop_id, p1, order_current())
        assert row["state"] == "TESTS_PASSED"

        # propose_accept_phase moves to WAIT_USER_ACCEPT but never accepts.
        prop = env.svc.loop_write_op(
            action="propose_accept_phase",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
        )
        assert prop["ok"] is True
        assert prop.get("auto_accepted") is False
        assert prop.get("requires_user_confirmation") is True
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "WAIT_USER_ACCEPT"

        # Manual workspace drift -> SNAPSHOT_STALE, phase becomes STALE.
        (env.ws / "app.py").write_text(original_app + "# manual drift\n", encoding="utf-8")
        _expect_error(
            lambda: env.orch.accept_phase(loop_id, p1, user_confirmed=True),
            ("SNAPSHOT_STALE",),
        )
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "STALE"

        _expect_error(
            lambda: env.orch.rollback_phase(loop_id, p1, user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        rolled = env.orch.rollback_phase(loop_id, p1, user_confirmed=True, reason="drift")
        assert rolled["ok"] is True
        assert rolled["restored_files"]
        assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "ROLLED_BACK"

        _, row2, _ = _stage_and_run(env, loop_id, p1, order_current())
        assert row2["state"] == "TESTS_PASSED"
        rejected = env.orch.reject_phase(
            loop_id, p1, user_confirmed=True, reason="needs another approach"
        )
        assert rejected["ok"] is True
        assert rejected["acceptance"]["decision"] == "rejected"
        state_rej = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(state_rej, p1)["state"] == "FAILED_RETRYABLE"
        assert not _phase_by_id(state_rej, p1).get("review_task_id")

        staged = env.orch.stage_order(loop_id, p1, order_current())
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "ORDER_PENDING_CONFIRM"
        cancelled = env.orch.cancel_phase(loop_id, p1, reason="not needed")
        assert cancelled.get("cancelled") is True
        st_cancel = env.orch.get_loop_state(loop_id)
        assert _phase_by_id(st_cancel, p1)["state"] == "CANCELLED"
        latest_order = env.orch.store.get_order(staged["order_id"])
        assert latest_order["status"] == "cancelled"
        assert (env.ws / "app.py").read_text(encoding="utf-8") == updated_app
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"


# ---------------------------------------------------------------------------
# 6. Order contract guards, remote valve isolation, preflight zero-write
# ---------------------------------------------------------------------------


def test_order_contract_guards_remote_valves_and_preflight_zero_write(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        original_app = "def add(a, b):\n    return a + b\n"
        valid_replace = _replace_exact(
            env.ws, "app.py", original_app, original_app + "\ndef sub(a, b):\n    return a - b\n"
        )

        bad_cases: list[tuple[dict[str, Any], tuple[str, ...]]] = [
            (_make_order(["app.py"], [valid_replace], mode="B"), ("MODE_B_DISABLED",)),
            (
                _make_order(
                    ["app.py"],
                    [valid_replace],
                    verify_cmds=[{"cmd_id": "rm_rf", "args": []}],
                ),
                ("UNREGISTERED", "VERIFY"),
            ),
            (
                _make_order(
                    ["app.py"],
                    [valid_replace],
                    verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py; rm -rf /"]}],
                ),
                ("SHELL", "ARG", "INJECT", "INVALID"),
            ),
            (
                _make_order(
                    ["app.py"],
                    [valid_replace],
                    verify_cmds=[{"cmd_id": "python_syntax", "args": ["--help"]}],
                ),
                ("SHELL", "ARG", "INJECT", "INVALID"),
            ),
            (
                _make_order(
                    ["keep.txt"],
                    [
                        {
                            "op": "replace_exact",
                            "file": "keep.txt",
                            "expected_file_sha256": _sha(env.ws / "keep.txt"),
                            "old_text": "user-dirty-change",
                            "new_text": "x",
                        }
                    ],
                ),
                ("OUT_OF_SCOPE_ALLOWED_FILES",),
            ),
            (
                _make_order(
                    ["app.py"],
                    [
                        {
                            "op": "replace_exact",
                            "file": "keep.txt",
                            "expected_file_sha256": _sha(env.ws / "keep.txt"),
                            "old_text": "user-dirty-change",
                            "new_text": "x",
                        }
                    ],
                ),
                ("OUT_OF_SCOPE_EDIT",),
            ),
            (
                _make_order(
                    ["app.py"],
                    [
                        {
                            "op": "create_file",
                            "file": "app.py",
                            "new_text": "x",
                            "expected_file_sha256": "0" * 64,
                        }
                    ],
                ),
                ("UNEXPECTED_HASH",),
            ),
            (_make_order(["app.py"], []), ("MISSING_EDITS",)),
        ]
        for bad_order, expected in bad_cases:
            _expect_error(lambda o=bad_order: env.orch.stage_order(loop_id, p1, o), expected)
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PLANNED"
        assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app

        staged = env.svc.loop_write_op(
            action="stage_order",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
            order=_make_order(
                ["app.py"],
                [valid_replace],
                verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
            ),
        )
        assert staged["ok"] is True
        _expect_error(
            lambda: env.orch.confirm_order(loop_id, staged["order_id"], user_confirmed=False),
            ("USER_CONFIRMATION_REQUIRED",),
        )
        assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app

        # Remote MCP cannot invoke local-only human valves or diff gate triggers.
        for valve in (
            "accept_phase",
            "reject_phase",
            "rollback_phase",
            "request_diff_gate",
            "confirm_order",
        ):
            res = env.svc.loop_write_op(
                action=valve,
                workspace_path=str(env.ws),
                loop_run_id=loop_id,
                phase_id=p1,
            )
            assert res["ok"] is False, (valve, res)
            assert res["error_code"] == "ACTION_NOT_ALLOWED", (valve, res)

        cancel_res = env.orch.cancel_phase(loop_id, p1, reason="cleanup")
        assert cancel_res.get("cancelled") is True

        # Mode A preflight mismatch must abort with zero disk writes.
        bad_match = _make_order(
            ["app.py"],
            [
                {
                    "op": "replace_exact",
                    "file": "app.py",
                    "expected_file_sha256": _sha(env.ws / "app.py"),
                    "old_text": "this text is absent",
                    "new_text": "x",
                }
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        _, row, _ = _stage_and_run(env, loop_id, p1, bad_match)
        assert row["state"] == "FAILED_RETRYABLE"
        assert (env.ws / "app.py").read_text(encoding="utf-8") == original_app
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"
        report = env.svc.loop_read_op(
            action="get_report",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            phase_id=p1,
        )
        rep = report["report"]
        assert rep["status"] == "failed"
        # Preflight mismatch aborts before any write; files above prove zero-write.
        assert rep.get("failure_reason") or rep.get("error_sig")
        assert not rep.get("restored_from_savepoint")


# ---------------------------------------------------------------------------
# 7. Handoff snapshot / resume into a new session + interrupt recovery
# ---------------------------------------------------------------------------


def test_handoff_snapshot_resume_new_session_and_stale_detection(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        _, row, _ = _stage_and_run(env, loop_id, p1, order)
        assert row["state"] == "TESTS_PASSED"
        accepted = env.orch.accept_phase(loop_id, p1, user_confirmed=True)
        assert accepted["ok"] is True
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "PHASE_ACCEPTED"

        snapshot = env.orch.create_handoff_snapshot(loop_id, trigger_reason="manual")
        assert snapshot["ok"] is True
        assert snapshot["snapshot_id"]
        data = snapshot["snapshot_data"]
        assert data["original_goal"] == "Implement math helpers"
        assert data["completed_work"] and data["completed_work"][0]["phase_seq"] == 1
        assert "app.py" in data["important_files"]
        assert data["non_reversible_constraints"]
        assert loop_id in data["next_session_start_instruction"]
        assert data["base_snapshot_hash"]

        sess2 = env.daemon.db.create_session(
            ag_session_id="ag-r15-2",
            workspace_id=env.workspace_id,
            workspace_path=str(env.resolved),
        )
        sid2 = sess2["advisor_session_id"]
        resumed = env.orch.resume_loop(loop_id, sid2)
        assert resumed["ok"] is True
        assert resumed["collab_mode"] == "deep"
        assert resumed["active_loop_id"] == loop_id
        assert resumed["snapshot_id"] == snapshot["snapshot_id"]
        assert resumed["stale"] is False
        assert env.daemon.db.get_session(sid2)["collab_mode"] == "deep"
        assert env.daemon.db.get_session(sid2)["active_loop_id"] == loop_id
        old_session = env.daemon.db.get_session(env.adv_id)
        assert old_session is not None and old_session["active_loop_id"] is None

        st2 = env.svc.loop_read_op(
            action="get_state",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            advisor_session_id=sid2,
        )
        assert st2["ok"] is True
        assert st2["active_loop_id"] == loop_id
        assert st2["collab_mode"] == "deep"
        assert (st2.get("latest_snapshot") or {}).get("snapshot_id") == snapshot["snapshot_id"]
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"

        # Out-of-band edit after snapshot -> resume reports stale without mutating files.
        (env.ws / "app.py").write_text(
            (env.ws / "app.py").read_text(encoding="utf-8") + "# post-snapshot edit\n",
            encoding="utf-8",
        )
        resumed_stale = env.orch.resume_loop(loop_id, sid2)
        assert resumed_stale["ok"] is True
        assert resumed_stale["stale"] is True
        assert (env.ws / "keep.txt").read_text(encoding="utf-8") == "user-dirty-change\n"


def test_recover_interrupted_marks_executing_phase_and_running_order(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [
                _replace_exact(
                    env.ws,
                    "app.py",
                    "def add(a, b):\n    return a + b\n",
                    "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                )
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        staged = env.orch.stage_order(loop_id, p1, order)
        order_id = staged["order_id"]
        env.orch.store.update_order(order_id, status="running")
        env.orch.store.update_phase(p1, state="EXECUTING")

        recovered = env.orch.recover_interrupted()
        assert recovered["ok"] is True
        assert p1 in recovered["interrupted_phases"]
        assert order_id in recovered["interrupted_orders"]
        assert recovered["count"] >= 1
        assert env.orch.store.get_phase(p1)["state"] == "INTERRUPTED"
        assert env.orch.store.get_order(order_id)["status"] == "interrupted"
        events = env.orch.store.list_events(loop_id, limit=200)
        assert any(ev.get("event_type") == "phase_interrupted" for ev in events)

        # Idempotent on a second recovery pass.
        again = env.orch.recover_interrupted()
        assert again["ok"] is True
        assert again["count"] == 0


# ---------------------------------------------------------------------------
# 8. Remote read ops, redaction, kill switch and verdict contract
# ---------------------------------------------------------------------------


def test_remote_read_redaction_kill_switch_and_verdict_contract(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(env, [_phase(1, "Edit", ["app.py"])])

        bad_read = env.svc.loop_read_op(
            action="drop_table", workspace_path=str(env.ws), loop_run_id=loop_id
        )
        assert bad_read["ok"] is False
        assert bad_read["error_code"] == "INVALID_ACTION"

        state = env.svc.loop_read_op(
            action="get_state", workspace_path=str(env.ws), loop_run_id=loop_id
        )
        assert state["ok"] is True
        assert state["loop_run_id"] == loop_id
        assert state["untrusted_data_notice"] == UNTRUSTED_DATA_NOTICE
        assert state["next_action"] == "stage_order"
        assert isinstance(state["events"], list)
        assert state.get("next_since_event_id") is not None

        # Untrusted workdir diff in recon must be redacted.
        (env.ws / "keep.txt").write_text(
            "user-dirty-change\nAWS_KEY = AKIAIOSFODNN7EXAMPLE\n", encoding="utf-8"
        )
        recon = env.svc.loop_read_op(
            action="get_recon", workspace_path=str(env.ws), loop_run_id=loop_id
        )
        assert recon["ok"] is True
        dumped = json.dumps(recon, ensure_ascii=False, default=str)
        assert "AKIAIOSFODNN7EXAMPLE" not in dumped
        assert "[REDACTED:" in dumped
        assert recon["workdir_diff"]["has_changes"] is True

        # Kill Switch blocks writes, keeps reads available.
        env.daemon.kill_switch.set_paused(True)
        try:
            paused = env.svc.loop_write_op(
                action="save_roadmap",
                workspace_path=str(env.ws),
                loop_run_id=loop_id,
                plan=_plan([_phase(1, "Paused", ["app.py"])]),
            )
            assert paused["ok"] is False
            assert paused["error_code"] in ("WRITE_PAUSED", "WRITES_PAUSED")
            paused_state = env.svc.loop_read_op(
                action="get_state", workspace_path=str(env.ws), loop_run_id=loop_id
            )
            assert paused_state["ok"] is True
            assert paused_state["writes_paused"] is True
            _expect_error(
                lambda: env.orch.approve_roadmap(loop_id, user_confirmed=True),
                ("WRITES_PAUSED",),
            )
        finally:
            env.daemon.kill_switch.set_paused(False)

        # Verdict contract: unknown top-level field and malformed loop_action rejected.
        saved = env.svc.loop_write_op(
            action="save_roadmap",
            workspace_path=str(env.ws),
            loop_run_id=loop_id,
            plan=_plan([_phase(1, "Revised", ["app.py"])]),
        )
        assert saved["ok"] is True
        task_id = saved["plan_gate_task_id"]
        pkg = env.svc.get_review_package(task_id=task_id)
        snap = _package_snapshot_hash(pkg)
        unknown = env.daemon.verdict_validator.validate_and_store(
            {
                "task_id": task_id,
                "snapshot_hash": snap,
                "verdict": "PASS",
                "summary_one_line": "extra key test",
                "advice_for_ag": "x",
                "issues": [],
                "user_confirmed": True,
                "unexpected_top": 1,
            }
        )
        assert unknown.accepted is False
        assert "UNKNOWN" in str(unknown.error_code or unknown.error)
        assert env.daemon.db.get_task(task_id)["review_state"] != "READY"

        bad_action = env.svc.submit_verdict(
            task_id=task_id,
            snapshot_hash=snap,
            verdict="PASS",
            summary_one_line="bad action",
            advice_for_ag="x",
            issues=[],
            user_confirmed=True,
            loop_action={"gate_type": "plan"},
        )
        assert bad_action["accepted"] is False
        assert "LOOP_ACTION" in str(bad_action.get("error_code") or bad_action.get("error"))
        assert env.daemon.db.get_task(task_id)["review_state"] != "READY"

        ok_resp = env.svc.submit_verdict(
            task_id=task_id,
            snapshot_hash=snap,
            verdict="PASS",
            summary_one_line="plan ok",
            advice_for_ag="ok",
            issues=[],
            user_confirmed=True,
            loop_action={
                "gate_type": "plan",
                "target_id": saved["roadmap_id"],
                "accept_recommendation": "approve",
            },
        )
        assert ok_resp["accepted"] is True
        assert ok_resp["verdict"] == "PASS"
        assert ok_resp.get("loop_action", {}).get("gate_type") == "plan"


# ---------------------------------------------------------------------------
# 9. Local HTTP routes, local loop op bridge and static overlay UI markers
# ---------------------------------------------------------------------------


def test_loop_http_routes_and_local_loop_op_bridge(tmp_path: Path) -> None:
    with r15_daemon(tmp_path, startup=True) as env:
        runtime = json.loads((env.home / "runtime.json").read_text(encoding="utf-8"))
        headers = {"Authorization": f"Bearer {runtime['local_token']}"}
        client = TestClient(
            create_local_app(env.daemon),
            base_url=f"http://127.0.0.1:{env.cfg.local_port}",
        )
        try:
            mode_resp = client.post(
                f"/api/sessions/{env.adv_id}/mode",
                json={"mode": "deep"},
                headers=headers,
            )
            assert mode_resp.status_code == 200, mode_resp.text
            assert mode_resp.json().get("collab_mode") == "deep"

            start_resp = client.post(
                "/api/loops/start",
                json={"advisor_session_id": env.adv_id, "root_goal": "HTTP loop"},
                headers=headers,
            )
            assert start_resp.status_code == 200, start_resp.text
            start_body = start_resp.json()
            loop_id = start_body.get("loop_run_id") or start_body["loop"]["loop_run_id"]

            state_resp = client.get(f"/api/loops/{loop_id}", headers=headers)
            assert state_resp.status_code == 200, state_resp.text
            state_body = state_resp.json()
            assert state_body["ok"] is True
            assert state_body["untrusted_data_notice"] == UNTRUSTED_DATA_NOTICE

            read_resp = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "read",
                    "action": "get_state",
                    "workspace_path": str(env.ws),
                    "loop_run_id": loop_id,
                    "advisor_session_id": env.adv_id,
                },
                headers=headers,
            )
            assert read_resp.status_code == 200, read_resp.text
            assert read_resp.json()["ok"] is True
            assert read_resp.json()["loop_run_id"] == loop_id

            write_resp = client.post(
                "/api/mcp/advisor_loop_op",
                json={
                    "op": "write",
                    "action": "save_roadmap",
                    "workspace_path": str(env.ws),
                    "loop_run_id": loop_id,
                    "advisor_session_id": env.adv_id,
                    "plan": _plan([_phase(1, "HTTP phase", ["app.py"])]),
                },
                headers=headers,
            )
            assert write_resp.status_code == 200, write_resp.text
            write_body = write_resp.json()
            assert write_body["ok"] is True
            roadmap_id = write_body["roadmap_id"]

            no_confirm = client.post(
                f"/api/loops/{loop_id}/roadmap/approve",
                json={"roadmap_id": roadmap_id, "user_confirmed": False},
                headers=headers,
            )
            assert no_confirm.status_code == 409, no_confirm.text

            approved = client.post(
                f"/api/loops/{loop_id}/roadmap/approve",
                json={"roadmap_id": roadmap_id, "user_confirmed": True},
                headers=headers,
            )
            assert approved.status_code == 200, approved.text
            assert approved.json()["ok"] is True

            unauth = client.get(f"/api/loops/{loop_id}")
            assert unauth.status_code in (401, 403)
        finally:
            client.close()


def test_static_overlay_loop_ui_markers() -> None:
    root = Path(__file__).resolve().parent.parent
    main_jsx = (root / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    bundle_js = (root / "daemon" / "static" / "overlay" / "bundle.js").read_text(
        encoding="utf-8"
    )

    for label in (
        "日常咨询",
        "深度合作",
        "审方案",
        "审改动",
        "封存",
        "接续",
        "审批路线图",
        "放行执行",
        "验收通过",
        "打回修正",
        "中止并回滚",
        "深度面板",
        "后台运行中",
    ):
        assert label in main_jsx, f"main.jsx missing label: {label}"

    for marker in (
        "collab_mode_changed",
        "loop_state_changed",
        "loop_order_staged",
        "loop_report_ready",
        "loop_escalation_alert",
        "loop_acceptance_required",
        "loop_command",
        "sendLoopCommand",
    ):
        assert marker in main_jsx, f"main.jsx missing marker: {marker}"

    for marker in (
        "loop_command",
        "collab_mode_changed",
        "loop_state_changed",
        "loop_order_staged",
        "loop_report_ready",
        "loop_escalation_alert",
        "loop_acceptance_required",
    ):
        assert marker in bundle_js, f"bundle.js missing marker: {marker}"
