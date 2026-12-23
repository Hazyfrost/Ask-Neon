#!/usr/bin/env python3
"""Resident guardian that keeps Gemini Advisor running alongside Antigravity.

Modes:
  --guardian   Hidden resident loop: ensures the daemon is online and the
               legacy PySide6 floating orb is running whenever Antigravity is
               running (and the embedded overlay is not connected).
  --hook       Fast Antigravity SessionStart hook entry.  Spawns a detached
               guardian if needed and prints ``{}`` for the hook contract.
  --status     Print a compact JSON snapshot (never includes tokens/PINs).
  --once       Run one reconciliation pass and exit.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.json"
DEFAULT_LOCAL_PORT = 28799
DEFAULT_INTERVAL_SECONDS = 4.0
DAEMON_SPAWN_COOLDOWN_S = 15.0
ORB_SPAWN_COOLDOWN_S = 5.0
LOCK_NAME = "advisor_autostart.lock"
STATE_NAME = "advisor_autostart_state.json"
LOG_MAX_BYTES = 1_000_000

Logger = Callable[[str], None]


def resolve_runtime_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    if explicit and str(explicit).strip():
        return Path(explicit).expanduser()
    override = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    home = os.environ.get("AG_ADVISOR_HOME")
    if home and home.strip():
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def _state_dir(runtime_path: Path) -> Path:
    return runtime_path.expanduser().parent


def _log_path(runtime_path: Path) -> Path:
    override = os.environ.get("AG_ADVISOR_AUTOSTART_LOG")
    if override and override.strip():
        return Path(override).expanduser()
    local = os.environ.get("LOCALAPPDATA")
    if local and local.strip():
        return Path(local) / "AgAdvisor" / "logs" / "autostart.log"
    return _state_dir(runtime_path) / "logs" / "autostart.log"


def _orb_log_path(runtime_path: Path) -> Path:
    return _log_path(runtime_path).parent / "orb.log"


def _rotate_log_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            os.replace(path, backup)
    except OSError:
        pass


def make_logger(path: Path) -> Logger:
    def _log(message: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_log_if_needed(path)
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"{stamp} pid={os.getpid()} {message}\n")
        except Exception:
            pass

    return _log


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _psutil() -> Any | None:
    try:
        return importlib.import_module("psutil")
    except Exception:
        return None


def proc_create_time(pid: int) -> float | None:
    psutil = _psutil()
    if psutil is not None:
        try:
            return float(psutil.Process(int(pid)).create_time())
        except Exception:
            return None
    return None


def is_same_process(pid: int | None, create_time: float | None = None) -> bool:
    if not pid or int(pid) <= 0:
        return False
    psutil = _psutil()
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            if not proc.is_running():
                return False
            if create_time is not None and abs(float(proc.create_time()) - float(create_time)) > 1.0:
                return False
            return True
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _hidden_kwargs() -> dict[str, Any]:
    try:
        from daemon.proc_utils import hidden_subprocess_kwargs

        return hidden_subprocess_kwargs()
    except Exception:
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
            if create_no_window:
                kwargs["creationflags"] = create_no_window
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            kwargs["startupinfo"] = startupinfo
        return kwargs


def _python_exe() -> Path:
    """Console Python executable (safe for scripts that print/log)."""
    candidate = Path(sys.executable)
    if os.name == "nt" and candidate.name.lower() == "pythonw.exe":
        console = candidate.with_name("python.exe")
        if console.is_file():
            return console
    return candidate


def _pythonw_exe() -> Path:
    """Windowless Python executable for resident GUI/guardian processes."""
    candidate = Path(sys.executable)
    if os.name == "nt":
        pythonw = candidate.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return candidate


def resolve_local_port(config_path: Path) -> int:
    try:
        data = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
        port = int(data.get("local_port", DEFAULT_LOCAL_PORT))
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return DEFAULT_LOCAL_PORT


def check_daemon_health(port: int, timeout: float = 1.0) -> bool:
    try:
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            conn.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{port}", "Connection": "close"})
            response = conn.getresponse()
            raw = response.read(4096)
            status = int(response.status)
        finally:
            conn.close()
        if status != 200:
            return False
        data = json.loads(raw.decode("utf-8", "replace"))
        return isinstance(data, dict) and data.get("ok") is True
    except Exception:
        return False


def fetch_overlay_connected(runtime_path: Path, timeout: float = 1.0) -> bool | None:
    """Return overlay_connected from the authenticated local /api/status endpoint.

    Never logs or returns the local token.
    """
    try:
        runtime = json.loads(Path(runtime_path).expanduser().read_text(encoding="utf-8"))
        port = int(runtime.get("local_port") or DEFAULT_LOCAL_PORT)
        token = str(runtime.get("local_token") or "")
        if not token:
            return None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={
                "Accept": "application/json",
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
            },
            method="GET",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(131072).decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("ok") is True:
            return bool(data.get("overlay_connected"))
        return None
    except Exception:
        return None


def is_antigravity_running() -> bool:
    psutil = _psutil()
    if psutil is not None:
        try:
            for proc in psutil.process_iter(["name"]):
                name = str((proc.info or {}).get("name") or "").lower()
                if name in {"antigravity.exe", "antigravity"}:
                    return True
            return False
        except Exception:
            pass
    try:
        from scripts import patch_ag_workbench as patcher

        return bool(patcher.is_antigravity_running(patcher.resolve_ag_root()))
    except Exception:
        return False


def is_orb_cmdline(cmdline: list[str] | tuple[str, ...] | None) -> bool:
    args = [str(item) for item in (cmdline or []) if item is not None]
    if not args:
        return False
    if "ui.app" in args:
        return True
    joined = " ".join(args).replace("/", "\\")
    return "ui\\app.py" in joined and ("python" in Path(args[0]).name.lower())


def find_orb_processes() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    psutil = _psutil()
    if psutil is not None:
        try:
            for proc in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
                try:
                    info = proc.info or {}
                    name = str(info.get("name") or "").lower()
                    if not name.startswith("python"):
                        continue
                    if is_orb_cmdline(info.get("cmdline")):
                        found.append(
                            {
                                "pid": int(info.get("pid") or 0),
                                "create_time": info.get("create_time"),
                            }
                        )
                except Exception:
                    continue
            return found
        except Exception:
            pass
    return found


def read_state(state_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(state_path: Path, state: dict[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state["updated_at"] = _now_iso()
        tmp = state_path.with_suffix(state_path.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    except Exception:
        pass


def state_path_for(runtime_path: Path) -> Path:
    return _state_dir(runtime_path) / STATE_NAME


def lock_path_for(runtime_path: Path) -> Path:
    return _state_dir(runtime_path) / LOCK_NAME


class InstanceLock:
    """Single-instance OS byte-range lock; released automatically on exit."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fh: Any | None = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\n")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except Exception:
                fh.close()
                return False
            self._fh = fh
            return True
        except Exception:
            return False

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                with contextlib.suppress(Exception):
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(Exception):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(Exception):
                fh.close()


