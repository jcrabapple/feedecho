"""Database layer — SQLite (single mode) or PostgreSQL (multi mode).

Every query in the codebase is written with ``?`` placeholders and runs
unchanged on both backends: :func:`qmark` translates ``?`` to ``%s`` when
the dialect is postgres, and ``get_db`` yields a connection whose
``execute`` performs that translation. Rows support ``row["col"]`` on both
backends (sqlite3.Row / psycopg dict_row).
"""

import logging
import os
import re
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import settings
from settings import DB_PATH
from security import decrypt_secret, hash_secret

_logger = logging.getLogger("feedecho.database")


def dialect() -> str:
    """'postgres' when running multi-tenant against DATABASE_URL, else 'sqlite'."""
    return "postgres" if (settings.MULTI and settings.DATABASE_URL) else "sqlite"


def qmark(sql: str) -> str:
    """Translate ``?`` placeholders to ``%s`` for Postgres.

    Single-quoted string literals are skipped: ``?`` inside them is left
    alone, ``%`` is escaped to ``%%`` (psycopg3 treats bare ``%`` in
    literals as a placeholder), and SQL-standard doubled quotes
    (``'it''s'``) are handled so a ``?`` after an escaped quote stays
    inside the literal. No-op when the dialect is sqlite.

    Deliberately out of scope: ``E'...'`` backslash escapes and
    dollar-quoted strings — FeedEcho's SQL never uses them.
    """
    if dialect() != "postgres":
        return sql
    out = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch != "'":
            out.append("%s" if ch == "?" else ch)
            i += 1
            continue
        # Enter a string literal: copy verbatim until the closing quote.
        out.append(ch)
        i += 1
        while i < n:
            if sql[i] == "'":
                if i + 1 < n and sql[i + 1] == "'":  # doubled quote escape
                    out.append("''")
                    i += 2
                    continue
                out.append("'")
                i += 1
                break
            out.append("%%" if sql[i] == "%" else sql[i])
            i += 1
    return "".join(out)


def as_utc_naive(value) -> datetime | None:
    """Normalize a stored TIMESTAMP value to a naive UTC datetime.

    The read-side counterpart to :func:`qmark`. sqlite hands TIMESTAMP
    columns back as the TEXT that was written; psycopg hands them back as
    ``datetime`` objects. Anything that parses or compares a stored
    timestamp in Python must normalize first, or it works on sqlite and
    raises ``TypeError`` on Postgres only.

    Returns None when the value is empty or unparseable.

    Invariant: every writer stores UTC in these TIMESTAMP columns (app and
    scheduler code generate UTC strings via ``scheduler._now()``; sqlite
    ``CURRENT_TIMESTAMP`` is UTC). Naive values are therefore treated as
    UTC. Do not add writers that store local time, and prefer binding an
    explicit ``_now()`` over Postgres ``CURRENT_TIMESTAMP``, which resolves
    in the session time zone rather than UTC.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def timestamp_str(value) -> str:
    """Normalize a stored TIMESTAMP value to 'YYYY-MM-DD HH:MM:SS' (UTC).

    For code that compares a stored timestamp against the app's own UTC
    timestamp strings. Returns "" when the value is missing or
    unparseable, so callers can treat "no timestamp" as falsy.
    """
    dt = as_utc_naive(value)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


class _PgConnection:
    """Thin adapter over psycopg3 so callers keep writing db.execute(sql, ?)."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        return self._conn.execute(qmark(sql), params)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def _pg_connect():
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL mode requires the psycopg package: "
            "pip install 'feedecho[postgres]'"
        ) from exc
    conn = psycopg.connect(
        settings.DATABASE_URL,
        row_factory=psycopg.rows.dict_row,
        # Pin the session timezone to UTC at the handshake itself (not via a
        # post-connect SET, which runs inside psycopg3's implicit transaction
        # and reverts to the server default on any ROLLBACK, leaving later
        # statements on the same connection skewed).
        options="-c timezone=UTC",
    )
    # Postgres's CURRENT_TIMESTAMP/NOW() resolve in the session/server
    # timezone before being cast into our naive TIMESTAMP columns (unlike
    # sqlite's CURRENT_TIMESTAMP, which is always UTC) — without this, a
    # non-UTC server timezone silently skews every stored timestamp
    # relative to as_utc_naive()/timestamp_str()'s UTC assumption.
    return conn


_PG_KEEPALIVE_DEFAULTS = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}
_PG_POOL_MAX_IDLE_SECONDS = 300
_PG_POOL_MAX_LIFETIME_SECONDS = 3600

_pg_conn_last_used_lock = threading.Lock()
_pg_conn_last_used: weakref.WeakKeyDictionary[object, float] = weakref.WeakKeyDictionary()

_pg_pool_entry: tuple[tuple[str, int, int, int, int], object] | None = None
_pg_pool_lock = threading.Lock()


def _mark_pg_conn_used(conn) -> None:
    now = time.monotonic()
    with _pg_conn_last_used_lock:
        _pg_conn_last_used[conn] = now


def _get_pg_conn_last_used(conn) -> float | None:
    with _pg_conn_last_used_lock:
        return _pg_conn_last_used.get(conn)


def _clear_pg_conn_last_used(conn) -> None:
    with _pg_conn_last_used_lock:
        _pg_conn_last_used.pop(conn, None)


def _pg_conninfo_keys(url: str, psycopg_mod=None) -> set[str]:
    """Return libpq parameter names already present in a PostgreSQL conninfo/URL."""
    conninfo_mod = getattr(psycopg_mod, "conninfo", None)
    conninfo_to_dict = getattr(conninfo_mod, "conninfo_to_dict", None)
    if callable(conninfo_to_dict):
        try:
            return set(conninfo_to_dict(url).keys())
        except Exception as exc:
            _logger.debug("Falling back from conninfo_to_dict for PG URL: %s", exc)
    if "://" in url:
        return set(parse_qs(urlsplit(url).query, keep_blank_values=True).keys())
    return set(re.findall(r"(?:^|\s)([a-zA-Z_][a-zA-Z0-9_]*)=", url))


def _make_pg_check_callback(psycopg_mod, psycopg_pool_mod, idle_threshold: int):
    error_cls = getattr(psycopg_mod, "OperationalError", ConnectionError)

    def _check_pg_connection(conn) -> None:
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            _clear_pg_conn_last_used(conn)
            raise error_cls("PostgreSQL connection is closed or broken")
        if idle_threshold > 0:
            last_used = _get_pg_conn_last_used(conn)
            if last_used is not None and (time.monotonic() - last_used) < idle_threshold:
                return
        try:
            psycopg_pool_mod.ConnectionPool.check_connection(conn)
        except Exception:
            _clear_pg_conn_last_used(conn)
            raise
        _mark_pg_conn_used(conn)

    return _check_pg_connection


