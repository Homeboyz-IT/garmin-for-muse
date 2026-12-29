"""Strict Pydantic v2 models and Garmin running workout payload builder."""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PACE_MIN_MPS = 0.5
PACE_MAX_MPS = 12.0
HR_BPM_MIN = 30.0
HR_BPM_MAX = 250.0
MAX_STEP_DURATION_SECONDS = 86400
MAX_STEP_DISTANCE_METERS = 300000.0
MAX_REPEAT_DEPTH = 3
MAX_TOTAL_WORKOUT_STEPS = 50


def _validate_iso_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Date must be formatted as YYYY-MM-DD.") from exc
    return parsed.isoformat()


class ErrorResponse(BaseModel):
    error: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class HealthCheckResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    read_only: bool
    dry_run: bool
    storage_ok: bool
    circuit_breaker: dict[str, Any]
    session: dict[str, Any]


class SleepSummary(BaseModel):
    score: int | None = None
    duration_seconds: int | None = None
    deep_seconds: int | None = None
    light_seconds: int | None = None
    rem_seconds: int | None = None
    awake_seconds: int | None = None
    confirmation_type: str | None = None
    confirmed: bool = False


class HrvSummary(BaseModel):
    weekly_avg: float | None = None
    last_night_avg: float | None = None
    last_night_5_min_high: float | None = None
    status: str | None = None
    baseline_low: float | None = None
    baseline_high: float | None = None


class TrainingReadinessFactor(BaseModel):
    percent: int | None = None
    feedback: str | None = None


class TrainingReadinessFactors(BaseModel):
    sleep_score: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)
    recovery_time: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)
    hrv: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)
    acute_load: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)
    sleep_history: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)
    stress_history: TrainingReadinessFactor = Field(default_factory=TrainingReadinessFactor)


class TrainingReadinessSummary(BaseModel):
    score: int | None = None
    level: str | None = None
    recovery_time_hours: float | None = None
    sleep_score: int | None = None
    acute_load: float | None = None
    hrv_weekly_average: float | None = None
    feedback_short: str | None = None
    feedback_long: str | None = None
    input_context: str | None = None
    timestamp: str | None = None
    valid_sleep: bool | None = None
    factors: TrainingReadinessFactors = Field(default_factory=TrainingReadinessFactors)


class BodyBatterySummary(BaseModel):
    current: int | None = None
    charged: int | None = None
    drained: int | None = None
    highest: int | None = None
    lowest: int | None = None


class IntradaySamplePoint(BaseModel):
    timestamp: str
    value: int


class StressSummary(BaseModel):
    avg: int | None = None
    max: int | None = None
    qualifier: str | None = None
    intraday_series: list[IntradaySamplePoint] = Field(default_factory=list)


class HeartRateSummary(BaseModel):
    resting: int | None = None
    min: int | None = None
    max: int | None = None
    avg: int | None = None
    latest: int | None = None
    intraday_series: list[IntradaySamplePoint] = Field(default_factory=list)


class StepsSummary(BaseModel):
    total: int | None = None
    goal: int | None = None
    goal_percent: float | None = None
    distance_meters: float | None = None


class TrendDayItem(BaseModel):
    date: str
    sleep_score: int | None = None
    sleep_duration_seconds: int | None = None
    hrv_last_night_avg: float | None = None
    hrv_status: str | None = None


class DailyHealthResponse(BaseModel):
    date: str
    cached: bool = False
    sleep_confirmed: bool = False
    sleep: SleepSummary = Field(default_factory=SleepSummary)
    hrv: HrvSummary = Field(default_factory=HrvSummary)
    training_readiness: TrainingReadinessSummary = Field(default_factory=TrainingReadinessSummary)
    resting_hr: int | None = None
    heart_rate: HeartRateSummary = Field(default_factory=HeartRateSummary)
    steps: StepsSummary = Field(default_factory=StepsSummary)
    body_battery: BodyBatterySummary = Field(default_factory=BodyBatterySummary)
    stress: StressSummary = Field(default_factory=StressSummary)
    trend_7d: list[TrendDayItem] = Field(default_factory=list)


