"""Single app.asar writer: shared mod registry, owner deferral, strip-only restore, CSP."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from daemon.patch_watcher import OverlayPatchWatcher
from scripts import patch_ag_workbench as patcher
from tests.test_r12_patch_recovery import BASE_PRELOAD, _isolate, build_asar

OWNER_MARKER = "/* antigravity-model-patch: vendor-runtime-v1 */"


def _owner_preload(*, with_fragment: bool) -> bytes:
    """What an owner's deployment of dist/preload.js looks like."""
    text = BASE_PRELOAD + f"\n;{OWNER_MARKER}\n(() => {{ /* owner hooks */ }})();\n".encode("utf-8")
    if with_fragment:
        text += b"\n;try {\n" + patcher._js_patch_block() + b"\n} catch (error) {}\n"
    return text


def _install(root: Path, preload: bytes, *, other: bytes = b"vendor-payload") -> Path:
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)
    asar.write_bytes(build_asar({"dist/preload.js": preload, "dist/other.js": other}))
    return asar


def _write_owner(mods: Path, **overrides: Any) -> None:
    payload = {
        "schema": 1,
        "owner": "queengravity",
        "registrySchema": 1,
        "archiveMarker": OWNER_MARKER,
        "markerEntry": "dist/preload.js",
    }
    payload.update(overrides)
    (mods / "owner.json").write_text(json.dumps(payload), encoding="utf-8")


def _entry(raw: bytes, path: str) -> bytes:
    header, base = patcher.parse_asar(raw)
    data = patcher._archive_entry_bytes(raw, header, base, path)
    assert data is not None
    return data


@pytest.fixture()
def mods(_isolated_mod_registry: Path) -> Path:
    return _isolated_mod_registry


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_register_writes_fragment_and_manifest_idempotently(mods: Path) -> None:
    first = patcher.register_overlay_mod()
    assert first["registered"] is True and first["changed"] is True
    fragment = (mods / "ask-neon" / "preload.js").read_bytes()
    manifest = json.loads((mods / "ask-neon" / "manifest.json").read_text(encoding="utf-8"))
    assert fragment == patcher._js_patch_block()
    assert manifest == {
        "schema": 1,
        "id": "ask-neon",
        "name": "Ask-Neon overlay",
        "preload": {
            "file": "preload.js",
            "sha256": hashlib.sha256(fragment).hexdigest(),
            "startMarker": patcher.JS_START_MARKER,
            "endMarker": patcher.JS_END_MARKER,
        },
    }
    assert fragment.startswith(patcher.JS_START_MARKER.encode("utf-8"))
    assert fragment.endswith(patcher.JS_END_MARKER.encode("utf-8"))

    second = patcher.register_overlay_mod()
    assert second["changed"] is False

    gone = patcher.unregister_overlay_mod()
    assert gone["removed"] is True
    assert not (mods / "ask-neon").exists()


def test_malformed_or_foreign_owner_files_are_ignored(mods: Path) -> None:
    assert patcher.read_mod_owner() is None
    (mods / "owner.json").write_text("{not json", encoding="utf-8")
    assert patcher.read_mod_owner() is None
    for bad in (
        {"schema": 2},
        {"registrySchema": 2},
        {"owner": "Bad Name"},
        {"owner": "ask-neon"},
        {"archiveMarker": "short"},
        {"markerEntry": "../escape.js"},
    ):
        _write_owner(mods, **bad)
        assert patcher.read_mod_owner() is None, bad
    _write_owner(mods)
    assert patcher.read_mod_owner() == {
        "owner": "queengravity",
        "archiveMarker": OWNER_MARKER,
        "markerEntry": "dist/preload.js",
    }


# ---------------------------------------------------------------------------
# Owner-managed archives are never written
# ---------------------------------------------------------------------------


def test_owner_managed_archive_is_never_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mods: Path
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, _owner_preload(with_fragment=False))
    _write_owner(mods)
    before = asar.read_bytes()

    for force in (False, True):
        result, code = patcher.apply_patch(root, force=force)
        assert code == 0, result
        assert result["ok"] is True
        assert result["action"] == "deferred_to_owner"
        assert result["managed_by"] == "queengravity"
        assert asar.read_bytes() == before
    assert not list(asar.parent.glob("*.advisor.bak"))
    assert (mods / "ask-neon" / "manifest.json").is_file()

    auto, auto_code = patcher.auto_patch_if_closed(root)
    assert auto_code == 0 and auto["state"] == "pending_owner"
    assert asar.read_bytes() == before

    status, _ = patcher.check_status(root)
    assert status["managed_by"] == "queengravity"
    assert patcher.build_patch_status(status, watcher_owner="t")["state"] == "pending_owner"

    restored, restore_code = patcher.restore_patch(root)
    assert restore_code == 0, restored
    assert restored["action"] == "unregistered_from_owner"
    assert asar.read_bytes() == before
    assert not (mods / "ask-neon" / "manifest.json").exists()


def test_owner_composed_fragment_reports_patched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mods: Path
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, _owner_preload(with_fragment=True))
    _write_owner(mods)
    before = asar.read_bytes()

    status, code = patcher.check_status(root, require_patched=True)
    assert code == 0, status
    assert status["managed_by"] == "queengravity"
    result, code = patcher.apply_patch(root)
    assert code == 0 and result["action"] == "managed_by_owner"
    assert asar.read_bytes() == before


def test_owner_file_without_marker_in_archive_does_not_defer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mods: Path
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, BASE_PRELOAD)
    _write_owner(mods)
    result, code = patcher.apply_patch(root)
    assert code == 0 and result["action"] == "patched", result
    assert result.get("managed_by") is None
    assert patcher.JS_START_MARKER.encode("utf-8") in _entry(asar.read_bytes(), "dist/preload.js")


