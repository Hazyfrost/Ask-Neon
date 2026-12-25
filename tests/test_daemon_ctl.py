"""R20: detached daemon controller tests."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time

from scripts import daemon_ctl


def test_build_launch_command_line_and_wmi_script():
    cmd = daemon_ctl.build_launch_command_line(
        python_exe=r"C:\Python\python.exe",
        repo_root=r"C:\repo",
        config_path=r"C:\repo & cfg\config.json",
        perf_trace=True,
        trace_path=r"C:\tmp\trace.jsonl",
        health_timeout=12.5,
    )
    assert "AG_PERF_TRACE=1" in cmd
    assert "AG_PERF_TRACE_PATH=" in cmd
    assert "start_advisor.py" in cmd
    assert "--no-ui" in cmd
    assert "--health-timeout" in cmd
    assert "12.5" in cmd

    plain = daemon_ctl.build_launch_command_line(
        python_exe="python", repo_root="/repo", config_path="/repo/config.json", perf_trace=False
    )
    assert "AG_PERF_TRACE" not in plain

    script = daemon_ctl.build_wmi_script("echo 'hi'", r"C:\O'Brien\repo")
    assert "Win32_Process" in script
    assert "echo ''hi''" in script
    assert "O''Brien" in script


def test_queue_is_busy_variants():
    assert daemon_ctl.queue_is_busy({"active_turn": {"id": "1"}}) is True
    assert daemon_ctl.queue_is_busy({"busy": True}) is True
    assert daemon_ctl.queue_is_busy({"queue_depth": 2}) is True
    assert daemon_ctl.queue_is_busy({"queue_state": {"total": 1}}) is True
    assert daemon_ctl.queue_is_busy({"queue_state": {"active_turn": {"id": "x"}}}) is True
    assert daemon_ctl.queue_is_busy({"active_turn": None, "queue_depth": 0, "queue_state": {"total": 0}}) is False
    assert daemon_ctl.queue_is_busy(None) is False


def test_wait_until_ready_does_not_spin_when_bridge_unknown(monkeypatch):
    monkeypatch.setattr(daemon_ctl.snap, "_http_json", lambda url, **kw: {"ok": True, "status": 200})
    monkeypatch.setattr(
        daemon_ctl,
        "_status_http",
        lambda port, timeout=1.5: {"ok": True, "status": {"daemon": {"pid": 4321}}, "raw": {}},
    )
    start = time.monotonic()
    res = daemon_ctl.wait_until_ready(8000, timeout=5.0, wait_bridge=True, poll_interval=0.05)
    elapsed = time.monotonic() - start
    assert res["ok"] is True
    assert res["pid"] == 4321
    assert res["bridge_connected"] is None
    assert res["bridge_known"] is False
    assert elapsed < 1.0


def test_backup_db_online_and_integrity(tmp_path):
    db = tmp_path / "advisor.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES ('hello')")
    conn.commit()
    conn.close()

    out = daemon_ctl.backup_db(db, tmp_path / "backups")
    assert out["ok"] is True
    assert out["integrity"] == "ok"
    assert out["bytes"] > 0
    dest = tmp_path / out["path"] if not out["path"].startswith(str(tmp_path)) else None
    from pathlib import Path

    backup_path = Path(out["path"])
    assert backup_path.is_file()
    check = sqlite3.connect(backup_path)
    try:
        assert check.execute("SELECT v FROM t").fetchone()[0] == "hello"
    finally:
        check.close()
    missing = daemon_ctl.backup_db(tmp_path / "nope.db")
    assert missing["ok"] is False and missing["skipped"] is True


def test_cli_queue_busy_exit_code_12(monkeypatch, capsys):
    @contextlib.contextmanager
    def fake_lock(*args, **kwargs):
        yield {"pid": 1}

    monkeypatch.setattr(daemon_ctl, "control_lock", fake_lock)

    def fake_start(**kwargs):
        raise daemon_ctl.CtlError(
            "ERR_QUEUE_BUSY",
            "queue busy",
            exit_code=daemon_ctl.EXIT_QUEUE_BUSY,
            details={"queue_busy": True},
        )

    monkeypatch.setattr(daemon_ctl, "start_daemon", fake_start)
    rc = daemon_ctl.main(["start", "--dry-run"])
    assert rc == 12
    data = json.loads(capsys.readouterr().out.strip())
    assert data["ok"] is False
    assert data["error"] == "ERR_QUEUE_BUSY"
    assert data["details"]["queue_busy"] is True


def test_cli_status_emits_compact_snapshot(monkeypatch, capsys):
    monkeypatch.setattr(
        daemon_ctl.snap,
        "collect_status_snapshot",
        lambda **kwargs: {"schema": "ag_advisor_status_snapshot_v1", "ok": True, "ts": 1},
    )
    rc = daemon_ctl.main(["status", "--port", "8000"])
    assert rc == 0
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) == 1
    assert json.loads(out)["schema"] == "ag_advisor_status_snapshot_v1"
