"""Tests for manual retry scheduling, combined history failure filter,
and editing failed posts in the Curation Queue.
"""

from datetime import datetime, timezone
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
import scheduler
from database import get_db, init_db


@pytest.fixture
def env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        monkeypatch.setattr(database, "DB_PATH", db_path)
        init_db()
        monkeypatch.setattr(scheduler, "get_db", database.get_db)

        import app as app_module

        monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(app_module.settings, "MULTI", False)
        client = TestClient(app_module.app)
        yield client, app_module


def _seed_feed_echo_and_posts(
    *,
    etag: str | None = None,
    last_item_id: str | None = "item-2",
):
    with get_db() as db:
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token)"
            " VALUES (1, 'Masto', 'alice', 'https://mastodon.example', 'tok')"
        )
        db.execute(
            "INSERT INTO feeds (id, name, url, etag, last_item_id)"
            " VALUES (1, 'Tech Blog', 'https://example.com/feed.xml', ?, ?)",
            (etag, last_item_id),
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, enabled)"
            " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 1)"
        )


class TestManualRetryAndQuietFeeds:
    def test_manual_retry_sets_utc_next_retry_at_and_delivers_on_quiet_feed(self, env, monkeypatch):
        """POST /api/history/{id}/retry sets non-null UTC next_retry_at and
        triggers check_feed -> _retry_due_failures even when no new items exist."""
        client, _ = env
        _seed_feed_echo_and_posts(last_item_id="item-1")
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, item_url,"
                " status, attempt_count, error_message, next_retry_at)"
                " VALUES (1, 1, 'item-1', 'Broken Post', 'https://example.com/1',"
                " 'gave_up', 5, 'HTTP 503 upstream timeout', NULL)"
            )

        delivered = []
        monkeypatch.setattr(
            scheduler,
            "fetch_feed",
            lambda url, **kw: {
                "items": [
                    {
                        "id": "item-1",
                        "title": "Broken Post",
                        "link": "https://example.com/1",
                        "summary": "",
                    }
                ]
            },
        )

        def fake_post_status(**kw):
            delivered.append(kw["content"])
            return {"id": "p-1", "url": "https://mastodon.example/@alice/1"}

        monkeypatch.setattr(scheduler, "post_status", fake_post_status)

        resp = client.post("/api/history/1/retry")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "immediate retry" in data["message"].lower()
        assert delivered == ["Broken Post"]

        with get_db() as db:
            row = db.execute("SELECT status, error_message FROM posted_items WHERE id = 1").fetchone()
        assert row["status"] == "success"
        assert row["error_message"] is None

    def test_manual_retry_sets_non_null_utc_timestamp_before_background_run(self, env, monkeypatch):
        client, app_module = env
        _seed_feed_echo_and_posts(last_item_id="item-1")
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, next_retry_at)"
                " VALUES (1, 1, 'item-1', 'T', 'failed', 3, '2099-01-01 00:00:00')"
            )

        observed = []

        def fake_check_feed(feed_id):
            with get_db() as db:
                row = db.execute(
                    "SELECT status, attempt_count, next_retry_at, error_message FROM posted_items WHERE id = 1"
                ).fetchone()
            observed.append((feed_id, dict(row)))

        monkeypatch.setattr(app_module, "check_feed", fake_check_feed)

        before = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        resp = client.post("/api/history/1/retry")
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        assert resp.status_code == 200
        assert len(observed) == 1
        feed_id, row = observed[0]
        assert feed_id == 1
        assert row["status"] == "failed"
        assert row["attempt_count"] == 0
        assert row["error_message"] is None
        assert row["next_retry_at"] is not None
        assert before <= str(row["next_retry_at"]) <= after

    def test_check_feed_runs_retry_sweep_on_http_304(self, env, monkeypatch):
        """A feed returning HTTP 304 (not_modified) must still run _retry_due_failures."""
        _seed_feed_echo_and_posts(etag='"v1"', last_item_id="item-1")
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, next_retry_at)"
                " VALUES (1, 1, 'item-1', 'Retry Me', 'failed', 1, '2000-01-01 00:00:00')"
            )

        fetch_calls = []

        def fake_fetch(url, **kw):
            fetch_calls.append(kw)
            if kw.get("etag"):
                return {"not_modified": True, "items": [], "etag": '"v1"'}
            return {
                "items": [
                    {"id": "item-1", "title": "Retry Me", "link": "https://example.com/1", "summary": ""}
                ]
            }

        delivered = []
        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch)
        monkeypatch.setattr(
            scheduler,
            "post_status",
            lambda **kw: delivered.append(kw["content"]) or {"id": "p-304"},
        )

        scheduler.check_feed(1)

        assert len(fetch_calls) == 2
        assert fetch_calls[0].get("etag") == '"v1"'
        assert fetch_calls[1] == {}  # unconditional retry sweep fetch
        assert delivered == ["Retry Me"]
        with get_db() as db:
            row = db.execute("SELECT status FROM posted_items WHERE id = 1").fetchone()
            feed = db.execute("SELECT last_item_id FROM feeds WHERE id = 1").fetchone()
        assert row["status"] == "success"
        assert feed["last_item_id"] == "item-1"

    def test_check_feed_runs_retry_sweep_when_no_new_items_without_refetch(self, env, monkeypatch):
        """When feed returns 200 with zero new items, _retry_due_failures reuses fetched items."""
        _seed_feed_echo_and_posts(last_item_id="item-2")
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, next_retry_at)"
                " VALUES (1, 1, 'item-1', 'Older Failed', 'failed', 1, '2000-01-01 00:00:00')"
            )

        fetch_count = 0

        def fake_fetch(url, **kw):
            nonlocal fetch_count
            fetch_count += 1
            return {
                "items": [
                    {"id": "item-2", "title": "Latest", "link": "https://example.com/2", "summary": ""},
                    {"id": "item-1", "title": "Older Failed", "link": "https://example.com/1", "summary": ""},
                ]
            }

        delivered = []
        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch)
        monkeypatch.setattr(
            scheduler,
            "post_status",
            lambda **kw: delivered.append(kw["content"]) or {"id": "p-old"},
        )

        scheduler.check_feed(1)

        assert fetch_count == 1, "should reuse already-fetched items without double-fetching"
        assert delivered == ["Older Failed"]
        with get_db() as db:
            row = db.execute("SELECT status FROM posted_items WHERE id = 1").fetchone()
            feed = db.execute("SELECT last_item_id FROM feeds WHERE id = 1").fetchone()
        assert row["status"] == "success"
        assert feed["last_item_id"] == "item-2"


