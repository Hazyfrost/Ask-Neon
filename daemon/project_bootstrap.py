"""R45 project bootstrap and session-workspace binding helpers."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from daemon.config import WorkspaceNotAllowedError, compute_workspace_id, normalize_workspace_path
from daemon.desktop_store import DesktopStore
from daemon.file_ops import _is_link_or_junction


PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
VALID_WRITERS = frozenset({"none", "gemini", "antigravity", "local_user"})


def _safe_runtime_subdir(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "\x00" in text:
        raise ProjectBootstrapError("INVALID_RUNTIME_SUBDIR", "runtime_subdir contains NUL byte", 400)
    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~") or ":" in normalized:
        raise ProjectBootstrapError(
            "INVALID_RUNTIME_SUBDIR",
            "runtime_subdir must be a safe relative path without drive letters",
            400,
        )
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ProjectBootstrapError(
            "INVALID_RUNTIME_SUBDIR",
            "runtime_subdir must not escape the project root",
            400,
        )
    return "/".join(parts)


def _find_antigravity_exe() -> Path | None:
    try:
        from daemon.ag_host_adapter import candidate_install_roots
    except Exception:
        return None
    for root in candidate_install_roots():
        for name in ("Antigravity.exe", "antigravity.exe"):
            candidate = Path(root) / name
            if candidate.is_file():
                return candidate
    return None


class ProjectBootstrapError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str = "",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.details = details or {}
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": self.code,
            "error_code": self.code,
            "message": self.message,
            "status_code": self.status_code,
            **self.details,
        }


def _paused(config: Any, kill_switch: Any = None) -> bool:
    if bool(getattr(config, "paused_writes", False)):
        return True
    try:
        return bool(kill_switch.is_paused()) if kill_switch is not None else False
    except Exception:
        return False


def _has_link_between(root: Path, target: Path) -> bool:
    """Return True if any component strictly below root is a symlink/junction."""
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in rel.parts:
        current = current / part
        if os.path.lexists(str(current)) and _is_link_or_junction(current):
            return True
    return False


class ProjectBootstrapService:
    """Validates and performs R45 project bootstrap + session bindings."""

    def __init__(
        self,
        daemon: Any = None,
        *,
        config: Any = None,
        db: Any = None,
        store: DesktopStore | None = None,
        persist_config: Callable[[list[str]], Any] | None = None,
        memory_service_factory: Callable[..., Any] | None = None,
        kill_switch: Any = None,
        session_launcher: Callable[[str, str, str], Any] | None = None,
        gui_launcher: Callable[[str], bool] | None = None,
    ) -> None:
        self.daemon = daemon
        self.config = config if config is not None else getattr(daemon, "config", None)
        self.db = db if db is not None else getattr(daemon, "db", None)
        self.store = store if store is not None else DesktopStore(self.db)
        self.persist_config = persist_config
        self.memory_service_factory = memory_service_factory
        self.kill_switch = kill_switch if kill_switch is not None else getattr(daemon, "kill_switch", None)
        self.session_launcher = session_launcher
        self.gui_launcher = gui_launcher

    def _require_enabled(self, *, bootstrap: bool = False) -> None:
        if not bool(getattr(self.config, "r45_desktop_lead_enabled", False)):
            raise ProjectBootstrapError(
                "R45_DESKTOP_LEAD_DISABLED",
                "r45_desktop_lead_enabled is false",
                403,
            )
        if bootstrap and not bool(getattr(self.config, "r45_project_bootstrap_enabled", False)):
            raise ProjectBootstrapError(
                "R45_PROJECT_BOOTSTRAP_DISABLED",
                "r45_project_bootstrap_enabled is false",
                403,
            )

    def _require_unpaused(self) -> None:
        if _paused(self.config, self.kill_switch):
            raise ProjectBootstrapError(
                "WRITE_PAUSED",
                "writes are paused by the local Kill Switch",
                423,
            )

    def _allowed_roots(self) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        for raw in list(getattr(self.config, "r45_allowed_project_roots", []) or []):
            if not isinstance(raw, str) or not raw.strip():
                continue
            expanded = os.path.expanduser(raw.strip())
            if not os.path.isabs(expanded):
                continue
            real = Path(os.path.realpath(os.path.abspath(expanded)))
            if not real.exists() or not real.is_dir():
                continue
            key = os.path.normcase(str(real))
            if key not in seen:
                seen.add(key)
                roots.append(real)
        if not roots:
            raise ProjectBootstrapError(
                "PROJECT_ROOT_NOT_ALLOWED",
                "no existing r45_allowed_project_roots configured",
                403,
            )
        return roots

    @staticmethod
    def _validate_project_name(project_name: Any) -> str:
        name = str(project_name or "").strip()
        if not name or not PROJECT_NAME_RE.match(name):
            raise ProjectBootstrapError(
                "INVALID_PROJECT_NAME",
                "project_name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
                400,
            )
        if name.endswith("."):
            raise ProjectBootstrapError("INVALID_PROJECT_NAME", "project_name cannot end with a dot", 400)
        base = name.split(".", 1)[0].lower()
        if base in _WINDOWS_RESERVED:
            raise ProjectBootstrapError("INVALID_PROJECT_NAME", "project_name is reserved on Windows", 400)
        return name

    def _resolve_target(self, parent_path: Any, project_name: Any) -> tuple[Path, Path, str, Path]:
        name = self._validate_project_name(project_name)
        raw_parent = str(parent_path or "").strip()
        if not raw_parent or "\x00" in raw_parent:
            raise ProjectBootstrapError("INVALID_PARENT_PATH", "parent_path is required", 400)
        expanded = os.path.expanduser(raw_parent)
        if not os.path.isabs(expanded):
            raise ProjectBootstrapError("INVALID_PARENT_PATH", "parent_path must be absolute", 400)
        if not os.path.exists(expanded) or not os.path.isdir(expanded):
            raise ProjectBootstrapError("INVALID_PARENT_PATH", "parent_path must be an existing directory", 400)
        parent_real = Path(os.path.realpath(os.path.abspath(expanded)))
        chosen_root: Path | None = None
        for root in self._allowed_roots():
            try:
                if os.path.normcase(os.path.commonpath([str(parent_real), str(root)])) == os.path.normcase(str(root)):
                    if chosen_root is None or len(str(root)) > len(str(chosen_root)):
                        chosen_root = root
            except ValueError:
                continue
        if chosen_root is None:
            raise ProjectBootstrapError(
                "PROJECT_ROOT_NOT_ALLOWED",
                "parent_path is outside r45_allowed_project_roots",
                403,
            )
        if _has_link_between(chosen_root, parent_real):
            raise ProjectBootstrapError(
                "PATH_ESCAPE",
                "symlink or junction components are not allowed in parent_path",
                403,
            )
        target = parent_real / name
        try:
            if os.path.normcase(os.path.commonpath([str(target), str(chosen_root)])) != os.path.normcase(str(chosen_root)):
                raise ProjectBootstrapError("PATH_ESCAPE", "project target escapes allowed root", 403)
        except ValueError as exc:
            raise ProjectBootstrapError("PATH_ESCAPE", "project target escapes allowed root", 403) from exc
        if os.path.lexists(str(target)):
            raise ProjectBootstrapError("PROJECT_ALREADY_EXISTS", f"project already exists: {name}", 409)
        return chosen_root, parent_real, name, target

    def request_bootstrap(
        self,
        *,
        project_name: Any,
        parent_path: Any,
        init_git: bool = True,
        description: str = "",
        advisor_session_id: str = "",
        ag_session_id: str = "",
        runtime_subdir: str | None = None,
        open_antigravity: bool = False,
    ) -> dict[str, Any]:
        self._require_enabled(bootstrap=True)
        self._require_unpaused()
        root, parent_real, name, target = self._resolve_target(parent_path, project_name)
        subdir = _safe_runtime_subdir(
            runtime_subdir if runtime_subdir is not None else getattr(self.config, "r45_project_runtime_subdir", "")
        )
        target_str = str(target)
        ws_id = compute_workspace_id(target_str)
        request = {
            "project_name": name,
            "parent_path": str(parent_real),
            "root_path": target_str,
            "init_git": bool(init_git),
            "description": str(description or "")[:500],
            "allowed_root": str(root),
            "workspace_id": ws_id,
            "runtime_subdir": subdir,
            "open_antigravity": bool(open_antigravity),
        }
        preview = {
            "action": "create_project",
            "project_name": name,
            "parent_path": str(parent_real),
            "root_path": target_str,
            "init_git": bool(init_git),
            "description": str(description or "")[:500],
            "runtime_subdir": subdir,
            "open_antigravity": bool(open_antigravity),
        }
        approval = self.store.create_approval(
            op_type="project_bootstrap",
            op_tier="T2",
            workspace_id=ws_id,
            workspace_path=target_str,
            advisor_session_id=str(advisor_session_id or ""),
            ag_session_id=str(ag_session_id or ""),
            request_json=json.dumps(request, ensure_ascii=False),
            preview_json=json.dumps(preview, ensure_ascii=False),
            ttl_s=int(getattr(self.config, "r45_approval_ttl_s", 300) or 300),
        )
        return {
            "ok": True,
            "status": "PENDING_LOCAL_APPROVAL",
            "approval_required": True,
            "approval_id": approval.get("approval_id"),
            "approval": approval,
            "root_path": target_str,
            "workspace_id": ws_id,
            "preview": preview,
        }

    def _add_allowed_workspace(self, workspace_path: str) -> None:
        resolved = normalize_workspace_path(workspace_path)
        current = list(getattr(self.config, "allowed_workspaces", []) or [])
        key = os.path.normcase(resolved)
        if any(os.path.normcase(normalize_workspace_path(p)) == key for p in current):
            return
        updated = [*current, resolved]
        if callable(self.persist_config):
            try:
                self.persist_config(updated)
            except Exception:
                # Fall through to direct mutation so the workspace is still usable.
                pass
        try:
            self.config.allowed_workspaces = updated
        except Exception:
            try:
                self.config.allowed_workspaces.append(resolved)
            except Exception:
                pass

    def execute_bootstrap(self, approval: Mapping[str, Any]) -> dict[str, Any]:
        self._require_enabled(bootstrap=True)
        self._require_unpaused()
        try:
            request = json.loads(str(approval.get("request_json") or "{}"))
        except Exception as exc:
            raise ProjectBootstrapError("INVALID_APPROVAL_REQUEST", f"bad bootstrap request: {exc}", 500) from exc
        if not isinstance(request, dict):
            raise ProjectBootstrapError("INVALID_APPROVAL_REQUEST", "bootstrap request must be an object", 500)
        root, parent_real, name, target = self._resolve_target(
            request.get("parent_path"), request.get("project_name")
        )
        target_str = str(target)
        try:
            target.mkdir(parents=False, exist_ok=False)
        except FileExistsError as exc:
            raise ProjectBootstrapError("PROJECT_ALREADY_EXISTS", f"project already exists: {name}", 409) from exc
        except OSError as exc:
            raise ProjectBootstrapError("PROJECT_CREATE_FAILED", str(exc), 500) from exc

        init_git = bool(request.get("init_git", True))
        if init_git:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.run(
                    ["git", "init"],
                    cwd=target_str,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    **kwargs,
                )
            except Exception as exc:
                try:
                    target.rmdir()
                except OSError:
                    pass
                raise ProjectBootstrapError("GIT_INIT_FAILED", str(exc), 500) from exc
            if proc.returncode != 0:
                try:
                    target.rmdir()
                except OSError:
                    pass
                raise ProjectBootstrapError(
                    "GIT_INIT_FAILED",
                    f"git init failed with exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[:300]}",
                    500,
                )

        runtime_subdir = _safe_runtime_subdir(
            request.get("runtime_subdir") or getattr(self.config, "r45_project_runtime_subdir", "")
        )
        if runtime_subdir:
            runtime_dir = target.joinpath(*runtime_subdir.split("/"))
            runtime_dir.mkdir(parents=True, exist_ok=True)

        self._add_allowed_workspace(target_str)
        ws_id = compute_workspace_id(target_str)
        if callable(self.memory_service_factory):
            try:
                self.memory_service_factory(target_str, ws_id)
            except Exception:
                pass

        advisor_sid = str(approval.get("advisor_session_id") or "")
        ag_sid = str(approval.get("ag_session_id") or "")
        binding_state = "active"
        ag_launch: dict[str, Any] = {"mode": "tier3_workspace_only", "launched": False}
        if not ag_sid:
            if callable(self.session_launcher):
                try:
                    launched = self.session_launcher(target_str, name, str(request.get("description") or ""))
                    if isinstance(launched, Mapping):
                        candidate_sid = str(launched.get("ag_session_id") or launched.get("conversation_id") or "").strip()
                    else:
                        candidate_sid = str(launched or "").strip()
                    if candidate_sid:
                        ag_sid = candidate_sid
                        ag_launch = {
                            "mode": "tier1_session_api",
                            "launched": True,
                            "ag_session_id": ag_sid,
                        }
                except Exception as exc:
                    ag_launch = {"mode": "tier1_session_api", "launched": False, "error": str(exc)[:200]}
            if not ag_sid and bool(request.get("open_antigravity", False)):
                launched_gui = False
                launch_err = ""
                if callable(self.gui_launcher):
                    try:
                        launched_gui = bool(self.gui_launcher(target_str))
                    except Exception as exc:
                        launch_err = str(exc)[:200]
                elif "PYTEST_CURRENT_TEST" not in os.environ:
                    exe = _find_antigravity_exe()
                    if exe is not None:
                        try:
                            kwargs_gui: dict[str, Any] = {}
                            if os.name == "nt":
                                kwargs_gui["creationflags"] = (
                                    getattr(subprocess, "DETACHED_PROCESS", 0)
                                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                )
                            subprocess.Popen(
                                [str(exe), target_str],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                **kwargs_gui,
                            )
                            launched_gui = True
                        except Exception as exc:
                            launch_err = str(exc)[:200]
                if launched_gui:
                    binding_state = "pending_handshake"
                    ag_launch = {
                        "mode": "tier2_window_handshake",
                        "launched": True,
                        "handshake_token": f"hsk_{uuid.uuid4().hex[:16]}",
                    }
                elif launch_err:
                    ag_launch = {"mode": "tier2_window_handshake", "launched": False, "error": launch_err}

        if advisor_sid:
            previous = self.store.find_binding_by_session(advisor_sid)
            if previous and previous.get("binding_id"):
                self.store.archive_binding(str(previous["binding_id"]))
        binding = self.store.create_binding(
            advisor_session_id=advisor_sid,
            ag_session_id=ag_sid,
            workspace_id=ws_id,
            workspace_path=str(target),
            project_root=str(target),
            active_writer="none",
            created_by="local_user",
        )
        if binding_state != "active" and binding.get("binding_id"):
            updated_binding = self.store.update_binding(str(binding["binding_id"]), binding_state=binding_state)
            if updated_binding is not None:
                binding = updated_binding
        return {
            "ok": True,
            "status": "COMPLETED",
            "workspace_path": target_str,
            "project_root": target_str,
            "workspace_id": ws_id,
            "allowed_root": str(root),
            "init_git": init_git,
            "runtime_subdir": runtime_subdir,
            "ag_launch": ag_launch,
            "binding": binding,
        }

    def bind_session(
        self,
        *,
        advisor_session_id: str = "",
        ag_session_id: str = "",
        workspace_path: Any = None,
        active_writer: str = "none",
        created_by: str = "local_user",
    ) -> dict[str, Any]:
        self._require_enabled()
        writer = str(active_writer or "none").strip().lower()
        if writer not in VALID_WRITERS:
            raise ProjectBootstrapError("INVALID_WRITER", f"unsupported active_writer: {writer}", 400)
        try:
            resolved = self.config.ensure_allowed_workspace(workspace_path)
        except WorkspaceNotAllowedError as exc:
            raise ProjectBootstrapError("WORKSPACE_NOT_ALLOWED", str(exc), 403) from exc
        ws_path = normalize_workspace_path(resolved)
        ws_id = compute_workspace_id(ws_path)
        sid = str(advisor_session_id or "").strip()
        if sid:
            previous = self.store.find_binding_by_session(sid)
            if previous and previous.get("binding_id"):
                self.store.archive_binding(str(previous["binding_id"]))
        binding = self.store.create_binding(
            advisor_session_id=sid,
            ag_session_id=str(ag_session_id or "").strip(),
            workspace_id=ws_id,
            workspace_path=ws_path,
            project_root=ws_path,
            active_writer=writer,
            created_by=str(created_by or "local_user"),
        )
        return {"ok": True, "binding": binding}

    def switch_binding(
        self,
        binding_id: str,
        workspace_path: Any,
        *,
        advisor_session_id: str | None = None,
        ag_session_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_enabled()
        existing = self.store.get_binding(str(binding_id or ""))
        if existing is None:
            raise ProjectBootstrapError("BINDING_NOT_FOUND", f"binding not found: {binding_id}", 404)
        try:
            resolved = self.config.ensure_allowed_workspace(workspace_path)
        except WorkspaceNotAllowedError as exc:
            raise ProjectBootstrapError("WORKSPACE_NOT_ALLOWED", str(exc), 403) from exc
        ws_path = normalize_workspace_path(resolved)
        fields: dict[str, Any] = {
            "workspace_path": ws_path,
            "project_root": ws_path,
            "workspace_id": compute_workspace_id(ws_path),
        }
        if advisor_session_id is not None:
            fields["advisor_session_id"] = str(advisor_session_id).strip()
        if ag_session_id is not None:
            fields["ag_session_id"] = str(ag_session_id).strip()
        updated = self.store.update_binding(str(binding_id), **fields)
        return {"ok": True, "binding": updated}

    def archive_binding(self, binding_id: str) -> dict[str, Any]:
        self._require_enabled()
        existing = self.store.get_binding(str(binding_id or ""))
        if existing is None:
            raise ProjectBootstrapError("BINDING_NOT_FOUND", f"binding not found: {binding_id}", 404)
        updated = self.store.archive_binding(str(binding_id))
        return {"ok": True, "binding": updated}

    def list_bindings(self, *, include_archived: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_bindings(include_archived=include_archived, limit=limit)

    def complete_handshake(
        self,
        binding_id: str,
        ag_session_id: str,
        *,
        workspace_path: str = "",
    ) -> dict[str, Any]:
        self._require_enabled()
        bid = str(binding_id or "").strip()
        ag_sid = str(ag_session_id or "").strip()
        if not bid or not ag_sid:
            raise ProjectBootstrapError(
                "INVALID_ARGUMENT",
                "binding_id and ag_session_id are required",
                400,
            )
        existing = self.store.get_binding(bid)
        if existing is None:
            raise ProjectBootstrapError("BINDING_NOT_FOUND", f"binding not found: {bid}", 404)
        if workspace_path:
            expected_ws = os.path.normcase(normalize_workspace_path(str(existing.get("workspace_path") or "")))
            given_ws = os.path.normcase(normalize_workspace_path(workspace_path))
            if expected_ws and given_ws != expected_ws:
                raise ProjectBootstrapError(
                    "WORKSPACE_MISMATCH",
                    "handshake workspace_path does not match binding",
                    403,
                )
        updated = self.store.update_binding(
            bid,
            ag_session_id=ag_sid,
            binding_state="active",
        )
        return {"ok": True, "binding": updated}


__all__ = ["ProjectBootstrapError", "ProjectBootstrapService"]
