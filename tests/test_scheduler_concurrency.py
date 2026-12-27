"""Regression tests for concurrent feed polling, per-host throttling, and retry item reuse."""

import threading
import time

import pytest

import database
import scheduler
import settings


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "POLL_CONCURRENCY", 8)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "concurrency.db")
    monkeypatch.setattr(scheduler, "_host_semaphores", {})
    database.init_db()
    yield


def _seed_feeds(count: int, url_template: str = "https://host-{i}.example/feed.xml") -> list[int]:
    ids: list[int] = []
    with database.get_db() as db:
        for i in range(count):
            cur = db.execute(
                "INSERT INTO feeds (name, url, poll_interval) VALUES (?, ?, ?)",
                (f"feed-{i}", url_template.format(i=i), 5),
            )
            ids.append(cur.lastrowid)
    return ids


def _seed_feed_with_echo(url: str = "https://retry-host.example/feed.xml"):
    with database.get_db() as db:
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token) VALUES (?, ?, ?, ?)",
            ("main", "user", "https://mastodon.social", "tok"),
        )
        cur = db.execute(
            "INSERT INTO feeds (name, url, last_item_id) VALUES (?, ?, ?)",
            ("retry-feed", url, "item-1"),
        )
        feed_id = cur.lastrowid
        db.execute(
            """INSERT INTO echoes (feed_id, destination_type, destination_id, template,
                                   visibility, filter_keywords, filter_mode, enabled)
               VALUES (?, 'mastodon', 1, '{{ title }}', 'public', '', 'exclude', 1)""",
            (feed_id,),
        )
        echo = db.execute("SELECT * FROM echoes WHERE feed_id = ?", (feed_id,)).fetchone()
    return feed_id, echo


def _item(item_id: str, title: str = "Hello") -> dict:
    return {
        "id": item_id,
        "title": title,
        "link": f"https://example.com/{item_id}",
        "summary": "",
    }


class TestConcurrentFeedPolling:
    def test_check_all_feeds_runs_concurrently_up_to_poll_concurrency(
        self, env, monkeypatch
    ):
        """Fails if check_all_feeds reverts to serial execution."""
        feed_ids = _seed_feeds(6)
        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 4)

        lock = threading.Lock()
        active = 0
        peak = 0
        completed: list[int] = []
        # Barrier requires 4 workers to overlap simultaneously; serial execution
        # would time out with BrokenBarrierError.
        barrier = threading.Barrier(4, timeout=2.0)
        barrier_hit = threading.Event()

        def fake_check_feed(fid: int) -> None:
            nonlocal active, peak
            with lock:
                active += 1
                if active > peak:
                    peak = active
            try:
                if not barrier_hit.is_set():
                    try:
                        if barrier.wait() == 0:
                            barrier_hit.set()
                    except threading.BrokenBarrierError:
                        pytest.fail("check_all_feeds did not run 4 feeds concurrently")
                time.sleep(0.02)
            finally:
                with lock:
                    active -= 1
                    completed.append(fid)

        monkeypatch.setattr(scheduler, "check_feed", fake_check_feed)

        scheduler.check_all_feeds()

        assert sorted(completed) == sorted(feed_ids)
        assert peak == 4

    def test_slow_feed_does_not_block_unrelated_feeds(self, env, monkeypatch):
        """A slow feed (or 30s alt-text retry) must not block other due feeds."""
        feed_ids = _seed_feeds(5)
        slow_id = feed_ids[0]
        fast_ids = set(feed_ids[1:])
        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 4)

        fast_done = threading.Event()
        completed_lock = threading.Lock()
        completed_fast: set[int] = set()
        slow_finished_after_fast = False

        def fake_check_feed(fid: int) -> None:
            nonlocal slow_finished_after_fast
            if fid == slow_id:
                # Wait until all fast feeds finish; if slow_id blocked them,
                # fast_done would never be set before timeout.
                slow_finished_after_fast = fast_done.wait(timeout=2.0)
                return
            with completed_lock:
                completed_fast.add(fid)
                if completed_fast == fast_ids:
                    fast_done.set()

        monkeypatch.setattr(scheduler, "check_feed", fake_check_feed)

        scheduler.check_all_feeds()

        assert completed_fast == fast_ids
        assert slow_finished_after_fast is True

    def test_single_feed_and_concurrency_one_skip_thread_pool(self, env, monkeypatch):
        """Direct execution avoids ThreadPoolExecutor overhead for 1 feed or POLL_CONCURRENCY=1."""
        checked: list[int] = []
        monkeypatch.setattr(scheduler, "check_feed", lambda fid: checked.append(fid))

        def forbid_pool(*args, **kwargs):
            raise AssertionError("ThreadPoolExecutor must not be instantiated")

        monkeypatch.setattr(scheduler, "ThreadPoolExecutor", forbid_pool)

        # Case 1: len(due) == 1 with POLL_CONCURRENCY > 1
        first_ids = _seed_feeds(1)
        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 8)
        scheduler.check_all_feeds()
        assert checked == first_ids

        # Case 2: len(due) > 1 with POLL_CONCURRENCY == 1
        checked.clear()
        more_ids = _seed_feeds(2, url_template="https://more-{i}.example/feed.xml")
        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 1)
        scheduler.check_all_feeds()
        assert checked == first_ids + more_ids

    def test_per_feed_exception_logged_without_aborting_other_feeds(
        self, env, monkeypatch, caplog
    ):
        feed_ids = _seed_feeds(4)
        failing_id = feed_ids[1]
        succeeded: list[int] = []
        lock = threading.Lock()

        def fake_check_feed(fid: int) -> None:
            if fid == failing_id:
                raise RuntimeError("simulated worker crash")
            with lock:
                succeeded.append(fid)

        monkeypatch.setattr(scheduler, "check_feed", fake_check_feed)

        with caplog.at_level("ERROR"):
            scheduler.check_all_feeds()

        assert sorted(succeeded) == sorted(fid for fid in feed_ids if fid != failing_id)
        assert any(f"Error checking feed {failing_id}" in r.message for r in caplog.records)


