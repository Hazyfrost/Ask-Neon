"""Lightweight static acceptance checks for the R7 overlay UI (contract v1).

Only reads source + built bundle; no daemon/network access.
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx"
BUNDLE = PROJECT_ROOT / "daemon" / "static" / "overlay" / "bundle.js"


def _src() -> str:
    assert SRC.exists(), f"missing source: {SRC}"
    return SRC.read_text(encoding="utf-8")


def _bundle() -> str:
    assert BUNDLE.exists(), f"missing bundle: {BUNDLE}"
    return BUNDLE.read_text(encoding="utf-8")


def test_mode_decoupling_markers() -> None:
    src = _src()
    assert 'shellState.mode === "overlay_proxy"' in src
    assert "engineHealthy" in src
    assert "pwaShellHealthy" in src  # legacy retained


def test_no_auto_close_in_overlay_proxy() -> None:
    src = _src()
    idx = src.find('if (type === "shell_state_changed")')
    assert idx > 0
    block = src[idx : idx + 600]
    assert 'mode === "pwa_shell"' in block
    assert 'mode === "overlay_proxy"' not in block
    idx2 = src.find('if (type === "overlay_command_ack")')
    assert idx2 > 0
    block2 = src[idx2 : idx2 + 900]
    assert 'mode === "pwa_shell"' in block2


def test_explicit_web_window_command() -> None:
    src = _src()
    assert "shell_window_command" in src
    assert "explicit_user_action: true" in src
    for label in ("打开网页窗口", "收起网页窗口", "打开登录窗口"):
        assert label in src, label
    # R14: explicit login button on the floating orb panel/menu summons the browser.
    assert "handleOpenLoginWindow" in src
    assert 'data-action="open-login-window"' in src
    assert "登录（呼出浏览器窗口）" in src
    login_idx = src.find("const handleOpenLoginWindow = useCallback(")
    assert login_idx > 0
    login_block = src[login_idx : login_idx + 320]
    assert 'sendShellWindowCommand("show")' in login_block
    assert "已呼出浏览器窗口，请完成登录" in login_block


def test_stream_coalescing_markers() -> None:
    src = _src()
    assert "STREAM_FLUSH_MS = 60" in src
    assert "pendingStreamRef" in src
    assert "streamFlushTimerRef" in src
    assert "flushStream" in src


def test_bundle_contains_new_ui() -> None:
    bundle = _bundle()
    assert "overlay_proxy" in bundle
    assert "shell_window_command" in bundle
    assert "explicit_user_action" in bundle
    for label in ("打开网页窗口", "收起网页窗口", "登录", "登录（呼出浏览器窗口）"):
        literal = label
        escaped_lower = "".join("\\u%04x" % ord(ch) for ch in label)
        escaped_upper = "".join("\\u%04X" % ord(ch) for ch in label)
        assert (
            literal in bundle
            or escaped_lower in bundle
            or escaped_upper in bundle
        ), label
    assert "open-login-window" in bundle


def test_orb_anchor_includes_screen_origin() -> None:
    src = _src()
    assert "screen_x" in src
    assert "screen_y" in src
    assert "window.screenX" in src
    assert "window.screenY" in src
    bundle = _bundle()
    assert "screen_x" in bundle
    assert "screen_y" in bundle
