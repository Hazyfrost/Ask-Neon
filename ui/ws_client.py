"""WebSocket client for the local Advisor daemon (``ws://127.0.0.1:<port>/ws``).

Features:
- First-frame authentication carrying ``last_boot_id`` and ``last_seq`` so the
  daemon can replay missed ``event_journal`` rows or issue ``full_resync``.
- Bounded exponential reconnect backoff: 1s -> 2s -> 4s -> 8s -> max 15s.
- Thread-safe outbound command queue for ``switch_session`` /
  ``set_auto_submit_mode`` / ``request_full_resync``.
"""

from __future__ import annotations

import copy
import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

try:  # websockets is a locked dependency (requirements.txt)
    from websockets.exceptions import ConnectionClosed as _WsConnectionClosed
    from websockets.sync.client import connect as _websocket_connect
except Exception:  # pragma: no cover - allows importing helpers without websockets
    _WsConnectionClosed = Exception  # type: ignore[assignment,misc]
    _websocket_connect = None  # type: ignore[assignment]

PROTOCOL_VERSION = 1
MAX_RECONNECT_DELAY = 15.0
RECV_POLL_SECONDS = 0.25


class RuntimeNotAvailableError(RuntimeError):
    """Raised when runtime.json is missing, unreadable, or incomplete."""


