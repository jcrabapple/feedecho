"""Unit tests for scheduler._run_destination_send and destination error classification."""

import logging

import pytest

import scheduler
from database import get_db
from github import (
    GitHubAuthError,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubRejectedError,
)
from matrix import MatrixAuthError, MatrixError, MatrixPermissionError
from microblog import MicroblogAuthError, MicroblogError
from security import encrypt_secret


class TestRunDestinationSendHelper:
    def test_returns_true_and_value_on_success_including_none(self, monkeypatch, caplog):
        fail_calls = []
        monkeypatch.setattr(scheduler, "_fail_post", lambda *a, **kw: fail_calls.append((a, kw)))

        with caplog.at_level(logging.DEBUG, logger=scheduler.logger.name):
            assert scheduler._run_destination_send(
                lambda: {"id": "42"},
                1, "tok", 7,
                error_label="Mastodon", log_label="Mastodon",
                transient_errors=RuntimeError,
            ) == (True, {"id": "42"})
            assert scheduler._run_destination_send(
                lambda: None,
                1, "tok", 7,
                error_label="GitHub", log_label="github", log_noun="delivery",
                transient_errors=GitHubError,
            ) == (True, None)

        assert fail_calls == []
        assert caplog.records == []

    def test_github_rate_limit_rule_precedes_github_error_and_is_silent(self, monkeypatch, caplog):
        fail_calls = []

        def fake_fail(posted_id, claim_token, echo_id, error, permanent=False):
            fail_calls.append((posted_id, claim_token, echo_id, error, permanent))
            return False

        monkeypatch.setattr(scheduler, "_fail_post", fake_fail)

        def boom():
            raise GitHubRateLimitError(retry_after=60)

        with caplog.at_level(logging.DEBUG, logger=scheduler.logger.name):
            ok, res = scheduler._run_destination_send(
                boom, 10, "claim-1", 3,
                error_label="GitHub", log_label="github", log_noun="delivery",
                transient_errors=GitHubError,
                rules=(
                    scheduler._SendErrorRule(
                        GitHubRateLimitError,
                        "delivery rate-limited",
                        permanent=False,
                        log=False,
                    ),
                    scheduler._SendErrorRule(
                        (GitHubAuthError, GitHubNotFoundError, GitHubRejectedError),
                        "delivery refused",
                    ),
                ),
            )

        assert (ok, res) == (False, False)
        assert len(fail_calls) == 1
        posted_id, claim_token, echo_id, error, permanent = fail_calls[0]
        assert (posted_id, claim_token, echo_id, permanent) == (10, "claim-1", 3, False)
        assert error.startswith("GitHub delivery rate-limited: ")
        assert "60s" in error
        assert caplog.records == []

    def test_matrix_auth_and_permission_error_prefixes(self, monkeypatch, caplog):
        fail_calls = []

        def fake_fail(posted_id, claim_token, echo_id, error, permanent=False):
            fail_calls.append((error, permanent))
            return True

        monkeypatch.setattr(scheduler, "_fail_post", fake_fail)
        rules = (
            scheduler._SendErrorRule(MatrixAuthError, "token rejected"),
            scheduler._SendErrorRule(MatrixPermissionError, "refused the post"),
        )

        with caplog.at_level(logging.ERROR, logger=scheduler.logger.name):
            ok1, res1 = scheduler._run_destination_send(
                lambda: (_ for _ in ()).throw(MatrixAuthError("M_UNKNOWN_TOKEN")),
                1, "c1", 5,
                error_label="Matrix", log_label="Matrix",
                transient_errors=MatrixError, rules=rules,
            )
            ok2, res2 = scheduler._run_destination_send(
                lambda: (_ for _ in ()).throw(MatrixPermissionError("M_FORBIDDEN")),
                2, "c2", 5,
                error_label="Matrix", log_label="Matrix",
                transient_errors=MatrixError, rules=rules,
            )

        assert (ok1, res1) == (False, True)
        assert (ok2, res2) == (False, True)
        assert fail_calls == [
            ("Matrix token rejected: M_UNKNOWN_TOKEN", True),
            ("Matrix refused the post: M_FORBIDDEN", True),
        ]
        messages = [r.getMessage() for r in caplog.records]
        assert messages == [
            "Echo 5: Matrix token rejected: M_UNKNOWN_TOKEN",
            "Echo 5: Matrix refused the post: M_FORBIDDEN",
        ]
        assert all(r.exc_info is None for r in caplog.records)

    def test_log_label_casing_and_log_noun_and_unexpected_fallback(self, monkeypatch, caplog):
        fail_calls = []

        def fake_fail(posted_id, claim_token, echo_id, error, permanent=False):
            fail_calls.append((error, permanent))
            return permanent

        monkeypatch.setattr(scheduler, "_fail_post", fake_fail)

        with caplog.at_level(logging.ERROR, logger=scheduler.logger.name):
            scheduler._run_destination_send(
                lambda: (_ for _ in ()).throw(MicroblogAuthError("bad tok")),
                1, "c", 9,
                error_label="Micro.blog", log_label="micro.blog",
                transient_errors=MicroblogError,
                rules=(scheduler._SendErrorRule(MicroblogAuthError, "token rejected"),),
            )
            scheduler._run_destination_send(
                lambda: (_ for _ in ()).throw(GitHubError("502 gateway")),
                2, "c", 9,
                error_label="GitHub", log_label="github", log_noun="delivery",
                transient_errors=GitHubError,
            )
            scheduler._run_destination_send(
                lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                3, "c", 9,
                error_label="GitHub", log_label="github", log_noun="delivery",
                transient_errors=GitHubError,
            )

        assert fail_calls == [
            ("Micro.blog token rejected: bad tok", True),
            ("GitHub delivery failed: 502 gateway", False),
            ("GitHub delivery failed", False),
        ]
        messages = [r.getMessage() for r in caplog.records]
        assert messages == [
            "Echo 9: micro.blog token rejected: bad tok",
            "Echo 9: github delivery failed",
            "Echo 9: github delivery failed unexpectedly",
        ]
        assert caplog.records[0].exc_info is None
        assert caplog.records[1].exc_info is not None
        assert caplog.records[2].exc_info is not None


