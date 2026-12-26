"""Unit tests for Antigravity-bound Remote MCP tunnel keep-alive lifecycle."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
import threading

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.config import AdvisorConfig
from daemon.main import AdvisorDaemon


class _FakeTunnel:
    def __init__(self) -> None:
        self.running = False
        self.starts = 0
        self.stops = 0

    def status(self) -> dict:
        return {
            "running": self.running,
            "provider": "tailscale" if self.running else None,
            "public_url": "https://example.ts.net" if self.running else None,
            "idle_remaining_seconds": 0,
        }

    def start(self) -> dict:
        self.running = True
        self.starts += 1
        return self.status()

    def stop(self) -> dict:
        self.running = False
        self.stops += 1
        return self.status()


def _make_stub_daemon(tmp_path: Path, *, keep_alive: bool = True, grace_s: int = 30) -> tuple[AdvisorDaemon, _FakeTunnel]:
    cfg = AdvisorConfig(
        allowed_workspaces=[str(tmp_path)],
        db_path=str(tmp_path / "adv.sqlite3"),
        tunnel_idle_timeout_minutes=1,
        tunnel_keep_alive_while_antigravity_running=keep_alive,
        tunnel_antigravity_grace_seconds=grace_s,
    )
    ft = _FakeTunnel()
    d = AdvisorDaemon.__new__(AdvisorDaemon)
    d.config = cfg
    d.op_lock = threading.RLock()
    d.tunnel_manager = ft
    d._tunnel_manual_stopped = False
    d._tunnel_ag_absent_since = None
    d._tunnel_ag_last_attempt = 0.0
    d._broadcast_tunnel_state = lambda: None  # type: ignore[method-assign]
    d.start_tunnel = lambda: (setattr(d, "_tunnel_manual_stopped", False), ft.start())[1]  # type: ignore[method-assign]
    d.stop_tunnel = lambda: (setattr(d, "_tunnel_manual_stopped", True), ft.stop())[1]  # type: ignore[method-assign]
    return d, ft


def test_tunnel_auto_starts_while_antigravity_runs_and_stops_after_grace(tmp_path: Path) -> None:
    d, ft = _make_stub_daemon(tmp_path, keep_alive=True, grace_s=30)

    # Antigravity running -> auto starts tunnel
    assert d.run_tunnel_antigravity_check(now=100.0, ag_running=True) == "started"
    assert ft.running is True
    assert ft.starts == 1

    # Stays alive while Antigravity is running and never idle-closes
    assert d.run_tunnel_antigravity_check(now=120.0, ag_running=True) == "alive"
    d._is_antigravity_running = staticmethod(lambda: True)  # type: ignore[method-assign]
    assert d.run_tunnel_idle_check(now=9999.0) is False
    assert ft.running is True

    # Brief Antigravity restart (<30s grace) -> does not flap tunnel
    assert d.run_tunnel_antigravity_check(now=200.0, ag_running=False) == "grace"
    assert d.run_tunnel_antigravity_check(now=220.0, ag_running=False) == "grace"
    assert ft.running is True

    # Antigravity stays closed >= 30s -> tunnel stops cleanly
    assert d.run_tunnel_antigravity_check(now=231.0, ag_running=False) == "stopped"
    assert ft.running is False
    assert ft.stops == 1


def test_tunnel_respects_manual_stop_until_antigravity_restarts(tmp_path: Path) -> None:
    d, ft = _make_stub_daemon(tmp_path, keep_alive=True, grace_s=10)
    assert d.run_tunnel_antigravity_check(now=10.0, ag_running=True) == "started"
    assert ft.running is True

    # User manually stops tunnel while Antigravity is running -> watcher respects it
    d.stop_tunnel()
    assert ft.running is False
    assert d.run_tunnel_antigravity_check(now=40.0, ag_running=True) == "manual_stopped"
    assert ft.running is False

    # Antigravity exits beyond grace -> manual_stopped resets; next Antigravity start re-enables tunnel
    assert d.run_tunnel_antigravity_check(now=50.0, ag_running=False) == "grace"
    assert d.run_tunnel_antigravity_check(now=65.0, ag_running=False) == "idle"
    assert d.run_tunnel_antigravity_check(now=80.0, ag_running=True) == "started"
    assert ft.running is True
