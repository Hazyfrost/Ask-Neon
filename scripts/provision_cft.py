#!/usr/bin/env python3
"""Idempotently provision Chrome for Testing (Stable win64) for Gemini-Advisor.

Downloads the official Chrome for Testing archive from the Chrome for Testing
JSON API, extracts it to ``<LOCALAPPDATA>/AgAdvisor/cft/chrome-win64/chrome.exe``
(or ``--dest``), verifies ``chrome.exe --version``, writes a version marker and
removes the temporary zip. Re-running with the same Stable version is a no-op.

Usage:
    python scripts/provision_cft.py
    python scripts/provision_cft.py --check
    python scripts/provision_cft.py --dest "C:/path/to/cft" --force
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CFT_VERSIONS_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
MARKER_NAME = ".cft-version.json"
MIN_ARCHIVE_BYTES = 1024 * 1024


def default_dest() -> Path:
    explicit = os.environ.get("AG_CFT_DIR", "").strip()
    if explicit:
        return Path(explicit)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "AgAdvisor" / "cft"


def resolve_download(
    channel: str = "Stable",
    platform: str = "win64",
    *,
    url: str = CFT_VERSIONS_URL,
    timeout: float = 20.0,
) -> dict[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "Gemini-Advisor-CfT-Provisioner/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    channels = payload.get("channels") or {}
    entry = channels.get(channel)
    if not isinstance(entry, dict):
        raise RuntimeError(f"CfT channel {channel!r} missing in metadata")
    version = str(entry.get("version") or "")
    downloads = entry.get("downloads") or {}
    items = downloads.get("chrome") or []
    match = next(
        (
            item
            for item in items
            if isinstance(item, dict)
            and str(item.get("platform") or "").lower() == platform.lower()
            and str(item.get("url") or "")
        ),
        None,
    )
    if not version or not match:
        raise RuntimeError(f"CfT Stable {platform} download missing in metadata")
    return {"version": version, "url": str(match["url"]), "channel": channel, "platform": platform}


def _download_file(url: str, dest_path: Path, *, timeout: float = 90.0, chunk_size: int = 1024 * 1024) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "Gemini-Advisor-CfT-Provisioner/1"})
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, "wb") as fh:
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            fh.write(chunk)
            total += len(chunk)
    return total


def verify_executable(exe: Path | str, *, timeout: float = 10.0) -> tuple[bool, str]:
    """Verify a CfT executable exists and answers ``--version``."""
    path = Path(exe)
    if not path.is_file():
        return False, "executable missing"
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # pragma: no cover - defensive
        return False, f"exec failed: {exc}"
    text = f"{proc.stdout or ''} {proc.stderr or ''}".strip()
    if proc.returncode != 0:
        return False, f"exit {proc.returncode}: {text[:200]}"
    if not text or not (any(ch.isdigit() for ch in text) or "chrome" in text.lower()):
        return False, f"unexpected --version output: {text[:200]!r}"
    return True, text


def ensure_windows_read_exec_acl(root: Path | str) -> dict[str, Any]:
    """Grant Users + ALL APPLICATION PACKAGES RX on CfT files (Windows LPAC sandbox).

    Chrome 159's LPAC sandbox cannot execute chrome.exe from a user-profile
    directory that only inherits the current user's ACE; the network service
    then crash-loops and pages stay blank. Match the ACL layout of a standard
    Program Files Chrome install.
    """
    target = Path(root)
    if os.name != "nt":
        return {"ok": True, "skipped": "non_windows"}
    if not target.exists():
        raise RuntimeError(f"ACL target missing: {target}")
    try:
        proc = subprocess.run(
            [
                "icacls",
                str(target),
                "/grant",
                "*S-1-5-32-545:(OI)(CI)(RX)",
                "*S-1-15-2-1:(OI)(CI)(RX)",
                "/T",
                "/C",
                "/Q",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        raise RuntimeError(f"failed to grant read/execute ACL for {target}: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"icacls failed ({proc.returncode}): "
            f"{(proc.stdout or '')[:200]} {(proc.stderr or '')[:200]}"
        )
    return {"ok": True, "stdout": (proc.stdout or "").strip()[:200]}


def read_marker(dest: Path) -> dict[str, Any] | None:
    path = Path(dest) / MARKER_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _find_extracted_root(staging: Path) -> Path:
    direct = staging / "chrome-win64"
    if (direct / "chrome.exe").is_file():
        return direct
    matches = [p for p in staging.rglob("chrome.exe") if p.parent.name == "chrome-win64"]
    return matches[0].parent if matches else Path()


def provision(
    dest: Path | str | None = None,
    *,
    channel: str = "Stable",
    platform: str = "win64",
    force: bool = False,
) -> dict[str, Any]:
    dest_path = Path(dest) if dest else default_dest()
    dest_path.mkdir(parents=True, exist_ok=True)
    exe = dest_path / "chrome-win64" / "chrome.exe"
    marker_path = dest_path / MARKER_NAME
    existing_marker = read_marker(dest_path)
    existing_ok = False
    existing_output = ""
    if exe.is_file():
        existing_ok, existing_output = verify_executable(exe)
    if existing_ok:
        ensure_windows_read_exec_acl(exe.parent)

    try:
        meta = resolve_download(channel=channel, platform=platform)
    except Exception as exc:
        if existing_ok:
            return {
                "ok": True,
                "status": "existing_offline",
                "version": (existing_marker or {}).get("version") or existing_output,
                "executable": str(exe),
                "verified_output": existing_output,
                "message": f"offline; using existing CfT at {exe} ({exc})",
            }
        return {
            "ok": False,
            "status": "error",
            "error": f"failed to resolve Chrome for Testing metadata: {exc}",
            "executable": str(exe),
            "manual_hint": (
                f"离线时可手动下载 Chrome for Testing win64 并解压到 {dest_path}，"
                f"确保 {exe} 存在后重试。"
            ),
        }

    version = str(meta.get("version") or "")
    url = str(meta.get("url") or "")
    zip_path = dest_path / "chrome-win64.zip.part"
    staging = dest_path / f".staging-{os.getpid()}"
    backup = dest_path / "chrome-win64.old"

    if (
        not force
        and existing_ok
        and isinstance(existing_marker, dict)
        and existing_marker.get("version") == version
        and existing_marker.get("url") == url
    ):
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "ok": True,
            "status": "up_to_date",
            "version": version,
            "executable": str(exe),
            "verified_output": existing_output,
            "marker": str(marker_path),
        }

    downloaded = 0
    try:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass
        downloaded = _download_file(url, zip_path)
        if not zip_path.is_file() or zip_path.stat().st_size < MIN_ARCHIVE_BYTES:
            raise RuntimeError(f"downloaded archive invalid ({zip_path.stat().st_size if zip_path.exists() else 0} bytes)")
        with zipfile.ZipFile(zip_path) as zf:
            names = [n.replace("\\", "/") for n in zf.namelist()]
            if not any(n.endswith("chrome-win64/chrome.exe") for n in names):
                raise RuntimeError("archive missing chrome-win64/chrome.exe")
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            zf.extractall(staging)
        new_root = _find_extracted_root(staging)
        if not new_root or not (new_root / "chrome.exe").is_file():
            raise RuntimeError("extracted chrome.exe missing")
        ok, ver_text = verify_executable(new_root / "chrome.exe")
        if not ok:
            raise RuntimeError(f"extracted chrome.exe failed verification: {ver_text}")
        ensure_windows_read_exec_acl(new_root)
        target_dir = dest_path / "chrome-win64"
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if target_dir.exists():
            try:
                os.rename(target_dir, backup)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot replace {target_dir} (is Chrome for Testing running?): {exc}"
                ) from exc
        try:
            shutil.move(str(new_root), str(target_dir))
        except Exception:
            if backup.exists() and not target_dir.exists():
                try:
                    os.rename(backup, target_dir)
                except OSError:
                    pass
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)
        zip_path.unlink(missing_ok=True)
        marker = {
            "version": version,
            "channel": channel,
            "platform": platform,
            "url": url,
            "executable": str(target_dir / "chrome.exe"),
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "verified_output": ver_text,
        }
        marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "ok": True,
            "status": "installed" if not existing_ok else "updated",
            "version": version,
            "executable": str(target_dir / "chrome.exe"),
            "downloaded_bytes": downloaded,
            "marker": str(marker_path),
            "verified_output": ver_text,
        }
    except Exception as exc:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        return {
            "ok": False,
            "status": "error",
            "error": str(exc),
            "executable": str(exe),
            "manual_hint": (
                f"可手动下载 {url or 'Chrome for Testing win64'} 并解压到 {dest_path}，"
                f"确保 {exe} 存在后重试。"
            ),
        }


def check_install(dest: Path | str | None = None) -> dict[str, Any]:
    dest_path = Path(dest) if dest else default_dest()
    exe = dest_path / "chrome-win64" / "chrome.exe"
    marker = read_marker(dest_path)
    ok, out = verify_executable(exe)
    return {
        "ok": ok,
        "status": "ok" if ok else "missing_or_invalid",
        "executable": str(exe),
        "marker": marker,
        "verified_output": out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision Chrome for Testing (Stable win64) for Gemini-Advisor")
    parser.add_argument("--dest", default="", help="Destination directory (default: %%LOCALAPPDATA%%/AgAdvisor/cft)")
    parser.add_argument("--channel", default="Stable", help="CfT channel (default: Stable)")
    parser.add_argument("--platform", default="win64", help="CfT platform (default: win64)")
    parser.add_argument("--force", action="store_true", help="Re-download even if same version is installed")
    parser.add_argument("--check", action="store_true", help="Only verify existing installation (no network)")
    args = parser.parse_args(argv)
    dest = Path(args.dest) if args.dest else default_dest()
    if args.check:
        result = check_install(dest)
    else:
        result = provision(dest, channel=args.channel, platform=args.platform, force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
