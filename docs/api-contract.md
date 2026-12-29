# `garmin-for-muse` API v1 Contract

This document defines the HTTP/HTTPS API v1 contract exposed by `garmin-for-muse` (v0.1.0).

## General Principles

- **Default base URL (VM Muse local loopback)**: `http://127.0.0.1:8421` (`GARMIN_ALLOW_LOOPBACK=true`). Binding to `0.0.0.0`, `::`, public IPs, or general LAN addresses is rejected at startup.
- **Optional HTTPS / private mesh**: when exposing the bridge over a private mesh interface (for example within the RFC 6598 Shared Address Space `/10` CGNAT range or `fd7a:115c:a1e0::/48`), set `GARMIN_ALLOW_LOOPBACK=false` and enable fail-closed TLS via `GARMIN_TLS_CERT_FILE` and `GARMIN_TLS_KEY_FILE`.
- **Fail-closed authentication**: every route (including `/health`) requires `Authorization: Bearer <GARMIN_API_KEY>`. If the server key is missing or shorter than 32 characters, the service responds with `503 service_misconfigured`. If the header is missing or invalid, the service responds with `401 unauthorized`.
- **Read-only by default**: `GARMIN_READ_ONLY=true`. Every real write request is rejected with `403 read_only_mode`, unless `dry_run` mode is active (via JSON body `"dry_run": true`, header `X-Dry-Run: true`, query parameter `?dry_run=true`, or `GARMIN_DRY_RUN=true`).
- **Normalized JSON error format**:

```json
{
  "error": "stable_error_code",
  "message": "Human-readable error description.",
  "details": {},
  "request_id": "uuid"
}
```

## HTTP Headers

| Header | Direction | Purpose |
| --- | --- | --- |
| `Authorization` | Request | Required `Bearer <GARMIN_API_KEY>` on all API routes. |
| `Idempotency-Key` | Request | Required on `POST /v1/workouts`, `POST /v1/workouts/create-and-schedule`, and `POST /v1/workouts/reschedule` (outside `dry_run`). Trimmed with `strip()`, limited to **8–128 ASCII characters** `[A-Za-z0-9._:-]` (malformed keys are rejected with `400 invalid_idempotency_key`, including in `dry_run`). Honored if provided on other write routes. TTL: 24 hours (`in_progress` reservation TTL: 5 minutes, serialized by a local write lock). |
| `X-Dry-Run` | Request | Set to `true` to simulate a write without sending any mutation call to Garmin Connect. |
| `X-Request-Id` | Request / Response | Correlation identifier propagated from the request or generated automatically. |
| `X-Idempotency-Replayed` | Response | Set to `true` when the response is served from the idempotency cache (zero Garmin calls). |

## Read Endpoints (All Sports — 8 Endpoints)

All read endpoints support **all sports** recorded in Garmin Connect.

### `GET /health`

Reports local service status, SQLite availability, circuit breaker state, and local validity of the stored token file. **Zero outbound Garmin network calls.**

### Optional Loopback Health Listener

In addition to the main authenticated API, an optional dedicated loopback-only plain-HTTP health listener can be enabled in the same process (`GARMIN_LOOPBACK_HEALTH_ENABLED=true`). It is **disabled by default** (`GARMIN_LOOPBACK_HEALTH_ENABLED=false`).

- **Port collision check (fail-closed)**: when the main API already binds `127.0.0.1:8421` (the VM Muse default), you must configure a **distinct port** for the health listener (for example `GARMIN_LOOPBACK_HEALTH_PORT=8422`). Colliding host/port combinations fail startup cleanly.
- **Allowed methods and path**: strictly `GET /health` and `HEAD /health` on `127.0.0.1` or `::1`.
- **No API routes exposed**: any other path (`/v1/*`, `/`, `/health/`, `/healthz`, etc.) returns `404` JSON (`not_found`); any other method on `/health` returns `405` JSON (`method_not_allowed`, header `Allow: GET, HEAD`).
- **Zero Garmin calls and minimal non-sensitive response**:

```json
{
  "status": "ok",
  "version": "0.1.0",
  "read_only": true,
  "storage_ok": true
}
```

