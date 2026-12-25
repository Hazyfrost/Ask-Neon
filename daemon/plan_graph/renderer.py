"""R29 deterministic native swimlane SVG renderer + dual-hash debounced fast path."""

from __future__ import annotations

import abc
import copy
import hashlib
import json
import re
import threading
import time
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape

from daemon.plan_graph.config import (
    NODE_STATUSES,
    build_render_theme,
    normalize_status,
)
from daemon.plan_graph.projector import project_view


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _n(value: Any) -> str:
    try:
        f = float(value)
    except Exception:
        return "0"
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.2f}".rstrip("0").rstrip(".")


def _clip(text: Any, max_chars: int) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 1)] + "…"


def _attr(value: Any) -> str:
    return xml_escape(str(value or ""), {'"': "&quot;", "'": "&apos;"})


def _status_style(status: Any, theme: Mapping[str, Any]) -> dict[str, Any]:
    norm = normalize_status(status)
    statuses = theme.get("statuses") if isinstance(theme.get("statuses"), Mapping) else {}
    base = statuses.get(norm) or statuses.get("pending") or {}
    return dict(base)


def _dash_attr(border_style: str, cycle: bool = False) -> str:
    if cycle:
        return ' stroke-dasharray="6 4"'
    if border_style == "dashed":
        return ' stroke-dasharray="7 4"'
    if border_style == "dotted":
        return ' stroke-dasharray="2 4"'
    return ""


class IRenderer(abc.ABC):
    """Abstract plan-graph renderer (slow full render + fast style patch)."""

    @abc.abstractmethod
    def render_full(self, graph_view: Mapping[str, Any], theme: Mapping[str, Any] | None = None) -> str:
        raise NotImplementedError

    @abc.abstractmethod
    def patch_styles(
        self,
        existing_svg: str,
        status_diff: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        theme: Mapping[str, Any] | None = None,
    ) -> str:
        raise NotImplementedError


def compute_struct_hash(graph_view: Mapping[str, Any]) -> str:
    """Hash structural data only: node set/group/title/method/edges/collapsed lanes."""

    nodes = []
    for node in graph_view.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        nodes.append(
            {
                "node_id": str(node.get("node_id") or ""),
                "group": str(node.get("group") or ""),
                "title": str(node.get("title") or ""),
                "method": str(node.get("method") or ""),
                "depends_on": [str(d) for d in (node.get("depends_on") or [])],
                "is_summary": bool(node.get("is_summary")),
            }
        )
    nodes.sort(key=lambda n: n["node_id"])
    edges = []
    for edge in graph_view.get("edges") or []:
        if not isinstance(edge, Mapping):
            continue
        edges.append(
            {
                "source": str(edge.get("source") or edge.get("from") or ""),
                "target": str(edge.get("target") or edge.get("to") or ""),
                "is_cycle_edge": bool(edge.get("is_cycle_edge")),
            }
        )
    edges.sort(key=lambda e: (e["source"], e["target"], e["is_cycle_edge"]))
    groups = [
        {
            "id": str(g.get("id") or g.get("group") or ""),
            "collapsed": bool(g.get("collapsed")),
        }
        for g in (graph_view.get("groups") or [])
        if isinstance(g, Mapping)
    ]
    payload = {
        "nodes": nodes,
        "edges": edges,
        "groups": groups,
        "auto_summarized": bool(graph_view.get("auto_summarized")),
    }
    return _sha256_text(_canonical(payload))


def compute_style_hash(graph_view: Mapping[str, Any], theme: Mapping[str, Any] | None = None) -> str:
    """Hash visual-only data: statuses, focus/highlight/dim flags, theme palette."""

    theme_obj = build_render_theme(theme if isinstance(theme, Mapping) else None)
    nodes = []
    for node in graph_view.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        nodes.append(
            {
                "node_id": str(node.get("node_id") or ""),
                "status": normalize_status(node.get("status")),
                "focused": bool(node.get("focused")),
                "highlighted": bool(node.get("highlighted")),
                "dimmed": bool(node.get("dimmed")),
                "is_summary": bool(node.get("is_summary")),
                "decision_badge": [
                    int((node.get("meta") or {}).get("pending_decision_count") or 0)
                    if isinstance(node.get("meta"), Mapping)
                    else 0,
                    int((node.get("meta") or {}).get("decided_decision_count") or 0)
                    if isinstance(node.get("meta"), Mapping)
                    else 0,
                ],
            }
        )
    nodes.sort(key=lambda n: n["node_id"])
    payload = {
        "nodes": nodes,
        "statuses": theme_obj.get("statuses"),
        "canvas": theme_obj.get("canvas"),
        "layout_theme": {
            k: theme_obj.get("layout", {}).get(k)
            for k in ("font_size_title", "font_size_method", "node_radius")
        },
    }
    return _sha256_text(_canonical(payload))


