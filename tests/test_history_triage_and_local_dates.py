"""Tests for Post History triage alignment: Dashboard warning link, state-aware bulk guards, and local-timezone date filters."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
from database import get_db, init_db
from tests._browser_helpers import (
    launch_chromium,
    stop_chromium,
    stop_process,
    wait_for_cdp_page,
)
from tests.test_wave2_pr2a_queue import _CdpPage, _find_chromium, _free_port

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "history_triage.db"
        monkeypatch.setattr(database, "DB_PATH", db_path)
        init_db()

        import app as app_module

        monkeypatch.setattr(app_module.settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(app_module.settings, "MULTI", False)
        client = TestClient(app_module.app)
        yield client, app_module


def _seed_base(user_id: int = 1):
    with get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, name, url, user_id) VALUES (?, ?, ?, ?)",
            (1, "Engineering Blog", "https://example.com/eng.xml", user_id),
        )
        db.execute(
            "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (1, "Mastodon", "news", "https://mastodon.social", "tok", user_id),
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (1, 1, "mastodon", 1, "{{ title }}", user_id),
        )


def _extract_href_by_attr(body: str, attr: str) -> str:
    m = re.search(rf'<a[^>]*href="([^"]+)"[^>]*{attr}="[^"]+"', body)
    return html_lib.unescape(m.group(1)) if m else ""


class TestDashboardWarningBannerAndCheckboxes:
    def test_dashboard_warning_banner_links_to_failed_all_and_shows_gave_up_rows(self, env):
        client, _ = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, posted_at)"
                " VALUES (1, 1, 'f-1', 'Failed Delivery', 'failed', 2, 'HTTP 429', '2026-12-30 22:14:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, posted_at)"
                " VALUES (2, 1, 'g-1', 'Gave Up Delivery', 'gave_up', 5, 'Auth token expired', '2026-12-30 21:05:00')"
            )

        dash = client.get("/")
        assert dash.status_code == 200
        # Warning banner must point to status=failed_all, never status=failed
        assert 'href="/history?status=failed"' not in dash.text
        assert dash.text.count('href="/history?status=failed_all"') >= 2

        hist = client.get("/history?status=failed_all")
        assert hist.status_code == 200
        assert "Failed Delivery" in hist.text
        assert "Gave Up Delivery" in hist.text

    def test_non_actionable_statuses_render_disabled_checkboxes(self, env):
        client, _ = env
        _seed_base()
        rows = [
            (1, "failed", "Failed Row"),
            (2, "gave_up", "Gave Up Row"),
            (3, "success", "Success Row"),
            (4, "filtered", "Filtered Row"),
            (5, "queued", "Queued Row"),
            (6, "draft", "Draft Row"),
            (7, "pending", "Pending Row"),
        ]
        with get_db() as db:
            for pid, status, title in rows:
                db.execute(
                    "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                    " VALUES (?, 1, ?, ?, ?, '2026-12-30 12:00:00')",
                    (pid, f"it-{pid}", title, status),
                )

        resp = client.get("/history")
        assert resp.status_code == 200
        html = resp.text

        for pid, status, _ in rows:
            m = re.search(rf'<tr id="history-row-{pid}"[^>]*>.*?</tr>', html, re.DOTALL)
            assert m is not None, f"Missing row {pid}"
            row_html = m.group(0)
            cb_m = re.search(r'<input[^>]*class="history-row-check"[^>]*>', row_html)
            assert cb_m is not None
            cb_tag = cb_m.group(0)
            if status in ("failed", "gave_up"):
                assert " disabled" not in cb_tag, f"Expected enabled checkbox for {status}"
            else:
                assert " disabled" in cb_tag, f"Expected disabled checkbox for {status}"


class TestHistoryLocalDateFiltering:
    def test_iana_timezone_converts_local_dates_to_utc_bounds(self, env):
        client, _ = env
        _seed_base()
        # In America/Los_Angeles (UTC-8 in December):
        # 2026-12-30 00:00:00 PST == 2026-12-30 08:00:00 UTC
        # 2026-12-31 00:00:00 PST == 2026-12-31 08:00:00 UTC
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 1, 'i-1', 'Late Dec 29 PST', 'success', '2026-12-30 07:59:59')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (2, 1, 'i-2', 'Midnight Dec 30 PST', 'success', '2026-12-30 08:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (3, 1, 'i-3', 'Late Dec 30 PST', 'success', '2026-12-31 07:59:59')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (4, 1, 'i-4', 'Midnight Dec 31 PST', 'success', '2026-12-31 08:00:00')"
            )

        resp = client.get(
            "/history",
            params={
                "date_from": "2026-12-30",
                "date_to": "2026-12-30",
                "tz": "America/Los_Angeles",
            },
        )
        assert resp.status_code == 200
        assert "Late Dec 29 PST" not in resp.text
        assert "Midnight Dec 30 PST" in resp.text
        assert "Late Dec 30 PST" in resp.text
        assert "Midnight Dec 31 PST" not in resp.text
        assert "Showing 1–2 of 2 matching items" in resp.text

    def test_positive_utc_offset_iana_timezone(self, env):
        client, _ = env
        _seed_base()
        # In Asia/Tokyo (UTC+9):
        # 2026-12-30 00:00:00 JST == 2026-12-29 15:00:00 UTC
        # 2026-12-31 00:00:00 JST == 2026-12-30 15:00:00 UTC
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 1, 'j-1', 'Before JST Day', 'success', '2026-12-29 14:59:59')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (2, 1, 'j-2', 'Start JST Day', 'success', '2026-12-29 15:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (3, 1, 'j-3', 'End JST Day', 'success', '2026-12-30 14:59:59')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (4, 1, 'j-4', 'Next JST Day', 'success', '2026-12-30 15:00:00')"
            )

        resp = client.get(
            "/history",
            params={"date_from": "2026-12-30", "date_to": "2026-12-30", "tz": "Asia/Tokyo"},
        )
        assert resp.status_code == 200
        assert "Before JST Day" not in resp.text
        assert "Start JST Day" in resp.text
        assert "End JST Day" in resp.text
        assert "Next JST Day" not in resp.text

    def test_tz_offset_fallback_and_pagination_preservation(self, env):
        client, _ = env
        _seed_base()
        # 52 rows within 2026-12-30 PST (08:00:00 UTC to next day 07:59:59 UTC)
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'early', 'Dec 29 Late PST', 'success', '2026-12-30 07:30:00')"
            )
            for i in range(1, 53):
                hour = 8 + (i // 10)
                minute = i % 60
                db.execute(
                    "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                    " VALUES (1, ?, ?, 'success', ?)",
                    (f"pst-{i}", f"PST Post {i}", f"2026-12-30 {hour:02d}:{minute:02d}:00"),
                )
            db.execute(
                "INSERT INTO posted_items (echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 'late-pst', 'Dec 30 Evening PST', 'success', '2026-12-31 05:00:00')"
            )

        # Test IANA tz preservation across Next and Previous pagination links
        r1 = client.get(
            "/history",
            params={"date_from": "2026-12-30", "date_to": "2026-12-30", "tz": "America/Los_Angeles"},
        )
        assert r1.status_code == 200
        assert "Showing 1–50 of 53 matching items" in r1.text
        assert "Dec 30 Evening PST" in r1.text
        assert "Dec 29 Late PST" not in r1.text

        next_url = _extract_href_by_attr(r1.text, "data-next-cursor")
        assert "tz=America%2FLos_Angeles" in next_url
        r2 = client.get(next_url)
        assert r2.status_code == 200
        assert "Showing 51–53 of 53 matching items" in r2.text
        prev_url = _extract_href_by_attr(r2.text, "data-prev-cursor")
        assert "tz=America%2FLos_Angeles" in prev_url

        # Test numeric tz_offset=480 (UTC-8) fallback and pagination preservation
        r_off1 = client.get(
            "/history",
            params={"date_from": "2026-12-30", "date_to": "2026-12-30", "tz_offset": "480"},
        )
        assert r_off1.status_code == 200
        assert "Showing 1–50 of 53 matching items" in r_off1.text
        next_off = _extract_href_by_attr(r_off1.text, "data-next-cursor")
        assert "tz_offset=480" in next_off
        r_off2 = client.get(next_off)
        assert r_off2.status_code == 200
        assert "Showing 51–53 of 53 matching items" in r_off2.text
        prev_off = _extract_href_by_attr(r_off2.text, "data-prev-cursor")
        assert "tz_offset=480" in prev_off

    @pytest.mark.parametrize(
        "params",
        [
            {"date_from": "2026-12-30", "date_to": "2026-12-30", "tz": "Mars/Olympus_Mons"},
            {"date_from": "2026-12-30", "date_to": "2026-12-30", "tz_offset": "notanint"},
            {"date_from": "2026-12-30", "date_to": "2026-12-30", "tz_offset": "9999"},
            {"date_from": "2026-12-30", "date_to": "2026-12-30"},
        ],
    )
    def test_missing_or_invalid_tz_falls_back_to_utc(self, env, params):
        client, _ = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 1, 'u-1', 'UTC Dec 30 Early', 'success', '2026-12-30 01:00:00')"
            )
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (2, 1, 'u-2', 'UTC Dec 31 Early', 'success', '2026-12-31 01:00:00')"
            )

        resp = client.get("/history", params=params)
        assert resp.status_code == 200
        assert "UTC Dec 30 Early" in resp.text
        assert "UTC Dec 31 Early" not in resp.text

    def test_tz_param_alone_does_not_mark_page_as_filtered(self, env):
        client, _ = env
        _seed_base()
        with get_db() as db:
            db.execute(
                "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
                " VALUES (1, 1, 'a-1', 'Regular Item', 'success', '2026-12-30 12:00:00')"
            )

        resp = client.get("/history?tz=America/Los_Angeles")
        assert resp.status_code == 200
        assert 'class="filter-clear"' not in resp.text


_HISTORY_BROWSER_SERVER_SCRIPT = """
import json, os, sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
os.environ["FEEDECHO_MODE"] = "single"
os.environ["FEEDECHO_ALLOW_INSECURE"] = "1"
os.environ["FEEDECHO_DB_PATH"] = cfg["db_path"]

