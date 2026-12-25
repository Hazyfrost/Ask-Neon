"""Tests for R36 Ask-Neon context guard, handoff, tickets and progress resume."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.ask_neon import (  # noqa: E402
    DEBUG_MAX_CHARS,
    HandoffError,
    TicketValidationError,
    build_prompt,
    estimate_tokens,
    format_bridge_messages_handoff,
    handoff_raw_reply,
    parse_atomic_tickets,
    resume_from_progress,
    validate_plan_output,
    write_atomic_tickets,
    write_progress,
)

SECRET = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"


def _long_reply(prefix: str = "详细方案") -> str:
    body = prefix + "：这是完整的阶段规划、接口契约和执行步骤说明。" * 80
    return f"# 长回复\n\n{body}\n\nOPENAI_API_KEY={SECRET}\n"


def _make_ticket(
    num: int,
    slug: str,
    files: list[str],
    *,
    verify: str = "pytest tests/test_x.py",
    extra: str = "",
) -> str:
    return (
        f"## Ticket {num:02d}: {slug}\n"
        f"- order_id: {num:02d}-{slug}\n"
        f"- allowed_files: {', '.join(files)}\n"
        f"- verify: {verify}\n"
        f"- goal: 完成 {slug}\n"
        f"- contract: 接口契约与伪代码级改动意图\n"
        f"- steps:\n"
        f"  1. 修改目标文件\n"
        f"  2. 运行验收命令\n"
        f"{extra}"
    )


VALID_PLAN = _make_ticket(1, "alpha", ["a.py", "b.py"]) + "\n" + _make_ticket(2, "beta", ["c.py"])


def test_long_reply_is_file_backed_redacted_and_receipt_within_300_tokens(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    result = handoff_raw_reply(_long_reply(), workspace=ws, mode="plan")

    assert result["ok"] is True
    assert result["mode"] == "plan"
    assert result["plan_path"].startswith(".agent/plans/plan-")
    assert result["plan_path"].endswith(".md")
    assert result["receipt_tokens"] == estimate_tokens(result["receipt"]) <= 300
    assert estimate_tokens(json.dumps(result, ensure_ascii=False)) <= 300
    assert "full_text" not in result
    assert result["plan_path"] in result["receipt"] or result["plan_path"] in json.dumps(result, ensure_ascii=False)

    plan_file = ws / result["plan_path"]
    assert plan_file.is_file()
    content = plan_file.read_text(encoding="utf-8")
    assert hashlib.sha256(content.encode("utf-8")).hexdigest() == result["sha256"]
    assert result["bytes"] == len(content.encode("utf-8"))
    assert content.startswith("---\n")
    for meta_line in ("mode: plan", "model: Neon", "thinking: High", "created_at:", "source: ask_neon"):
        assert meta_line in content
    assert SECRET not in content
    assert "[REDACTED:" in content
    assert "完整的阶段规划" in content


def test_explicit_full_flag_inlines_redacted_text_only_when_requested(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    result = handoff_raw_reply(_long_reply(), workspace=ws, mode="review", full=True)

    assert "full_text" in result
    assert SECRET not in result["full_text"]
    assert "完整的阶段规划" in result["full_text"]
    assert result["plan_path"].endswith(".md")
    assert (ws / result["plan_path"]).is_file()


def test_topic_overwrite_uses_expected_sha256_optimistic_lock(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    first = handoff_raw_reply(_long_reply("v1"), workspace=ws, topic="Wave 1 Plan")
    target = ws / ".agent" / "plans" / "plan-wave-1-plan.md"
    assert first["plan_path"] == ".agent/plans/plan-wave-1-plan.md"
    assert target.is_file()
    original_bytes = target.read_bytes()

    with pytest.raises(HandoffError) as missing_lock:
        handoff_raw_reply(_long_reply("v2"), workspace=ws, topic="Wave 1 Plan")
    assert missing_lock.value.code == "CONFLICT"
    assert missing_lock.value.details["current_sha256"] == first["sha256"]
    assert target.read_bytes() == original_bytes

    with pytest.raises(HandoffError) as wrong_lock:
        handoff_raw_reply(
            _long_reply("v2"),
            workspace=ws,
            topic="Wave 1 Plan",
            expected_sha256="f" * 64,
        )
    assert wrong_lock.value.code == "CONFLICT"
    assert wrong_lock.value.details["current_sha256"] == first["sha256"]
    assert target.read_bytes() == original_bytes

    second = handoff_raw_reply(
        _long_reply("v2"),
        workspace=ws,
        topic="Wave 1 Plan",
        expected_sha256=first["sha256"],
    )
    assert second["plan_path"] == first["plan_path"]
    assert second["sha256"] != first["sha256"]
    assert target.read_bytes() != original_bytes
    assert SECRET not in target.read_text(encoding="utf-8")

    with pytest.raises(HandoffError) as absent_conflict:
        handoff_raw_reply(
            _long_reply("v3"),
            workspace=ws,
            topic="brand-new",
            expected_sha256="a" * 64,
        )
    assert absent_conflict.value.code == "CONFLICT"
    assert absent_conflict.value.details["current_sha256"] == ""

    with pytest.raises(HandoffError) as invalid_topic:
        handoff_raw_reply("x " * 100, workspace=ws, topic="!!!")
    assert invalid_topic.value.code == "INVALID_TOPIC"


def test_path_safety_rejects_traversal_escape_extension_and_symlink(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(HandoffError) as traversal:
        handoff_raw_reply(_long_reply(), workspace=ws, plan_path="../escape.md")
    assert traversal.value.code == "PATH_TRAVERSAL"

    with pytest.raises(HandoffError) as escape:
        handoff_raw_reply(_long_reply(), workspace=ws, plan_path=str(tmp_path / "outside.md"))
    assert escape.value.code == "PATH_ESCAPE"

    with pytest.raises(HandoffError) as extension:
        handoff_raw_reply(_long_reply(), workspace=ws, plan_path=".agent/plans/notes.txt")
    assert extension.value.code == "INVALID_PLAN_PATH"

    plans_dir = ws / ".agent" / "plans"
    plans_dir.mkdir(parents=True)
    real_target = ws / "real.md"
    real_target.write_text("# real\n", encoding="utf-8")
    link = plans_dir / "link.md"
    try:
        os.symlink(real_target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not available on this platform")
    with pytest.raises(HandoffError) as symlink:
        handoff_raw_reply(_long_reply(), workspace=ws, plan_path=".agent/plans/link.md")
    assert symlink.value.code in {"SYMLINK_REJECTED", "PATH_ESCAPE"}


def test_atomic_ticket_parser_validation_and_writer(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    parsed = parse_atomic_tickets(VALID_PLAN)
    assert [t["order_id"] for t in parsed] == ["01-alpha", "02-beta"]
    assert parsed[0]["allowed_files"] == ["a.py", "b.py"]
    assert parsed[0]["verify_cmd"] == "pytest tests/test_x.py"
    assert parsed[1]["allowed_files"] == ["c.py"]

    ok = validate_plan_output(VALID_PLAN, tickets=parsed, complex_hint=True)
    assert ok["ok"] is True
    assert ok["complex"] is True
    assert ok["ticket_count"] == 2
    assert ok["errors"] == []
    assert ok["warnings"] == []

    written = write_atomic_tickets(VALID_PLAN, ws, tickets=parsed, validate=True, complex_hint=True)
    assert written == [".agent/tasks/01-alpha.md", ".agent/tasks/02-beta.md"]
    assert (ws / written[0]).is_file()
    assert (ws / written[1]).is_file()
    assert "## Ticket 01: alpha" in (ws / written[0]).read_text(encoding="utf-8")
    assert "## Ticket 02: beta" in (ws / written[1]).read_text(encoding="utf-8")

    # Complex plan cannot stay monolithic.
    single = _make_ticket(1, "monolith", ["a.py"])
    monolith = validate_plan_output(single, complex_hint=True)
    assert monolith["ok"] is False
    assert "MONOLITHIC_PLAN_REQUIRES_SPLIT" in {e["code"] for e in monolith["errors"]}
    with pytest.raises(TicketValidationError):
        write_atomic_tickets(single, ws, validate=True, complex_hint=True)

    # 1-3 files per ticket.
    too_many = validate_plan_output(
        _make_ticket(1, "too-many", ["a.py", "b.py", "c.py", "d.py"]), complex_hint=False
    )
    assert "TOO_MANY_FILES" in {e["code"] for e in too_many["errors"]}

    # Explicit executable verify command required.
    no_verify = validate_plan_output(_make_ticket(1, "no-verify", ["a.py"], verify=""), complex_hint=False)
    assert "MISSING_VERIFY_COMMAND" in {e["code"] for e in no_verify["errors"]}

    # No missing tickets.
    none_plan = validate_plan_output("只是一段说明，没有原子工单。", complex_hint=False)
    assert "MISSING_ATOMIC_TICKETS" in {e["code"] for e in none_plan["errors"]}

    # Unmodified source dumps (>30 fenced lines) are rejected.
    code = "\n".join(f"print({i})" for i in range(35))
    dump = _make_ticket(1, "dump", ["a.py"], extra=f"```python\n{code}\n```\n")
    dump_validation = validate_plan_output(dump, complex_hint=False)
    assert "UNMODIFIED_SOURCE_DUMP" in {e["code"] for e in dump_validation["errors"]}
    assert "UNMODIFIED_SOURCE_DUMP" in {e["code"] for e in validate_plan_output(dump, complex_hint=False)["errors"]}

    # Long A/B/C option comparisons and basic concept sections are rejected.
    option_plan = VALID_PLAN + "\n## 方案 A：方案一\n## 方案 B：方案二\n## 方案 C：方案三\n"
    option_validation = validate_plan_output(option_plan, complex_hint=True)
    assert "LONG_OPTION_COMPARISON" in {e["code"] for e in option_validation["errors"]}
    concept_plan = VALID_PLAN + "\n## 基础概念\n这里解释基础概念。\n"
    concept_validation = validate_plan_output(concept_plan, complex_hint=True)
    assert "BASIC_CONCEPT_EXPLANATION" in {e["code"] for e in concept_validation["errors"]}


def test_handoff_plan_writes_tickets_and_strict_mode_rejects_monolith(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    result = handoff_raw_reply(VALID_PLAN, workspace=ws, mode="plan", complex_hint=True)
    assert result["ok"] is True
    assert result["receipt_tokens"] <= 300
    assert estimate_tokens(json.dumps(result, ensure_ascii=False)) <= 300
    assert not result.get("ticket_error")
    assert (ws / ".agent/tasks/01-alpha.md").is_file()
    assert (ws / ".agent/tasks/02-beta.md").is_file()

    single = _make_ticket(1, "monolith", ["a.py"])
    non_strict = handoff_raw_reply(single, workspace=ws, mode="plan", complex_hint=True)
    assert non_strict["ticket_error"] == "MONOLITHIC_PLAN_REQUIRES_SPLIT"
    assert not (ws / ".agent/tasks/01-monolith.md").exists()

    with pytest.raises(TicketValidationError) as strict:
        handoff_raw_reply(single, workspace=ws, mode="plan", complex_hint=True, strict_tickets=True)
    assert strict.value.code == "INVALID_ATOMIC_TICKETS"
    assert "MONOLITHIC_PLAN_REQUIRES_SPLIT" in {e["code"] for e in strict.value.to_dict()["details"]["errors"]}


def test_plan_debug_review_prompts_and_debug_output_limits(tmp_path):
    plan_prompt = build_prompt("plan", "实现 R38", context="上下文")
    assert "规划态（plan）" in plan_prompt
    assert "原子工单" in plan_prompt
    assert "1–3 个文件" in plan_prompt
    assert "## Ticket 01" in plan_prompt
    assert "allowed_files" in plan_prompt and "verify" in plan_prompt

    debug_prompt = build_prompt("debug", "定位除零", error="Traceback: ZeroDivisionError", snippet="def f(): 1/0")
    assert "排障态（debug）" in debug_prompt
    assert "不超过 300 字" in debug_prompt
    assert "禁止重新规划架构" in debug_prompt
    assert "禁止重构无关代码" in debug_prompt
    assert "Unified Diff" in debug_prompt
    assert "Traceback: ZeroDivisionError" in debug_prompt and "def f(): 1/0" in debug_prompt

    review_prompt = build_prompt("review", "审阅 R38")
    assert "审阅态（review）" in review_prompt
    assert "不重新规划架构" in review_prompt

    with pytest.raises(HandoffError) as bad_mode:
        build_prompt("unknown", "x")
    assert bad_mode.value.code == "INVALID_MODE"
    assert build_prompt("debug", "x", error="").strip()

    ws = tmp_path / "ws"
    ws.mkdir()
    raw = _long_reply("排障回复")
    result = handoff_raw_reply(raw, workspace=ws, mode="debug")
    assert result["ok"] is True and result["mode"] == "debug"
    assert len(result["output"]) <= DEBUG_MAX_CHARS == 300
    assert result["debug_chars"] == len(result["output"])
    assert result["receipt_tokens"] <= 300
    assert estimate_tokens(json.dumps(result, ensure_ascii=False)) <= 300
    assert SECRET not in result["output"]
    saved = (ws / result["plan_path"]).read_text(encoding="utf-8")
    assert "完整的阶段规划" in saved and SECRET not in saved


def test_build_prompt_auto_loads_redacted_project_context(tmp_path):
    ws = tmp_path / "ws"
    planning = ws / "docs" / "planning"
    planning.mkdir(parents=True)
    (planning / "00_PROJECT_BRIEF.md").write_text(
        f"# Brief\nUNIQUE_BRIEF_MARKER\nOPENAI_API_KEY={SECRET}\n", encoding="utf-8"
    )
    (planning / "01_CURRENT_PHASE.md").write_text(
        "# Phase\nUNIQUE_PHASE_MARKER\n", encoding="utf-8"
    )
    (planning / "02_FILE_INDEX.md").write_text(
        "# Files\nUNIQUE_INDEX_MARKER\n", encoding="utf-8"
    )

    prompt = build_prompt("plan", "检查项目", context="CALLER_CTX", workspace=ws)
    assert "CALLER_CTX" in prompt
    assert "项目事实基座（自动读取）" in prompt
    assert "00_PROJECT_BRIEF.md" in prompt
    assert "UNIQUE_BRIEF_MARKER" in prompt
    assert "UNIQUE_PHASE_MARKER" in prompt
    assert "UNIQUE_INDEX_MARKER" in prompt
    assert SECRET not in prompt

    debug = build_prompt("debug", "排查", error="E", snippet="s", workspace=ws)
    assert "UNIQUE_BRIEF_MARKER" in debug and SECRET not in debug

    disabled = build_prompt("plan", "检查项目", workspace=ws, include_project_context=False)
    assert "UNIQUE_BRIEF_MARKER" not in disabled

    bounded = build_prompt("plan", "检查项目", workspace=ws, max_project_context_chars=80)
    assert len(bounded) < len(prompt)

    empty = tmp_path / "empty"
    empty.mkdir()
    assert build_prompt("plan", "x", workspace=empty) == build_prompt("plan", "x")


def test_progress_file_and_lossless_resume_packet(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    missing = resume_from_progress(ws)
    assert missing["ok"] is False and missing["error"] == "PROGRESS_NOT_FOUND"

    written = write_atomic_tickets(VALID_PLAN, ws)
    next_ticket = written[1]

    first = write_progress(
        ws,
        goal="R38 插件管理台",
        ticket_id="01-alpha",
        status="in_progress",
        changed_files=["daemon/a.py", "tests/test_x.py"],
        commit="abc1234",
        verify_cmd="pytest tests/test_x.py",
        verify_result="passed",
        blockers="无",
        next_ticket=next_ticket,
    )
    assert first["ok"] is True
    assert first["path"] == ".agent/progress.md"
    assert 5 <= first["lines"] <= 10
    progress_text = (ws / ".agent" / "progress.md").read_text(encoding="utf-8")
    for expected in (
        "R38 插件管理台",
        "01-alpha",
        "in_progress",
        "daemon/a.py",
        "abc1234",
        "pytest tests/test_x.py",
        "passed",
        "无",
        next_ticket,
    ):
        assert expected in progress_text

    # Partial updates retain the rest of the state.
    second = write_progress(ws, status="done", verify_result="passed(2)")
    assert second["state"]["goal"] == "R38 插件管理台"
    assert second["state"]["ticket_id"] == "01-alpha"
    assert second["state"]["status"] == "done"
    assert second["state"]["verify"] == "pytest tests/test_x.py -> passed(2)"
    assert second["state"]["next_ticket"] == next_ticket

    # A fresh session only needs progress.md + the next ticket.
    resume = resume_from_progress(ws)
    assert resume["ok"] is True
    assert resume["progress_path"] == ".agent/progress.md"
    assert resume["next_ticket_path"] == next_ticket
    assert resume["next_ticket_exists"] is True
    assert "## Ticket 02: beta" in resume["next_ticket_content"]
    assert "R38 插件管理台" in resume["progress_text"]
    assert "=== progress.md ===" in resume["resume_prompt"]
    assert "PASS/FAIL" in resume["resume_prompt"]
    assert next_ticket in resume["resume_prompt"]
    assert "## Ticket 02: beta" in resume["resume_prompt"]


def test_bridge_messages_handoff_truncates_only_long_answers_and_supports_bypass(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    long_text = _long_reply("桥接方案").strip()
    result = {
        "ok": True,
        "messages": [
            {"role": "user", "kind": "chat", "text": "请给方案"},
            {"role": "gemini", "kind": "answer", "text": "短回复"},
            {"role": "gemini", "kind": "chat", "text": long_text, "turn_id": "t1"},
            {"role": "gemini", "kind": "thinking", "text": long_text},
            {"role": "assistant", "kind": "answer", "text": long_text + "\n第二份"},
        ],
    }
    out = format_bridge_messages_handoff(
        result, workspace=ws, payload={"advisor_session_id": "adv1"}
    )
    assert out["handoff_applied"] is True
    assert out["handoff_count"] == 2
    msgs = out["messages"]
    assert msgs[0] == result["messages"][0]
    assert msgs[1] == result["messages"][1]
    assert msgs[3] == result["messages"][3]
    for idx in (2, 4):
        item = msgs[idx]
        assert item["handoff_applied"] is True
        assert item["handoff"]["plan_path"].startswith(".agent/plans/plan-")
        assert item["handoff"]["receipt_tokens"] <= 300
        assert estimate_tokens(item["text"]) <= 300
        saved = ws / item["handoff"]["plan_path"]
        assert saved.is_file()
        assert hashlib.sha256(saved.read_bytes()).hexdigest() == item["handoff"]["sha256"]

    explicit_full = format_bridge_messages_handoff(result, workspace=ws, params={"full": True})
    assert "handoff_applied" not in explicit_full
    assert explicit_full["messages"][2]["text"] == long_text
    disabled = format_bridge_messages_handoff(result, workspace=ws, params={"handoff": False})
    assert "handoff_applied" not in disabled

    single = {"ok": True, "messages": [{"role": "gemini", "kind": "answer", "text": long_text}]}
    custom = format_bridge_messages_handoff(
        single, workspace=ws, params={"plan_path": ".agent/plans/custom.md"}
    )
    assert custom["handoff_applied"] is True
    assert custom["messages"][0]["handoff"]["plan_path"] == ".agent/plans/custom.md"
    assert (ws / ".agent/plans/custom.md").is_file()


def test_mcp_bridge_advisor_control_applies_handoff_and_resolves_session_workspace(tmp_path, monkeypatch):
    from mcp_bridge import server as bridge

    ws = tmp_path / "ws"
    ws.mkdir()
    long_text = _long_reply("桥接长回答").strip()
    calls: list[tuple[str, dict]] = []

    def fake_safe_call(endpoint: str, payload: dict):
        calls.append((endpoint, payload))
        if payload.get("action") == "session_state":
            return {"ok": True, "session": {"workspace_path": str(ws)}}
        return {
            "ok": True,
            "advisor_session_id": "adv1",
            "messages": [{"role": "gemini", "kind": "answer", "text": long_text}],
        }

    monkeypatch.setattr(bridge, "_safe_call", fake_safe_call)
    out = bridge.advisor_control(
        action="messages",
        category="auto",
        params={},
        advisor_session_id="adv1",
    )
    assert calls[0][1]["action"] == "messages"
    assert any(payload.get("action") == "session_state" for _, payload in calls[1:])
    assert out["handoff_applied"] is True
    path = ws / out["messages"][0]["handoff"]["plan_path"]
    assert path.is_file()
    assert path.read_text(encoding="utf-8").find("[REDACTED:") >= 0

    full_calls: list[dict] = []

    def fake_full(endpoint: str, payload: dict):
        full_calls.append(payload)
        return {"ok": True, "messages": [{"role": "gemini", "kind": "answer", "text": long_text}]}

    monkeypatch.setattr(bridge, "_safe_call", fake_full)
    raw_out = bridge.advisor_control(
        action="messages",
        params={"full": True},
        advisor_session_id="adv1",
        workspace_path=str(ws),
    )
    assert "handoff_applied" not in raw_out
    assert raw_out["messages"][0]["text"] == long_text

    def fake_other(endpoint: str, payload: dict):
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(bridge, "_safe_call", fake_other)
    assert bridge.advisor_control(action="status")["status"] == "ok"


def _load_ask_neon_cli():
    path = PROJECT_ROOT / "scripts" / "ask_neon.py"
    spec = importlib.util.spec_from_file_location("ask_neon_cli_r36", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_prompt_handoff_tickets_progress_resume_and_run(tmp_path, capsys, monkeypatch):
    cli = _load_ask_neon_cli()
    ws = tmp_path / "ws"
    ws.mkdir()

    assert cli.main(["prompt", "--mode", "debug", "--error", "Traceback: boom", "--snippet", "x=1/0"]) == 0
    prompt_out = capsys.readouterr().out
    assert "排障态（debug）" in prompt_out and "Traceback: boom" in prompt_out

    ctx_ws = tmp_path / "ws_ctx"
    planning = ctx_ws / "docs" / "planning"
    planning.mkdir(parents=True)
    (planning / "00_PROJECT_BRIEF.md").write_text(
        "# Brief\nCLI_CTX_MARKER\n", encoding="utf-8"
    )
    assert cli.main(
        ["prompt", "--mode", "plan", "--workspace", str(ctx_ws), "--task", "检查"]
    ) == 0
    assert "CLI_CTX_MARKER" in capsys.readouterr().out
    assert cli.main(
        [
            "prompt",
            "--mode",
            "plan",
            "--workspace",
            str(ctx_ws),
            "--task",
            "检查",
            "--no-project-context",
        ]
    ) == 0
    assert "CLI_CTX_MARKER" not in capsys.readouterr().out
    assert cli.main(
        ["run", "--mode", "plan", "--workspace", str(ctx_ws), "--task", "检查", "--print-prompt"]
    ) == 0
    preview = json.loads(capsys.readouterr().out)
    assert "CLI_CTX_MARKER" in preview["prompt"]

    long_text = "规划正文 " + "内容" * 300
    assert cli.main(
        ["handoff", "--mode", "plan", "--workspace", str(ws), "--topic", "cli-topic", "--text", long_text]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["plan_path"] == ".agent/plans/plan-cli-topic.md"
    assert (ws / first["plan_path"]).is_file()
    assert estimate_tokens(json.dumps(first, ensure_ascii=False)) <= 300

    assert cli.main(
        [
            "handoff",
            "--workspace",
            str(ws),
            "--topic",
            "cli-topic",
            "--text",
            "retry " * 80,
            "--expected-sha256",
            "0" * 64,
        ]
    ) == 2
    conflict = json.loads(capsys.readouterr().out)
    assert conflict["error"] == "CONFLICT"
    assert conflict["details"]["current_sha256"] == first["sha256"]
    assert cli.main(
        [
            "handoff",
            "--workspace",
            str(ws),
            "--topic",
            "cli-topic",
            "--text",
            "updated " * 80,
            "--expected-sha256",
            first["sha256"],
        ]
    ) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["sha256"] != first["sha256"]

    plan_file = ws / "plan.md"
    plan_file.write_text(VALID_PLAN, encoding="utf-8")
    assert cli.main(["tickets", str(plan_file), "--workspace", str(ws)]) == 0
    tickets_out = json.loads(capsys.readouterr().out)
    assert tickets_out["ok"] is True
    assert tickets_out["written"] == [".agent/tasks/01-alpha.md", ".agent/tasks/02-beta.md"]
    assert (ws / ".agent/tasks/02-beta.md").is_file()

    assert cli.main(["lint", str(ws / ".agent/tasks/01-alpha.md"), "--simple"]) == 0
    lint_out = json.loads(capsys.readouterr().out)
    assert lint_out["ok"] is True

    assert cli.main(
        [
            "progress",
            "--workspace",
            str(ws),
            "--goal",
            "R38",
            "--ticket-id",
            "01-alpha",
            "--status",
            "in_progress",
            "--changed-files",
            "a.py,b.py",
            "--verify-cmd",
            "pytest tests/test_x.py",
            "--verify-result",
            "passed",
            "--next-ticket",
            ".agent/tasks/02-beta.md",
        ]
    ) == 0
    progress_out = json.loads(capsys.readouterr().out)
    assert progress_out["ok"] is True and 5 <= progress_out["lines"] <= 10
    assert cli.main(["resume", "--workspace", str(ws), "--json"]) == 0
    resume_out = json.loads(capsys.readouterr().out)
    assert resume_out["ok"] is True
    assert resume_out["next_ticket_path"] == ".agent/tasks/02-beta.md"
    assert resume_out["next_ticket_exists"] is True
    assert "=== progress.md ===" in resume_out["resume_prompt"]

    runner = tmp_path / "runner.py"
    runner.write_text("import sys\nsys.stdout.write('root cause: zero division\\nminimal fix: guard zero\\n')\n", encoding="utf-8")
    runner_cmd = f'"{sys.executable}" "{runner}"'
    assert cli.main(
        [
            "run",
            "--mode",
            "debug",
            "--workspace",
            str(ws),
            "--task",
            "fix zero division",
            "--error",
            "ZeroDivisionError",
            "--runner-cmd",
            runner_cmd,
            "--topic",
            "debug-cli",
        ]
    ) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["mode"] == "debug"
    assert len(run_out["output"]) <= 300
    assert run_out["plan_path"] == ".agent/plans/plan-debug-cli.md"
    assert (ws / run_out["plan_path"]).is_file()

    monkeypatch.delenv("ASK_NEON_CMD", raising=False)
    assert cli.main(["run", "--mode", "plan", "--workspace", str(ws), "--task", "t"]) == 2
    no_runner = json.loads(capsys.readouterr().out)
    assert no_runner["error"] == "RUNNER_NOT_CONFIGURED"
