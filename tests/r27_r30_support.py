"""Shared test fixture helpers for R27-R30 (autonomy, feedback, plan graph, review)."""

from __future__ import annotations

import contextlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping

from daemon.config import AdvisorConfig
from daemon.main import AdvisorDaemon
from daemon.remote_mcp import RemoteToolService
from test_r15_loop_mvp import _free_port, _make_workspace


@contextlib.contextmanager
def daemon_env(
    tmp_path: Path,
    *,
    extra_config: Mapping[str, Any] | None = None,
    paused_writes: bool = False,
    deep_loop_enabled: bool = True,
    startup: bool = False,
) -> Iterator[SimpleNamespace]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    ws = _make_workspace(tmp_path)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg_data: dict[str, Any] = {
        "allowed_workspaces": [str(ws)],
        "db_path": str(home / "advisor.sqlite3"),
        "local_port": _free_port(),
        "remote_port": _free_port(),
        "tunnel_provider": "tailscale",
        "paused_writes": paused_writes,
        "deep_loop_enabled": deep_loop_enabled,
    }
    cfg_data.update(dict(extra_config or {}))
    cfg = AdvisorConfig.model_validate(cfg_data)
    daemon = AdvisorDaemon(cfg, home_dir=str(home))
    try:
        daemon._desktop_savepoint_root = home / "savepoints"
    except Exception:
        pass
    started = False
    try:
        if startup:
            daemon.startup()
            started = True
        resolved, wid = daemon._resolve_workspace(str(ws))
        from daemon.config import compute_hub_workspace_id

        hub_wid = compute_hub_workspace_id(resolved)
        sess = daemon.db.create_session(
            ag_session_id="ag-r27-r30", workspace_id=wid, workspace_path=str(resolved)
        )
        env = SimpleNamespace(
            daemon=daemon,
            cfg=cfg,
            home=home,
            ws=ws,
            resolved=resolved,
            workspace_id=wid,
            hub_workspace_id=hub_wid,
            adv_id=sess["advisor_session_id"],
            ag_id="ag-r27-r30",
            orch=daemon.loop_orchestrator,
            svc=RemoteToolService(daemon),
        )
        yield env
    finally:
        if started:
            try:
                daemon.shutdown()
            except Exception:
                pass
        else:
            try:
                daemon.loop_orchestrator.shutdown()
            except Exception:
                pass
            try:
                daemon.db.close()
            except Exception:
                pass


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 25.0,
    interval: float = 0.05,
    label: str = "condition",
) -> Any:
    deadline = time.monotonic() + float(timeout)
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {label}; last={last!r}")
