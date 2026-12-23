"""R36: File-backed Ask-Neon handoff, atomic tickets and progress/resume.

This module is deterministic, stdlib-only and performs no network calls.
It is the shared output layer for Ask-Neon wrappers (CLI / MCP bridge):

* long Gemini/Neon replies are redacted and atomically written to
  ``.agent/plans/plan-<timestamp>.md``;
* callers receive a compact receipt capped at 300 tokens (configurable
  200-400 tokens) instead of the full text;
* plan replies can be split into ``.agent/tasks/NN-<slug>.md`` atomic
  tickets with strict 1-3 file scope and executable verify commands;
* ``.agent/progress.md`` carries a 5-10 line resume state across sessions;
* ``plan`` / ``debug`` / ``review`` prompt templates encode the contracts.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from daemon.redactor import redact_secrets

DEFAULT_PLAN_DIRNAME = Path(".agent") / "plans"
DEFAULT_TASKS_DIRNAME = Path(".agent") / "tasks"
DEFAULT_PROGRESS_RELPATH = Path(".agent") / "progress.md"
DEFAULT_MAX_RECEIPT_TOKENS = 300
MIN_RECEIPT_TOKENS = 200
MAX_RECEIPT_TOKENS = 400
DEFAULT_TICKET_MAX_LINES = 120
DEBUG_MAX_CHARS = 300
MAX_CODE_BLOCK_LINES = 30
HANDOFF_TRIGGER_TOKENS = 80
PROJECT_CONTEXT_FILES = (
    Path("docs") / "planning" / "00_PROJECT_BRIEF.md",
    Path("docs") / "planning" / "01_CURRENT_PHASE.md",
    Path("docs") / "planning" / "02_FILE_INDEX.md",
)
DEFAULT_MAX_PROJECT_CONTEXT_CHARS = 12000

DEFAULT_MODEL = "Neon"
DEFAULT_THINKING = "High"


class HandoffError(Exception):
    """Structured error raised by Ask-Neon handoff helpers."""

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": self.code, "message": self.message}
        if self.details:
            out["details"] = self.details
        return out


class TicketValidationError(HandoffError):
    def __init__(self, errors: list[dict[str, str]], **details: Any) -> None:
        super().__init__(
            "INVALID_ATOMIC_TICKETS",
            "atomic ticket validation failed",
            errors=errors,
            **details,
        )
        self.errors = errors


# ---------------------------------------------------------------------------
# Token budget helpers (deterministic, conservative, no external tokenizer)
# ---------------------------------------------------------------------------


def _is_wide_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3000 <= code <= 0x303F
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_tokens(text: str) -> int:
    """Conservative deterministic token estimate (CJK=1.5, other bytes/4)."""
    if not text:
        return 0
    wide = sum(1 for ch in text if _is_wide_char(ch))
    other_bytes = sum(len(ch.encode("utf-8")) for ch in text if not _is_wide_char(ch))
    return int(math.ceil(wide * 1.5 + other_bytes / 4.0))


def clamp_receipt_tokens(max_tokens: int | float | None) -> int:
    try:
        value = int(max_tokens if max_tokens is not None else DEFAULT_MAX_RECEIPT_TOKENS)
    except (TypeError, ValueError):
        value = DEFAULT_MAX_RECEIPT_TOKENS
    return max(MIN_RECEIPT_TOKENS, min(MAX_RECEIPT_TOKENS, value))


def truncate_to_tokens(text: str, max_tokens: int) -> str:
    text = str(text or "")
    limit = max(0, int(max_tokens))
    if limit <= 0:
        return ""
    if estimate_tokens(text) <= limit:
        return text
    ellipsis = "…"
    if estimate_tokens(ellipsis) > limit:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = text[:mid].rstrip() + ellipsis
        if estimate_tokens(candidate) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def truncate_chars(text: str, max_chars: int = DEBUG_MAX_CHARS) -> str:
    text = str(text or "")
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Workspace / atomic-IO helpers
# ---------------------------------------------------------------------------


def _workspace_root(workspace: Path | str | None) -> Path:
    root = Path(workspace).expanduser() if workspace else Path.cwd()
    root = root.resolve()
    if not root.exists():
        raise HandoffError("WORKSPACE_NOT_FOUND", f"workspace does not exist: {root}")
    if not root.is_dir():
        raise HandoffError("WORKSPACE_NOT_DIRECTORY", f"workspace is not a directory: {root}")
    return root


def _resolve_safe_target(
    workspace: Path,
    candidate: Path | str | None,
    default_rel: Path,
) -> tuple[Path, Path, str]:
    ws = _workspace_root(workspace)
    raw = Path(candidate) if candidate is not None else Path(default_rel)
    if any(part == ".." for part in raw.parts):
        raise HandoffError("PATH_TRAVERSAL", "path traversal ('..') is not allowed")
    target = raw if raw.is_absolute() else ws / raw
    # Check symlink components on the raw path before resolve() can hide them.
    try:
        raw_rel = target.relative_to(ws)
    except ValueError:
        raw_rel = None
    if raw_rel is not None:
        cur = ws
        for part in raw_rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise HandoffError("SYMLINK_REJECTED", f"symlink target rejected: {cur}")
    try:
        resolved = target.resolve(strict=False)
        rel = resolved.relative_to(ws)
    except (ValueError, OSError) as exc:
        raise HandoffError("PATH_ESCAPE", "target path escapes workspace") from exc
    # Also reject symlinked components after resolution (e.g. junctions).
    cur = ws
    for part in rel.parts:
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise HandoffError("SYMLINK_REJECTED", f"symlink target rejected: {cur}")
    return target, ws, rel.as_posix()


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    for idx in range(2, 1000):
        candidate = path.with_name(f"{stem}-{idx}{suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{stem}-{os.getpid()}{suffix}")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _plan_relpath(path: Path, ws: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(ws).as_posix()
    except Exception:
        return str(path)


# ---------------------------------------------------------------------------
# Prompt templates (plan / debug / review)
# ---------------------------------------------------------------------------

PLAN_PROMPT_TEMPLATE = """你是 Neon。当前为规划态（plan）。请只输出可直接执行的原子工单方案，不输出单体大文档。

