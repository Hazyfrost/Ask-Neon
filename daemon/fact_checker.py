"""Deterministic, read-only fact checks for Gemini advisory answers (R39 follow-up).

The checker is intentionally heuristic and application-layer only: it never
writes files, never blocks automatically, and never opens UI dialogs. Results
are advisory warnings that can be attached to overlay metadata and, when a
human or local agent confirms a conflict, turned into an existing fact_gate
item.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Mapping

UNVERIFIED_MARKER = "[待本地核实]"

# Lines containing these markers are usually quoting stale docs, negating a
# claim, or already flagged as unverified; avoid noisy conflicts in those cases.
_QUOTE_OR_NEGATION_MARKERS = (
    "旧文",
    "旧版",
    "旧描述",
    "历史",
    "过期",
    "此前",
    "原文",
    "仍写",
    "仍称",
    "误写",
    "错误",
    "并非",
    "不是",
    "矛盾",
    "反例",
    "已纠正",
    "失效",
    "曾写",
    "曾称",
    "引用",
    "否认",
    "不属实",
    UNVERIFIED_MARKER,
)

_PATCHED_FALSE_RE = re.compile(
    r"\bpatched\b\s*(?:=|==|:|：|为|是)\s*(?:false|0|否|未打补丁)",
    re.IGNORECASE,
)
_UP_TO_DATE_FALSE_RE = re.compile(
    r"\bup_to_date\b\s*(?:=|==|:|：|为|是)\s*(?:false|0|否)",
    re.IGNORECASE,
)
_OFFLINE_PATCH_RE = re.compile(
    r"(?:待|需要|仍需|仍需先|下一步|还需|必须)[^。；;\n]{0,18}(?:实机)?离线[^。；;\n]{0,12}"
    r"(?:打|应用|写入|安装|打上)[^。；;\n]{0,12}(?:app\.asar\s*)?补丁"
    r"|离线应用\s*app\.asar\s*补丁",
    re.IGNORECASE,
)
_OFFLINE_PATCH_SKIP_MARKERS = (
    "无需",
    "不需要",
    "不必",
    "不用",
    "已 patched",
    "已patched",
    "已打补丁",
    "已应用补丁",
)

_UNIT_THRESHOLD_RE = re.compile(
    r"(?:≤|<=|≥|>=|<|>|\+)\s*\+?\d+(?:\.\d+)?(?:\s*[-–~]\s*\d+(?:\.\d+)?)?\s*"
    r"(?:MB/min|MB|KB|GB|TB|msg/s|req/s|ms|s(?![A-Za-z])|%|分钟|秒|小时|天|次)"
    r"|(?:≤|<=|≥|>=|<|>|\+)\s*\+?\d+(?:\.\d+)?\s*个(?:进程|渲染器|标签|节点)?",
    re.IGNORECASE,
)
_CONTEXT_THRESHOLD_RE = re.compile(
    r"(?:进程数?|renderer|渲染器|内存|净增|增长|斜率|节点数?|标签数?|预算|门槛|阈值|门限|耗时|延迟|lag)"
    r"[^。；;\n]{0,18}?(?:≤|<=|≥|>=|<|>)\s*[+-]?\d+(?:\.\d+)?"
    r"(?:\s*(?:MB/min|MB|KB|GB|TB|msg/s|req/s|ms|s(?![A-Za-z])|%|分钟|秒|小时|天|次|个(?:进程|渲染器|标签|节点)?))?",
    re.IGNORECASE,
)
_KEYWORD_METRIC_RE = re.compile(
    r"(?:净增|增长|斜率|预算|内存)[^。；;\n]{0,14}?\d+(?:\.\d+)?\s*"
    r"(?:MB/min|MB|KB|GB|TB|msg/s|req/s|ms|s(?![A-Za-z])|%)",
    re.IGNORECASE,
)

_PATH_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:daemon|scripts|docs|tests|browser_bridge|mcp_bridge|ui|hooks|plugins|src|app|lib)/"
    r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})(?::\d+(?:-\d+)?)?"
)
_PATH_SKIP_LINE_MARKERS = (
    "新增",
    "新建",
    "创建",
    "拟定",
    "规划",
    "将生成",
    "待创建",
    "建议新增",
    UNVERIFIED_MARKER,
)


def _normalize_metric_text(text: str) -> str:
    normalized = re.sub(r"\s+", "", str(text or "")).lower()
    normalized = normalized.replace("≤", "<=").replace("≥", ">=").replace("–", "-").replace("~", "-")
    return normalized


def _line_has_quote_or_negation(line: str) -> bool:
    return any(marker in line for marker in _QUOTE_OR_NEGATION_MARKERS)


def _extract_runtime_bool(overlay: Mapping[str, Any], key: str, state: str) -> bool | None:
    value = overlay.get(key)
    if isinstance(value, bool):
        return value
    if key == "patched" and value is None and state.lower() == "patched":
        return True
    return None


def extract_runtime_facts(
    patch_status: Mapping[str, Any] | None,
    *,
    paused_writes: bool | None = None,
) -> dict[str, Any]:
    """Normalize whitelisted live runtime fields for fact checks (no paths/PINs)."""

    raw = patch_status if isinstance(patch_status, Mapping) else {}
    overlay = {
        "state": raw.get("state"),
        "patched": raw.get("patched"),
        "up_to_date": raw.get("up_to_date"),
        "ag_version": raw.get("ag_version"),
        "asar_sha256_short": raw.get("asar_sha256_short"),
        "needs_ag_restart": raw.get("needs_ag_restart"),
    }
    state = str(overlay.get("state") or "")
    if overlay.get("patched") is None and state.lower() == "patched":
        overlay["patched"] = True
    out: dict[str, Any] = {"overlay_patch": {k: v for k, v in overlay.items() if v is not None}}
    if paused_writes is not None:
        out["paused_writes"] = bool(paused_writes)
    return out


def _check_status_conflicts(
    text: str,
    runtime_facts: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(runtime_facts, Mapping):
        return []
    overlay = runtime_facts.get("overlay_patch")
    if not isinstance(overlay, Mapping):
        return []
    state = str(overlay.get("state") or "")
    patched = _extract_runtime_bool(overlay, "patched", state)
    up_to_date = overlay.get("up_to_date") if isinstance(overlay.get("up_to_date"), bool) else None
    warnings: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip() or _line_has_quote_or_negation(line):
            continue
        excerpt = line.strip()[:240]
        if patched is True and _PATCHED_FALSE_RE.search(line):
            warnings.append(
                {
                    "code": "STATUS_CONFLICT",
                    "severity": "high",
                    "rule": "patched_false",
                    "message": (
                        f"回答声称 patched=false，但实时状态为 patched（state={state or 'patched'}, "
                        f"up_to_date={str(up_to_date).lower() if up_to_date is not None else 'unknown'}）。"
                    ),
                    "excerpt": excerpt,
                }
            )
        if up_to_date is True and _UP_TO_DATE_FALSE_RE.search(line):
            warnings.append(
                {
                    "code": "STATUS_CONFLICT",
                    "severity": "high",
                    "rule": "up_to_date_false",
                    "message": "回答声称 up_to_date=false，但实时状态 up_to_date=true。",
                    "excerpt": excerpt,
                }
            )
        if patched is True and _OFFLINE_PATCH_RE.search(line) and not any(
            marker in line for marker in _OFFLINE_PATCH_SKIP_MARKERS
        ):
            warnings.append(
                {
                    "code": "STATUS_CONFLICT",
                    "severity": "high",
                    "rule": "offline_patch",
                    "message": (
                        "回答称仍需离线应用 app.asar 补丁/离线打补丁，但实时状态已 patched；"
                        "请核实是否只需用户重启 Antigravity 加载补丁。"
                    ),
                    "excerpt": excerpt,
                }
            )
    return _dedupe_warnings(warnings)


def _metric_verified(snippet: str, branch: str, evidence_norm: str) -> bool:
    if not evidence_norm:
        return False
    snippet_norm = _normalize_metric_text(snippet)
    token = re.sub(r"^(?:<=|>=|<|>|\+|≤|≥)+", "", snippet_norm)
    token = token.lstrip("+")
    if token and token in evidence_norm:
        return True
    # Context patterns without units (e.g. "进程 ≤7" / "renderer ≤2"): check the
    # keyword and numeric value are close together in the evidence corpus.
    if branch == "context":
        keyword_match = re.match(
            r"\s*([^≤<=≥>=<>\n]+?)\s*(?:≤|<=|≥|>=|<|>)\s*([+-]?\d+(?:\.\d+)?)",
            snippet,
        )
        if keyword_match:
            keyword = _normalize_metric_text(keyword_match.group(1))
            number = _normalize_metric_text(keyword_match.group(2)).lstrip("+")
            if keyword and number and re.search(
                re.escape(keyword) + r".{0,28}?" + re.escape(number) + r"(?!\d)",
                evidence_norm,
            ):
                return True
    return False


def _extract_metric_spans(line: str) -> list[tuple[int, int, str, str]]:
    candidates: list[tuple[int, int, str, str]] = []
    for pattern, branch in (
        (_UNIT_THRESHOLD_RE, "unit"),
        (_CONTEXT_THRESHOLD_RE, "context"),
        (_KEYWORD_METRIC_RE, "keyword"),
    ):
        for match in pattern.finditer(line):
            candidates.append((match.start(), match.end(), match.group(0), branch))
    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[tuple[int, int, str, str]] = []
    for start, end, snippet, branch in candidates:
        if any(start < existing_end and end > existing_start for existing_start, existing_end, _, _ in selected):
            continue
        selected.append((start, end, snippet, branch))
    return selected


def _check_unverified_metrics(
    text: str,
    evidence_corpus: str,
) -> list[dict[str, Any]]:
    evidence_norm = _normalize_metric_text(evidence_corpus)
    warnings: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip() or UNVERIFIED_MARKER in line or _line_has_quote_or_negation(line):
            continue
        for _start, _end, snippet, branch in _extract_metric_spans(line):
            if _metric_verified(snippet, branch, evidence_norm):
                continue
            warnings.append(
                {
                    "code": "UNVERIFIED_METRIC",
                    "severity": "warn",
                    "message": (
                        "量化门槛/数值未在当前工具证据或运行态中找到来源，请核实来源或标注 "
                        "[待本地核实]。"
                    ),
                    "excerpt": line.strip()[:240],
                    "metric": str(snippet).strip()[:80],
                }
            )
    return _dedupe_warnings(warnings)


def _check_missing_paths(
    text: str,
    workspace_root: str | Path | None,
) -> list[dict[str, Any]]:
    if not workspace_root:
        return []
    try:
        root_real = Path(os.path.realpath(str(workspace_root)))
        if not root_real.is_dir():
            return []
    except OSError:
        return []
    warnings: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip() or any(marker in line for marker in _PATH_SKIP_LINE_MARKERS):
            continue
        for match in _PATH_CANDIDATE_RE.finditer(line):
            rel = match.group(1).replace("\\", "/").strip()
            if not rel or ".." in Path(rel).parts or "..." in rel or any(ch in rel for ch in ("*", "<", ">", "$", "|")):
                continue
            try:
                target = root_real / rel
                if target.exists():
                    continue
            except OSError:
                continue
            warnings.append(
                {
                    "code": "MISSING_PATH",
                    "severity": "warn",
                    "message": f"回答引用了工作区内不存在的路径 `{rel}`，请核实或标注 [待本地核实]。",
                    "excerpt": line.strip()[:240],
                    "path": rel,
                }
            )
    return _dedupe_warnings(warnings)


def _dedupe_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for item in warnings:
        key = (
            str(item.get("code") or ""),
            str(item.get("metric") or item.get("path") or item.get("rule") or ""),
            str(item.get("excerpt") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= 20:
            break
    return out


def lint_advisory_response(
    text: str,
    *,
    runtime_facts: Mapping[str, Any] | None = None,
    tool_evidence_corpus: str = "",
    workspace_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return advisory fact warnings for a Gemini answer; never writes or raises."""

    try:
        answer = str(text or "")
        if not answer.strip():
            return []
        evidence_parts: list[str] = []
        if tool_evidence_corpus:
            evidence_parts.append(str(tool_evidence_corpus))
        if runtime_facts:
            try:
                evidence_parts.append(json.dumps(runtime_facts, ensure_ascii=False, sort_keys=True, default=str))
            except Exception:
                evidence_parts.append(str(runtime_facts))
        evidence_blob = "\n".join(evidence_parts)
        warnings: list[dict[str, Any]] = []
        warnings.extend(_check_status_conflicts(answer, runtime_facts))
        warnings.extend(_check_unverified_metrics(answer, evidence_blob))
        warnings.extend(_check_missing_paths(answer, workspace_root))
        return _dedupe_warnings(warnings)
    except Exception:
        return []


