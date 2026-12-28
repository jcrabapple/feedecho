"""How To page: renders for both modes with the three core flows."""

import pytest
from fastapi.testclient import TestClient

import auth
import database
import security
import settings
from app import app

UID = 5


class TestHowToPage:
    @pytest.fixture(autouse=True)
    def env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "howto.db")
        database.init_db()
        auth._login_attempts.clear()
        auth._register_attempts.clear()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, email_verified)"
                " VALUES (?, 'u@example.com', '', 1)",
                (UID,),
            )

    def _client(self):
        c = TestClient(app)
        c.cookies.set("feedecho_session", security.sign_session(UID, "u@example.com"))
        return c

    def test_renders_for_authenticated_multi_user(self):
        with self._client() as c:
            resp = c.get("/howto")
        assert resp.status_code == 200
        for heading in ("Add a feed", "Add an account", "Create an echo"):
            assert heading in resp.text

    def test_nav_link_present(self):
        with self._client() as c:
            assert 'href="/howto"' in c.get("/").text

    def test_renders_anonymously_in_multi_mode(self):
        with TestClient(app) as c:
            resp = c.get("/howto", headers={"accept": "text/html"}, follow_redirects=False)
        assert resp.status_code == 200
        assert "Add a feed" in resp.text
        # Anonymous chrome: sign-in funnel present, no workspace links in nav.
        nav = resp.text.split("<nav", 1)[1].split("</nav>", 1)[0]
        assert 'href="/login"' in nav
        assert 'href="/register"' in nav
        assert 'href="/feeds"' not in nav

    def test_renders_for_trial_pending_user_with_trimmed_nav(self, monkeypatch):
        import app as app_module
        import plans

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)
        with database.get_db() as db:
            db.execute(
                "UPDATE users SET plan = 'trial', trial_ends_at = ? WHERE id = ?",
                (plans.TRIAL_PENDING, UID),
            )
        with self._client() as c:
            resp = c.get("/howto", follow_redirects=False)
        assert resp.status_code == 200
        nav = resp.text.split('<nav class="navbar"', 1)[1].split("</nav>", 1)[0]
        assert 'href="/settings"' in nav
        assert 'href="/howto"' not in nav
        assert 'href="/howto"' in resp.text.split('<footer class="site-footer">', 1)[1]
        for blocked in ('href="/feeds"', 'href="/reader"', 'href="/queue"', 'href="/accounts"', 'href="/echoes"', 'href="/history"'):
            assert blocked not in nav

    def test_lists_all_ten_destinations(self):
        with TestClient(app) as c:
            resp = c.get("/howto")
        assert resp.status_code == 200
        assert "Ten kinds are supported." in resp.text
        assert "Nine kinds are supported." not in resp.text
        intro = resp.text.split('<p class="hint">', 1)[1].split("</p>", 1)[0]
        for dest in ("Mastodon", "Bluesky", "micro.blog", "Tumblr", "Matrix", "Discord", "Telegram", "email", "GitHub", "webhook"):
            assert dest in intro, dest

    def test_renders_in_single_mode(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "single.db")
        database.init_db()
        with TestClient(app) as c:
            resp = c.get("/howto")
        assert resp.status_code == 200
        assert "Add a feed" in resp.text

    def test_no_multi_only_chrome_on_single_mode_page(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "single2.db")
        database.init_db()
        with TestClient(app) as c:
            resp = c.get("/howto")
        assert "Admin" not in resp.text.split("How To")[0]  # nav has no admin link
