"""Regression tests for shared Jinja2 form macros and field-level auth errors.

Covers:
- templates/_form_macros.html (auth_error_banner, labeled_input, fieldset_group)
- Field-level errors (aria-invalid, aria-describedby, no autofocus on error) on /login, /register, /reset-password
- Persistent 8-character password instructions & minlength="8" on #register-password and #password
- Reader compose & mute dialog labels, disclosure ARIA (aria-expanded/aria-controls), aria-describedby, and fieldsets
- editFeed Poke URL label separation and aria-describedby hint linkage in static/js/app.js
- Visible compact labels on Admin trial extension, delete confirmation, and invite count inputs
- Autocomplete tokens, type="email" on #github-committer-email, and aria-describedby hints in Settings, Accounts, Queue
- Semantic <fieldset class="form-section"> / <legend class="form-section-title"> in Echoes
- Shared CSS rules for normalized fieldsets, [aria-invalid="true"], .field-error, and .admin-inline-label
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auth
import database
import security
import settings
import verification
from app import app

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")


def _enable_multi_mode(monkeypatch, tmp_path, db_name: str = "form_a11y.db"):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "INVITES_REQUIRED", False)
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / db_name)
    database.init_db()
    auth._login_attempts.clear()
    auth._register_attempts.clear()


class TestFormMacroLibraryAndStaticContracts:
    def test_form_macros_file_defines_expected_macros(self):
        macro_path = TEMPLATES_DIR / "_form_macros.html"
        assert macro_path.exists()
        content = macro_path.read_text(encoding="utf-8")
        assert "macro auth_error_banner(" in content
        assert "macro labeled_input(" in content
        assert "macro fieldset_group(" in content
        assert 'aria-invalid="true"' in content
        assert 'aria-describedby=' in content
        assert "<fieldset" in content
        assert "<legend" in content

    def test_js_poke_url_label_separate_from_buttons_and_linked_to_hint(self):
        assert '<label for="poke-url-${feedId}">Instant refresh URL</label>' in APP_JS
        assert 'id="poke-url-${feedId}" class="secret-url-input" readonly value="" aria-describedby="poke-url-hint-${feedId}"' in APP_JS
        assert '<span class="hint" id="poke-url-hint-${feedId}">' in APP_JS
        # Label must close before .poke-row and action buttons
        label_idx = APP_JS.index('<label for="poke-url-${feedId}">Instant refresh URL</label>')
        row_idx = APP_JS.index('<div class="poke-row">', label_idx)
        assert label_idx < row_idx

    def test_js_commentary_toggle_syncs_aria_expanded(self):
        assert "document.getElementById('compose-comment-toggle')?.setAttribute('aria-expanded', isHidden ? 'true' : 'false');" in APP_JS
        assert APP_JS.count("document.getElementById('compose-comment-toggle')?.setAttribute('aria-expanded', 'false');") >= 2

    def test_js_focuses_first_invalid_field_or_error_banner(self):
        assert "document.querySelector('.auth-card [data-auth-error-summary]')" in APP_JS
        assert "document.querySelector('.auth-form [aria-invalid=\"true\"]')" in APP_JS

    def test_css_normalizes_fieldsets_styles_aria_invalid_and_admin_inline_labels(self):
        assert "fieldset.form-section {" in STYLE_CSS
        assert "legend.form-section-title {" in STYLE_CSS
        assert "fieldset.compose-fieldset {" in STYLE_CSS
        assert 'input[aria-invalid="true"]' in STYLE_CSS
        assert ".field-error {" in STYLE_CSS
        assert ".admin-inline-label {" in STYLE_CSS
        # Guardrail: never set display: flex directly on fieldset.compose-fieldset
        compose_fs = re.search(r"fieldset\.compose-fieldset\s*\{([^}]*)\}", STYLE_CSS)
        assert compose_fs and "display: flex" not in compose_fs.group(1)


class TestAuthFieldErrorsAndInstructions:
    def test_register_page_has_persistent_password_hint_minlength_and_autofocus(self, monkeypatch, tmp_path):
        _enable_multi_mode(monkeypatch, tmp_path, "reg_get.db")
        with TestClient(app) as client:
            html = client.get("/register").text
        assert 'id="register-email"' in html
        assert re.search(r'<input[^>]*id="register-email"[^>]*autofocus', html)
        assert re.search(r'<input[^>]*id="register-password"[^>]*minlength="8"', html)
        assert re.search(r'<input[^>]*id="register-password"[^>]*aria-describedby="register-password-hint"', html)
        assert '<p class="hint" id="register-password-hint">Use at least 8 characters.</p>' in html

    def test_register_submit_invalid_sets_field_errors_and_removes_autofocus(self, monkeypatch, tmp_path):
        _enable_multi_mode(monkeypatch, tmp_path, "reg_post.db")
        with TestClient(app) as client:
            resp = client.post(
                "/register",
                data={"email": "not-an-email", "password": "short", "confirm": "mismatch"},
            )
        assert resp.status_code == 200
        html = resp.text
        assert 'id="register-error-summary"' in html
        assert 'role="alert"' in html
        assert 'tabindex="-1"' in html
        assert "autofocus" not in html
        assert re.search(r'<input[^>]*id="register-email"[^>]*aria-invalid="true"[^>]*aria-describedby="register-email-error"', html)
        assert '<p class="field-error" id="register-email-error">Enter a valid email address.</p>' in html
        assert re.search(r'<input[^>]*id="register-password"[^>]*aria-invalid="true"[^>]*aria-describedby="register-password-error register-password-hint"', html)
        assert '<p class="field-error" id="register-password-error">Password must be at least 8 characters.</p>' in html
        assert re.search(r'<input[^>]*id="register-confirm"[^>]*aria-invalid="true"[^>]*aria-describedby="register-confirm-error"', html)
        assert '<p class="field-error" id="register-confirm-error">Passwords do not match.</p>' in html

    def test_login_multi_invalid_marks_fields_invalid_and_removes_autofocus(self, monkeypatch, tmp_path):
        _enable_multi_mode(monkeypatch, tmp_path, "login_multi.db")
        with TestClient(app) as client:
            get_html = client.get("/login").text
            assert re.search(r'<input[^>]*id="login-email"[^>]*autofocus', get_html)

            resp = client.post(
                "/login",
                data={"email": "nobody@example.com", "password": "wrongpassword"},
            )
        assert resp.status_code == 200
        html = resp.text
        assert 'id="login-error-summary"' in html
        assert "autofocus" not in html
        assert re.search(r'<input[^>]*id="login-email"[^>]*aria-invalid="true"[^>]*aria-describedby="login-error-summary"', html)
        assert re.search(r'<input[^>]*id="login-password"[^>]*aria-invalid="true"[^>]*aria-describedby="login-error-summary"', html)

    def test_login_single_invalid_token_marks_token_invalid_and_removes_autofocus(self, db_tmp, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", "correct-secret-token")
        auth._login_attempts.clear()
        with TestClient(app) as client:
            get_html = client.get("/login").text
            assert re.search(r'<input[^>]*id="login-token"[^>]*autofocus', get_html)

            resp = client.post("/login", data={"token": "wrong-token"})
        assert resp.status_code == 200
        html = resp.text
        assert 'id="login-error-summary"' in html
        assert "autofocus" not in html
        assert re.search(r'<input[^>]*id="login-token"[^>]*aria-invalid="true"[^>]*aria-describedby="login-error-summary"', html)

    def test_reset_password_hint_and_field_level_errors(self, monkeypatch, tmp_path):
        _enable_multi_mode(monkeypatch, tmp_path, "reset_pw.db")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (20, 'alice@example.com', 'hash')"
            )
        token = verification.issue_token(20, "reset")
        with TestClient(app) as client:
            get_html = client.get(f"/reset-password?token={token}").text
            assert re.search(r'<input[^>]*id="password"[^>]*minlength="8"[^>]*aria-describedby="password-hint"', get_html)
            assert '<p class="hint" id="password-hint">Use at least 8 characters.</p>' in get_html

            post_html = client.post(
                "/reset-password",
                data={"token": token, "password": "short", "confirm": "different"},
            ).text
        assert 'id="reset-error-summary"' in post_html
        assert re.search(r'<input[^>]*id="password"[^>]*aria-invalid="true"[^>]*aria-describedby="password-error password-hint"', post_html)
        assert '<p class="field-error" id="password-error">Password must be at least 8 characters.</p>' in post_html
        assert re.search(r'<input[^>]*id="confirm"[^>]*aria-invalid="true"[^>]*aria-describedby="confirm-error"', post_html)
        assert '<p class="field-error" id="confirm-error">Passwords do not match.</p>' in post_html


class TestRenderedFormsAccessibility:
    def test_reader_settings_accounts_queue_echoes_markup(self, db_tmp, monkeypatch):
        import scheduler

        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (user_id, name, url, poll_interval, read_enabled) "
                "VALUES (1, 'Test Feed', 'https://feed.example.invalid/rss', 15, 1)"
            )
            feed_id = db.execute("SELECT id FROM feeds LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO accounts (user_id, name, username, instance, access_token) "
                "VALUES (1, 'Main Mastodon', 'alice', 'https://mastodon.example.invalid', 'tok')"
            )
            acct_id = db.execute("SELECT id FROM accounts LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO echoes (user_id, feed_id, destination_id, destination_type, template, enabled) "
                "VALUES (1, ?, ?, 'mastodon', '{{ title }} {{ link }}', 1)",
                (feed_id, acct_id),
            )
            echo_id = db.execute("SELECT id FROM echoes LIMIT 1").fetchone()["id"]
            db.execute(
                "INSERT INTO queued_posts (user_id, echo_id, feed_id, item_id, destination_type, destination_id, content, status, scheduled_at) "
                "VALUES (1, ?, ?, 'item-1', 'mastodon', ?, 'Queued post', 'queued', '2099-12-31 12:00:00')",
                (echo_id, feed_id, acct_id),
            )

        with TestClient(app) as client:
            # Reader
            reader_html = client.get("/reader").text
            assert '<fieldset class="compose-section compose-fieldset">' in reader_html
            assert '<legend class="compose-label">Destinations</legend>' in reader_html
            assert 'id="compose-comment-toggle" aria-expanded="false" aria-controls="compose-comment-wrap"' in reader_html
            assert '<label for="compose-commentary" class="compose-comment-label">Commentary</label>' in reader_html
            assert 'id="compose-image-alt" placeholder="Describe image for screen readers" aria-describedby="compose-alt-hint"' in reader_html
            assert '<fieldset class="form-fieldset mt-sm">' in reader_html
            assert '<legend class="compose-label">Mute scope</legend>' in reader_html

            # Settings
            settings_html = client.get("/settings").text
            assert re.search(r'<input[^>]*id="notify-email"[^>]*autocomplete="email"', settings_html)
            assert re.search(r'<input[^>]*name="smtp_username"[^>]*autocomplete="username"', settings_html)
            assert re.search(r'<input[^>]*name="smtp_from_email"[^>]*autocomplete="email"', settings_html)
            assert re.search(r'<input[^>]*name="smtp_from_name"[^>]*autocomplete="name"', settings_html)
            assert re.search(r'<input[^>]*id="smtp-test-email"[^>]*autocomplete="email"', settings_html)

            # Accounts
            accounts_html = client.get("/accounts").text
            assert re.search(r'<input[^>]*id="email-acct-name"[^>]*autocomplete="name"', accounts_html)
            assert re.search(r'<input[^>]*id="email-acct-address"[^>]*autocomplete="email"', accounts_html)
            assert re.search(r'<textarea[^>]*id="webhook-body-template"[^>]*aria-describedby="webhook-body-template-hint"', accounts_html)
            assert 'id="webhook-body-template-hint"' in accounts_html
            assert re.search(r'<input[^>]*id="github-committer-name"[^>]*autocomplete="name"[^>]*aria-describedby="github-committer-hint"', accounts_html)
            assert re.search(r'<input[^>]*type="email"[^>]*id="github-committer-email"[^>]*autocomplete="email"[^>]*aria-describedby="github-committer-hint"', accounts_html)
            assert 'id="github-committer-hint"' in accounts_html

            # Queue
            queue_html = client.get("/queue").text
            assert re.search(r'<input[^>]*id="queue-edit-local-dt"[^>]*aria-describedby="queue-edit-tz-preview"', queue_html)

            # Echoes
            echoes_html = client.get("/echoes").text
            assert echoes_html.count('<fieldset class="form-section">') == 3
            assert '<legend class="form-section-title">1. Route</legend>' in echoes_html
            assert '<legend class="form-section-title">2. Post Template</legend>' in echoes_html
            assert '<legend class="form-section-title">3. Delivery &amp; Options</legend>' in echoes_html
            assert '<div class="form-section-title">' not in echoes_html

    def test_admin_visible_compact_labels_for_extend_delete_and_invite_count(self, monkeypatch, tmp_path):
        _enable_multi_mode(monkeypatch, tmp_path, "admin_labels.db")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin, plan) "
                "VALUES (10, 'admin@example.com', '', 1, 'paid')"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin, plan) "
                "VALUES (11, 'trial@example.com', '', 0, 'trial')"
            )

        client = TestClient(app)
        client.cookies.set("feedecho_session", security.sign_session(10, "admin@example.com"))
        with client:
            html = client.get("/admin").text

        assert '<label class="admin-inline-label" for="extend-11">Days<span class="sr-only"> to extend trial for trial@example.com</span></label>' in html
        assert '<label class="admin-inline-label" for="delete-11">Confirm<span class="sr-only"> deleting trial@example.com by typing DELETE</span></label>' in html
        assert '<label class="admin-inline-label" for="invite-count">Count</label>' in html
        assert '<label class="sr-only" for="extend-11">' not in html
        assert '<label class="sr-only" for="delete-11">' not in html
        assert '<label class="sr-only" for="invite-count">' not in html
