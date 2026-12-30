"""Tests for Post History keyset pagination, search, UTC date filters, and bulk retry/give-up."""

from datetime import datetime, timezone
import html as html_lib
import re
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
from database import get_db, init_db


@pytest.fixture
def env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "history_bulk.db"
        monkeypatch.setattr(database, "DB_PATH", db_path)
        init_db()

        import app as app_module

        monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(app_module.settings, "MULTI", False)
        client = TestClient(app_module.app)
        yield client, app_module


def _seed_base(user_id: int = 1):
    with get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, name, url, user_id) VALUES (?, ?, ?, ?)",
            (1, "TechCrunch", "https://example.com/tc.xml", user_id),
        )
        db.execute(
            "INSERT INTO feeds (id, name, url, user_id) VALUES (?, ?, ?, ?)",
            (2, "Ars Technica", "https://example.com/ars.xml", user_id),
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (1, "Masto", "news", "https://mastodon.social", "tok", user_id),
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (1, 1, "mastodon", 1, "{{ title }}", user_id),
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (2, 2, "mastodon", 1, "{{ title }}", user_id),
        )


def _extract_row_ids(body: str) -> list[int]:
    return [int(m) for m in re.findall(r'id="history-row-(\d+)"', body)]


def _extract_href_by_attr(body: str, attr: str) -> str:
    m = re.search(rf'<a[^>]*href="([^"]+)"[^>]*{attr}="[^"]+"', body)
    return html_lib.unescape(m.group(1)) if m else ""


class TestHistoryIndex:
    def test_posted_items_composite_index_created(self, env):
        with get_db() as db:
            row = db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
                " AND name = 'idx_posted_items_posted_at_id'"
            ).fetchone()
        assert row is not None
        assert "posted_at DESC, id DESC" in row["sql"]


class TestHistoryKeysetPagination:
    def test_paginates_over_100_rows_forward_and_backward(self, env):
        client, _ = env
        _seed_base()
        # 115 dated rows (with duplicate timestamps) + 10 NULL-dated rows = 125 rows.
        with get_db() as db:
            for i in range(1, 116):
                hour = (i // 4) % 24
                day = 1 + (i // 96)
                ts = f"2026-12-{day:02d} {hour:02d}:{(i % 60):02d}:00"
                if i % 3 == 0:
                    # Force duplicate timestamps to exercise id tie-breaking.
                    ts = f"2026-12-{day:02d} {hour:02d}:00:00"
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status, posted_at)"
                    " VALUES (1, ?, ?, ?, 'success', ?)",
                    (f"dated-{i}", f"Dated Article {i}", f"https://example.com/{i}", ts),
                )
            for i in range(1, 11):
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status, posted_at)"
                    " VALUES (1, ?, ?, ?, 'queued', NULL)",
                    (f"null-{i}", f"Null Date Item {i}", f"https://example.com/null-{i}"),
                )

        # Forward walk: page 1 -> page 2 -> page 3
        pages_forward: list[list[int]] = []
        url = "/history"
        expected_ranges = ["Showing 1–50 of 125", "Showing 51–100 of 125", "Showing 101–125 of 125"]
        last_body = ""
        for idx, expected_range in enumerate(expected_ranges):
            resp = client.get(url)
            assert resp.status_code == 200
            body = resp.text
            last_body = body
            assert expected_range in body
            row_ids = _extract_row_ids(body)
            pages_forward.append(row_ids)
            if idx == 0:
                assert _extract_href_by_attr(body, "data-prev-cursor") == ""
            else:
                assert _extract_href_by_attr(body, "data-prev-cursor") != ""
            next_url = _extract_href_by_attr(body, "data-next-cursor")
            if idx < len(expected_ranges) - 1:
                assert next_url != ""
                url = next_url
            else:
                assert next_url == ""

        assert [len(p) for p in pages_forward] == [50, 50, 25]
        all_collected = [rid for page in pages_forward for rid in page]
        assert len(all_collected) == 125
        assert len(set(all_collected)) == 125

        # NULL-dated rows must land at the very end (last 10 rows of page 3).
        with get_db() as db:
            null_ids = {
                r["id"]
                for r in db.execute("SELECT id FROM posted_items WHERE posted_at IS NULL").fetchall()
            }
        assert set(all_collected[-10:]) == null_ids

        # Backward walk: page 3 -> page 2 -> page 1
        prev_url = _extract_href_by_attr(last_body, "data-prev-cursor")
        assert prev_url != ""
        r_p2 = client.get(prev_url)
        assert r_p2.status_code == 200
        assert "Showing 51–100 of 125" in r_p2.text
        assert _extract_row_ids(r_p2.text) == pages_forward[1]

        prev_url_1 = _extract_href_by_attr(r_p2.text, "data-prev-cursor")
        assert prev_url_1 != ""
        r_p1 = client.get(prev_url_1)
        assert r_p1.status_code == 200
        assert "Showing 1–50 of 125" in r_p1.text
        assert _extract_row_ids(r_p1.text) == pages_forward[0]
        assert _extract_href_by_attr(r_p1.text, "data-prev-cursor") == ""

    @pytest.mark.parametrize(
        "param,bad_val",
        [
            ("after", "not-a-cursor"),
            ("after", "2026-02-31 00:00:00|1"),
            ("after", "|99999999999999999999999"),
            ("after", "2026-12-01 00:00:00|abc"),
            ("after", "2026-12-01 00:00:00|0"),
            ("before", "garbage"),
            ("before", "--|1"),
            ("before", "2026-99-99 00:00:00|5"),
        ],
    )
    def test_malformed_cursor_falls_back_to_page_1(self, env, param, bad_val):
        client, _ = env
        _seed_base()
        with get_db() as db:
            for i in range(1, 60):
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                    " VALUES (1, ?, ?, 'success', ?)",
                    (f"it-{i}", f"Post {i}", f"2026-12-01 00:{i:02d}:00"),
                )

        p1 = client.get("/history")
        bad = client.get(f"/history?{param}={bad_val}")
        assert bad.status_code == 200
        assert "Showing 1–50 of 59" in bad.text
        assert _extract_row_ids(bad.text) == _extract_row_ids(p1.text)


