"""R29 pure view projection layer: swimlanes, collapse, focus, auto-summary."""

from __future__ import annotations

import copy
import re
from collections import Counter, deque
from typing import Any, Mapping, Sequence

from daemon.plan_graph.config import (
    NODE_STATUSES,
    build_render_theme,
    normalize_status,
)
from daemon.plan_graph.validator import (
    build_edges,
    detect_cycle_edges,
    node_core,
)

ACTIVE_STATUSES = frozenset({"in_progress", "in_review"})
ATTENTION_STATUSES = frozenset({"in_progress", "in_review", "blocked", "failed"})
DONE_STATUSES = frozenset({"done", "skipped"})


def _natural_key(value: Any) -> list[Any]:
    parts = re.split(r"(\d+)", str(value or ""))
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def _empty_view(options: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "nodes": [],
        "edges": [],
        "groups": [],
        "collapsed_groups": [],
        "summaries": [],
        "active_groups": [],
        "auto_summarized": False,
        "focus": options.get("focus") or None,
        "focus_node_id": options.get("focus") or None,
        "legend": list(ACTIVE_STATUSES | ATTENTION_STATUSES | DONE_STATUSES | {"pending"}),
        "options": dict(options),
        "total_nodes": 0,
        "visible_nodes": 0,
    }


