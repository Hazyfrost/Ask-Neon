"""R22 consult model policy: highest available reasoning model + highest thinking.

Pure helpers shared by the daemon, tests, and UI projection. The browser
content script mirrors the same normalization rules so the pre-send gate is
fail-closed even when the page currently shows a lower model (e.g. Helium).
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

KNOWN_MODELS = {
    "helium": "Helium",
    "hydrogen": "Hydrogen",  # deprecated, retained only as legacy fallback
    "neon": "Neon",
    "carbon": "Carbon",
}
BASELINE_MODELS = {"auto", "helium", "neon", "carbon"}
# Models considered legacy fallbacks; Hydrogen is deprecated but still accepted
# when a page/account exposes it and nothing higher is available.
PREFERRED_FALLBACKS = ("Neon", "Carbon", "Helium", "Hydrogen")
THINKING_FALLBACKS = ("High", "Medium", "Low")

NON_MODEL_TOKENS = {
    "thinking",
    "thinking level",
    "thinking strength",
    "low",
    "medium",
    "high",
    "off",
    "on",
    "send",
    "attach",
    "attachment",
    "upload",
    "microphone",
    "camera",
    "settings",
    "help",
    "search",
    "copy",
    "share",
    "speed",
    "fast",
    "everyday",
    "everyday help",
}
GENERIC_PREFIX_RE = re.compile(r"^(?:everyday\s+help|everyday|help|advanced|pro|plus|gemini)\s+", re.IGNORECASE)
MODEL_PICKER_NOISE_RE = re.compile(
    r"\b(?:open|mode|model|picker|currently|current|selected|select|thinking|level|strength)\b",
    re.IGNORECASE,
)


def _clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_model_name(value: object) -> str:
    """Normalize a raw webpage label into a stable model name.

    Examples: "Everyday help Helium" -> "Helium"; "currently Auto" -> "Auto".
    Non-model control labels (Thinking, Send, ...) return "".
    """
    text = _clean(value)
    if not text:
        return ""
    text = re.sub(
        r"^(?:(?:currently|current|open|selected|select|mode|model|picker|gemini)\s+)+",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    low = text.lower().strip(" -:：|,")
    if low in NON_MODEL_TOKENS:
        return ""
    if re.match(r"^(auto|自动)(?:\b|$)", low):
        return "Auto"
    if re.fullmatch(r"thinking\s*(?:level|strength)?", low):
        return ""
    m = re.search(r"\b(helium|hydrogen|neon|carbon)\b", low)
    if m:
        return KNOWN_MODELS[m.group(1)]
    # Unknown model label: strip generic prefixes / thinking words and reject
    # labels that are obviously not models (speed/ambiguous controls).
    cleaned = GENERIC_PREFIX_RE.sub("", text)
    cleaned = re.sub(r"\b(low|medium|high)\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:：|,")
    if not cleaned or cleaned.lower() in NON_MODEL_TOKENS:
        return ""
    if len(cleaned) > 60:
        cleaned = cleaned[:60].strip()
    return cleaned


# Backwards-compatible alias used by older scratch/tests.
normalize_model = normalize_model_name


def normalize_thinking_level(value: object) -> str:
    text = _clean(value)
    if not text:
        return ""
    m = re.search(r"\b(low|medium|high)\b", text, re.IGNORECASE)
    if m:
        return m.group(1).capitalize()
    if re.search(r"\b(on)\b", text, re.IGNORECASE):
        return "On"
    if re.search(r"\b(off)\b", text, re.IGNORECASE):
        return "Off"
    return text[:40]


normalize_thinking = normalize_thinking_level


def model_candidates(ui: Mapping[str, Any] | None, *, include_current: bool = True) -> list[str]:
    src = ui if isinstance(ui, Mapping) else {}
    raw_values: list[Any] = list(src.get("models") or [])
    if include_current and src.get("model"):
        raw_values.append(src.get("model"))
    out: list[str] = []
    for raw in raw_values:
        name = normalize_model_name(raw)
        if not name or name.lower() == "auto" or name.lower() in NON_MODEL_TOKENS:
            continue
        if name not in out:
            out.append(name)
    return out


def thinking_candidates(ui: Mapping[str, Any] | None) -> list[str]:
    src = ui if isinstance(ui, Mapping) else {}
    raw_values = list(src.get("thinking_options") or []) + [src.get("thinking")]
    out: list[str] = []
    for raw in raw_values:
        name = normalize_thinking_level(raw)
        if not name or re.fullmatch(r"thinking(?:\s+level|\s+strength)?", name, re.IGNORECASE):
            continue
        if name not in out:
            out.append(name)
    return out


def _resolve_overrides(
    explicit_tokens: Mapping[str, Any] | None,
    preferred: str | None,
    config_override: str | None,
    env: Mapping[str, str] | None,
) -> tuple[str, str]:
    """Return (raw_override, source) with env > config > explicit call > prefs.

    Requirement precedence: environment variable/config `AG_CONSULT_MODEL`
    explicitly specified takes priority.  A user's explicit UI selection stored
    in prefs is also honored when env/config are unset.
    """
    if preferred and str(preferred).strip():
        return str(preferred).strip(), "explicit_preference"
    if config_override and str(config_override).strip():
        return str(config_override).strip(), "config_override"
    env_map = os.environ if env is None else env
    env_val = str(env_map.get("AG_CONSULT_MODEL") or "").strip()
    if env_val:
        return env_val, "env_override"
    tokens = explicit_tokens if isinstance(explicit_tokens, Mapping) else {}
    pref_val = str(tokens.get("preferred_model") or tokens.get("consult_model_preference") or "").strip()
    if pref_val:
        return pref_val, "preferences_override"
    return "", ""


def select_consult_model(
    ui: Mapping[str, Any] | None,
    *,
    preferred: str | None = None,
    preferred_source: str | None = None,
    config_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Choose target model + thinking deterministically.

    Returns candidate list, target values, reason and auto-promotion fields.
    Never invents availability: an explicit override is only honored when the
    page exposes it (or before discovery when candidates are empty).
    """
    src = ui if isinstance(ui, Mapping) else {}
    names = model_candidates(src)
    raw_override, override_source = _resolve_overrides(
        {"preferred_model": preferred if preferred_source != "ui" else None},
        preferred if preferred_source != "ui" else None,
        config_override,
        env,
    )
    # UI explicit selection is handled below with precedence after env/config.
    ui_pref = normalize_model_name(preferred) if preferred and preferred_source == "ui" else ""
    env_map = os.environ if env is None else env
    env_override = str(env_map.get("AG_CONSULT_MODEL") or "").strip()
    cfg_override = str(config_override or "").strip()
    if env_override:
        raw_override, override_source = env_override, "env_override"
    elif cfg_override:
        raw_override, override_source = cfg_override, "config_override"
    elif ui_pref:
        raw_override, override_source = ui_pref, "explicit_preference"

    override_norm = normalize_model_name(raw_override) if raw_override else ""
    override_available = False
    if override_norm:
        if not names or any(n.lower() == override_norm.lower() for n in names) or override_norm.lower() == "auto":
            # Auto is an explicit choice only if explicitly set; otherwise it is
            # never promoted as the highest reasoning model.
            if override_norm.lower() != "auto" or override_source in ("env_override", "config_override", "explicit_preference"):
                override_available = True

    new_models = [n for n in names if n.lower() not in BASELINE_MODELS]
    auto_new_model = False
    model_auto_promoted = False
    if override_available:
        target_model, reason = override_norm, override_source
    elif new_models:
        target_model, reason = new_models[0], "auto_new_model"
        auto_new_model = True
        model_auto_promoted = True
    else:
        target_model = ""
        reason = "default_fallback"
        for cand in names:
            if cand.lower() not in BASELINE_MODELS:
                target_model, reason = cand, "auto_new_model"
                auto_new_model = True
                model_auto_promoted = True
                break
        if not target_model:
            for want in PREFERRED_FALLBACKS:
                for cand in names:
                    if cand.lower() == want.lower():
                        target_model, reason = cand, f"priority_{want.lower()}"
                        break
                if target_model:
                    break
        if not target_model and names:
            target_model, reason = names[-1], "fallback_last_candidate"
        if not target_model:
            target_model, reason = "Neon", "default_fallback"

    thinks = thinking_candidates(src)
    target_thinking = ""
    thinking_reason = "default_high"
    for want in THINKING_FALLBACKS:
        for opt in thinks:
            if opt.lower() == want.lower():
                target_thinking, thinking_reason = opt, f"priority_{want.lower()}"
                break
        if target_thinking:
            break
    if not target_thinking:
        target_thinking = "High"
    return {
        "target_model": target_model,
        "target_thinking": target_thinking,
        "model_reason": reason,
        "thinking_reason": thinking_reason,
        "auto_new_model": auto_new_model,
        "model_auto_promoted": model_auto_promoted,
        "override_requested": raw_override or None,
        "override_source": override_source or None,
        "override_available": override_available,
        "candidate_models": names,
        "candidate_thinking": thinks,
        "baseline_models": ["Auto", "Helium", "Neon", "Carbon"],
        "current_model": normalize_model_name(src.get("model")),
        "current_thinking": normalize_thinking_level(src.get("thinking")),
    }


