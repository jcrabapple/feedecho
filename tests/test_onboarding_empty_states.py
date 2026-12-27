"""Tests for contextual dashboard setup checklist and guided empty states."""

import re

import pytest
from fastapi.testclient import TestClient

import app as app_module
import database
import settings


@pytest.fixture
def single_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "onboarding.db")
    database.init_db()
    # Prevent live network calls during add_feed URL autodiscovery
    monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)
    return TestClient(app_module.app)


class TestDashboardOnboardingChecklist:
    def test_empty_dashboard_shows_checklist_and_add_feed_header_cta(self, single_client):
        resp = single_client.get("/")
        assert resp.status_code == 200
        html = resp.text

        # Checklist card is shown and stats grid is hidden by default
        assert 'id="onboarding-checklist"' in html
        assert "Get started with FeedEcho" in html
        assert 'id="dashboard-stats-grid" hidden' in html

        # Primary header CTA points to /feeds (+ Add Feed), not /echoes (+ New Echo)
        assert '<a href="/feeds" class="btn-sm btn-primary">+ Add Feed</a>' in html
        assert '<a href="/howto" class="btn-sm">How To</a>' in html
        assert "+ New Echo" not in html

        # Step 3 is locked with prerequisite hint, and Active Echoes empty state avoids /echoes
        assert "Needs feed &amp; destination" in html
        assert 'href="/echoes">Create one</a>' not in html
        assert '<a href="/feeds">Add a feed</a> and <a href="/accounts">connect a destination</a> to create your first echo.' in html

    def test_dashboard_after_adding_feed_advances_to_connect_account(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id, read_enabled) VALUES (?, ?, 1, 1)",
                ("My Blog", "https://example.com/feed.xml"),
            )

        resp = single_client.get("/")
        assert resp.status_code == 200
        html = resp.text

        assert 'id="onboarding-checklist"' in html
        assert '<a href="/accounts" class="btn-sm btn-primary">+ Connect Account</a>' in html
        assert '<a href="/reader" class="btn-sm">Open Reader</a>' in html
        assert "Done (1)" in html
        assert "Needs a destination" in html
        assert '<a href="/accounts">Connect a destination</a> to create your first echo.' in html
        assert 'href="/echoes">Create one</a>' not in html

    def test_dashboard_with_feed_and_destination_unlocks_new_echo(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id, read_enabled) VALUES (?, ?, 1, 1)",
                ("My Blog", "https://example.com/feed.xml"),
            )
            db.execute(
                "INSERT INTO webhook_accounts (name, url, user_id) VALUES (?, ?, 1)",
                ("My Hook", "https://hooks.example.com/abc"),
            )

        resp = single_client.get("/")
        assert resp.status_code == 200
        html = resp.text

        assert 'id="onboarding-checklist"' in html
        assert '<a href="/echoes" class="btn-sm btn-primary">+ New Echo</a>' in html
        assert '<a href="/echoes" class="btn-sm btn-primary">Create echo</a>' in html
        assert 'No echoes yet. <a href="/echoes">Create one</a> to start cross-posting.' in html

    def test_dashboard_hides_checklist_once_setup_complete(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id, read_enabled) VALUES (1, 'My Blog', 'https://example.com/feed.xml', 1, 1)"
            )
            db.execute(
                "INSERT INTO webhook_accounts (id, name, url, user_id) VALUES (1, 'My Hook', 'https://hooks.example.com/abc', 1)"
            )
            db.execute(
                """INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id, enabled)
                   VALUES (1, 1, 'webhook', 1, '{{ title }}', 1, 1)"""
            )

        resp = single_client.get("/")
        assert resp.status_code == 200
        html = resp.text

        assert 'id="onboarding-checklist"' not in html
        assert '<div class="stats-grid" id="dashboard-stats-grid">' in html
        assert '<a href="/echoes" class="btn-sm btn-primary">+ New Echo</a>' in html


