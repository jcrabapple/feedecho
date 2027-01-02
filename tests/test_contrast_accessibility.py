"""CSS accessibility pins for WCAG 2.2 SC 1.4.11 (Non-text Contrast) and SC 1.4.3 (Contrast Minimum)."""

import math
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")


def _extract_rule_body(selector_pattern: str, css: str = STYLE_CSS) -> str:
    m = re.search(selector_pattern + r"\s*\{([^}]*)\}", css, re.S)
    assert m, f"Rule matching {selector_pattern!r} not found in style.css"
    return m.group(1)


def _oklch_to_linear_srgb(l_val: float, c_val: float, h_deg: float) -> tuple[float, float, float]:
    """Convert OKLCH (L in [0, 1], C >= 0, H in degrees) to linear sRGB."""
    h_rad = math.radians(h_deg)
    a = c_val * math.cos(h_rad)
    b = c_val * math.sin(h_rad)

    l_ = l_val + 0.3963377774 * a + 0.2158037573 * b
    m_ = l_val - 0.1055613458 * a - 0.0638541728 * b
    s_ = l_val - 0.0894841775 * a - 1.2914855480 * b

    l3 = l_ ** 3
    m3 = m_ ** 3
    s3 = s_ ** 3

    r = +4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3
    g = -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3
    bl = -0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3
    return (
        max(0.0, min(1.0, r)),
        max(0.0, min(1.0, g)),
        max(0.0, min(1.0, bl)),
    )


def _contrast_ratio(
    fg_oklch: tuple[float, float, float],
    bg_oklch: tuple[float, float, float],
) -> float:
    def _rel_lum(rgb: tuple[float, float, float]) -> float:
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]

    l1 = _rel_lum(_oklch_to_linear_srgb(*fg_oklch))
    l2 = _rel_lum(_oklch_to_linear_srgb(*bg_oklch))
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _parse_theme_oklch(theme_body: str, token: str, hue_neutral: float = 248.0) -> tuple[float, float, float]:
    m = re.search(
        rf"{re.escape(token)}\s*:\s*oklch\(\s*([\d.]+)\s+([\d.]+)\s+var\(--hue-neutral\)\s*\)\s*;",
        theme_body,
    )
    assert m, f"OKLCH token {token!r} not found in theme block"
    return (float(m.group(1)), float(m.group(2)), hue_neutral)


class TestBorderControlToken:
    """WCAG 2.2 SC 1.4.11: --border-control meets >= 3:1 contrast on all adjacent surfaces."""

    def test_dark_theme_border_control_contrast(self):
        dark_body = _extract_rule_body(r':root,\s*:root\[data-theme="dark"\]')
        assert "--border-control: oklch(0.55 0.020 var(--hue-neutral));" in dark_body
        border_ctrl = _parse_theme_oklch(dark_body, "--border-control")
        for surface_token in ("--bg", "--input-bg", "--surface", "--surface-elevated", "--surface-light"):
            surface = _parse_theme_oklch(dark_body, surface_token)
            ratio = _contrast_ratio(border_ctrl, surface)
            assert ratio >= 3.3, (
                f"Dark --border-control vs {surface_token} contrast {ratio:.2f}:1 is below 3.3:1"
            )

    def test_light_theme_border_control_contrast(self):
        light_body = _extract_rule_body(r':root\[data-theme="light"\]')
        assert "--border-control: oklch(0.60 0.018 var(--hue-neutral));" in light_body
        border_ctrl = _parse_theme_oklch(light_body, "--border-control")
        for surface_token in ("--bg", "--input-bg", "--surface", "--surface-elevated", "--surface-light"):
            surface = _parse_theme_oklch(light_body, surface_token)
            ratio = _contrast_ratio(border_ctrl, surface)
            assert ratio >= 3.3, (
                f"Light --border-control vs {surface_token} contrast {ratio:.2f}:1 is below 3.3:1"
            )


