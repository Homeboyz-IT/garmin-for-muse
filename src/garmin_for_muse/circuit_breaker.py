"""Persistent SQLite-backed circuit breaker for Garmin Connect upstream calls."""

from __future__ import annotations

import threading
import time
from contextlib import suppress
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

from garmin_for_muse.storage import SQLiteStorage

STATE_CLOSED = "CLOSED"
STATE_OPEN_AUTH_REQUIRED = "OPEN_AUTH_REQUIRED"
STATE_OPEN_FORBIDDEN = "OPEN_FORBIDDEN"
STATE_OPEN_RATE_LIMITED = "OPEN_RATE_LIMITED"

FORBIDDEN_BASE_COOLDOWN_SECONDS = 15 * 60
FORBIDDEN_MAX_COOLDOWN_SECONDS = 6 * 60 * 60
RATE_LIMIT_BASE_COOLDOWN_SECONDS = 5 * 60
RATE_LIMIT_MAX_COOLDOWN_SECONDS = 4 * 60 * 60


class CircuitBreakerOpenError(RuntimeError):
    """Raised when an outbound Garmin call is blocked by the circuit breaker."""

    def __init__(
        self,
        *,
        state: str,
        reason: str | None,
        retry_after_ts: float | None,
        last_status_code: int | None,
    ) -> None:
        self.state = state
        self.reason = reason or state
        self.retry_after_ts = retry_after_ts
        self.last_status_code = last_status_code
        super().__init__(f"Circuit breaker is {state}: {self.reason}")


def parse_retry_after(value: str | None, now: float) -> float | None:
    """Parse an HTTP Retry-After header (integer seconds or RFC 7231 HTTP-date).

    Returns a target UNIX timestamp, or None if the header is missing/invalid.
    """
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    with suppress(ValueError):
        seconds = int(stripped)
        if seconds >= 0:
            return now + float(seconds)
        return now

    try:
        dt = parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(now, dt.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


class CircuitBreaker:
    """Persistent circuit breaker protecting Garmin Connect from request storms."""

    def __init__(self, storage: SQLiteStorage) -> None:
        self._storage = storage
        self._lock = threading.Lock()
        self._ensure_row()

    def _ensure_row(self) -> None:
        if self._storage.load_breaker_state() is None:
            self._storage.save_breaker_state(
                state=STATE_CLOSED,
                reason=None,
                last_status_code=None,
                failure_count=0,
                opened_at=None,
                retry_after_ts=None,
                updated_at=time.time(),
            )

    def _load(self) -> dict[str, Any]:
        row = self._storage.load_breaker_state()
        if row is None:
            now = time.time()
            row = {
                "state": STATE_CLOSED,
                "reason": None,
                "last_status_code": None,
                "failure_count": 0,
                "opened_at": None,
                "retry_after_ts": None,
                "updated_at": now,
            }
            self._storage.save_breaker_state(**row)
        return row

    def check_allowed(self, now: float | None = None) -> None:
        """Raise CircuitBreakerOpenError if calls to Garmin are currently blocked."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._load()
            state = row["state"]
            if state == STATE_CLOSED:
                return

            if state == STATE_OPEN_AUTH_REQUIRED:
                raise CircuitBreakerOpenError(
                    state=state,
                    reason=row.get("reason"),
                    retry_after_ts=None,
                    last_status_code=row.get("last_status_code"),
                )

            retry_after_ts = row.get("retry_after_ts")
            if retry_after_ts is not None and current >= float(retry_after_ts):
                self._storage.save_breaker_state(
                    state=STATE_CLOSED,
                    reason=None,
                    last_status_code=row.get("last_status_code"),
                    failure_count=int(row.get("failure_count") or 0),
                    opened_at=None,
                    retry_after_ts=None,
                    updated_at=current,
                )
                return

            raise CircuitBreakerOpenError(
                state=state,
                reason=row.get("reason"),
                retry_after_ts=float(retry_after_ts) if retry_after_ts is not None else None,
                last_status_code=row.get("last_status_code"),
            )

    def record_success(self, now: float | None = None) -> None:
        """Reset failure count and keep breaker closed after a successful Garmin call."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._load()
            if row["state"] == STATE_OPEN_AUTH_REQUIRED:
                return
            if row["state"] != STATE_CLOSED or int(row.get("failure_count") or 0) != 0:
                self._storage.save_breaker_state(
                    state=STATE_CLOSED,
                    reason=None,
                    last_status_code=None,
                    failure_count=0,
                    opened_at=None,
                    retry_after_ts=None,
                    updated_at=current,
                )

    def record_http_error(
        self,
        status_code: int,
        retry_after_header: str | None = None,
        reason: str = "",
        now: float | None = None,
    ) -> None:
        """Transition breaker state based on Garmin upstream HTTP status code."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._load()
            failures = int(row.get("failure_count") or 0) + 1

            if status_code == 401:
                self._storage.save_breaker_state(
                    state=STATE_OPEN_AUTH_REQUIRED,
                    reason=reason or "Garmin authentication required (HTTP 401)",
                    last_status_code=401,
                    failure_count=failures,
                    opened_at=current,
                    retry_after_ts=None,
                    updated_at=current,
                )
                return

            if status_code == 403:
                backoff = min(
                    FORBIDDEN_BASE_COOLDOWN_SECONDS * (2 ** (failures - 1)),
                    FORBIDDEN_MAX_COOLDOWN_SECONDS,
                )
                parsed_retry = parse_retry_after(retry_after_header, current)
                retry_ts = max(current + backoff, parsed_retry or 0.0)
                self._storage.save_breaker_state(
                    state=STATE_OPEN_FORBIDDEN,
                    reason=reason or "Garmin forbidden response (HTTP 403)",
                    last_status_code=403,
                    failure_count=failures,
                    opened_at=current,
                    retry_after_ts=retry_ts,
                    updated_at=current,
                )
                return

            if status_code in (427, 429):
                backoff = min(
                    RATE_LIMIT_BASE_COOLDOWN_SECONDS * (2 ** (failures - 1)),
                    RATE_LIMIT_MAX_COOLDOWN_SECONDS,
                )
                parsed_retry = parse_retry_after(retry_after_header, current)
                retry_ts = parsed_retry if parsed_retry is not None else current + backoff
                self._storage.save_breaker_state(
                    state=STATE_OPEN_RATE_LIMITED,
                    reason=reason or f"Garmin rate limited (HTTP {status_code})",
                    last_status_code=status_code,
                    failure_count=failures,
                    opened_at=current,
                    retry_after_ts=retry_ts,
                    updated_at=current,
                )

    def reset_after_reauth(self, now: float | None = None) -> None:
        """Explicitly close the circuit breaker after successful interactive re-authentication."""
        current = time.time() if now is None else now
        with self._lock:
            self._storage.save_breaker_state(
                state=STATE_CLOSED,
                reason=None,
                last_status_code=None,
                failure_count=0,
                opened_at=None,
                retry_after_ts=None,
                updated_at=current,
            )

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the current breaker state."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._load()
            retry_after_ts = row.get("retry_after_ts")
            remaining: int | None = None
            if retry_after_ts is not None:
                remaining = max(0, int(round(float(retry_after_ts) - current)))
            return {
                "state": row["state"],
                "reason": row.get("reason"),
                "last_status_code": row.get("last_status_code"),
                "failure_count": int(row.get("failure_count") or 0),
                "opened_at": row.get("opened_at"),
                "retry_after_ts": retry_after_ts,
                "retry_after_seconds": remaining,
                "updated_at": row.get("updated_at"),
            }
