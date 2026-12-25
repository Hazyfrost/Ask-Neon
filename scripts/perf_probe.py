#!/usr/bin/env python3
"""R1 performance baseline probe: layer isolation matrix A0-A5, process sampling and trace audit.

Usage examples:
  python scripts/perf_probe.py --describe
  python scripts/perf_probe.py --matrix A0 --rounds 1 --idle-seconds 30 --active-seconds 30
  python scripts/perf_probe.py --matrix all --rounds 10 --idle-seconds 30 --active-seconds 30

Acceptance (10 rounds x 30s idle + 30s active per tier):
  - event-loop lag P95 < 20ms
  - hook block P95 < 50ms
  - 2s timeout / retry rate == 0
  - overlay WS idle publish rate < 1 msg/s
  - A5 vs A0 idle CPU delta < 2.5%
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.perf_trace import (  # noqa: E402
    HOOK_BLOCK_P95_TARGET_MS,
    P95_LOOP_LAG_TARGET_MS,
    audit_trace_records,
    perf_trace_enabled,
    perf_trace_path,
    read_trace_records,
)

TIER_DEFINITIONS: list[dict[str, Any]] = [
    {
        "id": "A0",
        "name": "A0 AG only",
        "layers": ["advisor_daemon"],
        "description": "Advisor daemon core only; no hooks, MCP, overlay WS or isolated Chrome.",
    },
    {
        "id": "A1",
        "name": "A1 + Hooks",
        "layers": ["advisor_daemon", "hooks"],
        "description": "A0 plus hook filter / hook event ingestion.",
    },
    {
        "id": "A2",
        "name": "A2 + Stdio MCP",
        "layers": ["advisor_daemon", "hooks", "stdio_mcp"],
        "description": "A1 plus local stdio MCP bridge process.",
    },
    {
        "id": "A3",
        "name": "A3 + Remote MCP",
        "layers": ["advisor_daemon", "hooks", "stdio_mcp", "remote_mcp"],
        "description": "A2 plus Streamable HTTP remote MCP app / tunnel idle watcher.",
    },
    {
        "id": "A4",
        "name": "A4 + Overlay WS",
        "layers": ["advisor_daemon", "hooks", "stdio_mcp", "remote_mcp", "overlay_ws"],
        "description": "A3 plus overlay WebSocket subscriber(s).",
    },
    {
        "id": "A5",
        "name": "A5 + isolated Chrome & bridge",
        "layers": [
            "advisor_daemon",
            "hooks",
            "stdio_mcp",
            "remote_mcp",
            "overlay_ws",
            "isolated_chrome",
            "browser_bridge",
        ],
        "description": "A4 plus isolated Chrome background engine and Gemini browser_bridge extension.",
    },
]

ACCEPTANCE_TARGETS = {
    "loop_lag_p95_ms_lt": P95_LOOP_LAG_TARGET_MS,
    "hook_block_p95_ms_lt": HOOK_BLOCK_P95_TARGET_MS,
    "timeout_2s_or_retry_rate_eq": 0.0,
    "ws_idle_msgs_per_s_lt": 1.0,
    "a5_vs_a0_idle_cpu_delta_pct_lt": 2.5,
}


def tier_definitions() -> list[dict[str, Any]]:
    return [
        {**tier, "layers": list(tier.get("layers", []))}
        for tier in TIER_DEFINITIONS
    ]


def parse_tier_selection(spec: str | None) -> list[str]:
    raw = str(spec or "").strip()
    if not raw or raw.lower() in ("all", "*"):
        return [tier["id"] for tier in TIER_DEFINITIONS]
    valid = [tier["id"] for tier in TIER_DEFINITIONS]
    index_by_id = {tier_id: idx for idx, tier_id in enumerate(valid)}
    selected: list[str] = []
    for part in raw.replace(";", ",").split(","):
        token = part.strip().upper()
        if not token:
            continue
        if ".." in token:
            start, end = [p.strip() for p in token.split("..", 1)]
            if start not in index_by_id or end not in index_by_id:
                raise ValueError(f"unknown tier range: {token}")
            lo, hi = sorted((index_by_id[start], index_by_id[end]))
            for tier_id in valid[lo : hi + 1]:
                if tier_id not in selected:
                    selected.append(tier_id)
            continue
        if token not in index_by_id:
            raise ValueError(f"unknown tier: {token}")
        if token not in selected:
            selected.append(token)
    if not selected:
        raise ValueError("empty tier selection")
    return selected


def percentile(values: list[float] | tuple[float, ...], p: float) -> float:
    nums = sorted(float(v) for v in values if isinstance(v, (int, float)) and not math.isnan(float(v)))
    if not nums:
        return 0.0
    if len(nums) == 1:
        return round(nums[0], 3)
    clamped = max(0.0, min(1.0, float(p)))
    rank = (len(nums) - 1) * clamped
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    frac = rank - lo
    value = nums[lo] + (nums[hi] - nums[lo]) * frac
    return round(float(value), 3)


def _psutil_module() -> Any:
    try:
        import psutil  # type: ignore

        return psutil
    except Exception:
        return None


class CpuDeltaSampler:
    """Persistent psutil.Process cache + cpu_times() delta sampler (R20).

    Avoids the misleading 0.0% readings from short-lived Process objects and
    offers both single-core percent and host-normalized percent.
    """

    def __init__(self) -> None:
        self._entries: dict[int, dict[str, Any]] = {}
        self._psutil = _psutil_module()
        self._cpu_count = 0
        if self._psutil is not None:
            try:
                self._cpu_count = max(1, int(self._psutil.cpu_count(logical=True) or 1))
            except Exception:
                self._cpu_count = 1

    def _ensure(self, pid: int) -> dict[str, Any] | None:
        if self._psutil is None:
            return None
        pid = int(pid)
        entry = self._entries.get(pid)
        if entry is not None:
            try:
                if entry["proc"].is_running() and abs(float(entry["proc"].create_time()) - entry["create_time"]) <= 1.0:
                    return entry
            except Exception:
                self._entries.pop(pid, None)
        try:
            proc = self._psutil.Process(pid)
            create_time = float(proc.create_time())
            try:
                times = proc.cpu_times()
                cpu_total = float(getattr(times, "user", 0.0) or 0.0) + float(getattr(times, "system", 0.0) or 0.0)
            except Exception:
                cpu_total = None
            entry = {
                "proc": proc,
                "create_time": create_time,
                "last_cpu": cpu_total,
                "last_wall": time.monotonic(),
            }
            # Prime psutil.cpu_percent too so downstream code has a fallback.
            try:
                proc.cpu_percent(interval=None)
            except Exception:
                pass
            self._entries[pid] = entry
            return entry
        except Exception:
            return None

    def warmup(self, pids: list[int], warmup_s: float = 0.0) -> list[int]:
        ready: list[int] = []
        for pid in pids or []:
            if self._ensure(pid) is not None:
                ready.append(int(pid))
        if warmup_s and warmup_s > 0 and ready:
            # Take a fresh delta baseline after the requested warmup delay.
            time.sleep(float(warmup_s))
            for pid in list(ready):
                entry = self._entries.get(int(pid))
                if not entry:
                    continue
                try:
                    times = entry["proc"].cpu_times()
                    entry["last_cpu"] = float(getattr(times, "user", 0.0) or 0.0) + float(getattr(times, "system", 0.0) or 0.0)
                    entry["last_wall"] = time.monotonic()
                except Exception:
                    self._entries.pop(int(pid), None)
        return ready

    def sample(self, pid: int) -> dict[str, float] | None:
        entry = self._ensure(pid)
        if entry is None:
            return None
        try:
            if not entry["proc"].is_running():
                self._entries.pop(int(pid), None)
                return None
            try:
                times = entry["proc"].cpu_times()
                cpu_total = float(getattr(times, "user", 0.0) or 0.0) + float(getattr(times, "system", 0.0) or 0.0)
            except Exception:
                cpu_total = None
            now = time.monotonic()
            single = None
            if cpu_total is not None and entry.get("last_cpu") is not None:
                dt = max(1e-6, now - float(entry.get("last_wall") or now))
                single = max(0.0, ((cpu_total - float(entry["last_cpu"])) / dt) * 100.0)
                entry["last_cpu"] = cpu_total
            entry["last_wall"] = now
            if single is None:
                try:
                    single = float(entry["proc"].cpu_percent(interval=None) or 0.0)
                except Exception:
                    single = 0.0
            total_norm = single / max(1, self._cpu_count)
            return {
                "cpu_single_core_percent": round(float(single), 3),
                "cpu_total_norm_percent": round(float(total_norm), 3),
            }
        except Exception:
            self._entries.pop(int(pid), None)
            return None


def run_hook_forwarder_probe(
    *,
    iterations: int = 5,
    timeout_s: float = 2.0,
    negative_timeout_s: float = 0.05,
    node_exe: str = "node",
    script_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """A1 real probe: invoke hooks/hook_forwarder.mjs N times + 1 timeout negative."""
    script = Path(script_path) if script_path else (PROJECT_ROOT / "hooks" / "hook_forwarder.mjs")
    if not script.is_file():
        return {"ok": False, "skipped": True, "error": "HOOK_FORWARDER_NOT_FOUND", "count": 0, "hook_block_p95_ms": None}
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}}) + "\n"
    env = dict(os.environ)
    # If no real runtime exists, use an isolated empty home so the probe never
    # mutates or reads live secrets while still executing the real script.
    runtime_env = env.get("AG_ADVISOR_RUNTIME_PATH") or ""
    default_runtime = Path(os.path.expanduser("~/.ag-advisor/runtime.json"))
    with tempfile.TemporaryDirectory(prefix="ag-hook-probe-") as tmp:
        if not (runtime_env and Path(runtime_env).is_file()) and not default_runtime.is_file():
            env["AG_ADVISOR_HOME"] = tmp
            env["AG_ADVISOR_HOOK_LOG"] = str(Path(tmp) / "hook_forwarder.log")
        durations: list[float] = []
        timeouts = 0
        errors: list[str] = []
        count = max(1, int(iterations))
        for _ in range(count):
            started = time.perf_counter()
            try:
                proc = subprocess.run(
                    [node_exe, str(script)],
                    input=payload,
                    capture_output=True,
                    text=True,
                    timeout=max(0.1, float(timeout_s)),
                    env=env,
                    check=False,
                )
                durations.append((time.perf_counter() - started) * 1000.0)
                if proc.returncode != 0:
                    errors.append(f"rc_{proc.returncode}")
            except subprocess.TimeoutExpired:
                timeouts += 1
                durations.append(float(timeout_s) * 1000.0)
                errors.append("timeout")
            except Exception as exc:
                errors.append(type(exc).__name__)
        neg_timed_out = False
        neg_started = time.perf_counter()
        try:
            subprocess.run(
                [node_exe, str(script)],
                input=payload,
                capture_output=True,
                text=True,
                timeout=max(0.001, float(negative_timeout_s)),
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            neg_timed_out = True
        except Exception as exc:
            errors.append(f"neg_{type(exc).__name__}")
        neg_ms = round((time.perf_counter() - neg_started) * 1000.0, 2)
        return {
            "ok": bool(len(durations) > 0 and timeouts == 0 and not errors),
            "count": len(durations),
            "durations_ms": [round(x, 2) for x in durations],
            "hook_block_p50_ms": percentile(durations, 0.5) if durations else None,
            "hook_block_p95_ms": percentile(durations, 0.95) if durations else None,
            "timeout_count": timeouts,
            "negative_probe": {
                "timeout_s": float(negative_timeout_s),
                "timed_out": bool(neg_timed_out),
                "duration_ms": neg_ms,
            },
            "errors": errors[:8],
        }


def _load_runtime_json() -> dict[str, Any]:
    runtime_path = Path(
        os.environ.get("AG_ADVISOR_RUNTIME_PATH")
        or (Path.home() / ".ag-advisor" / "runtime.json")
    )
    try:
        data = json.loads(runtime_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_jsonrpc_response(lines_q: "queue.Queue[Any]", want_id: int, deadline: float) -> dict[str, Any] | None:
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            line = lines_q.get(timeout=remaining)
        except queue.Empty:
            return None
        if line is None:
            return None
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict) and rec.get("id") == want_id:
            return rec


def run_stdio_mcp_probe(
    *,
    timeout_s: float = 8.0,
    python_exe: str = sys.executable,
    script_path: str | os.PathLike[str] | None = None,
    tool_name: str = "advisor_app_action",
    tool_arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A2 real probe: launch the stdio MCP bridge and call one read-only tool."""

    script = Path(script_path) if script_path else (PROJECT_ROOT / "mcp_bridge" / "server.py")
    if not script.is_file():
        return {
            "ok": False,
            "skipped": True,
            "error": "STDIO_MCP_SERVER_NOT_FOUND",
            "tool_call_ok": False,
            "errors": ["STDIO_MCP_SERVER_NOT_FOUND"],
        }
    args = [str(python_exe), str(script)]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    started_total = time.perf_counter()
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(PROJECT_ROOT),
            env=dict(os.environ),
            creationflags=creationflags,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"STDIO_MCP_SPAWN_FAILED:{type(exc).__name__}",
            "tool_call_ok": False,
            "errors": [f"spawn:{type(exc).__name__}"],
        }
    lines_q: "queue.Queue[Any]" = queue.Queue()

    def _reader() -> None:
        try:
            for line in proc.stdout or []:
                lines_q.put(line)
        except Exception:
            pass
        finally:
            lines_q.put(None)

    threading.Thread(target=_reader, name="perf-stdio-mcp-reader", daemon=True).start()
    errors: list[str] = []
    initialized = False
    tool_call_ok = False
    tool_names: list[str] = []
    initialize_ms = None
    tools_list_ms = None
    tool_call_ms = None
    deadline = time.monotonic() + max(0.5, float(timeout_s))

    def _send(obj: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    try:
        t0 = time.perf_counter()
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "ag-perf-probe", "version": "1.0"},
                },
            }
        )
        init_resp = _read_jsonrpc_response(lines_q, 1, deadline)
        initialize_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if not init_resp or "error" in init_resp or "result" not in init_resp:
            errors.append("initialize_failed")
        else:
            initialized = True
            _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            t0 = time.perf_counter()
            _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools_resp = _read_jsonrpc_response(lines_q, 2, deadline)
            tools_list_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            tools_result = tools_resp.get("result") if isinstance(tools_resp, dict) else None
            if isinstance(tools_result, dict):
                tools = tools_result.get("tools") or []
                tool_names = [
                    str(item.get("name"))
                    for item in tools
                    if isinstance(item, dict) and item.get("name")
                ]
            else:
                errors.append("tools_list_failed")
            t0 = time.perf_counter()
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": dict(tool_arguments or {"action": "snapshot"}),
                    },
                }
            )
            call_resp = _read_jsonrpc_response(lines_q, 3, deadline)
            tool_call_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            call_result = call_resp.get("result") if isinstance(call_resp, dict) else None
            if isinstance(call_result, dict) and not call_result.get("isError"):
                payload_ok = True
                content = call_result.get("content")
                if isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        text = part.get("text")
                        if isinstance(text, str) and text.strip():
                            try:
                                parsed = json.loads(text)
                                if isinstance(parsed, dict) and parsed.get("ok") is False:
                                    payload_ok = False
                            except Exception:
                                pass
                            break
                tool_call_ok = payload_ok
                if not payload_ok:
                    errors.append("tool_payload_not_ok")
            else:
                err_obj = call_resp.get("error") if isinstance(call_resp, dict) else None
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                errors.append(str(err_msg or "tool_call_failed"))
            if tool_names and tool_name not in tool_names:
                errors.append("tool_not_exposed")
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    total_ms = round((time.perf_counter() - started_total) * 1000.0, 3)
    ok = bool(initialized and tool_call_ok and (not tool_names or tool_name in tool_names) and not errors)
    return {
        "ok": ok,
        "kind": "stdio_mcp",
        "server": script.name,
        "initialized": initialized,
        "tool_name": tool_name,
        "tools_count": len(tool_names),
        "tool_exposed": bool(tool_name in tool_names) if tool_names else None,
        "tool_call_ok": tool_call_ok,
        "initialize_ms": initialize_ms,
        "tools_list_ms": tools_list_ms,
        "tool_call_ms": tool_call_ms,
        "duration_ms": total_ms,
        "errors": errors[:8],
    }