class TestDashboardAndHistoryFailureFilter:
    def test_dashboard_failed_card_links_to_failed_all_and_history_matches_count(self, env):
        client, _ = env
        _seed_feed_echo_and_posts()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message)"
                " VALUES (1, 'i-fail', 'Failed Item', 'failed', 'HTTP 503')"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message)"
                " VALUES (1, 'i-giveup', 'Gave Up Item', 'gave_up', 'Max retries')"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status)"
                " VALUES (1, 'i-ok', 'Delivered Item', 'success')"
            )

        dash = client.get("/")
        assert dash.status_code == 200
        assert 'href="/history?status=failed_all"' in dash.text

        all_failed = client.get("/history?status=failed_all")
        assert all_failed.status_code == 200
        assert "Failed Item" in all_failed.text
        assert "Gave Up Item" in all_failed.text
        assert "Delivered Item" not in all_failed.text
        assert '<option value="failed_all" selected>All failed</option>' in all_failed.text
        # Individual filter options are preserved alongside All failed
        assert '<option value="failed">Failed</option>' in all_failed.text
        assert '<option value="gave_up">Gave up</option>' in all_failed.text

        only_failed = client.get("/history?status=failed")
        assert "Failed Item" in only_failed.text
        assert "Gave Up Item" not in only_failed.text

        only_gave_up = client.get("/history?status=gave_up")
        assert "Gave Up Item" in only_gave_up.text
        assert "Failed Item" not in only_gave_up.text


class TestQueueEditFailedPost:
    def _seed_failed_queue_post(self):
        with get_db() as db:
            db.execute(
                "INSERT INTO accounts (id, name, username, instance, access_token)"
                " VALUES (1, 'Masto', 'alice', 'https://mastodon.example', 'tok')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, read_enabled)"
                " VALUES (1, 'Design Weekly', 'https://example.com/design.xml', 1)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, enabled)"
                " VALUES (10, 1, 'mastodon', 1, '{{ title }}', 0)"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message)"
                " VALUES (10, 'q-item-1', 'Too long', 'failed', 'Post exceeds 300 grapheme limit')"
            )
            db.execute(
                """INSERT INTO queued_posts (
                       id, user_id, item_id, feed_id, destination_type, destination_id,
                       content, scheduled_at, status, attempt_count, error_message, echo_id
                   ) VALUES (
                       42, 1, 'q-item-1', 1, 'mastodon', 1,
                       'Way too long post body...', '2026-10-01 12:00:00',
                       'failed', 3, 'Post exceeds 300 grapheme limit', 10
                   )"""
            )

    def test_queue_page_renders_edit_retry_remove_for_failed_row(self, env):
        client, _ = env
        self._seed_failed_queue_post()

        resp = client.get("/queue")
        assert resp.status_code == 200
        assert "openQueueEdit(42, this)" in resp.text
        assert "/api/queue/42/retry" in resp.text
        assert "/api/queue/42/cancel" in resp.text
        assert 'data-error="Post exceeds 300 grapheme limit"' in resp.text
        assert 'id="queue-edit-save-retry"' in resp.text
        assert "Save and Retry" in resp.text

    def test_edit_failed_post_saves_without_retry(self, env):
        client, _ = env
        self._seed_failed_queue_post()

        resp = client.post(
            "/api/queue/42/edit",
            data={
                "content": "Shortened post body",
                "scheduled_at": "2026-10-02 15:30:00",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        with get_db() as db:
            row = db.execute(
                "SELECT content, scheduled_at, status, attempt_count, error_message"
                " FROM queued_posts WHERE id = 42"
            ).fetchone()
        assert row["content"] == "Shortened post body"
        assert database.timestamp_str(row["scheduled_at"]) == "2026-10-02 15:30:00"
        assert row["status"] == "failed"
        assert row["attempt_count"] == 3

    def test_edit_failed_post_save_and_retry_resets_status_and_clears_stale_posted_items(self, env):
        client, _ = env
        self._seed_failed_queue_post()

        resp = client.post(
            "/api/queue/42/edit",
            data={
                "content": "Shortened and fixed post body",
                "scheduled_at": "2026-10-02 16:00:00",
                "retry": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        with get_db() as db:
            row = db.execute(
                "SELECT content, scheduled_at, status, attempt_count, error_message"
                " FROM queued_posts WHERE id = 42"
            ).fetchone()
            stale = db.execute(
                "SELECT COUNT(*) AS c FROM posted_items WHERE echo_id = 10"
            ).fetchone()["c"]
        assert row["content"] == "Shortened and fixed post body"
        assert database.timestamp_str(row["scheduled_at"]) == "2026-10-02 16:00:00"
        assert row["status"] == "queued"
        assert row["attempt_count"] == 0
        assert row["error_message"] is None
        assert stale == 0
