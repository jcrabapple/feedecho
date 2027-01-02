"""Tests for reader folders (Phase 1.1)."""

import re
import pytest
from fastapi.testclient import TestClient

import app as app_module
import database
import settings
from app import app


@pytest.fixture
def folder_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-folders.db")
    database.init_db()
    import scheduler

    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled, user_id) VALUES (?, ?, 1, 1)",
            ("Tech News", "https://example.com/tech"),
        )
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled, user_id) VALUES (?, ?, 1, 1)",
            ("Science", "https://example.com/science"),
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, published_at, is_read)"
            " VALUES (1, 't1', 'Tech Post 1', '2026-01-01 10:00:00', 0)"
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, published_at, is_read)"
            " VALUES (2, 's1', 'Science Post 1', '2026-01-01 11:00:00', 0)"
        )
    return settings


def test_folder_crud(folder_env):
    client = TestClient(app)

    # Create folder
    r = client.post("/api/folders", data={"name": "News"}, follow_redirects=False)
    assert r.status_code == 303
    with database.get_db() as db:
        fol = db.execute("SELECT * FROM folders WHERE name = 'News'").fetchone()
    assert fol is not None
    folder_id = fol["id"]

    # Duplicate name -> 409
    r_dup = client.post("/api/folders", data={"name": "news"})
    assert r_dup.status_code == 409

    # Rename
    r_ren = client.post(f"/api/folders/{folder_id}/rename", data={"name": "Tech & News"}, follow_redirects=False)
    assert r_ren.status_code == 303
    with database.get_db() as db:
        fol = db.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
    assert fol["name"] == "Tech & News"

    # Set feed folder
    r_assign = client.post("/api/feeds/1/folder", data={"folder_id": str(folder_id)})
    assert r_assign.status_code == 200
    with database.get_db() as db:
        f = db.execute("SELECT folder_id FROM feeds WHERE id = 1").fetchone()
    assert f["folder_id"] == folder_id

    # Unassign feed folder
    r_unassign = client.post("/api/feeds/1/folder", data={"folder_id": ""})
    assert r_unassign.status_code == 200
    with database.get_db() as db:
        f = db.execute("SELECT folder_id FROM feeds WHERE id = 1").fetchone()
    assert f["folder_id"] is None

    # Re-assign and delete folder -> feed folder_id becomes NULL, feeds survive
    client.post("/api/feeds/1/folder", data={"folder_id": str(folder_id)})
    r_del = client.post(f"/api/folders/{folder_id}/delete", follow_redirects=False)
    assert r_del.status_code == 303
    with database.get_db() as db:
        fol = db.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
        f = db.execute("SELECT folder_id FROM feeds WHERE id = 1").fetchone()
    assert fol is None
    assert f["folder_id"] is None


def test_folder_authz_isolation(folder_env):
    """Users cannot edit, delete, or assign folders belonging to another user."""
    with database.get_db() as db:
        # Create folder for user 2
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (2, 'Other User Folder', 1)")
        other_fol_id = db.execute("SELECT id FROM folders WHERE user_id = 2").fetchone()["id"]

    client = TestClient(app)  # executes as user 1

    assert client.post(f"/api/folders/{other_fol_id}/rename", data={"name": "Hacked"}).status_code == 404
    assert client.post(f"/api/folders/{other_fol_id}/delete").status_code == 404
    assert client.post("/api/feeds/1/folder", data={"folder_id": str(other_fol_id)}).status_code == 404


def test_reader_folder_filtering_and_query_operator(folder_env):
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Computing', 1)")
        fid = db.execute("SELECT id FROM folders WHERE name = 'Computing'").fetchone()["id"]
        db.execute("UPDATE feeds SET folder_id = ? WHERE id = 1", (fid,))

    client = TestClient(app)

    # 1. folder= param filtering
    r_folder = client.get(f"/reader?view=all&folder={fid}")
    assert r_folder.status_code == 200
    assert "Tech Post 1" in r_folder.text
    assert "Science Post 1" not in r_folder.text

    # 2. folder: operator in search query
    r_op = client.get("/reader?q=folder:comput")
    assert r_op.status_code == 200
    assert "Tech Post 1" in r_op.text
    assert "Science Post 1" not in r_op.text