class TestHistorySearchAndDateFilters:
    def test_search_matches_title_and_error_case_insensitively_and_persists_across_pages(self, env):
        client, _ = env
        _seed_base()
        with get_db() as db:
            for i in range(1, 56):
                title = f"Kubernetes Release {i}" if i <= 30 else f"General Post {i}"
                err = None if i <= 30 else f"HTTP 429 KUBERNETES upstream {i}"
                status = "success" if i <= 30 else "failed"
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message, posted_at)"
                    " VALUES (1, ?, ?, ?, ?, ?)",
                    (f"k-{i}", title, status, err, f"2026-12-10 00:{i:02d}:00"),
                )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message, posted_at)"
                " VALUES (1, 'other-1', 'Unrelated Article', 'success', NULL, '2026-12-10 01:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, error_message, posted_at)"
                " VALUES (1, 'pct-1', '100% Genuine Deal', 'success', NULL, '2026-12-10 01:01:00')"
            )

        r1 = client.get("/history?q=kUbErNeTeS")
        assert r1.status_code == 200
        assert "Showing 1–50 of 55 matching items" in r1.text
        assert "Unrelated Article" not in r1.text
        assert 'class="filter-clear"' in r1.text

        next_url = _extract_href_by_attr(r1.text, "data-next-cursor")
        assert "q=kUbErNeTeS" in next_url
        r2 = client.get(next_url)
        assert r2.status_code == 200
        assert "Showing 51–55 of 55 matching items" in r2.text
        assert "Unrelated Article" not in r2.text
        prev_url = _extract_href_by_attr(r2.text, "data-prev-cursor")
        assert "q=kUbErNeTeS" in prev_url

        # Literal '%' in search query must not act as a wildcard matching everything.
        r_pct = client.get("/history?q=100%25")
        assert r_pct.status_code == 200
        assert "100% Genuine Deal" in r_pct.text
        assert "Unrelated Article" not in r_pct.text
        assert "Showing 1–1 of 1 matching item" in r_pct.text

    def test_date_range_inclusive_utc_and_persists_across_pages(self, env):
        client, _ = env
        _seed_base()
        with get_db() as db:
            # Before range
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'before', 'Too Early', 'success', '2026-11-30 23:59:59')"
            )
            # Inside range: 52 rows spanning 2026-12-01 00:00:00 through 2026-12-05 23:59:59
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'start-edge', 'Start Edge Post', 'success', '2026-12-01 00:00:00')"
            )
            for i in range(1, 51):
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                    " VALUES (1, ?, ?, 'success', ?)",
                    (f"mid-{i}", f"Mid Post {i}", f"2026-12-03 12:{i:02d}:00"),
                )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'end-edge', 'End Edge Post', 'success', '2026-12-05 23:59:59')"
            )
            # After range
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'after', 'Too Late', 'success', '2026-12-06 00:00:00')"
            )

        r1 = client.get("/history?date_from=2026-12-01&date_to=2026-12-05")
        assert r1.status_code == 200
        assert "Showing 1–50 of 52 matching items" in r1.text
        assert "End Edge Post" in r1.text
        assert "Too Early" not in r1.text
        assert "Too Late" not in r1.text

        next_url = _extract_href_by_attr(r1.text, "data-next-cursor")
        assert "date_from=2026-12-01" in next_url
        assert "date_to=2026-12-05" in next_url

        r2 = client.get(next_url)
        assert r2.status_code == 200
        assert "Showing 51–52 of 52 matching items" in r2.text
        assert "Start Edge Post" in r2.text

        # Malformed dates are ignored cleanly (no 500) -> all 54 rows match.
        r_bad = client.get("/history?date_from=not-a-date&date_to=2026-99-99")
        assert r_bad.status_code == 200
        assert "Showing 1–50 of 54 matching items" in r_bad.text
        assert "Too Late" in r_bad.text
        assert 'class="filter-clear"' not in r_bad.text
        r_bad_p2 = client.get(_extract_href_by_attr(r_bad.text, "data-next-cursor"))
        assert r_bad_p2.status_code == 200
        assert "Too Early" in r_bad_p2.text


