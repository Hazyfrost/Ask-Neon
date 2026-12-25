"""R31: major decision points declared in Gemini roadmaps.

Pure validation / canonical hashing helpers shared by the orchestrator, store,
plan graph bridge and tests. No database or IO in this module.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping, Sequence

from daemon.redactor import redact_secrets

MAX_DECISIONS_PER_ROADMAP = 5
MAX_OPTIONS_PER_DECISION = 4
MIN_OPTIONS_PER_DECISION = 2

TRIGGER_POINTS = (
    "before_plan_approve",
    "before_phase_start",
    "before_phase_accept",
)
CATEGORIES = (
    "architecture",
    "migration_cost",
    "irreversible_risk",
    "scope_tradeoff",
    "direction",
)
DECISION_FIELDS = frozenset(
    {
        "decision_id",
        "trigger_phase_seq",
        "trigger_point",
        "title",
        "category",
        "context",
        "why_now",
        "late_change_cost",
        "options",
    }
)
OPTION_FIELDS = frozenset(
    {"option_id", "label", "summary", "pros", "cons", "impact", "recommended"}
)
DECISION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
OPTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHELL_OR_SECRET_RE = re.compile(
    r"(?is)(?:`|\$\(|;\s*(?:rm|del|curl|wget|powershell|cmd\.exe|bash|sh)\b"
    r"|\b(?:curl|wget|powershell|cmd\.exe)\s+-)"
)

ACTIVE_DECISION_STATUSES = ("pending", "waiting_user")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def decision_payload_sha256(point: Mapping[str, Any]) -> str:
    """Stable hash over decision semantics; changing options/context forces re-reminder."""
    core = {
        "decision_id": point.get("decision_id"),
        "trigger_phase_seq": point.get("trigger_phase_seq"),
        "trigger_point": point.get("trigger_point"),
        "title": point.get("title"),
        "category": point.get("category"),
        "context": point.get("context"),
        "why_now": point.get("why_now"),
        "late_change_cost": point.get("late_change_cost"),
        "options": point.get("options") or [],
    }
    return hashlib.sha256(canonical_json(core).encode("utf-8")).hexdigest()


def recommended_option(point: Mapping[str, Any]) -> dict[str, Any] | None:
    options = point.get("options")
    if not isinstance(options, Sequence):
        return None
    for option in options:
        if isinstance(option, Mapping) and option.get("recommended") is True:
            return dict(option)
    return None


def option_by_id(point: Mapping[str, Any], option_id: str) -> dict[str, Any] | None:
    options = point.get("options")
    if not isinstance(options, Sequence):
        return None
    for option in options:
        if isinstance(option, Mapping) and str(option.get("option_id") or "") == str(option_id):
            return dict(option)
    return None


def _clean_text(
    value: Any,
    *,
    field: str,
    max_len: int,
    errors: list[dict[str, Any]],
    required: bool = False,
) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        errors.append({"code": "INVALID_DECISION_POINT", "message": f"{field} must be a string"})
        return ""
    text = value.strip()
    if not text:
        if required:
            errors.append({"code": "INVALID_DECISION_POINT", "message": f"{field} must not be empty"})
        return ""
    if "\x00" in text:
        errors.append({"code": "INVALID_DECISION_POINT", "message": f"{field} contains a NUL byte"})
        return ""
    if len(text) > max_len:
        errors.append(
            {
                "code": "INVALID_DECISION_POINT",
                "message": f"{field} exceeds {max_len} characters",
            }
        )
        text = text[:max_len]
    if _SHELL_OR_SECRET_RE.search(text) or redact_secrets(text) != text:
        errors.append(
            {
                "code": "DECISION_SHELL_OR_SECRET_FORBIDDEN",
                "message": f"{field} must not contain shell syntax or secret material",
            }
        )
    return redact_secrets(text)


def _clean_str_list(
    value: Any,
    *,
    field: str,
    max_items: int,
    max_len: int,
    errors: list[dict[str, Any]],
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append({"code": "INVALID_DECISION_POINT", "message": f"{field} must be an array"})
        return []
    out: list[str] = []
    for idx, item in enumerate(value[:max_items]):
        out.append(
            _clean_text(
                item,
                field=f"{field}[{idx}]",
                max_len=max_len,
                errors=errors,
                required=True,
            )
        )
    return out


def validate_decision_points(
    raw_points: Any,
    *,
    phase_count: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate and normalize roadmap decision_points[].

    Returns ``(normalized_points, errors)``. Empty/None input is valid.
    """
    errors: list[dict[str, Any]] = []
    if raw_points is None:
        return [], errors
    if not isinstance(raw_points, list):
        return [], [{"code": "INVALID_DECISION_POINTS", "message": "decision_points must be an array"}]
    if len(raw_points) > MAX_DECISIONS_PER_ROADMAP:
        errors.append(
            {
                "code": "DECISION_POINTS_LIMIT",
                "message": f"decision_points exceeds {MAX_DECISIONS_PER_ROADMAP} entries",
            }
        )
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_points[:MAX_DECISIONS_PER_ROADMAP]):
        field = f"decision_points[{idx}]"
        if not isinstance(raw, Mapping):
            errors.append({"code": "INVALID_DECISION_POINT", "message": f"{field} must be an object"})
            continue
        unknown = set(raw.keys()) - DECISION_FIELDS
        if unknown:
            errors.append(
                {
                    "code": "UNKNOWN_FIELD",
                    "message": f"{field}: unknown keys {sorted(unknown)}",
                }
            )
        decision_id = str(raw.get("decision_id") or "").strip()
        if not DECISION_ID_RE.match(decision_id):
            errors.append(
                {
                    "code": "INVALID_DECISION_ID",
                    "message": f"{field}.decision_id must match {DECISION_ID_RE.pattern}",
                }
            )
        if decision_id in seen_ids:
            errors.append(
                {
                    "code": "DUPLICATE_DECISION_ID",
                    "message": f"{field}.decision_id is duplicated: {decision_id}",
                }
            )
        seen_ids.add(decision_id)

        trigger_phase_seq = raw.get("trigger_phase_seq", 0)
        if isinstance(trigger_phase_seq, bool) or not isinstance(trigger_phase_seq, int) or trigger_phase_seq < 0:
            errors.append(
                {
                    "code": "INVALID_DECISION_TRIGGER",
                    "message": f"{field}.trigger_phase_seq must be an integer >= 0",
                }
            )
            trigger_phase_seq = 0
        if phase_count is not None and trigger_phase_seq > int(phase_count):
            errors.append(
                {
                    "code": "INVALID_DECISION_TRIGGER",
                    "message": f"{field}.trigger_phase_seq exceeds phase count {phase_count}",
                }
            )

        trigger_point = str(raw.get("trigger_point") or "").strip()
        if trigger_point not in TRIGGER_POINTS:
            errors.append(
                {
                    "code": "INVALID_DECISION_TRIGGER",
                    "message": f"{field}.trigger_point must be one of {list(TRIGGER_POINTS)}",
                }
            )
        if trigger_point == "before_plan_approve" and trigger_phase_seq != 0:
            errors.append(
                {
                    "code": "INVALID_DECISION_TRIGGER",
                    "message": f"{field}: before_plan_approve requires trigger_phase_seq=0",
                }
            )
        if trigger_point in ("before_phase_start", "before_phase_accept") and trigger_phase_seq < 1:
            errors.append(
                {
                    "code": "INVALID_DECISION_TRIGGER",
                    "message": f"{field}: {trigger_point} requires trigger_phase_seq >= 1",
                }
            )

        category = str(raw.get("category") or "").strip()
        if category not in CATEGORIES:
            errors.append(
                {
                    "code": "INVALID_DECISION_CATEGORY",
                    "message": f"{field}.category must be one of {list(CATEGORIES)}",
                }
            )

        title = _clean_text(raw.get("title"), field=f"{field}.title", max_len=80, errors=errors, required=True)
        context = _clean_text(
            raw.get("context"), field=f"{field}.context", max_len=400, errors=errors, required=True
        )
        why_now = _clean_text(
            raw.get("why_now"), field=f"{field}.why_now", max_len=200, errors=errors, required=True
        )
        late_change_cost = _clean_text(
            raw.get("late_change_cost"),
            field=f"{field}.late_change_cost",
            max_len=200,
            errors=errors,
            required=True,
        )

        raw_options = raw.get("options")
        options_out: list[dict[str, Any]] = []
        seen_option_ids: set[str] = set()
        recommended_count = 0
        if not isinstance(raw_options, list) or not (MIN_OPTIONS_PER_DECISION <= len(raw_options) <= MAX_OPTIONS_PER_DECISION):
            errors.append(
                {
                    "code": "INVALID_DECISION_OPTIONS",
                    "message": f"{field}.options must contain {MIN_OPTIONS_PER_DECISION}-{MAX_OPTIONS_PER_DECISION} options",
                }
            )
            raw_options = raw_options[:MAX_OPTIONS_PER_DECISION] if isinstance(raw_options, list) else []
        for oidx, raw_opt in enumerate(raw_options):
            ofield = f"{field}.options[{oidx}]"
            if not isinstance(raw_opt, Mapping):
                errors.append({"code": "INVALID_DECISION_OPTIONS", "message": f"{ofield} must be an object"})
                continue
            ounknown = set(raw_opt.keys()) - OPTION_FIELDS
            if ounknown:
                errors.append(
                    {
                        "code": "UNKNOWN_FIELD",
                        "message": f"{ofield}: unknown keys {sorted(ounknown)}",
                    }
                )
            option_id = str(raw_opt.get("option_id") or "").strip()
            if not OPTION_ID_RE.match(option_id):
                errors.append(
                    {
                        "code": "INVALID_DECISION_OPTIONS",
                        "message": f"{ofield}.option_id must match {OPTION_ID_RE.pattern}",
                    }
                )
            if option_id in seen_option_ids:
                errors.append(
                    {
                        "code": "DUPLICATE_OPTION_ID",
                        "message": f"{ofield}.option_id is duplicated: {option_id}",
                    }
                )
            seen_option_ids.add(option_id)
            recommended = raw_opt.get("recommended", False)
            if not isinstance(recommended, bool):
                errors.append(
                    {
                        "code": "INVALID_DECISION_OPTIONS",
                        "message": f"{ofield}.recommended must be a boolean",
                    }
                )
                recommended = False
            if recommended:
                recommended_count += 1
            options_out.append(
                {
                    "option_id": option_id,
                    "label": _clean_text(
                        raw_opt.get("label"), field=f"{ofield}.label", max_len=120, errors=errors, required=True
                    ),
                    "summary": _clean_text(
                        raw_opt.get("summary"), field=f"{ofield}.summary", max_len=400, errors=errors, required=True
                    ),
                    "pros": _clean_str_list(
                        raw_opt.get("pros"), field=f"{ofield}.pros", max_items=6, max_len=200, errors=errors
                    ),
                    "cons": _clean_str_list(
                        raw_opt.get("cons"), field=f"{ofield}.cons", max_items=6, max_len=200, errors=errors
                    ),
                    "impact": _clean_text(
                        raw_opt.get("impact"), field=f"{ofield}.impact", max_len=300, errors=errors, required=True
                    ),
                    "recommended": bool(recommended),
                }
            )
        if recommended_count > 1:
            errors.append(
                {
                    "code": "MULTIPLE_RECOMMENDED_OPTIONS",
                    "message": f"{field}: at most one option may set recommended=true",
                }
            )

        point = {
            "decision_id": decision_id,
            "trigger_phase_seq": int(trigger_phase_seq),
            "trigger_point": trigger_point,
            "title": title,
            "category": category,
            "context": context,
            "why_now": why_now,
            "late_change_cost": late_change_cost,
            "options": options_out,
        }
        point["payload_sha256"] = decision_payload_sha256(point)
        normalized.append(point)
    return normalized, errors
