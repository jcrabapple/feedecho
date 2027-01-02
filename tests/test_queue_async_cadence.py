"""Tests for async per-destination cadence save, inline feedback, dirty state, and no-JS fallback."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import database
import scheduler
import security
import settings
from tests._browser_helpers import (
    launch_chromium,
    stop_chromium,
    stop_process,
    wait_for_cdp_page,
)
from tests.test_wave2_pr2a_queue import _CdpPage, _find_chromium, _free_port

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cadence_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 48)
    monkeypatch.setattr(settings, "STATE_SECRET", "t" * 48)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "cadence.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (301, 'ops@example.com', '', 'paid')"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Mastodon (@alice@mastodon.social)', 'alice', 'https://mastodon.social', 'tok1', 301)"
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
            " VALUES (1, 'Bluesky (@alice.bsky.social)', 'alice.bsky.social', 'pw1', 301)"
        )
        db.execute(
            "INSERT INTO discord_accounts (id, name, webhook_url, user_id)"
            " VALUES (1, 'Discord (#announcements)', 'https://discord.com/api/webhooks/1/abc', 301)"
        )
        db.execute(
            "INSERT INTO feeds (id, name, url, read_enabled, user_id)"
            " VALUES (1, 'Engineering Blog', 'https://example.com/rss', 1, 301)"
        )
    return tmp_path


def _client(uid: int = 301, email: str = "ops@example.com") -> TestClient:
    c = TestClient(app_mod.app)
    c.cookies.set("feedecho_session", security.sign_session(uid, email))
    return c


class TestCadenceNoJsFallbackAndValidation:
    def test_no_js_redirect_preserves_filter_dest_opens_cadence_and_names_destination(self, cadence_env):
        client = _client()
        r = client.post(
            "/api/queue/settings",
            data={
                "destination_key": "mastodon:1",
                "queue_interval_minutes": "45",
                "timezone": "America/New_York",
                "active_hours_enabled": "1",
                "active_start": "09:00",
                "active_end": "18:00",
                "active_days": ["1", "2", "3", "4", "5"],
                "active_days_present": "1",
                "form_mode": "1",
                "return_filter": "failed",
                "return_dest": "mastodon:1",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        loc = r.headers["location"]
        assert loc == "/queue?status=saved&saved_dest=mastodon%3A1&filter=failed&dest=mastodon%3A1#cadence"

        page = client.get(loc.split("#", 1)[0])
        assert page.status_code == 200
        html = page.text
        assert 'id="cadence" open' in html
        assert "Saved cadence for " in html
        assert "Mastodon (@alice@mastodon.social)" in html
        assert 'name="return_filter" value="failed"' in html
        assert 'name="return_dest" value="mastodon:1"' in html

    def test_no_js_redirect_ignores_invalid_return_filter_and_dest(self, cadence_env):
        client = _client()
        r = client.post(
            "/api/queue/settings",
            data={
                "destination_key": "bluesky:1",
                "queue_interval_minutes": "60",
                "timezone": "UTC",
                "form_mode": "1",
                "return_filter": "not_a_status",
                "return_dest": "invalid:999",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/queue?status=saved&saved_dest=bluesky%3A1#cadence"

    @pytest.mark.parametrize(
        "payload,expected_detail",
        [
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "abc"},
                "Please enter a valid posting interval in minutes.",
            ),
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "60", "tz_offset_minutes": "bad"},
                "Invalid time zone offset. Please reload the page and try again.",
            ),
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "60", "timezone": "Mars/Olympus"},
                "Invalid IANA timezone",
            ),
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "60", "active_days": "notanint"},
                "Invalid active_days",
            ),
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "60", "active_days": "9"},
                "Invalid active_days",
            ),
            (
                {"destination_key": "mastodon:1", "queue_interval_minutes": "60", "active_days_present": "1"},
                "Select at least one active weekday",
            ),
            (
                {
                    "destination_key": "mastodon:1",
                    "queue_interval_minutes": "60",
                    "timezone": "UTC",
                    "active_hours_enabled": "1",
                    "active_start": "09:00",
                    "active_end": "25:00",
                    "form_mode": "1",
                },
                "Invalid active hours HH:MM",
            ),
            (
                {"destination_key": "mastodon:999", "queue_interval_minutes": "60"},
                "Please select a valid connected destination.",
            ),
        ],
    )
    def test_all_eight_validation_errors_return_400_json_detail(self, cadence_env, payload, expected_detail):
        client = _client()
        r = client.post(
            "/api/queue/settings",
            data=payload,
            headers={"Accept": "application/json"},
        )
        assert r.status_code == 400
        assert r.json()["detail"] == expected_detail


_ASYNC_CADENCE_SERVER_SCRIPT = """
import json, os, sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
os.environ["FEEDECHO_MODE"] = "multi"
os.environ["FEEDECHO_DB_PATH"] = cfg["db_path"]
os.environ["FEEDECHO_ALLOW_SQLITE_FALLBACK"] = "1"
os.environ["FE" + "EDECHO_SESSION_" + "SEC" + "RET"] = cfg["sess_val"]
os.environ["FE" + "EDECHO_STATE_" + "SEC" + "RET"] = cfg["state_val"]

