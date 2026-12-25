"""R46 BOSS state file shared with the PreToolUse guard hook."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_boss_state_path(env: Mapping[str, str] | None = None) -> Path:
    source = env if env is not None else os.environ
    explicit = str(source.get("AG_ADVISOR_BOSS_STATE") or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    home = str(source.get("AG_ADVISOR_HOME") or "").strip()
    if not home:
        home = os.path.join(os.path.expanduser("~"), ".ag-advisor")
    return Path(os.path.expanduser(home)) / "boss_state.json"


def build_boss_state(
    config: Any,
    *,
    collab_mode: str,
    advisor_session_id: str | None = None,
    ag_session_id: str | None = None,
    workspace_path: str | None = None,
    active_override: bool | None = None,
) -> dict[str, Any]:
    strict = bool(getattr(config, "r46_boss_strict_mode", True))
    mode = str(collab_mode or "daily")
    active = strict and mode == "gemini_lead" if active_override is None else bool(active_override)
    return {
        "version": 1,
        "active": active,
        "collab_mode": mode,
        "architecture_mode": "boss",
        "boss_strict_mode": strict,
        "allow_gemini_exception": bool(getattr(config, "r46_boss_allow_gemini_exception", False)),
        "advisor_session_id": str(advisor_session_id or ""),
        "ag_session_id": str(ag_session_id or ""),
        "workspace_path": str(workspace_path or ""),
        "updated_at": _utc_now_iso(),
        "updated_by": "ag_advisor_daemon",
    }


def write_boss_state(payload: Mapping[str, Any], path: str | os.PathLike[str] | None = None) -> Path:
    target = Path(path).expanduser() if path is not None else default_boss_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def read_boss_state(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    target = Path(path).expanduser() if path is not None else default_boss_state_path()
    try:
        if not target.is_file():
            return {}
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def sync_boss_state(
    config: Any,
    *,
    collab_mode: str,
    advisor_session_id: str | None = None,
    ag_session_id: str | None = None,
    workspace_path: str | None = None,
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    payload = build_boss_state(
        config,
        collab_mode=collab_mode,
        advisor_session_id=advisor_session_id,
        ag_session_id=ag_session_id,
        workspace_path=workspace_path,
    )
    write_boss_state(payload, path=path)
    return payload
