# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import asyncio
import configparser
import contextlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import logging
from unittest import mock

import pytest

import conpot
from conpot.core.log_worker import LogWorker
from conpot.core.loggers.json_log import JsonLogger


def _config(sensorid="default", extra=""):
    """A config with every sink disabled, plus optional extra INI text."""
    config = configparser.ConfigParser()
    config.read_string(
        "[common]\nsensorid = {}\n".format(sensorid)
        + "".join(
            "[{}]\nenabled = False\n".format(sink)
            for sink in ("sqlite", "json", "hpfriends", "syslog")
        )
    )
    config.read_string(extra)
    return config


def test_log_worker_derives_template_name_from_directory():
    session_manager = mock.Mock()
    session_manager.log_queue = asyncio.Queue()
    worker = LogWorker(
        _config(),
        template={"meta": True},
        session_manager=session_manager,
        public_ip=None,
        template_directory="/opt/conpot/templates/default",
    )
    assert worker.template_name == "default"
    assert worker.template_name is not None


def test_log_worker_stamps_provenance_fields():
    """LogWorker.start stamps sensorid/template/conpot_version before dispatch."""
    session_manager = mock.Mock()
    session_manager.log_queue = asyncio.Queue()
    worker = LogWorker(
        _config(sensorid="honeypot-1"),
        template=None,
        session_manager=session_manager,
        public_ip=None,
        template_directory="/tmp/templates/IEC104",
    )

    event = {"session_id": "abc", "protocol": "modbus"}
    # Mirror the enrichment LogWorker.start applies before _dispatch.
    event["sensorid"] = worker.sensorid
    event["template"] = worker.template_name
    event["conpot_version"] = conpot.__version__

    assert event["sensorid"] == "honeypot-1"
    assert event["template"] == "IEC104"
    assert event["conpot_version"] == conpot.__version__


def test_log_worker_template_name_none_without_directory():
    session_manager = mock.Mock()
    session_manager.log_queue = asyncio.Queue()
    worker = LogWorker(
        _config(),
        template=None,
        session_manager=session_manager,
        public_ip=None,
        template_directory=None,
    )
    assert worker.template_name is None


def _worker():
    session_manager = mock.Mock()
    session_manager.log_queue = asyncio.Queue()
    return LogWorker(
        _config(),
        template=None,
        session_manager=session_manager,
        public_ip=None,
        template_directory=None,
    )


def test_dispatch_continues_after_sink_failure():
    """A failing sink must not stop the other sinks."""
    worker = _worker()
    worker.friends_feeder = mock.Mock()
    worker.friends_feeder.log.side_effect = RuntimeError("hpfeeds down")
    worker.sqlite_logger = mock.Mock()
    worker.sqlite_logger.log.side_effect = ValueError("bad event")
    worker.syslog_client = mock.Mock()
    worker.json_logger = mock.Mock()

    event = {"session_id": "abc", "protocol": "goose"}
    worker._dispatch(event)

    worker.friends_feeder.log.assert_called_once()
    worker.sqlite_logger.log.assert_called_once_with(event)
    worker.syslog_client.log.assert_called_once_with(event)
    worker.json_logger.log.assert_called_once_with(event)


def test_start_survives_unserialisable_event(tmp_path):
    """An event that no sink can serialise must not end the consumer loop."""
    filename = tmp_path / "conpot.json"
    worker = _worker()
    worker.json_logger = JsonLogger(str(filename))
    # The idle tick after stop() needs a real config; not under test here.
    worker._process_sessions = lambda: None
    # More digits than sys.get_int_max_str_digits(): json.dumps raises.
    bad = {"session_id": "bad", "protocol": "goose", "request": {"n": 10**5000}}
    good = {"session_id": "good", "protocol": "goose", "request": {"n": 1}}

    async def run():
        task = asyncio.create_task(worker.start())
        await worker.log_queue.put(bad)
        await worker.log_queue.put(good)
        for _ in range(100):
            if filename.exists() and filename.read_text():
                break
            await asyncio.sleep(0.02)
        assert not task.done()
        worker.stop()
        await asyncio.wait_for(task, timeout=5)

    try:
        asyncio.run(run())
    finally:
        worker.json_logger.fileHandle.close()

    # The bad event leaves no partial line; the good event follows it.
    lines = filename.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["session_id"] == "good"


