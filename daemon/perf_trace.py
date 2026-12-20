"""Zero-overhead-when-off performance tracing for R1 MCP/overlay/loop-lag baseline."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

TRACE_ENV = "AG_PERF_TRACE"
TRACE_PATH_ENV = "AG_PERF_TRACE_PATH"
PAYLOAD_MAX_BYTES = 256 * 1024
POLL_INTERVAL_MIN_MS = 500.0
TIMEOUT_2S_MS = 2000.0
P95_LOOP_LAG_TARGET_MS = 20.0
HOOK_BLOCK_P95_TARGET_MS = 50.0


def perf_trace_enabled(env: Any = None) -> bool:
    mapping = os.environ if env is None else env
    try:
        raw = str(mapping.get(TRACE_ENV, "") or "").strip().lower()
    except Exception:
        return False
    return raw in ("1", "true", "yes", "on")


def perf_trace_path(home_dir: Any = None, env: Any = None) -> Path:
    mapping = os.environ if env is None else env
    try:
        override = str(mapping.get(TRACE_PATH_ENV, "") or "").strip()
    except Exception:
        override = ""
    if override:
        return Path(override).expanduser()
    if home_dir is not None:
        base = Path(home_dir).expanduser()
    else:
        try:
            home_env = str(mapping.get("AG_ADVISOR_HOME", "") or "").strip()
        except Exception:
            home_env = ""
        base = Path(home_env).expanduser() if home_env else (Path.home() / ".ag-advisor")
    return base / "perf_trace.jsonl"


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    ts_ms = record.get("ts_ms")
    if not isinstance(ts_ms, (int, float)):
        ts_ms = int(time.time() * 1000)
    out: dict[str, Any] = {
        "ts_ms": int(ts_ms),
        "layer": str(record.get("layer") or "unknown"),
        "op": str(record.get("op") or "unknown"),
        "duration_ms": round(float(record.get("duration_ms") or 0.0), 3),
        "loop_lag_ms": round(float(record.get("loop_lag_ms") or 0.0), 3),
        "payload_bytes": int(record.get("payload_bytes") or 0),
        "retry_count": int(record.get("retry_count") or 0),
        "timeout_2s_hit": bool(record.get("timeout_2s_hit", False)),
    }
    for key, value in record.items():
        if key not in out and key != "ts":
            out[key] = value
    return out


def audit_record(record: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if bool(record.get("timeout_2s_hit")):
        issues.append("timeout_2s_hit")
    duration_ms = float(record.get("duration_ms") or 0.0)
    if duration_ms >= TIMEOUT_2S_MS:
        issues.append("duration_over_2s")
    if int(record.get("payload_bytes") or 0) > PAYLOAD_MAX_BYTES:
        issues.append("payload_over_256kb")
    if int(record.get("retry_count") or 0) > 0:
        issues.append("retries_nonzero")
    interval = record.get("polling_interval_ms", record.get("interval_ms"))
    if interval is not None:
        try:
            if float(interval) < POLL_INTERVAL_MIN_MS:
                issues.append("polling_under_500ms")
        except Exception:
            pass
    return issues


def audit_trace_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for idx, record in enumerate(records or []):
        if not isinstance(record, dict):
            continue
        issues = audit_record(record)
        if issues:
            violations.append(
                {
                    "index": idx,
                    "ts_ms": record.get("ts_ms"),
                    "layer": record.get("layer"),
                    "op": record.get("op"),
                    "issues": issues,
                }
            )
    return violations


def read_trace_records(path: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        p = Path(path).expanduser()
        if not p.is_file():
            return records
        with open(p, "r", encoding="utf-8") as handle:
            for line in handle:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except Exception:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except Exception:
        return records
    return records


class PerfTracer:
    """Append-only JSONL tracer gated by AG_PERF_TRACE=1."""

    def __init__(self, home_dir: Any = None, *, env: Any = None) -> None:
        self.enabled = perf_trace_enabled(env)
        self.path = perf_trace_path(home_dir, env)
        self._lock = threading.Lock()
        self._latest_loop_lag_ms = 0.0
        self._max_loop_lag_ms = 0.0
        self._loop_lag_samples: deque[float] = deque(maxlen=1200)
        self._loop_task: Any = None
        self._loop: Any = None
        self._heartbeat_beats = 0
        self._records_written = 0
        self._recent_violations: deque[dict[str, Any]] = deque(maxlen=50)
        self._started_at_ms = int(time.time() * 1000)

    @property
    def latest_loop_lag_ms(self) -> float:
        return float(self._latest_loop_lag_ms)

    def note_loop_lag(self, lag_ms: float) -> None:
        try:
            value = max(0.0, float(lag_ms))
        except Exception:
            value = 0.0
        with self._lock:
            self._latest_loop_lag_ms = value
            if value > self._max_loop_lag_ms:
                self._max_loop_lag_ms = value
            self._loop_lag_samples.append(value)

    def record(
        self,
        layer: str,
        op: str,
        *,
        duration_ms: float = 0.0,
        loop_lag_ms: float | None = None,
        payload_bytes: int = 0,
        retry_count: int = 0,
        timeout_2s_hit: bool = False,
        ts_ms: int | None = None,
        **extra: Any,
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        raw = {
            "ts_ms": int(ts_ms) if ts_ms is not None else int(time.time() * 1000),
            "layer": layer,
            "op": op,
            "duration_ms": duration_ms,
            "loop_lag_ms": self._latest_loop_lag_ms if loop_lag_ms is None else loop_lag_ms,
            "payload_bytes": payload_bytes,
            "retry_count": retry_count,
            "timeout_2s_hit": timeout_2s_hit,
        }
        if extra:
            raw.update(extra)
        rec = normalize_record(raw)
        issues = audit_record(rec)
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line)
                self._records_written += 1
            except Exception:
                return rec
            if issues:
                self._recent_violations.append(
                    {
                        "ts_ms": rec["ts_ms"],
                        "layer": rec["layer"],
                        "op": rec["op"],
                        "issues": issues,
                    }
                )
        return rec

    async def _heartbeat_loop(self, interval_ms: float = 100.0) -> None:
        loop = asyncio.get_running_loop()
        interval_s = max(0.005, float(interval_ms) / 1000.0)
        expected = loop.time()
        while True:
            expected += interval_s
            delay = expected - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            now = loop.time()
            lag_ms = max(0.0, (now - expected) * 1000.0)
            self._heartbeat_beats += 1
            self.note_loop_lag(lag_ms)
            if self.enabled and (self._heartbeat_beats == 1 or self._heartbeat_beats % 10 == 0 or lag_ms >= 50.0):
                self.record(
                    "event_loop",
                    "heartbeat",
                    duration_ms=0.0,
                    loop_lag_ms=lag_ms,
                )
            if lag_ms > max(200.0, interval_ms * 2.0):
                expected = now

    def start_loop_heartbeat(self, loop: Any = None, interval_ms: float = 100.0) -> Any:
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return None
        self._loop = loop
        try:
            self._loop_task = loop.create_task(self._heartbeat_loop(interval_ms))
        except Exception:
            self._loop_task = None
        return self._loop_task

    def stop_loop_heartbeat(self) -> None:
        task = self._loop_task
        self._loop_task = None
        if task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass

    def summary(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._loop_lag_samples)

            def _pct(p: float) -> float:
                if not samples:
                    return 0.0
                idx = min(len(samples) - 1, max(0, int(round((len(samples) - 1) * p))))
                return round(float(samples[idx]), 3)

            return {
                "enabled": self.enabled,
                "trace_path": str(self.path),
                "pid": os.getpid(),
                "started_at_ms": self._started_at_ms,
                "records_written": self._records_written,
                "heartbeat_beats": self._heartbeat_beats,
                "latest_loop_lag_ms": round(float(self._latest_loop_lag_ms), 3),
                "max_loop_lag_ms": round(float(self._max_loop_lag_ms), 3),
                "p50_loop_lag_ms": _pct(0.5),
                "p95_loop_lag_ms": _pct(0.95),
                "recent_violations": list(self._recent_violations)[-20:],
            }
