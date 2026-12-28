"""Unit and integration tests for the optional loopback health-only HTTP listener."""

from __future__ import annotations

import ipaddress
import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from garmin_for_muse import __version__, security
from garmin_for_muse.app import create_app
from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import CircuitBreaker
from garmin_for_muse.config import ConfigError, Settings
from garmin_for_muse.garmin_adapter import GarminAdapter
from garmin_for_muse.loopback_health import LoopbackHealthServer, build_loopback_health_snapshot
from garmin_for_muse.security import SecurityConfigError, validate_loopback_health_host
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore
from tests.conftest import TEST_API_KEY, FakeGarminClient

SYNTHETIC_PRIMARY_NETWORK = ipaddress.ip_network("198.51.100.0/24")
SYNTHETIC_PRIMARY_HOST = "198.51.100.10"


@pytest.fixture
def synthetic_primary_host(monkeypatch: pytest.MonkeyPatch) -> str:
    """Patch the allowed primary IPv4 network to RFC 5737 TEST-NET-2 for isolated tests."""
    monkeypatch.setattr(security, "TAILSCALE_IPV4_NETWORK", SYNTHETIC_PRIMARY_NETWORK)
    return SYNTHETIC_PRIMARY_HOST


def _raw_http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    """Send a raw HTTP/1.1 request over a loopback TCP socket without create_connection."""
    req_headers = {"Host": f"{host}:{port}", "Connection": "close"}
    if headers:
        req_headers.update(headers)
    if body:
        req_headers["Content-Length"] = str(len(body))

    lines = [f"{method} {path} HTTP/1.1"]
    for key, value in req_headers.items():
        lines.append(f"{key}: {value}")
    raw_request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(3.0)
        sock.connect((host, port))
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)

    raw_response = b"".join(chunks)
    head, _, resp_body = raw_response.partition(b"\r\n\r\n")
    head_lines = head.decode("latin-1").split("\r\n")
    status_code = int(head_lines[0].split(" ", 2)[1])
    parsed_headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            parsed_headers[k.strip().lower()] = v.strip()
    return status_code, parsed_headers, resp_body


def _build_local_components(
    tmp_path: Path,
    *,
    api_key: str = TEST_API_KEY,
    read_only: bool = True,
    primary_host: str = SYNTHETIC_PRIMARY_HOST,
) -> tuple[Settings, SQLiteStorage, CircuitBreaker, AuditLogger]:
    settings = Settings(
        host=primary_host,
        port=8421,
        allow_loopback=False,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=8421,
        api_key=api_key,
        read_only=read_only,
        timezone="UTC",
        state_dir=tmp_path / "state",
    )
    assert settings.cache_db_path is not None
    assert settings.audit_log_path is not None
    storage = SQLiteStorage(settings.cache_db_path)
    breaker = CircuitBreaker(storage)
    audit = AuditLogger(settings.audit_log_path)
    return settings, storage, breaker, audit


@pytest.mark.parametrize(
    ("raw_host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        (" 127.0.0.1 ", "127.0.0.1"),
        ("::1", "::1"),
        ("[::1]", "::1"),
        ("  [::1]  ", "::1"),
    ],
)
def test_validate_loopback_health_host_accepts_strict_loopback(raw_host: str, expected: str) -> None:
    assert validate_loopback_health_host(raw_host) == expected


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "   ",
        "*",
        "0.0.0.0",
        "::",
        "[::]",
        "localhost",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "127.0.0.2",
        "example.com",
    ],
)
def test_validate_loopback_health_host_rejects_disallowed(bad_host: str) -> None:
    with pytest.raises(SecurityConfigError):
        validate_loopback_health_host(bad_host)


def test_settings_from_env_loopback_health_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GARMIN_HOST", "127.0.0.1")
    monkeypatch.setenv("GARMIN_PORT", "8421")
    monkeypatch.setenv("GARMIN_API_KEY", TEST_API_KEY)
    monkeypatch.delenv("GARMIN_ALLOW_LOOPBACK", raising=False)
    monkeypatch.delenv("GARMIN_LOOPBACK_HEALTH_ENABLED", raising=False)
    monkeypatch.delenv("GARMIN_LOOPBACK_HEALTH_HOST", raising=False)
    monkeypatch.delenv("GARMIN_LOOPBACK_HEALTH_PORT", raising=False)

    settings = Settings.from_env()
    assert settings.allow_loopback is True
    assert settings.loopback_health_enabled is False
    assert settings.loopback_health_host == "127.0.0.1"
    assert settings.loopback_health_port == 8421
    settings.validate_runtime_security()


