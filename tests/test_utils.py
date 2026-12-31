"""Unit tests for utils.py (from the Tier-1 code-duplication audit)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import utils


class FakeResponse:
    """Minimal httpx.Response stand-in for the utils helpers."""

    def __init__(self, body, status_code=200, headers=None):
        self._body = body
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self._body


class NotJsonResponse(FakeResponse):
    def json(self):
        raise ValueError("body is not JSON")


def test_utc_now_str_is_a_recent_utc_timestamp():
    ts = utils.utc_now_str()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", ts)
    stamp = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - stamp).total_seconds()) < 5


def test_truncate_chars_short_text_untouched():
    assert utils.truncate_chars("hello", 10) == "hello"


def test_truncate_chars_exactly_at_limit_untouched():
    text = "a" * 10
    assert utils.truncate_chars(text, 10) is text


def test_truncate_chars_over_limit_strips_then_appends_ellipsis():
    assert utils.truncate_chars("a" * 100, 10) == "a" * 9 + "\u2026"
    # trailing whitespace inside the kept window is stripped first
    assert utils.truncate_chars("abcdef   tail", 10) == "abcdef\u2026"


def test_truncate_chars_preserves_trailing_url():
    url = "https://example.com/item"
    text = "x" * 100 + " " + url
    res = utils.truncate_chars(text, 50)
    assert len(res) <= 50
    assert res.endswith(url)
    assert "\u2026" in res


def test_json_error_detail_first_key_wins():
    r = FakeResponse({"message": "boom"})
    assert utils.json_error_detail(r, "message", "error") == "boom"


def test_json_error_detail_falsy_first_key_falls_through():
    r = FakeResponse({"message": "", "error": "real"})
    assert utils.json_error_detail(r, "message", "error") == "real"


def test_json_error_detail_nonstring_truthy_value_blocks_later_keys():
    # faithful to the original `a or b` short-circuit: the first truthy
    # value is consumed even when it is not a string
    r = FakeResponse({"message": {"nested": 1}, "error": "nope"})
    assert utils.json_error_detail(r, "message", "error") == ""


def test_json_error_detail_non_dict_body_returns_empty():
    assert utils.json_error_detail(FakeResponse([1, 2, 3]), "message") == ""


def test_json_error_detail_unparseable_body_returns_empty():
    assert utils.json_error_detail(NotJsonResponse(None), "message") == ""


def test_json_error_detail_truncates_to_200_chars():
    r = FakeResponse({"message": "x" * 250})
    assert utils.json_error_detail(r, "message") == "x" * 200


def test_parse_retry_after_header_wins_over_body():
    r = FakeResponse({"retry_after": 5}, status_code=429, headers={"Retry-After": "17"})
    assert utils.parse_retry_after(r) == 17.0


def test_parse_retry_after_zero_in_body_is_preserved():
    # gate regression: the former discord.py copy returned 0.0 here, and
    # `or retryAfter` fallthrough would have dropped it to None
    r = FakeResponse({"retry_after": 0}, status_code=429)
    assert utils.parse_retry_after(r) == 0.0


def test_parse_retry_after_camelcase_key_fallback():
    r = FakeResponse({"retryAfter": 3.5}, status_code=429)
    assert utils.parse_retry_after(r) == 3.5


def test_parse_retry_after_nothing_present_returns_none():
    r = FakeResponse({"code": 1234}, status_code=429)
    assert utils.parse_retry_after(r) is None


def test_parse_retry_after_http_date_header():
    when = datetime.now(timezone.utc) + timedelta(seconds=120)
    r = FakeResponse(
        {"retry_after": 9},
        status_code=429,
        headers={"Retry-After": when.strftime("%a, %d %b %Y %H:%M:%S GMT")},
    )
    wait = utils.parse_retry_after(r)
    assert wait is not None and 110 <= wait <= 121


def test_parse_retry_after_past_http_date_clamped_to_zero():
    r = FakeResponse(
        {}, status_code=429, headers={"Retry-After": "Sun, 06 Nov 1994 08:49:37 GMT"}
    )
    assert utils.parse_retry_after(r) == 0.0


def test_parse_retry_after_naive_asctime_date_treated_as_utc():
    # RFC 7231 permits the asctime() format, which carries no timezone;
    # 1994 is in the past, so the clamp yields 0 without a TypeError.
    r = FakeResponse(
        {}, status_code=429, headers={"Retry-After": "Sun Nov  6 08:49:37 1994"}
    )
    assert utils.parse_retry_after(r) == 0.0


def test_parse_retry_after_unparseable_header_falls_through_to_body():
    r = FakeResponse(
        {"retry_after": 7}, status_code=429, headers={"Retry-After": "total-garbage"}
    )
    assert utils.parse_retry_after(r) == 7.0


def test_is_valid_email_strict_requires_dot_in_domain():
    assert utils.is_valid_email("user@example.com")
    assert not utils.is_valid_email("feedecho@localhost")
    assert not utils.is_valid_email("user@localhost")


def test_is_valid_email_loose_allows_bare_host():
    assert utils.is_valid_email("feedecho@localhost", require_domain_dot=False)


def test_is_valid_email_rejects_spaces_and_control_chars():
    assert not utils.is_valid_email("user name@example.com")
    assert not utils.is_valid_email("user@exam ple.com")
    assert not utils.is_valid_email("user@example.com\nX-Evil: 1")


def test_sliding_window_throttled_expires_and_evicts_empty_keys():
    now = [100.0]
    clock = lambda: now[0]
    buckets: dict[str, list[float]] = {}

    assert utils.sliding_window_throttled(buckets, "1.1.1.1", 2, 60.0, clock=clock) is False
    assert "1.1.1.1" not in buckets

    utils.sliding_window_record(buckets, "1.1.1.1", clock=clock)
    now[0] = 110.0
    utils.sliding_window_record(buckets, "1.1.1.1", clock=clock)
    assert utils.sliding_window_throttled(buckets, "1.1.1.1", 2, 60.0, clock=clock) is True

    # First attempt expires at t=160; one active attempt remains.
    now[0] = 160.0
    assert utils.sliding_window_throttled(buckets, "1.1.1.1", 2, 60.0, clock=clock) is False
    assert buckets["1.1.1.1"] == [110.0]

    # All attempts expired at t=170; key is evicted from dict.
    now[0] = 170.0
    assert utils.sliding_window_throttled(buckets, "1.1.1.1", 2, 60.0, clock=clock) is False
    assert "1.1.1.1" not in buckets


def test_sliding_window_record_optional_prune_and_clear():
    now = [1000.0]
    clock = lambda: now[0]
    buckets: dict[int, list[float]] = {7: [100.0, 200.0]}

    # With window set, stale entries are pruned before appending.
    ts = utils.sliding_window_record(buckets, 7, window=60.0, clock=clock)
    assert ts == 1000.0
    assert buckets[7] == [1000.0]

    # Clearing removes the key and is a no-op for absent keys.
    utils.sliding_window_clear(buckets, 7)
    assert 7 not in buckets
    utils.sliding_window_clear(buckets, 7)


def test_sliding_window_reserve_atomic_slot_and_expiration():
    now = [50.0]
    clock = lambda: now[0]
    buckets: dict[int, list[float]] = {}

    assert utils.sliding_window_reserve(buckets, 1, 2, 100.0, clock=clock) == 50.0
    now[0] = 60.0
    assert utils.sliding_window_reserve(buckets, 1, 2, 100.0, clock=clock) == 60.0
    # At limit -> refused with None, bucket unchanged.
    now[0] = 70.0
    assert utils.sliding_window_reserve(buckets, 1, 2, 100.0, clock=clock) is None
    assert buckets[1] == [50.0, 60.0]

    # Once first slot expires at t=150, a new slot can be reserved.
    now[0] = 150.0
    assert utils.sliding_window_reserve(buckets, 1, 2, 100.0, clock=clock) == 150.0
    assert buckets[1] == [60.0, 150.0]


def test_sliding_window_check_and_record_sweep_and_max_keys():
    now = [1000.0]
    clock = lambda: now[0]
    buckets: dict[str, list[float]] = {"stale": [100.0]}
    last_sweep: float | None = 0.0

    # Global sweep runs (1000 - 0 >= 600), evicts "stale", and advances last_sweep.
    throttled, last_sweep = utils.sliding_window_check_and_record(
        buckets, "a", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is False
    assert last_sweep == 1000.0
    assert "stale" not in buckets

    now[0] = 1010.0
    throttled, last_sweep = utils.sliding_window_check_and_record(
        buckets, "b", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is False
    assert last_sweep == 1000.0  # no sweep within window

    # Map is at max_keys=2: brand-new key "c" is refused (fail-closed).
    throttled, last_sweep = utils.sliding_window_check_and_record(
        buckets, "c", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is True
    assert "c" not in buckets

    # Existing key "a" is still allowed up to its per-key limit, then refused.
    throttled, _ = utils.sliding_window_check_and_record(
        buckets, "a", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is False
    throttled, _ = utils.sliding_window_check_and_record(
        buckets, "a", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is True

    # After window elapses, next global sweep evicts expired keys so "c" succeeds.
    now[0] = 1700.0
    throttled, last_sweep = utils.sliding_window_check_and_record(
        buckets, "c", 2, 600.0, max_keys=2, last_sweep=last_sweep, clock=clock
    )
    assert throttled is False
    assert last_sweep == 1700.0
    assert set(buckets) == {"c"}


def test_sliding_window_check_and_record_without_sweep_or_cap():
    now = [10.0]
    clock = lambda: now[0]
    buckets: dict[str, list[float]] = {}

    throttled, sweep = utils.sliding_window_check_and_record(
        buckets, "k", 1, 60.0, clock=clock
    )
    assert throttled is False
    assert sweep is None

    throttled, sweep = utils.sliding_window_check_and_record(
        buckets, "k", 1, 60.0, clock=clock
    )
    assert throttled is True
    assert sweep is None
