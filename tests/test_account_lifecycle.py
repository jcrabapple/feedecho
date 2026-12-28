"""Tests for unified email lookup, recovery/verification banners, cookie parity,
and in-app password change with cross-session revocation."""

import time

import pytest
from fastapi.testclient import TestClient

import app as app_module
import auth
import database
import plans
import security
import settings
import verification
from app import app


@pytest.fixture
def multi_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "BASE_URL", "http://testserver")
    monkeypatch.setattr(settings, "BILLING_ENABLED", False)
    monkeypatch.setattr(settings, "FORCE_SECURE_COOKIE", False)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "lifecycle.db")
    database.init_db()
    auth._login_attempts.clear()
    auth._register_attempts.clear()
    auth._forgot_attempts.clear()
    app_module._delete_attempts.clear()
    app_module._password_change_attempts.clear()
    return settings


def _register(client, email, password="correct-horse-battery"):
    return client.post(
        "/register",
        data={"email": email, "password": password, "confirm": password},
        follow_redirects=False,
    )


@pytest.mark.multi
class TestCanonicalEmailLookup:
    @pytest.mark.parametrize(
        "register_email,login_email,reset_email,admin_email,canonical",
        [
            (
                "jane.doe@gmail.com",
                "J.A.N.E.D.O.E@Gmail.com",
                "jane.d.o.e@gmail.com",
                "Jane.Doe@GMAIL.COM",
                "janedoe@gmail.com",
            ),
            (
                "john.smith@googlemail.com",
                "j.o.h.n.smith@Googlemail.com",
                "john.s.m.i.t.h@googlemail.com",
                "John.Smith@googlemail.com",
                "johnsmith@googlemail.com",
            ),
        ],
    )
    def test_dotted_gmail_and_googlemail_lifecycle(
        self,
        multi_env,
        monkeypatch,
        register_email,
        login_email,
        reset_email,
        admin_email,
        canonical,
    ):
        sent = []
        monkeypatch.setattr(
            "email_sender.send_system_email",
            lambda to, subject, body: sent.append((to, subject, body)),
        )
        with TestClient(app) as client:
            r_reg = _register(client, register_email, "initial-password-123")
            assert r_reg.status_code == 302

            # Verify canonical row via find_user_by_email
            with database.get_db() as db:
                row = auth.find_user_by_email(db, login_email, "id, email, is_admin")
                assert row is not None
                assert row["email"] == canonical
                uid = row["id"]

            # Logout and log back in with a different dotted variant
            client.post("/logout", follow_redirects=False)
            r_login = client.post(
                "/login",
                data={"email": login_email, "password": "initial-password-123"},
                follow_redirects=False,
            )
            assert r_login.status_code == 302
            assert auth.COOKIE_NAME in r_login.cookies

            # Request password reset with another dotted variant
            sent.clear()
            r_forgot = client.post(
                "/forgot-password",
                data={"email": reset_email},
                follow_redirects=False,
            )
            assert r_forgot.status_code == 200
            for _ in range(100):
                if sent:
                    break
                time.sleep(0.05)
            assert sent and sent[0][0] == canonical

            # Admin bootstrap with dotted Gmail/Googlemail promotes the user
            monkeypatch.setattr(settings, "ADMIN_EMAIL", admin_email)
            app_module._bootstrap_admin()
            assert auth.is_admin(uid) is True


@pytest.mark.multi
class TestLoginRecoveryAndVerificationBanners:
    def test_failed_and_throttled_login_retains_typed_email(self, multi_env):
        with TestClient(app) as client:
            _register(client, "jane.doe@gmail.com", "right-password-123")
            client.post("/logout", follow_redirects=False)

            # Wrong password retains submitted email
            for _ in range(auth._MAX_LOGIN_ATTEMPTS):
                resp = client.post(
                    "/login",
                    data={"email": "Jane.Doe@gmail.com", "password": "wrong-password"},
                    follow_redirects=False,
                )
                assert resp.status_code == 200
                assert 'value="Jane.Doe@gmail.com"' in resp.text

            # Throttled login also retains submitted email
            resp_throttled = client.post(
                "/login",
                data={"email": "Jane.Doe@gmail.com", "password": "wrong-password"},
                follow_redirects=False,
            )
            assert resp_throttled.status_code == 200
            assert "Too many failed attempts" in resp_throttled.text
            assert 'value="Jane.Doe@gmail.com"' in resp_throttled.text

    def test_login_reset_banner_renders(self, multi_env):
        with TestClient(app) as client:
            resp = client.get("/login?reset=1")
            assert resp.status_code == 200
            assert "Your password has been reset. You can log in now." in resp.text

    def test_unauthenticated_verify_email_shows_banner_on_landing(self, multi_env):
        with TestClient(app) as client:
            _register(client, "verify.user@gmail.com")
            with database.get_db() as db:
                uid = auth.find_user_by_email(db, "verify.user@gmail.com", "id")["id"]
            token = verification.issue_token(uid, "verify")

        # Separate unauthenticated browser (cross-device click)
        with TestClient(app) as anon:
            r = anon.get(f"/verify-email?token={token}", follow_redirects=False)
            assert r.status_code == 302
            assert r.headers["location"] == "/?verified=1"

            landing = anon.get("/?verified=1")
            assert landing.status_code == 200
            assert "landing-hero" in landing.text
            assert "Email verified. Thanks!" in landing.text

    def test_trial_pending_verify_email_preserves_verified_query_to_settings(
        self, multi_env, monkeypatch
    ):
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)

        with TestClient(app) as client:
            r_reg = _register(client, "pending.user@gmail.com")
            assert r_reg.status_code == 302
            with database.get_db() as db:
                row = auth.find_user_by_email(
                    db, "pending.user@gmail.com", "id, trial_ends_at"
                )
                assert plans.trial_pending(row["trial_ends_at"])
                uid = row["id"]
            token = verification.issue_token(uid, "verify")

            r_verify = client.get(f"/verify-email?token={token}", follow_redirects=False)
            assert r_verify.status_code == 302
            assert r_verify.headers["location"] == "/?verified=1"

            r_root = client.get("/?verified=1", follow_redirects=False)
            assert r_root.status_code == 302
            assert r_root.headers["location"] == "/settings?verified=1#billing"

            r_settings = client.get("/settings?verified=1")
            assert r_settings.status_code == 200
            assert "Email verified. Thanks!" in r_settings.text


