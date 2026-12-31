"""Tests for hardened inline secret URL controls, clipboard helper, OPML consolidation, and bookmarklet snippet."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
import scheduler
import settings
from app import app

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS_PATH = REPO_ROOT / "static" / "js" / "app.js"


@pytest.fixture
def feeds_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "feeds_utilities.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
            ("Engineering Blog", "https://example.com/feed.xml"),
        )
    return settings


class TestFeedsUtilitiesTemplate:
    def test_opml_utility_replaces_legacy_form_with_drawer_trigger(self, feeds_env):
        with TestClient(app) as client:
            resp = client.get("/feeds")
        assert resp.status_code == 200
        html = resp.text

        # Legacy upload form must be gone from /feeds
        assert 'action="/api/feeds/opml"' not in html
        assert 'class="opml-import-form"' not in html

        # Utility section must keep Export OPML alongside drawer trigger button
        assert 'href="/api/feeds/opml"' in html
        assert 'id="utility-opml-import-btn"' in html
        assert 'onclick="openOpmlImportDrawer()"' in html
        assert 'id="opml-import-drawer"' in html

    def test_legacy_opml_api_endpoint_remains_intact(self, feeds_env):
        opml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<opml version="2.0"><body>'
            '<outline text="API Feed" xmlUrl="https://example.com/api-feed.xml"/>'
            "</body></opml>"
        )
        with TestClient(app) as client:
            resp = client.post(
                "/api/feeds/opml",
                data={"opml": opml},
                follow_redirects=False,
            )
        assert resp.status_code == 303
        assert "imported=1" in resp.headers.get("location", "")

    def test_bookmarklet_snippet_renders_active_origin_and_copy_button(self, feeds_env):
        with TestClient(app, base_url="https://feeds.example.org") as client:
            resp = client.get("/feeds")
        assert resp.status_code == 200
        html = resp.text

        assert "{{ scheme }}" not in html
        assert "{{ netloc }}" not in html
        assert "replace <code>" not in html

        match = re.search(
            r'<pre class="bookmarklet-code" id="bookmarklet-code">(.*?)</pre>',
            html,
            re.DOTALL,
        )
        assert match is not None, "Expected #bookmarklet-code <pre> element"
        snippet = match.group(1)
        assert "https://feeds.example.org/feeds?add=" in snippet
        assert 'id="copy-bookmarklet-btn"' in html
        assert "copyElementText('bookmarklet-code', this, 'Bookmarklet snippet')" in html


class TestSecretUrlsAndClipboardJs:
    def test_secret_url_controls_and_clipboard_behavior(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');

const code = fs.readFileSync(process.argv[1], 'utf8');

function makeClassList() {
    const set = new Set();
    return {
        add: (...c) => c.forEach((x) => set.add(x)),
        remove: (...c) => c.forEach((x) => set.delete(x)),
        contains: (x) => set.has(x),
        toggle: (x, force) => (force === undefined ? (set.has(x) ? set.delete(x) : set.add(x)) : (force ? set.add(x) : set.delete(x))),
    };
}

function makeEl(tag, opts = {}) {
    const attrs = {};
    const el = {
        tagName: tag.toUpperCase(),
        id: opts.id || '',
        className: opts.className || '',
        textContent: opts.textContent || '',
        value: opts.value || '',
        placeholder: opts.placeholder || '',
        disabled: !!opts.disabled,
        hidden: !!opts.hidden,
        dataset: Object.assign({}, opts.dataset || {}),
        style: {},
        children: [],
        parentElement: null,
        parentNode: null,
        classList: makeClassList(),
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return attrs[k] ?? null; },
        appendChild(child) {
            child.parentElement = el;
            child.parentNode = el;
            el.children.push(child);
            return child;
        },
        removeChild(child) {
            const i = el.children.indexOf(child);
            if (i >= 0) el.children.splice(i, 1);
            child.parentElement = null;
            child.parentNode = null;
        },
        querySelector(sel) {
            if (sel.startsWith('.')) {
                const cls = sel.slice(1);
                return el.children.find((c) => (c.className || '').split(/\s+/).includes(cls)) || null;
            }
            return null;
        },
        focus() {},
        select() {},
        addEventListener() {},
    };
    return el;
}

const byId = new Map();
const bodyEl = makeEl('body');
let fetchCalls = [];
let fetchResponse = null;
let confirmCalls = [];
let confirmResult = false;
let clipboardWrites = [];
let clipboardReject = false;
let clipboardMissing = false;
let execCommandResult = true;
let execCommandCalls = 0;

const document = {
    body: bodyEl,
    documentElement: { setAttribute() {}, getAttribute: () => 'dark' },
    getElementById: (id) => byId.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: (tag) => makeEl(tag),
    execCommand(cmd) {
        execCommandCalls += 1;
        return cmd === 'copy' ? execCommandResult : false;
    },
};

const navigatorObj = {
    get clipboard() {
        if (clipboardMissing) return undefined;
        return {
            async writeText(text) {
                if (clipboardReject) throw new Error('denied');
                clipboardWrites.push(text);
            },
        };
    },
};

const context = {
    window: {
        location: { href: 'http://localhost/feeds', pathname: '/feeds', search: '' },
        scrollY: 0,
        scrollTo() {},
        addEventListener() {},
        matchMedia: () => ({ matches: false, addEventListener() {} }),
    },
    location: { reload() {} },
    document,
    navigator: navigatorObj,
    URLSearchParams,
    console,
    setTimeout: (fn) => { return 1; },
    clearTimeout() {},
    fetch: async (url, init) => {
        const bodyStr = init && init.body ? init.body.toString() : '';
        fetchCalls.push({ url, method: init && init.method, body: bodyStr });
        return fetchResponse();
    },
};
context.window.document = document;
context.globalThis = context;
vm.createContext(context);
vm.runInContext(code, context);

// Override feConfirm to capture options and return controlled result
context.feConfirm = async (opts) => {
    confirmCalls.push(opts);
    return confirmResult;
};

(async () => {
    // --- 1. Instant refresh URL: Reveal -> Copy -> Hide -> Regenerate (cancel & confirm) ---
    const row = makeEl('tr', { id: 'feed-row-7', dataset: { hasPokeToken: '1', hasEchoFeedToken: '1' } });
    const pokeWrap = makeEl('div', { className: 'poke-row' });
    const pokeInput = makeEl('input', { id: 'poke-url-7', value: '' });
    const pokeCopy = makeEl('button', { id: 'poke-copy-7', textContent: 'Copy', disabled: true });
    const pokeToggle = makeEl('button', { id: 'poke-toggle-7', textContent: 'Reveal' });
    pokeWrap.appendChild(pokeInput);
    pokeWrap.appendChild(pokeCopy);
    pokeWrap.appendChild(pokeToggle);
    const pokeFooter = makeEl('div', { id: 'poke-footer-7', hidden: false });
    const pokeRegen = makeEl('button', { id: 'poke-regen-7', textContent: 'Regenerate URL' });
    pokeFooter.appendChild(pokeRegen);

    byId.set('feed-row-7', row);
    byId.set('poke-url-7', pokeInput);
    byId.set('poke-copy-7', pokeCopy);
    byId.set('poke-toggle-7', pokeToggle);
    byId.set('poke-footer-7', pokeFooter);
    byId.set('poke-regen-7', pokeRegen);

    fetchResponse = () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ success: true, poke_url: 'https://feedecho.app/poke/tok1' }),
    });

    await context.generatePokeUrl(7, pokeToggle);
    const pokeAfterReveal = {
        value: pokeInput.value,
        toggleText: pokeToggle.textContent,
        copyDisabled: pokeCopy.disabled,
        lastFetch: fetchCalls[fetchCalls.length - 1],
    };

    // Copy revealed poke URL
    const pokeCopyOk = await context.copySecretInput('poke-url-7', pokeCopy, 'Instant refresh URL');
    const pokeStatus = pokeWrap.querySelector('.action-status')?.textContent || '';
    const pokeBadge = pokeCopy.querySelector('.copy-feedback-badge')?.textContent || '';

    // Clicking Hide clears locally without any network call
    const callsBeforeHide = fetchCalls.length;
    await context.generatePokeUrl(7, pokeToggle);
    const pokeAfterHide = {
        value: pokeInput.value,
        toggleText: pokeToggle.textContent,
        copyDisabled: pokeCopy.disabled,
        extraCalls: fetchCalls.length - callsBeforeHide,
    };

    // Regenerate canceled via feConfirm -> zero fetch calls
    confirmResult = false;
    const callsBeforeCancelRegen = fetchCalls.length;
    await context.regeneratePokeUrl(7, pokeRegen);
    const pokeCancelRegen = {
        confirmDanger: confirmCalls[confirmCalls.length - 1]?.danger,
        extraCalls: fetchCalls.length - callsBeforeCancelRegen,
    };

    // Regenerate confirmed -> sends regenerate=1
    confirmResult = true;
    fetchResponse = () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ success: true, poke_url: 'https://feedecho.app/poke/tok2' }),
    });
    await context.regeneratePokeUrl(7, pokeRegen);
    const pokeConfirmRegen = {
        value: pokeInput.value,
        toggleText: pokeToggle.textContent,
        regenText: pokeRegen.textContent,
        copyDisabled: pokeCopy.disabled,
        lastFetch: fetchCalls[fetchCalls.length - 1],
    };

    // --- 2. Crosspost feed URLs: Reveal -> Hide -> Regenerate (cancel/confirm) -> Disable (cancel/confirm) ---
    const jsonRow = makeEl('div', { className: 'poke-row' });
    const jsonInput = makeEl('input', { id: 'echo-feed-json-7', value: '' });
    const jsonCopy = makeEl('button', { id: 'echo-feed-copy-json-7', textContent: 'Copy', disabled: true });
    jsonRow.appendChild(jsonInput);
    jsonRow.appendChild(jsonCopy);

    const rssRow = makeEl('div', { className: 'poke-row' });
    const rssInput = makeEl('input', { id: 'echo-feed-rss-7', value: '' });
    const rssCopy = makeEl('button', { id: 'echo-feed-copy-rss-7', textContent: 'Copy', disabled: true });
    rssRow.appendChild(rssInput);
    rssRow.appendChild(rssCopy);

    const echoFooter = makeEl('div', { className: 'secret-url-footer' });
    const echoMain = makeEl('button', { id: 'echo-feed-btn-7', textContent: 'Reveal URLs' });
    const echoDanger = makeEl('div', { id: 'echo-feed-danger-7', hidden: false });
    const echoRegen = makeEl('button', { id: 'echo-feed-regen-7', textContent: 'Regenerate URLs' });
    const echoRevoke = makeEl('button', { id: 'echo-feed-revoke-7', textContent: 'Disable feed' });
    echoDanger.appendChild(echoRegen);
    echoDanger.appendChild(echoRevoke);
    echoFooter.appendChild(echoMain);
    echoFooter.appendChild(echoDanger);

    byId.set('echo-feed-json-7', jsonInput);
    byId.set('echo-feed-rss-7', rssInput);
    byId.set('echo-feed-copy-json-7', jsonCopy);
    byId.set('echo-feed-copy-rss-7', rssCopy);
    byId.set('echo-feed-btn-7', echoMain);
    byId.set('echo-feed-danger-7', echoDanger);
    byId.set('echo-feed-regen-7', echoRegen);
    byId.set('echo-feed-revoke-7', echoRevoke);

    fetchResponse = () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({
            success: true,
            json_url: 'https://feedecho.app/echo-feed/abc.json',
            rss_url: 'https://feedecho.app/echo-feed/abc.xml',
        }),
    });
    await context.manageEchoFeedUrl(7, 'toggle', echoMain);
    const echoAfterReveal = {
        json: jsonInput.value,
        rss: rssInput.value,
        mainText: echoMain.textContent,
        jsonCopyDisabled: jsonCopy.disabled,
        rssCopyDisabled: rssCopy.disabled,
        lastFetch: fetchCalls[fetchCalls.length - 1],
    };

    const callsBeforeEchoHide = fetchCalls.length;
    await context.manageEchoFeedUrl(7, 'toggle', echoMain);
    const echoAfterHide = {
        json: jsonInput.value,
        rss: rssInput.value,
        mainText: echoMain.textContent,
        jsonCopyDisabled: jsonCopy.disabled,
        rssCopyDisabled: rssCopy.disabled,
        extraCalls: fetchCalls.length - callsBeforeEchoHide,
    };

    // Cancel regenerate & cancel revoke
    confirmResult = false;
    const callsBeforeEchoCancels = fetchCalls.length;
    await context.manageEchoFeedUrl(7, 'regenerate', echoRegen);
    const echoRegenDanger = confirmCalls[confirmCalls.length - 1]?.danger;
    await context.manageEchoFeedUrl(7, 'revoke', echoRevoke);
    const echoRevokeDanger = confirmCalls[confirmCalls.length - 1]?.danger;
    const echoCancelCalls = fetchCalls.length - callsBeforeEchoCancels;

    // Confirm regenerate
    confirmResult = true;
    fetchResponse = () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({
            success: true,
            json_url: 'https://feedecho.app/echo-feed/xyz.json',
            rss_url: 'https://feedecho.app/echo-feed/xyz.xml',
        }),
    });
    await context.manageEchoFeedUrl(7, 'regenerate', echoRegen);
    const echoConfirmRegen = {
        json: jsonInput.value,
        rss: rssInput.value,
        mainText: echoMain.textContent,
        regenText: echoRegen.textContent,
        lastFetch: fetchCalls[fetchCalls.length - 1],
    };

    // Confirm revoke
    fetchResponse = () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ success: true, json_url: '', rss_url: '' }),
    });
    await context.manageEchoFeedUrl(7, 'revoke', echoRevoke);
    const echoConfirmRevoke = {
        json: jsonInput.value,
        rss: rssInput.value,
        mainText: echoMain.textContent,
        dangerHidden: echoDanger.hidden,
        jsonCopyDisabled: jsonCopy.disabled,
        rssCopyDisabled: rssCopy.disabled,
        lastFetch: fetchCalls[fetchCalls.length - 1],
    };

    // --- 3. Clipboard fallback when navigator.clipboard is unavailable ---
    const bmPre = makeEl('pre', { id: 'bookmarklet-code', textContent: "javascript:alert('hi')" });
    const bmWrap = makeEl('div');
    const bmBtn = makeEl('button', { id: 'copy-bookmarklet-btn', textContent: 'Copy snippet' });
    bmWrap.appendChild(bmBtn);
    byId.set('bookmarklet-code', bmPre);

    clipboardMissing = true;
    const fallbackOk = await context.copyElementText('bookmarklet-code', bmBtn, 'Bookmarklet snippet');
    const bmStatus = bmWrap.querySelector('.action-status')?.textContent || '';

    process.stdout.write(JSON.stringify({
        pokeAfterReveal,
        pokeCopyOk,
        pokeStatus,
        pokeBadge,
        clipboardWrites,
        pokeAfterHide,
        pokeCancelRegen,
        pokeConfirmRegen,
        echoAfterReveal,
        echoAfterHide,
        echoRegenDanger,
        echoRevokeDanger,
        echoCancelCalls,
        echoConfirmRegen,
        echoConfirmRevoke,
        fallbackOk,
        execCommandCalls,
        bmStatus,
    }));
})();
"""
        proc = subprocess.run(
            ["node", "-e", script, str(APP_JS_PATH)],
            check=True,
            capture_output=True,
            text=True,
        )
        out = json.loads(proc.stdout)

        # Poke Reveal/Copy/Hide
        assert out["pokeAfterReveal"] == {
            "value": "https://feedecho.app/poke/tok1",
            "toggleText": "Hide",
            "copyDisabled": False,
            "lastFetch": {"url": "/api/feeds/7/poke-token", "method": "POST", "body": ""},
        }
        assert out["pokeCopyOk"] is True
        assert out["clipboardWrites"] == ["https://feedecho.app/poke/tok1"]
        assert "copied to clipboard" in out["pokeStatus"].lower()
        assert "Copied" in out["pokeBadge"]
        assert out["pokeAfterHide"] == {
            "value": "",
            "toggleText": "Reveal",
            "copyDisabled": True,
            "extraCalls": 0,
        }

        # Poke Regenerate cancel & confirm
        assert out["pokeCancelRegen"] == {"confirmDanger": True, "extraCalls": 0}
        assert out["pokeConfirmRegen"] == {
            "value": "https://feedecho.app/poke/tok2",
            "toggleText": "Hide",
            "regenText": "Regenerate URL",
            "copyDisabled": False,
            "lastFetch": {
                "url": "/api/feeds/7/poke-token",
                "method": "POST",
                "body": "regenerate=1",
            },
        }

        # Crosspost Reveal/Hide
        assert out["echoAfterReveal"] == {
            "json": "https://feedecho.app/echo-feed/abc.json",
            "rss": "https://feedecho.app/echo-feed/abc.xml",
            "mainText": "Hide URLs",
            "jsonCopyDisabled": False,
            "rssCopyDisabled": False,
            "lastFetch": {"url": "/api/feeds/7/echo-feed-token", "method": "POST", "body": ""},
        }
        assert out["echoAfterHide"] == {
            "json": "",
            "rss": "",
            "mainText": "Reveal URLs",
            "jsonCopyDisabled": True,
            "rssCopyDisabled": True,
            "extraCalls": 0,
        }

        # Crosspost Regenerate & Revoke cancel & confirm
        assert out["echoRegenDanger"] is True
        assert out["echoRevokeDanger"] is True
        assert out["echoCancelCalls"] == 0
        assert out["echoConfirmRegen"] == {
            "json": "https://feedecho.app/echo-feed/xyz.json",
            "rss": "https://feedecho.app/echo-feed/xyz.xml",
            "mainText": "Hide URLs",
            "regenText": "Regenerate URLs",
            "lastFetch": {
                "url": "/api/feeds/7/echo-feed-token",
                "method": "POST",
                "body": "regenerate=1",
            },
        }
        assert out["echoConfirmRevoke"] == {
            "json": "",
            "rss": "",
            "mainText": "Generate URLs",
            "dangerHidden": True,
            "jsonCopyDisabled": True,
            "rssCopyDisabled": True,
            "lastFetch": {
                "url": "/api/feeds/7/echo-feed-token",
                "method": "POST",
                "body": "revoke=1",
            },
        }

        # Fallback clipboard
        assert out["fallbackOk"] is True
        assert out["execCommandCalls"] == 1
        assert "copied to clipboard" in out["bmStatus"].lower()
