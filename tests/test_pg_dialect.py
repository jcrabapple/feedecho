"""Postgres dialect tests: exercise the real PG path.

Gated on FEEDECHO_TEST_PG_URL (a postgres:// URL). Skipped locally and in
the single/multi CI jobs; runs in the dedicated PG CI job with a
postgres:17-alpine service container.
"""

import os
from datetime import datetime, timezone

import pytest

import database
import settings

TEST_PG_URL = os.environ.get("FEEDECHO_TEST_PG_URL", "")

pytestmark = pytest.mark.pg

requires_pg = pytest.mark.skipif(
    not TEST_PG_URL, reason="FEEDECHO_TEST_PG_URL not set; PG tests are CI-gated"
)


@pytest.fixture
def pg_env(monkeypatch):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "DATABASE_URL", TEST_PG_URL)
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", False)
    # validate_config() now REQUIRES a Fernet key in real multi mode (no
    # sqlite fallback) since v1.46.0 — set one or the lifespan refuses to
    # boot and every full-app PG test fails at startup.
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    return settings


@pytest.fixture(autouse=True)
def fresh_schema(pg_env):
    """Reset the public schema before each test.

    The CI job runs against a disposable service container, but this
    makes local re-runs against a persistent Postgres safe too: fixed
    entity ids in tests cannot collide with rows from a previous run.
    """
    with database.get_db() as db:
        db.execute("DROP SCHEMA public CASCADE")
        db.execute("CREATE SCHEMA public")
        db.execute("GRANT ALL ON SCHEMA public TO public")


@requires_pg
class TestPostgresInit:
    def test_init_db_creates_schema(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            tables = db.execute(
                """
                SELECT table_name FROM information_schema.tables
                 WHERE table_schema = 'public'
                """
            ).fetchall()
        names = {row["table_name"] for row in tables}
        for expected in (
            "feeds",
            "echoes",
            "accounts",
            "email_accounts",
            "bluesky_accounts",
            "microblog_accounts",
            "matrix_accounts",
            "discord_accounts",
            "webhook_accounts",
            "github_accounts",
            "tumblr_accounts",
            "settings",
            "users",
            "posted_items",
            "oauth_apps",
            "oauth_states",
            "digest_items",
            "drip_items",
        ):
            assert expected in names, f"missing table {expected}"

    def test_init_db_is_idempotent(self, pg_env):
        database.init_db()
        database.init_db()  # second run must not raise

    def test_settings_composite_pk(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (1, 'u1@example.com', '')"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (2, 'u2@example.com', '')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (1, 'k', 'v1')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (2, 'k', 'v2')"
            )
            rows = db.execute(
                "SELECT user_id, value FROM settings WHERE key = 'k' ORDER BY user_id"
            ).fetchall()
        assert [(r["user_id"], r["value"]) for r in rows] == [(1, "v1"), (2, "v2")]


@requires_pg
class TestPostgresSessionTimezone:
    def test_connection_pins_session_timezone_to_utc(self, pg_env):
        """_pg_connect must pin the session timezone to UTC at the handshake.

        Without this, CURRENT_TIMESTAMP/NOW() resolve in the server's
        session timezone rather than UTC, silently skewing every naive
        TIMESTAMP column against as_utc_naive()/timestamp_str()'s UTC
        assumption whenever the Postgres server isn't itself running UTC.
        """
        database.init_db()
        with database.get_db() as db:
            tz = db.execute("SELECT current_setting('TimeZone') AS tz").fetchone()["tz"]
        assert tz == "UTC"

    def test_pg_connect_uses_handshake_options_not_post_connect_set(self, pg_env):
        """The pin must happen at the connection handshake (options=), not
        via a post-connect SET: psycopg3 wraps SET in an implicit
        transaction, and a ROLLBACK on that connection reverts the session
        timezone to the server default (verified: SET->rollback -> server
        default). options= sets the parameter before any transaction exists
        and cannot be reverted."""
        import inspect

        database.init_db()
        src = inspect.getsource(database._pg_connect)
        assert 'options="-c timezone=UTC"' in src
        assert 'SET TIME ZONE' not in src
        # Behavioral: fresh connection survives a rollback with the pin
        # intact, against a server whose default timezone is NOT UTC.
        conn = database._pg_connect()
        try:
            assert conn.execute("SHOW timezone").fetchone()[
                "TimeZone"
            ] == "UTC"
            conn.rollback()
            assert conn.execute("SHOW timezone").fetchone()[
                "TimeZone"
            ] == "UTC", (
                "session timezone reverted after rollback: the pin was"
                " applied inside a transaction instead of the handshake"
            )
        finally:
            conn.close()


@requires_pg
class TestPostgresRoundtrip:
    def test_qmark_placeholder_translation(self, pg_env):
        """`?` placeholders must work through the dialect layer on PG."""
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (?, ?, ?)",
                (3, "roundtrip@example.com", "hash"),
            )
            row = db.execute(
                "SELECT email FROM users WHERE id = ?", (3,)
            ).fetchone()
        assert row["email"] == "roundtrip@example.com"

    def test_upsert_on_conflict(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (4, 'u4@example.com', 'h')"
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (4, "smtp_host", "smtp.example.com"),
            )
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (4, "smtp_host", "smtp2.example.com"),
            )
            row = db.execute(
                "SELECT value FROM settings WHERE user_id = ? AND key = ?",
                (4, "smtp_host"),
            ).fetchone()
        assert row["value"] == "smtp2.example.com"

    def test_soft_delete_uses_current_timestamp(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (5, 'u5@example.com', 'h')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id) VALUES (1, 'F', 'https://x', 5)"
            )
            db.execute(
                "UPDATE feeds SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?", (1,)
            )
            row = db.execute("SELECT deleted_at FROM feeds WHERE id = ?", (1,)).fetchone()
        assert row["deleted_at"] is not None