def _pg_pool_config() -> tuple[str, int, int, int, int]:
    min_size = max(1, int(settings.DB_POOL_MIN))
    max_size = max(min_size, int(settings.DB_POOL_MAX))
    timeout = max(1, int(settings.DB_POOL_TIMEOUT))
    check_idle_seconds = max(0, int(settings.DB_POOL_CHECK_IDLE_SECONDS))
    return (settings.DATABASE_URL, min_size, max_size, timeout, check_idle_seconds)


def _create_pg_pool(
    url: str,
    min_size: int,
    max_size: int,
    timeout: int,
    check_idle_seconds: int | None = None,
):
    try:
        import psycopg
        import psycopg_pool
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL mode requires the psycopg and psycopg_pool packages: "
            "pip install 'feedecho[postgres]'"
        ) from exc
    if check_idle_seconds is None:
        check_idle_seconds = max(0, int(settings.DB_POOL_CHECK_IDLE_SECONDS))
    else:
        check_idle_seconds = max(0, int(check_idle_seconds))

    existing_keys = _pg_conninfo_keys(url, psycopg)
    conn_kwargs = {
        "row_factory": psycopg.rows.dict_row,
        # Pin the session timezone to UTC at the handshake itself (not via a
        # post-connect SET, which runs inside psycopg3's implicit transaction
        # and reverts to the server default on any ROLLBACK).
        "options": "-c timezone=UTC",
    }
    for key, default in _PG_KEEPALIVE_DEFAULTS.items():
        if key not in existing_keys:
            conn_kwargs[key] = default

    return psycopg_pool.ConnectionPool(
        conninfo=url,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_idle=_PG_POOL_MAX_IDLE_SECONDS,
        max_lifetime=_PG_POOL_MAX_LIFETIME_SECONDS,
        open=True,
        configure=_mark_pg_conn_used,
        check=_make_pg_check_callback(psycopg, psycopg_pool, check_idle_seconds),
        kwargs=conn_kwargs,
    )


def _get_pg_pool():
    global _pg_pool_entry
    desired = _pg_pool_config()
    entry = _pg_pool_entry
    if entry is not None and entry[0] == desired and not entry[1].closed:
        return entry[1]

    old_pool = None
    try:
        with _pg_pool_lock:
            entry = _pg_pool_entry
            if entry is not None and entry[0] == desired and not entry[1].closed:
                return entry[1]
            old_pool = entry[1] if entry is not None else None
            _pg_pool_entry = None
            new_pool = _create_pg_pool(*desired)
            _pg_pool_entry = (desired, new_pool)
            return new_pool
    finally:
        if old_pool is not None:
            try:
                old_pool.close()
            except Exception as exc:
                _logger.debug("Ignoring error closing replaced PG pool: %s", exc)


def _resolve_sqlite_path(raw_path) -> str:
    path_str = os.fspath(raw_path)
    if path_str == ":memory:" or path_str.startswith("file:"):
        return path_str
    return os.path.abspath(path_str)


def _open_sqlite_connection(path_str: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path_str, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


class _SqliteThreadState:
    __slots__ = (
        "lock",
        "conn",
        "raw_path",
        "resolved_path",
        "depth",
        "close_on_release",
        "__weakref__",
    )

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.conn: sqlite3.Connection | None = None
        self.raw_path: object = None
        self.resolved_path: str | None = None
        self.depth: int = 0
        self.close_on_release: bool = False

    def close_cached_locked(self) -> None:
        conn = self.conn
        self.conn = None
        self.raw_path = None
        self.resolved_path = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                _logger.debug("Ignoring error closing SQLite connection: %s", exc)

    def request_close(self) -> None:
        with self.lock:
            if self.depth == 0:
                self.close_on_release = False
                self.close_cached_locked()
            else:
                self.close_on_release = True

    def __del__(self) -> None:
        self.close_cached_locked()


_sqlite_local = threading.local()
_sqlite_states_lock = threading.Lock()
_sqlite_states: weakref.WeakSet[_SqliteThreadState] = weakref.WeakSet()


def _get_sqlite_state() -> _SqliteThreadState:
    state = getattr(_sqlite_local, "state", None)
    if state is None:
        state = _SqliteThreadState()
        _sqlite_local.state = state
        with _sqlite_states_lock:
            _sqlite_states.add(state)
    return state


def init_db_pool() -> None:
    """Eagerly initialize the PostgreSQL connection pool when in postgres mode.

    In SQLite mode, thread-local connections are opened lazily on first use.
    """
    if dialect() == "postgres":
        _get_pg_pool()


def close_db_pool() -> None:
    """Close the PostgreSQL pool (if open) and all cached SQLite connections."""
    global _pg_pool_entry
    pool = None
    with _pg_pool_lock:
        entry = _pg_pool_entry
        _pg_pool_entry = None
        if entry is not None:
            pool = entry[1]
    if pool is not None:
        try:
            pool.close()
        except Exception as exc:
            _logger.debug("Ignoring error closing PG pool: %s", exc)

    with _sqlite_states_lock:
        states = list(_sqlite_states)
    for state in states:
        state.request_close()


@contextmanager
def get_db():
    """Yield a connection, committing on clean exit, rolling back on error.

    Postgres connections are borrowed from a thread-safe ConnectionPool and
    returned on exit without closing the socket. SQLite connections are
    reused per thread (keyed by resolved DB_PATH) with WAL mode (set once
    during init_db) and busy_timeout=30s; nested get_db() calls on the same
    thread use a short-lived overflow connection to isolate transactions.
    """
    if dialect() == "postgres":
        pool = _get_pg_pool()
        with pool.connection() as conn:
            yield _PgConnection(conn)
            if not getattr(conn, "closed", False) and not getattr(conn, "broken", False):
                _mark_pg_conn_used(conn)
        return

    state = _get_sqlite_state()
    raw_path = DB_PATH

    with state.lock:
        if state.conn is not None and state.raw_path == raw_path:
            resolved_path = state.resolved_path
        else:
            resolved_path = _resolve_sqlite_path(raw_path)

        # Nested get_db() on the same thread: open a short-lived overflow
        # connection so inner commits/rollbacks never affect the outer work.
        nested = state.depth > 0
        if not nested:
            if state.conn is not None and state.resolved_path != resolved_path:
                state.close_cached_locked()

            if state.conn is None:
                state.conn = _open_sqlite_connection(resolved_path)
                state.raw_path = raw_path
                state.resolved_path = resolved_path
            else:
                state.raw_path = raw_path

            conn = state.conn
            state.depth = 1
            state.close_on_release = False

    if nested:
        overflow = _open_sqlite_connection(resolved_path)
        try:
            yield overflow
            overflow.commit()
        except BaseException:
            overflow.rollback()
            raise
        finally:
            overflow.close()
        return

    drop_conn = False
    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error:
            drop_conn = True
        raise
    finally:
        with state.lock:
            state.depth = 0
            if drop_conn or state.close_on_release:
                state.close_on_release = False
                state.close_cached_locked()


def _column_names(db, table_name: str) -> set[str]:
    if dialect() == "postgres":
        rows = db.execute(
            "SELECT column_name AS name FROM information_schema.columns"
            " WHERE table_name = ?",
            (table_name,),
        ).fetchall()
        return {row["name"] for row in rows}
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table_name})")}


