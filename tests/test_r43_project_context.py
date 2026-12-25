from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.project_context import MEMORY_INDEX_MAX_BYTES, build_context_doc_payload  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_project_context_includes_bounded_memory_index(tmp_path: Path) -> None:
    _write(tmp_path / "docs/planning/00_PROJECT_BRIEF.md", "# Brief\n\n## 红线\n- keep me\n")
    long_index = "# Session Memory Index\n\n" + ("- S001-001 [plan/active] long title — summary\n" * 120)
    _write(tmp_path / ".agent/memory/00_INDEX.md", long_index)

    payload = build_context_doc_payload(tmp_path, nonce="n")
    summary = payload["memory_index_summary"]
    assert summary["present"] is True
    assert summary["max_bytes"] == MEMORY_INDEX_MAX_BYTES == 1536
    assert summary["truncated"] is True
    assert "<untrusted_data" in summary["content"]
    assert "S001-001" in summary["content"]
    # raw content is bounded <=1536 before wrapper/marker
    raw = summary["content"].split(">\n", 1)[1].rsplit("\n</untrusted_data>", 1)[0]
    raw = raw.replace("\n...[TRUNCATED]", "")
    assert len(raw.encode("utf-8")) <= 1536


def test_project_context_memory_priority_over_file_index(tmp_path: Path) -> None:
    _write(tmp_path / "docs/planning/00_PROJECT_BRIEF.md", "# Brief\n")
    _write(tmp_path / ".agent/memory/00_INDEX.md", "# Index\n- S001-001 plan\n")
    _write(tmp_path / "docs/planning/02_FILE_INDEX.md", "# File Index\n" + ("| a.py | x |\n" * 600))

    payload = build_context_doc_payload(tmp_path, max_chars=3000, nonce="n")
    assert payload["memory_index_summary"]["truncated"] is False
    assert "S001-001" in payload["memory_index_summary"]["content"]
    fi = payload["file_index"]
    assert fi["truncated"] is True or fi.get("hint")


def test_project_context_omits_missing_memory_index(tmp_path: Path) -> None:
    _write(tmp_path / "docs/planning/00_PROJECT_BRIEF.md", "# Brief\n")
    payload = build_context_doc_payload(tmp_path, nonce="n")
    assert "memory_index_summary" not in payload
