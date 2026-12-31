"""Tests for unified Accounts destinations, live SMTP status, and tabbed Settings."""

import re

import pytest
from fastapi.testclient import TestClient

import auth
import database
import security
import settings
from app import app


@pytest.fixture()
def single_client(monkeypatch, db_tmp):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "BILLING_ENABLED", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    return TestClient(app)


@pytest.fixture()
def multi_client(monkeypatch, db_tmp):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    auth._login_attempts.clear()
    auth._register_attempts.clear()

    uid = 7
    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified, plan, trial_ends_at)"
            " VALUES (?, 'tabuser@example.com', '', 1, 'paid', NULL)",
            (uid,),
        )
    client = TestClient(app)
    client.cookies.set(
        "feedecho_session", security.sign_session(uid, "tabuser@example.com")
    )
    return client


class TestAccountsEmailSmtpLiveStatus:
    def test_email_setup_links_to_settings_when_smtp_missing(self, single_client):
        html = single_client.get("/accounts").text
        assert "SMTP is not configured yet." in html
        assert 'href="/settings?tab=smtp"' in html
        assert "Email destinations are ready to send." not in html

    def test_email_setup_shows_configured_confirmation_when_smtp_ready(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'smtp_host', 'smtp.fastmail.com')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'smtp_port', '587')"
            )
        html = single_client.get("/accounts").text
        assert "SMTP is configured (smtp.fastmail.com:587). Email destinations are ready to send." in html
        assert 'href="/settings?tab=smtp"' not in html


class TestAccountsUnifiedDestinationsActions:
    def test_aggregates_connected_accounts_with_inline_actions(self, single_client, monkeypatch):
        monkeypatch.setattr(settings, "BOOSTER_URL", "https://booster.example.com")
        monkeypatch.setattr(settings, "BOOSTER_TOKEN", "tok")
        monkeypatch.setattr(settings, "TUMBLR_CLIENT_ID", "cid")
        monkeypatch.setattr(settings, "TUMBLR_CLIENT_SECRET", "csec")

        with database.get_db() as db:
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Main Masto', 'alice', 'https://mastodon.social', 'tok', 1)"
            )
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id)"
                " VALUES ('Inbox', 'alice@example.com', 1)"
            )
            db.execute(
                "INSERT INTO tumblr_accounts (name, blog_name, blog_uuid, blog_url, access_token, refresh_token, user_id)"
                " VALUES ('My Blog', 'myblog', 't:abc123', 'https://myblog.tumblr.com', 'at', 'rt', 1)"
            )
        html = single_client.get("/accounts").text
        assert ">3 connected<" in html
        assert "testDestinationAccount('mastodon'" in html
        assert "/booster" in html
        assert "Boost: Off" in html
        assert 'href="/oauth/tumblr/connect" class="btn-sm">Reconnect<span class="sr-only"> My Blog</span></a>' in html
        assert "/api/email-accounts/" in html
        assert "/delete" in html


