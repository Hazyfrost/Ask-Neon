"""Cross-end shared project memory with noise filtering and redaction."""

from __future__ import annotations

import re
import uuid
from typing import Any

from daemon.config import AdvisorConfig
from daemon.contracts import MemoryCategory, MemorySource
from daemon.db import Database, RecordNotFoundError
from daemon.redactor import redact_secrets


class MemoryValidationError(ValueError):
    """Raised when a memory entry is invalid, oversized or temporary noise."""

    def __init__(self, message: str, *, code: str = "INVALID_MEMORY") -> None:
        super().__init__(message)
        self.code = code


class MemoryNotFoundError(LookupError):
    """Raised when a memory id does not exist."""


_NOISE_TITLE_RE = re.compile(
    r"(?i)^\s*[\[\(（【]?\s*(?:temp|tmp|debug|wip|scratch|临时|调试|测试)\s*[\]\)）】]?(?:[\s:：_-]|$)"
)
_NOISE_CONTENT_PATTERNS = (
    re.compile(r"(?i)\b(?:temporary|temp|tmp)\s+(?:debug|note|memo|test|fix)\b"),
    re.compile(r"(?i)\b(?:debug\s+(?:print|log|output)|tmp_debug|test_debug|scratch_note)\b"),
    re.compile(r"(?:临时调试|临时笔记|临时记录|调试打印|调试输出|随便记一下|稍后删除|待删除)"),
    re.compile(
        r"(?is)^\s*(?:console\.log|printf|print|debugger|pdb\.set_trace|breakpoint)\s*(?:\(.*\))?\s*$"
    ),
    re.compile(r"(?i)\bdo\s+not\s+commit\b"),
)


def _coerce_category(value: MemoryCategory | str) -> str:
    if isinstance(value, MemoryCategory):
        return value.value
    if isinstance(value, str):
        for member in MemoryCategory:
            if member.value == value:
                return value
    raise MemoryValidationError(f"invalid memory category: {value!r}", code="INVALID_CATEGORY")


def _coerce_source(value: MemorySource | str) -> str:
    if isinstance(value, MemorySource):
        return value.value
    if isinstance(value, str):
        for member in MemorySource:
            if member.value == value:
                return value
    raise MemoryValidationError(f"invalid memory source: {value!r}", code="INVALID_SOURCE")


def _looks_like_temporary_noise(title: str, content: str) -> bool:
    if _NOISE_TITLE_RE.search(title):
        return True
    return any(pattern.search(content) for pattern in _NOISE_CONTENT_PATTERNS)


class MemoryStore:
    """Validated CRUD facade over the project_memory table."""

    def __init__(
        self,
        db: Database,
        config: AdvisorConfig | None = None,
        *,
        max_entry_chars: int | None = None,
    ) -> None:
        self.db = db
        if max_entry_chars is not None:
            limit = max_entry_chars
        elif config is not None:
            limit = config.memory.max_entry_chars
        else:
            limit = 600
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 600):
            raise ValueError("max_entry_chars must be an integer between 1 and 600")
        self.max_entry_chars = limit

    def _validate_fields(
        self,
        *,
        category: MemoryCategory | str,
        title: Any,
        content: Any,
        source: MemorySource | str,
    ) -> tuple[str, str, str, str]:
        cat = _coerce_category(category)
        src = _coerce_source(source)
        if not isinstance(title, str) or not title.strip():
            raise MemoryValidationError("memory title must be a non-empty string", code="EMPTY_TITLE")
        if not isinstance(content, str) or not content.strip():
            raise MemoryValidationError("memory content must be a non-empty string", code="EMPTY_CONTENT")
        clean_title = title.strip()
        clean_content = content.strip()
        if len(clean_title) > 120:
            raise MemoryValidationError("memory title exceeds 120 characters", code="TITLE_TOO_LONG")
        if len(clean_content) > self.max_entry_chars:
            raise MemoryValidationError(
                f"memory content exceeds {self.max_entry_chars} characters",
                code="CONTENT_TOO_LONG",
            )
        if _looks_like_temporary_noise(clean_title, clean_content):
            raise MemoryValidationError(
                "temporary debug noise is not allowed in project memory",
                code="TEMPORARY_NOISE",
            )
        return cat, src, clean_title, clean_content

    def _format_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "mem_id": row["mem_id"],
            "workspace_id": row["workspace_id"],
            "category": row["category"],
            "title": redact_secrets(row["title"]),
            "content": redact_secrets(row["content"]),
            "source": row["source"],
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert(
        self,
        *,
        workspace_id: str,
        category: MemoryCategory | str,
        title: str,
        content: str,
        source: MemorySource | str,
        mem_id: str | None = None,
        active: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise MemoryValidationError("workspace_id must be non-empty", code="INVALID_WORKSPACE")
        cat, src, clean_title, clean_content = self._validate_fields(
            category=category, title=title, content=content, source=source
        )
        if mem_id is None:
            actual_id = f"mem_{uuid.uuid4().hex[:16]}"
        elif isinstance(mem_id, str) and mem_id.strip():
            actual_id = mem_id.strip()
        else:
            raise MemoryValidationError("mem_id must be a non-empty string", code="INVALID_MEM_ID")
        safe_title = redact_secrets(clean_title.strip())
        safe_content = redact_secrets(clean_content.strip())
        row = self.db.upsert_memory(
            mem_id=actual_id,
            workspace_id=workspace_id.strip(),
            category=cat,
            title=safe_title,
            content=safe_content,
            source=src,
            active=active,
        )
        return self._format_row(row)

    def get(self, mem_id: str) -> dict[str, Any]:
        if not isinstance(mem_id, str) or not mem_id.strip():
            raise MemoryValidationError("mem_id must be non-empty", code="INVALID_MEM_ID")
        row = self.db.get_memory(mem_id.strip())
        if row is None:
            raise MemoryNotFoundError(f"memory not found: {mem_id}")
        return self._format_row(row)

    def list(
        self,
        workspace_id: str,
        *,
        active_only: bool = True,
        category: MemoryCategory | str | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise MemoryValidationError("workspace_id must be non-empty", code="INVALID_WORKSPACE")
        cat = _coerce_category(category) if category is not None else None
        rows = self.db.list_memories(
            workspace_id.strip(),
            active_only=active_only,
            category=cat,
        )
        return [self._format_row(row) for row in rows]

    def deactivate(self, mem_id: str) -> dict[str, Any]:
        if not isinstance(mem_id, str) or not mem_id.strip():
            raise MemoryValidationError("mem_id must be non-empty", code="INVALID_MEM_ID")
        try:
            row = self.db.set_memory_active(mem_id.strip(), active=False)
        except RecordNotFoundError as exc:
            raise MemoryNotFoundError(f"memory not found: {mem_id}") from exc
        return self._format_row(row)

    def format_for_context(self, workspace_id: str, *, active_only: bool = True) -> str:
        memories = self.list(workspace_id, active_only=active_only)
        if not memories:
            return "（无共享项目备忘录）"
        lines = ["# 共享项目备忘录"]
        for item in memories:
            content = item["content"]
            if isinstance(content, str):
                content = " ".join(content.splitlines())
            lines.append(
                f"- [{item['category']}] {item['title']}: {content} "
                f"(source={item['source']}, id={item['mem_id']})"
            )
        return redact_secrets("\n".join(lines))
