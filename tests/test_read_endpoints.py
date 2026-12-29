"""Tests for /health and all 7 /v1 read endpoints with caching and normalization rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import TEST_API_KEY, FakeGarminClient, build_test_app

AUTH = {"Authorization": f"Bearer {TEST_API_KEY}"}


def _today_utc() -> str:
    return datetime.now(UTC).date().isoformat()


def _past_utc(days: int = 3) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


def test_health_endpoint_makes_zero_garmin_calls(tmp_path: Path) -> None:
    app, fake, storage, _ = build_test_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/health", headers=AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["storage_ok"] is True
        assert body["circuit_breaker"]["state"] == "CLOSED"
        assert body["session"]["token_valid_locally"] is True
    assert fake.calls == []
    storage.close()


def test_daily_health_consolidation_confirmation_and_caching(tmp_path: Path) -> None:
    today = _today_utc()
    fake = FakeGarminClient()
    fake.handlers["get_sleep_data"] = lambda d: (
        {
            "dailySleepDTO": {
                "sleepTimeSeconds": 27000,
                "deepSleepSeconds": 5000,
                "lightSleepSeconds": 16000,
                "remSleepSeconds": 6000,
                "awakeSleepSeconds": 1200,
                "sleepWindowConfirmationType": "ENHANCED_CONFIRMED_FINAL",
                "sleepScores": {"overall": {"value": 82}},
            }
        }
        if d == today
        else None
    )
    fake.handlers["get_hrv_data"] = {
        "hrvSummary": {
            "weeklyAvg": 58,
            "lastNightAvg": 62,
            "lastNight5MinHigh": 84,
            "status": "BALANCED",
            "baseline": {"balancedLow": 50, "balancedUpper": 66},
        }
    }
    fake.handlers["get_hrv_data_range"] = {
        "hrvSummaries": [{"calendarDate": today, "lastNightAvg": 62, "status": "BALANCED"}]
    }
    fake.handlers["get_morning_training_readiness"] = {
        "score": 78,
        "level": "HIGH",
        "recoveryTime": 120,
        "sleepScore": 82,
        "acuteLoad": 450,
    }
    fake.handlers["get_user_summary"] = {
        "bodyBatteryMostRecentValue": 74,
        "bodyBatteryLowestValue": 20,
        "restingHeartRate": 48,
    }
    fake.handlers["get_body_battery"] = [{"charged": 60, "drained": 10, "highestValue": 84, "lowestValue": 20}]
    fake.handlers["get_stress_data"] = {"avgStressLevel": 24, "maxStressLevel": 68, "stressQualifier": "CALM"}
    fake.handlers["get_rhr_day"] = {"allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": 47}]}}}

    app, fake, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        r1 = client.get(f"/v1/health/daily?date={today}", headers=AUTH)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["cached"] is False
        assert d1["sleep_confirmed"] is True
        assert d1["sleep"]["score"] == 82
        assert d1["hrv"]["last_night_avg"] == 62
        assert d1["body_battery"]["current"] == 74
        assert d1["resting_hr"] == 47
        assert len(d1["trend_7d"]) == 7
        # Missing past nights must stay null (never invented scores).
        assert d1["trend_7d"][0]["sleep_score"] is None
        assert storage.sync_state_get(f"morning_confirmed:{today}") is True

        calls_after_first = len(fake.calls)
        r2 = client.get(f"/v1/health/daily?date={today}", headers=AUTH)
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert len(fake.calls) == calls_after_first
    storage.close()


def test_unconfirmed_sleep_rejected(tmp_path: Path) -> None:
    past = _past_utc(2)
    fake = FakeGarminClient()
    fake.handlers["get_sleep_data"] = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 25000,
            "sleepWindowConfirmationType": "UNCONFIRMED",
            "sleepScores": {"overall": {"value": 75}},
        }
    }
    app, _, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        r = client.get(f"/v1/health/daily?date={past}", headers=AUTH)
        assert r.status_code == 200
        assert r.json()["sleep_confirmed"] is False
    storage.close()


def test_recent_activities_filters_and_since_id(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    fake.handlers["get_activities"] = [
        {"activityId": 300, "activityName": "Tempo", "activityType": {"typeKey": "running"}, "distance": 10000},
        {"activityId": 200, "activityName": "Easy", "activityType": {"typeKey": "running"}, "distance": 8000},
        {"activityId": 100, "activityName": "Old", "activityType": {"typeKey": "running"}, "distance": 5000},
    ]
    fake.handlers["get_activities_by_date"] = [
        {"activityId": 250, "activityName": "Date Filtered", "activityType": {"typeKey": "running"}}
    ]
    app, _, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        r = client.get("/v1/activities/recent?limit=10&since_id=200", headers=AUTH)
        assert r.status_code == 200
        acts = r.json()["activities"]
        assert [a["activity_id"] for a in acts] == [300]

        # Even when since_id itself is missing (e.g. deleted on Garmin), stop at <= since_id.
        r_missing = client.get("/v1/activities/recent?limit=10&since_id=250", headers=AUTH)
        assert r_missing.status_code == 200
        assert [a["activity_id"] for a in r_missing.json()["activities"]] == [300]

        r_date = client.get(
            "/v1/activities/recent?start_date=2026-12-01&end_date=2026-12-10",
            headers=AUTH,
        )
        assert r_date.status_code == 200
        assert [a["activity_id"] for a in r_date.json()["activities"]] == [250]
    storage.close()


def test_recent_activities_multisport_read(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    fake.handlers["get_activities"] = [
        {"activityId": 404, "activityName": "Endurance Ride", "activityType": {"typeKey": "cycling"}, "distance": 45000},
        {"activityId": 403, "activityName": "Pool Swim", "activityType": {"typeKey": "swimming"}, "distance": 2000},
        {"activityId": 402, "activityName": "Full Body", "activityType": {"typeKey": "strength_training"}},
        {"activityId": 401, "activityName": "Morning Run", "activityType": {"typeKey": "running"}, "distance": 10000},
    ]
    app, _, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        r = client.get("/v1/activities/recent?limit=10", headers=AUTH)
        assert r.status_code == 200
        activity_types = [a["activity_type"] for a in r.json()["activities"]]
        assert activity_types == ["cycling", "swimming", "strength_training", "running"]
    storage.close()


def test_activity_detail_training_status_prs_scheduled_and_library(tmp_path: Path) -> None:
    fake = FakeGarminClient()
    fake.handlers["get_activity"] = {
        "activityId": 555,
        "summaryDTO": {
            "averageRunCadence": 182.0,
            "strideLength": 115.0,
            "groundContactTime": 225.0,
            "verticalOscillation": 7.8,
            "activityTrainingLoad": 140.0,
            "trainingEffect": 3.4,
            "anaerobicTrainingEffect": 1.2,
        },
    }
    fake.handlers["get_activity_splits"] = {"lapDTOs": [{"lapIndex": 1, "distance": 1000.0}]}
    fake.handlers["get_activity_hr_in_timezones"] = [{"zoneNumber": 2, "secsInZone": 600}]
    fake.handlers["get_activity_weather"] = {"temp": 12.0}
    fake.handlers["get_training_status"] = {
        "mostRecentTrainingStatus": {
            "latestTrainingStatusData": {
                "dev1": {
                    "trainingStatusFeedbackPhrase": "PRODUCTIVE_1",
                    "acuteTrainingLoadDTO": {
                        "dailyTrainingLoadAcute": 520,
                        "dailyTrainingLoadChronic": 480,
                        "dailyAcuteChronicWorkloadRatio": 1.08,
                    },
                }
            }
        }
    }
    fake.handlers["get_max_metrics"] = [{"generic": {"vo2MaxPreciseValue": 57.4}}]
    fake.handlers["get_personal_record"] = [{"typeId": 1, "activityId": 555, "value": 240.5}]
    fake.handlers["get_scheduled_workouts"] = {
        "calendarItems": [
            {"id": 10, "workoutId": 20, "title": "Easy Run", "date": "2027-01-05", "itemType": "workout", "sportTypeKey": "running"},
            {"id": 11, "workoutId": 21, "title": "Zone 2 Ride", "date": "2027-01-06", "itemType": "workout", "sportTypeKey": "cycling"},
            {"id": 12, "workoutId": 22, "title": "Core Strength", "date": "2027-01-07", "itemType": "workout", "sportTypeKey": "strength_training"},
        ]
    }
    fake.handlers["get_workouts"] = [
        {"workoutId": 20, "workoutName": "Easy Run", "sportType": {"sportTypeKey": "running"}},
        {"workoutId": 21, "workoutName": "Zone 2 Ride", "sportType": {"sportTypeKey": "cycling"}},
        {"workoutId": 22, "workoutName": "Drill Swim", "sportType": {"sportTypeKey": "swimming"}},
    ]

    app, fake, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        # Activity detail + cache
        ad1 = client.get("/v1/activities/555", headers=AUTH)
        assert ad1.status_code == 200
        assert ad1.json()["cached"] is False
        assert ad1.json()["running_dynamics"]["average_cadence"] == 182.0
        assert ad1.json()["weather"]["temp"] == 12.0
        calls = len(fake.calls)
        ad2 = client.get("/v1/activities/555", headers=AUTH)
        assert ad2.json()["cached"] is True
        assert len(fake.calls) == calls

        # Training status + cache
        ts1 = client.get("/v1/training/status?date=2026-12-20", headers=AUTH)
        assert ts1.status_code == 200
        assert ts1.json()["vo2max_running"] == 57.4
        ts2 = client.get("/v1/training/status?date=2026-12-20", headers=AUTH)
        assert ts2.json()["cached"] is True

        # Personal records + cache
        pr1 = client.get("/v1/personal-records", headers=AUTH)
        assert pr1.status_code == 200
        assert pr1.json()["count"] == 1
        pr2 = client.get("/v1/personal-records", headers=AUTH)
        assert pr2.json()["cached"] is True

        # Scheduled workouts (multi-sport)
        sw = client.get("/v1/workouts/scheduled?year=2027&month=1", headers=AUTH)
        assert sw.status_code == 200
        assert sw.json()["count"] == 3

        # Library (multi-sport + optional ?sport= filter) + limit bounds
        wl = client.get("/v1/workouts/library?limit=50", headers=AUTH)
        assert wl.status_code == 200
        assert wl.json()["count"] == 3

        wl_cycling = client.get("/v1/workouts/library?limit=50&sport=cycling", headers=AUTH)
        assert wl_cycling.status_code == 200
        assert any(
            name == "get_workouts" and kwargs.get("sport_type_keys") == ["cycling"]
            for name, _, kwargs in fake.calls
        )

        assert client.get("/v1/workouts/library?limit=0", headers=AUTH).status_code == 422
        assert client.get("/v1/workouts/library?limit=101", headers=AUTH).status_code == 422
    storage.close()


def test_daily_health_briefing_steps_sparklines_real_readiness_and_cache(tmp_path: Path) -> None:
    today = _today_utc()
    base_ms = 1_767_225_600_000
    fake = FakeGarminClient()
    fake.handlers["get_training_readiness"] = [
        {
            "timestamp": "2026-12-29T06:00:00Z",
            "score": 68,
            "level": "MODERATE",
        },
        {
            "timestamp": "2026-12-29T10:00:00Z",
            "score": 81,
            "level": "HIGH",
            "recoveryTime": 90,
            "sleepScore": 85,
            "acuteLoad": 495,
            "hrvWeeklyAverage": 63,
            "feedbackShort": "READY",
            "feedbackLong": "Strong readiness for training.",
            "inputContext": "AFTER_WAKEUP_RESET",
            "validSleep": True,
            "sleepScoreFactorPercent": 85,
            "sleepScoreFactorFeedback": "GOOD",
            "recoveryTimeFactorPercent": 88,
            "recoveryTimeFactorFeedback": "VERY_GOOD",
            "hrvFactorPercent": 92,
            "hrvFactorFeedback": "VERY_GOOD",
            "acwrFactorPercent": 74,
            "acwrFactorFeedback": "GOOD",
            "sleepHistoryFactorPercent": 79,
            "sleepHistoryFactorFeedback": "GOOD",
            "stressHistoryFactorPercent": 80,
            "stressHistoryFactorFeedback": "GOOD",
        },
    ]
    fake.handlers["get_morning_training_readiness"] = {"score": 50, "level": "LOW"}
    fake.handlers["get_user_summary"] = {
        "totalSteps": 9120,
        "dailyStepGoal": 10000,
        "totalDistanceMeters": 7250.4,
        "restingHeartRate": 49,
    }
    fake.handlers["get_stress_data"] = {
        "avgStressLevel": 26,
        "maxStressLevel": 70,
        "stressQualifier": "CALM",
        "stressValuesArray": [
            [base_ms + i * 30 * 60 * 1000, -1 if i % 10 == 0 else 20 + (i % 15)]
            for i in range(60)
        ],
    }
    fake.handlers["get_heart_rates"] = {
        "restingHeartRate": 48,
        "heartRateValues": [
            [base_ms + i * 30 * 60 * 1000, 0 if i % 12 == 0 else 50 + (i % 25)]
            for i in range(60)
        ],
    }
    fake.handlers["get_rhr_day"] = {
        "allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": 46}]}}
    }

    app, fake, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        r1 = client.get(f"/v1/health/daily?date={today}", headers=AUTH)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["cached"] is False
        assert d1["steps"] == {
            "total": 9120,
            "goal": 10000,
            "goal_percent": 91.2,
            "distance_meters": 7250.4,
        }
        assert d1["resting_hr"] == 46
        assert d1["heart_rate"]["resting"] == 46
        assert len(d1["heart_rate"]["intraday_series"]) == 48
        assert all(p["value"] >= 1 for p in d1["heart_rate"]["intraday_series"])
        assert len(d1["stress"]["intraday_series"]) == 48
        assert all(p["value"] >= 0 for p in d1["stress"]["intraday_series"])
        assert d1["training_readiness"]["score"] == 81
        assert d1["training_readiness"]["recovery_time_hours"] == 1.5
        assert d1["training_readiness"]["feedback_long"] == "Strong readiness for training."
        assert d1["training_readiness"]["valid_sleep"] is True
        assert d1["training_readiness"]["factors"]["hrv"] == {
            "percent": 92,
            "feedback": "VERY_GOOD",
        }
        # Morning readiness fallback must not be called when real readiness is usable.
        assert not any(name == "get_morning_training_readiness" for name, _, _ in fake.calls)

        calls_after_first = len(fake.calls)
        r2 = client.get(f"/v1/health/daily?date={today}", headers=AUTH)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["cached"] is True
        assert len(fake.calls) == calls_after_first
        assert d2["steps"] == d1["steps"]
        assert d2["heart_rate"] == d1["heart_rate"]
        assert d2["stress"] == d1["stress"]
        assert d2["training_readiness"] == d1["training_readiness"]
    storage.close()


def test_daily_health_readiness_falls_back_to_morning_when_empty(tmp_path: Path) -> None:
    past = _past_utc(4)
    fake = FakeGarminClient()
    fake.handlers["get_training_readiness"] = []
    fake.handlers["get_morning_training_readiness"] = {
        "score": 73,
        "level": "HIGH",
        "recoveryTime": 60,
    }
    app, fake, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        resp = client.get(f"/v1/health/daily?date={past}", headers=AUTH)
        assert resp.status_code == 200
        data = resp.json()
        assert data["training_readiness"]["score"] == 73
        assert data["training_readiness"]["level"] == "HIGH"
        assert data["training_readiness"]["recovery_time_hours"] == 1.0
        assert any(name == "get_morning_training_readiness" for name, _, _ in fake.calls)
    storage.close()


def test_daily_health_empty_payloads_return_nulls_and_empty_series(tmp_path: Path) -> None:
    past = _past_utc(5)
    fake = FakeGarminClient()
    app, _, storage, _ = build_test_app(tmp_path, fake_client=fake)
    with TestClient(app) as client:
        resp = client.get(f"/v1/health/daily?date={past}", headers=AUTH)
        assert resp.status_code == 200
        data = resp.json()
        assert data["sleep_confirmed"] is False
        assert data["resting_hr"] is None
        assert data["steps"] == {
            "total": None,
            "goal": None,
            "goal_percent": None,
            "distance_meters": None,
        }
        assert data["heart_rate"] == {
            "resting": None,
            "min": None,
            "max": None,
            "avg": None,
            "latest": None,
            "intraday_series": [],
        }
        assert data["stress"] == {
            "avg": None,
            "max": None,
            "qualifier": None,
            "intraday_series": [],
        }
        assert data["training_readiness"]["score"] is None
        assert data["training_readiness"]["valid_sleep"] is None
        assert all(
            factor == {"percent": None, "feedback": None}
            for factor in data["training_readiness"]["factors"].values()
        )
    storage.close()
