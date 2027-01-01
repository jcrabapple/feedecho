"""Filtering post history by feed and destination (issue #16).

The page shows the newest 100 rows across everything, so "which items went to
this one feed / this one account" was unanswerable once a busy instance filled
that window. Filtering therefore happens in SQL, before the LIMIT.
"""

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from database import get_db, init_db


@pytest.fixture
def temp_db(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        monkeypatch.setattr("database.DB_PATH", db_path)
        init_db()
        yield db_path


@pytest.fixture
def client(temp_db, monkeypatch):
    import app as app_module

    # A FEEDECHO_AUTH_TOKEN in the ambient shell would 401 every request here.
    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    return TestClient(app_module.app)


def _seed(user_id: int = 1):
    """Two feeds crossed with two destinations of different types.

    feed 1 -> mastodon 1  ("Alpha to Mastodon")
    feed 2 -> mastodon 1  ("Beta to Mastodon")
    feed 1 -> bluesky 1   ("Alpha to Bluesky")

    Plus a feed with no history at all, which must not appear in the dropdown.
    """
    with get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
            ("Alpha Feed", "https://example.com/alpha.xml", user_id),
        )
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
            ("Beta Feed", "https://example.com/beta.xml", user_id),
        )
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
            ("Silent Feed", "https://example.com/silent.xml", user_id),
        )
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            ("Masto", "alice", "https://mastodon.example", "token", user_id),
        )
        db.execute(
            "INSERT INTO bluesky_accounts (name, handle, app_password, pds, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            ("Bsky", "alice.bsky.social", "pw", "https://bsky.social", user_id),
        )
        for feed_id, dest_type, dest_id in (
            (1, "mastodon", 1),
            (2, "mastodon", 1),
            (1, "bluesky", 1),
        ):
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, "
                "template, user_id) VALUES (?, ?, ?, ?, ?)",
                (feed_id, dest_type, dest_id, "{{ title }}", user_id),
            )
        for echo_id, title in (
            (1, "Alpha to Mastodon"),
            (2, "Beta to Mastodon"),
            (3, "Alpha to Bluesky"),
        ):
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, "
                "status) VALUES (?, ?, ?, ?, ?)",
                (echo_id, f"item-{echo_id}", title, f"https://example.com/{echo_id}", "success"),
            )


class TestUnfiltered:
    def test_all_rows_and_filter_bar(self, client, temp_db):
        _seed()
        body = client.get("/history").text
        assert "Alpha to Mastodon" in body
        assert "Beta to Mastodon" in body
        assert "Alpha to Bluesky" in body
        # The bar itself, with both dropdowns and their "all" defaults.
        assert 'id="history-feed"' in body
        assert 'id="history-account"' in body
        assert "All feeds" in body
        assert "All destinations" in body
        # Nothing to clear when nothing is filtered.
        assert 'class="filter-clear"' not in body

    def test_options_come_from_history_only(self, client, temp_db):
        _seed()
        body = client.get("/history").text
        assert 'value="1"' in body and "Alpha Feed" in body
        assert "Beta Feed" in body
        # A feed that never posted has nothing to filter and stays out.
        assert "Silent Feed" not in body

    def test_no_history_shows_plain_empty_state(self, client, temp_db):
        body = client.get("/history").text
        assert "No posts yet." in body
        assert 'id="history-feed"' not in body


class TestFeedFilter:
    def test_filters_by_feed(self, client, temp_db):
        _seed()
        body = client.get("/history?feed=1").text
        assert "Alpha to Mastodon" in body
        assert "Alpha to Bluesky" in body
        assert "Beta to Mastodon" not in body

    def test_selection_is_reflected(self, client, temp_db):
        _seed()
        body = client.get("/history?feed=2").text
        assert '<option value="2" selected>Beta Feed</option>' in body
        assert 'class="filter-clear"' in body


