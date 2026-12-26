"""Rollback, approvals, writer ownership, locks and searches under failure."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.advisor_lead import AdvisorLeadManager  # noqa: E402
from daemon.command_router import CommandRouter  # noqa: E402
from daemon.db import Database  # noqa: E402
from daemon.desktop_store import DesktopStore  # noqa: E402
from daemon.file_ops import FileOpError, WorkspaceFileOps  # noqa: E402
from daemon.loop_executor import LoopExecutionError, WorkspaceWriteLock  # noqa: E402
from daemon.loop_gc import DIRECT_EDIT_KEEP, MIGRATION_BACKUP_KEEP, LoopGC  # noqa: E402
from daemon.proc_utils import env_without_secrets  # noqa: E402
from scripts import patch_ag_workbench as patcher  # noqa: E402
from r27_r30_support import daemon_env  # noqa: E402


@pytest.fixture()
def ops(tmp_path: Path) -> WorkspaceFileOps:
    root = tmp_path / "ws"
    root.mkdir()
    return WorkspaceFileOps(root, savepoint_root=tmp_path / "savepoints")


@pytest.fixture()
def store(tmp_path: Path):
    db = Database(tmp_path / "advisor.db")
    yield DesktopStore(db)
    db.close()


def _edit(ops: WorkspaceFileOps, **files: str) -> str:
    changes = []
    for name, text in files.items():
        path = ops.root / f"{name}.txt"
        if path.exists():
            data = path.read_bytes()
            changes.append(
                {
                    "rel_path": path.name,
                    "replacements": [{"target": data.decode(), "replacement": text}],
                    "expected_sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        else:
            changes.append({"rel_path": path.name, "operation": "create", "content": text})
    return ops.apply_patch(changes)["op_id"]


# -- rollback ---------------------------------------------------------------


def test_rollback_refuses_to_discard_later_changes_and_touches_nothing(ops: WorkspaceFileOps) -> None:
    (ops.root / "a.txt").write_text("a0")
    (ops.root / "b.txt").write_text("b0")
    op_id = _edit(ops, a="a1", b="b1")
    (ops.root / "b.txt").write_text("b1 plus my own work")
    with pytest.raises(FileOpError) as caught:
        ops.rollback_op(op_id)
    assert caught.value.code == "ROLLBACK_CONFLICT"
    assert (ops.root / "a.txt").read_text() == "a1"
    assert (ops.root / "b.txt").read_text() == "b1 plus my own work"


def test_rollback_restores_edits_and_removes_created_files(ops: WorkspaceFileOps) -> None:
    (ops.root / "a.txt").write_text("a0")
    op_id = _edit(ops, a="a1", new="created")
    assert sorted(ops.rollback_op(op_id)["restored"]) == ["a.txt", "new.txt"]
    assert (ops.root / "a.txt").read_text() == "a0"
    assert not (ops.root / "new.txt").exists()
    # Doing it twice is harmless.
    ops.rollback_op(op_id)
    assert (ops.root / "a.txt").read_text() == "a0"


def test_rollback_that_fails_half_way_puts_the_first_file_back(
    ops: WorkspaceFileOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    (ops.root / "a.txt").write_text("a0")
    (ops.root / "b.txt").write_text("b0")
    op_id = _edit(ops, a="a1", b="b1")
    real = ops._atomic_write

    def flaky(target: Path, data: bytes) -> None:
        if target.name == "b.txt":
            raise OSError("disk full")
        real(target, data)

    monkeypatch.setattr(ops, "_atomic_write", flaky)
    with pytest.raises(FileOpError) as caught:
        ops.rollback_op(op_id)
    assert caught.value.code == "ROLLBACK_FAILED"
    assert (ops.root / "a.txt").read_text() == "a1"


# -- regex search -----------------------------------------------------------


def test_hostile_regex_is_abandoned_without_blocking_other_threads(
    ops: WorkspaceFileOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("daemon.file_ops.REGEX_SEARCH_TIMEOUT_S", 1.0)
    (ops.root / "a.txt").write_text("a" * 40 + "!")
    outcome: list[str] = []

    def search() -> None:
        try:
            ops.search(r"(a+)+$", regex=True)
        except FileOpError as exc:
            outcome.append(exc.code)

    thread = threading.Thread(target=search)
    thread.start()
    longest = 0.0
    while thread.is_alive():
        before = time.monotonic()
        time.sleep(0.01)
        longest = max(longest, time.monotonic() - before)
    assert outcome == ["REGEX_TIMEOUT"]
    assert longest < 0.5


def test_regex_and_plain_search_agree(ops: WorkspaceFileOps) -> None:
    (ops.root / "a.py").write_text("one\ndef two():\n    pass\n")
    (ops.root / "b.py").write_text("\n".join(f"def f{i}():" for i in range(30)))
    regex = ops.search(r"def \w+\(\)", regex=True, max_hits=5)
    plain = ops.search("def ", max_hits=5)
    assert regex["hits"] == plain["hits"]
    assert regex["truncated"] is plain["truncated"] is True
    assert regex["hits"][0] == {"rel_path": "a.py", "line": 2, "text": "def two():"}
    assert ops.search(r"^one$", regex=True)["truncated"] is False


# -- approvals --------------------------------------------------------------


def test_only_the_first_decision_on_an_approval_counts(store: DesktopStore) -> None:
    approval = store.create_approval(op_type="workspace_edit", op_tier="T2", ttl_s=300)
    first = store.decide_approval(approval["approval_id"], status="APPROVED", decided_by="u")
    assert first is not None and first["status"] == "APPROVED"
    assert store.decide_approval(approval["approval_id"], status="APPROVED", decided_by="u") is None
    assert store.decide_approval(approval["approval_id"], status="REJECTED", decided_by="u") is None


def test_client_op_id_still_matches_after_completion(store: DesktopStore) -> None:
    approval = store.create_approval(
        op_type="workspace_edit", op_tier="T2", ttl_s=300, request_json='{"client_op_id": "op-7"}'
    )
    store.db._conn.execute(
        "UPDATE desktop_approvals SET status = 'COMPLETED' WHERE approval_id = ?", (approval["approval_id"],)
    )
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    found = store.find_approval_by_client_op("op-7", now=later)
    assert found is not None and found["approval_id"] == approval["approval_id"]


# -- writer ownership -------------------------------------------------------


def test_restart_frees_dead_writers_but_keeps_a_takeover(tmp_path: Path) -> None:
    with daemon_env(tmp_path) as env:
        desktop = DesktopStore(env.daemon.db)
        ids = {
            writer: desktop.create_binding(workspace_path=f"/w/{writer}", active_writer=writer)["binding_id"]
            for writer in ("gemini", "antigravity", "local_user")
        }
        assert desktop.release_stale_writers() == 2
        now = {name: desktop.get_binding(bid)["active_writer"] for name, bid in ids.items()}
        assert now == {"gemini": "none", "antigravity": "none", "local_user": "local_user"}
    startup = (PROJECT_ROOT / "daemon" / "main.py").read_text(encoding="utf-8")
    assert "release_stale_writers()" in startup.split("def startup", 1)[1].split("def shutdown", 1)[0]


def test_a_command_only_releases_the_slot_it_claimed(store: DesktopStore, monkeypatch) -> None:
    router = CommandRouter(store.db, SimpleNamespace())
    monkeypatch.setattr(router, "_command_workspace_path", lambda _command: "/w")
    bid = store.create_binding(workspace_path="/w", active_writer="antigravity")["binding_id"]
    router._release_command_writer({"command_id": "someone-else"})
    assert store.get_binding(bid)["active_writer"] == "antigravity"
    router._writer_commands.add("mine")
    router._release_command_writer({"command_id": "mine"})
    assert store.get_binding(bid)["active_writer"] == "none"


def test_a_takeover_during_a_write_is_not_undone_when_the_write_ends(store: DesktopStore) -> None:
    bid = store.create_binding(workspace_path="/w")["binding_id"]
    assert store.swap_writer(bid, "none", "gemini") is True
    store.update_binding(bid, active_writer="local_user")
    assert store.swap_writer(bid, "gemini", "none") is False
    assert store.get_binding(bid)["active_writer"] == "local_user"


def test_lead_manager_tracks_which_directive_holds_the_slot() -> None:
    manager = AdvisorLeadManager(SimpleNamespace(directive_store=None))
    assert manager._writer_directives == set()


# -- locks, environment, retention ------------------------------------------


def test_lock_is_usable_again_after_the_lock_file_could_not_be_opened(tmp_path: Path) -> None:
    blocker = tmp_path / "locks"
    blocker.write_text("a file where the lock directory should be")
    with pytest.raises(LoopExecutionError):
        WorkspaceWriteLock(str(tmp_path), lock_root=blocker).acquire()
    blocker.unlink()
    with WorkspaceWriteLock(str(tmp_path), lock_root=blocker):
        pass


def test_verification_environment_drops_secrets_only() -> None:
    env = env_without_secrets(
        {
            "PATH": "/usr/bin",
            "PWD": "/w",
            "JAVA_HOME": "/jdk",
            "AUTHOR": "me",
            "GITHUB_TOKEN": "x",
            "OPENAI_API_KEY": "x",
            "AWS_SECRET_ACCESS_KEY": "x",
            "DATABASE_URL": "postgres://app:hunter2hunter2@db/prod",
        }
    )
    assert set(env) == {"PATH", "PWD", "JAVA_HOME", "AUTHOR"}


def test_old_edit_copies_and_database_backups_become_gc_candidates(tmp_path: Path) -> None:
    db = Database(tmp_path / "advisor.db")
    try:
        old = time.time() - 90 * 86400
        root = tmp_path / "savepoints" / "direct_edits"
        for index in range(DIRECT_EDIT_KEEP + 2):
            entry = root / f"op_{index:03d}"
            entry.mkdir(parents=True)
            (entry / "manifest.json").write_text("{}")
            os.utime(entry / "manifest.json", (old + index, old + index))
        for index in range(MIGRATION_BACKUP_KEEP + 1):
            backup = tmp_path / f"advisor.db.pre-migration-v1-to-v2-{index}.bak"
            backup.write_bytes(b"x")
            os.utime(backup, (old + index, old + index))
        gc = LoopGC(
            config=SimpleNamespace(),
            store=SimpleNamespace(db=db),
            workspace=SimpleNamespace(savepoint_root=tmp_path / "savepoints", shadow_root=tmp_path / "shadow"),
            shadow_manager=None,
        )
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        edits = gc._collect_direct_edit_candidates(cutoff=cutoff, skipped={})
        backups = gc._collect_migration_backup_candidates(cutoff=cutoff, skipped={})
        assert sorted(item["id"] for item in edits) == ["op_000", "op_001"]
        assert [item["id"] for item in backups] == ["advisor.db.pre-migration-v1-to-v2-0.bak"]
        recent = datetime.now(timezone.utc) - timedelta(days=365)
        assert gc._collect_direct_edit_candidates(cutoff=recent, skipped={}) == []
    finally:
        db.close()


def test_event_sequence_is_right_past_ten_thousand(tmp_path: Path) -> None:
    db = Database(tmp_path / "advisor.db")
    try:
        db._conn.executemany(
            "INSERT INTO event_journal (boot_id, seq, event_type, payload_json, created_at) VALUES ('b', ?, 't', '{}', '')",
            [(n,) for n in range(1, 12004)],
        )
        assert db.latest_event_seq("b") == 12003
        assert db.latest_event_seq("other") == 0
    finally:
        db.close()


# -- overlay removal --------------------------------------------------------


def test_manual_removal_stops_automatic_patching_until_applied_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(patcher, "restore_patch", lambda *_a, **_k: ({"ok": True}, 0))
    monkeypatch.setattr(patcher, "apply_patch", lambda *_a, **_k: ({"ok": True}, 0))
    with patcher.state_home_override(tmp_path):
        assert patcher.main(["--restore", "--quiet"]) == 0
        assert patcher.removed_by_user() is True
        monkeypatch.setattr(
            patcher, "check_status", lambda *_a, **_k: ({"ok": True, "mode": "asar", "patched": False}, 0)
        )
        payload, code = patcher.auto_patch_if_closed(tmp_path)
        assert (code, payload["action"]) == (0, "removed_by_user")
        assert patcher.main(["--apply", "--quiet"]) == 0
        assert patcher.removed_by_user() is False