class TestInteractiveControlBorders:
    """Interactive controls use var(--border-control); structural containers keep var(--border)."""

    INTERACTIVE_SELECTORS = [
        r'input\[type="checkbox"\]',
        r"\.nav-logout",
        r"\.theme-toggle",
        r"\.nav-menu-toggle",
        r"\.inline-form input,\s*\.inline-form select,\s*\.inline-form textarea",
        r"\.filter-form select",
        r'\.form-row input:not\(\[type="checkbox"\]\):not\(\[type="radio"\]\),\s*\.form-row select,\s*\.form-row textarea',
        r"(?m)^\.btn-secondary",
        r"(?m)^\.btn-sm",
        r"\.auth-input",
        r"\.billing-interval-option",
        r'\.reader-search input\[type="search"\]',
        r"\.compose-dest-label",
        r"\.compose-comment-input",
        r"\.reader-compose textarea",
        r"\.compose-alt-label input",
        r'\.queue-cadence-field input\[type="number"\],\s*\.queue-cadence-field input\[type="time"\],\s*\.queue-cadence-field select',
        r"\.queue-cadence-check",
        r"\.queue-weekday-btn",
        r"\.queue-dest-filter",
        r'\.queue-edit-dialog input\[type="datetime-local"\]',
        r'\.account-rotate-form input:not\(\[type="checkbox"\]\),\s*\.account-rotate-form textarea',
        r'\.checklist-feed-form input\[type="url"\]',
        r"\.fe-dialog-input",
        r"button\.provider-picker-btn",
        r"\.echo-route-grid > \.form-field > select",
        r'\.history-search-wrap input\[type="search"\]',
        r'\.history-date-field input\[type="date"\]',
    ]

    def test_interactive_controls_use_border_control(self):
        for selector in self.INTERACTIVE_SELECTORS:
            body = _extract_rule_body(selector)
            assert "var(--border-control)" in body, (
                f"Interactive control {selector!r} must use var(--border-control)"
            )

    def test_structural_containers_keep_subtle_border(self):
        for selector in (
            r"\.card,\s*\.settings-card",
            r"\.stat-card",
            r"\.data-table-wrapper",
            r"(?m)^\.reader-item",
            r"(?m)^\.auth-card",
        ):
            body = _extract_rule_body(selector)
            assert "var(--border)" in body
            assert "var(--border-control)" not in body

    def test_hover_backgrounds_stay_on_border_token(self):
        for selector in (
            r"\.nav-logout:hover",
            r"\.theme-toggle:hover",
            r"\.nav-menu-toggle:hover",
            r'\.btn-secondary:hover:not\(:disabled\):not\(\[aria-disabled="true"\]\)',
            r'\.btn-sm:hover:not\(:disabled\):not\(\[aria-disabled="true"\]\)',
        ):
            body = _extract_rule_body(selector)
            assert "background: var(--border);" in body, (
                f"{selector!r} must keep background: var(--border) for text contrast"
            )


class TestPlaceholderAndAutoReadContrast:
    """WCAG 2.2 SC 1.4.3: placeholders and auto-read metadata meet >= 4.5:1 contrast."""

    def test_global_placeholder_uses_text_muted_at_full_opacity(self):
        body = _extract_rule_body(r"input::placeholder,\s*textarea::placeholder")
        assert "color: var(--text-muted);" in body
        assert "opacity: 1;" in body

    def test_placeholder_and_auto_read_text_muted_contrast(self):
        for theme_selector in (r':root,\s*:root\[data-theme="dark"\]', r':root\[data-theme="light"\]'):
            theme_body = _extract_rule_body(theme_selector)
            text_muted = _parse_theme_oklch(theme_body, "--text-muted")
            for surface_token in ("--input-bg", "--surface", "--surface-light"):
                surface = _parse_theme_oklch(theme_body, surface_token)
                ratio = _contrast_ratio(text_muted, surface)
                assert ratio >= 6.0, (
                    f"{theme_selector} --text-muted vs {surface_token} contrast {ratio:.2f}:1 is below 6.0:1"
                )

    def test_auto_read_uses_semantic_title_color_without_container_opacity(self):
        assert not re.search(r"\.reader-item\.reader-auto-read\s*\{[^}]*opacity\s*:", STYLE_CSS, re.S), (
            ".reader-item.reader-auto-read must not apply container opacity"
        )
        title_body = _extract_rule_body(r"\.reader-item\.reader-auto-read\s+\.reader-item-title")
        assert "color: var(--text-muted);" in title_body
