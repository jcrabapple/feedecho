"""Error-handler coverage: global 500 handler + 403 detail passthrough.

Covers the review-gate gaps on the error-handling audit PR (#18): the
global @app.exception_handler(Exception) (finding 1.1) previously had no
committed test exercising an unhandled non-HTTPException route, and
forbidden_handler's exc.detail passthrough (finding 1.3) was untested.
"""

import pathlib
import re
import tempfile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app as app_module
import database

BOOM_PATH = "/_test/unhandled-boom"
FORBIDDEN_PATH = "/_test/forbidden-detail"


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(database, "DB_PATH", str(pathlib.Path(tmp) / "test.db"))

    @app_module.app.get(BOOM_PATH)
    def _boom():
        raise ValueError("synthetic unhandled failure")

    @app_module.app.get(FORBIDDEN_PATH)
    def _forbidden_detail():
        raise HTTPException(status_code=403, detail="Custom forbidden reason")

    # raise_server_exceptions=False: ServerErrorMiddleware runs the custom
    # Exception handler, sends its response, then re-raises — the TestClient
    # must suppress that re-raise for the test to see the 500 response.
    with TestClient(app_module.app, raise_server_exceptions=False) as c:
        yield c

    # Remove the synthetic routes so other test files see an unchanged router.
    app_module.app.router.routes = [
        r
        for r in app_module.app.router.routes
        if getattr(r, "path", "") not in (BOOM_PATH, FORBIDDEN_PATH)
    ]


def test_unhandled_exception_returns_branded_500_json(client):
    r = client.get(BOOM_PATH, headers={"accept": "application/json"})
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error"}


def test_unhandled_exception_returns_branded_500_html(client):
    r = client.get(BOOM_PATH, headers={"accept": "text/html"})
    assert r.status_code == 500
    assert "Something went wrong" in r.text
    assert "FeedEcho" in r.text  # branded page, not Starlette's bare default


def test_httpexception_not_shadowed_by_exception_handler(client):
    # Starlette resolves handlers by walking the raised exception's MRO, so
    # a route-raised HTTPException keeps its own status/detail even though
    # an Exception handler is registered — this pins that resolution order.
    r = client.get(FORBIDDEN_PATH, headers={"accept": "application/json"})
    assert r.status_code == 403
    assert r.json() == {"detail": "Custom forbidden reason"}


def test_forbidden_handler_renders_custom_detail_html(client):
    r = client.get(FORBIDDEN_PATH, headers={"accept": "text/html"})
    assert r.status_code == 403
    assert "Custom forbidden reason" in r.text


# ── Content-negotiated HTTP error handling & recovery actions ────────────────

BAD_REQUEST_PATH = "/_test/bad-request"
PAYMENT_REQUIRED_PATH = "/_test/payment-required"
CONFLICT_PATH = "/_test/conflict"

BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


@pytest.fixture()
def error_client(monkeypatch):
    import settings

    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(database, "DB_PATH", str(pathlib.Path(tmp) / "err.db"))
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    database.init_db()

    @app_module.app.get(BAD_REQUEST_PATH)
    def _bad_request():
        raise HTTPException(status_code=400, detail="Invalid input value")

    @app_module.app.get(PAYMENT_REQUIRED_PATH)
    def _payment_required():
        raise HTTPException(status_code=402, detail="Upgrade required for this feature")

    @app_module.app.get(FORBIDDEN_PATH)
    def _forbidden():
        raise HTTPException(status_code=403, detail="Access denied")

    @app_module.app.get(CONFLICT_PATH)
    def _conflict():
        raise HTTPException(status_code=409, detail="Post is already sending")

    @app_module.app.get(BOOM_PATH)
    def _boom():
        raise RuntimeError("synthetic boom")

    with TestClient(app_module.app, raise_server_exceptions=False) as c:
        yield c

    synthetic = {
        BAD_REQUEST_PATH,
        PAYMENT_REQUIRED_PATH,
        FORBIDDEN_PATH,
        CONFLICT_PATH,
        BOOM_PATH,
    }
    app_module.app.router.routes = [
        r for r in app_module.app.router.routes if getattr(r, "path", "") not in synthetic
    ]


