"""Import/export: round-trip, id remapping, dedup, quota, and validation."""

import json
import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
from database import get_db, init_db
import import_export

TEST_PG_URL = os.environ.get("FEEDECHO_TEST_PG_URL", "")
requires_pg = pytest.mark.skipif(
    not TEST_PG_URL, reason="FEEDECHO_TEST_PG_URL not set; PG tests are CI-gated"
)


@pytest.fixture
def temp_db(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        monkeypatch.setattr("database.DB_PATH", db_path)
        init_db()
        yield db_path


@pytest.fixture
def client(temp_db, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(app_module.settings, "MULTI", False)
    return TestClient(app_module.app)


def _seed(db, feed_url="https://example.com/feed.xml"):
    db.execute(
        "INSERT INTO feeds (name, url) VALUES (?, ?)",
        ("Test Feed", feed_url),
    )
    db.execute(
        "INSERT INTO accounts (name, username, instance, access_token)"
        " VALUES (?, ?, ?, ?)",
        ("Mastodon", "user", "https://mastodon.example", "access-token"),
    )
    db.execute(
        "INSERT INTO bluesky_accounts (name, handle, app_password)"
        " VALUES (?, ?, ?)",
        ("Bluesky", "user.bsky.social", "app-pw"),
    )
    db.execute(
        "INSERT INTO echoes (feed_id, destination_type, destination_id, template)"
        " VALUES (?, ?, ?, ?)",
        (1, "mastodon", 1, "{{ title }} {{ link }}"),
    )
    db.execute(
        "INSERT INTO echoes (feed_id, destination_type, destination_id, template)"
        " VALUES (?, ?, ?, ?)",
        (1, "bluesky", 1, "{{ title }}"),
    )


def _payload(**overrides):
    payload = {
        "format": "feedecho-export",
        "version": 1,
        "feeds": [{"id": 1, "name": "F", "url": "https://a.example/rss"}],
        "accounts": {},
        "echoes": [],
    }
    payload.update(overrides)
    return payload


class TestExport:
    def test_export_document_shape(self, client):
        with get_db() as db:
            _seed(db)
        resp = client.get("/api/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")
        data = resp.json()
        assert data["format"] == "feedecho-export"
        assert data["version"] == 1
        assert data["app_version"]
        assert [f["url"] for f in data["feeds"]] == ["https://example.com/feed.xml"]
        assert data["accounts"]["mastodon"][0]["access_token"] == "access-token"
        assert data["accounts"]["bluesky"][0]["app_password"] == "app-pw"
        assert len(data["echoes"]) == 2

    def test_export_excludes_soft_deleted(self, client):
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url) VALUES (?, ?)",
                ("Live", "https://live.example/rss"),
            )
            db.execute(
                "INSERT INTO feeds (name, url, deleted_at) VALUES (?, ?, ?)",
                ("Dead", "https://dead.example/rss", "2026-01-01 00:00:00"),
            )
        data = client.get("/api/export").json()
        urls = [f["url"] for f in data["feeds"]]
        assert "https://live.example/rss" in urls
        assert "https://dead.example/rss" not in urls


class TestImportEndpoint:
    def test_import_success(self, client):
        payload = _payload()
        resp = client.post(
            "/api/import",
            files={"file": ("export.json", json.dumps(payload), "application/json")},
        )
        assert resp.status_code == 200
        assert "Imported 1 feed" in resp.text
        with get_db() as db:
            count = db.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
            assert count == 1

    def test_import_rejects_non_json(self, client):
        resp = client.post(
            "/api/import",
            files={"file": ("export.txt", "this is not json", "text/plain")},
        )
        assert resp.status_code == 200
        assert "not valid JSON" in resp.text

    def test_import_rejects_wrong_format(self, client):
        resp = client.post(
            "/api/import",
            files={"file": ("export.json", json.dumps({"format": "other", "version": 1}), "application/json")},
        )
        assert resp.status_code == 200
        assert "not a FeedEcho export" in resp.text

    def test_import_rejects_newer_version(self, client):
        resp = client.post(
            "/api/import",
            files={"file": ("export.json", json.dumps({"format": "feedecho-export", "version": 2}), "application/json")},
        )
        assert resp.status_code == 200
        assert "newer FeedEcho" in resp.text