import database, app as app_mod
import uvicorn

app_mod.start_scheduler = lambda: None
app_mod.stop_scheduler = lambda: None
app_mod.check_feed = lambda fid: None

database.init_db()
with database.get_db() as db:
    db.execute(
        "INSERT INTO feeds (id, name, url, user_id) VALUES (1, 'Engineering Blog', 'https://example.com/eng.xml', 1)"
    )
    db.execute(
        "INSERT INTO feeds (id, name, url, user_id) VALUES (2, 'Product Updates', 'https://example.com/prod.xml', 1)"
    )
    db.execute(
        "INSERT INTO accounts (id, name, username, instance, access_token, user_id)"
        " VALUES (1, '@news@mastodon.social', 'news', 'https://mastodon.social', 'tok', 1)"
    )
    db.execute(
        "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
        " VALUES (1, 1, 'mastodon', 1, '{{ title }}', 1)"
    )
    db.execute(
        "INSERT INTO echoes (id, feed_id, destination_type, destination_id, template, user_id)"
        " VALUES (2, 2, 'mastodon', 1, '{{ title }}', 1)"
    )
    # Row 1: Failed on Dec 30 2026 2:14 PM PST (22:14:00 UTC)
    db.execute(
        "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, posted_at)"
        " VALUES (1, 1, 'i-1', 'Release v2.4 notes', 'failed', 3, 'HTTP 429 rate limited', '2026-12-30 22:14:00')"
    )
    # Row 2: Gave up on Dec 30 2026 1:05 PM PST (21:05:00 UTC)
    db.execute(
        "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, attempt_count, error_message, posted_at)"
        " VALUES (2, 1, 'i-2', 'Holiday schedule update', 'gave_up', 5, 'Auth token expired', '2026-12-30 21:05:00')"
    )
    # Row 3: Success on Dec 30 2026 11:40 AM PST (19:40:00 UTC)
    db.execute(
        "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
        " VALUES (3, 2, 'i-3', 'Weekly digest #48', 'success', '2026-12-30 19:40:00')"
    )
    # Row 4: Filtered on Dec 29 2026 9:20 PM PST (2026-12-30 05:20:00 UTC)
    db.execute(
        "INSERT INTO posted_items (id, echo_id, item_id, item_title, status, posted_at)"
        " VALUES (4, 2, 'i-4', 'Draft changelog', 'filtered', '2026-12-30 05:20:00')"
    )

