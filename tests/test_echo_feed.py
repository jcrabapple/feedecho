"""Per-feed crosspost (echoes) JSON Feed 1.1 & RSS 2.0 endpoints.

A feed can opt in to a secret, unauthenticated read-only token exposing a flat
list of its successful public crossposts (JSON Feed 1.1 at
`/echo-feed/{token}.json`, RSS 2.0 at `/echo-feed/{token}.xml` and `.rss`).
External apps such as static-site generators, blog plugins, or client-side
widgets can fetch the feed (optionally filtered by `?url=`, `?destination=`,
and `?limit=`) to link original blog posts to their social copies.
"""

import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from database import get_db, init_db


ATOM_NS = "{http://www.w3.org/2005/Atom}"
FE_NS = "{https://github.com/jcrabapple/feedecho/ns/echo-feed/1}"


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
    monkeypatch.setattr(app_module.settings, "BASE_URL", "")
    return TestClient(app_module.app)


def _seed_feed(
    *,
    name="My Blog",
    url="https://blog.example.com/private-feed.xml?secret=topsecret",
    echo_feed_token=None,
    paused=0,
    user_id=1,
):
    with get_db() as db:
        cur = db.execute(
            "INSERT INTO feeds (name, url, poll_interval, echo_feed_token, paused, user_id)"
            " VALUES (?, ?, 15, ?, ?, ?)",
            (name, url, echo_feed_token, paused, user_id),
        )
        return cur.lastrowid


def _seed_echo(
    feed_id,
    *,
    destination_type="mastodon",
    destination_id=1,
    visibility="public",
    tumblr_state="",
    user_id=1,
):
    with get_db() as db:
        cur = db.execute(
            "INSERT INTO echoes"
            " (feed_id, destination_type, destination_id, template, visibility, tumblr_state, user_id)"
            " VALUES (?, ?, ?, '{{ title }} {{ link }}', ?, ?, ?)",
            (feed_id, destination_type, destination_id, visibility, tumblr_state, user_id),
        )
        return cur.lastrowid


def _seed_posted(
    echo_id,
    *,
    item_id="post-1",
    item_title="Hello World",
    item_url="https://blog.example.com/posts/hello",
    status="success",
    post_url="https://social.example/@me/101",
    posted_at="2026-12-30 05:15:00",
):
    with get_db() as db:
        cur = db.execute(
            "INSERT INTO posted_items"
            " (echo_id, item_id, item_title, item_url, status, post_url, posted_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (echo_id, item_id, item_title, item_url, status, post_url, posted_at),
        )
        return cur.lastrowid


