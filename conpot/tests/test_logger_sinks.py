# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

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


def test_sqlite_logger_stores_event_type_and_json(tmp_path):
    db_path = str(tmp_path / "logs" / "conpot.db")

    logger = SQLiteLogger(db_path=db_path)
    try:
        row_id = logger.log(_v1_event())
        assert row_id == 1

        cursor = logger.conn.cursor()
        cursor.execute(
            "SELECT session, remote, protocol, request, response, event_type, event_json "
            "FROM events WHERE id = 1"
        )
        row = cursor.fetchone()
    finally:
        logger.close()

    assert row[0] == "abc-123"
    assert "1.2.3.4" in row[1]
    assert row[2] == "modbus"
    assert row[3] == "ping"
    assert row[4] == "pong"
    assert row[5] == "NEW_CONNECTION"
    stored = json.loads(row[6])
    assert stored["schema_version"] == SCHEMA_VERSION
    assert stored["data"] == {"slave_id": 1}


def test_sqlite_logger_writes_from_worker_threads(tmp_path):
    """SQLiteLogger created on startup thread must accept writes on worker threads."""
    db_path = str(tmp_path / "logs" / "conpot.db")
    logger = SQLiteLogger(db_path=db_path)
    errors = []
    row_ids = []
    ids_lock = threading.Lock()

    def write_batch(prefix, count):
        try:
            for idx in range(count):
                row_id = logger.log(
                    _v1_event(
                        session_id=f"{prefix}-{idx}",
                        protocol="s7comm",
                        event_type="REQUEST",
                    )
                )
                with ids_lock:
                    row_ids.append(row_id)
        except BaseException as exc:
            errors.append(exc)

    try:
        # Dedicated single worker thread (mirrors LogWorker's log-worker thread).
        single_worker = threading.Thread(target=write_batch, args=("worker", 5))
        single_worker.start()
        single_worker.join(timeout=5)
        assert not single_worker.is_alive()

        # Concurrent worker threads sharing the same logger instance.
        threads = [
            threading.Thread(target=write_batch, args=(f"concurrent-{t}", 4))
            for t in range(3)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
    finally:
        logger.close()

    assert errors == []
    assert len(row_ids) == 17
    assert sorted(row_ids) == list(range(1, 18))

    with sqlite3.connect(db_path) as check_conn:
        rows = check_conn.execute(
            "SELECT session, protocol, event_type, event_json FROM events ORDER BY id"
        ).fetchall()
    assert len(rows) == 17
    sessions = {row[0] for row in rows}
    for idx in range(5):
        assert f"worker-{idx}" in sessions
    for t in range(3):
        for idx in range(4):
            assert f"concurrent-{t}-{idx}" in sessions
    assert all(row[1] == "s7comm" and row[2] == "REQUEST" for row in rows)
    assert json.loads(rows[0][3])["session_id"] == rows[0][0]


def test_sqlite_logger_non_root_skips_chown(tmp_path, monkeypatch):
    """Non-root users must not attempt os.chown during SQLiteLogger startup."""
    fake_pwd = mock.Mock()
    fake_grp = mock.Mock()
    fake_chown = mock.Mock(side_effect=AssertionError("chown must not run as non-root"))

    monkeypatch.setattr(sqlite_log_mod, "pwd", fake_pwd)
    monkeypatch.setattr(sqlite_log_mod, "grp", fake_grp)
    monkeypatch.setattr(sqlite_log_mod.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sqlite_log_mod.os, "chown", fake_chown, raising=False)

    db_path = str(tmp_path / "nested" / "logs" / "conpot.db")
    logger = SQLiteLogger(db_path=db_path)
    try:
        assert logger.log(_v1_event(session_id="non-root-1")) == 1
    finally:
        logger.close()

    fake_chown.assert_not_called()
    fake_pwd.getpwnam.assert_not_called()
    fake_grp.getgrnam.assert_not_called()

    with sqlite3.connect(db_path) as check_conn:
        row = check_conn.execute("SELECT session FROM events WHERE id = 1").fetchone()
    assert row == ("non-root-1",)


def test_sqlite_logger_root_ignores_chown_and_lookup_errors(tmp_path, monkeypatch):
    """PermissionError or missing nobody/nogroup when uid==0 must not stop startup."""
    monkeypatch.setattr(sqlite_log_mod.os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(
        sqlite_log_mod.platform, "mac_ver", lambda: ("", ("", "", ""), "")
    )

    # Case 1: os.chown raises PermissionError (e.g. root in container without CAP_CHOWN).
    fake_pwd = mock.Mock()
    fake_pwd.getpwnam.return_value = ("nobody", "x", 65534)
    fake_grp = mock.Mock()
    fake_grp.getgrnam.return_value = ("nogroup", "x", 65534)
    perm_chown = mock.Mock(side_effect=PermissionError("Operation not permitted"))
    monkeypatch.setattr(sqlite_log_mod, "pwd", fake_pwd)
    monkeypatch.setattr(sqlite_log_mod, "grp", fake_grp)
    monkeypatch.setattr(sqlite_log_mod.os, "chown", perm_chown, raising=False)

    db_path_perm = str(tmp_path / "perm" / "conpot.db")
    logger_perm = SQLiteLogger(db_path=db_path_perm)
    try:
        assert logger_perm.log(_v1_event(session_id="perm-ok")) == 1
    finally:
        logger_perm.close()
    perm_chown.assert_called_once()

    # Case 2: user or group lookup raises KeyError (e.g. minimal image without nogroup).
    missing_grp = mock.Mock()
    missing_grp.getgrnam.side_effect = KeyError("getgrnam(): name not found: 'nogroup'")
    monkeypatch.setattr(sqlite_log_mod, "grp", missing_grp)

    db_path_key = str(tmp_path / "missing_grp" / "conpot.db")
    logger_key = SQLiteLogger(db_path=db_path_key)
    try:
        assert logger_key.log(_v1_event(session_id="key-ok")) == 1
    finally:
        logger_key.close()


def test_sqlite_logger_busy_timeout_and_rate_limited_operational_error(
    tmp_path, caplog
):
    """Locked databases emit a rate-limited warning without tracebacks and recover."""
    default_db_path = str(tmp_path / "default_timeout" / "conpot.db")
    default_logger = SQLiteLogger(db_path=default_db_path)
    try:
        pragma_ms = default_logger.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert pragma_ms == int(SQLiteLogger.BUSY_TIMEOUT * 1000)
    finally:
        default_logger.close()

    db_path = str(tmp_path / "locked" / "conpot.db")
    logger = SQLiteLogger(db_path=db_path, timeout=0.01)
    blocker = sqlite3.connect(db_path, timeout=0.01)
    blocker.isolation_level = None
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        with caplog.at_level(logging.WARNING, logger="conpot.core.loggers.sqlite_log"):
            for idx in range(5):
                result = logger.log(_v1_event(session_id=f"dropped-{idx}"))
                assert result is None

            warnings = [
                r
                for r in caplog.records
                if r.name == "conpot.core.loggers.sqlite_log"
                and r.levelno == logging.WARNING
            ]
            assert len(warnings) == 1
            assert "database is locked" in warnings[0].getMessage()
            assert warnings[0].exc_info is None

            # Advance past the cooldown window: next failure warns with suppressed count.
            logger._last_warning -= logger.WARNING_INTERVAL
            assert logger.log(_v1_event(session_id="dropped-after-window")) is None

            warnings = [
                r
                for r in caplog.records
                if r.name == "conpot.core.loggers.sqlite_log"
                and r.levelno == logging.WARNING
            ]
            assert len(warnings) == 2
            assert "4 similar errors suppressed" in warnings[1].getMessage()
            assert warnings[1].exc_info is None

        # Release the lock and verify failed transaction was rolled back cleanly.
        blocker.execute("COMMIT")
        assert not logger.conn.in_transaction
        recovered_id = logger.log(_v1_event(session_id="recovered-1"))
        assert recovered_id == 1
    finally:
        blocker.close()
        logger.close()

    with sqlite3.connect(db_path) as check_conn:
        rows = check_conn.execute("SELECT session FROM events").fetchall()
    assert rows == [("recovered-1",)]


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
