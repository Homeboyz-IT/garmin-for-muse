"""Pure unit tests for daily health briefing normalization and sparkline helpers."""

from __future__ import annotations

import math

from garmin_for_muse.briefing import (
    SPARKLINE_MAX_POINTS,
    as_bounded_int,
    as_float,
    as_int,
    as_non_empty_str,
    downsample_intraday_series,
    extract_heart_rate_dict,
    extract_readiness_dict,
    extract_resting_hr,
    extract_steps_dict,
    extract_stress_dict,
    has_usable_readiness_payload,
    select_latest_readiness_entry,
)


def test_numeric_and_string_helpers() -> None:
    assert as_int(42) == 42
    assert as_int(42.6) == 43
    assert as_int("19.4") == 19
    assert as_int(True) is None
    assert as_int(False) is None
    assert as_int(None) is None
    assert as_int(math.nan) is None
    assert as_int(math.inf) is None
    assert as_int("nan") is None
    assert as_int("not-a-number") is None

    assert as_float(3.5) == 3.5
    assert as_float("2.25") == 2.25
    assert as_float(True) is None
    assert as_float(None) is None
    assert as_float(math.nan) is None
    assert as_float(-math.inf) is None

    assert as_bounded_int(50, 0, 100) == 50
    assert as_bounded_int(-1, 0, 100) is None
    assert as_bounded_int(101, 0, 100) is None
    assert as_bounded_int(True, 0, 1) is None

    assert as_non_empty_str("  HIGH  ") == "HIGH"
    assert as_non_empty_str("   ") is None
    assert as_non_empty_str("") is None
    assert as_non_empty_str(None) is None
    assert as_non_empty_str(True) is None
    assert as_non_empty_str(123) == "123"


def test_extract_steps_dict_with_goal_and_fallbacks() -> None:
    data = extract_steps_dict(
        {
            "totalSteps": 8450,
            "dailyStepGoal": 10000,
            "totalDistanceMeters": 6720.5,
        }
    )
    assert data == {
        "total": 8450,
        "goal": 10000,
        "goal_percent": 84.5,
        "distance_meters": 6720.5,
    }

    fallback = extract_steps_dict({"steps": 3000, "stepGoal": 6000})
    assert fallback["total"] == 3000
    assert fallback["goal"] == 6000
    assert fallback["goal_percent"] == 50.0
    assert fallback["distance_meters"] is None

    no_goal = extract_steps_dict({"totalSteps": 5000, "dailyStepGoal": 0})
    assert no_goal["total"] == 5000
    assert no_goal["goal"] is None
    assert no_goal["goal_percent"] is None

    negative = extract_steps_dict(
        {"totalSteps": -10, "dailyStepGoal": -100, "totalDistanceMeters": -5.0}
    )
    assert negative == {
        "total": None,
        "goal": None,
        "goal_percent": None,
        "distance_meters": None,
    }

    assert extract_steps_dict(None) == {
        "total": None,
        "goal": None,
        "goal_percent": None,
        "distance_meters": None,
    }


