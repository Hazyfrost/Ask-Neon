"""Strict Pydantic configuration and workspace whitelist enforcement."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from daemon.path_policy import is_secret_dir


DEFAULT_GEM_URL_PLACEHOLDER = "【粘贴你的固定 Gem 链接】"
GEMINI_APP_PREFIX = "https://gemini.google.com/"


class ConfigError(ValueError):
    """Raised when the advisor configuration is missing or invalid."""


class WorkspaceNotAllowedError(PermissionError):
    """Raised when a workspace or path escapes the configured whitelist."""


def normalize_workspace_path(path: str | os.PathLike[str]) -> str:
    """Expand and resolve a workspace path without requiring it to exist."""

    raw = str(path).strip()
    if not raw or "\x00" in raw:
        raise ValueError("workspace path is empty or contains a NUL byte")
    expanded = os.path.expanduser(raw)
    absolute = os.path.abspath(expanded)
    return os.path.realpath(absolute)


def compute_workspace_id(workspace_path: str | os.PathLike[str]) -> str:
    """Deterministic workspace id: sha256(realpath.lower())[:16]."""

    resolved = normalize_workspace_path(workspace_path)
    normalized = os.path.normcase(resolved)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def compute_hub_workspace_id(workspace_path: str | os.PathLike[str]) -> str:
    """Hub-compatible workspace id: 'ws_' + sha256(realpath case-preserving)[:12].

    This is the reference implementation: the Hub's computeWorkspaceId
    (Queengravity src/hub/bridges/advisorSnapshot.ts) mirrors it with the same
    realpath canonicalization, so Gemini-lead scope, BossFacts and manager-queue
    keys agree across the daemon/Hub boundary. Change both sides together.
    """

    resolved = normalize_workspace_path(workspace_path)
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    return f"ws_{digest}"


def is_path_within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """Return True only if realpath(path) is inside realpath(root)."""

    try:
        p = os.path.normcase(
            os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
        )
        r = os.path.normcase(
            os.path.realpath(os.path.abspath(os.path.expanduser(str(root))))
        )
        return os.path.commonpath([p, r]) == r
    except (ValueError, OSError):
        return False


class RedactorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    nonce_bytes: int = Field(default=16, ge=16, le=64)


class GitContextConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_total_diff_lines: int = Field(default=800, ge=1, le=800)
    max_single_file_tokens: int = Field(default=3000, ge=1, le=3000)
    hunk_context_lines: int = Field(default=15, ge=0, le=50)


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_entry_chars: int = Field(default=600, ge=1, le=600)


class ShellPromptMacroConfig(BaseModel):
    """A user-defined prompt macro exposed to the PWA shell."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    label: str
    template: str
    attach_diff: bool = False


