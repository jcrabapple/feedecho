"""Tests for dashboard setup checklist, next-step banners, template presets, and /echoes/new deep-link."""

import pytest
from fastapi.testclient import TestClient

import app as app_module
import auth
import database
import scheduler
import settings
from app import app
from template_engine import render_template


@pytest.fixture
def single_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "onboarding.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)
    with TestClient(app) as client:
        yield client


def _add_feed_db(name="My Blog", url="https://example.com/feed.xml", user_id=1) -> int:
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
            (name, url, user_id),
        )
        return db.execute(
            "SELECT id FROM feeds WHERE user_id = ? AND url = ?", (user_id, url)
        ).fetchone()["id"]


def _add_mastodon_db(user_id=1) -> int:
    with database.get_db() as db:
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token, user_id)"
            " VALUES (?, ?, ?, ?, ?)",
            ("Main", "alice", "https://mastodon.social", "tok", user_id),
        )
        return db.execute(
            "SELECT id FROM accounts WHERE user_id = ?", (user_id,)
        ).fetchone()["id"]


def _add_echo_db(feed_id: int, dest_id: int, enabled: int = 1, user_id: int = 1) -> None:
    with database.get_db() as db:
        db.execute(
            "INSERT INTO echoes (feed_id, destination_type, destination_id, enabled, user_id)"
            " VALUES (?, 'mastodon', ?, ?, ?)",
            (feed_id, dest_id, enabled, user_id),
        )


class TestDashboardSetupChecklist:
    def test_zero_state_shows_checklist_and_routes_header_to_feeds(self, single_client):
        html = single_client.get("/").text
        assert "Get started" in html
        assert "0 of 3 steps complete" in html
        assert "Add a feed" in html
        assert "Connect a destination" in html
        assert "Create your first echo" in html
        assert 'href="/feeds" class="btn-sm btn-primary">Add a Feed</a>' in html
        assert "No echoes yet." not in html

    def test_one_feed_zero_accounts_highlights_step2_and_routes_header_to_accounts(self, single_client):
        _add_feed_db()
        html = single_client.get("/").text
        assert "Get started" in html
        assert "1 of 3 steps complete" in html
        assert 'href="/accounts" class="btn-sm btn-primary">Connect a Destination</a>' in html
        assert "Done &middot; Manage feeds" in html

    def test_feed_and_account_zero_echoes_highlights_step3_and_routes_header_to_echoes(self, single_client):
        _add_feed_db()
        _add_mastodon_db()
        html = single_client.get("/").text
        assert "Get started" in html
        assert "2 of 3 steps complete" in html
        assert 'href="/echoes" class="btn-sm btn-primary">+ New Echo</a>' in html

    def test_active_echo_hides_checklist_and_shows_active_echoes_table(self, single_client):
        fid = _add_feed_db()
        aid = _add_mastodon_db()
        _add_echo_db(fid, aid, enabled=1)
        html = single_client.get("/").text
        assert 'id="get-started-heading"' not in html
        assert "Active Echoes" in html

    def test_disabled_echo_hides_checklist_for_returning_user(self, single_client):
        fid = _add_feed_db()
        aid = _add_mastodon_db()
        _add_echo_db(fid, aid, enabled=0)
        html = single_client.get("/").text
        assert 'id="get-started-heading"' not in html
        assert "Active Echoes" in html
        assert "My Blog" in html