class TestPerHostFetchSemaphore:
    def test_same_host_fetches_capped_by_per_host_semaphore(self, env, monkeypatch):
        feed_ids = _seed_feeds(6, url_template="https://same-origin.example/feed-{i}.xml")
        with database.get_db() as db:
            db.execute("UPDATE feeds SET read_enabled = 1")

        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 6)
        monkeypatch.setattr(scheduler, "PER_HOST_FETCH_CONCURRENCY", 2)

        lock = threading.Lock()
        active = 0
        peak = 0
        fetched_urls: list[str] = []

        def fake_fetch_feed(url: str, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                if active > peak:
                    peak = active
                fetched_urls.append(url)
            time.sleep(0.05)
            with lock:
                active -= 1
            return {"items": []}

        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch_feed)

        scheduler.check_all_feeds()

        assert len(fetched_urls) == len(feed_ids)
        assert peak <= 2

    def test_distinct_hosts_not_serialized_by_each_other(self, env, monkeypatch):
        _seed_feeds(2, url_template="https://distinct-{i}.example/feed.xml")
        with database.get_db() as db:
            db.execute("UPDATE feeds SET read_enabled = 1")

        monkeypatch.setattr(settings, "POLL_CONCURRENCY", 2)
        monkeypatch.setattr(scheduler, "PER_HOST_FETCH_CONCURRENCY", 1)

        barrier = threading.Barrier(2, timeout=2.0)

        def fake_fetch_feed(url: str, **kwargs):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pytest.fail("Distinct hosts were serialized instead of running concurrently")
            return {"items": []}

        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch_feed)

        scheduler.check_all_feeds()


