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


class TestEchoTemplateAuthoringHandlers:
    def test_newsletter_html_preset_server_side_gating(self, client):
        _seed_feed()
        _seed_account()
        resp = client.get("/echoes")
        assert resp.status_code == 200
        assert 'data-preset="newsletter-html" onclick="applyTemplatePreset(this)" disabled title=' in resp.text

    def test_newsletter_html_preset_enabled_when_email_is_first_dest(self, client):
        _seed_feed()
        with get_db() as db:
            db.execute(
                "INSERT INTO email_accounts (name, email) VALUES ('Newsletter', 'news@example.com')"
            )
        resp = client.get("/echoes")
        assert resp.status_code == 200
        assert 'data-preset="newsletter-html" onclick="applyTemplatePreset(this)">Newsletter HTML</button>' in resp.text

    def test_preview_template_uses_parse_action_response(self):
        import re

        app_js = Path("static/js/app.js").read_text(encoding="utf-8")
        m = re.search(r"async function previewTemplate\(.*?\n\}", app_js, re.S)
        assert m, "previewTemplate not found in static/js/app.js"
        body = m.group(0)
        assert "parseActionResponse(resp)" in body
        assert "getActionErrorMessage(resp, data, 'Preview failed')" in body
        assert "resp.json()" not in body

    def test_template_chips_presets_and_preview_behavior_in_node(self):
        import json
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("node is not available in PATH")

        app_js_path = Path(__file__).resolve().parent.parent / "static" / "js" / "app.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');

const docListeners = new Map();
function addDocListener(type, fn, capture) {
    const key = type;
    if (!docListeners.has(key)) docListeners.set(key, []);
    docListeners.get(key).push({ fn, capture: Boolean(capture) });
}
function dispatchDoc(type, event) {
    const list = docListeners.get(type) || [];
    for (const entry of list) entry.fn(event);
}

class ClassList {
    constructor(initial = []) { this._set = new Set(initial); }
    add(...cls) { cls.forEach(c => this._set.add(c)); }
    remove(...cls) { cls.forEach(c => this._set.delete(c)); }
    contains(c) { return this._set.has(c); }
    toggle(c, force) {
        if (force === undefined) {
            if (this._set.has(c)) { this._set.delete(c); return false; }
            this._set.add(c); return true;
        }
        if (force) this._set.add(c); else this._set.delete(c);
        return Boolean(force);
    }
}

