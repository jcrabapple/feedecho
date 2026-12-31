"""Tests for Reader Phase 5: Saved Searches as Smart Feeds."""

import re

import pytest
from fastapi.testclient import TestClient

import database
import security
import settings
from app import app
import scheduler


def _saved_search_badge(html: str, s_id: int) -> int:
    """Extract the sidebar count badge for one saved search's link.

    Strict to ``reader-search-count`` (the muted total-match styling): a
    regression back to the unread pill renders 0 here instead of a number,
    so count assertions pin the restyle too. Scoped to the saved search's
    own <a> block so a per-feed badge with the same digits can't satisfy it.
    """
    m = re.search(
        r'href="/reader\?saved=%d(?:&amp;fulltext=1)?"' % s_id,
        html,
        re.S,
    )
    assert m, f"saved search {s_id} link not found in page"
    anchor = html[m.start(): html.find("</a>", m.end()) + 4]
    badge = re.search(
        r'class="reader-search-count"[^>]*>(\d+)</span>', anchor
    )
    return int(badge.group(1)) if badge else 0


@pytest.fixture()
def p5_env(monkeypatch, tmp_path):
    db_file = tmp_path / "test_p5.db"
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    database.init_db()

    with database.get_db() as db:
        # Create users (one trial, one paid)
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, ?, ?)",
            (501, "u1@example.com", "fake", "trial"),
        )
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, ?, ?)",
            (502, "u2@example.com", "fake", "paid"),
        )

        # Create feeds
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled) VALUES (?, ?, ?, ?, ?)",
            (10, 501, "Tech Feed", "https://tech.example/rss", 1),
        )
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled) VALUES (?, ?, ?, ?, ?)",
            (20, 502, "Other Feed", "https://other.example/rss", 1),
        )

        # Create feed items
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (1, 10, "it-1", "AI Breakthrough announced", "Artificial intelligence models release", "", 0, 1, "2026-09-01 10:00:00"),
        )
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (2, 10, "it-2", "General Technology Update", "Standard tech news", "", 0, 0, "2026-09-01 11:00:00"),
        )
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (3, 10, "it-3", "Old AI Paper", "Historical research on AI", "", 1, 0, "2026-09-01 12:00:00"),
        )

    client = TestClient(app)
    client.cookies.set("feedecho_session", security.sign_session(501, "u1@example.com"))
    return client


def test_saved_search_crud_and_tenant_isolation(p5_env):
    """Create, rename, and delete saved searches with tenant isolation."""
    # 1. Create saved search
    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI News", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    )
    assert r_create.status_code == 200
    data = r_create.json()
    assert data["success"] is True
    s_id = data["id"]
    assert data["name"] == "AI News"
    assert data["query"] == "AI is:unread"

    # Duplicate name should 409
    r_dup = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI News", "query": "something else"},
        headers={"Accept": "application/json"},
    )
    assert r_dup.status_code == 409

    # 2. Rename saved search
    r_rename = p5_env.post(
        f"/api/saved-searches/{s_id}/rename",
        data={"name": "All AI Items"},
        headers={"Accept": "application/json"},
    )
    assert r_rename.status_code == 200
    assert r_rename.json()["name"] == "All AI Items"

    # 3. Isolation: user 502 cannot rename or delete user 501's saved search
    c2 = TestClient(app)
    c2.cookies.set("feedecho_session", security.sign_session(502, "u2@example.com"))
    assert c2.post(f"/api/saved-searches/{s_id}/rename", data={"name": "Hacked"}).status_code == 404
    assert c2.post(f"/api/saved-searches/{s_id}/delete").status_code == 404

    # 4. Delete saved search
    r_del = p5_env.post(f"/api/saved-searches/{s_id}/delete", headers={"Accept": "application/json"})
    assert r_del.status_code == 200
    with database.get_db() as db:
        assert db.execute("SELECT * FROM saved_searches WHERE id = ?", (s_id,)).fetchone() is None


