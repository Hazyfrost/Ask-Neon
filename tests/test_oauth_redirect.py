"""Regression tests for OAuth authorize redirect CSP and token auditing.

Covers:
- GET/POST /oauth/authorize never emit CSP ``form-action 'self'`` and the
  PIN form uses a native HTML POST returning a 303 redirect to the external
  Google ``redirect_uri`` with ``code`` and ``state`` query parameters.
- ``/oauth/token`` supports ``client_secret_post`` form credentials + PKCE and
  records ``auth: token_issued`` / ``auth: token_failed`` process logs.
- ``/.well-known/oauth-authorization-server`` advertises the active public
  HTTPS tunnel URL instead of ``127.0.0.1:28800``.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import sys
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.main import AdvisorDaemon, create_remote_app  # noqa: E402
from daemon.remote_auth import compute_pkce_challenge  # noqa: E402
from daemon.tunnel_manager import TunnelManager  # noqa: E402

GOOGLE_REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/test"
PUBLIC_TUNNEL_URL = "https://desktop-test.tail7bba81.ts.net"


class _RunningTunnelStub:
    def __init__(self, public_url: str) -> None:
        self.public_url = public_url

    def status(self) -> dict[str, Any]:
        return {
            "running": True,
            "available": True,
            "provider": "tailscale",
            "public_url": self.public_url,
            "remote_port": 28800,
            "last_error": None,
        }


@contextlib.contextmanager
def make_remote_daemon(
    tmp_path: Path,
    *,
    public_url: str | None = None,
) -> Iterator[AdvisorDaemon]:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    home = (tmp_path / "home").resolve()
    home.mkdir(parents=True, exist_ok=True)
    config = AdvisorConfig.model_validate(
        {
            "allowed_workspaces": [str(workspace)],
            "db_path": str((tmp_path / "advisor.sqlite3").resolve()),
            "local_port": 28791,
            "remote_port": 28801,
            "tunnel_provider": "tailscale",
            "paused_writes": False,
        }
    )
    tunnel_manager: Any = _RunningTunnelStub(public_url) if public_url else TunnelManager(
        local_port=config.local_port,
        remote_port=config.remote_port,
        which=lambda _name: None,
    )
    daemon = AdvisorDaemon(
        config,
        home_dir=str(home),
        tunnel_manager=tunnel_manager,
    )
    try:
        yield daemon
    finally:
        daemon.db.close()


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, compute_pkce_challenge(verifier)


def register_secret_post_client(client: TestClient) -> dict[str, Any]:
    response = client.post(
        "/oauth/register",
        json={
            "client_name": "Google Gemini Custom App",
            "redirect_uris": [GOOGLE_REDIRECT_URI],
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["client_id"]
    assert payload.get("client_secret")
    assert payload["token_endpoint_auth_method"] == "client_secret_post"
    return payload


def authorize_params(client_id: str, challenge: str, state: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp",
        "state": state,
    }


def test_oauth_authorize_post_redirects_to_google_without_form_action_csp(tmp_path: Path) -> None:
    with make_remote_daemon(tmp_path) as daemon:
        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28801") as client:
            registered = register_secret_post_client(client)
            verifier, challenge = pkce_pair()
            params = authorize_params(registered["client_id"], challenge, "state-google-1")

            page = client.get("/oauth/authorize", params=params)
            assert page.status_code == 200, page.text
            get_csp = page.headers.get("content-security-policy", "")
            assert "form-action" not in get_csp.lower()
            assert 'method="post"' in page.text
            assert 'action="/oauth/authorize"' in page.text
            assert "fetch(" not in page.text

            pin = daemon.remote_auth.get_pin()
            response = client.post(
                "/oauth/authorize",
                data={**params, "pin": pin},
                follow_redirects=False,
            )
            assert response.status_code in (302, 303), response.text
            assert response.status_code == 303
            post_csp = response.headers.get("content-security-policy", "")
            assert "form-action 'self'" not in post_csp.lower()
            assert "form-action" not in post_csp.lower()

            location = response.headers["location"]
            parsed = urlsplit(location)
            assert parsed.scheme == "https"
            assert parsed.netloc == "oauth-redirect.googleusercontent.com"
            assert parsed.path == "/r/test"
            query = parse_qs(parsed.query)
            assert query["state"] == ["state-google-1"]
            assert query.get("code") and query["code"][0]
            # The authorization page and redirect never expose raw code/state in audit logs.
            logs = daemon.list_audit_logs(limit=200, log_type="auth_event")["logs"]
            issued = [
                entry for entry in logs if entry["title"] == "auth: authorization_code_issued"
            ]
            assert issued, logs
            detail = issued[-1]["detail"]
            assert detail["redirect_host"] == "oauth-redirect.googleusercontent.com"
            assert detail["has_code"] is True
            assert detail["has_state"] is True
            serialized_logs = json.dumps(logs, ensure_ascii=False)
            assert query["code"][0] not in serialized_logs
            assert "state-google-1" not in serialized_logs


def test_oauth_token_client_secret_post_and_audit_logs(tmp_path: Path) -> None:
    with make_remote_daemon(tmp_path) as daemon:
        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28801") as client:
            registered = register_secret_post_client(client)
            client_id = registered["client_id"]
            client_secret = registered["client_secret"]
            verifier, challenge = pkce_pair()
            params = authorize_params(client_id, challenge, "state-token-1")

            pin = daemon.remote_auth.get_pin()
            auth_response = client.post(
                "/oauth/authorize",
                data={**params, "pin": pin},
                follow_redirects=False,
            )
            assert auth_response.status_code in (302, 303), auth_response.text
            location = auth_response.headers["location"]
            code = parse_qs(urlsplit(location).query)["code"][0]

            token_response = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "code_verifier": verifier,
                },
            )
            assert token_response.status_code == 200, token_response.text
            tokens = token_response.json()
            assert tokens["token_type"].lower() == "bearer"
            assert tokens["access_token"] and tokens["refresh_token"]

            logs = daemon.list_audit_logs(limit=200, log_type="auth_event")["logs"]
            titles = [entry["title"] for entry in logs]
            assert "auth: token_issued" in titles, titles
            issued = [entry for entry in logs if entry["title"] == "auth: token_issued"][-1]
            assert issued["detail"]["client_id"] == client_id
            assert issued["detail"]["grant_type"] == "authorization_code"
            assert issued["detail"]["scope"] == "mcp"

            # A failed client_secret_post attempt must also be audited with its reason.
            failed = client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": "wrong-secret",
                    "code": code,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "code_verifier": verifier,
                },
            )
            assert failed.status_code == 400, failed.text
            assert failed.json()["error"] == "invalid_client"

            logs_after = daemon.list_audit_logs(limit=200, log_type="auth_event")["logs"]
            failed_entries = [
                entry for entry in logs_after if entry["title"] == "auth: token_failed"
            ]
            assert failed_entries, [entry["title"] for entry in logs_after]
            failed_detail = failed_entries[-1]["detail"]
            assert failed_detail["reason"] == "invalid_client"
            assert "client authentication failed" in failed_detail["description"]
            assert "wrong-secret" not in json.dumps(logs_after, ensure_ascii=False)
            assert client_secret not in json.dumps(logs_after, ensure_ascii=False)
            assert code not in json.dumps(logs_after, ensure_ascii=False)


def test_oauth_authorization_server_metadata_prefers_public_https_tunnel(tmp_path: Path) -> None:
    with make_remote_daemon(tmp_path, public_url=PUBLIC_TUNNEL_URL) as daemon:
        app = create_remote_app(daemon)
        with TestClient(app, base_url="http://127.0.0.1:28800") as client:
            local_host_response = client.get("/.well-known/oauth-authorization-server")
            assert local_host_response.status_code == 200, local_host_response.text
            metadata = local_host_response.json()
            assert metadata["issuer"] == PUBLIC_TUNNEL_URL
            assert metadata["authorization_endpoint"] == f"{PUBLIC_TUNNEL_URL}/oauth/authorize"
            assert metadata["token_endpoint"] == f"{PUBLIC_TUNNEL_URL}/oauth/token"
            assert metadata["registration_endpoint"] == f"{PUBLIC_TUNNEL_URL}/oauth/register"
            assert "127.0.0.1" not in metadata["token_endpoint"]
            assert metadata["token_endpoint"].startswith("https://")

            public_response = client.get(
                "/.well-known/oauth-authorization-server",
                headers={
                    "host": "desktop-test.tail7bba81.ts.net",
                    "x-forwarded-proto": "https",
                },
            )
            assert public_response.status_code == 200, public_response.text
            public_metadata = public_response.json()
            assert public_metadata["token_endpoint"] == f"{PUBLIC_TUNNEL_URL}/oauth/token"
