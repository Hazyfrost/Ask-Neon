from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import advisor_autostart as auto
from scripts import install_antigravity_plugin as iplugin
from scripts import register_autostart_task as rtask

ROOT = Path(__file__).resolve().parent.parent


def test_install_plugin_copies_absolute_hook_and_mcp(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "gemini-advisor"
    global_mcp = tmp_path / "mcp_config.json"
    global_mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    result = iplugin.install_plugin(
        target=target,
        repo_root=ROOT,
        config_path=ROOT / "config.json",
        mcp_config_path=global_mcp,
        python_exe=Path(sys.executable),
        dry_run=False,
    )
    assert result["ok"] is True
    assert result["mcp_config"]["included"] is True
    assert (target / "plugin.json").is_file()
    assert (target / "skills" / "ask-neon" / "SKILL.md").is_file()
    assert (target / "skills" / "gemini-advisor" / "SKILL.md").is_file()
    hooks = json.loads((target / "hooks.json").read_text(encoding="utf-8"))
    command = hooks["gemini-advisor-autostart"]["SessionStart"][0]["command"]
    assert "advisor_autostart.py" in command
    assert "--hook" in command
    assert str((ROOT / "config.json").resolve()) in command
    mcp = json.loads((target / "mcp_config.json").read_text(encoding="utf-8"))
    advisor = mcp["mcpServers"]["advisor"]
    assert advisor["env"]["PYTHONPATH"] == str(ROOT.resolve())
    assert Path(advisor["command"]).is_absolute()
    marker = json.loads((target / iplugin.MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["repo_root"] == str(ROOT.resolve())
    assert marker["mcp_config"]["included"] is True


def test_install_plugin_skips_duplicate_global_mcp_and_remove(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "gemini-advisor"
    global_mcp = tmp_path / "mcp_config.json"
    global_mcp.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "gemini-advisor": {
                        "command": sys.executable,
                        "args": [str(ROOT / "mcp_bridge" / "server.py")],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    result = iplugin.install_plugin(
        target=target,
        repo_root=ROOT,
        config_path=ROOT / "config.json",
        mcp_config_path=global_mcp,
        python_exe=Path(sys.executable),
        dry_run=False,
    )
    assert result["mcp_config"]["included"] is False
    assert "gemini-advisor" in result["mcp_config"]["reason"]
    assert not (target / "mcp_config.json").exists()
    removed = iplugin.remove_plugin(target=target)
    assert removed["action"] == "removed"
    assert not target.exists()
    absent = iplugin.remove_plugin(target=target)
    assert absent["action"] == "absent"


def test_install_plugin_refuses_unmanaged_target(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "gemini-advisor"
    target.mkdir(parents=True)
    (target / "plugin.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not managed"):
        iplugin.install_plugin(
            target=target,
            repo_root=ROOT,
            config_path=ROOT / "config.json",
            mcp_config_path=tmp_path / "missing.json",
            dry_run=True,
        )
    with pytest.raises(RuntimeError, match="marker missing"):
        iplugin.remove_plugin(target=target)


def test_register_autostart_task_xml() -> None:
    xml_text = rtask.build_task_xml(
        task_name="AgAdvisor-AutoStart",
        config_path=ROOT / "config.json",
        runtime_path=Path.home() / ".ag-advisor" / "runtime.json",
        python_executable=Path(sys.executable),
        interval_seconds=4.0,
        self_heal_minutes=15,
    )
    root = ET.fromstring(xml_text)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find("t:Triggers/t:LogonTrigger", ns) is not None
    assert root.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", ns).text == "PT15M"
    assert root.find("t:Settings/t:ExecutionTimeLimit", ns).text == "PT0S"
    assert root.find("t:Settings/t:MultipleInstancesPolicy", ns).text == "IgnoreNew"
    assert root.find("t:Settings/t:RestartOnFailure/t:Count", ns).text == "3"
    assert root.find("t:Settings/t:Hidden", ns).text == "true"
    args = root.find("t:Actions/t:Exec/t:Arguments", ns).text or ""
    assert "--guardian" in args
    assert "--config" in args
    assert "--runtime" in args
    assert "--interval 4" in args


def test_instance_lock_single_instance_and_state(tmp_path: Path) -> None:
    lock_path = tmp_path / "guardian.lock"
    first = auto.InstanceLock(lock_path)
    second = auto.InstanceLock(lock_path)
    assert first.acquire() is True
    try:
        assert second.acquire() is False
    finally:
        first.release()
    try:
        assert second.acquire() is True
    finally:
        second.release()

    state_path = tmp_path / auto.STATE_NAME
    auto.write_state(state_path, {"guardian_pid": 12345, "x": "ok"})
    data = auto.read_state(state_path)
    assert data["guardian_pid"] == 12345
    assert data["x"] == "ok"
    assert "updated_at" in data
    assert auto.guardian_alive(tmp_path / "runtime.json") is None


def test_is_orb_cmdline() -> None:
    assert auto.is_orb_cmdline(["pythonw.exe", "-m", "ui.app", "--runtime", "r.json"])
    assert auto.is_orb_cmdline([r"C:\Python\python.exe", r"C:\repo\ui\app.py"])
    assert not auto.is_orb_cmdline(["pythonw.exe", r"C:\repo\scripts\advisor_autostart.py", "--guardian"])
    assert not auto.is_orb_cmdline(["python.exe", "-m", "pytest"])
    assert not auto.is_orb_cmdline([])


def test_reconcile_once_spawns_daemon_and_honors_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"local_port": 29999}), encoding="utf-8")
    runtime = tmp_path / "runtime.json"
    spawned: list[int] = []

    monkeypatch.setattr(auto, "check_daemon_health", lambda port, timeout=1.0: False)
    monkeypatch.setattr(auto, "spawn_daemon_launcher", lambda c, r: spawned.append(1) or 777)

    attempts: dict[str, float] = {}
    res1 = auto.reconcile_once(config_path=config, runtime_path=runtime, log=lambda _m: None, attempts=attempts, now=100.0)
    assert res1["daemon_spawned"] is True
    assert res1["daemon_online"] is False
    assert spawned == [1]
    res2 = auto.reconcile_once(config_path=config, runtime_path=runtime, log=lambda _m: None, attempts=attempts, now=101.0)
    assert res2["daemon_spawned"] is False
    assert spawned == [1]
    assert attempts["daemon"] == 100.0


def test_reconcile_once_never_spawns_legacy_orb_and_terminates_strays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"local_port": 29999}), encoding="utf-8")
    runtime = tmp_path / "runtime.json"
    runtime.write_text("{}", encoding="utf-8")
    assert not hasattr(auto, "spawn_orb")

    terminated: list[int] = []
    monkeypatch.setattr(auto, "check_daemon_health", lambda port, timeout=1.0: True)
    monkeypatch.setattr(auto, "fetch_overlay_connected", lambda r, timeout=1.0: False)
    monkeypatch.setattr(auto, "is_antigravity_running", lambda: True)
    monkeypatch.setattr(auto, "find_orb_processes", lambda: [{"pid": 4242}])
    monkeypatch.setattr(auto, "terminate_process", lambda pid: terminated.append(pid) or True)
    attempts: dict[str, float] = {}
    res = auto.reconcile_once(config_path=config, runtime_path=runtime, log=lambda _m: None, attempts=attempts, now=50.0)
    assert res["orb_spawned"] is False
    assert res["orb_running"] is True
    assert res["legacy_orb_stopped"] is True
    assert res["orb_stopped_for_overlay"] is False
    assert terminated == [4242]
    state = auto.read_state(tmp_path / auto.STATE_NAME)
    assert "orb_pid" not in state
    assert "orb_create_time" not in state

    state_path = tmp_path / auto.STATE_NAME
    auto.write_state(state_path, {"orb_pid": 5555, "orb_create_time": 1.5})
    monkeypatch.setattr(auto, "fetch_overlay_connected", lambda r, timeout=1.0: True)
    monkeypatch.setattr(auto, "find_orb_processes", lambda: [])
    monkeypatch.setattr(auto, "is_same_process", lambda pid, ct=None: pid == 5555)
    res2 = auto.reconcile_once(config_path=config, runtime_path=runtime, log=lambda _m: None, attempts=attempts, now=60.0)
    assert terminated[-1] == 5555
    assert res2["orb_stopped_for_overlay"] is True
    assert res2["legacy_orb_stopped"] is True
    state2 = auto.read_state(state_path)
    assert "orb_pid" not in state2
    assert "orb_create_time" not in state2


def test_build_guardian_command_contains_paths(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    runtime = tmp_path / "runtime.json"
    cmd = auto.build_guardian_command(
        config_path=config,
        runtime_path=runtime,
        interval=3.5,
        python_exe=Path(sys.executable),
    )
    assert "--guardian" in cmd
    assert str(config.resolve()) in cmd
    assert str(runtime) in cmd
    assert "--interval" in cmd and "3.5" in cmd
    assert cmd[0] == str(Path(sys.executable))
