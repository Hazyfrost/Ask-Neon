"""Tests for the L1 Gemini Advisor MCP App panel and plugin bundle."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import mcp_bridge.server as bridge_server


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "gemini-advisor"


def test_advisor_app_resource_and_tool_metadata() -> None:
    assert bridge_server.ADVISOR_APP_URI == "ui://advisor/panel.html"
    html = bridge_server.advisor_panel_html()
    assert "ui/initialize" in html
    assert "ui/notifications/initialized" in html
    assert "ui/notifications/host-context-changed" in html
    assert "ui/notifications/tool-result" in html
    assert "advisor_app_action" in html
    assert "ui/open-link" in html
    assert "textContent" in html
    assert "innerHTML" not in html

    resources = bridge_server.server._resource_manager._resources
    assert bridge_server.ADVISOR_APP_URI in resources
    resource = resources[bridge_server.ADVISOR_APP_URI]
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert resource.name == "Gemini Advisor Panel"
    assert resource.title == "Gemini Advisor"
    assert resource.meta == {"ui": {"prefersBorder": False}}

    tools = bridge_server.server._tool_manager._tools
    assert "advisor_open_panel" in tools
    assert "advisor_app_action" in tools
    open_tool = tools["advisor_open_panel"]
    assert open_tool.meta["ui"]["resourceUri"] == bridge_server.ADVISOR_APP_URI
    entrypoints = open_tool.meta["com.google.antigravity/ui"]["entrypoints"]
    assert [ep["type"] for ep in entrypoints] == ["aux_pane", "global"]
    assert entrypoints[0]["hideFloatingComposer"] is True
    assert entrypoints[0]["title"] == "Gemini Advisor"
    app_tool = tools["advisor_app_action"]
    assert app_tool.meta == {"ui": {"visibility": ["app"]}}


def test_advisor_app_html_env_override(tmp_path: Path, monkeypatch: Any) -> None:
    custom = tmp_path / "custom_panel.html"
    custom.write_text("<!doctype html><title>CUSTOM_PANEL_MARKER</title>", encoding="utf-8")
    monkeypatch.setenv("ADVISOR_APP_HTML", str(custom))
    assert "CUSTOM_PANEL_MARKER" in bridge_server.advisor_panel_html()

    monkeypatch.delenv("ADVISOR_APP_HTML", raising=False)
    assert "Gemini Advisor" in bridge_server.advisor_panel_html()


def test_advisor_app_html_self_contained_static() -> None:
    html = bridge_server.advisor_panel_html()
    # Strict MCP App CSP: no external URLs/assets; only the local console link target.
    assert "https://" not in html
    assert "http://" in html
    assert html.count("http://") == 1
    assert "http://127.0.0.1:28799" in html
    assert "eval(" not in html
    assert "document.write" not in html
    assert html.index('window.addEventListener("message"') < html.index("initialize();")


def test_advisor_open_panel_offline(monkeypatch: Any) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_safe_call(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((endpoint, payload))
        return dict(bridge_server.OFFLINE_RESPONSE)

    monkeypatch.setattr(bridge_server, "_safe_call", fake_safe_call)
    result = bridge_server.advisor_open_panel()

    assert result["ok"] is True
    assert result["daemon_online"] is False
    assert result["error"] == "ADVISOR_DAEMON_OFFLINE"
    assert result["console_url"] == "http://127.0.0.1:28799"
    assert result["status"] == {}
    assert result["sessions"] == {}
    assert result["pending_actions"] == {}
    assert len(calls) == 1
    assert calls[0] == ("advisor_control", {"action": "status", "category": "auto"})


def test_advisor_open_panel_online_snapshot(monkeypatch: Any) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_safe_call(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((endpoint, payload))
        action = payload.get("action")
        if action == "status":
            return {
                "ok": True,
                "bridge_connected": True,
                "tunnel": {"running": True, "public_url": "https://example.invalid"},
                "overlay_patch": {"state": "patched", "ag_version": "2.42.0"},
                "active_session_id": "adv-active",
                "pending_count": 2,
                "sessions_count": 3,
                "paused_writes": False,
                "workspaces": [{"path": "C:/ws", "allowed": True}],
            }
        if action == "sessions":
            return {"ok": True, "sessions": [{"advisor_session_id": "adv-active"}]}
        if action == "pending_actions":
            return {"ok": True, "actions": [], "count": 0}
        return {"ok": True}

    monkeypatch.setattr(bridge_server, "_safe_call", fake_safe_call)
    result = bridge_server.advisor_open_panel(
        workspace_path="C:/ws", advisor_session_id="adv-active"
    )

    assert result["ok"] is True
    assert result["daemon_online"] is True
    assert result["console_url"] == "http://127.0.0.1:28799"
    assert result["bridge_online"] is True
    assert result["tunnel_online"] is True
    assert result["overlay_patch_applied"] is True
    assert result["overlay_patch_status"] == "patched"
    assert result["active_session"]["active_session_id"] == "adv-active"
    assert result["workspace_whitelist"] == [{"path": "C:/ws", "allowed": True}]
    assert result["sessions"] == {"ok": True, "sessions": [{"advisor_session_id": "adv-active"}]}
    assert result["pending_actions"] == {"ok": True, "actions": [], "count": 0}
    assert [call[1]["action"] for call in calls] == ["status", "sessions", "pending_actions"]
    assert calls[1][1]["workspace_path"] == "C:/ws"
    assert calls[1][1]["advisor_session_id"] == "adv-active"
    assert calls[2][1]["workspace_path"] == "C:/ws"
    assert calls[2][1]["advisor_session_id"] == "adv-active"


def test_advisor_app_action_allowlist_and_valve_guard(monkeypatch: Any) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_safe_call(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((endpoint, payload))
        return {"ok": True, "action": payload.get("action")}

    monkeypatch.setattr(bridge_server, "_safe_call", fake_safe_call)

    denied = bridge_server.advisor_app_action(action="send_prompt", params={"text": "hi"})
    assert denied["ok"] is False
    assert denied["error"] == "APP_ACTION_NOT_ALLOWED"
    assert calls == []

    bad_params = bridge_server.advisor_app_action(action="status", params=["not-a-dict"])  # type: ignore[arg-type]
    assert bad_params["ok"] is False
    assert bad_params["error"] == "INVALID_REQUEST"

    for payload in (
        {"user_confirmed": True},
        {"auto_approved": True},
        {"conversation_authorized": True},
        {"nested": {"user_confirmed": 1}},
    ):
        blocked = bridge_server.advisor_app_action(action="status", params=payload)
        assert blocked["ok"] is False
        assert blocked["error"] == "APP_ACTION_FORBIDDEN_KEY"
    assert calls == []

    forwarded = bridge_server.advisor_app_action(
        action="status",
        params={"workspace_path": "C:/ws", "advisor_session_id": "adv-1", "limit": 5},
    )
    assert forwarded == {"ok": True, "action": "status"}
    assert calls == [
        (
            "advisor_control",
            {
                "action": "status",
                "category": "auto",
                "params": {"workspace_path": "C:/ws", "advisor_session_id": "adv-1", "limit": 5},
                "workspace_path": "C:/ws",
                "advisor_session_id": "adv-1",
            },
        )
    ]


def test_plugin_bundle_files_are_valid() -> None:
    plugin_json = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_json["name"] == "gemini-advisor"
    assert plugin_json["description"]

    mcp_config = json.loads((PLUGIN_DIR / "mcp_config.json").read_text(encoding="utf-8"))
    server_cfg = mcp_config["mcpServers"]["advisor"]
    assert server_cfg["command"] == "python"
    assert server_cfg["args"] == ["-m", "mcp_bridge.server"]
    assert "${PLUGIN_ROOT}" in server_cfg["env"]["PYTHONPATH"]

    skill = (PLUGIN_DIR / "skills" / "gemini-advisor" / "SKILL.md").read_text(encoding="utf-8")
    assert "advisor_open_panel" in skill
    assert "advisor_app_action" in skill
    assert "MCP App" in skill
    assert "C:\\Users\\" not in skill
    assert "C:/Users/" not in skill
