"""Atomic 0600 token storage and single-flight refresh coordination."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_EXPIRY_SKEW_SECONDS = 300


class TokenStoreError(RuntimeError):
    """Raised when reading or writing token storage violates safety invariants."""


def _assert_no_symlink_in_path(path: Path) -> None:
    """Reject symlinks on the target path and any existing non-root ancestor."""
    candidate = path.absolute()
    current = candidate
    while True:
        if current.is_symlink():
            raise TokenStoreError(f"Refusing symlink path component: {current}")
        if current == current.parent:
            break
        current = current.parent


def _decode_jwt_exp(token: str) -> float | None:
    """Extract the `exp` claim from a JWT without verifying signature or calling network."""
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


class AtomicTokenStore:
    """Manages Garmin session tokens on disk with atomic 0600 writes and no-symlink checks."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _ensure_parent_dir(self) -> None:
        _assert_no_symlink_in_path(self.path)
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_in_path(parent)
        with suppress(OSError):
            os.chmod(parent, 0o700)

    def save(self, tokens: dict[str, Any]) -> None:
        """Atomically persist token JSON with mode 0600 and parent dir 0700."""
        self._ensure_parent_dir()
        _assert_no_symlink_in_path(self.path)
        payload = json.dumps(tokens, ensure_ascii=False, indent=2).encode("utf-8")

        parent = self.path.parent
        tmp_path: Path | None = None
        for _ in range(5):
            suffix = secrets.token_hex(8)
            candidate = parent / f".{self.path.name}.{suffix}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                fd = os.open(str(candidate), flags, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if tmp_path is None:
            raise TokenStoreError("Unable to allocate temporary token file.")

        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()
            raise

    def load(self) -> dict[str, Any] | None:
        """Load token JSON while refusing symlinks."""
        _assert_no_symlink_in_path(self.path)
        if not self.path.exists():
            return None
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(self.path), flags)
        except OSError as exc:
            raise TokenStoreError(f"Unable to open token file safely: {exc}") from exc
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise TokenStoreError("Token file content must be a JSON object.")
        return data

    def inspect_local_status(
        self,
        now: float | None = None,
        skew_seconds: int = DEFAULT_EXPIRY_SKEW_SECONDS,
    ) -> dict[str, Any]:
        """Inspect token presence and JWT expiry locally with zero Garmin network calls."""
        current = time.time() if now is None else now
        try:
            tokens = self.load()
        except TokenStoreError:
            return {
                "session_present": False,
                "token_valid_locally": False,
                "token_expires_at": None,
                "expires_in_seconds": None,
                "refresh_token_present": False,
                "needs_refresh_soon": False,
                "error": "token_store_error",
            }

        if not tokens:
            return {
                "session_present": False,
                "token_valid_locally": False,
                "token_expires_at": None,
                "expires_in_seconds": None,
                "refresh_token_present": False,
                "needs_refresh_soon": False,
            }

        di_token = tokens.get("di_token") or tokens.get("access_token") or ""
        refresh_present = bool(tokens.get("di_refresh_token") or tokens.get("refresh_token"))
        exp = _decode_jwt_exp(di_token) if isinstance(di_token, str) else None

        if exp is None:
            return {
                "session_present": bool(di_token),
                "token_valid_locally": False,
                "token_expires_at": None,
                "expires_in_seconds": None,
                "refresh_token_present": refresh_present,
                "needs_refresh_soon": refresh_present,
            }

        expires_in = int(round(exp - current))
        valid_locally = expires_in > 0
        needs_refresh_soon = expires_in <= skew_seconds
        return {
            "session_present": bool(di_token),
            "token_valid_locally": valid_locally,
            "token_expires_at": datetime.fromtimestamp(exp, tz=UTC).isoformat(),
            "expires_in_seconds": expires_in,
            "refresh_token_present": refresh_present,
            "needs_refresh_soon": needs_refresh_soon,
        }


class SingleFlightTokenCoordinator:
    """Serializes token refreshes across threads and processes using lock + flock + generation."""

    def __init__(self, store: AtomicTokenStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self._store.path.with_name(f"{self._store.path.name}.lock")
        self._store._ensure_parent_dir()
        _assert_no_symlink_in_path(lock_path)
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            os.chmod(lock_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _current_di_token(self) -> str | None:
        try:
            data = self._store.load()
        except TokenStoreError:
            return None
        if not data:
            return None
        token = data.get("di_token") or data.get("access_token")
        return str(token) if token else None

    def ensure_fresh(
        self,
        refresh_fn: Callable[[], dict[str, Any]],
        is_expiring_fn: Callable[[], bool],
        on_disk_reload: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """Refresh tokens at most once if expiring; returns True if a refresh occurred."""
        if not is_expiring_fn():
            return False
        observed_token = self._current_di_token()
        with self._lock, self._file_lock():
            disk_tokens = self._store.load()
            disk_token = (
                str(disk_tokens.get("di_token") or disk_tokens.get("access_token") or "")
                if disk_tokens
                else ""
            )
            if observed_token and disk_token and disk_token != observed_token:
                if on_disk_reload and disk_tokens:
                    on_disk_reload(disk_tokens)
                self._generation += 1
                return False
            if not is_expiring_fn():
                return False
            new_tokens = refresh_fn()
            if new_tokens:
                self._store.save(new_tokens)
            self._generation += 1
            return True

    def refresh_on_401(
        self,
        seen_generation: int,
        refresh_fn: Callable[[], dict[str, Any]],
        observed_token: str | None = None,
        on_disk_reload: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """Refresh tokens once after HTTP 401; waiters reuse the refreshed generation.

        Also checks the inter-process lock file: if another process already rotated
        `di_token` on disk, calls `on_disk_reload` and skips calling `refresh_fn()`.
        """
        with self._lock, self._file_lock():
            if self._generation > seen_generation:
                return False
            disk_tokens = self._store.load()
            disk_token = (
                str(disk_tokens.get("di_token") or disk_tokens.get("access_token") or "")
                if disk_tokens
                else ""
            )
            if observed_token and disk_token and disk_token != observed_token:
                if on_disk_reload and disk_tokens:
                    on_disk_reload(disk_tokens)
                self._generation += 1
                return False
            new_tokens = refresh_fn()
            if new_tokens:
                self._store.save(new_tokens)
            self._generation += 1
            return True
