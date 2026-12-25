"""Tests for the reversible Antigravity overlay patcher.

These tests build synthetic ASAR archives (plus an unpacked directory layout)
and optionally exercise a throw-away copy of the locally installed Antigravity
``app.asar``.  They never modify the real installation.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import time
from pathlib import Path
from typing import Any, Mapping

import pytest

from scripts import patch_ag_workbench as patcher


# ---------------------------------------------------------------------------
# Synthetic archive / installation builders
# ---------------------------------------------------------------------------


def _nested_entry(root: dict[str, Any], path: str) -> dict[str, Any]:
    node = root
    parts = path.split("/")
    for part in parts[:-1]:
        files = node.setdefault("files", {})
        child = files.get(part)
        if not isinstance(child, dict):
            child = {"files": {}}
            files[part] = child
        node = child
    return node.setdefault("files", {})


def build_asar(
    files: Mapping[str, bytes],
    *,
    version: str = "2.41.1",
    include_integrity: bool = True,
    unpacked: Mapping[str, dict[str, Any]] | None = None,
    links: Mapping[str, str] | None = None,
) -> bytes:
    merged: dict[str, bytes] = {
        "package.json": json.dumps(
            {"name": "antigravity", "version": version}, separators=(",", ":")
        ).encode("utf-8"),
    }
    merged.update(files)

    header: dict[str, Any] = {"files": {}}
    data_parts: list[bytes] = []
    offset = 0
    for path in sorted(merged):
        content = merged[path]
        parent = _nested_entry(header, path)
        node: dict[str, Any] = {
            "size": len(content),
            "offset": str(offset),
        }
        if include_integrity:
            node["integrity"] = patcher._compute_integrity(content)
        parent[path.rsplit("/", 1)[-1]] = node
        data_parts.append(content)
        offset += len(content)

    for path, extra in (unpacked or {}).items():
        parent = _nested_entry(header, path)
        parent[path.rsplit("/", 1)[-1]] = dict(extra)
    for path, target in (links or {}).items():
        parent = _nested_entry(header, path)
        parent[path.rsplit("/", 1)[-1]] = {"link": target}

    header_json = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padding = (4 - ((16 + len(header_json)) % 4)) % 4
    b = 8 + len(header_json) + padding
    header_bytes = (
        struct.pack("<4I", 4, b, b - 4, len(header_json))
        + header_json
        + (b"\x00" * padding)
    )
    return header_bytes + b"".join(data_parts)


PRELOAD_BODY = (
    b"// existing vendor preload\n"
    b"/* DEEPSEEK-HUD-PATCH:START */\n"
    b"console.log('deepseek hud preload retained');\n"
    b"/* DEEPSEEK-HUD-PATCH:END */\n"
    b"console.log('antigravity preload tail');\n"
)

WORKBENCH_HTML = (
    "<!DOCTYPE html><html><head>"
    "<meta http-equiv=\"Content-Security-Policy\" "
    "content=\"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'\">"
    "</head><body><!-- EXISTING-WORKBENCH-HUD --><div id=\"root\"></div></body></html>"
).encode("utf-8")


def make_asar_install(
    tmp_path: Path,
    *,
    version: str = "2.41.1",
    preload: bytes = PRELOAD_BODY,
    other: bytes = (bytes(range(256)) * 32),
    html: bytes | None = WORKBENCH_HTML,
) -> tuple[Path, Path, bytes]:
    root = tmp_path / "antigravity"
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {
        "dist/preload.js": preload,
        "dist/other.js": other,
    }
    if html is not None:
        files["out/vs/code/electron-sandbox/workbench/workbench.html"] = html
    raw = build_asar(
        files,
        version=version,
        unpacked={"resources/unpacked/helper.node": {"size": 1234, "unpacked": True}},
        links={"dist/preload-link.js": "preload.js"},
    )
    asar.write_bytes(raw)
    return root, asar, raw


def entry_bytes(raw: bytes, path: str) -> bytes:
    header, data_base = patcher.parse_asar(raw)
    node = patcher._get_entry(header, path)
    assert node is not None, f"missing archive entry {path}"
    assert "offset" in node and not node.get("unpacked") and node.get("link") is None
    offset = data_base + int(node["offset"])
    return raw[offset : offset + int(node.get("size", 0))]


def packed_entry_bytes(raw: bytes) -> dict[str, bytes]:
    header, data_base = patcher.parse_asar(raw)
    entries = patcher._walk_entries(header)
    out: dict[str, bytes] = {}
    for path, node in entries.items():
        if node.get("unpacked") or node.get("link") is not None:
            continue
        if "offset" not in node:
            continue
        offset = data_base + int(node["offset"])
        out[path] = raw[offset : offset + int(node.get("size", 0))]
    return out


def isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, running: bool = False) -> dict[str, bool]:
    monkeypatch.setenv("AG_ADVISOR_HOME", str(tmp_path / "advisor_home"))
    monkeypatch.delenv("AG_ADVISOR_PATCH_STATE", raising=False)
    monkeypatch.delenv("AG_ADVISOR_AG_ROOT", raising=False)
    state = {"running": bool(running)}
    monkeypatch.setattr(patcher, "is_antigravity_running", lambda root=None: state["running"])
    return state


def expected_backup(path: Path, *, version: str, pristine: bytes) -> Path:
    return patcher._backup_path_for(
        path, version=version, pristine_sha256=hashlib.sha256(pristine).hexdigest()
    )


# ---------------------------------------------------------------------------
# ASAR patch / status / idempotency / restore
# ---------------------------------------------------------------------------


def test_asar_patch_apply_status_idempotent_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root, asar, original = make_asar_install(tmp_path)
    backup = expected_backup(asar, version="2.41.1", pristine=original)

    result, code = patcher.apply_patch(root)
    assert code == 0, result
    assert result["ok"] is True
    assert result["action"] == "patched"
    assert result["mode"] == "asar"
    assert result["antigravity_version"] == "2.41.1"
    assert result["patched"] is True
    assert result["up_to_date"] is True
    assert result["backup_exists"] is True
    assert result["touched_entries"] if "touched_entries" in result else True
    for detail in result["entries"].values():
        assert detail["patched"] is True
        assert detail["up_to_date"] is True

    # Backup is the exact pristine archive.
    assert backup.is_file()
    assert backup.read_bytes() == original

    patched = asar.read_bytes()
    assert patched != original
    assert patched[:4] == struct.pack("<I", 4)

    before_entries = packed_entry_bytes(original)
    after_entries = packed_entry_bytes(patched)
    assert set(before_entries) == set(after_entries)

    # Existing preload bytes (including vendor HUD patch) are preserved and the
    # bootstrap block is appended exactly once.
    preload_original = before_entries["dist/preload.js"]
    prefix = preload_original if preload_original.endswith(b"\n") else preload_original + b"\n"
    preload_new = after_entries["dist/preload.js"]
    assert preload_original == PRELOAD_BODY
    assert preload_new == prefix + patcher._js_patch_block() + b"\n"
    assert b"DEEPSEEK-HUD-PATCH" in preload_new
    assert patcher.JS_START_MARKER.encode("utf-8") in preload_new
    assert patcher.LOADER_URL_WITH_QUERY.encode("utf-8") in preload_new
    assert preload_new.count(patcher.JS_START_MARKER.encode("utf-8")) == 1

    # Workbench HTML is patched in place (before </body>) with loopback CSP.
    html_path = "out/vs/code/electron-sandbox/workbench/workbench.html"
    html_new = after_entries[html_path]
    html_text = html_new.decode("utf-8")
    assert b"<!-- EXISTING-WORKBENCH-HUD -->" in html_new
    assert "<div id=\"root\"></div>" in html_text
    assert patcher.HTML_INJECTION in html_text
    assert patcher.HTML_START_MARKER in html_text and patcher.HTML_END_MARKER in html_text
    assert html_text.index(patcher.HTML_START_MARKER) < html_text.rindex("</body>")
    assert f"script-src 'self' {patcher.LOADER_ORIGIN}" in html_text
    assert f"connect-src 'self' {patcher.LOADER_ORIGIN} ws://127.0.0.1:28799" in html_text
    assert "style-src 'self' 'unsafe-inline'" in html_text
    assert "default-src 'self'" in html_text

    # Every unrelated entry and non-file metadata is byte-identical.
    for path, content in before_entries.items():
        if path in ("dist/preload.js", html_path):
            continue
        assert after_entries[path] == content, path

    header, data_base = patcher.parse_asar(patched)
    nodes = patcher._walk_entries(header)
    assert nodes["resources/unpacked/helper.node"]["unpacked"] is True
    assert nodes["dist/preload-link.js"]["link"] == "preload.js"

    # Offsets/sizes are consistent and each integrity record matches content.
    packed_nodes: list[tuple[int, int, str]] = []
    for path, node in nodes.items():
        if node.get("unpacked") or node.get("link") is not None:
            continue
        offset = int(node["offset"])
        size = int(node.get("size", 0))
        content = after_entries[path]
        assert len(content) == size
        assert data_base + offset + size <= len(patched)
        if "integrity" in node:
            expected = patcher._compute_integrity(content)
            assert node["integrity"]["algorithm"] == "SHA256"
            assert node["integrity"]["hash"] == hashlib.sha256(content).hexdigest()
            assert node["integrity"]["hash"] == expected["hash"]
            assert node["integrity"]["blocks"] == expected["blocks"]
            assert node["integrity"]["blockSize"] == expected["blockSize"]
        packed_nodes.append((offset, size, path))
    packed_nodes.sort()
    cursor = 0
    for offset, size, path in packed_nodes:
        assert offset == cursor, f"gap/overlap before {path}"
        cursor += size
    assert data_base + cursor == len(patched)

    # Status recognizes the freshly patched archive.
    status, code = patcher.check_status(root, require_patched=True)
    assert code == 0, status
    assert status["ok"] is True
    assert status["patched"] is True
    assert status["up_to_date"] is True
    assert status["backup_exists"] is True
    assert status["antigravity_running"] is False
    assert status["state_path"] == str(patcher.state_path())

    # Re-applying is idempotent and leaves the archive untouched.
    result2, code2 = patcher.apply_patch(root)
    assert code2 == 0
    assert result2["action"] == "already_patched"
    assert result2["ok"] is True
    assert asar.read_bytes() == patched

    # Restore revives the byte-identical vendor archive.
    restored, code3 = patcher.restore_patch(root)
    assert code3 == 0, restored
    assert restored["action"] == "restored"
    assert restored["ok"] is True
    assert restored["patched"] is False
    assert asar.read_bytes() == original
    assert backup.is_file() and backup.read_bytes() == original

    # require-patched now fails, plain status still succeeds.
    status_bad, code_bad = patcher.check_status(root, require_patched=True)
    assert code_bad == 1
    assert status_bad["ok"] is False
    assert status_bad["patched"] is False
    assert status_bad["error"]
    status_plain, code_plain = patcher.check_status(root)
    assert code_plain == 0
    assert status_plain["ok"] is True
    assert status_plain["patched"] is False


# ---------------------------------------------------------------------------
# Unpacked directory layout (workbench HTML + preload)
# ---------------------------------------------------------------------------


def test_directory_patch_workbench_html_csp_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root = tmp_path / "antigravity_dir"
    app_dir = root / "resources" / "app"
    preload = app_dir / "dist" / "preload.js"
    html = app_dir / "out" / "vs" / "code" / "electron-sandbox" / "workbench" / "workbench.html"
    preload.parent.mkdir(parents=True, exist_ok=True)
    html.parent.mkdir(parents=True, exist_ok=True)
    (app_dir / "package.json").write_text(
        json.dumps({"name": "antigravity", "version": "2.42.0"}), encoding="utf-8"
    )
    preload.write_bytes(PRELOAD_BODY)
    html.write_bytes(WORKBENCH_HTML)
    preload_bak = expected_backup(preload, version="2.42.0", pristine=PRELOAD_BODY)
    html_bak = expected_backup(html, version="2.42.0", pristine=WORKBENCH_HTML)

    result, code = patcher.apply_patch(root)
    assert code == 0, result
    assert result["action"] == "patched"
    assert result["mode"] == "directory"
    assert result["antigravity_version"] == "2.42.0"
    assert result["patched"] is True and result["up_to_date"] is True
    assert result["backup_exists"] is True

    patched_preload = preload.read_bytes()
    patched_html = html.read_bytes()
    assert patched_preload == PRELOAD_BODY + patcher._js_patch_block() + b"\n"
    html_text = patched_html.decode("utf-8")
    assert patcher.HTML_START_MARKER in html_text
    assert patcher.HTML_END_MARKER in html_text
    assert patcher.HTML_INJECTION in html_text
    assert "<!-- EXISTING-WORKBENCH-HUD -->" in html_text
    assert html_text.index(patcher.HTML_START_MARKER) < html_text.rindex("</body>")
    assert f"script-src 'self' {patcher.LOADER_ORIGIN}" in html_text
    assert f"connect-src 'self' {patcher.LOADER_ORIGIN} ws://127.0.0.1:28799" in html_text
    assert "style-src 'self' 'unsafe-inline'" in html_text
    assert preload_bak.read_bytes() == PRELOAD_BODY
    assert html_bak.read_bytes() == WORKBENCH_HTML

    # Idempotent second apply keeps the same bytes and does not duplicate CSP.
    result2, code2 = patcher.apply_patch(root)
    assert code2 == 0 and result2["action"] == "already_patched"
    assert preload.read_bytes() == patched_preload
    assert html.read_bytes() == patched_html
    assert html_text.count(patcher.LOADER_ORIGIN) == 3

    status, code = patcher.check_status(root, require_patched=True)
    assert code == 0 and status["patched"] and status["up_to_date"]

    restored, code3 = patcher.restore_patch(root)
    assert code3 == 0 and restored["action"] == "restored"
    assert restored["ok"] is True and restored["patched"] is False
    assert preload.read_bytes() == PRELOAD_BODY
    assert html.read_bytes() == WORKBENCH_HTML
    assert preload_bak.is_file() and html_bak.is_file()

    status_after, code_after = patcher.check_status(root, require_patched=True)
    assert code_after == 1 and status_after["ok"] is False


# ---------------------------------------------------------------------------
# CSP meta rewriting regression coverage
# ---------------------------------------------------------------------------


def test_patch_html_csp_preserves_quoted_directives_and_is_idempotent() -> None:
    html = (
        '<meta http-equiv="Content-Security-Policy" content="'
        "default-src 'self'; script-src 'self' 'unsafe-eval'; "
        "style-src 'self'; connect-src 'self' wss://example.test; img-src 'self' data:"
        '">'
    )
    patched = patcher._patch_html_csp(html)
    assert "default-src 'self'" in patched
    assert f"script-src 'self' 'unsafe-eval' {patcher.LOADER_ORIGIN}" in patched
    assert (
        f"connect-src 'self' wss://example.test {patcher.LOADER_ORIGIN} ws://127.0.0.1:28799"
        in patched
    )
    assert "style-src 'self' 'unsafe-inline'" in patched
    assert "img-src 'self' data:" in patched
    assert patched.count(patcher.LOADER_ORIGIN) == 2
    assert patcher._patch_html_csp(patched) == patched

    single_quoted = (
        "<meta http-equiv='Content-Security-Policy' "
        "content='script-src \"nonce-abc\"'>"
    )
    patched_single = patcher._patch_html_csp(single_quoted)
    assert f'script-src "nonce-abc" {patcher.LOADER_ORIGIN}' in patched_single
    assert patcher._patch_html_csp(patched_single) == patched_single

    no_meta = "<html><head><title>Antigravity</title></head><body></body></html>"
    assert patcher._patch_html_csp(no_meta) == no_meta


# ---------------------------------------------------------------------------
# Vendor update backup refresh and safety guard
# ---------------------------------------------------------------------------


def test_vendor_update_refreshes_backup_but_keeps_pristine_for_old_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root, asar, original_v1 = make_asar_install(
        tmp_path, version="2.41.1", other=b"vendor-one" * 100
    )
    backup_v1 = expected_backup(asar, version="2.41.1", pristine=original_v1)

    res, code = patcher.apply_patch(root)
    assert code == 0 and res["action"] == "patched"
    assert backup_v1.read_bytes() == original_v1

    # Simulate a vendor update replacing the whole archive with pristine bytes.
    other_v2 = b"vendor-two" * 100
    original_v2 = build_asar(
        {
            "dist/preload.js": b"console.log('preload v2');\n",
            "dist/other.js": other_v2,
            "out/vs/code/electron-sandbox/workbench/workbench.html": WORKBENCH_HTML,
        },
        version="2.41.2",
        unpacked={"resources/unpacked/helper.node": {"size": 1234, "unpacked": True}},
        links={"dist/preload-link.js": "preload.js"},
    )
    asar.write_bytes(original_v2)
    assert backup_v1.read_bytes() == original_v1

    res2, code2 = patcher.apply_patch(root)
    assert code2 == 0 and res2["action"] == "patched"
    assert res2["antigravity_version"] == "2.41.2"
    # Version/hash-keyed backups isolate the new pristine build from the old one.
    backup_v2 = expected_backup(asar, version="2.41.2", pristine=original_v2)
    assert backup_v2.read_bytes() == original_v2
    assert backup_v1.read_bytes() == original_v1
    patched_v2 = asar.read_bytes()
    assert packed_entry_bytes(patched_v2)["dist/other.js"] == other_v2

    # Vendor build (or a partly patched archive) carrying an older overlay
    # block is upgraded in place without clobbering the pristine backup.
    preload_pristine = entry_bytes(original_v2, "dist/preload.js")
    old_block = (
        patcher.JS_START_MARKER.encode("utf-8")
        + b"\nconsole.log('old overlay bootstrap v0');\n"
        + patcher.JS_END_MARKER.encode("utf-8")
    )
    old_patched_preload = preload_pristine + old_block + b"\nconsole.log('tail v0');\n"
    older_patched_archive = build_asar(
        {
            "dist/preload.js": old_patched_preload,
            "dist/other.js": other_v2,
            "out/vs/code/electron-sandbox/workbench/workbench.html": WORKBENCH_HTML,
        },
        version="2.41.2",
        unpacked={"resources/unpacked/helper.node": {"size": 1234, "unpacked": True}},
        links={"dist/preload-link.js": "preload.js"},
    )
    asar.write_bytes(older_patched_archive)

    res3, code3 = patcher.apply_patch(root)
    assert code3 == 0 and res3["action"] == "patched"
    assert backup_v2.read_bytes() == original_v2
    upgraded_preload = entry_bytes(asar.read_bytes(), "dist/preload.js")
    assert patcher._extract_patch_block(upgraded_preload, "js") == patcher._js_patch_block()
    assert b"old overlay bootstrap v0" not in upgraded_preload
    assert upgraded_preload.startswith(preload_pristine)
    assert upgraded_preload.endswith(b"console.log('tail v0');\n")
    assert packed_entry_bytes(asar.read_bytes())["dist/other.js"] == other_v2

    # A patched archive with no pristine backup for its own version must never be
    # overwritten, even when an older version's backup is still present.
    asar.write_bytes(older_patched_archive)
    backup_v2.unlink()
    before = asar.read_bytes()
    res4, code4 = patcher.apply_patch(root)
    assert code4 == 1
    assert res4["ok"] is False and res4["action"] == "error"
    assert "backup" in res4["error"].lower()
    assert asar.read_bytes() == before
    assert not backup_v2.exists()
    assert backup_v1.read_bytes() == original_v1

    # Restoring without a backup for this version never falls back to the
    # older version's backup: only the overlay block itself is removed.
    res5, code5 = patcher.restore_patch(root)
    assert code5 == 0, res5
    assert res5["ok"] is True and res5["restore_mode"] == "strip_only"
    restored_entries = packed_entry_bytes(asar.read_bytes())
    before_entries = packed_entry_bytes(before)
    assert set(restored_entries) == set(before_entries)
    for path, content in before_entries.items():
        if path == "dist/preload.js":
            continue
        assert restored_entries[path] == content, path
    restored_preload = restored_entries["dist/preload.js"]
    assert patcher.JS_START_MARKER.encode("utf-8") not in restored_preload
    assert restored_preload.startswith(preload_pristine)
    assert restored_preload.endswith(b"console.log('tail v0');\n")
    assert backup_v1.read_bytes() == original_v1

    # With no backup and a pristine archive restore is a successful no-op.
    pristine_root, pristine_asar, pristine_raw = make_asar_install(
        tmp_path / "pristine", version="2.41.3"
    )
    res6, code6 = patcher.restore_patch(pristine_root)
    assert code6 == 0
    assert res6["action"] == "nothing_to_restore"
    assert pristine_asar.read_bytes() == pristine_raw
    assert not list(pristine_asar.parent.glob("*.advisor.bak"))


# ---------------------------------------------------------------------------
# CLI, running process guard, state file and malformed roots
# ---------------------------------------------------------------------------


def test_cli_json_running_guard_state_and_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    running = isolate_env(monkeypatch, tmp_path, running=True)
    root, asar, original = make_asar_install(tmp_path)
    backup = expected_backup(asar, version="2.41.1", pristine=original)

    def run_cli(*args: str) -> tuple[int, dict[str, Any]]:
        rc = patcher.main([*args, "--root", str(root), "--json"])
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert isinstance(payload, dict)
        return rc, payload

    # Running Antigravity blocks apply and leaves everything untouched.
    rc, payload = run_cli("--apply")
    assert rc == 1
    assert payload["ok"] is False
    assert payload["action"] == "blocked_running"
    assert payload["antigravity_running"] is True
    assert "running" in payload["error"].lower()
    assert asar.read_bytes() == original
    assert not backup.exists()

    # Plain status still works while running; require-patched fails.
    rc, payload = run_cli("--status")
    assert rc == 0
    assert payload["ok"] is True
    assert payload["patched"] is False
    assert payload["antigravity_running"] is True
    rc, payload = run_cli("--status", "--require-patched")
    assert rc == 1
    assert payload["ok"] is False
    assert payload["error"]

    # --force bypasses the process guard and records state under isolated home.
    rc, payload = run_cli("--apply", "--force")
    assert rc == 0
    assert payload["ok"] is True
    assert payload["action"] == "patched"
    assert payload["patched"] is True and payload["up_to_date"] is True
    state_file = patcher.state_path()
    assert state_file == tmp_path / "advisor_home" / "antigravity_patch" / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["last_action"] == "patched"
    assert state["patched"] is True
    assert state["up_to_date"] is True
    assert state["mode"] == "asar"
    assert state["marker_version"] == patcher.OVERLAY_MARKER_VERSION
    assert state["antigravity_version"] == "2.41.1"
    assert state["root"] == str(root.resolve())
    assert state["backup_path"] == str(backup)
    assert state["patched_sha256"] == hashlib.sha256(asar.read_bytes()).hexdigest()
    assert state["backup_sha256"] == hashlib.sha256(original).hexdigest()

    # Restore is blocked while running unless forced.
    rc, payload = run_cli("--restore")
    assert rc == 1
    assert payload["ok"] is False and payload["action"] == "blocked_running"
    assert asar.read_bytes() != original
    rc, payload = run_cli("--restore", "--force")
    assert rc == 0
    assert payload["ok"] is True and payload["action"] == "restored"
    assert payload["patched"] is False
    assert asar.read_bytes() == original
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["last_action"] == "restored"
    assert state["patched"] is False
    assert state["restored_sha256"] == hashlib.sha256(original).hexdigest()

    # Once Antigravity exits, apply works without --force.
    running["running"] = False
    rc, payload = run_cli("--apply")
    assert rc == 0 and payload["action"] == "patched"
    assert payload["antigravity_running"] is False

    # Missing installation root is reported cleanly.
    missing = tmp_path / "no_such_antigravity"
    res, code = patcher.apply_patch(missing)
    assert code == 1 and res["ok"] is False and res["action"] == "missing"
    res, code = patcher.check_status(missing)
    assert code == 0 and res["mode"] == "missing" and res["patched"] is False
    res, code = patcher.check_status(missing, require_patched=True)
    assert code == 1 and res["ok"] is False

    # Corrupt archives fail safely without touching backups.
    bad_root = tmp_path / "bad_antigravity"
    bad_asar = bad_root / "resources" / "app.asar"
    bad_asar.parent.mkdir(parents=True)
    bad_asar.write_bytes(b"this is not an asar archive")
    res, code = patcher.apply_patch(bad_root)
    assert code == 1 and res["ok"] is False and res["action"] == "error"
    assert "PatchError" in res["error"]
    assert bad_asar.read_bytes() == b"this is not an asar archive"
    assert not list(bad_asar.parent.glob("*.advisor.bak"))


# ---------------------------------------------------------------------------
# Real Antigravity archive copy (never touches the installed archive)
# ---------------------------------------------------------------------------


def _default_real_asar() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "Programs" / "Antigravity" / "resources" / "app.asar"


def test_real_antigravity_asar_copy_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_asar = _default_real_asar()
    if not real_asar.is_file():
        pytest.skip(f"Antigravity archive not installed at {real_asar}")

    isolate_env(monkeypatch, tmp_path)
    root = tmp_path / "antigravity_real_copy"
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(real_asar, asar)
    original = asar.read_bytes()

    original_header, original_base = patcher.parse_asar(original)
    original_nodes = patcher._walk_entries(original_header)
    targets = patcher._asar_target_paths(original_header)
    assert targets, "no patchable targets in real Antigravity archive"
    if any(
        patcher._marker_present(entry_bytes(original, path), patcher._patch_kind_for_path(path))
        for path in targets
    ):
        pytest.skip("real Antigravity archive is already patched; copy is not pristine")

    original_packed = packed_entry_bytes(original)
    assert len(original_packed) > 100
    assert "dist/preload.js" in targets

    result, code = patcher.apply_patch(root)
    assert code == 0, result
    assert result["ok"] is True and result["action"] == "patched"
    assert result["patched"] is True and result["up_to_date"] is True
    backup = Path(result["backup_path"])
    assert backup.is_file() and backup.read_bytes() == original
    assert backup.name != asar.name + ".advisor.bak"

    patched = asar.read_bytes()
    assert patched != original
    patched_header, patched_base = patcher.parse_asar(patched)
    patched_nodes = patcher._walk_entries(patched_header)
    assert set(patched_nodes) == set(original_nodes)

    packed_after = packed_entry_bytes(patched)
    assert set(packed_after) == set(original_packed)
    for path, content in original_packed.items():
        if path not in targets:
            assert packed_after[path] == content, path
        else:
            kind = patcher._patch_kind_for_path(path)
            if kind == "js":
                prefix = content if content.endswith(b"\n") else content + b"\n"
                assert packed_after[path] == prefix + patcher._js_patch_block() + b"\n"
            else:
                assert patcher._marker_present(packed_after[path], kind)

    # Real HUD/model patch bytes (any existing preload content) are preserved.
    preload_original = original_packed["dist/preload.js"]
    assert len(preload_original) > 1000
    assert packed_after["dist/preload.js"].startswith(
        preload_original if preload_original.endswith(b"\n") else preload_original + b"\n"
    )

    # Non-file metadata stays intact and integrity hashes match all entries.
    for path, node in original_nodes.items():
        assert patched_nodes[path].get("unpacked") == node.get("unpacked"), path
        assert patched_nodes[path].get("link") == node.get("link"), path
    for path, node in patched_nodes.items():
        if node.get("unpacked") or node.get("link") is not None:
            continue
        content = packed_after[path]
        assert int(node.get("size", 0)) == len(content), path
        assert patched_base + int(node["offset"]) + int(node["size"]) <= len(patched), path
        if "integrity" in node:
            assert node["integrity"]["hash"] == hashlib.sha256(content).hexdigest(), path

    status, status_code = patcher.check_status(root, require_patched=True)
    assert status_code == 0, status
    assert status["patched"] is True and status["up_to_date"] is True

    restored, restore_code = patcher.restore_patch(root)
    assert restore_code == 0, restored
    assert restored["action"] == "restored" and restored["ok"] is True
    assert asar.read_bytes() == original
    assert backup.is_file() and backup.read_bytes() == original


def test_updated_build_with_modelpatch_bundle_patch_and_stale_backup_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Updated 2.41.x builds bundle modelPatch/HUD IIFEs inside dist/preload.js."""
    isolate_env(monkeypatch, tmp_path)
    root = tmp_path / "updated_build"
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)

    updated_preload = (
        b"// existing vendor preload (updated modelPatch/HUD bundle)\n"
        b"(function () {\n"
        b"  /* DEEPSEEK-HUD-PATCH:START */\n"
        b"  var __agyModules = { index: function () {} };\n"
        b"  var __agyCache = {};\n"
        b"  function __agyRequire(id) { return __agyCache[id] || __agyModules[id](); }\n"
        b"  /* DEEPSEEK-HUD-PATCH:END */\n"
        b"  __agyRequire('index');\n"
        b"})();\n"
    )
    model_patch_files = {
        "dist/modelPatch/customPreload.js": b"// updated customPreload\n",
        "dist/modelPatch/hub/httpRoutes.js": b"// updated hub routes\n",
        "dist/modelPatch/proxy.js": b"// updated proxy\n",
        "dist/main.js": b"// main process\n",
    }
    original = build_asar(
        {"dist/preload.js": updated_preload, **model_patch_files},
        version="2.41.1",
    )
    asar.write_bytes(original)
    legacy_backup = asar.with_name(asar.name + ".advisor.bak")
    legacy_backup.write_bytes(b"stale-backup-from-older-build")

    result, code = patcher.apply_patch(root)
    assert code == 0, result
    assert result["ok"] is True and result["action"] == "patched"
    assert result["antigravity_version"] == "2.41.1"
    assert result["patched"] is True and result["up_to_date"] is True
    assert result["entries"]["dist/preload.js"]["size"] == (
        len(updated_preload) + len(patcher._js_patch_block()) + 1
    )

    # A fresh keyed backup is written for this pristine build; the stale legacy
    # backup from an older build is ignored and never used for restore.
    backup = expected_backup(asar, version="2.41.1", pristine=original)
    assert backup.is_file() and backup.read_bytes() == original
    assert legacy_backup.read_bytes() == b"stale-backup-from-older-build"
    patched_entries = packed_entry_bytes(asar.read_bytes())
    assert patched_entries["dist/preload.js"] == (
        updated_preload + patcher._js_patch_block() + b"\n"
    )
    assert patched_entries["dist/preload.js"].count(
        patcher.JS_START_MARKER.encode("utf-8")
    ) == 1
    for path, content in model_patch_files.items():
        assert patched_entries[path] == content

    status, status_code = patcher.check_status(root, require_patched=True)
    assert status_code == 0, status
    assert status["patched"] is True and status["up_to_date"] is True

    restored, restore_code = patcher.restore_patch(root)
    assert restore_code == 0, restored
    assert restored["ok"] is True and restored["action"] == "restored"
    assert asar.read_bytes() == original
    assert backup.read_bytes() == original