@requires_pg
class TestPostgresMigration:
    def test_add_column_if_missing(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            # Add a column the schema doesn't have, twice: both must succeed
            database._add_column_if_missing(db, "feeds", "probe_col", "TEXT")
            database._add_column_if_missing(db, "feeds", "probe_col", "TEXT")
            columns = db.execute(
                """
                SELECT column_name FROM information_schema.columns
                 WHERE table_name = 'feeds'
                """
            ).fetchall()
        assert "probe_col" in {c["column_name"] for c in columns}

    def test_oauth_states_has_user_id_column(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            columns = db.execute(
                """
                SELECT column_name FROM information_schema.columns
                 WHERE table_name = 'oauth_states'
                """
            ).fetchall()
        assert "user_id" in {c["column_name"] for c in columns}

    def test_oauth_apps_website_upsert(self, pg_env, monkeypatch):
        """Issue #7: the website column must exist on PG and the registration
        upsert (4 columns, ON CONFLICT) must round-trip through dict_row."""
        import oauth
        import settings as settings_mod

        database.init_db()
        with database.get_db() as db:
            columns = db.execute(
                """
                SELECT column_name FROM information_schema.columns
                 WHERE table_name = 'oauth_apps'
                """
            ).fetchall()
        assert "website" in {c["column_name"] for c in columns}

        calls = []

        class _Resp:
            def __init__(self, n):
                self._n = n

            def raise_for_status(self):
                pass

            def json(self):
                return {"client_id": f"pg-cid-{self._n}", "client_secret": "s"}

        def _pinned_request(method, url, *, timeout=None, headers=None,
                            follow_redirects=False, **kw):
            calls.append(kw.get("data"))
            return _Resp(len(calls))

        monkeypatch.setattr(oauth, "pinned_request", _pinned_request)
        monkeypatch.setattr(oauth, "validate_outbound_url", lambda url: None)
        monkeypatch.setattr(settings_mod, "APP_WEBSITE", "https://pg.example.org")

        first = oauth.get_or_create_app("https://pg.mastodon.example")
        assert calls[0]["website"] == "https://pg.example.org"
        # Cached path: reads row["website"] off a psycopg dict_row.
        assert oauth.get_or_create_app("https://pg.mastodon.example") == first
        assert len(calls) == 1

        # Changed config re-registers through the ON CONFLICT branch.
        monkeypatch.setattr(settings_mod, "APP_WEBSITE", "https://pg2.example.org")
        second = oauth.get_or_create_app("https://pg.mastodon.example")
        assert len(calls) == 2
        assert second["client_id"] != first["client_id"]
        with database.get_db() as db:
            rows = db.execute("SELECT client_id, website FROM oauth_apps").fetchall()
        assert len(rows) == 1
        assert rows[0]["website"] == "https://pg2.example.org"
        assert rows[0]["client_id"] == second["client_id"]

    def test_users_has_is_admin_column(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            columns = db.execute(
                """
                SELECT column_name FROM information_schema.columns
                 WHERE table_name = 'users'
                """
            ).fetchall()
            assert "is_admin" in {c["column_name"] for c in columns}
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (1, 'local', '')"
            )
            row = db.execute(
                "SELECT is_admin FROM users WHERE id = 1"
            ).fetchone()
        assert row["is_admin"] == 0
        # Exercise the qmark placeholder path of auth.is_admin on PG.
        import auth as auth_mod

        assert auth_mod.is_admin(1) is False
        with database.get_db() as db:
            db.execute("UPDATE users SET is_admin = 1 WHERE id = 1")
        assert auth_mod.is_admin(1) is True

    def test_system_settings_table_and_upsert(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO system_settings (key, value) VALUES ('smtp_host', 'a.example.com')"
            )
            db.execute(
                "INSERT INTO system_settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("smtp_host", "b.example.com"),
            )
            rows = db.execute(
                "SELECT key, value FROM system_settings WHERE key = 'smtp_host'"
            ).fetchall()
        assert len(rows) == 1
        assert rows[0]["value"] == "b.example.com"

    def test_email_tokens_roundtrip_on_pg(self, pg_env):
        import verification

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (77, 'tok@example.com', '')"
            )
        token = verification.issue_token(77, "verify")
        assert verification.consume_token(token, "verify") == 77
        # Single use on PG too
        assert verification.consume_token(token, "verify") is None

    def test_accounts_username_backfilled_on_legacy_table(self, pg_env):
        """A pre-existing hosted database created before `username` shipped
        must get the same backfill-from-`name` treatment as sqlite."""
        database.init_db()
        with database.get_db() as db:
            db.execute("DROP TABLE accounts")
            db.execute("""
                CREATE TABLE accounts (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    instance TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    user_id BIGINT NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute(
                "INSERT INTO accounts (name, instance, access_token)"
                " VALUES ('Alice (alice)', 'https://example.com', 'token')"
            )
            db.execute(
                "INSERT INTO accounts (name, instance, access_token)"
                " VALUES ('Bob', 'https://other.example.com', 'token2')"
            )

        database.init_db()

        with database.get_db() as db:
            rows = db.execute(
                "SELECT name, username FROM accounts ORDER BY id"
            ).fetchall()
        assert rows[0]["username"] == "alice"
        assert rows[1]["username"] == "Bob"

    def test_feeds_legacy_columns_backfilled_on_pg(self, pg_env):
        """Columns sqlite backfills for pre-existing feeds tables must also
        be backfilled on Postgres, not just present via CREATE TABLE IF NOT
        EXISTS (which is a no-op on a table that already exists)."""
        database.init_db()
        with database.get_db() as db:
            db.execute("DROP TABLE feeds CASCADE")
            db.execute("""
                CREATE TABLE feeds (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    feed_type TEXT DEFAULT 'rss',
                    poll_interval INTEGER DEFAULT 15,
                    last_fetched TIMESTAMP,
                    last_item_id TEXT,
                    user_id BIGINT NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        database.init_db()

        with database.get_db() as db:
            columns = {
                c["column_name"]
                for c in db.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'feeds'"
                ).fetchall()
            }
        for expected in ("lease_token", "lease_expires_at", "paused", "deleted_at", "etag", "last_modified", "poke_token", "last_poked_at", "echo_feed_token"):
            assert expected in columns, f"feeds.{expected} not backfilled on PG"

    def test_echoes_legacy_columns_backfilled_on_pg(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute("DROP TABLE echoes CASCADE")
            db.execute("""
                CREATE TABLE echoes (
                    id BIGSERIAL PRIMARY KEY,
                    feed_id INTEGER NOT NULL,
                    destination_type TEXT NOT NULL DEFAULT 'mastodon',
                    destination_id INTEGER NOT NULL,
                    template TEXT NOT NULL DEFAULT '{{ title }} {{ link }}',
                    visibility TEXT DEFAULT 'public',
                    enabled INTEGER DEFAULT 1,
                    user_id BIGINT NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        database.init_db()

        with database.get_db() as db:
            columns = {
                c["column_name"]
                for c in db.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'echoes'"
                ).fetchall()
            }
        for expected in (
            "filter_keywords",
            "filter_mode",
            "content_warning",
            "attach_image",
            "delivery_mode",
            "drip_limit",
            "deleted_at",
        ):
            assert expected in columns, f"echoes.{expected} not backfilled on PG"

    def test_posted_items_legacy_columns_backfilled_on_pg(self, pg_env):
        database.init_db()
        with database.get_db() as db:
            db.execute("DROP TABLE posted_items")
            db.execute("""
                CREATE TABLE posted_items (
                    id BIGSERIAL PRIMARY KEY,
                    echo_id INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    item_title TEXT,
                    item_url TEXT,
                    status TEXT NOT NULL,
                    error_message TEXT,
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

        database.init_db()

        with database.get_db() as db:
            columns = {
                c["column_name"]
                for c in db.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'posted_items'"
                ).fetchall()
            }
        for expected in (
            "claimed_at",
            "claim_token",
            "post_url",
            "attempt_count",
            "next_retry_at",
        ):
            assert expected in columns, f"posted_items.{expected} not backfilled on PG"

    def test_feeds_unique_index_rejects_duplicate_user_url(self, pg_env):
        import psycopg

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (1, 'u@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES ('Feed', 'https://x/feed', 1)"
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            with database.get_db() as db:
                db.execute(
                    "INSERT INTO feeds (name, url, user_id)"
                    " VALUES ('Feed dup', 'https://x/feed', 1)"
                )

    def test_feeds_readd_after_soft_delete_allowed_on_pg(self, pg_env):
        """The unique index is partial (WHERE deleted_at IS NULL): feeds are
        soft-deleted and never purged, so re-adding the same URL after a
        delete must not be permanently blocked."""
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (1, 'u@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES ('Feed', 'https://x/feed', 1)"
            )
            db.execute(
                "UPDATE feeds SET deleted_at = CURRENT_TIMESTAMP"
                " WHERE url = 'https://x/feed' AND user_id = 1"
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES ('Feed again', 'https://x/feed', 1)"
            )
            rows = db.execute(
                "SELECT * FROM feeds WHERE url = 'https://x/feed' AND user_id = 1"
            ).fetchall()
        assert len(rows) == 2

    def test_accounts_unique_index_rejects_duplicate_user_instance_username(
        self, pg_env
    ):
        import psycopg

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (1, 'u@example.com', '')"
            )
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Alice', 'alice', 'https://example.com', 'token', 1)"
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            with database.get_db() as db:
                db.execute(
                    "INSERT INTO accounts"
                    " (name, username, instance, access_token, user_id)"
                    " VALUES ('Alice again', 'alice', 'https://example.com',"
                    " 'token2', 1)"
                )

    def test_init_db_survives_duplicate_rows_and_dedupes_on_pg(self, pg_env):
        """Same upgrade-path guarantee as the sqlite suite: a legacy database
        with duplicate accounts (plain-INSERT oauth_callback) and duplicate
        active feeds must dedupe BEFORE the unique indexes are built, or the
        upgrade crashes at boot."""
        database.init_db()
        with database.get_db() as db:
            db.execute("DROP INDEX IF EXISTS idx_feeds_user_url")
            db.execute("DROP INDEX IF EXISTS idx_accounts_user_instance_username")
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Alice', 'alice', 'https://ex.com', 'old-token', 1)"
            )
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES ('Alice new', 'alice', 'https://ex.com', 'new-token', 1)"
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES ('F', 'https://ex.com/rss', 1)"
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES ('F2', 'https://ex.com/rss', 1)"
            )
            feed_ids = [
                r["id"] for r in db.execute(
                    "SELECT id FROM feeds ORDER BY id"
                ).fetchall()
            ]
            keep_feed_id, old_feed_id = feed_ids[0], feed_ids[1]
            acct_ids = [
                r["id"] for r in db.execute(
                    "SELECT id FROM accounts ORDER BY id"
                ).fetchall()
            ]
            # Accounts keep MAX(id) (freshest reconnect = second insert);
            # feeds keep MIN(id) (original = first insert).
            keep_acct_id, old_acct_id = acct_ids[1], acct_ids[0]
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (?, 'mastodon', ?, 't', 1)",
                (old_feed_id, old_acct_id),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title)"
                " VALUES (?, 'i1', 'A')",
                (keep_feed_id,),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title)"
                " VALUES (?, 'i2', 'keep')",
                (old_feed_id,),
            )

        # Pre-fix, this raised UniqueViolation from CREATE UNIQUE INDEX.
        database.init_db()

        with database.get_db() as db:
            accounts = db.execute(
                "SELECT id, access_token FROM accounts"
            ).fetchall()
            assert len(accounts) == 1
            # MAX(id) survives: the freshest reconnect wins.
            assert accounts[0]["access_token"] == "new-token"
            assert accounts[0]["id"] == keep_acct_id
            echo = db.execute(
                "SELECT destination_id FROM echoes"
            ).fetchone()
            # The echo must follow the surviving account.
            assert echo["destination_id"] == keep_acct_id
            active = db.execute(
                "SELECT id, deleted_at FROM feeds ORDER BY id"
            ).fetchall()
            assert len(active) == 2
            assert active[0]["deleted_at"] is None
            assert active[1]["deleted_at"] is not None
            items = db.execute(
                "SELECT feed_id, item_id FROM feed_items ORDER BY item_id"
            ).fetchall()
            assert [(r["feed_id"], r["item_id"]) for r in items] == [
                (keep_feed_id, "i1"),
                (keep_feed_id, "i2"),
            ]


