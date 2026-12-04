# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import contextlib
import json
import logging
import sqlite3
import threading
from unittest import mock

import conpot.core.loggers.sqlite_log as sqlite_log_mod
from conpot.core.loggers.event import SCHEMA_VERSION
from conpot.core.loggers.sqlite_log import SQLiteLogger
from conpot.core.loggers.syslog import SysLogger


def _v1_event(**overrides):
    event = {
        "schema_version": SCHEMA_VERSION,
        "sensorid": "default",
        "template": "default",
        "conpot_version": "0.6.0",
        "session_id": "abc-123",
        "protocol": "modbus",
        "session_time": "2000-01-01T00:00:00+00:00",
        "event_time": "2000-01-01T00:00:01+00:00",
        "src_ip": "1.2.3.4",
        "src_port": 1111,
        "dst_ip": "5.6.7.8",
        "dst_port": 502,
        "public_ip": "9.9.9.9",
        "event_type": "NEW_CONNECTION",
        "request": "ping",
        "response": "pong",
        "data": {"slave_id": 1},
    }
    event.update(overrides)
    return event


def _rows(db_path, query):
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(query).fetchall()


def _sqlite_records(caplog, level):
    return [
        r
        for r in caplog.records
        if r.name == "conpot.core.loggers.sqlite_log" and r.levelno == level
    ]


def test_sqlite_logger_stores_event_type_and_json(tmp_path):
    db_path = str(tmp_path / "logs" / "conpot.db")

    logger = SQLiteLogger(db_path=db_path)
    try:
        assert logger.log(_v1_event()) == 1
    finally:
        logger.close()

    row = _rows(
        db_path,
        "SELECT session, remote, protocol, request, response, event_type, event_json "
        "FROM events WHERE id = 1",
    )[0]
    assert row[0] == "abc-123"
    assert "1.2.3.4" in row[1]
    assert row[2] == "modbus"
    assert row[3] == "ping"
    assert row[4] == "pong"
    assert row[5] == "NEW_CONNECTION"
    stored = json.loads(row[6])
    assert stored["schema_version"] == SCHEMA_VERSION
    assert stored["data"] == {"slave_id": 1}


def test_sqlite_logger_uses_wal_and_short_busy_timeout(tmp_path):
    """Readers must not block the writer, and a lock must not stall all sinks."""
    logger = SQLiteLogger(db_path=str(tmp_path / "conpot.db"))
    try:
        mode = logger.conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy_ms = logger.conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        logger.close()
    assert mode == "wal"
    assert busy_ms == int(SQLiteLogger.BUSY_TIMEOUT * 1000)
    assert SQLiteLogger.BUSY_TIMEOUT <= 0.5


def test_sqlite_logger_writes_from_other_threads(tmp_path):
    """LogWorker creates the sink on one thread and writes from another (#711)."""
    db_path = str(tmp_path / "logs" / "conpot.db")
    logger = SQLiteLogger(db_path=db_path)
    errors = []
    row_ids = []

    def write(prefix, count):
        try:
            for idx in range(count):
                row_ids.append(logger.log(_v1_event(session_id=f"{prefix}-{idx}")))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(f"t{n}", 5)) for n in range(3)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
    finally:
        logger.close()

    assert errors == []
    assert sorted(row_ids) == list(range(1, 16))
    sessions = {row[0] for row in _rows(db_path, "SELECT session FROM events")}
    assert sessions == {f"t{n}-{idx}" for n in range(3) for idx in range(5)}


def test_sqlite_logger_non_root_skips_chown(tmp_path, monkeypatch):
    """The non-root Docker user must not try to chown at startup (#711)."""
    fake_pwd = mock.Mock()
    fake_grp = mock.Mock()
    fake_chown = mock.Mock()
    monkeypatch.setattr(sqlite_log_mod, "pwd", fake_pwd)
    monkeypatch.setattr(sqlite_log_mod, "grp", fake_grp)
    monkeypatch.setattr(sqlite_log_mod.os, "getuid", lambda: 1000)
    monkeypatch.setattr(sqlite_log_mod.os, "chown", fake_chown)

    db_path = str(tmp_path / "nested" / "logs" / "conpot.db")
    logger = SQLiteLogger(db_path=db_path)
    try:
        assert logger.log(_v1_event()) == 1
    finally:
        logger.close()

    fake_chown.assert_not_called()
    fake_pwd.getpwnam.assert_not_called()
    fake_grp.getgrnam.assert_not_called()


