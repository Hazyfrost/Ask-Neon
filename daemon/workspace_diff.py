"""Collect a redacted, size-bounded git diff of an advisor workspace.

Used by the PWA shell's ``workdir_diff`` endpoint to attach local changes to
prompt macros.  Sensitive files are excluded and all remaining text passes
through the daemon's existing secret redactor.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

from daemon.proc_utils import git_hidden_env, hidden_subprocess_kwargs
from daemon.redactor import redact_secrets

_SENSITIVE_PATHSPECS = (
    ":(exclude).env",
    ":(exclude).env.*",
    ":(exclude)*.pem",
    ":(exclude)*.key",
    ":(exclude)*.ppk",
    ":(exclude)*.p12",
    ":(exclude)*.pfx",
    ":(exclude)*secrets.*",
    ":(exclude)id_rsa",
    ":(exclude)id_rsa.*",
    ":(exclude)id_dsa*",
    ":(exclude)id_ecdsa*",
    ":(exclude)id_ed25519*",
    ":(exclude).ssh/**",
    ":(exclude).git/**",
)
_SENSITIVE_MARKERS = (
    ".env",
    ".pem",
    ".key",
    ".ppk",
    ".p12",
    ".pfx",
    "secrets.",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    ".ssh/",
    ".git/",
)


def _run_git(path: str, args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "gc.auto=0",
                "-C",
                path,
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            env=git_hidden_env(),
            **hidden_subprocess_kwargs(),
        )
    except Exception as exc:
        return 1, str(exc)
    return proc.returncode, proc.stdout or ""


def _filter_sensitive_sections(text: str) -> str:
    """Fallback filter when git pathspec exclusions are unavailable."""
    keep: list[str] = []
    skip = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            low = line.lower()
            skip = any(marker in low for marker in _SENSITIVE_MARKERS)
        if not skip:
            keep.append(line)
    return "\n".join(keep) + ("\n" if keep else "")


def collect_redacted_workdir_diff(
    workspace_path: str, *, max_bytes: int = 12000, redactor: Any = None
) -> dict[str, Any]:
    """Return a redacted ``git diff`` summary for ``workspace_path``.

    Combines staged and unstaged changes, excludes sensitive files, redacts
    secrets, and truncates oversized diffs with a ``git diff --stat`` summary.
    Never raises for a non-git directory; reports the problem in ``error``.
    """
    result: dict[str, Any] = {
        "has_changes": False,
        "diff": "",
        "truncated": False,
        "stat": "",
        "files": [],
        "error": None,
    }
    if not isinstance(workspace_path, str) or not os.path.isdir(workspace_path):
        result["error"] = "workspace path is not a directory"
        return result
    rc, _ = _run_git(workspace_path, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0:
        result["error"] = "not a git work tree"
        return result

    base = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
    rc1, staged = _run_git(
        workspace_path, [*base, "--staged", "--", ".", *_SENSITIVE_PATHSPECS]
    )
    rc2, unstaged = _run_git(workspace_path, [*base, "--", ".", *_SENSITIVE_PATHSPECS])
    if rc1 != 0 or rc2 != 0:
        rc1, staged = _run_git(workspace_path, [*base, "--staged"])
        rc2, unstaged = _run_git(workspace_path, base)
        if rc1 != 0 or rc2 != 0:
            result["error"] = "git diff failed"
            return result
        staged, unstaged = _filter_sensitive_sections(staged), _filter_sensitive_sections(
            unstaged
        )

    separator = "\n" if staged and not staged.endswith("\n") else ""
    combined = staged + separator + unstaged if unstaged else staged
    if not combined.strip():
        return result

    files: list[str] = []
    for line in combined.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                token = parts[-1]
                if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
                    token = token[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                files.append(token.removeprefix("b/"))

    redact = redactor if callable(redactor) else (
        getattr(redactor, "redact", None) or redact_secrets
    )
    try:
        redacted = redact(combined)
    except Exception:
        redacted = combined

    result["has_changes"] = True
    result["files"] = files
    if len(redacted) > max_bytes:
        _, stat_staged = _run_git(workspace_path, ["diff", "--stat", "--staged"])
        _, stat_unstaged = _run_git(workspace_path, ["diff", "--stat"])
        result["stat"] = ((stat_staged or "") + (stat_unstaged or "")).strip()
        total = len(redacted)
        result["diff"] = (
            redacted[:10000]
            + f"\n... [diff truncated: {total} chars total; showing first 10000]\n"
        )
        result["truncated"] = True
    else:
        result["diff"] = redacted
    return result