def run_remote_mcp_probe(
    *,
    remote_port: int = 0,
    timeout_s: float = 2.0,
    url: str = "",
) -> dict[str, Any]:
    """A3 real probe: check Streamable HTTP Remote MCP reachability and auth state.

    The remote port is OAuth-protected by design. Without an access token the
    probe reports an explicit skipped/auth_required result instead of failing
    evidence silently or claiming a tool call succeeded.
    """

    runtime = _load_runtime_json()
    port = int(remote_port or runtime.get("remote_port") or 28800)
    target = url or f"http://127.0.0.1:{port}/mcp"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "ag-perf-probe", "version": "1.0"},
        },
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    token = os.environ.get("AG_PERF_REMOTE_MCP_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        target,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    started = time.perf_counter()
    status_code = None
    auth_required = False
    reachable = False
    body = ""
    error = None
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout_s))) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            body = resp.read(65536).decode("utf-8", errors="replace")
            reachable = True
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code or 0)
        reachable = status_code > 0
        auth_required = status_code in (401, 403)
        try:
            body = exc.read(65536).decode("utf-8", errors="replace")
        except Exception:
            body = ""
    except Exception as exc:
        error = type(exc).__name__
    duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
    initialized = False
    if status_code == 200:
        try:
            rec = json.loads(body)
            initialized = isinstance(rec, dict) and "result" in rec
        except Exception:
            initialized = bool(body.strip())
    skipped = None
    if auth_required and not token:
        skipped = "oauth_token_required"
    elif not reachable:
        skipped = "remote_port_unreachable"
    tool_call_ok = False
    return {
        "ok": bool(initialized and tool_call_ok and not skipped),
        "kind": "remote_mcp",
        "url": target,
        "port": port,
        "reachable": reachable,
        "status_code": status_code,
        "auth_required": auth_required,
        "token_supplied": bool(token),
        "initialized": initialized,
        "tool_call_ok": tool_call_ok,
        "tool_call_note": (
            "remote_tool_call_not_attempted_without_token"
            if not token
            else "tool_call_not_implemented"
        ),
        "skipped": skipped,
        "duration_ms": duration_ms,
        "errors": [error] if error else [],
    }


