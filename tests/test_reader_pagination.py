"""Tests for reader keyset pagination (Phase 0.2)."""

import pytest
from fastapi.testclient import TestClient

import database
import settings
from app import app, _reader_keyset


@pytest.fixture
def pagination_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-pagination.db")
    database.init_db()
    import scheduler

    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
            ("PageFeed", "https://example.com/pagefeed"),
        )
    return settings


def test_reader_keyset_helper():
    # Invalid / empty cursors
    assert _reader_keyset("") == ("", [])
    assert _reader_keyset(None) == ("", [])
    assert _reader_keyset("garbage") == ("", [])
    assert _reader_keyset("notadate|notanid") == ("", [])

    # Valid cursor with date
    sql, params = _reader_keyset("2026-01-01 12:00:00|42")
    assert "i.published_at IS NULL" in sql
    assert "i.published_at < ?" in sql
    assert params == ["2026-01-01 12:00:00", "2026-01-01 12:00:00", 42]

    # Valid cursor with empty date (NULL-dated block)
    sql_null, params_null = _reader_keyset("|42")
    assert "i.published_at IS NULL AND i.id < ?" in sql_null
    assert params_null == [42]


def test_reader_keyset_walk_120_items(pagination_env):
    """Seed 120 items: dated, duplicate timestamps, and NULL dates.

    Walk pages via after= cursor, asserting:
      (a) no duplicates across pages
      (b) no gaps
      (c) full set recovered
      (d) NULL-dated block lands last
      (e) garbage cursor falls back safely to page 1
    """
    total_items = 120
    # 100 dated items (some duplicate timestamps) + 20 NULL-dated items
    with database.get_db() as db:
        for i in range(100):
            # Duplicate some timestamps
            minute = i // 2
            pub = f"2026-01-01 00:{minute:02d}:00"
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, published_at, is_read)"
                " VALUES (1, ?, ?, ?, 0)",
                (f"item-{i:03d}", f"Dated Item {i}", pub),
            )
        for i in range(100, total_items):
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, published_at, is_read)"
                " VALUES (1, ?, ?, NULL, 0)",
                (f"item-{i:03d}", f"Null-date Item {i}"),
            )

    client = TestClient(app)

    # (e) Garbage cursor -> page 1 (does not 500, returns 50 items)
    r_bad = client.get("/reader?view=all&after=bad-cursor-value")
    assert r_bad.status_code == 200
    assert r_bad.text.count('class="reader-entry"') == 50

    # Malformed / overflow cursor dates / ids do not 500
    for bad_cursor in ("--|1", ":::|1", "2026-02-31 00:00:00|1", "|99999999999999999999999"):
        rb = client.get(f"/reader?view=all&after={bad_cursor}")
        assert rb.status_code == 200
        assert rb.text.count('class="reader-entry"') == 50

    # Walk pages
    collected_ids = []
    collected_item_ids = []
    cursor = ""
    page_count = 0

    while True:
        url = "/reader?view=all"
        if cursor:
            url += f"&after={cursor}"
        resp = client.get(url)
        assert resp.status_code == 200
        page_count += 1

        # Extract item ids and next cursor from response HTML
        import re

        entry_ids = [int(m) for m in re.findall(r'data-item-id="(\d+)"', resp.text)]
        # Filter only entry ids from the reader item list (avoiding any false matches)
        # Unique preserve order
        seen_in_page = []
        for eid in entry_ids:
            if eid not in seen_in_page:
                seen_in_page.append(eid)

        assert len(seen_in_page) <= 50
        collected_ids.extend(seen_in_page)

        # Check for next cursor
        match = re.search(r'data-next-cursor="([^"]+)"', resp.text)
        if match:
            cursor = match.group(1)
        else:
            break

    # (c) Full set recovered
    assert len(collected_ids) == total_items
    # (a) No duplicates across pages
    assert len(set(collected_ids)) == total_items

    # Check order: verify in DB that collected_ids matches the exact order of:
    # ORDER BY (published_at IS NULL), published_at DESC, id DESC
    with database.get_db() as db:
        expected_rows = db.execute(
            "SELECT id, published_at FROM feed_items WHERE feed_id = 1"
            " ORDER BY (published_at IS NULL), published_at DESC, id DESC"
        ).fetchall()
        expected_ids = [r["id"] for r in expected_rows]

    # (b) No gaps, exact order
    assert collected_ids == expected_ids

    # (d) NULL-dated block lands last
    null_start_index = next(
        idx for idx, eid in enumerate(collected_ids) if eid > 100
    )
    # The first 100 items must be dated, the last 20 NULL-dated
    assert null_start_index == 100


