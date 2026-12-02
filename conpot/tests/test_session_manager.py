# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import asyncio
import logging
from datetime import timedelta
from unittest import mock

from freezegun import freeze_time

from conpot.core.attack_session import AttackSession
from conpot.core.session_manager import MAX_LOG_QUEUE, LogQueue, SessionManager


def _manager():
    manager = SessionManager()
    # No running loop in these tests; keep events off the asyncio.Queue.
    manager.log_queue = mock.Mock()
    return manager


def test_get_session_reuses_by_protocol_and_source_ip():
    manager = _manager()
    first = manager.get_session("bacnet", "10.0.0.1", 1000)
    again = manager.get_session("bacnet", "10.0.0.1", 2000)
    other_proto = manager.get_session("snmp", "10.0.0.1", 1000)
    other_ip = manager.get_session("bacnet", "10.0.0.2", 1000)

    assert again is first
    assert other_proto is not first
    assert other_ip is not first
    assert len(manager._sessions) == 3


def test_destination_ip_callable_only_runs_for_new_session():
    manager = _manager()
    resolve = mock.Mock(return_value="192.0.2.1")

    session = manager.get_session("bacnet", "10.0.0.1", 1000, resolve, 47808)
    manager.get_session("bacnet", "10.0.0.1", 1000, resolve, 47808)
    manager.get_session("bacnet", "10.0.0.1", 1000, resolve, 47808)

    resolve.assert_called_once_with()
    assert session.destination_ip == "192.0.2.1"


def test_session_store_is_capped_and_evicts_least_recently_used():
    manager = _manager()
    manager.MAX_SESSIONS = 3
    a = manager.get_session("bacnet", "10.0.0.1", 1)
    b = manager.get_session("bacnet", "10.0.0.2", 1)
    c = manager.get_session("bacnet", "10.0.0.3", 1)
    # Touch "a" so "b" becomes the oldest.
    manager.get_session("bacnet", "10.0.0.1", 1)

    d = manager.get_session("bacnet", "10.0.0.4", 1)

    assert len(manager._sessions) == 3
    assert b._ended
    assert not a._ended
    assert set(manager._sessions.values()) == {a, c, d}


def test_prune_sessions_drops_only_idle_sessions():
    manager = _manager()
    with freeze_time("2026-01-01") as frozen:
        idle = manager.get_session("modbus", "10.0.0.1", 1)
        busy = manager.get_session("modbus", "10.0.0.2", 1)
        frozen.tick(timedelta(seconds=4))
        busy.add_event({"type": "REQUEST"})
        frozen.tick(timedelta(seconds=2))

        assert manager.prune_sessions(5) == 1

    assert idle._ended
    assert not busy._ended
    assert list(manager._sessions.values()) == [busy]


def test_session_does_not_retain_events():
    manager = _manager()
    session = manager.get_session("bacnet", "10.0.0.1", 1)
    for _ in range(1000):
        session.add_event({"request": "81" * 64})

    assert session.event_count == 1000
    assert not hasattr(session, "data")
    assert manager.log_queue.put_nowait.call_count == 1000


def test_log_queue_drops_when_full_and_warns_once(caplog):
    queue = LogQueue(maxsize=2)
    with caplog.at_level(logging.WARNING, logger="conpot.core.session_manager"):
        results = [queue.offer({"n": n}) for n in range(5)]
    assert results == [True, True, False, False, False]
    assert queue.qsize() == 2
    assert queue.dropped == 3
    assert [r.message for r in caplog.records].count(
        "Log queue full (2 events), dropping session events (1 dropped so far)"
    ) == 1


def test_session_manager_log_queue_is_bounded():
    assert SessionManager().log_queue.maxsize == MAX_LOG_QUEUE


def test_events_from_worker_threads_are_dropped_not_queued_forever():
    """A full queue must not pile up pending puts from handler threads (#707)."""

    async def run():
        loop = asyncio.get_running_loop()
        queue = LogQueue(maxsize=3)
        session = AttackSession(
            "modbus", "10.0.0.1", 1000, "127.0.0.1", 502, queue, loop
        )

        def flood():
            for _ in range(50):
                session.add_event({"type": "NEW_CONNECTION"})

        await asyncio.to_thread(flood)
        # Let the call_soon_threadsafe callbacks run.
        for _ in range(10):
            await asyncio.sleep(0)
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return queue.qsize(), queue.dropped, pending

    size, dropped, pending = asyncio.run(run())
    assert size == 3
    assert dropped == 47
    assert pending == []
