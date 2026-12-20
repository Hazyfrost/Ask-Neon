"""R29 plan graph configuration & schema layer (single source of truth).

Zero third-party dependencies. Everything (status enums, transitions, render
theme, tool schema, bindings, compact stage context) derives from this module.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Mapping, Sequence

NODE_STATUSES: tuple[str, ...] = (
    "pending",
    "in_progress",
    "blocked",
    "in_review",
    "done",
    "skipped",
    "failed",
)
PLAN_NODE_STATUSES = NODE_STATUSES

STATUS_ALIASES: dict[str, str] = {
    "todo": "pending",
    "planned": "pending",
    "queued": "pending",
    "waiting": "pending",
    "not_started": "pending",
    "running": "in_progress",
    "executing": "in_progress",
    "active": "in_progress",
    "wip": "in_progress",
    "doing": "in_progress",
    "stuck": "blocked",
    "waiting_user": "blocked",
    "blocked_by_human": "blocked",
    "paused": "blocked",
    "escalated": "blocked",
    "review": "in_review",
    "reviewing": "in_review",
    "diff_gate": "in_review",
    "verifying": "in_review",
    "tests_passed": "in_review",
    "waiting_accept": "in_review",
    "completed": "done",
    "complete": "done",
    "accepted": "done",
    "passed": "done",
    "success": "done",
    "skipped_by_user": "skipped",
    "cancelled": "skipped",
    "canceled": "skipped",
    "ignored": "skipped",
    "error": "failed",
    "errored": "failed",
    "failure": "failed",
}

STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("in_progress", "in_review", "skipped", "blocked", "failed", "done"),
    "in_progress": ("in_review", "blocked", "failed", "done", "pending", "skipped"),
    "in_review": ("done", "in_progress", "blocked", "failed", "pending"),
    "blocked": ("pending", "in_progress", "skipped", "done", "failed"),
    "failed": ("pending", "in_progress", "blocked", "skipped", "done"),
    "done": ("in_progress", "failed", "pending"),
    "skipped": ("pending", "in_progress"),
}

STATUS_STYLE: dict[str, dict[str, Any]] = {
    "pending": {
        "label": "待开始",
        "fill": "#3a3f46",
        "stroke": "#8b949e",
        "text_color": "#f0f3f6",
        "border_style": "solid",
        "border_width": 1.4,
        "icon": "○",
        "badge": "#6e7681",
    },
    "in_progress": {
        "label": "进行中",
        "fill": "#1f4e79",
        "stroke": "#58a6ff",
        "text_color": "#ffffff",
        "border_style": "solid",
        "border_width": 2.4,
        "icon": "▶",
        "badge": "#2f81f7",
    },
    "in_review": {
        "label": "审阅中",
        "fill": "#5a3d12",
        "stroke": "#e3b341",
        "text_color": "#fff8e6",
        "border_style": "dashed",
        "border_width": 2.0,
        "icon": "◐",
        "badge": "#d29922",
    },
    "blocked": {
        "label": "受阻",
        "fill": "#5c1f1f",
        "stroke": "#ff7b72",
        "text_color": "#fff0ef",
        "border_style": "solid",
        "border_width": 2.4,
        "icon": "⛔",
        "badge": "#f85149",
    },
    "done": {
        "label": "已完成",
        "fill": "#1b472e",
        "stroke": "#3fb950",
        "text_color": "#ecfff2",
        "border_style": "solid",
        "border_width": 1.8,
        "icon": "✔",
        "badge": "#2ea043",
    },
    "skipped": {
        "label": "已跳过",
        "fill": "#33373d",
        "stroke": "#6e7681",
        "text_color": "#c9d1d9",
        "border_style": "dotted",
        "border_width": 1.2,
        "icon": "↷",
        "badge": "#484f58",
    },
    "failed": {
        "label": "失败",
        "fill": "#651b22",
        "stroke": "#ff9b94",
        "text_color": "#fff4f3",
        "border_style": "dashed",
        "border_width": 2.4,
        "icon": "✖",
        "badge": "#da3633",
    },
}

CARD_MAPPING: dict[str, Any] = {
    "title_field": "title",
    "subtitle_field": "method",
    "status_field": "status",
    "group_field": "group",
    "icon_field": "status",
    "detail_fields": ["detail", "files", "owner", "commit", "duration_ms", "priority"],
    "core_fields": ["node_id", "group", "title", "method", "status", "depends_on"],
    "max_method_chars": 80,
    "method_overflow_field": "detail",
    "meta_passthrough": True,
}

LAYOUT_METRICS: dict[str, Any] = {
    "node_width": 220,
    "node_height": 76,
    "node_radius": 10,
    "column_gap": 84,
    "lane_gap": 56,
    "lane_header_width": 132,
    "lane_height": 132,
    "padding_x": 36,
    "padding_y": 36,
    "legend_height": 46,
    "title_height": 46,
    "font_family": "Segoe UI, Microsoft YaHei, Noto Sans SC, sans-serif",
    "font_size_title": 14,
    "font_size_method": 12,
    "font_size_lane": 13,
    "font_size_legend": 12,
    "max_label_chars": 30,
}

DEFAULT_RENDER_THEME: dict[str, Any] = {
    "name": "ag-advisor-plan-graph",
    "version": 1,
    "statuses": copy.deepcopy(STATUS_STYLE),
    "layout": copy.deepcopy(LAYOUT_METRICS),
    "canvas": {
        "background": "#171a1f",
        "lane_background": "#1d2128",
        "lane_header": "#252b34",
        "lane_border": "#373e48",
        "edge": "#7d8896",
        "edge_cycle": "#ff6b66",
        "cycle_dash": "6 4",
        "summary_fill": "#2a3038",
        "summary_stroke": "#8b949e",
        "dim_opacity": 0.32,
        "title_color": "#f0f3f6",
        "muted_color": "#9aa4b2",
    },
    "status_order": list(NODE_STATUSES),
}

DEFAULT_PLAN_BINDINGS: dict[str, dict[str, Any]] = {
    "plan_gate": {
        "stage": "plan_gate",
        "plugin": "deep_loop",
        "enabled": True,
        "inject_schema": True,
        "token_budget": 250,
        "group_by": "phase",
        "allowed_fields": [
            "node_id",
            "group",
            "title",
            "method",
            "status",
            "depends_on",
            "meta",
        ],
        "allowed_statuses": list(NODE_STATUSES),
        "update_mode": "delta",
        "allow_svg_output": False,
        "description": "Plan Gate 阶段自动注入精简计划图上下文；仅提交变化节点",
    },
    "roadmap_approved": {
        "stage": "roadmap_approved",
        "plugin": "deep_loop",
        "enabled": True,
        "inject_schema": True,
        "token_budget": 250,
        "group_by": "phase",
        "allowed_fields": [
            "node_id",
            "group",
            "title",
            "method",
            "status",
            "depends_on",
            "meta",
        ],
        "allowed_statuses": list(NODE_STATUSES),
        "update_mode": "delta",
        "allow_svg_output": False,
        "description": "路线图批准后自动注入精简计划图上下文；仅补充简短的实现方法",
    },
}

_STAGE_ALIASES = {
    "loop:plan_gate": "plan_gate",
    "loop_plan_gate": "plan_gate",
    "plan-gate": "plan_gate",
    "plan_gate": "plan_gate",
    "loop:roadmap_approved": "roadmap_approved",
    "roadmap_approved": "roadmap_approved",
    "roadmap-approved": "roadmap_approved",
    "roadmap": "roadmap_approved",
}

PLAN_GRAPH_CONFIG: dict[str, Any] = {
    "statuses": list(NODE_STATUSES),
    "status_aliases": dict(STATUS_ALIASES),
    "transitions": {k: list(v) for k, v in STATUS_TRANSITIONS.items()},
    "theme": copy.deepcopy(DEFAULT_RENDER_THEME),
    "card_mapping": copy.deepcopy(CARD_MAPPING),
    "plan_bindings": copy.deepcopy(DEFAULT_PLAN_BINDINGS),
    "schema_version": 1,
}


def normalize_status(value: Any, *, default: str = "pending") -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in NODE_STATUSES:
        return raw
    if raw in STATUS_ALIASES:
        return STATUS_ALIASES[raw]
    return default


def is_status_transition_allowed(from_status: Any, to_status: Any) -> bool:
    src = normalize_status(from_status)
    dst = normalize_status(to_status)
    if src == dst:
        return True
    return dst in STATUS_TRANSITIONS.get(src, ())


def canonical_stage(stage: Any) -> str:
    raw = str(stage or "").strip().lower()
    return _STAGE_ALIASES.get(raw, raw)


def resolve_plan_bindings(overrides: Mapping[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    bindings = copy.deepcopy(DEFAULT_PLAN_BINDINGS)
    if isinstance(overrides, Mapping):
        # Support either direct {stage: {...}} or {"plan_bindings": {...}}.
        raw = overrides.get("plan_bindings") if "plan_bindings" in overrides else overrides
        if isinstance(raw, Mapping):
            for key, cfg in raw.items():
                stage = canonical_stage(key)
                if not stage:
                    continue
                if isinstance(cfg, Mapping):
                    base = dict(bindings.get(stage) or {})
                    base.setdefault("stage", stage)
                    base.setdefault("plugin", "deep_loop")
                    base.setdefault("enabled", True)
                    base.update(dict(cfg))
                    bindings[stage] = base
    return bindings


def get_plan_binding(
    stage: Any,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    key = canonical_stage(stage)
    bindings = resolve_plan_bindings(overrides)
    cfg = bindings.get(key)
    if not cfg:
        return None
    if not bool(cfg.get("enabled", True)):
        return None
    out = dict(cfg)
    out["stage"] = key
    return out


def is_bound_stage(stage: Any, overrides: Mapping[str, Any] | None = None) -> bool:
    return get_plan_binding(stage, overrides) is not None


def list_bound_stages(overrides: Mapping[str, Any] | None = None) -> list[str]:
    bindings = resolve_plan_bindings(overrides)
    return sorted(k for k, v in bindings.items() if bool(v.get("enabled", True)))


def build_render_theme(theme_overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Derive the render theme from the single configuration source."""

    theme = copy.deepcopy(DEFAULT_RENDER_THEME)
    if isinstance(theme_overrides, Mapping):
        for key, value in theme_overrides.items():
            if key == "statuses" and isinstance(value, Mapping):
                for status, style in value.items():
                    norm = normalize_status(status)
                    if isinstance(style, Mapping):
                        theme["statuses"].setdefault(norm, {}).update(dict(style))
            elif key == "layout" and isinstance(value, Mapping):
                theme["layout"].update(dict(value))
            elif key == "canvas" and isinstance(value, Mapping):
                theme["canvas"].update(dict(value))
            else:
                theme[key] = copy.deepcopy(value)
    return theme


