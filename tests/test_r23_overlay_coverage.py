"""R23 backend coverage: overlay whitelist list, project memory, fork snapshot, data request wiring."""

from __future__ import annotations

import os
from pathlib import Path

from daemon.config import compute_workspace_id, normalize_workspace_path
from r27_r30_support import daemon_env


def _overlay_action(env, payload: dict, *, sid: str | None = None, ag_id: str | None = None) -> dict:
    base = {
        "type": "overlay_action",
        "advisor_session_id": env.adv_id if sid is None else sid,
        "ag_session_id": env.ag_id if ag_id is None else ag_id,
        **payload,
    }
    return env.daemon._handle_overlay_command(base, "overlay_action")


def test_r23_overlay_list_workspaces_exposes_current_match(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        ack = _overlay_action(env, {"action": "list_workspaces"})
        assert ack["ok"] is True, ack
        assert isinstance(ack["workspaces"], list) and ack["workspaces"]
        current = [w for w in ack["workspaces"] if w.get("current") is True]
        assert len(current) == 1
        assert os.path.normcase(current[0]["path"]) == os.path.normcase(str(env.resolved))
        assert ack["workspace_info"]["allowed"] is True
        assert ack["workspace_info"]["path"]


def test_r23_overlay_project_memory_list_add_limit_deactivate_and_workspace_guard(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        listed = _overlay_action(env, {"action": "project_memory_op", "op": "list"})
        assert listed["ok"] is True, listed
        assert listed["memories"] == []
        assert listed["memory_action"] == "list"

        added = _overlay_action(
            env,
            {
                "action": "project_memory_op",
                "op": "upsert",
                "category": "decision",
                "title": "重大操作本地确认",
                "content": "路线图审批与工单放行必须本地显式确认。",
            },
        )
        assert added["ok"] is True, added
        assert added["memory_action"] == "upsert"
        assert added["memory"]["source"] == "user"
        assert added["memory"]["active"] is True
        assert len(added["memories"]) == 1
        mem_id = added["memory"]["mem_id"]

        too_long = _overlay_action(
            env,
            {
                "action": "project_memory_op",
                "op": "upsert",
                "category": "constraint",
                "title": "超长内容",
                "content": "x" * 601,
            },
        )
        assert too_long["ok"] is False
        assert too_long["error"] == "CONTENT_TOO_LONG"

        deactivated = _overlay_action(
            env,
            {"action": "project_memory_op", "op": "deactivate", "mem_id": mem_id},
        )
        assert deactivated["ok"] is True, deactivated
        assert deactivated["memory_action"] == "deactivate"
        assert deactivated["memory"]["active"] is False
        assert deactivated["memories"] == []

        other_dir = tmp_path / "not-allowed-workspace"
        other_dir.mkdir()
        other_norm = normalize_workspace_path(str(other_dir))
        other = env.daemon.db.create_session(
            ag_session_id="ag-r23-not-allowed",
            workspace_id=compute_workspace_id(other_norm),
            workspace_path=other_norm,
        )
        blocked = _overlay_action(
            env,
            {"action": "project_memory_op", "op": "list"},
            sid=other["advisor_session_id"],
            ag_id=other["ag_session_id"],
        )
        assert blocked["ok"] is False
        assert blocked["error"] == "WORKSPACE_NOT_ALLOWED"


def test_r23_overlay_fork_snapshot_six_fields_seal_and_continue(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        got = _overlay_action(
            env,
            {"action": "session_fork_snapshot", "op": "get"},
        )
        assert got["ok"] is True, got
        assert got["fork_action"] == "get"
        six = {
            "original_goal",
            "completed_work",
            "key_decisions_and_rejected",
            "important_files",
            "open_issues",
            "prior_advice_and_resolution",
        }
        assert six.issubset(set((got.get("payload") or {}).keys()))
        assert six.issubset(set((got.get("summary6") or {}).keys()))

        sealed = _overlay_action(
            env,
            {"action": "session_fork_snapshot", "op": "seal", "handoff_goal": "继续 R23 收尾"},
        )
        assert sealed["ok"] is True, sealed
        assert sealed["fork_action"] == "save"
        assert sealed["fork_snapshot_id"]
        assert six.issubset(set((sealed.get("payload") or {}).keys()))


def test_r23_source_wiring_for_data_requests_and_overlay_handlers(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    main_py = (root / "daemon" / "main.py").read_text(encoding="utf-8")
    main_jsx = (root / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    view_mjs = (root / "ui" / "overlay" / "src" / "loop" / "loop_view_model.mjs").read_text(
        encoding="utf-8"
    )
    banner_jsx = (
        root / "ui" / "overlay" / "src" / "loop" / "PendingActionBanner.jsx"
    ).read_text(encoding="utf-8")
    bundle = (root / "daemon" / "static" / "overlay" / "bundle.js").read_text(encoding="utf-8")

    # Backend: explicit local overlay handlers + data request approve/deny path.
    for marker in [
        "overlay_list_workspaces",
        "overlay_project_memory_op",
        "overlay_session_fork_snapshot",
        "_handle_data_request_action",
        "approve_data_request",
        "deny_data_request",
        "CONTENT_TOO_LONG",
        "WORKSPACE_NOT_ALLOWED",
    ]:
        assert marker in main_py, f"daemon/main.py missing {marker}"

    # UI: unified aggregator + single top banner + advanced tools + orb numeric badge.
    assert "PendingActionBanner" in main_jsx
    assert "pendingActions={loopPendingActions}" in main_jsx
    assert "data-pending-count={pendingActionCount}" in main_jsx
    assert "pendingActionCount" in main_jsx and "orbBadgeCount" in main_jsx
    assert "data-r23-pending-banner" in banner_jsx
    assert "data-r23-disabled-reason" in banner_jsx
    for code in [
        "ROADMAP_PENDING_APPROVAL",
        "ORDER_PENDING_CONFIRM",
        "PHASE_PENDING_ACCEPT",
        "DATA_REQUEST_PENDING",
        "ESCALATION_PENDING",
        "DECISION_POINT_PENDING",
        "WORKSPACE_NOT_ALLOWED",
    ]:
        assert code in view_mjs, f"aggregator missing blocker code {code}"
    assert "request_more_data" in view_mjs

    # Advanced panel: collapsed subtree not mounted until opened.
    r24_jsx = (root / "ui" / "overlay" / "src" / "loop" / "LoopR24.jsx").read_text(
        encoding="utf-8"
    )
    assert "{open ? children : null}" in r24_jsx

    # Built bundle stays in sync.
    for marker in [
        "data-r23-pending-banner",
        "data-r23-memory-panel",
        "data-r23-fork-panel",
        "data-r23-whitelist-panel",
        "data-r28-feedback-elapsed",
    ]:
        assert marker in bundle, f"bundle.js missing {marker}"
