"""Admin user deletion (v1.53.0): spam-cleanup counterpart to Suspend.

POST /admin/users/{user_id}/delete hard-deletes the user and every owned
row by reusing the self-serve `_hard_delete_user` machinery (D4), with:

- admin gating (_require_admin; single mode 404s via _require_admin)
- self-delete refusal
- last-active-admin guard (same contract as suspend/demote)
- fixed-token confirmation (the form must contain DELETE) — an
  irreversible bulk-data delete needs a deliberate second step beyond one
  click; the typed-email variant from v1.53.0 was replaced because mobile
  autocorrect/autofill mangles random spam addresses so the match never
  landed (2026-09-09 field report)
- billing deletion hooks run first and may VETO (AccountDeletionAbort) so
  a paying customer is never deleted with a live subscription
- every owned row gone afterwards (feeds, echoes, destinations, queued
  posts, posted history, settings, invite claims, the user row itself)
"""

import os

import pytest
from fastapi.testclient import TestClient

import auth
import database
import security
import settings
from app import app

ADMIN_ID = 10
SPAM_ID = 11
OTHER_ADMIN_ID = 12


@pytest.fixture
def multi_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "AUTH_TOKEN", None)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "admin-delete.db")
    database.init_db()
    auth._login_attempts.clear()
    auth._register_attempts.clear()
    with database.get_db() as db:
        db.execute(
            "INSERT INTO users (id, email, password_hash, is_admin)"
            " VALUES (?, 'admin@example.com', '', 1)",
            (ADMIN_ID,),
        )
        db.execute(
            "INSERT INTO users (id, email, password_hash, is_admin)"
            " VALUES (?, 'spam@uberip.com', '', 0)",
            (SPAM_ID,),
        )
        db.execute(
            "INSERT INTO users (id, email, password_hash, is_admin)"
            " VALUES (?, 'second-admin@example.com', '', 1)",
            (OTHER_ADMIN_ID,),
        )
    return settings


def _client(uid, email):
    c = TestClient(app)
    c.cookies.set("feedecho_session", security.sign_session(uid, email))
    return c


def _seed_spam_data(uid):
    """Give the spam account owned rows so the delete provably cascades."""
    with database.get_db() as db:
        db.execute(
            "INSERT INTO feeds (id, user_id, name, url) VALUES (900, ?, 'f', 'https://x.example/rss')",
            (uid,),
        )
        db.execute(
            "INSERT INTO echoes (id, feed_id, user_id, destination_type, destination_id,"
            " template, visibility, filter_keywords, filter_mode, content_warning,"
            " attach_image, enabled)"
            " VALUES (900, 900, ?, 'mastodon', 1, 't', 'public', '', 'exclude', '', 0, 1)",
            (uid,),
        )
        db.execute(
            "INSERT INTO settings (user_id, key, value) VALUES (?, 'k', 'v')",
            (uid,),
        )


