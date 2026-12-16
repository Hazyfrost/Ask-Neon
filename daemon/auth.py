"""Local single-instance lock, runtime token, and Host/Bearer helpers.

SPEC v3.1 section 3.1:
- Only one daemon instance may run per advisor home (``~/.ag-advisor``).
- A 256-bit random ``local_token`` is written to ``runtime.json``; only the
  current user may read it (Windows ``icacls`` / POSIX 0600).
- The local HTTP port strictly validates ``Host == 127.0.0.1:<local_port>``
  to prevent DNS rebinding, and every ``/api/*`` call must present the local
  Bearer token.
- WebSocket clients must authenticate within 2 seconds using the first frame
  (helper exposed here for Phase 3's WS route).
"""

from __future__ import annotations

import ctypes
import getpass
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
WS_AUTH_TIMEOUT_SECONDS = 2.0


class AuthError(RuntimeError):
    """Base class for local authentication/security failures."""


class LockAcquisitionError(AuthError):
    """Raised when another live daemon already holds ``daemon.lock``."""


class RuntimeFileError(AuthError):
    """Raised when runtime.json cannot be read or written."""


class RuntimeSecurityError(AuthError):
    """Raised when runtime.json permissions cannot be locked down."""


def default_advisor_home() -> Path:
    override = os.environ.get("AG_ADVISOR_HOME")
    if override and override.strip():
        return Path(override).expanduser()
    return Path.home() / ".ag-advisor"


def default_runtime_path(home: str | os.PathLike[str] | None = None) -> Path:
    override = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    base = Path(home).expanduser() if home is not None else default_advisor_home()
    return base / "runtime.json"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_local_token() -> str:
    """Return a 256-bit random token encoded as 64 lowercase hex chars."""

    return secrets.token_hex(32)


def extract_bearer_token(authorization_header: str | None) -> str | None:
    if not isinstance(authorization_header, str):
        return None
    raw = authorization_header.strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token or " " in token or "\t" in token:
        return None
    return token


def validate_local_host(host_header: str | None, local_port: int) -> bool:
    """Strictly enforce ``Host == 127.0.0.1:<local_port>``."""

    if not isinstance(host_header, str) or not isinstance(local_port, int):
        return False
    expected = f"{DEFAULT_HOST}:{local_port}".lower()
    return host_header.strip().lower() == expected


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _default_icacls_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 15,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)


