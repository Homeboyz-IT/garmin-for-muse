"""Stdlib-only normalization and sparkline helpers for daily health briefing data."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

SPARKLINE_MAX_POINTS = 48
SPARKLINE_BUCKET_MINUTES = 30
STRESS_MIN_VALUE = 0
STRESS_MAX_VALUE = 100
HEART_RATE_MIN_BPM = 1
HEART_RATE_MAX_BPM = 260

_EPOCH_SECONDS_THRESHOLD = 100_000_000_000  # 10**11: values below are epoch seconds.

_READINESS_FACTOR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("sleep_score", "sleepScoreFactorPercent", "sleepScoreFactorFeedback"),
    ("recovery_time", "recoveryTimeFactorPercent", "recoveryTimeFactorFeedback"),
    ("hrv", "hrvFactorPercent", "hrvFactorFeedback"),
    ("acute_load", "acwrFactorPercent", "acwrFactorFeedback"),
    ("sleep_history", "sleepHistoryFactorPercent", "sleepHistoryFactorFeedback"),
    ("stress_history", "stressHistoryFactorPercent", "stressHistoryFactorFeedback"),
)


def as_int(value: Any) -> int | None:
    """Parse an integer safely, rejecting booleans, None, and non-finite numbers."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value)) if math.isfinite(value) else None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return int(round(parsed)) if math.isfinite(parsed) else None


def as_float(value: Any) -> float | None:
    """Parse a finite float safely, rejecting booleans, None, and NaN/Inf."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def as_bounded_int(value: Any, min_val: int, max_val: int) -> int | None:
    """Parse an integer and return it only if within [min_val, max_val]."""
    parsed = as_int(value)
    if parsed is None or parsed < min_val or parsed > max_val:
        return None
    return parsed


def as_non_empty_str(value: Any) -> str | None:
    """Return stripped non-empty string representation, or None for empty/None/bool."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _entry_has_usable_readiness(entry: Any) -> bool:
    if not isinstance(entry, dict) or not entry:
        return False
    if as_bounded_int(entry.get("score"), 0, 100) is not None:
        return True
    if as_non_empty_str(entry.get("level")) is not None:
        return True
    if as_non_empty_str(entry.get("feedbackShort")) is not None:
        return True
    if as_non_empty_str(entry.get("feedbackLong")) is not None:
        return True
    recovery = as_float(entry.get("recoveryTime"))
    if recovery is not None and recovery >= 0:
        return True
    for _, pct_key, fb_key in _READINESS_FACTOR_SPECS:
        if as_bounded_int(entry.get(pct_key), 0, 100) is not None:
            return True
        if as_non_empty_str(entry.get(fb_key)) is not None:
            return True
    return False


def has_usable_readiness_payload(raw_readiness: Any) -> bool:
    """Return True when raw readiness contains at least one usable real value."""
    if isinstance(raw_readiness, dict):
        return _entry_has_usable_readiness(raw_readiness)
    if isinstance(raw_readiness, list):
        return any(_entry_has_usable_readiness(item) for item in raw_readiness)
    return False