@pytest.mark.parametrize(
    "path,status,expected_detail",
    [
        (BAD_REQUEST_PATH, 400, "Invalid input value"),
        (PAYMENT_REQUIRED_PATH, 402, "Upgrade required for this feature"),
        (FORBIDDEN_PATH, 403, "Access denied"),
        ("/_test/definitely-missing-route", 404, "Not Found"),
        (CONFLICT_PATH, 409, "Post is already sending"),
        (BOOM_PATH, 500, "Internal server error"),
    ],
)
def test_content_negotiation_html_vs_json(error_client, path, status, expected_detail):
    # Browser Accept header -> styled HTML inside FeedEcho layout
    html_resp = error_client.get(path, headers={"accept": BROWSER_ACCEPT})
    assert html_resp.status_code == status
    assert "text/html" in html_resp.headers["content-type"]
    assert "FeedEcho" in html_resp.text
    assert 'class="error-page"' in html_resp.text
    assert "Go back" in html_resp.text
    if status == 404:
        assert "Page not found." in html_resp.text
    elif status == 500:
        assert "Something went wrong" in html_resp.text
    else:
        assert expected_detail in html_resp.text

    # Explicit application/json -> JSON response with matching status & detail
    json_resp = error_client.get(path, headers={"accept": "application/json"})
    assert json_resp.status_code == status
    assert "application/json" in json_resp.headers["content-type"]
    assert json_resp.json() == {"detail": expected_detail}

    # Default fetch()/API client Accept: */* -> JSON response
    wildcard_resp = error_client.get(path, headers={"accept": "*/*"})
    assert wildcard_resp.status_code == status
    assert "application/json" in wildcard_resp.headers["content-type"]
    assert wildcard_resp.json() == {"detail": expected_detail}


@pytest.mark.parametrize(
    "accept_header,expect_html",
    [
        ("text/html", True),
        (BROWSER_ACCEPT, True),
        ("text/html, application/json;q=0.9", True),
        ("text/html, application/json", True),
        ("application/json, text/html", False),
        ("application/json, text/html;q=0.9", False),
        ("text/html;q=0.5, application/json;q=0.8", False),
        ("text/html;q=0", False),
        ("application/json", False),
        ("*/*", False),
        ("", False),
    ],
)
def test_accept_header_precedence(error_client, accept_header, expect_html):
    headers = {"accept": accept_header} if accept_header else {}
    r = error_client.get(BAD_REQUEST_PATH, headers=headers)
    assert r.status_code == 400
    if expect_html:
        assert "text/html" in r.headers["content-type"]
    else:
        assert "application/json" in r.headers["content-type"]
        assert r.json() == {"detail": "Invalid input value"}


def test_500_page_shows_retry_back_dashboard_and_request_id(error_client):
    r = error_client.get(
        BOOM_PATH,
        headers={
            "accept": BROWSER_ACCEPT,
            "x-request-id": "req-500-trace-42",
            "referer": "http://testserver/feeds",
        },
    )
    assert r.status_code == 500
    assert r.headers.get("x-request-id") == "req-500-trace-42"
    assert "Retry" in r.text
    assert 'href="/feeds"' in r.text
    assert "Go back" in r.text
    assert "Back to dashboard" in r.text
    assert "req-500-trace-42" in r.text


