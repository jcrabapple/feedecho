"""Tests for multi-destination echo fan-out creation and Duplicate row action."""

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
from websockets.sync.client import connect as ws_connect

import database
import scheduler
import security
import settings
from app import app

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_FERNET_KEY = Fernet.generate_key().decode()


@pytest.fixture
def fanout_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "CREDENTIAL_KEY", TEST_FERNET_KEY)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "fanout.db")
    security._credential_fernet = None
    security._credential_fernet_key = None
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, name, url, poll_interval, user_id)"
            " VALUES (1, 'Personal Blog', 'https://example.com/rss.xml', 15, 1)"
        )
        db.execute(
            "INSERT INTO feeds (id, name, url, poll_interval, user_id)"
            " VALUES (2, 'Tech Notes', 'https://example.com/atom.xml', 15, 1)"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Masto Main', 'alex', 'https://mastodon.social', ?, 1)",
            (security.encrypt_secret("masto-tok-1"),),
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, access_jwt, refresh_jwt, session_expires_at, user_id)"
            " VALUES (1, 'Bsky Main', 'alex.bsky.social', ?, ?, ?, '2099-01-01T00:00:00Z', 1)",
            (
                security.encrypt_secret("bsky-pw"),
                security.encrypt_secret("bsky-acc"),
                security.encrypt_secret("bsky-ref"),
            ),
        )
        db.execute(
            "INSERT INTO microblog_accounts (id, name, uid, token, user_id)"
            " VALUES (1, 'Micro.blog Main', 'https://alex.micro.blog/', ?, 1)",
            (security.encrypt_secret("mb-tok"),),
        )
        db.execute(
            "INSERT INTO email_accounts (id, name, email, user_id)"
            " VALUES (1, 'Newsletter', 'newsletter@example.com', 1)"
        )
        db.execute(
            "INSERT INTO email_accounts (id, name, email, user_id)"
            " VALUES (2, 'Digest Backup', 'backup@example.com', 1)"
        )
        db.execute(
            "INSERT INTO matrix_accounts (id, name, homeserver, base_url, access_token, matrix_user_id, room_id, room_alias, user_id)"
            " VALUES (1, 'Matrix Room', 'https://matrix.org', 'https://matrix.org', ?, '@bot:matrix.org', '!r:matrix.org', '#r:matrix.org', 1)",
            (security.encrypt_secret("mx-tok"),),
        )
        db.execute(
            "INSERT INTO github_accounts (id, name, repo, branch, token, committer_name, committer_email, user_id)"
            " VALUES (1, 'Blog Repo', 'alex/blog', 'main', ?, '', '', 1)",
            (security.encrypt_secret("ghp_tok_12345"),),
        )
        db.execute(
            "INSERT INTO tumblr_accounts (id, name, blog_name, blog_uuid, blog_url, access_token, refresh_token, token_expires_at, user_id)"
            " VALUES (1, 'Tumblr Main', 'alexblog', 't:alexblog-uuid', 'https://alexblog.tumblr.com', ?, ?, '2099-01-01T00:00:00Z', 1)",
            (security.encrypt_secret("tb-acc"), security.encrypt_secret("tb-ref")),
        )
        # Other user's destination to test cross-user ownership rollback
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, access_jwt, refresh_jwt, session_expires_at, user_id)"
            " VALUES (99, 'Other User Bsky', 'other.bsky.social', ?, ?, ?, '2099-01-01T00:00:00Z', 2)",
            (
                security.encrypt_secret("other-pw"),
                security.encrypt_secret("other-acc"),
                security.encrypt_secret("other-ref"),
            ),
        )
    return tmp_path


def _all_echoes():
    with database.get_db() as db:
        return db.execute("SELECT * FROM echoes ORDER BY id ASC").fetchall()


