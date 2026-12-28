"""CLI commands invoked by systemd timers for sober background synchronization."""

from __future__ import annotations

import argparse
import sys

from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import GarminAdapter, GarminAdapterError
from garmin_for_muse.service import GarminForMuseService
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore


def run_morning_sync(
    *,
    service: GarminForMuseService,
    storage: SQLiteStorage,
    circuit_breaker: CircuitBreaker,
    audit: AuditLogger,
) -> int:
    """Refresh today's daily health until sleep is confirmed, then exit cleanly."""
    today_str = service.today_local().isoformat()
    confirmed_key = f"morning_confirmed:{today_str}"

    if storage.sync_state_get(confirmed_key):
        audit.write(
            event="sync_morning_skipped",
            details={"date": today_str, "reason": "already_confirmed"},
        )
        return 0

    try:
        circuit_breaker.check_allowed()
    except CircuitBreakerOpenError as exc:
        audit.write(
            event="sync_morning_skipped",
            details={"date": today_str, "reason": "circuit_breaker_open", "state": exc.state},
        )
        return 0

    try:
        result = service.get_daily_health(date_str=today_str, force_refresh=True)
        audit.write(
            event="sync_morning_completed",
            details={"date": today_str, "sleep_confirmed": result.sleep_confirmed},
        )
        return 0
    except GarminAdapterError as exc:
        audit.write(
            event="sync_morning_error",
            status_code=exc.status_code,
            details={"date": today_str, "error": exc.error},
        )
        return 0


def run_activities_sync(
    *,
    service: GarminForMuseService,
    storage: SQLiteStorage,
    circuit_breaker: CircuitBreaker,
    audit: AuditLogger,
    limit: int = 20,
) -> int:
    """Poll recent activities since last_activity_id while respecting circuit breaker."""
    try:
        circuit_breaker.check_allowed()
    except CircuitBreakerOpenError as exc:
        audit.write(
            event="sync_activities_skipped",
            details={"reason": "circuit_breaker_open", "state": exc.state},
        )
        return 0

    last_id_raw = storage.sync_state_get("last_activity_id")
    since_id = int(last_id_raw) if isinstance(last_id_raw, int) else None

    try:
        recent = service.get_recent_activities(limit=limit, since_id=since_id)
        if recent.activities:
            newest_id = max(a.activity_id for a in recent.activities)
            if since_id is None or newest_id > since_id:
                storage.sync_state_set("last_activity_id", newest_id)
        audit.write(
            event="sync_activities_completed",
            details={
                "fetched_count": recent.count,
                "previous_last_activity_id": since_id,
                "new_last_activity_id": storage.sync_state_get("last_activity_id"),
            },
        )
        return 0
    except GarminAdapterError as exc:
        audit.write(
            event="sync_activities_error",
            status_code=exc.status_code,
            details={"error": exc.error},
        )
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="garmin-for-muse-sync",
        description="Background sync CLI invoked by systemd timers.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("morning", help="Sync today's daily health until sleep is confirmed.")
    sub.add_parser("activities", help="Sync recent activities since last seen ID.")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    assert settings.token_path is not None
    assert settings.cache_db_path is not None
    assert settings.audit_log_path is not None

    storage = SQLiteStorage(settings.cache_db_path)
    try:
        breaker = CircuitBreaker(storage)
        token_store = AtomicTokenStore(settings.token_path)
        audit = AuditLogger(settings.audit_log_path)
        adapter = GarminAdapter(
            token_store=token_store,
            circuit_breaker=breaker,
            max_concurrency=settings.max_concurrency,
        )
        service = GarminForMuseService(settings=settings, storage=storage, adapter=adapter)

        if args.command == "morning":
            sys.exit(
                run_morning_sync(
                    service=service,
                    storage=storage,
                    circuit_breaker=breaker,
                    audit=audit,
                )
            )
        if args.command == "activities":
            sys.exit(
                run_activities_sync(
                    service=service,
                    storage=storage,
                    circuit_breaker=breaker,
                    audit=audit,
                )
            )
    finally:
        storage.close()


if __name__ == "__main__":
    main()
