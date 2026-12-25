"""R1 tests: perf trace gating/heartbeat, WS publish tracing, and perf_probe helpers."""

from __future__ import annotations

import asyncio
import json

import pytest

from daemon.main import _WsHub
from daemon.perf_trace import (
    PerfTracer,
    audit_record,
    audit_trace_records,
    perf_trace_enabled,
    read_trace_records,
)
from scripts import perf_probe


def test_perf_tracer_disabled_is_noop(tmp_path):
    tracer = PerfTracer(home_dir=tmp_path, env={})
    assert tracer.enabled is False
    assert tracer.record("hooks", "PreToolUse", duration_ms=12.0) is None
    assert not (tmp_path / "perf_trace.jsonl").exists()
    summary = tracer.summary()
    assert summary["enabled"] is False
    assert summary["records_written"] == 0


def test_perf_tracer_enabled_jsonl_fields_and_audits(tmp_path):
    tracer = PerfTracer(home_dir=tmp_path, env={"AG_PERF_TRACE": "1"})
    assert tracer.enabled is True
    rec = tracer.record(
        "hooks",
        "PreToolUse",
        duration_ms=12.5,
        payload_bytes=1024,
        retry_count=0,
        timeout_2s_hit=False,
        polling_interval_ms=600,
        task_id="t1",
    )
    assert rec is not None
    path = tmp_path / "perf_trace.jsonl"
    assert path.exists()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    row = lines[0]
    for field in (
        "ts_ms",
        "layer",
        "op",
        "duration_ms",
        "loop_lag_ms",
        "payload_bytes",
        "retry_count",
        "timeout_2s_hit",
    ):
        assert field in row
    assert row["layer"] == "hooks" and row["op"] == "PreToolUse"
    assert row["payload_bytes"] == 1024 and row["task_id"] == "t1"

    tracer.record("mcp", "big_payload", payload_bytes=300 * 1024)
    tracer.record("mcp", "slow_2s", duration_ms=2500.0, timeout_2s_hit=True, retry_count=1)
    tracer.record("mcp", "poll_fast", polling_interval_ms=100)
    records = read_trace_records(path)
    violations = audit_trace_records(records)
    issue_sets = [set(v["issues"]) for v in violations]
    assert any("payload_over_256kb" in s for s in issue_sets)
    assert any({"timeout_2s_hit", "duration_over_2s", "retries_nonzero"} <= s for s in issue_sets)
    assert any("polling_under_500ms" in s for s in issue_sets)
    assert "payload_over_256kb" in audit_record({"payload_bytes": 300 * 1024})
    summary = tracer.summary()
    assert summary["records_written"] == 4
    assert len(summary["recent_violations"]) >= 3


def test_perf_tracer_path_override(tmp_path):
    custom = tmp_path / "nested" / "trace.jsonl"
    tracer = PerfTracer(
        home_dir=tmp_path,
        env={"AG_PERF_TRACE": "true", "AG_PERF_TRACE_PATH": str(custom)},
    )
    assert tracer.path == custom
    tracer.record("daemon", "startup")
    assert custom.exists()
    assert perf_trace_enabled({"AG_PERF_TRACE": "on"}) is True
    assert perf_trace_enabled({"AG_PERF_TRACE": "0"}) is False


def test_perf_tracer_loop_heartbeat_records_lag(tmp_path):
    tracer = PerfTracer(home_dir=tmp_path, env={"AG_PERF_TRACE": "1"})

    async def _run():
        loop = asyncio.get_running_loop()
        task = tracer.start_loop_heartbeat(loop, interval_ms=10.0)
        await asyncio.sleep(0.06)
        tracer.stop_loop_heartbeat()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())
    summary = tracer.summary()
    assert summary["heartbeat_beats"] >= 2
    assert summary["latest_loop_lag_ms"] >= 0.0
    records = read_trace_records(tracer.path)
    assert any(r.get("layer") == "event_loop" and r.get("op") == "heartbeat" for r in records)


def test_ws_hub_publish_records_trace_only_when_enabled(tmp_path):
    disabled = _WsHub(perf_tracer=PerfTracer(home_dir=tmp_path / "off", env={}))
    disabled.publish({"type": "overlay_message", "message": {"text": "hi"}})
    assert not (tmp_path / "off" / "perf_trace.jsonl").exists()

    tracer = PerfTracer(home_dir=tmp_path / "on", env={"AG_PERF_TRACE": "1"})
    hub = _WsHub(perf_tracer=tracer)
    hub.publish({"type": "overlay_message", "message": {"text": "hello"}})
    records = read_trace_records(tracer.path)
    ws_records = [r for r in records if r.get("layer") == "ws" and r.get("op") == "publish"]
    assert len(ws_records) == 1
    assert ws_records[0]["payload_bytes"] > 0
    assert ws_records[0]["msg_type"] == "overlay_message"


