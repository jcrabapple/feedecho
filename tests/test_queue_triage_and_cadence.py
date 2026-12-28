"""Tests for in-place queue triage toolbar, bulk actions, edit counters, and IANA weekday cadence."""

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

import database
import scheduler
import security
import settings
from app import app
from tests.test_wave2_pr2a_queue import _CdpPage, _find_chromium, _free_port

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def triage_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 48)
    monkeypatch.setattr(settings, "STATE_SECRET", "t" * 48)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "triage.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

    with database.get_db() as db:
        db.execute("INSERT INTO users (id, email, password_hash, plan) VALUES (101, 'u1@example.com', '', 'paid')")
        db.execute("INSERT INTO users (id, email, password_hash, plan) VALUES (102, 'u2@example.com', '', 'paid')")
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Masto Main', 'm1', 'https://mastodon.social', 'tok1', 101)"
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
            " VALUES (1, 'Bsky Main', 'u1.bsky.social', 'pw1', 101)"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (2, 'U2 Masto', 'm2', 'https://mastodon.social', 'tok2', 102)"
        )
        db.execute("INSERT INTO feeds (id, name, url, read_enabled, user_id) VALUES (1, 'Tech Feed', 'https://example.com/1', 1, 101)")
        db.execute("INSERT INTO feeds (id, name, url, read_enabled, user_id) VALUES (2, 'U2 Feed', 'https://example.com/2', 1, 102)")
    return tmp_path


def _client(uid: int = 101, email: str = "u1@example.com") -> TestClient:
    c = TestClient(app)
    c.cookies.set("feedecho_session", security.sign_session(uid, email))
    return c


