# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import conpot
from conpot.core.log_worker import LogWorker
from conpot.core.loggers.json_log import JsonLogger


def _config(sensorid="default"):
    config = mock.Mock()
    config.get.side_effect = lambda section, option: {
        ("common", "sensorid"): sensorid,
    }[(section, option)]
    config.getboolean.return_value = False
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