- **Effective read-only mode**: `read_only` reflects the effective `GARMIN_READ_ONLY` value at process startup, matching `GET /health` on the main API (including on `503` responses and in `audit.jsonl`).
- **Status codes**: `200` when SQLite and the local API key are healthy (`"status": "ok"` when the circuit breaker is `CLOSED`, `"degraded"` when open); `503` on local SQLite failure or missing/short API key.
- **Audit**: `loopback_health_check` and `loopback_health_rejected` events are recorded in `audit.jsonl` with no secrets or session data.
- **Main API unchanged**: the primary API continues requiring a valid Bearer token on all routes, including `/health`.

### `GET /v1/health/daily`

Query parameters:
- `date` (optional, `YYYY-MM-DD`, default: today in `GARMIN_TIMEZONE`)
- `refresh` (optional, boolean, default: `false`)

Returns: `date`, `cached`, `sleep_confirmed`, `sleep`, `hrv`, `training_readiness`, `resting_hr`, `heart_rate`, `steps`, `body_battery`, `stress`, `trend_7d`.
- **Backward compatibility**: `resting_hr` remains at top level and mirrors the same precedence as `heart_rate.resting` (`WELLNESS_RESTING_HEART_RATE` -> `rhr.restingHeartRate` -> `summary.restingHeartRate` -> `heart_rates.restingHeartRate`, bounded `1..260` bpm).
- **Daily steps (`steps`)**: `total`, `goal`, `goal_percent` (computed only when `total >= 0` and `goal > 0`, rounded to 1 decimal place), and `distance_meters`.
- **Real training readiness (`training_readiness`)**: fetches `get_training_readiness(date)` first and selects the latest scored entry by timestamp (`timestamp`, fallback `timestampLocal`, tie-breaking by earliest index). Falls back to `get_morning_training_readiness(date)` only when the real readiness payload contains no usable values. Includes `score`, `level`, `recovery_time_hours`, `sleep_score`, `acute_load`, `hrv_weekly_average`, `feedback_short`, `feedback_long`, `input_context`, `timestamp`, `valid_sleep`, and all 6 `factors` (`sleep_score`, `recovery_time`, `hrv`, `acute_load`, `sleep_history`, `stress_history`), each with `{percent, feedback}`.
- **Intraday sparklines (`stress.intraday_series` and `heart_rate.intraday_series`)**: list of `{timestamp, value}` points in UTC ISO-8601 format.
  - Sentinel and out-of-range filtering: stress keeps integer values in `[0, 100]` (filtering Garmin `-1`/`-2`/`null`); heart rate keeps integer values in `[1, 260]` bpm (filtering `0`, negatives, and spikes).
  - Deduplicates identical timestamps (keeping the latest value), sorts ascending, and supports Garmin descriptor lists (`stressValueDescriptorsDTOList`, `heartRateValueDescriptors`) as well as dict items.
  - Downsampling: preserves raw points when count `<= 48`; otherwise buckets into fixed 30-minute UTC intervals (and merges contiguous non-empty buckets if more than 48 remain), returning at most **48 points**. Empty buckets are skipped without interpolation or zero-filling.
  - Heart rate summary fields (`min`, `max`, `avg`, `latest`) are computed from the valid filtered values (`min`/`max` prefer upstream summary values when bounded and valid).
- **Graceful empty/null guarantees**: missing Garmin payloads or invalid sentinels always return `null` (or `[]` for series) — never fabricated values.
- `sleep_confirmed` is `true` only when `confirmation_type` is not `null`, `""`, or `"UNCONFIRMED"`, `duration_seconds > 0`, and `score > 0`.
- Missing nights in `trend_7d` return `null` (never fabricated values).
- SQLite cache: **30 days** for past dates, **2 hours** for today.

Example response excerpt:

```json
{
  "date": "2026-12-29",
  "cached": false,
  "sleep_confirmed": true,
  "resting_hr": 46,
  "steps": {
    "total": 9120,
    "goal": 10000,
    "goal_percent": 91.2,
    "distance_meters": 7250.4
  },
  "heart_rate": {
    "resting": 46,
    "min": 44,
    "max": 162,
    "avg": 61,
    "latest": 58,
    "intraday_series": [
      {"timestamp": "2026-12-29T00:28:00+00:00", "value": 48},
      {"timestamp": "2026-12-29T00:58:00+00:00", "value": 50}
    ]
  },
  "stress": {
    "avg": 26,
    "max": 70,
    "qualifier": "CALM",
    "intraday_series": [
      {"timestamp": "2026-12-29T00:28:00+00:00", "value": 18},
      {"timestamp": "2026-12-29T00:58:00+00:00", "value": 21}
    ]
  },
  "training_readiness": {
    "score": 81,
    "level": "HIGH",
    "recovery_time_hours": 1.5,
    "sleep_score": 85,
    "acute_load": 495.0,
    "hrv_weekly_average": 63.0,
    "feedback_short": "READY",
    "feedback_long": "Strong readiness for training.",
    "input_context": "AFTER_WAKEUP_RESET",
    "timestamp": "2026-12-29T10:00:00Z",
    "valid_sleep": true,
    "factors": {
      "sleep_score": {"percent": 85, "feedback": "GOOD"},
      "recovery_time": {"percent": 88, "feedback": "VERY_GOOD"},
      "hrv": {"percent": 92, "feedback": "VERY_GOOD"},
      "acute_load": {"percent": 74, "feedback": "GOOD"},
      "sleep_history": {"percent": 79, "feedback": "GOOD"},
      "stress_history": {"percent": 80, "feedback": "GOOD"}
    }
  }
}
```

### `GET /v1/activities/recent`

Query parameters:
- `limit` (`1..100`, default: `20`)
- `start_date` (`YYYY-MM-DD`, optional)
- `end_date` (`YYYY-MM-DD`, optional)
- `since_id` (integer `> 0`, optional): returns only activities strictly newer than `since_id`.
- `activity_type` (string, optional): filter results to a specific sport/activity type; omit to retrieve all sports.

### `GET /v1/activities/{activity_id}`

Returns detailed data across any sport: `summary`, `splits`, `hr_zones`, `running_dynamics`, `training_load`, `weather`. SQLite cache: **30 days**.

### `GET /v1/training/status`

Query parameter: `date` (`YYYY-MM-DD`, optional). Returns `training_status`, `training_status_phrase`, `acute_load`, `chronic_load`, `acwr`, `load_balance`, `vo2max_running`, `vo2max_cycling`. SQLite cache: **6 hours**.

### `GET /v1/personal-records`

Returns all personal records (`records`) across all recorded sports. SQLite cache: **24 hours**.

### `GET /v1/workouts/scheduled`

Query parameters: `year` (`2000..2100`, optional) and `month` (`1..12`, optional). Defaults to the current local month in `GARMIN_TIMEZONE`.

### `GET /v1/workouts/library`

Query parameters: `start` (`>= 0`, default: `0`), `limit` (`1..100`, default: `50`), `sport` (optional filter; omit to list all sports). Values of `limit` outside `[1, 100]` return `422`.

## Write Endpoints (Running Only — 5 Endpoints)

In v0.1, all write endpoints are restricted to **`sport: "running"`**. Any other sport returns `422 sport_not_supported`.

### `POST /v1/workouts`

Creates a draft workout in the Garmin Connect library **without scheduling** (no calendar read and no `schedule_workout` call).

Required header (outside `dry_run`): `Idempotency-Key`.

JSON request body (`scheduled_date` and any unknown fields are rejected with `422`):

```json
{
  "name": "Threshold 3x10 min",
  "sport": "running",
  "description": "Structured threshold session",
  "dry_run": false,
  "steps": [
    {
      "step_type": "warmup",
      "duration_seconds": 900,
      "target": {"type": "heart_rate_zone", "zone": 2}
    },
    {
      "step_type": "repeat",
      "repeat_count": 3,
      "steps": [
        {
          "step_type": "interval",
          "duration_seconds": 600,
          "target": {"type": "pace", "min_value": 3.8, "max_value": 4.1}
        },
        {
          "step_type": "recovery",
          "duration_seconds": 180,
          "target": {"type": "no_target"}
        }
      ]
    },
    {
      "step_type": "cooldown",
      "duration_seconds": 600,
      "target": {"type": "no_target"}
    }
  ]
}
```

