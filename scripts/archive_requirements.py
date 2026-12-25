#!/usr/bin/env python3
"""R34 deterministic requirements archiver.

Moves already-completed (``- [x]``) requirement blocks from ``requirements.md``
to a standalone archive file and leaves a one-line summary + anchor link in the
main file.  Unchecked (``- [ ]``) requirements and all other prose are kept
verbatim.  The tool is deterministic, stdlib-only, network-free, idempotent and
writes files atomically.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REQUIREMENTS = ROOT / "requirements.md"
DEFAULT_ARCHIVE = ROOT / "docs" / "requirements_archive.md"
DEFAULT_BACKUP_DIRNAME = Path(".agent") / "backups" / "requirements"

REQ_START_RE = re.compile(
    r"^- \[([ xX])\] \*\*(R[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)\.?\s*([^*]*?)\*\*(.*)$"
)
HEADING_RE = re.compile(r"^#{1,6}\s")
SUMMARY_RE = re.compile(
    r"^- \[[xX]\] \*\*(?P<id>R[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)\.?\s*(?P<title>[^*]*?)\*\*"
    r"：已完成（详见 \[归档\]\((?P<link>[^)\s]+)\)）"
    r"(?:；遗留：(?P<leftover>[^\r\n]*))?\s*$"
)
ARCHIVE_MARKER_RE = re.compile(
    r"<!--\s*requirement-archive:(?P<id>[^\s]+)\s+start\s*-->\r?\n"
    r"(?P<body>.*?)\r?\n<!--\s*requirement-archive:(?P=id)\s+end\s*-->",
    re.S,
)
DATE_NOTE_RE = re.compile(r"（20\d{2}-\d{2}-\d{2}[^）]*）")
LEFTOVER_RE = re.compile(r"遗留[:：]\s*([^；;\n）)]{1,60})")


def _newline_of(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n")
    return "\r\n" if crlf and crlf * 2 >= lf else "\n"


def _strip_line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1]
    return line


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def requirement_anchor(req_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", req_id.lower()).strip("-")
    return slug or "requirement"


def _natural_key(req_id: str) -> tuple[Any, ...]:
    parts = re.split(r"[^0-9A-Za-z]+", req_id)
    out: list[Any] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            out.append((0, int(part)))
        else:
            out.append((1, part.lower()))
    return tuple(out)


def _short_title(raw_title: str, req_id: str) -> str:
    title = re.sub(r"\s+", " ", raw_title or "").strip()
    title = re.sub(r"^[.、:：\-\s]+", "", title).strip()
    title = DATE_NOTE_RE.sub("", title).strip()
    title = title.strip(" .。·-—")
    if len(title) > 60:
        title = title[:59].rstrip() + "…"
    return title or req_id


def _leftover_marker(block_text: str) -> str:
    match = LEFTOVER_RE.search(block_text)
    if not match:
        return ""
    text = re.sub(r"\s+", " ", match.group(1)).strip(" .。·-—")
    if not text:
        return ""
    if len(text) > 40:
        text = text[:39].rstrip() + "…"
    return text


def _archive_link(rel_archive: str, anchor: str) -> str:
    rel = rel_archive.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    return f"{rel}#{anchor}"


def build_summary_line(
    req_id: str,
    title: str,
    rel_archive: str,
    *,
    leftover: str = "",
    newline: str = "\n",
) -> str:
    clean_title = _short_title(title, req_id)
    anchor = requirement_anchor(req_id)
    line = (
        f"- [x] **{req_id}. {clean_title}**：已完成"
        f"（详见 [归档]({_archive_link(rel_archive, anchor)})）"
    )
    if leftover:
        line += f"；遗留：{leftover}"
    return line + newline


def summary_ids(text: str) -> list[str]:
    ids: list[str] = []
    for line in text.splitlines():
        match = SUMMARY_RE.match(line.strip())
        if match:
            ids.append(match.group("id"))
    return ids


def _is_summary_line(line: str) -> bool:
    return bool(SUMMARY_RE.match(_strip_line_ending(line).strip()))


def _parse_block_meta(block_text: str, req_id: str = "") -> dict[str, str]:
    first = block_text.splitlines()[0] if block_text else ""
    match = REQ_START_RE.match(first.rstrip("\r"))
    if match:
        rid = match.group(2)
        title = _short_title(match.group(3), rid)
        return {"id": rid, "title": title}
    summary = SUMMARY_RE.match(first.strip())
    if summary:
        return {
            "id": summary.group("id"),
            "title": _short_title(summary.group("title"), summary.group("id")),
        }
    return {"id": req_id, "title": req_id}


def parse_requirements(text: str) -> dict[str, Any]:
    """Parse requirement blocks while preserving every other byte of prose."""
    lines = text.splitlines(keepends=True)
    default_nl = _newline_of(text)
    blocks: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        content = _strip_line_ending(raw_line)
        match = REQ_START_RE.match(content)
        if not match:
            i += 1
            continue
        start = i
        j = i + 1
        while j < len(lines):
            nxt = _strip_line_ending(lines[j])
            if REQ_START_RE.match(nxt) or HEADING_RE.match(nxt):
                break
            if not nxt.strip():
                # Blank line: only continue when the next non-blank line is an
                # indented sub-line; trailing prose after a blank stays outside
                # the requirement block.
                k = j + 1
                while k < len(lines) and not _strip_line_ending(lines[k]).strip():
                    k += 1
                if k < len(lines):
                    nxt_after = _strip_line_ending(lines[k])
                    if (
                        nxt_after[:1].isspace()
                        and not REQ_START_RE.match(nxt_after)
                        and not HEADING_RE.match(nxt_after)
                    ):
                        j += 1
                        continue
                break
            j += 1
        raw_lines = lines[start:j]
        k = len(raw_lines)
        while k > 0 and _strip_line_ending(raw_lines[k - 1]).strip() == "":
            k -= 1
        core = raw_lines[:k]
        trailing = raw_lines[k:]
        block_text = "".join(core)
        if block_text.endswith("\r\n"):
            block_text = block_text[:-2]
        elif block_text.endswith("\n") or block_text.endswith("\r"):
            block_text = block_text[:-1]
        checked = match.group(1).lower() == "x"
        req_id = match.group(2)
        blocks.append(
            {
                "start": start,
                "end": j,
                "id": req_id,
                "checked": checked,
                "title": _short_title(match.group(3), req_id),
                "raw_lines": raw_lines,
                "core_lines": core,
                "trailing_lines": trailing,
                "body": block_text,
                "is_summary": checked and _is_summary_line(content),
                "line_ending": _line_ending(raw_line) or default_nl,
            }
        )
        i = j
    return {"lines": lines, "blocks": blocks, "newline": default_nl}


def parse_archive(text: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for match in ARCHIVE_MARKER_RE.finditer(text):
        entries.append((match.group("id"), match.group("body")))
    return entries


def _build_archive_text(entries: list[tuple[str, str]], newline: str = "\n") -> str:
    ordered = list(entries)
    index_lines: list[str] = []
    for req_id, body in ordered:
        meta = _parse_block_meta(body, req_id)
        anchor = requirement_anchor(req_id)
        index_lines.append(f"- [{req_id}. {meta['title']}](#{anchor})")
    parts: list[str] = [
        "# Requirements Archive",
        "",
        "> 由 `scripts/archive_requirements.py` 自动维护：已勾选 `[x]` 需求的完整原文迁移至此；",
        "> `requirements.md` 仅保留未完成项与已完成项的一行摘要索引。",
        "",
        "## 索引",
        "",
        *(index_lines or ["（暂无已归档需求）"]),
        "",
        "## 已归档需求",
        "",
    ]
    for req_id, body in ordered:
        anchor = requirement_anchor(req_id)
        parts.extend(
            [
                f'<a id="{anchor}"></a>',
                f"<!-- requirement-archive:{req_id} start -->",
                body,
                f"<!-- requirement-archive:{req_id} end -->",
                "",
            ]
        )
    return newline.join(parts).rstrip(newline) + newline


def _archive_relpath(req_path: Path, archive_path: Path) -> str:
    try:
        rel = os.path.relpath(archive_path.resolve(), req_path.parent.resolve())
    except Exception:
        rel = archive_path.name
    return Path(rel).as_posix()


def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def _create_backup(req_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    target = backup_dir / f"requirements-{stamp}.md"
    shutil.copy2(req_path, target)
    return target


def migrate_requirements(
    req_text: str,
    archive_text: str | None,
    rel_archive: str,
) -> dict[str, Any]:
    """Compute new requirements + archive text without touching disk."""
    parsed = parse_requirements(req_text)
    lines = parsed["lines"]
    default_nl = parsed["newline"]
    archive_entries: list[tuple[str, str]] = parse_archive(archive_text or "")
    archive_map = {req_id: body for req_id, body in archive_entries}

    out_chunks: list[str] = []
    cursor = 0
    migrated_ids: list[str] = []
    already_summarized: list[str] = []
    remaining_unchecked: list[str] = []
    unarchived_completed: list[str] = []

    for block in parsed["blocks"]:
        start = block["start"]
        if start > cursor:
            out_chunks.extend(lines[cursor:start])
        if not block["checked"]:
            remaining_unchecked.append(block["id"])
            out_chunks.extend(block["raw_lines"])
        elif block["is_summary"]:
            already_summarized.append(block["id"])
            out_chunks.extend(block["raw_lines"])
        else:
            unarchived_completed.append(block["id"])
            req_id = block["id"]
            raw_block = block["body"]
            migrated_ids.append(req_id)
            if req_id not in archive_map:
                archive_entries.append((req_id, raw_block))
                archive_map[req_id] = raw_block
            elif archive_map[req_id] != raw_block:
                # Replace stale archive body in place while preserving order.
                archive_entries = [
                    (rid, raw_block if rid == req_id else body)
                    for rid, body in archive_entries
                ]
                archive_map[req_id] = raw_block
            leftover = _leftover_marker(raw_block)
            summary = build_summary_line(
                req_id,
                block["title"],
                rel_archive,
                leftover=leftover,
                newline=block["line_ending"] or default_nl,
            )
            out_chunks.append(summary)
            out_chunks.extend(block["trailing_lines"])
        cursor = block["end"]
    if cursor < len(lines):
        out_chunks.extend(lines[cursor:])

    new_req_text = "".join(out_chunks)
    new_archive_text = (
        _build_archive_text(archive_entries, default_nl)
        if archive_entries
        else (archive_text or "")
    )
    return {
        "requirements_text": new_req_text,
        "archive_text": new_archive_text,
        "migrated_ids": migrated_ids,
        "unarchived_completed_ids": unarchived_completed,
        "already_summarized_ids": already_summarized,
        "remaining_unchecked_ids": remaining_unchecked,
        "archive_entry_ids": [rid for rid, _ in archive_entries],
        "requirements_changed": new_req_text != req_text,
        "archive_changed": new_archive_text != (archive_text or ""),
        "archive_has_entries": bool(archive_entries),
    }


def restore_requirements_text(req_text: str, archive_text: str) -> dict[str, Any]:
    """Expand one-line completed summaries back into full archived blocks."""
    archive_map = {req_id: body for req_id, body in parse_archive(archive_text)}
    lines = req_text.splitlines(keepends=True)
    out: list[str] = []
    restored: list[str] = []
    missing: list[str] = []
    for raw_line in lines:
        content = _strip_line_ending(raw_line)
        match = SUMMARY_RE.match(content.strip())
        if not match:
            out.append(raw_line)
            continue
        req_id = match.group("id")
        body = archive_map.get(req_id)
        if body is None:
            missing.append(req_id)
            out.append(raw_line)
            continue
        ending = _line_ending(raw_line)
        out.append(body + (ending or ""))
        restored.append(req_id)
    return {
        "requirements_text": "".join(out),
        "restored_ids": restored,
        "missing_ids": missing,
        "changed": bool(restored),
    }


def _resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    if getattr(args, "workspace", None):
        workspace = Path(args.workspace).resolve()
        req_path = Path(args.requirements).resolve() if args.requirements else workspace / "requirements.md"
        archive_path = (
            Path(args.archive).resolve()
            if args.archive
            else workspace / "docs" / "requirements_archive.md"
        )
    else:
        req_path = Path(args.requirements).resolve() if args.requirements else DEFAULT_REQUIREMENTS.resolve()
        archive_path = Path(args.archive).resolve() if args.archive else DEFAULT_ARCHIVE.resolve()
    return req_path, archive_path


def _print_result(result: dict[str, Any], *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result.get("mode") == "check":
        state = "CLEAN" if result.get("ok") else "DIRTY"
        print(
            f"[requirements-archive] check={state} "
            f"unarchived_completed={len(result.get('unarchived_completed_ids', []))} "
            f"unchecked={len(result.get('remaining_unchecked_ids', []))}"
        )
        return
    print(
        f"[requirements-archive] mode={result.get('mode')} "
        f"migrated={len(result.get('migrated_ids', []))} "
        f"restored={len(result.get('restored_ids', []))} "
        f"requirements_bytes={result.get('bytes_before', 0)}->{result.get('bytes_after', 0)} "
        f"changed={result.get('changed')}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="R34: archive completed [x] requirements and leave one-line summaries."
    )
    parser.add_argument("--workspace", type=Path, default=None, help="Workspace root (defaults to repo root).")
    parser.add_argument("--requirements", type=Path, default=None, help="Path to requirements.md.")
    parser.add_argument("--archive", type=Path, default=None, help="Path to archive markdown file.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Archive completed requirements (writes files).")
    mode.add_argument("--dry-run", action="store_true", help="Show migration summary without writing (default).")
    mode.add_argument("--check", action="store_true", help="Exit 1 if unarchived completed blocks remain.")
    mode.add_argument("--restore", action="store_true", help="Expand summaries back from archive.")
    parser.add_argument("--restore-backup", type=Path, default=None, help="Restore requirements.md from a backup file.")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Directory for automatic backups.")
    parser.add_argument("--no-backup", action="store_true", help="Disable automatic backup on --apply.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    args = parser.parse_args(argv)

    req_path, archive_path = _resolve_paths(args)
    if not req_path.is_file():
        err = {"ok": False, "error": "REQUIREMENTS_NOT_FOUND", "requirements": str(req_path)}
        _print_result(err, as_json=args.json)
        return 2

    if args.restore_backup:
        backup = Path(args.restore_backup)
        if not backup.is_file():
            err = {"ok": False, "error": "BACKUP_NOT_FOUND", "backup": str(backup)}
            _print_result(err, as_json=args.json)
            return 2
        _atomic_write_bytes(req_path, backup.read_bytes())
        res = {"ok": True, "mode": "restore-backup", "backup": str(backup), "requirements": str(req_path), "changed": True, "bytes_after": req_path.stat().st_size}
        _print_result(res, as_json=args.json)
        return 0

    req_bytes_before = req_path.read_bytes()
    req_text = req_bytes_before.decode("utf-8")
    archive_text = archive_path.read_bytes().decode("utf-8") if archive_path.is_file() else None
    rel_archive = _archive_relpath(req_path, archive_path)

    if args.restore:
        restored = restore_requirements_text(req_text, archive_text or "")
        new_text = restored["requirements_text"]
        changed = new_text.encode("utf-8") != req_bytes_before
        backup_path: str | None = None
        if changed and not args.no_backup:
            backup_dir = Path(args.backup_dir) if args.backup_dir else req_path.parent / DEFAULT_BACKUP_DIRNAME
            backup_path = str(_create_backup(req_path, backup_dir))
        if changed:
            _atomic_write_text(req_path, new_text)
        res = {
            "ok": not restored["missing_ids"],
            "mode": "restore",
            "requirements": str(req_path),
            "archive": str(archive_path),
            "restored_ids": restored["restored_ids"],
            "missing_ids": restored["missing_ids"],
            "changed": changed,
            "bytes_before": len(req_bytes_before),
            "bytes_after": len(new_text.encode("utf-8")),
            "backup": backup_path,
        }
        _print_result(res, as_json=args.json)
        return 0 if res["ok"] else 1

    result = migrate_requirements(req_text, archive_text, rel_archive)
    new_req_text = result["requirements_text"]
    new_archive_text = result["archive_text"]
    req_after_bytes = len(new_req_text.encode("utf-8"))
    base = {
        "requirements": str(req_path),
        "archive": str(archive_path),
        "migrated_ids": result["migrated_ids"],
        "unarchived_completed_ids": result["unarchived_completed_ids"],
        "already_summarized_ids": result["already_summarized_ids"],
        "remaining_unchecked_ids": result["remaining_unchecked_ids"],
        "archive_entry_ids": result["archive_entry_ids"],
        "bytes_before": len(req_bytes_before),
        "bytes_after": req_after_bytes,
    }

    if args.check:
        dirty = bool(result["unarchived_completed_ids"])
        res = {
            "ok": not dirty,
            "mode": "check",
            "changed": False,
            **base,
            "error": "UNARCHIVED_COMPLETED_REQUIREMENTS" if dirty else None,
        }
        _print_result(res, as_json=args.json)
        return 1 if dirty else 0

    if args.apply:
        changed = bool(result["requirements_changed"] or result["archive_changed"])
        backup_path = None
        if result["requirements_changed"] and not args.no_backup:
            backup_dir = Path(args.backup_dir) if args.backup_dir else req_path.parent / DEFAULT_BACKUP_DIRNAME
            backup_path = str(_create_backup(req_path, backup_dir))
        if result["archive_changed"] and result["archive_has_entries"]:
            _atomic_write_text(archive_path, new_archive_text)
        if result["requirements_changed"]:
            _atomic_write_text(req_path, new_req_text)
        res = {
            "ok": True,
            "mode": "apply",
            **base,
            "changed": changed,
            "archive_changed": bool(result["archive_changed"]),
            "backup": backup_path,
        }
        _print_result(res, as_json=args.json)
        return 0

    res = {
        "ok": True,
        "mode": "dry-run",
        **base,
        "changed": bool(result["requirements_changed"] or result["archive_changed"]),
        "would_change": bool(result["requirements_changed"] or result["archive_changed"]),
    }
    _print_result(res, as_json=args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
