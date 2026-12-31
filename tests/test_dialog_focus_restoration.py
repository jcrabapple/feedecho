"""Tests for shared dialog opener/focus-restoration helpers, focus-preserving
DOM removal helpers, and #reader-shortcuts accessible naming (WCAG 2.2 SC 2.4.3 / 4.1.2).
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from tests._browser_helpers import (
    find_chromium,
    launch_chromium,
    stop_chromium,
    stop_process,
    wait_for_cdp_page,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
READER_HTML = (REPO_ROOT / "templates" / "reader.html").read_text(encoding="utf-8")


# ── Static / structural contract tests ───────────────────────────────────────


class TestDialogFocusHelpersContract:
    def test_shared_dialog_helper_uses_weakmap_weakset_and_is_connected(self):
        assert "const _dialogOpeners = new WeakMap();" in APP_JS
        assert "const _dialogCloseBound = new WeakSet();" in APP_JS
        assert "function openModalDialog(dlg, opener = null)" in APP_JS
        assert "savedOpener.isConnected" in APP_JS
        assert "_queueEditOpener" not in APP_JS

    def test_shared_removal_helper_exists_and_checks_active_element(self):
        assert "function removeElementRestoringFocus(el, nextFocusTarget)" in APP_JS
        m = re.search(
            r"function removeElementRestoringFocus\(el, nextFocusTarget\)\s*\{.*?\n\}",
            APP_JS,
            re.S,
        )
        assert m, "removeElementRestoringFocus definition not found"
        body = m.group(0)
        assert "document.activeElement" in body
        assert "el.contains(active)" in body
        assert "el.remove()" in body

    def test_reader_and_queue_modals_use_open_modal_dialog(self):
        for fn_name in (
            "readerOpenSaveSearch",
            "readerOpenManageSearch",
            "readerOpenMute",
            "readerOpenCompose",
            "readerShowShortcuts",
            "openQueueEdit",
        ):
            m = re.search(
                rf"(?:async\s+)?function {fn_name}\([^)]*\)\s*\{{.*?\n\}}",
                APP_JS,
                re.S,
            )
            assert m, f"{fn_name} not found in static/js/app.js"
            body = m.group(0)
            assert "openModalDialog(" in body, f"{fn_name} must open via openModalDialog()"
            assert ".showModal(" not in body, f"{fn_name} must not call raw showModal()"

    def test_dynamic_removals_use_remove_element_restoring_focus(self):
        for fn_name in ("removeFeedMuteChip", "queuePostNow", "readerLoadMore"):
            m = re.search(
                rf"(?:async\s+)?function {fn_name}\([^)]*\)\s*\{{.*?\n\}}",
                APP_JS,
                re.S,
            )
            assert m, f"{fn_name} not found in static/js/app.js"
            body = m.group(0)
            assert "removeElementRestoringFocus(" in body, (
                f"{fn_name} must remove focused elements via removeElementRestoringFocus()"
            )

    def test_reader_shortcuts_dialog_has_accessible_name(self):
        m = re.search(
            r'<dialog\b[^>]*id="reader-shortcuts"[^>]*>(.*?)</dialog>',
            READER_HTML,
            re.S,
        )
        assert m, "#reader-shortcuts dialog not found in templates/reader.html"
        opening_tag = m.group(0).split(">", 1)[0]
        assert 'aria-labelledby="shortcuts-dialog-title"' in opening_tag
        assert '<h2 id="shortcuts-dialog-title">Keyboard shortcuts</h2>' in m.group(1)


# ── Real headless Chromium verification ──────────────────────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CdpPage:
    def __init__(self, ws_url: str) -> None:
        from websockets.sync.client import connect as ws_connect

        self._ws = ws_connect(ws_url, max_size=20 * 1024 * 1024)
        self._msg_id = 0
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("DOM.enable")
        self.call("Accessibility.enable")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def call(self, method: str, **params):
        self._msg_id += 1
        target_id = self._msg_id
        self._ws.send(json.dumps({"id": target_id, "method": method, "params": params}))
        while True:
            msg = json.loads(self._ws.recv(timeout=15))
            if msg.get("id") == target_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})

    def set_viewport(self, width: int, height: int) -> None:
        self.call(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1,
            mobile=False,
            screenWidth=width,
            screenHeight=height,
        )

    def goto(self, url: str, width: int = 1280, height: int = 860, theme: str = "dark") -> None:
        self.call(
            "Emulation.setEmulatedMedia",
            features=[{"name": "prefers-color-scheme", "value": theme}],
        )
        self.set_viewport(width, height)
        self.call("Page.navigate", url=url)
        self.wait_complete(expected_url=url)
        self.set_viewport(width, height)
        self.eval(
            f"""(() => {{
                document.documentElement.setAttribute('data-theme', {json.dumps(theme)});
                document.documentElement.setAttribute('data-theme-mode', {json.dumps(theme)});
            }})()"""
        )

    def wait_complete(self, expected_url: str | None = None, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if expected_url is not None:
                    ready = self.eval(
                        f"window.location.href === {json.dumps(expected_url)} && document.readyState === 'complete'"
                    )
                else:
                    ready = self.eval("document.readyState === 'complete'")
                if ready:
                    return
            except Exception:
                pass
            time.sleep(0.05)
        raise TimeoutError(f"Timed out waiting for page load (expected_url={expected_url!r})")

    def wait_until(self, expr: str, timeout_s: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout_s
        last = False
        while time.monotonic() < deadline:
            try:
                last = bool(self.eval(expr))
                if last:
                    return True
            except Exception:
                pass
            time.sleep(0.02)
        return last

    def close_dialog_and_wait(self, dialog_id: str, close_action, timeout_s: float = 3.0) -> None:
        """Arm a one-shot `close` listener, trigger `close_action`, and wait until
        the dialog is closed and all `close` event listeners (including
        `openModalDialog`'s focus-restoration listener) have finished running.
        """
        self.eval(
            f"""(() => {{
                window.__testDialogCloseSettled = false;
                const dlg = document.getElementById({json.dumps(dialog_id)});
                if (!dlg) throw new Error('Dialog not found: ' + {json.dumps(dialog_id)});
                dlg.addEventListener('close', () => {{
                    setTimeout(() => {{ window.__testDialogCloseSettled = true; }}, 0);
                }}, {{ once: true }});
            }})()"""
        )
        close_action()
        assert self.wait_until(
            f"window.__testDialogCloseSettled === true && !document.getElementById({json.dumps(dialog_id)}).open",
            timeout_s=timeout_s,
        ) is True, f"Timed out waiting for #{dialog_id} close event to settle"

    def eval(self, expr: str):
        res = self.call(
            "Runtime.evaluate",
            expression=expr,
            returnByValue=True,
            awaitPromise=True,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def press_escape(self) -> None:
        self.call(
            "Input.dispatchKeyEvent",
            type="keyDown",
            key="Escape",
            code="Escape",
            windowsVirtualKeyCode=27,
            nativeVirtualKeyCode=27,
        )
        self.call(
            "Input.dispatchKeyEvent",
            type="keyUp",
            key="Escape",
            code="Escape",
            windowsVirtualKeyCode=27,
            nativeVirtualKeyCode=27,
        )

    def press_question_mark(self) -> None:
        self.call(
            "Input.dispatchKeyEvent",
            type="keyDown",
            key="?",
            code="Slash",
            modifiers=8,
            windowsVirtualKeyCode=191,
            nativeVirtualKeyCode=191,
            text="?",
        )
        self.call(
            "Input.dispatchKeyEvent",
            type="keyUp",
            key="?",
            code="Slash",
            modifiers=8,
            windowsVirtualKeyCode=191,
            nativeVirtualKeyCode=191,
        )

    def screenshot(self, path: Path) -> None:
        res = self.call("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(res["data"]))


@pytest.fixture(scope="module")
def focus_browser(tmp_path_factory):
    chrome_bin = find_chromium()
    if not chrome_bin:
        pytest.skip("No headless Chromium binary found")
    try:
        import websockets  # noqa: F401
    except ImportError:
        pytest.skip("websockets not installed")

    work = tmp_path_factory.mktemp("dialog_focus_browser")
    db_path = work / "feedecho.db"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    seed_script = work / "seed_and_run.py"
    seed_script.write_text(
        f"""
import os, sys, datetime
sys.path.insert(0, {str(REPO_ROOT)!r})
os.environ["FEEDECHO_MODE"] = "single"
os.environ["FEEDECHO_DB_PATH"] = {str(db_path)!r}
os.environ["FEEDECHO_DATA_DIR"] = {str(work)!r}
os.environ["FEEDECHO_DISABLE_SCHEDULER"] = "1"
os.environ["FEEDECHO_ALLOW_INSECURE"] = "1"

import database
database.init_db()
with database.get_db() as conn:
    cur = conn.execute(
        "INSERT INTO feeds (name, url, read_enabled, mute_keywords) VALUES (?, ?, 1, ?)",
        ("Alpha Feed", "https://example.com/alpha.xml", "sponsored, promo, giveaway"),
    )
    feed_id = cur.lastrowid

    # Mastodon account so Compose button renders on Reader items
    mcur = conn.execute(
        "INSERT INTO accounts (name, instance, access_token) VALUES (?, ?, ?)",
        ("Demo Mastodon", "https://mastodon.example", "tok_demo"),
    )
    dest_id = mcur.lastrowid

    now = datetime.datetime.now(datetime.timezone.utc)
    for i in range(1, 55):
        pub = (now - datetime.timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO feed_items (feed_id, item_id, title, link, summary, published_at, is_read) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (feed_id, f"item-{{i}}", f"Article {{i}}", f"https://example.com/a/{{i}}", f"Summary {{i}}", pub),
        )

    conn.execute(
        "INSERT INTO saved_searches (name, query) VALUES (?, ?)",
        ("AI News", "Article"),
    )

    for q_idx in range(1, 4):
        sched = (now + datetime.timedelta(hours=q_idx)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO queued_posts (feed_id, item_id, destination_type, destination_id, content, scheduled_at, status) "
            "VALUES (?, ?, 'mastodon', ?, ?, ?, 'queued')",
            (feed_id, f"q-{{q_idx}}", dest_id, f"Queued post {{q_idx}}", sched),
        )

    conn.commit()

import uvicorn
uvicorn.run("app:app", host="127.0.0.1", port={port}, log_level="warning")
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["FEEDECHO_MODE"] = "single"
    env["FEEDECHO_DB_PATH"] = str(db_path)
    env["FEEDECHO_DATA_DIR"] = str(work)
    env["FEEDECHO_DISABLE_SCHEDULER"] = "1"
    env["FEEDECHO_ALLOW_INSECURE"] = "1"

    server_proc = subprocess.Popen(
        [sys.executable, str(seed_script)],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    chrome_proc = None
    page = None
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if server_proc.poll() is not None:
                err = server_proc.stderr.read().decode("utf-8", errors="replace") if server_proc.stderr else ""
                raise RuntimeError(f"uvicorn exited early: {err}")
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Timed out waiting for ephemeral uvicorn /healthz")

        debug_port = _free_port()
        chrome_proc, stderr_log = launch_chromium(chrome_bin, debug_port, work)
        ws_url = wait_for_cdp_page(debug_port, chrome_proc, stderr_log)
        page = _CdpPage(ws_url)
        yield {"page": page, "base_url": base_url}
    finally:
        stop_chromium(chrome_proc, page)
        stop_process(server_proc)


class TestDialogAndRemovalFocusBrowser:
    def test_reader_five_dialogs_restore_focus_and_shortcuts_accessible_name(self, focus_browser):
        page = focus_browser["page"]
        base = focus_browser["base_url"]

        # 1. Search view so Save button is present, plus Reader items and ? button
        page.goto(f"{base}/reader?view=all&q=Article")

        # 1a. Verify #reader-shortcuts accessible name via Chrome Accessibility tree
        page.eval("document.querySelector('.reader-shortcuts-btn').focus(); document.querySelector('.reader-shortcuts-btn').click();")
        assert page.eval("document.getElementById('reader-shortcuts').open") is True

        ax_tree = page.call("Accessibility.getFullAXTree")
        dialog_nodes = [
            n for n in ax_tree.get("nodes", [])
            if (n.get("role") or {}).get("value") == "dialog"
            and (n.get("name") or {}).get("value") == "Keyboard shortcuts"
        ]
        assert dialog_nodes, "Expected #reader-shortcuts to expose accessible name 'Keyboard shortcuts'"

        # Close via Escape -> focus returns to .reader-shortcuts-btn
        page.close_dialog_and_wait("reader-shortcuts", page.press_escape)
        assert page.eval("document.activeElement === document.querySelector('.reader-shortcuts-btn')") is True

        # 1b. Open #reader-shortcuts via '?' from focused .reader-entry summary -> Escape restores focus to summary
        page.eval("document.querySelector('.reader-entry summary').focus()")
        assert page.eval("document.activeElement === document.querySelector('.reader-entry summary')") is True
        page.press_question_mark()
        assert page.wait_until("document.getElementById('reader-shortcuts').open") is True
        page.close_dialog_and_wait("reader-shortcuts", page.press_escape)
        assert page.eval("document.activeElement === document.querySelector('.reader-entry summary')") is True

        # 1c. Save Search dialog: Cancel button + Escape restore focus to .reader-save-search-btn
        page.eval("(() => { const b = document.querySelector('.reader-save-search-btn'); b.focus(); b.click(); })()")
        assert page.eval("document.getElementById('reader-save-search-dialog').open") is True
        page.close_dialog_and_wait(
            "reader-save-search-dialog",
            lambda: page.eval("document.querySelector('#reader-save-search-dialog button[onclick*=\".close()\"]').click()"),
        )
        assert page.eval("document.activeElement === document.querySelector('.reader-save-search-btn')") is True

        page.eval("(() => { const b = document.querySelector('.reader-save-search-btn'); b.focus(); b.click(); })()")
        assert page.eval("document.getElementById('reader-save-search-dialog').open") is True
        page.close_dialog_and_wait("reader-save-search-dialog", page.press_escape)
        assert page.eval("document.activeElement === document.querySelector('.reader-save-search-btn')") is True

        # 1d. Mute dialog: open from .reader-mute-btn -> Escape restores focus
        page.eval("""(() => {
            const d = document.querySelector('.reader-entry details.reader-item');
            d.open = true;
            const b = d.querySelector('.reader-mute-btn');
            b.focus();
            b.click();
        })()""")
        assert page.eval("document.getElementById('reader-mute-dialog').open") is True
        page.close_dialog_and_wait("reader-mute-dialog", page.press_escape)
        assert page.eval("document.activeElement === document.querySelector('.reader-entry .reader-mute-btn')") is True

        # 1e. Compose dialog: open from .reader-compose-open -> Cancel restores focus
        page.eval("""(async () => {
            const d = document.querySelector('.reader-entry details.reader-item');
            d.open = true;
            const b = d.querySelector('.reader-compose-open');
            b.focus();
            await readerOpenCompose(Number(b.dataset.itemId));
        })()""")
        assert page.eval("document.getElementById('reader-compose').open") is True
        page.close_dialog_and_wait(
            "reader-compose",
            lambda: page.eval("document.querySelector('#reader-compose button[onclick*=\".close()\"]').click()"),
        )
        assert page.eval("document.activeElement === document.querySelector('.reader-entry .reader-compose-open')") is True

        # 2. Manage Saved Search dialog: open from Rename button -> Escape restores focus
        page.goto(f"{base}/reader?saved=1")
        page.eval("(() => { const b = document.querySelector('.reader-saved-banner-rename'); b.focus(); b.click(); })()")
        assert page.eval("document.getElementById('reader-manage-search-dialog').open") is True
        page.close_dialog_and_wait("reader-manage-search-dialog", page.press_escape)
        assert page.eval("document.activeElement === document.querySelector('.reader-saved-banner-rename')") is True

    def test_reader_load_more_moves_focus_to_entry_summary(self, focus_browser):
        page = focus_browser["page"]
        base = focus_browser["base_url"]
        page.goto(f"{base}/reader?view=all")

        # 54 items seeded -> first page has 50 items and a Load more link; clicking loads final 4 items and removes wrap
        result = page.eval("""(async () => {
            const beforeCount = document.querySelectorAll('.reader-entry').length;
            const btn = document.querySelector('.reader-load-more');
            btn.focus();
            await readerLoadMore(btn);
            const entries = document.querySelectorAll('.reader-entry');
            const firstNewSummary = entries[beforeCount] ? entries[beforeCount].querySelector('summary') : null;
            return {
                beforeCount,
                afterCount: entries.length,
                wrapRemoved: document.querySelector('.reader-load-more-wrap') === null,
                focusedFirstNewSummary: document.activeElement === firstNewSummary,
                activeTag: document.activeElement ? document.activeElement.tagName : null,
            };
        })()""")
        assert result["beforeCount"] == 50
        assert result["afterCount"] == 54
        assert result["wrapRemoved"] is True
        assert result["focusedFirstNewSummary"] is True

        # Also test zero-new-items final page: mock fetch returning empty HTML
        zero_res = page.eval("""(async () => {
            const list = document.querySelector('.reader-item-list');
            const wrap = document.createElement('div');
            wrap.className = 'reader-load-more-wrap';
            const link = document.createElement('a');
            link.className = 'btn btn-sm action-btn reader-load-more';
            link.setAttribute('href', '/reader?view=all&after=999999');
            link.textContent = 'Load more';
            wrap.appendChild(link);
            list.insertAdjacentElement('afterend', wrap);

            const origFetch = window.fetch;
            window.fetch = async () => new Response('', { status: 200, headers: { 'Content-Type': 'text/html' } });
            try {
                link.focus();
                await readerLoadMore(link);
            } finally {
                window.fetch = origFetch;
            }
            const summaries = list.querySelectorAll('.reader-entry summary');
            const lastSummary = summaries[summaries.length - 1];
            return {
                wrapRemoved: !wrap.isConnected,
                focusedLastSummary: document.activeElement === lastSummary,
            };
        })()""")
        assert zero_res == {"wrapRemoved": True, "focusedLastSummary": True}

    def test_queue_edit_dialog_and_post_now_focus_restoration(self, focus_browser):
        page = focus_browser["page"]
        base = focus_browser["base_url"]
        page.goto(f"{base}/queue")

        # 1. Open and close #queue-edit-dialog twice -> focus returns to Edit button, no duplicate close listeners
        edit_res = page.eval("""(async () => {
            const dlg = document.getElementById('queue-edit-dialog');
            const editBtn = document.querySelector('#queue-row-1 .queue-edit-btn');
            const closeAndWait = () => new Promise((resolve) => {
                dlg.addEventListener('close', () => setTimeout(resolve, 0), { once: true });
                dlg.close();
            });
            let focusCalls = 0;
            const origFocus = editBtn.focus.bind(editBtn);
            editBtn.focus = () => { focusCalls += 1; origFocus(); };

            editBtn.focus();
            focusCalls = 0;
            openQueueEdit(1, editBtn);
            await closeAndWait();
            const afterFirst = { activeIsEdit: document.activeElement === editBtn, focusCalls };

            openQueueEdit(1, editBtn);
            await closeAndWait();
            const afterSecond = { activeIsEdit: document.activeElement === editBtn, focusCalls };

            // Disconnected opener guard: remove a temporary trigger before close -> no throw
            const tempBtn = document.createElement('button');
            document.body.appendChild(tempBtn);
            openQueueEdit(1, tempBtn);
            tempBtn.remove();
            let threwOnDisconnected = false;
            try { await closeAndWait(); } catch (e) { threwOnDisconnected = true; }

            return { afterFirst, afterSecond, threwOnDisconnected };
        })()""")
        assert edit_res["afterFirst"] == {"activeIsEdit": True, "focusCalls": 1}
        assert edit_res["afterSecond"] == {"activeIsEdit": True, "focusCalls": 2}
        assert edit_res["threwOnDisconnected"] is False

        # 2. queuePostNow removes row 1 -> focuses first action button in row 2;
        #    then removes row 3 (last row) -> focuses first action button in row 2;
        #    then removes row 2 (only remaining row) -> focuses .queue-page h1 fallback.
        post_now_res = page.eval("""(async () => {
            const origFetch = window.fetch;
            window.fetch = async (url, opts) => {
                if (String(url).includes('/post-now')) {
                    return new Response(JSON.stringify({ success: true }), {
                        status: 200,
                        headers: { 'Content-Type': 'application/json' },
                    });
                }
                return origFetch(url, opts);
            };
            try {
                const postBtn1 = document.querySelector('#queue-row-1 button[onclick*="queuePostNow"]');
                postBtn1.focus();
                await queuePostNow(1, postBtn1);
                const row2FirstBtn = document.querySelector('#queue-row-2 .action-cell button:not(:disabled)');
                const afterRow1 = {
                    row1Gone: document.getElementById('queue-row-1') === null,
                    focusedRow2FirstBtn: document.activeElement === row2FirstBtn,
                };

                const postBtn3 = document.querySelector('#queue-row-3 button[onclick*="queuePostNow"]');
                postBtn3.focus();
                await queuePostNow(3, postBtn3);
                const afterRow3 = {
                    row3Gone: document.getElementById('queue-row-3') === null,
                    focusedRow2FirstBtn: document.activeElement === row2FirstBtn,
                };

                const postBtn2 = document.querySelector('#queue-row-2 button[onclick*="queuePostNow"]');
                postBtn2.focus();
                await queuePostNow(2, postBtn2);
                const heading = document.querySelector('.queue-page h1');
                const afterLast = {
                    row2Gone: document.getElementById('queue-row-2') === null,
                    focusedHeading: document.activeElement === heading,
                    headingTabIndex: heading ? heading.getAttribute('tabindex') : null,
                };
                return { afterRow1, afterRow3, afterLast };
            } finally {
                window.fetch = origFetch;
            }
        })()""")
        assert post_now_res["afterRow1"] == {"row1Gone": True, "focusedRow2FirstBtn": True}
        assert post_now_res["afterRow3"] == {"row3Gone": True, "focusedRow2FirstBtn": True}
        assert post_now_res["afterLast"] == {
            "row2Gone": True,
            "focusedHeading": True,
            "headingTabIndex": "-1",
        }

    def test_feeds_remove_mute_chip_moves_focus_to_sibling_or_input(self, focus_browser):
        page = focus_browser["page"]
        base = focus_browser["base_url"]
        page.goto(f"{base}/feeds")

        chip_res = page.eval("""(() => {
            const editBtn = document.querySelector('button[onclick*="editFeed("]');
            editBtn.click();

            const input = document.getElementById('feed-mute-input-1');
            const getRemoveBtns = () => Array.from(document.querySelectorAll('#feed-row-1 .btn-chip-remove'));
            const initialKws = getRemoveBtns().map((b) => b.dataset.muteKw);

            // Remove first chip ('sponsored') -> focus moves to next chip ('promo')
            const btn1 = getRemoveBtns()[0];
            btn1.focus();
            btn1.click();
            const afterFirst = document.activeElement ? document.activeElement.dataset.muteKw : null;

            // Remove last chip ('giveaway') -> focus moves to previous chip ('promo')
            const btnLast = getRemoveBtns()[1];
            btnLast.focus();
            btnLast.click();
            const afterSecond = document.activeElement ? document.activeElement.dataset.muteKw : null;

            // Remove final remaining chip ('promo') -> focus moves to #feed-mute-input-1
            const btnFinal = getRemoveBtns()[0];
            btnFinal.focus();
            btnFinal.click();
            const afterLast = {
                focusedInput: document.activeElement === input,
                wrapGone: document.querySelector('#feed-row-1 .mute-chips') === null,
                inputVal: input.value,
            };

            return { initialKws, afterFirst, afterSecond, afterLast };
        })()""")
        assert chip_res["initialKws"] == ["sponsored", "promo", "giveaway"]
        assert chip_res["afterFirst"] == "promo"
        assert chip_res["afterSecond"] == "promo"
        assert chip_res["afterLast"] == {
            "focusedInput": True,
            "wrapGone": True,
            "inputVal": "",
        }
