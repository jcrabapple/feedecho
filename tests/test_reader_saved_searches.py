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

