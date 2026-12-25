"""R22: consult model policy tests (highest tier + auto-promotion + fail closed)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from daemon.config import AdvisorConfig, ConfigError
from daemon.model_policy import (
    build_model_policy,
    choose_target_model,
    choose_target_thinking,
    enforce_policy_matches,
    normalize_model_name,
    normalize_thinking_level,
    select_consult_model,
)

ROOT = Path(__file__).resolve().parents[1]


def test_normalize_aliases_and_filters():
    assert normalize_model_name("Everyday help Helium") == "Helium"
    assert normalize_model_name("Everyday help Helium | currently") == "Helium"
    assert normalize_model_name("currently Auto") == "Auto"
    assert normalize_model_name("Neon") == "Neon"
    assert normalize_model_name("Carbon") == "Carbon"
    assert normalize_model_name("Thinking level") == ""
    assert normalize_model_name("Send") == ""
    assert normalize_model_name("High") == ""
    assert normalize_model_name("newmodel") == "newmodel"
    assert normalize_thinking_level("thinking strength high") == "High"
    assert normalize_thinking_level("Medium") == "Medium"


def test_page_helium_defaults_to_neon_high():
    ui = {
        "model": "Everyday help Helium",
        "models": ["Auto", "Everyday help Helium", "Neon", "Carbon", "Thinking", "Send"],
        "thinking": "Low",
        "thinking_options": ["Low", "Medium", "High"],
    }
    sel = select_consult_model(ui, env={})
    assert sel["target_model"] == "Neon"
    assert sel["target_thinking"] == "High"
    assert sel["model_reason"] == "priority_neon"
    assert sel["model_auto_promoted"] is False
    assert sel["candidate_models"] == ["Helium", "Neon", "Carbon"]


def test_new_model_auto_promoted():
    ui = {
        "model": "Neon",
        "models": ["Auto", "Helium", "Neon", "Carbon", "Quasar"],
        "thinking": "High",
        "thinking_options": ["Low", "Medium", "High"],
    }
    sel = select_consult_model(ui, env={})
    assert sel["target_model"] == "Quasar"
    assert sel["model_reason"] == "auto_new_model"
    assert sel["auto_new_model"] is True
    assert sel["model_auto_promoted"] is True


def test_override_precedence_and_fallback_chain():
    ui = {"model": "Neon", "models": ["Helium", "Neon", "Carbon"], "thinking": "High"}
    # env beats config and UI preference
    sel = select_consult_model(ui, config_override="Carbon", env={"AG_CONSULT_MODEL": "Helium"})
    assert sel["target_model"] == "Helium"
    assert sel["override_source"] == "env_override"
    # config applies when env absent
    sel = select_consult_model(ui, config_override="Carbon", env={})
    assert sel["target_model"] == "Carbon"
    assert sel["override_source"] == "config_override"
    # unavailable override falls back to Neon
    sel = select_consult_model({"models": ["Helium", "Neon", "Carbon"]}, config_override="Missing", env={})
    assert sel["target_model"] == "Neon"
    # missing Neon falls back Carbon -> Helium -> Hydrogen
    ui2 = {"models": ["Carbon", "Helium"]}
    assert choose_target_model(ui2, env={})[0] == "Carbon"
    ui3 = {"models": ["Helium"]}
    assert choose_target_model(ui3, env={})[0] == "Helium"
    ui4 = {"models": ["Hydrogen"]}
    assert choose_target_model(ui4, env={})[0] == "Hydrogen"
    assert choose_target_thinking({"thinking_options": ["Low"]})[0] == "Low"


def test_build_policy_strict_config_and_config_example():
    cfg = AdvisorConfig.model_validate({"allowed_workspaces": ["C:/temp/ws"]})
    assert cfg.consult_strict_model_enforce is True
    assert cfg.consult_model_override is None
    policy = build_model_policy(
        {"model": "Helium", "models": ["Helium", "Neon"], "thinking": "High"},
        config=cfg,
    )
    assert policy["target_model"] == "Neon"
    assert policy["strict"] is True
    assert enforce_policy_matches({"model": "Neon", "thinking": "High"}, policy) is True
    assert enforce_policy_matches({"model": "Helium", "thinking": "High"}, policy) is False

    example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    loaded = AdvisorConfig.model_validate(example)
    assert loaded.consult_strict_model_enforce is True
    assert loaded.consult_model_override is None

    bad = AdvisorConfig.model_validate({"allowed_workspaces": ["C:/temp/ws"], "consult_model_override": ""})
    assert bad.consult_model_override == ""


def test_strict_flag_honored_in_policy():
    cfg = AdvisorConfig.model_validate(
        {"allowed_workspaces": ["C:/temp/ws"], "consult_strict_model_enforce": False}
    )
    policy = build_model_policy({"model": "Helium", "models": ["Helium", "Neon"]}, config=cfg)
    assert policy["strict"] is False


def test_bridge_and_overlay_wiring_fail_closed():
    content = (ROOT / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    bg = (ROOT / "browser_bridge" / "background.js").read_text(encoding="utf-8")
    overlay = (ROOT / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")

    # Helium alias / no Hydrogen baseline dependency; new models optional; non-model filter.
    assert 'const MODE_NAMES = ["Auto", "Helium", "Neon", "Carbon"]' in content
    assert "NON_MODEL_LABEL_RE" in content
    assert "canonicalOptionModel" in content
    assert "discoverGeminiModels" in content
    assert "setGeminiModel" in content
    assert "setGeminiThinking" in content
    # Pre-send gate aborts on mismatch and returns structured error.
    assert "MODEL_ENFORCE_FAILED" in content
    assert "THINKING_ENFORCE_FAILED" in content
    assert "confirmDeadline = Date.now() + 3000" in content
    assert "model_enforce_failed" in content
    assert "model_policy" in content
    # Background forwards policy pre-dispatch and failure ack fields.
    assert "model_policy: msg.model_policy" in bg
    assert "pickModelPolicyFields(response)" in bg
    assert "err.modelFields" in bg
    # Overlay uses dynamic available_models + auto-promotion badge + failure retry.
    assert "available_models" in overlay
    assert "model-auto-promoted-badge" in overlay
    assert "model-enforce-error" in overlay
    assert "MODEL_PRESET_OPTIONS" not in overlay
    # Daemon attaches policy on dispatch and UI state projection.
    main = (ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    assert "payload[\"model_policy\"] = model_policy" in main
    assert "state[\"available_models\"]" in main
    assert "state[\"model_auto_promoted\"]" in main
    assert "def _gemini_ui_state_payload" in main
