#!/usr/bin/env python3
"""Register/unregister the passive Windows scheduled task for overlay patch recovery.

The task runs ``scripts/patch_ag_workbench.py --auto-if-closed --quiet`` as the
current non-elevated user.  It never closes or restarts Antigravity; it only
patches after Antigravity has exited (or exits 0 silently while it is running).
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import tempfile
import xml.sax.saxutils as xml_escape
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

DEFAULT_TASK_NAME = "AgAdvisor-OverlayPatchCheck"
DEFAULT_INTERVAL_MINUTES = 30


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _default_python_executable() -> Path:
    candidate = Path(sys.executable)
    if os.name == "nt":
        pythonw = candidate.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return candidate


def _current_user_id() -> str:
    domain = os.environ.get("USERDOMAIN", "").strip()
    username = os.environ.get("USERNAME", "").strip() or getpass.getuser()
    if domain and username:
        return f"{domain}\\{username}"
    return username


def _build_arguments(script_path: Path, root: str | Path | None) -> str:
    args: list[str] = [str(script_path), "--auto-if-closed", "--quiet"]
    if root is not None and str(root).strip():
        args.extend(["--root", str(root)])
    return subprocess.list2cmdline(args)


def build_task_xml(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    script_path: str | Path | None = None,
    root: str | Path | None = None,
    python_executable: str | Path | None = None,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    working_directory: str | Path | None = None,
    user_id: str | None = None,
    start_boundary: str | None = None,
) -> str:
    project_root = _project_root()
    script = Path(script_path or (project_root / "scripts" / "patch_ag_workbench.py")).resolve()
    cwd = Path(working_directory or project_root).resolve()
    python_exe = Path(python_executable or _default_python_executable()).resolve()
    user = user_id or _current_user_id()
    interval = max(1, int(interval_minutes))
    start = start_boundary or (
        datetime.now().astimezone().replace(microsecond=0).isoformat()
    )
    arguments = _build_arguments(script, root)

    def esc(value: Any) -> str:
        return xml_escape.escape(str(value), {'"': "&quot;", "'": "&apos;"})

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{esc('Passive overlay patch recovery for Antigravity Advisor (' + task_name + '); never closes Antigravity.')}</Description>\n"
        "    <Author>Advisor</Author>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        f"      <UserId>{esc(user)}</UserId>\n"
        "      <Delay>PT15S</Delay>\n"
        "    </LogonTrigger>\n"
        "    <TimeTrigger>\n"
        "      <Repetition>\n"
        f"        <Interval>PT{interval}M</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
        "      </Repetition>\n"
        f"      <StartBoundary>{esc(start)}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </TimeTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{esc(user)}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{esc(python_exe)}</Command>\n"
        f"      <Arguments>{esc(arguments)}</Arguments>\n"
        f"      <WorkingDirectory>{esc(cwd)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _run_schtasks(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def install_patch_task(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    xml_text: str,
) -> subprocess.CompletedProcess[str]:
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-16",
            suffix=".xml",
            prefix="ag_advisor_task_",
            delete=False,
        ) as handle:
            handle.write(xml_text)
            temp_path = Path(handle.name)
        return _run_schtasks(
            ["/Create", "/TN", task_name, "/XML", str(temp_path), "/F"]
        )
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def remove_patch_task(*, task_name: str = DEFAULT_TASK_NAME) -> subprocess.CompletedProcess[str]:
    return _run_schtasks(["/Delete", "/TN", task_name, "/F"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="register_patch_task",
        description="Register the passive AgAdvisor overlay patch recovery task.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true", help="Register the scheduled task")
    group.add_argument("--remove", action="store_true", help="Unregister the scheduled task")
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the Task Scheduler XML without registering anything (default)",
    )
    parser.add_argument("--task-name", default=DEFAULT_TASK_NAME, help="Windows Task Scheduler name")
    parser.add_argument("--root", default=None, help="Optional Antigravity installation root")
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=DEFAULT_INTERVAL_MINUTES,
        help="Repetition interval for the TimeTrigger (default: 30 minutes)",
    )
    parser.add_argument(
        "--python",
        default=None,
        help="Python/pythonw executable used by the scheduled action",
    )
    parser.add_argument(
        "--script",
        default=None,
        help="Path to patch_ag_workbench.py (default: repository script)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    xml_text = build_task_xml(
        task_name=args.task_name,
        script_path=args.script,
        root=args.root,
        python_executable=args.python,
        interval_minutes=args.interval_minutes,
    )
    if args.remove:
        proc = remove_patch_task(task_name=args.task_name)
    elif args.install:
        proc = install_patch_task(task_name=args.task_name, xml_text=xml_text)
    else:
        print(xml_text)
        return 0
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
