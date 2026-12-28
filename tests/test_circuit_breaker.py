"""Tests for persistent SQLite circuit breaker state transitions and Retry-After parsing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest

from garmin_for_muse.circuit_breaker import (
    STATE_CLOSED,
    STATE_OPEN_AUTH_REQUIRED,
    STATE_OPEN_FORBIDDEN,
    STATE_OPEN_RATE_LIMITED,
    CircuitBreaker,
    CircuitBreakerOpenError,
    parse_retry_after,
)
from garmin_for_muse.storage import SQLiteStorage


def test_401_opens_auth_required_and_persists_without_auto_close(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    storage1 = SQLiteStorage(db_path)
    breaker1 = CircuitBreaker(storage1)
    now = 1_700_000_000.0
    breaker1.record_http_error(401, reason="Token rejected", now=now)
    storage1.close()

    # Re-open fresh storage instance to verify persistence.
    storage2 = SQLiteStorage(db_path)
    breaker2 = CircuitBreaker(storage2)
    with pytest.raises(CircuitBreakerOpenError) as exc_info:
        breaker2.check_allowed(now=now + 10 * 86400)
    assert exc_info.value.state == STATE_OPEN_AUTH_REQUIRED

    # Calling record_success must NOT close OPEN_AUTH_REQUIRED.
    breaker2.record_success(now=now + 10 * 86400)
    assert breaker2.snapshot()["state"] == STATE_OPEN_AUTH_REQUIRED

    # Explicit reset after interactive reauth closes it.
    breaker2.reset_after_reauth(now=now + 10 * 86400)
    assert breaker2.snapshot()["state"] == STATE_CLOSED
    breaker2.check_allowed(now=now + 10 * 86400)
    storage2.close()


def test_403_opens_forbidden_with_exponential_backoff(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    now = 1_700_000_000.0

    breaker.record_http_error(403, now=now)
    snap1 = breaker.snapshot(now=now)
    assert snap1["state"] == STATE_OPEN_FORBIDDEN
    assert snap1["retry_after_seconds"] == 15 * 60

    breaker.record_http_error(403, now=now)
    snap2 = breaker.snapshot(now=now)
    assert snap2["retry_after_seconds"] == 30 * 60

    with pytest.raises(CircuitBreakerOpenError):
        breaker.check_allowed(now=now + 20 * 60)

    breaker.check_allowed(now=now + 31 * 60)
    assert breaker.snapshot(now=now + 31 * 60)["state"] == STATE_CLOSED
    storage.close()


def test_429_respects_retry_after_seconds_and_http_date(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC).timestamp()

    # Integer seconds Retry-After
    breaker.record_http_error(429, retry_after_header="120", now=now)
    assert breaker.snapshot(now=now)["state"] == STATE_OPEN_RATE_LIMITED
    with pytest.raises(CircuitBreakerOpenError):
        breaker.check_allowed(now=now + 60)
    breaker.check_allowed(now=now + 121)

    # RFC 7231 HTTP-date Retry-After
    target_dt = datetime.fromtimestamp(now, tz=UTC) + timedelta(minutes=10)
    http_date = format_datetime(target_dt, usegmt=True)
    parsed = parse_retry_after(http_date, now)
    assert parsed is not None and int(round(parsed - now)) == 600

    breaker.record_http_error(429, retry_after_header=http_date, now=now)
    with pytest.raises(CircuitBreakerOpenError):
        breaker.check_allowed(now=now + 300)
    breaker.check_allowed(now=now + 601)
    assert breaker.snapshot(now=now + 601)["state"] == STATE_CLOSED
    storage.close()


def test_parse_retry_after_edge_cases() -> None:
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC).timestamp()

    assert parse_retry_after(None, now) is None
    assert parse_retry_after("", now) is None
    assert parse_retry_after("   ", now) is None
    assert parse_retry_after("0", now) == now
    assert parse_retry_after("-5", now) == now
    assert parse_retry_after("invalid-header", now) is None
    assert parse_retry_after("45", now) == now + 45.0

    target_dt = datetime.fromtimestamp(now, tz=UTC) + timedelta(seconds=90)
    http_date = format_datetime(target_dt, usegmt=True)
    parsed = parse_retry_after(http_date, now)
    assert parsed is not None and int(round(parsed - now)) == 90