class TestRoundTrip:
    def _fresh(self, monkeypatch, tmp_path, name):
        db_path = tmp_path / name
        monkeypatch.setattr("database.DB_PATH", db_path)
        init_db()
        return db_path

    def test_round_trip_remaps_ids(self, monkeypatch, tmp_path):
        self._fresh(monkeypatch, tmp_path, "src.db")
        with get_db() as db:
            _seed(db)
        with get_db() as db:
            payload = import_export.build_export(db, 1)

        # Target already has a feed + account occupying ids 1, so the imported
        # rows must land on new ids and the echoes must follow them.
        self._fresh(monkeypatch, tmp_path, "dst.db")
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url) VALUES (?, ?)",
                ("Decoy", "https://decoy.example/rss"),
            )
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token)"
                " VALUES (?, ?, ?, ?)",
                ("Decoy", "decoy", "https://decoy.example", "x"),
            )
            summary = import_export.import_data(db, 1, payload)

        assert summary["added_feeds"] == 1
        assert summary["added_accounts"] == 2
        assert summary["added_echoes"] == 2

        with get_db() as db:
            echo = db.execute(
                "SELECT * FROM echoes WHERE destination_type = 'mastodon'"
            ).fetchone()
            feed = db.execute("SELECT id FROM feeds WHERE url = ?", ("https://example.com/feed.xml",)).fetchone()
            account = db.execute("SELECT id FROM accounts WHERE username = ?", ("user",)).fetchone()
            assert echo["feed_id"] == feed["id"]
            assert echo["destination_id"] == account["id"]
            assert feed["id"] != 1
            assert account["id"] != 1

    def test_import_is_idempotent(self, monkeypatch, tmp_path):
        self._fresh(monkeypatch, tmp_path, "db.db")
        with get_db() as db:
            _seed(db)
        with get_db() as db:
            payload = import_export.build_export(db, 1)

        # Re-import the same document: everything is already present.
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
        assert summary["added_feeds"] == 0
        assert summary["added_accounts"] == 0
        assert summary["added_echoes"] == 0
        assert summary["existing_feeds"] == 1
        assert summary["existing_accounts"] == 2
        assert summary["existing_echoes"] == 2
        with get_db() as db:
            assert db.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"] == 1
            assert db.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()["c"] == 1
            assert db.execute("SELECT COUNT(*) AS c FROM echoes").fetchone()["c"] == 2

    def test_mastodon_empty_username_normalizes_and_dedups(self, monkeypatch, tmp_path):
        self._fresh(monkeypatch, tmp_path, "db.db")
        payload = _payload(accounts={
            "mastodon": [{
                "id": 1, "name": "Foo", "username": "",
                "instance": "https://m.example", "access_token": "t",
            }],
        })
        with get_db() as db:
            first = import_export.import_data(db, 1, payload)
            assert first["added_accounts"] == 1
        with get_db() as db:
            row = db.execute("SELECT username FROM accounts").fetchone()
            assert row["username"] == "Foo"  # fell back to name
        with get_db() as db:
            second = import_export.import_data(db, 1, payload)
            assert second["added_accounts"] == 0  # dedups by the normalized key
            assert second["existing_accounts"] == 1