def resolve_runtime_path(
    runtime_path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if runtime_path is not None:
        return Path(runtime_path).expanduser()
    values = os.environ if env is None else env
    override = values.get("AG_ADVISOR_RUNTIME_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    home = values.get("AG_ADVISOR_HOME")
    if home and home.strip():
        return Path(home).expanduser() / "runtime.json"
    return Path.home() / ".ag-advisor" / "runtime.json"


def load_runtime(
    runtime_path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    path = resolve_runtime_path(runtime_path, env=env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeNotAvailableError(f"runtime.json not found: {path}") from exc
    except Exception as exc:
        raise RuntimeNotAvailableError(
            f"runtime.json unreadable: {path} ({type(exc).__name__})"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeNotAvailableError("runtime.json root must be a JSON object")
    host = data.get("host", "127.0.0.1")
    if not isinstance(host, str) or host.strip() not in {"127.0.0.1", "localhost"}:
        raise RuntimeNotAvailableError("runtime host must be local (127.0.0.1)")
    port = data.get("local_port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise RuntimeNotAvailableError("runtime local_port is missing or invalid")
    token = data.get("local_token")
    if not isinstance(token, str) or not token.strip():
        raise RuntimeNotAvailableError("runtime local_token is missing")
    runtime = dict(data)
    runtime["host"] = "127.0.0.1"
    runtime["local_port"] = port
    runtime["local_token"] = token.strip()
    runtime.setdefault("local_base_url", f"http://127.0.0.1:{port}")
    runtime.setdefault("protocol_version", PROTOCOL_VERSION)
    runtime["ws_url"] = f"ws://127.0.0.1:{port}/ws"
    return runtime


def build_ws_url(runtime: Mapping[str, Any]) -> str:
    port = runtime.get("local_port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise RuntimeNotAvailableError("runtime local_port is missing or invalid")
    return f"ws://127.0.0.1:{port}/ws"


def build_auth_frame(
    token: str,
    last_boot_id: str | None = None,
    last_seq: int = 0,
    *,
    protocol_version: int = PROTOCOL_VERSION,
) -> dict[str, Any]:
    seq = last_seq if isinstance(last_seq, int) and not isinstance(last_seq, bool) and last_seq >= 0 else 0
    return {
        "type": "auth",
        "token": token,
        "protocol_version": int(protocol_version),
        "last_boot_id": last_boot_id or "",
        "last_seq": seq,
    }


def reconnect_delay(attempt: int, *, cap: float = MAX_RECONNECT_DELAY) -> float:
    """Delay before retry ``attempt`` (1-based): 1, 2, 4, 8, 15, 15... seconds."""

    try:
        index = int(attempt)
    except Exception:
        index = 1
    if index < 1:
        index = 1
    delay = 2.0 ** min(index - 1, 10)
    return float(min(float(cap), delay))


backoff_delay = reconnect_delay


def _default_connect_factory(url: str, *, open_timeout: float, close_timeout: float) -> Any:
    if _websocket_connect is None:
        raise RuntimeError("websockets package is not available")
    return _websocket_connect(
        url,
        open_timeout=open_timeout,
        close_timeout=close_timeout,
        proxy=None,
        ping_interval=20.0,
        ping_timeout=20.0,
        max_size=2 * 1024 * 1024,
    )


class AdvisorWsClient:
    """Background WebSocket connector with reconnect, replay cursor and outbox."""

    def __init__(
        self,
        *,
        runtime_path: str | os.PathLike[str] | None = None,
        url: str | None = None,
        token: str | None = None,
        protocol_version: int = PROTOCOL_VERSION,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[..., None] | None = None,
        on_error: Callable[[str], None] | None = None,
        reconnect: bool = True,
        open_timeout: float = 2.0,
        close_timeout: float = 1.0,
        recv_timeout: float = RECV_POLL_SECONDS,
        connect_factory: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.runtime_path = runtime_path
        self._fixed_url = url
        self._fixed_token = token
        self.protocol_version = int(protocol_version)
        self.on_message = on_message
        self.on_status = on_status
        self.on_error = on_error
        self.reconnect = bool(reconnect)
        self.open_timeout = float(open_timeout)
        self.close_timeout = float(close_timeout)
        self.recv_timeout = float(recv_timeout)
        self._connect_factory = connect_factory or _default_connect_factory
        self._sleep_fn = sleep_fn

        self._lock = threading.RLock()
        self._outbox: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._status = "disconnected"
        self._connected = False
        self._last_boot_id: str | None = None
        self._last_seq = 0
        self._token_for_redaction: str | None = None

    # ------------------------------------------------------------------
    # Public control surface
    # ------------------------------------------------------------------
    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    @property
    def last_boot_id(self) -> str | None:
        with self._lock:
            return self._last_boot_id

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._last_seq

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="advisor-ws-client",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            self._connected = False
            if self._status not in {"disconnected"}:
                self._status = "disconnected"
            self._thread = None

    def send_command(self, command: Mapping[str, Any]) -> None:
        if not isinstance(command, Mapping):
            raise TypeError("WS command must be a mapping")
        self._outbox.put(copy.deepcopy(dict(command)))

    def wait_connected(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self.is_connected:
                return True
            time.sleep(0.02)
        return self.is_connected

    # ------------------------------------------------------------------
    # Callback helpers
    # ------------------------------------------------------------------
    def _emit_status(self, status: str, detail: str | None = None) -> None:
        with self._lock:
            self._status = status
        callback = self.on_status
        if callback is None:
            return
        try:
            callback(status, detail)
        except TypeError:
            try:
                callback(status)
            except Exception:
                pass
        except Exception:
            pass

    def _emit_error(self, message: str) -> None:
        callback = self.on_error
        if callback is None:
            return
        try:
            callback(message)
        except Exception:
            pass

    def _sanitize(self, message: str) -> str:
        text = str(message)
        token = self._token_for_redaction
        if token:
            text = text.replace(token, "[REDACTED]")
        return text[:500]

    def _resolve_target(self) -> tuple[str, str]:
        if self._fixed_url and self._fixed_token:
            return self._fixed_url, self._fixed_token
        runtime = load_runtime(self.runtime_path)
        url = self._fixed_url or build_ws_url(runtime)
        token = (self._fixed_token or runtime["local_token"]).strip()
        self._token_for_redaction = token
        return url, token

    # ------------------------------------------------------------------
    # Reconnect loop
    # ------------------------------------------------------------------
    def _run(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            self._emit_status("connecting", f"attempt={attempt + 1}")
            was_connected = False
            try:
                was_connected = self._run_connection()
            except Exception as exc:  # defensive: never kill the thread
                err = self._sanitize(f"{type(exc).__name__}: {exc}")
                self._emit_error(err)
            finally:
                with self._lock:
                    self._connected = False
            if self._stop_event.is_set() or not self.reconnect:
                break
            if was_connected:
                delay = reconnect_delay(1)
                attempt = 1
            else:
                attempt += 1
                delay = reconnect_delay(attempt)
            self._emit_status("connecting", f"retry_in={delay:.0f}s")
            if self._stop_event.wait(delay):
                break
        with self._lock:
            self._connected = False
        self._emit_status("disconnected")

    def _run_connection(self) -> bool:
        url, token = self._resolve_target()
        self._token_for_redaction = token
        try:
            connection_cm = self._connect_factory(
                url,
                open_timeout=self.open_timeout,
                close_timeout=self.close_timeout,
            )
        except Exception as exc:
            err = self._sanitize(f"{type(exc).__name__}: {exc}")
            self._emit_error(err)
            self._emit_status("disconnected", err)
            return False

        was_connected = False
        error_text: str | None = None
        try:
            with connection_cm as ws:
                with self._lock:
                    auth_frame = build_auth_frame(
                        token,
                        self._last_boot_id,
                        self._last_seq,
                        protocol_version=self.protocol_version,
                    )
                ws.send(json.dumps(auth_frame, ensure_ascii=False))
                while not self._stop_event.is_set():
                    self._drain_outbox(ws)
                    try:
                        raw = ws.recv(timeout=self.recv_timeout)
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        if isinstance(exc, _WsConnectionClosed) or type(exc).__name__ == "ConnectionClosed":
                            error_text = "connection closed"
                            break
                        raise
                    if isinstance(raw, bytes):
                        try:
                            raw = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                    try:
                        message = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(message, dict):
                        continue
                    mtype = message.get("type")
                    if mtype == "auth_ok":
                        self._update_cursor_from_auth(message)
                        if not was_connected:
                            was_connected = True
                            with self._lock:
                                self._connected = True
                            self._emit_status("connected")
                    else:
                        self._update_cursor_from_message(message)
                    self._deliver(message)
        except Exception as exc:
            if self._stop_event.is_set():
                error_text = None
            else:
                error_text = self._sanitize(f"{type(exc).__name__}: {exc}")
                self._emit_error(error_text)
        finally:
            with self._lock:
                self._connected = False
            if not self._stop_event.is_set():
                self._emit_status("disconnected", error_text or ("connection ended" if was_connected else None))
        return was_connected

    def _drain_outbox(self, ws: Any) -> None:
        while True:
            try:
                command = self._outbox.get_nowait()
            except queue.Empty:
                break
            try:
                ws.send(json.dumps(command, ensure_ascii=False))
            except Exception:
                # Preserve ordering/commands for the next connection attempt.
                self._outbox.put(command)
                raise

    def _deliver(self, message: dict[str, Any]) -> None:
        callback = self.on_message
        if callback is None:
            return
        try:
            callback(message)
        except Exception as exc:
            self._emit_error(self._sanitize(f"message_handler: {type(exc).__name__}: {exc}"))

    def _update_cursor_from_auth(self, message: Mapping[str, Any]) -> None:
        boot = message.get("boot_id")
        with self._lock:
            if isinstance(boot, str) and boot:
                if self._last_boot_id != boot:
                    self._last_boot_id = boot
                    self._last_seq = 0
                elif self._last_seq == 0:
                    # Same boot re-auth before any seq was seen; keep cursor 0.
                    pass

    def _update_cursor_from_message(self, message: Mapping[str, Any]) -> None:
        boot = message.get("boot_id")
        mtype = message.get("type")
        seq = message.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int):
            return
        with self._lock:
            if isinstance(boot, str) and boot:
                if self._last_boot_id is None:
                    self._last_boot_id = boot
                elif boot != self._last_boot_id:
                    if mtype in {"full_resync", "daemon_started"}:
                        self._last_boot_id = boot
                        self._last_seq = 0
                    else:
                        return
            if mtype == "full_resync":
                if seq >= 0:
                    self._last_seq = seq
            elif seq > self._last_seq:
                self._last_seq = seq