def choose_target_model(
    ui: Mapping[str, Any] | None,
    preferred: str | None = None,
    *,
    config_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, list[str]]:
    """Compatibility wrapper returning (target_model, reason, candidates)."""
    selection = select_consult_model(
        ui,
        preferred=preferred,
        preferred_source="explicit" if preferred else None,
        config_override=config_override,
        env=env,
    )
    return selection["target_model"], selection["model_reason"], selection["candidate_models"]


def choose_target_thinking(ui: Mapping[str, Any] | None) -> tuple[str, list[str]]:
    selection = select_consult_model(ui)
    return selection["target_thinking"], selection["candidate_thinking"]


def build_model_policy(
    ui: Mapping[str, Any] | None,
    *,
    config: Any = None,
    explicit_model: str | None = None,
    explicit_thinking: str | None = None,
) -> dict[str, Any]:
    """Build the policy payload attached to dispatch/push commands."""
    cfg_override = getattr(config, "consult_model_override", None) if config is not None else None
    strict = getattr(config, "consult_strict_model_enforce", True) if config is not None else True
    env_model = os.environ.get("AG_CONSULT_MODEL")
    selection = select_consult_model(
        ui,
        preferred=explicit_model,
        preferred_source="ui" if explicit_model else None,
        config_override=cfg_override,
    )
    target_thinking = normalize_thinking_level(explicit_thinking) if explicit_thinking else ""
    # Thinking is always raised to the highest available level unless an
    # explicit non-empty preference exists (R22 defaults to Highest).
    if not target_thinking:
        target_thinking = selection["target_thinking"]
    policy = dict(selection)
    policy.update(
        {
            "target_model": selection["target_model"],
            "target_thinking": target_thinking,
            "strict": bool(strict),
            "env_override_present": bool(str(env_model or "").strip()),
            "config_override": normalize_model_name(cfg_override) if cfg_override else None,
        }
    )
    return policy


# Compatibility aliases for any scripts importing the old scratch names.
KNOWN = KNOWN_MODELS
BASELINE = BASELINE_MODELS
NON_MODEL_RE = re.compile(
    r"^(?:thinking(?:\s+level|\s+strength)?|low|medium|high|off|on|send|attach|upload|microphone|camera)$",
    re.IGNORECASE,
)


def _ui_matches_model(actual: object, wanted: str) -> bool:
    a = normalize_model_name(actual)
    w = normalize_model_name(wanted)
    return bool(a and w and a.lower() == w.lower())


def enforce_policy_matches(state: Mapping[str, Any] | None, policy: Mapping[str, Any] | None) -> bool:
    """Return True when actual page state satisfies policy target model/thinking."""
    src = state if isinstance(state, Mapping) else {}
    pol = policy if isinstance(policy, Mapping) else {}
    tm = str(pol.get("target_model") or "").strip()
    tt = str(pol.get("target_thinking") or "").strip()
    if tm and not _ui_matches_model(src.get("model"), tm):
        return False
    if tt:
        actual_t = normalize_thinking_level(src.get("thinking"))
        if not actual_t or actual_t.lower() != normalize_thinking_level(tt).lower():
            return False
    return True
