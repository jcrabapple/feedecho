"""Tests for database layer."""

import pytest
import os
import tempfile
from pathlib import Path
from database import get_db, init_db


@pytest.fixture
def temp_db(monkeypatch):
    """Use a temp database for each test."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        monkeypatch.setattr("database.DB_PATH", db_path)
        init_db()
        yield db_path


class TestDatabaseInit:
    def test_creates_all_tables(self, temp_db):
        with get_db() as db:
            tables = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            table_names = [t["name"] for t in tables]
            assert "accounts" in table_names
            assert "feeds" in table_names
            assert "echoes" in table_names
            assert "posted_items" in table_names


class TestAccounts:
    def test_insert_and_query(self, temp_db):
        with get_db() as db:
            db.execute(
                "INSERT INTO accounts (name, instance, access_token) VALUES (?, ?, ?)",
                ("Test", "https://example.com", "token123"),
            )
            rows = db.execute("SELECT * FROM accounts").fetchall()
            assert len(rows) == 1
            assert rows[0]["name"] == "Test"
            assert rows[0]["instance"] == "https://example.com"
            assert rows[0]["access_token"] == "token123"


class TestDripItemsMigration:
    def test_attempts_column_added_to_legacy_table(self, temp_db):
        # Simulate a DB created by the first 1.11.0 schema draft, which
        # shipped drip_items without the attempts column.
        with get_db() as db:
            db.execute("DROP TABLE drip_items")
            db.execute(
                """
                CREATE TABLE drip_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    echo_id INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    item_json TEXT NOT NULL,
                    queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(echo_id, item_id),
                    FOREIGN KEY (echo_id) REFERENCES echoes(id) ON DELETE CASCADE
                )
                """
            )

        init_db()

        with get_db() as db:
            cols = {row["name"] for row in db.execute("PRAGMA table_info(drip_items)")}
        assert "attempts" in cols


class TestEchoes:
    def test_cascade_delete_with_feed(self, temp_db):
        with get_db() as db:
            # Create feed, account, echo
            db.execute(
                "INSERT INTO feeds (name, url) VALUES (?, ?)",
                ("Test Feed", "https://example.com/feed.xml"),
            )
            db.execute(
                "INSERT INTO accounts (name, instance, access_token) VALUES (?, ?, ?)",
                ("Test", "https://example.com", "token"),
            )
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template) VALUES (?, ?, ?, ?)",
                (1, "mastodon", 1, "{{ title }}"),
            )
            # Direct SQL DELETE still cascades (schema-level safety net);
            # the app itself soft-deletes feeds to preserve history.
            db.execute("DELETE FROM feeds WHERE id = 1")
            echoes = db.execute("SELECT * FROM echoes").fetchall()
            assert len(echoes) == 0

    def test_email_account_crud(self, temp_db):
        with get_db() as db:
            db.execute(
                "INSERT INTO email_accounts (name, email) VALUES (?, ?)",
                ("Test User", "user@example.com"),
            )
            rows = db.execute("SELECT * FROM email_accounts").fetchall()
            assert len(rows) == 1
            assert rows[0]["email"] == "user@example.com"

    def test_settings_crud(self, temp_db):
        with get_db() as db:
            db.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                ("smtp_host", "smtp.example.com"),
            )
            row = db.execute("SELECT value FROM settings WHERE key = 'smtp_host'").fetchone()
            assert row["value"] == "smtp.example.com"


class TestAccountsUsernameMigration:
    def test_username_backfilled_on_legacy_table(self, temp_db):
        # Simulate a database created before `username` shipped on the
        # accounts table (the same shape a pre-existing hosted Postgres
        # database would have before finding #1's fix).
        with get_db() as db:
            db.execute("DROP TABLE accounts")
            db.execute(
                """
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    instance TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            db.execute(
                "INSERT INTO accounts (name, instance, access_token) VALUES (?, ?, ?)",
                ("Alice (alice)", "https://example.com", "token"),
            )
            db.execute(
                "INSERT INTO accounts (name, instance, access_token) VALUES (?, ?, ?)",
                ("Bob", "https://other.example.com", "token2"),
            )

        init_db()

        with get_db() as db:
            rows = db.execute(
                "SELECT name, username FROM accounts ORDER BY id"
            ).fetchall()
        assert rows[0]["username"] == "alice"
        assert rows[1]["username"] == "Bob"


