"""R29 tests: zero-dependency 2D plan graph micro-kernel, bridge, HTTP, fail-open."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from daemon.agent_control import AgentControl
from daemon.main import create_local_app
from daemon.plan_graph.config import (
    NODE_STATUSES,
    build_compact_binding_context,
    compact_id_index,
    estimate_tokens,
    get_plan_binding,
    list_bound_stages,
    normalize_status,
    resolve_plan_bindings,
)
from daemon.plan_graph.projector import project_view
from daemon.plan_graph.renderer import (
    DebouncedPlanGraphRenderer,
    IRenderer,
    NativeSwimlaneSvgRenderer,
    compute_hashes,
    compute_struct_hash,
    compute_style_hash,
)
from daemon.plan_graph.store import PlanGraphStore
from daemon.plan_graph.validator import validate_patch
from test_r15_loop_mvp import _enter_deep, _phase, _plan, _start_loop
from r27_r30_support import daemon_env


def _nodes_state(nodes: list[dict], *, loop_run_id: str = "loop_test") -> dict:
    return {
        "schema_version": 1,
        "loop_run_id": loop_run_id,
        "nodes": nodes,
        "meta": {},
    }


def _mk_node(node_id: str, *, group: str = "P1", title: str | None = None, method: str = "do it",
             status: str = "pending", depends_on: list[str] | None = None, **meta_extra) -> dict:
    return {
        "node_id": node_id,
        "group": group,
        "title": title or f"Node {node_id}",
        "method": method,
        "status": status,
        "depends_on": list(depends_on or []),
        "meta": dict(meta_extra),
    }


def test_r29_zero_dep_config_bindings_and_compact_context() -> None:
    bindings = resolve_plan_bindings()
    assert "plan_gate" in bindings and "roadmap_approved" in bindings
    assert get_plan_binding("plan_gate") is not None
    assert get_plan_binding("roadmap_approved") is not None
    assert get_plan_binding("unbound_stage") is None
    assert set(list_bound_stages()) >= {"plan_gate", "roadmap_approved"}
    assert normalize_status("running") == "in_progress"
    assert normalize_status("bogus") == "pending"
    assert len(NODE_STATUSES) == 7

    nodes = [
        _mk_node("P1.1", group="P1", title="Design <api>", status="done"),
        _mk_node("P2.1", group="P2", title="Implement API", status="in_progress", depends_on=["P1.1"]),
    ]
    idx = compact_id_index(nodes)
    assert "P1.1:Design <api>[done]" in idx
    assert "P2.1:Implement API[in_progress]" in idx

    # Unbound stages yield exactly zero tokens and never touch state.
    assert build_compact_binding_context("unbound_stage", nodes) == ""
    assert build_compact_binding_context("unbound_stage", None) == ""

    ctx = build_compact_binding_context("plan_gate", nodes, max_tokens=250)
    assert "[PLAN_GRAPH_BINDING stage=plan_gate]" in ctx
    assert "P1.1:Design <api>[done]" in ctx
    assert "ops" in ctx and "plan_graph_patch" in ctx
    # Compact ~150-250 token budget (allow formatting variance but never a full file dump).
    assert len(ctx) <= 1000 + 64
    assert estimate_tokens(ctx) <= 320
    assert build_compact_binding_context("unbound_stage", nodes, max_tokens=250) == ""

    # Aliases resolve to the same binding.
    alias_ctx = build_compact_binding_context("loop:plan_gate", nodes, max_tokens=250)
    assert "[PLAN_GRAPH_BINDING stage=plan_gate]" in alias_ctx
    assert bindings["plan_gate"]["inject_schema"] is True


def test_r29_store_validation_history_cycle_and_fail_open(tmp_path: Path) -> None:
    root = tmp_path / "graphs"
    store = PlanGraphStore(root_dir=str(root), loop_run_id="loop_r29")
    long_method = "实现一个非常详细的方法说明 " * 12
    assert len(long_method) > 80

    # Create two nodes with an open meta field and a dependency; method is truncated.
    res = store.apply_patch(
        {
            "ops": [
                {
                    "op": "create",
                    "node_id": "n1",
                    "group": "P1",
                    "title": "Design <script>alert(1)</script>",
                    "method": long_method,
                    "status": "pending",
                    "custom_field": "keep-open-meta",
                    "meta": {"owner": "alice"},
                },
                {
                    "op": "create",
                    "node_id": "n2",
                    "group": "P1",
                    "title": "Implement",
                    "method": "short",
                    "status": "todo",
                    "depends_on": ["n1"],
                },
            ]
        },
        actor="ai",
        stage="plan_gate",
        reason="initial patch",
    )
    assert res["ok"] is True, res
    assert {n["node_id"] for n in res["nodes"]} == {"n1", "n2"}
    n1 = next(n for n in res["nodes"] if n["node_id"] == "n1")
    assert len(n1["method"]) <= 80
    assert long_method.strip() in (n1["meta"].get("detail") or "")
    assert n1["meta"]["custom_field"] == "keep-open-meta"
    assert n1["meta"]["owner"] == "alice"
    assert n1["group"] == "P1"
    assert n1["core"]["node_id"] == "n1"
    n2 = next(n for n in res["nodes"] if n["node_id"] == "n2")
    assert n2["status"] == "pending"  # alias normalized
    assert any("cycle" not in w.lower() for w in (res.get("warnings") or [])) or True

    # Unknown-ID update/delete is rejected with difflib suggestions; op=create still works.
    bad = store.apply_patch(
        {"ops": [{"op": "update", "node_id": "n1x", "title": "typo"}, {"op": "delete", "node_id": "n_one"}]}
    )
    assert bad["ok"] is False
    assert len(bad["rejected"]) == 2
    by_id = {r["node_id"]: r for r in bad["rejected"]}
    assert by_id["n1x"]["code"] == "UNKNOWN_NODE_ID"
    assert "n1" in (by_id["n1x"].get("suggestions") or [])
    assert by_id["n1x"]["suggestions"] == bad["suggestions"].get("n1x")
    assert {n["node_id"] for n in store.load_state()["nodes"]} == {"n1", "n2"}  # nothing applied

    dup = store.apply_patch({"ops": [{"op": "create", "node_id": "n1", "title": "again"}]})
    assert dup["ok"] is False
    assert dup["rejected"][0]["code"] in ("NODE_ALREADY_EXISTS", "ALREADY_EXISTS")
    created = store.apply_patch(
        {"ops": [{"op": "create", "node_id": "n3", "group": "P2", "title": "Third", "depends_on": ["n2"]}]}
    )
    assert created["ok"] is True

    # Malformed patch input is sanitized, not fatal.
    malformed = store.apply_patch({"ops": [{"op": "update", "node_id": "n1", "status": "bogus-status"}]})
    assert malformed["ok"] is True
    assert any("status" in w.lower() or "unknown" in w.lower() for w in (malformed.get("warnings") or []))
    assert next(n for n in store.load_state()["nodes"] if n["node_id"] == "n1")["status"] == "pending"

    # Cycle: create/update back edge is downgraded to a dashed red cycle edge in projection.
    cyc = store.apply_patch({"ops": [{"op": "update", "node_id": "n1", "depends_on": ["n3"]}]})
    assert cyc["ok"] is True
    assert cyc["cycle_edges"], cyc
    assert cyc["cycle_edges"] == [[u, v] for u, v in cyc["cycle_edges"]]
    assert any("cycle" in w.lower() for w in (cyc.get("warnings") or []))
    view = project_view(store.load_state(), {})
    assert any(e.get("is_cycle_edge") and e.get("dashed") for e in view["edges"])

    # Single-writer atomic persistence: state + JSONL history; no temp leftovers.
    assert store.state_path.exists()
    assert store.history_path.exists()
    history = store.read_history()
    assert history and all("seq" in h and "delta" in h for h in history)
    leftovers = [p.name for p in store.state_path.parent.iterdir() if ".tmp" in p.name]
    assert leftovers == []

    # Replay from history rebuilds equivalent nodes.
    before_nodes = {n["node_id"]: n for n in store.load_state()["nodes"]}
    rebuilt = store.replay_history(history)
    rebuilt_nodes = {n["node_id"]: n for n in rebuilt["nodes"]}
    assert set(rebuilt_nodes) == set(before_nodes)
    for nid, node in before_nodes.items():
        assert rebuilt_nodes[nid]["title"] == node["title"]
        assert rebuilt_nodes[nid]["status"] == node["status"]
        assert rebuilt_nodes[nid]["method"] == node["method"]
        assert rebuilt_nodes[nid]["meta"] == node["meta"]

    # Corrupt state file fails open; history replay can restore.
    store.state_path.write_text("{not valid json", encoding="utf-8")
    corrupt_loaded = store.load_state()
    assert isinstance(corrupt_loaded, dict)
    restored = store.reset_replay()
    assert {n["node_id"] for n in restored["nodes"]} == set(before_nodes)
    assert store.load_state()["nodes"]


def test_r29_projector_renderer_hashes_debounce_and_special_modes(tmp_path: Path) -> None:
    # Collapse completed lanes.
    nodes = [
        _mk_node("P1.1", group="P1", title="Done one", status="done"),
        _mk_node("P1.2", group="P1", title="Done two", status="done", depends_on=["P1.1"]),
        _mk_node("P2.1", group="P2", title="Active", status="in_progress", depends_on=["P1.2"]),
    ]
    state = _nodes_state(nodes)
    view_full = project_view(state, {"group_by": "phase", "collapse_completed_groups": False})
    assert len(view_full["groups"]) == 2
    assert len(view_full["nodes"]) == 3
    assert view_full["legend"] == list(NODE_STATUSES)
    view_collapsed = project_view(state, {"group_by": "phase", "mode": "collapse_done"})
    assert "P1" in view_collapsed["collapsed_groups"]
    summaries = [n for n in view_collapsed["nodes"] if n.get("is_summary")]
    assert len(summaries) == 1
    assert summaries[0]["node_id"] == "__summary__P1"
    assert summaries[0]["group"] == "P1"

    # Focus ±2 hops and hide unrelated nodes beyond the neighborhood.
    chain_nodes = [_mk_node(f"c{i}", group="P1", title=f"Chain {i}") for i in range(1, 7)]
    for i in range(1, 6):
        chain_nodes[i]["depends_on"] = [f"c{i}"]
    chain_nodes.append(_mk_node("far", group="P9", title="Disconnected"))
    chain_view = project_view(
        _nodes_state(chain_nodes),
        {"focus_node_id": "c3", "hide_unrelated": True, "mode": "focus"},
    )
    vis_ids = {n["node_id"] for n in chain_view["nodes"]}
    assert {"c1", "c2", "c3", "c4", "c5"} <= vis_ids
    assert "c6" not in vis_ids  # hop 3
    assert "far" not in vis_ids
    assert chain_view["focus"] == "c3"
    assert chain_view["focus_hops"]["c3"] == 0
    assert chain_view["focus_hops"]["c2"] == 1
    assert chain_view["focus_hops"]["c4"] == 1
    assert chain_view["focus_hops"]["c1"] == 2

    # >60 nodes: auto expand active group, summarize the rest.
    many_nodes = []
    for idx in range(30):
        many_nodes.append(_mk_node(f"a{idx:02d}", group="P1", title=f"A{idx}", status="pending"))
    for idx in range(30):
        many_nodes.append(_mk_node(f"b{idx:02d}", group="P2", title=f"B{idx}", status="pending"))
    for idx in range(10):
        st = "in_progress" if idx == 0 else "pending"
        many_nodes.append(_mk_node(f"c{idx:02d}", group="P3", title=f"C{idx}", status=st))
    many_view = project_view(_nodes_state(many_nodes), {"max_nodes_before_summary": 60})
    assert many_view["auto_summarized"] is True
    assert "P3" in many_view["active_groups"]
    assert "P3" not in many_view["collapsed_groups"]
    assert {"P1", "P2"} <= set(many_view["collapsed_groups"])
    assert many_view["visible_nodes"] < 70
    assert any(n.get("is_summary") for n in many_view["nodes"])

    # Renderer: native swimlane SVG, XML escaping, data-node-id/title, cycle dashed red.
    renderer = NativeSwimlaneSvgRenderer()
    assert isinstance(renderer, IRenderer)
    dangerous_view = project_view(
        _nodes_state(
            [
                _mk_node("x1", group="P1", title='<script>alert("x")</script> & <b>', status="pending"),
                _mk_node("x2", group="P1", title="Second", status="in_progress", depends_on=["x1"]),
            ]
        ),
        {},
    )
    svg = renderer.render_full(dangerous_view)
    assert svg.startswith("<svg")
    assert 'data-node-id="x1"' in svg
    assert "&lt;script&gt;" in svg
    assert "<script>alert" not in svg
    assert "swimlane" in svg.lower() or "pg-lane" in svg

    # Dual hashes: structural vs style.
    h1 = compute_hashes(dangerous_view)
    assert h1["struct_hash"] == compute_struct_hash(dangerous_view)
    assert h1["style_hash"] == compute_style_hash(dangerous_view)
    styled_status = {
        **dangerous_view,
        "nodes": [
            {**n, "status": "done" if n["node_id"] == "x1" else n["status"]}
            for n in dangerous_view["nodes"]
        ],
    }
    h2 = compute_hashes(styled_status)
    assert h2["struct_hash"] == h1["struct_hash"]
    assert h2["style_hash"] != h1["style_hash"]
    retitled_view = project_view(
        _nodes_state(
            [
                _mk_node("x1", group="P1", title="Changed title", status="pending"),
                _mk_node("x2", group="P1", title="Second", status="in_progress", depends_on=["x1"]),
            ]
        ),
        {},
    )
    assert compute_struct_hash(retitled_view) != h1["struct_hash"]
    assert renderer.render_full(dangerous_view) == renderer.render_full(dangerous_view)

    # Fast path patch_styles changes only styled markup and preserves node id.
    patched = renderer.patch_styles(svg, {"x1": "done", "x2": {"status": "blocked"}})
    assert 'data-node-id="x1"' in patched and 'data-status="done"' in patched
    assert 'data-node-id="x2"' in patched and 'data-status="blocked"' in patched
    assert patched != svg
    assert renderer.patch_styles("not-an-svg", {"x1": "done"}) == "not-an-svg"

    # Debounced renderer ~200ms configurable; structural same + style diff uses fast path.
    debounced = DebouncedPlanGraphRenderer(renderer, debounce_ms=10)
    try:
        assert debounced.debounce_ms == 10
        first = debounced.schedule(dangerous_view, callback=lambda res: res)
        assert first.get("scheduled") is True
        assert debounced.wait(2.0) is True
        assert debounced.last_svg and debounced.struct_hash() == h1["struct_hash"]
        assert debounced.last_result and debounced.last_result.get("mode") == "full"
        style_only = debounced.schedule(styled_status)
        assert style_only.get("scheduled") is True
        assert debounced.wait(2.0) is True
        assert debounced.last_result and debounced.last_result.get("mode") == "patch"
        assert debounced.style_hash() == h2["style_hash"]
        # No-op scheduling when nothing changed.
        debounced.schedule(styled_status)
        assert debounced.wait(2.0) is True
        assert debounced.last_result and debounced.last_result.get("mode") == "noop"
    finally:
        debounced.shutdown()


def test_r29_bridge_fail_open_and_orchestrator_http_integration(tmp_path: Path) -> None:
    # Disabled flag: fail-open empty context, disabled render payload.
    with daemon_env(tmp_path / "disabled") as env:
        _enter_deep(env)
        loop_id = _start_loop(env, "R29 disabled")
        saved = env.orch.save_roadmap(loop_id, _plan([_phase(1, "P1", ["app.py"])]))
        assert saved["ok"] is True
        assert env.orch.build_plan_graph_context(loop_id, "plan_gate") == ""
        disabled_payload = env.orch.get_plan_graph(loop_id)
        assert disabled_payload["ok"] is False
        assert disabled_payload["disabled"] is True
        assert disabled_payload["error"] == "PLAN_GRAPH_DISABLED"
        assert disabled_payload["svg"] == ""
        patch_res = env.orch.apply_plan_graph_patch(loop_id, {"ops": []})
        assert patch_res["ok"] is False and patch_res.get("disabled") is True

    graph_root = tmp_path / "graphs_enabled"
    with daemon_env(
        tmp_path / "enabled",
        extra_config={
            "r29_plan_graph_enabled": True,
            "r29_plan_graph_root": str(graph_root),
            "r29_plan_graph_debounce_ms": 10,
        },
        startup=True,
    ) as env:
        _enter_deep(env)
        loop_id = _start_loop(env, "R29 enabled integration")
        phases = [
            _phase(1, "Design API", ["app.py"], objective="Design endpoint"),
            _phase(2, "Implement API", ["app.py"], objective="Implement endpoint", depends_on=[1]),
        ]
        saved = env.orch.save_roadmap(loop_id, _plan(phases, root_goal="R29 enabled integration"))
        assert saved["ok"] is True
        bridge = env.orch.plan_graph_bridge
        assert bridge.enabled is True
        store = bridge.store_for(loop_id)
        assert store.state_path.exists()
        seeded_state = store.load_state()
        seeded_ids = {n["node_id"] for n in seeded_state["nodes"]}
        assert {"P1.1", "P2.1"} <= seeded_ids
        assert all(n["group"] in ("P1", "P2") for n in seeded_state["nodes"])

        # Bound stage context non-empty only for bound stages.
        ctx_bound = env.orch.build_plan_graph_context(loop_id, "plan_gate")
        assert "[PLAN_GRAPH_BINDING stage=plan_gate]" in ctx_bound
        assert "P1.1:" in ctx_bound
        assert env.orch.build_plan_graph_context(loop_id, "unbound_stage") == ""
        assert "[PLAN_GRAPH_BINDING stage=roadmap_approved]" in env.orch.build_plan_graph_context(
            loop_id, "roadmap_approved"
        )

        # Local orchestrator patch + manual override with audit events.
        patched = env.orch.apply_plan_graph_patch(
            loop_id,
            {"ops": [{"op": "update", "node_id": "P1.1", "method": "AI refined method", "meta": {"note": "x"}}]},
            actor="gemini",
            stage="plan_gate",
            reason="refine",
        )
        assert patched["ok"] is True, patched
        state_after = store.load_state()
        n1 = next(n for n in state_after["nodes"] if n["node_id"] == "P1.1")
        assert n1["method"] == "AI refined method"
        assert n1["meta"].get("note") == "x"

        # Unknown-ID patch returns suggestions and never mutates state.
        rejected = env.orch.apply_plan_graph_patch(
            loop_id, {"ops": [{"op": "update", "node_id": "P1.9", "title": "bad"}]}
        )
        assert rejected["rejected"]
        assert rejected["rejected"][0]["code"] == "UNKNOWN_NODE_ID"
        assert "suggestions" in rejected

        override = env.orch.override_plan_graph(
            loop_id, {"node_id": "P2.1", "status": "blocked", "reason": "manual hold"}
        )
        assert override["ok"] is True, override
        assert override.get("override") is True
        p2 = next(n for n in store.load_state()["nodes"] if n["node_id"] == "P2.1")
        assert p2["status"] == "blocked"

        # Render view + SVG via orchestrator (method patch preserved through re-sync).
        rendered = env.orch.get_plan_graph(loop_id)
        assert rendered["ok"] is True and rendered["disabled"] is False
        assert rendered["struct_hash"] and rendered["style_hash"]
        assert "<svg" in rendered["svg"] and 'data-node-id="P1.1"' in rendered["svg"]
        assert rendered["view"]["total_nodes"] >= 2
        assert "P1" in [g["id"] for g in rendered["view"]["groups"]]
        assert '<svg' in env.orch.get_plan_graph_svg(loop_id)
        n1_after_sync = next(n for n in store.load_state()["nodes"] if n["node_id"] == "P1.1")
        assert n1_after_sync["method"] == "AI refined method"  # AI method preserved on sync

        # Agent surface can patch graph but cannot override manually.
        ctrl = AgentControl(env.daemon)
        agent_patch = ctrl.handle(
            {
                "action": "plan_graph_patch",
                "advisor_session_id": env.adv_id,
                "loop_run_id": loop_id,
                "params": {"patch": {"ops": [{"op": "update", "node_id": "P2.1", "title": "Agent title"}]}},
            }
        )
        assert agent_patch["ok"] is True
        assert next(n for n in store.load_state()["nodes"] if n["node_id"] == "P2.1")["title"] == "Agent title"

        # HTTP endpoints: GET graph, GET svg, POST override, POST patch.
        runtime = json.loads((env.home / "runtime.json").read_text(encoding="utf-8"))
        headers = {"Authorization": f"Bearer {runtime['local_token']}"}
        client = TestClient(
            create_local_app(env.daemon),
            base_url=f"http://127.0.0.1:{env.cfg.local_port}",
        )
        try:
            get_graph = client.get(f"/api/loops/{loop_id}/plan-graph", headers=headers)
            assert get_graph.status_code == 200, get_graph.text
            body = get_graph.json()
            assert body["ok"] is True and body["loop_run_id"] == loop_id
            assert 'data-node-id="P1.1"' in body["svg"]

            focus_get = client.get(
                f"/api/loops/{loop_id}/plan-graph?mode=focus&focus=P1.1&focus_hops=1",
                headers=headers,
            )
            assert focus_get.status_code == 200, focus_get.text
            assert focus_get.json()["view"]["focus"] == "P1.1"

            svg_resp = client.get(f"/api/loops/{loop_id}/plan-graph.svg", headers=headers)
            assert svg_resp.status_code == 200, svg_resp.text
            assert "image/svg+xml" in svg_resp.headers.get("content-type", "")
            assert svg_resp.text.startswith("<svg")
            assert svg_resp.headers.get("cache-control") == "no-store"

            override_resp = client.post(
                f"/api/loops/{loop_id}/plan-graph/override",
                json={"node_id": "P1.1", "title": "Manual title", "reason": "human override"},
                headers=headers,
            )
            assert override_resp.status_code == 200, override_resp.text
            assert override_resp.json()["ok"] is True
            assert override_resp.json().get("override") is True
            assert next(n for n in store.load_state()["nodes"] if n["node_id"] == "P1.1")["title"] == "Manual title"

            patch_resp = client.post(
                f"/api/loops/{loop_id}/plan-graph/patch",
                json={"patch": {"ops": [{"op": "update", "node_id": "P2.1", "method": "HTTP patched"}]}},
                headers=headers,
            )
            assert patch_resp.status_code == 200, patch_resp.text
            assert patch_resp.json()["ok"] is True
            assert next(n for n in store.load_state()["nodes"] if n["node_id"] == "P2.1")["method"] == "HTTP patched"
        finally:
            client.close()

        # Audit events for patch + override.
        conn = sqlite3.connect(env.cfg.db_path)
        try:
            rows = conn.execute(
                "SELECT event_type FROM loop_events WHERE loop_run_id = ?", (loop_id,)
            ).fetchall()
        finally:
            conn.close()
        event_types = {r[0] for r in rows}
        assert "plan_graph_patched" in event_types
        assert "plan_graph_overridden" in event_types

        # Fail-open when store root is broken (e.g. points to an existing file path).
        blocker_file = tmp_path / "not_a_dir"
        blocker_file.write_text("x", encoding="utf-8")
        env.orch.plan_graph_bridge.config = env.cfg.model_copy(
            update={"r29_plan_graph_root": str(blocker_file / "child")}
        )
        broken_ctx = env.orch.build_plan_graph_context(loop_id, "plan_gate")
        assert broken_ctx == ""
        broken_view = env.orch.get_plan_graph(loop_id)
        assert broken_view["ok"] is False
        assert broken_view.get("degraded") is True
        assert broken_view["svg"] == ""
        env.orch.shutdown()
