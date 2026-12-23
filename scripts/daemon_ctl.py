"""R20 detached daemon lifecycle control entrypoint.

Usage:
  python scripts/daemon_ctl.py start|restart|stop|status [flags]

Detaches the daemon from the calling shell Job via WMI Win32_Process.Create
(hidden window) on Windows so the daemon survives tool-shell exit. Uses a
file lock + pid/create_time validation, refuses to stop/restart while the R13
queue is busy unless --force (exit 12 / ERR_QUEUE_BUSY), supports SQLite online
backup, optional WS smoke, memory sampling and compact single-line JSON output.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import status_snapshot as snap  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_QUEUE_BUSY = 12


class CtlError(RuntimeError):
    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_ERROR, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details or {}


def _home_dir() -> Path:
    raw = os.environ.get("AG_ADVISOR_HOME") or str(Path.home() / ".ag-advisor")
    path = Path(os.path.expanduser(raw))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _config_path(value: str | None) -> Path:
    raw = value or os.environ.get("AG_ADVISOR_CONFIG") or str(_home_dir() / "config.json")
    return Path(os.path.expanduser(raw))


def load_config_brief(config_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    path = _config_path(str(config_path) if config_path else None)
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            raise CtlError("CONFIG_INVALID", f"failed to parse config: {type(exc).__name__}") from exc
    local_port = data.get("local_port") or os.environ.get("AG_ADVISOR_PORT") or snap.DEFAULT_PORT
    db_raw = data.get("db_path") or str(_home_dir() / "advisor.sqlite3")
    db_path = Path(os.path.expanduser(str(db_raw)))
    return {
        "path": str(path),
        "exists": path.is_file(),
        "port": int(local_port),
        "db_path": str(db_path),
        "workspace": str(ROOT),
    }


def _psutil():
    try:
        import psutil  # type: ignore

        return psutil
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


def _pid_alive(pid: int) -> bool:
    return is_same_process(pid, None)


@contextlib.contextmanager
def control_lock(home_dir: Path | None = None, *, stale_after_s: float = 120.0) -> Iterator[Path]:
    base = home_dir or _home_dir()
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / "daemon_ctl.lock"
    fh = open(lock_path, "a+b")
    locked = False
    try:
        try:
            import msvcrt  # type: ignore

            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                # Inspect stale lock metadata; only steal if recorded pid is dead
                # and the file is older than stale_after_s.
                stale = False
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
                    meta = json.loads(raw) if raw else {}
                    old_pid = int(meta.get("pid") or 0)
                    old_ct = meta.get("create_time")
                    stale = age > stale_after_s and not is_same_process(old_pid, old_ct)
                except Exception:
                    stale = False
                if stale:
                    try:
                        fh.seek(0)
                        fh.truncate(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                    except Exception:
                        locked = False
                if not locked:
                    raise CtlError("CTL_LOCKED", "another daemon_ctl operation is in progress")
        except ImportError:  # non-Windows fallback
            fh.seek(0)
            fh.write(b"0")
            fh.flush()
            locked = True
        try:
            fh.seek(0)
            fh.truncate(0)
            meta = {"pid": os.getpid(), "create_time": proc_create_time(os.getpid()), "ts": time.time()}
            fh.write(json.dumps(meta).encode("utf-8"))
            fh.flush()
        except Exception:
            pass
        yield lock_path
    finally:
        try:
            if locked:
                try:
                    import msvcrt  # type: ignore

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
        finally:
            try:
                fh.close()
            except Exception:
                pass


def build_launch_command_line(
    *,
    python_exe: str | os.PathLike[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    config_path: str | os.PathLike[str] | None = None,
    perf_trace: bool = False,
    trace_path: str | None = None,
    health_timeout: float = 30.0,
) -> str:
    python = str(python_exe or sys.executable)
    root = Path(repo_root or ROOT)
    start_script = str(root / "scripts" / "start_advisor.py")
    config = str(_config_path(str(config_path) if config_path else None))
    args = [python, start_script, "--config", config, "--no-ui", "--health-timeout", str(float(health_timeout))]
    if os.name == "nt":
        parts: list[str] = []
        if perf_trace:
            parts.append('set "AG_PERF_TRACE=1"')
            if trace_path:
                parts.append(f'set "AG_PERF_TRACE_PATH={trace_path}"')
        # cmd /d /s /c ""set ... && "python" "script" ...""
        quoted = " ".join(f'"{a}"' if " " in a or "\\" in a or "/" in a else a for a in args)
        inner = " && ".join(parts + [quoted]) if parts else quoted
        return f'cmd.exe /d /s /c "{inner}"'
    prefix = ""
    if perf_trace:
        prefix = "AG_PERF_TRACE=1 "
        if trace_path:
            prefix += f"AG_PERF_TRACE_PATH={shlex.quote(str(trace_path))} "
    return prefix + " ".join(shlex.quote(a) for a in args)


def build_wmi_script(command_line: str, cwd: str | os.PathLike[str]) -> str:
    cmd_escaped = str(command_line).replace("'", "''")
    cwd_escaped = str(cwd).replace("'", "''")
    return (
        "$ErrorActionPreference='Stop';"
        f"$a=@{{CommandLine='{cmd_escaped}';CurrentDirectory='{cwd_escaped}'}};"
        "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments $a;"
        "$r | ConvertTo-Json -Compress"
    )


def launch_detached_windows(command_line: str, cwd: str | os.PathLike[str], timeout: float = 15.0) -> dict[str, Any]:
    script = build_wmi_script(command_line, cwd)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        raise CtlError("WMI_LAUNCH_FAILED", f"WMI launch exception: {type(exc).__name__}: {exc}") from exc
    raw = (res.stdout or "").strip()
    if res.returncode != 0:
        raise CtlError("WMI_LAUNCH_FAILED", f"WMI launch failed rc={res.returncode}: {(res.stderr or raw)[:200]}")
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        raise CtlError("WMI_LAUNCH_FAILED", f"WMI launch returned non-JSON: {raw[:160]}") from exc
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else {}
    return_code = int(parsed.get("ReturnValue", -1)) if isinstance(parsed, dict) else -1
    pid = int(parsed.get("ProcessId", 0) or 0) if isinstance(parsed, dict) else 0
    if return_code != 0 or pid <= 0:
        raise CtlError("WMI_LAUNCH_FAILED", f"WMI Win32_Process.Create failed ReturnValue={return_code}")
    return {"ok": True, "pid": pid, "return_value": return_code, "method": "wmi_win32_process_create"}


def launch_detached(command_line: str, cwd: str | os.PathLike[str], timeout: float = 15.0) -> dict[str, Any]:
    if os.name == "nt":
        return launch_detached_windows(command_line, cwd, timeout=timeout)
    proc = subprocess.Popen(  # pragma: no cover - non-Windows fallback
        command_line,
        shell=True,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return {"ok": True, "pid": proc.pid, "method": "posix_setsid"}


def _status_http(port: int, timeout: float = 1.5) -> dict[str, Any]:
    base = f"http://127.0.0.1:{int(port)}"
    token = snap.fetch_local_token(base, timeout=timeout)
    resp = snap._http_json(base + "/api/status", headers=snap._auth_headers(token), timeout=timeout)
    payload = resp.get("payload") if isinstance(resp.get("payload"), dict) else {}
    return {"ok": bool(resp.get("ok")), "status": payload, "raw": resp}


def queue_is_busy(status_payload: Any) -> bool:
    src = status_payload if isinstance(status_payload, dict) else {}
    if isinstance(src.get("active_turn"), dict) and src["active_turn"]:
        return True
    if src.get("busy") is True:
        return True
    for key in ("queue_depth", "queue_length", "queued_turns", "queue_waiting"):
        val = src.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return True
    qs = src.get("queue_state")
    if isinstance(qs, dict):
        if isinstance(qs.get("active_turn"), dict) and qs["active_turn"]:
            return True
        for key in ("total", "queue_length", "waiting", "pending", "queued"):
            val = qs.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                return True
    return False


def wait_until_ready(
    port: int,
    *,
    timeout: float = 15.0,
    wait_bridge: bool = True,
    poll_interval: float = 0.25,
) -> dict[str, Any]:
    start = time.monotonic()
    deadline = start + max(0.1, float(timeout))
    base = f"http://127.0.0.1:{int(port)}"
    health_ok = False
    bridge: bool | None = None
    bridge_known = False
    pid: int | None = None
    last_error: str | None = None
    while True:
        h = snap._http_json(base + "/healthz", timeout=min(1.0, max(0.2, deadline - time.monotonic())))
        health_ok = bool(h.get("ok"))
        if not health_ok:
            last_error = h.get("error") or "healthz_unreachable"
        if health_ok:
            st = _status_http(int(port), timeout=0.8)
            if st.get("ok"):
                payload = st.get("status") or {}
                daemon_info = payload.get("daemon") if isinstance(payload.get("daemon"), dict) else {}
                pid = daemon_info.get("pid") or payload.get("pid")
                bval = payload.get("bridge_connected")
                bridge_known = bval is not None
                if bridge_known:
                    bridge = bool(bval)
                # Core /api/status does not expose bridge_connected; when unknown,
                # health+status readiness is sufficient instead of spinning until timeout.
            if not wait_bridge or bridge is True or not bridge_known:
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.05, poll_interval))
    elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)
    return {
        "ok": bool(health_ok),
        "healthz": bool(health_ok),
        "bridge_connected": bridge,
        "bridge_known": bridge_known,
        "pid": pid,
        "waited_ms": elapsed_ms,
        "error": None if health_ok else (last_error or "healthz_unreachable"),
    }


def backup_db(db_path: str | os.PathLike[str], backup_dir: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    src_path = Path(os.path.expanduser(str(db_path)))
    if not src_path.is_file():
        return {"ok": False, "skipped": True, "error": "DB_NOT_FOUND", "path": str(src_path)}
    target_dir = Path(os.path.expanduser(str(backup_dir))) if backup_dir else src_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = target_dir / f"{src_path.name}.backup-{stamp}"
    suffix = 1
    while dest.exists():
        dest = target_dir / f"{src_path.name}.backup-{stamp}-{suffix}"
        suffix += 1
    src_conn = sqlite3.connect(str(src_path), timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(dest), timeout=5.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    # Intergrity check
    check_conn = sqlite3.connect(str(dest), timeout=5.0)
    try:
        integrity = check_conn.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(integrity and str(integrity[0]).lower() == "ok")
    finally:
        check_conn.close()
    return {"ok": integrity_ok, "path": str(dest), "bytes": dest.stat().st_size, "integrity": "ok" if integrity_ok else "failed"}


def find_daemon_pids(port: int, status_payload: dict[str, Any] | None = None) -> list[int]:
    pids: list[int] = []
    if isinstance(status_payload, dict):
        daemon_info = status_payload.get("daemon") if isinstance(status_payload.get("daemon"), dict) else {}
        pid = daemon_info.get("pid") or status_payload.get("pid")
        try:
            if pid and int(pid) > 0 and is_same_process(int(pid)):
                pids.append(int(pid))
        except Exception:
            pass
    psutil = _psutil()
    if psutil is not None:
        try:
            for proc in psutil.process_iter(attrs=["pid", "name", "cmdline"]):
                try:
                    info = proc.info
                    cmd = " ".join(str(x) for x in (info.get("cmdline") or []))
                    if "daemon.main" in cmd or "start_advisor.py" in cmd:
                        if str(ROOT) in cmd or "ag-advisor" in cmd.lower():
                            pid = int(info.get("pid") or 0)
                            if pid > 0 and pid not in pids:
                                pids.append(pid)
                except Exception:
                    continue
        except Exception:
            pass
    return pids


def terminate_process_tree(pid: int, *, grace_s: float = 5.0) -> dict[str, Any]:
    if not is_same_process(int(pid)):
        return {"ok": True, "already_exited": True, "pid": int(pid)}
    psutil = _psutil()
    pids: list[int] = []
    if psutil is not None:
        try:
            parent = psutil.Process(int(pid))
            children = parent.children(recursive=True)
            pids = [c.pid for c in children] + [parent.pid]
            for child in reversed(children):
                try:
                    child.terminate()
                except Exception:
                    pass
            try:
                parent.terminate()
            except Exception:
                pass
            gone, alive = psutil.wait_procs(children + [parent], timeout=max(0.1, grace_s))
            for proc in alive:
                try:
                    proc.kill()
                except Exception:
                    pass
            return {"ok": True, "pid": int(pid), "terminated": len(gone) + len(alive)}
        except Exception as exc:
            return {"ok": False, "pid": int(pid), "error": f"{type(exc).__name__}: {exc}"}
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True, timeout=10, check=False)
        else:
            os.kill(int(pid), 15)
        return {"ok": True, "pid": int(pid), "terminated": 1}
    except Exception as exc:
        return {"ok": False, "pid": int(pid), "error": type(exc).__name__}


def verify_r19_ws(port: int, *, timeout: float = 5.0) -> dict[str, Any]:
    try:
        import asyncio
        import websockets  # type: ignore
    except Exception:
        return {"ok": True, "skipped": True, "reason": "websockets_not_installed"}
    base = f"http://127.0.0.1:{int(port)}"
    token = snap.fetch_local_token(base, timeout=min(timeout, 2.0))
    if not token:
        return {"ok": False, "error": "LOCAL_TOKEN_UNAVAILABLE"}

    async def _run() -> dict[str, Any]:
        url = f"ws://127.0.0.1:{int(port)}/ws?role=ag_overlay"
        started = time.monotonic()
        try:
            async with websockets.connect(url, origin=base, max_size=4 * 1024 * 1024, open_timeout=timeout) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "auth",
                            "token": token,
                            "protocol_version": 1,
                            "last_boot_id": None,
                            "last_seq": 0,
                            "session_binding": True,
                        }
                    )
                )
                while time.monotonic() - started < timeout:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(0.2, timeout - (time.monotonic() - started)))
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "overlay_init":
                        return {"ok": True, "ms": round((time.monotonic() - started) * 1000.0, 1), "msg_type": mtype}
                    if mtype == "auth_error":
                        return {"ok": False, "error": str(msg.get("error") or "AUTH_ERROR")}
                return {"ok": False, "error": "WS_AUTH_TIMEOUT"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:160]}

    return asyncio.run(_run())


def sample_daemon_memory(pid: int | None, duration_s: float = 5.0, interval_s: float = 1.0) -> dict[str, Any]:
    psutil = _psutil()
    if psutil is None or not pid:
        return {"ok": False, "skipped": True, "reason": "psutil_or_pid_unavailable"}
    try:
        proc = psutil.Process(int(pid))
        samples: list[float] = []
        deadline = time.monotonic() + max(0.1, float(duration_s))
        while True:
            try:
                samples.append(round(float(proc.memory_info().rss) / (1024 * 1024), 1))
            except Exception:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, min(float(interval_s), deadline - time.monotonic())))
        if not samples:
            return {"ok": False, "error": "PID_EXITED"}
        return {
            "ok": True,
            "pid": int(pid),
            "samples": len(samples),
            "min_rss_mb": min(samples),
            "max_rss_mb": max(samples),
            "avg_rss_mb": round(sum(samples) / len(samples), 1),
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:120]}


def _assess_queue_before_mutation(port: int, *, force: bool) -> dict[str, Any]:
    st = _status_http(int(port), timeout=1.0)
    if not st.get("ok"):
        return {"ok": True, "busy": False, "status_reachable": False}
    payload = st.get("status") or {}
    busy = queue_is_busy(payload)
    if busy and not force:
        raise CtlError(
            "ERR_QUEUE_BUSY",
            "queue is not idle; pass --force to override",
            exit_code=EXIT_QUEUE_BUSY,
            details={"active_turn": bool(payload.get("active_turn")), "queue_depth": payload.get("queue_depth")},
        )
    return {"ok": True, "busy": busy, "status_reachable": True}


def start_daemon(
    *,
    config_path: str | None = None,
    port: int | None = None,
    perf_trace: bool = False,
    trace_path: str | None = None,
    backup: bool = False,
    verify_ws: bool = False,
    sample_mem_s: float = 0.0,
    timeout: float = 15.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    cfg = load_config_brief(config_path)
    resolved_port = int(port or cfg["port"])
    if _http_health(resolved_port):
        return {"ok": True, "action": "start", "already_running": True, "pid": (find_daemon_pids(resolved_port) or [None])[0]}
    backup_result = backup_db(cfg["db_path"]) if backup else None
    cmd = build_launch_command_line(
        config_path=cfg["path"],
        perf_trace=perf_trace,
        trace_path=trace_path,
        health_timeout=max(5.0, float(timeout)),
    )
    if dry_run:
        return {
            "ok": True,
            "action": "start",
            "dry_run": True,
            "command_line": cmd,
            "port": resolved_port,
            "backup": backup_result,
        }
    launch = launch_detached(cmd, ROOT, timeout=min(15.0, max(2.0, float(timeout))))
    ready = wait_until_ready(resolved_port, timeout=timeout, wait_bridge=True)
    result: dict[str, Any] = {
        "ok": bool(ready.get("ok")),
        "action": "start",
        "launch": launch,
        "ready": ready,
        "port": resolved_port,
        "backup": backup_result,
    }
    pid = ready.get("pid") or launch.get("pid")
    if sample_mem_s and sample_mem_s > 0:
        result["memory"] = sample_daemon_memory(pid, duration_s=float(sample_mem_s))
    if verify_ws:
        result["ws_smoke"] = verify_r19_ws(resolved_port, timeout=min(5.0, max(1.0, float(timeout))))
    return result


def _http_health(port: int) -> bool:
    resp = snap._http_json(f"http://127.0.0.1:{int(port)}/healthz", timeout=0.8)
    return bool(resp.get("ok"))


def stop_daemon(
    *,
    config_path: str | None = None,
    port: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    grace_s: float = 5.0,
) -> dict[str, Any]:
    cfg = load_config_brief(config_path)
    resolved_port = int(port or cfg["port"])
    _assess_queue_before_mutation(resolved_port, force=force)
    status_payload: dict[str, Any] = {}
    if _http_health(resolved_port):
        st = _status_http(resolved_port, timeout=1.0)
        status_payload = st.get("status") or {}
    pids = find_daemon_pids(resolved_port, status_payload)
    if not pids:
        return {"ok": True, "action": "stop", "already_stopped": True}
    if dry_run:
        return {"ok": True, "action": "stop", "dry_run": True, "pids": pids}
    results = [terminate_process_tree(pid, grace_s=grace_s) for pid in pids]
    deadline = time.monotonic() + max(1.0, grace_s + 2.0)
    while time.monotonic() < deadline and _http_health(resolved_port):
        time.sleep(0.2)
    return {
        "ok": all(r.get("ok", False) for r in results) and not _http_health(resolved_port),
        "action": "stop",
        "pids": pids,
        "results": results,
        "healthz_after": _http_health(resolved_port),
    }


def restart_daemon(
    *,
    config_path: str | None = None,
    port: int | None = None,
    perf_trace: bool = False,
    trace_path: str | None = None,
    backup: bool = False,
    verify_ws: bool = False,
    sample_mem_s: float = 0.0,
    force: bool = False,
    timeout: float = 15.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    cfg = load_config_brief(config_path)
    resolved_port = int(port or cfg["port"])
    _assess_queue_before_mutation(resolved_port, force=force)
    backup_result = backup_db(cfg["db_path"]) if backup else None
    stop_res = stop_daemon(config_path=config_path, port=resolved_port, force=force, dry_run=dry_run, grace_s=5.0)
    if dry_run:
        start_preview = start_daemon(
            config_path=config_path,
            port=resolved_port,
            perf_trace=perf_trace,
            trace_path=trace_path,
            backup=False,
            dry_run=True,
            timeout=timeout,
        )
        return {"ok": True, "action": "restart", "dry_run": True, "backup": backup_result, "stop": stop_res, "start": start_preview}
    if not stop_res.get("ok"):
        return {"ok": False, "action": "restart", "backup": backup_result, "stop": stop_res, "error": "STOP_FAILED"}
    start_res = start_daemon(
        config_path=config_path,
        port=resolved_port,
        perf_trace=perf_trace,
        trace_path=trace_path,
        backup=False,
        verify_ws=verify_ws,
        sample_mem_s=sample_mem_s,
        timeout=timeout,
        dry_run=False,
    )
    return {"ok": bool(start_res.get("ok")), "action": "restart", "backup": backup_result, "stop": stop_res, "start": start_res}


def _emit(result: dict[str, Any], exit_code: int = EXIT_OK) -> int:
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return int(exit_code)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="R20 detached daemon lifecycle controller")
    parser.add_argument("command", choices=["start", "restart", "stop", "status"])
    parser.add_argument("--config", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--perf-trace", action="store_true")
    parser.add_argument("--trace-path", default=None)
    parser.add_argument("--backup-db", action="store_true")
    parser.add_argument("--verify-r19-ws", action="store_true")
    parser.add_argument("--sample-mem-s", type=float, default=0.0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--grace-s", type=float, default=5.0)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            snap_obj = snap.collect_status_snapshot(config_path=args.config, port=args.port)
            return _emit(snap_obj, EXIT_OK)
        with control_lock():
            if args.command == "start":
                res = start_daemon(
                    config_path=args.config,
                    port=args.port,
                    perf_trace=args.perf_trace,
                    trace_path=args.trace_path,
                    backup=args.backup_db,
                    verify_ws=args.verify_r19_ws,
                    sample_mem_s=args.sample_mem_s,
                    timeout=args.timeout,
                    dry_run=args.dry_run,
                )
            elif args.command == "stop":
                res = stop_daemon(
                    config_path=args.config,
                    port=args.port,
                    force=args.force,
                    dry_run=args.dry_run,
                    grace_s=args.grace_s,
                )
            else:
                res = restart_daemon(
                    config_path=args.config,
                    port=args.port,
                    perf_trace=args.perf_trace,
                    trace_path=args.trace_path,
                    backup=args.backup_db,
                    verify_ws=args.verify_r19_ws,
                    sample_mem_s=args.sample_mem_s,
                    force=args.force,
                    timeout=args.timeout,
                    dry_run=args.dry_run,
                )
            return _emit(res, EXIT_OK if res.get("ok") else EXIT_ERROR)
    except CtlError as exc:
        return _emit({"ok": False, "error": exc.code, "message": exc.message, "details": exc.details}, exc.exit_code)
    except Exception as exc:
        return _emit({"ok": False, "error": type(exc).__name__, "message": str(exc)[:300]}, EXIT_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
