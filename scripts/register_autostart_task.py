#!/usr/bin/env python3
"""Register/unregister the hidden Windows task that keeps Advisor running.

The task starts the resident guardian at logon (and retries every 15 minutes
as a self-heal trigger; single-instance IgnoreNew prevents duplicates).  The
guardian only manages the Advisor daemon and legacy floating orb; it never
closes or restarts Antigravity.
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

DEFAULT_TASK_NAME = "AgAdvisor-AutoStart"
DEFAULT_INTERVAL_SECONDS = 4.0
DEFAULT_SELF_HEAL_MINUTES = 15
DEFAULT_LOGON_DELAY_SECONDS = 5


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _default_pythonw() -> Path:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() != "pythonw.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
    return exe


def _current_user_id() -> str:
    domain = os.environ.get("USERDOMAIN", "").strip()
    username = os.environ.get("USERNAME", "").strip() or getpass.getuser()
    if domain and username:
        return f"{domain}\\{username}"
    return username


def resolve_runtime_path() -> Path:
    override = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    home = os.environ.get("AG_ADVISOR_HOME")
    if home and home.strip():
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def build_task_arguments(
    *,
    script_path: Path,
    config_path: Path,
    runtime_path: Path,
    interval_seconds: float,
) -> str:
    return subprocess.list2cmdline(
        [
            str(script_path),
            "--guardian",
            "--config",
            str(config_path),
            "--runtime",
            str(runtime_path),
            "--interval",
            f"{float(interval_seconds):g}",
        ]
    )


def build_task_xml(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    script_path: str | Path | None = None,
    config_path: str | Path | None = None,
    runtime_path: str | Path | None = None,
    python_executable: str | Path | None = None,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    self_heal_minutes: int = DEFAULT_SELF_HEAL_MINUTES,
    logon_delay_seconds: int = DEFAULT_LOGON_DELAY_SECONDS,
    working_directory: str | Path | None = None,
    user_id: str | None = None,
    start_boundary: str | None = None,
) -> str:
    root = _project_root()
    script = Path(script_path or (root / "scripts" / "advisor_autostart.py")).resolve()
    config = Path(config_path or (root / "config.json")).expanduser().resolve()
    runtime = Path(runtime_path or resolve_runtime_path()).expanduser().resolve()
    cwd = Path(working_directory or root).resolve()
    python_exe = Path(python_executable or _default_pythonw()).resolve()
    user = user_id or _current_user_id()
    interval = max(1, int(self_heal_minutes))
    delay = max(0, int(logon_delay_seconds))
    start = start_boundary or datetime.now().astimezone().replace(microsecond=0).isoformat()
    arguments = build_task_arguments(
        script_path=script,
        config_path=config,
        runtime_path=runtime,
        interval_seconds=interval_seconds,
    )

    def esc(value: Any) -> str:
        return xml_escape.escape(str(value), {'"': "&quot;", "'": "&apos;"})

    delay_xml = f"      <Delay>PT{delay}S</Delay>\n" if delay > 0 else ""
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{esc('Hidden resident guardian for Gemini Advisor (' + task_name + '): keeps the local daemon and floating orb running alongside Antigravity; never closes Antigravity.')}</Description>\n"
        "    <Author>Advisor</Author>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        f"      <UserId>{esc(user)}</UserId>\n"
        f"{delay_xml}"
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
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "    <RestartOnFailure>\n"
        "      <Interval>PT1M</Interval>\n"
        "      <Count>3</Count>\n"
        "    </RestartOnFailure>\n"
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


def install_autostart_task(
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
            prefix="ag_advisor_autostart_",
            delete=False,
        ) as handle:
            handle.write(xml_text)
            temp_path = Path(handle.name)
        return _run_schtasks(["/Create", "/TN", task_name, "/XML", str(temp_path), "/F"])
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def remove_autostart_task(*, task_name: str = DEFAULT_TASK_NAME) -> subprocess.CompletedProcess[str]:
    return _run_schtasks(["/Delete", "/TN", task_name, "/F"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="register_autostart_task",
        description="Register the hidden Gemini Advisor autostart/keepalive scheduled task.",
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
    parser.add_argument("--config", default=None, help="Path to Advisor config.json")
    parser.add_argument("--runtime", default=None, help="Optional runtime.json override")
    parser.add_argument(
        "--python",
        default=None,
        help="Python executable used by the scheduled action (default: pythonw.exe)",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Guardian polling interval in seconds (default: 4)",
    )
    parser.add_argument(
        "--self-heal-minutes",
        type=int,
        default=DEFAULT_SELF_HEAL_MINUTES,
        help="TimeTrigger repetition interval in minutes (default: 15)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    xml_text = build_task_xml(
        task_name=args.task_name,
        config_path=args.config,
        runtime_path=args.runtime,
        python_executable=args.python,
        interval_seconds=args.interval_seconds,
        self_heal_minutes=args.self_heal_minutes,
    )
    if args.remove:
        proc = remove_autostart_task(task_name=args.task_name)
    elif args.install:
        proc = install_autostart_task(task_name=args.task_name, xml_text=xml_text)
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
