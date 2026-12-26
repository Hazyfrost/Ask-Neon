from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Mapping

from .loop_verifier import (
    _clip_redacted_log,
    collect_l3_baseline,
    compute_l3_config_hash,
    compute_order_scope_hash,
    evaluate_l3_diff,
    interpreter_signature,
    is_protected_path,
    run_l1_checks,
    run_l2_checks,
    run_l3_checks,
    run_l3_suite,
    stable_error_signature,
    validate_order_contract,
)
from .loop_workspace import (
    LoopWorkspace,
    LoopWorkspaceError,
    ShadowSandboxManager,
    _rel_is_sensitive,
    excerpt_around,
)
from .redactor import redact_secrets
from .win_job import spawn_in_job


class LoopExecutionError(RuntimeError):
    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.details}


def _failure(
    code: str,
    message: str,
    *,
    stage: str,
    zero_write: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured Mode-A preflight failure (before any disk write)."""

    err = {"code": code, "message": message}
    if extra:
        err.update(dict(extra))
    return {
        "ok": False,
        "code": code,
        "message": message,
        "stage": stage,
        "zero_write": bool(zero_write),
        "error": err,
        "error_sig": stable_error_signature(code, message),
    }


def apply_mode_a_order(
    workspace: LoopWorkspace,
    workspace_path: str,
    order: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply a validated Mode-A order deterministically.

    Two-phase: all edits are simulated in memory first. Any hash mismatch,
    zero/multi match, anchor problem or unexpected existing file aborts with
    ZERO disk writes and returns a redacted excerpt around the target.
    """

    edits = order.get("edits")
    if not isinstance(edits, list) or not edits:
        return _failure("MISSING_EDITS", "Mode A order has no edits", stage="preflight", zero_write=True)

    states: dict[str, dict[str, Any]] = {}
    edits_applied: list[dict[str, Any]] = []

    def _load_for_read(rel: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if rel in states:
            return states[rel], None
        try:
            text, raw_sha, used_crlf, had_bom, _resolved = workspace.read_text(workspace_path, rel)
        except LoopWorkspaceError as exc:
            return None, _failure(exc.code, exc.message, stage="preflight", zero_write=True, extra={"path": rel})
        state = {
            "exists": True,
            "orig_exists": True,
            "orig_sha": raw_sha,
            "orig_text": text,
            "text": text,
            "used_crlf": used_crlf,
            "had_bom": had_bom,
        }
        states[rel] = state
        return state, None

    for idx, raw_edit in enumerate(edits):
        if not isinstance(raw_edit, Mapping):
            return _failure("INVALID_EDIT", f"edits[{idx}] must be an object", stage="preflight", zero_write=True)
        op = str(raw_edit.get("op") or "")
        rel = workspace.normalize_path(str(raw_edit.get("file") or ""))
        field = f"edits[{idx}]"
        if not rel:
            return _failure("INVALID_EDIT", f"{field}.file is empty", stage="preflight", zero_write=True)

        if op == "create_file":
            if rel in states:
                if states[rel].get("exists"):
                    return _failure(
                        "FILE_ALREADY_EXISTS",
                        f"{field}: create_file target already exists: {rel}",
                        stage="preflight",
                        zero_write=True,
                        extra={"path": rel, "edit_index": idx},
                    )
            else:
                try:
                    _root, resolved, _rel = workspace.resolve_path(workspace_path, rel)
                    already_exists = resolved.exists()
                except LoopWorkspaceError as exc:
                    return _failure(exc.code, exc.message, stage="preflight", zero_write=True, extra={"path": rel})
                if already_exists:
                    return _failure(
                        "FILE_ALREADY_EXISTS",
                        f"{field}: create_file target already exists: {rel}",
                        stage="preflight",
                        zero_write=True,
                        extra={"path": rel, "edit_index": idx},
                    )
                states[rel] = {
                    "exists": False,
                    "orig_exists": False,
                    "orig_sha": None,
                    "orig_text": "",
                    "text": "",
                    "used_crlf": False,
                    "had_bom": False,
                }
            new_text = raw_edit.get("new_text")
            if new_text is None:
                new_text = raw_edit.get("content")
            if not isinstance(new_text, str):
                return _failure("INVALID_EDIT", f"{field}.new_text must be a string", stage="preflight", zero_write=True)
            states[rel]["text"] = new_text
            states[rel]["exists"] = True
            edits_applied.append(
                {"index": idx, "op": op, "file": rel, "status": "applied", "occurrences": 1}
            )
            continue

        state, load_error = _load_for_read(rel)
        if load_error is not None or state is None:
            return load_error or _failure("FILE_NOT_FOUND", f"file not found: {rel}", stage="preflight", zero_write=True, extra={"path": rel})

        expected_sha = raw_edit.get("expected_file_sha256")
        if not isinstance(expected_sha, str) or expected_sha.lower() != str(state.get("orig_sha") or "").lower():
            return _failure(
                "MODE_A_MATCH_FAILED",
                f"{field}: expected_file_sha256 does not match current file hash for {rel}",
                stage="preflight",
                zero_write=True,
                extra={
                    "reason": "hash_mismatch",
                    "path": rel,
                    "edit_index": idx,
                    "expected_file_sha256": expected_sha,
                    "actual_file_sha256": state.get("orig_sha"),
                    "actual_excerpt": excerpt_around(str(state.get("orig_text") or ""), "", radius=15),
                },
            )

        if op == "replace_exact":
            old_text = raw_edit.get("old_text")
            new_text = raw_edit.get("new_text")
            if not isinstance(old_text, str) or old_text == "" or not isinstance(new_text, str):
                return _failure("INVALID_EDIT", f"{field}: replace_exact requires old_text/new_text", stage="preflight", zero_write=True)
            expected_occ = raw_edit.get("expected_occurrences", 1)
            if isinstance(expected_occ, bool) or not isinstance(expected_occ, int) or expected_occ < 1:
                expected_occ = 1
            current_text = str(state.get("text") or "")
            actual_occ = current_text.count(old_text)
            if actual_occ != expected_occ:
                return _failure(
                    "MODE_A_MATCH_FAILED",
                    f"{field}: replace_exact expected {expected_occ} occurrence(s), found {actual_occ} in {rel}",
                    stage="preflight",
                    zero_write=True,
                    extra={
                        "reason": "occurrence_mismatch",
                        "path": rel,
                        "edit_index": idx,
                        "expected_occurrences": expected_occ,
                        "actual_occurrences": actual_occ,
                        "actual_excerpt": excerpt_around(current_text, old_text, radius=15),
                    },
                )
            state["text"] = current_text.replace(old_text, new_text, expected_occ)
            edits_applied.append(
                {
                    "index": idx,
                    "op": op,
                    "file": rel,
                    "status": "applied",
                    "occurrences": actual_occ,
                }
            )
            continue

        if op == "replace_block_by_anchor":
            start_anchor = raw_edit.get("start_anchor")
            end_anchor = raw_edit.get("end_anchor")
            new_text = raw_edit.get("new_text")
            if (
                not isinstance(start_anchor, str)
                or not start_anchor
                or not isinstance(end_anchor, str)
                or not end_anchor
                or not isinstance(new_text, str)
            ):
                return _failure("INVALID_EDIT", f"{field}: replace_block_by_anchor requires anchors/new_text", stage="preflight", zero_write=True)
            current_text = str(state.get("text") or "")
            start_count = current_text.count(start_anchor)
            end_count = current_text.count(end_anchor)
            if start_count != 1 or end_count != 1:
                return _failure(
                    "MODE_A_MATCH_FAILED",
                    f"{field}: anchors must match exactly once in {rel} (start={start_count}, end={end_count})",
                    stage="preflight",
                    zero_write=True,
                    extra={
                        "reason": "anchor_mismatch",
                        "path": rel,
                        "edit_index": idx,
                        "start_occurrences": start_count,
                        "end_occurrences": end_count,
                        "actual_excerpt": excerpt_around(current_text, start_anchor, radius=15),
                    },
                )
            start_idx = current_text.find(start_anchor)
            end_idx = current_text.find(end_anchor, start_idx + len(start_anchor))
            if end_idx < 0:
                return _failure(
                    "MODE_A_MATCH_FAILED",
                    f"{field}: end_anchor appears before start_anchor in {rel}",
                    stage="preflight",
                    zero_write=True,
                    extra={
                        "reason": "anchor_order",
                        "path": rel,
                        "edit_index": idx,
                        "actual_excerpt": excerpt_around(current_text, start_anchor, radius=15),
                    },
                )
            replaced_end = end_idx + len(end_anchor)
            state["text"] = current_text[:start_idx] + new_text + current_text[replaced_end:]
            edits_applied.append(
                {
                    "index": idx,
                    "op": op,
                    "file": rel,
                    "status": "applied",
                    "occurrences": 1,
                }
            )
            continue

        if op == "delete_file":
            if not state.get("exists"):
                return _failure("FILE_NOT_FOUND", f"{field}: delete_file target does not exist: {rel}", stage="preflight", zero_write=True, extra={"path": rel})
            state["exists"] = False
            state["text"] = ""
            edits_applied.append({"index": idx, "op": op, "file": rel, "status": "applied", "occurrences": 1})
            continue

        return _failure("INVALID_OP", f"{field}.op is not supported: {op}", stage="preflight", zero_write=True)

    # Commit phase: only changed files are written.
    changed: list[dict[str, Any]] = []
    for rel in sorted(states.keys()):
        state = states[rel]
        orig_exists = bool(state.get("orig_exists"))
        final_exists = bool(state.get("exists"))
        orig_text = str(state.get("orig_text") or "")
        final_text = str(state.get("text") or "")
        if orig_exists == final_exists and (not final_exists or orig_text == final_text):
            continue
        changed.append(
            {
                "path": rel,
                "existed_before": orig_exists,
                "exists_after": final_exists,
            }
        )

    written_paths: list[str] = []
    try:
        for item in changed:
            rel = item["path"]
            state = states[rel]
            if item["exists_after"]:
                workspace.write_text(
                    workspace_path,
                    rel,
                    str(state.get("text") or ""),
                    used_crlf=bool(state.get("used_crlf")),
                    had_bom=bool(state.get("had_bom")),
                )
            else:
                workspace.delete_file(workspace_path, rel)
            written_paths.append(rel)
    except LoopWorkspaceError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "stage": "commit",
            "zero_write": len(written_paths) == 0,
            "partial_write": bool(written_paths),
            "written_paths": written_paths,
            "edits_applied": edits_applied,
            "error": {"code": exc.code, "message": exc.message, **dict(exc.details or {})},
            "error_sig": stable_error_signature(exc.code, exc.message),
        }
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "ok": False,
            "code": "WRITE_FAILED",
            "message": str(exc),
            "stage": "commit",
            "zero_write": len(written_paths) == 0,
            "partial_write": bool(written_paths),
            "written_paths": written_paths,
            "edits_applied": edits_applied,
            "error": {"code": "WRITE_FAILED", "message": str(exc)},
            "error_sig": stable_error_signature("WRITE_FAILED", str(exc)),
        }

    return {
        "ok": True,
        "stage": "applied",
        "mode_used": "A",
        "edits_applied": edits_applied,
        "written_paths": written_paths,
        "changed_paths": [c["path"] for c in changed],
    }


