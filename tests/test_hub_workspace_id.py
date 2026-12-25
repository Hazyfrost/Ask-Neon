"""Hub workspace-id contract shared with Queengravity's Subjects.

compute_hub_workspace_id is the reference implementation: the Hub's
computeWorkspaceId (src/hub/bridges/advisorSnapshot.ts) mirrors it, and the Hub
test src/__tests__/advisor-workspace-id.test.ts asserts the same fixed vectors.
Gemini-lead scope, BossFacts and the manager queue are keyed by this id on both
sides, so change both implementations together.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import compute_hub_workspace_id  # noqa: E402

POSIX_VECTOR_PATH = "/agy-hub-ws-vector/does-not-exist/ws"
POSIX_VECTOR_ID = "ws_1f6070f196e0"
WIN_VECTOR_PATH = "C:\\agy-hub-ws-vector\\does-not-exist\\ws"
WIN_VECTOR_ID = "ws_62f2b0e75492"


def _id_of(canonical: Path | str) -> str:
    return "ws_" + hashlib.sha256(str(canonical).encode("utf-8")).hexdigest()[:12]


def _link_dir(target: Path, link: Path) -> None:
    """Directory link: a junction on Windows (no admin rights needed), a symlink elsewhere."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f"cannot create a directory link here: {exc}")


@pytest.mark.skipif(os.name == "nt", reason="POSIX path vector")
def test_posix_vector_matches_hub() -> None:
    assert compute_hub_workspace_id(POSIX_VECTOR_PATH) == POSIX_VECTOR_ID


@pytest.mark.skipif(os.name != "nt", reason="Windows path vector")
def test_windows_vector_matches_hub() -> None:
    assert compute_hub_workspace_id(WIN_VECTOR_PATH) == WIN_VECTOR_ID
    assert compute_hub_workspace_id("c" + WIN_VECTOR_PATH[1:]) == WIN_VECTOR_ID


def test_hashes_canonical_path(tmp_path: Path) -> None:
    proj = Path(os.path.realpath(tmp_path)) / "proj"
    proj.mkdir()
    expected = _id_of(proj)
    assert compute_hub_workspace_id(proj) == expected
    assert compute_hub_workspace_id(f"{proj}{os.sep}") == expected
    assert compute_hub_workspace_id(f"{proj}{os.sep}..{os.sep}proj") == expected
    assert compute_hub_workspace_id(f"  {proj}  ") == expected


def test_directory_link_resolves_to_target(tmp_path: Path) -> None:
    base = Path(os.path.realpath(tmp_path))
    real = base / "real" / "proj"
    real.mkdir(parents=True)
    _link_dir(base / "real", base / "link")
    via_link = base / "link" / "proj"

    assert compute_hub_workspace_id(via_link) == compute_hub_workspace_id(real)
    assert compute_hub_workspace_id(via_link / "not-yet") == _id_of(real / "not-yet")


@pytest.mark.skipif(os.name != "nt", reason="Windows letter-case folding")
def test_letter_case_variants_resolve_to_on_disk_spelling(tmp_path: Path) -> None:
    proj = Path(os.path.realpath(tmp_path)) / "MixedCase"
    proj.mkdir()
    assert compute_hub_workspace_id(str(proj).lower()) == _id_of(proj)
    assert compute_hub_workspace_id(str(proj).upper()) == _id_of(proj)