Behavior and guards:
1. Same payload validation as `POST /v1/workouts/create-and-schedule`: `sport` must be `"running"` (`422 sport_not_supported`), non-empty trimmed `name`, strict targets and units, exactly one end condition per non-`repeat` step, repeat nesting depth `<= 3`, and total steps `<= 50`.
2. No horizon check and no calendar conflict check.
3. `dry_run` mode (body, `X-Dry-Run: true`, `?dry_run=true`, or `GARMIN_DRY_RUN=true`): allowed even when `GARMIN_READ_ONLY=true`, validates `Idempotency-Key` if supplied, performs **zero Garmin calls**, and returns `200` with `action: "create_workout"` and `payload_preview`.
4. Outside `dry_run`, blocked with `403 read_only_mode` when `GARMIN_READ_ONLY=true`.
5. Nominal response: `201` with `workout_id`, `name`, `sport`, and `replayed` (`false` on initial creation). Idempotent replays return `201` with `replayed: true` and `X-Idempotency-Replayed: true`; payload conflicts or active `in_progress` reservations return `409`.
6. Audit log records `workout_id`, `replayed`, `error`, and `dry_run` (never workout names or free-form descriptions).

### `POST /v1/workouts/create-and-schedule`

Required header (outside `dry_run`): `Idempotency-Key`.

JSON request body:

```json
{
  "name": "Threshold 3x10 min",
  "sport": "running",
  "scheduled_date": "2027-01-15",
  "description": "Structured threshold session",
  "dry_run": false,
  "steps": [
    {
      "step_type": "warmup",
      "duration_seconds": 900,
      "target": {"type": "heart_rate_zone", "zone": 2}
    },
    {
      "step_type": "repeat",
      "repeat_count": 3,
      "steps": [
        {
          "step_type": "interval",
          "duration_seconds": 600,
          "target": {"type": "pace", "min_value": 3.8, "max_value": 4.1}
        },
        {
          "step_type": "recovery",
          "duration_seconds": 180,
          "target": {"type": "no_target"}
        }
      ]
    },
    {
      "step_type": "cooldown",
      "duration_seconds": 600,
      "target": {"type": "no_target"}
    }
  ]
}
```

Validation rules and guards:
1. `sport` must equal `"running"` (otherwise `422 sport_not_supported`).
2. `name` is trimmed (`strip()`) and cannot be empty or whitespace-only (`422`).
3. `scheduled_date` must fall between `today` and `today + 180 days` (otherwise `422 date_out_of_horizon`).
4. **Strict targets and units**:
   - `no_target`: forbids `min_value`, `max_value`, and `zone`.
   - `heart_rate_zone`: requires `zone` (`1..5`); forbids `min_value` and `max_value`.
   - `pace`: strictly in **m/s** (`0.5` to `12.0 m/s`), finite values, `min_value <= max_value`, forbids `zone`. Conversion examples: `6:00/km ≈ 2.78 m/s`, `5:00/km ≈ 3.33 m/s`, `4:00/km ≈ 4.17 m/s`, `3:30/km ≈ 4.76 m/s`.
   - `heart_rate_bpm`: **`30` to `250` bpm**, finite values, `min_value <= max_value`, forbids `zone`.
5. **End conditions and step structure**:
   - Each non-`repeat` step must define **exactly one** end condition among `duration_seconds` (`1..86400`), `distance_meters` (`> 0` and `<= 300000`, finite), or `lap_button: true`, and forbids `repeat_count` and nested `steps`.
   - Each `repeat` step requires `repeat_count` (`1..100`) and non-empty `steps`, and forbids `duration_seconds`, `distance_meters`, `lap_button: true`, and any target other than `no_target`.
   - Maximum `repeat` nesting depth: **3**. Maximum total steps per workout: **50**.
6. **Fail-closed conflict check**: reads the target month's calendar before writing. If the calendar read fails, returns `502`/`503 calendar_check_failed` and writes nothing.
7. If the target date already has a scheduled workout, returns `409 schedule_conflict`.
8. Nominal response: `201` with `workout_id`, `schedule_id`, and `replayed`. If `schedule_workout` omits `schedule_id`, the service performs a targeted re-read of the target month before caching the idempotent response (without failing the `201` if that secondary read fails).
9. **Explicit partial failure**: if workout creation succeeds but scheduling fails, the endpoint returns `502 schedule_failed_after_create` including the created `workout_id` (with `upstream_error` sanitized via `redact_secrets()`), and **caches this response under `Idempotency-Key`** to prevent duplicate workouts on retry.