class TestAccountValidation:
    """Finding #6: malformed accounts must raise ExportError, never a bare
    DB exception, and must never insert a partial/invalid row."""

    @pytest.mark.parametrize("section,account,missing_field", [
        ("mastodon", {"id": 1, "name": "M", "instance": "https://m.example"}, "access_token"),
        ("bluesky", {"id": 1, "name": "B", "handle": "h.bsky.social"}, "app_password"),
        ("matrix", {"id": 1, "name": "Mx", "homeserver": "https://matrix.example", "access_token": "t"}, "room_id"),
        ("discord", {"id": 1, "name": "D"}, "webhook_url"),
        ("microblog", {"id": 1, "name": "Mb", "uid": "u"}, "token"),
        ("webhook", {"id": 1, "name": "W"}, "url"),
    ])
    def test_missing_required_field_raises_export_error(
        self, temp_db, section, account, missing_field
    ):
        payload = _payload(accounts={section: [account]})
        with get_db() as db:
            with pytest.raises(import_export.ExportError) as exc_info:
                import_export.import_data(db, 1, payload)
        assert missing_field in str(exc_info.value)
        with get_db() as db:
            table = import_export.ACCOUNT_TABLES[section]
            count = db.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        assert count == 0

    def test_webhook_headers_dict_is_serialized_to_json_text(self, temp_db):
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "headers": {"X-Test": "1"},
            }],
        })
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            assert summary["added_accounts"] == 1
            row = db.execute("SELECT headers FROM webhook_accounts").fetchone()
        assert isinstance(row["headers"], str)
        assert json.loads(row["headers"]) == {"X-Test": "1"}

    def test_webhook_headers_wrong_type_raises_export_error(self, temp_db):
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "headers": ["not", "a", "dict"],
            }],
        })
        with get_db() as db:
            with pytest.raises(import_export.ExportError):
                import_export.import_data(db, 1, payload)

    def test_webhook_body_template_import_and_export_roundtrip(self, temp_db):
        template = '{"title": {{ title | tojson }}}'
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "headers": "{}", "body_template": template,
            }],
        })
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            assert summary["added_accounts"] == 1
            row = db.execute(
                "SELECT body_template FROM webhook_accounts"
            ).fetchone()
            assert row["body_template"] == template
            exported = import_export.build_export(db, 1)
        section = [a for a in exported["accounts"]["webhook"] if a["name"] == "W"]
        assert section[0]["body_template"] == template

    def test_webhook_body_template_clear_sentinel_normalizes_to_empty(self, temp_db):
        """`{}` in an import document means "no custom body", never a literal
        template that would dispatch empty JSON objects."""
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "body_template": "{}",
            }],
        })
        with get_db() as db:
            import_export.import_data(db, 1, payload)
            row = db.execute(
                "SELECT body_template FROM webhook_accounts"
            ).fetchone()
        assert row["body_template"] == ""

    def test_webhook_body_template_legacy_export_defaults_empty(self, temp_db):
        """An export produced before the column existed imports cleanly."""
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "headers": "{}",
            }],
        })
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            assert summary["added_accounts"] == 1
            row = db.execute(
                "SELECT body_template FROM webhook_accounts"
            ).fetchone()
        assert row["body_template"] == ""

    def test_webhook_body_template_invalid_raises_export_error(self, temp_db):
        payload = _payload(accounts={
            "webhook": [{
                "id": 1, "name": "W", "url": "https://hooks.example/x",
                "body_template": '{"a": "{% if %}"}',
            }],
        })
        with get_db() as db:
            with pytest.raises(import_export.ExportError, match="body_template"):
                import_export.import_data(db, 1, payload)

    def test_discord_recomputes_hash_ignoring_stale_payload_value(self, temp_db):
        """Finding #27: the hash in the payload must never be trusted --
        it's always recomputed from webhook_url."""
        payload = _payload(accounts={
            "discord": [{
                "id": 1, "name": "D",
                "webhook_url": "https://discord.example/webhook/abc",
                "webhook_url_hash": "not-the-real-hash",
            }],
        })
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            assert summary["added_accounts"] == 1
            row = db.execute("SELECT webhook_url_hash FROM discord_accounts").fetchone()
        from security import hash_secret

        assert row["webhook_url_hash"] == hash_secret(
            "https://discord.example/webhook/abc"
        )
        assert row["webhook_url_hash"] != "not-the-real-hash"

    def test_discord_empty_webhook_url_with_stale_hash_is_rejected(self, temp_db):
        """An empty webhook_url with a leftover/forged webhook_url_hash must
        not pass through as a usable dedup key -- validation rejects the
        account outright rather than inserting a hash with no matching URL."""
        payload = _payload(accounts={
            "discord": [{
                "id": 1, "name": "D", "webhook_url": "",
                "webhook_url_hash": "stale-hash-from-a-different-url",
            }],
        })
        with get_db() as db:
            with pytest.raises(import_export.ExportError):
                import_export.import_data(db, 1, payload)
        with get_db() as db:
            count = db.execute(
                "SELECT COUNT(*) AS c FROM discord_accounts"
            ).fetchone()["c"]
        assert count == 0