class TestFeedsUniqueConstraint:
    def test_duplicate_user_url_rejected(self, temp_db):
        import sqlite3

        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Feed", "https://example.com/feed.xml", 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            with get_db() as db:
                db.execute(
                    "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                    ("Feed dup", "https://example.com/feed.xml", 1),
                )

    def test_same_url_different_user_allowed(self, temp_db):
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Feed", "https://example.com/feed.xml", 1),
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Feed", "https://example.com/feed.xml", 2),
            )
            rows = db.execute("SELECT * FROM feeds").fetchall()
        assert len(rows) == 2

    def test_readd_after_soft_delete_allowed(self, temp_db):
        """The unique index is partial (WHERE deleted_at IS NULL): feeds are
        soft-deleted and never purged, and import_export.py's own dedup
        lookup already ignores soft-deleted rows, so re-adding the same URL
        after a delete must not be permanently blocked."""
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Feed", "https://example.com/feed.xml", 1),
            )
            db.execute(
                "UPDATE feeds SET deleted_at = CURRENT_TIMESTAMP"
                " WHERE url = ? AND user_id = ?",
                ("https://example.com/feed.xml", 1),
            )
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Feed again", "https://example.com/feed.xml", 1),
            )
            rows = db.execute(
                "SELECT * FROM feeds WHERE url = ? AND user_id = ?",
                ("https://example.com/feed.xml", 1),
            ).fetchall()
        assert len(rows) == 2


