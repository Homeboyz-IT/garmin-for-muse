"""Business logic, caching, normalization, and fail-closed write guards for garmin-for-muse."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import GarminAdapter, GarminAdapterError
from garmin_for_muse.models import (
    ActivityDetailResponse,
    ActivitySummary,
    BodyBatterySummary,
    CreateAndScheduleWorkoutRequest,
    CreateWorkoutRequest,
    DailyHealthResponse,
    HrvSummary,
    LibraryWorkoutItem,
    PersonalRecordItem,
    PersonalRecordsResponse,
    RecentActivitiesResponse,
    RescheduleWorkoutRequest,
    ScheduledWorkoutItem,
    ScheduledWorkoutsResponse,
    SleepSummary,
    StressSummary,
    TrainingReadinessSummary,
    TrainingStatusResponse,
    TrendDayItem,
    WorkoutLibraryResponse,
    build_garmin_running_workout_payload,
)
from garmin_for_muse.security import redact_secrets
from garmin_for_muse.storage import SQLiteStorage

TTL_PAST_DAILY_HEALTH = 30 * 86400
TTL_TODAY_DAILY_HEALTH = 2 * 3600
TTL_ACTIVITY_DETAIL = 30 * 86400
TTL_TRAINING_STATUS = 6 * 3600
TTL_PERSONAL_RECORDS = 24 * 3600
TTL_IDEMPOTENCY_KEY = 24 * 3600
TTL_IDEMPOTENCY_IN_PROGRESS = 300

IDEMPOTENCY_KEY_MIN_LEN = 8
IDEMPOTENCY_KEY_MAX_LEN = 128
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class ServiceError(RuntimeError):
    """Domain error mapped directly to a structured HTTP response."""

    def __init__(
        self,
        status_code: int,
        error: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.error = error
        self.message = message
        self.details = details or {}
        super().__init__(message)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _canonical_request_hash(method: str, path: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"method": method.upper(), "path": path, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _iter_months(start: date, end: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return months


def _parse_sleep(raw_sleep: Any) -> SleepSummary:
    if not isinstance(raw_sleep, dict):
        return SleepSummary()
    dto = raw_sleep.get("dailySleepDTO")
    if not isinstance(dto, dict):
        dto = raw_sleep

    scores = dto.get("sleepScores")
    overall_score: int | None = None
    if isinstance(scores, dict):
        overall = scores.get("overall")
        if isinstance(overall, dict):
            overall_score = _as_int(overall.get("value"))
        elif isinstance(overall, (int, float)):
            overall_score = _as_int(overall)
    if overall_score is None:
        overall_score = _as_int(dto.get("sleepScore"))

    duration_seconds = _as_int(dto.get("sleepTimeSeconds"))
    confirmation_type = dto.get("sleepWindowConfirmationType")
    confirmation_str = str(confirmation_type) if confirmation_type is not None else None

    confirmed = (
        confirmation_str not in (None, "", "UNCONFIRMED")
        and (duration_seconds is not None and duration_seconds > 0)
        and (overall_score is not None and overall_score > 0)
    )

    return SleepSummary(
        score=overall_score,
        duration_seconds=duration_seconds,
        deep_seconds=_as_int(dto.get("deepSleepSeconds")),
        light_seconds=_as_int(dto.get("lightSleepSeconds")),
        rem_seconds=_as_int(dto.get("remSleepSeconds")),
        awake_seconds=_as_int(dto.get("awakeSleepSeconds")),
        confirmation_type=confirmation_str,
        confirmed=confirmed,
    )


def _parse_hrv(raw_hrv: Any) -> HrvSummary:
    if not isinstance(raw_hrv, dict):
        return HrvSummary()
    summary = raw_hrv.get("hrvSummary")
    if not isinstance(summary, dict):
        summary = raw_hrv
    baseline = summary.get("baseline")
    if not isinstance(baseline, dict):
        baseline = {}
    return HrvSummary(
        weekly_avg=_as_float(summary.get("weeklyAvg")),
        last_night_avg=_as_float(summary.get("lastNightAvg")),
        last_night_5_min_high=_as_float(summary.get("lastNight5MinHigh")),
        status=str(summary["status"]) if summary.get("status") else None,
        baseline_low=_as_float(baseline.get("balancedLow")),
        baseline_high=_as_float(baseline.get("balancedUpper")),
    )


def _parse_readiness(raw_readiness: Any) -> TrainingReadinessSummary:
    if isinstance(raw_readiness, list):
        raw_readiness = raw_readiness[0] if raw_readiness else None
    if not isinstance(raw_readiness, dict):
        return TrainingReadinessSummary()
    recovery_minutes = _as_float(raw_readiness.get("recoveryTime"))
    recovery_hours = round(recovery_minutes / 60.0, 2) if recovery_minutes is not None else None
    return TrainingReadinessSummary(
        score=_as_int(raw_readiness.get("score")),
        level=str(raw_readiness["level"]) if raw_readiness.get("level") else None,
        recovery_time_hours=recovery_hours,
        sleep_score=_as_int(raw_readiness.get("sleepScore")),
        acute_load=_as_float(raw_readiness.get("acuteLoad")),
        hrv_weekly_average=_as_float(raw_readiness.get("hrvWeeklyAverage")),
        feedback_short=(
            str(raw_readiness["feedbackShort"]) if raw_readiness.get("feedbackShort") else None
        ),
    )


def _parse_body_battery(raw_bb: Any, raw_summary: Any) -> BodyBatterySummary:
    bb_item: dict[str, Any] = {}
    if isinstance(raw_bb, list) and raw_bb and isinstance(raw_bb[0], dict):
        bb_item = raw_bb[0]
    elif isinstance(raw_bb, dict):
        bb_item = raw_bb
    summary = raw_summary if isinstance(raw_summary, dict) else {}

    current = _as_int(summary.get("bodyBatteryMostRecentValue"))
    if current is None:
        current = _as_int(bb_item.get("bodyBatteryMostRecentValue"))
    if current is None:
        values_array = bb_item.get("bodyBatteryValuesArray")
        if isinstance(values_array, list):
            for entry in reversed(values_array):
                if isinstance(entry, (list, tuple)) and len(entry) >= 2 and entry[1] is not None:
                    current = _as_int(entry[1])
                    break
                if isinstance(entry, dict) and entry.get("value") is not None:
                    current = _as_int(entry.get("value"))
                    break

    return BodyBatterySummary(
        current=current,
        charged=_as_int(bb_item.get("charged") if bb_item.get("charged") is not None else summary.get("bodyBatteryChargedValue")),
        drained=_as_int(bb_item.get("drained") if bb_item.get("drained") is not None else summary.get("bodyBatteryDrainedValue")),
        highest=_as_int(summary.get("bodyBatteryHighestValue") if summary.get("bodyBatteryHighestValue") is not None else bb_item.get("highestValue")),
        lowest=_as_int(summary.get("bodyBatteryLowestValue") if summary.get("bodyBatteryLowestValue") is not None else bb_item.get("lowestValue")),
    )


def _parse_stress(raw_stress: Any, raw_summary: Any) -> StressSummary:
    stress = raw_stress if isinstance(raw_stress, dict) else {}
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    avg = _as_int(
        stress.get("avgStressLevel")
        if stress.get("avgStressLevel") is not None
        else summary.get("averageStressLevel")
    )
    max_val = _as_int(
        stress.get("maxStressLevel")
        if stress.get("maxStressLevel") is not None
        else summary.get("maxStressLevel")
    )
    qualifier = stress.get("stressQualifier") or summary.get("stressQualifier")
    return StressSummary(
        avg=avg,
        max=max_val,
        qualifier=str(qualifier) if qualifier else None,
    )


def _parse_resting_hr(raw_rhr: Any, raw_summary: Any) -> int | None:
    if isinstance(raw_rhr, dict):
        all_metrics = raw_rhr.get("allMetrics")
        if isinstance(all_metrics, dict):
            metrics_map = all_metrics.get("metricsMap")
            if isinstance(metrics_map, dict):
                rhr_list = metrics_map.get("WELLNESS_RESTING_HEART_RATE")
                if isinstance(rhr_list, list) and rhr_list and isinstance(rhr_list[0], dict):
                    val = _as_int(rhr_list[0].get("value"))
                    if val is not None:
                        return val
        direct = _as_int(raw_rhr.get("restingHeartRate"))
        if direct is not None:
            return direct
    if isinstance(raw_summary, dict):
        return _as_int(raw_summary.get("restingHeartRate"))
    return None


def _parse_activity_summary(item: dict[str, Any]) -> ActivitySummary | None:
    aid = _as_int(item.get("activityId"))
    if aid is None:
        return None
    act_type_obj = item.get("activityType")
    act_type = (
        act_type_obj.get("typeKey")
        if isinstance(act_type_obj, dict)
        else (str(act_type_obj) if act_type_obj else None)
    )
    return ActivitySummary(
        activity_id=aid,
        name=item.get("activityName"),
        activity_type=act_type,
        start_time_local=item.get("startTimeLocal"),
        start_time_gmt=item.get("startTimeGMT"),
        distance_meters=_as_float(item.get("distance")),
        duration_seconds=_as_float(item.get("duration")),
        moving_duration_seconds=_as_float(item.get("movingDuration")),
        average_speed_mps=_as_float(item.get("averageSpeed")),
        average_hr=_as_float(item.get("averageHR")),
        max_hr=_as_float(item.get("maxHR")),
        calories=_as_float(item.get("calories")),
        elevation_gain_meters=_as_float(item.get("elevationGain")),
        average_cadence=_as_float(
            item.get("averageRunningCadenceInStepsPerMinute")
            or item.get("averageCadence")
        ),
        training_load=_as_float(item.get("activityTrainingLoad")),
        aerobic_te=_as_float(item.get("aerobicTrainingEffect")),
        anaerobic_te=_as_float(item.get("anaerobicTrainingEffect")),
    )


def _normalize_scheduled_workouts(raw: Any, year: int, month: int) -> list[ScheduledWorkoutItem]:
    items_raw: list[dict[str, Any]] = []
    if isinstance(raw, list):
        items_raw = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        if isinstance(raw.get("calendarItems"), list):
            for entry in raw["calendarItems"]:
                if isinstance(entry, dict) and entry.get("itemType") in (None, "workout"):
                    items_raw.append(entry)
        elif isinstance(raw.get("scheduledWorkouts"), list):
            items_raw = [x for x in raw["scheduledWorkouts"] if isinstance(x, dict)]
        elif isinstance(raw.get("workouts"), list):
            items_raw = [x for x in raw["workouts"] if isinstance(x, dict)]

    results: list[ScheduledWorkoutItem] = []
    for entry in items_raw:
        item_date = entry.get("date") or entry.get("calendarDate") or entry.get("scheduledDate")
        if not item_date:
            continue
        item_date_str = str(item_date)[:10]
        if not item_date_str.startswith(f"{year:04d}-{month:02d}"):
            continue
        schedule_id = _as_int(entry.get("id") or entry.get("workoutScheduleId") or entry.get("scheduleId"))
        workout_id = _as_int(entry.get("workoutId"))
        sport_obj = entry.get("sportTypeKey") or entry.get("sport")
        if not sport_obj and isinstance(entry.get("sportType"), dict):
            sport_obj = entry["sportType"].get("sportTypeKey")
        results.append(
            ScheduledWorkoutItem(
                schedule_id=schedule_id,
                workout_id=workout_id,
                name=entry.get("title") or entry.get("workoutName") or entry.get("name"),
                scheduled_date=item_date_str,
                sport=str(sport_obj) if sport_obj else None,
                estimated_duration_seconds=_as_int(entry.get("estimatedDurationInSecs") or entry.get("duration")),
                estimated_distance_meters=_as_float(entry.get("estimatedDistanceInMeters") or entry.get("distance")),
            )
        )
    return results


def _extract_schedule_id(schedule_raw: Any) -> int | None:
    if isinstance(schedule_raw, dict):
        for key in ("workoutScheduleId", "scheduleId", "id"):
            val = _as_int(schedule_raw.get(key))
            if val is not None:
                return val
        nested = schedule_raw.get("workoutSchedule")
        if isinstance(nested, dict):
            for key in ("workoutScheduleId", "scheduleId", "id"):
                val = _as_int(nested.get(key))
                if val is not None:
                    return val
        if "result" in schedule_raw:
            return _as_int(schedule_raw.get("result"))
        return None
    return _as_int(schedule_raw)


def _normalize_idempotency_key(idem_key: str | None) -> str | None:
    if idem_key is None:
        return None
    normalized = idem_key.strip()
    if not normalized:
        return None
    if not IDEMPOTENCY_KEY_RE.fullmatch(normalized):
        raise ServiceError(
            400,
            "invalid_idempotency_key",
            (
                f"Idempotency-Key must be {IDEMPOTENCY_KEY_MIN_LEN} to "
                f"{IDEMPOTENCY_KEY_MAX_LEN} ASCII characters matching [A-Za-z0-9._:-]."
            ),
        )
    return normalized


class GarminForMuseService:
    """Orchestrates reads, caching, normalization, and guarded writes."""

    def __init__(
        self,
        *,
        settings: Settings,
        storage: SQLiteStorage,
        adapter: GarminAdapter,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.adapter = adapter
        self._tz = ZoneInfo(settings.timezone)
        self._write_lock = threading.Lock()

    def today_local(self) -> date:
        return datetime.now(UTC).astimezone(self._tz).date()

    def _validate_iso_date(self, value: str, field_name: str = "date") -> date:
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ServiceError(
                422,
                "invalid_date",
                f"Field '{field_name}' must be formatted as YYYY-MM-DD.",
            ) from exc

    def _build_trend_7d(self, anchor_date: date, today: date) -> list[TrendDayItem]:
        start_date = anchor_date - timedelta(days=6)
        hrv_by_date: dict[str, tuple[float | None, str | None]] = {}

        hrv_range = self.adapter.fetch_hrv_range(start_date.isoformat(), anchor_date.isoformat())
        if isinstance(hrv_range, dict):
            summaries = hrv_range.get("hrvSummaries")
            if isinstance(summaries, list):
                for entry in summaries:
                    if not isinstance(entry, dict):
                        continue
                    cdate = entry.get("calendarDate")
                    if cdate:
                        hrv_by_date[str(cdate)[:10]] = (
                            _as_float(entry.get("lastNightAvg")),
                            str(entry["status"]) if entry.get("status") else None,
                        )

        trend: list[TrendDayItem] = []
        for offset in range(6, -1, -1):
            day = anchor_date - timedelta(days=offset)
            day_str = day.isoformat()
            cached_daily = self.storage.cache_get(f"daily_health:{day_str}")
            sleep_score: int | None = None
            sleep_duration: int | None = None
            hrv_avg: float | None = None
            hrv_status: str | None = None

            if isinstance(cached_daily, dict):
                sleep_data = cached_daily.get("sleep") or {}
                sleep_score = _as_int(sleep_data.get("score"))
                sleep_duration = _as_int(sleep_data.get("duration_seconds"))
                hrv_data = cached_daily.get("hrv") or {}
                hrv_avg = _as_float(hrv_data.get("last_night_avg"))
                hrv_status = hrv_data.get("status")
            else:
                cached_trend_sleep = self.storage.cache_get(f"trend_sleep:{day_str}")
                if isinstance(cached_trend_sleep, dict):
                    sleep_score = _as_int(cached_trend_sleep.get("score"))
                    sleep_duration = _as_int(cached_trend_sleep.get("duration_seconds"))
                elif day < today:
                    sleep_raw = self.adapter.fetch_sleep_for_date(day_str)
                    parsed_sleep = _parse_sleep(sleep_raw)
                    sleep_score = parsed_sleep.score
                    sleep_duration = parsed_sleep.duration_seconds
                    self.storage.cache_set(
                        f"trend_sleep:{day_str}",
                        "trend_sleep",
                        {
                            "score": sleep_score,
                            "duration_seconds": sleep_duration,
                        },
                        TTL_PAST_DAILY_HEALTH,
                    )

            if hrv_avg is None and day_str in hrv_by_date:
                hrv_avg, hrv_status = hrv_by_date[day_str]

            trend.append(
                TrendDayItem(
                    date=day_str,
                    sleep_score=sleep_score,
                    sleep_duration_seconds=sleep_duration,
                    hrv_last_night_avg=hrv_avg,
                    hrv_status=hrv_status,
                )
            )
        return trend

    # --- Read methods ---

    def get_daily_health(
        self,
        date_str: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> DailyHealthResponse:
        today = self.today_local()
        target_date = self._validate_iso_date(date_str, "date") if date_str else today
        target_str = target_date.isoformat()
        cache_key = f"daily_health:{target_str}"

        if not force_refresh:
            cached = self.storage.cache_get(cache_key)
            if isinstance(cached, dict):
                cached["cached"] = True
                return DailyHealthResponse.model_validate(cached)

        raw = self.adapter.fetch_daily_health_raw(target_str)
        sleep = _parse_sleep(raw.get("sleep"))
        hrv = _parse_hrv(raw.get("hrv"))
        readiness = _parse_readiness(raw.get("training_readiness"))
        body_battery = _parse_body_battery(raw.get("body_battery"), raw.get("summary"))
        stress = _parse_stress(raw.get("stress"), raw.get("summary"))
        resting_hr = _parse_resting_hr(raw.get("rhr"), raw.get("summary"))

        trend_7d = self._build_trend_7d(target_date, today)
        # Ensure anchor day in trend reflects freshly fetched data.
        if trend_7d and trend_7d[-1].date == target_str:
            trend_7d[-1] = TrendDayItem(
                date=target_str,
                sleep_score=sleep.score,
                sleep_duration_seconds=sleep.duration_seconds,
                hrv_last_night_avg=hrv.last_night_avg,
                hrv_status=hrv.status,
            )

        response = DailyHealthResponse(
            date=target_str,
            cached=False,
            sleep_confirmed=sleep.confirmed,
            sleep=sleep,
            hrv=hrv,
            training_readiness=readiness,
            resting_hr=resting_hr,
            body_battery=body_battery,
            stress=stress,
            trend_7d=trend_7d,
        )

        ttl = TTL_PAST_DAILY_HEALTH if target_date < today else TTL_TODAY_DAILY_HEALTH
        self.storage.cache_set(cache_key, "daily_health", response.model_dump(), ttl)

        if sleep.confirmed:
            self.storage.sync_state_set(f"morning_confirmed:{target_str}", True)

        return response

    def get_recent_activities(
        self,
        *,
        limit: int = 20,
        start_date: str | None = None,
        end_date: str | None = None,
        since_id: int | None = None,
        activity_type: str | None = None,
    ) -> RecentActivitiesResponse:
        if start_date:
            self._validate_iso_date(start_date, "start_date")
        if end_date:
            self._validate_iso_date(end_date, "end_date")

        raw_list = self.adapter.fetch_recent_activities(
            limit=limit,
            start_date=start_date,
            end_date=end_date,
            activity_type=activity_type,
        )

        items: list[ActivitySummary] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            parsed = _parse_activity_summary(entry)
            if parsed is None:
                continue
            if since_id is not None and parsed.activity_id <= since_id:
                break
            items.append(parsed)
            if len(items) >= limit:
                break

        return RecentActivitiesResponse(count=len(items), activities=items)

    def get_activity_detail(self, activity_id: int) -> ActivityDetailResponse:
        cache_key = f"activity_detail:{activity_id}"
        cached = self.storage.cache_get(cache_key)
        if isinstance(cached, dict):
            cached["cached"] = True
            return ActivityDetailResponse.model_validate(cached)

        raw = self.adapter.fetch_activity_detail(activity_id)
        summary_raw = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
        summary_dto = (
            summary_raw.get("summaryDTO")
            if isinstance(summary_raw.get("summaryDTO"), dict)
            else summary_raw
        )

        splits_raw = raw.get("splits")
        splits: list[dict[str, Any]] = []
        if isinstance(splits_raw, dict):
            lap_dtos = splits_raw.get("lapDTOs")
            if isinstance(lap_dtos, list):
                splits = [x for x in lap_dtos if isinstance(x, dict)]
        elif isinstance(splits_raw, list):
            splits = [x for x in splits_raw if isinstance(x, dict)]

        hr_zones_raw = raw.get("hr_zones")
        hr_zones: list[dict[str, Any]] = []
        if isinstance(hr_zones_raw, list):
            hr_zones = [x for x in hr_zones_raw if isinstance(x, dict)]
        elif isinstance(hr_zones_raw, dict) and isinstance(hr_zones_raw.get("zones"), list):
            hr_zones = [x for x in hr_zones_raw["zones"] if isinstance(x, dict)]

        running_dynamics = {
            "average_cadence": _as_float(summary_dto.get("averageRunCadence") or summary_dto.get("averageRunningCadenceInStepsPerMinute")),
            "max_cadence": _as_float(summary_dto.get("maxRunCadence") or summary_dto.get("maxRunningCadenceInStepsPerMinute")),
            "stride_length_cm": _as_float(summary_dto.get("strideLength")),
            "ground_contact_time_ms": _as_float(summary_dto.get("groundContactTime")),
            "vertical_oscillation_cm": _as_float(summary_dto.get("verticalOscillation")),
            "vertical_ratio": _as_float(summary_dto.get("verticalRatio")),
            "average_power_watts": _as_float(summary_dto.get("averagePower")),
        }

        training_load = {
            "activity_training_load": _as_float(summary_dto.get("activityTrainingLoad")),
            "aerobic_training_effect": _as_float(summary_dto.get("trainingEffect") or summary_dto.get("aerobicTrainingEffect")),
            "anaerobic_training_effect": _as_float(summary_dto.get("anaerobicTrainingEffect")),
            "training_effect_label": summary_dto.get("trainingEffectLabel"),
            "moderate_intensity_minutes": _as_int(summary_dto.get("moderateIntensityMinutes")),
            "vigorous_intensity_minutes": _as_int(summary_dto.get("vigorousIntensityMinutes")),
        }

        response = ActivityDetailResponse(
            activity_id=activity_id,
            cached=False,
            summary=summary_raw,
            splits=splits,
            hr_zones=hr_zones,
            running_dynamics=running_dynamics,
            training_load=training_load,
            weather=raw.get("weather") if isinstance(raw.get("weather"), dict) else {},
        )
        self.storage.cache_set(cache_key, "activity_detail", response.model_dump(), TTL_ACTIVITY_DETAIL)
        return response

    def get_training_status(self, date_str: str | None = None) -> TrainingStatusResponse:
        target_str = (
            self._validate_iso_date(date_str, "date").isoformat()
            if date_str
            else self.today_local().isoformat()
        )
        cache_key = f"training_status:{target_str}"
        cached = self.storage.cache_get(cache_key)
        if isinstance(cached, dict):
            cached["cached"] = True
            return TrainingStatusResponse.model_validate(cached)

        raw = self.adapter.fetch_training_status(target_str)
        ts = raw.get("training_status") if isinstance(raw.get("training_status"), dict) else {}
        latest_ts = ts.get("mostRecentTrainingStatus")
        latest_data: dict[str, Any] = {}
        if isinstance(latest_ts, dict):
            by_device = latest_ts.get("latestTrainingStatusData")
            if isinstance(by_device, dict) and by_device:
                first = next(iter(by_device.values()))
                if isinstance(first, dict):
                    latest_data = first

        acute_dto = latest_data.get("acuteTrainingLoadDTO")
        if not isinstance(acute_dto, dict):
            acute_dto = {}

        balance_obj = ts.get("mostRecentTrainingLoadBalance")
        load_balance: dict[str, Any] = {}
        if isinstance(balance_obj, dict):
            metrics_map = balance_obj.get("metricsTrainingLoadBalanceDTOMap")
            if isinstance(metrics_map, dict) and metrics_map:
                first = next(iter(metrics_map.values()))
                if isinstance(first, dict):
                    load_balance = first

        vo2_running: float | None = None
        vo2_cycling: float | None = None
        max_metrics = raw.get("max_metrics")
        if isinstance(max_metrics, list) and max_metrics:
            entry = max_metrics[0] if isinstance(max_metrics[0], dict) else {}
        elif isinstance(max_metrics, dict):
            entry = max_metrics
        else:
            entry = {}
        generic = entry.get("generic") if isinstance(entry.get("generic"), dict) else {}
        cycling = entry.get("cycling") if isinstance(entry.get("cycling"), dict) else {}
        vo2_running = _as_float(generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue"))
        vo2_cycling = _as_float(cycling.get("vo2MaxPreciseValue") or cycling.get("vo2MaxValue"))

        response = TrainingStatusResponse(
            date=target_str,
            cached=False,
            training_status=(
                str(latest_data["trainingStatusFeedbackPhrase"])
                if latest_data.get("trainingStatusFeedbackPhrase")
                else (str(latest_data["trainingStatus"]) if latest_data.get("trainingStatus") is not None else None)
            ),
            training_status_phrase=latest_data.get("trainingStatusFeedbackPhrase"),
            acute_load=_as_float(acute_dto.get("dailyTrainingLoadAcute")),
            chronic_load=_as_float(acute_dto.get("dailyTrainingLoadChronic")),
            acwr=_as_float(acute_dto.get("dailyAcuteChronicWorkloadRatio")),
            load_balance=load_balance,
            vo2max_running=vo2_running,
            vo2max_cycling=vo2_cycling,
        )
        self.storage.cache_set(cache_key, "training_status", response.model_dump(), TTL_TRAINING_STATUS)
        return response

    def get_personal_records(self) -> PersonalRecordsResponse:
        cache_key = "personal_records"
        cached = self.storage.cache_get(cache_key)
        if isinstance(cached, dict):
            cached["cached"] = True
            return PersonalRecordsResponse.model_validate(cached)

        raw = self.adapter.fetch_personal_records()
        raw_items: list[dict[str, Any]] = []
        if isinstance(raw, list):
            raw_items = [x for x in raw if isinstance(x, dict)]
        elif isinstance(raw, dict):
            for key in ("personalRecords", "records", "data"):
                if isinstance(raw.get(key), list):
                    raw_items = [x for x in raw[key] if isinstance(x, dict)]
                    break

        records: list[PersonalRecordItem] = []
        for entry in raw_items:
            records.append(
                PersonalRecordItem(
                    record_type=str(entry.get("typeId") or entry.get("recordType") or entry.get("typeKey") or "unknown"),
                    activity_id=_as_int(entry.get("activityId")),
                    value=_as_float(entry.get("value")),
                    date=entry.get("prStartTimeGmtFormatted") or entry.get("actStartDateTimeInGMTFormatted") or entry.get("date"),
                )
            )

        response = PersonalRecordsResponse(cached=False, count=len(records), records=records)
        self.storage.cache_set(cache_key, "personal_records", response.model_dump(), TTL_PERSONAL_RECORDS)
        return response

    def get_scheduled_workouts(self, year: int, month: int) -> ScheduledWorkoutsResponse:
        raw = self.adapter.fetch_scheduled_workouts_month(year, month)
        workouts = _normalize_scheduled_workouts(raw, year, month)
        return ScheduledWorkoutsResponse(year=year, month=month, count=len(workouts), workouts=workouts)

    def get_workouts_library(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        sport_type_keys: list[str] | None = None,
    ) -> WorkoutLibraryResponse:
        raw = self.adapter.fetch_workouts_library(
            start=start,
            limit=limit,
            sport_type_keys=sport_type_keys,
        )
        workouts: list[LibraryWorkoutItem] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            wid = _as_int(entry.get("workoutId"))
            if wid is None:
                continue
            sport_type = entry.get("sportType")
            sport_key = sport_type.get("sportTypeKey") if isinstance(sport_type, dict) else None
            workouts.append(
                LibraryWorkoutItem(
                    workout_id=wid,
                    name=entry.get("workoutName") or entry.get("name"),
                    description=entry.get("description"),
                    sport=sport_key,
                    estimated_duration_seconds=_as_int(entry.get("estimatedDurationInSecs")),
                    estimated_distance_meters=_as_float(entry.get("estimatedDistanceInMeters")),
                    updated_date=entry.get("updateDate") or entry.get("updatedDate"),
                )
            )
        return WorkoutLibraryResponse(start=start, limit=limit, count=len(workouts), workouts=workouts)

    # --- Write guards & helpers ---

    def _check_horizon(self, target_date_str: str) -> date:
        target = self._validate_iso_date(target_date_str, "scheduled_date")
        today = self.today_local()
        max_date = today + timedelta(days=self.settings.workout_horizon_days)
        if target < today or target > max_date:
            raise ServiceError(
                422,
                "date_out_of_horizon",
                f"Target date {target_str_safe(target)} must be between {today.isoformat()} and {max_date.isoformat()}.",
                details={
                    "target_date": target.isoformat(),
                    "min_date": today.isoformat(),
                    "max_date": max_date.isoformat(),
                },
            )
        return target

    def _check_read_only(self, effective_dry_run: bool) -> None:
        if self.settings.read_only and not effective_dry_run:
            raise ServiceError(
                403,
                "read_only_mode",
                "Service is running in GARMIN_READ_ONLY mode; write rejected.",
            )

    def _begin_idempotency(
        self,
        *,
        idem_key: str | None,
        method: str,
        path: str,
        request_hash: str,
        required: bool,
        effective_dry_run: bool,
    ) -> tuple[str | None, tuple[int, dict[str, Any]] | None]:
        normalized = _normalize_idempotency_key(idem_key)
        if effective_dry_run:
            return normalized, None
        if normalized is None:
            if required:
                raise ServiceError(
                    400,
                    "missing_idempotency_key",
                    "Idempotency-Key header is required for this write operation.",
                )
            return None, None
        outcome, data = self.storage.idempotency_reserve(
            idem_key=normalized,
            method=method,
            path=path,
            request_hash=request_hash,
            in_progress_ttl_seconds=TTL_IDEMPOTENCY_IN_PROGRESS,
        )
        if outcome == "conflict":
            raise ServiceError(
                409,
                "idempotency_key_conflict",
                "Idempotency-Key was already used with a different request payload.",
            )
        if outcome == "in_progress":
            raise ServiceError(
                409,
                "idempotency_key_in_progress",
                "A write operation with this Idempotency-Key is already in progress.",
            )
        if outcome == "replay" and data is not None:
            return normalized, (data["status_code"], data["response"])
        return normalized, None

    def _fetch_month_fail_closed(self, year: int, month: int) -> list[ScheduledWorkoutItem]:
        try:
            raw = self.adapter.fetch_scheduled_workouts_month(year, month)
            return _normalize_scheduled_workouts(raw, year, month)
        except GarminAdapterError as exc:
            status = 503 if exc.status_code in (429, 503) else 502
            raise ServiceError(
                status,
                "calendar_check_failed",
                "Fail-closed: unable to verify target calendar month before writing.",
                details={
                    "upstream_error": exc.error,
                    "upstream_message": redact_secrets(exc.message),
                },
            ) from exc
        except Exception as exc:
            raise ServiceError(
                502,
                "calendar_check_failed",
                "Fail-closed: unable to verify target calendar month before writing.",
            ) from exc

    def _resolve_schedule_id_from_calendar(
        self,
        *,
        workout_id: int,
        target_date: date,
    ) -> int | None:
        try:
            raw = self.adapter.fetch_scheduled_workouts_month(target_date.year, target_date.month)
            items = _normalize_scheduled_workouts(raw, target_date.year, target_date.month)
        except Exception:
            return None
        target_str = target_date.isoformat()
        matches = [
            w.schedule_id
            for w in items
            if w.workout_id == workout_id
            and w.scheduled_date == target_str
            and w.schedule_id is not None
        ]
        return matches[-1] if matches else None

    # --- Write operations ---

    def create_workout(
        self,
        req: CreateWorkoutRequest,
        *,
        idem_key: str | None,
        header_dry_run: bool = False,
        query_dry_run: bool = False,
        path: str = "/v1/workouts",
    ) -> tuple[int, dict[str, Any], bool]:
        if req.sport != "running":
            raise ServiceError(
                422,
                "sport_not_supported",
                f"Sport '{req.sport}' is not supported for writes in v0.1; only 'running' is enabled.",
            )

        effective_dry_run = bool(
            req.dry_run or header_dry_run or query_dry_run or self.settings.dry_run
        )
        self._check_read_only(effective_dry_run)

        payload_dict = req.model_dump()
        req_hash = _canonical_request_hash("POST", path, payload_dict)
        garmin_payload = build_garmin_running_workout_payload(req)

        if effective_dry_run:
            _normalize_idempotency_key(idem_key)
            return (
                200,
                {
                    "dry_run": True,
                    "action": "create_workout",
                    "validated": True,
                    "conflicts": [],
                    "payload_preview": garmin_payload,
                },
                False,
            )

        with self._write_lock:
            normalized_key, replay = self._begin_idempotency(
                idem_key=idem_key,
                method="POST",
                path=path,
                request_hash=req_hash,
                required=True,
                effective_dry_run=False,
            )
            if replay is not None:
                status_code, body = replay
                body_copy = dict(body)
                if status_code in (200, 201):
                    body_copy["replayed"] = True
                return status_code, body_copy, True

            reserved = normalized_key is not None
            try:
                workout_id = self.adapter.create_running_workout(garmin_payload)
                response_body = {
                    "workout_id": workout_id,
                    "name": req.name,
                    "sport": req.sport,
                    "replayed": False,
                }
                if normalized_key:
                    self.storage.idempotency_save(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                        request_hash=req_hash,
                        status_code=201,
                        response=response_body,
                        ttl_seconds=TTL_IDEMPOTENCY_KEY,
                    )
                    reserved = False
                return 201, response_body, False
            except BaseException:
                if reserved and normalized_key:
                    self.storage.idempotency_release(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                    )
                raise

    def create_and_schedule_workout(
        self,
        req: CreateAndScheduleWorkoutRequest,
        *,
        idem_key: str | None,
        header_dry_run: bool = False,
        path: str = "/v1/workouts/create-and-schedule",
    ) -> tuple[int, dict[str, Any], bool]:
        if req.sport != "running":
            raise ServiceError(
                422,
                "sport_not_supported",
                f"Sport '{req.sport}' is not supported for writes in v0.1; only 'running' is enabled.",
            )

        target_date = self._check_horizon(req.scheduled_date)
        effective_dry_run = bool(req.dry_run or header_dry_run or self.settings.dry_run)
        self._check_read_only(effective_dry_run)

        payload_dict = req.model_dump()
        req_hash = _canonical_request_hash("POST", path, payload_dict)
        garmin_payload = build_garmin_running_workout_payload(req)

        if effective_dry_run:
            _normalize_idempotency_key(idem_key)
            month_workouts = self._fetch_month_fail_closed(target_date.year, target_date.month)
            conflicts = [
                w.model_dump() for w in month_workouts if w.scheduled_date == req.scheduled_date
            ]
            if conflicts:
                raise ServiceError(
                    409,
                    "schedule_conflict",
                    f"Date {req.scheduled_date} already has scheduled workout(s).",
                    details={"conflicts": conflicts},
                )
            return (
                200,
                {
                    "dry_run": True,
                    "action": "create_and_schedule_workout",
                    "validated": True,
                    "conflicts": [],
                    "payload_preview": garmin_payload,
                },
                False,
            )

        with self._write_lock:
            normalized_key, replay = self._begin_idempotency(
                idem_key=idem_key,
                method="POST",
                path=path,
                request_hash=req_hash,
                required=True,
                effective_dry_run=False,
            )
            if replay is not None:
                status_code, body = replay
                body_copy = dict(body)
                if status_code in (200, 201):
                    body_copy["replayed"] = True
                return status_code, body_copy, True

            reserved = normalized_key is not None
            try:
                # Fail-closed anti-conflict check on target month.
                month_workouts = self._fetch_month_fail_closed(target_date.year, target_date.month)
                conflicts = [
                    w.model_dump() for w in month_workouts if w.scheduled_date == req.scheduled_date
                ]
                if conflicts:
                    raise ServiceError(
                        409,
                        "schedule_conflict",
                        f"Date {req.scheduled_date} already has scheduled workout(s).",
                        details={"conflicts": conflicts},
                    )

                # Step 1: create workout
                workout_id = self.adapter.create_running_workout(garmin_payload)

                # Step 2: schedule workout (explicit 502 on partial failure + store idempotency record!)
                try:
                    schedule_raw = self.adapter.schedule_workout(workout_id, req.scheduled_date)
                except Exception as exc:
                    partial_body: dict[str, Any] = {
                        "error": "schedule_failed_after_create",
                        "message": "Workout was created in Garmin library, but scheduling failed.",
                        "workout_id": workout_id,
                        "scheduled_date": req.scheduled_date,
                        "details": {"upstream_error": redact_secrets(str(exc))},
                    }
                    if normalized_key:
                        self.storage.idempotency_save(
                            idem_key=normalized_key,
                            method="POST",
                            path=path,
                            request_hash=req_hash,
                            status_code=502,
                            response=partial_body,
                            ttl_seconds=TTL_IDEMPOTENCY_KEY,
                        )
                        reserved = False
                    return 502, partial_body, False

                schedule_id = _extract_schedule_id(schedule_raw)
                if schedule_id is None:
                    schedule_id = self._resolve_schedule_id_from_calendar(
                        workout_id=workout_id,
                        target_date=target_date,
                    )

                response_body = {
                    "workout_id": workout_id,
                    "schedule_id": schedule_id,
                    "name": req.name,
                    "sport": req.sport,
                    "scheduled_date": req.scheduled_date,
                    "replayed": False,
                }
                if normalized_key:
                    self.storage.idempotency_save(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                        request_hash=req_hash,
                        status_code=201,
                        response=response_body,
                        ttl_seconds=TTL_IDEMPOTENCY_KEY,
                    )
                    reserved = False
                return 201, response_body, False
            except BaseException:
                if reserved and normalized_key:
                    self.storage.idempotency_release(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                    )
                raise

    def unschedule_workout(
        self,
        schedule_id: int,
        *,
        idem_key: str | None = None,
        header_dry_run: bool = False,
        query_dry_run: bool = False,
        path: str | None = None,
    ) -> tuple[int, dict[str, Any], bool]:
        actual_path = path or f"/v1/workouts/schedule/{schedule_id}"
        effective_dry_run = bool(header_dry_run or query_dry_run or self.settings.dry_run)
        self._check_read_only(effective_dry_run)

        if effective_dry_run:
            _normalize_idempotency_key(idem_key)
            return (
                200,
                {
                    "dry_run": True,
                    "action": "unschedule_workout",
                    "validated": True,
                    "conflicts": [],
                    "payload_preview": {"schedule_id": schedule_id},
                },
                False,
            )

        req_hash = _canonical_request_hash("DELETE", actual_path, {"schedule_id": schedule_id})
        with self._write_lock:
            normalized_key, replay = self._begin_idempotency(
                idem_key=idem_key,
                method="DELETE",
                path=actual_path,
                request_hash=req_hash,
                required=False,
                effective_dry_run=False,
            )
            if replay is not None:
                return replay[0], replay[1], True

            reserved = normalized_key is not None
            try:
                self.adapter.unschedule_workout(schedule_id)
                response_body = {"schedule_id": schedule_id, "unscheduled": True, "dry_run": False}
                if normalized_key:
                    self.storage.idempotency_save(
                        idem_key=normalized_key,
                        method="DELETE",
                        path=actual_path,
                        request_hash=req_hash,
                        status_code=200,
                        response=response_body,
                        ttl_seconds=TTL_IDEMPOTENCY_KEY,
                    )
                    reserved = False
                return 200, response_body, False
            except BaseException:
                if reserved and normalized_key:
                    self.storage.idempotency_release(
                        idem_key=normalized_key,
                        method="DELETE",
                        path=actual_path,
                    )
                raise

    def reschedule_workout(
        self,
        req: RescheduleWorkoutRequest,
        *,
        idem_key: str | None,
        header_dry_run: bool = False,
        path: str = "/v1/workouts/reschedule",
    ) -> tuple[int, dict[str, Any], bool]:
        target_date = self._check_horizon(req.target_date)
        effective_dry_run = bool(req.dry_run or header_dry_run or self.settings.dry_run)
        self._check_read_only(effective_dry_run)

        if effective_dry_run:
            _normalize_idempotency_key(idem_key)
            month_workouts = self._fetch_month_fail_closed(target_date.year, target_date.month)
            conflicts = [
                w.model_dump()
                for w in month_workouts
                if w.scheduled_date == req.target_date and w.schedule_id != req.schedule_id
            ]
            if conflicts:
                raise ServiceError(
                    409,
                    "schedule_conflict",
                    f"Target date {req.target_date} already has scheduled workout(s).",
                    details={"conflicts": conflicts},
                )
            return (
                200,
                {
                    "dry_run": True,
                    "action": "reschedule_workout",
                    "validated": True,
                    "conflicts": [],
                    "payload_preview": req.model_dump(),
                },
                False,
            )

        req_hash = _canonical_request_hash("POST", path, req.model_dump())
        with self._write_lock:
            normalized_key, replay = self._begin_idempotency(
                idem_key=idem_key,
                method="POST",
                path=path,
                request_hash=req_hash,
                required=True,
                effective_dry_run=False,
            )
            if replay is not None:
                status_code, body = replay
                body_copy = dict(body)
                if status_code == 200:
                    body_copy["replayed"] = True
                return status_code, body_copy, True

            reserved = normalized_key is not None
            try:
                month_workouts = self._fetch_month_fail_closed(target_date.year, target_date.month)
                conflicts = [
                    w.model_dump()
                    for w in month_workouts
                    if w.scheduled_date == req.target_date and w.schedule_id != req.schedule_id
                ]
                if conflicts:
                    raise ServiceError(
                        409,
                        "schedule_conflict",
                        f"Target date {req.target_date} already has scheduled workout(s).",
                        details={"conflicts": conflicts},
                    )

                self.adapter.reschedule_workout(req.schedule_id, req.target_date)
                response_body = {
                    "schedule_id": req.schedule_id,
                    "target_date": req.target_date,
                    "workout_id": req.workout_id,
                    "replayed": False,
                }
                if normalized_key:
                    self.storage.idempotency_save(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                        request_hash=req_hash,
                        status_code=200,
                        response=response_body,
                        ttl_seconds=TTL_IDEMPOTENCY_KEY,
                    )
                    reserved = False
                return 200, response_body, False
            except BaseException:
                if reserved and normalized_key:
                    self.storage.idempotency_release(
                        idem_key=normalized_key,
                        method="POST",
                        path=path,
                    )
                raise

    def delete_workout(
        self,
        workout_id: int,
        *,
        force: bool = False,
        idem_key: str | None = None,
        header_dry_run: bool = False,
        query_dry_run: bool = False,
        path: str | None = None,
    ) -> tuple[int, dict[str, Any], bool]:
        actual_path = path or f"/v1/workouts/{workout_id}"
        effective_dry_run = bool(header_dry_run or query_dry_run or self.settings.dry_run)
        self._check_read_only(effective_dry_run)

        def _check_not_scheduled() -> None:
            today = self.today_local()
            end_date = today + timedelta(days=self.settings.workout_horizon_days)
            matching_schedule_ids: list[int] = []
            for year, month in _iter_months(today, end_date):
                month_workouts = self._fetch_month_fail_closed(year, month)
                for w in month_workouts:
                    if w.workout_id == workout_id and w.schedule_id is not None:
                        matching_schedule_ids.append(w.schedule_id)
            if matching_schedule_ids:
                raise ServiceError(
                    409,
                    "workout_still_scheduled",
                    f"Workout {workout_id} is still scheduled on the calendar.",
                    details={"schedule_ids": matching_schedule_ids},
                )

        if effective_dry_run:
            _normalize_idempotency_key(idem_key)
            if not force:
                _check_not_scheduled()
            return (
                200,
                {
                    "dry_run": True,
                    "action": "delete_workout",
                    "validated": True,
                    "conflicts": [],
                    "payload_preview": {"workout_id": workout_id, "force": force},
                },
                False,
            )

        req_hash = _canonical_request_hash(
            "DELETE", actual_path, {"workout_id": workout_id, "force": force}
        )
        with self._write_lock:
            normalized_key, replay = self._begin_idempotency(
                idem_key=idem_key,
                method="DELETE",
                path=actual_path,
                request_hash=req_hash,
                required=False,
                effective_dry_run=False,
            )
            if replay is not None:
                return replay[0], replay[1], True

            reserved = normalized_key is not None
            try:
                if not force:
                    _check_not_scheduled()

                self.adapter.delete_workout(workout_id)
                response_body = {
                    "workout_id": workout_id,
                    "deleted": True,
                    "forced": force,
                    "dry_run": False,
                }
                if normalized_key:
                    self.storage.idempotency_save(
                        idem_key=normalized_key,
                        method="DELETE",
                        path=actual_path,
                        request_hash=req_hash,
                        status_code=200,
                        response=response_body,
                        ttl_seconds=TTL_IDEMPOTENCY_KEY,
                    )
                    reserved = False
                return 200, response_body, False
            except BaseException:
                if reserved and normalized_key:
                    self.storage.idempotency_release(
                        idem_key=normalized_key,
                        method="DELETE",
                        path=actual_path,
                    )
                raise


def target_str_safe(value: date) -> str:
    return value.isoformat()
