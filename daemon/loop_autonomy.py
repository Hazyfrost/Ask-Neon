"""R27 unattended / autonomy-grant helpers for the deep collaboration loop.

This module holds the deterministic pieces around the orchestrator:
- canonical plan/scope hash computation and authority context objects
- grant view/status helpers
- blocker decision -> persisted blocker payload helpers
- a lightweight background :class:`AutonomyManager` that wakes the orchestrator
  to advance active grants.

All grant *mutations* happen in ``LoopOrchestrator`` under its lock; the driver
only ever passes an internal :class:`AutonomyAuthority` to internal methods and
never maps a grant onto ``user_confirmed=true`` or ``auto_approved=true``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from daemon.loop_blocker_classifier import (
    BlockerDecision,
    classify_blocker,
)

logger = logging.getLogger(__name__)

AUTONOMY_AUTH_SOURCE = "autonomy_grant"
AUTONOMY_ISSUED_VIA = "daemon_autonomy_driver"
AUTONOMY_DRIVER_ACTOR = "autonomy_driver"

AUTONOMY_STATUS_ACTIVE = "active"
AUTONOMY_STATUS_PAUSED_USER = "paused_user"
AUTONOMY_STATUS_PAUSED_BLOCKER = "paused_blocker"
AUTONOMY_STATUS_COMPLETED = "completed"
AUTONOMY_STATUS_CANCELLED = "cancelled"
AUTONOMY_STATUS_REVOKED = "revoked"
AUTONOMY_STATUS_SUPERSEDED = "superseded"

AUTONOMY_TERMINAL_STATUSES = frozenset(
    {
        AUTONOMY_STATUS_COMPLETED,
        AUTONOMY_STATUS_CANCELLED,
        AUTONOMY_STATUS_REVOKED,
        AUTONOMY_STATUS_SUPERSEDED,
    }
)
AUTONOMY_PAUSED_STATUSES = frozenset(
    {AUTONOMY_STATUS_PAUSED_USER, AUTONOMY_STATUS_PAUSED_BLOCKER}
)
AUTONOMY_KEEP_CHECKPOINTS = ("high_risk_accept", "mode_b_execute")
AUTONOMY_ACTIONS = frozenset(
    {
        "approve_roadmap",
        "stage_order",
        "confirm_order",
        "request_diff_gate",
        "accept_phase",
    }
)
RISK_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

AUTONOMY_EVENTS = (
    "autonomy_enabled",
    "autonomy_step_advanced",
    "autonomy_paused_blocker",
    "autonomy_paused_user",
    "autonomy_resumed",
    "autonomy_revoked",
    "autonomy_reauth_required",
    "autonomy_completed",
)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now_utc()).isoformat().replace("+00:00", "Z")


def parse_utc(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


@dataclass(frozen=True)
class AutonomyAuthority:
    """Internal capability passed only by the daemon autonomy driver.

    External HTTP / overlay / Agent / MCP payloads can never construct this
    object, because orchestrator write entry points accept it as a keyword-only
    parameter and never forward raw payload keys into it.
    """

    grant_id: str
    loop_run_id: str
    plan_hash: str
    scope_hash: str
    action: str
    auth_source: str = AUTONOMY_AUTH_SOURCE
    issued_via: str = AUTONOMY_ISSUED_VIA
    issued_at: str = field(default_factory=iso)

    def is_valid_shape(self) -> bool:
        return bool(
            self.grant_id
            and self.loop_run_id
            and self.plan_hash
            and self.scope_hash
            and self.action in AUTONOMY_ACTIONS
            and self.auth_source == AUTONOMY_AUTH_SOURCE
            and self.issued_via == AUTONOMY_ISSUED_VIA
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "loop_run_id": self.loop_run_id,
            "plan_hash": self.plan_hash,
            "scope_hash": self.scope_hash,
            "action": self.action,
            "auth_source": self.auth_source,
            "issued_via": self.issued_via,
            "issued_at": self.issued_at,
        }


def _maybe_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if parsed is not None else default
        except Exception:
            return default
    return default if value is None else value


def extract_plan(roadmap: Any) -> dict[str, Any]:
    if not isinstance(roadmap, Mapping):
        return {}
    if "plan_json" in roadmap and not isinstance(roadmap.get("plan"), Mapping):
        plan = _maybe_json(roadmap.get("plan_json"), {})
        if isinstance(plan, Mapping):
            return dict(plan)
        return {}
    plan = roadmap.get("plan")
    if isinstance(plan, Mapping):
        return dict(plan)
    # A parsed plan dict passed directly.
    if any(k in roadmap for k in ("phases", "root_goal")):
        return dict(roadmap)
    return {}


def extract_phases(roadmap_or_plan: Any) -> list[dict[str, Any]]:
    plan = extract_plan(roadmap_or_plan)
    if not plan and isinstance(roadmap_or_plan, Mapping):
        plan = dict(roadmap_or_plan)
    raw = plan.get("phases")
    if not isinstance(raw, list):
        raw = (
            roadmap_or_plan.get("phases")
            if isinstance(roadmap_or_plan, Mapping)
            else None
        )
    if not isinstance(raw, list):
        return []
    phases: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            phases.append(dict(item))
    phases.sort(key=lambda p: int(p.get("phase_seq") or 0))
    return phases


def normalize_relpath(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def risk_rank(level: Any) -> int:
    return int(RISK_RANK.get(str(level or "low").strip().lower(), 0))


def max_risk_level(levels: Sequence[Any]) -> str:
    best = "low"
    best_rank = -1
    for level in levels:
        name = str(level or "low").strip().lower() or "low"
        rank = risk_rank(name)
        if rank > best_rank:
            best = name
            best_rank = rank
    return best


def compute_plan_hash(roadmap: Any) -> str:
    """Stable semantic hash of the roadmap plan (excludes roadmap/phase ids)."""
    plan = extract_plan(roadmap)
    if not plan and isinstance(roadmap, Mapping):
        plan = dict(roadmap)
    phases = extract_phases(roadmap)
    norm_phases: list[dict[str, Any]] = []
    for phase in phases:
        item: dict[str, Any] = {}
        for key, value in phase.items():
            if key in (
                "phase_id",
                "created_at",
                "updated_at",
                "state",
                "generation",
            ):
                continue
            item[str(key)] = value
        if "allowed_files" in item and isinstance(item["allowed_files"], list):
            item["allowed_files"] = [normalize_relpath(p) for p in item["allowed_files"]]
        if "depends_on" in item and isinstance(item["depends_on"], list):
            item["depends_on"] = list(item["depends_on"])
        norm_phases.append(item)
    payload = {
        "root_goal": str(plan.get("root_goal") or ""),
        "assumptions": plan.get("assumptions") or [],
        "global_constraints": plan.get("global_constraints") or [],
        "workspace_strategy": plan.get("workspace_strategy") or "",
        "notes": plan.get("notes") or "",
        "phases": norm_phases,
        "extra": {
            str(k): v
            for k, v in plan.items()
            if str(k)
            not in (
                "roadmap_id",
                "version",
                "root_goal",
                "assumptions",
                "global_constraints",
                "workspace_strategy",
                "notes",
                "phases",
                "baseline_ref",
            )
        },
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def build_scope_summary(loop: Any, roadmap: Any) -> dict[str, Any]:
    loop_map = dict(loop) if isinstance(loop, Mapping) else {}
    plan = extract_plan(roadmap)
    phases = extract_phases(roadmap)
    allowed: list[str] = []
    for phase in phases:
        for path in phase.get("allowed_files") or []:
            norm = normalize_relpath(path)
            if norm and norm not in allowed:
                allowed.append(norm)
    allowed.sort()
    risk_levels = {
        str(int(p.get("phase_seq") or 0)): str(p.get("risk_level") or "low")
        for p in phases
    }
    verify_profiles = sorted(
        {
            str(p.get("verify_profile_id") or "").strip()
            for p in phases
            if str(p.get("verify_profile_id") or "").strip()
        }
    )
    phase_modes = {
        str(int(p.get("phase_seq") or 0)): str(p.get("mode_hint") or "A").upper()
        for p in phases
    }
    mode_b_allowed = bool(
        any(m == "B" for m in phase_modes.values())
        and bool(loop_map.get("mode_b_enabled") or True)
    )
    workspace_path = str(loop_map.get("workspace_path") or "").strip()
    try:
        workspace_norm = workspace_path.replace("\\", "/").rstrip("/").lower()
    except Exception:
        workspace_norm = workspace_path
    scope = {
        "workspace_path": workspace_norm,
        "workspace_strategy": str(
            loop_map.get("workspace_strategy")
            or plan.get("workspace_strategy")
            or "inplace_savepoint"
        ),
        "allowed_files": allowed,
        "risk_ceiling": max_risk_level(list(risk_levels.values()) or ["low"]),
        "risk_levels": risk_levels,
        "phase_modes": phase_modes,
        "mode_b_allowed": mode_b_allowed,
        "verify_profile_ids": verify_profiles,
    }
    return scope


def compute_scope_hash(
    loop_or_workspace: Any,
    plan: Any = None,
    *,
    roadmap: Any = None,
    allowed_files: Sequence[str] | None = None,
    phases: Sequence[Mapping[str, Any]] | None = None,
    workspace_strategy: str | None = None,
) -> str:
    """Compute the scope hash from a loop row + roadmap (or workspace path + plan)."""
    if isinstance(loop_or_workspace, Mapping):
        loop = dict(loop_or_workspace)
        road = roadmap if roadmap is not None else plan
        summary = build_scope_summary(loop, road)
    else:
        loop = {
            "workspace_path": str(loop_or_workspace or ""),
            "workspace_strategy": workspace_strategy or "inplace_savepoint",
        }
        road = roadmap if roadmap is not None else plan
        summary = build_scope_summary(loop, road)
        if allowed_files is not None:
            normalized = sorted(
                {normalize_relpath(p) for p in allowed_files if str(p or "").strip()}
            )
            summary["allowed_files"] = normalized
        if phases is not None:
            phase_list = [dict(p) for p in phases if isinstance(p, Mapping)]
            if allowed_files is None:
                summary["allowed_files"] = sorted(
                    {
                        normalize_relpath(p)
                        for p in phase_list
                        for p in (p.get("allowed_files") or [])
                        if str(p or "").strip()
                    }
                )
            summary["risk_levels"] = {
                str(int(p.get("phase_seq") or 0)): str(p.get("risk_level") or "low")
                for p in phase_list
            }
            summary["risk_ceiling"] = max_risk_level(
                list(summary["risk_levels"].values()) or ["low"]
            )
            summary["phase_modes"] = {
                str(int(p.get("phase_seq") or 0)): str(p.get("mode_hint") or "A").upper()
                for p in phase_list
            }
            summary["verify_profile_ids"] = sorted(
                {
                    str(p.get("verify_profile_id") or "").strip()
                    for p in phase_list
                    if str(p.get("verify_profile_id") or "").strip()
                }
            )
    return hashlib.sha256(canonical_json(summary).encode("utf-8")).hexdigest()


def build_plan_summary(roadmap: Any, plan_hash: str = "", scope_hash: str = "") -> dict[str, Any]:
    plan = extract_plan(roadmap)
    phases = extract_phases(roadmap)
    road_map = dict(roadmap) if isinstance(roadmap, Mapping) else {}
    return {
        "roadmap_id": road_map.get("roadmap_id"),
        "version": int(road_map.get("version") or 1) if road_map else None,
        "root_goal": str(plan.get("root_goal") or "")[:600],
        "phase_count": len(phases),
        "phases": [
            {
                "phase_seq": int(p.get("phase_seq") or 0),
                "title": str(p.get("title") or "")[:200],
                "mode_hint": str(p.get("mode_hint") or "A").upper(),
                "risk_level": str(p.get("risk_level") or "low"),
                "allowed_files": [normalize_relpath(f) for f in (p.get("allowed_files") or [])],
            }
            for p in phases
        ],
        "plan_hash": plan_hash,
        "scope_hash": scope_hash,
    }


def compute_hashes(loop: Any, roadmap: Any) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    plan_hash = compute_plan_hash(roadmap)
    scope = build_scope_summary(loop, roadmap)
    scope_hash = hashlib.sha256(canonical_json(scope).encode("utf-8")).hexdigest()
    plan_summary = build_plan_summary(roadmap, plan_hash, scope_hash)
    return plan_hash, scope_hash, scope, plan_summary


def grant_view(grant: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not grant:
        return None
    keep = grant.get("keep_checkpoints")
    if not isinstance(keep, list):
        keep = list(_maybe_json(grant.get("keep_checkpoints_json"), []) or [])
    progress = grant.get("progress")
    if not isinstance(progress, dict):
        progress = _maybe_json(grant.get("progress_json"), {}) or {}
    blocker = grant.get("blocker")
    if not isinstance(blocker, dict):
        blocker = _maybe_json(grant.get("blocker_json"), {}) or {}
    scope_summary = grant.get("scope_summary")
    if not isinstance(scope_summary, dict):
        scope_summary = _maybe_json(grant.get("scope_summary_json"), {}) or {}
    plan_summary = grant.get("plan_summary")
    if not isinstance(plan_summary, dict):
        plan_summary = _maybe_json(grant.get("plan_summary_json"), {}) or {}
    status = str(grant.get("status") or "")
    return {
        "grant_id": grant.get("grant_id"),
        "loop_run_id": grant.get("loop_run_id"),
        "status": status,
        "active": status == AUTONOMY_STATUS_ACTIVE,
        "paused": status in AUTONOMY_PAUSED_STATUSES,
        "authorized_plan_hash": grant.get("authorized_plan_hash") or "",
        "authorized_scope_hash": grant.get("authorized_scope_hash") or "",
        "keep_checkpoints": [str(x) for x in keep if str(x).strip()],
        "max_phases": int(grant.get("max_phases") or 0),
        "max_retries_per_phase": int(grant.get("max_retries_per_phase") or 0),
        "expires_at": grant.get("expires_at"),
        "issued_by": grant.get("issued_by") or "",
        "issued_via": grant.get("issued_via") or "",
        "revoked_reason": grant.get("revoked_reason") or "",
        "progress": progress,
        "blocker": blocker,
        "scope_summary": scope_summary,
        "plan_summary": plan_summary,
        "superseded_by": grant.get("superseded_by") or "",
        "started_at": grant.get("started_at"),
        "completed_at": grant.get("completed_at"),
        "created_at": grant.get("created_at"),
        "updated_at": grant.get("updated_at"),
    }


def make_blocker_payload(
    decision: BlockerDecision | Mapping[str, Any] | str,
    *,
    class_override: str | None = None,
    code: str | None = None,
    reason: str = "",
    phase_id: str | None = None,
    order_id: str | None = None,
    report_id: str | None = None,
    task_id: str | None = None,
    checkpoint: str | None = None,
    checkpoint_key: str | None = None,
    requires_reauth: bool = False,
    recoverable: bool | None = None,
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize a blocker into the persisted/audited JSON shape."""
    base: dict[str, Any] = {}
    if isinstance(decision, BlockerDecision):
        base = decision.to_dict()
    elif isinstance(decision, Mapping):
        base = dict(decision)
    elif isinstance(decision, str):
        base = {"blocker_class": decision}
    blocker_class = str(
        class_override or base.get("blocker_class") or base.get("code") or ""
    ).strip().upper()
    merged_details: dict[str, Any] = {}
    for source in (base.get("details"), details, extra):
        if isinstance(source, Mapping):
            merged_details.update(dict(source))
    for key, value in (
        ("phase_id", phase_id),
        ("order_id", order_id),
        ("report_id", report_id),
        ("task_id", task_id),
        ("checkpoint", checkpoint),
        ("checkpoint_key", checkpoint_key),
        ("reason", reason),
    ):
        if value is not None and value != "":
            merged_details[key] = value
    payload: dict[str, Any] = {
        "blocker_class": blocker_class,
        "code": str(code or base.get("code") or blocker_class),
        "severity": str(base.get("severity") or "high"),
        "human_action_hint": str(base.get("human_action_hint") or ""),
        "recoverable": bool(
            base.get("recoverable", True) if recoverable is None else recoverable
        ),
        "reason": str(reason or base.get("reason") or base.get("human_action_hint") or ""),
        "matched": str(base.get("matched") or ""),
        "requires_reauth": bool(requires_reauth),
        "details": merged_details,
        "at": iso(),
        "actor": AUTONOMY_DRIVER_ACTOR,
    }
    if checkpoint:
        payload["checkpoint"] = checkpoint
    if checkpoint_key:
        payload["checkpoint_key"] = checkpoint_key
    if phase_id:
        payload["phase_id"] = phase_id
    if order_id:
        payload["order_id"] = order_id
    if task_id:
        payload["task_id"] = task_id
    return payload


def classify_to_blocker(
    event: Any,
    run_state: Any = None,
    grant: Any = None,
    **kwargs: Any,
) -> tuple[BlockerDecision, dict[str, Any]]:
    decision = classify_blocker(event, run_state, grant)
    payload = make_blocker_payload(decision, **kwargs)
    return decision, payload


class AutonomyManager:
    """Single background poller for R27 active grants (lazy, fail-open)."""

    def __init__(self, orchestrator: Any, *, poll_interval: float = 0.12) -> None:
        self.orchestrator = orchestrator
        self.poll_interval = max(0.03, float(poll_interval or 0.12))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._stop.is_set():
                return
            thread = threading.Thread(
                target=self._run,
                name="ag-autonomy-manager",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def wake(self, loop_id: str | None = None) -> None:
        self.ensure_started()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            processed = False
            try:
                processed = bool(self.orchestrator.autonomy_tick())
            except Exception:  # pragma: no cover - background guard
                logger.debug("autonomy tick failed", exc_info=True)
                processed = False
            if self._stop.is_set():
                break
            if processed:
                # Run synchronous chains immediately, but yield occasionally.
                continue
            self._wake.wait(self.poll_interval)
            self._wake.clear()

    def shutdown(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout or 2.0)))

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())
