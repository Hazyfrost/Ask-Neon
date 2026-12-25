"""Worker receipts v2: HMAC contract shared with the Queengravity's Subjects Hub.

The fixed vectors below are asserted verbatim by the Hub test
src/__tests__/receipt-signing.test.ts. Change both sides together.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.command_router import CommandRouter  # noqa: E402
from daemon.config import AdvisorConfig, compute_workspace_id  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.harness_ledger import (  # noqa: E402
    RECEIPT_SECRET_ENV,
    HarnessLedger,
    compute_receipt_sha256,
    ensure_receipt_key,
    load_receipt_secret,
    receipt_key_path,
    receipt_message,
    verify_signed_receipt,
)
from daemon.subagent_hub_bridge import LeadExecutionBridge  # noqa: E402

VECTOR_SECRET = "agy-receipt-test-key"
VECTOR_1 = dict(
    task_id="cmd_123",
    worker_id="native_subagent:pro",
    billing_domain="antigravity_native",
    post_snapshot_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    verify_exit_code=0,
)
VECTOR_1_MESSAGE = (
    "14:agy-receipt-v2,7:cmd_123,19:native_subagent:pro,18:antigravity_native,"
    "64:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855,1:0,"
)
VECTOR_1_RECEIPT = "0744dbb2e41df106b8af05573520bd0639b15d985063efee6a0c62c85e0084e2"
# Separators inside fields, non-ASCII text, an empty field, a negative exit code
# and a secret with surrounding whitespace (trimmed before use).
VECTOR_2 = dict(
    task_id="任务|1",
    worker_id="w:|x",
    billing_domain="antigravity_native",
    post_snapshot_hash="",
    verify_exit_code=-1,
)
VECTOR_2_RECEIPT = "0518a3dfd88c75c99c4326b56b60d5d136b94f277a60c6cf73ab49f7573aecc1"


@pytest.fixture(autouse=True)
def _no_env_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RECEIPT_SECRET_ENV, raising=False)


# --------------------------------------------------------------------------- contract


def test_fixed_vectors_match_hub() -> None:
    assert receipt_message(**VECTOR_1).decode("utf-8") == VECTOR_1_MESSAGE
    assert compute_receipt_sha256(**VECTOR_1, daemon_secret=VECTOR_SECRET) == VECTOR_1_RECEIPT
    assert compute_receipt_sha256(**VECTOR_2, daemon_secret=f"  {VECTOR_SECRET}  ") == VECTOR_2_RECEIPT


def test_signing_requires_a_secret() -> None:
    with pytest.raises(ValueError, match="RECEIPT_KEY_MISSING"):
        compute_receipt_sha256(**VECTOR_1, daemon_secret="   ")


def test_verify_signed_receipt_accepts_only_the_signed_facts() -> None:
    def verify(receipt: str, secret: str = VECTOR_SECRET, **changes) -> dict:
        return verify_signed_receipt(receipt, **{**VECTOR_1, **changes}, daemon_secret=secret)

    assert verify(VECTOR_1_RECEIPT)["ok"] is True
    assert verify(VECTOR_1_RECEIPT.upper())["ok"] is True
    for field, value in (
        ("task_id", "cmd_124"),
        ("worker_id", "native_subagent:flash"),
        ("billing_domain", "external_cheap"),
        ("post_snapshot_hash", "0" * 64),
        ("verify_exit_code", 1),
    ):
        assert verify(VECTOR_1_RECEIPT, **{field: value})["code"] == "RECEIPT_MISMATCH", field
    assert verify(VECTOR_1_RECEIPT, secret="other-secret")["code"] == "RECEIPT_MISMATCH"
    assert verify(VECTOR_1_RECEIPT, secret="")["code"] == "RECEIPT_KEY_MISSING"
    assert verify("not-a-receipt")["code"] == "RECEIPT_MISSING"


# --------------------------------------------------------------------------- key file


def test_ensure_receipt_key_creates_an_owner_only_key_once(tmp_path: Path) -> None:
    key = ensure_receipt_key(tmp_path)
    path = receipt_key_path(tmp_path)
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
    assert path.read_text(encoding="utf-8") == key
    assert ensure_receipt_key(tmp_path) == key
    assert load_receipt_secret(tmp_path) == key
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_ensure_receipt_key_replaces_an_invalid_file(tmp_path: Path) -> None:
    receipt_key_path(tmp_path).write_text("not a key", encoding="utf-8")
    assert load_receipt_secret(tmp_path) == ""
    key = ensure_receipt_key(tmp_path)
    assert load_receipt_secret(tmp_path) == key


def test_env_secret_wins_and_no_file_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RECEIPT_SECRET_ENV, "  env-secret  ")
    assert ensure_receipt_key(tmp_path) == "env-secret"
    assert load_receipt_secret(tmp_path) == "env-secret"
    assert not receipt_key_path(tmp_path).exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_a_symlinked_key_file_is_ignored(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.key"
    target.write_text("a" * 64, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    os.symlink(target, receipt_key_path(home))
    assert load_receipt_secret(home) == ""


# --------------------------------------------------------------------------- bridge


def _bridge_env(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = Database(tmp_path / "db.sqlite3")
    cfg = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(ws)],
            "db_path": str(tmp_path / "advisor.sqlite3"),
            "r44_gemini_lead_enabled": True,
            "r43_session_memory_enabled": True,
            "r44_allow_t0_auto": True,
            "r44_execution_channel": "auto",
        }
    )
    ws_id = compute_workspace_id(ws)
    db.create_session(
        advisor_session_id="adv_1",
        ag_session_id="ag_1",
        workspace_id=ws_id,
        workspace_path=str(ws),
        session_nonce="nonce123",
        gemini_chat_id="chat1",
        collab_mode="gemini_lead",
    )
    binding = {
        "advisor_session_id": "adv_1",
        "ag_session_id": "ag_1",
        "session_nonce": "nonce123",
        "workspace_id": ws_id,
        "gemini_chat_id": "chat1",
    }
    return db, cfg, binding


def _hub_result(task_id: str, secret: str, *, verify_exit_code: int = 0, worker_id: str = "native_subagent:pro") -> dict:
    """What the Hub's native-run returns, signed with the shared secret."""

    post = "ab" * 32
    return {
        "exit_code": 0,
        "stdout": "ok",
        "stderr": "",
        "receipt_sha256": compute_receipt_sha256(
            task_id=task_id,
            worker_id=worker_id,
            billing_domain="antigravity_native",
            post_snapshot_hash=post,
            verify_exit_code=verify_exit_code,
            daemon_secret=secret,
        ),
        "receipt_version": "v2",
        "billing_domain": "antigravity_native",
        "worker_id": worker_id,
        "task_id": task_id,
        "post_snapshot_hash": post,
        "verify_exit_code": verify_exit_code,
        "tier": "pro",
    }


