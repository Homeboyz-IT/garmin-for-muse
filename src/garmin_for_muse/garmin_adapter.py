"""Garmin Connect adapter wrapping garminconnect==0.3.22 with circuit breaker and single-flight auth."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from garmin_for_muse.briefing import has_usable_readiness_payload
from garmin_for_muse.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from garmin_for_muse.security import redact_secrets
from garmin_for_muse.token_store import AtomicTokenStore, SingleFlightTokenCoordinator


class GarminAdapterError(RuntimeError):
    """Base error raised by GarminAdapter."""

    def __init__(self, status_code: int, error: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self.error = error
        self.message = message
        self.details = details or {}
        super().__init__(message)


class GarminAuthRequiredError(GarminAdapterError):
    """Raised when Garmin requires interactive re-authentication (HTTP 401)."""

    def __init__(self, message: str = "Garmin session expired; interactive re-auth required.") -> None:
        super().__init__(503, "garmin_auth_required", message)


class GarminRateLimitedError(GarminAdapterError):
    """Raised when Garmin responds with HTTP 429/427 or breaker is rate-limited."""

    def __init__(self, message: str = "Garmin rate limited.", details: dict[str, Any] | None = None) -> None:
        super().__init__(429, "garmin_rate_limited", message, details=details)


class GarminNotFoundError(GarminAdapterError):
    """Raised when Garmin reports a missing resource."""

    def __init__(self, message: str = "Garmin resource not found.") -> None:
        super().__init__(404, "not_found", message)


class GarminUpstreamError(GarminAdapterError):
    """Raised for upstream Garmin errors (403, 5xx, network failure)."""

    def __init__(self, status_code: int, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(status_code, "garmin_upstream_error", message, details=details)


def _extract_status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    if isinstance(exc, GarminConnectAuthenticationError):
        return 401
    if isinstance(exc, GarminConnectTooManyRequestsError):
        return 429
    if isinstance(exc, GarminConnectNotFoundError):
        return 404
    return None


def _extract_retry_after(exc: Exception) -> str | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    for key in ("Retry-After", "retry-after"):
        value = headers.get(key)
        if value:
            return str(value)
    return None


def _is_auth_error(exc: Exception) -> bool:
    return isinstance(exc, GarminConnectAuthenticationError) or _extract_status_code(exc) == 401


def _is_rate_limit_error(exc: Exception) -> bool:
    status = _extract_status_code(exc)
    return isinstance(exc, GarminConnectTooManyRequestsError) or status in (427, 429)


def _is_forbidden_error(exc: Exception) -> bool:
    return _extract_status_code(exc) == 403


class GarminAdapter:
    """Thread-safe Garmin Connect client wrapper with strict safety invariants."""

    def __init__(
        self,
        *,
        token_store: AtomicTokenStore,
        circuit_breaker: CircuitBreaker,
        max_concurrency: int = 2,
        client_factory: Callable[[], Any] | None = None,
        token_coordinator: SingleFlightTokenCoordinator | None = None,
    ) -> None:
        self._token_store = token_store
        self._circuit_breaker = circuit_breaker
        self._semaphore = threading.Semaphore(max(1, min(3, max_concurrency)))
        self._client_factory = client_factory
        self._token_coordinator = token_coordinator or SingleFlightTokenCoordinator(token_store)
        self._client_lock = threading.Lock()
        self._client: Any | None = None
        self._loaded_token_mtime_ns: int | None = None

    def _current_token_mtime_ns(self) -> int | None:
        try:
            return self._token_store.path.stat().st_mtime_ns
        except OSError:
            return None

    def _sync_tokens_into_client(self, client: Any, tokens: dict[str, Any]) -> None:
        inner = getattr(client, "client", None)
        if inner is not None and hasattr(inner, "loads"):
            inner.loads(json.dumps(tokens))
        if self._client_factory is None:
            self._loaded_token_mtime_ns = self._current_token_mtime_ns()

    def _get_or_load_client(self) -> Any:
        with self._client_lock:
            if self._client_factory is not None:
                if self._client is None:
                    self._client = self._client_factory()
                return self._client

            disk_mtime = self._current_token_mtime_ns()
            if self._client is not None and disk_mtime == self._loaded_token_mtime_ns:
                return self._client

            tokens = self._token_store.load()
            if not tokens:
                raise GarminAuthRequiredError(
                    "No local Garmin session found; run 'garmin-for-muse-auth login'."
                )
            garmin = Garmin(retry_attempts=0, verify_login=False)
            garmin.client.loads(json.dumps(tokens))
            self._client = garmin
            self._loaded_token_mtime_ns = disk_mtime
            return self._client

    def _dump_tokens_from_client(self, client: Any) -> dict[str, Any]:
        inner = getattr(client, "client", None)
        if inner is None or not hasattr(inner, "dumps"):
            return {}
        raw = inner.dumps()
        if isinstance(raw, str):
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        if isinstance(raw, dict):
            return raw
        return {}

    def _is_token_expiring(self) -> bool:
        status = self._token_store.inspect_local_status()
        return bool(status.get("session_present") and status.get("needs_refresh_soon"))

    def _refresh_client_tokens(self, client: Any) -> dict[str, Any]:
        """Refresh tokens without swallowing failures from _refresh_di_token()."""
        inner = getattr(client, "client", None)
        if inner is not None and hasattr(inner, "_refresh_di_token") and getattr(inner, "di_refresh_token", None):
            inner._refresh_di_token()
        elif inner is not None and hasattr(inner, "_refresh_session"):
            inner._refresh_session()
        elif hasattr(client, "refresh_session"):
            client.refresh_session()
        else:
            raise GarminAuthRequiredError("Garmin client does not expose session refresh.")
        dumped = self._dump_tokens_from_client(client)
        di_token = dumped.get("di_token") or dumped.get("access_token")
        if not di_token or not isinstance(di_token, str):
            raise GarminConnectAuthenticationError(
                "Token refresh returned empty or invalid di_token."
            )
        return dumped

    def _raise_for_breaker(self, exc: CircuitBreakerOpenError) -> None:
        if exc.state == "OPEN_AUTH_REQUIRED":
            raise GarminAuthRequiredError(exc.reason) from exc
        if exc.state == "OPEN_RATE_LIMITED":
            raise GarminRateLimitedError(
                exc.reason,
                details={"state": exc.state, "retry_after_ts": exc.retry_after_ts},
            ) from exc
        raise GarminUpstreamError(
            503,
            exc.reason,
            details={"state": exc.state, "retry_after_ts": exc.retry_after_ts},
        ) from exc

    def _call_garmin[T](self, operation: str, fn: Callable[[Any], T]) -> T:
        try:
            self._circuit_breaker.check_allowed()
        except CircuitBreakerOpenError as exc:
            self._raise_for_breaker(exc)

        with self._semaphore:
            try:
                self._circuit_breaker.check_allowed()
            except CircuitBreakerOpenError as exc:
                self._raise_for_breaker(exc)

            client = self._get_or_load_client()

            if self._is_token_expiring():
                try:
                    self._token_coordinator.ensure_fresh(
                        refresh_fn=lambda: self._refresh_client_tokens(client),
                        is_expiring_fn=self._is_token_expiring,
                        on_disk_reload=lambda tokens: self._sync_tokens_into_client(client, tokens),
                    )
                except Exception as exc:
                    if _is_auth_error(exc):
                        self._circuit_breaker.record_http_error(
                            401, reason=f"Token refresh failed before {operation}."
                        )
                        raise GarminAuthRequiredError(
                            f"Token refresh failed before {operation}; re-auth required."
                        ) from exc
                    raise

            # Lazy-load display_name once when loading tokens via client.loads().
            if getattr(client, "display_name", None) is None and hasattr(client, "_load_social_profile"):
                try:
                    client._load_social_profile()
                except Exception as exc:
                    self._handle_call_exception(
                        f"{operation}:load_social_profile",
                        client,
                        self._token_coordinator.generation,
                        lambda c: c._load_social_profile(),
                        exc,
                    )

            seen_gen = self._token_coordinator.generation
            observed_tokens = self._dump_tokens_from_client(client)
            observed_di_token = (
                str(observed_tokens.get("di_token") or observed_tokens.get("access_token") or "")
                or None
            )
            try:
                result = fn(client)
            except Exception as exc:
                return self._handle_call_exception(
                    operation,
                    client,
                    seen_gen,
                    fn,
                    exc,
                    observed_token=observed_di_token,
                )

            self._circuit_breaker.record_success()
            return result

    def _handle_call_exception[T](
        self,
        operation: str,
        client: Any,
        seen_gen: int,
        fn: Callable[[Any], T],
        exc: Exception,
        *,
        observed_token: str | None = None,
    ) -> T:
        if _is_auth_error(exc):
            try:
                self._token_coordinator.refresh_on_401(
                    seen_generation=seen_gen,
                    refresh_fn=lambda: self._refresh_client_tokens(client),
                    observed_token=observed_token,
                    on_disk_reload=lambda tokens: self._sync_tokens_into_client(client, tokens),
                )
            except Exception as refresh_exc:
                self._circuit_breaker.record_http_error(
                    401, reason=f"Single-flight refresh failed during {operation}."
                )
                raise GarminAuthRequiredError(
                    f"Garmin authentication failed during {operation}; re-auth required."
                ) from refresh_exc

            try:
                result = fn(client)
            except Exception as retry_exc:
                if _is_auth_error(retry_exc):
                    self._circuit_breaker.record_http_error(
                        401, reason=f"Retry after refresh returned 401 during {operation}."
                    )
                    raise GarminAuthRequiredError(
                        f"Garmin still rejected auth after refresh during {operation}."
                    ) from retry_exc
                if _is_forbidden_error(retry_exc):
                    retry_after = _extract_retry_after(retry_exc)
                    self._circuit_breaker.record_http_error(
                        403, retry_after_header=retry_after, reason=f"HTTP 403 during {operation}."
                    )
                    raise GarminUpstreamError(502, f"Garmin forbidden (403) during {operation}.") from retry_exc
                if _is_rate_limit_error(retry_exc):
                    retry_after = _extract_retry_after(retry_exc)
                    status = _extract_status_code(retry_exc) or 429
                    self._circuit_breaker.record_http_error(
                        status, retry_after_header=retry_after, reason=f"HTTP {status} during {operation}."
                    )
                    raise GarminRateLimitedError(f"Garmin rate limited ({status}) during {operation}.") from retry_exc
                safe_err = redact_secrets(str(retry_exc))
                raise GarminUpstreamError(502, f"Garmin error during {operation}: {safe_err}") from retry_exc

            self._circuit_breaker.record_success()
            return result

        if _is_forbidden_error(exc):
            retry_after = _extract_retry_after(exc)
            self._circuit_breaker.record_http_error(
                403, retry_after_header=retry_after, reason=f"HTTP 403 during {operation}."
            )
            raise GarminUpstreamError(502, f"Garmin forbidden (403) during {operation}.") from exc

        if _is_rate_limit_error(exc):
            retry_after = _extract_retry_after(exc)
            status = _extract_status_code(exc) or 429
            self._circuit_breaker.record_http_error(
                status, retry_after_header=retry_after, reason=f"HTTP {status} during {operation}."
            )
            raise GarminRateLimitedError(f"Garmin rate limited ({status}) during {operation}.") from exc

        if isinstance(exc, GarminConnectNotFoundError) or _extract_status_code(exc) == 404:
            raise GarminNotFoundError(f"Garmin resource not found during {operation}.") from exc

        if isinstance(exc, GarminConnectConnectionError):
            raise GarminUpstreamError(502, f"Garmin connection error during {operation}.") from exc

        raise GarminUpstreamError(502, f"Garmin upstream error during {operation}.") from exc

    # --- Read operations ---

    def _safe_optional_read(self, operation: str, fn: Callable[[Any], Any]) -> Any | None:
        try:
            return self._call_garmin(operation, fn)
        except GarminNotFoundError:
            return None

    def fetch_daily_health_raw(self, date_str: str) -> dict[str, Any]:
        """Fetch raw daily health components for a single date."""
        sleep = self._safe_optional_read("get_sleep_data", lambda c: c.get_sleep_data(date_str))
        hrv = self._safe_optional_read("get_hrv_data", lambda c: c.get_hrv_data(date_str))
        readiness = self._safe_optional_read(
            "get_training_readiness",
            lambda c: c.get_training_readiness(date_str),
        )
        if not has_usable_readiness_payload(readiness):
            readiness = self._safe_optional_read(
                "get_morning_training_readiness",
                lambda c: c.get_morning_training_readiness(date_str),
            )
        summary = self._safe_optional_read(
            "get_user_summary",
            lambda c: c.get_user_summary(date_str),
        )
        body_battery = self._safe_optional_read(
            "get_body_battery",
            lambda c: c.get_body_battery(date_str, date_str),
        )
        stress = self._safe_optional_read(
            "get_stress_data",
            lambda c: c.get_stress_data(date_str),
        )
        rhr = self._safe_optional_read(
            "get_rhr_day",
            lambda c: c.get_rhr_day(date_str),
        )
        heart_rates = self._safe_optional_read(
            "get_heart_rates",
            lambda c: c.get_heart_rates(date_str),
        )
        return {
            "sleep": sleep,
            "hrv": hrv,
            "training_readiness": readiness,
            "summary": summary,
            "body_battery": body_battery,
            "stress": stress,
            "rhr": rhr,
            "heart_rates": heart_rates,
        }

    def fetch_sleep_for_date(self, date_str: str) -> dict[str, Any] | None:
        result = self._safe_optional_read("get_sleep_data", lambda c: c.get_sleep_data(date_str))
        return result if isinstance(result, dict) else None

    def fetch_hrv_range(self, start_date: str, end_date: str) -> dict[str, Any] | None:
        result = self._safe_optional_read(
            "get_hrv_data_range",
            lambda c: c.get_hrv_data_range(start_date, end_date),
        )
        return result if isinstance(result, dict) else None

    def fetch_recent_activities(
        self,
        *,
        limit: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        activity_type: str | None = None,
    ) -> list[dict[str, Any]]:
        if start_date or end_date:
            start = start_date or end_date or ""
            end = end_date or start_date
            raw = self._call_garmin(
                "get_activities_by_date",
                lambda c: c.get_activities_by_date(start, end, activitytype=activity_type),
            )
            return list(raw) if isinstance(raw, list) else []

        raw = self._call_garmin(
            "get_activities",
            lambda c: c.get_activities(start=0, limit=limit, activitytype=activity_type),
        )
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            return list(raw.get("activityList") or [])
        return []

    def fetch_activity_detail(self, activity_id: int) -> dict[str, Any]:
        aid = str(activity_id)
        summary = self._call_garmin("get_activity", lambda c: c.get_activity(aid))
        splits = self._safe_optional_read("get_activity_splits", lambda c: c.get_activity_splits(aid))
        hr_zones = self._safe_optional_read(
            "get_activity_hr_in_timezones",
            lambda c: c.get_activity_hr_in_timezones(aid),
        )
        weather = self._safe_optional_read(
            "get_activity_weather",
            lambda c: c.get_activity_weather(aid),
        )
        return {
            "summary": summary if isinstance(summary, dict) else {},
            "splits": splits,
            "hr_zones": hr_zones,
            "weather": weather if isinstance(weather, dict) else {},
        }

    def fetch_training_status(self, date_str: str) -> dict[str, Any]:
        status = self._safe_optional_read(
            "get_training_status",
            lambda c: c.get_training_status(date_str),
        )
        max_metrics = self._safe_optional_read(
            "get_max_metrics",
            lambda c: c.get_max_metrics(date_str),
        )
        return {
            "training_status": status if isinstance(status, dict) else {},
            "max_metrics": max_metrics,
        }

    def fetch_personal_records(self) -> Any:
        return self._call_garmin("get_personal_record", lambda c: c.get_personal_record())

    def fetch_scheduled_workouts_month(self, year: int, month: int) -> Any:
        return self._call_garmin(
            "get_scheduled_workouts",
            lambda c: c.get_scheduled_workouts(year, month),
        )

    def fetch_workouts_library(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        sport_type_keys: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        raw = self._call_garmin(
            "get_workouts",
            lambda c: c.get_workouts(start=start, limit=limit, sport_type_keys=sport_type_keys),
        )
        return list(raw) if isinstance(raw, list) else []

    # --- Write operations ---

    def create_running_workout(self, workout_payload: dict[str, Any]) -> int:
        raw = self._call_garmin(
            "upload_workout",
            lambda c: c.upload_workout(workout_payload),
        )
        workout_id = raw.get("workoutId") if isinstance(raw, dict) else None
        if workout_id is None:
            raise GarminUpstreamError(502, "Garmin did not return workoutId after creation.")
        return int(workout_id)

    def schedule_workout(self, workout_id: int, date_str: str) -> dict[str, Any]:
        raw = self._call_garmin(
            "schedule_workout",
            lambda c: c.schedule_workout(workout_id, date_str),
        )
        return raw if isinstance(raw, dict) else {"result": raw}

    def unschedule_workout(self, schedule_id: int) -> Any:
        return self._call_garmin(
            "unschedule_workout",
            lambda c: c.unschedule_workout(schedule_id),
        )

    def reschedule_workout(self, schedule_id: int, target_date: str) -> Any:
        return self._call_garmin(
            "reschedule_workout",
            lambda c: c.reschedule_workout(schedule_id, target_date),
        )

    def delete_workout(self, workout_id: int) -> Any:
        return self._call_garmin(
            "delete_workout",
            lambda c: c.delete_workout(workout_id),
        )
