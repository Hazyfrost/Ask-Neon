"""Read-only adapter for locating and inspecting an Antigravity host install.

Pure stdlib.  Nothing here mutates the installation; it only resolves paths and
decodes the small binary formats (ASAR headers and Electron fuses) that the
overlay diagnostics need to understand.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from pathlib import Path
from typing import Any
from typing import Sequence

# Electron's fuse wire format is introduced by this fixed 32-byte magic value.
ELECTRON_FUSE_SENTINEL = b"dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX"

# Fuse indexes in Electron's fuse enum (payload bytes after version + count).
FUSE_EMBEDDED_ASAR_INTEGRITY = 4
FUSE_ONLY_LOAD_FROM_ASAR = 5

_FUSE_TRUE = 49  # ord("1")
_FUSE_FALSE = 48  # ord("0")


def _dedupe(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def candidate_install_roots() -> list[Path]:
    """Return candidate Antigravity installation roots in priority order."""
    candidates: list[Path] = []

    explicit_env = os.environ.get("AG_ANTIGRAVITY_ROOT", "").strip()
    if explicit_env:
        candidates.append(Path(explicit_env).expanduser())

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Antigravity")
        candidates.append(Path(local_app_data) / "Antigravity")
    else:
        candidates.append(Path.home() / "AppData" / "Local" / "Programs" / "Antigravity")
        candidates.append(Path.home() / "AppData" / "Local" / "Antigravity")

    candidates.append(Path("C:/Program Files/Antigravity"))
    return _dedupe(candidates)


def _looks_like_install_root(path: Path) -> bool:
    if not path.is_dir():
        return False
    markers = (
        path / "resources" / "app.asar",
        path / "resources" / "app",
        path / "app.asar",
        path / "Antigravity.exe",
        path / "antigravity.exe",
        path / "version",
    )
    return any(marker.exists() for marker in markers)


def resolve_install_root(explicit: str | Path | None = None) -> Path | None:
    """Resolve the installation root, or ``None`` when no candidate exists."""
    if explicit is not None and str(explicit).strip():
        path = Path(explicit).expanduser()
        if path.is_file() and path.name.lower() == "app.asar":
            path = path.parent.parent if path.parent.name.lower() == "resources" else path.parent
        if path.is_dir():
            return path
        return None

    for candidate in candidate_install_roots():
        if _looks_like_install_root(candidate):
            return candidate
    return None


def locate_install_targets(root: Path) -> dict[str, Any]:
    """Describe the overlay targets under ``root``.

    Returns ``mode`` (``"asar"``, ``"directory"`` or ``"missing"``) together
    with the resolved ``asar_path`` and ``app_dir`` (either may be ``None``).
    """
    root = Path(root)
    app_dir: Path | None = None
    for candidate in (root / "resources" / "app", root / "app"):
        if candidate.is_dir():
            app_dir = candidate
            break

    for asar in (root / "resources" / "app.asar", root / "app.asar"):
        if asar.is_file():
            return {"mode": "asar", "asar_path": asar, "app_dir": app_dir}

    if app_dir is not None:
        return {"mode": "directory", "asar_path": None, "app_dir": app_dir}
    return {"mode": "missing", "asar_path": None, "app_dir": None}


def parse_asar_header(raw: bytes) -> tuple[dict[str, Any], int]:
    """Parse an ASAR header into ``(header_dict, data_base)``.

    The 16-byte prefix is four little-endian uint32 values: the pickle marker
    (4), the header size, the header size minus four, and the JSON length.  The
    JSON body starts at byte 16 and ``data_base = 8 + header_size``.
    """
    if len(raw) < 16:
        return {}, 0
    try:
        _marker, header_size, _trimmed, str_len = struct.unpack_from("<IIII", raw, 0)
    except struct.error:
        return {}, 0

    data_base = 8 + header_size
    json_end = min(16 + str_len, len(raw))
    try:
        header = json.loads(raw[16:json_end].decode("utf-8", "replace"))
    except Exception:
        header = {}
    if not isinstance(header, dict):
        header = {}
    return header, data_base


def walk_asar_entries(header: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Flatten the nested ASAR ``files`` map into ``archive_path -> node``."""
    entries: dict[str, dict[str, Any]] = {}

    def _walk(node: Any, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        files = node.get("files")
        if not isinstance(files, dict):
            return
        for name, child in files.items():
            path = f"{prefix}{name}"
            if isinstance(child, dict) and isinstance(child.get("files"), dict):
                _walk(child, path + "/")
            elif isinstance(child, dict):
                entries[path] = child

    _walk(header, "")
    return entries


def read_asar_entry(raw: bytes, entry_path: str) -> bytes | None:
    """Read a packed file out of an ASAR byte string, or ``None``."""
    try:
        header, data_base = parse_asar_header(raw)
        node = walk_asar_entries(header).get(entry_path)
        if not node or node.get("unpacked") or node.get("link") is not None:
            return None
        if "offset" not in node:
            return None
        start = data_base + int(node["offset"])
        size = int(node.get("size", 0))
        if start < 0 or size < 0 or start + size > len(raw):
            return None
        return raw[start : start + size]
    except Exception:
        return None


def _version_from_package(data: bytes | None) -> str | None:
    if data is None:
        return None
    try:
        package = json.loads(data.decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(package, dict):
        return None
    version = package.get("version")
    return str(version) if version else None


def read_antigravity_version(root: Path, asar_path: Path | None = None) -> str | None:
    """Read the Antigravity version from package metadata, if available."""
    root = Path(root)
    if asar_path is None:
        for candidate in (root / "resources" / "app.asar", root / "app.asar"):
            if candidate.is_file():
                asar_path = candidate
                break

    if asar_path is not None:
        try:
            version = _version_from_package(
                read_asar_entry(Path(asar_path).read_bytes(), "package.json")
            )
            if version:
                return version
        except Exception:
            pass

    for package_path in (
        root / "resources" / "app" / "package.json",
        root / "resources" / "app.asar.unpacked" / "package.json",
    ):
        try:
            if package_path.is_file():
                version = _version_from_package(package_path.read_bytes())
                if version:
                    return version
        except Exception:
            pass
    return None


def read_runtime_version(root: Path) -> str | None:
    """Return the first non-empty line of ``<root>/version``, if present."""
    path = Path(root) / "version"
    try:
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    return line.strip()
    except Exception:
        pass
    return None


def inspect_electron_fuses(root: Path) -> dict[str, Any]:
    """Inspect Electron fuses embedded in the Antigravity executable.

    A fuse payload is ``[version, count, fuse_0, ..., fuse_n]`` immediately
    after ``ELECTRON_FUSE_SENTINEL``; a fuse byte of ``'1'`` means enabled.
    """
    root = Path(root)
    info: dict[str, Any] = {
        "found": False,
        "exe_path": None,
        "version": None,
        "count": None,
        "fuses": None,
        "fuses_enabled": None,
        "embedded_asar_integrity_enabled": None,
        "only_load_from_asar_enabled": None,
        "asar_integrity_enabled": None,
        "only_load_from_asar": None,
        "error": None,
    }

    executable: Path | None = None
    for name in ("Antigravity.exe", "antigravity.exe", "antigravity"):
        candidate = root / name
        if candidate.is_file():
            executable = candidate
            break
    info["exe_path"] = str(executable) if executable is not None else None
    if executable is None:
        return info

    try:
        data = executable.read_bytes()
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info

    index = data.find(ELECTRON_FUSE_SENTINEL)
    if index < 0:
        return info
    info["found"] = True

    pos = index + len(ELECTRON_FUSE_SENTINEL)
    if pos + 2 > len(data):
        info["error"] = "truncated fuse header"
        return info

    version = data[pos]
    count = data[pos + 1]
    info["version"] = version
    info["count"] = count
    if count > 64 or pos + 2 + count > len(data):
        info["error"] = "invalid fuse count"
        return info

    raw_fuses = list(data[pos + 2 : pos + 2 + count])
    info["fuses"] = raw_fuses
    enabled: list[bool | None] = []
    for byte in raw_fuses:
        if byte == _FUSE_TRUE:
            enabled.append(True)
        elif byte == _FUSE_FALSE:
            enabled.append(False)
        else:
            enabled.append(None)
    info["fuses_enabled"] = enabled

    def _flag(index: int) -> bool | None:
        return enabled[index] if index < len(enabled) else None

    info["embedded_asar_integrity_enabled"] = _flag(FUSE_EMBEDDED_ASAR_INTEGRITY)
    info["only_load_from_asar_enabled"] = _flag(FUSE_ONLY_LOAD_FROM_ASAR)
    info["asar_integrity_enabled"] = info["embedded_asar_integrity_enabled"]
    info["only_load_from_asar"] = info["only_load_from_asar_enabled"]
    return info


def is_antigravity_app_process(name: str, cmd: Sequence[str] | None = None) -> bool:
    """True only for real Antigravity app executables, never script/shell hosts."""
    lname = (name or "").strip().lower()
    script_hosts = {
        "python", "python.exe", "pythonw", "pythonw.exe", "python3",
        "node", "node.exe", "cmd", "cmd.exe", "powershell", "powershell.exe",
        "pwsh", "pwsh.exe", "bash", "bash.exe", "sh", "git", "git.exe",
        "code", "code.exe",
    }
    if lname in script_hosts or lname.startswith("python3."):
        return False

    def _is_ag_exe(candidate: str) -> bool:
        value = (candidate or "").strip().lower()
        return value == "antigravity" or (
            value.startswith("antigravity")
            and (value.endswith(".exe") or "." not in value)
        )

    if _is_ag_exe(lname):
        return True
    if cmd:
        return _is_ag_exe(Path(str(cmd[0])).name)
    return False


def config_paths(home: Path | None = None) -> list[Path]:
    """Return the config file paths probed by the overlay diagnostics."""
    h = Path(home) if home else Path.home()
    roaming = Path(os.environ.get("APPDATA", h / "AppData/Roaming"))
    return [
        h / ".gemini" / "config" / "mcp_config.json",
        h / ".gemini" / "config" / "hooks.json",
        h / ".gemini" / "config" / "config.json",
        h / ".gemini" / "antigravity" / "mcp_config.json",
        h / ".gemini" / "settings.json",
        roaming / "Antigravity" / "User" / "settings.json",
    ]


def detect_asar_features(asar_path: Path) -> dict[str, Any]:
    """Return a compact feature map for the overlay-relevant ASAR entries."""
    raw = Path(asar_path).read_bytes()
    header, _data_base = parse_asar_header(raw)
    entries = walk_asar_entries(header)
    preload_bytes = read_asar_entry(raw, "dist/preload.js")
    preload_text = (
        preload_bytes.decode("utf-8", "replace") if preload_bytes is not None else ""
    )
    return {
        "preload_size": len(preload_bytes) if preload_bytes is not None else 0,
        "auxiliary_preloads": sorted(
            p
            for p in entries
            if p != "dist/preload.js"
            and p.lower().startswith("dist/")
            and p.lower().endswith("preload.js")
        ),
        "has_wcv_three_layer": (
            "WCV_THREE_LAYER_STACK_ARG" in preload_text
            or "installWcvThreeLayerHoleReporter" in preload_text
        ),
        "has_mcp_app_views": "dist/mcpAppViews.js" in entries,
        "has_custom_scheme": "dist/customScheme.js" in entries,
        "has_model_patch": any(p.startswith("dist/modelPatch/") for p in entries),
    }
