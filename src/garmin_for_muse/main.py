"""Entry point for running garmin-for-muse as a single-process uvicorn server."""

from __future__ import annotations

import sys
from typing import Any

import uvicorn

from garmin_for_muse.app import create_app
from garmin_for_muse.config import ConfigError, Settings
from garmin_for_muse.security import SecurityConfigError


def build_uvicorn_kwargs(settings: Settings) -> dict[str, Any]:
    """Build uvicorn keyword arguments for HTTP or fail-closed HTTPS mode."""
    kwargs: dict[str, Any] = {
        "host": settings.host,
        "port": settings.port,
        "workers": 1,
        "access_log": False,
    }
    tls_files = settings.resolve_tls_files()
    if tls_files is not None:
        cert_file, key_file = tls_files
        kwargs["ssl_certfile"] = cert_file
        kwargs["ssl_keyfile"] = key_file
    return kwargs


def main() -> None:
    try:
        settings = Settings.from_env()
        settings.validate_runtime_security()
        uvicorn_kwargs = build_uvicorn_kwargs(settings)
    except (ConfigError, SecurityConfigError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    app = create_app(settings)
    uvicorn.run(app, **uvicorn_kwargs)


if __name__ == "__main__":
    main()
