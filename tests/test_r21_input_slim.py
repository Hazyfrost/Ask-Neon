"""R21 S2/output tests: diff/repo-map/log slimming, compact verdict, need_files pulls."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from daemon.loop_compact_verdict import (
    CompactReviewError,
    format_executor_feedback,
    map_compact_to_verdict,
    parse_compact_review,
    validate_need_files,
)
from daemon.loop_context_slim import (
    build_repo_map,
    estimate_tokens_mixed,
    filter_and_trim_diff,
    truncate_structured_log,
)


def test_r21_estimate_tokens_mixed_cjk_sensitive() -> None:
    assert estimate_tokens_mixed("") == 0
    assert estimate_tokens_mixed("你好") == 2
    assert estimate_tokens_mixed("abcdefg") == 2
    assert estimate_tokens_mixed("你好abcdefg") == 4
    assert estimate_tokens_mixed("a") == 1


def test_r21_filter_and_trim_diff_rules_and_degrade() -> None:
    raw = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        "--- a/package-lock.json\n+++ b/package-lock.json\n@@ -1 +1 @@\n-old\n+new\n"
        "diff --git a/dist/app.js b/dist/app.js\n"
        "--- a/dist/app.js\n+++ b/dist/app.js\n@@ -1 +1 @@\n-let a=1;\n+let a=2;\n"
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
        "diff --git a/ui/style.js b/ui/style.js\n"
        "--- a/ui/style.js\n+++ b/ui/style.js\n@@ -1,2 +1,2 @@\n"
        "-  const a = 1;\n+    const a = 1;\n"
        "diff --git a/daemon/mod.py b/daemon/mod.py\n"
        "--- a/daemon/mod.py\n+++ b/daemon/mod.py\n@@ -1,2 +1,2 @@\n"
        " def f():\n-    return 1\n+        return 1\n"
        "diff --git a/ui/main.js b/ui/main.js\n"
        "--- a/ui/main.js\n+++ b/ui/main.js\n@@ -1 +1 @@\n-const x = 1;\n+const x = 2;\n"
    )
    result = filter_and_trim_diff(raw, max_chars=8000)
    reasons = {item["path"]: item["reason"] for item in result.filtered_files}
    assert reasons["package-lock.json"] == "lockfile"
    assert reasons["dist/app.js"] == "generated"
    assert reasons["assets/logo.png"] == "binary"
    assert reasons["ui/style.js"] == "whitespace_only"
    assert "daemon/mod.py" in result.kept_files
    assert "ui/main.js" in result.kept_files
    assert result.truncated is False
    assert "return 1" in result.diff
    assert "const x = 2" in result.diff
    assert "package-lock" not in result.diff
    assert result.stats["filtered_count"] == 4

    oversized = filter_and_trim_diff(
        "diff --git a/ui/main.js b/ui/main.js\n"
        "--- a/ui/main.js\n+++ b/ui/main.js\n@@ -1 +1 @@\n"
        "-const x = 1;\n+const x = 2;\n",
        max_chars=48,
    )
    assert oversized.truncated is True
    assert oversized.stats["degraded_to_stat"] is True
    assert "diff_stat: truncated_to_stat" in oversized.diff
    assert len(oversized.diff) <= 48


def test_r21_build_repo_map_ast_regex_cache_and_path_guard(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text(
        "@decorator\nclass Service:\n"
        "    def handle(self, x: int) -> str:\n        SECRET_BODY = 'do-not-leak'\n        return str(x)\n"
        "async def fetch(url: str, timeout: int = 3) -> bytes:\n    return b''\n",
        encoding="utf-8",
    )
    (tmp_path / "app.js").write_text(
        "export async function loadUser(id) { return id; }\n"
        "export class Store { get(k) { return k; } }\n",
        encoding="utf-8",
    )
    (tmp_path / "schema.sql").write_text(
        "-- R21 schema\nCREATE TABLE items (id TEXT PRIMARY KEY);\nPRAGMA user_version = 10;\n",
        encoding="utf-8",
    )
    (tmp_path / "broken.py").write_text("def oops(:\n  pass\n", encoding="utf-8")
    cache: dict[str, dict] = {}

    def cache_get(key: str):
        return cache.get(key)

    def cache_put(key: str, extractor: str, skeleton: str) -> None:
        cache[key] = {"extractor": extractor, "skeleton_text": skeleton}

    first = build_repo_map(
        tmp_path,
        ["mod.py", "app.js", "schema.sql", "broken.py", "missing.py", "../escape.py"],
        cache_get,
        cache_put,
    )
    by_path = {item.path: item for item in first}
    py = by_path["mod.py"]
    assert py.extractor == "python_ast"
    assert "class Service:" in py.skeleton
    assert "def handle(self, x: int) -> str" in py.skeleton
    assert "async def fetch(url: str, timeout: int = 3) -> bytes" in py.skeleton
    assert "do-not-leak" not in py.skeleton
    assert by_path["app.js"].extractor == "js_regex"
    assert "function loadUser" in by_path["app.js"].skeleton
    assert by_path["schema.sql"].extractor == "sql_regex"
    assert "CREATE TABLE items" in by_path["schema.sql"].skeleton
    assert by_path["broken.py"].extractor == "python_regex_fallback"
    assert by_path["missing.py"].error == "FILE_NOT_FOUND"
    assert by_path["../escape.py"].error == "PATH_OUTSIDE_WORKSPACE"

    second = build_repo_map(tmp_path, ["mod.py"], cache_get, cache_put)
    assert second[0].cache_hit is True
    assert second[0].skeleton == py.skeleton


def test_r21_truncate_structured_log_nonzero_vs_zero() -> None:
    zero = truncate_structured_log("long successful output\n" * 100, 0)
    assert zero["passed"] is True
    assert zero["excerpt"] == "exit 0"
    assert zero["truncated"] is False

    raw_log = (
        "some noise\n"
        "FAILED tests/test_x.py::test_bad - AssertionError: Expected 1\n"
        "Traceback (most recent call last):\n"
        '  File "C:\\repo\\daemon\\app.py", line 42, in run\n'
        '  File "C:\\Python\\Lib\\site-packages\\pytest\\_pytest\\runner.py", line 10, in call\n'
        "AssertionError: Expected 1\nActual 2\n"
    )
    result = truncate_structured_log(raw_log, 1, max_chars=1800)
    assert result["passed"] is False
    assert "tests/test_x.py::test_bad" in result["failed_tests"]
    assert "AssertionError" in result["assertion_excerpt"]
    assert any("daemon\\app.py" in frame or "daemon/app.py" in frame for frame in result["stack_frames"])
    assert not any("pytest" in frame for frame in result["stack_frames"])
    assert len(result["excerpt"]) <= 1800
    assert result["estimated_tokens"] > 0

    long_result = truncate_structured_log(("AssertionError: " + "x" * 500 + "\n") * 50, 2, max_chars=300)
    assert long_result["truncated"] is True
    assert len(long_result["excerpt"]) <= 300


def test_r21_parse_compact_review_limits_mapping_and_feedback() -> None:
    payload = {
        "verdict": "REVISE",
        "blockers": [
            {"loc": f"a.py:{i}", "issue": f"issue {i}", "fix": f"fix {i}"} for i in range(8)
        ],
        "need_files": [
            {"path": f"file{i}.py", "start_line": 1, "end_line": 20, "reason": "check"}
            for i in range(5)
        ],
        "ledger_patch": {"open_issues": ["x"]},
        "rationale": "should be dropped for non-BLOCK",
    }
    parsed = parse_compact_review("```json\n" + json.dumps(payload) + "\n```")
    assert parsed.verdict == "REVISE"
    assert len(parsed.blockers) == 5
    assert len(parsed.need_files) == 3
    assert parsed.rationale == ""
    mapped = map_compact_to_verdict(parsed)
    assert mapped["verdict"] == "BLOCK"
    assert mapped["raw_verdict"] == "REVISE"
    assert mapped["loop_action"] == {"sub_action": "revise"}
    assert "REVISE" in mapped["summary_one_line"]
    assert "a.py:0" in mapped["advice_for_ag"]
    feedback = format_executor_feedback(parsed)
    assert feedback["verdict"] == "BLOCK"
    assert "REVISE" in feedback["feedback"]
    assert "a.py:0" in feedback["feedback"]
    assert feedback["archive_required"] is True

    block = parse_compact_review(
        json.dumps(
            {
                "verdict": "BLOCK",
                "blockers": [{"loc": "x.py:1", "issue": "bad", "fix": "fix"}],
                "rationale": "R" * 500 + "SECRET_RATIONALE_TAIL",
            }
        )
    )
    assert len(block.rationale) == 300
    block_feedback = format_executor_feedback(block)
    assert "SECRET_RATIONALE_TAIL" not in block_feedback["feedback"]

    pass_parsed = parse_compact_review('{"verdict":"PASS"}')
    pass_feedback = format_executor_feedback(pass_parsed)
    assert pass_feedback["feedback"] == "PASS"
    assert pass_feedback["archive_required"] is False

    warn = map_compact_to_verdict(parse_compact_review('{"verdict":"WARN","blockers":[]}'))
    assert warn["verdict"] == "WARN"
    assert warn["loop_action"] is None

    with pytest.raises(CompactReviewError) as exc_info:
        parse_compact_review("not json")
    assert exc_info.value.code == "COMPACT_PARSE_FAILED"
    with pytest.raises(CompactReviewError) as exc_info2:
        parse_compact_review('{"verdict":"MAYBE"}')
    assert exc_info2.value.code == "COMPACT_VERDICT_INVALID"


def test_r21_validate_need_files_limits_dedupe_permissions_and_redaction(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 401)) + "\n", encoding="utf-8"
    )
    (tmp_path / "denied.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=abc\n", encoding="utf-8")

    ok = validate_need_files(
        [{"path": "app.py", "start_line": 1, "end_line": 10, "reason": "inspect"}],
        tmp_path,
        [],
        gate_task_id="gate-1",
    )
    assert len(ok) == 1
    assert ok[0].accepted is True
    assert ok[0].status == "allowed"
    assert ok[0].lines_returned == 10
    assert "line_1 = 1" in ok[0].content
    assert len(ok[0].request_key) == 32

    duplicate = validate_need_files(
        [{"path": "app.py", "start_line": 1, "end_line": 10, "reason": "again"}],
        tmp_path,
        [ok[0].to_dict()],
        gate_task_id="gate-1",
    )
    assert duplicate[0].accepted is False
    assert duplicate[0].error == "DUPLICATE_REQUEST"

    span = validate_need_files(
        [{"path": "app.py", "start_line": 1, "end_line": 121, "reason": "too big"}],
        tmp_path,
        [],
    )
    assert span[0].error == "PULL_SPAN_EXCEEDED"

    traversal = validate_need_files(
        [{"path": "../outside.py", "start_line": 1, "end_line": 5, "reason": "escape"}],
        tmp_path,
        [],
    )
    assert traversal[0].error == "PULL_PATH_BLOCKED"

    sensitive = validate_need_files(
        [{"path": ".env", "start_line": 1, "end_line": 1, "reason": "secret"}],
        tmp_path,
        [],
    )
    assert sensitive[0].error == "PULL_PATH_SENSITIVE"

    denied = validate_need_files(
        [{"path": "denied.py", "start_line": 1, "end_line": 1, "reason": "no"}],
        tmp_path,
        [],
        permission_checker=lambda rel, path: False,
    )
    assert denied[0].error == "PULL_PERMISSION_DENIED"

    round_budget = validate_need_files(
        [
            {"path": "app.py", "start_line": 1, "end_line": 110, "reason": "a"},
            {"path": "app.py", "start_line": 111, "end_line": 220, "reason": "b"},
            {"path": "app.py", "start_line": 221, "end_line": 330, "reason": "c"},
        ],
        tmp_path,
        [],
        pull_round=1,
    )
    assert [d.accepted for d in round_budget] == [True, True, False]
    assert round_budget[2].error == "PULL_ROUND_LINE_BUDGET_EXCEEDED"

    rounds = validate_need_files(
        [{"path": "app.py", "start_line": 1, "end_line": 5, "reason": "third"}],
        tmp_path,
        [{"request_key": "old", "pull_round": 2}],
    )
    assert rounds[0].accepted is False
    assert rounds[0].error == "PULL_ROUND_LIMIT"