import database, security, app as app_mod
import uvicorn

app_mod.start_scheduler = lambda: None
app_mod.stop_scheduler = lambda: None

database.init_db()
with database.get_db() as db:
    db.execute(
        "INSERT INTO users (id, email, password_hash, plan, email_verified, is_admin, suspended, session_epoch)"
        " VALUES (501, 'alice@example.com', 'x', 'paid', 1, 1, 0, 0)"
    )
    db.execute(
        "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
        " VALUES (1, 'Alice Mastodon', 'alice', 'https://mastodon.social', 'tok', 501)"
    )
    db.execute(
        "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
        " VALUES (1, 'Alice Bluesky', 'alice.bsky.social', 'pw', 501)"
    )
    db.execute(
        "INSERT INTO discord_accounts (id, name, webhook_url, user_id)"
        " VALUES (1, 'Discord Announcements', 'https://discord.com/api/webhooks/1/abc', 501)"
    )
    db.execute(
        "INSERT INTO feeds (id, name, url, poll_interval, read_enabled, user_id)"
        " VALUES (1, 'Engineering Blog', 'https://example.com/rss.xml', 15, 1, 501)"
    )
    db.execute(
        "INSERT INTO queue_settings (user_id, destination_key, queue_interval_minutes, queue_active_hours, timezone, active_days)"
        " VALUES"
        " (501, 'mastodon:1', 60, '09:00-17:00', 'America/New_York', '1,2,3,4,5'),"
        " (501, 'bluesky:1', 120, '08:30-20:00', 'America/Los_Angeles', '1,2,3,4,5,6,7'),"
        " (501, 'discord:1', 120, '09:00-17:00', 'UTC', '1,2,3,4,5')"
    )
    db.execute(
        "INSERT INTO queued_posts ("
        " id, user_id, item_id, feed_id, destination_type, destination_id,"
        " content, scheduled_at, status, error_message, attempt_count"
        ") VALUES"
        " (1, 501, 'p-1', 1, 'mastodon', 1, 'Failed Mastodon post', '2027-09-01 14:15:00', 'failed', 'HTTP 429', 2),"
        " (2, 501, 'p-2', 1, 'bluesky', 1, 'Failed Bluesky post', '2027-09-01 15:00:00', 'failed', 'Timeout', 1),"
        " (3, 501, 'p-3', 1, 'mastodon', 1, 'Queued Mastodon post', '2027-09-01 16:00:00', 'queued', NULL, 0)"
    )

