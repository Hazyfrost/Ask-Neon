"""R20: perf probe credibility gate, CPU delta sampler, hook probe, R9/R10 targets."""
from __future__ import annotations

import subprocess
import sys

from scripts import perf_probe


def test_credibility_gate_never_passes_on_zero_cpu_or_missing_hooks():
    phases = [
        {
            "tier": "A0",
            "phase": "idle",
            "processes": {"process_count": 1, "total_avg_cpu_percent": 0.0},
        },
        {
            "tier": "A5",
            "phase": "idle",
            "processes": {"process_count": 2, "total_avg_cpu_percent": 0.0},
        },
    ]
    summary = {"trace": {"hook_block_count": 0, "hook_block_p95_ms": None}, "layer_meta": {
        "mode": "tier_observation", "layer_toggled": False, "delta_comparable": False,
    }}
    acceptance = {"loop_lag_p95_pass": True, "hook_block_p95_pass": True}
    gate = perf_probe.evaluate_credibility_gate(summary, phases, acceptance)
    assert gate["conclusion"] == "INCONCLUSIVE"
    assert gate["cpu_all_zero"] is True
    assert gate["hook_block_null"] is True
    assert "delta_not_comparable" in gate["reasons"]
    assert "layer_not_toggled" in gate["reasons"]
    assert gate["forced_non_pass"] is True

    # Missing hooks but comparable delta -> WARN, never PASS.
    phases_ok = [
        {"tier": "A0", "phase": "idle", "processes": {"process_count": 1, "total_avg_cpu_percent": 1.0}},
        {"tier": "A5", "phase": "idle", "processes": {"process_count": 2, "total_avg_cpu_percent": 2.0}},
    ]
    summary2 = {"trace": {"hook_block_count": 0, "hook_block_p95_ms": None}, "layer_meta": {
        "mode": "tier_observation", "layer_toggled": True, "delta_comparable": True,
    }}
    gate2 = perf_probe.evaluate_credibility_gate(summary2, phases_ok, acceptance)
    assert gate2["conclusion"] == "WARN"
    assert gate2["forced_non_pass"] is True

    # All evidence good -> PASS.
    summary3 = {
        "trace": {"hook_block_count": 2, "hook_block_p95_ms": 20.0},
        "layer_meta": {"mode": "tier_observation", "layer_toggled": True, "delta_comparable": True},
    }
    gate3 = perf_probe.evaluate_credibility_gate(summary3, phases_ok, acceptance)
    assert gate3["conclusion"] == "PASS"
    assert gate3["reasons"] == []


def test_acceptance_marks_zero_cpu_and_untoggled_delta_inconclusive():
    records = [
        {"ts_ms": 1, "layer": "event_loop", "op": "heartbeat", "loop_lag_ms": 8.0, "duration_ms": 0},
        {"ts_ms": 2, "layer": "hooks", "op": "PreToolUse", "duration_ms": 25.0},
    ]
    phases = [
        {"tier": "A0", "phase": "idle", "processes": {"process_count": 1, "total_avg_cpu_percent": 0.0}},
        {"tier": "A5", "phase": "idle", "processes": {"process_count": 2, "total_avg_cpu_percent": 0.0}},
    ]
    summary = perf_probe.build_summary([5.0], records, [], phases)
    acc = summary["acceptance"]
    assert acc["a5_vs_a0_idle_cpu_pass"] is None
    assert acc["a5_vs_a0_idle_cpu_delta_pct"] is None
    assert acc["a5_vs_a0_idle_cpu_delta_conclusion"] == "INCONCLUSIVE/N/A"
    assert acc["credibility_gate"]["conclusion"] == "INCONCLUSIVE"
    assert acc["credibility_gate"]["forced_non_pass"] is True


def test_cpu_delta_sampler_handles_missing_process():
    sampler = perf_probe.CpuDeltaSampler()
    assert isinstance(sampler, perf_probe.CpuDeltaSampler)
    # Warmup/sample with nonexistent pid should not raise.
    ready = sampler.warmup([99999999])
    assert isinstance(ready, list)
    assert sampler.sample(99999999) is None


def test_run_hook_forwarder_probe_missing_node_returns_error(tmp_path):
    script = tmp_path / "x.mjs"
    script.write_text("console.log('ok')", encoding="utf-8")
    out = perf_probe.run_hook_forwarder_probe(
        iterations=1, timeout_s=0.5, node_exe="definitely-not-a-real-node-exe", script_path=script
    )
    assert out["ok"] is False
    assert out["errors"]
    assert out["hook_block_p95_ms"] is None


def test_run_hook_forwarder_probe_negative_timeout_and_real_node(tmp_path):
    script = tmp_path / "hook.mjs"
    script.write_text("process.stdin.resume(); process.stdin.on('end', () => { console.log('{\"ok\":true}'); });", encoding="utf-8")
    # If node exists, run real probe; otherwise only check missing-node path above.
    try:
        r = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=5)
        has_node = r.returncode == 0
    except Exception:
        has_node = False
    if not has_node:
        return
    out = perf_probe.run_hook_forwarder_probe(
        iterations=2, timeout_s=2.0, negative_timeout_s=0.05, node_exe="node", script_path=script
    )
    assert out["ok"] is True
    assert out["count"] == 2
    assert out["hook_block_p50_ms"] is not None
    assert out["negative_probe"]["timeout_s"] == 0.05


