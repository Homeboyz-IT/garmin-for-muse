"""Shared test fixtures with strict outbound network blocking."""

from __future__ import annotations

import base64
import json
import socket
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
import requests

from garmin_for_muse.app import create_app
from garmin_for_muse.circuit_breaker import CircuitBreaker
from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import GarminAdapter
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore

TEST_API_KEY = "a" * 64


@pytest.fixture(autouse=True)
def block_outbound_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any test from opening outbound TCP connections or HTTP requests."""

    def _blocked_socket(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Outbound socket connection blocked in tests: {args!r}")

    def _blocked_requests(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Outbound requests call blocked in tests: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _blocked_socket)
    monkeypatch.setattr(requests.Session, "request", _blocked_requests)

    with suppress(ImportError):
        from curl_cffi import requests as cffi_requests

        def _blocked_cffi(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"Outbound curl_cffi call blocked in tests: {args!r}")

        monkeypatch.setattr(cffi_requests.Session, "request", _blocked_cffi)
        monkeypatch.setattr(cffi_requests, "post", _blocked_cffi)


def make_fake_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(json.dumps({"sub": "test", "exp": int(exp)}).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"{header}.{payload}.sig"


class FakeGarminClient:
    """Deterministic in-memory stand-in for garminconnect.Garmin."""

    def __init__(self, tokens: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._tokens = tokens or {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "fake-refresh-token",
            "di_client_id": "fake-client",
        }
        self.client = self
        self.display_name: str | None = "mock-athlete"
        self.handlers: dict[str, Any] = {}
        self.refresh_count = 0

    def _record(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        handler = self.handlers.get(name)
        if callable(handler):
            return handler(*args, **kwargs)
        if isinstance(handler, Exception):
            raise handler
        return handler

    def dumps(self) -> str:
        return json.dumps(self._tokens)

    def loads(self, raw: str) -> None:
        self._tokens = json.loads(raw)

    def _refresh_session(self) -> None:
        self.refresh_count += 1
        handler = self.handlers.get("_refresh_session")
        if callable(handler):
            new_tokens = handler()
            if isinstance(new_tokens, dict):
                self._tokens = new_tokens
            return
        if isinstance(handler, Exception):
            raise handler
        self._tokens = {
            "di_token": make_fake_jwt(time.time() + 7200),
            "di_refresh_token": "rotated-refresh-token",
            "di_client_id": "fake-client",
        }

    def get_sleep_data(self, cdate: str) -> Any:
        return self._record("get_sleep_data", cdate)

    def get_hrv_data(self, cdate: str) -> Any:
        return self._record("get_hrv_data", cdate)

    def get_hrv_data_range(self, start: str, end: str) -> Any:
        return self._record("get_hrv_data_range", start, end)

    def get_morning_training_readiness(self, cdate: str) -> Any:
        return self._record("get_morning_training_readiness", cdate)

    def get_training_readiness(self, cdate: str) -> Any:
        return self._record("get_training_readiness", cdate)

    def get_user_summary(self, cdate: str) -> Any:
        return self._record("get_user_summary", cdate)

    def get_body_battery(self, startdate: str, enddate: str | None = None) -> Any:
        return self._record("get_body_battery", startdate, enddate)

    def get_stress_data(self, cdate: str) -> Any:
        return self._record("get_stress_data", cdate)

    def get_rhr_day(self, cdate: str) -> Any:
        return self._record("get_rhr_day", cdate)

    def get_heart_rates(self, cdate: str) -> Any:
        return self._record("get_heart_rates", cdate)

    def get_activities(
        self,
        start: int = 0,
        limit: int = 20,
        activitytype: str | None = None,
    ) -> Any:
        return self._record("get_activities", start=start, limit=limit, activitytype=activitytype)

    def get_activities_by_date(
        self,
        startdate: str,
        enddate: str | None = None,
        activitytype: str | None = None,
    ) -> Any:
        return self._record(
            "get_activities_by_date", startdate, enddate, activitytype=activitytype
        )

    def get_activity(self, activity_id: str) -> Any:
        return self._record("get_activity", activity_id)

    def get_activity_splits(self, activity_id: str) -> Any:
        return self._record("get_activity_splits", activity_id)

    def get_activity_hr_in_timezones(self, activity_id: str) -> Any:
        return self._record("get_activity_hr_in_timezones", activity_id)

    def get_activity_weather(self, activity_id: str) -> Any:
        return self._record("get_activity_weather", activity_id)

    def get_training_status(self, cdate: str) -> Any:
        return self._record("get_training_status", cdate)

    def get_max_metrics(self, cdate: str) -> Any:
        return self._record("get_max_metrics", cdate)

    def get_personal_record(self) -> Any:
        return self._record("get_personal_record")

    def get_scheduled_workouts(self, year: int, month: int) -> Any:
        return self._record("get_scheduled_workouts", year, month)

    def get_workouts(
        self,
        start: int = 0,
        limit: int = 50,
        sport_type_keys: list[str] | None = None,
    ) -> Any:
        return self._record(
            "get_workouts", start=start, limit=limit, sport_type_keys=sport_type_keys
        )

    def upload_workout(self, workout: dict[str, Any]) -> Any:
        return self._record("upload_workout", workout)

    def upload_running_workout(self, workout: dict[str, Any]) -> Any:
        raise AssertionError("Use upload_workout(dict) instead of upload_running_workout(dict)!")

    def schedule_workout(self, workout_id: int, date_str: str) -> Any:
        return self._record("schedule_workout", workout_id, date_str)

    def unschedule_workout(self, schedule_id: int) -> Any:
        return self._record("unschedule_workout", schedule_id)

    def reschedule_workout(self, schedule_id: int, target_date: str) -> Any:
        return self._record("reschedule_workout", schedule_id, target_date)

    def delete_workout(self, workout_id: int) -> Any:
        return self._record("delete_workout", workout_id)


def build_test_app(
    tmp_path: Path,
    *,
    read_only: bool = True,
    dry_run: bool = False,
    api_key: str = TEST_API_KEY,
    fake_client: FakeGarminClient | None = None,
    seed_token: bool = True,
) -> tuple[Any, FakeGarminClient, SQLiteStorage, Settings]:
    state_dir = tmp_path / "state"
    settings = Settings(
        host="127.0.0.1",
        port=8421,
        allow_loopback=True,
        api_key=api_key,
        read_only=read_only,
        dry_run=dry_run,
        timezone="UTC",
        state_dir=state_dir,
    )
    assert settings.token_path is not None
    assert settings.cache_db_path is not None
    storage = SQLiteStorage(settings.cache_db_path)
    token_store = AtomicTokenStore(settings.token_path)
    client = fake_client or FakeGarminClient()
    if seed_token:
        token_store.save(json.loads(client.dumps()))
    breaker = CircuitBreaker(storage)
    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        max_concurrency=2,
        client_factory=lambda: client,
    )
    app = create_app(
        settings,
        storage=storage,
        adapter=adapter,
        token_store=token_store,
        circuit_breaker=breaker,
    )
    return app, client, storage, settings
