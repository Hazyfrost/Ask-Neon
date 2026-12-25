from __future__ import annotations

from pathlib import Path

from test_r15_loop_mvp import (
    _make_order,
    _phase,
    _phase_by_id,
    _setup_approved_loop,
    _stage_and_run,
    r15_daemon,
)


def test_mode_a_phase_metrics_capture_l2_verify_duration(tmp_path: Path) -> None:
    with r15_daemon(tmp_path) as env:
        loop_id, approved = _setup_approved_loop(
            env,
            [_phase(1, "Add helper", ["app.py"])],
        )
        p1 = approved["phases"][0]["phase_id"]
        order = _make_order(
            ["app.py"],
            [
                {
                    "op": "replace_exact",
                    "file": "app.py",
                    "expected_file_sha256": __import__("hashlib").sha256(
                        (env.ws / "app.py").read_bytes()
                    ).hexdigest(),
                    "old_text": "def add(a, b):\n    return a + b\n",
                    "new_text": "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                }
            ],
            verify_cmds=[{"cmd_id": "python_syntax", "args": ["app.py"]}],
        )
        order_id, phase_row, _state = _stage_and_run(env, loop_id, p1, order)
        assert phase_row["state"] == "TESTS_PASSED"
        assert _phase_by_id(env.orch.get_loop_state(loop_id), p1)["state"] == "TESTS_PASSED"

        metrics = env.orch.get_loop_metrics(loop_id)
        assert metrics["ok"] is True
        summary = metrics["summary"]
        assert summary["row_count"] == 1
        assert summary["verify_ms"] > 0
        assert summary["total_timed_ms"] == (
            summary["seed_ms"]
            + summary["exec_ms"]
            + summary["verify_ms"]
            + summary["diff_gate_ms"]
        )
        phase_metric = (metrics.get("by_phase") or [])[0]
        assert phase_metric["phase_id"] == p1
        assert phase_metric["verify_ms"] > 0

        events = env.orch.list_loop_events(loop_id)
        event_types = {str(e.get("event_type") or "") for e in events.get("events") or []}
        assert "loop_order_staged" in event_types
        assert "loop_report_ready" in event_types
        assert "phase_accepted" not in event_types
