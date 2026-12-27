"""Tests for template preview endpoint and echo form template validation."""

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from database import get_db, init_db
from feed_parser import SSRFError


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
    return TestClient(app_module.app)


def _seed_feed(name="Example Feed", url="https://example.com/feed.xml"):
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO feeds (name, url) VALUES (?, ?)", (name, url)
        )
        return cursor.lastrowid


def _seed_account(username="test"):
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO accounts (name, username, instance, access_token)"
            " VALUES ('Test', ?, 'https://example.com', 'tok')",
            (username,),
        )
        return cursor.lastrowid


def _seed_echo(feed_id, template="{{ title }} {{ link }}", destination_type="mastodon"):
    account_id = _seed_account()
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO echoes (feed_id, destination_type, destination_id, template)"
            " VALUES (?, ?, ?, ?)",
            (feed_id, destination_type, account_id, template),
        )
        return cursor.lastrowid


def _fake_feed_data(n=5):
    return {
        "title": "Example",
        "type": "rss",
        "items": [
            {
                "id": f"item-{i}",
                "title": f"Post {i}",
                "link": f"https://example.com/{i}",
                "summary": f"Summary {i}",
                "author": "",
                "date": "2024-01-15T09:30:00Z",
                "tags": [],
                "image_url": "",
            }
            for i in range(n)
        ],
    }


