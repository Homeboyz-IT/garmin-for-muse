"""Tests for atomic 0600 token storage, symlink rejection, and single-flight refresh."""

from __future__ import annotations

import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from garmin_for_muse.token_store import (
    AtomicTokenStore,
    SingleFlightTokenCoordinator,
    TokenStoreError,
)
from tests.conftest import make_fake_jwt


def test_atomic_save_permissions_and_no_tmp_leftovers(tmp_path: Path) -> None:
    state_dir = tmp_path / "secure"
    token_path = state_dir / "garmin_tokens.json"
    store = AtomicTokenStore(token_path)

    tokens = {
        "di_token": make_fake_jwt(time.time() + 3600),
        "di_refresh_token": "refresh-1",
        "di_client_id": "client-1",
    }
    store.save(tokens)

    assert token_path.exists()
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert list(state_dir.glob("*.tmp")) == []
    assert store.load() == tokens


def test_rejects_symlink_target_and_parent(tmp_path: Path) -> None:
    real_file = tmp_path / "real.json"
    real_file.write_text('{"di_token":"x"}', encoding="utf-8")

    sym_target = tmp_path / "sym_tokens.json"
    sym_target.symlink_to(real_file)
    with pytest.raises(TokenStoreError):
        AtomicTokenStore(sym_target).load()
    with pytest.raises(TokenStoreError):
        AtomicTokenStore(sym_target).save({"di_token": "y"})

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(TokenStoreError):
        AtomicTokenStore(sym_dir / "garmin_tokens.json").save({"di_token": "z"})


def test_inspect_local_jwt_status_without_network(tmp_path: Path) -> None:
    token_path = tmp_path / "tokens.json"
    store = AtomicTokenStore(token_path)
    now = time.time()

    empty_status = store.inspect_local_status(now=now)
    assert empty_status["session_present"] is False
    assert empty_status["token_valid_locally"] is False

    store.save(
        {
            "di_token": make_fake_jwt(now + 120),
            "di_refresh_token": "r",
        }
    )
    soon = store.inspect_local_status(now=now, skew_seconds=300)
    assert soon["session_present"] is True
    assert soon["token_valid_locally"] is True
    assert soon["needs_refresh_soon"] is True
    assert soon["refresh_token_present"] is True

    store.save(
        {
            "di_token": make_fake_jwt(now - 60),
            "di_refresh_token": "r",
        }
    )
    expired = store.inspect_local_status(now=now)
    assert expired["token_valid_locally"] is False
    assert expired["needs_refresh_soon"] is True


def test_single_flight_refresh_on_401_runs_once_for_12_threads(tmp_path: Path) -> None:
    store = AtomicTokenStore(tmp_path / "tokens.json")
    coordinator = SingleFlightTokenCoordinator(store)
    barrier = threading.Barrier(12)
    refresh_calls = 0
    count_lock = threading.Lock()

    def refresh_fn() -> dict[str, str]:
        nonlocal refresh_calls
        time.sleep(0.05)
        with count_lock:
            refresh_calls += 1
        return {"di_token": make_fake_jwt(time.time() + 3600), "di_refresh_token": "new"}

    def worker(_: int) -> bool:
        seen = coordinator.generation
        barrier.wait()
        return coordinator.refresh_on_401(seen, refresh_fn)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(12)))

    assert refresh_calls == 1
    assert sum(1 for r in results if r) == 1
    assert coordinator.generation == 1


def test_single_flight_ensure_fresh_runs_once_for_12_threads(tmp_path: Path) -> None:
    store = AtomicTokenStore(tmp_path / "tokens.json")
    coordinator = SingleFlightTokenCoordinator(store)
    barrier = threading.Barrier(12)
    expiring = {"flag": True}
    refresh_calls = 0
    count_lock = threading.Lock()

    def is_expiring() -> bool:
        return expiring["flag"]

    def refresh_fn() -> dict[str, str]:
        nonlocal refresh_calls
        time.sleep(0.05)
        with count_lock:
            refresh_calls += 1
        expiring["flag"] = False
        return {"di_token": make_fake_jwt(time.time() + 3600), "di_refresh_token": "fresh"}

    def worker(_: int) -> bool:
        barrier.wait()
        return coordinator.ensure_fresh(refresh_fn, is_expiring)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(12)))

    assert refresh_calls == 1
    assert sum(1 for r in results if r) == 1


def test_ensure_parent_dir_suppresses_chmod_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "restricted"
    token_path = state_dir / "garmin_tokens.json"
    store = AtomicTokenStore(token_path)
    real_chmod = os.chmod

    def fake_chmod(path: str | os.PathLike[str], mode: int) -> None:
        if Path(path) == state_dir:
            raise PermissionError("chmod denied")
        real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", fake_chmod)

    tokens = {"di_token": make_fake_jwt(time.time() + 3600), "di_refresh_token": "r1"}
    store.save(tokens)

    assert token_path.exists()
    assert store.load() == tokens


def test_save_cleanup_suppresses_unlink_oserror_and_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "cleanup"
    token_path = state_dir / "garmin_tokens.json"
    store = AtomicTokenStore(token_path)
    unlink_called = False

    def fake_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise RuntimeError("replace failed")

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal unlink_called
        unlink_called = True
        raise PermissionError("unlink denied")

    monkeypatch.setattr(os, "replace", fake_replace)
    monkeypatch.setattr(Path, "unlink", fake_unlink)

    with pytest.raises(RuntimeError, match="replace failed"):
        store.save({"di_token": "t", "di_refresh_token": "r"})

    assert unlink_called is True
