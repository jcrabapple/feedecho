"""Tests for Gmail dot-trick email normalization on registration."""

import pytest
from fastapi.testclient import TestClient

import app
import auth
import settings


def test_normalize_email_strips_gmail_dots():
    assert auth._normalize_email("  J.Doe+tag@Gmail.com ") == "jdoe+tag@gmail.com"
    assert auth._normalize_email("a.b.c@googlemail.com") == "abc@googlemail.com"
    assert auth._normalize_email("first.last@example.com") == "first.last@example.com"


@pytest.mark.multi
def test_register_rejects_gmail_dot_trick_duplicate(db_tmp, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "STATE_SECRET", "test-state-secret-0123456789abcdef")
    with TestClient(app.app) as client:
        r1 = client.post(
            "/register",
            data={
                "email": "bot.test.user@gmail.com",
                "password": "correct-horse-battery",
                "confirm": "correct-horse-battery",
            },
            follow_redirects=False,
        )
        assert r1.status_code == 302

        r2 = client.post(
            "/register",
            data={
                "email": "b.o.t.t.e.s.t.u.s.e.r@gmail.com",
                "password": "correct-horse-battery",
                "confirm": "correct-horse-battery",
            },
            follow_redirects=False,
        )
        assert r2.status_code == 200
        assert "An account with that email already exists." in r2.text