@requires_pg
class TestPendingCleanupOnPostgres:
    """cleanup_pending_accounts() runs on real PG (timestamp compare + sentinel).

    The sentinel is a TIMESTAMP column here, so the cutoff comparison and the
    Python-side sentinel check must both survive psycopg's datetime reads.
    """

    def test_cleanup_deletes_old_pending_rows_on_pg(self, pg_env, monkeypatch):
        from datetime import timedelta

        import auth as auth_mod
        import scheduler

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        monkeypatch.setattr(settings, "PENDING_ACCOUNT_TTL_DAYS", 3)
        auth_mod._register_global.clear()
        database.init_db()
        old = (datetime.now(timezone.utc) - timedelta(days=5)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        fresh = (datetime.now(timezone.utc) - timedelta(days=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, trial_ends_at,"
                " created_at) VALUES (9, 'old-pending@example.com', '', 'trial', ?, ?)",
                ("2000-01-01 00:00:00", old),
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, trial_ends_at,"
                " created_at) VALUES (10, 'young-pending@example.com', '', 'trial', ?, ?)",
                ("2000-01-01 00:00:00", fresh),
            )
        assert scheduler.cleanup_pending_accounts() == 1
        with database.get_db() as db:
            rows = db.execute("SELECT id FROM users WHERE id IN (9, 10)").fetchall()
        assert [row["id"] for row in rows] == [10]


@requires_pg
class TestAppOnPostgres:
    """Full app request against PG — catches dialect leaks that schema-only
    tests can't (e.g. positional row indexing that works on sqlite Row but
    raises KeyError on psycopg dict rows)."""

    def test_dashboard_renders_on_pg(self, pg_env, monkeypatch):
        from fastapi.testclient import TestClient

        import auth as auth_mod
        import security
        from app import app

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)

        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, trial_ends_at)"
                " VALUES (9, 'pg@example.com', '', 'trial', NULL)"
            )
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", security.sign_session(9, "pg@example.com"))
            resp = c.get("/")
        assert resp.status_code == 200
        assert "Dashboard" in resp.text

    def test_admin_page_renders_on_pg(self, pg_env, monkeypatch):
        from fastapi.testclient import TestClient

        import auth as auth_mod
        import security
        from app import app

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)

        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin)"
                " VALUES (9, 'boss@example.com', '', 1)"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (10, 'minion@example.com', '')"
            )
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", security.sign_session(9, "boss@example.com"))
            resp = c.get("/admin")
        assert resp.status_code == 200
        assert "boss@example.com" in resp.text
        assert "minion@example.com" in resp.text

    def test_feed_edit_roundtrip_on_pg(self, pg_env, monkeypatch):
        from fastapi.testclient import TestClient

        import auth as auth_mod
        import security
        from app import app

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)

        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (9, 'pg@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (name, url, poll_interval, last_item_id, user_id)"
                " VALUES ('PG Feed', 'https://example.com/feed.xml', 15, 'item-1', 9)"
            )
            feed_id = db.execute(
                "SELECT id FROM feeds WHERE user_id = 9"
            ).fetchone()["id"]
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", security.sign_session(9, "pg@example.com"))
            edit = c.post(
                f"/api/feeds/{feed_id}/edit",
                data={
                    "name": "PG Renamed",
                    "url": "https://example.com/other.xml",
                    "poll_interval": "45",
                },
                follow_redirects=False,
            )
            page = c.get("/feeds")
        assert edit.status_code == 303
        assert page.status_code == 200
        assert "PG Renamed" in page.text
        with database.get_db() as db:
            row = db.execute(
                "SELECT name, url, poll_interval, last_item_id FROM feeds"
                f" WHERE id = {feed_id}"
            ).fetchone()
        assert row["name"] == "PG Renamed"
        assert row["url"] == "https://example.com/other.xml"
        assert row["poll_interval"] == 45
        assert row["last_item_id"] is None

    def test_poke_cooldown_sql_dialect_safe_on_pg(self, pg_env):
        """The poke cooldown compares last_poked_at in SQL against a string
        cutoff. On PG that column is a real TIMESTAMP, so pin that the implicit
        string→timestamp cast works in both directions (the `<=` poke gate and
        the atomic throttle update the route runs). Deliberately no app boot: the
        full-app scheduler threads race monkeypatch teardown and flake."""
        from datetime import timedelta

        database.init_db()
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id, poke_token, last_poked_at)"
                " VALUES ('PG', 'https://example.com/feed.xml', 1, 'tokpg', ?)",
                (old_time,),
            )
        cutoff = (now - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        with database.get_db() as db:
            # Old last_poked_at is before the cutoff → pokeable via atomic update.
            updated = db.execute(
                "UPDATE feeds SET last_poked_at = ? WHERE poke_token = ? AND deleted_at IS NULL"
                " AND (last_poked_at IS NULL OR last_poked_at <= ?)",
                (now.strftime("%Y-%m-%d %H:%M:%S"), "tokpg", cutoff),
            )
            assert updated.rowcount == 1
            # A second poke inside the cooldown window updates 0 rows (throttled).
            second = db.execute(
                "UPDATE feeds SET last_poked_at = ? WHERE poke_token = ? AND deleted_at IS NULL"
                " AND (last_poked_at IS NULL OR last_poked_at <= ?)",
                (now.strftime("%Y-%m-%d %H:%M:%S"), "tokpg", cutoff),
            )
            assert second.rowcount == 0

    def test_echo_feed_endpoints_on_pg(self, pg_env, monkeypatch):
        """Per-feed JSON/RSS crosspost feeds normalize PG datetime timestamps,
        apply NULL-safe ordering, and exclude private Mastodon / Tumblr rows."""
        import xml.etree.ElementTree as ET
        from fastapi.testclient import TestClient
        import app as app_mod

        monkeypatch.setattr(app_mod.settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(app_mod.settings, "BASE_URL", "https://pg.example.com")
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (11, 'echofeed@example.com', '')"
            )
            feed_id = db.execute(
                "INSERT INTO feeds (name, url, user_id, echo_feed_token)"
                " VALUES ('PG Blog', 'https://blog.example/rss', 11, 'tok-pg-echo')"
                " RETURNING id"
            ).fetchone()["id"]
            pub_echo = db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, visibility, user_id)"
                " VALUES (?, 'mastodon', 1, 'public', 11) RETURNING id",
                (feed_id,),
            ).fetchone()["id"]
            priv_echo = db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, visibility, user_id)"
                " VALUES (?, 'mastodon', 2, 'private', 11) RETURNING id",
                (feed_id,),
            ).fetchone()["id"]
            db.execute(
                "INSERT INTO posted_items"
                " (echo_id, item_id, item_title, item_url, status, post_url, posted_at)"
                " VALUES (?, 'i1', 'PG Hello', 'https://blog.example/1', 'success',"
                " 'https://social.example/@pg/1', '2026-12-30 05:15:00')",
                (pub_echo,),
            )
            db.execute(
                "INSERT INTO posted_items"
                " (echo_id, item_id, item_title, item_url, status, post_url, posted_at)"
                " VALUES (?, 'i2', 'PG Secret', 'https://blog.example/2', 'success',"
                " 'https://social.example/@pg/2', '2026-12-30 05:20:00')",
                (priv_echo,),
            )

        client = TestClient(app_mod.app)
        jresp = client.get("/echo-feed/tok-pg-echo.json")
        assert jresp.status_code == 200
        jdata = jresp.json()
        assert len(jdata["items"]) == 1
        assert jdata["items"][0]["url"] == "https://social.example/@pg/1"
        assert jdata["items"][0]["date_published"] == "2026-12-30T05:15:00Z"

        xresp = client.get("/echo-feed/tok-pg-echo.xml")
        assert xresp.status_code == 200
        root = ET.fromstring(xresp.text)
        assert root.findtext("channel/item/pubDate") == "Wed, 30 Dec 2026 05:15:00 GMT"

    def test_history_keyset_pagination_preserves_pg_microseconds(self, pg_env, monkeypatch):
        """Rows sharing the same second with different microseconds on PG must
        not be skipped or duplicated across keyset pages."""
        from fastapi.testclient import TestClient
        import app as app_mod
        import security

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        monkeypatch.setattr(app_mod, "HISTORY_PAGE_SIZE", 1)
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (12, 'pghist@example.com', '')"
            )
            feed_id = db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES ('PG Hist', 'https://blog.example/hist.xml', 12) RETURNING id"
            ).fetchone()["id"]
            echo_id = db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, user_id)"
                " VALUES (?, 'mastodon', 1, 12) RETURNING id",
                (feed_id,),
            ).fetchone()["id"]
            id_older = db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (?, 'm1', 'Micro Older', 'success', '2026-12-30 05:00:00.100000') RETURNING id",
                (echo_id,),
            ).fetchone()["id"]
            id_newer = db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (?, 'm2', 'Micro Newer', 'success', '2026-12-30 05:00:00.900000') RETURNING id",
                (echo_id,),
            ).fetchone()["id"]

        client = TestClient(app_mod.app)
        client.cookies.set(
            "feedecho_session", security.sign_session(12, "pghist@example.com")
        )
        p1 = client.get("/history")
        assert p1.status_code == 200
        assert f'id="history-row-{id_newer}"' in p1.text
        assert f'id="history-row-{id_older}"' not in p1.text

        cursor = app_mod._format_history_cursor(
            {"posted_at": datetime(2026, 12, 30, 5, 0, 0, 900000), "id": id_newer}
        )
        p2 = client.get("/history", params={"after": cursor})
        assert p2.status_code == 200
        assert f'id="history-row-{id_older}"' in p2.text
        assert f'id="history-row-{id_newer}"' not in p2.text
        assert "Showing 2–2 of 2" in p2.text

    def test_history_page_renders_on_pg(self, pg_env, monkeypatch):
        """Timestamps come back as datetime objects on PG; the iso_utc /
        utc_text filters must render them without calling string methods."""
        from fastapi.testclient import TestClient

        import auth as auth_mod
        import security
        from app import app

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)

        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (9, 'pg@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id)"
                " VALUES (1, 'PG Feed', 'https://example.com/feed.xml', 9)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id,"
                " template, user_id)"
                " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 9)"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status)"
                " VALUES (1, 'pg-item-1', 'PG Item', 'queued')"
            )
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", security.sign_session(9, "pg@example.com"))
            page = c.get("/history")
            dash = c.get("/")
        assert page.status_code == 200
        assert "Drip-waiting" in page.text
        assert "held for hourly drip limit" in page.text
        assert '<span class="badge badge-danger">Failed</span>' not in page.text
        # The filter received a psycopg datetime and rendered a valid ISO
        # attribute (this is the crash path the test exists to cover).
        import re

        assert re.search(
            r'datetime="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"', page.text
        )
        assert dash.status_code == 200
        assert "Drip-waiting" in dash.text
        assert "held for hourly drip limit" in dash.text

    def test_history_filters_on_pg(self, pg_env, monkeypatch):
        """The filter queries (issue #16) must hold on Postgres too.

        They add SELECT DISTINCT plus ORDER BY on an output-column position
        over the destination CASE expression — sqlite tolerates shapes PG
        rejects, so the filtered page and both dropdowns are exercised here.
        """
        from fastapi.testclient import TestClient

        import auth as auth_mod
        import security
        from app import app

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)

        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash)"
                " VALUES (9, 'pg@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id)"
                " VALUES (1, 'PG Alpha', 'https://example.com/alpha.xml', 9)"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id)"
                " VALUES (2, 'PG Beta', 'https://example.com/beta.xml', 9)"
            )
            db.execute(
                "INSERT INTO accounts (id, name, username, instance, access_token,"
                " user_id) VALUES (1, 'Masto', 'alice', 'https://mastodon.example',"
                " 'token', 9)"
            )
            db.execute(
                "INSERT INTO bluesky_accounts (id, name, handle, app_password, pds,"
                " user_id) VALUES (1, 'Bsky', 'alice.bsky.social', 'pw',"
                " 'https://bsky.social', 9)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (1, 1, 'mastodon', 1, '{{ title }}', 9)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (2, 2, 'mastodon', 1, '{{ title }}', 9)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (3, 1, 'bluesky', 1, '{{ title }}', 9)"
            )
            for echo_id, title in ((1, "PG Alpha Masto"), (2, "PG Beta Masto"), (3, "PG Alpha Bsky")):
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, status)"
                    f" VALUES ({echo_id}, 'pg-item-{echo_id}', '{title}', 'success')"
                )
        with TestClient(app) as c:
            c.cookies.set("feedecho_session", security.sign_session(9, "pg@example.com"))
            unfiltered = c.get("/history")
            by_feed = c.get("/history?feed=1")
            by_dest = c.get("/history?account=bluesky:1")
            both = c.get("/history?feed=1&account=mastodon:1")
            bogus = c.get("/history?feed=nope&account=nope:nope")
        assert unfiltered.status_code == 200
        # Both dropdowns populated from history rows.
        assert "PG Alpha" in unfiltered.text and "PG Beta" in unfiltered.text
        assert "@alice@mastodon.example" in unfiltered.text
        assert "@alice.bsky.social" in unfiltered.text
        assert by_feed.status_code == 200
        assert "PG Alpha Masto" in by_feed.text
        assert "PG Alpha Bsky" in by_feed.text
        assert "PG Beta Masto" not in by_feed.text
        assert by_dest.status_code == 200
        assert "PG Alpha Bsky" in by_dest.text
        assert "PG Alpha Masto" not in by_dest.text
        assert both.status_code == 200
        assert "PG Alpha Masto" in both.text
        assert "PG Alpha Bsky" not in both.text
        assert bogus.status_code == 200
        assert "PG Beta Masto" in bogus.text


