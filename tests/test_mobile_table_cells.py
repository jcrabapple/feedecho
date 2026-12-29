"""Mobile data-table cell stacking and prose alignment regression tests.

On <=640px viewports, .data-table td becomes a horizontal flex row with
justify-content: space-between and text-align: right. Unwrapped <br><small>
siblings split horizontally into separate flex items (crushing `view post ↗`
links, floating status badges, and splitting Matrix room names/IDs), while
inline `max-width: 320px` on queue Content capped mobile cards short of the
right border with right-aligned text.

These static assertions pin:
- Shared .cell-stack rules (desktop + mobile) replacing .history-account-cell
- Shared .cell-prose rules (320px desktop cap, full-width left-aligned mobile)
- Precedence of .cell-empty over .cell-prose on mobile
- Removal of redundant .queue-page .data-table td.action-cell::before
- Template wrapping across dashboard, history, queue, and accounts
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
BASE_HTML = (REPO_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
DASHBOARD_HTML = (REPO_ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
HISTORY_HTML = (REPO_ROOT / "templates" / "history.html").read_text(encoding="utf-8")
QUEUE_HTML = (REPO_ROOT / "templates" / "queue.html").read_text(encoding="utf-8")
ACCOUNTS_HTML = (REPO_ROOT / "templates" / "accounts.html").read_text(encoding="utf-8")


def _mobile_cell_block() -> str:
    for m in re.finditer(r"@media \(max-width: 640px\) \{", STYLE_CSS):
        start = m.end()
        depth, i = 1, start
        while depth and i < len(STYLE_CSS):
            if STYLE_CSS[i] == "{":
                depth += 1
            elif STYLE_CSS[i] == "}":
                depth -= 1
            i += 1
        body = STYLE_CSS[start:i - 1]
        if ".cell-stack" in body and ".cell-prose" in body:
            return body
    raise AssertionError("mobile .cell-stack/.cell-prose @media (max-width: 640px) block not found")


class TestMobileTableCellsCss:
    def test_cell_stack_desktop_and_mobile_rules(self):
        assert ".history-account-cell" not in STYLE_CSS
        desktop = re.search(r"(?m)^\.cell-stack\s*\{([^}]*)\}", STYLE_CSS)
        assert desktop, "desktop .cell-stack rule missing"
        assert "display: inline-block" in desktop.group(1)

        block = _mobile_cell_block()
        mobile = re.search(r"\.cell-stack\s*\{([^}]*)\}", block)
        assert mobile, "mobile .cell-stack rule missing"
        body = mobile.group(1)
        assert "display: flex" in body
        assert "flex-direction: column" in body
        assert "align-items: flex-end" in body
        assert "text-align: right" in body
        assert re.search(r"\.cell-stack br\s*\{[^}]*display:\s*none", block)
        assert re.search(r"\.cell-stack small\s*\{[^}]*overflow-wrap:\s*anywhere", block)

    def test_cell_prose_desktop_and_mobile_rules(self):
        desktop = re.search(r"(?m)^\.data-table td\.cell-prose\s*\{([^}]*)\}", STYLE_CSS)
        assert desktop, "desktop .data-table td.cell-prose rule missing"
        assert "max-width: 320px" in desktop.group(1)
        assert "overflow-wrap: anywhere" in desktop.group(1)

        block = _mobile_cell_block()
        mobile = re.search(r"\.data-table td\.cell-prose\s*\{([^}]*)\}", block)
        assert mobile, "mobile .data-table td.cell-prose rule missing"
        body = mobile.group(1)
        assert "flex-direction: column" in body
        assert "align-items: flex-start" in body
        assert "max-width: none" in body
        assert "width: 100%" in body
        assert "text-align: left" in body

    def test_cell_empty_overrides_cell_prose_on_mobile(self):
        block = _mobile_cell_block()
        prose_pos = block.find(".data-table td.cell-prose")
        empty_pos = block.find(".data-table td.cell-empty")
        assert prose_pos != -1 and empty_pos != -1
        assert empty_pos > prose_pos, (
            ".data-table td.cell-empty must come after .data-table td.cell-prose "
            "so empty Error cells remain hidden on mobile"
        )

    def test_redundant_queue_action_label_rule_removed(self):
        assert ".queue-page .data-table td.action-cell::before" not in STYLE_CSS
        assert '.data-table td[data-label="Actions"]::before' in STYLE_CSS

    def test_cache_buster_bumped(self):
        assert "style.css?v=74" in BASE_HTML


class TestMobileTableCellsTemplates:
    def test_dashboard_item_cell_wrapped(self):
        m = re.search(r'<td data-label="Item">(.*?)</td>', DASHBOARD_HTML, re.S)
        assert m, "dashboard Item cell not found"
        assert 'class="cell-stack"' in m.group(1)
        assert "view post" in m.group(1)

    def test_history_cells_wrapped_and_error_uses_cell_prose(self):
        assert "history-account-cell" not in HISTORY_HTML

        acct = re.search(r'<td data-label="Destination">(.*?)</td>', HISTORY_HTML, re.S)
        assert acct and 'class="cell-stack"' in acct.group(1)

        item = re.search(r'<td data-label="Item">(.*?)</td>', HISTORY_HTML, re.S)
        assert item and 'class="cell-stack"' in item.group(1)

        status = re.search(r'<td data-label="Status">(.*?)</td>', HISTORY_HTML, re.S)
        assert status and status.group(1).count('class="cell-stack"') >= 2

        err = re.search(r'<td data-label="Error"([^>]*)>', HISTORY_HTML)
        assert err, "history Error cell not found"
        assert "cell-prose" in err.group(1)
        assert "cell-empty" in err.group(1)

    def test_queue_content_uses_cell_prose_and_status_wrapped(self):
        assert "max-width: 320px" not in QUEUE_HTML
        content = re.search(r'<td data-label="Content"([^>]*)>', QUEUE_HTML)
        assert content and 'class="cell-prose"' in content.group(1)

        status = re.search(r'<td data-label="Status">(.*?)</td>', QUEUE_HTML, re.S)
        assert status and 'class="cell-stack"' in status.group(1)

    def test_accounts_matrix_room_cell_wrapped(self):
        matrix_row = re.search(
            r'<tr data-provider="matrix">.*?<td data-label="Target">(.*?)</td>',
            ACCOUNTS_HTML,
            re.S,
        )
        assert matrix_row, "accounts Matrix Target cell not found"
        assert 'class="cell-stack"' in matrix_row.group(1)
        assert "account.room_id" in matrix_row.group(1)
