#!/usr/bin/env python3
"""Lightweight Antigravity hook event forwarder.

Reads one JSON hook payload from stdin and forwards it to the local daemon at
``POST http://127.0.0.1:<local_port>/api/hooks/event`` using the bearer token
from ``runtime.json``.

Design constraints:
- Uses Python standard library only and a hard 250 ms network timeout.
- Fast-fails when runtime.json points at a dead daemon PID and uses a short
  circuit breaker after repeated failures to avoid waking Python repeatedly.
- Never blocks or crashes Antigravity: always prints ``{}`` and exits 0.
- Never writes the local bearer token to logs or stdout.
- Failures are recorded in a compact local log file for diagnostics.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

FORWARD_TIMEOUT_SECONDS = 0.25
CIRCUIT_FAILURE_THRESHOLD = 2
CIRCUIT_COOLDOWN_SECONDS = 60.0
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024

_SAFE_LOG_LIMIT = 500


def default_advisor_home() -> Path:
    override = os.environ.get("AG_ADVISOR_HOME")
    if override and override.strip():
        return Path(override).expanduser()
    return Path.home() / ".ag-advisor"


def resolve_runtime_path(env: Mapping[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    override = values.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    home = values.get("AG_ADVISOR_HOME")
    if home and home.strip():
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def resolve_log_path(
    runtime_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    values = os.environ if env is None else env
    override = values.get("AG_ADVISOR_HOOK_LOG")
    if override and override.strip():
        return Path(override).expanduser()
    try:
        return runtime_path.parent / "hook_forwarder.log"
    except Exception:
        return default_advisor_home() / "hook_forwarder.log"


def resolve_circuit_path(
    runtime_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    values = os.environ if env is None else env
    override = values.get("AG_ADVISOR_HOOK_CIRCUIT_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    try:
        return runtime_path.parent / "hook_forwarder.circuit.json"
    except Exception:
        return default_advisor_home() / "hook_forwarder.circuit.json"


def is_pid_alive(pid: int) -> bool:
    """Best-effort local PID liveness check; fails open when unavailable."""

    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
            if not handle:
                # ERROR_ACCESS_DENIED (5) means the process exists but is protected.
                return ctypes.get_last_error() == 5
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return int(code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return getattr(exc, "errno", None) != errno.ESRCH


def log_error(log_path: Path, message: str) -> None:
    """Best-effort local error logging; never raises and never leaks secrets."""

    try:
        clean = " ".join(str(message).split())[:_SAFE_LOG_LIMIT]
        stamp = datetime.now(timezone.utc).isoformat()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(f"{stamp} hook_forwarder {clean}\n")
    except Exception:
        pass


def read_runtime_details(runtime_path: Path) -> dict[str, Any]:
    """Return validated runtime fields including optional pid/boot_id."""

    try:
        raw = runtime_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError as exc:
        raise ValueError("runtime file not found") from exc
    except Exception as exc:
        raise ValueError(f"runtime file unreadable: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise ValueError("runtime file root is not an object")
    host = data.get("host", "127.0.0.1")
    if not isinstance(host, str) or host.strip() not in {"127.0.0.1", "localhost"}:
        raise ValueError("runtime host is not local")
    port = data.get("local_port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("runtime local_port is invalid")
    token = data.get("local_token")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("runtime local_token is missing")
    pid_raw = data.get("pid")
    pid: int | None = None
    if pid_raw is not None:
        if isinstance(pid_raw, bool) or not isinstance(pid_raw, int) or pid_raw <= 0:
            raise ValueError("runtime pid is invalid")
        pid = pid_raw
    boot_id_raw = data.get("boot_id")
    boot_id = boot_id_raw.strip() if isinstance(boot_id_raw, str) and boot_id_raw.strip() else None
    return {
        "host": "127.0.0.1",
        "port": port,
        "token": token.strip(),
        "pid": pid,
        "boot_id": boot_id,
    }


def read_runtime(runtime_path: Path) -> tuple[str, int, str]:
    """Return ``(host, local_port, token)`` or raise ValueError."""

    details = read_runtime_details(runtime_path)
    return details["host"], details["port"], details["token"]


def _runtime_key(details: Mapping[str, Any]) -> str:
    boot_id = details.get("boot_id")
    if isinstance(boot_id, str) and boot_id:
        return f"boot:{boot_id}:port:{details.get('port')}"
    pid = details.get("pid")
    if isinstance(pid, int):
        return f"pid:{pid}:port:{details.get('port')}"
    return f"port:{details.get('port')}"


def _read_circuit(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _write_circuit(path: Path, payload: Mapping[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".hook-circuit-", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            raise
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        pass
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except Exception:
                pass


def _clear_circuit(path: Path) -> None:
    try:
        path.unlink()
    except Exception:
        pass


def _circuit_is_open(path: Path, runtime_key: str, now: float) -> bool:
    state = _read_circuit(path)
    if not state or state.get("runtime_key") != runtime_key:
        return False
    try:
        return float(state.get("open_until", 0.0)) > now
    except Exception:
        return False


def _record_circuit_failure(path: Path, runtime_key: str, now: float) -> None:
    state = _read_circuit(path) or {}
    same = state.get("runtime_key") == runtime_key
    try:
        failures = int(state.get("failures", 0)) if same else 0
    except Exception:
        failures = 0
    failures += 1
    open_until = now + CIRCUIT_COOLDOWN_SECONDS if failures >= CIRCUIT_FAILURE_THRESHOLD else 0.0
    _write_circuit(
        path,
        {
            "runtime_key": runtime_key,
            "failures": failures,
            "open_until": open_until,
            "updated_at": now,
        },
    )


def _redact(text: str, token: str | None) -> str:
    if token:
        try:
            return text.replace(token, "[REDACTED]")
        except Exception:
            pass
    return text


def forward_payload(
    raw_payload: bytes,
    *,
    runtime_path: Path | None = None,
    timeout: float = FORWARD_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """POST raw payload JSON bytes to the daemon. Returns (ok, info)."""

    values = os.environ if env is None else env
    rt_path = runtime_path or resolve_runtime_path(values)
    log_path = resolve_log_path(rt_path, env=values)
    circuit_path = resolve_circuit_path(rt_path, env=values)
    token: str | None = None
    try:
        if not raw_payload or not raw_payload.strip():
            raise ValueError("empty hook payload")
        if len(raw_payload) > MAX_PAYLOAD_BYTES:
            raise ValueError("hook payload exceeds 2 MB limit")
        try:
            parsed = json.loads(raw_payload.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"invalid JSON payload: {type(exc).__name__}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("hook payload must be a JSON object")
        details = read_runtime_details(rt_path)
        token = details["token"]
        host = details["host"]
        port = details["port"]
        pid = details.get("pid")
        if isinstance(pid, int) and not is_pid_alive(pid):
            return False, "daemon_not_running"
        runtime_key = _runtime_key(details)
        if _circuit_is_open(circuit_path, runtime_key, time.time()):
            return False, "circuit_open"
        body = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=float(timeout))
            try:
                conn.request(
                    "POST",
                    "/api/hooks/event",
                    body=body,
                    headers={
                        "Host": f"{host}:{port}",
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Connection": "close",
                    },
                )
                response = conn.getresponse()
                _ = response.read(4096)
                status = int(response.status)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as exc:
            reason = _redact(f"{type(exc).__name__}: {exc}", token)
            _record_circuit_failure(circuit_path, runtime_key, time.time())
            log_error(log_path, reason)
            return False, reason
        if 200 <= status < 300:
            _clear_circuit(circuit_path)
            return True, f"status={status}"
        reason = f"http_status={status}"
        _record_circuit_failure(circuit_path, runtime_key, time.time())
        log_error(log_path, reason)
        return False, reason
    except Exception as exc:
        reason = _redact(f"{type(exc).__name__}: {exc}", token)
        log_error(log_path, reason)
        return False, reason


def _write_stdout_empty() -> None:
    try:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    _ = argv
    started = time.monotonic()
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
    except Exception as exc:
        log_path = resolve_log_path(resolve_runtime_path())
        log_error(log_path, f"stdin_read_failed: {type(exc).__name__}")
        _write_stdout_empty()
        return 0
    # Keep the configured 0.25s timeout budget tight even if stdin was slow.
    remaining = max(0.05, FORWARD_TIMEOUT_SECONDS - (time.monotonic() - started))
    try:
        if len(raw) > MAX_PAYLOAD_BYTES:
            log_error(resolve_log_path(resolve_runtime_path()), "payload_too_large")
        else:
            forward_payload(raw, timeout=min(FORWARD_TIMEOUT_SECONDS, remaining))
    except Exception:
        pass
    _write_stdout_empty()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