def test_reader_saved_search_view_and_counts(p5_env):
    """GET /reader?saved=<id> runs saved query and sidebar displays unread counts."""
    # Create saved search
    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Unread", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    )
    s_id = r_create.json()["id"]

    # View reader with saved parameter
    r_page = p5_env.get(f"/reader?saved={s_id}")
    assert r_page.status_code == 200
    html = r_page.text

    # Sidebar contains saved search section and count badge
    assert "Saved Searches" in html
    assert "AI Unread" in html
    # it-1 is unread and contains AI; it-3 is read; it-2 has no AI. So count is 1.
    assert _saved_search_badge(html, s_id) == 1
    # The item list should show "AI Breakthrough announced"
    assert "AI Breakthrough announced" in html
    # and should NOT show "Old AI Paper" because of is:unread
    assert "Old AI Paper" not in html


def test_saved_search_badge_matches_page_when_no_is_operator(p5_env):
    """A saved search with no is: operator must show a sidebar badge count
    equal to the number of items the saved search page itself displays
    (all matches, read or not) — not an unread-only count. Bug review
    2026-09-09 finding #13.
    """
    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Everything", "query": "AI"},
        headers={"Accept": "application/json"},
    )
    s_id = r_create.json()["id"]

    r_page = p5_env.get(f"/reader?saved={s_id}")
    assert r_page.status_code == 200
    html = r_page.text

    # "AI" matches it-1 (unread, starred) and it-3 (read); it-2 has no "AI".
    # The page itself shows both, regardless of read state.
    assert "AI Breakthrough announced" in html
    assert "Old AI Paper" in html
    assert "General Technology Update" not in html

    # The sidebar badge must agree with that: 2, not the unread-only count (1).
    assert _saved_search_badge(html, s_id) == 2


def test_saved_searches_plan_allowance_enforced(p5_env):
    """Trial plan limit (3 saved searches) is enforced."""
    # User 501 is on trial (cap = 3)
    p5_env.post("/api/saved-searches", data={"name": "S1", "query": "q1"}, headers={"Accept": "application/json"})
    p5_env.post("/api/saved-searches", data={"name": "S2", "query": "q2"}, headers={"Accept": "application/json"})
    p5_env.post("/api/saved-searches", data={"name": "S3", "query": "q3"}, headers={"Accept": "application/json"})

    # 4th should return 402
    r4 = p5_env.post(
        "/api/saved-searches",
        data={"name": "S4", "query": "q4"},
        headers={"Accept": "application/json"},
    )
    assert r4.status_code == 402
    assert "allows 3 saved searches" in r4.json()["detail"]


def test_saved_search_badge_uses_count_styling_not_unread_pill(p5_env):
    """Saved-search badges count TOTAL matches, so they must render the
    muted .reader-search-count class — not .reader-feed-unread, which
    brands a permanent total as an unread counter that never clears."""
    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Everything", "query": "AI"},
        headers={"Accept": "application/json"},
    )
    s_id = r_create.json()["id"]

    html = p5_env.get(f"/reader?saved={s_id}").text

    assert _saved_search_badge(html, s_id) == 2
    m = re.search(
        r'href="/reader\?saved=%d(?:&amp;fulltext=1)?"' % s_id, html, re.S
    )
    anchor = html[m.start(): html.find("</a>", m.end()) + 4]
    assert 'class="reader-search-count"' in anchor
    assert 'class="reader-feed-unread"' not in anchor


def test_saved_search_badge_count_survives_mark_all_read(p5_env):
    """The badge is a match-count monitor: reading everything it matched
    must leave the count intact (it is not an unread counter), and mark
    all read must not corrupt or zero it."""
    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Everything", "query": "AI"},
        headers={"Accept": "application/json"},
    )
    s_id = r_create.json()["id"]

    before = _saved_search_badge(p5_env.get(f"/reader?saved={s_id}").text, s_id)
    assert before == 2

    r = p5_env.post("/api/reader/mark-all-read", data={"feed_id": "10"})
    assert r.status_code == 200

    after = _saved_search_badge(p5_env.get(f"/reader?saved={s_id}").text, s_id)
    assert after == 2