def guardian_alive(runtime_path: Path) -> dict[str, Any] | None:
    state = read_state(state_path_for(runtime_path))
    pid = state.get("guardian_pid")
    create_time = state.get("guardian_create_time")
    if not pid or not is_same_process(int(pid), create_time):
        return None
    psutil = _psutil()
    if psutil is not None:
        try:
            cmdline = psutil.Process(int(pid)).cmdline()
            joined = " ".join(str(x) for x in (cmdline or []))
            if "advisor_autostart.py" not in joined or "--guardian" not in joined:
                return None
        except Exception:
            return None
    return state


def spawn_daemon_launcher(config_path: Path, runtime_path: Path) -> int:
    config = Path(config_path).expanduser().resolve()
    if not config.is_file():
        raise FileNotFoundError(f"config not found: {config}")
    script = ROOT / "scripts" / "start_advisor.py"
    cmd = [
        str(_python_exe()),
        str(script),
        "--config",
        str(config),
        "--no-ui",
        "--health-timeout",
        "15.0",
    ]
    env = dict(os.environ)
    env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime_path)
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **_hidden_kwargs(),
    )
    return int(proc.pid)


def spawn_orb(runtime_path: Path, log_path: Path) -> int:
    runtime = Path(runtime_path).expanduser()
    if not runtime.is_file():
        raise FileNotFoundError(f"runtime not found: {runtime}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log_if_needed(log_path)
    cmd = [str(_pythonw_exe()), "-m", "ui.app", "--runtime", str(runtime)]
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["AG_ADVISOR_RUNTIME_PATH"] = str(runtime)
    with open(log_path, "ab") as log_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            close_fds=True,
            **_hidden_kwargs(),
        )
    return int(proc.pid)


