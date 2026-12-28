"""Append-only redacted JSONL audit logger with strict 0600 file permissions."""

from __future__ import annotations

import contextlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from garmin_for_muse.security import redact_secrets


class AuditLogger:
    """Thread-safe append-only JSONL audit writer."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ensure_parent_dir()

    def _ensure_parent_dir(self) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)

    def write(
        self,
        *,
        event: str,
        request_id: str | None = None,
        method: str | None = None,
        path: str | None = None,
        status_code: int | None = None,
        dry_run: bool = False,
        read_only: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Append a single redacted JSON object line to the audit log."""
        entry = {
            "ts": datetime.now(UTC).isoformat(),
            "event": event,
            "request_id": request_id,
            "method": method,
            "path": path,
            "status_code": status_code,
            "dry_run": dry_run,
            "read_only": read_only,
            "details": redact_secrets(details or {}),
        }
        line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        with self._lock:
            self._ensure_parent_dir()
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(self.path), flags, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