class WorkspaceWriteLock:
    """Process-wide + cross-process non-blocking write lock for one workspace."""

    _registry_guard = threading.Lock()
    _thread_locks: dict[str, threading.Lock] = {}

    def __init__(
        self,
        workspace_path: str,
        *,
        lock_root: str | os.PathLike[str] | None = None,
        timeout_s: float = 0.0,
    ) -> None:
        self.workspace_path = str(workspace_path)
        self.timeout_s = max(0.0, float(timeout_s or 0.0))
        if lock_root is not None:
            self.lock_root = Path(lock_root).expanduser().resolve()
        else:
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                self.lock_root = (Path(local_app) / "AgAdvisor" / "locks").resolve()
            else:
                self.lock_root = (Path.home() / ".ag-advisor" / "locks").resolve()
        self._key = os.path.normcase(os.path.realpath(os.path.abspath(self.workspace_path)))
        self._thread_lock: threading.Lock | None = None
        self._file_obj: Any = None
        self._acquired = False

    def _file_lock_path(self) -> Path:
        digest = hashlib.sha256(self._key.encode("utf-8")).hexdigest()[:24]
        return self.lock_root / f"ws_{digest}.lock"

    def acquire(self, timeout_s: float | None = None) -> "WorkspaceWriteLock":
        wait_for = self.timeout_s if timeout_s is None else max(0.0, float(timeout_s))
        deadline = time.monotonic() + wait_for
        while True:
            with self._registry_guard:
                tlock = self._thread_locks.get(self._key)
                if tlock is None:
                    tlock = threading.Lock()
                    self._thread_locks[self._key] = tlock
            got_thread = tlock.acquire(blocking=False)
            if got_thread:
                f = None
                try:
                    try:
                        self.lock_root.mkdir(parents=True, exist_ok=True)
                        f = open(self._file_lock_path(), "a+b")
                        f.seek(0, os.SEEK_END)
                        if f.tell() == 0:
                            f.write(b"\0")
                            f.flush()
                        f.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        try:
                            if f is not None:
                                f.close()
                        except OSError:
                            pass
                        tlock.release()
                        raise
                    self._thread_lock = tlock
                    self._file_obj = f
                    self._acquired = True
                    return self
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise LoopExecutionError(
                            "APPLY_LOCK_BUSY",
                            f"workspace write lock is busy: {self.workspace_path}",
                            original_error=str(exc),
                        ) from exc
                    time.sleep(0.05)
                    continue
            if time.monotonic() >= deadline:
                raise LoopExecutionError(
                    "APPLY_LOCK_BUSY",
                    f"workspace write lock is busy: {self.workspace_path}",
                )
            time.sleep(0.05)

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        f = self._file_obj
        self._file_obj = None
        if f is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    f.seek(0)
                    try:
                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                try:
                    f.close()
                except OSError:
                    pass
        tlock = self._thread_lock
        self._thread_lock = None
        if tlock is not None:
            try:
                tlock.release()
            except RuntimeError:
                pass

    def __enter__(self) -> "WorkspaceWriteLock":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


_SHELL_META = re.compile(r"[|&;$`><\r\n\x00]")