function makeEl(tag, opts = {}) {
    const attrs = Object.assign({}, opts.attrs || {});
    const el = {
        tagName: tag.toUpperCase(),
        id: opts.id || '',
        name: opts.name || '',
        value: opts.value !== undefined ? opts.value : '',
        disabled: Boolean(opts.disabled),
        checked: Boolean(opts.checked),
        textContent: opts.textContent || '',
        innerHTML: opts.innerHTML || '',
        style: Object.assign({ display: '' }, opts.style || {}),
        dataset: Object.assign({}, opts.dataset || {}),
        classList: new ClassList(opts.classes || []),
        parentElement: null,
        children: [],
        selectionStart: opts.selectionStart !== undefined ? opts.selectionStart : 0,
        selectionEnd: opts.selectionEnd !== undefined ? opts.selectionEnd : 0,
        get title() { return attrs.title || ''; },
        set title(v) { attrs.title = String(v); },
        get className() { return Array.from(el.classList._set).join(' '); },
        set className(v) { el.classList = new ClassList(String(v).trim().split(/\s+/).filter(Boolean)); },
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return k in attrs ? attrs[k] : null; },
        removeAttribute(k) { delete attrs[k]; },
        appendChild(child) {
            child.parentElement = el;
            el.children.push(child);
            return child;
        },
        remove() {
            if (el.parentElement) {
                el.parentElement.children = el.parentElement.children.filter(c => c !== el);
                el.parentElement = null;
            }
        },
        focus() {
            dispatchDoc('focus', { target: el });
        },
        setSelectionRange(s, e) {
            el.selectionStart = s;
            el.selectionEnd = e;
        },
        dispatchEvent(ev) {
            ev.target = el;
            dispatchDoc(ev.type, ev);
            return true;
        },
        addEventListener() {},
        matches(sel) {
            return sel.split(',').map(s => s.trim()).some((part) => {
                if (part === 'textarea[name="template"]') return el.tagName === 'TEXTAREA' && el.name === 'template';
                if (part === 'input[name="render_html"]') return el.tagName === 'INPUT' && el.name === 'render_html';
                if (part === 'input[name="attach_image"]') return el.tagName === 'INPUT' && el.name === 'attach_image';
                if (part === 'input[name="filter_keywords"]') return el.tagName === 'INPUT' && el.name === 'filter_keywords';
                if (part === 'select[name="feed_id"]') return el.tagName === 'SELECT' && el.name === 'feed_id';
                if (part === 'select[name="destination_type"]') return el.tagName === 'SELECT' && el.name === 'destination_type';
                if (part === 'input[name="destinations"]') return el.tagName === 'INPUT' && el.name === 'destinations';
                if (part === 'input[name="destinations"]:checked') return el.tagName === 'INPUT' && el.name === 'destinations' && el.checked;
                if (part === 'select[name="delivery_mode"]') return el.tagName === 'SELECT' && el.name === 'delivery_mode';
                if (part === 'select[name="filter_mode"]') return el.tagName === 'SELECT' && el.name === 'filter_mode';
                if (part === 'option[value="digest"]') return el.tagName === 'OPTION' && el.value === 'digest';
                if (part === '.template-preset-btn[data-preset="newsletter-html"]') {
                    return el.classList.contains('template-preset-btn') && el.dataset.preset === 'newsletter-html';
                }
                if (part === '.template-preset-btn.is-active') {
                    return el.classList.contains('template-preset-btn') && el.classList.contains('is-active');
                }
                if (part === '.template-preset-btn') return el.classList.contains('template-preset-btn');
                if (part === '.template-presets') return el.classList.contains('template-presets');
                if (part === '.template-preview') return el.classList.contains('template-preview');
                if (part === '.form-field') return el.classList.contains('form-field');
                if (part === '.dest-block') return el.classList.contains('dest-block');
                if (part === '.form-row') return el.classList.contains('form-row');
                if (part === 'form') return el.tagName === 'FORM';
                if (part === '#echo-email-render-html') return el.id === 'echo-email-render-html';
                if (part === '#echo-matrix-render-html') return el.id === 'echo-matrix-render-html';
                if (part === 'input' || part === 'select') return el.tagName === part.toUpperCase();
                return false;
            });
        },
        closest(sel) {
            let cur = el;
            while (cur) {
                if (cur.matches(sel)) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        querySelectorAll(sel) {
            const out = [];
            function walk(node) {
                for (const c of node.children) {
                    if (c.matches(sel)) out.push(c);
                    walk(c);
                }
            }
            walk(el);
            return out;
        },
        querySelector(sel) {
            return el.querySelectorAll(sel)[0] || null;
        },
    };
    return el;
}

const byId = new Map();
function reg(el) {
    if (el.id) byId.set(el.id, el);
    return el;
}

// Build Create Echo form DOM
const createForm = reg(makeEl('form', { id: 'new-echo-form', classes: ['echo-form'] }));
const feedSelect = makeEl('select', { name: 'feed_id', value: '1' });
const destList = reg(makeEl('div', { id: 'echo-destinations-list' }));
const destMastodon = makeEl('input', { name: 'destinations', value: 'mastodon:1', checked: true, dataset: { destType: 'mastodon' } });
const destEmail = makeEl('input', { name: 'destinations', value: 'email:1', checked: false, dataset: { destType: 'email' } });
const destMatrix = makeEl('input', { name: 'destinations', value: 'matrix:1', checked: false, dataset: { destType: 'matrix' } });
destList.appendChild(destMastodon);
destList.appendChild(destEmail);
destList.appendChild(destMatrix);
createForm.appendChild(feedSelect);
createForm.appendChild(destList);

const destIds = [
    'mastodon-fields', 'email-fields', 'bluesky-fields', 'microblog-fields',
    'matrix-fields', 'discord-fields', 'telegram-fields', 'webhook-fields',
    'github-fields', 'tumblr-fields',
];
const destBlocks = {};
for (const id of destIds) {
    destBlocks[id] = reg(makeEl('div', { id, classes: ['dest-block'] }));
    createForm.appendChild(destBlocks[id]);
}
const emailRenderHtml = reg(makeEl('input', { id: 'echo-email-render-html', name: 'email_render_html' }));
destBlocks['email-fields'].appendChild(emailRenderHtml);
const matrixRenderHtml = reg(makeEl('input', { id: 'echo-matrix-render-html', name: 'matrix_render_html' }));
destBlocks['matrix-fields'].appendChild(matrixRenderHtml);

const deliverySelect = makeEl('select', { name: 'delivery_mode', value: 'instant' });
const digestOpt = makeEl('option', { value: 'digest' });
deliverySelect.appendChild(digestOpt);
createForm.appendChild(deliverySelect);

const dripFields = reg(makeEl('div', { id: 'drip-fields' }));
const attachRow = reg(makeEl('div', { id: 'attach-image-fields' }));
const attachCb = reg(makeEl('input', { id: 'echo-attach-image', name: 'attach_image' }));
attachRow.appendChild(attachCb);
createForm.appendChild(dripFields);
createForm.appendChild(attachRow);

const filterKeywords = makeEl('input', { name: 'filter_keywords', value: '' });
const filterMode = makeEl('select', { name: 'filter_mode', value: 'exclude' });
createForm.appendChild(filterKeywords);
createForm.appendChild(filterMode);

const templateField = makeEl('div', { classes: ['form-field'] });
const previewBtn = makeEl('button', { classes: ['template-preview-btn'] });
const presetGroup = makeEl('div', { classes: ['template-presets'] });
const presetTitleLink = makeEl('button', { classes: ['template-preset-btn'], dataset: { preset: 'title-link' } });
const presetNewsletter = makeEl('button', { classes: ['template-preset-btn'], dataset: { preset: 'newsletter-html' } });
presetGroup.appendChild(presetTitleLink);
presetGroup.appendChild(presetNewsletter);
const chipHashtags = makeEl('button', { classes: ['template-var-chip'], dataset: { var: '{{ hashtags }}' } });
const chipAuthor = makeEl('button', { classes: ['template-var-chip'], dataset: { var: '{{ author }}' } });
const createTextarea = reg(makeEl('textarea', {
    id: 'echo-template',
    name: 'template',
    value: '{{ title }} {{ link }}',
    selectionStart: 0,
    selectionEnd: 0,
}));
templateField.appendChild(previewBtn);
templateField.appendChild(presetGroup);
templateField.appendChild(chipHashtags);
templateField.appendChild(chipAuthor);
templateField.appendChild(createTextarea);
createForm.appendChild(templateField);

// Build Edit Echo form DOM (id=7)
const editForm = makeEl('form', { classes: ['echo-edit-form'] });
const editDest = reg(makeEl('select', { id: 'edit-dest-type-7', name: 'destination_type', value: 'mastodon' }));
editForm.appendChild(editDest);
for (const k of ['mastodon', 'email', 'bluesky', 'microblog', 'matrix', 'discord', 'telegram', 'webhook', 'github', 'tumblr']) {
    editForm.appendChild(reg(makeEl('div', { id: `edit-${k}-fields-7`, classes: ['dest-block'] })));
}
const editField = makeEl('div', { classes: ['form-field'] });
const editChip = makeEl('button', { classes: ['template-var-chip'], dataset: { var: '{{ author }}' } });
const editTextarea = makeEl('textarea', {
    id: 'edit-template-7',
    name: 'template',
    value: '{{ title }}',
    selectionStart: 0,
    selectionEnd: 0,
});
editField.appendChild(editChip);
editField.appendChild(editTextarea);
editForm.appendChild(editField);

let fetchResponder = async () => ({
    ok: true,
    status: 200,
    statusText: 'OK',
    headers: { get: () => 'application/json' },
    json: async () => ({ success: true, items: [{ title: 'T', rendered: 'T', length: 1, unit: 'chars' }] }),
});

const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    URL,
    FormData: class { constructor() { this._d = {}; } append(k, v) { this._d[k] = v; } },
    Event: class { constructor(type, opts = {}) { this.type = type; this.bubbles = Boolean(opts.bubbles); } },
    navigator: { languages: ['en-US'] },
    window: {
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        addEventListener() {},
        location: { pathname: '/echoes', search: '', href: 'http://localhost/echoes' },
    },
    document: {
        addEventListener: addDocListener,
        getElementById: (id) => byId.get(id) || null,
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: (tag) => makeEl(tag),
        createTextNode: (text) => ({ nodeValue: text }),
        body: makeEl('body'),
    },
    fetch: (...args) => fetchResponder(...args),
};
// Fix escapeHTML in minimal DOM
sandbox.document.createElement = (tag) => {
    const el = makeEl(tag);
    el.appendChild = (child) => {
        if (child && typeof child.nodeValue === 'string') {
            el.innerHTML = child.nodeValue
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;');
        } else {
            child.parentElement = el;
            el.children.push(child);
        }
        return child;
    };
    return el;
};