def _parse_timestamp_ms(value: Any) -> int | None:
    """Parse an epoch ms/s number or ISO-8601 string into epoch milliseconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        ms = value * 1000.0 if value < _EPOCH_SECONDS_THRESHOLD else float(value)
        return int(round(ms))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            numeric = None
        if numeric is not None:
            if not math.isfinite(numeric) or numeric <= 0:
                return None
            ms = numeric * 1000.0 if numeric < _EPOCH_SECONDS_THRESHOLD else numeric
            return int(round(ms))
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(round(parsed.timestamp() * 1000.0))
    return None


def select_latest_readiness_entry(raw_readiness: Any) -> dict[str, Any] | None:
    """Select the latest usable readiness entry from a dict or list payload."""
    if isinstance(raw_readiness, dict):
        return raw_readiness if raw_readiness else None
    if not isinstance(raw_readiness, list):
        return None

    candidates: list[tuple[int, dict[str, Any]]] = [
        (idx, item) for idx, item in enumerate(raw_readiness) if isinstance(item, dict) and item
    ]
    if not candidates:
        return None

    scored = [
        (idx, item)
        for idx, item in candidates
        if as_bounded_int(item.get("score"), 0, 100) is not None
    ]
    if scored:
        candidates = scored

    timestamped: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in candidates:
        ts_key = _parse_timestamp_ms(item.get("timestamp"))
        if ts_key is None:
            ts_key = _parse_timestamp_ms(item.get("timestampLocal"))
        if ts_key is not None:
            timestamped.append((ts_key, -idx, item))

    if timestamped:
        return max(timestamped, key=lambda row: (row[0], row[1]))[2]
    return candidates[0][1]


def extract_readiness_dict(raw_readiness: Any) -> dict[str, Any]:
    """Normalize a raw Garmin training readiness payload into a plain dict."""
    entry = select_latest_readiness_entry(raw_readiness)
    empty_factors = {
        name: {"percent": None, "feedback": None} for name, _, _ in _READINESS_FACTOR_SPECS
    }
    if entry is None:
        return {
            "score": None,
            "level": None,
            "recovery_time_hours": None,
            "sleep_score": None,
            "acute_load": None,
            "hrv_weekly_average": None,
            "feedback_short": None,
            "feedback_long": None,
            "input_context": None,
            "timestamp": None,
            "valid_sleep": None,
            "factors": empty_factors,
        }

    recovery_minutes = as_float(entry.get("recoveryTime"))
    recovery_hours = (
        round(recovery_minutes / 60.0, 2)
        if recovery_minutes is not None and recovery_minutes >= 0
        else None
    )
    acute = as_float(entry.get("acuteLoad"))
    hrv_avg = as_float(entry.get("hrvWeeklyAverage"))
    valid_sleep = entry.get("validSleep")

    factors = {
        name: {
            "percent": as_bounded_int(entry.get(pct_key), 0, 100),
            "feedback": as_non_empty_str(entry.get(fb_key)),
        }
        for name, pct_key, fb_key in _READINESS_FACTOR_SPECS
    }

    return {
        "score": as_bounded_int(entry.get("score"), 0, 100),
        "level": as_non_empty_str(entry.get("level")),
        "recovery_time_hours": recovery_hours,
        "sleep_score": as_bounded_int(entry.get("sleepScore"), 0, 100),
        "acute_load": acute if acute is not None and acute >= 0 else None,
        "hrv_weekly_average": hrv_avg if hrv_avg is not None and hrv_avg >= 0 else None,
        "feedback_short": as_non_empty_str(entry.get("feedbackShort")),
        "feedback_long": as_non_empty_str(entry.get("feedbackLong")),
        "input_context": as_non_empty_str(entry.get("inputContext")),
        "timestamp": (
            as_non_empty_str(entry.get("timestamp"))
            or as_non_empty_str(entry.get("timestampLocal"))
        ),
        "valid_sleep": valid_sleep if isinstance(valid_sleep, bool) else None,
        "factors": factors,
    }


def extract_steps_dict(raw_summary: Any) -> dict[str, Any]:
    """Normalize daily steps, step goal, goal percent, and distance from user summary."""
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    raw_total = summary.get("totalSteps")
    if raw_total is None:
        raw_total = summary.get("steps")
    total_parsed = as_int(raw_total)
    total = total_parsed if total_parsed is not None and total_parsed >= 0 else None

    raw_goal = summary.get("dailyStepGoal")
    if raw_goal is None:
        raw_goal = summary.get("stepGoal")
    goal_parsed = as_int(raw_goal)
    goal = goal_parsed if goal_parsed is not None and goal_parsed > 0 else None

    distance_parsed = as_float(summary.get("totalDistanceMeters"))
    distance_meters = distance_parsed if distance_parsed is not None and distance_parsed >= 0 else None

    goal_percent = (
        round((total / goal) * 100.0, 1)
        if total is not None and goal is not None and goal > 0
        else None
    )

    return {
        "total": total,
        "goal": goal,
        "goal_percent": goal_percent,
        "distance_meters": distance_meters,
    }


def _resolve_descriptor_indices(descriptors: Any) -> tuple[int, int]:
    """Find (timestamp_index, value_index) from Garmin descriptor DTO lists."""
    ts_idx = 0
    val_idx = 1
    if not isinstance(descriptors, list):
        return ts_idx, val_idx
    for item in descriptors:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip().lower()
        idx = as_int(item.get("index"))
        if idx is None or idx < 0:
            continue
        if key == "timestamp":
            ts_idx = idx
        elif key in ("stresslevel", "heartrate", "value"):
            val_idx = idx
    return ts_idx, val_idx


def _format_sample_point(ts_ms: int, value: int) -> dict[str, Any]:
    return {
        "timestamp": datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).isoformat(),
        "value": value,
    }


def downsample_intraday_series(
    raw_values: Any,
    *,
    min_value: int,
    max_value: int,
    max_points: int = SPARKLINE_MAX_POINTS,
    bucket_minutes: int = SPARKLINE_BUCKET_MINUTES,
    descriptors: Any = None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """Filter, deduplicate, sort, and optionally bucket-downsample an intraday series.

    Empty time buckets are skipped without interpolation or zero-filling.
    Returns ``(sampled_points, raw_valid_values)``.
    """
    if not isinstance(raw_values, list) or not raw_values:
        return [], []

    ts_idx, val_idx = _resolve_descriptor_indices(descriptors)
    deduped: dict[int, int] = {}

    for item in raw_values:
        raw_ts: Any = None
        raw_val: Any = None
        if isinstance(item, (list, tuple)):
            if len(item) <= max(ts_idx, val_idx):
                continue
            raw_ts = item[ts_idx]
            raw_val = item[val_idx]
        elif isinstance(item, dict):
            raw_ts = item.get("timestamp")
            for key in ("value", "stressLevel", "heartrate"):
                if item.get(key) is not None:
                    raw_val = item.get(key)
                    break
        else:
            continue

        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            continue
        if not math.isfinite(raw_ts) or raw_ts <= 0:
            continue
        ts_ms = int(round(raw_ts * 1000.0 if raw_ts < _EPOCH_SECONDS_THRESHOLD else float(raw_ts)))
        val = as_bounded_int(raw_val, min_value, max_value)
        if val is None:
            continue
        deduped[ts_ms] = val

    if not deduped:
        return [], []

    valid_points = sorted(deduped.items(), key=lambda pair: pair[0])
    raw_valid_values = [val for _, val in valid_points]

    if max_points <= 0 or len(valid_points) <= max_points:
        return [_format_sample_point(ts_ms, val) for ts_ms, val in valid_points], raw_valid_values

    bucket_ms = max(1, bucket_minutes) * 60 * 1000
    buckets: dict[int, list[tuple[int, int]]] = {}
    for ts_ms, val in valid_points:
        bucket_id = ts_ms // bucket_ms
        buckets.setdefault(bucket_id, []).append((ts_ms, val))

    bucketed: list[tuple[int, int]] = [
        (
            pts[-1][0],
            int(round(sum(v for _, v in pts) / len(pts))),
        )
        for _, pts in sorted(buckets.items(), key=lambda pair: pair[0])
    ]

    if len(bucketed) > max_points:
        n = len(bucketed)
        reduced: list[tuple[int, int]] = []
        for i in range(max_points):
            start = (i * n) // max_points
            end = ((i + 1) * n) // max_points
            chunk = bucketed[start:end]
            if chunk:
                reduced.append(
                    (
                        chunk[-1][0],
                        int(round(sum(v for _, v in chunk) / len(chunk))),
                    )
                )
        bucketed = reduced

    return [_format_sample_point(ts_ms, val) for ts_ms, val in bucketed], raw_valid_values


def extract_stress_dict(
    raw_stress: Any,
    raw_summary: Any,
    *,
    max_points: int = SPARKLINE_MAX_POINTS,
) -> dict[str, Any]:
    """Normalize daily stress summary and intraday sparkline series."""
    stress = raw_stress if isinstance(raw_stress, dict) else {}
    summary = raw_summary if isinstance(raw_summary, dict) else {}

    raw_avg = stress.get("avgStressLevel")
    if raw_avg is None:
        raw_avg = summary.get("averageStressLevel")
    raw_max = stress.get("maxStressLevel")
    if raw_max is None:
        raw_max = summary.get("maxStressLevel")

    sampled, _ = downsample_intraday_series(
        stress.get("stressValuesArray"),
        min_value=STRESS_MIN_VALUE,
        max_value=STRESS_MAX_VALUE,
        max_points=max_points,
        descriptors=stress.get("stressValueDescriptorsDTOList"),
    )

    return {
        "avg": as_bounded_int(raw_avg, STRESS_MIN_VALUE, STRESS_MAX_VALUE),
        "max": as_bounded_int(raw_max, STRESS_MIN_VALUE, STRESS_MAX_VALUE),
        "qualifier": as_non_empty_str(stress.get("stressQualifier") or summary.get("stressQualifier")),
        "intraday_series": sampled,
    }


def extract_resting_hr(
    raw_rhr: Any,
    raw_summary: Any,
    raw_heart_rates: Any = None,
) -> int | None:
    """Extract bounded resting heart rate preserving existing source precedence."""
    if isinstance(raw_rhr, dict):
        all_metrics = raw_rhr.get("allMetrics")
        if isinstance(all_metrics, dict):
            metrics_map = all_metrics.get("metricsMap")
            if isinstance(metrics_map, dict):
                rhr_list = metrics_map.get("WELLNESS_RESTING_HEART_RATE")
                if isinstance(rhr_list, list) and rhr_list and isinstance(rhr_list[0], dict):
                    val = as_bounded_int(
                        rhr_list[0].get("value"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM
                    )
                    if val is not None:
                        return val
        direct = as_bounded_int(
            raw_rhr.get("restingHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM
        )
        if direct is not None:
            return direct
    if isinstance(raw_summary, dict):
        summary_rhr = as_bounded_int(
            raw_summary.get("restingHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM
        )
        if summary_rhr is not None:
            return summary_rhr
    if isinstance(raw_heart_rates, dict):
        return as_bounded_int(
            raw_heart_rates.get("restingHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM
        )
    return None


def extract_heart_rate_dict(
    raw_heart_rates: Any,
    raw_summary: Any,
    *,
    resting_hr: int | None = None,
    max_points: int = SPARKLINE_MAX_POINTS,
) -> dict[str, Any]:
    """Normalize daily heart rate summary and intraday sparkline series."""
    hr = raw_heart_rates if isinstance(raw_heart_rates, dict) else {}
    summary = raw_summary if isinstance(raw_summary, dict) else {}

    sampled, raw_valid = downsample_intraday_series(
        hr.get("heartRateValues"),
        min_value=HEART_RATE_MIN_BPM,
        max_value=HEART_RATE_MAX_BPM,
        max_points=max_points,
        descriptors=hr.get("heartRateValueDescriptors"),
    )

    resting = (
        as_bounded_int(resting_hr, HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or as_bounded_int(hr.get("restingHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or as_bounded_int(summary.get("restingHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
    )
    min_hr = (
        as_bounded_int(hr.get("minHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or as_bounded_int(summary.get("minHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or (min(raw_valid) if raw_valid else None)
    )
    max_hr = (
        as_bounded_int(hr.get("maxHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or as_bounded_int(summary.get("maxHeartRate"), HEART_RATE_MIN_BPM, HEART_RATE_MAX_BPM)
        or (max(raw_valid) if raw_valid else None)
    )
    avg_hr = int(round(sum(raw_valid) / len(raw_valid))) if raw_valid else None
    latest_hr = raw_valid[-1] if raw_valid else None

    return {
        "resting": resting,
        "min": min_hr,
        "max": max_hr,
        "avg": avg_hr,
        "latest": latest_hr,
        "intraday_series": sampled,
    }
