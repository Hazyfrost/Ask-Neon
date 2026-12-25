"""Frozen protocol contracts for Antigravity x Gemini advisor (SPEC v3.1).

This module is frozen after Phase 1. Any future database enum/field change must
be documented in docs/CHANGELOG_CONTRACTS.md and added as a numbered SQL
migration under daemon/migrations/.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

PROTOCOL_VERSION = 1


class ReviewState(str, Enum):
    PENDING_TRIGGER = "PENDING_TRIGGER"  # AG 已推，等待用户在 Gemini 触发审阅
    GEMINI_READING = "GEMINI_READING"    # Gemini 已调用 get_review_package 读取代码
    READY = "READY"                      # Gemini 已回写合法裁决
    STALE = "STALE"                      # 代码指纹已变化或被新 generation 取代
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


class VerdictType(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    BLOCK = "BLOCK"
    STALE = "STALE"
    ERROR = "ERROR"


class OrbState(str, Enum):
    IDLE = "IDLE"                    # 空闲（灰）
    PENDING_REVIEW = "PENDING_REVIEW"  # 有新待审任务（青蓝脉冲）
    GEMINI_READING = "GEMINI_READING"  # Gemini 正在读代码（旋转光环）
    BLOCKED = "BLOCKED"              # 收到 BLOCK 或 STALE 警示（琥珀/红常亮）
    OFFLINE = "OFFLINE"              # 守护进程断开或隧道关闭异常（红点）


class AutoSubmitMode(str, Enum):
    """Hook/auto-submit policy per session.

    R6 canonical modes are ``off`` / ``safe_auto`` / ``full_auto`` (default
    ``safe_auto``). Legacy values remain accepted for existing databases and
    clients and map to their historical behaviour.
    """

    OFF = "off"
    SAFE_AUTO = "safe_auto"
    FULL_AUTO = "full_auto"
    # Legacy modes kept for backward compatibility.
    AUTO = "auto"
    KEY_ONLY = "key_only"
    PAUSED = "paused"


AUTO_SUBMIT_AUTO_MODES = frozenset({"safe_auto", "full_auto", "auto"})


def normalize_auto_submit_mode(value: Any, *, default: str = "safe_auto") -> str:
    """Return a valid auto-submit mode string, falling back to *default*."""

    if isinstance(value, AutoSubmitMode):
        return value.value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {member.value for member in AutoSubmitMode}:
            return cleaned
    return default


class HandoffState(str, Enum):
    """SQLite-backed auto-handoff state machine (R6)."""

    PENDING_DEBOUNCE = "PENDING_DEBOUNCE"
    PACKAGING = "PACKAGING"
    QUEUED = "QUEUED"
    DISPATCHED = "DISPATCHED"
    SUBMITTED = "SUBMITTED"
    GEMINI_READING = "GEMINI_READING"
    VERDICT_SUBMITTED = "VERDICT_SUBMITTED"
    DELIVERED_TO_AG = "DELIVERED_TO_AG"
    SUPERSEDED = "SUPERSEDED"
    RETRY_WAIT = "RETRY_WAIT"
    NEEDS_MANUAL = "NEEDS_MANUAL"
    BLOCKED_BY_KILL_SWITCH = "BLOCKED_BY_KILL_SWITCH"


class TriggerType(str, Enum):
    MCP = "mcp"
    HOOK = "hook"
    MANUAL = "manual"


class LogType(str, Enum):
    AG_INPUT = "ag_input"
    FILE_READ = "file_read"
    REMOTE_CALL = "remote_call"
    IGNORED_EVENT = "ignored_event"
    STALE_CHECK = "stale_check"
    AUTH_EVENT = "auth_event"
    TIMING = "timing"


class ForkSourceType(str, Enum):
    GEMINI_CURATED = "gemini_curated"
    LOCAL_FALLBACK = "local_fallback"


class MemoryCategory(str, Enum):
    CONSTRAINT = "constraint"
    DECISION = "decision"
    PITFALL = "pitfall"
    GLOSSARY = "glossary"


class MemorySource(str, Enum):
    AG = "ag"
    GEMINI = "gemini"
    USER = "user"


class RemoteVerdict(str, Enum):
    """Only these three verdicts may be submitted from the remote side."""

    PASS = "PASS"
    WARN = "WARN"
    BLOCK = "BLOCK"


FORK_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "original_goal",
    "completed_work",
    "key_decisions_and_rejected",
    "important_files",
    "open_issues",
    "prior_advice_and_resolution",
)


class VerdictIssue(BaseModel):
    """A structured issue reported by the remote reviewer."""

    model_config = ConfigDict(extra="forbid", strict=True)

    severity: Literal["high", "medium", "low"]
    file: str = Field(default="", max_length=512)
    line: int | None = Field(default=None, ge=1)
    message: str = Field(min_length=1, max_length=1000)
    suggestion: str = Field(default="", max_length=1000)


class SubmitVerdictInput(BaseModel):
    """Frozen input contract for remote submit_verdict."""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1, max_length=128)
    snapshot_hash: str = Field(min_length=1, max_length=128)
    verdict: RemoteVerdict
    summary_one_line: str = Field(min_length=1, max_length=80)
    advice_for_ag: str = Field(default="", max_length=2000)
    issues: list[VerdictIssue] = Field(default_factory=list, max_length=50)
    user_confirmed: bool
    loop_action: dict[str, Any] | None = None


class SubmitVerdictResult(BaseModel):
    """Server-side zero-trust validation result."""

    accepted: bool
    is_stale: bool = False
    verdict: str | None = None
    error: str | None = None
    error_code: str | None = None
    drifted_files: list[str] = Field(default_factory=list)
    task_id: str | None = None
    review_state: str | None = None
    snapshot_hash: str | None = None
    loop_action: dict[str, Any] | None = None


ForkFieldValue = Union[str, list[str]]


class ForkSnapshotPayload(BaseModel):
    """Frozen six-field fork handoff snapshot payload."""

    model_config = ConfigDict(extra="forbid", strict=True)

    original_goal: ForkFieldValue
    completed_work: ForkFieldValue
    key_decisions_and_rejected: ForkFieldValue
    important_files: ForkFieldValue
    open_issues: ForkFieldValue
    prior_advice_and_resolution: ForkFieldValue


class MemoryUpsertInput(BaseModel):
    """Frozen input contract for project memory upsert."""

    model_config = ConfigDict(extra="forbid", strict=True)

    category: MemoryCategory
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=600)
    source: MemorySource


class ReviewPackage(BaseModel):
    """Single-round-trip review package assembled for Gemini."""

    model_config = ConfigDict(extra="forbid", strict=False)

    protocol_version: int = PROTOCOL_VERSION
    workspace_id: str
    workspace_path: str
    snapshot_hash: str
    nonce: str
    prompt_header: str
    review_context: str
    dependency_summary: str
    diff_text: str
    truncated: bool = False
    manifest: dict[str, Any] = Field(default_factory=dict)
    generated_at: str

    def render_text(self) -> str:
        """Render all package sections in the order delivered to Gemini."""

        sections = [
            self.prompt_header.strip(),
            self.review_context.strip(),
            self.dependency_summary.strip(),
            self.diff_text.strip(),
        ]
        return "\n\n".join(section for section in sections if section)
