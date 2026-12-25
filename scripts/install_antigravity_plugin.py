#!/usr/bin/env python3
"""Install the Gemini Advisor L1 plugin into Antigravity's global plugin root.

The installed copy contains plugin.json, skills/, a generated hooks.json with
absolute paths, and (only when needed) an mcp_config.json with an absolute
PYTHONPATH/Python executable.  If the user's global mcp_config.json already
exposes the same repository mcp_bridge server, mcp_config.json is omitted from
the plugin copy to avoid launching a duplicate MCP server.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCE_PLUGIN = ROOT / "plugins" / "gemini-advisor"
MARKER_NAME = ".gemini-advisor-managed.json"
HOOK_SCRIPT = ROOT / "scripts" / "advisor_autostart.py"
DEFAULT_CONFIG = ROOT / "config.json"


def _gemini_config_dir() -> Path:
    gemini_home = os.environ.get("GEMINI_HOME", "").strip()
    base = Path(gemini_home).expanduser() if gemini_home else Path.home() / ".gemini"
    return base / "config"


def default_plugin_target() -> Path:
    return _gemini_config_dir() / "plugins" / "gemini-advisor"


def _python_exe() -> Path:
    candidate = Path(sys.executable)
    if os.name == "nt" and candidate.name.lower() == "pythonw.exe":
        console = candidate.with_name("python.exe")
        if console.is_file():
            return console
    return candidate


def _hook_command(*, python_exe: Path, config_path: Path) -> str:
    return subprocess.list2cmdline(
        [
            str(python_exe),
            str(HOOK_SCRIPT.resolve()),
            "--hook",
            "--config",
            str(config_path.resolve()),
        ]
    )


def _normalize_path_text(value: str) -> str:
    return value.replace("\\", "/").lower()


def _mcp_entry_covers_repo(entry: Any, repo_root: Path) -> bool:
    if not isinstance(entry, dict):
        return False
    raw_args = entry.get("args")
    args = [str(a) for a in (raw_args if isinstance(raw_args, list) else [])]
    normalized = [_normalize_path_text(a) for a in args]
    expected = _normalize_path_text(str((repo_root / "mcp_bridge" / "server.py").resolve()))
    if expected in normalized:
        return True
    for arg in normalized:
        if arg.endswith("/mcp_bridge/server.py"):
            candidate = Path(args[normalized.index(arg)]).expanduser()
            try:
                if candidate.resolve() == (repo_root / "mcp_bridge" / "server.py").resolve():
                    return True
            except Exception:
                return True
    joined = " ".join(normalized)
    if "mcp_bridge.server" in joined or "mcp_bridge/server.py" in joined:
        return True
    return False


def find_global_mcp_coverage(repo_root: Path, mcp_config_path: Path | None = None) -> str | None:
    path = Path(mcp_config_path) if mcp_config_path else (_gemini_config_dir() / "mcp_config.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return None
    for name, entry in servers.items():
        if _mcp_entry_covers_repo(entry, repo_root):
            return str(name)
    return None


def _build_installed_mcp_config(*, python_exe: Path, repo_root: Path) -> dict[str, Any]:
    source = json.loads((SOURCE_PLUGIN / "mcp_config.json").read_text(encoding="utf-8"))
    servers = source.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    advisor = servers.get("advisor") if isinstance(servers.get("advisor"), dict) else {}
    advisor["command"] = str(python_exe)
    args = list(advisor.get("args") or ["-m", "mcp_bridge.server"])
    advisor["args"] = args
    env = dict(advisor.get("env") or {})
    env["PYTHONPATH"] = str(repo_root.resolve())
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    advisor["env"] = env
    servers["advisor"] = advisor
    source["mcpServers"] = servers
    return source


def install_plugin(
    *,
    target: Path | None = None,
    repo_root: Path = ROOT,
    config_path: Path = DEFAULT_CONFIG,
    mcp_config_path: Path | None = None,
    python_exe: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    target_dir = Path(target) if target else default_plugin_target()
    repo = Path(repo_root).resolve()
    config = Path(config_path).expanduser().resolve()
    py = Path(python_exe) if python_exe else _python_exe()
    source_dir = repo / "plugins" / "gemini-advisor"
    if not (source_dir / "plugin.json").is_file():
        raise FileNotFoundError(f"plugin source missing: {source_dir}")
    if not (repo / "scripts" / "advisor_autostart.py").is_file():
        raise FileNotFoundError("scripts/advisor_autostart.py missing in repository")
    if not config.is_file():
        raise FileNotFoundError(f"config not found: {config}")
    if target_dir.exists():
        marker = target_dir / MARKER_NAME
        if marker.is_file():
            with (target_dir / MARKER_NAME).open(encoding="utf-8") as handle:
                existing = json.load(handle)
            if Path(existing.get("repo_root", "")).resolve() != repo and not force:
                raise RuntimeError(
                    f"target belongs to another repository install: {existing.get('repo_root')}"
                )
        elif not force:
            raise RuntimeError(
                f"target already exists and is not managed by this installer: {target_dir}"
            )

    covered_by = find_global_mcp_coverage(repo, mcp_config_path)
    hook_command = _hook_command(python_exe=py, config_path=config)
    hooks_payload = {
        "gemini-advisor-autostart": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": hook_command,
                    "timeout": 5,
                }
            ]
        }
    }
    copied: list[str] = []
    if not dry_run:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=".gemini-advisor-", dir=str(target_dir.parent)))
        try:
            shutil.copy2(source_dir / "plugin.json", temp_dir / "plugin.json")
            copied.append("plugin.json")
            skills_src = source_dir / "skills"
            if skills_src.is_dir():
                shutil.copytree(skills_src, temp_dir / "skills")
                copied.append("skills/")
            hooks_json = json.dumps(hooks_payload, ensure_ascii=False, indent=2) + "\n"
            (temp_dir / "hooks.json").write_text(hooks_json, encoding="utf-8")
            copied.append("hooks.json")
            mcp_note: dict[str, Any]
            if covered_by:
                mcp_note = {
                    "included": False,
                    "reason": f"existing global mcp_config.json server '{covered_by}' covers this repository",
                }
            else:
                mcp_payload = _build_installed_mcp_config(python_exe=py, repo_root=repo)
                (temp_dir / "mcp_config.json").write_text(
                    json.dumps(mcp_payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                copied.append("mcp_config.json")
                mcp_note = {"included": True, "reason": "no matching global MCP server found"}
            marker_payload = {
                "managed_by": "scripts/install_antigravity_plugin.py",
                "repo_root": str(repo),
                "config_path": str(config),
                "plugin_root": str(target_dir),
                "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "hook_command": hook_command,
                "mcp_config": mcp_note,
            }
            (temp_dir / MARKER_NAME).write_text(
                json.dumps(marker_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            copied.append(MARKER_NAME)
            if target_dir.exists():
                if target_dir.is_symlink() or target_dir.is_file():
                    target_dir.unlink()
                else:
                    shutil.rmtree(target_dir)
            os.replace(temp_dir, target_dir)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
    else:
        copied = ["plugin.json", "skills/", "hooks.json"]
        if covered_by:
            mcp_note = {
                "included": False,
                "reason": f"existing global mcp_config.json server '{covered_by}' covers this repository",
            }
        else:
            copied.append("mcp_config.json")
            mcp_note = {"included": True, "reason": "no matching global MCP server found"}
        copied.append(MARKER_NAME)
    return {
        "ok": True,
        "action": "dry_run" if dry_run else "installed",
        "target": str(target_dir),
        "repo_root": str(repo),
        "hook_command": hook_command,
        "files": copied,
        "mcp_config": mcp_note,
        "marker": str(target_dir / MARKER_NAME),
    }


def remove_plugin(*, target: Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    target_dir = Path(target) if target else default_plugin_target()
    marker = target_dir / MARKER_NAME
    if not target_dir.exists():
        return {"ok": True, "action": "dry_run" if dry_run else "absent", "target": str(target_dir)}
    if not marker.is_file():
        raise RuntimeError(
            f"refusing to remove unmanaged plugin directory (marker missing): {target_dir}"
        )
    if not dry_run:
        if target_dir.is_symlink() or target_dir.is_file():
            target_dir.unlink()
        else:
            shutil.rmtree(target_dir)
    return {
        "ok": True,
        "action": "dry_run_remove" if dry_run else "removed",
        "target": str(target_dir),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_antigravity_plugin",
        description="Install the Gemini Advisor L1 plugin into Antigravity's global plugins directory.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true", help="Install/update the plugin copy")
    group.add_argument("--remove", action="store_true", help="Remove the managed plugin copy")
    group.add_argument("--dry-run", action="store_true", help="Show what would be installed (default)")
    parser.add_argument("--target", default=None, help="Override plugin target directory")
    parser.add_argument("--repo-root", default=str(ROOT), help="Advisor repository root")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Advisor config.json path")
    parser.add_argument("--python", default=None, help="Python executable for the plugin hook/MCP")
    parser.add_argument("--mcp-config", default=None, help="Override global mcp_config.json path for coverage check")
    parser.add_argument("--force", action="store_true", help="Replace a pre-existing unmanaged target")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.remove:
            result = remove_plugin(target=args.target, dry_run=args.dry_run)
        else:
            result = install_plugin(
                target=args.target,
                repo_root=Path(args.repo_root),
                config_path=Path(args.config),
                mcp_config_path=Path(args.mcp_config) if args.mcp_config else None,
                python_exe=Path(args.python) if args.python else None,
                force=bool(args.force),
                dry_run=not bool(args.install),
            )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