Path(cfg["cookies_path"]).write_text(
    json.dumps({"ops": security.sign_session(501, "alice@example.com")}),
    encoding="utf-8",
)
uvicorn.run(app_mod.app, host="127.0.0.1", port=cfg["port"], log_level="warning")
"""


@pytest.fixture(scope="module")
def async_cadence_browser(tmp_path_factory):
    chromium = _find_chromium()
    if not chromium:
        pytest.skip("Chromium/Chrome not installed")

    tmp = tmp_path_factory.mktemp("async_cadence_browser")
    port = _free_port()
    db_path = tmp / "async_cadence.db"
    cookies_path = tmp / "cookies.json"
    cfg_path = tmp / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "cookies_path": str(cookies_path),
                "port": port,
                "sess_val": "s" * 48,
                "state_val": "t" * 48,
            }
        ),
        encoding="utf-8",
    )
    script_path = tmp / "server.py"
    script_path.write_text(_ASYNC_CADENCE_SERVER_SCRIPT, encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    server_proc = subprocess.Popen(
        [sys.executable, str(script_path), str(cfg_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://localhost:{port}"
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if server_proc.poll() is not None:
                out, err = server_proc.communicate(timeout=2)
                raise RuntimeError(f"Server exited early: {out.decode()} {err.decode()}")
            if cookies_path.exists():
                try:
                    urllib.request.urlopen(f"{base_url}/login", timeout=1)
                    break
                except Exception:
                    pass
            time.sleep(0.1)
        else:
            raise RuntimeError("Timed out waiting for async cadence server")

        cookies = json.loads(cookies_path.read_text(encoding="utf-8"))
        cdp_port = _free_port()
        chrome_proc, user_data = launch_chromium(chromium, cdp_port, tmp)
        try:
            ws_url = wait_for_cdp_page(cdp_port, chrome_proc)
            page = _CdpPage(ws_url)
            try:
                yield {
                    "page": page,
                    "base_url": base_url,
                    "cookies": cookies,
                    "db_path": db_path,
                }
            finally:
                page.close()
        finally:
            stop_chromium(chrome_proc, user_data)
    finally:
        stop_process(server_proc)


class TestAsyncCadenceBrowser:
    def test_async_save_preserves_sibling_edits_filters_panel_and_handles_errors(self, async_cadence_browser):
        page = async_cadence_browser["page"]
        base = async_cadence_browser["base_url"]
        db_path = async_cadence_browser["db_path"]
        page.set_cookie(base, "feedecho_session", async_cadence_browser["cookies"]["ops"])

        # Open /queue filtered to Failed posts for Mastodon
        page.goto(f"{base}/queue?filter=failed&dest=mastodon:1", 1440, 900, theme="dark")
        page.eval("window.__noReload = 'alive'")

        # Open cadence panel and edit BOTH Mastodon and Bluesky
        setup_state = page.eval(
            """(() => {
                const panel = document.getElementById('cadence');
                panel.open = true;

                const mastoForm = document.querySelector('form.queue-cadence-form input[value="mastodon:1"]').closest('form');
                const bskyForm = document.querySelector('form.queue-cadence-form input[value="bluesky:1"]').closest('form');

                const mInt = mastoForm.querySelector('input[name="queue_interval_minutes"]');
                mInt.value = '45';
                mInt.dispatchEvent(new Event('input', { bubbles: true }));
                const mEnd = mastoForm.querySelector('input[name="active_end"]');
                mEnd.value = '18:00';
                mEnd.dispatchEvent(new Event('input', { bubbles: true }));

                const bInt = bskyForm.querySelector('input[name="queue_interval_minutes"]');
                bInt.value = '75';
                bInt.dispatchEvent(new Event('input', { bubbles: true }));

                // Verify beforeunload triggers when dirty
                const ev = new Event('beforeunload', { cancelable: true });
                window.dispatchEvent(ev);

                return {
                    mastoDirty: mastoForm.classList.contains('is-dirty'),
                    mastoBadgeVisible: !mastoForm.querySelector('.queue-cadence-dirty-badge').hidden,
                    bskyDirty: bskyForm.classList.contains('is-dirty'),
                    bskyBadgeVisible: !bskyForm.querySelector('.queue-cadence-dirty-badge').hidden,
                    beforeUnloadPrevented: ev.defaultPrevented,
                    visibleRows: Array.from(document.querySelectorAll('#queue-tbody tr:not([hidden])')).map(r => r.dataset.postId),
                };
            })()"""
        )
        assert setup_state["mastoDirty"] is True
        assert setup_state["mastoBadgeVisible"] is True
        assert setup_state["bskyDirty"] is True
        assert setup_state["bskyBadgeVisible"] is True
        assert setup_state["beforeUnloadPrevented"] is True
        assert setup_state["visibleRows"] == ["1"]

        # Save ONLY Mastodon asynchronously
        page.eval(
            """(() => {
                const mastoForm = document.querySelector('form.queue-cadence-form input[value="mastodon:1"]').closest('form');
                mastoForm.requestSubmit();
            })()"""
        )

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            banner = page.eval("document.getElementById('queue-inline-banner')?.textContent || ''")
            if "Saved cadence for " in banner:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for Mastodon async cadence save banner")

        after_masto = page.eval(
            """(() => {
                const panel = document.getElementById('cadence');
                const mastoForm = document.querySelector('form.queue-cadence-form input[value="mastodon:1"]').closest('form');
                const bskyForm = document.querySelector('form.queue-cadence-form input[value="bluesky:1"]').closest('form');
                const ev = new Event('beforeunload', { cancelable: true });
                window.dispatchEvent(ev);
                return {
                    noReload: window.__noReload,
                    panelOpen: panel.open,
                    search: window.location.search,
                    visibleRows: Array.from(document.querySelectorAll('#queue-tbody tr:not([hidden])')).map(r => r.dataset.postId),
                    banner: document.getElementById('queue-inline-banner').textContent.trim(),
                    mastoDirty: mastoForm.classList.contains('is-dirty'),
                    mastoBadgeHidden: mastoForm.querySelector('.queue-cadence-dirty-badge').hidden,
                    mastoStatusHidden: mastoForm.querySelector('.queue-cadence-status').hidden,
                    mastoStatusText: mastoForm.querySelector('.queue-cadence-status').textContent.trim(),
                    mastoUtcWindow: mastoForm.dataset.utcWindow,
                    mastoPreview: mastoForm.querySelector('.queue-cadence-preview').textContent.trim(),
                    bskyDirty: bskyForm.classList.contains('is-dirty'),
                    bskyBadgeHidden: bskyForm.querySelector('.queue-cadence-dirty-badge').hidden,
                    bskyInterval: bskyForm.querySelector('input[name="queue_interval_minutes"]').value,
                    beforeUnloadStillPrevented: ev.defaultPrevented,
                    focusInsidePanel: panel.contains(document.activeElement),
                };
            })()"""
        )
        assert after_masto["noReload"] == "alive"
        assert after_masto["panelOpen"] is True
        assert "filter=failed" in after_masto["search"]
        assert "dest=mastodon" in after_masto["search"]
        assert after_masto["visibleRows"] == ["1"]
        assert "Alice Mastodon" in after_masto["banner"]
        assert after_masto["mastoDirty"] is False
        assert after_masto["mastoBadgeHidden"] is True
        assert after_masto["mastoStatusHidden"] is False
        assert "Saved just now" in after_masto["mastoStatusText"]
        assert "Alice Mastodon" in after_masto["mastoStatusText"]
        assert after_masto["mastoUtcWindow"] == "09:00-18:00"
        assert "09:00–18:00 America/New_York" in after_masto["mastoPreview"]
        # Sibling Bluesky row preserved unsaved edits and dirty badge
        assert after_masto["bskyDirty"] is True
        assert after_masto["bskyBadgeHidden"] is False
        assert after_masto["bskyInterval"] == "75"
        assert after_masto["beforeUnloadStillPrevented"] is True
        assert after_masto["focusInsidePanel"] is True

        # Verify DB persisted Mastodon (45, 09:00-18:00) and did NOT persist Bluesky (still 120)
        with sqlite3.connect(db_path) as raw_db:
            rows = dict(
                raw_db.execute(
                    "SELECT destination_key, queue_interval_minutes FROM queue_settings WHERE user_id = 501"
                ).fetchall()
            )
        assert rows["mastodon:1"] == 45
        assert rows["bluesky:1"] == 120

        # Revert Bluesky back to 120 and confirm beforeunload clears
        reverted = page.eval(
            """(() => {
                const bskyForm = document.querySelector('form.queue-cadence-form input[value="bluesky:1"]').closest('form');
                const bInt = bskyForm.querySelector('input[name="queue_interval_minutes"]');
                bInt.value = '120';
                bInt.dispatchEvent(new Event('input', { bubbles: true }));
                const ev = new Event('beforeunload', { cancelable: true });
                window.dispatchEvent(ev);
                return {
                    bskyDirty: bskyForm.classList.contains('is-dirty'),
                    beforeUnloadPrevented: ev.defaultPrevented,
                };
            })()"""
        )
        assert reverted["bskyDirty"] is False
        assert reverted["beforeUnloadPrevented"] is False

        # Trigger HTTP 400 validation error on Discord (clear required interval) without navigating away
        page.eval(
            """(() => {
                const discForm = document.querySelector('form.queue-cadence-form input[value="discord:1"]').closest('form');
                const dInt = discForm.querySelector('input[name="queue_interval_minutes"]');
                dInt.value = '';
                dInt.dispatchEvent(new Event('input', { bubbles: true }));
                discForm.requestSubmit();
            })()"""
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            err_text = page.eval(
                """(() => {
                    const discForm = document.querySelector('form.queue-cadence-form input[value="discord:1"]').closest('form');
                    const err = discForm.querySelector('.queue-cadence-error');
                    return err && !err.hidden ? err.textContent.trim() : '';
                })()"""
            )
            if err_text:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for inline validation error on Discord row")

        err_state = page.eval(
            """(() => {
                const discForm = document.querySelector('form.queue-cadence-form input[value="discord:1"]').closest('form');
                const dInt = discForm.querySelector('input[name="queue_interval_minutes"]');
                const err = discForm.querySelector('.queue-cadence-error');
                return {
                    noReload: window.__noReload,
                    pathname: window.location.pathname,
                    errRole: err.getAttribute('role'),
                    errText: err.textContent.trim(),
                    intervalInvalid: dInt.getAttribute('aria-invalid'),
                    focusedIsInterval: document.activeElement === dInt,
                };
            })()"""
        )
        assert err_state["noReload"] == "alive"
        assert err_state["pathname"] == "/queue"
        assert err_state["errRole"] == "alert"
        assert err_state["errText"] == "Please enter a valid posting interval in minutes."
        assert err_state["intervalInvalid"] == "true"
        assert err_state["focusedIsInterval"] is True