class TestPollIntervalClamp:
    """Finding #26: an explicit poll_interval of 0 must clamp to the real
    floor of 1, not be treated as falsy/missing and default to 15."""

    def test_poll_interval_zero_clamps_to_one_not_default(self, temp_db):
        payload = _payload(feeds=[
            {"id": 1, "name": "F", "url": "https://a.example/rss", "poll_interval": 0},
        ])
        with get_db() as db:
            import_export.import_data(db, 1, payload)
            row = db.execute(
                "SELECT poll_interval FROM feeds WHERE url = ?",
                ("https://a.example/rss",),
            ).fetchone()
        assert row["poll_interval"] == 1

    def test_poll_interval_missing_still_defaults_to_fifteen(self, temp_db):
        payload = _payload(feeds=[
            {"id": 1, "name": "F", "url": "https://a.example/rss"},
        ])
        with get_db() as db:
            import_export.import_data(db, 1, payload)
            row = db.execute(
                "SELECT poll_interval FROM feeds WHERE url = ?",
                ("https://a.example/rss",),
            ).fetchone()
        assert row["poll_interval"] == 15


class TestQuota:
    def _setup_multi(self, monkeypatch, tmp_path, plan_limits):
        db_path = tmp_path / "multi.db"
        monkeypatch.setattr("database.DB_PATH", db_path)
        import settings as settings_mod

        monkeypatch.setattr(settings_mod, "MULTI", True)
        monkeypatch.setattr(settings_mod, "PLAN_LIMITS", plan_limits)
        init_db()
        with get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, plan) VALUES (?, ?, ?)",
                (7, "tenant@example.com", "trial"),
            )
        return db_path

    def test_feed_quota_rejects_overrun(self, monkeypatch, tmp_path):
        self._setup_multi(monkeypatch, tmp_path, {
            "trial": {"max_feeds": 1, "max_destinations": 0, "min_poll_interval": 15, "max_posts_per_hour": 60},
        })
        payload = _payload(feeds=[
            {"id": 1, "name": "A", "url": "https://a.example/rss"},
            {"id": 2, "name": "B", "url": "https://b.example/rss"},
        ])
        with get_db() as db:
            with pytest.raises(import_export.ExportError):
                import_export.import_data(db, 7, payload)

    def test_destination_quota_rejects_overrun(self, monkeypatch, tmp_path):
        self._setup_multi(monkeypatch, tmp_path, {
            "trial": {"max_feeds": 0, "max_destinations": 1, "min_poll_interval": 15, "max_posts_per_hour": 60},
        })
        payload = _payload(accounts={
            "email": [
                {"id": 1, "name": "E1", "email": "one@example.com"},
                {"id": 2, "name": "E2", "email": "two@example.com"},
            ]
        })
        with get_db() as db:
            with pytest.raises(import_export.ExportError):
                import_export.import_data(db, 7, payload)

    def test_quota_counts_only_new_rows(self, monkeypatch, tmp_path):
        self._setup_multi(monkeypatch, tmp_path, {
            "trial": {"max_feeds": 1, "max_destinations": 0, "min_poll_interval": 15, "max_posts_per_hour": 60},
        })
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("Existing", "https://a.example/rss", 7),
            )
        # Same url as the existing feed → dedup reuses it, no overrun.
        payload = _payload(feeds=[{"id": 1, "name": "A", "url": "https://a.example/rss"}])
        with get_db() as db:
            summary = import_export.import_data(db, 7, payload)
        assert summary["added_feeds"] == 0
        assert summary["existing_feeds"] == 1


