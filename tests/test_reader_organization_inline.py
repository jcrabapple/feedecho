"""Tests for inline Reader organization flows:
- Empty folders visible in sidebar + actionable empty folder state
- Editable saved search queries via POST /api/saved-searches/{id}/update
- Reader muted phrases management via GET/POST /api/reader/mutes and #reader-mutes-dialog
"""

import re
import pytest
from fastapi.testclient import TestClient

import app as app_module
import database
import scheduler
import security
import settings
from app import app


def _saved_search_badge(html: str, s_id: int) -> int:
    m = re.search(
        r'href="/reader\?saved=%d(?:&amp;fulltext=1)?"' % s_id,
        html,
        re.S,
    )
    assert m, f"saved search {s_id} link not found in page"
    anchor = html[m.start(): html.find("</a>", m.end()) + 4]
    badge = re.search(r'class="reader-search-count"[^>]*>(\d+)</span>', anchor)
    return int(badge.group(1)) if badge else 0


@pytest.fixture()
def org_env(monkeypatch, tmp_path):
    db_file = tmp_path / "test_reader_org.db"
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    database.init_db()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, ?, ?)",
            (701, "u1@example.com", "fake", "paid"),
        )
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, ?, ?)",
            (702, "u2@example.com", "fake", "paid"),
        )
        db.execute(
            "INSERT INTO folders (id, user_id, name, position) VALUES (1, 701, 'Tech News', 1)"
        )
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled, folder_id, mute_keywords)"
            " VALUES (10, 701, 'Daring Fireball', 'https://df.example/rss', 1, 1, 'sponsored, crypto')"
        )
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled, folder_id, mute_keywords)"
            " VALUES (11, 701, 'Simon Willison', 'https://sw.example/rss', 1, NULL, 'Sponsored')"
        )
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled, folder_id, mute_keywords, deleted_at)"
            " VALUES (12, 701, 'Deleted Feed', 'https://del.example/rss', 1, NULL, 'ghost', '2026-01-01 00:00:00')"
        )
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url, read_enabled, folder_id, mute_keywords)"
            " VALUES (20, 702, 'Other User Feed', 'https://other.example/rss', 1, NULL, 'secret')"
        )
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (1, 10, 'df-1', 'Swift Concurrency Notes', 'Details on Swift 6', '', 0, 1, '2026-09-01 10:00:00')
            """
        )
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (2, 11, 'sw-1', 'SQLite FTS5 Guide', 'Local-first RSS with SQLite', '', 0, 0, '2026-09-01 11:00:00')
            """
        )
        db.execute(
            """
            INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)
            VALUES (3, 11, 'sw-2', 'Datasette Release', 'Datasette 1.0 highlights', '', 0, 0, '2026-09-01 12:00:00')
            """
        )

    c1 = TestClient(app)
    c1.cookies.set("feedecho_session", security.sign_session(701, "u1@example.com"))
    c2 = TestClient(app)
    c2.cookies.set("feedecho_session", security.sign_session(702, "u2@example.com"))
    return c1, c2


def test_empty_folder_visible_in_sidebar_and_actionable_empty_state(org_env):
    client, _ = org_env

    # Create a new empty folder
    r_create = client.post(
        "/api/folders",
        data={"name": "Design Systems", "next": "reader"},
        headers={"Accept": "application/json"},
    )
    assert r_create.status_code == 200
    folder_id = r_create.json()["id"]

    # Empty folder appears immediately in /reader sidebar with 0 badge, Assign feeds, Rename, Delete
    r_page = client.get("/reader")
    assert r_page.status_code == 200
    html = r_page.text
    assert f'data-folder-id="{folder_id}"' in html
    assert "Design Systems" in html
    assert 'class="reader-folder-empty-count"' in html
    assert f'onclick="readerOpenManageModal({folder_id}, this)"' in html
    assert f'aria-label="Rename Design Systems folder"' in html
    assert f'aria-label="Delete Design Systems folder"' in html

    # Navigating to the empty folder shows actionable empty state
    r_folder = client.get(f"/reader?folder={folder_id}")
    assert r_folder.status_code == 200
    f_html = r_folder.text
    assert 'No feeds in "Design Systems" yet' in f_html
    assert f'onclick="readerOpenManageModal({folder_id}, this)"' in f_html
    assert f'onclick="readerOpenAddFeed({folder_id}, this)"' in f_html


