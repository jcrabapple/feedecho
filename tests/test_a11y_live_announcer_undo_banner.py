"""Accessibility tests for shared live announcer and persistent Undo banner.

Verifies WCAG 2.2 SC 4.1.3 (Status Messages — ARIA22 / ARIA19) and SC 2.2.1
(Timing Adjustable) across Reader and Queue templates and static/js/app.js.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_HTML = (REPO_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
READER_HTML = (REPO_ROOT / "templates" / "reader.html").read_text(encoding="utf-8")
QUEUE_HTML = (REPO_ROOT / "templates" / "queue.html").read_text(encoding="utf-8")
APP_JS_PATH = REPO_ROOT / "static" / "js" / "app.js"


class TestLiveRegionMarkup:
    def test_base_mounts_polite_and_assertive_live_regions(self):
        assert 'id="fe-live-polite"' in BASE_HTML
        assert 'role="status"' in BASE_HTML
        assert 'aria-live="polite"' in BASE_HTML
        assert 'id="fe-live-assertive"' in BASE_HTML
        assert 'role="alert"' in BASE_HTML
        assert 'aria-live="assertive"' in BASE_HTML

    def test_compose_results_has_polite_live_region_semantics(self):
        assert (
            '<div id="compose-results" class="compose-results" role="status" aria-live="polite" style="display: none;"></div>'
            in READER_HTML
        )

    def test_queue_edit_tz_preview_has_live_region_semantics(self):
        assert (
            '<p id="queue-edit-tz-preview" class="hint mb-0" aria-live="polite" aria-atomic="true"></p>'
            in QUEUE_HTML
        )


class TestLiveAnnouncerAndUndoBannerBehavior:
    def test_live_announcer_reader_queue_and_persistent_undo_banner(self):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")

        harness = r"""
const fs = require('fs');
const vm = require('vm');

const code = fs.readFileSync(process.argv[1], 'utf8');

function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
        add: (...c) => c.forEach((x) => set.add(x)),
        remove: (...c) => c.forEach((x) => set.delete(x)),
        contains: (c) => set.has(c),
        toggle: (c, force) => {
            if (force === undefined) {
                if (set.has(c)) { set.delete(c); return false; }
                set.add(c); return true;
            }
            if (force) set.add(c); else set.delete(c);
            return Boolean(force);
        },
        _set: set,
    };
}

