#!/usr/bin/env python3
"""Windows-friendly one-click launcher for Antigravity Advisor (SPEC v3.1).

Lifecycle:
1. Resolve ``config.json`` / ``runtime.json`` and probe ``GET /healthz`` to avoid
   launching a duplicate daemon (single-instance guard on top of daemon.lock).
2. Start ``python -m daemon.main --config <path>`` when no healthy daemon is
   running, then poll ``GET /healthz`` until it is ready (no auth required, but
   the daemon still enforces exact ``Host: 127.0.0.1:<port>`` validation).
3. Start the mini orb UI (``python -m ui.app --runtime <runtime.json>``) unless
   ``--no-ui`` / ``--headless`` is supplied.
4. On UI close, Ctrl+C / Ctrl+Break / SIGTERM, error, or optional ``--exit-after``
   timeout: best-effort ``POST /api/tunnel/stop`` for daemon processes we own,
   gracefully stop the daemon (Ctrl+Break/SIGTERM -> graceful shutdown), and
   terminate process trees as a fallback so no stale Python/UI/tunnel process is
   left behind.
"""

from __future__ import annotations

import argparse
import collections
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

PROTOCOL_VERSION = 1
DEFAULT_HEALTH_TIMEOUT = 20.0
DEFAULT_CONFIG_PATH = Path.home() / ".ag-advisor" / "config.json"


class LauncherError(RuntimeError):
    """Explicit launcher failure; surfaced to stderr with a non-zero exit code."""


def resolve_runtime_path() -> Path:
    override = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    home = os.environ.get("AG_ADVISOR_HOME")
    if home and home.strip():
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def check_health(
    port: int,
    *,
    timeout: float = 1.0,
    host: str = "127.0.0.1",
) -> dict[str, Any] | None:
    """Probe the unauthenticated local /healthz endpoint and validate its shape."""
    try:
        port_int = int(port)
        if not (1 <= port_int <= 65535):
            return None
        conn = http.client.HTTPConnection(host, port_int, timeout=timeout)
        try:
            headers = {"Host": f"{host}:{port_int}", "Connection": "close"}
            conn.request("GET", "/healthz", headers=headers)
            response = conn.getresponse()
            raw = response.read(2048)
            status = int(response.status)
        finally:
            conn.close()
    except Exception:
        return None
    if status != 200:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("ok") is not True:
        return None
    if data.get("protocol_version") != PROTOCOL_VERSION:
        return None
    return data


def read_runtime(runtime_path: str | os.PathLike[str]) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(runtime_path).expanduser().read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def send_tunnel_stop(
    local_port: int,
    runtime_path: str | os.PathLike[str],
    *,
    timeout: float = 2.0,
) -> bool:
    """Best-effort authenticated POST /api/tunnel/stop used during launcher exit."""
    runtime = read_runtime(runtime_path)
    if runtime is None:
        return False
    token = runtime.get("local_token")
    if not isinstance(token, str) or not token.strip():
        return False
    port = runtime.get("local_port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        port = int(local_port)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            headers = {
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token.strip()}",
                "Content-Type": "application/json",
                "Connection": "close",
            }
            conn.request("POST", "/api/tunnel/stop", body=b"{}", headers=headers)
            response = conn.getresponse()
            response.read(4096)
            return 200 <= int(response.status) < 300
        finally:
            conn.close()
    except Exception:
        return False