def terminate_process(pid: int, *, timeout: float = 3.0) -> bool:
    psutil = _psutil()
    if psutil is not None:
        try:
            proc = psutil.Process(int(pid))
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except Exception:
                proc.kill()
            return True
        except Exception:
            return False
    return False


def build_guardian_command(
    *,
    config_path: Path,
    runtime_path: Path,
    interval: float,
    python_exe: str | os.PathLike[str] | None = None,
) -> list[str]:
    python = str(python_exe or _pythonw_exe())
    cmd = [
        python,
        str(Path(__file__).resolve()),
        "--guardian",
        "--config",
        str(Path(config_path).expanduser().resolve()),
        "--runtime",
        str(Path(runtime_path).expanduser()),
        "--interval",
        str(float(interval)),
    ]
    return cmd


def spawn_guardian_detached(config_path: Path, runtime_path: Path, interval: float) -> int:
    cmd = build_guardian_command(
        config_path=config_path,
        runtime_path=runtime_path,
        interval=interval,
    )
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    creationflags = 0
    if os.name == "nt":
        creationflags = int(getattr(subprocess, "DETACHED_PROCESS", 0) or 0) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) or 0
        )
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
    return int(proc.pid)


def reconcile_once(
    *,
    config_path: Path,
    runtime_path: Path,
    log: Logger,
    attempts: dict[str, float],
    now: float | None = None,
) -> dict[str, Any]:
    """One idempotent pass: daemon -> overlay check -> legacy orb."""
    now = time.monotonic() if now is None else float(now)
    port = resolve_local_port(config_path)
    state_path = state_path_for(runtime_path)
    state = read_state(state_path)
    result: dict[str, Any] = {
        "port": port,
        "daemon_online": False,
        "daemon_spawned": False,
        "overlay_connected": None,
        "antigravity_running": False,
        "orb_running": False,
        "orb_spawned": False,
        "orb_stopped_for_overlay": False,
    }

    online = check_daemon_health(port)
    result["daemon_online"] = online
    if not online:
        if now - float(attempts.get("daemon", 0.0)) >= DAEMON_SPAWN_COOLDOWN_S:
            try:
                pid = spawn_daemon_launcher(config_path, runtime_path)
                attempts["daemon"] = now
                result["daemon_spawned"] = True
                log(f"daemon offline on port {port}; launched start_advisor pid={pid}")
            except Exception as exc:
                attempts["daemon"] = now
                log(f"daemon launch failed: {type(exc).__name__}: {exc}")
        return result

    overlay = fetch_overlay_connected(runtime_path)
    result["overlay_connected"] = overlay
    tracked_pid = state.get("orb_pid")
    tracked_ct = state.get("orb_create_time")
    if overlay is True:
        if tracked_pid and is_same_process(int(tracked_pid), tracked_ct):
            if terminate_process(int(tracked_pid)):
                log(f"embedded overlay connected; stopped legacy orb pid={tracked_pid}")
                result["orb_stopped_for_overlay"] = True
        if tracked_pid is not None:
            state.pop("orb_pid", None)
            state.pop("orb_create_time", None)
            write_state(state_path, state)
        return result

    ag_running = is_antigravity_running()
    result["antigravity_running"] = ag_running
    existing = find_orb_processes()
    if existing:
        result["orb_running"] = True
        # Refresh tracked pid if our tracked one disappeared but an orb exists.
        if tracked_pid and not is_same_process(int(tracked_pid), tracked_ct):
            state.pop("orb_pid", None)
            state.pop("orb_create_time", None)
            write_state(state_path, state)
        return result

    if not ag_running:
        return result

    if now - float(attempts.get("orb", 0.0)) < ORB_SPAWN_COOLDOWN_S:
        return result
    try:
        pid = spawn_orb(runtime_path, _orb_log_path(runtime_path))
        attempts["orb"] = now
        state["orb_pid"] = pid
        state["orb_create_time"] = proc_create_time(pid)
        write_state(state_path, state)
        result["orb_running"] = True
        result["orb_spawned"] = True
        log(f"Antigravity running and overlay inactive; started legacy orb pid={pid}")
    except Exception as exc:
        attempts["orb"] = now
        log(f"orb launch failed: {type(exc).__name__}: {exc}")
    return result


