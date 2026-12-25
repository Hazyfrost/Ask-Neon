"""R40 tests: generic planning indexer (init/check/refresh/conflict/freshness)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from daemon.planning_indexer import (
    CURRENT_PHASE_REL,
    FILE_INDEX_REL,
    PROJECT_BRIEF_REL,
    PlanningIndexError,
    planning_freshness,
    sync_planning_docs,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_py_js_project(root: Path) -> None:
    _write(root / "pyproject.toml", "[project]\nname='demo'\n")
    _write(root / "package.json", json.dumps({"name": "demo-web", "main": "web/index.js"}))
    _write(
        root / "app.py",
        '"""Demo service entry."""\n\nclass Service:\n    pass\n\ndef run():\n    pass\n',
    )
    _write(root / "routes.py", 'def handler():\n    return 1\n')
    _write(
        root / "web" / "index.js",
        "// Web entry\nexport function bootstrap() {}\nexport class Panel {}\n",
    )
    _write(root / "unannotated.binlike.txt", "plain text no comments\n")


def _make_android_project(root: Path) -> None:
    _write(root / "settings.gradle", "include ':app'\n")
    _write(root / "build.gradle", "plugins {}\n")
    _write(root / "app" / "src" / "main" / "AndroidManifest.xml", "<manifest />\n")
    _write(
        root / "app" / "src" / "main" / "java" / "com" / "example" / "MainActivity.java",
        "package com.example;\n// Activity entry\npublic class MainActivity {\n  public void onCreate() {}\n}\n",
    )
    _write(root / "app" / "src" / "main" / "java" / "com" / "example" / "Bridge.kt", "class Bridge {\n  fun sync() {}\n}\n")


def test_r40_init_generates_three_docs_and_is_idempotent(tmp_path: Path) -> None:
    ws = tmp_path / "pyjs"
    _make_py_js_project(ws)
    check0 = sync_planning_docs(ws, mode="check")
    assert check0["stale"] is True
    assert set(check0["missing_docs"]) == {PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL}

    init1 = sync_planning_docs(ws, mode="init")
    assert init1["stale"] is False
    assert set(init1["updated"]) == {PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL}
    index1 = (ws / FILE_INDEX_REL).read_text(encoding="utf-8")
    assert "AG_AUTO:START" in index1
    assert "app.py" in index1
    assert "POST" not in index1
    brief = (ws / PROJECT_BRIEF_REL).read_text(encoding="utf-8")
    assert "Python" in brief and "Node/JavaScript" in brief
    # no absolute path leakage
    assert str(ws) not in index1 and str(ws) not in brief

    # init must not overwrite existing docs
    _write(ws / "manual_note.txt", "hello")
    init2 = sync_planning_docs(ws, mode="init")
    assert init2["updated"] == []
    assert (ws / FILE_INDEX_REL).read_text(encoding="utf-8") == index1
    assert (ws / "manual_note.txt").read_text(encoding="utf-8") == "hello"


def test_r40_refresh_preserves_manual_text_and_roles(tmp_path: Path) -> None:
    ws = tmp_path / "pyjs"
    _make_py_js_project(ws)
    sync_planning_docs(ws, mode="init")
    index_path = ws / FILE_INDEX_REL
    original = index_path.read_text(encoding="utf-8")
    marked = original.replace(
        "## 自动维护文件索引（AG_AUTO）",
        "## 人工备注\n\n人工红线：不得编造文件。\n\n## 自动维护文件索引（AG_AUTO）",
    )
    auto_row_old = next(line for line in marked.splitlines() if line.startswith("| `app.py` |"))
    manual_row = "| `app.py` | 人工指定的核心服务入口，负责启动与调度。 | run, Service | 根目录 |"
    marked = marked.replace(auto_row_old, manual_row, 1)
    _write(index_path, marked)
    _write(ws / "new_module.py", '"""New module doc."""\n\ndef helper():\n    pass\n')
    _write(ws / "empty_file.txt", "no docstring\n")

    refreshed = sync_planning_docs(ws, mode="refresh")
    assert refreshed["stale"] is False
    assert FILE_INDEX_REL in refreshed["updated"]
    new_text = index_path.read_text(encoding="utf-8")
    assert "人工红线：不得编造文件。" in new_text
    assert "人工指定的核心服务入口，负责启动与调度。" in new_text
    assert "new_module.py" in new_text
    assert "empty_file.txt" in refreshed["unannotated_new_files"]
    assert refreshed["preserved_manual_roles"] >= 1
    assert "AG_AUTO:START" in new_text
    # manual brief/phase text outside auto fences stays byte-identical
    brief_path = ws / PROJECT_BRIEF_REL
    brief_path.write_text(
        brief_path.read_text(encoding="utf-8").replace(
            "# 00 项目简介（PROJECT BRIEF）",
            "# 00 项目简介（PROJECT BRIEF）\n\n人工简介：保留这一行。",
        ),
        encoding="utf-8",
    )
    brief_before = brief_path.read_text(encoding="utf-8")
    sync_planning_docs(ws, mode="refresh")
    assert brief_path.read_text(encoding="utf-8") == brief_before


def test_r40_excludes_secrets_symlinks_and_binaries(tmp_path: Path) -> None:
    ws = tmp_path / "safe"
    _write(ws / "main.py", '"""Main."""\n')
    _write(ws / ".env", "API_KEY=super-secret\n")
    _write(ws / "config" / ".env.local", "TOKEN=abc\n")
    _write(ws / "credentials.json", '{"token":"secret"}')
    _write(ws / "server.pem", "-----BEGIN PRIVATE KEY-----")
    _write(ws / "blob.bin", "\x00\x01\x02binary")
    _write(ws / "notes.md", "# Notes\n")
    outside = tmp_path / "outside.txt"
    _write(outside, "outside secret")
    link = ws / "escape.txt"
    try:
        os.symlink(outside, link)
        has_link = True
    except OSError:
        has_link = False
    check = sync_planning_docs(ws, mode="refresh")
    index_text = (ws / FILE_INDEX_REL).read_text(encoding="utf-8")
    assert "main.py" in index_text and "notes.md" in index_text
    assert ".env" not in index_text
    assert "credentials.json" not in index_text
    assert "server.pem" not in index_text
    assert "blob.bin" not in index_text
    assert check["skipped_sensitive"] >= 4
    assert check["skipped_binary"] >= 1
    if has_link:
        assert "escape.txt" not in index_text
        assert check["skipped_symlinks"] >= 1


def test_r40_android_non_git_and_freshness(tmp_path: Path) -> None:
    ws = tmp_path / "android"
    _make_android_project(ws)
    assert not (ws / ".git").exists()
    fresh = planning_freshness(ws)
    assert fresh["stale"] is True and len(fresh["missing_docs"]) == 3
    res = sync_planning_docs(ws, mode="init")
    assert res["stale"] is False
    assert "Android" in res["detected_stacks"] or "Gradle" in res["detected_stacks"]
    fresh2 = planning_freshness(ws)
    assert fresh2["stale"] is False
    assert fresh2["index_fingerprint"] == fresh2["current_fingerprint"]
    _write(ws / "new.kt", "class NewThing {}\n")
    assert planning_freshness(ws)["stale"] is True
    assert sync_planning_docs(ws, mode="refresh")["stale"] is False


def test_r40_conflict_and_invalid_mode(tmp_path: Path) -> None:
    ws = tmp_path / "conflict"
    _make_py_js_project(ws)
    sync_planning_docs(ws, mode="init")
    with pytest.raises(PlanningIndexError) as exc_info:
        sync_planning_docs(ws, mode="refresh", expected_sha256="sha256:" + "0" * 64)
    assert exc_info.value.code == "PLANNING_DOC_CONFLICT"
    assert exc_info.value.status_code == 409
    raw_sha = hashlib.sha256((ws / FILE_INDEX_REL).read_bytes()).hexdigest()
    accepted = sync_planning_docs(ws, mode="refresh", expected_sha256=raw_sha)
    assert accepted["stale"] is False
    with pytest.raises(PlanningIndexError) as raw_bad:
        sync_planning_docs(ws, mode="refresh", expected_sha256="0" * 64)
    assert raw_bad.value.code == "PLANNING_DOC_CONFLICT"
    with pytest.raises(PlanningIndexError) as bad_mode:
        sync_planning_docs(ws, mode="bogus")
    assert bad_mode.value.code == "INVALID_REQUEST"


def test_r40_legacy_docs_append_blocks_preserve_manual_bytes_and_idempotent(tmp_path: Path) -> None:
    ws = tmp_path / "legacy"
    _make_py_js_project(ws)
    brief_bytes = (
        "# Legacy Brief\r\n\r\nAPI_KEY=manual-secret-value-123456\r\n红线：不得编造。\r\n"
    ).encode("utf-8")
    phase_bytes = "# Legacy Phase\r\n\r\n阶段目标：保持原样\r\n".encode("utf-8")
    index_bytes = (
        "# Legacy Index\r\n\r\nAPI_KEY=manual-secret-value-123456\r\n"
        "| 准确相对路径 | 基本作用（1句话） | 关键导出符号/路由 | 所属模块 |\r\n"
        "| --- | --- | --- | --- |\r\n"
        "| `app.py` | 人工角色：核心入口 | — | 根目录 |\r\n"
    ).encode("utf-8")
    (ws / PROJECT_BRIEF_REL).parent.mkdir(parents=True, exist_ok=True)
    (ws / PROJECT_BRIEF_REL).write_bytes(brief_bytes)
    (ws / CURRENT_PHASE_REL).write_bytes(phase_bytes)
    (ws / FILE_INDEX_REL).write_bytes(index_bytes)

    check0 = sync_planning_docs(ws, mode="check")
    assert check0["stale"] is True
    assert check0["missing_docs"] == []
    assert set(check0["stale_docs"]) == {PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL}

    init = sync_planning_docs(ws, mode="init")
    assert init["updated"] == []
    assert init["stale"] is True
    assert (ws / PROJECT_BRIEF_REL).read_bytes() == brief_bytes
    assert (ws / CURRENT_PHASE_REL).read_bytes() == phase_bytes
    assert (ws / FILE_INDEX_REL).read_bytes() == index_bytes

    refresh = sync_planning_docs(ws, mode="refresh")
    assert refresh["stale"] is False
    assert set(refresh["updated"]) == {PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL}
    assert refresh["preserved_manual_roles"] >= 1
    rb = (ws / PROJECT_BRIEF_REL).read_bytes()
    rp = (ws / CURRENT_PHASE_REL).read_bytes()
    ri = (ws / FILE_INDEX_REL).read_bytes()
    assert rb.startswith(brief_bytes) and rp.startswith(phase_bytes) and ri.startswith(index_bytes)
    assert "API_KEY=manual-secret-value-123456" in rb.decode("utf-8")
    assert "API_KEY=manual-secret-value-123456" in ri.decode("utf-8")
    assert "AG_AUTO:START" in rb.decode("utf-8") and "AG_AUTO:START" in rp.decode("utf-8")
    assert "人工角色：核心入口" in ri.decode("utf-8")
    assert planning_freshness(ws)["stale"] is False

    snapshots = {
        rel: (ws / rel).read_bytes()
        for rel in (PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL)
    }
    refresh2 = sync_planning_docs(ws, mode="refresh")
    assert refresh2["updated"] == []
    for rel, raw in snapshots.items():
        assert (ws / rel).read_bytes() == raw


def test_r40_cli_check_and_refresh(tmp_path: Path) -> None:
    ws = tmp_path / "cli_ws"
    _make_py_js_project(ws)
    script = REPO_ROOT / "scripts" / "sync_planning_docs.py"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    check = subprocess.run(
        [sys.executable, str(script), "--workspace", str(ws), "--mode", "check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert check.returncode == 2
    payload = json.loads(check.stdout)
    assert payload["stale"] is True
    init = subprocess.run(
        [sys.executable, str(script), "--workspace", str(ws), "--mode", "init"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert init.returncode == 0
    payload2 = json.loads(init.stdout)
    assert payload2["stale"] is False


def test_r40_http_endpoint_guards_context_freshness_and_bridge_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from daemon.main import StatusBody, create_local_app
    from r27_r30_support import daemon_env

    with daemon_env(tmp_path) as env:
        app = create_local_app(env.daemon)
        client = TestClient(app, base_url=f"http://127.0.0.1:{env.cfg.local_port}")
        auth = {"Authorization": f"Bearer {env.daemon.local_auth.local_token}"}
        body = {"workspace_path": str(env.ws), "mode": "check"}
        assert client.post("/api/planning/sync", json=body).status_code == 401

        check = client.post("/api/planning/sync", json=body, headers=auth)
        assert check.status_code == 200, check.text
        assert check.json()["stale"] is True

        init = client.post("/api/planning/sync", json={**body, "mode": "init"}, headers=auth)
        assert init.status_code == 200, init.text
        assert init.json()["stale"] is False
        alias = client.post("/api/mcp/planning_sync", json=body, headers=auth)
        assert alias.status_code == 200, alias.text
        assert alias.json()["stale"] is False
        conflict = client.post(
            "/api/planning/sync",
            json={**body, "mode": "refresh", "expected_sha256": "0" * 64},
            headers=auth,
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"] == "PLANNING_DOC_CONFLICT"

        env.daemon.kill_switch.set_paused(True)
        try:
            paused = client.post("/api/planning/sync", json={**body, "mode": "refresh"}, headers=auth)
            assert paused.status_code == 403
            assert paused.json()["error"] == "WRITE_PAUSED"
            paused_check = client.post("/api/planning/sync", json=body, headers=auth)
            assert paused_check.status_code == 200
        finally:
            env.daemon.kill_switch.set_paused(False)

        outside = tmp_path / "not-allowed"
        outside.mkdir()
        denied = client.post(
            "/api/planning/sync", json={"workspace_path": str(outside), "mode": "check"}, headers=auth
        )
        assert denied.status_code == 403
        assert denied.json()["error"] == "WORKSPACE_NOT_ALLOWED"

        # get_project_context / advisor_status expose read-only freshness
        ctx = env.svc.get_project_context(str(env.ws))
        assert "planning_freshness" in ctx
        assert ctx["planning_freshness"]["stale"] is False
        status = env.daemon.mcp_advisor_status(
            StatusBody(workspace_path=str(env.ws), ag_session_id=env.ag_id)
        )
        assert status["planning_freshness"]["stale"] is False

        # Stdio MCP tool routes to the daemon planning_sync endpoint
        import mcp_bridge.server as bridge_server

        captured: dict = {}

        def fake_call(endpoint: str, payload: dict) -> dict:
            captured["endpoint"] = endpoint
            captured["payload"] = payload
            return {"ok": True}

        monkeypatch.setattr(bridge_server, "call_daemon", fake_call)
        result = bridge_server.advisor_sync_planning(str(env.ws), mode="refresh", expected_sha256="sha256:abc")
        assert result == {"ok": True}
        assert captured["endpoint"] == "planning_sync"
        assert captured["payload"]["mode"] == "refresh"
        assert captured["payload"]["expected_sha256"] == "sha256:abc"

        idx = env.ws / FILE_INDEX_REL
        original = idx.read_bytes()
        idx.write_bytes(b"x" * 61000 + b"\n" + original)
        too_large = client.post("/api/planning/sync", json={**body, "mode": "refresh"}, headers=auth)
        assert too_large.status_code == 413
        assert too_large.json()["error"] == "PLANNING_DOC_TOO_LARGE"
        idx.write_bytes(original)
