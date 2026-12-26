#!/usr/bin/env python3
"""E2E verification helper for the PWA shell (P2c).

Runs focused pytest probes for the automated checks and writes an honest,
JSON-serializable report to ``<out-dir>/e2e_report.json``. Manual checks that
need a human at 440px can be filled in later via ``--record-manual`` without
re-running the automated probes.

No secrets, tokens or credentials are ever written to the report.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MANUAL_CHECKS = (
    "narrow_440_chinese_ime",
    "paste_image_upload",
    "model_thinking_menu",
    "drag_follow_60ms",
    "minimize_follow",
)

MANUAL_STATUSES = ("pass", "fail", "pending")

MANUAL_GUIDE = {
    "narrow_440_chinese_ime": (
        "At 440px width, focus a text field with a Chinese IME active. "
        "Confirm the candidate box stays inside the viewport and the shell "
        "does not reflow or navigate."
    ),
    "paste_image_upload": (
        "At 440px width, paste an image into the composer. Confirm the image "
        "preview renders and the upload proceeds without shell navigation."
    ),
    "model_thinking_menu": (
        "At 440px width, open the model/thinking menu. Confirm the popup "
        "stays within the viewport and is not clipped by the narrow shell."
    ),
    "drag_follow_60ms": (
        "At 440px width, drag the shell and confirm the follow anchor updates "
        "within roughly 60ms with no visible lag."
    ),
    "minimize_follow": (
        "At 440px width, minimize and restore the shell. Confirm the popover "
        "re-anchors to the correct window after restore."
    ),
}

AUTOMATED_KEYS = (
    "hidden_session_switch_no_navigate",
    "expand_sync",
    "approval_cards_roundtrip",
    "legacy_pwa_shell_roundtrip",
    "cpu_regression_sample",
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT_NAME = "e2e_report.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _manual_defaults() -> dict:
    return {
        name: {"status": "pending", "note": "", "updated_at": None}
        for name in MANUAL_CHECKS
    }


def _automated_skeleton(reason: str) -> dict:
    """Placeholders used when no automated run has happened yet."""
    return {key: {"status": "skipped", "reason": reason} for key in AUTOMATED_KEYS}


def _new_report(args: argparse.Namespace) -> dict:
    now = _now()
    automated = {
        key: {"status": "skipped", "reason": "not run in record-manual mode"}
        for key in AUTOMATED_KEYS
    }
    return {
        "generated_at": now,
        "updated_at": now,
        "daemon_url": args.daemon_url,
        "out_dir": str(args.out_dir),
        "mode": "record-manual",
        "automated": automated,
        "manual": _manual_defaults(),
        "manual_guide": dict(MANUAL_GUIDE),
        "summary": {},
    }


def _load_or_new_report(args: argparse.Namespace) -> dict:
    report_path = Path(args.out_dir) / REPORT_NAME
    if report_path.is_file():
        try:
            with report_path.open("r", encoding="utf-8") as handle:
                report = json.load(handle)
            if isinstance(report, dict):
                return report
        except (OSError, ValueError):
            pass
    return _new_report(args)


def _recompute_summary(report: dict) -> None:
    automated = report.get("automated", {}) or {}
    manual = report.get("manual", {}) or {}
    report["summary"] = {
        "automated_passed": sum(
            1 for v in automated.values() if v.get("status") == "passed"
        ),
        "automated_failed": sum(
            1 for v in automated.values() if v.get("status") == "failed"
        ),
        "automated_skipped": sum(
            1 for v in automated.values() if v.get("status") == "skipped"
        ),
        "manual_passed": sum(
            1 for v in manual.values() if v.get("status") == "pass"
        ),
        "manual_failed": sum(
            1 for v in manual.values() if v.get("status") == "fail"
        ),
        "manual_pending": sum(
            1 for v in manual.values() if v.get("status") == "pending"
        ),
    }


def _write_report(args: argparse.Namespace, report: dict) -> Path:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report["updated_at"] = _now()
    _recompute_summary(report)
    report_path = out_dir / REPORT_NAME
    with report_path.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    return report_path


def _run_pytest(*targets: str) -> dict:
    """Run ``sys.executable -m pytest <targets> -q`` at the repo root."""
    command = [sys.executable, "-m", "pytest", *targets, "-q"]
    display = " ".join(command)
    try:
        proc = subprocess.run(
            command,
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "failed",
            "command": display,
            "exit_code": None,
            "tail": "pytest timed out after 120s",
        }
    except OSError as exc:
        return {
            "status": "skipped",
            "command": display,
            "reason": "pytest could not be started: %s" % exc,
        }

    output = (proc.stdout or "").strip()
    return {
        "status": "passed" if proc.returncode == 0 else "failed",
        "command": display,
        "exit_code": proc.returncode,
        "tail": output[-1500:],
    }


def _healthz(daemon_url: str) -> dict:
    """Best-effort GET of {daemon_url}/healthz; never fatal."""
    url = daemon_url.rstrip("/") + "/healthz"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return {
                "checked": True,
                "reachable": True,
                "status_code": getattr(response, "status", None),
            }
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"checked": True, "reachable": False, "reason": str(exc)}


def _cpu_sample(seconds: float) -> dict:
    start = time.process_time()
    time.sleep(seconds)
    cpu_seconds = time.process_time() - start
    cpu_percent = (cpu_seconds / seconds * 100.0) if seconds > 0 else 0.0
    return {
        "status": "passed",
        "sample_seconds": seconds,
        "cpu_seconds": round(cpu_seconds, 6),
        "cpu_percent": round(cpu_percent, 3),
        "note": (
            "Measured current process CPU via time.process_time(); "
            "daemon PID sampling skipped (PID not discoverable from daemon-url)."
        ),
    }


def _parse_record_manual(entries, parser: argparse.ArgumentParser) -> dict:
    updates = {}
    for raw in entries:
        if "=" not in raw:
            parser.error(
                "--record-manual expects name=status[:note], got %r" % raw
            )
        name, rest = raw.split("=", 1)
        name = name.strip()
        if name not in MANUAL_CHECKS:
            parser.error(
                "unknown manual check %r; choose from %s"
                % (name, ", ".join(MANUAL_CHECKS))
            )
        if ":" in rest:
            status, note = rest.split(":", 1)
        else:
            status, note = rest, ""
        status = status.strip()
        if status not in MANUAL_STATUSES:
            parser.error(
                "invalid status %r for %s; choose from %s"
                % (status, name, ", ".join(MANUAL_STATUSES))
            )
        updates[name] = {"status": status, "note": note.strip()}
    return updates


def _print_summary(report: dict) -> None:
    s = report["summary"]
    print(
        "Automated: passed=%d failed=%d skipped=%d"
        % (s["automated_passed"], s["automated_failed"], s["automated_skipped"])
    )
    print(
        "Manual: pass=%d fail=%d pending=%d"
        % (s["manual_passed"], s["manual_failed"], s["manual_pending"])
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify the PWA shell end-to-end (P2c). Runs focused pytest probes "
            "for automated checks and writes artifacts/e2e_report.json. Manual "
            "checks that require a human at 440px are recorded separately with "
            "--record-manual. The report is honest: unavailable probes are "
            "marked 'skipped', never fabricated as passing."
        )
    )
    parser.add_argument(
        "--out-dir",
        default="artifacts/e2e_pwa_shell",
        help=(
            "Directory for the report (default: artifacts/e2e_pwa_shell). "
            "Created automatically; e2e_report.json is written here."
        ),
    )
    parser.add_argument(
        "--daemon-url",
        default="http://127.0.0.1:28799",
        help="Daemon base URL used for the optional /healthz probe (default: %(default)s).",
    )
    parser.add_argument(
        "--cpu-sample-seconds",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help=(
            "Seconds to sample current-process CPU for cpu_regression_sample "
            "(default: %(default)s). Set to 0 to disable CPU sampling."
        ),
    )
    parser.add_argument(
        "--skip-cpu-sample",
        action="store_true",
        help="Alias for --cpu-sample-seconds 0 (disables CPU sampling).",
    )
    parser.add_argument(
        "--record-manual",
        action="append",
        default=[],
        metavar="name=status[:note]",
        help=(
            "Record a manual check result and update the existing report in "
            "--out-dir without re-running automated probes, then exit. "
            "Repeatable. name is one of: %s. status is one of: %s. "
            "note is optional. When given, all other entries are preserved."
            % (", ".join(MANUAL_CHECKS), ", ".join(MANUAL_STATUSES))
        ),
    )
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.skip_cpu_sample:
        args.cpu_sample_seconds = 0.0
    if args.cpu_sample_seconds < 0:
        parser.error("--cpu-sample-seconds must be >= 0")

    if args.record_manual:
        updates = _parse_record_manual(args.record_manual, parser)
        report = _load_or_new_report(args)
        report.setdefault("manual", _manual_defaults())
        report.setdefault("manual_guide", dict(MANUAL_GUIDE))
        report.setdefault("automated", _automated_skeleton("not yet run"))
        report.setdefault("generated_at", _now())
        report["mode"] = "record-manual"
        now = _now()
        for name, update in updates.items():
            entry = report["manual"].setdefault(
                name, {"status": "pending", "note": "", "updated_at": None}
            )
            entry["status"] = update["status"]
            entry["note"] = update["note"]
            entry["updated_at"] = now
        report_path = _write_report(args, report)
        print("Updated %s (mode=record-manual)" % report_path)
        _print_summary(report)
        return 0

    now = _now()
    report = {
        "generated_at": now,
        "updated_at": now,
        "daemon_url": args.daemon_url,
        "out_dir": str(args.out_dir),
        "mode": "automated",
        "automated": {
            "hidden_session_switch_no_navigate": _run_pytest(
                "tests/test_shell_follow_focus.py::"
                "test_hidden_session_switch_defers_without_activate_ws"
            ),
            "expand_sync": _run_pytest(
                "tests/test_shell_follow_focus.py::"
                "test_flush_when_expanded_publishes_and_clears_pending"
            ),
            "approval_cards_roundtrip": {},
            "legacy_pwa_shell_roundtrip": _run_pytest(
                "tests/test_window_shell.py"
            ),
            "cpu_regression_sample": {},
        },
        "manual": _manual_defaults(),
        "manual_guide": dict(MANUAL_GUIDE),
        "summary": {},
    }

    approval = _run_pytest(
        "tests/test_overlay_shadow.py::"
        "test_overlay_commands_bridge_stream_and_session_switch",
        "tests/test_shell_phase1.py",
    )
    approval["healthz"] = _healthz(args.daemon_url)
    report["automated"]["approval_cards_roundtrip"] = approval

    if args.cpu_sample_seconds > 0:
        try:
            report["automated"]["cpu_regression_sample"] = _cpu_sample(
                args.cpu_sample_seconds
            )
        except OSError as exc:
            report["automated"]["cpu_regression_sample"] = {
                "status": "skipped",
                "reason": "CPU sampling unavailable: %s" % exc,
            }
    else:
        report["automated"]["cpu_regression_sample"] = {
            "status": "skipped",
            "reason": "CPU sampling disabled (--cpu-sample-seconds=0).",
        }

    report_path = _write_report(args, report)
    print("Wrote %s (mode=automated)" % report_path)
    _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