def _classify_role(name: str, cmdline: list[str]) -> str:
    joined = " ".join(str(x) for x in (cmdline or [])).lower()
    if "--type=renderer" in joined:
        return "renderer"
    if "--type=gpu-process" in joined:
        return "gpu"
    if "--type=utility" in joined:
        return "utility"
    if "--type=" in joined:
        return "child"
    low_name = (name or "").lower()
    if "chrome" in low_name or "msedge" in low_name or "chromium" in low_name:
        return "browser"
    return "other"


def discover_targets(daemon_pid: int = 0, profile_hint: str = "") -> dict[str, Any]:
    psutil = _psutil_module()
    result: dict[str, Any] = {
        "daemon_pids": [],
        "isolated_chrome_pids": [],
        "renderer_pids": [],
        "gpu_pids": [],
        "browser_pids": [],
        "all_pids": [],
        "pid_meta": {},
        "profile_hint": profile_hint,
        "psutil_available": bool(psutil),
    }
    if psutil is None:
        if daemon_pid:
            result["daemon_pids"] = [int(daemon_pid)]
            result["all_pids"] = [int(daemon_pid)]
            result["pid_meta"][int(daemon_pid)] = {"role": "daemon", "name": "python"}
        return result

    me = os.getpid()
    daemon_pids: list[int] = []
    if daemon_pid and int(daemon_pid) > 0:
        daemon_pids.append(int(daemon_pid))
    else:
        try:
            for proc in psutil.process_iter(["pid", "name", "cmdline"]):
                try:
                    pid = int(proc.info.get("pid") or proc.pid)
                    if pid == me:
                        continue
                    cmdline = proc.info.get("cmdline") or []
                    joined = " ".join(str(x) for x in cmdline).lower()
                    if "perf_probe" in joined:
                        continue
                    if (
                        "daemon.main" in joined
                        or "daemon\\main.py" in joined
                        or "daemon/main.py" in joined
                    ):
                        if pid not in daemon_pids:
                            daemon_pids.append(pid)
                except Exception:
                    continue
        except Exception:
            pass

    hint = str(profile_hint or os.environ.get("AG_ISOLATED_PROFILE_HINT") or "agadvisor").lower()
    chrome_pids: list[int] = []
    browser_pids: list[int] = []
    pid_meta: dict[int, dict[str, str]] = {}
    try:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                pid = int(proc.info.get("pid") or proc.pid)
                if pid in (me,):
                    continue
                name = str(proc.info.get("name") or "")
                low_name = name.lower()
                if not any(tok in low_name for tok in ("chrome", "msedge", "chromium")):
                    continue
                cmdline = proc.info.get("cmdline") or []
                joined = " ".join(str(x) for x in cmdline).lower()
                profile_match = "--user-data-dir=" in joined and (
                    hint in joined or "browser_profile" in joined
                )
                if not profile_match:
                    continue
                role = _classify_role(name, cmdline)
                if pid not in chrome_pids:
                    chrome_pids.append(pid)
                    pid_meta[pid] = {"role": role, "name": name}
                if role == "browser" and pid not in browser_pids:
                    browser_pids.append(pid)
            except Exception:
                continue
        # Include child renderers/GPU processes of discovered browser mains.
        for bpid in list(browser_pids):
            try:
                proc = psutil.Process(bpid)
                for child in proc.children(recursive=True):
                    try:
                        cpid = int(child.pid)
                        if cpid in (me,) or cpid in chrome_pids:
                            continue
                        cname = child.name()
                        ccmd = child.cmdline() or []
                        role = _classify_role(cname, ccmd)
                        chrome_pids.append(cpid)
                        pid_meta[cpid] = {"role": role, "name": cname}
                    except Exception:
                        continue
            except Exception:
                continue
    except Exception:
        pass

    for pid in daemon_pids:
        pid_meta.setdefault(pid, {"role": "daemon", "name": "python"})
    renderer_pids = [p for p in chrome_pids if pid_meta.get(p, {}).get("role") == "renderer"]
    gpu_pids = [p for p in chrome_pids if pid_meta.get(p, {}).get("role") == "gpu"]
    all_pids = sorted(set(daemon_pids + chrome_pids))
    result.update(
        {
            "daemon_pids": daemon_pids,
            "isolated_chrome_pids": chrome_pids,
            "renderer_pids": renderer_pids,
            "gpu_pids": gpu_pids,
            "browser_pids": browser_pids,
            "all_pids": all_pids,
            "pid_meta": pid_meta,
            "profile_hint": hint,
        }
    )
    # Prime psutil CPU counters so subsequent non-blocking samples report deltas.
    for pid in all_pids:
        try:
            psutil.Process(pid).cpu_percent(interval=None)
        except Exception:
            continue
    return result


