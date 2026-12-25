"""Tests for deterministic advisory fact warnings and anti-guess guardrails.

Covers runtime status conflict detection, unverified metric thresholds,
missing workspace paths, bounded tool-evidence storage, overlay metadata
attachment, advisor daemon integration, and the expanded anti-guess docs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.fact_checker import (  # noqa: E402
    ToolEvidenceBuffer,
    extract_runtime_facts,
    lint_advisory_response,
)
from daemon.main import AdvisorDaemon  # noqa: E402
from daemon.overlay_hub import OverlayStore  # noqa: E402
from daemon.redactor import REVIEW_SECURITY_DECLARATION  # noqa: E402


def _patched_runtime_facts() -> dict[str, Any]:
    return extract_runtime_facts(
        {
            "state": "patched",
            "patched": True,
            "up_to_date": True,
            "ag_version": "2.42.0",
            "asar_sha256_short": "93ff489d0a63",
            "needs_ag_restart": True,
        },
        paused_writes=False,
    )


def test_status_conflicts_and_suppressions() -> None:
    facts = _patched_runtime_facts()
    overlay = facts["overlay_patch"]
    assert overlay["patched"] is True
    assert overlay["up_to_date"] is True
    assert overlay["needs_ag_restart"] is True
    assert facts["paused_writes"] is False

    answer = (
        "当前 patched=false 且 up_to_date=false，下一步需要离线应用 app.asar 补丁。\n"
        "旧文仍写 patched=false，属于历史记录。\n"
        "当前并非 patched=false，而是 patched=true。\n"
        "候选猜测 patched=false [待本地核实]\n"
    )
    warnings = lint_advisory_response(answer, runtime_facts=facts)
    status = [item for item in warnings if item["code"] == "STATUS_CONFLICT"]
    assert {item["rule"] for item in status} >= {
        "patched_false",
        "up_to_date_false",
        "offline_patch",
    }
    assert all(item["severity"] == "high" for item in status)
    excerpts = [item["excerpt"] for item in status]
    assert any("当前 patched=false" in excerpt for excerpt in excerpts)
    assert not any("旧文" in excerpt for excerpt in excerpts)
    assert not any("并非" in excerpt for excerpt in excerpts)
    assert not any("[待本地核实]" in excerpt for excerpt in excerpts)

    # When live runtime really is unpatched, the same statement is not a conflict.
    unpatched = extract_runtime_facts(
        {"state": "unpatched", "patched": False, "up_to_date": False},
        paused_writes=True,
    )
    assert unpatched["paused_writes"] is True
    assert (
        lint_advisory_response("patched=false，up_to_date=false", runtime_facts=unpatched) == []
    )


def test_unverified_metrics_and_tool_evidence_verification() -> None:
    facts = _patched_runtime_facts()
    answer = (
        "当前基线：净增 ≤+80MB，斜率 ≤+2.5MB/min，进程 ≤7，renderer ≤2。\n"
        "本轮工具已核实：净增 ≤+12MB。\n"
        "引用旧文“净增 ≤+80MB”忽略。\n"
        "待核实：预算 ≤+99MB [待本地核实]。\n"
    )
    warnings = lint_advisory_response(
        answer,
        runtime_facts=facts,
        tool_evidence_corpus="net_delta: 净增 <= +12MB",
    )
    metrics = [item["metric"] for item in warnings if item["code"] == "UNVERIFIED_METRIC"]
    assert len(metrics) == 4
    assert any("80MB" in metric for metric in metrics)
    assert any("2.5MB/min" in metric for metric in metrics)
    assert any("进程" in metric and "7" in metric for metric in metrics)
    assert any("renderer" in metric and "2" in metric for metric in metrics)
    assert not any("12MB" in metric for metric in metrics)
    assert not any("99MB" in metric for metric in metrics)

    # Context keyword verification works even if evidence uses a JSON-like key.
    verified = lint_advisory_response(
        "监控：renderer ≤2",
        tool_evidence_corpus="renderer_count: 2",
    )
    assert verified == []

    # Without any source, the same metric is flagged.
    unverified = lint_advisory_response("监控：renderer ≤2")
    assert [item["code"] for item in unverified] == ["UNVERIFIED_METRIC"]


def test_missing_path_warnings_and_skip_markers(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "daemon").mkdir(parents=True)
    (workspace / "daemon" / "existing.py").write_text("x = 1\n", encoding="utf-8")

    answer = (
        "现有实现位于 `daemon/existing.py`。\n"
        "引用缺失路径 daemon/missing.py 与 docs/planning/draft.md:12。\n"
        "规划新增 daemon/new_file.py 将生成。\n"
        "待核实 daemon/also_missing.py [待本地核实]\n"
    )
    warnings = lint_advisory_response(answer, workspace_root=workspace)
    paths = [item["path"] for item in warnings if item["code"] == "MISSING_PATH"]
    assert "daemon/missing.py" in paths
    assert "docs/planning/draft.md" in paths
    assert "daemon/existing.py" not in paths
    assert "daemon/new_file.py" not in paths
    assert "daemon/also_missing.py" not in paths
    assert all(item["severity"] == "warn" for item in warnings)
    assert lint_advisory_response(answer, workspace_root=None) == []


def test_tool_evidence_buffer_scope_ttl_and_bounds() -> None:
    buffer = ToolEvidenceBuffer(max_chars=4096, ttl_sec=100.0)
    buffer.record(
        "w1",
        "read_workspace_file",
        "alpha-metric <= +12MB",
        advisor_session_id="s1",
        now=1000.0,
    )
    buffer.record(
        "w1",
        "search_workspace",
        "beta-metric",
        advisor_session_id="s2",
        now=1001.0,
    )
    buffer.record(
        "w2",
        "get_project_context",
        "gamma-metric",
        advisor_session_id="s1",
        now=1002.0,
    )

    s1_text = buffer.recent_text("w1", advisor_session_id="s1", now=1005.0)
    assert "alpha-metric" in s1_text
    assert "beta-metric" not in s1_text
    assert "gamma-metric" not in s1_text
    s2_text = buffer.recent_text("w1", advisor_session_id="s2", now=1005.0)
    assert "beta-metric" in s2_text
    assert "alpha-metric" not in s2_text
    all_w1 = buffer.recent_text("w1", now=1005.0)
    assert "alpha-metric" in all_w1 and "beta-metric" in all_w1
    assert "gamma-metric" not in all_w1
    assert buffer.recent_text("w1", advisor_session_id="s1", now=1200.0) == ""

    buffer.clear("w1")
    assert buffer.recent_text("w1", now=1005.0) == ""
    assert "gamma-metric" in buffer.recent_text("w2", advisor_session_id="s1", now=1005.0)
    buffer.clear()
    assert buffer.recent_text("w2", now=1005.0) == ""

    bounded = ToolEvidenceBuffer(max_chars=4096, ttl_sec=100.0)
    bounded.record("w1", "read_workspace_file", "OLD" * 5000, now=10.0)
    bounded.record("w1", "read_workspace_file", "NEW" * 3000, now=11.0)
    recent = bounded.recent_text("w1", now=12.0)
    assert len(recent) <= 4096
    assert "NEWNEW" in recent
    assert "OLD" not in recent


def test_overlay_mark_turn_complete_attaches_fact_warnings() -> None:
    store = OverlayStore()
    store.apply_stream_delta("s", turn_id="t1", phase="thinking", delta="思考草稿")
    store.apply_stream_delta("s", turn_id="t1", phase="answer", delta="当前 patched=false")
    warnings = [
        {
            "code": "STATUS_CONFLICT",
            "severity": "high",
            "rule": "patched_false",
            "message": "status mismatch",
            "excerpt": "当前 patched=false",
        }
    ]
    done = store.mark_turn_complete("s", "t1", fact_warnings=warnings)
    assert done is not None
    assert done["fact_warnings"] == warnings

    messages = store.get_messages("s")
    answer = next(
        item
        for item in messages
        if item.get("turn_id") == "t1"
        and item.get("role") == "gemini"
        and item.get("kind") == "answer"
    )
    thinking = next(
        item for item in messages if item.get("turn_id") == "t1" and item.get("kind") == "thinking"
    )
    assert answer["fact_warnings"] == warnings
    assert "fact_warnings" not in thinking

    warnings[0]["code"] = "MUTATED"
    stored = next(
        item
        for item in store.get_messages("s")
        if item.get("turn_id") == "t1" and item.get("kind") == "answer"
    )
    assert stored["fact_warnings"][0]["code"] == "STATUS_CONFLICT"
    assert store.mark_turn_complete("s", "missing-turn") is None


def test_advisor_runtime_facts_and_compute_warnings(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    buffer = ToolEvidenceBuffer()
    buffer.record(
        "wid-1",
        "read_workspace_file",
        "净增 <= +12MB",
        advisor_session_id="adv-1",
    )

    class FakeDB:
        def get_session(self, session_id: str) -> dict[str, Any]:
            assert session_id == "adv-1"
            return {"workspace_id": "wid-1", "workspace_path": str(workspace)}

    class StubDaemon:
        db = FakeDB()
        _remote_tool_evidence = buffer
        logs: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

        def _advisory_runtime_facts(self) -> dict[str, Any]:
            return _patched_runtime_facts()

        def log(self, *args: Any, **kwargs: Any) -> None:
            self.logs.append((args, kwargs))

    stub = StubDaemon()
    warnings = AdvisorDaemon._compute_fact_warnings(
        stub,
        "adv-1",
        "turn-9",
        "patched=false；净增 ≤+80MB；净增 ≤+12MB。",
    )
    codes = {item["code"] for item in warnings}
    assert "STATUS_CONFLICT" in codes
    assert "UNVERIFIED_METRIC" in codes
    metrics = [item["metric"] for item in warnings if item["code"] == "UNVERIFIED_METRIC"]
    assert any("80MB" in metric for metric in metrics)
    assert not any("12MB" in metric for metric in metrics)
    assert len(stub.logs) == 1
    args, kwargs = stub.logs[0]
    assert args[0] == "wid-1"
    assert args[1] == "fact_check"
    assert args[2] == "advisory_fact_warnings"
    detail = args[3]
    assert detail["turn_id"] == "turn-9"
    assert detail["count"] == len(warnings)
    assert detail["codes"] == ["STATUS_CONFLICT", "UNVERIFIED_METRIC"]
    assert "patched=false" not in json.dumps(detail, ensure_ascii=False)
    assert kwargs.get("advisor_session_id") == "adv-1"
    assert AdvisorDaemon._compute_fact_warnings(stub, "adv-1", "turn-10", "") == []
    assert len(stub.logs) == 1

    class FakeWatcher:
        def get_status(self) -> dict[str, Any]:
            return {
                "state": "patched",
                "patched": True,
                "up_to_date": True,
                "ag_version": "2.42.0",
                "asar_sha256_short": "93ff489d0a63",
                "needs_ag_restart": True,
            }

    class RuntimeStub:
        patch_watcher = FakeWatcher()
        _started = False
        kill_switch = None

        def get_patch_status(self) -> dict[str, Any]:
            raise AssertionError("fallback probe must not run before daemon startup")

    facts = AdvisorDaemon._advisory_runtime_facts(RuntimeStub())
    assert facts["overlay_patch"]["patched"] is True
    assert facts["overlay_patch"]["up_to_date"] is True
    assert facts["overlay_patch"]["needs_ag_restart"] is True
    assert "paused_writes" not in facts

    class EmptyWatcher:
        def get_status(self) -> dict[str, Any]:
            return {}

    class UnstartedStub(RuntimeStub):
        patch_watcher = EmptyWatcher()

    assert AdvisorDaemon._advisory_runtime_facts(UnstartedStub()) == {"overlay_patch": {}}

    class PausedKillSwitch:
        def is_paused(self) -> bool:
            return True

    class PausedStub(RuntimeStub):
        kill_switch = PausedKillSwitch()

    assert AdvisorDaemon._advisory_runtime_facts(PausedStub())["paused_writes"] is True


def test_antiguess_declarations_and_markdown_index_rule() -> None:
    for needle in (
        "文件路径",
        "数值门槛",
        "运行态结论",
        "日期",
        "事实源优先级",
        "聊天历史",
        "[待本地核实]",
        "docs/planning/*",
        "requirements.md",
    ):
        assert needle in REVIEW_SECURITY_DECLARATION

    remote_src = (PROJECT_ROOT / "daemon" / "remote_mcp.py").read_text(encoding="utf-8")
    for needle in (
        "numeric thresholds/budgets",
        "runtime statuses",
        "Source precedence",
        "fact_warnings",
        "STATUS_CONFLICT",
        "chat history",
    ):
        assert needle in remote_src

    git_src = (PROJECT_ROOT / "daemon" / "git_context.py").read_text(encoding="utf-8")
    assert "数值门槛/预算" in git_src
    assert "事实源优先级" in git_src
    assert "聊天历史" in git_src

    main_src = (PROJECT_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    assert "fact_warnings" in main_src
    assert "STATUS_CONFLICT" in main_src

    gem_prompt = (PROJECT_ROOT / "docs" / "GEMINI_GEM_PROMPT.md").read_text(encoding="utf-8")
    assert "数值阈值" in gem_prompt
    assert "事实源优先级" in gem_prompt
    assert "fact_warnings" in gem_prompt

    agents = (PROJECT_ROOT / "docs" / "AGENTS_TEMPLATE.md").read_text(encoding="utf-8")
    assert "全新会话/项目" in agents
    assert "02_FILE_INDEX.md" in agents
    assert "sync_planning_docs.py" in agents
    assert "AG_AUTO" in agents

    brief = (PROJECT_ROOT / "docs" / "planning" / "00_PROJECT_BRIEF.md").read_text(
        encoding="utf-8"
    )
    assert "数值阈值" in brief
    assert "fact_warnings" in brief

    phase = (PROJECT_ROOT / "docs" / "planning" / "01_CURRENT_PHASE.md").read_text(
        encoding="utf-8"
    )
    assert "数值阈值" in phase
    assert "fact_warnings" in phase