@requires_pg
class TestPostgresTimestampReads:
    """Regressions for TIMESTAMP columns read back as psycopg datetimes.

    sqlite hands these columns back as the TEXT that was written, so code
    that parses or compares them in Python passed the sqlite suite while
    raising TypeError on Postgres only. Both bugs below shipped in
    v1.13.4 and were invisible to every existing test.
    """

    def test_bsky_session_reuses_unexpired_cached_jwt(self, pg_env, monkeypatch):
        """A cached, unexpired session must be reused without any network I/O.

        Before the fix, `session_expires_at > _now()` compared a datetime
        against a str, raised TypeError, and the caller logged "Bluesky
        session failed" for every post after the first one.
        """
        import scheduler

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (7, 'b@example.com', '')"
            )
            db.execute(
                "INSERT INTO bluesky_accounts (id, name, handle, app_password, did,"
                " pds, access_jwt, refresh_jwt, session_expires_at, user_id)"
                " VALUES (1, 'B', 'b.example.com', 'pw', 'did:plc:abc',"
                " 'https://pds.example.com', 'cached-jwt', 'refresh-jwt', ?, 7)",
                (scheduler._timestamp_after(3600),),
            )
            account = db.execute(
                "SELECT * FROM bluesky_accounts WHERE id = 1"
            ).fetchone()

        # Any network call means the cache was not honoured.
        def _boom(*args, **kwargs):
            raise AssertionError("network call made despite a valid cached session")

        monkeypatch.setattr(scheduler, "resolve_pds", _boom)
        monkeypatch.setattr(scheduler, "refresh_session", _boom)
        monkeypatch.setattr(scheduler, "create_session", _boom)

        assert isinstance(
            account["session_expires_at"], datetime
        ), "psycopg should return a datetime here; test would be vacuous otherwise"

        session = scheduler._bsky_session(account)
        assert session["access_jwt"] == "cached-jwt"
        assert session["pds"] == "https://pds.example.com"
        assert session["did"] == "did:plc:abc"

    def test_bsky_session_refreshes_expired_cached_jwt(self, pg_env, monkeypatch):
        """The mirror case: an expired cached JWT must still trigger a refresh."""
        import scheduler

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (7, 'b@example.com', '')"
            )
            db.execute(
                "INSERT INTO bluesky_accounts (id, name, handle, app_password, did,"
                " pds, access_jwt, refresh_jwt, session_expires_at, user_id)"
                " VALUES (1, 'B', 'b.example.com', 'pw', 'did:plc:abc',"
                " 'https://pds.example.com', 'stale-jwt', 'refresh-jwt', ?, 7)",
                (scheduler._timestamp_after(-3600),),
            )
            account = db.execute(
                "SELECT * FROM bluesky_accounts WHERE id = 1"
            ).fetchone()

        monkeypatch.setattr(
            scheduler,
            "refresh_session",
            lambda pds, jwt: {
                "did": "did:plc:abc",
                "access_jwt": "fresh-jwt",
                "refresh_jwt": "new-refresh",
                "expires_at": scheduler._timestamp_after(3600),
            },
        )
        monkeypatch.setattr(
            scheduler,
            "create_session",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("should have refreshed, not re-logged-in")
            ),
        )

        session = scheduler._bsky_session(account)
        assert session["access_jwt"] == "fresh-jwt"

    def test_poll_interval_is_honoured_on_pg(self, pg_env, monkeypatch):
        """Only feeds past their poll_interval are due.

        Before the fix, `last_fetched.replace("T", " ")` raised TypeError on
        a datetime, the handler treated that as "malformed, so due", and
        every feed was polled on every 2-minute tick.
        """
        import scheduler

        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (7, 'p@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, poll_interval, last_fetched, user_id)"
                " VALUES (1, 'Fresh', 'https://a.example.com/feed', 60, ?, 7)",
                (scheduler._timestamp_after(-5 * 60),),
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, poll_interval, last_fetched, user_id)"
                " VALUES (2, 'Stale', 'https://b.example.com/feed', 60, ?, 7)",
                (scheduler._timestamp_after(-2 * 60 * 60),),
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, poll_interval, last_fetched, user_id)"
                " VALUES (3, 'Never', 'https://c.example.com/feed', 60, NULL, 7)"
            )
            row = db.execute("SELECT last_fetched FROM feeds WHERE id = 1").fetchone()
        assert isinstance(
            row["last_fetched"], datetime
        ), "psycopg should return a datetime here; test would be vacuous otherwise"

        checked: list[int] = []
        monkeypatch.setattr(scheduler, "check_feed", lambda fid: checked.append(fid))
        scheduler.check_all_feeds()

        assert 1 not in checked, "feed fetched 5 min ago is not due at a 60 min interval"
        assert sorted(checked) == [2, 3]

    def test_posted_at_is_written_as_utc_not_session_timezone(self, pg_env):
        """posted_at must be app-generated UTC, comparable with _drip_rate's window.

        Postgres CURRENT_TIMESTAMP resolves in the session time zone, so it
        would silently skew the drip window on any server not running UTC.
        This is now belt-and-suspenders: (1) posted_at is always bound
        explicitly via _now() rather than left to a CURRENT_TIMESTAMP
        default, and (2) _pg_connect pins every new connection's session
        time zone to UTC immediately after connect. The database default is
        flipped to a hostile non-UTC zone here to prove #2: even a
        misconfigured server default cannot leak through the per-connection
        pin (get_db opens a new connection per call, so a stray per-session
        SET on this test's own connection would not reach the code under
        test — only the database-level default does, which the pin then
        overrides on every connection including this test's own follow-up
        checks).
        """
        import scheduler

        database.init_db()
        with database.get_db() as db:
            dbname = db.execute("SELECT current_database() AS d").fetchone()["d"]
            db.execute(
                "INSERT INTO users (id, email, password_hash) VALUES (7, 'd@example.com', '')"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id)"
                " VALUES (1, 'F', 'https://a.example.com/feed', 7)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (1, 1, 'mastodon', 1, '{{ title }}', 7)"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, status, claim_token)"
                " VALUES (1, 1, 'item-1', 'pending', 'tok')"
            )

        with database.get_db() as db:
            db.execute(f'ALTER DATABASE "{dbname}" SET TIME ZONE \'America/New_York\'')
        try:
            assert scheduler._update_post(1, "tok", "success") is True
            with database.get_db() as db:
                # The handshake-level pin wins over the hostile database
                # default: every fresh connection is forced back to UTC, so
                # this reads 'UTC' rather than the 'America/New_York' just
                # set above. If this ever reads back "America/New_York",
                # the connect-time pin (finding #5 / database._pg_connect)
                # regressed.
                assert db.execute(
                    "SELECT current_setting('TimeZone') AS tz"
                ).fetchone()["tz"] == "UTC", (
                    "connection-level UTC pin did not override the hostile"
                    " database default; the handshake timezone option"
                    " regressed"
                )
                stored = db.execute(
                    "SELECT posted_at FROM posted_items WHERE id = 1"
                ).fetchone()["posted_at"]
            # Within a minute of UTC now, not offset by the session time zone.
            stored_utc = database.as_utc_naive(stored)
            assert stored_utc is not None, f"posted_at unparseable: {stored!r}"
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            delta = abs((stored_utc - now_utc).total_seconds())
            assert delta < 60, f"posted_at {stored!r} is not UTC (delta {delta}s)"
            # And the drip window, which compares against a UTC string, sees it.
            assert scheduler._drip_rate(1) == 1
        finally:
            with database.get_db() as db:
                db.execute(f'ALTER DATABASE "{dbname}" RESET TIME ZONE')


