"""Tests for multi-destination preview tabs, HTML preset guard, markup warning,
and inline/AJAX/HTML-fallback form validation on Echo creation and editing.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import app as app_module
import database
import scheduler
import security
import settings
from tests.test_wave2_pr2c_forms import _CdpPage

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_FERNET_KEY = Fernet.generate_key().decode()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "CREDENTIAL_KEY", TEST_FERNET_KEY)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "echo_ux.db")
    security._credential_fernet = None
    security._credential_fernet_key = None
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, name, url, poll_interval, user_id)"
            " VALUES (1, 'Tech Engineering Blog', 'https://example.com/rss.xml', 15, 1)"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Mastodon Main', 'news', 'https://mastodon.social', ?, 1)",
            (security.encrypt_secret("masto-tok"),),
        )
        db.execute(
            "INSERT INTO email_accounts (id, name, email, user_id)"
            " VALUES (1, 'Weekly Digest', 'team@example.com', 1)"
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, access_jwt, refresh_jwt, session_expires_at, user_id)"
            " VALUES (1, 'Bluesky Main', 'news.bsky.social', ?, ?, ?, '2099-01-01T00:00:00Z', 1)",
            (
                security.encrypt_secret("bsky-pw"),
                security.encrypt_secret("bsky-acc"),
                security.encrypt_secret("bsky-ref"),
            ),
        )
        db.execute(
            "INSERT INTO matrix_accounts (id, name, homeserver, base_url, access_token, matrix_user_id, room_id, room_alias, user_id)"
            " VALUES (1, 'Matrix Room', 'https://matrix.org', 'https://matrix.org', ?, '@bot:matrix.org', '!room:matrix.org', '#news:matrix.org', 1)",
            (security.encrypt_secret("mx-tok"),),
        )
        db.execute(
            "INSERT INTO github_accounts (id, name, repo, branch, token, committer_name, committer_email, user_id)"
            " VALUES (1, 'Docs Repo', 'org/docs', 'main', ?, '', '', 1)",
            (security.encrypt_secret("ghp_tok"),),
        )
        db.execute(
            "INSERT INTO tumblr_accounts (id, name, blog_name, blog_uuid, blog_url, access_token, refresh_token, token_expires_at, user_id)"
            " VALUES (1, 'Tumblr Blog', 'engblog', 't:engblog', 'https://engblog.tumblr.com', ?, ?, '2099-01-01T00:00:00Z', 1)",
            (security.encrypt_secret("tb-acc"), security.encrypt_secret("tb-ref")),
        )
        db.execute(
            """INSERT INTO echoes (id, feed_id, destination_type, destination_id, template,
                                   visibility, filter_keywords, filter_mode, content_warning,
                                   attach_image, render_html, use_markdown, delivery_mode, enabled, user_id)
               VALUES (1, 1, 'mastodon', 1, '{{ title }} {{ link }}', 'public', '', 'exclude', '', 0, 0, 0, 'instant', 1, 1)"""
        )
    return TestClient(app_module.app)


class TestMultiDestinationPreviewApi:
    def test_multi_destination_preview_fetches_feed_once_and_returns_per_dest_truncation(
        self, env, monkeypatch
    ):
        fetch_calls = []
        # ~360 chars: fits Mastodon (500 chars), exceeds Bluesky (300 graphemes)
        medium_summary = (
            "Learn how our platform team safely rolls out schema changes across multi-terabyte "
            "tables without locking production writes or dropping replication slots during peak "
            "traffic windows across global regions while maintaining strict consistency guarantees "
            "and automated rollback checks for every migration step."
        )

        def fake_fetch(url):
            fetch_calls.append(url)
            return {
                "title": "Tech Engineering Blog",
                "type": "rss",
                "items": [
                    {
                        "id": "1",
                        "title": "Zero-Downtime Postgres Migrations at Scale",
                        "link": "https://example.com/postgres-migrations",
                        "summary": medium_summary,
                        "author": "Platform Team",
                        "date": "2026-01-15T09:30:00Z",
                        "tags": [],
                        "image_url": "",
                    }
                ],
            }

        monkeypatch.setattr(app_module, "fetch_feed", fake_fetch)

        resp = env.post(
            "/api/preview",
            data={
                "template": "{{ title }}\n\n{{ summary }}\n\n{{ link }}",
                "feed_id": "1",
                "destination_types": ["mastodon", "bluesky", "mastodon"],
            },
        )
        assert resp.status_code == 200
        assert len(fetch_calls) == 1

        body = resp.json()
        assert body["success"] is True
        # Backwards-compatible top-level fields reflect the first requested destination
        assert body["destination_type"] == "mastodon"
        assert body["limit"] == 500
        assert body["unit"] == "chars"
        assert body["items"][0]["over_limit"] is False

        # Deduplicated per-destination entries preserve requested order
        assert [d["destination_type"] for d in body["destinations"]] == ["mastodon", "bluesky"]

        masto, bsky = body["destinations"]
        assert masto["limit"] == 500
        assert masto["unit"] == "chars"
        assert masto["truncated_count"] == 0
        assert masto["items"][0]["over_limit"] is False
        assert masto["items"][0]["truncated_preview"] is None

        assert bsky["limit"] == 300
        assert bsky["unit"] == "graphemes"
        assert bsky["truncated_count"] == 1
        assert bsky["items"][0]["over_limit"] is True
        assert bsky["items"][0]["truncated_preview"] is not None
        assert "https://example.com/postgres-migrations" in bsky["items"][0]["truncated_preview"]

        # Unknown destination_types tokens are ignored rather than causing unbounded fan-out
        resp_filtered = env.post(
            "/api/preview",
            data={
                "template": "{{ title }}",
                "feed_id": "1",
                "destination_types": ["mastodon,bogus1,bogus2,bluesky,notreal"],
            },
        )
        assert resp_filtered.status_code == 200
        assert [d["destination_type"] for d in resp_filtered.json()["destinations"]] == [
            "mastodon",
            "bluesky",
        ]


class TestEchoValidationJsonAndHtmlFallback:
    @pytest.mark.parametrize(
        "payload,expected_field,expected_substr",
        [
            (
                {
                    "feed_id": "1",
                    "destinations": ["mastodon:1"],
                    "template": "{% if title %}unclosed",
                },
                "template",
                "Template error",
            ),
            (
                {
                    "feed_id": "1",
                    "destinations": ["mastodon:1", "github:1"],
                    "template": "{{ title }}",
                    "github_path": "",
                },
                "github_path",
                "file path template",
            ),
            (
                {
                    "feed_id": "1",
                    "destinations": ["tumblr:1"],
                    "template": "{{ title }}",
                    "tumblr_tags": "{% if unclosed",
                },
                "tumblr_tags",
                "Tumblr tags template is invalid",
            ),
            (
                {
                    "feed_id": "1",
                    "destinations": ["email:1", "mastodon:1"],
                    "delivery_mode": "digest",
                    "template": "{{ title }}",
                },
                "delivery_mode",
                "Digest mode is only available for email destinations",
            ),
        ],
    )
    def test_add_echo_returns_structured_400_json(
        self, env, payload, expected_field, expected_substr
    ):
        resp = env.post(
            "/api/echoes",
            data=payload,
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["success"] is False
        assert data["field"] == expected_field
        assert expected_substr in data["error"]
        assert data["detail"] == data["error"]

    @pytest.mark.parametrize(
        "payload,expected_field,expected_substr",
        [
            (
                {
                    "feed_id": "1",
                    "destination_type": "mastodon",
                    "account_id": "1",
                    "template": "{% if title %}broken",
                },
                "template",
                "Template error",
            ),
            (
                {
                    "feed_id": "1",
                    "destination_type": "github",
                    "github_account_id": "1",
                    "template": "{{ title }}",
                    "github_path": "",
                },
                "github_path",
                "file path template",
            ),
            (
                {
                    "feed_id": "1",
                    "destination_type": "tumblr",
                    "tumblr_account_id": "1",
                    "template": "{{ title }}",
                    "tumblr_tags": "{% bad",
                },
                "tumblr_tags",
                "Tumblr tags template is invalid",
            ),
        ],
    )
    def test_edit_echo_returns_structured_400_json(
        self, env, payload, expected_field, expected_substr
    ):
        resp = env.post(
            "/api/echoes/1/edit",
            data=payload,
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["success"] is False
        assert data["field"] == expected_field
        assert expected_substr in data["error"]
        assert data["detail"] == data["error"]

    def test_add_echo_and_edit_echo_html_fallback_renders_400_echoes_page(self, env):
        html_headers = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

        resp_add = env.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["mastodon:1"],
                "template": "{% if title %}unclosed",
            },
            headers=html_headers,
            follow_redirects=False,
        )
        assert resp_add.status_code == 400
        assert "text/html" in resp_add.headers["content-type"]
        assert "alert-error" in resp_add.text
        assert "Template error" in resp_add.text

        resp_edit = env.post(
            "/api/echoes/1/edit",
            data={
                "feed_id": "1",
                "destination_type": "github",
                "github_account_id": "1",
                "template": "{{ title }}",
                "github_path": "",
            },
            headers=html_headers,
            follow_redirects=False,
        )
        assert resp_edit.status_code == 400
        assert "text/html" in resp_edit.headers["content-type"]
        assert "alert-error" in resp_edit.text
        assert "GitHub echoes need a file path template" in resp_edit.text

    def test_ajax_json_success_returns_redirect_payload(self, env):
        resp_add = env.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["bluesky:1"],
                "template": "{{ title }} {{ link }}",
                "enabled": "true",
            },
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp_add.status_code == 200
        assert resp_add.json() == {"success": True, "redirect": "/echoes"}

        resp_edit = env.post(
            "/api/echoes/1/edit",
            data={
                "feed_id": "1",
                "destination_type": "mastodon",
                "account_id": "1",
                "template": "{{ title }}",
                "enabled": "true",
            },
            headers={"Accept": "application/json"},
            follow_redirects=False,
        )
        assert resp_edit.status_code == 200
        assert resp_edit.json() == {"success": True, "redirect": "/echoes"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_http(url: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as r:
                if r.status < 500:
                    return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError(f"Server did not start at {url}")


@pytest.fixture
def live_browser(tmp_path):
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("headless Chrome not available")

    db_path = tmp_path / "browser_ux.db"
    port = _free_port()
    env = os.environ.copy()
    env.update(
        {
            "FEEDECHO_MODE": "single",
            "FEEDECHO_ALLOW_INSECURE": "1",
            "FEEDECHO_DB_PATH": str(db_path),
            "FEEDECHO_CREDENTIAL_KEY": TEST_FERNET_KEY,
        }
    )

    seed_script = f"""
