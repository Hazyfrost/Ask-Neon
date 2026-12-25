"""R29 fail-open integration bridge between loop orchestrator and plan graph.

Every public method is isolated by try/except: any graph failure only records a
local degradation warning and never blocks the main loop workflow.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from daemon.plan_graph.config import (
    build_compact_binding_context,
    get_plan_binding,
    resolve_plan_bindings,
)
from daemon.plan_graph.projector import project_view, summarize_view
from daemon.plan_graph.renderer import (
    DebouncedPlanGraphRenderer,
    NativeSwimlaneSvgRenderer,
    compute_hashes,
)
from daemon.plan_graph.store import PlanGraphStore, default_plan_graph_root

PUBLISHED_PHASE_STATE_TO_STATUS: dict[str, str] = {
    "PLANNED": "pending",
    "ORDER_PENDING_CONFIRM": "in_progress",
    "ORDER_STAGED": "in_progress",
    "SHADOW_SEEDING": "in_progress",
    "EXECUTING": "in_progress",
    "TESTS_PASSED": "in_review",
    "DIFF_GATE_PENDING": "in_review",
    "WAIT_USER_ACCEPT": "in_review",
    "PHASE_ACCEPTED": "done",
    "CANCELLED": "skipped",
    "ROLLED_BACK": "skipped",
    "ESCALATED": "blocked",
    "MERGE_CONFLICT": "blocked",
    "STALE": "blocked",
    "INTERRUPTED": "blocked",
    "MODE_B_ABORTED": "blocked",
    "FAILED_RETRYABLE": "failed",
}

_STATE_ALIASES = {
    "PENDING": "pending",
    "RUNNING": "in_progress",
    "IN_PROGRESS": "in_progress",
    "BLOCKED": "blocked",
    "REVIEW": "in_review",
    "IN_REVIEW": "in_review",
    "DONE": "done",
    "COMPLETED": "done",
    "SKIPPED": "skipped",
    "FAILED": "failed",
}


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _clip(text: Any, limit: int = 80) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    return s if len(s) <= limit else s[:limit]


def map_phase_state_to_status(phase_state: Any) -> str:
    raw = str(phase_state or "").strip().upper()
    if raw in PUBLISHED_PHASE_STATE_TO_STATUS:
        return PUBLISHED_PHASE_STATE_TO_STATUS[raw]
    return _STATE_ALIASES.get(raw, "pending")


class PlanGraphBridge:
    """Fail-open plan-graph seed/sync/render/override facade for loop orchestration."""

    def __init__(
        self,
        config: Any = None,
        orchestrator: Any = None,
        root_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.config = config if config is not None else getattr(orchestrator, "config", None)
        self.orchestrator = orchestrator
        self._explicit_root = str(root_dir) if root_dir is not None else ""
        self.last_error: str | None = None
        self.degraded_warnings: list[str] = []
        self._store_cache: dict[str, PlanGraphStore] = {}
        self._debounced = DebouncedPlanGraphRenderer(
            NativeSwimlaneSvgRenderer(),
            debounce_ms=int(self._cfg("r29_plan_graph_debounce_ms", 200) or 200),
        )

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------
    def _cfg(self, name: str, default: Any) -> Any:
        try:
            if self.config is None:
                return default
            if isinstance(self.config, Mapping):
                return self.config.get(name, default)
            return getattr(self.config, name, default)
        except Exception:
            return default

    @property
    def enabled(self) -> bool:
        return bool(self._cfg("r29_plan_graph_enabled", False))

    def root_dir(self) -> str:
        if self._explicit_root:
            return self._explicit_root
        configured = str(self._cfg("r29_plan_graph_root", "") or "").strip()
        if configured:
            expanded = os.path.expandvars(os.path.expanduser(configured))
            return expanded
        return str(default_plan_graph_root())

    def bindings(self) -> dict[str, dict[str, Any]]:
        raw = self._cfg("r29_plan_bindings", {}) or {}
        return resolve_plan_bindings(raw if isinstance(raw, Mapping) else None)

    def _fail(self, context: str, exc: Exception) -> None:
        self.last_error = f"{context}: {type(exc).__name__}: {exc}"
        msg = self.last_error
        self.degraded_warnings.append(msg)
        if len(self.degraded_warnings) > 50:
            self.degraded_warnings = self.degraded_warnings[-50:]

    def store_for(self, loop_run_id: str) -> PlanGraphStore:
        lid = str(loop_run_id or "").strip() or "default"
        store = self._store_cache.get(lid)
        root = self.root_dir()
        if store is None or str(store.loop_dir.parent) != str(root):
            # Validate the configured root eagerly so a broken path fails open
            # into degraded/empty context instead of silently looking empty.
            root_path = Path(root)
            if root_path.exists() and not root_path.is_dir():
                raise OSError(f"plan graph root is not a directory: {root}")
            root_path.mkdir(parents=True, exist_ok=True)
            store = PlanGraphStore(root_dir=root, loop_run_id=lid)
            self._store_cache[lid] = store
        return store

    def _decision_rows_for_version(
        self, loop_run_id: str, roadmap_row: Any = None
    ) -> list[Mapping[str, Any]]:
        try:
            store_obj = getattr(self.orchestrator, "store", None)
            fn = getattr(store_obj, "list_decision_points", None)
            if not callable(fn):
                return []
            version = None
            rid = None
            if isinstance(roadmap_row, Mapping):
                try:
                    version = int(roadmap_row.get("version") or 0) or None
                except Exception:
                    version = None
                rid = str(roadmap_row.get("roadmap_id") or "") or None
            if version:
                rows = fn(str(loop_run_id), roadmap_version=version, limit=200)
            elif rid:
                rows = fn(str(loop_run_id), roadmap_id=rid, limit=200)
            else:
                rows = fn(str(loop_run_id), limit=200)
            return [
                r
                for r in rows
                if isinstance(r, Mapping) and str(r.get("status") or "") != "superseded"
            ]
        except Exception:
            return []

    @staticmethod
    def _decision_summary(row: Mapping[str, Any]) -> dict[str, Any]:
        opts = row.get("options") if isinstance(row.get("options"), list) else []
        rec_id = ""
        chosen_id = str(row.get("chosen_option_id") or "")
        chosen_label = ""
        for opt in opts:
            if not isinstance(opt, Mapping):
                continue
            oid = str(opt.get("option_id") or "")
            if bool(opt.get("recommended")) and not rec_id:
                rec_id = oid
            if oid and oid == chosen_id:
                chosen_label = str(opt.get("label") or "")
        status = str(row.get("status") or "pending")
        return {
            "decision_id": str(row.get("decision_id") or ""),
            "title": str(row.get("title") or ""),
            "category": str(row.get("category") or ""),
            "status": status,
            "trigger_point": str(row.get("trigger_point") or ""),
            "trigger_phase_seq": int(row.get("trigger_phase_seq") or 0),
            "pending": status in ("pending", "waiting_user"),
            "decided": status in ("decided", "auto_recommended_applied"),
            "recommended_option_id": rec_id,
            "chosen_option_id": chosen_id,
            "chosen_label": chosen_label,
            "options_count": len(opts),
        }

    def _decision_overview(self, loop_run_id: str) -> dict[str, Any]:
        lid = str(loop_run_id or "").strip()
        if not lid:
            return {"items": [], "pending_count": 0, "decided_count": 0}
        store_obj = getattr(self.orchestrator, "store", None)
        roadmap_row = None
        get_rm = getattr(store_obj, "get_latest_roadmap", None)
        if callable(get_rm):
            try:
                roadmap_row = get_rm(lid)
            except Exception:
                roadmap_row = None
        rows = self._decision_rows_for_version(lid, roadmap_row)
        latest: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            did = str(row.get("decision_id") or "")
            if not did:
                continue
            prev = latest.get(did)
            if prev is None or int(row.get("roadmap_version") or 0) >= int(prev.get("roadmap_version") or 0):
                latest[did] = row
        items = [self._decision_summary(r) for r in latest.values()]
        items.sort(key=lambda d: (int(d.get("trigger_phase_seq") or 0), str(d.get("decision_id") or "")))
        return {
            "items": items,
            "pending_count": sum(1 for d in items if d.get("pending")),
            "decided_count": sum(1 for d in items if d.get("decided")),
        }

    # ------------------------------------------------------------------
    # Seed / sync from roadmap + phase rows
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_plan(roadmap_row: Any) -> dict[str, Any]:
        if isinstance(roadmap_row, Mapping):
            if isinstance(roadmap_row.get("plan"), Mapping):
                return copy.deepcopy(dict(roadmap_row["plan"]))
            raw = roadmap_row.get("plan_json")
            loaded = _loads(raw, {})
            if isinstance(loaded, Mapping):
                return copy.deepcopy(dict(loaded))
            if isinstance(roadmap_row.get("phases"), list):
                return copy.deepcopy(dict(roadmap_row))
        return {}

    @staticmethod
    def _plan_phases_by_id(plan: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
        by_id: dict[str, dict[str, Any]] = {}
        by_seq: dict[int, dict[str, Any]] = {}
        phases = plan.get("phases") if isinstance(plan, Mapping) else None
        if isinstance(phases, list):
            for item in phases:
                if not isinstance(item, Mapping):
                    continue
                if item.get("phase_id"):
                    by_id[str(item.get("phase_id"))] = dict(item)
                try:
                    by_seq[int(item.get("phase_seq") or 0)] = dict(item)
                except Exception:
                    pass
        return by_id, by_seq

    def seed_from_roadmap(
        self,
        loop_run_id: str,
        roadmap_row: Any,
        phase_rows: Sequence[Mapping[str, Any]] | None = None,
        *,
        actor: str = "roadmap_sync",
        stage: str = "roadmap_saved",
        orders_by_phase: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            if not self.enabled:
                return {"ok": False, "disabled": True, "seeded": 0, "state": None}
            lid = str(loop_run_id or "").strip()
            if not lid:
                return {"ok": False, "error": "loop_run_id required", "seeded": 0}
            plan = self._extract_plan(roadmap_row)
            roadmap_id = ""
            if isinstance(roadmap_row, Mapping):
                roadmap_id = str(roadmap_row.get("roadmap_id") or plan.get("roadmap_id") or "")
            plan_by_id, plan_by_seq = self._plan_phases_by_id(plan)
            rows: list[Mapping[str, Any]] = []
            if phase_rows is not None:
                rows = [r for r in phase_rows if isinstance(r, Mapping)]
            else:
                store_obj = getattr(self.orchestrator, "store", None)
                if store_obj is not None and callable(getattr(store_obj, "list_phases", None)):
                    rows = [
                        r
                        for r in store_obj.list_phases(lid)
                        if isinstance(r, Mapping)
                        and (not roadmap_id or str(r.get("roadmap_id") or "") == roadmap_id)
                    ]
                elif plan_by_id:
                    rows = list(plan_by_id.values())
            rows = sorted(
                rows,
                key=lambda r: (int(r.get("phase_seq") or 0), str(r.get("phase_id") or r.get("title") or "")),
            )

            # Map phase_id/seq to deterministic node_id P{seq}.1 and depends_on.
            seq_to_phase_row: dict[int, Mapping[str, Any]] = {}
            id_to_seq: dict[str, int] = {}
            for row in rows:
                try:
                    seq = int(row.get("phase_seq") or 0)
                except Exception:
                    seq = 0
                if not seq:
                    # Plan rows may use index order; derive fallback from position handled below.
                    seq = len(seq_to_phase_row) + 1
                seq_to_phase_row[seq] = row
                if row.get("phase_id"):
                    id_to_seq[str(row.get("phase_id"))] = seq

            if not rows and plan_by_seq:
                for seq, p in sorted(plan_by_seq.items()):
                    seq_to_phase_row[int(seq)] = p

            decisions_all: list[dict[str, Any]] = [
                self._decision_summary(d)
                for d in self._decision_rows_for_version(lid, roadmap_row)
            ]
            min_phase_seq = min(seq_to_phase_row.keys()) if seq_to_phase_row else 1

            def _dep_node_ids(depends_raw: Any) -> list[str]:
                deps_out: list[str] = []
                if isinstance(depends_raw, str):
                    tokens = [x.strip() for x in depends_raw.replace(";", ",").split(",") if x.strip()]
                elif isinstance(depends_raw, (list, tuple, set)):
                    tokens = list(depends_raw)
                else:
                    tokens = []
                for tok in tokens:
                    seq_val: int | None = None
                    if isinstance(tok, int) and not isinstance(tok, bool):
                        seq_val = tok
                    else:
                        s = str(tok).strip()
                        if s.isdigit():
                            seq_val = int(s)
                        elif s in id_to_seq:
                            seq_val = id_to_seq[s]
                        else:
                            # Support "P2" or "P2.1" notation.
                            upper = s.upper()
                            if upper.startswith("P"):
                                head = upper[1:].split(".")[0]
                                if head.isdigit():
                                    seq_val = int(head)
                    if seq_val is not None:
                        node_id = f"P{seq_val}.1"
                        if node_id not in deps_out:
                            deps_out.append(node_id)
                return deps_out

            seed_nodes: list[dict[str, Any]] = []
            for seq in sorted(seq_to_phase_row.keys()):
                row = seq_to_phase_row[seq]
                plan_phase = {}
                pid = str(row.get("phase_id") or "")
                if pid and pid in plan_by_id:
                    plan_phase = plan_by_id[pid]
                elif seq in plan_by_seq:
                    plan_phase = plan_by_seq[seq]
                title = str(
                    row.get("title")
                    or plan_phase.get("title")
                    or f"阶段 {seq}"
                ).strip() or f"阶段 {seq}"
                objective = str(
                    row.get("objective")
                    or plan_phase.get("objective")
                    or ""
                ).strip()
                notes = plan_phase.get("notes") or row.get("notes") or ""
                if isinstance(notes, Mapping):
                    method_src = notes.get("method") or notes.get("objective") or objective
                else:
                    method_src = notes or objective
                method = _clip(str(method_src or objective or title), 80)
                phase_state = str(row.get("state") or "PLANNED")
                status = map_phase_state_to_status(phase_state)
                depends_raw = plan_phase.get("depends_on")
                if depends_raw is None:
                    depends_raw = row.get("depends_on") or []
                allowed = plan_phase.get("allowed_files")
                if allowed is None:
                    allowed = _loads(row.get("allowed_files_json"), [])
                criteria = plan_phase.get("acceptance_criteria")
                if criteria is None:
                    criteria = _loads(row.get("acceptance_criteria_json"), [])
                meta: dict[str, Any] = {
                    "phase_id": pid or row.get("phase_id"),
                    "phase_seq": seq,
                    "roadmap_id": roadmap_id,
                    "phase_state": phase_state,
                    "objective": objective,
                    "notes": notes if isinstance(notes, str) else json.dumps(notes, ensure_ascii=False, sort_keys=True),
                    "allowed_files": list(allowed) if isinstance(allowed, (list, tuple)) else [],
                    "acceptance_criteria": list(criteria) if isinstance(criteria, (list, tuple)) else [],
                    "risk_level": str(row.get("risk_level") or plan_phase.get("risk_level") or "low"),
                    "mode_hint": str(row.get("mode_hint") or plan_phase.get("mode_hint") or "A"),
                    "verify_profile_id": plan_phase.get("verify_profile_id"),
                    "rollback_note": plan_phase.get("rollback_note") or row.get("rollback_note") or "",
                    "depends_on_raw": depends_raw,
                    "source": "roadmap_seed",
                }
                node_decisions = [
                    d
                    for d in decisions_all
                    if int(d.get("trigger_phase_seq") or 0) == seq
                    or (int(d.get("trigger_phase_seq") or 0) == 0 and seq == min_phase_seq)
                ]
                pending_d = sum(1 for d in node_decisions if d.get("pending"))
                decided_d = sum(1 for d in node_decisions if d.get("decided"))
                meta["decision_points"] = node_decisions
                meta["pending_decision_count"] = pending_d
                meta["decided_decision_count"] = decided_d
                meta["decision_status"] = (
                    "pending" if pending_d else ("decided" if decided_d else None)
                )
                if orders_by_phase and pid and pid in orders_by_phase:
                    order_info = orders_by_phase.get(pid)
                    if isinstance(order_info, Mapping):
                        meta["order_id"] = order_info.get("order_id")
                        meta["order_status"] = order_info.get("status")
                if objective:
                    meta["detail"] = objective
                if row.get("shadow_id"):
                    meta["shadow_id"] = row.get("shadow_id")
                seed_nodes.append(
                    {
                        "node_id": f"P{seq}.1",
                        "group": f"P{seq}",
                        "title": title,
                        "method": method,
                        "status": status,
                        "depends_on": _dep_node_ids(depends_raw),
                        "meta": meta,
                    }
                )
            store = self.store_for(lid)
            result = store.seed_nodes(
                seed_nodes,
                actor=actor,
                stage=stage,
                reason=f"deterministic roadmap seed ({roadmap_id or lid})",
                preserve_method=True,
            )
            result["roadmap_id"] = roadmap_id
            result["degraded"] = False
            return result
        except Exception as exc:
            self._fail("seed_from_roadmap", exc)
            return {"ok": False, "error": self.last_error, "seeded": 0, "degraded": True}

    def sync_loop(
        self,
        loop_run_id: str | None = None,
        *,
        loop_row: Any = None,
        roadmap_row: Any = None,
        phase_rows: Sequence[Mapping[str, Any]] | None = None,
        orders_by_phase: Mapping[str, Any] | None = None,
        stage: str = "sync",
        actor: str = "daemon",
    ) -> dict[str, Any]:
        try:
            if not self.enabled:
                return {"ok": False, "disabled": True, "degraded": False}
            orch = self.orchestrator
            lid = str(loop_run_id or "").strip()
            store_obj = getattr(orch, "store", None)
            if not lid and isinstance(loop_row, Mapping):
                lid = str(loop_row.get("loop_run_id") or "")
            if not lid:
                return {"ok": True, "seeded": 0}
            if roadmap_row is None and store_obj is not None:
                roadmap_row = store_obj.get_latest_roadmap(lid)
            if roadmap_row is None:
                return {"ok": True, "seeded": 0, "roadmap": None}
            if phase_rows is None and store_obj is not None:
                rid = str(roadmap_row.get("roadmap_id") or "") if isinstance(roadmap_row, Mapping) else ""
                all_rows = store_obj.list_phases(lid)
                phase_rows = [
                    r for r in all_rows if not rid or str(r.get("roadmap_id") or "") == rid
                ]
            return self.seed_from_roadmap(
                lid,
                roadmap_row,
                phase_rows,
                actor=actor,
                stage=stage,
                orders_by_phase=orders_by_phase,
            )
        except Exception as exc:
            self._fail("sync_loop", exc)
            return {"ok": False, "error": self.last_error, "seeded": 0, "degraded": True}

    def sync_from_orchestrator(self, loop_run_id: str, *, stage: str = "sync") -> dict[str, Any]:
        return self.sync_loop(loop_run_id, stage=stage)

    # ------------------------------------------------------------------
    # Patch / manual override
    # ------------------------------------------------------------------
    def apply_patch(
        self,
        loop_run_id: str,
        patch: Any,
        *,
        actor: str = "ai",
        stage: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        try:
            if not self.enabled:
                return {"ok": False, "disabled": True, "error": "PLAN_GRAPH_DISABLED", "applied": [], "rejected": []}
            store = self.store_for(loop_run_id)
            result = store.apply_patch(patch, actor=actor, stage=stage, reason=reason)
            result["disabled"] = False
            result["degraded"] = False
            return result
        except Exception as exc:
            self._fail("apply_patch", exc)
            return {
                "ok": False,
                "error": self.last_error,
                "degraded": True,
                "applied": [],
                "rejected": [],
                "warnings": [],
                "suggestions": {},
            }

    def apply_override(
        self,
        loop_run_id: str,
        override: Mapping[str, Any],
        *,
        actor: str = "local_user",
        reason: str = "",
    ) -> dict[str, Any]:
        try:
            if not isinstance(override, Mapping):
                return {"ok": False, "error": "override must be an object", "applied": [], "rejected": []}
            store = self.store_for(loop_run_id)
            patch: Any
            if "patch" in override:
                patch = override.get("patch")
            else:
                state = store.load_state()
                existing_ids = {str(n.get("node_id")) for n in state.get("nodes") or []}
                ops: list[dict[str, Any]] = []
                if isinstance(override.get("ops"), list):
                    ops = [dict(x) for x in override["ops"] if isinstance(x, Mapping)]
                else:
                    nid = str(override.get("node_id") or "").strip()
                    if not nid:
                        return {"ok": False, "error": "node_id is required for override", "applied": [], "rejected": []}
                    op_name = str(override.get("op") or "").strip().lower()
                    if not op_name:
                        op_name = "update" if nid in existing_ids else "create"
                    op: dict[str, Any] = {"op": op_name, "node_id": nid}
                    for key in ("group", "title", "method", "status", "depends_on", "meta"):
                        if key in override and override[key] is not None:
                            op[key] = override[key]
                    ops = [op]
                patch = {"ops": ops}
            res = self.apply_patch(
                loop_run_id,
                patch,
                actor=str(actor or "local_user"),
                stage="manual_override",
                reason=str(reason or override.get("reason") or "manual override")[:1000],
            )
            res["override"] = True
            return res
        except Exception as exc:
            self._fail("apply_override", exc)
            return {"ok": False, "error": self.last_error, "degraded": True, "applied": [], "rejected": []}

    # ------------------------------------------------------------------
    # Binding context + rendering
    # ------------------------------------------------------------------
    def build_binding_context(
        self,
        loop_run_id: str,
        stage: Any,
        *,
        max_tokens: int | None = None,
        stage_override: bool = False,
    ) -> str:
        """Return compact bound-stage context; empty string for non-bound stages."""

        try:
            if not self.enabled:
                return ""
            bindings = self.bindings()
            if not stage_override and get_plan_binding(stage, bindings) is None:
                return ""  # strictly zero tokens / zero IO on unbound stages
            if not str(loop_run_id or "").strip():
                return ""
            state = self.store_for(loop_run_id).load_state()
            budget = int(max_tokens or self._cfg("r29_plan_graph_inject_token_budget", 250) or 250)
            return build_compact_binding_context(
                stage,
                state,
                max_tokens=budget,
                bindings=bindings,
            )
        except Exception as exc:
            self._fail("build_binding_context", exc)
            return ""

    def render_view(
        self,
        loop_run_id: str,
        options: Mapping[str, Any] | None = None,
        theme: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            if not self.enabled:
                return {
                    "ok": False,
                    "disabled": True,
                    "error": "PLAN_GRAPH_DISABLED",
                    "loop_run_id": str(loop_run_id or ""),
                    "state": None,
                    "view": None,
                    "svg": "",
                    "struct_hash": "",
                    "style_hash": "",
                    "degraded": False,
                }
            store = self.store_for(loop_run_id)
            state = store.load_state()
            opts = dict(options or {})
            if not opts.get("group_by") and self._cfg("r29_plan_graph_group_by", "phase"):
                opts["group_by"] = self._cfg("r29_plan_graph_group_by", "phase")
            if not opts.get("max_nodes_before_summary"):
                opts["max_nodes_before_summary"] = int(
                    self._cfg("r29_plan_graph_max_nodes_before_summary", 60) or 60
                )
            view = project_view(state, opts)
            decision_overview = self._decision_overview(str(loop_run_id or ""))
            view["decision_points"] = decision_overview
            view["pending_decision_count"] = int(decision_overview.get("pending_count") or 0)
            theme_obj = theme
            hv = compute_hashes(view, theme_obj)
            svg = self._debounced.renderer.render_full(view, theme_obj)
            return {
                "ok": True,
                "disabled": False,
                "loop_run_id": str(loop_run_id or ""),
                "state": state,
                "view": view,
                "svg": svg,
                "summary": summarize_view(view),
                "struct_hash": hv["struct_hash"],
                "style_hash": hv["style_hash"],
                "render_mode": "full",
                "degraded": False,
                "last_error": self.last_error,
            }
        except Exception as exc:
            self._fail("render_view", exc)
            return {
                "ok": False,
                "error": self.last_error,
                "degraded": True,
                "svg": "",
                "state": None,
                "view": None,
                "struct_hash": "",
                "style_hash": "",
            }

    def schedule_render(self, loop_run_id: str, options: Mapping[str, Any] | None = None, callback: Any = None) -> Any:
        try:
            if not self.enabled:
                return None
            state = self.store_for(loop_run_id).load_state()
            opts = dict(options or {})
            opts.setdefault("max_nodes_before_summary", int(self._cfg("r29_plan_graph_max_nodes_before_summary", 60) or 60))
            view = project_view(state, opts)
            return self._debounced.schedule(view, None, callback)
        except Exception as exc:
            self._fail("schedule_render", exc)
            return None

    def svg_for(self, loop_run_id: str, options: Mapping[str, Any] | None = None) -> str:
        res = self.render_view(loop_run_id, options)
        return str(res.get("svg") or "")

    def shutdown(self) -> None:
        try:
            self._debounced.shutdown()
        except Exception:
            pass


# Function-style convenience wrappers.
def build_binding_context(bridge_or_config: Any, loop_run_id: str, stage: Any, **kwargs: Any) -> str:
    if isinstance(bridge_or_config, PlanGraphBridge):
        return bridge_or_config.build_binding_context(loop_run_id, stage, **kwargs)
    return PlanGraphBridge(config=bridge_or_config).build_binding_context(loop_run_id, stage, **kwargs)


def seed_from_roadmap(bridge_or_config: Any, loop_run_id: str, roadmap_row: Any, phase_rows: Any = None) -> dict[str, Any]:
    if isinstance(bridge_or_config, PlanGraphBridge):
        return bridge_or_config.seed_from_roadmap(loop_run_id, roadmap_row, phase_rows)
    return PlanGraphBridge(config=bridge_or_config).seed_from_roadmap(loop_run_id, roadmap_row, phase_rows)


__all__ = [
    "PUBLISHED_PHASE_STATE_TO_STATUS",
    "PlanGraphBridge",
    "map_phase_state_to_status",
    "build_binding_context",
    "seed_from_roadmap",
]
