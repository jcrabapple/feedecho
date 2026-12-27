"""Phase 3: reader page + read/star actions (issue #11)."""

import pytest
from fastapi.testclient import TestClient

import database
import security
import settings
from app import app


@pytest.fixture
def single_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-single.db")
    database.init_db()
    import scheduler
    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
            ("F", "https://example.com/feed"),
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, is_read)"
            " VALUES (1, 'a', 'Item A', 0)"
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, is_read)"
            " VALUES (1, 'b', 'Item B', 1)"
        )
    return settings


class TestReaderPageSingle:
    def test_renders_reader(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader")
        assert resp.status_code == 200
        assert "Reader" in resp.text
        assert "Item A" in resp.text

    def test_unread_view_hides_read_items(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader?view=unread")
        assert "Item A" in resp.text
        assert "Item B" not in resp.text

    def test_all_view_shows_everything(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader?view=all")
        assert "Item A" in resp.text and "Item B" in resp.text

    def test_reader_uses_unified_action_buttons(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader", params={"view": "all"})
        text = resp.text
        assert "action-btn" in text
        assert "aria-pressed" in text
        assert "M12 2l3.09 6.26" in text  # SVG star icon (replaced the ☆/★ glyph)

    def test_reader_hides_read_disabled_feeds(self, single_env):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 0)",
                ("Hidden", "https://example.com/hidden"),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'h', 'Hidden Item')"
            )
        with TestClient(app) as c:
            resp = c.get("/reader?view=all")
        assert "Hidden Item" not in resp.text
        assert "Hidden" not in resp.text

    def test_toggle_read(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/1/read").json()["is_read"] is True
            assert c.post("/api/reader/1/read").json()["is_read"] is False

    def test_toggle_star(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/1/star").json()["starred"] is True

    def test_mark_all_read(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/mark-all-read").status_code == 200
        with database.get_db() as db:
            unread = db.execute(
                "SELECT COUNT(*) AS c FROM feed_items WHERE is_read = 0"
            ).fetchone()["c"]
        assert unread == 0

    def test_reader_toggle(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/feeds/1/reader-toggle").json()["read_enabled"] is False
            assert c.post("/api/feeds/1/reader-toggle").json()["read_enabled"] is True


@pytest.fixture
def multi_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-multi.db")
    database.init_db()
    import scheduler
    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        for uid, email in ((11, "a@example.com"), (12, "b@example.com")):
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, '', 'paid')",
                (uid, email),
            )
        db.execute("INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)", ("A feed", "u", 11))
        db.execute("INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)", ("B feed", "u", 12))
        db.execute("INSERT INTO feed_items (feed_id, item_id, title) VALUES (1, 'a', 'A item')")
        db.execute("INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'b', 'B item')")
    return settings


def _as(client, uid, email):
    client.cookies.set("feedecho_session", security.sign_session(uid, email))
    return client


class TestReaderScoping:
    def test_cannot_toggle_another_users_item(self, multi_env):
        with TestClient(app) as c:
            _as(c, 11, "a@example.com")
            assert c.post("/api/reader/2/read").status_code == 404
            assert c.post("/api/reader/2/star").status_code == 404

    def test_mark_all_read_scoped_to_owner(self, multi_env):
        with TestClient(app) as c:
            _as(c, 11, "a@example.com")
            assert c.post("/api/reader/mark-all-read").status_code == 200
        with database.get_db() as db:
            a = db.execute("SELECT is_read FROM feed_items WHERE id = 1").fetchone()["is_read"]
            b = db.execute("SELECT is_read FROM feed_items WHERE id = 2").fetchone()["is_read"]
        assert a == 1 and b == 0



class TestReaderSearch:
    def test_search_matches_title(self, single_env):
        with TestClient(app) as c:
            assert "Item A" in c.get("/reader", params={"q": "item a"}).text

    def test_search_matches_body_and_ignores_unread(self, single_env):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, content, is_read)"
                " VALUES (1, 'c', 'Read Me', 'A distinctive body phrase', 1)"
            )
        with TestClient(app) as c:
            # body match, and the item is read so the unread filter must be bypassed
            assert "Read Me" in c.get("/reader", params={"q": "distinctive body"}).text

    def test_search_is_case_insensitive(self, single_env):
        with TestClient(app) as c:
            assert "Item A" in c.get("/reader", params={"q": "ITEM A"}).text

    def test_search_no_results(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader", params={"q": "zzzznothing"})
        assert "No results for" in resp.text


class TestReaderAccessibility:
    def test_filter_tabs_use_nav_landmark_without_tablist(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        assert 'role="tablist"' not in html
        nav_match = re.search(
            r'<nav\b[^>]*class="reader-tabs"[^>]*aria-label="Filter"[^>]*>(.*?)</nav>',
            html,
            re.DOTALL,
        )
        assert nav_match is not None
        nav_html = nav_match.group(1)

        # Only the active view link ("All") has aria-current="page"
        current_links = re.findall(
            r'<a\b[^>]*aria-current="page"[^>]*>([^<]+)</a>', nav_html
        )
        assert current_links == ["All"]

    def test_filter_tabs_omit_aria_current_during_search(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"q": "item"}).text

        nav_match = re.search(
            r'<nav\b[^>]*class="reader-tabs"[^>]*>(.*?)</nav>',
            html,
            re.DOTALL,
        )
        assert nav_match is not None
        assert 'aria-current="page"' not in nav_match.group(1)

    def test_active_sidebar_links_set_aria_current_page(self, single_env):
        import re

        with database.get_db() as db:
            db.execute("INSERT INTO folders (id, name) VALUES (10, 'Tech')")
            db.execute(
                "INSERT INTO feeds (id, name, url, read_enabled, folder_id)"
                " VALUES (2, 'Folder Feed', 'https://example.com/folder-feed', 1, 10)"
            )
            db.execute(
                "INSERT INTO saved_searches (id, name, query)"
                " VALUES (20, 'My Search', 'item')"
            )

        with TestClient(app) as c:
            # Active saved search
            html = c.get("/reader", params={"saved": "20"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?saved=20[^"]*"[^>]*aria-current="page"',
                html,
            )

            # Active folder
            html = c.get("/reader", params={"folder": "10"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?folder=10(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

            # Active feed inside a folder
            html = c.get("/reader", params={"feed": "2"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?feed=2(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

            # Active uncategorized feed
            html = c.get("/reader", params={"feed": "1"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?feed=1(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

    def test_delivery_links_are_outside_summary_and_in_item_body(self, single_env):
        import re

        with database.get_db() as db:
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, enabled, one_shot)"
                " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 1, 0)"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status)"
                " VALUES (1, 'a', 'Item A', 'https://example.com/a', 'success')"
            )

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        summaries = re.findall(r"<summary\b[^>]*>(.*?)</summary>", html, re.DOTALL)
        assert summaries
        for summary in summaries:
            assert "<a " not in summary
        assert any("reader-badge-delivery" in s and "Echoed" in s for s in summaries)

        bodies = re.findall(
            r'<div class="reader-item-body">(.*?)</details>', html, re.DOTALL
        )
        assert any(
            'href="/history?feed=1&amp;item_id=a"' in b
            or 'href="/history?feed=1&item_id=a"' in b
            for b in bodies
        )

    def test_star_toggle_keeps_static_aria_label_with_dynamic_aria_pressed(
        self, single_env
    ):
        import pathlib
        import re

        with database.get_db() as db:
            db.execute("UPDATE feed_items SET starred = 1 WHERE item_id = 'b'")

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        star_buttons = re.findall(
            r'<button\b[^>]*class="[^"]*action-btn--star[^"]*"[^>]*>', html
        )
        assert len(star_buttons) == 2
        for btn in star_buttons:
            assert 'aria-label="Star"' in btn
            assert 'aria-label="Unstar"' not in btn
        assert any('aria-pressed="false"' in btn for btn in star_buttons)
        assert any('aria-pressed="true"' in btn for btn in star_buttons)

        app_js = (
            pathlib.Path(__file__).resolve().parent.parent
            / "static"
            / "js"
            / "app.js"
        ).read_text(encoding="utf-8")
        fn_match = re.search(
            r"function readerApplyStar\([^)]*\)\s*\{([^}]*)\}", app_js
        )
        assert fn_match is not None
        assert "aria-pressed" in fn_match.group(1)
        assert "aria-label" not in fn_match.group(1)


