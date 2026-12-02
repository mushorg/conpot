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


class SQLiteLogger(object):
    # Seconds SQLite waits on a locked database before raising OperationalError.
    BUSY_TIMEOUT = 5.0
    # Minimum seconds between OperationalError warnings.
    WARNING_INTERVAL = 60.0

    def _chown_db(self, path, uid_name="nobody", gid_name="nogroup"):
        if path == ":memory:":
            return
        db_dir = os.path.dirname(path)
        if not db_dir:
            return
        os.makedirs(db_dir, exist_ok=True)
        if (
            pwd is None
            or grp is None
            or not hasattr(os, "chown")
            or not hasattr(os, "getuid")
            or os.getuid() != 0
        ):
            return
        try:
            wanted_uid = pwd.getpwnam(uid_name)[2]
            # special handling for os x. (getgrname has trouble with gid below 0)
            if platform.mac_ver()[0]:
                wanted_gid = -2
            else:
                wanted_gid = grp.getgrnam(gid_name)[2]
            os.chown(db_dir, wanted_uid, wanted_gid)
        except PermissionError, KeyError, OSError:
            logger.debug("Could not chown SQLite directory %s", db_dir, exc_info=True)

    def __init__(self, db_path="logs/conpot.db", timeout=None):
        if timeout is None:
            timeout = self.BUSY_TIMEOUT
        self.db_path = db_path
        self._lock = threading.Lock()
        self._last_warning = None
        self._suppressed_warnings = 0
        self._chown_db(db_path)
        # LogWorker constructs sinks on the startup thread and dispatches writes
        # on its dedicated log-worker thread (#708).
        self.conn = sqlite3.connect(
            db_path,
            timeout=timeout,
            check_same_thread=False,
        )
        self._create_db()
        self._migrate_db()

    def close(self):
        with self._lock:
            self.conn.close()

    def _rollback(self):
        try:
            self.conn.rollback()
        except sqlite3.Error:
            pass

    def _warn_operational_error(self, exc):
        now = time.monotonic()
        if (
            self._last_warning is None
            or now - self._last_warning >= self.WARNING_INTERVAL
        ):
            suppressed = self._suppressed_warnings
            self._last_warning = now
            self._suppressed_warnings = 0
            if suppressed:
                logger.warning(
                    "SQLite logger failed to write event (%d similar errors suppressed): %s",
                    suppressed,
                    exc,
                )
            else:
                logger.warning("SQLite logger failed to write event: %s", exc)
        else:
            self._suppressed_warnings += 1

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

        event_json = json.dumps(event, default=json_default)
        params = (
            str(session_id),
            remote,
            protocol,
            str(request) if request is not None else None,
            str(response) if response is not None else None,
            event_type,
            event_json,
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
                return cursor.lastrowid
            except sqlite3.OperationalError as exc:
                self._rollback()
                self._warn_operational_error(exc)
                return None
