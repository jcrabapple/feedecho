"""Failure notifications and bounded retry for echo delivery.

Settings (stored in the settings table, editable on /settings):

- retry_max_attempts: max delivery attempts per item before giving up.
  0 = retry forever (pre-cap behavior). Default 5.
- retry_backoff_minutes: base delay between automatic retries; doubles per
  attempt (5m, 10m, 20m...). Default 5.
- notify_failure_threshold: consecutive delivery failures on one echo that
  trigger a notification email. 0 = notifications off. Default 3.
- notify_email: address to notify. Falls back to the first email account.

Notifications use the existing SMTP settings; if SMTP isn't configured,
notifications are silently skipped.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from database import get_db
from email_sender import get_smtp_settings, send_email
from utils import utc_now_str as _now_str

logger = logging.getLogger("feedecho.notify")

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BACKOFF_MINUTES = 5
DEFAULT_NOTIFY_THRESHOLD = 3

_URL_CREDS_RE = re.compile(r"(https?://)([^/\s@]+)@", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_SECRET_PARAM_RE = re.compile(
    r"([?&](?:token|access_token|api_key|apikey|key|secret|password|auth)=)[^&\s]+",
    re.IGNORECASE,
)


def sanitize_error_message(message: str | None, max_len: int = 300) -> str:
    """Return a single-line, credential-redacted error summary safe for UI and emails."""
    if not message:
        return ""
    text = str(message).strip()
    if "Traceback (most recent call last):" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = lines[-1] if lines else "Unexpected error"
    else:
        text = " ".join(text.split())
    text = _URL_CREDS_RE.sub(r"\1***@", text)
    text = _BEARER_RE.sub(r"\1***", text)
    text = _SECRET_PARAM_RE.sub(r"\1***", text)
    return text[:max_len]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_setting_int(key: str, default: int, user_id: int = 1) -> int:
    with get_db() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = ? AND user_id = ?",
            (key, user_id),
        ).fetchone()
    if not row or row["value"] in (None, ""):
        return default
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return default


def _echo_owner(echo_id: int) -> int | None:
    """The user who owns an echo; None if the row no longer exists.

    Callers must treat None as "unknown owner" — never as tenant 1. A
    fallback to 1 here would let a missing/stale echo_id read or write
    tenant 1's settings (alert state, notify address) in multi mode.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT user_id FROM echoes WHERE id = ?", (echo_id,)
        ).fetchone()
    return row["user_id"] if row else None


def next_retry_delay(attempt_count: int, echo_id: int | None = None) -> str:
    """Backoff timestamp for the next automatic retry of a failed row.

    Without echo context (echo_id=None, single-mode callers) settings are
    tenant 1's; with a stale echo_id the default base is used.
    """
    if echo_id is None:
        owner = 1
    else:
        owner = _echo_owner(echo_id)
    if owner is None:
        base = DEFAULT_BACKOFF_MINUTES
    else:
        base = max(
            1,
            get_setting_int(
                "retry_backoff_minutes", DEFAULT_BACKOFF_MINUTES, user_id=owner
            ),
        )
    delay = base * (2 ** max(0, attempt_count - 1))
    delay = min(delay, 24 * 60)  # cap at 1 day
    return (_now() + timedelta(minutes=delay)).strftime("%Y-%m-%d %H:%M:%S")


def max_attempts(echo_id: int | None = None) -> int:
    if echo_id is None:
        return get_setting_int(
            "retry_max_attempts", DEFAULT_MAX_ATTEMPTS, user_id=1
        )
    owner = _echo_owner(echo_id)
    if owner is None:
        return DEFAULT_MAX_ATTEMPTS
    return get_setting_int("retry_max_attempts", DEFAULT_MAX_ATTEMPTS, user_id=owner)


def _consecutive_failures(echo_id: int) -> int:
    """Consecutive failed delivery attempts at the tail of an echo's history.

    Counts attempts (not rows): a single item failing repeatedly still
    accumulates toward the notification threshold via its attempt_count.
    """
    with get_db() as db:
        rows = db.execute(
            """
            SELECT status, attempt_count FROM posted_items
             WHERE echo_id = ?
             ORDER BY id DESC LIMIT 50
            """,
            (echo_id,),
        ).fetchall()
    count = 0
    for row in rows:
        if row["status"] in ("failed", "gave_up"):
            count += max(1, row["attempt_count"])
        else:
            break
    return count


def _notify_state(echo_id: int, user_id: int) -> str | None:
    with get_db() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = ? AND user_id = ?",
            (f"notify_alerted_echo_{echo_id}", user_id),
        ).fetchone()
    return row["value"] if row else None