class TestSettingsTabsAndConditionalWarnings:
    def test_single_mode_renders_four_tabs_and_zero_amber_warnings_by_default(self, single_client):
        html = single_client.get("/settings").text
        assert 'role="tablist"' in html
        assert 'data-settings-tab="delivery"' in html
        assert 'data-settings-tab="smtp"' in html
        assert 'data-settings-tab="alt-text"' in html
        assert 'data-settings-tab="backup"' in html
        assert 'data-settings-tab="billing"' not in html
        # Default active tab is delivery; other panels are hidden
        assert re.search(r'<div[^>]*id="panel-delivery"[^>]*>', html)
        assert not re.search(r'<div[^>]*id="panel-delivery"[^>]*\bhidden\b', html)
        assert re.search(r'<div[^>]*id="panel-smtp"[^>]*\bhidden\b', html)
        assert re.search(r'<div[^>]*id="panel-alt-text"[^>]*\bhidden\b', html)
        assert re.search(r'<div[^>]*id="panel-backup"[^>]*\bhidden\b', html)
        # Zero default amber warnings when optional features are unused
        assert "flash-warn" not in html
        assert "settings-note" in html
        # Vision API inputs hidden inside progressive disclosure
        assert re.search(r'<div id="alt-text-config-fields"[^>]*\bhidden\b', html)

    def test_multi_mode_renders_five_tabs_including_billing(self, multi_client):
        html = multi_client.get("/settings").text
        assert 'data-settings-tab="billing"' in html
        assert "Billing &amp; Account" in html

    def test_smtp_amber_warning_shown_when_email_account_exists(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id) VALUES ('Me', 'me@example.com', 1)"
            )
        html = single_client.get("/settings?tab=smtp").text
        assert not re.search(r'<div[^>]*id="panel-smtp"[^>]*\bhidden\b', html)
        assert "flash-warn" in html
        assert "SMTP not configured." in html

    def test_smtp_amber_warning_shown_when_failure_notify_email_set(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_email', 'alerts@example.com')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_failure_threshold', '2')"
            )
        html = single_client.get("/settings?tab=smtp").text
        assert "flash-warn" in html
        assert "SMTP not configured." in html

    def test_smtp_warning_not_shown_when_failure_notifications_disabled(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_email', 'alerts@example.com')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_failure_threshold', '0')"
            )
        html = single_client.get("/settings?tab=smtp").text
        assert "flash-warn" not in html

    def test_alt_text_amber_warning_and_disclosure_when_enabled(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_enabled', '1')"
            )
        html = single_client.get("/settings?tab=alt-text").text
        assert not re.search(r'<div[^>]*id="panel-alt-text"[^>]*\bhidden\b', html)
        assert "flash-warn" in html
        assert "Vision API not configured." in html
        assert not re.search(r'<div id="alt-text-config-fields"[^>]*\bhidden\b', html)

    def test_alt_text_disclosure_open_when_credentials_stored_even_if_disabled(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_enabled', '0')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_api_key', ?)",
                (security.encrypt_secret("sk-test-secret"),),
            )
        html = single_client.get("/settings?tab=alt-text").text
        assert "flash-warn" not in html
        assert not re.search(r'<div id="alt-text-config-fields"[^>]*\bhidden\b', html)

    def test_settings_post_redirects_preserve_matching_tab(self, single_client):
        r_retry = single_client.post(
            "/api/settings/retry-notify",
            data={"retry_max_attempts": "4", "retry_backoff_minutes": "10", "notify_failure_threshold": "0"},
            follow_redirects=False,
        )
        assert r_retry.status_code == 303
        assert r_retry.headers["location"] == "/settings?status=saved&tab=delivery"

        r_smtp = single_client.post(
            "/api/settings/smtp",
            data={"smtp_host": "smtp.example.com", "smtp_port": "587", "smtp_username": "u"},
            follow_redirects=False,
        )
        assert r_smtp.status_code == 303
        assert r_smtp.headers["location"] == "/settings?status=saved&tab=smtp"

        r_alt = single_client.post(
            "/api/settings/alt-text",
            data={"alt_text_ai_enabled": "", "alt_text_ai_base_url": "", "alt_text_ai_model": ""},
            follow_redirects=False,
        )
        assert r_alt.status_code == 303
        assert r_alt.headers["location"] == "/settings?status=saved&tab=alt-text"

    def test_billing_query_param_activates_billing_tab(self, multi_client):
        html = multi_client.get("/settings?billing=upgraded").text
        assert not re.search(r'<div[^>]*id="panel-billing"[^>]*\bhidden\b', html)
        assert "Your subscription is starting" in html

    def test_import_error_activates_backup_tab(self, single_client):
        r = single_client.post(
            "/api/import",
            files={"file": ("bad.json", b"not-json", "application/json")},
        )
        assert r.status_code == 200
        assert not re.search(r'<div[^>]*id="panel-backup"[^>]*\bhidden\b', r.text)
        assert "not valid JSON" in r.text
