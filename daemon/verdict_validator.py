"""Zero-trust validation of verdicts written back by the remote reviewer."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from daemon.contracts import PROTOCOL_VERSION, ReviewState, SubmitVerdictResult, VerdictType
from daemon.db import Database, utc_now_iso
from daemon.snapshot_manager import (
    InvalidPathError,
    SnapshotError,
    SnapshotManager,
    entries_from_manifest,
    validate_relative_path,
)

ALLOWED_VERDICTS = frozenset({"PASS", "WARN", "BLOCK"})
MAX_SUMMARY_CHARS = 80
MAX_ADVICE_CHARS = 2000
MAX_ISSUES = 50
MAX_ISSUE_MESSAGE_CHARS = 1000
MAX_ISSUE_SUGGESTION_CHARS = 1000

_REQUIRED_PAYLOAD_KEYS = frozenset(
    {
        "task_id",
        "snapshot_hash",
        "verdict",
        "summary_one_line",
        "advice_for_ag",
        "issues",
        "user_confirmed",
    }
)
_ISSUE_REQUIRED_KEYS = frozenset({"severity", "file", "message"})
_ISSUE_ALLOWED_KEYS = frozenset({"severity", "file", "line", "message", "suggestion"})
_ALLOWED_SEVERITIES = frozenset({"high", "medium", "low"})


class VerdictValidationError(ValueError):
    """Raised when a submitted verdict violates schema or whitelist rules."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ValidatedVerdict:
    task_id: str
    snapshot_hash: str
    verdict: str
    summary_one_line: str
    advice_for_ag: str
    issues: list[dict[str, Any]] = field(default_factory=list)
    user_confirmed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "snapshot_hash": self.snapshot_hash,
            "verdict": self.verdict,
            "summary_one_line": self.summary_one_line,
            "advice_for_ag": self.advice_for_ag,
            "issues": [dict(item) for item in self.issues],
            "user_confirmed": self.user_confirmed,
        }


def _require_string(value: Any, field_name: str, *, max_len: int) -> str:
    if not isinstance(value, str):
        raise VerdictValidationError(
            f"{field_name} must be a string", code="INVALID_FIELD_TYPE"
        )
    if "\x00" in value:
        raise VerdictValidationError(
            f"{field_name} contains a NUL byte", code="INVALID_FIELD_VALUE"
        )
    if len(value) > max_len:
        raise VerdictValidationError(
            f"{field_name} exceeds {max_len} characters", code="FIELD_TOO_LONG"
        )
    return value


