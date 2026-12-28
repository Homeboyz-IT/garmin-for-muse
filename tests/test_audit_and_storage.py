"""Tests for SQLite WAL mode, file permissions, and redacted append-only audit logging."""

from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

from garmin_for_muse.audit import AuditLogger
from garmin_for_muse.storage import (
    IDEMPOTENCY_STATUS_COMPLETED,
    IDEMPOTENCY_STATUS_IN_PROGRESS,
    SQLiteStorage,
)


def test_sqlite_wal_mode_and_0600_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "cache.db"
    storage = SQLiteStorage(db_path)
    try:
        assert storage.get_journal_mode() == "wal"
        assert storage.health_check() is True
        assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    finally:
        storage.close()


def test_audit_jsonl_append_only_0600_and_redacted(tmp_path: Path) -> None:
    audit_path = tmp_path / "state" / "audit.jsonl"
    audit = AuditLogger(audit_path)

    audit.write(
        event="test_event_1",
        method="POST",
        path="/v1/workouts/create-and-schedule",
        status_code=201,
        details={
            "authorization": "Bearer super-secret-token",
            "password": "my-password",
            "mfa_code": "112233",
            "note": "contains Bearer another-secret-token",
            "safe_field": "ok",
        },
    )
    audit.write(event="test_event_2", details={"ok": True})

    assert audit_path.exists()
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600

    raw = audit_path.read_text(encoding="utf-8")
    assert "super-secret-token" not in raw
    assert "another-secret-token" not in raw
    assert "my-password" not in raw
    assert "112233" not in raw

    lines = [json.loads(line) for line in raw.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["event"] == "test_event_1"
    assert lines[0]["details"]["safe_field"] == "ok"
    assert lines[1]["event"] == "test_event_2"


def test_idempotency_reserve_release_and_legacy_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "legacy.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE idempotency_keys (
            idem_key TEXT NOT NULL,
            method TEXT NOT NULL,
            path TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY (idem_key, method, path)
        );
        """
    )
    conn.execute(
        """
        INSERT INTO idempotency_keys (
            idem_key, method, path, request_hash, status_code,
            response_json, created_at, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("legacy-key-1", "POST", "/v1/workouts/create-and-schedule", "hash-old", 201, '{"ok": true}', 100.0, 9999999999.0),
    )
    conn.commit()
    conn.close()

    storage = SQLiteStorage(db_path)
    try:
        # Legacy row migrated to 'completed'
        existing = storage.idempotency_get("legacy-key-1", "POST", "/v1/workouts/create-and-schedule", now=200.0)
        assert existing is not None
        assert existing["status"] == IDEMPOTENCY_STATUS_COMPLETED
        assert existing["status_code"] == 201

        outcome, replay = storage.idempotency_reserve(
            idem_key="legacy-key-1",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-old",
            now=200.0,
        )
        assert outcome == "replay"
        assert replay is not None and replay["response"] == {"ok": True}

        # New key reservation lifecycle
        outcome, data = storage.idempotency_reserve(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-a",
            in_progress_ttl_seconds=300,
            now=1000.0,
        )
        assert outcome == "acquired"
        assert data is None

        # Same key + same hash while in_progress
        outcome, _ = storage.idempotency_reserve(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-a",
            now=1010.0,
        )
        assert outcome == "in_progress"

        # Same key + different hash -> conflict
        outcome, _ = storage.idempotency_reserve(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-b",
            now=1010.0,
        )
        assert outcome == "conflict"

        # Release removes only in_progress row
        storage.idempotency_release(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
        )
        assert storage.idempotency_get("idem-key-100", "POST", "/v1/workouts/create-and-schedule", now=1020.0) is None

        # Re-acquire and complete
        outcome, _ = storage.idempotency_reserve(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-a",
            now=1020.0,
        )
        assert outcome == "acquired"
        in_prog = storage.idempotency_get("idem-key-100", "POST", "/v1/workouts/create-and-schedule", now=1025.0)
        assert in_prog is not None and in_prog["status"] == IDEMPOTENCY_STATUS_IN_PROGRESS

        storage.idempotency_save(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-a",
            status_code=201,
            response={"workout_id": 55},
            ttl_seconds=3600,
            now=1030.0,
        )
        # Release must NOT delete completed row
        storage.idempotency_release(
            idem_key="idem-key-100",
            method="POST",
            path="/v1/workouts/create-and-schedule",
        )
        completed = storage.idempotency_get("idem-key-100", "POST", "/v1/workouts/create-and-schedule", now=1040.0)
        assert completed is not None
        assert completed["status"] == IDEMPOTENCY_STATUS_COMPLETED
        assert completed["response"] == {"workout_id": 55}

        # Expired in_progress row can be re-acquired
        storage.idempotency_reserve(
            idem_key="idem-exp-1",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-x",
            in_progress_ttl_seconds=10,
            now=1000.0,
        )
        outcome, _ = storage.idempotency_reserve(
            idem_key="idem-exp-1",
            method="POST",
            path="/v1/workouts/create-and-schedule",
            request_hash="hash-x",
            in_progress_ttl_seconds=10,
            now=1015.0,
        )
        assert outcome == "acquired"
    finally:
        storage.close()
