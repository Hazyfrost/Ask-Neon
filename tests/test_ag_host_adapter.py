"""Tests for the Antigravity host adapter and the compatibility probe.

All ASAR archives are built locally; no real installation is read or written.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any, Mapping

from daemon import ag_host_adapter as adapter
from scripts import ag_compat_probe as probe


# ---------------------------------------------------------------------------
# Local synthetic archive builders
# ---------------------------------------------------------------------------


def _build_asar(
    files: Mapping[str, bytes], *, version: str = "2.42.0"
) -> bytes:
    merged: dict[str, bytes] = {
        "package.json": json.dumps(
            {"name": "antigravity", "version": version}, separators=(",", ":")
        ).encode("utf-8")
    }
    merged.update(files)

    header: dict[str, Any] = {"files": {}}
    parts: list[bytes] = []
    offset = 0
    for path in sorted(merged):
        node = header
        segments = path.split("/")
        for segment in segments[:-1]:
            node = node.setdefault("files", {}).setdefault(segment, {"files": {}})
        node.setdefault("files", {})[segments[-1]] = {
            "size": len(merged[path]),
            "offset": str(offset),
        }
        parts.append(merged[path])
        offset += len(merged[path])

    header_json = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padding = (4 - ((16 + len(header_json)) % 4)) % 4
    size_field = 8 + len(header_json) + padding
    prefix = struct.pack("<4I", 4, size_field, size_field - 4, len(header_json))
    return prefix + header_json + (b"\x00" * padding) + b"".join(parts)


_HOT_UPDATE_CONTENT = (
    b"// hot-update guard for the three-layer WCV stack\n"
    b"WCV_THREE_LAYER_STACK_ARG\n"
    b"installWcvThreeLayerHoleReporter\n"
)


def _make_install(
    base: Path,
    *,
    name: str = "ag",
    fuse: int = 0,
    version: str = "2.42.0",
) -> tuple[Path, Path]:
    root = base / name
    resources = root / "resources"
    resources.mkdir(parents=True, exist_ok=True)

    files: dict[str, bytes] = {
        "dist/preload.js": (
            b"// vendor preload\n"
            b"WCV_THREE_LAYER_STACK_ARG\n"
            b"installWcvThreeLayerHoleReporter\n"
        ),
        "dist/auxiliary.preload.js": b"// auxiliary preload\n",
        "dist/mcpAppViews.js": b"// mcp app views\n",
        "dist/customScheme.js": b"// custom scheme\n",
        "dist/modelPatch/inject.js": b"// model patch\n",
        "dist/main.jsx": _HOT_UPDATE_CONTENT,
        "dist/bundle.js": _HOT_UPDATE_CONTENT,
    }
    asar = resources / "app.asar"
    asar.write_bytes(_build_asar(files, version=version))
    (root / "version").write_text("1.2.3\n", encoding="utf-8")
    (root / "Antigravity.exe").write_bytes(
        adapter.ELECTRON_FUSE_SENTINEL
        + bytes([2, 6, 48, 48, 48, 48, 49 if fuse else 48, 48])
        + b"\x00" * 8
    )
    return root, asar


def _find_check(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(check for check in report["checks"] if check["name"] == name)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_inspect_electron_fuses_disabled_enabled_and_missing(tmp_path: Path) -> None:
    disabled_root, _ = _make_install(tmp_path, name="disabled", fuse=0)
    disabled = adapter.inspect_electron_fuses(disabled_root)
    assert disabled["found"] is True
    assert disabled["asar_integrity_enabled"] is False

    enabled_root, _ = _make_install(tmp_path, name="enabled", fuse=1)
    enabled = adapter.inspect_electron_fuses(enabled_root)
    assert enabled["found"] is True
    assert enabled["asar_integrity_enabled"] is True

    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    missing = adapter.inspect_electron_fuses(missing_root)
    assert missing["found"] is False
    assert missing["asar_integrity_enabled"] is None


def test_is_antigravity_app_process_filters_script_hosts() -> None:
    scratch_python = r"C:\Users\someone\.gemini\antigravity\scratch\runner.py"
    assert adapter.is_antigravity_app_process("python.exe", [scratch_python]) is False
    assert adapter.is_antigravity_app_process("node.exe", ["node", "main.js"]) is False
    assert adapter.is_antigravity_app_process("Antigravity.exe") is True


def test_detect_asar_features_2_42_layout(tmp_path: Path) -> None:
    root, asar = _make_install(tmp_path, version="2.42.0")
    assert adapter.read_antigravity_version(root) == "2.42.0"

    features = adapter.detect_asar_features(asar)
    assert features["has_wcv_three_layer"] is True
    assert features["has_mcp_app_views"] is True
    assert features["has_custom_scheme"] is True
    assert features["has_model_patch"] is True
    assert features["auxiliary_preloads"]
    assert any(name.endswith("auxiliary.preload.js") for name in features["auxiliary_preloads"])
    assert features["preload_size"] > 0


def test_compat_probe_pass_and_fuse_fail(tmp_path: Path) -> None:
    ok_root, _ = _make_install(tmp_path, name="ok", fuse=0)
    ok_report = probe.run_compat_probe(ok_root, workspace=tmp_path / "ws")
    assert ok_report["ok"] is True, ok_report
    assert _find_check(ok_report, "electron_fuses")["status"] == "PASS"
    assert _find_check(ok_report, "install_root")["status"] == "PASS"
    assert ok_report["summary"]["fail"] == 0

    fail_root, _ = _make_install(tmp_path, name="fail", fuse=1)
    fail_report = probe.run_compat_probe(
        fail_root, workspace=tmp_path / "ws", skip_temp_patch=True
    )
    assert fail_report["ok"] is False
    fuse_check = _find_check(fail_report, "electron_fuses")
    assert fuse_check["status"] == "FAIL"
    assert "L1 MCP App plugin" in fuse_check["detail"]


def test_bootstrap_thinness_and_hot_update_guardrails() -> None:
    bootstrap = probe.JS_BOOTSTRAP.encode("utf-8")
    assert len(bootstrap) <= 2048
    assert len(bootstrap) <= probe.JS_BOOTSTRAP_MAX_BYTES
    for symbol in probe.INTERNAL_AG_SYMBOLS:
        assert symbol not in probe.JS_BOOTSTRAP

    thin = probe.bootstrap_thinness()
    assert thin["thin"] is True
    assert thin["internal_symbols_found"] == []

    contents = {name: _HOT_UPDATE_CONTENT for name in probe.HOT_UPDATE_GUARDRAIL_FILES}
    guardrails = probe.hot_update_guardrails(contents)
    assert guardrails["present"] is True
    for name in probe.HOT_UPDATE_GUARDRAIL_FILES:
        assert guardrails["files"][name]["missing"] == []
        assert set(guardrails["files"][name]["markers"]) == set(
            probe.HOT_UPDATE_WCV_MARKERS
        )
