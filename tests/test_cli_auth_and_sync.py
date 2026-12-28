"""Tests for interactive MFA auth CLI and background sync CLI."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path
from typing import Any

from garminconnect import GarminConnectAuthenticationError

from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import STATE_CLOSED, STATE_OPEN_AUTH_REQUIRED, CircuitBreaker
from garmin_for_muse.cli_auth import build_parser as build_auth_parser
from garmin_for_muse.cli_auth import perform_interactive_login
from garmin_for_muse.cli_sync import build_parser as build_sync_parser
from garmin_for_muse.cli_sync import run_activities_sync, run_morning_sync
from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import GarminAdapter
from garmin_for_muse.service import GarminForMuseService
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore
from tests.conftest import FakeGarminClient, make_fake_jwt


class FakeMfaGarmin:
    def __init__(self, expected_code: str = "654321") -> None:
        self.expected_code = expected_code
        self.mfa_attempts: list[str] = []
        self.client = self
        self._tokens = {
            "di_token": make_fake_jwt(time.time() + 3600),
            "di_refresh_token": "secret-refresh-xyz",
            "di_client_id": "client-xyz",
        }

    def login(self) -> tuple[str, dict[str, str]]:
        return ("needs_mfa", {"ticket": "fake-ticket"})

    def resume_login(self, state: dict[str, str], code: str) -> tuple[str, Any]:
        self.mfa_attempts.append(code)
        if code != self.expected_code:
            raise GarminConnectAuthenticationError("Invalid MFA code")
        return ("ok", None)

    def dumps(self) -> str:
        return json.dumps(self._tokens)


def test_cli_parser_program_names() -> None:
    assert build_auth_parser().prog == "garmin-for-muse-auth"
    assert build_sync_parser().prog == "garmin-for-muse-sync"


def test_cli_auth_interactive_mfa_retry_and_breaker_reset(tmp_path: Path) -> None:
    token_path = tmp_path / "state" / "garmin_tokens.json"
    db_path = tmp_path / "state" / "cache.db"
    audit_path = tmp_path / "state" / "audit.jsonl"

    # Pre-open circuit breaker in OPEN_AUTH_REQUIRED state.
    storage = SQLiteStorage(db_path)
    breaker = CircuitBreaker(storage)
    breaker.record_http_error(401, reason="expired")
    assert breaker.snapshot()["state"] == STATE_OPEN_AUTH_REQUIRED
    storage.close()

    fake_garmin = FakeMfaGarmin(expected_code="654321")
    inputs = iter(["000000", "654321"])
    outputs: list[str] = []

    exit_code = perform_interactive_login(
        email="athlete@example.com",
        token_path=token_path,
        db_path=db_path,
        audit_path=audit_path,
        garmin_factory=lambda _e, _p: fake_garmin,
        input_fn=lambda _prompt: next(inputs),
        password_fn=lambda _prompt: "top-secret-password",
        output_fn=outputs.append,
    )

    assert exit_code == 0
    assert fake_garmin.mfa_attempts == ["000000", "654321"]
    assert token_path.exists()
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600

    # Breaker must be reset to CLOSED.
    storage2 = SQLiteStorage(db_path)
    breaker2 = CircuitBreaker(storage2)
    assert breaker2.snapshot()["state"] == STATE_CLOSED
    storage2.close()

    # Password, MFA codes, and refresh token must NEVER appear in audit log or token file.
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "top-secret-password" not in audit_text
    assert "654321" not in audit_text
    assert "000000" not in audit_text
    assert "secret-refresh-xyz" not in audit_text
    token_text = token_path.read_text(encoding="utf-8")
    assert "top-secret-password" not in token_text
    assert "654321" not in token_text


def test_cli_sync_morning_skips_when_confirmed_and_activities_respects_breaker(tmp_path: Path) -> None:
    settings = Settings(
        host="127.0.0.1",
        allow_loopback=True,
        api_key="a" * 64,
        timezone="UTC",
        state_dir=tmp_path / "state",
    )
    assert settings.cache_db_path is not None
    assert settings.token_path is not None
    assert settings.audit_log_path is not None

    storage = SQLiteStorage(settings.cache_db_path)
    breaker = CircuitBreaker(storage)
    token_store = AtomicTokenStore(settings.token_path)
    audit = AuditLogger(settings.audit_log_path)
    fake = FakeGarminClient()
    token_store.save(json.loads(fake.dumps()))
    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        client_factory=lambda: fake,
    )
    service = GarminForMuseService(settings=settings, storage=storage, adapter=adapter)

    today = service.today_local().isoformat()
    storage.sync_state_set(f"morning_confirmed:{today}", True)
    assert run_morning_sync(service=service, storage=storage, circuit_breaker=breaker, audit=audit) == 0
    assert fake.calls == []

    # Open breaker -> activities sync skips Garmin cleanly.
    breaker.record_http_error(429, retry_after_header="300")
    assert run_activities_sync(service=service, storage=storage, circuit_breaker=breaker, audit=audit) == 0
    assert fake.calls == []

    # Reset breaker -> activities sync updates last_activity_id.
    breaker.reset_after_reauth()
    fake.handlers["get_activities"] = [{"activityId": 9001, "activityName": "Morning Run"}]
    assert run_activities_sync(service=service, storage=storage, circuit_breaker=breaker, audit=audit) == 0
    assert storage.sync_state_get("last_activity_id") == 9001
    storage.close()
