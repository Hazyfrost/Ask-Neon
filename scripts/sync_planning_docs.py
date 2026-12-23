#!/usr/bin/env python3
"""Generate / refresh project planning Markdown docs for any workspace (R40).

Usage:
  python scripts/sync_planning_docs.py --workspace <dir> --mode check
  python scripts/sync_planning_docs.py --workspace <dir> --mode init
  python scripts/sync_planning_docs.py --workspace <dir> --mode refresh

Exit codes:
  0  ready / synchronized
  2  missing or stale (mode=check, or still stale after write)
  1  invalid input or runtime error
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from daemon.planning_indexer import PlanningIndexError, sync_planning_docs  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync docs/planning/{00_PROJECT_BRIEF,01_CURRENT_PHASE,02_FILE_INDEX}.md (static scan, no LLM)"
    )
    parser.add_argument("--workspace", default=".", help="Target workspace directory (default: .)")
    parser.add_argument(
        "--mode",
        choices=("check", "init", "refresh"),
        default="check",
        help="check=read-only freshness check; init=create missing docs only; refresh=update AG_AUTO fences",
    )
    parser.add_argument(
        "--expected-sha256",
        default="",
        help="Optional expected sha256 (raw hex or sha256:<hex>) of 02_FILE_INDEX.md for optimistic locking",
    )
    parser.add_argument("--json", action="store_true", help="Accepted for compatibility (output is always JSON)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    expected = args.expected_sha256.strip() or None
    try:
        result = sync_planning_docs(
            args.workspace,
            mode=args.mode,
            expected_sha256=expected,
        )
    except PlanningIndexError as exc:
        payload = {
            "ok": False,
            "error": exc.code,
            "message": exc.message,
            "status": exc.status_code,
            **exc.details,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": "PLANNING_SYNC_FAILED", "message": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("stale"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
