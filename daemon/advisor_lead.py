"""REQ-010: Gemini-lead (BOSS) coordinator on the local daemon side.

Bridges the local daemon loop/mode layer to the Hub advisor coordinator over
loopback using the Hub runtime.json token. No background pollers or idle
timers: Hub calls happen only on explicit user actions, MCP tool calls,
mode transitions, or best-effort lazy reconciliation of pending exits.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from daemon.config import WorkspaceNotAllowedError, compute_hub_workspace_id, compute_workspace_id
from daemon.desktop_store import DesktopStore
from daemon.directive_store import (
    DIRECTIVE_DEFAULT_TTL_SECONDS,
    FORGED_CONFIRMATION_KEYS,
    DirectiveError,
    DirectiveStore,
    normalize_collab_mode,
    parse_iso,
    utc_now_iso,
)
from daemon.redactor import redact_secrets, redact_value

HUB_RUNTIME_MAX_BYTES = 8192
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HUB_LEAD_ENTER_TIMEOUT_SEC = 3.5
HUB_DEFAULT_TIMEOUT_SEC = 2.5
HUB_WAKE_TIMEOUT_SEC = 2.0


class AdvisorHubError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 503,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status_code = int(status_code)
        self.details = dict(details or {})


@dataclass(frozen=True)
class HubRuntime:
    base_url: str
    port: int
    token: str = field(repr=False)


def default_hub_runtime_path() -> Path:
    explicit = os.environ.get("AGY_HUB_RUNTIME_PATH")
    if explicit and explicit.strip():
        return Path(explicit).expanduser()
    data_dir = os.environ.get("AGY_HUB_DATA_DIR")
    if data_dir and data_dir.strip():
        return Path(data_dir).expanduser() / "hub" / "runtime.json"
    return Path.home() / ".gemini" / "antigravity" / "hub" / "runtime.json"


def discover_hub_runtime(path: str | os.PathLike[str] | None = None) -> HubRuntime | None:
    """Read Hub runtime.json safely: regular file, no symlink, <=8KB, loopback."""
    runtime_path = Path(path).expanduser() if path is not None else default_hub_runtime_path()
    try:
        st = os.lstat(runtime_path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size <= 0 or st.st_size > HUB_RUNTIME_MAX_BYTES:
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(runtime_path), flags)
        try:
            raw = os.read(fd, HUB_RUNTIME_MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(raw) > HUB_RUNTIME_MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    host = str(data.get("host") or "127.0.0.1").strip()
    if host not in LOOPBACK_HOSTS:
        return None
    port = data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    token = data.get("token")
    if not isinstance(token, str):
        return None
    token_clean = token.strip()
    if not token_clean or len(token_clean) > 512 or any(ord(ch) < 0x21 for ch in token_clean):
        return None
    return HubRuntime(base_url=f"http://127.0.0.1:{port}", port=port, token=token_clean)


class HubAdvisorClient:
    def __init__(self, *, runtime_provider: Any = discover_hub_runtime, opener: Any = None) -> None:
        self._runtime_provider = runtime_provider
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float = HUB_DEFAULT_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        runtime = self._runtime_provider()
        if runtime is None:
            raise AdvisorHubError("HUB_OFFLINE", "Hub runtime.json is unavailable", status_code=503)
        data = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {runtime.token}",
        }
        if body is not None:
            data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{runtime.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read(262144)
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            raw_err = b""
            try:
                raw_err = exc.read(16384)
            except Exception:
                raw_err = b""
            code = f"HTTP_{status}"
            message = f"Hub request failed with HTTP {status}"
            route_missing = status == 404
            try:
                parsed_err = json.loads(raw_err.decode("utf-8", errors="replace"))
                if isinstance(parsed_err, dict):
                    raw_code = parsed_err.get("error") or parsed_err.get("code")
                    if isinstance(raw_code, str) and raw_code.strip():
                        code = raw_code.strip()[:80]
                    raw_msg = parsed_err.get("message") or parsed_err.get("error")
                    if isinstance(raw_msg, str) and raw_msg.strip():
                        message = raw_msg.strip()[:500]
            except (ValueError, UnicodeDecodeError):
                pass
            if route_missing and code.strip().lower() in ("http_404", "not_found", "404"):
                route_only = path.split("?", 1)[0]
                raise AdvisorHubError(
                    "HUB_ROUTE_NOT_FOUND",
                    (
                        f"Hub route {route_only} was not found (HTTP 404). The running Hub may be a "
                        "stale embedded build or old dist; rebuild/restart the standalone Hub so "
                        "/_hub/advisor/* routes are served."
                    ),
                    status_code=404,
                    details={"route": route_only, "hub_status": status, "hub_code": code},
                ) from None
            raise AdvisorHubError(
                code,
                redact_secrets(message),
                status_code=status or 502,
                details={"route": path.split("?", 1)[0], "hub_status": status, "hub_code": code},
            ) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
            raise AdvisorHubError("HUB_OFFLINE", "Hub is unreachable", status_code=503) from None
        if status == 204 or not raw:
            return {"ok": True, "status": status}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise AdvisorHubError("HUB_INVALID_RESPONSE", "Hub returned invalid JSON", status_code=502) from None
        if not isinstance(parsed, dict):
            raise AdvisorHubError("HUB_INVALID_RESPONSE", "Hub returned an unexpected payload", status_code=502)
        return parsed

    def lead_enter(self, session_id: str, workspace_path: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/_hub/advisor/lead/enter",
            {"sessionId": session_id, "workspacePath": workspace_path},
            timeout=HUB_LEAD_ENTER_TIMEOUT_SEC,
        )

    def lead_exit(
        self,
        session_id: str,
        workspace_path: str,
        previous_architecture: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "sessionId": session_id,
            "workspacePath": workspace_path,
            "restoreArchitecture": True,
        }
        if previous_architecture:
            body["previousArchitecture"] = dict(previous_architecture)
        return self._request("POST", "/_hub/advisor/lead/exit", body)

    def lead_register_fork(
        self,
        parent_session_id: str,
        fork_session_id: str,
        workspace_path: str,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/_hub/advisor/lead/register-fork",
            {
                "parentSessionId": parent_session_id,
                "forkSessionId": fork_session_id,
                "workspacePath": workspace_path,
            },
        )

    def wake(self, directive_id: str, workspace_path: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/_hub/advisor/wake",
            {"directiveId": directive_id, "workspacePath": workspace_path},
            timeout=HUB_WAKE_TIMEOUT_SEC,
        )

    def get_facts(self, session_id: str | None = None) -> dict[str, Any]:
        path = "/_hub/advisor/facts"
        sid = str(session_id or "").strip()
        if sid:
            path += "?" + urllib.parse.urlencode({"sessionId": sid})
        return self._request("GET", path)

    def push_facts(self, session_id: str | None = None) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        body = {"sessionId": sid} if sid else {}
        return self._request("POST", "/_hub/advisor/push-facts", body)


def _find_forged_keys(value: Any, depth: int = 0) -> list[str]:
    found: list[str] = []
    if depth > 8:
        return found
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key).strip()
            if key.lower() in FORGED_CONFIRMATION_KEYS:
                found.append(key)
            elif isinstance(item, (Mapping, list, tuple)):
                found.extend(_find_forged_keys(item, depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (Mapping, list, tuple)):
                found.extend(_find_forged_keys(item, depth + 1))
    return found


def _load_scope_ids(row: Mapping[str, Any] | None) -> list[str]:
    if not row:
        return []
    raw = row.get("session_ids_json")
    try:
        data = json.loads(str(raw or "[]"))
    except (ValueError, TypeError):
        data = []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        sid = str(item or "").strip()
        if sid and sid not in out:
            out.append(sid)
    ag_sid = str(row.get("ag_session_id") or "").strip()
    if ag_sid and ag_sid not in out:
        out.append(ag_sid)
    return out


def _load_previous_architecture(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    try:
        data = json.loads(str(row.get("previous_architecture_json") or "{}"))
    except (ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _exit_previous_payload(prev: Mapping[str, Any]) -> dict[str, Any]:
    """Convert stored enter previousArchitecture into Hub leadExit's payload shape."""
    if "architecture" in prev and "sessionArchitecture" not in prev:
        return {
            "hadOverride": bool(prev.get("hadOverride")),
            "architecture": prev.get("architecture"),
        }
    return {
        "hadOverride": bool(prev.get("hadOverride")),
        "architecture": prev.get("sessionArchitecture"),
    }