def compute_hashes(
    graph_view: Mapping[str, Any], theme: Mapping[str, Any] | None = None
) -> dict[str, str]:
    return {
        "struct_hash": compute_struct_hash(graph_view),
        "style_hash": compute_style_hash(graph_view, theme),
    }


def _compute_columns(nodes: Sequence[Mapping[str, Any]], edges: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    ids = sorted(str(n.get("node_id") or "") for n in nodes if n.get("node_id"))
    id_set = set(ids)
    adj: dict[str, list[str]] = {nid: [] for nid in ids}
    indeg: dict[str, int] = {nid: 0 for nid in ids}
    for edge in edges:
        if not isinstance(edge, Mapping):
            continue
        if edge.get("is_cycle_edge"):
            continue
        src = str(edge.get("source") or edge.get("from") or "")
        dst = str(edge.get("target") or edge.get("to") or "")
        if src not in id_set or dst not in id_set or src == dst:
            continue
        if dst not in adj[src]:
            adj[src].append(dst)
            indeg[dst] += 1
    for nid in ids:
        adj[nid].sort()
    level: dict[str, int] = {nid: 0 for nid in ids}
    ready = sorted(nid for nid in ids if indeg[nid] == 0)
    processed: set[str] = set()
    while ready:
        cur = ready.pop(0)
        processed.add(cur)
        for nxt in adj[cur]:
            level[nxt] = max(level[nxt], level[cur] + 1)
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort()
    # Remaining nodes are part of an unresolved cycle: append deterministically after DAG columns.
    remaining = [nid for nid in ids if nid not in processed]
    if remaining:
        max_level = max(level.values()) if level else 0
        for idx, nid in enumerate(remaining):
            level[nid] = max_level + 1 + (idx // max(1, len(remaining)))
    return level


class NativeSwimlaneSvgRenderer(IRenderer):
    """Zero-dependency swimlane SVG renderer using Kahn topological columns."""

    def __init__(self, theme_overrides: Mapping[str, Any] | None = None) -> None:
        self.theme_overrides = dict(theme_overrides or {})

    def _theme(self, theme: Mapping[str, Any] | None) -> dict[str, Any]:
        if isinstance(theme, Mapping):
            base = dict(self.theme_overrides)
            base.update(dict(theme))
            return build_render_theme(base)
        return build_render_theme(self.theme_overrides or None)

    def render_full(self, graph_view: Mapping[str, Any], theme: Mapping[str, Any] | None = None) -> str:
        theme_obj = self._theme(theme)
        layout = theme_obj["layout"]
        canvas = theme_obj["canvas"]
        statuses = theme_obj["statuses"]

        nodes = [copy.deepcopy(dict(n)) for n in (graph_view.get("nodes") or []) if isinstance(n, Mapping)]
        edges = [copy.deepcopy(dict(e)) for e in (graph_view.get("edges") or []) if isinstance(e, Mapping)]
        for node in nodes:
            node["node_id"] = str(node.get("node_id") or "")
            node["status"] = normalize_status(node.get("status"))
            node["group"] = str(node.get("group") or "general")
        nodes = [n for n in nodes if n["node_id"]]
        nodes.sort(key=lambda n: (str(n.get("group") or ""), n["node_id"]))

        lanes: list[str] = []
        for g in graph_view.get("groups") or []:
            if isinstance(g, Mapping):
                gid = str(g.get("id") or g.get("group") or "")
                if gid and gid not in lanes:
                    lanes.append(gid)
        for node in nodes:
            if node["group"] not in lanes:
                lanes.append(node["group"])
        if not lanes:
            lanes = ["general"]
        lane_set = set(lanes)

        columns = _compute_columns(nodes, edges)
        node_by_id = {n["node_id"]: n for n in nodes}

        node_w = int(layout["node_width"])
        node_h = int(layout["node_height"])
        col_gap = int(layout["column_gap"])
        lane_header_w = int(layout["lane_header_width"])
        pad_x = int(layout["padding_x"])
        pad_y = int(layout["padding_y"])
        legend_h = int(layout["legend_height"])
        title_h = int(layout["title_height"])
        base_lane_h = int(layout["lane_height"])
        row_gap = 22
        max_cols = max(columns.values(), default=0) + 1 if columns else 1
        max_cols = max(1, max_cols)

        # Per-lane row layout (multiple sibling nodes in same column stack vertically).
        lane_meta: list[dict[str, Any]] = []
        y_cursor = pad_y + title_h + legend_h + 8
        lane_node_pos: dict[str, tuple[int, int]] = {}
        for gid in lanes:
            members = [n for n in nodes if n["group"] == gid]
            per_col: dict[int, int] = {}
            for n in members:
                c = columns.get(n["node_id"], 0)
                per_col[c] = per_col.get(c, 0) + 1
            row_count = max(per_col.values(), default=1)
            lane_h = max(
                base_lane_h,
                34 + row_count * (node_h + row_gap) + 18,
            )
            col_cursor: dict[int, int] = {}
            for n in sorted(members, key=lambda x: x["node_id"]):
                c = columns.get(n["node_id"], 0)
                row = col_cursor.get(c, 0)
                col_cursor[c] = row + 1
                x = pad_x + lane_header_w + 18 + c * (node_w + col_gap)
                y = y_cursor + 34 + row * (node_h + row_gap)
                lane_node_pos[n["node_id"]] = (int(x), int(y))
            lane_meta.append({"gid": gid, "y": y_cursor, "h": lane_h, "count": len(members), "per_col": per_col})
            y_cursor += lane_h + 14

        content_w = (
            pad_x + lane_header_w + 18 + max_cols * node_w + max(0, max_cols - 1) * col_gap + pad_x
        )
        # Ensure enough room for legend swatches; minimum width 760.
        legend_count = max(1, len(NODE_STATUSES))
        legend_w = 64 + legend_count * 106
        width = int(max(content_w, legend_w + pad_x * 2, 760))
        height = int(y_cursor + 16)

        out: list[str] = []
        out.append(
            f'<svg xmlns="http://www.w3.org/2000/svg" class="pg-svg" viewBox="0 0 {width} {height}" '
            f'width="{width}" height="{height}" role="img" aria-label="Plan Graph" '
            f'data-plan-graph="true" data-struct-hash="{_attr(graph_view.get("struct_hash") or "")}" '
            f'data-theme="{_attr(theme_obj.get("name") or "default")}">'
        )
        font_family = _attr(layout.get("font_family") or "sans-serif")
        out.append(
            "<style>"
            f".pg-svg{{font-family:{font_family};}}"
            ".pg-node{cursor:pointer;}"
            ".pg-node.is-dimmed{opacity:var(--pg-dim,0.32);}"
            ".pg-edge{fill:none;stroke-linecap:round;stroke-linejoin:round;}"
            "</style>"
        )
        out.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="{_attr(canvas.get("background"))}"/>')

        # Title & legend.
        title_x = pad_x
        title_y = pad_y + 22
        out.append(
            f'<text class="pg-title" x="{title_x}" y="{title_y}" fill="{_attr(canvas.get("title_color"))}" '
            f'font-size="18" font-weight="600">计划图 · Plan Graph</text>'
        )
        legend_x = pad_x
        legend_y = pad_y + title_h + 18
        for status in NODE_STATUSES:
            style = statuses.get(status) or {}
            out.append(
                f'<g class="pg-legend-item" data-status="{status}">'
                f'<rect x="{legend_x}" y="{legend_y - 12}" width="14" height="14" rx="3" '
                f'fill="{_attr(style.get("fill"))}" stroke="{_attr(style.get("stroke"))}" stroke-width="1.5"'
                f'{_dash_attr(str(style.get("border_style") or "solid"))}/>'
                f'<text x="{legend_x + 20}" y="{legend_y}" fill="{_attr(canvas.get("muted_color"))}" '
                f'font-size="{int(layout.get("font_size_legend") or 12)}">'
                f'{xml_escape(str(style.get("icon") or ""))} {xml_escape(str(style.get("label") or status))}</text>'
                f'</g>'
            )
            legend_x += 106

        # Swimlanes.
        out.append('<g class="pg-lanes">')
        for lm in lane_meta:
            gid = lm["gid"]
            y = lm["y"]
            h = lm["h"]
            out.append(
                f'<g class="pg-lane" data-group="{_attr(gid)}">'
                f'<rect x="{pad_x}" y="{y}" width="{width - pad_x * 2}" height="{h}" rx="12" '
                f'fill="{_attr(canvas.get("lane_background"))}" stroke="{_attr(canvas.get("lane_border"))}" stroke-width="1"/>'
                f'<rect x="{pad_x}" y="{y}" width="{lane_header_w}" height="{h}" rx="12" '
                f'fill="{_attr(canvas.get("lane_header"))}"/>'
                f'<text class="pg-lane-title" x="{pad_x + 14}" y="{y + 26}" '
                f'fill="{_attr(canvas.get("title_color"))}" font-size="{int(layout.get("font_size_lane") or 13)}" '
                f'font-weight="600">{xml_escape(str(gid))}</text>'
                f'<text class="pg-lane-count" x="{pad_x + 14}" y="{y + 46}" '
                f'fill="{_attr(canvas.get("muted_color"))}" font-size="11">{lm["count"]} 项</text>'
                f'</g>'
            )
        out.append("</g>")

        # Edges (draw before nodes so cards stay readable on top).
        out.append('<g class="pg-edges">')
        for edge in sorted(
            edges,
            key=lambda e: (
                str(e.get("source") or e.get("from") or ""),
                str(e.get("target") or e.get("to") or ""),
                1 if e.get("is_cycle_edge") else 0,
            ),
        ):
            src = str(edge.get("source") or edge.get("from") or "")
            dst = str(edge.get("target") or edge.get("to") or "")
            if src not in lane_node_pos or dst not in lane_node_pos:
                continue
            sx, sy = lane_node_pos[src]
            tx, ty = lane_node_pos[dst]
            x1 = sx + node_w
            y1 = sy + node_h // 2
            x2 = tx
            y2 = ty + node_h // 2
            is_cycle = bool(edge.get("is_cycle_edge"))
            if x2 >= x1 + 8 and not is_cycle:
                dx = max(28, (x2 - x1) // 2)
                d = f"M {x1} {y1} C {x1 + dx} {y1}, {x2 - dx} {y2}, {x2} {y2}"
            else:
                # Backwards / same-column / cycle: arc around with cubic curve.
                bulge = 34 if is_cycle else 24
                c1x = x1 + 36
                c2x = x2 - 36
                mid_y = min(y1, y2) - bulge
                d = f"M {x1} {y1} C {c1x} {mid_y}, {c2x} {mid_y}, {x2} {y2}"
            stroke = canvas.get("edge_cycle") if is_cycle else canvas.get("edge")
            dash = f' stroke-dasharray="{_attr(canvas.get("cycle_dash") or "6 4")}"' if is_cycle else ""
            cls = "pg-edge cycle-edge" if is_cycle else "pg-edge dependency-edge"
            marker_name = 'pg-arrow-cycle' if is_cycle else 'pg-arrow'
            out.append(
                f'<path class="{cls}" data-source="{_attr(src)}" data-target="{_attr(dst)}" '
                f'data-cycle="{str(is_cycle).lower()}" d="{d}" stroke="{_attr(stroke)}" '
                f'stroke-width="{2.2 if is_cycle else 1.6}"{dash} marker-end="url(#pg-arrow{marker_name})"/>'
            )
        out.append("</g>")

        # Arrow markers.
        edge_color = _attr(canvas.get("edge"))
        cycle_color = _attr(canvas.get("edge_cycle"))
        out.append("<defs>")
        for marker_id, color in (("pg-arrow", edge_color), ("pg-arrow-cycle", cycle_color)):
            out.append(
                f'<marker id="{marker_id}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                f'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{color}"/></marker>'
            )
        out.append("</defs>")

        # Nodes.
        out.append('<g class="pg-nodes">')
        for node in sorted(nodes, key=lambda n: (str(n.get("group") or ""), n["node_id"])):
            nid = node["node_id"]
            if nid not in lane_node_pos:
                continue
            x, y = lane_node_pos[nid]
            out.append(self._render_node_group(node, x, y, theme_obj))
        out.append("</g>")
        out.append("</svg>")
        return "\n".join(out)

    def _node_open_tag(self, node: Mapping[str, Any], x: int, y: int, theme: Mapping[str, Any]) -> str:
        status = normalize_status(node.get("status"))
        classes = [f"pg-node", f"status-{status}"]
        if bool(node.get("focused")):
            classes.append("is-focused")
        if bool(node.get("highlighted")):
            classes.append("is-highlighted")
        if bool(node.get("dimmed")):
            classes.append("is-dimmed")
        if bool(node.get("is_summary")):
            classes.append("is-summary")
        canvas = theme.get("canvas") or {}
        try:
            base_opacity = float((canvas.get("dim_opacity") if bool(node.get("dimmed")) else 1.0))
        except Exception:
            base_opacity = 1.0
        opacity = _n(base_opacity)
        meta_open = node.get("meta") if isinstance(node.get("meta"), Mapping) else {}
        dec_status = str(meta_open.get("decision_status") or "none")
        return (
            f'<g class="{" ".join(classes)}" data-node-id="{_attr(node.get("node_id"))}" '
            f'data-status="{status}" data-highlighted="{str(bool(node.get("highlighted"))).lower()}" '
            f'data-dimmed="{str(bool(node.get("dimmed"))).lower()}" data-focused="{str(bool(node.get("focused"))).lower()}" '
            f'data-summary="{str(bool(node.get("is_summary"))).lower()}" '
            f'data-decision-status="{_attr(dec_status)}" '
            f'transform="translate({x},{y})" opacity="{opacity}">'
        )

    def _render_node_group(self, node: Mapping[str, Any], x: int, y: int, theme: Mapping[str, Any]) -> str:
        layout = theme["layout"]
        status = normalize_status(node.get("status"))
        style = _status_style(status, theme)
        node_w = int(layout["node_width"])
        node_h = int(layout["node_height"])
        radius = int(layout.get("node_radius") or 10)
        fs_title = int(layout.get("font_size_title") or 14)
        fs_method = int(layout.get("font_size_method") or 12)
        title = _clip(node.get("title") or node.get("node_id") or "", int(layout.get("max_label_chars") or 30))
        method = _clip(node.get("method") or "", int(layout.get("max_label_chars") or 30) + 4)
        icon = str(style.get("icon") or "●")
        label = str(style.get("label") or status)
        text_color = str(style.get("text_color") or "#ffffff")
        fill = str(style.get("fill") or "#333333")
        stroke = str(style.get("stroke") or "#888888")
        border_width = float(style.get("border_width") or 1.5)
        dash = _dash_attr(str(style.get("border_style") or "solid"))
        tooltip_parts = [
            f"{node.get('node_id')} · {node.get('title')}",
            f"status: {status} ({label})",
        ]
        if node.get("method"):
            tooltip_parts.append(str(node.get("method")))
        meta = node.get("meta") if isinstance(node.get("meta"), Mapping) else {}
        detail = str(meta.get("detail") or "").strip()
        if detail and detail != str(node.get("method") or ""):
            tooltip_parts.append(detail[:200])
        dec_points = meta.get("decision_points") if isinstance(meta.get("decision_points"), list) else []
        try:
            pending_dec = int(meta.get("pending_decision_count") or 0) if dec_points else 0
            decided_dec = int(meta.get("decided_decision_count") or 0) if dec_points else 0
        except Exception:
            pending_dec = 0
            decided_dec = 0
        if dec_points:
            tooltip_parts.append(f"决策点: 待决 {pending_dec} / 已决 {decided_dec}")
        tooltip = xml_escape("\n".join(tooltip_parts))
        decision_badge_html = ""
        if dec_points and (pending_dec > 0 or decided_dec > 0):
            if pending_dec > 0:
                badge_state = "pending"
                badge_count = pending_dec
                badge_label = f"待决策 {pending_dec}"
                badge_color = "#f59e0b"
            else:
                badge_state = "decided"
                badge_count = decided_dec
                badge_label = f"已决策 {decided_dec}"
                badge_color = "#22c55e"
            badge_w = 62 if badge_count < 10 else 72
            badge_x = max(8, node_w - badge_w - 8)
            decision_badge_html = (
                f'<g class="pg-decision-badge" data-decision-badge="{badge_state}" '
                f'data-decision-count="{badge_count}">'
                f'<rect x="{badge_x}" y="{node_h - 25}" width="{badge_w}" height="16" rx="8" '
                f'fill="{badge_color}" opacity="0.92"/>'
                f'<text x="{_n(badge_x + badge_w / 2)}" y="{node_h - 13}" text-anchor="middle" '
                f'fill="#111827" font-size="10" font-weight="700">{xml_escape(badge_label)}</text>'
                f'</g>'
            )
        parts = [
            self._node_open_tag(node, x, y, theme),
            f"<title>{tooltip}</title>",
            f'<rect class="pg-node-box" x="0" y="0" width="{node_w}" height="{node_h}" rx="{radius}" '
            f'fill="{_attr(fill)}" stroke="{_attr(stroke)}" stroke-width="{_n(border_width)}"{dash}/>',
            f'<text class="pg-node-icon" x="12" y="22" fill="{_attr(text_color)}" font-size="14">{xml_escape(icon)}</text>',
            f'<text class="pg-node-title" x="32" y="22" fill="{_attr(text_color)}" font-size="{fs_title}" font-weight="600">{xml_escape(title)}</text>',
            f'<text class="pg-node-status" x="{node_w - 10}" y="22" text-anchor="end" fill="{_attr(text_color)}" font-size="11" opacity="0.9">{xml_escape(label)}</text>',
            f'<text class="pg-node-method" x="12" y="45" fill="{_attr(text_color)}" font-size="{fs_method}" opacity="0.92">{xml_escape(method)}</text>',
            f'<text class="pg-node-id" x="12" y="{node_h - 12}" fill="{_attr(text_color)}" font-size="10" opacity="0.7">{xml_escape(node.get("node_id") or "")}</text>',
            decision_badge_html,
            "</g>",
        ]
        return "".join(parts)

    def patch_styles(
        self,
        existing_svg: str,
        status_diff: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        theme: Mapping[str, Any] | None = None,
    ) -> str:
        """Fast path: patch node style attrs/classes in-place; fallback to existing on error."""

        try:
            if not isinstance(existing_svg, str) or "<svg" not in existing_svg:
                return existing_svg
            theme_obj = self._theme(theme)
            layout = theme_obj["layout"]
            node_w = int(layout["node_width"])
            node_h = int(layout["node_height"])
            radius = int(layout.get("node_radius") or 10)

            # Normalize diff to {node_id: {...updates...}}.
            diffs: dict[str, dict[str, Any]] = {}
            if isinstance(status_diff, Mapping):
                for nid, val in status_diff.items():
                    if isinstance(val, Mapping):
                        diffs[str(nid)] = dict(val)
                    elif val is not None:
                        diffs[str(nid)] = {"status": val}
            elif isinstance(status_diff, (list, tuple)):
                for item in status_diff:
                    if isinstance(item, Mapping) and item.get("node_id"):
                        diffs[str(item["node_id"])] = dict(item)
            if not diffs:
                return existing_svg

            result = existing_svg
            for nid, upd in diffs.items():
                pattern = re.compile(
                    r'<g class="pg-node[^"]*"[^>]*data-node-id="' + re.escape(_attr(nid)) + r'"[^>]*>.*?</g>',
                    re.DOTALL,
                )
                match = pattern.search(result)
                if not match:
                    # Try unescaped ID form.
                    pattern = re.compile(
                        r'<g class="pg-node[^"]*"[^>]*data-node-id="' + re.escape(nid) + r'"[^>]*>.*?</g>',
                        re.DOTALL,
                    )
                    match = pattern.search(result)
                    if not match:
                        continue
                block = match.group(0)
                open_end = block.find(">")
                open_tag = block[: open_end + 1]
                body = block[open_end + 1 :]

                def attr_val(tag: str, name: str, default: str = "") -> str:
                    m = re.search(r'\b' + re.escape(name) + r'="([^"]*)"', tag)
                    return m.group(1) if m else default

                old_status = attr_val(open_tag, "data-status", "pending")
                status = normalize_status(upd.get("status", old_status))
                highlighted = upd.get("highlighted")
                if highlighted is None:
                    highlighted = attr_val(open_tag, "data-highlighted", "false").lower() == "true"
                dimmed = upd.get("dimmed")
                if dimmed is None:
                    dimmed = attr_val(open_tag, "data-dimmed", "false").lower() == "true"
                focused = upd.get("focused")
                if focused is None:
                    focused = attr_val(open_tag, "data-focused", "false").lower() == "true"
                is_summary = attr_val(open_tag, "data-summary", "false").lower() == "true"
                transform_m = re.search(r'\btransform="([^"]*)"', open_tag)
                transform = transform_m.group(1) if transform_m else "translate(0,0)"
                proxy_node = {
                    "node_id": nid,
                    "status": status,
                    "focused": bool(focused),
                    "highlighted": bool(highlighted),
                    "dimmed": bool(dimmed),
                    "is_summary": is_summary,
                }
                # Rebuild opening tag in the exact same order as _node_open_tag.
                new_open = self._node_open_tag(proxy_node, 0, 0, theme_obj)
                new_open = re.sub(
                    r'\btransform="[^"]*"', f'transform="{_attr(transform)}"', new_open
                )
                # The coordinate values used in _node_open_tag are the same as stored transform; no rewrite needed.
                style = _status_style(status, theme_obj)
                fill = str(style.get("fill") or "#333333")
                stroke = str(style.get("stroke") or "#888888")
                text_color = str(style.get("text_color") or "#ffffff")
                icon = str(style.get("icon") or "●")
                label = str(style.get("label") or status)
                border_width = float(style.get("border_width") or 1.5)
                dash = _dash_attr(str(style.get("border_style") or "solid"))

                def patch_rect(m: re.Match[str]) -> str:
                    tag = m.group(0)

                    def set_a(t: str, name: str, val: str) -> str:
                        return re.sub(rf'\b{re.escape(name)}="[^"]*"', f'{name}="{val}"', t)

                    tag = set_a(tag, "fill", _attr(fill))
                    tag = set_a(tag, "stroke", _attr(stroke))
                    tag = set_a(tag, "stroke-width", _n(border_width))
                    tag = re.sub(r'\s+stroke-dasharray="[^"]*"', "", tag)
                    if dash:
                        tag = tag.replace("/>", f'{dash}/>')
                    return tag

                def patch_text(tag: str, cls_name: str, new_text: str | None, new_fill: str | None) -> str:
                    def _repl(m: re.Match[str]) -> str:
                        t = m.group(0)

                        def set_a(st: str, name: str, val: str) -> str:
                            return re.sub(rf'\b{re.escape(name)}="[^"]*"', f'{name}="{val}"', st)

                        if new_fill is not None:
                            t = set_a(t, "fill", _attr(new_fill))
                        if new_text is not None:
                            t = re.sub(r">[^<]*</text>$", f">{xml_escape(new_text)}</text>", t)
                        return t

                    return re.sub(rf'<text class="{re.escape(cls_name)}"[^>]*>[^<]*</text>', _repl, tag)

                body = re.sub(r'<rect class="pg-node-box"[^>]*/>', patch_rect, body)
                body = patch_text(body, "pg-node-icon", icon, text_color)
                body = patch_text(body, "pg-node-title", None, text_color)
                body = patch_text(body, "pg-node-status", label, text_color)
                body = patch_text(body, "pg-node-method", None, text_color)
                body = patch_text(body, "pg-node-id", None, text_color)
                new_block = new_open + body
                result = result[: match.start()] + new_block + result[match.end() :]
            return result
        except Exception:
            return existing_svg


class DebouncedPlanGraphRenderer:
    """Debounced (~200ms) dual-hash renderer with render_full/patch_styles fast path."""

    def __init__(
        self,
        renderer: IRenderer | None = None,
        *,
        debounce_ms: int = 200,
        on_error: Any = None,
    ) -> None:
        self.renderer = renderer or NativeSwimlaneSvgRenderer()
        self.debounce_ms = max(0, int(debounce_ms))
        self.on_error = on_error
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._pending: tuple[Mapping[str, Any], Mapping[str, Any] | None, Any] | None = None
        self._last_svg: str | None = None
        self._last_struct_hash: str | None = None
        self._last_style_hash: str | None = None
        self._last_theme: dict[str, Any] | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.last_mode: str | None = None
        self.callback_count = 0
        self.render_count = 0
        self.patch_count = 0
        self.noop_count = 0
        self._completed = threading.Event()

    def schedule(
        self,
        graph_view: Mapping[str, Any],
        theme: Mapping[str, Any] | None = None,
        callback: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._pending = (graph_view, theme, callback)
            self._completed.clear()
            if self.debounce_ms <= 0:
                return self._fire()
            timer = threading.Timer(self.debounce_ms / 1000.0, self._fire)
            timer.daemon = True
            self._timer = timer
            timer.start()
            return {"ok": True, "scheduled": True, "debounce_ms": self.debounce_ms}

    def _fire(self) -> dict[str, Any]:
        with self._lock:
            pending = self._pending
            self._pending = None
            self._timer = None
            if pending is None:
                return self.last_result or {"ok": False, "error": "nothing_pending", "mode": "noop"}
            graph_view, theme, callback = pending
            started = time.perf_counter()
            try:
                theme_obj = build_render_theme(theme if isinstance(theme, Mapping) else None)
                struct_hash = compute_struct_hash(graph_view)
                style_hash = compute_style_hash(graph_view, theme_obj)
                svg: str
                if self._last_svg is not None and struct_hash == self._last_struct_hash:
                    if style_hash == self._last_style_hash:
                        mode = "noop"
                        svg = self._last_svg
                        self.noop_count += 1
                    else:
                        # Build status/highlight diff relative to previous? We only know current view;
                        # pass all visible node style fields so patch is deterministic and exact.
                        diff = {
                            str(n.get("node_id")): {
                                "status": n.get("status"),
                                "highlighted": bool(n.get("highlighted")),
                                "dimmed": bool(n.get("dimmed")),
                                "focused": bool(n.get("focused")),
                            }
                            for n in (graph_view.get("nodes") or [])
                            if isinstance(n, Mapping) and n.get("node_id")
                        }
                        svg = self.renderer.patch_styles(self._last_svg, diff, theme_obj)
                        mode = "patch"
                        self.patch_count += 1
                else:
                    svg = self.renderer.render_full(graph_view, theme_obj)
                    mode = "full"
                    self.render_count += 1
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                result: dict[str, Any] = {
                    "ok": True,
                    "svg": svg,
                    "mode": mode,
                    "struct_hash": struct_hash,
                    "style_hash": style_hash,
                    "render_ms": elapsed_ms,
                    "debounce_ms": self.debounce_ms,
                }
                self._last_svg = svg
                self._last_struct_hash = struct_hash
                self._last_style_hash = style_hash
                self._last_theme = template_theme_copy(theme_obj)
                self.last_result = result
                self.last_mode = mode
                self.last_error = None
            except Exception as exc:  # fail-open: rendering failure never blocks main flow
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                self.last_error = f"{type(exc).__name__}: {exc}"
                result = {
                    "ok": False,
                    "error": self.last_error,
                    "svg": self._last_svg,
                    "mode": "error",
                    "render_ms": elapsed_ms,
                }
                self.last_result = result
                self.last_mode = "error"
                try:
                    if callable(self.on_error):
                        self.on_error(exc)
                except Exception:
                    pass
            try:
                if callable(callback):
                    callback(result)
                    self.callback_count += 1
            except Exception as cb_exc:
                self.last_error = self.last_error or f"callback:{type(cb_exc).__name__}: {cb_exc}"
            self._completed.set()
            return result

    def render_now(
        self,
        graph_view: Mapping[str, Any],
        theme: Mapping[str, Any] | None = None,
        callback: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            self._pending = (graph_view, theme, callback)
            return self._fire()

    def render(self, graph_view: Mapping[str, Any], theme: Mapping[str, Any] | None = None) -> str:
        res = self.render_now(graph_view, theme)
        return str(res.get("svg") or "")

    def flush(self, timeout: float = 2.0) -> dict[str, Any] | None:
        with self._lock:
            if self._pending is not None:
                if self._timer is not None:
                    try:
                        self._timer.cancel()
                    except Exception:
                        pass
                    self._timer = None
                return self._fire()
        self._completed.wait(timeout=max(0.0, timeout))
        return self.last_result

    def wait(self, timeout: float = 2.0) -> bool:
        return bool(self._completed.wait(timeout=max(0.0, timeout)))

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._timer = None
            self._pending = None

    def shutdown(self) -> None:
        self.cancel()

    @property
    def last_svg(self) -> str | None:
        return self._last_svg

    def struct_hash(self) -> str | None:
        return self._last_struct_hash

    def style_hash(self) -> str | None:
        return self._last_style_hash


def template_theme_copy(theme: Mapping[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(dict(theme))


PlanGraphRenderer = DebouncedPlanGraphRenderer


def is_view_mapping(obj: Mapping[str, Any]) -> bool:
    return "edges" in obj and ("visible_nodes" in obj or "options" in obj) and "nodes" in obj


def render_svg(
    state_or_view: Mapping[str, Any],
    options: Mapping[str, Any] | None = None,
    theme: Mapping[str, Any] | None = None,
    renderer: IRenderer | None = None,
) -> str:
    view = state_or_view if is_view_mapping(state_or_view) else project_view(state_or_view, options or {})
    r = renderer or NativeSwimlaneSvgRenderer()
    return r.render_full(view, theme)


__all__ = [
    "IRenderer",
    "NativeSwimlaneSvgRenderer",
    "DebouncedPlanGraphRenderer",
    "PlanGraphRenderer",
    "compute_struct_hash",
    "compute_style_hash",
    "compute_hashes",
    "render_svg",
]
