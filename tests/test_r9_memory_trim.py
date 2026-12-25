"""R9 memory slimming tests: launch flags, config defaults, bridge/content guards."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from daemon import window_shell as ws
from daemon.config import AdvisorConfig
from daemon.window_shell import WindowShellManager, build_r7_chrome_args

ROOT = Path(__file__).resolve().parent.parent


def _cfg(**overrides):
    data = {"allowed_workspaces": ["C:/Users/Chirnelle/Projects/demo"]}
    data.update(overrides)
    return AdvisorConfig.model_validate(data)


def test_config_r9_defaults():
    cfg = _cfg()
    assert cfg.shell_gpu_mode == "lite"
    assert cfg.shell_renderer_process_limit == 2
    assert cfg.shell_disable_site_isolation is True
    assert cfg.shell_v8_heap_mb == 384
    assert cfg.shell_background_service_trim is True


def test_build_r7_chrome_args_lite_preserves_hardware_acceleration_and_trims():
    args = build_r7_chrome_args(
        exe="C:/fake/chrome.exe",
        target_url="https://gemini.google.com/app",
        profile_dir="C:/AgAdvisor/browser_profile",
        profile_mode="isolated",
        channel="chrome",
        offx=-3280,
        offy=0,
    )
    assert args[0] == "C:/fake/chrome.exe"
    assert "--user-data-dir=C:/AgAdvisor/browser_profile" in args
    assert "--app=https://gemini.google.com/app" in args
    assert "--window-size=1280,900" in args
    assert "--window-position=-3280,0" in args
    # R9 decision: lite GPU keeps hardware acceleration (never --disable-gpu)
    assert "--disable-gpu" not in args
    assert "--gpu-program-cache-size-kb=1024" in args
    assert "--disable-gpu-vsync" in args
    assert "--max-tiles-for-interest-area=64" in args
    assert "--enable-low-end-device-mode" in args
    # R7 anti-throttle + silent flags preserved
    for flag in (
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-notifications",
        "--mute-audio",
        "--hide-crash-restore-bubble",
        "--disable-session-crashed-bubble",
    ):
        assert flag in args
    features = [a for a in args if a.startswith("--disable-features=")]
    assert len(features) == 1
    names = set(features[0].split("=", 1)[1].split(","))
    for required in (
        "CalculateNativeWinOcclusion",
        "BackForwardCache",
        "SpareRendererForSitePerProcess",
        "Translate",
        "MediaRouter",
        "OptimizationHints",
        "AutofillServerCommunication",
        "InterestFeedContentSuggestions",
        "PaintHolding",
        "AudioServiceOutOfProcess",
    ):
        assert required in names
    for flag in (
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--no-pings",
        "--disable-speech-api",
        "--disable-breakpad",
        "--disable-print-preview",
        "--disable-spell-checking",
        "--disable-translate",
    ):
        assert flag in args
    assert "--renderer-process-limit=2" in args
    assert "--disable-site-isolation-trials" in args
    assert "--js-flags=--max-old-space-size=384" in args


def test_build_r7_chrome_args_gpu_modes():
    base = dict(
        exe="chrome.exe",
        target_url="https://gemini.google.com/app",
        profile_dir="C:/p",
        profile_mode="isolated",
    )
    disabled = build_r7_chrome_args(**base, gpu_mode="disabled")
    assert "--disable-gpu" in disabled
    assert "--gpu-program-cache-size-kb=1024" not in disabled
    full = build_r7_chrome_args(**base, gpu_mode="full")
    assert "--disable-gpu" not in full
    assert "--gpu-program-cache-size-kb=1024" not in full
    assert "--disable-gpu-vsync" not in full


def test_build_r7_chrome_args_non_isolated_cft_and_overrides():
    args = build_r7_chrome_args(
        exe="chrome.exe",
        target_url="https://gemini.google.com/app",
        profile_dir="C:/p",
        profile_mode="default",
        channel="cft",
        v8_heap_mb=0,
        background_service_trim=False,
    )
    assert not any(a.startswith("--user-data-dir=") for a in args)
    assert "--renderer-process-limit=2" not in args
    assert "--disable-site-isolation-trials" not in args
    assert not any(a.startswith("--js-flags=") for a in args)
    assert any(a.startswith("--disable-extensions-except=") for a in args)
    assert any(a.startswith("--load-extension=") for a in args)
    features = [a for a in args if a.startswith("--disable-features=")][0]
    assert features == "--disable-features=CalculateNativeWinOcclusion"
    assert "--disable-background-networking" not in args


def test_window_shell_manager_applies_r9_config_to_popen_args(monkeypatch, tmp_path):
    mgr = WindowShellManager(
        config=_cfg(
            shell_user_data_dir=str(tmp_path),
            shell_gpu_mode="lite",
            shell_renderer_process_limit=2,
            shell_disable_site_isolation=True,
            shell_v8_heap_mb=384,
            shell_background_service_trim=True,
        )
    )
    mgr._pwa_hwnd = 0
    hidden_calls = []
    monkeypatch.setattr(mgr, "_r7_apply_hidden", lambda hwnd: hidden_calls.append(hwnd) or {"ok": True})
    monkeypatch.setattr(mgr, "_find_existing_hidden_engine_window", lambda: 0)
    monkeypatch.setattr(mgr, "_profile_engine_pids", lambda: [])
    monkeypatch.setattr(mgr, "_r7_browser_channel", lambda: ("C:/fake/chrome.exe", "cft"))
    enum_calls = {"n": 0}

    def fake_enum():
        enum_calls["n"] += 1
        if enum_calls["n"] == 1:
            return []
        return [(555, "Chrome_WidgetWin_1", "Google Gemini")]

    monkeypatch.setattr(ws, "_enumerate_windows", fake_enum)
    monkeypatch.setattr(ws, "_window_pid", lambda hwnd: 777)
    monkeypatch.setattr(ws, "_window_rect", lambda hwnd: [0, 0, 1280, 900])
    launched = {}

    def fake_popen(args, startupinfo=None):
        launched["args"] = list(args)
        return SimpleNamespace(pid=777)

    monkeypatch.setattr(ws.subprocess, "Popen", fake_popen)
    res = mgr.ensure_background_engine("https://gemini.google.com/app")
    assert res["ok"] is True and res["launched"] is True
    args = launched["args"]
    assert "--disable-gpu" not in args
    assert "--gpu-program-cache-size-kb=1024" in args
    assert "--renderer-process-limit=2" in args
    assert "--disable-site-isolation-trials" in args
    assert "--js-flags=--max-old-space-size=384" in args
    assert f"--user-data-dir={tmp_path}" in args


def test_bridge_enforces_single_gemini_tab_contract():
    src = (ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    assert "async function enforceSingleGeminiTab(" in src
    assert 'enforceSingleGeminiTab("watchdog")' in src
    assert 'enforceSingleGeminiTab("bridge_ready")' in src
    assert "chrome.tabs.remove(tab.id)" in src
    assert "tabSessions.delete(tab.id)" in src
    assert "getPwaWindowContext()" in src


def test_content_soft_refresh_contract():
    src = (ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    assert "SOFT_REFRESH_MAX_NODES = 12000" in src
    assert "SOFT_REFRESH_MAX_NODES_MIN = 10000" in src
    assert "SOFT_REFRESH_MAX_NODES_MAX = 12000" in src
    assert "SOFT_REFRESH_IDLE_MS = 180000" in src
    assert "function monitorDomBloatAndSoftRefresh(" in src
    assert "shellDetectStreaming()" in src
    assert "location.reload()" in src
    assert "monitorDomBloatAndSoftRefresh()" in src
    assert "lastDomActivityAt = Date.now()" in src
    assert "SOFT_REFRESH_COOLDOWN_MS" in src
    assert "ag_soft_refresh_at" in src
    assert "#ag-advisor-root" in src


def test_media_guard_contract():
    ext = json.loads((ROOT / "browser_bridge" / "manifest.json").read_text(encoding="utf-8"))
    entries = [
        e
        for e in ext["content_scripts"]
        if e.get("run_at") == "document_start" and e.get("world") == "MAIN"
    ]
    assert any("media_guard.js" in (e.get("js") or []) for e in entries)
    src = (ROOT / "browser_bridge" / "media_guard.js").read_text(encoding="utf-8")
    for token in ("enumerateDevices", "getUserMedia", "getDisplayMedia", "NotAllowedError"):
        assert token in src


def test_patch_profile_preferences_blocks_media(tmp_path):
    result = ws.patch_profile_preferences(str(tmp_path))
    assert result["ok"] is True
    data = json.loads((tmp_path / "Default" / "Preferences").read_text(encoding="utf-8"))
    dcv = data["profile"]["default_content_setting_values"]
    assert dcv["media_stream_camera"] == 2
    assert dcv["media_stream_mic"] == 2
