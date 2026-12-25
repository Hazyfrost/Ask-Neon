"""Tests for R34 deterministic requirements archiver.

Covers multi-line/Chinese/CRLF/nested-bracket/out-of-order parsing, lossless
archive + restore, one-line summaries, idempotence, --dry-run/--check/--apply,
backup + restore-backup, configurable archive path, atomic writes, and
scripts/status_snapshot.py compatibility.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts import archive_requirements as archive
from scripts import status_snapshot as snap

SAMPLE_REQUIREMENTS = (
    "# 需求清单\n"
    "\n"
    "前言：保留原文。\n"
    "\n"
    "- [ ] **R7.1. 待办 [嵌套] 项**：未完成原文\n"
    "  第二行未完成内容\r\n"
    "\r\n"
    "- [x] **R10. 中文标题 [含嵌套括号]（2026-12-20）**：已完成正文第一行\r\n"
    "  多行正文包含 (圆括号) 与 [方括号] `code`\r\n"
    "  - 子项 1\r\n"
    "\r\n"
    "- [ ] **R1. 另一个待办**：保留不动\n"
    "\n"
    "# 后续章节\n"
    "- [x] **R2. 早期项**：短正文\n"
    "\n"
    "尾部说明。\n"
)

RAW_R10 = (
    "- [x] **R10. 中文标题 [含嵌套括号]（2026-12-20）**：已完成正文第一行\r\n"
    "  多行正文包含 (圆括号) 与 [方括号] `code`\r\n"
    "  - 子项 1"
)
RAW_R2 = "- [x] **R2. 早期项**：短正文"


def test_migration_multiline_crlf_chinese_nested_and_out_of_order():
    result = archive.migrate_requirements(SAMPLE_REQUIREMENTS, None, "docs/requirements_archive.md")
    req = result["requirements_text"]
    arc = result["archive_text"]

    assert result["migrated_ids"] == ["R10", "R2"]
    assert result["remaining_unchecked_ids"] == ["R7.1", "R1"]
    assert result["unarchived_completed_ids"] == ["R10", "R2"]
    assert result["requirements_changed"] is True
    assert result["archive_changed"] is True
    assert result["archive_entry_ids"] == ["R10", "R2"]

    # Prose and unchecked requirements stay verbatim (including CRLF lines).
    assert "前言：保留原文。" in req
    assert "# 后续章节" in req
    assert "尾部说明。" in req
    assert "- [ ] **R7.1. 待办 [嵌套] 项**：未完成原文\n  第二行未完成内容\r\n" in req
    assert "- [ ] **R1. 另一个待办**：保留不动\n" in req

    # Each completed requirement collapses to exactly one summary line.
    summary_lines = [line for line in req.splitlines() if "**R10." in line]
    assert summary_lines == [
        "- [x] **R10. 中文标题 [含嵌套括号]**：已完成（详见 [归档](docs/requirements_archive.md#r10)）"
    ]
    assert "[归档](docs/requirements_archive.md#r2)" in req
    assert "多行正文包含" not in req
    assert "短正文" not in req

    # Archive stores the full original blocks plus index/anchors/markers.
    assert "<!-- requirement-archive:R10 start -->" in arc
    assert '<a id="r10"></a>' in arc
    assert "- [R10. 中文标题 [含嵌套括号]](#r10)" in arc
    entries = dict(archive.parse_archive(arc))
    assert set(entries) == {"R10", "R2"}
    assert entries["R10"] == RAW_R10
    assert entries["R2"] == RAW_R2


def test_idempotent_second_run_and_lossless_restore():
    first = archive.migrate_requirements(SAMPLE_REQUIREMENTS, None, "docs/requirements_archive.md")
    second = archive.migrate_requirements(
        first["requirements_text"], first["archive_text"], "docs/requirements_archive.md"
    )

    assert second["migrated_ids"] == []
    assert second["unarchived_completed_ids"] == []
    assert second["already_summarized_ids"] == ["R10", "R2"]
    assert second["remaining_unchecked_ids"] == ["R7.1", "R1"]
    assert second["requirements_changed"] is False
    assert second["archive_changed"] is False

    restored = archive.restore_requirements_text(first["requirements_text"], first["archive_text"])
    assert restored["restored_ids"] == ["R10", "R2"]
    assert restored["missing_ids"] == []
    assert restored["changed"] is True
    assert restored["requirements_text"] == SAMPLE_REQUIREMENTS


def test_stale_archive_entry_is_updated_in_place_without_duplication():
    old_archive = (
        "# Requirements Archive\n\n"
        '<a id="r2"></a>\n'
        "<!-- requirement-archive:R2 start -->\n"
        "- [x] **R2. 早期项**：旧正文\n"
        "<!-- requirement-archive:R2 end -->\n"
    )
    result = archive.migrate_requirements(SAMPLE_REQUIREMENTS, old_archive, "docs/requirements_archive.md")
    entries = archive.parse_archive(result["archive_text"])
    assert [req_id for req_id, _ in entries].count("R2") == 1
    assert dict(entries)["R2"] == RAW_R2
    assert dict(entries)["R10"] == RAW_R10


def test_cli_dry_run_check_apply_idempotent_restore_and_backup(tmp_path, capsys):
    ws = tmp_path / "workspace"
    (ws / "docs").mkdir(parents=True)
    req = ws / "requirements.md"
    arc = ws / "docs" / "requirements_archive.md"
    req.write_bytes(SAMPLE_REQUIREMENTS.encode("utf-8"))
    original_bytes = req.read_bytes()

    base = ["--requirements", str(req), "--archive", str(arc), "--workspace", str(ws)]

    # Default (--dry-run) writes nothing.
    assert archive.main([*base, "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["mode"] == "dry-run"
    assert dry["changed"] is True and dry["would_change"] is True
    assert dry["migrated_ids"] == ["R10", "R2"]
    assert req.read_bytes() == original_bytes
    assert not arc.exists()

    # --check fails while unarchived [x] blocks remain.
    assert archive.main([*base, "--check", "--json"]) == 1
    chk = json.loads(capsys.readouterr().out)
    assert chk["ok"] is False
    assert chk["error"] == "UNARCHIVED_COMPLETED_REQUIREMENTS"
    assert chk["unarchived_completed_ids"] == ["R10", "R2"]

    # --apply writes archive + compacted requirements + automatic backup.
    backup_dir = tmp_path / "backups"
    assert archive.main([*base, "--apply", "--backup-dir", str(backup_dir), "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "apply" and applied["changed"] is True
    assert applied["migrated_ids"] == ["R10", "R2"]
    assert arc.is_file()
    backup = Path(applied["backup"])
    assert backup.is_file() and backup.read_bytes() == original_bytes
    assert list(ws.rglob("*.tmp")) == []

    # Second --apply is a zero-diff no-op.
    after_req = req.read_bytes()
    after_arc = arc.read_bytes()
    assert archive.main([*base, "--apply", "--backup-dir", str(backup_dir), "--json"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["changed"] is False
    assert again["migrated_ids"] == []
    assert again["already_summarized_ids"] == ["R10", "R2"]
    assert req.read_bytes() == after_req
    assert arc.read_bytes() == after_arc

    # --check now passes.
    assert archive.main([*base, "--check", "--json"]) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["ok"] is True and clean["unarchived_completed_ids"] == []

    # --restore expands summaries back to the exact original bytes.
    assert archive.main([*base, "--restore", "--no-backup", "--json"]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["ok"] is True and restored["changed"] is True
    assert restored["restored_ids"] == ["R10", "R2"]
    assert req.read_bytes() == original_bytes

    # --restore-backup restores requirements.md from the backup file.
    req.write_text("# broken\n", encoding="utf-8")
    assert archive.main(["--requirements", str(req), "--restore-backup", str(backup), "--json"]) == 0
    rb = json.loads(capsys.readouterr().out)
    assert rb["mode"] == "restore-backup" and rb["changed"] is True
    assert req.read_bytes() == original_bytes

    # Missing requirements.md returns structured error + exit 2.
    assert archive.main(["--requirements", str(tmp_path / "missing.md"), "--json"]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and err["error"] == "REQUIREMENTS_NOT_FOUND"


def test_custom_archive_path_and_missing_archive_on_restore(tmp_path, capsys):
    req = tmp_path / "spec" / "requirements.md"
    req.parent.mkdir(parents=True)
    req.write_bytes(SAMPLE_REQUIREMENTS.encode("utf-8"))
    arc = tmp_path / "custom" / "ARCH.md"

    assert archive.main(
        [
            "--requirements",
            str(req),
            "--archive",
            str(arc),
            "--apply",
            "--no-backup",
            "--json",
        ]
    ) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["backup"] is None
    text = req.read_text(encoding="utf-8")
    assert "[归档](../custom/ARCH.md#r10)" in text
    assert "[归档](../custom/ARCH.md#r2)" in text
    assert arc.is_file()
    entries = dict(archive.parse_archive(arc.read_bytes().decode("utf-8")))
    assert entries["R10"] == RAW_R10

    missing = archive.restore_requirements_text(text, "")
    assert missing["restored_ids"] == []
    assert missing["missing_ids"] == ["R10", "R2"]
    assert missing["changed"] is False
    assert missing["requirements_text"] == text


def test_unindented_multiline_continuation_before_blank_is_preserved():
    text = (
        "- [x] **R5. 多行无缩进条目**：第一行正文\n"
        "第二行延续正文\n"
        "\n"
        "尾部说明正文。\n"
    )
    result = archive.migrate_requirements(text, None, "docs/requirements_archive.md")
    assert result["migrated_ids"] == ["R5"]
    assert "第二行延续正文" in result["archive_text"]
    assert "第二行延续正文" not in result["requirements_text"]
    assert "尾部说明正文。" in result["requirements_text"]
    restored = archive.restore_requirements_text(result["requirements_text"], result["archive_text"])
    assert restored["requirements_text"] == text


def test_long_completed_block_compresses_significantly():
    long_body = "很长的已完成说明内容" * 200
    text = (
        "# 需求清单\n\n"
        "- [x] **R2. 长条目**：" + long_body + "\n\n"
        "- [ ] **R38. 待办**：保留原文\n"
    )
    result = archive.migrate_requirements(text, None, "docs/requirements_archive.md")
    req = result["requirements_text"]
    assert len(req.encode("utf-8")) < len(text.encode("utf-8")) // 4
    assert long_body in result["archive_text"]
    assert "- [x] **R2. 长条目**：已完成（详见 [归档](docs/requirements_archive.md#r2)）" in req
    assert "- [ ] **R38. 待办**：保留原文" in req


def test_status_snapshot_unchecked_parser_compatibility(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "requirements.md").write_bytes(SAMPLE_REQUIREMENTS.encode("utf-8"))
    before = snap.requirements_unchecked(ws)

    result = archive.migrate_requirements(SAMPLE_REQUIREMENTS, None, "docs/requirements_archive.md")
    (ws / "requirements.md").write_bytes(result["requirements_text"].encode("utf-8"))
    after = snap.requirements_unchecked(ws)

    assert before == {"count": 2, "ids": ["R7", "R1"]}
    assert after == before
