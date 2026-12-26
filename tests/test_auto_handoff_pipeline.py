"""R6 acceptance tests: fast Gemini <-> Antigravity auto-handoff pipeline.

Covers:
- Debounce merge / supersede + background package prewarm + redacted cache hit
- Five identical snapshot triggers collapse into one dispatch/submit
- Ten continuous auto rounds with P95 latency under 800ms
- Five bridge disconnect injections + restart recovery with zero loss
- safe_auto guards: cooldown, diff cap, max auto rounds, mode off, Kill Switch
- Dispatch ack retry/backoff exhaustion and full handoff state lifecycle
- SQLite v1 -> v2 migration preserving existing rows
- Overlay / bridge / content static integration markers
- Lightweight Node hook forwarder runtime round-trip, fail-safe, timeout
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.auto_handoff import AutoHandoffManager  # noqa: E402
from daemon.config import AdvisorConfig  # noqa: E402
from daemon.contracts import HandoffState, TriggerType  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.git_context import GitContextBuilder  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from daemon.snapshot_manager import SnapshotManager  # noqa: E402

FAKE_SECRET = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"


# ---------------------------------------------------------------------------
# Small git repo / waiting helpers
# ---------------------------------------------------------------------------


def git_run(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def make_repo(base: Path) -> Path:
    repo = (base / "repo").resolve()
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        git_run(repo, "init")
        git_run(repo, "config", "user.email", "advisor-r6-test@example.com")
        git_run(repo, "config", "user.name", "Advisor R6 Test")
        git_run(repo, "config", "core.autocrlf", "false")
        (repo / "app.py").write_text('def greet():\n    return "hello"\n', encoding="utf-8")
        (repo / "README.md").write_text("# R6 test repo\n", encoding="utf-8")
        git_run(repo, "add", ".")
        git_run(repo, "commit", "-m", "initial commit")
    return repo


def edit_repo(repo: Path, marker: str) -> None:
    (repo / "app.py").write_text(
        "def greet():\n"
        f'    token = "{FAKE_SECRET}"\n'
        f'    return "hello changed {marker}"\n',
        encoding="utf-8",
    )


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 5.0,
    interval: float = 0.004,
    desc: str = "condition",
) -> Any:
    deadline = time.perf_counter() + timeout
    last_error: Exception | None = None
    while time.perf_counter() < deadline:
        try:
            value = predicate()
        except Exception as exc:  # pragma: no cover - diagnostic path
            last_error = exc
            value = None
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {desc}; last_error={last_error!r}")


# ---------------------------------------------------------------------------
# Lightweight stub daemon using real config / DB / snapshots / git context
# ---------------------------------------------------------------------------


class StubWsHub:
    def __init__(self) -> None:
        self.connected = True

    def has_role(self, role: str) -> bool:
        return bool(self.connected and role == "pwa_bridge")


class StubKillSwitch:
    def __init__(self) -> None:
        self.paused = False

    def is_paused(self) -> bool:
        return bool(self.paused)


class StubMemoryStore:
    def list(self, workspace_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        return []


R6_DEFAULT_CFG: dict[str, Any] = {
    "auto_submit_mode": "safe_auto",
    "auto_handoff_debounce_ms": 30,
    "auto_handoff_cooldown_seconds": 0.0,
    "auto_handoff_max_diff_lines": 1000,
    "auto_handoff_max_auto_rounds": 20,
    "auto_handoff_max_retries": 3,
    "auto_handoff_retry_backoff_ms": 20,
    "auto_handoff_cache_ttl_seconds": 120,
}


class StubDaemon:
    def __init__(self, repo: Path, db_path: Path, **cfg_overrides: Any) -> None:
        cfg: dict[str, Any] = {
            "allowed_workspaces": [str(repo)],
            "db_path": str(db_path),
            **R6_DEFAULT_CFG,
        }
        cfg.update(cfg_overrides)
        self.config = AdvisorConfig(**cfg)
        self.db = Database(self.config.db_path)
        self.snapshot_manager = SnapshotManager(self.config)
        self.git_context = GitContextBuilder(self.config, self.snapshot_manager)
        self.memory_store = StubMemoryStore()
        self.ws_hub = StubWsHub()
        self.kill_switch = StubKillSwitch()
        self.op_lock = threading.RLock()
        self.logs: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.overlays: list[dict[str, Any]] = []
        self.dispatches: list[dict[str, Any]] = []
        self._remote_soft_tools_disabled = False
        self._closed = False
        self.auto_handoff = AutoHandoffManager(self)

    def log(
        self,
        workspace_id: str,
        log_type: str,
        title: str,
        detail: Any = None,
        *,
        advisor_session_id: str | None = None,
        task_id: str | None = None,
        duration_ms: int = 0,
    ) -> None:
        self.logs.append(
            {
                "workspace_id": workspace_id,
                "log_type": log_type,
                "title": title,
                "detail": detail,
                "advisor_session_id": advisor_session_id,
                "task_id": task_id,
                "duration_ms": duration_ms,
            }
        )

    def emit_event(
        self,
        event_type: str,
        payload: Any,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> None:
        self.events.append(
            {
                "type": event_type,
                "payload": payload,
                "workspace_id": workspace_id,
                "advisor_session_id": advisor_session_id,
            }
        )

    def _overlay_publish(self, payload: dict[str, Any]) -> None:
        self.overlays.append(payload)

    def _audit_workspace_id(self) -> str:
        return "workspace_r6_test"

    def record_remote_activity(self) -> None:
        return None

    def remote_soft_tool_gate_active(self) -> bool:
        return False

    def build_review_prompt(self, task: Mapping[str, Any], mode: str = "review") -> str:
        return (
            f"/ag-advisor @antigravity-gemini-advisor-remote review task {task.get('task_id')} "
            f"stage={task.get('stage')} snapshot={str(task.get('snapshot_hash') or '')[:12]}"
        )

    def _dispatch_prompt_now(self, **kwargs: Any) -> dict[str, Any]:
        session = kwargs.get("session") or {}
        delivered = bool(self.ws_hub.has_role("pwa_bridge"))
        record = {
            "delivered": delivered,
            "session_id": session.get("advisor_session_id") if isinstance(session, Mapping) else None,
            "mode": kwargs.get("mode"),
            "task_id": kwargs.get("task_id"),
            "handoff_id": kwargs.get("handoff_id"),
            "idempotency_key": kwargs.get("idempotency_key"),
            "auto_submit_mode": kwargs.get("auto_submit_mode"),
            "stage": kwargs.get("stage"),
            "snapshot_hash": kwargs.get("snapshot_hash"),
            "prompt": kwargs.get("prompt"),
            "ensure_tunnel": kwargs.get("ensure_tunnel"),
            "notify_missing_bridge": kwargs.get("notify_missing_bridge"),
        }
        self.dispatches.append(record)
        if not delivered:
            return {"dispatched": False, "error": "BRIDGE_OFFLINE"}
        return {"dispatched": True, "task_id": kwargs.get("task_id"), "handoff_id": kwargs.get("handoff_id")}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.auto_handoff.shutdown()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass


@pytest.fixture
def daemon_factory(tmp_path: Path):
    created: list[StubDaemon] = []

    def _create(repo: Path, db_path: Path | None = None, **cfg_overrides: Any) -> StubDaemon:
        if db_path is None:
            db_path = tmp_path / f"r6_test_{len(created) + 1}.sqlite3"
        daemon = StubDaemon(repo, db_path, **cfg_overrides)
        created.append(daemon)
        return daemon

    yield _create
    for daemon in reversed(created):
        daemon.close()


def create_session(
    daemon: StubDaemon,
    repo: Path,
    *,
    ag_sid: str | None = None,
    mode: str = "safe_auto",
    snapshot: Any = None,
) -> tuple[dict[str, Any], Any]:
    snap = snapshot or daemon.snapshot_manager.capture_snapshot(repo)
    session = daemon.db.create_session(
        ag_session_id=ag_sid or f"ag-{uuid.uuid4().hex[:10]}",
        workspace_id=snap.workspace_id,
        workspace_path=str(repo),
        auto_submit_mode=mode,
    )
    return session, snap


def add_task(
    daemon: StubDaemon,
    session: Mapping[str, Any],
    repo: Path,
    snapshot: Any,
    trigger_type: str = "hook",
) -> dict[str, Any]:
    task, _ = daemon.db.create_task(
        advisor_session_id=str(session["advisor_session_id"]),
        workspace_id=str(snapshot.workspace_id),
        ag_session_id=str(session["ag_session_id"]),
        execution_id=f"exec-{uuid.uuid4().hex[:12]}",
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        generation=int(session["current_generation"]),
        trigger_type=trigger_type,
        stage="review",
        snapshot_hash=str(snapshot.snapshot_hash),
        intent="review latest edit",
        question="Any issues?",
        input_manifest_json={"entries": snapshot.manifest_entries()},
    )
    return task


def create_session_and_task(
    daemon: StubDaemon,
    repo: Path,
    *,
    ag_sid: str | None = None,
    mode: str = "safe_auto",
    trigger_type: str = "hook",
) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    session, snap = create_session(daemon, repo, ag_sid=ag_sid, mode=mode)
    task = add_task(daemon, session, repo, snap, trigger_type)
    return session, snap, task


def wait_dispatched(
    daemon: StubDaemon,
    hid: str,
    *,
    timeout: float = 5.0,
    desc: str = "handoff dispatched",
) -> dict[str, Any]:
    def _check() -> dict[str, Any] | None:
        row = daemon.db.get_handoff(hid)
        if row and row.get("state") in (
            HandoffState.DISPATCHED.value,
            HandoffState.SUBMITTED.value,
            HandoffState.GEMINI_READING.value,
        ):
            return row
        return None

    return wait_until(_check, timeout=timeout, desc=desc)


def wait_state(
    daemon: StubDaemon,
    hid: str,
    state: str,
    *,
    timeout: float = 5.0,
    reason: str | None = None,
    desc: str | None = None,
) -> dict[str, Any]:
    def _check() -> dict[str, Any] | None:
        row = daemon.db.get_handoff(hid)
        if not row or row.get("state") != state:
            return None
        if reason is not None and row.get("reason") != reason:
            return None
        return row

    return wait_until(_check, timeout=timeout, desc=desc or f"state={state}")


# ---------------------------------------------------------------------------
# 1. Debounce merge / supersede + prewarm cache + remote package cache hit
# ---------------------------------------------------------------------------


def test_debounce_supersedes_and_prewarms_redacted_cache(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "debounce-1")
    d = daemon_factory(repo, auto_handoff_debounce_ms=120)
    session, snap1 = create_session(d, repo, ag_sid="ag-debounce")
    task1 = add_task(d, session, repo, snap1, "hook")
    r1 = d.auto_handoff.handle_task_queued(session, task1)
    assert r1["ok"] is True and r1["debounced"] is True
    h1 = r1["handoff"]["handoff_id"]

    edit_repo(repo, "debounce-2")
    snap2 = d.snapshot_manager.capture_snapshot(repo)
    task2 = add_task(d, session, repo, snap2, "hook")
    r2 = d.auto_handoff.handle_task_queued(session, task2)
    assert r2["ok"] is True and r2["debounced"] is True
    h2 = r2["handoff"]["handoff_id"]
    assert h2 != h1

    row1 = d.db.get_handoff(h1)
    assert row1 is not None
    assert row1["state"] == HandoffState.SUPERSEDED.value
    assert row1["reason"] == "superseded_by_newer_trigger"

    edit_repo(repo, "debounce-3")
    snap3 = d.snapshot_manager.capture_snapshot(repo)
    task3 = add_task(d, session, repo, snap3, "hook")
    r3 = d.auto_handoff.handle_task_queued(session, task3)
    assert r3["ok"] is True and r3["debounced"] is True
    h3 = r3["handoff"]["handoff_id"]

    row2 = d.db.get_handoff(h2)
    assert row2 is not None and row2["state"] == HandoffState.SUPERSEDED.value

    row3 = wait_dispatched(d, h3, desc="latest debounced handoff dispatched")
    assert row3["state"] == HandoffState.DISPATCHED.value
    assert len(d.dispatches) == 1
    assert d.dispatches[0]["handoff_id"] == h3
    assert d.dispatches[0]["task_id"] == task3["task_id"]
    assert d.dispatches[0]["idempotency_key"] == r3["handoff"]["idempotency_key"]

    # Background prewarm should have populated the cache during the debounce window.
    status = d.auto_handoff.status(session["advisor_session_id"])
    assert status["metrics"]["prewarms"] >= 1
    row3_full = d.db.get_handoff(h3)
    assert row3_full is not None and row3_full["package_cache_json"]
    assert FAKE_SECRET not in row3_full["package_cache_json"]
    assert snap3.snapshot_hash in row3_full["package_cache_json"]

    svc = RemoteToolService(d)
    started = time.perf_counter()
    resp = svc.get_review_package(task3["task_id"])
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert resp["ok"] is True, resp
    assert resp["cache_hit"] is True
    # Cache correctness is asserted above via cache_hit; keep only a generous
    # non-blocking latency sanity bound so Windows scheduler jitter under a
    # loaded full-suite run cannot falsify the test.
    assert elapsed_ms < 500.0, f"cached get_review_package took {elapsed_ms:.1f}ms"
    assert resp["snapshot_hash"] == snap3.snapshot_hash
    assert resp["review_state"] == "GEMINI_READING"
    assert FAKE_SECRET not in json.dumps(resp, ensure_ascii=False)

    assert d.db.get_task(task3["task_id"])["review_state"] == "GEMINI_READING"
    row3_after = d.db.get_handoff(h3)
    assert row3_after is not None and row3_after["state"] == HandoffState.GEMINI_READING.value
    assert any(
        isinstance(msg, dict) and msg.get("type") == "handoff_state_changed"
        for msg in d.overlays
    )


# ---------------------------------------------------------------------------
# 2. Idempotency: same snapshot hash 5x => only 1 submit
# ---------------------------------------------------------------------------


def test_same_snapshot_five_triggers_only_one_submit(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "idem-1")
    d = daemon_factory(repo, auto_handoff_debounce_ms=30)
    session, snap, task = create_session_and_task(d, repo, ag_sid="ag-idem")

    results = [d.auto_handoff.handle_task_queued(session, task) for _ in range(5)]
    assert all(item["ok"] is True for item in results)
    hids = {item["handoff"]["handoff_id"] for item in results}
    assert len(hids) == 1
    assert sum(1 for item in results if item.get("duplicate")) == 4
    hid = next(iter(hids))
    expected_idem = AutoHandoffManager.build_idempotency_key(
        snap.workspace_id, TriggerType.HOOK.value, snap.snapshot_hash
    )
    assert results[0]["handoff"]["idempotency_key"] == expected_idem

    wait_dispatched(d, hid)
    ack = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "task_id": task["task_id"],
            "idempotency_key": expected_idem,
            "ok": True,
            "stage": "SUBMITTED",
            "ts_ms": int(time.time() * 1000),
        }
    )
    assert ack["ok"] is True and ack["accepted"] is True
    assert ack["state"] == HandoffState.SUBMITTED.value

    extra = d.auto_handoff.handle_task_queued(session, task)
    assert extra["ok"] is True and extra.get("duplicate") is True

    rows = d.db.list_handoffs(advisor_session_id=session["advisor_session_id"])
    assert len(rows) == 1
    assert rows[0]["handoff_id"] == hid
    assert rows[0]["state"] == HandoffState.SUBMITTED.value
    assert len(d.dispatches) == 1
    st = d.auto_handoff.status(session["advisor_session_id"])
    assert st["metrics"]["dispatches"] == 1
    assert st["metrics"]["submits"] == 1
    assert st["metrics"]["duplicate_triggers"] >= 5


# ---------------------------------------------------------------------------
# 3. Ten continuous auto rounds with P95 < 800ms
# ---------------------------------------------------------------------------


def test_ten_continuous_auto_rounds_p95_below_800ms(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "perf-initial")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=40,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_diff_lines=10000,
        auto_handoff_max_auto_rounds=12,
    )
    session, _ = create_session(d, repo, ag_sid="ag-perf")
    latencies_ms: list[float] = []
    hids: list[str] = []

    for i in range(10):
        edit_repo(repo, f"perf-round-{i}")
        snap = d.snapshot_manager.capture_snapshot(repo)
        task = add_task(d, session, repo, snap, "hook")
        started = time.perf_counter()
        res = d.auto_handoff.handle_task_queued(session, task)
        assert res["ok"] is True and res["debounced"] is True
        hid = res["handoff"]["handoff_id"]
        hids.append(hid)

        wait_dispatched(d, hid, desc=f"round {i} dispatched")
        ack = d.auto_handoff.handle_dispatch_ack(
            {
                "handoff_id": hid,
                "task_id": task["task_id"],
                "idempotency_key": res["handoff"]["idempotency_key"],
                "ok": True,
                "stage": "SUBMITTED",
                "ts_ms": int(time.time() * 1000),
            }
        )
        assert ack["ok"] is True and ack["accepted"] is True
        row = d.db.get_handoff(hid)
        assert row is not None
        assert row["state"] == HandoffState.SUBMITTED.value
        assert row["auto_round_count"] == i + 1, (i, row)
        assert row["dispatch_attempts"] == 1
        latencies_ms.append((time.perf_counter() - started) * 1000.0)

    assert len(set(hids)) == 10
    assert len(d.dispatches) == 10
    ordered = sorted(latencies_ms)
    p50 = ordered[len(ordered) // 2]
    p95 = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]
    print(
        "\n[r6-metrics] auto rounds latencies_ms="
        f"{[round(v, 1) for v in latencies_ms]} p50={p50:.1f} p95={p95:.1f}"
    )
    assert p95 < 800.0, f"P95 latency {p95:.1f}ms exceeded 800ms"
    st = d.auto_handoff.status(session["advisor_session_id"])
    assert st["metrics"]["dispatches"] == 10
    assert st["metrics"]["submits"] == 10
    assert st["auto_round_count"] == 10


# ---------------------------------------------------------------------------
# 4. Five bridge disconnect injections + restart recovery with zero loss
# ---------------------------------------------------------------------------


def test_five_disconnects_and_restart_recovery_zero_loss(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "recover-0")
    db_path = tmp_path / "recover.sqlite3"
    d1 = daemon_factory(
        repo,
        db_path=db_path,
        auto_handoff_debounce_ms=30,
        auto_handoff_max_auto_rounds=10,
        auto_handoff_max_diff_lines=10000,
    )
    d1.ws_hub.connected = False
    queued: list[dict[str, str]] = []

    for i in range(5):
        if i > 0:
            edit_repo(repo, f"recover-{i}")
        session, snap = create_session(d1, repo, ag_sid=f"ag-recover-{i}")
        task = add_task(d1, session, repo, snap, "hook")
        d1.auto_handoff.on_bridge_disconnected()
        res = d1.auto_handoff.handle_task_queued(session, task)
        assert res["ok"] is True and res["debounced"] is True
        hid = res["handoff"]["handoff_id"]
        row = wait_state(
            d1,
            hid,
            HandoffState.QUEUED.value,
            reason="bridge_offline",
            desc=f"offline queued {i}",
        )
        assert row["state"] == HandoffState.QUEUED.value
        queued.append(
            {
                "handoff_id": hid,
                "task_id": task["task_id"],
                "idempotency_key": res["handoff"]["idempotency_key"],
                "session_id": session["advisor_session_id"],
            }
        )

    st1 = d1.auto_handoff.status()
    assert st1["bridge_events"]["disconnected"] == 5
    assert st1["bridge_events"]["connected"] == 0
    assert st1["metrics"]["dispatches"] == 0
    assert all(d1.db.get_handoff(q["handoff_id"])["state"] == "QUEUED" for q in queued)
    d1.close()

    # Restart while the bridge is still offline: nothing is lost and no premature delivery.
    d2 = daemon_factory(
        repo,
        db_path=db_path,
        auto_handoff_debounce_ms=30,
        auto_handoff_max_auto_rounds=10,
        auto_handoff_max_diff_lines=10000,
    )
    d2.ws_hub.connected = False
    rec = d2.auto_handoff.recover_pending()
    assert rec["ok"] is True and rec["recovered"] == 5 and rec["suspended"] == 0
    for q in queued:
        row = d2.db.get_handoff(q["handoff_id"])
        assert row is not None and row["state"] == HandoffState.QUEUED.value
    assert len(d2.dispatches) == 0

    # Reconnect drains all five queued handoffs exactly once.
    d2.ws_hub.connected = True
    d2.auto_handoff.on_bridge_connected()
    for q in queued:
        wait_dispatched(d2, q["handoff_id"], desc="recovered handoff dispatched")
    wait_until(
        lambda: d2.auto_handoff.status()["metrics"]["dispatches"] == 5,
        desc="five dispatches recorded",
    )
    delivered = {x["idempotency_key"] for x in d2.dispatches if x["delivered"]}
    assert delivered == {q["idempotency_key"] for q in queued}

    # Crash again mid-flight (DISPATCHED, not yet acked); restart must redispatch without attempt bump.
    d2.close()
    d3 = daemon_factory(
        repo,
        db_path=db_path,
        auto_handoff_debounce_ms=30,
        auto_handoff_max_auto_rounds=10,
        auto_handoff_max_diff_lines=10000,
    )
    d3.ws_hub.connected = True
    rec3 = d3.auto_handoff.recover_pending()
    assert rec3["ok"] is True and rec3["recovered"] == 5
    for q in queued:
        wait_dispatched(d3, q["handoff_id"], desc="inflight handoff redispatched")
    wait_until(
        lambda: len([x for x in d3.dispatches if x["delivered"]]) == 5,
        desc="five inflight redispatches",
    )
    for q in queued:
        ack = d3.auto_handoff.handle_dispatch_ack(
            {
                "idempotency_key": q["idempotency_key"],
                "task_id": q["task_id"],
                "ok": True,
                "stage": "SUBMITTED",
                "ts_ms": int(time.time() * 1000),
            }
        )
        assert ack["ok"] is True and ack["accepted"] is True
        row = d3.db.get_handoff(q["handoff_id"])
        assert row is not None
        assert row["state"] == HandoffState.SUBMITTED.value
        assert row["dispatch_attempts"] == 1
    st3 = d3.auto_handoff.status()
    assert st3["metrics"]["submits"] == 5
    assert st3["metrics"]["recovered"] == 5


# ---------------------------------------------------------------------------
# 5. safe_auto guards
# ---------------------------------------------------------------------------


def test_safe_auto_diff_cap_mode_off_and_auto_dispatch_guard(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "guard-diff")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=25,
        auto_handoff_max_diff_lines=1,
        auto_handoff_max_auto_rounds=5,
    )
    session, snap = create_session(d, repo, ag_sid="ag-diff")
    task = add_task(d, session, repo, snap, "hook")
    res = d.auto_handoff.handle_task_queued(session, task)
    assert res["ok"] is True and res["debounced"] is True
    hid = res["handoff"]["handoff_id"]
    row = wait_state(
        d,
        hid,
        HandoffState.NEEDS_MANUAL.value,
        reason="diff_size_exceeded",
        desc="diff cap block",
    )
    assert row["reason"] == "diff_size_exceeded"
    assert len(d.dispatches) == 0

    edit_repo(repo, "guard-off")
    snap_off = d.snapshot_manager.capture_snapshot(repo)
    session_off = d.db.create_session(
        ag_session_id="ag-off",
        workspace_id=snap_off.workspace_id,
        workspace_path=str(repo),
        auto_submit_mode="off",
    )
    task_off = add_task(d, session_off, repo, snap_off, "hook")
    res_off = d.auto_handoff.handle_task_queued(session_off, task_off)
    assert res_off["ok"] is True and not res_off.get("debounced")
    row_off = d.db.get_handoff(res_off["handoff"]["handoff_id"])
    assert row_off is not None
    assert row_off["state"] == HandoffState.NEEDS_MANUAL.value
    assert row_off["reason"] == "auto_submit_mode_off"
    assert len(d.dispatches) == 0

    edit_repo(repo, "guard-manual")
    snap_manual = d.snapshot_manager.capture_snapshot(repo)
    session_manual = d.db.create_session(
        ag_session_id="ag-nodispatch",
        workspace_id=snap_manual.workspace_id,
        workspace_path=str(repo),
        auto_submit_mode="safe_auto",
    )
    task_manual = add_task(d, session_manual, repo, snap_manual, "hook")
    res_manual = d.auto_handoff.handle_task_queued(session_manual, task_manual, auto_dispatch=False)
    assert res_manual["ok"] is True and not res_manual.get("debounced")
    row_manual = d.db.get_handoff(res_manual["handoff"]["handoff_id"])
    assert row_manual is not None
    assert row_manual["state"] == HandoffState.NEEDS_MANUAL.value
    assert row_manual["reason"] == "auto_dispatch_disabled"
    assert len(d.dispatches) == 0


def test_safe_auto_max_auto_rounds_and_manual_reset(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "rounds-0")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=25,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_diff_lines=10000,
        auto_handoff_max_auto_rounds=2,
    )
    session, _ = create_session(d, repo, ag_sid="ag-max-rounds")
    for i in range(2):
        edit_repo(repo, f"rounds-auto-{i}")
        snap = d.snapshot_manager.capture_snapshot(repo)
        task = add_task(d, session, repo, snap, "hook")
        res = d.auto_handoff.handle_task_queued(session, task)
        hid = res["handoff"]["handoff_id"]
        wait_dispatched(d, hid, desc=f"auto round {i} dispatched")
        ack = d.auto_handoff.handle_dispatch_ack(
            {"handoff_id": hid, "ok": True, "stage": "SUBMITTED"}
        )
        assert ack["accepted"] is True
        row = d.db.get_handoff(hid)
        assert row is not None and row["auto_round_count"] == i + 1

    edit_repo(repo, "rounds-auto-2")
    snap3 = d.snapshot_manager.capture_snapshot(repo)
    task3 = add_task(d, session, repo, snap3, "hook")
    res3 = d.auto_handoff.handle_task_queued(session, task3)
    hid3 = res3["handoff"]["handoff_id"]
    row3 = wait_state(
        d,
        hid3,
        HandoffState.NEEDS_MANUAL.value,
        reason="max_auto_rounds_exceeded",
        desc="max rounds block",
    )
    assert row3["reason"] == "max_auto_rounds_exceeded"
    assert len([x for x in d.dispatches if x["delivered"]]) == 2

    # Manual trigger resets the safe_auto round counter.
    edit_repo(repo, "rounds-manual-3")
    snap4 = d.snapshot_manager.capture_snapshot(repo)
    task4 = add_task(d, session, repo, snap4, "manual")
    res4 = d.auto_handoff.handle_task_queued(session, task4, source="manual")
    hid4 = res4["handoff"]["handoff_id"]
    wait_dispatched(d, hid4, desc="manual reset dispatched")
    ack4 = d.auto_handoff.handle_dispatch_ack(
        {"handoff_id": hid4, "ok": True, "stage": "SUBMITTED"}
    )
    assert ack4["accepted"] is True
    row4 = d.db.get_handoff(hid4)
    assert row4 is not None and row4["auto_round_count"] == 1
    assert len([x for x in d.dispatches if x["delivered"]]) == 3


def test_safe_auto_cooldown_delays_second_dispatch(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "cooldown-0")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=20,
        auto_handoff_cooldown_seconds=0.45,
        auto_handoff_max_auto_rounds=5,
        auto_handoff_max_diff_lines=10000,
    )
    session, _ = create_session(d, repo, ag_sid="ag-cooldown")
    snap1 = d.snapshot_manager.capture_snapshot(repo)
    task1 = add_task(d, session, repo, snap1, "hook")
    res1 = d.auto_handoff.handle_task_queued(session, task1)
    h1 = res1["handoff"]["handoff_id"]
    wait_dispatched(d, h1)
    ack1 = d.auto_handoff.handle_dispatch_ack(
        {"handoff_id": h1, "ok": True, "stage": "SUBMITTED"}
    )
    assert ack1["accepted"] is True

    edit_repo(repo, "cooldown-1")
    snap2 = d.snapshot_manager.capture_snapshot(repo)
    task2 = add_task(d, session, repo, snap2, "hook")
    res2 = d.auto_handoff.handle_task_queued(session, task2)
    h2 = res2["handoff"]["handoff_id"]
    row2 = wait_state(
        d,
        h2,
        HandoffState.RETRY_WAIT.value,
        reason="cooldown_active",
        desc="cooldown wait",
    )
    assert row2["reason"] == "cooldown_active"
    assert len(d.dispatches) == 1

    wait_dispatched(d, h2, timeout=3.0, desc="cooldown release dispatched")
    ack2 = d.auto_handoff.handle_dispatch_ack(
        {"handoff_id": h2, "ok": True, "stage": "SUBMITTED"}
    )
    assert ack2["accepted"] is True
    final_row = d.db.get_handoff(h2)
    assert final_row is not None
    assert final_row["state"] == HandoffState.SUBMITTED.value
    assert final_row["auto_round_count"] == 2
    assert len(d.dispatches) == 2


def test_kill_switch_blocks_pending_and_new_then_resumes(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "kill-0")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=70,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_auto_rounds=5,
        auto_handoff_max_diff_lines=10000,
    )
    session, snap = create_session(d, repo, ag_sid="ag-kill")
    task = add_task(d, session, repo, snap, "hook")
    res = d.auto_handoff.handle_task_queued(session, task)
    hid = res["handoff"]["handoff_id"]
    assert d.db.get_handoff(hid)["state"] == HandoffState.PENDING_DEBOUNCE.value

    d.kill_switch.paused = True
    st = d.auto_handoff.on_kill_switch_changed(True)
    assert st["kill_switch"] is True and st["paused_writes"] is True
    row = d.db.get_handoff(hid)
    assert row is not None
    assert row["state"] == HandoffState.BLOCKED_BY_KILL_SWITCH.value
    assert row["reason"] == "kill_switch_active"
    time.sleep(0.14)
    assert d.db.get_handoff(hid)["state"] == HandoffState.BLOCKED_BY_KILL_SWITCH.value
    assert len(d.dispatches) == 0

    edit_repo(repo, "kill-1")
    snap2 = d.snapshot_manager.capture_snapshot(repo)
    task2 = add_task(d, session, repo, snap2, "hook")
    res2 = d.auto_handoff.handle_task_queued(session, task2)
    row2 = d.db.get_handoff(res2["handoff"]["handoff_id"])
    assert row2 is not None
    assert row2["state"] == HandoffState.BLOCKED_BY_KILL_SWITCH.value
    time.sleep(0.06)
    assert len(d.dispatches) == 0
    assert any(
        isinstance(msg, dict) and msg.get("type") == "handoff_status" for msg in d.overlays
    )

    d.kill_switch.paused = False
    d.auto_handoff.on_kill_switch_changed(False)
    hid2 = res2["handoff"]["handoff_id"]
    res_retry = d.auto_handoff.handle_task_queued(session, task2)
    assert res_retry["ok"] is True
    assert res_retry["handoff"]["handoff_id"] == hid2
    assert res_retry["handoff"]["state"] == HandoffState.PENDING_DEBOUNCE.value
    wait_dispatched(d, hid2, desc="kill switch released dispatch")
    ack = d.auto_handoff.handle_dispatch_ack(
        {"handoff_id": hid2, "ok": True, "stage": "SUBMITTED"}
    )
    assert ack["accepted"] is True
    assert d.db.get_handoff(hid2)["state"] == HandoffState.SUBMITTED.value
    assert len([x for x in d.dispatches if x["delivered"]]) == 1
    # The older blocked handoff remains blocked until explicitly retriggered.
    assert d.db.get_handoff(hid)["state"] == HandoffState.BLOCKED_BY_KILL_SWITCH.value


# ---------------------------------------------------------------------------
# 6. Dispatch ack failure / retry backoff / exhaustion
# ---------------------------------------------------------------------------


def test_dispatch_ack_failure_retries_then_needs_manual(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "retry-0")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=25,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_auto_rounds=5,
        auto_handoff_max_diff_lines=10000,
        auto_handoff_max_retries=2,
        auto_handoff_retry_backoff_ms=25,
    )
    session, snap = create_session(d, repo, ag_sid="ag-retry")
    task = add_task(d, session, repo, snap, "hook")
    res = d.auto_handoff.handle_task_queued(session, task)
    hid = res["handoff"]["handoff_id"]
    idem = res["handoff"]["idempotency_key"]
    wait_dispatched(d, hid)
    assert len(d.dispatches) == 1

    ack1 = d.auto_handoff.handle_dispatch_ack(
        {
            "idempotency_key": idem,
            "task_id": task["task_id"],
            "ok": False,
            "stage": "FAILED",
            "code": "SEND_FAILED",
            "message": "simulated failure",
            "ts_ms": 1700000000000,
        }
    )
    assert ack1["ok"] is True and ack1["accepted"] is False
    assert ack1["state"] == HandoffState.RETRY_WAIT.value
    row = d.db.get_handoff(hid)
    assert row is not None
    assert row["state"] == HandoffState.RETRY_WAIT.value
    assert row["dispatch_attempts"] == 1
    assert row["reason"] == "retry_ack_send_failed"
    assert row["dispatch_ack_json"] and "simulated failure" in row["dispatch_ack_json"]

    def _retry_dispatched() -> dict[str, Any] | None:
        current = d.db.get_handoff(hid)
        if (
            current
            and current["state"] == HandoffState.DISPATCHED.value
            and current["dispatch_attempts"] == 2
        ):
            return current
        return None

    wait_until(_retry_dispatched, timeout=3.0, desc="retry dispatched")
    assert len(d.dispatches) == 2

    ack2 = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "ok": False,
            "stage": "FAILED",
            "code": "SEND_FAILED",
            "message": "second failure",
        }
    )
    assert ack2["ok"] is True and ack2["accepted"] is False
    assert ack2["needs_manual"] is True
    assert ack2["state"] == HandoffState.NEEDS_MANUAL.value
    row2 = d.db.get_handoff(hid)
    assert row2 is not None
    assert row2["state"] == HandoffState.NEEDS_MANUAL.value
    assert row2["reason"] == "max_retries_exceeded"
    assert row2["dispatch_attempts"] == 2
    assert row2["completed_at"]
    assert len(d.dispatches) == 2
    st = d.auto_handoff.status(session["advisor_session_id"])
    assert st["metrics"]["failures"] == 2
    assert st["metrics"]["retries"] == 1


# ---------------------------------------------------------------------------
# 7. Full state lifecycle + stale supersede
# ---------------------------------------------------------------------------


def test_handoff_state_lifecycle_and_stale_supersede(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "life-0")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=30,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_auto_rounds=5,
        auto_handoff_max_diff_lines=10000,
    )
    session, snap = create_session(d, repo, ag_sid="ag-life")
    task = add_task(d, session, repo, snap, "hook")
    res = d.auto_handoff.handle_task_queued(session, task)
    hid = res["handoff"]["handoff_id"]
    wait_dispatched(d, hid)

    seen_states = {
        msg.get("state")
        for msg in d.overlays
        if isinstance(msg, dict) and msg.get("type") == "handoff_state_changed"
    }
    assert {
        HandoffState.PENDING_DEBOUNCE.value,
        HandoffState.PACKAGING.value,
        HandoffState.QUEUED.value,
        HandoffState.DISPATCHED.value,
    } <= seen_states
    assert any(
        event["type"] == "handoff_state_changed" for event in d.events
    )

    ack = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "task_id": task["task_id"],
            "ok": True,
            "stage": "SUBMITTED",
            "method": "content_click",
            "ts_ms": int(time.time() * 1000),
        }
    )
    assert ack["accepted"] is True
    row = d.db.get_handoff(hid)
    assert row is not None
    assert row["state"] == HandoffState.SUBMITTED.value
    assert row["submitted_at"]
    ack_json = json.loads(row["dispatch_ack_json"])
    assert ack_json["ok"] is True and ack_json["method"] == "content_click"

    reading = d.auto_handoff.on_gemini_reading(task)
    assert reading is not None and reading["state"] == HandoffState.GEMINI_READING.value
    verdict = d.auto_handoff.on_verdict_submitted(task, accepted=True)
    assert verdict is not None and verdict["state"] == HandoffState.VERDICT_SUBMITTED.value
    delivered = d.auto_handoff.on_delivered_to_ag(task)
    assert delivered is not None and delivered["state"] == HandoffState.DELIVERED_TO_AG.value
    assert delivered["completed_at"]

    edit_repo(repo, "life-1")
    snap2 = d.snapshot_manager.capture_snapshot(repo)
    task2 = add_task(d, session, repo, snap2, "hook")
    res2 = d.auto_handoff.handle_task_queued(session, task2)
    hid2 = res2["handoff"]["handoff_id"]
    stale = d.auto_handoff.on_task_stale(task2, reason="workspace_changed")
    assert stale is not None
    assert stale["state"] == HandoffState.SUPERSEDED.value
    assert stale["reason"] == "workspace_changed"
    time.sleep(0.09)
    assert d.db.get_handoff(hid2)["state"] == HandoffState.SUPERSEDED.value
    assert len([x for x in d.dispatches if x["delivered"]]) == 1


# ---------------------------------------------------------------------------
# 8. SQLite v1 -> v2 migration
# ---------------------------------------------------------------------------


def test_migration_v1_to_v2_preserves_rows_and_handoff_schema(tmp_path: Path):
    migrations_v1 = tmp_path / "migrations_v1"
    migrations_v1.mkdir()
    shutil.copy2(PROJECT_ROOT / "daemon" / "migrations" / "001_init.sql", migrations_v1 / "001_init.sql")
    db_path = tmp_path / "upgrade.sqlite3"
    repo_path = str(tmp_path / "repo")
    (tmp_path / "repo").mkdir()

    # R16 supersedes DAO-on-v1 fixture setup: create_session now writes v3
    # identity columns, so seed the v1 fixture with raw SQL and let the real
    # migration runner upgrade 001 -> 002 -> 003 while verifying row preservation.
    old_title = "旧会话"
    old_snapshot_hash = "a" * 64
    now = "2026-01-01T00:00:00.000Z"
    v1_sql = (PROJECT_ROOT / "daemon" / "migrations" / "001_init.sql").read_text(encoding="utf-8")
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(v1_sql)
        conn.execute(
            """INSERT INTO sessions (
                advisor_session_id, ag_session_id, workspace_id, workspace_path,
                title, auto_submit_mode, observed_exec_state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("adv-old", "ag-old", "ws-old", repo_path, old_title, "key_only", "IDLE", now, now),
        )
        conn.execute(
            """INSERT INTO tasks (
                task_id, advisor_session_id, workspace_id, ag_session_id, execution_id,
                event_id, generation, trigger_type, stage, review_state, snapshot_hash,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "task-old", "adv-old", "ws-old", "ag-old", "exec-old", "evt-old",
                1, "hook", "review", "PENDING_TRIGGER", old_snapshot_hash, now, now,
            ),
        )
        conn.commit()
    old_session = {"advisor_session_id": "adv-old", "title": old_title}
    old_task = {"task_id": "task-old", "snapshot_hash": old_snapshot_hash}

    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "handoff_tasks" not in tables

    db2 = Database(db_path)
    try:
        with sqlite3.connect(str(db_path)) as conn:
            # R16 migration 003 bumped schema to v3; R15 migrations 004/005/006 bump to v6; R24 migration 007 bumps to v7; R31/R21 migrations 008/009/010 bump to v10; REQ-010 migration 011 bumps to v11; R43/R44 migration 012 bumps to v12; R47 migration 013 bumps to v13; R45/R46 migrations 014/015 bump to v15.
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            cols = [row[1] for row in conn.execute("PRAGMA table_info(handoff_tasks)")]
            r16_cols = [row[1] for row in conn.execute("PRAGMA table_info(sessions)")]
            assert "session_nonce" in r16_cols and "history_epoch" in r16_cols
            assert conn.execute(
                "SELECT session_nonce FROM sessions WHERE advisor_session_id = 'adv-old'"
            ).fetchone()[0]
        assert len(cols) == 24
        assert "idempotency_key" in cols and "package_cache_json" in cols

        preserved = db2.get_session(old_session["advisor_session_id"])
        assert preserved is not None
        assert preserved["auto_submit_mode"] == "key_only"
        assert preserved["title"] == old_session["title"]
        preserved_task = db2.get_task(old_task["task_id"])
        assert preserved_task is not None and preserved_task["snapshot_hash"] == "a" * 64

        new_session = db2.create_session(
            ag_session_id="ag-new",
            workspace_id="ws-old",
            workspace_path=repo_path,
        )
        assert new_session["auto_submit_mode"] == "safe_auto"
        new_task, _ = db2.create_task(
            advisor_session_id=new_session["advisor_session_id"],
            workspace_id="ws-old",
            ag_session_id="ag-new",
            execution_id="exec-new",
            event_id="evt-new",
            generation=1,
            trigger_type="hook",
            stage="review",
            snapshot_hash="b" * 64,
        )
        handoff, created = db2.create_handoff(
            task_id=new_task["task_id"],
            advisor_session_id=new_session["advisor_session_id"],
            workspace_id="ws-old",
            ag_session_id="ag-new",
            trigger_type="hook",
            stage="review",
            snapshot_hash="b" * 64,
            idempotency_key="idem-migration-test",
        )
        assert created is True
        assert handoff["state"] == HandoffState.PENDING_DEBOUNCE.value
        rows = db2.list_handoffs(advisor_session_id=new_session["advisor_session_id"])
        assert len(rows) == 1
    finally:
        db2.close()

    # Re-opening an already-migrated database must be a clean no-op.
    db3 = Database(db_path)
    db3.close()


# ---------------------------------------------------------------------------
# 9. Overlay / bridge / content static wiring
# ---------------------------------------------------------------------------


def test_overlay_and_bridge_idempotency_markers():
    main_jsx = (PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    for marker in (
        "safe_auto",
        "full_auto",
        "toggle_paused_writes",
        "kill_switch",
        "handoff_state_changed",
        "paused_writes_changed",
        "handoff_status",
    ):
        assert marker in main_jsx, f"overlay main.jsx missing {marker!r}"

    bundle = (PROJECT_ROOT / "daemon" / "static" / "overlay" / "bundle.js").read_text(encoding="utf-8")
    for marker in (
        "safe_auto",
        "full_auto",
        "toggle_paused_writes",
        "handoff_state_changed",
        "paused_writes_changed",
    ):
        assert marker in bundle, f"overlay bundle missing {marker!r}"

    bg = (PROJECT_ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    for marker in (
        "submittedHandoffKeys",
        "persistDispatchIdempotency",
        "recordDispatchIdempotency",
        "sendDispatchAck",
        "dispatch_ack",
        "idempotency_key",
        "200",
    ):
        assert marker in bg, f"background.js missing {marker!r}"

    content = (PROJECT_ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    for marker in ("processedIdempotencyKeys", "idempotency_key", "handoff_id", "200"):
        assert marker in content, f"content.js missing {marker!r}"


# ---------------------------------------------------------------------------
# 10. Node hook forwarder runtime (stdlib-only)
# ---------------------------------------------------------------------------


def test_hook_forwarder_node_roundtrip_and_fail_safe(tmp_path: Path):
    node = shutil.which("node")
    assert node, "node executable is required for hook forwarder test"
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            received.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "connection": self.headers.get("Connection"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": body,
                }
            )
            payload = b'{"ok":true,"accepted":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        token = "r6-local-test-token-abcdef123456"
        runtime_path = tmp_path / "runtime.json"
        runtime_path.write_text(
            json.dumps({"host": "127.0.0.1", "local_port": port, "local_token": token}),
            encoding="utf-8",
        )
        log_path = tmp_path / "hook_forwarder.log"
        env = os.environ.copy()
        env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime_path)
        env["AG_ADVISOR_HOOK_LOG"] = str(log_path)
        payload = {
            "event": "PostToolUse",
            "tool": "edit_file",
            "session_id": "ag-hook-1",
            "workspace": str(tmp_path),
        }
        started = time.perf_counter()
        proc = subprocess.run(
            [node, str(PROJECT_ROOT / "hooks" / "hook_forwarder.mjs")],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=6,
            cwd=str(PROJECT_ROOT),
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "{}"
        wait_until(lambda: len(received) >= 1, timeout=1.0, desc="hook received")
        req = received[0]
        assert req["path"] == "/api/hooks/event"
        assert req["method"] == "POST"
        assert req["authorization"] == f"Bearer {token}"
        assert (req["connection"] or "").lower() == "close"
        assert "application/json" in (req["content_type"] or "")
        assert json.loads(req["body"]) == payload
        assert elapsed_ms < 3000.0, f"hook forwarder took {elapsed_ms:.1f}ms"

        # Missing token fails safe with exit 0 and "{}" stdout.
        bad_runtime = tmp_path / "bad_runtime.json"
        bad_runtime.write_text(
            json.dumps({"host": "127.0.0.1", "local_port": port, "local_token": ""}),
            encoding="utf-8",
        )
        bad_log = tmp_path / "bad_hook.log"
        env_bad = dict(env)
        env_bad["AG_ADVISOR_RUNTIME_PATH"] = str(bad_runtime)
        env_bad["AG_ADVISOR_HOOK_LOG"] = str(bad_log)
        proc_bad = subprocess.run(
            [node, str(PROJECT_ROOT / "hooks" / "hook_forwarder.mjs")],
            input="{}",
            text=True,
            capture_output=True,
            env=env_bad,
            timeout=6,
            cwd=str(PROJECT_ROOT),
        )
        assert proc_bad.returncode == 0
        assert proc_bad.stdout.strip() == "{}"
        assert "runtime_missing_token" in bad_log.read_text(encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_hook_forwarder_node_timeout_is_fail_safe(tmp_path: Path):
    node = shutil.which("node")
    assert node, "node executable is required for hook forwarder test"
    release = threading.Event()

    class SlowHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            release.wait(3.0)
            try:
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runtime_path = tmp_path / "runtime.json"
        runtime_path.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "local_port": port,
                    "local_token": "r6-timeout-test-token-987654",
                }
            ),
            encoding="utf-8",
        )
        log_path = tmp_path / "timeout_hook.log"
        env = os.environ.copy()
        env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime_path)
        env["AG_ADVISOR_HOOK_LOG"] = str(log_path)
        started = time.perf_counter()
        proc = subprocess.run(
            [node, str(PROJECT_ROOT / "hooks" / "hook_forwarder.mjs")],
            input=json.dumps({"event": "PreToolUse"}),
            text=True,
            capture_output=True,
            env=env,
            timeout=6,
            cwd=str(PROJECT_ROOT),
        )
        elapsed = time.perf_counter() - started
        assert proc.returncode == 0
        assert proc.stdout.strip() == "{}"
        assert 1.0 <= elapsed < 4.0, f"timeout fallback elapsed={elapsed:.2f}s"
        assert "request_timeout" in log_path.read_text(encoding="utf-8")
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 12. R6: staged dispatch ack, legacy key_only status, granular UI markers
# ---------------------------------------------------------------------------


def test_dispatch_ack_stages_injected_then_submitted_and_preserves_trace(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "staged-ack")
    d = daemon_factory(repo, auto_handoff_debounce_ms=20)
    session, snap = create_session(d, repo, ag_sid="ag-staged-ack")
    task = add_task(d, session, repo, snap, "hook")
    queued = d.auto_handoff.handle_task_queued(session, task)
    hid = queued["handoff"]["handoff_id"]
    row0 = wait_dispatched(d, hid)
    assert row0["state"] == HandoffState.DISPATCHED.value
    assert d.auto_handoff.status(session["advisor_session_id"])["metrics"]["submits"] == 0

    injected = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "advisor_session_id": session["advisor_session_id"],
            "task_id": task["task_id"],
            "idempotency_key": row0["idempotency_key"],
            "stage": "INJECTED",
            "ok": True,
            "ts_ms": 111111,
            "request_id": "req-injected-1",
        },
        session["advisor_session_id"],
    )
    assert injected["ok"] is True and injected["staged"] is True
    assert injected["state"] == HandoffState.DISPATCHED.value
    row1 = d.db.get_handoff(hid)
    assert row1 is not None and row1["state"] == HandoffState.DISPATCHED.value
    assert not row1.get("submitted_at")
    ack1 = json.loads(row1["dispatch_ack_json"])
    assert ack1["stage"] == "INJECTED"
    assert ack1["injected_at_ms"] == 111111
    assert ack1["injected"]["request_id"] == "req-injected-1"
    assert d.auto_handoff.status(session["advisor_session_id"])["metrics"]["submits"] == 0

    submitted = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "advisor_session_id": session["advisor_session_id"],
            "task_id": task["task_id"],
            "idempotency_key": row0["idempotency_key"],
            "stage": "SUBMITTED",
            "ok": True,
            "ts_ms": 222222,
            "submitted_at_ms": 222200,
            "submitted_confirmed": True,
            "submit_confirmation": "input_cleared",
            "method": "button",
            "chat_url": "https://gemini.google.com/app/staged-chat-01",
            "request_id": "req-submitted-1",
        },
        session["advisor_session_id"],
    )
    assert submitted["ok"] is True and submitted["accepted"] is True
    assert submitted["state"] == HandoffState.SUBMITTED.value
    row2 = d.db.get_handoff(hid)
    assert row2 is not None and row2["state"] == HandoffState.SUBMITTED.value
    assert row2.get("submitted_at")
    ack2 = json.loads(row2["dispatch_ack_json"])
    assert ack2["stage"] == "SUBMITTED"
    assert ack2["injected_at_ms"] == 111111
    assert ack2["injected"]["stage"] == "INJECTED"
    assert ack2["submitted_confirmed"] is True
    assert ack2["submit_confirmation"] == "input_cleared"
    assert ack2["submitted_at_ms"] == 222200
    st = d.auto_handoff.status(session["advisor_session_id"])
    assert st["metrics"]["submits"] == 1


def test_dispatch_ack_failure_after_injected_preserves_injected_trace(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "staged-fail")
    d = daemon_factory(repo, auto_handoff_debounce_ms=20)
    session, snap = create_session(d, repo, ag_sid="ag-staged-fail")
    task = add_task(d, session, repo, snap, "hook")
    hid = d.auto_handoff.handle_task_queued(session, task)["handoff"]["handoff_id"]
    row0 = wait_dispatched(d, hid)
    injected = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "advisor_session_id": session["advisor_session_id"],
            "stage": "INJECTED",
            "ok": True,
            "ts_ms": 333333,
            "idempotency_key": row0["idempotency_key"],
        },
        session["advisor_session_id"],
    )
    assert injected["staged"] is True
    failed = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "advisor_session_id": session["advisor_session_id"],
            "stage": "FAILED",
            "ok": False,
            "code": "SUBMIT_UNCONFIRMED",
            "error": "send click did not confirm submission",
            "ts_ms": 444444,
            "idempotency_key": row0["idempotency_key"],
        },
        session["advisor_session_id"],
    )
    assert failed["ok"] is True and failed["accepted"] is False
    row = d.db.get_handoff(hid)
    assert row is not None
    # Never retried by itself: the prompt may already be in the conversation.
    assert row["state"] == HandoffState.NEEDS_MANUAL.value
    assert row["reason"] == "submit_unconfirmed"
    ack = json.loads(row["dispatch_ack_json"])
    assert ack["stage"] == "FAILED"
    assert ack["code"] == "SUBMIT_UNCONFIRMED"
    assert ack["injected_at_ms"] == 333333
    assert ack["injected"]["stage"] == "INJECTED"
    assert d.auto_handoff.status(session["advisor_session_id"])["metrics"]["submits"] == 0


def test_legacy_key_only_session_status_is_explicit_and_preserved(daemon_factory, tmp_path: Path):
    from daemon.contracts import normalize_auto_submit_mode

    repo = make_repo(tmp_path)
    edit_repo(repo, "key-only")
    d = daemon_factory(repo, auto_handoff_debounce_ms=20, auto_submit_mode="safe_auto")
    session, snap = create_session(d, repo, ag_sid="ag-legacy-key", mode="key_only")
    sid = session["advisor_session_id"]
    st_default = d.auto_handoff.status()
    assert st_default["auto_submit_mode"] == "safe_auto"
    assert st_default["default_auto_submit_mode"] == "safe_auto"
    assert st_default["auto_submit_enabled"] is True
    assert st_default["legacy_key_only"] is False
    assert st_default["legacy_key_only_note"] is None

    st = d.auto_handoff.status(sid)
    assert st["auto_submit_mode"] == "key_only"
    assert st["default_auto_submit_mode"] == "safe_auto"
    assert st["session_auto_submit_mode"] == "key_only"
    assert st["auto_submit_mode_source"] == "session"
    assert st["auto_submit_enabled"] is False
    assert st["legacy_key_only"] is True
    assert isinstance(st["legacy_key_only_note"], str) and "key_only" in st["legacy_key_only_note"]

    assert normalize_auto_submit_mode("key_only") == "key_only"
    assert normalize_auto_submit_mode(None) == "safe_auto"

    task = add_task(d, session, repo, snap, "hook")
    resp = d.auto_handoff.handle_task_queued(session, task)
    handoff = resp["handoff"]
    assert handoff["state"] == HandoffState.NEEDS_MANUAL.value
    assert handoff["reason"] == "auto_submit_mode_key_only"
    assert d.auto_handoff.status(sid)["metrics"]["submits"] == 0


def test_r6_static_granular_ui_and_staged_ack_markers():
    content_js = (PROJECT_ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    bg_js = (PROJECT_ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    for token in (
        "composer_ok",
        "send_btn_ok",
        "model_menu_ok",
        "thinking_ok",
        "stop_btn_ok",
        "generating",
        "session_url",
        "ts_ms",
        "sendPromptInFlight",
        "SEND_IN_FLIGHT",
        "bridge_dispatch_stage",
        "INJECTED",
        "waitForPromptSubmitConfirmation",
        "SUBMIT_UNCONFIRMED",
        "submitted_confirmed",
        "submit_confirmation",
        "submitted_at_ms",
    ):
        assert token in content_js, token
    for token in (
        "request_gemini_ui_state",
        "syncUiStateOnReady",
        "bridge_dispatch_stage",
        "composer_ok",
        "send_btn_ok",
        "model_menu_ok",
        "thinking_ok",
        "stop_btn_ok",
        "tab_id",
        "session_url",
        "rawStage",
        "submitted_confirmed",
        "submit_confirmation",
        "submitted_at_ms",
        "injected_at_ms",
    ):
        assert token in bg_js, token
    assert 'stage: ok ? "SUBMITTED" : "FAILED"' not in bg_js


# ---------------------------------------------------------------------------
# 11. Cold reconnect readiness gate + dispatch failure ack coverage
# ---------------------------------------------------------------------------


def test_pwa_tab_readiness_gate_prevents_cold_reconnect_drop():
    from daemon.main import AdvisorDaemon

    class _WsHub:
        def __init__(self, connected: bool = True):
            self.connected = connected
            self.published: list[tuple[dict[str, Any], Any]] = []

        def has_role(self, role: str) -> bool:
            return self.connected and role == "pwa_bridge"

        def publish(self, message: dict[str, Any], *, roles: Any = None) -> None:
            self.published.append((message, roles))

    d = object.__new__(AdvisorDaemon)
    d.ws_hub = _WsHub(True)
    d._bridge_pwa_windows = {
        "pwa_window_id": None,
        "windows": [],
        "candidate_windows": [],
        "updated_at": None,
    }
    d._bridge_pwa_health = {"pwa_tab_bound": False}
    d._gemini_ui_lock = threading.RLock()
    d._gemini_ui_prefs = {}
    d.log = lambda *args, **kwargs: None
    d._overlay_publish = lambda payload: None
    d._audit_workspace_id = lambda: "ws_r6_test"
    kwargs: dict[str, Any] = {
        "session": {
            "advisor_session_id": "adv_r6_gate",
            "ag_session_id": "ag_r6_gate",
            "workspace_id": "ws_r6_test",
        },
        "prompt": "/ag-advisor test",
        "mode": "review",
        "task_id": "task_r6_gate",
        "ensure_tunnel": False,
        "handoff_id": "ho_r6_gate",
        "notify_missing_bridge": False,
    }
    not_ready = d._dispatch_prompt_now(**kwargs)
    assert not_ready["dispatched"] is False
    assert not_ready["bridge_connected"] is True
    assert not_ready["pwa_tab_ready"] is False
    assert d.ws_hub.published == []
    assert d._pwa_bridge_tab_ready() is False

    d._bridge_pwa_windows = {
        "pwa_window_id": 77,
        "windows": [
            {"window_id": 77, "window_type": "app", "tab_count": 1, "gemini_tab_count": 1}
        ],
        "candidate_windows": [],
        "updated_at": "2026-12-18T00:00:00Z",
    }
    assert d._pwa_bridge_tab_ready() is True
    ready = d._dispatch_prompt_now(**kwargs)
    assert ready["dispatched"] is True
    assert ready["pwa_tab_ready"] is True
    assert len(d.ws_hub.published) == 1
    assert d.ws_hub.published[0][0]["type"] == "dispatch_prompt"

    d._bridge_pwa_windows = {
        "pwa_window_id": None,
        "windows": [],
        "candidate_windows": [],
        "updated_at": None,
    }
    other = dict(kwargs)
    other.pop("handoff_id")
    res_other = d._dispatch_prompt_now(**other)
    assert res_other["dispatched"] is True


def test_on_pwa_tab_ready_retries_queued_handoff(daemon_factory, tmp_path: Path):
    repo = make_repo(tmp_path)
    edit_repo(repo, "pwa-ready")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=30,
        auto_handoff_max_auto_rounds=10,
        auto_handoff_max_diff_lines=10000,
    )
    session, snap = create_session(d, repo, ag_sid="ag-pwa-ready")
    task = add_task(d, session, repo, snap, "hook")
    d.ws_hub.connected = False
    res = d.auto_handoff.handle_task_queued(session, task)
    assert res["ok"] is True and res["debounced"] is True
    hid = res["handoff"]["handoff_id"]
    wait_state(d, hid, HandoffState.QUEUED.value, reason="bridge_offline", desc="queued offline")
    assert d.auto_handoff.status()["metrics"]["dispatches"] == 0

    d.ws_hub.connected = True
    d.auto_handoff.on_pwa_tab_ready()
    row = wait_dispatched(d, hid, desc="queued handoff dispatched when pwa tab ready")
    assert row["dispatch_attempts"] == 1
    wait_until(
        lambda: len([x for x in d.dispatches if x.get("delivered")]) == 1,
        desc="exactly one delivered dispatch after pwa ready",
    )
    delivered = [x for x in d.dispatches if x.get("delivered")]
    assert len(delivered) == 1
    assert delivered[0]["handoff_id"] == hid
    d.close()


def test_handle_dispatch_resolves_target_inside_try_for_failure_ack():
    bg = (PROJECT_ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    block = bg[
        bg.index("async function handleDispatch(msg) {") : bg.index("async function handleActivate(msg) {")
    ]
    enqueue_at = block.index("return enqueuePwaOp(async () => {")
    try_at = block.index("try {", enqueue_at)
    resolve_at = block.index("await resolveTargetTab(sid, requested, { forceFresh: false })", enqueue_at)
    assert try_at < resolve_at


def test_verdict_guard_and_in_flight_preference_for_duplicate_task_handoffs(
    daemon_factory, tmp_path: Path
):
    repo = make_repo(tmp_path)
    edit_repo(repo, "guard-1")
    d = daemon_factory(
        repo,
        auto_handoff_debounce_ms=20,
        auto_handoff_cooldown_seconds=0.0,
        auto_handoff_max_auto_rounds=5,
        auto_handoff_max_diff_lines=10000,
    )
    session, snap = create_session(d, repo, ag_sid="ag-guard")
    task = add_task(d, session, repo, snap, "hook")
    res = d.auto_handoff.handle_task_queued(session, task)
    hid = res["handoff"]["handoff_id"]
    wait_dispatched(d, hid)
    ack = d.auto_handoff.handle_dispatch_ack(
        {
            "handoff_id": hid,
            "task_id": task["task_id"],
            "ok": True,
            "stage": "SUBMITTED",
            "method": "content_click",
            "ts_ms": int(time.time() * 1000),
        }
    )
    assert ack["accepted"] is True
    # A newer terminal row for the same task must not steal the verdict away
    # from the still in-flight handoff.
    terminal_hid = "ho_zzzzzzzzzzzzzzzzzzzz"
    d.db.create_handoff(
        task_id=task["task_id"],
        advisor_session_id=session["advisor_session_id"],
        workspace_id=snap.workspace_id,
        ag_session_id=session["ag_session_id"],
        trigger_type="hook",
        stage="review",
        snapshot_hash=snap.snapshot_hash,
        idempotency_key="idem-terminal-newer-guard",
        generation=2,
        state=HandoffState.NEEDS_MANUAL,
        reason="auto_submit_mode_off",
        handoff_id=terminal_hid,
    )
    updated = d.auto_handoff.on_verdict_submitted(task, accepted=True, delivered=True)
    assert updated is not None and updated["handoff_id"] == hid
    assert updated["state"] == HandoffState.DELIVERED_TO_AG.value
    assert d.db.get_handoff(terminal_hid)["state"] == HandoffState.NEEDS_MANUAL.value

    # Terminal handoffs are not resurrected by a late verdict or delivery event.
    edit_repo(repo, "guard-2")
    snap2 = d.snapshot_manager.capture_snapshot(repo)
    task2 = add_task(d, session, repo, snap2, "hook")
    idem2 = d.auto_handoff.build_idempotency_key(str(snap2.workspace_id), "hook", str(snap2.snapshot_hash))
    d.db.create_handoff(
        task_id=task2["task_id"],
        advisor_session_id=session["advisor_session_id"],
        workspace_id=snap2.workspace_id,
        ag_session_id=session["ag_session_id"],
        trigger_type="hook",
        stage="review",
        snapshot_hash=snap2.snapshot_hash,
        idempotency_key=idem2,
        generation=2,
        state=HandoffState.NEEDS_MANUAL,
        reason="auto_submit_mode_off",
        handoff_id="ho_yyyyyyyyyyyyyyyyyyyy",
    )
    before = d.auto_handoff.status()["metrics"]["duplicate_triggers"]
    dup = d.auto_handoff.handle_task_queued(session, task2, auto_dispatch=False)
    assert dup["ok"] is True and dup["duplicate"] is True
    assert d.auto_handoff.status()["metrics"]["duplicate_triggers"] == before + 1
    late = d.auto_handoff.on_verdict_submitted(task2, accepted=True, delivered=True)
    assert late is not None and late["state"] == HandoffState.NEEDS_MANUAL.value
    assert d.auto_handoff.on_delivered_to_ag(task2)["state"] == HandoffState.NEEDS_MANUAL.value
    d.close()
