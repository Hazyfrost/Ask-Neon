#!/usr/bin/env python3
"""Idempotent, reversible Antigravity overlay patcher.

The embedded Advisor overlay is delivered through Antigravity's renderer preload
script.  This module understands both real Electron layouts:

* ``<root>/resources/app.asar`` (the layout used by current Antigravity builds)
* an unpacked ``<root>/resources/app/...`` directory (with ``workbench*.html``)

For ``app.asar`` we implement the small subset of the ASAR container format we
need in pure Python (no native dependencies, no npm install): parse the pickle
header, rewrite only the targeted packed entries, refresh their sizes/offsets
and SHA-256 integrity records, and rebuild the archive atomically.  Unpacked
entries, links, and every unrelated byte of other archived files are preserved.

Safety properties:
* Writes only inside the selected Antigravity installation root (plus the
  backup next to the target and a tiny JSON state file under ``~/.ag-advisor``).
* Refuses to modify the archive while a matching Antigravity process is running
  unless ``--force`` is supplied, because Electron keeps app.asar open.
* Keeps a byte-identical backup (``*.advisor.bak``) so ``--restore`` reverts
  cleanly.  Existing vendor patches (for example the DeepSeek HUD preload
  modules already bundled in ``dist/preload.js``) are never removed.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

OVERLAY_VERSION = "1"
OVERLAY_MARKER_VERSION = f"v{OVERLAY_VERSION}"
LOADER_URL = "http://127.0.0.1:28799/overlay/loader.js"
LOADER_URL_WITH_QUERY = f"{LOADER_URL}?v={OVERLAY_VERSION}"
# CSP sources are origins: a path-scoped source (the loader URL) would block
# every other request the overlay makes to the daemon.
LOADER_ORIGIN = "http://127.0.0.1:28799"
LOADER_WS_ORIGIN = "ws://127.0.0.1:28799"

# Shared mod registry: one tool writes app.asar, the others register.
#
# Contract shared with Queengravity's ``scripts/mod-registry.mjs`` (schema 1):
#   <mods>/<id>/manifest.json  {"schema": 1, "id", "name", "preload": {"file",
#                               "sha256", "startMarker", "endMarker"}}
#   <mods>/<id>/<preload.file> the fragment, starting with startMarker and
#                               ending with endMarker
#   <mods>/owner.json          {"schema": 1, "owner", "registrySchema": 1,
#                               "archiveMarker", "markerEntry"}
# <mods> is $ANTIGRAVITY_MODS_DIR or ~/.antigravity-mods.  The owner composes
# every registered fragment into dist/preload.js when it deploys.  While the
# installed archive carries the owner's marker this patcher never writes
# app.asar; it only keeps its own registration current.
MODS_DIR_ENV = "ANTIGRAVITY_MODS_DIR"
MOD_REGISTRY_SCHEMA = 1
MOD_ID = "ask-neon"
MOD_NAME = "Ask-Neon overlay"
MOD_PRELOAD_FILE = "preload.js"
MOD_MANIFEST_FILE = "manifest.json"
MOD_OWNER_FILE = "owner.json"
_MOD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_MAX_OWNER_FILE_BYTES = 16 * 1024

JS_START_MARKER = f"/* AG-ADVISOR-OVERLAY-START {OVERLAY_MARKER_VERSION} */"
JS_END_MARKER = f"/* AG-ADVISOR-OVERLAY-END {OVERLAY_MARKER_VERSION} */"
HTML_START_MARKER = f"<!-- AG-ADVISOR-OVERLAY-START {OVERLAY_MARKER_VERSION} -->"
HTML_END_MARKER = f"<!-- AG-ADVISOR-OVERLAY-END {OVERLAY_MARKER_VERSION} -->"

# The renderer bootstrap is intentionally self-contained, silent on failure and
# scoped to the Antigravity workbench window.  It only talks to loopback.
JS_BOOTSTRAP = r"""
(function () {
  try {
    if (typeof window === 'undefined' || typeof document === 'undefined') return;
    try { if (window.top !== window) return; } catch (e) { return; }
    var loc = window.location || {};
    var proto = String(loc.protocol || '');
    var host = String(loc.hostname || '');
    if (proto !== 'http:' && proto !== 'https:' && proto !== 'vscode-file:' && proto !== 'file:') return;
    if ((proto === 'http:' || proto === 'https:') && host && host !== '127.0.0.1' && host !== 'localhost') return;
    if (window.__AG_ADVISOR_BOOTSTRAP__) return;
    window.__AG_ADVISOR_BOOTSTRAP__ = true;
    var LOADER = '__LOADER_URL__';
    var attempt = 0;
    function inject() {
      try {
        if (document.getElementById('ag-advisor-overlay-loader')) return;
        if (!document.head && !document.documentElement) { setTimeout(inject, 250); return; }
        var s = document.createElement('script');
        s.id = 'ag-advisor-overlay-loader';
        s.src = LOADER + (attempt > 0 ? '&retry=' + attempt : '');
        s.async = true;
        s.onerror = function () {
          try { s.remove(); } catch (e) {}
          attempt += 1;
          setTimeout(inject, Math.min(15000, 1000 * Math.pow(1.5, Math.min(attempt, 6))));
        };
        (document.head || document.documentElement).appendChild(s);
      } catch (e) {
        setTimeout(inject, 2000);
      }
    }
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', function () { setTimeout(inject, 50); }, { once: true });
    } else {
      setTimeout(inject, 50);
    }
  } catch (e) {}
})();
""".strip()
JS_BOOTSTRAP = JS_BOOTSTRAP.replace("__LOADER_URL__", LOADER_URL_WITH_QUERY)

HTML_INJECTION = (
    f'<script id="ag-advisor-overlay-loader" src="{LOADER_URL_WITH_QUERY}" async></script>'
)

ASAR_BLOCK_SIZE = 4 * 1024 * 1024
BACKOFF_DELAYS_SECONDS = (30, 120, 600, 1800)
DEFAULT_MAX_RETRIES_PER_HASH = 3
DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_LOCKS_GUARD = threading.Lock()


class PatchError(RuntimeError):
    """Raised when an installation cannot be read, patched, or restored."""


# ---------------------------------------------------------------------------
# Paths, state and process detection
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _advisor_home() -> Path:
    override = os.environ.get("AG_ADVISOR_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    scoped = _STATE_HOME_OVERRIDE.get()
    if scoped is not None:
        return scoped
    return Path.home() / ".ag-advisor"


_STATE_HOME_OVERRIDE: ContextVar[Path | None] = ContextVar(
    "ag_patch_state_home_override", default=None
)


@contextmanager
def state_home_override(path: str | os.PathLike[str] | None) -> Iterator[None]:
    """Temporarily scope patcher state/lock files (used by daemon tests)."""
    scoped = Path(path).expanduser() if path is not None and str(path).strip() else None
    token = _STATE_HOME_OVERRIDE.set(scoped)
    try:
        yield
    finally:
        _STATE_HOME_OVERRIDE.reset(token)


def state_path() -> Path:
    override = os.environ.get("AG_ADVISOR_PATCH_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    return _advisor_home() / "antigravity_patch" / "state.json"


def lock_path() -> Path:
    override = os.environ.get("AG_ADVISOR_PATCH_LOCK", "").strip()
    if override:
        return Path(override).expanduser()
    return state_path().with_name("patch_ag.lock")


@contextmanager
def patch_lock(
    *, timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS, poll_interval: float = 0.05
) -> Iterator[Path]:
    """Cross-process single-writer lock for patching/restoring Antigravity."""
    path = lock_path()
    try:
        resolved_lock = str(path.resolve())
    except OSError:
        resolved_lock = str(path)
    with _LOCAL_LOCKS_GUARD:
        local_lock = _LOCAL_LOCKS.setdefault(resolved_lock, threading.Lock())
    if not local_lock.acquire(timeout=max(0.0, float(timeout))):
        raise PatchError(f"patch lock busy: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")
    except OSError as exc:
        local_lock.release()
        raise PatchError(f"unable to open patch lock {path}: {exc}") from exc
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise PatchError(f"patch lock busy: {path}") from exc
                time.sleep(max(0.01, poll_interval))
        try:
            handle.seek(0)
            handle.write(f"{os.getpid()} {_utc_now()}\n".encode("utf-8")[:64])
            handle.truncate(64)
            handle.flush()
        except OSError:
            pass
        yield path
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            handle.close()
        except OSError:
            pass
        try:
            local_lock.release()
        except RuntimeError:
            pass


APP_PATCH_LOCK_NAME = ".antigravity-app-patch.lock"
APP_PATCH_LOCK_STALE_SECONDS = 300.0


def _app_patch_lock_path(root: Path) -> Path | None:
    """Shared lock next to app.asar; Subjects of Queengravity uses the same file."""
    mode, asar, files = _locate_targets(root)
    if mode == "asar" and asar is not None:
        return asar.with_name(APP_PATCH_LOCK_NAME)
    if mode == "directory" and files:
        return files[0].parent / APP_PATCH_LOCK_NAME
    return None


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                # Cannot inspect it (permissions / protected process): assume alive.
                return True
            try:
                code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return int(code.value) == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


@contextmanager
def app_patch_lock(
    root: str | os.PathLike[str],
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    poll_interval: float = 0.05,
) -> Iterator[Path | None]:
    """Cooperative lock shared with other tools that rewrite app.asar.

    Subjects of Queengravity acquires the same ``<resources>/.antigravity-app-patch.lock``
    file with O_EXCL create, so the two patchers never swap/write app.asar at the
    same instant. Stale locks are reclaimed by age or a dead owner pid.
    """
    path = _app_patch_lock_path(resolve_ag_root(root))
    if path is None:
        yield None
        return
    payload = json.dumps(
        {
            "tool": "gemini-advisor",
            "pid": os.getpid(),
            "token": f"{time.time_ns()}",
            "created": time.time(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    deadline = time.monotonic() + max(0.0, float(timeout))
    acquired = False
    try:
        while True:
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                acquired = True
                break
            except FileExistsError:
                stale = False
                try:
                    stat = path.stat()
                    if time.time() - stat.st_mtime > APP_PATCH_LOCK_STALE_SECONDS:
                        stale = True
                    else:
                        try:
                            held = json.loads(path.read_text(encoding="utf-8"))
                        except Exception:
                            held = {}
                        pid = held.get("pid") if isinstance(held, dict) else None
                        if (
                            isinstance(pid, int)
                            and pid > 0
                            and pid != os.getpid()
                            and not _pid_is_alive(pid)
                        ):
                            stale = True
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
                if stale:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise PatchError(f"shared app patch lock busy: {path}")
                time.sleep(max(0.01, poll_interval))
            except OSError as exc:
                raise PatchError(f"unable to open shared app patch lock {path}: {exc}") from exc
        yield path
    finally:
        if acquired:
            try:
                if path.read_bytes() == payload:
                    path.unlink()
            except OSError:
                pass


def _utc_from_epoch(ts: float) -> str:
    return (
        datetime.fromtimestamp(float(ts), tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except Exception:
        return None


def _safe_version_slug(version: str | None) -> str:
    raw = str(version or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw)[:32].strip("._")
    return cleaned or "unknown"


def _legacy_backup_path_for(path: Path) -> Path:
    return path.with_name(path.name + ".advisor.bak")


def _version_from_asar_bytes(raw: bytes) -> str | None:
    try:
        header, data_base = parse_asar(raw)
        node = _get_entry(header, "package.json")
        if node and "offset" in node and not node.get("unpacked"):
            offset = data_base + int(node["offset"])
            data = raw[offset : offset + int(node.get("size", 0))]
            pkg = json.loads(data.decode("utf-8", "replace"))
            version = pkg.get("version")
            return str(version) if version else None
    except Exception:
        return None
    return None


def quick_fingerprint(root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Return a cheap stat/readable fingerprint for debouncing updater writes."""
    resolved = resolve_ag_root(root)
    mode, asar, files = _locate_targets(resolved)
    if mode == "asar" and asar is not None:
        try:
            st = asar.stat()
            with asar.open("rb") as handle:
                handle.read(1)
            return {
                "mode": "asar",
                "target": str(asar),
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "readable": True,
            }
        except OSError:
            return {
                "mode": "asar",
                "target": str(asar),
                "size": None,
                "mtime_ns": None,
                "readable": False,
            }
    if mode == "directory":
        entries: list[list[Any]] = []
        readable = True
        for path in files:
            try:
                st = path.stat()
                entries.append([str(path), st.st_size, st.st_mtime_ns])
            except OSError:
                readable = False
        return {"mode": "directory", "targets": entries, "readable": readable}
    return {"mode": mode, "readable": False}