class TestPreviewEndpoint:
    def test_preview_renders_latest_items(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(2))

        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }} {{ link }}", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert len(body["items"]) == 2
        assert body["items"][0]["title"] == "Post 0"
        assert body["items"][0]["rendered"] == "Post 0 https://example.com/0"

    def test_preview_caps_at_three_items(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(5))

        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }}", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 200
        assert len(resp.json()["items"]) == 3

    def test_preview_includes_feed_name(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed(name="Named Feed")
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(1))

        resp = client.post(
            "/api/preview",
            data={"template": "{{ feed_name }}: {{ title }}", "feed_id": str(feed_id)},
        )
        assert resp.json()["items"][0]["rendered"] == "Named Feed: Post 0"

    def test_preview_bad_template_returns_400(self, client):
        feed_id = _seed_feed()
        resp = client.post(
            "/api/preview",
            data={"template": "{% if summary %}broken", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 400
        assert "Template syntax error" in resp.json()["error"]

    def test_preview_sandbox_violation_returns_400(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(1))

        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ item.__class__.__mro__ }}",
                "feed_id": str(feed_id),
            },
        )
        assert resp.status_code == 400
        assert "Render error" in resp.json()["error"]

    def test_preview_unknown_feed_404(self, client):
        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }}", "feed_id": "9999"},
        )
        assert resp.status_code == 404

    def test_preview_feed_fetch_failure(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()

        def boom(url):
            raise SSRFError("blocked")

        monkeypatch.setattr(app_module, "fetch_feed", boom)

        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }}", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 400

    def test_preview_empty_feed(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: {"items": []})

        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }}", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 200
        assert resp.json()["items"] == []

    def test_preview_backwards_compatible_without_optional_params(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(1))

        resp = client.post(
            "/api/preview",
            data={"template": "{{ title }}", "feed_id": str(feed_id)},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["destination_type"] is None
        assert body["limit"] is None
        item = body["items"][0]
        assert item["rendered"] == "Post 0"
        assert item["length"] == len("Post 0")
        assert item["limit"] is None
        assert item["unit"] == "chars"
        assert item["over_limit"] is False
        assert item["truncated_preview"] is None
        assert item["filtered"] is False
        assert item["filter_reason"] is None

    def test_preview_bluesky_graphemes_and_truncation(self, client, monkeypatch):
        import app as app_module
        import bluesky

        feed_id = _seed_feed()
        # Family emoji (multi-codepoint ZWJ) counts as 1 grapheme cluster
        family_emoji = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
        short_summary = f"Short update {family_emoji}"
        long_summary = "Word " * 75  # > 300 graphemes
        feed_data = {
            "title": "Blog",
            "type": "rss",
            "items": [
                {
                    "id": "1",
                    "title": "Short Post",
                    "link": "https://example.com/short",
                    "summary": short_summary,
                    "author": "Alex",
                    "date": "2024-01-15T09:30:00Z",
                    "tags": [],
                    "image_url": "",
                },
                {
                    "id": "2",
                    "title": "Long Post",
                    "link": "https://example.com/long",
                    "summary": long_summary,
                    "author": "Alex",
                    "date": "2024-01-15T09:30:00Z",
                    "tags": [],
                    "image_url": "",
                },
            ],
        }
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: feed_data)

        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ title }} - {{ summary }} {{ link }}",
                "feed_id": str(feed_id),
                "destination_type": "bluesky",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["destination_type"] == "bluesky"
        assert body["limit"] == 300
        assert body["unit"] == "graphemes"

        first, second = body["items"]
        assert first["unit"] == "graphemes"
        assert first["limit"] == 300
        assert first["over_limit"] is False
        assert first["truncated_preview"] is None
        # Grapheme length is strictly smaller than UTF-16/codepoint length because of ZWJ emoji
        assert first["length"] == len(bluesky._grapheme_clusters(first["rendered"]))
        assert first["length"] < len(first["rendered"])

        assert second["unit"] == "graphemes"
        assert second["limit"] == 300
        assert second["over_limit"] is True
        expected_trunc = bluesky.truncate_graphemes(
            second["rendered"], 300, max_bytes=bluesky.MAX_POST_BYTES
        )
        assert second["truncated_preview"] == expected_trunc
        assert len(bluesky._grapheme_clusters(second["truncated_preview"])) <= 300
        assert "https://example.com/long" in second["truncated_preview"]

    @pytest.mark.parametrize(
        "dest_type,expected_limit",
        [
            ("mastodon", 500),
            ("discord", 2000),
            ("telegram", 4096),
        ],
    )
    def test_preview_char_limited_destinations(
        self, client, monkeypatch, dest_type, expected_limit
    ):
        import app as app_module
        import discord
        from utils import truncate_chars

        feed_id = _seed_feed()
        long_text = "x" * (expected_limit + 50)
        feed_data = {
            "title": "Feed",
            "type": "rss",
            "items": [
                {
                    "id": "1",
                    "title": "Under Limit",
                    "link": "https://example.com/ok",
                    "summary": "Brief",
                    "tags": [],
                },
                {
                    "id": "2",
                    "title": "Over Limit",
                    "link": "https://example.com/over",
                    "summary": long_text,
                    "tags": [],
                },
            ],
        }
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: feed_data)

        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ summary }} {{ link }}",
                "feed_id": str(feed_id),
                "destination_type": dest_type,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["limit"] == expected_limit
        assert body["unit"] == "chars"

        under, over = body["items"]
        assert under["over_limit"] is False
        assert under["truncated_preview"] is None
        assert under["length"] == len(under["rendered"])

        assert over["over_limit"] is True
        assert over["limit"] == expected_limit
        assert over["unit"] == "chars"
        expected_trunc = (
            discord.truncate_content(over["rendered"])
            if dest_type == "discord"
            else truncate_chars(over["rendered"], expected_limit)
        )
        assert over["truncated_preview"] == expected_trunc
        assert len(over["truncated_preview"]) <= expected_limit

    def test_preview_uncapped_destination(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: _fake_feed_data(1))

        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ title }} {{ link }}",
                "feed_id": str(feed_id),
                "destination_type": "microblog",
            },
        )
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert item["limit"] is None
        assert item["unit"] == "chars"
        assert item["over_limit"] is False
        assert item["truncated_preview"] is None

    def test_preview_keyword_filters_exclude_and_include(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        feed_data = {
            "title": "Feed",
            "type": "rss",
            "items": [
                {
                    "id": "1",
                    "title": "Regular Update",
                    "link": "https://example.com/1",
                    "summary": "Nothing secret here",
                    "tags": ["news"],
                },
                {
                    "id": "2",
                    "title": "Spoiler: Finale Recap",
                    "link": "https://example.com/2",
                    "summary": "Big twist",
                    "tags": ["tv"],
                },
                {
                    "id": "3",
                    "title": "Work in progress",
                    "link": "https://example.com/3",
                    "summary": "Still writing",
                    "tags": ["draft"],
                },
            ],
        }
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: feed_data)

        # Exclude mode
        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ title }}",
                "feed_id": str(feed_id),
                "destination_type": "bluesky",
                "filter_keywords": "spoiler, tag:draft",
                "filter_mode": "exclude",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["has_filter"] is True
        normal, spoiler, draft = body["items"]
        assert normal["filtered"] is False
        assert normal["filter_reason"] is None
        assert spoiler["filtered"] is True
        assert spoiler["filter_reason"] == 'matched "spoiler"'
        assert draft["filtered"] is True
        assert draft["filter_reason"] == 'matched tag "draft"'

        # Include mode
        resp_inc = client.post(
            "/api/preview",
            data={
                "template": "{{ title }}",
                "feed_id": str(feed_id),
                "filter_keywords": "tag:news",
                "filter_mode": "include",
            },
        )
        assert resp_inc.status_code == 200
        inc_normal, inc_spoiler, inc_draft = resp_inc.json()["items"]
        assert inc_normal["filtered"] is False
        assert inc_normal["filter_reason"] is None
        assert inc_spoiler["filtered"] is True
        assert inc_spoiler["filter_reason"] == "no include keyword matched"
        assert inc_draft["filtered"] is True
        assert inc_draft["filter_reason"] == "no include keyword matched"