def test_sqlite_logger_root_ignores_chown_errors(tmp_path, monkeypatch):
    """Root without CAP_CHOWN, or without a nogroup group, must still start."""
    monkeypatch.setattr(sqlite_log_mod.os, "getuid", lambda: 0)
    monkeypatch.setattr(
        sqlite_log_mod.platform, "mac_ver", lambda: ("", ("", "", ""), "")
    )
    fake_pwd = mock.Mock()
    fake_pwd.getpwnam.return_value = ("nobody", "x", 65534)
    fake_grp = mock.Mock()
    fake_grp.getgrnam.return_value = ("nogroup", "x", 65534)
    fake_chown = mock.Mock(side_effect=PermissionError("Operation not permitted"))
    monkeypatch.setattr(sqlite_log_mod, "pwd", fake_pwd)
    monkeypatch.setattr(sqlite_log_mod, "grp", fake_grp)
    monkeypatch.setattr(sqlite_log_mod.os, "chown", fake_chown)

    logger = SQLiteLogger(db_path=str(tmp_path / "perm" / "conpot.db"))
    logger.close()
    fake_chown.assert_called_once_with(str(tmp_path / "perm"), 65534, 65534)

    fake_grp.getgrnam.side_effect = KeyError("getgrnam(): name not found")
    fake_chown.reset_mock()
    logger = SQLiteLogger(db_path=str(tmp_path / "nogroup" / "conpot.db"))
    logger.close()
    fake_chown.assert_not_called()


def test_sqlite_logger_rate_limits_locked_database(tmp_path, caplog):
    """A locked database drops events with one warning, then reports recovery."""
    db_path = str(tmp_path / "conpot.db")
    logger = SQLiteLogger(db_path=db_path, timeout=0.01)
    blocker = sqlite3.connect(db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        with caplog.at_level(logging.INFO, logger="conpot.core.loggers.sqlite_log"):
            for idx in range(5):
                assert logger.log(_v1_event(session_id=f"dropped-{idx}")) is None
            warnings = _sqlite_records(caplog, logging.WARNING)
            assert len(warnings) == 1
            assert "database is locked" in warnings[0].getMessage()
            assert warnings[0].exc_info is None

            # After the interval the next warning carries the suppressed count.
            logger._last_busy_warning -= logger.WARNING_INTERVAL
            assert logger.log(_v1_event(session_id="dropped-5")) is None
            warnings = _sqlite_records(caplog, logging.WARNING)
            assert len(warnings) == 2
            assert "4 more dropped" in warnings[1].getMessage()

            # One more drop, then the lock goes away: the count is not lost.
            assert logger.log(_v1_event(session_id="dropped-6")) is None
            blocker.execute("COMMIT")
            assert not logger.conn.in_transaction
            assert logger.log(_v1_event(session_id="recovered")) == 1
            infos = _sqlite_records(caplog, logging.INFO)
            assert len(infos) == 1
            assert "1 more events dropped" in infos[0].getMessage()
            assert logger._last_busy_warning is None
    finally:
        blocker.close()
        logger.close()

    assert _rows(db_path, "SELECT session FROM events") == [("recovered",)]


def test_sqlite_logger_reports_other_errors_every_time(tmp_path, caplog):
    """Non-lock errors are not rate-limited and leave no open transaction."""
    db_path = str(tmp_path / "conpot.db")
    logger = SQLiteLogger(db_path=db_path)
    logger.conn.execute(
        "CREATE TRIGGER reject BEFORE INSERT ON events "
        "WHEN NEW.session LIKE 'bad%' BEGIN SELECT RAISE(ABORT, 'rejected'); END"
    )
    logger.conn.commit()
    try:
        with caplog.at_level(logging.WARNING, logger="conpot.core.loggers.sqlite_log"):
            assert logger.log(_v1_event(session_id="bad-1")) is None
            assert not logger.conn.in_transaction
            assert logger.log(_v1_event(session_id="bad-2")) is None
        errors = _sqlite_records(caplog, logging.ERROR)
        assert len(errors) == 2
        assert all("rejected" in r.getMessage() for r in errors)
        assert _sqlite_records(caplog, logging.WARNING) == []
        assert logger.log(_v1_event(session_id="good")) is not None
    finally:
        logger.close()

    assert _rows(db_path, "SELECT session FROM events") == [("good",)]


def test_syslog_logger_emits_json_line():
    handler = mock.Mock()
    handler.level = logging.INFO

    with mock.patch("conpot.core.loggers.syslog.SysLogHandler", return_value=handler):
        syslog = SysLogger(
            host="localhost",
            port=514,
            facility="local0",
            logdevice="/dev/log",
            logsocket="udp",
        )

    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    capture = Capture()
    capture.setLevel(logging.INFO)
    syslog.logger.handlers = [capture]
    syslog.log(_v1_event())

    assert len(records) == 1
    payload = json.loads(records[0].getMessage())
    assert payload["session_id"] == "abc-123"
    assert payload["protocol"] == "modbus"
    assert payload["schema_version"] == SCHEMA_VERSION