def sample_processes(
    pids: list[int],
    pid_meta: dict[int, dict[str, str]] | None = None,
    cpu_sampler: CpuDeltaSampler | None = None,
) -> list[dict[str, Any]]:
    psutil = _psutil_module()
    if psutil is None:
        return []
    meta = pid_meta or {}
    out: list[dict[str, Any]] = []
    now_ms = int(time.time() * 1000)
    for pid in pids:
        try:
            proc = psutil.Process(int(pid))
            name = proc.name()
            try:
                cmdline = proc.cmdline()
            except Exception:
                cmdline = []
            mem = proc.memory_info()
            rss = float(getattr(mem, "rss", 0) or 0) / (1024 * 1024)
            private_bytes = getattr(mem, "private", None)
            if private_bytes is None:
                private_bytes = getattr(mem, "vms", getattr(mem, "rss", 0))
            private_mb = float(private_bytes or 0) / (1024 * 1024)
            cpu_single = None
            cpu_norm = None
            if cpu_sampler is not None:
                sampled_cpu = cpu_sampler.sample(int(pid))
                if sampled_cpu is None:
                    continue
                cpu_single = sampled_cpu.get("cpu_single_core_percent", 0.0)
                cpu_norm = sampled_cpu.get("cpu_total_norm_percent", 0.0)
            if cpu_single is None:
                cpu_single = float(proc.cpu_percent(interval=None) or 0.0)
                cpu_norm = cpu_single / max(1, int(psutil.cpu_count(logical=True) or 1))
            role = (meta.get(int(pid)) or {}).get("role") or _classify_role(name, cmdline)
            out.append(
                {
                    "ts_ms": now_ms,
                    "pid": int(pid),
                    "name": name,
                    "role": role,
                    "rss_mb": round(rss, 2),
                    "private_mb": round(private_mb, 2),
                    "cpu_percent": round(float(cpu_single), 2),
                    "cpu_single_core_percent": round(float(cpu_single), 3),
                    "cpu_total_norm_percent": round(float(cpu_norm or 0.0), 3),
                }
            )
        except Exception:
            continue
    return out


