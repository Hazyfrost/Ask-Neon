"""On-demand public tunnel lifecycle for the isolated remote MCP port.

Only ``http://127.0.0.1:<remote_port>`` may ever be exposed.  The local admin
port (28799) is explicitly rejected by target validation and is never passed
to Tailscale or cloudflared.  Both providers are started only on explicit user
request from the local console and are torn down on daemon shutdown.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from daemon.proc_utils import hidden_subprocess_kwargs

CLOUDFLARED_URL_RE = re.compile(r"https://[A-Za-z0-9-]+\.trycloudflare\.com")


class TunnelError(RuntimeError):
    code = "TUNNEL_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class TunnelNotInstalledError(TunnelError):
    code = "TUNNEL_NOT_INSTALLED"

    def __init__(self, message: str = "neither tailscale nor cloudflared is installed") -> None:
        super().__init__(message, code="TUNNEL_NOT_INSTALLED")


_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)
_SUPPORTED_PROXY_SCHEMES = {"http", "https", "socks", "socks5", "socks5h"}
_FORCED_NO_PROXY = ("localhost", "127.0.0.1", "::1")
_WINDOWS_INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _normalize_proxy_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.lower() in {"off", "none", "null", "direct", "disable", "disabled"}:
        return None
    if "://" not in text:
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme == "socks":
            scheme = "socks5"
        if scheme not in _SUPPORTED_PROXY_SCHEMES:
            return None
        if not parts.hostname or not parts.netloc:
            return None
        _ = parts.port
    except ValueError:
        return None
    return f"{scheme}://{parts.netloc}"


def _sanitize_proxy_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        scheme = parts.scheme.lower()
        if not scheme or not hostname:
            return None
        host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
        port = parts.port
        if port is not None:
            host = f"{host}:{port}"
        return f"{scheme}://{host}"
    except Exception:
        return None


def _merge_no_proxy(*parts: str | None) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in parts:
        if not raw:
            continue
        for piece in re.split(r"[;,]", raw):
            item = piece.strip()
            if not item:
                continue
            key = item.lower()
            if key not in seen:
                seen.add(key)
                merged.append(item)
    return ",".join(merged)


def _normalize_no_proxy(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    values: list[str] = []
    for piece in re.split(r"[;,]", raw):
        item = piece.strip()
        if not item or item.lower() == "<local>":
            continue
        if item.startswith("*."):
            item = "." + item[2:]
        elif "*" in item and item != "*":
            # Windows wildcard entries like "127.*" are not standard
            # NO_PROXY syntax; loopback is always bypassed separately.
            continue
        values.append(item)
    merged = _merge_no_proxy(*values)
    return merged or None


def _proxy_env_lookup(env: Mapping[str, str], *names: str) -> tuple[str | None, str | None]:
    for name in names:
        value = env.get(name)
        if isinstance(value, str) and value.strip():
            return name, value
    return None, None


def _parse_windows_proxy_values(
    server: str, override: Any = None
) -> tuple[str | None, str | None, str | None, str | None]:
    mapping: dict[str, str] = {}
    if "=" in server:
        for piece in re.split(r";", server):
            if "=" not in piece:
                continue
            proto, addr = piece.split("=", 1)
            proto_key = proto.strip().lower()
            addr_val = addr.strip()
            if proto_key and addr_val:
                mapping[proto_key] = addr_val
    else:
        raw_server = server.strip()
        if raw_server:
            mapping["http"] = raw_server
            mapping["https"] = raw_server
    http_url = _normalize_proxy_url(mapping.get("http"))
    https_url = _normalize_proxy_url(mapping.get("https") or mapping.get("http"))
    all_url = _normalize_proxy_url(mapping.get("all"))
    if https_url is None and http_url is None and all_url is None:
        socks_raw = mapping.get("socks")
        if socks_raw:
            if "://" not in socks_raw:
                socks_raw = f"socks5://{socks_raw}"
            all_url = _normalize_proxy_url(socks_raw)
    no_proxy = _normalize_no_proxy(override) if isinstance(override, str) else None
    return http_url, https_url, all_url, no_proxy


def _read_windows_system_proxy() -> tuple[str | None, str | None, str | None, str | None]:
    if os.name != "nt":
        return None, None, None, None
    try:
        import winreg
    except Exception:
        return None, None, None, None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WINDOWS_INTERNET_SETTINGS_KEY) as key:
            def read_value(name: str) -> Any:
                try:
                    value, _kind = winreg.QueryValueEx(key, name)
                    return value
                except OSError:
                    return None

            enabled = read_value("ProxyEnable")
            if isinstance(enabled, str):
                is_enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
            else:
                is_enabled = bool(enabled)
            if not is_enabled:
                return None, None, None, None
            server = read_value("ProxyServer")
            override = read_value("ProxyOverride")
    except Exception:
        return None, None, None, None
    if not isinstance(server, str) or not server.strip():
        return None, None, None, None
    return _parse_windows_proxy_values(server, override)


@dataclass(frozen=True)
class ProxyConfig:
    http_url: str | None = None
    https_url: str | None = None
    all_url: str | None = None
    no_proxy: str | None = None
    source: str = "direct"

    def __post_init__(self) -> None:
        object.__setattr__(self, "http_url", _normalize_proxy_url(self.http_url))
        object.__setattr__(self, "https_url", _normalize_proxy_url(self.https_url))
        object.__setattr__(self, "all_url", _normalize_proxy_url(self.all_url))
        object.__setattr__(self, "no_proxy", _normalize_no_proxy(self.no_proxy))
        object.__setattr__(self, "source", str(self.source or "direct"))

    @property
    def url(self) -> str | None:
        return self.https_url or self.http_url or self.all_url

    def fingerprint(self) -> tuple[str, str, str, str]:
        return (
            self.http_url or "",
            self.https_url or "",
            self.all_url or "",
            self.no_proxy or "",
        )

    def summary(self) -> dict[str, str | None]:
        return {
            "url": _sanitize_proxy_url(self.url),
            "source": self.source,
        }

    def probe_proxy_map(self) -> dict[str, str]:
        proxies: dict[str, str] = {}
        https_proxy = self.https_url or self.all_url
        http_proxy = self.http_url or self.all_url
        if https_proxy and urlsplit(https_proxy).scheme.lower() in {"http", "https"}:
            proxies["https"] = https_proxy
        if http_proxy and urlsplit(http_proxy).scheme.lower() in {"http", "https"}:
            proxies["http"] = http_proxy
        return proxies

    def child_env(self, base_env: Mapping[str, str]) -> dict[str, str]:
        env = dict(base_env)
        for key in _PROXY_ENV_KEYS:
            env.pop(key, None)
        http_proxy = self.http_url or self.all_url
        https_proxy = self.https_url or self.all_url
        assignments: dict[str, str] = {}
        if http_proxy:
            assignments["HTTP_PROXY"] = http_proxy
        if https_proxy:
            assignments["HTTPS_PROXY"] = https_proxy
        if self.all_url:
            assignments["ALL_PROXY"] = self.all_url
        assignments["NO_PROXY"] = _merge_no_proxy(self.no_proxy, ",".join(_FORCED_NO_PROXY))
        for name, value in assignments.items():
            env[name] = value
            if os.name != "nt":
                env[name.lower()] = value
        return env


def detect_system_proxy(env: Mapping[str, str] | None = None) -> ProxyConfig:
    source_env = os.environ if env is None else env
    https_name, https_raw = _proxy_env_lookup(source_env, "HTTPS_PROXY", "https_proxy")
    http_name, http_raw = _proxy_env_lookup(source_env, "HTTP_PROXY", "http_proxy")
    all_name, all_raw = _proxy_env_lookup(source_env, "ALL_PROXY", "all_proxy")
    _, no_raw = _proxy_env_lookup(source_env, "NO_PROXY", "no_proxy")
    https_url = _normalize_proxy_url(https_raw)
    http_url = _normalize_proxy_url(http_raw)
    all_url = _normalize_proxy_url(all_raw)
    env_no_proxy = _normalize_no_proxy(no_raw)
    if https_url or http_url or all_url:
        if https_url:
            source = f"env:{https_name or 'HTTPS_PROXY'}"
        elif http_url:
            source = f"env:{http_name or 'HTTP_PROXY'}"
        else:
            source = f"env:{all_name or 'ALL_PROXY'}"
        return ProxyConfig(
            http_url=http_url,
            https_url=https_url,
            all_url=all_url,
            no_proxy=env_no_proxy,
            source=source,
        )
    reg_http, reg_https, reg_all, reg_no_proxy = _read_windows_system_proxy()
    if reg_http or reg_https or reg_all:
        return ProxyConfig(
            http_url=reg_http,
            https_url=reg_https,
            all_url=reg_all,
            no_proxy=env_no_proxy if env_no_proxy is not None else reg_no_proxy,
            source="windows_system_proxy",
        )
    return ProxyConfig(no_proxy=env_no_proxy, source="direct")


def _default_runner(cmd: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(0.5, float(timeout)),
    }
    return subprocess.run(cmd, **kwargs, **hidden_subprocess_kwargs())


def _default_popen(
    cmd: list[str], *, env: Mapping[str, str] | None = None
) -> subprocess.Popen[str]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if env is not None:
        kwargs["env"] = dict(env)
    return subprocess.Popen(cmd, **kwargs, **hidden_subprocess_kwargs())


def _default_public_url_probe(public_url: str, timeout: float) -> tuple[bool, str]:
    """Verify the public tunnel URL is reachable and serves matching OAuth metadata."""

    base = public_url.rstrip("/")
    url = f"{base}/.well-known/oauth-protected-resource"
    try:
        proxy_config = detect_system_proxy()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxy_config.probe_proxy_map())
        )
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "gemini-advisor/1.0"},
        )
        with opener.open(request, timeout=max(0.5, float(timeout))) as response:
            status = getattr(response, "status", 200)
            raw = response.read(4096)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if status != 200:
        return False, f"unexpected HTTP {status}"
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except Exception as exc:
        return False, f"invalid metadata JSON: {exc}"
    if not isinstance(payload, Mapping) or payload.get("resource") != f"{base}/mcp":
        return False, "OAuth protected-resource metadata mismatch"
    return True, "ok"


def _fallback_binary_path(name: str) -> str | None:
    if os.name != "nt":
        return None
    if name == "tailscale":
        candidates = [
            os.path.expandvars(r"%ProgramFiles%\Tailscale\tailscale.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Tailscale\tailscale.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Tailscale\tailscale.exe"),
        ]
    elif name == "cloudflared":
        candidates = [
            os.path.expandvars(r"%ProgramFiles(x86)%\cloudflared\cloudflared.exe"),
            os.path.expandvars(r"%ProgramFiles%\cloudflared\cloudflared.exe"),
        ]
    else:
        return None
    for candidate in candidates:
        if candidate and "%" not in candidate and os.path.isfile(candidate):
            return candidate
    return None


class TunnelManager:
    """Manage a Tailscale Funnel (preferred) or cloudflared quick tunnel."""

    def __init__(
        self,
        *,
        local_port: int = 28799,
        remote_port: int = 28800,
        tailscale_bin: str | None = None,
        cloudflared_bin: str | None = None,
        which: Callable[[str], str | None] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        start_timeout: float = 20.0,
        stop_timeout: float = 5.0,
        verify_timeout: float = 15.0,
        public_url_probe: Callable[[str, float], tuple[bool, str]] | None = None,
        preferred: str | None = None,
        proxy_detector: Callable[[], ProxyConfig] | None = None,
        proxy_watch_interval: float = 3.0,
        state_callback: Callable[[dict[str, Any]], None] | None = None,
        idle_timeout_minutes: int = 30,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if local_port == remote_port:
            raise ValueError("local_port and remote_port must differ")
        if preferred not in (None, "tailscale", "cloudflared"):
            raise ValueError("preferred must be tailscale, cloudflared, or None")
        self.local_port = int(local_port)
        self.remote_port = int(remote_port)
        self.target_url = f"http://127.0.0.1:{self.remote_port}"
        self._using_default_which = which is None
        self._which = which or shutil.which
        self._runner = runner or _default_runner
        self._popen_factory = popen_factory or _default_popen
        self.start_timeout = float(start_timeout)
        self.stop_timeout = float(stop_timeout)
        self.verify_timeout = max(0.0, float(verify_timeout))
        self._public_url_probe = public_url_probe or _default_public_url_probe
        self._preferred = preferred
        self._proxy_detector = proxy_detector or detect_system_proxy
        self.proxy_watch_interval = max(0.0, float(proxy_watch_interval))
        self._state_callback = state_callback
        self.idle_timeout_minutes = max(0, int(idle_timeout_minutes))
        self._clock = clock
        self._last_remote_activity_epoch: float | None = None
        self._last_remote_activity_at: str | None = None
        self._active_proxy: ProxyConfig | None = None
        self._proxy_watch_stop = threading.Event()
        self._proxy_thread: threading.Thread | None = None

        self._tailscale_explicit = tailscale_bin is not None
        self._cloudflared_explicit = cloudflared_bin is not None
        self._tailscale_bin = tailscale_bin if tailscale_bin is not None else self._which("tailscale")
        self._cloudflared_bin = cloudflared_bin if cloudflared_bin is not None else self._which("cloudflared")
        if tailscale_bin is None and not self._tailscale_bin and self._using_default_which:
            self._tailscale_bin = _fallback_binary_path("tailscale")
        if cloudflared_bin is None and not self._cloudflared_bin and self._using_default_which:
            self._cloudflared_bin = _fallback_binary_path("cloudflared")
        if tailscale_bin == "":
            self._tailscale_bin = None
        if cloudflared_bin == "":
            self._cloudflared_bin = None

        self._lock = threading.RLock()
        self._output_lock = threading.Lock()
        self._running = False
        self._provider: str | None = None
        self._public_url: str | None = None
        self._process: Any = None
        self._reader_threads: list[threading.Thread] = []
        self._stderr_tail: list[str] = []
        self._last_error: str | None = None
        self._last_status: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Target safety guards
    # ------------------------------------------------------------------
    def validate_tunnel_port(self, port: int) -> None:
        """Reject any attempt to tunnel the local admin port or another port."""

        if isinstance(port, bool) or not isinstance(port, int):
            raise TunnelError("tunnel port must be an integer", code="INVALID_TUNNEL_TARGET")
        if port == self.local_port:
            raise TunnelError(
                "refusing to expose local admin port through the tunnel",
                code="FORBIDDEN_TUNNEL_TARGET",
            )
        if port != self.remote_port:
            raise TunnelError(
                "tunnel may only target the isolated remote MCP port",
                code="INVALID_TUNNEL_TARGET",
            )

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _cloudflared_alive_locked(self) -> bool:
        proc = self._process
        if proc is None:
            return False
        try:
            poll = getattr(proc, "poll", None)
            return poll is None or poll() is None
        except Exception:
            return False

    def _is_running_locked(self) -> bool:
        if not self._running:
            return False
        if self._provider == "cloudflared" and not self._cloudflared_alive_locked():
            self._running = False
            self._last_error = self._last_error or "cloudflared process exited unexpectedly"
            return False
        return True

    def _detect_proxy(self) -> ProxyConfig:
        try:
            detected = self._proxy_detector()
        except Exception:
            return ProxyConfig(source="direct")
        return detected if isinstance(detected, ProxyConfig) else ProxyConfig(source="direct")

    def _detect_proxy_optional(self) -> ProxyConfig | None:
        try:
            detected = self._proxy_detector()
        except Exception:
            return None
        return detected if isinstance(detected, ProxyConfig) else None

    def _notify_state_callback(self, status: dict[str, Any]) -> None:
        callback = self._state_callback
        if callback is None:
            return
        try:
            callback(dict(status))
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        # start() keeps the lock while it waits for the provider (up to
        # start_timeout + verify_timeout). Callers include the event loop, so
        # answer with the last known state instead of waiting that long.
        if not self._lock.acquire(timeout=0.25 if self._last_status else -1):
            return {**(self._last_status or {}), "transitioning": True}
        try:
            self._last_status = self._status_locked()
            return dict(self._last_status)
        finally:
            self._lock.release()

    def _status_locked(self) -> dict[str, Any]:
        with self._lock:
            running = self._is_running_locked()
            if running and self._provider == "cloudflared" and self._active_proxy is not None:
                proxy_config = self._active_proxy
            else:
                proxy_config = self._detect_proxy()
            idle_remaining_seconds: int | None = None
            if (
                running
                and self.idle_timeout_minutes > 0
                and self._last_remote_activity_epoch is not None
            ):
                idle_limit = self.idle_timeout_minutes * 60.0
                elapsed = max(0.0, self._now_epoch() - self._last_remote_activity_epoch)
                idle_remaining_seconds = int(max(0.0, idle_limit - elapsed))
            return {
                "running": running,
                "provider": self._provider if running else None,
                "public_url": self._public_url if running else None,
                "remote_port": self.remote_port,
                "target_url": self.target_url,
                "available": bool(self._preferred_order()),
                "configured_provider": self._preferred,
                "providers": {
                    "tailscale": self._tailscale_bin or None,
                    "cloudflared": self._cloudflared_bin or None,
                },
                "last_error": self._last_error,
                "proxy": proxy_config.summary(),
                "last_remote_activity_at": self._last_remote_activity_at,
                "idle_timeout_minutes": self.idle_timeout_minutes,
                "idle_auto_close_enabled": self.idle_timeout_minutes > 0,
                "idle_remaining_seconds": idle_remaining_seconds,
            }

    def _now_epoch(self) -> float:
        if self._clock is not None:
            return float(self._clock())
        return float(time.time())

    @staticmethod
    def _epoch_to_iso(epoch: float) -> str:
        return (
            datetime.fromtimestamp(epoch, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    def _touch_remote_activity_locked(self, at: float | None = None) -> None:
        now = self._now_epoch() if at is None else float(at)
        self._last_remote_activity_epoch = now
        self._last_remote_activity_at = self._epoch_to_iso(now)

    def mark_remote_activity(self, *, at: float | None = None) -> dict[str, Any]:
        """Record a valid authenticated MCP request for idle-timeout tracking."""
        with self._lock:
            self._touch_remote_activity_locked(at)
            return self.status()

    def idle_timed_out(self, *, now: float | None = None) -> bool:
        """Return True when the running tunnel has been idle past its threshold."""
        with self._lock:
            if not self._is_running_locked():
                return False
            if self.idle_timeout_minutes <= 0 or self._last_remote_activity_epoch is None:
                return False
            now_epoch = self._now_epoch() if now is None else float(now)
            idle_limit = self.idle_timeout_minutes * 60.0
            return (now_epoch - self._last_remote_activity_epoch) >= idle_limit

    # ------------------------------------------------------------------
    # Provider attempts
    # ------------------------------------------------------------------
    def _start_tailscale_locked(self) -> dict[str, Any]:
        path = self._tailscale_bin
        if not path:
            raise TunnelError("tailscale binary not found", code="TUNNEL_NOT_INSTALLED")
        self.validate_tunnel_port(self.remote_port)
        start_cmd = [path, "funnel", "--bg", str(self.remote_port)]
        try:
            started = self._runner(start_cmd, timeout=self.start_timeout)
        except Exception as exc:
            raise TunnelError(f"failed to launch tailscale funnel: {exc}", code="TAILSCALE_FAILED") from exc
        if started.returncode != 0:
            detail = ((started.stderr or "") + " " + (started.stdout or "")).strip()[:400]
            raise TunnelError(
                f"tailscale funnel exited with {started.returncode}: {detail}",
                code="TAILSCALE_FAILED",
            )
        dns_name = ""
        try:
            status_proc = self._runner([path, "status", "--json"], timeout=min(10.0, self.start_timeout))
            if status_proc.returncode == 0 and status_proc.stdout:
                parsed = json.loads(status_proc.stdout)
                if isinstance(parsed, Mapping):
                    self_section = parsed.get("Self")
                    if isinstance(self_section, Mapping):
                        raw_dns = self_section.get("DNSName")
                        if isinstance(raw_dns, str):
                            dns_name = raw_dns.strip().rstrip(".")
        except Exception:
            dns_name = ""
        if not dns_name:
            try:
                self._runner([path, "funnel", "off"], timeout=min(5.0, self.stop_timeout))
            except Exception:
                pass
            raise TunnelError(
                "tailscale funnel started but DNSName could not be resolved from tailscale status --json",
                code="TAILSCALE_DNS_UNAVAILABLE",
            )
        public_url = f"https://{dns_name}"
        self._running = True
        self._provider = "tailscale"
        self._public_url = public_url
        self._process = None
        self._last_error = None
        self._touch_remote_activity_locked()
        return public_url

    def _record_output_locked(self, line: str) -> None:
        line = line.rstrip("\r\n")
        if not line:
            return
        self._stderr_tail.append(line[:400])
        if len(self._stderr_tail) > 40:
            del self._stderr_tail[:-40]

    def _teardown_cloudflared_locked(self) -> None:
        proc = self._process
        if proc is not None:
            self._terminate_process(proc)
        for thread in list(self._reader_threads):
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._reader_threads = []
        self._process = None
        self._active_proxy = None

    def _start_cloudflared_locked(self) -> dict[str, Any]:
        path = self._cloudflared_bin
        if not path:
            raise TunnelError("cloudflared binary not found", code="TUNNEL_NOT_INSTALLED")
        self.validate_tunnel_port(self.remote_port)
        cmd = [path, *self._cloudflared_args()]
        proxy_config = self._detect_proxy()
        child_env = proxy_config.child_env(os.environ)
        self._stderr_tail = []
        try:
            proc = self._popen_factory(cmd, env=child_env)
        except Exception as exc:
            raise TunnelError(f"failed to launch cloudflared: {exc}", code="CLOUDFLARED_FAILED") from exc
        self._process = proc
        self._active_proxy = proxy_config
        found_event = threading.Event()
        found_url: dict[str, str] = {}

        def pump(stream: Any) -> None:
            if stream is None:
                return
            try:
                for raw_line in iter(stream.readline, ""):
                    if not isinstance(raw_line, str):
                        continue
                    # Match before touching the state lock: start() holds
                    # self._lock while waiting for found_event, so the reader
                    # thread must never block on it before signaling success.
                    match = CLOUDFLARED_URL_RE.search(raw_line)
                    if match and not found_event.is_set():
                        found_url["url"] = match.group(0)
                        found_event.set()
                    with self._output_lock:
                        self._record_output_locked(raw_line)
            except Exception:
                return

        threads: list[threading.Thread] = []
        for stream_name in ("stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None:
                thread = threading.Thread(target=pump, args=(stream,), daemon=True, name=f"cloudflared-{stream_name}")
                thread.start()
                threads.append(thread)
        self._reader_threads = threads

        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if found_event.wait(0.05):
                break
            poll = getattr(proc, "poll", None)
            if poll is not None and poll() is not None:
                # Give the reader threads one short moment to flush the final lines.
                found_event.wait(0.1)
                break
        if not found_event.is_set():
            self._teardown_cloudflared_locked()
            with self._output_lock:
                tail = " | ".join(self._stderr_tail[-6:])
            raise TunnelError(
                f"cloudflared did not report a trycloudflare URL within {self.start_timeout:.1f}s"
                + (f" ({tail})" if tail else ""),
                code="CLOUDFLARED_FAILED",
            )
        poll = getattr(proc, "poll", None)
        if poll is not None and poll() is not None:
            self._teardown_cloudflared_locked()
            with self._output_lock:
                tail = " | ".join(self._stderr_tail[-6:])
            raise TunnelError(
                f"cloudflared exited before tunnel became ready: {tail}",
                code="CLOUDFLARED_FAILED",
            )
        public_url = found_url["url"]
        if self.verify_timeout > 0:
            deadline = time.monotonic() + self.verify_timeout
            last_detail = "verification timed out"
            verified = False
            while True:
                poll = getattr(proc, "poll", None)
                if poll is not None and poll() is not None:
                    last_detail = "cloudflared exited during verification"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    ok, detail = self._public_url_probe(
                        public_url, min(5.0, max(0.5, remaining))
                    )
                except Exception as exc:
                    ok, detail = False, f"probe error: {exc}"
                last_detail = detail
                if ok:
                    verified = True
                    break
                sleep_for = min(1.0, max(0.0, deadline - time.monotonic()))
                if sleep_for > 0:
                    time.sleep(sleep_for)
            if not verified:
                self._teardown_cloudflared_locked()
                with self._output_lock:
                    tail = " | ".join(self._stderr_tail[-6:])
                raise TunnelError(
                    f"public tunnel URL {public_url} is not reachable: {last_detail}"
                    + (f" ({tail})" if tail else ""),
                    code="TUNNEL_UNREACHABLE",
                )
        self._running = True
        self._provider = "cloudflared"
        self._public_url = public_url
        self._last_error = None
        self._touch_remote_activity_locked()
        return public_url

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._is_running_locked():
                return self.status()
            self._stop_proxy_watcher_locked()
            self._teardown_cloudflared_locked()
            providers = self._preferred_order()
            if not providers:
                if self._preferred:
                    error = TunnelNotInstalledError(
                        f"TUNNEL_NOT_INSTALLED: configured tunnel provider {self._preferred} is not available"
                    )
                else:
                    error = TunnelNotInstalledError(
                        "TUNNEL_NOT_INSTALLED: neither tailscale nor cloudflared is available on PATH"
                    )
                self._last_error = str(error)
                raise error
            errors: list[str] = []
            for provider in providers:
                try:
                    if provider == "tailscale":
                        self._start_tailscale_locked()
                        self._active_proxy = None
                    else:
                        self._start_cloudflared_locked()
                        self._start_proxy_watcher_locked()
                    return self.status()
                except TunnelError as exc:
                    errors.append(f"{provider}: {exc}")
                except Exception as exc:  # pragma: no cover - defensive
                    errors.append(f"{provider}: unexpected error: {exc}")
            message = "TUNNEL_START_FAILED: " + "; ".join(errors)
            self._last_error = message
            raise TunnelError(message, code="TUNNEL_START_FAILED")

    def _preferred_order(self) -> list[str]:
        order: list[str] = []
        if self._preferred == "cloudflared":
            candidates = ["cloudflared"]
        elif self._preferred == "tailscale":
            candidates = ["tailscale"]
        else:
            candidates = ["tailscale", "cloudflared"]
        for provider in candidates:
            if provider == "tailscale" and self._tailscale_bin:
                order.append(provider)
            elif provider == "cloudflared" and self._cloudflared_bin:
                order.append(provider)
        return order

    # ------------------------------------------------------------------
    # Proxy auto-follow for cloudflared
    # ------------------------------------------------------------------
    def _start_proxy_watcher_locked(self) -> None:
        if self.proxy_watch_interval <= 0:
            return
        if self._provider != "cloudflared" or not self._running:
            return
        existing = self._proxy_thread
        if existing is not None and existing.is_alive():
            return
        stop_event = threading.Event()
        self._proxy_watch_stop = stop_event
        thread = threading.Thread(
            target=self._proxy_watch_loop,
            args=(stop_event,),
            daemon=True,
            name="cloudflared-proxy-watch",
        )
        self._proxy_thread = thread
        thread.start()

    def _stop_proxy_watcher_locked(self) -> None:
        self._proxy_watch_stop.set()
        thread = self._proxy_thread
        self._proxy_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _proxy_watch_loop(self, stop_event: threading.Event) -> None:
        interval = max(0.01, self.proxy_watch_interval)
        while not stop_event.wait(interval):
            detected = self._detect_proxy_optional()
            if detected is None or stop_event.is_set():
                continue
            status_to_emit: dict[str, Any] | None = None
            acquired = False
            while not stop_event.is_set():
                if self._lock.acquire(timeout=0.05):
                    acquired = True
                    break
            if not acquired:
                return
            try:
                if stop_event.is_set():
                    return
                if not self._running or self._provider != "cloudflared":
                    return
                if not self._cloudflared_alive_locked():
                    self._running = False
                    self._provider = None
                    self._public_url = None
                    self._last_error = self._last_error or "cloudflared process exited unexpectedly"
                    return
                active = self._active_proxy or self._detect_proxy()
                if detected.fingerprint() == active.fingerprint():
                    continue
                self._teardown_cloudflared_locked()
                try:
                    self._start_cloudflared_locked()
                except Exception as exc:
                    self._running = False
                    self._provider = None
                    self._public_url = None
                    self._active_proxy = None
                    self._last_error = f"tunnel auto-restart failed after proxy change: {exc}"
                    if self._proxy_thread is threading.current_thread():
                        self._proxy_thread = None
                    status_to_emit = self.status()
                    stop_event.set()
                else:
                    status_to_emit = self.status()
            finally:
                self._lock.release()
            if status_to_emit is not None:
                self._notify_state_callback(status_to_emit)
            if stop_event.is_set():
                return

    # ------------------------------------------------------------------
    # Tunnels left behind by an earlier daemon process
    # ------------------------------------------------------------------
    def _query_funnel(self) -> tuple[bool, str | None]:
        """Return (known, public_url) for a funnel that targets our remote port."""

        if not self._tailscale_bin:
            return True, None
        try:
            proc = self._runner(
                [self._tailscale_bin, "funnel", "status", "--json"], timeout=min(10.0, self.start_timeout)
            )
            config = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout else None
            if not isinstance(config, Mapping):
                return False, None
            public = config.get("AllowFunnel") or {}
            for host, web in (config.get("Web") or {}).items():
                for handler in (web.get("Handlers") or {}).values():
                    target = str(handler.get("Proxy") or "").rstrip("/")
                    if public.get(host) and target.rsplit(":", 1)[-1] == str(self.remote_port):
                        return True, f"https://{host.removesuffix(':443')}"
            return True, None
        except Exception:
            return False, None

    def _orphaned_cloudflared(self) -> list[Any]:
        """cloudflared processes with exactly the arguments this class uses."""

        try:
            import psutil

            found = []
            for proc in psutil.process_iter(["name", "cmdline"]):
                name = str(proc.info.get("name") or "").lower()
                args = list(proc.info.get("cmdline") or [])[1:]
                if name.startswith("cloudflared") and args == self._cloudflared_args():
                    found.append(proc)
            return found
        except Exception:
            return []

    def _cloudflared_args(self) -> list[str]:
        return ["tunnel", "--url", self.target_url, "--no-autoupdate", "--protocol", "http2"]

    def reconcile_leftovers(self) -> dict[str, Any]:
        """Take account of tunnels that outlived the previous daemon process.

        ``tailscale funnel --bg`` keeps running after a crash or hard restart.
        Adopting it makes the reported state true again and puts it back under
        the stop button and the idle timeout. An orphaned cloudflared has a
        random URL nobody can look up any more, so it is ended.
        """

        with self._lock:
            if not self._is_running_locked():
                for proc in self._orphaned_cloudflared():
                    self._terminate_process(proc)
                _known, public_url = self._query_funnel()
                if public_url:
                    self._running = True
                    self._provider = "tailscale"
                    self._public_url = public_url
                    self._process = None
                    self._last_error = None
                    self._touch_remote_activity_locked()
            return self.status()

    # ------------------------------------------------------------------
    # Stop
    # ------------------------------------------------------------------
    @staticmethod
    def _terminate_process(proc: Any) -> None:
        if proc is None:
            return
        poll = getattr(proc, "poll", None)
        try:
            if poll is not None and poll() is not None:
                return
        except Exception:
            pass
        terminate = getattr(proc, "terminate", None)
        if callable(terminate):
            try:
                terminate()
            except Exception:
                pass
        wait = getattr(proc, "wait", None)
        if callable(wait):
            try:
                wait(timeout=3.0)
                return
            except Exception:
                pass
        kill = getattr(proc, "kill", None)
        if callable(kill):
            try:
                kill()
            except Exception:
                pass
            if callable(wait):
                try:
                    wait(timeout=2.0)
                except Exception:
                    pass

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_proxy_watcher_locked()
            if not self._running and self._provider is None:
                self.reconcile_leftovers()
            provider = self._provider
            running = self._running
            if not running and provider is None:
                return self.status()
            error: TunnelError | None = None
            if provider == "tailscale" and self._tailscale_bin:
                try:
                    proc = self._runner(
                        [self._tailscale_bin, "funnel", "off"],
                        timeout=self.stop_timeout,
                    )
                    if proc.returncode != 0:
                        detail = ((proc.stderr or "") + " " + (proc.stdout or "")).strip()[:300]
                        error = TunnelError(
                            f"tailscale funnel off exited with {proc.returncode}: {detail}",
                            code="TUNNEL_STOP_FAILED",
                        )
                    # The accepted "off" syntax differs between CLI versions, and
                    # reporting a public tunnel as closed must never be a guess.
                    known, still_public = self._query_funnel()
                    if known and still_public:
                        self._runner(
                            [self._tailscale_bin, "funnel", "--https=443", "off"],
                            timeout=self.stop_timeout,
                        )
                        known, still_public = self._query_funnel()
                    if known:
                        error = (
                            TunnelError(
                                f"tailscale funnel is still public at {still_public}; "
                                "run: tailscale funnel reset",
                                code="TUNNEL_STOP_FAILED",
                            )
                            if still_public
                            else None
                        )
                except Exception as exc:
                    error = TunnelError(f"failed to stop tailscale funnel: {exc}", code="TUNNEL_STOP_FAILED")
            elif provider == "cloudflared":
                self._teardown_cloudflared_locked()
            if error is None:
                self._running = False
                self._provider = None
                self._public_url = None
                self._active_proxy = None
            else:
                self._last_error = str(error)
                raise error
            return self.status()
