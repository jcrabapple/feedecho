"""Tests for inline validation and safety guards on Settings and Feeds forms."""

import re

import pytest
from fastapi.testclient import TestClient

import database
import security


@pytest.fixture
def single_client(monkeypatch, tmp_path):
    import app as app_module

    monkeypatch.setattr(app_module.settings, "MULTI", False)
    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "single.db")
    database.init_db()
    return app_module, TestClient(app_module.app)


@pytest.fixture
def multi_client(monkeypatch, tmp_path):
    import app as app_module

    monkeypatch.setattr(app_module.settings, "MULTI", True)
    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(app_module.settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(app_module.settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "multi.db")
    database.init_db()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified, plan)"
            " VALUES (7, 'u7@example.com', '', 1, 'trial')"
        )
    client = TestClient(app_module.app)
    client.cookies.set("feedecho_session", security.sign_session(7, "u7@example.com"))
    return app_module, client


class TestSmtpInlineValidation:
    def _post_smtp(self, client, **overrides):
        data = {
            "smtp_host": "smtp.fastmail.com",
            "smtp_port": "587",
            "smtp_username": "alerts@example.com",
            "smtp_password": "top-secret-app-password",
            "smtp_from_email": "feedecho@example.com",
            "smtp_from_name": "My Echo",
            "smtp_use_tls": "0",
        }
        data.update(overrides)
        return client.post("/api/settings/smtp", data=data, follow_redirects=False)

    def _assert_inline_smtp_error(self, resp, expected_msg):
        assert resp.status_code == 400
        html = resp.text
        # Renders settings.html (not error.html) with Email & SMTP tab active
        assert 'id="panel-smtp"' in html
        assert not re.search(r'<div[^>]*id="panel-smtp"[^>]*\bhidden\b', html)
        assert re.search(r'<div[^>]*id="panel-delivery"[^>]*\bhidden\b', html)
        assert 'class="flash flash-error" role="alert"' in html
        assert expected_msg in html
        # Password must NEVER be echoed back into rendered HTML
        assert "top-secret-app-password" not in html

    def test_out_of_range_port_renders_inline_and_preserves_fields(self, single_client):
        _, client = single_client
        resp = self._post_smtp(client, smtp_port="70000")
        self._assert_inline_smtp_error(
            resp, "SMTP port must be a number between 1 and 65535"
        )
        html = resp.text
        assert 'value="smtp.fastmail.com"' in html
        assert 'value="70000"' in html
        assert 'value="alerts@example.com"' in html
        assert 'value="feedecho@example.com"' in html
        assert 'value="My Echo"' in html
        assert re.search(r'<option value="0"\s+selected>', html)

    def test_multi_mode_disallowed_port_renders_inline(self, multi_client, monkeypatch):
        app_module, client = multi_client
        monkeypatch.setattr(app_module, "validate_outbound_url", lambda u: u)
        resp = self._post_smtp(client, smtp_port="9999")
        self._assert_inline_smtp_error(
            resp, "SMTP port must be 25, 465, 587, or 2525"
        )
        assert 'value="smtp.fastmail.com"' in resp.text
        assert 'value="9999"' in resp.text
        assert 'value="alerts@example.com"' in resp.text

    def test_multi_mode_blocked_host_renders_inline(self, multi_client):
        _, client = multi_client
        resp = self._post_smtp(client, smtp_host="10.0.0.5", smtp_port="587")
        self._assert_inline_smtp_error(
            resp, "SMTP host must be a public hostname or IP address"
        )
        assert 'value="10.0.0.5"' in resp.text
        assert 'value="alerts@example.com"' in resp.text

    def test_invalid_from_email_renders_inline(self, single_client):
        _, client = single_client
        resp = self._post_smtp(client, smtp_from_email="not-an-email")
        self._assert_inline_smtp_error(
            resp, "From address is not a valid email address"
        )
        assert 'value="not-an-email"' in resp.text
        assert 'value="smtp.fastmail.com"' in resp.text

    def test_crlf_input_renders_inline(self, single_client):
        _, client = single_client
        resp = self._post_smtp(client, smtp_from_name="FeedEcho\r\nBcc: evil@example.com")
        self._assert_inline_smtp_error(resp, "Invalid characters in smtp_from_name")
        assert 'value="smtp.fastmail.com"' in resp.text
        assert 'value="alerts@example.com"' in resp.text


