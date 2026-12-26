"""R46 execution ledger and turbo grant helpers backed by SQLite."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Worker receipts (shared with Queengravity's Subjects Hub)
#
# A receipt is HMAC-SHA256 over the execution facts, keyed by a secret that
# this daemon owns. The Hub signs with the same secret, so either side can
# verify a receipt on its own. Contract (keep both sides identical):
#   key     = UTF-8 bytes of the secret string (trimmed)
#   message = netstrings ("<utf8 byte length>:<utf8 bytes>,") of
#             "agy-receipt-v2", task_id, worker_id, billing_domain,
#             post_snapshot_hash, str(int(verify_exit_code))
#   receipt = lowercase hex digest
# Secret source: env AG_ADVISOR_DAEMON_SECRET, else <advisor home>/receipt.key
# (64 hex chars, created once by the daemon, owner-only). The Hub reads the same
# file (src/hub/receiptKey.ts); its own SUBJECT_HARNESS_RECEIPT_SECRET env wins
# there, so only set that when it equals this daemon's secret.
# Cross-language vectors: tests/test_receipt_signing.py and the Hub's
# src/__tests__/receipt-signing.test.ts.
# ---------------------------------------------------------------------------

RECEIPT_VERSION = "v2"
RECEIPT_TAG = "agy-receipt-v2"
RECEIPT_SECRET_ENV = "AG_ADVISOR_DAEMON_SECRET"
RECEIPT_KEY_FILENAME = "receipt.key"
_MAX_RECEIPT_KEY_BYTES = 256


def _netstring(value: str) -> bytes:
    data = value.encode("utf-8")
    return str(len(data)).encode("ascii") + b":" + data + b","


def receipt_message(
    *,
    task_id: str,
    worker_id: str,
    billing_domain: str,
    post_snapshot_hash: str = "",
    verify_exit_code: int = 0,
) -> bytes:
    fields = (
        RECEIPT_TAG,
        str(task_id or ""),
        str(worker_id or ""),
        str(billing_domain or ""),
        str(post_snapshot_hash or ""),
        str(int(verify_exit_code)),
    )
    return b"".join(_netstring(field) for field in fields)


def _is_receipt_key(raw: str) -> bool:
    return len(raw) == 64 and all(c in "0123456789abcdef" for c in raw)


def receipt_key_path(home: str | os.PathLike[str] | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser() / RECEIPT_KEY_FILENAME
    from daemon.auth import default_advisor_home

    return default_advisor_home() / RECEIPT_KEY_FILENAME


def _read_receipt_key_file(path: Path) -> str:
    try:
        st = os.lstat(path)
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RECEIPT_KEY_BYTES:
        return ""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return raw if _is_receipt_key(raw) else ""


def load_receipt_secret(home: str | os.PathLike[str] | None = None) -> str:
    """Return the receipt secret, or "" when none is configured yet."""

    env_secret = os.environ.get(RECEIPT_SECRET_ENV, "").strip()
    if env_secret:
        return env_secret
    return _read_receipt_key_file(receipt_key_path(home))


def ensure_receipt_key(
    home: str | os.PathLike[str] | None = None,
    *,
    icacls_runner: Callable[..., Any] | None = None,
) -> str:
    """Create ``<home>/receipt.key`` once (owner-only) and return the active secret."""

    existing = load_receipt_secret(home)
    if existing:
        return existing
    from daemon.auth import secure_runtime_file

    path = receipt_key_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)
    fd, tmp_name = tempfile.mkstemp(prefix=".receipt-", suffix=".tmp", dir=str(path.parent))
    tmp_path: Path | None = Path(tmp_name)
    try:
        try:
            os.write(fd, key.encode("ascii"))
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        secure_runtime_file(tmp_path, icacls_runner=icacls_runner)
        concurrent = _read_receipt_key_file(path)
        if concurrent:
            return concurrent
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return key


def verify_signed_receipt(
    receipt_sha256: str | None,
    *,
    task_id: str,
    worker_id: str,
    billing_domain: str,
    post_snapshot_hash: str = "",
    verify_exit_code: int = 0,
    daemon_secret: str,
) -> dict[str, Any]:
    """Check a receipt by recomputing its HMAC with the shared secret."""

    got = str(receipt_sha256 or "").strip().lower()
    if len(got) != 64 or any(c not in "0123456789abcdef" for c in got):
        return {"ok": False, "code": "RECEIPT_MISSING", "reason": "receipt_sha256 missing or malformed"}
    if not str(daemon_secret or "").strip():
        return {"ok": False, "code": "RECEIPT_KEY_MISSING", "reason": "no receipt secret is configured"}
    if not task_id or not worker_id or not billing_domain:
        return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt fields incomplete"}
    expected = compute_receipt_sha256(
        task_id=task_id,
        worker_id=worker_id,
        billing_domain=billing_domain,
        post_snapshot_hash=post_snapshot_hash,
        verify_exit_code=verify_exit_code,
        daemon_secret=daemon_secret,
    )
    if not hmac.compare_digest(expected, got):
        return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt signature mismatch"}
    return {"ok": True, "code": "RECEIPT_VERIFIED_SIGNED"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()} if row is not None else {}


def compute_receipt_sha256(
    *,
    task_id: str,
    worker_id: str,
    billing_domain: str,
    post_snapshot_hash: str = "",
    verify_exit_code: int = 0,
    daemon_secret: str,
) -> str:
    """HMAC-SHA256 receipt (contract above). Raises ValueError without a secret."""

    secret = str(daemon_secret or "").strip()
    if not secret:
        raise ValueError("RECEIPT_KEY_MISSING: a receipt secret is required to sign receipts")
    message = receipt_message(
        task_id=task_id,
        worker_id=worker_id,
        billing_domain=billing_domain,
        post_snapshot_hash=post_snapshot_hash,
        verify_exit_code=verify_exit_code,
    )
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


class HarnessLedger:
    """Thin SQLite repository for R46 ledger rows and turbo grants."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def record_execution(self, record: dict[str, Any]) -> dict[str, Any]:
        token_usage = record.get("token_usage_json")
        if token_usage is None:
            token_usage = json.dumps(record.get("token_usage") or {}, ensure_ascii=False)
        elif not isinstance(token_usage, str):
            token_usage = json.dumps(token_usage, ensure_ascii=False)
        created_at = str(record.get("created_at") or _utc_now_iso())
        params = (
            str(record.get("workspace_id") or ""),
            str(record.get("analysis_id") or ""),
            str(record.get("binding_id") or ""),
            str(record.get("lead_command_id") or ""),
            str(record.get("task_kind") or "native_subagent"),
            str(record.get("billing_domain") or "external_cheap"),
            str(record.get("provider_id") or ""),
            str(record.get("worker_id") or ""),
            str(record.get("model_slug") or ""),
            int(record.get("chunk_count") or 0),
            int(record.get("input_bytes_redacted") or 0),
            int(record.get("tokens_in") or 0),
            int(record.get("tokens_out") or 0),
            float(record.get("est_cost_usd") or 0.0),
            int(record.get("duration_ms") or 0),
            float(record.get("citation_verify_pass_rate") or 0.0),
            1 if record.get("cache_hit") else 0,
            str(record.get("report_doc_id") or ""),
            str(record.get("status") or ""),
            str(record.get("actor_role") or ""),
            str(record.get("harness_task_id") or record.get("task_id") or ""),
            str(record.get("tier") or ""),
            record.get("exit_code"),
            token_usage,
            str(record.get("receipt_sha256") or ""),
            str(record.get("fallback_from") or ""),
            created_at,
        )
        with self.db._lock:
            cur = self.db._conn.execute(
                """INSERT INTO harness_execution_ledger (
                    workspace_id, analysis_id, binding_id, lead_command_id, task_kind,
                    billing_domain, provider_id, worker_id, model_slug, chunk_count,
                    input_bytes_redacted, tokens_in, tokens_out, est_cost_usd, duration_ms,
                    citation_verify_pass_rate, cache_hit, report_doc_id, status,
                    actor_role, harness_task_id, tier, exit_code, token_usage_json,
                    receipt_sha256, fallback_from, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                params,
            )
            self.db._conn.commit()
            ledger_id = int(cur.lastrowid or 0)
        out = dict(record)
        out["ledger_id"] = ledger_id
        out["created_at"] = created_at
        return out

    def list_executions(
        self,
        *,
        limit: int = 50,
        workspace_id: str | None = None,
        billing_domain: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(workspace_id)
        if billing_domain:
            clauses.append("billing_domain = ?")
            args.append(billing_domain)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(int(limit or 50), 500)))
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM harness_execution_ledger {where} ORDER BY ledger_id DESC LIMIT ?",
                tuple(args),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def usage_breakdown(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        clauses: list[str] = []
        args: list[Any] = []
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(workspace_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT billing_domain, COUNT(*) AS n FROM harness_execution_ledger {where} GROUP BY billing_domain",
                tuple(args),
            ).fetchall()
        by_domain: dict[str, int] = {}
        total = 0
        for row in rows:
            n = int(row["n"] or 0)
            by_domain[str(row["billing_domain"] or "")] = n
            total += n
        native = int(by_domain.get("antigravity_native", 0))
        return {
            "total": total,
            "by_billing_domain": by_domain,
            "native_tasks": native,
            "external_cheap_tasks": int(by_domain.get("external_cheap", 0)),
            "external_mid_tasks": int(by_domain.get("external_mid", 0)),
            "native_share": (native / total) if total else 0.0,
        }

    def verify_receipt(
        self,
        receipt_sha256: str | None,
        *,
        task_id: str | None = None,
        worker_id: str | None = None,
        billing_domain: str | None = None,
    ) -> dict[str, Any]:
        got = str(receipt_sha256 or "").strip().lower()
        if len(got) != 64 or any(c not in "0123456789abcdef" for c in got):
            return {"ok": False, "code": "RECEIPT_MISSING", "reason": "receipt_sha256 missing or malformed"}
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM harness_execution_ledger WHERE lower(receipt_sha256) = ? ORDER BY ledger_id DESC LIMIT 1",
                (got,),
            ).fetchone()
        if row is None:
            return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt_sha256 not found in harness ledger"}
        record = _row_to_dict(row)
        if task_id and str(record.get("harness_task_id") or "") not in ("", str(task_id)):
            return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt task_id mismatch"}
        if worker_id and str(record.get("worker_id") or "") not in ("", str(worker_id)):
            return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt worker_id mismatch"}
        if billing_domain and str(record.get("billing_domain") or "") != str(billing_domain):
            return {"ok": False, "code": "RECEIPT_MISMATCH", "reason": "receipt billing_domain mismatch"}
        return {"ok": True, "code": "RECEIPT_VERIFIED", "ledger_id": record.get("ledger_id")}

    def create_turbo_grant(
        self,
        *,
        workspace_id: str = "",
        workspace_path: str = "",
        scope: str = "task",
        max_ttl_min: int = 20,
        granted_by: str = "local_user",
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or _utc_now()
        ttl = max(1, min(int(max_ttl_min or 20), 240))
        grant_id = f"turbo_{uuid.uuid4().hex[:16]}"
        created_at = current.isoformat()
        expires_at = (current + timedelta(minutes=ttl)).isoformat()
        with self.db._lock:
            self.db._conn.execute(
                """INSERT INTO turbo_grants (
                    grant_id, workspace_id, workspace_path, scope, max_ttl_min,
                    granted_by, reason, created_at, expires_at
                ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (grant_id, workspace_id, workspace_path, scope, ttl, granted_by, reason, created_at, expires_at),
            )
            self.db._conn.commit()
        return {
            "grant_id": grant_id,
            "workspace_id": workspace_id,
            "workspace_path": workspace_path,
            "scope": scope,
            "max_ttl_min": ttl,
            "granted_by": granted_by,
            "reason": reason,
            "created_at": created_at,
            "expires_at": expires_at,
            "revoked_at": None,
        }

    def revoke_turbo_grant(self, grant_id: str) -> dict[str, Any] | None:
        revoked_at = _utc_now_iso()
        with self.db._lock:
            cur = self.db._conn.execute(
                "UPDATE turbo_grants SET revoked_at = ? WHERE grant_id = ? AND revoked_at IS NULL",
                (revoked_at, str(grant_id)),
            )
            self.db._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get_turbo_grant(grant_id)

    def get_turbo_grant(self, grant_id: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM turbo_grants WHERE grant_id = ?", (str(grant_id),)
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def get_active_turbo_grant(
        self, *, workspace_id: str = "", now: datetime | None = None
    ) -> dict[str, Any] | None:
        current_iso = (now or _utc_now()).isoformat()
        clauses = ["revoked_at IS NULL", "expires_at > ?"]
        args: list[Any] = [current_iso]
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(workspace_id)
        with self.db._lock:
            row = self.db._conn.execute(
                f"SELECT * FROM turbo_grants WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT 1",
                tuple(args),
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def list_turbo_grants(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM turbo_grants ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit or 20), 200)),),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]
