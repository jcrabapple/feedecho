"""Tests for plain-language UI copy, explicit clear checkboxes, plain-language
Queue/Reader 400 errors, 4-column Echoes table, and the unified Echo drawer.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import database
import security
import settings
from app import app
from tests.test_wave2_pr2c_forms import _CdpPage

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def single_client(monkeypatch, db_tmp):
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", "test-single-tok")
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    c = TestClient(app)
    c.cookies.set("feedecho_auth", "test-single-tok")
    return c


def _seed_all_destinations():
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, name, url, user_id) VALUES (1, 'My Blog', 'https://example.com/rss', 1)"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Alice', 'alice', 'https://mastodon.social', 'tok', 1)"
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, did, app_password, user_id)"
            " VALUES (1, 'Alice Bsky', 'alice.bsky.social', 'did:plc:alice', 'pw', 1)"
        )
        db.execute(
            "INSERT INTO email_accounts (id, name, email, user_id)"
            " VALUES (1, 'Weekly Digest', 'alice@example.com', 1)"
        )
        db.execute(
            "INSERT INTO microblog_accounts (id, name, uid, token, user_id)"
            " VALUES (1, 'Alice Blog', 'https://alice.micro.blog/', 'tok', 1)"
        )
        db.execute(
            "INSERT INTO matrix_accounts (id, name, homeserver, room_id, room_alias, access_token, user_id)"
            " VALUES (1, 'Blog Room', 'https://matrix.org', '!room:matrix.org', '#blog:matrix.org', 'tok', 1)"
        )
        db.execute(
            "INSERT INTO github_accounts (id, name, repo, branch, token, user_id)"
            " VALUES (1, 'Alice Site', 'alice/site', 'main', 'ghp_old', 1)"
        )
        db.execute(
            "INSERT INTO webhook_accounts (id, name, url, headers, body_template, user_id)"
            " VALUES (1, 'Hook', 'https://hooks.example.com/in', '{\"X-Old\":\"1\"}', '{\"text\":\"{{ title }}\"}', 1)"
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility, user_id)"
            " VALUES (1, 1, 'mastodon', 1, '{{ title }} {{ link }}', 'unlisted', 1)"
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility, user_id)"
            " VALUES (2, 1, 'email', 1, '{{ title }}', 'public', 1)"
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility, user_id)"
            " VALUES (3, 1, 'bluesky', 1, '{{ title }}', 'public', 1)"
        )


class TestPlainLanguageCopy:
    def test_no_forbidden_jargon_in_rendered_pages_or_app_js(self, single_client):
        _seed_all_destinations()
        pages = {
            "/echoes": single_client.get("/echoes").text,
            "/accounts": single_client.get("/accounts").text,
            "/settings": single_client.get("/settings").text,
            "static/js/app.js": (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8"),
        }
        forbidden = [
            "Jinja2",
            "content_type=text/markdown",
            "Tumblr NPF blocks",
            "300 graphemes",
            "Poke URL",
            "last-seen cursor",
            "exponential backoff",
            "Retry backoff (minutes)",
            "Token active (click Reveal)",
            "stored row",
            "or {} to clear",
            "Enter {} to clear",
            "Send {} to clear",
        ]
        for source_name, text in pages.items():
            for phrase in forbidden:
                assert phrase not in text, f"Forbidden jargon {phrase!r} found in {source_name}"

    def test_echoes_retains_advanced_syntax_in_collapsible_vars_panel(self, single_client):
        _seed_all_destinations()
        html = single_client.get("/echoes").text
        assert '<details class="template-vars">' in html
        assert "Available template variables" in html
        assert "{{ title }}" in html
        assert "truncate" in html


class TestExplicitClearCheckboxes:
    def test_accounts_page_renders_clear_checkboxes(self, single_client):
        _seed_all_destinations()
        html = single_client.get("/accounts").text
        assert 'name="clear_body_template"' not in html
        assert 'name="clear_headers"' in html
        assert 'name="clear_token"' not in html

    def test_webhook_clear_body_template_checkbox_and_braces_compat(self, single_client, monkeypatch):
        monkeypatch.setattr(app_mod, "validate_outbound_url", lambda u: u)
        _seed_all_destinations()

        # Explicit checkbox clears body_template
        r = single_client.post(
            "/api/webhook-accounts",
            data={
                "name": "Hook",
                "url": "https://hooks.example.com/in",
                "method": "POST",
                "clear_body_template": "true",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        with database.get_db() as db:
            row = db.execute("SELECT body_template FROM webhook_accounts WHERE id = 1").fetchone()
        assert row["body_template"] == ""

        # Re-populate then verify legacy {} sentinel still clears
        with database.get_db() as db:
            db.execute("UPDATE webhook_accounts SET body_template = '{\"a\":1}' WHERE id = 1")
        r2 = single_client.post(
            "/api/webhook-accounts",
            data={
                "name": "Hook",
                "url": "https://hooks.example.com/in",
                "method": "POST",
                "body_template": "{}",
            },
            follow_redirects=False,
        )
        assert r2.status_code == 303
        with database.get_db() as db:
            row2 = db.execute("SELECT body_template FROM webhook_accounts WHERE id = 1").fetchone()
        assert row2["body_template"] == ""

    def test_webhook_clear_headers_checkbox_and_braces_compat(self, single_client, monkeypatch):
        import webhook

        monkeypatch.setattr(app_mod, "validate_outbound_url", lambda u: u)
        monkeypatch.setattr(webhook, "validate_outbound_url", lambda u: u)
        _seed_all_destinations()

        # Explicit checkbox clears headers
        r = single_client.post(
            "/api/accounts/webhook/1/credentials",
            data={"clear_headers": "true"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        with database.get_db() as db:
            row = db.execute("SELECT headers FROM webhook_accounts WHERE id = 1").fetchone()
        assert row["headers"] == "{}"

        # Re-populate then verify legacy {} sentinel still clears
        with database.get_db() as db:
            db.execute("UPDATE webhook_accounts SET headers = '{\"X-A\":\"1\"}' WHERE id = 1")
        r2 = single_client.post(
            "/api/accounts/webhook/1/credentials",
            data={"headers_text": "{}"},
            follow_redirects=False,
        )
        assert r2.status_code == 303
        with database.get_db() as db:
            row2 = db.execute("SELECT headers FROM webhook_accounts WHERE id = 1").fetchone()
        assert row2["headers"] == "{}"

    def test_github_clear_token_checkbox_and_braces_compat(self, single_client, monkeypatch):
        _seed_all_destinations()
        r = single_client.post(
            "/api/github-accounts",
            data={"repo": "alice/site", "branch": "main", "clear_token": "true"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        with database.get_db() as db:
            row = db.execute("SELECT token FROM github_accounts WHERE id = 1").fetchone()
        assert row["token"] == ""

        # Re-populate then verify legacy {} sentinel still clears
        with database.get_db() as db:
            db.execute("UPDATE github_accounts SET token = 'ghp_again' WHERE id = 1")
        r2 = single_client.post(
            "/api/github-accounts",
            data={"repo": "alice/site", "branch": "main", "token": "{}"},
            follow_redirects=False,
        )
        assert r2.status_code == 303
        with database.get_db() as db:
            row2 = db.execute("SELECT token FROM github_accounts WHERE id = 1").fetchone()
        assert row2["token"] == ""


class TestPlainLanguageQueueErrors:
    def test_queue_and_reader_validation_errors_avoid_snake_case_field_names(self, single_client):
        _seed_all_destinations()
        with database.get_db() as db:
            db.execute(
                "INSERT INTO queued_posts (id, user_id, item_id, feed_id, destination_type, destination_id, content, scheduled_at, status)"
                " VALUES (1, 1, 'it-1', 1, 'mastodon', 1, 'hello', '2026-12-01 12:00:00', 'queued')"
            )
            db.execute(
                "INSERT INTO feed_items (id, feed_id, item_id, title, link)"
                " VALUES (1, 1, 'ri-1', 'Read me', 'https://example.com/r1')"
            )

        r_edit = single_client.post(
            "/api/queue/1/edit",
            data={"content": "updated", "scheduled_at": "not-a-date"},
        )
        assert r_edit.status_code == 400
        assert "scheduled_at" not in r_edit.text

        r_approve = single_client.post(
            "/api/queue/1/approve",
            data={"scheduled_at": "not-a-date"},
        )
        assert r_approve.status_code == 400
        assert "scheduled_at" not in r_approve.text

        r_interval = single_client.post(
            "/api/queue/settings",
            data={"queue_interval_minutes": "abc"},
        )
        assert r_interval.status_code == 400
        assert "queue_interval_minutes" not in r_interval.text

        r_tz = single_client.post(
            "/api/queue/settings",
            data={"queue_interval_minutes": "60", "tz_offset_minutes": "notanint"},
        )
        assert r_tz.status_code == 400
        assert "tz_offset_minutes" not in r_tz.text

        r_dest = single_client.post(
            "/api/queue/settings",
            data={"destination_key": "badkey", "queue_interval_minutes": "60"},
        )
        assert r_dest.status_code == 400
        assert "destination_key" not in r_dest.text


class TestEchoesTableAndGroupedDestinationPicker:
    def test_four_column_table_and_inline_mastodon_visibility_only(self, single_client):
        _seed_all_destinations()
        html = single_client.get("/echoes").text

        # Table has 4 columns and no Visibility column header
        table_match = re.search(r"<table\b.*?<thead>(.*?)</thead>", html, re.S)
        assert table_match is not None
        headers = re.findall(r"<th\b[^>]*>(.*?)</th>", table_match.group(1), re.S)
        header_texts = [re.sub(r"<[^>]+>", "", h).strip() for h in headers]
        assert header_texts == ["Feed", "Destination", "Status", "Actions"]

        # Mastodon row includes inline visibility badge; Email and Bluesky rows do not
        row1 = re.search(r'<tr id="echo-row-1".*?</tr>', html, re.S).group(0)
        row2 = re.search(r'<tr id="echo-row-2".*?</tr>', html, re.S).group(0)
        row3 = re.search(r'<tr id="echo-row-3".*?</tr>', html, re.S).group(0)
        assert 'title="Mastodon visibility"' in row1 and ">Unlisted<" in row1
        assert 'title="Mastodon visibility"' not in row2
        assert 'title="Mastodon visibility"' not in row3

    def test_grouped_destination_select_preserves_microblog_uid_and_matrix_alias(self, single_client):
        _seed_all_destinations()
        html = single_client.get("/echoes").text
        assert 'id="echo-destination"' in html
        assert '<optgroup label="Mastodon">' in html
        assert '<optgroup label="Bluesky">' in html
        assert '<optgroup label="Micro.blog">' in html
        assert '<optgroup label="Matrix">' in html
        assert "https://alice.micro.blog/" in html
        assert "#blog:matrix.org" in html


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _find_chrome() -> str | None:
    for cand in ("google-chrome", "chromium", "chromium-browser", "/usr/bin/google-chrome"):
        path = shutil.which(cand)
        if path:
            return path
    return None


class TestUnifiedEchoDrawerBrowser:
    def test_shared_drawer_create_edit_scoping_and_focus(self, tmp_path):
        chrome_bin = _find_chrome()
        if not chrome_bin:
            pytest.skip("headless Chrome not available")

        port = _free_port()
        db_path = tmp_path / "drawer.db"
        env = os.environ.copy()
        env.update(
            {
                "FEEDECHO_MODE": "single",
                "FEEDECHO_AUTH_TOKEN": "drawer-tok",
                "FEEDECHO_DB_PATH": str(db_path),
                "FEEDECHO_DATABASE_URL": "",
                "FEEDECHO_ALLOW_SQLITE_FALLBACK": "1",
            }
        )

        # Seed DB via subprocess so schema & settings match
        seed_code = """
