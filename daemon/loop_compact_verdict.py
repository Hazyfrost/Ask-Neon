"""R21 compact reviewer output parser, verdict mapper and need_files validator."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from daemon.loop_verifier import is_sensitive_path
from daemon.redactor import redact_secrets

COMPACT_VERDICTS = ("PASS", "WARN", "BLOCK", "REVISE")
MAX_BLOCKERS = 5
MAX_NEED_FILES = 3
MAX_BLOCKER_LOC_CHARS = 200
MAX_BLOCKER_TEXT_CHARS = 500
MAX_RATIONALE_CHARS = 300
MAX_PULL_SPAN_LINES = 120
MAX_PULL_ROUND_LINES = 300
MAX_PULL_ROUNDS_PER_TASK = 2
MAX_PULL_REQUESTS_PER_ROUND = 3


class CompactReviewError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message}


@dataclass
class CompactReview:
    verdict: str
    blockers: list[dict[str, str]] = field(default_factory=list)
    need_files: list[dict[str, Any]] = field(default_factory=list)
    ledger_patch: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "blockers": [dict(item) for item in self.blockers],
            "need_files": [dict(item) for item in self.need_files],
            "ledger_patch": dict(self.ledger_patch),
            "rationale": self.rationale,
        }


@dataclass
class PullDecision:
    request_key: str
    path: str
    start_line: int
    end_line: int
    reason: str
    accepted: bool
    status: str
    error: str = ""
    content: str = ""
    lines_returned: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_key": self.request_key,
            "path": self.path,
            "start_line": int(self.start_line),
            "end_line": int(self.end_line),
            "reason": self.reason,
            "accepted": bool(self.accepted),
            "status": self.status,
            "error": self.error,
            "content": self.content,
            "lines_returned": int(self.lines_returned),
        }


def parse_compact_review(raw: str) -> CompactReview:
    """Parse and clamp a compact reviewer JSON response."""

    if isinstance(raw, Mapping):
        doc: Any = dict(raw)
    else:
        text = "" if raw is None else str(raw).strip()
        if not text:
            raise CompactReviewError("COMPACT_PARSE_FAILED", "empty reviewer response")
        fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
        if fenced:
            text = fenced.group(1).strip()
        try:
            doc = json.loads(text)
        except Exception:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                raise CompactReviewError("COMPACT_PARSE_FAILED", "reviewer response is not valid JSON")
            try:
                doc = json.loads(text[start : end + 1])
            except Exception as exc:
                raise CompactReviewError("COMPACT_PARSE_FAILED", "reviewer response is not valid JSON") from exc
    if not isinstance(doc, Mapping):
        raise CompactReviewError("COMPACT_PARSE_FAILED", "reviewer response must be a JSON object")

    verdict = str(doc.get("verdict") or "").strip().upper()
    if verdict not in COMPACT_VERDICTS:
        raise CompactReviewError(
            "COMPACT_VERDICT_INVALID",
            f"compact verdict must be one of PASS/WARN/BLOCK/REVISE, got {verdict or '<empty>'}",
        )

    blockers: list[dict[str, str]] = []
    raw_blockers = doc.get("blockers")
    if isinstance(raw_blockers, list):
        for item in raw_blockers[:MAX_BLOCKERS]:
            if isinstance(item, Mapping):
                loc = str(item.get("loc") or item.get("location") or "").strip()[:MAX_BLOCKER_LOC_CHARS]
                issue = str(item.get("issue") or item.get("problem") or "").strip()[:MAX_BLOCKER_TEXT_CHARS]
                fix = str(item.get("fix") or item.get("suggestion") or "").strip()[:MAX_BLOCKER_TEXT_CHARS]
                if not (loc or issue or fix):
                    continue
                blockers.append({"loc": loc, "issue": issue, "fix": fix})
            elif isinstance(item, str) and item.strip():
                blockers.append({"loc": "", "issue": item.strip()[:MAX_BLOCKER_TEXT_CHARS], "fix": ""})

    need_files: list[dict[str, Any]] = []
    raw_need = doc.get("need_files")
    if isinstance(raw_need, list):
        for item in raw_need[:MAX_NEED_FILES]:
            if not isinstance(item, Mapping):
                continue
            path_value = str(item.get("path") or item.get("file") or "").strip().replace("\\", "/")
            try:
                start_line = int(item.get("start_line", item.get("start", 1)) or 1)
            except Exception:
                start_line = 1
            try:
                end_line = int(item.get("end_line", item.get("end", start_line)) or start_line)
            except Exception:
                end_line = start_line
            start_line = max(1, start_line)
            end_line = max(start_line, end_line)
            reason = str(item.get("reason") or "").strip()[:300]
            if not path_value:
                continue
            need_files.append(
                {
                    "path": path_value[:300],
                    "start_line": start_line,
                    "end_line": end_line,
                    "reason": reason,
                }
            )

    raw_patch = doc.get("ledger_patch")
    ledger_patch = dict(raw_patch) if isinstance(raw_patch, Mapping) else {}

    rationale = ""
    if verdict == "BLOCK":
        rationale = str(doc.get("rationale") or "").strip()[:MAX_RATIONALE_CHARS]
    return CompactReview(
        verdict=verdict,
        blockers=blockers,
        need_files=need_files,
        ledger_patch=ledger_patch,
        rationale=rationale,
    )


def _as_compact(value: CompactReview | Mapping[str, Any]) -> CompactReview:
    if isinstance(value, CompactReview):
        return value
    body = dict(value or {})
    return CompactReview(
        verdict=str(body.get("verdict") or body.get("raw_verdict") or "").strip().upper(),
        blockers=[dict(x) for x in (body.get("blockers") or []) if isinstance(x, Mapping)],
        need_files=[dict(x) for x in (body.get("need_files") or []) if isinstance(x, Mapping)],
        ledger_patch=dict(body.get("ledger_patch") or {}) if isinstance(body.get("ledger_patch"), Mapping) else {},
        rationale=str(body.get("rationale") or ""),
    )


def map_compact_to_verdict(compact: CompactReview | Mapping[str, Any]) -> dict[str, Any]:
    """Map compact verdict to R15 PASS/WARN/BLOCK + deterministic advice text."""

    item = _as_compact(compact)
    raw_verdict = item.verdict
    if raw_verdict == "REVISE":
        mapped = "BLOCK"
    elif raw_verdict in ("PASS", "WARN", "BLOCK"):
        mapped = raw_verdict
    else:
        raise CompactReviewError("COMPACT_VERDICT_INVALID", f"invalid compact verdict: {raw_verdict}")

    blocker_lines = [
        f"- {str(b.get('loc') or '<general>')}: {str(b.get('issue') or '').strip()}"
        + (f" -> {str(b.get('fix') or '').strip()}" if str(b.get("fix") or "").strip() else "")
        for b in item.blockers
    ]
    if raw_verdict == "PASS":
        summary = "PASS: no blockers."
        advice = "PASS: proceed."
    elif raw_verdict == "WARN":
        summary = f"WARN: {len(item.blockers)} warning(s)."
        advice = "\n".join(blocker_lines) or "WARN: review warnings before proceeding."
    elif raw_verdict == "REVISE":
        summary = f"REVISE -> BLOCK: {len(item.blockers)} blocker(s); revise and resubmit."
        advice = "REVISE: fix blockers before resubmitting.\n" + "\n".join(blocker_lines)
        advice = advice.strip()
    else:
        summary = f"BLOCK: {len(item.blockers)} blocker(s)."
        advice = "\n".join(blocker_lines) or "BLOCK: fix blockers before resubmitting."
    return {
        "verdict": mapped,
        "raw_verdict": raw_verdict,
        "summary_one_line": summary[:300],
        "advice_for_ag": advice[:2000],
        "blockers": [dict(b) for b in item.blockers],
        "need_files": [dict(n) for n in item.need_files],
        "ledger_patch": dict(item.ledger_patch),
        "rationale": item.rationale if raw_verdict == "BLOCK" else "",
        "loop_action": {"sub_action": "revise"} if raw_verdict == "REVISE" else None,
    }


def format_executor_feedback(compact: CompactReview | Mapping[str, Any]) -> dict[str, Any]:
    """Only forward blockers (or a very short PASS) to the executor."""

    item = _as_compact(compact)
    mapped = map_compact_to_verdict(item)
    if item.verdict == "PASS":
        return {
            "verdict": "PASS",
            "raw_verdict": "PASS",
            "feedback": "PASS",
            "blockers": [],
            "need_files": [],
            "archive_required": False,
        }
    lines = [
        f"- {str(b.get('loc') or '<general>')}: {str(b.get('issue') or '').strip()}"
        + (f" -> {str(b.get('fix') or '').strip()}" if str(b.get("fix") or "").strip() else "")
        for b in item.blockers
    ]
    prefix = "REVISE" if item.verdict == "REVISE" else mapped["verdict"]
    feedback = prefix + (":\n" + "\n".join(lines) if lines else ": no blocker details provided")
    return {
        "verdict": mapped["verdict"],
        "raw_verdict": item.verdict,
        "feedback": feedback[:1800],
        "blockers": [dict(b) for b in item.blockers],
        "need_files": [dict(n) for n in item.need_files],
        "archive_required": True,
    }


def _request_key(path: str, start_line: int, end_line: int) -> str:
    raw = f"{path}:{int(start_line)}:{int(end_line)}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:32]


def validate_need_files(
    reqs: Sequence[Mapping[str, Any]] | Sequence[Any],
    ws_root: Path,
    existing_pulls: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    gate_task_id: str = "",
    pull_round: int | None = None,
    permission_checker: Callable[[str, Path], bool] | None = None,
    max_round_lines: int = MAX_PULL_ROUND_LINES,
    max_span_lines: int = MAX_PULL_SPAN_LINES,
) -> list[PullDecision]:
    """Validate bounded read-only need_files pulls with dedupe and redaction."""

    root = Path(ws_root).expanduser().resolve()
    existing_list: list[dict[str, Any]] = []
    if isinstance(existing_pulls, Mapping):
        existing_list = [dict(v) for v in existing_pulls.values() if isinstance(v, Mapping)]
    elif isinstance(existing_pulls, Sequence) and not isinstance(existing_pulls, (str, bytes)):
        existing_list = [dict(v) for v in existing_pulls if isinstance(v, Mapping)]

    used_rounds = set()
    for entry in existing_list:
        try:
            r = int(entry.get("pull_round") or 0)
        except Exception:
            r = 0
        if r > 0:
            used_rounds.add(r)
    if pull_round is None:
        if used_rounds:
            current_round = max(used_rounds) + 1
        else:
            current_round = len(existing_list) + 1 if existing_list else 1
    else:
        current_round = max(1, int(pull_round))

    existing_keys: set[str] = set()
    existing_ranges: set[tuple[str, int, int]] = set()
    used_round_lines = 0
    for entry in existing_list:
        key = str(entry.get("request_key") or "").strip()
        if key:
            existing_keys.add(key)
        path_value = str(entry.get("path") or "").replace("\\", "/").lstrip("./")
        if not path_value and entry.get("paths_json"):
            try:
                paths = json.loads(str(entry.get("paths_json")))
                if isinstance(paths, list) and paths and isinstance(paths[0], Mapping):
                    path_value = str(paths[0].get("path") or "").replace("\\", "/").lstrip("./")
            except Exception:
                pass
        try:
            s = int(entry.get("start_line") or entry.get("start") or 0)
            e = int(entry.get("end_line") or entry.get("end") or 0)
        except Exception:
            s = e = 0
        if path_value and s and e:
            existing_ranges.add((path_value, s, e))
            if not key:
                existing_keys.add(_request_key(path_value, s, e))
        try:
            entry_round = int(entry.get("pull_round") or 0)
        except Exception:
            entry_round = 0
        if entry_round == current_round or (entry_round == 0 and current_round == 1):
            try:
                used_round_lines += int(entry.get("lines_returned") or max(0, e - s + 1 if (s and e) else 0))
            except Exception:
                pass

    round_exceeded = current_round > MAX_PULL_ROUNDS_PER_TASK
    decisions: list[PullDecision] = []
    local_keys: set[str] = set()
    local_ranges: set[tuple[str, int, int]] = set()
    used_lines = used_round_lines
    accepted_count = 0

    for raw_req in reqs or []:
        if not isinstance(raw_req, Mapping):
            try:
                raw_req = dict(raw_req)
            except Exception:
                continue
        raw_path = str(raw_req.get("path") or raw_req.get("file") or "").strip()
        raw_slash = raw_path.replace("\\", "/")
        norm_path = raw_slash
        while norm_path.startswith("./"):
            norm_path = norm_path[2:]
        try:
            start_line = max(1, int(raw_req.get("start_line", raw_req.get("start", 1)) or 1))
        except Exception:
            start_line = 1
        try:
            end_line = max(start_line, int(raw_req.get("end_line", raw_req.get("end", start_line)) or start_line))
        except Exception:
            end_line = start_line
        reason = str(raw_req.get("reason") or "").strip()[:300]
        key = _request_key(norm_path, start_line, end_line) if norm_path else ""
        span = end_line - start_line + 1

        def reject(code: str, *, path: str = norm_path) -> PullDecision:
            return PullDecision(
                request_key=key,
                path=path,
                start_line=start_line,
                end_line=end_line,
                reason=reason,
                accepted=False,
                status="rejected",
                error=code,
            )

        if round_exceeded:
            decisions.append(reject("PULL_ROUND_LIMIT"))
            continue
        if (
            not norm_path
            or Path(raw_path).is_absolute()
            or re.match(r"^[A-Za-z]:", raw_path)
            or any(part == ".." for part in raw_slash.split("/"))
        ):
            decisions.append(reject("PULL_PATH_BLOCKED", path=norm_path or raw_path))
            continue
        if span > max_span_lines:
            decisions.append(reject("PULL_SPAN_EXCEEDED"))
            continue
        if key in existing_keys or key in local_keys or (norm_path, start_line, end_line) in existing_ranges or (norm_path, start_line, end_line) in local_ranges:
            decisions.append(reject("DUPLICATE_REQUEST"))
            continue
        candidate = (root / norm_path).resolve()
        try:
            rel_resolved = candidate.relative_to(root).as_posix()
        except Exception:
            decisions.append(reject("PULL_PATH_BLOCKED"))
            continue
        if is_sensitive_path(rel_resolved):
            decisions.append(reject("PULL_PATH_SENSITIVE"))
            continue
        if callable(permission_checker):
            try:
                allowed = bool(permission_checker(rel_resolved, candidate))
            except Exception:
                allowed = False
            if not allowed:
                decisions.append(reject("PULL_PERMISSION_DENIED", path=rel_resolved))
                continue
        if accepted_count >= MAX_PULL_REQUESTS_PER_ROUND:
            decisions.append(reject("TOO_MANY_PULL_REQUESTS", path=rel_resolved))
            continue
        if used_lines + span > int(max_round_lines):
            decisions.append(reject("PULL_ROUND_LINE_BUDGET_EXCEEDED", path=rel_resolved))
            continue
        if not candidate.is_file():
            decisions.append(reject("PULL_FILE_NOT_FOUND", path=rel_resolved))
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except Exception:
            decisions.append(reject("PULL_UNREADABLE", path=rel_resolved))
            continue
        all_lines = text.splitlines()
        if start_line > len(all_lines):
            decisions.append(reject("PULL_LINE_RANGE_INVALID", path=rel_resolved))
            continue
        actual_end = min(end_line, len(all_lines))
        snippet_lines = all_lines[start_line - 1 : actual_end]
        try:
            snippet = redact_secrets("\n".join(snippet_lines))
        except Exception:
            snippet = "\n".join(snippet_lines)
        decisions.append(
            PullDecision(
                request_key=key,
                path=rel_resolved,
                start_line=start_line,
                end_line=end_line,
                reason=reason,
                accepted=True,
                status="allowed",
                error="",
                content=snippet,
                lines_returned=len(snippet_lines),
            )
        )
        accepted_count += 1
        used_lines += len(snippet_lines)
        local_keys.add(key)
        local_ranges.add((rel_resolved, start_line, end_line))
        existing_ranges.add((norm_path, start_line, end_line))
    return decisions