def test_402_page_shows_upgrade_link_billing_enabled_and_disabled(error_client, monkeypatch):
    import security
    import settings

    # Single mode never advertises billing UI even if BILLING_ENABLED is set.
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    r_single = error_client.get(PAYMENT_REQUIRED_PATH, headers={"accept": BROWSER_ACCEPT})
    assert r_single.status_code == 402
    assert 'href="/pricing"' in r_single.text
    assert 'href="/settings#billing"' not in r_single.text

    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 48)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    with database.get_db() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (id, email, password_hash, email_verified, plan)"
            " VALUES (101, 'err402@example.com', 'x', 1, 'paid')"
        )
    error_client.cookies.set(
        "feedecho_session", security.sign_session(101, "err402@example.com")
    )
    try:
        r_billing = error_client.get(PAYMENT_REQUIRED_PATH, headers={"accept": BROWSER_ACCEPT})
        assert r_billing.status_code == 402
        assert 'href="/settings#billing"' in r_billing.text
        assert "Upgrade plan" in r_billing.text
        assert "Go back" in r_billing.text

        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_pricing = error_client.get(PAYMENT_REQUIRED_PATH, headers={"accept": BROWSER_ACCEPT})
        assert r_pricing.status_code == 402
        assert 'href="/pricing"' in r_pricing.text
        assert "Upgrade plan" in r_pricing.text
    finally:
        error_client.cookies.clear()


def test_referer_validation_allows_same_origin_and_blocks_open_redirects(error_client):
    # Same-origin referrer -> rendered as relative href
    r_ok = error_client.get(
        BAD_REQUEST_PATH,
        headers={
            "accept": BROWSER_ACCEPT,
            "referer": "http://testserver/feeds?page=2",
        },
    )
    assert r_ok.status_code == 400
    assert 'href="/feeds?page=2"' in r_ok.text

    # Cross-origin, javascript:, protocol-relative, and backslash referrers rejected
    for bad_referer in [
        "https://evil.example/phish",
        "javascript:alert(1)",
        "http://testserver//evil.example/path",
        "http://testserver/\\evil.example",
        "http://user:pass@testserver/feeds",
    ]:
        r_bad = error_client.get(
            BAD_REQUEST_PATH,
            headers={"accept": BROWSER_ACCEPT, "referer": bad_referer},
        )
        assert r_bad.status_code == 400
        assert "evil.example" not in r_bad.text
        assert "javascript:" not in r_bad.text
        assert "window.history.back()" in r_bad.text


def test_browser_form_errors_render_html_for_feeds_opml_and_edit(error_client):
    # Seed a feed for the edit test
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (name, url, poll_interval) VALUES (?, ?, ?)",
            ("Existing Feed", "https://example.com/feed.xml", 15),
        )

    # 1. Malformed URL on POST /api/feeds
    r_add = error_client.post(
        "/api/feeds",
        data={"name": "Bad", "url": "ftp://example.com/feed.xml"},
        headers={"accept": BROWSER_ACCEPT, "referer": "http://testserver/feeds"},
    )
    assert r_add.status_code == 400
    assert "text/html" in r_add.headers["content-type"]
    assert "http://" in r_add.text
    assert 'href="/feeds"' in r_add.text
    assert "Go back" in r_add.text

    # Same endpoint with Accept: application/json stays JSON
    r_add_json = error_client.post(
        "/api/feeds",
        data={"name": "Bad", "url": "ftp://example.com/feed.xml"},
        headers={"accept": "application/json"},
    )
    assert r_add_json.status_code == 400
    assert "detail" in r_add_json.json()

    # 2. Invalid/oversized OPML on POST /api/feeds/opml
    r_opml = error_client.post(
        "/api/feeds/opml",
        files={"file": ("bad.opml", b"not xml at all", "text/xml")},
        headers={"accept": BROWSER_ACCEPT, "referer": "http://testserver/feeds"},
    )
    assert r_opml.status_code == 400
    assert "text/html" in r_opml.headers["content-type"]
    assert 'href="/feeds"' in r_opml.text
    assert "Go back" in r_opml.text

    # 3. Blank feed name on POST /api/feeds/{feed_id}/edit
    r_edit = error_client.post(
        "/api/feeds/1/edit",
        data={"name": "   ", "url": "https://example.com/feed.xml", "poll_interval": "15"},
        headers={"accept": BROWSER_ACCEPT, "referer": "http://testserver/feeds"},
    )
    assert r_edit.status_code == 400
    assert "text/html" in r_edit.headers["content-type"]
    assert "Feed name is required" in r_edit.text
    assert 'href="/feeds"' in r_edit.text
    assert "Go back" in r_edit.text