@pytest.mark.pg
@requires_pg
class TestImportExportPostgres:
    """Run the export/import round-trip against real Postgres.

    The SQL is dual-dialect (``?`` placeholders, dict rows, natural-key
    re-selects); the sqlite suite alone would not catch a PG-only bug.
    """

    def _setup(self, monkeypatch):
        import settings as settings_mod

        monkeypatch.setattr(settings_mod, "MULTI", True)
        monkeypatch.setattr(settings_mod, "DATABASE_URL", TEST_PG_URL)
        monkeypatch.setattr(settings_mod, "ALLOW_SQLITE_FALLBACK", False)

        with database.get_db() as db:
            db.execute("DROP SCHEMA public CASCADE")
            db.execute("CREATE SCHEMA public")
            db.execute("GRANT ALL ON SCHEMA public TO public")
        database.init_db()

    def _uid(self, email):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (email, plan) VALUES (?, ?)",
                (email, "trial"),
            )
            return db.execute(
                "SELECT id FROM users WHERE email = ?", (email,)
            ).fetchone()["id"]

    def test_round_trip_and_dedup_on_postgres(self, monkeypatch):
        self._setup(monkeypatch)
        uid = self._uid("pg@example.com")
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
                ("PG Feed", "https://pg.example/rss", uid),
            )
            db.execute(
                "INSERT INTO accounts (name, username, instance, access_token, user_id)"
                " VALUES (?, ?, ?, ?, ?)",
                ("Mastodon", "pguser", "https://mastodon.example", "tok", uid),
            )
            feed_id = db.execute(
                "SELECT id FROM feeds WHERE url = ?", ("https://pg.example/rss",)
            ).fetchone()["id"]
            account_id = db.execute(
                "SELECT id FROM accounts WHERE username = ?", ("pguser",)
            ).fetchone()["id"]
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template, user_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (feed_id, "mastodon", account_id, "{{ title }}", uid),
            )

        with database.get_db() as db:
            payload = import_export.build_export(db, uid)

        # Round-trip: re-import the same document → every record dedups.
        with database.get_db() as db:
            summary = import_export.import_data(db, uid, payload)
        assert summary["added_feeds"] == 0
        assert summary["added_accounts"] == 0
        assert summary["existing_feeds"] == 1
        assert summary["existing_accounts"] == 1

    def test_insert_new_rows_on_postgres(self, monkeypatch):
        """Exercise the INSERT + natural-key re-select path on PG (the dedup
        path above never runs it)."""
        self._setup(monkeypatch)
        uid = self._uid("pg-insert@example.com")
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [{"id": 1, "name": "F", "url": "https://new.example/rss"}],
            "accounts": {
                "mastodon": [{
                    "id": 9, "name": "M", "username": "newuser",
                    "instance": "https://mastodon.example", "access_token": "tok",
                }],
            },
            "echoes": [{
                "id": 1, "feed_id": 1, "destination_type": "mastodon",
                "destination_id": 9, "template": "{{ title }}",
            }],
        }
        with database.get_db() as db:
            summary = import_export.import_data(db, uid, payload)
        assert summary["added_feeds"] == 1
        assert summary["added_accounts"] == 1
        assert summary["added_echoes"] == 1
        with database.get_db() as db:
            feed = db.execute(
                "SELECT id FROM feeds WHERE url = ?", ("https://new.example/rss",)
            ).fetchone()
            account = db.execute(
                "SELECT id FROM accounts WHERE username = ?", ("newuser",)
            ).fetchone()
            echo = db.execute("SELECT * FROM echoes WHERE user_id = ?", (uid,)).fetchone()
            assert echo["feed_id"] == feed["id"]
            assert echo["destination_id"] == account["id"]



class TestReaderImportExport:
    def test_export_includes_read_enabled_not_feed_items(self, temp_db):
        with get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
                ("F", "https://e.com/f"),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title) VALUES (1, 'a', 'SECRET_ITEM_CONTENT')"
            )
            doc = import_export.build_export(db, 1)
        assert doc["feeds"][0]["read_enabled"] == 1
        assert "feed_items" not in doc
        # Derived reader content must never leak into the export document.
        assert "SECRET_ITEM_CONTENT" not in json.dumps(doc)

    def test_import_roundtrips_read_enabled(self, temp_db):
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [{"id": 1, "name": "F", "url": "https://e.com/f", "read_enabled": 1}],
            "accounts": {section: [] for section in import_export.ACCOUNT_TYPES},
            "echoes": [],
        }
        with get_db() as db:
            import_export.import_data(db, 1, payload)
            row = db.execute(
                "SELECT read_enabled FROM feeds WHERE url = ?", ("https://e.com/f",)
            ).fetchone()
        assert row["read_enabled"] == 1

    def test_import_defaults_read_enabled_off_when_absent(self, temp_db):
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [{"id": 1, "name": "F", "url": "https://e.com/f"}],
            "accounts": {section: [] for section in import_export.ACCOUNT_TYPES},
            "echoes": [],
        }
        with get_db() as db:
            import_export.import_data(db, 1, payload)
            row = db.execute(
                "SELECT read_enabled FROM feeds WHERE url = ?", ("https://e.com/f",)
            ).fetchone()
        assert row["read_enabled"] == 0