def test_settings_dual_listener_primary_loopback_separate_port() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8421,
        allow_loopback=True,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=8422,
        api_key=TEST_API_KEY,
    )
    settings.validate_runtime_security()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8421
    assert settings.loopback_health_enabled is True
    assert settings.loopback_health_host == "127.0.0.1"
    assert settings.loopback_health_port == 8422


def test_settings_dual_listener_mesh_plus_loopback_health(
    monkeypatch: pytest.MonkeyPatch,
    synthetic_primary_host: str,
) -> None:
    monkeypatch.setenv("GARMIN_HOST", synthetic_primary_host)
    monkeypatch.setenv("GARMIN_PORT", "8421")
    monkeypatch.setenv("GARMIN_ALLOW_LOOPBACK", "false")
    monkeypatch.setenv("GARMIN_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_ENABLED", "true")
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_HOST", "127.0.0.1")
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_PORT", "8421")

    settings = Settings.from_env()
    settings.validate_runtime_security()
    assert settings.host == synthetic_primary_host
    assert settings.allow_loopback is False
    assert settings.loopback_health_enabled is True
    assert settings.loopback_health_host == "127.0.0.1"
    assert settings.loopback_health_port == 8421


def test_settings_rejects_primary_loopback_when_allow_loopback_false() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8421,
        allow_loopback=False,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=8422,
        api_key=TEST_API_KEY,
    )
    with pytest.raises(SecurityConfigError):
        settings.validate_runtime_security()


def test_settings_rejects_primary_and_loopback_health_collision() -> None:
    settings = Settings(
        host="127.0.0.1",
        port=8421,
        allow_loopback=True,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=8421,
        api_key=TEST_API_KEY,
    )
    with pytest.raises(ConfigError, match="collides"):
        settings.validate_runtime_security()


def test_settings_rejects_invalid_loopback_health_host(synthetic_primary_host: str) -> None:
    settings = Settings(
        host=synthetic_primary_host,
        port=8421,
        loopback_health_enabled=True,
        loopback_health_host="0.0.0.0",
        loopback_health_port=8421,
        api_key=TEST_API_KEY,
    )
    with pytest.raises(SecurityConfigError, match="loopback health"):
        settings.validate_runtime_security()


@pytest.mark.parametrize("bad_port", [0, -1, 65536])
def test_settings_rejects_invalid_loopback_health_port(
    bad_port: int,
    synthetic_primary_host: str,
) -> None:
    settings = Settings(
        host=synthetic_primary_host,
        port=8421,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=bad_port,
        api_key=TEST_API_KEY,
    )
    with pytest.raises(ConfigError):
        settings.validate_runtime_security()


def test_loopback_server_constructor_rejects_non_loopback_host() -> None:
    for bad_host in ("0.0.0.0", SYNTHETIC_PRIMARY_HOST, "192.0.2.1", "localhost"):
        with pytest.raises(SecurityConfigError):
            LoopbackHealthServer(
                host=bad_host,
                port=0,
                health_provider=lambda: (200, {"status": "ok"}),
            )


