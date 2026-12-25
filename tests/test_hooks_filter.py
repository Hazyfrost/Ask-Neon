"""Phase 3 tests: Hooks 3-level filter, forwarder, WS hub/server, and orb UI logic."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

# Qt must resolve the offscreen platform plugin before QApplication is created.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402
from websockets.exceptions import ConnectionClosed  # noqa: E402
from websockets.sync.client import connect as ws_connect  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.contracts import LogType, ReviewState, VerdictType  # noqa: E402
from daemon.hook_filter import (  # noqa: E402
    MAX_ERROR_LINES,
    classify_hook_payload,
    truncate_last_lines,
)
from daemon.main import AdvisorDaemon, create_local_app  # noqa: E402
from hooks import hook_forwarder  # noqa: E402
from ui.app import AdvisorOrbApp, DEFAULT_GEMINI_URL, local_api_request  # noqa: E402
from ui.orb_widget import MODE_LABELS, ORB_SIZE, OrbWidget  # noqa: E402
from ui.state_store import (  # noqa: E402
    AdvisorStateStore,
    ORB_BLOCKED,
    ORB_GEMINI_READING,
    ORB_IDLE,
    ORB_OFFLINE,
    ORB_PENDING_REVIEW,
    normalize_orb_state,
)
from ui.window_tracker import (  # noqa: E402
    DEFAULT_ANTIGRAVITY_KEYWORD,
    DEFAULT_GEMINI_URL as TRACKER_DEFAULT_GEMINI_URL,
    WindowInfo,
    WindowTracker,
    enumerate_windows,
    find_windows,
    focus_window_by_keyword,
    open_gemini_url,
    sanitize_gemini_url,
    should_show_for_keyword,
    title_matches,
)
from ui.ws_client import (  # noqa: E402
    PROTOCOL_VERSION,
    AdvisorWsClient,
    RuntimeNotAvailableError,
    backoff_delay,
    build_auth_frame,
    build_ws_url,
    load_runtime,
    reconnect_delay,
    resolve_runtime_path,
)

from PySide6.QtCore import QPointF, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

FAKE_SECRET = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456"


# ---------------------------------------------------------------------------
# Environment and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        "AG_ADVISOR_HOME",
        "AG_ADVISOR_RUNTIME_PATH",
        "AG_ADVISOR_HOOK_LOG",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    yield


def free_port(exclude: set[int] | None = None) -> int:
    for _ in range(100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if not exclude or port not in exclude:
            return port
    raise RuntimeError("could not allocate a free port")


def git_run(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def make_git_repo(base: Path) -> Path:
    repo = (base / "repo").resolve()
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init")
    git_run(repo, "config", "user.email", "advisor-hooks-test@example.com")
    git_run(repo, "config", "user.name", "Advisor Hooks Test")
    git_run(repo, "config", "core.autocrlf", "false")
    (repo / "app.py").write_text('def greet():\n    return "hello"\n', encoding="utf-8")
    (repo / "README.md").write_text("# Demo repo\n", encoding="utf-8")
    git_run(repo, "add", ".")
    git_run(repo, "commit", "-m", "initial commit")
    (repo / "app.py").write_text(
        "def greet():\n"
        '    token = "' + FAKE_SECRET + '"\n'
        '    return "hello changed"\n',
        encoding="utf-8",
    )
    return repo


class StubTunnelManager:
    """Offline tunnel provider used by UI/daemon tests."""

    def __init__(self, public_url: str = "https://demo-advisor.trycloudflare.com") -> None:
        self.public_url = public_url
        self.running = False
        self.local_port = 0
        self.remote_port = 0
        self.start_calls = 0
        self.stop_calls = 0

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "status": "running" if self.running else "stopped",
            "provider": "cloudflare" if self.running else None,
            "public_url": self.public_url if self.running else None,
            "remote_port": self.remote_port,
            "target_url": f"http://127.0.0.1:{self.local_port}",
            "available": True,
            "providers": {"tailscale": None, "cloudflared": "stub"},
            "last_error": None,
        }

    def start(self) -> dict[str, Any]:
        self.start_calls += 1
        self.running = True
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.stop_calls += 1
        self.running = False
        return self.status()


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        serve: bool = True,
        paused: bool = False,
        tunnel: StubTunnelManager | None = None,
    ) -> None:
        self.tmp_path = Path(tmp_path)
        self.serve = serve
        self.repo = make_git_repo(self.tmp_path)
        self.home = (self.tmp_path / "home").resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "advisor.sqlite3"
        self.config_path = self.tmp_path / "config.json"
        self.runtime_path = self.home / "runtime.json"
        self.local_port = free_port()
        self.remote_port = free_port(exclude={self.local_port})
        self.local_url = f"http://127.0.0.1:{self.local_port}"
        self.tunnel = tunnel or StubTunnelManager()
        self.tunnel.local_port = self.local_port
        self.tunnel.remote_port = self.remote_port

        config_doc: dict[str, Any] = {
            "allowed_workspaces": [str(self.repo)],
            "db_path": str(self.db_path),
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "paused_writes": paused,
            # Legacy hook-filter tests in this module pin the historical key_only
            # default; R6 safe_auto default is covered in test_auto_handoff_pipeline.py.
            "auto_submit_mode": "key_only",
        }
        self.config_path.write_text(json.dumps(config_doc, indent=2), encoding="utf-8")
        config = AdvisorConfig.model_validate(config_doc)
        self.daemon = AdvisorDaemon(
            config,
            config_path=str(self.config_path),
            home_dir=str(self.home),
            tunnel_manager=self.tunnel,  # type: ignore[arg-type]
        )
        self.server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.runtime: dict[str, Any] = {}
        self.local_token = ""

    def start(self) -> "Harness":
        self.daemon.startup()
        if self.serve:
            app = create_local_app(self.daemon)
            self.server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=self.local_port,
                    log_level="critical",
                    access_log=False,
                    log_config=None,
                )
            )
            self._thread = threading.Thread(
                target=self.server.run,
                name="advisor-test-local",
                daemon=True,
            )
            self._thread.start()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self.server.started:
                    break
                time.sleep(0.03)
            if not self.server.started:
                self.close()
                raise RuntimeError("local test server did not start")
        self.runtime = json.loads(self.runtime_path.read_text(encoding="utf-8"))
        self.local_token = str(self.runtime["local_token"])
        return self

    def close(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
            if self._thread is not None:
                self._thread.join(timeout=8.0)
        self.daemon.shutdown()


@contextlib.contextmanager
def running_harness(tmp_path: Path, **kwargs: Any) -> Iterator[Harness]:
    harness = Harness(tmp_path, **kwargs)
    try:
        harness.start()
        yield harness
    finally:
        harness.close()


def hook_payload(
    raw_event: str | None,
    *,
    conv: str | None = "conv-1",
    workspace: Any = "__DEFAULT__",
    tool_name: str | None = None,
    tool_args: dict[str, Any] | None = None,
    error: str | None = None,
    response: dict[str, Any] | None = None,
    step: int | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if raw_event is not None:
        payload["hookEventName"] = raw_event
    if conv is not None:
        payload["conversationId"] = conv
    if workspace == "__DEFAULT__":
        payload["workspacePaths"] = [r"C:\demo\repo"]
    elif workspace is not None:
        payload["workspacePaths"] = [str(workspace)]
    if tool_name is not None:
        payload["toolCall"] = {"name": tool_name}
        if tool_args:
            payload["toolCall"]["args"] = tool_args
    if error is not None:
        payload["error"] = error
    if response is not None:
        payload["toolResponse"] = response
    if step is not None:
        payload["stepIdx"] = step
    payload.update(extra)
    return payload


def new_session_local(harness: Harness, ag_id: str) -> dict[str, Any]:
    return harness.daemon.fork_engine.ensure_session(harness.repo.resolve(), ag_id)


def auth_headers(
    harness: Harness,
    *,
    token: bool = True,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {harness.local_token}"
    if extra:
        headers.update(extra)
    return headers


def api_request(
    harness: Harness,
    method: str,
    path: str,
    *,
    json_body: Any = None,
    content: bytes | None = None,
    token: bool = True,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    with httpx.Client(base_url=harness.local_url, trust_env=False, timeout=10.0) as client:
        return client.request(
            method,
            path,
            json=json_body,
            content=content,
            headers=auth_headers(harness, token=token, extra=headers),
            params=params,
        )


def post_hook(harness: Harness, payload: dict[str, Any], *, token: bool = True) -> httpx.Response:
    return api_request(harness, "POST", "/api/hooks/event", json_body=payload, token=token)


def parse_detail(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("detail_json")
    if isinstance(raw, str):
        return json.loads(raw)
    return raw if isinstance(raw, dict) else {}


# ---------------------------------------------------------------------------
# Pure hook classification and compression
# ---------------------------------------------------------------------------


def test_classify_whitelist_mapping_and_ignore_reasons():
    base_ws = r"C:\repo"
    edit = classify_hook_payload(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "ag-1",
            "workspacePaths": [base_ws],
            "toolCall": {"name": "edit_file", "args": {"path": "src/a.py"}},
            "stepIdx": 3,
        }
    )
    assert edit.mapped and edit.ignore_reason is None
    assert edit.business_event == "code_edit_completed"
    assert edit.raw_event == "PostToolUse"
    assert edit.ag_session_id == "ag-1"
    assert edit.workspace_paths == [base_ws]
    assert edit.tool_name == "edit_file"
    assert edit.file_paths == ["src/a.py"]
    assert edit.step_seq == 3
    assert "code_edit_completed" in edit.intent and "src/a.py" in edit.intent
    assert edit.question == "src/a.py"
    assert edit.payload_bytes > 0 and len(edit.payload_sha256) == 64
    assert "payload_sha256" in edit.compressed
    assert "full_payload_persisted" not in edit.compressed

    session_start = classify_hook_payload(
        hook_payload("SessionStart", conv="ag-2", workspace=base_ws)
    )
    assert session_start.mapped and session_start.business_event == "task_started"

    pre_tool = classify_hook_payload(
        hook_payload("PreToolUse", conv="ag-2", workspace=base_ws, tool_name="run_command")
    )
    assert pre_tool.mapped and pre_tool.business_event == "waiting_user_confirm"

    pre_inv = classify_hook_payload(hook_payload("PreInvocation", conv="ag-2", workspace=base_ws))
    assert pre_inv.mapped and pre_inv.business_event == "waiting_user_confirm"

    milestone = classify_hook_payload(
        hook_payload("PostInvocation", conv="ag-2", workspace=base_ws)
    )
    assert milestone.mapped and milestone.business_event == "milestone_completed"

    cmd_fail = classify_hook_payload(
        hook_payload(
            "PostToolUse",
            conv="ag-2",
            workspace=base_ws,
            tool_name="run_command",
            error="E   AssertionError: boom",
        )
    )
    assert cmd_fail.mapped and cmd_fail.business_event == "test_failed"
    assert cmd_fail.has_error and "AssertionError" in cmd_fail.error_summary
    assert cmd_fail.question == cmd_fail.error_excerpt

    cmd_response_fail = classify_hook_payload(
        hook_payload(
            "PostToolUse",
            conv="ag-2",
            workspace=base_ws,
            tool_name="powershell",
            response={"stderr": "Traceback: failure", "exitCode": 1},
        )
    )
    assert cmd_response_fail.mapped and cmd_response_fail.business_event == "test_failed"
    assert "Traceback: failure" in cmd_response_fail.error_excerpt

    tool_fail = classify_hook_payload(
        hook_payload(
            "PostToolUse",
            conv="ag-2",
            workspace=base_ws,
            tool_name="write_file",
            error="PermissionError: denied",
        )
    )
    assert tool_fail.mapped and tool_fail.business_event == "runtime_exception"

    ignored_tool = classify_hook_payload(
        hook_payload("PostToolUse", conv="ag-2", workspace=base_ws, tool_name="read_file")
    )
    assert not ignored_tool.mapped
    assert ignored_tool.business_event is None
    assert ignored_tool.ignore_reason == "tool_not_whitelisted"

    missing_tool = classify_hook_payload(
        hook_payload("PostToolUse", conv="ag-2", workspace=base_ws)
    )
    assert missing_tool.ignore_reason == "missing_tool_info"

    stop_cls = classify_hook_payload(
        hook_payload("Stop", conv="ag-2", workspace=base_ws, error="ignored but sensitive")
    )
    assert not stop_cls.mapped and stop_cls.ignore_reason == "event_not_whitelisted"
    assert stop_cls.business_event is None

    unknown = classify_hook_payload(hook_payload("SomeNewEvent", conv="ag-2", workspace=base_ws))
    assert unknown.ignore_reason == "unsupported_hook_event"

    missing_event = classify_hook_payload(
        {"conversationId": "ag-2", "workspacePaths": [base_ws]}
    )
    assert missing_event.ignore_reason == "missing_event_name"

    missing_conv = classify_hook_payload(
        hook_payload("PostToolUse", conv=None, workspace=base_ws, tool_name="edit_file")
    )
    assert missing_conv.ignore_reason == "missing_conversation_id"

    missing_ws = classify_hook_payload(
        hook_payload("PostToolUse", conv="ag-2", workspace=None, tool_name="edit_file")
    )
    assert missing_ws.ignore_reason == "missing_workspace_path"

    alias = classify_hook_payload(
        {
            "event": "post_tool_use",
            "conversation_id": "ag-alias",
            "cwd": base_ws,
            "tool_call": {"name": "write_file", "args": {"path": "b.py"}},
        }
    )
    assert alias.mapped and alias.business_event == "code_edit_completed"
    assert alias.ag_session_id == "ag-alias"
    assert alias.file_paths == ["b.py"]

    nested = classify_hook_payload(
        {
            "hook": {"eventName": "post-invocation"},
            "conversation": {"id": "ag-nested"},
            "workspace": {"path": base_ws},
        }
    )
    assert nested.mapped and nested.business_event == "milestone_completed"
    assert nested.ag_session_id == "ag-nested"


def test_classify_compression_keeps_last_40_lines_and_redacts():
    lines = [f"trace line {i:03d}" for i in range(1, 101)]
    lines[98] = f'OPENAI_API_KEY = "{FAKE_SECRET}"'
    raw_error = "\n".join(lines)
    payload = hook_payload(
        "PostToolUse",
        tool_name="run_command",
        error=raw_error,
        fileContent="Z" * 50000,
        response={"exitCode": 1, "stdout": "S" * 10000},
    )
    cls = classify_hook_payload(payload)
    assert cls.business_event == "test_failed"
    assert cls.has_error
    kept = cls.error_excerpt.splitlines()
    assert len(kept) == MAX_ERROR_LINES == 40
    assert kept[0] == "trace line 061"
    assert kept[-1] == "trace line 100"
    assert "trace line 060" not in cls.error_excerpt
    assert FAKE_SECRET not in cls.error_excerpt
    assert "[REDACTED:" in cls.error_excerpt
    assert cls.error_summary and FAKE_SECRET not in cls.error_summary
    assert FAKE_SECRET not in cls.question
    assert len(cls.question.splitlines()) == 40
    assert "Z" * 100 not in json.dumps(cls.compressed, ensure_ascii=False)
    assert "S" * 100 not in json.dumps(cls.compressed, ensure_ascii=False)
    assert "fileContent" not in cls.compressed
    assert set(
        [
            "raw_event",
            "business_event",
            "ignore_reason",
            "conversation_id",
            "workspace_paths",
            "tool_name",
            "file_paths",
            "step_seq",
            "transcript_path",
            "has_error",
            "error_summary",
            "error_excerpt_lines",
            "payload_bytes",
            "payload_sha256",
        ]
    ).issubset(cls.compressed.keys())
    assert cls.compressed["error_excerpt_lines"] == 40
    assert cls.compressed["payload_bytes"] > 50000

    huge_single_line = "x" * 7000
    assert len(truncate_last_lines(huge_single_line)) == 4000
    assert truncate_last_lines(huge_single_line) == "x" * 4000
    assert truncate_last_lines("a\nb\nc", max_lines=2) == "b\nc"


# ---------------------------------------------------------------------------
# HTTP endpoint / modes / ignored audit trail
# ---------------------------------------------------------------------------


def test_hook_http_auth_validation_ignore_logging_and_default_key_only(tmp_path: Path):
    with running_harness(tmp_path, serve=True) as h:
        no_auth = post_hook(h, hook_payload("Stop"), token=False)
        assert no_auth.status_code == 401 and no_auth.json()["error"] == "UNAUTHORIZED"

        bad_json = api_request(
            h,
            "POST",
            "/api/hooks/event",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert bad_json.status_code == 400
        assert bad_json.json()["error"] == "INVALID_HOOK_PAYLOAD"

        array_payload = api_request(h, "POST", "/api/hooks/event", json_body=[1, 2, 3])
        assert array_payload.status_code == 400
        assert array_payload.json()["error"] == "INVALID_HOOK_PAYLOAD"

        outside = (tmp_path / "outside").resolve()
        outside.mkdir()

        stop_resp = post_hook(
            h,
            hook_payload(
                "Stop",
                conv="ag-stop",
                error=f"failed with {FAKE_SECRET}",
                bigBlob="B" * 40000,
            ),
        )
        assert stop_resp.status_code == 200
        stop_body = stop_resp.json()
        assert stop_body["ok"] is True and stop_body["accepted"] is False
        assert stop_body["action"] == "ignored" and stop_body["ignored"] is True
        assert stop_body["ignored_logged"] is True
        assert stop_body["reason"] == "event_not_whitelisted"
        assert isinstance(stop_body["log_id"], int)
        assert FAKE_SECRET not in stop_resp.text
        assert "B" * 200 not in stop_resp.text

        unknown_resp = post_hook(
            h, hook_payload("TotallyUnknown", conv="ag-unknown", workspace=h.repo)
        )
        assert unknown_resp.status_code == 200
        assert unknown_resp.json()["reason"] == "unsupported_hook_event"
        assert unknown_resp.json()["ignored_logged"] is True

        outside_resp = post_hook(
            h,
            hook_payload(
                "PostToolUse",
                conv="ag-outside",
                workspace=outside,
                tool_name="edit_file",
            ),
        )
        assert outside_resp.status_code == 200
        assert outside_resp.json()["reason"] == "workspace_not_allowed"
        assert h.daemon.db.get_session_by_ag("ag-outside") is None
        assert h.daemon.db.list_tasks(limit=100) == []

        missing_conv = post_hook(
            h, hook_payload("PostInvocation", conv=None, workspace=h.repo)
        )
        assert missing_conv.status_code == 200
        assert missing_conv.json()["reason"] == "missing_conversation_id"

        # Default mode is key_only: SessionStart/edit create the session but are ignored.
        start_resp = post_hook(
            h, hook_payload("SessionStart", conv="ag-key", workspace=h.repo)
        )
        assert start_resp.status_code == 200
        start_body = start_resp.json()
        assert start_body["accepted"] is False
        assert start_body["reason"] == "auto_submit_mode_key_only_non_key"
        session = h.daemon.db.get_session_by_ag("ag-key")
        assert session is not None
        sid = session["advisor_session_id"]
        assert session["auto_submit_mode"] == "key_only"
        assert start_body["advisor_session_id"] == sid

        edit_resp = post_hook(
            h,
            hook_payload(
                "PostToolUse",
                conv="ag-key",
                workspace=h.repo,
                tool_name="edit_file",
                tool_args={"path": "app.py"},
            ),
        )
        assert edit_resp.status_code == 200
        assert edit_resp.json()["accepted"] is False
        assert edit_resp.json()["reason"] == "auto_submit_mode_key_only_non_key"
        assert h.daemon.db.list_tasks(advisor_session_id=sid) == []

        error_lines = "\n".join(f"line {i:03d}" for i in range(1, 61))
        error_lines = error_lines.replace("line 060", f"line 060 {FAKE_SECRET}")
        fail_resp = post_hook(
            h,
            hook_payload(
                "PostToolUse",
                conv="ag-key",
                workspace=h.repo,
                tool_name="run_command",
                error=error_lines,
                hugeRawPayloadMarker="R" * 30000,
            ),
        )
        assert fail_resp.status_code == 200
        fail_body = fail_resp.json()
        assert fail_body["accepted"] is True
        assert fail_body["action"] == "task_created"
        assert fail_body["business_event"] == "test_failed"
        assert fail_body["trigger_type"] == "hook"
        assert fail_body["review_state"] == "PENDING_TRIGGER"
        assert fail_body["generation"] == 1
        assert len(fail_body["snapshot_hash"]) == 64
        assert fail_body["compression"]["error_lines_kept"] == MAX_ERROR_LINES
        assert fail_body["compression"]["full_payload_persisted"] is False
        task_id = fail_body["task_id"]

        task = h.daemon.db.get_task(task_id)
        assert task is not None
        assert task["trigger_type"] == "hook"
        assert task["review_state"] == ReviewState.PENDING_TRIGGER.value
        assert task["advisor_session_id"] == sid
        assert FAKE_SECRET not in task["question"]
        assert "[REDACTED:" in task["question"]
        assert len(task["question"].splitlines()) == 40
        assert "R" * 100 not in task["question"]
        assert "hugeRawPayloadMarker" not in (task["input_manifest_json"] or "")

        inbox = api_request(h, "GET", "/api/inbox")
        assert inbox.status_code == 200
        assert any(t["task_id"] == task_id for t in inbox.json()["tasks"])

        logs_resp = api_request(
            h, "GET", "/api/audit/logs", params={"log_type": "ignored_event", "limit": 200}
        )
        assert logs_resp.status_code == 200
        api_logs = logs_resp.json()["logs"]
        assert api_logs and all(row["log_type"] == "ignored_event" for row in api_logs)
        reasons = {parse_detail(row).get("reason") for row in api_logs}
        assert {
            "event_not_whitelisted",
            "unsupported_hook_event",
            "workspace_not_allowed",
            "missing_conversation_id",
            "auto_submit_mode_key_only_non_key",
        }.issubset(reasons)
        assert not any(FAKE_SECRET in json.dumps(row) for row in api_logs)
        assert not any("B" * 200 in json.dumps(row) for row in api_logs)
        assert not any("R" * 100 in json.dumps(row) for row in api_logs)

        db_ignored = h.daemon.db.list_logs(log_type=LogType.IGNORED_EVENT, limit=200)
        assert {row["log_id"] for row in api_logs}.issubset({row["log_id"] for row in db_ignored})
        stop_log = next(row for row in db_ignored if row["log_id"] == stop_body["log_id"])
        stop_detail = parse_detail(stop_log)
        assert stop_detail["reason"] == "event_not_whitelisted"
        assert stop_detail["raw_event"] == "Stop"
        assert FAKE_SECRET not in json.dumps(stop_detail)
        assert "[REDACTED:" in json.dumps(stop_detail)

        ag_input_logs = h.daemon.db.list_logs(
            log_type=LogType.AG_INPUT, task_id=task_id, limit=50
        )
        assert ag_input_logs
        input_detail = parse_detail(ag_input_logs[0])
        assert input_detail["compression"]["error_lines_kept"] == MAX_ERROR_LINES
        assert input_detail["compression"]["full_payload_persisted"] is False
        assert "full_payload" not in input_detail
        assert FAKE_SECRET not in json.dumps(input_detail)
        assert "R" * 100 not in json.dumps(input_detail)


def test_ignored_events_logged_with_reason_and_no_full_payload(tmp_path: Path):
    with running_harness(tmp_path, serve=False) as h:
        session = new_session_local(h, "ag-ignored")
        sid = session["advisor_session_id"]

        cases = [
            (hook_payload("Stop", conv="ag-stop-2", error=f"x {FAKE_SECRET}", blob="Q" * 30000), "event_not_whitelisted"),
            (hook_payload("NopeEvent", conv="ag-ignored", workspace=h.repo), "unsupported_hook_event"),
            (
                hook_payload("PostToolUse", conv="ag-ignored", workspace=h.repo, tool_name="read_file"),
                "tool_not_whitelisted",
            ),
            (
                hook_payload("PreToolUse", conv="ag-ignored", workspace=h.repo, tool_name="edit_file"),
                "auto_submit_mode_key_only_non_key",
            ),
        ]
        written_log_ids: dict[int, str] = {}
        for payload, expected_reason in cases:
            result = h.daemon.hook_filter.handle_event(payload)
            assert result["ok"] is True
            assert result["accepted"] is False
            assert result["action"] == "ignored"
            assert result["ignored"] is True
            assert result["ignored_logged"] is True
            assert result["reason"] == expected_reason
            assert isinstance(result["log_id"], int)
            assert result["compression"]["full_payload_persisted"] is False
            written_log_ids[result["log_id"]] = expected_reason

        rows = h.daemon.db.list_logs(log_type="ignored_event", limit=100)
        by_id = {row["log_id"]: row for row in rows}
        for log_id, expected_reason in written_log_ids.items():
            assert log_id in by_id
            row = by_id[log_id]
            assert row["log_type"] == "ignored_event"
            detail = parse_detail(row)
            assert detail["action"] == "ignored"
            assert detail["reason"] == expected_reason
            dumped = json.dumps(row, ensure_ascii=False)
            assert FAKE_SECRET not in dumped
            assert "Q" * 100 not in dumped
            assert "blob" not in json.dumps(detail)
        assert "auto_submit_mode_key_only_non_key" in {
            parse_detail(row).get("reason") for row in rows
        }


# ---------------------------------------------------------------------------
# Level-2: edit debounce merge and repeated error folding
# ---------------------------------------------------------------------------


def test_edit_debounce_merge_expiry_generation_and_multisession(tmp_path: Path):
    with running_harness(tmp_path, serve=False) as h:
        now = [1000.0]
        h.daemon.hook_filter._clock = lambda: now[0]

        session_a = new_session_local(h, "ag-edit-a")
        sid_a = session_a["advisor_session_id"]
        h.daemon.hook_filter.set_auto_submit_mode(sid_a, "auto")

        def edit_payload(conv: str, path: str, step: int) -> dict[str, Any]:
            return hook_payload(
                "PostToolUse",
                conv=conv,
                workspace=h.repo,
                tool_name="edit_file",
                tool_args={"path": path},
                step=step,
            )

        r1 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-a", "app.py", 1))
        assert r1["accepted"] is True and r1["action"] == "task_created"
        t1 = r1["task_id"]
        assert r1["generation"] == 1
        assert r1["review_state"] == "PENDING_TRIGGER"
        h1 = r1["snapshot_hash"]

        # Change working tree so the merged snapshot hash must change.
        (h.repo / "app.py").write_text(
            "def greet():\n    return 'merged change'\n", encoding="utf-8"
        )
        now[0] += 2.5
        r2 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-a", "README.md", 2))
        assert r2["accepted"] is True
        assert r2["action"] == "merged" and r2["merged"] is True
        assert r2["merged_into"] == t1 and r2["task_id"] == t1
        assert r2["merged_count"] == 2
        assert r2["generation"] == 1
        assert r2["snapshot_hash"] != h1

        tasks_a = h.daemon.db.list_tasks(advisor_session_id=sid_a, limit=50)
        assert len(tasks_a) == 1
        merged_task = h.daemon.db.get_task(t1)
        assert merged_task is not None
        assert merged_task["step_seq"] == 2
        assert merged_task["snapshot_hash"] == r2["snapshot_hash"]
        assert "README.md" in merged_task["intent"]
        assert merged_task["review_state"] == "PENDING_TRIGGER"
        merge_logs = h.daemon.db.list_logs(log_type="ag_input", task_id=t1, limit=50)
        assert any(parse_detail(row).get("merged_count") == 2 for row in merge_logs)

        # Exact debounce boundary still merges.
        now[0] += 5.0
        r3 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-a", "app.py", 3))
        assert r3["action"] == "merged" and r3["merged_count"] == 3 and r3["task_id"] == t1

        # Expired window creates a new generation and marks old pending task STALE.
        now[0] += 5.01
        r4 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-a", "README.md", 4))
        assert r4["action"] == "task_created"
        t2 = r4["task_id"]
        assert t2 != t1
        assert r4["generation"] == 2
        assert r4["review_state"] == "PENDING_TRIGGER"
        old = h.daemon.db.get_task(t1)
        assert old is not None
        assert old["review_state"] == "STALE"
        assert old["verdict"] == "STALE"
        assert old["error_msg"] == "SUPERSEDED_BY_NEW_GENERATION"
        assert len(h.daemon.db.list_tasks(advisor_session_id=sid_a, limit=50)) == 2

        # Separate session gets an independent debounce window.
        session_b = new_session_local(h, "ag-edit-b")
        sid_b = session_b["advisor_session_id"]
        h.daemon.hook_filter.set_auto_submit_mode(sid_b, "auto")
        rb1 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-b", "app.py", 1))
        assert rb1["action"] == "task_created" and rb1["task_id"] != t2
        now[0] += 1.0
        rb2 = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-b", "README.md", 2))
        assert rb2["action"] == "merged" and rb2["task_id"] == rb1["task_id"]
        assert rb2["merged_count"] == 2
        assert h.daemon.db.get_task(t2)["review_state"] == "PENDING_TRIGGER"
        assert len(h.daemon.db.list_tasks(advisor_session_id=sid_b, limit=50)) == 1

        # Paused mode ignores edit events without creating tasks.
        h.daemon.hook_filter.set_auto_submit_mode(sid_a, "paused")
        now[0] += 10.0
        paused = h.daemon.hook_filter.handle_event(edit_payload("ag-edit-a", "app.py", 5))
        assert paused["accepted"] is False
        assert paused["reason"] == "auto_submit_mode_paused"
        assert len(h.daemon.db.list_tasks(advisor_session_id=sid_a, limit=50)) == 2


def test_repeated_error_folding_audit_expiry_and_variants(tmp_path: Path):
    with running_harness(tmp_path, serve=False) as h:
        now = [2000.0]
        h.daemon.hook_filter._clock = lambda: now[0]
        session = new_session_local(h, "ag-err")
        sid = session["advisor_session_id"]
        # Default mode is key_only; error events are key events and accepted.
        assert h.daemon.db.get_session(sid)["auto_submit_mode"] == "key_only"

        def err_payload(message: str) -> dict[str, Any]:
            return hook_payload(
                "PostToolUse",
                conv="ag-err",
                workspace=h.repo,
                tool_name="run_command",
                error=message,
            )

        same_error = "E   AssertionError: boom\nFAILED test_x.py::test_a"
        r1 = h.daemon.hook_filter.handle_event(err_payload(same_error))
        assert r1["accepted"] is True and r1["action"] == "task_created"
        assert r1["business_event"] == "test_failed"
        t1 = r1["task_id"]

        now[0] += 1.0
        r2 = h.daemon.hook_filter.handle_event(err_payload(same_error))
        assert r2["action"] == "folded" and r2["folded"] is True
        assert r2["repeat_count"] == 2
        assert r2["task_id"] == t1 and r2["folded_into"] == t1
        assert r2["generation"] == r1["generation"]
        assert len(h.daemon.db.list_tasks(advisor_session_id=sid, limit=50)) == 1

        now[0] += 3.0
        r3 = h.daemon.hook_filter.handle_event(err_payload(same_error))
        assert r3["action"] == "folded" and r3["repeat_count"] == 3 and r3["task_id"] == t1
        assert len(h.daemon.db.list_tasks(advisor_session_id=sid, limit=50)) == 1

        # Expired duplicate creates a new task/generation and stales the old one.
        now[0] += 5.5
        r4 = h.daemon.hook_filter.handle_event(err_payload(same_error))
        assert r4["action"] == "task_created"
        t2 = r4["task_id"]
        assert t2 != t1 and r4["generation"] == 2
        assert h.daemon.db.get_task(t1)["review_state"] == "STALE"

        now[0] += 2.0
        r5 = h.daemon.hook_filter.handle_event(err_payload(same_error))
        assert r5["action"] == "folded" and r5["task_id"] == t2 and r5["repeat_count"] == 2

        # A different error fingerprint does not fold into the same task.
        now[0] += 1.0
        r6 = h.daemon.hook_filter.handle_event(err_payload("E   ValueError: other"))
        assert r6["action"] == "task_created"
        t3 = r6["task_id"]
        assert t3 != t2 and r6["generation"] == 3
        assert h.daemon.db.get_task(t2)["review_state"] == "STALE"

        # Non-command tool errors map to runtime_exception and still create tasks.
        runtime_error = h.daemon.hook_filter.handle_event(
            hook_payload(
                "PostToolUse",
                conv="ag-err",
                workspace=h.repo,
                tool_name="read_file",
                error="PermissionError: denied",
            )
        )
        assert runtime_error["accepted"] is True
        assert runtime_error["action"] == "task_created"
        assert runtime_error["business_event"] == "runtime_exception"
        assert runtime_error["generation"] == 4
        assert h.daemon.db.get_task(t3)["review_state"] == "STALE"

        folded_logs = h.daemon.db.list_logs(log_type="ignored_event", limit=100)
        fold_rows = [
            row
            for row in folded_logs
            if row["title"] == "Hook duplicate error folded"
            or parse_detail(row).get("reason") == "duplicate_error_folded"
        ]
        assert len(fold_rows) >= 3
        by_repeat = {parse_detail(row).get("repeat_count"): row for row in fold_rows}
        assert 2 in by_repeat and 3 in by_repeat
        detail = parse_detail(by_repeat[3])
        assert detail["reason"] == "duplicate_error_folded"
        assert detail["original_task_id"] == t1
        assert isinstance(detail["error_fingerprint"], str)
        assert FAKE_SECRET not in json.dumps(fold_rows)


# ---------------------------------------------------------------------------
# Hook forwarder subprocess
# ---------------------------------------------------------------------------


def test_hook_forwarder_subprocess_delivery_timeout_and_error_logging(tmp_path: Path):
    script = PROJECT_ROOT / "hooks" / "hook_forwarder.py"
    with running_harness(tmp_path, serve=True) as h:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["AG_ADVISOR_RUNTIME_PATH"] = str(h.runtime_path)
        log_path = tmp_path / "forwarder-success.log"
        env["AG_ADVISOR_HOOK_LOG"] = str(log_path)

        payload = hook_payload(
            "PostToolUse",
            conv="conv-forwarder",
            workspace=h.repo,
            tool_name="run_command",
            error="E   forwarder failure",
        )
        # Warm the test HTTP server once before the subprocess timing-sensitive
        # delivery so first-request framework/JIT work doesn't consume the
        # forwarder's tight 250ms network budget under a loaded full-suite run.
        warm_payload = hook_payload(
            "PostToolUse",
            conv="conv-warmup",
            workspace=h.repo,
            tool_name="run_command",
            error="warmup",
        )
        warm = post_hook(h, warm_payload, token=True)
        assert warm.status_code < 500
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            cwd=str(h.repo),
        )
        assert proc.returncode == 0
        assert proc.stdout.strip() == "{}"
        session = h.daemon.db.get_session_by_ag("conv-forwarder")
        assert session is not None
        tasks = h.daemon.db.list_tasks(advisor_session_id=session["advisor_session_id"], limit=20)
        assert len(tasks) == 1
        assert tasks[0]["trigger_type"] == "hook"
        assert "forwarder failure" in tasks[0]["question"]
        assert not log_path.exists() or log_path.read_text(encoding="utf-8") == ""

        # Unreachable daemon port: fail fast, always emit {}, log sanitized error.
        dead_port = free_port()
        dead_token = "dead-secret-forwarder-token-98765"
        dead_runtime = tmp_path / "dead_runtime.json"
        dead_runtime.write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "local_port": dead_port,
                    "local_token": dead_token,
                }
            ),
            encoding="utf-8",
        )
        dead_log = tmp_path / "dead.log"
        dead_env = env.copy()
        dead_env["AG_ADVISOR_RUNTIME_PATH"] = str(dead_runtime)
        dead_env["AG_ADVISOR_HOOK_LOG"] = str(dead_log)
        started = time.monotonic()
        dead_proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=8,
            env=dead_env,
            cwd=str(h.repo),
        )
        elapsed = time.monotonic() - started
        assert dead_proc.returncode == 0
        assert dead_proc.stdout.strip() == "{}"
        assert elapsed < 4.0
        dead_text = dead_log.read_text(encoding="utf-8")
        assert "hook_forwarder" in dead_text
        assert dead_token not in dead_text
        assert dead_token not in dead_proc.stdout + dead_proc.stderr

        # Invalid JSON payload: ignored safely, never leaks the runtime token.
        invalid_log = tmp_path / "invalid.log"
        invalid_env = env.copy()
        invalid_env["AG_ADVISOR_HOOK_LOG"] = str(invalid_log)
        invalid_proc = subprocess.run(
            [sys.executable, str(script)],
            input="{not-json",
            capture_output=True,
            text=True,
            timeout=8,
            env=invalid_env,
            cwd=str(h.repo),
        )
        assert invalid_proc.returncode == 0
        assert invalid_proc.stdout.strip() == "{}"
        invalid_text = invalid_log.read_text(encoding="utf-8")
        assert "invalid JSON payload" in invalid_text
        assert h.local_token not in invalid_text
        assert h.local_token not in invalid_proc.stdout + invalid_proc.stderr

        # Missing runtime.json: silent from Antigravity's perspective, logged locally.
        missing_log = tmp_path / "missing.log"
        missing_env = env.copy()
        missing_env["AG_ADVISOR_RUNTIME_PATH"] = str(tmp_path / "nope" / "runtime.json")
        missing_env["AG_ADVISOR_HOOK_LOG"] = str(missing_log)
        missing_proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=8,
            env=missing_env,
            cwd=str(h.repo),
        )
        assert missing_proc.returncode == 0
        assert missing_proc.stdout.strip() == "{}"
        missing_text = missing_log.read_text(encoding="utf-8")
        assert "runtime file not found" in missing_text
        assert h.local_token not in missing_text

        # Hanging listener exercises the tight ~0.25s network budget.
        slow_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        slow_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        slow_sock.bind(("127.0.0.1", 0))
        slow_port = int(slow_sock.getsockname()[1])
        slow_sock.listen(1)
        try:
            slow_token = "slow-secret-token-abc"
            slow_runtime = tmp_path / "slow_runtime.json"
            slow_runtime.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "local_port": slow_port,
                        "local_token": slow_token,
                    }
                ),
                encoding="utf-8",
            )
            slow_log = tmp_path / "slow.log"
            slow_env = env.copy()
            slow_env["AG_ADVISOR_RUNTIME_PATH"] = str(slow_runtime)
            slow_env["AG_ADVISOR_HOOK_LOG"] = str(slow_log)
            started = time.monotonic()
            slow_proc = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=8,
                env=slow_env,
                cwd=str(h.repo),
            )
            elapsed = time.monotonic() - started
            assert slow_proc.returncode == 0
            assert slow_proc.stdout.strip() == "{}"
            assert 0.05 <= elapsed < 1.5
            slow_text = slow_log.read_text(encoding="utf-8")
            assert "hook_forwarder" in slow_text
            assert "timed out" in slow_text.lower()
            assert slow_token not in slow_text
        finally:
            slow_sock.close()

        # Oversized payload is rejected before any network call.
        big_log = tmp_path / "big.log"
        big_payload = b'{"x":"' + b"a" * (2 * 1024 * 1024) + b'"}'
        ok, info = hook_forwarder.forward_payload(
            big_payload,
            runtime_path=h.runtime_path,
            env={"AG_ADVISOR_HOOK_LOG": str(big_log)},
        )
        assert ok is False
        assert "2 MB" in info
        big_text = big_log.read_text(encoding="utf-8")
        assert "2 MB" in big_text
        assert h.local_token not in big_text


# ---------------------------------------------------------------------------
# WebSocket server: auth, events, commands
# ---------------------------------------------------------------------------


def ws_open_local(h: Harness) -> Any:
    return ws_connect(
        f"ws://127.0.0.1:{h.local_port}/ws",
        open_timeout=3,
        close_timeout=1,
        proxy=None,
    )


def ws_close_quiet(ws: Any) -> None:
    try:
        ws.close()
    except Exception:
        pass


def ws_recv_msg(ws: Any, timeout: float = 5.0) -> dict[str, Any]:
    raw = ws.recv(timeout=float(timeout))
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    msg = json.loads(raw)
    assert isinstance(msg, dict)
    return msg


def ws_collect_until(
    ws: Any,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 5.0,
    sink: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout
    seen: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            msg = ws_recv_msg(ws, timeout=remaining)
        except TimeoutError:
            break
        seen.append(msg)
        if sink is not None:
            sink.append(msg)
        if predicate(msg):
            return msg, seen
    raise AssertionError(
        f"timed out waiting for WS message; saw types={[m.get('type') for m in seen]}"
    )


def ws_expect_close_code(ws: Any, expected_code: int = 4001, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            raw = ws.recv(timeout=remaining)
            _ = raw
        except ConnectionClosed as exc:
            code = getattr(exc, "code", None)
            if code is None:
                code = getattr(getattr(exc, "rcvd", None), "code", None)
            assert code == expected_code, f"expected WS close {expected_code}, got {code}"
            return
        except TimeoutError:
            break
    raise AssertionError("WebSocket did not close with the expected code")


def test_websocket_auth_events_commands_and_ignored_traffic(tmp_path: Path):
    with running_harness(tmp_path, serve=True) as h:
        # Invalid token -> close 4001.
        ws = ws_open_local(h)
        try:
            ws.send(json.dumps(build_auth_frame("wrong-token")))
            ws_expect_close_code(ws, 4001)
        finally:
            ws_close_quiet(ws)

        # Non-auth first frame -> close 4001.
        ws = ws_open_local(h)
        try:
            ws.send(json.dumps({"hello": "not-auth"}))
            ws_expect_close_code(ws, 4001)
        finally:
            ws_close_quiet(ws)

        # Unsupported protocol version -> close 4001.
        ws = ws_open_local(h)
        try:
            frame = build_auth_frame(h.local_token, protocol_version=PROTOCOL_VERSION + 99)
            ws.send(json.dumps(frame))
            ws_expect_close_code(ws, 4001)
        finally:
            ws_close_quiet(ws)

        # Valid auth receives auth_ok + full_resync and then live events.
        ws = ws_open_local(h)
        all_seen: list[dict[str, Any]] = []
        try:
            ws.send(json.dumps(build_auth_frame(h.local_token)))
            auth, first_seen = ws_collect_until(
                ws, lambda m: m.get("type") == "auth_ok", timeout=4, sink=all_seen
            )
            assert auth["seq"] == 0
            assert auth["boot_id"] == h.daemon.boot_id
            assert auth["protocol_version"] == PROTOCOL_VERSION
            assert isinstance(auth["sessions_summary"], list)
            assert "active_session_id" in auth and "tunnel_status" in auth
            assert "paused_writes" in auth

            resync, _ = ws_collect_until(
                ws, lambda m: m.get("type") == "full_resync", timeout=4, sink=all_seen
            )
            assert resync["boot_id"] == h.daemon.boot_id
            assert isinstance(resync["seq"], int)
            for key in (
                "sessions",
                "pending_tasks",
                "pending",
                "recent_logs",
                "tunnel_status",
                "active_session_id",
            ):
                assert key in resync

            # Ignored hook event produces only a process_log_appended audit event;
            # hook_ignored itself is filtered from the WS stream.
            stop_resp = post_hook(
                h, hook_payload("Stop", conv="ag-ws-ignored", error="ignored")
            )
            assert stop_resp.status_code == 200
            stop_body = stop_resp.json()
            assert stop_body["ignored"] is True
            log_msg, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "process_log_appended"
                and m.get("log_id") == stop_body["log_id"],
                timeout=5,
                sink=all_seen,
            )
            assert log_msg["log_type"] == "ignored_event"
            assert log_msg["title"] == "Hook event ignored"
            assert log_msg["detail"]["reason"] == "event_not_whitelisted"
            assert log_msg["seq"] > resync["seq"]
            assert log_msg["boot_id"] == h.daemon.boot_id
            assert "gemini_session_id" in log_msg and "advisor_session_id" in log_msg
            assert "timestamp" in log_msg and isinstance(log_msg["payload"], dict)

            # Accepted hook task pushes compressed task_created + orb state event.
            long_error = "\n".join(f"err line {i:03d}" for i in range(1, 61))
            long_error = long_error.replace("err line 060", f"err line 060 {FAKE_SECRET}")
            fail_payload = hook_payload(
                "PostToolUse",
                conv="ag-ws-1",
                workspace=h.repo,
                tool_name="run_command",
                error=long_error,
                hugeBlob="H" * 40000,
            )
            fail_resp = post_hook(h, fail_payload)
            assert fail_resp.status_code == 200
            fail_body = fail_resp.json()
            assert fail_body["accepted"] is True
            task_id = fail_body["task_id"]
            sid1 = fail_body["advisor_session_id"]

            created, created_seen = ws_collect_until(
                ws,
                lambda m: m.get("type") == "task_created" and m.get("task_id") == task_id,
                timeout=5,
                sink=all_seen,
            )
            assert created["advisor_session_id"] == sid1
            assert created["gemini_session_id"] == sid1
            assert created["ag_session_id"] == "ag-ws-1"
            assert created["trigger_type"] == "hook"
            assert created["business_event"] == "test_failed"
            assert created["review_state"] == "PENDING_TRIGGER"
            assert created["boot_id"] == h.daemon.boot_id
            assert isinstance(created["payload"], dict)

            orb_msg, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "orb_state_changed"
                and m.get("advisor_session_id") == sid1,
                timeout=5,
                sink=all_seen,
            )
            assert orb_msg["state"] == "PENDING_REVIEW"
            assert orb_msg["session_pending_count"] >= 1

            # Compression held everywhere on the wire.
            all_seen_text = json.dumps(all_seen, ensure_ascii=False)
            assert FAKE_SECRET not in all_seen_text
            assert "H" * 100 not in all_seen_text
            assert "[REDACTED:" in all_seen_text
            input_logs = [
                m
                for m in all_seen
                if m.get("type") == "process_log_appended"
                and m.get("log_type") == "ag_input"
                and (m.get("detail") or {}).get("task_id") == task_id
            ]
            assert input_logs
            assert input_logs[0]["detail"]["compression"]["error_lines_kept"] == 40
            assert input_logs[0]["detail"]["compression"]["full_payload_persisted"] is False

            # Create a second session through SessionStart (creates session, ignored in key_only).
            start_resp = post_hook(
                h, hook_payload("SessionStart", conv="ag-ws-2", workspace=h.repo)
            )
            assert start_resp.status_code == 200
            second_body = start_resp.json()
            sid2 = second_body["advisor_session_id"]
            assert sid2 and sid2 != sid1
            # Drain any queued ignored-event log from the SessionStart ignore.
            try:
                while True:
                    ws_recv_msg(ws, timeout=0.15)
            except TimeoutError:
                pass

            # switch_session command.
            ws.send(json.dumps({"type": "switch_session", "advisor_session_id": sid2}))
            switched, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "session_switched"
                and m.get("advisor_session_id") == sid2,
                timeout=4,
                sink=all_seen,
            )
            assert switched["active_session_id"] == sid2
            assert h.daemon.get_active_session_id() == sid2

            # set_auto_submit_mode command emits session_mode_changed.
            ws.send(
                json.dumps(
                    {
                        "type": "set_auto_submit_mode",
                        "advisor_session_id": sid1,
                        "mode": "auto",
                    }
                )
            )
            mode_msg, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "session_mode_changed"
                and m.get("advisor_session_id") == sid1,
                timeout=4,
                sink=all_seen,
            )
            assert mode_msg["auto_submit_mode"] == "auto"
            assert h.daemon.db.get_session(sid1)["auto_submit_mode"] == "auto"

            # Invalid mode, unknown command, invalid JSON all return explicit errors.
            ws.send(
                json.dumps(
                    {
                        "type": "set_auto_submit_mode",
                        "advisor_session_id": sid1,
                        "mode": "not-a-mode",
                    }
                )
            )
            err_mode, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "error",
                timeout=4,
                sink=all_seen,
            )
            assert err_mode["error"] == "INVALID_MODE"
            assert h.daemon.db.get_session(sid1)["auto_submit_mode"] == "auto"

            ws.send(json.dumps({"type": "unknown_cmd"}))
            err_unknown, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "error" and m.get("error") == "UNKNOWN_COMMAND",
                timeout=4,
                sink=all_seen,
            )
            assert err_unknown["seq"] == 0

            ws.send("this is not json")
            err_json, _ = ws_collect_until(
                ws,
                lambda m: m.get("type") == "error" and m.get("error") == "INVALID_JSON",
                timeout=4,
                sink=all_seen,
            )
            assert err_json["seq"] == 0

            ws.send(json.dumps({"type": "request_full_resync"}))
            req_resync, _ = ws_collect_until(
                ws, lambda m: m.get("type") == "full_resync", timeout=4, sink=all_seen
            )
            assert req_resync["active_session_id"] == sid2
            assert any(s["advisor_session_id"] == sid2 for s in req_resync["sessions"])
            assert any(t["task_id"] == task_id for t in req_resync["pending_tasks"])
            assert not any(m.get("type") == "hook_ignored" for m in all_seen)
        finally:
            ws_close_quiet(ws)


def test_websocket_auth_timeout_and_replay_same_vs_wrong_boot(tmp_path: Path):
    with running_harness(tmp_path, serve=True) as h:
        # No first frame within 2s -> close 4001.
        ws = ws_open_local(h)
        try:
            ws_expect_close_code(ws, 4001, timeout=4.5)
        finally:
            ws_close_quiet(ws)

        ws1 = ws_open_local(h)
        try:
            ws1.send(json.dumps(build_auth_frame(h.local_token)))
            auth, _ = ws_collect_until(ws1, lambda m: m.get("type") == "auth_ok", timeout=4)
            resync, _ = ws_collect_until(
                ws1, lambda m: m.get("type") == "full_resync", timeout=4
            )
            boot_id = auth["boot_id"]
            last_seq = int(resync["seq"])
        finally:
            ws_close_quiet(ws1)
        time.sleep(0.1)

        # New event while the UI is disconnected.
        missed = h.daemon.hook_filter.handle_event(
            hook_payload(
                "PostToolUse",
                conv="ag-replay",
                workspace=h.repo,
                tool_name="run_command",
                error="E   missed while offline",
            )
        )
        assert missed["accepted"] is True
        missed_task_id = missed["task_id"]

        # Same boot_id + cursor replays from the journal instead of full_resync.
        ws2 = ws_open_local(h)
        try:
            ws2.send(json.dumps(build_auth_frame(h.local_token, boot_id, last_seq)))
            auth2, seen2 = ws_collect_until(
                ws2, lambda m: m.get("type") == "auth_ok", timeout=4
            )
            assert auth2["boot_id"] == boot_id
            replayed, replay_seen = ws_collect_until(
                ws2,
                lambda m: m.get("type") == "task_created"
                and m.get("task_id") == missed_task_id,
                timeout=5,
            )
            assert replayed["boot_id"] == boot_id
            assert replayed["payload"]["task_id"] == missed_task_id
            assert not any(m.get("type") == "full_resync" for m in seen2 + replay_seen)
        finally:
            ws_close_quiet(ws2)

        # Wrong boot_id forces a full_resync.
        ws3 = ws_open_local(h)
        try:
            ws3.send(
                json.dumps(
                    build_auth_frame(h.local_token, "other-boot-id", last_seq)
                )
            )
            ws_collect_until(ws3, lambda m: m.get("type") == "auth_ok", timeout=4)
            full, _ = ws_collect_until(
                ws3, lambda m: m.get("type") == "full_resync", timeout=4
            )
            assert full["boot_id"] == h.daemon.boot_id
            assert any(t["task_id"] == missed_task_id for t in full["pending_tasks"])
        finally:
            ws_close_quiet(ws3)

        # >1000 backlog rows makes replay_ws_messages explicitly fall back to None.
        from daemon import main as _main_module

        orig_list_events = h.daemon.db.list_events
        try:
            rows = [
                {
                    "seq": i,
                    "event_type": "daemon_started",
                    "payload_json": "{}",
                    "created_at": "2026-01-01T00:00:00Z",
                    "advisor_session_id": None,
                    "workspace_id": None,
                }
                for i in range(1, 1002)
            ]
            h.daemon.db.list_events = lambda *a, **kw: rows  # type: ignore[method-assign]
            assert h.daemon.replay_ws_messages(0) is None
        finally:
            h.daemon.db.list_events = orig_list_events  # type: ignore[method-assign]
        assert _main_module.AdvisorDaemon is AdvisorDaemon


# ---------------------------------------------------------------------------
# UI state store
# ---------------------------------------------------------------------------


def test_state_store_connection_seq_boot_dedup_and_log_dedup():
    store = AdvisorStateStore()
    assert store.connection_status == "disconnected"
    assert store.is_connected is False
    assert store.orb_state == ORB_OFFLINE
    assert store.current_trigger_prompt() == "@顾问 审阅"
    assert len(store.hover_lines()) == 3
    assert normalize_orb_state("pending_review") == ORB_PENDING_REVIEW
    assert normalize_orb_state("nonsense") is None

    calls: list[int] = []
    store.add_listener(lambda: calls.append(1))

    auth = {
        "type": "auth_ok",
        "seq": 0,
        "boot_id": "boot-1",
        "active_session_id": "s1",
        "gemini_session_id": "s1",
        "sessions_summary": [
            {
                "advisor_session_id": "s1",
                "ag_session_id": "ag-1",
                "gemini_chat_url": "https://gemini.google.com/app/c1",
                "auto_submit_mode": "auto",
                "pending_count": 0,
            }
        ],
        "pending_count": 0,
        "background_pending_count": 0,
        "tunnel_status": {"running": False},
        "paused_writes": False,
    }
    assert store.apply_message(auth) is True
    assert store.is_connected is True
    assert store.boot_id == "boot-1"
    assert store.active_session_id == "s1"
    assert store.orb_state == ORB_IDLE
    assert store.auto_submit_mode == "auto"
    assert store.tunnel_running is False
    assert store.paused_writes is False
    assert len(calls) == 1

    created = {
        "type": "task_created",
        "seq": 5,
        "boot_id": "boot-1",
        "advisor_session_id": "s1",
        "task_id": "t1",
        "generation": 1,
        "review_state": "PENDING_TRIGGER",
        "snapshot_hash": "a" * 64,
        "created_at": "2026-01-01T00:00:05Z",
    }
    assert store.apply_message(created) is True
    assert store.pending_count == 1
    assert store.active_pending_count == 1
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t1"
    assert len(calls) == 2

    # Duplicate and stale sequence numbers are strictly ignored.
    assert store.apply_message(dict(created)) is False
    assert store.apply_message({**created, "seq": 4, "task_id": "t-old-seq"}) is False
    assert "t-old-seq" not in store.tasks
    assert store.pending_count == 1
    assert len(calls) == 2

    # Events from a previous boot must never contaminate state.
    stale_boot = {**created, "seq": 99, "boot_id": "boot-old", "task_id": "t-old-boot"}
    assert store.apply_message(stale_boot) is False
    assert "t-old-boot" not in store.tasks
    assert store.boot_id == "boot-1"

    # Command errors surface via last_error without breaking connection state.
    assert store.apply_message({"type": "error", "message": "INVALID_MODE"}) is True
    assert store.last_error == "INVALID_MODE"

    # Connection status changes drive the OFFLINE orb state.
    store.set_connection_status("connecting")
    assert store.is_connected is False
    assert store.orb_state == ORB_OFFLINE
    store.set_connected(True)
    assert store.orb_state == ORB_PENDING_REVIEW
    store.mark_disconnected("daemon gone")
    assert store.connection_status == "disconnected"
    assert store.last_error == "daemon gone"
    assert store.orb_state == ORB_OFFLINE
    store.set_connected(True)
    assert store.orb_state == ORB_PENDING_REVIEW

    # New boot via auth_ok resets state and cursor.
    new_auth = {
        "type": "auth_ok",
        "seq": 0,
        "boot_id": "boot-2",
        "active_session_id": "s2",
        "gemini_session_id": "s2",
        "sessions_summary": [{"advisor_session_id": "s2", "ag_session_id": "ag-2"}],
        "pending_count": 0,
    }
    assert store.apply_message(new_auth) is True
    assert store.boot_id == "boot-2"
    assert store.last_seq == 0
    assert store.active_session_id == "s2"
    assert store.pending_count == 0
    assert store.tasks == {}
    assert "s1" not in store.sessions
    assert store.orb_state == ORB_IDLE
    assert store.apply_message({**created, "seq": 1, "boot_id": "boot-1", "task_id": "t2"}) is False
    assert "t2" not in store.tasks

    # process_log_appended dedups by log_id even across new seq numbers.
    log1 = {
        "type": "process_log_appended",
        "seq": 1,
        "boot_id": "boot-2",
        "log_id": 100,
        "log_type": "ag_input",
        "title": "first",
        "detail": {},
    }
    assert store.apply_message(log1) is True
    assert len(store.recent_logs) == 1
    dup_log = {**log1, "seq": 2, "title": "duplicate"}
    assert store.apply_message(dup_log) is False
    assert len(store.recent_logs) == 1
    assert store.recent_logs[0]["title"] == "first"
    assert store.last_seq == 2


def test_state_store_multisession_isolation_orb_transitions_and_pass_validation():
    store = AdvisorStateStore()
    seq = [0]

    def push(msg: dict[str, Any]) -> bool:
        seq[0] += 1
        payload = {"boot_id": "boot-ui", "seq": seq[0]}
        payload.update(msg)
        return store.apply_message(payload)

    assert store.apply_message(
        {
            "type": "auth_ok",
            "seq": 0,
            "boot_id": "boot-ui",
            "active_session_id": "s1",
            "gemini_session_id": "s1",
            "sessions_summary": [
                {
                    "advisor_session_id": "s1",
                    "ag_session_id": "ag-1",
                    "title": "Repo A",
                    "gemini_chat_url": "https://gemini.google.com/app/s1",
                    "auto_submit_mode": "key_only",
                    "pending_count": 0,
                    "current_generation": 1,
                },
                {
                    "advisor_session_id": "s2",
                    "ag_session_id": "ag-2",
                    "title": "Repo B",
                    "gemini_chat_url": "https://gemini.google.com/app/s2",
                    "auto_submit_mode": "auto",
                    "pending_count": 0,
                    "current_generation": 1,
                },
            ],
            "tunnel_status": {
                "running": True,
                "provider": "cloudflare",
                "public_url": "https://demo.trycloudflare.com",
                "remote_mcp_url": "https://demo.trycloudflare.com/mcp",
            },
            "paused_writes": False,
        }
    ) is True
    assert store.tunnel_running is True
    assert "ag-1" in store.hover_lines()[0] and "已绑定" in store.hover_lines()[0]
    assert store.hover_lines()[1] == "待审: 0 (后台其他会话待审: 0)"
    assert store.hover_lines()[2] == "终审: 无有效 PASS"

    # Active session s1 gets a pending task.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "task_id": "t1",
            "generation": 1,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff",
            "created_at": "2026-01-01T00:00:01Z",
        }
    )
    assert store.pending_count == 1 and store.active_pending_count == 1
    assert store.background_pending_count == 0
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t1"
    assert store.hover_lines()[1] == "待审: 1 (后台其他会话待审: 0)"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (111122223333)"

    # Background session s2 gets a task: active UI stays pinned to s1.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s2",
            "ag_session_id": "ag-2",
            "task_id": "t-bg",
            "generation": 1,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "aaaabbbbccccddddeeeeffff1111222233334444555566667777888899990000",
            "created_at": "2026-01-01T00:00:02Z",
        }
    )
    assert store.active_session_id == "s1"
    assert store.pending_count == 2
    assert store.active_pending_count == 1
    assert store.background_pending_count == 1
    assert store.current_trigger_prompt() == "@顾问 审阅 t1"
    assert "ag-1" in store.hover_lines()[0]
    assert store.hover_lines()[1] == "待审: 1 (后台其他会话待审: 1)"
    assert store.orb_state == ORB_PENDING_REVIEW

    # Server orb hint for the background session must not leak into the active orb.
    assert push(
        {
            "type": "orb_state_changed",
            "advisor_session_id": "s2",
            "state": "BLOCKED",
            "pending_count": 2,
            "session_pending_count": 1,
            "background_pending_count": 1,
        }
    )
    assert store.orb_state == ORB_PENDING_REVIEW

    # Switch to s2 -> server hint now applies; hover shows s2's binding.
    assert push(
        {
            "type": "session_switched",
            "advisor_session_id": "s2",
            "ag_session_id": "ag-2",
            "active_session_id": "s2",
            "gemini_chat_url": "https://gemini.google.com/app/s2",
        }
    )
    assert store.active_session_id == "s2"
    assert store.active_pending_count == 1
    assert store.background_pending_count == 1
    assert store.orb_state == ORB_BLOCKED
    assert store.current_trigger_prompt() == "@顾问 审阅 t-bg"
    assert "ag-2" in store.hover_lines()[0] and "已绑定" in store.hover_lines()[0]
    assert store.hover_lines()[1] == "待审: 1 (后台其他会话待审: 1)"

    # Any task event clears the server orb override and recomputes locally.
    assert push(
        {
            "type": "task_state_changed",
            "advisor_session_id": "s2",
            "task_id": "t-bg",
            "review_state": "GEMINI_READING",
        }
    )
    assert store.orb_state == ORB_GEMINI_READING
    assert store.current_trigger_prompt() == "@顾问 审阅 t-bg"

    # Background task finishes with a valid confirmed PASS.
    assert push(
        {
            "type": "verdict_ready",
            "advisor_session_id": "s2",
            "task_id": "t-bg",
            "review_state": "READY",
            "verdict": "PASS",
            "user_confirmed": True,
            "generation": 1,
            "snapshot_hash": "aaaabbbbccccddddeeeeffff1111222233334444555566667777888899990000",
            "summary_one_line": "looks good",
            "advice_for_ag": "ship it",
            "issues": [],
        }
    )
    assert store.active_pending_count == 0
    assert store.background_pending_count == 1
    assert store.orb_state == ORB_IDLE
    assert store.has_valid_pass is True
    assert store.latest_verdict is not None
    assert store.latest_verdict["task_id"] == "t-bg"
    assert store.current_trigger_prompt() == "@顾问 审阅"
    assert store.hover_lines()[2] == "终审: 已有有效 PASS (aaaabbbbcccc)"

    # Switch back to s1: verdicts and valid PASS remain isolated per session.
    assert push(
        {
            "type": "session_switched",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "active_session_id": "s1",
            "gemini_chat_url": "https://gemini.google.com/app/s1",
        }
    )
    assert store.active_session_id == "s1"
    assert store.active_pending_count == 1
    assert store.background_pending_count == 0
    assert store.has_valid_pass is False
    assert store.latest_verdict is None
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t1"
    assert "ag-1" in store.hover_lines()[0]
    assert store.hover_lines()[1] == "待审: 1 (后台其他会话待审: 0)"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (111122223333)"

    # Active task lifecycle: PENDING -> GEMINI_READING -> WARN/READY -> IDLE.
    assert push({"type": "task_state_changed", "advisor_session_id": "s1", "task_id": "t1", "review_state": "GEMINI_READING"})
    assert store.orb_state == ORB_GEMINI_READING
    assert store.current_trigger_prompt() == "@顾问 审阅 t1"
    assert push(
        {
            "type": "verdict_ready",
            "advisor_session_id": "s1",
            "task_id": "t1",
            "review_state": "READY",
            "verdict": "WARN",
            "user_confirmed": True,
            "generation": 1,
            "snapshot_hash": "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff",
            "summary_one_line": "minor issue",
            "advice_for_ag": "consider cleanup",
            "issues": [],
        }
    )
    assert store.active_pending_count == 0
    assert store.orb_state == ORB_IDLE
    assert store.has_valid_pass is False
    assert store.latest_verdict["verdict"] == "WARN"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (111122223333)"

    # New generation t2 arrives.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "task_id": "t2",
            "generation": 2,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "9999888877776666555544443333222211110000aaaabbbbccccddddeeeeffff",
            "created_at": "2026-01-01T00:00:10Z",
        }
    )
    assert store.active_pending_count == 1
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t2"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (999988887777)"

    # Newer generation t3 supersedes pending t2: pending count must stay 1.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "task_id": "t3",
            "generation": 3,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "555544443333222211110000aaaabbbbccccddddeeeeffff9999888877776666",
            "created_at": "2026-01-01T00:00:11Z",
        }
    )
    assert store.active_pending_count == 1
    assert store.pending_count == 1
    assert store.tasks["t2"]["review_state"] == "STALE"
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t3"
    assert store.hover_lines()[1] == "待审: 1 (后台其他会话待审: 0)"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (555544443333)"

    # BLOCK verdict -> BLOCKED orb.
    assert push(
        {
            "type": "verdict_ready",
            "advisor_session_id": "s1",
            "task_id": "t3",
            "review_state": "READY",
            "verdict": "BLOCK",
            "user_confirmed": True,
            "generation": 3,
            "snapshot_hash": "555544443333222211110000aaaabbbbccccddddeeeeffff9999888877776666",
            "summary_one_line": "must fix",
            "advice_for_ag": "do not ship",
            "issues": [],
        }
    )
    assert store.active_pending_count == 0
    assert store.orb_state == ORB_BLOCKED
    assert store.latest_verdict["verdict"] == "BLOCK"
    assert store.has_valid_pass is False

    # A fresh generation resets the old generation's BLOCK state.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "task_id": "t4",
            "generation": 4,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "77776666555544443333222211110000aaaabbbbccccddddeeeeffff99998888",
            "created_at": "2026-01-01T00:00:12Z",
        }
    )
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.active_pending_count == 1
    assert store.current_trigger_prompt() == "@顾问 审阅 t4"

    # PASS without user_confirmed is not a valid PASS.
    assert push(
        {
            "type": "verdict_ready",
            "advisor_session_id": "s1",
            "task_id": "t4",
            "review_state": "READY",
            "verdict": "PASS",
            "user_confirmed": False,
            "generation": 4,
            "snapshot_hash": "77776666555544443333222211110000aaaabbbbccccddddeeeeffff99998888",
        }
    )
    assert store.has_valid_pass is False
    assert store.orb_state == ORB_IDLE
    assert store.hover_lines()[2].startswith("终审: 无有效 PASS")
    assert store.latest_verdict["user_confirmed"] is False

    # Confirmed PASS matching generation+hash becomes a valid PASS.
    assert push(
        {
            "type": "verdict_ready",
            "advisor_session_id": "s1",
            "task_id": "t4",
            "review_state": "READY",
            "verdict": "PASS",
            "user_confirmed": True,
            "generation": 4,
            "snapshot_hash": "77776666555544443333222211110000aaaabbbbccccddddeeeeffff99998888",
        }
    )
    assert store.has_valid_pass is True
    assert store.orb_state == ORB_IDLE
    assert store.hover_lines()[2] == "终审: 已有有效 PASS (777766665555)"

    # New snapshot/task invalidates the previous PASS.
    assert push(
        {
            "type": "task_created",
            "advisor_session_id": "s1",
            "ag_session_id": "ag-1",
            "task_id": "t5",
            "generation": 5,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "888877776666555544443333222211110000aaaabbbbccccddddeeeeffff9999",
            "created_at": "2026-01-01T00:00:13Z",
        }
    )
    assert store.has_valid_pass is False
    assert store.orb_state == ORB_PENDING_REVIEW
    assert store.current_trigger_prompt() == "@顾问 审阅 t5"
    assert store.hover_lines()[2] == "终审: 无有效 PASS (888877776666)"

    # Tunnel / mode events and HTTP refresh helpers.
    assert push(
        {
            "type": "tunnel_state_changed",
            "running": False,
            "status": "stopped",
            "provider": None,
            "public_url": None,
            "remote_mcp_url": None,
        }
    )
    assert store.tunnel_running is False
    assert push(
        {
            "type": "session_mode_changed",
            "advisor_session_id": "s1",
            "auto_submit_mode": "paused",
        }
    )
    assert store.auto_submit_mode == "paused"
    assert store.apply_tunnel_payload(
        {"running": True, "provider": "tailscale", "public_url": "https://t.ts.net"}
    )
    assert store.tunnel_running is True
    assert store.tunnel_status["provider"] == "tailscale"
    assert store.apply_session_update(
        {"advisor_session_id": "s1", "gemini_chat_url": "https://gemini.google.com/app/new"}
    )
    assert store.gemini_chat_url == "https://gemini.google.com/app/new"
    assert store.active_session_id == "s1"
    assert "已绑定" in store.hover_lines()[0]

    # fresh daemon starting with no active session adopts the first created session.
    fresh = AdvisorStateStore()
    fresh.apply_message(
        {
            "type": "auth_ok",
            "seq": 0,
            "boot_id": "boot-fresh",
            "active_session_id": None,
            "sessions_summary": [],
        }
    )
    assert fresh.active_session_id is None
    fresh.apply_message(
        {
            "type": "task_created",
            "seq": 1,
            "boot_id": "boot-fresh",
            "advisor_session_id": "s-fresh",
            "ag_session_id": "ag-fresh",
            "task_id": "t-fresh",
            "generation": 1,
            "review_state": "PENDING_TRIGGER",
            "snapshot_hash": "f" * 64,
        }
    )
    assert fresh.active_session_id == "s-fresh"
    assert fresh.orb_state == ORB_PENDING_REVIEW
    assert fresh.current_trigger_prompt() == "@顾问 审阅 t-fresh"

    # full_resync seeds multi-session pending tasks and latest verdict/logs.
    resync = AdvisorStateStore()
    assert resync.apply_message(
        {
            "type": "full_resync",
            "seq": 42,
            "boot_id": "boot-resync",
            "active_session_id": "s1",
            "gemini_session_id": "s1",
            "sessions": [
                {
                    "advisor_session_id": "s1",
                    "ag_session_id": "ag-1",
                    "gemini_chat_url": "https://gemini.google.com/app/s1",
                    "current_generation": 2,
                    "pending_count": 1,
                },
                {
                    "advisor_session_id": "s2",
                    "ag_session_id": "ag-2",
                    "current_generation": 1,
                    "pending_count": 1,
                },
            ],
            "pending_tasks": [
                {
                    "task_id": "t-s1",
                    "advisor_session_id": "s1",
                    "ag_session_id": "ag-1",
                    "generation": 2,
                    "review_state": "PENDING_TRIGGER",
                    "snapshot_hash": "1" * 64,
                },
                {
                    "task_id": "t-s2",
                    "advisor_session_id": "s2",
                    "ag_session_id": "ag-2",
                    "generation": 1,
                    "review_state": "PENDING_TRIGGER",
                    "snapshot_hash": "2" * 64,
                },
            ],
            "recent_logs": [
                {"log_id": 1, "log_type": "ag_input", "title": "one", "detail": {}},
                {"log_id": 2, "log_type": "auth_event", "title": "two", "detail": {}},
            ],
            "latest_verdict": {"task_id": "t-s1", "verdict": "WARN"},
            "tunnel_status": {"running": True, "provider": "cloudflare"},
            "paused_writes": True,
        }
    ) is True
    assert resync.is_connected is True
    assert resync.boot_id == "boot-resync"
    assert resync.last_seq == 42
    assert resync.active_session_id == "s1"
    assert resync.pending_count == 2
    assert resync.active_pending_count == 1
    assert resync.background_pending_count == 1
    assert resync.orb_state == ORB_PENDING_REVIEW
    assert resync.current_trigger_prompt() == "@顾问 审阅 t-s1"
    assert resync.hover_lines()[1] == "待审: 1 (后台其他会话待审: 1)"
    assert resync.paused_writes is True
    assert resync.tunnel_running is True
    assert [row["log_id"] for row in resync.recent_logs] == [2, 1]
    assert resync.latest_verdict == {"task_id": "t-s1", "verdict": "WARN"}
    assert resync.fork_handoff_prompt() == "@顾问 保存交接快照 ag-1"

    # fork_confirmation remains scoped to its session.
    assert resync.apply_message(
        {
            "type": "fork_confirmation_needed",
            "seq": 43,
            "boot_id": "boot-resync",
            "advisor_session_id": "s2",
            "reason": "new session",
        }
    )
    assert resync.fork_confirmation is None
    assert resync.apply_message(
        {
            "type": "session_switched",
            "seq": 44,
            "boot_id": "boot-resync",
            "advisor_session_id": "s2",
            "active_session_id": "s2",
        }
    )
    assert resync.fork_confirmation is not None
    assert resync.fork_confirmation["reason"] == "new session"


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------


def test_ws_client_helpers_and_runtime_validation(tmp_path: Path):
    assert [reconnect_delay(i) for i in range(1, 8)] == [1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 15.0]
    assert reconnect_delay(0) == 1.0
    assert reconnect_delay(-3) == 1.0
    assert reconnect_delay("bad") == 1.0  # type: ignore[arg-type]
    assert reconnect_delay(4, cap=5.0) == 5.0
    assert backoff_delay is reconnect_delay

    frame = build_auth_frame("tok", None, -5)
    assert frame == {
        "type": "auth",
        "token": "tok",
        "protocol_version": PROTOCOL_VERSION,
        "last_boot_id": "",
        "last_seq": 0,
    }
    frame2 = build_auth_frame("tok2", "boot-1", 9, protocol_version=3)
    assert frame2["last_boot_id"] == "boot-1" and frame2["last_seq"] == 9
    assert frame2["protocol_version"] == 3

    explicit = tmp_path / "explicit.json"
    assert resolve_runtime_path(explicit, env={"AG_ADVISOR_HOME": str(tmp_path / "h")}) == explicit
    assert resolve_runtime_path(
        None, env={"AG_ADVISOR_RUNTIME_PATH": str(tmp_path / "r.json"), "AG_ADVISOR_HOME": "C:/x"}
    ) == tmp_path / "r.json"
    assert resolve_runtime_path(None, env={"AG_ADVISOR_HOME": str(tmp_path / "home")}) == (
        tmp_path / "home" / "runtime.json"
    )

    with pytest.raises(RuntimeNotAvailableError):
        load_runtime(tmp_path / "missing.json")
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(RuntimeNotAvailableError):
        load_runtime(bad_json)
    for name, doc in {
        "array.json": [],
        "remote_host.json": {"host": "0.0.0.0", "local_port": 12345, "local_token": "t"},
        "bad_port_bool.json": {"host": "127.0.0.1", "local_port": True, "local_token": "t"},
        "bad_port_zero.json": {"host": "127.0.0.1", "local_port": 0, "local_token": "t"},
        "bad_port_high.json": {"host": "127.0.0.1", "local_port": 70000, "local_token": "t"},
        "no_token.json": {"host": "127.0.0.1", "local_port": 12345, "local_token": " "},
    }.items():
        path = tmp_path / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(RuntimeNotAvailableError):
            load_runtime(path)

    good = tmp_path / "good.json"
    good.write_text(
        json.dumps({"host": "localhost", "local_port": 23456, "local_token": " secret-tok "}),
        encoding="utf-8",
    )
    runtime = load_runtime(good)
    assert runtime["host"] == "127.0.0.1"
    assert runtime["local_token"] == "secret-tok"
    assert runtime["ws_url"] == "ws://127.0.0.1:23456/ws"
    assert runtime["local_base_url"] == "http://127.0.0.1:23456"
    assert runtime["protocol_version"] == PROTOCOL_VERSION
    assert build_ws_url(runtime) == "ws://127.0.0.1:23456/ws"
    with pytest.raises(RuntimeNotAvailableError):
        build_ws_url({"local_port": False})
    with pytest.raises(RuntimeNotAvailableError):
        build_ws_url({"local_port": 0})

    # hook_forwarder runtime parser enforces local-only Host/port/token too.
    assert hook_forwarder.read_runtime(good) == ("127.0.0.1", 23456, "secret-tok")
    remote = tmp_path / "remote.json"
    remote.write_text(
        json.dumps({"host": "evil.example", "local_port": 23456, "local_token": "t"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        hook_forwarder.read_runtime(remote)
    with pytest.raises(ValueError):
        hook_forwarder.read_runtime(tmp_path / "missing-runtime.json")


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_ws_client_real_connect_events_commands_and_replay(tmp_path: Path):
    with running_harness(tmp_path, serve=True) as h:
        statuses: list[tuple[str, Any]] = []
        messages: list[dict[str, Any]] = []
        errors: list[str] = []
        lock = threading.Lock()

        def on_message(message: dict[str, Any]) -> None:
            with lock:
                messages.append(message)

        def on_status(status: str, detail: Any = None) -> None:
            with lock:
                statuses.append((status, detail))

        def on_error(error: str) -> None:
            with lock:
                errors.append(error)

        def snapshot() -> list[dict[str, Any]]:
            with lock:
                return list(messages)

        client = AdvisorWsClient(
            runtime_path=str(h.runtime_path),
            on_message=on_message,
            on_status=on_status,
            on_error=on_error,
            reconnect=True,
            open_timeout=2.0,
            close_timeout=1.0,
            recv_timeout=0.1,
        )
        client.start()
        try:
            assert client.wait_connected(5.0), f"statuses={statuses} errors={errors}"
            assert _wait_until(
                lambda: any(m.get("type") == "full_resync" for m in snapshot()), 5.0
            )
            msgs = snapshot()
            assert any(m.get("type") == "auth_ok" for m in msgs)
            assert any(t == "connecting" for t, _ in statuses)
            assert any(t == "connected" for t, _ in statuses)
            assert client.last_boot_id == h.daemon.boot_id
            assert client.last_seq >= 1

            # Live hook event after connecting.
            fail1 = post_hook(
                h,
                hook_payload(
                    "PostToolUse",
                    conv="ag-wsclient",
                    workspace=h.repo,
                    tool_name="run_command",
                    error="E   first failure",
                ),
            )
            assert fail1.status_code == 200
            body1 = fail1.json()
            assert body1["accepted"] is True
            task1 = body1["task_id"]
            sid = body1["advisor_session_id"]
            assert _wait_until(
                lambda: any(
                    m.get("type") == "task_created" and m.get("task_id") == task1
                    for m in snapshot()
                ),
                5.0,
            )

            # Outbox command round-trips through daemon -> WS event.
            client.send_command(
                {"type": "set_auto_submit_mode", "advisor_session_id": sid, "mode": "auto"}
            )
            assert _wait_until(
                lambda: any(
                    m.get("type") == "session_mode_changed"
                    and m.get("advisor_session_id") == sid
                    and m.get("auto_submit_mode") == "auto"
                    for m in snapshot()
                ),
                5.0,
            ), f"statuses={statuses} errors={errors}"
            assert h.daemon.db.get_session(sid)["auto_submit_mode"] == "auto"
            assert client.last_seq >= 1

            # Disconnect, append a missed event, then resume same client.
            client.stop(timeout=3.0)
            assert not client.is_running
            assert not client.is_connected
            fail2 = post_hook(
                h,
                hook_payload(
                    "PostToolUse",
                    conv="ag-wsclient",
                    workspace=h.repo,
                    tool_name="run_command",
                    error="E   missed while disconnected",
                ),
            )
            assert fail2.status_code == 200
            body2 = fail2.json()
            assert body2["action"] == "task_created"
            missed_task = body2["task_id"]
            assert missed_task != task1

            before_restart = len(snapshot())
            client.start()
            assert client.wait_connected(5.0), f"statuses={statuses} errors={errors}"
            assert _wait_until(
                lambda: any(
                    m.get("type") == "task_created" and m.get("task_id") == missed_task
                    for m in snapshot()[before_restart:]
                ),
                5.0,
            ), f"statuses={statuses} errors={errors}"
            resumed = snapshot()[before_restart:]
            assert any(m.get("type") == "auth_ok" for m in resumed)
            assert not any(m.get("type") == "full_resync" for m in resumed)
            assert client.last_boot_id == h.daemon.boot_id
            assert not errors, f"unexpected WS client errors: {errors}"
        finally:
            client.stop(timeout=3.0)


def test_ws_client_missing_runtime_and_token_redaction(tmp_path: Path):
    statuses: list[tuple[str, Any]] = []
    errors: list[str] = []
    client = AdvisorWsClient(
        runtime_path=str(tmp_path / "missing-runtime.json"),
        reconnect=False,
        open_timeout=0.5,
        on_status=lambda status, detail=None: statuses.append((status, detail)),
        on_error=errors.append,
    )
    client.start()
    try:
        assert _wait_until(lambda: not client.is_running, timeout=3.0)
        assert not client.is_connected
        assert any(t == "connecting" for t, _ in statuses)
        assert any(t == "disconnected" for t, _ in statuses)
        assert errors and "runtime.json not found" in errors[0]
    finally:
        client.stop(timeout=1.0)

    secret_token = "super-secret-ws-client-token-abcdef"
    seen_errors: list[str] = []
    seen_statuses: list[tuple[str, Any]] = []

    def failing_factory(url: str, *, open_timeout: float, close_timeout: float) -> Any:
        raise RuntimeError(f"dial failed with token {secret_token} at {url}")

    broken = AdvisorWsClient(
        url="ws://127.0.0.1:9/ws",
        token=secret_token,
        connect_factory=failing_factory,
        reconnect=False,
        on_status=lambda status, detail=None: seen_statuses.append((status, detail)),
        on_error=seen_errors.append,
        open_timeout=0.2,
    )
    broken.start()
    try:
        assert _wait_until(lambda: not broken.is_running, timeout=3.0)
        assert seen_errors
        assert all(secret_token not in err for err in seen_errors)
        assert "[REDACTED]" in seen_errors[0]
        assert any(t == "disconnected" for t, _ in seen_statuses)
        assert all(secret_token not in str(detail) for _, detail in seen_statuses)
    finally:
        broken.stop(timeout=1.0)


# ---------------------------------------------------------------------------
# Window tracker logic (injected Win32 surface)
# ---------------------------------------------------------------------------


def test_window_tracker_visibility_focus_and_url_sanitization():
    assert title_matches("Antigravity - workspace", "antigravity")
    assert title_matches("Gemini - Google Chrome", "gemini")
    assert not title_matches("Notepad", "Antigravity")
    assert not title_matches("", "Antigravity")
    assert not title_matches("Antigravity", "")
    assert not title_matches(None, "Antigravity")  # type: ignore[arg-type]

    assert isinstance(enumerate_windows(), list)

    minimized = [WindowInfo(hwnd=10, title="Antigravity - Project", is_minimized=True, is_visible=True)]
    visible = [WindowInfo(hwnd=11, title="Antigravity - Project", is_minimized=False, is_visible=True)]
    assert should_show_for_keyword(DEFAULT_ANTIGRAVITY_KEYWORD, enumerator=lambda: minimized) is False
    assert should_show_for_keyword(DEFAULT_ANTIGRAVITY_KEYWORD, enumerator=lambda: visible) is True
    assert (
        should_show_for_keyword(
            DEFAULT_ANTIGRAVITY_KEYWORD,
            enumerator=lambda: minimized + visible,
        )
        is True
    )
    assert should_show_for_keyword("NoSuchWindow", enumerator=lambda: visible) is True
    assert should_show_for_keyword(DEFAULT_ANTIGRAVITY_KEYWORD, enumerator=lambda: None) is True
    assert should_show_for_keyword(
        DEFAULT_ANTIGRAVITY_KEYWORD, enumerator=lambda: (_ for _ in ()).throw(RuntimeError("win32 fail"))
    ) is True

    dict_windows = [
        {"hwnd": 1, "title": "Gemini - App", "is_minimized": True, "is_visible": True},
        {"hwnd": 2, "title": "Gemini - Chrome", "is_minimized": False, "is_visible": True},
        {"hwnd": 3, "title": "Other", "is_minimized": False, "is_visible": True},
    ]
    found = find_windows("Gemini", enumerator=lambda: dict_windows)
    assert found is not None and [w.hwnd for w in found] == [1, 2]
    assert find_windows("Gemini", enumerator=lambda: None) is None
    assert find_windows("Gemini", enumerator=lambda: (_ for _ in ()).throw(ValueError("bad"))) is None

    focused_hwnds: list[int] = []
    chosen = focus_window_by_keyword(
        "Gemini",
        enumerator=lambda: dict_windows,
        focus_fn=lambda hwnd: (focused_hwnds.append(hwnd) or True),
    )
    assert chosen is True and focused_hwnds == [2]
    assert (
        focus_window_by_keyword(
            "Gemini",
            enumerator=lambda: [WindowInfo(hwnd=0, title="Gemini")],
            focus_fn=lambda hwnd: True,
        )
        is False
    )
    assert (
        focus_window_by_keyword(
            "Gemini",
            enumerator=lambda: dict_windows,
            focus_fn=lambda hwnd: (_ for _ in ()).throw(RuntimeError("focus failed")),
        )
        is False
    )
    assert focus_window_by_keyword("Absent", enumerator=lambda: visible) is False

    assert sanitize_gemini_url("https://gemini.google.com/app/abc?hl=zh-CN") == (
        "https://gemini.google.com/app/abc?hl=zh-CN"
    )
    for invalid in (
        None,
        123,
        "",
        "http://gemini.google.com/app",
        "javascript:alert(1)",
        "https://user:pass@gemini.google.com/app",
        "https://gemini.google.com:8443/app",
        "https://evil.example/app",
        "https://gemini.google.com.evil.example/app",
        "https://gemini.google.com/app with space",
        "https://gemini.google.com/" + "a" * 2100,
    ):
        assert sanitize_gemini_url(invalid) == TRACKER_DEFAULT_GEMINI_URL == DEFAULT_GEMINI_URL

    opened_urls: list[str] = []
    status = open_gemini_url(
        "https://gemini.google.com/app/abc",
        enumerator=lambda: [WindowInfo(hwnd=22, title="Gemini - Chrome PWA", is_minimized=False)],
        focus_fn=lambda hwnd: (focused_hwnds.append(hwnd) or True),
        opener=lambda url: (opened_urls.append(url) or True),
    )
    assert status == "focused"
    assert opened_urls == []
    assert focused_hwnds[-1] == 22

    status = open_gemini_url(
        "https://gemini.google.com/app/xyz",
        enumerator=lambda: [],
        opener=lambda url: (opened_urls.append(url) or True),
    )
    assert status == "opened"
    assert opened_urls == ["https://gemini.google.com/app/xyz"]

    # Invalid URLs are sanitized to the default Gemini app URL before opening.
    status = open_gemini_url(
        "http://evil.example/phish",
        enumerator=lambda: [],
        opener=lambda url: (opened_urls.append(url) or True),
    )
    assert status == "opened"
    assert opened_urls[-1] == TRACKER_DEFAULT_GEMINI_URL

    # focus_existing=False skips focus and opens directly.
    opened_urls.clear()
    status = open_gemini_url(
        "https://gemini.google.com/app/direct",
        focus_existing=False,
        enumerator=lambda: [WindowInfo(hwnd=22, title="Gemini - PWA", is_minimized=False)],
        opener=lambda url: (opened_urls.append(url) or True),
    )
    assert status == "opened" and opened_urls == ["https://gemini.google.com/app/direct"]
    assert (
        open_gemini_url(
            None,
            enumerator=lambda: [],
            opener=lambda url: False,
        )
        == "failed"
    )
    assert (
        open_gemini_url(
            None,
            enumerator=lambda: [],
            opener=lambda url: (_ for _ in ()).throw(RuntimeError("shell failed")),
        )
        == "failed"
    )

    # WindowTracker calls back only on visibility transitions.
    changes: list[bool] = []
    state = {"minimized": True}
    tracker = WindowTracker(
        "Antigravity",
        on_change=changes.append,
        enumerator=lambda: [
            WindowInfo(
                hwnd=1,
                title="Antigravity",
                is_minimized=state["minimized"],
                is_visible=True,
            )
        ],
        interval=0.4,
    )
    assert tracker.poll_once() is False
    assert changes == [False]
    assert tracker.poll_once() is False
    assert changes == [False]
    state["minimized"] = False
    assert tracker.poll_once() is True
    assert changes == [False, True]
    assert tracker.poll_once() is True
    assert changes == [False, True]


# ---------------------------------------------------------------------------
# PySide6 orb / controller (offscreen)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qapp() -> Iterator[QApplication]:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["advisor-tests"])
    yield app


class _FakeMouseEvent:
    def __init__(
        self,
        x: float,
        y: float,
        *,
        button: Any = Qt.MouseButton.LeftButton,
        buttons: Any = Qt.MouseButton.NoButton,
    ) -> None:
        self._pos = QPointF(x, y)
        self._button = button
        self._buttons = buttons
        self.accepted = False

    def button(self) -> Any:
        return self._button

    def buttons(self) -> Any:
        return self._buttons

    def globalPosition(self) -> QPointF:
        return self._pos

    def accept(self) -> None:
        self.accepted = True

    def ignore(self) -> None:
        self.accepted = False


def test_orb_widget_offscreen_states_hover_menu_and_clicks(qapp: QApplication):
    lines = ["line-1", "line-2", "line-3"]
    orb = OrbWidget(hover_lines_provider=lambda: list(lines))
    try:
        assert orb.width() == ORB_SIZE == 44
        assert orb.height() == ORB_SIZE == 44
        assert orb.sizeHint().width() == 44 and orb.sizeHint().height() == 44
        flags = orb.windowFlags()
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
        assert bool(flags & Qt.WindowType.Tool)
        assert orb.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert orb.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert orb.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert orb.mask() is not None and not orb.mask().isEmpty()

        for state in (
            ORB_IDLE,
            ORB_PENDING_REVIEW,
            ORB_GEMINI_READING,
            ORB_BLOCKED,
            ORB_OFFLINE,
        ):
            orb.set_orb_state(state)
            assert orb.orb_state == state
            assert state in orb.toolTip()
        orb.set_orb_state("not-a-real-state")
        assert orb.orb_state == ORB_IDLE
        orb.set_orb_state("pending_review")
        assert orb.orb_state == ORB_PENDING_REVIEW

        orb.show()
        qapp.processEvents()
        orb.set_orb_state(ORB_PENDING_REVIEW)
        assert orb._timer.isActive()
        orb.set_orb_state(ORB_IDLE)
        assert not orb._timer.isActive()

        orb.show_hover()
        qapp.processEvents()
        assert orb.hover_capsule.lines == lines
        lines[:] = ["new-1", "new-2", "new-3"]
        orb.refresh_hover()
        assert orb.hover_capsule.lines == ["new-1", "new-2", "new-3"]
        orb.leaveEvent(None)
        assert not orb.hover_capsule.isVisible()

        orb.set_tunnel_running(True)
        assert orb.tunnel_running is True
        assert "关闭公网隧道" in orb.build_context_menu().actions()[0].text()
        orb.set_tunnel_running(False)
        assert "开启公网隧道" in orb.build_context_menu().actions()[0].text()

        orb.set_auto_submit_mode("auto")
        assert orb.auto_submit_mode == "auto"
        orb.set_auto_submit_mode("bogus")
        assert orb.auto_submit_mode == "key_only"
        orb.set_workspace_info(
            {"status": "can_add", "path": "C:/demo/workspace", "can_add": True}
        )

        emitted: dict[str, list[Any]] = {
            "tunnel": [],
            "workspace_add": [],
            "console": [],
            "bind": [],
            "pending_prompt": [],
            "fork_prompt": [],
            "modes": [],
            "hide": [],
            "quit": [],
            "left_click": [],
            "drag": [],
        }
        orb.tunnel_toggle_requested.connect(lambda: emitted["tunnel"].append(1))
        orb.workspace_add_current_requested.connect(lambda: emitted["workspace_add"].append(1))
        orb.open_console_requested.connect(lambda: emitted["console"].append(1))
        orb.bind_clipboard_requested.connect(lambda: emitted["bind"].append(1))
        orb.copy_pending_prompt_requested.connect(lambda: emitted["pending_prompt"].append(1))
        orb.copy_fork_prompt_requested.connect(lambda: emitted["fork_prompt"].append(1))
        orb.auto_submit_mode_requested.connect(lambda mode: emitted["modes"].append(mode))
        orb.hide_to_tray_requested.connect(lambda: emitted["hide"].append(1))
        orb.quit_requested.connect(lambda: emitted["quit"].append(1))
        orb.left_click_requested.connect(lambda: emitted["left_click"].append(1))
        orb.drag_finished.connect(lambda x, y: emitted["drag"].append((x, y)))

        menu = orb.build_context_menu()
        top = [action for action in menu.actions() if not action.isSeparator()]
        assert len(top) == 9
        assert [action.data() for action in top] == [
            "tunnel_toggle",
            "workspace_info",
            "workspace_add_current",
            "open_console",
            "bind_clipboard",
            "copy_prompts",
            "auto_mode",
            "hide_to_tray",
            "quit",
        ]
        assert top[1].isEnabled() is False
        assert top[2].isEnabled() is True
        orb.set_auto_submit_mode("auto")
        menu_auto = orb.build_context_menu()
        top_auto = [action for action in menu_auto.actions() if not action.isSeparator()]
        assert MODE_LABELS["auto"] in top_auto[6].text()

        top[0].trigger()
        top[2].trigger()
        top[3].trigger()
        top[4].trigger()
        copy_menu = top[5].menu()
        assert copy_menu is not None
        copy_actions = copy_menu.actions()
        assert [a.data() for a in copy_actions] == ["copy_pending_prompt", "copy_fork_prompt"]
        copy_actions[0].trigger()
        copy_actions[1].trigger()
        mode_menu = top[6].menu()
        assert mode_menu is not None
        mode_actions = mode_menu.actions()
        assert [a.data() for a in mode_actions] == ["mode_auto", "mode_key_only", "mode_paused"]
        for action in mode_actions:
            action.trigger()
        top[7].trigger()
        top[8].trigger()
        assert emitted["tunnel"] == [1]
        assert emitted["workspace_add"] == [1]
        assert emitted["console"] == [1]
        assert emitted["bind"] == [1]
        assert emitted["pending_prompt"] == [1] and emitted["fork_prompt"] == [1]
        assert emitted["modes"] == ["auto", "key_only", "paused"]
        assert emitted["hide"] == [1] and emitted["quit"] == [1]

        # Left click emits on press+release without drag.
        orb.move(100, 100)
        orb.mousePressEvent(_FakeMouseEvent(200, 200))
        orb.mouseReleaseEvent(_FakeMouseEvent(200, 200))
        assert len(emitted["left_click"]) == 1
        assert emitted["drag"] == []

        # Drag beyond threshold moves the orb, snaps to an edge and suppresses click.
        pos_before = orb.pos()
        orb.mousePressEvent(_FakeMouseEvent(200, 200))
        orb.mouseMoveEvent(
            _FakeMouseEvent(270, 235, button=Qt.MouseButton.NoButton, buttons=Qt.MouseButton.LeftButton)
        )
        assert orb.pos() != pos_before
        orb.mouseReleaseEvent(_FakeMouseEvent(270, 235))
        assert len(emitted["left_click"]) == 1
        assert len(emitted["drag"]) == 1
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        avail = screen.availableGeometry()
        left_x = avail.x() + 12
        right_x = avail.x() + avail.width() - ORB_SIZE - 12
        assert orb.x() in {left_x, right_x}
    finally:
        orb.force_close()
        qapp.processEvents()


def test_orb_app_offscreen_end_to_end_with_real_daemon_and_local_api(
    tmp_path: Path, qapp: QApplication
):
    with running_harness(tmp_path, serve=True) as h:
        opened: list[str] = []
        clipboard = {"text": ""}

        def pump_until(predicate: Callable[[], bool], timeout: float = 6.0) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                qapp.processEvents()
                if predicate():
                    return True
                time.sleep(0.02)
            qapp.processEvents()
            return bool(predicate())

        tracker = WindowTracker(
            "Antigravity",
            enumerator=lambda: [WindowInfo(hwnd=1, title="Antigravity", is_minimized=False)],
            interval=60.0,
        )
        app = AdvisorOrbApp(
            runtime_path=str(h.runtime_path),
            start_ws=True,
            window_tracker=tracker,
            url_opener=lambda url: (opened.append(url) or True),
        )
        app._set_clipboard = lambda text: (clipboard.__setitem__("text", str(text)) or True)  # type: ignore[method-assign]
        app._get_clipboard = lambda: clipboard["text"].strip()  # type: ignore[method-assign]

        app.start()
        try:
            assert pump_until(
                lambda: app.state_store.is_connected
                and app.state_store.boot_id == h.daemon.boot_id
            ), f"status={app.state_store.connection_status} err={app.state_store.last_error}"
            assert pump_until(lambda: app.orb.orb_state == ORB_IDLE)

            fail_resp = post_hook(
                h,
                hook_payload(
                    "PostToolUse",
                    conv="ag-ui-e2e",
                    workspace=h.repo,
                    tool_name="run_command",
                    error="E   UI end to end failure",
                ),
            )
            assert fail_resp.status_code == 200
            fail_body = fail_resp.json()
            assert fail_body["accepted"] is True
            task_id = fail_body["task_id"]
            sid = fail_body["advisor_session_id"]

            assert pump_until(
                lambda: app.state_store.current_trigger_prompt() == f"@顾问 审阅 {task_id}"
            ), f"active={app.state_store.active_session_id} pending={app.state_store.pending_count}"
            assert pump_until(lambda: app.orb.orb_state == ORB_PENDING_REVIEW)
            assert app.state_store.active_pending_count == 1
            assert app.state_store.active_session_id == sid

            # Left click copies the trigger prompt and launches Gemini in background.
            clipboard["text"] = ""
            app.orb.left_click_requested.emit()
            assert clipboard["text"] == f"@顾问 审阅 {task_id}"
            assert pump_until(lambda: len(opened) >= 1)
            assert opened[0] == DEFAULT_GEMINI_URL

            # Bind clipboard Gemini URL to the active session.
            gemini_url = "https://gemini.google.com/app/ui123?hl=zh-CN"
            clipboard["text"] = gemini_url
            app.orb.bind_clipboard_requested.emit()
            assert pump_until(lambda: app.state_store.gemini_chat_url == gemini_url)
            assert h.daemon.db.get_session(sid)["gemini_chat_url"] == gemini_url
            assert "已绑定" in app.state_store.hover_lines()[0]

            # Next left click focuses bound Gemini URL.
            clipboard["text"] = ""
            app.orb.left_click_requested.emit()
            assert clipboard["text"] == f"@顾问 审阅 {task_id}"
            assert pump_until(lambda: len(opened) >= 2)
            assert opened[-1] == gemini_url

            # Copy prompts.
            clipboard["text"] = ""
            app.orb.copy_pending_prompt_requested.emit()
            assert clipboard["text"] == f"@顾问 审阅 {task_id}"
            clipboard["text"] = ""
            app.orb.copy_fork_prompt_requested.emit()
            assert clipboard["text"] == "@顾问 保存交接快照 ag-ui-e2e"

            # Mode change via orb signal -> WS command -> daemon -> event -> UI.
            assert app.state_store.auto_submit_mode == "key_only"
            app.orb.auto_submit_mode_requested.emit("auto")
            assert pump_until(lambda: app.state_store.auto_submit_mode == "auto")
            assert h.daemon.db.get_session(sid)["auto_submit_mode"] == "auto"

            # Tunnel toggle via orb signal -> local API -> state store/UI.
            assert app.state_store.tunnel_running is False
            assert app.orb.tunnel_running is False
            app.orb.tunnel_toggle_requested.emit()
            assert pump_until(
                lambda: app.state_store.tunnel_running
                and app.orb.tunnel_running
                and h.tunnel.running
            ), f"store={app.state_store.tunnel_status} err={app.state_store.last_error}"
            app.orb.tunnel_toggle_requested.emit()
            assert pump_until(
                lambda: not app.state_store.tunnel_running
                and not app.orb.tunnel_running
                and not h.tunnel.running
            )

            # Hide-to-tray/restore behavior (also tracker change respects manual hide).
            app.orb.hide_to_tray_requested.emit()
            qapp.processEvents()
            assert app._manual_hidden is True
            assert not app.orb.isVisible()
            app._on_tracker_change(True)
            assert app._manual_hidden is True
            app.restore_orb()
            qapp.processEvents()
            assert app._manual_hidden is False
            assert app.orb.isVisible()

            # Open console action uses the local console URL.
            app.orb.open_console_requested.emit()
            assert pump_until(lambda: any(url.endswith("/console") for url in opened))

            # local_api_request success and sanitized failures.
            status = local_api_request("GET", "/api/status", runtime_path=h.runtime_path)
            assert status["ok"] is True
            assert status["daemon"]["boot_id"] == h.daemon.boot_id
            with pytest.raises(RuntimeError, match="local API error 404"):
                local_api_request(
                    "POST",
                    "/api/sessions/does-not-exist/bind-gemini",
                    {"gemini_chat_url": gemini_url},
                    runtime_path=h.runtime_path,
                )
            with pytest.raises(RuntimeError, match="invalid local API path"):
                local_api_request("GET", "api/status", runtime_path=h.runtime_path)
        finally:
            app.shutdown()
            qapp.processEvents()
        assert h.tunnel.running is False
        assert app.ws_client.is_running is False
        # Second shutdown is a safe no-op.
        app.shutdown()


def test_edit_during_inflight_handoff_forks_generation_and_supersedes_old(tmp_path: Path):
    with running_harness(tmp_path, serve=False) as h:
        now = [1000.0]
        h.daemon.hook_filter._clock = lambda: now[0]
        session = new_session_local(h, "ag-inflight")
        sid = session["advisor_session_id"]
        h.daemon.hook_filter.set_auto_submit_mode(sid, "safe_auto")

        def edit_payload(path: str, step: int) -> dict[str, Any]:
            return hook_payload(
                "PostToolUse",
                conv="ag-inflight",
                workspace=h.repo,
                tool_name="edit_file",
                tool_args={"path": path},
                step=step,
            )

        r1 = h.daemon.hook_filter.handle_event(edit_payload("app.py", 1))
        assert r1["accepted"] is True and r1["action"] == "task_created"
        t1 = r1["task_id"]
        old_handoff = h.daemon.db.get_latest_handoff_by_task(t1)
        assert old_handoff is not None
        hid = old_handoff["handoff_id"]
        h.daemon.auto_handoff._cancel_timer(hid)
        h.daemon.db.update_handoff(
            hid,
            state="DISPATCHED",
            dispatched_at="2026-12-18T00:00:00.000Z",
        )

        (h.repo / "app.py").write_text(
            "def greet():\n    return 'inflight change'\n", encoding="utf-8"
        )
        now[0] += 0.5
        r2 = h.daemon.hook_filter.handle_event(edit_payload("README.md", 2))
        assert r2["accepted"] is True
        assert r2["action"] == "task_created"
        t2 = r2["task_id"]
        assert t2 != t1
        assert r2["generation"] == 2

        old_task = h.daemon.db.get_task(t1)
        assert old_task is not None and old_task["review_state"] == "STALE"
        old_handoff = h.daemon.db.get_handoff(hid)
        assert old_handoff is not None
        assert old_handoff["state"] == "SUPERSEDED"
        assert old_handoff["reason"] == "superseded_by_newer_generation"
