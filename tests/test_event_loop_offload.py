"""Regression tests for offloading synchronous DB, DNS, render, and import I/O.

Verifies:
1. AST audit: zero `async def` routes, middleware methods, or exception handlers
   in `app.py` invoke blocking DB, DNS, import, or template-rendering helpers
   directly on the asyncio event loop.
2. `AuthMiddleware._multi` performs at most one threadpool hop and one
   `get_db()` call per authenticated multi-tenant request (including pending-
   card checks).
3. `POST /forgot-password` runs in a worker thread via `BackgroundTasks`
   without raising `RuntimeError: no running event loop`.
4. Under a single-worker Uvicorn server, a 250 ms synchronous stall inside
   `add_account`, `import_all`, or `AuthMiddleware._multi` does not stall
   concurrent `/healthz` probes.
"""

from __future__ import annotations

import ast
import asyncio
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
import auth
import database
import plans
import security
import settings


_APP_PATH = Path(__file__).resolve().parent.parent / "app.py"

_DIRECT_BLOCKING_CALLS = frozenset(
    {
        "get_db",
        "validate_url",
        "validate_outbound_url",
        "import_data",
        "render",
        "_render_settings",
        "_require_admin",
        "_account_deletion_hooks",
        "_session_user",
        "_pending_card",
        "peek_token",
    }
)

_OFFLOAD_FUNCS = frozenset({"to_thread", "run_sync", "run_in_threadpool"})


def _direct_blocking_calls_in_async(node: ast.AsyncFunctionDef) -> set[str]:
    """Return any blocking function names called directly (not via offload)."""
    found: set[str] = set()

    def walk(cur: ast.AST) -> None:
        if isinstance(cur, ast.Call):
            func_name = (
                cur.func.id
                if isinstance(cur.func, ast.Name)
                else cur.func.attr
                if isinstance(cur.func, ast.Attribute)
                else None
            )
            if func_name in _OFFLOAD_FUNCS:
                return  # offloaded to worker thread; skip arguments/subtree
            if func_name in _DIRECT_BLOCKING_CALLS:
                found.add(func_name)
        for child in ast.iter_child_nodes(cur):
            walk(child)

    walk(node)
    return found


def test_ast_no_async_route_or_middleware_blocks_event_loop():
    """Zero async def routes, middleware methods, or exception handlers may
    call blocking DB, DNS, import, or render helpers directly on the loop."""
    tree = ast.parse(_APP_PATH.read_text(), filename=str(_APP_PATH))
    offenders: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        direct = _direct_blocking_calls_in_async(node)
        if direct:
            offenders.append(f"{node.name} (L{node.lineno}): {sorted(direct)}")

    assert not offenders, (
        "Blocking calls executed directly on the asyncio event loop:\n  "
        + "\n  ".join(offenders)
    )


def test_ast_pure_sync_and_auth_routes_are_plain_def():
    """All zero-await blocking routes and auth page/forgot routes must be `def`."""
    expected_def_routes = {
        "login_page",
        "register_page",
        "forgot_page",
        "forgot_submit",
        "reset_page",
        "dashboard",
        "verify_email",
        "admin_page",
        "feeds_page",
        "accounts_page",
        "echoes_page",
        "history_page",
        "reader_page",
        "howto_page",
        "about_page",
        "terms_page",
        "privacy_page",
        "pricing_page",
        "settings_page",
        "add_account",
        "toggle_booster",
        "delete_account",
        "add_email_account",
        "delete_email_account",
        "save_smtp_settings",
        "save_retry_notify_settings",
        "save_alt_text_settings",
        "delete_feed",
        "pause_feed",
        "retry_post",
        "give_up_post",
        "add_echo",
        "toggle_echo",
        "toggle_echo_booster",
        "edit_echo",
        "delete_echo",
    }

    tree = ast.parse(_APP_PATH.read_text(), filename=str(_APP_PATH))
    async_names = {
        node.name
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
    }
    sync_names = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }

    still_async = sorted(expected_def_routes & async_names)
    assert not still_async, f"Expected plain `def` routes, still async: {still_async}"
    missing = sorted(expected_def_routes - sync_names)
    assert not missing, f"Expected routes not found as `def`: {missing}"