def test_watcher_never_patches_owner_managed_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mods: Path
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, _owner_preload(with_fragment=False))
    before = asar.read_bytes()
    calls: list[int] = []
    real_apply = patcher.apply_patch

    def spy_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        calls.append(1)
        return real_apply(root_arg, force=force, **kwargs)

    monkeypatch.setattr(patcher, "apply_patch", spy_apply)
    _write_owner(mods)
    watcher = OverlayPatchWatcher(root=root, settle_s=0.0, watch_interval_s=20.0)
    states = [watcher.run_once(now=1000.0 + 30.0 * i)["state"] for i in range(4)]
    assert states == ["pending_owner"] * 4
    assert calls == []
    assert asar.read_bytes() == before
    assert (mods / "ask-neon" / "manifest.json").is_file()


def test_watcher_handles_owner_appearing_after_status_was_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mods: Path
) -> None:
    # The archive (and so the cached status) does not change when owner.json
    # appears; the deferral from apply_patch must not be reported as patched.
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, _owner_preload(with_fragment=False))
    before = asar.read_bytes()
    watcher = OverlayPatchWatcher(root=root, settle_s=0.0, watch_interval_s=20.0)
    watcher.run_once(now=1000.0)
    _write_owner(mods)
    later = [watcher.run_once(now=1030.0 + 30.0 * i) for i in range(3)]
    assert [item["state"] for item in later][-1] == "pending_owner", later
    assert all(item["state"] != "patched" for item in later)
    assert asar.read_bytes() == before


# ---------------------------------------------------------------------------
# Restore only removes our own block
# ---------------------------------------------------------------------------


def test_restore_keeps_changes_made_by_other_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, BASE_PRELOAD, other=b"vendor-payload")
    result, code = patcher.apply_patch(root)
    assert code == 0 and result["action"] == "patched"

    # Another tool changes an unrelated entry and appends to the preload.
    patched_raw = asar.read_bytes()
    patched_preload = _entry(patched_raw, "dist/preload.js")
    other_tool = build_asar(
        {
            "dist/preload.js": patched_preload + b"/* other tool */\n",
            "dist/other.js": b"changed-by-another-tool",
        }
    )
    asar.write_bytes(other_tool)

    restored, restore_code = patcher.restore_patch(root)
    assert restore_code == 0, restored
    assert restored["restore_mode"] == "strip_only"
    raw = asar.read_bytes()
    assert _entry(raw, "dist/other.js") == b"changed-by-another-tool"
    assert _entry(raw, "dist/preload.js") == BASE_PRELOAD + b"/* other tool */\n"


def test_restore_uses_pristine_backup_when_nothing_else_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar = _install(root, BASE_PRELOAD)
    pristine = asar.read_bytes()
    assert patcher.apply_patch(root)[1] == 0
    restored, code = patcher.restore_patch(root)
    assert code == 0 and restored["restore_mode"] == "backup"
    assert asar.read_bytes() == pristine


# ---------------------------------------------------------------------------
# CSP never narrows what default-src allowed
# ---------------------------------------------------------------------------


def _csp(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in text.split(";"):
        tokens = part.split()
        if tokens:
            out[tokens[0]] = tokens[1:]
    return out


def test_missing_fetch_directives_inherit_default_src() -> None:
    csp = "default-src 'self' https://api.example.test ws://127.0.0.1:*; img-src *"
    patched = _csp(patcher._patch_csp_value(csp))
    assert patched["script-src"] == ["'self'", "https://api.example.test", "ws://127.0.0.1:*", patcher.LOADER_ORIGIN]
    assert patched["connect-src"] == [
        "'self'",
        "https://api.example.test",
        "ws://127.0.0.1:*",
        patcher.LOADER_ORIGIN,
        patcher.LOADER_WS_ORIGIN,
    ]
    assert patched["default-src"] == ["'self'", "https://api.example.test", "ws://127.0.0.1:*"]
    assert patcher._patch_csp_value(patcher._patch_csp_value(csp)) == patcher._patch_csp_value(csp)


def test_legacy_narrowed_directives_are_repaired() -> None:
    legacy = (
        "default-src 'self' https://api.example.test; img-src *; "
        f"script-src 'self' {patcher.LOADER_URL}; "
        f"connect-src 'self' {patcher.LOADER_URL} ws://127.0.0.1:28799"
    )
    repaired = _csp(patcher._patch_csp_value(legacy))
    assert repaired["script-src"] == ["'self'", "https://api.example.test", patcher.LOADER_ORIGIN]
    assert repaired["connect-src"] == [
        "'self'",
        "https://api.example.test",
        patcher.LOADER_ORIGIN,
        patcher.LOADER_WS_ORIGIN,
    ]
    assert patcher.LOADER_URL not in patcher._patch_csp_value(legacy)


def test_unpatch_removes_only_overlay_sources() -> None:
    original = "default-src 'self' https://api.example.test; connect-src 'self' wss://other.test; img-src *"
    patched = patcher._patch_csp_value(original)
    unpatched = _csp(patcher._unpatch_csp_value(patched))
    assert "script-src" not in unpatched  # added by us, equal to default-src once ours is removed
    assert unpatched["connect-src"] == ["'self'", "wss://other.test"]
    assert unpatched["img-src"] == ["*"]
    assert patcher._unpatch_csp_value(original) == original


def test_none_is_dropped_when_adding_sources() -> None:
    patched = _csp(patcher._patch_csp_value("default-src 'none'; script-src 'none'"))
    assert patched["script-src"] == [patcher.LOADER_ORIGIN]
    assert patched["connect-src"] == [patcher.LOADER_ORIGIN, patcher.LOADER_WS_ORIGIN]
