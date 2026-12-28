# Changelog

All notable changes to `garmin-for-muse` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-28

Initial public showcase release of `garmin-for-muse`.

### Added

- **All-sports read API (8 endpoints)**:
  - `GET /health` (local status only, zero Garmin network calls).
  - `GET /v1/health/daily` (sleep confirmation, HRV, training readiness, resting HR, body battery, stress, and 7-day trend).
  - `GET /v1/activities/recent` (with `limit`, `start_date`, `end_date`, `since_id`, and optional `activity_type` filters).
  - `GET /v1/activities/{activity_id}` (summary, splits, HR zones, running dynamics, training load, and weather).
  - `GET /v1/training/status` (load balance, ACWR, VO2max for running and cycling).
  - `GET /v1/personal-records`.
  - `GET /v1/workouts/scheduled` (calendar lookup by year/month).
  - `GET /v1/workouts/library` (paginated library with optional `sport` filter).
- **Running-only guarded write API (5 endpoints)**:
  - `POST /v1/workouts` (draft creation without scheduling).
  - `POST /v1/workouts/create-and-schedule` (fail-closed conflict check, partial-failure caching as `502 schedule_failed_after_create`).
  - `DELETE /v1/workouts/schedule/{schedule_id}`.
  - `POST /v1/workouts/reschedule`.
  - `DELETE /v1/workouts/{workout_id}` (with fail-closed scheduled check unless `force=true`).
  - Strict Pydantic v2 validation: `sport="running"` guard returning `422 sport_not_supported` for other sports, `dry_run` mode across body/header/query/env, pace in `m/s`, HR zones `1..5`, HR bpm `30..250`, single end condition per step, repeat nesting `<= 3`, total steps `<= 50`, and `+180` day horizon.
- **VM Muse loopback-first defaults**:
  - Single-process `FastAPI` + `uvicorn` (`workers=1`) bound to `127.0.0.1:8421` (`GARMIN_ALLOW_LOOPBACK=true`).
  - Strict rejection of wildcard (`0.0.0.0`, `::`), public, and LAN addresses.
  - Optional secondary profile documented for private mesh deployments with fail-closed HTTPS (`GARMIN_TLS_CERT_FILE` / `GARMIN_TLS_KEY_FILE`).
- **Fail-closed security and resilience controls**:
  - Fail-closed Bearer authentication (`>= 32` characters required, constant-time comparison).
  - `GARMIN_READ_ONLY=true` default across code and packaging.
  - Atomic `0600` token store (`garmin_tokens.json`) with symlink rejection and inter-process single-flight refresh lock.
  - Persistent SQLite WAL storage for response caching, 24-hour idempotency keys, and circuit breaker state (`401`/`403`/`429` with `Retry-After` handling).
  - Redacted append-only JSONL audit log (`0600`, `O_NOFOLLOW`).
  - Optional dedicated loopback health probe (`GARMIN_LOOPBACK_HEALTH_ENABLED=false` by default, strict `GET`/`HEAD /health`, collision-checked port).
- **CLI utilities**: `garmin-for-muse`, `garmin-for-muse-auth` (`login`, `status`), and `garmin-for-muse-sync` (`morning`, `activities`).
- **Packaging and operations**: hardened `systemd` service unit, `logrotate` template, optional disabled-by-default sync timer examples, GitHub Actions CI workflow, and complete English documentation (`docs/vm-muse-setup.md`, `docs/api-contract.md`).