class TestConcurrentInsertRaces:
    """The unique indexes turn a lost check-then-insert race into an
    IntegrityError. Every insert path under an import must handle that
    (ON CONFLICT DO NOTHING + survivor lookup), not 500."""

    def test_feed_race_maps_onto_survivor(self, temp_db, monkeypatch):
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [{"id": 7, "name": "F", "url": "https://e.com/raced"}],
            "accounts": {section: [] for section in import_export.ACCOUNT_TYPES},
            "echoes": [],
        }
        real_clamp = import_export._clamp_poll

        def clamp_and_race(db, uid, poll_interval):
            # Runs after the import's dedup SELECT and before its INSERT:
            # simulate a concurrent manual add winning the race.
            with get_db() as db2:
                db2.execute(
                    "INSERT INTO feeds (name, url, user_id)"
                    " VALUES ('Racer', 'https://e.com/raced', 1)"
                )
            return real_clamp(db, uid, poll_interval)

        monkeypatch.setattr(import_export, "_clamp_poll", clamp_and_race)
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            rows = db.execute(
                "SELECT id, name FROM feeds WHERE url = 'https://e.com/raced'"
            ).fetchall()
        assert len(rows) == 1  # only the concurrent row survives
        assert rows[0]["name"] == "Racer"
        assert summary["added_feeds"] == 1  # mapped, not crashed

    def test_account_race_maps_onto_survivor(self, temp_db, monkeypatch):
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [],
            "accounts": {
                "mastodon": [{
                    "id": 9, "name": "A", "username": "alice",
                    "instance": "https://m.example", "access_token": "tok",
                }]
            },
            "echoes": [],
        }
        real_existing = import_export._existing_account_id

        def existing_and_race(db, uid, section, account):
            found = real_existing(db, uid, section, account)
            if found is None and section == "mastodon":
                # Runs after the import's dedup SELECT and before its
                # INSERT: simulate a concurrent connect winning the race.
                with get_db() as db2:
                    db2.execute(
                        "INSERT INTO accounts (name, username, instance,"
                        " access_token, user_id)"
                        " VALUES ('Racer', 'alice', 'https://m.example',"
                        " 'racer-token', 1)"
                    )
            return found

        monkeypatch.setattr(import_export, "_existing_account_id", existing_and_race)
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            rows = db.execute(
                "SELECT id, name, access_token FROM accounts"
                " WHERE username = 'alice'"
            ).fetchall()
        assert len(rows) == 1  # only the concurrent row survives
        assert rows[0]["name"] == "Racer"
        assert summary["added_accounts"] == 1  # mapped, not crashed

    def test_import_skips_malformed_and_disallowed_echo_templates(self, temp_db):
        payload = {
            "format": "feedecho-export",
            "version": 1,
            "feeds": [
                {"id": 1, "name": "Feed A", "url": "https://a.example/rss"},
                {"id": 2, "name": "Feed B", "url": "https://b.example/rss"},
                {"id": 3, "name": "Feed C", "url": "https://c.example/rss"},
                {"id": 4, "name": "Feed D", "url": "https://d.example/rss"},
            ],
            "accounts": {
                "mastodon": [{
                    "id": 10, "name": "M", "username": "alice",
                    "instance": "https://m.example", "access_token": "tok",
                }],
            },
            "echoes": [
                {
                    "feed_id": 1, "destination_type": "mastodon", "destination_id": 10,
                    "template": "{{ title }} {{ link }}",
                },
                {
                    "feed_id": 2, "destination_type": "mastodon", "destination_id": 10,
                    "template": "{% if title %}unclosed",
                },
                {
                    "feed_id": 3, "destination_type": "mastodon", "destination_id": 10,
                    "template": "{{ (2 ** 100000) > 0 }}",
                },
                {
                    "feed_id": 4, "destination_type": "mastodon", "destination_id": 10,
                    "template": (
                        "{% for a in tags %}{% for b in tags %}{% for c in tags %}"
                        "{{ a }}{% endfor %}{% endfor %}{% endfor %}"
                    ),
                },
            ],
        }
        with get_db() as db:
            summary = import_export.import_data(db, 1, payload)
            rows = db.execute("SELECT template FROM echoes").fetchall()
        assert summary["added_echoes"] == 1
        assert summary["skipped_echoes"] == 3
        assert [r["template"] for r in rows] == ["{{ title }} {{ link }}"]


