#!/usr/bin/env python3
"""R36 Ask-Neon wrapper CLI: file-backed handoff, atomic tickets, lint and progress.

Examples:
    python scripts/ask_neon.py prompt --mode plan --task "拆分 R38 实现"
    python scripts/ask_neon.py handoff --mode plan --input reply.md --workspace .
    python scripts/ask_neon.py tickets --input reply.md --workspace .
    python scripts/ask_neon.py lint .agent/tasks/01-foo.md
    python scripts/ask_neon.py progress --workspace . --goal "R38" --ticket-id 01-foo --status in_progress --next-ticket .agent/tasks/02-bar.md
    python scripts/ask_neon.py resume --workspace .
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.ask_neon import (  # noqa: E402
    DEFAULT_MAX_RECEIPT_TOKENS,
    HandoffError,
    TicketValidationError,
    build_prompt,
    handoff_raw_reply,
    lint_ticket_file,
    parse_atomic_tickets,
    resume_from_progress,
    validate_plan_output,
    write_atomic_tickets,
    write_progress,
)


def _read_text_arg(text: str | None, input_path: str | None) -> str:
    if input_path:
        path = Path(input_path).expanduser()
        if not path.is_file():
            raise HandoffError("INPUT_NOT_FOUND", f"input file not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")
    if text is not None:
        return text
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _cmd_prompt(args: argparse.Namespace) -> int:
    prompt = build_prompt(
        args.mode,
        args.task,
        error=args.error,
        snippet=args.snippet,
        context=args.context,
        workspace=getattr(args, "workspace", "."),
        include_project_context=not bool(getattr(args, "no_project_context", False)),
    )
    print(prompt, end="")
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    raw = _read_text_arg(args.text, args.input)
    result = handoff_raw_reply(
        raw,
        workspace=args.workspace,
        mode=args.mode,
        max_tokens=args.max_tokens,
        plan_path=args.plan_path,
        topic=args.topic,
        expected_sha256=args.expected_sha256,
        full=args.full,
        session_id=args.session_id,
        turn_id=args.turn_id,
        strict_tickets=args.strict_tickets,
    )
    _emit(result)
    return 0


def _cmd_tickets(args: argparse.Namespace) -> int:
    if args.file and not args.text and not args.input:
        raw = ""
    else:
        raw = _read_text_arg(args.text, args.input)
    if args.file and not raw:
        p = Path(args.file).expanduser()
        if not p.is_file():
            raise HandoffError("INPUT_NOT_FOUND", f"plan file not found: {p}")
        raw = p.read_text(encoding="utf-8", errors="replace")
    complex_hint = True if args.complex else (False if args.simple else None)
    parsed = parse_atomic_tickets(raw)
    validation = validate_plan_output(raw, tickets=parsed, complex_hint=complex_hint)
    written: list[str] = []
    if validation["ok"] and not args.dry_run:
        written = write_atomic_tickets(
            raw, args.workspace, tickets=parsed, validate=False
        )
    out = {
        "ok": validation["ok"],
        "mode": "tickets",
        "dry_run": bool(args.dry_run),
        "complex": validation["complex"],
        "ticket_count": validation["ticket_count"],
        "tickets": [
            {
                "order_id": t.get("order_id"),
                "title": t.get("title"),
                "allowed_files": t.get("allowed_files"),
                "verify_cmd": t.get("verify_cmd"),
                "max_lines": t.get("max_lines"),
            }
            for t in parsed
        ],
        "written": written,
        "errors": validation["errors"],
        "warnings": validation["warnings"],
    }
    _emit(out)
    return 0 if validation["ok"] else 1


def _cmd_lint(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser()
    complex_hint = True if args.complex else (False if args.simple else None)
    if target.is_dir():
        files = sorted(target.glob("*.md"))
        results = [
            lint_ticket_file(p, complex_hint=False if complex_hint is None else complex_hint)
            for p in files
        ]
        ok = bool(results) and all(item.get("ok") for item in results)
        out = {
            "ok": ok,
            "mode": "lint",
            "path": str(target),
            "files": results,
            "ticket_count": len(results),
            "errors": [
                {**err, "path": item.get("path")}
                for item in results
                for err in item.get("errors", [])
            ],
        }
        _emit(out)
        return 0 if ok else 1
    result = lint_ticket_file(target, complex_hint=complex_hint)
    result["mode"] = "lint"
    _emit(result)
    return 0 if result.get("ok") else 1


def _cmd_progress(args: argparse.Namespace) -> int:
    changed = None
    if args.changed_files is not None:
        changed = [part.strip() for part in args.changed_files.split(",") if part.strip()]
    result = write_progress(
        args.workspace,
        goal=args.goal,
        ticket_id=args.ticket_id,
        status=args.status,
        changed_files=changed,
        commit=args.commit,
        verify_cmd=args.verify_cmd,
        verify_result=args.verify_result,
        blockers=args.blockers,
        next_ticket=args.next_ticket,
        notes=args.notes,
    )
    _emit(result)
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    result = resume_from_progress(args.workspace)
    if args.json:
        _emit(result)
    else:
        print(result.get("resume_prompt") or json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def _cmd_run(args: argparse.Namespace) -> int:
    prompt = build_prompt(
        args.mode,
        args.task,
        error=args.error,
        snippet=args.snippet,
        context=args.context,
        workspace=args.workspace,
        include_project_context=not bool(getattr(args, "no_project_context", False)),
    )
    if args.print_prompt:
        _emit({"ok": True, "mode": args.mode, "prompt": prompt, "tokens": len(prompt) // 4})
        return 0
    runner = args.runner_cmd or os.environ.get("ASK_NEON_CMD", "")
    if not runner.strip():
        raise HandoffError(
            "RUNNER_NOT_CONFIGURED",
            "pass --runner-cmd or set ASK_NEON_CMD to the Ask-Neon command "
            "(or use --print-prompt to preview the auto-injected prompt)",
        )
    try:
        proc = subprocess.run(
            runner,
            shell=True,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise HandoffError("RUNNER_TIMEOUT", f"Ask-Neon runner timed out after {args.timeout}s") from exc
    if proc.returncode != 0:
        raise HandoffError(
            "RUNNER_FAILED",
            f"Ask-Neon runner exited with code {proc.returncode}",
            stderr_tail=(proc.stderr or "")[-300:],
        )
    result = handoff_raw_reply(
        proc.stdout,
        workspace=args.workspace,
        mode=args.mode,
        max_tokens=args.max_tokens,
        plan_path=args.plan_path,
        topic=args.topic,
        expected_sha256=args.expected_sha256,
        full=args.full,
        strict_tickets=args.strict_tickets,
    )
    _emit(result)
    return 0


def _cmd_memory_import(args: argparse.Namespace) -> int:
    from daemon.config import AdvisorConfig, compute_workspace_id
    from daemon.db import Database
    from daemon.session_memory import SessionMemoryError, SessionMemoryService

    workspace = Path(args.workspace).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    cfg_values: dict[str, Any] = {
        "allowed_workspaces": [str(workspace)],
        "r43_session_memory_enabled": True,
    }
    if args.db:
        cfg_values["db_path"] = str(Path(args.db).expanduser().resolve())
    cfg = AdvisorConfig.model_validate(cfg_values)
    db = Database(cfg.db_path)
    try:
        svc = SessionMemoryService(
            db,
            workspace,
            workspace_id=compute_workspace_id(str(workspace)),
            config=cfg,
        )
        result = svc.import_legacy_plans()
    except SessionMemoryError as exc:
        _emit({"ok": False, "error": exc.code, "message": str(exc)})
        return 2
    finally:
        try:
            db.close()
        except Exception:
            pass
    _emit(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="R36 Ask-Neon file-backed handoff, atomic tickets and progress CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prompt = sub.add_parser("prompt", help="Render a plan/debug/review prompt template.")
    p_prompt.add_argument("--mode", default="plan", choices=["plan", "debug", "review"])
    p_prompt.add_argument("--task", default="")
    p_prompt.add_argument("--error", default="")
    p_prompt.add_argument("--snippet", default="")
    p_prompt.add_argument("--context", default="")
    p_prompt.add_argument("--workspace", default=".")
    p_prompt.add_argument(
        "--no-project-context",
        dest="no_project_context",
        action="store_true",
        help="Do not auto-inject docs/planning/* project fact-base docs.",
    )
    p_prompt.set_defaults(func=_cmd_prompt)

    p_handoff = sub.add_parser("handoff", help="Write full reply to .agent/plans and print compact receipt.")
    p_handoff.add_argument("--mode", default="plan", choices=["plan", "debug", "review"])
    p_handoff.add_argument("--workspace", default=".")
    p_handoff.add_argument("--input", help="Raw reply file (defaults to stdin when piped).")
    p_handoff.add_argument("--text", help="Raw reply text.")
    p_handoff.add_argument("--plan-path", dest="plan_path", default=None)
    p_handoff.add_argument("--topic", default=None, help="Stable topic name for .agent/plans/plan-<topic>.md")
    p_handoff.add_argument("--expected-sha256", dest="expected_sha256", default=None, help="Optimistic lock for overwriting an existing plan/topic file")
    p_handoff.add_argument("--max-tokens", dest="max_tokens", type=int, default=DEFAULT_MAX_RECEIPT_TOKENS)
    p_handoff.add_argument("--full", action="store_true", help="Explicitly inline full redacted text.")
    p_handoff.add_argument("--session-id", default=None)
    p_handoff.add_argument("--turn-id", default=None)
    p_handoff.add_argument("--strict-tickets", action="store_true")
    p_handoff.set_defaults(func=_cmd_handoff)

    p_tickets = sub.add_parser("tickets", help="Validate plan and write .agent/tasks/NN-slug.md tickets.")
    p_tickets.add_argument("file", nargs="?", help="Plan markdown file.")
    p_tickets.add_argument("--workspace", default=".")
    p_tickets.add_argument("--input", help="Plan file path.")
    p_tickets.add_argument("--text", help="Plan markdown text.")
    p_tickets.add_argument("--dry-run", action="store_true")
    p_tickets.add_argument("--complex", action="store_true")
    p_tickets.add_argument("--simple", action="store_true")
    p_tickets.set_defaults(func=_cmd_tickets)

    p_lint = sub.add_parser("lint", help="Lint a ticket/plan file or .agent/tasks directory.")
    p_lint.add_argument("path", help="Markdown file or directory.")
    p_lint.add_argument("--complex", action="store_true")
    p_lint.add_argument("--simple", action="store_true")
    p_lint.set_defaults(func=_cmd_lint)

    p_progress = sub.add_parser("progress", help="Write .agent/progress.md (5-10 line handoff state).")
    p_progress.add_argument("--workspace", default=".")
    p_progress.add_argument("--goal", default=None)
    p_progress.add_argument("--ticket-id", default=None)
    p_progress.add_argument("--status", default=None)
    p_progress.add_argument("--changed-files", default=None)
    p_progress.add_argument("--commit", default=None)
    p_progress.add_argument("--verify-cmd", default=None)
    p_progress.add_argument("--verify-result", default=None)
    p_progress.add_argument("--blockers", default=None)
    p_progress.add_argument("--next-ticket", default=None)
    p_progress.add_argument("--notes", default=None)
    p_progress.set_defaults(func=_cmd_progress)

    p_resume = sub.add_parser("resume", help="Build no-loss resume packet from progress.md + next ticket.")
    p_resume.add_argument("--workspace", default=".")
    p_resume.add_argument("--json", action="store_true")
    p_resume.set_defaults(func=_cmd_resume)

    p_memory_import = sub.add_parser(
        "memory-import",
        help="Import .agent/plans/*.md as read-only S000_legacy memory pointers.",
    )
    p_memory_import.add_argument("--workspace", default=".")
    p_memory_import.add_argument("--db", default=None, help="SQLite DB path (default config db_path).")
    p_memory_import.set_defaults(func=_cmd_memory_import)

    p_run = sub.add_parser("run", help="Render prompt, run Ask-Neon runner, apply handoff.")
    p_run.add_argument("--mode", default="plan", choices=["plan", "debug", "review"])
    p_run.add_argument("--workspace", default=".")
    p_run.add_argument("--task", default="")
    p_run.add_argument("--error", default="")
    p_run.add_argument("--snippet", default="")
    p_run.add_argument("--context", default="")
    p_run.add_argument("--runner-cmd", default=None)
    p_run.add_argument("--timeout", type=int, default=180)
    p_run.add_argument("--max-tokens", dest="max_tokens", type=int, default=DEFAULT_MAX_RECEIPT_TOKENS)
    p_run.add_argument("--plan-path", dest="plan_path", default=None)
    p_run.add_argument("--topic", default=None)
    p_run.add_argument("--expected-sha256", dest="expected_sha256", default=None)
    p_run.add_argument("--full", action="store_true")
    p_run.add_argument("--strict-tickets", action="store_true")
    p_run.add_argument("--print-prompt", action="store_true")
    p_run.add_argument(
        "--no-project-context",
        dest="no_project_context",
        action="store_true",
        help="Do not auto-inject docs/planning/* project fact-base docs.",
    )
    p_run.set_defaults(func=_cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except TicketValidationError as exc:
        _emit(exc.to_dict())
        return 1
    except HandoffError as exc:
        _emit(exc.to_dict())
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