class TestAdminDeleteUser:
    def test_delete_removes_user_and_all_owned_rows(self, multi_env):
        _seed_spam_data(SPAM_ID)
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{SPAM_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (SPAM_ID,)).fetchone()["c"] == 0
            assert db.execute("SELECT COUNT(*) c FROM feeds WHERE id = 900").fetchone()["c"] == 0
            assert db.execute("SELECT COUNT(*) c FROM echoes WHERE id = 900").fetchone()["c"] == 0
            assert db.execute("SELECT COUNT(*) c FROM settings WHERE user_id = ?", (SPAM_ID,)).fetchone()["c"] == 0

    def test_confirmation_token_is_required_and_forgiving_of_casing(self, multi_env):
        with _client(ADMIN_ID, "admin@example.com") as c:
            wrong = c.post(
                f"/admin/users/{SPAM_ID}/delete",
                data={"confirm_text": "spam@uberip.com"},
                follow_redirects=False,
            )
            assert wrong.status_code == 400
            missing = c.post(
                f"/admin/users/{SPAM_ID}/delete", data={}, follow_redirects=False
            )
            assert missing.status_code == 400
            # Case-insensitive + trimmed (mobile keyboards capitalize/gap)
            ok = c.post(
                f"/admin/users/{SPAM_ID}/delete",
                data={"confirm_text": "  delete  "},
                follow_redirects=False,
            )
            assert ok.status_code == 302
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (SPAM_ID,)).fetchone()["c"] == 0

    def test_cannot_delete_self(self, multi_env):
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{ADMIN_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 400
        assert "own account" in resp.text
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (ADMIN_ID,)).fetchone()["c"] == 1

    def test_last_admin_cannot_self_delete(self, multi_env):
        """The last-admin protection for DELETE is the self-delete refusal:
        the caller is an admin, so deleting ANOTHER admin always leaves at
        least one admin (themselves). Deleting the final admin is therefore
        only ever a self-delete, which this pins."""
        with database.get_db() as db:
            db.execute("DELETE FROM users WHERE id = ?", (ADMIN_ID,))
            # OTHER_ADMIN_ID is now the only admin
        with _client(OTHER_ADMIN_ID, "second-admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{OTHER_ADMIN_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 400
        assert "own account" in resp.text
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (OTHER_ADMIN_ID,)).fetchone()["c"] == 1

    def test_admin_can_delete_another_admin_when_not_last(self, multi_env):
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{OTHER_ADMIN_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (OTHER_ADMIN_ID,)).fetchone()["c"] == 0

    def test_gating_regular_user_forbidden_and_anonymous_redirects(self, multi_env):
        with database.get_db() as db:
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin) VALUES (99, 'u99@example.com', '', 0)",
            )
        with _client(99, "u99@example.com") as c:
            resp = c.post(
                "/admin/users/99/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 403
        # Anonymous admin-action POSTs are 401 (no session at all —
        # AuthMiddleware rejects before _require_admin's 403 branch).
        with TestClient(app) as c:
            resp = c.post(
                "/admin/users/99/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 401
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = 99").fetchone()["c"] == 1

    def test_unknown_user_404(self, multi_env):
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                "/admin/users/424242/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 404

    def test_billing_veto_aborts_deletion(self, multi_env, monkeypatch):
        """The deletion hooks run before the delete; an AccountDeletionAbort
        (Stripe unreachable, live subscription) must fail closed."""
        import app as app_module

        vetoed = []

        def _veto(uid):
            vetoed.append(uid)
            raise app_module.AccountDeletionAbort("Stripe is unreachable; not deleting a paying customer")

        monkeypatch.setitem(app_module.__dict__, "_account_deletion_hooks", [_veto])
        with database.get_db() as db:
            db.execute(
                "UPDATE users SET plan='paid', stripe_customer_id='cus_X', stripe_subscription_id='sub_X' WHERE id = ?",
                (SPAM_ID,),
            )
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{SPAM_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 400
        assert "not deleting" in resp.text
        assert vetoed == [SPAM_ID]
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (SPAM_ID,)).fetchone()["c"] == 1

    def test_deletion_hook_failure_does_not_block_delete(self, multi_env, monkeypatch):
        """A best-effort hook raising a non-abort exception must not strand
        the spam row (same contract as the self-serve path)."""
        import app as app_module

        calls = []

        def _boom(uid):
            calls.append(uid)
            raise RuntimeError("webhook flaked")

        monkeypatch.setitem(app_module.__dict__, "_account_deletion_hooks", [_boom])
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{SPAM_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert calls == [SPAM_ID]
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (SPAM_ID,)).fetchone()["c"] == 0

    def test_admin_page_renders_delete_form_with_confirm_input(self, multi_env):
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.get("/admin")
        assert resp.status_code == 200
        assert f'/admin/users/{SPAM_ID}/delete' in resp.text
        assert 'name="confirm_text"' in resp.text
        assert 'placeholder="type DELETE"' in resp.text
        assert "adminConfirmDelete" in resp.text

    def test_cannot_delete_last_admin_account(self, multi_env, monkeypatch):
        """When an admin account is the last remaining admin, attempting to
        delete it (e.g. via a concurrent demotion of the caller) must be
        refused by _admin_guard_last_admin."""
        import app as app_module

        monkeypatch.setattr(app_module, "_require_admin", lambda req: ADMIN_ID)
        with database.get_db() as db:
            db.execute("UPDATE users SET is_admin = 0 WHERE id = ?", (ADMIN_ID,))
        with _client(ADMIN_ID, "admin@example.com") as c:
            resp = c.post(
                f"/admin/users/{OTHER_ADMIN_ID}/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 400
        assert "last admin" in resp.text
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = ?", (OTHER_ADMIN_ID,)).fetchone()["c"] == 1

    def test_single_mode_404s(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "MULTI", False)
        monkeypatch.setattr(settings, "AUTH_TOKEN", None)
        monkeypatch.setattr(database, "DB_PATH", tmp_path / "single.db")
        database.init_db()
        with TestClient(app) as c:
            resp = c.post("/admin/users/1/delete", data={"confirm_text": "DELETE"})
        assert resp.status_code == 404

    def test_admin_confirm_delete_blocks_mismatch_without_confirm_dialog(self):
        import json
        import shutil
        import subprocess
        from pathlib import Path

        node = shutil.which("node")
        if not node:
            pytest.skip("node not available for JS admin delete test")

        app_js_path = Path(__file__).resolve().parent.parent / "static" / "js" / "app.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const appJsPath = process.argv[1];

function makeEl(tag, opts = {}) {
    const attrs = Object.assign({}, opts.attrs || {});
    return {
        tagName: tag.toUpperCase(),
        className: opts.className || '',
        value: opts.value || '',
        textContent: opts.textContent || '',
        dataset: Object.assign({}, opts.dataset || {}),
        parentElement: null,
        children: [],
        focused: false,
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
        appendChild(child) {
            child.parentElement = this;
            this.children.push(child);
            return child;
        },
        focus() { this.focused = true; },
        querySelector(sel) {
            for (const c of this.children) {
                if (sel === '[name="confirm_text"]' && c.getAttribute('name') === 'confirm_text') return c;
                if (sel === 'button[type="submit"], button' && c.tagName === 'BUTTON') return c;
                if (sel === '.action-status' && String(c.className || '').split(/\s+/).includes('action-status')) return c;
            }
            return null;
        },
    };
}

let confirmCalls = [];
let confirmResult = true;
const doc = {
    body: makeEl('body'),
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {},
};
const sandbox = {
    window: { scrollY: 0, location: { search: '' }, addEventListener: () => {} },
    document: doc,
    location: { reload: () => {} },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    navigator: { languages: ['en-US'] },
    confirm: (msg) => { confirmCalls.push(msg); return confirmResult; },
    console,
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(appJsPath, 'utf8'), sandbox, { filename: 'app.js' });

const form = makeEl('form', { dataset: { email: 'spam@uberip.com' } });
const input = makeEl('input', { attrs: { name: 'confirm_text' }, value: '' });
const submitBtn = makeEl('button', { attrs: { type: 'submit' }, textContent: 'Delete' });
form.appendChild(input);
form.appendChild(submitBtn);

// 1. Empty token -> returns false, no confirm(), shows inline error, focuses input
const emptyReturn = sandbox.adminConfirmDelete(form);
const emptyBox = form.querySelector('.action-status');
const emptyState = {
    ret: emptyReturn,
    confirmCalls: confirmCalls.length,
    focused: input.focused,
    statusClass: emptyBox ? emptyBox.className : null,
    statusText: emptyBox ? emptyBox.textContent : null,
};

// 2. Wrong token -> returns false, no confirm(), focuses input
input.value = 'nope';
input.focused = false;
const wrongReturn = sandbox.adminConfirmDelete(form);
const wrongState = {
    ret: wrongReturn,
    confirmCalls: confirmCalls.length,
    focused: input.focused,
};

// 3. Valid token (case-insensitive, trimmed) -> calls confirm() and returns its result
input.value = '  delete  ';
confirmResult = true;
const validOk = sandbox.adminConfirmDelete(form);
confirmResult = false;
const validCancel = sandbox.adminConfirmDelete(form);

process.stdout.write(JSON.stringify({
    emptyState,
    wrongState,
    validOk,
    validCancel,
    confirmCalls,
}));
"""
        proc = subprocess.run(
            [node, "-e", harness, str(app_js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"JS harness failed:\n{proc.stderr}"
        out = json.loads(proc.stdout)

        assert out["emptyState"]["ret"] is False
        assert out["emptyState"]["confirmCalls"] == 0
        assert out["emptyState"]["focused"] is True
        assert out["emptyState"]["statusClass"] == "action-status action-status-error"
        assert "DELETE" in out["emptyState"]["statusText"]
        assert "spam@uberip.com" in out["emptyState"]["statusText"]

        assert out["wrongState"] == {"ret": False, "confirmCalls": 0, "focused": True}
        assert out["validOk"] is True
        assert out["validCancel"] is False
        assert len(out["confirmCalls"]) == 2
        assert "Permanently delete spam@uberip.com" in out["confirmCalls"][0]


@pytest.fixture
def pg_env(monkeypatch):
    """Module-local copy of the established PG full-app fixture pattern
    (tests/test_pg_dialect.py): real multi mode over PG, fresh Fernet key,
    fresh schema per test."""
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "MULTI", True)
    monkeypatch.setattr(settings, "DATABASE_URL", os.environ["FEEDECHO_TEST_PG_URL"])
    monkeypatch.setattr(settings, "ALLOW_SQLITE_FALLBACK", False)
    monkeypatch.setattr(settings, "CREDENTIAL_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SESSION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "STATE_SECRET", "s" * 40)
    auth._login_attempts.clear()
    auth._register_attempts.clear()
    database.init_db()
    return settings


@pytest.mark.skipif(
    not os.environ.get("FEEDECHO_TEST_PG_URL"),
    reason="FEEDECHO_TEST_PG_URL not set; PG tests are CI-gated",
)
class TestAdminDeleteUserPG:
    """The admin delete sweep must run cleanly against Postgres."""

    def test_pg_admin_delete_sweeps_user(self, pg_env, monkeypatch):
        # A scheduler job started by the app lifespan could race the
        # monkeypatch teardown (test_pg_dialect's lesson); no TestClient
        # lifespan jobs touch users, but keep the test honest anyway.
        with database.get_db() as db:
            # High fixed ids + ON CONFLICT DO NOTHING: local re-runs against
            # a persistent Postgres cannot collide with leftovers (and this
            # file's sqlite fixtures run on a different engine entirely).
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin)"
                " VALUES (9, 'pgboss@example.com', '', 1)"
                " ON CONFLICT (id) DO UPDATE SET email = excluded.email,"
                " is_admin = excluded.is_admin"
            )
            db.execute(
                "INSERT INTO users (id, email, password_hash, is_admin)"
                " VALUES (10, 'pgspam@example.com', '', 0)"
                " ON CONFLICT (id) DO UPDATE SET email = excluded.email,"
                " is_admin = excluded.is_admin"
            )
            db.execute(
                "INSERT INTO feeds (id, user_id, name, url)"
                " VALUES (900, 10, 'f', 'https://x.example/rss')"
                " ON CONFLICT (id) DO NOTHING"
            )
        with _client(9, "pgboss@example.com") as c:
            resp = c.post(
                "/admin/users/10/delete",
                data={"confirm_text": "DELETE"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) c FROM users WHERE id = 10").fetchone()["c"] == 0
            assert db.execute("SELECT COUNT(*) c FROM feeds WHERE id = 900").fetchone()["c"] == 0