def _insert_github_echo():
    with get_db() as db:
        cur = db.execute(
            """
            INSERT INTO github_accounts (user_id, name, repo, branch, token, committer_name, committer_email)
            VALUES (1, 'Blog', 'octo/blog', 'main', ?, '', '')
            """,
            (encrypt_secret("ghp_" + "a" * 40),),
        )
        account_id = cur.lastrowid
        cur = db.execute(
            "INSERT INTO feeds (user_id, name, url) VALUES (1, 'f', 'https://example.com/rss')"
        )
        feed_id = cur.lastrowid
        cur = db.execute(
            """
            INSERT INTO echoes (
                user_id, feed_id, destination_type, destination_id,
                template, filter_mode, delivery_mode, use_markdown,
                github_path, github_commit
            )
            VALUES (1, ?, 'github', ?, '{{ title }}', 'all', 'instant', 0, 'posts/{{ id }}.md', 'Add {{ title }}')
            """,
            (feed_id, account_id),
        )
        echo_id = cur.lastrowid
        echo = dict(db.execute("SELECT * FROM echoes WHERE id = ?", (echo_id,)).fetchone())
    return account_id, echo_id, echo


class TestSenderDelegationEdgeCases:
    def test_send_github_claim_lapsed_returns_false_without_finalizing(self, db_tmp, monkeypatch):
        account_id, _echo_id, echo = _insert_github_echo()

        finalize_calls = []
        fail_calls = []
        monkeypatch.setattr(scheduler, "github_send_file", lambda *a, **kw: None)
        monkeypatch.setattr(scheduler, "_finalize_success", lambda *a, **kw: finalize_calls.append(a) or True)
        monkeypatch.setattr(scheduler, "_fail_post", lambda *a, **kw: fail_calls.append(a) or False)

        result = scheduler._send_github(
            echo,
            {"id": "item-1", "title": "Hello", "link": "https://example.com/1"},
            "body text",
            account_id,
            posted_id=99,
            claim_token="tok-99",
        )

        assert result is False
        assert finalize_calls == []
        assert fail_calls == []

    def test_send_github_rate_limit_is_transient_and_silent(self, db_tmp, monkeypatch, caplog):
        _account_id, echo_id, echo = _insert_github_echo()

        def raise_rate_limit(*a, **kw):
            raise GitHubRateLimitError(retry_after=30)

        monkeypatch.setattr(scheduler, "github_send_file", raise_rate_limit)

        with caplog.at_level(logging.WARNING, logger=scheduler.logger.name):
            ok = scheduler.process_echo(
                echo,
                {"id": "item-2", "title": "Hello", "link": "https://example.com/2"},
                feed_name="f",
            )

        assert ok is False
        with get_db() as db:
            row = db.execute(
                "SELECT status, error_message FROM posted_items WHERE echo_id = ?",
                (echo_id,),
            ).fetchone()
        assert row["status"] == "failed"
        assert row["error_message"].startswith("GitHub delivery rate-limited: ")
        assert "30s" in row["error_message"]
        assert caplog.records == []
