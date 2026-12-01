"""Tests for Cloudflare Turnstile signup protection and scoped CSP."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app
import auth
import settings


@pytest.mark.multi
def test_turnstile_disabled_by_default(db_tmp, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef")
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")

    with TestClient(app.app) as client:
        r = client.get("/register")
        assert r.status_code == 200
        assert "cf-turnstile" not in r.text
        assert "frame-src 'none'" in r.headers.get("Content-Security-Policy", "")


@pytest.mark.multi
def test_turnstile_enabled_renders_widget_and_scopes_csp(db_tmp, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef")
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "1x00000000000000000000AA")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "1x0000000000000000000000000000000AA")

    with TestClient(app.app) as client:
        reg = client.get("/register")
        assert reg.status_code == 200
        assert 'data-sitekey="1x00000000000000000000AA"' in reg.text
        assert "https://challenges.cloudflare.com/turnstile/v0/api.js" in reg.text
        reg_csp = reg.headers.get("Content-Security-Policy", "")
        assert "frame-src https://challenges.cloudflare.com" in reg_csp
        assert "https://challenges.cloudflare.com" in reg_csp

        login = client.get("/login")
        assert "frame-src 'none'" in login.headers.get("Content-Security-Policy", "")


@pytest.mark.multi
def test_turnstile_blocks_missing_or_failed_token_and_allows_valid(db_tmp, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef")
    monkeypatch.setattr(settings, "TURNSTILE_SITE_KEY", "1x00000000000000000000AA")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "1x0000000000000000000000000000000AA")

    calls = []

    def fake_post(url, data=None, timeout=None):
        calls.append((url, data))
        ok = data.get("response") == "valid-token"
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": ok},
        )

    monkeypatch.setattr(auth.httpx, "post", fake_post)

    with TestClient(app.app) as client:
        r_missing = client.post(
            "/register",
            data={
                "email": "missing@example.com",
                "password": "correct-horse-battery",
                "confirm": "correct-horse-battery",
            },
            follow_redirects=False,
        )
        assert r_missing.status_code == 200
        assert "Please complete the verification challenge." in r_missing.text
        assert 'data-sitekey="1x00000000000000000000AA"' in r_missing.text
        assert len(calls) == 0

        r_bad = client.post(
            "/register",
            data={
                "email": "bad@example.com",
                "password": "correct-horse-battery",
                "confirm": "correct-horse-battery",
                "cf-turnstile-response": "bad-token",
            },
            follow_redirects=False,
        )
        assert r_bad.status_code == 200
        assert "Please complete the verification challenge." in r_bad.text
        assert len(calls) == 1

        r_ok = client.post(
            "/register",
            data={
                "email": "good@example.com",
                "password": "correct-horse-battery",
                "confirm": "correct-horse-battery",
                "cf-turnstile-response": "valid-token",
            },
            follow_redirects=False,
        )
        assert r_ok.status_code == 302
        assert len(calls) == 2
