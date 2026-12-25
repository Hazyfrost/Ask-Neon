"""Shared pytest fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_mod_registry(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the shared Antigravity mod registry out of the real home directory.

    The overlay patcher registers itself in ``$ANTIGRAVITY_MODS_DIR`` (default
    ``~/.antigravity-mods``) whenever it inspects an asar installation.
    """
    directory = tmp_path_factory.mktemp("antigravity-mods")
    monkeypatch.setenv("ANTIGRAVITY_MODS_DIR", str(directory))
    return directory