def test_loopback_health_server_get_head_and_headers(tmp_path: Path) -> None:
    settings, storage, breaker, audit = _build_local_components(tmp_path, read_only=True)
    try:
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=lambda: build_loopback_health_snapshot(settings, storage, breaker),
            read_only=settings.read_only,
            audit_logger=audit,
        ) as server:
            bound_port = server.port
            status, headers, body = _raw_http_request("127.0.0.1", bound_port, "GET", "/health")
            assert status == 200
            assert headers["content-type"] == "application/json"
            assert headers["cache-control"] == "no-store"
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["connection"].lower() == "close"
            data = json.loads(body.decode("utf-8"))
            assert data == {
                "status": "ok",
                "version": __version__,
                "read_only": True,
                "storage_ok": True,
            }
            assert "session" not in data
            assert "circuit_breaker" not in data
            assert TEST_API_KEY not in body.decode("utf-8")

            head_status, head_headers, head_body = _raw_http_request(
                "127.0.0.1", bound_port, "HEAD", "/health"
            )
            assert head_status == 200
            assert head_body == b""
            assert int(head_headers["content-length"]) == len(body)

        # Verify clean shutdown on the captured bound port
        with pytest.raises(ConnectionRefusedError):
            _raw_http_request("127.0.0.1", bound_port, "GET", "/health")

        assert settings.audit_log_path is not None
        audit_text = settings.audit_log_path.read_text(encoding="utf-8")
        events = [json.loads(line) for line in audit_text.splitlines()]
        assert [e["event"] for e in events] == ["loopback_health_check", "loopback_health_check"]
        assert TEST_API_KEY not in audit_text
    finally:
        storage.close()


def test_loopback_health_snapshot_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, storage, breaker, _ = _build_local_components(tmp_path, read_only=False)
    try:
        # read_only=False reflected in payload
        code, payload = build_loopback_health_snapshot(settings, storage, breaker)
        assert code == 200
        assert payload["status"] == "ok"
        assert payload["read_only"] is False
        assert payload["storage_ok"] is True

        # Circuit breaker open -> 200 degraded
        breaker.record_http_error(429, retry_after_header="60", reason="rate limited")
        code, payload = build_loopback_health_snapshot(settings, storage, breaker)
        assert code == 200
        assert payload["status"] == "degraded"
        assert payload["storage_ok"] is True
        assert "circuit_breaker" not in payload

        # Storage failure -> 503 degraded
        def _boom() -> bool:
            raise RuntimeError("sqlite down")

        monkeypatch.setattr(storage, "health_check", _boom)
        code, payload = build_loopback_health_snapshot(settings, storage, breaker)
        assert code == 503
        assert payload["status"] == "degraded"
        assert payload["storage_ok"] is False
    finally:
        storage.close()


def test_loopback_health_snapshot_short_api_key(tmp_path: Path) -> None:
    settings, storage, breaker, _ = _build_local_components(tmp_path, api_key="short-key")
    try:
        code, payload = build_loopback_health_snapshot(settings, storage, breaker)
        assert code == 503
        assert payload["status"] == "degraded"
        assert "short-key" not in json.dumps(payload)
    finally:
        storage.close()


def test_loopback_health_rejects_other_paths_and_methods(tmp_path: Path) -> None:
    settings, storage, breaker, audit = _build_local_components(tmp_path)
    try:
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=lambda: build_loopback_health_snapshot(settings, storage, breaker),
            read_only=settings.read_only,
            audit_logger=audit,
        ) as server:
            for method, path in (
                ("GET", "/v1/health/daily"),
                ("GET", "/v1/workouts/scheduled"),
                ("POST", "/v1/workouts/create-and-schedule"),
                ("GET", "/"),
                ("GET", "/health/"),
                ("GET", "/healthz"),
            ):
                status, headers, body = _raw_http_request("127.0.0.1", server.port, method, path)
                assert status == 404, f"Expected 404 for {method} {path}, got {status}"
                assert headers["content-type"] == "application/json"
                assert json.loads(body.decode("utf-8"))["error"] == "not_found"

            for method in ("POST", "DELETE", "PUT", "OPTIONS"):
                status, headers, body = _raw_http_request(
                    "127.0.0.1", server.port, method, "/health"
                )
                assert status == 405, f"Expected 405 for {method} /health, got {status}"
                assert headers["allow"] == "GET, HEAD"
                assert json.loads(body.decode("utf-8"))["error"] == "method_not_allowed"

        assert settings.audit_log_path is not None
        events = [
            json.loads(line)
            for line in settings.audit_log_path.read_text(encoding="utf-8").splitlines()
        ]
        assert all(e["event"] == "loopback_health_rejected" for e in events)
        assert len(events) == 10
    finally:
        storage.close()