def _profile_allowed_flags(profile: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw_allowed = profile.get("allowed_dyn_flags") or {}
    allowed: dict[str, dict[str, Any]] = {}
    if isinstance(raw_allowed, Mapping):
        for flag_name, spec in raw_allowed.items():
            if isinstance(spec, Mapping):
                allowed[str(flag_name)] = dict(spec)
            elif isinstance(spec, int) and not isinstance(spec, bool):
                allowed[str(flag_name)] = {"max": int(spec)}
            elif isinstance(spec, str):
                allowed[str(flag_name)] = {"type": spec}
            else:
                allowed[str(flag_name)] = {}
    elif isinstance(raw_allowed, (list, tuple, set)):
        for flag_name in raw_allowed:
            allowed[str(flag_name)] = {}
    return allowed


def validate_mode_b_order(
    order: Mapping[str, Any],
    config: Any,
    *,
    workspace_strategy: str = "shadow_copy",
) -> dict[str, Any]:
    """Revalidate Mode-B order fields against daemon-owned runner profiles."""
    if not bool(getattr(config, "deep_loop_mode_b_enabled", False)):
        raise LoopExecutionError("MODE_B_DISABLED", "Mode B is disabled")
    if workspace_strategy != "shadow_copy":
        raise LoopExecutionError(
            "WORKSPACE_STRATEGY_UNSUPPORTED",
            "Mode B requires workspace_strategy='shadow_copy'",
        )
    if order.get("mode") not in (None, "B"):
        raise LoopExecutionError("INVALID_MODE", "Mode B executor requires mode='B'")
    for forbidden in ("argv", "command", "cmd", "shell", "executable", "exe"):
        if forbidden in order:
            raise LoopExecutionError(
                "MODE_B_ARG_DENIED", f"free-form field is forbidden in Mode B: {forbidden}"
            )
    runners = getattr(config, "deep_loop_mode_b_runners", {}) or {}
    runner_id = order.get("runner_profile_id")
    if not isinstance(runner_id, str) or not runner_id.strip():
        raise LoopExecutionError("MODE_B_RUNNER_NOT_ALLOWED", "runner_profile_id is required")
    profile = runners.get(runner_id.strip()) if isinstance(runners, Mapping) else None
    if not isinstance(profile, Mapping):
        raise LoopExecutionError(
            "MODE_B_RUNNER_NOT_ALLOWED", f"runner profile not allowed: {runner_id}"
        )
    exe = profile.get("exe")
    if not isinstance(exe, str) or not exe.strip() or _SHELL_META.search(exe) or "\x00" in exe:
        raise LoopExecutionError("MODE_B_RUNNER_NOT_ALLOWED", "runner profile executable invalid")
    exe = exe.strip()
    fixed_args_raw = profile.get("fixed_args") or []
    if not isinstance(fixed_args_raw, (list, tuple)):
        raise LoopExecutionError("MODE_B_RUNNER_NOT_ALLOWED", "runner fixed_args must be a list")
    fixed_args: list[str] = []
    for item in fixed_args_raw:
        if not isinstance(item, str) or "\x00" in item or "\r" in item or "\n" in item:
            raise LoopExecutionError("MODE_B_ARG_DENIED", "invalid runner fixed_arg")
        fixed_args.append(item)
    allowed = _profile_allowed_flags(profile)
    raw_dyn = order.get("dynamic_flags") or {}
    if raw_dyn is None:
        raw_dyn = {}
    if not isinstance(raw_dyn, Mapping):
        raise LoopExecutionError("MODE_B_ARG_DENIED", "dynamic_flags must be an object")
    dyn_norm: dict[str, Any] = {}
    tokens: list[str] = []
    for flag_name_raw, raw_val in raw_dyn.items():
        flag_name = str(flag_name_raw)
        if _SHELL_META.search(flag_name) or flag_name not in allowed:
            raise LoopExecutionError(
                "MODE_B_ARG_DENIED", f"dynamic flag is not allowed: {flag_name}"
            )
        spec = allowed.get(flag_name) or {}
        if isinstance(raw_val, str) and _SHELL_META.search(raw_val):
            raise LoopExecutionError(
                "MODE_B_ARG_DENIED", f"shell metacharacters denied for {flag_name}"
            )
        if isinstance(raw_val, bool) and spec.get("type") != "bool":
            raise LoopExecutionError("MODE_B_ARG_DENIED", f"boolean denied for {flag_name}")
        if spec.get("type") == "int" or "max" in spec:
            try:
                if isinstance(raw_val, bool):
                    raise ValueError("bool")
                int_val = int(raw_val)
            except (TypeError, ValueError) as exc:
                raise LoopExecutionError(
                    "MODE_B_ARG_DENIED", f"{flag_name} must be an integer"
                ) from exc
            max_val = spec.get("max")
            if int_val < 0 or (isinstance(max_val, int) and int_val > max_val):
                raise LoopExecutionError("MODE_B_ARG_DENIED", f"{flag_name} out of range")
            dyn_norm[flag_name] = int_val
            tokens.extend([flag_name, str(int_val)])
        else:
            if isinstance(raw_val, str) and len(raw_val) > 200:
                raise LoopExecutionError("MODE_B_ARG_DENIED", f"{flag_name} value too long")
            if raw_val is False or raw_val is None:
                continue
            dyn_norm[flag_name] = raw_val
            if raw_val is True:
                tokens.append(flag_name)
            else:
                tokens.extend([flag_name, str(raw_val)])
    prompt = order.get("prompt", order.get("prompt_text", ""))
    if not isinstance(prompt, str) or not prompt.strip():
        raise LoopExecutionError("INVALID_PROMPT", "Mode B prompt is required")
    if len(prompt) > 8000:
        raise LoopExecutionError("PROMPT_TOO_LONG", "Mode B prompt exceeds 8000 chars")
    max_steps = order.get("max_tool_steps")
    if max_steps is not None:
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1 or max_steps > 1000:
            raise LoopExecutionError("MODE_B_ARG_DENIED", "max_tool_steps must be 1..1000")
    max_duration = order.get("max_duration_s")
    if max_duration is not None:
        if isinstance(max_duration, bool) or not isinstance(max_duration, int) or max_duration < 1 or max_duration > 3600:
            raise LoopExecutionError("MODE_B_ARG_DENIED", "max_duration_s must be 1..3600")
    return {
        "runner_profile_id": runner_id.strip(),
        "exe": exe,
        "fixed_args": fixed_args,
        "dynamic_flags": dyn_norm,
        "dynamic_flag_tokens": tokens,
        "prompt": prompt,
        "max_tool_steps": max_steps,
        "max_duration_s": max_duration,
        "profile": dict(profile),
    }


def _sanitize_mode_b_env(shadow_root: Path, work_dir: Path) -> dict[str, str]:
    def _get(name: str) -> str | None:
        for key, value in os.environ.items():
            if key.lower() == name.lower():
                return value
        return None

    env: dict[str, str] = {}
    for key in ("PATH", "SystemRoot", "SystemDrive", "PATHEXT", "PYTHONPATH"):
        value = _get(key)
        if value is not None:
            env[key] = value
    tmp_dir = shadow_root / ".ag_tmp"
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["PYTHONPATH"] = str(work_dir)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _format_mode_b_log(job: Any) -> str:
    stdout = redact_secrets(str(getattr(job, "stdout", "") or ""))
    stderr = redact_secrets(str(getattr(job, "stderr", "") or ""))
    parts: list[str] = []
    if stdout:
        parts.append(f"stdout:\n{stdout}")
    if stderr:
        parts.append(f"stderr:\n{stderr}")
    text = "\n".join(parts)
    if getattr(job, "stdout_truncated", False) or getattr(job, "stderr_truncated", False):
        text += (
            f"\n[output truncated head+tail: raw_stdout={getattr(job, 'stdout_bytes', 0)} "
            f"raw_stderr={getattr(job, 'stderr_bytes', 0)} bytes]"
        )
    if len(text) <= 4000:
        return text
    return text[:1800] + "\n...[log clipped]...\n" + text[-1800:]


def _manifest_changed_paths(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    changed: set[str] = set()
    bf = before.get("files") or {}
    af = after.get("files") or {}
    for rel in set(bf) | set(af):
        old = bf.get(rel)
        new = af.get(rel)
        if old is None or new is None or old.get("sha256") != new.get("sha256"):
            changed.add(str(rel))
    bs = before.get("sensitive") or {}
    as_ = after.get("sensitive") or {}
    for rel in set(bs) | set(as_):
        if bs.get(rel) != as_.get(rel):
            changed.add(str(rel))
    return sorted(changed)


def _pretty_diff_excerpt(old_text: str, new_text: str, path: str, limit: int = 1200) -> str:
    if old_text == new_text:
        return ""
    diff = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
            n=2,
        )
    )
    if not diff:
        return ""
    return redact_secrets("\n".join(diff))[:limit]