def test_evaluate_r9_r10_targets_bounds():
    good = perf_probe.evaluate_r9_r10_targets(
        {"process_count": 8, "renderer_count": 2, "total_rss_mb": 1400.0, "total_private_mb": 720.0}
    )
    assert good["ok"] is True
    assert all(good["checks"].values())
    assert good["target_calibration"]["legacy_targets"]["rss_mb_max"] == 600.0
    bad = perf_probe.evaluate_r9_r10_targets(
        {"process_count": 9, "renderer_count": 3, "total_rss_mb": 1400.1, "total_private_mb": 720.1}
    )
    assert bad["ok"] is False
    assert all(not v for v in bad["checks"].values())
    missing = perf_probe.evaluate_r9_r10_targets({})
    assert missing["ok"] is False


def test_perf_probe_cli_flags_and_diff_check_import():
    parser = perf_probe.build_parser()
    args = parser.parse_args(["--cpu-warmup-s", "0.2", "--no-real-probes", "--tier-toggle-verified"])
    assert args.cpu_warmup_s == 0.2
    assert args.no_real_probes is True
    assert args.tier_toggle_verified is True
    assert sys.executable


def test_run_stdio_mcp_probe_fake_server_roundtrip(tmp_path):
    fake = tmp_path / "fake_mcp.py"
    fake.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    try:\n"
        "        req = json.loads(line)\n"
        "    except Exception:\n"
        "        continue\n"
        "    mid = req.get('id')\n"
        "    method = req.get('method')\n"
        "    if method == 'initialize':\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'serverInfo': {'name': 'fake', 'version': '1'}}}\n"
        "    elif method == 'tools/list':\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'advisor_app_action'}]}}\n"
        "    elif method == 'tools/call':\n"
        "        args = (req.get('params') or {}).get('arguments') or {}\n"
        "        out = {'jsonrpc': '2.0', 'id': mid, 'result': {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'action': args.get('action')})}]}}\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps(out), flush=True)\n",
        encoding="utf-8",
    )
    out = perf_probe.run_stdio_mcp_probe(
        timeout_s=5.0,
        python_exe=sys.executable,
        script_path=fake,
        tool_name="advisor_app_action",
        tool_arguments={"action": "snapshot"},
    )
    assert out["ok"] is True
    assert out["initialized"] is True
    assert out["tool_call_ok"] is True
    assert out["tools_count"] == 1
    assert out["tool_exposed"] is True
    assert out["errors"] == []


def test_run_stdio_mcp_probe_missing_script(tmp_path):
    out = perf_probe.run_stdio_mcp_probe(script_path=tmp_path / "missing.py")
    assert out["ok"] is False
    assert out["skipped"] is True
    assert out["error"] == "STDIO_MCP_SERVER_NOT_FOUND"


def test_run_remote_mcp_probe_auth_required_without_token(monkeypatch):
    import urllib.error

    def fake_urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(perf_probe.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("AG_PERF_REMOTE_MCP_TOKEN", raising=False)
    out = perf_probe.run_remote_mcp_probe(remote_port=29999)
    assert out["reachable"] is True
    assert out["status_code"] == 401
    assert out["auth_required"] is True
    assert out["ok"] is False
    assert out["skipped"] == "oauth_token_required"
    assert out["tool_call_ok"] is False


def test_run_probe_merges_real_hook_probe_and_keeps_unverified_delta_inconclusive(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(perf_probe, "discover_targets", lambda daemon_pid=0: {"all_pids": [], "pid_meta": {}})
    monkeypatch.setattr(perf_probe, "_obtain_local_token", lambda base_url: None)
    monkeypatch.setattr(perf_probe, "read_trace_records", lambda path: [])

    def fake_http(url, headers=None, timeout=2.0):
        payload = {"bridge_connected": True, "overlay_connected": True, "remote_port": 28800}
        return {"ok": True, "status": 200, "duration_ms": 1.0, "payload": payload}

    monkeypatch.setattr(perf_probe, "_http_json", fake_http)
    monkeypatch.setattr(
        perf_probe,
        "run_hook_forwarder_probe",
        lambda iterations=5: {
            "ok": True,
            "count": 5,
            "hook_block_p50_ms": 20.0,
            "hook_block_p95_ms": 30.0,
            "errors": [],
        },
    )
    monkeypatch.setattr(
        perf_probe,
        "run_stdio_mcp_probe",
        lambda timeout_s=8.0: {"ok": True, "kind": "stdio_mcp", "tool_call_ok": True, "errors": []},
    )
    monkeypatch.setattr(
        perf_probe,
        "run_remote_mcp_probe",
        lambda timeout_s=2.0: {
            "ok": False,
            "kind": "remote_mcp",
            "reachable": True,
            "status_code": 401,
            "skipped": "oauth_token_required",
            "errors": [],
        },
    )
    args = perf_probe.build_parser().parse_args(
        [
            "--matrix",
            "A0,A5",
            "--rounds",
            "1",
            "--idle-seconds",
            "0",
            "--active-seconds",
            "0",
            "--no-process-sample",
            "--out",
            str(tmp_path / "probe.json"),
        ]
    )
    report = perf_probe.run_probe(args)
    trace = report["summary"]["trace"]
    assert trace["hook_block_source"] == "real_hook_forwarder_probe"
    assert trace["hook_block_count"] == 5
    assert report["summary"]["acceptance"]["hook_block_p95_pass"] is True
    assert report["layer_meta"]["layer_toggled"] is False
    assert report["layer_meta"]["delta_comparable"] is False
    assert report["summary"]["acceptance"]["credibility_gate"]["conclusion"] == "INCONCLUSIVE"
    assert report["online_connections"]["bridge_connected"] is True
    assert report["online_connections"]["overlay_connected"] is True