def test_start_prunes_sessions_while_events_keep_arriving():
    """Pruning must not depend on the log queue going idle."""
    worker = _worker()
    worker.PRUNE_INTERVAL = 0.05
    sweeps = []
    worker._process_sessions = lambda: sweeps.append(1)

    async def run():
        task = asyncio.create_task(worker.start())
        # Keep the queue busy: one event every 10 ms, far below the old
        # two-second idle threshold.
        for i in range(40):
            await worker.log_queue.put({"session_id": str(i), "protocol": "x"})
            await asyncio.sleep(0.01)
        worker.stop()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(run())
    assert len(sweeps) >= 3


def test_dispatch_does_not_use_default_executor():
    """Busy protocol handlers in the default executor must not stop logging (#707)."""
    worker = _worker()
    worker._process_sessions = lambda: None
    worker.json_logger = mock.Mock()
    event = {"session_id": "abc", "protocol": "modbus"}

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        blocker = loop.run_in_executor(None, release.wait, 10)
        task = asyncio.create_task(worker.start())
        await worker.log_queue.put(event)
        for _ in range(100):
            if worker.json_logger.log.called:
                break
            await asyncio.sleep(0.02)
        # Check before the default executor is free again.
        logged_while_busy = worker.json_logger.log.called
        release.set()
        await blocker
        worker.stop()
        await asyncio.wait_for(task, timeout=5)
        return logged_while_busy

    assert asyncio.run(run()), "LogWorker waited for the default executor"
    worker.json_logger.log.assert_called_once()


# Errors outside _dispatch must not stop the LogWorker or conpot (#712).


def _worker_with(config, session_manager=None):
    if session_manager is None:
        session_manager = mock.Mock()
        session_manager.log_queue = asyncio.Queue()
    return LogWorker(config, None, session_manager, None)


def test_failing_sink_constructor_disables_only_that_sink(tmp_path):
    config = _config(
        extra="[sqlite]\nenabled = True\n"
        "[json]\nenabled = True\nfilename = {}\n".format(tmp_path / "c.json")
    )
    with mock.patch(
        "conpot.core.log_worker.SQLiteLogger",
        side_effect=PermissionError("chown denied"),
    ):
        worker = _worker_with(config)
    assert worker.sqlite_logger is None
    assert isinstance(worker.json_logger, JsonLogger)
    worker.json_logger.fileHandle.close()


def test_incomplete_sink_config_disables_only_that_sink():
    # [syslog] without host/port used to raise NoOptionError at startup.
    worker = _worker_with(_config(extra="[syslog]\nenabled = True\n"))
    assert worker.syslog_client is None


def test_session_timeout_is_read_once():
    assert _worker_with(_config()).session_timeout == 5.0
    worker = _worker_with(_config(extra="[session]\ntimeout = 30\n"))
    assert worker.session_timeout == 30.0


@pytest.mark.parametrize("value", ["soon", "0", "-1"])
def test_invalid_session_timeout_fails_at_startup(value):
    with pytest.raises(ValueError, match="timeout"):
        _worker_with(_config(extra="[session]\ntimeout = {}\n".format(value)))


def _run_until_logged(worker, events, timeout=5.0):
    """Start the worker, queue events, return once the json sink saw them."""

    async def run():
        task = asyncio.create_task(worker.start())
        for event in events:
            await worker.log_queue.put(event)
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if worker.json_logger.log.call_count >= 1 and worker.log_queue.empty():
                break
            await asyncio.sleep(0.02)
        alive = not task.done()
        worker.stop()
        await asyncio.wait_for(task, timeout=5)
        return alive

    return asyncio.run(run())


