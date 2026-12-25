from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKENS = PROJECT_ROOT / "ui" / "shared" / "design_tokens.css"
MAIN_JSX = PROJECT_ROOT / "ui" / "overlay" / "src" / "main.jsx"
PACKAGE_JSON = PROJECT_ROOT / "ui" / "overlay" / "package.json"
BUNDLE = PROJECT_ROOT / "daemon" / "static" / "overlay" / "bundle.js"
SHELL_CSS = PROJECT_ROOT / "browser_bridge" / "shell_focus.css"
CONTENT_JS = PROJECT_ROOT / "browser_bridge" / "content.js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def test_shared_design_tokens_contract() -> None:
    css = _read(TOKENS)
    assert '[data-theme="v2"]' in css
    assert '[data-theme="v2"][data-glass="off"]' in css
    assert "color-scheme: light;" in css

    # Three-level gray-white surfaces + opaque fallback solids.
    for i in (1, 2, 3):
        assert f"--ag-surface-{i}:" in css
        assert f"--ag-surface-{i}-solid:" in css
    assert "--ag-surface-hover:" in css
    assert "--ag-surface-inset:" in css

    # 1px hairline borders, radii scale, type scale.
    assert "--ag-border-hairline: 1px solid var(--ag-border-color);" in css
    assert "--ag-border-hairline-strong: 1px solid var(--ag-border-color-strong);" in css
    for token in ("panel", "card", "control", "menu", "pill"):
        assert f"--ag-radius-{token}:" in css
    for token in ("xs", "sm", "md", "base", "lg"):
        assert f"--ag-type-{token}:" in css
    assert "--ag-leading-tight:" in css and "--ag-leading-normal:" in css

    # Semantic status lamp palette.
    for token in ("idle", "pending", "reading", "ok", "warn", "blocked", "danger", "offline"):
        assert f"--ag-status-{token}:" in css

    # Frosted glass tokens + opaque off fallback.
    assert "--ag-glass-filter:" in css and "blur(" in css
    assert "--ag-glass-blur:" in css
    off_block = css.split('[data-theme="v2"][data-glass="off"]', 1)[1]
    assert "--ag-surface-1: #f4f6fa;" in off_block
    assert "--ag-surface-2: #fcfdff;" in off_block
    assert "--ag-surface-3: #e9edf3;" in off_block
    assert "--ag-glass-filter: none;" in off_block

    # Motion is limited to transform/opacity at 120-160ms + reduced motion.
    assert "--ag-motion-fast: 120ms;" in css
    assert "--ag-motion-base: 140ms;" in css
    assert "--ag-motion-slow: 160ms;" in css
    motion_line = [ln for ln in css.splitlines() if ln.strip().startswith("--ag-motion:")][0]
    assert "transform" in motion_line and "opacity" in motion_line
    assert "@media (prefers-reduced-motion: reduce)" in css


def test_design_tokens_synced_to_shell_focus_and_overlay() -> None:
    tokens = _norm(_read(TOKENS))
    shell_css = _norm(_read(SHELL_CSS))
    begin = "/* ===== BEGIN shared ui/shared/design_tokens.css (v2, keep in sync) ===== */"
    end = "/* ===== END shared ui/shared/design_tokens.css ===== */"
    assert begin in shell_css and end in shell_css
    synced_block = shell_css.split(begin, 1)[1].split(end, 1)[0].strip()
    assert synced_block == tokens, "shell_focus.css shared design_tokens block drifted from ui/shared/design_tokens.css"

    main_jsx = _read(MAIN_JSX)
    assert 'import designTokensCss from "../../shared/design_tokens.css";' in main_jsx
    assert "` + designTokensCss + `" in main_jsx
    pkg = _read(PACKAGE_JSON)
    assert "--loader:.css=text" in pkg

    bundle = _read(BUNDLE)
    for marker in (
        '[data-theme="v2"]',
        '[data-theme="v2"][data-glass="off"]',
        "--ag-surface-1",
        "--ag-surface-2",
        "--ag-surface-3",
        "--ag-status-idle",
        "--ag-radius-panel",
        "--ag-type-base",
        "--ag-motion-fast",
        "prefers-reduced-motion",
        "data-theme",
        "data-glass",
    ):
        assert marker in bundle, f"overlay bundle missing {marker!r}"


