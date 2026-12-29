"""Tests for the Tumblr destination.

Covers:
- tumblr.py: normalize_state, parse_tags, token_needs_refresh,
  build_npf_blocks (plain text + auto-linked URLs + HTML-to-NPF rich blocks),
  OAuth 2.0 get_authorize_url / exchange_code / refresh_access_token /
  fetch_user_blogs / test_connection, create_post (JSON + multipart image
  upload + error mapping for 401, 403/8023, 404, 400/422, 429, 5xx).
- scheduler._send_tumblr: happy path with post_url, proactive token refresh +
  sibling blog token sync, reactive 401 refresh in while-loop, claim guard
  ordering, image attachment + degradation, permanent vs transient failures,
  token hygiene in error messages.
- app.py: /oauth/tumblr/connect, /oauth/tumblr/callback (multi-blog discovery,
  cross-provider state replay rejection, plan destination cap, reconnect
  upsert), /api/tumblr-accounts/{id}/test & /delete (dependent echo guard),
  echo create/edit (state/tags validation, non-tumblr clearing, digest
  rejection), dashboard/history/accounts/echoes rendering, Reader Compose
  picker inclusion, token hygiene (never rendered in HTML).
- import_export.py: round-trip encryption/decryption, dedup on blog_uuid,
  echo tumblr_state / tumblr_tags preservation & non-tumblr clearing.
"""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import auth
import database
import import_export
import oauth
import scheduler
import security
import settings
import tumblr
from app import OAUTH_SESSION_COOKIE, app
from database import get_db

UID = 5
TEST_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def _isolated_db(db_tmp, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "CREDENTIAL_KEY", "")
    security._credential_fernet = None
    security._credential_fernet_key = None
    return db_tmp


def _fake_resp(status: int, body=None, headers=None) -> httpx.Response:
    req = httpx.Request("POST", "https://api.tumblr.com/v2/test")
    if isinstance(body, (dict, list)):
        return httpx.Response(status, json=body, headers=headers or {}, request=req)
    return httpx.Response(status, text=body or "", headers=headers or {}, request=req)


def _configure_tumblr_oauth(monkeypatch):
    monkeypatch.setattr(settings, "TUMBLR_CLIENT_ID", "tumblr-client-id-123")
    monkeypatch.setattr(settings, "TUMBLR_CLIENT_SECRET", "tumblr-client-secret-456")
    monkeypatch.setattr(
        settings, "TUMBLR_CALLBACK_URL", "https://feedecho.example/oauth/tumblr/callback"
    )