### `DELETE /v1/workouts/schedule/{schedule_id}`

Unschedules a workout from the calendar (`schedule_id > 0`, otherwise `422`). Supports `?dry_run=true` and `X-Dry-Run: true`.

### `POST /v1/workouts/reschedule`

Required header (outside `dry_run`): `Idempotency-Key`.

JSON request body: `{"schedule_id": 12345, "target_date": "2027-01-20", "workout_id": 67890, "dry_run": false}`.
Applies the same guards: `+180` day horizon, fail-closed calendar read, `409 schedule_conflict` check (ignoring `schedule_id` itself), and idempotency.

### `DELETE /v1/workouts/{workout_id}`

Parameters: `workout_id > 0` (otherwise `422`), `force` (default: `false`), `dry_run` (default: `false`).
Without `force=true`, performs a fail-closed check confirming the workout is not scheduled between today and `+180` days; if still scheduled, returns `409 workout_still_scheduled` with the list of `schedule_ids`.

## Audit Logging (`audit.jsonl`)

Every HTTP request (including unhandled `500` errors via `try/finally`) appends one JSONL entry to `audit.jsonl` (`0600`, `O_NOFOLLOW`) containing:
- The effective `dry_run` boolean aggregated across all active sources (JSON body, `?dry_run=true`, `X-Dry-Run`, `GARMIN_DRY_RUN`).
- Non-sensitive business identifiers (`workout_id`, `schedule_id`, `target_date`, `force`, `replayed`, `error`) — never workout names, free-form descriptions, or secrets.
- Automatic secret and token redaction via `redact_secrets()` (including in HTTP error responses and `502 schedule_failed_after_create`).

## HTTP Status Codes

| Code | Meaning |
| --- | --- |
| `200` | Successful read, validated `dry_run`, unschedule, reschedule, or delete. |
| `201` | Workout created in library (`POST /v1/workouts`) or created and scheduled (`POST /v1/workouts/create-and-schedule`). |
| `400` | `missing_idempotency_key` or `invalid_idempotency_key`. |
| `401` | `unauthorized` (missing or invalid Bearer token). |
| `403` | `read_only_mode` (`GARMIN_READ_ONLY=true`). |
| `404` | `not_found` upstream or on disabled/unknown route. |
| `405` | `method_not_allowed` (for example non-`GET`/`HEAD` on the loopback health listener). |
| `409` | `schedule_conflict`, `idempotency_key_conflict`, `idempotency_key_in_progress`, or `workout_still_scheduled`. |
| `422` | Pydantic validation error, `sport_not_supported`, or `date_out_of_horizon`. |
| `429` | `garmin_rate_limited` (circuit breaker `OPEN_RATE_LIMITED` or upstream `429`/`427`). |
| `502` | `garmin_upstream_error`, `calendar_check_failed`, or `schedule_failed_after_create`. |
| `503` | `service_misconfigured` or `garmin_auth_required` (`OPEN_AUTH_REQUIRED`). |

## SQLite Cache TTLs and Circuit Breaker

- **Past daily health (`date < today`)**: 30 days.
- **Today's daily health (`date == today`)**: 2 hours.
- **Activity details**: 30 days.
- **Training status**: 6 hours.
- **Personal records**: 24 hours.
- **Idempotency keys**: 24 hours.
- **Persistent circuit breaker (SQLite)**:
  - `OPEN_AUTH_REQUIRED` (HTTP `401` after single-flight refresh fails): **never** auto-closes; requires running `garmin-for-muse-auth login`.
  - `OPEN_FORBIDDEN` (HTTP `403`): persistent exponential backoff (base 15 min, cap 6 h) or `Retry-After` if longer.
  - `OPEN_RATE_LIMITED` (HTTP `429`/`427`): honors `Retry-After` (integer seconds or HTTP-date RFC 7231), otherwise exponential backoff (base 5 min, cap 4 h).

## Future Roadmap

The v1 schemas and routers leave room for future extensions without breaking the v0.1 contract:
- Multi-sport workout writes (`POST /v1/workouts/*` for strength, cycling, and swimming) via the `sport` discriminator.
- `POST /v1/body/weight` (weight and body composition entries).
- `POST /v1/activities/manual` (manual activity logging).