def test_app_lifespan_keeps_bearer_auth_and_runs_loopback_health(
    tmp_path: Path,
    synthetic_primary_host: str,
) -> None:
    state_dir = tmp_path / "state"
    settings = Settings(
        host=synthetic_primary_host,
        port=8421,
        allow_loopback=False,
        loopback_health_enabled=True,
        loopback_health_host="127.0.0.1",
        loopback_health_port=0,
        api_key=TEST_API_KEY,
        read_only=True,
        timezone="UTC",
        state_dir=state_dir,
    )
    assert settings.cache_db_path is not None
    assert settings.token_path is not None
    storage = SQLiteStorage(settings.cache_db_path)
    token_store = AtomicTokenStore(settings.token_path)
    client = FakeGarminClient()
    token_store.save(json.loads(client.dumps()))
    breaker = CircuitBreaker(storage)
    adapter = GarminAdapter(
        token_store=token_store,
        circuit_breaker=breaker,
        max_concurrency=2,
        client_factory=lambda: client,
    )
    app = create_app(
        settings,
        storage=storage,
        adapter=adapter,
        token_store=token_store,
        circuit_breaker=breaker,
    )

    lb_port: int | None = None
    try:
        with TestClient(app) as test_client:
            lb_server: Any = app.state.loopback_health_server
            assert isinstance(lb_server, LoopbackHealthServer)
            lb_port = lb_server.port
            assert lb_port > 0

            # Main app still enforces Bearer auth on /health
            assert test_client.get("/health").status_code == 401
            ok_resp = test_client.get(
                "/health",
                headers={"Authorization": f"Bearer {TEST_API_KEY}"},
            )
            assert ok_resp.status_code == 200

            # Simultaneous loopback health listener allows GET /health and blocks /v1/*
            lb_status, _, lb_body = _raw_http_request("127.0.0.1", lb_port, "GET", "/health")
            assert lb_status == 200
            lb_data = json.loads(lb_body.decode("utf-8"))
            assert lb_data["status"] == "ok"
            assert lb_data["storage_ok"] is True

            lb_api_status, _, _ = _raw_http_request("127.0.0.1", lb_port, "GET", "/v1/health/daily")
            assert lb_api_status == 404
            assert client.calls == []

        assert lb_port is not None
        with pytest.raises(ConnectionRefusedError):
            _raw_http_request("127.0.0.1", lb_port, "GET", "/health")
    finally:
        storage.close()


