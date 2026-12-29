"""Tests for native Bluesky AT Protocol OAuth 2.1 (PKCE + PAR + DPoP)."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient

import app as app_module
import bluesky
import database
import oauth
import scheduler
import security
import settings


def _make_response(
    status_code: int = 200,
    json_data: dict | list | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req = httpx.Request("POST", "https://bsky.social/test")
    return httpx.Response(
        status_code=status_code,
        json=json_data if json_data is not None else {},
        headers=headers or {},
        request=req,
    )


def _decode_jwt_parts(jwt_str: str) -> tuple[dict, dict, bytes]:
    header_b64, payload_b64, sig_b64 = jwt_str.split(".")

    def _dec(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    return json.loads(_dec(header_b64)), json.loads(_dec(payload_b64)), _dec(sig_b64)


class TestBlueskyOAuthConfigAndMetadata:
    def test_bluesky_oauth_configured_requires_public_https(self, monkeypatch):
        monkeypatch.setattr(settings, "BASE_URL", "")
        assert settings.bluesky_oauth_configured() is False

        monkeypatch.setattr(settings, "BASE_URL", "http://feedecho.example")
        assert settings.bluesky_oauth_configured() is False

        monkeypatch.setattr(settings, "BASE_URL", "https://localhost:8453")
        assert settings.bluesky_oauth_configured() is False

        monkeypatch.setattr(settings, "BASE_URL", "https://127.0.0.1:8453")
        assert settings.bluesky_oauth_configured() is False

        monkeypatch.setattr(settings, "BASE_URL", "https://feedecho.example")
        assert settings.bluesky_oauth_configured() is True
        assert (
            settings.bluesky_client_metadata_url()
            == "https://feedecho.example/oauth/bluesky/client-metadata.json"
        )
        assert (
            settings.bluesky_callback_url()
            == "https://feedecho.example/oauth/bluesky/callback"
        )

    def test_client_metadata_endpoint_served_when_https_configured(self, monkeypatch):
        monkeypatch.setattr(settings, "BASE_URL", "https://feedecho.example/")
        monkeypatch.setattr(settings, "AUTH_TOKEN", "secret-token")
        client = TestClient(app_module.app)
        # Must be auth-exempt so PDS/AS can fetch client metadata without cookies
        resp = client.get("/oauth/bluesky/client-metadata.json")
        assert resp.status_code == 200
        doc = resp.json()
        assert doc["client_id"] == "https://feedecho.example/oauth/bluesky/client-metadata.json"
        assert doc["redirect_uris"] == ["https://feedecho.example/oauth/bluesky/callback"]
        assert doc["dpop_bound_access_tokens"] is True
        assert doc["token_endpoint_auth_method"] == "none"
        assert "authorization_code" in doc["grant_types"]
        assert "refresh_token" in doc["grant_types"]

    def test_client_metadata_endpoint_404_when_unconfigured(self, monkeypatch):
        monkeypatch.setattr(settings, "BASE_URL", "http://localhost:8453")
        client = TestClient(app_module.app)
        resp = client.get("/oauth/bluesky/client-metadata.json")
        assert resp.status_code == 404


class TestBlueskyPKCEAndDPoP:
    def test_pkce_s256_matches_rfc7636(self):
        verifier, challenge = bluesky.generate_pkce()
        assert len(verifier) >= 43
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        assert challenge == expected

    def test_dpop_proof_structure_and_es256_signature(self):
        pem = bluesky.generate_dpop_key()
        token = "bsky-oauth-access-token-123"
        proof = bluesky.build_dpop_proof(
            pem,
            "POST",
            "https://pds.example/xrpc/com.atproto.repo.createRecord?foo=bar#frag",
            nonce="nonce-abc",
            access_token=token,
        )
        header, payload, raw_sig = _decode_jwt_parts(proof)
        assert header["typ"] == "dpop+jwt"
        assert header["alg"] == "ES256"
        assert header["jwk"]["kty"] == "EC"
        assert header["jwk"]["crv"] == "P-256"
        assert payload["htm"] == "POST"
        assert payload["htu"] == "https://pds.example/xrpc/com.atproto.repo.createRecord"
        assert payload["nonce"] == "nonce-abc"
        expected_ath = (
            base64.urlsafe_b64encode(hashlib.sha256(token.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        assert payload["ath"] == expected_ath
        assert len(raw_sig) == 64

        # Verify cryptographic ES256 signature with the public key
        priv = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
        r = int.from_bytes(raw_sig[:32], "big")
        s = int.from_bytes(raw_sig[32:], "big")
        signing_input = ".".join(proof.split(".")[:2]).encode("ascii")
        priv.public_key().verify(
            encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256())
        )

    def test_dpop_request_retries_once_on_use_dpop_nonce(self, monkeypatch):
        pem = bluesky.generate_dpop_key()
        seen_nonces = []

        def fake_pinned(method, url, **kwargs):
            _, payload, _ = _decode_jwt_parts(kwargs["headers"]["DPoP"])
            seen_nonces.append(payload.get("nonce", ""))
            if len(seen_nonces) == 1:
                return _make_response(
                    400,
                    {"error": "use_dpop_nonce"},
                    headers={"DPoP-Nonce": "server-nonce-1"},
                )
            return _make_response(
                200,
                {"ok": True},
                headers={"DPoP-Nonce": "server-nonce-2"},
            )

        monkeypatch.setattr(bluesky, "validate_outbound_url", lambda u: u)
        monkeypatch.setattr(bluesky, "pinned_request", fake_pinned)

        resp, latest_nonce = bluesky._dpop_request(
            "POST", "https://bsky.social/oauth/token", dpop_key=pem
        )
        assert resp.status_code == 200
        assert seen_nonces == ["", "server-nonce-1"]
        assert latest_nonce == "server-nonce-2"


class TestBlueskyOAuthRoutesAndDelivery:
    def test_full_bluesky_oauth_connect_callback_test_and_post_without_create_session(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "BASE_URL", "https://feedecho.example")
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        monkeypatch.setattr(bluesky, "validate_outbound_url", lambda u: u)

        # Ensure createSession is NEVER called during OAuth connect, test, or posting
        def forbid_create_session(*args, **kwargs):
            raise AssertionError("createSession must never be called for OAuth accounts")

        monkeypatch.setattr(bluesky, "create_session", forbid_create_session)
        monkeypatch.setattr(scheduler, "create_session", forbid_create_session)

        monkeypatch.setattr(
            bluesky,
            "resolve_pds",
            lambda handle: ("did:plc:alice1234567890", "https://pds.example"),
        )

        captured_par = {}
        captured_post_headers = {}

        def fake_pinned(method, url, **kwargs):
            if url.endswith("/.well-known/oauth-protected-resource"):
                return _make_response(200, {"authorization_servers": ["https://auth.example"]})
            if url.endswith("/.well-known/oauth-authorization-server"):
                return _make_response(
                    200,
                    {
                        "issuer": "https://auth.example",
                        "authorization_endpoint": "https://auth.example/oauth/authorize",
                        "token_endpoint": "https://auth.example/oauth/token",
                        "pushed_authorization_request_endpoint": "https://auth.example/oauth/par",
                    },
                )
            if url == "https://auth.example/oauth/par":
                captured_par["data"] = kwargs.get("data")
                captured_par["dpop"] = kwargs["headers"]["DPoP"]
                return _make_response(
                    201,
                    {"request_uri": "urn:ietf:params:oauth:request_uri:req-123"},
                    headers={"DPoP-Nonce": "par-nonce-1"},
                )
            if url == "https://auth.example/oauth/token":
                data = kwargs.get("data") or {}
                if data.get("grant_type") == "authorization_code":
                    return _make_response(
                        200,
                        {
                            "access_token": "oauth-access-1",
                            "refresh_token": "oauth-refresh-1",
                            "expires_in": 3600,
                            "sub": "did:plc:alice1234567890",
                        },
                        headers={"DPoP-Nonce": "tok-nonce-1"},
                    )
                if data.get("grant_type") == "refresh_token":
                    return _make_response(
                        200,
                        {
                            "access_token": "oauth-access-2",
                            "refresh_token": "oauth-refresh-2",
                            "expires_in": 3600,
                            "sub": "did:plc:alice1234567890",
                        },
                        headers={"DPoP-Nonce": "tok-nonce-2"},
                    )
            if url == "https://pds.example/xrpc/com.atproto.repo.describeRepo":
                assert kwargs["headers"]["Authorization"] == "DPoP oauth-access-1"
                assert "DPoP" in kwargs["headers"]
                return _make_response(200, {"handle": "alice.bsky.social"})
            if url == "https://pds.example/xrpc/com.atproto.repo.createRecord":
                captured_post_headers.update(kwargs["headers"])
                return _make_response(
                    200,
                    {
                        "uri": "at://did:plc:alice1234567890/app.bsky.feed.post/abc123",
                        "cid": "bafy123",
                    },
                )
            raise AssertionError(f"Unexpected outbound URL: {method} {url}")

        monkeypatch.setattr(bluesky, "pinned_request", fake_pinned)

        client = TestClient(app_module.app)
        connect_resp = client.get(
            "/oauth/bluesky/connect?handle=alice.bsky.social",
            follow_redirects=False,
        )
        assert connect_resp.status_code == 302
        loc = connect_resp.headers["location"]
        assert loc.startswith("https://auth.example/oauth/authorize?")
        qs = parse_qs(urlparse(loc).query)
        assert qs["request_uri"] == ["urn:ietf:params:oauth:request_uri:req-123"]
        assert captured_par["data"]["code_challenge_method"] == "S256"
        state_token = captured_par["data"]["state"]
        assert app_module.OAUTH_SESSION_COOKIE in connect_resp.cookies

        cb_resp = client.get(
            f"/oauth/bluesky/callback?code=code-1&state={state_token}&iss=https://auth.example",
            follow_redirects=False,
        )
        assert cb_resp.status_code == 303
        assert cb_resp.headers["location"] == "/accounts?status=bluesky_connected"

        with database.get_db() as db:
            row = db.execute(
                "SELECT * FROM bluesky_accounts WHERE handle = ?", ("alice.bsky.social",)
            ).fetchone()
        assert row is not None
        assert row["auth_type"] == "oauth"
        assert row["app_password"] == ""
        assert security.decrypt_secret(row["access_jwt"]) == "oauth-access-1"
        assert security.decrypt_secret(row["refresh_jwt"]) == "oauth-refresh-1"
        assert "BEGIN PRIVATE KEY" in security.decrypt_secret(row["dpop_private_key"])

        # Secrets must never appear in /accounts HTML
        accounts_html = client.get("/accounts").text
        assert "oauth-access-1" not in accounts_html
        assert "oauth-refresh-1" not in accounts_html
        assert "BEGIN PRIVATE KEY" not in accounts_html
        assert "@alice.bsky.social" in accounts_html

        # Test connection uses DPoP describeRepo, never createSession
        test_resp = client.post(f"/api/bluesky-accounts/{row['id']}/test")
        assert test_resp.status_code == 200
        assert test_resp.json()["success"] is True

        # Force access token expiry and verify scheduler refreshes via OAuth and posts with DPoP
        with database.get_db() as db:
            db.execute(
                "UPDATE bluesky_accounts SET session_expires_at = '2000-01-01 00:00:00' WHERE id = ?",
                (row["id"],),
            )
            fresh_acct = db.execute(
                "SELECT * FROM bluesky_accounts WHERE id = ?", (row["id"],)
            ).fetchone()

        session = scheduler._bsky_session(fresh_acct)
        assert session["auth_type"] == "oauth"
        assert session["access_jwt"] == "oauth-access-2"
        assert session["dpop_key"]

        result = bluesky.create_post(
            pds=session["pds"],
            access_jwt=session["access_jwt"],
            repo=session["did"],
            text="Hello from AT Protocol OAuth!",
            dpop_key=session["dpop_key"],
            dpop_nonce=session["dpop_nonce"],
        )
        assert result["cid"] == "bafy123"
        assert captured_post_headers["Authorization"] == "DPoP oauth-access-2"
        assert "DPoP" in captured_post_headers

    def test_bluesky_callback_denial_and_invalid_state_render_error_and_clear_cookie(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "BASE_URL", "https://feedecho.example")
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_module.app)
        client.cookies.set(app_module.OAUTH_SESSION_COOKIE, "session-val")

        denied = client.get("/oauth/bluesky/callback?error=access_denied")
        assert denied.status_code == 400
        assert "Authorization was denied by Bluesky" in denied.text
        assert "alert-error" in denied.text
        assert 'Max-Age=0' in denied.headers.get("set-cookie", "") or 'expires=' in denied.headers.get("set-cookie", "").lower()

        client.cookies.set(app_module.OAUTH_SESSION_COOKIE, "session-val")
        bad_state = client.get("/oauth/bluesky/callback?code=abc&state=bad|bluesky|sig")
        assert bad_state.status_code == 400
        assert "Invalid, expired, already-used, or session-mismatched OAuth state." in bad_state.text
        assert "alert-error" in bad_state.text
        assert app_module.OAUTH_SESSION_COOKIE in bad_state.headers.get("set-cookie", "")

    def test_bluesky_ui_hides_oauth_and_opens_manual_when_base_url_not_https(self, monkeypatch):
        monkeypatch.setattr(settings, "BASE_URL", "http://localhost:8453")
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_module.app)
        html = client.get("/accounts").text
        assert "FEEDECHO_BASE_URL" in html
        assert 'action="/oauth/bluesky/connect"' not in html
        assert "Or connect Bluesky manually with an App Password" in html

    def test_bluesky_sqlite_migration_preserves_legacy_app_password_rows(self, tmp_path):
        db_file = tmp_path / "legacy_bsky.db"
        conn = sqlite3.connect(db_file)
        conn.execute(
            """
            CREATE TABLE bluesky_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                handle TEXT NOT NULL,
                app_password TEXT NOT NULL,
                did TEXT DEFAULT '',
                pds TEXT DEFAULT '',
                access_jwt TEXT DEFAULT '',
                refresh_jwt TEXT DEFAULT '',
                session_expires_at TIMESTAMP,
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, handle)
            )
            """
        )
        conn.execute(
            "INSERT INTO bluesky_accounts (name, handle, app_password, did, pds) VALUES (?, ?, ?, ?, ?)",
            ("Legacy", "legacy.bsky.social", "app-pass-123", "did:plc:legacy", "https://bsky.social"),
        )
        conn.commit()
        conn.close()

        old_path = settings.DB_PATH
        try:
            settings.DB_PATH = db_file
            database.DB_PATH = db_file
            database.init_db()
            with database.get_db() as db:
                row = db.execute(
                    "SELECT handle, app_password, auth_type, dpop_private_key FROM bluesky_accounts WHERE handle = ?",
                    ("legacy.bsky.social",),
                ).fetchone()
            assert row is not None
            assert row["app_password"] == "app-pass-123"
            assert row["auth_type"] == "app_password"
            assert row["dpop_private_key"] == ""
        finally:
            settings.DB_PATH = old_path
            database.DB_PATH = old_path


@pytest.mark.multi
class TestBlueskyOAuthMultiModeCap:
    def test_bluesky_oauth_enforces_destination_cap_on_new_but_allows_reconnect(
        self, db_tmp, monkeypatch
    ):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "t" * 40)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "BASE_URL", "https://feedecho.example")
        monkeypatch.setattr(
            settings,
            "PLAN_LIMITS",
            {
                **settings.PLAN_LIMITS,
                "trial": {**settings.PLAN_LIMITS["trial"], "max_destinations": 1},
            },
        )
        monkeypatch.setattr(bluesky, "validate_outbound_url", lambda u: u)

        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan) VALUES (2, 'u2@example.com', '', 'trial')"
            )
            db.execute(
                """
                INSERT INTO bluesky_accounts (name, handle, app_password, did, pds, user_id)
                VALUES ('Existing', 'existing.bsky.social', 'pw', 'did:plc:existing', 'https://pds.example', 2)
                """
            )
        multi_user = {"id": 2, "email": "u2@example.com"}
        multi_client = TestClient(app_module.app)
        multi_client.cookies.set(
            "feedecho_session", security.sign_session(multi_user["id"], multi_user["email"])
        )

        def _fake_exchange(*args, **kwargs):
            return {
                "did": kwargs.get("expected_issuer") and "did:plc:existing",
                "access_token": "tok-new",
                "refresh_token": "ref-new",
                "expires_at": "2099-01-01 00:00:00",
                "dpop_nonce": "",
            }

        monkeypatch.setattr(bluesky, "exchange_oauth_code", _fake_exchange)
        monkeypatch.setattr(
            bluesky,
            "resolve_did_identity",
            lambda did: ("newuser.bsky.social", "https://pds.example"),
        )
        monkeypatch.setattr(
            bluesky,
            "resolve_pds",
            lambda handle: ("did:plc:existing", "https://pds.example"),
        )

        # 1) New handle at cap -> blocked
        oauth_session = "multi-bsky-session-1"
        state_new = oauth._sign_state(
            bluesky.OAUTH_STATE_PROVIDER,
            oauth_session,
            user_id=multi_user["id"],
            extra={
                "handle": "newuser.bsky.social",
                "did": "did:plc:newuser",
                "pds": "https://pds.example",
                "issuer": "https://auth.example",
                "token_endpoint": "https://auth.example/oauth/token",
                "code_verifier": "verifier-1",
                "dpop_key_pem": bluesky.generate_dpop_key(),
            },
        )
        multi_client.cookies.set(app_module.OAUTH_SESSION_COOKIE, oauth_session)
        resp_new = multi_client.get(
            f"/oauth/bluesky/callback?code=c1&state={state_new}",
            follow_redirects=False,
        )
        assert resp_new.status_code == 400
        assert "1" in resp_new.text

        # 2) Existing handle reconnect at cap -> allowed in-place
        state_existing = oauth._sign_state(
            bluesky.OAUTH_STATE_PROVIDER,
            oauth_session,
            user_id=multi_user["id"],
            extra={
                "handle": "existing.bsky.social",
                "did": "did:plc:existing",
                "pds": "https://pds.example",
                "issuer": "https://auth.example",
                "token_endpoint": "https://auth.example/oauth/token",
                "code_verifier": "verifier-2",
                "dpop_key_pem": bluesky.generate_dpop_key(),
            },
        )
        multi_client.cookies.set(app_module.OAUTH_SESSION_COOKIE, oauth_session)
        resp_reconnect = multi_client.get(
            f"/oauth/bluesky/callback?code=c2&state={state_existing}",
            follow_redirects=False,
        )
        assert resp_reconnect.status_code == 303
        assert resp_reconnect.headers["location"] == "/accounts?status=bluesky_connected"