任务：
{task}

附加上下文（如为空则忽略）：
{context}

硬性要求：
1. 复杂任务必须拆分为多张解耦的原子工单，顺序编号 01, 02, ...，每张对应 `.agent/tasks/NN-<slug>.md`；禁止输出单体大文档。
2. 每张工单改动范围严格 1–3 个文件，在 allowed_files 中列出（允许附大致行号）。
3. 禁止粘贴未修改的完整源码，禁止长篇方案 A/B/C 对比，禁止解释基础概念。
4. 只给硬信息：目标文件与大致行号、接口契约/伪代码级改动意图、明确可执行的本地验收命令（例如 `pytest tests/test_x.py`）。
5. 每张工单不超过 120 行。请严格使用以下 Markdown 格式输出（可重复多张）：

## Ticket 01: <slug>
- order_id: 01-<slug>
- allowed_files: path/to/file1.py, path/to/file2.py
- verify: pytest tests/test_x.py
- goal: 一句话目标
- contract: 接口契约 / 伪代码级改动意图
- steps:
  1. ...
"""

DEBUG_PROMPT_TEMPLATE = """你是 Neon。当前为排障态（debug）。只针对下列报错做最小根因定位与最小修复，禁止重新规划架构或重构无关代码。

报错栈：
{error}

涉事函数/片段：
{snippet}

问题描述：
{task}

输出硬性要求：
- 仅输出 3 行以内根因定位 + 最小修复 Unified Diff，总字数不超过 300 字。
- 禁止重构无关代码，禁止重新规划架构，禁止输出完整文件。
"""

REVIEW_PROMPT_TEMPLATE = """你是 Neon。当前为审阅态（review）。请输出精炼结论，不重新规划架构。

任务：
{task}

附加上下文：
{context}

