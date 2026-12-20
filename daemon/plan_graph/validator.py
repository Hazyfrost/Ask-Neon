"""R29 plan graph validator: drift-safe, tolerant sanitization + cycle detection."""

from __future__ import annotations

import copy
import difflib
import re
from typing import Any, Iterable, Mapping, Sequence

from daemon.plan_graph.config import (
    CARD_MAPPING,
    NODE_STATUSES,
    normalize_status,
)

MAX_METHOD_CHARS = int(CARD_MAPPING.get("max_method_chars") or 80)
CORE_FIELDS = ("node_id", "group", "title", "method", "status", "depends_on")
_KNOWN_TOP = set(CORE_FIELDS) | {"meta", "core"}
_METHOD_WS_RE = re.compile(r"\s+")


def _text(value: Any, max_len: int = 500) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        try:
            import json

            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            value = str(value)
    return str(value).replace("\x00", "").strip()[:max_len]


def _json_safe(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return str(value)[:2000]
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return None
        return value
    if isinstance(value, str):
        return value.replace("\x00", "")[:20000]
    if isinstance(value, Mapping):
        return {
            str(k)[:120]: _json_safe(v, depth + 1)
            for k, v in list(value.items())[:200]
        }
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, depth + 1) for v in list(value)[:300]]
    return str(value)[:2000]