def _has_unique_on(db, table_name: str, columns: set[str]) -> bool:
    """True if the table has a UNIQUE index covering exactly `columns`.

    SQLite-only helper: detects inline UNIQUE constraints (autoindexes)
    so migrations can be idempotent across restarts.
    """
    for idx in db.execute(f"PRAGMA index_list({table_name})"):
        if not idx["unique"]:
            continue
        cols = {r["name"] for r in db.execute(f"PRAGMA index_info({idx['name']})")}
        if cols == columns:
            return True
    return False


def _add_column_if_missing(
    db,
    table_name: str,
    column_name: str,
    column_definition: str,
) -> None:
    if dialect() == "postgres":
        db.execute(
            f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS "
            f"{column_name} {column_definition}"
        )
        return
    if column_name not in _column_names(db, table_name):
        db.execute(
            f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"
        )


def _dedupe_discord_webhook_hashes(db) -> None:
    """Collapse duplicate (user_id, webhook_url_hash) rows before the unique
    index is built.

    The old UNIQUE(user_id, webhook_url) was on the ciphertext, so a prior
    racy dedup could theoretically have stored the same plaintext webhook
    twice under two ciphertexts — the backfill would then give them the same
    hash and CREATE UNIQUE INDEX would fail. Keep the lowest id per group.
    """
    dupes = db.execute(
        "SELECT user_id, webhook_url_hash, MIN(id) AS keep_id"
        " FROM discord_accounts WHERE webhook_url_hash != ''"
        " GROUP BY user_id, webhook_url_hash HAVING COUNT(*) > 1"
    ).fetchall()
    for d in dupes:
        db.execute(
            "DELETE FROM discord_accounts"
            " WHERE user_id = ? AND webhook_url_hash = ? AND id != ?",
            (d["user_id"], d["webhook_url_hash"], d["keep_id"]),
        )


def _dedupe_accounts_for_unique_index(db) -> None:
    """Collapse duplicate (user_id, instance, username) account rows before
    the unique index is built.

    Pre-upgrade ``oauth_callback`` and ``add_account`` were plain INSERTs on
    every reconnect, so long-lived installs can already hold multiple rows
    for the same logical account; CREATE UNIQUE INDEX over them would crash
    init_db at boot (the v1.39.0 Discord-hash failure class). Keep the
    highest id per group — the most recent reconnect carries the freshest
    token and display name — repoint the references that make rows distinct
    accounts (echoes + queued_posts by destination), then delete the older
    rows. Runs best-effort: the index creation below is the hard gate.
    """
    dupes = db.execute(
        "SELECT user_id, instance, username, MAX(id) AS keep_id"
        " FROM accounts"
        " GROUP BY user_id, instance, username HAVING COUNT(*) > 1"
    ).fetchall()
    for d in dupes:
        keep_id = d["keep_id"]
        stale = db.execute(
            "SELECT id FROM accounts"
            " WHERE user_id = ? AND instance = ? AND username = ? AND id != ?",
            (d["user_id"], d["instance"], d["username"], keep_id),
        ).fetchall()
        for s in stale:
            old_id = s["id"]
            # Echoes that would collide after the repoint (an echo already
            # points at the surviving account from the same feed): merge post
            # history into the surviving echo, then drop the duplicate — a
            # blind repoint would double-post every item to the destination.
            collisions = db.execute(
                "SELECT o.id AS old_echo_id, k.id AS keep_echo_id"
                " FROM echoes o JOIN echoes k"
                " ON k.user_id = o.user_id AND k.feed_id = o.feed_id"
                " AND k.destination_type = o.destination_type"
                " AND k.destination_id = ?"
                " AND k.deleted_at IS NULL"
                " WHERE o.destination_type = 'mastodon' AND o.destination_id = ?"
                " AND o.deleted_at IS NULL",
                (keep_id, old_id),
            ).fetchall()
            for c in collisions:
                db.execute(
                    "UPDATE posted_items SET echo_id = ? WHERE echo_id = ?",
                    (c["keep_echo_id"], c["old_echo_id"]),
                )
                db.execute("DELETE FROM echoes WHERE id = ?", (c["old_echo_id"],))
            # Duplicate queued jobs for the same item, pointing at the old
            # account while a queued job for the survivor already exists.
            db.execute(
                "DELETE FROM queued_posts"
                " WHERE destination_type = 'mastodon' AND destination_id = ?"
                " AND status = 'queued'"
                " AND EXISTS (SELECT 1 FROM queued_posts q2 WHERE q2.feed_id = queued_posts.feed_id"
                " AND q2.item_id = queued_posts.item_id"
                " AND q2.destination_type = 'mastodon'"
                " AND q2.destination_id = ? AND q2.status = 'queued')",
                (old_id, keep_id),
            )
            db.execute(
                "UPDATE echoes SET destination_id = ?"
                " WHERE destination_type = 'mastodon' AND destination_id = ?",
                (keep_id, old_id),
            )
            db.execute(
                "UPDATE queued_posts SET destination_id = ?"
                " WHERE destination_type = 'mastodon' AND destination_id = ?",
                (keep_id, old_id),
            )
            db.execute("DELETE FROM accounts WHERE id = ?", (old_id,))