硬性要求：
- 只列阻塞问题、风险与最小修复建议，按严重级别排序；最多 5 条。
- 不贴完整源码，不写长篇方案 A/B/C 对比，总字数不超过 400 字。
"""

_MODE_TEMPLATES = {
    "plan": PLAN_PROMPT_TEMPLATE,
    "debug": DEBUG_PROMPT_TEMPLATE,
    "review": REVIEW_PROMPT_TEMPLATE,
}


def normalize_mode(mode: str | None) -> str:
    value = str(mode or "plan").strip().lower()
    if value not in _MODE_TEMPLATES:
        raise HandoffError("INVALID_MODE", f"unsupported Ask-Neon mode: {mode!r}")
    return value


def load_project_context(
    workspace: str | Path | None,
    *,
    max_chars: int = DEFAULT_MAX_PROJECT_CONTEXT_CHARS,
) -> str:
    """Load redacted project fact-base docs from a workspace, bounded by chars."""
    if workspace is None:
        return ""
    root = Path(workspace)
    if not root.is_dir():
        return ""
    remaining = max(0, int(max_chars))
    if remaining <= 0:
        return ""
    parts: list[str] = []
    for rel in PROJECT_CONTEXT_FILES:
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        text = str(redact_secrets(text)).strip()
        header = f"### {rel.as_posix()}"
        allowance = remaining - len(header) - 2
        if allowance <= 0:
            break
        body = text
        if len(body) > allowance:
            suffix = "\n...[已截断]"
            body = (
                body[: allowance - len(suffix)] + suffix
                if allowance > len(suffix)
                else body[:allowance]
            )
        section = f"{header}\n{body}"
        parts.append(section)
        remaining -= len(section) + 2
        if remaining <= 0:
            break
    return "\n\n".join(parts)


def build_prompt(
    mode: str = "plan",
    task: str = "",
    *,
    error: str = "",
    snippet: str = "",
    context: str = "",
    workspace: str | Path | None = None,
    include_project_context: bool = True,
    max_project_context_chars: int = DEFAULT_MAX_PROJECT_CONTEXT_CHARS,
) -> str:
    normalized = normalize_mode(mode)
    template = _MODE_TEMPLATES[normalized]
    project_context = (
        load_project_context(workspace, max_chars=max_project_context_chars)
        if include_project_context and workspace is not None
        else ""
    )
    context_text = str(context or "").strip()
    if project_context:
        block = "项目事实基座（自动读取）:\n" + project_context
        context_text = f"{context_text}\n\n{block}" if context_text else block
    values = {
        "task": str(task or "").strip() or "（未提供，请按上下文执行）",
        "context": context_text or "（无）",
        "error": str(error or "").strip() or "（未提供）",
        "snippet": str(snippet or "").strip() or "（未提供）",
    }
    rendered = template.format(**values).strip()
    if project_context and "{context}" not in template:
        rendered += "\n\n附加上下文：\n项目事实基座（自动读取）:\n" + project_context
    return rendered.strip() + "\n"


# ---------------------------------------------------------------------------
# Atomic ticket parsing / validation / export
# ---------------------------------------------------------------------------

_TICKET_HEADING_RE = re.compile(
    r"^#{2,4}\s+(?P<raw>.+?)\s*$", re.M
)
_TICKET_NAME_RE = re.compile(
    r"^(?:Atomic\s+)?Ticket\s+(?P<id>\d{1,3}(?:[-_][A-Za-z0-9._-]+)?|T\d+[A-Za-z0-9._-]*)"
    r"(?:\s*[:：\-—]\s*(?P<title>.*))?$",
    re.I,
)
_TICKET_BARE_RE = re.compile(
    r"^(?P<id>\d{1,3}(?:[-_][A-Za-z0-9._-]+)?|T\d+[A-Za-z0-9._-]*)"
    r"(?:\s*[:：\-—]\s*(?P<title>.*))?$",
    re.I,
)
_META_LINE_RE = re.compile(
    r"^\s*[-*]\s*(?:\*\*)?(?P<key>[A-Za-z_][A-Za-z0-9 _\-]*|[\u4e00-\u9fff ]+?)(?:\*\*)?\s*[:：]\s*(?P<val>.*)$"
)
_FILES_KEYS = {"allowed_files", "files", "scope", "file_scope", "改动文件", "允许文件", "文件范围", "目标文件", "修改文件"}
_VERIFY_KEYS = {"verify", "verify_cmd", "verify_command", "验收", "验收命令", "验证命令"}
_LINES_KEYS = {"max_lines", "lines_max", "预算行数"}
_ORDER_KEYS = {"order_id", "ticket_id", "工单id", "工单编号"}
_GOAL_KEYS = {"goal", "目标"}
_CONTRACT_KEYS = {"contract", "interface", "接口契约", "改动意图"}
_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
_REPLAN_COMPARISON_RE = re.compile(
    r"^\s*#{1,6}\s*(?:方案|Option)\s*[A-CＡ-Ｃ]\b", re.M | re.I
)
_BASIC_CONCEPT_RE = re.compile(
    r"^\s*#{1,6}\s*(?:基础概念|概念介绍|什么是|Basic\s+concept)\b", re.M | re.I
)


def _split_files_value(value: str) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []
    if "," in text or "，" in text or ";" in text or "；" in text:
        parts = re.split(r"[,，;；]+", text)
    else:
        parts = [text]
    files: list[str] = []
    for item in parts:
        clean = item.strip().strip("`'\" ")
        clean = re.sub(r"^(?:[-*]\s*|\d+[.)]\s*)", "", clean).strip()
        if not clean:
            continue
        # Keep display path intact (line hints like path.py:10-20 are allowed).
        files.append(clean)
    return files


def _ticket_from_dict(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    files_raw = raw.get("allowed_files", raw.get("files", raw.get("scope", [])))
    if isinstance(files_raw, str):
        allowed_files = _split_files_value(files_raw)
    elif isinstance(files_raw, (list, tuple)):
        allowed_files = [str(item).strip().strip("`'\" ") for item in files_raw if str(item).strip()]
    else:
        allowed_files = []
    try:
        max_lines = int(raw.get("max_lines", raw.get("lines_max", DEFAULT_TICKET_MAX_LINES)))
    except (TypeError, ValueError):
        max_lines = DEFAULT_TICKET_MAX_LINES
    order_id = str(raw.get("order_id") or raw.get("ticket_id") or raw.get("id") or f"{index:02d}").strip()
    title = str(raw.get("title") or raw.get("slug") or "").strip()
    body = str(raw.get("body") or raw.get("raw") or "").strip()
    return {
        "order_id": order_id,
        "title": title,
        "allowed_files": allowed_files,
        "verify_cmd": str(raw.get("verify") or raw.get("verify_cmd") or raw.get("verify_command") or "").strip(),
        "max_lines": max_lines,
        "goal": str(raw.get("goal") or "").strip(),
        "contract": str(raw.get("contract") or raw.get("interface") or "").strip(),
        "steps": raw.get("steps") or [],
        "body": body,
        "raw": body or json.dumps(dict(raw), ensure_ascii=False, indent=2),
        "line_count": len((body or "").splitlines()) or 1,
    }


def _parse_json_tickets(text: str) -> list[dict[str, Any]]:
    candidates: list[str] = []
    stripped = text.strip()
    if stripped.startswith("[") or stripped.startswith("{"):
        candidates.append(stripped)
    for match in _FENCE_RE.finditer(text):
        block = match.group(1).strip()
        if block.startswith("[") or block.startswith("{"):
            candidates.append(block)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("tickets"), list):
            data = data["tickets"]
        if isinstance(data, list) and data and all(isinstance(item, Mapping) for item in data):
            return [_ticket_from_dict(item, idx + 1) for idx, item in enumerate(data)]
    return []


def parse_atomic_tickets(text: str) -> list[dict[str, Any]]:
    raw_text = str(text or "")
    heading_matches = list(_TICKET_HEADING_RE.finditer(raw_text))
    selected: list[tuple[re.Match[str], str, str, str]] = []
    for match in heading_matches:
        raw_heading = match.group("raw").strip()
        parsed = _TICKET_NAME_RE.match(raw_heading) or _TICKET_BARE_RE.match(raw_heading)
        if not parsed:
            continue
        selected.append((match, parsed.group("id"), (parsed.group("title") or "").strip(), raw_heading))
    if not selected and not heading_matches:
        return _parse_json_tickets(raw_text)
    if not selected:
        return []

    tickets: list[dict[str, Any]] = []
    for idx, (match, heading_id, heading_title, raw_heading) in enumerate(selected):
        start = match.start()
        end = selected[idx + 1][0].start() if idx + 1 < len(selected) else len(raw_text)
        raw_section = raw_text[start:end].rstrip()
        body_lines = raw_section.splitlines()
        section_body = "\n".join(body_lines[1:]) if len(body_lines) > 1 else ""
        order_id = str(heading_id)
        title = heading_title
        files: list[str] = []
        verify_cmd = ""
        max_lines = DEFAULT_TICKET_MAX_LINES
        goal = ""
        contract = ""
        steps: list[str] = []
        current_list_key: str | None = None
        for line in body_lines[1:]:
            meta = _META_LINE_RE.match(line)
            if meta:
                key_raw = meta.group("key").strip().lower().replace(" ", "_").replace("-", "_")
                val = meta.group("val").strip()
                current_list_key = None
                if key_raw in _ORDER_KEYS and val:
                    order_id = val.strip("`'\" ")
                elif key_raw in _FILES_KEYS:
                    current_list_key = "files"
                    files.extend(_split_files_value(val))
                elif key_raw in _VERIFY_KEYS:
                    verify_cmd = val.strip("`'\" ")
                elif key_raw in _LINES_KEYS and val:
                    try:
                        max_lines = int(re.sub(r"[^0-9]", "", val) or DEFAULT_TICKET_MAX_LINES)
                    except Exception:
                        max_lines = DEFAULT_TICKET_MAX_LINES
                elif key_raw in _GOAL_KEYS:
                    goal = val
                elif key_raw in _CONTRACT_KEYS:
                    contract = val
                elif key_raw in {"steps", "步骤"}:
                    current_list_key = "steps" if not val else None
                    if val:
                        steps.append(val)
                continue
            if current_list_key == "files":
                if re.match(r"^\s+[-*]\s+(.+)$", line):
                    files.extend(_split_files_value(re.sub(r"^\s+[-*]\s+", "", line)))
                    continue
                if line.strip() == "":
                    continue
                current_list_key = None
            if current_list_key == "steps":
                if re.match(r"^\s+[-*0-9]", line):
                    steps.append(re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", line).strip())
                    continue
                if line.strip() == "":
                    continue
                current_list_key = None
        # De-duplicate files while preserving display order.
        deduped_files: list[str] = []
        for item in files:
            if item not in deduped_files:
                deduped_files.append(item)
        tickets.append(
            {
                "order_id": order_id,
                "title": title,
                "allowed_files": deduped_files,
                "verify_cmd": verify_cmd,
                "max_lines": max_lines,
                "goal": goal,
                "contract": contract,
                "steps": steps,
                "body": raw_section,
                "raw": raw_section,
                "line_count": len(raw_section.splitlines()),
                "heading": raw_heading,
            }
        )
    return tickets


def _looks_complex_plan(text: str) -> bool:
    if len(text) > 1500:
        return True
    headings = [ln for ln in text.splitlines() if re.match(r"^#{2,4}\s+", ln)]
    if len(headings) > 3:
        return True
    if re.search(r"(?:阶段|Phase)\s*[1-9]", text, re.I) and len(headings) >= 2:
        return True
    return False


def validate_plan_output(
    text: str,
    *,
    tickets: list[dict[str, Any]] | None = None,
    complex_hint: bool | None = None,
) -> dict[str, Any]:
    raw_text = str(text or "")
    parsed_tickets = tickets if tickets is not None else parse_atomic_tickets(raw_text)
    complex_plan = _looks_complex_plan(raw_text) if complex_hint is None else bool(complex_hint)
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    if not parsed_tickets:
        errors.append(
            {
                "code": "MISSING_ATOMIC_TICKETS",
                "message": "plan output must contain one or more atomic ticket sections",
            }
        )
    elif complex_plan and len(parsed_tickets) < 2:
        errors.append(
            {
                "code": "MONOLITHIC_PLAN_REQUIRES_SPLIT",
                "message": "complex plans must be split into multiple atomic tickets (01, 02, ...)",
            }
        )

    for idx, ticket in enumerate(parsed_tickets, start=1):
        oid = str(ticket.get("order_id") or f"#{idx}")
        files = ticket.get("allowed_files") or []
        if not files:
            errors.append(
                {"code": "MISSING_ALLOWED_FILES", "message": f"ticket {oid}: allowed_files is required"}
            )
        elif len(files) > 3:
            errors.append(
                {
                    "code": "TOO_MANY_FILES",
                    "message": f"ticket {oid}: {len(files)} files exceeds the 1-3 file limit",
                }
            )
        verify_cmd = str(ticket.get("verify_cmd") or "").strip()
        if not verify_cmd:
            errors.append(
                {"code": "MISSING_VERIFY_COMMAND", "message": f"ticket {oid}: verify command is required"}
            )
        elif "\n" in verify_cmd:
            errors.append(
                {"code": "INVALID_VERIFY_COMMAND", "message": f"ticket {oid}: verify must be one executable command"}
            )
        max_lines = int(ticket.get("max_lines") or DEFAULT_TICKET_MAX_LINES)
        line_count = int(ticket.get("line_count") or len(str(ticket.get("raw") or "").splitlines()) or 1)
        if max_lines > DEFAULT_TICKET_MAX_LINES:
            errors.append(
                {
                    "code": "MAX_LINES_TOO_LARGE",
                    "message": f"ticket {oid}: max_lines {max_lines} exceeds {DEFAULT_TICKET_MAX_LINES}",
                }
            )
        elif line_count > max_lines:
            errors.append(
                {
                    "code": "TICKET_TOO_LONG",
                    "message": f"ticket {oid}: {line_count} lines exceeds max_lines {max_lines}",
                }
            )
        if not str(ticket.get("goal") or "").strip():
            warnings.append({"code": "MISSING_GOAL", "message": f"ticket {oid}: goal is recommended"})
        if not str(ticket.get("contract") or "").strip():
            warnings.append(
                {"code": "MISSING_CONTRACT", "message": f"ticket {oid}: contract/pseudocode intent is recommended"}
            )
        body = str(ticket.get("raw") or ticket.get("body") or "")
        for fence in _FENCE_RE.finditer(body):
            code_lines = [ln for ln in fence.group(1).splitlines() if ln.strip()]
            if len(code_lines) > MAX_CODE_BLOCK_LINES:
                errors.append(
                    {
                        "code": "UNMODIFIED_SOURCE_DUMP",
                        "message": f"ticket {oid}: fenced source block exceeds {MAX_CODE_BLOCK_LINES} lines",
                    }
                )
                break

    if len(_REPLAN_COMPARISON_RE.findall(raw_text)) >= 2:
        errors.append(
            {
                "code": "LONG_OPTION_COMPARISON",
                "message": "long 方案 A/B/C or Option A/B/C comparison is forbidden in planning mode",
            }
        )
    if _BASIC_CONCEPT_RE.search(raw_text):
        errors.append(
            {
                "code": "BASIC_CONCEPT_EXPLANATION",
                "message": "basic concept explanations are forbidden in planning mode",
            }
        )
    for fence in _FENCE_RE.finditer(raw_text):
        code_lines = [ln for ln in fence.group(1).splitlines() if ln.strip()]
        if len(code_lines) > MAX_CODE_BLOCK_LINES:
            if not any(err["code"] == "UNMODIFIED_SOURCE_DUMP" for err in errors):
                errors.append(
                    {
                        "code": "UNMODIFIED_SOURCE_DUMP",
                        "message": f"fenced code block exceeds {MAX_CODE_BLOCK_LINES} lines",
                    }
                )
            break

    return {
        "ok": not errors,
        "complex": complex_plan,
        "ticket_count": len(parsed_tickets),
        "tickets": parsed_tickets,
        "errors": errors,
        "warnings": warnings,
    }


def _slugify(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]+", "-", str(value or "").strip().lower())
    text = re.sub(r"-+", "-", text).strip("-._")
    return text[:48]


def _ticket_filename(ticket: Mapping[str, Any], index: int) -> str:
    order_id = str(ticket.get("order_id") or "").strip()
    title = str(ticket.get("title") or "").strip()
    match = re.match(r"^(\d{1,3})(?:[-_](.*))?$", order_id)
    if match:
        num = match.group(1).zfill(2)
        slug = _slugify(match.group(2) or title)
    else:
        tmatch = re.match(r"^[Tt](\d{1,3})(?:[-_](.*))?$", order_id)
        if tmatch:
            num = tmatch.group(1).zfill(2)
            slug = _slugify(tmatch.group(2) or title)
        else:
            num = f"{index:02d}"
            slug = _slugify(order_id or title or "ticket")
    return f"{num}-{slug}.md" if slug else f"{num}.md"


def write_atomic_tickets(
    text: str,
    workspace: Path | str,
    *,
    tickets: list[dict[str, Any]] | None = None,
    validate: bool = True,
    complex_hint: bool | None = None,
) -> list[str]:
    ws = _workspace_root(workspace)
    parsed = tickets if tickets is not None else parse_atomic_tickets(text)
    if validate:
        validation = validate_plan_output(text, tickets=parsed, complex_hint=complex_hint)
        if not validation["ok"]:
            raise TicketValidationError(validation["errors"])
    if not parsed:
        raise TicketValidationError(
            [{"code": "MISSING_ATOMIC_TICKETS", "message": "no atomic tickets found"}]
        )
    tasks_dir, _, tasks_rel = _resolve_safe_target(ws, None, DEFAULT_TASKS_DIRNAME)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    used: set[str] = set()
    for idx, ticket in enumerate(parsed, start=1):
        filename = _ticket_filename(ticket, idx)
        if filename in used:
            stem, suffix = os.path.splitext(filename)
            filename = f"{stem}-{idx}{suffix}"
        used.add(filename)
        target = tasks_dir / filename
        content = str(ticket.get("raw") or ticket.get("body") or "").rstrip()
        if not content.endswith("\n"):
            content += "\n"
        _atomic_write_text(target, content)
        written.append((Path(tasks_rel) / filename).as_posix())
    return written


def lint_ticket_file(path: Path | str, *, complex_hint: bool | None = None) -> dict[str, Any]:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return {
            "ok": False,
            "path": str(p),
            "errors": [{"code": "FILE_NOT_FOUND", "message": f"file not found: {p}"}],
            "warnings": [],
            "ticket_count": 0,
        }
    text = p.read_text(encoding="utf-8", errors="replace")
    result = validate_plan_output(text, complex_hint=complex_hint)
    result["path"] = str(p)
    return result


# ---------------------------------------------------------------------------
# Summary / handoff output
# ---------------------------------------------------------------------------


def summarize_reply(text: str, *, max_lines: int = 3, max_len: int = 90) -> list[str]:
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("```") or s in {"---", "***", "___"}:
            continue
        s = re.sub(r"^[#>*\-\d\.\)、\s]+", "", s).strip()
        s = re.sub(r"`([^`]+)`", r"\1", s)
        s = re.sub(r"\s+", " ", s)
        if not s:
            continue
        if len(s) > max_len:
            s = s[: max_len - 1].rstrip() + "…"
        if s not in lines:
            lines.append(s)
        if len(lines) >= max_lines:
            break
    return lines


def extract_next_step(text: str, ticket_paths: list[str] | None = None) -> str:
    pattern = re.compile(
        r"(?:下一步|next\s*step|next|后续步骤|立即执行|下一步动作)\s*[:：\-—]?\s*(.+)",
        re.I,
    )
    for raw in str(text or "").splitlines():
        match = pattern.search(raw.strip())
        if match:
            value = re.sub(r"^[>*\-\s]+", "", match.group(1)).strip()
            value = re.sub(r"\s+", " ", value)
            if value:
                return truncate_chars(value, 90)
    if ticket_paths:
        return f"按 {ticket_paths[0]} 逐单执行并更新 .agent/progress.md"
    return "读取落盘文件后继续，并按需更新 .agent/progress.md"


def format_debug_output(text: str, *, max_chars: int = DEBUG_MAX_CHARS) -> str:
    cleaned = redact_secrets(str(text or "").strip())
    # Collapse excessive blank lines while keeping diff blocks readable.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return truncate_chars(cleaned, max_chars)


def _build_plan_markdown(metadata: Mapping[str, Any], body: str) -> str:
    lines = ["---"]
    for key in ("mode", "model", "thinking", "created_at", "source", "session_id", "turn_id"):
        value = metadata.get(key)
        if value is None:
            continue
        clean = re.sub(r"[\r\n]+", " ", str(value)).strip()
        clean = clean.replace("---", "- - -")
        lines.append(f"{key}: {clean}")
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + body.rstrip() + "\n"


def _compact_plan_result(
    *,
    mode: str,
    plan_rel: str,
    sha256: str,
    size: int,
    summary: list[str],
    next_step: str,
    ticket_paths: list[str],
    ticket_error: str | None,
    max_tokens: int,
) -> dict[str, Any]:
    summary_text = " | ".join(summary[:3])
    tickets_view = ticket_paths[:5]

    def make_receipt(sum_text: str, next_text: str, ticket_view: list[str]) -> str:
        parts = [f"plan_path: {plan_rel}", f"sha256: {sha256}"]
        if sum_text:
            parts.append(f"summary: {sum_text}")
        if next_text:
            parts.append(f"next: {next_text}")
        if ticket_view:
            parts.append("tickets: " + ", ".join(ticket_view))
        return "\n".join(parts)

    receipt = truncate_to_tokens(make_receipt(summary_text, next_step, tickets_view), max_tokens)
    result: dict[str, Any] = {
        "ok": True,
        "mode": mode,
        "plan_path": plan_rel,
        "sha256": sha256,
        "bytes": size,
        "summary": summary_text,
        "next_step": next_step,
        "tickets": tickets_view,
        "receipt": receipt,
        "receipt_tokens": estimate_tokens(receipt),
    }
    if ticket_error:
        result["ticket_error"] = ticket_error
    # Hard guarantee: default JSON payload stays within the configured token budget.
    while estimate_tokens(json.dumps(result, ensure_ascii=False)) > max_tokens:
        if len(result.get("tickets") or []) > 1:
            result["tickets"] = result["tickets"][:-1]
            continue
        if result.get("tickets"):
            result["tickets"] = []
            if ticket_error is None and ticket_paths:
                result["ticket_error"] = "RECEIPT_BUDGET_TRUNCATED"
            continue
        if result.get("summary") and len(str(result["summary"])) > 12:
            result["summary"] = str(result["summary"])[: max(8, len(str(result["summary"])) // 2)].rstrip() + "…"
            continue
        if result.get("next_step") and len(str(result["next_step"])) > 12:
            result["next_step"] = str(result["next_step"])[: max(8, len(str(result["next_step"])) // 2)].rstrip() + "…"
            continue
        new_receipt = truncate_to_tokens(
            str(result.get("receipt") or ""), max(12, estimate_tokens(str(result.get("receipt") or "")) // 2)
        )
        if new_receipt == result.get("receipt"):
            result["receipt"] = ""
            result["receipt_tokens"] = 0
            break
        result["receipt"] = new_receipt
        result["receipt_tokens"] = estimate_tokens(new_receipt)
    return result


def handoff_raw_reply(
    raw_text: str,
    *,
    workspace: Path | str | None = None,
    mode: str = "plan",
    model: str = DEFAULT_MODEL,
    thinking: str = DEFAULT_THINKING,
    max_tokens: int = DEFAULT_MAX_RECEIPT_TOKENS,
    plan_path: Path | str | None = None,
    full: bool = False,
    metadata: Mapping[str, Any] | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    parse_tickets: bool | None = None,
    strict_tickets: bool = False,
    complex_hint: bool | None = None,
    topic: str | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    normalized_mode = normalize_mode(mode)
    budget = clamp_receipt_tokens(max_tokens)
    ws = _workspace_root(workspace)
    redacted = redact_secrets(str(raw_text if raw_text is not None else ""))
    now = _utc_now()
    timestamp = now.strftime("%Y%m%d-%H%M%S-%f")
    if plan_path is not None:
        candidate = Path(plan_path)
        if candidate.suffix.lower() != ".md":
            raise HandoffError("INVALID_PLAN_PATH", "plan path must end with .md")
        target, ws, plan_rel = _resolve_safe_target(ws, candidate, DEFAULT_PLAN_DIRNAME / f"plan-{timestamp}.md")
    elif topic is not None:
        slug = _slugify(str(topic))[:60]
        if not slug:
            raise HandoffError("INVALID_TOPIC", "topic must contain alphanumeric characters")
        default_target = DEFAULT_PLAN_DIRNAME / f"plan-{slug}.md"
        target, ws, plan_rel = _resolve_safe_target(ws, default_target, default_target)
    else:
        default_target = DEFAULT_PLAN_DIRNAME / f"plan-{timestamp}.md"
        target, ws, _ = _resolve_safe_target(ws, None, default_target)
        if target.exists():
            target = _unique_path(target)
            plan_rel = _plan_relpath(target, ws)
        else:
            plan_rel = default_target.as_posix()

    existing_sha: str | None = None
    if target.exists():
        if not target.is_file():
            raise HandoffError("TARGET_NOT_FILE", f"plan target is not a regular file: {plan_rel}")
        try:
            existing_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError as exc:
            raise HandoffError("READ_FAILED", f"failed to read existing plan: {exc}") from exc
    expected = (expected_sha256 or "").strip().lower()
    explicit_target = plan_path is not None or topic is not None
    if expected:
        if existing_sha is None or expected != existing_sha:
            raise HandoffError(
                "CONFLICT",
                "expected_sha256 does not match current file; refusing to overwrite",
                current_sha256=existing_sha or "",
                expected_sha256=expected,
                plan_path=plan_rel,
            )
    elif existing_sha is not None and explicit_target:
        raise HandoffError(
            "CONFLICT",
            "plan target already exists; pass matching expected_sha256 to overwrite",
            current_sha256=existing_sha,
            expected_sha256="",
            plan_path=plan_rel,
        )

    meta: dict[str, Any] = {
        "mode": normalized_mode,
        "model": model or DEFAULT_MODEL,
        "thinking": thinking or DEFAULT_THINKING,
        "created_at": now.isoformat(),
        "source": "ask_neon",
    }
    if session_id:
        meta["session_id"] = str(session_id)[:120]
    if turn_id:
        meta["turn_id"] = str(turn_id)[:120]
    if metadata:
        for key, value in metadata.items():
            if key not in meta and value is not None:
                meta[key] = value
    doc_text = _build_plan_markdown(meta, redacted)
    _atomic_write_text(target, doc_text)
    digest = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    size = len(doc_text.encode("utf-8"))

    should_parse_tickets = normalized_mode == "plan" if parse_tickets is None else bool(parse_tickets)
    ticket_paths: list[str] = []
    ticket_error: str | None = None
    if should_parse_tickets:
        parsed = parse_atomic_tickets(redacted)
        if parsed:
            validation = validate_plan_output(
                redacted, tickets=parsed, complex_hint=complex_hint if complex_hint is not None else None
            )
            if validation["ok"]:
                ticket_paths = write_atomic_tickets(
                    redacted, ws, tickets=parsed, validate=False
                )
            else:
                ticket_error = validation["errors"][0]["code"] if validation["errors"] else "INVALID_ATOMIC_TICKETS"
                if strict_tickets:
                    raise TicketValidationError(validation["errors"])
        elif strict_tickets:
            raise TicketValidationError(
                [{"code": "MISSING_ATOMIC_TICKETS", "message": "no atomic tickets found"}]
            )

    if normalized_mode == "debug":
        debug_output = format_debug_output(redacted, max_chars=DEBUG_MAX_CHARS)
        debug_output = truncate_to_tokens(debug_output, max(40, budget // 2))
        receipt = truncate_to_tokens(
            f"plan_path: {plan_rel}\nsha256: {digest}\nsummary: {debug_output}",
            budget,
        )
        result: dict[str, Any] = {
            "ok": True,
            "mode": "debug",
            "plan_path": plan_rel,
            "sha256": digest,
            "bytes": size,
            "output": debug_output,
            "debug_chars": len(debug_output),
            "receipt": receipt,
            "receipt_tokens": estimate_tokens(receipt),
        }
        if ticket_error:
            result["ticket_error"] = ticket_error
        if not full:
            while estimate_tokens(json.dumps(result, ensure_ascii=False)) > budget and len(debug_output) > 12:
                debug_output = debug_output[: max(12, len(debug_output) * 3 // 4)].rstrip()
                receipt = truncate_to_tokens(
                    f"plan_path: {plan_rel}\nsha256: {digest}\nsummary: {debug_output}",
                    max(40, budget // 2),
                )
                result["output"] = debug_output
                result["debug_chars"] = len(debug_output)
                result["receipt"] = receipt
                result["receipt_tokens"] = estimate_tokens(receipt)
        if full:
            result["full_text"] = redacted
        return result

    summary = summarize_reply(redacted, max_lines=3)
    next_step = extract_next_step(redacted, ticket_paths)
    result = _compact_plan_result(
        mode=normalized_mode,
        plan_rel=plan_rel,
        sha256=digest,
        size=size,
        summary=summary,
        next_step=next_step,
        ticket_paths=ticket_paths,
        ticket_error=ticket_error,
        max_tokens=budget,
    )
    if full:
        result["full_text"] = redacted
    return result


# ---------------------------------------------------------------------------
# Progress / resume (no-loss session continuation)
# ---------------------------------------------------------------------------

_PROGRESS_LABELS = [
    ("goal", "当前目标"),
    ("ticket_id", "当前工单"),
    ("status", "工单状态"),
    ("changed", "改动文件/提交"),
    ("verify", "验收命令/结果"),
    ("blockers", "阻塞/待决"),
    ("next_ticket", "下一工单"),
]
_PROGRESS_LABEL_MAP = {label: key for key, label in _PROGRESS_LABELS}


def parse_progress_text(text: str) -> dict[str, str]:
    state = {key: "" for key, _ in _PROGRESS_LABELS}
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line.startswith("-"):
            continue
        match = re.match(r"^-\s*(?P<label>[^:：]+?)\s*[:：]\s*(?P<value>.*)$", line)
        if not match:
            continue
        label = match.group("label").strip()
        key = _PROGRESS_LABEL_MAP.get(label) or label.lower().replace(" ", "_")
        if key in state:
            state[key] = match.group("value").strip()
    return state


def render_progress_text(state: Mapping[str, Any]) -> str:
    def val(key: str, default: str = "无") -> str:
        raw = state.get(key)
        if raw is None:
            return default
        text = re.sub(r"\s+", " ", str(raw)).strip()
        return text or default

    lines = ["# Agent Progress"]
    lines.append(f"- 当前目标: {val('goal', '未设置')}")
    lines.append(f"- 当前工单: {val('ticket_id', '无')}")
    lines.append(f"- 工单状态: {val('status', 'pending')}")
    lines.append(f"- 改动文件/提交: {val('changed')}")
    lines.append(f"- 验收命令/结果: {val('verify')}")
    lines.append(f"- 阻塞/待决: {val('blockers')}")
    lines.append(f"- 下一工单: {val('next_ticket')}")
    if state.get("notes"):
        lines.append(f"- 备注: {val('notes')}")
    if state.get("updated_at"):
        lines.append(f"- 更新时间: {val('updated_at')}")
    return "\n".join(lines[:10]) + "\n"


def progress_path(workspace: Path | str) -> Path:
    return _workspace_root(workspace) / DEFAULT_PROGRESS_RELPATH


def read_progress(workspace: Path | str) -> dict[str, Any]:
    ws = _workspace_root(workspace)
    path = ws / DEFAULT_PROGRESS_RELPATH
    if not path.is_file():
        return {"ok": False, "exists": False, "path": DEFAULT_PROGRESS_RELPATH.as_posix(), "raw": "", "state": {}}
    raw = path.read_text(encoding="utf-8", errors="replace")
    return {
        "ok": True,
        "exists": True,
        "path": DEFAULT_PROGRESS_RELPATH.as_posix(),
        "raw": raw,
        "state": parse_progress_text(raw),
    }


def write_progress(
    workspace: Path | str,
    *,
    goal: str | None = None,
    ticket_id: str | None = None,
    status: str | None = None,
    changed_files: str | list[str] | None = None,
    commit: str | None = None,
    verify_cmd: str | None = None,
    verify_result: str | None = None,
    blockers: str | None = None,
    next_ticket: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    ws = _workspace_root(workspace)
    target, _, rel = _resolve_safe_target(ws, None, DEFAULT_PROGRESS_RELPATH)
    existing = read_progress(ws)
    state: dict[str, Any] = dict(existing.get("state") or {})
    if goal is not None:
        state["goal"] = goal
    if ticket_id is not None:
        state["ticket_id"] = ticket_id
    if status is not None:
        state["status"] = status
    if changed_files is not None:
        if isinstance(changed_files, (list, tuple)):
            files_text = ", ".join(str(item).strip() for item in changed_files if str(item).strip())
        else:
            files_text = str(changed_files)
        if commit:
            files_text = f"{files_text} @ {commit}".strip()
        state["changed"] = files_text
    elif commit is not None:
        current = str(state.get("changed") or "").strip()
        if "@" in current:
            state["changed"] = current.split("@", 1)[0].strip() + f" @ {commit}"
        else:
            state["changed"] = f"{current} @ {commit}".strip()
    if verify_cmd is not None or verify_result is not None:
        cmd = verify_cmd if verify_cmd is not None else str(state.get("verify") or "").split("->", 1)[0].strip()
        res = verify_result if verify_result is not None else (
            str(state.get("verify") or "").split("->", 1)[1].strip()
            if "->" in str(state.get("verify") or "")
            else ""
        )
        state["verify"] = f"{cmd} -> {res}".strip(" ->")
    if blockers is not None:
        state["blockers"] = blockers
    if next_ticket is not None:
        state["next_ticket"] = next_ticket
    if notes is not None:
        state["notes"] = notes
    state["updated_at"] = _utc_now().isoformat()
    raw = render_progress_text(state)
    line_count = len(raw.rstrip("\n").splitlines())
    if not (5 <= line_count <= 10):
        raise HandoffError("INVALID_PROGRESS_LENGTH", f"progress.md must be 5-10 lines, got {line_count}")
    _atomic_write_text(target, raw)
    return {
        "ok": True,
        "path": rel,
        "lines": line_count,
        "raw": raw,
        "state": state,
    }


def resume_from_progress(workspace: Path | str) -> dict[str, Any]:
    ws = _workspace_root(workspace)
    progress = read_progress(ws)
    if not progress.get("exists"):
        return {
            "ok": False,
            "error": "PROGRESS_NOT_FOUND",
            "message": "run ask_neon progress first or provide .agent/progress.md",
        }
    state = progress.get("state") or {}
    next_raw = str(state.get("next_ticket") or "").strip()
    next_rel = ""
    ticket_content = ""
    if next_raw and next_raw not in {"无", "-", "none", "None"}:
        candidate = Path(next_raw.split("（", 1)[0].strip().strip("`'\" "))
        try:
            target, _, next_rel = _resolve_safe_target(ws, candidate, DEFAULT_PROGRESS_RELPATH)
            if target.is_file():
                ticket_content = target.read_text(encoding="utf-8", errors="replace")
            else:
                next_rel = candidate.as_posix()
        except HandoffError:
            next_rel = next_raw
    prompt = (
        "你是执行子 Agent。只依据以下 progress.md 与下一工单执行，不读取无关历史。\n\n"
        "=== progress.md ===\n"
        f"{progress.get('raw', '').rstrip()}\n\n"
        f"=== 下一工单: {next_rel or '（未指定）'} ===\n"
        f"{ticket_content.rstrip() if ticket_content else '（工单文件不存在；先按 progress.md 确认下一步）'}\n\n"
        "完成后只汇报 PASS/FAIL 与改动文件清单，并更新 .agent/progress.md。\n"
    )
    return {
        "ok": True,
        "progress_path": progress.get("path"),
        "progress_text": progress.get("raw"),
        "state": state,
        "next_ticket_path": next_rel,
        "next_ticket_exists": bool(ticket_content),
        "next_ticket_content": ticket_content,
        "resume_prompt": prompt,
    }


def format_bridge_messages_handoff(
    result: Mapping[str, Any],
    *,
    workspace: Path | str | None,
    params: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Apply file-backed handoff to long Gemini answers in MCP bridge messages.

    Only non-empty Gemini/assistant answer messages exceeding the trigger
    threshold are redirected; short replies and non-answer kinds (thinking,
    tool, status, sync phases, ...) pass through untouched. Explicit
    ``full=True`` or ``handoff=False`` bypasses truncation.
    """
    out = dict(result)
    messages = out.get("messages")
    if not isinstance(messages, list):
        return out
    merged_params = dict(params or {})
    merged_payload = dict(payload or {})
    if full or merged_params.get("full") is True or merged_params.get("handoff") is False:
        return out
    mode = str(merged_params.get("handoff_mode") or merged_params.get("mode") or "plan")
    custom_plan_path = merged_params.get("plan_path")
    transformed = 0
    new_messages: list[Any] = []
    for item in messages:
        if not isinstance(item, Mapping):
            new_messages.append(item)
            continue
        role = str(item.get("role") or "").lower()
        kind = str(item.get("kind") or "").lower()
        text = str(item.get("text") or "")
        non_answer_kinds = {
            "thinking", "reasoning", "tool", "tool_call", "tool_result", "tool_use",
            "status", "event", "sync_phase", "phase", "patch", "delta", "stream", "error",
        }
        if role not in {"gemini", "assistant"} or kind in non_answer_kinds or not text.strip():
            new_messages.append(item)
            continue
        if estimate_tokens(text) <= HANDOFF_TRIGGER_TOKENS and len(text) <= 240:
            new_messages.append(item)
            continue
        msg = dict(item)
        try:
            handoff = handoff_raw_reply(
                text,
                workspace=workspace or merged_payload.get("workspace_path") or Path.cwd(),
                mode=mode,
                session_id=str(merged_payload.get("advisor_session_id") or out.get("advisor_session_id") or "") or None,
                turn_id=str(item.get("turn_id") or "") or None,
                plan_path=custom_plan_path,
                topic=(None if custom_plan_path else merged_params.get("topic")),
                expected_sha256=merged_params.get("expected_sha256"),
                full=False,
            )
            msg["text"] = handoff.get("receipt") or handoff.get("output") or truncate_to_tokens(text, 300)
            msg["handoff"] = {
                "plan_path": handoff.get("plan_path"),
                "sha256": handoff.get("sha256"),
                "receipt_tokens": handoff.get("receipt_tokens"),
            }
            msg["handoff_applied"] = True
            transformed += 1
        except Exception as exc:
            msg["text"] = truncate_to_tokens(redact_secrets(text), DEFAULT_MAX_RECEIPT_TOKENS)
            msg["handoff_applied"] = True
            msg["handoff_error"] = getattr(exc, "code", type(exc).__name__)
            transformed += 1
        new_messages.append(msg)
    if transformed:
        out["messages"] = new_messages
        out["handoff_applied"] = True
        out["handoff_count"] = transformed
    return out
