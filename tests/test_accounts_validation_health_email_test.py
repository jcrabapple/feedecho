"""Tests for /accounts inline validation, Mastodon URL handling, row health badges, and Email testing."""

import re

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import auth
import database
import security
import settings


def _single_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
    return TestClient(app_mod.app)


def _multi_client(monkeypatch, *, user_id: int, email: str, is_admin: bool = False) -> TestClient:
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    auth._login_attempts.clear()
    auth._register_attempts.clear()
    app_mod._smtp_test_attempts.clear()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, is_admin, email_verified)"
            " VALUES (?, ?, '', ?, 1)",
            (user_id, email, 1 if is_admin else 0),
        )
    client = TestClient(app_mod.app)
    client.cookies.set("feedecho_session", security.sign_session(user_id, email))
    return client


class TestMastodonManualUrlValidation:
    def test_invalid_mastodon_url_returns_in_page_html_error_not_raw_json(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        resp = client.post(
            "/api/accounts",
            data={
                "name": "Bad Masto",
                "username": "alex",
                "instance": "http://127.0.0.1:8080",
                "access_token": "tok-123",
            },
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "text/html" in resp.headers.get("content-type", "")
        assert "isn&#39;t a usable Mastodon instance" in resp.text or "isn't a usable Mastodon instance" in resp.text
        assert "tok-123" not in resp.text

    def test_invalid_mastodon_url_returns_structured_json_when_requested(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        resp = client.post(
            "/api/accounts",
            data={
                "name": "Bad Masto",
                "username": "alex",
                "instance": "http://127.0.0.1:8080",
                "access_token": "tok-123",
            },
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert "usable Mastodon instance" in body["detail"]
        assert body["show_upgrade"] is False
        assert "tok-123" not in resp.text


class TestAccountsJsonValidationAndFallback:
    def test_email_add_json_error_and_success_and_html_fallback(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)

        # JSON validation error
        err_resp = client.post(
            "/api/email-accounts",
            data={"name": "Digest", "email": "not-an-email"},
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert err_resp.status_code == 400
        assert err_resp.json() == {"detail": "Enter a valid email address", "show_upgrade": False}

        # HTML fallback validation error
        html_err = client.post(
            "/api/email-accounts",
            data={"name": "Digest", "email": "not-an-email"},
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert "text/html" in html_err.headers.get("content-type", "")
        assert "Enter a valid email address" in html_err.text

        # JSON success
        ok_resp = client.post(
            "/api/email-accounts",
            data={"name": "Digest", "email": "digest@example.com"},
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"ok": True, "redirect": "/accounts?status=email_added"}

        # HTML fallback success
        html_ok = client.post(
            "/api/email-accounts",
            data={"name": "Digest 2", "email": "digest2@example.com"},
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert html_ok.status_code == 303
        assert html_ok.headers["location"] == "/accounts?status=email_added"

    def test_webhook_add_json_error_preserves_contract(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        resp = client.post(
            "/api/webhook-accounts",
            data={
                "url": "https://example.com/hook",
                "name": "n8n",
                "headers_text": "MalformedHeaderWithoutColon",
                "body_template": "",
            },
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["show_upgrade"] is False
        assert data["detail"]

    def test_credential_rotation_json_error_and_success(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        with database.get_db() as db:
            cur = db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Main Mastodon', 'editor', 'https://mastodon.social', ?, 1)",
                (security.encrypt_secret("old-secret"),),
            )
            acc_id = cur.lastrowid

        # Empty token -> 400 JSON
        bad = client.post(
            f"/api/accounts/mastodon/{acc_id}/credentials",
            data={"access_token": "   "},
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert bad.status_code == 400
        assert bad.json() == {
            "detail": "Enter a new Mastodon access token.",
            "show_upgrade": False,
        }

        # Valid token -> 200 JSON redirect
        good = client.post(
            f"/api/accounts/mastodon/{acc_id}/credentials",
            data={"access_token": "new-secret-token"},
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert good.status_code == 200
        assert good.json() == {"ok": True, "redirect": "/accounts?status=updated"}

        with database.get_db() as db:
            row = db.execute("SELECT access_token FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        assert security.decrypt_secret(row["access_token"]) == "new-secret-token"

    def test_all_manual_and_rotate_forms_wired_to_submitAccountForm(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Masto', 'u', 'https://mastodon.social', ?, 1)",
                (security.encrypt_secret("tok"),),
            )
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id) VALUES ('Mail', 'a@example.com', 1)"
            )
            db.execute(
                "INSERT INTO bluesky_accounts (name, handle, app_password, did, pds, auth_type, user_id)"
                " VALUES ('Bsky', 'a.bsky.social', ?, 'did:plc:1', 'https://bsky.social', 'app_password', 1)",
                (security.encrypt_secret("pw"),),
            )
            db.execute(
                "INSERT INTO microblog_accounts (name, uid, token, user_id)"
                " VALUES ('MB', 'https://mb.example', ?, 1)",
                (security.encrypt_secret("tok"),),
            )
            db.execute(
                "INSERT INTO matrix_accounts (name, homeserver, base_url, access_token, room_id, user_id)"
                " VALUES ('MX', 'https://matrix.org', 'https://matrix.org', ?, '!r:matrix.org', 1)",
                (security.encrypt_secret("tok"),),
            )
            db.execute(
                "INSERT INTO discord_accounts (name, webhook_url, webhook_url_hash, channel_id, user_id)"
                " VALUES ('DC', ?, 'h1', '123', 1)",
                (security.encrypt_secret("https://discord.com/api/webhooks/1/2"),),
            )
            db.execute(
                "INSERT INTO webhook_accounts (name, url, headers, body_template, user_id)"
                " VALUES ('WH', 'https://hooks.example.com/1', '{}', '', 1)"
            )
            db.execute(
                "INSERT INTO github_accounts (name, repo, branch, token, auth_type, user_id)"
                " VALUES ('GH', 'acme/repo', 'main', ?, 'pat', 1)",
                (security.encrypt_secret("ghp_123"),),
            )
            db.execute(
                "INSERT INTO telegram_accounts (name, bot_token, chat_id, user_id)"
                " VALUES ('TG', ?, '@chan', 1)",
                (security.encrypt_secret("123:ABC"),),
            )

        html = client.get("/accounts").text
        # 9 manual setup forms + 8 rotate forms = 17 forms using submitAccountForm
        assert html.count('onsubmit="return submitAccountForm(this, event)"') == 17
        assert html.count('class="alert alert-error account-inline-error" role="alert" hidden') == 17


class TestDestinationHealthAndDashboardLink:
    def test_health_banner_badges_filter_and_dashboard_link(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        with database.get_db() as db:
            m_id = db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Main Mastodon', 'editor', 'https://mastodon.social', ?, 1)",
                (security.encrypt_secret("tok"),),
            ).lastrowid
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id)"
                " VALUES ('Digest Inbox', 'digest@example.com', 1)"
            )
            feed_id = db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES ('Blog', 'https://example.com/rss', 1)"
            ).lastrowid
            echo_id = db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template, user_id)"
                " VALUES (?, 'mastodon', ?, '{{ title }}', 1)",
                (feed_id, m_id),
            ).lastrowid
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message, posted_at)"
                " VALUES (?, 'i1', 'Post 1', 'failed', '401 Unauthorized — token expired', '2026-12-30 10:00:00')",
                (echo_id,),
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message, posted_at)"
                " VALUES (?, 'i2', 'Post 2', 'gave_up', '401 Unauthorized — access token revoked', '2026-12-31 12:00:00')",
                (echo_id,),
            )

        # Dashboard banner links to /accounts?health=error
        dash_html = client.get("/").text
        assert 'href="/accounts?health=error"' in dash_html
        assert "Reconnect credentials" in dash_html

        # /accounts shows health banner, 2 failed badge, latest error, and Healthy badge
        html = client.get("/accounts").text
        assert "1 destination needs attention" in html
        assert "All destinations (2)" in html
        assert "Needs attention (1)" in html
        assert "2 failed" in html
        assert "401 Unauthorized — access token revoked" in html
        assert 'href="/history?status=failed_all"' in html
        assert '<span class="badge badge-success">Healthy</span>' in html
        assert "Digest Inbox" in html

        # /accounts?health=error filters to failing destinations only
        filtered = client.get("/accounts?health=error").text
        assert "Main Mastodon" in filtered
        assert "Digest Inbox" not in filtered
        assert 'id="dest-error-row-mastodon-' in filtered

    def test_health_error_filter_when_all_healthy(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id)"
                " VALUES ('Digest Inbox', 'digest@example.com', 1)"
            )
        html = client.get("/accounts?health=error").text
        assert "All destinations are healthy." in html
        assert 'href="/accounts"' in html


class TestEmailAccountTestEndpoint:
    def test_email_row_renders_test_button_and_endpoint_calls_smtp_test(self, monkeypatch, db_tmp):
        client = _single_client(monkeypatch)
        with database.get_db() as db:
            eid = db.execute(
                "INSERT INTO email_accounts (name, email, user_id)"
                " VALUES ('Digest Inbox', 'digest@example.com', 1)"
            ).lastrowid

        html = client.get("/accounts").text
        assert f"testDestinationAccount('email', {eid}, btn)" in html

        called = {}

        def fake_test_smtp(to_email="", user_id=1):
            called["to_email"] = to_email
            called["user_id"] = user_id
            return True, f"Test email sent to {to_email}"

        monkeypatch.setattr(app_mod, "test_smtp_connection", fake_test_smtp)
        resp = client.post(f"/api/email-accounts/{eid}/test")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "message": "Test email sent to digest@example.com"}
        assert called == {"to_email": "digest@example.com", "user_id": 1}

        # Unknown account -> 404
        assert client.post("/api/email-accounts/99999/test").status_code == 404

    @pytest.mark.multi
    def test_email_test_multi_mode_scrubs_errors_and_rate_limits(self, monkeypatch, db_tmp):
        client = _multi_client(monkeypatch, user_id=41, email="u41@example.com")
        with database.get_db() as db:
            eid = db.execute(
                "INSERT INTO email_accounts (name, email, user_id)"
                " VALUES ('Inbox', 'inbox@example.com', 41)"
            ).lastrowid

        monkeypatch.setattr(
            app_mod,
            "test_smtp_connection",
            lambda to_email="", user_id=1: (False, "ConnectionRefusedError: [Errno 111] 10.0.0.5:25"),
        )

        # Error message must be scrubbed in MULTI mode
        resp = client.post(f"/api/email-accounts/{eid}/test")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is False
        assert "10.0.0.5" not in body["message"]
        assert "ConnectionRefusedError" not in body["message"]
        assert "SMTP connection failed" in body["message"]

        # Exhaust rate limit (already used 1 of _SMTP_TEST_LIMIT=10)
        for _ in range(app_mod._SMTP_TEST_LIMIT - 1):
            r = client.post(f"/api/email-accounts/{eid}/test")
            assert r.status_code == 200
        throttled = client.post(f"/api/email-accounts/{eid}/test")
        assert throttled.status_code == 200
        assert throttled.json()["success"] is False
        assert "Too many test attempts" in throttled.json()["message"]
