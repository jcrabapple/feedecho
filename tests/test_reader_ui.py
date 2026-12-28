"""Phase 3: reader page + read/star actions (issue #11)."""

import pytest
from fastapi.testclient import TestClient

import database
import security
import settings
from app import app


@pytest.fixture
def single_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-single.db")
    database.init_db()
    import scheduler
    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 1)",
            ("F", "https://example.com/feed"),
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, is_read)"
            " VALUES (1, 'a', 'Item A', 0)"
        )
        db.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, is_read)"
            " VALUES (1, 'b', 'Item B', 1)"
        )
    return settings


class TestReaderPageSingle:
    def test_renders_reader(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader")
        assert resp.status_code == 200
        assert "Reader" in resp.text
        assert "Item A" in resp.text

    def test_unread_view_hides_read_items(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader?view=unread")
        assert "Item A" in resp.text
        assert "Item B" not in resp.text

    def test_all_view_shows_everything(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader?view=all")
        assert "Item A" in resp.text and "Item B" in resp.text

    def test_reader_uses_unified_action_buttons(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader", params={"view": "all"})
        text = resp.text
        assert "action-btn" in text
        assert "aria-pressed" in text
        assert "M12 2l3.09 6.26" in text  # SVG star icon (replaced the ☆/★ glyph)

    def test_reader_hides_read_disabled_feeds(self, single_env):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feeds (name, url, read_enabled) VALUES (?, ?, 0)",
                ("Hidden", "https://example.com/hidden"),
            )
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'h', 'Hidden Item')"
            )
        with TestClient(app) as c:
            resp = c.get("/reader?view=all")
        assert "Hidden Item" not in resp.text
        assert "Hidden" not in resp.text

    def test_toggle_read(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/1/read").json()["is_read"] is True
            assert c.post("/api/reader/1/read").json()["is_read"] is False

    def test_toggle_star(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/1/star").json()["starred"] is True

    def test_mark_all_read(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/reader/mark-all-read").status_code == 200
        with database.get_db() as db:
            unread = db.execute(
                "SELECT COUNT(*) AS c FROM feed_items WHERE is_read = 0"
            ).fetchone()["c"]
        assert unread == 0

    def test_reader_toggle(self, single_env):
        with TestClient(app) as c:
            assert c.post("/api/feeds/1/reader-toggle").json()["read_enabled"] is False
            assert c.post("/api/feeds/1/reader-toggle").json()["read_enabled"] is True


@pytest.fixture
def multi_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-multi.db")
    database.init_db()
    import scheduler
    monkeypatch.setattr(scheduler, "fetch_feed", lambda url: {"items": []})
    with database.get_db() as db:
        for uid, email in ((11, "a@example.com"), (12, "b@example.com")):
            db.execute(
                "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, '', 'paid')",
                (uid, email),
            )
        db.execute("INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)", ("A feed", "u", 11))
        db.execute("INSERT INTO feeds (name, url, user_id) VALUES (?, ?, ?)", ("B feed", "u", 12))
        db.execute("INSERT INTO feed_items (feed_id, item_id, title) VALUES (1, 'a', 'A item')")
        db.execute("INSERT INTO feed_items (feed_id, item_id, title) VALUES (2, 'b', 'B item')")
    return settings


def _as(client, uid, email):
    client.cookies.set("feedecho_session", security.sign_session(uid, email))
    return client


class TestReaderScoping:
    def test_cannot_toggle_another_users_item(self, multi_env):
        with TestClient(app) as c:
            _as(c, 11, "a@example.com")
            assert c.post("/api/reader/2/read").status_code == 404
            assert c.post("/api/reader/2/star").status_code == 404

    def test_mark_all_read_scoped_to_owner(self, multi_env):
        with TestClient(app) as c:
            _as(c, 11, "a@example.com")
            assert c.post("/api/reader/mark-all-read").status_code == 200
        with database.get_db() as db:
            a = db.execute("SELECT is_read FROM feed_items WHERE id = 1").fetchone()["is_read"]
            b = db.execute("SELECT is_read FROM feed_items WHERE id = 2").fetchone()["is_read"]
        assert a == 1 and b == 0



class TestReaderSearch:
    def test_search_matches_title(self, single_env):
        with TestClient(app) as c:
            assert "Item A" in c.get("/reader", params={"q": "item a"}).text

    def test_search_matches_body_and_ignores_unread(self, single_env):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO feed_items (feed_id, item_id, title, content, is_read)"
                " VALUES (1, 'c', 'Read Me', 'A distinctive body phrase', 1)"
            )
        with TestClient(app) as c:
            # body match, and the item is read so the unread filter must be bypassed
            assert "Read Me" in c.get("/reader", params={"q": "distinctive body"}).text

    def test_search_is_case_insensitive(self, single_env):
        with TestClient(app) as c:
            assert "Item A" in c.get("/reader", params={"q": "ITEM A"}).text

    def test_search_no_results(self, single_env):
        with TestClient(app) as c:
            resp = c.get("/reader", params={"q": "zzzznothing"})
        assert "No results for" in resp.text


class TestReaderAccessibility:
    def test_filter_tabs_use_nav_landmark_without_tablist(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        assert 'role="tablist"' not in html
        nav_match = re.search(
            r'<nav\b[^>]*class="reader-tabs"[^>]*aria-label="Filter"[^>]*>(.*?)</nav>',
            html,
            re.DOTALL,
        )
        assert nav_match is not None
        nav_html = nav_match.group(1)

        # Only the active view link ("All") has aria-current="page"
        current_links = re.findall(
            r'<a\b[^>]*aria-current="page"[^>]*>([^<]+)</a>', nav_html
        )
        assert current_links == ["All"]

    def test_filter_tabs_omit_aria_current_during_search(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"q": "item"}).text

        nav_match = re.search(
            r'<nav\b[^>]*class="reader-tabs"[^>]*>(.*?)</nav>',
            html,
            re.DOTALL,
        )
        assert nav_match is not None
        assert 'aria-current="page"' not in nav_match.group(1)

    def test_active_sidebar_links_set_aria_current_page(self, single_env):
        import re

        with database.get_db() as db:
            db.execute("INSERT INTO folders (id, name) VALUES (10, 'Tech')")
            db.execute(
                "INSERT INTO feeds (id, name, url, read_enabled, folder_id)"
                " VALUES (2, 'Folder Feed', 'https://example.com/folder-feed', 1, 10)"
            )
            db.execute(
                "INSERT INTO saved_searches (id, name, query)"
                " VALUES (20, 'My Search', 'item')"
            )

        with TestClient(app) as c:
            # Active saved search
            html = c.get("/reader", params={"saved": "20"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?saved=20[^"]*"[^>]*aria-current="page"',
                html,
            )

            # Active folder
            html = c.get("/reader", params={"folder": "10"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?folder=10(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

            # Active feed inside a folder
            html = c.get("/reader", params={"feed": "2"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?feed=2(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

            # Active uncategorized feed
            html = c.get("/reader", params={"feed": "1"}).text
            assert re.search(
                r'<a\b[^>]*href="/reader\?feed=1(?:&|&amp;)view=unread"[^>]*aria-current="page"',
                html,
            )

    def test_delivery_links_are_outside_summary_and_in_item_body(self, single_env):
        import re

        with database.get_db() as db:
            db.execute(
                "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, enabled, one_shot)"
                " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 1, 0)"
            )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, item_url, status)"
                " VALUES (1, 'a', 'Item A', 'https://example.com/a', 'success')"
            )

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        summaries = re.findall(r"<summary\b[^>]*>(.*?)</summary>", html, re.DOTALL)
        assert summaries
        for summary in summaries:
            assert "<a " not in summary
        assert any("reader-badge-delivery" in s and "Echoed" in s for s in summaries)

        bodies = re.findall(
            r'<div class="reader-item-body">(.*?)</details>', html, re.DOTALL
        )
        assert any(
            'href="/history?feed=1&amp;item_id=a"' in b
            or 'href="/history?feed=1&item_id=a"' in b
            for b in bodies
        )

    def test_star_toggle_keeps_static_aria_label_with_dynamic_aria_pressed(
        self, single_env
    ):
        import pathlib
        import re

        with database.get_db() as db:
            db.execute("UPDATE feed_items SET starred = 1 WHERE item_id = 'b'")

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        star_buttons = re.findall(
            r'<button\b[^>]*class="[^"]*action-btn--star[^"]*"[^>]*>', html
        )
        assert len(star_buttons) == 2
        for btn in star_buttons:
            assert 'aria-label="Star"' in btn
            assert 'aria-label="Unstar"' not in btn
        assert any('aria-pressed="false"' in btn for btn in star_buttons)
        assert any('aria-pressed="true"' in btn for btn in star_buttons)

        app_js = (
            pathlib.Path(__file__).resolve().parent.parent
            / "static"
            / "js"
            / "app.js"
        ).read_text(encoding="utf-8")
        fn_match = re.search(
            r"function readerApplyStar\([^)]*\)\s*\{([^}]*)\}", app_js
        )
        assert fn_match is not None
        assert "aria-pressed" in fn_match.group(1)
        assert "aria-label" not in fn_match.group(1)

    def test_shortcuts_dialog_renders_persistent_toggle(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        dialog_match = re.search(
            r'<dialog\b[^>]*id="reader-shortcuts"[^>]*>(.*?)</dialog>',
            html,
            re.DOTALL,
        )
        assert dialog_match is not None
        dialog_html = dialog_match.group(1)
        assert 'id="reader-shortcuts-enabled"' in dialog_html
        assert 'type="checkbox"' in dialog_html
        assert "Enable single-key shortcuts" in dialog_html
        assert "readerToggleShortcuts(this.checked)" in dialog_html

    def test_reader_keyboard_guards_and_shortcut_toggle_behavior(self):
        import json
        import pathlib
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("node is not available in PATH")

        app_js_path = (
            pathlib.Path(__file__).resolve().parent.parent
            / "static"
            / "js"
            / "app.js"
        )

        harness = r"""
const fs = require('fs');
const vm = require('vm');

const code = fs.readFileSync(process.argv[1], 'utf8');

function runScenario(storageThrows) {
    const listeners = {};
    const store = new Map();
    let blockStorage = false;
    const localStorage = {
        getItem(k) {
            if (blockStorage) throw new Error('blocked');
            return store.has(k) ? store.get(k) : null;
        },
        setItem(k, v) {
            if (blockStorage) throw new Error('blocked');
            store.set(k, String(v));
        },
        removeItem(k) {
            if (blockStorage) throw new Error('blocked');
            store.delete(k);
        },
    };
    const sessionStorage = {
        getItem() { return null; },
        setItem() {},
        removeItem() {},
    };

    function makeNode(tag, opts = {}) {
        const classes = new Set(opts.classes || []);
        const attrs = Object.assign({}, opts.attrs || {});
        const node = {
            nodeType: 1,
            tagName: tag.toUpperCase(),
            id: opts.id || '',
            open: Boolean(opts.open),
            checked: Boolean(opts.checked),
            isContentEditable: Boolean(opts.isContentEditable),
            dataset: Object.assign({}, opts.dataset || {}),
            parentElement: opts.parentElement || null,
            classList: {
                contains: (c) => classes.has(c),
                add: (c) => classes.add(c),
                remove: (c) => classes.delete(c),
                toggle: (c, force) => {
                    if (typeof force === 'boolean') {
                        if (force) classes.add(c); else classes.delete(c);
                    } else if (classes.has(c)) classes.delete(c);
                    else classes.add(c);
                },
            },
            getAttribute: (k) => (k in attrs ? attrs[k] : null),
            setAttribute: (k, v) => { attrs[k] = String(v); },
            removeAttribute: (k) => { delete attrs[k]; },
            scrollIntoView() { node._scrolled = (node._scrolled || 0) + 1; },
            focus() { node._focused = (node._focused || 0) + 1; },
            click() { node._clicked = (node._clicked || 0) + 1; },
            showModal() { node.open = true; },
            close() { node.open = false; },
            matches(sel) {
                return sel.split(',').map((s) => s.trim()).some((part) => {
                    if (part === 'a[href]') return node.tagName === 'A' && 'href' in attrs;
                    if (part === '[contenteditable]') return node.isContentEditable || 'contenteditable' in attrs;
                    const roleMatch = part.match(/^\[role="([^"]+)"\]$/);
                    if (roleMatch) return attrs.role === roleMatch[1];
                    return node.tagName === part.toUpperCase();
                });
            },
            closest(sel) {
                let cur = node;
                while (cur) {
                    if (cur.matches && cur.matches(sel)) return cur;
                    cur = cur.parentElement;
                }
                return null;
            },
            querySelector() { return null; },
            querySelectorAll() { return []; },
        };
        return node;
    }

    function makeEntry(id) {
        const details = makeNode('details', { classes: ['reader-item', 'unread'] });
        const summary = makeNode('summary');
        const readBtn = makeNode('button', { attrs: { onclick: `readerToggleRead(${id}, this)` } });
        const starBtn = makeNode('button', { attrs: { onclick: `readerToggleStar(${id}, this)` } });
        const entry = makeNode('li', { classes: ['reader-entry'], dataset: { itemId: String(id), feedId: '1' } });
        entry.querySelector = (sel) => {
            if (sel === 'details.reader-item') return details;
            if (sel === 'summary') return summary;
            if (sel === 'button[onclick*="readerToggleRead"]') return readBtn;
            if (sel === 'button[onclick*="readerToggleStar"]') return starBtn;
            return null;
        };
        return { entry, details, summary, readBtn, starBtn };
    }

    const e1 = makeEntry(1);
    const e2 = makeEntry(2);
    const entries = [e1.entry, e2.entry];
    const readerContainer = makeNode('div', { classes: ['reader'], dataset: { maxItemId: '0', view: 'all' } });
    const shortcutsDialog = makeNode('dialog', { id: 'reader-shortcuts', open: false });
    const composeDialog = makeNode('dialog', { id: 'reader-compose', open: false });
    const shortcutsCheckbox = makeNode('input', { id: 'reader-shortcuts-enabled', checked: true });
    const body = makeNode('body');

    const document = {
        body,
        documentElement: { getAttribute: () => 'dark', setAttribute: () => {} },
        addEventListener(type, fn) {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        },
        getElementById(id) {
            if (id === 'reader-shortcuts') return shortcutsDialog;
            if (id === 'reader-compose') return composeDialog;
            if (id === 'reader-shortcuts-enabled') return shortcutsCheckbox;
            return null;
        },
        querySelector(sel) {
            if (sel === '.reader') return readerContainer;
            if (sel === '.reader-entry') return entries[0];
            if (sel === '.reader-entry.reader-current') {
                return entries.find((e) => e.classList.contains('reader-current')) || null;
            }
            if (sel === 'dialog[open]') {
                if (shortcutsDialog.open) return shortcutsDialog;
                if (composeDialog.open) return composeDialog;
                return null;
            }
            return null;
        },
        querySelectorAll(sel) {
            if (sel === '.reader-entry') return entries;
            return [];
        },
    };

    const windowObj = {
        document,
        localStorage,
        sessionStorage,
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        addEventListener() {},
        location: { search: '', href: 'http://localhost/reader', origin: 'http://localhost' },
    };

    const sandbox = {
        window: windowObj,
        document,
        navigator: { languages: ['en-US'] },
        location: windowObj.location,
        localStorage,
        sessionStorage,
        URL,
        URLSearchParams,
        console,
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: (fn) => fn(),
        fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
    };
    vm.createContext(sandbox);
    vm.runInContext(code, sandbox);

    function dispatchKey(key, target, extra = {}) {
        const ev = Object.assign({
            key,
            target: target || body,
            metaKey: false,
            ctrlKey: false,
            altKey: false,
            shiftKey: false,
            isComposing: false,
            defaultPrevented: false,
            preventDefault() { this.defaultPrevented = true; },
        }, extra);
        for (const fn of (listeners.keydown || [])) fn(ev);
        return ev;
    }

    if (storageThrows) {
        blockStorage = true;
        const defaultEnabled = sandbox.readerShortcutsEnabled();
        sandbox.readerApplyShortcuts();
        const checkedInitially = shortcutsCheckbox.checked;
        sandbox.readerToggleShortcuts(false);
        const disabledInMemory = sandbox.readerShortcutsEnabled();
        const checkedAfterDisable = shortcutsCheckbox.checked;
        return { defaultEnabled, checkedInitially, disabledInMemory, checkedAfterDisable };
    }

    // 1. Enter on interactive controls must NOT preventDefault or toggle details
    const link = makeNode('a', { attrs: { href: 'https://example.com' } });
    const btn = makeNode('button');
    const summarySpan = makeNode('span', { parentElement: e1.summary });
    const roleBtn = makeNode('div', { attrs: { role: 'button' } });
    const roleLink = makeNode('span', { attrs: { role: 'link' } });
    const roleTab = makeNode('div', { attrs: { role: 'tab' } });
    const audio = makeNode('audio');
    const video = makeNode('video');

    const interactiveResults = {};
    for (const [name, target] of Object.entries({
        link,
        btn,
        summary: e1.summary,
        summarySpan,
        roleBtn,
        roleLink,
        roleTab,
        audio,
        video,
    })) {
        e1.details.open = false;
        const ev = dispatchKey('Enter', target);
        interactiveResults[name] = { prevented: ev.defaultPrevented, opened: e1.details.open };
    }

    // 2. Enter on non-interactive body DOES toggle details
    e1.details.open = false;
    const bodyEnter = dispatchKey('Enter', body);
    const bodyEnterResult = { prevented: bodyEnter.defaultPrevented, opened: e1.details.open };

    // 3. isComposing and defaultPrevented return early
    e1.details.open = false;
    const composingEv = dispatchKey('Enter', body, { isComposing: true });
    const composingResult = { prevented: composingEv.defaultPrevented, opened: e1.details.open };
    const prePreventedEv = dispatchKey('o', body, { defaultPrevented: true });
    const prePreventedResult = { opened: e1.details.open };

    // 4. Open dialog blocks Enter and single-key shortcuts
    e1.details.open = false;
    composeDialog.open = true;
    const dialogEnter = dispatchKey('Enter', body);
    const dialogJ = dispatchKey('j', body);
    const dialogO = dispatchKey('o', body);
    const dialogQ = dispatchKey('?', body);
    const dialogBlocked = {
        enterPrevented: dialogEnter.defaultPrevented,
        detailsOpened: e1.details.open,
        shortcutsOpened: shortcutsDialog.open,
        movedToFirst: e1.entry.classList.contains('reader-current'),
    };
    composeDialog.open = false;

    // 5. Enabled single-key shortcuts work
    dispatchKey('j', body);
    const movedFirst = e1.entry.classList.contains('reader-current');
    dispatchKey('j', body);
    const movedSecond = e2.entry.classList.contains('reader-current');
    dispatchKey('k', body);
    const movedBackFirst = e1.entry.classList.contains('reader-current');
    dispatchKey('o', body);
    const oOpened = e1.details.open;
    dispatchKey('m', body);
    const mClicked = e1.readBtn._clicked || 0;
    dispatchKey('s', body);
    const sClicked = e1.starBtn._clicked || 0;
    dispatchKey('?', body);
    const qOpened = shortcutsDialog.open;
    shortcutsDialog.close();

    // 6. Disabling shortcuts persists '0', syncs checkbox, and skips j/k/o/m/s/?
    sandbox.readerToggleShortcuts(false);
    const storedDisabled = store.get('feedecho-reader-shortcuts');
    const checkboxAfterDisable = shortcutsCheckbox.checked;
    e1.details.open = false;
    const prevM = e1.readBtn._clicked || 0;
    const prevS = e1.starBtn._clicked || 0;
    dispatchKey('j', body);
    dispatchKey('k', body);
    dispatchKey('o', body);
    dispatchKey('m', body);
    dispatchKey('s', body);
    dispatchKey('?', body);
    const disabledEffects = {
        stillOnFirst: e1.entry.classList.contains('reader-current'),
        detailsOpened: e1.details.open,
        mDelta: (e1.readBtn._clicked || 0) - prevM,
        sDelta: (e1.starBtn._clicked || 0) - prevS,
        dialogOpened: shortcutsDialog.open,
    };

    // 7. readerShowShortcuts syncs checkbox from localStorage and re-enabling restores shortcuts
    shortcutsCheckbox.checked = true; // stale UI state
    sandbox.readerShowShortcuts();
    const syncedOnShow = shortcutsCheckbox.checked;
    shortcutsDialog.close();
    sandbox.readerToggleShortcuts(true);
    const storedEnabled = store.get('feedecho-reader-shortcuts');
    dispatchKey('o', body);
    const reenabledO = e1.details.open;

    return {
        interactiveResults,
        bodyEnterResult,
        composingResult,
        prePreventedResult,
        dialogBlocked,
        enabledShortcuts: { movedFirst, movedSecond, movedBackFirst, oOpened, mClicked, sClicked, qOpened },
        storedDisabled,
        checkboxAfterDisable,
        disabledEffects,
        syncedOnShow,
        storedEnabled,
        reenabledO,
    };
}

process.stdout.write(JSON.stringify({
    normal: runScenario(false),
    storageBlocked: runScenario(true),
}));
"""

        proc = subprocess.run(
            [node, "-e", harness, str(app_js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"JS harness failed:\n{proc.stderr}"
        out = json.loads(proc.stdout)

        normal = out["normal"]
        for name, res in normal["interactiveResults"].items():
            assert res == {"prevented": False, "opened": False}, f"{name}: {res}"

        assert normal["bodyEnterResult"] == {"prevented": True, "opened": True}
        assert normal["composingResult"] == {"prevented": False, "opened": False}
        assert normal["prePreventedResult"] == {"opened": False}
        assert normal["dialogBlocked"] == {
            "enterPrevented": False,
            "detailsOpened": False,
            "shortcutsOpened": False,
            "movedToFirst": False,
        }
        assert normal["enabledShortcuts"] == {
            "movedFirst": True,
            "movedSecond": True,
            "movedBackFirst": True,
            "oOpened": True,
            "mClicked": 1,
            "sClicked": 1,
            "qOpened": True,
        }
        assert normal["storedDisabled"] == "0"
        assert normal["checkboxAfterDisable"] is False
        assert normal["disabledEffects"] == {
            "stillOnFirst": True,
            "detailsOpened": False,
            "mDelta": 0,
            "sDelta": 0,
            "dialogOpened": False,
        }
        assert normal["syncedOnShow"] is False
        assert normal["storedEnabled"] == "1"
        assert normal["reenabledO"] is True

        blocked = out["storageBlocked"]
        assert blocked == {
            "defaultEnabled": True,
            "checkedInitially": True,
            "disabledInMemory": False,
            "checkedAfterDisable": False,
        }


class TestReaderShortcutsFullTextAndSidebar:
    def test_shortcuts_dialog_lists_v_c_slash_and_shift_a(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        m = re.search(
            r'<dialog id="reader-shortcuts"[^>]*>(.*?)</dialog>', html, re.DOTALL
        )
        assert m is not None
        dlg = m.group(1)
        assert "<kbd>v</kbd>" in dlg and "Open original article" in dlg
        assert "<kbd>c</kbd>" in dlg and "Compose or toggle full text" in dlg
        assert "<kbd>/</kbd>" in dlg and "Focus search" in dlg
        assert "<kbd>Shift+A</kbd>" in dlg and "Mark all read" in dlg

    def test_sidebar_renders_inline_feed_and_folder_controls_and_dialogs(self, single_env):
        with database.get_db() as db:
            db.execute("INSERT INTO folders (id, name) VALUES (10, 'Tech News')")
            db.execute("UPDATE feeds SET folder_id = 10 WHERE id = 1")

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all"}).text

        assert 'id="reader-add-feed-btn"' in html
        assert "+ Feed" in html
        assert 'id="reader-add-folder-btn"' in html
        assert "+ Folder" in html
        assert 'class="reader-folder-rename"' in html
        assert 'aria-label="Rename Tech News folder"' in html
        assert 'class="reader-feed-move"' in html
        assert 'aria-label="Move F to folder"' in html
        assert 'id="reader-add-feed-dialog"' in html
        assert 'id="reader-add-folder-dialog"' in html
        assert 'id="reader-rename-folder-dialog"' in html
        assert 'id="reader-move-feed-dialog"' in html

    def test_fulltext_zero_explicitly_disables_fulltext(self, single_env):
        import re

        with TestClient(app) as c:
            html = c.get("/reader", params={"view": "all", "fulltext": "0"}).text

        m = re.search(r'<button[^>]*id="reader-fulltext-btn"[^>]*>', html)
        assert m is not None
        assert 'aria-pressed="false"' in m.group(0)

    def test_new_shortcuts_and_fulltext_persistence_runtime(self):
        import json
        import pathlib
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")

        app_js_path = (
            pathlib.Path(__file__).resolve().parent.parent / "static" / "js" / "app.js"
        )
        assert "prompt('Rename folder:'" not in app_js_path.read_text(encoding="utf-8")

        harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');

function runHarness({ hasEntries, hasCompose, initialSearch, initialFullTextStore }) {
    const listeners = {};
    const store = new Map();
    if (initialFullTextStore !== undefined) {
        store.set('feedecho-reader-fulltext', initialFullTextStore);
    }
    const localStorage = {
        getItem: (k) => (store.has(k) ? store.get(k) : null),
        setItem: (k, v) => { store.set(k, String(v)); },
        removeItem: (k) => { store.delete(k); },
    };
    const sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };

    function makeNode(tag, opts = {}) {
        const classes = new Set(opts.classes || []);
        const attrs = Object.assign({}, opts.attrs || {});
        return {
            tagName: tag.toUpperCase(),
            nodeType: 1,
            id: opts.id || '',
            href: opts.href || attrs.href || '',
            dataset: Object.assign({}, opts.dataset || {}),
            style: {},
            disabled: false,
            textContent: opts.textContent || '',
            classList: {
                add: (...c) => c.forEach((x) => classes.add(x)),
                remove: (...c) => c.forEach((x) => classes.delete(x)),
                toggle: (c, f) => (f === undefined ? (classes.has(c) ? (classes.delete(c), false) : (classes.add(c), true)) : (f ? classes.add(c) : classes.delete(c), f)),
                contains: (c) => classes.has(c),
            },
            setAttribute(k, v) { attrs[k] = String(v); },
            getAttribute(k) { return k in attrs ? attrs[k] : null; },
            removeAttribute(k) { delete attrs[k]; },
            hasAttribute(k) { return k in attrs; },
            focus() { this._focused = (this._focused || 0) + 1; },
            select() { this._selected = (this._selected || 0) + 1; },
            click() { this._clicked = (this._clicked || 0) + 1; if (opts.onClick) opts.onClick(); },
            scrollIntoView() {},
            addEventListener() {},
            querySelector: opts.querySelector || (() => null),
            querySelectorAll: opts.querySelectorAll || (() => []),
            closest: () => null,
        };
    }

    const searchInput = makeNode('input', { attrs: { name: 'q', type: 'search' } });
    const markAllBtn = makeNode('button', { attrs: { onclick: 'readerMarkAllRead(this)' } });
    const fulltextBtn = makeNode('button', { id: 'reader-fulltext-btn', attrs: { 'aria-pressed': 'false' } });
    const composeBtn = makeNode('button', { classes: ['reader-compose-open'], attrs: { onclick: 'readerOpenCompose(1)' } });
    const origLink = makeNode('a', { classes: ['action-btn', 'action-btn--primary'], href: 'https://example.com/article-1', attrs: { target: '_blank' } });
    const entry = makeNode('li', {
        classes: ['reader-entry'],
        querySelector: (sel) => {
            if (sel.includes('action-btn--primary') || sel.includes('target="_blank"')) return origLink;
            if (sel.includes('reader-compose-open')) return hasCompose ? composeBtn : null;
            return null;
        },
    });
    const readerEl = makeNode('div', { classes: ['reader'] });
    const openDialog = makeNode('dialog', { id: 'reader-add-folder-dialog' });
    openDialog.open = false;

    const document = {
        documentElement: { setAttribute() {}, getAttribute: () => 'light' },
        body: makeNode('body'),
        addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
        getElementById(id) {
            if (id === 'reader-fulltext-btn') return fulltextBtn;
            return null;
        },
        querySelector(sel) {
            if (sel === '.reader') return readerEl;
            if (sel === 'dialog[open]') return openDialog.open ? openDialog : null;
            if (sel === '.reader-entry' || sel === '.reader-entry.reader-current') return hasEntries ? entry : null;
            if (sel === '.reader-search input[name="q"]') return searchInput;
            if (sel === 'button[onclick*="readerMarkAllRead"]') return markAllBtn;
            return null;
        },
        querySelectorAll(sel) {
            if (sel === '.reader-entry') return hasEntries ? [entry] : [];
            return [];
        },
        createElement: (tag) => makeNode(tag),
    };

    const openedWindows = [];
    const replacedUrls = [];
    let assignedLocation = null;
    const locationObj = {
        search: initialSearch || '',
        href: 'http://localhost/reader' + (initialSearch || ''),
        origin: 'http://localhost',
        replace(u) { replacedUrls.push(String(u)); },
        reload() {},
    };
    const windowObj = {
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        addEventListener() {},
        open(url, target, features) { openedWindows.push({ url, target, features }); },
        get location() { return locationObj; },
        set location(val) { assignedLocation = String(val); },
    };

    const sandbox = {
        window: windowObj,
        document,
        navigator: { languages: ['en-US'] },
        location: locationObj,
        localStorage,
        sessionStorage,
        URL,
        URLSearchParams,
        console,
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: (fn) => fn(),
        fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
    };
    vm.createContext(sandbox);
    vm.runInContext(code, sandbox);

    function dispatchKey(key, target, extra = {}) {
        const ev = Object.assign({
            key,
            target: target || document.body,
            metaKey: false,
            ctrlKey: false,
            altKey: false,
            shiftKey: false,
            isComposing: false,
            defaultPrevented: false,
            preventDefault() { this.defaultPrevented = true; },
        }, extra);
        for (const fn of (listeners.keydown || [])) fn(ev);
        return ev;
    }

    return {
        dispatchKey,
        sandbox,
        store,
        searchInput,
        markAllBtn,
        fulltextBtn,
        composeBtn,
        openDialog,
        openedWindows,
        replacedUrls,
        getAssignedLocation: () => assignedLocation,
    };
}

// Scenario 1: shortcuts v, c (compose), /, Shift+A + dialog/input guards
const s1 = runHarness({ hasEntries: true, hasCompose: true, initialSearch: '' });
s1.dispatchKey('v');
s1.dispatchKey('c');
s1.dispatchKey('/');
s1.dispatchKey('A', null, { shiftKey: true });

// Ignored when input focused or dialog open
const prevOpenCount = s1.openedWindows.length;
const prevMarkCount = s1.markAllBtn._clicked || 0;
s1.dispatchKey('v', { tagName: 'INPUT' });
s1.dispatchKey('A', { tagName: 'SELECT' }, { shiftKey: true });
s1.openDialog.open = true;
s1.dispatchKey('/');
s1.dispatchKey('v');
const guardedDelta = {
    openedDelta: s1.openedWindows.length - prevOpenCount,
    markDelta: (s1.markAllBtn._clicked || 0) - prevMarkCount,
    searchFocusedTotal: s1.searchInput._focused || 0,
};

// Scenario 2: c falls back to toggling fulltext when compose is absent, and / works with empty list
const s2 = runHarness({ hasEntries: false, hasCompose: false, initialSearch: '' });
s2.dispatchKey('/');
s2.dispatchKey('c');

// Scenario 3: stored fulltext='1' without URL param triggers location.replace
const s3 = runHarness({ hasEntries: true, hasCompose: false, initialSearch: '', initialFullTextStore: '1' });

// Scenario 4: explicit ?fulltext=0 clears localStorage and does NOT redirect
const s4 = runHarness({ hasEntries: true, hasCompose: false, initialSearch: '?fulltext=0', initialFullTextStore: '1' });

// Scenario 5: ?fulltext=1 sets aria-pressed='true' and toggling off clears storage
const s5 = runHarness({ hasEntries: true, hasCompose: false, initialSearch: '?fulltext=1', initialFullTextStore: '1' });
const pressedWhenOn = s5.fulltextBtn.getAttribute('aria-pressed');
const labelWhenOn = s5.fulltextBtn.textContent;
s5.sandbox.readerToggleFullText();

process.stdout.write(JSON.stringify({
    s1: {
        openedWindows: s1.openedWindows,
        composeClicked: s1.composeBtn._clicked || 0,
        searchFocused: s1.searchInput._focused || 0,
        markAllClicked: s1.markAllBtn._clicked || 0,
        guardedDelta,
    },
    s2: {
        searchFocusedEmpty: s2.searchInput._focused || 0,
        storedFullText: s2.store.get('feedecho-reader-fulltext') || null,
        assignedLocation: s2.getAssignedLocation(),
    },
    s3: {
        replacedUrls: s3.replacedUrls,
    },
    s4: {
        replacedUrls: s4.replacedUrls,
        storedAfterZero: s4.store.get('feedecho-reader-fulltext') || null,
        pressedWhenZero: s4.fulltextBtn.getAttribute('aria-pressed'),
    },
    s5: {
        pressedWhenOn,
        labelWhenOn,
        storedAfterToggleOff: s5.store.get('feedecho-reader-fulltext') || null,
        assignedLocationOff: s5.getAssignedLocation(),
    },
}));
"""
        proc = subprocess.run(
            [node, "-e", harness, str(app_js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"JS harness failed:\n{proc.stderr}"
        out = json.loads(proc.stdout)

        assert out["s1"]["openedWindows"] == [
            {
                "url": "https://example.com/article-1",
                "target": "_blank",
                "features": "noopener,noreferrer",
            }
        ]
        assert out["s1"]["composeClicked"] == 1
        assert out["s1"]["searchFocused"] == 1
        assert out["s1"]["markAllClicked"] == 1
        assert out["s1"]["guardedDelta"] == {
            "openedDelta": 0,
            "markDelta": 0,
            "searchFocusedTotal": 1,
        }

        assert out["s2"]["searchFocusedEmpty"] == 1
        assert out["s2"]["storedFullText"] == "1"
        assert out["s2"]["assignedLocation"] == "http://localhost/reader?fulltext=1"

        assert out["s3"]["replacedUrls"] == ["http://localhost/reader?fulltext=1"]

        assert out["s4"]["replacedUrls"] == []
        assert out["s4"]["storedAfterZero"] is None
        assert out["s4"]["pressedWhenZero"] == "false"

        assert out["s5"]["pressedWhenOn"] == "true"
        assert "Full text" in out["s5"]["labelWhenOn"]
        assert out["s5"]["storedAfterToggleOff"] is None
        assert out["s5"]["assignedLocationOff"] == "http://localhost/reader"




