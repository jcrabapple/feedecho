"""Tests for the accounts page's unified Destinations list and provider picker."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auth
import database
import security
import settings
from app import app


@pytest.fixture()
def multi_client(monkeypatch, db_tmp):
    """Signed-in multi-mode TestClient over the temp DB."""
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    auth._login_attempts.clear()
    auth._register_attempts.clear()

    UID = 5
    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified)"
            " VALUES (?, 'u@example.com', '', 1)",
            (UID,),
        )
    client = TestClient(app)
    client.cookies.set("feedecho_session", security.sign_session(UID, "u@example.com"))
    return client


class TestAccountsPageSections:
    def test_one_picker_option_and_panel_per_destination_type(self, multi_client):
        r = multi_client.get("/accounts")
        assert r.status_code == 200
        body = r.text
        assert body.count('class="provider-picker-btn"') == 10
        assert body.count('class="provider-setup-panel"') == 10
        for title in (
            "Mastodon",
            "Email",
            "Bluesky",
            "Micro.blog",
            "Matrix",
            "Discord",
            "Webhook",
            "GitHub",
            "Telegram",
            "Tumblr",
        ):
            assert f">{title}</button>" in body

    def test_picker_hidden_by_default_and_no_expand_collapse_toolbar(self, multi_client):
        r = multi_client.get("/accounts")
        assert r.status_code == 200
        assert '<details class="account-section' not in r.text
        assert "Expand all" not in r.text
        assert "Collapse all" not in r.text
        assert "+ Connect destination" in r.text
        assert 'id="connect-destination-panel"' in r.text
        assert re.search(r'<section id="connect-destination-panel"[^>]*\bhidden\b', r.text)

    def test_connected_accounts_appear_in_unified_destinations_table(self, multi_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO webhook_accounts (name, url, headers, user_id)"
                " VALUES ('A', 'https://hooks.example.com/a', '{}', 5)"
            )
            db.execute(
                "INSERT INTO webhook_accounts (name, url, headers, user_id)"
                " VALUES ('B', 'https://hooks.example.com/b', '{}', 5)"
            )
        r = multi_client.get("/accounts")
        assert r.status_code == 200
        assert "destinations-table" in r.text
        assert ">2 connected<" in r.text
        assert "No destinations yet." not in r.text

    def test_empty_state_shown_when_nothing_connected(self, multi_client):
        r = multi_client.get("/accounts")
        assert "No destinations yet." in r.text
        assert "Connect a Mastodon instance" in r.text
        assert "data-open-connect-picker" in r.text

    def test_connected_account_renders_with_provider_badge(self, multi_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO discord_accounts (name, webhook_url, channel_id, user_id)"
                " VALUES ('Receiver', 'https://discord.com/api/webhooks/1/token', '1', 5)"
            )
        r = multi_client.get("/accounts")
        body = r.text
        table_start = body.find('class="data-table destinations-table"')
        assert table_start != -1
        row_start = body.find('<tr data-provider="discord">', table_start)
        assert row_start != -1
        receiver_at = body.find("Receiver", row_start)
        assert receiver_at != -1

    def test_connect_forms_stack_fields_on_own_lines(self, multi_client):
        r = multi_client.get("/accounts")
        assert r.status_code == 200
        assert r.text.count('class="inline-form stacked"') == 10
        assert 'class="inline-form"' not in r.text

    def test_stacked_css_rule_exists(self):
        css = (
            Path(__file__).resolve().parent.parent / "static" / "css" / "style.css"
        ).read_text(encoding="utf-8")
        m = re.search(r"\.inline-form\.stacked\s*\{([^}]*)\}", css)
        assert m, ".inline-form.stacked rule missing from style.css"
        assert "flex-direction: column" in m.group(1), "stacked forms must use a column layout"
        assert "align-items: stretch" in m.group(1), "stacked inputs must stretch full width"
