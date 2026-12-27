"""Tests for shared echo form validation and ownership checks in add_echo/edit_echo."""

import pytest
from fastapi.testclient import TestClient

import database


@pytest.fixture
def client(db_tmp, monkeypatch):
    """Single-mode TestClient (no auth gate)."""
    import app as app_module

    monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(app_module.settings, "MULTI", False)
    return TestClient(app_module.app)


def _seed_feed_account_and_echo():
    with database.get_db() as db:
        db.execute("INSERT INTO feeds (name, url) VALUES ('f', 'https://e.com/feed')")
        db.execute(
            "INSERT INTO accounts (name, username, instance, access_token)"
            " VALUES ('m', 'u', 'https://example.com', 'tok')"
        )
        db.execute(
            """INSERT INTO echoes (feed_id, destination_type, destination_id, template,
                                   visibility, filter_keywords, filter_mode,
                                   content_warning, attach_image, render_html,
                                   use_markdown, delivery_mode, enabled)
               VALUES (1, 'mastodon', 1, '{{ title }}', 'public', '', 'exclude', '', 0, 0,
                       0, 'instant', 1)"""
        )


MISSING_DEST_ID_CASES = [
    ("mastodon", "account_id"),
    ("email", "email_account_id"),
    ("bluesky", "bluesky_account_id"),
    ("microblog", "microblog_account_id"),
    ("matrix", "matrix_account_id"),
    ("discord", "discord_account_id"),
    ("telegram", "telegram_account_id"),
    ("webhook", "webhook_account_id"),
    ("github", "github_account_id"),
    ("tumblr", "tumblr_account_id"),
]


def _direct_echo_kwargs(**overrides):
    defaults = {
        "destination_type": "mastodon",
        "account_id": None,
        "email_account_id": None,
        "bluesky_account_id": None,
        "microblog_account_id": None,
        "matrix_account_id": None,
        "discord_account_id": None,
        "telegram_account_id": None,
        "webhook_account_id": None,
        "github_account_id": None,
        "github_path": "",
        "github_commit": "",
        "tumblr_account_id": None,
        "tumblr_state": "published",
        "tumblr_tags": "",
        "template": "{{ title }} {{ link }}",
        "visibility": "public",
        "filter_keywords": "",
        "filter_mode": "exclude",
        "content_warning": "",
        "attach_image": "",
        "render_html": "",
        "use_markdown": "",
        "delivery_mode": "instant",
        "drip_limit": 0,
        "enabled": "",
    }
    defaults.update(overrides)
    return defaults


