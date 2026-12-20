"""Hooks 3-level filtering for Antigravity 2.0 hook events.

Level 1: whitelist mapping from Antigravity CamelCase hook events to high-signal
business events.
Level 2: 5-second debounce / coalescing for code edits and repeated error
folding for consecutive identical failures; honours per-session
``auto_submit_mode`` (``auto`` / ``key_only`` / ``paused``).
Level 3: payload compression -- only paths, status, step index and the last 40
lines of an error are kept; source code is fetched later by ``SnapshotManager``.

Ignored events are always written to ``process_logs(log_type='ignored_event')``
so the local console and orb can explain every decision.  Secret redaction is
applied before anything leaves this module.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from daemon.config import WorkspaceNotAllowedError, compute_workspace_id
from daemon.contracts import AutoSubmitMode, ReviewState, normalize_auto_submit_mode
from daemon.db import DuplicateRecordError, OptimisticLockError, RecordNotFoundError
from daemon.redactor import redact_secrets, redact_value

HOOK_DEBOUNCE_SECONDS = 5.0
MAX_ERROR_LINES = 40
MAX_ERROR_CHARS = 4000
MAX_PATH_ITEMS = 30
MAX_INTENT_CHARS = 4000
MAX_QUESTION_CHARS = 8000

# Business-event whitelist (six mapped high-signal classes; ``Stop`` is audited
# as filtered instead of queued).
BUSINESS_EVENT_WHITELIST: tuple[str, ...] = (
    "task_started",
    "code_edit_completed",
    "test_failed",
    "runtime_exception",
    "milestone_completed",
    "waiting_user_confirm",
)
# Events considered critical enough to auto-capture in ``key_only`` mode.
KEY_EVENTS: frozenset[str] = frozenset(
    {"test_failed", "runtime_exception", "milestone_completed"}
)
ERROR_EVENTS: frozenset[str] = frozenset({"test_failed", "runtime_exception"})

_RAW_EVENT_ALIASES = {
    "sessionstart": "SessionStart",
    "session_start": "SessionStart",
    "pretooluse": "PreToolUse",
    "pre_tool_use": "PreToolUse",
    "posttooluse": "PostToolUse",
    "post_tool_use": "PostToolUse",
    "preinvocation": "PreInvocation",
    "pre_invocation": "PreInvocation",
    "postinvocation": "PostInvocation",
    "post_invocation": "PostInvocation",
    "stop": "Stop",
}

_SUPPORTED_RAW_EVENTS = frozenset(
    {"SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "PostInvocation", "Stop"}
)

_EDIT_TOOL_HINTS = (
    "edit",
    "write",
    "create_file",
    "createfile",
    "replace",
    "patch",
    "insert",
    "delete_file",
    "multiedit",
    "multi_edit",
    "str_replace",
    "write_to_file",
    "apply_diff",
)

_COMMAND_TOOL_HINTS = (
    "run_command",
    "runcommand",
    "command",
    "terminal",
    "shell",
    "bash",
    "powershell",
    "exec",
    "run_terminal",
    "run_terminal_cmd",
    "pytest",
)


@dataclass
class HookClassification:
    """Filtered, compressed view of a raw hook payload."""

    raw_event: str = ""
    business_event: str | None = None
    ignore_reason: str | None = None
    ag_session_id: str | None = None
    workspace_paths: list[str] = field(default_factory=list)
    tool_name: str | None = None
    file_paths: list[str] = field(default_factory=list)
    step_seq: int = 0
    transcript_path: str | None = None
    has_error: bool = False
    error_summary: str = ""
    error_excerpt: str = ""
    error_fingerprint: str = ""
    intent: str = ""
    question: str = ""
    stage: str = ""
    explicit_event_id: str | None = None
    explicit_execution_id: str | None = None
    payload_bytes: int = 0
    payload_sha256: str = ""
    compressed: dict[str, Any] = field(default_factory=dict)

    @property
    def mapped(self) -> bool:
        return self.ignore_reason is None and self.business_event is not None


class HookFilterError(RuntimeError):
    """Explicit hook-processing error mapped to a non-2xx JSON response."""

    def __init__(self, code: str, message: str = "", status_code: int = 400) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)


def _first_text(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str):
            text = value.strip()
            if text:
                return text
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def extract_raw_event(payload: Mapping[str, Any]) -> str:
    """Extract the Antigravity hook event name from common envelope shapes."""

    keys = (
        "hookEventName",
        "hook_event_name",
        "eventName",
        "event_name",
        "event",
        "type",
        "hookName",
        "hook_name",
    )
    raw = _first_text(payload, keys)
    if raw is None and isinstance(payload.get("hook"), Mapping):
        hook = payload["hook"]
        if isinstance(hook, Mapping):
            raw = _first_text(hook, keys)
    if raw is None and isinstance(payload.get("hook"), str):
        raw = payload["hook"].strip() or None
    return raw or ""


def normalize_raw_event(raw_event: str) -> str | None:
    if not raw_event:
        return None
    token = raw_event.strip()
    if token in _SUPPORTED_RAW_EVENTS:
        return token
    key = token.replace("-", "_").replace(" ", "_")
    lower = key.lower()
    if lower in _RAW_EVENT_ALIASES:
        return _RAW_EVENT_ALIASES[lower]
    compact = lower.replace("_", "")
    return _RAW_EVENT_ALIASES.get(compact)


def extract_conversation_id(payload: Mapping[str, Any]) -> str | None:
    value = _first_text(
        payload,
        (
            "conversationId",
            "conversation_id",
            "agSessionId",
            "ag_session_id",
            "sessionId",
            "session_id",
            "conversation",
        ),
    )
    if value and len(value) > 256:
        value = value[:256]
    if value is None:
        nested = payload.get("conversation")
        if isinstance(nested, Mapping):
            value = _first_text(nested, ("id", "conversationId", "conversation_id", "sessionId"))
    if value and len(value) > 256:
        value = value[:256]
    return value or None


def extract_workspace_paths(payload: Mapping[str, Any]) -> list[str]:
    candidates: list[Any] = []
    for key in (
        "workspacePaths",
        "workspace_paths",
        "workspaceRoots",
        "workspace_roots",
        "roots",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            candidates.extend(value)
        elif isinstance(value, str):
            candidates.append(value)
    for key in (
        "workspacePath",
        "workspace_path",
        "workspaceRoot",
        "workspace_root",
        "cwd",
        "projectPath",
        "project_path",
        "rootPath",
        "root_path",
    ):
        value = payload.get(key)
        if isinstance(value, str):
            candidates.append(value)
    nested_ws = payload.get("workspace")
    if isinstance(nested_ws, Mapping):
        for key in ("path", "root", "workspacePath", "workspace_path"):
            if isinstance(nested_ws.get(key), str):
                candidates.append(nested_ws.get(key))
    nested_ctx = payload.get("context")
    if isinstance(nested_ctx, Mapping):
        for key in ("workspacePaths", "workspace_paths", "cwd", "workspacePath"):
            value = nested_ctx.get(key)
            if isinstance(value, list):
                candidates.extend(value)
            elif isinstance(value, str):
                candidates.append(value)
    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or "\x00" in text:
            continue
        if len(text) > 1024:
            text = text[:1024]
        key = os.path.normcase(text)
        if key not in seen:
            seen.add(key)
            out.append(text)
        if len(out) >= MAX_PATH_ITEMS:
            break
    return out


def _extract_tool_info(payload: Mapping[str, Any]) -> tuple[str | None, dict[str, Any]]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, Mapping):
        tool_call = payload.get("tool_call")
    if not isinstance(tool_call, Mapping):
        tool_call = {}
    tool_name = _first_text(
        tool_call,
        ("name", "toolName", "tool_name", "tool", "functionName", "function_name"),
    )
    if tool_name is None:
        fn = tool_call.get("function")
        if isinstance(fn, Mapping):
            tool_name = _first_text(fn, ("name", "toolName"))
    if tool_name is None:
        tool_name = _first_text(
            payload,
            ("toolName", "tool_name", "tool", "name", "operation"),
        )
    if tool_name:
        tool_name = tool_name[:160]
    return tool_name, dict(tool_call)


def _is_edit_tool(tool_name: str | None) -> bool:
    if not tool_name:
        return False
    lower = tool_name.strip().lower()
    if any(hint in lower for hint in _EDIT_TOOL_HINTS):
        # Pure read/inspect operations should not masquerade as edits.
        if lower.startswith("read") or lower.startswith("get_") or "view" in lower:
            if not any(hint in lower for hint in ("write", "edit", "replace", "patch")):
                return False
        return True
    return False


def _is_command_tool(tool_name: str | None) -> bool:
    if not tool_name:
        return False
    lower = tool_name.strip().lower()
    return any(hint in lower for hint in _COMMAND_TOOL_HINTS)


def _stringify_error(value: Any, depth: int = 0) -> str:
    if value is None or depth > 4:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        parts: list[str] = []
        for key in ("error", "stderr", "message", "detail", "reason", "output", "text", "content"):
            item = value.get(key)
            if item is None:
                continue
            text = _stringify_error(item, depth + 1)
            if text:
                parts.append(text)
        exit_code = value.get("exitCode", value.get("exit_code", value.get("returncode")))
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            parts.append(f"exit_code={exit_code}")
        return "\n".join(parts).strip()
    if isinstance(value, list):
        return "\n".join(filter(None, (_stringify_error(v, depth + 1) for v in value))).strip()
    return ""


def _extract_error(payload: Mapping[str, Any], tool_call: Mapping[str, Any]) -> tuple[bool, str]:
    sources: list[Any] = []
    for key in ("error", "errorMessage", "error_message", "failure", "err"):
        if payload.get(key) is not None:
            sources.append(payload.get(key))
    for key in ("toolResponse", "tool_result", "toolResult", "result", "response"):
        value = payload.get(key)
        if isinstance(value, Mapping):
            if value.get("error") is not None:
                sources.append(value.get("error"))
            if value.get("isError") is True or value.get("is_error") is True or value.get("ok") is False:
                sources.append(value)
            if value.get("exitCode") not in (None, 0) or value.get("exit_code") not in (None, 0):
                sources.append(value)
            if value.get("stderr"):
                sources.append(value.get("stderr"))
        elif isinstance(value, str) and value.strip() and payload.get("success") is False:
            sources.append(value)
    for key in ("error", "stderr", "failure"):
        if tool_call.get(key) is not None:
            sources.append(tool_call.get(key))
    nested = tool_call.get("result")
    if isinstance(nested, Mapping):
        if nested.get("error") is not None:
            sources.append(nested.get("error"))
        if nested.get("exitCode") not in (None, 0) or nested.get("exit_code") not in (None, 0):
            sources.append(nested)
    if payload.get("exitCode") not in (None, 0) or payload.get("exit_code") not in (None, 0):
        sources.append({"exitCode": payload.get("exitCode", payload.get("exit_code"))})
    for source in sources:
        text = _stringify_error(source)
        if text:
            return True, text
    return False, ""


def truncate_last_lines(text: str, max_lines: int = MAX_ERROR_LINES, max_chars: int = MAX_ERROR_CHARS) -> str:
    """Keep only the last ``max_lines`` lines (and cap total characters)."""

    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    out = "\n".join(lines).strip()
    if len(out) > max_chars:
        out = out[-max_chars:]
    return out


def _collect_file_paths(payload: Mapping[str, Any], tool_call: Mapping[str, Any]) -> list[str]:
    raw_paths: list[Any] = []
    for source in (payload, tool_call):
        for key in (
            "filePaths",
            "file_paths",
            "filePath",
            "file_path",
            "path",
            "paths",
            "targetFile",
            "target_file",
            "changedFiles",
            "changed_files",
            "files",
        ):
            value = source.get(key)
            if isinstance(value, str):
                raw_paths.append(value)
            elif isinstance(value, list):
                raw_paths.extend(value)
        args = source.get("args") or source.get("arguments") or source.get("input")
        if isinstance(args, Mapping):
            for key in ("path", "file_path", "filePath", "targetFile", "target_file", "paths", "files"):
                value = args.get(key)
                if isinstance(value, str):
                    raw_paths.append(value)
                elif isinstance(value, list):
                    raw_paths.extend(value)
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        if isinstance(raw, Mapping):
            raw = raw.get("path") or raw.get("file_path") or raw.get("filePath")
        if not isinstance(raw, str):
            continue
        text = raw.strip().replace("\\", "/")
        if not text or len(text) > 512:
            if len(text) > 512:
                text = text[:512]
            else:
                continue
        if text not in seen:
            seen.add(text)
            out.append(text)
        if len(out) >= MAX_PATH_ITEMS:
            break
    return out


def _extract_step_seq(payload: Mapping[str, Any]) -> int:
    for key in ("stepIdx", "step_idx", "stepIndex", "step_index", "step"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return 0


def _normalize_error_fingerprint(error_excerpt: str) -> tuple[str, str]:
    normalized_lines: list[str] = []
    for line in error_excerpt.splitlines():
        cleaned = " ".join(line.strip().split())
        if cleaned:
            normalized_lines.append(cleaned)
    normalized = "\n".join(normalized_lines)
    summary_line = normalized_lines[0][:240] if normalized_lines else ""
    if len(summary_line) > 240:
        summary_line = summary_line[:240]
    fingerprint = hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()
    return summary_line, fingerprint


def classify_hook_payload(
    payload: Mapping[str, Any],
    *,
    fallback_conversation_id: str | None = None,
) -> HookClassification:
    """Run level-1 whitelist mapping and level-3 payload compression."""

    raw_event = extract_raw_event(payload)
    normalized = normalize_raw_event(raw_event)
    ag_session_id = extract_conversation_id(payload) or (
        fallback_conversation_id.strip()[:256] if fallback_conversation_id else None
    )
    workspace_paths = extract_workspace_paths(payload)
    tool_name, tool_call = _extract_tool_info(payload)
    file_paths = _collect_file_paths(payload, tool_call)
    step_seq = _extract_step_seq(payload)
    transcript_path = _first_text(payload, ("transcriptPath", "transcript_path"))
    if transcript_path and len(transcript_path) > 512:
        transcript_path = transcript_path[:512]
    has_error, raw_error = _extract_error(payload, tool_call)
    safe_error = redact_secrets(raw_error) if raw_error else ""
    error_excerpt = truncate_last_lines(safe_error) if safe_error else ""
    error_summary, error_fp = _normalize_error_fingerprint(error_excerpt)

    raw_bytes = b""
    try:
        import json as _json

        raw_bytes = _json.dumps(redact_value(dict(payload)), ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        )
    except Exception:
        raw_bytes = b""
    payload_sha = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""
    payload_bytes = len(raw_bytes)

    cls = HookClassification(
        raw_event=raw_event,
        ag_session_id=ag_session_id,
        workspace_paths=workspace_paths,
        tool_name=tool_name,
        file_paths=file_paths,
        step_seq=step_seq,
        transcript_path=transcript_path,
        has_error=has_error,
        error_summary=error_summary,
        error_excerpt=error_excerpt,
        error_fingerprint=error_fp,
        explicit_event_id=_first_text(payload, ("eventId", "event_id", "hookEventId", "hook_event_id")),
        explicit_execution_id=_first_text(
            payload, ("executionId", "execution_id", "turnId", "turn_id")
        ),
        payload_bytes=payload_bytes,
        payload_sha256=payload_sha,
    )

    if not raw_event:
        cls.ignore_reason = "missing_event_name"
        return cls
    if normalized is None:
        cls.ignore_reason = "unsupported_hook_event"
        return cls
    if normalized not in _SUPPORTED_RAW_EVENTS:
        cls.ignore_reason = "unsupported_hook_event"
        return cls

    business_event: str | None = None
    ignore_reason: str | None = None
    if normalized == "SessionStart":
        business_event = "task_started"
    elif normalized == "PostToolUse":
        if has_error:
            business_event = "test_failed" if _is_command_tool(tool_name) else "runtime_exception"
        elif not tool_name:
            ignore_reason = "missing_tool_info"
        elif _is_edit_tool(tool_name):
            business_event = "code_edit_completed"
        else:
            ignore_reason = "tool_not_whitelisted"
    elif normalized == "PostInvocation":
        business_event = "milestone_completed"
    elif normalized in ("PreToolUse", "PreInvocation"):
        business_event = "waiting_user_confirm"
    elif normalized == "Stop":
        ignore_reason = "event_not_whitelisted"

    if ignore_reason is None and business_event is None:
        ignore_reason = "event_not_whitelisted"
    if ignore_reason is None and not ag_session_id:
        ignore_reason = "missing_conversation_id"
    if ignore_reason is None and not workspace_paths:
        ignore_reason = "missing_workspace_path"
    if ignore_reason is not None:
        cls.ignore_reason = ignore_reason
        cls.business_event = None
    else:
        cls.business_event = business_event
        cls.stage = business_event or ""
        files_part = ", ".join(file_paths[:5])
        base_intent = f"Hook {business_event}"
        if tool_name:
            base_intent += f" tool={tool_name}"
        if files_part:
            base_intent += f" files={files_part}"
        if business_event in ERROR_EVENTS and error_summary:
            base_intent += f" error={error_summary}"
        cls.intent = redact_secrets(base_intent)[:MAX_INTENT_CHARS]
        if business_event in ERROR_EVENTS:
            cls.question = redact_secrets(error_excerpt)[:MAX_QUESTION_CHARS]
        else:
            cls.question = redact_secrets(files_part)[:MAX_QUESTION_CHARS]

    cls.compressed = {
        "raw_event": raw_event,
        "business_event": cls.business_event,
        "ignore_reason": cls.ignore_reason,
        "conversation_id": cls.ag_session_id,
        "workspace_paths": list(cls.workspace_paths[:5]),
        "tool_name": cls.tool_name,
        "file_paths": list(cls.file_paths[:20]),
        "step_seq": cls.step_seq,
        "transcript_path": cls.transcript_path,
        "has_error": cls.has_error,
        "error_summary": cls.error_summary,
        "error_excerpt_lines": len(cls.error_excerpt.splitlines()) if cls.error_excerpt else 0,
        "payload_bytes": cls.payload_bytes,
        "payload_sha256": cls.payload_sha256,
    }
    return cls


@dataclass
class _WindowState:
    last_ts: float
    task_id: str
    session_id: str
    workspace_id: str
    business_event: str
    count: int = 1
    fingerprint: str = ""
    summary: str = ""


class HookFilter:
    """Stateful 3-level filter wired to the daemon core.

    The daemon is the single SQLite writer; this class runs inside the daemon
    process and accesses the core only through the owning ``AdvisorDaemon``.
    """

    def __init__(
        self,
        daemon: Any,
        *,
        debounce_seconds: float = HOOK_DEBOUNCE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.daemon = daemon
        self.debounce_seconds = float(debounce_seconds)
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._edit_windows: dict[str, _WindowState] = {}
        self._error_windows: dict[str, _WindowState] = {}

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------
    def classify(self, payload: Mapping[str, Any]) -> HookClassification:
        return classify_hook_payload(
            payload,
            fallback_conversation_id=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
        )

    def reset_state(self) -> None:
        with self._lock:
            self._edit_windows.clear()
            self._error_windows.clear()

    def set_auto_submit_mode(self, session_ref: str, mode: str) -> dict[str, Any]:
        """Update a session's hook auto-capture mode (used by WS/orb menu)."""

        if not isinstance(mode, str):
            raise HookFilterError(
                "INVALID_MODE",
                "mode must be off, safe_auto, full_auto, auto, key_only or paused",
                400,
            )
        mode_value = mode.strip().lower()
        if mode_value not in {item.value for item in AutoSubmitMode}:
            raise HookFilterError(
                "INVALID_MODE",
                "mode must be off, safe_auto, full_auto, auto, key_only or paused",
                400,
            )
        if not isinstance(session_ref, str) or not session_ref.strip():
            raise HookFilterError("INVALID_REQUEST", "session reference is required", 400)
        ref = session_ref.strip()
        with self.daemon.op_lock:
            session = self.daemon.db.get_session(ref)
            if session is None:
                session = self.daemon.db.get_session_by_ag(ref)
            if session is None:
                raise HookFilterError("SESSION_NOT_FOUND", f"session not found: {ref}", 404)
            try:
                updated = self.daemon.db.update_session_fields(
                    session["advisor_session_id"],
                    expected_version=int(session["version"]),
                    auto_submit_mode=mode_value,
                )
            except OptimisticLockError as exc:
                raise HookFilterError("SESSION_VERSION_CONFLICT", str(exc), 409) from exc
            except ValueError as exc:
                raise HookFilterError("INVALID_MODE", str(exc), 400) from exc
            self.daemon.log(
                session["workspace_id"],
                "auth_event",
                "auto_submit_mode updated",
                {
                    "advisor_session_id": session["advisor_session_id"],
                    "ag_session_id": session["ag_session_id"],
                    "auto_submit_mode": mode_value,
                },
                advisor_session_id=session["advisor_session_id"],
            )
            self.daemon.emit_event(
                "session_mode_changed",
                {
                    "advisor_session_id": session["advisor_session_id"],
                    "ag_session_id": session["ag_session_id"],
                    "auto_submit_mode": mode_value,
                },
                workspace_id=session["workspace_id"],
                advisor_session_id=session["advisor_session_id"],
            )
            manager = getattr(self.daemon, "auto_handoff", None)
            if manager is not None and hasattr(manager, "on_mode_changed"):
                try:
                    manager.on_mode_changed(session["advisor_session_id"], mode_value)
                except Exception:
                    pass
            return updated

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------
    def handle_event(self, payload: Any) -> dict[str, Any]:
        started = time.perf_counter()
        if not isinstance(payload, Mapping):
            raise HookFilterError("INVALID_HOOK_PAYLOAD", "hook payload must be a JSON object", 400)
        classification = self.classify(payload)

        if classification.ignore_reason is not None:
            return self._ignore(
                classification,
                reason=classification.ignore_reason,
                started=started,
            )

        # Resolve a whitelisted workspace path.
        resolved = None
        workspace_id = None
        last_ws_error = ""
        for candidate in classification.workspace_paths:
            try:
                resolved = self.daemon.config.ensure_allowed_workspace(candidate)
                workspace_id = compute_workspace_id(resolved)
                break
            except (WorkspaceNotAllowedError, ValueError, OSError) as exc:
                last_ws_error = str(exc)
        if resolved is None or workspace_id is None:
            return self._ignore(
                classification,
                reason="workspace_not_allowed" if classification.workspace_paths else "missing_workspace_path",
                started=started,
                extra={"workspace_error": last_ws_error[:300]} if last_ws_error else None,
            )

        ag_session_id = classification.ag_session_id or ""
        business_event = classification.business_event or ""
        assert business_event

        with self.daemon.op_lock:
            try:
                session = self.daemon.fork_engine.ensure_session(resolved, ag_session_id)
            except WorkspaceNotAllowedError as exc:
                return self._ignore(
                    classification,
                    reason="workspace_not_allowed",
                    started=started,
                    workspace_id=workspace_id,
                    extra={"workspace_error": str(exc)[:300]},
                )
            except Exception as exc:
                raise HookFilterError("SESSION_CONFLICT", str(exc), 409) from exc
            session = self.daemon.db.get_session(session["advisor_session_id"]) or session
            advisor_session_id = session["advisor_session_id"]
            mode = normalize_auto_submit_mode(
                session.get("auto_submit_mode"),
                default=normalize_auto_submit_mode(
                    getattr(getattr(self.daemon, "config", None), "auto_submit_mode", "safe_auto"),
                    default=AutoSubmitMode.SAFE_AUTO.value,
                ),
            )

            if mode == AutoSubmitMode.PAUSED.value:
                return self._ignore(
                    classification,
                    reason="auto_submit_mode_paused",
                    started=started,
                    workspace_id=workspace_id,
                    advisor_session_id=advisor_session_id,
                )
            if mode == AutoSubmitMode.OFF.value:
                return self._ignore(
                    classification,
                    reason="auto_submit_mode_off",
                    started=started,
                    workspace_id=workspace_id,
                    advisor_session_id=advisor_session_id,
                )
            if mode == AutoSubmitMode.KEY_ONLY.value and business_event not in KEY_EVENTS:
                return self._ignore(
                    classification,
                    reason="auto_submit_mode_key_only_non_key",
                    started=started,
                    workspace_id=workspace_id,
                    advisor_session_id=advisor_session_id,
                )

            now = self._clock()
            if business_event == "code_edit_completed":
                return self._handle_debounced_edit(
                    classification,
                    payload=payload,
                    resolved=resolved,
                    workspace_id=workspace_id,
                    session=session,
                    advisor_session_id=advisor_session_id,
                    now=now,
                    started=started,
                )
            if business_event in ERROR_EVENTS:
                return self._handle_error_event(
                    classification,
                    payload=payload,
                    resolved=resolved,
                    workspace_id=workspace_id,
                    session=session,
                    advisor_session_id=advisor_session_id,
                    now=now,
                    started=started,
                )
            return self._create_task_and_respond(
                classification,
                payload=payload,
                resolved=resolved,
                workspace_id=workspace_id,
                session=session,
                advisor_session_id=advisor_session_id,
                started=started,
                action="task_created",
            )

    # ------------------------------------------------------------------
    # Level-2 handling: edit debounce and repeated error folding
    # ------------------------------------------------------------------
    def _handle_debounced_edit(
        self,
        classification: HookClassification,
        *,
        payload: Mapping[str, Any],
        resolved: Any,
        workspace_id: str,
        session: dict[str, Any],
        advisor_session_id: str,
        now: float,
        started: float,
    ) -> dict[str, Any]:
        key = f"{advisor_session_id}:code_edit_completed"
        with self._lock:
            state = self._edit_windows.get(key)
            existing = self.daemon.db.get_task(state.task_id) if state is not None else None
            current_gen = int(session.get("current_generation") or 1)
            handoff_in_flight = False
            manager = getattr(self.daemon, "auto_handoff", None)
            if manager is not None and existing is not None:
                try:
                    handoff_in_flight = (
                        manager.get_in_flight_handoff_for_task(str(existing["task_id"]))
                        is not None
                    )
                except Exception:
                    handoff_in_flight = False
            can_merge = (
                state is not None
                and existing is not None
                and not handoff_in_flight
                and (now - state.last_ts) <= self.debounce_seconds
                and existing.get("review_state") == ReviewState.PENDING_TRIGGER.value
                and int(existing.get("generation") or 0) == current_gen
            )
            if can_merge:
                assert state is not None and existing is not None
                try:
                    snapshot, package = self._build_context(
                        classification,
                        resolved=resolved,
                        workspace_id=workspace_id,
                        session=session,
                        advisor_session_id=advisor_session_id,
                    )
                except Exception as exc:
                    self.daemon.log(
                        workspace_id,
                        "ignored_event",
                        "Hook event ignored",
                        {
                            "reason": "context_build_failed",
                            "raw_event": classification.raw_event,
                            "business_event": classification.business_event,
                            "error": redact_secrets(str(exc))[:500],
                        },
                        advisor_session_id=advisor_session_id,
                        task_id=existing["task_id"],
                    )
                    raise HookFilterError("CONTEXT_BUILD_FAILED", str(exc), 422) from exc
                updated = self.daemon.db.update_task(
                    existing["task_id"],
                    snapshot_hash=snapshot.snapshot_hash,
                    input_manifest_json=package.manifest,
                    intent=classification.intent,
                    question=classification.question,
                    stage=classification.stage,
                    step_seq=classification.step_seq,
                )
                state.last_ts = now
                state.count += 1
                elapsed = int((time.perf_counter() - started) * 1000)
                self.daemon.log(
                    workspace_id,
                    "ag_input",
                    "Hook code_edit_completed merged",
                    {
                        "task_id": updated["task_id"],
                        "merged_count": state.count,
                        "debounce_seconds": self.debounce_seconds,
                        "raw_event": classification.raw_event,
                        "tool_name": classification.tool_name,
                        "file_paths": classification.file_paths[:20],
                        "snapshot_hash": updated["snapshot_hash"],
                    },
                    advisor_session_id=advisor_session_id,
                    task_id=updated["task_id"],
                    duration_ms=elapsed,
                )
                self.daemon.emit_event(
                    "task_state_changed",
                    {
                        "task_id": updated["task_id"],
                        "workspace_id": workspace_id,
                        "snapshot_hash": updated["snapshot_hash"],
                        "generation": int(updated["generation"]),
                        "review_state": updated["review_state"],
                        "trigger_type": updated.get("trigger_type"),
                        "merged_count": state.count,
                    },
                    workspace_id=workspace_id,
                    advisor_session_id=advisor_session_id,
                )
                manager = getattr(self.daemon, "auto_handoff", None)
                if manager is not None and hasattr(manager, "on_task_updated"):
                    try:
                        manager.on_task_updated(session, updated)
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "accepted": True,
                    "action": "merged",
                    "merged": True,
                    "merged_into": updated["task_id"],
                    "task_id": updated["task_id"],
                    "merged_count": state.count,
                    "business_event": classification.business_event,
                    "raw_event": classification.raw_event,
                    "ag_session_id": classification.ag_session_id,
                    "workspace_id": workspace_id,
                    "advisor_session_id": advisor_session_id,
                    "snapshot_hash": updated["snapshot_hash"],
                    "generation": int(updated["generation"]),
                    "review_state": updated["review_state"],
                    "debounce_seconds": self.debounce_seconds,
                }
        # Window expired or no mergeable pending task -> create a fresh task.
        result = self._create_task_and_respond(
            classification,
            payload=payload,
            resolved=resolved,
            workspace_id=workspace_id,
            session=session,
            advisor_session_id=advisor_session_id,
            started=started,
            action="task_created",
        )
        with self._lock:
            self._edit_windows[key] = _WindowState(
                last_ts=now,
                task_id=result["task_id"],
                session_id=advisor_session_id,
                workspace_id=workspace_id,
                business_event="code_edit_completed",
                count=1,
            )
        return result

    def _handle_error_event(
        self,
        classification: HookClassification,
        *,
        payload: Mapping[str, Any],
        resolved: Any,
        workspace_id: str,
        session: dict[str, Any],
        advisor_session_id: str,
        now: float,
        started: float,
    ) -> dict[str, Any]:
        key = f"{advisor_session_id}:{classification.business_event}"
        fingerprint = classification.error_fingerprint or hashlib.sha256(
            classification.error_excerpt.encode("utf-8", errors="replace")
        ).hexdigest()
        with self._lock:
            state = self._error_windows.get(key)
            existing = self.daemon.db.get_task(state.task_id) if state is not None else None
            can_fold = (
                state is not None
                and existing is not None
                and (now - state.last_ts) <= self.debounce_seconds
                and state.fingerprint == fingerprint
                and existing.get("review_state")
                in (
                    ReviewState.PENDING_TRIGGER.value,
                    ReviewState.GEMINI_READING.value,
                    ReviewState.READY.value,
                )
            )
            if can_fold:
                assert state is not None and existing is not None
                state.last_ts = now
                state.count += 1
                elapsed = int((time.perf_counter() - started) * 1000)
                self.daemon.log(
                    workspace_id,
                    "ignored_event",
                    "Hook duplicate error folded",
                    {
                        "reason": "duplicate_error_folded",
                        "repeat_count": state.count,
                        "original_task_id": existing["task_id"],
                        "raw_event": classification.raw_event,
                        "business_event": classification.business_event,
                        "tool_name": classification.tool_name,
                        "error_summary": classification.error_summary,
                        "error_fingerprint": fingerprint[:64],
                        "debounce_seconds": self.debounce_seconds,
                    },
                    advisor_session_id=advisor_session_id,
                    task_id=existing["task_id"],
                    duration_ms=elapsed,
                )
                return {
                    "ok": True,
                    "accepted": True,
                    "action": "folded",
                    "folded": True,
                    "repeat_count": state.count,
                    "task_id": existing["task_id"],
                    "folded_into": existing["task_id"],
                    "business_event": classification.business_event,
                    "raw_event": classification.raw_event,
                    "ag_session_id": classification.ag_session_id,
                    "workspace_id": workspace_id,
                    "advisor_session_id": advisor_session_id,
                    "snapshot_hash": existing["snapshot_hash"],
                    "generation": int(existing["generation"]),
                    "review_state": existing["review_state"],
                    "debounce_seconds": self.debounce_seconds,
                }
        result = self._create_task_and_respond(
            classification,
            payload=payload,
            resolved=resolved,
            workspace_id=workspace_id,
            session=session,
            advisor_session_id=advisor_session_id,
            started=started,
            action="task_created",
        )
        with self._lock:
            self._error_windows[key] = _WindowState(
                last_ts=now,
                task_id=result["task_id"],
                session_id=advisor_session_id,
                workspace_id=workspace_id,
                business_event=classification.business_event or "test_failed",
                count=1,
                fingerprint=fingerprint,
                summary=classification.error_summary,
            )
        return result

    # ------------------------------------------------------------------
    # Task creation / context assembly
    # ------------------------------------------------------------------
    def _build_context(
        self,
        classification: HookClassification,
        *,
        resolved: Any,
        workspace_id: str,
        session: dict[str, Any],
        advisor_session_id: str,
    ) -> tuple[Any, Any]:
        from daemon.contracts import ReviewState as _ReviewState  # local import clarity

        snapshot = self.daemon.snapshot_manager.capture_snapshot(resolved)
        memories = self.daemon.memory_store.list(workspace_id, active_only=True)
        execution_id = (
            classification.explicit_execution_id
            or f"hook:{classification.ag_session_id or session['ag_session_id']}"
        )[:256]
        event_id = (classification.explicit_event_id or f"hook_{uuid.uuid4().hex[:20]}")[:256]
        package = self.daemon.git_context.build(
            resolved,
            snapshot=snapshot,
            stage=classification.stage or "hook",
            intent=classification.intent,
            question=classification.question,
            ag_session_id=classification.ag_session_id or session["ag_session_id"],
            execution_id=execution_id,
            event_id=event_id,
            changed_files=classification.file_paths,
            memories=memories,
        )
        _ = _ReviewState
        return snapshot, package

    def _create_task_and_respond(
        self,
        classification: HookClassification,
        *,
        payload: Mapping[str, Any],
        resolved: Any,
        workspace_id: str,
        session: dict[str, Any],
        advisor_session_id: str,
        started: float,
        action: str,
    ) -> dict[str, Any]:
        ag_session_id = classification.ag_session_id or session["ag_session_id"]
        execution_id = (
            classification.explicit_execution_id or f"hook:{ag_session_id}"
        )[:256]
        event_id = (classification.explicit_event_id or f"hook_{uuid.uuid4().hex[:20]}")[:256]
        if classification.explicit_event_id:
            existing = self.daemon.db.get_task_by_unique(
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
            )
            if existing is not None:
                return {
                    "ok": True,
                    "accepted": True,
                    "idempotent": True,
                    "action": "task_created",
                    "task_id": existing["task_id"],
                    "business_event": classification.business_event,
                    "raw_event": classification.raw_event,
                    "ag_session_id": ag_session_id,
                    "workspace_id": workspace_id,
                    "advisor_session_id": advisor_session_id,
                    "snapshot_hash": existing["snapshot_hash"],
                    "generation": int(existing["generation"]),
                    "review_state": existing["review_state"],
                }
        try:
            snapshot = self.daemon.snapshot_manager.capture_snapshot(resolved)
            memories = self.daemon.memory_store.list(workspace_id, active_only=True)
            package = self.daemon.git_context.build(
                resolved,
                snapshot=snapshot,
                stage=classification.stage or "hook",
                intent=classification.intent,
                question=classification.question,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
                changed_files=classification.file_paths,
                memories=memories,
            )
        except Exception as exc:
            self.daemon.log(
                workspace_id,
                "ignored_event",
                "Hook event ignored",
                {
                    "reason": "context_build_failed",
                    "raw_event": classification.raw_event,
                    "business_event": classification.business_event,
                    "error": redact_secrets(str(exc))[:500],
                },
                advisor_session_id=advisor_session_id,
            )
            raise HookFilterError("CONTEXT_BUILD_FAILED", str(exc), 422) from exc

        existing_tasks = self.daemon.db.list_tasks(advisor_session_id=advisor_session_id, limit=1000)
        try:
            session, new_gen = self.daemon._advance_generation_locked(session, existing_tasks)
        except Exception as exc:
            raise HookFilterError("SESSION_VERSION_CONFLICT", str(exc), 409) from exc
        try:
            task, _created = self.daemon.db.create_task(
                advisor_session_id=advisor_session_id,
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
                generation=new_gen,
                trigger_type="hook",
                stage=classification.stage or "hook",
                snapshot_hash=snapshot.snapshot_hash,
                review_state=ReviewState.PENDING_TRIGGER,
                intent=classification.intent,
                question=classification.question,
                step_seq=classification.step_seq,
                input_manifest_json=package.manifest,
            )
        except DuplicateRecordError:
            existing = self.daemon.db.get_task_by_unique(
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
            )
            if existing is None:
                raise HookFilterError("TASK_CREATE_RACE", "duplicate hook task could not be reloaded", 500)
            task = existing

        elapsed = int((time.perf_counter() - started) * 1000)
        detail = {
            **classification.compressed,
            "task_id": task["task_id"],
            "snapshot_hash": task["snapshot_hash"],
            "generation": int(task["generation"]),
            "stage": task["stage"],
            "review_state": task["review_state"],
            "compression": {
                "error_lines_kept": len(classification.error_excerpt.splitlines())
                if classification.error_excerpt
                else 0,
                "max_error_lines": MAX_ERROR_LINES,
                "full_payload_persisted": False,
            },
        }
        self.daemon.log(
            workspace_id,
            "ag_input",
            "Hook event queued",
            redact_value(detail),
            advisor_session_id=advisor_session_id,
            task_id=task["task_id"],
            duration_ms=elapsed,
        )
        self.daemon.emit_event(
            "task_created",
            {
                "task_id": task["task_id"],
                "workspace_id": workspace_id,
                "snapshot_hash": task["snapshot_hash"],
                "generation": int(task["generation"]),
                "review_state": task["review_state"],
                "trigger_type": "hook",
                "stage": task["stage"],
                "ag_session_id": ag_session_id,
                "advisor_session_id": advisor_session_id,
                "business_event": classification.business_event,
                "raw_event": classification.raw_event,
                "cached": False,
            },
            workspace_id=workspace_id,
            advisor_session_id=advisor_session_id,
        )
        try:
            callback = getattr(self.daemon, "on_task_queued", None)
            if callable(callback):
                callback(session, task, source="hook", auto_dispatch=True)
        except Exception:
            pass
        return {
            "ok": True,
            "accepted": True,
            "action": action,
            "task_id": task["task_id"],
            "business_event": classification.business_event,
            "raw_event": classification.raw_event,
            "ag_session_id": ag_session_id,
            "workspace_id": workspace_id,
            "advisor_session_id": advisor_session_id,
            "snapshot_hash": task["snapshot_hash"],
            "generation": int(task["generation"]),
            "review_state": task["review_state"],
            "stage": task["stage"],
            "trigger_type": "hook",
            "compression": detail["compression"],
        }

    # ------------------------------------------------------------------
    # Ignored-event audit trail
    # ------------------------------------------------------------------
    def _ignore(
        self,
        classification: HookClassification,
        *,
        reason: str,
        started: float,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if advisor_session_id is None and classification.ag_session_id:
            session = self.daemon.db.get_session_by_ag(classification.ag_session_id)
            if session is not None:
                advisor_session_id = session["advisor_session_id"]
                workspace_id = workspace_id or session["workspace_id"]
        if workspace_id is None:
            workspace_id = self.daemon._audit_workspace_id()
        detail: dict[str, Any] = {
            "reason": reason,
            "raw_event": classification.raw_event,
            "business_event": classification.business_event,
            "conversation_id": classification.ag_session_id,
            "tool_name": classification.tool_name,
            "workspace_paths": classification.workspace_paths[:5],
            "file_paths": classification.file_paths[:20],
            "step_seq": classification.step_seq,
            "error_summary": classification.error_summary,
            "payload_bytes": classification.payload_bytes,
            "payload_sha256": classification.payload_sha256,
            "action": "ignored",
        }
        if extra:
            detail.update(extra)
        elapsed = int((time.perf_counter() - started) * 1000)
        log_row = self.daemon.log(
            workspace_id,
            "ignored_event",
            "Hook event ignored",
            redact_value(detail),
            advisor_session_id=advisor_session_id,
            duration_ms=elapsed,
        )
        self.daemon.emit_event(
            "hook_ignored",
            {
                "reason": reason,
                "raw_event": classification.raw_event,
                "business_event": classification.business_event,
                "ag_session_id": classification.ag_session_id,
                "workspace_id": workspace_id,
                "log_id": log_row.get("log_id"),
            },
            workspace_id=workspace_id,
            advisor_session_id=advisor_session_id,
        )
        return {
            "ok": True,
            "accepted": False,
            "action": "ignored",
            "ignored": True,
            "ignored_logged": True,
            "reason": reason,
            "raw_event": classification.raw_event,
            "business_event": classification.business_event,
            "ag_session_id": classification.ag_session_id,
            "workspace_id": workspace_id,
            "advisor_session_id": advisor_session_id,
            "log_id": log_row.get("log_id"),
            "compression": {
                "error_lines_kept": len(classification.error_excerpt.splitlines())
                if classification.error_excerpt
                else 0,
                "max_error_lines": MAX_ERROR_LINES,
                "full_payload_persisted": False,
            },
        }