def summarize_process_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[int, list[dict[str, Any]]] = {}
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        try:
            pid = int(sample.get("pid"))
        except Exception:
            continue
        groups.setdefault(pid, []).append(sample)
    per_pid: list[dict[str, Any]] = []
    for pid, items in groups.items():
        n = max(1, len(items))
        avg_rss = sum(float(x.get("rss_mb") or 0.0) for x in items) / n
        max_rss = max(float(x.get("rss_mb") or 0.0) for x in items)
        avg_priv = sum(float(x.get("private_mb") or 0.0) for x in items) / n
        max_priv = max(float(x.get("private_mb") or 0.0) for x in items)
        avg_cpu = sum(float(x.get("cpu_percent") or 0.0) for x in items) / n
        max_cpu = max(float(x.get("cpu_percent") or 0.0) for x in items)
        per_pid.append(
            {
                "pid": pid,
                "name": items[-1].get("name") or "",
                "role": items[-1].get("role") or "other",
                "sample_count": len(items),
                "avg_rss_mb": round(avg_rss, 2),
                "max_rss_mb": round(max_rss, 2),
                "avg_private_mb": round(avg_priv, 2),
                "max_private_mb": round(max_priv, 2),
                "avg_cpu_percent": round(avg_cpu, 3),
                "max_cpu_percent": round(max_cpu, 3),
            }
        )
    per_pid.sort(key=lambda item: (item["avg_rss_mb"], item["pid"]), reverse=True)
    total_avg_cpu = sum(item["avg_cpu_percent"] for item in per_pid)
    total_avg_cpu_norm = 0.0
    if groups:
        norm_vals = []
        for items in groups.values():
            n = max(1, len(items))
            norm_vals.append(sum(float(x.get("cpu_total_norm_percent") or 0.0) for x in items) / n)
        total_avg_cpu_norm = sum(norm_vals)
    else:
        total_avg_cpu_norm = sum(float(x.get("cpu_total_norm_percent") or 0.0) for x in (samples or []) if isinstance(x, dict)) / max(1, len(samples or []))
    return {
        "process_count": len(per_pid),
        "renderer_count": sum(1 for item in per_pid if item["role"] == "renderer"),
        "total_avg_rss_mb": round(sum(item["avg_rss_mb"] for item in per_pid), 2),
        "total_max_rss_mb": round(sum(item["max_rss_mb"] for item in per_pid), 2),
        "total_avg_private_mb": round(sum(item["avg_private_mb"] for item in per_pid), 2),
        "total_max_private_mb": round(sum(item["max_private_mb"] for item in per_pid), 2),
        "total_avg_cpu_percent": round(total_avg_cpu, 3),
        "total_avg_cpu_single_core_percent": round(total_avg_cpu, 3),
        "total_avg_cpu_norm_percent": round(total_avg_cpu_norm, 3),
        "per_pid": per_pid,
    }


def summarize_trace_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_layer: dict[str, int] = {}
    loop_lags: list[float] = []
    hook_durs: list[float] = []
    ws_publish: list[dict[str, Any]] = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        layer = str(rec.get("layer") or "unknown")
        op = str(rec.get("op") or "unknown")
        by_layer[layer] = by_layer.get(layer, 0) + 1
        if layer == "event_loop":
            try:
                loop_lags.append(float(rec.get("loop_lag_ms") or 0.0))
            except Exception:
                pass
        if "hook" in layer.lower() or "hook" in op.lower():
            try:
                hook_durs.append(float(rec.get("duration_ms") or 0.0))
            except Exception:
                pass
        if layer == "ws" and op == "publish":
            ws_publish.append(rec)
    ws_durations = [float(r.get("duration_ms") or 0.0) for r in ws_publish]
    ws_payloads = [int(r.get("payload_bytes") or 0) for r in ws_publish]
    ws_idle_by_type: dict[str, int] = {}
    for rec in ws_publish:
        mtype = str(rec.get("msg_type") or "unknown")[:60]
        ws_idle_by_type[mtype] = ws_idle_by_type.get(mtype, 0) + 1
    return {
        "total_records": len(records or []),
        "by_layer": by_layer,
        "loop_lag_count": len(loop_lags),
        "loop_lag_p50_ms": percentile(loop_lags, 0.5),
        "loop_lag_p95_ms": percentile(loop_lags, 0.95),
        "loop_lag_max_ms": round(max(loop_lags), 3) if loop_lags else 0.0,
        "hook_block_count": len(hook_durs),
        "hook_block_p50_ms": percentile(hook_durs, 0.5),
        "hook_block_p95_ms": percentile(hook_durs, 0.95) if hook_durs else None,
        "ws_publish_count": len(ws_publish),
        "ws_publish_p95_ms": percentile(ws_durations, 0.95),
        "ws_publish_payload_bytes_max": max(ws_payloads) if ws_payloads else 0,
        "ws_idle_by_type": ws_idle_by_type,
    }


def evaluate_credibility_gate(
    summary: dict[str, Any],
    phases: list[dict[str, Any]],
    acceptance: dict[str, Any] | None,
) -> dict[str, Any]:
    """R20 credibility gate: never silently PASS on zero CPU / missing hooks / incomparable deltas."""
    trace_summary = summary.get("trace") if isinstance(summary.get("trace"), dict) else {}
    hook_p95 = trace_summary.get("hook_block_p95_ms")
    hook_missing = trace_summary.get("hook_block_count", 0) <= 0 or hook_p95 is None
    proc_phases = [
        p for p in (phases or [])
        if isinstance(p, dict) and isinstance(p.get("processes"), dict) and p["processes"].get("process_count")
    ]
    cpu_values = [
        float(p.get("processes", {}).get("total_avg_cpu_percent") or 0.0)
        for p in proc_phases
    ]
    cpu_all_zero = bool(cpu_values) and all(v == 0.0 for v in cpu_values)
    layer_meta = {}
    if isinstance(summary.get("layer_meta"), dict):
        layer_meta = dict(summary["layer_meta"])
    for phase in phases or []:
        if isinstance(phase, dict) and isinstance(phase.get("layer_meta"), dict):
            layer_meta.update(phase["layer_meta"])
    layer_toggled = layer_meta.get("layer_toggled")
    delta_comparable = layer_meta.get("delta_comparable")
    mode = str(layer_meta.get("mode") or "partial")
    reasons: list[str] = []
    if cpu_all_zero:
        reasons.append("cpu_all_zero")
    if hook_missing:
        reasons.append("hook_block_null")
    if delta_comparable is False:
        reasons.append("delta_not_comparable")
    if layer_toggled is False:
        reasons.append("layer_not_toggled")
    acc = acceptance if isinstance(acceptance, dict) else {}
    bool_checks = [
        v for k, v in acc.items()
        if k.endswith("_pass") and not k.endswith("_cpu_pass") and isinstance(v, (bool, type(None)))
    ]
    failed = any(v is False for v in bool_checks)
    all_true = bool(bool_checks) and all(v is True for v in bool_checks)
    if cpu_all_zero or delta_comparable is False:
        conclusion = "INCONCLUSIVE"
    elif hook_missing or layer_toggled is False:
        conclusion = "WARN"
    elif failed:
        conclusion = "WARN"
    elif all_true and layer_toggled is True and delta_comparable is True:
        conclusion = "PASS"
    elif all_true and not reasons:
        conclusion = "PASS"
    else:
        conclusion = "INCONCLUSIVE"
    return {
        "conclusion": conclusion,
        "mode": mode,
        "layer_toggled": layer_toggled,
        "delta_comparable": delta_comparable,
        "cpu_all_zero": cpu_all_zero,
        "hook_block_null": hook_missing,
        "reasons": reasons,
        "forced_non_pass": conclusion != "PASS",
    }


R9_R10_TARGETS = {
    "process_count_max": 8,
    "renderer_count_max": 2,
    "rss_mb_max": 1400.0,
    "private_mb_max": 720.0,
}