class TestMultiDestinationFanoutApi:
    def test_creates_three_independent_echoes_atomically(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["mastodon:1", "bluesky:1", "microblog:1"],
                "template": "{{ title }} — {{ link }}",
                "visibility": "unlisted",
                "use_markdown": "true",
                "filter_keywords": "spoiler, nsfw",
                "filter_mode": "exclude",
                "content_warning": "Blog Update",
                "attach_image": "true",
                "delivery_mode": "instant",
                "drip_limit": "4",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/echoes"

        rows = _all_echoes()
        assert len(rows) == 3
        assert [(r["destination_type"], r["destination_id"]) for r in rows] == [
            ("mastodon", 1),
            ("bluesky", 1),
            ("microblog", 1),
        ]
        for r in rows:
            assert r["feed_id"] == 1
            assert r["template"] == "{{ title }} — {{ link }}"
            assert r["filter_keywords"] == "spoiler, nsfw"
            assert r["filter_mode"] == "exclude"
            assert r["content_warning"] == "Blog Update"
            assert r["attach_image"] == 1
            assert r["delivery_mode"] == "instant"
            assert r["drip_limit"] == 4
            assert r["enabled"] == 1
        # Mastodon keeps use_markdown=1; non-Mastodon clamps to 0
        assert rows[0]["use_markdown"] == 1
        assert rows[0]["visibility"] == "unlisted"
        assert rows[1]["use_markdown"] == 0
        assert rows[2]["use_markdown"] == 0

    def test_allows_up_to_five_destinations_and_rejects_six(self, fanout_env):
        client = TestClient(app)
        resp_six = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": [
                    "mastodon:1",
                    "bluesky:1",
                    "microblog:1",
                    "email:1",
                    "matrix:1",
                    "tumblr:1",
                ],
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp_six.status_code == 400
        assert len(_all_echoes()) == 0

        resp_five = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": [
                    "mastodon:1",
                    "bluesky:1",
                    "microblog:1",
                    "email:1",
                    "matrix:1",
                ],
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp_five.status_code == 303
        assert len(_all_echoes()) == 5

    def test_ownership_failure_rolls_back_entire_transaction(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["mastodon:1", "bluesky:99", "microblog:1"],
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 404
        assert len(_all_echoes()) == 0

    def test_validation_failure_inserts_zero_rows(self, fanout_env):
        client = TestClient(app)
        # GitHub selected without required github_path
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["mastodon:1", "github:1"],
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert len(_all_echoes()) == 0

    def test_digest_mode_rejected_when_non_email_destination_included(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["email:1", "bluesky:1"],
                "delivery_mode": "digest",
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "email" in resp.json()["detail"].lower()
        assert len(_all_echoes()) == 0

    def test_digest_mode_succeeds_for_multiple_email_destinations(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["email:1", "email:2"],
                "delivery_mode": "digest",
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        rows = _all_echoes()
        assert len(rows) == 2
        assert all(r["destination_type"] == "email" and r["delivery_mode"] == "digest" for r in rows)

    def test_per_destination_clamps_applied_consistently(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["email:1", "matrix:1", "github:1", "bluesky:1"],
                "github_path": "posts/{{ title | slug }}.md",
                "github_commit": "Publish {{ title }}",
                "email_render_html": "true",
                "matrix_render_html": "",
                "attach_image": "true",
                "template": "{{ title }} {{ link }}",
                "delivery_mode": "instant",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        by_type = {r["destination_type"]: r for r in _all_echoes()}
        assert by_type["email"]["render_html"] == 1
        assert by_type["matrix"]["render_html"] == 0
        assert by_type["bluesky"]["render_html"] == 0
        assert by_type["github"]["render_html"] == 0
        assert by_type["github"]["attach_image"] == 0
        assert by_type["github"]["github_path"] == "posts/{{ title | slug }}.md"
        assert by_type["bluesky"]["attach_image"] == 1
        assert by_type["email"]["attach_image"] == 1

    def test_empty_destinations_rejected(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={"feed_id": "1", "template": "{{ title }}", "enabled": "true"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert len(_all_echoes()) == 0

    def test_legacy_single_destination_api_remains_compatible(self, fanout_env):
        client = TestClient(app)
        resp = client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destination_type": "bluesky",
                "bluesky_account_id": "1",
                "template": "{{ title }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        rows = _all_echoes()
        assert len(rows) == 1
        assert rows[0]["destination_type"] == "bluesky"
        assert rows[0]["destination_id"] == 1

    def test_echoes_page_renders_checkboxes_and_duplicate_button(self, fanout_env):
        client = TestClient(app)
        client.post(
            "/api/echoes",
            data={
                "feed_id": "1",
                "destinations": ["mastodon:1"],
                "template": "{{ title }} {{ link }}",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        html = client.get("/echoes").text
        assert 'name="destinations" value="mastodon:1"' in html
        assert 'name="destinations" value="bluesky:1"' in html
        assert 'name="destinations" value="microblog:1"' in html
        assert 'name="destinations" value="email:1"' in html
        assert 'onclick="duplicateEcho(1)"' in html
        assert ">Duplicate</button>" in html


# ---------------------------------------------------------------------------
# Headless Chrome browser E2E test for multi-select, Digest validation & Duplicate
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CdpPage:
    def __init__(self, ws_url: str):
        self._ws = ws_connect(ws_url, max_size=32 * 1024 * 1024)
        self._id = 0
        self._send("Page.enable")
        self._send("Runtime.enable")

    def _send(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        req_id = self._id
        self._ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._ws.recv(timeout=20))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})

    def goto(self, url: str) -> None:
        self._send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        self._send("Page.navigate", {"url": url})
        for _ in range(80):
            if self.eval("document.readyState === 'complete'"):
                break
            time.sleep(0.05)

    def eval(self, expr: str):
        res = self._send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def close(self) -> None:
        self._ws.close()


_SERVER_SCRIPT = """
import os, sys
os.environ["FEEDECHO_MODE"] = "single"
os.environ["FEEDECHO_ALLOW_INSECURE"] = "1"
os.environ["FEEDECHO_DB_PATH"] = sys.argv[1]
os.environ["FEEDECHO_CREDENTIAL_KEY"] = sys.argv[2]

import database, security, app as app_mod
import uvicorn

app_mod.start_scheduler = lambda: None
app_mod.stop_scheduler = lambda: None
database.init_db()
with database.get_db() as db:
    db.execute("INSERT INTO feeds (id, name, url, poll_interval, user_id) VALUES (1, 'Personal Blog', 'https://example.com/rss.xml', 15, 1)")
    db.execute("INSERT INTO feeds (id, name, url, poll_interval, user_id) VALUES (2, 'Tech Notes', 'https://example.com/atom.xml', 15, 1)")
    db.execute("INSERT INTO accounts (id, name, username, instance, access_token, user_id) VALUES (1, 'Masto', 'alex', 'https://mastodon.social', ?, 1)", (security.encrypt_secret("m-tok"),))
    db.execute("INSERT INTO bluesky_accounts (id, name, handle, app_password, access_jwt, refresh_jwt, session_expires_at, user_id) VALUES (1, 'Bsky', 'alex.bsky.social', ?, ?, ?, '2099-01-01T00:00:00Z', 1)", (security.encrypt_secret("p"), security.encrypt_secret("a"), security.encrypt_secret("r")))
    db.execute("INSERT INTO microblog_accounts (id, name, uid, token, user_id) VALUES (1, 'Micro.blog', 'alex.micro.blog', ?, 1)", (security.encrypt_secret("mb"),))
    db.execute("INSERT INTO email_accounts (id, name, email, user_id) VALUES (1, 'Newsletter', 'newsletter@example.com', 1)")
    db.execute(
        \"\"\"INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility,
                               filter_keywords, filter_mode, content_warning, attach_image,
                               render_html, use_markdown, delivery_mode, drip_limit, enabled, user_id)
           VALUES (1, 2, 'mastodon', 1, 'Custom: {{ title }} {{ link }}', 'unlisted',
                   'spoiler, ad', 'include', 'CW Note', 1, 0, 1, 'instant', 3, 1, 1)\"\"\"
    )

uvicorn.run(app_mod.app, host="127.0.0.1", port=int(sys.argv[3]), log_level="error")
"""


@pytest.fixture
def fanout_browser(tmp_path):
    chrome_bin = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome_bin:
        pytest.skip("Headless Chrome not installed")

    db_path = tmp_path / "browser_fanout.db"
    port = _free_port()
    debug_port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    server_proc = subprocess.Popen(
        [sys.executable, "-c", _SERVER_SCRIPT, str(db_path), TEST_FERNET_KEY, str(port)],
        cwd=str(REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    chrome_proc = None
    page = None
    try:
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"{base_url}/echoes", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Server failed to start")

        chrome_proc = subprocess.Popen(
            [
                chrome_bin,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--remote-debugging-port={debug_port}",
                f"--user-data-dir={tmp_path / 'chrome_profile'}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ws_url = None
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=1) as r:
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
        yield {"page": page, "base_url": base_url}
    finally:
        if page is not None:
            page.close()
        for proc in (chrome_proc, server_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def test_browser_fanout_options_digest_validation_and_duplicate(fanout_browser):
    page = fanout_browser["page"]
    page.goto(f"{fanout_browser['base_url']}/echoes")

    state = page.eval(
        """(() => {
            const drawer = document.getElementById('new-echo-drawer');
            drawer.open = true;

            // Check 3 destinations (Mastodon, Bluesky, Micro.blog)
            const boxes = Array.from(document.querySelectorAll('#echo-destinations-list input[name="destinations"]'));
            boxes.forEach((cb) => {
                cb.checked = ['mastodon:1', 'bluesky:1', 'microblog:1'].includes(cb.value);
            });
            toggleDestFields();

            const count3 = document.getElementById('echo-dest-count').textContent.trim();
            const submit3 = document.getElementById('echo-submit-btn').textContent.trim();
            const mastoVisible = getComputedStyle(document.getElementById('mastodon-fields')).display !== 'none';
            const emailHidden = getComputedStyle(document.getElementById('email-fields')).display === 'none';

            // Digest mode with Email + Bluesky -> inline error & disabled submit
            boxes.forEach((cb) => {
                cb.checked = ['email:1', 'bluesky:1'].includes(cb.value);
            });
            document.getElementById('echo-delivery-mode').value = 'digest';
            toggleDestFields();
            const digestErrHidden = document.getElementById('echo-dest-validation-error').hidden;
            const digestErrText = document.getElementById('echo-dest-validation-error').textContent.trim();
            const submitDisabledOnDigest = document.getElementById('echo-submit-btn').disabled;

            // Click Duplicate on row 1
            duplicateEcho(1);
            const checkedAfterDup = boxes.filter((cb) => cb.checked).length;
            const dupFeed = document.getElementById('echo-feed-id').value;
            const dupTemplate = document.getElementById('echo-template').value;
            const dupDelivery = document.getElementById('echo-delivery-mode').value;
            const dupAttach = document.getElementById('echo-attach-image').checked;
            const dupKw = document.getElementById('echo-filter-keywords').value;
            const dupMode = document.getElementById('echo-filter-mode').value;
            const dupCw = document.getElementById('echo-content-warning').value;
            const dupDrip = document.getElementById('echo-drip-limit').value;
            const dupAdvOpen = document.querySelector('#new-echo-form details.echo-advanced-options').open;

            return {
                count3, submit3, mastoVisible, emailHidden,
                digestErrHidden, digestErrText, submitDisabledOnDigest,
                checkedAfterDup, dupFeed, dupTemplate, dupDelivery,
                dupAttach, dupKw, dupMode, dupCw, dupDrip, dupAdvOpen,
            };
        })()"""
    )

    assert state["count3"] == "(3 selected)"
    assert state["submit3"] == "Create 3 Echoes"
    assert state["mastoVisible"] is True
    assert state["emailHidden"] is True
    assert state["digestErrHidden"] is False
    assert "Email destinations" in state["digestErrText"]
    assert state["submitDisabledOnDigest"] is True

    assert state["checkedAfterDup"] == 0
    assert state["dupFeed"] == "2"
    assert state["dupTemplate"] == "Custom: {{ title }} {{ link }}"
    assert state["dupDelivery"] == "instant"
    assert state["dupAttach"] is True
    assert state["dupKw"] == "spoiler, ad"
    assert state["dupMode"] == "include"
    assert state["dupCw"] == "CW Note"
    assert state["dupDrip"] == "3"
    assert state["dupAdvOpen"] is True
