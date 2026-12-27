"""CSS accessibility pins for WCAG 2.2 SC 2.4.7 (Focus Visible) and SC 2.4.11 (Focus Not Obscured)."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")


def _extract_rule_body(selector_pattern: str, css: str = STYLE_CSS) -> str:
    m = re.search(selector_pattern + r"\s*\{([^}]*)\}", css, re.S)
    assert m, f"Rule matching {selector_pattern!r} not found in style.css"
    return m.group(1)


def _media_blocks(media_query: str) -> list[str]:
    blocks = []
    for m in re.finditer(re.escape(media_query) + r"\s*\{", STYLE_CSS):
        start = m.end()
        depth, i = 1, start
        while depth and i < len(STYLE_CSS):
            if STYLE_CSS[i] == "{":
                depth += 1
            elif STYLE_CSS[i] == "}":
                depth -= 1
            i += 1
        blocks.append(STYLE_CSS[start : i - 1])
    return blocks


class TestFocusTokensAndColorScheme:
    def test_root_defines_shared_focus_and_scroll_tokens(self):
        root_body = _extract_rule_body(r"(?m)^:root")
        assert "--focus-ring-width: 2px;" in root_body
        assert "--focus-ring-color: var(--primary);" in root_body
        assert "--focus-ring-offset: 2px;" in root_body
        assert "--focus-ring-offset-inset: -2px;" in root_body
        assert "--nav-scroll-padding: 72px;" in root_body

    def test_explicit_color_scheme_per_theme(self):
        dark_body = _extract_rule_body(r':root,\s*:root\[data-theme="dark"\]')
        light_body = _extract_rule_body(r':root\[data-theme="light"\]')
        assert "color-scheme: dark;" in dark_body
        assert "color-scheme: light;" in light_body


class TestGlobalAndInsetFocusVisible:
    def test_global_focus_visible_covers_form_controls(self):
        m = re.search(
            r"a:focus-visible,\s*button:focus-visible,\s*summary:focus-visible,\s*\[tabindex\]:focus-visible,\s*"
            r"input:focus-visible,\s*select:focus-visible,\s*textarea:focus-visible\s*\{([^}]*)\}",
            STYLE_CSS,
            re.S,
        )
        assert m, "Global :focus-visible rule must cover input, select, and textarea"
        body = m.group(1)
        assert "outline: var(--focus-ring-width) solid var(--focus-ring-color);" in body
        assert "outline-offset: var(--focus-ring-offset);" in body

    def test_shared_inset_focus_visible_covers_overflow_hidden_summaries(self):
        m = re.search(
            r"details\.account-section > summary:focus-visible,\s*"
            r"details\.page-drawer > summary\.page-drawer-summary:focus-visible,\s*"
            r"\.reader-item summary:focus-visible,\s*"
            r"\.queue-cadence-summary:focus-visible\s*\{([^}]*)\}",
            STYLE_CSS,
            re.S,
        )
        assert m, "Shared inset :focus-visible rule missing expected selectors"
        body = m.group(1)
        assert "outline: var(--focus-ring-width) solid var(--focus-ring-color);" in body
        assert "outline-offset: var(--focus-ring-offset-inset);" in body

    def test_reader_tabs_use_inset_focus_with_active_contrast(self):
        tab_body = _extract_rule_body(r"\.reader-tab:focus-visible")
        assert "outline: var(--focus-ring-width) solid var(--focus-ring-color);" in tab_body
        assert "outline-offset: var(--focus-ring-offset-inset);" in tab_body

        active_body = _extract_rule_body(r"\.reader-tab\.active:focus-visible")
        assert "outline: var(--focus-ring-width) solid var(--primary-contrast);" in active_body
        assert "outline-offset: var(--focus-ring-offset-inset);" in active_body


class TestScrollPaddingTop:
    def test_desktop_html_sets_scroll_padding_top_token(self):
        html_body = _extract_rule_body(r"(?m)^html")
        assert "scroll-padding-top: var(--nav-scroll-padding);" in html_body

    def test_mobile_media_resets_scroll_padding_top(self):
        mobile_blocks = _media_blocks("@media (max-width: 640px)")
        assert any(
            re.search(r"html\s*\{[^}]*scroll-padding-top:\s*0\s*;", block, re.S)
            for block in mobile_blocks
        ), "Mobile @media (max-width: 640px) must reset html scroll-padding-top to 0"