def test_reader_mark_folder_read(folder_env):
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Science Group', 1)")
        fid = db.execute("SELECT id FROM folders WHERE name = 'Science Group'").fetchone()["id"]
        db.execute("UPDATE feeds SET folder_id = ? WHERE id = 2", (fid,))

    client = TestClient(app)
    r = client.post("/api/reader/mark-all-read", data={"folder_id": fid})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 1

    with database.get_db() as db:
        # Feed 2 (Science) item read state updated
        sci = db.execute("SELECT is_read FROM feed_items WHERE id = 2").fetchone()
        tech = db.execute("SELECT is_read FROM feed_items WHERE id = 1").fetchone()
    assert sci["is_read"] == 1
    assert tech["is_read"] == 0


def _create_saved_search(client, name, query):
    r = client.post(
        "/api/saved-searches",
        data={"name": name, "query": query},
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _saved_search_badge(html: str, s_id: int) -> int:
    """Extract the sidebar count badge for one saved search's link.

    Strict to ``reader-search-count`` (the muted total-match styling);
    scoped to the saved search's own <a> block so a per-feed unread badge
    with the same digits can never satisfy this check.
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


def test_rename_folder_invalidates_saved_search_counts_cache(folder_env):
    """Bug review 2026-09-09 finding #14: renaming a folder that a saved
    search filters on (folder:<name>) must invalidate the cached counts
    immediately, not just on TTL expiry."""
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Computing', 1)")
        fid = db.execute("SELECT id FROM folders WHERE name = 'Computing'").fetchone()["id"]
        db.execute("UPDATE feeds SET folder_id = ? WHERE id = 1", (fid,))

    client = TestClient(app)
    s_id = _create_saved_search(client, "Computing Folder", "folder:computing")

    # Populate the cache: "folder:computing" matches Tech Post 1 (feed 1).
    r1 = client.get(f"/reader?saved={s_id}")
    assert _saved_search_badge(r1.text, s_id) == 1
    assert 1 in app_module._saved_search_counts_cache._store

    # Rename the folder so "folder:computing" no longer matches anything.
    r_ren = client.post(f"/api/folders/{fid}/rename", data={"name": "Renamed"}, follow_redirects=False)
    assert r_ren.status_code == 303

    # The cache entry must be gone so the next read recomputes...
    assert 1 not in app_module._saved_search_counts_cache._store
    # ...and the recomputed count must reflect the rename immediately (0
    # matches now; a 0 count renders no badge span at all).
    r2 = client.get(f"/reader?saved={s_id}")
    assert r2.status_code == 200
    assert _saved_search_badge(r2.text, s_id) == 0
    cached = app_module._saved_search_counts_cache._store[1]
    assert cached[2][s_id] == 0


def test_set_feed_folder_invalidates_saved_search_counts_cache(folder_env):
    """Moving a feed into/out of a folder changes folder:<name> saved-search
    membership, so it must invalidate the counts cache too."""
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Computing', 1)")
        fid = db.execute("SELECT id FROM folders WHERE name = 'Computing'").fetchone()["id"]

    client = TestClient(app)
    s_id = _create_saved_search(client, "Computing Folder", "folder:computing")

    # No feed is in the folder yet.
    r1 = client.get(f"/reader?saved={s_id}")
    assert r1.status_code == 200
    assert _saved_search_badge(r1.text, s_id) == 0
    assert app_module._saved_search_counts_cache._store[1][2][s_id] == 0

    # Move feed 1 (Tech Post 1, unread) into the folder.
    r_assign = client.post("/api/feeds/1/folder", data={"folder_id": str(fid)})
    assert r_assign.status_code == 200

    assert 1 not in app_module._saved_search_counts_cache._store
    r2 = client.get(f"/reader?saved={s_id}")
    assert _saved_search_badge(r2.text, s_id) == 1


def test_delete_folder_invalidates_saved_search_counts_cache(folder_env):
    """Deleting a folder that a saved search filters on must invalidate the
    counts cache immediately."""
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Computing', 1)")
        fid = db.execute("SELECT id FROM folders WHERE name = 'Computing'").fetchone()["id"]
        db.execute("UPDATE feeds SET folder_id = ? WHERE id = 1", (fid,))

    client = TestClient(app)
    s_id = _create_saved_search(client, "Computing Folder", "folder:computing")

    r1 = client.get(f"/reader?saved={s_id}")
    assert _saved_search_badge(r1.text, s_id) == 1
    assert 1 in app_module._saved_search_counts_cache._store

    r_del = client.post(f"/api/folders/{fid}/delete", follow_redirects=False)
    assert r_del.status_code == 303

    assert 1 not in app_module._saved_search_counts_cache._store
    r2 = client.get(f"/reader?saved={s_id}")
    assert r2.status_code == 200
    assert _saved_search_badge(r2.text, s_id) == 0
    assert app_module._saved_search_counts_cache._store[1][2][s_id] == 0


def test_import_opml_invalidates_saved_search_counts_cache(folder_env):
    """OPML import can create folders and feeds that saved searches filter on,
    so it must invalidate the counts cache."""
    client = TestClient(app)
    s_id = _create_saved_search(client, "Imported Folder", "folder:imported")

    r1 = client.get(f"/reader?saved={s_id}")
    assert r1.status_code == 200
    assert 1 in app_module._saved_search_counts_cache._store
    assert app_module._saved_search_counts_cache._store[1][2][s_id] == 0

    opml = (
        '<?xml version="1.0"?><opml version="2.0"><body>'
        '<outline text="Imported">'
        '  <outline text="New Feed" xmlUrl="https://example.com/new.xml"/>'
        '</outline>'
        '</body></opml>'
    )
    r_import = client.post("/api/feeds/opml", data={"opml": opml}, follow_redirects=False)
    assert r_import.status_code == 303
    assert 1 not in app_module._saved_search_counts_cache._store


def test_add_feed_with_reader_enabled_returns_to_reader(folder_env, monkeypatch):
    monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)
    client = TestClient(app)

    r = client.post(
        "/api/feeds",
        data={
            "name": "Reader Inline Feed",
            "url": "https://example.com/inline.xml",
            "reader_enabled": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/reader"

    with database.get_db() as db:
        row = db.execute(
            "SELECT name, read_enabled FROM feeds WHERE url = ?",
            ("https://example.com/inline.xml",),
        ).fetchone()
    assert row is not None
    assert row["name"] == "Reader Inline Feed"
    assert row["read_enabled"] == 1

    # Feed immediately appears in /reader sidebar
    reader_resp = client.get("/reader")
    assert reader_resp.status_code == 200
    assert "Reader Inline Feed" in reader_resp.text


def test_add_feed_and_folder_endpoints_support_json_and_reader_redirect(
    folder_env, monkeypatch
):
    monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)
    client = TestClient(app)

    # Create folder with Accept: application/json
    r_fol = client.post(
        "/api/folders",
        data={"name": "Inline Folder", "next": "reader"},
        headers={"Accept": "application/json"},
    )
    assert r_fol.status_code == 200
    fol_data = r_fol.json()
    assert fol_data["success"] is True
    assert fol_data["name"] == "Inline Folder"
    fol_id = fol_data["id"]

    # Duplicate folder returns 409 JSON detail
    r_dup = client.post(
        "/api/folders",
        data={"name": "inline folder"},
        headers={"Accept": "application/json"},
    )
    assert r_dup.status_code == 409
    assert "detail" in r_dup.json()

    # Rename folder with Accept: application/json
    r_ren = client.post(
        f"/api/folders/{fol_id}/rename",
        data={"name": "Renamed Inline", "next": "reader"},
        headers={"Accept": "application/json"},
    )
    assert r_ren.status_code == 200
    assert r_ren.json() == {"success": True, "id": fol_id, "name": "Renamed Inline"}

    # Rename folder with form submit next=reader redirects to /reader
    r_ren_redir = client.post(
        f"/api/folders/{fol_id}/rename",
        data={"name": "Renamed Again", "next": "reader"},
        follow_redirects=False,
    )
    assert r_ren_redir.status_code == 303
    assert r_ren_redir.headers["location"] == "/reader"

    # Add feed with Accept: application/json and reader_enabled=1
    r_feed = client.post(
        "/api/feeds",
        data={
            "name": "JSON Reader Feed",
            "url": "https://example.com/json-feed.xml",
            "folder_id": str(fol_id),
            "reader_enabled": "1",
        },
        headers={"Accept": "application/json"},
    )
    assert r_feed.status_code == 200
    feed_data = r_feed.json()
    assert feed_data["success"] is True
    assert feed_data["read_enabled"] is True
    assert feed_data["folder_id"] == fol_id

    # Move feed with next=reader form submit redirects to /reader
    r_move = client.post(
        f"/api/feeds/{feed_data['id']}/folder",
        data={"folder_id": "", "next": "reader"},
        follow_redirects=False,
    )
    assert r_move.status_code == 303
    assert r_move.headers["location"] == "/reader"


_BROWSER_HTML_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def test_folder_html_form_errors_redirect_with_inline_alerts(folder_env):
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'News', 1)")
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Tech', 2)")
        news_id = db.execute("SELECT id FROM folders WHERE name = 'News'").fetchone()["id"]

    client = TestClient(app)

    # 1. Blank create from /feeds redirects to /feeds?folder_error=invalid_name
    r_blank = client.post(
        "/api/folders",
        data={"name": "   "},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_blank.status_code == 303
    assert r_blank.headers["location"] == "/feeds?folder_error=invalid_name"
    feeds_page = client.get(r_blank.headers["location"], headers=_BROWSER_HTML_HEADERS)
    assert feeds_page.status_code == 200
    assert '<details class="account-section" open>' in feeds_page.text
    assert 'role="alert">Folder name must be between 1 and 60 characters</div>' in feeds_page.text

    # 2. Duplicate create from /feeds redirects to /feeds?folder_error=duplicate
    r_dup = client.post(
        "/api/folders",
        data={"name": "news"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_dup.status_code == 303
    assert r_dup.headers["location"] == "/feeds?folder_error=duplicate"
    feeds_dup = client.get(r_dup.headers["location"], headers=_BROWSER_HTML_HEADERS)
    assert feeds_dup.status_code == 200
    assert 'role="alert">Folder already exists</div>' in feeds_dup.text

    # 3. Duplicate create from /reader?manage=1 redirects back to modal with error
    r_reader_dup = client.post(
        "/api/folders",
        data={"name": "NEWS", "return_to": "/reader?manage=1"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_reader_dup.status_code == 303
    assert r_reader_dup.headers["location"] == "/reader?manage=1&folder_error=duplicate"
    reader_dup = client.get(r_reader_dup.headers["location"], headers=_BROWSER_HTML_HEADERS)
    assert reader_dup.status_code == 200
    assert 'role="alert">Folder already exists</div>' in reader_dup.text

    # 4. Empty return_to with next=reader redirects to /reader?manage=1&folder_error=...
    r_next_reader = client.post(
        "/api/folders",
        data={"name": "   ", "next": "reader"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_next_reader.status_code == 303
    assert r_next_reader.headers["location"] == "/reader?manage=1&folder_error=invalid_name"

    # 5. Untrusted return_to falls back to /feeds
    r_evil = client.post(
        "/api/folders",
        data={"name": "   ", "return_to": "https://evil.example/phish"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_evil.status_code == 303
    assert r_evil.headers["location"] == "/feeds?folder_error=invalid_name"

    # 6. Blank rename from /feeds
    r_ren_blank = client.post(
        f"/api/folders/{news_id}/rename",
        data={"name": "   "},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_ren_blank.status_code == 303
    assert r_ren_blank.headers["location"] == "/feeds?folder_error=invalid_name"

    # 7. Duplicate rename from /reader?manage=1
    r_ren_dup = client.post(
        f"/api/folders/{news_id}/rename",
        data={"name": "tech", "return_to": "/reader?manage=1"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_ren_dup.status_code == 303
    assert r_ren_dup.headers["location"] == "/reader?manage=1&folder_error=duplicate"
    reader_ren_dup = client.get(r_ren_dup.headers["location"], headers=_BROWSER_HTML_HEADERS)
    assert reader_ren_dup.status_code == 200
    assert 'role="alert">Folder already exists</div>' in reader_ren_dup.text

    # 8. Missing folder rename from /reader?manage=1
    r_ren_missing = client.post(
        "/api/folders/999999/rename",
        data={"name": "Valid Name", "return_to": "/reader?manage=1"},
        headers=_BROWSER_HTML_HEADERS,
        follow_redirects=False,
    )
    assert r_ren_missing.status_code == 303
    assert r_ren_missing.headers["location"] == "/reader?manage=1&folder_error=not_found"
    reader_missing = client.get(r_ren_missing.headers["location"], headers=_BROWSER_HTML_HEADERS)
    assert reader_missing.status_code == 200
    assert 'role="alert">Folder not found</div>' in reader_missing.text


def test_folder_error_query_param_ignores_unknown_values(folder_env):
    client = TestClient(app)

    r_feeds = client.get(
        "/feeds?folder_error=<script>alert(1)</script>",
        headers=_BROWSER_HTML_HEADERS,
    )
    assert r_feeds.status_code == 200
    assert "<script>alert(1)</script>" not in r_feeds.text
    assert '<details class="account-section" open>' not in r_feeds.text

    r_reader = client.get(
        "/reader?manage=1&folder_error=untrusted_error_code",
        headers=_BROWSER_HTML_HEADERS,
    )
    assert r_reader.status_code == 200
    assert "untrusted_error_code" not in r_reader.text


@pytest.mark.parametrize("headers", [{"Accept": "application/json"}, {}])
def test_folder_api_and_default_requests_still_return_http_error_statuses(folder_env, headers):
    with database.get_db() as db:
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'News', 1)")
        db.execute("INSERT INTO folders (user_id, name, position) VALUES (1, 'Tech', 2)")
        news_id = db.execute("SELECT id FROM folders WHERE name = 'News'").fetchone()["id"]

    client = TestClient(app)

    r_create_blank = client.post("/api/folders", data={"name": "   "}, headers=headers)
    assert r_create_blank.status_code == 400
    assert "detail" in r_create_blank.json()

    r_create_dup = client.post("/api/folders", data={"name": "news"}, headers=headers)
    assert r_create_dup.status_code == 409
    assert "detail" in r_create_dup.json()

    r_rename_blank = client.post(
        f"/api/folders/{news_id}/rename", data={"name": "   "}, headers=headers
    )
    assert r_rename_blank.status_code == 400
    assert "detail" in r_rename_blank.json()

    r_rename_missing = client.post(
        "/api/folders/999999/rename", data={"name": "Valid"}, headers=headers
    )
    assert r_rename_missing.status_code == 404
    assert "detail" in r_rename_missing.json()

    r_rename_dup = client.post(
        f"/api/folders/{news_id}/rename", data={"name": "tech"}, headers=headers
    )
    assert r_rename_dup.status_code == 409
    assert "detail" in r_rename_dup.json()