class TestFeedsNextStepBanner:
    def test_post_feed_redirects_with_status_and_id_and_links_to_accounts_when_no_dest(self, single_client):
        resp = single_client.post(
            "/api/feeds",
            data={"name": "Blog", "url": "https://example.com/rss.xml"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/feeds?status=added&feed_id=")

        page = single_client.get(resp.headers["location"]).text
        assert "Blog" in page
        assert 'href="/accounts"' in page
        assert "Connect a destination" in page

    def test_post_feed_banner_links_to_echoes_with_feed_id_when_dest_exists(self, single_client):
        _add_mastodon_db()
        resp = single_client.post(
            "/api/feeds",
            data={"name": "Blog", "url": "https://example.com/rss.xml"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("/feeds?status=added&feed_id=")
        feed_id = location.split("feed_id=")[1]

        page = single_client.get(location).text
        assert f'href="/echoes?feed={feed_id}"' in page
        assert "Create an echo" in page


class TestAccountsNextStepBanners:
    CONNECTION_STATUSES = [
        "connected",
        "email_added",
        "bluesky_connected",
        "microblog_connected",
        "matrix_connected",
        "discord_connected",
        "telegram_connected",
        "webhook_connected",
        "github_connected",
        "tumblr_connected",
    ]

    @pytest.mark.parametrize("status", CONNECTION_STATUSES)
    def test_all_ten_banners_link_to_feeds_when_no_feeds(self, single_client, status):
        html = single_client.get(f"/accounts?status={status}").text
        assert 'href="/feeds" class="alert-action-link">Add a feed &rarr;</a>' in html

    @pytest.mark.parametrize("status", CONNECTION_STATUSES)
    def test_all_ten_banners_link_to_echoes_when_feed_exists(self, single_client, status):
        _add_feed_db()
        html = single_client.get(f"/accounts?status={status}").text
        assert 'href="/echoes" class="alert-action-link">Create an echo &rarr;</a>' in html


class TestEchoesNewDeepLink:
    def test_valid_new_url_prefills_confirmation_without_db_write(self, single_client):
        resp = single_client.get("/echoes/new?feed=https://example.com/feed.xml")
        assert resp.status_code == 200
        html = resp.text
        assert "Add feed and continue" in html
        assert 'value="https://example.com/feed.xml"' in html
        assert 'name="next" value="echoes"' in html

        # Must NEVER insert into DB on GET
        with database.get_db() as db:
            count = db.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count == 0

    def test_confirming_deeplink_post_saves_feed_and_redirects_to_echoes(self, single_client):
        _add_mastodon_db()
        resp = single_client.post(
            "/api/feeds",
            data={
                "name": "example.com",
                "url": "https://example.com/feed.xml",
                "next": "echoes",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/echoes?feed=")

        page = single_client.get(resp.headers["location"]).text
        assert "example.com" in page
        assert "selected>" in page

    def test_existing_url_preselects_feed_without_confirmation_card(self, single_client):
        fid = _add_feed_db("Existing Blog", "https://example.com/feed.xml")
        _add_mastodon_db()
        html = single_client.get("/echoes/new?feed=https://example.com/feed.xml").text
        assert "Add feed and continue" not in html
        assert "already in your feeds" in html
        assert f'<option value="{fid}" selected>' in html

    def test_integer_feed_id_preselects_feed(self, single_client):
        fid = _add_feed_db("Existing Blog", "https://example.com/feed.xml")
        _add_mastodon_db()
        html = single_client.get(f"/echoes/new?feed={fid}").text
        assert f'<option value="{fid}" selected>' in html

    def test_ssrf_or_invalid_url_rejected_cleanly(self, single_client):
        resp = single_client.get("/echoes/new?feed=http://127.0.0.1/secret.xml")
        assert resp.status_code == 200
        assert "Add feed and continue" not in resp.text
        assert 'role="alert"' in resp.text

        with database.get_db() as db:
            count = db.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count == 0

    def test_unauthenticated_single_mode_redirects_to_login_with_next_and_returns(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", "secret-token")
        monkeypatch.setattr(settings, "ALLOW_INSECURE", False)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "auth_single.db")
        database.init_db()
        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
        monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)

        deeplink = "/echoes/new?feed=https://example.com/feed.xml"
        with TestClient(app) as c:
            r1 = c.get(deeplink, headers={"Accept": "text/html"}, follow_redirects=False)
            assert r1.status_code == 302
            assert r1.headers["location"].startswith("/login?next=")

            login_html = c.get(r1.headers["location"]).text
            assert 'name="next"' in login_html

            r2 = c.post(
                "/login",
                data={"token": "secret-token", "next": deeplink},
                follow_redirects=False,
            )
            assert r2.status_code == 302
            assert r2.headers["location"] == deeplink

    def test_login_rejects_open_redirect_in_next(self):
        assert auth.safe_next_url("//evil.com/phish") == "/"
        assert auth.safe_next_url("/\\evil.com") == "/"
        assert auth.safe_next_url("/\t\\evil.com") == "/"
        assert auth.safe_next_url("/\x01//evil.com") == "/"
        assert auth.safe_next_url("https://evil.com") == "/"
        assert auth.safe_next_url("/echoes/new?feed=https://example.com/rss") == "/echoes/new?feed=https://example.com/rss"


@pytest.mark.multi
class TestMultiModeDeepLinkAuth:
    def test_unauthenticated_multi_mode_redirects_to_login_and_returns(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "SESSION_SECRET", "test-session-secret-0123456789abcdef")
        monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef")
        monkeypatch.setattr(settings, "CREDENTIAL_KEY", "")
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "auth_multi.db")
        database.init_db()
        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
        monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)

        deeplink = "/echoes/new?feed=https://example.com/feed.xml"
        with TestClient(app) as c:
            # Register a user, then log out
            reg = c.post(
                "/register",
                data={
                    "email": "blogger@example.com",
                    "password": "a-very-strong-password-123",
                    "confirm": "a-very-strong-password-123",
                },
                follow_redirects=False,
            )
            assert reg.status_code == 302
            c.post("/logout", follow_redirects=False)

            # Visiting /echoes/new?feed=... unauthenticated redirects to /login?next=...
            r1 = c.get(deeplink, headers={"Accept": "text/html"}, follow_redirects=False)
            assert r1.status_code == 302
            assert r1.headers["location"].startswith("/login?next=")

            # Signing in returns to the original deep-link URL
            r2 = c.post(
                "/login",
                data={
                    "email": "blogger@example.com",
                    "password": "a-very-strong-password-123",
                    "next": deeplink,
                },
                follow_redirects=False,
            )
            assert r2.status_code == 302
            assert r2.headers["location"] == deeplink

            # Following the redirect renders the one-click confirmation without writing to DB
            r3 = c.get(deeplink)
            assert r3.status_code == 200
            assert "Add feed and continue" in r3.text


class TestStarterTemplatePresets:
    def test_echoes_page_renders_all_four_presets_when_ready(self, single_client):
        _add_feed_db()
        _add_mastodon_db()
        html = single_client.get("/echoes").text
        for label in ("Title + Link", "Title + Summary", "Article Excerpt", "Newsletter HTML"):
            assert label in html
        assert 'id="echo-template"' in html
        assert "previewTemplate(this)" in html

    def test_all_four_preset_templates_render_cleanly_in_template_engine(self):
        sample_item = {
            "title": "Hello FeedEcho",
            "link": "https://example.com/hello",
            "summary": "A short summary of the post.",
            "content": "Full body content of the post.",
            "content_html": "<p>Full <strong>HTML</strong> content.</p>",
            "tags": ["rss", "indieweb"],
        }
        presets = [
            "{{ title }} {{ link }}",
            "{% if summary %}{{ title }}\n\n{{ summary | truncate(200) }}\n\n{{ link }}{% else %}{{ title }} {{ link }}{% endif %}",
            "{% if content %}{{ content | truncate(280) }}{% else %}{{ title }}{% endif %}{% if link %}\n\n{{ link }}{% endif %}{% if hashtags %}\n\n{{ hashtags }}{% endif %}",
            '<h2><a href="{{ link }}">{{ title }}</a></h2>\n{{ content_html or summary }}',
        ]
        for tpl in presets:
            rendered = render_template(tpl, sample_item, feed_name="My Blog")
            assert rendered.strip()
            assert "https://example.com/hello" in rendered


class TestReaderActionableEmptyState:
    def test_reader_empty_state_zero_feeds(self, single_client):
        html = single_client.get("/reader").text
        assert "reader-empty-state" in html
        assert "reader--empty" in html
        assert "No feeds enabled for reading yet" in html
        assert "Add an RSS, Atom, or JSON feed and turn on Reading" in html
        assert 'href="/feeds" class="btn-sm btn-primary">Add a feed</a>' in html
        assert "reader-toolbar" not in html
        assert "reader-feeds-hint" not in html
        assert "reader-feeds-toggle" not in html
        assert 'id="reader-feeds-sidebar"' not in html
        assert "No feeds have reading enabled." not in html

    def test_reader_empty_state_feeds_without_reading_enabled(self, single_client):
        _add_feed_db()
        html = single_client.get("/reader").text
        assert "reader-empty-state" in html
        assert "reader--empty" in html
        assert "No feeds enabled for reading yet" in html
        assert "You have 1 feed, but reading is turned off." in html
        assert "Click Read on a feed to browse its articles here." in html
        assert 'href="/feeds" class="btn-sm btn-primary">Enable reading on Feeds</a>' in html
        assert "reader-toolbar" not in html
        assert "reader-feeds-hint" not in html
        assert "reader-feeds-toggle" not in html
        assert 'id="reader-feeds-sidebar"' not in html
        assert "No feeds have reading enabled." not in html

    def test_reader_empty_with_query_keeps_toolbar(self, single_client):
        html = single_client.get("/reader?q=python").text
        assert "reader-toolbar" in html
        assert "reader-search-clear" in html
        assert "reader--empty" not in html

    def test_reader_empty_with_saved_searches_keeps_sidebar_without_duplicate_copy(self, single_client):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO saved_searches (user_id, name, query) VALUES (1, 'Python', 'python')"
            )
        html = single_client.get("/reader").text
        assert 'id="reader-feeds-sidebar"' in html
        assert "reader-saved-searches" in html
        assert "reader-feeds-toggle" in html
        assert "reader-empty-state" in html
        assert "reader--empty" not in html
        assert "reader-toolbar" not in html
        assert "reader-feeds-hint" not in html
        assert "No feeds have reading enabled." not in html

