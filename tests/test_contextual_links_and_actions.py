"""Tests for contextual inline links and quick actions across FeedEcho pages."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
import scheduler
import settings
from app import app


APP_JS = (Path(__file__).resolve().parent.parent / "static" / "js" / "app.js").read_text()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "contextual.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    with TestClient(app) as c:
        yield c


def _seed_basic():
    with database.get_db() as db:
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token) VALUES (?, ?, ?, ?)",
            ("Main Masto", "alice", "https://mastodon.social", "tok"),
        )
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, ?)",
            ("Feed One", "https://example.com/one.xml", 1),
        )
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, ?)",
            ("Feed Two", "https://example.com/two.xml", 0),
        )
        db.execute(
            "INSERT INTO echoes (feed_id, destination_type, destination_id, template, visibility, enabled) "
            "VALUES (1, 'mastodon', 1, '{{ title }} {{ link }}', 'public', 1)"
        )


class TestFeedsEchoLinksAndVisionStatus:
    def test_feeds_echoes_column_shows_add_echo_and_filtered_count(self, client):
        _seed_basic()
        html = client.get("/feeds").text
        # Feed 1 has 1 active echo: count links to filtered /echoes?feed=1 and + Echo links to from_=feeds
        assert 'href="/echoes?feed=1"' in html
        assert 'href="/echoes?feed=1&amp;from_=feeds"' in html
        # Feed 2 has 0 echoes: static dash replaced with + Echo link
        assert 'href="/echoes?feed=2&amp;from_=feeds"' in html
        assert '<td data-label="Echoes">\n                <span class="hint">—</span>' not in html

    def test_feeds_exposes_live_vision_api_status_and_edit_link(self, client):
        _seed_basic()
        html = client.get("/feeds").text
        assert 'data-alt-text-status="Not configured"' in html
        assert 'href="/settings#ai-alt-text"' in APP_JS
        assert 'href="/reader?manage=1"' in APP_JS

        with database.get_db() as db:
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_base_url', 'https://api.openai.com/v1')"
            )
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_enabled', '1')"
            )
        html_enabled = client.get("/feeds").text
        assert 'data-alt-text-status="Enabled"' in html_enabled
        assert 'data-alt-text-enabled="1"' in html_enabled


class TestEchoesReturnToAndFeedFiltering:
    def test_echoes_supports_from_feeds_and_filters_by_feed(self, client):
        _seed_basic()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template, visibility, enabled) "
                "VALUES (2, 'mastodon', 1, '{{ title }}', 'public', 1)"
            )
        html = client.get("/echoes?feed=1&from_=feeds").text
        assert 'name="return_to" value="/feeds"' in html
        assert '<option value="1" selected>' in html
        assert 'id="new-echo-drawer" open' in html
        assert "Showing echoes for <strong>Feed One</strong>" in html
        assert 'id="echo-row-1"' in html
        assert 'id="echo-row-2"' not in html

    def test_create_echo_redirects_back_to_feeds(self, client):
        _seed_basic()
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "2",
                "destination_type": "mastodon",
                "account_id": "1",
                "return_to": "/feeds",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/feeds"


class TestEchoesCadenceAndAltTextInline:
    def test_echoes_embeds_cadence_and_links_to_queue_and_settings(self, client):
        _seed_basic()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO queue_settings (user_id, destination_key, queue_interval_minutes, queue_active_hours) "
                "VALUES (1, 'mastodon:1', 90, '13:00-23:00')"
            )
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_base_url', 'https://api.openai.com/v1')"
            )
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'alt_text_ai_enabled', '1')"
            )
        html = client.get("/echoes").text
        assert 'id="echo-cadence-summary"' in html
        assert 'href="/queue#cadence"' in html
        assert "AI alt text: Enabled" in html
        assert 'href="/settings#ai-alt-text"' in html

        match = re.search(r'<script id="queue-cadence-data" type="application/json">(.*?)</script>', html)
        assert match is not None
        cadence_data = json.loads(match.group(1))
        assert cadence_data["mastodon:1"]["interval_minutes"] == 90
        assert cadence_data["mastodon:1"]["active_hours"] == "13:00-23:00"

    def test_queue_page_has_cadence_anchor(self, client):
        _seed_basic()
        html = client.get("/queue").text
        assert 'class="queue-cadence-panel" id="cadence"' in html


class TestReaderManageFeedsAndFoldersModal:
    def test_reader_renders_manage_button_and_modal_with_all_feeds(self, client):
        _seed_basic()
        html = client.get("/reader").text
        assert "Manage feeds &amp; folders" in html
        assert 'id="reader-manage-dialog"' in html
        # Feed Two has read_enabled=0, so it must stay hidden from initial /reader HTML
        assert "Feed Two" not in html
        assert 'action="/api/folders"' in html
        assert 'name="return_to" value="/reader?manage=1"' in html

        # The manage modal API returns both read-enabled and read-disabled feeds
        manage_data = client.get("/api/reader/manage-feeds").json()
        feed_names = {f["name"]: f["read_enabled"] for f in manage_data["feeds"]}
        assert feed_names == {"Feed One": True, "Feed Two": False}

    def test_folder_crud_endpoints_support_reader_return_to_and_reject_open_redirect(self, client):
        _seed_basic()
        r_create = client.post(
            "/api/folders",
            data={"name": "Tech", "return_to": "/reader?manage=1"},
            follow_redirects=False,
        )
        assert r_create.status_code == 303
        assert r_create.headers["location"] == "/reader?manage=1"

        with database.get_db() as db:
            folder_id = db.execute("SELECT id FROM folders WHERE name = 'Tech'").fetchone()["id"]

        r_rename = client.post(
            f"/api/folders/{folder_id}/rename",
            data={"name": "Engineering", "return_to": "/reader?manage=1"},
            follow_redirects=False,
        )
        assert r_rename.status_code == 303
        assert r_rename.headers["location"] == "/reader?manage=1"

        # Open redirect attempt falls back to /feeds
        r_bad = client.post(
            f"/api/folders/{folder_id}/delete",
            data={"return_to": "https://evil.example/phish"},
            follow_redirects=False,
        )
        assert r_bad.status_code == 303
        assert r_bad.headers["location"] == "/feeds"


class TestAccountsSmtpStatusAndSettingsAnchors:
    def test_accounts_shows_live_smtp_status_and_links_to_settings_smtp(self, client):
        html_unconf = client.get("/accounts").text
        assert "SMTP is not configured yet." in html_unconf
        assert 'href="/settings?tab=smtp"' in html_unconf
        assert "Configure SMTP" in html_unconf

        with database.get_db() as db:
            db.execute("INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'smtp_host', 'smtp.fastmail.com')")
            db.execute("INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'smtp_port', '587')")

        html_conf = client.get("/accounts").text
        assert "SMTP is configured" in html_conf
        assert "smtp.fastmail.com:587" in html_conf
        assert 'href="/settings#smtp"' in html_conf

    def test_settings_has_smtp_and_ai_alt_text_anchors(self, client):
        html = client.get("/settings").text
        assert '<section id="smtp" class="settings-card">' in html
        assert '<section id="ai-alt-text" class="settings-card">' in html