const code = fs.readFileSync(process.argv[1], 'utf8');
vm.runInNewContext(code, sandbox, { filename: 'app.js' });

(async () => {
    const results = {};

    // 1. Unfocused chip click appends with single space (Create Echo)
    sandbox.insertTemplateVar(chipHashtags);
    results.createUnfocusedAppend = createTextarea.value;

    // 2. Trailing space avoids double space
    createTextarea.value = '{{ title }} ';
    delete createTextarea.dataset.caretTouched;
    sandbox.insertTemplateVar(chipHashtags);
    results.noDoubleSpace = createTextarea.value;

    // 2b. Bare focus (e.g. Tab at index 0) still appends rather than prepending
    createTextarea.value = '{{ title }}';
    delete createTextarea.dataset.caretTouched;
    createTextarea.setSelectionRange(0, 0);
    createTextarea.focus();
    sandbox.insertTemplateVar(chipHashtags);
    results.tabFocusAppend = createTextarea.value;

    // 3. Focused mid-string insertion adds spaces around token
    createTextarea.value = '{{ title }}{{ link }}';
    dispatchDoc('click', { target: createTextarea });
    createTextarea.setSelectionRange(11, 11);
    sandbox.insertTemplateVar(chipAuthor);
    results.midStringInsert = createTextarea.value;

    // 4. Edit Echo unfocused append
    sandbox.insertTemplateVar(editChip);
    results.editUnfocusedAppend = editTextarea.value;

    // 5. Preset .is-active set on click, cleared on manual input and chip click
    sandbox.applyTemplatePreset(presetTitleLink);
    results.presetActiveAfterClick = presetTitleLink.classList.contains('is-active');
    createTextarea.value = '{{ title }} custom';
    createTextarea.dispatchEvent(new sandbox.Event('input', { bubbles: true }));
    results.presetActiveAfterManualInput = presetTitleLink.classList.contains('is-active');
    sandbox.applyTemplatePreset(presetTitleLink);
    sandbox.insertTemplateVar(chipHashtags);
    results.presetActiveAfterChip = presetTitleLink.classList.contains('is-active');
    results.appendAfterPreset = createTextarea.value;

    // 6. Destination HTML gating & render_html sync
    results.newsletterDisabledOnMastodon = presetNewsletter.disabled;
    results.newsletterTitleOnMastodon = presetNewsletter.title;

    destMastodon.checked = false;
    destEmail.checked = true;
    destMatrix.checked = false;
    deliverySelect.value = 'instant';
    sandbox.toggleDestFields();
    results.newsletterEnabledOnInstantEmail = !presetNewsletter.disabled && !presetNewsletter.title;

    emailRenderHtml.checked = false;
    sandbox.applyTemplatePreset(presetNewsletter);
    results.emailRenderHtmlChecked = emailRenderHtml.checked;
    results.newsletterActiveOnEmail = presetNewsletter.classList.contains('is-active');

    // Switching email -> digest disables Newsletter HTML and clears .is-active without clearing template
    createTextarea.value = 'custom html template';
    presetNewsletter.classList.add('is-active');
    deliverySelect.value = 'digest';
    sandbox.toggleDestFields();
    results.newsletterDisabledOnDigest = presetNewsletter.disabled;
    results.newsletterActiveClearedOnDigest = !presetNewsletter.classList.contains('is-active');
    results.customTemplatePreservedOnDigest = createTextarea.value;

    // Switching to instant Matrix enables Newsletter HTML and checks #echo-matrix-render-html
    destEmail.checked = false;
    destMatrix.checked = true;
    deliverySelect.value = 'instant';
    sandbox.toggleDestFields();
    results.newsletterEnabledOnInstantMatrix = !presetNewsletter.disabled;
    matrixRenderHtml.checked = false;
    sandbox.applyTemplatePreset(presetNewsletter);
    results.matrixRenderHtmlChecked = matrixRenderHtml.checked;

    // 7. previewTemplate handles non-JSON 502 HTML response cleanly via parseActionResponse
    fetchResponder = async () => ({
        ok: false,
        status: 502,
        statusText: 'Bad Gateway',
        headers: { get: () => 'text/html' },
        json: async () => { throw new SyntaxError('Unexpected token <'); },
    });
    await sandbox.previewTemplate(previewBtn);
    results.preview502Html = templateField.querySelector('.template-preview')?.innerHTML || '';

    // 8. Preview invalidation on template, feed_id, filter_keywords, filter_mode, and toggleDestFields / toggleEditDest
    for (const [label, trigger] of [
        ['templateInput', () => createTextarea.dispatchEvent(new sandbox.Event('input', { bubbles: true }))],
        ['feedChange', () => feedSelect.dispatchEvent(new sandbox.Event('change', { bubbles: true }))],
        ['filterKeywordsInput', () => filterKeywords.dispatchEvent(new sandbox.Event('input', { bubbles: true }))],
        ['filterModeChange', () => filterMode.dispatchEvent(new sandbox.Event('change', { bubbles: true }))],
        ['toggleDestFields', () => sandbox.toggleDestFields()],
    ]) {
        const box = makeEl('div', { classes: ['template-preview'] });
        templateField.appendChild(box);
        trigger();
        results['cleared_' + label] = !templateField.querySelector('.template-preview');
    }

    const editPreview = makeEl('div', { classes: ['template-preview'] });
    editField.appendChild(editPreview);
    sandbox.toggleEditDest(7);
    results.cleared_toggleEditDest = !editField.querySelector('.template-preview');

    console.log(JSON.stringify(results));
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", harness, str(app_js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Node harness failed: {proc.stderr}\n{proc.stdout}"
        res = json.loads(proc.stdout.strip())

        assert res["createUnfocusedAppend"] == "{{ title }} {{ link }} {{ hashtags }}"
        assert res["noDoubleSpace"] == "{{ title }} {{ hashtags }}"
        assert res["tabFocusAppend"] == "{{ title }} {{ hashtags }}"
        assert res["midStringInsert"] == "{{ title }} {{ author }} {{ link }}"
        assert res["editUnfocusedAppend"] == "{{ title }} {{ author }}"

        assert res["presetActiveAfterClick"] is True
        assert res["presetActiveAfterManualInput"] is False
        assert res["presetActiveAfterChip"] is False
        assert res["appendAfterPreset"] == "{{ title }} {{ link }} {{ hashtags }}"

        assert res["newsletterDisabledOnMastodon"] is True
        assert "instant Email and Matrix" in res["newsletterTitleOnMastodon"]
        assert res["newsletterEnabledOnInstantEmail"] is True
        assert res["emailRenderHtmlChecked"] is True
        assert res["newsletterActiveOnEmail"] is True
        assert res["newsletterDisabledOnDigest"] is True
        assert res["newsletterActiveClearedOnDigest"] is True
        assert res["customTemplatePreservedOnDigest"] == "custom html template"
        assert res["newsletterEnabledOnInstantMatrix"] is True
        assert res["matrixRenderHtmlChecked"] is True

        assert "HTTP 502 Bad Gateway" in res["preview502Html"]
        assert "SyntaxError" not in res["preview502Html"]

        assert res["cleared_templateInput"] is True
        assert res["cleared_feedChange"] is True
        assert res["cleared_filterKeywordsInput"] is True
        assert res["cleared_filterModeChange"] is True
        assert res["cleared_toggleDestFields"] is True
        assert res["cleared_toggleEditDest"] is True

