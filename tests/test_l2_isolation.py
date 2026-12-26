"""L2 same-account isolated workflow acceptance tests.

Covers:
- strict default_gem_url validation and example defaults
- cold-start session_fork_snapshot(action="get") with omitted/latest session id,
  newest snapshot lookup, deterministic workspace fallback and isolation notice
- seal_cloud_chat 409 guard, successful reset preserving SQLite history/snapshots
- idle tunnel auto-close with simulated clock and background watcher
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig, ConfigError, compute_workspace_id, load_config  # noqa: E402
from daemon.contracts import FORK_SNAPSHOT_FIELDS  # noqa: E402
from daemon.git_context import ISOLATION_NOTICE, with_isolation_notice  # noqa: E402
from daemon.main import AdvisorDaemon, create_local_app  # noqa: E402
from daemon.remote_mcp import RemoteToolService  # noqa: E402
from daemon.tunnel_manager import TunnelManager  # noqa: E402
from ui.app import (  # noqa: E402
    REMOTE_MCP_APP_NAME,
    SEAL_CLOUD_CHAT_PROMPT,
    SEALED_CONTINUE_PROMPT,
    SKILL_PREFIX,
    UNBOUND_REVIEW_PROMPT,
    build_skill_prompt,
)


def make_workspace(tmp_path: Path) -> Path:
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def make_config_doc(tmp_path: Path, workspace: Path, **overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "allowed_workspaces": [str(workspace)],
        "db_path": str((tmp_path / "advisor.sqlite3").resolve()),
        "local_port": 28791,
        "remote_port": 28801,
        "tunnel_provider": "tailscale",
        "paused_writes": False,
    }
    doc.update(overrides)
    return doc


def six_field_payload(marker: str) -> dict[str, str]:
    return {
        "original_goal": f"{marker} original goal",
        "completed_work": f"{marker} completed work",
        "key_decisions_and_rejected": f"{marker} decisions",
        "important_files": f"{marker} files",
        "open_issues": f"{marker} issues",
        "prior_advice_and_resolution": f"{marker} advice",
    }


@contextlib.contextmanager
def make_daemon(
    tmp_path: Path,
    *,
    config_overrides: dict[str, Any] | None = None,
    tunnel_manager: TunnelManager | None = None,
    startup: bool = False,
) -> Iterator[tuple[AdvisorDaemon, Path, AdvisorConfig]]:
    workspace = make_workspace(tmp_path)
    home = (tmp_path / "home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    doc = make_config_doc(tmp_path, workspace, **(config_overrides or {}))
    config = AdvisorConfig.model_validate(doc)
    if tunnel_manager is None:
        tunnel_manager = TunnelManager(
            local_port=config.local_port,
            remote_port=config.remote_port,
            which=lambda _name: None,
            idle_timeout_minutes=config.tunnel_idle_timeout_minutes,
        )
    daemon = AdvisorDaemon(
        config,
        home_dir=str(home),
        tunnel_manager=tunnel_manager,
    )
    started = False
    try:
        if startup:
            daemon.startup()
            started = True
        yield daemon, workspace, config
    finally:
        if started:
            daemon.shutdown()
        else:
            try:
                daemon.db.close()
            except Exception:
                pass


def add_verdict_task(
    daemon: AdvisorDaemon,
    session: dict[str, Any],
    *,
    task_id: str,
    step_seq: int,
    verdict: str,
    summary: str,
    advice: str,
    issues: list[dict[str, Any]] | None = None,
    intent: str = "",
) -> dict[str, Any]:
    daemon.db.create_task(
        advisor_session_id=session["advisor_session_id"],
        workspace_id=session["workspace_id"],
        ag_session_id=session["ag_session_id"],
        execution_id=f"exec-{task_id}",
        event_id=f"event-{task_id}",
        generation=int(session["current_generation"]),
        trigger_type="manual",
        stage=f"stage-{step_seq}",
        snapshot_hash=f"hash-{task_id}",
        review_state="READY",
        intent=intent or summary,
        step_seq=step_seq,
        task_id=task_id,
    )
    return daemon.db.update_task(
        task_id,
        review_state="READY",
        verdict=verdict,
        verdict_json={
            "summary_one_line": summary,
            "advice_for_ag": advice,
            "issues": issues or [],
        },
        user_confirmed=1,
    )


def test_l2_config_validation_and_example_defaults(tmp_path: Path) -> None:
    example = load_config(PROJECT_ROOT / "config.example.json")
    assert example.default_gem_url == "https://gemini.google.com/app"
    assert example.tunnel_idle_timeout_minutes == 30
    assert example.ephemeral_chat_mode is True

    repo_config = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    assert repo_config["default_gem_url"] == "https://gemini.google.com/app"

    assert SKILL_PREFIX == "/ag-advisor"
    assert REMOTE_MCP_APP_NAME == "antigravity-gemini-advisor-remote"
    assert build_skill_prompt("接续") == "/ag-advisor @antigravity-gemini-advisor-remote 接续"
    assert SEALED_CONTINUE_PROMPT == "/ag-advisor @antigravity-gemini-advisor-remote 接续"
    assert UNBOUND_REVIEW_PROMPT == "/ag-advisor @antigravity-gemini-advisor-remote 审改动"
    assert SEAL_CLOUD_CHAT_PROMPT == "/ag-advisor @antigravity-gemini-advisor-remote 封存"

    ws = make_workspace(tmp_path)
    empty_cfg = AdvisorConfig.model_validate(make_config_doc(tmp_path, ws))
    assert empty_cfg.default_gem_url == ""
    assert empty_cfg.tunnel_idle_timeout_minutes == 30
    assert empty_cfg.ephemeral_chat_mode is True

    valid_cfg = AdvisorConfig.model_validate(
        make_config_doc(
            tmp_path,
            ws,
            default_gem_url="https://gemini.google.com/gem/custom-fixed-gem",
            tunnel_idle_timeout_minutes=0,
            ephemeral_chat_mode=False,
        )
    )
    assert valid_cfg.default_gem_url == "https://gemini.google.com/gem/custom-fixed-gem"
    assert valid_cfg.tunnel_idle_timeout_minutes == 0
    assert valid_cfg.ephemeral_chat_mode is False

    invalid_urls = [
        "http://gemini.google.com/app/abc",
        "https://example.com/gem/abc",
        "gemini.google.com/app/abc",
        "https://gemini.google.com",
        "https://gemini.google.com.evil.test/app/abc",
        " https://gemini.google.com/app/abc",
        "https://gemini.google.com/app/abc with-space",
        "【别的占位符】",
    ]
    for index, bad_url in enumerate(invalid_urls):
        cfg_path = tmp_path / f"bad-config-{index}.json"
        cfg_path.write_text(
            json.dumps(
                make_config_doc(tmp_path, ws, default_gem_url=bad_url),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError) as exc_info:
            load_config(cfg_path)
        assert "CONFIG_VALIDATION_FAILED" in str(exc_info.value)

    with pytest.raises(Exception):
        AdvisorConfig.model_validate(
            make_config_doc(tmp_path, ws, default_gem_url=123)
        )

    assert with_isolation_notice("hello").splitlines()[0] == ISOLATION_NOTICE
    assert ISOLATION_NOTICE.startswith("[ISOLATION] ")


def test_cold_start_snapshot_latest_and_deterministic_fallback(tmp_path: Path) -> None:
    with make_daemon(tmp_path) as (daemon, workspace, _config):
        engine = daemon.fork_engine
        session1 = engine.ensure_session(str(workspace), "ag-old-1", title="旧会话 1")
        session2 = engine.ensure_session(str(workspace), "ag-old-2", title="旧会话 2")
        ws_id = session1["workspace_id"]
        assert session2["workspace_id"] == ws_id

        daemon.db.upsert_memory(
            mem_id="mem-l2-1",
            workspace_id=ws_id,
            category="decision",
            title="L2 隔离决策",
            content="MEMORY_RECENT_MARKER 仅基于本工作区数据回答",
            source="gemini",
        )
        add_verdict_task(
            daemon,
            session1,
            task_id="task-oldest",
            step_seq=1,
            verdict="PASS",
            summary="OLDEST_VERDICT_MARKER",
            advice="oldest advice",
        )
        add_verdict_task(
            daemon,
            session1,
            task_id="task-warn",
            step_seq=2,
            verdict="WARN",
            summary="WARN_SUMMARY_MARKER",
            advice="WARN_ADVICE_MARKER",
            issues=[
                {
                    "severity": "high",
                    "file": "app.py",
                    "line": 10,
                    "message": "UNRESOLVED_WARN_ISSUE_MARKER",
                }
            ],
        )
        add_verdict_task(
            daemon,
            session2,
            task_id="task-block",
            step_seq=3,
            verdict="BLOCK",
            summary="BLOCK_SUMMARY_MARKER",
            advice="BLOCK_ADVICE_MARKER",
            issues=[
                {
                    "severity": "critical",
                    "file": "app.py",
                    "line": 20,
                    "message": "UNRESOLVED_BLOCK_ISSUE_MARKER",
                }
            ],
        )
        add_verdict_task(
            daemon,
            session2,
            task_id="task-latest",
            step_seq=4,
            verdict="PASS",
            summary="LATEST_PASS_SUMMARY_MARKER",
            advice="LATEST_PASS_ADVICE_MARKER",
        )

        fallback1 = engine.get_fork_snapshot(str(workspace))
        fallback2 = engine.get_fork_snapshot(str(workspace), "latest")
        assert fallback1["snapshot_id"] == fallback2["snapshot_id"]
        assert fallback1["snapshot_id"].startswith("fork_fb_")
        assert fallback1["source_type"] == "local_fallback"
        assert fallback1["payload"] == fallback2["payload"]
        payload = fallback1["payload"]
        assert set(payload.keys()) == set(FORK_SNAPSHOT_FIELDS)
        assert all(str(payload[key]).strip() for key in FORK_SNAPSHOT_FIELDS)
        assert "MEMORY_RECENT_MARKER" in payload["key_decisions_and_rejected"]
        assert "LATEST_PASS_SUMMARY_MARKER" in payload["completed_work"]
        assert "WARN_SUMMARY_MARKER" in payload["completed_work"]
        assert "BLOCK_SUMMARY_MARKER" in payload["completed_work"]
        assert "OLDEST_VERDICT_MARKER" not in payload["completed_work"]
        assert "UNRESOLVED_WARN_ISSUE_MARKER" in payload["open_issues"]
        assert "UNRESOLVED_BLOCK_ISSUE_MARKER" in payload["open_issues"]
        assert "WARN_ADVICE_MARKER" in payload["prior_advice_and_resolution"]

        service = RemoteToolService(daemon)
        got_latest = service.session_fork_snapshot(
            action="get", workspace_path=str(workspace)
        )
        assert got_latest["ok"] is True
        assert got_latest["fork_snapshot_id"] == fallback1["snapshot_id"]
        assert got_latest["rendered_text"].splitlines()[0] == ISOLATION_NOTICE
        assert got_latest["text"].splitlines()[0] == ISOLATION_NOTICE
        assert "MEMORY_RECENT_MARKER" in got_latest["rendered_text"]
        assert got_latest["payload"] == fallback1["payload"]
        got_latest_explicit = service.session_fork_snapshot(
            action="get", workspace_path=str(workspace), source_ag_session_id="latest"
        )
        assert got_latest_explicit["fork_snapshot_id"] == fallback1["snapshot_id"]

        saved_first = service.session_fork_snapshot(
            action="save",
            workspace_path=str(workspace),
            source_ag_session_id="ag-old-1",
            payload=six_field_payload("OLDER_CURATED_MARKER"),
        )
        assert saved_first["ok"] is True
        time.sleep(0.02)
        saved_second = service.session_fork_snapshot(
            action="save",
            workspace_path=str(workspace),
            source_ag_session_id="ag-old-2",
            payload=six_field_payload("NEWEST_CURATED_MARKER"),
        )
        assert saved_second["ok"] is True
        assert saved_first["fork_snapshot_id"] != saved_second["fork_snapshot_id"]

        got_curated = service.session_fork_snapshot(
            action="get", workspace_path=str(workspace)
        )
        assert got_curated["ok"] is True
        assert got_curated["fork_snapshot_id"] == saved_second["fork_snapshot_id"]
        assert "NEWEST_CURATED_MARKER" in got_curated["payload"]["original_goal"]
        assert got_curated["rendered_text"].splitlines()[0] == ISOLATION_NOTICE
        assert "NEWEST_CURATED_MARKER" in got_curated["rendered_text"]

        got_explicit = service.session_fork_snapshot(
            action="get",
            workspace_path=str(workspace),
            source_ag_session_id="ag-old-1",
        )
        assert got_explicit["fork_snapshot_id"] == saved_first["fork_snapshot_id"]
        assert "OLDER_CURATED_MARKER" in got_explicit["payload"]["original_goal"]


def test_seal_cloud_chat_requires_snapshot_and_preserves_history(tmp_path: Path) -> None:
    with make_daemon(
        tmp_path,
        config_overrides={"local_port": 28791, "remote_port": 28801, "tunnel_idle_timeout_minutes": 0},
        startup=True,
    ) as (daemon, workspace, config):
        home = Path(daemon.home_dir)
        runtime = json.loads((home / "runtime.json").read_text(encoding="utf-8"))
        token = runtime["local_token"]
        headers = {"Authorization": f"Bearer {token}"}
        client = TestClient(create_local_app(daemon), base_url=f"http://127.0.0.1:{config.local_port}")
        try:
            session = daemon.fork_engine.ensure_session(str(workspace), "ag-seal", title="封存测试")
            sid = session["advisor_session_id"]
            ws_id = session["workspace_id"]
            gemini_url = "https://gemini.google.com/app/seal-test-chat"
            daemon.bind_gemini_url(sid, gemini_url)
            before = daemon.db.get_session(sid)
            assert before is not None
            assert before["gemini_chat_url"] == gemini_url
            before_gen = int(before["current_generation"])

            task = add_verdict_task(
                daemon,
                before,
                task_id="task-seal-history",
                step_seq=1,
                verdict="WARN",
                summary="SEAL_HISTORY_SUMMARY_MARKER",
                advice="keep history",
            )

            resp_409 = client.post(
                f"/api/sessions/{sid}/seal_cloud_chat", json={}, headers=headers
            )
            assert resp_409.status_code == 409, resp_409.text
            body_409 = resp_409.json()
            assert body_409["ok"] is False
            assert body_409["error"] == "SNAPSHOT_NOT_SAVED"
            unchanged = daemon.db.get_session(sid)
            assert unchanged is not None
            assert unchanged["gemini_chat_url"] == gemini_url
            assert int(unchanged["current_generation"]) == before_gen

            snapshot_payload = six_field_payload("SEAL_SNAPSHOT_MARKER")
            snapshot = daemon.fork_engine.save_fork_snapshot(
                str(workspace), "ag-seal", snapshot_payload
            )
            snapshot_id = snapshot["snapshot_id"]
            tasks_before = daemon.db.list_tasks(advisor_session_id=sid, limit=100)
            memory = daemon.db.upsert_memory(
                mem_id="mem-seal-history",
                workspace_id=ws_id,
                category="constraint",
                title="封存历史记忆",
                content="SEAL_MEMORY_MARKER",
                source="user",
            )

            resp_ok = client.post(
                f"/api/sessions/{sid}/seal_cloud_chat", json={}, headers=headers
            )
            assert resp_ok.status_code == 200, resp_ok.text
            assert resp_ok.json() == {"ok": True, "safe_to_delete_cloud_chat": True}

            after = daemon.db.get_session(sid)
            assert after is not None
            assert after["gemini_chat_url"] is None
            assert int(after["current_generation"]) == before_gen + 1
            assert int(after["version"]) == int(before["version"]) + 1

            tasks_after = daemon.db.list_tasks(advisor_session_id=sid, limit=100)
            assert [row["task_id"] for row in tasks_after] == [
                row["task_id"] for row in tasks_before
            ]
            kept_task = daemon.db.get_task(task["task_id"])
            assert kept_task is not None
            assert kept_task["verdict"] == "WARN"
            assert "SEAL_HISTORY_SUMMARY_MARKER" in str(kept_task["verdict_json"])

            kept_snapshot = daemon.db.get_fork_snapshot(snapshot_id)
            assert kept_snapshot is not None
            assert kept_snapshot["inherited_payload_json"] == snapshot["inherited_payload_json"]
            kept_memory = daemon.db.get_memory(memory["mem_id"])
            assert kept_memory is not None and kept_memory["content"] == "SEAL_MEMORY_MARKER"

            logs = daemon.db.list_logs(workspace_id=ws_id, log_type="auth_event", limit=100)
            assert any("seal" in str(row.get("title", "")).lower() for row in logs)

            # force=true bypasses the snapshot guard on a separate unbound session.
            forced_session = daemon.fork_engine.ensure_session(str(workspace), "ag-force", title="强制")
            fsid = forced_session["advisor_session_id"]
            daemon.bind_gemini_url(fsid, "https://gemini.google.com/app/force-test")
            forced_before = daemon.db.get_session(fsid)
            assert forced_before is not None
            resp_force = client.post(
                f"/api/sessions/{fsid}/seal_cloud_chat",
                json={"force": True},
                headers=headers,
            )
            assert resp_force.status_code == 200, resp_force.text
            assert resp_force.json() == {"ok": True, "safe_to_delete_cloud_chat": True}
            forced_after = daemon.db.get_session(fsid)
            assert forced_after is not None
            assert forced_after["gemini_chat_url"] is None
            assert int(forced_after["current_generation"]) == int(forced_before["current_generation"]) + 1
        finally:
            client.close()


def test_tunnel_idle_auto_close_with_simulated_clock(tmp_path: Path) -> None:
    now = [1000.0]
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        args = cmd[1:]
        if args == ["funnel", "--bg", "28801"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if args == ["status", "--json"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"Self": {"DNSName": "l2-idle.tailnet.ts.net."}}),
                stderr="",
            )
        if args == ["funnel", "off"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected tailscale command: {cmd}")

    tm = TunnelManager(
        local_port=28791,
        remote_port=28801,
        preferred="tailscale",
        which=lambda name: "/fake/tailscale" if name == "tailscale" else None,
        runner=fake_runner,
        idle_timeout_minutes=1,
        clock=lambda: now[0],
    )
    with make_daemon(
        tmp_path,
        config_overrides={
            "local_port": 28791,
            "remote_port": 28801,
            "tunnel_provider": "tailscale",
            "tunnel_idle_timeout_minutes": 1,
        },
        tunnel_manager=tm,
        startup=False,
    ) as (daemon, _workspace, _config):
        ws_id = compute_workspace_id(_workspace)

        started = daemon.start_tunnel()
        assert started["ok"] is True
        status = started["tunnel"]
        assert status["running"] is True
        assert status["last_remote_activity_at"]
        assert status["idle_timeout_minutes"] == 1
        assert status["idle_remaining_seconds"] == 60
        assert all("28791" not in str(call) for call in calls)

        # Activity resets the idle timer.
        now[0] = 1040.0
        daemon.record_remote_activity()
        updated_status = tm.status()
        assert updated_status["idle_remaining_seconds"] == 60

        now[0] = 1080.0  # Only 40s idle after activity.
        assert daemon.run_tunnel_idle_check() is False
        assert tm.status()["running"] is True

        now[0] = 1101.0  # 61s idle > 60s threshold.
        assert daemon.run_tunnel_idle_check() is True
        stopped = tm.status()
        assert stopped["running"] is False
        assert stopped["public_url"] is None
        assert ["funnel", "off"] in [call[1:] for call in calls]

        logs = daemon.db.list_logs(workspace_id=ws_id, log_type="remote_call", limit=200)
        idle_logs = [row for row in logs if row.get("title") == "tunnel_idle_auto_closed"]
        assert len(idle_logs) >= 1
        detail = idle_logs[-1].get("detail_json")
        if isinstance(detail, str):
            detail_obj = json.loads(detail)
        else:
            detail_obj = detail
        assert detail_obj["idle_timeout_minutes"] == 1
        assert detail_obj["remote_port"] == 28801

        events = daemon.db.list_events(boot_id=daemon.boot_id, after_seq=0, limit=500)
        auto_closed_events = []
        for event in events:
            if event.get("event_type") != "tunnel_state_changed":
                continue
            payload = event.get("payload_json")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict) and payload.get("auto_closed"):
                auto_closed_events.append(payload)
        assert auto_closed_events, "expected tunnel_state_changed WS journal event"
        assert auto_closed_events[-1]["auto_closed"] is True
        assert auto_closed_events[-1]["reason"] == "idle_timeout"
        assert auto_closed_events[-1]["running"] is False

        # Background watcher loop also triggers auto-close using the simulated clock.
        now[0] = 2000.0
        daemon.tunnel_idle_check_interval_seconds = 0.02
        restarted = daemon.start_tunnel()
        assert restarted["tunnel"]["running"] is True
        daemon._start_tunnel_idle_watcher()
        try:
            now[0] = 2061.0
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and tm.status()["running"]:
                time.sleep(0.02)
            assert tm.status()["running"] is False
            logs_after = daemon.db.list_logs(
                workspace_id=ws_id, log_type="remote_call", limit=200
            )
            assert sum(
                1 for row in logs_after if row.get("title") == "tunnel_idle_auto_closed"
            ) >= 2
        finally:
            daemon._stop_tunnel_idle_watcher()
