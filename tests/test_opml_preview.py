"""Tests for inline OPML preview, on-demand health check, and selective feed commit."""

import pytest
from fastapi.testclient import TestClient

import app as app_module
import database
import scheduler
import security
import settings
from app import app


@pytest.fixture
def opml_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "opml_preview.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
            ("Existing Feed", "https://example.com/existing.xml"),
        )
    return settings


class TestOpmlPreviewUI:
    def test_feeds_page_has_header_import_button_and_inline_drawer(self, opml_env):
        with TestClient(app) as c:
            r = c.get("/feeds")
        assert r.status_code == 200
        html = r.text
        assert 'id="open-opml-import-btn"' in html
        assert "Import OPML" in html
        assert 'id="opml-import-drawer"' in html
        assert 'id="opml-preview-table"' in html
        assert 'id="opml-health-btn"' in html
        assert 'id="opml-commit-btn"' in html
        assert 'href="/settings"' in html


class TestOpmlPreviewEndpoint:
    def test_preview_classifies_feeds_and_writes_nothing_to_db(self, opml_env):
        opml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<opml version="2.0"><body>'
            '<outline text="Django">'
            '  <outline text="Django News" xmlUrl="https://example.com/django-news.xml"/>'
            '  <outline text="Existing Dup" xmlUrl="https://example.com/existing.xml"/>'
            '  <outline text="In-File Dup" xmlUrl="https://example.com/django-news.xml"/>'
            '</outline>'
            '<outline text="Bad Scheme" xmlUrl="ftp://example.com/feed.xml"/>'
            '<outline text="SSRF Loopback" xmlUrl="http://127.0.0.1/secret.xml"/>'
            '<outline text="Standalone" xmlUrl="https://example.com/standalone.xml"/>'
            "</body></opml>"
        )
        with TestClient(app) as c:
            r = c.post(
                "/api/feeds/opml/preview",
                files={"file": ("subs.opml", opml.encode("utf-8"), "text/x-opml")},
            )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["filename"] == "subs.opml"
        assert data["total"] == 6
        assert data["counts"] == {"ready": 2, "duplicate": 2, "invalid": 2}
        assert data["quota"]["unlimited"] is True

        by_title = {f["title"]: f for f in data["feeds"]}
        assert by_title["Django News"]["status"] == "ready"
        assert by_title["Django News"]["folder"] == "Django"
        assert by_title["Standalone"]["status"] == "ready"
        assert by_title["Standalone"]["folder"] == ""
        assert by_title["Existing Dup"]["status"] == "duplicate"
        assert by_title["In-File Dup"]["status"] == "duplicate"
        assert by_title["Bad Scheme"]["status"] == "invalid"
        assert by_title["SSRF Loopback"]["status"] == "invalid"

        # Preview must NOT write any feeds or folders to the database.
        with database.get_db() as db:
            feed_count = db.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
            folder_count = db.execute("SELECT COUNT(*) AS c FROM folders").fetchone()["c"]
        assert feed_count == 1
        assert folder_count == 0

    def test_preview_structured_json_errors(self, opml_env):
        with TestClient(app) as c:
            # Missing input
            r_missing = c.post("/api/feeds/opml/preview", data={})
            assert r_missing.status_code == 400
            assert r_missing.json()["ok"] is False
            assert r_missing.json()["error"]

            # Empty file
            r_empty = c.post(
                "/api/feeds/opml/preview",
                files={"file": ("empty.opml", b"   \n", "text/xml")},
            )
            assert r_empty.status_code == 400
            assert "empty" in r_empty.json()["error"].lower()

            # Non-UTF-8 file
            r_utf8 = c.post(
                "/api/feeds/opml/preview",
                files={"file": ("bad.opml", b"\xff\xfe<opml/>", "text/xml")},
            )
            assert r_utf8.status_code == 400
            assert "utf-8" in r_utf8.json()["error"].lower()

            # DOCTYPE rejection
            r_dtd = c.post(
                "/api/feeds/opml/preview",
                data={"opml": '<!DOCTYPE opml [<!ENTITY a "x">]><opml><body></body></opml>'},
            )
            assert r_dtd.status_code == 400
            assert "doctype" in r_dtd.json()["error"].lower()

            # Malformed XML
            r_xml = c.post("/api/feeds/opml/preview", data={"opml": "<opml><body><unclosed>"})
            assert r_xml.status_code == 400
            assert "invalid opml xml" in r_xml.json()["error"].lower()

            # Oversized (> 2 MB)
            big = b"a" * 2_000_005
            r_big = c.post(
                "/api/feeds/opml/preview",
                files={"file": ("huge.opml", big, "text/xml")},
            )
            assert r_big.status_code == 400
            assert "2 mb" in r_big.json()["error"].lower()