uvicorn.run(app_mod.app, host="127.0.0.1", port=cfg["port"], log_level="error")
"""


@pytest.fixture(scope="module")
def history_browser(tmp_path_factory):
    chrome_bin = _find_chromium()
    if not chrome_bin:
        pytest.skip("Headless Chromium binary not available")

    work = tmp_path_factory.mktemp("history_triage_browser")
    db_path = work / "feedecho.db"
    port = _free_port()
    cfg_path = work / "server_cfg.json"
    runner_path = work / "run_server.py"
    runner_path.write_text(_HISTORY_BROWSER_SERVER_SCRIPT, encoding="utf-8")
    cfg_path.write_text(json.dumps({"db_path": str(db_path), "port": port}), encoding="utf-8")

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONPATH" and not k.startswith(("FEEDECHO_", "FEEDCHO_"))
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
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Timed out waiting for uvicorn /healthz")

        debug_port = _free_port()
        chrome_proc, stderr_log = launch_chromium(chrome_bin, debug_port, work)
        ws_url = wait_for_cdp_page(debug_port, chrome_proc, stderr_log)
        page = _CdpPage(ws_url)
        yield {"page": page, "base_url": base_url, "db_path": db_path}
    finally:
        stop_chromium(chrome_proc, page)
        stop_process(server_proc)


class TestHistoryTriageBrowser:
    def test_state_aware_bulk_guards_local_dates_and_zero_update_warning(self, history_browser):
        page = history_browser["page"]
        base = history_browser["base_url"]
        db_path = history_browser["db_path"]

        page.call("Emulation.setTimezoneOverride", timezoneId="America/Los_Angeles")
        page.goto(f"{base}/history", 1280, 900, theme="light")

        # 1. Verify hidden timezone input and local timezone caption
        tz_state = page.eval(
            """(() => ({
                tzVal: document.getElementById('history-tz').value,
                tzOffsetDisabled: document.getElementById('history-tz-offset').disabled,
                caption: document.getElementById('history-tz-caption').textContent.trim(),
            }))()"""
        )
        assert tz_state["tzVal"] == "America/Los_Angeles"
        assert tz_state["tzOffsetDisabled"] is True
        assert tz_state["caption"].startswith("Local time (")

        # 2. Verify Select All only checks enabled rows (1=failed, 2=gave_up) and skips 3=success, 4=filtered
        sel_state = page.eval(
            """(() => {
                const sa = document.getElementById('history-select-all');
                sa.click();
                return {
                    checkedIds: Array.from(document.querySelectorAll('.history-row-check:checked')).map(c => c.value),
                    disabledIds: Array.from(document.querySelectorAll('.history-row-check:disabled')).map(c => c.value),
                    retryText: document.getElementById('history-bulk-retry').textContent.trim(),
                    retryDisabled: document.getElementById('history-bulk-retry').disabled,
                    giveUpText: document.getElementById('history-bulk-give-up').textContent.trim(),
                    giveUpDisabled: document.getElementById('history-bulk-give-up').disabled,
                    bulkBarHidden: document.getElementById('history-bulk-bar').hidden,
                };
            })()"""
        )
        assert sel_state["checkedIds"] == ["1", "2"]
        assert sel_state["disabledIds"] == ["3", "4"]
        assert sel_state["retryText"] == "Retry selected (2)"
        assert sel_state["retryDisabled"] is False
        assert sel_state["giveUpText"] == "Give up selected (1)"
        assert sel_state["giveUpDisabled"] is False
        assert sel_state["bulkBarHidden"] is False

        # 3. Uncheck failed row (1) leaving only gave_up row (2): Give up selected (0) disabled, no modal opens
        gave_up_only = page.eval(
            """(() => {
                const cb1 = document.querySelector('#history-row-1 .history-row-check');
                cb1.click();
                window.__confirmCalled = false;
                const origConfirm = window.feConfirm;
                window.feConfirm = async (...args) => { window.__confirmCalled = true; return origConfirm(...args); };
                historyRunBulkAction('give_up');
                window.feConfirm = origConfirm;
                return {
                    retryText: document.getElementById('history-bulk-retry').textContent.trim(),
                    retryDisabled: document.getElementById('history-bulk-retry').disabled,
                    giveUpText: document.getElementById('history-bulk-give-up').textContent.trim(),
                    giveUpDisabled: document.getElementById('history-bulk-give-up').disabled,
                    confirmCalled: window.__confirmCalled,
                };
            })()"""
        )
        assert gave_up_only["retryText"] == "Retry selected (1)"
        assert gave_up_only["retryDisabled"] is False
        assert gave_up_only["giveUpText"] == "Give up selected (0)"
        assert gave_up_only["giveUpDisabled"] is True
        assert gave_up_only["confirmCalled"] is False

        # 4. Simulate concurrent status change on DB so /api/history/bulk returns updated: 0 -> flash-warn
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE posted_items SET status = 'success' WHERE id = 2")
            conn.commit()

        page.eval("document.getElementById('history-bulk-retry').click()")
        deadline = time.monotonic() + 5.0
        banner_state = None
        while time.monotonic() < deadline:
            banner_state = page.eval(
                """(() => {
                    const b = document.getElementById('history-retry-banner');
                    return {
                        hidden: b.hidden,
                        text: b.textContent.trim(),
                        hasWarn: b.classList.contains('flash-warn'),
                        hasOk: b.classList.contains('flash-ok'),
                        hasError: b.classList.contains('flash-error'),
                    };
                })()"""
            )
            if not banner_state["hidden"]:
                break
            time.sleep(0.05)

        assert banner_state is not None and banner_state["hidden"] is False
        assert banner_state["hasWarn"] is True
        assert banner_state["hasOk"] is False
        assert banner_state["hasError"] is False
        assert "1 skipped" in banner_state["text"]

        # 5. Filter by local date 2026-12-29 in PST: Row 4 (2026-12-30 05:20:00 UTC == Dec 29 9:20 PM PST) matches!
        page.goto(f"{base}/history?date_from=2026-12-29&date_to=2026-12-29&tz=America/Los_Angeles", 1280, 900, theme="light")
        dec29_state = page.eval(
            """(() => ({
                rowIds: Array.from(document.querySelectorAll('#history-tbody tr')).map(r => r.dataset.postId),
                selectAllDisabled: document.getElementById('history-select-all').disabled,
            }))()"""
        )
        assert dec29_state["rowIds"] == ["4"]
        # Only a 'filtered' row is on the page, so Select All must be disabled!
        assert dec29_state["selectAllDisabled"] is True
