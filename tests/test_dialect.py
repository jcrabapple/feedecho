"""Tests for the SQL dialect layer (sqlite3 / psycopg3)."""

import re
import sys

import pytest

import database
import settings


class TestDialect:
    def test_default_is_sqlite(self):
        assert database.dialect() == "sqlite"

    def test_postgres_when_multi_and_url_set(self, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(
            settings, "DATABASE_URL", "postgresql://localhost/feedecho"
        )
        assert database.dialect() == "postgres"

    def test_multi_without_url_stays_sqlite(self, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        assert database.dialect() == "sqlite"


class TestQmarkTranslation:
    def _force_postgres(self, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://x/x")

    def test_noop_on_sqlite(self, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", False)
        assert database.qmark("SELECT * FROM feeds WHERE id = ?") == (
            "SELECT * FROM feeds WHERE id = ?"
        )

    def test_translates_placeholders(self, monkeypatch):
        self._force_postgres(monkeypatch)
        assert database.qmark("WHERE id = ? AND deleted_at IS NULL") == (
            "WHERE id = %s AND deleted_at IS NULL"
        )

    def test_leaves_question_mark_inside_literals(self, monkeypatch):
        self._force_postgres(monkeypatch)
        sql = "SELECT * FROM t WHERE a = 'what?' AND b = ?"
        assert database.qmark(sql) == "SELECT * FROM t WHERE a = 'what?' AND b = %s"

    def test_escapes_percent_inside_literals(self, monkeypatch):
        self._force_postgres(monkeypatch)
        sql = "SELECT key, value FROM settings WHERE key LIKE 'smtp_%'"
        assert database.qmark(sql) == (
            "SELECT key, value FROM settings WHERE key LIKE 'smtp_%%'"
        )

    def test_multiple_literals_and_placeholders(self, monkeypatch):
        self._force_postgres(monkeypatch)
        sql = (
            "SELECT * FROM feeds WHERE url LIKE '%feed%' "
            "AND id = ? AND name = ?"
        )
        assert database.qmark(sql) == (
            "SELECT * FROM feeds WHERE url LIKE '%%feed%%' "
            "AND id = %s AND name = %s"
        )

    def test_doubled_quote_inside_literal_stays_in_literal(self, monkeypatch):
        self._force_postgres(monkeypatch)
        sql = "SELECT * FROM t WHERE name = 'don''t ?' AND id = ?"
        assert database.qmark(sql) == (
            "SELECT * FROM t WHERE name = 'don''t ?' AND id = %s"
        )

    def test_doubled_quote_and_percent_escaping(self, monkeypatch):
        self._force_postgres(monkeypatch)
        sql = "WHERE a = 'it''s 100%' AND b = ?"
        assert database.qmark(sql) == "WHERE a = 'it''s 100%%' AND b = %s"

    def test_question_marks_only_inside_literals(self, monkeypatch):
        self._force_postgres(monkeypatch)
        assert database.qmark("WHERE x = '??' AND y = '?'") == (
            "WHERE x = '??' AND y = '?'"
        )


class TestPgConnectionMissingDriver:
    def test_clear_error_when_psycopg_missing(self, monkeypatch):
        """A missing psycopg must produce a helpful RuntimeError with the
        install hint, not a bare ImportError."""
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(
            settings, "DATABASE_URL", "postgresql://localhost/feedecho"
        )
        monkeypatch.setitem(sys.modules, "psycopg", None)
        with pytest.raises(RuntimeError, match="feedecho\\[postgres\\]"):
            with database.get_db():
                pass


class TestMultiModeStartup:
    def test_multi_mode_without_url_runs_on_sqlite(self, monkeypatch, tmp_path):
        """Multi mode without a DATABASE_URL falls back to SQLite ONLY when
        FEEDECHO_ALLOW_SQLITE_FALLBACK=1 (local dev/test posture); the
        startup gate in settings.validate_config enforces this."""
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "multi.db")
        database.init_db()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("F", "https://example.com/feed", 7),
            )
            row = db.execute("SELECT user_id FROM feeds").fetchone()
        assert row["user_id"] == 7

    def test_multi_mode_with_url_raises_without_psycopg(self, monkeypatch):
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(
            settings, "DATABASE_URL", "postgresql://localhost/feedecho"
        )
        monkeypatch.setitem(sys.modules, "psycopg", None)
        with pytest.raises(RuntimeError, match="feedecho\\[postgres\\]"):
            database.init_db()


class TestSchemaParity:
    def _tables_and_columns(self, ddl_statements):
        tables = {}
        for stmt in ddl_statements:
            m = re.search(
                r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*)\)", stmt, re.S
            )
            assert m, f"Unparseable table DDL: {stmt}"
            name, body = m.group(1), m.group(2)
            cols = set()
            for line in body.splitlines():
                line = line.strip().rstrip(",")
                if not line or line.startswith("--"):
                    continue
                if line.startswith(("UNIQUE(", "PRIMARY KEY", "FOREIGN KEY")):
                    continue
                cols.add(line.split()[0])
            tables[name] = cols
        return tables

    def _index_names(self, ddl_statements):
        names = set()
        for stmt in ddl_statements:
            m = re.search(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", stmt)
            assert m, f"Unparseable index DDL: {stmt}"
            names.add(m.group(1))
        return names

    def _all_rendered_tables(self, dialect_name):
        return (
            database._render_application_table_ddl(dialect_name)
            + database._render_shared_table_ddl(dialect_name)
        )

    def test_pg_schema_covers_same_tables_as_sqlite(self):
        sqlite_tables = self._tables_and_columns(
            self._all_rendered_tables("sqlite")
        )
        pg_tables = self._tables_and_columns(
            self._all_rendered_tables("postgres")
        )
        assert len(sqlite_tables) == 28
        assert set(pg_tables) == set(sqlite_tables)

    def test_pg_schema_columns_match_sqlite_per_table(self):
        sqlite_tables = self._tables_and_columns(
            self._all_rendered_tables("sqlite")
        )
        pg_tables = self._tables_and_columns(
            self._all_rendered_tables("postgres")
        )
        for table in sqlite_tables:
            assert pg_tables[table] == sqlite_tables[table], table

    def test_rendered_indexes_match_across_dialects(self):
        all_indexes = database._APPLICATION_INDEX_DDL + database._SHARED_INDEX_DDL
        sqlite_indexes = self._index_names(
            [database._render_sql(stmt, "sqlite") for stmt in all_indexes]
        )
        pg_indexes = self._index_names(
            [database._render_sql(stmt, "postgres") for stmt in all_indexes]
        )
        assert len(sqlite_indexes) == 25
        assert pg_indexes == sqlite_indexes

    def test_dialect_tokens_rendered_and_literals_preserved(self):
        sqlite_ddl = "\n".join(self._all_rendered_tables("sqlite"))
        pg_ddl = "\n".join(self._all_rendered_tables("postgres"))

        for token in ("{pk}", "{fk_int}", "{one_day_ago}"):
            assert token not in sqlite_ddl
            assert token not in pg_ddl

        assert "INTEGER PRIMARY KEY AUTOINCREMENT" in sqlite_ddl
        assert "BIGSERIAL PRIMARY KEY" not in sqlite_ddl
        assert "BIGSERIAL PRIMARY KEY" in pg_ddl
        assert "INTEGER PRIMARY KEY AUTOINCREMENT" not in pg_ddl

        # Literal braces in SQL defaults must not be mangled by token substitution.
        assert "DEFAULT '{{ title }} {{ link }}'" in sqlite_ddl
        assert "DEFAULT '{{ title }} {{ link }}'" in pg_ddl
        assert "DEFAULT '{}'" in sqlite_ddl
        assert "DEFAULT '{}'" in pg_ddl

        # Column migrations remain dialect-aware (e.g. feeds.folder_id).
        sqlite_cols = dict(
            ((t, c), d)
            for t, c, d in database._render_application_column_migrations("sqlite")
        )
        pg_cols = dict(
            ((t, c), d)
            for t, c, d in database._render_application_column_migrations("postgres")
        )
        assert sqlite_cols[("feeds", "folder_id")] == "INTEGER"
        assert pg_cols[("feeds", "folder_id")] == "BIGINT"

        # OAuth state cleanup uses dialect-specific interval syntax.
        assert "datetime('now', '-1 day')" in database._render_oauth_states_cleanup_sql("sqlite")
        assert "NOW() - INTERVAL '1 day'" in database._render_oauth_states_cleanup_sql("postgres")

    def test_sqlite_init_and_legacy_migrations_are_idempotent(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(settings, "MULTI", False)
        db_path = tmp_path / "legacy.db"
        monkeypatch.setattr(database, "DB_PATH", db_path)

        # Seed a legacy SQLite database missing accounts.username, using the old
        # echoes(account_id) schema, single-column UNIQUE email_accounts/bluesky_accounts,
        # and single-key settings.
        with database.get_db() as db:
            db.execute("""
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    instance TEXT NOT NULL,
                    access_token TEXT NOT NULL
                )
            """)
            db.execute(
                "INSERT INTO accounts (name, instance, access_token)"
                " VALUES ('Alice (@alice)', 'https://mastodon.social', 'tok')"
            )
            db.execute("""
                CREATE TABLE echoes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    feed_id INTEGER NOT NULL,
                    account_id INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE email_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute(
                "INSERT INTO email_accounts (name, email) VALUES ('Me', 'me@example.com')"
            )
            db.execute("""
                CREATE TABLE bluesky_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    handle TEXT NOT NULL UNIQUE,
                    app_password TEXT NOT NULL,
                    did TEXT DEFAULT '',
                    pds TEXT DEFAULT '',
                    access_jwt TEXT DEFAULT '',
                    refresh_jwt TEXT DEFAULT '',
                    session_expires_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute(
                "INSERT INTO bluesky_accounts (name, handle, app_password)"
                " VALUES ('Bsky', 'me.bsky.social', 'pw')"
            )
            db.execute("""
                CREATE TABLE settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            db.execute("INSERT INTO settings (key, value) VALUES ('k', 'v')")

        database.init_db_sqlite()
        database.init_db_sqlite()  # idempotent second run

        with database.get_db() as db:
            assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert db.execute("SELECT email FROM users WHERE id = 1").fetchone()["email"] == "local"
            assert db.execute("SELECT username FROM accounts").fetchone()["username"] == "@alice"
            assert "destination_type" in database._column_names(db, "echoes")
            assert database._has_unique_on(db, "email_accounts", {"user_id", "email"})
            assert database._has_unique_on(db, "bluesky_accounts", {"user_id", "handle"})
            assert db.execute(
                "SELECT value FROM settings WHERE user_id = 1 AND key = 'k'"
            ).fetchone()["value"] == "v"