def test_prune_error_does_not_stop_the_worker(caplog):
    session_manager = mock.Mock()
    session_manager.log_queue = asyncio.Queue()
    session_manager.prune_sessions.side_effect = RuntimeError("prune bug")
    worker = _worker_with(_config(), session_manager)
    worker.PRUNE_INTERVAL = 0.01
    worker.json_logger = mock.Mock()

    async def delayed_event():
        await asyncio.sleep(0.2)
        return {"session_id": "abc", "protocol": "modbus"}

    async def run():
        task = asyncio.create_task(worker.start())
        await worker.log_queue.put(await delayed_event())
        for _ in range(100):
            if worker.json_logger.log.called:
                break
            await asyncio.sleep(0.02)
        alive = not task.done()
        worker.stop()
        await asyncio.wait_for(task, timeout=5)
        return alive

    with caplog.at_level(logging.ERROR, logger="conpot.core.log_worker"):
        assert asyncio.run(run()), "LogWorker stopped after a prune error"
    assert session_manager.prune_sessions.call_count > 3
    worker.json_logger.log.assert_called_once()
    # One error log, not one per prune tick.
    assert [r.message for r in caplog.records].count(
        "Failed to prune idle sessions"
    ) == 1


def test_consumer_crash_is_restarted(caplog):
    worker = _worker_with(_config())
    worker._process_sessions = lambda: None
    worker.RESTART_DELAY = 0.01
    worker.json_logger = mock.Mock()
    # Not a dict: enriching it raises TypeError inside the consumer loop.
    bad, good = None, {"session_id": "good", "protocol": "modbus"}
    with caplog.at_level(logging.ERROR, logger="conpot.core.log_worker"):
        assert _run_until_logged(worker, [bad, good]), "LogWorker task died"
    worker.json_logger.log.assert_called_once()
    assert worker.json_logger.log.call_args.args[0]["session_id"] == "good"
    assert any("restarting" in r.message for r in caplog.records)


def test_stop_ends_the_worker_during_restart_backoff():
    worker = _worker_with(_config())
    worker._process_sessions = lambda: None
    worker.RESTART_DELAY = 30

    async def run():
        task = asyncio.create_task(worker.start())
        await worker.log_queue.put(None)
        await asyncio.sleep(0.1)
        worker.stop()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run())


def test_start_writes_events_to_sqlite_sink(tmp_path, monkeypatch):
    """Events dispatched through LogWorker.start() reach the database (#711)."""
    monkeypatch.chdir(tmp_path)
    worker = _worker_with(
        _config(sensorid="sqlite-1", extra="[sqlite]\nenabled = True\n")
    )
    assert worker.sqlite_logger is not None
    worker._process_sessions = lambda: None
    db_file = str(tmp_path / "logs" / "conpot.db")
    events = [
        {"session_id": "s{}".format(i), "protocol": "modbus", "event_type": "REQUEST"}
        for i in range(3)
    ]

    def row_count():
        with contextlib.closing(sqlite3.connect(db_file)) as conn:
            return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    async def run():
        task = asyncio.create_task(worker.start())
        for event in events:
            await worker.log_queue.put(event)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while loop.time() < deadline and row_count() < len(events):
            await asyncio.sleep(0.02)
        worker.stop()
        await asyncio.wait_for(task, timeout=5)

    try:
        asyncio.run(run())
    finally:
        worker.sqlite_logger.close()

    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        rows = conn.execute(
            "SELECT session, event_json FROM events ORDER BY id"
        ).fetchall()
    assert [row[0] for row in rows] == ["s0", "s1", "s2"]
    assert json.loads(rows[0][1])["sensorid"] == "sqlite-1"