class TestEchoesVariableChipsMarkup:
    def test_echoes_page_renders_variable_chips_and_more_toggle(self, client):
        import html as html_lib
        from template_engine import available_variables

        _seed_feed()
        _seed_account()
        resp = client.get("/echoes")
        assert resp.status_code == 200
        raw_html = resp.text
        unescaped = html_lib.unescape(raw_html)
        for primary in (
            "{{ title }}",
            "{{ link }}",
            "{{ summary }}",
            "{{ author }}",
            "{{ hashtags }}",
            "{{ date_short }}",
        ):
            assert f'data-var="{primary}"' in unescaped
        assert 'class="template-var-more-btn"' in raw_html
        assert 'id="template-var-chips-html"' in raw_html
        # Every variable from available_variables() is present as a clickable chip
        for entry in available_variables():
            assert f'data-var="{entry["var"]}"' in unescaped


class TestEchoFormValidation:
    def _mastodon_form(self, feed_id, account_id, template):
        return {
            "feed_id": str(feed_id),
            "destination_type": "mastodon",
            "account_id": str(account_id),
            "template": template,
        }

    def test_add_echo_rejects_bad_template(self, client):
        feed_id = _seed_feed()
        account_id = _seed_account()
        resp = client.post(
            "/api/echoes",
            data=self._mastodon_form(feed_id, account_id, "{% if summary %}broken"),
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "Template error" in resp.json()["detail"]

    def test_add_echo_accepts_valid_template(self, client):
        feed_id = _seed_feed()
        account_id = _seed_account()
        resp = client.post(
            "/api/echoes",
            data=self._mastodon_form(feed_id, account_id, "{{ title }} - {{ link }}"),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        with get_db() as db:
            row = db.execute(
                "SELECT template FROM echoes WHERE feed_id = ?", (feed_id,)
            ).fetchone()
        assert row["template"] == "{{ title }} - {{ link }}"

    def test_add_echo_bad_template_inserts_nothing(self, client):
        feed_id = _seed_feed()
        account_id = _seed_account()
        client.post(
            "/api/echoes",
            data=self._mastodon_form(feed_id, account_id, "{% if summary %}broken"),
            follow_redirects=False,
        )
        with get_db() as db:
            rows = db.execute(
                "SELECT COUNT(*) AS n FROM echoes WHERE feed_id = ?", (feed_id,)
            ).fetchone()
        assert rows["n"] == 0

    def test_edit_echo_rejects_bad_template(self, client):
        feed_id = _seed_feed()
        echo_id = _seed_echo(feed_id)
        account_id = _seed_account(username="test2")
        form = self._mastodon_form(feed_id, account_id, "{% if summary %}broken")
        form["echo_id"] = str(echo_id)
        resp = client.post(
            f"/api/echoes/{echo_id}/edit",
            data=form,
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "Template error" in resp.json()["detail"]


class TestStartupRevalidation:
    def test_logs_warning_for_broken_stored_template(self, client, caplog):
        import logging

        import app as app_module

        feed_id = _seed_feed()
        with get_db() as db:
            db.execute(
                "INSERT INTO echoes (feed_id, destination_type, destination_id, template)"
                " VALUES (?, 'mastodon', ?, ?)",
                (feed_id, _seed_account(), "{% if summary %}broken"),
            )

        with caplog.at_level(logging.WARNING):
            app_module._revalidate_stored_templates()

        assert any(
            "no longer parses" in record.message for record in caplog.records
        )

    def test_no_warning_for_valid_stored_template(self, client, caplog):
        import logging

        import app as app_module

        _seed_echo(_seed_feed())

        with caplog.at_level(logging.WARNING):
            app_module._revalidate_stored_templates()

        assert not any(
            "no longer parses" in record.message for record in caplog.records
        )


class TestBlueskyRichPreview:
    def test_bluesky_preview_renders_content_html_as_plain_text(self, client, monkeypatch):
        import app as app_module

        feed_id = _seed_feed()
        feed_data = {
            "title": "Feed",
            "type": "rss",
            "items": [
                {
                    "id": "rich-1",
                    "title": "Rich Post",
                    "link": "https://example.com/rich",
                    "summary": "Check docs",
                    "content_html": '<p>Read <a href="https://example.com/docs">the docs</a> now.</p>',
                    "tags": [],
                }
            ],
        }
        monkeypatch.setattr(app_module, "fetch_feed", lambda url: feed_data)

        resp = client.post(
            "/api/preview",
            data={
                "template": "{{ content_html }}",
                "feed_id": str(feed_id),
                "destination_type": "bluesky",
            },
        )
        assert resp.status_code == 200
        rendered = resp.json()["items"][0]["rendered"]
        assert "<p>" not in rendered
        assert "<a " not in rendered
        assert "the docs" in rendered
