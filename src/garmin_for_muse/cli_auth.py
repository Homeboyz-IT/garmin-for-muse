"""Interactive CLI for Garmin Connect authentication and email MFA handling."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from garminconnect import Garmin, GarminConnectAuthenticationError

from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.circuit_breaker import CircuitBreaker
from garmin_for_muse.config import Settings
from garmin_for_muse.storage import SQLiteStorage
from garmin_for_muse.token_store import AtomicTokenStore

MAX_MFA_ATTEMPTS = 3


def _default_garmin_factory(email: str, password: str) -> Any:
    return Garmin(
        email=email,
        password=password,
        return_on_mfa=True,
        retry_attempts=0,
        verify_login=True,
    )


def perform_interactive_login(
    *,
    email: str | None = None,
    token_path: Path,
    db_path: Path,
    audit_path: Path,
    garmin_factory: Callable[[str, str], Any] = _default_garmin_factory,
    input_fn: Callable[[str], str] = input,
    password_fn: Callable[[str], str] = getpass.getpass,
    output_fn: Callable[[str], None] = print,
) -> int:
    """Run interactive Garmin login with optional email MFA retries.

    Passwords and MFA codes are never accepted via CLI flags, never logged,
    and never persisted to disk.
    """
    resolved_email = (email or input_fn("Garmin email: ")).strip()
    if not resolved_email:
        output_fn("Email is required.")
        return 1

    password = password_fn("Garmin password: ")
    if not password:
        output_fn("Password is required.")
        return 1

    audit = AuditLogger(audit_path)
    storage = SQLiteStorage(db_path)
    breaker = CircuitBreaker(storage)
    store = AtomicTokenStore(token_path)

    try:
        garmin = garmin_factory(resolved_email, password)
        # Drop plaintext password reference immediately after client creation.
        password = ""

        result = garmin.login()
        status = result[0] if isinstance(result, tuple) and len(result) >= 1 else None
        client_state = result[1] if isinstance(result, tuple) and len(result) >= 2 else None

        if status == "needs_mfa":
            output_fn("Garmin requested an MFA verification code (check your email).")
            mfa_ok = False
            for attempt in range(1, MAX_MFA_ATTEMPTS + 1):
                code = input_fn(f"MFA code (attempt {attempt}/{MAX_MFA_ATTEMPTS}): ").strip()
                if not code:
                    output_fn("Empty MFA code; please try again.")
                    continue
                try:
                    garmin.resume_login(client_state, code)
                    code = ""
                    mfa_ok = True
                    break
                except GarminConnectAuthenticationError:
                    code = ""
                    output_fn("Invalid MFA code. Please try again.")
                except Exception as exc:
                    code = ""
                    output_fn(f"MFA verification failed: {exc}")
            if not mfa_ok:
                audit.write(
                    event="cli_auth_mfa_failed",
                    details={"attempts": MAX_MFA_ATTEMPTS},
                )
                output_fn("Authentication failed after maximum MFA attempts.")
                return 1

        raw_dump = garmin.client.dumps()
        tokens = json.loads(raw_dump) if isinstance(raw_dump, str) else raw_dump
        if not isinstance(tokens, dict) or not tokens:
            audit.write(event="cli_auth_failed", details={"reason": "empty_token_dump"})
            output_fn("Login succeeded but no session tokens were returned.")
            return 1

        store.save(tokens)
        breaker.reset_after_reauth()
        audit.write(
            event="cli_auth_success",
            details={"token_saved": True, "circuit_breaker_reset": True},
        )
        output_fn(f"Authentication successful. Session saved securely to {token_path}.")
        return 0
    except Exception as exc:
        audit.write(
            event="cli_auth_failed",
            details={"error_type": type(exc).__name__},
        )
        output_fn(f"Authentication failed: {type(exc).__name__}")
        return 1
    finally:
        password = ""
        storage.close()


def show_local_status(
    *,
    token_path: Path,
    db_path: Path,
    output_fn: Callable[[str], None] = print,
) -> int:
    """Display local session validity and circuit breaker state without calling Garmin."""
    store = AtomicTokenStore(token_path)
    storage = SQLiteStorage(db_path)
    try:
        breaker = CircuitBreaker(storage)
        report = {
            "session": store.inspect_local_status(),
            "circuit_breaker": breaker.snapshot(),
        }
        output_fn(json.dumps(report, indent=2))
        return 0
    finally:
        storage.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="garmin-for-muse-auth",
        description="Interactive Garmin Connect authentication utility.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    login_cmd = sub.add_parser("login", help="Authenticate interactively with Garmin Connect.")
    login_cmd.add_argument("--email", default=None, help="Garmin account email.")
    login_cmd.add_argument("--token-path", default=None, help="Path to token JSON file.")
    login_cmd.add_argument("--db-path", default=None, help="Path to SQLite state DB.")
    login_cmd.add_argument("--audit-path", default=None, help="Path to JSONL audit log.")

    status_cmd = sub.add_parser("status", help="Inspect local session and breaker status.")
    status_cmd.add_argument("--token-path", default=None, help="Path to token JSON file.")
    status_cmd.add_argument("--db-path", default=None, help="Path to SQLite state DB.")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()

    token_path = Path(args.token_path) if args.token_path else settings.token_path
    db_path = Path(args.db_path) if args.db_path else settings.cache_db_path
    assert token_path is not None and db_path is not None

    if args.command == "login":
        audit_path = Path(args.audit_path) if args.audit_path else settings.audit_log_path
        assert audit_path is not None
        code = perform_interactive_login(
            email=args.email,
            token_path=token_path,
            db_path=db_path,
            audit_path=audit_path,
        )
        sys.exit(code)

    if args.command == "status":
        code = show_local_status(token_path=token_path, db_path=db_path)
        sys.exit(code)


if __name__ == "__main__":
    main()