@pytest.mark.multi
class TestInAppPasswordChange:
    def test_change_password_revokes_other_sessions_and_keeps_current_signed_in(
        self, multi_env
    ):
        with TestClient(app) as browser_a, TestClient(app) as browser_b:
            r_reg = _register(browser_a, "alice.smith@gmail.com", "old-password-123")
            assert r_reg.status_code == 302

            # Browser B signs in and captures a separate session cookie
            r_b_login = browser_b.post(
                "/login",
                data={"email": "alice.smith@gmail.com", "password": "old-password-123"},
                follow_redirects=False,
            )
            assert r_b_login.status_code == 302
            assert browser_b.get("/settings", follow_redirects=False).status_code == 200

            with database.get_db() as db:
                before = auth.find_user_by_email(
                    db, "alice.smith@gmail.com", "id, password_hash, session_epoch"
                )

            # Browser A changes password from Settings
            r_change = browser_a.post(
                "/settings/change-password",
                data={
                    "current_password": "old-password-123",
                    "new_password": "new-password-456",
                    "confirm_password": "new-password-456",
                },
                follow_redirects=False,
            )
            assert r_change.status_code == 303
            assert (
                r_change.headers["location"]
                == "/settings?status=password-changed#account-password"
            )

            with database.get_db() as db:
                after = auth.find_user_by_email(
                    db, "alice.smith@gmail.com", "id, password_hash, session_epoch"
                )
            assert after["password_hash"] != before["password_hash"]
            assert security.verify_password("new-password-456", after["password_hash"])
            assert after["session_epoch"] == before["session_epoch"] + 1

            # Browser A stays authenticated and sees the confirmation banner
            r_settings = browser_a.get("/settings?status=password-changed")
            assert r_settings.status_code == 200
            assert "Password updated. All other sessions have been signed out." in r_settings.text

            # Browser B's previously captured session cookie is now rejected
            r_b_after = browser_b.get("/settings", follow_redirects=False)
            assert r_b_after.status_code in (302, 401)
            if r_b_after.status_code == 302:
                assert r_b_after.headers["location"] == "/login"

    def test_invalid_inputs_render_inline_error_without_mutation_or_echo(
        self, multi_env
    ):
        with TestClient(app) as client:
            _register(client, "bob.jones@gmail.com", "valid-password-123")
            with database.get_db() as db:
                before = auth.find_user_by_email(
                    db, "bob.jones@gmail.com", "password_hash, session_epoch"
                )

            # Wrong current password
            r_wrong = client.post(
                "/settings/change-password",
                data={
                    "current_password": "wrong-secret-xyz",
                    "new_password": "new-secret-value-1",
                    "confirm_password": "new-secret-value-1",
                },
                follow_redirects=False,
            )
            assert r_wrong.status_code == 200
            assert "Current password is incorrect." in r_wrong.text
            assert "wrong-secret-xyz" not in r_wrong.text
            assert "new-secret-value-1" not in r_wrong.text

            # Mismatched confirmation
            r_mismatch = client.post(
                "/settings/change-password",
                data={
                    "current_password": "valid-password-123",
                    "new_password": "new-secret-value-1",
                    "confirm_password": "different-secret-2",
                },
                follow_redirects=False,
            )
            assert r_mismatch.status_code == 200
            assert "New passwords do not match." in r_mismatch.text
            assert "new-secret-value-1" not in r_mismatch.text
            assert "different-secret-2" not in r_mismatch.text

            # Too short
            r_short = client.post(
                "/settings/change-password",
                data={
                    "current_password": "valid-password-123",
                    "new_password": "short",
                    "confirm_password": "short",
                },
                follow_redirects=False,
            )
            assert r_short.status_code == 200
            assert "at least 8 characters" in r_short.text

            with database.get_db() as db:
                after = auth.find_user_by_email(
                    db, "bob.jones@gmail.com", "password_hash, session_epoch"
                )
            assert after["password_hash"] == before["password_hash"]
            assert after["session_epoch"] == before["session_epoch"]

    def test_repeated_wrong_current_password_triggers_throttling(self, multi_env):
        with TestClient(app) as client:
            _register(client, "throttle.user@gmail.com", "valid-password-123")
            for _ in range(app_module._MAX_PASSWORD_CHANGE_ATTEMPTS):
                r = client.post(
                    "/settings/change-password",
                    data={
                        "current_password": "wrong-password",
                        "new_password": "new-password-456",
                        "confirm_password": "new-password-456",
                    },
                    follow_redirects=False,
                )
                assert r.status_code == 200
                assert "Current password is incorrect." in r.text

            r_throttled = client.post(
                "/settings/change-password",
                data={
                    "current_password": "valid-password-123",
                    "new_password": "new-password-456",
                    "confirm_password": "new-password-456",
                },
                follow_redirects=False,
            )
            assert r_throttled.status_code == 200
            assert "Too many attempts. Try again later." in r_throttled.text

    def test_trial_pending_user_can_change_password(self, multi_env, monkeypatch):
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(app_module, "_assert_billing_mounted", lambda a: None)

        with TestClient(app) as client:
            _register(client, "pending.pw@gmail.com", "initial-password-123")
            r = client.post(
                "/settings/change-password",
                data={
                    "current_password": "initial-password-123",
                    "new_password": "updated-password-456",
                    "confirm_password": "updated-password-456",
                },
                follow_redirects=False,
            )
            assert r.status_code == 303
            assert (
                r.headers["location"]
                == "/settings?status=password-changed#account-password"
            )

    def test_change_password_consumes_pending_reset_tokens_and_rejects_cross_origin(
        self, multi_env
    ):
        with TestClient(app, base_url="https://testserver") as client:
            _register(client, "reset.revoke@gmail.com", "initial-password-123")
            with database.get_db() as db:
                uid = auth.find_user_by_email(db, "reset.revoke@gmail.com", "id")["id"]
            reset_tok = verification.issue_token(uid, "reset")
            assert verification.peek_token(reset_tok, "reset") == uid

            # Cross-origin Origin must be blocked by CSRFOriginMiddleware.
            r_csrf = client.post(
                "/settings/change-password",
                headers={"Origin": "https://evil.example"},
                data={
                    "current_password": "initial-password-123",
                    "new_password": "updated-password-456",
                    "confirm_password": "updated-password-456",
                },
                follow_redirects=False,
            )
            assert r_csrf.status_code == 403
            assert verification.peek_token(reset_tok, "reset") == uid

            r_ok = client.post(
                "/settings/change-password",
                headers={"Origin": "https://testserver"},
                data={
                    "current_password": "initial-password-123",
                    "new_password": "updated-password-456",
                    "confirm_password": "updated-password-456",
                },
                follow_redirects=False,
            )
            assert r_ok.status_code == 303
            assert verification.peek_token(reset_tok, "reset") is None

    def test_single_mode_returns_404(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "single.db")
        database.init_db()
        with TestClient(app) as client:
            r = client.post(
                "/settings/change-password",
                data={
                    "current_password": "old",
                    "new_password": "new-password-123",
                    "confirm_password": "new-password-123",
                },
                follow_redirects=False,
            )
            assert r.status_code == 404


@pytest.mark.multi
class TestCookieDeletionParity:
    def test_delete_account_over_https_emits_secure_httponly_samesite_deletions(
        self, multi_env
    ):
        with TestClient(app, base_url="https://testserver") as client:
            r_reg = _register(client, "delete.me@gmail.com", "delete-password-123")
            assert r_reg.status_code == 302

            r_del = client.post(
                "/settings/delete-account",
                data={"password": "delete-password-123"},
                follow_redirects=False,
            )
            assert r_del.status_code == 303
            assert r_del.headers["location"] == "/login?deleted=1"

            set_cookies = r_del.headers.get_list("set-cookie")
            by_name = {}
            for header in set_cookies:
                name = header.split("=", 1)[0].strip()
                by_name[name] = header.lower()

            for cookie_name in (auth.COOKIE_NAME, auth.AUTH_COOKIE_NAME):
                assert cookie_name in by_name, f"missing deletion for {cookie_name}"
                hdr = by_name[cookie_name]
                assert "max-age=0" in hdr
                assert "secure" in hdr
                assert "httponly" in hdr
                assert "samesite=lax" in hdr