@pytest.mark.multi
def test_reader_402_renders_html_for_browser_and_json_for_api(monkeypatch, tmp_path):
    import scheduler
    import security
    import settings

    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "reader-402.db")
    monkeypatch.setattr(scheduler, "check_all_feeds", lambda: None)
    database.init_db()
    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, plan) VALUES (?, ?, '', 'free')",
            (21, "free@example.com"),
        )

    with TestClient(app_module.app) as c:
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        c.cookies.set("feedecho_session", security.sign_session(21, "free@example.com"))

        r_html = c.get(
            "/reader",
            headers={"accept": BROWSER_ACCEPT, "referer": "http://testserver/"},
        )
        assert r_html.status_code == 402
        assert "text/html" in r_html.headers["content-type"]
        assert "The RSS reader requires a paid plan" in r_html.text
        assert 'href="/settings#billing"' in r_html.text
        assert "Upgrade plan" in r_html.text
        assert "Go back" in r_html.text

        r_json = c.get("/reader", headers={"accept": "application/json"})
        assert r_json.status_code == 402
        assert r_json.json() == {"detail": "The RSS reader requires a paid plan"}


def test_settings_smtp_test_form_wired_for_inline_fetch(error_client):
    r = error_client.get("/settings", headers={"accept": BROWSER_ACCEPT})
    assert r.status_code == 200
    assert 'action="/api/settings/smtp/test"' in r.text
    assert 'onsubmit="testSmtp(this, event); return false;"' in r.text


def _seed_trial_user_cookie(client, monkeypatch, user_id: int, email: str):
    import security
    import settings

    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 48)
    with database.get_db() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (id, email, password_hash, email_verified, plan)"
            " VALUES (?, ?, 'x', 1, 'trial')",
            (user_id, email),
        )
    client.cookies.set("feedecho_session", security.sign_session(user_id, email))


