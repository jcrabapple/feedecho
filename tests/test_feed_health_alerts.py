"""Tests for immediate permanent-auth alerts, feed fetch backoff, feed health
alert/recovery emails, and inline health banners across Feeds, Dashboard, and Reader.
"""

import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def env(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(path)

    import database

    monkeypatch.setattr(database, "DB_PATH", database.Path(path))
    database.init_db()

    import notify
    import scheduler
    import app as app_mod

    monkeypatch.setattr(scheduler, "get_db", database.get_db)
    monkeypatch.setattr(notify, "get_db", database.get_db)
    monkeypatch.setattr(app_mod, "get_db", database.get_db)

    yield database, scheduler, notify, app_mod

    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(path + suffix)
        except OSError:
            pass


def _configure_smtp(database, notify, monkeypatch, threshold=3, email="ops@example.com"):
    sent = []
    monkeypatch.setattr(notify, "send_email", lambda **kw: sent.append(kw))
    monkeypatch.setattr(
        notify, "get_smtp_settings", lambda user_id=1: {"host": "smtp.example.com", "port": 587}
    )
    with database.get_db() as db:
        db.execute(
            "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'notify_failure_threshold', ?)",
            (str(threshold),),
        )
        db.execute(
            "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'notify_email', ?)",
            (email,),
        )
    return sent


def _seed_feed_and_echo(database, name="IndieWeb Weekly", url="https://indieweb.example/feed.xml", poll_interval=15):
    with database.get_db() as db:
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token) VALUES (?, ?, ?, ?)",
            ("main", "user", "https://mastodon.social", "tok"),
        )
        db.execute(
            "INSERT INTO feeds (name, url, poll_interval, read_enabled) VALUES (?, ?, ?, 1)",
            (name, url, poll_interval),
        )
        db.execute(
            """INSERT INTO echoes (feed_id, destination_type, destination_id, template,
                                   visibility, filter_keywords, filter_mode, enabled)
               VALUES (1, 'mastodon', 1, '{{ title }}', 'public', '', 'exclude', 1)"""
        )
        echo = db.execute("SELECT * FROM echoes WHERE id = 1").fetchone()
    return echo


class TestPermanentAuthAlerts:
    def test_permanent_failure_sends_immediate_alert_on_first_gave_up(self, env, monkeypatch):
        database, scheduler, notify, _ = env
        _seed_feed_and_echo(database)
        sent = _configure_smtp(database, notify, monkeypatch, threshold=3)

        with database.get_db() as db:
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, claim_token)
                   VALUES (1, 'item-1', 'Title', 'https://example.com/1', 'pending', 1, 'tok-1')"""
            )
            posted_id = db.execute("SELECT id FROM posted_items WHERE item_id = 'item-1'").fetchone()["id"]

        gave_up = scheduler._fail_post(
            posted_id,
            "tok-1",
            1,
            "HTTP 401 Unauthorized: expired Mastodon token",
            permanent=True,
        )
        assert gave_up is True
        assert len(sent) == 1, "permanent failure must send an immediate alert email"
        assert "failing" in sent[0]["subject"]
        assert "HTTP 401 Unauthorized" in sent[0]["body"]
        assert "Accounts" in sent[0]["body"]

        # A second permanent failure must not spam duplicate emails while alerted.
        with database.get_db() as db:
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, claim_token)
                   VALUES (1, 'item-2', 'Title 2', 'https://example.com/2', 'pending', 1, 'tok-2')"""
            )
            posted_id2 = db.execute("SELECT id FROM posted_items WHERE item_id = 'item-2'").fetchone()["id"]

        scheduler._fail_post(posted_id2, "tok-2", 1, "HTTP 401 Unauthorized", permanent=True)
        assert len(sent) == 1, "must not send duplicate alert before recovery"

    def test_permanent_failure_respects_threshold_zero(self, env, monkeypatch):
        database, scheduler, notify, _ = env
        _seed_feed_and_echo(database)
        sent = _configure_smtp(database, notify, monkeypatch, threshold=0)

        with database.get_db() as db:
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, claim_token)
                   VALUES (1, 'item-1', 'Title', 'https://example.com/1', 'pending', 1, 'tok-1')"""
            )
            posted_id = db.execute("SELECT id FROM posted_items WHERE item_id = 'item-1'").fetchone()["id"]

        scheduler._fail_post(posted_id, "tok-1", 1, "HTTP 401 Unauthorized", permanent=True)
        assert sent == [], "threshold=0 must disable permanent alerts too"

    def test_consecutive_failures_counts_gave_up_rows(self, env, monkeypatch):
        database, scheduler, notify, _ = env
        _seed_feed_and_echo(database)
        sent = _configure_smtp(database, notify, monkeypatch, threshold=2)

        with database.get_db() as db:
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'retry_max_attempts', '2')"
            )
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, claim_token)
                   VALUES (1, 'item-1', 'Title', 'https://example.com/1', 'pending', 2, 'tok-1')"""
            )
            posted_id = db.execute("SELECT id FROM posted_items WHERE item_id = 'item-1'").fetchone()["id"]

        # Exhausted retries transitions directly to gave_up; _consecutive_failures must count it.
        gave_up = scheduler._fail_post(posted_id, "tok-1", 1, "Connection timeout", permanent=False)
        assert gave_up is True
        assert notify._consecutive_failures(1) == 2
        assert len(sent) == 1