# ---------------------------------------------------------------------------
# Antigravity 2.42.0 WCV preload + auxiliary *Preload.js siblings
# ---------------------------------------------------------------------------


def test_asar_patch_antigravity_2_42_0_wcv_and_auxiliary_preloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.42.0 ships WCV helpers in dist/preload.js plus many *Preload.js siblings.

    Only the main preload is an overlay target; every auxiliary preload must
    stay byte-identical across apply / idempotent re-apply / restore.
    """
    isolate_env(monkeypatch, tmp_path)
    root = tmp_path / "antigravity_2420"
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)

    wcv_preload = (
        b"// Antigravity 2.42.0 preload\n"
        b"const WCV_THREE_LAYER_STACK_ARG = '--enable-wcv-three-layer-stack';\n"
        b"function isBareBrowserHoleAtDip(dip) { return dip.x === 0 && dip.y === 0; }\n"
        b"function installWcvThreeLayerHoleReporter() { return true; }\n"
        b"if (!isRemoteWindow) { installWcvThreeLayerHoleReporter(); }\n"
        b"console.log('2.42.0 preload tail');\n"
    )
    auxiliary = {
        "dist/catcherPreload.js": b"// catcher preload\nconsole.log('catcher');\n",
        "dist/mcpAppViewPreload.js": b"// mcp app view preload\nconsole.log('mcp');\n",
        "dist/webviewPromptPreload.js": b"// webview prompt preload\nconsole.log('prompt');\n",
        "dist/scriptJailPreload.js": b"// script jail preload\nconsole.log('jail');\n",
        "dist/browserStream/capturePreload.js": b"// capture preload\nconsole.log('capture');\n",
        "dist/ideInstall/wizardPreload.js": b"// wizard preload\nconsole.log('wizard');\n",
        "dist/remote/sshPromptPreload.js": b"// ssh prompt preload\nconsole.log('ssh');\n",
    }
    files = {"dist/preload.js": wcv_preload, **auxiliary}
    original = build_asar(files, version="2.42.0")
    asar.write_bytes(original)
    backup = expected_backup(asar, version="2.42.0", pristine=original)

    before = packed_entry_bytes(original)
    assert set(before) == set(files) | {"package.json"}

    result, code = patcher.apply_patch(root)
    assert code == 0, result
    assert result["ok"] is True and result["action"] == "patched"
    assert result["antigravity_version"] == "2.42.0"
    assert result["mode"] == "asar"

    patched = asar.read_bytes()
    after = packed_entry_bytes(patched)
    assert backup.read_bytes() == original

    # Only dist/preload.js changed; the 2.42.0 WCV body is preserved verbatim.
    prefix = wcv_preload if wcv_preload.endswith(b"\n") else wcv_preload + b"\n"
    assert after["dist/preload.js"] == prefix + patcher._js_patch_block() + b"\n"
    for marker in (
        b"WCV_THREE_LAYER_STACK_ARG",
        b"isBareBrowserHoleAtDip",
        b"installWcvThreeLayerHoleReporter",
        b"if (!isRemoteWindow) { installWcvThreeLayerHoleReporter(); }",
    ):
        assert marker in after["dist/preload.js"], marker

    changed = {path for path in before if after[path] != before[path]}
    assert changed == {"dist/preload.js"}, changed
    for path, content in auxiliary.items():
        assert after[path] == content, path
        assert b"AG-ADVISOR-OVERLAY" not in after[path]

    # Second apply is idempotent and leaves the archive untouched.
    result2, code2 = patcher.apply_patch(root)
    assert code2 == 0 and result2["action"] == "already_patched"
    assert asar.read_bytes() == patched

    # Restore revives the byte-identical 2.42.0 archive.
    restored, code3 = patcher.restore_patch(root)
    assert code3 == 0, restored
    assert restored["ok"] is True and restored["action"] == "restored"
    assert asar.read_bytes() == original


def test_shared_app_patch_lock_blocks_live_owner_and_reclaims_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root, asar, original = make_asar_install(tmp_path)
    lock = asar.with_name(patcher.APP_PATCH_LOCK_NAME)

    # A live owner (e.g. Subjects of Queengravity deploying) blocks the patch.
    lock.write_text(
        json.dumps(
            {"tool": "subjects-of-queengravity", "pid": os.getpid(), "token": "other", "created": 0}
        ),
        encoding="utf-8",
    )
    blocked, code = patcher.apply_patch(root, lock_timeout=0.2)
    assert code == 1
    assert blocked["ok"] is False
    assert blocked["action"] == "locked"
    assert "shared app patch lock busy" in blocked["error"]
    assert asar.read_bytes() == original

    # An abandoned lock is reclaimed after the stale window, then released cleanly.
    old = time.time() - patcher.APP_PATCH_LOCK_STALE_SECONDS - 5
    os.utime(lock, (old, old))
    applied, code = patcher.apply_patch(root, lock_timeout=2.0)
    assert code == 0, applied
    assert applied["ok"] is True and applied["action"] == "patched"
    assert applied["patched"] is True and applied["up_to_date"] is True
    assert not lock.exists()

    patched = asar.read_bytes()
    assert patcher._js_patch_block() in patched
    restored, code = patcher.restore_patch(root, lock_timeout=2.0)
    assert code == 0, restored
    assert restored["ok"] is True
    assert asar.read_bytes() == original
    assert not lock.exists()


def test_invalid_preload_javascript_is_rejected_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root, asar, original = make_asar_install(tmp_path, preload=b"function ( { broken javascript\n")
    backups_before = sorted(path.name for path in asar.parent.glob("*.advisor.bak"))
    result, code = patcher.apply_patch(root)
    assert code == 1
    assert result["ok"] is False
    assert "syntax validation failed" in str(result.get("error", "")).lower()
    assert asar.read_bytes() == original
    assert sorted(path.name for path in asar.parent.glob("*.advisor.bak")) == backups_before


def test_rebuilt_archive_validation_rejects_changes_to_untouched_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_env(monkeypatch, tmp_path)
    root, _asar, _original = make_asar_install(tmp_path)
    info = patcher._inspect(root)
    internal = info["_internal"]
    raw = internal["raw"]
    header = internal["header"]
    data_base = internal["data_base"]
    entries = patcher._walk_entries(header)
    node = entries["dist/preload.js"]
    offset = data_base + int(node["offset"])
    old_data = raw[offset : offset + int(node.get("size", 0))]
    replacements = {"dist/preload.js": patcher._render_patched_bytes(old_data, "js")}
    new_raw, _touched = patcher._rebuild_asar(raw, header, data_base, replacements)
    # The rebuilt bytes are valid and the caller's header was not mutated.
    patcher._verify_rebuilt_asar(raw, header, data_base, new_raw, replacements)
    # Flipping one byte in an unrelated packed entry must be caught before write.
    new_header, new_data_base = patcher.parse_asar(new_raw)
    other = patcher._walk_entries(new_header)["dist/other.js"]
    other_offset = new_data_base + int(other["offset"])
    corrupted = bytearray(new_raw)
    corrupted[other_offset] ^= 0xFF
    with pytest.raises(patcher.PatchError, match="mismatch"):
        patcher._verify_rebuilt_asar(raw, header, data_base, bytes(corrupted), replacements)
