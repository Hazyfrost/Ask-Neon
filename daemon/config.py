"""Strict Pydantic configuration and workspace whitelist enforcement."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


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


class AdvisorConfig(BaseModel):
    """Strict top-level daemon configuration (config.json)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    allowed_workspaces: list[str] = Field(min_length=1)
    db_path: str = "~/.ag-advisor/advisor.sqlite3"
    local_port: int = Field(default=28799, ge=1, le=65535)
    remote_port: int = Field(default=28800, ge=1, le=65535)
    tunnel_provider: Literal["tailscale", "cloudflared"] = "tailscale"
    default_gem_url: str = ""
    tunnel_idle_timeout_minutes: int = Field(default=30, ge=0)
    ephemeral_chat_mode: bool = True
    paused_writes: bool = False
    log_ttl_days: int = Field(default=3, ge=1, le=365)
    max_read_lines: int = Field(default=300, ge=1, le=300)
    redactor: RedactorConfig = Field(default_factory=RedactorConfig)
    git_context: GitContextConfig = Field(default_factory=GitContextConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)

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
                if os.path.commonpath([resolved_norm, allowed_norm]) == allowed_norm:
                    return resolved
            except ValueError:
                continue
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
