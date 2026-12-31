"""Regression tests for shared WCAG 2.2 Jinja2 accessibility macros.

Covers:
- templates/_a11y_macros.html (scrollable_table, sr_context, status_badge)
- Keyboard-focusable .data-table-wrapper regions across all table templates
- Row-specific accessible names on repeated actions and inline form inputs
- Semantic <thead>/<th scope="col"> and <th scope="row"> headers
- Status badges using .sr-only text instead of tooltips or roleless span[aria-label]
- CSS scoping (.data-table thead th, .data-table tbody th, .data-table-wrapper:focus-visible)
- Dynamic read/star toggle preservation of item titles in static/js/app.js
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
from app import app

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")

MACRO_IMPORT_TEMPLATES = [
    "admin.html",
    "feeds.html",
    "accounts.html",
    "echoes.html",
    "queue.html",
    "history.html",
    "dashboard.html",
    "reader.html",
    "reader_items.html",
]


class TestMacroLibraryAndStaticContracts:
    def test_macro_file_exists_and_defines_three_macros(self):
        macro_path = TEMPLATES_DIR / "_a11y_macros.html"
        assert macro_path.exists()
        content = macro_path.read_text(encoding="utf-8")
        assert "macro scrollable_table(label)" in content
        assert 'tabindex="0"' in content
        assert 'role="region"' in content
        assert 'aria-label="{{ label }}"' in content
        assert "macro sr_context(target)" in content
        assert '<span class="sr-only"> {{ target }}</span>' in content
        assert "macro status_badge(text," in content
        assert '<span class="sr-only">{{ text }}</span>' in content

    @pytest.mark.parametrize("template_name", MACRO_IMPORT_TEMPLATES)
    def test_affected_templates_import_a11y_macros(self, template_name):
        html = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
        assert '_a11y_macros.html' in html

    def test_no_bare_data_table_wrapper_divs_remain_in_templates(self):
        for tpl in sorted(TEMPLATES_DIR.glob("*.html")):
            if tpl.name == "_a11y_macros.html":
                continue
            content = tpl.read_text(encoding="utf-8")
            assert 'class="data-table-wrapper"' not in content, (
                f"{tpl.name} still contains a bare .data-table-wrapper div instead of scrollable_table()"
            )

    def test_no_roleless_span_aria_label_in_reader_or_feeds(self):
        for name in ("feeds.html", "reader.html", "reader_items.html"):
            content = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
            spans = re.findall(r"<span\b[^>]*>", content)
            for span in spans:
                if "aria-label=" in span:
                    assert "role=" in span, f"Roleless span with aria-label in {name}: {span}"

    def test_reader_trigram_is_aria_hidden(self):
        reader_html = (TEMPLATES_DIR / "reader.html").read_text(encoding="utf-8")
        assert '<span aria-hidden="true">☰</span> Feeds' in reader_html

    def test_privacy_table_uses_th_scope_row_for_all_10_categories(self):
        privacy_html = (TEMPLATES_DIR / "privacy.html").read_text(encoding="utf-8")
        row_headers = re.findall(r'<th\s+scope="row"\s+data-label="Data">', privacy_html)
        assert len(row_headers) == 10
        assert '<td data-label="Data">' not in privacy_html

    def test_reference_tables_have_thead_and_th_scope_col(self):
        reader_html = (TEMPLATES_DIR / "reader.html").read_text(encoding="utf-8")
        assert '<th scope="col">Shortcut</th><th scope="col">Action</th>' in reader_html
        assert '<th scope="col">Operator</th><th scope="col">Description</th>' in reader_html

        echoes_html = (TEMPLATES_DIR / "echoes.html").read_text(encoding="utf-8")
        assert '<th scope="col">Variable</th>' in echoes_html
        assert '<th scope="col">Description</th>' in echoes_html

    def test_css_scopes_column_headers_and_styles_tbody_th_and_wrapper_focus(self):
        assert ".data-table-wrapper:focus-visible" in STYLE_CSS
        assert ".data-table thead th {" in STYLE_CSS
        assert not re.search(r"(?m)^\.data-table th\s*\{", STYLE_CSS)
        assert ".data-table tbody th" in STYLE_CSS
        assert ".data-table tbody th::before" in STYLE_CSS
        assert ".data-table tbody:last-child tr:last-child th" in STYLE_CSS

    def test_js_preserves_item_title_on_read_and_star_toggles(self):
        assert "function readerSetReadButtonLabel(btn, isRead)" in APP_JS
        assert "btn.querySelector('.reader-read-label')" in APP_JS
        assert "readerSetReadButtonLabel(btn, data.is_read)" in APP_JS
        assert "readerSetReadButtonLabel(btn, true)" in APP_JS


class TestRenderedPagesAccessibility:
    def test_feeds_accounts_echoes_queue_history_dashboard_render_macros(self, db_tmp, monkeypatch):
        import scheduler

        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
        with database.get_db() as db:
            db.execute("INSERT INTO folders (user_id, name) VALUES (1, 'Tech News')")
            folder_id = db.execute("SELECT id FROM folders LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO feeds (user_id, name, url, poll_interval, folder_id, read_enabled, last_error, consecutive_errors) "
                "VALUES (1, 'Hacker News', 'https://news.example.invalid/rss', 15, ?, 1, 'HTTP 503', 2)",
                (folder_id,),
            )
            feed_id = db.execute("SELECT id FROM feeds LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO accounts (user_id, name, username, instance, access_token) "
                "VALUES (1, 'Main Mastodon', 'alice', 'https://mastodon.example.invalid', 'tok')"
            )
            acct_id = db.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO echoes (user_id, feed_id, destination_id, destination_type, template, enabled) "
                "VALUES (1, ?, ?, 'mastodon', '{{ title }} {{ link }}', 1)",
                (feed_id, acct_id),
            )
            echo_id = db.execute("SELECT id FROM echoes LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, post_url, status, error_message) "
                "VALUES (?, 'item-1', 'SQLite 4 Released', 'https://example.invalid/sqlite', 'https://mastodon.example.invalid/@alice/1', 'failed', 'timeout')",
                (echo_id,),
            )
            db.execute(
                "INSERT INTO queued_posts (user_id, echo_id, feed_id, item_id, destination_type, destination_id, content, status, scheduled_at) "
                "VALUES (1, ?, ?, 'item-1', 'mastodon', ?, 'Queued post about SQLite', 'queued', '2099-12-31 12:00:00')",
                (echo_id, feed_id, acct_id),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, link, summary, starred, is_read) "
                "VALUES (?, 'item-1', 'SQLite 4 Released', 'https://example.invalid/sqlite', 'Summary', 1, 0)",
                (feed_id,),
            )

        with TestClient(app) as client:
            # Feeds page
            feeds_html = client.get("/feeds").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Feeds">' in feeds_html
            assert 'Edit<span class="sr-only"> Hacker News</span>' in feeds_html
            assert 'Test<span class="sr-only"> Hacker News</span>' in feeds_html
            assert 'Fetch<span class="sr-only"> Hacker News</span>' in feeds_html
            assert 'Pause<span class="sr-only"> Hacker News</span>' in feeds_html
            assert '<span>Read</span><span class="sr-only"> Hacker News</span>' in feeds_html
            assert 'Delete<span class="sr-only"> Hacker News</span>' in feeds_html
            assert 'Rename<span class="sr-only"> folder Tech News</span>' in feeds_html
            assert 'Delete<span class="sr-only"> folder Tech News</span>' in feeds_html

            # Accounts page
            accounts_html = client.get("/accounts").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Connected destinations">' in accounts_html
            assert 'Test<span class="sr-only"> Main Mastodon</span>' in accounts_html
            assert 'Delete<span class="sr-only"> Main Mastodon</span>' in accounts_html

            # Echoes page
            echoes_html = client.get("/echoes").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Echoes">' in echoes_html
            assert 'Edit<span class="sr-only"> Hacker News to @alice@mastodon.example.invalid</span>' in echoes_html
            assert 'Disable<span class="sr-only"> Hacker News to @alice@mastodon.example.invalid</span>' in echoes_html
            assert 'Delete<span class="sr-only"> Hacker News to @alice@mastodon.example.invalid</span>' in echoes_html

            # Queue page
            queue_html = client.get("/queue").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Curation queue">' in queue_html
            assert 'Post now<span class="sr-only">' in queue_html
            assert 'aria-label="Move earlier:' in queue_html
            assert 'aria-label="Move later:' in queue_html
            assert 'Remove<span class="sr-only">' in queue_html

            # History page
            history_html = client.get("/history").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Post history">' in history_html
            assert 'view post<span class="sr-only"> for SQLite 4 Released</span>' in history_html
            assert 'Retry<span class="sr-only"> SQLite 4 Released</span>' in history_html
            assert 'Give up<span class="sr-only"> SQLite 4 Released</span>' in history_html

            # Dashboard page
            dash_html = client.get("/").text
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Active echoes">' in dash_html
            assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Recent posts">' in dash_html
            assert 'view post<span class="sr-only"> for SQLite 4 Released</span>' in dash_html

            # Reader page (starred view)
            reader_html = client.get("/reader", params={"view": "starred"}).text
            assert '<span aria-hidden="true">☰</span> Feeds' in reader_html
            assert 'aria-label="Mark folder Tech News read"' in reader_html
            assert ">Export JSON</a>" in reader_html
            assert '<span class="reader-feed-error" title="Fetch error: HTTP 503">' in reader_html
            assert '<span class="sr-only">Fetch error: HTTP 503</span>' in reader_html
            assert '<span class="reader-feed-echo" title="1 active echo">' in reader_html
            assert '<span class="sr-only">1 active echo</span>' in reader_html
            assert '<span class="reader-item-title-star">' in reader_html
            assert '<span class="sr-only">Starred</span>' in reader_html
            assert 'Open original<span class="sr-only"> SQLite 4 Released</span>' in reader_html
            assert '<span class="reader-read-label">Mark read</span><span class="sr-only"> SQLite 4 Released</span>' in reader_html
            assert 'aria-label="Star SQLite 4 Released"' in reader_html
            assert 'Mute…<span class="sr-only"> SQLite 4 Released</span>' in reader_html
            assert 'New echo rule<span class="sr-only"> for SQLite 4 Released</span>' in reader_html

    def test_admin_page_renders_table_headers_and_contextual_actions(self, monkeypatch, tmp_path):
        import auth
        import security
        import settings

        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "admin_a11y.db")
        database.init_db()
        auth._login_attempts.clear()
        auth._register_attempts.clear()

        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin)"
                " VALUES (10, 'admin@example.com', '', 1)"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin)"
                " VALUES (11, 'user@example.com', '', 0)"
            )
            db.execute(
                "INSERT INTO invite_codes (code, created_by)"
                " VALUES ('INVITE-123', 10)"
            )

        client = TestClient(app)
        client.cookies.set("feedecho_session", security.sign_session(10, "admin@example.com"))
        with client:
            resp = client.get("/admin")
            privacy_resp = client.get("/privacy")
        assert resp.status_code == 200
        assert privacy_resp.status_code == 200
        assert '<th scope="row" data-label="Data">Email address</th>' in privacy_resp.text
        html = resp.text

        assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Users">' in html
        assert '<div class="data-table-wrapper" tabindex="0" role="region" aria-label="Invite codes">' in html
        assert '<th scope="row" data-label="Email">' in html
        assert '<span class="sr-only">Usage for user@example.com: </span>' in html
        assert '<label class="sr-only" for="plan-11">Plan for user@example.com</label>' in html
        assert '<label class="admin-inline-label" for="delete-11">Confirm<span class="sr-only"> deleting user@example.com by typing DELETE</span></label>' in html
        assert 'Suspend<span class="sr-only"> user@example.com</span>' in html
        assert 'Make admin<span class="sr-only"> user@example.com</span>' in html
        assert 'Set plan<span class="sr-only"> for user@example.com</span>' in html
        assert 'Delete<span class="sr-only"> user@example.com</span>' in html
        assert '<th scope="row" data-label="Code"><code>INVITE-123</code></th>' in html
        assert 'Revoke<span class="sr-only"> invite code INVITE-123</span>' in html