class TestOpmlHealthEndpoint:
    def test_health_probes_selected_urls_and_enforces_ssrf(self, opml_env, monkeypatch):
        def fake_fetch_feed(url: str):
            if url == "https://example.com/good.xml":
                return {"title": "Good Feed", "type": "rss", "items": [{"id": "1", "title": "Hi"}]}
            raise RuntimeError("HTTP 503 Service Unavailable")

        monkeypatch.setattr(app_module, "fetch_feed", fake_fetch_feed)

        with TestClient(app) as c:
            r = c.post(
                "/api/feeds/opml/health",
                json={
                    "urls": [
                        "https://example.com/good.xml",
                        "https://example.com/broken.xml",
                        "http://127.0.0.1/private.xml",
                    ]
                },
            )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        res = data["results"]
        assert res["https://example.com/good.xml"]["ok"] is True
        assert res["https://example.com/good.xml"]["item_count"] == 1
        assert res["https://example.com/broken.xml"]["ok"] is False
        assert res["https://example.com/broken.xml"]["error"] == "Could not reach feed"
        assert res["http://127.0.0.1/private.xml"]["ok"] is False

    def test_health_rejects_empty_list(self, opml_env):
        with TestClient(app) as c:
            r = c.post("/api/feeds/opml/health", json={"urls": []})
        assert r.status_code == 400
        assert r.json()["ok"] is False


class TestOpmlCommitEndpoint:
    def test_commit_inserts_only_selected_feeds_and_referenced_folders(self, opml_env):
        with TestClient(app) as c:
            r = c.post(
                "/api/feeds/opml/commit",
                json={
                    "feeds": [
                        {"title": "Django News", "url": "https://example.com/django.xml", "folder": "Django"},
                        {"title": "Existing", "url": "https://example.com/existing.xml", "folder": "UnusedDupFolder"},
                        {"title": "Bad", "url": "ftp://example.com/bad.xml", "folder": "UnusedBadFolder"},
                    ]
                },
            )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["counts"] == {"imported": 1, "duplicate": 1, "invalid": 1, "capped": 0}
        statuses = {item["title"]: item["status"] for item in data["results"]}
        assert statuses == {"Django News": "imported", "Existing": "duplicate", "Bad": "invalid"}

        with database.get_db() as db:
            feeds = {r["url"]: r for r in db.execute("SELECT * FROM feeds WHERE deleted_at IS NULL").fetchall()}
            folders = [r["name"] for r in db.execute("SELECT name FROM folders").fetchall()]

        assert "https://example.com/django.xml" in feeds
        # Only the folder for the imported feed was created; no empty folders for duplicate/invalid feeds.
        assert folders == ["Django"]


@pytest.mark.multi
class TestOpmlPreviewMultiQuota:
    def test_trial_quota_and_selective_commit(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "test-session-secret-0123456789abcdef0123456789")
        monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef0123456789")
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "opml_multi.db")
        database.init_db()
        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

        uid = 201
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended)"
                " VALUES (?, 'trial@example.com', '', 'trial', 0, 0)",
                (uid,),
            )
        token = security.sign_session(uid, "trial@example.com", 0)

        outlines = "".join(
            f'<outline text="Folder{i}"><outline text="Feed {i}" xmlUrl="https://example.com/f{i}.xml"/></outline>'
            for i in range(1, 11)
        )
        opml = f'<?xml version="1.0"?><opml version="2.0"><body>{outlines}</body></opml>'

        c = TestClient(app)
        c.cookies.set("feedecho_session", token)

        r_prev = c.post("/api/feeds/opml/preview", data={"opml": opml})
        assert r_prev.status_code == 200
        prev = r_prev.json()
        assert prev["counts"]["ready"] == 10
        assert prev["quota"]["plan"] == "trial"
        assert prev["quota"]["max_feeds"] == 5
        assert prev["quota"]["remaining_slots"] == 5
        assert prev["quota"]["unlimited"] is False
        assert prev["quota"]["upgrade_url"] == "/settings"

        # Submitting 6 feeds on a 5-feed trial plan imports 5 and caps the 6th without creating Folder6.
        selected = [
            {"title": f["title"], "url": f["url"], "folder": f["folder"]}
            for f in prev["feeds"][:6]
        ]
        r_commit = c.post("/api/feeds/opml/commit", json={"feeds": selected})
        assert r_commit.status_code == 200
        commit = r_commit.json()
        assert commit["counts"] == {"imported": 5, "duplicate": 0, "invalid": 0, "capped": 1}
        assert commit["quota"]["remaining_slots"] == 0

        with database.get_db() as db:
            folders = {r["name"] for r in db.execute("SELECT name FROM folders WHERE user_id = ?", (uid,)).fetchall()}
            feeds = db.execute("SELECT COUNT(*) AS c FROM feeds WHERE user_id = ? AND deleted_at IS NULL", (uid,)).fetchone()["c"]
        assert feeds == 5
        assert folders == {"Folder1", "Folder2", "Folder3", "Folder4", "Folder5"}
        assert "Folder6" not in folders