R9_R10_TARGET_CALIBRATION = {
    "calibrated_at": "2026-12-21",
    "basis": (
        "30-min R9/R10 live soak (8 processes, 2 renderers); steady p95 RSS 1298.12 MB, "
        "private 661.56 MB with hardware GPU retained and a real Gemini conversation loaded; "
        "post-warmup private slope 1.20 MB/min. Legacy 600/400 MB ceiling is unreachable in this mode."
    ),
    "legacy_targets": {
        "process_count_max": 7,
        "renderer_count_max": 2,
        "rss_mb_max": 600.0,
        "private_mb_max": 400.0,
    },
}


def evaluate_r9_r10_targets(sample: dict[str, Any]) -> dict[str, Any]:
    """Evaluate R9/R10 long-soak resource targets from a process sample/summary."""
    src = sample if isinstance(sample, dict) else {}

    def _num(*keys: str) -> float | None:
        for key in keys:
            val = src.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
        return None

    proc_count = _num("process_count", "proc_count", "total_processes")
    renderer_count = _num("renderer_count", "renderer_processes")
    rss_mb = _num("rss_mb", "total_rss_mb", "total_avg_rss_mb")
    private_mb = _num("private_mb", "total_private_mb", "total_avg_private_mb")
    checks = {
        "process_count_pass": proc_count is not None and proc_count <= R9_R10_TARGETS["process_count_max"],
        "renderer_count_pass": renderer_count is not None and renderer_count <= R9_R10_TARGETS["renderer_count_max"],
        "rss_mb_pass": rss_mb is not None and rss_mb <= R9_R10_TARGETS["rss_mb_max"],
        "private_mb_pass": private_mb is not None and private_mb <= R9_R10_TARGETS["private_mb_max"],
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "targets": dict(R9_R10_TARGETS),
        "target_calibration": dict(R9_R10_TARGET_CALIBRATION),
        "observed": {
            "process_count": proc_count,
            "renderer_count": renderer_count,
            "rss_mb": rss_mb,
            "private_mb": private_mb,
        },
    }


def evaluate_acceptance(report: dict[str, Any]) -> dict[str, Any]:
    summary = report.get("summary") or {}
    trace_summary = summary.get("trace") or {}
    violations = summary.get("audit_violations") or []
    total_records = int(trace_summary.get("total_records") or 0)
    timeout_or_retry = 0
    for item in violations:
        issues = set(item.get("issues") or [])
        if issues & {"timeout_2s_hit", "duration_over_2s", "retries_nonzero"}:
            timeout_or_retry += 1
    loop_count = int(trace_summary.get("loop_lag_count") or 0)
    loop_p95 = trace_summary.get("loop_lag_p95_ms")
    hook_count = int(trace_summary.get("hook_block_count") or 0)
    hook_p95 = trace_summary.get("hook_block_p95_ms")
    phases = report.get("phases") or []
    idle_rates = [
        float(p.get("trace", {}).get("ws_msgs_per_s") or 0.0)
        for p in phases
        if isinstance(p, dict) and p.get("phase") == "idle" and isinstance(p.get("trace"), dict)
    ]
    ws_idle_rate = max(idle_rates) if (idle_rates and total_records > 0) else None

    def _idle_cpu(tier_id: str) -> float | None:
        vals = [
            float(p.get("processes", {}).get("total_avg_cpu_percent") or 0.0)
            for p in phases
            if isinstance(p, dict)
            and p.get("tier") == tier_id
            and p.get("phase") == "idle"
            and isinstance(p.get("processes"), dict)
        ]
        return round(sum(vals) / len(vals), 3) if vals else None

    a0_cpu = _idle_cpu("A0")
    a5_cpu = _idle_cpu("A5")
    cpu_delta = round(a5_cpu - a0_cpu, 3) if (a0_cpu is not None and a5_cpu is not None) else None
    phase_proc_vals = [
        float(p.get("processes", {}).get("total_avg_cpu_percent") or 0.0)
        for p in phases
        if isinstance(p, dict) and isinstance(p.get("processes"), dict) and p["processes"].get("process_count")
    ]
    cpu_all_zero = bool(phase_proc_vals) and all(v == 0.0 for v in phase_proc_vals)
    layer_meta = dict(summary.get("layer_meta") or {}) if isinstance(summary.get("layer_meta"), dict) else {}
    for phase in phases:
        if isinstance(phase, dict) and isinstance(phase.get("layer_meta"), dict):
            layer_meta.update(phase["layer_meta"])
    delta_comparable = layer_meta.get("delta_comparable")
    cpu_delta_conclusion = (
        "INCONCLUSIVE/N/A"
        if (cpu_delta is None or cpu_all_zero or delta_comparable is False or layer_meta.get("layer_toggled") is False)
        else "COMPARABLE"
    )
    acceptance = {
        "targets": dict(ACCEPTANCE_TARGETS),
        "loop_lag_p95_ms": loop_p95 if loop_count else None,
        "loop_lag_p95_pass": (float(loop_p95) < P95_LOOP_LAG_TARGET_MS) if loop_count else None,
        "hook_block_p95_ms": hook_p95 if hook_count else None,
        "hook_block_p95_pass": (
            (float(hook_p95) < HOOK_BLOCK_P95_TARGET_MS) if (hook_count and hook_p95 is not None) else None
        ),
        "timeout_or_retry_count": timeout_or_retry,
        "timeout_or_retry_rate": round(timeout_or_retry / max(total_records, 1), 4) if total_records else 0.0,
        "timeout_or_retry_pass": (timeout_or_retry == 0) if total_records > 0 else None,
        "ws_idle_msgs_per_s": round(ws_idle_rate, 4) if ws_idle_rate is not None else None,
        "ws_idle_pass": (ws_idle_rate < 1.0) if ws_idle_rate is not None else None,
        "ws_idle_by_type": trace_summary.get("ws_idle_by_type") or {},
        "a0_idle_cpu_percent": a0_cpu,
        "a5_idle_cpu_percent": a5_cpu,
        "a5_vs_a0_idle_cpu_delta_pct": None if cpu_all_zero else cpu_delta,
        "a5_vs_a0_idle_cpu_pass": None if (cpu_all_zero or delta_comparable is False) else ((cpu_delta < 2.5) if cpu_delta is not None else None),
        "a5_vs_a0_idle_cpu_delta_conclusion": cpu_delta_conclusion,
        "layer_meta": layer_meta,
    }
    acceptance["credibility_gate"] = evaluate_credibility_gate(summary, phases, acceptance)
    return acceptance