class AdvisorConfig(BaseModel):
    """Strict top-level daemon configuration (config.json)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    allowed_workspaces: list[str] = Field(min_length=1)
    # Extra origins allowed to act as an Advisor UI; see daemon/origin_guard.py.
    trusted_extension_ids: list[str] = Field(default_factory=list, max_length=16)
    trusted_overlay_exe_dirs: list[str] = Field(default_factory=list, max_length=16)
    db_path: str = "~/.ag-advisor/advisor.sqlite3"
    local_port: int = Field(default=28799, ge=1, le=65535)
    remote_port: int = Field(default=28800, ge=1, le=65535)
    tunnel_provider: Literal["tailscale", "cloudflared"] = "tailscale"
    default_gem_url: str = ""
    tunnel_idle_timeout_minutes: int = Field(default=30, ge=0)
    tunnel_keep_alive_while_antigravity_running: bool = False
    tunnel_antigravity_grace_seconds: int = Field(default=30, ge=0, le=600)
    auto_start_tunnel_on_push: bool = False
    ephemeral_chat_mode: bool = True
    paused_writes: bool = False
    auto_submit_mode: Literal[
        "off", "safe_auto", "full_auto", "auto", "key_only", "paused"
    ] = "safe_auto"
    auto_handoff_debounce_ms: int = Field(default=1500, ge=10, le=10000)
    auto_handoff_cooldown_seconds: float = Field(default=5.0, ge=0.0, le=300.0)
    auto_handoff_max_diff_lines: int = Field(default=600, ge=1, le=10000)
    auto_handoff_max_auto_rounds: int = Field(default=2, ge=1, le=50)
    auto_handoff_max_retries: int = Field(default=3, ge=1, le=20)
    auto_handoff_retry_backoff_ms: int = Field(default=500, ge=10, le=10000)
    auto_handoff_cache_ttl_seconds: int = Field(default=120, ge=1, le=3600)
    log_ttl_days: int = Field(default=3, ge=1, le=365)
    max_read_lines: int = Field(default=300, ge=1, le=300)
    deep_loop_enabled: bool = True
    deep_loop_mode_b_enabled: bool = False
    deep_loop_workspace_strategy: Literal["inplace_savepoint", "shadow_copy"] = "inplace_savepoint"
    deep_loop_shadow_root: str = "%LOCALAPPDATA%\\AgAdvisor\\shadows"
    deep_loop_shadow_max_files: int = Field(default=10000, ge=1, le=2000000)
    deep_loop_shadow_max_mb: int = Field(default=100, ge=1, le=102400)
    deep_loop_shadow_conflict_policy: Literal["reject", "git_merge_file_clean_only"] = "reject"
    deep_loop_shadow_retention_days: int = Field(default=7, ge=0, le=3650)
    deep_loop_mode_b_runners: dict[str, Any] = Field(default_factory=dict)
    deep_loop_mode_b_timeout_s: int = Field(default=240, ge=1, le=3600)
    deep_loop_mode_b_max_output_bytes: int = Field(default=65536, ge=1024, le=10485760)
    deep_loop_l3_flaky_rerun_once: bool = True
    deep_loop_l3_missing_test_tolerance: int = Field(default=0, ge=0, le=100000)
    deep_loop_max_escalations_per_phase: int = Field(default=2, ge=0, le=100)
    deep_loop_tier1_probe_enabled: bool = False
    deep_loop_tier1_probe_timeout_s: int = Field(default=15, ge=1, le=300)
    deep_loop_auto_mode_a_enabled: bool = False
    deep_loop_auto_mode_a_max_consecutive: int = Field(default=2, ge=0, le=100)
    deep_loop_auto_mode_a_max_files: int = Field(default=3, ge=1, le=1000)
    deep_loop_auto_mode_a_max_lines: int = Field(default=80, ge=1, le=100000)
    deep_loop_blind_review_high_risk: bool = False
    deep_loop_blind_review_mode: Literal["warn_only", "require"] = "warn_only"
    deep_loop_gc_enabled: bool = True
    deep_loop_gc_dry_run_default: bool = True
    deep_loop_gc_savepoint_keep: int = Field(default=5, ge=0, le=10000)
    deep_loop_gc_retention_days: int = Field(default=7, ge=0, le=3650)
    deep_loop_gc_shadow_max_total_mb: int = Field(default=1024, ge=1, le=1048576)
    r31_decision_points_enabled: bool = False
    r21_pre_gate_enabled: bool = False
    r21_batching_enabled: bool = False
    r21_compact_output_enabled: bool = False
    r21_shadow_measure_only: bool = False
    r21_input_slim_enabled: bool = False
    r21_pull_files_enabled: bool = False
    r21_ledger_enabled: bool = False
    r21_phase_session_rotate_enabled: bool = False
    dialog_shell_mode: Literal["overlay_proxy", "pwa_shell", "embedded_legacy"] = "overlay_proxy"
    shell_dock_mode: Literal["popover", "dock_right"] = "popover"
    shell_topmost: bool = False
    shell_auto_show: bool = False
    shell_dock_follow: Literal["visible_only", "always", "off"] = "visible_only"
    shell_profile_mode: Literal["isolated", "default"] = "isolated"
    shell_user_data_dir: str = ""
    shell_browser_channel: Literal["auto", "chrome", "cft", "edge"] = "auto"
    shell_hidden_mode: Literal["offscreen_toolwindow", "sw_hide"] = "offscreen_toolwindow"
    shell_block_notifications: bool = True
    shell_gpu_mode: Literal["disabled", "lite", "full"] = "lite"
    shell_renderer_process_limit: int = Field(default=2, ge=1, le=8)
    shell_soft_refresh_max_nodes: int = Field(default=12000, ge=10000, le=12000)
    shell_disable_site_isolation: bool = True
    shell_v8_heap_mb: int = Field(default=384, ge=0, le=2048)
    shell_background_service_trim: bool = True
    shell_focus_css: bool = True
    shell_inactive_opacity: int = Field(default=192, ge=80, le=255)
    shell_inactive_translucent: bool = True
    shell_prompt_macros: list[ShellPromptMacroConfig] = Field(default_factory=list)
    shell_width: int = Field(default=450, ge=380, le=900)
    shell_height: int = Field(default=680, ge=420, le=1400)
    shell_hide_taskbar: bool = False
    chrome_executable: str = ""
    overlay_auto_patch_enabled: bool = True
    overlay_watch_interval_s: int = Field(default=20, ge=1, le=3600)
    overlay_patch_settle_s: int = Field(default=10, ge=0, le=600)
    overlay_patch_max_retries_per_hash: int = Field(default=3, ge=1, le=20)
    redactor: RedactorConfig = Field(default_factory=RedactorConfig)
    git_context: GitContextConfig = Field(default_factory=GitContextConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    # R27: unattended autonomy (opt-in, local-only enablement).
    r27_unattended_enabled: bool = False
    r27_default_max_phases: int = Field(default=12, ge=1, le=500)
    r27_default_max_retries_per_phase: int = Field(default=2, ge=0, le=100)
    r27_default_max_minutes: int = Field(default=90, ge=1, le=10080)
    r27_default_keep_checkpoints: list[str] = Field(
        default_factory=lambda: ["high_risk_accept", "mode_b_execute"]
    )
    r27_require_plan_hash_lock: bool = True
    # R28: readable deep panel v2 (kept as a config flag for explicit rollback).
    r28_panel_v2: bool = True
    # R29: 2D plan graph micro-kernel.
    r29_plan_graph_enabled: bool = False
    r29_plan_graph_root: str = ""
    r29_plan_graph_group_by: str = "phase"
    r29_plan_graph_max_nodes_before_summary: int = Field(default=60, ge=1, le=100000)
    r29_plan_graph_debounce_ms: int = Field(default=200, ge=0, le=10000)
    r29_plan_graph_inject_token_budget: int = Field(default=250, ge=50, le=2000)
    r29_plan_bindings: dict[str, Any] = Field(default_factory=dict)
    # R30: optional isolated-context adversarial plan review.
    r30_plan_review_enabled: bool = False
    r30_max_concurrent: int = Field(default=1, ge=1, le=16)
    r30_timeout_seconds: int = Field(default=90, ge=1, le=900)
    r30_max_bundle_bytes: int = Field(default=24576, ge=1024, le=1048576)
    r30_reviewer_kind: str = "subagent_hub"
    r30_reviewer_id: str = ""
    r30_reviewer_role: str = "plan-critic"
    r30_reviewer_provider: str = ""
    r30_subagent_hub_command: list[str] = Field(default_factory=list)
    r30_subagent_hub_endpoint: str = ""
    # R43: session-scoped numbered memory.
    r43_session_memory_enabled: bool = False
    r43_memory_root_rel: str = ".agent/memory"
    r43_max_doc_bytes: int = Field(default=32768, ge=256, le=1048576)
    r43_max_read_bytes: int = Field(default=8192, ge=256, le=262144)
    r43_max_index_bytes: int = Field(default=4096, ge=256, le=65536)
    r43_active_sessions_in_index: int = Field(default=5, ge=1, le=50)
    r43_auto_archive_doc_threshold: int = Field(default=20, ge=1, le=1000)
    # R44: Gemini-as-lead controlled command routing.
    r44_gemini_lead_enabled: bool = False
    r44_execution_channel: Literal["auto", "subagent_hub", "local_queue"] = "auto"
    r44_allow_t0_auto: bool = True
    r44_allow_t1_with_session_auth: bool = False
    r44_t1_max_files: int = Field(default=3, ge=1, le=100)
    r44_t1_max_lines: int = Field(default=120, ge=1, le=100000)
    r44_t1_max_consecutive_auto: int = Field(default=3, ge=0, le=100)
    r44_t0_timeout_s: int = Field(default=60, ge=1, le=3600)
    r44_t1_timeout_s: int = Field(default=180, ge=1, le=7200)
    r44_t2_timeout_s: int = Field(default=300, ge=1, le=14400)
    r44_max_transient_retries: int = Field(default=1, ge=0, le=10)
    r44_receipt_max_bytes: int = Field(default=1536, ge=256, le=65536)
    # R47: read-only file analysis offload to low-cost/free external workers.
    remote_mcp_profile: Literal["full", "lean"] = "full"
    allow_local_agent_control: bool = False
    allow_remote_gemini_claim_control: bool = False
    auto_release_directives: bool = False
    auto_wake_ag_chat: bool = False
    lean_max_doc_bytes: int = Field(default=102400, ge=1024, le=524288)
    lean_max_image_bytes: int = Field(default=2097152, ge=16384, le=10485760)
    lean_max_doc_lines: int = Field(default=200, ge=10, le=500)
    r46_file_offload_enabled: bool = False
    r46_file_offload_allow_external_egress: bool = False
    r46_file_offload_allowed_tiers: list[Literal["free", "cheap"]] = Field(
        default_factory=lambda: ["free", "cheap"]
    )
    r46_file_offload_forbid_native: Literal[True] = True
    r46_file_offload_max_files: int = Field(default=20, ge=1, le=50)
    r46_file_offload_max_file_bytes: int = Field(default=524288, ge=1024, le=2097152)
    r46_file_offload_max_total_bytes: int = Field(default=2097152, ge=1024, le=8388608)
    r46_file_offload_chunk_lines: int = Field(default=250, ge=20, le=2000)
    r46_file_offload_max_parallel_chunks: int = Field(default=3, ge=1, le=3)
    r46_file_offload_chunk_timeout_s: int = Field(default=35, ge=5, le=120)
    r46_file_offload_total_timeout_s: int = Field(default=120, ge=10, le=300)
    r46_file_offload_max_concurrent_per_session: int = Field(default=2, ge=1, le=4)
    r46_file_offload_max_calls_per_hour: int = Field(default=120, ge=1, le=10000)
    r46_file_offload_max_calls_per_day: int = Field(default=1000, ge=1, le=100000)
    r46_file_offload_return_max_bytes: int = Field(default=2560, ge=512, le=8192)
    r46_file_offload_cache_ttl_s: int = Field(default=1800, ge=0, le=86400)
    r46_file_offload_report_keep: int = Field(default=50, ge=1, le=200)
    # R46: Antigravity native subagents, cheap-first escalation and BOSS constraint.
    r46_native_subagent_enabled: bool = False
    r46_native_routing_mode: Literal["external_cheap_first", "native_first", "native_only", "external_only"] = "external_cheap_first"
    r46_native_escalation_enabled: bool = False
    r46_native_require_prior_failure: bool = True
    r46_native_min_cheap_attempts: int = Field(default=2, ge=1, le=10)
    r46_native_try_external_mid_before_native: bool = True
    r46_native_allowed_tier: Literal["pro"] = "pro"
    r46_native_max_concurrency: int = Field(default=1, ge=1, le=4)
    r46_native_max_per_command: int = Field(default=1, ge=1, le=20)
    r46_native_max_per_session: int = Field(default=2, ge=1, le=50)
    r46_native_max_per_day: int = Field(default=5, ge=1, le=200)
    r46_native_quota_share_cap: float = Field(default=0.15, ge=0.0, le=1.0)
    r46_native_max_tokens_per_task: int = Field(default=120000, ge=1000, le=2000000)
    r46_native_cooldown_base_min: int = Field(default=30, ge=1, le=1440)
    r46_boss_strict_mode: bool = True
    r46_boss_allow_gemini_exception: bool = False
    r46_harness_base_url: str = "http://127.0.0.1:50999"
    r46_agy_bin_path: str = ""
    r46_turbo_enabled: bool = False
    r46_turbo_scope: Literal["task", "phase", "session"] = "task"
    r46_turbo_max_ttl_min: int = Field(default=20, ge=1, le=240)
    r46_turbo_require_shadow_sandbox: bool = True
    r46_turbo_require_local_confirm: bool = True
    # R45: Gemini Windows desktop client direct drive, safe file ops and project bootstrap.
    r45_desktop_lead_enabled: bool = False
    r45_direct_file_read_enabled: bool = False
    r45_direct_file_write_enabled: bool = False
    r45_project_bootstrap_enabled: bool = False
    r45_allowed_project_roots: list[str] = Field(default_factory=list)
    r45_t1_allow_session_grant: bool = False
    r45_t1_max_files: int = Field(default=3, ge=1, le=20)
    r45_t1_max_lines: int = Field(default=120, ge=1, le=2000)
    r45_t1_max_consecutive_auto: int = Field(default=3, ge=0, le=100)
    r45_approval_ttl_s: int = Field(default=300, ge=30, le=3600)
    r45_max_read_bytes: int = Field(default=8192, ge=256, le=262144)
    r45_max_edit_bytes: int = Field(default=32768, ge=256, le=1048576)
    r45_t2_max_files: int = Field(default=10, ge=1, le=50)
    r45_t2_max_lines: int = Field(default=600, ge=1, le=5000)
    r45_t1_grant_ttl_s: int = Field(default=1800, ge=60, le=14400)
    r45_project_runtime_subdir: str = Field(default="")
    r45_error_circuit_threshold: int = Field(default=3, ge=1, le=20)
    # R22: consult model policy (highest available model + highest thinking).
    consult_model_override: str | None = None
    consult_strict_model_enforce: bool = True

    @field_validator("auto_handoff_cooldown_seconds", mode="before")
    @classmethod
    def _coerce_handoff_cooldown(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("auto_handoff_cooldown_seconds must be a number")
        if isinstance(value, int):
            return float(value)
        return value

    @field_validator("deep_loop_shadow_root")
    @classmethod
    def _validate_shadow_root(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("deep_loop_shadow_root must be a non-empty path string")
        return value.strip()

    @field_validator("r46_file_offload_allowed_tiers")
    @classmethod
    def _validate_file_offload_tiers(cls, value: list[str]) -> list[str]:
        if not isinstance(value, list) or not value:
            raise ValueError("r46_file_offload_allowed_tiers must be a non-empty list")
        allowed = {"free", "cheap"}
        bad = [item for item in value if item not in allowed]
        if bad:
            raise ValueError("r46_file_offload_allowed_tiers only allows free/cheap")
        return value

    @field_validator("r43_memory_root_rel")
    @classmethod
    def _validate_r43_memory_root_rel(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("r43_memory_root_rel must be a non-empty path string")
        normalized = value.strip().replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise ValueError("r43_memory_root_rel must be a relative path")
        if ".." in normalized.split("/"):
            raise ValueError("r43_memory_root_rel must not contain '..' segments")
        return normalized

    @field_validator("r45_project_runtime_subdir")
    @classmethod
    def _validate_r45_project_runtime_subdir(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("r45_project_runtime_subdir must be a string")
        if "\x00" in value:
            raise ValueError("r45_project_runtime_subdir must not contain NUL bytes")
        normalized = value.strip().replace("\\", "/")
        if not normalized:
            return ""
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise ValueError("r45_project_runtime_subdir must be a relative path")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("r45_project_runtime_subdir must not contain '..' segments")
        return "/".join(parts)

    @field_validator("deep_loop_mode_b_runners")
    @classmethod
    def _validate_mode_b_runners(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("deep_loop_mode_b_runners must be an object")
        for key, profile in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("deep_loop_mode_b_runners keys must be non-empty strings")
            if not isinstance(profile, dict):
                raise ValueError("deep_loop_mode_b_runners values must be objects")
        return value

    def resolve_shadow_root(self) -> str:
        raw = (self.deep_loop_shadow_root or "").strip()
        local_app_data = os.environ.get("LOCALAPPDATA")
        if "%LOCALAPPDATA%" in raw:
            if not local_app_data:
                return os.path.abspath(os.path.expanduser("~/.ag-advisor/shadows"))
            expanded = raw.replace("%LOCALAPPDATA%", local_app_data)
        else:
            expanded = os.path.expandvars(os.path.expanduser(raw))
        if not expanded or "%" in expanded:
            base = local_app_data or os.path.expanduser("~")
            fallback = Path(base) / "AgAdvisor" / "shadows"
            return os.path.abspath(str(fallback))
        return os.path.abspath(expanded)

    @field_validator("shell_prompt_macros")
    @classmethod
    def _validate_shell_prompt_macros(
        cls, value: list[ShellPromptMacroConfig]
    ) -> list[ShellPromptMacroConfig]:
        if not isinstance(value, list):
            raise ValueError("shell_prompt_macros must be a list")
        cleaned: list[ShellPromptMacroConfig] = []
        seen: set[str] = set()
        for entry in value[:12]:
            if isinstance(entry, ShellPromptMacroConfig):
                macro_id = entry.id
                label = entry.label
                template = entry.template
                attach_diff = entry.attach_diff
            elif isinstance(entry, dict):
                if set(entry) - {"id", "label", "template", "attach_diff"}:
                    raise ValueError("shell_prompt_macros contains unknown fields")
                macro_id, label = entry.get("id"), entry.get("label")
                template, attach_diff = entry.get("template"), entry.get("attach_diff", False)
            else:
                raise ValueError("shell_prompt_macros entries must be objects")
            if not isinstance(macro_id, str) or not macro_id.strip():
                raise ValueError("shell_prompt_macro id must be a non-empty string")
            macro_id = macro_id.strip()
            if len(macro_id) > 40 or not re.fullmatch(r"[A-Za-z0-9_-]+", macro_id):
                raise ValueError("shell_prompt_macro id must match [A-Za-z0-9_-]{1,40}")
            if macro_id in seen:
                raise ValueError(f"duplicate shell_prompt_macro id: {macro_id}")
            seen.add(macro_id)
            if not isinstance(label, str) or not label.strip():
                raise ValueError("shell_prompt_macro label must be a non-empty string")
            label = label.strip()
            if len(label) > 60:
                label = label[:60]
            if not isinstance(template, str) or not template.strip():
                raise ValueError("shell_prompt_macro template must be a non-empty string")
            template = template[:2000]
            cleaned.append(
                ShellPromptMacroConfig(
                    id=macro_id, label=label, template=template, attach_diff=bool(attach_diff)
                )
            )
        return cleaned

    @field_validator("allowed_workspaces")
    @classmethod
    def _validate_allowed_workspaces(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_path in value:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValueError("allowed_workspaces entries must be non-empty strings")
            expanded = os.path.expanduser(raw_path.strip())
            if not os.path.isabs(expanded):
                raise ValueError(f"workspace path must be absolute: {raw_path!r}")
            resolved = normalize_workspace_path(expanded)
            key = os.path.normcase(resolved)
            if key not in seen:
                seen.add(key)
                normalized.append(resolved)
        if not normalized:
            raise ValueError("allowed_workspaces must contain at least one path")
        return normalized

    @field_validator("db_path")
    @classmethod
    def _validate_db_path(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("db_path must be a non-empty path string")
        return os.path.abspath(os.path.expanduser(value.strip()))

    @field_validator("default_gem_url")
    @classmethod
    def _validate_default_gem_url(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("default_gem_url must be a string")
        if value == "" or value == DEFAULT_GEM_URL_PLACEHOLDER:
            return value
        if value != value.strip() or any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError(
                "default_gem_url must be empty or start with https://gemini.google.com/"
            )
        if not value.startswith(GEMINI_APP_PREFIX):
            raise ValueError(
                "default_gem_url must be empty or start with https://gemini.google.com/"
            )
        return value

    @model_validator(mode="after")
    def _validate_ports(self) -> "AdvisorConfig":
        if self.local_port == self.remote_port:
            raise ValueError("local_port and remote_port must be different")
        return self

    def ensure_allowed_workspace(self, workspace_path: str | os.PathLike[str]) -> Path:
        """Resolve and authorize a workspace path against the whitelist."""

        raw = str(workspace_path).strip() if workspace_path is not None else ""
        if not raw or "\x00" in raw:
            raise WorkspaceNotAllowedError("workspace path is empty or invalid")
        try:
            resolved = Path(normalize_workspace_path(raw))
        except (OSError, ValueError) as exc:
            raise WorkspaceNotAllowedError(f"invalid workspace path: {workspace_path!r}") from exc
        if not resolved.exists() or not resolved.is_dir():
            raise WorkspaceNotAllowedError(f"workspace does not exist or is not a directory: {resolved}")
        resolved_norm = os.path.normcase(str(resolved))
        for allowed in self.allowed_workspaces:
            allowed_norm = os.path.normcase(allowed)
            try:
                if os.path.commonpath([resolved_norm, allowed_norm]) != allowed_norm:
                    continue
            except ValueError:
                continue
            if is_secret_dir(os.path.relpath(resolved_norm, allowed_norm)):
                raise WorkspaceNotAllowedError("repository metadata and credential directories are not workspaces")
            return resolved
        raise WorkspaceNotAllowedError(f"workspace is not in allowed_workspaces: {resolved}")

    def workspace_id_for(self, workspace_path: str | os.PathLike[str]) -> str:
        resolved = self.ensure_allowed_workspace(workspace_path)
        return compute_workspace_id(resolved)


def load_config(path: str | os.PathLike[str]) -> AdvisorConfig:
    """Load and strictly validate config.json, raising ConfigError explicitly."""

    config_path = Path(path).expanduser()
    if not config_path.is_file():
        raise ConfigError(f"CONFIG_NOT_FOUND: configuration file does not exist: {config_path}")
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"CONFIG_UNREADABLE: failed to read {config_path}: {exc}") from exc
    try:
        data: Any = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"CONFIG_INVALID_JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("CONFIG_INVALID_ROOT: configuration root must be a JSON object")
    try:
        return AdvisorConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"CONFIG_VALIDATION_FAILED: {exc}") from exc
