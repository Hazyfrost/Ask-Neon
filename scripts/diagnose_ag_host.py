#!/usr/bin/env python3
"""Read-only diagnostics for the Antigravity host integration.

Runs eight independent checks covering install discovery, Electron fuses,
ASAR layout, a patch/restore roundtrip on a temporary copy, bootstrap size,
overlay hot-update guards, config path presence and running processes.  No
check ever prints configuration *values* or mutates the real installation.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_REPO_ROOT), str(_REPO_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from daemon import ag_host_adapter as host  # noqa: E402
import patch_ag_workbench as patcher  # noqa: E402

CONFIG_FILENAMES = (
    "config.json",
    "config.example.json",
    "advisor.json",
    "settings.json",
    ".env",
)


def _result(name: str, status: str, **details: Any) -> dict[str, Any]:
    return {"name": name, "status": status, **details}


# ---------------------------------------------------------------------------
# 1) install root
# ---------------------------------------------------------------------------


def _check_install_root(root: Path | None) -> dict[str, Any]:
    targets = (
        host.locate_install_targets(root)
        if root is not None
        else {"mode": "missing", "asar_path": None, "app_dir": None}
    )
    status = "PASS" if targets["mode"] != "missing" else "FAIL"
    return _result(
        "install_root",
        status,
        root=str(root) if root is not None else None,
        mode=targets["mode"],
        asar_path=str(targets["asar_path"]) if targets["asar_path"] is not None else None,
        app_dir=str(targets["app_dir"]) if targets["app_dir"] is not None else None,
        version=host.read_antigravity_version(root) if root is not None else None,
        runtime_version=host.read_runtime_version(root) if root is not None else None,
    )


# ---------------------------------------------------------------------------
# 2) electron fuses
# ---------------------------------------------------------------------------


def _check_electron_fuses(root: Path | None) -> dict[str, Any]:
    fuses = (
        host.inspect_electron_fuses(root)
        if root is not None
        else {"found": False, "exe_path": None, "embedded_asar_integrity_enabled": None}
    )
    integrity = fuses.get("embedded_asar_integrity_enabled")
    if integrity is False:
        status = "PASS"
    elif integrity is True:
        status = "FAIL"
    else:
        status = "WARN"
    return _result("electron_fuses", status, **fuses)


# ---------------------------------------------------------------------------
# 3) asar layout
# ---------------------------------------------------------------------------


def detect_asar_features(root: Path, asar_path: Path | None = None) -> dict[str, Any]:
    """Return a compact feature map for the selected installation layout."""
    targets = host.locate_install_targets(root)
    features: dict[str, Any] = {
        "mode": targets["mode"],
        "has_preload": False,
        "has_workbench_html": False,
        "entry_count": 0,
        "asar_path": str(asar_path) if asar_path is not None else (
            str(targets["asar_path"]) if targets["asar_path"] is not None else None
        ),
    }
    if targets["mode"] == "asar":
        selected = Path(asar_path) if asar_path is not None else targets["asar_path"]
        try:
            raw = selected.read_bytes()
            header, _data_base = host.parse_asar_header(raw)
            entries = host.walk_asar_entries(header)
            features["entry_count"] = len(entries)
            features["has_preload"] = "dist/preload.js" in entries
            features["has_workbench_html"] = any(
                path.lower().endswith(".html") and "workbench" in path.lower()
                for path in entries
            )
        except Exception as exc:
            features["error"] = f"{type(exc).__name__}: {exc}"
    elif targets["mode"] == "directory" and targets["app_dir"] is not None:
        app_dir = Path(targets["app_dir"])
        features["has_preload"] = (app_dir / "dist" / "preload.js").is_file()
        features["has_workbench_html"] = any(app_dir.glob("out/**/workbench*.html"))
    return features


def _check_asar_layout(root: Path | None, targets: dict[str, Any]) -> dict[str, Any]:
    if root is None:
        features = {"mode": "missing", "has_preload": False, "has_workbench_html": False, "entry_count": 0}
    else:
        features = detect_asar_features(root, targets["asar_path"])

    if features["mode"] == "asar" and not features["has_preload"]:
        status = "FAIL"
    elif features.get("error") or features["mode"] == "missing":
        status = "WARN"
    else:
        status = "PASS"
    return _result("asar_layout", status, **features)


# ---------------------------------------------------------------------------
# 4) temporary-copy patch / restore roundtrip
# ---------------------------------------------------------------------------


def _check_temp_patch(
    root: Path | None, targets: dict[str, Any], skip: bool
) -> dict[str, Any]:
    if skip:
        return _result("temp_copy_patch_roundtrip", "SKIP", reason="--skip-temp-patch")
    if root is None or targets["mode"] != "asar" or targets["asar_path"] is None:
        return _result("temp_copy_patch_roundtrip", "SKIP", reason="mode is not asar")

    try:
        original = Path(targets["asar_path"]).read_bytes()
    except Exception as exc:
        return _result("temp_copy_patch_roundtrip", "FAIL", error=f"{type(exc).__name__}: {exc}")

    details: dict[str, Any] = {"steps": [], "preload_found": False, "node_available": False}
    with tempfile.TemporaryDirectory(prefix="ag-host-diag-") as tmp:
        temp_root = Path(tmp)
        (temp_root / "resources").mkdir(parents=True, exist_ok=True)
        temp_asar = temp_root / "resources" / "app.asar"
        temp_asar.write_bytes(original)

        try:
            with patcher.state_home_override(temp_root / "state"):
                applied, code = patcher.apply_patch(str(temp_root), force=True)
                details["steps"].append(
                    {"step": "apply", "action": applied.get("action"), "code": code}
                )
                if code != 0 or not applied.get("ok"):
                    details["error"] = applied.get("error") or "apply failed"
                    return _result("temp_copy_patch_roundtrip", "FAIL", **details)

                patched_raw = temp_asar.read_bytes()
                preload = host.read_asar_entry(patched_raw, "dist/preload.js")
                details["preload_found"] = preload is not None
                node = shutil.which("node")
                details["node_available"] = bool(node)
                if preload is not None and node:
                    script = temp_root / "dist" / "preload.js"
                    script.parent.mkdir(parents=True, exist_ok=True)
                    script.write_bytes(preload)
                    proc = subprocess.run(
                        [node, "--check", str(script)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    details["node_check_code"] = proc.returncode
                    if proc.returncode != 0:
                        details["error"] = (proc.stderr or "node --check failed")[:500]
                        return _result("temp_copy_patch_roundtrip", "FAIL", **details)

                again, code_again = patcher.apply_patch(str(temp_root), force=True)
                details["steps"].append(
                    {"step": "reapply", "action": again.get("action"), "code": code_again}
                )
                if again.get("action") != "already_patched":
                    details["error"] = (
                        f"re-apply action was {again.get('action')!r}, expected 'already_patched'"
                    )
                    return _result("temp_copy_patch_roundtrip", "FAIL", **details)

                restored, code_restore = patcher.restore_patch(str(temp_root), force=True)
                details["steps"].append(
                    {"step": "restore", "action": restored.get("action"), "code": code_restore}
                )
                byte_exact = temp_asar.read_bytes() == original
                details["byte_exact"] = byte_exact
                if code_restore != 0 or not byte_exact:
                    details["error"] = restored.get("error") or "restore was not byte-exact"
                    return _result("temp_copy_patch_roundtrip", "FAIL", **details)
        except Exception as exc:
            details["error"] = f"{type(exc).__name__}: {exc}"
            return _result("temp_copy_patch_roundtrip", "FAIL", **details)

    return _result("temp_copy_patch_roundtrip", "PASS", **details)


# ---------------------------------------------------------------------------
# 5) bootstrap thinness
# ---------------------------------------------------------------------------


def _check_bootstrap_thinness() -> dict[str, Any]:
    bootstrap = patcher.JS_BOOTSTRAP
    forbidden = (
        "installWcvThreeLayerHoleReporter",
        "wcvZOrderController",
        "ipcRenderer",
        "contextBridge",
    )
    hits = [token for token in forbidden if token in bootstrap]
    details: dict[str, Any] = {
        "length": len(bootstrap),
        "length_ok": len(bootstrap) <= 2048,
        "has_loader_url": "127.0.0.1:28799/overlay/loader.js" in bootstrap,
        "forbidden_hits": hits,
    }
    ok = bool(details["length_ok"] and details["has_loader_url"] and not hits)
    return _result("bootstrap_thinness", "PASS" if ok else "FAIL", **details)


# ---------------------------------------------------------------------------
# 6) overlay hot-update guards
# ---------------------------------------------------------------------------


def _check_overlay_hot_update_guards(workspace: Path) -> dict[str, Any]:
    relative_paths = (
        "daemon/static/overlay/loader.js",
        "ui/overlay/src/main.jsx",
        "daemon/static/overlay/bundle.js",
    )
    tokens = ("agOverlayInteractive", "agOverlaySurfaceRev")
    files: dict[str, Any] = {}
    missing: list[str] = []
    missing_tokens: list[str] = []

    for relative in relative_paths:
        path = workspace / relative
        if not path.is_file():
            files[relative] = {"exists": False}
            missing.append(relative)
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            files[relative] = {"exists": True, "error": f"{type(exc).__name__}: {exc}"}
            missing.append(relative)
            continue
        present = {token: token in text for token in tokens}
        files[relative] = {"exists": True, **present}
        if not all(present.values()):
            missing_tokens.append(relative)

    status = "FAIL" if (missing or missing_tokens) else "PASS"
    return _result(
        "overlay_hot_update_guards",
        status,
        files=files,
        missing=missing,
        missing_tokens=missing_tokens,
    )


# ---------------------------------------------------------------------------
# 7) config paths (names only, never values)
# ---------------------------------------------------------------------------


def _check_config_paths(workspace: Path) -> dict[str, Any]:
    existing: list[str] = []
    for name in CONFIG_FILENAMES:
        for base in (workspace, Path.home() / ".ag-advisor"):
            path = base / name
            if path.is_file():
                existing.append(name)
                break
    return _result("config_paths", "INFO", existing=existing, names_only=True)


# ---------------------------------------------------------------------------
# 8) running processes
# ---------------------------------------------------------------------------


def is_antigravity_app_process(proc: Any) -> bool:
    """Return True only for a genuine Antigravity application process."""
    try:
        name = str(proc.name() or "").strip().lower()
    except Exception:
        return False
    if not name.startswith("antigravity"):
        return False
    return name == "antigravity" or name.endswith(".exe")


def _check_running_processes() -> dict[str, Any]:
    try:
        import psutil  # type: ignore
    except Exception:
        return _result(
            "running_processes",
            "SKIP",
            reason="psutil unavailable",
            count=0,
            earliest_create_time=None,
        )

    count = 0
    earliest: float | None = None
    try:
        for proc in psutil.process_iter():
            if not is_antigravity_app_process(proc):
                continue
            count += 1
            try:
                created = float(proc.create_time())
            except Exception:
                created = None
            if created is not None and (earliest is None or created < earliest):
                earliest = created
    except Exception as exc:
        return _result(
            "running_processes",
            "WARN",
            reason=f"{type(exc).__name__}: {exc}",
            count=count,
            earliest_create_time=earliest,
        )
    return _result(
        "running_processes",
        "INFO",
        count=count,
        earliest_create_time=earliest,
    )


# ---------------------------------------------------------------------------
# Orchestration and CLI
# ---------------------------------------------------------------------------


def run_checks(
    root: str | Path | None = None,
    workspace: str | Path | None = None,
    skip_temp_patch: bool = False,
) -> dict[str, Any]:
    """Run every diagnostic check and return a serializable report."""
    resolved = host.resolve_install_root(root)
    targets = (
        host.locate_install_targets(resolved)
        if resolved is not None
        else {"mode": "missing", "asar_path": None, "app_dir": None}
    )
    ws = Path(workspace).expanduser() if workspace else _REPO_ROOT

    checks = [
        _check_install_root(resolved),
        _check_electron_fuses(resolved),
        _check_asar_layout(resolved, targets),
        _check_temp_patch(resolved, targets, skip_temp_patch),
        _check_bootstrap_thinness(),
        _check_overlay_hot_update_guards(ws),
        _check_config_paths(ws),
        _check_running_processes(),
    ]
    summary = {
        status: sum(1 for check in checks if check["status"] == status)
        for status in ("PASS", "FAIL", "WARN", "SKIP", "INFO")
    }
    return {
        "ok": summary["FAIL"] == 0,
        "root": str(resolved) if resolved is not None else None,
        "workspace": str(ws),
        "summary": summary,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="diagnose_ag_host",
        description="Report the health of the Antigravity host overlay integration.",
    )
    parser.add_argument("--root", default=None, help="Explicit Antigravity installation root")
    parser.add_argument("--workspace", default=None, help="Workspace root for static-file checks")
    parser.add_argument("--json", action="store_true", help="Print the full JSON report")
    parser.add_argument(
        "--skip-temp-patch",
        action="store_true",
        help="Skip the temporary-copy patch/restore roundtrip",
    )
    args = parser.parse_args(argv)

    report = run_checks(
        root=args.root,
        workspace=args.workspace,
        skip_temp_patch=bool(args.skip_temp_patch),
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"Antigravity host diagnostics: {'OK' if report['ok'] else 'FAILURES'}")
        print(f"Root: {report['root'] or 'not found'}")
        for check in report["checks"]:
            print(f"[{check['status']}] {check['name']}")
        print("Summary: " + ", ".join(f"{key}={value}" for key, value in report["summary"].items()))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