class TestHistoryBulkApi:
    def test_bulk_retry_resets_fields_deduplicates_check_feed_and_preserves_queued(self, env, monkeypatch):
        client, app_module = env
        _seed_base()
        with get_db() as db:
            # 2 failed + 1 gave_up on echo 1 (feed 1)
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, next_retry_at)"
                " VALUES (1, 1, 'i-1', 'F1', 'failed', 3, 'HTTP 429', '2099-01-01 00:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, next_retry_at)"
                " VALUES (2, 1, 'i-2', 'F2', 'failed', 2, 'Timeout', '2099-01-01 00:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, next_retry_at)"
                " VALUES (3, 1, 'i-3', 'G1', 'gave_up', 5, 'HTTP 410', NULL)"
            )
            # 1 failed on echo 2 (feed 2)
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, next_retry_at)"
                " VALUES (4, 2, 'i-4', 'F3', 'failed', 4, 'HTTP 503', '2099-01-01 00:00:00')"
            )
            # Ineligible rows: success, queued (drip-waiting), filtered
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message)"
                " VALUES (5, 1, 'i-5', 'S1', 'success', 0, NULL)"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message)"
                " VALUES (6, 1, 'i-6', 'Q1', 'queued', 0, NULL)"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message)"
                " VALUES (7, 1, 'i-7', 'FL1', 'filtered', 0, NULL)"
            )

        checked_feeds: list[int] = []
        monkeypatch.setattr(app_module, "check_feed", lambda fid: checked_feeds.append(fid))

        before = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        resp = client.post(
            "/api/history/bulk",
            json={"action": "retry", "ids": [1, 2, 3, 4, 5, 6, 7]},
        )
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["action"] == "retry"
        assert data["updated"] == 4
        assert data["skipped"] == 3
        assert [it["id"] for it in data["items"]] == [1, 2, 3, 4]
        # Feed 1 had 3 retried rows, feed 2 had 1 -> each scheduled exactly once.
        assert checked_feeds == [1, 2]

        with get_db() as db:
            for pid in (1, 2, 3, 4):
                row = db.execute(
                    "SELECT status, attempt_count, next_retry_at, error_message FROM posted_items WHERE id = ?",
                    (pid,),
                ).fetchone()
                assert row["status"] == "failed"
                assert row["attempt_count"] == 0
                assert row["error_message"] is None
                assert before <= str(row["next_retry_at"]) <= after

            assert db.execute("SELECT status FROM posted_items WHERE id = 5").fetchone()["status"] == "success"
            assert db.execute("SELECT status FROM posted_items WHERE id = 6").fetchone()["status"] == "queued"
            assert db.execute("SELECT status FROM posted_items WHERE id = 7").fetchone()["status"] == "filtered"

    def test_bulk_give_up_only_affects_failed_rows(self, env):
        client, _ = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, next_retry_at)"
                " VALUES (1, 1, 'i-1', 'F1', 'failed', '2099-01-01 00:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, next_retry_at)"
                " VALUES (2, 1, 'i-2', 'F2', 'failed', '2099-01-01 00:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status)"
                " VALUES (3, 1, 'i-3', 'Q1', 'queued')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status)"
                " VALUES (4, 1, 'i-4', 'S1', 'success')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status)"
                " VALUES (5, 1, 'i-5', 'G1', 'gave_up')"
            )

        resp = client.post(
            "/api/history/bulk",
            json={"action": "give_up", "ids": [1, 2, 3, 4, 5]},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["action"] == "give_up"
        assert data["updated"] == 2
        assert data["skipped"] == 3
        assert [it["id"] for it in data["items"]] == [1, 2]

        with get_db() as db:
            for pid in (1, 2):
                row = db.execute(
                    "SELECT status, next_retry_at FROM posted_items WHERE id = ?", (pid,)
                ).fetchone()
                assert row["status"] == "gave_up"
                assert row["next_retry_at"] is None
            assert db.execute("SELECT status FROM posted_items WHERE id = 3").fetchone()["status"] == "queued"
            assert db.execute("SELECT status FROM posted_items WHERE id = 4").fetchone()["status"] == "success"
            assert db.execute("SELECT status FROM posted_items WHERE id = 5").fetchone()["status"] == "gave_up"

    def test_bulk_cross_user_isolation_skips_other_users_rows(self, env, monkeypatch):
        client, app_module = env
        _seed_base(user_id=1)
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id) VALUES (3, 'Other Feed', 'https://other.example/f.xml', 2)"
            )
            db.execute(
                "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
                " VALUES (2, 'Other', 'bob', 'https://other.example', 'tok', 2)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
                " VALUES (3, 3, 'mastodon', 2, '{{ title }}', 2)"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, next_retry_at)"
                " VALUES (99, 3, 'other-1', 'Other Failed', 'failed', 3, 'HTTP 500', '2099-01-01 00:00:00')"
            )

        checked_feeds: list[int] = []
        monkeypatch.setattr(app_module, "check_feed", lambda fid: checked_feeds.append(fid))

        for action in ("retry", "give_up"):
            resp = client.post("/api/history/bulk", json={"action": action, "ids": [99]})
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert data["updated"] == 0
            assert data["skipped"] == 1
            assert data["items"] == []

        assert checked_feeds == []
        with get_db() as db:
            row = db.execute(
                "SELECT status, attempt_count, error_message, next_retry_at FROM posted_items WHERE id = 99"
            ).fetchone()
        assert row["status"] == "failed"
        assert row["attempt_count"] == 3
        assert row["error_message"] == "HTTP 500"
        assert str(row["next_retry_at"]) == "2099-01-01 00:00:00"

    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "delete", "ids": [1]},
            {"action": "retry", "ids": []},
            {"action": "retry", "ids": "1"},
            {"action": "retry", "ids": [True]},
            {"action": "retry", "ids": [1.9]},
            {"action": "retry", "ids": ["abc"]},
            {"action": "retry", "ids": [0]},
            {"action": "retry", "ids": [-5]},
            {"action": "retry", "ids": list(range(1, 202))},
        ],
    )
    def test_bulk_rejects_invalid_payloads_and_over_200_cap(self, env, payload):
        client, _ = env
        resp = client.post("/api/history/bulk", json=payload)
        assert resp.status_code == 400

    def test_single_row_actions_and_webhook_masking_remain_intact(self, env, monkeypatch):
        client, app_module = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO webhook_accounts (id, name, url, user_id)"
                " VALUES (1, 'Hook', 'https://hooks.example/send?token=supersecret123', 1)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
                " VALUES (3, 1, 'webhook', 1, '{{ title }}', 1)"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message)"
                " VALUES (10, 3, 'wh-1', 'Webhook Post', 'failed', 2, 'HTTP 500')"
            )

        page = client.get("/history").text
        assert "Webhook Post" in page
        assert "supersecret123" not in page
        assert "retryPost(10, btn)" in page
        assert "giveUpPost(10, btn)" in page

        monkeypatch.setattr(app_module, "check_feed", lambda fid: None)
        r_retry = client.post("/api/history/10/retry")
        assert r_retry.status_code == 200
        assert r_retry.json()["success"] is True

        r_give_up = client.post("/api/history/10/give-up")
        assert r_give_up.status_code == 200
        assert r_give_up.json()["success"] is True

    def test_max_date_to_and_null_title_and_microsecond_cursor(self, env):
        client, app_module = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (20, 1, 'null-title', NULL, 'success', '2026-12-30 05:00:00.123456')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (21, 1, 'same-sec', 'Second Row', 'success', '2026-12-30 05:00:00.654321')"
            )

        resp = client.get("/history", params={"date_to": "9999-12-31"})
        assert resp.status_code == 200
        assert 'aria-label="Select post 20"' in resp.text
        assert "Second Row" in resp.text

        cursor = app_module._format_history_cursor(
            {"posted_at": "2026-12-30 05:00:00.654321", "id": 21}
        )
        assert cursor == "2026-12-30 05:00:00.654321|21"
        parsed = app_module._parse_history_cursor(cursor)
        assert parsed == ("2026-12-30 05:00:00.654321", 21)

        page_after = client.get("/history", params={"after": cursor})
        assert page_after.status_code == 200
        assert 'id="history-row-20"' in page_after.text
        assert 'id="history-row-21"' not in page_after.text
