from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hooks import hook_forwarder  # noqa: E402

TOKEN = "hook-fastfail-secret-token-abc123"
PAYLOAD = b'{"event":"PostToolUse"}'


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def read(self, _limit: int = -1) -> bytes:
        return b"{}"


class FakeConnection:
    calls: list[dict[str, object]] = []
    behavior = "ok"

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        type(self).calls.append({"host": host, "port": port, "timeout": timeout})

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> None:
        if type(self).behavior == "refuse":
            raise ConnectionRefusedError("daemon unreachable")
        if type(self).behavior == "leak":
            auth = (headers or {}).get("Authorization", "")
            token = auth.split(" ", 1)[-1]
            raise RuntimeError(f"synthetic failure for {token}")

    def getresponse(self) -> FakeResponse:
        return FakeResponse(200 if type(self).behavior == "ok" else 503)

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _fake_http(monkeypatch: pytest.MonkeyPatch):
    FakeConnection.calls = []
    FakeConnection.behavior = "ok"
    monkeypatch.setattr(hook_forwarder.http.client, "HTTPConnection", FakeConnection)


def _runtime(tmp_path: Path, *, pid: int | None = None, boot_id: str | None = None, port: int = 28799) -> Path:
    data: dict[str, object] = {
        "host": "127.0.0.1",
        "local_port": port,
        "local_token": TOKEN,
    }
    if pid is not None:
        data["pid"] = pid
    if boot_id is not None:
        data["boot_id"] = boot_id
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _env(tmp_path: Path) -> dict[str, str]:
    return {"AG_ADVISOR_HOOK_LOG": str(tmp_path / "hook_forwarder.log")}


def test_dead_pid_fast_fails_without_network_or_log(tmp_path: Path) -> None:
    dead_pid = 99_999_999
    assert not hook_forwarder.is_pid_alive(dead_pid)
    runtime = _runtime(tmp_path, pid=dead_pid, boot_id="boot-dead")

    ok, info = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=_env(tmp_path))

    assert ok is False
    assert info == "daemon_not_running"
    assert FakeConnection.calls == []
    log_path = tmp_path / "hook_forwarder.log"
    assert not log_path.exists() or log_path.read_text(encoding="utf-8") == ""
    assert hook_forwarder.FORWARD_TIMEOUT_SECONDS <= 0.25


def test_missing_pid_is_backward_compatible_with_tight_timeout(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)

    ok, info = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=_env(tmp_path))

    assert ok is True
    assert info == "status=200"
    assert len(FakeConnection.calls) == 1
    timeout = float(FakeConnection.calls[0]["timeout"])
    assert 0 < timeout <= hook_forwarder.FORWARD_TIMEOUT_SECONDS <= 0.25


def test_two_failures_open_circuit_then_success_resets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(
        hook_forwarder,
        "time",
        types.SimpleNamespace(time=lambda: clock["now"], monotonic=time.monotonic),
    )
    runtime = _runtime(tmp_path, pid=os.getpid(), boot_id="boot-a")
    env = _env(tmp_path)
    circuit_path = tmp_path / "hook_forwarder.circuit.json"
    FakeConnection.behavior = "refuse"

    first = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)
    assert first[0] is False and "ConnectionRefusedError" in first[1]
    assert len(FakeConnection.calls) == 1
    assert not circuit_path.exists() or json.loads(circuit_path.read_text(encoding="utf-8")).get("failures") == 1

    second = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)
    assert second[0] is False and "ConnectionRefusedError" in second[1]
    assert len(FakeConnection.calls) == 2
    state = json.loads(circuit_path.read_text(encoding="utf-8"))
    assert state["failures"] == 2
    assert 59.0 <= float(state["open_until"]) - clock["now"] <= 61.0
    assert TOKEN not in circuit_path.read_text(encoding="utf-8")

    third = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)
    assert third == (False, "circuit_open")
    assert len(FakeConnection.calls) == 2
    log_text = (tmp_path / "hook_forwarder.log").read_text(encoding="utf-8")
    assert log_text.count("hook_forwarder") == 2
    assert TOKEN not in log_text

    clock["now"] += 61.0
    FakeConnection.behavior = "ok"
    ok, info = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)
    assert ok is True and info == "status=200"
    assert len(FakeConnection.calls) == 3
    assert not circuit_path.exists()

    FakeConnection.behavior = "refuse"
    assert hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)[0] is False
    state = json.loads(circuit_path.read_text(encoding="utf-8"))
    assert state["failures"] == 1
    assert float(state["open_until"]) == 0.0


def test_http_error_counts_and_runtime_rotation_clears_open_circuit(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, pid=os.getpid(), boot_id="boot-old")
    env = _env(tmp_path)
    FakeConnection.behavior = "http503"

    assert hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env) == (False, "http_status=503")
    assert hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env) == (False, "http_status=503")
    assert hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env) == (False, "circuit_open")
    assert len(FakeConnection.calls) == 2

    # A restarted daemon publishes a new boot_id; the stale open circuit must not block it.
    runtime = _runtime(tmp_path, pid=os.getpid(), boot_id="boot-new")
    FakeConnection.behavior = "ok"
    ok, info = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)
    assert ok is True and info == "status=200"
    assert len(FakeConnection.calls) == 3
    assert not (tmp_path / "hook_forwarder.circuit.json").exists()


def test_token_redaction_in_failures_and_logs(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, pid=os.getpid(), boot_id="boot-leak")
    env = _env(tmp_path)
    FakeConnection.behavior = "leak"

    ok, info = hook_forwarder.forward_payload(PAYLOAD, runtime_path=runtime, env=env)

    assert ok is False
    assert "[REDACTED]" in info
    assert TOKEN not in info
    log_text = (tmp_path / "hook_forwarder.log").read_text(encoding="utf-8")
    assert TOKEN not in log_text


def test_cli_dead_pid_exits_zero_quickly(tmp_path: Path) -> None:
    script = PROJECT_ROOT / "hooks" / "hook_forwarder.py"
    runtime = _runtime(tmp_path, pid=99_999_999, boot_id="boot-dead-cli")
    env = os.environ.copy()
    env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime)
    env["AG_ADVISOR_HOOK_LOG"] = str(tmp_path / "hook_forwarder.log")
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(script)],
        input="{\"event\":\"PreToolUse\"}",
        capture_output=True,
        text=True,
        timeout=5,
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    elapsed = time.monotonic() - started

    assert proc.returncode == 0
    assert proc.stdout.strip() == "{}"
    assert elapsed < 2.0
    assert TOKEN not in proc.stdout + proc.stderr
    log_path = tmp_path / "hook_forwarder.log"
    assert not log_path.exists() or log_path.read_text(encoding="utf-8") == ""