def build_theme(theme_overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return build_render_theme(theme_overrides)


def build_plan_tool_schema() -> dict[str, Any]:
    """Derive a compact JSON schema for AI delta submissions from config."""

    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "ops": {
                "type": "array",
                "description": "仅提交变化的节点增量（delta-only）；不要输出 SVG/Mermaid 或整图文本",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["op", "node_id"],
                    "properties": {
                        "op": {
                            "type": "string",
                            "enum": ["create", "update", "delete"],
                        },
                        "node_id": {"type": "string", "description": "已有节点 ID 或显式 create 的新 ID"},
                        "group": {"type": "string"},
                        "title": {"type": "string"},
                        "method": {
                            "type": "string",
                            "maxLength": CARD_MAPPING["max_method_chars"],
                            "description": "简短实现方法（≤80 字）；全文放 meta.detail",
                        },
                        "status": {"type": "string", "enum": list(NODE_STATUSES)},
                        "depends_on": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "meta": {"type": "object"},
                    },
                },
            }
        },
    }


def build_plan_schema() -> dict[str, Any]:
    return build_plan_tool_schema()


def build_plan_delta_schema() -> dict[str, Any]:
    return build_plan_tool_schema()


def build_plan_graph_schema() -> dict[str, Any]:
    return {
        "core": {
            "type": "object",
            "required": ["node_id", "group", "title", "method", "status", "depends_on"],
            "properties": {
                "node_id": {"type": "string"},
                "group": {"type": "string"},
                "title": {"type": "string"},
                "method": {"type": "string", "maxLength": CARD_MAPPING["max_method_chars"]},
                "status": {"type": "string", "enum": list(NODE_STATUSES)},
                "depends_on": {"type": "array", "items": {"type": "string"}},
            },
        },
        "meta": {"type": "object", "additionalProperties": True},
        "status_transitions": {k: list(v) for k, v in STATUS_TRANSITIONS.items()},
        "delta_schema": build_plan_delta_schema(),
    }