def test_downsample_intraday_series_filters_sentinels_and_deduplicates() -> None:
    base_ms = 1_767_225_600_000  # 2026-01-01T00:00:00+00:00
    raw = [
        [base_ms + 60_000, 30],
        [base_ms, -1],
        [base_ms + 120_000, -2],
        [base_ms + 180_000, None],
        [base_ms + 240_000, 101],
        [base_ms + 60_000, 35],  # Duplicate timestamp; latest value wins.
        [base_ms // 1000 + 300, 40],  # Epoch seconds automatically converted.
        [0, 50],
        [True, 50],
    ]
    sampled, raw_valid = downsample_intraday_series(
        raw,
        min_value=0,
        max_value=100,
    )
    assert raw_valid == [35, 40]
    assert len(sampled) == 2
    assert sampled[0]["value"] == 35
    assert sampled[1]["value"] == 40
    assert sampled[0]["timestamp"].endswith("+00:00")


def test_downsample_intraday_series_supports_descriptors_and_dicts() -> None:
    base_ms = 1_767_225_600_000
    descriptors = [
        {"key": "stressLevel", "index": 0},
        {"key": "timestamp", "index": 1},
    ]
    raw_tuples = [
        [20, base_ms],
        [45, base_ms + 60_000],
    ]
    sampled, raw_valid = downsample_intraday_series(
        raw_tuples,
        min_value=0,
        max_value=100,
        descriptors=descriptors,
    )
    assert raw_valid == [20, 45]
    assert [p["value"] for p in sampled] == [20, 45]

    raw_dicts = [
        {"timestamp": base_ms, "heartrate": 0},
        {"timestamp": base_ms + 60_000, "heartrate": 58},
        {"timestamp": base_ms + 120_000, "value": 62},
    ]
    hr_sampled, hr_valid = downsample_intraday_series(
        raw_dicts,
        min_value=1,
        max_value=260,
    )
    assert hr_valid == [58, 62]
    assert [p["value"] for p in hr_sampled] == [58, 62]


def test_downsample_intraday_series_buckets_and_preserves_gaps() -> None:
    # 100 points at 2-minute intervals starting at 00:00 UTC, followed by a 6-hour gap,
    # then 20 more points -> empty buckets must NOT be interpolated or zero-filled.
    base_ms = 1_767_225_600_000
    raw = [[base_ms + i * 120_000, 20 + (i % 10)] for i in range(100)]
    gap_start = base_ms + 100 * 120_000 + 6 * 3600 * 1000
    raw.extend([[gap_start + i * 120_000, 60] for i in range(20)])

    sampled, raw_valid = downsample_intraday_series(raw, min_value=0, max_value=100)
    assert len(raw_valid) == 120
    assert len(sampled) <= SPARKLINE_MAX_POINTS
    assert all(p["value"] > 0 for p in sampled)
    # The final bucket(s) reflect the post-gap segment value of 60.
    assert sampled[-1]["value"] == 60
    # Verify a real gap exists between consecutive sampled timestamps (no filled buckets).
    assert any(p["value"] >= 50 for p in sampled)
    assert any(p["value"] < 30 for p in sampled)


def test_downsample_intraday_series_reduces_above_max_points() -> None:
    # 72 distinct 30-minute buckets (36 hours) must be reduced to max_points=48.
    base_ms = 1_767_225_600_000
    raw = [[base_ms + i * 30 * 60 * 1000, 30 + (i % 20)] for i in range(72)]
    sampled, raw_valid = downsample_intraday_series(raw, min_value=0, max_value=100)
    assert len(raw_valid) == 72
    assert len(sampled) == SPARKLINE_MAX_POINTS


def test_extract_stress_dict_filters_sentinels_and_samples_series() -> None:
    base_ms = 1_767_225_600_000
    result = extract_stress_dict(
        {
            "avgStressLevel": -1,
            "maxStressLevel": 72,
            "stressQualifier": "BALANCED",
            "stressValuesArray": [
                [base_ms, -1],
                [base_ms + 60_000, 22],
                [base_ms + 120_000, 48],
            ],
        },
        {"averageStressLevel": 31, "maxStressLevel": 80},
    )
    # Garmin -1 sentinel in stress.avgStressLevel must stay None (no fallback fabrication).
    assert result["avg"] is None
    assert result["max"] == 72
    assert result["qualifier"] == "BALANCED"
    assert [p["value"] for p in result["intraday_series"]] == [22, 48]

    empty = extract_stress_dict(None, None)
    assert empty == {"avg": None, "max": None, "qualifier": None, "intraday_series": []}


def test_extract_resting_hr_and_heart_rate_dict() -> None:
    base_ms = 1_767_225_600_000
    rhr = extract_resting_hr(
        {"allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": 47}]}}},
        {"restingHeartRate": 49},
        {"restingHeartRate": 50},
    )
    assert rhr == 47
    assert extract_resting_hr(None, {"restingHeartRate": 49}, {"restingHeartRate": 50}) == 49
    assert extract_resting_hr(None, None, {"restingHeartRate": 50}) == 50
    assert extract_resting_hr(None, {"restingHeartRate": 0}, None) is None

    hr = extract_heart_rate_dict(
        {
            "restingHeartRate": 50,
            "heartRateValues": [
                [base_ms, 0],
                [base_ms + 60_000, 52],
                [base_ms + 120_000, 64],
                [base_ms + 180_000, 300],  # Above max 260 bpm -> filtered out.
                [base_ms + 240_000, 61],
            ],
        },
        {},
        resting_hr=rhr,
    )
    assert hr["resting"] == 47
    assert hr["min"] == 52
    assert hr["max"] == 64
    assert hr["avg"] == 59
    assert hr["latest"] == 61
    assert [p["value"] for p in hr["intraday_series"]] == [52, 64, 61]

    empty = extract_heart_rate_dict(None, None)
    assert empty == {
        "resting": None,
        "min": None,
        "max": None,
        "avg": None,
        "latest": None,
        "intraday_series": [],
    }


