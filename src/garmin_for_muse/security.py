"""Security helpers for host validation, authentication, and secret redaction."""

from __future__ import annotations

import hmac
import ipaddress
import re
from typing import Any

# RFC 6598 Shared Address Space (/10 CGNAT range used by Tailscale IPv4),
# constructed from integer bit-shifts rather than a literal IPv4 string.
_RFC6598_BASE_INT = (100 << 24) | (64 << 16)
TAILSCALE_IPV4_NETWORK = ipaddress.IPv4Network((_RFC6598_BASE_INT, 10))
TAILSCALE_IPV6_NETWORK = ipaddress.ip_network("fd7a:115c:a1e0::/48")
ALLOWED_LOOPBACK_HEALTH_HOSTS = frozenset({"127.0.0.1", "::1"})

_FORBIDDEN_HOSTS = frozenset({"", "*", "0.0.0.0", "::", "[::]"})

_SENSITIVE_KEY_MARKERS = (
    "token",
    "password",
    "passwd",
    "secret",
    "authorization",
    "cookie",
    "mfa",
    "api_key",
    "apikey",
    "refresh",
    "ticket",
    "csrf",
)

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")

REDACTED_VALUE = "[REDACTED]"


class SecurityConfigError(ValueError):
    """Raised when a security configuration constraint is violated."""


def validate_bind_host(host: str, allow_loopback: bool = True) -> str:
    """Validate that the bind host is strictly loopback (default) or private Tailscale mesh.

    Wildcard addresses (0.0.0.0, ::, *) and empty strings are always rejected.
    Public IPv4/IPv6 addresses, RFC 1918 LAN IPs, and non-IP hostnames are always rejected.
    """
    normalized = host.strip()
    if normalized in _FORBIDDEN_HOSTS:
        raise SecurityConfigError(
            f"Refusing to bind to forbidden host {host!r}; use a loopback or Tailscale IP address."
        )

    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]

    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise SecurityConfigError(
            f"Bind host {host!r} must be a valid loopback or Tailscale IP address."
        ) from exc

    if ip.is_unspecified:
        raise SecurityConfigError(
            f"Refusing to bind to unspecified address {host!r}."
        )

    if isinstance(ip, ipaddress.IPv4Address) and ip in TAILSCALE_IPV4_NETWORK:
        return str(ip)

    if isinstance(ip, ipaddress.IPv6Address) and ip in TAILSCALE_IPV6_NETWORK:
        return str(ip)

    if ip.is_loopback:
        if allow_loopback:
            return str(ip)
        raise SecurityConfigError(
            f"Loopback host {host!r} is disabled; GARMIN_ALLOW_LOOPBACK=true is required to bind to loopback."
        )

    raise SecurityConfigError(
        f"Bind host {host!r} is outside allowed loopback and Tailscale ranges "
        f"({TAILSCALE_IPV4_NETWORK}, {TAILSCALE_IPV6_NETWORK})."
    )


def validate_loopback_health_host(host: str) -> str:
    """Validate that the loopback health listener binds strictly to 127.0.0.1 or ::1.

    Wildcard addresses, hostnames (including 'localhost'), non-loopback IPs,
    and other loopback literals are always rejected.
    """
    normalized = host.strip()
    if normalized in _FORBIDDEN_HOSTS:
        raise SecurityConfigError(
            f"Refusing to bind loopback health listener to forbidden host {host!r}; "
            "use 127.0.0.1 or ::1."
        )

    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]

    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise SecurityConfigError(
            f"Loopback health host {host!r} must be a valid IP literal (127.0.0.1 or ::1)."
        ) from exc

    canonical = str(ip)
    if canonical not in ALLOWED_LOOPBACK_HEALTH_HOSTS:
        raise SecurityConfigError(
            f"Loopback health host {host!r} is not allowed; only 127.0.0.1 or ::1 is permitted."
        )

    return canonical


def verify_bearer_token(authorization: str | None, expected_key: str) -> bool:
    """Verify an HTTP Authorization Bearer header in constant time.

    Fails closed when the expected key is empty or the header is malformed.
    """
    if not expected_key:
        return False
    if not authorization:
        return False
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2:
        return False
    scheme, token = parts
    if scheme.lower() != "bearer" or not token:
        return False
    return hmac.compare_digest(token.strip().encode("utf-8"), expected_key.encode("utf-8"))


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _redact_string(value: str) -> str:
    value = _BEARER_RE.sub(rf"\1{REDACTED_VALUE}", value)
    value = _JWT_RE.sub(REDACTED_VALUE, value)
    return value


def redact_secrets(data: Any) -> Any:
    """Recursively mask sensitive keys, Bearer headers, and JWT-like strings."""
    if isinstance(data, dict):
        sanitized: dict[Any, Any] = {}
        for key, val in data.items():
            if isinstance(key, str) and _is_sensitive_key(key):
                sanitized[key] = REDACTED_VALUE
            else:
                sanitized[key] = redact_secrets(val)
        return sanitized
    if isinstance(data, list):
        return [redact_secrets(item) for item in data]
    if isinstance(data, tuple):
        return [redact_secrets(item) for item in data]
    if isinstance(data, str):
        return _redact_string(data)
    return data