def test_overlay_v2_root_glass_and_legacy_fallback() -> None:
    src = _read(MAIN_JSX)
    # Root attribute contract + defaults.
    assert 'className="ag-root" data-theme={designTheme} data-glass={glassMode}' in src
    assert 'raw === "v2" || raw === "legacy" || raw === "light"' in src
    assert 'if (raw === "on" || raw === "off") return raw;' in src
    assert 'return "v2";' in src
    assert 'return "on";' in src
    assert "毛玻璃效果：" in src and "不透明降级" in src
    assert "界面外观：" in src and "旧版外观" in src
    assert "(prefers-reduced-transparency: reduce)" in src

    # Legacy fallback styles stay intact alongside v2.
    assert '.ag-root[data-theme="light"]' in src
    assert 'color-scheme: dark;' in src
    assert ".ag-root[data-theme=\"v2\"]" in src
    assert '.ag-root[data-theme="v2"][data-glass="on"]' in src
    assert '.ag-root[data-theme="v2"][data-glass="off"]' in src
    assert "backdrop-filter: none;" in src
    assert "@media (prefers-reduced-motion: reduce)" in src

    # Surfaces, menu/context menu, status lamps, bubbles/composer unified with tokens.
    v2_start = src.index("/* ===== R5 v2 gray-white frosted glass overrides ===== */")
    v2 = src[v2_start:]
    off_v2 = v2.split('.ag-root[data-theme="v2"][data-glass="off"] {', 1)[1].split('}', 1)[0]
    for opaque_var in (
        "--ag-panel-bg: var(--ag-surface-1-solid);",
        "--ag-bubble-gemini-bg: var(--ag-surface-2-solid);",
        "--ag-bubble-user-bg: #e4eeff;",
        "--ag-bubble-ag-bg: #fff7e0;",
        "--ag-bubble-thinking-bg: #f5f3ff;",
        "--ag-bubble-shadow-bg: #fef9c3;",
        "--ag-action-bg: #fffbeb;",
    ):
        assert opaque_var in off_v2, opaque_var
    assert "background: radial-gradient(circle at 32% 28%, #ffffff, #e5ebf3 58%, #cbd5e1);" in v2
    for sel in (
        ".ag-root[data-theme=\"v2\"] .panel",
        ".ag-root[data-theme=\"v2\"] .panel-header",
        ".ag-root[data-theme=\"v2\"] .menu",
        ".ag-root[data-theme=\"v2\"] .ctx-menu",
        ".ag-root[data-theme=\"v2\"] .overlay-select-list",
        ".ag-root[data-theme=\"v2\"] .orb",
        ".ag-root[data-theme=\"v2\"] .orb-dot",
        ".ag-root[data-theme=\"v2\"] .panel-lamp",
        ".ag-root[data-theme=\"v2\"] .bubble",
        ".ag-root[data-theme=\"v2\"] .composer-row",
        ".ag-root[data-theme=\"v2\"] .toast",
    ):
        assert sel in v2, f"missing v2 selector {sel!r}"
    for token in (
        "var(--ag-surface-1)",
        "var(--ag-surface-2)",
        "var(--ag-surface-3)",
        "var(--ag-border-hairline)",
        "var(--ag-status-idle)",
        "var(--ag-status-ok)",
        "var(--ag-status-blocked)",
        "var(--ag-status-danger)",
        "var(--ag-radius-panel)",
        "var(--ag-radius-card)",
        "var(--ag-radius-control)",
        "var(--ag-type-base)",
        "var(--ag-glass-filter)",
    ):
        assert token in v2, f"v2 overlay CSS missing token {token!r}"

    # R2/R4/R6 markers preserved for existing behavior.
    for marker in (
        "USE_CUSTOM_SELECT",
        "role=\"combobox\"",
        "overlay-select-list",
        ".orb.dragging",
        "transition: none",
        "will-change: transform",
        "translate3d",
        "safe_auto",
        "full_auto",
        "toggle_paused_writes",
        "kill_switch",
        "handoff_state_changed",
    ):
        assert marker in src, f"overlay missing regression marker {marker!r}"


def test_overlay_motion_limited_to_transform_opacity_120_160ms() -> None:
    src = _read(MAIN_JSX)
    durations_ms: list[int] = []
    for match in re.finditer(r"transition\s*:\s*([^;\n]+);", src):
        value = match.group(1).strip()
        if value.startswith("none"):
            continue
        assert "background" not in value and "border" not in value and "box-shadow" not in value, value
        parts: list[str] = []
        depth = 0
        current = ""
        for ch in value:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(current.strip())
                current = ""
            else:
                current += ch
        if current.strip():
            parts.append(current.strip())
        for part in parts:
            prop = part.split()[0]
            assert prop in ("transform", "opacity"), f"disallowed transition property: {value!r}"
        for m in re.finditer(r"(\d+(?:\.\d+)?)ms", value):
            durations_ms.append(int(float(m.group(1))))
    assert durations_ms, "expected explicit ms transition durations in overlay CSS"
    assert all(120 <= d <= 160 for d in durations_ms), durations_ms
    assert "--ag-motion-fast: 120ms;" in _read(TOKENS)
    assert "--ag-motion-slow: 160ms;" in _read(TOKENS)