class TestDestinationFilter:
    def test_filters_by_destination(self, client, temp_db):
        _seed()
        body = client.get("/history?account=mastodon:1").text
        assert "Alpha to Mastodon" in body
        assert "Beta to Mastodon" in body
        assert "Alpha to Bluesky" not in body

    def test_destination_type_is_part_of_the_key(self, client, temp_db):
        """mastodon:1 and bluesky:1 are different destinations, same id."""
        _seed()
        body = client.get("/history?account=bluesky:1").text
        assert "Alpha to Bluesky" in body
        assert "Alpha to Mastodon" not in body

    def test_both_filters_combine(self, client, temp_db):
        _seed()
        body = client.get("/history?feed=1&account=mastodon:1").text
        assert "Alpha to Mastodon" in body
        assert "Alpha to Bluesky" not in body
        assert "Beta to Mastodon" not in body

    def test_disconnected_destination_still_listed(self, client, temp_db):
        """History outlives the account it was sent to (soft-delete rules).

        Its label has nothing left to join to, so it falls back to type + id
        rather than rendering a blank option nobody can pick.
        """
        _seed()
        with get_db() as db:
            db.execute("DELETE FROM bluesky_accounts WHERE id = 1")
        body = client.get("/history").text
        assert "bluesky #1 (removed)" in body
        assert "Alpha to Bluesky" in body
        filtered = client.get("/history?account=bluesky:1").text
        assert "Alpha to Bluesky" in filtered
        assert "Alpha to Mastodon" not in filtered


class TestFilterEdgeCases:
    @pytest.mark.parametrize(
        "query",
        [
            "feed=abc",
            "feed=",
            "feed=1;DROP TABLE posted_items",
            "feed=1 OR 1=1",
            # str.isdigit() is True for these but int() rejects them — the
            # first cut of this filter 500'd on both (caught in review).
            "feed=%C2%B2",
            "feed=%E2%91%A0",
            "account=mastodon:%C2%B2",
            "account=bogus:1",
            "account=mastodon:abc",
            "account=mastodon",
            "account=",
            "account=:",
        ],
    )
    def test_malformed_filters_are_ignored_not_errors(self, client, temp_db, query):
        _seed()
        resp = client.get(f"/history?{query}")
        assert resp.status_code == 200
        # Unfiltered view: every row still there, nothing to clear.
        assert "Alpha to Mastodon" in resp.text
        assert "Beta to Mastodon" in resp.text
        assert "Alpha to Bluesky" in resp.text
        assert 'class="filter-clear"' not in resp.text
        with get_db() as db:
            rows = db.execute("SELECT COUNT(*) as c FROM posted_items").fetchone()["c"]
        assert rows == 3

    def test_filter_with_no_matches(self, client, temp_db):
        _seed()
        body = client.get("/history?feed=1&account=bluesky:99").text
        assert "No posts match this filter." in body
        # The bar stays up so the filter can be changed or cleared.
        assert 'id="history-feed"' in body

    def test_other_users_history_is_not_reachable(self, client, temp_db):
        """Single mode is user 1; another tenant's rows must not leak.

        Both the rows and the dropdown options are scoped by echoes.user_id,
        so a guessed feed id cannot pull someone else's history into view.
        """
        _seed(user_id=1)
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Other Tenant Feed", "https://example.com/other.xml", 2),
            )
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id) "
                "VALUES (?, ?, ?, ?, ?)",
                ("Other", "bob", "https://other.example", "token", 2),
            )
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, "
                "template, user_id) VALUES (?, ?, ?, ?, ?)",
                (4, "mastodon", 2, "{{ title }}", 2),
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, "
                "status) VALUES (?, ?, ?, ?, ?)",
                (4, "item-other", "Other Tenant Post", "https://example.com/x", "success"),
            )
        unfiltered = client.get("/history").text
        assert "Other Tenant Post" not in unfiltered
        assert "Other Tenant Feed" not in unfiltered
        targeted = client.get("/history?feed=4&account=mastodon:2").text
        assert "Other Tenant Post" not in targeted