def test_perf_probe_tier_matrix_and_selection():
    tiers = perf_probe.tier_definitions()
    assert [t["id"] for t in tiers] == ["A0", "A1", "A2", "A3", "A4", "A5"]
    assert tiers[0]["layers"] == ["advisor_daemon"]
    assert "isolated_chrome" in tiers[-1]["layers"]
    assert "browser_bridge" in tiers[-1]["layers"]
    assert perf_probe.parse_tier_selection("all") == ["A0", "A1", "A2", "A3", "A4", "A5"]
    assert perf_probe.parse_tier_selection("A1..A3") == ["A1", "A2", "A3"]
    assert perf_probe.parse_tier_selection("A5,A0") == ["A5", "A0"]
    with pytest.raises(ValueError):
        perf_probe.parse_tier_selection("A9")


def test_perf_probe_percentile_and_summaries():
    assert perf_probe.percentile([], 0.95) == 0.0
    assert perf_probe.percentile([10], 0.95) == 10.0
    assert perf_probe.percentile([1, 2, 3, 4], 0.95) == pytest.approx(3.85)

    proc = perf_probe.summarize_process_samples(
        [
            {"pid": 1, "name": "python.exe", "role": "daemon", "rss_mb": 100, "private_mb": 80, "cpu_percent": 1.0},
            {"pid": 1, "name": "python.exe", "role": "daemon", "rss_mb": 120, "private_mb": 90, "cpu_percent": 3.0},
            {"pid": 2, "name": "chrome.exe", "role": "renderer", "rss_mb": 200, "private_mb": 150, "cpu_percent": 2.0},
        ]
    )
    assert proc["process_count"] == 2
    assert proc["renderer_count"] == 1
    assert proc["total_avg_rss_mb"] == 310.0
    assert proc["total_avg_cpu_percent"] == 4.0

    trace = perf_probe.summarize_trace_records(
        [
            {"ts_ms": 1, "layer": "event_loop", "op": "heartbeat", "loop_lag_ms": 10.0, "duration_ms": 0},
            {"ts_ms": 2, "layer": "event_loop", "op": "heartbeat", "loop_lag_ms": 12.0, "duration_ms": 0},
            {"ts_ms": 3, "layer": "hooks", "op": "PreToolUse", "duration_ms": 30.0},
            {"ts_ms": 4, "layer": "ws", "op": "publish", "duration_ms": 0.5, "payload_bytes": 120},
        ]
    )
    assert trace["total_records"] == 4
    assert trace["loop_lag_p95_ms"] == pytest.approx(11.9)
    assert trace["hook_block_p95_ms"] == pytest.approx(30.0)
    assert trace["ws_publish_count"] == 1
    assert trace["ws_publish_payload_bytes_max"] == 120


def test_perf_probe_acceptance_evaluation():
    records = [
        {"ts_ms": 1, "layer": "event_loop", "op": "heartbeat", "loop_lag_ms": 8.0, "duration_ms": 0},
        {"ts_ms": 2, "layer": "hooks", "op": "PreToolUse", "duration_ms": 25.0},
        {"ts_ms": 3, "layer": "ws", "op": "publish", "duration_ms": 0.2, "payload_bytes": 64},
    ]
    phases = [
        {
            "tier": "A0",
            "phase": "idle",
            "trace": {"ws_msgs_per_s": 0.2},
            "processes": {"total_avg_cpu_percent": 1.0},
        },
        {
            "tier": "A5",
            "phase": "idle",
            "trace": {"ws_msgs_per_s": 0.4},
            "processes": {"total_avg_cpu_percent": 2.5},
        },
    ]
    summary = perf_probe.build_summary([5.0, 8.0], records, [], phases)
    acc = summary["acceptance"]
    assert acc["loop_lag_p95_pass"] is True
    assert acc["hook_block_p95_pass"] is True
    assert acc["timeout_or_retry_pass"] is True
    assert acc["ws_idle_pass"] is True
    assert acc["a5_vs_a0_idle_cpu_delta_pct"] == pytest.approx(1.5)
    assert acc["a5_vs_a0_idle_cpu_pass"] is True

    bad_records = records + [
        {"ts_ms": 4, "layer": "mcp", "op": "call", "duration_ms": 2100.0, "timeout_2s_hit": True},
        {"ts_ms": 5, "layer": "ws", "op": "publish", "duration_ms": 0.2, "payload_bytes": 300 * 1024},
    ]
    bad_summary = perf_probe.build_summary([5.0], bad_records, [], phases)
    assert bad_summary["acceptance"]["timeout_or_retry_pass"] is False
    assert len(bad_summary["audit_violations"]) >= 2


def test_perf_probe_describe_cli(capsys):
    rc = perf_probe.main(["--describe"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema"] == "ag_advisor_perf_tier_matrix_v1"
    assert len(data["tiers"]) == 6
    assert data["acceptance_targets"]["loop_lag_p95_ms_lt"] == 20.0