def _shadow_diff_details(
    shadow: Mapping[str, Any],
    diff: Mapping[str, Any],
    *,
    changed_files_override: list[str] | None = None,
) -> dict[str, Any]:
    shadow_root = Path(str(shadow.get("shadow_path") or ""))
    work_dir = shadow_root / "work"
    base_dir = shadow_root / "base"
    changes = diff.get("changes") or {}
    changed_files = list(changed_files_override) if changed_files_override is not None else list(diff.get("changed_paths") or [])
    added_total = 0
    deleted_total = 0
    excerpts: list[str] = []
    for rel in changed_files:
        change = changes.get(rel)
        if change is None:
            continue
        base_path = base_dir / rel
        work_path = work_dir / rel
        try:
            old_raw = base_path.read_bytes() if base_path.is_file() else b""
            new_raw = work_path.read_bytes() if work_path.is_file() else b""
            old_text = old_raw.decode("utf-8", errors="replace")
            new_text = new_raw.decode("utf-8", errors="replace")
        except OSError:
            old_text = ""
            new_text = ""
        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        # Count +/- lines using difflib against baseline/work.
        for line in difflib.ndiff(old_lines, new_lines):
            if line.startswith("+ "):
                added_total += 1
            elif line.startswith("- "):
                deleted_total += 1
        excerpt = _pretty_diff_excerpt(old_text, new_text, rel, limit=800)
        if excerpt:
            excerpts.append(excerpt)
    excerpt_text = redact_secrets("\n".join(excerpts))
    if len(excerpt_text) > 4000:
        excerpt_text = excerpt_text[:4000]
    return {
        "changed_files": changed_files,
        "diff_stat": {
            "files_changed": len(changed_files),
            "added_lines": added_total,
            "deleted_lines": deleted_total,
        },
        "added_lines": added_total,
        "deleted_lines": deleted_total,
        "diff_excerpt_redacted": excerpt_text,
    }


