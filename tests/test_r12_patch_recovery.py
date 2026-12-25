"""Wave 10 / R12 tests: Antigravity update overlay patch auto-recovery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from daemon.patch_watcher import OverlayPatchWatcher
from scripts import patch_ag_workbench as patcher


# ---------------------------------------------------------------------------
# Local synthetic ASAR helpers (keep this test self-contained)
# ---------------------------------------------------------------------------


def _nested_entry(root: dict[str, Any], path: str) -> dict[str, Any]:
    node = root
    parts = path.split("/")
    for part in parts[:-1]:
        files = node.setdefault("files", {})
        child = files.get(part)
        if not isinstance(child, dict):
            child = {"files": {}}
            files[part] = child
        node = child
    return node.setdefault("files", {})


def build_asar(files: Mapping[str, bytes], *, version: str = "2.41.3") -> bytes:
    merged: dict[str, bytes] = {
        "package.json": json.dumps(
            {"name": "antigravity", "version": version}, separators=(",", ":")
        ).encode("utf-8"),
    }
    merged.update(files)
    header: dict[str, Any] = {"files": {}}
    parts: list[bytes] = []
    offset = 0
    for path in sorted(merged):
        content = merged[path]
        parent = _nested_entry(header, path)
        parent[path.rsplit("/", 1)[-1]] = {
            "size": len(content),
            "offset": str(offset),
            "integrity": patcher._compute_integrity(content),
        }
        parts.append(content)
        offset += len(content)
    header_json = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padding = (4 - ((16 + len(header_json)) % 4)) % 4
    b = 8 + len(header_json) + padding
    header_bytes = (
        struct.pack("<4I", 4, b, b - 4, len(header_json))
        + header_json
        + (b"\x00" * padding)
    )
    return header_bytes + b"".join(parts)


BASE_PRELOAD = b"// pristine vendor preload\nconsole.log('antigravity preload');\n"


def _write_install(
    root: Path,
    *,
    version: str = "2.41.3",
    preload: bytes = BASE_PRELOAD,
    other: bytes = b"vendor-payload-v1",
) -> tuple[Path, bytes]:
    asar = root / "resources" / "app.asar"
    asar.parent.mkdir(parents=True, exist_ok=True)
    raw = build_asar({"dist/preload.js": preload, "dist/other.js": other}, version=version)
    asar.write_bytes(raw)
    return asar, raw


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, running: bool = False) -> dict[str, bool]:
    monkeypatch.setenv("AG_ADVISOR_HOME", str(tmp_path / "advisor_home"))
    monkeypatch.delenv("AG_ADVISOR_PATCH_STATE", raising=False)
    monkeypatch.delenv("AG_ADVISOR_PATCH_LOCK", raising=False)
    monkeypatch.delenv("AG_ADVISOR_AG_ROOT", raising=False)
    monkeypatch.delenv("AG_ADVISOR_DISABLE_AG_PATCH_WATCH", raising=False)
    state = {"running": bool(running)}
    monkeypatch.setattr(patcher, "is_antigravity_running", lambda root=None: state["running"])
    return state


def _capture_logger(name: str) -> tuple[logging.Logger, list[logging.LogRecord]]:
    logger = logging.getLogger(f"test.r12.{name}")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger.addHandler(_Handler())
    return logger, records


# ---------------------------------------------------------------------------
# Named R12 acceptance tests
# ---------------------------------------------------------------------------


def test_pythonw_null_stdio_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import daemon.main as daemon_main
    from daemon.config import ConfigError

    logs_dir = tmp_path / "logs"
    monkeypatch.setenv("AG_ADVISOR_LOG_DIR", str(logs_dir))
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    orig_path = daemon_main._DAEMON_LOG_PATH
    orig_handler = daemon_main._DAEMON_LOG_HANDLER
    orig_handles = list(daemon_main._DAEMON_STDIO_HANDLES)
    root_logger = logging.getLogger()
    orig_level = root_logger.level
    orig_root_handlers = list(root_logger.handlers)

    def _raise_config_error(_path: str) -> None:
        raise ConfigError("missing test config")

    monkeypatch.setattr(daemon_main, "run_daemon", _raise_config_error)
    try:
        daemon_main._DAEMON_LOG_PATH = None
        daemon_main._DAEMON_LOG_HANDLER = None
        daemon_main._DAEMON_STDIO_HANDLES.clear()
        sys.stdout = None
        sys.stderr = None

        log_path = daemon_main._bootstrap_daemon_logging()
        assert log_path == logs_dir / "daemon.log"
        assert log_path.is_file()
        assert sys.stdout is not None and sys.stderr is not None
        assert not sys.stdout.closed and not sys.stderr.closed
        assert daemon_main._bootstrap_daemon_logging() == log_path

        daemon_main._emit_stdio("BOOT_STDIO_OK")
        logging.getLogger("advisor.r12_test").warning("BOOT_LOG_OK")
        assert daemon_main.main(["--config", "missing.json"]) == 2

        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        for handler in list(root_logger.handlers):
            try:
                handler.flush()
            except Exception:
                pass
        text = log_path.read_text(encoding="utf-8", errors="replace")
        assert "BOOT_STDIO_OK" in text
        assert "BOOT_LOG_OK" in text
        assert "CONFIG_ERROR: missing test config" in text
    finally:
        for handler in list(root_logger.handlers):
            if handler not in orig_root_handlers:
                try:
                    root_logger.removeHandler(handler)
                    handler.close()
                except Exception:
                    pass
        for handler in orig_root_handlers:
            if handler not in root_logger.handlers:
                root_logger.addHandler(handler)
        if daemon_main._DAEMON_LOG_HANDLER is not None and daemon_main._DAEMON_LOG_HANDLER not in orig_root_handlers:
            try:
                daemon_main._DAEMON_LOG_HANDLER.close()
            except Exception:
                pass
        for stream in list(daemon_main._DAEMON_STDIO_HANDLES):
            if stream not in orig_handles:
                try:
                    stream.close()
                except Exception:
                    pass
        daemon_main._DAEMON_STDIO_HANDLES[:] = orig_handles
        daemon_main._DAEMON_LOG_PATH = orig_path
        daemon_main._DAEMON_LOG_HANDLER = orig_handler
        sys.stdout, sys.stderr = orig_stdout, orig_stderr
        root_logger.setLevel(orig_level)


def test_update_signal_debounce_requires_stable_asar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, _raw = _write_install(root, version="2.41.3")
    calls: list[str] = []
    real_apply = patcher.apply_patch

    def spy_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        calls.append(str(root_arg))
        return real_apply(root_arg, force=force, **kwargs)

    monkeypatch.setattr(patcher, "apply_patch", spy_apply)
    logger, _records = _capture_logger(f"debounce.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root, settle_s=10.0, watch_interval_s=20.0, logger=logger
    )

    first = watcher.run_once(now=1000.0)
    assert first["state"] == "unknown"
    assert first["detail"] == "waiting_for_stable_archive"
    assert calls == []

    # Simulate an update signal changing the archive fingerprint.
    st = asar.stat()
    os.utime(asar, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    changed = watcher.run_once(now=1016.0)
    assert changed["state"] == "unknown"
    assert changed["detail"] == "waiting_for_stable_archive"
    assert calls == []

    # Same fingerprint but elapsed since change < settle_s: still not stable.
    still = watcher.run_once(now=1021.0)
    assert still["state"] == "unknown"
    assert calls == []

    applied = watcher.run_once(now=1027.0)
    assert applied["state"] == "patched", applied
    assert len(calls) == 1
    status, code = patcher.check_status(root, require_patched=True)
    assert code == 0 and status["patched"] is True and status["up_to_date"] is True

    later = watcher.run_once(now=1060.0)
    assert later["state"] == "patched"
    assert len(calls) == 1


def test_running_ag_waits_no_patch_no_spam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=True)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3")
    calls: list[int] = []
    real_apply = patcher.apply_patch

    def spy_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        calls.append(1)
        return real_apply(root_arg, force=force, **kwargs)

    monkeypatch.setattr(patcher, "apply_patch", spy_apply)
    logger, records = _capture_logger(f"nospam.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root, settle_s=10.0, watch_interval_s=20.0, logger=logger
    )

    results = [watcher.run_once(now=1000.0 + i * 5.0) for i in range(5)]
    assert all(item["state"] == "pending_close" for item in results), results
    assert all(item["detail"] == "waiting_for_antigravity_exit" for item in results)
    assert calls == []
    assert asar.read_bytes() == raw

    info_or_higher = [rec for rec in records if rec.levelno >= logging.INFO]
    assert len(info_or_higher) == 1
    assert info_or_higher[0].levelno == logging.INFO
    assert len([rec for rec in records if rec.levelno == logging.DEBUG]) == 4
    saved = patcher._read_state()
    assert saved.get("watcher_owner") == "daemon"
    assert saved.get("watcher_state") == "pending_close"
    assert saved.get("patched") is False
    assert saved.get("up_to_date") is False
    assert saved.get("asar_sha256") == hashlib.sha256(raw).hexdigest()
    assert saved.get("antigravity_version") == "2.41.3"


def test_exit_transition_settles_and_patches_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _isolate(monkeypatch, tmp_path, running=True)
    root = tmp_path / "ag"
    _asar, _raw = _write_install(root, version="2.41.3")
    calls: list[int] = []
    real_apply = patcher.apply_patch

    def spy_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        calls.append(1)
        return real_apply(root_arg, force=force, **kwargs)

    monkeypatch.setattr(patcher, "apply_patch", spy_apply)
    logger, _records = _capture_logger(f"exit.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root, settle_s=10.0, watch_interval_s=20.0, logger=logger
    )

    assert watcher.run_once(now=1000.0)["state"] == "pending_close"
    assert watcher.run_once(now=1006.0)["state"] == "pending_close"
    assert watcher.run_once(now=1012.0)["state"] == "pending_close"
    assert calls == []

    state["running"] = False
    exiting = watcher.run_once(now=1020.0)
    assert exiting["state"] == "pending_close"
    assert exiting["detail"] == "settle_window"
    assert calls == []

    still_settling = watcher.run_once(now=1025.0)
    assert still_settling["state"] == "pending_close"
    assert still_settling["detail"] == "settle_window"
    assert calls == []

    patched = watcher.run_once(now=1031.0)
    assert patched["state"] == "patched", patched
    assert len(calls) == 1

    again = watcher.run_once(now=1060.0)
    assert again["state"] == "patched"
    assert len(calls) == 1
    later = watcher.run_once(now=1120.0)
    assert later["state"] == "patched"
    assert len(calls) == 1


def test_backoff_and_max_retry_per_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3", other=b"vendor-payload-backoff")
    real_apply = patcher.apply_patch
    attempts: list[float] = []
    mode = {"fail": True}

    def fake_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        attempts.append(1.0)
        if mode["fail"]:
            return {"ok": False, "error": "simulated patch failure", "action": "error"}, 1
        return real_apply(root_arg, force=force, **kwargs)

    monkeypatch.setattr(patcher, "apply_patch", fake_apply)
    logger, records = _capture_logger(f"backoff.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root,
        settle_s=10.0,
        watch_interval_s=20.0,
        max_retries_per_hash=3,
        logger=logger,
    )

    old_sha = hashlib.sha256(raw).hexdigest()
    # First stable tick (after 2 probes >= settle_s) fails -> 30s backoff.
    assert watcher.run_once(now=1000.0)["state"] == "unknown"
    first_fail = watcher.run_once(now=1011.0)
    assert first_fail["state"] == "failed_backoff"
    assert first_fail["fail_count"] == 1
    assert patcher._parse_iso_timestamp(first_fail["next_retry_at"]) == pytest.approx(1041.0)
    assert len(attempts) == 1

    # Still inside backoff window: must not call apply again.
    waiting = watcher.run_once(now=1025.0)
    assert waiting["state"] == "failed_backoff"
    assert waiting["fail_count"] == 1
    assert patcher._parse_iso_timestamp(waiting["next_retry_at"]) == pytest.approx(1041.0)
    assert len(attempts) == 1

    # Second failure -> 120s backoff.
    second_fail = watcher.run_once(now=1042.0)
    assert second_fail["state"] == "failed_backoff"
    assert second_fail["fail_count"] == 2
    assert patcher._parse_iso_timestamp(second_fail["next_retry_at"]) == pytest.approx(1162.0)
    assert len(attempts) == 2

    inside_second = watcher.run_once(now=1150.0)
    assert inside_second["state"] == "failed_backoff"
    assert inside_second["fail_count"] == 2
    assert len(attempts) == 2

    # Third failure reaches max_retries_per_hash=3 -> permanently locked for this hash.
    third_fail = watcher.run_once(now=1163.0)
    assert third_fail["state"] == "failed_backoff"
    assert third_fail["fail_count"] == 3
    assert third_fail["next_retry_at"] is None
    assert len(attempts) == 3

    state = patcher._read_state()
    assert state.get("failed_sha256") == old_sha
    assert state.get("fail_count") == 3
    assert state.get("next_retry_at") is None
    assert state.get("last_error") == "simulated patch failure"

    # Even far in the future, a locked hash must not be retried automatically.
    locked_later = watcher.run_once(now=99999.0)
    assert locked_later["state"] == "failed_backoff"
    assert locked_later["fail_count"] == 3
    assert locked_later["next_retry_at"] is None
    assert len(attempts) == 3
    assert any(rec.levelno >= logging.WARNING for rec in records)

    # A vendor update producing a new hash resets backoff and allows patching.
    mode["fail"] = False
    raw_new = build_asar(
        {"dist/preload.js": BASE_PRELOAD, "dist/other.js": b"vendor-payload-updated-large"},
        version="2.41.3",
    )
    assert hashlib.sha256(raw_new).hexdigest() != old_sha
    asar.write_bytes(raw_new)

    assert watcher.run_once(now=100000.0)["state"] == "unknown"
    assert len(attempts) == 3
    recovered = watcher.run_once(now=100011.0)
    assert recovered["state"] == "patched", recovered
    assert len(attempts) == 4
    cleared = patcher._read_state()
    assert cleared.get("failed_sha256") is None
    assert cleared.get("fail_count") == 0
    assert cleared.get("next_retry_at") is None
    assert cleared.get("last_error") is None


def test_concurrent_file_lock_prevents_double_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    _asar, _raw = _write_install(root, version="2.41.3")
    real_rebuild = patcher._rebuild_asar
    rebuild_calls = 0
    count_lock = threading.Lock()

    def counting_rebuild(*args: Any, **kwargs: Any) -> tuple[bytes, list[str]]:
        nonlocal rebuild_calls
        with count_lock:
            rebuild_calls += 1
        # Widen the critical section so a broken lock would double-patch.
        time.sleep(0.15)
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(patcher, "_rebuild_asar", counting_rebuild)
    barrier = threading.Barrier(2)
    results: list[tuple[dict[str, Any], int]] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            out = patcher.auto_patch_if_closed(root)
            with results_lock:
                results.append(out)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors, errors
    assert len(results) == 2
    for payload, code in results:
        assert code == 0, payload
        assert payload.get("ok") is True
        assert payload.get("state") == "patched"
        assert payload.get("action") in {"patched", "already_patched"}
    assert rebuild_calls == 1
    status, code = patcher.check_status(root, require_patched=True)
    assert code == 0 and status["patched"] is True and status["up_to_date"] is True


def test_backup_keyed_by_version_or_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, raw1 = _write_install(
        root, version="2.41.1", other=b"vendor-payload-v1-era"
    )
    res1, code1 = patcher.apply_patch(root)
    assert code1 == 0, res1
    b1 = patcher._backup_path_for(
        asar,
        version="2.41.1",
        pristine_sha256=hashlib.sha256(raw1).hexdigest(),
    )
    assert b1.is_file() and b1.read_bytes() == raw1

    legacy = asar.with_name(asar.name + ".advisor.bak")
    legacy.write_bytes(raw1)

    # Vendor update to a new version and archive bytes.
    raw2 = build_asar(
        {"dist/preload.js": BASE_PRELOAD, "dist/other.js": b"vendor-payload-v2-era"},
        version="2.41.3",
    )
    asar.write_bytes(raw2)
    res2, code2 = patcher.apply_patch(root)
    assert code2 == 0, res2
    b2 = patcher._backup_path_for(
        asar,
        version="2.41.3",
        pristine_sha256=hashlib.sha256(raw2).hexdigest(),
    )
    assert b2.is_file() and b2.read_bytes() == raw2
    assert b1 != b2
    assert "2.41.3" in b2.name
    # Old version keyed backup and stale legacy backup are preserved untouched.
    assert b1.read_bytes() == raw1
    assert legacy.read_bytes() == raw1
    assert patcher._backup_path_for(asar, version="2.41.3", pristine_sha256="0" * 64) != b2

    # Deleting the matching-version backup must never fall back to v1 backups.
    b2.unlink()
    assert patcher._find_backup_for_target(asar, version="2.41.3") is None
    patched_v2 = asar.read_bytes()
    restored, restore_code = patcher.restore_patch(root)
    # Without its own backup the restore only strips the overlay block; the
    # v1 backup is never written over a v2 archive.
    assert restore_code == 0 and restored.get("restore_mode") == "strip_only", restored
    assert asar.read_bytes() != raw1
    stripped_raw = asar.read_bytes()
    stripped_header, stripped_base = patcher.parse_asar(stripped_raw)
    stripped_preload = patcher._archive_entry_bytes(
        stripped_raw, stripped_header, stripped_base, "dist/preload.js"
    )
    assert patcher.JS_START_MARKER.encode("utf-8") not in stripped_preload
    assert stripped_preload.rstrip(b"\n") == BASE_PRELOAD.rstrip(b"\n")
    assert (
        patcher._archive_entry_bytes(stripped_raw, stripped_header, stripped_base, "dist/other.js")
        == b"vendor-payload-v2-era"
    )
    assert b1.read_bytes() == raw1
    asar.write_bytes(patched_v2)

    # An already-patched archive lacking a matching backup refuses overwrite.
    stale_block = (
        patcher.JS_START_MARKER.encode("utf-8")
        + b"\n// old overlay bootstrap\n"
        + patcher.JS_END_MARKER.encode("utf-8")
    )
    stale_raw = build_asar(
        {
            "dist/preload.js": BASE_PRELOAD + stale_block + b"\n",
            "dist/other.js": b"vendor-payload-v2-era",
        },
        version="2.41.3",
    )
    asar.write_bytes(stale_raw)
    res3, code3 = patcher.apply_patch(root)
    assert code3 != 0 and res3.get("ok") is False
    error_text = str(res3.get("error") or "").lower()
    assert "backup" in error_text or "missing" in error_text or "refusing" in error_text
    assert asar.read_bytes() == stale_raw


# ---------------------------------------------------------------------------
# Additional Wave 10 coverage: CLI, launcher payload, config, scheduled task
# ---------------------------------------------------------------------------


def test_auto_if_closed_cli_dry_run_quiet_and_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3")

    # Closed + dry-run: report would_patch without modifying the archive.
    dry, dry_code = patcher.auto_patch_if_closed(root, dry_run=True)
    assert dry_code == 0
    assert dry["action"] == "dry_run_would_patch"
    assert dry["would_patch"] is True
    assert dry["dry_run"] is True
    assert asar.read_bytes() == raw

    # Quiet CLI suppresses human output.
    assert patcher.main(["--auto-if-closed", "--dry-run", "--quiet", "--root", str(root)]) == 0
    assert capsys.readouterr().out == ""
    assert asar.read_bytes() == raw

    # JSON CLI includes the unified status fields.
    assert (
        patcher.main(
            ["--auto-if-closed", "--dry-run", "--json", "--quiet", "--root", str(root)]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    for key in (
        "state",
        "ag_version",
        "asar_sha256_short",
        "last_error",
        "next_retry_at",
        "watcher_owner",
    ):
        assert key in payload
    assert payload["ag_version"] == "2.41.3"
    assert len(payload["asar_sha256_short"]) == 12
    assert payload["watcher_owner"] == "auto-if-closed"

    # Running Antigravity: report pending_close and never touch the archive.
    state["running"] = True
    assert patcher.main(["--auto-if-closed", "--root", str(root)]) == 0
    human = capsys.readouterr().out
    assert "State: pending_close" in human
    assert "Watcher: auto-if-closed" in human
    assert "Antigravity process: running" in human
    assert asar.read_bytes() == raw

    # Locked backoff blocks auto mode, while --force resets and applies.
    state["running"] = False
    status, _ = patcher.check_status(root)
    sha = str(status["asar_sha256"])
    patcher.record_patch_failure(sha, max_retries=3, last_error="boom", now=1000.0)
    patcher.record_patch_failure(sha, max_retries=3, last_error="boom", now=2000.0)
    locked = patcher.record_patch_failure(sha, max_retries=3, last_error="boom", now=3000.0)
    assert locked["locked"] is True
    blocked, blocked_code = patcher.auto_patch_if_closed(root)
    assert blocked_code == 0
    assert blocked["state"] == "failed_backoff"
    assert blocked["action"] == "failed_backoff"
    assert asar.read_bytes() == raw

    forced, forced_code = patcher.auto_patch_if_closed(root, force=True)
    assert forced_code == 0, forced
    assert forced["state"] == "patched"
    assert forced["action"] == "patched"
    assert asar.read_bytes() != raw
    cleared = patcher._read_state()
    assert cleared.get("failed_sha256") is None
    assert cleared.get("fail_count") == 0


def test_transient_check_error_recovers_after_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    _asar, _raw = _write_install(root, version="2.41.3")
    real_check = patcher.check_status
    counter = {"n": 0}

    def flaky_check(root_arg: Any = None, *, require_patched: bool = False) -> tuple[dict[str, Any], int]:
        counter["n"] += 1
        if counter["n"] == 1:
            raise RuntimeError("file briefly locked during update")
        return real_check(root_arg, require_patched=require_patched)

    monkeypatch.setattr(patcher, "check_status", flaky_check)
    logger, _records = _capture_logger(f"transient.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root, settle_s=10.0, watch_interval_s=20.0, logger=logger
    )
    first = watcher.run_once(now=1000.0)
    assert first["state"] == "unknown"
    assert counter["n"] == 1
    recovered = watcher.run_once(now=1011.0)
    assert recovered["state"] == "patched", recovered
    assert counter["n"] == 2


def test_blocked_running_race_waits_without_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3")

    def blocked_apply(root_arg: Any = None, *, force: bool = False, **kwargs: Any) -> tuple[dict[str, Any], int]:
        return {
            "ok": False,
            "action": "blocked_running",
            "antigravity_running": True,
            "error": "Antigravity is currently running",
        }, 1

    monkeypatch.setattr(patcher, "apply_patch", blocked_apply)
    payload, code = patcher.auto_patch_if_closed(root)
    assert code == 0
    assert payload["state"] == "pending_close"
    assert payload["action"] == "waiting_running"
    saved = patcher._read_state()
    assert saved.get("failed_sha256") is None
    assert saved.get("fail_count", 0) == 0

    logger, _records = _capture_logger(f"blocked.{tmp_path.name}")
    watcher = OverlayPatchWatcher(
        root=root, settle_s=10.0, watch_interval_s=20.0, logger=logger
    )
    assert watcher.run_once(now=1000.0)["state"] == "unknown"
    waited = watcher.run_once(now=1011.0)
    assert waited["state"] == "pending_close"
    assert waited["detail"] == "waiting_for_antigravity_exit"
    saved_after = patcher._read_state()
    assert saved_after.get("failed_sha256") is None
    assert saved_after.get("fail_count", 0) == 0
    assert asar.read_bytes() == raw


def test_launcher_preflight_payload_pending_close_and_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _isolate(monkeypatch, tmp_path, running=True)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3")
    monkeypatch.setenv("AG_ADVISOR_AG_ROOT", str(root))
    from scripts import start_advisor as launcher

    payload = launcher.get_overlay_patch_preflight_payload()
    assert payload["ok"] is True
    assert payload["state"] == "pending_close"
    assert payload["ag_version"] == "2.41.3"
    assert len(payload["asar_sha256_short"]) == 12
    assert payload["watcher_owner"] == "launcher-preflight"
    assert payload["antigravity_running"] is True

    monkeypatch.setenv("AG_ADVISOR_DISABLE_AG_PATCH_WATCH", "1")
    assert launcher._overlay_patch_preflight() == "disabled"
    assert launcher.get_overlay_patch_preflight_payload()["state"] == "disabled"
    monkeypatch.delenv("AG_ADVISOR_DISABLE_AG_PATCH_WATCH", raising=False)

    capsys.readouterr()
    assert launcher._overlay_patch_preflight() == "waiting_for_antigravity_exit"
    out = capsys.readouterr().out
    assert "state=pending_close" in out
    assert "Antigravity 2.41.3" in out
    assert "sha=" in out
    assert asar.read_bytes() == raw


def test_watcher_config_flags_honored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(monkeypatch, tmp_path, running=False)
    root = tmp_path / "ag"
    asar, raw = _write_install(root, version="2.41.3")
    cfg = SimpleNamespace(
        overlay_auto_patch_enabled=False,
        overlay_watch_interval_s=20,
        overlay_patch_settle_s=10,
        overlay_patch_max_retries_per_hash=3,
    )
    logger, _records = _capture_logger(f"cfg.{tmp_path.name}")
    watcher = OverlayPatchWatcher(config=cfg, root=root, logger=logger)
    assert watcher.enabled is False
    assert watcher.watch_interval_s == 20.0
    assert watcher.settle_s == 10.0
    assert watcher.max_retries_per_hash == 3

    assert watcher.run_once(now=1000.0)["state"] == "unknown"
    disabled = watcher.run_once(now=1011.0)
    assert disabled["state"] == "unknown"
    assert disabled["detail"] == "auto_patch_disabled"
    assert asar.read_bytes() == raw

    from daemon.config import AdvisorConfig

    fields = AdvisorConfig.model_fields
    assert fields["overlay_auto_patch_enabled"].default is True
    assert fields["overlay_watch_interval_s"].default == 20
    assert fields["overlay_patch_settle_s"].default == 10
    assert fields["overlay_patch_max_retries_per_hash"].default == 3
    example = json.loads(
        (Path(__file__).resolve().parent.parent / "config.example.json").read_text(encoding="utf-8")
    )
    assert example["overlay_auto_patch_enabled"] is True
    assert example["overlay_watch_interval_s"] == 20
    assert example["overlay_patch_settle_s"] == 10
    assert example["overlay_patch_max_retries_per_hash"] == 3


def test_register_patch_task_xml_and_schtasks_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import register_patch_task as rpt

    script_path = tmp_path / "scripts" / "patch_ag_workbench.py"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text("# stub\n", encoding="utf-8")
    xml_text = rpt.build_task_xml(
        task_name="AgAdvisor-OverlayPatchCheck",
        script_path=script_path,
        root=r"C:\Program Files\Antigravity & Tools",
        python_executable=r"C:\Python313\pythonw.exe",
        interval_minutes=30,
        working_directory=tmp_path,
        user_id=r"DESKTOP\Chirnelle",
        start_boundary="2026-12-18T18:00:00+08:00",
    )
    assert xml_text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    pxml = ET.fromstring(xml_text.encode("utf-16"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert pxml.tag.endswith("Task")
    assert pxml.findtext(".//t:LogonTrigger/t:Enabled", namespaces=ns) == "true"
    assert pxml.findtext(".//t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns) == "PT30M"
    assert pxml.findtext(".//t:TimeTrigger/t:Enabled", namespaces=ns) == "true"
    assert pxml.findtext(".//t:Principal/t:LogonType", namespaces=ns) == "InteractiveToken"
    assert pxml.findtext(".//t:Principal/t:RunLevel", namespaces=ns) == "LeastPrivilege"
    assert pxml.findtext(".//t:Settings/t:Hidden", namespaces=ns) == "true"
    assert pxml.findtext(".//t:Settings/t:MultipleInstancesPolicy", namespaces=ns) == "IgnoreNew"

    command = pxml.findtext(".//t:Exec/t:Command", namespaces=ns) or ""
    arguments = pxml.findtext(".//t:Exec/t:Arguments", namespaces=ns) or ""
    cwd = pxml.findtext(".//t:Exec/t:WorkingDirectory", namespaces=ns) or ""
    assert command.endswith("pythonw.exe")
    assert "--auto-if-closed" in arguments
    assert "--quiet" in arguments
    assert "--root" in arguments
    assert "Antigravity & Tools" in arguments
    assert "--force" not in arguments
    assert Path(cwd).resolve() == tmp_path.resolve()

    calls: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = "OK"
        stderr = ""

    def fake_run(args_seq: Any) -> _Proc:
        calls.append(list(args_seq))
        return _Proc()

    monkeypatch.setattr(rpt, "_run_schtasks", fake_run)

    assert rpt.main(["--dry-run", "--task-name", "TestTask", "--root", r"C:\AG"]) == 0
    out = capsys.readouterr().out
    assert calls == []
    assert "<Task" in out and "TestTask" in out

    assert rpt.main(["--install", "--task-name", "TestTask", "--root", r"C:\AG"]) == 0
    create_call = calls[-1]
    assert create_call[0] == "/Create"
    assert "/TN" in create_call and "TestTask" in create_call
    assert "/XML" in create_call and "/F" in create_call
    xml_arg = create_call[create_call.index("/XML") + 1]
    assert not Path(xml_arg).exists()

    assert rpt.main(["--remove", "--task-name", "TestTask"]) == 0
    assert calls[-1] == ["/Delete", "/TN", "TestTask", "/F"]


def test_overlay_and_pwa_patch_hint_wiring() -> None:
    repo = Path(__file__).resolve().parent.parent
    daemon_src = (repo / "daemon" / "main.py").read_text(encoding="utf-8")
    assert '"overlay_patch": self.get_patch_status()' in daemon_src
    assert 'snapshot["overlay_patch"] = patch_status' in daemon_src

    overlay_src = (repo / "ui" / "overlay" / "src" / "main.jsx").read_text(encoding="utf-8")
    assert "showPatchHint" in overlay_src
    assert "msg.overlay_patch" in overlay_src
    assert "patch-hint-row" in overlay_src
    assert "未打补丁" in overlay_src
    bundle = (repo / "daemon" / "static" / "overlay" / "bundle.js").read_text(
        encoding="utf-8", errors="replace"
    )
    assert "patch-hint-row" in bundle
    assert "overlay_patch" in bundle

    content_src = (repo / "browser_bridge" / "content.js").read_text(encoding="utf-8")
    assert "shellPatchHintText" in content_src
    assert "dismiss_patch_hint" in content_src
    assert "shell_state.overlay_patch" in content_src


def test_state_home_override_scopes_patcher_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AG_ADVISOR_HOME", raising=False)
    monkeypatch.delenv("AG_ADVISOR_PATCH_STATE", raising=False)
    monkeypatch.delenv("AG_ADVISOR_PATCH_LOCK", raising=False)
    scoped = tmp_path / "scoped_home"
    with patcher.state_home_override(scoped):
        assert patcher.state_path() == scoped / "antigravity_patch" / "state.json"
        assert patcher.lock_path().parent == scoped / "antigravity_patch"
        patcher._write_state({"scoped_probe": True})
        assert (scoped / "antigravity_patch" / "state.json").is_file()
    assert patcher._advisor_home() != scoped