class TestFeedBackoffAndAlerts:
    def test_fetch_errors_increment_backoff_alert_and_recover(self, env, monkeypatch):
        database, scheduler, notify, _ = env
        _seed_feed_and_echo(database, poll_interval=15)
        sent = _configure_smtp(database, notify, monkeypatch, threshold=2)

        fetch_calls = []

        def failing_fetch(url, **kw):
            fetch_calls.append(url)
            raise RuntimeError("HTTP 503 Service Unavailable from https://user:secret@indieweb.example/feed.xml")

        monkeypatch.setattr(scheduler, "fetch_feed", failing_fetch)

        # 1st failure: consecutive_errors=1, next_check_after set ~15m out, below threshold -> no email
        scheduler.check_feed(1)
        assert len(fetch_calls) == 1
        assert sent == []
        with database.get_db() as db:
            row = db.execute("SELECT * FROM feeds WHERE id = 1").fetchone()
        assert row["consecutive_errors"] == 1
        assert row["next_check_after"] is not None
        assert row["last_error_at"] is not None
        assert "user:secret" not in row["last_error"]
        assert "https://***@indieweb.example/feed.xml" in row["last_error"]
        first_backoff = database.as_utc_naive(row["next_check_after"])

        # Immediate scheduled check_feed and check_all_feeds must skip during backoff
        scheduler.check_feed(1)
        scheduler.check_all_feeds()
        assert len(fetch_calls) == 1, "scheduled checks must skip during backoff"

        # Simulate backoff elapsed -> 2nd failure hits threshold=2 -> sends 1 alert email, backoff doubles (~30m)
        with database.get_db() as db:
            db.execute("UPDATE feeds SET next_check_after = '2000-01-01 00:00:00' WHERE id = 1")
        scheduler.check_feed(1)
        assert len(fetch_calls) == 2
        assert len(sent) == 1
        assert "failing to fetch" in sent[0]["subject"]
        assert "IndieWeb Weekly" in sent[0]["subject"]
        assert "user:secret" not in sent[0]["body"]

        with database.get_db() as db:
            row = db.execute("SELECT * FROM feeds WHERE id = 1").fetchone()
        assert row["consecutive_errors"] == 2
        second_backoff = database.as_utc_naive(row["next_check_after"])
        assert second_backoff > first_backoff

        # 3rd failure (via force=True): already alerted -> no duplicate email
        scheduler.check_feed(1, force=True)
        assert len(fetch_calls) == 3
        assert len(sent) == 1, "no repeat alert while outage continues"

        # Recovery (via force=True bypassing backoff): clears error state and sends 1 recovery email
        monkeypatch.setattr(scheduler, "fetch_feed", lambda url, **kw: {"items": []})
        scheduler.check_feed(1, force=True)
        with database.get_db() as db:
            row = db.execute("SELECT * FROM feeds WHERE id = 1").fetchone()
        assert row["last_error"] is None
        assert row["consecutive_errors"] == 0
        assert row["next_check_after"] is None
        assert row["last_error_at"] is None
        assert len(sent) == 2
        assert "recovered" in sent[1]["subject"]

        # Subsequent healthy fetch must not send another recovery email
        scheduler.check_feed(1, force=True)
        assert len(sent) == 2

    def test_backoff_caps_at_24_hours(self, env):
        _, scheduler, _, _ = env
        ts = scheduler._feed_backoff_until(60, 20)
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        delta_minutes = (dt - datetime.now(timezone.utc)).total_seconds() / 60.0
        assert 23 * 60 <= delta_minutes <= 24 * 60 + 1

    def test_manual_fetch_endpoint_bypasses_backoff(self, env, monkeypatch):
        database, scheduler, _, app_mod = env
        _seed_feed_and_echo(database)
        with database.get_db() as db:
            db.execute(
                """UPDATE feeds
                      SET last_error = 'HTTP 503',
                          consecutive_errors = 3,
                          next_check_after = '2999-01-01 00:00:00'
                    WHERE id = 1"""
            )
        monkeypatch.setattr(scheduler, "fetch_feed", lambda url, **kw: {"items": []})

        client = TestClient(app_mod.app)
        resp = client.post("/api/feeds/1/fetch")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

        with database.get_db() as db:
            row = db.execute("SELECT last_error, consecutive_errors, next_check_after FROM feeds WHERE id = 1").fetchone()
        assert row["last_error"] is None
        assert row["consecutive_errors"] == 0
        assert row["next_check_after"] is None


