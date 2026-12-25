from __future__ import annotations

import atexit
import signal
import subprocess
from pathlib import Path

import pytest

import daemon.main as main_mod
from daemon.auth import LocalAuthManager


def test_run_daemon_registers_and_unregisters_atexit_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    registered: list[object] = []
    unregistered: list[object] = []

    class FakeDaemon:
        def __init__(self, config, config_path=None) -> None:
            self.config = config
            self.config_path = config_path

        def startup(self):
            events.append("startup")
            raise RuntimeError("startup failure")

        def shutdown(self) -> None:
            events.append("shutdown")

    monkeypatch.setattr(main_mod, "load_config", lambda path: object())
    monkeypatch.setattr(main_mod, "AdvisorDaemon", FakeDaemon)
    monkeypatch.setattr(signal, "signal", lambda *args, **kwargs: None)
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **kw: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))

    with pytest.raises(RuntimeError, match="startup failure"):
        main_mod.run_daemon(tmp_path / "config.json")

    assert len(registered) == 1
    assert callable(registered[0])
    assert unregistered == registered
    assert events == ["startup", "shutdown"]


def test_local_auth_cleanup_removes_runtime_and_lock_idempotently(tmp_path: Path) -> None:
    auth = LocalAuthManager(
        home_dir=tmp_path,
        local_port=23456,
        icacls_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    auth.acquire_lock()
    assert auth.lock_acquired
    auth.write_runtime(remote_port=23457)
    assert auth.runtime_path.exists()
    assert auth.lock_path.exists()

    auth.cleanup()
    assert not auth.runtime_path.exists()
    assert not auth.lock_path.exists()
    assert auth.lock_acquired is False

    # Repeated cleanup/release must be safe no-ops after partial or full exit.
    auth.cleanup()
    auth.release_lock()
    assert not auth.runtime_path.exists()
    assert not auth.lock_path.exists()