def project_view(
    state: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    options: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Produce a render-ready view without mutating the underlying state."""

    opts: dict[str, Any] = {}
    if isinstance(options, Mapping):
        opts.update(dict(options))
    opts.update(kwargs)
    if isinstance(state, Mapping):
        raw_nodes = state.get("nodes") or []
    elif isinstance(state, (list, tuple)):
        raw_nodes = state
    else:
        raw_nodes = []
    source_nodes = copy.deepcopy([n for n in raw_nodes if isinstance(n, Mapping)])
    source_nodes.sort(key=lambda n: str(node_core(n).get("node_id") or ""))

    # Normalize nodes to a stable render shape while keeping all meta fields.
    base_nodes: list[dict[str, Any]] = []
    for raw in source_nodes:
        core = node_core(raw)
        nid = core["node_id"]
        if not nid:
            continue
        node = copy.deepcopy(dict(raw))
        node.update(
            {
                "node_id": nid,
                "group": str(core.get("group") or "general"),
                "title": str(core.get("title") or nid),
                "method": str(core.get("method") or ""),
                "status": normalize_status(core.get("status")),
                "depends_on": [str(d) for d in (core.get("depends_on") or []) if str(d)],
                "meta": copy.deepcopy(dict(raw.get("meta") or {})) if isinstance(raw.get("meta"), Mapping) else {},
                "is_summary": False,
            }
        )
        node["core"] = {
            "node_id": nid,
            "group": node["group"],
            "title": node["title"],
            "method": node["method"],
            "status": node["status"],
            "depends_on": list(node["depends_on"]),
        }
        base_nodes.append(node)

    max_nodes = int(opts.get("max_nodes_before_summary") or 60)
    group_by = str(opts.get("group_by") or opts.get("groupBy") or "phase")
    collapse_done = bool(
        opts.get("collapse_completed_groups", opts.get("collapse_done", False))
        or opts.get("collapse_completed") is True
    )
    view_preset = str(opts.get("view") or opts.get("preset") or "").strip().lower()
    mode_preset = str(opts.get("mode") or "").strip().lower()
    if mode_preset == "focus" and not view_preset:
        view_preset = "focus"
    if mode_preset in ("collapse_done", "collapse_completed", "collapsed"):
        collapse_done = True
    if view_preset in ("collapse_done", "collapse_completed"):
        collapse_done = True
    focus_id = opts.get("focus_node_id") or opts.get("focus") or opts.get("focus_id")
    focus_id = str(focus_id).strip() if focus_id else ""
    hide_unrelated = bool(opts.get("hide_unrelated", view_preset == "focus"))

    total_nodes = len(base_nodes)
    node_ids = {n["node_id"] for n in base_nodes}

    # Resolve focus: view=focus without explicit ID focuses active nodes / first attention node.
    if view_preset == "focus" and not focus_id:
        for st in ("in_progress", "in_review", "blocked", "failed"):
            candidate = next((n for n in base_nodes if n["status"] == st), None)
            if candidate:
                focus_id = candidate["node_id"]
                break
        if not focus_id and base_nodes:
            focus_id = base_nodes[0]["node_id"]
    if focus_id and focus_id not in node_ids:
        focus_id = ""

    # Group membership.
    groups_order: list[str] = []
    group_nodes: dict[str, list[dict[str, Any]]] = {}
    for node in base_nodes:
        gid = str(node.get("group") or "general")
        if gid not in group_nodes:
            group_nodes[gid] = []
            groups_order.append(gid)
        group_nodes[gid].append(node)
    groups_order.sort(key=_natural_key)

    # Focus ±2 hops (undirected adjacency over dependencies).
    hops: dict[str, int] = {}
    if focus_id:
        adjacency: dict[str, set[str]] = {nid: set() for nid in node_ids}
        for u, v in build_edges(base_nodes):
            adjacency.setdefault(u, set()).add(v)
            adjacency.setdefault(v, set()).add(u)
        hops[focus_id] = 0
        queue: deque[tuple[str, int]] = deque([(focus_id, 0)])
        while queue:
            cur, depth = queue.popleft()
            if depth >= 2:
                continue
            for nxt in sorted(adjacency.get(cur, set())):
                if nxt not in hops:
                    hops[nxt] = depth + 1
                    queue.append((nxt, depth + 1))

    # Decide which groups collapse.
    active_groups_auto: list[str] = []
    auto_mode = total_nodes > max_nodes and max_nodes > 0
    if auto_mode:
        for gid in groups_order:
            members = group_nodes[gid]
            if any(m["status"] in ATTENTION_STATUSES for m in members) or (
                focus_id and any(m["node_id"] == focus_id for m in members)
            ):
                active_groups_auto.append(gid)
        if not active_groups_auto:
            # Keep the first non-completed group visible if all groups look idle; otherwise all collapse.
            for gid in groups_order:
                if not all(m["status"] in DONE_STATUSES for m in group_nodes[gid]):
                    active_groups_auto.append(gid)
                    break

    collapsed_group_ids: set[str] = set()
    for gid in groups_order:
        members = group_nodes[gid]
        if collapse_done and members and all(m["status"] in DONE_STATUSES for m in members):
            collapsed_group_ids.add(gid)
        if auto_mode and gid not in active_groups_auto:
            collapsed_group_ids.add(gid)

    # Build visible nodes/edges (remapping edges to/from summary nodes).
    visible_nodes: list[dict[str, Any]] = []
    summary_nodes: list[dict[str, Any]] = []
    summary_by_group: dict[str, dict[str, Any]] = {}
    group_to_visible: dict[str, list[str]] = {gid: [] for gid in groups_order}
    collapsed_node_to_group: dict[str, str] = {}
    original_to_visible: dict[str, str] = {}

    for gid in groups_order:
        members = group_nodes[gid]
        if gid in collapsed_group_ids and members:
            counts = Counter(m["status"] for m in members)
            if counts.get("failed"):
                sstatus = "failed"
            elif counts.get("blocked"):
                sstatus = "blocked"
            elif any(m["status"] in ACTIVE_STATUSES for m in members):
                sstatus = "in_progress"
            elif all(m["status"] in DONE_STATUSES for m in members):
                sstatus = "done"
            else:
                sstatus = "pending"
            sid = f"__summary__{gid}"
            member_ids = [m["node_id"] for m in members]
            for mid in member_ids:
                collapsed_node_to_group[mid] = gid
                original_to_visible[mid] = sid
            summary = {
                "node_id": sid,
                "group": gid,
                "title": f"{gid} · {len(members)} 个节点",
                "method": "、".join(f"{k}×{v}" for k, v in sorted(counts.items())),
                "status": sstatus,
                "depends_on": [],
                "meta": {
                    "summary": True,
                    "group": gid,
                    "node_count": len(members),
                    "status_counts": dict(counts),
                    "member_ids": member_ids,
                    "collapsed": True,
                },
                "core": {
                    "node_id": sid,
                    "group": gid,
                    "title": f"{gid} · {len(members)} 个节点",
                    "method": "、".join(f"{k}×{v}" for k, v in sorted(counts.items())),
                    "status": sstatus,
                    "depends_on": [],
                },
                "is_summary": True,
                "summary_counts": dict(counts),
                "is_active": sstatus in ACTIVE_STATUSES,
                "highlighted": sstatus in ACTIVE_STATUSES,
                "dimmed": False,
                "focused": False,
                "hop": None,
            }
            sum_decisions: list[dict[str, Any]] = []
            for _m in members:
                _mm = _m.get("meta") if isinstance(_m.get("meta"), Mapping) else {}
                for _d in (_mm.get("decision_points") or []):
                    if isinstance(_d, Mapping):
                        sum_decisions.append(copy.deepcopy(dict(_d)))
            _sum_pending = sum(1 for _d in sum_decisions if bool(_d.get("pending")))
            _sum_decided = sum(1 for _d in sum_decisions if bool(_d.get("decided")))
            summary["meta"]["decision_points"] = sum_decisions
            summary["meta"]["pending_decision_count"] = _sum_pending
            summary["meta"]["decided_decision_count"] = _sum_decided
            summary["meta"]["decision_status"] = (
                "pending" if _sum_pending else ("decided" if _sum_decided else None)
            )
            summary_nodes.append(summary)
            summary_by_group[gid] = summary
            group_to_visible[gid].append(sid)
            visible_nodes.append(summary)
        else:
            for m in members:
                v = copy.deepcopy(m)
                mid = v["node_id"]
                original_to_visible[mid] = mid
                in_hops = focus_id and mid in hops
                if focus_id:
                    dimmed = not bool(in_hops) and not bool(hide_unrelated)
                    if hide_unrelated and not in_hops:
                        continue
                    v["focused"] = mid == focus_id
                    v["highlighted"] = bool(in_hops)
                    v["dimmed"] = bool(dimmed)
                    v["hop"] = hops.get(mid)
                else:
                    v["focused"] = False
                    v["highlighted"] = v["status"] in ACTIVE_STATUSES
                    v["dimmed"] = False
                    v["hop"] = None
                v["is_active"] = v["status"] in ACTIVE_STATUSES
                visible_nodes.append(v)
                group_to_visible[gid].append(mid)

    # Candidate nodes for edge calculation include visible originals + summaries + collapsed originals.
    visible_ids = {v["node_id"] for v in visible_nodes}
    raw_edge_pairs = build_edges(base_nodes)
    cycle_pairs = set(detect_cycle_edges(base_nodes))
    remapped_edges: dict[tuple[str, str], dict[str, Any]] = {}
    for u, v in raw_edge_pairs:
        su = original_to_visible.get(u, u)
        sv = original_to_visible.get(v, v)
        if su == sv:
            # Collapsed internal edge: no visible edge (or summary self-loop; drop for readability).
            continue
        if su not in visible_ids or sv not in visible_ids:
            continue
        is_cycle = (u, v) in cycle_pairs
        key = (su, sv)
        existing = remapped_edges.get(key)
        if existing is None:
            remapped_edges[key] = {
                "id": f"e:{su}->{sv}",
                "source": su,
                "target": sv,
                "from": su,
                "to": sv,
                "is_cycle_edge": bool(is_cycle),
                "dashed": bool(is_cycle),
                "kind": "cycle" if is_cycle else "dependency",
            }
        elif is_cycle and not existing["is_cycle_edge"]:
            existing["is_cycle_edge"] = True
            existing["dashed"] = True
            existing["kind"] = "cycle"
    edges = [remapped_edges[k] for k in sorted(remapped_edges.keys())]

    # Build lane descriptors.
    lanes: list[dict[str, Any]] = []
    for gid in groups_order:
        members = group_nodes[gid]
        vis_ids = group_to_visible.get(gid) or []
        vis_nodes = [v for v in visible_nodes if v["node_id"] in set(vis_ids)]
        counts = Counter(m["status"] for m in members)
        active = any(m["status"] in ATTENTION_STATUSES for m in members)
        lanes.append(
            {
                "id": gid,
                "group": gid,
                "title": gid,
                "nodes": vis_nodes,
                "node_ids": vis_ids,
                "collapsed": gid in collapsed_group_ids,
                "active": active,
                "count": len(members),
                "visible_count": len(vis_nodes),
                "status_counts": dict(counts),
                "summary_node_id": f"__summary__{gid}" if gid in collapsed_group_ids else None,
            }
        )

    # Stable visible node ordering: lane order then node id.
    visible_nodes.sort(
        key=lambda n: (_natural_key(n.get("group")), str(n.get("node_id")))
    )
    view: dict[str, Any] = {
        "ok": True,
        "nodes": visible_nodes,
        "edges": edges,
        "groups": lanes,
        "collapsed_groups": sorted(collapsed_group_ids, key=_natural_key),
        "summaries": summary_nodes,
        "active_groups": list(active_groups_auto),
        "auto_summarized": bool(auto_mode),
        "focus": focus_id or None,
        "focus_node_id": focus_id or None,
        "focus_hops": {k: v for k, v in sorted(hops.items(), key=lambda kv: (kv[1], kv[0]))},
        "legend": list(NODE_STATUSES),
        "options": {
            "group_by": group_by,
            "collapse_completed_groups": collapse_done,
            "max_nodes_before_summary": max_nodes,
            "focus": focus_id or None,
            "focus_node_id": focus_id or None,
            "hide_unrelated": hide_unrelated,
            "view": view_preset or None,
        },
        "total_nodes": total_nodes,
        "visible_nodes": len(visible_nodes),
        "suppressed_nodes": sum(len(group_nodes[g]) for g in collapsed_group_ids),
        "theme": build_render_theme(opts.get("theme_overrides") if isinstance(opts.get("theme_overrides"), Mapping) else None)["name"],
    }
    return view


def build_focus_view(state: Any, focus_node_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return project_view(state, {"view": "focus", "focus_node_id": focus_node_id, **kwargs})


def build_collapsed_view(state: Any, **kwargs: Any) -> dict[str, Any]:
    return project_view(state, {"view": "collapse_done", **kwargs})


def summarize_view(view: Mapping[str, Any]) -> dict[str, Any]:
    """Small serializable view summary used for prompts / HTTP metadata."""

    return {
        "total_nodes": int(view.get("total_nodes") or 0),
        "visible_nodes": int(view.get("visible_nodes") or len(view.get("nodes") or [])),
        "groups": len(view.get("groups") or []),
        "collapsed_groups": list(view.get("collapsed_groups") or []),
        "auto_summarized": bool(view.get("auto_summarized")),
        "focus": view.get("focus"),
        "edges": len(view.get("edges") or []),
    }


__all__ = [
    "ACTIVE_STATUSES",
    "ATTENTION_STATUSES",
    "DONE_STATUSES",
    "project_view",
    "build_focus_view",
    "build_collapsed_view",
    "summarize_view",
]
