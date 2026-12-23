"""R21 State Ledger helpers: optimistic patch merge, budget compaction, phase seal."""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

from daemon.loop_context_slim import estimate_tokens_mixed


class LedgerError(ValueError):
    """Structured ledger validation error."""

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": self.code,
            "message": self.message,
            "details": dict(self.details),
        }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _ledger_tokens(ledger: Mapping[str, Any]) -> int:
    return estimate_tokens_mixed(_canonical_json(dict(ledger)))


def _normalize_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return [copy.deepcopy(item) for item in value]
    if isinstance(value, tuple):
        return [copy.deepcopy(item) for item in value]
    return [copy.deepcopy(value)]


def _shorten_text(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[: max(0, limit - 1)].rstrip() + "…"
    if isinstance(value, Mapping):
        return {str(k): _shorten_text(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_shorten_text(item, limit) for item in value]
    return value


def apply_ledger_patch(
    ledger: Mapping[str, Any] | None,
    patch: Mapping[str, Any] | None,
    *,
    user_confirmed: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Apply a compact-review ledger patch with optimistic lock and red-line guard."""

    base = copy.deepcopy(dict(ledger or {}))
    body = copy.deepcopy(dict(patch or {}))
    if not isinstance(body, Mapping):
        raise LedgerError("INVALID_LEDGER_PATCH", "ledger patch must be an object")
    current_version = int(base.get("ledger_version") or 0)
    if "expected_ledger_version" not in body or body.get("expected_ledger_version") is None:
        raise LedgerError(
            "LEDGER_VERSION_REQUIRED",
            "ledger_patch must provide expected_ledger_version",
            current_version=current_version,
        )
    try:
        expected_version = int(body.get("expected_ledger_version"))
    except Exception as exc:
        raise LedgerError(
            "LEDGER_VERSION_INVALID",
            "expected_ledger_version must be an integer",
            current_version=current_version,
        ) from exc
    if expected_version != current_version:
        raise LedgerError(
            "LEDGER_VERSION_CONFLICT",
            "ledger_version conflict: optimistic lock failed",
            expected_version=expected_version,
            current_version=current_version,
        )

    applied: list[str] = []
    if "locked_decisions" in body:
        current_locked = _normalize_list(base.get("locked_decisions"))
        next_locked = _normalize_list(body.get("locked_decisions"))
        changed = _canonical_json(current_locked) != _canonical_json(next_locked)
        if changed and not user_confirmed:
            raise LedgerError(
                "LOCKED_DECISIONS_REQUIRE_CONFIRM",
                "modifying or deleting locked_decisions requires user_confirmed=true",
                current_version=current_version,
            )
        if changed:
            base["locked_decisions"] = next_locked
            applied.append("locked_decisions")

    reserved = {"expected_ledger_version", "locked_decisions", "ledger_version"}
    for key, value in body.items():
        if key in reserved:
            continue
        if key.startswith("_"):
            continue
        if key == "phase_summaries" and isinstance(value, Mapping) and isinstance(base.get("phase_summaries"), Mapping):
            merged = dict(base.get("phase_summaries") or {})
            merged.update(copy.deepcopy(dict(value)))
            base["phase_summaries"] = merged
            applied.append(key)
            continue
        base[key] = copy.deepcopy(value)
        applied.append(key)

    base["ledger_version"] = current_version + 1
    return base, applied


def compact_ledger_to_budget(ledger: Mapping[str, Any] | None, max_tokens: int = 800) -> dict[str, Any]:
    """Trim non-locked sections to budget; never silently drop locked decisions."""

    out = copy.deepcopy(dict(ledger or {}))
    locked = _normalize_list(out.get("locked_decisions"))
    out["locked_decisions"] = copy.deepcopy(locked)
    budget = max(1, int(max_tokens or 800))
    if _ledger_tokens(out) <= budget:
        return out

    # 1) Trim oldest milestones first.
    milestones = out.get("milestones")
    if isinstance(milestones, list) and milestones:
        while milestones and _ledger_tokens(out) > budget:
            if len(milestones) > 1:
                milestones = milestones[1:]
                out["milestones"] = milestones
            else:
                out["milestones"] = [_shorten_text(milestones[0], 160)]
                break
        while milestones and _ledger_tokens(out) > budget:
            if len(milestones) > 1:
                milestones = milestones[1:]
                out["milestones"] = milestones
            else:
                out["milestones"] = []
                break
        if len(milestones) > 1 and _ledger_tokens(out) <= budget:
            # We may have over-trimmed by removing the oldest until fit; keep the
            # remaining tail only, which is deterministic and preserves newest.
            out["milestones"] = milestones

    # 2) Trim secondary contracts next (keep primary/locked contracts).
    contracts = out.get("contracts")
    if isinstance(contracts, list) and contracts and _ledger_tokens(out) > budget:
        primary: list[Any] = []
        secondary: list[Any] = []
        for item in contracts:
            is_primary = False
            if isinstance(item, Mapping):
                is_primary = bool(item.get("primary") or item.get("locked") or item.get("essential"))
            (primary if is_primary else secondary).append(item)
        # Remove secondary entries from the oldest end first.
        while secondary and _ledger_tokens(out) > budget:
            secondary = secondary[1:]
            out["contracts"] = primary + secondary
        # If still over, shorten long descriptions while sparing signatures.
        if _ledger_tokens(out) > budget:
            shortened: list[Any] = []
            for item in list(out.get("contracts") or []):
                if isinstance(item, Mapping):
                    next_item = dict(item)
                    for field_name in ("description", "notes", "rationale", "detail"):
                        if field_name in next_item:
                            next_item[field_name] = _shorten_text(next_item[field_name], 120)
                    shortened.append(next_item)
                elif isinstance(item, str):
                    shortened.append(_shorten_text(item, 180))
                else:
                    shortened.append(item)
            out["contracts"] = shortened
        # Last resort for contracts: drop trailing contracts only if budget still
        # exceeded, and never touch locked_decisions.
        while isinstance(out.get("contracts"), list) and out["contracts"] and _ledger_tokens(out) > budget:
            out["contracts"] = list(out["contracts"])[:-1]

    # 3) Trim acceptance sentences next.
    acceptance = out.get("acceptance_criteria")
    if isinstance(acceptance, list) and acceptance and _ledger_tokens(out) > budget:
        trimmed: list[Any] = []
        for item in acceptance:
            if isinstance(item, str):
                first_sentence = item.replace("\n", " ").split("。", 1)[0]
                if "." in first_sentence:
                    first_sentence = first_sentence.split(".", 1)[0]
                trimmed.append(_shorten_text(first_sentence.strip(), 120))
            elif isinstance(item, Mapping):
                next_item = dict(item)
                for field_name in ("text", "criterion", "description", "detail"):
                    if field_name in next_item:
                        next_item[field_name] = _shorten_text(str(next_item[field_name]), 120)
                trimmed.append(next_item)
            else:
                trimmed.append(_shorten_text(item, 120))
        out["acceptance_criteria"] = trimmed
        while isinstance(out.get("acceptance_criteria"), list) and out["acceptance_criteria"] and _ledger_tokens(out) > budget:
            out["acceptance_criteria"] = list(out["acceptance_criteria"])[:-1]

    # 4) Shorten remaining free-text fields but never modify locked decisions.
    if _ledger_tokens(out) > budget:
        for key in ("goal", "current_goal", "current_step", "open_issues", "notes", "phase_summaries"):
            if key in out and _ledger_tokens(out) > budget:
                out[key] = _shorten_text(out[key], 180)
        if isinstance(out.get("milestones"), list):
            while out["milestones"] and _ledger_tokens(out) > budget:
                out["milestones"] = list(out["milestones"])[:-1]

    locked_only = {"locked_decisions": copy.deepcopy(locked), "ledger_version": int(out.get("ledger_version") or 0)}
    if _ledger_tokens(out) > budget:
        out["error"] = "LEDGER_BUDGET_OVERFLOW"
        out["overflow"] = True
        out["overflow_cause"] = (
            "locked_decisions" if _ledger_tokens(locked_only) > budget else "non_trimmable_content"
        )
        out["locked_decisions"] = copy.deepcopy(locked)
    else:
        out.pop("error", None)
        out.pop("overflow", None)
        out.pop("overflow_cause", None)
    return out


def seal_phase_summary(
    ledger: Mapping[str, Any] | None,
    phase_id: str,
    summary_lines: list[str],
    snapshot_hash: str,
) -> dict[str, Any]:
    """Record a deterministic 3-5 line phase summary and advance the ledger version."""

    out = copy.deepcopy(dict(ledger or {}))
    pid = str(phase_id or "").strip()
    lines: list[str] = []
    for raw in summary_lines or []:
        text = str(raw or "").strip()
        if not text:
            continue
        lines.append(text[:300])
        if len(lines) >= 5:
            break
    summaries = out.get("phase_summaries")
    if not isinstance(summaries, dict):
        summaries = {}
    summaries[pid] = {
        "summary": lines,
        "snapshot_hash": str(snapshot_hash or ""),
    }
    out["phase_summaries"] = summaries
    out["last_phase_id"] = pid
    out["last_snapshot_hash"] = str(snapshot_hash or "")
    out["ledger_version"] = int(out.get("ledger_version") or 0) + 1
    return out