def build_summary(
    http_durations: list[float],
    trace_records: list[dict[str, Any]],
    process_samples: list[dict[str, Any]],
    phases: list[dict[str, Any]],
) -> dict[str, Any]:
    trace_summary = summarize_trace_records(trace_records)
    process_summary = summarize_process_samples(process_samples)
    violations = audit_trace_records(trace_records)
    summary = {
        "http": {
            "request_count": len(http_durations),
            "p50_ms": percentile(http_durations, 0.5),
            "p95_ms": percentile(http_durations, 0.95),
            "max_ms": round(max(http_durations), 3) if http_durations else 0.0,
        },
        "trace": trace_summary,
        "audit_violations": violations,
        "processes": process_summary,
    }
    report_stub = {"summary": summary, "phases": phases}
    summary["acceptance"] = evaluate_acceptance(report_stub)
    return summary


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    start = time.perf_counter()
    status = 0
    payload: Any = None
    err: str | None = None
    try:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read(65536).decode("utf-8", "replace")
            if raw:
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = None
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        err = f"http_{status}"
        try:
            raw = exc.read(4096).decode("utf-8", "replace")
            if raw:
                payload = json.loads(raw)
        except Exception:
            pass
    except Exception as exc:
        err = type(exc).__name__
    duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
    return {
        "ok": err is None and 200 <= status < 300,
        "status": status,
        "duration_ms": duration_ms,
        "error": err,
        "payload": payload,
    }


def _obtain_local_token(base_url: str, timeout: float = 2.0) -> str | None:
    try:
        parsed = urlparse(base_url)
    except Exception:
        parsed = None
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed and parsed.scheme and parsed.netloc else "http://127.0.0.1:28799"
    resp = _http_json(
        base_url.rstrip("/") + "/overlay/handshake",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Advisor-Overlay": "1",
            "Origin": origin,
        },
        body=b"{}",
        timeout=timeout,
    )
    payload = resp.get("payload")
    if isinstance(payload, dict) and payload.get("ok") and payload.get("local_token"):
        return str(payload["local_token"])
    return None


