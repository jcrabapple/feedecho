"""Tests for the shared <dialog> helper and unified UI primitives."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"
APP_JS = (REPO_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
STYLE_CSS = (REPO_ROOT / "static" / "css" / "style.css").read_text(encoding="utf-8")


def _tpl(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


class TestSharedDialog:
    def test_base_template_includes_reusable_dialog(self):
        base = _tpl("base.html")
        assert '<dialog id="fe-dialog"' in base
        assert 'id="fe-dialog-title"' in base
        assert 'id="fe-dialog-message"' in base
        assert 'id="fe-dialog-input"' in base
        assert 'id="fe-dialog-error"' in base
        assert 'id="fe-dialog-cancel"' in base
        assert 'id="fe-dialog-confirm"' in base
        # Dialog must appear in DOM before app.js
        assert base.index('<dialog id="fe-dialog"') < base.index("app.js")

    def test_zero_native_confirm_or_prompt_in_templates_or_app_js(self):
        pattern = re.compile(r"(?<![A-Za-z0-9_.])(confirm|prompt)\s*\(")
        offenders = []
        for path in sorted(TEMPLATES_DIR.glob("*.html")):
            text = path.read_text(encoding="utf-8")
            for m in pattern.finditer(text):
                offenders.append(f"{path.name}: {m.group(0)}")
        for m in pattern.finditer(APP_JS):
            offenders.append(f"static/js/app.js: {m.group(0)}")
        assert offenders == [], f"Native confirm()/prompt() calls remain: {offenders}"

    def test_app_js_defines_async_dialog_helpers(self):
        for name in ("function feConfirm(", "function fePrompt(", "function feTypedConfirm("):
            assert name in APP_JS, f"Missing {name} in static/js/app.js"

    def test_declarative_data_confirm_replaces_inline_confirms(self):
        for tpl_name in ("accounts.html", "feeds.html", "echoes.html", "queue.html", "settings.html", "admin.html"):
            text = _tpl(tpl_name)
            assert "data-confirm=" in text, f"{tpl_name} should use declarative data-confirm"

    def test_admin_delete_uses_typed_confirmation(self):
        m = re.search(r"function adminConfirmDelete\(form\)\s*\{(.*?)\n\}", APP_JS, re.S)
        assert m, "adminConfirmDelete helper missing"
        body = m.group(1)
        assert "feTypedConfirm(" in body
        assert "requiredText: 'DELETE'" in body


class TestUnifiedUIPrimitives:
    def test_reader_heading_uses_page_header_with_subtitle(self):
        reader = _tpl("reader.html")
        assert '<div class="page-header reader-header">' in reader
        assert 'class="page-header-subtitle"' in reader

    def test_settings_uses_flash_classes_exclusively(self):
        settings_tpl = _tpl("settings.html")
        assert re.search(r'class="[^"]*\balert(?:-|\b)', settings_tpl) is None, (
            "settings.html must use .flash* classes instead of .alert*"
        )
        assert "flash flash-warn" in settings_tpl
        assert "flash flash-ok" in settings_tpl

    def test_no_landing_only_button_classes_remain(self):
        assert ".btn-landing-primary" not in STYLE_CSS
        assert ".btn-landing-secondary" not in STYLE_CSS
        for tpl_name in ("landing.html", "pricing.html"):
            text = _tpl(tpl_name)
            assert "btn-landing-primary" not in text
            assert "btn-landing-secondary" not in text

    def test_all_dialog_backdrops_use_shared_token(self):
        assert "--backdrop:" in STYLE_CSS
        for sel in (".reader-shortcuts::backdrop", ".reader-compose::backdrop", ".fe-dialog::backdrop"):
            m = re.search(re.escape(sel) + r"\s*\{([^}]*)\}", STYLE_CSS)
            assert m, f"Missing {sel} rule"
            assert "var(--backdrop)" in m.group(1), f"Backdrop rule does not use var(--backdrop): {m.group(0)}"

    def test_no_static_inline_style_overrides_remain(self):
        # Only dynamic visibility toggles (display: none / template expressions) are allowed
        allowed = re.compile(r'style="(display:\s*none;?|\{\{[^}]+\}\}|\$\{[^}]+\})"')
        offenders = []
        for path in sorted(TEMPLATES_DIR.glob("*.html")):
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(r'style="[^"]*"', text):
                if not allowed.fullmatch(m.group(0)):
                    offenders.append(f"{path.name}: {m.group(0)}")
        for m in re.finditer(r'style="[^"]*"', APP_JS):
            if not allowed.fullmatch(m.group(0)):
                offenders.append(f"static/js/app.js: {m.group(0)}")
        assert offenders == [], f"Static inline style overrides remain: {offenders}"

    def test_echoes_and_queue_badges_use_title_case_and_neutral_destinations(self):
        echoes = _tpl("echoes.html")
        assert ">Review<" in echoes
        assert ">Auto-Queue<" in echoes
        assert ">Digest<" in echoes
        assert ">REVIEW<" not in echoes
        assert ">AUTO-QUEUE<" not in echoes
        assert ">DIGEST<" not in echoes
        # Destination pills in echoes.html should be neutral .badge (not badge-green/badge-red)
        assert '<span class="badge badge-green">Email</span>' not in echoes
        assert '<span class="badge badge-green">Micro.blog</span>' not in echoes

        queue = _tpl("queue.html")
        assert "{{ post.status | title }}" in queue
        assert "{{ post.status | upper }}" not in queue

        history = _tpl("history.html")
        assert ">Pending<" in history or ">Posted<" in history
        assert ">POSTED<" not in history
        assert ">FAILED<" not in history

        dashboard = _tpl("dashboard.html")
        assert ">POSTED<" not in dashboard
        assert ">FAILED<" not in dashboard