class TestAccountsUniqueConstraint:
    def test_duplicate_user_instance_username_rejected(self, temp_db):
        import sqlite3

        with get_db() as db:
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES (?, ?, ?, ?, ?)",
                ("Alice", "alice", "https://example.com", "token", 1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            with get_db() as db:
                db.execute(
                    "INSERT INTO accounts"
                    " (name, username, instance, access_token, user_id)"
                    " VALUES (?, ?, ?, ?, ?)",
                    ("Alice again", "alice", "https://example.com", "token2", 1),
                )


class TestUpgradeDedupe:
    """Pre-upgrade databases can already hold duplicate rows the new unique
    indexes would reject: oauth_callback/add_account were plain INSERTs on
    every reconnect. init_db must dedupe them BEFORE building the indexes,
    or the upgrade crashes at boot (v1.39.0 Discord-hash failure class)."""

    def _make_legacy_duplicates(self, db):
        db.execute("DROP INDEX IF EXISTS idx_feeds_user_url")
        db.execute("DROP INDEX IF EXISTS idx_accounts_user_instance_username")
        # Two accounts rows for the same logical account (user, instance,
        # username) — the reconnect created a second row; echoes point at
        # the OLD one.
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token, user_id)"
            " VALUES ('Alice', 'alice', 'https://ex.com', 'old-token', 1)"
        )
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token, user_id)"
            " VALUES ('Alice new', 'alice', 'https://ex.com', 'new-token', 1)"
        )
        # Two ACTIVE feeds rows with the same (user_id, url) — feeds first,
        # the echoes below carry an FK on feed_id.
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES ('F', 'https://ex.com/rss', 1)"
        )
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES ('F2', 'https://ex.com/rss', 1)"
        )
        db.execute(
            "INSERT INTO echoes (feed_id, destination_type, destination_id,"
            " template, user_id) VALUES (1, 'mastodon', 1, 't', 1)"
        )
        db.execute(
            "INSERT INTO queued_posts (user_id, item_id, feed_id,"
            " destination_type, destination_id, content, scheduled_at)"
            " VALUES (1, 'i1', 1, 'mastodon', 1, 'c', '2026-01-01 00:00:00')"
        )
        # Items on both rows: one collides with the kept feed's items, one
        # must be repointed.
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title) VALUES (1, 'i1', 'A')"
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'i1', 'dup')"
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'i2', 'keep')"
        )

    def test_init_db_survives_duplicate_rows_and_dedupes(self, temp_db):
        with get_db() as db:
            self._make_legacy_duplicates(db)

        # Pre-fix, this raised IntegrityError from CREATE UNIQUE INDEX.
        init_db()

        with get_db() as db:
            accounts = db.execute(
                "SELECT id, username, access_token FROM accounts"
            ).fetchall()
            assert len(accounts) == 1
            # MAX(id) survives: the freshest reconnect wins.
            assert accounts[0]["username"] == "alice"
            assert accounts[0]["access_token"] == "new-token"
            echo = db.execute(
                "SELECT destination_id FROM echoes"
            ).fetchone()
            assert echo["destination_id"] == accounts[0]["id"]
            qp = db.execute(
                "SELECT destination_id FROM queued_posts"
            ).fetchone()
            assert qp["destination_id"] == accounts[0]["id"]
            active = db.execute(
                "SELECT id, deleted_at FROM feeds ORDER BY id"
            ).fetchall()
            # MIN(id) survives; the duplicate is soft-deleted, never
            # hard-deleted (posted_items history keeps pointing at it).
            assert len(active) == 2
            assert active[0]["deleted_at"] is None
            assert active[1]["deleted_at"] is not None
            items = db.execute(
                "SELECT feed_id, item_id FROM feed_items ORDER BY item_id"
            ).fetchall()
            # Colliding item dropped, non-colliding item repointed to the
            # kept feed.
            assert [(r["feed_id"], r["item_id"]) for r in items] == [
                (active[0]["id"], "i1"),
                (active[0]["id"], "i2"),
            ]
            idx = db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
                " AND name IN ('idx_feeds_user_url',"
                " 'idx_accounts_user_instance_username')"
            ).fetchall()
            assert len(idx) == 2

    def test_echo_collision_merged_not_duplicated(self, temp_db):
        """If the surviving feed already has an echo to the same account, a
        blind feed_id repoint of the duplicate feed's echo would leave TWO
        identical echoes on one feed and every new item would post twice.
        The dedupe must merge: posted_items move to the surviving echo and
        the colliding echo is deleted."""
        with get_db() as db:
            self._make_legacy_duplicates(db)
            # Base helper already created E1 (feed 1 = survivor, account 1).
            # Add E2 on the DUPLICATE feed with the same destination: after
            # the feed dedupe it would collide with E1 (same feed, same
            # destination) and must be merged into it.
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id,"
                " template, user_id) VALUES (2, 'mastodon', 1, 't', 1)"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, status)"
                " VALUES (2, 'i9', 'sent')"
            )

        init_db()

        with get_db() as db:
            echoes = db.execute(
                "SELECT id, feed_id, destination_id FROM echoes"
            ).fetchall()
            assert len(echoes) == 1, (
                "echo collision was not merged: duplicate echo survived"
            )
            posts = db.execute(
                "SELECT echo_id, item_id FROM posted_items WHERE item_id = 'i9'"
            ).fetchall()
            # History preserved, moved onto the surviving echo.
            assert len(posts) == 1
            assert posts[0]["echo_id"] == echoes[0]["id"]

    def test_conflict_do_nothing_insert_reports_rowcount_zero(self, temp_db):
        """The exact INSERT the OPML import route relies on: a conflicting
        insert must be skipped silently and report rowcount 0, not raise."""
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES ('F', 'https://x/rss', 1)"
            )
            cur = db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(user_id, url) WHERE deleted_at IS NULL DO NOTHING",
                ("F2", "https://x/rss", 1),
            )
            assert cur.rowcount == 0
            cur2 = db.execute(
                "INSERT INTO feeds (name, url, user_id)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(user_id, url) WHERE deleted_at IS NULL DO NOTHING",
                ("F3", "https://x/other", 1),
            )
            assert cur2.rowcount == 1