class TestHistoryQueryPlansAndDeduplication:
    """Verify dropdown EXISTS deduplication and deferred destination joins."""

    def test_dropdowns_dedupe_multiple_echoes_and_mask_webhooks(self, client, temp_db):
        """Multiple echoes sharing a feed/destination appear once; webhook tokens stay masked."""
        _seed(user_id=1)
        with get_db() as db:
            db.execute(
                "INSERT INTO webhook_accounts (name, url, user_id) VALUES (?, ?, ?)",
                ("Secret Hook", "https://hooks.example.com/notify?token=supersecret", 1),
            )
            # Second echo for feed 2 -> webhook 1, plus an unused echo with no posted_items.
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template, user_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (2, "webhook", 1, "{{ title }}", 1),
            )
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template, user_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (3, "mastodon", 1, "{{ title }}", 1),
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (4, "item-wh-1", "Webhook Delivery", "https://example.com/wh", "failed"),
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (4, "item-wh-2", "Webhook Delivery 2", "https://example.com/wh2", "gave_up"),
            )

        body = client.get("/history").text
        # Feed 1 and Feed 2 each appear once in the feed dropdown; Silent Feed (unused echo) stays out.
        assert body.count('<option value="1">Alpha Feed</option>') == 1
        assert body.count('<option value="2">Beta Feed</option>') == 1
        assert "Silent Feed" not in body
        # Mastodon 1 (shared by echoes 1 & 2) and Webhook 1 appear once each.
        assert body.count('value="mastodon:1"') == 1
        assert body.count('value="webhook:1"') == 1
        # Webhook path and query-string secret must be masked to origin only.
        assert "supersecret" not in body
        assert "/notify" not in body
        assert "https://hooks.example.com" in body

        # Failure triage view returns both failed and gave_up rows and still populates dropdowns.
        failed_body = client.get("/history?status=failed_all").text
        assert "Webhook Delivery" in failed_body
        assert "Webhook Delivery 2" in failed_body
        assert "Alpha to Mastodon" not in failed_body
        assert "Alpha Feed" in failed_body
        assert 'value="webhook:1"' in failed_body

    def test_sqlite_query_plans_avoid_full_history_join_fanout(self, temp_db):
        """EXPLAIN QUERY PLAN confirms EXISTS on idx_posted_items_echo and deferred page joins."""
        import app as app_module

        _seed(user_id=1)
        with get_db() as db:
            feed_plan = [
                dict(r)
                for r in db.execute(
                    f"EXPLAIN QUERY PLAN {app_module._HISTORY_FEED_OPTIONS_SQL}", (1,)
                ).fetchall()
            ]
            dest_plan = [
                dict(r)
                for r in db.execute(
                    f"EXPLAIN QUERY PLAN {app_module._HISTORY_DESTINATION_OPTIONS_SQL}", (1,)
                ).fetchall()
            ]
            main_desc_sql = app_module._history_posts_sql("e.user_id = ?")
            main_desc_plan = [
                dict(r)
                for r in db.execute(f"EXPLAIN QUERY PLAN {main_desc_sql}", (1, 51)).fetchall()
            ]
            main_asc_sql = app_module._history_posts_sql("e.user_id = ?", ascending=True)
            main_asc_plan = [
                dict(r)
                for r in db.execute(f"EXPLAIN QUERY PLAN {main_asc_sql}", (1, 51)).fetchall()
            ]

        feed_details = [r["detail"] for r in feed_plan]
        assert any("CORRELATED" in d for d in feed_details), feed_details
        assert any("idx_posted_items_echo" in d for d in feed_details), feed_details

        # destination_rows must deduplicate in active_dests using EXISTS before any LEFT-JOIN.
        dest_cte_ids = {
            r["id"] for r in dest_plan if "active_dests" in r["detail"]
        }
        assert dest_cte_ids, dest_plan
        dest_details = [r["detail"] for r in dest_plan]
        assert any("CORRELATED" in d for d in dest_details), dest_details
        assert any("idx_posted_items_echo" in d for d in dest_details), dest_details
        # No destination LEFT-JOIN may execute inside the active_dests CTE.
        for row in dest_plan:
            if row["parent"] in dest_cte_ids:
                assert "LEFT-JOIN" not in row["detail"], dest_plan

        # Main posts queries (DESC and ASC) must bound rows in `page` CTE via
        # idx_posted_items_posted_at_id before any destination LEFT-JOIN.
        for plan in (main_desc_plan, main_asc_plan):
            page_cte_ids = {r["id"] for r in plan if "page" in r["detail"]}
            assert page_cte_ids, plan
            page_children = [r["detail"] for r in plan if r["parent"] in page_cte_ids]
            assert any("idx_posted_items_posted_at_id" in d for d in page_children), plan
            assert all("LEFT-JOIN" not in d for d in page_children), plan
            outer_details = [r["detail"] for r in plan if r["parent"] == 0]
            assert sum("LEFT-JOIN" in d for d in outer_details) == 10, plan

    def test_rewritten_queries_translate_cleanly_for_postgres(self, monkeypatch):
        """All rewritten SQL statements use ? placeholders compatible with database.qmark."""
        import app as app_module
        import database

        monkeypatch.setattr(database, "dialect", lambda: "postgres")
        for sql, expected_placeholders in (
            (app_module._HISTORY_FEED_OPTIONS_SQL, 1),
            (app_module._HISTORY_DESTINATION_OPTIONS_SQL, 1),
            (app_module._history_posts_sql("e.user_id = ?"), 2),
            (app_module._history_posts_sql("e.user_id = ?", ascending=True), 2),
        ):
            translated = database.qmark(sql)
            assert "?" not in translated
            assert translated.count("%s") == expected_placeholders

