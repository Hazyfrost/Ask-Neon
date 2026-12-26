"""PIN guessing limits and tunnels that outlive the daemon."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.remote_auth import RemoteAuthManager  # noqa: E402
from daemon.tunnel_manager import TunnelError, TunnelManager  # noqa: E402


def _wrong(auth: RemoteAuthManager) -> str:
    return "000000" if auth.get_pin() != "000000" else "111111"


def test_pin_guessing_is_locked_out_with_growing_delays() -> None:
    now = [1000.0]
    auth = RemoteAuthManager(clock=lambda: now[0])
    for _ in range(5):
        assert auth.consume_pin(_wrong(auth)) is False
    assert auth.pin_lock_remaining() == 60
    # While locked even the right PIN is refused, so guesses reveal nothing.
    assert auth.consume_pin(auth.get_pin()) is False

    now[0] += 61
    for _ in range(5):
        auth.consume_pin(_wrong(auth))
    assert auth.pin_lock_remaining() == 120

    now[0] += 121
    assert auth.consume_pin(auth.get_pin()) is True
    auth.consume_pin(_wrong(auth))
    assert auth.pin_lock_remaining() == 0


def test_resetting_the_pin_locally_lifts_the_lock() -> None:
    auth = RemoteAuthManager(clock=lambda: 1000.0)
    for _ in range(5):
        auth.consume_pin(_wrong(auth))
    auth.reset_pin()
    assert auth.consume_pin(auth.get_pin()) is True


class FakeTailscale:
    """Models the serve config that ``tailscale funnel --bg`` leaves behind."""

    def __init__(self, port: int, *, off_works: tuple[str, ...] = ("off",)) -> None:
        self.port = port
        self.active = True
        self.off_works = off_works

    def __call__(self, cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        args = cmd[1:]
        out = ""
        if args == ["funnel", "status", "--json"]:
            host = "box.tail1.ts.net:443"
            proxy = {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{self.port}"}}}
            out = json.dumps({"Web": {host: proxy}, "AllowFunnel": {host: True}} if self.active else {})
        elif args[-1] == "off":
            if " ".join(args[1:]) in self.off_works:
                self.active = False
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def _manager(runner: FakeTailscale) -> TunnelManager:
    return TunnelManager(tailscale_bin="/fake/tailscale", cloudflared_bin="", runner=runner)


def test_new_process_adopts_a_funnel_left_running() -> None:
    tailscale = FakeTailscale(28800)
    manager = _manager(tailscale)
    assert manager.status()["running"] is False
    adopted = manager.reconcile_leftovers()
    assert adopted["running"] is True
    assert adopted["public_url"] == "https://box.tail1.ts.net"
    assert adopted["idle_remaining_seconds"] > 0
    assert manager.stop()["running"] is False
    assert tailscale.active is False


def test_stop_closes_a_leftover_funnel_without_prior_reconciliation() -> None:
    tailscale = FakeTailscale(28800)
    assert _manager(tailscale).stop()["running"] is False
    assert tailscale.active is False


def test_a_funnel_for_another_port_is_left_alone() -> None:
    tailscale = FakeTailscale(9999)
    manager = _manager(tailscale)
    assert manager.reconcile_leftovers()["running"] is False
    manager.stop()
    assert tailscale.active is True


def test_stop_never_claims_success_while_still_public() -> None:
    newer_cli = FakeTailscale(28800, off_works=("--https=443 off",))
    assert _manager(newer_cli).stop()["running"] is False
    assert newer_cli.active is False

    stuck = _manager(FakeTailscale(28800, off_works=()))
    with pytest.raises(TunnelError, match="still public"):
        stuck.stop()
    assert stuck.status()["running"] is True


def test_status_answers_while_start_holds_the_lock() -> None:
    manager = _manager(FakeTailscale(28800))
    manager.status()
    release = threading.Event()
    held = threading.Event()

    def hold() -> None:
        with manager._lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    started = time.monotonic()
    status = manager.status()
    elapsed = time.monotonic() - started
    release.set()
    thread.join()
    assert status["transitioning"] is True
    assert elapsed < 1.0
