"""Regression tests for persistent remote OAuth state across daemon restarts.

Covers:
- Registered OAuth clients and access/refresh tokens survive a daemon restart
  when persisted to ``remote_oauth_state.json`` (hash-only, never raw secrets).
- ``client_secret_post`` + PKCE refresh rotation and replay rejection still work
  with restored state.
- Explicit revocation / revoke-all / PIN reset with ``revoke_tokens=True`` and
  token expiry are persisted across reloads.
- Corrupt or incompatible state files are ignored without crashing startup.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import sys
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from daemon.config import AdvisorConfig  # noqa: E402
from daemon.main import AdvisorDaemon, create_remote_app  # noqa: E402
from daemon.remote_auth import (  # noqa: E402
    AuthCodeRecord,
    OAuthError,
    RemoteAuthManager,
    compute_pkce_challenge,
)
from daemon.tunnel_manager import TunnelManager  # noqa: E402

GOOGLE_REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/test"
STATE_FILENAME = "remote_oauth_state.json"


@contextlib.contextmanager
def open_daemon(tmp_path: Path) -> Iterator[AdvisorDaemon]:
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
    tunnel_manager: Any = TunnelManager(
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


def client_metadata(*, auth_method: str = "client_secret_post") -> dict[str, Any]:
    return {
        "client_name": "Google Gemini Custom App",
        "redirect_uris": [GOOGLE_REDIRECT_URI],
        "token_endpoint_auth_method": auth_method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def register_secret_post_client(client: TestClient) -> dict[str, Any]:
    response = client.post("/oauth/register", json=client_metadata())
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


def authorize_for_code(
    client: TestClient,
    daemon: AdvisorDaemon,
    client_id: str,
    challenge: str,
    state: str,
) -> str:
    params = authorize_params(client_id, challenge, state)
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    response = client.post(
        "/oauth/authorize",
        data={**params, "pin": daemon.remote_auth.get_pin()},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)["code"][0]


def issue_tokens_via_code(mgr: RemoteAuthManager, registered: dict[str, Any]) -> dict[str, Any]:
    verifier, challenge = pkce_pair()
    code = "test-code-" + secrets.token_hex(8)
    now = mgr._clock()
    mgr._codes[code] = AuthCodeRecord(
        code=code,
        client_id=registered["client_id"],
        redirect_uri=GOOGLE_REDIRECT_URI,
        code_challenge=challenge,
        scope="mcp",
        expires_at=now + mgr.code_ttl,
        created_at=now,
    )
    data: dict[str, Any] = {
        "grant_type": "authorization_code",
        "client_id": registered["client_id"],
        "code": code,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "code_verifier": verifier,
    }
    if registered.get("client_secret"):
        data["client_secret"] = registered["client_secret"]
    return mgr.exchange_token(data)


def refresh_payload(registered: dict[str, Any], refresh_token: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "grant_type": "refresh_token",
        "client_id": registered["client_id"],
        "refresh_token": refresh_token,
    }
    if registered.get("client_secret"):
        data["client_secret"] = registered["client_secret"]
    return data


def test_oauth_clients_and_tokens_survive_daemon_restart(tmp_path: Path) -> None:
    state_file = (tmp_path / "home" / STATE_FILENAME).resolve()

    with open_daemon(tmp_path) as daemon1:
        assert daemon1.remote_auth.state_path == state_file
        app1 = create_remote_app(daemon1)
        with TestClient(app1, base_url="http://127.0.0.1:28801") as client1:
            registered = register_secret_post_client(client1)
            client_id = registered["client_id"]
            client_secret = registered["client_secret"]
            assert state_file.exists()

            verifier1, challenge1 = pkce_pair()
            code1 = authorize_for_code(
                client1, daemon1, client_id, challenge1, "state-persist-1"
            )
            token_resp = client1.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code1,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "code_verifier": verifier1,
                },
            )
            assert token_resp.status_code == 200, token_resp.text
            tokens1 = token_resp.json()
            access1 = tokens1["access_token"]
            refresh1 = tokens1["refresh_token"]
            assert access1 and refresh1
            assert daemon1.remote_auth.verify_access_token(access1) is not None

    # On disk: only hashes and non-secret metadata are stored.
    state_text = state_file.read_text(encoding="utf-8")
    state_data = json.loads(state_text)
    assert set(state_data.keys()) == {
        "version",
        "clients",
        "access_tokens",
        "refresh_tokens",
    }
    assert state_data["version"] == RemoteAuthManager.STATE_FILE_VERSION
    assert client_id in state_data["clients"]
    assert state_data["clients"][client_id]["token_endpoint_auth_method"] == "client_secret_post"
    for raw_secret in (client_secret, access1, refresh1):
        assert raw_secret not in state_text
        digest = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
        assert digest in state_text
    assert state_data["clients"][client_id]["client_secret_sha256"] == hashlib.sha256(
        client_secret.encode("utf-8")
    ).hexdigest()
    assert list(state_data["access_tokens"]) == [
        hashlib.sha256(access1.encode("utf-8")).hexdigest()
    ]
    assert list(state_data["refresh_tokens"]) == [
        hashlib.sha256(refresh1.encode("utf-8")).hexdigest()
    ]

    # Restart daemon with the same home directory: client + tokens are restored.
    with open_daemon(tmp_path) as daemon2:
        assert daemon2.remote_auth.registered_client_count() == 1
        assert daemon2.remote_auth.active_token_count() == 1
        verified = daemon2.remote_auth.verify_access_token(access1)
        assert verified is not None
        assert verified["client_id"] == client_id

        app2 = create_remote_app(daemon2)
        with TestClient(app2, base_url="http://127.0.0.1:28801") as client2:
            # Persisted access token passes the remote /mcp auth gate.
            unauth = client2.get("/mcp")
            assert unauth.status_code == 401
            authed = client2.get("/mcp", headers={"Authorization": f"Bearer {access1}"})
            assert authed.status_code != 401, authed.text

            # Persisted client registration still passes authorize validation.
            verifier2, challenge2 = pkce_pair()
            page2 = client2.get(
                "/oauth/authorize",
                params=authorize_params(client_id, challenge2, "state-persist-2"),
            )
            assert page2.status_code == 200, page2.text

            # Refresh token issued before restart rotates with persisted client_secret_post.
            refresh_resp = client2.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh1,
                },
            )
            assert refresh_resp.status_code == 200, refresh_resp.text
            tokens2 = refresh_resp.json()
            access2 = tokens2["access_token"]
            refresh2 = tokens2["refresh_token"]
            assert access2 != access1
            assert refresh2 != refresh1

            # Replaying the rotated refresh token fails.
            replay = client2.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh1,
                },
            )
            assert replay.status_code == 400
            assert replay.json()["error"] == "invalid_grant"

            # Wrong client secret is rejected and must not consume the valid refresh token.
            wrong_secret = client2.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": "wrong-secret",
                    "refresh_token": refresh2,
                },
            )
            assert wrong_secret.status_code == 400
            assert wrong_secret.json()["error"] == "invalid_client"

    rotated_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert hashlib.sha256(refresh1.encode("utf-8")).hexdigest() not in rotated_state["refresh_tokens"]
    assert hashlib.sha256(refresh2.encode("utf-8")).hexdigest() in rotated_state["refresh_tokens"]

    # A further restart still has access2 and refresh2 and can rotate again.
    with open_daemon(tmp_path) as daemon3:
        assert daemon3.remote_auth.verify_access_token(access2) is not None
        tokens3 = daemon3.remote_auth.exchange_token(
            refresh_payload(registered, refresh2)
        )
        assert tokens3["access_token"] not in (access1, access2)
        assert tokens3["refresh_token"] != refresh2
        assert daemon3.remote_auth.verify_access_token(tokens3["access_token"]) is not None

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert hashlib.sha256(refresh2.encode("utf-8")).hexdigest() not in final_state["refresh_tokens"]
    assert hashlib.sha256(tokens3["refresh_token"].encode("utf-8")).hexdigest() in final_state["refresh_tokens"]


def test_oauth_revocation_reset_and_expiry_persist(tmp_path: Path) -> None:
    state_file = (tmp_path / "revocation_state.json").resolve()
    now = [1_700_000_000.0]

    def clock() -> float:
        return now[0]

    mgr = RemoteAuthManager(clock=clock, state_path=state_file)
    registered = mgr.register_client(client_metadata())
    tokens1 = issue_tokens_via_code(mgr, registered)
    tokens2 = issue_tokens_via_code(mgr, registered)
    access1, refresh1 = tokens1["access_token"], tokens1["refresh_token"]
    access2, refresh2 = tokens2["access_token"], tokens2["refresh_token"]

    # Single-token revocation persists.
    assert mgr.revoke_token(access1) is True
    reloaded = RemoteAuthManager(clock=clock, state_path=state_file)
    assert reloaded.verify_access_token(access1) is None
    assert reloaded.verify_access_token(access2) is not None
    assert reloaded.verify_access_token(refresh1) is None

    # revoke_all_tokens persists empty token sets while retaining clients.
    result = reloaded.revoke_all_tokens(rotate_pin=True)
    assert result["revoked_access_tokens"] == 1
    assert result["revoked_refresh_tokens"] == 2
    reloaded2 = RemoteAuthManager(clock=clock, state_path=state_file)
    assert reloaded2.registered_client_count() == 1
    assert reloaded2.active_token_count() == 0
    with pytest.raises(OAuthError) as revoked_exc:
        reloaded2.exchange_token(refresh_payload(registered, refresh2))
    assert revoked_exc.value.error == "invalid_grant"

    # reset_pin(revoke_tokens=True) persists token revocation; PIN stays in memory.
    tokens3 = issue_tokens_via_code(reloaded2, registered)
    old_pin = reloaded2.get_pin()
    pin_result = reloaded2.reset_pin(revoke_tokens=True)
    assert pin_result["pin"] != old_pin
    reloaded3 = RemoteAuthManager(clock=clock, state_path=state_file)
    assert reloaded3.verify_access_token(tokens3["access_token"]) is None
    with pytest.raises(OAuthError):
        reloaded3.exchange_token(refresh_payload(registered, tokens3["refresh_token"]))
    assert reloaded3.get_pin() != old_pin
    assert "pin" not in json.loads(state_file.read_text(encoding="utf-8"))

    # Expired access tokens are dropped on reload while valid refresh tokens survive.
    tokens4 = issue_tokens_via_code(reloaded3, registered)
    now[0] += reloaded3.access_token_ttl + 1
    reloaded4 = RemoteAuthManager(clock=clock, state_path=state_file)
    assert reloaded4.verify_access_token(tokens4["access_token"]) is None
    refreshed = reloaded4.exchange_token(refresh_payload(registered, tokens4["refresh_token"]))
    assert reloaded4.verify_access_token(refreshed["access_token"]) is not None

    # Advancing beyond refresh TTL drops token on next reload and rejects refresh.
    now[0] += reloaded4.refresh_token_ttl + 1
    reloaded5 = RemoteAuthManager(clock=clock, state_path=state_file)
    assert reloaded5.active_token_count() == 0
    with pytest.raises(OAuthError) as expired_exc:
        reloaded5.exchange_token(refresh_payload(registered, refreshed["refresh_token"]))
    assert expired_exc.value.error == "invalid_grant"

    # Expiry detected while a manager is live is rejected and persisted.
    live_file = (tmp_path / "live_expiry_state.json").resolve()
    now[0] = 1_700_000_000.0
    live_mgr = RemoteAuthManager(clock=clock, state_path=live_file)
    live_reg = live_mgr.register_client(client_metadata())
    live_tokens = issue_tokens_via_code(live_mgr, live_reg)
    now[0] += live_mgr.refresh_token_ttl + 1
    with pytest.raises(OAuthError) as live_expired:
        live_mgr.exchange_token(refresh_payload(live_reg, live_tokens["refresh_token"]))
    assert "expired" in live_expired.value.description
    live_state = json.loads(live_file.read_text(encoding="utf-8"))
    assert hashlib.sha256(live_tokens["refresh_token"].encode("utf-8")).hexdigest() not in live_state["refresh_tokens"]

    # Public PKCE client (no secret) also persists across reloads.
    public_file = (tmp_path / "public_client_state.json").resolve()
    public_mgr = RemoteAuthManager(clock=clock, state_path=public_file)
    public_reg = public_mgr.register_client(client_metadata(auth_method="none"))
    assert "client_secret" not in public_reg
    assert "client_secret_sha256" not in public_reg
    public_mgr2 = RemoteAuthManager(clock=clock, state_path=public_file)
    assert public_mgr2.registered_client_count() == 1
    public_tokens = issue_tokens_via_code(public_mgr2, public_reg)
    assert public_mgr2.verify_access_token(public_tokens["access_token"]) is not None


def test_corrupt_or_incompatible_oauth_state_is_ignored(tmp_path: Path) -> None:
    state_file = (tmp_path / STATE_FILENAME).resolve()
    state_file.write_text("{not valid json", encoding="utf-8")
    events: list[tuple[str, dict[str, Any]]] = []

    mgr = RemoteAuthManager(
        state_path=state_file,
        audit_callback=lambda event, detail: events.append((event, dict(detail))),
    )
    assert mgr.registered_client_count() == 0
    assert mgr.active_token_count() == 0
    assert events and events[0][0] == "state_load_failed"
    assert events[0][1]["reason"] == "JSONDecodeError"

    # Registering a new client repairs the file with valid hashed state.
    registered = mgr.register_client(client_metadata())
    repaired = json.loads(state_file.read_text(encoding="utf-8"))
    assert registered["client_id"] in repaired["clients"]
    assert repaired["clients"][registered["client_id"]]["client_secret_sha256"] == hashlib.sha256(
        registered["client_secret"].encode("utf-8")
    ).hexdigest()

    # A state file with an unknown schema version is silently ignored.
    state_file.write_text(json.dumps({"version": 999, "clients": {"bogus": {}}}), encoding="utf-8")
    incompatible = RemoteAuthManager(state_path=state_file)
    assert incompatible.registered_client_count() == 0
    assert incompatible.active_token_count() == 0