def test_accounts_plan_limit_shows_upgrade_link_and_non_plan_omits_it(error_client, monkeypatch):
    import plans
    import settings

    uid = 201
    _seed_trial_user_cookie(error_client, monkeypatch, uid, "acct-cap@example.com")
    cap = plans.limit_for("trial", "max_destinations")
    assert cap > 0
    with database.get_db() as db:
        for i in range(cap):
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id) VALUES (?, ?, ?)",
                (f"Dest {i}", f"dest{i}@example.com", uid),
            )

    try:
        # Plan-limit error with billing enabled -> /settings#billing
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_billing = error_client.post(
            "/api/email-accounts",
            data={"name": "Over Cap", "email": "overcap@example.com"},
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_billing.status_code == 200
        assert 'class="alert alert-error alert-next-step"' in r_billing.text
        assert 'class="alert-action-link"' in r_billing.text
        assert 'href="/settings#billing"' in r_billing.text
        assert "Upgrade plan" in r_billing.text

        # Plan-limit error with billing disabled -> /pricing
        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_pricing = error_client.post(
            "/api/email-accounts",
            data={"name": "Over Cap", "email": "overcap@example.com"},
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_pricing.status_code == 200
        assert 'class="alert alert-error alert-next-step"' in r_pricing.text
        assert 'href="/pricing"' in r_pricing.text
        assert "Upgrade plan" in r_pricing.text

        # Non-plan validation error -> plain alert, no upgrade link
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_non_plan = error_client.post(
            "/api/email-accounts",
            data={"name": "Bad", "email": "not-an-email"},
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_non_plan.status_code == 200
        assert '<div class="alert alert-error" role="alert">' in r_non_plan.text
        assert "Upgrade plan" not in r_non_plan.text
    finally:
        error_client.cookies.clear()


def test_echoes_deeplink_feed_cap_shows_upgrade_link_and_non_plan_omits_it(error_client, monkeypatch):
    import plans
    import settings

    uid = 202
    _seed_trial_user_cookie(error_client, monkeypatch, uid, "echo-cap@example.com")
    cap = plans.limit_for("trial", "max_feeds")
    assert cap > 0
    with database.get_db() as db:
        for i in range(cap):
            db.execute(
                "INSERT INTO feeds (name, url, poll_interval, user_id) VALUES (?, ?, 30, ?)",
                (f"Feed {i}", f"https://example.com/feed-{i}.xml", uid),
            )

    monkeypatch.setattr(app_module, "_resolve_feed_url", lambda url: url)

    try:
        # Non-plan invalid URL error -> plain alert, no upgrade link
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_bad_url = error_client.get(
            "/echoes/new?feed=ftp://example.com/bad.xml",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_bad_url.status_code == 200
        assert '<div class="alert alert-error" role="alert">' in r_bad_url.text
        assert "Upgrade plan" not in r_bad_url.text

        # Feed-cap deeplink -> upgrade link to /settings#billing when billing enabled
        monkeypatch.setattr(app_module, "validate_url", lambda url: url)
        r_billing = error_client.get(
            "/echoes/new?feed=https://example.com/over-cap.xml",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_billing.status_code == 200
        assert 'class="alert alert-error alert-next-step"' in r_billing.text
        assert 'class="alert-action-link"' in r_billing.text
        assert 'href="/settings#billing"' in r_billing.text
        assert "Upgrade plan" in r_billing.text

        # Feed-cap deeplink -> upgrade link to /pricing when billing disabled
        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_pricing = error_client.get(
            "/echoes/new?feed=https://example.com/over-cap.xml",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_pricing.status_code == 200
        assert 'class="alert alert-error alert-next-step"' in r_pricing.text
        assert 'href="/pricing"' in r_pricing.text
        assert "Upgrade plan" in r_pricing.text
    finally:
        error_client.cookies.clear()


def test_feeds_opml_cap_summary_upgrade_link(error_client, monkeypatch):
    import settings

    # Single mode falls back to /pricing even if BILLING_ENABLED is True.
    monkeypatch.setattr(settings, "MULTI", False)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    r_single = error_client.get(
        "/feeds?imported=1&duplicate=0&invalid=0&capped=2",
        headers={"accept": BROWSER_ACCEPT},
    )
    assert r_single.status_code == 200
    assert 'skipped by plan cap. <a href="/pricing">Upgrade plan</a>' in r_single.text
    assert 'href="/settings#billing"' not in r_single.text

    # Zero-capped and malformed non-numeric capped omit the upgrade link in the summary.
    r_zero = error_client.get(
        "/feeds?imported=2&duplicate=0&invalid=0&capped=0",
        headers={"accept": BROWSER_ACCEPT},
    )
    assert r_zero.status_code == 200
    assert "0 skipped by plan cap." in r_zero.text
    zero_summary = re.search(r"<p[^>]*>\s*Import summary:.*?</p>", r_zero.text, re.S)
    assert zero_summary is not None
    assert "Upgrade plan" not in zero_summary.group(0)

    r_bad = error_client.get(
        "/feeds?imported=2&duplicate=0&invalid=0&capped=notanumber",
        headers={"accept": BROWSER_ACCEPT},
    )
    assert r_bad.status_code == 200
    assert "notanumber skipped by plan cap." in r_bad.text
    bad_summary = re.search(r"<p[^>]*>\s*Import summary:.*?</p>", r_bad.text, re.S)
    assert bad_summary is not None
    assert "Upgrade plan" not in bad_summary.group(0)

    # Multi mode toggles between /settings#billing and /pricing.
    uid = 203
    _seed_trial_user_cookie(error_client, monkeypatch, uid, "opml-cap@example.com")
    try:
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_billing = error_client.get(
            "/feeds?imported=1&duplicate=0&invalid=0&capped=3",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_billing.status_code == 200
        assert 'skipped by plan cap. <a href="/settings#billing">Upgrade plan</a>' in r_billing.text

        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_pricing = error_client.get(
            "/feeds?imported=1&duplicate=0&invalid=0&capped=3",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_pricing.status_code == 200
        assert 'skipped by plan cap. <a href="/pricing">Upgrade plan</a>' in r_pricing.text
    finally:
        error_client.cookies.clear()


def test_oauth_plan_limit_shows_upgrade_link_and_ordinary_oauth_error_omits_it(
    error_client, monkeypatch
):
    import plans
    import settings
    import tumblr

    uid = 204
    _seed_trial_user_cookie(error_client, monkeypatch, uid, "oauth-cap@example.com")
    cap = plans.limit_for("trial", "max_destinations")
    assert cap > 0
    with database.get_db() as db:
        for i in range(cap):
            db.execute(
                "INSERT INTO email_accounts (name, email, user_id) VALUES (?, ?, ?)",
                (f"OAuth Dest {i}", f"oauthdest{i}@example.com", uid),
            )

    try:
        # Ordinary OAuth failures omit the Upgrade plan CTA.
        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_masto_denied = error_client.get(
            "/oauth/callback?error=access_denied",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_masto_denied.status_code == 400
        assert "OAuth failed" in r_masto_denied.text
        assert "Upgrade plan" not in r_masto_denied.text

        r_tumblr_denied = error_client.get(
            "/oauth/tumblr/callback?error=access_denied",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_tumblr_denied.status_code == 400
        assert "OAuth failed" in r_tumblr_denied.text
        assert "Upgrade plan" not in r_tumblr_denied.text

        # Mastodon OAuth callback hitting destination cap.
        monkeypatch.setattr(
            app_module,
            "_validate_oauth_callback",
            lambda *args, **kwargs: ("https://mastodon.example", uid),
        )
        monkeypatch.setattr(
            app_module, "exchange_code", lambda instance, code: {"access_token": "tok"}
        )
        monkeypatch.setattr(
            app_module,
            "verify_credentials",
            lambda instance, token: {"display_name": "Alice", "username": "alice"},
        )

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_masto_billing = error_client.get(
            "/oauth/callback?code=ok&state=ok",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_masto_billing.status_code == 400
        assert "OAuth failed" in r_masto_billing.text
        assert 'href="/settings#billing" class="error-action-primary">Upgrade plan</a>' in r_masto_billing.text

        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_masto_pricing = error_client.get(
            "/oauth/callback?code=ok&state=ok",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_masto_pricing.status_code == 400
        assert 'href="/pricing" class="error-action-primary">Upgrade plan</a>' in r_masto_pricing.text

        # Tumblr OAuth callback hitting destination cap.
        monkeypatch.setattr(
            app_module,
            "_validate_oauth_callback",
            lambda *args, **kwargs: (tumblr.OAUTH_STATE_PROVIDER, uid),
        )
        monkeypatch.setattr(
            tumblr, "exchange_code", lambda code, cb: {"access_token": "t-tok", "refresh_token": ""}
        )
        monkeypatch.setattr(
            tumblr,
            "fetch_user_blogs",
            lambda token: (
                "tuser",
                [{"name": "My Blog", "uuid": "blog-uuid-1", "url": "https://myblog.tumblr.com"}],
            ),
        )

        monkeypatch.setattr(settings, "BILLING_ENABLED", True)
        r_tumblr_billing = error_client.get(
            "/oauth/tumblr/callback?code=ok&state=ok",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_tumblr_billing.status_code == 400
        assert "OAuth failed" in r_tumblr_billing.text
        assert 'href="/settings#billing" class="error-action-primary">Upgrade plan</a>' in r_tumblr_billing.text

        monkeypatch.setattr(settings, "BILLING_ENABLED", False)
        r_tumblr_pricing = error_client.get(
            "/oauth/tumblr/callback?code=ok&state=ok",
            headers={"accept": BROWSER_ACCEPT},
        )
        assert r_tumblr_pricing.status_code == 400
        assert 'href="/pricing" class="error-action-primary">Upgrade plan</a>' in r_tumblr_pricing.text
    finally:
        error_client.cookies.clear()