class ActivitySummary(BaseModel):
    activity_id: int
    name: str | None = None
    activity_type: str | None = None
    start_time_local: str | None = None
    start_time_gmt: str | None = None
    distance_meters: float | None = None
    duration_seconds: float | None = None
    moving_duration_seconds: float | None = None
    average_speed_mps: float | None = None
    average_hr: float | None = None
    max_hr: float | None = None
    calories: float | None = None
    elevation_gain_meters: float | None = None
    average_cadence: float | None = None
    training_load: float | None = None
    aerobic_te: float | None = None
    anaerobic_te: float | None = None


class RecentActivitiesResponse(BaseModel):
    count: int
    activities: list[ActivitySummary]


class ActivityDetailResponse(BaseModel):
    activity_id: int
    cached: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    splits: list[dict[str, Any]] = Field(default_factory=list)
    hr_zones: list[dict[str, Any]] = Field(default_factory=list)
    running_dynamics: dict[str, Any] = Field(default_factory=dict)
    training_load: dict[str, Any] = Field(default_factory=dict)
    weather: dict[str, Any] = Field(default_factory=dict)


class TrainingStatusResponse(BaseModel):
    date: str
    cached: bool = False
    training_status: str | None = None
    training_status_phrase: str | None = None
    acute_load: float | None = None
    chronic_load: float | None = None
    acwr: float | None = None
    load_balance: dict[str, Any] = Field(default_factory=dict)
    vo2max_running: float | None = None
    vo2max_cycling: float | None = None


class PersonalRecordItem(BaseModel):
    record_type: str
    activity_id: int | None = None
    value: float | int | None = None
    date: str | None = None


class PersonalRecordsResponse(BaseModel):
    cached: bool = False
    count: int
    records: list[PersonalRecordItem]


class ScheduledWorkoutItem(BaseModel):
    schedule_id: int | None = None
    workout_id: int | None = None
    name: str | None = None
    scheduled_date: str
    sport: str | None = None
    estimated_duration_seconds: int | None = None
    estimated_distance_meters: float | None = None


class ScheduledWorkoutsResponse(BaseModel):
    year: int
    month: int
    count: int
    workouts: list[ScheduledWorkoutItem]


class LibraryWorkoutItem(BaseModel):
    workout_id: int
    name: str | None = None
    description: str | None = None
    sport: str | None = None
    estimated_duration_seconds: int | None = None
    estimated_distance_meters: float | None = None
    updated_date: str | None = None


class WorkoutLibraryResponse(BaseModel):
    start: int
    limit: int
    count: int
    workouts: list[LibraryWorkoutItem]


class WorkoutStepTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["no_target", "pace", "heart_rate_zone", "heart_rate_bpm"] = "no_target"
    min_value: float | None = None
    max_value: float | None = None
    zone: int | None = Field(default=None, ge=1, le=5)

    @model_validator(mode="after")
    def validate_target_fields(self) -> WorkoutStepTarget:
        if self.type == "no_target":
            if self.min_value is not None or self.max_value is not None or self.zone is not None:
                raise ValueError("min_value, max_value, and zone must be omitted when target type is 'no_target'.")
            return self
        if self.type == "heart_rate_zone":
            if self.zone is None:
                raise ValueError("zone (1..5) is required when target type is 'heart_rate_zone'.")
            if self.min_value is not None or self.max_value is not None:
                raise ValueError("min_value and max_value must be omitted when target type is 'heart_rate_zone'.")
            return self
        if self.type in ("pace", "heart_rate_bpm"):
            if self.zone is not None:
                raise ValueError(f"zone must be omitted when target type is '{self.type}'.")
            if self.min_value is None or self.max_value is None:
                raise ValueError(
                    f"min_value and max_value are required when target type is '{self.type}'."
                )
            if not math.isfinite(self.min_value) or not math.isfinite(self.max_value):
                raise ValueError("min_value and max_value must be finite numbers.")
            if self.min_value > self.max_value:
                raise ValueError("min_value must be less than or equal to max_value.")
            if self.type == "pace" and (
                self.min_value < PACE_MIN_MPS or self.max_value > PACE_MAX_MPS
            ):
                raise ValueError(
                    f"pace target values must be in [{PACE_MIN_MPS}, {PACE_MAX_MPS}] m/s."
                )
            if self.type == "heart_rate_bpm" and (
                self.min_value < HR_BPM_MIN or self.max_value > HR_BPM_MAX
            ):
                raise ValueError(
                    f"heart_rate_bpm target values must be in [{HR_BPM_MIN}, {HR_BPM_MAX}] bpm."
                )
        return self


class WorkoutStepInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_type: Literal["warmup", "interval", "recovery", "rest", "cooldown", "repeat"]
    duration_seconds: int | None = Field(default=None, gt=0, le=MAX_STEP_DURATION_SECONDS)
    distance_meters: float | None = Field(default=None, gt=0, le=MAX_STEP_DISTANCE_METERS)
    lap_button: bool = False
    target: WorkoutStepTarget = Field(default_factory=WorkoutStepTarget)
    description: str | None = Field(default=None, max_length=256)
    repeat_count: int | None = Field(default=None, ge=1, le=100)
    steps: list[WorkoutStepInput] | None = None

    @field_validator("distance_meters")
    @classmethod
    def check_distance_finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("distance_meters must be a finite number.")
        return value

    @model_validator(mode="after")
    def validate_step(self) -> WorkoutStepInput:
        if self.step_type == "repeat":
            if not self.repeat_count or not self.steps:
                raise ValueError("repeat step requires repeat_count and non-empty steps.")
            if self.duration_seconds is not None or self.distance_meters is not None or self.lap_button:
                raise ValueError(
                    "repeat step must not specify duration_seconds, distance_meters, or lap_button=true."
                )
            if self.target.type != "no_target":
                raise ValueError("repeat step must use target.type='no_target'.")
            return self
        if self.repeat_count is not None or self.steps is not None:
            raise ValueError("Non-repeat step must not specify repeat_count or steps.")
        end_conditions = (
            int(self.duration_seconds is not None)
            + int(self.distance_meters is not None)
            + int(self.lap_button)
        )
        if end_conditions != 1:
            raise ValueError(
                "Non-repeat step requires exactly one of duration_seconds, distance_meters, or lap_button=true."
            )
        return self


def _validate_step_tree(steps: list[WorkoutStepInput], depth: int = 0) -> int:
    """Validate maximum repeat nesting depth and return total step count."""
    total = 0
    for step in steps:
        total += 1
        if step.step_type == "repeat":
            next_depth = depth + 1
            if next_depth > MAX_REPEAT_DEPTH:
                raise ValueError(f"Repeat nesting depth exceeds maximum of {MAX_REPEAT_DEPTH}.")
            total += _validate_step_tree(step.steps or [], depth=next_depth)
        if total > MAX_TOTAL_WORKOUT_STEPS:
            raise ValueError(f"Workout exceeds maximum of {MAX_TOTAL_WORKOUT_STEPS} total steps.")
    return total


class CreateWorkoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    sport: str = Field(default="running", min_length=1, max_length=32)
    description: str | None = Field(default=None, max_length=500)
    steps: list[WorkoutStepInput] = Field(min_length=1)
    dry_run: bool = False

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("sport")
    @classmethod
    def normalize_sport(cls, value: str) -> str:
        return value.strip().lower()

    @model_validator(mode="after")
    def validate_tree(self) -> Self:
        _validate_step_tree(self.steps)
        return self


class CreateWorkoutResponse(BaseModel):
    workout_id: int
    name: str
    sport: str
    replayed: bool = False


class CreateAndScheduleWorkoutRequest(CreateWorkoutRequest):
    scheduled_date: str

    @field_validator("scheduled_date")
    @classmethod
    def check_date(cls, value: str) -> str:
        return _validate_iso_date(value)


class CreateAndScheduleWorkoutResponse(BaseModel):
    workout_id: int
    schedule_id: int | None = None
    name: str
    sport: str
    scheduled_date: str
    replayed: bool = False


class RescheduleWorkoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_id: int = Field(gt=0)
    target_date: str
    workout_id: int | None = Field(default=None, gt=0)
    dry_run: bool = False

    @field_validator("target_date")
    @classmethod
    def check_date(cls, value: str) -> str:
        return _validate_iso_date(value)