def test_shell_focus_v2_pwa_surfaces_and_legacy_fallback() -> None:
    css = _read(SHELL_CSS)
    # Legacy fallback rules remain.
    assert 'html[data-ag-shell="minimal"][data-ag-skin="dark"]' in css
    assert 'html[data-ag-shell="focused"][data-ag-skin="light"]' in css
    assert "background-color: #12151c !important;" in css
    assert "background-color: #ffffff !important;" in css

    # V2 gray-white glass shell rules.
    for token in (
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] user-query .query-content",
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] model-response .response-content",
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] model-thoughts",
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] pre",
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] rich-textarea",
        "html[data-theme=\"v2\"][data-glass=\"off\"][data-ag-shell=\"focused\"] model-response .response-content",
        "html[data-theme=\"v2\"][data-ag-shell=\"focused\"] ::-webkit-scrollbar",
        "@media (prefers-reduced-motion: reduce)",
    ):
        assert token in css, f"shell_focus.css missing {token!r}"
    for token in (
        "var(--ag-surface-1-solid)",
        "var(--ag-surface-2)",
        "var(--ag-surface-3)",
        "var(--ag-border-hairline)",
        "var(--ag-radius-card)",
        "var(--ag-type-base)",
        "var(--ag-glass-filter-sm)",
        "backdrop-filter: none !important;",
    ):
        assert token in css, f"shell_focus.css v2 missing {token!r}"


def test_content_js_toolbar_menu_status_lamps_v2() -> None:
    src = _read(CONTENT_JS)
    # Shadow toolbar CSS region contains v2 rules while keeping legacy styles as fallback.
    css_start = src.index("var SHELL_TOOLBAR_CSS = `")
    css_end = src.index("`;", css_start)
    toolbar_css = src[css_start:css_end]
    assert "background:#111827" in toolbar_css  # legacy fallback kept
    for marker in (
        ':host([data-theme="v2"])',
        ':host([data-theme="v2"][data-glass="on"]) .ag-bar',
        ':host([data-theme="v2"][data-glass="off"]) .ag-bar',
        '.ag-bar',
        '.ag-menu',
        '.ag-dot',
        '.ag-light',
        '.ag-card',
        '.ag-btn',
        '.ag-notice-slot',
        "var(--ag-surface-1",
        "var(--ag-surface-2",
        "var(--ag-surface-3",
        "var(--ag-status-ok",
        "var(--ag-status-warn",
        "var(--ag-status-danger",
        "var(--ag-status-offline",
        "var(--ag-border-hairline",
        "backdrop-filter:none",
        "prefers-reduced-motion:reduce",
        "transition-property:transform,opacity",
        "var(--ag-motion-base,140ms)",
    ):
        assert marker in toolbar_css, f"toolbar CSS missing {marker!r}"

    # Root + shadow host attribute sync and fallback cleanup.
    assert 'root.setAttribute("data-theme", "v2");' in src
    assert 'root.setAttribute("data-glass", shellGlass);' in src
    assert 'shellToolbarHost.dataset.theme = "v2";' in src
    assert "shellToolbarHost.dataset.glass = shellGlass;" in src
    assert 'root.removeAttribute("data-theme");' in src
    assert 'root.removeAttribute("data-glass");' in src
    assert 'shellSkin !== "none" && shellSkin !== "full"' in src
    assert "function shellResolveGlass()" in src
    assert 'action === "toggle_glass"' in src
    assert 'ag-advisor-glass-v2' in src
    assert 'addItem("毛玻璃："' in src
    assert 'agShellGlass' in src


def test_overlay_host_wcv_surface_attributes_synced() -> None:
    # Antigravity 2.42.0 installWcvThreeLayerHoleReporter uses a MutationObserver on
    # document.documentElement (childList/subtree/attributes). Mutations inside the
    # closed ShadowRoot of #ag-advisor-root are invisible to that observer, so the
    # overlay mirrors interactivity/surface state onto the host element as light-DOM
    # data attributes for the reporter to notice.
    src = _read(MAIN_JSX)
    assert "agOverlayInteractive" in src
    assert "agOverlaySurfaceRev" in src
    assert 'document.getElementById("ag-advisor-root")' in src
    assert "host.dataset.agOverlayInteractive" in src
    assert "host.dataset.agOverlaySurfaceRev" in src

    bundle = _read(BUNDLE)
    assert "agOverlayInteractive" in bundle, "overlay bundle missing agOverlayInteractive (WCV hole reporter)"
    assert "agOverlaySurfaceRev" in bundle, "overlay bundle missing agOverlaySurfaceRev (WCV hole reporter)"
