"""Background watcher that restores the Antigravity overlay patch after updates.

The watcher is owned by the Advisor daemon.  It never closes or restarts
Antigravity: when Antigravity is running with an outdated/missing patch it stays
in ``pending_close`` mode, waits for a stable archive and the configured settle
window after exit, then patches once under the shared single-writer lock.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from scripts import patch_ag_workbench as _default_patcher


class OverlayPatchWatcher:
    """Poll Antigravity's app.asar and recover the overlay patch safely."""

    def __init__(
        self,
        *,
        config: Any | None = None,
        root: str | Path | None = None,
        state_home: str | Path | None = None,
        patcher: Any | None = None,
        enabled: bool | None = None,
        watch_interval_s: float | None = None,
        settle_s: float | None = None,
        max_retries_per_hash: int | None = None,
        logger: logging.Logger | None = None,
        clock: Any | None = None,
        watcher_owner: str = "daemon",
    ) -> None:
        self.config = config
        self.root = root
        self.state_home = (
            Path(state_home).expanduser()
            if state_home is not None and str(state_home).strip()
            else None
        )
        self.patcher = patcher or _default_patcher
        self.logger = logger or logging.getLogger("advisor.patch_watcher")
        self.watcher_owner = watcher_owner
        self.enabled = bool(
            getattr(config, "overlay_auto_patch_enabled", True)
            if enabled is None
            else enabled
        )
        interval = (
            watch_interval_s
            if watch_interval_s is not None
            else getattr(config, "overlay_watch_interval_s", 20.0)
        )
        settle = (
            settle_s
            if settle_s is not None
            else getattr(config, "overlay_patch_settle_s", 10.0)
        )
        retries = (
            max_retries_per_hash
            if max_retries_per_hash is not None
            else getattr(config, "overlay_patch_max_retries_per_hash", 3)
        )
        self.watch_interval_s = max(0.05, float(interval))
        self.settle_s = max(0.0, float(settle))
        self.max_retries_per_hash = max(1, int(retries))
        self.clock = clock or time.time

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._cached_fp_key: Any = None
        self._cached_fp: dict[str, Any] | None = None
        self._cached_status: dict[str, Any] | None = None
        self._probe_fp_key: Any = None
        self._probe_since: float | None = None
        self._probe_count = 0
        self._stable = False
        self._was_running: bool | None = None
        self._exit_since: float | None = None
        self._last_log_key: tuple[Any, ...] | None = None
        self._status: dict[str, Any] = {
            "ok": True,
            "state": "unknown",
            "ag_version": None,
            "asar_sha256": "",
            "asar_sha256_short": "",
            "last_error": None,
            "next_retry_at": None,
            "watcher_owner": self.watcher_owner,
            "enabled": self.enabled,
            "antigravity_running": False,
            "patched": False,
            "up_to_date": False,
            "mode": None,
            "root": None,
            "fail_count": 0,
            "max_retries_per_hash": self.max_retries_per_hash,
            "detail": None,
            "updated_at": self._utc_now(),
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="advisor-patch-watcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.5)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:  # defensive: never kill the daemon watcher
                try:
                    self.logger.debug("overlay patch watcher tick error: %s", exc)
                except Exception:
                    pass
            wait_s = self._sleep_interval()
            if self._stop_event.wait(wait_s):
                break

    def _sleep_interval(self) -> float:
        state = self.get_status().get("state")
        if state in {"pending_close", "unknown"}:
            return min(self.watch_interval_s, 5.0)
        return self.watch_interval_s

    # ------------------------------------------------------------------
    # Core tick
    # ------------------------------------------------------------------
    def _utc_now(self) -> str:
        helper = getattr(self.patcher, "_utc_now", None)
        if callable(helper):
            try:
                return str(helper())
            except Exception:
                pass
        from datetime import datetime, timezone

        return (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def _fingerprint_key(self, fp: dict[str, Any]) -> Any:
        mode = fp.get("mode")
        if mode == "asar":
            return (
                mode,
                fp.get("target"),
                fp.get("size"),
                fp.get("mtime_ns"),
                bool(fp.get("readable")),
            )
        if mode == "directory":
            return (mode, tuple(tuple(item) for item in fp.get("targets") or []), bool(fp.get("readable")))
        return (mode, bool(fp.get("readable")))

    def run_once(self, now: float | None = None) -> dict[str, Any]:
        ts = float(now) if now is not None else float(self.clock())
        override = getattr(self.patcher, "state_home_override", None)
        if self.state_home is not None and callable(override):
            with override(self.state_home):
                return self._run_once_impl(ts)
        return self._run_once_impl(ts)

    def _run_once_impl(self, ts: float) -> dict[str, Any]:
        resolved = self.patcher.resolve_ag_root(self.root)
        running = bool(self.patcher.is_antigravity_running(resolved))

        if running:
            self._was_running = True
            self._exit_since = None
        elif self._was_running is True:
            self._was_running = False
            self._exit_since = ts
        elif self._was_running is None:
            self._was_running = False

        fp = self.patcher.quick_fingerprint(resolved)
        fp_key = self._fingerprint_key(fp)
        readable = bool(fp.get("readable", False))
        fingerprint_changed = fp_key != self._cached_fp_key
        if fingerprint_changed or self._cached_status is None:
            self._cached_fp_key = fp_key
            self._cached_fp = dict(fp)
            self._probe_fp_key = fp_key
            self._probe_since = ts
            self._probe_count = 1
            self._stable = False
            try:
                status, _code = self.patcher.check_status(resolved)
            except Exception as exc:
                status = {
                    "ok": False,
                    "mode": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "antigravity_running": running,
                }
            self._cached_status = {**status, "antigravity_running": running}
        else:
            if fp_key == self._probe_fp_key:
                self._probe_count += 1
            else:
                self._probe_fp_key = fp_key
                self._probe_since = ts
                self._probe_count = 1
                self._stable = False
            if (
                not self._stable
                and fp.get("mode") != "missing"
                and readable
                and self._probe_count >= 2
                and self._probe_since is not None
                and (ts - self._probe_since) >= self.settle_s
            ):
                self._stable = True
            cached_ok = bool((self._cached_status or {}).get("ok", True))
            cached_mode = (self._cached_status or {}).get("mode")
            if (
                self._cached_status is None
                or not cached_ok
                or cached_mode in {"error", "unknown"}
            ):
                try:
                    status, _code = self.patcher.check_status(resolved)
                except Exception as exc:
                    status = {
                        "ok": False,
                        "mode": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                        "antigravity_running": running,
                    }
                self._cached_status = {**status, "antigravity_running": running}
            else:
                self._cached_status = {**self._cached_status, "antigravity_running": running}

        base_status = dict(self._cached_status or {})
        base_status["antigravity_running"] = running
        removed_by_user = getattr(self.patcher, "removed_by_user", None)
        removed = bool(callable(removed_by_user) and removed_by_user())
        if base_status.get("mode") == "asar" and not removed:
            # Keep the shared mod registration current so whichever tool owns
            # app.asar can compose the overlay.  Cheap and idempotent.
            register = getattr(self.patcher, "ensure_overlay_registration", None)
            if callable(register):
                try:
                    register()
                except Exception:
                    pass
        build = getattr(self.patcher, "build_patch_status", None)
        if callable(build):
            summary = build(base_status, watcher_owner=self.watcher_owner)
        else:
            summary = {
                "ok": bool(base_status.get("ok", True)),
                "state": "patched"
                if base_status.get("patched") and base_status.get("up_to_date")
                else ("pending_close" if running else "unknown"),
                "ag_version": base_status.get("antigravity_version"),
                "asar_sha256": str(base_status.get("asar_sha256") or ""),
                "asar_sha256_short": str(base_status.get("asar_sha256") or "")[:12],
                "last_error": base_status.get("error"),
                "next_retry_at": None,
                "watcher_owner": self.watcher_owner,
                "antigravity_running": running,
                "patched": bool(base_status.get("patched")),
                "up_to_date": bool(base_status.get("up_to_date")),
                "mode": base_status.get("mode"),
                "root": str(resolved),
                "fail_count": 0,
                "max_retries_per_hash": self.max_retries_per_hash,
            }

        asar_sha = str(base_status.get("asar_sha256") or "")
        backoff_fn = getattr(self.patcher, "backoff_status", None)
        backoff: dict[str, Any]
        if callable(backoff_fn):
            backoff = backoff_fn(
                asar_sha, max_retries=self.max_retries_per_hash, now=ts
            )
        else:
            backoff = {
                "active": False,
                "locked": False,
                "remaining_s": 0.0,
                "fail_count": 0,
                "next_retry_at": None,
            }

        state = str(summary.get("state") or "unknown")
        last_error = summary.get("last_error")
        next_retry_at = summary.get("next_retry_at")
        fail_count = int(backoff.get("fail_count") or summary.get("fail_count") or 0)
        detail: str | None = None

        patched = bool(base_status.get("patched") and base_status.get("up_to_date"))
        mode = base_status.get("mode")
        ok = bool(base_status.get("ok", True))

        if not ok or mode in {"missing", "error", "unknown"}:
            state = "unknown"
            last_error = base_status.get("error") or last_error
        elif patched:
            state = "patched"
            last_error = None
            next_retry_at = None
            fail_count = 0
            self._exit_since = None
        elif base_status.get("managed_by"):
            # Another tool owns app.asar: never write it; it composes our
            # registered fragment the next time it deploys.
            state = "pending_owner"
            detail = f"managed_by_owner:{base_status.get('managed_by')}"
            last_error = None
            next_retry_at = None
            fail_count = 0
        elif backoff.get("locked"):
            state = "failed_backoff"
            next_retry_at = None
            last_error = last_error or "patch retry budget exhausted for current asar hash"
        elif running:
            state = "pending_close"
            last_error = None
            next_retry_at = None
            detail = "waiting_for_antigravity_exit"
        elif not self._stable:
            state = "unknown"
            detail = "waiting_for_stable_archive"
            last_error = None
        elif self._exit_since is not None and (ts - self._exit_since) < self.settle_s:
            state = "pending_close"
            detail = "settle_window"
            last_error = None
        elif removed or not self.enabled:
            state = "unknown"
            detail = "removed_by_user" if removed else "auto_patch_disabled"
            last_error = None
        elif float(backoff.get("remaining_s") or 0.0) > 0:
            state = "failed_backoff"
            next_retry_at = backoff.get("next_retry_at")
        else:
            state = "patching"
            detail = "applying_patch"
            payload, code = self._apply_patch(resolved)
            if code == 0 and payload.get("action") == "deferred_to_owner":
                state = "pending_owner"
                detail = f"managed_by_owner:{payload.get('managed_by')}"
                last_error = None
                next_retry_at = None
                fail_count = 0
                self._cached_status = {
                    **base_status,
                    **{k: v for k, v in payload.items() if not k.startswith("_")},
                    "antigravity_running": running,
                }
            elif code == 0 and payload.get("ok"):
                clear = getattr(self.patcher, "clear_patch_failures", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception:
                        pass
                state = "patched"
                last_error = None
                next_retry_at = None
                fail_count = 0
                self._cached_status = {
                    **base_status,
                    **{k: v for k, v in payload.items() if not k.startswith("_")},
                    "patched": True,
                    "up_to_date": True,
                    "antigravity_running": False,
                }
                asar_sha = str(payload.get("asar_sha256") or asar_sha)
            elif payload.get("action") == "blocked_running" or payload.get("antigravity_running"):
                state = "pending_close"
                last_error = None
                next_retry_at = None
                detail = "waiting_for_antigravity_exit"
                running = True
                self._was_running = True
                self._exit_since = None
                self._cached_status = {**base_status, "antigravity_running": True}
            else:
                error = str(
                    payload.get("error") or payload.get("action") or "patch failed"
                )
                failure = self._record_failure(asar_sha, error, ts)
                state = "failed_backoff"
                last_error = error
                fail_count = int(failure.get("fail_count") or fail_count + 1)
                next_retry_at = failure.get("next_retry_at")
                detail = "patch_failed"

        summary.update(
            {
                "state": state,
                "asar_sha256": asar_sha,
                "asar_sha256_short": asar_sha[:12],
                "last_error": last_error,
                "next_retry_at": next_retry_at,
                "watcher_owner": self.watcher_owner,
                "enabled": self.enabled,
                "antigravity_running": running,
                "fail_count": fail_count,
                "max_retries_per_hash": self.max_retries_per_hash,
                "detail": detail,
                "root": str(resolved),
                "updated_at": self._utc_now(),
            }
        )
        self._set_status(summary)
        self._log_state(summary, ts)
        return dict(summary)

    def _apply_patch(self, resolved: Path) -> tuple[dict[str, Any], int]:
        try:
            result, code = self.patcher.apply_patch(resolved)
            if not isinstance(result, dict):
                return {"ok": False, "error": "invalid patch result"}, 1
            return result, int(code)
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "action": "error"}, 1

    def _record_failure(self, asar_sha: str, error: str, ts: float) -> dict[str, Any]:
        record = getattr(self.patcher, "record_patch_failure", None)
        if callable(record):
            try:
                return record(
                    asar_sha,
                    max_retries=self.max_retries_per_hash,
                    last_error=error,
                    now=ts,
                )
            except Exception:
                pass
        return {"fail_count": 1, "next_retry_at": None}

    def _set_status(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._status = dict(payload)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _log_state(self, payload: dict[str, Any], ts: float) -> None:
        key = (
            payload.get("state"),
            payload.get("ag_version"),
            payload.get("asar_sha256_short"),
            bool(payload.get("patched")),
            bool(payload.get("up_to_date")),
            int(payload.get("fail_count") or 0),
        )
        if key != self._last_log_key:
            self._last_log_key = key
            level = logging.WARNING if payload.get("state") == "failed_backoff" else logging.INFO
            try:
                self.logger.log(
                    level,
                    "overlay patch state=%s version=%s sha=%s fail_count=%s owner=%s detail=%s",
                    payload.get("state"),
                    payload.get("ag_version") or "unknown",
                    payload.get("asar_sha256_short") or "-",
                    payload.get("fail_count"),
                    self.watcher_owner,
                    payload.get("detail") or "-",
                )
            except Exception:
                pass
            write_state = getattr(self.patcher, "_write_state", None)
            if callable(write_state):
                try:
                    write_state(
                        {
                            "watcher_owner": self.watcher_owner,
                            "watcher_state": payload.get("state"),
                            "watcher_detail": payload.get("detail"),
                            "watcher_updated_at": payload.get("updated_at"),
                            "watcher_poll_ts": ts,
                            "ag_version": payload.get("ag_version") or payload.get("antigravity_version"),
                            "antigravity_version": payload.get("antigravity_version") or payload.get("ag_version"),
                            "asar_sha256": str(payload.get("asar_sha256") or ""),
                            "asar_sha256_short": payload.get("asar_sha256_short")
                            or str(payload.get("asar_sha256") or "")[:12],
                            "patched": bool(payload.get("patched")),
                            "up_to_date": bool(payload.get("up_to_date")),
                            "last_error": payload.get("last_error"),
                            "next_retry_at": payload.get("next_retry_at"),
                        }
                    )
                except Exception:
                    pass
        else:
            try:
                self.logger.debug(
                    "overlay patch poll unchanged state=%s version=%s sha=%s",
                    payload.get("state"),
                    payload.get("ag_version") or "unknown",
                    payload.get("asar_sha256_short") or "-",
                )
            except Exception:
                pass