class TestHealthBannersUI:
    def test_feeds_dashboard_and_reader_render_accessible_health_ui(self, env):
        database, _, _, app_mod = env
        future_ts = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        with database.get_db() as db:
            db.execute(
                """INSERT INTO feeds (name, url, poll_interval, read_enabled, last_error,
                                      consecutive_errors, next_check_after, last_error_at)
                   VALUES ('IndieWeb Weekly', 'https://indieweb.example/feed.xml', 15, 1,
                           'HTTP 503 Service Unavailable', 4, ?, '2026-12-27 10:00:00')""",
                (future_ts,),
            )
            db.execute(
                """INSERT INTO feeds (name, url, poll_interval, read_enabled)
                   VALUES ('Tech Changelog', 'https://changelog.example/atom.xml', 15, 1)"""
            )
            db.execute(
                "INSERT OR REPLACE INTO settings (user_id, key, value) VALUES (1, 'notify_alerted_feed_1', '2026-12-27 10:00:00')"
            )

        client = TestClient(app_mod.app)

        # /feeds shows health summary banner, filter links, accessible toggle button, and inline error row
        feeds_html = client.get("/feeds").text
        assert "1 feed needs attention" in feeds_html
        assert "Alert email sent." in feeds_html
        assert 'href="/feeds?health=error"' in feeds_html
        assert "All feeds (2)" in feeds_html
        assert "Needs attention (1)" in feeds_html
        assert "Fetch error (4)" in feeds_html
        assert "HTTP 503 Service Unavailable" in feeds_html
        assert "4 consecutive failures" in feeds_html
        assert "Alert emailed" in feeds_html
        assert "Retry now" in feeds_html
        assert "Edit URL" in feeds_html
        assert "Tech Changelog" in feeds_html

        # /feeds?health=error filters to failing feeds only
        filtered_html = client.get("/feeds?health=error").text
        assert "IndieWeb Weekly" in filtered_html
        assert "Tech Changelog" not in filtered_html

        # / (Dashboard) shows Failing Feeds warning stat card and banner linking to /feeds?health=error
        dash_html = client.get("/").text
        assert "Failing Feeds" in dash_html
        assert 'href="/feeds?health=error"' in dash_html
        assert "1 feed failing to fetch." in dash_html

        # /reader?feed=1 shows accessible sidebar label (via sr-only status_badge) and inline error notice bar
        reader_html = client.get("/reader?feed=1").text
        assert '<span class="sr-only">Fetch error: HTTP 503 Service Unavailable</span>' in reader_html
        assert 'title="Last fetch failed:' not in reader_html
        assert "IndieWeb Weekly is failing to fetch:" in reader_html
        assert 'href="/feeds?health=error"' in reader_html