def test_saved_search_update_endpoint_and_ui(org_env):
    client, other_client = org_env

    r_create = client.post(
        "/api/saved-searches",
        data={"name": "SQLite News", "query": "SQLite"},
        headers={"Accept": "application/json"},
    )
    assert r_create.status_code == 200
    s_id = r_create.json()["id"]

    r_other = client.post(
        "/api/saved-searches",
        data={"name": "Swift Updates", "query": "Swift"},
        headers={"Accept": "application/json"},
    )
    assert r_other.status_code == 200

    # Initial page load populates cache (SQLite matches 1 item) and renders editable modal + Edit banner button
    r_before = client.get(f"/reader?saved={s_id}")
    assert r_before.status_code == 200
    html_before = r_before.text
    assert _saved_search_badge(html_before, s_id) == 1
    assert "SQLite FTS5 Guide" in html_before
    assert "Datasette Release" not in html_before
    assert 'id="manage-search-query-display"' in html_before
    assert 'id="manage-search-query-display" class="manage-search-readonly" readonly' not in html_before
    assert ">Save changes</button>" in html_before
    assert f'aria-label="Edit saved search SQLite News">Edit</button>' in html_before

    # Validation errors on /update
    assert client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "   ", "query": "SQLite"},
        headers={"Accept": "application/json"},
    ).status_code == 400
    assert client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "SQLite News", "query": "   "},
        headers={"Accept": "application/json"},
    ).status_code == 400
    assert client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "SQLite News", "query": "a" * 501},
        headers={"Accept": "application/json"},
    ).status_code == 400
    assert client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "Swift Updates", "query": "SQLite"},
        headers={"Accept": "application/json"},
    ).status_code == 409

    # Tenant isolation
    assert other_client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "Hijacked", "query": "SQLite"},
        headers={"Accept": "application/json"},
    ).status_code == 404

    # Valid update changes both name and query and invalidates saved-search counts cache
    assert 701 in app_module._saved_search_counts_cache._store
    r_upd = client.post(
        f"/api/saved-searches/{s_id}/update",
        data={"name": "Simon Feed", "query": "feed:simon"},
        headers={"Accept": "application/json"},
    )
    assert r_upd.status_code == 200
    assert r_upd.json() == {"success": True, "id": s_id, "name": "Simon Feed", "query": "feed:simon"}
    assert 701 not in app_module._saved_search_counts_cache._store

    # Reloading reflects updated name, query, count (2 items in Simon Willison), and matching results
    r_after = client.get(f"/reader?saved={s_id}")
    assert r_after.status_code == 200
    html_after = r_after.text
    assert _saved_search_badge(html_after, s_id) == 2
    assert "Simon Feed" in html_after
    assert "SQLite FTS5 Guide" in html_after
    assert "Datasette Release" in html_after

    # Backward-compatible /rename still works
    r_ren = client.post(
        f"/api/saved-searches/{s_id}/rename",
        data={"name": "Simon Only"},
        headers={"Accept": "application/json"},
    )
    assert r_ren.status_code == 200
    assert r_ren.json()["name"] == "Simon Only"


def test_reader_mutes_api_and_modal_markup(org_env):
    client, other_client = org_env

    # GET /api/reader/mutes aggregates case-insensitively across non-deleted feeds of current user
    r_list = client.get("/api/reader/mutes", headers={"Accept": "application/json"})
    assert r_list.status_code == 200
    data = r_list.json()
    phrases = {m["phrase"].casefold(): m for m in data["mutes"]}
    assert set(phrases.keys()) == {"crypto", "sponsored"}
    # 'sponsored' is on both feeds 10 and 11; 'ghost' (deleted) and 'secret' (other user) excluded
    assert set(phrases["sponsored"]["feed_ids"]) == {10, 11}
    assert phrases["crypto"]["feed_ids"] == [10]
    assert {f["id"] for f in data["read_feeds"]} == {10, 11}

    # Sidebar renders Muted phrases button with count (2) and #reader-mutes-dialog
    r_page = client.get("/reader")
    assert r_page.status_code == 200
    html = r_page.text
    assert 'id="reader-mutes-btn"' in html
    assert "Muted phrases" in html
    assert "(2)" in html
    assert 'id="reader-mutes-dialog"' in html

    # POST /api/reader/mutes validation
    assert client.post("/api/reader/mutes", data={"phrase": "   ", "scope": "all"}).status_code == 400
    assert client.post("/api/reader/mutes", data={"phrase": "a" * 61, "scope": "all"}).status_code == 400
    assert client.post("/api/reader/mutes", data={"phrase": "foo, bar", "scope": "all"}).status_code == 400
    assert client.post("/api/reader/mutes", data={"phrase": "deal", "scope": "feed", "feed_id": ""}).status_code == 400
    # Cross-user feed_id rejected with 404
    assert client.post("/api/reader/mutes", data={"phrase": "deal", "scope": "feed", "feed_id": "20"}).status_code == 404

    # Add mute across all read-enabled feeds -> hides Datasette Release and invalidates cache
    r_add = client.post(
        "/api/reader/mutes",
        data={"phrase": "Datasette", "scope": "all"},
        headers={"Accept": "application/json"},
    )
    assert r_add.status_code == 200
    assert set(r_add.json()["affected_feed_ids"]) == {10, 11}
    assert "Datasette Release" not in client.get("/reader").text

    # Unmute from a single feed (10) leaves it active on feed 11
    r_unmute_one = client.post(
        "/api/reader/unmute",
        data={"phrase": "Datasette", "feed_ids": "10"},
        headers={"Accept": "application/json"},
    )
    assert r_unmute_one.status_code == 200
    mutes_mid = {m["phrase"].casefold(): m for m in client.get("/api/reader/mutes").json()["mutes"]}
    assert mutes_mid["datasette"]["feed_ids"] == [11]

    # Unmute from remaining feed (11) removes it completely and restores Datasette Release
    r_unmute_rest = client.post(
        "/api/reader/unmute",
        data={"phrase": "Datasette", "feed_ids": "11"},
        headers={"Accept": "application/json"},
    )
    assert r_unmute_rest.status_code == 200
    mutes_after = {m["phrase"].casefold(): m for m in client.get("/api/reader/mutes").json()["mutes"]}
    assert "datasette" not in mutes_after
    assert "Datasette Release" in client.get("/reader").text

    # Other user only sees their own mutes
    other_mutes = other_client.get("/api/reader/mutes").json()["mutes"]
    assert [m["phrase"] for m in other_mutes] == ["secret"]