class TestRetryDueFailuresItemReuse:
    def test_check_feed_reuses_fetched_items_without_second_fetch(self, env, monkeypatch):
        """Fails if _retry_due_failures issues a second fetch_feed call."""
        feed_id, echo = _seed_feed_with_echo()

        with database.get_db() as db:
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, next_retry_at)
                   VALUES (?, 'old-item', 'Old', 'https://example.com/old-item',
                           'failed', 1, '2000-01-01 00:00:00')""",
                (echo["id"],),
            )

        fetch_calls: list[str] = []

        def fake_fetch_feed(url: str, **kwargs):
            fetch_calls.append(url)
            return {
                "items": [
                    _item("item-2", "New Post"),
                    _item("item-1", "Cursor Post"),
                    _item("old-item", "Retried Post"),
                ]
            }

        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch_feed)
        monkeypatch.setattr(scheduler, "post_status", lambda **kw: {"id": "post-123"})

        scheduler.check_feed(feed_id)

        assert len(fetch_calls) == 1, f"Expected 1 fetch_feed call, got {len(fetch_calls)}"
        with database.get_db() as db:
            rows = {
                r["item_id"]: r["status"]
                for r in db.execute("SELECT item_id, status FROM posted_items").fetchall()
            }
        assert rows["item-2"] == "success"
        assert rows["old-item"] == "success"

    def test_direct_retry_due_failures_fetches_unconditionally_when_none(
        self, env, monkeypatch
    ):
        feed_id, echo = _seed_feed_with_echo()

        with database.get_db() as db:
            db.execute(
                """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                             attempt_count, next_retry_at)
                   VALUES (?, 'old-item', 'Old', 'https://example.com/old-item',
                           'failed', 1, '2000-01-01 00:00:00')""",
                (echo["id"],),
            )

        calls: list[tuple[str, dict]] = []

        def fake_fetch_feed(url: str, **kwargs):
            calls.append((url, kwargs))
            return {"items": [_item("old-item", "Retried Post")]}

        monkeypatch.setattr(scheduler, "fetch_feed", fake_fetch_feed)
        monkeypatch.setattr(scheduler, "post_status", lambda **kw: {"id": "post-123"})

        scheduler._retry_due_failures(feed_id, [echo], fetched_items=None)

        assert len(calls) == 1
        assert calls[0][1] == {}
        with database.get_db() as db:
            row = db.execute(
                "SELECT status FROM posted_items WHERE item_id = 'old-item'"
            ).fetchone()
        assert row["status"] == "success"


class TestTumblrRefreshLock:
    def test_concurrent_tumblr_sends_refresh_expired_token_once(self, env, monkeypatch):
        """Two parallel workers sharing a Tumblr user must only rotate the refresh token once."""
        monkeypatch.setattr(scheduler, "_tumblr_refresh_locks", {})
        with database.get_db() as db:
            cur_acc = db.execute(
                """INSERT INTO tumblr_accounts
                   (user_id, name, tumblr_user, blog_uuid, blog_name, blog_url,
                    access_token, refresh_token, token_expires_at)
                   VALUES (1, 'Blog', 'alice', 'uuid-1', 'Alice', 'https://alice.tumblr.com',
                           'old-access', 'old-refresh', '2000-01-01 00:00:00')""",
            )
            account_id = cur_acc.lastrowid
            echoes = []
            posted_ids = []
            for idx in (1, 2):
                fid = db.execute(
                    "INSERT INTO feeds (name, url) VALUES (?, ?)",
                    (f"t-feed-{idx}", f"https://tumblr-src-{idx}.example/feed.xml"),
                ).lastrowid
                eid = db.execute(
                    """INSERT INTO echoes (feed_id, destination_type, destination_id, template,
                                           visibility, filter_keywords, filter_mode, enabled)
                       VALUES (?, 'tumblr', ?, '{{ title }}', 'public', '', 'exclude', 1)""",
                    (fid, account_id),
                ).lastrowid
                echoes.append(db.execute("SELECT * FROM echoes WHERE id = ?", (eid,)).fetchone())
                pid = db.execute(
                    """INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status,
                                                 claim_token)
                       VALUES (?, ?, 'Title', 'https://example.com/p', 'pending', ?)""",
                    (eid, f"item-{idx}", f"tok-{idx}"),
                ).lastrowid
                posted_ids.append((pid, f"tok-{idx}"))

        refresh_calls = 0
        refresh_lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=2.0)

        def fake_refresh(tok: str):
            nonlocal refresh_calls
            with refresh_lock:
                refresh_calls += 1
            if tok != "old-refresh":
                raise AssertionError(f"Expected single refresh with old-refresh, got {tok!r}")
            time.sleep(0.05)
            return {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": "2099-01-01 00:00:00",
            }

        def fake_create_post(**kwargs):
            assert kwargs["access_token"] == "new-access"
            return {"post_url": "https://alice.tumblr.com/post/1"}

        orig_dest_account = scheduler._destination_account

        def synced_dest_account(*args, **kwargs):
            res = orig_dest_account(*args, **kwargs)
            barrier.wait()
            return res

        monkeypatch.setattr(scheduler, "_destination_account", synced_dest_account)
        monkeypatch.setattr(scheduler, "tumblr_refresh_access_token", fake_refresh)
        monkeypatch.setattr(scheduler, "tumblr_create_post", fake_create_post)

        results: list[bool] = []
        threads = [
            threading.Thread(
                target=lambda i=i: results.append(
                    scheduler._send_tumblr(
                        echoes[i],
                        _item(f"item-{i + 1}", "Hello"),
                        "Hello",
                        account_id,
                        posted_ids[i][0],
                        posted_ids[i][1],
                    )
                )
            )
            for i in (0, 1)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert results == [True, True]
        assert refresh_calls == 1