def test_reader_load_more_fetch_fragment(pagination_env):
    """X-Requested-With: fetch returns only reader_items.html fragment and X-Next-Cursor."""
    with database.get_db() as db:
        for i in range(10):
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, published_at, is_read)"
                " VALUES (1, ?, ?, '2026-01-01 00:00:00', 0)",
                (f"frag-{i}", f"Frag {i}"),
            )

    client = TestClient(app)
    resp = client.get("/reader?view=all", headers={"X-Requested-With": "fetch"})
    assert resp.status_code == 200
    # Must NOT contain base.html layout chrome
    assert "<!DOCTYPE html>" not in resp.text
    assert "<nav" not in resp.text
    assert "<footer" not in resp.text
    # Must contain reader entries
    assert 'class="reader-entry"' in resp.text
    # 10 items < READER_PAGE_SIZE (50), so no next cursor header
    assert "X-Next-Cursor" not in resp.headers


def test_reader_fragment_sql_budget_and_projection(pagination_env, monkeypatch):
    """Scroll fragments open 1 DB connection, run <=4 queries (5 with saved=),
    skip sidebar/saved-search tables, and avoid SELECT i.*."""
    from contextlib import contextmanager
    import app as app_mod

    with database.get_db() as db:
        db.execute(
            "INSERT INTO folders (id, user_id, name, position) VALUES (1, 1, 'News', 0)"
        )
        db.execute("UPDATE feeds SET folder_id = 1 WHERE id = 1")
        db.execute(
            "INSERT INTO saved_searches (id, user_id, name, query, position)"
            " VALUES (1, 1, 'Recent', 'Item', 0)"
        )
        for i in range(60):
            db.execute(
                "INSERT INTO feed_items"
                " (feed_id, item_id, title, summary, content, content_text, content_html,"
                "  image_urls, categories, published_at, is_read)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    f"sql-{i:03d}",
                    f"Item {i}",
                    "" if i % 2 == 0 else f"Short summary {i}",
                    "Body word " * 80,
                    "Full text " * 80,
                    "<p>Full HTML</p>" * 80,
                    '["https://example.com/img.png"]',
                    '["tech"]',
                    f"2026-01-01 00:{i:02d}:00",
                ),
            )

    recorded_sql: list[str] = []
    connection_opens = 0
    real_get_db = app_mod.get_db

    class _TracingConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            recorded_sql.append(sql)
            return self._conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def _tracing_get_db():
        nonlocal connection_opens
        connection_opens += 1
        with real_get_db() as conn:
            yield _TracingConn(conn)

    monkeypatch.setattr(app_mod, "get_db", _tracing_get_db)

    client = TestClient(app)
    # Get page 1 cursor via fragment
    r1 = client.get("/reader?view=all", headers={"X-Requested-With": "fetch"})
    assert r1.status_code == 200
    cursor = r1.headers.get("X-Next-Cursor", "")
    assert cursor

    # Reset counters and fetch page 2 via cursor
    recorded_sql.clear()
    connection_opens = 0
    r2 = client.get(
        f"/reader?view=all&after={cursor}",
        headers={"X-Requested-With": "fetch"},
    )
    assert r2.status_code == 200
    assert r2.text.count('class="reader-entry"') == 10
    assert connection_opens == 1
    assert len(recorded_sql) <= 4

    joined_sql = "\n".join(recorded_sql).lower()
    assert "from folders" not in joined_sql
    assert "saved_searches" not in joined_sql
    assert "select i.*" not in joined_sql
    assert "content_html" not in joined_sql
    assert "content_text" not in joined_sql
    assert "image_urls" not in joined_sql
    assert "categories" not in joined_sql
    assert "substr(i.content, 1, 320)" in joined_sql

    # Fragment with saved=<id> and no q resolves saved search in <=5 queries on 1 connection
    recorded_sql.clear()
    connection_opens = 0
    r_saved = client.get(
        f"/reader?saved=1&after={cursor}",
        headers={"X-Requested-With": "fetch"},
    )
    assert r_saved.status_code == 200
    assert connection_opens == 1
    assert len(recorded_sql) <= 5
    assert any("select query from saved_searches" in s.lower() for s in recorded_sql)
    assert not any("from folders" in s.lower() for s in recorded_sql)

    # Fulltext mode includes content_text while still omitting content_html/image_urls/categories
    recorded_sql.clear()
    r_ft = client.get(
        f"/reader?view=all&fulltext=1&after={cursor}",
        headers={"X-Requested-With": "fetch"},
    )
    assert r_ft.status_code == 200
    ft_sql = "\n".join(recorded_sql).lower()
    assert "i.content_text" in ft_sql
    assert "select i.*" not in ft_sql
    assert "content_html" not in ft_sql
    assert "Full text Full text" in r_ft.text

