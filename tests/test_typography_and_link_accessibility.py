"""CSS accessibility pins for WCAG 2.2 SC 1.4.4 (Resize Text) and SC 1.4.1 (Use of Color)."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")


def _extract_rule_body(selector_pattern: str, css: str = STYLE_CSS) -> str:
    m = re.search(selector_pattern + r"\s*\{([^}]*)\}", css, re.S)
    assert m, f"Rule matching {selector_pattern!r} not found in style.css"
    return m.group(1)


class TestBodyFontSizeResizeText:
    """WCAG 2.2 SC 1.4.4: body font size must scale with browser root font size."""

    def test_html_does_not_hardcode_pixel_font_size(self):
        html_body = _extract_rule_body(r"(?m)^html")
        assert not re.search(r"font-size\s*:\s*[\d.]+px", html_body), (
            "html must not hardcode a pixel font-size that overrides user browser preferences"
        )

    def test_body_uses_rem_font_size_equivalent_to_15_5px(self):
        body_rule = _extract_rule_body(r"(?m)^body")
        m = re.search(r"font-size\s*:\s*([^;]+);", body_rule)
        assert m, "body rule must declare font-size"
        value = m.group(1).strip()
        assert value.endswith("rem"), f"body font-size must use rem, not px: {value!r}"
        assert value == "0.96875rem", (
            f"body font-size should be 0.96875rem (15.5px at 16px root), got {value!r}"
        )


class TestLinkUnderlinesUseOfColor:
    """WCAG 2.2 SC 1.4.1 / Failure F73: links below 3:1 contrast with surrounding text must stay underlined."""

    def test_base_link_keeps_underline_styling(self):
        a_rule = _extract_rule_body(r"(?m)^a")
        assert "text-decoration: none" not in a_rule
        assert "text-underline-offset: 0.18em;" in a_rule
        assert "text-decoration-thickness: 1px;" in a_rule

    def test_data_table_links_are_underlined_and_exclude_buttons(self):
        assert not re.search(r"\.data-table\s+a\s*\{", STYLE_CSS), (
            ".data-table a must be scoped to exclude .btn and .btn-sm button links"
        )
        table_link_body = _extract_rule_body(r"\.data-table\s+a:not\(\.btn\):not\(\.btn-sm\)")
        assert "text-decoration" not in table_link_body or "none" not in table_link_body
        assert "color: var(--accent);" in table_link_body

        table_hover_body = _extract_rule_body(
            r"\.data-table\s+a:not\(\.btn\):not\(\.btn-sm\):hover"
        )
        assert "color: var(--accent-hover);" in table_hover_body

    def test_site_footer_links_keep_persistent_underlines(self):
        footer_link_body = _extract_rule_body(r"\.site-footer\s+a")
        assert "text-decoration: none" not in footer_link_body
        assert "color: var(--text-muted);" in footer_link_body

        footer_hover_body = _extract_rule_body(r"\.site-footer\s+a:hover")
        assert "color: var(--text);" in footer_hover_body
