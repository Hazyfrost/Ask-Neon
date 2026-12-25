"""R11 Chrome for Testing provisioning and executable discovery tests."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from daemon import window_shell as ws
from scripts import provision_cft as cft


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_find_cft_executable_prefers_agadvisor_layout_and_checks_version(monkeypatch, tmp_path):
    local = tmp_path / "Local"
    exe = local / "AgAdvisor" / "cft" / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fake-cft")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("CHROME_FOR_TESTING_EXECUTABLE", raising=False)
    monkeypatch.setattr(ws.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ws.WindowShellManager, "_cft_executable_works", staticmethod(lambda p: True))
    assert ws.WindowShellManager._find_cft_executable() == os.path.abspath(str(exe))

    monkeypatch.setattr(ws.WindowShellManager, "_cft_executable_works", staticmethod(lambda p: False))
    assert ws.WindowShellManager._find_cft_executable() == ""


def test_cft_executable_works_runs_version_probe(monkeypatch, tmp_path):
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"fake-cft")
    seen = []

    def fake_run(args, **kwargs):
        seen.append((list(args), kwargs))
        return SimpleNamespace(returncode=0, stdout="Google Chrome for Testing 159.0.8154.112", stderr="")

    monkeypatch.setattr(ws.subprocess, "run", fake_run)
    assert ws.WindowShellManager._cft_executable_works(str(exe)) is True
    assert seen and seen[0][0][0] == str(exe) and "--version" in seen[0][0]

    monkeypatch.setattr(
        ws.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom")
    )
    assert ws.WindowShellManager._cft_executable_works(str(exe)) is False

    monkeypatch.setattr(
        ws.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    assert ws.WindowShellManager._cft_executable_works(str(exe)) is False
    assert ws.WindowShellManager._cft_executable_works(str(tmp_path / "missing.exe")) is False


def test_r7_browser_channel_auto_prefers_cft_when_installed(monkeypatch):
    mgr = object.__new__(ws.WindowShellManager)
    mgr._shell_browser_channel = "auto"
    mgr._chrome_executable = ""
    cft_path = "C:/Local/AgAdvisor/cft/chrome-win64/chrome.exe"
    monkeypatch.setattr(mgr, "detect_chrome_executable", lambda: "C:/Program Files/Google/Chrome/Application/chrome.exe")
    monkeypatch.setattr(ws.WindowShellManager, "_find_cft_executable", staticmethod(lambda: cft_path))
    monkeypatch.setattr(ws.WindowShellManager, "_find_edge_executable", staticmethod(lambda: "C:/msedge.exe"))
    assert mgr._r7_browser_channel() == (cft_path, "cft")

    monkeypatch.setattr(ws.WindowShellManager, "_find_cft_executable", staticmethod(lambda: ""))
    assert mgr._r7_browser_channel() == ("C:/Program Files/Google/Chrome/Application/chrome.exe", "chrome")


def test_provision_cft_installs_zip_and_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setattr(cft, "MIN_ARCHIVE_BYTES", 1)
    zip_bytes = _make_zip_bytes(
        {
            "chrome-win64/chrome.exe": b"fake-cft-exe" * 64,
            "chrome-win64/icudtl.dat": b"icu",
            "chrome-win64/version": b"159.0.8154.112",
        }
    )
    downloads = []

    def fake_download(url, dest_path, **kwargs):
        downloads.append((url, Path(dest_path)))
        Path(dest_path).write_bytes(zip_bytes)
        return len(zip_bytes)

    monkeypatch.setattr(
        cft,
        "resolve_download",
        lambda channel="Stable", platform="win64": {
            "version": "159.0.8154.112",
            "url": "https://example.invalid/chrome-win64.zip",
            "channel": channel,
            "platform": platform,
        },
    )
    monkeypatch.setattr(cft, "_download_file", fake_download)
    monkeypatch.setattr(
        cft,
        "verify_executable",
        lambda exe, timeout=10: (
            (True, "Google Chrome for Testing 159.0.8154.112")
            if Path(exe).is_file() and Path(exe).read_bytes().startswith(b"fake-cft-exe")
            else (False, "missing")
        ),
    )

    dest = tmp_path / "cft"
    acl_calls = []
    monkeypatch.setattr(
        cft,
        "ensure_windows_read_exec_acl",
        lambda root: acl_calls.append(Path(root)) or {"ok": True},
    )
    res = cft.provision(dest)
    assert res["ok"] is True and res["status"] == "installed"
    assert res["version"] == "159.0.8154.112"
    exe = dest / "chrome-win64" / "chrome.exe"
    assert exe.is_file() and Path(res["executable"]) == exe
    assert (dest / "chrome-win64" / "icudtl.dat").is_file()
    assert (dest / cft.MARKER_NAME).is_file()
    assert not (dest / "chrome-win64.zip.part").exists()
    assert not list(dest.glob(".staging-*"))
    assert len(downloads) == 1

    res2 = cft.provision(dest)
    assert res2["ok"] is True and res2["status"] == "up_to_date"
    assert len(downloads) == 1
    assert not (dest / "chrome-win64.zip.part").exists()

    res3 = cft.provision(dest, force=True)
    assert res3["ok"] is True and res3["status"] == "updated"
    assert len(downloads) == 2
    assert not (dest / "chrome-win64.zip.part").exists()
    assert not (dest / "chrome-win64.old").exists()
    assert any(".staging-" in str(p) for p in acl_calls)
    assert any(p == dest / "chrome-win64" for p in acl_calls)
    assert len(acl_calls) >= 3


def test_provision_cft_offline_returns_manual_hint_without_partial_files(monkeypatch, tmp_path):
    def boom(**kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(cft, "resolve_download", boom)
    dest = tmp_path / "cft"
    res = cft.provision(dest)
    assert res["ok"] is False and res["status"] == "error"
    assert "network down" in res["error"]
    assert "chrome-win64" in res["manual_hint"]
    assert not (dest / "chrome-win64.zip.part").exists()
    assert not list(dest.glob(".staging-*"))


def test_provision_cft_offline_uses_existing_install(monkeypatch, tmp_path):
    dest = tmp_path / "cft"
    exe = dest / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"existing-cft")
    (dest / cft.MARKER_NAME).write_text('{"version":"159.0.8154.112"}', encoding="utf-8")
    monkeypatch.setattr(cft, "resolve_download", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(cft, "verify_executable", lambda e, timeout=10: (True, "Google Chrome for Testing 159.0.8154.112"))
    acl_calls = []
    monkeypatch.setattr(
        cft,
        "ensure_windows_read_exec_acl",
        lambda root: acl_calls.append(Path(root)) or {"ok": True},
    )
    res = cft.provision(dest)
    assert res["ok"] is True and res["status"] == "existing_offline"
    assert res["version"] == "159.0.8154.112"
    assert acl_calls == [exe.parent]


def test_provision_cft_rejects_zip_without_chrome_exe_and_cleans_temp(monkeypatch, tmp_path):
    monkeypatch.setattr(cft, "MIN_ARCHIVE_BYTES", 1)
    bad_zip = _make_zip_bytes({"chrome-win64/readme.txt": b"no exe"})
    monkeypatch.setattr(
        cft,
        "resolve_download",
        lambda channel="Stable", platform="win64": {
            "version": "159.0.8154.112",
            "url": "https://example.invalid/bad.zip",
            "channel": channel,
            "platform": platform,
        },
    )
    monkeypatch.setattr(cft, "_download_file", lambda url, dest_path, **kw: Path(dest_path).write_bytes(bad_zip) or len(bad_zip))
    verify_calls = []
    monkeypatch.setattr(cft, "verify_executable", lambda exe, timeout=10: verify_calls.append(exe) or (True, "nope"))
    dest = tmp_path / "cft"
    res = cft.provision(dest)
    assert res["ok"] is False and "missing chrome-win64/chrome.exe" in res["error"]
    assert verify_calls == []
    assert not (dest / "chrome-win64.zip.part").exists()
    assert not list(dest.glob(".staging-*"))
    assert not (dest / "chrome-win64" / "chrome.exe").exists()


def test_check_install_reports_marker_and_verification(monkeypatch, tmp_path):
    dest = tmp_path / "cft"
    exe = dest / "chrome-win64" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    (dest / cft.MARKER_NAME).write_text('{"version":"159.0.8154.112"}', encoding="utf-8")
    monkeypatch.setattr(cft, "verify_executable", lambda e, timeout=10: (True, "Google Chrome for Testing 159.0.8154.112"))
    res = cft.check_install(dest)
    assert res["ok"] is True and res["status"] == "ok"
    assert res["marker"]["version"] == "159.0.8154.112"
    monkeypatch.setattr(cft, "verify_executable", lambda e, timeout=10: (False, "missing"))
    res2 = cft.check_install(dest)
    assert res2["ok"] is False and res2["status"] == "missing_or_invalid"


def test_ensure_windows_read_exec_acl_uses_icacls(monkeypatch, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows-only ACL helper")
    calls = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = list(cmd)
        calls["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="Successfully processed 1 files", stderr="")

    monkeypatch.setattr(cft.subprocess, "run", fake_run)
    res = cft.ensure_windows_read_exec_acl(tmp_path)
    assert res["ok"] is True
    cmd = calls["cmd"]
    assert cmd[0] == "icacls" and str(tmp_path) in cmd
    assert "*S-1-5-32-545:(OI)(CI)(RX)" in cmd
    assert "*S-1-15-2-1:(OI)(CI)(RX)" in cmd
    assert "/T" in cmd and "/Q" in cmd

    monkeypatch.setattr(
        cft.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=5, stdout="", stderr="Access is denied."),
    )
    with pytest.raises(RuntimeError, match="icacls failed"):
        cft.ensure_windows_read_exec_acl(tmp_path)
    with pytest.raises(RuntimeError, match="ACL target missing"):
        cft.ensure_windows_read_exec_acl(tmp_path / "missing")
