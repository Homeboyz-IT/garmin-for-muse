# garmin-for-muse

Local-first HTTP/HTTPS bridge connecting **Muse** to **Garmin Connect** with fail-closed security, all-sports reads, and running-only guarded writes.

> **Unofficial API Disclaimer**: `garmin-for-muse` relies on the unofficial [`garminconnect`](https://pypi.org/project/garminconnect/) library (`garminconnect==0.3.22`, pinned without `garth`). It is **not** affiliated with, endorsed by, or supported by Garmin Ltd. Unofficial endpoints may change, break, or rate-limit accounts without notice.

> **Minimal Support Notice**: This repository is a public showcase released under the [MIT License](LICENSE) and provided **as-is** with no SLA or guaranteed support turnaround. See [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md) for details.

## Architecture Highlights

- **Single-process service**: `FastAPI` + `uvicorn` (`workers=1`) with pinned `garminconnect==0.3.22`.
- **VM Muse first**: defaults to local loopback (`GARMIN_HOST=127.0.0.1`, `GARMIN_PORT=8421`, `GARMIN_ALLOW_LOOPBACK=true`) with zero public exposure.
- **Strict bind policy**: refuses wildcard (`0.0.0.0`, `::`), public, and general LAN addresses. Optional private mesh deployments (e.g., RFC 6598 Shared Address Space `/10` CGNAT or `fd7a:115c:a1e0::/48`) are supported with fail-closed HTTPS (`GARMIN_TLS_CERT_FILE` and `GARMIN_TLS_KEY_FILE`).
- **Fail-closed Bearer auth**: every route (including `/health`) requires `Authorization: Bearer <GARMIN_API_KEY>` with a key of at least 32 characters.
- **Read-only by default**: `GARMIN_READ_ONLY=true` in code and packaging; mutations require explicit enablement or `dry_run`.
- **Optional loopback health probe**: disabled by default (`GARMIN_LOOPBACK_HEALTH_ENABLED=false`). When enabled, serves strictly `GET`/`HEAD /health` with minimal non-sensitive JSON and zero Garmin calls.
- **Hardened token store**: atomic `0600` writes for `garmin_tokens.json`, symlink rejection, and inter-process single-flight refresh lock.
- **Persistent SQLite WAL storage**: response caching, 24-hour idempotency keys, and a persistent circuit breaker honoring `401`/`403`/`429` and `Retry-After`.
- **Redacted audit log**: append-only JSONL (`0600`, `O_NOFOLLOW`) with automatic secret redaction.

## v0.1 Capability Matrix

### Reads (All Sports — 8 Endpoints)

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/health` | Local health, SQLite, circuit breaker, and token validity check (zero Garmin calls). |
| `GET` | `/v1/health/daily` | Daily sleep confirmation, HRV, real training readiness with factors, steps and goal, heart rate and stress summaries with intraday sparklines, body battery, and 7-day trend. |
| `GET` | `/v1/activities/recent` | Recent activities across all sports with optional `activity_type`, `since_id`, and date filters. |
| `GET` | `/v1/activities/{activity_id}` | Detailed activity summary, splits, HR zones, running dynamics, training load, and weather. |
| `GET` | `/v1/training/status` | Training status, acute/chronic load, ACWR, load balance, and running/cycling VO2max. |
| `GET` | `/v1/personal-records` | Personal records across all recorded disciplines. |
| `GET` | `/v1/workouts/scheduled` | Scheduled workouts calendar for a given year and month. |
| `GET` | `/v1/workouts/library` | Paginated workout library with optional `sport` filter. |

### Writes (Running Only — 5 Endpoints)

All write endpoints require `sport: "running"` (other sports return `422 sport_not_supported`) and return `403 read_only_mode` when `GARMIN_READ_ONLY=true` unless `dry_run` is active.

| Method | Endpoint | Description |
| --- | --- | --- |
| `POST` | `/v1/workouts` | Create a structured running workout draft in the library without scheduling. |
| `POST` | `/v1/workouts/create-and-schedule` | Create and schedule a running workout with fail-closed conflict checking. |
| `DELETE` | `/v1/workouts/schedule/{schedule_id}` | Unschedule a workout from the calendar. |
| `POST` | `/v1/workouts/reschedule` | Move a scheduled workout to another date with conflict checking. |
| `DELETE` | `/v1/workouts/{workout_id}` | Delete a workout (checks if still scheduled unless `force=true`). |

## Quickstart

Requires Python `>= 3.12`.

```bash
# 1. Create a virtual environment and install
python3.12 -m venv .venv
source .venv/bin/activate
pip install .

# 2. Configure environment variables
cp .env.example .env
# Generate a strong API key (>= 32 chars) and set GARMIN_API_KEY in .env
openssl rand -hex 32

# 3. Bootstrap Garmin Connect OAuth tokens interactively (MFA supported; password is never stored)
garmin-for-muse-auth login
garmin-for-muse-auth status

# 4. Start the local bridge (127.0.0.1:8421, read-only by default)
garmin-for-muse
```

Verify the running service:

```bash
curl -sS -H "Authorization: Bearer $GARMIN_API_KEY" http://127.0.0.1:8421/health
```

For production hardening on a Muse VM with `systemd`, `logrotate`, and an optional private mesh profile, follow [docs/vm-muse-setup.md](docs/vm-muse-setup.md).

## Documentation

- [VM Muse Setup & Operations Guide](docs/vm-muse-setup.md)
- [API v1 Contract](docs/api-contract.md)
- [Security Policy](SECURITY.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)
- [MIT License](LICENSE)

## Development and Testing

All tests are **100% offline and mocked** — no Garmin Connect account or outbound network access is required.

```bash
pip install -e ".[dev]"
ruff check src tests
pytest -v
```