@requires_pg
class TestEchoBoosterConditionalFlip:
    """The per-echo booster route's atomic conditional UPDATE must behave
    identically on Postgres: the correlated subquery over accounts decides
    whether the flip matches (dialect coverage for the d97d5cc gate fix)."""

    _FLIP_SQL = """
        UPDATE echoes SET booster_enabled = 1 - booster_enabled
        WHERE id = ? AND user_id = ? AND destination_type = 'mastodon'
          AND deleted_at IS NULL
          AND COALESCE((
                SELECT a.booster_enabled FROM accounts a
                WHERE a.id = echoes.destination_id AND a.user_id = echoes.user_id
              ), 0) = 0
    """

    def _seed(self):
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
                " VALUES (1, 'acc', 'acc', 'https://m.example', 'x', 1)"
            )
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id)"
                " VALUES (1, 'f', 'https://f.example/rss', 1)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, user_id)"
                " VALUES (1, 1, 'mastodon', 1, 1)"
            )

    def test_flip_matches_while_account_boost_off(self, pg_env):
        self._seed()
        with database.get_db() as db:
            cur = db.execute(self._FLIP_SQL, (1, 1))
            assert cur.rowcount == 1
            row = db.execute("SELECT booster_enabled FROM echoes WHERE id = 1").fetchone()
        assert row["booster_enabled"] == 1

    def test_flip_refused_while_account_boost_on(self, pg_env):
        self._seed()
        with database.get_db() as db:
            db.execute("UPDATE accounts SET booster_enabled = 1 WHERE id = 1")
            cur = db.execute(self._FLIP_SQL, (1, 1))
            assert cur.rowcount == 0
            row = db.execute("SELECT booster_enabled FROM echoes WHERE id = 1").fetchone()
        assert row["booster_enabled"] == 0


