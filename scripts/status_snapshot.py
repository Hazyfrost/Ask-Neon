"""R20 single-command compact status snapshot (<=2KB single-line JSON).

Collects local git state, live daemon/bridge/overlay status, patch vs
Antigravity start time, isolated CfT process summary, top memory consumers and
unchecked requirements. Read-only; all HTTP calls bypass proxies and use short
timeouts. Never prints tokens or raw local paths in the compact output.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

DEFAULT_PORT = 28799
DEFAULT_TIMEOUT_S = 1.5
ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    start = time.perf_counter()
    status = 0
    payload: Any = None
    err: str | None = None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        with opener.open(req, timeout=timeout) as resp:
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
    return {
        "ok": err is None and 200 <= status < 300,
        "status": status,
        "duration_ms": round((time.perf_counter() - start) * 1000.0, 2),
        "error": err,
        "payload": payload,
    }


def fetch_local_token(base_url: str, timeout: float = DEFAULT_TIMEOUT_S) -> str | None:
    """Read the token from runtime.json if that daemon serves ``base_url``.

    ``timeout`` is unused and kept for callers written against the HTTP version.
    """

    override = os.environ.get("AG_ADVISOR_RUNTIME_PATH", "").strip()
    home = os.environ.get("AG_ADVISOR_HOME", "").strip()
    if override:
        path = Path(override).expanduser()
    else:
        path = (Path(home).expanduser() if home else Path.home() / ".ag-advisor") / "runtime.json"
    try:
        runtime = json.loads(path.read_text(encoding="utf-8"))
        port = urllib.parse.urlparse(base_url).port or DEFAULT_PORT
        if int(runtime["local_port"]) != port:
            return None
        return str(runtime["local_token"]) or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _auth_headers(token: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def git_brief(workspace: Path | str | None = None, timeout: float = 1.5) -> dict[str, Any]:
    cwd = str(workspace or ROOT)
    out: dict[str, Any] = {"ok": False, "modified": 0, "untracked": 0, "total": 0, "branch": None}
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if head.returncode == 0:
            out["head"] = head.stdout.strip()[:24]
        br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if br.returncode == 0:
            out["branch"] = br.stdout.strip()[:48]
        res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            return out
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        modified = sum(1 for ln in lines if not ln.startswith("??"))
        untracked = sum(1 for ln in lines if ln.startswith("??"))
        out.update(
            {
                "ok": True,
                "modified": modified,
                "untracked": untracked,
                "total": len(lines),
            }
        )
    except Exception as exc:
        out["error"] = type(exc).__name__
    return out


def requirements_unchecked(workspace: Path | str | None = None) -> dict[str, Any]:
    path = Path(workspace or ROOT) / "requirements.md"
    if not path.is_file():
        return {"count": 0, "ids": []}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {"count": 0, "ids": []}
    ids: list[str] = []
    for line in text.splitlines():
        if "- [ ]" not in line:
            continue
        m = re.search(r"\*\*(R\d+)\b", line)
        if m:
            ids.append(m.group(1))
    return {"count": len(ids), "ids": ids[:40]}


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if num > 1e12:
            return num / 1000.0
        return num
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    return None


def compute_needs_ag_restart(patch_status: Any, ag_started_at: float | None) -> bool:
    """R20: patched + up_to_date, with patch newer than Antigravity start by >2s."""
    if not isinstance(patch_status, dict) or ag_started_at is None:
        return False
    state = str(patch_status.get("state") or "").strip().lower()
    if state != "patched":
        return False
    up_to_date = patch_status.get("up_to_date")
    if up_to_date is None:
        up_to_date = patch_status.get("applied") is True or patch_status.get("ok") is True
    if not bool(up_to_date):
        return False
    patch_ts = None
    for key in (
        "patch_mtime",
        "patched_at",
        "last_patch_at",
        "applied_at",
        "updated_at",
        "asar_mtime",
    ):
        patch_ts = _parse_ts(patch_status.get(key))
        if patch_ts is not None:
            break
    if patch_ts is None:
        return False
    try:
        return (patch_ts - float(ag_started_at)) > 2.0
    except Exception:
        return False


def _psutil():
    try:
        import psutil  # type: ignore

        return psutil
    except Exception:
        return None


def _is_antigravity_app_process(name: str, cmd: list[str]) -> bool:
    """True only for real Antigravity app executables, never for script/shell hosts.

    A python/node/shell process whose *path* happens to live under
    ``.gemini\\antigravity\\scratch`` is not the Antigravity app and must not be
    mistaken for it when locating ``ag_started_at``.
    """
    try:
        from daemon.ag_host_adapter import is_antigravity_app_process
    except ImportError:
        pass
    else:
        return is_antigravity_app_process(name, cmd)

    lname = (name or "").strip().lower()
    script_hosts = {
        "python", "python.exe", "pythonw", "pythonw.exe", "python3",
        "node", "node.exe", "cmd", "cmd.exe", "powershell", "powershell.exe",
        "pwsh", "pwsh.exe", "bash", "bash.exe", "sh", "git", "git.exe",
        "code", "code.exe",
    }
    if lname in script_hosts or lname.startswith("python3."):
        return False

    def _is_ag_exe(candidate: str) -> bool:
        value = (candidate or "").strip().lower()
        return value == "antigravity" or (
            value.startswith("antigravity") and (value.endswith(".exe") or "." not in value)
        )

    if _is_ag_exe(lname):
        return True
    if cmd:
        return _is_ag_exe(Path(str(cmd[0])).name)
    return False


def process_brief() -> dict[str, Any]:
    """Find Antigravity start, isolated CfT root/flags, renderer count and top3 RSS."""
    out: dict[str, Any] = {
        "ag_started_at": None,
        "cft_root_pid": None,
        "cft_flags": [],
        "renderer_count": 0,
        "top3": [],
    }
    psutil = _psutil()
    if psutil is None:
        return out
    best_ag: float | None = None
    mem_rows: list[tuple[float, int, str, str]] = []
    cft_candidates: list[tuple[int, float, list[str], int]] = []
    try:
        for proc in psutil.process_iter(attrs=["pid", "name", "cmdline", "create_time"]):
            try:
                info = proc.info
                pid = int(info.get("pid") or 0)
                name = str(info.get("name") or "")
                cmd = [str(x) for x in (info.get("cmdline") or [])]
                lname = name.lower()
                joined = " ".join(cmd).lower()
                if _is_antigravity_app_process(name, cmd):
                    ct = float(info.get("create_time") or 0.0)
                    if ct > 0 and (best_ag is None or ct < best_ag):
                        best_ag = ct
                if "chrome" in lname or "chromium" in lname or "cft" in joined:
                    if "--type=renderer" in joined:
                        out["renderer_count"] += 1
                    is_cft = (
                        "chrome-for-testing" in joined
                        or "cft" in joined
                        or "ag-advisor" in joined
                    )
                    if is_cft:
                        user_dir = ""
                        m = re.search(r"--user-data-dir=(\"[^\"]+\"|\S+)", joined)
                        if m:
                            user_dir = m.group(1)
                        try:
                            rss = float(proc.memory_info().rss) / (1024 * 1024)
                        except Exception:
                            rss = 0.0
                        flags = []
                        for token in cmd:
                            if token.startswith("--"):
                                key = token.split("=", 1)[0]
                                if key in (
                                    "--headless",
                                    "--disable-gpu",
                                    "--use-gl",
                                    "--disable-site-isolation-trials",
                                    "--renderer-process-limit",
                                    "--js-flags",
                                    "--no-sandbox",
                                    "--disable-background-timer-throttling",
                                ):
                                    flags.append(key if "=" not in token else token.split("=", 1)[0])
                        parent_pid = 0
                        try:
                            parent = proc.parent()
                            parent_pid = int(parent.pid) if parent else 0
                        except Exception:
                            parent_pid = 0
                        cft_candidates.append((pid, float(info.get("create_time") or 0.0), flags, parent_pid, rss, user_dir))
                try:
                    rss = float(proc.memory_info().rss) / (1024 * 1024)
                    role = "renderer" if "--type=renderer" in joined else ("browser" if "chrome" in lname else "python")
                    mem_rows.append((rss, pid, name[:32], role))
                except Exception:
                    pass
            except Exception:
                continue
    except Exception:
        pass
    if best_ag is not None:
        out["ag_started_at"] = round(best_ag, 3)
    # Root CfT process: prefer candidate whose parent pid is not another CfT pid.
    cft_pids = {item[0] for item in cft_candidates}
    roots = [item for item in cft_candidates if item[3] not in cft_pids]
    chosen = sorted(roots or cft_candidates, key=lambda item: (item[1], -item[4]))
    if chosen:
        out["cft_root_pid"] = chosen[0][0]
        out["cft_flags"] = sorted(set(chosen[0][2]))[:12]
    mem_rows.sort(key=lambda row: row[0], reverse=True)
    out["top3"] = [
        {"pid": pid, "name": name, "role": role, "rss_mb": round(rss, 1)}
        for rss, pid, name, role in mem_rows[:3]
    ]
    return out


def _safe_status_compact(payload: Any) -> dict[str, Any]:
    src = payload if isinstance(payload, dict) else {}
    daemon_info = src.get("daemon") if isinstance(src.get("daemon"), dict) else {}
    patch = src.get("overlay_patch") if isinstance(src.get("overlay_patch"), dict) else {}
    queue = src.get("queue_state") if isinstance(src.get("queue_state"), dict) else {}
    active_turn = src.get("active_turn") if isinstance(src.get("active_turn"), dict) else None
    queue_depth = None
    for key in ("queue_depth", "queue_length", "queued_turns"):
        if isinstance(src.get(key), (int, float)) and not isinstance(src.get(key), bool):
            queue_depth = int(src[key])
            break
    if queue_depth is None and isinstance(queue, dict):
        for key in ("total", "queue_length", "pending", "waiting"):
            if isinstance(queue.get(key), (int, float)) and not isinstance(queue.get(key), bool):
                queue_depth = int(queue[key])
                break
    return {
        "running": bool(daemon_info.get("running")) if daemon_info else bool(src.get("ok")),
        "pid": daemon_info.get("pid") or src.get("pid"),
        "started_at": daemon_info.get("started_at"),
        "local_port": daemon_info.get("local_port") or src.get("local_port"),
        "pending_count": src.get("pending_count"),
        "bridge_connected": src.get("bridge_connected"),
        "overlay_connected": src.get("overlay_connected"),
        "queue_depth": queue_depth,
        "active_turn": bool(active_turn) if active_turn is not None else bool(src.get("busy", False)),
        "patch": {
            "state": patch.get("state") or src.get("state"),
            "up_to_date": patch.get("up_to_date"),
            "patch_mtime": patch.get("patch_mtime") or patch.get("patched_at"),
            "error": patch.get("last_error"),
        },
    }


def _trim_string(value: Any, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    # Redact common secrets if any endpoint ever returns them.
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/\-]+", r"\1[REDACTED]", text)
    text = re.sub(r"\b[A-Fa-f0-9]{32,}\b", "[REDACTED]", text)
    return text[:limit]


def compact_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def truncate_snapshot(snapshot: dict[str, Any], max_bytes: int = 2048) -> dict[str, Any]:
    """Progressively shrink until compact UTF-8 JSON <= max_bytes (valid JSON)."""
    data = dict(snapshot)
    raw = compact_json_bytes(data)
    if len(raw) <= max_bytes:
        return data
    # Pass 1: drop verbose lists/details.
    if isinstance(data.get("cft"), dict):
        data["cft"] = {k: data["cft"].get(k) for k in ("root_pid", "renderer_count", "flags_count")}
    if isinstance(data.get("mem"), dict):
        data["mem"] = {k: data["mem"].get(k) for k in ("top_rss_mb", "top_pid", "count")}
    if isinstance(data.get("git"), dict):
        data["git"] = {k: data["git"].get(k) for k in ("head", "modified", "untracked", "total")}
    if isinstance(data.get("req"), dict):
        data["req"] = {"count": data["req"].get("count", 0)}
    if isinstance(data.get("patch"), dict):
        data["patch"] = {"state": data["patch"].get("state"), "up_to_date": data["patch"].get("up_to_date")}
    data["truncated"] = True
    raw = compact_json_bytes(data)
    if len(raw) <= max_bytes:
        return data
    # Pass 2: drop non-essential blocks and string values length.
    minimal = {
        "ts": int(data.get("ts") or time.time()),
        "ok": bool(data.get("ok", True)),
        "git": data.get("git"),
        "daemon": data.get("daemon"),
        "conn": data.get("conn"),
        "patch": data.get("patch"),
        "needs_ag_restart": bool(data.get("needs_ag_restart")),
        "req": data.get("req"),
        "truncated": True,
    }
    if len(compact_json_bytes(minimal)) <= max_bytes:
        return minimal
    tiny = {
        "ts": minimal["ts"],
        "ok": bool(minimal.get("ok", True)),
        "needs_ag_restart": bool(minimal.get("needs_ag_restart")),
        "truncated": True,
    }
    if len(compact_json_bytes(tiny)) <= max_bytes:
        return tiny
    # Absolute worst-case fallback: drop fields until within budget.
    for key in ("ok", "needs_ag_restart", "ts"):
        if len(compact_json_bytes(tiny)) <= max_bytes:
            break
        tiny.pop(key, None)
    return tiny if len(compact_json_bytes(tiny)) <= max_bytes else {}


def collect_status_snapshot(
    config_path: str | os.PathLike[str] | None = None,
    port: int | None = None,
    max_bytes: int = 2048,
    workspace: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    del config_path  # reserved for future config-specific path discovery
    resolved_port = int(port or os.environ.get("AG_ADVISOR_PORT") or DEFAULT_PORT)
    base_url = f"http://127.0.0.1:{resolved_port}"
    ws_path = Path(workspace or ROOT)

    def _fetch_status() -> dict[str, Any]:
        token = fetch_local_token(base_url, timeout=timeout)
        health = _http_json(base_url + "/healthz", timeout=timeout)
        if not health.get("ok"):
            return {"ok": False, "health": health, "status": None}
        status_resp = _http_json(base_url + "/api/status", headers=_auth_headers(token), timeout=timeout)
        payload = status_resp.get("payload") if isinstance(status_resp.get("payload"), dict) else {}
        patch_resp = _http_json(
            base_url + "/api/overlay/patch-status", headers=_auth_headers(token), timeout=timeout
        )
        patch_payload = patch_resp.get("payload") if isinstance(patch_resp.get("payload"), dict) else {}
        if not patch_payload and isinstance(payload.get("overlay_patch"), dict):
            patch_payload = payload.get("overlay_patch") or {}
        perf_resp = _http_json(base_url + "/api/perf/summary", headers=_auth_headers(token), timeout=timeout)
        perf_payload = perf_resp.get("payload") if isinstance(perf_resp.get("payload"), dict) else {}
        return {
            "ok": True,
            "health": health,
            "status": payload,
            "patch": patch_payload,
            "perf": perf_payload,
        }

    def _proc() -> dict[str, Any]:
        return process_brief()

    def _req() -> dict[str, Any]:
        return requirements_unchecked(ws_path)

    def _git() -> dict[str, Any]:
        return git_brief(ws_path)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        fut_status = pool.submit(_fetch_status)
        fut_proc = pool.submit(_proc)
        fut_req = pool.submit(_req)
        fut_git = pool.submit(_git)
        status_bundle = fut_status.result()
        proc_bundle = fut_proc.result()
        req_bundle = fut_req.result()
        git_bundle = fut_git.result()

    remote = status_bundle.get("ok") is True
    compact_status = _safe_status_compact(status_bundle.get("status")) if remote else {
        "running": False, "pid": None, "started_at": None, "local_port": resolved_port,
        "pending_count": None, "bridge_connected": False, "overlay_connected": False,
        "queue_depth": None, "active_turn": False, "patch": {},
    }
    patch_status = status_bundle.get("patch") if isinstance(status_bundle.get("patch"), dict) else {}
    if not patch_status:
        patch_status = compact_status.get("patch") or {}
    ag_started = proc_bundle.get("ag_started_at")
    needs_restart = compute_needs_ag_restart(patch_status, ag_started)
    perf = status_bundle.get("perf") if isinstance(status_bundle.get("perf"), dict) else {}
    env_trace = str(os.environ.get("AG_PERF_TRACE") or "").strip() in ("1", "true", "on", "yes")
    snapshot: dict[str, Any] = {
        "schema": "ag_advisor_status_snapshot_v1",
        "ts": int(time.time()),
        "ok": True,
        "daemon": {
            "reachable": remote,
            "running": compact_status.get("running"),
            "pid": compact_status.get("pid"),
            "started_at": compact_status.get("started_at"),
            "perf_trace": bool(env_trace or perf.get("enabled")),
        },
        "conn": {
            "bridge_connected": compact_status.get("bridge_connected"),
            "overlay_connected": compact_status.get("overlay_connected"),
            "queue_depth": compact_status.get("queue_depth"),
            "active_turn": compact_status.get("active_turn"),
            "pending_count": compact_status.get("pending_count"),
        },
        "patch": {
            "state": patch_status.get("state") or compact_status.get("patch", {}).get("state"),
            "up_to_date": patch_status.get("up_to_date"),
            "patch_mtime": _parse_ts(
                patch_status.get("patch_mtime")
                or patch_status.get("patched_at")
                or patch_status.get("updated_at")
            ),
            "error": _trim_string(patch_status.get("last_error"), 80) or None,
        },
        "needs_ag_restart": needs_restart,
        "ag": {"started_at": ag_started},
        "cft": {
            "root_pid": proc_bundle.get("cft_root_pid"),
            "renderer_count": proc_bundle.get("renderer_count"),
            "flags": proc_bundle.get("cft_flags") or [],
            "flags_count": len(proc_bundle.get("cft_flags") or []),
        },
        "mem": {
            "top3": proc_bundle.get("top3") or [],
            "top_rss_mb": (proc_bundle.get("top3") or [{}])[0].get("rss_mb") if proc_bundle.get("top3") else None,
            "top_pid": (proc_bundle.get("top3") or [{}])[0].get("pid") if proc_bundle.get("top3") else None,
            "count": len(proc_bundle.get("top3") or []),
        },
        "git": {
            "ok": git_bundle.get("ok"),
            "head": git_bundle.get("head"),
            "branch": git_bundle.get("branch"),
            "modified": git_bundle.get("modified"),
            "untracked": git_bundle.get("untracked"),
            "total": git_bundle.get("total"),
        },
        "req": req_bundle,
    }
    return truncate_snapshot(snapshot, max_bytes=max_bytes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="R20 compact status snapshot (single-line JSON)")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--workspace", default=None)
    parser.add_argument("--max-bytes", type=int, default=2048)
    parser.add_argument("--out", default="", help="Optional file path (prints JSON to stdout by default)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    snap = collect_status_snapshot(
        config_path=args.config,
        port=args.port,
        max_bytes=max(256, int(args.max_bytes or 2048)),
        workspace=args.workspace,
    )
    line = compact_json_bytes(snap).decode("utf-8")
    if args.out:
        Path(args.out).write_text(line + "\n", encoding="utf-8")
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