def _configure_synthetic_env(
    monkeypatch: pytest.MonkeyPatch,
    state_dir: Path,
    synthetic_primary_host: str,
) -> None:
    monkeypatch.setenv("GARMIN_HOST", synthetic_primary_host)
    monkeypatch.setenv("GARMIN_PORT", "8421")
    monkeypatch.setenv("GARMIN_ALLOW_LOOPBACK", "false")
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_ENABLED", "true")
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_HOST", "127.0.0.1")
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_PORT", "8421")
    monkeypatch.setenv("GARMIN_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("GARMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("GARMIN_TIMEZONE", "UTC")


def test_loopback_health_write_window_open_close_from_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_primary_host: str,
) -> None:
    state_dir = tmp_path / "state"
    _configure_synthetic_env(monkeypatch, state_dir, synthetic_primary_host)

    # Phase 1: closed default (GARMIN_READ_ONLY unset)
    monkeypatch.delenv("GARMIN_READ_ONLY", raising=False)
    closed_default = Settings.from_env()
    assert closed_default.read_only is True
    assert closed_default.cache_db_path is not None
    assert closed_default.audit_log_path is not None

    storage = SQLiteStorage(closed_default.cache_db_path)
    breaker = CircuitBreaker(storage)
    audit = AuditLogger(closed_default.audit_log_path)
    try:
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=lambda: build_loopback_health_snapshot(
                closed_default, storage, breaker
            ),
            read_only=closed_default.read_only,
            read_only_provider=lambda: bool(closed_default.read_only),
            audit_logger=audit,
        ) as server:
            status, _, body = _raw_http_request("127.0.0.1", server.port, "GET", "/health")
            assert status == 200
            assert json.loads(body.decode("utf-8"))["read_only"] is True

        events = [
            json.loads(line)
            for line in closed_default.audit_log_path.read_text(encoding="utf-8").splitlines()
        ]
        assert events[-1]["event"] == "loopback_health_check"
        assert events[-1]["read_only"] is True

        # Phase 2: open write window (GARMIN_READ_ONLY=false)
        monkeypatch.setenv("GARMIN_READ_ONLY", "false")
        opened = Settings.from_env()
        assert opened.read_only is False
        assert opened.audit_log_path is not None
        opened_start_idx = len(
            opened.audit_log_path.read_text(encoding="utf-8").splitlines()
        )
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=lambda: build_loopback_health_snapshot(opened, storage, breaker),
            read_only=True,
            read_only_provider=lambda: bool(opened.read_only),
            audit_logger=audit,
        ) as server:
            get_status, _, get_body = _raw_http_request("127.0.0.1", server.port, "GET", "/health")
            assert get_status == 200
            get_data = json.loads(get_body.decode("utf-8"))
            assert get_data["read_only"] is False
            assert get_data["storage_ok"] is True

            head_status, head_headers, head_body = _raw_http_request(
                "127.0.0.1", server.port, "HEAD", "/health"
            )
            assert head_status == 200
            assert head_body == b""
            assert int(head_headers["content-length"]) == len(get_body)

            api_status, _, _ = _raw_http_request(
                "127.0.0.1", server.port, "GET", "/v1/health/daily"
            )
            assert api_status == 404

            post_status, _, _ = _raw_http_request("127.0.0.1", server.port, "POST", "/health")
            assert post_status == 405

        opened_events = [
            json.loads(line)
            for line in opened.audit_log_path.read_text(encoding="utf-8").splitlines()[
                opened_start_idx:
            ]
        ]
        assert [e["event"] for e in opened_events] == [
            "loopback_health_check",
            "loopback_health_check",
            "loopback_health_rejected",
            "loopback_health_rejected",
        ]
        assert all(e["read_only"] is False for e in opened_events)

        # Phase 3: re-closed write window (GARMIN_READ_ONLY=true)
        monkeypatch.setenv("GARMIN_READ_ONLY", "true")
        reclosed = Settings.from_env()
        assert reclosed.read_only is True
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=lambda: build_loopback_health_snapshot(reclosed, storage, breaker),
            read_only=reclosed.read_only,
            read_only_provider=lambda: bool(reclosed.read_only),
            audit_logger=audit,
        ) as server:
            status, _, body = _raw_http_request("127.0.0.1", server.port, "GET", "/health")
            assert status == 200
            assert json.loads(body.decode("utf-8"))["read_only"] is True

        events = [
            json.loads(line)
            for line in closed_default.audit_log_path.read_text(encoding="utf-8").splitlines()
        ]
        assert events[-1]["event"] == "loopback_health_check"
        assert events[-1]["read_only"] is True
    finally:
        storage.close()