def run_guardian(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    runtime_path = resolve_runtime_path(args.runtime)
    log = make_logger(_log_path(runtime_path))
    lock = InstanceLock(lock_path_for(runtime_path))
    if not lock.acquire():
        log("guardian already running; exiting duplicate instance")
        return 0

    stop_event = {"stop": False}

    def _stop(_signum: int, _frame: Any) -> None:
        stop_event["stop"] = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(Exception):
                signal.signal(sig, _stop)

    state_path = state_path_for(runtime_path)
    state = read_state(state_path)
    state["guardian_pid"] = os.getpid()
    state["guardian_create_time"] = proc_create_time(os.getpid())
    state["started_at"] = _now_iso()
    write_state(state_path, state)
    log(
        f"guardian started config={config_path} runtime={runtime_path} "
        f"interval={float(args.interval):.1f}s"
    )
    attempts: dict[str, float] = {}
    try:
        while not stop_event["stop"]:
            try:
                reconcile_once(
                    config_path=config_path,
                    runtime_path=runtime_path,
                    log=log,
                    attempts=attempts,
                )
            except Exception as exc:
                log(f"reconcile error: {type(exc).__name__}: {exc}")
            deadline = time.monotonic() + max(1.0, float(args.interval))
            while not stop_event["stop"] and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
    finally:
        state = read_state(state_path)
        if state.get("guardian_pid") == os.getpid():
            state.pop("guardian_pid", None)
            state.pop("guardian_create_time", None)
            write_state(state_path, state)
        lock.release()
        log("guardian stopped")
    return 0


def run_hook(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    runtime_path = resolve_runtime_path(args.runtime)
    try:
        if guardian_alive(runtime_path) is None:
            spawn_guardian_detached(config_path, runtime_path, float(args.interval))
    except Exception:
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


def build_status(config_path: Path, runtime_path: Path) -> dict[str, Any]:
    port = resolve_local_port(config_path)
    online = check_daemon_health(port, timeout=0.6)
    guardian_state = guardian_alive(runtime_path)
    orbs = find_orb_processes()
    overlay = fetch_overlay_connected(runtime_path, timeout=0.6) if online else None
    return {
        "ok": True,
        "config_path": str(config_path),
        "runtime_path": str(runtime_path),
        "runtime_exists": runtime_path.is_file(),
        "daemon_port": port,
        "daemon_online": online,
        "guardian_running": guardian_state is not None,
        "guardian_pid": int(guardian_state.get("guardian_pid")) if guardian_state else None,
        "antigravity_running": is_antigravity_running(),
        "overlay_connected": overlay,
        "orb_running": bool(orbs),
        "orb_pids": [int(item["pid"]) for item in orbs],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="advisor_autostart",
        description="Keep the Gemini Advisor daemon and floating orb alive with Antigravity.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--guardian", action="store_true", help="Run the hidden resident guardian loop")
    group.add_argument("--hook", action="store_true", help="Antigravity SessionStart hook entry (prints {})")
    group.add_argument("--status", action="store_true", help="Print compact JSON status and exit")
    group.add_argument("--once", action="store_true", help="Run one reconciliation pass and exit")
    parser.add_argument(
        "--config",
        default=os.environ.get("AG_ADVISOR_CONFIG", str(DEFAULT_CONFIG_PATH)),
        help="Path to Advisor config.json",
    )
    parser.add_argument("--runtime", default=None, help="Optional runtime.json override")
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Guardian polling interval in seconds (default: 4)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config).expanduser()
    runtime_path = resolve_runtime_path(args.runtime)
    if args.status:
        print(json.dumps(build_status(config_path, runtime_path), ensure_ascii=False))
        return 0
    if args.hook:
        return run_hook(args)
    if args.once:
        log = make_logger(_log_path(runtime_path))
        result = reconcile_once(
            config_path=config_path,
            runtime_path=runtime_path,
            log=log,
            attempts={},
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    return run_guardian(args)


if __name__ == "__main__":
    raise SystemExit(main())