def _set_notify_state(echo_id: int, value: str | None, user_id: int) -> None:
    key = f"notify_alerted_echo_{echo_id}"
    with get_db() as db:
        if value is None:
            db.execute(
                "DELETE FROM settings WHERE key = ? AND user_id = ?",
                (key, user_id),
            )
        else:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (user_id, key, value),
            )


def _notify_address(user_id: int) -> str | None:
    with get_db() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = 'notify_email' AND user_id = ?",
            (user_id,),
        ).fetchone()
        if row and row["value"]:
            return row["value"]
        row = db.execute(
            "SELECT email FROM email_accounts WHERE user_id = ? ORDER BY id LIMIT 1",
            (user_id,),
        ).fetchone()
    return row["email"] if row else None


def _echo_label(echo_id: int) -> str:
    with get_db() as db:
        row = db.execute(
            """
            SELECT f.name AS feed_name, e.destination_type
              FROM echoes e JOIN feeds f ON f.id = e.feed_id
             WHERE e.id = ?
            """,
            (echo_id,),
        ).fetchone()
    if not row:
        return f"echo #{echo_id}"
    return f"echo #{echo_id} ({row['feed_name']} → {row['destination_type']})"


def record_failure(
    echo_id: int,
    *,
    permanent: bool = False,
    error: str | None = None,
) -> None:
    """Track a delivery failure; send an alert email immediately on permanent
    failures or once consecutive failures reach the configured threshold.
    """
    owner = _echo_owner(echo_id)
    if owner is None:
        # Stale echo_id: never touch tenant 1's settings or alert address.
        logger.warning("record_failure: echo %s no longer exists; skipping alert", echo_id)
        return
    threshold = get_setting_int(
        "notify_failure_threshold", DEFAULT_NOTIFY_THRESHOLD, user_id=owner
    )
    if threshold <= 0:
        return

    if _notify_state(echo_id, owner):
        return

    failures = _consecutive_failures(echo_id)
    if not permanent and failures < threshold:
        return

    if not get_smtp_settings(user_id=owner):
        logger.warning("Failure notification suppressed for echo %s: SMTP not configured", echo_id)
        return

    address = _notify_address(owner)
    if not address:
        return

    label = _echo_label(echo_id)
    clean_error = sanitize_error_message(error, max_len=240)
    if permanent:
        cause_line = f"Cause: {clean_error}\n\n" if clean_error else ""
        body = (
            f"{label} encountered a permanent delivery failure and stopped posting.\n\n"
            f"{cause_line}"
            f"Reconnect your destination credentials on the Accounts page or check "
            f"History in FeedEcho for details.\n\n"
            f"You'll get one follow-up email when it recovers."
        )
    else:
        body = (
            f"{label} has failed {failures} consecutive deliveries.\n\n"
            f"Check History in FeedEcho for the error details. Common causes:\n"
            f"- expired or revoked Mastodon token\n"
            f"- SMTP credentials changed\n"
            f"- destination unreachable\n\n"
            f"You'll get one follow-up email when it recovers."
        )
    try:
        send_email(
            to_email=address,
            subject=f"FeedEcho: {label} failing",
            body=body,
            user_id=owner,
        )
        _set_notify_state(echo_id, _now_str(), owner)
        logger.info(
            "Failure notification sent for echo %s (%s failures, permanent=%s)",
            echo_id,
            failures,
            permanent,
        )
    except Exception:
        logger.exception("Failed to send failure notification for echo %s", echo_id)


def record_success(echo_id: int) -> None:
    """On recovery after an alert, send one all-clear email and reset state."""
    owner = _echo_owner(echo_id)
    if owner is None:
        logger.warning("record_success: echo %s no longer exists; skipping", echo_id)
        return
    alerted_at = _notify_state(echo_id, owner)
    if not alerted_at:
        return

    _set_notify_state(echo_id, None, owner)

    if not get_smtp_settings(user_id=owner):
        return
    address = _notify_address(owner)
    if not address:
        return

    label = _echo_label(echo_id)
    try:
        send_email(
            to_email=address,
            subject=f"FeedEcho: {label} recovered",
            body=(
                f"{label} is delivering again (alert was raised at {alerted_at} UTC).\n"
                f"No action needed."
            ),
            user_id=owner,
        )
        logger.info("Recovery notification sent for echo %s", echo_id)
    except Exception:
        logger.exception("Failed to send recovery notification for echo %s", echo_id)


def _feed_owner(feed_id: int) -> int | None:
    """The user who owns a feed; None if the row no longer exists."""
    with get_db() as db:
        row = db.execute(
            "SELECT user_id FROM feeds WHERE id = ? AND deleted_at IS NULL",
            (feed_id,),
        ).fetchone()
    return row["user_id"] if row else None