def test_batched_saved_search_counts_parity_and_single_scan(p5_env, monkeypatch):
    """Batched conditional-aggregation saved-search counts match per-search
    page results across is:, feed:, folder:, in:, and mute-keyword filters,
    executing 1 aggregate query over feed_items and 1 mute_keywords query."""
    from contextlib import contextmanager
    import app as app_mod

    # Upgrade user 501 to paid so we can create >3 saved searches
    with database.get_db() as db:
        db.execute("UPDATE users SET plan = 'paid' WHERE id = 501")
        db.execute(
            "INSERT INTO folders (id, user_id, name, position) VALUES (1, 501, 'Research', 0)"
        )
        db.execute("UPDATE feeds SET folder_id = 1, mute_keywords = 'sponsored' WHERE id = 10")
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled, folder_id)"
            " VALUES (11, 501, 'Daily Digest', 'https://digest.example/rss', 1, NULL)"
        )
        # Muted item in Tech Feed (should be excluded from all counts)
        db.execute(
            "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
            " VALUES (4, 10, 'it-4', 'AI Sponsored Post', 'Artificial intelligence', '', 0, 1, '2026-09-01 13:00:00')"
        )
        # Item in Daily Digest (uncategorized, body mentions AI, title does not)
        db.execute(
            "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
            " VALUES (5, 11, 'it-5', 'Morning Roundup', 'Deep dive into AI tools', '', 1, 1, '2026-09-01 14:00:00')"
        )

    searches = [
        ("Starred AI", "is:starred AI", 2),              # it-1, it-5 (it-4 muted)
        ("Unread Research", "is:unread folder:research", 2),  # it-1, it-2 (it-4 muted)
        ("Read Tech", "is:read feed:tech", 1),           # it-3
        ("Title AI", "in:title AI", 2),                  # it-1, it-3 (it-4 muted, it-5 only in body)
        ("Body AI Digest", "in:body AI feed:digest", 1), # it-5
        ("No Matches", "quantum", 0),                    # 0 matches
    ]
    created_ids = []
    for name, query, expected in searches:
        r = p5_env.post(
            "/api/saved-searches",
            data={"name": name, "query": query},
            headers={"Accept": "application/json"},
        )
        assert r.status_code == 200
        created_ids.append((r.json()["id"], expected))

    app_mod._saved_search_counts_cache.invalidate(501)

    executed_sql: list[str] = []
    real_get_db = app_mod.get_db

    class _TracingConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            executed_sql.append(sql)
            return self._conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def _tracing_get_db():
        with real_get_db() as conn:
            yield _TracingConn(conn)

    monkeypatch.setattr(app_mod, "get_db", _tracing_get_db)

    r_page = p5_env.get("/reader?view=all")
    assert r_page.status_code == 200
    html = r_page.text

    # Verify every badge count matches expected count
    for s_id, expected in created_ids:
        assert _saved_search_badge(html, s_id) == expected

    # Verify mute_keywords was loaded only once and saved-search counts ran in 1 aggregate query
    mute_queries = [s for s in executed_sql if "mute_keywords" in s]
    assert len(mute_queries) == 1
    agg_queries = [
        s for s in executed_sql
        if "sum(case when" in s.lower() and "from feed_items" in s.lower()
    ]
    assert len(agg_queries) == 1

    # Also confirm each saved search page renders the exact same item count as its badge
    for s_id, expected in created_ids:
        r_s = p5_env.get(f"/reader?saved={s_id}")
        assert r_s.status_code == 200
        assert r_s.text.count('class="reader-entry"') == expected


def _trace_agg_queries(monkeypatch, app_mod):
    """Wrap app_mod.get_db to record every executed SQL statement."""
    from contextlib import contextmanager

    executed_sql: list[str] = []
    real_get_db = app_mod.get_db

    class _TracingConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            executed_sql.append(sql)
            return self._conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextmanager
    def _tracing_get_db():
        with real_get_db() as conn:
            yield _TracingConn(conn)

    monkeypatch.setattr(app_mod, "get_db", _tracing_get_db)
    return executed_sql


def _agg_scan_queries(sql_list: list[str]) -> list[str]:
    return [
        s for s in sql_list
        if "sum(case when" in s.lower() and "from feed_items" in s.lower()
    ]