import database, security
database.init_db()
with database.get_db() as db:
    db.execute("INSERT INTO feeds (id, name, url, poll_interval, user_id) VALUES (1, 'Tech Engineering Blog', 'https://example.com/rss.xml', 15, 1)")
    db.execute("INSERT INTO accounts (id, name, username, instance, access_token, user_id) VALUES (1, 'Masto', 'news', 'https://mastodon.social', ?, 1)", (security.encrypt_secret('tok'),))
    db.execute("INSERT INTO email_accounts (id, name, email, user_id) VALUES (1, 'Weekly Digest', 'team@example.com', 1)")
    db.execute("INSERT INTO bluesky_accounts (id, name, handle, app_password, access_jwt, refresh_jwt, session_expires_at, user_id) VALUES (1, 'Bsky', 'news.bsky.social', ?, ?, ?, '2099-01-01T00:00:00Z', 1)", (security.encrypt_secret('pw'), security.encrypt_secret('a'), security.encrypt_secret('r')))
    db.execute("INSERT INTO matrix_accounts (id, name, homeserver, base_url, access_token, matrix_user_id, room_id, room_alias, user_id) VALUES (1, 'Matrix', 'https://matrix.org', 'https://matrix.org', ?, '@bot:matrix.org', '!r:matrix.org', '#r:matrix.org', 1)", (security.encrypt_secret('mx'),))
    db.execute("INSERT INTO github_accounts (id, name, repo, branch, token, committer_name, committer_email, user_id) VALUES (1, 'Docs', 'org/docs', 'main', ?, '', '', 1)", (security.encrypt_secret('gh'),))
