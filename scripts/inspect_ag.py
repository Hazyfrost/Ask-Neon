#!/usr/bin/env python3
"""
Phase 0 只读环境探测脚本（严禁修改任何 Antigravity 或系统文件）
运行方式：python scripts/inspect_ag.py
输出文件：./ag_env_report.json
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def run_cmd(cmd: list[str], timeout: int = 5) -> dict[str, Any]:
    exe = shutil.which(cmd[0])
    if not exe:
        return {"found": False, "command": cmd[0]}
    try:
        proc = subprocess.run(
            [exe, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return {
            "found": True,
            "path": exe,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip()[:500],
            "stderr": proc.stderr.strip()[:500],
        }
    except Exception as exc:
        return {"found": True, "path": exe, "error": str(exc)}


def safe_json_keys(file_path: Path) -> dict[str, Any]:
    """仅读取 JSON 顶层键名与结构概要，绝不导出密钥或聊天正文。"""
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        if isinstance(data, dict):
            return {
                "readable": True,
                "type": "object",
                "top_level_keys": sorted(list(data.keys()))[:50],
                "size_bytes": file_path.stat().st_size,
            }
        if isinstance(data, list):
            sample_keys = (
                sorted(list(data[0].keys()))[:30]
                if data and isinstance(data[0], dict)
                else []
            )
            return {
                "readable": True,
                "type": "array",
                "length": len(data),
                "first_item_keys": sample_keys,
                "size_bytes": file_path.stat().st_size,
            }
        return {"readable": True, "type": type(data).__name__}
    except Exception as exc:
        return {"readable": False, "error": str(exc)}


def inspect_dir_shallow(dir_path: Path, limit: int = 25) -> dict[str, Any]:
    if not dir_path.exists():
        return {"exists": False, "path": str(dir_path)}
    entries = []
    try:
        items = sorted(
            dir_path.iterdir(),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        for p in items[:limit]:
            try:
                st = p.stat()
                entries.append(
                    {
                        "name": p.name,
                        "is_dir": p.is_dir(),
                        "size_bytes": st.st_size if p.is_file() else None,
                        "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    }
                )
            except OSError:
                entries.append({"name": p.name, "error": "stat_failed"})
        return {
            "exists": True,
            "path": str(dir_path),
            "total_entries": len(items),
            "recent_entries": entries,
        }
    except Exception as exc:
        return {"exists": True, "path": str(dir_path), "error": str(exc)}


def check_python_packages(names: list[str]) -> dict[str, str]:
    import importlib.metadata

    result: dict[str, str] = {}
    for name in names:
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            result[name] = "NOT_INSTALLED"
    return result


def find_antigravity_candidates() -> dict[str, Any]:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
    roaming_app = Path(os.environ.get("APPDATA", home / "AppData/Roaming"))

    try:
        from daemon import ag_host_adapter as host
    except ImportError:
        host = None

    install_candidates = [
        local_app / "Programs" / "Antigravity",
        Path("C:/Program Files/Antigravity"),
        local_app / "Antigravity",
    ]
    data_candidates = [
        home / ".gemini",
        home / ".gemini" / "antigravity",
        home / ".gemini" / "config",
        home / ".antigravity",
        roaming_app / "Antigravity",
        roaming_app / "Antigravity" / "User",
        local_app / "Antigravity",
    ]

    found_installs = []
    for base in install_candidates:
        if base.exists():
            asar_path = base / "resources" / "app.asar"
            app_dir = base / "resources" / "app"
            pkg_json = app_dir / "package.json"

            # Layout resolution via the read-only adapter, with inline fallback.
            targets = None
            if host is not None:
                try:
                    targets = host.locate_install_targets(base)
                except Exception:
                    targets = None
            if targets is None:
                asar_exists = asar_path.is_file()
                targets = {
                    "mode": "asar" if asar_exists else ("directory" if app_dir.is_dir() else "unknown"),
                    "asar_path": asar_path if asar_exists else None,
                    "app_dir": app_dir if app_dir.is_dir() else None,
                }
            resolved_asar = targets.get("asar_path") or asar_path
            mode = targets.get("mode") or "unknown"
            asar_exists = asar_path.is_file()

            # App version from package metadata (authoritative for packed installs).
            version = None
            if host is not None:
                try:
                    version = host.read_antigravity_version(base, resolved_asar)
                except Exception:
                    version = None
            if version is None:
                try:
                    from scripts.patch_ag_workbench import _read_antigravity_version

                    version = _read_antigravity_version(base, resolved_asar)
                except Exception:
                    version = None
            if version is None and pkg_json.exists():
                try:
                    version = json.loads(
                        pkg_json.read_text(encoding="utf-8", errors="replace")
                    ).get("version")
                except Exception:
                    version = "PARSE_ERROR"

            # Runtime version comes from <base>/version, never from package.json.
            runtime_version = None
            if host is not None:
                try:
                    runtime_version = host.read_runtime_version(base)
                except Exception:
                    runtime_version = None
            if runtime_version is None:
                try:
                    version_file = base / "version"
                    if version_file.is_file():
                        for line in version_file.read_text(
                            encoding="utf-8", errors="replace"
                        ).splitlines():
                            if line.strip():
                                runtime_version = line.strip()
                                break
                except Exception:
                    runtime_version = None

            fuses = {"found": False, "asar_integrity_enabled": None, "only_load_from_asar": None}
            if host is not None:
                try:
                    raw_fuses = host.inspect_electron_fuses(base)
                    fuses = {
                        "found": bool(raw_fuses.get("found")),
                        "asar_integrity_enabled": raw_fuses.get(
                            "asar_integrity_enabled",
                            raw_fuses.get("embedded_asar_integrity_enabled"),
                        ),
                        "only_load_from_asar": raw_fuses.get(
                            "only_load_from_asar",
                            raw_fuses.get("only_load_from_asar_enabled"),
                        ),
                    }
                except Exception:
                    pass
            found_installs.append(
                {
                    "path": str(base),
                    "version": version,
                    "mode": mode,
                    "asar_exists": asar_exists,
                    "runtime_version": runtime_version,
                    "user_writable": os.access(base, os.W_OK),
                    "electron_fuses": fuses,
                }
            )

    data_dirs = [inspect_dir_shallow(p) for p in data_candidates if p.exists()]

    # 查找常见 MCP / Hooks / 会话配置文件（只抽键名，不抽值）
    config_files_report = []
    config_patterns = None
    if host is not None:
        try:
            config_patterns = host.config_paths(home)
        except Exception:
            config_patterns = None
    if not config_patterns:
        config_patterns = [
            home / ".gemini" / "config" / "mcp_config.json",
            home / ".gemini" / "config" / "hooks.json",
            home / ".gemini" / "config" / "config.json",
            home / ".gemini" / "antigravity" / "mcp_config.json",
            home / ".gemini" / "settings.json",
            roaming_app / "Antigravity" / "User" / "settings.json",
        ]
    for cfg in config_patterns:
        if cfg.exists():
            config_files_report.append({"path": str(cfg), **safe_json_keys(cfg)})

    # 探测可能的会话/brain 目录中是否存在父子/fork 元数据键
    session_meta_hints = []
    for root in [home / ".gemini" / "antigravity" / "brain", home / ".gemini" / "antigravity" / "conversations"]:
        if root.exists():
            info = inspect_dir_shallow(root, limit=10)
            sample_meta = []
            for child in list(root.iterdir())[:5]:
                if child.is_dir():
                    for jf in list(child.glob("*.json"))[:3]:
                        sample_meta.append({"file": str(jf), **safe_json_keys(jf)})
            info["sample_json_schemas"] = sample_meta
            session_meta_hints.append(info)

    return {
        "cli_agy": run_cmd(["agy", "--version"]),
        "cli_antigravity": run_cmd(["antigravity", "--version"]),
        "install_dirs": found_installs,
        "data_dirs": data_dirs,
        "detected_configs": config_files_report,
        "session_storage_hints": session_meta_hints,
    }


def main() -> int:
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "os": {
            "platform": platform.platform(),
            "python_version": sys.version,
            "python_executable": sys.executable,
        },
        "python_packages": check_python_packages(
            ["fastapi", "uvicorn", "pydantic", "httpx", "mcp", "PySide6", "websockets", "pytest"]
        ),
        "tools": {
            "git": run_cmd(["git", "--version"]),
            "tailscale": run_cmd(["tailscale", "version"]),
            "tailscale_funnel_status": run_cmd(["tailscale", "funnel", "status"]),
            "cloudflared": run_cmd(["cloudflared", "--version"]),
        },
        "antigravity": find_antigravity_candidates(),
        "manual_checklist_required": [
            "1. 打开 https://gemini.google.com -> Settings -> Activity，确认 Keep Activity 已开启",
            "2. 打开 Settings -> Connected Apps，确认底部有 Custom apps / Add a custom app 入口",
            "3. 核对上面 tailscale 或 cloudflared 至少有一个可用且已登录",
            "4. 运行 python scripts/poc_transparent_orb.py 实测悬浮球穿透、不抢焦点与窗口跟随",
        ],
    }

    out_path = Path("ag_env_report.json")
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[OK] 只读探测完成，报告已写入: {out_path.resolve()}")
    print("\n--- 关键摘要 ---")
    print("Python 依赖:", json.dumps(report["python_packages"], ensure_ascii=False))
    print("Tailscale 可用:", report["tools"]["tailscale"]["found"])
    print("Cloudflared 可用:", report["tools"]["cloudflared"]["found"])
    print("检测到 AG 安装目录数:", len(report["antigravity"]["install_dirs"]))
    print("检测到 AG 配置文件:", [c["path"] for c in report["antigravity"]["detected_configs"]])
    print("检测到会话目录线索数:", len(report["antigravity"]["session_storage_hints"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
