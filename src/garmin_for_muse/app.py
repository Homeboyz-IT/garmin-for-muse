"""FastAPI application factory with fail-closed Bearer auth and redacted audit logging."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from fastapi import APIRouter, FastAPI, Header, Path, Query, Request
from fastapi.responses import JSONResponse

from garmin_for_muse import __version__
from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import CircuitBreaker
from garmin_for_muse.config import Settings
from garmin_for_muse.garmin_adapter import GarminAdapter, GarminAdapterError
from garmin_for_muse.loopback_health import LoopbackHealthServer, build_loopback_health_snapshot
from garmin_for_muse.models import (
    ActivityDetailResponse,
    CreateAndScheduleWorkoutRequest,
    CreateWorkoutRequest,
    DailyHealthResponse,
    HealthCheckResponse,
    PersonalRecordsResponse,
    RecentActivitiesResponse,
    RescheduleWorkoutRequest,
    ScheduledWorkoutsResponse,
    TrainingStatusResponse,
    WorkoutLibraryResponse,
)
from garmin_for_muse.security import redact_secrets, verify_bearer_token
from garmin_for_muse.service import GarminForMuseService, ServiceError
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore

T = TypeVar("T")


def _parse_dry_run_header(value: str | None) -> bool:
    if not value:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def create_app(
    settings: Settings,
    *,
    storage: SQLiteStorage | None = None,
    adapter: GarminAdapter | None = None,
    audit_logger: AuditLogger | None = None,
    token_store: AtomicTokenStore | None = None,
    circuit_breaker: CircuitBreaker | None = None,
) -> FastAPI:
    """Create the configured FastAPI application."""
    assert settings.token_path is not None
    assert settings.cache_db_path is not None
    assert settings.audit_log_path is not None

    owns_storage = storage is None
    db = storage or SQLiteStorage(settings.cache_db_path)
    t_store = token_store or AtomicTokenStore(settings.token_path)
    breaker = circuit_breaker or CircuitBreaker(db)
    audit = audit_logger or AuditLogger(settings.audit_log_path)
    garmin_adapter = adapter or GarminAdapter(
        token_store=t_store,
        circuit_breaker=breaker,
        max_concurrency=settings.max_concurrency,
    )
    service = GarminForMuseService(settings=settings, storage=db, adapter=garmin_adapter)
    executor = ThreadPoolExecutor(
        max_workers=settings.max_concurrency,
        thread_name_prefix="garmin-worker",
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        loopback_server: LoopbackHealthServer | None = None
        if settings.loopback_health_enabled:
            assert settings.loopback_health_port is not None
            loopback_server = LoopbackHealthServer(
                host=settings.loopback_health_host,
                port=settings.loopback_health_port,
                health_provider=lambda: build_loopback_health_snapshot(settings, db, breaker),
                read_only=settings.read_only,
                read_only_provider=lambda: bool(settings.read_only),
                audit_logger=audit,
            )
            loopback_server.start()
        _app.state.loopback_health_server = loopback_server
        try:
            yield
        finally:
            if loopback_server is not None:
                loopback_server.stop()
            executor.shutdown(wait=False)
            if owns_storage:
                db.close()

    app = FastAPI(
        title="garmin-for-muse",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.storage = db
    app.state.token_store = t_store
    app.state.circuit_breaker = breaker
    app.state.audit = audit
    app.state.service = service

    async def run_blocking(fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(executor, fn)

    @app.middleware("http")
    async def auth_and_audit_middleware(request: Request, call_next: Callable[..., Any]) -> Any:
        request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        request.state.request_id = request_id
        header_dry_run = _parse_dry_run_header(request.headers.get("X-Dry-Run"))
        query_dry_run = _parse_dry_run_header(request.query_params.get("dry_run"))
        request.state.effective_dry_run = header_dry_run or query_dry_run or settings.dry_run
        request.state.audit_meta = {}

        expected_key = settings.resolve_api_key()
        if not expected_key or len(expected_key) < settings.min_api_key_length:
            audit.write(
                event="auth_misconfigured",
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                status_code=503,
                dry_run=request.state.effective_dry_run,
                read_only=settings.read_only,
                details={"reason": "api_key_not_configured"},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "service_misconfigured",
                    "message": "API key is not properly configured.",
                    "details": {},
                    "request_id": request_id,
                },
                headers={"X-Request-Id": request_id},
            )

        auth_header = request.headers.get("Authorization")
        if not verify_bearer_token(auth_header, expected_key):
            audit.write(
                event="auth_rejected",
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                status_code=401,
                dry_run=request.state.effective_dry_run,
                read_only=settings.read_only,
                details={"reason": "invalid_or_missing_bearer_token"},
            )
            return JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Valid Bearer token required.",
                    "details": {},
                    "request_id": request_id,
                },
                headers={"X-Request-Id": request_id},
            )

        status_code = 500
        event = "write_request" if request.method in ("POST", "PUT", "PATCH", "DELETE") else "http_request"
        try:
            response = await call_next(request)
            response.headers["X-Request-Id"] = request_id
            status_code = response.status_code
            if event == "http_request" and status_code >= 400:
                event = "http_error"
            return response
        except Exception as exc:
            event = "unhandled_error"
            status_code = 500
            audit_meta = getattr(request.state, "audit_meta", None)
            if not isinstance(audit_meta, dict):
                audit_meta = {}
                request.state.audit_meta = audit_meta
            audit_meta["error"] = type(exc).__name__
            raise
        finally:
            details: dict[str, Any] = {"query": dict(request.query_params)}
            audit_meta = getattr(request.state, "audit_meta", None)
            if isinstance(audit_meta, dict):
                for key, value in audit_meta.items():
                    if value is not None:
                        details[key] = value
            if status_code == 422 and "error" not in details:
                details["error"] = "validation_error"
            audit.write(
                event=event,
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                status_code=status_code,
                dry_run=bool(getattr(request.state, "effective_dry_run", False)),
                read_only=settings.read_only,
                details=details,
            )

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, exc: ServiceError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        audit_meta = getattr(request.state, "audit_meta", None)
        if not isinstance(audit_meta, dict):
            audit_meta = {}
            request.state.audit_meta = audit_meta
        audit_meta["error"] = exc.error
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.error,
                "message": redact_secrets(exc.message),
                "details": redact_secrets(exc.details),
                "request_id": request_id,
            },
        )

    @app.exception_handler(GarminAdapterError)
    async def handle_garmin_error(request: Request, exc: GarminAdapterError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        audit_meta = getattr(request.state, "audit_meta", None)
        if not isinstance(audit_meta, dict):
            audit_meta = {}
            request.state.audit_meta = audit_meta
        audit_meta["error"] = exc.error
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.error,
                "message": redact_secrets(exc.message),
                "details": redact_secrets(exc.details),
                "request_id": request_id,
            },
        )

    # --- Health route (zero Garmin calls) ---

    @app.get("/health", response_model=HealthCheckResponse)
    async def health_check() -> HealthCheckResponse:
        storage_ok = db.health_check()
        breaker_snap = breaker.snapshot()
        session_snap = t_store.inspect_local_status()
        status = "ok" if (storage_ok and breaker_snap["state"] == "CLOSED") else "degraded"
        return HealthCheckResponse(
            status=status,
            version=__version__,
            read_only=settings.read_only,
            dry_run=settings.dry_run,
            storage_ok=storage_ok,
            circuit_breaker=breaker_snap,
            session=session_snap,
        )

    # --- Read routes ---

    reads = APIRouter(prefix="/v1", tags=["reads"])

    @reads.get("/health/daily", response_model=DailyHealthResponse)
    async def get_daily_health(
        date: str | None = Query(default=None, description="Target date YYYY-MM-DD"),
        refresh: bool = Query(default=False),
    ) -> DailyHealthResponse:
        return await run_blocking(lambda: service.get_daily_health(date, force_refresh=refresh))

    @reads.get("/activities/recent", response_model=RecentActivitiesResponse)
    async def get_recent_activities(
        limit: int = Query(default=20, ge=1, le=100),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        since_id: int | None = Query(default=None, gt=0),
        activity_type: str | None = Query(default=None),
    ) -> RecentActivitiesResponse:
        return await run_blocking(
            lambda: service.get_recent_activities(
                limit=limit,
                start_date=start_date,
                end_date=end_date,
                since_id=since_id,
                activity_type=activity_type,
            )
        )

    @reads.get("/activities/{activity_id}", response_model=ActivityDetailResponse)
    async def get_activity_detail(activity_id: int) -> ActivityDetailResponse:
        return await run_blocking(lambda: service.get_activity_detail(activity_id))

    @reads.get("/training/status", response_model=TrainingStatusResponse)
    async def get_training_status(
        date: str | None = Query(default=None),
    ) -> TrainingStatusResponse:
        return await run_blocking(lambda: service.get_training_status(date))

    @reads.get("/personal-records", response_model=PersonalRecordsResponse)
    async def get_personal_records() -> PersonalRecordsResponse:
        return await run_blocking(service.get_personal_records)

    @reads.get("/workouts/scheduled", response_model=ScheduledWorkoutsResponse)
    async def get_scheduled_workouts(
        year: int | None = Query(default=None, ge=2000, le=2100),
        month: int | None = Query(default=None, ge=1, le=12),
    ) -> ScheduledWorkoutsResponse:
        today = service.today_local()
        target_year = year if year is not None else today.year
        target_month = month if month is not None else today.month
        return await run_blocking(lambda: service.get_scheduled_workouts(target_year, target_month))

    @reads.get("/workouts/library", response_model=WorkoutLibraryResponse)
    async def get_workouts_library(
        start: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
        sport: str | None = Query(default=None),
    ) -> WorkoutLibraryResponse:
        sport_keys = [sport] if sport else None
        return await run_blocking(
            lambda: service.get_workouts_library(start=start, limit=limit, sport_type_keys=sport_keys)
        )

    # --- Write routes ---

    writes = APIRouter(prefix="/v1/workouts", tags=["writes"])

    @writes.post("")
    async def create_workout(
        request: Request,
        payload: CreateWorkoutRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_dry_run: str | None = Header(default=None, alias="X-Dry-Run"),
    ) -> JSONResponse:
        header_dry_run = _parse_dry_run_header(x_dry_run)
        query_dry_run = _parse_dry_run_header(request.query_params.get("dry_run"))
        request.state.effective_dry_run = bool(
            payload.dry_run or header_dry_run or query_dry_run or settings.dry_run
        )
        request.state.audit_meta = {}
        status_code, body, replayed = await run_blocking(
            lambda: service.create_workout(
                payload,
                idem_key=idempotency_key,
                header_dry_run=header_dry_run,
                query_dry_run=query_dry_run,
                path=request.url.path,
            )
        )
        request.state.audit_meta.update(
            {
                "workout_id": body.get("workout_id"),
                "replayed": replayed,
                "error": body.get("error"),
            }
        )
        headers = {"X-Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(status_code=status_code, content=body, headers=headers)

    @writes.post("/create-and-schedule")
    async def create_and_schedule_workout(
        request: Request,
        payload: CreateAndScheduleWorkoutRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_dry_run: str | None = Header(default=None, alias="X-Dry-Run"),
    ) -> JSONResponse:
        header_dry_run = _parse_dry_run_header(x_dry_run)
        request.state.effective_dry_run = bool(
            payload.dry_run or header_dry_run or settings.dry_run
        )
        request.state.audit_meta = {"target_date": payload.scheduled_date}
        status_code, body, replayed = await run_blocking(
            lambda: service.create_and_schedule_workout(
                payload,
                idem_key=idempotency_key,
                header_dry_run=header_dry_run,
                path=request.url.path,
            )
        )
        request.state.audit_meta.update(
            {
                "workout_id": body.get("workout_id"),
                "schedule_id": body.get("schedule_id"),
                "target_date": body.get("scheduled_date") or payload.scheduled_date,
                "replayed": replayed,
                "error": body.get("error"),
            }
        )
        headers: dict[str, str] = {}
        if replayed:
            headers["X-Idempotency-Replayed"] = "true"
        return JSONResponse(status_code=status_code, content=body, headers=headers)

    @writes.delete("/schedule/{schedule_id}")
    async def unschedule_workout(
        request: Request,
        schedule_id: int = Path(..., gt=0),
        dry_run: bool = Query(default=False),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_dry_run: str | None = Header(default=None, alias="X-Dry-Run"),
    ) -> JSONResponse:
        header_dry_run = _parse_dry_run_header(x_dry_run)
        request.state.effective_dry_run = bool(
            dry_run or header_dry_run or settings.dry_run
        )
        request.state.audit_meta = {"schedule_id": schedule_id}
        status_code, body, replayed = await run_blocking(
            lambda: service.unschedule_workout(
                schedule_id,
                idem_key=idempotency_key,
                header_dry_run=header_dry_run,
                query_dry_run=dry_run,
                path=request.url.path,
            )
        )
        request.state.audit_meta.update(
            {
                "schedule_id": body.get("schedule_id", schedule_id),
                "replayed": replayed,
                "error": body.get("error"),
            }
        )
        headers = {"X-Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(status_code=status_code, content=body, headers=headers)

    @writes.post("/reschedule")
    async def reschedule_workout(
        request: Request,
        payload: RescheduleWorkoutRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_dry_run: str | None = Header(default=None, alias="X-Dry-Run"),
    ) -> JSONResponse:
        header_dry_run = _parse_dry_run_header(x_dry_run)
        request.state.effective_dry_run = bool(
            payload.dry_run or header_dry_run or settings.dry_run
        )
        request.state.audit_meta = {
            "schedule_id": payload.schedule_id,
            "workout_id": payload.workout_id,
            "target_date": payload.target_date,
        }
        status_code, body, replayed = await run_blocking(
            lambda: service.reschedule_workout(
                payload,
                idem_key=idempotency_key,
                header_dry_run=header_dry_run,
                path=request.url.path,
            )
        )
        request.state.audit_meta.update(
            {
                "schedule_id": body.get("schedule_id", payload.schedule_id),
                "workout_id": body.get("workout_id", payload.workout_id),
                "target_date": body.get("target_date", payload.target_date),
                "replayed": replayed,
                "error": body.get("error"),
            }
        )
        headers = {"X-Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(status_code=status_code, content=body, headers=headers)

    @writes.delete("/{workout_id}")
    async def delete_workout(
        request: Request,
        workout_id: int = Path(..., gt=0),
        force: bool = Query(default=False),
        dry_run: bool = Query(default=False),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_dry_run: str | None = Header(default=None, alias="X-Dry-Run"),
    ) -> JSONResponse:
        header_dry_run = _parse_dry_run_header(x_dry_run)
        request.state.effective_dry_run = bool(
            dry_run or header_dry_run or settings.dry_run
        )
        request.state.audit_meta = {"workout_id": workout_id, "force": force}
        status_code, body, replayed = await run_blocking(
            lambda: service.delete_workout(
                workout_id,
                force=force,
                idem_key=idempotency_key,
                header_dry_run=header_dry_run,
                query_dry_run=dry_run,
                path=request.url.path,
            )
        )
        request.state.audit_meta.update(
            {
                "workout_id": body.get("workout_id", workout_id),
                "replayed": replayed,
                "error": body.get("error"),
            }
        )
        headers = {"X-Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(status_code=status_code, content=body, headers=headers)

    app.include_router(reads)
    app.include_router(writes)
    return app
