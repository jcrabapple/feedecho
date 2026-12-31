"""Tests for Destinations setup and recovery hardening."""

import re

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import auth
import database
import security
import settings


def _make_multi_client(monkeypatch, *, user_id: int, email: str, is_admin: bool):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    auth._login_attempts.clear()
    auth._register_attempts.clear()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, is_admin, email_verified)"
            " VALUES (?, ?, '', ?, 1)",
            (user_id, email, 1 if is_admin else 0),
        )
    client = TestClient(app_mod.app)
    client.cookies.set("feedecho_session", security.sign_session(user_id, email))
    return client


def _unconfigure_oauth(monkeypatch):
    monkeypatch.setattr(settings, "BASE_URL", "http://localhost:8453")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "")
    monkeypatch.setattr(settings, "TUMBLR_CLIENT_ID", "")
    monkeypatch.setattr(settings, "TUMBLR_CLIENT_SECRET", "")


class TestOAuthConfigHintRoleGuard:
    @pytest.mark.multi
    def test_non_admin_multi_user_sees_zero_env_vars(self, monkeypatch, db_tmp):
        _unconfigure_oauth(monkeypatch)
        client = _make_multi_client(
            monkeypatch, user_id=21, email="member@example.com", is_admin=False
        )

        accounts_html = client.get("/accounts").text
        assert "FEEDECHO_" not in accounts_html
        assert "Bluesky OAuth is not currently configured on this server." in accounts_html
        assert "GitHub OAuth is not currently configured on this server." in accounts_html
        assert "Tumblr OAuth is not currently configured on this server." in accounts_html

        for path in (
            "/oauth/tumblr/connect",
            "/oauth/bluesky/connect?handle=alice.bsky.social",
            "/oauth/github/connect",
        ):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == 200
            assert "FEEDECHO_" not in resp.text
            assert "not currently configured on this server" in resp.text

    @pytest.mark.multi
    def test_admin_multi_user_still_sees_env_var_guidance(self, monkeypatch, db_tmp):
        _unconfigure_oauth(monkeypatch)
        client = _make_multi_client(
            monkeypatch, user_id=22, email="admin@example.com", is_admin=True
        )

        accounts_html = client.get("/accounts").text
        assert "FEEDECHO_BASE_URL" in accounts_html
        assert "FEEDECHO_GITHUB_CLIENT_ID" in accounts_html
        assert "FEEDECHO_GITHUB_CLIENT_SECRET" in accounts_html
        assert "FEEDECHO_TUMBLR_CLIENT_ID" in accounts_html
        assert "FEEDECHO_TUMBLR_CLIENT_SECRET" in accounts_html

        assert "FEEDECHO_TUMBLR_CLIENT_ID" in client.get("/oauth/tumblr/connect").text
        assert "FEEDECHO_BASE_URL" in client.get("/oauth/bluesky/connect?handle=alice.bsky.social").text
        assert "FEEDECHO_GITHUB_CLIENT_ID" in client.get("/oauth/github/connect").text

    def test_single_user_deployment_still_sees_env_var_guidance(self, monkeypatch, db_tmp):
        _unconfigure_oauth(monkeypatch)
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_mod.app)

        accounts_html = client.get("/accounts").text
        assert "FEEDECHO_BASE_URL" in accounts_html
        assert "FEEDECHO_GITHUB_CLIENT_ID" in accounts_html
        assert "FEEDECHO_TUMBLR_CLIENT_ID" in accounts_html

        assert "FEEDECHO_TUMBLR_CLIENT_ID" in client.get("/oauth/tumblr/connect").text
        assert "FEEDECHO_BASE_URL" in client.get("/oauth/bluesky/connect?handle=alice.bsky.social").text
        assert "FEEDECHO_GITHUB_CLIENT_ID" in client.get("/oauth/github/connect").text


class TestMastodonRowRecovery:
    def test_mastodon_row_renders_reconnect_and_update_token_and_rotates_preserving_echoes(
        self, monkeypatch, db_tmp
    ):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_mod.app)

        with database.get_db() as db:
            cur = db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES (?, ?, ?, ?, 1)",
                ("Personal Mastodon", "alex", "https://mastodon.social", security.encrypt_secret("old-tok")),
            )
            acc_id = cur.lastrowid
            fcur = db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES ('Blog', 'https://example.com/rss', 1)"
            )
            feed_id = fcur.lastrowid
            db.execute(
                "INSERT INTO echoes (feed_id, destination_id, destination_type, template, user_id)"
                " VALUES (?, ?, 'mastodon', '{{ title }}', 1)",
                (feed_id, acc_id),
            )

        html = client.get("/accounts").text
        row_match = re.search(
            r'<tr data-provider="mastodon">.*?</tr>', html, re.DOTALL
        )
        assert row_match is not None
        row_html = row_match.group(0)
        assert "Test" in row_html
        assert 'href="/oauth/connect?instance=https%3A//mastodon.social"' in row_html
        assert '>Reconnect<span class="sr-only"> Personal Mastodon</span></a>' in row_html
        assert '<details class="account-rotate">' in row_html
        assert '>Update token<span class="sr-only"> for Personal Mastodon</span></summary>' in row_html
        assert f'action="/api/accounts/mastodon/{acc_id}/credentials"' in row_html
        assert 'name="access_token"' in row_html
        assert "Delete" in row_html

        # Order check: Test -> Reconnect -> Update token -> Delete
        assert (
            row_html.index(">Test<")
            < row_html.index(">Reconnect<")
            < row_html.index(">Update token<")
            < row_html.index(">Delete<")
        )

        # Submitting Update token rotates credentials in place and preserves dependent echoes
        resp = client.post(
            f"/api/accounts/mastodon/{acc_id}/credentials",
            data={"access_token": "fresh-masto-token"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/accounts?status=updated"

        with database.get_db() as db:
            acc = db.execute("SELECT access_token FROM accounts WHERE id = ?", (acc_id,)).fetchone()
            echo = db.execute(
                "SELECT id, destination_id FROM echoes WHERE destination_id = ? AND destination_type = 'mastodon'",
                (acc_id,),
            ).fetchone()
        assert security.decrypt_secret(acc["access_token"]) == "fresh-masto-token"
        assert echo is not None


class TestCreateFormsAndPickerMarkup:
    def test_create_forms_omit_clear_checkboxes_and_update_only_wording(self, monkeypatch, db_tmp):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_mod.app)

        html = client.get("/accounts").text
        assert 'name="clear_body_template"' not in html
        assert 'name="clear_token"' not in html
        assert "Clear stored custom JSON body template" not in html
        assert "Remove stored personal access token" not in html
        assert "check the box below to clear it" not in html
        assert "check the box below to remove it" not in html
        assert "No destinations yet." in html
        assert "No accounts yet." not in html

    def test_github_picker_renders_inline_error_container_and_status_recovery_script(
        self, monkeypatch, db_tmp
    ):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-sec")
        client = TestClient(app_mod.app)

        sid = app_mod._create_github_oauth_session(1, "gho_test_token", "jcrabapple")
        client.cookies.set(app_mod.GITHUB_OAUTH_COOKIE, sid)
        html = client.get("/accounts").text

        assert 'id="github-oauth-picker-error" hidden' in html
        assert "Connect with GitHub again" in html
        assert "github-oauth-retry" in html
        assert "err.status === 401" in html