class TestDeliverySmtpWarningAndDeleteConfirm:
    def test_delivery_tab_shows_smtp_warning_with_tab_switch_button(self, single_client):
        _, client = single_client
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_email', 'alerts@example.com')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_failure_threshold', '3')"
            )
        html = client.get("/settings").text
        # Delivery tab is active and includes the warning banner + switch button
        delivery_start = html.index('id="panel-delivery"')
        smtp_start = html.index('id="panel-smtp"')
        delivery_html = html[delivery_start:smtp_start]
        assert "flash flash-warn" in delivery_html
        assert 'data-switch-settings-tab="smtp"' in delivery_html

    def test_delivery_tab_hides_smtp_warning_when_smtp_configured(self, single_client):
        _, client = single_client
        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_email', 'alerts@example.com')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_failure_threshold', '3')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'smtp_host', 'smtp.example.com')"
            )
        html = client.get("/settings").text
        delivery_start = html.index('id="panel-delivery"')
        smtp_start = html.index('id="panel-smtp"')
        delivery_html = html[delivery_start:smtp_start]
        assert "flash-warn" not in delivery_html
        assert 'data-switch-settings-tab="smtp"' not in delivery_html

    def test_delete_account_forms_have_confirm_attributes(self, multi_client, monkeypatch):
        app_module, client = multi_client
        # Standard Billing & Account tab view
        html = client.get("/settings?tab=billing").text
        match = re.search(
            r'<form[^>]*action="/settings/delete-account"[^>]*>', html, re.DOTALL
        )
        assert match is not None
        tag = match.group(0)
        assert "data-confirm=" in tag
        assert "data-confirm-title=" in tag
        assert "data-confirm-label=" in tag
        assert 'data-confirm-danger="1"' in tag

        # Pending-trial view (trial_pending and billing_enabled)
        import plans

        monkeypatch.setattr(app_module.settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda app: None)
        with database.get_db() as db:
            db.execute(
                "UPDATE users SET trial_ends_at = ? WHERE id = 7",
                (plans.TRIAL_PENDING,),
            )
        pending_html = client.get("/settings").text
        assert "Finish setting up billing to start your 14-day free trial." in pending_html
        pending_match = re.search(
            r'<form[^>]*action="/settings/delete-account"[^>]*>', pending_html, re.DOTALL
        )
        assert pending_match is not None
        pending_tag = pending_match.group(0)
        assert "data-confirm=" in pending_tag
        assert "data-confirm-title=" in pending_tag
        assert "data-confirm-label=" in pending_tag
        assert 'data-confirm-danger="1"' in pending_tag


class TestFeedsJsonInlineValidation:
    def test_edit_feed_returns_json_when_accept_is_json(self, single_client):
        _, client = single_client
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, poll_interval) VALUES (?, ?, ?)",
                ("Old Name", "https://example.com/feed.xml", 15),
            )
        resp = client.post(
            "/api/feeds/1/edit",
            headers={"Accept": "application/json"},
            data={
                "name": "Updated Name",
                "url": "https://example.com/updated.xml",
                "poll_interval": "30",
                "mute_keywords": "sponsored",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["id"] == 1
        assert body["name"] == "Updated Name"
        assert body["url"] == "https://example.com/updated.xml"
        assert body["poll_interval"] == 30
        assert body["mute_keywords"] == "sponsored"

    def test_edit_feed_invalid_url_returns_400_json_when_accept_is_json(self, single_client):
        _, client = single_client
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, poll_interval) VALUES (?, ?, ?)",
                ("Feed One", "https://example.com/feed.xml", 15),
            )
        resp = client.post(
            "/api/feeds/1/edit",
            headers={"Accept": "application/json"},
            data={
                "name": "Feed One",
                "url": "ftp://example.com/bad.xml",
                "poll_interval": "15",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "detail" in resp.json()

    def test_add_feed_invalid_url_and_plan_cap_return_json_errors(self, multi_client, monkeypatch):
        app_module, client = multi_client
        # Invalid URL -> 400 JSON
        bad = client.post(
            "/api/feeds",
            headers={"Accept": "application/json"},
            data={"name": "Bad Feed", "url": "ftp://example.com/feed.xml"},
            follow_redirects=False,
        )
        assert bad.status_code == 400
        assert "detail" in bad.json()

        # Plan cap -> 402 JSON
        monkeypatch.setattr(app_module, "_resolve_feed_url", lambda u: u)
        with database.get_db() as db:
            for i in range(5):
                db.execute(
                    "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, 7)",
                    (f"F{i}", f"https://example.com/{i}.xml"),
                )
        capped = client.post(
            "/api/feeds",
            headers={"Accept": "application/json"},
            data={"name": "Sixth Feed", "url": "https://example.com/6.xml"},
            follow_redirects=False,
        )
        assert capped.status_code == 402
        assert "detail" in capped.json()

    def test_feeds_page_wires_inline_add_feed_handler(self, single_client):
        _, client = single_client
        html = client.get("/feeds").text
        assert 'onsubmit="return submitAddFeedForm(this, event)"' in html
        assert 'id="add-feed-error"' in html
        assert 'role="alert"' in html
