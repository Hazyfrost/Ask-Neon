"""Static acceptance checks for Wave 1 overlay fixes (R2 custom select + R3 panel lifecycle + R4 60fps orb)."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx"
LOGIC = PROJECT_ROOT / "ui" / "overlay" / "src" / "overlay_logic.mjs"
BUNDLE = PROJECT_ROOT / "daemon" / "static" / "overlay" / "bundle.js"


def _src() -> str:
    assert SRC.exists(), f"missing source: {SRC}"
    return SRC.read_text(encoding="utf-8")


def test_custom_select_r2_markers() -> None:
    src = _src()
    logic = LOGIC.read_text(encoding="utf-8")
    assert "USE_CUSTOM_SELECT" in src and "USE_CUSTOM_SELECT" in logic
    assert 'role="combobox"' in src
    assert 'role="listbox"' in src
    assert "aria-selected" in src
    assert "aria-expanded" in src
    assert "aria-activedescendant" in src
    assert "computeSelectPlacement" in src
    assert "overlay-select-list" in src and "is-up" in src
    assert "color-scheme: dark" in src
    assert "ArrowDown" in src and "ArrowUp" in src and "Escape" in src
    assert "openDropdownId" in src


def test_panel_close_lifecycle_r3_markers() -> None:
    src = _src()
    assert "prevShellModeRef" in src
    assert "isPointerInsideRef" in src
    assert "hasFocusWithinRef" in src
    assert "canAutoCollapse" in src
    assert "canAutoCollapsePanel" in src
    assert "panelRef.current.contains(related)" in src
    assert "e.currentTarget.contains(related)" in src
    assert "prevMode !== \"pwa_shell\"" in src
    assert "prevShellModeRef.current" in src
    assert "classifyOverlayPointerDown" in src
    assert "retargetedToHost" in src
    assert "onPointerDownCapture" in src
    assert "clampMenuPosition" in src and "menuRef" in src
    # Never auto-close on shell_state_changed in overlay_proxy.
    idx = src.find('if (type === "shell_state_changed")')
    block = src[idx : idx + 700]
    assert 'mode === "pwa_shell"' in block
    assert 'mode === "overlay_proxy"' not in block
    # Session navigation must not close panel in overlay_proxy.
    sess_idx = src.find("if (sent) {")
    sess_block = src[sess_idx : sess_idx + 260]
    assert 'shellStateRef.current?.mode === "pwa_shell"' in sess_block


def test_orb_drag_r4_markers() -> None:
    src = _src()
    assert "ORB_DRAG_THRESHOLD_PX" in src
    assert "dragRef" in src
    assert "requestAnimationFrame" in src
    assert "cancelAnimationFrame" in src
    assert "translate3d" in src
    assert "applyOrbTransform" in src
    assert ".orb.dragging" in src
    assert "transition: none" in src
    assert "will-change: transform" in src
    assert "sendAnchor(next" not in src
    assert "sendAnchor(lastPos" not in src
    move_idx = src.find("const onMove = (e) => {")
    assert move_idx > 0
    move_block = src[move_idx : move_idx + 1600]
    assert "requestAnimationFrame" in move_block
    assert "setPos(" not in move_block
    assert "sendAnchor(" not in move_block
    finish_idx = src.find("const finish = (e) => {")
    finish_block = src[finish_idx : finish_idx + 1800]
    assert "sendAnchorOnce(finalPos)" in finish_block
    assert "setPos(finalPos)" in finish_block


def test_bundle_contains_wave1_ui() -> None:
    bundle = BUNDLE.read_text(encoding="utf-8")
    assert "overlay-select-btn" in bundle
    assert "overlay-select-list" in bundle
    assert "combobox" in bundle
    assert "listbox" in bundle
    assert "translate3d" in bundle
    assert "openDropdownId" in bundle or "is-open" in bundle
    assert "overlay_proxy" in bundle
    assert "onPointerDownCapture" in bundle
    assert "max-height: calc(100vh - 16px)" in bundle
