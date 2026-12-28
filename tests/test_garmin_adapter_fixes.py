"""Unit tests for GarminAdapter review fixes (upload_workout, refresh, lazy profile, trend cache)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from garminconnect import GarminConnectAuthenticationError

from garmin_for_muse.circuit_breaker import STATE_OPEN_AUTH_REQUIRED, CircuitBreaker
from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import (
    GarminAdapter,
    GarminAuthRequiredError,
    GarminUpstreamError,
)
from garmin_for_muse.service import GarminForMuseService
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore, SingleFlightTokenCoordinator
from tests.conftest import FakeGarminClient, make_fake_jwt


def test_refresh_di_token_failure_trips_open_auth_required(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(tmp_path / "tokens.json")
    token_store.save(
        {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "refresh-abc",
            "di_client_id": "client-abc",
        }
    )

    class FailingRefreshClient(FakeGarminClient):
        def __init__(self) -> None:
            super().__init__()
            self.di_refresh_token = "refresh-abc"
            self.refresh_di_called = 0

        def _refresh_di_token(self) -> None:
            self.refresh_di_called += 1
            raise GarminConnectAuthenticationError("refresh rejected by Garmin")

        def _refresh_session(self) -> None:
            raise AssertionError("Should prefer _refresh_di_token() directly!")

    fake = FailingRefreshClient()
    fake.handlers["get_personal_record"] = GarminConnectAuthenticationError("expired")

    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    with pytest.raises(GarminAuthRequiredError):
        adapter.fetch_personal_records()

    assert fake.refresh_di_called == 1
    assert breaker.snapshot()["state"] == STATE_OPEN_AUTH_REQUIRED
    storage.close()


def test_lazy_load_social_profile_called_when_display_name_is_none(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(tmp_path / "tokens.json")
    token_store.save(
        {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "refresh-xyz",
        }
    )

    class LazyProfileClient(FakeGarminClient):
        def __init__(self) -> None:
            super().__init__()
            self.display_name = None
            self.profile_loads = 0

        def _load_social_profile(self) -> None:
            self.profile_loads += 1
            self.display_name = "lazy-athlete"

    fake = LazyProfileClient()
    fake.handlers["get_personal_record"] = []

    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    adapter.fetch_personal_records()
    adapter.fetch_personal_records()

    assert fake.profile_loads == 1
    assert fake.display_name == "lazy-athlete"
    storage.close()


def test_lazy_load_social_profile_401_refreshes_and_continues_to_fn(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(tmp_path / "tokens.json")
    token_store.save(
        {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "refresh-xyz",
        }
    )

    class Lazy401ProfileClient(FakeGarminClient):
        def __init__(self) -> None:
            super().__init__()
            self.display_name = None
            self.profile_attempts = 0

        def _load_social_profile(self) -> None:
            self.profile_attempts += 1
            if self.profile_attempts == 1:
                raise GarminConnectAuthenticationError("expired before profile load")
            self.display_name = "refreshed-athlete"

    fake = Lazy401ProfileClient()
    fake.handlers["get_personal_record"] = [{"typeId": 1, "value": 100.0}]

    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    result = adapter.fetch_personal_records()

    assert fake.profile_attempts == 2
    assert fake.refresh_count == 1
    assert fake.display_name == "refreshed-athlete"
    assert result == [{"typeId": 1, "value": 100.0}]
    storage.close()


def test_trend_sleep_cache_avoids_refetching_past_nights(tmp_path: Path) -> None:
    today = datetime.now(UTC).date()
    today_str = today.isoformat()
    yesterday_str = (today - timedelta(days=1)).isoformat()

    fake = FakeGarminClient()
    sleep_calls: list[str] = []

    def handle_sleep(d: str) -> dict[str, Any] | None:
        sleep_calls.append(d)
        return {
            "dailySleepDTO": {
                "sleepTimeSeconds": 26000,
                "sleepWindowConfirmationType": "ENHANCED_CONFIRMED_FINAL",
                "sleepScores": {"overall": {"value": 80}},
            }
        }

    fake.handlers["get_sleep_data"] = handle_sleep
    fake.handlers["get_hrv_data_range"] = {"hrvSummaries": []}

    settings = Settings(
        host="127.0.0.1",
        allow_loopback=True,
        api_key="a" * 64,
        timezone="UTC",
        state_dir=tmp_path / "state",
    )
    assert settings.cache_db_path is not None and settings.token_path is not None
    storage = SQLiteStorage(settings.cache_db_path)
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(settings.token_path)
    token_store.save(json.loads(fake.dumps()))
    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    service = GarminForMuseService(settings=settings, storage=storage, adapter=adapter)

    service.get_daily_health(today_str, force_refresh=True)
    first_yesterday_calls = sleep_calls.count(yesterday_str)
    assert first_yesterday_calls == 1

    # Second force_refresh on today must reuse cached trend_sleep:<yesterday> (0 extra fetches).
    service.get_daily_health(today_str, force_refresh=True)
    assert sleep_calls.count(yesterday_str) == 1
    storage.close()


def test_interprocess_flock_skips_refresh_when_disk_token_rotated(tmp_path: Path) -> None:
    token_path = tmp_path / "garmin_tokens.json"
    store = AtomicTokenStore(token_path)
    old_token = make_fake_jwt(time.time() + 100)
    rotated_token = make_fake_jwt(time.time() + 7200)
    store.save({"di_token": old_token, "di_refresh_token": "r1"})

    coordinator = SingleFlightTokenCoordinator(store)
    refresh_calls = 0
    reloaded: list[dict[str, Any]] = []

    def refresh_fn() -> dict[str, Any]:
        nonlocal refresh_calls
        refresh_calls += 1
        return {"di_token": make_fake_jwt(time.time() + 9000), "di_refresh_token": "r2"}

    # Simulate another process rotating tokens on disk before this thread runs refresh_on_401.
    store.save({"di_token": rotated_token, "di_refresh_token": "r-other-proc"})

    did_refresh = coordinator.refresh_on_401(
        seen_generation=0,
        refresh_fn=refresh_fn,
        observed_token=old_token,
        on_disk_reload=reloaded.append,
    )

    assert did_refresh is False
    assert refresh_calls == 0
    assert len(reloaded) == 1
    assert reloaded[0]["di_token"] == rotated_token


def test_adapter_write_method_contracts_and_missing_workout_id(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(tmp_path / "tokens.json")
    token_store.save(
        {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "refresh-write",
        }
    )

    fake = FakeGarminClient()
    fake.handlers["upload_workout"] = {"workoutId": 9001}
    fake.handlers["schedule_workout"] = {"workoutScheduleId": 3001}
    fake.handlers["unschedule_workout"] = {"ok": True}
    fake.handlers["reschedule_workout"] = {"ok": True}
    fake.handlers["delete_workout"] = {"ok": True}
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    fake.handlers["get_workouts"] = [{"workoutId": 9001}]

    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )

    payload = {"workoutName": "Easy Run", "workoutSegments": []}
    assert adapter.create_running_workout(payload) == 9001
    assert adapter.schedule_workout(9001, "2026-12-30") == {"workoutScheduleId": 3001}
    assert adapter.unschedule_workout(3001) == {"ok": True}
    assert adapter.reschedule_workout(3001, "2026-12-31") == {"ok": True}
    assert adapter.delete_workout(9001) == {"ok": True}
    assert adapter.fetch_scheduled_workouts_month(2026, 12) == {"calendarItems": []}
    assert adapter.fetch_workouts_library(start=0, limit=10, sport_type_keys=["running"]) == [
        {"workoutId": 9001}
    ]

    call_names = [name for name, _, _ in fake.calls]
    assert "upload_running_workout" not in call_names
    assert fake.calls[0] == ("upload_workout", (payload,), {})
    assert fake.calls[1] == ("schedule_workout", (9001, "2026-12-30"), {})
    assert fake.calls[2] == ("unschedule_workout", (3001,), {})
    assert fake.calls[3] == ("reschedule_workout", (3001, "2026-12-31"), {})
    assert fake.calls[4] == ("delete_workout", (9001,), {})
    assert fake.calls[5] == ("get_scheduled_workouts", (2026, 12), {})
    assert fake.calls[6] == (
        "get_workouts",
        (),
        {"start": 0, "limit": 10, "sport_type_keys": ["running"]},
    )

    fake.handlers["upload_workout"] = {"status": "ok"}
    with pytest.raises(GarminUpstreamError) as exc_info:
        adapter.create_running_workout(payload)
    assert exc_info.value.status_code == 502
    storage.close()


def test_adapter_retry_error_after_401_is_redacted(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "cache.db")
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(tmp_path / "tokens.json")
    token_store.save(
        {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "refresh-redact",
        }
    )

    secret_jwt = make_fake_jwt(time.time() + 7200)
    attempts = 0

    def flaky_records() -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise GarminConnectAuthenticationError("expired")
        raise RuntimeError(f"upstream failed with Authorization: Bearer secret-tok and {secret_jwt}")

    fake = FakeGarminClient()
    fake.handlers["get_personal_record"] = flaky_records

    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    with pytest.raises(GarminUpstreamError) as exc_info:
        adapter.fetch_personal_records()

    assert exc_info.value.status_code == 502
    assert "secret-tok" not in exc_info.value.message
    assert secret_jwt not in exc_info.value.message
    assert "[REDACTED]" in exc_info.value.message
    storage.close()
