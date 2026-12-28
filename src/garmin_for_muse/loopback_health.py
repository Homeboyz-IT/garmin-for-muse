"""Optional plain-HTTP loopback health-only listener, disabled by default.

This module intentionally uses only the Python standard library and local
non-FastAPI modules so it never exposes /v1/* routes or triggers Garmin calls.
"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import urlsplit

from garmin_for_muse import __version__
from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import CircuitBreaker
from garmin_for_muse.config import Settings
from garmin_for_muse.security import validate_loopback_health_host
from garmin_for_muse.storage import SQLiteStorage

HealthProvider = Callable[[], tuple[int, dict[str, Any]]]


def build_loopback_health_snapshot(
    settings: Settings,
    storage: SQLiteStorage,
    circuit_breaker: CircuitBreaker,
) -> tuple[int, dict[str, Any]]:
    """Build a minimal non-sensitive local health snapshot (zero Garmin calls)."""
    try:
        storage_ok = bool(storage.health_check())
    except Exception:
        storage_ok = False

    api_key_ok = settings.has_valid_api_key()

    try:
        breaker_state = circuit_breaker.snapshot().get("state")
    except Exception:
        breaker_state = "UNKNOWN"

    healthy_locally = bool(storage_ok and api_key_ok)
    status_code = 200 if healthy_locally else 503
    status = "ok" if (healthy_locally and breaker_state == "CLOSED") else "degraded"

    payload: dict[str, Any] = {
        "status": status,
        "version": __version__,
        "read_only": bool(settings.read_only),
        "storage_ok": storage_ok,
    }
    return status_code, payload


class _LoopbackHTTPServer(HTTPServer):
    """Single-threaded HTTP server bound strictly to a validated loopback IP."""

    allow_reuse_address = True
    request_queue_size = 8

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        address_family: socket.AddressFamily,
    ) -> None:
        self.address_family = address_family
        super().__init__(server_address, handler_class)


class LoopbackHealthServer:
    """Lifecycle wrapper for the dedicated loopback-only /health HTTP listener."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        health_provider: HealthProvider,
        read_only: bool = True,
        read_only_provider: Callable[[], bool] | None = None,
        audit_logger: AuditLogger | None = None,
        socket_timeout: float = 2.0,
    ) -> None:
        self.host = validate_loopback_health_host(host)
        if not (0 <= port <= 65535):
            raise ValueError(f"Loopback health port must be between 0 and 65535, got {port}")
        self._requested_port = port
        self._health_provider = health_provider
        self._read_only = bool(read_only)
        self._read_only_provider = read_only_provider
        self._audit_logger = audit_logger
        self._socket_timeout = socket_timeout
        self._httpd: _LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _resolve_read_only(self) -> bool:
        """Resolve the effective read_only flag dynamically, falling back to the default."""
        if self._read_only_provider is None:
            return self._read_only
        try:
            return bool(self._read_only_provider())
        except Exception:
            return self._read_only

    @property
    def port(self) -> int:
        """Return the actual bound port when running, otherwise the requested port."""
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        health_provider = self._health_provider
        resolve_read_only = self._resolve_read_only
        audit_logger = self._audit_logger
        socket_timeout = self._socket_timeout

        class _HealthOnlyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "garmin-for-muse"
            sys_version = ""

            def setup(self) -> None:
                super().setup()
                self.request.settimeout(socket_timeout)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _send_json(
                self,
                status_code: int,
                payload: dict[str, Any],
                *,
                head_only: bool = False,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if extra_headers:
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                self.close_connection = True

            def send_error(
                self,
                code: int,
                message: str | None = None,
                explain: str | None = None,
            ) -> None:
                del message, explain
                if getattr(self, "request_version", None) in (None, "HTTP/0.9"):
                    self.request_version = self.protocol_version
                self._send_json(
                    code,
                    {
                        "error": "request_error",
                        "message": "Request could not be processed.",
                    },
                    head_only=(getattr(self, "command", None) == "HEAD"),
                )

            def _audit(
                self,
                *,
                event: str,
                path: str,
                status_code: int,
                details: dict[str, Any],
                effective_read_only: bool | None = None,
            ) -> None:
                if audit_logger is None:
                    return
                with contextlib.suppress(Exception):
                    audit_logger.write(
                        event=event,
                        method=self.command,
                        path=path,
                        status_code=status_code,
                        read_only=(
                            resolve_read_only()
                            if effective_read_only is None
                            else bool(effective_read_only)
                        ),
                        details=details,
                    )

            def _dispatch(self) -> None:
                path = urlsplit(self.path).path
                safe_path = path[:128]
                head_only = self.command == "HEAD"

                if path != "/health":
                    self._send_json(
                        404,
                        {
                            "error": "not_found",
                            "message": "Only /health is exposed on the local loopback health listener.",
                        },
                        head_only=head_only,
                    )
                    self._audit(
                        event="loopback_health_rejected",
                        path=safe_path,
                        status_code=404,
                        details={"listener": "loopback_health", "reason": "path_not_allowed"},
                    )
                    return

                if self.command not in ("GET", "HEAD"):
                    self._send_json(
                        405,
                        {
                            "error": "method_not_allowed",
                            "message": "Only GET and HEAD are allowed on /health.",
                        },
                        head_only=False,
                        extra_headers={"Allow": "GET, HEAD"},
                    )
                    self._audit(
                        event="loopback_health_rejected",
                        path="/health",
                        status_code=405,
                        details={"listener": "loopback_health", "reason": "method_not_allowed"},
                    )
                    return

                try:
                    status_code, payload = health_provider()
                    effective_read_only = bool(payload.get("read_only", resolve_read_only()))
                except Exception:
                    effective_read_only = resolve_read_only()
                    status_code = 503
                    payload = {
                        "status": "degraded",
                        "version": __version__,
                        "read_only": effective_read_only,
                        "storage_ok": False,
                    }

                self._send_json(status_code, payload, head_only=head_only)
                self._audit(
                    event="loopback_health_check",
                    path="/health",
                    status_code=status_code,
                    details={"listener": "loopback_health", "status": payload.get("status")},
                    effective_read_only=effective_read_only,
                )

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch()

            def do_HEAD(self) -> None:  # noqa: N802
                self._dispatch()

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch()

            def do_PUT(self) -> None:  # noqa: N802
                self._dispatch()

            def do_PATCH(self) -> None:  # noqa: N802
                self._dispatch()

            def do_DELETE(self) -> None:  # noqa: N802
                self._dispatch()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._dispatch()

            def do_TRACE(self) -> None:  # noqa: N802
                self._dispatch()

            def do_CONNECT(self) -> None:  # noqa: N802
                self._dispatch()

        return _HealthOnlyHandler

    def start(self) -> None:
        """Bind synchronously (fail-closed on OSError) and start the background thread."""
        if self._httpd is not None:
            return
        address_family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        httpd = _LoopbackHTTPServer(
            (self.host, self._requested_port),
            self._build_handler(),
            address_family=address_family,
        )
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="garmin-loopback-health",
            daemon=True,
        )
        self._httpd = httpd
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        """Idempotently shut down the listener and close its socket."""
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
        if thread is not None:
            thread.join(timeout=5.0)
        if httpd is not None:
            httpd.server_close()

    def close(self) -> None:
        """Alias for stop()."""
        self.stop()

    def __enter__(self) -> LoopbackHealthServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self.stop()