def _insert_tumblr_account(
    *,
    name="My Blog",
    blog_name="myblog",
    blog_uuid="t:abc123",
    blog_url="https://myblog.tumblr.com/",
    tumblr_user="myuser",
    access_token="tb_access_secret_value",
    refresh_token="tb_refresh_secret_value",
    token_expires_at="2099-01-01 00:00:00",
    user_id=1,
) -> int:
    with get_db() as db:
        db.execute(
            """INSERT INTO tumblr_accounts
               (name, blog_name, blog_uuid, blog_url, tumblr_user,
                access_token, refresh_token, token_expires_at, user_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                blog_name,
                blog_uuid,
                blog_url,
                tumblr_user,
                security.encrypt_secret(access_token),
                security.encrypt_secret(refresh_token) if refresh_token else "",
                token_expires_at,
                user_id,
            ),
        )
        return db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


_feed_seq = iter(range(10_000))


def _insert_feed(user_id=1, name="Test Feed") -> int:
    with get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)",
            (name, f"https://example.com/tumblr-feed-{next(_feed_seq)}.xml", user_id),
        )
        return db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def _insert_tumblr_echo(
    account_id: int,
    *,
    feed_id: int | None = None,
    template: str = "{{ title }}\n\n{{ link }}",
    tumblr_state: str = "published",
    tumblr_tags: str = "",
    attach_image: int = 0,
    user_id: int = 1,
) -> int:
    if feed_id is None:
        feed_id = _insert_feed(user_id=user_id)
    with get_db() as db:
        db.execute(
            """INSERT INTO echoes
               (feed_id, destination_type, destination_id, template, visibility,
                filter_mode, delivery_mode, attach_image, tumblr_state, tumblr_tags, user_id)
               VALUES (?, 'tumblr', ?, ?, 'public', 'exclude', 'instant', ?, ?, ?, ?)""",
            (feed_id, account_id, template, attach_image, tumblr_state, tumblr_tags, user_id),
        )
        return db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


SAMPLE_ITEM = {
    "id": "item-1",
    "title": "Hello Tumblr",
    "link": "https://example.com/posts/1",
    "summary": "A short summary.",
    "content": "Plain text body.",
    "content_html": "<h1>Big Title</h1><p>Check <strong>bold</strong> and <a href='https://example.com/docs'>the docs</a>!</p><blockquote>Quoted line</blockquote><ul><li>One</li><li>Two</li></ul>",
    "content_link": "",
    "author": "Jason",
    "date": "2026-01-15T09:30:00Z",
    "tags": ["rss", "indieweb", "RSS"],
    "image_url": "",
    "image_alt": "",
}


# ── Unit tests: tumblr.py ────────────────────────────────────────────────────


class TestTumblrHelpers:
    def test_normalize_state(self):
        assert tumblr.normalize_state("") == "published"
        assert tumblr.normalize_state("  DRAFT ") == "draft"
        assert tumblr.normalize_state("queue") == "queue"
        assert tumblr.normalize_state("private") == "private"
        with pytest.raises(ValueError):
            tumblr.normalize_state("unlisted")

    def test_parse_tags_cleans_dedups_and_caps(self):
        assert tumblr.parse_tags("") == ""
        assert tumblr.parse_tags(" #RSS , blog, rss ,  , #IndieWeb ") == "RSS,blog,IndieWeb"
        many = ",".join(f"tag{i}" for i in range(40))
        parsed = tumblr.parse_tags(many).split(",")
        assert len(parsed) == tumblr.MAX_TAGS
        long_tag = "a" * 200
        assert len(tumblr.parse_tags(long_tag)) == tumblr.MAX_TAG_CHARS

    def test_token_needs_refresh(self):
        assert tumblr.token_needs_refresh(None) is True
        assert tumblr.token_needs_refresh("") is True
        soon = (datetime.now(timezone.utc) + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
        assert tumblr.token_needs_refresh(soon) is True
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        assert tumblr.token_needs_refresh(later) is False

    def test_build_npf_blocks_plain_with_autolinks(self):
        blocks = tumblr.build_npf_blocks(
            "Hello world.\n\nVisit https://example.com/a?b=1, please!"
        )
        assert len(blocks) == 2
        assert blocks[0] == {"type": "text", "text": "Hello world."}
        assert blocks[1]["text"] == "Visit https://example.com/a?b=1, please!"
        fmt = blocks[1]["formatting"]
        assert len(fmt) == 1
        assert fmt[0]["type"] == "link"
        assert fmt[0]["url"] == "https://example.com/a?b=1"
        assert blocks[1]["text"][fmt[0]["start"]:fmt[0]["end"]] == "https://example.com/a?b=1"

    def test_build_npf_blocks_rich_html(self):
        blocks = tumblr.build_npf_blocks(SAMPLE_ITEM["content_html"], rich=True)
        assert blocks[0] == {"type": "text", "subtype": "heading1", "text": "Big Title"}
        p = blocks[1]
        assert p["text"] == "Check bold and the docs!"
        by_type = {f["type"]: f for f in p["formatting"]}
        assert p["text"][by_type["bold"]["start"]:by_type["bold"]["end"]] == "bold"
        assert p["text"][by_type["link"]["start"]:by_type["link"]["end"]] == "the docs"
        assert by_type["link"]["url"] == "https://example.com/docs"
        assert blocks[2] == {"type": "text", "subtype": "indented", "text": "Quoted line"}
        assert blocks[3] == {"type": "text", "subtype": "unordered-list-item", "text": "One"}
        assert blocks[4] == {"type": "text", "subtype": "unordered-list-item", "text": "Two"}


class TestTumblrAPI:
    def test_exchange_code_and_refresh(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        calls = []

        def fake_req(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return _fake_resp(
                200,
                {
                    "access_token": "tok-new",
                    "refresh_token": "ref-new",
                    "expires_in": 2520,
                    "token_type": "bearer",
                },
            )

        monkeypatch.setattr(tumblr, "pinned_request", fake_req)
        res = tumblr.exchange_code("code-1", "https://feedecho.example/oauth/tumblr/callback")
        assert res["access_token"] == "tok-new"
        assert res["refresh_token"] == "ref-new"
        assert res["expires_at"]
        assert calls[0][1] == tumblr.TOKEN_URL
        assert calls[0][2]["data"]["grant_type"] == "authorization_code"

        res2 = tumblr.refresh_access_token("ref-old")
        assert res2["access_token"] == "tok-new"
        assert res2["refresh_token"] == "ref-new"
        assert calls[1][2]["data"]["grant_type"] == "refresh_token"

    def test_refresh_revoked_raises_auth_error(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        monkeypatch.setattr(
            tumblr,
            "pinned_request",
            lambda *a, **kw: _fake_resp(400, {"error": "invalid_grant"}),
        )
        with pytest.raises(tumblr.TumblrAuthError):
            tumblr.refresh_access_token("revoked-ref")

    def test_fetch_user_blogs(self, monkeypatch):
        monkeypatch.setattr(
            tumblr,
            "pinned_request",
            lambda *a, **kw: _fake_resp(
                200,
                {
                    "meta": {"status": 200, "msg": "OK"},
                    "response": {
                        "user": {
                            "name": "alice",
                            "blogs": [
                                {
                                    "uuid": "t:111",
                                    "name": "aliceblog",
                                    "title": "Alice's Blog",
                                    "url": "https://aliceblog.tumblr.com/",
                                },
                                {
                                    "uuid": "t:222",
                                    "name": "sideblog",
                                    "title": "",
                                    "url": "https://sideblog.tumblr.com/",
                                },
                            ],
                        }
                    },
                },
            ),
        )
        user, blogs = tumblr.fetch_user_blogs("tok")
        assert user == "alice"
        assert len(blogs) == 2
        assert blogs[0]["uuid"] == "t:111"
        assert blogs[0]["title"] == "Alice's Blog"
        assert blogs[1]["title"] == "sideblog"

    def test_create_post_json_and_multipart(self, monkeypatch):
        captured = []

        def fake_req(method, url, **kwargs):
            captured.append((method, url, kwargs))
            return _fake_resp(
                201,
                {
                    "meta": {"status": 201, "msg": "Created"},
                    "response": {
                        "id_string": "9876543210",
                        "state": "published",
                    },
                },
            )

        monkeypatch.setattr(tumblr, "pinned_request", fake_req)

        # JSON-only post
        blocks = tumblr.build_npf_blocks("Hello Tumblr")
        res = tumblr.create_post(
            "tok",
            "t:111",
            blocks,
            state="draft",
            tags="news, indieweb",
            source_url="https://example.com/1",
            blog_url="https://aliceblog.tumblr.com/",
        )
        assert res["id"] == "9876543210"
        assert res["post_url"] == "https://aliceblog.tumblr.com/post/9876543210"
        body = captured[0][2]["json"]
        assert body["state"] == "draft"
        assert body["tags"] == "news,indieweb"
        assert body["source_url"] == "https://example.com/1"

        # Multipart with images
        res2 = tumblr.create_post(
            "tok",
            "t:111",
            blocks,
            media_files=[(b"\xff\xd8\xff", "image/jpeg", "A sunset photo")],
            blog_url="https://aliceblog.tumblr.com/",
        )
        assert res2["id"] == "9876543210"
        files = captured[1][2]["files"]
        assert files[0][0] == "json"
        mp_payload = json.loads(files[0][1][1])
        assert mp_payload["content"][-1] == {
            "type": "image",
            "media": [{"type": "image/jpeg", "identifier": "img_0"}],
            "alt_text": "A sunset photo",
        }
        assert files[1][0] == "img_0"
        assert files[1][1][1] == b"\xff\xd8\xff"

    @pytest.mark.parametrize(
        "status,body,exc_cls",
        [
            (401, {"errors": [{"code": 1013, "detail": "Expired"}]}, tumblr.TumblrAuthError),
            (403, {"errors": [{"code": 8023, "detail": "Daily limit"}]}, tumblr.TumblrRateLimitError),
            (403, {"errors": [{"code": 1001, "detail": "Forbidden"}]}, tumblr.TumblrAuthError),
            (404, {"meta": {"status": 404, "msg": "Not Found"}}, tumblr.TumblrNotFoundError),
            (400, {"errors": [{"code": 8001, "detail": "Bad NPF"}]}, tumblr.TumblrRejectedError),
            (429, {"meta": {"status": 429, "msg": "Limit"}}, tumblr.TumblrRateLimitError),
            (502, "Bad Gateway", tumblr.TumblrError),
        ],
    )
    def test_create_post_error_mapping(self, monkeypatch, status, body, exc_cls):
        monkeypatch.setattr(
            tumblr, "pinned_request", lambda *a, **kw: _fake_resp(status, body)
        )
        with pytest.raises(exc_cls):
            tumblr.create_post("tok", "t:111", [{"type": "text", "text": "hi"}])


# ── Scheduler dispatch tests ─────────────────────────────────────────────────


class TestTumblrScheduler:
    def _claim_row(self, echo_id: int, item_id: str = "item-1"):
        with get_db() as db:
            db.execute(
                """INSERT INTO posted_items
                   (echo_id, item_id, item_title, item_url, status, claim_token, claimed_at)
                   VALUES (?, ?, 'Hello', 'https://example.com/1', 'pending', 'claim-1', '2026-01-01 00:00:00')""",
                (echo_id, item_id),
            )
            posted_id = db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            echo = db.execute("SELECT * FROM echoes WHERE id = ?", (echo_id,)).fetchone()
        return echo, posted_id

    def test_send_tumblr_success_with_tags_and_post_url(self, monkeypatch):
        acc_id = _insert_tumblr_account()
        echo_id = _insert_tumblr_echo(
            acc_id,
            tumblr_state="queue",
            tumblr_tags="feedecho, {{ tags | join(', ') }}",
        )
        echo, posted_id = self._claim_row(echo_id)

        sent = {}

        def fake_create(**kwargs):
            sent.update(kwargs)
            return {
                "id": "555",
                "post_url": "https://myblog.tumblr.com/post/555",
                "state": "queue",
            }

        monkeypatch.setattr(scheduler, "tumblr_create_post", fake_create)
        ok = scheduler._send_tumblr(echo, SAMPLE_ITEM, "Hello Tumblr\n\nhttps://example.com/posts/1", acc_id, posted_id, "claim-1")
        assert ok is True
        assert sent["state"] == "queue"
        assert "feedecho" in sent["tags"] and "indieweb" in sent["tags"]
        assert sent["source_url"] == "https://example.com/posts/1"
        with get_db() as db:
            row = db.execute("SELECT status, post_url FROM posted_items WHERE id = ?", (posted_id,)).fetchone()
        assert row["status"] == "success"
        assert row["post_url"] == "https://myblog.tumblr.com/post/555"

    def test_proactive_refresh_syncs_sibling_blogs(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        acc1 = _insert_tumblr_account(
            name="Primary",
            blog_name="primary",
            blog_uuid="t:1",
            tumblr_user="shareduser",
            access_token="expired-tok",
            refresh_token="old-ref",
            token_expires_at="2020-01-01 00:00:00",
        )
        acc2 = _insert_tumblr_account(
            name="Secondary",
            blog_name="secondary",
            blog_uuid="t:2",
            tumblr_user="shareduser",
            access_token="expired-tok",
            refresh_token="old-ref",
            token_expires_at="2020-01-01 00:00:00",
        )
        echo_id = _insert_tumblr_echo(acc1)
        echo, posted_id = self._claim_row(echo_id)

        monkeypatch.setattr(
            scheduler,
            "tumblr_refresh_access_token",
            lambda ref: {
                "access_token": "fresh-tok",
                "refresh_token": "rotated-ref",
                "expires_at": "2099-01-01 00:00:00",
            },
        )
        used_tokens = []

        def fake_create(**kwargs):
            used_tokens.append(kwargs["access_token"])
            return {"id": "1", "post_url": "https://primary.tumblr.com/post/1", "state": "published"}

        monkeypatch.setattr(scheduler, "tumblr_create_post", fake_create)
        assert scheduler._send_tumblr(echo, SAMPLE_ITEM, "Hi", acc1, posted_id, "claim-1") is True
        assert used_tokens == ["fresh-tok"]

        with get_db() as db:
            r1 = db.execute("SELECT access_token, refresh_token FROM tumblr_accounts WHERE id = ?", (acc1,)).fetchone()
            r2 = db.execute("SELECT access_token, refresh_token FROM tumblr_accounts WHERE id = ?", (acc2,)).fetchone()
        assert security.decrypt_secret(r1["access_token"]) == "fresh-tok"
        assert security.decrypt_secret(r1["refresh_token"]) == "rotated-ref"
        assert security.decrypt_secret(r2["access_token"]) == "fresh-tok"
        assert security.decrypt_secret(r2["refresh_token"]) == "rotated-ref"

    def test_reactive_401_refreshes_and_retries_once(self, monkeypatch):
        acc_id = _insert_tumblr_account(
            access_token="stale-tok",
            refresh_token="good-ref",
            token_expires_at="2099-01-01 00:00:00",
        )
        echo_id = _insert_tumblr_echo(acc_id)
        echo, posted_id = self._claim_row(echo_id)

        calls = []

        def fake_create(**kwargs):
            calls.append(kwargs["access_token"])
            if kwargs["access_token"] == "stale-tok":
                raise tumblr.TumblrAuthError("Expired")
            return {"id": "2", "post_url": "https://myblog.tumblr.com/post/2", "state": "published"}

        monkeypatch.setattr(scheduler, "tumblr_create_post", fake_create)
        monkeypatch.setattr(
            scheduler,
            "tumblr_refresh_access_token",
            lambda ref: {
                "access_token": "refreshed-tok",
                "refresh_token": "new-ref",
                "expires_at": "2099-01-01 00:00:00",
            },
        )
        assert scheduler._send_tumblr(echo, SAMPLE_ITEM, "Hi", acc_id, posted_id, "claim-1") is True
        assert calls == ["stale-tok", "refreshed-tok"]

    def test_claim_guard_aborts_before_create_post(self, monkeypatch):
        acc_id = _insert_tumblr_account()
        echo_id = _insert_tumblr_echo(acc_id)
        echo, posted_id = self._claim_row(echo_id)

        called = []
        monkeypatch.setattr(scheduler, "tumblr_create_post", lambda **kw: called.append(kw))
        # Steal the claim before dispatch reaches create_post
        with get_db() as db:
            db.execute("UPDATE posted_items SET claim_token = 'other-worker' WHERE id = ?", (posted_id,))

        assert scheduler._send_tumblr(echo, SAMPLE_ITEM, "Hi", acc_id, posted_id, "claim-1") is False
        assert called == []

    def test_permanent_vs_transient_failure(self, monkeypatch):
        acc_id = _insert_tumblr_account(refresh_token="")
        echo_id = _insert_tumblr_echo(acc_id)
        echo, posted_id = self._claim_row(echo_id, item_id="perm-1")

        monkeypatch.setattr(
            scheduler,
            "tumblr_create_post",
            lambda **kw: (_ for _ in ()).throw(tumblr.TumblrNotFoundError("Blog deleted")),
        )
        scheduler._send_tumblr(echo, SAMPLE_ITEM, "Hi", acc_id, posted_id, "claim-1")
        with get_db() as db:
            row = db.execute("SELECT status, error_message FROM posted_items WHERE id = ?", (posted_id,)).fetchone()
        assert row["status"] == "gave_up"
        assert "tb_access_secret_value" not in (row["error_message"] or "")

        # Rate limit is transient (failed, not gave_up)
        echo2, posted_id2 = self._claim_row(echo_id, item_id="trans-1")
        monkeypatch.setattr(
            scheduler,
            "tumblr_create_post",
            lambda **kw: (_ for _ in ()).throw(tumblr.TumblrRateLimitError(60)),
        )
        scheduler._send_tumblr(echo2, SAMPLE_ITEM, "Hi", acc_id, posted_id2, "claim-1")
        with get_db() as db:
            row2 = db.execute("SELECT status FROM posted_items WHERE id = ?", (posted_id2,)).fetchone()
        assert row2["status"] == "failed"

    def test_attach_image_degrades_gracefully_on_fetch_failure(self, monkeypatch):
        acc_id = _insert_tumblr_account()
        echo_id = _insert_tumblr_echo(acc_id, attach_image=1)
        echo, posted_id = self._claim_row(echo_id)
        item_with_img = {**SAMPLE_ITEM, "image_url": "https://example.com/broken.jpg"}

        monkeypatch.setattr(scheduler, "fetch_image", lambda url: None)
        sent = {}

        def fake_create(**kwargs):
            sent.update(kwargs)
            return {"id": "9", "post_url": "https://myblog.tumblr.com/post/9", "state": "published"}

        monkeypatch.setattr(scheduler, "tumblr_create_post", fake_create)
        assert scheduler._send_tumblr(echo, item_with_img, "Text still posts", acc_id, posted_id, "claim-1") is True
        assert sent["media_files"] is None


# ── Web routes: OAuth, Accounts, Echoes, Reader Compose ──────────────────────


class TestTumblrRoutes:
    def test_oauth_connect_and_callback_connects_multiple_blogs(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        monkeypatch.setattr(
            tumblr,
            "exchange_code",
            lambda code, uri: {
                "access_token": "super-secret-access-token",
                "refresh_token": "super-secret-refresh-token",
                "expires_at": "2099-01-01 00:00:00",
            },
        )
        monkeypatch.setattr(
            tumblr,
            "fetch_user_blogs",
            lambda tok: (
                "jcrab",
                [
                    {"uuid": "t:aaa", "name": "mainblog", "title": "Main Blog", "url": "https://mainblog.tumblr.com/"},
                    {"uuid": "t:bbb", "name": "linksblog", "title": "Links", "url": "https://linksblog.tumblr.com/"},
                ],
            ),
        )

        client = TestClient(app)
        r = client.get("/oauth/tumblr/connect", follow_redirects=False)
        assert r.status_code == 302
        loc = r.headers["location"]
        assert loc.startswith(tumblr.AUTHORIZE_URL)
        qs = parse_qs(urlparse(loc).query)
        assert qs["client_id"] == ["tumblr-client-id-123"]
        assert qs["scope"] == [tumblr.SCOPES]
        state = qs["state"][0]

        r2 = client.get(
            f"/oauth/tumblr/callback?code=auth-code-xyz&state={state}",
            follow_redirects=False,
        )
        assert r2.status_code == 303
        assert r2.headers["location"] == "/accounts?status=tumblr_connected"

        with get_db() as db:
            rows = db.execute("SELECT * FROM tumblr_accounts ORDER BY blog_uuid").fetchall()
        assert len(rows) == 2
        assert rows[0]["name"] == "Main Blog"
        assert rows[1]["blog_name"] == "linksblog"

        # Token hygiene: tokens never rendered in /accounts HTML
        page = client.get("/accounts").text
        assert "Main Blog" in page
        assert "super-secret-access-token" not in page
        assert "super-secret-refresh-token" not in page

    def test_cross_provider_state_replay_rejected(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        client = TestClient(app)
        # Mint a Tumblr state
        r = client.get("/oauth/tumblr/connect", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        # Try replaying it against Mastodon's /oauth/callback
        r_masto = client.get(f"/oauth/callback?code=abc&state={state}", follow_redirects=False)
        assert r_masto.status_code == 400

        # Mint a Mastodon-style state and try replaying against Tumblr's callback
        cookie_val = "browser-session-xyz"
        masto_state = oauth._sign_state("https://mastodon.social", cookie_val, user_id=1)
        client.cookies.set(OAUTH_SESSION_COOKIE, cookie_val, path="/oauth")
        r_tb = client.get(f"/oauth/tumblr/callback?code=abc&state={masto_state}", follow_redirects=False)
        assert r_tb.status_code == 400

    def test_test_and_delete_account_with_dependent_echo_guard(self, monkeypatch):
        acc_id = _insert_tumblr_account(blog_uuid="t:ok1", blog_name="okblog")
        feed_id = _insert_feed()
        echo_id = _insert_tumblr_echo(acc_id, feed_id=feed_id)
        monkeypatch.setattr(
            tumblr,
            "fetch_user_blogs",
            lambda tok: ("u", [{"uuid": "t:ok1", "name": "okblog", "title": "OK", "url": "https://okblog.tumblr.com/"}]),
        )

        client = TestClient(app)
        res = client.post(f"/api/tumblr-accounts/{acc_id}/test")
        assert res.status_code == 200
        assert res.json()["success"] is True

        # Dependent echo blocks deletion
        r_del = client.post(f"/api/tumblr-accounts/{acc_id}/delete", follow_redirects=False)
        assert r_del.status_code == 200
        assert "used by echoes" in r_del.text

        # Delete echo, then account deletes cleanly
        client.post(f"/api/echoes/{echo_id}/delete", follow_redirects=False)
        r_del2 = client.post(f"/api/tumblr-accounts/{acc_id}/delete", follow_redirects=False)
        assert r_del2.status_code == 303
        assert r_del2.headers["location"] == "/accounts?status=tumblr_deleted"

    def test_echo_create_edit_validation_and_destination_switch_clears_tumblr_fields(self):
        acc_id = _insert_tumblr_account()
        feed_id = _insert_feed()
        with get_db() as db:
            db.execute(
                "INSERT INTO microblog_accounts (name, uid, token, user_id) VALUES ('MB', 'https://mb.example/', 'tok', 1)"
            )
            mb_id = db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

        client = TestClient(app)
        # Invalid state rejected
        r_bad = client.post(
            "/api/echoes",
            data={
                "feed_id": str(feed_id),
                "destination_type": "tumblr",
                "tumblr_account_id": str(acc_id),
                "tumblr_state": "bogus",
                "template": "{{ title }}",
            },
            follow_redirects=False,
        )
        assert r_bad.status_code == 400

        # Invalid tags template syntax rejected
        r_bad_tpl = client.post(
            "/api/echoes",
            data={
                "feed_id": str(feed_id),
                "destination_type": "tumblr",
                "tumblr_account_id": str(acc_id),
                "tumblr_state": "draft",
                "tumblr_tags": "{{ unclosed",
                "template": "{{ title }}",
            },
            follow_redirects=False,
        )
        assert r_bad_tpl.status_code == 400

        # Valid create
        r_ok = client.post(
            "/api/echoes",
            data={
                "feed_id": str(feed_id),
                "destination_type": "tumblr",
                "tumblr_account_id": str(acc_id),
                "tumblr_state": "draft",
                "tumblr_tags": "news, {{ tags | join(', ') }}",
                "template": "{{ title }} {{ link }}",
                "attach_image": "true",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        with get_db() as db:
            echo = db.execute("SELECT * FROM echoes ORDER BY id DESC LIMIT 1").fetchone()
        assert echo["destination_type"] == "tumblr"
        assert echo["tumblr_state"] == "draft"
        assert echo["tumblr_tags"] == "news, {{ tags | join(', ') }}"
        assert echo["attach_image"] == 1

        # Echoes page renders Tumblr badge & state/tags badges
        echoes_html = client.get("/echoes").text
        assert "Tumblr" in echoes_html
        assert ">Draft</span>" in echoes_html

        # Dashboard and history render cleanly with Tumblr destination
        assert client.get("/").status_code == 200
        assert client.get("/history").status_code == 200
        assert client.get("/howto").status_code == 200

        # Switching destination away from Tumblr clears tumblr_state and tumblr_tags
        r_switch = client.post(
            f"/api/echoes/{echo['id']}/edit",
            data={
                "feed_id": str(feed_id),
                "destination_type": "microblog",
                "microblog_account_id": str(mb_id),
                "tumblr_state": "draft",
                "tumblr_tags": "stale",
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert r_switch.status_code == 303
        with get_db() as db:
            updated = db.execute("SELECT * FROM echoes WHERE id = ?", (echo["id"],)).fetchone()
        assert updated["destination_type"] == "microblog"
        assert updated["tumblr_state"] == ""
        assert updated["tumblr_tags"] == ""

    def test_tumblr_included_in_reader_compose_destinations(self):
        from app import _shout_destinations

        acc_id = _insert_tumblr_account(name="My Tumblr")
        dests = _shout_destinations(1)
        assert any(d["value"] == f"tumblr:{acc_id}" and d["label"] == "Tumblr · My Tumblr" for d in dests)


# ── Import / Export & Multi-mode Quota ───────────────────────────────────────


class TestTumblrImportExportAndQuota:
    def test_export_import_round_trip(self, monkeypatch):
        monkeypatch.setattr(settings, "CREDENTIAL_KEY", TEST_KEY)
        acc_id = _insert_tumblr_account(
            name="Export Blog",
            blog_name="exportblog",
            blog_uuid="t:export1",
            access_token="exp-access",
            refresh_token="exp-refresh",
        )
        feed_id = _insert_feed(name="Export Feed")
        _insert_tumblr_echo(
            acc_id,
            feed_id=feed_id,
            tumblr_state="queue",
            tumblr_tags="rss, blog",
        )

        with get_db() as db:
            doc = import_export.build_export(db, 1)

        assert len(doc["accounts"]["tumblr"]) == 1
        exported_acc = doc["accounts"]["tumblr"][0]
        assert exported_acc["access_token"] == "exp-access"
        assert exported_acc["refresh_token"] == "exp-refresh"
        assert doc["echoes"][0]["tumblr_state"] == "queue"
        assert doc["echoes"][0]["tumblr_tags"] == "rss, blog"

        # Import into another user (uid=2) and verify encryption + echo fields
        with get_db() as db:
            summary = import_export.import_data(db, 2, doc)
            imported_acc = db.execute("SELECT * FROM tumblr_accounts WHERE user_id = 2").fetchone()
            imported_echo = db.execute("SELECT * FROM echoes WHERE user_id = 2").fetchone()

        assert summary["added_accounts"] == 1
        assert summary["added_echoes"] == 1
        assert imported_acc["access_token"].startswith("gAAAA")
        assert security.decrypt_secret(imported_acc["access_token"]) == "exp-access"
        assert security.decrypt_secret(imported_acc["refresh_token"]) == "exp-refresh"
        assert imported_echo["tumblr_state"] == "queue"
        assert imported_echo["tumblr_tags"] == "rss, blog"

        # Re-import is idempotent
        with get_db() as db:
            summary2 = import_export.import_data(db, 2, doc)
        assert summary2["added_accounts"] == 0
        assert summary2["existing_accounts"] == 1

    def test_multi_mode_destination_cap_blocks_excess_tumblr_blogs(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        monkeypatch.setattr(settings, "MULTI", True)
        monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
        monkeypatch.setattr(settings, "STATE_SECRET", "t" * 40)
        monkeypatch.setattr(settings, "CREDENTIAL_KEY", TEST_KEY)

        with get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan, email_verified)"
                " VALUES (?, 'trial@example.com', 'h', 'trial', 1)",
                (UID,),
            )
            # Fill 4 of 5 trial destination slots
            for i in range(4):
                db.execute(
                    "INSERT INTO email_accounts (name, email, user_id) VALUES (?, ?, ?)",
                    (f"E{i}", f"e{i}@example.com", UID),
                )

        monkeypatch.setattr(
            tumblr,
            "exchange_code",
            lambda code, uri: {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_at": "2099-01-01 00:00:00",
            },
        )
        # 2 blogs would exceed the 5-destination trial cap (4 + 2 = 6 > 5)
        monkeypatch.setattr(
            tumblr,
            "fetch_user_blogs",
            lambda tok: (
                "u",
                [
                    {"uuid": "t:1", "name": "b1", "title": "B1", "url": "https://b1.tumblr.com/"},
                    {"uuid": "t:2", "name": "b2", "title": "B2", "url": "https://b2.tumblr.com/"},
                ],
            ),
        )

        cookie_val = "multi-oauth-sess"
        state = oauth._sign_state(tumblr.OAUTH_STATE_PROVIDER, cookie_val, user_id=UID)
        client = TestClient(app)
        client.cookies.set(OAUTH_SESSION_COOKIE, cookie_val, path="/oauth")
        r = client.get(f"/oauth/tumblr/callback?code=abc&state={state}", follow_redirects=False)
        assert r.status_code == 400
        assert "allows 5 connected accounts" in r.text
        with get_db() as db:
            count = db.execute("SELECT COUNT(*) AS c FROM tumblr_accounts WHERE user_id = ?", (UID,)).fetchone()["c"]
        assert count == 0

        # Reconnecting an already-connected blog at the 5-account cap must succeed
        _insert_tumblr_account(
            name="Old Name",
            blog_name="b1",
            blog_uuid="t:1",
            access_token="old-tok",
            user_id=UID,
        )
        monkeypatch.setattr(
            tumblr,
            "fetch_user_blogs",
            lambda tok: (
                "u",
                [{"uuid": "t:1", "name": "b1", "title": "Updated Name", "url": "https://b1.tumblr.com/"}],
            ),
        )
        state2 = oauth._sign_state(tumblr.OAUTH_STATE_PROVIDER, cookie_val, user_id=UID)
        r2 = client.get(f"/oauth/tumblr/callback?code=abc&state={state2}", follow_redirects=False)
        assert r2.status_code == 303
        assert r2.headers["location"] == "/accounts?status=tumblr_connected"
        with get_db() as db:
            row = db.execute("SELECT name, access_token FROM tumblr_accounts WHERE user_id = ? AND blog_uuid = 't:1'", (UID,)).fetchone()
        assert row["name"] == "Updated Name"
        assert security.decrypt_secret(row["access_token"]) == "tok"

    def test_oauth_connect_when_unconfigured_shows_error(self, monkeypatch):
        monkeypatch.setattr(settings, "TUMBLR_CLIENT_ID", "")
        monkeypatch.setattr(settings, "TUMBLR_CLIENT_SECRET", "")
        client = TestClient(app)
        r = client.get("/oauth/tumblr/connect", follow_redirects=False)
        assert r.status_code == 200
        assert "FEEDECHO_TUMBLR_CLIENT_ID" in r.text

    def test_tumblr_test_endpoint_refreshes_on_401(self, monkeypatch):
        _configure_tumblr_oauth(monkeypatch)
        acc_id = _insert_tumblr_account(
            blog_uuid="t:ref1",
            blog_name="refblog",
            access_token="expired-tok",
            refresh_token="valid-ref",
            token_expires_at="2099-01-01 00:00:00",
        )
        calls = []

        def fake_fetch(tok):
            calls.append(tok)
            if tok == "expired-tok":
                raise tumblr.TumblrAuthError("Expired")
            return ("myuser", [{"uuid": "t:ref1", "name": "refblog", "title": "Ref", "url": "https://refblog.tumblr.com/"}])

        monkeypatch.setattr(tumblr, "fetch_user_blogs", fake_fetch)
        monkeypatch.setattr(
            tumblr,
            "refresh_access_token",
            lambda ref: {
                "access_token": "fresh-tok",
                "refresh_token": "fresh-ref",
                "expires_at": "2099-01-01 00:00:00",
            },
        )
        client = TestClient(app)
        res = client.post(f"/api/tumblr-accounts/{acc_id}/test")
        assert res.status_code == 200
        assert res.json()["success"] is True
        assert calls == ["expired-tok", "fresh-tok"]
        with get_db() as db:
            row = db.execute("SELECT access_token FROM tumblr_accounts WHERE id = ?", (acc_id,)).fetchone()
        assert security.decrypt_secret(row["access_token"]) == "fresh-tok"