def test_forgot_password_succeeds_without_running_event_loop(monkeypatch, tmp_path):
    """POST /forgot-password runs in a worker thread via BackgroundTasks and
    never raises `RuntimeError: no running event loop`."""
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(settings, "BASE_URL", "http://testserver")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "forgot.db")
    database.init_db()
    auth._forgot_attempts.clear()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified)"
            " VALUES (11, 'bg@example.com', ?, 1)",
            (security.hash_password("supersecret1"),),
        )

    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "email_sender.send_system_email",
        lambda to, subject, body: sent.append((to, subject, body)),
    )

    with TestClient(app_module.app, raise_server_exceptions=True) as client:
        resp = client.post(
            "/forgot-password",
            data={"email": "bg@example.com"},
            follow_redirects=False,
        )

    assert resp.status_code == 200
    assert len(sent) == 1
    assert sent[0][0] == "bg@example.com"
    assert "/reset-password?token=" in sent[0][2]


@pytest.mark.multi
def test_auth_middleware_multi_single_threadpool_hop_and_single_db_query(
    monkeypatch, tmp_path
):
    """AuthMiddleware._multi executes at most 1 threadpool hop and 1 get_db()
    call per authenticated multi-tenant request, including pending-card checks."""
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "m" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "m" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "multi_auth.db")
    database.init_db()

    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified, plan, trial_ends_at)"
            " VALUES (21, 'active@example.com', ?, 1, 'paid', NULL)",
            (security.hash_password("password123"),),
        )
        db.execute(
            "INSERT INTO users (id, email, password_hash, email_verified, plan, trial_ends_at)"
            " VALUES (22, 'pending@example.com', ?, 1, 'trial', ?)",
            (security.hash_password("password123"), plans.TRIAL_PENDING),
        )

    real_to_thread = asyncio.to_thread
    real_get_db = app_module.get_db

    # Track calls attributed to AuthMiddleware._session_state.
    to_thread_calls: list[str] = []
    db_calls_during_auth = 0
    in_session_state = False

    orig_session_state = app_module.AuthMiddleware._session_state

    def tracked_session_state(request, *, check_pending_card):
        nonlocal in_session_state
        in_session_state = True
        try:
            return orig_session_state(request, check_pending_card=check_pending_card)
        finally:
            in_session_state = False

    def tracked_get_db():
        nonlocal db_calls_during_auth
        if in_session_state:
            db_calls_during_auth += 1
        return real_get_db()

    async def tracked_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(
        app_module.AuthMiddleware, "_session_state", staticmethod(tracked_session_state)
    )
    monkeypatch.setattr(app_module, "get_db", tracked_get_db)
    monkeypatch.setattr(asyncio, "to_thread", tracked_to_thread)

    active_cookie = security.sign_session(21, "active@example.com", epoch=0)
    pending_cookie = security.sign_session(22, "pending@example.com", epoch=0)

    client = TestClient(app_module.app)

    # 1. Active user hitting a protected API route
    to_thread_calls.clear()
    db_calls_during_auth = 0
    resp = client.get(
        "/api/export",
        cookies={"feedecho_session": active_cookie},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert to_thread_calls == ["tracked_session_state"]
    assert db_calls_during_auth == 1

    # 2. Pending-card user hitting a gated route -> 302 to /settings#billing
    to_thread_calls.clear()
    db_calls_during_auth = 0
    resp = client.get(
        "/feeds",
        cookies={"feedecho_session": pending_cookie},
        headers={"accept": "text/html"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/settings#billing"
    assert to_thread_calls == ["tracked_session_state"]
    assert db_calls_during_auth == 1


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_single_worker_uvicorn_healthz_responsive_under_250ms_sync_delay(tmp_path):
    """Single-worker Uvicorn /healthz stays responsive (< 15 ms max) while
    add_account, import_all, and AuthMiddleware._multi execute 250 ms sync stalls."""
    port = _free_port()
    db_path = tmp_path / "bench.db"
    harness = tmp_path / "run_bench_server.py"
    harness.write_text(
        f"""
import os
import time

os.environ["FEEDECHO_MODE"] = "multi"
os.environ["FEEDECHO_SESSION_SECRET"] = "b" * 40
os.environ["FEEDECHO_STATE_SECRET"] = "b" * 40
os.environ["FEEDECHO_ALLOW_SQLITE_FALLBACK"] = "1"
os.environ["FEEDECHO_DB_PATH"] = {str(db_path)!r}

import database
import import_export
import security
import uvicorn
import app as app_module

database.init_db()
with database.get_db() as db:
    db.execute(
        "INSERT OR IGNORE INTO users (id, email, password_hash, email_verified, plan)"
        " VALUES (1, 'bench@example.com', ?, 1, 'paid')",
        (security.hash_password("benchpass123"),),
    )

# Inject a 250 ms synchronous delay into DNS validation (add_account),
# bulk import (import_all), and AuthMiddleware._session_state (when header set).
_orig_validate = app_module.validate_url
def _slow_validate(url):
    time.sleep(0.25)
    return _orig_validate(url)
app_module.validate_url = _slow_validate

_orig_import_data = import_export.import_data
def _slow_import_data(db, uid, payload):
    time.sleep(0.25)
    return _orig_import_data(db, uid, payload)
import_export.import_data = _slow_import_data

_orig_session_state = app_module.AuthMiddleware._session_state
def _slow_session_state(request, *, check_pending_card):
    if request.headers.get("x-bench-delay") == "1":
        time.sleep(0.25)
    return _orig_session_state(request, check_pending_card=check_pending_card)
app_module.AuthMiddleware._session_state = staticmethod(_slow_session_state)

uvicorn.run(
    app_module.app,
    host="127.0.0.1",
    port={port},
    log_level="error",
    access_log=False,
)
"""
    )

    repo_root = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.Popen(
        [sys.executable, str(harness)],
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        # Wait for server to come up
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"{base_url}/healthz", timeout=1.0)
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            out, err = proc.communicate(timeout=2)
            pytest.fail(f"Uvicorn did not start: {out!r} {err!r}")

        # Build a valid session cookie matching the subprocess secret
        orig_secret = settings.SESSION_SECRET
        settings.SESSION_SECRET = "b" * 40
        try:
            cookie = security.sign_session(1, "bench@example.com", epoch=0)
        finally:
            settings.SESSION_SECRET = orig_secret

        cookies = {"feedecho_session": cookie}

        async def measure_scenario(slow_coro_factory):
            async with (
                httpx.AsyncClient(base_url=base_url, cookies=cookies, timeout=5.0) as slow_client,
                httpx.AsyncClient(base_url=base_url, timeout=5.0) as health_client,
            ):
                # Warm up the dedicated /healthz keep-alive connection
                for _ in range(3):
                    assert (await health_client.get("/healthz")).status_code == 200

                latencies_ms: list[float] = []
                done = asyncio.Event()

                async def run_slow():
                    try:
                        return await slow_coro_factory(slow_client)
                    finally:
                        done.set()

                async def poll_healthz():
                    while not done.is_set():
                        t0 = time.perf_counter()
                        r = await health_client.get("/healthz")
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        assert r.status_code == 200
                        latencies_ms.append(dt_ms)
                        await asyncio.sleep(0.015)

                slow_resp, _ = await asyncio.gather(run_slow(), poll_healthz())
                return slow_resp, latencies_ms

        # Warm up Jinja template compilation before benchmarking
        with httpx.Client(base_url=base_url, cookies=cookies, timeout=5.0) as warm:
            assert warm.get("/settings").status_code == 200

        # Scenario 1: add_account with 250 ms sync DNS delay
        resp1, lats1 = asyncio.run(
            measure_scenario(
                lambda c: c.post(
                    "/api/accounts",
                    data={
                        "name": "SlowMasto",
                        "instance": "https://127.0.0.1",
                        "access_token": "tok",
                    },
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                )
            )
        )
        assert resp1.status_code in (200, 302, 303, 400)
        assert lats1 and max(lats1) < 15.0, f"add_account stalled /healthz: max={max(lats1):.2f}ms"

        # Scenario 2: import_all with 250 ms sync import_data delay
        export_bytes = json.dumps(
            {"version": 1, "feeds": [], "accounts": [], "echoes": []}
        ).encode("utf-8")
        resp2, lats2 = asyncio.run(
            measure_scenario(
                lambda c: c.post(
                    "/api/import",
                    files={"file": ("export.json", export_bytes, "application/json")},
                    follow_redirects=False,
                )
            )
        )
        assert resp2.status_code == 200
        assert lats2 and max(lats2) < 15.0, f"import_all stalled /healthz: max={max(lats2):.2f}ms"

        # Scenario 3: AuthMiddleware._multi with 250 ms sync DB delay
        resp3, lats3 = asyncio.run(
            measure_scenario(
                lambda c: c.get(
                    "/api/export",
                    headers={"x-bench-delay": "1"},
                    follow_redirects=False,
                )
            )
        )
        assert resp3.status_code == 200
        assert lats3 and max(lats3) < 15.0, f"AuthMiddleware._multi stalled /healthz: max={max(lats3):.2f}ms"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