@requires_pg
class TestPostgresConnectionPool:
    def test_pool_reuses_connections_preserves_utc_and_closes_cleanly(self, pg_env):
        database.close_db_pool()
        database.init_db_pool()
        try:
            pids = set()
            for _ in range(10):
                with database.get_db() as db:
                    row = db.execute(
                        "SELECT pg_backend_pid() AS pid, current_setting('TimeZone') AS tz"
                    ).fetchone()
                    pids.add(row["pid"])
                    assert row["tz"] == "UTC"

            # Sequential calls must reuse connections from the pool rather than
            # opening 10 fresh backends.
            assert len(pids) <= settings.DB_POOL_MAX

            # Trigger a rollback and confirm the pooled connection still has UTC.
            with pytest.raises(RuntimeError, match="force rollback"):
                with database.get_db() as db:
                    db.execute("SELECT 1")
                    raise RuntimeError("force rollback")

            with database.get_db() as db:
                tz = db.execute("SELECT current_setting('TimeZone') AS tz").fetchone()["tz"]
            assert tz == "UTC"
        finally:
            database.close_db_pool()

        # Lazy re-initialization after close_db_pool() works transparently.
        with database.get_db() as db:
            assert db.execute("SELECT 1 AS n").fetchone()["n"] == 1
        database.close_db_pool()