def _validate_issue(raw_issue: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw_issue, Mapping):
        raise VerdictValidationError(
            f"issues[{index}] must be an object", code="INVALID_ISSUE"
        )
    keys = set(raw_issue.keys())
    missing = sorted(_ISSUE_REQUIRED_KEYS - keys)
    if missing:
        raise VerdictValidationError(
            f"issues[{index}] missing required field(s): {', '.join(missing)}",
            code="ISSUE_MISSING_FIELD",
        )
    extra = sorted(keys - _ISSUE_ALLOWED_KEYS)
    if extra:
        raise VerdictValidationError(
            f"issues[{index}] has unknown field(s): {', '.join(extra)}",
            code="ISSUE_UNKNOWN_FIELD",
        )

    severity = raw_issue.get("severity")
    if not isinstance(severity, str) or severity not in _ALLOWED_SEVERITIES:
        raise VerdictValidationError(
            f"issues[{index}].severity must be one of high/medium/low",
            code="INVALID_ISSUE_SEVERITY",
        )

    file_raw = raw_issue.get("file")
    if not isinstance(file_raw, str):
        raise VerdictValidationError(
            f"issues[{index}].file must be a string", code="INVALID_ISSUE_FILE"
        )
    if len(file_raw) > 512 or "\x00" in file_raw:
        raise VerdictValidationError(
            f"issues[{index}].file is invalid", code="INVALID_ISSUE_FILE"
        )
    if file_raw:
        try:
            file_value = validate_relative_path(file_raw)
        except InvalidPathError as exc:
            raise VerdictValidationError(
                f"issues[{index}].file must be a safe relative path: {exc}",
                code="INVALID_ISSUE_FILE",
            ) from exc
    else:
        file_value = ""

    line_raw = raw_issue.get("line")
    if line_raw is None:
        line_value: int | None = None
    elif isinstance(line_raw, bool) or not isinstance(line_raw, int) or line_raw < 1:
        raise VerdictValidationError(
            f"issues[{index}].line must be an integer >= 1 or null",
            code="INVALID_ISSUE_LINE",
        )
    else:
        line_value = line_raw

    message = raw_issue.get("message")
    if not isinstance(message, str) or not message.strip():
        raise VerdictValidationError(
            f"issues[{index}].message must be a non-empty string",
            code="INVALID_ISSUE_MESSAGE",
        )
    if "\x00" in message or len(message) > MAX_ISSUE_MESSAGE_CHARS:
        raise VerdictValidationError(
            f"issues[{index}].message exceeds {MAX_ISSUE_MESSAGE_CHARS} characters",
            code="INVALID_ISSUE_MESSAGE",
        )

    suggestion = raw_issue.get("suggestion", "")
    if not isinstance(suggestion, str):
        raise VerdictValidationError(
            f"issues[{index}].suggestion must be a string",
            code="INVALID_ISSUE_SUGGESTION",
        )
    if "\x00" in suggestion or len(suggestion) > MAX_ISSUE_SUGGESTION_CHARS:
        raise VerdictValidationError(
            f"issues[{index}].suggestion exceeds {MAX_ISSUE_SUGGESTION_CHARS} characters",
            code="INVALID_ISSUE_SUGGESTION",
        )

    return {
        "severity": severity,
        "file": file_value,
        "line": line_value,
        "message": message,
        "suggestion": suggestion,
    }


def validate_verdict_payload(payload: Any) -> ValidatedVerdict:
    """Strictly validate a remote verdict payload without type coercion."""

    if not isinstance(payload, Mapping):
        raise VerdictValidationError("verdict payload must be a JSON object", code="INVALID_PAYLOAD")
    keys = set(payload.keys())
    missing = sorted(_REQUIRED_PAYLOAD_KEYS - keys)
    if missing:
        raise VerdictValidationError(
            f"missing required field(s): {', '.join(missing)}", code="MISSING_FIELD"
        )
    extra = sorted(keys - _REQUIRED_PAYLOAD_KEYS)
    if extra:
        raise VerdictValidationError(
            f"unknown field(s): {', '.join(extra)}", code="UNKNOWN_FIELD"
        )

    task_id = _require_string(payload["task_id"], "task_id", max_len=256)
    if not task_id.strip():
        raise VerdictValidationError("task_id must be non-empty", code="INVALID_TASK_ID")
    snapshot_hash = _require_string(payload["snapshot_hash"], "snapshot_hash", max_len=256)
    if not snapshot_hash.strip():
        raise VerdictValidationError(
            "snapshot_hash must be non-empty", code="INVALID_SNAPSHOT_HASH"
        )

    verdict = payload["verdict"]
    if not isinstance(verdict, str) or verdict not in ALLOWED_VERDICTS:
        raise VerdictValidationError(
            f"verdict must be one of PASS/WARN/BLOCK (got {verdict!r})",
            code="VERDICT_NOT_ALLOWED",
        )

    summary_raw = _require_string(
        payload["summary_one_line"], "summary_one_line", max_len=1000
    )
    if "\r" in summary_raw or "\n" in summary_raw:
        raise VerdictValidationError(
            "summary_one_line must be a single line", code="SUMMARY_NOT_SINGLE_LINE"
        )
    summary = summary_raw.strip()
    if not summary:
        raise VerdictValidationError(
            "summary_one_line must be non-empty", code="INVALID_SUMMARY"
        )
    if len(summary) > MAX_SUMMARY_CHARS:
        raise VerdictValidationError(
            f"summary_one_line exceeds {MAX_SUMMARY_CHARS} characters",
            code="SUMMARY_TOO_LONG",
        )

    advice_raw = _require_string(payload["advice_for_ag"], "advice_for_ag", max_len=100000)
    if len(advice_raw) > MAX_ADVICE_CHARS:
        raise VerdictValidationError(
            f"advice_for_ag exceeds {MAX_ADVICE_CHARS} characters",
            code="ADVICE_TOO_LONG",
        )
    advice = advice_raw

    raw_issues = payload["issues"]
    if not isinstance(raw_issues, list):
        raise VerdictValidationError("issues must be an array", code="INVALID_ISSUES")
    if len(raw_issues) > MAX_ISSUES:
        raise VerdictValidationError(
            f"issues exceeds {MAX_ISSUES} entries", code="TOO_MANY_ISSUES"
        )
    issues = [_validate_issue(item, index) for index, item in enumerate(raw_issues)]

    user_confirmed = payload["user_confirmed"]
    if not isinstance(user_confirmed, bool) or user_confirmed is not True:
        raise VerdictValidationError(
            "user_confirmed must be boolean true", code="USER_NOT_CONFIRMED"
        )

    return ValidatedVerdict(
        task_id=task_id,
        snapshot_hash=snapshot_hash,
        verdict=verdict,
        summary_one_line=summary,
        advice_for_ag=advice,
        issues=issues,
        user_confirmed=True,
    )