def is_pid_alive(pid: int) -> bool:
    """Cross-platform best-effort liveness check that never signals the process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return int(code.value) == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    existing = env.get("PYTHONPATH", "")
    root = str(PROJECT_ROOT)
    parts = [part for part in existing.split(os.pathsep) if part]
    if root not in parts:
        parts.insert(0, root)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _drain_stream(proc: subprocess.Popen[str], tail: "collections.deque[str]") -> None:
    stream = getattr(proc, "stdout", None)
    if stream is None:
        return
    try:
        for line in iter(stream.readline, ""):
            if not line:
                break
            text = line.rstrip("\r\n")
            if text:
                tail.append(text[:500])
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _spawn_daemon(
    config_path: Path,
) -> tuple[subprocess.Popen[str], "collections.deque[str]", threading.Thread]:
    cmd = [
        sys.executable,
        "-m",
        "daemon.main",
        "--config",
        str(config_path),
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
    except Exception as exc:
        raise LauncherError(f"failed to spawn daemon: {exc}") from exc
    tail: "collections.deque[str]" = collections.deque(maxlen=40)
    drain = threading.Thread(
        target=_drain_stream,
        args=(proc, tail),
        name="advisor-launcher-daemon-log",
        daemon=True,
    )
    drain.start()
    return proc, tail, drain


def _spawn_ui(
    runtime_path: Path,
) -> tuple[subprocess.Popen[str], "collections.deque[str]", threading.Thread]:
    cmd = [
        sys.executable,
        "-m",
        "ui.app",
        "--runtime",
        str(runtime_path),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except Exception as exc:
        raise LauncherError(f"failed to spawn UI: {exc}") from exc
    tail: "collections.deque[str]" = collections.deque(maxlen=40)
    drain = threading.Thread(
        target=_drain_stream,
        args=(proc, tail),
        name="advisor-launcher-ui-log",
        daemon=True,
    )
    drain.start()
    return proc, tail, drain


def _taskkill_tree(pid: int) -> None:
    if os.name != "nt" or pid <= 0:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8.0,
            check=False,
        )
    except Exception:
        pass


def stop_process(
    proc: subprocess.Popen[str] | None,
    *,
    graceful_ms: int = 0,
    daemon_child: bool = False,
    new_process_group: bool = False,
) -> None:
    """Stop a child and its process tree; daemon children get a graceful window."""
    if proc is None:
        return
    if proc.poll() is not None:
        return

    if graceful_ms > 0:
        if os.name == "nt":
            if daemon_child and new_process_group:
                try:
                    os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=graceful_ms / 1000.0)
                    return
                except subprocess.TimeoutExpired:
                    pass
                except Exception:
                    pass
        else:
            try:
                proc.terminate()
                proc.wait(timeout=graceful_ms / 1000.0)
                return
            except subprocess.TimeoutExpired:
                pass
            except Exception:
                pass

    if os.name == "nt":
        if proc.poll() is None:
            _taskkill_tree(proc.pid)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=max(0.5, graceful_ms / 1000.0))
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=3.0)
    except Exception:
        pass


def _install_stop_handlers(
    stop_event: threading.Event,
    cleanup_done: threading.Event,
) -> Any:
    """Install Ctrl+C / Ctrl+Break / SIGTERM handlers and Windows console close hook."""
    def _handle_signal(signum: int, frame: Any) -> None:
        stop_event.set()

    if threading.current_thread() is not threading.main_thread():
        return None

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _console_handler(ctrl_type: int) -> bool:
                if ctrl_type in (0, 1, 2, 5, 6):
                    stop_event.set()
                    if ctrl_type in (2, 5, 6):
                        cleanup_done.wait(4.0)
                    return True
                return False

            callback = HANDLER(_console_handler)
            try:
                ctypes.windll.kernel32.SetConsoleCtrlHandler(callback, True)
            except Exception:
                return None
            return callback
        except Exception:
            return None
    return None


def _wait_for_ready(
    *,
    proc: subprocess.Popen[str] | None,
    port: int,
    timeout: float,
    stop_event: threading.Event,
    tail: "collections.deque[str]",
) -> tuple[str, dict[str, Any] | None]:
    """Return ('ready', health) / ('attach', None) / ('stopped', None) or raise."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    while time.monotonic() < deadline:
        if stop_event.is_set():
            return "stopped", None
        health = check_health(port, timeout=0.5)
        if health is not None:
            return "ready", health
        if proc is not None and proc.poll() is not None:
            health = check_health(port, timeout=0.5)
            if health is not None:
                return "attach", health
            detail = " | ".join(list(tail)[-6:])
            raise LauncherError(
                f"daemon exited during startup (rc={proc.returncode})"
                + (f": {detail}" if detail else "")
            )
        stop_event.wait(0.1)
    if stop_event.is_set():
        return "stopped", None
    detail = " | ".join(list(tail)[-6:]) if tail else ""
    raise LauncherError(
        f"daemon /healthz did not become ready on 127.0.0.1:{port} within {timeout:.1f}s"
        + (f" ({detail})" if detail else "")
    )


