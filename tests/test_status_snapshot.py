"""R20: status snapshot helper tests (<=2KB compact, no token leak, needs_ag_restart)."""
from __future__ import annotations

import json
from datetime import timezone
from pathlib import Path

from scripts import status_snapshot as snap


def test_needs_ag_restart_matrix():
    start = 1_700_000_000.0
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": True, "patch_mtime": start + 3.0}, start
    ) is True
    # within 2s tolerance -> false
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": True, "patch_mtime": start + 2.0}, start
    ) is False
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": True, "patch_mtime": start - 10.0}, start
    ) is False
    assert snap.compute_needs_ag_restart(
        {"state": "stale", "up_to_date": True, "patch_mtime": start + 10.0}, start
    ) is False
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": False, "patch_mtime": start + 10.0}, start
    ) is False
    assert snap.compute_needs_ag_restart({"state": "patched", "up_to_date": True}, start) is False
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": True, "patch_mtime": start + 10.0}, None
    ) is False
    # ISO timestamp accepted
    iso = snap.datetime.fromtimestamp(start + 5.0, tz=timezone.utc).isoformat()
    assert snap.compute_needs_ag_restart(
        {"state": "patched", "up_to_date": True, "patched_at": iso}, start
    ) is True


def test_truncate_snapshot_stays_within_budget_and_valid_json():
    big = {
        "schema": "ag_advisor_status_snapshot_v1",
        "ts": 1700000000,
        "ok": True,
        "needs_ag_restart": True,
        "daemon": {"reachable": True, "running": True, "pid": 123, "long": "x" * 5000},
        "cft": {"root_pid": 1, "renderer_count": 2, "flags": ["a" * 500, "b" * 500], "detail": "y" * 1000},
        "mem": {"top_rss_mb": 100.0, "pids": list(range(500)), "detail": "z" * 1000},
        "git": {"head": "abc1234", "files": ["file" + str(i) for i in range(500)], "detail": "q" * 1000},
        "req": {"count": 3, "ids": ["R" + str(i) for i in range(40)], "detail": "w" * 1000},
        "patch": {"state": "patched", "up_to_date": True, "extra": "e" * 1000},
    }
    for budget in (2048, 512, 128):
        out = snap.truncate_snapshot(big, max_bytes=budget)
        raw = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(raw) <= budget, f"budget {budget} got {len(raw)}"
        assert json.loads(raw)["truncated"] is True


def test_trim_string_redacts_secrets():
    assert "[REDACTED]" in snap._trim_string("Bearer abc.DEF-123456_xyz")
    assert "[REDACTED]" in snap._trim_string("token=0123456789abcdef0123456789abcdef")
    assert snap._trim_string("  hello   world  ") == "hello world"


def test_collect_status_snapshot_compact_and_no_token(monkeypatch, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "requirements.md").write_text(
        "# req\n- [ ] **R91** one\n- [x] **R90** done\n", encoding="utf-8"
    )
    secret_token = "tok-SUPER-SECRET-1234567890"

    monkeypatch.setattr(snap, "fetch_local_token", lambda base_url, timeout=1.5: secret_token)

    def fake_http(url, **kwargs):
        if url.endswith("/healthz"):
            return {"ok": True, "status": 200}
        if url.endswith("/api/status"):
            return {
                "ok": True,
                "payload": {
                    "ok": True,
                    "daemon": {"running": True, "pid": 4242, "started_at": 100.0, "local_port": 8000},
                    "overlay_patch": {"state": "patched", "up_to_date": True, "patch_mtime": 500.0},
                    "pending_count": 1,
                    "queue_depth": 0,
                    "active_turn": False,
                    "token": secret_token,
                },
            }
        if url.endswith("/api/overlay/patch-status"):
            return {"ok": True, "payload": {"state": "patched", "up_to_date": True, "patch_mtime": 500.0}}
        if url.endswith("/api/perf/summary"):
            return {"ok": True, "payload": {"enabled": True}}
        return {"ok": False}

    monkeypatch.setattr(snap, "_http_json", fake_http)
    monkeypatch.setattr(
        snap,
        "process_brief",
        lambda: {
            "ag_started_at": 100.0,
            "top_rss_mb": 123.0,
            "ag": {"found": True, "pid": 99},
            "cft": {"root_pid": None, "renderer_count": 0, "flags_count": 0},
        },
    )
    monkeypatch.setattr(snap, "git_brief", lambda path=None: {"head": "abc1234", "modified": 2, "untracked": 1})

    out = snap.collect_status_snapshot(workspace=workspace, port=8123, max_bytes=2048)
    raw = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(raw) <= 2048
    assert secret_token not in raw.decode("utf-8")
    assert out["ok"] is True
    assert out["needs_ag_restart"] is True
    assert out["daemon"]["reachable"] is True
    assert out["conn"]["bridge_connected"] is None
    assert out["conn"]["overlay_connected"] is None
    assert out["req"]["count"] == 1
    assert "R91" in out["req"]["ids"]


