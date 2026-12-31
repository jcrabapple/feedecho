"""UX review fixes (2026-08-28): visible focus, register labels, inline status, busy state.

Covers the four P1 findings from docs/reviews/2026-08-28-kimi-ux-review.md:

1. style.css replaced every input's focus outline with a 1px border-color
   shift. All three ``outline: none`` rules must now carry a visible outline.
2. register.html had zero labelled inputs (login.html labels all of its).
3. static/js/app.js reported every async outcome through blocking alert();
   buttons now render feedback into a polite live region instead.
4. Async action buttons showed no in-progress state; every firing site now
   goes through the withBusy() wrapper, which disables the button while the
   request is in flight.

The JS fixes are pinned as source-level checks (the behaviours live in the
browser, outside the TestClient's reach); the template and CSS fixes are
pinned against the rendered pages and the stylesheet text.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
import settings
from app import app

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")

client = TestClient(app)


@pytest.fixture
def multi_env(monkeypatch, tmp_path):
    """/register is a multi-mode page; render it the way test_nav_gating does."""
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "ux-p1-multi.db")
    database.init_db()
    return settings


# ---------------------------------------------------------------------------
# 1. Visible focus indicators
# ---------------------------------------------------------------------------


class TestFocusVisibility:
    def test_no_outline_none_left_in_stylesheet(self):
        """The review found `outline: none` at three focus rules; none may return."""
        assert "outline: none" not in STYLE_CSS
        assert "outline:none" not in STYLE_CSS

    @pytest.mark.parametrize(
        ("selector", "line"),
        [
            ("inline-form", ".inline-form input:focus, .inline-form select:focus {"),
            ("form-row", ".form-row input:focus, .form-row select:focus, .form-row textarea:focus {"),
            ("auth-input", ".auth-input:focus {"),
        ],
        ids=["inline-form", "form-row", "auth-input"],
    )
    def test_each_focus_rule_has_visible_outline(self, selector, line):
        """Each input focus rule carries a 2px outline, not a colour-only cue."""
        pattern = re.escape(line) + r"(.*?)\}"  # rule body up to the closing brace
        rule = ""
        for m in re.finditer(pattern, STYLE_CSS, re.S):
            rule = m.group(0)
            break
        assert rule, f"{selector} focus rule not found in style.css"
        assert "outline: 2px solid" in rule, (
            f"{selector}:focus must set a visible outline (outline: 2px solid ...)"
        )


# ---------------------------------------------------------------------------
# 2. Register form labels
# ---------------------------------------------------------------------------


class TestRegisterLabels:
    def _register_page(self, multi_env) -> str:
        with TestClient(app) as c:
            resp = c.get("/register")
        assert resp.status_code == 200
        return resp.text

    def test_every_register_input_has_a_label_for(self, multi_env):
        page = self._register_page(multi_env)
        inputs = re.findall(r'<input\b[^>]*name="([^"]+)"[^>]*id="([^"]+)"[^>]*>', page)
        assert inputs, "register page should render inputs with ids"
        for name, input_id in inputs:
            assert re.search(rf'<label\b[^>]*for="{re.escape(input_id)}"', page), (
                f'input "{name}" (id={input_id}) has no <label for="{input_id}">'
            )

    def test_no_unlabelled_input_remains(self, multi_env):
        page = self._register_page(multi_env)
        for name in ("email", "password", "confirm", "invite_code"):
            if f'name="{name}"' not in page:
                continue  # conditional field not rendered (e.g. invite_code off)
            input_tag = re.search(rf'<input\b[^>]*name="{name}"[^>]*>', page)
            assert input_tag, f'{name} input missing from register page'
            assert 'id="' in input_tag.group(0), f'{name} input has no id to label against'


# ---------------------------------------------------------------------------
# 3. Inline status instead of alert()
# ---------------------------------------------------------------------------


class TestInlineStatus:
    def test_no_alert_calls_remain_in_app_js(self):
        alerts = [
            ln for ln in APP_JS.splitlines()
            if re.search(r"\balert\(", ln) and not ln.lstrip().startswith("//")
        ]
        assert alerts == [], "app.js must not report through blocking alert(): " + "\n".join(alerts)

    def test_showstatus_uses_live_region_and_textcontent(self):
        assert "function showStatus(" in APP_JS
        m = re.search(r"function showStatus\(.*?\n}", APP_JS, re.S)
        assert m, "showStatus body not found"
        body = m.group(0)
        assert "role" in body and "status" in body, "status box must be a live region"
        assert "aria-live" in body and "polite" in body
        assert "textContent" in body, "server strings must go through textContent, not innerHTML"
        assert not re.search(r"\.\s*innerHTML", body), (
            "showStatus must never write innerHTML (untrusted server strings)"
        )

    def test_async_actions_render_inline_status(self):
        for fn in ("testDestinationAccount", "testFeed", "fetchNow", "retryPost", "giveUpPost",
                   "toggleEcho", "pauseFeed"):
            m = re.search(rf"async function {fn}\(.*?\n}}", APP_JS, re.S)
            assert m, f"{fn} not found"
            assert "showStatus(" in m.group(0), f"{fn} must report through showStatus"

    def test_action_handlers_use_safe_response_parsing(self):
        """All ten action handlers must use parseActionResponse instead of bare resp.json()."""
        assert "async function parseActionResponse(" in APP_JS
        handlers = (
            "testDestinationAccount",
            "testFeed",
            "fetchNow",
            "generatePokeUrl",
            "pauseFeed",
            "retryPost",
            "testAltText",
            "giveUpPost",
            "toggleEcho",
            "queuePostNow",
        )
        for fn in handlers:
            m = re.search(rf"async function {fn}\(.*?\n}}", APP_JS, re.S)
            assert m, f"{fn} not found"
            body = m.group(0)
            assert "parseActionResponse(resp)" in body, f"{fn} must parse via parseActionResponse(resp)"
            assert "resp.json()" not in body, f"{fn} must not call bare resp.json()"


# ---------------------------------------------------------------------------
# 4. Busy state on async action buttons
# ---------------------------------------------------------------------------


class TestBusyState:
    def test_withbusy_disables_button_and_restores_it(self):
        m = re.search(r"async function withBusy\(.*?\n}", APP_JS, re.S)
        assert m, "withBusy wrapper missing"
        body = m.group(0)
        assert "btn.disabled = true" not in body and "btn.disabled = false" not in body
        assert "isButtonBusy(btn)" in body
        assert "setButtonBusy(btn, true)" in body and "setButtonBusy(btn, false)" in body
        assert "finally" in body, "button must be restored even when the action throws"

        helper_m = re.search(r"function setButtonBusy\(.*?\n}", APP_JS, re.S)
        assert helper_m, "setButtonBusy helper missing"
        helper_body = helper_m.group(0)
        assert "'aria-disabled', 'true'" in helper_body
        assert "'aria-busy', 'true'" in helper_body
        assert "removeAttribute('aria-disabled')" in helper_body
        assert "removeAttribute('aria-busy')" in helper_body

        guard_m = re.search(r"function isButtonBusy\(.*?\n}", APP_JS, re.S)
        assert guard_m, "isButtonBusy helper missing"
        guard_body = guard_m.group(0)
        assert "getAttribute('aria-disabled') === 'true'" in guard_body
        assert "getAttribute('aria-busy') === 'true'" in guard_body

    def test_aria_disabled_button_styles_present(self):
        assert 'button[aria-disabled="true"]' in STYLE_CSS
        assert '.btn-sm[aria-disabled="true"]' in STYLE_CSS
        assert "cursor: not-allowed;" in STYLE_CSS

    def test_withbusy_passes_button_to_callback(self):
        m = re.search(r"async function withBusy\(.*?\n}", APP_JS, re.S)
        assert m, "withBusy wrapper missing"
        assert "await fn(btn);" in m.group(0), (
            "withBusy must forward btn to fn so (btn) => ... callbacks can call showStatus(btn, ...)"
        )

    def test_all_firing_sites_wrap_their_buttons(self):
        """Every template onclick that fires an async action goes through withBusy."""
        wrappers = {
            "accounts.html": ["testDestinationAccount"],
            "feeds.html": ["testFeed", "fetchNow", "pauseFeed"],
            "history.html": ["retryPost", "giveUpPost"],
            "echoes.html": ["disableEcho", "enableEcho"],
        }
        for template, fns in wrappers.items():
            page = (REPO_ROOT / "templates" / template).read_text(encoding="utf-8")
            for fn in fns:
                # a bare onclick="fn(...)" would skip the busy wrapper
                bare = re.search(rf'onclick="{fn}\(', page)
                assert bare is None, (
                    f"{template}: {fn} onclick must use withBusy(this, (btn) => {fn}(...))"
                )
                wrapped = re.search(rf'withBusy\(this, \(btn\) => {fn}\(', page)
                assert wrapped, f"{template}: no withBusy call site for {fn}"

    def test_settings_test_alt_text_passes_button(self):
        page = (REPO_ROOT / "templates" / "settings.html").read_text(encoding="utf-8")
        assert 'onclick="testAltText(this)"' in page, (
            "testAltText needs the button element to toggle its busy state"
        )


# ---------------------------------------------------------------------------
# 5. Behavioral JS tests for withBusy and safe action response parsing
# ---------------------------------------------------------------------------


_JS_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const appJsPath = process.argv[1];
const scenario = process.argv[2];

function makeElement(tag) {
    let _disabled = false;
    const classes = new Set();
    const el = {
        tagName: tag.toUpperCase(),
        className: '',
        textContent: '',
        value: '',
        hidden: false,
        checked: false,
        style: {},
        dataset: {},
        attrs: {},
        children: [],
        parentElement: null,
        removed: false,
        closed: false,
        selected: false,
        get disabled() { return _disabled; },
        set disabled(v) {
            _disabled = Boolean(v);
            // Simulate browser behavior: setting native disabled blurs focused element to document.body
            if (_disabled && context.document.activeElement === this) {
                context.document.activeElement = context.document.body;
            }
        },
        classList: {
            add(c) { classes.add(c); },
            remove(c) { classes.delete(c); },
            toggle(c, force) {
                if (force === undefined) {
                    if (classes.has(c)) { classes.delete(c); return false; }
                    classes.add(c); return true;
                }
                if (force) classes.add(c); else classes.delete(c);
                return Boolean(force);
            },
            contains(c) { return classes.has(c); },
        },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
        removeAttribute(k) { delete this.attrs[k]; },
        appendChild(child) {
            child.parentElement = this;
            this.children.push(child);
            return child;
        },
        replaceChildren(...nodes) {
            this.children = [];
            for (const n of nodes) this.appendChild(n);
        },
        querySelector(sel) {
            if (sel === '.action-status') {
                return this.children.find(c => c.className.split(/\s+/).includes('action-status')) || null;
            }
            if (sel === 'button[type="submit"]') {
                return this.children.find(c => c.tagName === 'BUTTON' && c.getAttribute('type') === 'submit') || null;
            }
            if (sel === 'input[name="test_email"]') {
                return this.children.find(c => c.tagName === 'INPUT' && c.getAttribute('name') === 'test_email') || null;
            }
            if (sel === 'input[name="scope"]:checked') {
                return this.children.find(c => c.tagName === 'INPUT' && c.getAttribute('name') === 'scope' && c.checked) || null;
            }
            if (sel === '.reader-item') {
                return this.children.find(c => c.classList.contains('reader-item')) || null;
            }
            return null;
        },
        querySelectorAll(sel) {
            if (sel === '.action-status') {
                return this.children.filter(c => c.className.split(/\s+/).includes('action-status'));
            }
            return [];
        },
        closest(sel) {
            const cls = sel.startsWith('.') ? sel.slice(1) : null;
            let cur = this;
            while (cur) {
                if (cls && cur.classList && cur.classList.contains(cls)) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        remove() { this.removed = true; },
        close() { this.closed = true; },
        showModal() { this.open = true; },
        reset() {},
        select() { this.selected = true; },
        addEventListener() {},
        focus() {
            if (!this.disabled) context.document.activeElement = this;
        },
    };
    return el;
}

function makeButton(label) {
    const host = makeElement('div');
    const btn = makeElement('button');
    btn.textContent = label;
    host.appendChild(btn);
    return { host, btn };
}

function makeResponse({ ok, status, statusText = '', contentType = 'application/json', body = null, jsonError = null }) {
    return {
        ok,
        status,
        statusText,
        headers: {
            get(name) {
                return name.toLowerCase() === 'content-type' ? contentType : null;
            },
        },
        async json() {
            if (jsonError) throw new SyntaxError(jsonError);
            return body;
        },
    };
}

const elementsById = new Map();
const querySelectorMap = new Map();
const querySelectorAllMap = new Map();
let reloadCount = 0;
let toastMessages = [];
let fetchImpl = async () => { throw new Error('fetch not mocked'); };

const docBody = makeElement('body');
const context = {
    console,
    URL,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    Map,
    Set,
    Number,
    String,
    Array,
    Object,
    RegExp,
    Error,
    TypeError,
    SyntaxError,
    confirm: () => true,
    navigator: { languages: ['en-US'] },
    Intl,
    localStorage: {
        _m: new Map(),
        getItem(k) { return this._m.get(k) ?? null; },
        setItem(k, v) { this._m.set(k, String(v)); },
        removeItem(k) { this._m.delete(k); },
    },
    sessionStorage: {
        _m: new Map(),
        getItem(k) { return this._m.get(k) ?? null; },
        setItem(k, v) { this._m.set(k, String(v)); },
        removeItem(k) { this._m.delete(k); },
    },
    location: {
        pathname: '/',
        search: '',
        href: 'http://localhost/',
        reload() { reloadCount += 1; },
    },
    window: {
        scrollY: 0,
        scrollTo() {},
        addEventListener() {},
        matchMedia: () => ({ matches: false, addEventListener() {} }),
    },
    document: {
        createElement: makeElement,
        getElementById: (id) => elementsById.get(id) || null,
        querySelector: (sel) => querySelectorMap.get(sel) || null,
        querySelectorAll: (sel) => querySelectorAllMap.get(sel) || [],
        addEventListener() {},
        documentElement: makeElement('html'),
        body: docBody,
        activeElement: docBody,
    },
    fetch: (...args) => fetchImpl(...args),
};
context.window.document = context.document;
context.window.location = context.location;
context.globalThis = context;

vm.createContext(context);
vm.runInContext(fs.readFileSync(appJsPath, 'utf8'), context, { filename: 'app.js' });
context.readerToast = (msg) => { toastMessages.push(msg); };
context.feConfirm = async () => true;

async function run() {
    if (scenario === 'withbusy_forwards_btn') {
        const { host, btn } = makeButton('Test');
        btn.focus();
        let inFlightDisabled = null;
        let inFlightAriaDisabled = null;
        let inFlightAriaBusy = null;
        let inFlightFocused = null;
        let inFlightText = null;
        let fetchCalls = 0;
        fetchImpl = async () => {
            fetchCalls += 1;
            inFlightDisabled = btn.disabled;
            inFlightAriaDisabled = btn.getAttribute('aria-disabled');
            inFlightAriaBusy = btn.getAttribute('aria-busy');
            inFlightFocused = context.document.activeElement === btn;
            inFlightText = btn.textContent;
            // Attempt duplicate activation while in flight
            await context.withBusy(btn, (b) => context.testDestinationAccount('mastodon', 3, b));
            return makeResponse({
                ok: true,
                status: 200,
                body: { success: true, message: 'Connected as @alice' },
            });
        };
        await context.withBusy(btn, (b) => context.testDestinationAccount('mastodon', 3, b));
        const box = host.querySelector('.action-status');
        return {
            inFlightDisabled,
            inFlightAriaDisabled,
            inFlightAriaBusy,
            inFlightFocused,
            inFlightText,
            fetchCalls,
            afterDisabled: btn.disabled,
            afterAriaDisabled: btn.getAttribute('aria-disabled'),
            afterAriaBusy: btn.getAttribute('aria-busy'),
            afterFocused: context.document.activeElement === btn,
            afterText: btn.textContent,
            statusClass: box?.className,
            statusText: box?.textContent,
            role: box?.getAttribute('role'),
            ariaLive: box?.getAttribute('aria-live'),
        };
    }

    if (scenario === 'withbusy_zero_arg_queue') {
        const { host, btn } = makeButton('Post now');
        btn.focus();
        const row = makeElement('tr');
        elementsById.set('queue-row-42', row);
        fetchImpl = async () => makeResponse({
            ok: true,
            status: 200,
            body: { success: true, post_url: 'https://example.com/post/42' },
        });
        await context.withBusy(btn, () => context.queuePostNow(42, btn));
        return {
            afterDisabled: btn.disabled,
            afterAriaDisabled: btn.getAttribute('aria-disabled'),
            afterAriaBusy: btn.getAttribute('aria-busy'),
            afterFocused: context.document.activeElement === btn,
            afterText: btn.textContent,
            rowRemoved: row.removed,
            toastMessages,
            statusBox: host.querySelector('.action-status'),
        };
    }

    if (scenario === 'json_error_payloads') {
        const cases = [
            ['testDestinationAccount', () => context.withBusy(btn, (b) => context.testDestinationAccount('mastodon', 1, b)), 403, 'Forbidden', { detail: 'Token revoked' }],
            ['testFeed', () => context.withBusy(btn, (b) => context.testFeed(1, b)), 400, 'Bad Request', { error: 'Invalid RSS XML' }],
            ['fetchNow', () => context.withBusy(btn, (b) => context.fetchNow(1, b)), 422, 'Unprocessable Entity', { message: 'Feed is paused' }],
            ['pauseFeed', () => context.withBusy(btn, (b) => context.pauseFeed(1, b)), 403, 'Forbidden', { detail: 'Not allowed' }],
            ['retryPost', () => context.withBusy(btn, (b) => context.retryPost(1, b)), 409, 'Conflict', { detail: 'Already delivered' }],
            ['giveUpPost', () => context.withBusy(btn, (b) => context.giveUpPost(1, b)), 404, 'Not Found', { detail: 'Post not found' }],
            ['toggleEcho', () => context.withBusy(btn, (b) => context.toggleEcho(1, b)), 400, 'Bad Request', { error: 'Echo disabled by admin' }],
            ['queuePostNow', () => context.withBusy(btn, () => context.queuePostNow(1, btn)), 502, 'Bad Gateway', { detail: 'Upstream rejected post' }],
            ['testAltText', () => context.testAltText(btn), 400, 'Bad Request', { message: 'Vision API key missing' }],
        ];
        const results = {};
        let btn;
        for (const [name, invoke, status, statusText, body] of cases) {
            const pair = makeButton('Action');
            btn = pair.btn;
            fetchImpl = async () => makeResponse({ ok: false, status, statusText, body });
            await invoke();
            const box = pair.host.querySelector('.action-status');
            results[name] = {
                cls: box?.className,
                text: box?.textContent,
                disabled: btn.disabled,
            };
        }
        // Also check generatePokeUrl
        const pokePair = makeButton('Generate');
        const pokeInput = makeElement('input');
        elementsById.set('poke-url-5', pokeInput);
        fetchImpl = async () => makeResponse({ ok: false, status: 403, statusText: 'Forbidden', body: { detail: 'Poke disabled' } });
        await context.generatePokeUrl(5, pokePair.btn);
        const pokeBox = pokePair.host.querySelector('.action-status');
        results.generatePokeUrl = {
            cls: pokeBox?.className,
            text: pokeBox?.textContent,
            disabled: pokePair.btn.disabled,
        };
        return { results, reloadCount };
    }

    if (scenario === 'html_error_pages') {
        const htmlCases = [
            ['testDestinationAccount', (b) => context.withBusy(b, (x) => context.testDestinationAccount('bluesky', 2, x)), 502, 'Bad Gateway'],
            ['testFeed', (b) => context.withBusy(b, (x) => context.testFeed(2, x)), 500, 'Internal Server Error'],
            ['fetchNow', (b) => context.withBusy(b, (x) => context.fetchNow(2, x)), 403, 'Forbidden'],
            ['generatePokeUrl', (b) => context.generatePokeUrl(9, b), 502, 'Bad Gateway'],
            ['pauseFeed', (b) => context.withBusy(b, (x) => context.pauseFeed(2, x)), 500, 'Internal Server Error'],
            ['retryPost', (b) => context.withBusy(b, (x) => context.retryPost(2, x)), 502, 'Bad Gateway'],
            ['testAltText', (b) => context.testAltText(b), 500, 'Internal Server Error'],
            ['giveUpPost', (b) => context.withBusy(b, (x) => context.giveUpPost(2, x)), 403, 'Forbidden'],
            ['toggleEcho', (b) => context.withBusy(b, (x) => context.toggleEcho(2, x)), 502, 'Bad Gateway'],
            ['queuePostNow', (b) => context.withBusy(b, () => context.queuePostNow(2, b)), 500, 'Internal Server Error'],
        ];
        elementsById.set('poke-url-9', makeElement('input'));
        const results = {};
        for (const [name, invoke, status, statusText] of htmlCases) {
            const { host, btn } = makeButton('Go');
            fetchImpl = async () => makeResponse({
                ok: false,
                status,
                statusText,
                contentType: 'text/html; charset=utf-8',
                jsonError: "Unexpected token '<', \"<html>...\" is not valid JSON",
            });
            await invoke(btn);
            const box = host.querySelector('.action-status');
            results[name] = {
                cls: box?.className,
                text: box?.textContent,
                disabled: btn.disabled,
                btnText: btn.textContent,
            };
        }
        return { results, reloadCount };
    }

    if (scenario === 'ok_invalid_or_empty_body') {
        const results = {};

        // 200 with invalid/empty JSON body on testFeed
        {
            const { host, btn } = makeButton('Test');
            fetchImpl = async () => makeResponse({
                ok: true,
                status: 200,
                statusText: 'OK',
                contentType: 'application/json',
                jsonError: 'Unexpected end of JSON input',
            });
            await context.withBusy(btn, (b) => context.testFeed(1, b));
            const box = host.querySelector('.action-status');
            results.emptyJsonTestFeed = { cls: box?.className, text: box?.textContent, disabled: btn.disabled };
        }

        // 200 with text/html (e.g. login redirect) on fetchNow
        {
            const { host, btn } = makeButton('Fetch');
            fetchImpl = async () => makeResponse({
                ok: true,
                status: 200,
                statusText: 'OK',
                contentType: 'text/html',
                jsonError: "Unexpected token '<'",
            });
            await context.withBusy(btn, (b) => context.fetchNow(1, b));
            const box = host.querySelector('.action-status');
            results.html200FetchNow = { cls: box?.className, text: box?.textContent, disabled: btn.disabled };
        }

        // 200 with {success: true} but missing preview on testFeed
        {
            const { host, btn } = makeButton('Test');
            fetchImpl = async () => makeResponse({
                ok: true,
                status: 200,
                statusText: 'OK',
                contentType: 'application/json',
                body: { success: true },
            });
            await context.withBusy(btn, (b) => context.testFeed(1, b));
            const box = host.querySelector('.action-status');
            results.missingPreviewTestFeed = { cls: box?.className, text: box?.textContent, disabled: btn.disabled };
        }

        return results;
    }

    if (scenario === 'network_failure') {
        const { host, btn } = makeButton('Fetch');
        btn.focus();
        fetchImpl = async () => { throw new TypeError('Failed to fetch'); };
        await context.withBusy(btn, (b) => context.fetchNow(7, b));
        const box = host.querySelector('.action-status');
        return {
            cls: box?.className,
            text: box?.textContent,
            disabled: btn.disabled,
            ariaDisabled: btn.getAttribute('aria-disabled'),
            ariaBusy: btn.getAttribute('aria-busy'),
            focused: context.document.activeElement === btn,
            btnText: btn.textContent,
        };
    }

    if (scenario === 'aria_busy_focus_and_reentry') {
        const out = {};

        async function runHandlerCheck(label, btn, invoke, responseFactory) {
            btn.focus();
            let calls = 0;
            let inFlight = null;
            fetchImpl = async () => {
                calls += 1;
                inFlight = {
                    disabled: btn.disabled,
                    ariaDisabled: btn.getAttribute('aria-disabled'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                    focused: context.document.activeElement === btn,
                    text: btn.textContent,
                };
                // Re-enter while busy: must not trigger a second fetch
                await invoke();
                return responseFactory();
            };
            await invoke();
            return {
                calls,
                inFlight,
                after: {
                    disabled: btn.disabled,
                    ariaDisabled: btn.getAttribute('aria-disabled'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                    focused: context.document.activeElement === btn,
                    text: btn.textContent,
                },
            };
        }

        // 1. testAltText
        {
            const { btn } = makeButton('Test Vision API');
            out.testAltText = await runHandlerCheck(
                'testAltText',
                btn,
                () => context.testAltText(btn),
                () => makeResponse({ ok: true, status: 200, body: { success: true, message: 'OK' } }),
            );
        }

        // 2. testSmtp
        {
            const form = makeElement('form');
            const emailInput = makeElement('input');
            emailInput.setAttribute('name', 'test_email');
            emailInput.value = 'test@example.com';
            const btn = makeElement('button');
            btn.setAttribute('type', 'submit');
            btn.textContent = 'Send Test Email';
            form.appendChild(emailInput);
            form.appendChild(btn);
            out.testSmtp = await runHandlerCheck(
                'testSmtp',
                btn,
                () => context.testSmtp(form, { preventDefault() {} }),
                () => makeResponse({ ok: true, status: 200, body: { success: true, message: 'Sent' } }),
            );
        }

        // 3. discoverFeed
        {
            const form = makeElement('form');
            const urlInput = makeElement('input');
            urlInput.value = 'https://example.com';
            const nameInput = makeElement('input');
            const statusEl = makeElement('div');
            const { btn } = makeButton('Find feed URL');
            querySelectorMap.set('form[action="/api/feeds"]', form);
            elementsById.set('feed-url', urlInput);
            elementsById.set('feed-name', nameInput);
            elementsById.set('feed-discover-status', statusEl);
            out.discoverFeed = await runHandlerCheck(
                'discoverFeed',
                btn,
                () => context.discoverFeed(btn),
                () => makeResponse({ ok: true, status: 200, body: { found: true, url: 'https://example.com/feed.xml', title: 'Example' } }),
            );
        }

        // 4. readerToggleRead (All view: keeps item and updates button text)
        {
            const list = makeElement('div');
            list.classList.add('reader-item-list');
            list.dataset.view = 'all';
            const entry = makeElement('article');
            entry.classList.add('reader-entry');
            entry.dataset.feedId = '1';
            const details = makeElement('details');
            details.classList.add('reader-item');
            const btn = makeElement('button');
            btn.textContent = 'Mark read';
            entry.appendChild(details);
            entry.appendChild(btn);
            list.appendChild(entry);
            out.readerToggleRead = await runHandlerCheck(
                'readerToggleRead',
                btn,
                () => context.readerToggleRead(10, btn),
                () => makeResponse({ ok: true, status: 200, body: { is_read: true } }),
            );
        }

        // 5. readerToggleStar
        {
            const list = makeElement('div');
            list.classList.add('reader-item-list');
            list.dataset.view = 'all';
            const entry = makeElement('article');
            entry.classList.add('reader-entry');
            const btn = makeElement('button');
            btn.textContent = '☆';
            entry.appendChild(btn);
            list.appendChild(entry);
            out.readerToggleStar = await runHandlerCheck(
                'readerToggleStar',
                btn,
                () => context.readerToggleStar(10, btn),
                () => makeResponse({ ok: true, status: 200, body: { starred: true } }),
            );
        }

        // 6. readerToggleFeed
        {
            const { btn } = makeButton('Read');
            out.readerToggleFeed = await runHandlerCheck(
                'readerToggleFeed',
                btn,
                () => context.readerToggleFeed(3, btn),
                () => makeResponse({ ok: false, status: 400, body: { detail: 'Bad feed' } }),
            );
        }

        // 7. readerMarkAllRead
        {
            const { btn } = makeButton('Mark all read');
            out.readerMarkAllRead = await runHandlerCheck(
                'readerMarkAllRead',
                btn,
                () => context.readerMarkAllRead(btn),
                () => makeResponse({ ok: false, status: 500, body: { detail: 'Oops' } }),
            );
        }

        // 8. readerMarkFolderRead
        {
            const { btn } = makeButton('✓');
            out.readerMarkFolderRead = await runHandlerCheck(
                'readerMarkFolderRead',
                btn,
                () => context.readerMarkFolderRead(2, btn),
                () => makeResponse({ ok: false, status: 500, body: { detail: 'Oops' } }),
            );
        }

        // 9. readerSubmitSaveSearch (error path keeps dialog open & focus on submit button)
        {
            const { btn } = makeButton('Save search');
            const nameIn = makeElement('input');
            nameIn.value = 'Python';
            const queryIn = makeElement('input');
            queryIn.value = 'python';
            elementsById.set('save-search-submit-btn', btn);
            elementsById.set('save-search-name-input', nameIn);
            elementsById.set('save-search-query-input', queryIn);
            out.readerSubmitSaveSearch = await runHandlerCheck(
                'readerSubmitSaveSearch',
                btn,
                () => context.readerSubmitSaveSearch(makeElement('form')),
                () => makeResponse({ ok: false, status: 400, body: { detail: 'Duplicate name' } }),
            );
        }

        // 10. readerSubmitRenameSearch
        {
            const { btn } = makeButton('Save name');
            const idIn = makeElement('input');
            idIn.value = '5';
            const nameIn = makeElement('input');
            nameIn.value = 'Renamed';
            const errBox = makeElement('div');
            elementsById.set('manage-search-rename-btn', btn);
            elementsById.set('manage-search-id-input', idIn);
            elementsById.set('manage-search-name-input', nameIn);
            elementsById.set('manage-search-error', errBox);
            out.readerSubmitRenameSearch = await runHandlerCheck(
                'readerSubmitRenameSearch',
                btn,
                () => context.readerSubmitRenameSearch(makeElement('form')),
                () => makeResponse({ ok: false, status: 400, body: { detail: 'Invalid name' } }),
            );
        }

        // 11. readerConfirmDeleteSearch
        {
            const { btn } = makeButton('Confirm delete');
            const idIn = makeElement('input');
            idIn.value = '5';
            const errBox = makeElement('div');
            elementsById.set('manage-search-id-input', idIn);
            elementsById.set('manage-search-error', errBox);
            out.readerConfirmDeleteSearch = await runHandlerCheck(
                'readerConfirmDeleteSearch',
                btn,
                () => context.readerConfirmDeleteSearch(btn),
                () => makeResponse({ ok: false, status: 500, body: { detail: 'Cannot delete' } }),
            );
        }

        // 12. readerSubmitMute
        {
            const form = makeElement('form');
            const scope = makeElement('input');
            scope.setAttribute('name', 'scope');
            scope.value = 'feed';
            scope.checked = true;
            const { btn } = makeButton('Mute phrase');
            form.appendChild(scope);
            const itemIn = makeElement('input');
            itemIn.value = '9';
            const phraseIn = makeElement('input');
            phraseIn.value = 'sponsored';
            elementsById.set('mute-submit-btn', btn);
            elementsById.set('mute-item-id', itemIn);
            elementsById.set('mute-phrase-input', phraseIn);
            out.readerSubmitMute = await runHandlerCheck(
                'readerSubmitMute',
                btn,
                () => context.readerSubmitMute(form),
                () => makeResponse({ ok: false, status: 400, body: { detail: 'Too short' } }),
            );
        }

        // 13. readerOpenCompose loading state & readerSubmitCompose guard
        {
            const dlg = makeElement('dialog');
            const form = makeElement('form');
            const itemIn = makeElement('input');
            const subtitle = makeElement('p');
            const bodyEl = makeElement('textarea');
            const resultsEl = makeElement('div');
            const warnEl = makeElement('div');
            const mediaWrap = makeElement('div');
            const commentWrap = makeElement('div');
            const commentary = makeElement('input');
            const submitBtn = makeElement('button');
            submitBtn.textContent = 'Post now';
            const queueBtn = makeElement('button');
            queueBtn.textContent = 'Add to queue';
            const actions = makeElement('div');
            actions.appendChild(queueBtn);
            actions.appendChild(submitBtn);
            const destCb = makeElement('input');
            destCb.value = 'mastodon:1';
            destCb.checked = true;
            querySelectorAllMap.set('#compose-destinations input[type="checkbox"]:checked', [destCb]);
            elementsById.set('reader-compose', dlg);
            elementsById.set('reader-compose-form', form);
            elementsById.set('compose-item-id', itemIn);
            elementsById.set('compose-subtitle', subtitle);
            elementsById.set('compose-body', bodyEl);
            elementsById.set('compose-results', resultsEl);
            elementsById.set('compose-overlimit-warning', warnEl);
            elementsById.set('compose-media-wrap', mediaWrap);
            elementsById.set('compose-comment-wrap', commentWrap);
            elementsById.set('compose-commentary', commentary);
            elementsById.set('compose-submit-btn', submitBtn);
            elementsById.set('compose-queue-btn', queueBtn);

            let openInFlight = null;
            let blockedDuringLoadCalls = 0;
            fetchImpl = async (url) => {
                if (String(url).includes('/compose') && openInFlight === null) {
                    openInFlight = {
                        submitDisabled: submitBtn.disabled,
                        submitAriaDisabled: submitBtn.getAttribute('aria-disabled'),
                        submitAriaBusy: submitBtn.getAttribute('aria-busy'),
                        queueAriaDisabled: queueBtn.getAttribute('aria-disabled'),
                        queueAriaBusy: queueBtn.getAttribute('aria-busy'),
                    };
                    // Trying to submit while compose preview is loading must be blocked
                    await context.readerSubmitCompose(form, false);
                    return makeResponse({
                        ok: true,
                        status: 200,
                        body: { item: { title: 'Hello', link: 'https://example.com' }, rendered: {} },
                    });
                }
                blockedDuringLoadCalls += 1;
                return makeResponse({ ok: false, status: 500, body: { detail: 'Should not happen' } });
            };
            await context.readerOpenCompose(15);
            out.readerOpenCompose = {
                inFlight: openInFlight,
                blockedDuringLoadCalls,
                after: {
                    submitDisabled: submitBtn.disabled,
                    submitAriaDisabled: submitBtn.getAttribute('aria-disabled'),
                    submitAriaBusy: submitBtn.getAttribute('aria-busy'),
                    queueAriaDisabled: queueBtn.getAttribute('aria-disabled'),
                    queueAriaBusy: queueBtn.getAttribute('aria-busy'),
                },
            };

            bodyEl.value = 'Hello world';
            out.readerSubmitCompose = await runHandlerCheck(
                'readerSubmitCompose',
                submitBtn,
                () => context.readerSubmitCompose(form, false),
                () => makeResponse({ ok: false, status: 500, statusText: 'Err', body: { detail: 'Boom' } }),
            );
        }

        return out;
    }

    if (scenario === 'withbusy_preserves_sr_only') {
        const textNode = { nodeType: 3, textContent: 'Test' };
        const srSpan = makeElement('span');
        srSpan.nodeType = 1;
        srSpan.className = 'sr-only';
        srSpan.textContent = ' Personal Mastodon';
        const btn = makeElement('button');
        btn.childNodes = [textNode, srSpan];
        Object.defineProperty(btn, 'textContent', {
            get() { return this.childNodes.map((n) => n.textContent).join(''); },
            set(v) { this.childNodes = [{ nodeType: 3, textContent: String(v) }]; },
        });
        btn.replaceChildren = function (...nodes) { this.childNodes = nodes; };
        let inFlightText = null;
        await context.withBusy(btn, async () => {
            inFlightText = btn.textContent;
        });
        return {
            inFlightText,
            afterChildCount: btn.childNodes.length,
            afterFirstNodeType: btn.childNodes[0]?.nodeType,
            afterFirstText: btn.childNodes[0]?.textContent,
            afterSecondNodeType: btn.childNodes[1]?.nodeType,
            afterSecondClass: btn.childNodes[1]?.className,
            afterSecondText: btn.childNodes[1]?.textContent,
            afterText: btn.textContent,
        };
    }

    throw new Error('Unknown scenario: ' + scenario);
}

run().then((out) => {
    process.stdout.write(JSON.stringify(out));
}).catch((err) => {
    process.stderr.write(String(err && err.stack ? err.stack : err));
    process.exit(1);
});
"""