def _shadow_l1_checks(
    order: Mapping[str, Any],
    shadow: Mapping[str, Any],
    diff: Mapping[str, Any],
    details: Mapping[str, Any],
    *,
    budget_exceeded: bool = False,
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    allowed = set(str(p).replace("\\", "/") for p in (order.get("allowed_files") or []))
    changed_paths = list(diff.get("changed_paths") or [])
    for rel in changed_paths:
        norm = str(rel).replace("\\", "/")
        if norm not in allowed:
            errors.append({"code": "MODE_B_OUT_OF_SCOPE", "message": f"out of scope change: {norm}", "path": norm})
        elif is_protected_path(norm):
            errors.append({"code": "PROTECTED_PATH_CHANGED", "message": f"protected path changed: {norm}", "path": norm})
        elif _rel_is_sensitive(norm):
            errors.append({"code": "PROTECTED_PATH_CHANGED", "message": f"sensitive path changed: {norm}", "path": norm})
    if budget_exceeded:
        errors.append({"code": "MODE_B_BUDGET_EXCEEDED", "message": "shadow change exceeds change_budget"})
    checks.append({"name": "scope_and_budget", "passed": not errors})
    shadow_root = Path(str(shadow.get("shadow_path") or ""))
    work_dir = shadow_root / "work"
    base_dir = shadow_root / "base"
    for rel in changed_paths:
        norm = str(rel).replace("\\", "/")
        work_path = work_dir / norm
        if not work_path.is_file():
            continue
        suffix = Path(norm).suffix.lower()
        if suffix in (".py", ".json") or suffix == ".json":
            try:
                text = work_path.read_text(encoding="utf-8", errors="replace")
                if suffix == ".py":
                    ast.parse(text)
                else:
                    json.loads(text)
                checks.append({"name": f"syntax:{norm}", "passed": True})
            except SyntaxError as exc:
                code = "SYNTAX_ERROR" if suffix == ".py" else "JSON_SYNTAX_ERROR"
                errors.append({"code": code, "message": f"{code}: {exc}", "path": norm})
                checks.append({"name": f"syntax:{norm}", "passed": False})
            except Exception as exc:
                errors.append({"code": "JSON_SYNTAX_ERROR", "message": f"JSON_SYNTAX_ERROR: {exc}", "path": norm})
                checks.append({"name": f"syntax:{norm}", "passed": False})
        base_path = base_dir / norm
        try:
            old_lines = (
                base_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if base_path.is_file()
                else []
            )
            new_lines = work_path.read_text(encoding="utf-8", errors="replace").splitlines()
            added_lines = [
                line[2:]
                for line in difflib.ndiff(old_lines, new_lines)
                if line.startswith("+ ")
            ]
            added_text = "\n".join(added_lines)
            if added_text and redact_secrets(added_text) != added_text:
                errors.append(
                    {
                        "code": "SECRET_DETECTED",
                        "message": "possible secret in added lines",
                        "path": norm,
                    }
                )
                checks.append({"name": f"secret_scan:{norm}", "passed": False})
            else:
                checks.append({"name": f"secret_scan:{norm}", "passed": True})
        except OSError:
            pass
    return {"l1_passed": not errors, "checks": checks, "errors": errors}


class LoopExecutor:
    """Background executor for Mode-A orders.

    One serialized worker lane per workspace_path; every job runs in a daemon
    thread so FastAPI asyncio loops are never blocked and process exit is not
    held hostage by a stuck verify process.
    """

    def __init__(self, workspace: LoopWorkspace | None = None, config: Any | None = None) -> None:
        if workspace is None:
            if config is None:
                raise ValueError("LoopExecutor requires workspace or config")
            workspace = LoopWorkspace(config)
        self.workspace = workspace
        self.config = getattr(workspace, "config", config)
        self._shadow_manager = ShadowSandboxManager(workspace) if hasattr(workspace, "shadow_root") else None
        self._lock = threading.RLock()
        self._workspace_locks: dict[str, threading.Lock] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._closed = False

    def _workspace_lock(self, workspace_path: str) -> threading.Lock:
        key = str(workspace_path or "").replace("\\", "/").lower()
        with self._lock:
            lock = self._workspace_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._workspace_locks[key] = lock
            return lock

    def is_enabled(self) -> bool:
        return not self._closed

    def _run_order_inner(
        self,
        *,
        workspace_path: str,
        order: Mapping[str, Any],
        savepoint_ref: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run one Mode-A order synchronously (caller handles serialization)."""

        started = time.perf_counter()
        canonical_order = dict(order)
        ws_lock = self._workspace_lock(workspace_path)
        with ws_lock:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "status": "aborted",
                    "stage": "cancelled",
                    "mode_used": "A",
                    "restored_from_savepoint": False,
                    "failure_reason": "cancelled before execution",
                    "error_sig": stable_error_signature("CANCELLED", "cancelled before execution"),
                    "suggested_next": "retry_order",
                    "edits_applied": [],
                    "changed_files": [],
                    "diff_stat": {},
                    "diff_excerpt_redacted": "",
                    "log_excerpt_redacted": "",
                    "l1_l2_l3": {},
                    "verify_exit_code": None,
                    "post_snapshot_hash": "",
                    "duration_ms": 0,
                }

            apply_result = apply_mode_a_order(self.workspace, workspace_path, canonical_order)
            if not apply_result.get("ok"):
                restored = False
                restore_error = None
                if apply_result.get("stage") == "commit":
                    # Some files may be written already; an order applies as a whole.
                    try:
                        self.workspace.restore_savepoint(savepoint_ref)
                        restored = True
                    except Exception as exc:
                        restore_error = f"{type(exc).__name__}: {exc}"
                duration_ms = int((time.perf_counter() - started) * 1000)
                l3 = run_l3_checks()
                l1 = {
                    "l1_passed": False,
                    "checks": [],
                    "errors": [apply_result.get("error") or {"code": apply_result.get("code"), "message": apply_result.get("message")}],
                    "skipped_reason": "mode_a_preflight_failed",
                }
                return {
                    "status": "failed",
                    "stage": str(apply_result.get("stage") or "preflight"),
                    "mode_used": "A",
                    "restored_from_savepoint": restored,
                    "restore_error": restore_error,
                    "zero_write": restored or bool(apply_result.get("zero_write")),
                    "partial_write": not restored and bool(apply_result.get("partial_write")),
                    "failure_reason": str(apply_result.get("message") or "Mode A edit failed"),
                    "error_sig": apply_result.get("error_sig"),
                    "error_detail": apply_result.get("error"),
                    "edits_applied": list(apply_result.get("edits_applied") or []),
                    "changed_files": [],
                    "diff_stat": {},
                    "diff_excerpt_redacted": "",
                    "log_excerpt_redacted": "",
                    "l1_l2_l3": {"l1": l1, "l2": None, "l3": l3},
                    "verify_exit_code": None,
                    "post_snapshot_hash": "",
                    "suggested_next": "retry_order",
                    "duration_ms": duration_ms,
                }

            # Writes (or a validated no-op apply) have happened; from here any
            # failure must restore the in-place savepoint.
            def _restore(reason: str) -> tuple[bool, str | None, list[str]]:
                try:
                    restored = self.workspace.restore_savepoint(savepoint_ref)
                    return True, None, restored
                except Exception as exc:  # pragma: no cover - defensive
                    return False, f"{type(exc).__name__}: {exc}", []

            def _aborted_or_failed(
                *,
                stage: str,
                failure_reason: str,
                error_sig: str,
                l1: dict[str, Any] | None,
                l2: dict[str, Any] | None,
                l3: dict[str, Any] | None,
                changed_files: list[Any],
                diff_stat: dict[str, Any],
                diff_excerpt: str,
                log_excerpt: str,
                verify_exit_code: int | None,
                status: str = "failed",
                suggested_next: str = "retry_order",
            ) -> dict[str, Any]:
                restored_ok, restore_error, restored_files = _restore(failure_reason)
                return {
                    "status": status,
                    "stage": stage,
                    "mode_used": "A",
                    "restored_from_savepoint": restored_ok,
                    "restored_files": restored_files,
                    "restore_error": restore_error,
                    "failure_reason": failure_reason,
                    "error_sig": error_sig,
                    "edits_applied": list(apply_result.get("edits_applied") or []),
                    "changed_files": changed_files,
                    "diff_stat": diff_stat,
                    "diff_excerpt_redacted": diff_excerpt,
                    "log_excerpt_redacted": log_excerpt,
                    "l1_l2_l3": {"l1": l1, "l2": l2, "l3": l3},
                    "verify_exit_code": verify_exit_code,
                    "post_snapshot_hash": "",
                    "suggested_next": suggested_next,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                }

            try:
                diff_info = self.workspace.diff_against_savepoint(savepoint_ref)
            except Exception as exc:
                return _aborted_or_failed(
                    stage="diff",
                    failure_reason=f"savepoint diff failed: {exc}",
                    error_sig=stable_error_signature("DIFF_FAILED", str(exc)),
                    l1=None,
                    l2=None,
                    l3=run_l3_checks(),
                    changed_files=[],
                    diff_stat={},
                    diff_excerpt="",
                    log_excerpt="",
                    verify_exit_code=None,
                )

            changed_files = list(diff_info.get("changed_files") or [])
            diff_stat = dict(diff_info.get("diff_stat") or {})
            diff_excerpt = str(diff_info.get("diff_excerpt_redacted") or "")

            try:
                l1 = run_l1_checks(
                    self.workspace,
                    workspace_path,
                    savepoint_ref=savepoint_ref,
                    order=canonical_order,
                    diff_info=diff_info,
                )
            except Exception as exc:  # pragma: no cover - defensive
                l1 = {
                    "l1_passed": False,
                    "checks": [],
                    "errors": [{"code": "L1_EXCEPTION", "message": str(exc)}],
                }
            if not l1.get("l1_passed"):
                errs = list(l1.get("errors") or [])
                first = errs[0] if errs else {"code": "L1_FAILED", "message": "L1 checks failed"}
                reason = str(first.get("message") or first.get("code") or "L1 checks failed")
                return _aborted_or_failed(
                    stage="l1",
                    failure_reason=f"L1: {reason}",
                    error_sig=stable_error_signature(str(first.get("code") or "L1_FAILED"), reason),
                    l1=l1,
                    l2=None,
                    l3=run_l3_checks(),
                    changed_files=changed_files,
                    diff_stat=diff_stat,
                    diff_excerpt=diff_excerpt,
                    log_excerpt="",
                    verify_exit_code=None,
                )

            if cancel_event is not None and cancel_event.is_set():
                return _aborted_or_failed(
                    stage="cancelled",
                    failure_reason="cancelled before L2 verification",
                    error_sig=stable_error_signature("CANCELLED", "cancelled before L2 verification"),
                    l1=l1,
                    l2=None,
                    l3=run_l3_checks(),
                    changed_files=changed_files,
                    diff_stat=diff_stat,
                    diff_excerpt=diff_excerpt,
                    log_excerpt="",
                    verify_exit_code=None,
                    status="aborted",
                )

            try:
                l2 = run_l2_checks(
                    self.workspace,
                    workspace_path,
                    verify_cmds=list(canonical_order.get("verify_cmds") or []),
                    allowed_files=list(canonical_order.get("allowed_files") or []),
                )
            except Exception as exc:  # pragma: no cover - defensive
                l2 = {
                    "l2_passed": False,
                    "checks": [],
                    "verify_exit_code": -1,
                    "log_excerpt_redacted": f"L2 exception: {exc}",
                }

            log_excerpt = str(l2.get("log_excerpt_redacted") or "")
            if not l2.get("l2_passed"):
                failed_checks = [c for c in (l2.get("checks") or []) if not c.get("passed")]
                if failed_checks:
                    c0 = failed_checks[0]
                    sig_msg = "\n".join(
                        [
                            str(c0.get("cmd_id") or c0.get("name") or "verify"),
                            str(c0.get("exit_code")),
                            str(c0.get("stderr_tail_redacted") or c0.get("stdout_tail_redacted") or c0.get("error") or ""),
                        ]
                    )
                else:
                    sig_msg = "L2 verification failed"
                return _aborted_or_failed(
                    stage="l2",
                    failure_reason="L2 checks failed",
                    error_sig=stable_error_signature("L2_FAILED", sig_msg),
                    l1=l1,
                    l2=l2,
                    l3=run_l3_checks(),
                    changed_files=changed_files,
                    diff_stat=diff_stat,
                    diff_excerpt=diff_excerpt,
                    log_excerpt=log_excerpt,
                    verify_exit_code=int(l2.get("verify_exit_code")) if l2.get("verify_exit_code") is not None else 1,
                )

            if cancel_event is not None and cancel_event.is_set():
                return _aborted_or_failed(
                    stage="cancelled",
                    failure_reason="cancelled after verification",
                    error_sig=stable_error_signature("CANCELLED", "cancelled after verification"),
                    l1=l1,
                    l2=l2,
                    l3=run_l3_checks(),
                    changed_files=changed_files,
                    diff_stat=diff_stat,
                    diff_excerpt=diff_excerpt,
                    log_excerpt=log_excerpt,
                    verify_exit_code=0,
                    status="aborted",
                )

            l3 = run_l3_checks()
            try:
                post_hash = compute_order_scope_hash(self.workspace, workspace_path, canonical_order)
            except Exception:
                post_hash = ""
            return {
                "status": "passed",
                "stage": "done",
                "mode_used": "A",
                "restored_from_savepoint": False,
                "failure_reason": None,
                "error_sig": None,
                "edits_applied": list(apply_result.get("edits_applied") or []),
                "changed_files": changed_files,
                "diff_stat": diff_stat,
                "diff_excerpt_redacted": diff_excerpt,
                "log_excerpt_redacted": log_excerpt,
                "l1_l2_l3": {"l1": l1, "l2": l2, "l3": l3},
                "verify_exit_code": 0,
                "post_snapshot_hash": post_hash,
                "suggested_next": "diff_gate",
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }

    def run_order(
        self,
        *,
        workspace_path: str,
        order: Mapping[str, Any],
        savepoint_ref: str,
        cancel_event: threading.Event | None = None,
        mode: str = "A",
        task: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if str(mode or "A").upper() == "B":
            return self.run_mode_b_order(
                workspace_path=workspace_path,
                order=order,
                task=dict(task or {}),
                cancel_event=cancel_event,
            )
        lock = WorkspaceWriteLock(workspace_path)
        try:
            lock.acquire()
        except LoopExecutionError as exc:
            return {
                "status": "failed",
                "stage": "lock",
                "mode_used": "A",
                "restored_from_savepoint": False,
                "failure_reason": exc.message,
                "error_code": exc.code,
                "error_sig": stable_error_signature(exc.code, exc.message),
                "edits_applied": [],
                "changed_files": [],
                "diff_stat": {},
                "diff_excerpt_redacted": "",
                "log_excerpt_redacted": "",
                "l1_l2_l3": {"l1": None, "l2": None, "l3": run_l3_checks()},
                "verify_exit_code": None,
                "post_snapshot_hash": "",
                "suggested_next": "retry_order",
                "duration_ms": 0,
            }
        try:
            return self._run_order_inner(
                workspace_path=workspace_path,
                order=order,
                savepoint_ref=savepoint_ref,
                cancel_event=cancel_event,
            )
        finally:
            lock.release()

    def _run_l3_for_mode_b(
        self,
        order: Mapping[str, Any],
        task: Mapping[str, Any],
        workspace_path: str,
        work_dir: Path,
        cancel_event: threading.Event | None,
    ) -> dict[str, Any]:
        verify_cmds = list(order.get("verify_cmds") or [])
        suite_cfg = task.get("l3_suite") if isinstance(task.get("l3_suite"), Mapping) else {}
        spec: Mapping[str, Any] | None = None
        for item in verify_cmds:
            if isinstance(item, Mapping) and str(item.get("cmd_id")) in ("pytest_targeted", "js_tests"):
                if suite_cfg.get("cmd_id") and str(item.get("cmd_id")) != str(suite_cfg.get("cmd_id")):
                    continue
                spec = item
                break
        if spec is None and suite_cfg.get("cmd_id") in ("pytest_targeted", "js_tests"):
            spec = {
                "cmd_id": suite_cfg.get("cmd_id"),
                "args": list(suite_cfg.get("args") or []),
                "timeout_s": suite_cfg.get("timeout_s", 120),
            }
        if spec is None:
            return run_l3_checks()
        cmd_id = str(spec.get("cmd_id") or "pytest_targeted")
        args = [str(a) for a in (spec.get("args") or [])]
        suite_id = str(
            suite_cfg.get("suite_id")
            or ("pytest" if cmd_id == "pytest_targeted" else "node")
        )
        timeout_s = int(
            suite_cfg.get("timeout_s")
            or spec.get("timeout_s")
            or 120
        )
        baseline_raw = task.get("baseline") or suite_cfg.get("baseline")
        if baseline_raw is None and isinstance(task.get("baselines"), Mapping):
            baseline_raw = task["baselines"].get(suite_id)
        if baseline_raw is None:
            return {
                "l3_passed": None,
                "status": "baseline_missing",
                "error_code": "L3_BASELINE_MISSING",
                "detail": "no cached L3 baseline suite found for this order",
                "counts": {
                    "baseline_failed": 0,
                    "new_regressions": 0,
                    "fixed_tests": 0,
                    "still_failing": 0,
                    "missing_tests": 0,
                    "flaky_tests": 0,
                },
                "checks": [],
            }
        if isinstance(baseline_raw, Mapping) and (
            "failed_keys_json" in baseline_raw or "passed_keys_json" in baseline_raw
        ):
            try:
                failed_keys = json.loads(str(baseline_raw.get("failed_keys_json") or "[]"))
            except Exception:
                failed_keys = []
            try:
                passed_keys = json.loads(str(baseline_raw.get("passed_keys_json") or "[]"))
            except Exception:
                passed_keys = []
            baseline_result: dict[str, Any] = {
                "suite_id": baseline_raw.get("suite_id") or suite_id,
                "failed_keys": failed_keys if isinstance(failed_keys, list) else [],
                "passed_keys": passed_keys if isinstance(passed_keys, list) else [],
                "exit_code": int(baseline_raw.get("exit_code") or 0),
                "collected_count": int(baseline_raw.get("collected_count") or 0),
                "executed_count": int(baseline_raw.get("executed_count") or 0),
            }
        elif isinstance(baseline_raw, Mapping):
            baseline_result = dict(baseline_raw)
        else:
            baseline_result = {}

        def _rerun_once(_keys: list[str]) -> Mapping[str, Any] | None:
            return run_l3_suite(
                self.workspace,
                workspace_path,
                suite_id=suite_id,
                cmd_id=cmd_id,
                args=args,
                timeout_s=timeout_s,
                root_override=work_dir,
                cancel_event=cancel_event,
                runner=None,
            )

        current = run_l3_suite(
            self.workspace,
            workspace_path,
            suite_id=suite_id,
            cmd_id=cmd_id,
            args=args,
            timeout_s=timeout_s,
            root_override=work_dir,
            cancel_event=cancel_event,
            runner=None,
        )
        evaluated = evaluate_l3_diff(
            baseline_result,
            current,
            missing_test_tolerance=int(getattr(self.config, "deep_loop_l3_missing_test_tolerance", 0) or 0),
            flaky_rerun_once=bool(getattr(self.config, "deep_loop_l3_flaky_rerun_once", True)),
            rerun_callback=_rerun_once if bool(getattr(self.config, "deep_loop_l3_flaky_rerun_once", True)) else None,
        )
        evaluated["current_summary"] = {
            "suite_id": suite_id,
            "cmd_id": cmd_id,
            "args": args,
            "exit_code": current.get("exit_code"),
            "collected_count": current.get("collected_count"),
            "executed_count": current.get("executed_count"),
            "failed_count": current.get("failed_count"),
            "passed_count": current.get("passed_count"),
            "skipped_count": current.get("skipped_count"),
        }
        return evaluated

    def run_mode_b_order(
        self,
        *,
        workspace_path: str,
        order: Mapping[str, Any],
        task: Mapping[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        shadow_task = dict(task.get("shadow") or {})
        shadow_id = str(shadow_task.get("shadow_id") or "")
        config = self.config

        def _result(**overrides: Any) -> dict[str, Any]:
            data: dict[str, Any] = {
                "status": "failed",
                "stage": "precheck",
                "mode_used": "B",
                "restored_from_savepoint": False,
                "failure_reason": None,
                "error_code": None,
                "error_sig": None,
                "error_detail": None,
                "edits_applied": [],
                "changed_files": [],
                "diff_stat": {},
                "diff_excerpt_redacted": "",
                "log_excerpt_redacted": "",
                "l1_l2_l3": {"l1": None, "l2": None, "l3": run_l3_checks()},
                "verify_exit_code": None,
                "post_snapshot_hash": "",
                "suggested_next": "retry_order",
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "shadow_id": shadow_id,
                "shadow_status_hint": None,
                "order_status_hint": None,
                "trigger_reason_hint": None,
                "mode_b_stdout_redacted": "",
                "mode_b_stderr_redacted": "",
            }
            data.update(overrides)
            return data

        def _fail(
            code: str,
            message: str,
            *,
            stage: str,
            status: str = "failed",
            order_status_hint: str | None = None,
            shadow_status_hint: str | None = "discarded",
            suggested_next: str = "retry_order",
            **extra: Any,
        ) -> dict[str, Any]:
            return _result(
                status=status,
                stage=stage,
                failure_reason=message,
                error_code=code,
                error_sig=stable_error_signature(code, message),
                order_status_hint=order_status_hint,
                shadow_status_hint=shadow_status_hint,
                suggested_next=suggested_next,
                **extra,
            )

        lock = WorkspaceWriteLock(workspace_path)
        acquired = False
        try:
            if not bool(getattr(config, "deep_loop_mode_b_enabled", False)):
                return _fail(
                    "MODE_B_DISABLED",
                    "Mode B is disabled",
                    stage="precheck",
                    shadow_status_hint=None,
                )
            try:
                norm = validate_mode_b_order(
                    order,
                    config,
                    workspace_strategy=str(task.get("workspace_strategy") or "shadow_copy"),
                )
            except LoopExecutionError as exc:
                return _fail(exc.code, exc.message, stage="precheck", shadow_status_hint=None)
            try:
                lock.acquire()
                acquired = True
            except LoopExecutionError as exc:
                return _fail(exc.code, exc.message, stage="lock", shadow_status_hint=None)
            if not shadow_task or not shadow_task.get("shadow_path"):
                return _fail(
                    "SHADOW_SEED_FAILED",
                    "shadow record is missing from task",
                    stage="precheck",
                    shadow_status_hint=None,
                )
            manager = self._shadow_manager or ShadowSandboxManager(self.workspace)
            shadow_root_path = Path(str(shadow_task.get("shadow_path")))
            work_dir = shadow_root_path / "work"
            try:
                manifest = manager._load_manifest(shadow_task)
            except Exception as exc:
                return _fail("SHADOW_MANIFEST_MISSING", f"cannot load manifest: {exc}", stage="precheck")
            root = self.workspace.workspace_root(workspace_path)
            main_before = manager.compute_tree_manifest(root)
            env = _sanitize_mode_b_env(shadow_root_path, work_dir)
            argv = [norm["exe"], *norm["fixed_args"], *norm["dynamic_flag_tokens"]]
            hard_timeout = int(getattr(config, "deep_loop_mode_b_timeout_s", 240) or 240)
            order_timeout = int(norm.get("max_duration_s") or hard_timeout)
            timeout_s = max(1, min(hard_timeout, order_timeout))
            max_output_bytes = int(
                getattr(config, "deep_loop_mode_b_max_output_bytes", 65536) or 65536
            )
            try:
                job = spawn_in_job(
                    argv,
                    cwd=str(work_dir),
                    env=env,
                    stdin_bytes=str(norm["prompt"]).encode("utf-8"),
                    timeout_s=timeout_s,
                    cancel_event=cancel_event,
                    max_output_bytes=max_output_bytes,
                )
            except Exception as exc:
                return _fail(
                    "MODE_B_EXCEPTION",
                    f"runner spawn failed: {type(exc).__name__}: {exc}",
                    stage="mode_b",
                    suggested_next="escalate",
                )
            log_excerpt = _format_mode_b_log(job)
            stdout_redacted = redact_secrets(str(job.stdout or ""))
            stderr_redacted = redact_secrets(str(job.stderr or ""))
            output_meta = {
                "log_excerpt_redacted": log_excerpt,
                "mode_b_stdout_redacted": stdout_redacted,
                "mode_b_stderr_redacted": stderr_redacted,
            }
            main_after = manager.compute_tree_manifest(root)
            if main_after.get("digest") != main_before.get("digest"):
                changed_main = _manifest_changed_paths(main_before, main_after)
                try:
                    manager.discard_shadow(shadow_task, remove_dir=True)
                except Exception:
                    pass
                return _fail(
                    "MODE_B_MAIN_TREE_MUTATED",
                    "Mode B runner mutated the main workspace; alarm raised and shadow discarded",
                    stage="integrity",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    suggested_next="escalate",
                    trigger_reason_hint="mode_b_main_tree_mutated",
                    changed_files=changed_main,
                    l1_l2_l3={"l1": None, "l2": None, "l3": run_l3_checks()},
                    **output_meta,
                )
            diff = manager.diff_shadow_vs_manifest(shadow_task, manifest)
            details = _shadow_diff_details(shadow_task, diff)
            allowed = {str(p).replace("\\", "/") for p in (order.get("allowed_files") or [])}
            offending = [
                p
                for p in diff.get("changed_paths", [])
                if p not in allowed or is_protected_path(p) or _rel_is_sensitive(p)
            ]
            budget = dict(order.get("change_budget") or {})
            max_files = int(budget.get("max_files", len(allowed) or 1))
            max_added = int(budget.get("max_added_lines", 400))
            max_deleted = int(budget.get("max_deleted_lines", 200))
            max_changed = budget.get("max_changed_lines")
            budget_exceeded = (
                len(diff.get("changed_paths", [])) > max_files
                or details["added_lines"] > max_added
                or details["deleted_lines"] > max_deleted
                or (
                    isinstance(max_changed, int)
                    and details["added_lines"] + details["deleted_lines"] > max_changed
                )
            )

            def _discard() -> None:
                try:
                    manager.discard_shadow(shadow_task, remove_dir=True)
                except Exception:
                    pass

            if offending:
                _discard()
                return _fail(
                    "MODE_B_OUT_OF_SCOPE",
                    "shadow changes outside allowed_files or protected/sensitive paths",
                    stage="l1_scope",
                    order_status_hint="aborted_out_of_scope",
                    shadow_status_hint="discarded",
                    changed_files=offending,
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            if budget_exceeded:
                _discard()
                return _fail(
                    "MODE_B_BUDGET_EXCEEDED",
                    "shadow changes exceed change_budget",
                    stage="l1_budget",
                    order_status_hint="budget_exceeded",
                    shadow_status_hint="discarded",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            if job.cancelled or (cancel_event is not None and cancel_event.is_set()):
                _discard()
                return _fail(
                    "MODE_B_CANCELLED",
                    "Mode B execution cancelled",
                    stage="cancelled",
                    status="aborted",
                    order_status_hint="aborted",
                    shadow_status_hint="discarded",
                    suggested_next="retry_order",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            if job.timed_out:
                _discard()
                return _fail(
                    "MODE_B_TIMEOUT",
                    f"Mode B runner timed out after {timeout_s}s",
                    stage="mode_b",
                    order_status_hint="timeout",
                    shadow_status_hint="discarded",
                    suggested_next="retry_order",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            if job.error_code:
                _discard()
                return _fail(
                    job.error_code,
                    str(job.error or f"runner job error: {job.error_code}"),
                    stage="mode_b",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    suggested_next="escalate",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            if int(job.exit_code if job.exit_code is not None else -1) != 0:
                _discard()
                return _fail(
                    "MODE_B_FAILED",
                    f"Mode B runner exited with code {job.exit_code}",
                    stage="mode_b",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    suggested_next="retry_order",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    **output_meta,
                )
            l1 = _shadow_l1_checks(
                order,
                shadow_task,
                diff,
                details,
                budget_exceeded=budget_exceeded,
            )
            if not l1.get("l1_passed"):
                first = (l1.get("errors") or [{}])[0]
                code = str(first.get("code") or "MODE_B_L1_FAILED")
                msg = str(first.get("message") or "Mode B L1 checks failed")
                _discard()
                return _fail(
                    code,
                    msg,
                    stage="l1",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    l1_l2_l3={"l1": l1, "l2": None, "l3": run_l3_checks()},
                    **output_meta,
                )
            if cancel_event is not None and cancel_event.is_set():
                _discard()
                return _fail(
                    "MODE_B_CANCELLED",
                    "cancelled before L2 verification",
                    stage="cancelled",
                    status="aborted",
                    order_status_hint="aborted",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    l1_l2_l3={"l1": l1, "l2": None, "l3": run_l3_checks()},
                    **output_meta,
                )
            try:
                l2 = run_l2_checks(
                    self.workspace,
                    workspace_path,
                    verify_cmds=list(order.get("verify_cmds") or []),
                    allowed_files=list(order.get("allowed_files") or []),
                    root_override=work_dir,
                    cancel_event=cancel_event,
                    use_job=True,
                    max_output_bytes=max_output_bytes,
                )
            except Exception as exc:  # pragma: no cover - defensive
                l2 = {
                    "l2_passed": False,
                    "checks": [],
                    "verify_exit_code": -1,
                    "log_excerpt_redacted": f"L2 exception: {exc}",
                }
            l2_log = str(l2.get("log_excerpt_redacted") or "")
            if cancel_event is not None and cancel_event.is_set():
                _discard()
                return _fail(
                    "MODE_B_CANCELLED",
                    "cancelled after L2 verification",
                    stage="cancelled",
                    status="aborted",
                    order_status_hint="aborted",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    log_excerpt_redacted=(log_excerpt + "\n" + l2_log).strip(),
                    l1_l2_l3={"l1": l1, "l2": l2, "l3": run_l3_checks()},
                    verify_exit_code=0,
                    **output_meta,
                )
            if not l2.get("l2_passed"):
                failed_checks = [c for c in (l2.get("checks") or []) if not c.get("passed")]
                sig_msg = "L2 verification failed"
                if failed_checks:
                    c0 = failed_checks[0]
                    sig_msg = "\n".join(
                        [
                            str(c0.get("cmd_id") or c0.get("name") or "verify"),
                            str(c0.get("exit_code")),
                            str(
                                c0.get("stderr_tail_redacted")
                                or c0.get("stdout_tail_redacted")
                                or c0.get("error")
                                or ""
                            ),
                        ]
                    )
                _discard()
                return _fail(
                    "L2_FAILED",
                    "L2 checks failed",
                    stage="l2",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    suggested_next="retry_order",
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    log_excerpt_redacted=(log_excerpt + "\n" + l2_log).strip(),
                    l1_l2_l3={"l1": l1, "l2": l2, "l3": run_l3_checks()},
                    verify_exit_code=int(l2.get("verify_exit_code"))
                    if l2.get("verify_exit_code") is not None
                    else 1,
                    **output_meta,
                )
            l3 = self._run_l3_for_mode_b(order, task, workspace_path, work_dir, cancel_event)
            l3_status = str(l3.get("status") or "")
            l3_code = l3.get("error_code")
            if l3_code in ("L3_CONFIRMED_REGRESSION", "L3_MISSING_TESTS", "L3_COLLECTION_ERROR"):
                _discard()
                return _fail(
                    str(l3_code),
                    str(l3.get("detail") or l3_status or "L3 regression gate failed"),
                    stage="l3",
                    order_status_hint="failed",
                    shadow_status_hint="discarded",
                    suggested_next="escalate",
                    trigger_reason_hint=(
                        "l3_collection_error"
                        if l3_code == "L3_COLLECTION_ERROR"
                        else "l3_regression"
                    ),
                    changed_files=details["changed_files"],
                    diff_stat=details["diff_stat"],
                    diff_excerpt_redacted=details["diff_excerpt_redacted"],
                    log_excerpt_redacted=(log_excerpt + "\n" + l2_log).strip(),
                    l1_l2_l3={"l1": l1, "l2": l2, "l3": l3},
                    verify_exit_code=0,
                    **output_meta,
                )
            return _result(
                status="passed",
                stage="done",
                failure_reason=None,
                error_code=None,
                error_sig=None,
                changed_files=details["changed_files"],
                diff_stat=details["diff_stat"],
                diff_excerpt_redacted=details["diff_excerpt_redacted"],
                log_excerpt_redacted=(log_excerpt + "\n" + l2_log).strip(),
                l1_l2_l3={"l1": l1, "l2": l2, "l3": l3},
                verify_exit_code=0,
                post_snapshot_hash=str(main_after.get("digest") or ""),
                suggested_next="diff_gate",
                shadow_status_hint="apply_ready",
                order_status_hint="passed",
                l3_status=l3_status or None,
                **output_meta,
            )
        except Exception as exc:  # pragma: no cover - defensive
            return _fail(
                "MODE_B_EXCEPTION",
                f"Mode B executor exception: {type(exc).__name__}: {exc}",
                stage="exception",
                shadow_status_hint=None,
                suggested_next="escalate",
                error_detail={
                    "traceback": traceback.format_exc(limit=5),
                    "paths": [],
                },
            )
        finally:
            if acquired:
                lock.release()

    def submit_order(
        self,
        task: Mapping[str, Any],
        on_complete: Callable[[dict[str, Any]], None],
    ) -> str:
        """Submit an order to a daemon worker thread."""

        phase_id = str(task.get("phase_id") or "")
        if not phase_id:
            raise ValueError("task requires phase_id")
        cancel_event = threading.Event()
        workspace_path = str(task.get("workspace_path") or "")
        order_obj = task.get("order") or {}
        mode = str(task.get("mode") or (order_obj.get("mode") if isinstance(order_obj, Mapping) else None) or "A").upper()
        with self._lock:
            if self._closed:
                raise LoopExecutionError("EXECUTOR_SHUTDOWN", "loop executor is shut down")
            existing = self._active.get(phase_id)
            if existing and existing.get("thread") and existing["thread"].is_alive():
                raise LoopExecutionError("PHASE_BUSY", f"phase already executing: {phase_id}")
            entry: dict[str, Any] = {"phase_id": phase_id, "cancel_event": cancel_event, "thread": None}
            self._active[phase_id] = entry

        def _worker() -> None:
            result: dict[str, Any]
            try:
                result = self.run_order(
                    workspace_path=workspace_path,
                    order=order_obj,
                    savepoint_ref=str(task.get("savepoint_ref") or ""),
                    cancel_event=cancel_event,
                    mode=mode,
                    task=task,
                )
            except Exception as exc:  # pragma: no cover - defensive
                result = {
                    "status": "failed",
                    "stage": "exception",
                    "mode_used": mode,
                    "restored_from_savepoint": False,
                    "failure_reason": f"executor exception: {type(exc).__name__}: {exc}",
                    "error_sig": stable_error_signature("EXECUTOR_EXCEPTION", str(exc)),
                    "error_detail": {"traceback": traceback.format_exc(limit=5)},
                    "edits_applied": [],
                    "changed_files": [],
                    "diff_stat": {},
                    "diff_excerpt_redacted": "",
                    "log_excerpt_redacted": "",
                    "l1_l2_l3": {},
                    "verify_exit_code": None,
                    "post_snapshot_hash": "",
                    "suggested_next": "escalate",
                    "duration_ms": 0,
                }
            try:
                on_complete(result)
            except Exception:
                pass
            finally:
                with self._lock:
                    cur = self._active.get(phase_id)
                    if cur is entry:
                        self._active.pop(phase_id, None)

        thread = threading.Thread(target=_worker, name=f"loop-exec-{phase_id}", daemon=True)
        with self._lock:
            entry["thread"] = thread
        thread.start()
        return phase_id

    def cancel_phase(self, phase_id: str) -> bool:
        with self._lock:
            entry = self._active.get(phase_id)
            if not entry:
                return False
            event = entry.get("cancel_event")
            if isinstance(event, threading.Event):
                event.set()
            return True

    def is_phase_active(self, phase_id: str) -> bool:
        with self._lock:
            entry = self._active.get(phase_id)
            return bool(entry and entry.get("thread") and entry["thread"].is_alive())

    def active_phase_ids(self) -> list[str]:
        with self._lock:
            return [
                pid
                for pid, entry in self._active.items()
                if entry.get("thread") and entry["thread"].is_alive()
            ]

    def wait_for_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                threads = [
                    entry.get("thread")
                    for entry in self._active.values()
                    if entry.get("thread") and entry["thread"].is_alive()
                ]
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                thread.join(timeout=min(remaining, 0.2))

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._closed = True
            events = [
                entry.get("cancel_event")
                for entry in self._active.values()
                if isinstance(entry.get("cancel_event"), threading.Event)
            ]
        for event in events:
            event.set()
        self.wait_for_idle(timeout=timeout)