class TestSqliteConnectionPooling:
    def test_reuses_connection_and_runs_pragmas_once_per_path(
        self, monkeypatch, tmp_path
    ):
        import sqlite3
        import database

        db_path = tmp_path / "reuse.db"
        database.close_db_pool()
        monkeypatch.setattr(database, "DB_PATH", db_path)

        connect_calls = 0
        pragma_calls = []
        real_connect = sqlite3.connect

        class CountingConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if isinstance(sql, str) and sql.strip().upper().startswith("PRAGMA "):
                    pragma_calls.append(sql.strip())
                return super().execute(sql, *args, **kwargs)

        def tracked_connect(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            kwargs["factory"] = CountingConnection
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(database.sqlite3, "connect", tracked_connect)

        try:
            seen_ids = set()
            for _ in range(10):
                with database.get_db() as db:
                    seen_ids.add(id(db))
                    assert db.execute("SELECT 1").fetchone()[0] == 1
            assert connect_calls == 1
            assert len(seen_ids) == 1
            assert pragma_calls.count("PRAGMA foreign_keys=ON") == 1
            assert pragma_calls.count("PRAGMA busy_timeout=30000") == 1
        finally:
            database.close_db_pool()

    def test_db_path_switch_closes_stale_handle_and_opens_new(
        self, monkeypatch, tmp_path
    ):
        import sqlite3
        import database

        db1 = tmp_path / "first.db"
        db2 = tmp_path / "second.db"
        database.close_db_pool()

        try:
            monkeypatch.setattr(database, "DB_PATH", db1)
            database.init_db()
            with database.get_db() as db:
                first_conn = db
                db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    ("which", "first"),
                )

            monkeypatch.setattr(database, "DB_PATH", db2)
            database.init_db()
            with database.get_db() as db:
                second_conn = db
                db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    ("which", "second"),
                )
                row = db.execute(
                    "SELECT value FROM settings WHERE key = 'which'"
                ).fetchone()
                assert row["value"] == "second"

            assert second_conn is not first_conn
            with pytest.raises(sqlite3.ProgrammingError):
                first_conn.execute("SELECT 1")
        finally:
            database.close_db_pool()

    def test_nested_get_db_isolates_inner_and_outer_transactions(self, temp_db):
        import database

        # Case 1: Outer writes; inner reads on an isolated overflow connection
        # (cannot see outer's uncommitted row) and rolls back on exception
        # without rolling back outer's transaction.
        with database.get_db() as outer:
            outer.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                ("outer_ok", "1"),
            )
            with pytest.raises(RuntimeError, match="inner boom"):
                with database.get_db() as inner:
                    assert inner is not outer
                    seen = inner.execute(
                        "SELECT value FROM settings WHERE key = 'outer_ok'"
                    ).fetchone()
                    assert seen is None
                    raise RuntimeError("inner boom")

        with database.get_db() as db:
            keys = {r["key"] for r in db.execute("SELECT key FROM settings").fetchall()}
        assert "outer_ok" in keys

        # Case 2: Outer holds a read transaction (matching _check_feed_with_lease
        # calling _update_last_fetched), inner writes and commits on its overflow
        # connection, and outer subsequently writes and raises -> outer's write
        # rolls back while inner's committed row persists.
        with pytest.raises(RuntimeError, match="outer boom"):
            with database.get_db() as outer:
                outer.execute("SELECT key FROM settings").fetchall()
                with database.get_db() as inner:
                    assert inner is not outer
                    inner.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        ("inner_ok", "1"),
                    )
                outer.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    ("outer_fail", "1"),
                )
                raise RuntimeError("outer boom")

        with database.get_db() as db:
            keys = {r["key"] for r in db.execute("SELECT key FROM settings").fetchall()}
        assert "inner_ok" in keys
        assert "outer_fail" not in keys

    def test_close_db_pool_closes_handles_across_threads(self, temp_db):
        import sqlite3
        import threading
        import database

        worker_conns = []
        released = threading.Event()
        done = threading.Event()

        def worker():
            with database.get_db() as db:
                worker_conns.append(db)
                db.execute("SELECT 1").fetchone()
            released.set()
            done.wait(timeout=5)

        t = threading.Thread(target=worker)
        t.start()
        try:
            with database.get_db() as main_conn:
                main_conn.execute("SELECT 1").fetchone()
            assert released.wait(timeout=5)
            database.close_db_pool()
            with pytest.raises(sqlite3.ProgrammingError):
                main_conn.execute("SELECT 1")
            with pytest.raises(sqlite3.ProgrammingError):
                worker_conns[0].execute("SELECT 1")
            # Subsequent get_db() lazily opens a fresh connection.
            with database.get_db() as reopened:
                assert reopened is not main_conn
                assert reopened.execute("SELECT 1").fetchone()[0] == 1
        finally:
            done.set()
            t.join(timeout=5)
            database.close_db_pool()


