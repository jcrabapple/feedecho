"""Tests for native GitHub OAuth flow and interactive repository/branch picker."""

from __future__ import annotations

import sqlite3
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
import database
import github
import oauth
import security
import settings


def _make_response(
    status_code: int = 200,
    json_data: dict | list | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req = httpx.Request("GET", "https://api.github.com/test")
    return httpx.Response(
        status_code=status_code,
        json=json_data if json_data is not None else {},
        headers=headers or {},
        request=req,
    )


class TestGitHubOAuthConfigAndFlow:
    def test_github_oauth_configured_flag(self, monkeypatch):
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "")
        assert settings.github_oauth_configured() is False

        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-client-id")
        assert settings.github_oauth_configured() is False

        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-client-secret")
        assert settings.github_oauth_configured() is True

    def test_full_github_oauth_connect_callback_picker_and_save(self, monkeypatch):
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id-123")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-sec-456")
        monkeypatch.setattr(
            settings, "GITHUB_CALLBACK_URL", "https://feedecho.example/oauth/github/callback"
        )
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)

        def fake_pinned(method, url, **kwargs):
            if url == github.TOKEN_URL:
                return _make_response(
                    200,
                    {
                        "access_token": "gho_supersecret_token_1234567890",
                        "scope": "repo",
                        "token_type": "bearer",
                    },
                )
            if url == f"{github.API_BASE}/user":
                return _make_response(200, {"login": "jcrabapple", "name": "J Crabapple"})
            if url == f"{github.API_BASE}/user/repos":
                return _make_response(
                    200,
                    [
                        {
                            "full_name": "jcrabapple/blog-content",
                            "default_branch": "main",
                            "private": False,
                            "archived": False,
                            "permissions": {"push": True, "pull": True},
                        },
                        {
                            "full_name": "someone/read-only",
                            "default_branch": "main",
                            "private": False,
                            "archived": False,
                            "permissions": {"push": False, "pull": True},
                        },
                        {
                            "full_name": "jcrabapple/old-archived",
                            "default_branch": "main",
                            "private": False,
                            "archived": True,
                            "permissions": {"push": True, "pull": True},
                        },
                    ],
                )
            if url == f"{github.API_BASE}/repos/jcrabapple/blog-content/branches":
                return _make_response(200, [{"name": "main"}, {"name": "drafts"}])
            if url == f"{github.API_BASE}/repos/jcrabapple/blog-content":
                return _make_response(
                    200,
                    {
                        "full_name": "jcrabapple/blog-content",
                        "default_branch": "main",
                        "private": False,
                        "permissions": {"push": True},
                    },
                )
            if url == f"{github.API_BASE}/repos/jcrabapple/blog-content/branches/drafts":
                return _make_response(200, {"name": "drafts", "commit": {"sha": "abcdef123456"}})
            raise AssertionError(f"Unexpected outbound URL: {method} {url}")

        monkeypatch.setattr(github, "pinned_request", fake_pinned)

        client = TestClient(app_module.app)

        # Step 1: Connect redirects to GitHub OAuth authorize URL
        connect_resp = client.get("/oauth/github/connect", follow_redirects=False)
        assert connect_resp.status_code == 302
        loc = connect_resp.headers["location"]
        assert loc.startswith("https://github.com/login/oauth/authorize?")
        qs = parse_qs(urlparse(loc).query)
        assert qs["client_id"] == ["gh-id-123"]
        state_token = qs["state"][0]
        assert app_module.OAUTH_SESSION_COOKIE in connect_resp.cookies

        # Step 2: Callback exchanges code, sets pending GitHub picker cookie, redirects to /accounts
        cb_resp = client.get(
            f"/oauth/github/callback?code=gh-code-1&state={state_token}",
            follow_redirects=False,
        )
        assert cb_resp.status_code == 303
        assert cb_resp.headers["location"] == "/accounts?github_picker=1"
        assert app_module.GITHUB_OAUTH_COOKIE in cb_resp.cookies

        # Step 3: /accounts shows inline repository picker and NEVER leaks token
        accounts_html = client.get("/accounts").text
        assert "github-oauth-picker-form" in accounts_html
        assert "@jcrabapple" in accounts_html
        assert "gho_supersecret_token_1234567890" not in accounts_html

        # Step 4: Live repos endpoint filters to writable non-archived repos
        repos_resp = client.get("/api/github/oauth/repos")
        assert repos_resp.status_code == 200
        repos_data = repos_resp.json()
        assert repos_data["login"] == "jcrabapple"
        assert [r["full_name"] for r in repos_data["repos"]] == ["jcrabapple/blog-content"]

        # Step 5: Live branches endpoint returns branches for selected repo
        branches_resp = client.get(
            "/api/github/oauth/branches?repo=jcrabapple/blog-content"
        )
        assert branches_resp.status_code == 200
        assert branches_resp.json()["branches"] == ["main", "drafts"]

        # Step 6: Saving selected repo + branch persists encrypted OAuth token and clears picker
        save_resp = client.post(
            "/api/github-accounts/oauth",
            data={
                "repo": "jcrabapple/blog-content",
                "branch": "drafts",
                "name": "Blog Drafts",
                "committer_name": "FeedEcho Bot",
                "committer_email": "bot@feedecho.example",
            },
            follow_redirects=False,
        )
        assert save_resp.status_code == 303
        assert save_resp.headers["location"] == "/accounts?status=github_connected"

        with database.get_db() as db:
            row = db.execute(
                "SELECT * FROM github_accounts WHERE repo = ? AND branch = ?",
                ("jcrabapple/blog-content", "drafts"),
            ).fetchone()
            pending = db.execute("SELECT COUNT(*) AS c FROM github_oauth_sessions").fetchone()["c"]
        assert row is not None
        assert row["name"] == "Blog Drafts"
        assert row["auth_type"] == "oauth"
        assert row["committer_name"] == "FeedEcho Bot"
        assert security.decrypt_secret(row["token"]) == "gho_supersecret_token_1234567890"
        assert pending == 0

        # Saved OAuth account passes connection test
        test_resp = client.post(f"/api/github-accounts/{row['id']}/test")
        assert test_resp.status_code == 200
        assert test_resp.json()["success"] is True

    def test_github_callback_denial_and_invalid_state_render_error_and_clear_cookie(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-sec")
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_module.app)
        client.cookies.set(app_module.OAUTH_SESSION_COOKIE, "gh-session-val")

        denied = client.get("/oauth/github/callback?error=access_denied")
        assert denied.status_code == 400
        assert "Authorization was denied by GitHub" in denied.text
        assert "alert-error" in denied.text
        assert app_module.OAUTH_SESSION_COOKIE in denied.headers.get("set-cookie", "")

        client.cookies.set(app_module.OAUTH_SESSION_COOKIE, "gh-session-val")
        bad_state = client.get("/oauth/github/callback?code=abc&state=bad|github|sig")
        assert bad_state.status_code == 400
        assert "Invalid, expired, already-used, or session-mismatched OAuth state." in bad_state.text
        assert "alert-error" in bad_state.text
        assert app_module.OAUTH_SESSION_COOKIE in bad_state.headers.get("set-cookie", "")

    def test_github_ui_shows_operator_guidance_and_manual_fallback_when_unconfigured(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "")
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "ALLOW_INSECURE", True)
        client = TestClient(app_module.app)
        html = client.get("/accounts").text
        assert "FEEDECHO_GITHUB_CLIENT_ID" in html
        assert "FEEDECHO_GITHUB_CLIENT_SECRET" in html
        assert "Or connect manually with a personal access token" in html

    def test_github_sqlite_migration_preserves_legacy_pat_rows(self, tmp_path):
        db_file = tmp_path / "legacy_gh.db"
        conn = sqlite3.connect(db_file)
        conn.execute(
            """
            CREATE TABLE github_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                repo TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT 'main',
                token TEXT NOT NULL,
                committer_name TEXT DEFAULT '',
                committer_email TEXT DEFAULT '',
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO github_accounts (name, repo, branch, token) VALUES (?, ?, ?, ?)",
            ("Legacy Repo", "owner/repo", "main", "github_pat_12345678901234567890"),
        )
        conn.commit()
        conn.close()

        old_path = settings.DB_PATH
        try:
            settings.DB_PATH = db_file
            database.DB_PATH = db_file
            database.init_db()
            with database.get_db() as db:
                row = db.execute(
                    "SELECT repo, branch, token, auth_type FROM github_accounts WHERE repo = ?",
                    ("owner/repo",),
                ).fetchone()
            assert row is not None
            assert row["token"] == "github_pat_12345678901234567890"
            assert row["auth_type"] == "pat"
        finally:
            settings.DB_PATH = old_path
            database.DB_PATH = old_path

    def test_postgres_ddl_includes_bluesky_and_github_oauth_schema(self):
        ddl_sql = "\n".join(database._render_application_table_ddl("postgres"))
        assert "dpop_private_key" in ddl_sql
        assert "github_oauth_sessions" in ddl_sql
        migrations = database._render_application_column_migrations("postgres")
        migrated_cols = {(t, c) for t, c, _ in migrations}
        assert ("bluesky_accounts", "auth_type") in migrated_cols
        assert ("bluesky_accounts", "dpop_private_key") in migrated_cols
        assert ("github_accounts", "auth_type") in migrated_cols
        assert ("oauth_states", "extra") in migrated_cols


@pytest.mark.multi
class TestGitHubOAuthMultiModeCap:
    def test_github_oauth_enforces_destination_cap_on_new_but_allows_reconnect(
        self, db_tmp, monkeypatch
    ):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "t" * 40)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id")
        monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-sec")
        monkeypatch.setattr(
            settings,
            "PLAN_LIMITS",
            {
                **settings.PLAN_LIMITS,
                "trial": {**settings.PLAN_LIMITS["trial"], "max_destinations": 1},
            },
        )
        monkeypatch.setattr(
            github,
            "connect",
            lambda token, repo, branch: {
                "full_name": repo,
                "private": False,
                "default_branch": branch,
                "branch": branch,
                "permissions": {"push": True},
            },
        )

        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan) VALUES (2, 'u2@example.com', '', 'trial')"
            )
            db.execute(
                """
                INSERT INTO github_accounts (name, repo, branch, token, user_id)
                VALUES ('Existing', 'owner/existing', 'main', ?, 2)
                """,
                (security.encrypt_secret("github_pat_existing_1234567890"),),
            )
        multi_user = {"id": 2, "email": "u2@example.com"}
        multi_client = TestClient(app_module.app)
        multi_client.cookies.set(
            "feedecho_session", security.sign_session(multi_user["id"], multi_user["email"])
        )

        sid = app_module._create_github_oauth_session(
            multi_user["id"], "gho_multi_token_123456789012345", "owner"
        )
        multi_client.cookies.set(app_module.GITHUB_OAUTH_COOKIE, sid)

        # New repo at cap -> blocked
        resp_new = multi_client.post(
            "/api/github-accounts/oauth",
            data={"repo": "owner/another", "branch": "main"},
            follow_redirects=False,
        )
        assert resp_new.status_code == 200
        assert "alert-error" in resp_new.text

        # Existing repo+branch reconnect at cap -> allowed in-place
        resp_reconnect = multi_client.post(
            "/api/github-accounts/oauth",
            data={"repo": "owner/existing", "branch": "main"},
            follow_redirects=False,
        )
        assert resp_reconnect.status_code == 303
        assert resp_reconnect.headers["location"] == "/accounts?status=github_connected"
