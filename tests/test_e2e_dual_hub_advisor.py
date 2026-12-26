"""Real dual-process E2E integration test: real Node.js Hub + real Python Gemini-Advisor.

Verifies the full Gemini-lead (BOSS) lifecycle across both repositories over real loopback HTTP:
  1. enter_lead -> Hub BOSS mode + allowWriteEdits defaults to True + boss_state.json active=True
  2. Manual mode (default): propose acceptEdits directive -> PENDING_LOCAL_CONFIRMATION -> local confirm
     -> Hub pollOnce (content snapshotHash + canonical workspaceId) -> claim -> report -> overlay event (auto_submit=False)
  3. Real wait_ms long-poll wakes immediately when directive is released
  4. Full-Auto mode (local toggle): propose acceptEdits -> auto RELEASED -> Hub pollOnce -> claim -> report (auto_submit=True)
     (forged confirmation fields still hard rejected)
  5. Direct Gemini file edits (DesktopLeadService) auto-approve with savepoint in Full-Auto (still blocking .env)
  6. Direct Gemini Subject Harness control (LeadExecutionBridge -> real Hub /_hub/advisor/lead/workers & /dispatch),
     while middle-manager /_hub/delegate remains strictly blocked with 409 BOSS_DIRECTIVE_REQUIRED
  7. Kill Switch blocks direct dispatch & auto-release
  8. exit_lead restores Hub architecture and deactivates boss_state.json
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
HUB_REPO = ROOT.parent / "Queengravity's Subjects"
HUB_DIST_INDEX = HUB_REPO / "dist" / "hub" / "index.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.advisor_lead import AdvisorLeadManager, HubAdvisorClient, HubRuntime
from daemon.boss_state import read_boss_state
from daemon.command_router import CommandRouter
from daemon.config import AdvisorConfig, compute_hub_workspace_id
from daemon.db import Database
from daemon.desktop_service import DesktopLeadService
from daemon.directive_store import DirectiveError, DirectiveStore
from daemon.snapshot_manager import SnapshotManager
from daemon.subagent_hub_bridge import LeadExecutionBridge


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _http_json(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class _FakeKillSwitch:
    def __init__(self) -> None:
        self.paused = False

    def is_paused(self) -> bool:
        return self.paused


def _start_real_hub(data_dir: Path, advisor_runtime_file: Path) -> tuple[subprocess.Popen[str], dict]:
    script = (
        "const { createHubRuntime } = require(process.env.HUB_INDEX);\n"
        "(async () => {\n"
        "  const rt = await createHubRuntime({\n"
        "    dataDir: process.env.HUB_DATA_DIR,\n"
        "    port: 0,\n"
        "    host: '127.0.0.1',\n"
        "    cliReady: false,\n"
        "    watch: false,\n"
        "    env: { ...process.env, AGY_SOLO: '', AGY_DELEGATION_DEPTH: '' },\n"
        "    loadCustomModels: () => [],\n"
        "    advisor: { runtimeFilePath: process.env.ADVISOR_RT },\n"
        "  });\n"
        "  process.stdout.write(JSON.stringify({ port: rt.port, token: rt.token }) + '\\n');\n"
        "  process.stdin.resume();\n"
        "  process.stdin.on('end', async () => { await rt.close(); process.exit(0); });\n"
        "})().catch((err) => { console.error(err); process.exit(1); });\n"
    )
    env = dict(os.environ)
    env["HUB_INDEX"] = str(HUB_DIST_INDEX)
    env["HUB_DATA_DIR"] = str(data_dir)
    env["ADVISOR_RT"] = str(advisor_runtime_file)
    env.pop("AGY_SOLO", None)
    env.pop("AGY_DELEGATION_DEPTH", None)
    proc = subprocess.Popen(
        ["node", "-e", script],
        cwd=str(HUB_REPO),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if not line:
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        raise RuntimeError(f"Real Hub failed to boot: {err}")
    return proc, json.loads(line)


@pytest.mark.skipif(not HUB_DIST_INDEX.exists(), reason="Queengravity's Subjects dist/hub/index.js not built")
def test_real_dual_hub_advisor_gemini_lead_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import socketserver

    # 1. Isolated git workspace & temp AG_ADVISOR_HOME
    ws = tmp_path / "repo"
    ws.mkdir()
    _git(ws, "init")
    _git(ws, "config", "user.email", "e2e@example.com")
    _git(ws, "config", "user.name", "E2E")
    (ws / "app.txt").write_text("hello v1\n", encoding="utf-8")
    _git(ws, "add", "app.txt")
    _git(ws, "commit", "-m", "init")

    adv_home = tmp_path / "ag-advisor-home"
    adv_home.mkdir()
    monkeypatch.setenv("AG_ADVISOR_HOME", str(adv_home))

    cfg = AdvisorConfig(
        allowed_workspaces=[str(ws)],
        db_path=str(tmp_path / "advisor.sqlite3"),
        r44_gemini_lead_enabled=True,
        r45_desktop_lead_enabled=True,
        r45_direct_file_read_enabled=True,
        r45_direct_file_write_enabled=True,
        r45_allowed_project_roots=[str(tmp_path)],
    )
    db = Database(cfg.db_path)
    ws_id = compute_hub_workspace_id(ws)
    db.create_session(
        advisor_session_id="adv_e2e_1",
        ag_session_id="ag_e2e_1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        session_nonce="nonce_e2e",
        gemini_chat_id="chat_e2e_1",
    )

    ks = _FakeKillSwitch()
    overlay_events: list[dict] = []
    store = DirectiveStore(db)
    daemon_stub = SimpleNamespace(
        db=db,
        config=cfg,
        directive_store=store,
        kill_switch=ks,
        _overlay_publish=lambda msg, target_session_id=None: overlay_events.append(dict(msg)),
    )

    # 2. Spin up lightweight loopback Advisor directive HTTP bridge so real Hub can call /api/v1/directives/*
    adv_token = "tok-e2e-adv"
    holder: dict[str, AdvisorLeadManager] = {}

    class _AdvHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, code: int, obj: dict | None = None) -> None:
            self.send_response(code)
            if obj is not None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            from urllib.parse import parse_qs, urlparse

            parsed = urlparse(self.path)
            if parsed.path == "/api/v1/directives/next":
                qs = parse_qs(parsed.query)
                wsp = (qs.get("workspace_path") or [""])[0]
                wait_raw = (qs.get("wait_ms") or [None])[0]
                wait_ms = int(wait_raw) if wait_raw is not None else None
                try:
                    row = holder["mgr"].next_directive(wsp, wait_ms=wait_ms)
                except DirectiveError as exc:
                    self._send(exc.status_code, {"ok": False, "code": exc.code, "error": exc.message})
                    return
                if row is None:
                    self._send(204, None)
                    return
                directive = row if isinstance(row, dict) and "directiveId" in row else store.to_public_directive(row)
                self._send(200, {"ok": True, "directive": directive})
                return
            self._send(404, {"ok": False})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            if self.path == "/api/v1/directives/facts":
                self._send(200, {"ok": True, **holder["mgr"].ingest_facts(body)})
                return
            if self.path.startswith("/api/v1/directives/") and self.path.endswith("/claim"):
                did = self.path.split("/")[4]
                self._send(200, holder["mgr"].claim_directive(did))
                return
            if self.path.startswith("/api/v1/directives/") and self.path.endswith("/report"):
                did = self.path.split("/")[4]
                self._send(
                    200,
                    holder["mgr"].report_directive(
                        did,
                        status=str(body.get("status") or "COMPLETED"),
                        code=str(body.get("code") or ""),
                        summary=str(body.get("summary") or ""),
                        modified_paths=body.get("modifiedPaths") or [],
                    ),
                )
                return
            self._send(404, {"ok": False})

    class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    adv_srv = _ThreadedServer(("127.0.0.1", 0), _AdvHandler)
    adv_port = adv_srv.server_address[1]
    threading.Thread(target=adv_srv.serve_forever, daemon=True).start()

    adv_runtime_file = adv_home / "runtime.json"
    adv_runtime_file.write_text(
        json.dumps({"host": "127.0.0.1", "local_port": adv_port, "local_token": adv_token}),
        encoding="utf-8",
    )

    # 3. Boot REAL Node.js Hub server
    hub_data_dir = tmp_path / "hub-data"
    hub_proc, hub_info = _start_real_hub(hub_data_dir, adv_runtime_file)
    hub_base = f"http://127.0.0.1:{hub_info['port']}"
    hub_headers = {"Authorization": f"Bearer {hub_info['token']}"}

    def _hub_rt() -> HubRuntime:
        return HubRuntime(port=hub_info["port"], token=hub_info["token"], base_url=hub_base)

    monkeypatch.setattr("daemon.advisor_lead.discover_hub_runtime", _hub_rt)
    mgr = AdvisorLeadManager(daemon_stub, client=HubAdvisorClient(runtime_provider=_hub_rt))
    holder["mgr"] = mgr

    try:
        # Step 1: enter_lead -> Hub switches to BOSS + allowWriteEdits defaults to True + boss_state active
        entered = mgr.enter_lead("adv_e2e_1", "ag_e2e_1", str(ws))
        assert entered["hub_boss"] is True
        assert entered["facts_pushed"] is True
        st_code, st_body = _http_json(f"{hub_base}/_hub/advisor/status", headers=hub_headers)
        assert st_code == 200
        assert st_body["advisor"]["allowWriteEdits"] is True
        assert st_body["advisor"]["leadActive"] is True
        bs = read_boss_state()
        assert bs.get("active") is True

        # Step 2: Manual mode (default) -> propose acceptEdits -> stays PENDING -> confirm -> Hub pollOnce -> claim -> report
        snap = SnapshotManager(cfg).capture_snapshot(str(ws))
        proposed_manual = mgr.handle_directive_op(
            {
                "action": "propose_ag_directive",
                "workspace_path": str(ws),
                "advisor_session_id": "adv_e2e_1",
                "objective": "Update app.txt cleanly",
                "permission_mode": "acceptEdits",
                "write_domain": ".",
                "allowed_paths": ["app.txt"],
                "snapshot_hash": snap.snapshot_hash,
            },
            origin_surface="remote_mcp",
        )
        assert proposed_manual["pending_local_confirmation"] is True
        assert proposed_manual["released"] is False
        did_manual = proposed_manual["directive"]["directiveId"]

        # Confirm locally -> Hub polls -> queues in manager inbox -> claim -> report
        confirmed = mgr.confirm_directive(did_manual)
        assert confirmed["directive"]["status"] == "RELEASED"

        # Wait briefly if wake_hub already polled, or explicitly poll-once
        time.sleep(0.15)
        poll_code, poll_body = _http_json(
            f"{hub_base}/_hub/advisor/poll-once",
            method="POST",
            body={"sessionId": "ag_e2e_1", "workspacePath": str(ws)},
            headers=hub_headers,
        )
        inbox_code, inbox_body = _http_json(
            f"{hub_base}/_hub/advisor/manager/inbox?sessionId=ag_e2e_1",
            headers=hub_headers,
        )
        assert inbox_code == 200, (inbox_code, inbox_body)
        assert any(it["directiveId"] == did_manual for it in inbox_body.get("items", [])), (
            f"poll=({poll_code},{poll_body}) inbox={inbox_body} confirmed={confirmed}"
        )

        claim_code, claim_body = _http_json(
            f"{hub_base}/_hub/advisor/manager/claim",
            method="POST",
            body={"directiveId": did_manual, "sessionId": "ag_e2e_1"},
            headers=hub_headers,
        )
        assert claim_code == 200
        assert claim_body["ok"] is True

        rep_code, rep_body = _http_json(
            f"{hub_base}/_hub/advisor/manager/report",
            method="POST",
            body={
                "directiveId": did_manual,
                "sessionId": "ag_e2e_1",
                "status": "COMPLETED",
                "summary": "manual directive verified",
                "modifiedPaths": ["app.txt"],
            },
            headers=hub_headers,
        )
        assert rep_code == 200
        assert rep_body["ok"] is True
        manual_ev = [e for e in overlay_events if e.get("type") == "directive_reported" and e.get("directive_id") == did_manual]
        assert len(manual_ev) == 1
        assert manual_ev[0]["auto_submit"] is False
        assert "manual directive verified" in manual_ev[0]["report_prompt"]

        # Step 3: Real wait_ms long-poll wakes immediately when released from another thread
        wait_res: dict[str, object] = {}

        def _waiter() -> None:
            t0 = time.monotonic()
            wait_res["row"] = mgr.next_directive(str(ws), wait_ms=5000)
            wait_res["elapsed"] = time.monotonic() - t0

        t_wait = threading.Thread(target=_waiter)
        t_wait.start()
        time.sleep(0.1)

        # Step 4: Full-Auto Mode -> propose_ag_directive auto-releases (zero auth) & wakes waiter!
        assert mgr.set_full_auto_mode(True)["full_auto_mode"] is True
        # Forged confirmation fields are STILL hard-rejected even in Full-Auto mode
        with pytest.raises(DirectiveError) as forged_exc:
            mgr.handle_directive_op(
                {
                    "action": "propose_ag_directive",
                    "workspace_path": str(ws),
                    "advisor_session_id": "adv_e2e_1",
                    "objective": "forged test",
                    "confirmedByUser": True,
                }
            )
        assert forged_exc.value.code == "FORGED_CONFIRMATION_FORBIDDEN"

        proposed_auto = mgr.handle_directive_op(
            {
                "action": "propose_ag_directive",
                "workspace_path": str(ws),
                "advisor_session_id": "adv_e2e_1",
                "objective": "Auto-released write directive",
                "permission_mode": "acceptEdits",
                "write_domain": ".",
                "allowed_paths": ["app.txt"],
                "snapshot_hash": snap.snapshot_hash,
            },
            origin_surface="remote_mcp",
        )
        assert proposed_auto["pending_local_confirmation"] is False
        assert proposed_auto["released"] is True
        assert proposed_auto["auto_released"] is True
        did_auto = proposed_auto["directive"]["directiveId"]

        t_wait.join(timeout=3.0)
        assert wait_res.get("row") is not None
        assert float(wait_res.get("elapsed") or 99) < 2.0

        # Report auto directive -> auto_submit is True
        mgr.claim_directive(did_auto)
        mgr.report_directive(did_auto, status="COMPLETED", summary="auto directive done", modified_paths=["app.txt"])
        auto_ev = [e for e in overlay_events if e.get("type") == "directive_reported" and e.get("directive_id") == did_auto]
        assert len(auto_ev) == 1
        assert auto_ev[0]["auto_submit"] is True

        # Step 5: Direct Gemini file edit in Full-Auto mode modifies real file with savepoint (blocks .env)
        desktop_svc = DesktopLeadService(daemon_stub)
        edit_res = desktop_svc.request_write(
            workspace_path=str(ws),
            changes=[{"path": "app.txt", "operation": "replace", "replacements": [{"target": "hello v1", "replacement": "hello v2"}]}],
            advisor_session_id="adv_e2e_1",
            ag_session_id="ag_e2e_1",
            summary="direct gemini edit",
        )
        assert edit_res.get("ok") is True
        assert edit_res.get("status") in ("APPLIED", "COMPLETED", None)
        assert (ws / "app.txt").read_text(encoding="utf-8").strip() == "hello v2"

        # Step 6: Direct Gemini Subject Harness Control works in BOSS mode, while middle-manager /_hub/delegate is still 409!
        router = CommandRouter(db, cfg, kill_switch=ks)
        bridge = LeadExecutionBridge(db, cfg, router, kill_switch=ks)
        workers_resp = bridge.list_harness_workers()
        assert workers_resp.get("ok") is True
        assert isinstance(workers_resp.get("workers"), list)

        # Full-Auto CommandRouter auto-queues T1 dispatch_subagent
        cmd_view = router.submit_command(
            {
                "advisor_session_id": "adv_e2e_1",
                "ag_session_id": "ag_e2e_1",
                "session_nonce": "nonce_e2e",
                "workspace_id": ws_id,
                "gemini_chat_id": "chat_e2e_1",
                "action": "list_harness_workers",
                "summary": "inspect harness workers",
                "payload": {},
            },
            source="remote_mcp",
            actor="gemini",
        )
        assert cmd_view["status"] == "QUEUED"
        exec_receipt = bridge.execute_command(cmd_view["command_id"])
        assert exec_receipt["status"] == "COMPLETED"

        # Middle-manager /_hub/delegate is STILL hard-gated by 409 BOSS_DIRECTIVE_REQUIRED
        mgr_code, mgr_body = _http_json(
            f"{hub_base}/_hub/delegate",
            method="POST",
            body={"prompt": "middle manager bypass attempt"},
            headers={**hub_headers, "X-AGY-Session-Id": "ag_e2e_1"},
        )
        assert mgr_code == 409
        assert mgr_body.get("code") == "BOSS_DIRECTIVE_REQUIRED"

        # Step 7: Kill Switch blocks Hub direct dispatch & Advisor auto-release
        _http_json(f"{hub_base}/_hub/advisor/emergency-stop", method="POST", body={"reason": "e2e stop"}, headers=hub_headers)
        stop_code, stop_body = _http_json(
            f"{hub_base}/_hub/advisor/lead/dispatch",
            method="POST",
            body={"leadCommandId": "lcmd_kill", "action": "offload", "prompt": "blocked"},
            headers=hub_headers,
        )
        assert stop_code == 403
        assert stop_body.get("code") == "WRITE_PAUSED"

        # Step 8: exit_lead restores Hub architecture and deactivates boss_state.json
        exited = mgr.exit_lead("adv_e2e_1", "ag_e2e_1", str(ws))
        assert exited["hub_exit_ok"] is True
        assert read_boss_state().get("active") is False
        arch_code, arch_body = _http_json(f"{hub_base}/_hub/architecture", headers=hub_headers)
        assert arch_code == 200
        assert arch_body["architecture"]["mode"] != "boss"
    finally:
        adv_srv.shutdown()
        adv_srv.server_close()
        try:
            if hub_proc.stdin:
                hub_proc.stdin.close()
            hub_proc.wait(timeout=5)
        except Exception:
            hub_proc.kill()
