"""R43/R44: config keys, migration 012, and schema verification."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from daemon.config import AdvisorConfig
from daemon.db import Database

EXPECTED_DEFAULTS = {
    "r43_session_memory_enabled": False,
    "r43_memory_root_rel": ".agent/memory",
    "r43_max_doc_bytes": 32768,
    "r43_max_read_bytes": 8192,
    "r43_max_index_bytes": 4096,
    "r43_active_sessions_in_index": 5,
    "r43_auto_archive_doc_threshold": 20,
    "r44_gemini_lead_enabled": False,
    "r44_execution_channel": "auto",
    "r44_allow_t0_auto": True,
    "r44_allow_t1_with_session_auth": False,
    "r44_t1_max_files": 3,
    "r44_t1_max_lines": 120,
    "r44_t1_max_consecutive_auto": 3,
    "r44_t0_timeout_s": 60,
    "r44_t1_timeout_s": 180,
    "r44_t2_timeout_s": 300,
    "r44_max_transient_retries": 1,
    "r44_receipt_max_bytes": 1536,
}

EXPECTED_COLUMNS = {
    "memory_sessions": {
        "session_code", "advisor_session_id", "workspace_id", "status", "topic",
        "next_doc_seq", "manifest_rel_path", "summary_rel_path", "created_at",
        "updated_at", "archived_at",
    },
    "memory_docs": {
        "doc_id", "session_code", "workspace_id", "kind", "title", "status",
        "summary", "rel_path", "sha256", "byte_size", "line_count",
        "est_tokens", "refs_json", "superseded_by", "created_at", "updated_at",
        "updated_by",
    },
    "lead_commands": {
        "command_id", "idempotency_key", "advisor_session_id", "ag_session_id",
        "session_nonce", "workspace_id", "gemini_chat_id", "command_kind",
        "permission_tier", "status", "summary", "payload_json", "user_confirmed",
        "auth_source", "result_json", "error_code", "exec_memory_doc_id",
        "created_at", "updated_at", "started_at", "completed_at",
    },
    "lead_command_events": {
        "event_id", "command_id", "from_status", "to_status", "actor",
        "detail_json", "created_at",
    },
}


def _config(tmp_path: Path, **overrides: object) -> AdvisorConfig:
    data = {
        "allowed_workspaces": [str(tmp_path)],
        "db_path": str(tmp_path / "advisor.sqlite3"),
    }
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def test_r43_r44_config_defaults(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    for key, expected in EXPECTED_DEFAULTS.items():
        assert getattr(cfg, key) == expected, key


def test_config_forbids_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        _config(tmp_path, r43_unknown_key=True)


@pytest.mark.parametrize("bad", ["../x", "/abs", "C:/abs", "C:\\abs", "a/../b"])
def test_r43_memory_root_rel_rejects_unsafe_paths(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValidationError):
        _config(tmp_path, r43_memory_root_rel=bad)


@pytest.mark.parametrize("raw,expected", [
    ("docs/planning/sessions", "docs/planning/sessions"),
    (".agent/memory", ".agent/memory"),
    ("  docs\\memory  ", "docs/memory"),
])
def test_r43_memory_root_rel_accepts_safe_paths(tmp_path: Path, raw: str, expected: str) -> None:
    assert _config(tmp_path, r43_memory_root_rel=raw).r43_memory_root_rel == expected


def _assert_schema(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table, columns in EXPECTED_COLUMNS.items():
            assert table in tables
            actual = {
                row[1]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            assert columns <= actual, (table, columns - actual)


def test_migration_012_schema_and_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "advisor.sqlite3"
    with Database(db_path) as db:
        assert db.schema_version == 15
    _assert_schema(db_path)
    with Database(db_path) as reopened:
        assert reopened.schema_version == 15
    _assert_schema(db_path)


def test_config_example_has_r43_r44_keys() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.json"
    data = json.loads(example.read_text(encoding="utf-8"))
    for key, expected in EXPECTED_DEFAULTS.items():
        assert key in data, key
        assert data[key] == expected, key