class TestEchoFeedTokenManagement:
    def test_generates_token_on_first_request(self, client, temp_db):
        feed_id = _seed_feed()
        resp = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        token = data["echo_feed_token"]
        assert token and len(token) >= 32
        assert data["json_url"] == f"/echo-feed/{token}.json"
        assert data["rss_url"] == f"/echo-feed/{token}.xml"
        with get_db() as db:
            row = db.execute(
                "SELECT echo_feed_token FROM feeds WHERE id = ?", (feed_id,)
            ).fetchone()
        assert row["echo_feed_token"] == token

    def test_urls_include_base_url_when_configured(self, client, temp_db, monkeypatch):
        import app as app_module

        monkeypatch.setattr(app_module.settings, "BASE_URL", "https://echo.example.com/")
        feed_id = _seed_feed()
        data = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={}).json()
        token = data["echo_feed_token"]
        assert data["json_url"] == f"https://echo.example.com/echo-feed/{token}.json"
        assert data["rss_url"] == f"https://echo.example.com/echo-feed/{token}.xml"

    def test_reveal_is_idempotent(self, client, temp_db):
        feed_id = _seed_feed()
        t1 = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={}).json()[
            "echo_feed_token"
        ]
        t2 = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={}).json()[
            "echo_feed_token"
        ]
        assert t1 == t2

    def test_regenerate_rotates_and_revokes_old_token(self, client, temp_db):
        feed_id = _seed_feed()
        t1 = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={}).json()[
            "echo_feed_token"
        ]
        assert client.get(f"/echo-feed/{t1}.json").status_code == 200
        t2 = client.post(
            f"/api/feeds/{feed_id}/echo-feed-token", data={"regenerate": "1"}
        ).json()["echo_feed_token"]
        assert t1 != t2
        assert client.get(f"/echo-feed/{t1}.json").status_code == 404
        assert client.get(f"/echo-feed/{t2}.json").status_code == 200

    def test_revoke_disables_feed(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-revoke")
        assert client.get("/echo-feed/tok-revoke.json").status_code == 200
        resp = client.post(
            f"/api/feeds/{feed_id}/echo-feed-token", data={"revoke": "1"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data == {
            "success": True,
            "echo_feed_token": None,
            "json_url": "",
            "rss_url": "",
        }
        assert client.get("/echo-feed/tok-revoke.json").status_code == 404
        assert client.get("/echo-feed/tok-revoke.xml").status_code == 404

    def test_unknown_and_deleted_feed_404(self, client, temp_db):
        assert client.post("/api/feeds/999/echo-feed-token", data={}).status_code == 404
        feed_id = _seed_feed(echo_feed_token="tok-del")
        client.post(f"/api/feeds/{feed_id}/delete")
        assert client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={}).status_code == 404
        assert client.get("/echo-feed/tok-del.json").status_code == 404
        assert client.get("/echo-feed/tok-del.xml").status_code == 404

    def test_feed_row_exposes_echo_feed_token_presence(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-row")
        page = client.get("/feeds").text
        assert 'data-has-echo-feed-token="1"' in page
        with get_db() as db:
            db.execute("UPDATE feeds SET echo_feed_token = NULL WHERE id = ?", (feed_id,))
        page = client.get("/feeds").text
        assert 'data-has-echo-feed-token="0"' in page

    def test_token_management_tenant_scoped(self, client, temp_db, monkeypatch):
        import app as app_module

        monkeypatch.setattr(app_module.settings, "MULTI", True)
        monkeypatch.setattr(
            app_module.AuthMiddleware, "_session_user", staticmethod(lambda req: 2)
        )
        feed_id = _seed_feed(user_id=1, echo_feed_token="tok-u1")
        resp = client.post(f"/api/feeds/{feed_id}/echo-feed-token", data={})
        assert resp.status_code == 404
        resp_rev = client.post(
            f"/api/feeds/{feed_id}/echo-feed-token", data={"revoke": "1"}
        )
        assert resp_rev.status_code == 404

    def test_idx_feeds_echo_feed_token_created(self, temp_db):
        with get_db() as db:
            indexes = {
                row["name"]
                for row in db.execute("PRAGMA index_list('feeds')").fetchall()
            }
        assert "idx_feeds_echo_feed_token" in indexes


class TestEchoFeedJsonEndpoint:
    def test_flat_list_and_json_feed_1_1_shape(self, client, temp_db, monkeypatch):
        import app as app_module

        monkeypatch.setattr(app_module.settings, "BASE_URL", "https://echo.example.com")
        feed_id = _seed_feed(name="Kristian's Blog", echo_feed_token="tok-json")
        masto = _seed_echo(feed_id, destination_type="mastodon", destination_id=1)
        bsky = _seed_echo(feed_id, destination_type="bluesky", destination_id=2)

        id1 = _seed_posted(
            masto,
            item_id="guid-1",
            item_title="First Post",
            item_url="https://blog.example.com/first",
            post_url="https://social.lol/@user/111",
            posted_at="2026-12-30 04:00:00",
        )
        id2 = _seed_posted(
            bsky,
            item_id="guid-1",
            item_title="First Post",
            item_url="https://blog.example.com/first",
            post_url="https://bsky.app/profile/did:plc:abc/post/xyz",
            posted_at="2026-12-30 04:05:00",
        )

        resp = client.get("/echo-feed/tok-json.json")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/feed+json")
        assert resp.headers.get("x-robots-tag") == "noindex, nofollow"
        assert resp.headers.get("cache-control") == "private, max-age=60"
        assert resp.headers.get("access-control-allow-origin") == "*"

        data = resp.json()
        assert data["version"] == "https://jsonfeed.org/version/1.1"
        assert data["title"] == "Kristian's Blog — FeedEcho Crossposts"
        assert data["feed_url"] == "https://echo.example.com/echo-feed/tok-json.json"
        # Source feed URL (which may contain private tokens) must never leak.
        assert "topsecret" not in resp.text
        assert "home_page_url" not in data

        # Newest first, flat list of both echoes for the same blog post.
        assert [it["id"] for it in data["items"]] == [
            f"feedecho:echo:{id2}",
            f"feedecho:echo:{id1}",
        ]
        first = data["items"][0]
        assert first["url"] == "https://bsky.app/profile/did:plc:abc/post/xyz"
        assert first["external_url"] == "https://blog.example.com/first"
        assert first["title"] == "First Post"
        assert first["date_published"] == "2026-12-30T04:05:00Z"
        assert first["tags"] == ["bluesky"]
        assert first["_feedecho"] == {
            "destination": "bluesky",
            "post_url": "https://bsky.app/profile/did:plc:abc/post/xyz",
            "source_url": "https://blog.example.com/first",
            "source_item_id": "guid-1",
            "posted_at": "2026-12-30T04:05:00Z",
        }

    def test_privacy_and_status_filtering(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-priv")
        other_feed = _seed_feed(name="Other Feed", url="https://other.example/rss")

        e_public = _seed_echo(feed_id, destination_type="mastodon", visibility="public")
        e_unlisted = _seed_echo(
            feed_id, destination_type="mastodon", destination_id=2, visibility="unlisted"
        )
        e_private = _seed_echo(
            feed_id, destination_type="mastodon", destination_id=3, visibility="private"
        )
        e_direct = _seed_echo(
            feed_id, destination_type="mastodon", destination_id=4, visibility="direct"
        )
        e_tumblr_pub = _seed_echo(
            feed_id, destination_type="tumblr", destination_id=5, tumblr_state="published"
        )
        e_tumblr_priv = _seed_echo(
            feed_id, destination_type="tumblr", destination_id=6, tumblr_state="private"
        )
        e_tumblr_draft = _seed_echo(
            feed_id, destination_type="tumblr", destination_id=7, tumblr_state="draft"
        )
        e_discord = _seed_echo(feed_id, destination_type="discord", destination_id=8)
        e_other = _seed_echo(other_feed, destination_type="mastodon", destination_id=9)

        _seed_posted(
            e_public, item_id="p1", post_url="https://social.example/@u/public",
            posted_at="2026-12-30 01:00:00",
        )
        _seed_posted(
            e_unlisted, item_id="p2", post_url="https://social.example/@u/unlisted",
            posted_at="2026-12-30 02:00:00",
        )
        _seed_posted(
            e_private, item_id="p3", post_url="https://social.example/@u/private",
            posted_at="2026-12-30 03:00:00",
        )
        _seed_posted(
            e_direct, item_id="p4", post_url="https://social.example/@u/direct",
            posted_at="2026-12-30 04:00:00",
        )
        _seed_posted(
            e_tumblr_pub, item_id="p5", post_url="https://u.tumblr.com/post/1",
            posted_at="2026-12-30 05:00:00",
        )
        _seed_posted(
            e_tumblr_priv, item_id="p6", post_url="https://u.tumblr.com/post/2",
            posted_at="2026-12-30 06:00:00",
        )
        _seed_posted(
            e_tumblr_draft, item_id="p7", post_url="https://u.tumblr.com/post/3",
            posted_at="2026-12-30 07:00:00",
        )
        # Failed status, empty post_url, non-http scheme, and other feed must be excluded.
        _seed_posted(
            e_public, item_id="p8", status="failed",
            post_url="https://social.example/@u/failed",
            posted_at="2026-12-30 08:00:00",
        )
        _seed_posted(
            e_discord, item_id="p9", post_url="",
            posted_at="2026-12-30 09:00:00",
        )
        _seed_posted(
            e_public, item_id="p10", post_url="javascript:alert(1)",
            posted_at="2026-12-30 10:00:00",
        )
        _seed_posted(
            e_other, item_id="p11", post_url="https://social.example/@u/other-feed",
            posted_at="2026-12-30 11:00:00",
        )

        items = client.get("/echo-feed/tok-priv.json").json()["items"]
        urls = [it["url"] for it in items]
        assert urls == [
            "https://u.tumblr.com/post/1",
            "https://social.example/@u/unlisted",
            "https://social.example/@u/public",
        ]

    def test_query_filters_url_destination_limit(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-q")
        masto = _seed_echo(feed_id, destination_type="mastodon", destination_id=1)
        bsky = _seed_echo(feed_id, destination_type="bluesky", destination_id=2)

        _seed_posted(
            masto, item_id="a", item_url="https://blog.example.com/a",
            post_url="https://social.example/@u/a", posted_at="2026-12-30 01:00:00",
        )
        _seed_posted(
            bsky, item_id="a", item_url="https://blog.example.com/a",
            post_url="https://bsky.app/profile/did:plc:1/post/a", posted_at="2026-12-30 02:00:00",
        )
        _seed_posted(
            masto, item_id="b", item_url="https://blog.example.com/b",
            post_url="https://social.example/@u/b", posted_at="2026-12-30 03:00:00",
        )

        by_url = client.get(
            "/echo-feed/tok-q.json", params={"url": "https://blog.example.com/a"}
        ).json()["items"]
        assert [it["url"] for it in by_url] == [
            "https://bsky.app/profile/did:plc:1/post/a",
            "https://social.example/@u/a",
        ]

        by_dest = client.get(
            "/echo-feed/tok-q.json", params={"destination": "bluesky"}
        ).json()["items"]
        assert [it["url"] for it in by_dest] == [
            "https://bsky.app/profile/did:plc:1/post/a"
        ]

        limited = client.get("/echo-feed/tok-q.json", params={"limit": 1}).json()["items"]
        assert len(limited) == 1
        assert limited[0]["url"] == "https://social.example/@u/b"

        bad_dest = client.get(
            "/echo-feed/tok-q.json", params={"destination": "not-a-platform"}
        )
        assert bad_dest.status_code == 400

    def test_paused_feed_still_serves_history(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-paused", paused=1)
        masto = _seed_echo(feed_id, destination_type="mastodon")
        _seed_posted(masto, post_url="https://social.example/@u/1")
        resp = client.get("/echo-feed/tok-paused.json")
        assert resp.status_code == 200
        assert len(resp.json()["items"]) == 1

    def test_reachable_without_auth_in_single_and_multi_modes(
        self, client, temp_db, monkeypatch
    ):
        import app as app_module

        _seed_feed(echo_feed_token="tok-auth")

        monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", "secret-shared-token")
        resp_single = client.get("/echo-feed/tok-auth.json", follow_redirects=False)
        assert resp_single.status_code == 200

        monkeypatch.setattr(app_module.settings, "MULTI", True)
        resp_multi = client.get("/echo-feed/tok-auth.json", follow_redirects=False)
        assert resp_multi.status_code == 200

    def test_suspended_user_feed_returns_404(self, client, temp_db):
        _seed_feed(echo_feed_token="tok-susp", user_id=1)
        with get_db() as db:
            db.execute("UPDATE users SET suspended = 1 WHERE id = 1")
        assert client.get("/echo-feed/tok-susp.json").status_code == 404
        assert client.get("/echo-feed/tok-susp.xml").status_code == 404


class TestEchoFeedRssEndpoint:
    def test_rss_2_0_output_and_alias(self, client, temp_db, monkeypatch):
        import app as app_module

        monkeypatch.setattr(app_module.settings, "BASE_URL", "https://echo.example.com")
        feed_id = _seed_feed(name="Dev & Notes", echo_feed_token="tok-rss")
        masto = _seed_echo(feed_id, destination_type="mastodon")
        row_id = _seed_posted(
            masto,
            item_id="guid-rss-1",
            item_title="Title with \x00 control & <tags>",
            item_url="https://blog.example.com/posts/rss-1",
            post_url="https://social.lol/@user/999",
            posted_at="2026-12-30 05:15:00",
        )

        resp = client.get("/echo-feed/tok-rss.xml")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/rss+xml")
        assert resp.headers.get("x-robots-tag") == "noindex, nofollow"
        assert resp.headers.get("cache-control") == "private, max-age=60"
        assert resp.headers.get("access-control-allow-origin") == "*"
        assert "topsecret" not in resp.text

        root = ET.fromstring(resp.text)
        assert root.tag == "rss"
        assert root.attrib["version"] == "2.0"
        channel = root.find("channel")
        assert channel is not None
        assert channel.findtext("title") == "Dev & Notes — FeedEcho Crossposts"
        assert channel.findtext("link") == "https://echo.example.com/echo-feed/tok-rss.xml"
        atom_self = channel.find(f"{ATOM_NS}link")
        assert atom_self is not None
        assert atom_self.attrib["href"] == "https://echo.example.com/echo-feed/tok-rss.xml"

        items = channel.findall("item")
        assert len(items) == 1
        item = items[0]
        assert item.findtext("title") == "Title with  control & <tags>"
        assert item.findtext("link") == "https://social.lol/@user/999"
        guid = item.find("guid")
        assert guid is not None
        assert guid.attrib["isPermaLink"] == "false"
        assert guid.text == f"feedecho:echo:{row_id}"
        assert item.findtext("pubDate") == "Wed, 30 Dec 2026 05:15:00 GMT"
        assert item.findtext("category") == "mastodon"
        assert item.findtext(f"{FE_NS}destination") == "mastodon"
        assert item.findtext(f"{FE_NS}sourceUrl") == "https://blog.example.com/posts/rss-1"
        assert item.findtext(f"{FE_NS}sourceItemId") == "guid-rss-1"

        # .rss alias returns identical valid RSS.
        alias = client.get("/echo-feed/tok-rss.rss")
        assert alias.status_code == 200
        assert alias.headers["content-type"].startswith("application/rss+xml")
        assert ET.fromstring(alias.text).find("channel/item/link").text == (
            "https://social.lol/@user/999"
        )

    def test_rss_control_char_post_url_excluded_and_limit_not_consumed(self, client, temp_db):
        feed_id = _seed_feed(echo_feed_token="tok-ctrl")
        masto = _seed_echo(feed_id, destination_type="mastodon")
        _seed_posted(
            masto, item_id="good", post_url="https://social.example/@u/good",
            posted_at="2026-12-30 01:00:00",
        )
        _seed_posted(
            masto, item_id="non-http", post_url="javascript:alert(1)",
            posted_at="2026-12-30 02:00:00",
        )
        _seed_posted(
            masto, item_id="ctrl", post_url="https://social.example/@u/bad\x01url",
            posted_at="2026-12-30 03:00:00",
        )

        # non-http row must not steal LIMIT=1 when filtering in SQL
        jdata = client.get("/echo-feed/tok-ctrl.json", params={"limit": 2}).json()
        assert [it["url"] for it in jdata["items"]] == ["https://social.example/@u/good"]

        # RSS must still parse cleanly and emit an absolute <channel><link> even when BASE_URL is unset
        xresp = client.get("/echo-feed/tok-ctrl.xml")
        assert xresp.status_code == 200
        root = ET.fromstring(xresp.text)
        channel_link = root.findtext("channel/link")
        assert channel_link and channel_link.startswith("https://")
        assert [el.text for el in root.findall("channel/item/link")] == [
            "https://social.example/@u/good"
        ]