def _run_js_scenario(scenario: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available in PATH")
    proc = subprocess.run(
        [node, "-e", _JS_HARNESS, str(REPO_ROOT / "static" / "js" / "app.js"), scenario],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"JS scenario {scenario!r} failed:\n{proc.stderr}"
    return json.loads(proc.stdout)


class TestActionBehaviorJS:
    def test_withbusy_forwards_btn_to_showstatus_and_restores_state(self):
        out = _run_js_scenario("withbusy_forwards_btn")
        assert out["inFlightDisabled"] is False
        assert out["inFlightAriaDisabled"] == "true"
        assert out["inFlightAriaBusy"] == "true"
        assert out["inFlightFocused"] is True
        assert out["inFlightText"] == "Working..."
        assert out["fetchCalls"] == 1
        assert out["afterDisabled"] is False
        assert out["afterAriaDisabled"] is None
        assert out["afterAriaBusy"] is None
        assert out["afterFocused"] is True
        assert out["afterText"] == "Test"
        assert out["statusClass"] == "action-status action-status-success"
        assert out["statusText"] == "Connected as @alice"
        assert out["role"] == "status"
        assert out["ariaLive"] == "polite"

    def test_withbusy_zero_arg_callback_still_works(self):
        out = _run_js_scenario("withbusy_zero_arg_queue")
        assert out["afterDisabled"] is False
        assert out["afterAriaDisabled"] is None
        assert out["afterAriaBusy"] is None
        assert out["afterFocused"] is True
        assert out["afterText"] == "Post now"
        assert out["rowRemoved"] is True
        assert any("Post dispatched successfully" in m for m in out["toastMessages"])

    def test_json_error_payloads_surface_detail_error_message(self):
        out = _run_js_scenario("json_error_payloads")
        assert out["reloadCount"] == 0
        expected = {
            "testDestinationAccount": "Token revoked",
            "testFeed": "Invalid RSS XML",
            "fetchNow": "Feed is paused",
            "pauseFeed": "Not allowed",
            "retryPost": "Already delivered",
            "giveUpPost": "Post not found",
            "toggleEcho": "Echo disabled by admin",
            "queuePostNow": "Upstream rejected post",
            "testAltText": "Vision API key missing",
            "generatePokeUrl": "Poke disabled",
        }
        for name, snippet in expected.items():
            res = out["results"][name]
            assert res["cls"] == "action-status action-status-error", f"{name}: {res}"
            assert snippet in res["text"], f"{name}: expected {snippet!r} in {res['text']!r}"
            assert res["disabled"] is False, f"{name}: button stayed disabled"

    def test_html_error_pages_show_http_status_without_syntax_error(self):
        out = _run_js_scenario("html_error_pages")
        assert out["reloadCount"] == 0
        expected_status = {
            "testDestinationAccount": "HTTP 502 Bad Gateway",
            "testFeed": "HTTP 500 Internal Server Error",
            "fetchNow": "HTTP 403 Forbidden",
            "generatePokeUrl": "HTTP 502 Bad Gateway",
            "pauseFeed": "HTTP 500 Internal Server Error",
            "retryPost": "HTTP 502 Bad Gateway",
            "testAltText": "HTTP 500 Internal Server Error",
            "giveUpPost": "HTTP 403 Forbidden",
            "toggleEcho": "HTTP 502 Bad Gateway",
            "queuePostNow": "HTTP 500 Internal Server Error",
        }
        for name, status_str in expected_status.items():
            res = out["results"][name]
            assert res["cls"] == "action-status action-status-error", f"{name}: {res}"
            assert status_str in res["text"], f"{name}: expected {status_str!r} in {res['text']!r}"
            assert "Unexpected token" not in res["text"]
            assert "SyntaxError" not in res["text"]
            assert res["disabled"] is False
            assert res["btnText"] == "Go"

    def test_ok_with_empty_or_invalid_body_shows_inline_error(self):
        out = _run_js_scenario("ok_invalid_or_empty_body")
        for key in ("emptyJsonTestFeed", "html200FetchNow", "missingPreviewTestFeed"):
            res = out[key]
            assert res["cls"] == "action-status action-status-error", f"{key}: {res}"
            assert res["text"], f"{key}: expected non-empty error message"
            assert res["disabled"] is False

    def test_network_failure_shows_request_failed_and_restores_button(self):
        out = _run_js_scenario("network_failure")
        assert out["cls"] == "action-status action-status-error"
        assert out["text"] == "Request failed: Failed to fetch"
        assert out["disabled"] is False
        assert out["ariaDisabled"] is None
        assert out["ariaBusy"] is None
        assert out["focused"] is True
        assert out["btnText"] == "Fetch"

    def test_migrated_handlers_preserve_focus_set_aria_busy_and_block_reentry(self):
        out = _run_js_scenario("aria_busy_focus_and_reentry")

        expected_labels = {
            "testAltText": ("Testing...", "Test Vision API"),
            "testSmtp": ("Testing...", "Send Test Email"),
            "discoverFeed": ("Find feed URL", "Find feed URL"),
            "readerToggleRead": ("Mark read", "Mark unread"),
            "readerToggleStar": ("☆", "☆"),
            "readerToggleFeed": ("Read", "Read"),
            "readerMarkAllRead": ("Mark all read", "Mark all read"),
            "readerMarkFolderRead": ("✓", "✓"),
            "readerSubmitSaveSearch": ("Saving...", "Save search"),
            "readerSubmitRenameSearch": ("Saving...", "Save name"),
            "readerConfirmDeleteSearch": ("Deleting...", "Confirm delete"),
            "readerSubmitMute": ("Muting...", "Mute phrase"),
            "readerSubmitCompose": ("Posting...", "Post now"),
        }
        for name, (in_flight_text, after_text) in expected_labels.items():
            res = out[name]
            assert res["calls"] == 1, f"{name}: duplicate activation was not blocked"
            assert res["inFlight"]["disabled"] is False, f"{name}: native disabled must not be set"
            assert res["inFlight"]["ariaDisabled"] == "true", f"{name}: missing aria-disabled while busy"
            assert res["inFlight"]["ariaBusy"] == "true", f"{name}: missing aria-busy while busy"
            assert res["inFlight"]["focused"] is True, f"{name}: lost focus while busy"
            assert res["inFlight"]["text"] == in_flight_text, f"{name}: unexpected in-flight label"
            assert res["after"]["disabled"] is False, f"{name}: native disabled left set"
            assert res["after"]["ariaDisabled"] is None, f"{name}: aria-disabled not cleared in finally"
            assert res["after"]["ariaBusy"] is None, f"{name}: aria-busy not cleared in finally"
            assert res["after"]["focused"] is True, f"{name}: lost focus after completion"
            if name != "readerToggleStar":
                assert res["after"]["text"] == after_text, f"{name}: unexpected restored label"

        compose_open = out["readerOpenCompose"]
        assert compose_open["inFlight"] == {
            "submitDisabled": False,
            "submitAriaDisabled": "true",
            "submitAriaBusy": "true",
            "queueAriaDisabled": "true",
            "queueAriaBusy": "true",
        }
        assert compose_open["blockedDuringLoadCalls"] == 0
        assert compose_open["after"] == {
            "submitDisabled": False,
            "submitAriaDisabled": None,
            "submitAriaBusy": None,
            "queueAriaDisabled": None,
            "queueAriaBusy": None,
        }

    def test_withbusy_preserves_sr_only_child_elements(self):
        out = _run_js_scenario("withbusy_preserves_sr_only")
        assert out["inFlightText"] == "Working..."
        assert out["afterChildCount"] == 2
        assert out["afterFirstNodeType"] == 3
        assert out["afterFirstText"] == "Test"
        assert out["afterSecondNodeType"] == 1
        assert out["afterSecondClass"] == "sr-only"
        assert out["afterSecondText"] == " Personal Mastodon"
        assert out["afterText"] == "Test Personal Mastodon"
