"""Antigravity x Gemini dual-MCP independent advisor daemon package.

Phase 1 core engine: configuration, frozen contracts, SQLite WAL storage,
Git snapshot/context assembly, secret redaction, verdict validation,
project memory and fork session handoff.
"""

from daemon.contracts import PROTOCOL_VERSION

__all__ = ["PROTOCOL_VERSION"]