function makeEl(tag, opts = {}) {
    const attrs = Object.assign({}, opts.attrs || {});
    const classList = makeClassList(opts.classes || []);
    const el = {
        tagName: tag.toUpperCase(),
        nodeType: 1,
        id: opts.id || '',
        type: opts.type || '',
        value: opts.value || '',
        textContent: opts.textContent || '',
        innerHTML: '',
        disabled: Boolean(opts.disabled),
        hidden: Boolean(opts.hidden),
        checked: Boolean(opts.checked),
        open: Boolean(opts.open),
        style: Object.assign({}, opts.style || {}),
        dataset: Object.assign({}, opts.dataset || {}),
        children: [],
        parentElement: null,
        classList,
        _listeners: {},
        get className() { return Array.from(classList._set).join(' '); },
        set className(v) {
            classList._set.clear();
            String(v || '').split(/\s+/).filter(Boolean).forEach((c) => classList._set.add(c));
        },
        setAttribute(k, v) {
            attrs[k] = String(v);
            if (k === 'id') el.id = String(v);
        },
        getAttribute(k) { return k in attrs ? attrs[k] : null; },
        removeAttribute(k) { delete attrs[k]; },
        hasAttribute(k) { return k in attrs; },
        appendChild(child) {
            if (child && child._isFragment) {
                for (const c of child.children.slice()) el.appendChild(c);
                return child;
            }
            if (child && child.nodeType === 1) {
                child.parentElement = el;
                el.children.push(child);
            }
            return child;
        },
        replaceChildren(...nodes) {
            el.children = [];
            for (const n of nodes) el.appendChild(n);
        },
        remove() {
            if (el.parentElement) {
                el.parentElement.children = el.parentElement.children.filter((c) => c !== el);
                el.parentElement = null;
            }
        },
        addEventListener(type, fn) {
            (el._listeners[type] ||= []).push(fn);
        },
        closest(sel) {
            let cur = el;
            while (cur) {
                if (matches(cur, sel)) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
        querySelectorAll(sel) {
            const out = [];
            const walk = (node) => {
                for (const c of node.children) {
                    if (matches(c, sel)) out.push(c);
                    walk(c);
                }
            };
            walk(el);
            return out;
        },
        close() { el.open = false; },
        showModal() { el.open = true; },
        focus() { el._focused = true; },
    };
    return el;
}

function matches(el, sel) {
    return sel.split(',').map((s) => s.trim()).some((part) => {
        if (part === 'dialog[open]') return el.tagName === 'DIALOG' && Boolean(el.open);
        if (part.includes('input[type="checkbox"]:checked')) {
            return el.tagName === 'INPUT' && el.checked;
        }
        if (part.startsWith('#')) return el.id === part.slice(1);
        if (part.startsWith('.')) return el.classList.contains(part.slice(1));
        if (part === 'button') return el.tagName === 'BUTTON';
        return el.tagName === part.toUpperCase();
    });
}

function makeSandbox() {
    const body = makeEl('body');
    const polite = makeEl('div', { id: 'fe-live-polite', attrs: { role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true' } });
    const assertive = makeEl('div', { id: 'fe-live-assertive', attrs: { role: 'alert', 'aria-live': 'assertive', 'aria-atomic': 'true' } });
    body.appendChild(polite);
    body.appendChild(assertive);

    const byId = new Map([
        ['fe-live-polite', polite],
        ['fe-live-assertive', assertive],
    ]);
    const docListeners = {};
    const timers = new Map();
    let nextTimerId = 1;
    let reloadCalls = 0;
    const storageMap = new Map();
    let activeElement = null;

    const sessionStorage = {
        getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
        setItem: (k, v) => storageMap.set(k, String(v)),
        removeItem: (k) => storageMap.delete(k),
    };

    const document = {
        body,
        get activeElement() { return activeElement; },
        set activeElement(v) { activeElement = v; },
        getElementById: (id) => {
            if (byId.has(id)) return byId.get(id);
            return body.querySelector('#' + id);
        },
        querySelector: (sel) => {
            if (sel.startsWith('#') && byId.has(sel.slice(1))) return byId.get(sel.slice(1));
            return body.querySelector(sel);
        },
        querySelectorAll: (sel) => {
            if (sel === '#compose-destinations input[type="checkbox"]:checked') {
                const dest = byId.get('compose-destinations');
                return dest ? dest.querySelectorAll(sel) : [];
            }
            return body.querySelectorAll(sel);
        },
        createElement: (tag) => {
            if (tag === 'template') {
                const tpl = {
                    _html: '',
                    content: {
                        _isFragment: true,
                        children: [],
                        querySelectorAll(sel) {
                            return tpl.content.children.filter((c) => matches(c, sel));
                        },
                    },
                    set innerHTML(v) {
                        tpl._html = String(v || '');
                        const count = (tpl._html.match(/class="reader-entry"/g) || []).length;
                        tpl.content.children = [];
                        for (let i = 0; i < count; i++) {
                            tpl.content.children.push(makeEl('li', { classes: ['reader-entry'] }));
                        }
                    },
                };
                return tpl;
            }
            return makeEl(tag);
        },
        createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
        addEventListener: (type, fn) => { (docListeners[type] ||= []).push(fn); },
    };

    let fetchImpl = async () => ({ ok: true, status: 200, json: async () => ({}), text: async () => '', headers: { get: () => null } });

    const sandbox = {
        document,
        window: {
            location: { origin: 'http://localhost', search: '', reload: () => { reloadCalls += 1; } },
            scrollY: 0,
            scrollTo: () => {},
            matchMedia: () => ({ matches: false, addEventListener: () => {} }),
            addEventListener: () => {},
            history: { replaceState: () => {} },
        },
        location: { origin: 'http://localhost', search: '', reload: () => { reloadCalls += 1; } },
        navigator: { languages: ['en-US'] },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage,
        URL,
        URLSearchParams,
        FormData: class {},
        fetch: (...args) => fetchImpl(...args),
        setTimeout: (fn, ms) => {
            const id = nextTimerId++;
            timers.set(id, { fn, ms });
            return id;
        },
        clearTimeout: (id) => { timers.delete(id); },
        setInterval: () => 1,
        clearInterval: () => {},
        requestAnimationFrame: (fn) => fn(),
        console,
    };

    vm.createContext(sandbox);
    vm.runInContext(code, sandbox);

    function flushTimers(maxMs = Infinity) {
        for (const [id, entry] of Array.from(timers.entries())) {
            if (entry.ms <= maxMs) {
                timers.delete(id);
                entry.fn();
            }
        }
    }

    function dispatchKeydown(key) {
        let prevented = false;
        const ev = {
            key,
            isComposing: false,
            defaultPrevented: false,
            preventDefault() { prevented = true; ev.defaultPrevented = true; },
            target: body,
        };
        for (const fn of (docListeners.keydown || [])) fn(ev);
        return prevented;
    }

    return {
        sandbox,
        body,
        polite,
        assertive,
        byId,
        timers,
        sessionStorage,
        setFetch: (fn) => { fetchImpl = fn; },
        getReloadCalls: () => reloadCalls,
        flushTimers,
        dispatchKeydown,
    };
}

async function runAll() {
    // 1. announceStatus polite, assertive, and repeat-message clear-and-write
    const s1 = makeSandbox();
    s1.sandbox.announceStatus('First update', 'polite');
    const firstImmediate = s1.polite.textContent;
    s1.sandbox.announceStatus('First update', 'polite');
    const clearedBeforeTick = s1.polite.textContent;
    s1.flushTimers(100);
    const repeatAfterTick = s1.polite.textContent;
    s1.sandbox.announceStatus('Urgent error', 'assertive');
    const assertiveText = s1.assertive.textContent;

    // 2. readerShowNewPill announces via polite live region, pill remains plain button
    const s2 = makeSandbox();
    s2.sandbox.readerShowNewPill(3);
    const pill = s2.body.querySelector('#reader-new-pill');
    const newPillResult = {
        tag: pill.tagName,
        type: pill.type,
        role: pill.getAttribute('role'),
        ariaLive: pill.getAttribute('aria-live'),
        pillText: pill.textContent,
        announced: s2.polite.textContent,
    };

    // 3. readerLoadMore announces loaded count and end-of-list
    const s3 = makeSandbox();
    const list = makeEl('ul', { classes: ['reader-item-list'] });
    const wrap = makeEl('div', { classes: ['reader-load-more-wrap'] });
    const loadBtn = makeEl('a', { textContent: 'Load more', attrs: { href: '/reader?after=10' } });
    wrap.appendChild(loadBtn);
    s3.body.appendChild(list);
    s3.body.appendChild(wrap);
    s3.setFetch(async () => ({
        ok: true,
        status: 200,
        text: async () => '<li class="reader-entry"></li><li class="reader-entry"></li>',
        headers: { get: (h) => (h === 'X-Next-Cursor' ? '20' : null) },
    }));
    await s3.sandbox.readerLoadMore(loadBtn);
    const afterPage1 = s3.polite.textContent;

    s3.setFetch(async () => ({
        ok: true,
        status: 200,
        text: async () => '<li class="reader-entry"></li>',
        headers: { get: () => null },
    }));
    await s3.sandbox.readerLoadMore(loadBtn);
    s3.flushTimers(100);
    const afterFinalPage = s3.polite.textContent;

    // 4. readerSubmitCompose exposes failed results with role="alert" and announces outcomes
    const s4 = makeSandbox();
    const submitBtn = makeEl('button', { id: 'compose-submit-btn', textContent: 'Post now' });
    const queueBtn = makeEl('button', { id: 'compose-queue-btn', textContent: 'Add to queue' });
    const destWrap = makeEl('div', { id: 'compose-destinations' });
    destWrap.appendChild(makeEl('input', { value: 'mastodon:1', checked: true }));
    destWrap.appendChild(makeEl('input', { value: 'bluesky:2', checked: true }));
    const itemId = makeEl('input', { id: 'compose-item-id', value: '99' });
    const composeBody = makeEl('textarea', { id: 'compose-body', value: 'Test post' });
    const resultsEl = makeEl('div', { id: 'compose-results' });
    s4.byId.set('compose-submit-btn', submitBtn);
    s4.byId.set('compose-queue-btn', queueBtn);
    s4.byId.set('compose-destinations', destWrap);
    s4.byId.set('compose-item-id', itemId);
    s4.byId.set('compose-body', composeBody);
    s4.byId.set('compose-results', resultsEl);
    s4.setFetch(async () => ({
        ok: true,
        status: 200,
        json: async () => ({
            queued: false,
            results: [
                { destination: 'Mastodon', success: true, post_url: 'https://example.com/1' },
                { destination: 'Bluesky', success: false, error_message: 'Rate limited' },
            ],
        }),
    }));
    await s4.sandbox.readerSubmitCompose(makeEl('form'), false);
    const composeItems = resultsEl.children.map((c) => ({
        className: c.className,
        role: c.getAttribute('role'),
        text: c.textContent,
    }));
    const composeAssertive = s4.assertive.textContent;

    // 5. updateQueueEditPreview announces invalid date as assertive alert without moving focus
    const s5 = makeSandbox();
    const qForm = makeEl('form', { id: 'queue-edit-form', dataset: { postStatus: 'queued' } });
    const localInput = makeEl('input', { id: 'queue-edit-local-dt', value: 'not-a-date' });
    const utcInput = makeEl('input', { id: 'queue-edit-utc-dt', value: '' });
    const preview = makeEl('p', { id: 'queue-edit-tz-preview', attrs: { 'aria-live': 'polite' } });
    s5.byId.set('queue-edit-form', qForm);
    s5.byId.set('queue-edit-local-dt', localInput);
    s5.byId.set('queue-edit-utc-dt', utcInput);
    s5.byId.set('queue-edit-tz-preview', preview);
    s5.sandbox.document.activeElement = localInput;
    const validBad = s5.sandbox.updateQueueEditPreview();
    const badState = {
        valid: validBad,
        role: preview.getAttribute('role'),
        ariaLive: preview.getAttribute('aria-live'),
        text: preview.textContent,
        assertive: s5.assertive.textContent,
        focusStayed: s5.sandbox.document.activeElement === localInput,
    };
    localInput.value = '2026-12-31T14:30';
    const validGood = s5.sandbox.updateQueueEditPreview();
    const goodState = {
        valid: validGood,
        role: preview.getAttribute('role'),
        ariaLive: preview.getAttribute('aria-live'),
    };

    // 6 & 7. Persistent Undo banner: no expiry timers, Dismiss + Escape + modal guard + replacement
    const s6 = makeSandbox();
    s6.sessionStorage.setItem('feedecho-reader-undo', JSON.stringify({ ids: [1, 2], at: Date.now() }));
    s6.sandbox.readerUndoToast([1, 2]);
    const undoBanner = s6.body.querySelector('.reader-undo-toast');
    const undoButtons = undoBanner.querySelectorAll('button').map((b) => b.textContent);
    const expiryTimers = Array.from(s6.timers.values()).filter((t) => t.ms >= 1000).length;

    // Escape while a modal dialog is open must NOT dismiss the Undo banner
    const modal = makeEl('dialog', { open: true });
    s6.body.appendChild(modal);
    s6.dispatchKeydown('Escape');
    const stillPresentWithModal = Boolean(s6.body.querySelector('.reader-undo-toast'));
    modal.open = false;

    // Escape with no modal dialog open dismisses the Undo banner and clears sessionStorage
    s6.dispatchKeydown('Escape');
    const removedAfterEscape = !s6.body.querySelector('.reader-undo-toast');
    const storageAfterEscape = s6.sessionStorage.getItem('feedecho-reader-undo');

    // Clicking Dismiss removes banner and clears sessionStorage
    s6.sessionStorage.setItem('feedecho-reader-undo', JSON.stringify({ ids: [3], at: Date.now() }));
    s6.sandbox.readerUndoToast([3]);
    const dismissBtn = s6.body.querySelector('.reader-undo-toast-dismiss');
    dismissBtn.onclick();
    const removedAfterDismiss = !s6.body.querySelector('.reader-undo-toast');
    const storageAfterDismiss = s6.sessionStorage.getItem('feedecho-reader-undo');

    return {
        announcer: { firstImmediate, clearedBeforeTick, repeatAfterTick, assertiveText },
        newPill: newPillResult,
        loadMore: { afterPage1, afterFinalPage },
        compose: { composeItems, composeAssertive },
        queueEdit: { badState, goodState },
        undoBanner: {
            undoButtons,
            expiryTimers,
            stillPresentWithModal,
            removedAfterEscape,
            storageAfterEscape,
            removedAfterDismiss,
            storageAfterDismiss,
        },
    };
}

runAll().then((out) => process.stdout.write(JSON.stringify(out))).catch((e) => {
    console.error(e);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", harness, str(APP_JS_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"JS harness failed:\n{proc.stderr}"
        out = json.loads(proc.stdout)

        assert out["announcer"] == {
            "firstImmediate": "First update",
            "clearedBeforeTick": "",
            "repeatAfterTick": "First update",
            "assertiveText": "Urgent error",
        }

        assert out["newPill"] == {
            "tag": "BUTTON",
            "type": "button",
            "role": None,
            "ariaLive": None,
            "pillText": "3 new — Load",
            "announced": "3 new articles available",
        }

        assert out["loadMore"] == {
            "afterPage1": "Loaded 2 more articles.",
            "afterFinalPage": "Loaded 1 more article. All articles loaded.",
        }

        assert out["compose"]["composeItems"] == [
            {
                "className": "compose-res-item is-success",
                "role": None,
                "text": "✓ Mastodon: posted successfully (view in History)",
            },
            {
                "className": "compose-res-item is-error",
                "role": "alert",
                "text": "✗ Bluesky: Rate limited",
            },
        ]
        assert "Mastodon: posted successfully" in out["compose"]["composeAssertive"]
        assert "Bluesky: Rate limited" in out["compose"]["composeAssertive"]

        assert out["queueEdit"]["badState"] == {
            "valid": False,
            "role": "alert",
            "ariaLive": "assertive",
            "text": "Select a valid local date and time.",
            "assertive": "Select a valid local date and time.",
            "focusStayed": True,
        }
        assert out["queueEdit"]["goodState"] == {
            "valid": True,
            "role": None,
            "ariaLive": "polite",
        }

        assert out["undoBanner"] == {
            "undoButtons": ["Undo", "Dismiss"],
            "expiryTimers": 0,
            "stillPresentWithModal": True,
            "removedAfterEscape": True,
            "storageAfterEscape": None,
            "removedAfterDismiss": True,
            "storageAfterDismiss": None,
        }
