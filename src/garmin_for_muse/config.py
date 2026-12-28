"""Environment-driven configuration with fail-closed security validation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from garmin_for_muse.security import validate_bind_host, validate_loopback_health_host

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8421
DEFAULT_LOOPBACK_HEALTH_HOST = "127.0.0.1"
DEFAULT_STATE_DIR = "/var/lib/garmin-for-muse"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_MAX_CONCURRENCY = 2
MAX_ALLOWED_CONCURRENCY = 3
DEFAULT_WORKOUT_HORIZON_DAYS = 180
DEFAULT_MIN_API_KEY_LENGTH = 32


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, default: int, name: str) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid integer value for {name}: {value!r}") from exc


def _normalize_optional_path(value: str | Path | None) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized if normalized else None


def _validate_readable_file(path_str: str, env_var_name: str) -> str:
    path = Path(path_str)
    if not path.exists():
        raise ConfigError(f"{env_var_name} does not exist: {path_str}")
    if not path.is_file():
        raise ConfigError(f"{env_var_name} is not a regular file: {path_str}")
    try:
        with path.open("rb") as handle:
            first_byte = handle.read(1)
    except OSError as exc:
        raise ConfigError(f"{env_var_name} is not readable: {path_str}") from exc
    if not first_byte:
        raise ConfigError(f"{env_var_name} is empty: {path_str}")
    return str(path)


def _read_api_key_from_file(path_str: str | None) -> str:
    if not path_str:
        return ""
    key_path = Path(path_str)
    if not key_path.exists() or not key_path.is_file():
        return ""
    try:
        return key_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@dataclass(slots=True)
class Settings:
    """Runtime settings for garmin-for-muse."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    allow_loopback: bool = True
    loopback_health_enabled: bool = False
    loopback_health_host: str = DEFAULT_LOOPBACK_HEALTH_HOST
    loopback_health_port: int | None = None
    api_key: str = field(default="", repr=False)
    api_key_file: str | None = None
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    read_only: bool = True
    dry_run: bool = False
    state_dir: Path = field(default_factory=lambda: Path(DEFAULT_STATE_DIR))
    token_path: Path | None = None
    cache_db_path: Path | None = None
    audit_log_path: Path | None = None
    timezone: str = DEFAULT_TIMEZONE
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    workout_horizon_days: int = DEFAULT_WORKOUT_HORIZON_DAYS
    min_api_key_length: int = DEFAULT_MIN_API_KEY_LENGTH

    def __post_init__(self) -> None:
        self.loopback_health_host = (
            self.loopback_health_host.strip() if isinstance(self.loopback_health_host, str) else ""
        )
        if self.loopback_health_port is None:
            self.loopback_health_port = self.port
        self.tls_cert_file = _normalize_optional_path(self.tls_cert_file)
        self.tls_key_file = _normalize_optional_path(self.tls_key_file)
        self.state_dir = Path(self.state_dir)
        if self.token_path is None:
            self.token_path = self.state_dir / "garmin_tokens.json"
        else:
            self.token_path = Path(self.token_path)

        if self.cache_db_path is None:
            self.cache_db_path = self.state_dir / "cache.db"
        else:
            self.cache_db_path = Path(self.cache_db_path)

        if self.audit_log_path is None:
            self.audit_log_path = self.state_dir / "audit.jsonl"
        else:
            self.audit_log_path = Path(self.audit_log_path)

        if self.max_concurrency < 1:
            self.max_concurrency = 1
        elif self.max_concurrency > MAX_ALLOWED_CONCURRENCY:
            self.max_concurrency = MAX_ALLOWED_CONCURRENCY

        # Validate timezone early.
        try:
            ZoneInfo(self.timezone)
        except Exception as exc:
            raise ConfigError(f"Invalid timezone {self.timezone!r}") from exc

    def resolve_api_key(self) -> str:
        """Resolve the API key from explicit value or file (never logs the key)."""
        if self.api_key and self.api_key.strip():
            return self.api_key.strip()
        return _read_api_key_from_file(self.api_key_file)

    def has_valid_api_key(self) -> bool:
        """Return True if a sufficiently long API key is configured."""
        resolved = self.resolve_api_key()
        return bool(resolved) and len(resolved) >= self.min_api_key_length

    @property
    def tls_enabled(self) -> bool:
        """Return True when both TLS certificate and private key paths are configured."""
        return self.tls_cert_file is not None and self.tls_key_file is not None

    def resolve_tls_files(self) -> tuple[str, str] | None:
        """Validate and return (cert_path, key_path) when HTTPS is configured."""
        if self.tls_cert_file is None and self.tls_key_file is None:
            return None
        if self.tls_cert_file is None or self.tls_key_file is None:
            raise ConfigError(
                "Both GARMIN_TLS_CERT_FILE and GARMIN_TLS_KEY_FILE must be set together to enable HTTPS."
            )
        cert_path = _validate_readable_file(self.tls_cert_file, "GARMIN_TLS_CERT_FILE")
        key_path = _validate_readable_file(self.tls_key_file, "GARMIN_TLS_KEY_FILE")
        return (cert_path, key_path)

    def validate_runtime_security(self) -> None:
        """Fail closed unless bind host, API key, and optional TLS files satisfy invariants."""
        self.host = validate_bind_host(self.host, allow_loopback=self.allow_loopback)

        if not (1 <= self.port <= 65535):
            raise ConfigError(f"Port must be between 1 and 65535, got {self.port}")

        self.loopback_health_host = validate_loopback_health_host(self.loopback_health_host)
        if self.loopback_health_port is None or not (1 <= self.loopback_health_port <= 65535):
            raise ConfigError(
                f"Loopback health port must be between 1 and 65535, got {self.loopback_health_port}"
            )
        if self.loopback_health_enabled and (
            self.loopback_health_host,
            self.loopback_health_port,
        ) == (self.host, self.port):
            raise ConfigError(
                "Loopback health listener address collides with primary bind host and port."
            )

        resolved_key = self.resolve_api_key()
        if not resolved_key:
            raise ConfigError(
                "API key is missing; set GARMIN_API_KEY or readable GARMIN_API_KEY_FILE."
            )
        if len(resolved_key) < self.min_api_key_length:
            raise ConfigError(
                f"API key must be at least {self.min_api_key_length} characters long."
            )

        self.resolve_tls_files()

    @classmethod
    def from_env(cls) -> Settings:
        """Build Settings from process environment variables."""
        state_dir = Path(os.environ.get("GARMIN_STATE_DIR", DEFAULT_STATE_DIR))
        token_env = os.environ.get("GARMIN_TOKEN_PATH")
        cache_env = os.environ.get("GARMIN_CACHE_DB_PATH")
        audit_env = os.environ.get("GARMIN_AUDIT_LOG_PATH")
        port = _parse_int(os.environ.get("GARMIN_PORT"), DEFAULT_PORT, "GARMIN_PORT")
        raw_lb_host = os.environ.get("GARMIN_LOOPBACK_HEALTH_HOST")
        loopback_health_host = (
            raw_lb_host.strip() if raw_lb_host and raw_lb_host.strip() else DEFAULT_LOOPBACK_HEALTH_HOST
        )
        loopback_health_port = _parse_int(
            os.environ.get("GARMIN_LOOPBACK_HEALTH_PORT"),
            port,
            "GARMIN_LOOPBACK_HEALTH_PORT",
        )

        return cls(
            host=os.environ.get("GARMIN_HOST", DEFAULT_HOST),
            port=port,
            allow_loopback=_parse_bool(os.environ.get("GARMIN_ALLOW_LOOPBACK"), default=True),
            loopback_health_enabled=_parse_bool(
                os.environ.get("GARMIN_LOOPBACK_HEALTH_ENABLED"),
                default=False,
            ),
            loopback_health_host=loopback_health_host,
            loopback_health_port=loopback_health_port,
            api_key=os.environ.get("GARMIN_API_KEY", ""),
            api_key_file=os.environ.get("GARMIN_API_KEY_FILE") or None,
            tls_cert_file=os.environ.get("GARMIN_TLS_CERT_FILE"),
            tls_key_file=os.environ.get("GARMIN_TLS_KEY_FILE"),
            read_only=_parse_bool(os.environ.get("GARMIN_READ_ONLY"), default=True),
            dry_run=_parse_bool(os.environ.get("GARMIN_DRY_RUN"), default=False),
            state_dir=state_dir,
            token_path=Path(token_env) if token_env else state_dir / "garmin_tokens.json",
            cache_db_path=Path(cache_env) if cache_env else state_dir / "cache.db",
            audit_log_path=Path(audit_env) if audit_env else state_dir / "audit.jsonl",
            timezone=os.environ.get("GARMIN_TIMEZONE", DEFAULT_TIMEZONE),
            max_concurrency=_parse_int(
                os.environ.get("GARMIN_MAX_CONCURRENCY"),
                DEFAULT_MAX_CONCURRENCY,
                "GARMIN_MAX_CONCURRENCY",
            ),
            workout_horizon_days=_parse_int(
                os.environ.get("GARMIN_WORKOUT_HORIZON_DAYS"),
                DEFAULT_WORKOUT_HORIZON_DAYS,
                "GARMIN_WORKOUT_HORIZON_DAYS",
            ),
            min_api_key_length=_parse_int(
                os.environ.get("GARMIN_MIN_API_KEY_LENGTH"),
                DEFAULT_MIN_API_KEY_LENGTH,
                "GARMIN_MIN_API_KEY_LENGTH",
            ),
        )
