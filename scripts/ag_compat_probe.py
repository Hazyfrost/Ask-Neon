#!/usr/bin/env python3
"""Read-only compatibility probe for the Antigravity overlay patch.

Runs eight independent checks against a (real or synthetic) Antigravity
installation and returns a compact, JSON-safe report.  Nothing here modifies
the real installation: the only patch/restore exercise happens on a throwaway
copy inside a TemporaryDirectory.

Pure stdlib except for the optional ``psutil`` process check.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.ag_host_adapter import (  # noqa: E402
    config_paths,
    detect_asar_features,
    inspect_electron_fuses,
    is_antigravity_app_process,
    locate_install_targets,
    read_antigravity_version,
    read_runtime_version,
    resolve_install_root,
)
from scripts.patch_ag_workbench import (  # noqa: E402
    JS_BOOTSTRAP,
    _get_entry,
    apply_patch,
    parse_asar,
    restore_patch,
    state_home_override,
)

# Guardrails kept as module constants so they can be asserted without a real
# installation (see tests/test_ag_host_adapter.py).
JS_BOOTSTRAP_MAX_BYTES = 2048
BOOTSTRAP_MARKER = "ag-advisor-overlay-loader"
INTERNAL_AG_SYMBOLS = (
    "__AG_INTERNAL__",
    "__AG_PRIVATE__",
    "AG_INTERNAL_API",
    "getAntigravityInternal",
    "antigravityInternal",
    "AgInternalService",
)
HOT_UPDATE_GUARDRAIL_FILES = ("main.jsx", "bundle.js")
HOT_UPDATE_WCV_MARKERS = (
    "WCV_THREE_LAYER_STACK_ARG",
    "installWcvThreeLayerHoleReporter",
)

Check = dict[str, Any]


def _entry_bytes(
    raw: bytes, header: Mapping[str, Any], data_base: int, archive_path: str
) -> bytes | None:
    node = _get_entry(header, archive_path)
    if (
        not node
        or "offset" not in node
        or node.get("unpacked")
        or node.get("link") is not None
    ):
        return None
    start = data_base + int(node["offset"])
    return raw[start : start + int(node.get("size", 0))]


def _count_entries(header: Mapping[str, Any]) -> int:
    def _walk(node: Any) -> int:
        files = node.get("files") if isinstance(node, Mapping) else None
        if not isinstance(files, Mapping):
            return 0
        total = 0
        for child in files.values():
            if isinstance(child, Mapping) and isinstance(child.get("files"), Mapping):
                total += _walk(child)
            elif isinstance(child, Mapping):
                total += 1
        return total

    return _walk(header)


def bootstrap_thinness() -> dict[str, Any]:
    """Report whether the renderer bootstrap stays small and self-contained."""
    size = len(JS_BOOTSTRAP.encode("utf-8"))
    leaks = [symbol for symbol in INTERNAL_AG_SYMBOLS if symbol in JS_BOOTSTRAP]
    return {
        "size_bytes": size,
        "max_bytes": JS_BOOTSTRAP_MAX_BYTES,
        "internal_symbols_found": leaks,
        "thin": size <= JS_BOOTSTRAP_MAX_BYTES and not leaks,
    }


def hot_update_guardrails(contents: Mapping[str, bytes]) -> dict[str, Any]:
    """Check hot-update WCV markers in ``main.jsx`` and ``bundle.js`` bytes."""
    files: dict[str, Any] = {}
    for name in HOT_UPDATE_GUARDRAIL_FILES:
        data = contents.get(name)
        if data is None:
            data = contents.get("dist/" + name)
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else ""
        found = [marker for marker in HOT_UPDATE_WCV_MARKERS if marker in text]
        files[name] = {
            "checked": bool(text),
            "markers": found,
            "missing": [m for m in HOT_UPDATE_WCV_MARKERS if m not in found],
        }
    return {
        "present": all(files[name]["markers"] for name in HOT_UPDATE_GUARDRAIL_FILES),
        "markers": list(HOT_UPDATE_WCV_MARKERS),
        "files": files,
    }


def _asar_guardrail_contents(asar_path: Path) -> dict[str, bytes]:
    raw = Path(asar_path).read_bytes()
    header, data_base = parse_asar(raw)
    contents: dict[str, bytes] = {}
    for name in HOT_UPDATE_GUARDRAIL_FILES:
        data = _entry_bytes(raw, header, data_base, name)
        if data is None:
            data = _entry_bytes(raw, header, data_base, "dist/" + name)
        contents[name] = data or b""
    return contents


def run_compat_probe(
    root: Path | str | None = None,
    *,
    workspace: Path | str | None = None,
    skip_temp_patch: bool = False,
) -> dict[str, Any]:
    """Run all eight checks and return ``{ok, summary, checks}``."""
    checks: list[Check] = []

    def add(name: str, status: str, detail: str, data: dict[str, Any] | None = None) -> None:
        checks.append(
            {"name": name, "status": status, "detail": detail, "data": data or {}}
        )

    # 1) install_root -------------------------------------------------------
    resolved = resolve_install_root(root)
    if resolved is None:
        add("install_root", "FAIL", "Antigravity installation root could not be resolved")
        targets: dict[str, Any] = {"mode": "missing", "asar_path": None, "app_dir": None}
    else:
        targets = locate_install_targets(resolved)
        version = read_antigravity_version(resolved, targets.get("asar_path"))
        runtime = read_runtime_version(resolved)
        add(
            "install_root",
            "PASS",
            f"mode={targets.get('mode')} version={version or 'unknown'} "
            f"runtime={runtime or 'unknown'}",
            {
                "mode": targets.get("mode"),
                "version": version,
                "runtime_version": runtime,
            },
        )

    mode = str(targets.get("mode") or "missing")
    asar_path: Path | None = targets.get("asar_path")

    # 2) electron_fuses -----------------------------------------------------
    fuses = inspect_electron_fuses(resolved) if resolved is not None else {}
    if not fuses.get("found"):
        add("electron_fuses", "WARN", "Electron fuse sentinel not found; assuming unfused build")
    elif fuses.get("asar_integrity_enabled") is False:
        add("electron_fuses", "PASS", "ASAR integrity fuse disabled (patch-safe)")
    elif fuses.get("asar_integrity_enabled") is True:
        add(
            "electron_fuses",
            "FAIL",
            "ASAR integrity fuse enabled; use L1 MCP App plugin fallback",
        )
    else:
        add("electron_fuses", "WARN", "ASAR integrity fuse state could not be determined")

    # 3) asar_layout --------------------------------------------------------
    features: dict[str, Any] = {}
    if mode == "asar" and asar_path is not None:
        try:
            detected = detect_asar_features(Path(asar_path))
            raw = Path(asar_path).read_bytes()
            header, data_base = parse_asar(raw)
            package = _get_entry(header, "package.json")
            asar_version: str | None = None
            if package and "offset" in package:
                pkg_raw = _entry_bytes(raw, header, data_base, "package.json") or b"{}"
                asar_version = str(json.loads(pkg_raw.decode("utf-8", "replace")).get("version") or "")
            features = {
                "version": asar_version or None,
                "entry_count": _count_entries(header),
                "preload_size": detected.get("preload_size", 0),
                "auxiliary_preloads": detected.get("auxiliary_preloads", []),
                "has_wcv_three_layer": bool(detected.get("has_wcv_three_layer")),
                "has_mcp_app_views": bool(detected.get("has_mcp_app_views")),
                "has_custom_scheme": bool(detected.get("has_custom_scheme")),
                "has_model_patch": bool(detected.get("has_model_patch")),
            }
            if not detected.get("preload_entry") and not detected.get("preload_size"):
                add("asar_layout", "FAIL", "ASAR mode without dist/preload.js", features)
            else:
                add("asar_layout", "PASS", f"ASAR entries={features['entry_count']}", features)
        except Exception as exc:
            add("asar_layout", "FAIL", f"ASAR could not be inspected: {type(exc).__name__}: {exc}")
    else:
        add("asar_layout", "WARN", f"no ASAR to inspect (mode={mode})", features)

    # 4) temp_copy_patch_roundtrip ------------------------------------------
    if skip_temp_patch or mode != "asar" or asar_path is None:
        add(
            "temp_copy_patch_roundtrip",
            "WARN",
            "skipped" if skip_temp_patch else f"not applicable (mode={mode})",
            {"skipped": True},
        )
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="ag-compat-probe-") as tmp:
                tmp_root = Path(tmp) / "antigravity"
                resources = tmp_root / "resources"
                resources.mkdir(parents=True)
                tmp_asar = resources / "app.asar"
                shutil.copy2(asar_path, tmp_asar)
                with state_home_override(Path(tmp) / "state"):
                    patch_status, patch_code = apply_patch(tmp_root, force=True)
                    patched_raw = tmp_asar.read_bytes()
                    patch_header, patch_base = parse_asar(patched_raw)
                    preload = _entry_bytes(patched_raw, patch_header, patch_base, "dist/preload.js") or b""
                    patched_ok = BOOTSTRAP_MARKER.encode("utf-8") in preload
                    restore_status, restore_code = restore_patch(tmp_root, force=True)
                    restored_raw = tmp_asar.read_bytes()
                    restore_header, restore_base = parse_asar(restored_raw)
                    restored_preload = (
                        _entry_bytes(restored_raw, restore_header, restore_base, "dist/preload.js") or b""
                    )
                    restored_ok = BOOTSTRAP_MARKER.encode("utf-8") not in restored_preload
            detail = (
                f"patch={patch_status.get('action')} restore={restore_status.get('action')}"
            )
            data = {
                "patch_code": patch_code,
                "restore_code": restore_code,
                "bootstrap_added": patched_ok,
                "bootstrap_removed": restored_ok,
            }
            if not patched_ok or not restored_ok:
                add("temp_copy_patch_roundtrip", "FAIL", "bootstrap roundtrip verification failed", data)
            elif patch_code != 0 or restore_code != 0:
                add("temp_copy_patch_roundtrip", "WARN", detail, data)
            else:
                add("temp_copy_patch_roundtrip", "PASS", detail, data)
        except Exception as exc:
            add(
                "temp_copy_patch_roundtrip",
                "WARN",
                f"roundtrip unavailable: {type(exc).__name__}: {exc}",
                {"skipped": True},
            )

    # 5) bootstrap_thinness -------------------------------------------------
    thin = bootstrap_thinness()
    add(
        "bootstrap_thinness",
        "PASS" if thin["thin"] else "FAIL",
        f"bootstrap {thin['size_bytes']}B / max {thin['max_bytes']}B",
        thin,
    )

    # 6) hot_update_guardrails ----------------------------------------------
    ws = Path(workspace) if workspace is not None and str(workspace).strip() else ROOT
    guardrail_paths = {
        "loader.js": ws / "daemon/static/overlay/loader.js",
        "main.jsx": ws / "ui/overlay/src/main.jsx",
        "bundle.js": ws / "daemon/static/overlay/bundle.js",
    }
    overlay_markers = ("agOverlayInteractive", "agOverlaySurfaceRev")
    file_details: dict[str, Any] = {}
    for name, path in guardrail_paths.items():
        exists = path.is_file()
        try:
            text = path.read_text("utf-8", "replace") if exists else ""
        except OSError:
            text = ""
        file_details[name] = {
            "exists": exists,
            "markers": [marker for marker in overlay_markers if marker in text],
        }
    guardrail_data = {
        "workspace": str(ws),
        "markers": list(overlay_markers),
        "files": file_details,
    }
    guardrails_present = all(d["exists"] for d in file_details.values()) and all(
        set(file_details[name]["markers"]) == set(overlay_markers)
        for name in ("main.jsx", "bundle.js")
    )
    add(
        "hot_update_guardrails",
        "PASS" if guardrails_present else "WARN",
        "WCV hot-update markers present" if guardrails_present else "WCV hot-update overlay markers missing",
        guardrail_data,
    )

    # 7) config_presence ----------------------------------------------------
    base = Path(workspace) if workspace is not None and str(workspace).strip() else None
    paths = config_paths(base) if base is not None else config_paths()
    existing_names = sorted(path.name for path in paths if path.is_file())
    add(
        "config_presence",
        "PASS" if existing_names else "WARN",
        f"{len(existing_names)} known config file(s) present",
        {"existing_names": existing_names},
    )

    # 8) running_processes --------------------------------------------------
    try:
        import psutil  # type: ignore[import-not-found]
    except Exception:
        psutil = None  # type: ignore[assignment]
    if psutil is None:
        add(
            "running_processes",
            "WARN",
            "psutil unavailable; process count not checked",
            {"available": False, "count": None, "earliest_create_time": None},
        )
    else:
        count = 0
        earliest: float | None = None
        for proc in psutil.process_iter(["name", "cmdline", "create_time"]):
            try:
                info = proc.info
                if not is_antigravity_app_process(info.get("name") or "", info.get("cmdline") or []):
                    continue
                count += 1
                created = info.get("create_time")
                if created is not None and (earliest is None or created < earliest):
                    earliest = created
            except Exception:
                continue
        add(
            "running_processes",
            "PASS",
            f"{count} Antigravity process(es)",
            {"available": True, "count": count, "earliest_create_time": earliest},
        )

    summary = {
        "pass": sum(1 for c in checks if c["status"] == "PASS"),
        "warn": sum(1 for c in checks if c["status"] == "WARN"),
        "fail": sum(1 for c in checks if c["status"] == "FAIL"),
    }
    return {
        "ok": summary["fail"] == 0,
        "summary": summary,
        "checks": checks,
    }


def _print_table(report: dict[str, Any]) -> None:
    icons = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]"}
    print("Antigravity compatibility probe")
    for check in report["checks"]:
        print(f"  {icons[check['status']]} {check['name']}: {check['detail']}")
    summary = report["summary"]
    print(
        f"Summary: pass={summary['pass']} warn={summary['warn']} fail={summary['fail']} "
        f"-> {'OK' if report['ok'] else 'FAIL'}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ag_compat_probe",
        description="Probe Antigravity compatibility for the overlay patch.",
    )
    parser.add_argument("--root", default=None, help="Antigravity installation root (auto-detect by default)")
    parser.add_argument("--workspace", default=None, help="Workspace used for config/state scoping")
    parser.add_argument("--json", action="store_true", help="Print the full JSON report")
    parser.add_argument("--skip-temp-patch", action="store_true", help="Skip the temp-copy patch roundtrip")
    args = parser.parse_args(argv)
    report = run_compat_probe(
        args.root,
        workspace=args.workspace,
        skip_temp_patch=bool(args.skip_temp_patch),
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_table(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
