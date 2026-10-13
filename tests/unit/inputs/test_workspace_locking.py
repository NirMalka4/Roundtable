"""Unit tests for the cross-platform dir-lock and lease primitives."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from roundtable.inputs.workspace.locking import (
    DirLock,
    LockTimeout,
    acquire_lease,
    has_active_lease,
)


def test_dirlock_is_mutually_exclusive(tmp_path: Path) -> None:
    lock_dir = tmp_path / "x.lock"
    held = DirLock(lock_dir).acquire()
    try:
        with pytest.raises(LockTimeout):
            DirLock(lock_dir, timeout=0.3, poll=0.05).acquire()
    finally:
        held.release()
    # Once released, it can be re-acquired.
    DirLock(lock_dir, timeout=1.0).acquire().release()


def test_dirlock_steals_stale_lock(tmp_path: Path) -> None:
    lock_dir = tmp_path / "x.lock"
    DirLock(lock_dir).acquire()  # leak it (simulate a crashed holder)
    os.utime(lock_dir, (0, 0))
    stealer = DirLock(lock_dir, timeout=1.0, stale_after=1.0).acquire()
    stealer.release()
    assert not lock_dir.exists()


def test_default_stale_window_exceeds_longest_clone(tmp_path: Path) -> None:
    # Regression: a slow-but-live clone/fetch (up to the 3600s full-clone timeout in
    # clone_cache) must never be mistaken for abandoned and stolen mid-flight. The
    # default stale window has to exceed that longest legitimate hold.
    assert DirLock(tmp_path / "x.lock").stale_after >= 3600.0
    lock_dir = tmp_path / "y.lock"
    held = DirLock(lock_dir).acquire()
    try:
        # A second acquirer using the default stale window times out (does not steal).
        with pytest.raises(LockTimeout):
            DirLock(lock_dir, timeout=0.3, poll=0.05).acquire()
    finally:
        held.release()


def test_heartbeat_keeps_long_running_holder_from_being_reclaimed(tmp_path: Path) -> None:
    lock_dir = tmp_path / "live.lock"
    held = DirLock(lock_dir, heartbeat=True, stale_after=0.9).acquire()
    thread = held._heartbeat_thread
    try:
        with pytest.raises(LockTimeout):
            DirLock(lock_dir, timeout=1.8, poll=0.05, stale_after=0.9).acquire()
        assert lock_dir.exists()
        assert time.time() - lock_dir.stat().st_mtime < 0.9
    finally:
        held.release()
    assert thread is not None and not thread.is_alive()
    assert not lock_dir.exists()
    DirLock(lock_dir, timeout=1).acquire().release()


def test_heartbeat_failure_is_reported_and_lock_released(tmp_path, monkeypatch) -> None:
    lock_dir = tmp_path / "broken.lock"

    def fail_refresh(_path, _times):
        raise OSError("refresh denied")

    held = DirLock(lock_dir, heartbeat=True, stale_after=0.03).acquire()
    monkeypatch.setattr(os, "utime", fail_refresh)
    assert held._heartbeat_thread is not None
    held._heartbeat_thread.join(timeout=2)
    with pytest.raises(OSError, match="could not refresh live cache lock"):
        held.release()
    assert not lock_dir.exists()


def test_lease_lifecycle(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    assert has_active_lease(clone) is False
    lease = acquire_lease(clone)
    assert has_active_lease(clone) is True
    lease.release()
    assert has_active_lease(clone) is False


def test_expired_lease_is_reaped(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    acquire_lease(clone, ttl_seconds=-1)  # already expired
    assert has_active_lease(clone) is False