"""
    subprocess.run([sys.executable, "-c", seed_script], cwd=str(REPO_ROOT), env=env, check=True)

    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cdp_port = _free_port()
    chrome_proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={tmp_path / 'chrome_profile'}",
            "--window-size=1280,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    page = None
    try:
        _wait_for_http(f"http://127.0.0.1:{port}/echoes")
        ws_url = None
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.1)
        if not ws_url:
            raise RuntimeError("Timed out waiting for Chrome CDP")
        page = _CdpPage(ws_url)
        yield {"page": page, "base_url": f"http://127.0.0.1:{port}"}
    finally:
        if page is not None:
            page.close()
        chrome_proc.terminate()
        server.terminate()
        chrome_proc.wait(timeout=5)
        server.wait(timeout=5)


def test_browser_preview_tabs_html_guard_markup_warning_and_inline_server_errors(live_browser):
    page = live_browser["page"]
    page.goto(f"{live_browser['base_url']}/echoes", 1280, 900)

    # 1. HTML preset guard + non-blocking markup warning + sticky digest validation
    guard_state = page.eval(
        """(() => {
            const drawer = document.getElementById('new-echo-drawer');
            drawer.open = true;
            const boxes = Array.from(document.querySelectorAll('#echo-destinations-list input[name="destinations"]'));
            const setChecked = (vals) => {
                boxes.forEach((cb) => { cb.checked = vals.includes(cb.value); });
                toggleDestFields();
            };

            // Email + Matrix alone -> Newsletter HTML enabled, guard hidden
            setChecked(['email:1', 'matrix:1']);
            const htmlBtn = document.querySelector('.template-preset-btn[data-preset="newsletter-html"]');
            const guardEl = document.getElementById('echo-html-preset-guard');
            const emailMatrixEnabled = !htmlBtn.disabled;
            const emailMatrixGuardHidden = guardEl.hidden;

            // Email + Mastodon -> Newsletter HTML disabled, guard visible
            setChecked(['email:1', 'mastodon:1']);
            const mixedDisabled = htmlBtn.disabled;
            const mixedGuardHidden = guardEl.hidden;
            const mixedGuardText = guardEl.textContent.trim();

            // Typing literal HTML tag with plain-text destination -> non-blocking warning
            const tpl = document.getElementById('echo-template');
            const warnEl = document.getElementById('echo-html-markup-warning');
            const submitBtn = document.getElementById('echo-submit-btn');
            tpl.value = '<h2>{{ title }}</h2>';
            tpl.dispatchEvent(new Event('input', { bubbles: true }));
            const htmlTagWarnVisible = !warnEl.hidden;
            const submitStillEnabledOnWarn = !submitBtn.disabled;

            // {{ content_html }} also triggers warning
            tpl.value = '{{ content_html }}';
            tpl.dispatchEvent(new Event('input', { bubbles: true }));
            const contentHtmlWarnVisible = !warnEl.hidden;

            // Clean template hides warning
            tpl.value = '{{ title }} {{ link }}';
            tpl.dispatchEvent(new Event('input', { bubbles: true }));
            const cleanWarnHidden = warnEl.hidden;

            // Digest with non-Email shows sticky alert inside .echo-form-footer-sticky
            document.getElementById('echo-delivery-mode').value = 'digest';
            toggleDestFields();
            const errEl = document.getElementById('echo-dest-validation-error');
            const errInStickyFooter = Boolean(errEl.closest('.echo-form-footer-sticky'));
            const digestErrVisible = !errEl.hidden;

            // Reset delivery mode to instant for next checks
            document.getElementById('echo-delivery-mode').value = 'instant';
            toggleDestFields();

            return {
                emailMatrixEnabled,
                emailMatrixGuardHidden,
                mixedDisabled,
                mixedGuardHidden,
                mixedGuardText,
                htmlTagWarnVisible,
                submitStillEnabledOnWarn,
                contentHtmlWarnVisible,
                cleanWarnHidden,
                errInStickyFooter,
                digestErrVisible,
            };
        })()"""
    )

    assert guard_state["emailMatrixEnabled"] is True
    assert guard_state["emailMatrixGuardHidden"] is True
    assert guard_state["mixedDisabled"] is True
    assert guard_state["mixedGuardHidden"] is False
    assert "plain-text" in guard_state["mixedGuardText"].lower()
    assert guard_state["htmlTagWarnVisible"] is True
    assert guard_state["submitStillEnabledOnWarn"] is True
    assert guard_state["contentHtmlWarnVisible"] is True
    assert guard_state["cleanWarnHidden"] is True
    assert guard_state["errInStickyFooter"] is True
    assert guard_state["digestErrVisible"] is True

    # 2. Multi-destination Live Preview tabs (mocking /api/preview response in page)
    preview_state = page.eval(
        """(async () => {
            const boxes = Array.from(document.querySelectorAll('#echo-destinations-list input[name="destinations"]'));
            boxes.forEach((cb) => { cb.checked = ['mastodon:1', 'bluesky:1'].includes(cb.value); });
            toggleDestFields();

            let capturedDestTypes = [];
            const origFetch = window.fetch;
            window.fetch = async (url, opts) => {
                if (url === '/api/preview') {
                    capturedDestTypes = opts.body.getAll('destination_types');
                    return {
                        ok: true,
                        status: 200,
                        statusText: 'OK',
                        headers: { get: () => 'application/json' },
                        json: async () => ({
                            success: true,
                            destination_type: 'mastodon',
                            limit: 500,
                            unit: 'chars',
                            has_filter: false,
                            items: [{ title: 'Post', rendered: 'Fits', length: 342, limit: 500, unit: 'chars', over_limit: false, truncated_preview: null, filtered: false, filter_reason: null }],
                            destinations: [
                                {
                                    destination_type: 'mastodon',
                                    limit: 500,
                                    unit: 'chars',
                                    truncated_count: 0,
                                    items: [{ title: 'Post', rendered: 'Full Mastodon post', length: 342, limit: 500, unit: 'chars', over_limit: false, truncated_preview: null, filtered: false, filter_reason: null }],
                                },
                                {
                                    destination_type: 'bluesky',
                                    limit: 300,
                                    unit: 'graphemes',
                                    truncated_count: 1,
                                    items: [{ title: 'Post', rendered: 'Long post', length: 342, limit: 300, unit: 'graphemes', over_limit: true, truncated_preview: 'Truncated Bluesky post...', filtered: false, filter_reason: null }],
                                },
                            ],
                        }),
                    };
                }
                return origFetch(url, opts);
            };
            try {
                const btn = document.querySelector('.template-preview-btn');
                await previewTemplate(btn);
                const tabs = Array.from(document.querySelectorAll('.template-preview .preview-tab'));
                const tabDests = tabs.map((t) => t.dataset.previewDest);
                const activeDestInitial = document.querySelector('.template-preview .preview-tab.is-active')?.dataset.previewDest;
                const initialBody = document.querySelector('.template-preview .preview-body')?.textContent;
                // Click Mastodon tab
                tabs[0].click();
                const activeDestAfterClick = document.querySelector('.template-preview .preview-tab.is-active')?.dataset.previewDest;
                const bodyAfterClick = document.querySelector('.template-preview .preview-body')?.textContent;
                return { capturedDestTypes, tabDests, activeDestInitial, initialBody, activeDestAfterClick, bodyAfterClick };
            } finally {
                window.fetch = origFetch;
            }
        })()"""
    )

    assert preview_state["capturedDestTypes"] == ["mastodon", "bluesky"]
    assert preview_state["tabDests"] == ["mastodon", "bluesky"]
    assert preview_state["activeDestInitial"] == "bluesky"
    assert "Truncated Bluesky post" in preview_state["initialBody"]
    assert preview_state["activeDestAfterClick"] == "mastodon"
    assert "Full Mastodon post" in preview_state["bodyAfterClick"]

    # 3. Server-side validation error via AJAX keeps drawer open, focuses offending field, and preserves inputs
    submit_state = page.eval(
        """(async () => {
            const drawer = document.getElementById('new-echo-drawer');
            const form = document.getElementById('echo-editor-form');
            const boxes = Array.from(document.querySelectorAll('#echo-destinations-list input[name="destinations"]'));
            boxes.forEach((cb) => { cb.checked = ['mastodon:1', 'github:1'].includes(cb.value); });
            toggleDestFields();

            const tpl = document.getElementById('echo-template');
            const kw = document.getElementById('echo-filter-keywords');
            const ghPath = document.getElementById('echo-github-path');
            tpl.value = '{{ title }} — custom unsaved text';
            kw.value = 'spoiler, draft';
            ghPath.value = '';

            form.requestSubmit();
            // Wait for fetch to settle and error alert to appear
            const deadline = Date.now() + 5000;
            while (Date.now() < deadline) {
                const errEl = document.getElementById('echo-dest-validation-error');
                if (errEl && !errEl.hidden && errEl.textContent.trim()) break;
                await new Promise((r) => setTimeout(r, 40));
            }
            const errEl = document.getElementById('echo-dest-validation-error');
            return {
                drawerOpen: drawer.open,
                errorVisible: !errEl.hidden,
                errorText: errEl.textContent.trim(),
                focusedId: document.activeElement ? document.activeElement.id : '',
                preservedTemplate: tpl.value,
                preservedKeywords: kw.value,
                stillChecked: boxes.filter((cb) => cb.checked).map((cb) => cb.value),
            };
        })()"""
    )

    assert submit_state["drawerOpen"] is True
    assert submit_state["errorVisible"] is True
    assert "file path template" in submit_state["errorText"]
    assert submit_state["focusedId"] == "echo-github-path"
    assert submit_state["preservedTemplate"] == "{{ title }} — custom unsaved text"
    assert submit_state["preservedKeywords"] == "spoiler, draft"
    assert submit_state["stillChecked"] == ["mastodon:1", "github:1"]