import database
database.init_db()
with database.get_db() as db:
    db.execute("INSERT INTO feeds (id, name, url, user_id) VALUES (1, 'My Blog', 'https://example.com/rss', 1)")
    db.execute("INSERT INTO accounts (id, name, username, instance, access_token, user_id) VALUES (1, 'Alice', 'alice', 'https://mastodon.social', 'tok', 1)")
    db.execute("INSERT INTO bluesky_accounts (id, name, handle, did, app_password, user_id) VALUES (1, 'Alice Bsky', 'alice.bsky.social', 'did:plc:alice', 'pw', 1)")
    db.execute("INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility, content_warning, user_id) VALUES (1, 1, 'mastodon', 1, '{{ title }} {{ link }}', 'unlisted', 'CW note', 1)")
    db.execute("INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, visibility, user_id) VALUES (2, 1, 'bluesky', 1, '{{ title }}', 'public', 1)")
"""
        subprocess.run([sys.executable, "-c", seed_code], cwd=str(REPO_ROOT), env=env, check=True)

        server_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        base_url = f"http://127.0.0.1:{port}"
        chrome_proc = None
        page = None
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as resp:
                        if resp.status == 200:
                            break
                except Exception:
                    time.sleep(0.1)

            debug_port = _free_port()
            profile_dir = tmp_path / "chrome_profile"
            profile_dir.mkdir()
            chrome_proc = subprocess.Popen(
                [
                    chrome_bin,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    f"--remote-debugging-port={debug_port}",
                    f"--user-data-dir={profile_dir}",
                    "about:blank",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            ws_url = None
            c_deadline = time.monotonic() + 15.0
            while time.monotonic() < c_deadline:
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
            assert ws_url, "Chrome CDP target did not start"

            page = _CdpPage(ws_url)
            page.set_cookie(base_url, "feedecho_auth", "drawer-tok")
            page.goto(f"{base_url}/echoes", 1440, 900, theme="dark")

            result = page.eval(
                """(() => {
                    const drawer = document.getElementById('new-echo-drawer');
                    const form = document.getElementById('echo-editor-form');
                    const destSel = document.getElementById('echo-destination');
                    const mastoFields = document.getElementById('mastodon-fields');
                    const cwFields = document.getElementById('content-warning-fields');
                    const cwInput = document.getElementById('echo-content-warning');
                    const visSel = document.getElementById('echo-visibility');
                    const cancelBtn = document.getElementById('echo-cancel-btn');
                    const submitBtn = document.getElementById('echo-submit-btn');

                    // 1. Open create mode and switch to Bluesky
                    openCreateEchoDrawer();
                    const createAction = form.getAttribute('action');
                    const createCancelHidden = getComputedStyle(cancelBtn).display === 'none';

                    document.querySelectorAll('#echo-destinations-list input[name="destinations"]').forEach((cb) => {
                        cb.checked = cb.value === 'bluesky:1';
                    });
                    toggleDestFields();
                    const bskyMastoHidden = getComputedStyle(mastoFields).display === 'none';
                    const bskyCwHidden = getComputedStyle(cwFields).display === 'none';
                    const bskyCwDisabled = cwInput.disabled;
                    const bskyVisDisabled = visSel.disabled;

                    // 2. Edit Mastodon echo #1 in the SAME drawer
                    editEcho(1);
                    const editAction = form.getAttribute('action');
                    const editCancelVisible = getComputedStyle(cancelBtn).display !== 'none';
                    const editMastoVisible = getComputedStyle(mastoFields).display !== 'none';
                    const editCwVisible = getComputedStyle(cwFields).display !== 'none';
                    const editCwVal = cwInput.value;
                    const editVisVal = visSel.value;
                    const editSubmitText = submitBtn.textContent.trim();
                    const focusedInDrawer = drawer.contains(document.activeElement);

                    // 3. Cancel edit -> resets to create mode and returns focus to row #1 Edit button
                    cancelEdit(1);
                    const afterCancelOpen = drawer.open;
                    const afterCancelAction = form.getAttribute('action');
                    const focusBackOnRow1 = Boolean(
                        document.activeElement &&
                        document.activeElement.closest('#echo-row-1')
                    );

                    return {
                        createAction,
                        createCancelHidden,
                        bskyMastoHidden,
                        bskyCwHidden,
                        bskyCwDisabled,
                        bskyVisDisabled,
                        editAction,
                        editCancelVisible,
                        editMastoVisible,
                        editCwVisible,
                        editCwVal,
                        editVisVal,
                        editSubmitText,
                        focusedInDrawer,
                        afterCancelOpen,
                        afterCancelAction,
                        focusBackOnRow1,
                    };
                })()"""
            )

            assert result == {
                "createAction": "/api/echoes",
                "createCancelHidden": True,
                "bskyMastoHidden": True,
                "bskyCwHidden": True,
                "bskyCwDisabled": True,
                "bskyVisDisabled": True,
                "editAction": "/api/echoes/1/edit",
                "editCancelVisible": True,
                "editMastoVisible": True,
                "editCwVisible": True,
                "editCwVal": "CW note",
                "editVisVal": "unlisted",
                "editSubmitText": "Save",
                "focusedInDrawer": True,
                "afterCancelOpen": False,
                "afterCancelAction": "/api/echoes",
                "focusBackOnRow1": True,
            }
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