class TestFeedsReadEnabledAndNextStepBanner:
    def test_add_feed_form_has_show_in_reader_checked_by_default(self, single_client):
        resp = single_client.get("/feeds")
        assert resp.status_code == 200
        assert re.search(
            r'<input[^>]*type="checkbox"[^>]*name="read_enabled"[^>]*checked',
            resp.text,
        )
        assert "Show in Reader" in resp.text

    def test_add_first_feed_with_show_in_reader_persists_and_shows_accounts_banner(self, single_client):
        resp = single_client.post(
            "/api/feeds",
            data={
                "name": "Example Feed",
                "url": "https://example.com/rss.xml",
                "poll_interval": "15",
                "read_enabled": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/feeds?added=1"

        with database.get_db() as db:
            row = db.execute("SELECT read_enabled FROM feeds WHERE url = ?", ("https://example.com/rss.xml",)).fetchone()
        assert row is not None
        assert row["read_enabled"] == 1

        page = single_client.get("/feeds?added=1").text
        assert 'id="feed-next-step-banner"' in page
        assert 'href="/accounts"' in page
        assert 'href="/reader"' in page
        assert "banner-dismiss" in page

    def test_add_first_feed_with_existing_destination_links_to_echoes(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO webhook_accounts (name, url, user_id) VALUES (?, ?, 1)",
                ("My Hook", "https://hooks.example.com/abc"),
            )

        resp = single_client.post(
            "/api/feeds",
            data={
                "name": "Example Feed",
                "url": "https://example.com/rss.xml",
                "read_enabled": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/feeds?added=1"

        page = single_client.get("/feeds?added=1").text
        assert 'id="feed-next-step-banner"' in page
        assert 'href="/echoes"' in page
        assert 'href="/reader"' in page

    def test_add_feed_unchecked_sets_read_enabled_zero_and_second_feed_skips_banner(self, single_client):
        first = single_client.post(
            "/api/feeds",
            data={"name": "First", "url": "https://example.com/first.xml"},
            follow_redirects=False,
        )
        assert first.status_code == 303
        assert first.headers["location"] == "/feeds?added=1"

        second = single_client.post(
            "/api/feeds",
            data={"name": "Second", "url": "https://example.com/second.xml"},
            follow_redirects=False,
        )
        assert second.status_code == 303
        assert second.headers["location"] == "/feeds"

        with database.get_db() as db:
            rows = db.execute("SELECT name, read_enabled FROM feeds ORDER BY name").fetchall()
        assert [(r["name"], r["read_enabled"]) for r in rows] == [("First", 0), ("Second", 0)]


class TestReaderActionableEmptyState:
    def test_reader_with_zero_feeds_shows_actionable_empty_state_in_main_pane(self, single_client):
        resp = single_client.get("/reader")
        assert resp.status_code == 200
        html = resp.text

        # Extract the main section (always visible on mobile & desktop without opening sidebar)
        main_match = re.search(r'<section class="reader-main"[^>]*>(.*?)</section>', html, re.S)
        assert main_match is not None
        main_html = main_match.group(1)

        assert "No feeds enabled for reading yet" in main_html
        assert 'href="/feeds"' in main_html
        assert "Add a feed" in main_html
        assert "No unread items." not in main_html

    def test_reader_with_disabled_feeds_explains_how_to_enable_reading(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id, read_enabled) VALUES (?, ?, 1, 0)",
                ("Muted Feed", "https://example.com/muted.xml"),
            )

        resp = single_client.get("/reader")
        assert resp.status_code == 200
        main_match = re.search(r'<section class="reader-main"[^>]*>(.*?)</section>', resp.text, re.S)
        assert main_match is not None
        main_html = main_match.group(1)

        assert "No feeds enabled for reading yet" in main_html
        assert "reading is turned off" in main_html
        assert "Enable reading on Feeds" in main_html
        assert 'href="/feeds"' in main_html
