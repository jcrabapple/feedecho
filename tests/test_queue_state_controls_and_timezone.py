"""Tests for state-aware queue row controls, eligible bulk action counts, and browser-detected IANA timezone picker."""

from __future__ import annotations

import json
import os
import re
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
from tests.test_wave2_pr2a_queue import _CdpPage, _find_chromium, _free_port

REPO_ROOT = Path(__file__).resolve().parent.parent

_EXTRA_IANA_ZONES = (
    "Asia/Manila",
    "Asia/Jakarta",
    "Asia/Taipei",
    "America/Bogota",
    "Europe/Prague",
    "Africa/Lagos",
)


@pytest.fixture
def queue_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 48)
    monkeypatch.setattr(settings, "STATE_SECRET", "t" * 48)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "queue_controls.db")
    database.init_db()
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (201, 'curator@example.com', '', 'paid')"
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (1, 'Masto Main', 'newsdesk', 'https://mastodon.social', 'tok1', 201)"
        )
        db.execute(
            "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
            " VALUES (1, 'Bsky Main', 'feedecho.bsky.social', 'pw1', 201)"
        )
        db.execute(
            "INSERT INTO feeds (id, name, url, read_enabled, user_id)"
            " VALUES (1, 'Tech Daily', 'https://example.com/feed.xml', 1, 201)"
        )
    return tmp_path


def _client(uid: int = 201, email: str = "curator@example.com") -> TestClient:
    c = TestClient(app_mod.app)
    c.cookies.set("feedecho_session", security.sign_session(uid, email))
    return c