class TestEchoValidationParity:
    @pytest.mark.parametrize("endpoint", ["/api/echoes", "/api/echoes/1/edit"])
    @pytest.mark.parametrize("dest_type,field_name", MISSING_DEST_ID_CASES)
    def test_missing_destination_id_rejected(self, client, endpoint, dest_type, field_name):
        _seed_feed_account_and_echo()
        resp = client.post(
            endpoint,
            data={"feed_id": "1", "destination_type": dest_type},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == f"{field_name} required for {dest_type} destination"

    @pytest.mark.parametrize("endpoint", ["/api/echoes", "/api/echoes/1/edit"])
    @pytest.mark.parametrize(
        "overrides,expected_detail",
        [
            ({"destination_type": "invalid"}, "Invalid destination type"),
            ({"visibility": "secret"}, "Invalid visibility"),
            ({"filter_mode": "maybe"}, "Invalid filter mode"),
            ({"delivery_mode": "later"}, "Invalid delivery mode"),
            (
                {"destination_type": "mastodon", "delivery_mode": "digest"},
                "Digest mode is only available for email destinations",
            ),
            ({"drip_limit": "-1"}, "Drip limit must be between 0 and 1000"),
            ({"drip_limit": "1001"}, "Drip limit must be between 0 and 1000"),
        ],
    )
    def test_invalid_enums_and_bounds_rejected(self, client, endpoint, overrides, expected_detail):
        _seed_feed_account_and_echo()
        data = {
            "feed_id": "1",
            "destination_type": "mastodon",
            "account_id": "1",
            **overrides,
        }
        resp = client.post(endpoint, data=data, follow_redirects=False)
        assert resp.status_code == 400
        assert resp.json()["detail"] == expected_detail

    def test_edit_echo_checks_echo_existence_before_feed_or_destination(self, client):
        import asyncio
        from fastapi import HTTPException
        from starlette.requests import Request
        import app as app_module

        resp = client.post(
            "/api/echoes/999/edit",
            data={
                "feed_id": "888",
                "destination_type": "mastodon",
                "account_id": "777",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 404

        req = Request({"type": "http", "headers": []})
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                app_module.edit_echo(
                    request=req,
                    echo_id=999,
                    feed_id=888,
                    **_direct_echo_kwargs(account_id=777),
                )
            )
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Echo not found"

    @pytest.mark.parametrize("endpoint", ["/api/echoes", "/api/echoes/1/edit"])
    def test_missing_feed_returns_404_feed_not_found(self, client, endpoint):
        import asyncio
        from fastapi import HTTPException
        from starlette.requests import Request
        import app as app_module

        _seed_feed_account_and_echo()
        resp = client.post(
            endpoint,
            data={
                "feed_id": "999",
                "destination_type": "mastodon",
                "account_id": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 404

        req = Request({"type": "http", "headers": []})
        with pytest.raises(HTTPException) as exc_info:
            if endpoint == "/api/echoes":
                asyncio.run(
                    app_module.add_echo(
                        request=req,
                        feed_id=999,
                        return_to="/echoes",
                        **_direct_echo_kwargs(account_id=1),
                    )
                )
            else:
                asyncio.run(
                    app_module.edit_echo(
                        request=req,
                        echo_id=1,
                        feed_id=999,
                        **_direct_echo_kwargs(account_id=1),
                    )
                )
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Feed not found"

    @pytest.mark.parametrize("endpoint", ["/api/echoes", "/api/echoes/1/edit"])
    def test_missing_destination_returns_404_destination_not_found(self, client, endpoint):
        import asyncio
        from fastapi import HTTPException
        from starlette.requests import Request
        import app as app_module

        _seed_feed_account_and_echo()
        resp = client.post(
            endpoint,
            data={
                "feed_id": "1",
                "destination_type": "mastodon",
                "account_id": "999",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 404

        req = Request({"type": "http", "headers": []})
        with pytest.raises(HTTPException) as exc_info:
            if endpoint == "/api/echoes":
                asyncio.run(
                    app_module.add_echo(
                        request=req,
                        feed_id=1,
                        return_to="/echoes",
                        **_direct_echo_kwargs(account_id=999),
                    )
                )
            else:
                asyncio.run(
                    app_module.edit_echo(
                        request=req,
                        echo_id=1,
                        feed_id=1,
                        **_direct_echo_kwargs(account_id=999),
                    )
                )
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Destination not found"

    @pytest.mark.parametrize("endpoint", ["/api/echoes", "/api/echoes/1/edit"])
    def test_github_clamps_digest_and_attach_image(self, client, endpoint):
        _seed_feed_account_and_echo()
        with database.get_db() as db:
            db.execute(
                """INSERT INTO github_accounts (name, repo, branch, token)
                   VALUES ('gh', 'octo/blog', 'main', 'tok')"""
            )
        resp = client.post(
            endpoint,
            data={
                "feed_id": "1",
                "destination_type": "github",
                "github_account_id": "1",
                "github_path": "posts/{{ title | slug }}.md",
                "delivery_mode": "digest",
                "attach_image": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        with database.get_db() as db:
            row = db.execute("SELECT delivery_mode, attach_image FROM echoes ORDER BY id DESC LIMIT 1").fetchone()
        assert row["delivery_mode"] == "instant"
        assert row["attach_image"] == 0