def test_bridge_accepts_hub_signed_receipts_bound_to_the_command(tmp_path: Path) -> None:
    db, cfg, binding = _bridge_env(tmp_path)
    secret = "shared-test-secret"
    try:
        ledger = HarnessLedger(db)

        def submit(cc_id: str) -> str:
            view = CommandRouter(db, cfg).submit_command(
                {**binding, "command_kind": "inspect_and_report", "client_cmd_id": cc_id, "summary": "signed receipt"},
                source="remote_mcp",
            )
            return view["command_id"]

        def run(cid: str, result: dict, *, receipt_secret: str = secret) -> tuple[dict, dict]:
            bridge = LeadExecutionBridge(
                db, cfg, CommandRouter(db, cfg), hub_probe=lambda: True,
                hub_dispatcher=lambda task: dict(result),
                hub_state_path=str(tmp_path / "hub-state.json"), harness_ledger=ledger,
                receipt_secret=receipt_secret,
            )
            receipt = bridge.execute_command(cid)
            row = db.get_lead_command(cid)
            return receipt, {**row, "result": json.loads(row["result_json"] or "{}")}

        # 1. A Hub receipt for this command verifies by signature and is recorded.
        cid_ok = submit("cc_ok")
        signed = _hub_result(cid_ok, secret)
        receipt, row = run(cid_ok, signed)
        assert receipt["status"] == "COMPLETED", receipt
        assert row["result"]["receipt_verified"] is True
        assert row["result"]["receipt_via"] == "signature"
        recorded = ledger.list_executions(billing_domain="antigravity_native")
        assert any(r["receipt_sha256"] == signed["receipt_sha256"] and r["harness_task_id"] == cid_ok for r in recorded)

        # 2. Replaying that receipt for another command fails, even with a forged task_id.
        cid_replay = submit("cc_replay")
        receipt, row = run(cid_replay, {**signed, "task_id": cid_ok})
        assert receipt["status"] == "FAILED" and row["error_code"] == "RECEIPT_MISMATCH"

        # 3. A receipt attesting a failed verify step cannot complete a command.
        cid_verify = submit("cc_verify")
        receipt, row = run(cid_verify, _hub_result(cid_verify, secret, verify_exit_code=1))
        assert receipt["status"] == "FAILED" and row["error_code"] == "RECEIPT_MISMATCH"

        # 4. Signed with another secret, or no secret configured here: fail closed.
        cid_other = submit("cc_other")
        receipt, row = run(cid_other, _hub_result(cid_other, "not-the-shared-secret"))
        assert receipt["status"] == "FAILED" and row["error_code"] == "RECEIPT_MISMATCH"
        cid_nokey = submit("cc_nokey")
        receipt, row = run(cid_nokey, _hub_result(cid_nokey, secret), receipt_secret="")
        assert receipt["status"] == "FAILED" and row["error_code"] == "RECEIPT_KEY_MISSING"

        # 5. A native result without any receipt still fails closed.
        cid_unsigned = submit("cc_unsigned")
        receipt, row = run(cid_unsigned, {**_hub_result(cid_unsigned, secret), "receipt_sha256": ""})
        assert receipt["status"] == "FAILED" and row["error_code"] == "RECEIPT_MISSING"
    finally:
        db.close()