@requires_pg
class TestPostgresHistoryLocalDatesAndReaderDeltas:
    """PG dialect coverage for PR #100 (/history local-tz bounds) and PR #102
    (UPDATE ... RETURNING id + saved-search delta & dirty recomputation)."""

    def _make_client(self, monkeypatch, uid=201, email="pg201@example.com"):
        from fastapi.testclient import TestClient

        import app as app_mod
        import auth as auth_mod
        import scheduler
        import security

        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
        monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
        auth_mod._login_attempts.clear()
        auth_mod._register_attempts.clear()
        database.init_db()
        app_mod._saved_search_counts_cache.invalidate(uid)
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, email_verified, plan, trial_ends_at)"
                " VALUES (?, ?, '', 1, 'paid', NULL)",
                (uid, email),
            )
        client = TestClient(app_mod.app)
        client.cookies.set("feedecho_session", security.sign_session(uid, email))
        return app_mod, client

    def test_history_local_timezone_date_filters_on_pg(self, pg_env, monkeypatch):
        _, client = self._make_client(monkeypatch, uid=201, email="pghist@example.com")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id) VALUES (1, 'PG Feed', 'https://example.com/rss', 201)"
            )
            db.execute(
                "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
                " VALUES (1, 'PG Masto', 'u', 'https://mastodon.social', 'tok', 201)"
            )
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
                " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 201)"
            )
            # In America/Los_Angeles (UTC-8 in December):
            # 2026-12-30 PST spans [2026-12-30 08:00:00, 2026-12-31 08:00:00) UTC
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 1, 'p1', 'Late Dec 29 PST', 'success', '2026-12-30 07:59:59')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (2, 1, 'p2', 'In Dec 30 PST', 'success', '2026-12-30 08:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (3, 1, 'p3', 'Midnight Dec 31 PST', 'success', '2026-12-31 08:00:00')"
            )

        with client:
            r_iana = client.get(
                "/history",
                params={"date_from": "2026-12-30", "date_to": "2026-12-30", "tz": "America/Los_Angeles"},
            )
            r_off = client.get(
                "/history",
                params={"date_from": "2026-12-30", "date_to": "2026-12-30", "tz_offset": "480"},
            )
        for resp in (r_iana, r_off):
            assert resp.status_code == 200
            assert "Late Dec 29 PST" not in resp.text
            assert "In Dec 30 PST" in resp.text
            assert "Midnight Dec 31 PST" not in resp.text

    def test_reader_mark_read_unread_returning_and_saved_search_deltas_on_pg(
        self, pg_env, monkeypatch
    ):
        import re

        app_mod, client = self._make_client(monkeypatch, uid=202, email="pgreader@example.com")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (id, name, url, user_id, read_enabled)"
                " VALUES (10, 'AI News', 'https://ai.example.com/rss', 202, 1)"
            )
            db.execute(
                "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
                " VALUES (1, 10, 'a1', 'AI Alpha', 'alpha', '', 0, 0, '2026-12-30 10:00:00')"
            )
            db.execute(
                "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
                " VALUES (2, 10, 'a2', 'AI Beta', 'beta', '', 0, 0, '2026-12-30 11:00:00')"
            )
            db.execute(
                "INSERT INTO feed_items (id, feed_id, item_id, title, content, summary, is_read, starred, published_at)"
                " VALUES (3, 10, 'a3', 'AI Gamma', 'gamma', '', 1, 0, '2026-12-30 12:00:00')"
            )

        def _badge(html: str, sid: int) -> int:
            m = re.search(rf'href="/reader\?saved={sid}(?:&amp;fulltext=1)?"', html, re.S)
            assert m is not None, f"saved search {sid} link missing"
            anchor = html[m.start(): html.find("</a>", m.end()) + 4]
            badge = re.search(r'class="reader-search-count"[^>]*>(\d+)</span>', anchor)
            return int(badge.group(1)) if badge else 0

        with client:
            sid = client.post(
                "/api/saved-searches",
                data={"name": "AI Unread", "query": "AI is:unread"},
                headers={"Accept": "application/json"},
            ).json()["id"]
            # Warm cache -> 2 unread AI items
            assert _badge(client.get("/reader?view=all").text, sid) == 2

            # Delta update via UPDATE ... RETURNING id (item 3 already read -> count=1)
            r_mr = client.post("/api/reader/mark-read", data={"ids": "1,3"})
            assert r_mr.status_code == 200
            assert r_mr.json()["count"] == 1
            assert _badge(client.get("/reader?view=all").text, sid) == 1

            # mark-unread via UPDATE ... RETURNING id (item 2 already unread -> count=1)
            r_mu = client.post("/api/reader/mark-unread", data={"ids": "1,2"})
            assert r_mu.status_code == 200
            assert r_mu.json()["count"] == 1
            assert _badge(client.get("/reader?view=all").text, sid) == 2

            # Force dirty recomputation path with outer WHERE pushdown
            monkeypatch.setattr(app_mod, "_SAVED_SEARCH_DELTA_LIMIT", 1)
            r_bulk = client.post("/api/reader/mark-read", data={"ids": "1,2"})
            assert r_bulk.status_code == 200
            assert r_bulk.json()["count"] == 2
            entry = app_mod._saved_search_counts_cache._store[202]
            assert sid in entry.dirty_ids
            assert _badge(client.get("/reader?view=all").text, sid) == 0
            assert sid not in app_mod._saved_search_counts_cache._store[202].dirty_ids