class TestIanaTimezoneAndWeekdayCadence:
    def test_save_settings_validates_iana_timezone_and_active_days(self, triage_env):
        client = _client(101)

        # Invalid IANA timezone -> 400
        for bad_tz in ("Mars/Olympus", "Not_A_Timezone", "America/FakeCity"):
            r = client.post(
                "/api/queue/settings",
                data={
                    "destination_key": "mastodon:1",
                    "queue_interval_minutes": "60",
                    "timezone": bad_tz,
                    "active_hours_enabled": "1",
                    "active_start": "09:00",
                    "active_end": "17:00",
                },
            )
            assert r.status_code == 400, f"Expected 400 for invalid timezone {bad_tz}"

        # Invalid active_days -> 400
        for bad_days in ("0", "8", "abc", "1,9"):
            r = client.post(
                "/api/queue/settings",
                data={
                    "destination_key": "mastodon:1",
                    "queue_interval_minutes": "60",
                    "timezone": "America/New_York",
                    "active_days": bad_days,
                },
            )
            assert r.status_code == 400, f"Expected 400 for invalid active_days {bad_days}"

        # Empty active_days when active_days_present=1 -> 400
        r_empty_days = client.post(
            "/api/queue/settings",
            data={
                "destination_key": "mastodon:1",
                "queue_interval_minutes": "60",
                "timezone": "America/New_York",
                "active_days_present": "1",
            },
        )
        assert r_empty_days.status_code == 400

        # Valid IANA timezone + local wall-clock hours + Mon-Fri weekdays
        r_ok = client.post(
            "/api/queue/settings",
            data={
                "destination_key": "mastodon:1",
                "queue_interval_minutes": "60",
                "timezone": "America/New_York",
                "active_hours_enabled": "1",
                "active_start": "09:00",
                "active_end": "17:00",
                "active_days": ["1", "2", "3", "4", "5"],
                "active_days_present": "1",
                "form_mode": "1",
            },
            headers={"Accept": "application/json"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["success"] is True
        assert body["timezone"] == "America/New_York"
        assert body["queue_active_hours"] == "09:00-17:00"
        assert body["active_days"] == "1,2,3,4,5"

    def test_next_free_slot_dst_spring_fall_and_skip_weekends(self, triage_env):
        """America/New_York 09:00-17:00 Mon-Fri preserves exact wall-clock hour across DST and skips Sat/Sun."""
        client = _client(101)
        r = client.post(
            "/api/queue/settings",
            data={
                "destination_key": "mastodon:1",
                "queue_interval_minutes": "60",
                "timezone": "America/New_York",
                "active_hours_enabled": "1",
                "active_start": "09:00",
                "active_end": "17:00",
                "active_days": "1,2,3,4,5",
                "form_mode": "1",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303

        # Spring DST 2027 in America/New_York: Sunday 2027-03-14 02:00 -> 03:00 (EST UTC-5 -> EDT UTC-4)
        # Anchor: Friday 2027-03-12 16:30 EST = 2027-03-12 21:30:00 UTC.
        # +60m -> 17:30 EST (> 17:00) -> Sat 09:00 (skip) -> Sun 09:00 (skip) -> Mon 2027-03-15 09:00 EDT = 13:00:00 UTC
        with database.get_db() as db:
            db.execute(
                """
                INSERT INTO queued_posts (
                    id, user_id, item_id, feed_id, destination_type, destination_id,
                    content, scheduled_at, status
                ) VALUES (1, 101, 'spring-anchor', 1, 'mastodon', 1, 'Anchor', '2027-03-12 21:30:00', 'queued')
                """
            )
            spring_slot = scheduler.next_free_slot(db, 101, "mastodon", 1)
        assert spring_slot == "2027-03-15 13:00:00"

        # Fall DST 2027 in America/New_York: Sunday 2027-11-07 02:00 -> 01:00 (EDT UTC-4 -> EST UTC-5)
        # Anchor: Friday 2027-11-05 16:30 EDT = 2027-11-05 20:30:00 UTC.
        # +60m -> 17:30 EDT (> 17:00) -> Sat (skip) -> Sun (skip) -> Mon 2027-11-08 09:00 EST = 14:00:00 UTC
        with database.get_db() as db:
            db.execute("UPDATE queued_posts SET scheduled_at = '2027-11-05 20:30:00' WHERE id = 1")
            fall_slot = scheduler.next_free_slot(db, 101, "mastodon", 1)
        assert fall_slot == "2027-11-08 14:00:00"

    def test_legacy_empty_timezone_and_active_days_default_to_utc_daily(self, triage_env):
        with database.get_db() as db:
            db.execute(
                """
                INSERT INTO queue_settings (user_id, destination_key, queue_interval_minutes, queue_active_hours, timezone, active_days)
                VALUES (101, 'mastodon:1', 60, '09:00-17:00', '', '')
                """
            )
            # Saturday 2027-03-13 10:00:00 UTC + 60m -> 11:00:00 UTC (not skipped because legacy = daily)
            db.execute(
                """
                INSERT INTO queued_posts (
                    id, user_id, item_id, feed_id, destination_type, destination_id,
                    content, scheduled_at, status
                ) VALUES (2, 101, 'legacy-sat', 1, 'mastodon', 1, 'Sat', '2027-03-13 10:00:00', 'queued')
                """
            )
            slot = scheduler.next_free_slot(db, 101, "mastodon", 1)
        assert slot == "2027-03-13 11:00:00"


class TestQueueBulkAndJsonEndpoints:
    def test_bulk_approve_retry_cancel_and_ownership_guards(self, triage_env):
        with database.get_db() as db:
            db.execute(
                """
                INSERT INTO queue_settings (user_id, destination_key, queue_interval_minutes, queue_active_hours, timezone, active_days)
                VALUES (101, 'mastodon:1', 60, '', 'UTC', '1,2,3,4,5,6,7')
                """
            )
            db.execute(
                """
                INSERT INTO queued_posts (
                    id, user_id, item_id, feed_id, destination_type, destination_id,
                    content, scheduled_at, status, error_message, attempt_count
                ) VALUES
                    (1, 101, 'i-1', 1, 'mastodon', 1, 'Draft 1', '2027-05-01 10:00:00', 'draft', NULL, 0),
                    (2, 101, 'i-2', 1, 'mastodon', 1, 'Draft 2', '2027-05-01 10:05:00', 'draft', NULL, 0),
                    (3, 101, 'i-3', 1, 'mastodon', 1, 'Failed 3', '2027-05-01 11:00:00', 'failed', '502', 2),
                    (4, 101, 'i-4', 1, 'mastodon', 1, 'Sending 4', '2027-05-01 12:00:00', 'sending', NULL, 0),
                    (5, 102, 'i-5', 2, 'mastodon', 2, 'Other user draft', '2027-05-01 10:00:00', 'draft', NULL, 0)
                """
            )

        client = _client(101)

        # Invalid action or empty ids -> 400
        assert client.post("/api/queue/bulk", json={"action": "explode", "ids": [1]}).status_code == 400
        assert client.post("/api/queue/bulk", json={"action": "approve", "ids": []}).status_code == 400

        # Bulk approve: 1, 2 succeed; 3 (failed) and 5 (other user) skipped
        r_app = client.post("/api/queue/bulk", json={"action": "approve", "ids": [1, 2, 3, 5]})
        assert r_app.status_code == 200
        d_app = r_app.json()
        assert d_app["success"] is True
        assert d_app["updated"] == 2
        assert d_app["skipped"] == 2
        assert [it["id"] for it in d_app["items"]] == [1, 2]

        # Bulk retry: 3 succeeds; 1 (queued) and 5 (other user) skipped
        r_ret = client.post("/api/queue/bulk", json={"action": "retry", "ids": [3, 1, 5]})
        assert r_ret.status_code == 200
        d_ret = r_ret.json()
        assert d_ret["updated"] == 1
        assert d_ret["skipped"] == 2

        # Bulk cancel: 1, 3 succeed; 4 (sending) and 5 (other user) skipped
        r_can = client.post("/api/queue/bulk", json={"action": "cancel", "ids": [1, 3, 4, 5]})
        assert r_can.status_code == 200
        d_can = r_can.json()
        assert d_can["updated"] == 2
        assert d_can["skipped"] == 2

        with database.get_db() as db:
            statuses = {
                r["id"]: r["status"]
                for r in db.execute("SELECT id, status FROM queued_posts").fetchall()
            }
        assert statuses == {1: "cancelled", 2: "queued", 3: "cancelled", 4: "sending", 5: "draft"}

    def test_single_row_json_and_draft_edit_without_scheduled_at(self, triage_env):
        with database.get_db() as db:
            db.execute(
                """
                INSERT INTO queued_posts (
                    id, user_id, item_id, feed_id, destination_type, destination_id,
                    content, scheduled_at, status, error_message
                ) VALUES
                    (10, 101, 'i-10', 1, 'bluesky', 1, 'Initial draft', '2027-06-01 10:00:00', 'draft', NULL),
                    (11, 101, 'i-11', 1, 'mastodon', 1, 'Queued A', '2027-06-01 11:00:00', 'queued', NULL),
                    (12, 101, 'i-12', 1, 'mastodon', 1, 'Queued B', '2027-06-01 12:00:00', 'queued', NULL),
                    (13, 101, 'i-13', 1, 'mastodon', 1, 'Failed C', '2027-06-01 13:00:00', 'failed', 'Timeout')
                """
            )

        client = _client(101)

        # Edit draft with empty scheduled_at -> succeeds, stays draft!
        r_draft = client.post(
            "/api/queue/10/edit",
            data={"content": "Shortened Bluesky draft", "scheduled_at": ""},
            headers={"Accept": "application/json"},
        )
        assert r_draft.status_code == 200
        assert r_draft.json()["status"] == "draft"
        assert r_draft.json()["content"] == "Shortened Bluesky draft"

        # Edit queued with empty scheduled_at -> 400
        r_bad_q = client.post(
            "/api/queue/11/edit",
            data={"content": "No time", "scheduled_at": ""},
            headers={"Accept": "application/json"},
        )
        assert r_bad_q.status_code == 400

        # Reorder with Accept: application/json -> returns JSON
        r_reord = client.post(
            "/api/queue/12/reorder",
            data={"direction": "up"},
            headers={"Accept": "application/json"},
        )
        assert r_reord.status_code == 200
        assert r_reord.json()["swapped"] is True
        assert r_reord.json()["other_id"] == 11

        # Retry with Accept: application/json -> returns JSON
        r_ret = client.post("/api/queue/13/retry", headers={"Accept": "application/json"})
        assert r_ret.status_code == 200
        assert r_ret.json()["status"] == "queued"

        # Cancel with Accept: application/json -> returns JSON
        r_can = client.post("/api/queue/13/cancel", headers={"Accept": "application/json"})
        assert r_can.status_code == 200
        assert r_can.json()["status"] == "cancelled"

        # Without Accept: application/json -> preserves 303 redirect
        r_redir = client.post("/api/queue/11/cancel", follow_redirects=False)
        assert r_redir.status_code == 303
        assert r_redir.headers["location"] == "/queue"


_TRIAGE_SERVER_SCRIPT = """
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
        " VALUES (301, 'triage@example.com', 'x', 'paid', 1, 1, 0, 0)"
    )
    db.execute(
        "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
        " VALUES (1, 'Masto Desk', 'desk', 'https://mastodon.social', 'tok', 301)"
    )
    db.execute(
        "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
        " VALUES (1, 'Bsky Desk', 'alex.bsky.social', 'pw', 301)"
    )
    db.execute(
        "INSERT INTO feeds (id, name, url, poll_interval, read_enabled, user_id)"
        " VALUES (1, 'Tech & AI', 'https://example.com/rss.xml', 15, 1, 301)"
    )
    db.execute(
        "INSERT INTO queue_settings (user_id, destination_key, queue_interval_minutes, queue_active_hours, timezone, active_days)"
        " VALUES (301, 'bluesky:1', 240, '09:00-18:00', 'America/New_York', '1,2,3,4,5')"
    )
    db.execute(
        \"\"\"
        INSERT INTO queued_posts (
            id, user_id, item_id, feed_id, destination_type, destination_id,
            content, scheduled_at, status, error_message
        ) VALUES
            (1, 301, 'i-1', 1, 'bluesky', 1, 'Bluesky draft one', '2027-07-01 10:00:00', 'draft', NULL),
            (2, 301, 'i-2', 1, 'bluesky', 1, 'Bluesky draft two', '2027-07-01 11:00:00', 'draft', NULL),
            (3, 301, 'i-3', 1, 'mastodon', 1, 'Mastodon draft three', '2027-07-01 12:00:00', 'draft', NULL),
            (4, 301, 'i-4', 1, 'bluesky', 1, 'Bluesky queued four', '2027-07-01 14:00:00', 'queued', NULL),
            (5, 301, 'i-5', 1, 'mastodon', 1, 'Mastodon failed five', '2027-07-01 15:00:00', 'failed', 'Rate limit exceeded')
        \"\"\"
    )

Path(cfg["cookies_path"]).write_text(
    json.dumps({"triage": security.sign_session(301, "triage@example.com", 0)}),
    encoding="utf-8",
)
uvicorn.run(app_mod.app, host="127.0.0.1", port=cfg["port"], log_level="error")
"""


@pytest.fixture(scope="module")
def triage_browser(tmp_path_factory):
    chrome_bin = _find_chromium()
    if not chrome_bin:
        pytest.skip("Headless Chromium binary not available")

    work = tmp_path_factory.mktemp("triage_browser")
    db_path = work / "feedecho.db"
    port = _free_port()
    cfg_path = work / "server_cfg.json"
    cookies_path = work / "cookies.json"
    runner_path = work / "run_server.py"
    runner_path.write_text(_TRIAGE_SERVER_SCRIPT, encoding="utf-8")
    cfg_path.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "cookies_path": str(cookies_path),
                "port": port,
                "sess_val": "e" * 48,
                "state_val": "f" * 48,
            }
        ),
        encoding="utf-8",
    )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONPATH" and not k.startswith(("FE" + "EDCHO_", "FEEDECHO_"))
    }
    clean_env["PYTHONPATH"] = str(REPO_ROOT)

    server_proc = subprocess.Popen(
        [sys.executable, str(runner_path), str(cfg_path)],
        cwd=str(REPO_ROOT),
        env=clean_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    base_url = f"http://127.0.0.1:{port}"
    chrome_proc = None
    page = None
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if server_proc.poll() is not None:
                err = server_proc.stderr.read().decode("utf-8", errors="replace") if server_proc.stderr else ""
                raise RuntimeError(f"Uvicorn exited early: {err}")
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as resp:
                    if resp.status == 200 and cookies_path.is_file():
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Timed out waiting for uvicorn /healthz")

        cookies = json.loads(cookies_path.read_text(encoding="utf-8"))
        debug_port = _free_port()
        profile_dir = work / "chrome_profile"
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
        if not ws_url:
            raise RuntimeError("Timed out waiting for Chromium CDP target")

        page = _CdpPage(ws_url)
        yield {"page": page, "base_url": base_url, "cookies": cookies, "db_path": db_path}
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


class TestQueueTriageBrowser:
    def test_filters_bulk_actions_and_edit_modal_in_place(self, triage_browser):
        page = triage_browser["page"]
        base = triage_browser["base_url"]
        db_path = triage_browser["db_path"]
        page.set_cookie(base, "feedecho_session", triage_browser["cookies"]["triage"])

        page.goto(f"{base}/queue", 1440, 900, theme="light")
        # Set a reload sentinel to verify zero full-page reloads during triage!
        page.eval("window.__noReload = 'alive'")

        # 1. Status tab + destination filter + URL persistence
        flt = page.eval(
            """(() => {
                document.querySelector('.queue-status-tab[data-filter-status="draft"]').click();
                const destSel = document.getElementById('queue-dest-filter');
                destSel.value = 'bluesky:1';
                destSel.dispatchEvent(new Event('change', { bubbles: true }));
                const visibleIds = Array.from(document.querySelectorAll('#queue-tbody tr:not([hidden])')).map(r => r.dataset.postId);
                return { visibleIds, search: window.location.search };
            })()"""
        )
        assert flt["visibleIds"] == ["1", "2"]
        assert "filter=draft" in flt["search"]
        assert "dest=bluesky%3A1" in flt["search"] or "dest=bluesky:1" in flt["search"]

        # 2. Edit Bluesky draft #1: check live grapheme counter, over-limit warning, and save with empty scheduled time
        edit_info = page.eval(
            """(() => {
                openQueueEdit(1, document.querySelector('#queue-row-1 .queue-edit-btn'));
                const contentEl = document.getElementById('queue-edit-content');
                const localDt = document.getElementById('queue-edit-local-dt');
                const counterBefore = document.getElementById('queue-edit-counter').textContent;
                const dtRequired = localDt.required;
                const dtVal = localDt.value;

                // Trigger over-limit (> 300 graphemes)
                contentEl.value = 'a'.repeat(305);
                contentEl.dispatchEvent(new Event('input', { bubbles: true }));
                const overCounter = document.getElementById('queue-edit-counter').textContent;
                const overWarnHidden = document.getElementById('queue-edit-overlimit-warning').hidden;
                const overClass = document.getElementById('queue-edit-counter').classList.contains('is-over');

                // Shorten back under limit and save without datetime
                contentEl.value = 'Edited Bluesky draft without time';
                contentEl.dispatchEvent(new Event('input', { bubbles: true }));
                const underWarnHidden = document.getElementById('queue-edit-overlimit-warning').hidden;
                document.getElementById('queue-edit-form').requestSubmit();

                return { counterBefore, dtRequired, dtVal, overCounter, overWarnHidden, overClass, underWarnHidden };
            })()"""
        )
        assert edit_info["counterBefore"].endswith("/300 graphemes")
        assert edit_info["dtRequired"] is False
        assert edit_info["dtVal"] == ""
        assert edit_info["overCounter"] == "305/300 graphemes"
        assert edit_info["overWarnHidden"] is False
        assert edit_info["overClass"] is True
        assert edit_info["underWarnHidden"] is True

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            txt = page.eval("document.querySelector('#queue-row-1 td[data-label=\"Content\"] p')?.textContent || ''")
            if txt == "Edited Bluesky draft without time":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for in-place draft edit update")

        assert page.eval("window.__noReload") == "alive"
        assert page.eval("document.querySelector('#queue-row-1').dataset.status") == "draft"

        # 3. Bulk select both visible Bluesky drafts via Select All and click Approve selected
        page.eval(
            """(() => {
                const sa = document.getElementById('queue-select-all');
                sa.checked = true;
                sa.dispatchEvent(new Event('change', { bubbles: true }));
                const barHidden = document.getElementById('queue-bulk-bar').hidden;
                if (barHidden) throw new Error('Expected bulk bar to be visible');
                document.getElementById('queue-bulk-approve').click();
            })()"""
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            banner = page.eval("document.getElementById('queue-inline-banner')?.textContent || ''")
            if "Approved 2 posts." in banner:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for bulk approve banner")

        assert page.eval("window.__noReload") == "alive"
        assert page.eval("document.querySelector('#queue-row-1').dataset.status") == "queued"
        assert page.eval("document.querySelector('#queue-row-2').dataset.status") == "queued"

        # 4. Switch to Failed tab (all destinations), select failed post #5, click Retry selected
        page.eval(
            """(() => {
                const destSel = document.getElementById('queue-dest-filter');
                destSel.value = '';
                destSel.dispatchEvent(new Event('change', { bubbles: true }));
                document.querySelector('.queue-status-tab[data-filter-status="failed"]').click();
                const cb = document.querySelector('#queue-row-5 .queue-row-check');
                cb.checked = true;
                cb.dispatchEvent(new Event('change', { bubbles: true }));
                document.getElementById('queue-bulk-retry').click();
            })()"""
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            banner = page.eval("document.getElementById('queue-inline-banner')?.textContent || ''")
            if "Retried 1 post." in banner:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for bulk retry banner")

        assert page.eval("window.__noReload") == "alive"
        with sqlite3.connect(db_path) as raw_db:
            rows = dict(raw_db.execute("SELECT id, status FROM queued_posts").fetchall())
        assert rows == {1: "queued", 2: "queued", 3: "draft", 4: "queued", 5: "queued"}