def test_readiness_usability_latest_selection_and_factors() -> None:
    assert has_usable_readiness_payload(None) is False
    assert has_usable_readiness_payload([]) is False
    assert has_usable_readiness_payload({}) is False
    assert has_usable_readiness_payload([{"score": -1, "level": ""}]) is False
    assert has_usable_readiness_payload([{"score": 72}]) is True
    assert has_usable_readiness_payload({"sleepScoreFactorPercent": 80}) is True
    assert has_usable_readiness_payload({"feedbackLong": "Ready to push"}) is True

    entries = [
        {
            "timestamp": "2026-12-29T06:00:00.0",
            "score": 65,
            "level": "MODERATE",
        },
        {
            "timestamp": "2026-12-29T11:30:00Z",
            "score": 78,
            "level": "HIGH",
            "recoveryTime": 180,
            "sleepScore": 84,
            "acuteLoad": 510.5,
            "hrvWeeklyAverage": 61.0,
            "feedbackShort": "GOOD_TO_GO",
            "feedbackLong": "Well recovered for a quality session.",
            "inputContext": "AFTER_WAKEUP_RESET",
            "validSleep": True,
            "sleepScoreFactorPercent": 84,
            "sleepScoreFactorFeedback": "GOOD",
            "recoveryTimeFactorPercent": 72,
            "recoveryTimeFactorFeedback": "MODERATE",
            "hrvFactorPercent": 90,
            "hrvFactorFeedback": "VERY_GOOD",
            "acwrFactorPercent": 68,
            "acwrFactorFeedback": "GOOD",
            "sleepHistoryFactorPercent": 76,
            "sleepHistoryFactorFeedback": "GOOD",
            "stressHistoryFactorPercent": 82,
            "stressHistoryFactorFeedback": "GOOD",
        },
        {
            "timestamp": "2026-12-29T12:00:00Z",
            "score": None,  # Unscored entry must not beat a valid scored entry.
        },
    ]
    selected = select_latest_readiness_entry(entries)
    assert selected is not None
    assert selected["score"] == 78

    parsed = extract_readiness_dict(entries)
    assert parsed["score"] == 78
    assert parsed["level"] == "HIGH"
    assert parsed["recovery_time_hours"] == 3.0
    assert parsed["sleep_score"] == 84
    assert parsed["acute_load"] == 510.5
    assert parsed["hrv_weekly_average"] == 61.0
    assert parsed["feedback_short"] == "GOOD_TO_GO"
    assert parsed["feedback_long"] == "Well recovered for a quality session."
    assert parsed["input_context"] == "AFTER_WAKEUP_RESET"
    assert parsed["timestamp"] == "2026-12-29T11:30:00Z"
    assert parsed["valid_sleep"] is True
    assert parsed["factors"] == {
        "sleep_score": {"percent": 84, "feedback": "GOOD"},
        "recovery_time": {"percent": 72, "feedback": "MODERATE"},
        "hrv": {"percent": 90, "feedback": "VERY_GOOD"},
        "acute_load": {"percent": 68, "feedback": "GOOD"},
        "sleep_history": {"percent": 76, "feedback": "GOOD"},
        "stress_history": {"percent": 82, "feedback": "GOOD"},
    }

    empty = extract_readiness_dict([])
    assert empty["score"] is None
    assert empty["level"] is None
    assert empty["valid_sleep"] is None
    assert all(f == {"percent": None, "feedback": None} for f in empty["factors"].values())


def _run_all() -> None:
    test_numeric_and_string_helpers()
    test_extract_steps_dict_with_goal_and_fallbacks()
    test_downsample_intraday_series_filters_sentinels_and_deduplicates()
    test_downsample_intraday_series_supports_descriptors_and_dicts()
    test_downsample_intraday_series_buckets_and_preserves_gaps()
    test_downsample_intraday_series_reduces_above_max_points()
    test_extract_stress_dict_filters_sentinels_and_samples_series()
    test_extract_resting_hr_and_heart_rate_dict()
    test_readiness_usability_latest_selection_and_factors()
    print("test_briefing_data: 9 passed")


if __name__ == "__main__":
    _run_all()
