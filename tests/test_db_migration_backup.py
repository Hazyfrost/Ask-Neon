from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from daemon.db import Database, MigrationError


def _write_migration(migrations: Path, version: int, sql: str) -> None:
    migrations.mkdir(parents=True, exist_ok=True)
    (migrations / f"{version:03d}_test.sql").write_text(sql, encoding="utf-8")


def _make_v1_db(tmp_path: Path) -> tuple[Path, Path]:
    migrations = tmp_path / "migrations"
    db_path = tmp_path / "advisor.sqlite3"
    _write_migration(
        migrations,
        1,
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "PRAGMA user_version = 1;\n",
    )
    db = Database(db_path, migrations_dir=migrations)
    try:
        db._conn.execute("INSERT INTO items(name) VALUES ('keep-me')")
        db._conn.commit()
    finally:
        db.close()
    return db_path, migrations


def test_pre_migration_backup_created_before_apply(tmp_path: Path) -> None:
    db_path, migrations = _make_v1_db(tmp_path)
    _write_migration(
        migrations,
        2,
        "CREATE TABLE extra (id INTEGER PRIMARY KEY);\nPRAGMA user_version = 2;\n",
    )

    db = Database(db_path, migrations_dir=migrations)
    try:
        backup_path = db.last_migration_backup_path
        assert backup_path is not None
        assert backup_path.exists()
        assert ".pre-migration-v1-to-v2-" in backup_path.name
        assert backup_path.suffix == ".bak"
        assert db.schema_version == 2

        raw = sqlite3.connect(str(db_path))
        try:
            assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
            assert raw.execute("SELECT name FROM items").fetchall() == [("keep-me",)]
            assert raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='extra'"
            ).fetchone() is not None
        finally:
            raw.close()

        bak = sqlite3.connect(str(backup_path))
        try:
            assert bak.execute("PRAGMA user_version").fetchone()[0] == 1
            assert bak.execute("SELECT name FROM items").fetchall() == [("keep-me",)]
            assert bak.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='extra'"
            ).fetchone() is None
            assert bak.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            bak.close()
    finally:
        db.close()

    backups_before = sorted(tmp_path.glob("*.bak"))
    assert len(backups_before) == 1
    reopened = Database(db_path, migrations_dir=migrations)
    try:
        assert reopened.last_migration_backup_path is None
        assert reopened.schema_version == 2
    finally:
        reopened.close()
    assert sorted(tmp_path.glob("*.bak")) == backups_before


def test_fresh_database_skips_backup(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    db_path = tmp_path / "fresh.sqlite3"
    _write_migration(migrations, 1, "CREATE TABLE fresh (id INTEGER PRIMARY KEY);\nPRAGMA user_version = 1;\n")

    db = Database(db_path, migrations_dir=migrations)
    try:
        assert db.last_migration_backup_path is None
        assert db.schema_version == 1
    finally:
        db.close()
    assert list(tmp_path.glob("*.bak")) == []


def test_backup_failure_aborts_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path, migrations = _make_v1_db(tmp_path)
    _write_migration(
        migrations,
        2,
        "CREATE TABLE must_not_exist (id INTEGER PRIMARY KEY);\nPRAGMA user_version = 2;\n",
    )

    def _boom(self: Database, backup_path: Path) -> None:
        raise sqlite3.OperationalError("simulated disk full")

    monkeypatch.setattr(Database, "_write_migration_backup_locked", _boom)
    with pytest.raises(MigrationError, match="pre-migration backup failed"):
        Database(db_path, migrations_dir=migrations)

    assert list(tmp_path.glob("*.bak")) == []
    raw = sqlite3.connect(str(db_path))
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        assert raw.execute("SELECT name FROM items").fetchall() == [("keep-me",)]
        assert raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='must_not_exist'"
        ).fetchone() is None
    finally:
        raw.close()