def _dedupe_feeds_for_unique_index(db) -> None:
    """Collapse duplicate active (user_id, url) feed rows before the unique
    index is built.

    Same pre-upgrade plain-INSERT exposure as accounts. Keep the lowest id
    per group — the original feed, with its poll state and item history —
    repoint echoes/queued_posts, merge feed_items (delete items that would
    collide on the destination feed's (feed_id, item_id) unique index, then
    repoint the rest), and soft-delete the duplicate rows so the partial
    index accepts them while posted_items history stays intact.
    """
    dupes = db.execute(
        "SELECT user_id, url, MIN(id) AS keep_id"
        " FROM feeds WHERE deleted_at IS NULL"
        " GROUP BY user_id, url HAVING COUNT(*) > 1"
    ).fetchall()
    for d in dupes:
        keep_id = d["keep_id"]
        stale = db.execute(
            "SELECT id FROM feeds"
            " WHERE user_id = ? AND url = ? AND deleted_at IS NULL AND id != ?",
            (d["user_id"], d["url"], keep_id),
        ).fetchall()
        for s in stale:
            old_id = s["id"]
            # Echoes that would collide after the repoint (the surviving feed
            # already has an echo to the same destination): preserve their
            # post history by moving posted_items to the surviving echo, then
            # drop the duplicate echo. A blind repoint here would leave two
            # identical echoes on one feed and every item would post twice.
            collisions = db.execute(
                "SELECT o.id AS old_echo_id, k.id AS keep_echo_id"
                " FROM echoes o JOIN echoes k"
                " ON k.user_id = o.user_id AND k.feed_id = ?"
                " AND k.destination_type = o.destination_type"
                " AND k.destination_id = o.destination_id"
                " AND k.deleted_at IS NULL"
                " WHERE o.feed_id = ? AND o.deleted_at IS NULL",
                (keep_id, old_id),
            ).fetchall()
            for c in collisions:
                db.execute(
                    "UPDATE posted_items SET echo_id = ? WHERE echo_id = ?",
                    (c["keep_echo_id"], c["old_echo_id"]),
                )
                db.execute("DELETE FROM echoes WHERE id = ?", (c["old_echo_id"],))
            # Duplicate queued jobs for the same item+destination (both feeds
            # queued the item before the dedupe): keep the survivor's row.
            db.execute(
                "DELETE FROM queued_posts WHERE feed_id = ? AND status = 'queued'"
                " AND EXISTS (SELECT 1 FROM queued_posts q2 WHERE q2.feed_id = ?"
                " AND q2.item_id = queued_posts.item_id"
                " AND q2.destination_type = queued_posts.destination_type"
                " AND q2.destination_id = queued_posts.destination_id"
                " AND q2.status = 'queued')",
                (old_id, keep_id),
            )
            db.execute(
                "UPDATE echoes SET feed_id = ? WHERE feed_id = ?",
                (keep_id, old_id),
            )
            db.execute(
                "UPDATE queued_posts SET feed_id = ? WHERE feed_id = ?",
                (keep_id, old_id),
            )
            db.execute(
                "DELETE FROM feed_items"
                " WHERE feed_id = ? AND item_id IN"
                " (SELECT item_id FROM feed_items WHERE feed_id = ?)",
                (old_id, keep_id),
            )
            db.execute(
                "UPDATE feed_items SET feed_id = ? WHERE feed_id = ?",
                (keep_id, old_id),
            )
            db.execute(
                "UPDATE feeds SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
                (old_id,),
            )


def prune_feed_items(db, feed_id: int, limit: int | None = None) -> None:
    """Delete a feed's oldest items beyond ``limit``, newest kept.

    Starred rows are exempt from general retention: they are never deleted
    by the unstarred cap and do not count toward it. If
    ``settings.READER_MAX_STARRED_PER_FEED`` is non-zero, a separate cap trims
    oldest starred items beyond that safety threshold.

    Ordering is ``published_at IS NULL, published_at DESC, id DESC`` so NULL
    dates are pruned first on BOTH dialects: bare ``published_at DESC`` sorts
    NULLs last on sqlite but first on Postgres, which would keep the wrong
    rows. ``published_at IS NULL`` (0 before 1) normalizes that.
    """
    cap = limit if limit is not None else settings.READER_MAX_ITEMS_PER_FEED
    if cap > 0:
        db.execute(
            """
            DELETE FROM feed_items
             WHERE feed_id = ?
               AND starred = 0
               AND id NOT IN (
                   SELECT id FROM feed_items
                    WHERE feed_id = ? AND starred = 0
                    ORDER BY published_at IS NULL, published_at DESC, id DESC
                    LIMIT ?
               )
            """,
            (feed_id, feed_id, cap),
        )

    starred_cap = getattr(settings, "READER_MAX_STARRED_PER_FEED", 0)
    if starred_cap > 0:
        db.execute(
            """
            DELETE FROM feed_items
             WHERE feed_id = ?
               AND starred = 1
               AND id NOT IN (
                   SELECT id FROM feed_items
                    WHERE feed_id = ? AND starred = 1
                    ORDER BY published_at IS NULL, published_at DESC, id DESC
                    LIMIT ?
               )
            """,
            (feed_id, feed_id, starred_cap),
        )


_DIALECT_TOKENS: dict[str, dict[str, str]] = {
    "sqlite": {
        "pk": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "fk_int": "INTEGER",
        "one_day_ago": "datetime('now', '-1 day')",
    },
    "postgres": {
        "pk": "BIGSERIAL PRIMARY KEY",
        "fk_int": "BIGINT",
        "one_day_ago": "NOW() - INTERVAL '1 day'",
    },
}


def _render_sql(sql: str, dialect_name: str) -> str:
    """Substitute dialect tokens ({pk}, {fk_int}, {one_day_ago}) safely.

    Uses explicit replacement rather than str.format so SQL string literals
    containing braces (e.g. '{}' or '{{ title }} {{ link }}') stay intact.
    """
    tokens = _DIALECT_TOKENS[dialect_name]
    for key, value in tokens.items():
        sql = sql.replace(f"{{{key}}}", value)
    return sql