def run_launcher(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    try:
        from daemon.config import ConfigError, load_config

        try:
            config = load_config(str(config_path))
        except ConfigError as exc:
            print(f"CONFIG_ERROR: {exc}", file=sys.stderr, flush=True)
            return 2
        except Exception as exc:
            print(f"CONFIG_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return 2
    except Exception as exc:
        print(f"CONFIG_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 2

    local_port = int(config.local_port)
    runtime_path = resolve_runtime_path()
    health_timeout = float(args.health_timeout)
    exit_after = args.exit_after
    stop_event = threading.Event()
    cleanup_done = threading.Event()
    signal_callback = _install_stop_handlers(stop_event, cleanup_done)

    daemon_proc: subprocess.Popen[str] | None = None
    daemon_tail: "collections.deque[str]" = collections.deque(maxlen=40)
    daemon_drain: threading.Thread | None = None
    daemon_owned = False
    ui_proc: subprocess.Popen[str] | None = None
    ui_tail: "collections.deque[str]" = collections.deque(maxlen=40)
    ui_drain: threading.Thread | None = None
    exit_code = 0

    try:
        existing = check_health(
            local_port, timeout=min(1.0, max(0.25, health_timeout))
        )
        if existing is not None:
            print(
                f"Advisor daemon already running on 127.0.0.1:{local_port}; "
                "reusing the single instance.",
                flush=True,
            )
            if args.no_ui:
                return 0
        else:
            daemon_proc, daemon_tail, daemon_drain = _spawn_daemon(config_path)
            daemon_owned = True
            print(
                f"Starting advisor daemon for {config_path} ...",
                flush=True,
            )
            outcome, _health = _wait_for_ready(
                proc=daemon_proc,
                port=local_port,
                timeout=health_timeout,
                stop_event=stop_event,
                tail=daemon_tail,
            )
            if outcome == "stopped":
                print("Advisor launcher stopped during daemon startup.", flush=True)
                return 0
            if outcome == "attach":
                print(
                    "Another advisor daemon became ready first; attaching without "
                    "duplicate startup.",
                    flush=True,
                )
                daemon_owned = False
                daemon_proc = None
                if args.no_ui:
                    return 0
            else:
                print(
                    f"Advisor daemon healthy: http://127.0.0.1:{local_port}/healthz",
                    flush=True,
                )

        if not args.no_ui:
            runtime_deadline = time.monotonic() + min(5.0, max(0.5, health_timeout))
            while (
                time.monotonic() < runtime_deadline
                and not stop_event.is_set()
                and read_runtime(runtime_path) is None
            ):
                stop_event.wait(0.05)
            if read_runtime(runtime_path) is None:
                raise LauncherError(
                    f"runtime.json not available at {runtime_path}; cannot start UI"
                )
            if stop_event.is_set():
                return 0
            ui_proc, ui_tail, ui_drain = _spawn_ui(runtime_path)
            print("Advisor mini orb UI started.", flush=True)

        wait_started = time.monotonic()
        while not stop_event.is_set():
            if ui_proc is not None:
                ui_rc = ui_proc.poll()
                if ui_rc is not None:
                    if ui_rc != 0:
                        detail = " | ".join(list(ui_tail)[-6:])
                        print(
                            f"Advisor UI exited with rc={ui_rc}"
                            + (f": {detail}" if detail else ""),
                            file=sys.stderr,
                            flush=True,
                        )
                        exit_code = 1
                    break
            if daemon_proc is not None and daemon_owned and daemon_proc.poll() is not None:
                detail = " | ".join(list(daemon_tail)[-6:])
                print(
                    f"Advisor daemon exited unexpectedly (rc={daemon_proc.returncode})"
                    + (f": {detail}" if detail else ""),
                    file=sys.stderr,
                    flush=True,
                )
                exit_code = 1
                break
            if exit_after is not None and (time.monotonic() - wait_started) >= float(
                exit_after
            ):
                break
            stop_event.wait(0.2)
    except LauncherError as exc:
        print(f"ADVISOR_LAUNCHER_ERROR: {exc}", file=sys.stderr, flush=True)
        exit_code = 1
    except KeyboardInterrupt:
        exit_code = 0
    except Exception as exc:
        print(
            f"ADVISOR_LAUNCHER_FATAL: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        exit_code = 1
    finally:
        try:
            stop_process(ui_proc, graceful_ms=0)
            if daemon_proc is not None and daemon_owned:
                if daemon_proc.poll() is None:
                    send_tunnel_stop(local_port, runtime_path, timeout=2.0)
                    stop_process(
                        daemon_proc,
                        graceful_ms=5000,
                        daemon_child=True,
                        new_process_group=(os.name == "nt"),
                    )
                else:
                    # Daemon already exited; if its port still answers, ensure any
                    # tunnel managed by it is also told to stop.
                    if check_health(local_port, timeout=0.4) is not None:
                        send_tunnel_stop(local_port, runtime_path, timeout=1.0)
        finally:
            cleanup_done.set()
            # Keep ``signal_callback`` referenced until cleanup completes so ctypes
            # never collects the native console-control callback.
            _ = signal_callback
            for drain in (ui_drain, daemon_drain):
                if drain is not None and drain.is_alive():
                    drain.join(timeout=1.0)
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="start_advisor",
        description="Start the single-instance Advisor daemon, probe /healthz, and launch the mini orb UI.",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("AG_ADVISOR_CONFIG", str(DEFAULT_CONFIG_PATH)),
        help="Path to Advisor config.json (default: AG_ADVISOR_CONFIG or ~/.ag-advisor/config.json)",
    )
    parser.add_argument(
        "--no-ui",
        "--headless",
        dest="no_ui",
        action="store_true",
        help="Do not launch the PySide6 mini orb UI (daemon lifecycle only)",
    )
    parser.add_argument(
        "--health-timeout",
        type=float,
        default=DEFAULT_HEALTH_TIMEOUT,
        help="Seconds to wait for GET /healthz after spawning the daemon",
    )
    parser.add_argument(
        "--exit-after",
        type=float,
        default=None,
        help="Optional automation/smoke-test timeout: exit cleanly after N seconds",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_launcher(args)


if __name__ == "__main__":
    raise SystemExit(main())