class ToolEvidenceBuffer:
    """Small bounded in-memory buffer of recent remote read-tool text for checks."""

    def __init__(self, *, max_chars: int = 262_144, ttl_sec: float = 3_600.0) -> None:
        self.max_chars = max(4096, int(max_chars))
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._items: list[tuple[float, str, str, str, str]] = []

    def _prune_locked(self, now: float) -> None:
        self._items = [item for item in self._items if now - item[0] < self.ttl_sec]

    def record(
        self,
        workspace_id: str,
        tool: str,
        text: str,
        *,
        advisor_session_id: str = "",
        now: float | None = None,
    ) -> None:
        wid = str(workspace_id or "").strip()
        cleaned = str(text or "")
        if not wid or not cleaned:
            return
        if len(cleaned) > 16_000:
            cleaned = cleaned[:16_000]
        ts = time.monotonic() if now is None else float(now)
        item = (
            ts,
            wid,
            str(advisor_session_id or "")[:80],
            str(tool or "")[:60],
            cleaned,
        )
        with self._lock:
            self._prune_locked(ts)
            self._items.append(item)
            total = sum(len(entry[4]) for entry in self._items)
            while total > self.max_chars and len(self._items) > 1:
                _old_ts, _old_wid, _old_sid, _old_tool, old_text = self._items.pop(0)
                total -= len(old_text)

    def recent_text(
        self,
        workspace_id: str,
        *,
        advisor_session_id: str = "",
        max_age_sec: float = 1_800.0,
        max_chars: int | None = None,
        now: float | None = None,
    ) -> str:
        wid = str(workspace_id or "").strip()
        if not wid:
            return ""
        sid = str(advisor_session_id or "").strip()
        ts = time.monotonic() if now is None else float(now)
        limit = self.max_chars if max_chars is None else max(1, int(max_chars))
        effective_max_age = min(max_age_sec, self.ttl_sec)
        with self._lock:
            parts = [
                text
                for item_ts, item_wid, item_sid, _tool, text in self._items
                if item_wid == wid
                and ts - item_ts <= effective_max_age
                and (not sid or item_sid in (sid, ""))
            ]
        joined = "\n".join(parts)
        if len(joined) > limit:
            return joined[-limit:]
        return joined

    def clear(self, workspace_id: str | None = None) -> None:
        with self._lock:
            if not workspace_id:
                self._items.clear()
                return
            wid = str(workspace_id).strip()
            self._items = [item for item in self._items if item[1] != wid]
