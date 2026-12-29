"""Mobile navbar & responsive page layout tests.

Pattern: single-row header on mobile (brand + theme toggle + avatar account
menu + collapsible Menu toggle button, all >=44px touch targets). The nav links
collapse into a native popover panel (with graceful JS fallback) displayed as
a 2-column grid so every destination stays easy to reach without burning 3 rows
of vertical space at first paint. Desktop keeps the inline navbar unchanged.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")
BASE_HTML = (REPO_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
READER_HTML = (REPO_ROOT / "templates" / "reader.html").read_text(encoding="utf-8")


def _blocks():
    """Yield (start_offset, body) for every max-width:640px media block."""
    for m in re.finditer(r"@media \(max-width: 640px\) \{", STYLE_CSS):
        start = m.end()
        depth, i = 1, start
        while depth and i < len(STYLE_CSS):
            if STYLE_CSS[i] == "{":
                depth += 1
            elif STYLE_CSS[i] == "}":
                depth -= 1
            i += 1
        yield m.start(), STYLE_CSS[start:i - 1]


def _nav_block() -> str:
    for _, body in _blocks():
        if ".nav-menu-toggle" in body and re.search(r"order\s*:\s*4\b", body):
            return body
    raise AssertionError("mobile navbar block not found")


class TestMobileNavStructure:
    def test_single_row_header_via_order(self):
        block = _nav_block()
        assert re.search(r"\.nav-brand\s*\{[^}]*order: 1", block, re.S)
        assert re.search(r"\.theme-toggle\s*\{[^}]*order: 2", block, re.S)
        assert re.search(r"\.nav-account\s*\{[^}]*order: 3", block, re.S)
        assert re.search(r"\.nav-menu-toggle\s*\{[^}]*order: 4", block, re.S)
        navbar_rule = re.search(r"\.navbar\s*\{([^}]*)\}", block).group(1)
        assert "flex-wrap: nowrap" in navbar_rule

    def test_links_collapse_into_grid_panel(self):
        block = _nav_block()
        wrap_rule = re.search(r"\.nav-links-wrap\s*\{([^}]*)\}", block).group(1)
        assert "display: none" in wrap_rule
        assert ".nav-links-wrap:is(:popover-open, .is-open)" in block
        links_rule = re.search(r"\.nav-links\s*\{([^}]*)\}", block).group(1)
        assert "display: grid" in links_rule
        assert "repeat(2," in links_rule

    def test_no_scroll_edge_fade_remains(self):
        assert ".nav-links-wrap::after" not in STYLE_CSS

    def test_billing_anchor_has_mobile_scroll_margin(self):
        """Mobile navbar is non-sticky, so #billing needs only modest scroll margin."""
        for _, body in _blocks():
            if "#billing" in body:
                assert re.search(
                    r"#billing\s*\{\s*scroll-margin-top:", body
                )
                return
        raise AssertionError("#billing scroll-margin rule missing from mobile")

    def test_touch_targets_are_44px(self):
        block = _nav_block()
        tab_rule = re.search(r"\.nav-links a\s*\{([^}]*)\}", block).group(1)
        assert "min-height: 44px" in tab_rule
        util_tab_rule = re.search(r"\.nav-utility-links a\s*\{([^}]*)\}", block).group(1)
        assert "min-height: 44px" in util_tab_rule
        assert "min-height: 44px" in re.search(r"\.theme-toggle\s*\{[^}]*\}", block, re.S).group(0)
        assert "min-height: 44px" in re.search(r"\.nav-account-menu summary\s*\{[^}]*\}", block, re.S).group(0)
        base_toggle = re.search(r"\.nav-menu-toggle\s*\{([^}]*)\}", STYLE_CSS).group(1)
        assert "min-height: 44px" in base_toggle and "min-width: 44px" in base_toggle

    def test_utility_links_grouped_with_mobile_divider_and_desktop_separator(self):
        block = _nav_block()
        util_rule = re.search(r"\.nav-utility-links\s*\{([^}]*)\}", block).group(1)
        assert "border-top:" in util_rule
        assert "display: grid" in util_rule
        assert "repeat(2," in util_rule
        # Desktop base rule separates utility links with a left border
        desktop_util = re.search(r"\.nav-utility-links\s*\{([^}]*)\}", STYLE_CSS).group(1)
        assert "border-left:" in desktop_util

    def test_email_collapses_to_details_menu_on_mobile(self):
        block = _nav_block()
        assert re.search(r"\.nav-account > \.nav-email[^{]*\{[^}]*display: none", block, re.S)
        assert ".nav-account-menu" in block and ".nav-avatar" in block

    def test_sticky_retained_on_desktop_and_safe_area_padded(self):
        navbar_rule = re.search(r"\.navbar\s*\{([^}]*)\}", STYLE_CSS).group(1)
        assert "position: sticky" in navbar_rule
        block = _nav_block()
        assert "position: relative" in block
        assert "safe-area-inset-top" in block

    def test_desktop_hides_mobile_menus_and_keeps_links_inline(self):
        m = re.search(r"@media \(min-width: 641px\) \{((?:[^{}]|\{[^{}]*\})*)\}", STYLE_CSS, re.S)
        # Find the min-width:641px block containing nav-menu-toggle
        found = False
        for m in re.finditer(r"@media \(min-width: 641px\) \{", STYLE_CSS):
            start = m.end()
            depth, i = 1, start
            while depth and i < len(STYLE_CSS):
                if STYLE_CSS[i] == "{":
                    depth += 1
                elif STYLE_CSS[i] == "}":
                    depth -= 1
                i += 1
            body = STYLE_CSS[start:i - 1]
            if ".nav-menu-toggle" in body:
                assert ".nav-account-menu" in body
                assert "display: none" in body
                assert ".nav-links-wrap[popover]" in body
                assert "display: contents" in body
                found = True
                break
        assert found, "desktop media block must hide mobile menu toggle & account details"

    def test_400px_shrink_no_longer_breaks_touch_targets(self):
        m = re.search(r"@media \(max-width: 400px\) \{((?:[^{}]|\{[^{}]*\})*?)\}", STYLE_CSS, re.S)
        body = m.group(1)
        assert ".nav-links a" not in body, (
            "the 400px font/padding shrink would drop tab targets below 44px"
        )

    def test_odd_last_stat_card_spans_full_width_on_mobile(self):
        assert ".stats-grid > .stat-card:last-child:nth-child(odd)" in STYLE_CSS
        assert "grid-column: 1 / -1" in STYLE_CSS