def test_safe_status_compact_reads_live_connection_fields():
    out = snap._safe_status_compact(
        {
            "ok": True,
            "daemon": {"running": True, "pid": 7, "started_at": 12.5, "local_port": 8123},
            "pending_count": 3,
            "bridge_connected": True,
            "overlay_connected": True,
            "queue_depth": 2,
            "queue_length": 2,
            "active_turn": {"turn_id": "t1", "state": "running"},
            "overlay_patch": {"state": "pending_close", "up_to_date": False},
        }
    )
    assert out["bridge_connected"] is True
    assert out["overlay_connected"] is True
    assert out["queue_depth"] == 2
    assert out["active_turn"] is True
    assert out["pending_count"] == 3
    assert out["patch"]["state"] == "pending_close"


def test_requirements_unchecked_parses_file(tmp_path):
    (tmp_path / "requirements.md").write_text(
        "- [ ] **R31** a\n- [x] **R22** b\n- [ ] plain\n", encoding="utf-8"
    )
    out = snap.requirements_unchecked(tmp_path)
    assert out == {"count": 1, "ids": ["R31"]}
    assert snap.requirements_unchecked(tmp_path / "missing")["count"] == 0


def test_is_antigravity_app_process_rejects_script_hosts():
    # Script/shell hosts are never the app, even under an antigravity path.
    scratch_python = r"C:\Users\u\.gemini\antigravity\scratch\Gemini-Advisor\venv\Scripts\python.exe"
    assert snap._is_antigravity_app_process("python.exe", [scratch_python, "-m", "pytest"]) is False
    assert snap._is_antigravity_app_process("python", ["python"]) is False
    assert snap._is_antigravity_app_process("python3.11", []) is False
    assert snap._is_antigravity_app_process("pythonw.exe", ["pythonw.exe"]) is False
    for host in ("node", "node.exe", "cmd", "cmd.exe", "powershell", "powershell.exe",
                 "pwsh", "pwsh.exe", "bash", "bash.exe", "sh", "git", "git.exe",
                 "code", "code.exe"):
        assert snap._is_antigravity_app_process(host, [host]) is False, host

    # Genuine app executables are recognized via name or cmd[0] basename.
    assert snap._is_antigravity_app_process("Antigravity.exe", ["C:/Program Files/Antigravity/Antigravity.exe"]) is True
    assert snap._is_antigravity_app_process("antigravity", ["antigravity"]) is True
    assert snap._is_antigravity_app_process("", ["C:/Program Files/Antigravity/Antigravity.exe", "--type=renderer"]) is True
    assert snap._is_antigravity_app_process("unknown", ["antigravity.exe"]) is True
    assert snap._is_antigravity_app_process("antigravity-helper", ["antigravity-helper"]) is True
    assert snap._is_antigravity_app_process("my-antigravity", ["my-antigravity"]) is False
    assert snap._is_antigravity_app_process("antigravity.helper", ["antigravity.helper"]) is False


def test_process_brief_ignores_scratch_python_and_captures_ag_exe(monkeypatch):
    class FakeProc:
        def __init__(self, pid, name, cmd, create_time):
            self.info = {
                "pid": pid,
                "name": name,
                "cmdline": cmd,
                "create_time": create_time,
            }

        def memory_info(self):
            return type("Mem", (), {"rss": 12 * 1024 * 1024})()

        def parent(self):
            return None

    scratch_python = FakeProc(
        111,
        "python.exe",
        [
            r"C:\Users\u\AppData\Local\Programs\Python\Python311\python.exe",
            "-m", "pytest",
            r"C:\Users\u\.gemini\antigravity\scratch\Gemini-Advisor\tests",
        ],
        900.0,  # older than the real app -> would win under the old substring check
    )
    ag_exe = FakeProc(
        222,
        "Antigravity.exe",
        [r"C:/Program Files/Antigravity/Antigravity.exe", "--type=renderer"],
        1000.0,
    )

    class FakePsutil:
        @staticmethod
        def process_iter(attrs=None):
            return [scratch_python, ag_exe]

    monkeypatch.setattr(snap, "_psutil", lambda: FakePsutil)
    out = snap.process_brief()

    # The scratch python.exe must NOT set ag_started_at; only Antigravity.exe does.
    assert out["ag_started_at"] == 1000.0
    assert out["ag_started_at"] != 900.0