class TestAlertLifecycleEdgeCases:
    def test_record_feed_failure_falls_back_to_feeds_row_when_count_omitted(
        self, env, monkeypatch
    ):
        database, _, notify, _ = env
        _seed_feed_and_echo(database)
        sent = _configure_smtp(database, notify, monkeypatch, threshold=3)

        # Below threshold in feeds table -> no alert
        with database.get_db() as db:
            db.execute(
                "UPDATE feeds SET consecutive_errors = 2, last_error = 'HTTP 502' WHERE id = 1"
            )
        notify.record_feed_failure(1)
        assert sent == []

        # At threshold in feeds table -> reads consecutive_errors and sanitizes last_error
        with database.get_db() as db:
            db.execute(
                """UPDATE feeds
                      SET consecutive_errors = 3,
                          last_error = 'HTTP 503 from https://user:secret@indieweb.example/feed.xml'
                    WHERE id = 1"""
            )
        notify.record_feed_failure(1)
        assert len(sent) == 1
        assert "3 consecutive checks" in sent[0]["body"]
        assert "user:secret" not in sent[0]["body"]
        assert "https://***@indieweb.example/feed.xml" in sent[0]["body"]
        assert 1 in notify.alerted_feed_ids(1)

    def test_recovery_clears_alert_state_even_when_smtp_unconfigured(
        self, env, monkeypatch
    ):
        database, _, notify, _ = env
        _seed_feed_and_echo(database)
        sent = []
        monkeypatch.setattr(notify, "send_email", lambda **kw: sent.append(kw))
        monkeypatch.setattr(notify, "get_smtp_settings", lambda user_id=1: None)

        with database.get_db() as db:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_alerted_echo_1', '2026-12-27 10:00:00')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'notify_alerted_feed_1', '2026-12-27 10:00:00')"
            )

        notify.record_success(1)
        notify.record_feed_success(1)

        assert sent == []
        with database.get_db() as db:
            rows = db.execute(
                "SELECT key FROM settings WHERE key IN ('notify_alerted_echo_1', 'notify_alerted_feed_1')"
            ).fetchall()
        assert rows == []
        assert notify.alerted_feed_ids(1) == set()

    def test_missing_owner_handling_for_echoes_and_feeds(
        self, env, monkeypatch, caplog
    ):
        database, _, notify, _ = env
        sent = _configure_smtp(database, notify, monkeypatch, threshold=1)

        with caplog.at_level("WARNING", logger="feedecho.notify"):
            notify.record_failure(999, permanent=True, error="boom")
            notify.record_success(999)
            notify.record_feed_failure(999, consecutive_errors=5, error="boom")
            notify.record_feed_success(999)

        assert sent == []
        with database.get_db() as db:
            rows = db.execute(
                "SELECT key FROM settings WHERE key LIKE 'notify_alerted_%'"
            ).fetchall()
        assert rows == []

        messages = [rec.getMessage() for rec in caplog.records]
        assert any("record_failure: echo 999 no longer exists" in m for m in messages)
        assert any("record_success: echo 999 no longer exists" in m for m in messages)
        assert any("record_feed_failure: feed 999 no longer exists" in m for m in messages)
        assert not any("record_feed_success" in m for m in messages)