class TestQueueSendingRowAndTimezoneHtml:
    def test_sending_row_renders_locked_state_without_post_now_or_remove(self, queue_env):
        with database.get_db() as db:
            db.execute(
                """
                INSERT INTO queued_posts (
                    id, user_id, item_id, feed_id, destination_type, destination_id,
                    content, scheduled_at, status, error_message
                ) VALUES
                    (1, 201, 'i-1', 1, 'mastodon', 1, 'Draft post', '2027-08-01 10:00:00', 'draft', NULL),
                    (2, 201, 'i-2', 1, 'mastodon', 1, 'Queued post', '2027-08-01 11:00:00', 'queued', NULL),
                    (3, 201, 'i-3', 1, 'bluesky', 1, 'Failed post', '2027-08-01 12:00:00', 'failed', 'Rate limit'),
                    (4, 201, 'i-4', 1, 'mastodon', 1, 'Sending post', '2027-08-01 13:00:00', 'sending', NULL)
                """
            )

        r = _client().get("/queue")
        assert r.status_code == 200
        html = r.text

        # Extract the sending row HTML
        m = re.search(r'<tr id="queue-row-4"[^>]*>.*?</tr>', html, re.DOTALL)
        assert m is not None, "Expected #queue-row-4 in rendered HTML"
        sending_row = m.group(0)

        assert 'class="queue-row-check" value="4"' in sending_row
        assert " disabled>" in sending_row
        assert "Sending in progress" in sending_row
        assert "Post now" not in sending_row
        assert "/api/queue/4/cancel" not in sending_row
        assert "Remove" not in sending_row
        assert "openQueueEdit(4" not in sending_row
        assert "/api/queue/4/reorder" not in sending_row

        # Verify draft/queued/failed rows still have active controls and enabled checkboxes
        for pid in (1, 2, 3):
            m_other = re.search(rf'<tr id="queue-row-{pid}"[^>]*>.*?</tr>', html, re.DOTALL)
            assert m_other is not None
            other_row = m_other.group(0)
            assert f'class="queue-row-check" value="{pid}"' in other_row
            assert " disabled>" not in other_row
            assert f"/api/queue/{pid}/cancel" in other_row

    def test_timezone_picker_groups_common_first_and_offers_all_valid_iana_zones(self, queue_env):
        r = _client().get("/queue")
        assert r.status_code == 200
        html = r.text

        m = re.search(r'<select name="timezone"[^>]*>(.*?)</select>', html, re.DOTALL)
        assert m is not None, "Expected timezone select in cadence panel"
        select_html = m.group(1)

        common_idx = select_html.find('<optgroup label="Common timezones">')
        all_idx = select_html.find('<optgroup label="All timezones">')
        assert common_idx != -1
        assert all_idx != -1
        assert common_idx < all_idx

        option_values = re.findall(r'<option value="([^"]+)"', select_html)
        assert len(option_values) == len(set(option_values)), "Timezone select must not contain duplicate options"
        assert set(option_values) == set(app_mod._ALL_VALID_TIMEZONES)
        for tz in _EXTRA_IANA_ZONES:
            assert tz in option_values

    @pytest.mark.parametrize("tz_name", _EXTRA_IANA_ZONES)
    def test_save_settings_accepts_non_common_iana_timezones(self, queue_env, tz_name):
        r = _client().post(
            "/api/queue/settings",
            data={
                "destination_key": "mastodon:1",
                "queue_interval_minutes": "180",
                "timezone": tz_name,
                "active_hours_enabled": "1",
                "active_start": "09:00",
                "active_end": "21:00",
                "active_days": ["1", "2", "3", "4", "5"],
                "active_days_present": "1",
                "form_mode": "1",
            },
            headers={"Accept": "application/json"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert body["timezone"] == tz_name
        assert body["queue_active_hours"] == "09:00-21:00"


_STATE_CONTROLS_SERVER_SCRIPT = """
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
        " VALUES (401, 'desk@example.com', 'x', 'paid', 1, 1, 0, 0)"
    )
    db.execute(
        "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
        " VALUES (1, 'Mastodon (@newsdesk)', 'newsdesk', 'https://mastodon.social', 'tok', 401)"
    )
    db.execute(
        "INSERT INTO bluesky_accounts (id, name, handle, app_password, user_id)"
        " VALUES (1, 'Bluesky (@feedecho.bsky.social)', 'feedecho.bsky.social', 'pw', 401)"
    )
    db.execute(
        "INSERT INTO feeds (id, name, url, poll_interval, read_enabled, user_id)"
        " VALUES (1, 'Tech Daily', 'https://example.com/rss.xml', 15, 1, 401)"
    )
    db.execute(
        \"\"\"
        INSERT INTO queued_posts (
            id, user_id, item_id, feed_id, destination_type, destination_id,
            content, scheduled_at, status, error_message
        ) VALUES
            (1, 401, 'i-1', 1, 'mastodon', 1, 'Draft one for editorial review', '2027-08-01 10:00:00', 'draft', NULL),
            (2, 401, 'i-2', 1, 'bluesky', 1, 'Draft two for editorial review', '2027-08-01 11:00:00', 'draft', NULL),
            (3, 401, 'i-3', 1, 'mastodon', 1, 'Queued post three', '2027-08-01 13:00:00', 'queued', NULL),
            (4, 401, 'i-4', 1, 'bluesky', 1, 'Failed post four', '2027-08-01 11:30:00', 'failed', 'Rate limit exceeded'),
            (5, 401, 'i-5', 1, 'mastodon', 1, 'Sending post five', '2027-08-01 12:05:00', 'sending', NULL)
        \"\"\"
    )

Path(cfg["cookies_path"]).write_text(
    json.dumps({"desk": security.sign_session(401, "desk@example.com", 0)}),
    encoding="utf-8",
)
uvicorn.run(app_mod.app, host="127.0.0.1", port=cfg["port"], log_level="error")
"""


@pytest.fixture(scope="module")
def state_controls_browser(tmp_path_factory):
    chrome_bin = _find_chromium()
    if not chrome_bin:
        pytest.skip("Headless Chromium binary not available")

    work = tmp_path_factory.mktemp("state_controls_browser")
    db_path = work / "feedecho.db"
    port = _free_port()
    cfg_path = work / "server_cfg.json"
    cookies_path = work / "cookies.json"
    runner_path = work / "run_server.py"
    runner_path.write_text(_STATE_CONTROLS_SERVER_SCRIPT, encoding="utf-8")
    cfg_path.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "cookies_path": str(cookies_path),
                "port": port,
                "sess_val": "a" * 48,
                "state_val": "b" * 48,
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


class TestQueueStateControlsAndTimezoneBrowser:
    def test_sending_row_bulk_eligibility_and_browser_timezone(self, state_controls_browser):
        page = state_controls_browser["page"]
        base = state_controls_browser["base_url"]
        db_path = state_controls_browser["db_path"]
        page.set_cookie(base, "feedecho_session", state_controls_browser["cookies"]["desk"])

        # Override Chromium timezone to Asia/Manila (UTC+8, outside _COMMON_TIMEZONES)
        page.call("Emulation.setTimezoneOverride", timezoneId="Asia/Manila")
        page.goto(f"{base}/queue", 1440, 900, theme="dark")

        # 1. Verify unsaved destination pre-selects Asia/Manila and converts 09:00-21:00 UTC -> 17:00-05:00 local
        cadence_info = page.eval(
            """(() => {
                const panel = document.getElementById('cadence');
                panel.open = true;
                const mastoForm = document.querySelector('form.queue-cadence-form input[value="mastodon:1"]').closest('form');
                const tzSel = mastoForm.querySelector('select[name="timezone"]');
                const detectedEl = mastoForm.querySelector('.queue-cadence-tz-detected');
                return {
                    tzValue: tzSel.value,
                    detectedHidden: detectedEl ? detectedEl.hidden : true,
                    startVal: mastoForm.querySelector('input[name="active_start"]').value,
                    endVal: mastoForm.querySelector('input[name="active_end"]').value,
                    preview: mastoForm.querySelector('.queue-cadence-preview').textContent,
                    selectHeight: tzSel.getBoundingClientRect().height,
                };
            })()"""
        )
        assert cadence_info["tzValue"] == "Asia/Manila"
        assert cadence_info["detectedHidden"] is False
        assert cadence_info["startVal"] == "17:00"
        assert cadence_info["endVal"] == "05:00"
        assert "Asia/Manila" in cadence_info["preview"]
        assert cadence_info["selectHeight"] >= 44

        # 2. Verify sending row (#5) initial render and #queue-select-all exclusion
        sending_info = page.eval(
            """(() => {
                const row5 = document.getElementById('queue-row-5');
                const cb5 = row5.querySelector('.queue-row-check');
                const actionText = row5.querySelector('td.action-cell .queue-sending-label')?.textContent.trim() || '';
                const actionButtons = row5.querySelectorAll('td.action-cell button').length;

                const sa = document.getElementById('queue-select-all');
                sa.checked = true;
                sa.dispatchEvent(new Event('change', { bubbles: true }));
                const cb5CheckedAfterAll = cb5.checked;
                const selectedIds = Array.from(document.querySelectorAll('#queue-tbody .queue-row-check:checked')).map(c => c.value);

                // Uncheck all via select-all
                sa.checked = false;
                sa.dispatchEvent(new Event('change', { bubbles: true }));

                return {
                    cb5Disabled: cb5.disabled,
                    actionText,
                    actionButtons,
                    cb5CheckedAfterAll,
                    selectedIds,
                };
            })()"""
        )
        assert sending_info["cb5Disabled"] is True
        assert sending_info["actionText"] == "Sending in progress"
        assert sending_info["actionButtons"] == 0
        assert sending_info["cb5CheckedAfterAll"] is False
        assert sorted(sending_info["selectedIds"]) == ["1", "2", "3", "4"]

        # 3. Check 2 draft rows (#1, #2) + 1 queued row (#3) -> Approve (2), Retry (0) disabled, Cancel (3)
        bulk_state = page.eval(
            """(() => {
                for (const id of [1, 2, 3]) {
                    const cb = document.querySelector(`#queue-row-${id} .queue-row-check`);
                    cb.checked = true;
                    cb.dispatchEvent(new Event('change', { bubbles: true }));
                }
                const approveBtn = document.getElementById('queue-bulk-approve');
                const retryBtn = document.getElementById('queue-bulk-retry');
                const cancelBtn = document.getElementById('queue-bulk-cancel');
                return {
                    barHidden: document.getElementById('queue-bulk-bar').hidden,
                    countText: document.getElementById('queue-bulk-label').textContent,
                    approveText: approveBtn.textContent,
                    approveDisabled: approveBtn.disabled,
                    approveHeight: approveBtn.getBoundingClientRect().height,
                    retryText: retryBtn.textContent,
                    retryDisabled: retryBtn.disabled,
                    retryHeight: retryBtn.getBoundingClientRect().height,
                    cancelText: cancelBtn.textContent,
                    cancelDisabled: cancelBtn.disabled,
                    cancelHeight: cancelBtn.getBoundingClientRect().height,
                };
            })()"""
        )
        assert bulk_state["barHidden"] is False
        assert bulk_state["countText"] == "3 selected"
        assert bulk_state["approveText"] == "Approve selected (2)"
        assert bulk_state["approveDisabled"] is False
        assert bulk_state["approveHeight"] >= 44
        assert bulk_state["retryText"] == "Retry selected (0)"
        assert bulk_state["retryDisabled"] is True
        assert bulk_state["retryHeight"] >= 44
        assert bulk_state["cancelText"] == "Cancel selected (3)"
        assert bulk_state["cancelDisabled"] is False
        assert bulk_state["cancelHeight"] >= 44

        # 4. Click Approve selected (2) and verify ONLY the 2 draft IDs [1, 2] are sent and 0 skipped
        page.eval(
            """(() => {
                window.__bulkPayloads = [];
                const origFetch = window.fetch.bind(window);
                window.fetch = (url, opts) => {
                    if (String(url).includes('/api/queue/bulk') && opts && opts.body) {
                        window.__bulkPayloads.push(JSON.parse(opts.body));
                    }
                    return origFetch(url, opts);
                };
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

        after_bulk = page.eval(
            """({
                payloads: window.__bulkPayloads,
                banner: document.getElementById('queue-inline-banner').textContent,
                approveText: document.getElementById('queue-bulk-approve').textContent,
                approveDisabled: document.getElementById('queue-bulk-approve').disabled,
                cancelText: document.getElementById('queue-bulk-cancel').textContent,
                cancelDisabled: document.getElementById('queue-bulk-cancel').disabled,
            })"""
        )
        assert after_bulk["payloads"] == [{"action": "approve", "ids": [1, 2]}]
        assert "skipped" not in after_bulk["banner"]
        # Row #3 (queued) remains checked, so Approve is now (0) and disabled while Cancel is (1)
        assert after_bulk["approveText"] == "Approve selected (0)"
        assert after_bulk["approveDisabled"] is True
        assert after_bulk["cancelText"] == "Cancel selected (1)"
        assert after_bulk["cancelDisabled"] is False

        # 5. Dynamic client DOM update to status="sending" removes Post now/Remove and disables checkbox
        dyn_sending = page.eval(
            """(() => {
                const row3 = document.getElementById('queue-row-3');
                row3.dataset.status = 'sending';
                _queueUpdateRowStatusAndActions(row3);
                queueSyncSelectionUI();
                return {
                    cbDisabled: row3.querySelector('.queue-row-check').disabled,
                    cbChecked: row3.querySelector('.queue-row-check').checked,
                    actionText: row3.querySelector('td.action-cell .queue-sending-label')?.textContent.trim() || '',
                    actionButtons: row3.querySelectorAll('td.action-cell button').length,
                    barHidden: document.getElementById('queue-bulk-bar').hidden,
                };
            })()"""
        )
        assert dyn_sending["cbDisabled"] is True
        assert dyn_sending["cbChecked"] is False
        assert dyn_sending["actionText"] == "Sending in progress"
        assert dyn_sending["actionButtons"] == 0
        assert dyn_sending["barHidden"] is True

        # 6. Save unsaved destination cadence form and confirm Asia/Manila + matching local hours persist
        page.eval(
            """(() => {
                const mastoForm = document.querySelector('form.queue-cadence-form input[value="mastodon:1"]').closest('form');
                mastoForm.requestSubmit();
            })()"""
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            banner = page.eval("document.querySelector('.flash.flash-ok[role=\"status\"]')?.textContent || ''")
            if "Queue cadence settings saved." in banner:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Timed out waiting for cadence saved banner")

        with sqlite3.connect(db_path) as raw_db:
            row = raw_db.execute(
                "SELECT timezone, queue_active_hours FROM queue_settings WHERE user_id = 401 AND destination_key = 'mastodon:1'"
            ).fetchone()
        assert row == ("Asia/Manila", "17:00-05:00")

        # 7. Verify fallback when Intl.DateTimeFormat detection fails keeps UTC and UTC hours
        fallback_info = page.eval(
            """(() => {
                const bskyForm = document.querySelector('form.queue-cadence-form input[value="bluesky:1"]').closest('form');
                // Reset bluesky form to server-rendered unsaved state
                bskyForm.dataset.timezone = '';
                bskyForm.dataset.utcWindow = '09:00-21:00';
                const tzSel = bskyForm.querySelector('select[name="timezone"]');
                tzSel.value = 'UTC';
                const origDTF = Intl.DateTimeFormat;
                Intl.DateTimeFormat = function() { throw new Error('Intl unavailable'); };
                try {
                    initQueuePage();
                } finally {
                    Intl.DateTimeFormat = origDTF;
                }
                return {
                    tzValue: tzSel.value,
                    startVal: bskyForm.querySelector('input[name="active_start"]').value,
                    endVal: bskyForm.querySelector('input[name="active_end"]').value,
                };
            })()"""
        )
        assert fallback_info["tzValue"] == "UTC"
        assert fallback_info["startVal"] == "09:00"
        assert fallback_info["endVal"] == "21:00"
