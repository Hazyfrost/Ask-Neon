"""Zero-trust order validation and L1/L2 verification for R15 M1."""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from daemon.loop_workspace import LoopWorkspace, LoopWorkspaceError
from daemon.proc_utils import hidden_subprocess_kwargs
from daemon.redactor import redact_secrets
from daemon.snapshot_manager import InvalidPathError, SymlinkEscapeError, validate_relative_path
from daemon.win_job import spawn_in_job

HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
SHELL_META_RE = re.compile(r"[|&;$`><\r\n\x00]")
SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")

BUILTIN_VERIFY_IDS = frozenset(
    {"python_syntax", "pytest_targeted", "js_tests", "git_diff_check"}
)
MODE_A_OPS = frozenset(
    {"replace_exact", "replace_block_by_anchor", "create_file", "delete_file"}
)
MAX_EDITS = 40
MAX_ALLOWED_FILES = 8
MAX_PRE_READ = 20
MAX_VERIFY_CMDS = 12
MAX_LOG_CHARS = 4000

PROTECTED_PREFIXES = (
    "daemon/redactor",
    "daemon/verdict_validator",
    "daemon/loop_store",
    "daemon/loop_verifier",
    "daemon/loop_orchestrator",
    "daemon/loop_executor",
    "daemon/loop_workspace",
    "hooks/",
)
PROTECTED_EXACT = frozenset({"config.json", "config.local.json"})
SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
        "token.json",
        "secrets.json",
    }
)
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".ppk", ".env")
HIGH_RISK_PREFIXES = (
    "daemon/migrations/",
    "scripts/",
)
HIGH_RISK_EXACT = frozenset(
    {
        "daemon/main.py",
        "daemon/auth.py",
        "daemon/remote_auth.py",
        "daemon/window_shell.py",
        "daemon/db.py",
        "daemon/config.py",
        "daemon/snapshot_manager.py",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _norm_rel(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("path must be a string")
    rel = validate_relative_path(raw)
    if any(ch in rel for ch in ("*", "?", "[", "]")):
        raise ValueError(f"wildcards are not allowed in explicit paths: {raw!r}")
    return rel


def is_protected_path(path: str) -> bool:
    rel = str(path or "").replace("\\", "/").strip().lower()
    if rel in PROTECTED_EXACT:
        return True
    return any(rel == p.rstrip("/") or rel.startswith(p) for p in PROTECTED_PREFIXES)


def is_sensitive_path(path: str) -> bool:
    rel = str(path or "").replace("\\", "/").strip().lower()
    if not rel:
        return False
    parts = rel.split("/")
    if ".git" in parts:
        return True
    base = parts[-1]
    if base in SENSITIVE_BASENAMES or base.startswith(".env"):
        return True
    if base.startswith("id_rsa") or base.startswith("id_ed25519"):
        return True
    if any(base.endswith(sfx) for sfx in SENSITIVE_SUFFIXES):
        return True
    if base in ("config.json", "remote_oauth_state.json", "runtime.json"):
        return True
    if any(part in (".ssh", ".aws", ".gnupg") for part in parts):
        return True
    return False


def is_high_risk_file(path: str) -> bool:
    rel = str(path or "").replace("\\", "/").strip().lower()
    if rel in HIGH_RISK_EXACT:
        return True
    if any(rel.startswith(prefix) for prefix in HIGH_RISK_PREFIXES):
        return True
    if is_protected_path(rel) or is_sensitive_path(rel):
        return True
    return False


def auto_escalate_risk(risk_level: str, allowed_files: list[str]) -> str:
    risk = risk_level if risk_level in ("low", "med", "high") else "med"
    if any(is_high_risk_file(p) for p in allowed_files):
        return "high"
    return risk


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **extra}


def _check_explicit_path(
    workspace: LoopWorkspace,
    workspace_path: str,
    raw_path: Any,
    *,
    field: str,
    allow_protected: bool = False,
    allow_sensitive: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    try:
        rel = _norm_rel(raw_path)
    except (ValueError, InvalidPathError) as exc:
        return None, _error("INVALID_PATH", f"{field}: {exc}", field=field, path=str(raw_path))
    try:
        workspace.resolve_path(workspace_path, rel)
    except LoopWorkspaceError as exc:
        return None, _error("PATH_ESCAPE", f"{field}: {exc.message}", field=field, path=rel)
    if not allow_sensitive and is_sensitive_path(rel):
        return None, _error("SENSITIVE_PATH_BLOCKED", f"{field}: sensitive path blocked: {rel}", field=field, path=rel)
    if not allow_protected and is_protected_path(rel):
        return None, _error("PROTECTED_PATH_BLOCKED", f"{field}: protected path blocked: {rel}", field=field, path=rel)
    return rel, None


def _validate_arg_path(
    workspace: LoopWorkspace,
    workspace_path: str,
    arg: Any,
    *,
    allowed_set: set[str],
    suffixes: tuple[str, ...],
    under_tests: bool = True,
) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(arg, str) or not arg.strip():
        return None, _error("INVALID_VERIFY_ARG", "verify command target must be a non-empty path string")
    if arg.startswith("-"):
        return None, _error("SHELL_INJECTION_BLOCKED", f"flags are not allowed in verify target: {arg!r}")
    if SHELL_META_RE.search(arg) or any(ch.isspace() for ch in arg):
        return None, _error("SHELL_INJECTION_BLOCKED", f"unsafe characters in verify target: {arg!r}")
    try:
        rel = _norm_rel(arg)
    except (ValueError, InvalidPathError) as exc:
        return None, _error("INVALID_VERIFY_ARG", f"invalid verify target {arg!r}: {exc}")
    try:
        workspace.resolve_path(workspace_path, rel)
    except LoopWorkspaceError as exc:
        return None, _error("PATH_ESCAPE", f"verify target escapes workspace: {exc.message}", path=rel)
    if is_sensitive_path(rel) or is_protected_path(rel):
        return None, _error("SENSITIVE_PATH_BLOCKED", f"verify target blocked: {rel}", path=rel)
    if not rel.lower().endswith(tuple(s.lower() for s in suffixes)):
        return None, _error("INVALID_VERIFY_ARG", f"verify target has unsupported extension: {rel}", path=rel)
    if under_tests and not (rel.startswith("tests/") or rel in allowed_set):
        return None, _error("SCOPE_VIOLATION", f"verify target must be under tests/ or allowed_files: {rel}", path=rel)
    return rel, None


def _resolve_targets_for_cmd(
    cmd_id: str,
    raw_args: list[Any],
    *,
    workspace: LoopWorkspace,
    workspace_path: str,
    allowed_files: list[str],
) -> tuple[list[str] | None, dict[str, Any] | None]:
    allowed_set = set(allowed_files)
    if cmd_id == "python_syntax":
        candidates = raw_args or [p for p in allowed_files if p.lower().endswith(".py")]
        suffixes = (".py",)
        under_tests = False
        limit = 16
        if not candidates:
            return None, _error("NO_VERIFY_TARGETS", "python_syntax has no .py targets")
    elif cmd_id == "pytest_targeted":
        candidates = raw_args or [
            p for p in allowed_files if p.startswith("tests/") and p.lower().endswith(".py")
        ]
        suffixes = (".py",)
        under_tests = True
        limit = 10
        if not candidates:
            return None, _error("NO_VERIFY_TARGETS", "pytest_targeted requires test paths")
    elif cmd_id == "js_tests":
        candidates = raw_args or [
            p
            for p in allowed_files
            if p.lower().endswith((".test.mjs", ".test.js", ".test.cjs"))
        ]
        suffixes = (".mjs", ".js", ".cjs")
        under_tests = True
        limit = 10
        if not candidates:
            return None, _error("NO_VERIFY_TARGETS", "js_tests requires test paths")
    elif cmd_id == "git_diff_check":
        candidates = raw_args or list(allowed_files)
        suffixes = tuple(Path_suffix(p) for p in candidates) or ("",)
        under_tests = False
        limit = 16
        # No extension requirement for arbitrary source files.
        out: list[str] = []
        for raw in candidates:
            rel, err = _validate_generic_rel_path(workspace, workspace_path, raw)
            if err:
                return None, err
            out.append(rel or "")
        return out, None
    else:
        return None, _error("UNREGISTERED_VERIFY_CMD", f"unregistered verify_cmd: {cmd_id}")
    if len(candidates) > limit:
        return None, _error("VERIFY_TARGETS_LIMIT", f"too many targets for {cmd_id} (max {limit})")
    out: list[str] = []
    for raw in candidates:
        if not isinstance(raw, str):
            return None, _error("INVALID_VERIFY_ARG", "verify target must be a string")
        rel, err = _validate_arg_path(
            workspace,
            workspace_path,
            raw,
            allowed_set=allowed_set,
            suffixes=suffixes,
            under_tests=under_tests,
        )
        if err:
            return None, err
        if rel not in out:
            out.append(rel or "")
    return out, None


def Path_suffix(path: str) -> str:  # tiny helper; kept for readable extension derivation
    base = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    return "." + base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _validate_generic_rel_path(
    workspace: LoopWorkspace, workspace_path: str, raw: Any
) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, _error("INVALID_VERIFY_ARG", "verify target must be a non-empty path string")
    if raw.startswith("-") or SHELL_META_RE.search(raw) or any(ch.isspace() for ch in raw):
        return None, _error("SHELL_INJECTION_BLOCKED", f"unsafe verify target: {raw!r}")
    try:
        rel = _norm_rel(raw)
    except (ValueError, InvalidPathError) as exc:
        return None, _error("INVALID_VERIFY_ARG", f"invalid verify target {raw!r}: {exc}")
    try:
        workspace.resolve_path(workspace_path, rel)
    except LoopWorkspaceError as exc:
        return None, _error("PATH_ESCAPE", f"verify target escapes workspace: {exc.message}", path=rel)
    if is_sensitive_path(rel) or is_protected_path(rel):
        return None, _error("SENSITIVE_PATH_BLOCKED", f"verify target blocked: {rel}", path=rel)
    return rel, None


def compile_verify_cmds(
    raw_cmds: Any,
    *,
    workspace: LoopWorkspace,
    workspace_path: str,
    allowed_files: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate and normalize verify_cmds; returns (compiled, errors)."""

    errors: list[dict[str, Any]] = []
    if raw_cmds is None:
        return [], [_error("MISSING_FIELD", "verify_cmds is required (use [] for none)")]
    if not isinstance(raw_cmds, list):
        return [], [_error("INVALID_VERIFY_CMDS", "verify_cmds must be an array")]
    if len(raw_cmds) > MAX_VERIFY_CMDS:
        return [], [_error("VERIFY_CMDS_LIMIT", f"too many verify_cmds (max {MAX_VERIFY_CMDS})")]
    compiled: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_cmds):
        field = f"verify_cmds[{idx}]"
        if isinstance(entry, str):
            cmd_id = entry
            args_raw: list[Any] = []
            timeout_s = 120
        elif isinstance(entry, Mapping):
            extra_keys = set(entry.keys()) - {"cmd_id", "args", "timeout_s"}
            if extra_keys:
                errors.append(_error("UNKNOWN_FIELD", f"{field}: unknown keys {sorted(extra_keys)}"))
                continue
            cmd_id = entry.get("cmd_id")
            if not isinstance(cmd_id, str) or not cmd_id.strip():
                errors.append(_error("MISSING_FIELD", f"{field}.cmd_id must be a non-empty string"))
                continue
            cmd_id = cmd_id.strip()
            args_raw = entry.get("args", [])
            if args_raw is None:
                args_raw = []
            if not isinstance(args_raw, list):
                errors.append(_error("INVALID_VERIFY_ARGS", f"{field}.args must be an array"))
                continue
            timeout_s = entry.get("timeout_s", 120)
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or timeout_s < 1 or timeout_s > 300:
                errors.append(_error("INVALID_TIMEOUT", f"{field}.timeout_s must be 1..300"))
                continue
        else:
            errors.append(_error("INVALID_VERIFY_CMDS", f"{field} must be a string or object"))
            continue
        if cmd_id not in BUILTIN_VERIFY_IDS:
            errors.append(_error("UNREGISTERED_VERIFY_CMD", f"unregistered verify_cmd: {cmd_id}", cmd_id=cmd_id))
            continue
        arg_error = False
        for arg in args_raw:
            if not isinstance(arg, str):
                errors.append(_error("INVALID_VERIFY_ARGS", f"{field}.args entries must be strings"))
                arg_error = True
                break
            if arg.startswith("-") or SHELL_META_RE.search(arg):
                errors.append(_error("SHELL_INJECTION_BLOCKED", f"unsafe verify argument: {arg!r}", cmd_id=cmd_id))
                arg_error = True
                break
        if arg_error:
            continue
        targets, target_err = _resolve_targets_for_cmd(
            cmd_id,
            list(args_raw),
            workspace=workspace,
            workspace_path=workspace_path,
            allowed_files=allowed_files,
        )
        if target_err:
            errors.append({**target_err, "field": field})
            continue
        compiled.append(
            {
                "cmd_id": cmd_id,
                "args": list(targets or []),
                "timeout_s": int(timeout_s),
            }
        )
    return compiled, errors


def build_verify_argv(
    cmd_id: str,
    args: list[str],
    *,
    workspace: LoopWorkspace,
    workspace_path: str,
    allowed_files: list[str] | None = None,
) -> list[str]:
    """Resolve a compiled whitelisted verify command to argv (never a shell string)."""

    if cmd_id not in BUILTIN_VERIFY_IDS:
        raise ValueError(f"unregistered verify_cmd: {cmd_id}")
    for arg in args:
        if not isinstance(arg, str) or arg.startswith("-") or SHELL_META_RE.search(arg):
            raise ValueError(f"unsafe verify argument: {arg!r}")
        # Re-validate path stays inside workspace.
        workspace.resolve_path(workspace_path, arg)
    if cmd_id == "python_syntax":
        if not args:
            raise ValueError("python_syntax has no targets")
        return [sys.executable, "-m", "py_compile", *args]
    if cmd_id == "pytest_targeted":
        if not args:
            raise ValueError("pytest_targeted has no targets")
        return [sys.executable, "-m", "pytest", "-q", *args]
    if cmd_id == "js_tests":
        if not args:
            raise ValueError("js_tests has no targets")
        node_exe = shutil.which("node") or "node"
        return [node_exe, "--test", *args]
    if cmd_id == "git_diff_check":
        git_exe = shutil.which("git") or "git"
        return [git_exe, "diff", "--check", "--", *args]
    raise ValueError(f"unregistered verify_cmd: {cmd_id}")


def validate_order_contract(
    payload: Any,
    *,
    workspace: LoopWorkspace,
    workspace_path: str,
    phase: Mapping[str, Any],
    mode_b_enabled: bool = False,
    mode_b_runners: Mapping[str, Any] | None = None,
    workspace_strategy: str = "inplace_savepoint",
) -> dict[str, Any]:
    """Validate a Mode-A/Mode-B phase order without writing anything."""

    errors: list[dict[str, Any]] = []
    if not isinstance(payload, Mapping):
        return {"ok": False, "errors": [_error("INVALID_ORDER", "order must be a JSON object")], "normalized": None}

    if payload.get("loop_run_id") is not None and payload.get("loop_run_id") != phase.get("loop_run_id"):
        errors.append(_error("LOOP_MISMATCH", "order.loop_run_id does not match phase"))
    if payload.get("phase_id") is not None and payload.get("phase_id") != phase.get("phase_id"):
        errors.append(_error("PHASE_MISMATCH", "order.phase_id does not match target phase"))

    mode = payload.get("mode", "A")
    runner_profile_id: str | None = None
    mode_b_prompt = ""
    mode_b_dynamic_flags: dict[str, Any] = {}
    mode_b_max_tool_steps: int | None = None
    mode_b_max_duration_s: int | None = None
    if mode not in ("A", "B"):
        errors.append(_error("INVALID_MODE", "mode must be 'A' or 'B'"))
    elif mode == "B":
        if not mode_b_enabled:
            errors.append(_error("MODE_B_DISABLED", "Mode B is disabled (deep_loop_mode_b_enabled=false)"))
        else:
            if workspace_strategy != "shadow_copy":
                errors.append(
                    _error(
                        "WORKSPACE_STRATEGY_UNSUPPORTED",
                        "Mode B requires workspace_strategy='shadow_copy'",
                    )
                )
            forbidden_keys = {"argv", "command", "cmd", "shell", "executable", "exe"}
            if set(payload.keys()) & forbidden_keys:
                errors.append(_error("MODE_B_ARG_DENIED", "free-form command/argv fields are forbidden in Mode B"))
            raw_edits_b = payload.get("edits")
            if raw_edits_b not in (None, [], ()):
                errors.append(_error("UNEXPECTED_EDITS", "Mode B order must not contain edits"))
            raw_prompt = payload.get("prompt", payload.get("prompt_text", ""))
            if not isinstance(raw_prompt, str) or not raw_prompt.strip():
                errors.append(_error("INVALID_PROMPT", "Mode B requires a non-empty prompt string"))
            elif len(raw_prompt) > 8000:
                errors.append(_error("PROMPT_TOO_LONG", "Mode B prompt exceeds 8000 chars"))
            else:
                mode_b_prompt = redact_secrets(raw_prompt)
            raw_runner = payload.get("runner_profile_id")
            if not isinstance(raw_runner, str) or not raw_runner.strip():
                errors.append(_error("MODE_B_RUNNER_NOT_ALLOWED", "runner_profile_id is required"))
            else:
                runner_profile_id = raw_runner.strip()
                runners = mode_b_runners if isinstance(mode_b_runners, Mapping) else {}
                profile = runners.get(runner_profile_id)
                if not isinstance(profile, Mapping):
                    errors.append(
                        _error(
                            "MODE_B_RUNNER_NOT_ALLOWED",
                            f"runner_profile_id is not whitelisted: {runner_profile_id}",
                        )
                    )
                else:
                    exe = profile.get("exe")
                    if not isinstance(exe, str) or not exe.strip():
                        errors.append(
                            _error("MODE_B_RUNNER_NOT_ALLOWED", "runner profile has no executable")
                        )
                    raw_allowed = profile.get("allowed_dyn_flags") or {}
                    allowed_flags: dict[str, dict[str, Any]] = {}
                    if isinstance(raw_allowed, Mapping):
                        for flag_name, spec in raw_allowed.items():
                            if isinstance(spec, Mapping):
                                allowed_flags[str(flag_name)] = dict(spec)
                            elif isinstance(spec, int) and not isinstance(spec, bool):
                                allowed_flags[str(flag_name)] = {"max": int(spec)}
                            elif isinstance(spec, str):
                                allowed_flags[str(flag_name)] = {"type": spec}
                            else:
                                allowed_flags[str(flag_name)] = {}
                    elif isinstance(raw_allowed, (list, tuple, set)):
                        for flag_name in raw_allowed:
                            allowed_flags[str(flag_name)] = {}
                    raw_dyn = payload.get("dynamic_flags", payload.get("dyn_flags", {}))
                    dyn_pairs: list[tuple[str, Any]] = []
                    if raw_dyn is None:
                        raw_dyn = {}
                    if isinstance(raw_dyn, Mapping):
                        for k, v in raw_dyn.items():
                            dyn_pairs.append((str(k), v))
                    elif isinstance(raw_dyn, list):
                        idx = 0
                        while idx < len(raw_dyn):
                            token = raw_dyn[idx]
                            if not isinstance(token, str) or not token.strip():
                                errors.append(_error("MODE_B_ARG_DENIED", "dynamic flag token must be a string"))
                                break
                            token = token.strip()
                            if "=" in token:
                                flag, val = token.split("=", 1)
                                dyn_pairs.append((flag, val))
                                idx += 1
                            elif idx + 1 < len(raw_dyn) and not (
                                isinstance(raw_dyn[idx + 1], str) and raw_dyn[idx + 1].startswith("-")
                            ):
                                dyn_pairs.append((token, raw_dyn[idx + 1]))
                                idx += 2
                            else:
                                dyn_pairs.append((token, True))
                                idx += 1
                    else:
                        errors.append(_error("MODE_B_ARG_DENIED", "dynamic_flags must be an object or array"))
                    for flag_name, raw_val in dyn_pairs:
                        if SHELL_META_RE.search(flag_name) or flag_name not in allowed_flags:
                            errors.append(
                                _error("MODE_B_ARG_DENIED", f"dynamic flag is not allowed: {flag_name}")
                            )
                            continue
                        spec = allowed_flags.get(flag_name) or {}
                        if isinstance(raw_val, str) and SHELL_META_RE.search(raw_val):
                            errors.append(
                                _error("MODE_B_ARG_DENIED", f"shell metacharacters denied for {flag_name}")
                            )
                            continue
                        if isinstance(raw_val, bool) and spec.get("type") != "bool":
                            errors.append(_error("MODE_B_ARG_DENIED", f"boolean value denied for {flag_name}"))
                            continue
                        if spec.get("type") == "int" or "max" in spec:
                            try:
                                if isinstance(raw_val, bool):
                                    raise ValueError("bool")
                                int_val = int(raw_val)
                            except (TypeError, ValueError):
                                errors.append(_error("MODE_B_ARG_DENIED", f"{flag_name} must be an integer"))
                                continue
                            max_val = spec.get("max")
                            if isinstance(max_val, int) and int_val > int(max_val):
                                errors.append(
                                    _error("MODE_B_ARG_DENIED", f"{flag_name} exceeds max {max_val}")
                                )
                                continue
                            if int_val < 0:
                                errors.append(_error("MODE_B_ARG_DENIED", f"{flag_name} must be >= 0"))
                                continue
                            mode_b_dynamic_flags[flag_name] = int_val
                        else:
                            if isinstance(raw_val, str) and len(raw_val) > 200:
                                errors.append(_error("MODE_B_ARG_DENIED", f"{flag_name} value too long"))
                                continue
                            mode_b_dynamic_flags[flag_name] = raw_val
            raw_steps = payload.get("max_tool_steps")
            if raw_steps is not None:
                if isinstance(raw_steps, bool) or not isinstance(raw_steps, int) or raw_steps < 1 or raw_steps > 1000:
                    errors.append(_error("MODE_B_ARG_DENIED", "max_tool_steps must be 1..1000"))
                else:
                    mode_b_max_tool_steps = int(raw_steps)
            raw_duration = payload.get("max_duration_s")
            if raw_duration is not None:
                if isinstance(raw_duration, bool) or not isinstance(raw_duration, int) or raw_duration < 1 or raw_duration > 3600:
                    errors.append(_error("MODE_B_ARG_DENIED", "max_duration_s must be 1..3600"))
                else:
                    mode_b_max_duration_s = int(raw_duration)

    # Allowed files: must be explicitly listed and a subset of the phase slice.
    phase_allowed: list[str] = []
    raw_phase_allowed = phase.get("allowed_files_json")
    try:
        parsed_phase_allowed = (
            json.loads(raw_phase_allowed) if isinstance(raw_phase_allowed, str) else raw_phase_allowed
        )
        if isinstance(parsed_phase_allowed, list):
            phase_allowed = [str(x) for x in parsed_phase_allowed]
    except Exception:
        phase_allowed = []
    phase_allowed_set = {p.replace("\\", "/") for p in phase_allowed}

    raw_allowed = payload.get("allowed_files")
    allowed_files: list[str] = []
    if not isinstance(raw_allowed, list) or not raw_allowed:
        errors.append(_error("MISSING_FIELD", "allowed_files must be a non-empty array"))
    else:
        if len(raw_allowed) > MAX_ALLOWED_FILES:
            errors.append(_error("ALLOWED_FILES_LIMIT", f"allowed_files exceeds {MAX_ALLOWED_FILES}"))
        for idx, raw in enumerate(raw_allowed):
            rel, err = _check_explicit_path(
                workspace, workspace_path, raw, field=f"allowed_files[{idx}]"
            )
            if err:
                errors.append(err)
                continue
            if rel not in allowed_files:
                allowed_files.append(rel or "")
            if phase_allowed_set and rel not in phase_allowed_set:
                errors.append(
                    _error(
                        "OUT_OF_SCOPE_ALLOWED_FILES",
                        f"allowed file not in roadmap phase slice: {rel}",
                        path=rel,
                    )
                )
    allowed_set = set(allowed_files)

    raw_budget = payload.get("change_budget", {})
    if raw_budget is None:
        raw_budget = {}
    if not isinstance(raw_budget, Mapping):
        errors.append(_error("INVALID_CHANGE_BUDGET", "change_budget must be an object"))
        raw_budget = {}
    budget_allowed_keys = {
        "max_files",
        "max_added_lines",
        "max_deleted_lines",
        "max_changed_lines",
        "max_duration_s",
    }
    unknown_budget = set(raw_budget.keys()) - budget_allowed_keys
    if unknown_budget:
        errors.append(_error("UNKNOWN_FIELD", f"unknown change_budget keys: {sorted(unknown_budget)}"))
    change_budget: dict[str, int] = {
        "max_files": len(allowed_files) or 1,
        "max_added_lines": 400,
        "max_deleted_lines": 200,
        "max_duration_s": 120,
    }
    for key in ("max_files", "max_added_lines", "max_deleted_lines", "max_duration_s"):
        if key in raw_budget:
            val = raw_budget[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                errors.append(_error("INVALID_CHANGE_BUDGET", f"{key} must be a positive integer"))
            else:
                change_budget[key] = int(val)
    if "max_changed_lines" in raw_budget:
        val = raw_budget["max_changed_lines"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            errors.append(_error("INVALID_CHANGE_BUDGET", "max_changed_lines must be a positive integer"))
        else:
            change_budget["max_changed_lines"] = int(val)
    if change_budget["max_files"] > MAX_ALLOWED_FILES:
        errors.append(_error("BUDGET_EXCEEDED", "max_files exceeds 8"))
    if change_budget["max_added_lines"] > 2000:
        errors.append(_error("BUDGET_EXCEEDED", "max_added_lines exceeds 2000"))
    if change_budget["max_deleted_lines"] > 1000:
        errors.append(_error("BUDGET_EXCEEDED", "max_deleted_lines exceeds 1000"))
    if change_budget.get("max_changed_lines", 0) > 3000:
        errors.append(_error("BUDGET_EXCEEDED", "max_changed_lines exceeds 3000"))
    if change_budget["max_duration_s"] > 600:
        errors.append(_error("BUDGET_EXCEEDED", "max_duration_s exceeds 600"))

    def _str_list(field: str, *, max_items: int = 30, max_len: int = 300) -> list[str]:
        raw = payload.get(field, [])
        if raw is None:
            return []
        if not isinstance(raw, list):
            errors.append(_error(f"INVALID_{field.upper()}", f"{field} must be an array"))
            return []
        if len(raw) > max_items:
            errors.append(_error(f"{field.upper()}_LIMIT", f"{field} exceeds {max_items} entries"))
        out: list[str] = []
        for item in raw[:max_items]:
            if not isinstance(item, str) or not item.strip():
                errors.append(_error(f"INVALID_{field.upper()}", f"{field} entries must be non-empty strings"))
                continue
            out.append(redact_secrets(item.strip())[:max_len])
        return out

    forbidden_actions = _str_list("forbidden_actions")
    abort_rules = _str_list("abort_rules")
    notes_raw = payload.get("notes_for_executor", "")
    if notes_raw is None:
        notes_raw = ""
    if not isinstance(notes_raw, str):
        errors.append(_error("INVALID_NOTES", "notes_for_executor must be a string"))
        notes = ""
    else:
        notes = redact_secrets(notes_raw)
        if len(notes) > 800:
            errors.append(_error("NOTES_TOO_LONG", "notes_for_executor exceeds 800 chars"))

    pre_read: list[dict[str, Any]] = []
    raw_pre_read = payload.get("pre_read", [])
    if raw_pre_read is None:
        raw_pre_read = []
    if not isinstance(raw_pre_read, list):
        errors.append(_error("INVALID_PRE_READ", "pre_read must be an array"))
    else:
        if len(raw_pre_read) > MAX_PRE_READ:
            errors.append(_error("PRE_READ_LIMIT", f"pre_read exceeds {MAX_PRE_READ} entries"))
        for idx, entry in enumerate(raw_pre_read[:MAX_PRE_READ]):
            field = f"pre_read[{idx}]"
            if not isinstance(entry, Mapping):
                errors.append(_error("INVALID_PRE_READ", f"{field} must be an object"))
                continue
            unknown = set(entry.keys()) - {"path", "start_line", "end_line", "expected_sha256"}
            if unknown:
                errors.append(_error("UNKNOWN_FIELD", f"{field}: unknown keys {sorted(unknown)}"))
                continue
            rel, err = _check_explicit_path(workspace, workspace_path, entry.get("path"), field=field)
            if err:
                errors.append(err)
                continue
            item: dict[str, Any] = {"path": rel}
            start_line = entry.get("start_line", 1)
            end_line = entry.get("end_line")
            if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
                errors.append(_error("INVALID_PRE_READ", f"{field}.start_line must be >= 1"))
            if end_line is not None:
                if isinstance(end_line, bool) or not isinstance(end_line, int) or end_line < int(start_line):
                    errors.append(_error("INVALID_PRE_READ", f"{field}.end_line must be >= start_line"))
                else:
                    item["end_line"] = int(end_line)
            item["start_line"] = int(start_line)
            expected_sha = entry.get("expected_sha256")
            if expected_sha is not None:
                if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha.lower()):
                    errors.append(_error("INVALID_PRE_READ", f"{field}.expected_sha256 must be sha256 hex"))
                else:
                    item["expected_sha256"] = expected_sha.lower()
                    try:
                        current_sha = workspace.file_sha256(workspace_path, rel or "")
                    except LoopWorkspaceError as exc:
                        errors.append(_error("PRE_READ_NOT_FOUND", exc.message, path=rel))
                        current_sha = None
                    if current_sha is not None and current_sha != item["expected_sha256"]:
                        errors.append(
                            _error(
                                "PRE_READ_HASH_MISMATCH",
                                f"{field}: current sha256 does not match expected_sha256",
                                path=rel,
                            )
                        )
                    if current_sha is None:
                        errors.append(_error("PRE_READ_NOT_FOUND", f"{field}: file not found", path=rel))
            pre_read.append(item)

    compiled_verify, verify_errors = compile_verify_cmds(
        payload.get("verify_cmds"),
        workspace=workspace,
        workspace_path=workspace_path,
        allowed_files=allowed_files,
    )
    errors.extend(verify_errors)

    edits: list[dict[str, Any]] = []
    raw_edits = payload.get("edits", [])
    if mode == "A":
        if not isinstance(raw_edits, list) or not raw_edits:
            errors.append(_error("MISSING_EDITS", "Mode A order requires a non-empty edits array"))
            raw_edits = []
        elif len(raw_edits) > MAX_EDITS:
            errors.append(_error("EDITS_LIMIT", f"edits exceeds {MAX_EDITS} entries"))
            raw_edits = raw_edits[:MAX_EDITS]
        for idx, raw_edit in enumerate(raw_edits):
            field = f"edits[{idx}]"
            if not isinstance(raw_edit, Mapping):
                errors.append(_error("INVALID_EDIT", f"{field} must be an object"))
                continue
            op = raw_edit.get("op")
            if op not in MODE_A_OPS:
                errors.append(_error("INVALID_OP", f"{field}.op must be one of {sorted(MODE_A_OPS)}"))
                continue
            rel, err = _check_explicit_path(workspace, workspace_path, raw_edit.get("file"), field=f"{field}.file")
            if err:
                errors.append(err)
                continue
            if rel not in allowed_set:
                errors.append(_error("OUT_OF_SCOPE_EDIT", f"{field}: file is not in allowed_files: {rel}", path=rel))
                continue
            edit: dict[str, Any] = {"op": op, "file": rel}
            if op in ("replace_exact", "replace_block_by_anchor", "delete_file"):
                expected_sha = raw_edit.get("expected_file_sha256")
                if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha.lower()):
                    errors.append(_error("MISSING_EXPECTED_HASH", f"{field}.expected_file_sha256 must be sha256 hex"))
                else:
                    edit["expected_file_sha256"] = expected_sha.lower()
            else:
                expected_sha = raw_edit.get("expected_file_sha256")
                if expected_sha not in (None, ""):
                    errors.append(_error("UNEXPECTED_HASH", f"{field}: create_file must not set expected_file_sha256"))
            if op == "replace_exact":
                old_text = raw_edit.get("old_text")
                new_text = raw_edit.get("new_text")
                if not isinstance(old_text, str) or old_text == "":
                    errors.append(_error("INVALID_EDIT", f"{field}.old_text must be a non-empty string"))
                if not isinstance(new_text, str):
                    errors.append(_error("INVALID_EDIT", f"{field}.new_text must be a string"))
                occ = raw_edit.get("expected_occurrences", 1)
                if isinstance(occ, bool) or not isinstance(occ, int) or occ < 1 or occ > 20:
                    errors.append(_error("INVALID_EDIT", f"{field}.expected_occurrences must be 1..20"))
                else:
                    edit["expected_occurrences"] = int(occ)
                if isinstance(old_text, str) and isinstance(new_text, str):
                    if len(old_text) > 100000 or len(new_text) > 100000:
                        errors.append(_error("EDIT_TOO_LARGE", f"{field} text exceeds 100000 chars"))
                    edit["old_text"] = old_text
                    edit["new_text"] = new_text
            elif op == "replace_block_by_anchor":
                start_anchor = raw_edit.get("start_anchor")
                end_anchor = raw_edit.get("end_anchor")
                new_text = raw_edit.get("new_text")
                if not isinstance(start_anchor, str) or not start_anchor:
                    errors.append(_error("INVALID_EDIT", f"{field}.start_anchor must be a non-empty string"))
                if not isinstance(end_anchor, str) or not end_anchor:
                    errors.append(_error("INVALID_EDIT", f"{field}.end_anchor must be a non-empty string"))
                if not isinstance(new_text, str):
                    errors.append(_error("INVALID_EDIT", f"{field}.new_text must be a string"))
                if isinstance(start_anchor, str) and isinstance(end_anchor, str) and isinstance(new_text, str):
                    if len(start_anchor) > 10000 or len(end_anchor) > 10000 or len(new_text) > 100000:
                        errors.append(_error("EDIT_TOO_LARGE", f"{field} anchor/new_text too large"))
                    edit.update(
                        {
                            "start_anchor": start_anchor,
                            "end_anchor": end_anchor,
                            "new_text": new_text,
                        }
                    )
            elif op == "create_file":
                new_text = raw_edit.get("new_text")
                if new_text is None and "content" in raw_edit:
                    new_text = raw_edit.get("content")
                if not isinstance(new_text, str):
                    errors.append(_error("INVALID_EDIT", f"{field}.new_text must be a string"))
                elif len(new_text) > 100000:
                    errors.append(_error("EDIT_TOO_LARGE", f"{field}.new_text exceeds 100000 chars"))
                else:
                    edit["new_text"] = new_text
            elif op == "delete_file":
                pass
            edits.append(edit)

    normalized = {
        "loop_run_id": phase.get("loop_run_id"),
        "phase_id": phase.get("phase_id"),
        "mode": "A" if mode == "A" else mode,
        "allowed_files": allowed_files,
        "forbidden_actions": forbidden_actions,
        "pre_read": pre_read,
        "verify_cmds": compiled_verify,
        "abort_rules": abort_rules,
        "change_budget": change_budget,
        "notes_for_executor": notes,
        "edits": edits,
    }
    if mode == "B":
        normalized.update(
            {
                "runner_profile_id": runner_profile_id,
                "prompt": mode_b_prompt,
                "dynamic_flags": mode_b_dynamic_flags,
                "max_tool_steps": mode_b_max_tool_steps,
                "max_duration_s": mode_b_max_duration_s,
            }
        )
    return {"ok": len(errors) == 0, "errors": errors, "normalized": normalized if not errors else None}


def _file_changed_lines(old_raw: bytes, new_raw: bytes) -> str:
    try:
        old_text = old_raw.decode("utf-8", errors="ignore")
        new_text = new_raw.decode("utf-8", errors="ignore")
        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        added: list[str] = []
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
        for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
            if tag in ("replace", "insert"):
                added.extend(new_lines[j1:j2])
        return "\n".join(added)
    except Exception:
        return ""


def run_l1_checks(
    workspace: LoopWorkspace,
    workspace_path: str,
    *,
    savepoint_ref: str,
    order: Mapping[str, Any],
    diff_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic L1 boundary/syntax/budget/secret checks."""

    checks: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        info = dict(diff_info) if diff_info is not None else workspace.diff_against_savepoint(savepoint_ref)
    except LoopWorkspaceError as exc:
        return {
            "l1_passed": False,
            "checks": [{"name": "savepoint_diff", "passed": False, "detail": exc.message}],
            "errors": [{"code": exc.code, "message": exc.message}],
        }
    changed_files = list(info.get("changed_files") or [])
    diff_stat = dict(info.get("diff_stat") or {})
    allowed = set(order.get("allowed_files") or [])
    budget = order.get("change_budget") or {}

    # Scope check
    outside = [e["path"] for e in changed_files if e.get("path") not in allowed]
    checks.append(
        {
            "name": "scope_allowed_files",
            "passed": not outside,
            "detail": "all changed files are inside allowed_files" if not outside else f"outside: {outside}",
        }
    )
    if outside:
        errors.append(_error("OUT_OF_SCOPE_CHANGE", f"changed files outside allowed_files: {outside}"))

    # Sensitive / protected check
    blocked = [
        e["path"]
        for e in changed_files
        if is_protected_path(str(e.get("path") or "")) or is_sensitive_path(str(e.get("path") or ""))
    ]
    checks.append(
        {
            "name": "protected_paths",
            "passed": not blocked,
            "detail": "no protected/sensitive path changed" if not blocked else f"blocked: {blocked}",
        }
    )
    if blocked:
        errors.append(_error("PROTECTED_PATH_CHANGED", f"protected/sensitive paths changed: {blocked}"))

    # Budget check
    files_changed = int(diff_stat.get("files_changed") or len(changed_files))
    added_lines = int(diff_stat.get("added_lines") or 0)
    deleted_lines = int(diff_stat.get("deleted_lines") or 0)
    budget_errors: list[str] = []
    if files_changed > int(budget.get("max_files", MAX_ALLOWED_FILES)):
        budget_errors.append(f"files_changed {files_changed} > max_files {budget.get('max_files')}")
    if added_lines > int(budget.get("max_added_lines", 400)):
        budget_errors.append(f"added_lines {added_lines} > max_added_lines {budget.get('max_added_lines')}")
    if deleted_lines > int(budget.get("max_deleted_lines", 200)):
        budget_errors.append(f"deleted_lines {deleted_lines} > max_deleted_lines {budget.get('max_deleted_lines')}")
    if "max_changed_lines" in budget and (added_lines + deleted_lines) > int(budget["max_changed_lines"]):
        budget_errors.append(
            f"changed_lines {added_lines + deleted_lines} > max_changed_lines {budget['max_changed_lines']}"
        )
    checks.append(
        {
            "name": "change_budget",
            "passed": not budget_errors,
            "detail": "; ".join(budget_errors) if budget_errors else "within change_budget",
        }
    )
    if budget_errors:
        errors.append(_error("BUDGET_EXCEEDED", "; ".join(budget_errors)))

    # Syntax + secret scan on changed files
    syntax_errors: list[dict[str, Any]] = []
    secret_hits: list[str] = []
    for entry in changed_files:
        rel = str(entry.get("path") or "")
        if not entry.get("exists_after"):
            continue
        try:
            _root, resolved, _rel = workspace.resolve_path(workspace_path, rel)
            new_raw = resolved.read_bytes() if resolved.is_file() else b""
        except LoopWorkspaceError as exc:
            syntax_errors.append(_error("READ_FAILED", exc.message, path=rel))
            continue
        try:
            old_raw = b""
            manifest, sp_dir = workspace.load_savepoint(savepoint_ref)
            for item in manifest.get("files", []):
                if isinstance(item, Mapping) and item.get("path") == rel and item.get("backup"):
                    old_raw = (sp_dir / str(item["backup"])).read_bytes()
                    break
        except Exception:
            old_raw = b""
        if rel.lower().endswith(".py"):
            try:
                text = new_raw.decode("utf-8-sig")
                ast.parse(text, filename=rel)
            except Exception as exc:
                syntax_errors.append(_error("SYNTAX_ERROR", f"{rel}: {exc}", path=rel))
        elif rel.lower().endswith(".json"):
            try:
                json.loads(new_raw.decode("utf-8-sig"))
            except Exception as exc:
                syntax_errors.append(_error("JSON_SYNTAX_ERROR", f"{rel}: {exc}", path=rel))
        added_text = _file_changed_lines(old_raw, new_raw)
        if added_text and redact_secrets(added_text) != added_text:
            secret_hits.append(rel)
    checks.append(
        {
            "name": "syntax_check",
            "passed": not syntax_errors,
            "detail": "syntax ok" if not syntax_errors else "; ".join(e["message"] for e in syntax_errors),
        }
    )
    errors.extend(syntax_errors)
    checks.append(
        {
            "name": "secret_scan",
            "passed": not secret_hits,
            "detail": "no new secret patterns detected" if not secret_hits else f"secret patterns in: {secret_hits}",
        }
    )
    if secret_hits:
        errors.append(_error("SECRET_DETECTED", f"possible secret in added lines: {secret_hits}"))

    return {
        "l1_passed": len(errors) == 0,
        "checks": checks,
        "errors": errors,
        "diff_stat": diff_stat,
        "changed_files": [
            {
                "path": e.get("path"),
                "added": e.get("added", 0),
                "deleted": e.get("deleted", 0),
                "outside_allowed": e.get("path") not in allowed,
                "status": e.get("status"),
            }
            for e in changed_files
        ],
    }


def _clip_redacted_log(text: str, limit: int = MAX_LOG_CHARS) -> str:
    redacted = redact_secrets(text or "")
    if len(redacted) <= limit:
        return redacted
    return redacted[-limit:]


def run_l2_checks(
    workspace: LoopWorkspace,
    workspace_path: str,
    *,
    verify_cmds: list[Mapping[str, Any]],
    allowed_files: list[str] | None = None,
    root_override: str | os.PathLike[str] | None = None,
    cancel_event: Any = None,
    use_job: bool = True,
    max_output_bytes: int = 65536,
) -> dict[str, Any]:
    """Run pre-approved verify commands with shell=False and bounded time."""

    root = Path(root_override) if root_override is not None else workspace.workspace_root(workspace_path)
    checks: list[dict[str, Any]] = []
    logs: list[str] = []
    failed_exit: int | None = None
    for idx, spec in enumerate(verify_cmds or []):
        cmd_id = str(spec.get("cmd_id") or "")
        args = [str(a) for a in (spec.get("args") or [])]
        timeout_s = int(spec.get("timeout_s") or 120)
        name = f"{cmd_id}:{idx}"
        try:
            argv = build_verify_argv(
                cmd_id,
                args,
                workspace=workspace,
                workspace_path=workspace_path,
                allowed_files=allowed_files,
            )
        except Exception as exc:
            checks.append(
                {
                    "name": name,
                    "cmd_id": cmd_id,
                    "args": args,
                    "exit_code": -1,
                    "duration_ms": 0,
                    "passed": False,
                    "error": str(exc),
                    "stdout_tail_redacted": "",
                    "stderr_tail_redacted": "",
                }
            )
            if failed_exit is None:
                failed_exit = -1
            logs.append(f"[{name}] config error: {exc}")
            continue
        started = time.perf_counter()
        error_code: str | None = None
        try:
            if use_job and os.name == "nt":
                job_result = spawn_in_job(
                    argv,
                    cwd=str(root),
                    env=os.environ.copy(),
                    stdin_bytes=None,
                    timeout_s=timeout_s,
                    cancel_event=cancel_event,
                    max_output_bytes=max_output_bytes,
                )
                stdout = job_result.stdout or ""
                stderr = job_result.stderr or ""
                timed_out = bool(job_result.timed_out)
                error_code = job_result.error_code
                error_text = job_result.error
                if job_result.cancelled:
                    exit_code = 130
                    error_text = "cancelled"
                elif timed_out:
                    exit_code = 124
                    if not error_text:
                        error_text = f"timeout after {timeout_s}s"
                elif error_code:
                    exit_code = -1
                else:
                    exit_code = int(job_result.exit_code if job_result.exit_code is not None else -1)
            else:
                proc = subprocess.run(
                    argv,
                    cwd=str(root),
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=timeout_s,
                    shell=False,
                    **hidden_subprocess_kwargs(),
                )
                stdout = proc.stdout.decode("utf-8", errors="replace") if proc.stdout else ""
                stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
                exit_code = int(proc.returncode)
                timed_out = False
                error_text = None
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
            exit_code = 124
            timed_out = True
            error_text = f"timeout after {timeout_s}s"
        except Exception as exc:
            stdout = ""
            stderr = ""
            exit_code = -1
            timed_out = False
            error_text = str(exc)
        duration_ms = int((time.perf_counter() - started) * 1000)
        passed = exit_code == 0
        if not passed and failed_exit is None:
            failed_exit = exit_code if exit_code != 0 else 1
        stdout_tail = _clip_redacted_log(stdout)
        stderr_tail = _clip_redacted_log(stderr)
        check: dict[str, Any] = {
            "name": name,
            "cmd_id": cmd_id,
            "args": args,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "passed": passed,
            "stdout_tail_redacted": stdout_tail if not passed else stdout_tail[-1200:],
            "stderr_tail_redacted": stderr_tail if not passed else stderr_tail[-600:],
        }
        if timed_out:
            check["timeout"] = True
        if error_text:
            check["error"] = error_text
        if error_code:
            check["error_code"] = error_code
        checks.append(check)
        if not passed:
            logs.append(f"[{name}] exit={exit_code} {error_text or ''}\n{stderr_tail or stdout_tail}")
    l2_passed = all(bool(c.get("passed")) for c in checks)
    return {
        "l2_passed": l2_passed,
        "checks": checks,
        "verify_exit_code": 0 if l2_passed else (failed_exit if failed_exit is not None else 1),
        "log_excerpt_redacted": _clip_redacted_log("\n".join(logs)),
    }


def _test_key(suite_id: str, rel_file: str, class_or_suite: str, test_name: str) -> str:
    def _clean(value: Any) -> str:
        text = str(value or "").strip().replace("\\", "/")
        text = re.sub(r"\s+", " ", text)
        return text or "_"

    rel = _clean(rel_file)
    cls = _clean(class_or_suite)
    name = _clean(test_name)
    return f"{suite_id}::{rel}::{cls}::{name}"


def stable_test_key(
    suite_id: str,
    rel_file: str = "",
    class_or_suite: str = "",
    test_name: str = "",
    *,
    root: str | None = None,
) -> str:
    def _strip_root(value: str) -> str:
        text = str(value or "").strip().replace("\\", "/")
        if root:
            root_norm = str(root).replace("\\", "/").rstrip("/")
            if root_norm and text.lower().startswith(root_norm.lower() + "/"):
                text = text[len(root_norm) + 1 :]
        text = re.sub(r"^(?:[A-Za-z]:/|/)+", "", text)
        text = re.sub(r"\s+", " ", text)
        return text

    rel = _strip_root(rel_file)
    cls = _strip_root(class_or_suite)
    name = _strip_root(test_name)
    return _test_key(suite_id, rel, cls, name)


def parse_pytest_junit(
    source: str | bytes | os.PathLike[str],
    *,
    suite_id: str = "pytest",
    exit_code: int = 0,
    root: str | None = None,
) -> dict[str, Any]:
    """Parse pytest JUnit XML into normalized test keys and counts."""
    if isinstance(source, (bytes, bytearray)):
        xml_text = bytes(source).decode("utf-8", errors="replace")
    elif isinstance(source, os.PathLike):
        xml_text = Path(source).read_text(encoding="utf-8", errors="replace")
    else:
        text = str(source or "")
        if text.lstrip().startswith("<"):
            xml_text = text
        elif text and Path(text).is_file():
            xml_text = Path(text).read_text(encoding="utf-8", errors="replace")
        else:
            xml_text = text
    tests: dict[str, str] = {}
    nodeids: dict[str, dict[str, str]] = {}
    parse_error: str | None = None
    if not xml_text.strip():
        xml_text = "<testsuites />"
    try:
        root_el = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        root_el = None
        parse_error = f"junit parse error: {exc}"
    if root_el is not None:
        for tc in root_el.iter():
            if not str(tc.tag).lower().endswith("testcase"):
                continue
            name = str(tc.attrib.get("name") or "")
            classname = str(tc.attrib.get("classname") or tc.attrib.get("class") or "")
            rel_file = str(tc.attrib.get("file") or tc.attrib.get("filename") or "")
            if not rel_file and classname:
                parts = classname.replace("\\", "/").split("/")
                if parts and "." in parts[0] and len(parts) == 1:
                    # Python module-style classname, keep in class part for stability.
                    rel_file = ""
            child_tags = {str(child.tag).lower().rsplit("}", 1)[-1] for child in list(tc)}
            if "failure" in child_tags or "error" in child_tags:
                status = "failed"
            elif "skipped" in child_tags:
                status = "skipped"
            else:
                status = "passed"
            key = stable_test_key(
                suite_id,
                rel_file,
                classname,
                name,
                root=root,
            )
            tests[key] = status
            nodeids[key] = {"file": rel_file, "classname": classname, "name": name}
    failed = sorted(k for k, v in tests.items() if v == "failed")
    passed = sorted(k for k, v in tests.items() if v == "passed")
    skipped = sorted(k for k, v in tests.items() if v == "skipped")
    executed = sorted(set(failed) | set(passed))
    return {
        "suite_id": suite_id,
        "parser": "pytest_junit",
        "collected_count": len(tests),
        "executed_count": len(executed),
        "passed_count": len(passed),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "exit_code": int(exit_code),
        "failed_keys": failed,
        "passed_keys": passed,
        "skipped_keys": skipped,
        "executed_keys": executed,
        "tests": tests,
        "nodeids": nodeids,
        "parse_error": parse_error,
    }


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def parse_node_test_output(
    output: str | bytes,
    *,
    suite_id: str = "node",
    exit_code: int = 0,
    root: str | None = None,
) -> dict[str, Any]:
    """Parse node --test TAP and spec-reporter text output."""
    text = output.decode("utf-8", errors="replace") if isinstance(output, (bytes, bytearray)) else str(output or "")
    tests: dict[str, str] = {}
    nodeids: dict[str, dict[str, str]] = {}
    tap_ok = re.compile(r"^\s*(ok|not ok)\s+\d+\s*-\s*(.+?)\s*$")
    spec_line = re.compile(r"^\s*([✔✓]|[✖✗×]|-)\s+(.+?)\s*$")
    ms_suffix = re.compile(r"\s+\([0-9.]+m?s\)\s*$")
    for raw_line in text.splitlines():
        line = _ANSI_RE.sub("", raw_line).rstrip()
        if not line.strip():
            continue
        name: str | None = None
        status: str | None = None
        m = tap_ok.match(line)
        if m:
            directive = ""
            raw_name = m.group(2)
            if "#" in raw_name:
                raw_name, directive = raw_name.split("#", 1)
            directive = directive.strip().lower()
            name = raw_name.strip()
            if directive.startswith("skip") or directive.startswith("todo"):
                status = "skipped"
            elif m.group(1) == "ok":
                status = "passed"
            else:
                status = "failed"
        else:
            m2 = spec_line.match(line)
            if m2:
                symbol, raw_name = m2.group(1), m2.group(2)
                # Skip summary/progress lines or nested subtest headers accidentally matching.
                if raw_name.lower().startswith(("tests ", "pass ", "fail ", "skipped ", "cancelled ")):
                    continue
                name = ms_suffix.sub("", raw_name).strip()
                if not name:
                    continue
                if symbol == "✔" or symbol == "✓":
                    status = "passed"
                elif symbol == "-":
                    status = "skipped"
                else:
                    status = "failed"
        if name is None or status is None:
            continue
        key = stable_test_key(suite_id, "", "node", name, root=root)
        tests[key] = status
        nodeids[key] = {"file": "", "classname": "node", "name": name}
    failed = sorted(k for k, v in tests.items() if v == "failed")
    passed = sorted(k for k, v in tests.items() if v == "passed")
    skipped = sorted(k for k, v in tests.items() if v == "skipped")
    executed = sorted(set(failed) | set(passed))
    return {
        "suite_id": suite_id,
        "parser": "node_tap",
        "collected_count": len(tests),
        "executed_count": len(executed),
        "passed_count": len(passed),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "exit_code": int(exit_code),
        "failed_keys": failed,
        "passed_keys": passed,
        "skipped_keys": skipped,
        "executed_keys": executed,
        "tests": tests,
        "nodeids": nodeids,
        "parse_error": None,
    }


def compute_l3_config_hash(
    root: str | os.PathLike[str],
    *,
    extra_args: Sequence[Any] = (),
) -> str:
    root_path = Path(root)
    digest = hashlib.sha256()
    for name in (
        "pytest.ini",
        "pyproject.toml",
        "conftest.py",
        "setup.cfg",
        "tox.ini",
        "package.json",
    ):
        candidate = root_path / name
        digest.update(name.encode("utf-8"))
        if candidate.is_file():
            try:
                digest.update(candidate.read_bytes())
            except OSError:
                pass
    digest.update(json.dumps([str(a) for a in extra_args], separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def interpreter_signature(cmd_id: str) -> str:
    if cmd_id == "js_tests":
        node_exe = shutil.which("node") or "node"
        return f"node:{Path(node_exe).name}"
    return f"python:{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def _key_sets(result: Mapping[str, Any]) -> tuple[set[str], set[str], set[str]]:
    failed = {str(k) for k in (result.get("failed_keys") or [])}
    passed = {str(k) for k in (result.get("passed_keys") or [])}
    tests = result.get("tests")
    if isinstance(tests, Mapping):
        failed = {str(k) for k, v in tests.items() if str(v) in ("failed", "error")}
        passed = {str(k) for k, v in tests.items() if str(v) == "passed"}
    executed_raw = result.get("executed_keys")
    if executed_raw:
        executed = {str(k) for k in executed_raw}
    else:
        executed = set(failed) | set(passed)
    return failed, passed, executed


def rerun_new_regressions_once(
    new_regression_keys: Sequence[str],
    rerun_callback: Callable[[list[str]], Mapping[str, Any] | None] | None,
) -> dict[str, Any]:
    keys = sorted({str(k) for k in new_regression_keys})
    if rerun_callback is None:
        return {
            "ran": False,
            "new_regression_keys": keys,
            "result": None,
            "error": "rerun_callback_missing",
        }
    try:
        result = rerun_callback(keys)
        return {
            "ran": True,
            "new_regression_keys": keys,
            "result": result if isinstance(result, Mapping) else None,
            "error": None if isinstance(result, Mapping) else "rerun_result_invalid",
        }
    except Exception as exc:
        return {
            "ran": True,
            "new_regression_keys": keys,
            "result": None,
            "error": str(exc),
        }


def evaluate_l3_diff(
    baseline: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    missing_test_tolerance: int = 0,
    flaky_rerun_once: bool = True,
    rerun_callback: Callable[[list[str]], Mapping[str, Any] | None] | None = None,
    rerun_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare current suite result against cached baseline and classify regressions."""
    if not isinstance(baseline, Mapping):
        return {
            "l3_passed": None,
            "status": "baseline_missing",
            "error_code": "L3_BASELINE_MISSING",
            "detail": "L3 baseline is missing; collect or refresh baseline first",
            "new_regressions": [],
            "confirmed_new_failures": [],
            "fixed_tests": [],
            "still_failing": [],
            "missing_tests": [],
            "flaky_tests": [],
            "counts": {
                "baseline_failed": 0,
                "new_regressions": 0,
                "fixed_tests": 0,
                "still_failing": 0,
                "missing_tests": 0,
                "flaky_tests": 0,
            },
        }
    b_fail, b_pass, b_exec = _key_sets(baseline)
    cur = dict(current or {})
    p_fail, p_pass, p_exec = _key_sets(cur)
    current_exit = cur.get("exit_code")
    collected = cur.get("collected_count")
    if (
        cur.get("timed_out")
        or cur.get("parse_error")
        or current_exit in (2, 4, 5)
        or (isinstance(collected, int) and collected == 0)
        or (collected is None and len(p_exec) == 0 and cur.get("tests") == {})
    ):
        counts = {
            "baseline_failed": len(b_fail),
            "new_regressions": 0,
            "fixed_tests": 0,
            "still_failing": 0,
            "missing_tests": 0,
            "flaky_tests": 0,
        }
        return {
            "l3_passed": False,
            "status": "collection_error",
            "error_code": "L3_COLLECTION_ERROR",
            "detail": cur.get("parse_error") or "test collection failed or collected 0 tests",
            "new_regressions": [],
            "confirmed_new_failures": [],
            "fixed_tests": [],
            "still_failing": [],
            "missing_tests": [],
            "flaky_tests": [],
            "counts": counts,
            "exit_code": current_exit,
            "collected_count": collected,
        }
    new_regressions = sorted(p_fail - b_fail)
    fixed_tests = sorted(b_fail - p_fail)
    still_failing = sorted(p_fail & b_fail)
    missing_tests = sorted(b_pass - p_exec)
    flaky_passed: list[str] = []
    confirmed_new_failures = list(new_regressions)
    rerun_info: dict[str, Any] | None = None
    if new_regressions and flaky_rerun_once:
        if rerun_result is not None:
            rr = dict(rerun_result)
            rerun_info = {"ran": True, "result": rr, "error": None}
        elif rerun_callback is not None:
            rerun_info = rerun_new_regressions_once(new_regressions, rerun_callback)
            rr = rerun_info.get("result") if isinstance(rerun_info, Mapping) else None
        else:
            rr = None
        if isinstance(rr, Mapping) and rr:
            r_fail, r_pass, r_exec = _key_sets(rr)
            if "failed_keys" in rr or "passed_keys" in rr or "tests" in rr:
                passed_on_rerun = set(r_pass)
                if not passed_on_rerun and r_exec:
                    passed_on_rerun = set(r_exec - r_fail)
                if not passed_on_rerun and not r_exec:
                    passed_on_rerun = {k for k in new_regressions if k not in r_fail}
            else:
                passed_on_rerun = {k for k in new_regressions if k not in r_fail}
            flaky_passed = sorted(k for k in new_regressions if k in passed_on_rerun)
            confirmed_new_failures = sorted(k for k in new_regressions if k not in passed_on_rerun)
    tol = max(0, int(missing_test_tolerance or 0))
    if confirmed_new_failures:
        status = "fail_regression"
        error_code = "L3_CONFIRMED_REGRESSION"
        l3_passed = False
        detail = f"{len(confirmed_new_failures)} new regression(s) beyond baseline"
    elif len(missing_tests) > tol:
        status = "missing_tests"
        error_code = "L3_MISSING_TESTS"
        l3_passed = False
        detail = f"{len(missing_tests)} previously passing test(s) missing or skipped"
    elif flaky_passed:
        status = "warn_flaky"
        error_code = "L3_FLAKY_WARN"
        l3_passed = True
        detail = f"{len(flaky_passed)} flaky test(s) passed on single rerun; explicit acceptance required"
    else:
        status = "pass"
        error_code = None
        l3_passed = True
        detail = "L3 baseline diff passed"
    counts = {
        "baseline_failed": len(b_fail),
        "new_regressions": len(confirmed_new_failures),
        "fixed_tests": len(fixed_tests),
        "still_failing": len(still_failing),
        "missing_tests": len(missing_tests),
        "flaky_tests": len(flaky_passed),
    }
    return {
        "l3_passed": l3_passed,
        "status": status,
        "error_code": error_code,
        "detail": detail,
        "new_regressions": confirmed_new_failures,
        "confirmed_new_failures": confirmed_new_failures,
        "all_new_regressions": new_regressions,
        "fixed_tests": fixed_tests,
        "still_failing": still_failing,
        "missing_tests": missing_tests,
        "flaky_tests": flaky_passed,
        "counts": counts,
        "rerun": rerun_info,
        "exit_code": current_exit,
        "collected_count": collected,
    }


def _run_l3_command(
    argv: list[str],
    cwd: Path,
    timeout_s: int,
    *,
    cancel_event: Any = None,
    runner: Callable[[list[str], str, int], Any] | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    if runner is not None:
        raw = runner(argv, str(cwd), int(timeout_s))
        if isinstance(raw, Mapping):
            exit_code = raw.get("exit_code", raw.get("returncode", -1))
            stdout = raw.get("stdout", "")
            stderr = raw.get("stderr", "")
            timed_out = bool(raw.get("timed_out", False))
        else:
            exit_code = getattr(raw, "exit_code", getattr(raw, "returncode", -1))
            stdout = getattr(raw, "stdout", "")
            stderr = getattr(raw, "stderr", "")
            timed_out = bool(getattr(raw, "timed_out", False))
        if isinstance(stdout, (bytes, bytearray)):
            stdout = bytes(stdout).decode("utf-8", errors="replace")
        if isinstance(stderr, (bytes, bytearray)):
            stderr = bytes(stderr).decode("utf-8", errors="replace")
        return {
            "exit_code": 124 if timed_out else int(exit_code if exit_code is not None else -1),
            "stdout": str(stdout or ""),
            "stderr": str(stderr or ""),
            "timed_out": timed_out,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
    if os.name == "nt":
        job = spawn_in_job(
            argv,
            cwd=str(cwd),
            env=os.environ.copy(),
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            max_output_bytes=2 * 1024 * 1024,
        )
        exit_code = 124 if job.timed_out else int(job.exit_code if job.exit_code is not None else -1)
        if job.error_code:
            exit_code = -1
        return {
            "exit_code": exit_code,
            "stdout": job.stdout or "",
            "stderr": job.stderr or (job.error or ""),
            "timed_out": bool(job.timed_out),
            "error_code": job.error_code,
            "duration_ms": int(job.duration_ms or (time.perf_counter() - started) * 1000),
        }
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_s,
            shell=False,
            **hidden_subprocess_kwargs(),
        )
        return {
            "exit_code": int(proc.returncode),
            "stdout": (proc.stdout or b"").decode("utf-8", errors="replace"),
            "stderr": (proc.stderr or b"").decode("utf-8", errors="replace"),
            "timed_out": False,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "exit_code": 124,
            "stdout": (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or ""),
            "stderr": (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or ""),
            "timed_out": True,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }


def run_l3_suite(
    workspace: LoopWorkspace | None,
    workspace_path: str | os.PathLike[str],
    *,
    suite_id: str = "pytest",
    cmd_id: str = "pytest_targeted",
    args: Sequence[str] = (),
    timeout_s: int = 120,
    root_override: str | os.PathLike[str] | None = None,
    interpreter_sig: str | None = None,
    config_hash: str | None = None,
    cancel_event: Any = None,
    runner: Callable[[list[str], str, int], Any] | None = None,
) -> dict[str, Any]:
    """Execute one pytest/node suite and return parsed test-key result."""
    if root_override is not None:
        root = Path(root_override)
    elif workspace is not None:
        root = workspace.workspace_root(workspace_path)
    else:
        root = Path(workspace_path)
    arg_list = [str(a) for a in args]
    conf_hash = config_hash or compute_l3_config_hash(root, extra_args=arg_list)
    interp = interpreter_sig or interpreter_signature(cmd_id)
    if cmd_id == "pytest_targeted":
        with tempfile.TemporaryDirectory(prefix="ag_l3_") as td:
            xml_path = Path(td) / "junit.xml"
            argv = [sys.executable, "-m", "pytest", "-q", *arg_list, f"--junitxml={xml_path}"]
            run = _run_l3_command(
                argv, root, timeout_s, cancel_event=cancel_event, runner=runner
            )
            xml_text = ""
            if xml_path.is_file():
                try:
                    xml_text = xml_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    xml_text = ""
            parsed = parse_pytest_junit(
                xml_text, suite_id=suite_id, exit_code=int(run["exit_code"]), root=str(root)
            )
    elif cmd_id == "js_tests":
        node_exe = shutil.which("node") or "node"
        argv = [node_exe, "--test", *arg_list]
        run = _run_l3_command(argv, root, timeout_s, cancel_event=cancel_event, runner=runner)
        parsed = parse_node_test_output(
            f"{run.get('stdout', '')}\n{run.get('stderr', '')}",
            suite_id=suite_id,
            exit_code=int(run["exit_code"]),
            root=str(root),
        )
    else:
        parsed = parse_pytest_junit(
            "<testsuites />", suite_id=suite_id, exit_code=2, root=str(root)
        )
        run = {"exit_code": 2, "stdout": "", "stderr": f"unsupported L3 cmd_id: {cmd_id}", "timed_out": False, "duration_ms": 0}
    parsed.update(
        {
            "exit_code": int(run.get("exit_code", parsed.get("exit_code", -1))),
            "timed_out": bool(run.get("timed_out", False)),
            "duration_ms": int(run.get("duration_ms", 0)),
            "interpreter_sig": interp,
            "config_hash": conf_hash,
            "cmd_id": cmd_id,
            "stdout_tail_redacted": _clip_redacted_log(str(run.get("stdout", ""))[-2000:]),
            "stderr_tail_redacted": _clip_redacted_log(str(run.get("stderr", ""))[-2000:]),
        }
    )
    if run.get("error_code"):
        parsed["error_code"] = run["error_code"]
    return parsed


def collect_l3_baseline(
    workspace: LoopWorkspace | None,
    workspace_path: str | os.PathLike[str],
    *,
    suite_id: str = "pytest",
    cmd_id: str = "pytest_targeted",
    args: Sequence[str] = (),
    timeout_s: int = 120,
    root_override: str | os.PathLike[str] | None = None,
    interpreter_sig: str | None = None,
    config_hash: str | None = None,
    cancel_event: Any = None,
    runner: Callable[[list[str], str, int], Any] | None = None,
) -> dict[str, Any]:
    result = run_l3_suite(
        workspace,
        workspace_path,
        suite_id=suite_id,
        cmd_id=cmd_id,
        args=args,
        timeout_s=timeout_s,
        root_override=root_override,
        interpreter_sig=interpreter_sig,
        config_hash=config_hash,
        cancel_event=cancel_event,
        runner=runner,
    )
    result["suite_id"] = suite_id
    return result


def run_l3_checks(
    *,
    baseline: Mapping[str, Any] | None = None,
    current: Mapping[str, Any] | None = None,
    missing_test_tolerance: int = 0,
    flaky_rerun_once: bool = True,
    rerun_callback: Callable[[list[str]], Mapping[str, Any] | None] | None = None,
    rerun_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """L3 baseline diff gate. Empty inputs keep M1-compatible not_configured output."""
    if baseline is None and current is None:
        return {
            "l3_passed": None,
            "status": "not_configured",
            "detail": "No L3 baseline/current suite configured",
            "checks": [],
            "counts": {
                "baseline_failed": 0,
                "new_regressions": 0,
                "fixed_tests": 0,
                "still_failing": 0,
                "missing_tests": 0,
                "flaky_tests": 0,
            },
        }
    if current is None:
        return {
            "l3_passed": None,
            "status": "baseline_missing",
            "error_code": "L3_BASELINE_MISSING",
            "detail": "L3 baseline exists but current suite result is missing",
            "checks": [],
        }
    evaluated = evaluate_l3_diff(
        baseline,
        current,
        missing_test_tolerance=missing_test_tolerance,
        flaky_rerun_once=flaky_rerun_once,
        rerun_callback=rerun_callback,
        rerun_result=rerun_result,
    )
    evaluated["summary"] = dict(evaluated)
    evaluated["checks"] = [dict(evaluated["summary"])]
    return evaluated


def order_expected_hash_paths(order: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for raw in order.get("allowed_files") or []:
        if isinstance(raw, str) and raw:
            paths.append(raw.replace("\\", "/"))
    for item in order.get("pre_read") or []:
        if isinstance(item, Mapping) and isinstance(item.get("path"), str):
            paths.append(item["path"].replace("\\", "/"))
    return sorted(set(paths))


def compute_order_scope_hash(
    workspace: LoopWorkspace, workspace_path: str, order: Mapping[str, Any]
) -> str:
    return workspace.scope_hash(workspace_path, order_expected_hash_paths(order))


def stable_error_signature(code: str, message: str = "") -> str:
    """Normalize an error into a stable signature for retry/circuit-breaker."""

    cleaned = re.sub(r"\s+", " ", str(message or "")).strip().lower()
    cleaned = re.sub(r"0x[0-9a-f]+", "0x?", cleaned)
    cleaned = re.sub(r"\b\d+\b", "N", cleaned)
    raw = f"{code}:{cleaned[:240]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_test_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    name = Path(norm).name
    if norm.startswith("tests/") or "/tests/" in norm:
        return True
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    if ".test." in name or ".spec." in name or name.endswith("_test.mjs") or name.endswith("_test.js"):
        return True
    return False


def run_deterministic_pre_gate(
    ws_root: str | os.PathLike[str],
    changed_files: Sequence[str] | None = None,
    *,
    timeout_s: int = 120,
    cancel_event: Any = None,
    runner: Callable[[list[str], str, int], Any] | None = None,
    tool_lookup: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Run local zero-token deterministic checks before invoking LLM review."""

    root = Path(ws_root).expanduser().resolve()
    lookup = tool_lookup or shutil.which
    files: list[str] = []
    seen: set[str] = set()
    for raw in changed_files or []:
        rel = _norm_rel(raw)
        if rel and rel not in seen:
            seen.add(rel)
            files.append(rel)
    existing_files = [rel for rel in files if (root / rel).is_file()]
    py_files = [rel for rel in existing_files if Path(rel).suffix.lower() == ".py"]
    js_files = [rel for rel in existing_files if Path(rel).suffix.lower() in (".js", ".jsx", ".mjs", ".cjs")]
    ts_files = [rel for rel in existing_files if Path(rel).suffix.lower() in (".ts", ".tsx")]
    js_ts_files = js_files + ts_files

    checks: list[dict[str, Any]] = []

    def add_skipped(name: str, tool: str, status: str, argv: list[str] | None = None, detail: str = "") -> None:
        checks.append(
            {
                "name": name,
                "tool": tool,
                "argv": list(argv or []),
                "status": status,
                "exit_code": None,
                "output": detail,
                "duration_ms": 0,
            }
        )

    def run_check(name: str, tool: str, argv: list[str]) -> None:
        started = time.perf_counter()
        try:
            raw = _run_l3_command(
                argv,
                root,
                int(timeout_s),
                cancel_event=cancel_event,
                runner=runner,
            )
        except Exception as exc:
            checks.append(
                {
                    "name": name,
                    "tool": tool,
                    "argv": list(argv),
                    "status": "failed",
                    "exit_code": -1,
                    "output": _clip_redacted_log(str(exc), 1200),
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                }
            )
            return
        exit_code = int(raw.get("exit_code", -1))
        timed_out = bool(raw.get("timed_out"))
        combined = "\n".join(
            part for part in (str(raw.get("stdout") or ""), str(raw.get("stderr") or "")) if part.strip()
        )
        status = "passed" if (exit_code == 0 and not timed_out) else "failed"
        checks.append(
            {
                "name": name,
                "tool": tool,
                "argv": list(argv),
                "status": status,
                "exit_code": exit_code,
                "output": _clip_redacted_log(combined, 1200),
                "duration_ms": int(raw.get("duration_ms") or (time.perf_counter() - started) * 1000),
                "timed_out": timed_out,
            }
        )

    # git diff --check
    git_path = lookup("git")
    if not (root / ".git").exists():
        add_skipped("git_diff_check", "git", "skipped_not_git_repo", detail="workspace is not a git repository")
    elif not git_path:
        add_skipped("git_diff_check", "git", "skipped_tool_missing", ["git", "diff", "--check"])
    else:
        run_check("git_diff_check", "git", [git_path, "diff", "--check"])

    # Python static checks.
    if py_files:
        ruff_path = lookup("ruff")
        if ruff_path:
            run_check("ruff", "ruff", [ruff_path, "check", *py_files])
        else:
            add_skipped("ruff", "ruff", "skipped_tool_missing", ["ruff", "check", *py_files])
        mypy_path = lookup("mypy")
        if mypy_path:
            run_check("mypy", "mypy", [mypy_path, *py_files])
        else:
            add_skipped("mypy", "mypy", "skipped_tool_missing", ["mypy", *py_files])
    else:
        add_skipped("ruff", "ruff", "skipped_no_targets")
        add_skipped("mypy", "mypy", "skipped_no_targets")

    # JS/TS static checks.
    if js_files:
        eslint_path = lookup("eslint")
        if eslint_path:
            run_check("eslint", "eslint", [eslint_path, *js_files])
        else:
            add_skipped("eslint", "eslint", "skipped_tool_missing", ["eslint", *js_files])
    else:
        add_skipped("eslint", "eslint", "skipped_no_targets")

    if ts_files:
        tsc_path = lookup("tsc")
        if not (root / "tsconfig.json").exists():
            add_skipped("tsc", "tsc", "skipped_no_tsconfig", detail="tsconfig.json not found")
        elif tsc_path:
            run_check("tsc", "tsc", [tsc_path, "--noEmit"])
        else:
            add_skipped("tsc", "tsc", "skipped_tool_missing", ["tsc", "--noEmit"])
    else:
        add_skipped("tsc", "tsc", "skipped_no_targets")

    # Related pytest targets: changed test files plus obvious tests/test_<stem>.py.
    pytest_targets: list[str] = []
    for rel in files:
        suffix = Path(rel).suffix.lower()
        if suffix == ".py":
            if _is_test_path(rel) and (root / rel).is_file() and rel not in pytest_targets:
                pytest_targets.append(rel)
            else:
                stem = Path(rel).stem
                candidate = f"tests/test_{stem}.py"
                if (root / candidate).is_file() and candidate not in pytest_targets:
                    pytest_targets.append(candidate)
    if pytest_targets:
        run_check(
            "related_pytest",
            "pytest",
            [sys.executable, "-m", "pytest", "-q", *pytest_targets],
        )
    else:
        add_skipped("related_pytest", "pytest", "skipped_no_targets")

    node_targets: list[str] = []
    for rel in files:
        if Path(rel).suffix.lower() in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"):
            if _is_test_path(rel) and (root / rel).is_file() and rel not in node_targets:
                node_targets.append(rel)
    node_path = lookup("node")
    if node_targets and node_path:
        run_check("related_node_test", "node", [node_path, "--test", *node_targets])
    elif node_targets and not node_path:
        add_skipped("related_node_test", "node", "skipped_tool_missing", ["node", "--test", *node_targets])
    else:
        add_skipped("related_node_test", "node", "skipped_no_targets")

    failed_checks = [str(check["name"]) for check in checks if check.get("status") == "failed"]
    ran_checks = [str(check["name"]) for check in checks if check.get("status") == "passed"]
    ok = not failed_checks
    return {
        "ok": ok,
        "status": "PASS" if ok else "PRE_GATE_FAILED",
        "reason_code": None if ok else "PRE_GATE_FAILED",
        "checks": checks,
        "failed_checks": failed_checks,
        "ran_checks": ran_checks,
        "skipped_checks": [
            str(check["name"])
            for check in checks
            if str(check.get("status") or "").startswith("skipped_")
        ],
        "changed_files": files,
        "summary": {
            "total": len(checks),
            "passed": len(ran_checks),
            "failed": len(failed_checks),
            "skipped": sum(
                1 for check in checks if str(check.get("status") or "").startswith("skipped_")
            ),
        },
    }