def _clean_depends(value: Any) -> list[str]:
    raw: Iterable[Any]
    if isinstance(value, str):
        raw = [x.strip() for x in value.replace(";", ",").split(",")]
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = _text(item, 120)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def sanitize_node(
    raw: Any,
    *,
    existing: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Sanitize a node into flat core fields + open ``meta`` (+ mirrored ``core``)."""

    warnings: list[str] = []
    data: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        core_src = raw.get("core")
        if isinstance(core_src, Mapping):
            data.update({k: core_src.get(k) for k in CORE_FIELDS if k in core_src})
        for key in CORE_FIELDS:
            if key in raw:
                data[key] = raw.get(key)
        # Preserve unknown top-level keys into open meta (open evolution channel).
        passthrough: dict[str, Any] = {}
        src_meta = raw.get("meta")
        if isinstance(src_meta, Mapping):
            passthrough.update({str(k): v for k, v in src_meta.items() if k != "core"})
        for key, val in raw.items():
            if key not in _KNOWN_TOP:
                passthrough[str(key)] = val
        data["meta"] = passthrough
    elif isinstance(raw, Mapping) is False and existing is None:
        data["node_id"] = _text(raw, 120)
        data["meta"] = {}

    base = dict(existing or {})
    existing_meta = dict(base.get("meta") or {}) if isinstance(base.get("meta"), Mapping) else {}

    node_id = _text(data.get("node_id") or base.get("node_id"), 120)
    group = _text(data.get("group") if data.get("group") is not None else base.get("group"), 120) or "general"
    title = _text(data.get("title") if data.get("title") is not None else base.get("title"), 240)
    if not title:
        title = node_id or "未命名节点"

    raw_method = data.get("method") if data.get("method") is not None else base.get("method")
    method_full = _METHOD_WS_RE.sub(" ", _text(raw_method, 20000))
    incoming_meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}
    merged_meta: dict[str, Any] = copy.deepcopy(existing_meta)
    # None values in update should not wipe existing meta fields unless explicitly null?
    for key, val in incoming_meta.items():
        if val is not None:
            merged_meta[str(key)] = _json_safe(val)
    if merged_meta.get("core"):
        merged_meta.pop("core", None)

    if len(method_full) > MAX_METHOD_CHARS:
        method = method_full[:MAX_METHOD_CHARS]
        # Full method text sinks into meta.detail (unless caller explicitly supplied another detail).
        explicit_detail = incoming_meta.get("detail")
        if not (isinstance(explicit_detail, str) and explicit_detail.strip()):
            merged_meta["detail"] = method_full
        warnings.append(f"method truncated to {MAX_METHOD_CHARS} chars; full text stored in meta.detail")
    else:
        method = method_full

    raw_status = data.get("status") if data.get("status") is not None else base.get("status")
    if raw_status in (None, ""):
        status = "pending"
    else:
        status = normalize_status(raw_status, default="")
        if status not in NODE_STATUSES:
            fallback = normalize_status(base.get("status"), default="pending")
            status = fallback
            warnings.append(f"unknown status {raw_status!r} sanitized to {fallback!r}")

    if "depends_on" in data:
        deps = _clean_depends(data.get("depends_on"))
    else:
        deps = _clean_depends(base.get("depends_on"))
    deps = [d for d in deps if d != node_id] if False else deps

    node: dict[str, Any] = {
        "node_id": node_id,
        "group": group,
        "title": title,
        "method": method,
        "status": status,
        "depends_on": deps,
        "meta": merged_meta,
    }
    # Core mirror for consumers that inspect node.core.
    node["core"] = {
        "node_id": node["node_id"],
        "group": node["group"],
        "title": node["title"],
        "method": node["method"],
        "status": node["status"],
        "depends_on": list(node["depends_on"]),
    }
    if warnings:
        node["_sanitize_warnings"] = warnings
    return node


def node_core(node: Mapping[str, Any]) -> dict[str, Any]:
    core = node.get("core") if isinstance(node.get("core"), Mapping) else {}
    return {
        "node_id": str(core.get("node_id") or node.get("node_id") or ""),
        "group": str(core.get("group") or node.get("group") or "general"),
        "title": str(core.get("title") or node.get("title") or ""),
        "method": str(core.get("method") if core.get("method") is not None else node.get("method") or ""),
        "status": normalize_status(
            core.get("status") if core.get("status") is not None else node.get("status")
        ),
        "depends_on": list(
            core.get("depends_on")
            if isinstance(core.get("depends_on"), (list, tuple))
            else (node.get("depends_on") or [])
        ),
    }


def normalize_nodes(raw_nodes: Any) -> list[dict[str, Any]]:
    """Sanitize arbitrary/malformed node collections into stable node list."""

    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    if not isinstance(raw_nodes, (list, tuple)):
        return nodes
    for idx, raw in enumerate(raw_nodes):
        try:
            node = sanitize_node(raw)
        except Exception:
            continue
        nid = node.get("node_id") or f"node_{idx + 1}"
        node["node_id"] = nid
        node["core"]["node_id"] = nid
        if nid in seen:
            suffix = 2
            while f"{nid}_{suffix}" in seen:
                suffix += 1
            nid = f"{nid}_{suffix}"
            node["node_id"] = nid
            node["core"]["node_id"] = nid
        seen.add(nid)
        nodes.append(node)
    return nodes


def build_edges(nodes: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """Return deterministic directed edges (dependency -> dependent)."""

    ids = sorted({str(node_core(n)["node_id"]) for n in nodes if node_core(n)["node_id"]})
    id_set = set(ids)
    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    by_id = {str(node_core(n)["node_id"]): node_core(n) for n in nodes}
    for nid in ids:
        deps = by_id[nid].get("depends_on") or []
        for dep in sorted(set(str(d) for d in deps if str(d))):
            if dep not in id_set:
                continue
            edge = (dep, nid)
            if edge not in seen:
                seen.add(edge)
                edges.append(edge)
    return edges


def detect_cycle_edges(nodes: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """DFS cycle detection returning back edges; never raises on malformed input."""

    try:
        edges = build_edges(nodes)
        adj: dict[str, list[str]] = {}
        for u, v in edges:
            adj.setdefault(u, []).append(v)
        for k in adj:
            adj[k] = sorted(set(adj[k]))
        nodes_ids = sorted({str(node_core(n)["node_id"]) for n in nodes if node_core(n)["node_id"]})
        color: dict[str, int] = {nid: 0 for nid in nodes_ids}
        back_edges: list[tuple[str, str]] = []
        for start in nodes_ids:
            if color.get(start, 0) != 0:
                continue
            stack: list[tuple[str, int]] = [(start, 0)]
            color[start] = 1
            while stack:
                u, idx = stack[-1]
                neighbors = adj.get(u, [])
                if idx < len(neighbors):
                    stack[-1] = (u, idx + 1)
                    v = neighbors[idx]
                    state = color.get(v, 0)
                    if state == 1:
                        if (u, v) not in back_edges:
                            back_edges.append((u, v))
                    elif state == 0:
                        color[v] = 1
                        stack.append((v, 0))
                else:
                    color[u] = 2
                    stack.pop()
        return back_edges
    except Exception:
        return []


def normalize_patch_ops(patch: Any) -> list[Any]:
    if patch is None:
        return []
    if isinstance(patch, (list, tuple)):
        return list(patch)
    if isinstance(patch, Mapping):
        if isinstance(patch.get("ops"), (list, tuple)):
            return list(patch["ops"])
        if isinstance(patch.get("patch"), (list, tuple)):
            return list(patch["patch"])
        if isinstance(patch.get("patch"), Mapping) and isinstance(patch["patch"].get("ops"), (list, tuple)):
            return list(patch["patch"]["ops"])
        if isinstance(patch.get("nodes"), (list, tuple)):
            # Bulk upsert convenience (seed/explicit initial fill); requires create for new IDs.
            return [dict(n, op=str(n.get("op") or "update")) for n in patch["nodes"] if isinstance(n, Mapping)]
        if any(k in patch for k in ("op", "node_id", "nodes")):
            return [patch]
        # Mapping of node_id -> fields as update convenience.
        if patch and all(isinstance(v, Mapping) for v in patch.values()):
            return [dict(v, node_id=k, op=str(v.get("op") or "update")) for k, v in patch.items()]
    return []


def validate_patch(
    state: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    patch: Any,
) -> dict[str, Any]:
    """Validate a delta patch against existing state. Pure; never mutates inputs."""

    if isinstance(state, Mapping):
        raw_nodes = state.get("nodes") or []
    elif isinstance(state, (list, tuple)):
        raw_nodes = state
    else:
        raw_nodes = []
    existing_list = normalize_nodes(raw_nodes)
    existing_by_id: dict[str, dict[str, Any]] = {
        str(n["node_id"]): copy.deepcopy(n) for n in existing_list
    }
    working: dict[str, dict[str, Any]] = copy.deepcopy(existing_by_id)

    ops = normalize_patch_ops(patch)
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    warnings: list[str] = []
    suggestions: dict[str, list[str]] = {}
    errors: list[dict[str, Any]] = []

    if patch is not None and not ops:
        errors.append({"code": "INVALID_PATCH", "message": "patch must contain ops[] or a node op"})
        return {
            "ok": False,
            "accepted": [],
            "rejected": [],
            "ops": [],
            "warnings": [],
            "suggestions": {},
            "errors": errors,
            "cycle_edges": [[u, v] for u, v in detect_cycle_edges(list(working.values()))],
            "nodes": list(working.values()),
        }

    for idx, raw_op in enumerate(ops):
        if not isinstance(raw_op, Mapping):
            rej = {
                "op": "unknown",
                "node_id": None,
                "code": "INVALID_OP",
                "message": f"ops[{idx}] must be an object",
            }
            rejected.append(rej)
            errors.append({"code": "INVALID_OP", "message": rej["message"], "index": idx})
            continue
        op_name = str(raw_op.get("op") or raw_op.get("action") or "").strip().lower()
        if not op_name:
            # Implicit semantics: existing node => update, new node => rejected unless explicit create.
            nid_probe = _text(raw_op.get("node_id"), 120)
            op_name = "update" if nid_probe in working else "create"
        if op_name in ("add", "upsert_new", "new"):
            op_name = "create"
        if op_name in ("modify", "set", "patch", "update_node"):
            op_name = "update"
        if op_name in ("remove", "rm", "delete_node"):
            op_name = "delete"
        if op_name not in ("create", "update", "delete"):
            rej = {
                "op": op_name,
                "node_id": _text(raw_op.get("node_id"), 120) or None,
                "code": "INVALID_OP",
                "message": f"unsupported op: {op_name!r}",
            }
            rejected.append(rej)
            errors.append({"code": "INVALID_OP", "message": rej["message"], "index": idx})
            continue

        data_src = dict(raw_op)
        data_src.pop("op", None)
        data_src.pop("action", None)
        node_id = _text(data_src.get("node_id"), 120)

        if op_name == "create":
            if not node_id:
                rej = {"op": op_name, "node_id": None, "code": "MISSING_NODE_ID", "message": "create requires node_id"}
                rejected.append(rej)
                errors.append({"code": "MISSING_NODE_ID", "message": rej["message"], "index": idx})
                continue
            if node_id in working:
                matches = difflib.get_close_matches(node_id, sorted(working.keys()), n=2, cutoff=0.4)
                rej = {
                    "op": op_name,
                    "node_id": node_id,
                    "code": "NODE_ALREADY_EXISTS",
                    "message": f"node_id already exists: {node_id}; use op=update",
                    "suggestions": matches,
                }
                rejected.append(rej)
                errors.append({"code": "NODE_ALREADY_EXISTS", "message": rej["message"], "node_id": node_id})
                continue
            node = sanitize_node(data_src)
            node_warnings = node.pop("_sanitize_warnings", [])
            warnings.extend(node_warnings)
            working[node_id] = node
            accepted.append({"op": "create", "node_id": node_id})
            continue
        if op_name == "update":
            if not node_id:
                rej = {"op": op_name, "node_id": None, "code": "MISSING_NODE_ID", "message": "update requires node_id"}
                rejected.append(rej)
                errors.append({"code": "MISSING_NODE_ID", "message": rej["message"], "index": idx})
                continue
            if node_id not in working:
                matches = difflib.get_close_matches(node_id, sorted(working.keys()), n=2, cutoff=0.4)
                suggestions[node_id] = matches
                hint = f"; did you mean {matches}?" if matches else ""
                rej = {
                    "op": op_name,
                    "node_id": node_id,
                    "code": "UNKNOWN_NODE_ID",
                    "message": f"unknown node_id {node_id!r} (use op=create for new nodes){hint}",
                    "suggestions": matches,
                }
                rejected.append(rej)
                errors.append(
                    {
                        "code": "UNKNOWN_NODE_ID",
                        "message": rej["message"],
                        "node_id": node_id,
                        "suggestions": matches,
                    }
                )
                continue
            existing = working[node_id]
            merged = sanitize_node(data_src, existing=existing)
            node_warnings = merged.pop("_sanitize_warnings", [])
            warnings.extend(node_warnings)
            working[node_id] = merged
            accepted.append({"op": "update", "node_id": node_id})
            continue
        if op_name == "delete":
            if not node_id:
                rej = {"op": op_name, "node_id": None, "code": "MISSING_NODE_ID", "message": "delete requires node_id"}
                rejected.append(rej)
                errors.append({"code": "MISSING_NODE_ID", "message": rej["message"], "index": idx})
                continue
            if node_id not in working:
                matches = difflib.get_close_matches(node_id, sorted(working.keys()), n=2, cutoff=0.4)
                suggestions[node_id] = matches
                rej = {
                    "op": op_name,
                    "node_id": node_id,
                    "code": "UNKNOWN_NODE_ID",
                    "message": f"unknown node_id {node_id!r} for delete",
                    "suggestions": matches,
                }
                rejected.append(rej)
                errors.append(
                    {
                        "code": "UNKNOWN_NODE_ID",
                        "message": rej["message"],
                        "node_id": node_id,
                        "suggestions": matches,
                    }
                )
                continue
            del working[node_id]
            accepted.append({"op": "delete", "node_id": node_id})
            continue

    # Drop dangling dependencies? Keep them but for cycle detection edges ignore missing.
    # Remove duplicate nodes by id preserving creation/update ordering.
    new_nodes = list(working.values())
    try:
        back_edges = detect_cycle_edges(new_nodes)
    except Exception:
        back_edges = []
    if back_edges:
        warnings.append(f"cycle detected: downgraded {len(back_edges)} back edge(s) to dashed red")
    # Ensure deterministic ordering by node_id.
    new_nodes = sorted(
        ({k: v for k, v in node.items() if k != "core"} | {"core": node["core"]} for node in new_nodes),
        key=lambda n: str(n.get("node_id") or ""),
    )
    ok = len(rejected) == 0
    return {
        "ok": ok,
        "accepted": accepted,
        "rejected": rejected,
        "ops": accepted,
        "warnings": warnings,
        "suggestions": suggestions,
        "errors": errors,
        "cycle_edges": [[u, v] for u, v in back_edges],
        "back_edges": [list(e) for e in back_edges],
        "nodes": new_nodes,
        "cycle_pairs": back_edges,
    }


def validate_delta(state: Any, patch: Any) -> dict[str, Any]:
    return validate_patch(state, patch)


def validate(state: Any, patch: Any) -> dict[str, Any]:
    return validate_patch(state, patch)


def find_similar_ids(node_id: str, existing_ids: Iterable[str], n: int = 2) -> list[str]:
    try:
        return difflib.get_close_matches(str(node_id or ""), sorted(str(x) for x in existing_ids), n=n, cutoff=0.4)
    except Exception:
        return []


# Attribute helper for tests expecting a module-level constant.
__all__ = [
    "CORE_FIELDS",
    "MAX_METHOD_CHARS",
    "sanitize_node",
    "normalize_nodes",
    "node_core",
    "build_edges",
    "detect_cycle_edges",
    "normalize_patch_ops",
    "validate_patch",
    "validate_delta",
    "validate",
    "find_similar_ids",
]