def secure_runtime_file(
    path: str | os.PathLike[str],
    *,
    icacls_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> None:
    """Restrict a runtime file to the current user only."""

    file_path = Path(path)
    if os.name == "nt":
        runner = icacls_runner or _default_icacls_runner
        user = getpass.getuser()
        cmd = [
            "icacls",
            str(file_path),
            "/inheritance:r",
            "/grant:r",
            f"{user}:F",
        ]
        try:
            result = runner(cmd)
        except OSError as exc:
            raise RuntimeSecurityError(f"failed to execute icacls: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise RuntimeSecurityError(
                f"icacls failed with exit code {result.returncode}: {detail}"
            )
        return
    try:
        os.chmod(file_path, 0o600)
    except OSError as exc:
        raise RuntimeSecurityError(f"failed to chmod runtime file 0600: {exc}") from exc


class LocalAuthManager:
    """Owns the single-instance lock, local token, and runtime.json file."""

    def __init__(
        self,
        *,
        home_dir: str | os.PathLike[str] | None = None,
        local_port: int = 28799,
        host: str = DEFAULT_HOST,
        runtime_filename: str = "runtime.json",
        lock_filename: str = "daemon.lock",
        pid_checker: Callable[[int], bool] | None = None,
        icacls_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        if isinstance(local_port, bool) or not isinstance(local_port, int) or not (1 <= local_port <= 65535):
            raise ValueError("local_port must be an integer between 1 and 65535")
        self.home_dir = Path(home_dir).expanduser() if home_dir is not None else default_advisor_home()
        self.host = host
        self.local_port = local_port
        self.runtime_path = self.home_dir / runtime_filename
        self.lock_path = self.home_dir / lock_filename
        # Allow AG_ADVISOR_RUNTIME_PATH to redirect only the runtime file path,
        # which is useful for launching the stdio bridge with an isolated home.
        env_runtime = os.environ.get("AG_ADVISOR_RUNTIME_PATH")
        if env_runtime and env_runtime.strip():
            self.runtime_path = Path(env_runtime).expanduser()
            if runtime_filename != "runtime.json":
                self.runtime_path = self.home_dir / runtime_filename
        self.local_token = generate_local_token()
        self.boot_id = uuid.uuid4().hex
        self.started_at = utc_now_iso()
        self._pid_checker = pid_checker or _is_pid_alive
        self._icacls_runner = icacls_runner
        self._lock_acquired = False
        self._runtime_written = False

    # ------------------------------------------------------------------
    # Lock handling
    # ------------------------------------------------------------------
    def _ensure_home(self) -> None:
        try:
            self.home_dir.mkdir(parents=True, exist_ok=True)
            self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeFileError(f"failed to create advisor home {self.home_dir}: {exc}") from exc
        if os.name != "nt":
            try:
                os.chmod(self.home_dir, 0o700)
            except OSError:
                pass

    def _read_lock_owner(self) -> dict[str, Any] | None:
        try:
            raw = self.lock_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    def acquire_lock(self) -> None:
        if self._lock_acquired:
            return
        self._ensure_home()
        payload = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "boot_id": self.boot_id,
            "started_at": self.started_at,
            "local_port": self.local_port,
        }
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        for _attempt in range(3):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                existing = self._read_lock_owner()
                if existing is not None:
                    pid = existing.get("pid")
                    if isinstance(pid, int) and self._pid_checker(pid):
                        raise LockAcquisitionError(
                            f"DAEMON_ALREADY_RUNNING: pid={pid} holds {self.lock_path}"
                        )
                    # Stale owner died; verify the file still points at the same owner
                    # before removing to avoid deleting a newly-created live lock.
                    if self._read_lock_owner() == existing:
                        try:
                            self.lock_path.unlink()
                        except FileNotFoundError:
                            pass
                else:
                    # Corrupt/incomplete lock file from an interrupted start.
                    try:
                        self.lock_path.unlink()
                    except FileNotFoundError:
                        pass
                continue
            except OSError as exc:
                raise RuntimeFileError(f"failed to create lock file {self.lock_path}: {exc}") from exc

            try:
                os.write(fd, encoded)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            self._lock_acquired = True
            return

        raise LockAcquisitionError(
            f"LOCK_CONTENTION: unable to acquire single-instance lock {self.lock_path}"
        )

    def release_lock(self) -> None:
        if not self._lock_acquired:
            return
        try:
            owner = self._read_lock_owner()
            if owner is None or owner.get("boot_id") == self.boot_id or owner.get("pid") == os.getpid():
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass
        finally:
            self._lock_acquired = False

    # ------------------------------------------------------------------
    # Runtime file
    # ------------------------------------------------------------------
    def write_runtime(
        self,
        *,
        remote_port: int,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self._lock_acquired:
            raise RuntimeFileError("cannot write runtime.json before acquiring daemon.lock")
        if isinstance(remote_port, bool) or not isinstance(remote_port, int) or not (1 <= remote_port <= 65535):
            raise ValueError("remote_port must be an integer between 1 and 65535")
        if remote_port == self.local_port:
            raise ValueError("remote_port must differ from local_port")
        self._ensure_home()
        runtime: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "host": self.host,
            "local_port": self.local_port,
            "remote_port": remote_port,
            "local_base_url": f"http://{self.host}:{self.local_port}",
            "local_token": self.local_token,
            "boot_id": self.boot_id,
            "pid": os.getpid(),
            "started_at": self.started_at,
        }
        if extra:
            for key, value in extra.items():
                if key not in runtime:
                    runtime[key] = value

        encoded = json.dumps(runtime, ensure_ascii=False, indent=2)
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".runtime-",
                suffix=".tmp",
                dir=str(self.runtime_path.parent),
            )
            tmp_path = Path(tmp_name)
            try:
                os.write(fd, encoded.encode("utf-8"))
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            secure_runtime_file(tmp_path, icacls_runner=self._icacls_runner)
            os.replace(tmp_path, self.runtime_path)
            tmp_path = None
            self._runtime_written = True
            return runtime
        except RuntimeSecurityError:
            raise
        except OSError as exc:
            raise RuntimeFileError(f"failed to write runtime file {self.runtime_path}: {exc}") from exc
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def read_runtime(self) -> dict[str, Any]:
        try:
            data = json.loads(self.runtime_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise RuntimeFileError(f"runtime file does not exist: {self.runtime_path}") from exc
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeFileError(f"runtime file unreadable: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeFileError("runtime file root must be a JSON object")
        return data

    def cleanup(self) -> None:
        try:
            if self._runtime_written:
                try:
                    self.runtime_path.unlink()
                except FileNotFoundError:
                    pass
                self._runtime_written = False
        finally:
            self.release_lock()

    # ------------------------------------------------------------------
    # Request authentication helpers
    # ------------------------------------------------------------------
    @property
    def lock_acquired(self) -> bool:
        return self._lock_acquired

    @property
    def lock_owner_boot_id(self) -> str:
        return self.boot_id

    def verify_token(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.local_token.encode("utf-8"))

    def verify_bearer_header(self, authorization_header: str | None) -> bool:
        return self.verify_token(extract_bearer_token(authorization_header))

    def validate_host_header(self, host_header: str | None) -> bool:
        return validate_local_host(host_header, self.local_port)

    def validate_ws_auth_frame(self, payload: Any) -> bool:
        """Validate a WebSocket first-frame auth payload (2-second gate)."""

        if isinstance(payload, str):
            return self.verify_token(payload.strip())
        if isinstance(payload, Mapping):
            if payload.get("type") not in (None, "auth"):
                return False
            token = payload.get("token")
            return isinstance(token, str) and self.verify_token(token)
        return False
