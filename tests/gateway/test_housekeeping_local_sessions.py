"""Tests for hourly in-memory pruning of stale local routing entries."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gateway.config import Platform
from gateway.run_housekeeping_disk import housekeeping_prune_stale_local_sessions


class _FakeEntry:
    def __init__(self, *, platform, updated_at, created_at=None, active_turn_token=None):
        self.platform = platform
        self.updated_at = updated_at
        self.created_at = created_at
        self.active_turn_token = active_turn_token


class _FakeStore:
    def __init__(self, entries):
        self._entries = dict(entries)
        self._lock = threading.Lock()
        self.save_calls = 0

    def _drop_routes_locked(self, keys):
        for key in keys:
            self._entries.pop(key, None)

    def _save_entries(self):
        self.save_calls += 1


def _make_runner(store, running=None):
    return SimpleNamespace(
        session_store=store,
        _running_agents=dict(running or {}),
        _snapshot_running_agents=lambda: dict(running or {}),
    )


def test_prunes_stale_local_and_preserves_other_channels():
    now_utc = datetime.now(timezone.utc)
    old_utc = now_utc - timedelta(days=10)
    ancient_utc = now_utc - timedelta(days=60)
    recent_utc = now_utc - timedelta(days=2)

    store = _FakeStore({
        "agent:main:local:old": _FakeEntry(platform=Platform.LOCAL, updated_at=old_utc),
        "agent:main:local:old-none-plat": _FakeEntry(platform=None, updated_at=old_utc),
        "agent:main:local:recent": _FakeEntry(platform=Platform.LOCAL, updated_at=recent_utc),
        "agent:main:whatsapp:dm:1": _FakeEntry(platform=Platform.WHATSAPP, updated_at=ancient_utc),
        "agent:main:telegram:dm:2": _FakeEntry(platform=Platform.TELEGRAM, updated_at=ancient_utc),
        "agent:main:discord:channel:3": _FakeEntry(platform=Platform.DISCORD, updated_at=ancient_utc),
        "agent:main:whatsapp:dm:none-plat": _FakeEntry(platform=None, updated_at=ancient_utc),
    })
    runner = _make_runner(store)

    removed = housekeeping_prune_stale_local_sessions(runner, max_age_days=7)

    assert removed == 2
    assert store.save_calls == 1
    assert "agent:main:local:old" not in store._entries
    assert "agent:main:local:old-none-plat" not in store._entries
    assert set(store._entries) == {
        "agent:main:local:recent",
        "agent:main:whatsapp:dm:1",
        "agent:main:telegram:dm:2",
        "agent:main:discord:channel:3",
        "agent:main:whatsapp:dm:none-plat",
    }


def test_skips_running_and_active_turn_token_entries():
    old_utc = datetime.now(timezone.utc) - timedelta(days=15)
    store = _FakeStore({
        "agent:main:local:running": _FakeEntry(platform=Platform.LOCAL, updated_at=old_utc),
        "agent:main:local:token": _FakeEntry(
            platform=Platform.LOCAL, updated_at=old_utc, active_turn_token="turn-123"
        ),
        "agent:main:local:stale": _FakeEntry(platform=Platform.LOCAL, updated_at=old_utc),
    })
    runner = _make_runner(store, running={"agent:main:local:running": object()})

    removed = housekeeping_prune_stale_local_sessions(runner, max_age_days=7)

    assert removed == 1
    assert store.save_calls == 1
    assert "agent:main:local:running" in store._entries
    assert "agent:main:local:token" in store._entries
    assert "agent:main:local:stale" not in store._entries


def test_noop_does_not_save_when_nothing_stale():
    recent = datetime.now(timezone.utc) - timedelta(hours=3)
    store = _FakeStore({
        "agent:main:local:fresh": _FakeEntry(platform=Platform.LOCAL, updated_at=recent),
    })
    runner = _make_runner(store)

    removed = housekeeping_prune_stale_local_sessions(runner, max_age_days=7)

    assert removed == 0
    assert store.save_calls == 0


def test_handles_naive_and_aware_datetimes():
    old_naive = datetime.now() - timedelta(days=12)
    recent_naive = datetime.now() - timedelta(days=1)
    old_aware = datetime.now(timezone.utc) - timedelta(days=12)
    store = _FakeStore({
        "agent:main:local:old-naive": _FakeEntry(platform=Platform.LOCAL, updated_at=old_naive),
        "agent:main:local:recent-naive": _FakeEntry(platform=Platform.LOCAL, updated_at=recent_naive),
        "agent:main:local:old-aware": _FakeEntry(
            platform=Platform.LOCAL, updated_at=None, created_at=old_aware
        ),
    })
    runner = _make_runner(store)

    removed = housekeeping_prune_stale_local_sessions(runner, max_age_days=7)

    assert removed == 2
    assert store.save_calls == 1
    assert list(store._entries) == ["agent:main:local:recent-naive"]


def test_handles_missing_session_store():
    runner = SimpleNamespace(session_store=None)
    assert housekeeping_prune_stale_local_sessions(runner) == 0
