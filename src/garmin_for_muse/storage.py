"""SQLite WAL-mode storage for cache, circuit breaker, idempotency, and sync state."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

IDEMPOTENCY_STATUS_IN_PROGRESS = "in_progress"
IDEMPOTENCY_STATUS_COMPLETED = "completed"


class SQLiteStorage:
    """Thread-safe SQLite database wrapper enforcing WAL mode and 0600 permissions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._ensure_parent_dir()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._initialize()

    def _ensure_parent_dir(self) -> None:
        parent = self.db_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)

    def _enforce_file_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{self.db_path}{suffix}")
            if candidate.exists():
                with contextlib.suppress(OSError):
                    os.chmod(candidate, 0o600)

    def _initialize(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    cache_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at);

                CREATE TABLE IF NOT EXISTS circuit_breaker_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    state TEXT NOT NULL,
                    reason TEXT,
                    last_status_code INTEGER,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    opened_at REAL,
                    retry_after_ts REAL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    idem_key TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'completed',
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (idem_key, method, path)
                );
                CREATE INDEX IF NOT EXISTS idx_idem_expires ON idempotency_keys(expires_at);

                CREATE TABLE IF NOT EXISTS sync_state (
                    sync_key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(idempotency_keys);").fetchall()
            }
            if "status" not in columns:
                self._conn.execute(
                    "ALTER TABLE idempotency_keys ADD COLUMN status TEXT NOT NULL DEFAULT 'completed';"
                )
            self._conn.commit()
            self._enforce_file_permissions()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def health_check(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    # --- Cache helpers ---

    def cache_get(self, key: str, now: float | None = None) -> Any | None:
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, expires_at FROM cache_entries WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= current:
                self._conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (key,))
                self._conn.commit()
                return None
            return json.loads(row["payload_json"])

    def cache_set(
        self,
        key: str,
        category: str,
        payload: Any,
        ttl_seconds: int,
        now: float | None = None,
    ) -> None:
        current = time.time() if now is None else now
        expires_at = current + max(1, ttl_seconds)
        serialized = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cache_entries (cache_key, category, payload_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    category = excluded.category,
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (key, category, serialized, current, expires_at),
            )
            self._conn.commit()
            self._enforce_file_permissions()

    def cache_delete(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (key,))
            self._conn.commit()

    def cache_purge_expired(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM cache_entries WHERE expires_at <= ?",
                (current,),
            )
            self._conn.commit()
            return cursor.rowcount

    # --- Circuit breaker helpers ---

    def load_breaker_state(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT state, reason, last_status_code, failure_count,
                       opened_at, retry_after_ts, updated_at
                FROM circuit_breaker_state
                WHERE id = 1
                """
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def save_breaker_state(
        self,
        *,
        state: str,
        reason: str | None,
        last_status_code: int | None,
        failure_count: int,
        opened_at: float | None,
        retry_after_ts: float | None,
        updated_at: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO circuit_breaker_state (
                    id, state, reason, last_status_code, failure_count,
                    opened_at, retry_after_ts, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state = excluded.state,
                    reason = excluded.reason,
                    last_status_code = excluded.last_status_code,
                    failure_count = excluded.failure_count,
                    opened_at = excluded.opened_at,
                    retry_after_ts = excluded.retry_after_ts,
                    updated_at = excluded.updated_at
                """,
                (
                    state,
                    reason,
                    last_status_code,
                    failure_count,
                    opened_at,
                    retry_after_ts,
                    updated_at,
                ),
            )
            self._conn.commit()
            self._enforce_file_permissions()

    # --- Idempotency helpers ---

    def idempotency_get(
        self,
        idem_key: str,
        method: str,
        path: str,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                """
                SELECT request_hash, status, status_code, response_json, expires_at
                FROM idempotency_keys
                WHERE idem_key = ? AND method = ? AND path = ?
                """,
                (idem_key, method.upper(), path),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= current:
                self._conn.execute(
                    "DELETE FROM idempotency_keys WHERE idem_key = ? AND method = ? AND path = ?",
                    (idem_key, method.upper(), path),
                )
                self._conn.commit()
                return None
            return {
                "request_hash": row["request_hash"],
                "status": row["status"],
                "status_code": int(row["status_code"]),
                "response": json.loads(row["response_json"]),
            }

    def idempotency_reserve(
        self,
        *,
        idem_key: str,
        method: str,
        path: str,
        request_hash: str,
        in_progress_ttl_seconds: int = 300,
        now: float | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically inspect or reserve an Idempotency-Key in SQLite.

        Returns one of:
        - ("acquired", None)
        - ("replay", {"request_hash": ..., "status": ..., "status_code": ..., "response": ...})
        - ("conflict", None)
        - ("in_progress", None)
        """
        current = time.time() if now is None else now
        method_upper = method.upper()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT request_hash, status, status_code, response_json, expires_at
                FROM idempotency_keys
                WHERE idem_key = ? AND method = ? AND path = ?
                """,
                (idem_key, method_upper, path),
            ).fetchone()
            if row is not None and float(row["expires_at"]) <= current:
                self._conn.execute(
                    "DELETE FROM idempotency_keys WHERE idem_key = ? AND method = ? AND path = ?",
                    (idem_key, method_upper, path),
                )
                row = None
            if row is not None:
                if row["request_hash"] != request_hash:
                    return ("conflict", None)
                if row["status"] == IDEMPOTENCY_STATUS_IN_PROGRESS:
                    return ("in_progress", None)
                return (
                    "replay",
                    {
                        "request_hash": row["request_hash"],
                        "status": row["status"],
                        "status_code": int(row["status_code"]),
                        "response": json.loads(row["response_json"]),
                    },
                )
            expires_at = current + max(1, in_progress_ttl_seconds)
            self._conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idem_key, method, path, request_hash, status, status_code,
                    response_json, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, 0, '{}', ?, ?)
                """,
                (
                    idem_key,
                    method_upper,
                    path,
                    request_hash,
                    IDEMPOTENCY_STATUS_IN_PROGRESS,
                    current,
                    expires_at,
                ),
            )
            self._conn.commit()
            self._enforce_file_permissions()
            return ("acquired", None)

    def idempotency_release(
        self,
        *,
        idem_key: str,
        method: str,
        path: str,
    ) -> None:
        """Delete an in_progress idempotency reservation after a pre-mutation failure."""
        with self._lock:
            self._conn.execute(
                """
                DELETE FROM idempotency_keys
                WHERE idem_key = ? AND method = ? AND path = ? AND status = ?
                """,
                (idem_key, method.upper(), path, IDEMPOTENCY_STATUS_IN_PROGRESS),
            )
            self._conn.commit()

    def idempotency_save(
        self,
        *,
        idem_key: str,
        method: str,
        path: str,
        request_hash: str,
        status_code: int,
        response: dict[str, Any],
        ttl_seconds: int = 86400,
        now: float | None = None,
    ) -> None:
        current = time.time() if now is None else now
        expires_at = current + max(1, ttl_seconds)
        serialized = json.dumps(response, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idem_key, method, path, request_hash, status, status_code,
                    response_json, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idem_key, method, path) DO UPDATE SET
                    request_hash = excluded.request_hash,
                    status = excluded.status,
                    status_code = excluded.status_code,
                    response_json = excluded.response_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (
                    idem_key,
                    method.upper(),
                    path,
                    request_hash,
                    IDEMPOTENCY_STATUS_COMPLETED,
                    status_code,
                    serialized,
                    current,
                    expires_at,
                ),
            )
            self._conn.commit()
            self._enforce_file_permissions()

    # --- Sync state helpers ---

    def sync_state_get(self, sync_key: str) -> Any | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM sync_state WHERE sync_key = ?",
                (sync_key,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["value_json"])

    def sync_state_set(self, sync_key: str, value: Any, now: float | None = None) -> None:
        current = time.time() if now is None else now
        serialized = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state (sync_key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(sync_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (sync_key, serialized, current),
            )
            self._conn.commit()
            self._enforce_file_permissions()