def _candidate_default_roots() -> list[Path]:
    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Antigravity")
    program_files = os.environ.get("PROGRAMFILES", "").strip()
    if program_files:
        candidates.append(Path(program_files) / "Antigravity")
    candidates.append(Path.home() / "AppData" / "Local" / "Programs" / "Antigravity")
    return candidates


def resolve_ag_root(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the Antigravity installation root directory."""
    if explicit is not None and str(explicit).strip():
        candidate = Path(explicit).expanduser()
        return _normalize_root(candidate)
    env_root = os.environ.get("AG_ADVISOR_AG_ROOT", "").strip()
    if env_root:
        return _normalize_root(Path(env_root).expanduser())
    for candidate in _candidate_default_roots():
        if _root_exists(candidate):
            return candidate
    # Return the primary expected location so status can report it cleanly.
    return _candidate_default_roots()[0]


def _normalize_root(candidate: Path) -> Path:
    """Accept an install root, a ``resources`` dir, or the asar path itself."""
    try:
        candidate = candidate.resolve()
    except OSError:
        pass
    if candidate.is_file() and candidate.name.lower() == "app.asar":
        # <root>/resources/app.asar -> <root>
        if candidate.parent.name.lower() == "resources":
            return candidate.parent.parent
        return candidate.parent
    if candidate.name.lower() == "resources" and (candidate / "app.asar").exists():
        return candidate.parent
    return candidate


def _root_exists(root: Path) -> bool:
    return (root / "resources" / "app.asar").is_file() or (root / "app.asar").is_file() or (
        root / "resources" / "app"
    ).is_dir()


def _locate_targets(root: Path) -> tuple[str, Path | None, list[Path]]:
    """Return (mode, asar_path, unpacked_files).

    ``mode`` is one of ``asar``, ``directory`` or ``missing``.
    """
    asar_candidates = [root / "resources" / "app.asar", root / "app.asar"]
    for asar in asar_candidates:
        if asar.is_file():
            return "asar", asar, []
    app_dirs = [root / "resources" / "app", root / "app"]
    for app_dir in app_dirs:
        if app_dir.is_dir():
            targets: list[Path] = []
            preload = app_dir / "dist" / "preload.js"
            if preload.is_file():
                targets.append(preload)
            for html in sorted(app_dir.glob("out/**/workbench*.html")):
                if html.is_file():
                    targets.append(html)
            if not targets:
                # Fall back to a shallow search for preload/entry scripts.
                for extra in sorted(app_dir.glob("out/**/preload*.js")):
                    if extra.is_file():
                        targets.append(extra)
                        break
            if targets:
                return "directory", None, targets
            return "missing", None, []
    return "missing", None, []


def _read_antigravity_version(root: Path, asar_path: Path | None) -> str | None:
    try:
        if asar_path is not None and asar_path.is_file():
            raw = asar_path.read_bytes()
            header, data_base = parse_asar(raw)
            node = _get_entry(header, "package.json")
            if node and "offset" in node and not node.get("unpacked"):
                offset = data_base + int(node["offset"])
                data = raw[offset : offset + int(node.get("size", 0))]
                pkg = json.loads(data.decode("utf-8", "replace"))
                version = pkg.get("version")
                return str(version) if version else None
        pkg_path = root / "resources" / "app" / "package.json"
        if pkg_path.is_file():
            pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
            version = pkg.get("version")
            return str(version) if version else None
        resources_pkg = root / "resources" / "app.asar.unpacked" / "package.json"
        if resources_pkg.is_file():
            pkg = json.loads(resources_pkg.read_text(encoding="utf-8", errors="replace"))
            version = pkg.get("version")
            return str(version) if version else None
    except Exception:
        return None
    return None


def _read_state() -> dict[str, Any]:
    path = state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(update: Mapping[str, Any]) -> None:
    path = state_path()
    data = _read_state()
    data.update(update)
    data["updated_at"] = _utc_now()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception:
        # State is advisory bookkeeping; failing to write it must not corrupt
        # the patched installation.
        pass


def removed_by_user() -> bool:
    """True after ``--restore``, until ``--apply``: nothing may re-patch by itself."""

    return bool(_read_state().get("removed_by_user"))


def record_patch_failure(
    asar_sha256: str,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES_PER_HASH,
    last_error: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Record a failed automatic patch attempt and compute its backoff window."""
    ts = float(now) if now is not None else time.time()
    state = _read_state()
    previous_sha = state.get("failed_sha256")
    previous_count = int(state.get("fail_count") or 0) if previous_sha == asar_sha256 else 0
    fail_count = previous_count + 1
    max_retries = max(1, int(max_retries))
    if fail_count >= max_retries:
        locked = True
        next_retry_at = None
    else:
        locked = False
        delay = BACKOFF_DELAYS_SECONDS[min(fail_count - 1, len(BACKOFF_DELAYS_SECONDS) - 1)]
        next_retry_at = _utc_from_epoch(ts + delay)
    update: dict[str, Any] = {
        "failed_sha256": asar_sha256,
        "fail_count": fail_count,
        "max_retries_per_hash": max_retries,
        "next_retry_at": next_retry_at,
        "last_failure_at": _utc_from_epoch(ts),
        "last_error": last_error,
    }
    _write_state(update)
    return {
        **update,
        "locked": locked,
        "delay_seconds": 0 if locked else BACKOFF_DELAYS_SECONDS[min(fail_count - 1, len(BACKOFF_DELAYS_SECONDS) - 1)],
    }


def clear_patch_failures() -> None:
    state = _read_state()
    keys = ("failed_sha256", "fail_count", "next_retry_at", "last_error", "last_failure_at")
    if any(state.get(key) not in (None, 0, "") for key in keys):
        _write_state(
            {
                "failed_sha256": None,
                "fail_count": 0,
                "next_retry_at": None,
                "last_error": None,
                "last_failure_at": None,
            }
        )


def backoff_status(
    asar_sha256: str,
    *,
    max_retries: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    state = _read_state()
    ts = float(now) if now is not None else time.time()
    failed_sha = str(state.get("failed_sha256") or "")
    fail_count = int(state.get("fail_count") or 0)
    if not asar_sha256 or failed_sha != asar_sha256:
        return {
            "active": False,
            "locked": False,
            "remaining_s": 0.0,
            "fail_count": 0,
            "next_retry_at": None,
            "max_retries_per_hash": int(max_retries or state.get("max_retries_per_hash") or DEFAULT_MAX_RETRIES_PER_HASH),
        }
    max_r = int(max_retries or state.get("max_retries_per_hash") or DEFAULT_MAX_RETRIES_PER_HASH)
    locked = fail_count >= max_r
    next_retry_at = state.get("next_retry_at")
    next_epoch = _parse_iso_timestamp(next_retry_at)
    remaining = max(0.0, next_epoch - ts) if (next_epoch is not None and not locked) else 0.0
    return {
        "active": bool(locked or remaining > 0),
        "locked": bool(locked),
        "remaining_s": remaining,
        "fail_count": fail_count,
        "next_retry_at": next_retry_at,
        "max_retries_per_hash": max_r,
    }


def build_patch_status(status: Mapping[str, Any], *, watcher_owner: str) -> dict[str, Any]:
    """Build the unified overlay patch status payload used by API/CLI/watcher."""
    state_data = _read_state()
    asar_sha = str(status.get("asar_sha256") or "")
    max_retries = int(state_data.get("max_retries_per_hash") or DEFAULT_MAX_RETRIES_PER_HASH)
    backoff = backoff_status(asar_sha, max_retries=max_retries)
    ok = bool(status.get("ok", True))
    mode = status.get("mode")
    patched = bool(status.get("patched"))
    up_to_date = bool(status.get("up_to_date"))
    running = bool(status.get("antigravity_running"))
    managed_by = status.get("managed_by")
    if not ok or mode == "missing":
        state = "unknown"
    elif patched and up_to_date:
        state = "patched"
    elif managed_by:
        state = "pending_owner"
    elif backoff.get("active"):
        state = "failed_backoff"
    elif running:
        state = "pending_close"
    else:
        state = "unknown"
    return {
        "ok": ok,
        "state": state,
        "ag_version": status.get("antigravity_version"),
        "asar_sha256_short": asar_sha[:12],
        "asar_sha256": asar_sha,
        "last_error": status.get("error") or state_data.get("last_error"),
        "next_retry_at": backoff.get("next_retry_at"),
        "watcher_owner": watcher_owner,
        "antigravity_running": running,
        "patched": patched,
        "up_to_date": up_to_date,
        "mode": mode,
        "managed_by": managed_by,
        "root": status.get("root"),
        "fail_count": int(backoff.get("fail_count") or 0),
        "max_retries_per_hash": max_retries,
    }


def is_antigravity_running(root: Path | None = None) -> bool:
    """Best-effort check for Antigravity processes belonging to ``root``.

    Uses Win32 process enumeration directly via ctypes on Windows so no
    third-party dependency is required.  On non-Windows systems we fall back to
    scanning ``/proc`` or conservatively returning False (callers can still pass
    ``--force`` explicitly).
    """
    if os.name == "nt":
        return _windows_antigravity_running(root)
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace").lower()
            except Exception:
                continue
            if "antigravity" in cmdline:
                if root is None or str(root).lower() in cmdline:
                    return True
    except Exception:
        return False
    return False


def _windows_antigravity_running(root: Path | None) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == INVALID_HANDLE_VALUE or not snapshot:
            return False
        root_norm: str | None = None
        if root is not None:
            try:
                root_norm = os.path.normcase(str(root.resolve())).rstrip("\\/")
            except OSError:
                root_norm = os.path.normcase(str(root)).rstrip("\\/")
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                name = str(entry.szExeFile or "").lower()
                if name.startswith("antigravity") and name.endswith(".exe"):
                    pid = int(entry.th32ProcessID)
                    exe_path = _windows_process_path(pid, PROCESS_QUERY_LIMITED_INFORMATION)
                    if root_norm is None:
                        return True
                    if exe_path:
                        exe_norm = os.path.normcase(exe_path)
                        if exe_norm.startswith(root_norm + os.sep) or exe_norm == root_norm:
                            return True
                    else:
                        # If we cannot inspect the executable path, be
                        # conservative only if the process name matches the
                        # default installation layout.
                        if root_norm.endswith(os.path.normcase(os.path.join("programs", "antigravity"))):
                            return True
                entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            try:
                kernel32.CloseHandle(snapshot)
            except Exception:
                pass
    except Exception:
        return False
    return False


def _windows_process_path(pid: int, access: int) -> str | None:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            return None
        try:
            buf_size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(buf_size)):
                return buffer.value
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Markers and patch rendering
# ---------------------------------------------------------------------------


def _js_patch_block() -> bytes:
    body = f"{JS_START_MARKER}\n{JS_BOOTSTRAP}\n{JS_END_MARKER}".encode("utf-8")
    return body


def _html_patch_block() -> bytes:
    body = f"{HTML_START_MARKER}\n{HTML_INJECTION}\n{HTML_END_MARKER}".encode("utf-8")
    return body


def _marker_span(data: bytes, start_marker: bytes, end_marker: bytes) -> tuple[int, int] | None:
    start = data.find(start_marker)
    if start < 0:
        return None
    end = data.find(end_marker, start + len(start_marker))
    if end < 0:
        return None
    return start, end + len(end_marker)


def _extract_patch_block(data: bytes, kind: str) -> bytes | None:
    if kind == "html":
        start_b, end_b = HTML_START_MARKER.encode("utf-8"), HTML_END_MARKER.encode("utf-8")
    else:
        start_b, end_b = JS_START_MARKER.encode("utf-8"), JS_END_MARKER.encode("utf-8")
    span = _marker_span(data, start_b, end_b)
    if span is None:
        return None
    return data[span[0] : span[1]]


def _marker_present(data: bytes, kind: str) -> bool:
    if kind == "js":
        return JS_START_MARKER.encode("utf-8") in data and JS_END_MARKER.encode("utf-8") in data
    return HTML_START_MARKER.encode("utf-8") in data and HTML_END_MARKER.encode("utf-8") in data


def _patch_kind_for_path(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".html") or lower.endswith(".htm"):
        return "html"
    return "js"


def _render_patched_bytes(data: bytes, kind: str) -> bytes:
    if kind == "html":
        start_b, end_b = HTML_START_MARKER.encode("utf-8"), HTML_END_MARKER.encode("utf-8")
        block = _html_patch_block()
    else:
        start_b, end_b = JS_START_MARKER.encode("utf-8"), JS_END_MARKER.encode("utf-8")
        block = _js_patch_block()

    span = _marker_span(data, start_b, end_b)
    if span is not None:
        start, end = span
        result = data[:start] + block + data[end:]
    elif kind == "html":
        patched_html = _patch_html_csp(data.decode("utf-8", "replace"))
        raw = patched_html.encode("utf-8")
        lower = raw.lower()
        idx = lower.rfind(b"</body>")
        if idx >= 0:
            result = raw[:idx] + block + b"\n" + raw[idx:]
        else:
            result = raw + (b"" if raw.endswith(b"\n") else b"\n") + block + b"\n"
    else:
        result = data + (b"" if data.endswith(b"\n") else b"\n") + block + b"\n"

    if kind == "html":
        # Make sure CSP updates are also applied if the marker already existed
        # from an older bootstrap layout.
        text = result.decode("utf-8", "replace")
        new_text = _patch_html_csp(text)
        if new_text != text:
            result = new_text.encode("utf-8")
    return result


_CSP_META_RE = re.compile(
    r'(<meta\b[^>]*http-equiv\s*=\s*["\']Content-Security-Policy["\'][^>]*>)',
    re.IGNORECASE,
)
_CSP_CONTENT_RE = re.compile(r'''(content\s*=\s*)(["'])(.*?)\2''', re.IGNORECASE | re.DOTALL)
# Fetch directives the overlay needs, and the loopback sources it adds to them.
_CSP_OVERLAY_SOURCES: dict[str, tuple[str, ...]] = {
    "script-src": (LOADER_ORIGIN,),
    "connect-src": (LOADER_ORIGIN, LOADER_WS_ORIGIN),
}
_CSP_OWN_SOURCES = frozenset({LOADER_ORIGIN, LOADER_WS_ORIGIN, LOADER_URL})
# What releases before the origin fix appended when a directive was missing.
# Those directives replaced the policy inherited from default-src with
# 'self' plus the loader path, which blocked every other script and connection.
_CSP_LEGACY_ADDED = (
    ["script-src", "'self'", LOADER_URL],
    ["connect-src", "'self'", LOADER_URL, LOADER_WS_ORIGIN],
)


def _parse_csp(csp: str) -> list[list[str]]:
    directives: list[list[str]] = []
    for raw_dir in csp.split(";"):
        tokens = raw_dir.strip().split()
        if tokens:
            directives.append(tokens)
    return directives


def _csp_values(directives: list[list[str]], name: str) -> list[str] | None:
    for tokens in directives:
        if tokens[0].lower() == name:
            return list(tokens[1:])
    return None


def _csp_legacy_added(directives: list[list[str]]) -> set[int]:
    """Indexes of trailing directives that an older release appended."""
    found: set[int] = set()
    for index in range(len(directives) - 1, -1, -1):
        tokens = [directives[index][0].lower(), *directives[index][1:]]
        if tokens not in _CSP_LEGACY_ADDED:
            break
        found.add(index)
    return found


def _csp_with_sources(values: Iterable[str], extra: Iterable[str]) -> list[str]:
    out = [v for v in values if v.lower() != "'none'" and v != LOADER_URL]
    for source in extra:
        if source not in out:
            out.append(source)
    return out


def _patch_csp_value(csp: str) -> str:
    """Allow the overlay's loopback origin without narrowing anything else.

    A missing script-src/connect-src inherits default-src, so one added for the
    overlay starts from default-src's sources.  Directives an older release
    appended in place of a missing one are rebuilt the same way.
    """
    directives = _parse_csp(csp)
    default = _csp_values(directives, "default-src")
    legacy = _csp_legacy_added(directives) if default is not None else set()
    seen: set[str] = set()
    out: list[list[str]] = []
    for index, tokens in enumerate(directives):
        name = tokens[0].lower()
        values = list(tokens[1:])
        if name in _CSP_OVERLAY_SOURCES:
            seen.add(name)
            base = default if index in legacy and default is not None else values
            values = _csp_with_sources(base, _CSP_OVERLAY_SOURCES[name])
        elif name == "style-src" and "'unsafe-inline'" not in values:
            values.append("'unsafe-inline'")
        out.append([tokens[0], *values])
    if default is not None:
        for name, extra in _CSP_OVERLAY_SOURCES.items():
            if name not in seen:
                out.append([name, *_csp_with_sources(default, extra)])
    if out == directives:
        return csp
    return "; ".join(" ".join(tokens) for tokens in out)


def _unpatch_csp_value(csp: str) -> str:
    """Remove the overlay's sources, keeping everything another tool added.

    A fetch directive that is left equal to default-src is dropped: it either
    did not exist before or meant the same as inheriting default-src.  The
    'unsafe-inline' added to an existing style-src cannot be told apart from
    an original one and stays.
    """
    directives = _parse_csp(csp)
    default = _csp_values(directives, "default-src")
    inherited = None if default is None else [v for v in default if v.lower() != "'none'"]
    legacy = _csp_legacy_added(directives) if default is not None else set()
    out: list[list[str]] = []
    changed = False
    for index, tokens in enumerate(directives):
        name = tokens[0].lower()
        if name in _CSP_OVERLAY_SOURCES:
            if index in legacy:
                changed = True
                continue
            values = [v for v in tokens[1:] if v not in _CSP_OWN_SOURCES]
            if len(values) != len(tokens) - 1:
                changed = True
                if inherited is not None and values == inherited:
                    continue
                if not values:
                    values = ["'none'"]
            out.append([tokens[0], *values])
            continue
        out.append(tokens)
    if not changed:
        return csp
    return "; ".join(" ".join(tokens) for tokens in out)


def _rewrite_csp_meta(html: str, rewrite: Callable[[str], str]) -> str:
    def _update_meta(match: re.Match[str]) -> str:
        tag = match.group(1)
        cm = _CSP_CONTENT_RE.search(tag)
        if not cm:
            return tag
        csp_new = rewrite(cm.group(3))
        if csp_new == cm.group(3):
            return tag
        return tag[: cm.start(3)] + csp_new + tag[cm.end(3) :]

    return _CSP_META_RE.sub(_update_meta, html)


def _patch_html_csp(html: str) -> str:
    """Add loopback sources to an existing CSP meta tag, if present."""
    return _rewrite_csp_meta(html, _patch_csp_value)


def _unpatch_html_csp(html: str) -> str:
    return _rewrite_csp_meta(html, _unpatch_csp_value)


def _remove_patch_bytes(data: bytes, kind: str) -> bytes:
    """Remove this patcher's block (and the newline it added after it) and CSP sources."""
    if kind == "html":
        start_b, end_b = HTML_START_MARKER.encode("utf-8"), HTML_END_MARKER.encode("utf-8")
    else:
        start_b, end_b = JS_START_MARKER.encode("utf-8"), JS_END_MARKER.encode("utf-8")
    span = _marker_span(data, start_b, end_b)
    result = data
    if span is not None:
        start, end = span
        if data[end : end + 1] == b"\n":
            end += 1
        result = data[:start] + data[end:]
    if kind == "html":
        text = result.decode("utf-8", "replace")
        result = _unpatch_html_csp(text).encode("utf-8")
    return result


def _is_pure_patch_of(current: bytes, pristine: bytes, kind: str) -> bool:
    """True when ``current`` is exactly this release's patch applied to ``pristine``."""
    try:
        return _render_patched_bytes(pristine, kind) == current
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Shared mod registry (see MODS_DIR_ENV above for the contract)
# ---------------------------------------------------------------------------


def mods_dir() -> Path:
    override = os.environ.get(MODS_DIR_ENV, "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return Path.home() / ".antigravity-mods"


def _mod_manifest_bytes(fragment: bytes) -> bytes:
    manifest = {
        "schema": MOD_REGISTRY_SCHEMA,
        "id": MOD_ID,
        "name": MOD_NAME,
        "preload": {
            "file": MOD_PRELOAD_FILE,
            "sha256": hashlib.sha256(fragment).hexdigest(),
            "startMarker": JS_START_MARKER,
            "endMarker": JS_END_MARKER,
        },
    }
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _regular_file_bytes(path: Path, *, limit: int) -> bytes | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def register_overlay_mod() -> dict[str, Any]:
    """Write (or refresh) this overlay's registration.  Idempotent.

    The fragment is written before the manifest, and the manifest carries the
    fragment's SHA-256, so a reader never pairs a manifest with a torn fragment.
    """
    directory = mods_dir() / MOD_ID
    if directory.is_symlink():
        raise PatchError(f"refusing to register through a symlink: {directory}")
    fragment = _js_patch_block()
    manifest = _mod_manifest_bytes(fragment)
    changed = False
    for name, content in ((MOD_PRELOAD_FILE, fragment), (MOD_MANIFEST_FILE, manifest)):
        target = directory / name
        if target.is_symlink():
            raise PatchError(f"refusing to write through a symlink: {target}")
        if _regular_file_bytes(target, limit=len(content)) == content:
            continue
        _atomic_write_bytes(target, content)
        changed = True
    return {"registered": True, "changed": changed, "path": str(directory)}


def unregister_overlay_mod() -> dict[str, Any]:
    directory = mods_dir() / MOD_ID
    removed = False
    if directory.is_dir() and not directory.is_symlink():
        for name in (MOD_MANIFEST_FILE, MOD_PRELOAD_FILE):
            target = directory / name
            try:
                target.unlink()
                removed = True
            except FileNotFoundError:
                pass
        try:
            directory.rmdir()
        except OSError:
            pass
    return {"registered": False, "removed": removed, "path": str(directory)}


def ensure_overlay_registration() -> dict[str, Any]:
    """Best-effort registration used by status paths; never raises."""
    try:
        return register_overlay_mod()
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        return {"registered": False, "error": f"{type(exc).__name__}: {exc}"}


def read_mod_owner() -> dict[str, Any] | None:
    """Return the declared app.asar owner, or None when absent or malformed."""
    raw = _regular_file_bytes(mods_dir() / MOD_OWNER_FILE, limit=_MAX_OWNER_FILE_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 1:
        return None
    if data.get("registrySchema") != MOD_REGISTRY_SCHEMA:
        return None
    owner = data.get("owner")
    marker = data.get("archiveMarker")
    entry = data.get("markerEntry", "dist/preload.js")
    if not isinstance(owner, str) or not _MOD_NAME_RE.match(owner) or owner == MOD_ID:
        return None
    if not isinstance(marker, str) or not 8 <= len(marker) <= 200:
        return None
    if (
        not isinstance(entry, str)
        or not entry
        or len(entry) > 200
        or entry.startswith("/")
        or ".." in entry.split("/")
    ):
        return None
    return {"owner": owner, "archiveMarker": marker, "markerEntry": entry}


def _archive_entry_bytes(raw: bytes, header: Mapping[str, Any], data_base: int, path: str) -> bytes | None:
    node = _get_entry(header, path)
    if not node or "offset" not in node or node.get("unpacked") or node.get("link") is not None:
        return None
    offset = data_base + int(node["offset"])
    return raw[offset : offset + int(node.get("size", 0))]


def _archive_owner(raw: bytes, header: Mapping[str, Any], data_base: int) -> str | None:
    """Name of the registry owner whose marker is in this archive, if any."""
    owner = read_mod_owner()
    if owner is None:
        return None
    data = _archive_entry_bytes(raw, header, data_base, owner["markerEntry"])
    if data is None or owner["archiveMarker"].encode("utf-8") not in data:
        return None
    return str(owner["owner"])


# ---------------------------------------------------------------------------
# ASAR container reader / rebuilder
# ---------------------------------------------------------------------------


def parse_asar(raw: bytes) -> tuple[dict[str, Any], int]:
    """Parse an ASAR byte string, returning ``(header_json, data_base)``."""
    if len(raw) < 16:
        raise PatchError("app.asar is too small to contain an ASAR header")
    try:
        a, b, c, d = struct.unpack_from("<4I", raw, 0)
    except struct.error as exc:
        raise PatchError(f"invalid ASAR size prefix: {exc}") from exc
    if a != 4:
        raise PatchError(f"unsupported ASAR header prefix {a} (expected 4)")
    if not (b >= 8 and c == b - 4 and d <= c):
        raise PatchError(f"invalid ASAR header sizes: {a}, {b}, {c}, {d}")
    data_base = 8 + b
    if 16 + d > len(raw) or data_base > len(raw) or data_base % 4 != 0:
        raise PatchError("ASAR header points outside archive or is misaligned")
    try:
        header = json.loads(raw[16 : 16 + d].decode("utf-8"))
    except Exception as exc:
        raise PatchError(f"ASAR header JSON could not be parsed: {exc}") from exc
    if not isinstance(header, dict) or not isinstance(header.get("files"), dict):
        raise PatchError("ASAR header is missing a files map")
    return header, data_base


def _get_entry(header: Mapping[str, Any], archive_path: str) -> dict[str, Any] | None:
    node: Any = header
    for part in archive_path.split("/"):
        if not isinstance(node, Mapping):
            return None
        files = node.get("files")
        if not isinstance(files, Mapping) or part not in files:
            return None
        node = files[part]
    return node if isinstance(node, dict) else None


def _walk_entries(header: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}

    def _walk(node: Any, prefix: str) -> None:
        if not isinstance(node, Mapping):
            return
        files = node.get("files")
        if not isinstance(files, Mapping):
            return
        for name, child in files.items():
            path = f"{prefix}{name}"
            if isinstance(child, Mapping) and isinstance(child.get("files"), Mapping):
                _walk(child, path + "/")
            elif isinstance(child, dict):
                entries[path] = child

    _walk(header, "")
    return entries


def _compute_integrity(content: bytes) -> dict[str, Any]:
    full = hashlib.sha256(content).hexdigest()
    blocks: list[str] = []
    if not content:
        blocks.append(full)
    else:
        for start in range(0, len(content), ASAR_BLOCK_SIZE):
            blocks.append(hashlib.sha256(content[start : start + ASAR_BLOCK_SIZE]).hexdigest())
    return {
        "algorithm": "SHA256",
        "hash": full,
        "blockSize": ASAR_BLOCK_SIZE,
        "blocks": blocks,
    }


def _rebuild_asar(
    raw: bytes,
    header: dict[str, Any],
    data_base: int,
    replacements: Mapping[str, bytes],
) -> tuple[bytes, list[str]]:
    header = copy.deepcopy(header)
    entries = _walk_entries(header)
    packed: list[tuple[int, str, dict[str, Any]]] = []
    for path, node in entries.items():
        if node.get("unpacked") or node.get("link") is not None:
            if path in replacements:
                raise PatchError(f"cannot patch unpacked/link entry {path}")
            continue
        if "offset" not in node:
            continue
        try:
            offset = int(node["offset"])
            size = int(node.get("size", 0))
        except (TypeError, ValueError) as exc:
            raise PatchError(f"invalid ASAR offset/size for {path}") from exc
        if offset < 0 or size < 0 or data_base + offset + size > len(raw):
            raise PatchError(f"ASAR entry {path} points outside archive data")
        packed.append((offset, path, node))

    packed.sort(key=lambda item: (item[0], item[1]))
    data_parts: list[bytes] = []
    new_offset = 0
    touched: list[str] = []
    for _old_offset, path, node in packed:
        size = int(node.get("size", 0))
        old_offset = int(node["offset"])
        if path in replacements:
            content = bytes(replacements[path])
            touched.append(path)
        else:
            content = raw[data_base + old_offset : data_base + old_offset + size]
        node["size"] = len(content)
        node["offset"] = str(new_offset)
        if path in replacements or "integrity" in node:
            node["integrity"] = _compute_integrity(content)
        data_parts.append(content)
        new_offset += len(content)

    for path in replacements:
        if path not in entries:
            raise PatchError(f"ASAR entry not found: {path}")
        if path not in touched:
            raise PatchError(f"ASAR entry {path} is not packed and cannot be rewritten")

    header_json = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padding = (4 - ((16 + len(header_json)) % 4)) % 4
    b = 8 + len(header_json) + padding
    header_bytes = (
        struct.pack("<4I", 4, b, b - 4, len(header_json)) + header_json + (b"\x00" * padding)
    )
    return header_bytes + b"".join(data_parts), touched


# ---------------------------------------------------------------------------
# Atomic file writes and backups
# ---------------------------------------------------------------------------


def _validate_js_source(label: str, data: bytes) -> None:
    """Reject invalid JavaScript before it can be written into a patch target."""
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        return
    fd, temp_name = tempfile.mkstemp(prefix="ag-advisor-check-", suffix=".js")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        try:
            completed = subprocess.run(
                [node, "--check", str(temp_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
        except Exception as exc:
            raise PatchError(f"JavaScript syntax validation could not run for {label}: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).decode("utf-8", "replace").strip()
            raise PatchError(f"JavaScript syntax validation failed for {label}: {detail[:400]}")
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass


def _verify_rebuilt_asar(
    old_raw: bytes,
    old_header: Mapping[str, Any],
    old_data_base: int,
    new_raw: bytes,
    replacements: Mapping[str, bytes],
) -> None:
    """Verify the rebuilt archive before it is allowed to replace app.asar.

    Checks that the candidate parses, keeps the exact same entry set, changes
    only the intended entries, preserves every other file's bytes, and carries
    matching per-file integrity hashes.
    """
    old_entries = _walk_entries(old_header)
    try:
        new_header, new_data_base = parse_asar(new_raw)
    except Exception as exc:
        raise PatchError(f"rebuilt archive failed to parse: {exc}") from exc
    new_entries = _walk_entries(new_header)
    if set(old_entries) != set(new_entries):
        raise PatchError("rebuilt archive changed its entry list")
    for path, old_node in old_entries.items():
        new_node = new_entries[path]
        if old_node.get("link") is not None or new_node.get("link") is not None:
            if old_node.get("link") != new_node.get("link"):
                raise PatchError(f"rebuilt archive changed link entry {path}")
            continue
        if bool(old_node.get("unpacked")) or bool(new_node.get("unpacked")):
            if bool(old_node.get("unpacked")) != bool(new_node.get("unpacked")):
                raise PatchError(f"rebuilt archive changed unpacked flag for {path}")
            continue
        if "offset" not in new_node or "offset" not in old_node:
            raise PatchError(f"rebuilt archive lost entry data for {path}")
        if path in replacements:
            expected = bytes(replacements[path])
        else:
            old_offset = old_data_base + int(old_node["offset"])
            old_size = int(old_node.get("size", 0))
            expected = old_raw[old_offset : old_offset + old_size]
        new_offset = new_data_base + int(new_node["offset"])
        new_size = int(new_node.get("size", 0))
        actual = new_raw[new_offset : new_offset + new_size]
        if actual != expected:
            raise PatchError(f"rebuilt archive bytes mismatch for {path}")
        integrity = new_node.get("integrity")
        if isinstance(integrity, Mapping) and integrity.get("hash"):
            if str(integrity["hash"]).lower() != hashlib.sha256(actual).hexdigest():
                raise PatchError(f"rebuilt archive integrity mismatch for {path}")


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".advisor.tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        # On Windows, os.replace is atomic on the same volume.
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _backup_path_for(
    path: Path,
    *,
    version: str | None = None,
    pristine_sha256: str | None = None,
) -> Path:
    if version is None and pristine_sha256 is None:
        return _legacy_backup_path_for(path)
    slug = _safe_version_slug(version)
    digest = re.sub(r"[^0-9a-f]", "", (pristine_sha256 or "").lower())[:8] or "nohash"
    return path.with_name(f"{path.name}.{slug}.{digest}.advisor.bak")


def _find_backup_for_target(path: Path, *, version: str | None) -> Path | None:
    """Locate the pristine backup matching ``path`` and current vendor version.

    Keyed backups are named ``<file>.<version>.<sha8>.advisor.bak``.  Legacy
    ``<file>.advisor.bak`` remains readable when its embedded version matches.
    """
    legacy = _legacy_backup_path_for(path)
    try:
        candidates = sorted({*path.parent.glob(path.name + ".*.advisor.bak"), legacy})
    except OSError:
        candidates = [legacy]
    candidates = [candidate for candidate in candidates if candidate.is_file()]
    if not candidates:
        return None
    state_bp = str(_read_state().get("backup_path") or "")
    slug = _safe_version_slug(version) if version else None
    is_asar = path.name.lower() == "app.asar"
    scored: list[tuple[int, int, Path]] = []
    for candidate in candidates:
        candidate_version: str | None = None
        if is_asar:
            try:
                raw = candidate.read_bytes()
                parse_asar(raw)
                candidate_version = _version_from_asar_bytes(raw)
            except Exception:
                continue
            if version and candidate_version and candidate_version != version:
                continue
            if version and slug and f".{slug}." in candidate.name and candidate_version is None:
                continue
        else:
            if candidate.name != legacy.name and candidate.name.startswith(path.name + ".") and candidate.name.endswith(".advisor.bak"):
                middle = candidate.name[len(path.name) + 1 : -len(".advisor.bak")]
                parts = middle.rsplit(".", 1)
                if len(parts) == 2 and len(parts[1]) == 8:
                    candidate_version = parts[0]
                else:
                    candidate_version = middle
            elif candidate.name == legacy.name:
                candidate_version = version if (not state_bp or state_bp == str(candidate)) else None
            if version and candidate_version and candidate_version != version:
                continue
        score = 0
        if version and candidate_version == version:
            score += 1
        if str(candidate) == state_bp:
            score += 4
        if candidate.name != legacy.name:
            score += 2
        try:
            mtime_ns = candidate.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        scored.append((score, mtime_ns, candidate))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2]


def _write_backup(path: Path, content: bytes, *, backup_path: Path | None = None) -> Path:
    backup = backup_path or _backup_path_for(path)
    try:
        if backup.is_file() and backup.read_bytes() == content:
            return backup
    except OSError:
        pass
    _atomic_write_bytes(backup, content)
    return backup


# ---------------------------------------------------------------------------
# Target inspection / patch / restore
# ---------------------------------------------------------------------------


def _asar_target_paths(header: Mapping[str, Any]) -> list[str]:
    """Return archive paths that should carry the overlay bootstrap."""
    entries = _walk_entries(header)
    targets: list[str] = []
    if "dist/preload.js" in entries:
        targets.append("dist/preload.js")
    else:
        # Fall back to the first plausible preload entry.
        for path in sorted(entries):
            lower = path.lower()
            if lower.endswith("preload.js") and "node_modules/" not in lower:
                targets.append(path)
                break
    for path in sorted(entries):
        lower = path.lower()
        if lower.endswith(".html") and "workbench" in Path(lower).name:
            targets.append(path)
    return targets


def _inspect_asar(asar: Path) -> dict[str, Any]:
    raw = asar.read_bytes()
    header, data_base = parse_asar(raw)
    entries = _walk_entries(header)
    targets = _asar_target_paths(header)
    if not targets:
        raise PatchError("no preload.js or workbench HTML entry found inside app.asar")
    details: dict[str, Any] = {}
    for path in targets:
        node = entries[path]
        if node.get("unpacked") or "offset" not in node:
            raise PatchError(f"target entry {path} is unpacked and cannot be patched safely")
        offset = data_base + int(node["offset"])
        data = raw[offset : offset + int(node.get("size", 0))]
        kind = _patch_kind_for_path(path)
        present = _marker_present(data, kind)
        desired_block = _html_patch_block() if kind == "html" else _js_patch_block()
        up_to_date = present and _extract_patch_block(data, kind) == desired_block
        details[path] = {
            "kind": kind,
            "patched": present,
            "up_to_date": up_to_date,
            "size": len(data),
        }
    patched = bool(details) and all(item["patched"] for item in details.values())
    up_to_date = bool(details) and all(item["up_to_date"] for item in details.values())
    asar_sha256 = hashlib.sha256(raw).hexdigest()
    version = _version_from_asar_bytes(raw)
    active_backup = _find_backup_for_target(asar, version=version)
    if active_backup is not None:
        backup_path_value: str | None = str(active_backup)
        backup_exists = active_backup.is_file()
    elif not patched:
        backup_path_value = str(
            _backup_path_for(asar, version=version, pristine_sha256=asar_sha256)
        )
        backup_exists = False
    else:
        backup_path_value = None
        backup_exists = False
    return {
        "mode": "asar",
        "target": str(asar),
        "backup_path": backup_path_value,
        "backup_exists": backup_exists,
        "entries": details,
        "patched": patched,
        "up_to_date": up_to_date,
        "managed_by": _archive_owner(raw, header, data_base),
        "asar_version": version,
        "asar_sha256": asar_sha256,
        "raw": raw,
        "header": header,
        "data_base": data_base,
        "targets": targets,
    }


def _strip_patch(data: bytes, kind: str) -> bytes:
    if kind == "html":
        start_b, end_b = HTML_START_MARKER.encode("utf-8"), HTML_END_MARKER.encode("utf-8")
    else:
        start_b, end_b = JS_START_MARKER.encode("utf-8"), JS_END_MARKER.encode("utf-8")
    span = _marker_span(data, start_b, end_b)
    if span is None:
        return data
    start, end = span
    return data[:start] + data[end:]


def _inspect_directory(files: list[Path], *, version: str | None = None) -> dict[str, Any]:
    details: dict[str, Any] = {}
    active_backups: list[Path] = []
    for path in files:
        data = path.read_bytes()
        kind = _patch_kind_for_path(str(path))
        present = _marker_present(data, kind)
        desired_block = _html_patch_block() if kind == "html" else _js_patch_block()
        sha256 = hashlib.sha256(data).hexdigest()
        found = _find_backup_for_target(path, version=version)
        if found is not None:
            backup_path = str(found)
            backup_exists = True
            active_backups.append(found)
        else:
            backup_path = str(
                _backup_path_for(path, version=version, pristine_sha256=sha256)
            )
            backup_exists = False
        details[str(path)] = {
            "kind": kind,
            "patched": present,
            "up_to_date": present and _extract_patch_block(data, kind) == desired_block,
            "size": len(data),
            "backup_path": backup_path,
            "backup_exists": backup_exists,
        }
    patched = bool(details) and all(item["patched"] for item in details.values())
    up_to_date = bool(details) and all(item["up_to_date"] for item in details.values())
    backups = [str(path) for path in active_backups if path.is_file()]
    fallback_backup = details[str(files[0])]["backup_path"] if files else None
    return {
        "mode": "directory",
        "target": str(files[0].parent) if files else None,
        "backup_path": backups[0] if backups else fallback_backup,
        "backup_exists": bool(backups),
        "entries": details,
        "patched": patched,
        "up_to_date": up_to_date,
        "files": files,
    }


def _inspect(root: Path) -> dict[str, Any]:
    mode, asar, files = _locate_targets(root)
    base: dict[str, Any] = {
        "ok": True,
        "root": str(root),
        "mode": mode,
        "antigravity_version": _read_antigravity_version(root, asar),
        "marker_version": OVERLAY_MARKER_VERSION,
        "loader_url": LOADER_URL,
    }
    if mode == "missing":
        base.update(
            {
                "patched": False,
                "up_to_date": False,
                "target": None,
                "backup_path": None,
                "backup_exists": False,
                "entries": {},
                "message": "Antigravity installation root or app.asar not found",
            }
        )
        return base
    try:
        if mode == "asar":
            info = _inspect_asar(asar)
        else:
            info = _inspect_directory(files, version=base.get("antigravity_version"))
    except Exception as exc:
        base.update(
            {
                "ok": False,
                "patched": False,
                "up_to_date": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return base
    base.update({k: v for k, v in info.items() if k not in {"raw", "header", "data_base", "targets", "files"}})
    base["_internal"] = info
    return base


def _public_status(info: Mapping[str, Any], *, root: Path) -> dict[str, Any]:
    out = {k: v for k, v in info.items() if not k.startswith("_")}
    out["root"] = str(root)
    out["antigravity_running"] = is_antigravity_running(root)
    state = _read_state()
    out["state_path"] = str(state_path())
    last = state.get("last_action")
    if last:
        out["last_action"] = last
    return out


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------


def check_status(
    root: str | os.PathLike[str] | None = None,
    *,
    require_patched: bool = False,
) -> tuple[dict[str, Any], int]:
    resolved = resolve_ag_root(root)
    info = _inspect(resolved)
    status = _public_status(info, root=resolved)
    if require_patched:
        status["ok"] = bool(status.get("ok") and status.get("patched") and status.get("up_to_date"))
        if not status["ok"] and "error" not in status:
            status["error"] = "Antigravity overlay patch is missing or outdated"
    else:
        status["ok"] = bool(status.get("ok", True))
        if not status.get("patched") and "error" not in status:
            status["error"] = None
            status.pop("error", None)
    return status, (0 if status.get("ok") else 1)


def apply_patch(
    root: str | os.PathLike[str] | None = None,
    *,
    force: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], int]:
    resolved = resolve_ag_root(root)
    try:
        with patch_lock(timeout=lock_timeout), app_patch_lock(resolved, timeout=lock_timeout):
            return _apply_patch_locked(resolved, force=force)
    except PatchError as exc:
        status, _ = check_status(resolved)
        status["ok"] = False
        status["action"] = "locked"
        status["error"] = str(exc)
        return status, 1


def _archive_is_pure_patch_of(current_raw: bytes, pristine_raw: bytes, targets: Iterable[str]) -> bool:
    """True when ``current_raw`` differs from ``pristine_raw`` only by this release's patch."""
    try:
        cur_header, cur_base = parse_asar(current_raw)
        pri_header, pri_base = parse_asar(pristine_raw)
    except Exception:
        return False
    cur_nodes = _walk_entries(cur_header)
    pri_nodes = _walk_entries(pri_header)
    if set(cur_nodes) != set(pri_nodes):
        return False
    target_set = set(targets)
    for path, node in cur_nodes.items():
        other = pri_nodes[path]
        cur_bytes = _archive_entry_bytes(current_raw, cur_header, cur_base, path)
        pri_bytes = _archive_entry_bytes(pristine_raw, pri_header, pri_base, path)
        if (cur_bytes is None) != (pri_bytes is None):
            return False
        if cur_bytes is None or pri_bytes is None:
            if (
                bool(node.get("unpacked")) != bool(other.get("unpacked"))
                or node.get("link") != other.get("link")
                or node.get("size") != other.get("size")
            ):
                return False
            continue
        if path in target_set:
            if not _is_pure_patch_of(cur_bytes, pri_bytes, _patch_kind_for_path(path)):
                return False
        elif cur_bytes != pri_bytes:
            return False
    return True


def _defer_to_owner(
    info: Mapping[str, Any], public: dict[str, Any], resolved: Path
) -> tuple[dict[str, Any], int]:
    """Another tool owns app.asar: never write it, only report and stay registered."""
    owner = str(info["managed_by"])
    in_place = bool(info.get("patched") and info.get("up_to_date"))
    action = "managed_by_owner" if in_place else "deferred_to_owner"
    _write_state(
        {
            "root": str(resolved),
            "mode": info.get("mode"),
            "target": public.get("target"),
            "patched": bool(info.get("patched")),
            "up_to_date": in_place,
            "managed_by": owner,
            "marker_version": OVERLAY_MARKER_VERSION,
            "antigravity_version": public.get("antigravity_version"),
            "asar_sha256": public.get("asar_sha256"),
            "failed_sha256": None,
            "fail_count": 0,
            "next_retry_at": None,
            "last_error": None,
            "last_action": action,
        }
    )
    public["ok"] = True
    public["action"] = action
    public["managed_by"] = owner
    if not in_place:
        public["message"] = (
            f"app.asar is managed by {owner}; the overlay is registered and will be "
            f"included the next time {owner} deploys (with Antigravity closed)"
        )
    return public, 0


def _apply_patch_locked(resolved: Path, *, force: bool = False) -> tuple[dict[str, Any], int]:
    info = _inspect(resolved)
    public = _public_status(info, root=resolved)
    if not info.get("ok"):
        public.setdefault("action", "error")
        return public, 1
    if info.get("mode") == "missing":
        public["action"] = "missing"
        public["ok"] = False
        public["error"] = "Antigravity installation root or app.asar not found"
        return public, 1
    if info.get("mode") == "asar":
        public["mod_registration"] = ensure_overlay_registration()
    if info.get("managed_by"):
        return _defer_to_owner(info, public, resolved)
    if info.get("patched") and info.get("up_to_date"):
        public["action"] = "already_patched"
        public["ok"] = True
        _write_state(
            {
                "root": str(resolved),
                "mode": info["mode"],
                "target": public.get("target"),
                "backup_path": public.get("backup_path"),
                "patched": True,
                "up_to_date": True,
                "marker_version": OVERLAY_MARKER_VERSION,
                "antigravity_version": public.get("antigravity_version"),
                "asar_sha256": public.get("asar_sha256"),
                "last_patched_asar_sha256": public.get("asar_sha256"),
                "failed_sha256": None,
                "fail_count": 0,
                "next_retry_at": None,
                "last_error": None,
                "last_action": "already_patched",
            }
        )
        return public, 0
    if is_antigravity_running(resolved) and not force:
        public["ok"] = False
        public["action"] = "blocked_running"
        public["error"] = (
            "Antigravity is currently running; close it before patching app.asar "
            "(or rerun with --force at your own risk)"
        )
        return public, 1

    internal = info["_internal"]
    try:
        if info["mode"] == "asar":
            asar = Path(internal["target"])
            raw: bytes = internal["raw"]
            header: dict[str, Any] = internal["header"]
            data_base: int = internal["data_base"]
            entries = _walk_entries(header)
            replacements: dict[str, bytes] = {}
            for path in internal["targets"]:
                node = entries[path]
                offset = data_base + int(node["offset"])
                old_data = raw[offset : offset + int(node.get("size", 0))]
                kind = _patch_kind_for_path(path)
                rendered = _render_patched_bytes(old_data, kind)
                if kind == "js":
                    _validate_js_source(path, rendered)
                replacements[path] = rendered
            new_raw, touched = _rebuild_asar(raw, header, data_base, replacements)
            _verify_rebuilt_asar(raw, header, data_base, new_raw, replacements)
            version = public.get("antigravity_version") or internal.get("asar_version")
            previous_patch = any(item.get("patched") for item in info.get("entries", {}).values())
            backup: Path
            if not previous_patch:
                pristine_sha = hashlib.sha256(raw).hexdigest()
                backup = _backup_path_for(
                    asar, version=version, pristine_sha256=pristine_sha
                )
                _write_backup(asar, raw, backup_path=backup)
            else:
                backup_value = info.get("backup_path")
                backup = Path(backup_value) if backup_value else None  # type: ignore[assignment]
                if backup is None or not backup.is_file():
                    raise PatchError(
                        f"archive is patched but backup for version {version or 'unknown'} "
                        "is missing; refusing to overwrite"
                    )
            _atomic_write_bytes(asar, new_raw)
            try:
                verified = asar.read_bytes() == new_raw
            except OSError:
                verified = False
            if not verified:
                try:
                    _atomic_write_bytes(asar, raw)
                except Exception:
                    pass
                raise PatchError(f"post-write verification failed for {asar}; original archive restored")
            backup_bytes = backup.read_bytes()
            backup_sha = hashlib.sha256(backup_bytes).hexdigest()
            new_sha = hashlib.sha256(new_raw).hexdigest()
            _write_state(
                {
                    "root": str(resolved),
                    "mode": "asar",
                    "target": str(asar),
                    "backup_path": str(backup),
                    "patched": True,
                    "up_to_date": True,
                    "marker_version": OVERLAY_MARKER_VERSION,
                    "antigravity_version": public.get("antigravity_version"),
                    "last_action": "patched",
                    "touched_entries": touched,
                    "previous_patch": bool(previous_patch),
                    "asar_sha256": new_sha,
                    "patched_sha256": new_sha,
                    "last_patched_asar_sha256": new_sha,
                    "unpatched_sha256": backup_sha,
                    "backup_sha256": backup_sha,
                    "failed_sha256": None,
                    "fail_count": 0,
                    "next_retry_at": None,
                    "last_error": None,
                    "applied_at": _utc_now(),
                }
            )
        else:
            files = internal["files"]
            version = public.get("antigravity_version")
            prepared: list[tuple[Path, bytes, str, bytes]] = []
            for path in files:
                data = path.read_bytes()
                kind = _patch_kind_for_path(str(path))
                patched_bytes = _render_patched_bytes(data, kind)
                if kind == "js":
                    _validate_js_source(str(path), patched_bytes)
                prepared.append((path, data, kind, patched_bytes))
            # Preflight: never modify any file if one of the already-patched
            # files is missing a matching pristine backup for this version.
            for path, data, kind, _patched in prepared:
                if _marker_present(data, kind):
                    found = _find_backup_for_target(path, version=version)
                    if found is None or not found.is_file():
                        raise PatchError(
                            f"{path.name} is patched but backup for version "
                            f"{version or 'unknown'} is missing; refusing to overwrite"
                        )
            first_backup: Path | None = None
            written: list[tuple[Path, bytes]] = []
            try:
                for path, data, kind, patched_bytes in prepared:
                    now_patched = _marker_present(data, kind)
                    if not now_patched:
                        backup = _backup_path_for(
                            path, version=version, pristine_sha256=hashlib.sha256(data).hexdigest()
                        )
                        _write_backup(path, data, backup_path=backup)
                    else:
                        found = _find_backup_for_target(path, version=version)
                        backup = found if found is not None else None
                    if first_backup is None and backup is not None:
                        first_backup = backup
                    _atomic_write_bytes(path, patched_bytes)
                    written.append((path, data))
            except Exception:
                for restored_path, original_data in reversed(written):
                    try:
                        _atomic_write_bytes(restored_path, original_data)
                    except Exception:
                        pass
                raise
            _write_state(
                {
                    "root": str(resolved),
                    "mode": "directory",
                    "target": str(files[0]),
                    "backup_path": str(first_backup) if first_backup is not None else None,
                    "patched": True,
                    "up_to_date": True,
                    "marker_version": OVERLAY_MARKER_VERSION,
                    "antigravity_version": version,
                    "last_action": "patched",
                    "failed_sha256": None,
                    "fail_count": 0,
                    "next_retry_at": None,
                    "last_error": None,
                    "applied_at": _utc_now(),
                }
            )
    except Exception as exc:
        public["ok"] = False
        public["action"] = "error"
        public["error"] = f"{type(exc).__name__}: {exc}"
        return public, 1

    refreshed = _inspect(resolved)
    result = _public_status(refreshed, root=resolved)
    result["action"] = "patched"
    result["ok"] = bool(result.get("patched") and result.get("up_to_date"))
    if not result["ok"]:
        result["error"] = "verification after patching failed"
        return result, 1
    return result, 0


def restore_patch(
    root: str | os.PathLike[str] | None = None,
    *,
    force: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], int]:
    resolved = resolve_ag_root(root)
    try:
        with patch_lock(timeout=lock_timeout), app_patch_lock(resolved, timeout=lock_timeout):
            return _restore_patch_locked(resolved, force=force)
    except PatchError as exc:
        status, _ = check_status(resolved)
        status["ok"] = False
        status["action"] = "locked"
        status["error"] = str(exc)
        return status, 1


def _restore_patch_locked(resolved: Path, *, force: bool = False) -> tuple[dict[str, Any], int]:
    info = _inspect(resolved)
    public = _public_status(info, root=resolved)
    if not info.get("ok"):
        public.setdefault("action", "error")
        return public, 1
    if info.get("mode") == "missing":
        public.update({"ok": False, "action": "missing", "error": "Antigravity installation root or app.asar not found"})
        return public, 1
    if info.get("managed_by"):
        # Never write an archive another tool owns: withdraw the registration
        # and let the owner drop the fragment on its next deployment.
        owner = str(info["managed_by"])
        public["mod_registration"] = unregister_overlay_mod()
        _write_state({"managed_by": owner, "last_action": "unregistered_from_owner", "last_error": None})
        public.update(
            {
                "ok": True,
                "action": "unregistered_from_owner",
                "managed_by": owner,
                "message": (
                    f"app.asar is managed by {owner}; the overlay registration was removed and "
                    f"{owner} drops the overlay the next time it deploys (with Antigravity closed)"
                ),
            }
        )
        return public, 0
    if is_antigravity_running(resolved) and not force:
        public["ok"] = False
        public["action"] = "blocked_running"
        public["error"] = (
            "Antigravity is currently running; close it before restoring app.asar "
            "(or rerun with --force at your own risk)"
        )
        return public, 1

    internal = info["_internal"]
    any_patched = any(
        item.get("patched") for item in info.get("entries", {}).values()
    )
    restore_mode: str | None = None
    try:
        if info["mode"] == "asar":
            asar = Path(internal["target"])
            raw: bytes = internal["raw"]
            header: dict[str, Any] = internal["header"]
            data_base: int = internal["data_base"]
            if not any_patched:
                public.update({"ok": True, "action": "nothing_to_restore"})
                return public, 0
            backup_value = info.get("backup_path")
            backup = Path(backup_value) if backup_value else None
            new_raw: bytes | None = None
            # The pristine backup is written back only when the archive is
            # exactly our patch of it.  If anything else changed since (another
            # tool, an update), only our own block is removed: restoring the
            # whole archive would silently undo the other change.
            if backup is not None and backup.is_file():
                backup_bytes = backup.read_bytes()
                if _archive_is_pure_patch_of(raw, backup_bytes, internal["targets"]):
                    new_raw = backup_bytes
                    restore_mode = "backup"
            if new_raw is None:
                entries = _walk_entries(header)
                replacements: dict[str, bytes] = {}
                for path in internal["targets"]:
                    node = entries[path]
                    offset = data_base + int(node["offset"])
                    data = raw[offset : offset + int(node.get("size", 0))]
                    kind = _patch_kind_for_path(path)
                    stripped = _remove_patch_bytes(data, kind)
                    if stripped == data:
                        continue
                    if kind == "js":
                        _validate_js_source(path, stripped)
                    replacements[path] = stripped
                new_raw, _touched = _rebuild_asar(raw, header, data_base, replacements)
                _verify_rebuilt_asar(raw, header, data_base, new_raw, replacements)
                restore_mode = "strip_only"
            _atomic_write_bytes(asar, new_raw)
            try:
                verified = asar.read_bytes() == new_raw
            except OSError:
                verified = False
            if not verified:
                try:
                    _atomic_write_bytes(asar, raw)
                except Exception:
                    pass
                raise PatchError(f"post-write verification failed for {asar}; previous archive restored")
            restored_sha = hashlib.sha256(new_raw).hexdigest()
            _write_state(
                {
                    "root": str(resolved),
                    "mode": "asar",
                    "target": str(asar),
                    "backup_path": str(backup) if backup is not None else None,
                    "patched": False,
                    "up_to_date": False,
                    "managed_by": None,
                    "marker_version": OVERLAY_MARKER_VERSION,
                    "antigravity_version": public.get("antigravity_version"),
                    "last_action": "restored",
                    "restore_mode": restore_mode,
                    "asar_sha256": restored_sha,
                    "unpatched_sha256": restored_sha,
                    "last_patched_asar_sha256": None,
                    "restored_at": _utc_now(),
                    "restored_sha256": restored_sha,
                    "failed_sha256": None,
                    "fail_count": 0,
                    "next_retry_at": None,
                    "last_error": None,
                }
            )
        else:
            files = internal["files"]
            version = public.get("antigravity_version")
            restored_any = False
            first_backup: Path | None = None
            modes: set[str] = set()
            for path in files:
                data = path.read_bytes()
                kind = _patch_kind_for_path(str(path))
                if not _marker_present(data, kind):
                    continue
                backup = _find_backup_for_target(path, version=version)
                content: bytes | None = None
                if backup is not None and backup.is_file():
                    pristine = backup.read_bytes()
                    if _is_pure_patch_of(data, pristine, kind):
                        content = pristine
                        modes.add("backup")
                        if first_backup is None:
                            first_backup = backup
                if content is None:
                    content = _remove_patch_bytes(data, kind)
                    if kind == "js":
                        _validate_js_source(str(path), content)
                    modes.add("strip_only")
                _atomic_write_bytes(path, content)
                restored_any = True
            if modes:
                restore_mode = modes.pop() if len(modes) == 1 else "mixed"
            _write_state(
                {
                    "root": str(resolved),
                    "mode": "directory",
                    "target": str(files[0]),
                    "backup_path": str(first_backup) if first_backup is not None else public.get("backup_path"),
                    "patched": False,
                    "up_to_date": False,
                    "marker_version": OVERLAY_MARKER_VERSION,
                    "antigravity_version": version,
                    "last_action": "restored" if restored_any else "nothing_to_restore",
                    "restored_at": _utc_now(),
                    "failed_sha256": None,
                    "fail_count": 0,
                    "next_retry_at": None,
                    "last_error": None,
                }
            )
    except Exception as exc:
        public["ok"] = False
        public["action"] = "error"
        public["error"] = f"{type(exc).__name__}: {exc}"
        return public, 1

    refreshed = _inspect(resolved)
    result = _public_status(refreshed, root=resolved)
    result["action"] = "restored"
    result["restore_mode"] = restore_mode
    result["ok"] = bool(refreshed.get("ok") and not refreshed.get("patched"))
    if not result["ok"] and "error" not in result:
        result["error"] = "verification after restore failed"
        return result, 1
    return result, 0


def auto_patch_if_closed(
    root: str | os.PathLike[str] | None = None,
    *,
    dry_run: bool = False,
    force: bool = False,
    max_retries: int = DEFAULT_MAX_RETRIES_PER_HASH,
    now: float | None = None,
) -> tuple[dict[str, Any], int]:
    """Patch only when Antigravity is closed, honoring backoff and never closing it."""
    resolved = resolve_ag_root(root)
    status, _status_code = check_status(resolved)
    summary = build_patch_status(status, watcher_owner="auto-if-closed")
    asar_sha = str(status.get("asar_sha256") or "")
    if status.get("mode") == "missing":
        payload = {**status, **summary, "action": "missing", "ok": False}
        return payload, 1
    if not status.get("ok", True):
        payload = {**status, **summary, "action": "error", "ok": False}
        return payload, 1
    if removed_by_user() and not force:
        return {**status, **summary, "action": "removed_by_user", "ok": True}, 0
    registration = ensure_overlay_registration() if status.get("mode") == "asar" else None
    if status.get("managed_by"):
        # Another tool owns app.asar; it composes our registered fragment.
        clear_patch_failures()
        in_place = bool(status.get("patched") and status.get("up_to_date"))
        payload = {
            **status,
            **summary,
            "state": "patched" if in_place else "pending_owner",
            "action": "managed_by_owner" if in_place else "deferred_to_owner",
            "ok": True,
            "mod_registration": registration,
        }
        return payload, 0
    if status.get("patched") and status.get("up_to_date"):
        clear_patch_failures()
        payload = {
            **status,
            **summary,
            "state": "patched",
            "action": "already_patched",
            "ok": True,
        }
        return payload, 0
    backoff = backoff_status(asar_sha, max_retries=max_retries, now=now)
    if not force and backoff.get("locked"):
        payload = {
            **status,
            **summary,
            "state": "failed_backoff",
            "action": "failed_backoff",
            "ok": True,
            "failed_sha256": asar_sha,
            "fail_count": backoff.get("fail_count"),
            "next_retry_at": None,
        }
        return payload, 0
    if status.get("antigravity_running") and not force:
        payload = {
            **status,
            **summary,
            "state": "pending_close",
            "action": "waiting_running",
            "ok": True,
        }
        return payload, 0
    if not force and float(backoff.get("remaining_s") or 0.0) > 0:
        payload = {
            **status,
            **summary,
            "state": "failed_backoff",
            "action": "backoff_wait",
            "ok": True,
            "failed_sha256": asar_sha,
            "fail_count": backoff.get("fail_count"),
            "next_retry_at": backoff.get("next_retry_at"),
        }
        return payload, 0
    if dry_run:
        payload = {
            **status,
            **summary,
            "action": "dry_run_would_patch",
            "would_patch": True,
            "dry_run": True,
            "ok": True,
        }
        return payload, 0
    result, code = apply_patch(resolved, force=force)
    if code == 0 and result.get("ok"):
        clear_patch_failures()
        refreshed_summary = build_patch_status(result, watcher_owner="auto-if-closed")
        refreshed_summary["state"] = "patched"
        payload = {**result, **refreshed_summary, "action": "patched", "ok": True}
        return payload, 0
    if result.get("action") == "blocked_running" or result.get("antigravity_running"):
        payload = {
            **result,
            **summary,
            "state": "pending_close",
            "action": "waiting_running",
            "ok": True,
            "antigravity_running": True,
            "last_error": None,
            "next_retry_at": None,
        }
        return payload, 0
    error = str(result.get("error") or result.get("action") or "patch failed")
    failure = record_patch_failure(
        asar_sha, max_retries=max_retries, last_error=error, now=now
    )
    payload = {
        **result,
        **summary,
        "ok": False,
        "state": "failed_backoff",
        "action": "error",
        "error": result.get("error") or error,
        "failed_sha256": asar_sha,
        "fail_count": failure.get("fail_count"),
        "next_retry_at": failure.get("next_retry_at"),
        "last_error": error,
    }
    return payload, 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_human(payload: Mapping[str, Any], action: str) -> None:
    root = payload.get("root")
    mode = payload.get("mode")
    patched = payload.get("patched")
    up_to_date = payload.get("up_to_date")
    result = payload.get("action") or action
    print(f"Antigravity root: {root}")
    print(f"Mode: {mode}  Version: {payload.get('antigravity_version') or 'unknown'}")
    if payload.get("state"):
        print(
            f"State: {payload.get('state')}  Watcher: {payload.get('watcher_owner') or 'n/a'}  "
            f"SHA: {payload.get('asar_sha256_short') or '-'}"
        )
    print(f"Overlay patch: {'patched' if patched else 'not patched'} (up_to_date={bool(up_to_date)})")
    if payload.get("target"):
        print(f"Target: {payload.get('target')}")
    if payload.get("backup_path"):
        print(f"Backup: {payload.get('backup_path')} (exists={bool(payload.get('backup_exists'))})")
    if payload.get("antigravity_running"):
        print("Antigravity process: running")
    entries = payload.get("entries") or {}
    for path, detail in entries.items():
        print(
            f"  - {path}: patched={bool(detail.get('patched'))} "
            f"up_to_date={bool(detail.get('up_to_date'))} size={detail.get('size')}"
        )
    print(f"Action: {result}")
    if payload.get("error"):
        print(f"Error: {payload.get('error')}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="patch_ag_workbench",
        description=(
            "Idempotently patch Antigravity's app.asar preload (or unpacked "
            "workbench HTML) to load the embedded Advisor overlay loader."
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="Apply or refresh the overlay patch")
    group.add_argument("--status", action="store_true", help="Report patch status (default)")
    group.add_argument("--restore", action="store_true", help="Restore the pre-patch backup")
    group.add_argument(
        "--auto-if-closed",
        action="store_true",
        help="Apply the patch only when Antigravity is closed (never closes it)",
    )
    parser.add_argument("--root", default=None, help="Antigravity installation root (default: auto-detect)")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--quiet", action="store_true", help="Suppress human-readable output (for scheduled tasks)")
    parser.add_argument("--dry-run", action="store_true", help="Report what --auto-if-closed would do without writing")
    parser.add_argument(
        "--require-patched",
        action="store_true",
        help="With --status: exit non-zero unless the patch is present and up to date",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Modify files even if Antigravity appears to be running (use with caution)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.apply:
        action = "apply"
        payload, code = apply_patch(args.root, force=args.force)
        if code == 0:
            _write_state({"removed_by_user": False})
    elif args.restore:
        action = "restore"
        payload, code = restore_patch(args.root, force=args.force)
        if code == 0:
            _write_state({"removed_by_user": True})
    elif args.auto_if_closed:
        action = "auto_if_closed"
        payload, code = auto_patch_if_closed(
            args.root, dry_run=bool(args.dry_run), force=bool(args.force)
        )
    else:
        action = "status"
        payload, code = check_status(args.root, require_patched=args.require_patched)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not args.quiet:
        _print_human(payload, action)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
