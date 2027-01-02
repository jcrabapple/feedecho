"""Regression tests for mobile Reader title wrapping and Manage modal feed rows.

Verifies:
1. `.reader-item-title` and `.reader-item-meta` wrap long unbroken tokens cleanly
   inside `.reader-item` cards with zero horizontal clipping (`scrollWidth <= clientWidth`).
2. At <=640px (e.g. 390x844), `#reader-manage-dialog` stacks `.reader-manage-feed-item`
   vertically so `.reader-manage-feed-name` wraps without ellipsis/truncation and
   `.reader-manage-folder-select` spans full row width with >=44px touch height.
3. At >640px (e.g. 1280x800), `#reader-manage-dialog` preserves the single-row
   horizontal layout with the feed label on the left and folder dropdown on the right.
"""

from __future__ import annotations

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
from websockets.sync.client import connect as ws_connect

from tests._browser_helpers import (
    find_chromium as _find_chromium,
    launch_chromium,
    stop_chromium,
    stop_process,
    wait_for_cdp_page,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")


def _extract_media_blocks(css: str, query: str) -> list[str]:
    blocks: list[str] = []
    pattern = re.compile(rf"@media\s*\({re.escape(query)}\)\s*\{{")
    for match in pattern.finditer(css):
        start = match.end()
        depth = 1
        i = start
        while depth and i < len(css):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        blocks.append(css[start : i - 1])
    return blocks


class TestReaderMobileCssRules:
    def test_reader_item_title_and_meta_wrap_unbroken_tokens(self):
        title_rule = re.search(r"^\.reader-item-title\s*\{([^}]*)\}", STYLE_CSS, re.M)
        assert title_rule, ".reader-item-title rule missing"
        assert "overflow-wrap: anywhere" in title_rule.group(1)

        meta_rule = re.search(r"^\.reader-item-meta\s*\{([^}]*)\}", STYLE_CSS, re.M)
        assert meta_rule, ".reader-item-meta rule missing"
        assert "overflow-wrap: anywhere" in meta_rule.group(1)

    def test_compact_density_and_unread_dot_rules_preserved(self):
        assert '.reader[data-density="compact"] .reader-item-title { font-size: 0.95rem; }' in STYLE_CSS
        unread_dot = re.search(
            r"\.reader-item\.unread \.reader-item-title::before\s*\{([^}]*)\}",
            STYLE_CSS,
            re.S,
        )
        assert unread_dot, "unread dot ::before rule missing"
        assert "display: inline-block" in unread_dot.group(1)
        assert "vertical-align: 0.1em" in unread_dot.group(1)

    def test_manage_modal_desktop_row_rules_preserved(self):
        item_rule = re.search(r"^\.reader-manage-feed-item\s*\{([^}]*)\}", STYLE_CSS, re.M)
        assert item_rule, "desktop .reader-manage-feed-item rule missing"
        assert "display: flex" in item_rule.group(1)
        assert "justify-content: space-between" in item_rule.group(1)

        select_rule = re.search(r"^\.reader-manage-folder-select\s*\{([^}]*)\}", STYLE_CSS, re.M)
        assert select_rule, "desktop .reader-manage-folder-select rule missing"
        assert "min-width: 8.5rem" in select_rule.group(1)
        assert "max-width: 12rem" in select_rule.group(1)

    def test_manage_modal_mobile_media_query_stacks_rows(self):
        blocks = _extract_media_blocks(STYLE_CSS, "max-width: 640px")
        manage_blocks = [b for b in blocks if ".reader-manage-feed-item" in b]
        assert manage_blocks, "no @media (max-width: 640px) block found for .reader-manage-feed-item"
        block = manage_blocks[-1]

        item_m = re.search(r"\.reader-manage-feed-item\s*\{([^}]*)\}", block, re.S)
        assert item_m and "flex-direction: column" in item_m.group(1)

        name_m = re.search(r"\.reader-manage-feed-name\s*\{([^}]*)\}", block, re.S)
        assert name_m
        assert "white-space: normal" in name_m.group(1)
        assert "overflow-wrap: anywhere" in name_m.group(1)

        select_m = re.search(r"\.reader-manage-folder-select\s*\{([^}]*)\}", block, re.S)
        assert select_m
        assert "width: 100%" in select_m.group(1)
        assert "min-height: 44px" in select_m.group(1)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CdpPage:
    def __init__(self, ws_url: str):
        self._ws = ws_connect(ws_url, max_size=16 * 1024 * 1024)
        self._msg_id = 0
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("DOM.enable")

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
            mobile=width <= 640,
            screenWidth=width,
            screenHeight=height,
        )

    def wait_complete(self, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if self.eval("document.readyState") == "complete":
                    return
            except Exception:
                pass
            time.sleep(0.05)

    def goto(self, url: str, width: int, height: int) -> None:
        self.set_viewport(width, height)
        self.call("Page.navigate", url=url)
        self.wait_complete()
        self.set_viewport(width, height)

    def eval(self, expression: str):
        res = self.call(
            "Runtime.evaluate",
            expression=expression,
            returnByValue=True,
            awaitPromise=True,
        )
        if "exceptionDetails" in res:
            raise AssertionError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")


_SERVER_SCRIPT = """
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

database.init_db()
with database.get_db() as db:
    db.execute("INSERT INTO folders (id, user_id, name, position) VALUES (1, 1, 'Security Advisories', 1)")
    db.execute("INSERT INTO folders (id, user_id, name, position) VALUES (2, 1, 'Engineering', 2)")
    feeds = [
        (1, "Debian Security Advisories & Package Updates", "https://example.com/debian.xml", 1),
        (2, "Kubernetes_Release_Engineering_UnbrokenFeedIdentifier_2026", "https://example.com/k8s.xml", 2),
        (3, "Upstream Open Source Vulnerability Tracker", "https://example.com/vuln.xml", 1),
        (4, "Cloud Infrastructure Weekly Digest", "https://example.com/cloud.xml", None),
    ]
    for fid, name, url, folder_id in feeds:
        db.execute(
            "INSERT INTO feeds (id, name, url, poll_interval, read_enabled, folder_id, user_id)"
            " VALUES (?, ?, ?, 15, 1, ?, 1)",
            (fid, name, url, folder_id),
        )
    items = [
        (
            1,
            1,
            "item-1",
            "DSA-5999-1_libopenssl3-fips-provider-backport-security-update-3.2.4+deb13u2_amd64_CVE-2026-48192",
            "https://example.com/dsa-5999",
            "Security advisory for unbroken package title wrapping.",
            "security-team-unbroken-author-identifier-list@lists.debian.example.org",
            0,
            1,
            "2026-11-24 12:00:00",
        ),
        (
            2,
            2,
            "item-2",
            "pkg:golang/k8s.io/apiserver/pkg/endpoints/handlers@v0.32.1-beta.0.20261124120000-abcdef123456",
            "https://example.com/k8s-cve",
            "Unbroken Go module path in title.",
            "release-engineering-bot-unbroken-identifier",
            1,
            0,
            "2026-11-24 11:00:00",
        ),
    ]
    for row in items:
        db.execute(
            \"\"\"
            INSERT INTO feed_items (
                id, feed_id, item_id, title, link, summary, author,
                is_read, starred, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            \"\"\",
            row,
        )

uvicorn.run(app_mod.app, host="127.0.0.1", port=cfg["port"], log_level="error")
"""


@pytest.fixture(scope="module")
def reader_mobile_browser(tmp_path_factory):
    chrome_bin = _find_chromium()
    if not chrome_bin:
        pytest.skip("Headless Chromium binary not available")

    work = tmp_path_factory.mktemp("reader_mobile_layout")
    db_path = work / "feedecho.db"
    port = _free_port()
    cfg_path = work / "server_cfg.json"
    runner_path = work / "run_server.py"
    runner_path.write_text(_SERVER_SCRIPT, encoding="utf-8")
    cfg_path.write_text(json.dumps({"db_path": str(db_path), "port": port}), encoding="utf-8")

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONPATH" and not k.startswith("FEEDECHO_")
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
                raise RuntimeError(f"Ephemeral uvicorn exited early: {err}")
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


def _open_manage_modal_and_wait(page: _CdpPage) -> None:
    page.eval("readerOpenManageModal()")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        ready = page.eval(
            """(() => {
                const dlg = document.getElementById('reader-manage-dialog');
                const items = dlg ? dlg.querySelectorAll('.reader-manage-feed-item') : [];
                return Boolean(dlg && dlg.open && items.length >= 4);
            })()"""
        )
        if ready:
            return
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for #reader-manage-dialog feed rows to load")


class TestReaderMobileLayoutBrowser:
    def test_mobile_reader_titles_and_meta_do_not_clip(self, reader_mobile_browser):
        page = reader_mobile_browser["page"]
        base_url = reader_mobile_browser["base_url"]
        page.goto(f"{base_url}/reader?view=all", 390, 844)

        metrics = page.eval(
            """(() => {
                const titles = Array.from(document.querySelectorAll('.reader-item-title')).map((el) => ({
                    text: el.textContent.trim(),
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                    height: el.getBoundingClientRect().height,
                }));
                const metas = Array.from(document.querySelectorAll('.reader-item-meta')).map((el) => ({
                    text: el.textContent.trim(),
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                }));
                return {
                    titles,
                    metas,
                    docScrollWidth: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                };
            })()"""
        )
        assert len(metrics["titles"]) >= 2
        for t in metrics["titles"]:
            assert t["scrollWidth"] <= t["clientWidth"], f"Title clipped horizontally: {t}"
            assert t["height"] > 30, f"Long unbroken title should wrap onto multiple lines: {t}"
        for m in metrics["metas"]:
            assert m["scrollWidth"] <= m["clientWidth"], f"Meta clipped horizontally: {m}"

    def test_mobile_manage_modal_stacks_rows_and_expands_selects(self, reader_mobile_browser):
        page = reader_mobile_browser["page"]
        base_url = reader_mobile_browser["base_url"]
        page.goto(f"{base_url}/reader?view=all", 390, 844)
        _open_manage_modal_and_wait(page)

        rows = page.eval(
            """(() => {
                const items = Array.from(document.querySelectorAll('#reader-manage-dialog .reader-manage-feed-item'));
                return items.map((li) => {
                    const label = li.querySelector('.reader-manage-feed-toggle');
                    const name = li.querySelector('.reader-manage-feed-name');
                    const sel = li.querySelector('.reader-manage-folder-select');
                    const liStyle = getComputedStyle(li);
                    const nameStyle = getComputedStyle(name);
                    const liRect = li.getBoundingClientRect();
                    const labelRect = label.getBoundingClientRect();
                    const selRect = sel.getBoundingClientRect();
                    const padL = parseFloat(liStyle.paddingLeft) || 0;
                    const padR = parseFloat(liStyle.paddingRight) || 0;
                    const contentWidth = liRect.width - padL - padR;
                    return {
                        text: name.textContent.trim(),
                        flexDirection: liStyle.flexDirection,
                        whiteSpace: nameStyle.whiteSpace,
                        nameScrollWidth: name.scrollWidth,
                        nameClientWidth: name.clientWidth,
                        labelBottom: labelRect.bottom,
                        selTop: selRect.top,
                        selWidth: selRect.width,
                        selHeight: selRect.height,
                        contentWidth,
                    };
                });
            })()"""
        )
        assert len(rows) == 4
        for row in rows:
            assert row["flexDirection"] == "column", f"Row not stacked vertically: {row}"
            assert row["whiteSpace"] == "normal", f"Feed name should wrap on mobile: {row}"
            assert row["nameScrollWidth"] <= row["nameClientWidth"], f"Feed name truncated: {row}"
            assert row["selTop"] >= row["labelBottom"] - 1, f"Select should sit below label: {row}"
            assert row["selHeight"] >= 44, f"Select touch target < 44px: {row}"
            assert abs(row["selWidth"] - row["contentWidth"]) <= 2, (
                f"Select should span full row width: {row}"
            )

    def test_desktop_manage_modal_preserves_single_row_layout(self, reader_mobile_browser):
        page = reader_mobile_browser["page"]
        base_url = reader_mobile_browser["base_url"]
        page.goto(f"{base_url}/reader?view=all", 1280, 800)
        _open_manage_modal_and_wait(page)

        rows = page.eval(
            """(() => {
                const items = Array.from(document.querySelectorAll('#reader-manage-dialog .reader-manage-feed-item'));
                return items.map((li) => {
                    const label = li.querySelector('.reader-manage-feed-toggle');
                    const sel = li.querySelector('.reader-manage-folder-select');
                    const liStyle = getComputedStyle(li);
                    const labelRect = label.getBoundingClientRect();
                    const selRect = sel.getBoundingClientRect();
                    return {
                        flexDirection: liStyle.flexDirection,
                        labelLeft: labelRect.left,
                        labelRight: labelRect.right,
                        labelTop: labelRect.top,
                        labelBottom: labelRect.bottom,
                        selLeft: selRect.left,
                        selTop: selRect.top,
                        selBottom: selRect.bottom,
                    };
                });
            })()"""
        )
        assert len(rows) == 4
        for row in rows:
            assert row["flexDirection"] == "row", f"Desktop row should stay horizontal: {row}"
            assert row["selLeft"] >= row["labelRight"] - 1, f"Select should be to the right of label: {row}"
            # Vertically overlapping (same horizontal row)
            assert row["selTop"] < row["labelBottom"] and row["labelTop"] < row["selBottom"], (
                f"Desktop label and select should share the same row: {row}"
            )