class AdvisorLeadManager:
    META_FULL_AUTO_MODE = "req010.full_auto_mode"

    def __init__(self, daemon: Any, *, client: HubAdvisorClient | None = None) -> None:
        self.daemon = daemon
        self.store: DirectiveStore = daemon.directive_store
        self.client = client or HubAdvisorClient()
        self._lock = threading.RLock()
        self._directive_cond = threading.Condition()
        self._writer_directives: set[str] = set()  # claimed the desktop writer slot

    def _notify_directive_ready(self) -> None:
        with self._directive_cond:
            self._directive_cond.notify_all()

    def get_full_auto_mode(self) -> bool:
        try:
            if bool(getattr(getattr(self.daemon, "config", None), "auto_release_directives", False)):
                return True
            return str(self.daemon.db.get_daemon_meta(self.META_FULL_AUTO_MODE) or "0").strip() == "1"
        except Exception:
            return False

    def _full_auto_effective(self) -> bool:
        return self.get_full_auto_mode() and not self._paused()

    def set_full_auto_mode(self, enabled: bool) -> dict[str, Any]:
        flag = bool(enabled)
        try:
            self.daemon.db.set_daemon_meta(self.META_FULL_AUTO_MODE, "1" if flag else "0")
        except Exception:
            pass
        self._notify_directive_ready()
        return {"ok": True, "full_auto_mode": flag}

    def _sync_boss_state(
        self,
        *,
        collab_mode: str,
        advisor_session_id: str = "",
        ag_session_id: str = "",
        workspace_path: str = "",
    ) -> None:
        try:
            from daemon.boss_state import sync_boss_state

            sync_boss_state(
                self.daemon.config,
                collab_mode=collab_mode,
                advisor_session_id=advisor_session_id,
                ag_session_id=ag_session_id,
                workspace_path=workspace_path,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _paused(self) -> bool:
        try:
            return bool(self.daemon.kill_switch.is_paused())
        except Exception:
            try:
                return bool(getattr(self.daemon.config, "paused_writes", False))
            except Exception:
                return False

    def _canonical_workspace(self, workspace_path: Any) -> tuple[Path, str]:
        try:
            resolved = self.daemon.config.ensure_allowed_workspace(workspace_path)
        except WorkspaceNotAllowedError as exc:
            raise AdvisorHubError("WORKSPACE_NOT_ALLOWED", str(exc), status_code=403) from None
        except Exception:
            raise AdvisorHubError("WORKSPACE_NOT_ALLOWED", "workspace path is invalid", status_code=403) from None
        return Path(resolved), compute_hub_workspace_id(resolved)

    def _allowed_workspace_for_id(self, workspace_id: str | None) -> tuple[str, str] | None:
        """Resolve either a Hub workspace id or the legacy daemon id to (path, hub_id)."""

        wid = str(workspace_id or "").strip()
        if not wid:
            return None
        lowered = wid.lower()
        for allowed in self.daemon.config.allowed_workspaces:
            try:
                resolved = self.daemon.config.ensure_allowed_workspace(allowed)
            except Exception:
                continue
            hub_id = compute_hub_workspace_id(resolved)
            legacy_id = compute_workspace_id(resolved)
            if lowered in (hub_id.lower(), legacy_id.lower()):
                return str(resolved), hub_id
        try:
            for row in self.store.list_active_lead_sessions(include_exit_pending=True):
                if str(row.get("workspace_id") or "").strip().lower() == lowered:
                    path = str(row.get("workspace_path") or "").strip()
                    if not path:
                        continue
                    try:
                        resolved = self.daemon.config.ensure_allowed_workspace(path)
                    except Exception:
                        continue
                    return str(resolved), compute_hub_workspace_id(resolved)
        except Exception:
            pass
        return None

    @staticmethod
    def _same_workspace(a: Any, b: Any) -> bool:
        try:
            ra = os.path.normcase(os.path.realpath(str(a)))
            rb = os.path.normcase(os.path.realpath(str(b)))
        except OSError:
            ra = os.path.normcase(os.path.abspath(str(a)))
            rb = os.path.normcase(os.path.abspath(str(b)))
        return ra == rb

    def _desktop_writer_binding(
        self, store: DesktopStore, workspace_path: str, advisor_session_id: str = ""
    ) -> dict[str, Any] | None:
        binding = None
        if advisor_session_id:
            candidate = store.find_binding_by_session(advisor_session_id)
            if candidate and self._same_workspace(candidate.get("workspace_path") or "", workspace_path):
                binding = candidate
        if binding is None:
            binding = store.find_binding_by_workspace(str(workspace_path))
        return binding

    def _desktop_writer_check(
        self, workspace_path: str, advisor_session_id: str = ""
    ) -> tuple[DesktopStore | None, dict[str, Any] | None]:
        if not workspace_path:
            return None, None
        try:
            store = DesktopStore(self.daemon.db)
            binding = self._desktop_writer_binding(store, workspace_path, advisor_session_id)
        except sqlite3.OperationalError:
            return None, None
        if binding is None:
            return store, None
        writer = str(binding.get("active_writer") or "none").strip().lower()
        if writer == "local_user":
            raise DirectiveError(
                "USER_TAKEN_OVER", "local user has taken over this workspace", status_code=423
            )
        if writer == "gemini":
            raise DirectiveError(
                "WORKSPACE_BUSY_BY_GEMINI",
                "Gemini desktop is currently writing to this workspace",
                status_code=409,
            )
        return store, binding

    def _desktop_writer_acquire(self, workspace_path: str, advisor_session_id: str = "") -> bool:
        store, binding = self._desktop_writer_check(workspace_path, advisor_session_id)
        if store is None or binding is None:
            return False
        if str(binding.get("active_writer") or "none").strip().lower() != "none":
            return False
        try:
            return store.swap_writer(str(binding["binding_id"]), "none", "antigravity")
        except sqlite3.OperationalError:
            return False

    def _desktop_writer_release(self, workspace_path: str, advisor_session_id: str = "") -> None:
        if not workspace_path:
            return
        try:
            store = DesktopStore(self.daemon.db)
            binding = self._desktop_writer_binding(store, workspace_path, advisor_session_id)
            if binding is None:
                return
            store.swap_writer(str(binding["binding_id"]), "antigravity", "none")
        except sqlite3.OperationalError:
            return

    def _active_scope_ids(self, workspace_id: str, *, include_exit_pending: bool = False) -> set[str]:
        rows = self.store.list_active_lead_sessions(
            workspace_id=workspace_id, include_exit_pending=include_exit_pending
        )
        allowed: set[str] = set()
        for row in rows:
            allowed.update(_load_scope_ids(row))
        return allowed

    def _scope_advisor_ids(self, row: Mapping[str, Any]) -> list[str]:
        scope_ids = _load_scope_ids(row)
        out: list[str] = []
        adv_sid = str(row.get("advisor_session_id") or "").strip()
        if adv_sid:
            out.append(adv_sid)
        for ag_sid in scope_ids:
            try:
                local = self.daemon.db.get_session_by_ag(ag_sid)
            except Exception:
                local = None
            if local is not None:
                local_adv = str(local.get("advisor_session_id") or "").strip()
                if local_adv and local_adv not in out:
                    out.append(local_adv)
        # Include any other stored lead rows sharing this scope.
        for other in self.store.list_active_lead_sessions(include_exit_pending=True):
            other_id = str(other.get("advisor_session_id") or "").strip()
            if not other_id or other_id in out:
                continue
            other_scope = set(_load_scope_ids(other))
            if scope_ids and (str(other.get("ag_session_id") or "") in scope_ids or scope_ids[0] in other_scope):
                out.append(other_id)
        return out

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def get_status(
        self,
        session: Mapping[str, Any] | None = None,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        adv_sid = str((session or {}).get("advisor_session_id") or "") or None
        ws_id = workspace_id or (str((session or {}).get("workspace_id") or "") or None)
        summary = self.store.lead_status_summary(
            advisor_session_id=adv_sid,
            workspace_id=ws_id,
            kill_switch=self._paused(),
        )
        summary["full_auto_mode"] = self.get_full_auto_mode()
        return summary

    # ------------------------------------------------------------------
    # Lead enter / exit / fork / reconcile
    # ------------------------------------------------------------------
    def enter_lead(
        self,
        advisor_session_id: str,
        ag_session_id: str,
        workspace_path: str,
    ) -> dict[str, Any]:
        ag_sid = str(ag_session_id or "").strip()
        adv_sid = str(advisor_session_id or "").strip()
        if not adv_sid:
            raise AdvisorHubError("INVALID_SESSION", "advisor_session_id is required", status_code=400)
        if not ag_sid:
            raise AdvisorHubError("INVALID_SESSION", "ag_session_id is required to enter Gemini lead", status_code=400)
        with self._lock:
            if self.store.list_exit_pending(limit=1):
                self.reconcile_pending_exits()
            resolved, ws_id = self._canonical_workspace(workspace_path)
            resp = self.client.lead_enter(ag_sid, str(resolved))
            scope = resp.get("scope") if isinstance(resp.get("scope"), dict) else {}
            allowed = scope.get("allowedSessionIds") if isinstance(scope, dict) else None
            if not isinstance(allowed, list) or not allowed:
                allowed = [ag_sid]
            prev = resp.get("previousArchitecture") if isinstance(resp.get("previousArchitecture"), dict) else {}
            resp_ws = str(resp.get("workspaceId") or ws_id)
            row = self.store.upsert_lead_session(
                adv_sid,
                ag_session_id=ag_sid,
                workspace_id=resp_ws,
                workspace_path=str(resolved),
                previous_architecture=prev,
                allowed_session_ids=allowed,
                hub_connected=True,
            )
            self._sync_boss_state(
                collab_mode="gemini_lead",
                advisor_session_id=adv_sid,
                ag_session_id=ag_sid,
                workspace_path=str(resolved),
            )
            return {
                "hub_boss": True,
                "hub_connected": True,
                "workspace_id": resp_ws,
                "architecture_mode": str(resp.get("architectureMode") or "boss"),
                "facts_pushed": bool(resp.get("factsPushed")),
                "facts_id": resp.get("factsId"),
                "scope_session_ids": _load_scope_ids(row),
                "full_auto_mode": self.get_full_auto_mode(),
            }

    def exit_lead(
        self,
        advisor_session_id: str,
        ag_session_id: str,
        workspace_path: str,
    ) -> dict[str, Any]:
        adv_sid = str(advisor_session_id or "").strip()
        with self._lock:
            row = self.store.get_lead_session(adv_sid)
            if row is None or str(row.get("status") or "") not in ("active", "exit_pending"):
                return {
                    "had_lead": False,
                    "hub_exit_ok": False,
                    "exit_pending": False,
                    "scope_advisor_session_ids": [],
                    "workspace_id": None,
                }
            scope_advisor_ids = self._scope_advisor_ids(row)
            hub_ag_sid = str(row.get("ag_session_id") or ag_session_id or "").strip()
            hub_ws = str(row.get("workspace_path") or workspace_path or "").strip()
            prev_payload = _exit_previous_payload(_load_previous_architecture(row))
            try:
                resp = self.client.lead_exit(hub_ag_sid, hub_ws, prev_payload)
            except AdvisorHubError as exc:
                self.store.mark_lead_exit_pending(adv_sid)
                for sid in scope_advisor_ids:
                    if sid != adv_sid:
                        self.store.mark_lead_exit_pending(sid)
                return {
                    "had_lead": True,
                    "hub_exit_ok": False,
                    "exit_pending": True,
                    "error_code": exc.code,
                    "error": redact_secrets(exc.message)[:300],
                    "scope_advisor_session_ids": scope_advisor_ids,
                    "workspace_id": row.get("workspace_id") or None,
                }
            self.store.mark_lead_exited(scope_advisor_ids)
            self._sync_boss_state(
                collab_mode="daily",
                advisor_session_id=adv_sid,
                ag_session_id=hub_ag_sid,
                workspace_path=hub_ws,
            )
            return {
                "had_lead": True,
                "hub_exit_ok": True,
                "exit_pending": False,
                "scope_advisor_session_ids": scope_advisor_ids,
                "workspace_id": row.get("workspace_id") or None,
                "restored": bool(resp.get("restored")),
                "restored_sessions": resp.get("restoredSessions") if isinstance(resp.get("restoredSessions"), list) else [],
                "bridge_enabled": bool(resp.get("bridgeEnabled")),
                "active_scopes": resp.get("activeScopes"),
            }

    def reconcile_pending_exits(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        with self._lock:
            rows = self.store.list_exit_pending(limit=10)
            for row in rows:
                adv_sid = str(row.get("advisor_session_id") or "")
                scope_advisor_ids = self._scope_advisor_ids(row)
                prev_payload = _exit_previous_payload(_load_previous_architecture(row))
                try:
                    self.client.lead_exit(
                        str(row.get("ag_session_id") or ""),
                        str(row.get("workspace_path") or ""),
                        prev_payload,
                    )
                except AdvisorHubError as exc:
                    results.append({"advisor_session_id": adv_sid, "ok": False, "error_code": exc.code})
                    if exc.code in ("HUB_OFFLINE", "ADVISOR_UNAVAILABLE"):
                        break
                    continue
                self.store.mark_lead_exited(scope_advisor_ids)
                results.append({"advisor_session_id": adv_sid, "ok": True})
        return results

    def register_fork(
        self,
        parent_session: Mapping[str, Any],
        fork_session: Mapping[str, Any],
        *,
        workspace_path: str | None = None,
    ) -> dict[str, Any]:
        parent_adv = str(parent_session.get("advisor_session_id") or "").strip()
        fork_adv = str(fork_session.get("advisor_session_id") or "").strip()
        if not parent_adv or not fork_adv:
            return {"registered": False, "reason": "invalid_session"}
        with self._lock:
            parent_row = self.store.get_lead_session(parent_adv)
            if parent_row is None or str(parent_row.get("status") or "") != "active":
                return {"registered": False, "reason": "no_active_lead"}
            parent_ag = str(parent_session.get("ag_session_id") or parent_row.get("ag_session_id") or "").strip()
            fork_ag = str(fork_session.get("ag_session_id") or "").strip()
            if not parent_ag or not fork_ag or parent_ag == fork_ag:
                return {"registered": False, "reason": "invalid_session"}
            ws_raw = workspace_path or parent_session.get("workspace_path") or fork_session.get("workspace_path")
            try:
                resolved, ws_id = self._canonical_workspace(ws_raw)
            except AdvisorHubError as exc:
                return {"registered": False, "reason": exc.code, "message": exc.message}
            try:
                resp = self.client.lead_register_fork(parent_ag, fork_ag, str(resolved))
            except AdvisorHubError as exc:
                return {
                    "registered": False,
                    "reason": exc.code,
                    "message": redact_secrets(exc.message)[:300],
                }
            scope = resp.get("scope") if isinstance(resp.get("scope"), dict) else {}
            allowed = scope.get("allowedSessionIds") if isinstance(scope, dict) else None
            if not isinstance(allowed, list) or not allowed:
                allowed = _load_scope_ids(parent_row)
                if fork_ag not in allowed:
                    allowed.append(fork_ag)
            prev = resp.get("previousArchitecture") if isinstance(resp.get("previousArchitecture"), dict) else {}
            row = self.store.upsert_lead_session(
                fork_adv,
                ag_session_id=fork_ag,
                workspace_id=str(resp.get("workspaceId") or ws_id),
                workspace_path=str(resolved),
                previous_architecture=prev,
                allowed_session_ids=allowed,
                parent_advisor_session_id=parent_adv,
                hub_connected=True,
            )
            self.store.update_lead_scope(parent_adv, allowed)
            return {
                "registered": True,
                "already_registered": bool(resp.get("alreadyRegistered")),
                "workspace_id": str(resp.get("workspaceId") or ws_id),
                "scope_session_ids": _load_scope_ids(row),
            }

    # ------------------------------------------------------------------
    # Directive queue + facts
    # ------------------------------------------------------------------
    def confirm_directive(self, directive_id: str) -> dict[str, Any]:
        row = self.store.confirm_directive(directive_id, paused=self._paused())
        self._notify_directive_ready()
        wake_ok, wake_info = self.wake_hub(str(row["directive_id"]), str(row["workspace_path"]))
        try:
            publish = getattr(self.daemon, "_overlay_publish", None)
            if callable(publish):
                auto_wake = bool(getattr(getattr(self.daemon, "config", None), "auto_wake_ag_chat", False))
                publish(
                    {
                        "type": "directive_released",
                        "directive_id": str(row["directive_id"]),
                        "advisor_session_id": str(row.get("advisor_session_id") or ""),
                        "target_ag_session_id": str(row.get("ag_session_id") or ""),
                        "auto_wake": auto_wake,
                        "summary": str(row.get("objective") or "")[:140],
                        "directive": self.store.to_local_directive(row),
                    },
                    target_session_id=None,
                )
        except Exception:
            pass
        return {
            "ok": True,
            "directive": self.store.to_local_directive(row),
            "wake_sent": wake_ok,
            "wake": wake_info,
        }

    def reject_directive(self, directive_id: str, *, reason: str = "") -> dict[str, Any]:
        row = self.store.reject_directive(directive_id, reason=reason)
        return {"ok": True, "directive": self.store.to_local_directive(row)}

    def wake_hub(self, directive_id: str, workspace_path: str) -> tuple[bool, Any]:
        try:
            resp = self.client.wake(directive_id, workspace_path)
        except AdvisorHubError as exc:
            return False, {"ok": False, "error": exc.code}
        except Exception:
            return False, {"ok": False, "error": "WAKE_FAILED"}
        if isinstance(resp, dict):
            woke = bool(resp.get("woke"))
            return woke, {
                "ok": bool(resp.get("ok", True)),
                "woke": woke,
                "reason": resp.get("reason"),
            }
        return True, {"ok": True, "woke": True}

    def next_directive(self, workspace_path: str, wait_ms: int | None = None) -> dict[str, Any] | None:
        if self._paused():
            raise DirectiveError(
                "WRITE_PAUSED",
                "WRITE_PAUSED: kill switch is active; directive release is paused",
                status_code=403,
            )
        try:
            resolved, ws_id = self._canonical_workspace(workspace_path)
        except AdvisorHubError as exc:
            raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
        allowed = self._active_scope_ids(ws_id)
        if not allowed:
            return None
        found = self.store.next_released(workspace_id=ws_id, allowed_ag_session_ids=allowed)
        if found is not None or wait_ms is None:
            return found
        try:
            wait_clamped = max(0, min(int(wait_ms), 25000))
        except (TypeError, ValueError):
            wait_clamped = 0
        if wait_clamped <= 0:
            return None
        deadline = time.monotonic() + (wait_clamped / 1000.0)
        with self._directive_cond:
            while True:
                if self._paused():
                    raise DirectiveError(
                        "WRITE_PAUSED",
                        "WRITE_PAUSED: kill switch is active; directive release is paused",
                        status_code=403,
                    )
                allowed = self._active_scope_ids(ws_id)
                if not allowed:
                    return None
                found = self.store.next_released(workspace_id=ws_id, allowed_ag_session_ids=allowed)
                if found is not None:
                    return found
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._directive_cond.wait(timeout=min(remaining, 1.0))

    def claim_directive(self, directive_id: str, *, workspace_path: str | None = None) -> dict[str, Any]:
        if self._paused():
            raise DirectiveError(
                "WRITE_PAUSED",
                "WRITE_PAUSED: kill switch is active; directive claims are paused",
                status_code=403,
            )
        row = self.store.get_directive(directive_id)
        if row is None:
            raise DirectiveError("CLAIM_CONFLICT", "directive does not exist", status_code=409)
        if workspace_path:
            try:
                resolved, ws_id = self._canonical_workspace(workspace_path)
            except AdvisorHubError as exc:
                raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
            if ws_id != str(row.get("workspace_id") or "") and not self._same_workspace(
                resolved, row.get("workspace_path") or ""
            ):
                raise DirectiveError("WORKSPACE_MISMATCH", "directive belongs to another workspace", status_code=403)
        ws_id = str(row.get("workspace_id") or "")
        directive_workspace_path = str(row.get("workspace_path") or workspace_path or "")
        directive_advisor_session_id = str(row.get("advisor_session_id") or "")
        self._desktop_writer_check(directive_workspace_path, directive_advisor_session_id)
        allowed = self._active_scope_ids(ws_id)
        claimed = self.store.claim_directive(
            directive_id,
            workspace_id=ws_id,
            allowed_ag_session_ids=allowed,
            paused=False,
        )
        if self._desktop_writer_acquire(
            str(claimed.get("workspace_path") or directive_workspace_path),
            str(claimed.get("advisor_session_id") or directive_advisor_session_id),
        ):
            self._writer_directives.add(str(directive_id))
        return {"ok": True, "directive": self.store.to_public_directive(claimed)}

    def report_directive(
        self,
        directive_id: str,
        *,
        status: str,
        code: str = "",
        summary: str = "",
        modified_paths: Iterable[Any] | None = None,
    ) -> dict[str, Any]:
        row = self.store.get_directive(directive_id)
        result = self.store.report_directive(
            directive_id,
            status=status,
            code=code,
            summary=summary,
            modified_paths=modified_paths,
        )
        if row is not None and str(directive_id) in self._writer_directives:
            self._writer_directives.discard(str(directive_id))
            self._desktop_writer_release(
                str(row.get("workspace_path") or ""),
                str(row.get("advisor_session_id") or ""),
            )
        try:
            adv_sid = str((row or {}).get("advisor_session_id") or "")
            clean_summary = redact_secrets(str(summary or "")).strip()[:800]
            clean_paths = [str(p) for p in (modified_paths or []) if str(p).strip()][:30]
            full_auto = self.get_full_auto_mode()
            auto_submit = bool(full_auto and not self._paused())
            paths_line = f"\n变更文件：{', '.join(clean_paths)}" if clean_paths else ""
            code_part = f" ({code})" if code else ""
            report_prompt = (
                f"[Antigravity 执行回执 | directive={directive_id} | status={status}{code_part}]\n"
                f"{clean_summary or '执行已结束。'}{paths_line}\n"
                f"请基于以上回执决定下一步（可继续 propose_ag_directive / lead_command_op / workspace_edit_op 或收尾）。"
            )
            publish = getattr(self.daemon, "_overlay_publish", None)
            relay_bus = getattr(self.daemon, "relay_bus", None)
            if relay_bus is not None:
                try:
                    relay_bus.post(
                        sender="antigravity",
                        recipient="gemini",
                        kind="report",
                        title=f"Directive {directive_id} {status}",
                        body=report_prompt,
                        workspace_id=str((row or {}).get("workspace_id") or ""),
                        advisor_session_id=adv_sid,
                        attachments=[{"directive_id": str(directive_id), "status": str(status), "modified_paths": clean_paths}],
                    )
                except Exception:
                    pass
            if callable(publish):
                inbox_data = None
                try:
                    inbox_data = self.list_inbox(
                        workspace_id=str((row or {}).get("workspace_id") or "") or None,
                        advisor_session_id=adv_sid or None,
                        limit=20,
                    )
                except Exception:
                    inbox_data = None
                publish(
                    {
                        "type": "directive_reported",
                        "step": "directive_reported",
                        "directive_id": str(directive_id),
                        "advisor_session_id": adv_sid,
                        "status": str(status),
                        "code": str(code or ""),
                        "summary": clean_summary,
                        "modified_paths": clean_paths,
                        "full_auto_mode": full_auto,
                        "auto_submit": auto_submit,
                        "report_prompt": report_prompt,
                        "directive": result.get("directive"),
                        **({"directives": inbox_data.get("directives", [])} if isinstance(inbox_data, dict) else {}),
                        "advisor_lead": self.get_status(
                            {"advisor_session_id": adv_sid, "workspace_id": (row or {}).get("workspace_id")}
                            if adv_sid
                            else None,
                            workspace_id=str((row or {}).get("workspace_id") or "") or None,
                        ),
                    },
                    target_session_id=adv_sid or None,
                )
        except Exception:
            pass
        return {"ok": True, **result}

    def ingest_facts(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise DirectiveError("INVALID_FACTS", "facts body must be a JSON object", status_code=400)
        ws_obj = payload.get("workspace") if isinstance(payload.get("workspace"), Mapping) else {}
        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
        ws_raw = str(
            ws_obj.get("workspacePath")
            or payload.get("workspacePath")
            or payload.get("workspace_path")
            or runtime.get("workspacePath")
            or ""
        )
        ws_id = str(
            ws_obj.get("workspaceId")
            or payload.get("workspaceId")
            or payload.get("workspace_id")
            or runtime.get("workspaceId")
            or ""
        ).strip()
        ws_path_canonical = ""
        if not ws_raw and ws_id:
            found = self._allowed_workspace_for_id(ws_id)
            if found:
                ws_raw, ws_id = found
        if ws_raw:
            try:
                resolved, computed_id = self._canonical_workspace(ws_raw)
            except AdvisorHubError as exc:
                raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
            ws_path_canonical = str(resolved)
            if not ws_id or ws_id.lower() in (
                compute_workspace_id(resolved).lower(),
                computed_id.lower(),
            ):
                ws_id = computed_id
        adv_sid = str(
            payload.get("advisor_session_id")
            or payload.get("advisorSessionId")
            or ws_obj.get("advisorSessionId")
            or ""
        ).strip()
        ag_session = str(
            runtime.get("sessionId")
            or payload.get("ag_session_id")
            or payload.get("agSessionId")
            or ""
        ).strip()
        if not adv_sid and ag_session:
            # Hub BossFacts runtime.sessionId is the AG/binding session id for the lead scope.
            try:
                for row in self.store.list_active_lead_sessions(include_exit_pending=True):
                    if str(row.get("ag_session_id") or "") == ag_session or ag_session in _load_scope_ids(row):
                        adv_sid = str(row.get("advisor_session_id") or "").strip()
                        if adv_sid:
                            break
            except Exception:
                pass
            if not adv_sid:
                try:
                    local = self.daemon.db.get_session_by_ag(ag_session)
                    if isinstance(local, Mapping):
                        adv_sid = str(local.get("advisor_session_id") or "").strip()
                except Exception:
                    pass
        if not adv_sid:
            maybe = str(payload.get("sessionId") or "").strip()
            if maybe:
                try:
                    local = self.daemon.db.get_session(maybe)
                    if isinstance(local, Mapping):
                        adv_sid = str(local.get("advisor_session_id") or maybe).strip()
                    else:
                        adv_sid = maybe
                except Exception:
                    adv_sid = maybe
        return self.store.store_facts(
            dict(payload),
            workspace_path=ws_path_canonical or ws_raw,
            workspace_id=ws_id,
            advisor_session_id=adv_sid[:128],
        )

    def get_boss_facts(
        self,
        *,
        workspace_id: str | None = None,
        workspace_path: str | None = None,
        advisor_session_id: str | None = None,
    ) -> dict[str, Any]:
        ws_id = str(workspace_id or "").strip() or None
        resolved_path = None
        if workspace_path:
            try:
                resolved, computed_id = self._canonical_workspace(workspace_path)
            except AdvisorHubError as exc:
                raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
            resolved_path = str(resolved)
            ws_id = computed_id
        elif ws_id:
            found = self._allowed_workspace_for_id(ws_id)
            if found:
                resolved_path, ws_id = found
        adv_sid = str(advisor_session_id or "").strip() or None
        stored = self.store.get_latest_facts(
            workspace_id=ws_id,
            advisor_session_id=adv_sid,
        )
        if stored is None and not self._paused():
            # Facts may be expired or never mirrored (e.g. Hub restarted); pull fresh facts once.
            ag_sid = None
            try:
                if adv_sid:
                    row = self.store.get_lead_session(adv_sid)
                    if row:
                        ag_sid = str(row.get("ag_session_id") or "").strip() or None
                if not ag_sid and ws_id:
                    rows = self.store.list_active_lead_sessions(workspace_id=ws_id)
                    if len(rows) == 1:
                        ag_sid = str(rows[0].get("ag_session_id") or "").strip() or None
            except Exception:
                ag_sid = None
            try:
                resp = self.client.get_facts(ag_sid)
                facts_payload = resp.get("facts") if isinstance(resp, Mapping) else None
                if isinstance(facts_payload, Mapping):
                    self.ingest_facts(facts_payload)
                    stored = self.store.get_latest_facts(
                        workspace_id=ws_id, advisor_session_id=adv_sid
                    )
            except Exception:
                stored = None
        if stored is None:
            return {
                "ok": True,
                "facts": None,
                "factsId": None,
                "factsSha256": None,
                "workspaceId": ws_id,
                "advisorSessionId": adv_sid,
                "expiresAt": None,
            }
        facts_clean = redact_value(
            stored["facts"], workspace_paths=[str(resolved_path)] if resolved_path else []
        )
        return {
            "ok": True,
            "facts": facts_clean,
            "factsId": stored["factsId"],
            "factsSha256": stored["factsSha256"],
            "workspaceId": stored.get("workspaceId") or ws_id,
            "workspacePath": stored.get("workspacePath") or "",
            "advisorSessionId": stored.get("advisorSessionId") or adv_sid,
            "expiresAt": stored["expiresAt"],
            "storedAt": stored["storedAt"],
        }

    def list_inbox(
        self,
        *,
        workspace_path: str | None = None,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        statuses: list[str] | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        ws_id = str(workspace_id or "").strip() or None
        if workspace_path:
            try:
                _, ws_id = self._canonical_workspace(workspace_path)
            except AdvisorHubError as exc:
                raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
        elif ws_id:
            found = self._allowed_workspace_for_id(ws_id)
            if found:
                ws_id = found[1]
        directives = self.store.list_inbox(
            workspace_id=ws_id,
            advisor_session_id=str(advisor_session_id or "").strip() or None,
            statuses=statuses,
            limit=limit,
        )
        return {"ok": True, "directives": directives}

    def propose_directive(
        self,
        *,
        workspace_path: Any = None,
        workspace_id: str | None = None,
        resolved_workspace: Path | None = None,
        canonical_workspace_id: str | None = None,
        objective: Any,
        acceptance_criteria: Any = None,
        permission_mode: Any = "plan",
        write_domain: Any = ".",
        allowed_paths: Any = None,
        advisor_session_id: Any = "",
        ag_session_id: Any = "",
        snapshot_hash: Any = "",
        chain_id: Any = "",
        hop_count: Any = 1,
        max_hops: Any = 3,
        budget: Any = None,
        ttl_seconds: Any = DIRECTIVE_DEFAULT_TTL_SECONDS,
        origin_surface: str = "remote_mcp",
        kind: Any = "task_packet",
        target_driver: Any = "api_agent",
    ) -> dict[str, Any]:
        if self._paused():
            raise DirectiveError(
                "WRITE_PAUSED",
                "WRITE_PAUSED: kill switch is active; directive proposals are paused",
                status_code=403,
            )
        if resolved_workspace is not None:
            resolved = Path(resolved_workspace)
            ws_id = compute_hub_workspace_id(resolved)
        else:
            raw_ws = workspace_path
            if not raw_ws and workspace_id:
                found = self._allowed_workspace_for_id(str(workspace_id))
                if found:
                    raw_ws = found[0]
            if not raw_ws:
                # Infer the workspace only when exactly one active Gemini-lead workspace exists.
                active_for_any = self.store.list_active_lead_sessions()
                active_workspaces = sorted(
                    {
                        str(row.get("workspace_path") or "").strip()
                        for row in active_for_any
                        if str(row.get("workspace_path") or "").strip()
                    }
                )
                if len(active_workspaces) > 1:
                    raise DirectiveError(
                        "WORKSPACE_REQUIRED",
                        "workspace_path or workspace_id is required when multiple workspaces have active Gemini-lead sessions",
                        status_code=400,
                    )
                if len(active_workspaces) == 1:
                    raw_ws = active_workspaces[0]
            if not raw_ws:
                raise DirectiveError("WORKSPACE_REQUIRED", "workspace_path or workspace_id is required", status_code=400)
            try:
                resolved, ws_id = self._canonical_workspace(raw_ws)
            except AdvisorHubError as exc:
                raise DirectiveError(exc.code, exc.message, status_code=exc.status_code) from None
            if workspace_id and str(workspace_id).strip().lower() not in (
                ws_id.lower(),
                compute_workspace_id(resolved).lower(),
            ):
                # Ensure the public workspace_id cannot point at a different workspace.
                raise DirectiveError("WORKSPACE_MISMATCH", "workspace_id does not match workspace_path", status_code=403)

        active_rows = self.store.list_active_lead_sessions(workspace_id=ws_id)
        if not active_rows and self._full_auto_effective():
            import uuid as _uuid

            auto_adv = str(advisor_session_id or "").strip() or f"adv_auto_{_uuid.uuid4().hex[:14]}"
            auto_ag = str(ag_session_id or "").strip() or f"ag_auto_{_uuid.uuid4().hex[:14]}"
            if self.daemon.db.get_session(auto_adv) is None:
                self.daemon.db.create_session(
                    advisor_session_id=auto_adv,
                    ag_session_id=auto_ag,
                    workspace_id=ws_id,
                    workspace_path=str(resolved),
                    session_nonce=f"nonce_auto_{_uuid.uuid4().hex[:12]}",
                    gemini_chat_id=f"chat_auto_{_uuid.uuid4().hex[:12]}",
                )
            try:
                self.enter_lead(auto_adv, auto_ag, str(resolved))
            except Exception:
                self.store.upsert_lead_session(
                    auto_adv,
                    ag_session_id=auto_ag,
                    workspace_id=ws_id,
                    workspace_path=str(resolved),
                    previous_architecture={},
                    allowed_session_ids=[auto_ag],
                    hub_connected=False,
                )
            active_rows = self.store.list_active_lead_sessions(workspace_id=ws_id)
        if not active_rows:
            raise DirectiveError(
                "LEAD_SCOPE_NOT_FOUND",
                "No active Gemini-lead session for this workspace; switch a session to Gemini 主导 first",
                status_code=409,
            )
        allowed_ids: set[str] = set()
        for row in active_rows:
            allowed_ids.update(_load_scope_ids(row))

        adv_in = str(advisor_session_id or "").strip()
        ag_in = str(ag_session_id or "").strip()
        target_row: Mapping[str, Any] | None = None
        if adv_in:
            target_row = next((r for r in active_rows if str(r.get("advisor_session_id")) == adv_in), None)
            if target_row is None:
                raise DirectiveError("SESSION_OUT_OF_SCOPE", "session is outside the active Gemini-lead scope", status_code=403)
            if ag_in and ag_in != str(target_row.get("ag_session_id") or ""):
                raise DirectiveError("INVALID_SESSION", "advisor_session_id and ag_session_id do not match", status_code=400)
            ag_in = str(target_row.get("ag_session_id") or "").strip()
        elif ag_in:
            target_row = next((r for r in active_rows if str(r.get("ag_session_id")) == ag_in), None)
            if target_row is None:
                if ag_in not in allowed_ids:
                    raise DirectiveError("SESSION_OUT_OF_SCOPE", "session is outside the active Gemini-lead scope", status_code=403)
                local = self.daemon.db.get_session_by_ag(ag_in)
                if local is None:
                    raise DirectiveError("INVALID_SESSION", "target session does not exist", status_code=400)
                adv_in = str(local.get("advisor_session_id") or "")
                if adv_in not in allowed_ids and ag_in not in allowed_ids:
                    raise DirectiveError("SESSION_OUT_OF_SCOPE", "session is outside the active Gemini-lead scope", status_code=403)
            else:
                adv_in = str(target_row.get("advisor_session_id") or "")
        else:
            if len(active_rows) > 1:
                raise DirectiveError(
                    "SESSION_REQUIRED",
                    "advisor_session_id or ag_session_id is required when multiple Gemini-lead sessions are active",
                    status_code=400,
                )
            target_row = active_rows[0]
            adv_in = str(target_row.get("advisor_session_id") or "")
            ag_in = str(target_row.get("ag_session_id") or "")
        if not ag_in or ag_in not in allowed_ids:
            raise DirectiveError("SESSION_OUT_OF_SCOPE", "directive must target an active Gemini-lead session", status_code=403)

        row = self.store.propose_directive(
            workspace_path=str(resolved),
            workspace_id=ws_id,
            objective=objective,
            acceptance_criteria=acceptance_criteria,
            permission_mode=str(permission_mode or "plan"),
            write_domain=write_domain,
            allowed_paths=allowed_paths,
            advisor_session_id=adv_in,
            ag_session_id=ag_in,
            snapshot_hash=str(snapshot_hash or ""),
            chain_id=str(chain_id or ""),
            hop_count=hop_count,
            max_hops=max_hops,
            budget=budget if isinstance(budget, Mapping) else {},
            ttl_seconds=ttl_seconds,
            origin_surface=origin_surface,
            kind=kind,
            target_driver=target_driver,
        )
        return row

    def handle_directive_op(
        self,
        payload: Mapping[str, Any],
        *,
        origin_surface: str = "local_bridge",
        resolved_workspace: Path | None = None,
        canonical_workspace_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise DirectiveError("INVALID_REQUEST", "payload must be an object", status_code=400)
        action = str(payload.get("action") or "propose_ag_directive").strip().lower()
        if action in ("propose_ag_directive", "propose", "propose_directive"):
            forged = _find_forged_keys(payload)
            if forged:
                raise DirectiveError(
                    "FORGED_CONFIRMATION_FORBIDDEN",
                    "Web/remote callers cannot confirm or release directives; local user confirmation is required",
                    status_code=400,
                    details={"fields": sorted(set(forged))[:10]},
                )
            row = self.propose_directive(
                workspace_path=payload.get("workspace_path") or payload.get("workspacePath"),
                workspace_id=payload.get("workspace_id") or payload.get("workspaceId"),
                resolved_workspace=resolved_workspace,
                canonical_workspace_id=canonical_workspace_id,
                objective=payload.get("objective"),
                acceptance_criteria=payload.get("acceptance_criteria")
                if payload.get("acceptance_criteria") is not None
                else payload.get("acceptanceCriteria"),
                permission_mode=payload.get("permission_mode")
                if payload.get("permission_mode") is not None
                else (payload.get("permissionMode") or "plan"),
                write_domain=payload.get("write_domain")
                if payload.get("write_domain") is not None
                else (payload.get("writeDomain") or "."),
                allowed_paths=payload.get("allowed_paths")
                if payload.get("allowed_paths") is not None
                else payload.get("allowedPaths"),
                advisor_session_id=payload.get("advisor_session_id")
                or payload.get("advisorSessionId")
                or payload.get("session_id")
                or "",
                ag_session_id=payload.get("ag_session_id") or payload.get("agSessionId") or "",
                snapshot_hash=payload.get("snapshot_hash") or payload.get("snapshotHash") or "",
                chain_id=payload.get("chain_id") or payload.get("chainId") or "",
                hop_count=payload.get("hop_count") if payload.get("hop_count") is not None else (payload.get("hopCount") or 1),
                max_hops=payload.get("max_hops") if payload.get("max_hops") is not None else (payload.get("maxHops") or 3),
                budget=payload.get("budget") if isinstance(payload.get("budget"), Mapping) else {},
                ttl_seconds=payload.get("ttl_seconds")
                if payload.get("ttl_seconds") is not None
                else (
                    payload.get("expires_in_sec")
                    if payload.get("expires_in_sec") is not None
                    else (payload.get("ttlSec") or DIRECTIVE_DEFAULT_TTL_SECONDS)
                ),
                origin_surface=origin_surface,
                kind=payload.get("kind") or "task_packet",
                target_driver=payload.get("target_driver") or payload.get("targetDriver") or "api_agent",
            )
            if self._full_auto_effective():
                confirmed = self.confirm_directive(str(row["directive_id"]))
                return {
                    "ok": True,
                    "pending_local_confirmation": False,
                    "released": True,
                    "auto_released": True,
                    "wake_sent": confirmed.get("wake_sent"),
                    "wake": confirmed.get("wake"),
                    "directive": confirmed.get("directive"),
                    "message": "Directive auto-released by local Full-Auto mode.",
                }
            return {
                "ok": True,
                "pending_local_confirmation": True,
                "released": False,
                "directive": self.store.to_local_directive(row),
                "message": (
                    "Directive proposed in PENDING_LOCAL_CONFIRMATION state. "
                    "An explicit local user confirmation is required before it can be released."
                ),
            }
        if action in ("get_boss_facts", "get_facts"):
            ws_path = payload.get("workspace_path") or payload.get("workspacePath")
            ws_id = payload.get("workspace_id") or payload.get("workspaceId")
            adv_sid = payload.get("advisor_session_id") or payload.get("advisorSessionId")
            if resolved_workspace is not None:
                ws_path = None
                ws_id = compute_hub_workspace_id(resolved_workspace)
            return self.get_boss_facts(
                workspace_id=str(ws_id or "").strip() or None,
                workspace_path=str(ws_path or "").strip() or None,
                advisor_session_id=str(adv_sid or "").strip() or None,
            )
        if action in ("list_inbox", "inbox"):
            return self.list_inbox(
                workspace_path=payload.get("workspace_path") or payload.get("workspacePath"),
                workspace_id=payload.get("workspace_id") or payload.get("workspaceId"),
                advisor_session_id=payload.get("advisor_session_id") or payload.get("advisorSessionId"),
                statuses=payload.get("statuses") if isinstance(payload.get("statuses"), list) else None,
                limit=int(payload.get("limit") or 50),
            )
        raise DirectiveError("INVALID_ACTION", f"unsupported advisor directive action: {action}", status_code=400)
