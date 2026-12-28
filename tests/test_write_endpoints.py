"""Tests for guarded write endpoints: read-only, dry-run, idempotency, conflict, partial failure."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from garmin_for_muse.garmin_adapter import GarminUpstreamError
from garmin_for_muse.models import CreateAndScheduleWorkoutRequest, CreateWorkoutRequest
from garmin_for_muse.service import _canonical_request_hash
from tests.conftest import TEST_API_KEY, FakeGarminClient, build_test_app, make_fake_jwt

AUTH = {"Authorization": f"Bearer {TEST_API_KEY}"}


def _future_date(days: int = 10) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


def _sample_create_workout_body(*, sport: str = "running", dry_run: bool = False) -> dict[str, Any]:
    return {
        "name": "Threshold 3x10",
        "sport": sport,
        "description": "Structured session",
        "dry_run": dry_run,
        "steps": [
            {"step_type": "warmup", "duration_seconds": 600, "target": {"type": "heart_rate_zone", "zone": 2}},
            {
                "step_type": "repeat",
                "repeat_count": 3,
                "steps": [
                    {"step_type": "interval", "duration_seconds": 600, "target": {"type": "pace", "min_value": 3.8, "max_value": 4.1}},
                    {"step_type": "recovery", "duration_seconds": 180, "target": {"type": "no_target"}},
                ],
            },
            {"step_type": "cooldown", "duration_seconds": 600, "target": {"type": "no_target"}},
        ],
    }


def _sample_workout_body(scheduled_date: str, *, sport: str = "running", dry_run: bool = False) -> dict[str, Any]:
    return {
        "name": "Threshold 3x10",
        "sport": sport,
        "scheduled_date": scheduled_date,
        "description": "Structured session",
        "dry_run": dry_run,
        "steps": [
            {"step_type": "warmup", "duration_seconds": 600, "target": {"type": "heart_rate_zone", "zone": 2}},
            {
                "step_type": "repeat",
                "repeat_count": 3,
                "steps": [
                    {"step_type": "interval", "duration_seconds": 600, "target": {"type": "pace", "min_value": 3.8, "max_value": 4.1}},
                    {"step_type": "recovery", "duration_seconds": 180, "target": {"type": "no_target"}},
                ],
            },
            {"step_type": "cooldown", "duration_seconds": 600, "target": {"type": "no_target"}},
        ],
    }


def test_read_only_blocks_writes_but_allows_dry_run(tmp_path: Path) -> None:
    target = _future_date(15)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    app, fake, storage, _ = build_test_app(tmp_path, read_only=True, fake_client=fake)
    with TestClient(app) as client:
        r_blocked = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "k-ro-0001"},
            json=_sample_workout_body(target),
        )
        assert r_blocked.status_code == 403
        assert r_blocked.json()["error"] == "read_only_mode"

        r_dry = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "X-Dry-Run": "true"},
            json=_sample_workout_body(target),
        )
        assert r_dry.status_code == 200
        assert r_dry.json()["dry_run"] is True
        assert all(name != "upload_workout" for name, _, _ in fake.calls)
    storage.close()


def test_create_and_schedule_validations_and_conflict(tmp_path: Path) -> None:
    target = _future_date(12)
    far = _future_date(185)
    past = _future_date(-1)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {
        "calendarItems": [{"id": 99, "workoutId": 88, "date": target, "itemType": "workout"}]
    }
    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        # Non-running sports rejected
        for unsupported_sport in ("cycling", "swimming", "strength_training"):
            r_sport = client.post(
                "/v1/workouts/create-and-schedule",
                headers={**AUTH, "Idempotency-Key": f"k-sport-{unsupported_sport[:3]}"},
                json=_sample_workout_body(target, sport=unsupported_sport),
            )
            assert r_sport.status_code == 422
            assert r_sport.json()["error"] == "sport_not_supported"

        # Horizon checks
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "k-past-001"},
            json=_sample_workout_body(past),
        ).status_code == 422
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "k-far-0001"},
            json=_sample_workout_body(far),
        ).status_code == 422

        # Missing Idempotency-Key
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers=AUTH,
            json=_sample_workout_body(target),
        ).status_code == 400

        # Occupied date conflict
        r_conflict = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "k-conflict"},
            json=_sample_workout_body(target),
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error"] == "schedule_conflict"
    storage.close()


def test_create_and_schedule_fail_closed_on_calendar_error(tmp_path: Path) -> None:
    target = _future_date(20)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = RuntimeError("garmin down")
    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        r = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "k-fail-closed"},
            json=_sample_workout_body(target),
        )
        assert r.status_code == 502
        assert r.json()["error"] == "calendar_check_failed"
        assert all(name != "upload_workout" for name, _, _ in fake.calls)
    storage.close()


def test_create_and_schedule_success_idempotency_replay_and_mismatch(tmp_path: Path) -> None:
    target = _future_date(25)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    fake.handlers["upload_workout"] = {"workoutId": 4242}
    fake.handlers["schedule_workout"] = {"workoutScheduleId": 9898}

    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    body = _sample_workout_body(target)
    with TestClient(app) as client:
        r1 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-create-1"},
            json=body,
        )
        assert r1.status_code == 201
        assert r1.json()["workout_id"] == 4242
        assert r1.json()["schedule_id"] == 9898
        assert r1.json()["replayed"] is False

        calls_before = len(fake.calls)
        r2 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-create-1"},
            json=body,
        )
        assert r2.status_code == 201
        assert r2.headers.get("X-Idempotency-Replayed") == "true"
        assert r2.json()["replayed"] is True
        assert len(fake.calls) == calls_before

        different_body = {**body, "name": "Different Name"}
        r3 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-create-1"},
            json=different_body,
        )
        assert r3.status_code == 409
        assert r3.json()["error"] == "idempotency_key_conflict"
    storage.close()


def test_partial_failure_returns_502_and_is_cached_for_idempotency(tmp_path: Path) -> None:
    target = _future_date(30)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    fake.handlers["upload_workout"] = {"workoutId": 7777}
    fake.handlers["schedule_workout"] = GarminUpstreamError(502, "schedule exploded")

    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    body = _sample_workout_body(target)
    with TestClient(app) as client:
        r1 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-partial-1"},
            json=body,
        )
        assert r1.status_code == 502
        assert r1.json()["error"] == "schedule_failed_after_create"
        assert r1.json()["workout_id"] == 7777

        upload_calls_1 = sum(1 for name, _, _ in fake.calls if name == "upload_workout")
        r2 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-partial-1"},
            json=body,
        )
        assert r2.status_code == 502
        assert r2.headers.get("X-Idempotency-Replayed") == "true"
        assert r2.json()["workout_id"] == 7777
        upload_calls_2 = sum(1 for name, _, _ in fake.calls if name == "upload_workout")
        assert upload_calls_1 == 1
        assert upload_calls_2 == 1
    storage.close()


def test_unschedule_reschedule_and_delete_guards(tmp_path: Path) -> None:
    target_free = _future_date(40)
    target_busy = _future_date(41)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {
        "calendarItems": [
            {"id": 500, "workoutId": 123, "date": target_busy, "itemType": "workout"}
        ]
    }
    fake.handlers["unschedule_workout"] = {"ok": True}
    fake.handlers["reschedule_workout"] = {"ok": True}
    fake.handlers["delete_workout"] = {"ok": True}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        # Unschedule
        r_un = client.delete("/v1/workouts/schedule/500", headers=AUTH)
        assert r_un.status_code == 200
        assert r_un.json()["unscheduled"] is True

        # Reschedule to occupied date -> 409
        r_res_conflict = client.post(
            "/v1/workouts/reschedule",
            headers={**AUTH, "Idempotency-Key": "res-key-01"},
            json={"schedule_id": 999, "target_date": target_busy},
        )
        assert r_res_conflict.status_code == 409

        # Reschedule to free date -> 200
        r_res_ok = client.post(
            "/v1/workouts/reschedule",
            headers={**AUTH, "Idempotency-Key": "res-key-02"},
            json={"schedule_id": 500, "target_date": target_free},
        )
        assert r_res_ok.status_code == 200

        # Delete scheduled workout without force -> 409
        r_del_blocked = client.delete("/v1/workouts/123", headers=AUTH)
        assert r_del_blocked.status_code == 409
        assert r_del_blocked.json()["error"] == "workout_still_scheduled"

        # Delete with force=true -> 200
        r_del_force = client.delete("/v1/workouts/123?force=true", headers=AUTH)
        assert r_del_force.status_code == 200
        assert r_del_force.json()["deleted"] is True
        assert r_del_force.json()["forced"] is True
    storage.close()


def _read_audit_lines(audit_path: Path) -> list[dict[str, Any]]:
    raw = audit_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in raw.strip().splitlines() if line.strip()]


def test_audit_records_exact_dry_run_business_ids_and_redacts_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _future_date(18)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    fake.handlers["upload_workout"] = {"workoutId": 5151}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)

    def failing_schedule(_workout_id: int, _date_str: str) -> dict[str, Any]:
        raise GarminUpstreamError(
            502,
            "upstream failed with Bearer leak-token-123 and eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig123",
        )

    monkeypatch.setattr(app.state.service.adapter, "schedule_workout", failing_schedule)
    audit_path = app.state.audit.path
    with TestClient(app) as client:
        # 1. Body dry_run on create-and-schedule
        body_dry = _sample_workout_body(target, dry_run=True)
        body_dry["name"] = "Secret Workout Name"
        body_dry["description"] = "Private athlete notes"
        r1 = client.post(
            "/v1/workouts/create-and-schedule",
            headers=AUTH,
            json=body_dry,
        )
        assert r1.status_code == 200

        # 2. Query dry_run on unschedule
        r2 = client.delete("/v1/workouts/schedule/444?dry_run=true", headers=AUTH)
        assert r2.status_code == 200

        # 3. Query dry_run on delete
        r3 = client.delete("/v1/workouts/555?dry_run=true", headers=AUTH)
        assert r3.status_code == 200

        # 4. Body dry_run on reschedule
        r4 = client.post(
            "/v1/workouts/reschedule",
            headers=AUTH,
            json={"schedule_id": 444, "target_date": target, "dry_run": True},
        )
        assert r4.status_code == 200

        # 5. Partial failure 502 with secret in upstream error
        r5 = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-audit-502"},
            json=_sample_workout_body(target),
        )
        assert r5.status_code == 502
        assert "[REDACTED]" in r5.json()["details"]["upstream_error"]
        assert "leak-token-123" not in r5.text
        assert "eyJhbGciOiJIUzI1NiJ9" not in r5.text

    lines = _read_audit_lines(audit_path)
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert "Secret Workout Name" not in raw_audit
    assert "Private athlete notes" not in raw_audit
    assert "leak-token-123" not in raw_audit
    assert "eyJhbGciOiJIUzI1NiJ9" not in raw_audit

    assert lines[0]["dry_run"] is True
    assert lines[0]["details"]["target_date"] == target
    assert lines[1]["dry_run"] is True
    assert lines[1]["details"]["schedule_id"] == 444
    assert lines[2]["dry_run"] is True
    assert lines[2]["details"]["workout_id"] == 555
    assert lines[3]["dry_run"] is True
    assert lines[3]["details"]["schedule_id"] == 444
    assert lines[3]["details"]["target_date"] == target
    assert lines[4]["status_code"] == 502
    assert lines[4]["details"]["workout_id"] == 5151
    assert lines[4]["details"]["error"] == "schedule_failed_after_create"
    assert lines[4]["details"]["replayed"] is False
    storage.close()


def test_audit_writes_entry_on_unhandled_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _future_date(19)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)

    def boom(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, Any], bool]:
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(app.state.service, "create_and_schedule_workout", boom)
    audit_path = app.state.audit.path
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-boom-01"},
            json=_sample_workout_body(target),
        )
        assert r.status_code == 500

    lines = _read_audit_lines(audit_path)
    assert len(lines) == 1
    assert lines[0]["event"] == "unhandled_error"
    assert lines[0]["status_code"] == 500
    assert lines[0]["details"]["error"] == "RuntimeError"
    storage.close()


def test_idempotency_key_normalization_bounds_and_in_progress_release(tmp_path: Path) -> None:
    target = _future_date(22)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    fake.handlers["upload_workout"] = {"workoutId": 6060}
    fake.handlers["schedule_workout"] = {"workoutScheduleId": 7070}

    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    body = _sample_workout_body(target)
    with TestClient(app) as client:
        # Invalid keys rejected with 400 (including on dry_run)
        for bad_key in ("short", "a" * 129, "bad key space", "bad/slash"):
            r_bad = client.post(
                "/v1/workouts/create-and-schedule",
                headers={**AUTH, "Idempotency-Key": bad_key},
                json=body,
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["error"] == "invalid_idempotency_key"

        r_bad_dry = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "short"},
            json=_sample_workout_body(target, dry_run=True),
        )
        assert r_bad_dry.status_code == 400
        assert r_bad_dry.json()["error"] == "invalid_idempotency_key"

        # Whitespace-only treated as missing
        r_ws = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "   "},
            json=body,
        )
        assert r_ws.status_code == 400
        assert r_ws.json()["error"] == "missing_idempotency_key"

        # Pre-mutation failure releases in_progress reservation so retry succeeds
        fake.handlers["get_scheduled_workouts"] = RuntimeError("temp outage")
        r_fail = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-retry-ok"},
            json=body,
        )
        assert r_fail.status_code == 502
        fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}

        # First real write succeeds with padded key
        r_ok = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "  idem-retry-ok  "},
            json=body,
        )
        assert r_ok.status_code == 201
        assert r_ok.json()["replayed"] is False

        # Unpadded key replays cleanly
        r_replay = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-retry-ok"},
            json=body,
        )
        assert r_replay.status_code == 201
        assert r_replay.json()["replayed"] is True
        assert r_replay.headers.get("X-Idempotency-Replayed") == "true"

        # Existing in_progress row returns 409 idempotency_key_in_progress
        service = app.state.service
        req_obj = CreateAndScheduleWorkoutRequest.model_validate(body)
        req_hash = _canonical_request_hash(
            "POST", "/v1/workouts/create-and-schedule", req_obj.model_dump()
        )
        outcome, _ = service.storage.idempotency_reserve(
            idem_key="idem-busy-01",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash=req_hash,
            in_progress_ttl_seconds=300,
        )
        assert outcome == "acquired"
        r_busy = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-busy-01"},
            json=body,
        )
        assert r_busy.status_code == 409
        assert r_busy.json()["error"] == "idempotency_key_in_progress"
    storage.close()


def test_concurrent_create_and_schedule_serializes_without_duplicates(tmp_path: Path) -> None:
    target = _future_date(28)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    upload_count = 0

    def slow_upload(_payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal upload_count
        upload_count += 1
        time.sleep(0.08)
        return {"workoutId": 8181}

    fake.handlers["upload_workout"] = slow_upload
    fake.handlers["schedule_workout"] = {"workoutScheduleId": 9191}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    service = app.state.service
    req = CreateAndScheduleWorkoutRequest.model_validate(_sample_workout_body(target))

    results: list[tuple[int, dict[str, Any], bool]] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            results.append(
                service.create_and_schedule_workout(req, idem_key="idem-concurrent-01")
            )
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    assert upload_count == 1
    assert len(results) == 2
    assert sorted(replayed for _, _, replayed in results) == [False, True]
    assert all(status == 201 and body["workout_id"] == 8181 for status, body, _ in results)
    storage.close()


def test_write_payload_hardening_c4(tmp_path: Path) -> None:
    target = _future_date(16)
    fake = FakeGarminClient()
    fake.handlers["get_scheduled_workouts"] = {"calendarItems": []}
    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        # Blank name -> 422
        bad_name = _sample_workout_body(target)
        bad_name["name"] = "   "
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-name"},
            json=bad_name,
        ).status_code == 422

        # Padded name trimmed in dry_run preview
        padded = _sample_workout_body(target, dry_run=True)
        padded["name"] = "  Easy Run  "
        r_pad = client.post("/v1/workouts/create-and-schedule", headers=AUTH, json=padded)
        assert r_pad.status_code == 200
        assert r_pad.json()["payload_preview"]["workoutName"] == "Easy Run"

        # Invalid target bounds & contradictory target fields
        bad_targets: list[dict[str, Any]] = [
            {"type": "pace", "min_value": 0.0, "max_value": 4.0},
            {"type": "pace", "min_value": 3.5, "max_value": 13.0},
            {"type": "pace", "min_value": 3.8, "max_value": 4.1, "zone": 2},
            {"type": "heart_rate_bpm", "min_value": 25, "max_value": 140},
            {"type": "heart_rate_bpm", "min_value": 140, "max_value": 260},
            {"type": "no_target", "zone": 1},
            {"type": "heart_rate_zone", "zone": 2, "min_value": 120},
        ]
        for target_spec in bad_targets:
            body = _sample_workout_body(target)
            body["steps"] = [
                {"step_type": "warmup", "duration_seconds": 300, "target": target_spec}
            ]
            assert client.post(
                "/v1/workouts/create-and-schedule",
                headers={**AUTH, "Idempotency-Key": "idem-c4-target"},
                json=body,
            ).status_code == 422

        # Valid heart_rate_bpm
        hr_ok = _sample_workout_body(target, dry_run=True)
        hr_ok["steps"] = [
            {
                "step_type": "warmup",
                "duration_seconds": 600,
                "target": {"type": "heart_rate_bpm", "min_value": 140, "max_value": 165},
            }
        ]
        assert client.post("/v1/workouts/create-and-schedule", headers=AUTH, json=hr_ok).status_code == 200

        # Multiple end conditions -> 422
        multi_end = _sample_workout_body(target)
        multi_end["steps"] = [
            {"step_type": "warmup", "duration_seconds": 300, "distance_meters": 1000}
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-end1"},
            json=multi_end,
        ).status_code == 422

        lap_plus_dur = _sample_workout_body(target)
        lap_plus_dur["steps"] = [
            {"step_type": "warmup", "duration_seconds": 300, "lap_button": True}
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-end2"},
            json=lap_plus_dur,
        ).status_code == 422

        # Repeat with duration_seconds or non-no_target -> 422
        bad_repeat = _sample_workout_body(target)
        bad_repeat["steps"] = [
            {
                "step_type": "repeat",
                "repeat_count": 2,
                "duration_seconds": 60,
                "steps": [{"step_type": "interval", "duration_seconds": 60}],
            }
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-rep1"},
            json=bad_repeat,
        ).status_code == 422

        bad_repeat_target = _sample_workout_body(target)
        bad_repeat_target["steps"] = [
            {
                "step_type": "repeat",
                "repeat_count": 2,
                "target": {"type": "heart_rate_zone", "zone": 2},
                "steps": [{"step_type": "interval", "duration_seconds": 60}],
            }
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-rep2"},
            json=bad_repeat_target,
        ).status_code == 422

        # Non-repeat with repeat_count -> 422
        non_rep = _sample_workout_body(target)
        non_rep["steps"] = [
            {"step_type": "interval", "duration_seconds": 60, "repeat_count": 2}
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-rep3"},
            json=non_rep,
        ).status_code == 422

        # Repeat nesting depth > 3 -> 422
        nested: dict[str, Any] = {"step_type": "interval", "duration_seconds": 60}
        for _ in range(4):
            nested = {"step_type": "repeat", "repeat_count": 2, "steps": [nested]}
        deep_body = _sample_workout_body(target)
        deep_body["steps"] = [nested]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-deep"},
            json=deep_body,
        ).status_code == 422

        # Total steps > 50 -> 422
        too_many = _sample_workout_body(target)
        too_many["steps"] = [
            {"step_type": "interval", "duration_seconds": 60} for _ in range(51)
        ]
        assert client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c4-many"},
            json=too_many,
        ).status_code == 422

        # Path parameter gt=0 validation
        for bad_path in (
            "/v1/workouts/schedule/0",
            "/v1/workouts/schedule/-1",
            "/v1/workouts/0",
            "/v1/workouts/-5",
        ):
            assert client.delete(bad_path, headers=AUTH).status_code == 422
    storage.close()


def test_schedule_id_fallback_reread_c5(tmp_path: Path) -> None:
    target = _future_date(26)
    fake = FakeGarminClient()
    month_reads = 0

    def calendar_handler(_year: int, _month: int) -> dict[str, Any]:
        nonlocal month_reads
        month_reads += 1
        if month_reads == 1:
            return {"calendarItems": []}
        return {
            "calendarItems": [
                {"id": 9944, "workoutId": 4499, "date": target, "itemType": "workout"}
            ]
        }

    fake.handlers["get_scheduled_workouts"] = calendar_handler
    fake.handlers["upload_workout"] = {"workoutId": 4499}
    fake.handlers["schedule_workout"] = {}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        r = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c5-ok01"},
            json=_sample_workout_body(target),
        )
        assert r.status_code == 201
        assert r.json()["workout_id"] == 4499
        assert r.json()["schedule_id"] == 9944
        assert month_reads == 2
    storage.close()


def test_schedule_id_fallback_failure_still_returns_201(tmp_path: Path) -> None:
    target = _future_date(27)
    fake = FakeGarminClient()
    month_reads = 0

    def flaky_calendar(_year: int, _month: int) -> dict[str, Any]:
        nonlocal month_reads
        month_reads += 1
        if month_reads == 1:
            return {"calendarItems": []}
        raise RuntimeError("transient read error")

    fake.handlers["get_scheduled_workouts"] = flaky_calendar
    fake.handlers["upload_workout"] = {"workoutId": 5500}
    fake.handlers["schedule_workout"] = {}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        r = client.post(
            "/v1/workouts/create-and-schedule",
            headers={**AUTH, "Idempotency-Key": "idem-c5-fail"},
            json=_sample_workout_body(target),
        )
        assert r.status_code == 201
        assert r.json()["workout_id"] == 5500
        assert r.json()["schedule_id"] is None
    storage.close()


@pytest.mark.parametrize("path", ["/v1/workouts/schedule/0", "/v1/workouts/0"])
def test_delete_routes_reject_non_positive_ids(tmp_path: Path, path: str) -> None:
    app, _, storage, _ = build_test_app(tmp_path, read_only=True)
    with TestClient(app) as client:
        assert client.delete(path, headers=AUTH).status_code == 422
    storage.close()


def test_create_workout_read_only_blocks_writes_and_allows_dry_run(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    app, fake, storage, _ = build_test_app(tmp_path, read_only=True, fake_client=fake)
    with TestClient(app) as client:
        r_blocked = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-ro-01"},
            json=_sample_create_workout_body(),
        )
        assert r_blocked.status_code == 403
        assert r_blocked.json()["error"] == "read_only_mode"
        assert fake.calls == []

        for label, url, headers, body in (
            ("header", "/v1/workouts", {**AUTH, "X-Dry-Run": "true"}, _sample_create_workout_body()),
            ("body", "/v1/workouts", AUTH, _sample_create_workout_body(dry_run=True)),
            ("query", "/v1/workouts?dry_run=true", AUTH, _sample_create_workout_body()),
        ):
            r_dry = client.post(url, headers=headers, json=body)
            assert r_dry.status_code == 200, label
            payload = r_dry.json()
            assert payload["dry_run"] is True
            assert payload["action"] == "create_workout"
            assert payload["validated"] is True
            assert payload["conflicts"] == []
            assert payload["payload_preview"]["workoutName"] == "Threshold 3x10"
            assert fake.calls == [], label
    storage.close()


def test_create_workout_validations_without_scheduled_date(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    with TestClient(app) as client:
        # scheduled_date rejected by extra="forbid"
        with_date = {**_sample_create_workout_body(), "scheduled_date": _future_date(10)}
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-date-1"},
            json=with_date,
        ).status_code == 422

        # Unknown extra field rejected by extra="forbid"
        with_extra = {**_sample_create_workout_body(), "unexpected": True}
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-extra1"},
            json=with_extra,
        ).status_code == 422

        # Non-running sports rejected
        for unsupported_sport in ("cycling", "swimming", "strength_training"):
            r_sport = client.post(
                "/v1/workouts",
                headers={**AUTH, "Idempotency-Key": f"k-cw-{unsupported_sport[:3]}"},
                json=_sample_create_workout_body(sport=unsupported_sport),
            )
            assert r_sport.status_code == 422
            assert r_sport.json()["error"] == "sport_not_supported"

        # Blank name -> 422; padded name trimmed in dry_run preview
        bad_name = _sample_create_workout_body()
        bad_name["name"] = "   "
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-name01"},
            json=bad_name,
        ).status_code == 422

        padded = _sample_create_workout_body(dry_run=True)
        padded["name"] = "  Easy Run  "
        r_pad = client.post("/v1/workouts", headers=AUTH, json=padded)
        assert r_pad.status_code == 200
        assert r_pad.json()["payload_preview"]["workoutName"] == "Easy Run"

        # Invalid target bounds & contradictory fields -> 422
        bad_targets: list[dict[str, Any]] = [
            {"type": "pace", "min_value": 0.0, "max_value": 4.0},
            {"type": "pace", "min_value": 3.5, "max_value": 13.0},
            {"type": "pace", "min_value": 3.8, "max_value": 4.1, "zone": 2},
            {"type": "heart_rate_bpm", "min_value": 25, "max_value": 140},
            {"type": "heart_rate_bpm", "min_value": 140, "max_value": 260},
            {"type": "no_target", "zone": 1},
            {"type": "heart_rate_zone", "zone": 2, "min_value": 120},
        ]
        for target_spec in bad_targets:
            body = _sample_create_workout_body()
            body["steps"] = [
                {"step_type": "warmup", "duration_seconds": 300, "target": target_spec}
            ]
            assert client.post(
                "/v1/workouts",
                headers={**AUTH, "Idempotency-Key": "k-cw-target"},
                json=body,
            ).status_code == 422

        # Multiple end conditions -> 422
        multi_end = _sample_create_workout_body()
        multi_end["steps"] = [
            {"step_type": "warmup", "duration_seconds": 300, "distance_meters": 1000}
        ]
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-end001"},
            json=multi_end,
        ).status_code == 422

        # Invalid repeat (duration, non-no_target, depth > 3) -> 422
        bad_repeat = _sample_create_workout_body()
        bad_repeat["steps"] = [
            {
                "step_type": "repeat",
                "repeat_count": 2,
                "duration_seconds": 60,
                "steps": [{"step_type": "interval", "duration_seconds": 60}],
            }
        ]
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-rep001"},
            json=bad_repeat,
        ).status_code == 422

        bad_repeat_target = _sample_create_workout_body()
        bad_repeat_target["steps"] = [
            {
                "step_type": "repeat",
                "repeat_count": 2,
                "target": {"type": "heart_rate_zone", "zone": 2},
                "steps": [{"step_type": "interval", "duration_seconds": 60}],
            }
        ]
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-rep002"},
            json=bad_repeat_target,
        ).status_code == 422

        nested: dict[str, Any] = {"step_type": "interval", "duration_seconds": 60}
        for _ in range(4):
            nested = {"step_type": "repeat", "repeat_count": 2, "steps": [nested]}
        deep_body = _sample_create_workout_body()
        deep_body["steps"] = [nested]
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-deep01"},
            json=deep_body,
        ).status_code == 422

        # Total steps > 50 -> 422
        too_many = _sample_create_workout_body()
        too_many["steps"] = [
            {"step_type": "interval", "duration_seconds": 60} for _ in range(51)
        ]
        assert client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "k-cw-many01"},
            json=too_many,
        ).status_code == 422

        # Missing / whitespace / malformed Idempotency-Key
        r_missing = client.post(
            "/v1/workouts",
            headers=AUTH,
            json=_sample_create_workout_body(),
        )
        assert r_missing.status_code == 400
        assert r_missing.json()["error"] == "missing_idempotency_key"

        r_ws = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "   "},
            json=_sample_create_workout_body(),
        )
        assert r_ws.status_code == 400
        assert r_ws.json()["error"] == "missing_idempotency_key"

        for bad_key in ("short", "a" * 129, "bad key space", "bad/slash"):
            r_bad = client.post(
                "/v1/workouts",
                headers={**AUTH, "Idempotency-Key": bad_key},
                json=_sample_create_workout_body(),
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["error"] == "invalid_idempotency_key"

        r_bad_dry = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "short"},
            json=_sample_create_workout_body(dry_run=True),
        )
        assert r_bad_dry.status_code == 400
        assert r_bad_dry.json()["error"] == "invalid_idempotency_key"

        assert fake.calls == []
    storage.close()


def test_create_workout_success_idempotency_replay_conflict_and_release(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    fake.handlers["upload_workout"] = {"workoutId": 4343}

    app, fake, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    body = _sample_create_workout_body()
    with TestClient(app) as client:
        r1 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-0001"},
            json=body,
        )
        assert r1.status_code == 201
        data1 = r1.json()
        assert data1 == {
            "workout_id": 4343,
            "name": "Threshold 3x10",
            "sport": "running",
            "replayed": False,
        }
        assert "schedule_id" not in data1
        assert "scheduled_date" not in data1
        assert [name for name, _, _ in fake.calls] == ["upload_workout"]

        # Replay with same key and trimmed padded variant
        r2 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "  idem-cw-0001  "},
            json=body,
        )
        assert r2.status_code == 201
        assert r2.headers.get("X-Idempotency-Replayed") == "true"
        assert r2.json()["replayed"] is True
        assert r2.json()["workout_id"] == 4343
        assert len(fake.calls) == 1

        # Same key with different payload -> 409 idempotency_key_conflict
        r3 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-0001"},
            json={**body, "name": "Different Name"},
        )
        assert r3.status_code == 409
        assert r3.json()["error"] == "idempotency_key_conflict"

        # Upstream error releases in_progress reservation so retry succeeds
        fake.handlers["upload_workout"] = GarminUpstreamError(502, "upstream outage")
        r_fail = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-retry"},
            json=body,
        )
        assert r_fail.status_code == 502

        fake.handlers["upload_workout"] = {"workoutId": 4344}
        r_retry = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-retry"},
            json=body,
        )
        assert r_retry.status_code == 201
        assert r_retry.json()["workout_id"] == 4344
        assert r_retry.json()["replayed"] is False

        # Existing in_progress row -> 409 idempotency_key_in_progress
        service = app.state.service
        req_obj = CreateWorkoutRequest.model_validate(body)
        req_hash = _canonical_request_hash("POST", "/v1/workouts", req_obj.model_dump())
        outcome, _ = service.storage.idempotency_reserve(
            idem_key="idem-cw-busy",
            method="POST",
            path="/v1/workouts",
            request_hash=req_hash,
            in_progress_ttl_seconds=300,
        )
        assert outcome == "acquired"
        r_busy = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-busy"},
            json=body,
        )
        assert r_busy.status_code == 409
        assert r_busy.json()["error"] == "idempotency_key_in_progress"
    storage.close()


def test_concurrent_create_workout_serializes_without_duplicates(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    upload_count = 0

    def slow_upload(_payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal upload_count
        upload_count += 1
        time.sleep(0.08)
        return {"workoutId": 8282}

    fake.handlers["upload_workout"] = slow_upload

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    service = app.state.service
    req = CreateWorkoutRequest.model_validate(_sample_create_workout_body())

    results: list[tuple[int, dict[str, Any], bool]] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            results.append(service.create_workout(req, idem_key="idem-cw-conc-1"))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    assert upload_count == 1
    assert len(results) == 2
    assert sorted(replayed for _, _, replayed in results) == [False, True]
    assert all(status == 201 and body["workout_id"] == 8282 for status, body, _ in results)
    storage.close()


def test_create_workout_audit_exact_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGarminClient()
    fake.handlers["upload_workout"] = {"workoutId": 5252}

    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)
    audit_path = app.state.audit.path
    with TestClient(app) as client:
        # 1. Body dry_run
        body_dry = _sample_create_workout_body(dry_run=True)
        body_dry["name"] = "Secret Library Workout"
        body_dry["description"] = "Private coaching note"
        r1 = client.post("/v1/workouts", headers=AUTH, json=body_dry)
        assert r1.status_code == 200

        # 2. Query dry_run
        r2 = client.post(
            "/v1/workouts?dry_run=true",
            headers=AUTH,
            json=_sample_create_workout_body(),
        )
        assert r2.status_code == 200

        # 3. Read-only rejection
        app.state.settings.read_only = True
        r3 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-aud-ro"},
            json=_sample_create_workout_body(),
        )
        assert r3.status_code == 403
        app.state.settings.read_only = False

        # 4. Nominal creation 201
        r4 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-aud-ok"},
            json=_sample_create_workout_body(),
        )
        assert r4.status_code == 201

        # 5. Replay 201
        r5 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-aud-ok"},
            json=_sample_create_workout_body(),
        )
        assert r5.status_code == 201

        # 6. Upstream error with secrets redacted
        fake_jwt = make_fake_jwt(time.time() + 3600)

        def failing_upload(_payload: dict[str, Any]) -> int:
            raise GarminUpstreamError(
                502,
                f"upstream failed with Bearer leak-token-456 and {fake_jwt}",
            )

        monkeypatch.setattr(app.state.service.adapter, "create_running_workout", failing_upload)
        r6 = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-aud-502"},
            json=_sample_create_workout_body(),
        )
        assert r6.status_code == 502
        assert "[REDACTED]" in r6.json()["message"]
        assert "leak-token-456" not in r6.text
        assert fake_jwt not in r6.text

    lines = _read_audit_lines(audit_path)
    raw_audit = audit_path.read_text(encoding="utf-8")
    assert "Secret Library Workout" not in raw_audit
    assert "Private coaching note" not in raw_audit
    assert "leak-token-456" not in raw_audit
    assert fake_jwt not in raw_audit

    assert lines[0]["event"] == "write_request"
    assert lines[0]["path"] == "/v1/workouts"
    assert lines[0]["dry_run"] is True
    assert lines[0]["status_code"] == 200

    assert lines[1]["dry_run"] is True
    assert lines[1]["status_code"] == 200

    assert lines[2]["status_code"] == 403
    assert lines[2]["read_only"] is True
    assert lines[2]["dry_run"] is False
    assert lines[2]["details"]["error"] == "read_only_mode"

    assert lines[3]["dry_run"] is False
    assert lines[3]["status_code"] == 201
    assert lines[3]["details"]["workout_id"] == 5252
    assert lines[3]["details"]["replayed"] is False

    assert lines[4]["status_code"] == 201
    assert lines[4]["details"]["workout_id"] == 5252
    assert lines[4]["details"]["replayed"] is True

    assert lines[5]["status_code"] == 502
    assert lines[5]["details"]["error"] == "garmin_upstream_error"
    storage.close()


def test_create_workout_audit_writes_entry_on_unhandled_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGarminClient()
    app, _, storage, _ = build_test_app(tmp_path, read_only=False, fake_client=fake)

    def boom(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, Any], bool]:
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(app.state.service, "create_workout", boom)
    audit_path = app.state.audit.path
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post(
            "/v1/workouts",
            headers={**AUTH, "Idempotency-Key": "idem-cw-aud-500"},
            json=_sample_create_workout_body(),
        )
        assert r.status_code == 500

    lines = _read_audit_lines(audit_path)
    assert len(lines) == 1
    assert lines[0]["event"] == "unhandled_error"
    assert lines[0]["status_code"] == 500
    assert lines[0]["details"]["error"] == "RuntimeError"
    storage.close()