def test_noop_mark_read_unread_and_mark_all_read_keep_cache_warm(p5_env, monkeypatch):
    """Zero-row mutations (already-read / already-unread / empty mark-all-read)
    must leave _saved_search_counts_cache warm with zero feed_items scans."""
    import app as app_mod

    r_create = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Unread", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    )
    s_id = r_create.json()["id"]

    # Warm the cache (it-1 is unread AI, it-3 is already read AI)
    r_warm = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r_warm.text, s_id) == 1
    assert 501 in app_mod._saved_search_counts_cache._store

    executed_sql = _trace_agg_queries(monkeypatch, app_mod)

    # 1. mark-read with already-read item 3 -> 0 rows changed
    r_mr = p5_env.post("/api/reader/mark-read", data={"ids": "3"})
    assert r_mr.status_code == 200
    assert r_mr.json()["count"] == 0
    assert _agg_scan_queries(executed_sql) == []

    # 2. mark-unread with already-unread item 1 -> 0 rows changed
    r_mu = p5_env.post("/api/reader/mark-unread", data={"ids": "1"})
    assert r_mu.status_code == 200
    assert r_mu.json()["count"] == 0
    assert _agg_scan_queries(executed_sql) == []

    # Next GET /reader hits warm cache with zero feed_items aggregate scans
    r_after = p5_env.get("/reader?view=all")
    assert r_after.status_code == 200
    assert _saved_search_badge(r_after.text, s_id) == 1
    assert _agg_scan_queries(executed_sql) == []

    # 3. Mark everything read, then call mark-all-read again (0 rows changed)
    assert p5_env.post("/api/reader/mark-all-read").json()["count"] == 2
    executed_sql.clear()
    r_mar2 = p5_env.post("/api/reader/mark-all-read")
    assert r_mar2.status_code == 200
    assert r_mar2.json()["count"] == 0
    assert _agg_scan_queries(executed_sql) == []

    r_after2 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r_after2.text, s_id) == 0
    assert _agg_scan_queries(executed_sql) == []


def test_unaffected_searches_stay_warm_and_read_deltas_stay_exact(p5_env, monkeypatch):
    """mark-read and single-item read toggles must not invalidate or rescan
    saved searches lacking is:read / is:unread, while updating read-dependent
    searches accurately via incremental delta."""
    import app as app_mod

    with database.get_db() as db:
        db.execute("UPDATE users SET plan = 'paid' WHERE id = 501")
        db.execute("UPDATE feeds SET mute_keywords = 'sponsored' WHERE id = 10")
        # Muted unread AI item (must never affect counts)
        db.execute(
            "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
            " VALUES (4, 10, 'it-4', 'AI Sponsored', 'Artificial intelligence', '', 0, 0, '2026-09-01 13:00:00')"
        )
        # Non-reader feed item (read_enabled=0, must never affect counts)
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled) VALUES (12, 501, 'Off Feed', 'https://off.example/rss', 0)"
        )
        db.execute(
            "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
            " VALUES (5, 12, 'it-5', 'AI Off', 'AI', '', 0, 0, '2026-09-01 14:00:00')"
        )

    s_all_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI All", "query": "AI"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_unread_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Unread", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_read_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Read", "query": "AI is:read"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_starred = p5_env.post(
        "/api/saved-searches",
        data={"name": "Starred AI", "query": "AI is:starred"},
        headers={"Accept": "application/json"},
    ).json()["id"]

    # Warm cache: it-1 (unread, starred, AI), it-2 (unread, no AI), it-3 (read, AI)
    r0 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r0.text, s_all_ai) == 2
    assert _saved_search_badge(r0.text, s_unread_ai) == 1
    assert _saved_search_badge(r0.text, s_read_ai) == 1
    assert _saved_search_badge(r0.text, s_starred) == 1

    executed_sql = _trace_agg_queries(monkeypatch, app_mod)

    # Mark-read muted item (4) and read_enabled=0 item (5) + real unread AI item (1)
    r_mr = p5_env.post("/api/reader/mark-read", data={"ids": "1,4,5,3"})
    assert r_mr.status_code == 200
    assert r_mr.json()["count"] == 3  # 1, 4, 5 changed; 3 was already read

    # Delta query ran scoped to i.id IN (...); next GET /reader does ZERO aggregate scans
    delta_queries = _agg_scan_queries(executed_sql)
    assert len(delta_queries) == 1
    assert "i.id in (" in delta_queries[0].lower()

    executed_sql.clear()
    r1 = p5_env.get("/reader?view=all")
    assert _agg_scan_queries(executed_sql) == []
    assert _saved_search_badge(r1.text, s_all_ai) == 2
    assert _saved_search_badge(r1.text, s_unread_ai) == 0
    assert _saved_search_badge(r1.text, s_read_ai) == 2
    assert _saved_search_badge(r1.text, s_starred) == 1

    # Single-item toggle read back to unread on item 1
    executed_sql.clear()
    r_tog = p5_env.post("/api/reader/1/read")
    assert r_tog.status_code == 200
    assert r_tog.json()["is_read"] is False

    executed_sql.clear()
    r2 = p5_env.get("/reader?view=all")
    assert _agg_scan_queries(executed_sql) == []
    assert _saved_search_badge(r2.text, s_all_ai) == 2
    assert _saved_search_badge(r2.text, s_unread_ai) == 1
    assert _saved_search_badge(r2.text, s_read_ai) == 1
    assert _saved_search_badge(r2.text, s_starred) == 1

    # Verify exact parity with GET /reader?saved=<id>
    for s_id, expected in ((s_all_ai, 2), (s_unread_ai, 1), (s_read_ai, 1), (s_starred, 1)):
        rs = p5_env.get(f"/reader?saved={s_id}")
        assert rs.text.count('class="reader-entry"') == expected