class RescheduleWorkoutResponse(BaseModel):
    schedule_id: int
    target_date: str
    workout_id: int | None = None
    replayed: bool = False


class UnscheduleWorkoutResponse(BaseModel):
    schedule_id: int
    unscheduled: bool = True
    dry_run: bool = False


class DeleteWorkoutResponse(BaseModel):
    workout_id: int
    deleted: bool = True
    forced: bool = False
    dry_run: bool = False


class DryRunResponse(BaseModel):
    dry_run: Literal[True] = True
    action: str
    validated: bool = True
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    payload_preview: dict[str, Any] = Field(default_factory=dict)


_STEP_TYPE_MAP: dict[str, tuple[int, str]] = {
    "warmup": (1, "warmup"),
    "cooldown": (2, "cooldown"),
    "interval": (3, "interval"),
    "recovery": (4, "recovery"),
    "rest": (5, "rest"),
    "repeat": (6, "repeat"),
}


def _build_target_dto(target: WorkoutStepTarget) -> dict[str, Any]:
    if target.type == "pace":
        return {
            "targetType": {
                "workoutTargetTypeId": 6,
                "workoutTargetTypeKey": "pace.zone",
            },
            "targetValueOne": target.min_value,
            "targetValueTwo": target.max_value,
        }
    if target.type == "heart_rate_zone":
        return {
            "targetType": {
                "workoutTargetTypeId": 4,
                "workoutTargetTypeKey": "heart.rate.zone",
            },
            "zoneNumber": target.zone,
        }
    if target.type == "heart_rate_bpm":
        return {
            "targetType": {
                "workoutTargetTypeId": 4,
                "workoutTargetTypeKey": "heart.rate.zone",
            },
            "targetValueOne": target.min_value,
            "targetValueTwo": target.max_value,
        }
    return {
        "targetType": {
            "workoutTargetTypeId": 1,
            "workoutTargetTypeKey": "no.target",
        }
    }


def _build_step_dto(step: WorkoutStepInput, step_order: int) -> dict[str, Any]:
    step_type_id, step_type_key = _STEP_TYPE_MAP[step.step_type]

    if step.step_type == "repeat":
        nested = [
            _build_step_dto(child, idx + 1)
            for idx, child in enumerate(step.steps or [])
        ]
        return {
            "type": "RepeatGroupDTO",
            "stepOrder": step_order,
            "stepType": {
                "stepTypeId": step_type_id,
                "stepTypeKey": step_type_key,
            },
            "numberOfIterations": step.repeat_count,
            "smartRepeat": False,
            "workoutSteps": nested,
        }

    if step.distance_meters is not None:
        end_condition = {
            "conditionTypeId": 3,
            "conditionTypeKey": "distance",
        }
        end_condition_value: float | None = float(step.distance_meters)
    elif step.duration_seconds is not None:
        end_condition = {
            "conditionTypeId": 2,
            "conditionTypeKey": "time",
        }
        end_condition_value = float(step.duration_seconds)
    else:
        end_condition = {
            "conditionTypeId": 1,
            "conditionTypeKey": "lap.button",
        }
        end_condition_value = None

    dto: dict[str, Any] = {
        "type": "ExecutableStepDTO",
        "stepOrder": step_order,
        "stepType": {
            "stepTypeId": step_type_id,
            "stepTypeKey": step_type_key,
        },
        "endCondition": end_condition,
        "endConditionValue": end_condition_value,
        "description": step.description,
    }
    dto.update(_build_target_dto(step.target))
    return dto


def build_garmin_running_workout_payload(req: CreateWorkoutRequest) -> dict[str, Any]:
    """Convert a validated workout creation request into Garmin Connect JSON."""
    steps_dto = [
        _build_step_dto(step, idx + 1)
        for idx, step in enumerate(req.steps)
    ]
    return {
        "workoutName": req.name,
        "description": req.description or "",
        "sportType": {
            "sportTypeId": 1,
            "sportTypeKey": "running",
        },
        "workoutSegments": [
            {
                "segmentOrder": 1,
                "sportType": {
                    "sportTypeId": 1,
                    "sportTypeKey": "running",
                },
                "workoutSteps": steps_dto,
            }
        ],
    }
