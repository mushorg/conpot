# Copyright (C) 2013 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.


import json
import logging
import os
import platform
import sqlite3
import threading
import time

try:
    import grp
    import pwd
except ImportError:
    grp = None
    pwd = None

from .helpers import json_default

logger = logging.getLogger(__name__)

_BUSY_CODES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _is_busy(exc):
    # Extended result codes keep the primary code in the low byte.
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in _BUSY_CODES


class SQLiteLogger(object):
    # Seconds a write waits for a lock held by another connection. All sinks
    # share one log-worker thread, so keep this short: a long wait here
    # delays the JSON, syslog and hpfeeds sinks too.
    BUSY_TIMEOUT = 0.25
    # Minimum seconds between "database is locked" warnings.
    WARNING_INTERVAL = 60.0

    def _chown_db(self, path, uid_name="nobody", gid_name="nogroup"):
        db_dir = os.path.dirname(path)
        if not db_dir:
            return
        os.makedirs(db_dir, exist_ok=True)
        # Only root can give the directory away. A non-root conpot (as in the
        # Docker image) already owns what it creates (#711).
        if pwd is None or grp is None or not hasattr(os, "getuid"):
            return
        if os.getuid() != 0:
            return
        try:
            # TODO: Have this in a central place
            wanted_uid = pwd.getpwnam(uid_name)[2]
            # special handling for os x. (getgrname has trouble with gid below 0)
            if platform.mac_ver()[0]:
                wanted_gid = -2
            else:
                wanted_gid = grp.getgrnam(gid_name)[2]
            os.chown(db_dir, wanted_uid, wanted_gid)
        except KeyError, OSError:
            logger.warning(
                "Could not chown %s to %s:%s", db_dir, uid_name, gid_name, exc_info=True
            )

    def __init__(self, db_path="logs/conpot.db", timeout=None):
        if timeout is None:
            timeout = self.BUSY_TIMEOUT
        self.db_path = db_path
        self._lock = threading.Lock()
        self._last_busy_warning = None
        self._busy_suppressed = 0
        self._chown_db(db_path)
        # LogWorker creates the sinks on the startup thread and writes from
        # its log-worker thread (#711). self._lock serialises access.
        self.conn = sqlite3.connect(db_path, timeout=timeout, check_same_thread=False)
        self._enable_wal()
        self._create_db()
        self._migrate_db()

    def _enable_wal(self):
        # With WAL, readers (for example an analyst querying conpot.db) do not
        # block the writer. Some file systems do not support it; then SQLite
        # keeps its default journal.
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            logger.debug("SQLite WAL mode not available for %s", self.db_path)

    def close(self):
        with self._lock:
            self.conn.close()

    def _create_db(self):
        cursor = self.conn.cursor()
        cursor.execute("""CREATE TABLE IF NOT EXISTS events
            (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                remote TEXT,
                protocol TEXT,
                request TEXT,
                response TEXT,
                event_type TEXT,
                event_json TEXT
            )""")
        self.conn.commit()

    def _migrate_db(self):
        cursor = self.conn.cursor()
        cursor.execute("PRAGMA table_info(events)")
        columns = {row[1] for row in cursor.fetchall()}
        if "event_type" not in columns:
            cursor.execute("ALTER TABLE events ADD COLUMN event_type TEXT")
        if "event_json" not in columns:
            cursor.execute("ALTER TABLE events ADD COLUMN event_json TEXT")
        self.conn.commit()

    def _rollback(self):
        try:
            self.conn.rollback()
        except sqlite3.Error:
            pass

    def _report_busy(self, exc):
        now = time.monotonic()
        if (
            self._last_busy_warning is not None
            and now - self._last_busy_warning < self.WARNING_INTERVAL
        ):
            self._busy_suppressed += 1
            return
        suppressed = self._busy_suppressed
        self._last_busy_warning = now
        self._busy_suppressed = 0
        if suppressed:
            logger.warning(
                "SQLite logger dropped event: %s (%d more dropped since last warning)",
                exc,
                suppressed,
            )
        else:
            logger.warning("SQLite logger dropped event: %s", exc)

    def _report_recovered(self):
        if self._last_busy_warning is None:
            return
        logger.info(
            "SQLite logger writes again (%d more events dropped since last warning)",
            self._busy_suppressed,
        )
        self._last_busy_warning = None
        self._busy_suppressed = 0

    def log(self, event):
        session_id = event.get("session_id") or event.get("id")
        protocol = event.get("protocol") or event.get("data_type")
        src_ip = event.get("src_ip")
        src_port = event.get("src_port")
        if src_ip is None and "remote" in event:
            src_ip, src_port = event["remote"][0], event["remote"][1]
        remote = "('%s', %s)" % (src_ip, src_port)

        request = event.get("request")
        response = event.get("response")
        if request is None and isinstance(event.get("data"), dict):
            request = event["data"].get("request")
        if response is None and isinstance(event.get("data"), dict):
            response = event["data"].get("response")

        event_type = event.get("event_type")
        if event_type is None and isinstance(event.get("data"), dict):
            event_type = event["data"].get("type")

        params = (
            str(session_id),
            remote,
            protocol,
            str(request) if request is not None else None,
            str(response) if response is not None else None,
            event_type,
            json.dumps(event, default=json_default),
        )

        with self._lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "INSERT INTO events(session, remote, protocol, request, response, event_type, event_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    params,
                )
                self.conn.commit()
            except sqlite3.DatabaseError as exc:
                # Do not leave a failed transaction open on the shared
                # connection: the next commit() would commit it.
                self._rollback()
                if _is_busy(exc):
                    # Locks are transient; one warning a minute is enough.
                    self._report_busy(exc)
                else:
                    # Read-only, full or corrupt database: report every event.
                    logger.error(
                        "SQLite logger failed to write %s event for session %s: %s",
                        protocol,
                        session_id,
                        exc,
                    )
                return None
            self._report_recovered()
            return cursor.lastrowid