def _feed_notify_state(feed_id: int, user_id: int) -> str | None:
    with get_db() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = ? AND user_id = ?",
            (f"notify_alerted_feed_{feed_id}", user_id),
        ).fetchone()
    return row["value"] if row else None


def _set_feed_notify_state(feed_id: int, value: str | None, user_id: int) -> None:
    key = f"notify_alerted_feed_{feed_id}"
    with get_db() as db:
        if value is None:
            db.execute(
                "DELETE FROM settings WHERE key = ? AND user_id = ?",
                (key, user_id),
            )
        else:
            db.execute(
                "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (user_id, key, value),
            )


def alerted_feed_ids(user_id: int) -> set[int]:
    """Return the set of feed IDs that currently have an active health alert."""
    prefix = "notify_alerted_feed_"
    with get_db() as db:
        rows = db.execute(
            "SELECT key FROM settings WHERE user_id = ? AND key LIKE ?",
            (user_id, f"{prefix}%"),
        ).fetchall()
    result: set[int] = set()
    for row in rows:
        suffix = row["key"][len(prefix):]
        if suffix.isdigit():
            result.add(int(suffix))
    return result


def _feed_label(feed_id: int) -> str:
    with get_db() as db:
        row = db.execute(
            "SELECT name FROM feeds WHERE id = ?",
            (feed_id,),
        ).fetchone()
    if not row or not row["name"]:
        return f"feed #{feed_id}"
    return f'feed "{row["name"]}"'


def record_feed_failure(
    feed_id: int,
    consecutive_errors: int | None = None,
    error: str | None = None,
) -> None:
    """Send one feed-health alert email when consecutive fetch errors reach the threshold."""
    owner = _feed_owner(feed_id)
    if owner is None:
        logger.warning("record_feed_failure: feed %s no longer exists; skipping alert", feed_id)
        return
    threshold = get_setting_int(
        "notify_failure_threshold", DEFAULT_NOTIFY_THRESHOLD, user_id=owner
    )
    if threshold <= 0:
        return

    if consecutive_errors is None:
        with get_db() as db:
            row = db.execute(
                "SELECT consecutive_errors, last_error FROM feeds WHERE id = ?",
                (feed_id,),
            ).fetchone()
        if not row:
            return
        consecutive_errors = int(row["consecutive_errors"] or 0)
        if error is None:
            error = row["last_error"]

    if consecutive_errors < threshold or _feed_notify_state(feed_id, owner):
        return

    if not get_smtp_settings(user_id=owner):
        logger.warning(
            "Feed failure notification suppressed for feed %s: SMTP not configured",
            feed_id,
        )
        return

    address = _notify_address(owner)
    if not address:
        return

    label = _feed_label(feed_id)
    clean_error = sanitize_error_message(error, max_len=240)
    error_line = f"Last error: {clean_error}\n\n" if clean_error else ""
    try:
        send_email(
            to_email=address,
            subject=f"FeedEcho: {label} failing to fetch",
            body=(
                f"FeedEcho could not fetch {label} for {consecutive_errors} consecutive checks.\n\n"
                f"{error_line}"
                f"Scheduled polling is backing off automatically. Open the Feeds page in "
                f"FeedEcho to inspect the error, retry immediately, or update the feed URL.\n\n"
                f"You'll get one follow-up email when the feed recovers."
            ),
            user_id=owner,
        )
        _set_feed_notify_state(feed_id, _now_str(), owner)
        logger.info(
            "Feed failure notification sent for feed %s (%s consecutive errors)",
            feed_id,
            consecutive_errors,
        )
    except Exception:
        logger.exception("Failed to send feed failure notification for feed %s", feed_id)


def record_feed_success(feed_id: int) -> None:
    """Send one recovery email if this feed previously triggered a health alert."""
    owner = _feed_owner(feed_id)
    if owner is None:
        return
    alerted_at = _feed_notify_state(feed_id, owner)
    if not alerted_at:
        return

    _set_feed_notify_state(feed_id, None, owner)

    if not get_smtp_settings(user_id=owner):
        return
    address = _notify_address(owner)
    if not address:
        return

    label = _feed_label(feed_id)
    try:
        send_email(
            to_email=address,
            subject=f"FeedEcho: {label} recovered",
            body=(
                f"{label} is fetching again (alert was raised at {alerted_at} UTC).\n"
                f"Normal polling has resumed. No action needed."
            ),
            user_id=owner,
        )
        logger.info("Feed recovery notification sent for feed %s", feed_id)
    except Exception:
        logger.exception("Failed to send feed recovery notification for feed %s", feed_id)
