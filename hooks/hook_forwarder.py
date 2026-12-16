#!/usr/bin/env python3
"""Lightweight Antigravity hook event forwarder.

Reads one JSON hook payload from stdin and forwards it to the local daemon at
``POST http://127.0.0.1:<local_port>/api/hooks/event`` using the bearer token
from ``runtime.json``.

Design constraints:
- Uses Python standard library only and a hard 1.5 second network timeout.
- Never blocks or crashes Antigravity: always prints ``{}`` and exits 0.
- Never writes the local bearer token to logs or stdout.
- Failures are recorded in a compact local log file for diagnostics.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

FORWARD_TIMEOUT_SECONDS = 1.5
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


def read_runtime(runtime_path: Path) -> tuple[str, int, str]:
    """Return ``(host, local_port, token)`` or raise ValueError."""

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
    return "127.0.0.1", port, token.strip()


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
        host, port, token = read_runtime(rt_path)
        body = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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
        if 200 <= status < 300:
            return True, f"status={status}"
        reason = f"http_status={status}"
        log_error(log_path, reason)
        return False, reason
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        # Never include token material in diagnostics.
        try:
            token_candidate = None
            if runtime_path is not None:
                token_candidate = json.loads(runtime_path.read_text(encoding="utf-8")).get("local_token")
            elif rt_path.exists():
                token_candidate = json.loads(rt_path.read_text(encoding="utf-8")).get("local_token")
            if isinstance(token_candidate, str) and token_candidate:
                reason = reason.replace(token_candidate, "[REDACTED]")
        except Exception:
            pass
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
    # Keep the configured 1.5s timeout budget tight even if stdin was slow.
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