def compact_id_index(nodes: Sequence[Mapping[str, Any]], max_items: int = 80) -> str:
    lines: list[str] = []
    for node in list(nodes or [])[:max_items]:
        nid = str(node.get("node_id") or "").strip()
        if not nid:
            continue
        title = str(node.get("title") or "").strip() or nid
        status = normalize_status(node.get("status"))
        lines.append(f"{nid}:{title}[{status}]")
    return "\n".join(lines)


def estimate_tokens(text: str) -> int:
    raw = str(text or "")
    if not raw:
        return 0
    words = len(re.findall(r"[A-Za-z0-9_]+", raw))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", raw))
    other = max(0, len(raw) - cjk)
    return max(1, int(words * 1.1 + cjk * 1.05 + other / 4.0))


def build_compact_binding_context(
    stage: Any,
    state_or_nodes: Any,
    *,
    max_tokens: int | None = None,
    bindings: Mapping[str, Any] | None = None,
) -> str:
    """Return compact ~150-250 token context for a bound stage, else empty string."""

    binding = get_plan_binding(stage, bindings)
    if binding is None:
        return ""
    if not bool(binding.get("inject_schema", True)):
        return ""
    budget = int(max_tokens or binding.get("token_budget") or 250)
    nodes: list[Mapping[str, Any]]
    if isinstance(state_or_nodes, Mapping):
        raw_nodes = state_or_nodes.get("nodes") or []
        nodes = [n for n in raw_nodes if isinstance(n, Mapping)]
    elif isinstance(state_or_nodes, Sequence) and not isinstance(state_or_nodes, (str, bytes)):
        nodes = [n for n in state_or_nodes if isinstance(n, Mapping)]
    else:
        nodes = []
    index_text = compact_id_index(nodes)
    # Compact prompt-side schema (~150-250 tokens total): the full JSON schema is
    # intentionally NOT injected here; keep only the minimal delta contract so
    # bound stages stay cheap while unbound stages cost zero tokens.
    compact_schema = {
        "ops": [
            {
                "op": "create|update|delete",
                "node_id": "id",
                "group": "P1",
                "title": "...",
                "method": "≤80字",
                "status": "|".join(NODE_STATUSES),
                "depends_on": ["id"],
                "meta": {},
            }
        ]
    }
    schema_text = json.dumps(compact_schema, ensure_ascii=False, separators=(",", ":"))
    lines = [
        f"[PLAN_GRAPH_BINDING stage={binding['stage']}]",
        "仅当需要补充/更新计划图节点时调用 plan_graph_patch 提交极简增量 JSON（ops），禁止输出 SVG/Mermaid 或自由文本覆盖节点；method≤80字，长文放 meta.detail。",
        "现有节点索引(node_id:title[status]):",
        index_text or "(empty)",
        "增量Schema:",
        schema_text,
    ]
    text = "\n".join(lines)
    # Enforce a soft char budget (~4 chars/token for mixed text); keep ID index prioritized.
    max_chars = max(320, budget * 4)
    if len(text) > max_chars:
        # Trim the index first if needed, keeping schema/instruction intact.
        head = "\n".join(lines[:3])
        tail = "\n".join(lines[4:])
        remain = max(0, max_chars - len(head) - len(tail) - 2)
        trimmed = index_text[:remain]
        if "\n" in trimmed:
            trimmed = trimmed.rsplit("\n", 1)[0]
        text = f"{head}\n{trimmed or '(truncated)'}\n{tail}"
        if len(text) > max_chars:
            text = text[:max_chars]
    return text


# Convenience aliases for callers/tests.
def plan_graph_binding_context(
    stage: Any,
    state_or_nodes: Any,
    **kwargs: Any,
) -> str:
    return build_compact_binding_context(stage, state_or_nodes, **kwargs)


def stage_binding_context(stage: Any, state_or_nodes: Any, **kwargs: Any) -> str:
    return build_compact_binding_context(stage, state_or_nodes, **kwargs)


bound_stage_context = build_compact_binding_context
build_compact_context = build_compact_binding_context