class VerdictValidator:
    """Validate, recheck live snapshot freshness, and persist a verdict."""

    def __init__(self, db: Database, snapshot_manager: SnapshotManager) -> None:
        self.db = db
        self.snapshot_manager = snapshot_manager

    def _mark_error(self, task: Mapping[str, Any], message: str) -> None:
        self.db.update_task(
            str(task["task_id"]),
            review_state=ReviewState.ERROR,
            verdict=VerdictType.ERROR,
            verdict_json=None,
            user_confirmed=0,
            error_msg=message[:2000],
        )

    def _mark_stale(self, task: Mapping[str, Any], message: str) -> None:
        self.db.update_task(
            str(task["task_id"]),
            review_state=ReviewState.STALE,
            verdict=VerdictType.STALE,
            verdict_json=None,
            user_confirmed=0,
            error_msg=message[:2000],
        )

    def _log(
        self,
        task: Mapping[str, Any],
        *,
        log_type: str,
        title: str,
        detail: Mapping[str, Any],
        duration_ms: int = 0,
    ) -> None:
        self.db.add_log(
            workspace_id=str(task["workspace_id"]),
            advisor_session_id=str(task["advisor_session_id"]),
            task_id=str(task["task_id"]),
            log_type=log_type,
            title=title,
            detail=dict(detail),
            duration_ms=max(0, int(duration_ms)),
        )

    def validate_and_store(self, payload: Any) -> "SubmitVerdictResult":
        started = time.perf_counter()

        task: dict[str, Any] | None = None
        raw_task_id: str | None = None
        if isinstance(payload, Mapping):
            candidate = payload.get("task_id")
            if isinstance(candidate, str) and candidate:
                raw_task_id = candidate
                task = self.db.get_task(candidate)

        try:
            validated = validate_verdict_payload(payload)
        except VerdictValidationError as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            if task is not None:
                self._mark_error(task, f"VERDICT_REJECTED:{exc.code}: {exc}")
                self._log(
                    task,
                    log_type="remote_call",
                    title=f"Verdict rejected: {exc.code}",
                    detail={"error_code": exc.code, "error": str(exc)[:500]},
                    duration_ms=elapsed,
                )
                return SubmitVerdictResult(
                    accepted=False,
                    is_stale=False,
                    verdict=VerdictType.ERROR.value,
                    error=str(exc),
                    error_code=exc.code,
                    drifted_files=[],
                    task_id=str(task["task_id"]),
                    review_state=ReviewState.ERROR.value,
                    snapshot_hash=str(task["snapshot_hash"]),
                )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=None,
                error=str(exc),
                error_code=exc.code,
                drifted_files=[],
                task_id=raw_task_id,
                review_state=None,
                snapshot_hash=None,
            )

        if task is None:
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=None,
                error=f"task not found: {validated.task_id}",
                error_code="TASK_NOT_FOUND",
                drifted_files=[],
                task_id=validated.task_id,
                review_state=None,
                snapshot_hash=None,
            )

        task_id = str(task["task_id"])
        task_snapshot_hash = str(task["snapshot_hash"])
        state = str(task["review_state"])

        if state == ReviewState.CANCELLED.value:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log(
                task,
                log_type="remote_call",
                title="Verdict rejected: TASK_CANCELLED",
                detail={"error_code": "TASK_CANCELLED"},
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=None,
                error="task is cancelled",
                error_code="TASK_CANCELLED",
                drifted_files=[],
                task_id=task_id,
                review_state=state,
                snapshot_hash=task_snapshot_hash,
            )

        if state == ReviewState.ERROR.value:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log(
                task,
                log_type="remote_call",
                title="Verdict rejected: TASK_ERROR",
                detail={"error_code": "TASK_ERROR"},
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=None,
                error="task is already in ERROR state",
                error_code="TASK_ERROR",
                drifted_files=[],
                task_id=task_id,
                review_state=state,
                snapshot_hash=task_snapshot_hash,
            )

        if state == ReviewState.STALE.value:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log(
                task,
                log_type="stale_check",
                title="Verdict rejected: TASK_STALE",
                detail={"error_code": "TASK_STALE", "task_id": task_id},
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=True,
                verdict=VerdictType.STALE.value,
                error="task is already STALE",
                error_code="TASK_STALE",
                drifted_files=[],
                task_id=task_id,
                review_state=state,
                snapshot_hash=task_snapshot_hash,
            )

        session = self.db.get_session(str(task["advisor_session_id"]))
        if session is None:
            elapsed = int((time.perf_counter() - started) * 1000)
            message = "advisor session not found for task"
            self._mark_error(task, message)
            self._log(
                task,
                log_type="remote_call",
                title="Verdict rejected: SESSION_NOT_FOUND",
                detail={"error_code": "SESSION_NOT_FOUND"},
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=VerdictType.ERROR.value,
                error=message,
                error_code="SESSION_NOT_FOUND",
                drifted_files=[],
                task_id=task_id,
                review_state=ReviewState.ERROR.value,
                snapshot_hash=task_snapshot_hash,
            )

        if int(task["generation"]) != int(session["current_generation"]):
            elapsed = int((time.perf_counter() - started) * 1000)
            message = (
                f"task generation {task['generation']} is older than session generation "
                f"{session['current_generation']}"
            )
            self._mark_stale(task, message)
            self._log(
                task,
                log_type="stale_check",
                title="Verdict rejected: GENERATION_STALE",
                detail={
                    "error_code": "GENERATION_STALE",
                    "task_generation": int(task["generation"]),
                    "session_generation": int(session["current_generation"]),
                },
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=True,
                verdict=VerdictType.STALE.value,
                error=message,
                error_code="GENERATION_STALE",
                drifted_files=[],
                task_id=task_id,
                review_state=ReviewState.STALE.value,
                snapshot_hash=task_snapshot_hash,
            )

        workspace_path = str(session["workspace_path"])
        baseline = entries_from_manifest(task.get("input_manifest_json"))
        recheck_started = time.perf_counter()
        try:
            stale_check = self.snapshot_manager.check_stale(
                workspace_path,
                task_snapshot_hash,
                baseline_entries=baseline if baseline else None,
            )
        except (OSError, SnapshotError, ValueError) as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            message = f"SNAPSHOT_RECHECK_FAILED: {exc}"
            self._mark_error(task, message)
            self._log(
                task,
                log_type="stale_check",
                title="Verdict rejected: snapshot recheck failed",
                detail={"error_code": "SNAPSHOT_RECHECK_FAILED", "error": str(exc)[:500]},
                duration_ms=elapsed,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=False,
                verdict=VerdictType.ERROR.value,
                error=message,
                error_code="SNAPSHOT_RECHECK_FAILED",
                drifted_files=[],
                task_id=task_id,
                review_state=ReviewState.ERROR.value,
                snapshot_hash=task_snapshot_hash,
            )
        recheck_ms = int((time.perf_counter() - recheck_started) * 1000)

        hash_mismatch = validated.snapshot_hash != task_snapshot_hash
        if hash_mismatch or stale_check.is_stale:
            elapsed = int((time.perf_counter() - started) * 1000)
            if hash_mismatch and stale_check.is_stale:
                code = "SNAPSHOT_HASH_MISMATCH_AND_STALE"
                message = "submitted snapshot_hash does not match task and workspace changed"
            elif hash_mismatch:
                code = "SNAPSHOT_HASH_MISMATCH"
                message = "submitted snapshot_hash does not match task snapshot_hash"
            else:
                code = "SNAPSHOT_STALE"
                message = f"workspace drifted since snapshot: {stale_check.drifted_files}"
            drifted = list(stale_check.drifted_files) if stale_check.is_stale else []
            self._mark_stale(task, f"{code}: {message}")
            self._log(
                task,
                log_type="stale_check",
                title=f"Verdict rejected: {code}",
                detail={
                    "error_code": code,
                    "task_snapshot_hash": task_snapshot_hash,
                    "submitted_snapshot_hash": validated.snapshot_hash,
                    "current_snapshot_hash": stale_check.current_hash,
                    "is_stale": bool(stale_check.is_stale),
                    "drifted_files": drifted,
                },
                duration_ms=recheck_ms,
            )
            return SubmitVerdictResult(
                accepted=False,
                is_stale=True,
                verdict=VerdictType.STALE.value,
                error=message,
                error_code=code,
                drifted_files=drifted,
                task_id=task_id,
                review_state=ReviewState.STALE.value,
                snapshot_hash=task_snapshot_hash,
            )

        verdict_doc = {
            "protocol_version": PROTOCOL_VERSION,
            "task_id": task_id,
            "snapshot_hash": validated.snapshot_hash,
            "verdict": validated.verdict,
            "summary_one_line": validated.summary_one_line,
            "advice_for_ag": validated.advice_for_ag,
            "issues": validated.issues,
            "user_confirmed": True,
            "validated_at": utc_now_iso(),
        }
        self.db.update_task(
            task_id,
            review_state=ReviewState.READY,
            verdict=validated.verdict,
            verdict_json=verdict_doc,
            user_confirmed=1,
            error_msg=None,
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        self._log(
            task,
            log_type="stale_check",
            title="Snapshot recheck passed",
            detail={
                "expected_snapshot_hash": task_snapshot_hash,
                "current_snapshot_hash": stale_check.current_hash,
                "is_stale": False,
                "drifted_files": [],
            },
            duration_ms=recheck_ms,
        )
        self._log(
            task,
            log_type="remote_call",
            title=f"Verdict accepted: {validated.verdict}",
            detail={
                "task_id": task_id,
                "verdict": validated.verdict,
                "snapshot_hash": task_snapshot_hash,
                "issues_count": len(validated.issues),
            },
            duration_ms=elapsed,
        )
        return SubmitVerdictResult(
            accepted=True,
            is_stale=False,
            verdict=validated.verdict,
            error=None,
            error_code=None,
            drifted_files=[],
            task_id=task_id,
            review_state=ReviewState.READY.value,
            snapshot_hash=task_snapshot_hash,
        )

    def submit_verdict(self, payload: Any) -> "SubmitVerdictResult":
        """Alias matching the remote MCP tool name."""

        return self.validate_and_store(payload)