def test_loopback_health_degraded_fallback_preserves_effective_read_only(tmp_path: Path) -> None:
    settings, storage, _, audit = _build_local_components(tmp_path, read_only=False)

    def _exploding_provider() -> tuple[int, dict[str, Any]]:
        raise RuntimeError("snapshot unavailable")

    try:
        with LoopbackHealthServer(
            "127.0.0.1",
            0,
            health_provider=_exploding_provider,
            read_only=True,
            read_only_provider=lambda: False,
            audit_logger=audit,
        ) as server:
            status, _, body = _raw_http_request("127.0.0.1", server.port, "GET", "/health")
            assert status == 503
            data = json.loads(body.decode("utf-8"))
            assert data["status"] == "degraded"
            assert data["storage_ok"] is False
            assert data["read_only"] is False

        assert settings.audit_log_path is not None
        events = [
            json.loads(line)
            for line in settings.audit_log_path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(events) == 1
        assert events[0]["event"] == "loopback_health_check"
        assert events[0]["status_code"] == 503
        assert events[0]["read_only"] is False
    finally:
        storage.close()


def test_app_lifespan_write_window_open_and_close_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_primary_host: str,
) -> None:
    state_dir = tmp_path / "state"
    _configure_synthetic_env(monkeypatch, state_dir, synthetic_primary_host)
    monkeypatch.setenv("GARMIN_LOOPBACK_HEALTH_PORT", "0")

    auth_headers = {"Authorization": f"Bearer {TEST_API_KEY}"}
    scheduled_date = (datetime.now(UTC).date() + timedelta(days=10)).isoformat()
    sample_workout_payload = {
        "name": "Test write window",
        "sport": "running",
        "scheduled_date": scheduled_date,
        "steps": [
            {
                "step_type": "warmup",
                "duration_seconds": 300,
                "target": {"type": "no_target"},
            }
        ],
    }

    # Open cycle (GARMIN_READ_ONLY=false)
    monkeypatch.setenv("GARMIN_READ_ONLY", "false")
    open_settings = Settings.from_env()
    assert open_settings.read_only is False
    assert open_settings.cache_db_path is not None
    assert open_settings.token_path is not None
    storage_open = SQLiteStorage(open_settings.cache_db_path)
    token_store_open = AtomicTokenStore(open_settings.token_path)
    client_open = FakeGarminClient()
    token_store_open.save(json.loads(client_open.dumps()))
    breaker_open = CircuitBreaker(storage_open)
    adapter_open = GarminAdapter(
        token_store=token_store_open,
        circuit_breaker=breaker_open,
        max_concurrency=2,
        client_factory=lambda: client_open,
    )
    app_open = create_app(
        open_settings,
        storage=storage_open,
        adapter=adapter_open,
        token_store=token_store_open,
        circuit_breaker=breaker_open,
    )
    try:
        with TestClient(app_open) as test_client:
            lb_server: Any = app_open.state.loopback_health_server
            assert isinstance(lb_server, LoopbackHealthServer)
            lb_port = lb_server.port

            assert test_client.get("/health").status_code == 401
            ts_resp = test_client.get("/health", headers=auth_headers)
            assert ts_resp.status_code == 200
            assert ts_resp.json()["read_only"] is False

            lb_status, _, lb_body = _raw_http_request("127.0.0.1", lb_port, "GET", "/health")
            assert lb_status == 200
            assert json.loads(lb_body.decode("utf-8"))["read_only"] is False

            lb_api_status, _, _ = _raw_http_request("127.0.0.1", lb_port, "GET", "/v1/health/daily")
            assert lb_api_status == 404
            assert client_open.calls == []
    finally:
        storage_open.close()

    # Close cycle (GARMIN_READ_ONLY=true)
    monkeypatch.setenv("GARMIN_READ_ONLY", "true")
    close_settings = Settings.from_env()
    assert close_settings.read_only is True
    assert close_settings.cache_db_path is not None
    assert close_settings.token_path is not None
    storage_close = SQLiteStorage(close_settings.cache_db_path)
    token_store_close = AtomicTokenStore(close_settings.token_path)
    client_close = FakeGarminClient()
    token_store_close.save(json.loads(client_close.dumps()))
    breaker_close = CircuitBreaker(storage_close)
    adapter_close = GarminAdapter(
        token_store=token_store_close,
        circuit_breaker=breaker_close,
        max_concurrency=2,
        client_factory=lambda: client_close,
    )
    app_close = create_app(
        close_settings,
        storage=storage_close,
        adapter=adapter_close,
        token_store=token_store_close,
        circuit_breaker=breaker_close,
    )
    try:
        with TestClient(app_close) as test_client:
            lb_server = app_close.state.loopback_health_server
            assert isinstance(lb_server, LoopbackHealthServer)
            lb_port = lb_server.port

            ts_resp = test_client.get("/health", headers=auth_headers)
            assert ts_resp.status_code == 200
            assert ts_resp.json()["read_only"] is True

            lb_status, _, lb_body = _raw_http_request("127.0.0.1", lb_port, "GET", "/health")
            assert lb_status == 200
            assert json.loads(lb_body.decode("utf-8"))["read_only"] is True

            write_resp = test_client.post(
                "/v1/workouts/create-and-schedule",
                headers={**auth_headers, "Idempotency-Key": "closed-window-001"},
                json=sample_workout_payload,
            )
            assert write_resp.status_code == 403
            assert write_resp.json()["error"] == "read_only_mode"
            assert client_close.calls == []
    finally:
        storage_close.close()