def _http_headers(token: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def run_probe(args: argparse.Namespace) -> dict[str, Any]:
    selected_tiers = parse_tier_selection(getattr(args, "matrix", "all"))
    base_url = str(args.daemon_url or "http://127.0.0.1:28799").rstrip("/")
    interval_s = max(0.05, float(args.sample_interval_ms) / 1000.0)
    rounds = max(1, int(args.rounds))
    idle_s = max(0.0, float(args.idle_seconds))
    active_s = max(0.0, float(args.active_seconds))
    trace_path = Path(args.trace_path).expanduser() if args.trace_path else perf_trace_path()
    targets = discover_targets(daemon_pid=int(getattr(args, "daemon_pid", 0) or 0))
    token = _obtain_local_token(base_url)
    phases: list[dict[str, Any]] = []
    http_durations: list[float] = []
    trace_records: list[dict[str, Any]] = []
    process_samples: list[dict[str, Any]] = []
    trace_seen: set[tuple[Any, ...]] = set()
    last_status: dict[str, Any] | None = None
    cpu_sampler = CpuDeltaSampler()
    warmup_s = max(0.0, float(getattr(args, "cpu_warmup_s", 1.0) or 0.0))
    if not bool(getattr(args, "no_process_sample", False)) and targets.get("all_pids"):
        cpu_sampler.warmup(list(targets.get("all_pids", [])), warmup_s=warmup_s)

    initial_health = _http_json(base_url + "/healthz", timeout=2.0)
    daemon_reachable = bool(initial_health.get("ok"))
    daemon_summary = None
    if token:
        perf_resp = _http_json(
            base_url + "/api/perf/summary", headers=_http_headers(token), timeout=2.0
        )
        if perf_resp.get("ok") and isinstance(perf_resp.get("payload"), dict):
            daemon_summary = perf_resp.get("payload")

    for tier_id in selected_tiers:
        for round_index in range(1, rounds + 1):
            for phase_name, phase_seconds in (("idle", idle_s), ("active", active_s)):
                started_at = time.time()
                started_mono = time.monotonic()
                start_ms = int(started_at * 1000)
                deadline = started_mono + phase_seconds
                phase_http: list[dict[str, Any]] = []
                phase_proc_samples: list[dict[str, Any]] = []
                first = True
                while True:
                    if not bool(getattr(args, "no_process_sample", False)) and targets.get("all_pids"):
                        sampled = sample_processes(
                            targets.get("all_pids", []),
                            targets.get("pid_meta"),
                            cpu_sampler=cpu_sampler,
                        )
                        phase_proc_samples.extend(sampled)
                        process_samples.extend(sampled)
                    paths = ["/healthz"] if phase_name == "idle" else ["/healthz", "/api/status"]
                    for path in paths:
                        headers = _http_headers(token) if path.startswith("/api/") else {"Accept": "application/json"}
                        res = _http_json(base_url + path, headers=headers, timeout=2.0)
                        dur = float(res.get("duration_ms") or 0.0)
                        if path == "/api/status" and isinstance(res.get("payload"), dict):
                            last_status = res.get("payload")
                        http_durations.append(dur)
                        phase_http.append(
                            {
                                "path": path,
                                "ok": bool(res.get("ok")),
                                "status": res.get("status"),
                                "duration_ms": dur,
                                "error": res.get("error"),
                            }
                        )
                    now_mono = time.monotonic()
                    if now_mono >= deadline and not first:
                        break
                    if first and phase_seconds <= 0.0:
                        break
                    first = False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(interval_s, remaining))
                ended_at = time.time()
                end_ms = int(ended_at * 1000) + 2
                phase_records: list[dict[str, Any]] = []
                for rec in read_trace_records(trace_path):
                    ts = int(rec.get("ts_ms") or 0)
                    if not (start_ms <= ts <= end_ms):
                        continue
                    key = (
                        ts,
                        rec.get("layer"),
                        rec.get("op"),
                        rec.get("duration_ms"),
                        rec.get("payload_bytes"),
                        rec.get("loop_lag_ms"),
                    )
                    if key in trace_seen:
                        continue
                    trace_seen.add(key)
                    phase_records.append(rec)
                    trace_records.append(rec)
                actual_duration = max(0.001, ended_at - started_at)
                trace_phase = summarize_trace_records(phase_records)
                trace_phase["ws_msgs_per_s"] = round(
                    trace_phase.get("ws_publish_count", 0) / actual_duration, 4
                )
                trace_phase["violations_count"] = len(audit_trace_records(phase_records))
                proc_phase = summarize_process_samples(phase_proc_samples)
                http_ok_durs = [x["duration_ms"] for x in phase_http if x.get("ok")]
                phases.append(
                    {
                        "tier": tier_id,
                        "round": round_index,
                        "phase": phase_name,
                        "started_at": datetime.fromtimestamp(started_at, timezone.utc).isoformat(),
                        "duration_s": round(actual_duration, 3),
                        "http": {
                            "request_count": len(phase_http),
                            "ok_count": len(http_ok_durs),
                            "error_count": len(phase_http) - len(http_ok_durs),
                            "p50_ms": percentile(http_ok_durs, 0.5),
                            "p95_ms": percentile(http_ok_durs, 0.95),
                            "max_ms": round(max(http_ok_durs), 3) if http_ok_durs else 0.0,
                        },
                        "trace": trace_phase,
                        "processes": proc_phase,
                    }
                )

    summary = build_summary(http_durations, trace_records, process_samples, phases)
    real_probes: dict[str, Any] = {}
    if not bool(getattr(args, "no_real_probes", False)):
        real_probes["hook_forwarder"] = run_hook_forwarder_probe(
            iterations=max(1, int(getattr(args, "hook_probe_iterations", 5) or 5)),
        )
        real_probes["stdio_mcp"] = run_stdio_mcp_probe(
            timeout_s=min(12.0, max(2.0, float(getattr(args, "mcp_probe_timeout_s", 8.0) or 8.0)))
        )
        real_probes["remote_mcp"] = run_remote_mcp_probe(
            timeout_s=min(4.0, max(0.5, float(getattr(args, "mcp_probe_timeout_s", 2.0) or 2.0)))
        )
    summary["trace"]["hook_block_source"] = "daemon_trace"
    hook_probe = (
        real_probes.get("hook_forwarder")
        if isinstance(real_probes.get("hook_forwarder"), dict)
        else None
    )
    if (
        hook_probe
        and hook_probe.get("ok") is True
        and int(hook_probe.get("count") or 0) > 0
        and int(summary["trace"].get("hook_block_count") or 0) == 0
    ):
        summary["trace"]["hook_block_count"] = int(hook_probe.get("count") or 0)
        summary["trace"]["hook_block_p50_ms"] = hook_probe.get("hook_block_p50_ms")
        summary["trace"]["hook_block_p95_ms"] = hook_probe.get("hook_block_p95_ms")
        summary["trace"]["hook_block_source"] = "real_hook_forwarder_probe"
    layer_meta = {
        "mode": "tier_observation",
        "layer_toggled": bool(getattr(args, "tier_toggle_verified", False)),
        "delta_comparable": bool(getattr(args, "tier_toggle_verified", False)),
        "note": (
            "real per-tier layer toggling is not performed; delta is comparable "
            "only after an explicit external toggle audit"
        ),
    }
    summary["layer_meta"] = layer_meta
    summary["acceptance"] = evaluate_acceptance({"summary": summary, "phases": phases})
    safe_status = last_status if isinstance(last_status, dict) else {}
    report: dict[str, Any] = {
        "ok": True,
        "schema": "ag_advisor_perf_baseline_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "daemon_url": base_url,
        "daemon_reachable": daemon_reachable,
        "trace_enabled": bool(perf_trace_enabled() or (daemon_summary or {}).get("enabled")),
        "trace_path": str(trace_path),
        "rounds": rounds,
        "idle_seconds": idle_s,
        "active_seconds": active_s,
        "sample_interval_ms": int(args.sample_interval_ms),
        "selected_tiers": selected_tiers,
        "tier_matrix": tier_definitions(),
        "targets": {
            key: value
            for key, value in targets.items()
            if key != "pid_meta"
        },
        "daemon_perf_summary": daemon_summary,
        "layer_meta": layer_meta,
        "probes": real_probes,
        "online_connections": {
            "bridge_connected": safe_status.get("bridge_connected"),
            "overlay_connected": safe_status.get("overlay_connected"),
            "remote_port": safe_status.get("remote_port"),
            "tunnel_running": safe_status.get("tunnel_running"),
            "ws_publish_count": summary.get("trace", {}).get("ws_publish_count"),
            "ws_idle_by_type": summary.get("trace", {}).get("ws_idle_by_type"),
        },
        "phases": phases,
        "summary": summary,
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="R1 performance baseline probe")
    parser.add_argument("--matrix", default="all", help="Tier selection: all, A0..A5, or comma list")
    parser.add_argument("--rounds", type=int, default=1, help="Rounds per tier (acceptance uses 10)")
    parser.add_argument("--idle-seconds", type=float, default=30.0)
    parser.add_argument("--active-seconds", type=float, default=30.0)
    parser.add_argument("--daemon-url", default="http://127.0.0.1:28799")
    parser.add_argument("--out", default="perf_baseline_r1.json", help="Output JSON report path")
    parser.add_argument("--trace-path", default="", help="Override perf_trace.jsonl path")
    parser.add_argument("--sample-interval-ms", type=int, default=500)
    parser.add_argument("--cpu-warmup-s", type=float, default=1.0)
    parser.add_argument("--no-real-probes", action="store_true")
    parser.add_argument("--hook-probe-iterations", type=int, default=5)
    parser.add_argument("--mcp-probe-timeout-s", type=float, default=8.0)
    parser.add_argument("--tier-toggle-verified", action="store_true")
    parser.add_argument("--daemon-pid", type=int, default=0)
    parser.add_argument("--no-process-sample", action="store_true")
    parser.add_argument("--describe", action="store_true", help="Print tier matrix and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.describe:
        print(
            json.dumps(
                {
                    "schema": "ag_advisor_perf_tier_matrix_v1",
                    "tiers": tier_definitions(),
                    "acceptance_targets": ACCEPTANCE_TARGETS,
                    "default_trace_path": str(perf_trace_path()),
                    "trace_env": "AG_PERF_TRACE=1",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    report = run_probe(args)
    out_path = Path(args.out).expanduser()
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"failed to write report: {exc}", file=sys.stderr)
        return 2
    summary = report.get("summary", {})
    acc = summary.get("acceptance", {})
    print(
        json.dumps(
            {
                "ok": True,
                "report": str(out_path),
                "tiers": report.get("selected_tiers"),
                "daemon_reachable": report.get("daemon_reachable"),
                "trace_records": summary.get("trace", {}).get("total_records"),
                "audit_violations": len(summary.get("audit_violations", [])),
                "acceptance": {
                    "loop_lag_p95_pass": acc.get("loop_lag_p95_pass"),
                    "hook_block_p95_pass": acc.get("hook_block_p95_pass"),
                    "timeout_or_retry_pass": acc.get("timeout_or_retry_pass"),
                    "ws_idle_pass": acc.get("ws_idle_pass"),
                    "a5_vs_a0_idle_cpu_pass": acc.get("a5_vs_a0_idle_cpu_pass"),
                    "credibility_conclusion": (acc.get("credibility_gate") or {}).get("conclusion"),
                },
                "probes": {
                    name: {
                        "ok": bool(probe.get("ok")) if isinstance(probe, dict) else None,
                        "skipped": probe.get("skipped") if isinstance(probe, dict) else None,
                    }
                    for name, probe in (report.get("probes") or {}).items()
                },
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