class TestPostgresPoolLifecycleMocked:
    def _make_fake_pool_module(self, created_pools):
        from contextlib import contextmanager
        import types

        class FakeOperationalError(Exception):
            pass

        class FakeConn:
            def __init__(self):
                self.commits = 0
                self.rollbacks = 0
                self.closed = False
                self.broken = False
                self.fail_ping = False
                self.queries = []
                self._autocommit = False
                self.autocommit_toggles = 0

            @property
            def autocommit(self):
                return self._autocommit

            @autocommit.setter
            def autocommit(self, value):
                if value != self._autocommit:
                    self._autocommit = value
                    self.autocommit_toggles += 1

            def execute(self, sql, params=()):
                self.queries.append((sql, params))
                if sql == "" and self.fail_ping:
                    self.broken = True
                    raise FakeOperationalError("stale connection")
                return self

            def fetchone(self):
                return {"ok": 1}

            def commit(self):
                self.commits += 1

            def rollback(self):
                self.rollbacks += 1

            def close(self):
                self.closed = True

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    self.commit()
                else:
                    self.rollback()
                return False

        ping_log = []

        class FakeConnectionPool:
            @staticmethod
            def check_connection(conn):
                ping_log.append(conn)
                if conn.autocommit:
                    conn.execute("")
                else:
                    conn.autocommit = True
                    try:
                        conn.execute("")
                    finally:
                        conn.autocommit = False

            def __init__(self, conninfo, **kwargs):
                self.conninfo = conninfo
                self.kwargs = kwargs
                self.closed = False
                self.borrow_count = 0
                self.replaced_count = 0
                self.ping_log = ping_log
                self.conn = self._new_conn()
                created_pools.append(self)

            def _new_conn(self):
                conn = FakeConn()
                configure = self.kwargs.get("configure")
                if configure is not None:
                    configure(conn)
                return conn

            @contextmanager
            def connection(self):
                assert not self.closed
                self.borrow_count += 1
                check = self.kwargs.get("check")
                if check is not None:
                    try:
                        check(self.conn)
                    except Exception:
                        self.conn.close()
                        self.conn = self._new_conn()
                        self.replaced_count += 1
                with self.conn:
                    yield self.conn

            def close(self):
                self.closed = True

        fake_psycopg = types.SimpleNamespace(
            rows=types.SimpleNamespace(dict_row=object()),
            OperationalError=FakeOperationalError,
        )
        fake_psycopg_pool = types.SimpleNamespace(ConnectionPool=FakeConnectionPool)
        return fake_psycopg, fake_psycopg_pool

    def test_pg_pool_reuse_commit_rollback_url_switch_and_close(self, monkeypatch):
        import sys
        import database
        import settings

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db1")
        monkeypatch.setattr(settings, "DB_POOL_MIN", 3)
        monkeypatch.setattr(settings, "DB_POOL_MAX", 12)
        monkeypatch.setattr(settings, "DB_POOL_TIMEOUT", 25)
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            with database.get_db() as db:
                db.execute("SELECT 1 WHERE id = ?", (1,))
            with database.get_db() as db:
                db.execute("SELECT 2")

            assert len(created_pools) == 1
            pool1 = created_pools[0]
            assert pool1.conninfo == "postgresql://u:p@host/db1"
            assert pool1.kwargs["min_size"] == 3
            assert pool1.kwargs["max_size"] == 12
            assert pool1.kwargs["timeout"] == 25
            assert pool1.kwargs["max_idle"] == 300
            assert pool1.kwargs["max_lifetime"] == 3600
            assert pool1.kwargs["open"] is True
            assert "reset" not in pool1.kwargs
            assert pool1.kwargs["configure"] is database._mark_pg_conn_used
            assert callable(pool1.kwargs["check"])
            assert pool1.kwargs["check"] is not fake_psycopg_pool.ConnectionPool.check_connection
            assert pool1.kwargs["kwargs"] == {
                "row_factory": fake_psycopg.rows.dict_row,
                "options": "-c timezone=UTC",
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
            }
            assert pool1.borrow_count == 2
            assert pool1.ping_log == []
            assert pool1.conn.autocommit_toggles == 0
            assert pool1.conn.commits == 2
            assert pool1.conn.rollbacks == 0
            assert pool1.conn.closed is False

            with pytest.raises(RuntimeError, match="boom"):
                with database.get_db() as db:
                    db.execute("SELECT 3")
                    raise RuntimeError("boom")
            assert pool1.conn.rollbacks == 1
            assert pool1.conn.closed is False

            # Changing DATABASE_URL replaces and closes the previous pool.
            monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db2")
            with database.get_db() as db:
                db.execute("SELECT 4")
            assert len(created_pools) == 2
            assert pool1.closed is True
            pool2 = created_pools[1]
            assert pool2.conninfo == "postgresql://u:p@host/db2"
            assert pool2.closed is False

            # close_db_pool() closes the active pool cleanly.
            database.close_db_pool()
            assert pool2.closed is True
        finally:
            database.close_db_pool()

    def test_pg_pool_skips_pings_on_warm_checkouts(self, monkeypatch):
        import sys
        import database
        import settings

        now = [1000.0]
        monkeypatch.setattr(database.time, "monotonic", lambda: now[0])

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db")
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            for i in range(4):
                now[0] += 0.05
                with database.get_db() as db:
                    db.execute("SELECT ?", (i,))

            pool = created_pools[0]
            assert pool.borrow_count == 4
            assert pool.ping_log == []
            assert pool.conn.autocommit_toggles == 0
            assert [sql for sql, _ in pool.conn.queries] == [
                "SELECT %s",
                "SELECT %s",
                "SELECT %s",
                "SELECT %s",
            ]
        finally:
            database.close_db_pool()

    def test_pg_pool_pings_after_idle_threshold_and_replaces_stale_conn(self, monkeypatch):
        import sys
        import database
        import settings

        now = [2000.0]
        monkeypatch.setattr(database.time, "monotonic", lambda: now[0])

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db")
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            with database.get_db() as db:
                db.execute("SELECT 1")
            pool = created_pools[0]
            orig_conn = pool.conn
            assert len(pool.ping_log) == 0

            # Advance clock past idle threshold: healthy connection is pinged once.
            now[0] += 31.0
            with database.get_db() as db:
                db.execute("SELECT 2")
            assert len(pool.ping_log) == 1
            assert pool.conn is orig_conn
            assert orig_conn.autocommit_toggles == 2

            # Subsequent warm checkout skips the ping.
            now[0] += 1.0
            with database.get_db() as db:
                db.execute("SELECT 3")
            assert len(pool.ping_log) == 1

            # Advance past idle threshold with a dead connection: ping fails and
            # pool replaces the connection before application SQL runs.
            now[0] += 35.0
            orig_conn.fail_ping = True
            with database.get_db() as db:
                db.execute("SELECT 4")
            assert len(pool.ping_log) == 2
            assert pool.replaced_count == 1
            assert orig_conn.closed is True
            assert pool.conn is not orig_conn
            assert pool.conn.queries == [("SELECT 4", ())]
        finally:
            database.close_db_pool()

    def test_pg_pool_rejects_closed_or_broken_conn_within_idle_window(self, monkeypatch):
        import sys
        import database
        import settings

        now = [3000.0]
        monkeypatch.setattr(database.time, "monotonic", lambda: now[0])

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db")
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            with database.get_db() as db:
                db.execute("SELECT 1")
            pool = created_pools[0]
            first_conn = pool.conn

            # Broken socket detected within idle window -> replaced without ping.
            first_conn.broken = True
            with database.get_db() as db:
                db.execute("SELECT 2")
            assert pool.replaced_count == 1
            assert pool.conn is not first_conn
            assert pool.ping_log == []

            # Closed socket detected within idle window -> replaced without ping.
            second_conn = pool.conn
            second_conn.closed = True
            with database.get_db() as db:
                db.execute("SELECT 3")
            assert pool.replaced_count == 2
            assert pool.conn is not second_conn
            assert pool.ping_log == []
        finally:
            database.close_db_pool()

    def test_pg_pool_check_idle_seconds_zero_pings_every_checkout(self, monkeypatch):
        import sys
        import database
        import settings

        now = [4000.0]
        monkeypatch.setattr(database.time, "monotonic", lambda: now[0])

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db")
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 0)
        database.close_db_pool()

        try:
            for _ in range(4):
                with database.get_db() as db:
                    db.execute("SELECT 1")

            pool = created_pools[0]
            assert len(pool.ping_log) == 4
            assert pool.conn.autocommit_toggles == 8
        finally:
            database.close_db_pool()

    def test_pg_pool_preserves_explicit_keepalives_in_database_url(self, monkeypatch):
        import sys
        import database
        import settings

        created_pools = []
        fake_psycopg, fake_psycopg_pool = self._make_fake_pool_module(created_pools)
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg_pool", fake_psycopg_pool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            monkeypatch.setattr(
                settings,
                "DATABASE_URL",
                "postgresql://u:p@host/db?keepalives=0&keepalives_idle=60",
            )
            with database.get_db():
                pass
            pool_uri = created_pools[0]
            assert "keepalives" not in pool_uri.kwargs["kwargs"]
            assert "keepalives_idle" not in pool_uri.kwargs["kwargs"]
            assert pool_uri.kwargs["kwargs"]["keepalives_interval"] == 10
            assert pool_uri.kwargs["kwargs"]["keepalives_count"] == 3

            monkeypatch.setattr(
                settings,
                "DATABASE_URL",
                "host=localhost dbname=feedecho keepalives_interval=15 keepalives_count=5",
            )
            with database.get_db():
                pass
            pool_kv = created_pools[1]
            assert pool_kv.kwargs["kwargs"]["keepalives"] == 1
            assert pool_kv.kwargs["kwargs"]["keepalives_idle"] == 30
            assert "keepalives_interval" not in pool_kv.kwargs["kwargs"]
            assert "keepalives_count" not in pool_kv.kwargs["kwargs"]
        finally:
            database.close_db_pool()

    def test_pg_pool_real_psycopg_pool_idle_gating_and_no_reset(self, monkeypatch):
        psycopg = pytest.importorskip("psycopg")
        psycopg_pool = pytest.importorskip("psycopg_pool")
        import database
        import settings

        now = [5000.0]
        monkeypatch.setattr(database.time, "monotonic", lambda: now[0])

        created_conns = []

        class StubPgConn:
            def __init__(self):
                self.transaction_status = psycopg.pq.TransactionStatus.IDLE

        class StubConnection:
            def __init__(self):
                self.closed = False
                self.broken = False
                self.fail_ping = False
                self._autocommit = False
                self.autocommit_toggles = 0
                self.ping_count = 0
                self.queries = []
                self.pgconn = StubPgConn()
                self._pool = None
                self._expire_at = 0.0
                created_conns.append(self)

            @classmethod
            def connect(cls, conninfo="", **kwargs):
                return cls()

            @property
            def autocommit(self):
                return self._autocommit

            @autocommit.setter
            def autocommit(self, value):
                if value != self._autocommit:
                    self._autocommit = value
                    self.autocommit_toggles += 1

            def execute(self, sql, params=()):
                self.queries.append((sql, params))
                if sql == "":
                    self.ping_count += 1
                    if self.fail_ping:
                        self.broken = True
                        self.close()
                        raise psycopg.OperationalError("simulated dead socket")
                return self

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                self.closed = True
                self.pgconn.transaction_status = psycopg.pq.TransactionStatus.UNKNOWN

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    self.commit()
                else:
                    self.rollback()
                return False

        orig_pool_cls = psycopg_pool.ConnectionPool

        class StubConnectionPool(orig_pool_cls):
            def __init__(self, *args, **kwargs):
                kwargs["connection_class"] = StubConnection
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(psycopg_pool, "ConnectionPool", StubConnectionPool)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db")
        monkeypatch.setattr(settings, "DB_POOL_MIN", 1)
        monkeypatch.setattr(settings, "DB_POOL_MAX", 1)
        monkeypatch.setattr(settings, "DB_POOL_TIMEOUT", 5)
        monkeypatch.setattr(settings, "DB_POOL_CHECK_IDLE_SECONDS", 30)
        database.close_db_pool()

        try:
            pool = database._get_pg_pool()
            assert pool._reset is None
            assert pool.max_idle == 300
            assert pool.max_lifetime == 3600

            for i in range(4):
                now[0] += 0.01
                with database.get_db() as db:
                    db.execute("SELECT ?", (i,))

            assert len(created_conns) == 1
            conn1 = created_conns[0]
            assert conn1.ping_count == 0
            assert conn1.autocommit_toggles == 0

            # Advance past idle threshold -> triggers check_connection ping.
            now[0] += 35.0
            with database.get_db() as db:
                db.execute("SELECT 99")
            assert conn1.ping_count == 1
            assert conn1.autocommit_toggles == 2

            # Advance past idle threshold with broken ping -> pool replaces connection.
            now[0] += 35.0
            conn1.fail_ping = True
            with database.get_db() as db:
                db.execute("SELECT 100")
            assert conn1.closed is True
            assert len(created_conns) == 2
            conn2 = created_conns[1]
            assert conn2.ping_count == 0
            assert conn2.queries == [("SELECT 100", ())]
        finally:
            database.close_db_pool()

    def test_clear_error_when_psycopg_pool_missing(self, monkeypatch):
        import sys
        import database
        import settings

        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://localhost/feedecho")
        monkeypatch.setitem(sys.modules, "psycopg_pool", None)
        database.close_db_pool()
        with pytest.raises(RuntimeError, match="feedecho\\[postgres\\]"):
            with database.get_db():
                pass

    def test_lifespan_initializes_and_closes_pool_after_stop_scheduler(
        self, monkeypatch, db_tmp
    ):
        from fastapi.testclient import TestClient
        import app as app_module

        events = []
        orig_init_pool = app_module.init_db_pool
        orig_init_db = app_module.init_db
        orig_stop_sched = app_module.stop_scheduler
        orig_close_pool = app_module.close_db_pool

        monkeypatch.setattr(
            app_module,
            "init_db_pool",
            lambda: (events.append("init_db_pool"), orig_init_pool()),
        )
        monkeypatch.setattr(
            app_module,
            "init_db",
            lambda: (events.append("init_db"), orig_init_db()),
        )
        monkeypatch.setattr(
            app_module,
            "stop_scheduler",
            lambda: (events.append("stop_scheduler"), orig_stop_sched()),
        )
        monkeypatch.setattr(
            app_module,
            "close_db_pool",
            lambda: (events.append("close_db_pool"), orig_close_pool()),
        )

        with TestClient(app_module.app):
            assert events[:2] == ["init_db_pool", "init_db"]

        assert events == ["init_db_pool", "init_db", "stop_scheduler", "close_db_pool"]
