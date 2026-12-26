"""OAuth 2.1 (PKCE) + one-time local PIN authentication and Kill Switch.

The remote Streamable HTTP port is physically isolated from the local admin
port.  It exposes only ``/mcp`` (protected by OAuth access tokens) and the
OAuth discovery/authorization endpoints below.  A one-time 6-digit PIN shown
only in the local console is required to approve an authorization code.

Kill Switch semantics (SPEC v3.1 section 3.1):
- When paused, remote writes return HTTP ``403 WRITE_PAUSED`` while reads stay
  available, turning the remote channel into a read-only interface.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from daemon.auth import secure_runtime_file

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
WRITE_PAUSED_CODE = "WRITE_PAUSED"
PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
REDIRECT_FORBIDDEN_SCHEMES = {"javascript", "data", "vbscript", "file"}
# A six-digit PIN is only safe while guesses are scarce: 5 per lockout, and
# lockouts double from one minute up to an hour.
PIN_MAX_FAILURES = 5
PIN_LOCK_BASE_SECONDS = 60
PIN_LOCK_MAX_SECONDS = 3600

OAUTH_PUBLIC_PATHS = frozenset(
    {
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/oauth/register",
        "/oauth/authorize",
        "/oauth/token",
        "/oauth/revoke",
    }
)

NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Do not add form-action here: browsers enforce the initiating page's
    # form-action directive across the 303 redirect back to Google's
    # external OAuth redirect_uri, which would trap the PIN page.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
}


class OAuthError(Exception):
    """Structured OAuth error translated by HTTP route handlers."""

    def __init__(self, error: str, description: str = "", *, status_code: int = 400) -> None:
        super().__init__(f"{error}: {description}" if description else error)
        self.error = error
        self.description = description
        self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.error}
        if self.description:
            payload["error_description"] = self.description
        return payload


class WritePausedError(RuntimeError):
    """Raised when a remote write is attempted while the Kill Switch is on."""

    code = WRITE_PAUSED_CODE
    status_code = 403

    def __init__(self, message: str = "remote writes are temporarily paused") -> None:
        super().__init__(message)
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return write_paused_payload(self.message)


def write_paused_payload(message: str = "remote writes are temporarily paused") -> dict[str, Any]:
    return {
        "ok": False,
        "status": 403,
        "error": WRITE_PAUSED_CODE,
        "error_code": WRITE_PAUSED_CODE,
        "message": message,
    }


class KillSwitch:
    """Thread-safe global pause-writes switch."""

    def __init__(self, initial_paused: bool = False) -> None:
        self._lock = threading.RLock()
        self._paused = bool(initial_paused)

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def set_paused(self, paused: bool) -> bool:
        if not isinstance(paused, bool):
            raise TypeError("paused must be a bool")
        with self._lock:
            self._paused = paused
            return self._paused

    def require_writable(self) -> None:
        if self.is_paused():
            raise WritePausedError()


def _b64url_no_pad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def compute_pkce_challenge(verifier: str) -> str:
    return _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest())


def verify_pkce_s256(verifier: Any, expected_challenge: str) -> bool:
    if not isinstance(verifier, str) or not PKCE_VERIFIER_RE.fullmatch(verifier):
        return False
    if not isinstance(expected_challenge, str):
        return False
    computed = compute_pkce_challenge(verifier)
    return hmac.compare_digest(computed, expected_challenge)


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    if name in headers:
        return headers[name]
    lname = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == lname:
            return value
    return None


def resolve_public_base_url(
    headers: Mapping[str, str],
    *,
    fallback: str | None = None,
) -> str:
    """Resolve the externally visible base URL before building OAuth metadata."""

    def _valid_host(raw: Any) -> str:
        if not isinstance(raw, str):
            return ""
        cleaned = raw.strip()
        if not cleaned or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", cleaned):
            return ""
        return cleaned

    fallback_url = ""
    if isinstance(fallback, str):
        candidate = fallback.strip().rstrip("/")
        if candidate:
            try:
                fallback_parts = urlsplit(candidate)
            except ValueError:
                fallback_parts = None
            if (
                fallback_parts is not None
                and fallback_parts.scheme.lower() in ("http", "https")
                and fallback_parts.netloc
            ):
                fallback_url = candidate

    host = _valid_host(_header_value(headers, "host"))
    if not host:
        forwarded_host = _header_value(headers, "x-forwarded-host")
        if isinstance(forwarded_host, str):
            forwarded_host = forwarded_host.split(",")[0].strip()
        host = _valid_host(forwarded_host)

    if not host:
        return fallback_url or "http://127.0.0.1"

    try:
        hostname = (urlsplit(f"//{host}").hostname or "").lower()
    except ValueError:
        hostname = ""

    # Behind Tailscale/Cloudflare the local listener can observe a loopback
    # Host header. Prefer the active public HTTPS tunnel URL so discovery
    # metadata never advertises 127.0.0.1:28800 to Gemini/Google.
    if hostname in ("127.0.0.1", "localhost", "::1") and fallback_url:
        if urlsplit(fallback_url).scheme.lower() == "https":
            return fallback_url

    proto = _header_value(headers, "x-forwarded-proto") or ""
    proto = proto.split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http" if hostname in ("127.0.0.1", "localhost", "::1") else "https"
    return f"{proto}://{host}".rstrip("/")


def build_authorization_server_metadata(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "scopes_supported": ["mcp"],
    }


def build_protected_resource_metadata(base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["mcp"],
    }


@dataclass
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: list[str]
    token_endpoint_auth_method: str
    client_secret_sha256: str | None
    created_at: int


@dataclass
class AuthCodeRecord:
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str
    expires_at: float
    created_at: float


@dataclass
class AccessTokenRecord:
    token: str
    client_id: str
    scope: str
    issued_at: float
    expires_at: float


@dataclass
class RefreshTokenRecord:
    token: str
    client_id: str
    scope: str
    issued_at: float
    expires_at: float


def _validate_redirect_uri(uri: Any) -> str:
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must be a non-empty string")
    if any(ch in uri for ch in ("\r", "\n", "\x00")) or "#" in uri:
        raise OAuthError("invalid_redirect_uri", "redirect_uri contains forbidden characters")
    try:
        split = urlsplit(uri)
    except ValueError as exc:
        raise OAuthError("invalid_redirect_uri", f"invalid redirect_uri: {exc}") from exc
    scheme = split.scheme.lower()
    if scheme in REDIRECT_FORBIDDEN_SCHEMES or scheme not in ("http", "https"):
        raise OAuthError("invalid_redirect_uri", "redirect_uri must use http or https")
    if not split.netloc:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must include a host")
    return uri


def _append_query_params(uri: str, extra: Mapping[str, str]) -> str:
    parts = urlsplit(uri)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    for key, value in extra.items():
        pairs.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


class RemoteAuthManager:
    """OAuth 2.1/PIN state machine and route handlers.

    When ``state_path`` is provided, registered clients and active token
    records (stored as SHA-256 hashes only) are persisted atomically so a
    daemon restart does not force Gemini to re-run OAuth/PIN.
    Short-lived authorization codes and the one-time PIN stay in memory.
    """

    STATE_FILE_VERSION = 1

    @staticmethod
    def _sha256_text(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def __init__(
        self,
        *,
        initial_paused: bool = False,
        clock: Callable[[], float] | None = None,
        access_token_ttl: int = 3600,
        refresh_token_ttl: int = 30 * 24 * 3600,
        code_ttl: int = 120,
        audit_callback: Callable[[str, dict[str, Any]], None] | None = None,
        public_url_provider: Callable[[], str | None] | None = None,
        state_path: str | os.PathLike[str] | None = None,
    ) -> None:
        if access_token_ttl <= 0 or refresh_token_ttl <= 0 or code_ttl <= 0:
            raise ValueError("token/code TTLs must be positive")
        self._clock = clock or time.time
        self.access_token_ttl = int(access_token_ttl)
        self.refresh_token_ttl = int(refresh_token_ttl)
        self.code_ttl = int(code_ttl)
        self._audit_callback = audit_callback
        self._public_url_provider = public_url_provider
        self.state_path = Path(state_path).expanduser() if state_path is not None else None
        self._lock = threading.RLock()
        self.kill_switch = KillSwitch(initial_paused)

        self._pin = self._new_pin_code()
        self._pin_failures = 0
        self._pin_lockouts = 0
        self._pin_locked_until = 0.0
        self._clients: dict[str, OAuthClient] = {}
        self._codes: dict[str, AuthCodeRecord] = {}
        self._access_tokens: dict[str, AccessTokenRecord] = {}
        self._refresh_tokens: dict[str, RefreshTokenRecord] = {}
        self._register_timestamps: list[float] = []
        self._load_state_locked()

    # ------------------------------------------------------------------
    # Persistent state (hashed tokens only, atomic write, 0600/icacls)
    # ------------------------------------------------------------------
    def _load_state_locked(self) -> None:
        path = self.state_path
        if path is None or not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            _LOGGER.warning("ignoring unreadable OAuth state file: %s", type(exc).__name__)
            self._audit("state_load_failed", {"reason": type(exc).__name__})
            return
        if not isinstance(raw, dict) or raw.get("version") != self.STATE_FILE_VERSION:
            return
        now = self._clock()
        clients_loaded = 0
        raw_clients = raw.get("clients")
        if isinstance(raw_clients, dict):
            for cid, item in raw_clients.items():
                if not isinstance(cid, str) or not isinstance(item, dict):
                    continue
                redirect_uris = item.get("redirect_uris")
                if not isinstance(redirect_uris, list) or not all(isinstance(u, str) for u in redirect_uris):
                    continue
                auth_method = item.get("token_endpoint_auth_method")
                if auth_method not in ("none", "client_secret_post"):
                    continue
                secret_hash = item.get("client_secret_sha256")
                if secret_hash is not None and not isinstance(secret_hash, str):
                    continue
                try:
                    created_at = int(item.get("created_at", 0))
                except (TypeError, ValueError):
                    created_at = 0
                client_name = item.get("client_name")
                if not isinstance(client_name, str) or not client_name:
                    client_name = "Gemini Custom App"
                self._clients[cid] = OAuthClient(
                    client_id=cid,
                    client_name=client_name,
                    redirect_uris=list(redirect_uris),
                    token_endpoint_auth_method=auth_method,
                    client_secret_sha256=secret_hash,
                    created_at=created_at,
                )
                clients_loaded += 1

        access_loaded = 0
        raw_access = raw.get("access_tokens")
        if isinstance(raw_access, dict):
            for key, item in raw_access.items():
                if not isinstance(key, str) or not isinstance(item, dict):
                    continue
                client_id = item.get("client_id")
                scope = item.get("scope")
                if not isinstance(client_id, str) or client_id not in self._clients:
                    continue
                if not isinstance(scope, str) or not scope:
                    continue
                try:
                    issued_at = float(item.get("issued_at", 0))
                    expires_at = float(item.get("expires_at", 0))
                except (TypeError, ValueError):
                    continue
                if now >= expires_at:
                    continue
                self._access_tokens[key] = AccessTokenRecord(
                    token=key,
                    client_id=client_id,
                    scope=scope,
                    issued_at=issued_at,
                    expires_at=expires_at,
                )
                access_loaded += 1

        refresh_loaded = 0
        raw_refresh = raw.get("refresh_tokens")
        if isinstance(raw_refresh, dict):
            for key, item in raw_refresh.items():
                if not isinstance(key, str) or not isinstance(item, dict):
                    continue
                client_id = item.get("client_id")
                scope = item.get("scope")
                if not isinstance(client_id, str) or client_id not in self._clients:
                    continue
                if not isinstance(scope, str) or not scope:
                    continue
                try:
                    issued_at = float(item.get("issued_at", 0))
                    expires_at = float(item.get("expires_at", 0))
                except (TypeError, ValueError):
                    continue
                if now >= expires_at:
                    continue
                self._refresh_tokens[key] = RefreshTokenRecord(
                    token=key,
                    client_id=client_id,
                    scope=scope,
                    issued_at=issued_at,
                    expires_at=expires_at,
                )
                refresh_loaded += 1

        if clients_loaded or access_loaded or refresh_loaded:
            self._audit(
                "state_restored",
                {
                    "clients": clients_loaded,
                    "access_tokens": access_loaded,
                    "refresh_tokens": refresh_loaded,
                },
            )

    def _persist_locked(self) -> bool:
        path = self.state_path
        if path is None:
            return True
        now = self._clock()
        state: dict[str, Any] = {
            "version": self.STATE_FILE_VERSION,
            "clients": {
                cid: {
                    "client_name": client.client_name,
                    "redirect_uris": list(client.redirect_uris),
                    "token_endpoint_auth_method": client.token_endpoint_auth_method,
                    "client_secret_sha256": client.client_secret_sha256,
                    "created_at": client.created_at,
                }
                for cid, client in self._clients.items()
            },
            "access_tokens": {
                key: {
                    "client_id": rec.client_id,
                    "scope": rec.scope,
                    "issued_at": rec.issued_at,
                    "expires_at": rec.expires_at,
                }
                for key, rec in self._access_tokens.items()
                if now < rec.expires_at
            },
            "refresh_tokens": {
                key: {
                    "client_id": rec.client_id,
                    "scope": rec.scope,
                    "issued_at": rec.issued_at,
                    "expires_at": rec.expires_at,
                }
                for key, rec in self._refresh_tokens.items()
                if now < rec.expires_at
            },
        }
        encoded = json.dumps(state, ensure_ascii=False, indent=2)
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".oauth-state-",
                suffix=".tmp",
                dir=str(path.parent),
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
            secure_runtime_file(tmp_path)
            os.replace(tmp_path, path)
            tmp_path = None
            return True
        except Exception as exc:
            _LOGGER.warning("failed to persist OAuth state: %s", type(exc).__name__)
            self._audit(
                "state_persist_failed",
                {"reason": f"{type(exc).__name__}: {exc}"[:200]},
            )
            return False
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Audit helper
    # ------------------------------------------------------------------
    def _audit(self, event: str, detail: Mapping[str, Any] | None = None) -> None:
        if self._audit_callback is None:
            return
        try:
            self._audit_callback(event, dict(detail or {}))
        except Exception:
            # Audit failures must never break the authentication flow.
            pass

    # ------------------------------------------------------------------
    # One-time PIN
    # ------------------------------------------------------------------
    def _new_pin_code(self) -> str:
        while True:
            candidate = f"{secrets.randbelow(1_000_000):06d}"
            if getattr(self, "_pin", None) != candidate:
                return candidate

    @staticmethod
    def _valid_pin_format(pin: Any) -> bool:
        return isinstance(pin, str) and len(pin) == 6 and pin.isdigit()

    def get_pin(self) -> str:
        with self._lock:
            return self._pin

    def reset_pin(self, *, revoke_tokens: bool = False) -> dict[str, Any]:
        with self._lock:
            old_pin = self._pin
            self._pin = self._new_pin_code()
            self._clear_pin_failures_locked()
            self._codes.clear()
            revoked_access = 0
            revoked_refresh = 0
            if revoke_tokens:
                revoked_access = len(self._access_tokens)
                revoked_refresh = len(self._refresh_tokens)
                self._access_tokens.clear()
                self._refresh_tokens.clear()
                self._persist_locked()
            result = {
                "pin": self._pin,
                "rotated": self._pin != old_pin,
                "revoked_access_tokens": revoked_access,
                "revoked_refresh_tokens": revoked_refresh,
            }
        self._audit("pin_reset", {"revoke_tokens": bool(revoke_tokens), **{k: result[k] for k in ("revoked_access_tokens", "revoked_refresh_tokens")}})
        return result

    def _clear_pin_failures_locked(self) -> None:
        self._pin_failures = 0
        self._pin_lockouts = 0
        self._pin_locked_until = 0.0

    def _record_pin_failure_locked(self) -> None:
        # Counted across all clients: behind the tunnel every caller has the
        # same address, and registering new clients is free.
        self._pin_failures += 1
        if self._pin_failures < PIN_MAX_FAILURES:
            return
        delay = min(PIN_LOCK_MAX_SECONDS, PIN_LOCK_BASE_SECONDS * 2**self._pin_lockouts)
        self._pin_failures = 0
        self._pin_lockouts += 1
        self._pin_locked_until = self._clock() + delay
        self._audit("pin_locked", {"seconds": delay, "lockouts": self._pin_lockouts})

    def pin_lock_remaining(self) -> int:
        """Seconds until another PIN attempt is accepted, 0 when not locked."""

        with self._lock:
            return max(0, math.ceil(self._pin_locked_until - self._clock()))

    def consume_pin(self, pin: Any) -> bool:
        with self._lock:
            if self.pin_lock_remaining() > 0:
                self._audit("pin_rejected", {"reason": "locked"})
                return False
            if not self._valid_pin_format(pin):
                self._audit("pin_rejected", {"reason": "invalid_format"})
                return False
            ok = hmac.compare_digest(str(pin), self._pin)
            if not ok:
                self._audit("pin_rejected", {"reason": "mismatch"})
                self._record_pin_failure_locked()
                return False
            self._clear_pin_failures_locked()
            # One-time PIN: rotate immediately after successful consumption.
            self._pin = self._new_pin_code()
        self._audit("pin_accepted", {})
        return True

    def revoke_all_tokens(self, *, rotate_pin: bool = False) -> dict[str, Any]:
        with self._lock:
            revoke_access = len(self._access_tokens)
            revoke_refresh = len(self._refresh_tokens)
            revoke_codes = len(self._codes)
            self._access_tokens.clear()
            self._refresh_tokens.clear()
            self._codes.clear()
            self._persist_locked()
            if rotate_pin:
                self._pin = self._new_pin_code()
            result = {
                "revoked_access_tokens": revoke_access,
                "revoked_refresh_tokens": revoke_refresh,
                "revoked_auth_codes": revoke_codes,
                "pin": self._pin,
            }
        self._audit(
            "tokens_revoked",
            {
                "revoked_access_tokens": revoke_access,
                "revoked_refresh_tokens": revoke_refresh,
                "rotated_pin": bool(rotate_pin),
            },
        )
        return result

    # ------------------------------------------------------------------
    # Dynamic Client Registration (RFC 7591)
    # ------------------------------------------------------------------
    def register_client(self, metadata: Any) -> dict[str, Any]:
        if not isinstance(metadata, Mapping):
            raise OAuthError("invalid_client_metadata", "body must be a JSON object")
        redirect_uris_raw = metadata.get("redirect_uris")
        if not isinstance(redirect_uris_raw, list) or not redirect_uris_raw:
            raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty array")
        if len(redirect_uris_raw) > 20:
            raise OAuthError("invalid_redirect_uri", "too many redirect_uris")
        redirect_uris = [_validate_redirect_uri(item) for item in redirect_uris_raw]

        auth_method = metadata.get("token_endpoint_auth_method", "none")
        if auth_method is None:
            auth_method = "none"
        if auth_method not in ("none", "client_secret_post"):
            raise OAuthError(
                "invalid_client_metadata",
                "token_endpoint_auth_method must be none or client_secret_post",
            )

        grant_types = metadata.get("grant_types", ["authorization_code", "refresh_token"])
        if not isinstance(grant_types, list) or not grant_types:
            raise OAuthError("invalid_client_metadata", "grant_types must be a non-empty array")
        allowed_grants = {"authorization_code", "refresh_token"}
        if any(not isinstance(g, str) or g not in allowed_grants for g in grant_types):
            raise OAuthError("invalid_client_metadata", "unsupported grant_types")
        if "authorization_code" not in grant_types:
            raise OAuthError("invalid_client_metadata", "authorization_code grant is required")

        response_types = metadata.get("response_types", ["code"])
        if not isinstance(response_types, list) or response_types != ["code"]:
            raise OAuthError("invalid_client_metadata", "response_types must be [\"code\"]")

        client_name = metadata.get("client_name", "Gemini Custom App")
        if client_name is None:
            client_name = "Gemini Custom App"
        if not isinstance(client_name, str) or not client_name.strip():
            raise OAuthError("invalid_client_metadata", "client_name must be a non-empty string")
        client_name = client_name.strip()[:200]

        client_id = "mcp_client_" + secrets.token_hex(12)
        client_secret = (
            secrets.token_urlsafe(32) if auth_method == "client_secret_post" else None
        )
        client_secret_hash = self._sha256_text(client_secret) if client_secret else None
        now = self._clock()
        client = OAuthClient(
            client_id=client_id,
            client_name=client_name,
            redirect_uris=redirect_uris,
            token_endpoint_auth_method=auth_method,
            client_secret_sha256=client_secret_hash,
            created_at=int(now),
        )
        with self._lock:
            reg_window_s = float(getattr(self, "REGISTER_RATE_WINDOW_S", 60.0))
            reg_max = int(getattr(self, "REGISTER_RATE_MAX", 30))
            max_clients = int(getattr(self, "MAX_REGISTERED_CLIENTS", 128))
            self._register_timestamps = [
                ts for ts in self._register_timestamps if now - ts < reg_window_s
            ]
            if len(self._register_timestamps) >= reg_max:
                raise OAuthError(
                    "too_many_requests",
                    "client registration rate limit exceeded",
                    status_code=429,
                )
            self._register_timestamps.append(now)
            if len(self._clients) >= max_clients:
                active_client_ids = {
                    rec.client_id for rec in self._access_tokens.values()
                } | {
                    rec.client_id for rec in self._refresh_tokens.values()
                }
                evict_candidates = sorted(
                    self._clients.values(),
                    key=lambda c: (c.client_id in active_client_ids, c.created_at),
                )
                overflow = len(self._clients) - max_clients + 1
                for old_client in evict_candidates[:overflow]:
                    self._clients.pop(old_client.client_id, None)
            self._clients[client_id] = client
            self._persist_locked()
        self._audit(
            "client_registered",
            {"client_id": client_id, "auth_method": auth_method, "redirect_uris_count": len(redirect_uris)},
        )
        response: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": client.created_at,
            "client_name": client_name,
            "redirect_uris": list(redirect_uris),
            "grant_types": list(grant_types),
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            response["client_secret"] = client_secret
            response["client_secret_expires_at"] = 0
        return response

    # ------------------------------------------------------------------
    # Authorization request validation / HTML
    # ------------------------------------------------------------------
    @staticmethod
    def _single_value(data: Mapping[str, Any], key: str) -> str | None:
        value = data.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if value is None:
            return None
        if not isinstance(value, str):
            raise OAuthError("invalid_request", f"{key} must be a string")
        return value

    def _validate_authorize_data(self, data: Mapping[str, Any]) -> dict[str, Any]:
        response_type = self._single_value(data, "response_type")
        client_id = self._single_value(data, "client_id")
        redirect_uri = self._single_value(data, "redirect_uri")
        code_challenge = self._single_value(data, "code_challenge")
        code_challenge_method = self._single_value(data, "code_challenge_method")
        state = self._single_value(data, "state")
        scope = self._single_value(data, "scope") or "mcp"

        if not response_type:
            raise OAuthError("invalid_request", "missing response_type")
        if response_type != "code":
            raise OAuthError("unsupported_response_type", "only response_type=code is supported")
        if not client_id:
            raise OAuthError("invalid_client", "missing client_id")
        with self._lock:
            client = self._clients.get(client_id)
        if client is None:
            raise OAuthError("invalid_client", "unknown client_id")
        if not redirect_uri or redirect_uri not in client.redirect_uris:
            raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
        if not code_challenge_method or code_challenge_method != "S256":
            raise OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required")
        if not code_challenge or not PKCE_CHALLENGE_RE.fullmatch(code_challenge):
            raise OAuthError("invalid_request", "invalid PKCE code_challenge")
        if len(scope) > 200 or not scope.strip():
            raise OAuthError("invalid_request", "invalid scope")
        if state is not None and len(state) > 2000:
            raise OAuthError("invalid_request", "state parameter too long")
        return {
            "client": client,
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "scope": scope,
            "state": state,
            "response_type": "code",
        }

    @staticmethod
    def _render_authorize_html(validated: Mapping[str, Any]) -> str:
        client: OAuthClient = validated["client"]
        hidden_fields = {
            "response_type": "code",
            "client_id": validated["client_id"],
            "redirect_uri": validated["redirect_uri"],
            "code_challenge": validated["code_challenge"],
            "code_challenge_method": "S256",
            "scope": validated["scope"],
        }
        state = validated.get("state")
        if state is not None:
            hidden_fields["state"] = state
        hidden_html = "\n".join(
            f'<input type="hidden" name="{html.escape(str(k), quote=True)}" value="{html.escape(str(v), quote=True)}">'
            for k, v in hidden_fields.items()
        )
        client_name = html.escape(client.client_name, quote=True)
        scope_text = html.escape(validated["scope"], quote=True)
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Antigravity Advisor - 远程授权确认</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         background: #0f172a; color: #e2e8f0; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
  main {{ width: min(440px, calc(100vw - 32px)); background: #1e293b; border: 1px solid #334155;
          border-radius: 16px; padding: 28px; box-shadow: 0 20px 50px rgba(0,0,0,.35); }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  p {{ margin: 8px 0; line-height: 1.55; color: #cbd5e1; font-size: 14px; }}
  .client {{ font-weight: 700; color: #7dd3fc; }}
  .notice {{ background: #0f172a; border: 1px dashed #475569; border-radius: 10px; padding: 12px;
             font-size: 13px; color: #fbbf24; margin: 16px 0; }}
  label {{ display: block; margin: 16px 0 6px; font-size: 13px; color: #94a3b8; }}
  input[type=text] {{ width: 100%; box-sizing: border-box; padding: 12px 14px; border-radius: 10px;
                      border: 1px solid #475569; background: #0f172a; color: #f8fafc;
                      font-size: 24px; letter-spacing: .35em; text-align: center; }}
  input[type=text]:focus {{ outline: 2px solid #38bdf8; border-color: #38bdf8; }}
  button {{ width: 100%; margin-top: 18px; padding: 12px; border: 0; border-radius: 10px;
            background: #0ea5e9; color: #082f49; font-weight: 700; font-size: 15px; cursor: pointer; }}
  button:hover {{ background: #38bdf8; }}
  small {{ display: block; margin-top: 14px; color: #64748b; line-height: 1.5; }}
</style>
</head>
<body>
<main>
  <h1>授权远程 MCP 访问</h1>
  <p>应用 <span class="client">{client_name}</span> 请求访问本机 Antigravity 顾问远程 MCP 服务。</p>
  <p>授权范围：<code>{scope_text}</code>（仅限审阅收件箱、只读代码补读、裁决与受控备忘录工具）。</p>
  <div class="notice">请输入本机管理台（http://127.0.0.1:28799/console）显示的 6 位一次性 PIN 码。授权成功后 PIN 会立即自动更换。</div>
  <form method="post" action="/oauth/authorize" autocomplete="off">
    {hidden_html}
    <label for="pin">本机一次性 PIN 码</label>
    <input id="pin" name="pin" type="text" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6"
           autocomplete="one-time-code" required autofocus placeholder="000000">
    <button type="submit">确认授权</button>
  </form>
  <small>请确认你本人刚刚在本地管理台开启了远程隧道并请求此授权；切勿将 PIN 码告诉任何人。</small>
</main>
</body>
</html>
"""

    @staticmethod
    def _render_authorize_success_html(redirect_url: str | None = None) -> str:
        if redirect_url:
            escaped_url = html.escape(redirect_url, quote=True)
            meta_refresh = f'<meta http-equiv="refresh" content="1;url={escaped_url}">'
            action_html = (
                f'<p>正在自动返回之前的页面…</p>'
                f'<a class="btn" href="{escaped_url}">立即返回</a>'
            )
        else:
            meta_refresh = ""
            action_html = (
                '<p>授权已经完成，请切回 Gemini 页面继续使用。</p>'
                '<p><small>如需重新授权，请回到 Gemini 的 MCP 连接器设置中重新点击连接。</small></p>'
            )
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{meta_refresh}
<title>Antigravity Advisor - 授权成功</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         background: #0f172a; color: #e2e8f0; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
  main {{ width: min(440px, calc(100vw - 32px)); padding: 28px; border-radius: 16px;
         background: #1e293b; border: 1px solid #334155; box-shadow: 0 20px 50px rgba(0,0,0,0.4);
         text-align: center; }}
  h1 {{ margin: 0 0 12px; font-size: 20px; color: #4ade80; }}
  p {{ margin: 0 0 14px; font-size: 14px; color: #cbd5e1; line-height: 1.6; }}
  .btn {{ display: inline-block; width: 100%; box-sizing: border-box; margin-top: 8px; padding: 12px;
          border-radius: 10px; background: #0ea5e9; color: #082f49; font-weight: 700; font-size: 15px;
          text-decoration: none; }}
  .btn:hover {{ background: #38bdf8; }}
  small {{ display: block; margin-top: 10px; color: #64748b; line-height: 1.5; }}
</style>
</head>
<body>
<main>
  <h1>✓ 授权成功</h1>
  {action_html}
</main>
</body>
</html>
"""

    # ------------------------------------------------------------------
    # Token issuance / validation
    # ------------------------------------------------------------------
    def _issue_tokens_locked(self, client_id: str, scope: str) -> dict[str, Any]:
        now = self._clock()
        access_token = secrets.token_urlsafe(32)
        access_key = self._sha256_text(access_token)
        while access_key in self._access_tokens:
            access_token = secrets.token_urlsafe(32)
            access_key = self._sha256_text(access_token)
        refresh_token = secrets.token_urlsafe(32)
        refresh_key = self._sha256_text(refresh_token)
        while refresh_key in self._refresh_tokens:
            refresh_token = secrets.token_urlsafe(32)
            refresh_key = self._sha256_text(refresh_token)
        self._access_tokens[access_key] = AccessTokenRecord(
            token=access_key,
            client_id=client_id,
            scope=scope,
            issued_at=now,
            expires_at=now + self.access_token_ttl,
        )
        self._refresh_tokens[refresh_key] = RefreshTokenRecord(
            token=refresh_key,
            client_id=client_id,
            scope=scope,
            issued_at=now,
            expires_at=now + self.refresh_token_ttl,
        )
        self._persist_locked()
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self.access_token_ttl,
            "refresh_token": refresh_token,
            "scope": scope,
        }

    def _authenticate_client(self, data: Mapping[str, Any]) -> OAuthClient:
        client_id = self._single_value(data, "client_id")
        if not client_id:
            raise OAuthError("invalid_client", "missing client_id")
        with self._lock:
            client = self._clients.get(client_id)
        if client is None:
            raise OAuthError("invalid_client", "unknown client_id")
        if client.token_endpoint_auth_method == "client_secret_post":
            secret = self._single_value(data, "client_secret")
            candidate_hash = (
                self._sha256_text(secret) if isinstance(secret, str) and secret else None
            )
            if (
                not candidate_hash
                or not client.client_secret_sha256
                or not hmac.compare_digest(candidate_hash, client.client_secret_sha256)
            ):
                raise OAuthError("invalid_client", "client authentication failed")
        return client

    def exchange_token(self, data: Mapping[str, Any]) -> dict[str, Any]:
        grant_type = self._single_value(data, "grant_type")
        if not grant_type:
            raise OAuthError("invalid_request", "missing grant_type")
        client = self._authenticate_client(data)

        if grant_type == "authorization_code":
            code = self._single_value(data, "code")
            redirect_uri = self._single_value(data, "redirect_uri")
            code_verifier = self._single_value(data, "code_verifier")
            if not code or not redirect_uri or not code_verifier:
                raise OAuthError("invalid_request", "code, redirect_uri and code_verifier are required")
            now = self._clock()
            with self._lock:
                record = self._codes.pop(code, None)
                if record is None:
                    raise OAuthError("invalid_grant", "authorization code is invalid or already used")
                if now >= record.expires_at:
                    raise OAuthError("invalid_grant", "authorization code has expired")
                if record.client_id != client.client_id:
                    raise OAuthError("invalid_grant", "authorization code was issued to another client")
                if record.redirect_uri != redirect_uri:
                    raise OAuthError("invalid_grant", "redirect_uri does not match authorization request")
                if not verify_pkce_s256(code_verifier, record.code_challenge):
                    raise OAuthError("invalid_grant", "PKCE verification failed")
                tokens = self._issue_tokens_locked(client.client_id, record.scope)
            self._audit(
                "token_issued",
                {"client_id": client.client_id, "grant_type": "authorization_code", "scope": record.scope},
            )
            return tokens

        if grant_type == "refresh_token":
            refresh_value = self._single_value(data, "refresh_token")
            if not refresh_value:
                raise OAuthError("invalid_request", "missing refresh_token")
            now = self._clock()
            refresh_key = self._sha256_text(refresh_value)
            with self._lock:
                record = self._refresh_tokens.get(refresh_key)
                if record is None:
                    raise OAuthError("invalid_grant", "refresh token is invalid or already rotated")
                if now >= record.expires_at:
                    self._refresh_tokens.pop(refresh_key, None)
                    self._persist_locked()
                    raise OAuthError("invalid_grant", "refresh token has expired")
                if record.client_id != client.client_id:
                    raise OAuthError("invalid_grant", "refresh token was issued to another client")
                self._refresh_tokens.pop(refresh_key, None)
                tokens = self._issue_tokens_locked(client.client_id, record.scope)
            self._audit(
                "token_issued",
                {"client_id": client.client_id, "grant_type": "refresh_token", "scope": record.scope},
            )
            return tokens

        raise OAuthError("unsupported_grant_type", f"unsupported grant_type: {grant_type}")

    def revoke_token(self, token: Any) -> bool:
        if not isinstance(token, str) or not token:
            return False
        token_key = self._sha256_text(token)
        with self._lock:
            removed_access = self._access_tokens.pop(token_key, None) is not None
            removed_refresh = self._refresh_tokens.pop(token_key, None) is not None
            if removed_access or removed_refresh:
                self._persist_locked()
        if removed_access or removed_refresh:
            self._audit(
                "token_revoked",
                {"kind": "access" if removed_access else "refresh"},
            )
        return removed_access or removed_refresh

    def verify_access_token(self, token: str | None) -> dict[str, Any] | None:
        if not isinstance(token, str) or not token:
            return None
        now = self._clock()
        token_key = self._sha256_text(token)
        with self._lock:
            record = self._access_tokens.get(token_key)
            if record is None:
                return None
            if now >= record.expires_at:
                self._access_tokens.pop(token_key, None)
                self._persist_locked()
                return None
            return {
                "client_id": record.client_id,
                "scope": record.scope,
                "issued_at": record.issued_at,
                "expires_at": record.expires_at,
            }

    def active_token_count(self) -> int:
        now = self._clock()
        with self._lock:
            expired = [tok for tok, rec in self._access_tokens.items() if now >= rec.expires_at]
            for tok in expired:
                self._access_tokens.pop(tok, None)
            if expired:
                self._persist_locked()
            return len(self._access_tokens)

    def registered_client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    # ------------------------------------------------------------------
    # HTTP handler helpers
    # ------------------------------------------------------------------
    def resolve_base_url(self, request: Request) -> str:
        headers = {k.lower(): v for k, v in request.headers.items()}
        fallback = self._public_url_provider() if self._public_url_provider else None
        return resolve_public_base_url(headers, fallback=fallback)

    @staticmethod
    async def _parse_body_data(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw:
            return {}
        content_type = (request.headers.get("content-type") or "").lower()
        text = raw.decode("utf-8", errors="replace")
        if "application/json" in content_type or (
            "application/x-www-form-urlencoded" not in content_type and text.lstrip().startswith("{")
        ):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise OAuthError("invalid_request", f"invalid JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise OAuthError("invalid_request", "JSON body must be an object")
            return parsed
        parsed_form = parse_qs(text, keep_blank_values=True)
        result: dict[str, Any] = {}
        for key, values in parsed_form.items():
            result[key] = values[0] if values else ""
        return result

    async def handle_register(self, request: Request) -> Response:
        try:
            raw = await request.body()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise OAuthError("invalid_client_metadata", f"invalid JSON: {exc}") from exc
            response = self.register_client(data)
            return JSONResponse(response, status_code=201, headers=NO_STORE_HEADERS)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=NO_STORE_HEADERS)

    async def handle_authorize_get(self, request: Request) -> Response:
        try:
            data = {key: request.query_params.get(key) for key in request.query_params.keys()}
            accept = (request.headers.get("accept") or "").lower()
            if (
                not data
                and "text/html" in accept
                and request.cookies.get("ag_oauth_done") == "1"
            ):
                page = self._render_authorize_success_html(None)
                return HTMLResponse(page, status_code=200, headers=SECURITY_HEADERS)
            validated = self._validate_authorize_data(data)
            page = self._render_authorize_html(validated)
            return HTMLResponse(page, status_code=200, headers=SECURITY_HEADERS)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=NO_STORE_HEADERS)

    async def handle_authorize_post(self, request: Request) -> Response:
        try:
            data = await self._parse_body_data(request)
            validated = self._validate_authorize_data(data)
            pin = data.get("pin")
            if isinstance(pin, list):
                pin = pin[0] if pin else None
            if not self.consume_pin(pin):
                wait = self.pin_lock_remaining()
                if wait > 0:
                    raise OAuthError(
                        "pin_locked",
                        f"too many incorrect PINs; retry in {wait}s or reset the PIN in the local console",
                        status_code=429,
                    )
                raise OAuthError("invalid_pin", "one-time PIN is incorrect", status_code=401)
            code = secrets.token_urlsafe(32)
            now = self._clock()
            record = AuthCodeRecord(
                code=code,
                client_id=validated["client_id"],
                redirect_uri=validated["redirect_uri"],
                code_challenge=validated["code_challenge"],
                scope=validated["scope"],
                expires_at=now + self.code_ttl,
                created_at=now,
            )
            with self._lock:
                self._codes[code] = record
            extra = {"code": code}
            if validated.get("state") is not None:
                extra["state"] = validated["state"]
            location = _append_query_params(validated["redirect_uri"], extra)
            parsed_location = urlsplit(location)
            redirect_host = parsed_location.hostname or ""
            location_query = parse_qs(parsed_location.query, keep_blank_values=True)
            has_code = "code" in location_query
            has_state = "state" in location_query
            _LOGGER.info(
                "oauth authorize redirect host=%s has_code=%s has_state=%s",
                redirect_host,
                has_code,
                has_state,
            )
            print(
                f"[oauth] authorize redirect host={redirect_host} "
                f"has_code={has_code} has_state={has_state}",
                flush=True,
            )
            self._audit(
                "authorization_code_issued",
                {
                    "client_id": validated["client_id"],
                    "scope": validated["scope"],
                    "redirect_host": redirect_host,
                    "has_code": has_code,
                    "has_state": has_state,
                },
            )
            accept = (request.headers.get("accept") or "").lower()
            if "text/html" in accept:
                page = self._render_authorize_success_html(location)
                resp: Response = HTMLResponse(page, status_code=200, headers=SECURITY_HEADERS)
            else:
                resp = RedirectResponse(location, status_code=303, headers=SECURITY_HEADERS)
            resp.set_cookie(
                "ag_oauth_done",
                "1",
                max_age=120,
                path="/oauth/authorize",
                httponly=True,
                samesite="lax",
            )
            return resp
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=NO_STORE_HEADERS)

    async def handle_token(self, request: Request) -> Response:
        data: dict[str, Any] = {}
        try:
            data = await self._parse_body_data(request)
            tokens = self.exchange_token(data)
            return JSONResponse(tokens, status_code=200, headers=NO_STORE_HEADERS)
        except OAuthError as exc:
            detail: dict[str, Any] = {
                "reason": exc.error,
                "description": exc.description,
                "status_code": exc.status_code,
            }
            grant_type = data.get("grant_type")
            client_id = data.get("client_id")
            if isinstance(grant_type, str) and grant_type:
                detail["grant_type"] = grant_type[:100]
            if isinstance(client_id, str) and client_id:
                detail["client_id"] = client_id[:200]
            self._audit("token_failed", detail)
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=NO_STORE_HEADERS)
        except Exception as exc:
            self._audit(
                "token_failed",
                {
                    "reason": "server_error",
                    "description": type(exc).__name__[:100],
                    "status_code": 500,
                },
            )
            return JSONResponse({"error": "server_error"}, status_code=500, headers=NO_STORE_HEADERS)

    async def handle_revoke(self, request: Request) -> Response:
        try:
            data = await self._parse_body_data(request)
            token = data.get("token")
            if isinstance(token, list):
                token = token[0] if token else None
            if not isinstance(token, str) or not token:
                raise OAuthError("invalid_request", "missing token")
            self.revoke_token(token)
            return JSONResponse({}, status_code=200, headers=NO_STORE_HEADERS)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=NO_STORE_HEADERS)

    async def handle_protected_resource_metadata(self, request: Request) -> Response:
        base = self.resolve_base_url(request)
        return JSONResponse(build_protected_resource_metadata(base), headers=NO_STORE_HEADERS)

    async def handle_authorization_server_metadata(self, request: Request) -> Response:
        base = self.resolve_base_url(request)
        return JSONResponse(build_authorization_server_metadata(base), headers=NO_STORE_HEADERS)

    def register_routes(self, server: Any) -> None:
        """Attach OAuth discovery and flow routes to an MCPServer."""

        server.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])(self.handle_protected_resource_metadata)
        server.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])(self.handle_protected_resource_metadata)
        server.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])(self.handle_authorization_server_metadata)
        server.custom_route("/oauth/register", methods=["POST"])(self.handle_register)
        server.custom_route("/oauth/authorize", methods=["GET"])(self.handle_authorize_get)
        server.custom_route("/oauth/authorize", methods=["POST"])(self.handle_authorize_post)
        server.custom_route("/oauth/token", methods=["POST"])(self.handle_token)
        server.custom_route("/oauth/revoke", methods=["POST"])(self.handle_revoke)