class TestNavTemplate:
    def test_theme_toggle_hoisted_out_of_nav_links(self):
        # the toggle must be a direct child of .navbar now (row composition)
        m = re.search(r'</div>\s*<button class="theme-toggle"', BASE_HTML)
        assert m, "theme toggle must sit outside .nav-links for row ordering"

    def test_menu_toggle_controls_nav_links_panel(self):
        assert 'id="nav-links-panel"' in BASE_HTML
        assert 'id="nav-menu-toggle"' in BASE_HTML
        assert 'popovertarget="nav-links-panel"' in BASE_HTML
        assert 'aria-controls="nav-links-panel"' in BASE_HTML
        assert 'aria-expanded="false"' in BASE_HTML

    def test_details_menu_present_with_avatar(self):
        assert 'class="nav-account-menu"' in BASE_HTML
        assert 'class="nav-avatar"' in BASE_HTML
        assert "{{ current_user_email[0] | upper }}" in BASE_HTML
        assert 'aria-label="Account menu ({{ current_user_email }})"' in BASE_HTML

    def test_both_copies_of_logout_present(self):
        # desktop inline copy + mobile details copy; display:none per
        # breakpoint means AT/tab order only ever sees one
        assert BASE_HTML.count('action="/logout"') == 2

    def test_reader_feeds_toggle_in_header_row(self):
        header = re.search(r'<div class="page-header reader-header">.*?<div class="reader(?:\{|")', READER_HTML, re.S)
        assert header, "reader.html should group heading and Feeds toggle in .page-header.reader-header"
        assert "reader-heading" in header.group(0)
        assert "reader-feeds-toggle" in header.group(0)

    def test_primary_nav_has_six_core_links_and_utility_cluster(self):
        primary_block = re.search(r'<div class="nav-links">(.*?)</div>', BASE_HTML, re.S).group(1)
        authed_branch = primary_block.split("{% elif MULTI %}")[0]
        primary_labels = re.findall(r">([^<]+)</a>", authed_branch)
        assert primary_labels == [
            "Dashboard",
            "Feeds",
            "Reader",
            "Destinations",
            "Echoes",
            "History",
        ]
        util_block = re.search(r'<div class="nav-utility-links">(.*?)</div>', BASE_HTML, re.S).group(1)
        assert 'href="/settings"' in util_block
        assert 'href="/admin"' in util_block
        # How To lives solely in .site-footer, not in .navbar
        navbar_html = re.search(r'<nav class="navbar".*?</nav>', BASE_HTML, re.S).group(0)
        assert 'href="/howto"' not in navbar_html
        assert BASE_HTML.count('href="/howto"') == 1

    def test_cache_buster_bumped(self):
        assert 'style.css?v=74' in BASE_HTML
        assert 'app.js?v=72' in BASE_HTML
