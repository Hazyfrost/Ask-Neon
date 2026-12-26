"""Safe, auditable garbage collection for R15 M3 shadow/savepoint artifacts."""

from __future__ import annotations

import glob
import json
import os
import shutil
import stat
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from daemon.db import utc_now_iso


# Newest copies that stay regardless of age.
DIRECT_EDIT_KEEP = 50
MIGRATION_BACKUP_KEEP = 3


class LoopGCError(RuntimeError):
    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.details}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _clear_readonly_and_retry(func: Any, path: str, exc_info: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except Exception:
        pass
    func(path)


class LoopGC:
    """Scan/delete only expired applied/discarded shadows and old accepted savepoints.

    All candidate paths are normalized and required to stay strictly inside
    the configured shadow or savepoint roots.  Symlink/junction escapes fail
    closed with GC_PATH_OUTSIDE_ROOT before any deletion occurs.
    """

    def __init__(
        self,
        *,
        config: Any,
        store: Any,
        workspace: Any,
        shadow_manager: Any,
        lock_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.workspace = workspace
        self.shadow_manager = shadow_manager
        self.savepoint_root = Path(workspace.savepoint_root).expanduser().resolve()
        self.shadow_root = Path(workspace.shadow_root).expanduser().resolve()
        self.lock_path = (
            Path(lock_path).expanduser().resolve()
            if lock_path is not None
            else (self.shadow_root.parent / "loop_gc.lock").resolve()
        )

    # ---------------- lock / path safety ----------------

    def _acquire_lock(self) -> None:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {time.time()}".encode("ascii", errors="ignore"))
            finally:
                os.close(fd)
        except FileExistsError as exc:
            raise LoopGCError("GC_LOCK_BUSY", f"loop GC lock is busy: {self.lock_path}") from exc
        except OSError as exc:
            raise LoopGCError("GC_LOCK_BUSY", f"cannot acquire loop GC lock: {exc}") from exc

    def _release_lock(self) -> None:
        try:
            self.lock_path.unlink(missing_ok=True)
        except Exception:
            pass

    @staticmethod
    def _within(root: Path, target: Path) -> bool:
        try:
            return os.path.commonpath(
                [os.path.normcase(str(root)), os.path.normcase(str(target))]
            ) == os.path.normcase(str(root))
        except Exception:
            return False

    @staticmethod
    def _has_link_component(root: Path, target: Path) -> bool:
        try:
            rel = target.relative_to(root)
        except Exception:
            return True
        cur = root
        for part in rel.parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    return True
                is_junction = getattr(cur, "is_junction", None)
                if callable(is_junction) and is_junction():
                    return True
            except Exception:
                return True
        return False

    def _safe_candidate_path(self, root: Path, raw: Any) -> Path:
        if not raw:
            raise LoopGCError("GC_PATH_OUTSIDE_ROOT", "candidate path is empty")
        try:
            target = Path(str(raw)).expanduser().resolve(strict=False)
        except Exception as exc:
            raise LoopGCError("GC_PATH_OUTSIDE_ROOT", f"cannot resolve candidate path: {exc}") from exc
        if not self._within(root, target) or self._has_link_component(root, target):
            raise LoopGCError(
                "GC_PATH_OUTSIDE_ROOT",
                "GC candidate path escapes configured root",
                path=str(raw),
                root=str(root),
            )
        return target

    @staticmethod
    def _dir_size(path: Path) -> int:
        if not path.exists() or not path.is_dir():
            return 0
        total = 0
        for base, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += int((Path(base) / name).stat().st_size)
                except OSError:
                    continue
        return total

    # ---------------- scan / execute ----------------

    def _snapshot_json_texts(self) -> list[str]:
        try:
            rows = self.store._fetchall("SELECT snapshot_json FROM loop_snapshots LIMIT 5000")
        except Exception:
            rows = []
        return [str(r.get("snapshot_json") or "") for r in rows]

    def _collect_shadow_candidates(
        self, *, cutoff: datetime, active_shadow_ids: set[str], skipped: dict[str, int]
    ) -> tuple[list[dict[str, Any]], int]:
        candidates: list[dict[str, Any]] = []
        total_bytes = 0
        rows = self.store.list_shadows(limit=5000)
        for row in rows:
            sid = str(row.get("shadow_id") or "")
            status = str(row.get("status") or "").strip().lower()
            if status not in ("applied", "discarded"):
                skipped["protected_status"] += 1
                continue
            if not sid or sid in active_shadow_ids:
                skipped["active_ref"] += 1
                continue
            ts = _parse_utc(row.get("updated_at")) or _parse_utc(row.get("created_at"))
            if ts is None or ts > cutoff:
                skipped["not_expired"] += 1
                continue
            raw_path = row.get("shadow_path")
            target = self._safe_candidate_path(self.shadow_root, raw_path)
            if target.exists():
                total_bytes += self._dir_size(target)
            candidates.append(
                {
                    "kind": "shadow",
                    "id": sid,
                    "path": str(target),
                    "reason": "retention_expired",
                    "status": status,
                    "bytes": self._dir_size(target),
                    "record": row,
                }
            )
        return candidates, total_bytes

    def _collect_savepoint_candidates(
        self,
        *,
        cutoff: datetime,
        keep: int,
        skipped: dict[str, int],
    ) -> list[dict[str, Any]]:
        rows = self.store._fetchall(
            "SELECT phase_id, loop_run_id, state, savepoint_ref, updated_at, created_at "
            "FROM loop_phases WHERE savepoint_ref IS NOT NULL AND savepoint_ref != '' "
            "ORDER BY updated_at DESC, created_at DESC"
        )
        snapshot_texts = self._snapshot_json_texts()
        active_refs: set[str] = set()
        accepted_refs: set[str] = set()
        parsed_rows: list[tuple[dict[str, Any], Path, datetime | None]] = []
        for row in rows:
            raw_ref = str(row.get("savepoint_ref") or "").strip()
            if not raw_ref:
                continue
            manifest = self._safe_candidate_path(self.savepoint_root, raw_ref)
            norm_key = str(manifest).lower()
            state = str(row.get("state") or "").strip().upper()
            parsed_rows.append((dict(row), manifest, _parse_utc(row.get("updated_at")) or _parse_utc(row.get("created_at"))))
            if state in ("PHASE_ACCEPTED", "ROLLED_BACK"):
                accepted_refs.add(norm_key)
            else:
                active_refs.add(norm_key)
                skipped["active_phase_ref"] += 1

        # Savepoint handoff snapshots are active references and must never be GC'd.
        for text in snapshot_texts:
            for _row, manifest, _ts in parsed_rows:
                if str(manifest) in text or manifest.parent.name in text:
                    active_refs.add(str(manifest).lower())

        eligible: list[tuple[dict[str, Any], Path, datetime | None]] = []
        seen_keys: set[str] = set()
        for row, manifest, ts in parsed_rows:
            key = str(manifest).lower()
            if key in active_refs or key in seen_keys:
                continue
            seen_keys.add(key)
            eligible.append((row, manifest, ts))

        eligible_sorted = sorted(
            eligible,
            key=lambda item: (item[2] or datetime.min.replace(tzinfo=timezone.utc)),
            reverse=True,
        )
        candidates: list[dict[str, Any]] = []
        for idx, (row, manifest, ts) in enumerate(eligible_sorted):
            # Protect the newest `keep` accepted savepoints globally; older ones only after retention.
            if idx < int(keep):
                skipped["savepoint_keep"] += 1
                continue
            if ts is None or ts > cutoff:
                skipped["not_expired"] += 1
                continue
            sp_dir = manifest.parent
            if not self._within(self.savepoint_root, sp_dir):
                raise LoopGCError(
                    "GC_PATH_OUTSIDE_ROOT",
                    "savepoint directory escapes configured root",
                    path=str(sp_dir),
                )
            bytes_size = self._dir_size(sp_dir)
            candidates.append(
                {
                    "kind": "savepoint",
                    "id": str(manifest),
                    "phase_id": row.get("phase_id"),
                    "path": str(sp_dir),
                    "reason": "accepted_savepoint_retention",
                    "bytes": bytes_size,
                }
            )
        return candidates

    def _collect_direct_edit_candidates(
        self, *, cutoff: datetime, skipped: dict[str, int]
    ) -> list[dict[str, Any]]:
        """Rollback copies of old desktop edits (R45)."""

        root = self.savepoint_root / "direct_edits"
        if not root.is_dir():
            return []
        entries = []
        for entry in root.iterdir():
            manifest = entry / "manifest.json"
            if entry.is_symlink() or not manifest.is_file():
                continue
            entries.append((datetime.fromtimestamp(manifest.stat().st_mtime, timezone.utc), entry))
        entries.sort(key=lambda item: item[0], reverse=True)
        candidates = []
        for rank, (modified, entry) in enumerate(entries):
            if rank < DIRECT_EDIT_KEEP or modified >= cutoff:
                skipped["direct_edit_kept"] = skipped.get("direct_edit_kept", 0) + 1
                continue
            candidates.append(
                {
                    "kind": "direct_edit",
                    "id": entry.name,
                    "path": str(entry),
                    "bytes": sum(f.stat().st_size for f in entry.rglob("*") if f.is_file()),
                    "modified_at": modified.isoformat(),
                }
            )
        return candidates

    def _collect_migration_backup_candidates(
        self, *, cutoff: datetime, skipped: dict[str, int]
    ) -> list[dict[str, Any]]:
        """Database copies that were taken before old schema upgrades."""

        db_path = getattr(getattr(self.store, "db", None), "db_path", None)
        if db_path is None:
            return []
        db_path = Path(db_path)
        entries = sorted(
            (
                (datetime.fromtimestamp(entry.stat().st_mtime, timezone.utc), entry)
                for entry in db_path.parent.glob(f"{glob.escape(db_path.name)}.pre-migration-*.bak")
                if entry.is_file() and not entry.is_symlink()
            ),
            key=lambda item: item[0],
            reverse=True,
        )
        candidates = []
        for rank, (modified, entry) in enumerate(entries):
            if rank < MIGRATION_BACKUP_KEEP or modified >= cutoff:
                skipped["migration_backup_kept"] = skipped.get("migration_backup_kept", 0) + 1
                continue
            candidates.append(
                {
                    "kind": "migration_backup",
                    "id": entry.name,
                    "path": str(entry),
                    "bytes": entry.stat().st_size,
                    "modified_at": modified.isoformat(),
                }
            )
        return candidates

    def _collect_context_archive_candidates(
        self,
        *,
        cutoff: datetime,
        keep: int = 3,
        skipped: dict[str, int],
    ) -> list[dict[str, Any]]:
        try:
            rows = self.store._fetchall(
                "SELECT * FROM loop_context_archives "
                "ORDER BY phase_id ASC, created_at DESC, archive_id DESC"
            )
        except Exception:
            return []
        if not rows:
            return []
        keep_n = max(0, int(keep))
        counts: dict[str, int] = {}
        safe_root = self.shadow_root.parent.resolve()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            phase_key = str(row.get("phase_id") or row.get("loop_run_id") or "")
            rank = counts.get(phase_key, 0) + 1
            counts[phase_key] = rank
            created = _parse_utc(row.get("created_at"))
            expired = bool(created is not None and created < cutoff)
            if rank <= keep_n or not expired:
                skipped["context_archive_kept"] = int(skipped.get("context_archive_kept") or 0) + 1
                continue
            raw_path = str(row.get("content_path_or_blob") or "")
            safe_path = ""
            if raw_path and not raw_path.startswith("blob:") and not raw_path.startswith("inline:"):
                try:
                    candidate = Path(raw_path)
                    if not candidate.is_absolute():
                        candidate = safe_root / candidate
                    candidate = candidate.resolve()
                    if self._within(safe_root, candidate) and not self._has_link_component(safe_root, candidate):
                        safe_path = str(candidate)
                except Exception:
                    safe_path = ""
            candidates.append(
                {
                    "id": str(row.get("archive_id") or ""),
                    "kind": "context_archive",
                    "path": safe_path,
                    "bytes": int(row.get("byte_size") or 0),
                    "created_at": str(row.get("created_at") or ""),
                    "phase_id": phase_key,
                    "record": row,
                }
            )
        return candidates

    def _collect_memory_archive_candidates(
        self,
        *,
        cutoff: datetime,
        skipped: dict[str, int],
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        roots = getattr(self.config, "allowed_workspaces", None) or []
        for root_raw in roots:
            try:
                root = Path(root_raw).expanduser().resolve()
            except Exception:
                continue
            archive_dir = root / ".agent" / "memory" / "archive"
            if not archive_dir.is_dir():
                continue
            try:
                real_archive = archive_dir.resolve()
            except OSError:
                continue
            root_s = str(root).lower()
            archive_s = str(real_archive).lower()
            if archive_s != root_s and not archive_s.startswith(root_s + os.sep.lower()):
                continue
            try:
                entries = sorted(archive_dir.glob("*.summary.md"), key=lambda p: p.name)
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    real_entry = str(entry.resolve()).lower()
                    if not real_entry.startswith(archive_s + os.sep.lower()):
                        continue
                    stat_result = entry.stat()
                    mtime = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
                except OSError:
                    continue
                if mtime >= cutoff:
                    skipped["not_expired"] = int(skipped.get("not_expired", 0)) + 1
                    continue
                rel = entry.relative_to(root).as_posix()
                candidates.append(
                    {
                        "kind": "memory_archive",
                        "id": rel,
                        "path": str(entry),
                        "bytes": int(stat_result.st_size),
                        "modified_at": mtime.isoformat(),
                    }
                )
        return candidates

    def run(
        self,
        *,
        dry_run: bool | None = None,
        user_confirmed: bool = False,
        actor: str = "user",
    ) -> dict[str, Any]:
        if not bool(getattr(self.config, "deep_loop_gc_enabled", True)):
            raise LoopGCError("GC_DISABLED", "loop GC is disabled by configuration")
        effective_dry = (
            bool(getattr(self.config, "deep_loop_gc_dry_run_default", True))
            if dry_run is None
            else bool(dry_run)
        )
        if not effective_dry and user_confirmed is not True:
            raise LoopGCError(
                "USER_CONFIRMATION_REQUIRED",
                "real GC deletion requires user_confirmed=true",
            )

        retention_days = int(getattr(self.config, "deep_loop_gc_retention_days", 7) or 7)
        keep = int(getattr(self.config, "deep_loop_gc_savepoint_keep", 5) or 0)
        cutoff = _utc_now() - timedelta(days=retention_days)
        skipped: dict[str, int] = {
            "protected_status": 0,
            "active_ref": 0,
            "active_phase_ref": 0,
            "savepoint_keep": 0,
            "not_expired": 0,
        }
        deleted: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        reclaimed = 0

        self._acquire_lock()
        try:
            active_rows = self.store._fetchall(
                "SELECT active_shadow_id FROM loop_runs WHERE active_shadow_id IS NOT NULL AND active_shadow_id != ''"
            )
            active_shadow_ids = {
                str(r.get("active_shadow_id") or "") for r in active_rows if r.get("active_shadow_id")
            }
            shadow_candidates, total_shadow_bytes = self._collect_shadow_candidates(
                cutoff=cutoff, active_shadow_ids=active_shadow_ids, skipped=skipped
            )
            savepoint_candidates = self._collect_savepoint_candidates(
                cutoff=cutoff, keep=keep, skipped=skipped
            )
            archive_candidates = self._collect_context_archive_candidates(
                cutoff=cutoff, keep=3, skipped=skipped
            )
            memory_candidates = self._collect_memory_archive_candidates(
                cutoff=cutoff, skipped=skipped
            )
            candidates = (
                shadow_candidates + savepoint_candidates + archive_candidates + memory_candidates
                + self._collect_direct_edit_candidates(cutoff=cutoff, skipped=skipped)
                + self._collect_migration_backup_candidates(cutoff=cutoff, skipped=skipped)
            )
            public_candidates = [
                {k: v for k, v in c.items() if k != "record"} for c in candidates
            ]

            if not effective_dry:
                for cand in candidates:
                    try:
                        target = Path(str(cand["path"]))
                        if cand["kind"] == "shadow":
                            removed = self.shadow_manager.remove_shadow_dir(cand.get("record") or target)
                        elif cand["kind"] == "context_archive":
                            removed = False
                            raw_path = str(cand.get("path") or "")
                            if raw_path:
                                target = Path(raw_path)
                                if target.exists():
                                    if target.is_dir():
                                        shutil.rmtree(target, onerror=_clear_readonly_and_retry)
                                    else:
                                        target.unlink()
                                    removed = True
                            archive_id = str((cand.get("record") or {}).get("archive_id") or cand.get("id") or "")
                            if archive_id and archive_id != "None":
                                changed_rows = self.store._execute(
                                    "DELETE FROM loop_context_archives WHERE archive_id = ?",
                                    (archive_id,),
                                )
                                removed = bool(changed_rows) or removed
                        elif cand["kind"] in ("memory_archive", "migration_backup"):
                            raw_path = str(cand.get("path") or "")
                            removed = False
                            if raw_path:
                                target = Path(raw_path)
                                if target.exists():
                                    try:
                                        os.chmod(target, 0o666)
                                    except OSError:
                                        pass
                                    target.unlink()
                                    removed = True
                        else:
                            if not target.exists():
                                removed = False
                            else:
                                shutil.rmtree(target, onerror=_clear_readonly_and_retry)
                                removed = True
                        if removed:
                            deleted.append({k: v for k, v in cand.items() if k != "record"})
                            reclaimed += int(cand.get("bytes") or 0)
                    except LoopGCError:
                        raise
                    except Exception as exc:
                        errors.append({"id": cand.get("id"), "error": str(exc)[:300]})

            gc_run_id = f"gc_{uuid.uuid4().hex[:16]}"
            dry_int = 1 if effective_dry else 0
            now_iso = utc_now_iso()
            try:
                self.store._execute(
                    "INSERT INTO loop_gc_runs (gc_run_id, dry_run, candidates_json, deleted_count, "
                    "reclaimed_bytes, skipped_protected_count, error_summary, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        gc_run_id,
                        dry_int,
                        json.dumps(public_candidates, ensure_ascii=False, sort_keys=True),
                        len(deleted) if not effective_dry else 0,
                        int(reclaimed if not effective_dry else 0),
                        sum(int(v) for v in skipped.values()),
                        json.dumps(errors, ensure_ascii=False, sort_keys=True),
                        now_iso,
                    ),
                )
            except Exception as exc:
                errors.append({"id": gc_run_id, "error": f"audit_write_failed: {exc}"[:300]})
            result = {
                "ok": True,
                "gc_run_id": gc_run_id,
                "dry_run": effective_dry,
                "actor": actor,
                "cutoff": cutoff.isoformat(),
                "candidates": public_candidates,
                "deleted": deleted if not effective_dry else [],
                "deleted_count": len(deleted) if not effective_dry else 0,
                "reclaimed_bytes": int(reclaimed if not effective_dry else 0),
                "skipped_protected_count": sum(int(v) for v in skipped.values()),
                "skipped_breakdown": skipped,
                "shadow_total_bytes": total_shadow_bytes,
                "errors": errors,
                "created_at": now_iso,
            }
            return result
        finally:
            self._release_lock()
