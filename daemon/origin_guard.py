"""Decide which local web origins may talk to the daemon as an Advisor UI.

A browser sets ``Origin`` itself, so a web page cannot forge it. Two origins
are ambiguous, though, and need more than a string comparison:

- Antigravity serves its workbench from ``http://127.0.0.1:<random port>``,
  which looks exactly like any dev server on this machine. The port is accepted
  only when the process listening on it belongs to the Antigravity install.
- Any installed browser extension has a ``chrome-extension://`` origin. Only the
  companion bridge (fixed ID, derived from the public ``key`` in
  ``browser_bridge/manifest.json``) and explicitly configured IDs are accepted.

This stops web pages and foreign extensions. It is not a boundary against
native programs running as the same user: those can read ``runtime.json``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SURFACE_CONSOLE = "console"
SURFACE_OVERLAY = "overlay"
SURFACE_BRIDGE = "bridge"
UI_SURFACES = frozenset({SURFACE_CONSOLE, SURFACE_OVERLAY})

VSCODE_ORIGIN = "vscode-file://vscode-app"
BRIDGE_MANIFEST = Path(__file__).resolve().parents[1] / "browser_bridge" / "manifest.json"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ANTIGRAVITY_EXE_NAMES = frozenset({"antigravity", "antigravity.exe"})
_CACHE_TTL_S = 30.0
_NEGATIVE_CACHE_TTL_S = 3.0


def extension_id_from_key(key_b64: str) -> str:
    """Chrome's extension ID: first 128 bits of sha256(public key), as a-p."""

    digest = hashlib.sha256(base64.b64decode(key_b64)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def bundled_extension_id(manifest_path: Path = BRIDGE_MANIFEST) -> str | None:
    try:
        key = json.loads(manifest_path.read_text(encoding="utf-8")).get("key")
        return extension_id_from_key(key) if isinstance(key, str) and key else None
    except (OSError, ValueError) as exc:
        logger.warning("cannot read the bridge extension key: %s", exc)
        return None


def default_antigravity_roots() -> list[Path]:
    roots: list[Path] = []
    explicit = os.environ.get("AG_ADVISOR_AG_ROOT", "").strip()
    if explicit:
        roots.append(Path(explicit).expanduser())
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Programs" / "Antigravity")
    program_files = os.environ.get("PROGRAMFILES", "").strip()
    if program_files:
        roots.append(Path(program_files) / "Antigravity")
    return roots


def _is_within(path: str, root: str | os.PathLike[str]) -> bool:
    try:
        p = os.path.normcase(os.path.realpath(path))
        r = os.path.normcase(os.path.realpath(str(root)))
        return os.path.commonpath([p, r]) == r
    except (ValueError, OSError):
        return False


def find_listener(port: int) -> tuple[str, list[str]] | None:
    """Return (listener exe, ancestor exes) for a loopback TCP port."""

    import psutil  # declared in requirements.txt; ImportError is reported by the caller

    pid = None
    for conn in psutil.net_connections(kind="tcp"):
        if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port:
            pid = conn.pid
            if pid:
                break
    if not pid:
        return None
    proc = psutil.Process(pid)
    exe = proc.exe()
    ancestors: list[str] = []
    for parent in proc.parents():
        try:
            ancestors.append(parent.exe())
        except psutil.Error:
            continue
    return exe, ancestors


class OriginGuard:
    def __init__(
        self,
        *,
        local_port: int,
        trusted_extension_ids: Iterable[str] = (),
        trusted_overlay_exe_dirs: Iterable[str] = (),
        listener_lookup: Callable[[int], tuple[str, list[str]] | None] = find_listener,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._console_origin = f"http://127.0.0.1:{int(local_port)}"
        ids = {str(item).strip().lower() for item in trusted_extension_ids if str(item).strip()}
        bundled = bundled_extension_id()
        if bundled:
            ids.add(bundled)
        self._extension_ids = frozenset(ids)
        self._extra_dirs = [str(item) for item in trusted_overlay_exe_dirs if str(item).strip()]
        self._lookup = listener_lookup
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, bool]] = {}

    def classify(self, origin: str | None) -> str | None:
        """Return the UI surface behind ``origin`` or None when it is not ours."""

        value = str(origin or "").strip().rstrip("/")
        if not value:
            return None
        if value == self._console_origin:
            return SURFACE_CONSOLE
        if value == VSCODE_ORIGIN:
            return SURFACE_OVERLAY
        try:
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme == "chrome-extension":
            return SURFACE_BRIDGE if (parts.hostname or "").lower() in self._extension_ids else None
        if parts.scheme in ("http", "https") and parts.hostname in _LOOPBACK_HOSTS and port:
            return SURFACE_OVERLAY if self._is_antigravity_port(port) else None
        return None

    def is_ui(self, origin: str | None) -> bool:
        return self.classify(origin) in UI_SURFACES

    def _is_antigravity_port(self, port: int) -> bool:
        now = self._clock()
        with self._lock:
            cached = self._cache.get(port)
            if cached and cached[0] > now:
                return cached[1]
        trusted = False
        detail = "no listener found"
        try:
            found = self._lookup(port)
            if found is not None:
                exe, ancestors = found
                trusted = self._is_antigravity_exe(exe, ancestors)
                detail = f"listener is {exe}"
        except ImportError:
            detail = "psutil is not installed; run: pip install -r requirements.txt"
        except Exception as exc:
            detail = f"listener lookup failed: {type(exc).__name__}: {exc}"
        if not trusted and cached is None:
            logger.warning("rejected overlay origin on port %d (%s)", port, detail)
        with self._lock:
            if len(self._cache) > 256:
                self._cache.clear()
            ttl = _CACHE_TTL_S if trusted else _NEGATIVE_CACHE_TTL_S
            self._cache[port] = (now + ttl, trusted)
        return trusted

    def _is_antigravity_exe(self, exe: str, ancestors: list[str]) -> bool:
        # Being a child of Antigravity is not enough: a dev server started from
        # its terminal is one too. The executable has to ship with the install.
        roots: list[Any] = [*default_antigravity_roots(), *self._extra_dirs]
        for candidate in (exe, *ancestors):
            if Path(candidate.replace("\\", "/")).name.lower() in _ANTIGRAVITY_EXE_NAMES:
                roots.append(os.path.dirname(candidate))
        return any(_is_within(exe, root) for root in roots)


def origin_guard_for(daemon: Any) -> OriginGuard:
    guard = getattr(daemon, "origin_guard", None)
    if guard is None:
        cfg = daemon.config
        guard = OriginGuard(
            local_port=int(cfg.local_port),
            trusted_extension_ids=getattr(cfg, "trusted_extension_ids", ()) or (),
            trusted_overlay_exe_dirs=getattr(cfg, "trusted_overlay_exe_dirs", ()) or (),
        )
        daemon.origin_guard = guard
    return guard
