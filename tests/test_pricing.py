"""Pricing page: public hosted-service page (multi only)."""

import pytest
from fastapi.testclient import TestClient

import database
import settings
from app import app


class TestPricingPage:
    @pytest.fixture(autouse=True)
    def multi_env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "pricing.db")
        database.init_db()

    def test_public_without_session(self):
        with TestClient(app) as c:
            resp = c.get("/pricing")
        assert resp.status_code == 200
        assert "Pricing" in resp.text

    def test_states_the_current_prices_and_trial(self):
        with TestClient(app) as c:
            resp = c.get("/pricing")
        assert "$4" in resp.text
        assert "$40" in resp.text
        assert "14 days" in resp.text
        assert "30-day" in resp.text  # refund

    def test_states_the_trial_and_paid_limits(self):
        with TestClient(app) as c:
            resp = c.get("/pricing")
        # Trial caps (settings.DEFAULT_PLAN_LIMITS["trial"]).
        assert "5 feeds" in resp.text
        assert "5 connected accounts" in resp.text
        assert "15 minutes" in resp.text
        assert "60 posts per hour" in resp.text
        # Paid caps (settings.DEFAULT_PLAN_LIMITS["paid"]).
        assert "50 feeds" in resp.text
        assert "50 connected accounts" in resp.text
        assert "5 minutes" in resp.text
        assert "500 posts per hour" in resp.text

    def test_footer_link_appears_in_multi_mode(self):
        with TestClient(app) as c:
            resp = c.get("/login")
        assert 'href="/pricing"' in resp.text

    def test_404_in_single_mode(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "single.db")
        database.init_db()
        with TestClient(app) as c:
            resp = c.get("/pricing")
        assert resp.status_code == 404

    def test_limits_match_the_code(self):
        """The copy must not drift from settings.DEFAULT_PLAN_LIMITS."""
        trial = settings.DEFAULT_PLAN_LIMITS["trial"]
        paid = settings.DEFAULT_PLAN_LIMITS["paid"]
        assert trial["max_feeds"] == 5
        assert trial["max_destinations"] == 5
        assert trial["min_poll_interval"] == 15
        assert trial["max_posts_per_hour"] == 60
        assert trial["queue_depth"] == 10
        assert trial["saved_searches"] == 3
        assert paid["max_feeds"] == 50
        assert paid["max_destinations"] == 50
        assert paid["min_poll_interval"] == 5
        assert paid["max_posts_per_hour"] == 500
        assert paid["queue_depth"] == 500
        assert paid["saved_searches"] == 20

    def test_anonymous_pricing_has_toggle_and_noscript_yearly_fallback(self):
        with TestClient(app) as c:
            resp = c.get("/pricing")
        assert resp.status_code == 200
        assert 'data-billing-toggle="monthly"' in resp.text
        assert 'data-billing-toggle="yearly"' in resp.text
        assert 'href="/register?interval=monthly"' in resp.text
        assert 'href="/register?interval=yearly"' in resp.text

    def test_authed_trial_user_gets_checkout_form_not_register_link(self, monkeypatch):
        import app as app_module
        import security

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended, trial_ends_at)"
                " VALUES (501, 'trial@example.com', '', 'trial', 0, 0, '2030-01-01 00:00:00')"
            )
        token = security.sign_session(501, "trial@example.com", 0)
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", token)
            resp = c.get("/pricing")
        assert resp.status_code == 200
        assert 'action="/api/billing/checkout"' in resp.text
        assert 'href="/register' not in resp.text

    def test_authed_trialing_and_paid_users_get_portal_form(self, monkeypatch):
        import app as app_module
        import security

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)
        with database.get_db() as db:
            database._add_column_if_missing(db, "users", "subscription_status", "TEXT")
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended, trial_ends_at, subscription_status)"
                " VALUES (502, 'trialing@example.com', '', 'trial', 0, 0, '2030-01-01 00:00:00', 'trialing')"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended)"
                " VALUES (503, 'paid@example.com', '', 'paid', 0, 0)"
            )
        for uid, email in ((502, "trialing@example.com"), (503, "paid@example.com")):
            token = security.sign_session(uid, email, 0)
            with TestClient(app) as c:
                c.cookies.set("feedecho_session", token)
                resp = c.get("/pricing")
            assert resp.status_code == 200
            assert 'action="/api/billing/portal"' in resp.text
            assert "Manage subscription" in resp.text
            assert 'href="/register' not in resp.text

    def test_lists_all_ten_destinations_and_settings_export(self):
        with TestClient(app) as c:
            resp = c.get("/pricing")
        assert resp.status_code == 200
        for dest in ("Mastodon", "Bluesky", "micro.blog", "Tumblr", "Matrix", "Discord", "Telegram", "email", "GitHub", "webhook"):
            assert dest in resp.text, dest
        assert "Export your feeds and echoes from Settings" in resp.text
        assert "Export your feeds and echoes from the dashboard" not in resp.text

    def test_trial_pending_user_sees_trimmed_nav_and_finish_trial_setup_cta(self, monkeypatch):
        import app as app_module
        import plans
        import security

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended, trial_ends_at)"
                " VALUES (504, 'pending@example.com', '', 'trial', 0, 0, ?)",
                (plans.TRIAL_PENDING,),
            )
        token = security.sign_session(504, "pending@example.com", 0)
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", token)
            resp = c.get("/pricing")
        assert resp.status_code == 200
        assert "Finish trial setup" in resp.text
        assert "Start 14-day trial" not in resp.text
        assert 'href="/register' not in resp.text
        nav = resp.text.split('<nav class="navbar"', 1)[1].split("</nav>", 1)[0]
        assert 'href="/settings"' in nav
        assert 'href="/howto"' not in nav
        assert 'href="/howto"' in resp.text.split('<footer class="site-footer">', 1)[1]
        assert 'href="/feeds"' not in nav

    def test_authed_user_with_billing_disabled_gets_dashboard_cta(self, monkeypatch):
        import security

        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, is_admin, suspended)"
                " VALUES (505, 'nobill@example.com', '', 'trial', 0, 0)"
            )
        token = security.sign_session(505, "nobill@example.com", 0)
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", token)
            resp = c.get("/pricing")
        assert resp.status_code == 200
        assert "No card is required to start the trial." in resp.text
        assert "card is required up front" not in resp.text.lower()
        assert "Go to dashboard" in resp.text
        assert 'href="/register' not in resp.text