def test_only_unaffected_searches_do_zero_delta_queries_on_mark_read(p5_env, monkeypatch):
    """When no saved search uses is:read or is:unread, scroll mark-read does
    zero delta queries AND zero rescans on subsequent /reader loads."""
    import app as app_mod

    s_all_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI All", "query": "AI"},
        headers={"Accept": "application/json"},
    ).json()["id"]

    r0 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r0.text, s_all_ai) == 2

    executed_sql = _trace_agg_queries(monkeypatch, app_mod)

    assert p5_env.post("/api/reader/mark-read", data={"ids": "1,2"}).json()["count"] == 2
    assert _agg_scan_queries(executed_sql) == []

    r1 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r1.text, s_all_ai) == 2
    assert _agg_scan_queries(executed_sql) == []


def test_toggle_star_updates_starred_search_via_delta_only(p5_env, monkeypatch):
    """POST /api/reader/{item_id}/star updates is:starred searches via delta
    and leaves non-starred searches cached with zero rescans on GET /reader."""
    import app as app_mod

    s_starred_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "Starred AI", "query": "is:starred AI"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_starred_unread = p5_env.post(
        "/api/saved-searches",
        data={"name": "Starred Unread", "query": "is:starred is:unread"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_unread = p5_env.post(
        "/api/saved-searches",
        data={"name": "Unread All", "query": "is:unread"},
        headers={"Accept": "application/json"},
    ).json()["id"]

    # Warm cache: it-1 (unread, starred, AI), it-2 (unread, unstarred), it-3 (read, unstarred, AI)
    r0 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r0.text, s_starred_ai) == 1
    assert _saved_search_badge(r0.text, s_starred_unread) == 1
    assert _saved_search_badge(r0.text, s_unread) == 2

    executed_sql = _trace_agg_queries(monkeypatch, app_mod)

    # Star it-3 (read, AI) -> Starred AI becomes 2; Starred Unread stays 1; Unread All stays 2
    r_star = p5_env.post("/api/reader/3/star")
    assert r_star.status_code == 200
    assert r_star.json()["starred"] is True

    executed_sql.clear()
    r1 = p5_env.get("/reader?view=all")
    assert _agg_scan_queries(executed_sql) == []
    assert _saved_search_badge(r1.text, s_starred_ai) == 2
    assert _saved_search_badge(r1.text, s_starred_unread) == 1
    assert _saved_search_badge(r1.text, s_unread) == 2

    # Unstar it-1 (unread, AI) -> Starred AI becomes 1; Starred Unread becomes 0
    r_unstar = p5_env.post("/api/reader/1/star")
    assert r_unstar.status_code == 200
    assert r_unstar.json()["starred"] is False

    executed_sql.clear()
    r2 = p5_env.get("/reader?view=all")
    assert _agg_scan_queries(executed_sql) == []
    assert _saved_search_badge(r2.text, s_starred_ai) == 1
    assert _saved_search_badge(r2.text, s_starred_unread) == 0
    assert _saved_search_badge(r2.text, s_unread) == 2

    for s_id, expected in ((s_starred_ai, 1), (s_starred_unread, 0), (s_unread, 2)):
        rs = p5_env.get(f"/reader?saved={s_id}")
        assert rs.text.count('class="reader-entry"') == expected


def test_bulk_mark_all_read_marks_only_read_searches_dirty_and_prefilters_where(p5_env, monkeypatch):
    """When a bulk read-state change exceeds _SAVED_SEARCH_DELTA_LIMIT, only
    read-dependent searches are marked dirty and the next /reader load pushes
    shared is:unread into the outer WHERE clause."""
    import app as app_mod

    monkeypatch.setattr(app_mod, "_SAVED_SEARCH_DELTA_LIMIT", 1)

    s_all_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI All", "query": "AI"},
        headers={"Accept": "application/json"},
    ).json()["id"]
    s_unread_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Unread", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    ).json()["id"]

    # Warm cache
    r0 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r0.text, s_all_ai) == 2
    assert _saved_search_badge(r0.text, s_unread_ai) == 1

    # mark-all-read changes 2 items (> limit 1): only s_unread_ai should be dirty
    r_mar = p5_env.post("/api/reader/mark-all-read")
    assert r_mar.status_code == 200
    assert r_mar.json()["count"] == 2
    entry = app_mod._saved_search_counts_cache._store[501]
    assert entry.dirty_ids == {s_unread_ai}
    assert entry.counts[s_all_ai] == 2

    executed_sql = _trace_agg_queries(monkeypatch, app_mod)

    # Next GET /reader recomputes ONLY s_unread_ai with i.is_read = 0 pushed to outer WHERE
    r1 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r1.text, s_all_ai) == 2
    assert _saved_search_badge(r1.text, s_unread_ai) == 0

    agg = _agg_scan_queries(executed_sql)
    assert len(agg) == 1
    assert "c_0" in agg[0] and "c_1" not in agg[0]
    where_part = agg[0].lower().split("where", 1)[1]
    assert "i.is_read = 0" in where_part

    # Undo via mark-unread (2 items > limit 1) marks s_unread_ai dirty again and restores count
    r_mu = p5_env.post("/api/reader/mark-unread", data={"ids": "1,2"})
    assert r_mu.status_code == 200
    assert r_mu.json()["count"] == 2
    r2 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r2.text, s_all_ai) == 2
    assert _saved_search_badge(r2.text, s_unread_ai) == 1
    assert p5_env.get(f"/reader?saved={s_unread_ai}").text.count('class="reader-entry"') == 1


def test_stale_max_item_id_and_delta_clamp_at_zero(p5_env):
    """Inserting a new item forces a full recompute (stale max_item_id), and
    apply_deltas clamps negative adjustments at zero."""
    import app as app_mod

    s_unread_ai = p5_env.post(
        "/api/saved-searches",
        data={"name": "AI Unread", "query": "AI is:unread"},
        headers={"Accept": "application/json"},
    ).json()["id"]

    r0 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r0.text, s_unread_ai) == 1

    # Clamping at zero
    app_mod._saved_search_counts_cache.apply_deltas(501, {s_unread_ai: -99})
    assert app_mod._saved_search_counts_cache._store[501].counts[s_unread_ai] == 0

    # Insert a new unread AI item -> max_item_id increases -> full recompute
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
            " VALUES (99, 10, 'it-99', 'New AI Discovery', 'Fresh AI news', '', 0, 0, '2026-09-02 10:00:00')"
        )

    r1 = p5_env.get("/reader?view=all")
    assert _saved_search_badge(r1.text, s_unread_ai) == 2
    assert p5_env.get(f"/reader?saved={s_unread_ai}").text.count('class="reader-entry"') == 2