_APPLICATION_TABLE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id {pk},
        name TEXT NOT NULL,
        username TEXT DEFAULT '',
        instance TEXT NOT NULL,
        access_token TEXT NOT NULL,
        booster_enabled INTEGER NOT NULL DEFAULT 0,
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS saved_searches (
        id {pk},
        user_id {fk_int} NOT NULL DEFAULT 1,
        name TEXT NOT NULL,
        query TEXT NOT NULL,
        position INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS folders (
        id {pk},
        user_id {fk_int} NOT NULL DEFAULT 1,
        name TEXT NOT NULL,
        position INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feeds (
        id {pk},
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        feed_type TEXT DEFAULT 'rss',
        poll_interval INTEGER DEFAULT 15,
        last_fetched TIMESTAMP,
        last_item_id TEXT,
        lease_token TEXT,
        lease_expires_at TIMESTAMP,
        paused INTEGER NOT NULL DEFAULT 0,
        read_enabled INTEGER NOT NULL DEFAULT 0,
        ai_alt_override INTEGER NOT NULL DEFAULT 0,
        mute_keywords TEXT DEFAULT '',
        last_error TEXT,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        next_check_after TIMESTAMP,
        last_error_at TIMESTAMP,
        etag TEXT,
        last_modified TEXT,
        poke_token TEXT,
        last_poked_at TIMESTAMP,
        echo_feed_token TEXT,
        deleted_at TIMESTAMP,
        user_id {fk_int} NOT NULL DEFAULT 1,
        folder_id INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feed_items (
        id {pk},
        feed_id INTEGER NOT NULL,
        item_id TEXT NOT NULL,
        title TEXT,
        link TEXT,
        summary TEXT,
        content TEXT,
        content_text TEXT,
        content_link TEXT,
        content_html TEXT,
        categories TEXT,
        author TEXT,
        image_url TEXT,
        image_alt TEXT,
        image_urls TEXT,
        enclosure_url TEXT,
        published_at TIMESTAMP,
        is_read INTEGER NOT NULL DEFAULT 0,
        starred INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS echoes (
        id {pk},
        feed_id INTEGER NOT NULL,
        destination_type TEXT NOT NULL DEFAULT 'mastodon',
        destination_id INTEGER NOT NULL,
        template TEXT NOT NULL DEFAULT '{{ title }} {{ link }}',
        visibility TEXT DEFAULT 'public',
        enabled INTEGER DEFAULT 1,
        user_id {fk_int} NOT NULL DEFAULT 1,
        filter_keywords TEXT DEFAULT '',
        filter_mode TEXT NOT NULL DEFAULT 'exclude',
        content_warning TEXT DEFAULT '',
        attach_image INTEGER NOT NULL DEFAULT 0,
        render_html INTEGER NOT NULL DEFAULT 0,
        use_markdown INTEGER NOT NULL DEFAULT 0,
        delivery_mode TEXT NOT NULL DEFAULT 'instant',
        drip_limit INTEGER NOT NULL DEFAULT 0,
        one_shot INTEGER NOT NULL DEFAULT 0,
        booster_enabled INTEGER NOT NULL DEFAULT 0,
        deleted_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS digest_items (
        id {pk},
        echo_id INTEGER NOT NULL,
        item_id TEXT NOT NULL,
        item_title TEXT,
        item_url TEXT,
        rendered_content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(echo_id, item_id),
        FOREIGN KEY (echo_id) REFERENCES echoes(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drip_items (
        id {pk},
        echo_id INTEGER NOT NULL,
        item_id TEXT NOT NULL,
        item_json TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(echo_id, item_id),
        FOREIGN KEY (echo_id) REFERENCES echoes(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS email_accounts (
        id {pk},
        name TEXT NOT NULL,
        email TEXT NOT NULL,
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, email)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bluesky_accounts (
        id {pk},
        name TEXT NOT NULL,
        handle TEXT NOT NULL,
        app_password TEXT NOT NULL,
        did TEXT DEFAULT '',
        pds TEXT DEFAULT '',
        access_jwt TEXT DEFAULT '',
        refresh_jwt TEXT DEFAULT '',
        session_expires_at TIMESTAMP,
        auth_type TEXT NOT NULL DEFAULT 'app_password',
        dpop_private_key TEXT DEFAULT '',
        oauth_issuer TEXT DEFAULT '',
        oauth_token_endpoint TEXT DEFAULT '',
        dpop_nonce TEXT DEFAULT '',
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, handle)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS microblog_accounts (
        id {pk},
        name TEXT NOT NULL,
        uid TEXT NOT NULL,
        token TEXT NOT NULL,
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, uid)
    )
    """,
    # One row per room: the same token usually posts to several rooms, and
    # an echo targets exactly one room. base_url is the resolved client API
    # base (well-known delegation), homeserver the value the user typed.
    """
    CREATE TABLE IF NOT EXISTS matrix_accounts (
        id {pk},
        name TEXT NOT NULL,
        homeserver TEXT NOT NULL,
        base_url TEXT NOT NULL DEFAULT '',
        access_token TEXT NOT NULL,
        matrix_user_id TEXT DEFAULT '',
        room_id TEXT NOT NULL,
        room_alias TEXT DEFAULT '',
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, homeserver, room_id)
    )
    """,
    # One row per Discord webhook URL: the URL is the credential and the
    # posting endpoint in one. channel_id comes from Discord's metadata
    # endpoint and is display-only. webhook_url_hash is a deterministic
    # digest of the plaintext URL so reconnecting updates in place.
    """
    CREATE TABLE IF NOT EXISTS discord_accounts (
        id {pk},
        name TEXT NOT NULL,
        webhook_url TEXT NOT NULL,
        webhook_url_hash TEXT DEFAULT '',
        channel_id TEXT DEFAULT '',
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # One row per Telegram chat: the bot token is the credential, the
    # chat id the target. The token is encrypted at rest.
    """
    CREATE TABLE IF NOT EXISTS telegram_accounts (
        id {pk},
        name TEXT NOT NULL,
        bot_token TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # One row per generic webhook endpoint: url is the target, headers a
    # JSON object of custom HTTP headers (credentials live there — never
    # rendered back).
    """
    CREATE TABLE IF NOT EXISTS webhook_accounts (
        id {pk},
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        headers TEXT NOT NULL DEFAULT '{}',
        body_template TEXT NOT NULL DEFAULT '',
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, url)
    )
    """,
    # One row per target repository: the token is the credential
    # (encrypted at rest by the app), repo is normalized owner/repo.
    """
    CREATE TABLE IF NOT EXISTS github_accounts (
        id {pk},
        name TEXT NOT NULL,
        repo TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        token TEXT NOT NULL,
        committer_name TEXT DEFAULT '',
        committer_email TEXT DEFAULT '',
        auth_type TEXT NOT NULL DEFAULT 'pat',
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # One row per Tumblr blog: blog_uuid (t:...) is Tumblr's immutable blog
    # identifier so renames and custom domains never break delivery.
    # access_token and refresh_token are encrypted at rest.
    """
    CREATE TABLE IF NOT EXISTS tumblr_accounts (
        id {pk},
        name TEXT NOT NULL,
        blog_name TEXT NOT NULL,
        blog_uuid TEXT NOT NULL,
        blog_url TEXT NOT NULL DEFAULT '',
        tumblr_user TEXT NOT NULL DEFAULT '',
        access_token TEXT NOT NULL,
        refresh_token TEXT NOT NULL DEFAULT '',
        token_expires_at TIMESTAMP,
        user_id {fk_int} NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id {pk},
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL DEFAULT '',
        plan TEXT NOT NULL DEFAULT 'trial',
        trial_ends_at TIMESTAMP,
        email_verified INTEGER NOT NULL DEFAULT 0,
        suspended INTEGER NOT NULL DEFAULT 0,
        is_admin INTEGER NOT NULL DEFAULT 0,
        session_epoch INTEGER NOT NULL DEFAULT 0,
        stripe_customer_id TEXT DEFAULT '',
        stripe_subscription_id TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        user_id {fk_int} NOT NULL DEFAULT 1,
        key TEXT NOT NULL,
        value TEXT,
        PRIMARY KEY (user_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS posted_items (
        id {pk},
        echo_id INTEGER NOT NULL,
        item_id TEXT NOT NULL,
        item_title TEXT,
        item_url TEXT,
        status TEXT NOT NULL,
        error_message TEXT,
        claimed_at TIMESTAMP,
        claim_token TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        post_url TEXT,
        next_retry_at TIMESTAMP,
        posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (echo_id) REFERENCES echoes(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS queued_posts (
        id {pk},
        user_id {fk_int} NOT NULL DEFAULT 1,
        feed_item_id {fk_int},
        item_id TEXT NOT NULL,
        feed_id {fk_int} NOT NULL,
        destination_type TEXT NOT NULL,
        destination_id {fk_int} NOT NULL,
        content TEXT NOT NULL,
        visibility TEXT DEFAULT 'public',
        attach_image INTEGER NOT NULL DEFAULT 0,
        image_alt TEXT,
        scheduled_at TIMESTAMP NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        claim_token TEXT,
        claimed_at TIMESTAMP,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        error_message TEXT,
        posted_item_id {fk_int},
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS queue_settings (
        user_id {fk_int} NOT NULL,
        destination_key TEXT NOT NULL,
        queue_interval_minutes INTEGER NOT NULL DEFAULT 240,
        queue_active_hours TEXT DEFAULT '09:00-21:00',
        timezone TEXT NOT NULL DEFAULT '',
        active_days TEXT NOT NULL DEFAULT '1,2,3,4,5,6,7',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, destination_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_apps (
        id {pk},
        instance TEXT NOT NULL UNIQUE,
        client_id TEXT NOT NULL,
        client_secret TEXT NOT NULL,
        website TEXT,
        redirect_uris TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_states (
        nonce TEXT PRIMARY KEY,
        instance TEXT NOT NULL,
        session_binding TEXT NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        user_id {fk_int},
        extra TEXT DEFAULT '',
        consumed_at TIMESTAMP,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS github_oauth_sessions (
        session_id TEXT PRIMARY KEY,
        user_id {fk_int} NOT NULL DEFAULT 1,
        access_token TEXT NOT NULL,
        github_login TEXT NOT NULL DEFAULT '',
        expires_at TIMESTAMP NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invite_codes (
        code TEXT PRIMARY KEY,
        created_by {fk_int},
        used_by {fk_int},
        used_at TIMESTAMP,
        revoked INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
)

_APPLICATION_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("accounts", "booster_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("feeds", "lease_token", "TEXT"),
    ("feeds", "lease_expires_at", "TIMESTAMP"),
    ("feeds", "paused", "INTEGER NOT NULL DEFAULT 0"),
    ("feeds", "read_enabled", "INTEGER NOT NULL DEFAULT 0"),
    # Per-feed toggle: when set, AI-generated alt text wins over the
    # feed-provided alt text on image echoes (default off = feed alt wins).
    ("feeds", "ai_alt_override", "INTEGER NOT NULL DEFAULT 0"),
    ("feeds", "mute_keywords", "TEXT DEFAULT ''"),
    ("feeds", "last_error", "TEXT"),
    ("feeds", "consecutive_errors", "INTEGER NOT NULL DEFAULT 0"),
    ("feeds", "next_check_after", "TIMESTAMP"),
    ("feeds", "last_error_at", "TIMESTAMP"),
    ("feeds", "folder_id", "{fk_int}"),
    ("feeds", "etag", "TEXT"),
    ("feeds", "last_modified", "TEXT"),
    ("feeds", "poke_token", "TEXT"),
    ("feeds", "last_poked_at", "TIMESTAMP"),
    ("feeds", "echo_feed_token", "TEXT"),
    # Soft-delete marker: feeds are never hard-deleted by the app so that
    # echo configuration and posted-item history survive as an audit trail.
    ("feeds", "deleted_at", "TIMESTAMP"),
    ("feed_items", "content_text", "TEXT"),
    # v1.66.0: sanitized HTML passthrough for {{ content_html }}.
    ("feed_items", "content_html", "TEXT"),
    # v1.73.2: RSS/Atom category domains for {{ categories }} (JSON dict).
    ("feed_items", "categories", "TEXT"),
    ("feed_items", "image_url", "TEXT"),
    ("feed_items", "image_alt", "TEXT"),
    ("feed_items", "image_urls", "TEXT"),
    ("feed_items", "enclosure_url", "TEXT"),
    ("feed_items", "starred", "INTEGER NOT NULL DEFAULT 0"),
    ("echoes", "filter_keywords", "TEXT DEFAULT ''"),
    ("echoes", "filter_mode", "TEXT NOT NULL DEFAULT 'exclude'"),
    ("echoes", "content_warning", "TEXT DEFAULT ''"),
    ("echoes", "attach_image", "INTEGER NOT NULL DEFAULT 0"),
    ("echoes", "delivery_mode", "TEXT NOT NULL DEFAULT 'instant'"),
    ("echoes", "drip_limit", "INTEGER NOT NULL DEFAULT 0"),
    ("echoes", "deleted_at", "TIMESTAMP"),
    ("echoes", "one_shot", "INTEGER NOT NULL DEFAULT 0"),
    ("echoes", "booster_enabled", "INTEGER NOT NULL DEFAULT 0"),
    # v1.67.0: email echoes may render the body as HTML ({{ content_html }}).
    ("echoes", "render_html", "INTEGER NOT NULL DEFAULT 0"),
    # Mastodon/GoToSocial: send content_type=text/markdown when set.
    ("echoes", "use_markdown", "INTEGER NOT NULL DEFAULT 0"),
    # GitHub destination: per-echo file path and commit message templates
    # ('' = not a github echo / default commit message).
    ("echoes", "github_path", "TEXT NOT NULL DEFAULT ''"),
    ("echoes", "github_commit", "TEXT NOT NULL DEFAULT ''"),
    # Tumblr destination: per-echo post state (published/draft/queue/private)
    # and optional comma-separated tags template ('' = not a tumblr echo).
    ("echoes", "tumblr_state", "TEXT NOT NULL DEFAULT ''"),
    ("echoes", "tumblr_tags", "TEXT NOT NULL DEFAULT ''"),
    # Migrate drip_items tables created by the initial 1.11.0 schema
    # draft, which predated the attempts column.
    ("drip_items", "attempts", "INTEGER NOT NULL DEFAULT 0"),
    # The webhook URL is encrypted at rest (non-deterministic Fernet), so
    # the dedup key is a deterministic digest of the plaintext URL.
    ("discord_accounts", "webhook_url_hash", "TEXT DEFAULT ''"),
    # Admin flag for hosted mode (A2); never auto-granted.
    ("users", "is_admin", "INTEGER NOT NULL DEFAULT 0"),
    # Session epoch: bumped on password reset, invalidating all prior
    # session cookies for the user.
    ("users", "session_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("posted_items", "claimed_at", "TIMESTAMP"),
    ("posted_items", "claim_token", "TEXT"),
    ("posted_items", "post_url", "TEXT"),
    ("posted_items", "attempt_count", "INTEGER NOT NULL DEFAULT 0"),
    ("posted_items", "next_retry_at", "TIMESTAMP"),
    ("queued_posts", "echo_id", "INTEGER"),
    # Apps registered before these were recorded carry NULL, which forces
    # one re-registration: the post link stops pointing at the old
    # example.com placeholder, and a drifted callback URL gets refreshed.
    ("oauth_apps", "website", "TEXT"),
    ("oauth_apps", "redirect_uris", "TEXT"),
    ("oauth_states", "user_id", "{fk_int}"),
    ("oauth_states", "extra", "TEXT DEFAULT ''"),
    # Native Bluesky AT Protocol OAuth & GitHub OAuth columns (backwards
    # compatible with existing app_password / pat rows).
    ("bluesky_accounts", "auth_type", "TEXT NOT NULL DEFAULT 'app_password'"),
    ("bluesky_accounts", "dpop_private_key", "TEXT DEFAULT ''"),
    ("bluesky_accounts", "oauth_issuer", "TEXT DEFAULT ''"),
    ("bluesky_accounts", "oauth_token_endpoint", "TEXT DEFAULT ''"),
    ("bluesky_accounts", "dpop_nonce", "TEXT DEFAULT ''"),
    ("github_accounts", "auth_type", "TEXT NOT NULL DEFAULT 'pat'"),
    # v1.65.0: per-webhook custom JSON body template ('' = default payload).
    ("webhook_accounts", "body_template", "TEXT NOT NULL DEFAULT ''"),
    # IANA timezone and ISO weekday mask (1=Mon..7=Sun) for queue cadence.
    ("queue_settings", "timezone", "TEXT NOT NULL DEFAULT ''"),
    ("queue_settings", "active_days", "TEXT NOT NULL DEFAULT '1,2,3,4,5,6,7'"),
)

_APPLICATION_INDEX_DDL: tuple[str, ...] = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_searches_user_name
    ON saved_searches(user_id, LOWER(name))
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_folders_user_name
    ON folders(user_id, LOWER(name))
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_feed_items_feed_item
    ON feed_items(feed_id, item_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feed_items_feed_pub
    ON feed_items(feed_id, published_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feed_items_feed_read
    ON feed_items(feed_id, is_read)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_digest_items_echo
    ON digest_items(echo_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_drip_items_echo
    ON drip_items(echo_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_discord_user_hash
    ON discord_accounts(user_id, webhook_url_hash)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_telegram_user_chat
    ON telegram_accounts(user_id, chat_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_github_user_repo_branch
    ON github_accounts(user_id, repo, branch)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_tumblr_user_blog_uuid
    ON tumblr_accounts(user_id, blog_uuid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_queued_posts_due
    ON queued_posts(status, scheduled_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_queued_posts_user
    ON queued_posts(user_id, scheduled_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_posted_items_echo
    ON posted_items(echo_id, posted_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_posted_items_posted_at_id
    ON posted_items(posted_at DESC, id DESC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_posted_items_echo_item
    ON posted_items(echo_id, item_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_posted_items_item_id
    ON posted_items(item_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_posted_items_reclaim
    ON posted_items(status, claimed_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_echoes_feed
    ON echoes(feed_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feeds_lease
    ON feeds(lease_expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_oauth_states_expiry
    ON oauth_states(expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_github_oauth_sessions_expiry
    ON github_oauth_sessions(expires_at)
    """,
    # DB-level dedup backing for import_export.py's check-then-insert logic:
    # partial (WHERE deleted_at IS NULL) so soft-deleted feeds can be re-added.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_feeds_user_url
    ON feeds(user_id, url)
    WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feeds_poke_token
    ON feeds(poke_token)
    WHERE poke_token IS NOT NULL AND deleted_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feeds_echo_feed_token
    ON feeds(echo_feed_token)
    WHERE echo_feed_token IS NOT NULL AND deleted_at IS NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_user_instance_username
    ON accounts(user_id, instance, username)
    """,
)

_SHARED_TABLE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS system_settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scheduler_leases (
        job_name TEXT PRIMARY KEY,
        instance_id TEXT NOT NULL,
        expires_at TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS email_tokens (
        id {pk},
        user_id {fk_int} NOT NULL,
        token_hash TEXT NOT NULL,
        purpose TEXT NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        consumed_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
)

_SHARED_INDEX_DDL: tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_email_tokens_user
    ON email_tokens(user_id, purpose)
    """,
    # At most ONE unconsumed token per (user, purpose): the partial unique
    # index serializes concurrent issue_token calls at the DB level on both
    # dialects (the issuer retries once on conflict).
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_email_tokens_active
    ON email_tokens(user_id, purpose)
    WHERE consumed_at IS NULL
    """,
)

_OAUTH_STATES_CLEANUP_SQL = """
    DELETE FROM oauth_states
    WHERE consumed_at IS NOT NULL
       OR expires_at <= {one_day_ago}
"""

_GITHUB_OAUTH_SESSIONS_CLEANUP_SQL = """
    DELETE FROM github_oauth_sessions
    WHERE expires_at <= {one_day_ago}
"""

_SQLITE_USER_OWNED_TABLES: tuple[str, ...] = (
    "accounts",
    "feeds",
    "echoes",
    "email_accounts",
    "bluesky_accounts",
    "microblog_accounts",
    "matrix_accounts",
    "discord_accounts",
    "telegram_accounts",
    "webhook_accounts",
    "github_accounts",
    "tumblr_accounts",
)


def _render_application_table_ddl(dialect_name: str) -> list[str]:
    return [_render_sql(stmt, dialect_name) for stmt in _APPLICATION_TABLE_DDL]


def _render_shared_table_ddl(dialect_name: str) -> list[str]:
    return [_render_sql(stmt, dialect_name) for stmt in _SHARED_TABLE_DDL]


def _render_application_column_migrations(
    dialect_name: str,
) -> list[tuple[str, str, str]]:
    return [
        (table, col, _render_sql(col_def, dialect_name))
        for table, col, col_def in _APPLICATION_COLUMN_MIGRATIONS
    ]


def _render_oauth_states_cleanup_sql(dialect_name: str) -> str:
    return _render_sql(_OAUTH_STATES_CLEANUP_SQL, dialect_name)


def _create_application_tables(db, dialect_name: str) -> None:
    for stmt in _render_application_table_ddl(dialect_name):
        db.execute(stmt)


def _backfill_account_usernames(db) -> None:
    """Backfill accounts.username from accounts.name on pre-username databases."""
    account_columns = _column_names(db, "accounts")
    if "username" not in account_columns:
        db.execute("ALTER TABLE accounts ADD COLUMN username TEXT DEFAULT ''")
        rows = db.execute("SELECT id, name FROM accounts").fetchall()
        for row in rows:
            match = re.search(r"\(([^)]+)\)$", row["name"] or "")
            username = (
                match.group(1)
                if match
                else (row["name"] or "unknown")
            )
            db.execute(
                "UPDATE accounts SET username = ? WHERE id = ?",
                (username, row["id"]),
            )


def _migrate_application_columns(db, dialect_name: str) -> None:
    for table, col, col_def in _render_application_column_migrations(dialect_name):
        _add_column_if_missing(db, table, col, col_def)


def _backfill_and_dedupe_for_indexes(db) -> None:
    """Backfill derived keys and collapse pre-upgrade duplicates before unique indexes."""
    for _row in db.execute(
        "SELECT id, webhook_url FROM discord_accounts"
        " WHERE webhook_url_hash = '' OR webhook_url_hash IS NULL"
    ).fetchall():
        db.execute(
            "UPDATE discord_accounts SET webhook_url_hash = ? WHERE id = ?",
            (hash_secret(decrypt_secret(_row["webhook_url"])), _row["id"]),
        )
    _dedupe_discord_webhook_hashes(db)
    _dedupe_feeds_for_unique_index(db)
    _dedupe_accounts_for_unique_index(db)


def _create_application_indexes(db) -> None:
    for stmt in _APPLICATION_INDEX_DDL:
        db.execute(stmt)


def _cleanup_expired_oauth_states(db, dialect_name: str) -> None:
    """Best-effort cleanup of expired/consumed OAuth state rows."""
    db.execute(_render_oauth_states_cleanup_sql(dialect_name))
    db.execute(_render_sql(_GITHUB_OAUTH_SESSIONS_CLEANUP_SQL, dialect_name))


def _drop_legacy_echoes_table(db) -> None:
    """Drop pre-destination_type SQLite echoes table so it can be recreated."""
    echo_columns = _column_names(db, "echoes")
    if (
        echo_columns
        and "account_id" in echo_columns
        and "destination_type" not in echo_columns
    ):
        db.execute("DROP TABLE echoes")


def _init_sqlite_legacy_migrations(db) -> None:
    """SQLite-only singleton user row, user_id backfill, and legacy table rebuilds."""
    # Single-tenant placeholder: all data belongs to user 1 when the
    # app runs without accounts (FEEDECHO_MODE=single).
    db.execute("INSERT OR IGNORE INTO users (id, email) VALUES (1, 'local')")

    # Owned tables carry user_id. Existing single-tenant databases
    # backfill to user 1 via the column default.
    for table in _SQLITE_USER_OWNED_TABLES:
        _add_column_if_missing(
            db, table, "user_id", "INTEGER NOT NULL DEFAULT 1"
        )

    # Migrate single-column UNIQUE constraints to per-user composite
    # constraints so different tenants can use the same destination
    # email/handle. Identical behavior in single mode (user_id is
    # always 1). Recreate-table pattern, guarded by _has_unique_on so
    # it is idempotent across restarts.
    if not _has_unique_on(db, "email_accounts", {"user_id", "email"}):
        db.execute("DROP TABLE IF EXISTS email_accounts_legacy")
        db.execute(
            "ALTER TABLE email_accounts RENAME TO email_accounts_legacy"
        )
        db.execute("""
            CREATE TABLE email_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, email)
            )
        """)
        db.execute(
            "INSERT INTO email_accounts (id, name, email, user_id, created_at)"
            " SELECT id, name, email, user_id, created_at"
            " FROM email_accounts_legacy"
        )
        db.execute("DROP TABLE email_accounts_legacy")

    if not _has_unique_on(db, "bluesky_accounts", {"user_id", "handle"}):
        db.execute("DROP TABLE IF EXISTS bluesky_accounts_legacy")
        db.execute(
            "ALTER TABLE bluesky_accounts RENAME TO bluesky_accounts_legacy"
        )
        db.execute("""
            CREATE TABLE bluesky_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                handle TEXT NOT NULL,
                app_password TEXT NOT NULL,
                did TEXT DEFAULT '',
                pds TEXT DEFAULT '',
                access_jwt TEXT DEFAULT '',
                refresh_jwt TEXT DEFAULT '',
                session_expires_at TIMESTAMP,
                user_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, handle)
            )
        """)
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password,"
            " did, pds, access_jwt, refresh_jwt, session_expires_at,"
            " user_id, created_at)"
            " SELECT id, name, handle, app_password, did, pds, access_jwt,"
            " refresh_jwt, session_expires_at, user_id, created_at"
            " FROM bluesky_accounts_legacy"
        )
        db.execute("DROP TABLE bluesky_accounts_legacy")

    if "user_id" not in _column_names(db, "settings"):
        # Migrate legacy single-key settings tables: backfill to user 1.
        # The guard keeps the app startable if a partial migration or
        # backup restore left a settings_legacy table behind.
        db.execute("DROP TABLE IF EXISTS settings_legacy")
        db.execute("ALTER TABLE settings RENAME TO settings_legacy")
        db.execute("""
            CREATE TABLE settings (
                user_id INTEGER NOT NULL DEFAULT 1,
                key TEXT NOT NULL,
                value TEXT,
                PRIMARY KEY (user_id, key)
            )
        """)
        db.execute(
            "INSERT INTO settings (user_id, key, value) SELECT 1, key, value FROM settings_legacy"
        )
        db.execute("DROP TABLE settings_legacy")


def init_db() -> None:
    """Create and migrate the schema for the active dialect."""
    if dialect() == "postgres":
        init_db_postgres()
    else:
        init_db_sqlite()


def init_db_sqlite() -> None:
    """Create and migrate the SQLite application schema."""
    with get_db() as db:
        db.execute("PRAGMA journal_mode=WAL")
        _drop_legacy_echoes_table(db)
        _create_application_tables(db, "sqlite")
        _backfill_account_usernames(db)
        _migrate_application_columns(db, "sqlite")
        _init_sqlite_legacy_migrations(db)
        _backfill_and_dedupe_for_indexes(db)
        _create_application_indexes(db)
        _cleanup_expired_oauth_states(db, "sqlite")
        _init_shared_tables(db, "sqlite")


def _init_shared_tables(db, dialect_name: str | None = None) -> None:
    """Deployment-wide tables, identical on both dialects.

    system_settings holds admin email/SMTP config; email_tokens holds
    single-use email-flow tokens (verification, password reset).
    scheduler_leases ensures only one process runs each flush job.

    Deliberately a separate table from per-user `settings`: system values
    (verification/reset SMTP) belong to the deployment, not to any tenant,
    and must be unreadable/unwritable by tenant-scoped settings routes.
    """
    active_dialect = dialect_name or dialect()
    for stmt in _render_shared_table_ddl(active_dialect):
        db.execute(stmt)
    for stmt in _SHARED_INDEX_DDL:
        db.execute(stmt)


def init_db_postgres() -> None:
    """Create and migrate the PostgreSQL application schema (multi-tenant).

    Uses the same dialect-parameterized DDL and shared migration helpers as
    init_db_sqlite without SQLite's singleton user row or legacy table rebuilds.
    """
    with get_db() as db:
        _create_application_tables(db, "postgres")
        _backfill_account_usernames(db)
        _migrate_application_columns(db, "postgres")
        _backfill_and_dedupe_for_indexes(db)
        _create_application_indexes(db)
        _cleanup_expired_oauth_states(db, "postgres")
        _init_shared_tables(db, "postgres")

init_db()
