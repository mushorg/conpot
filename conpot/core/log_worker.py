# Copyright (C) 2014 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import ast
import asyncio
import json
import logging
import os

import configparser
from concurrent.futures import ThreadPoolExecutor

import conpot
from conpot.core.loggers.sqlite_log import SQLiteLogger
from conpot.core.loggers.hpfriends import HPFriendsLogger
from conpot.core.loggers.syslog import SysLogger
from conpot.core.loggers.json_log import JsonLogger
from .loggers.helpers import json_default

logger = logging.getLogger(__name__)


class LogWorker(object):
    # Seconds between idle-session sweeps.
    PRUNE_INTERVAL = 2.0

    def __init__(
        self, config, template, session_manager, public_ip, template_directory=None
    ):
        self.config = config
        self.log_queue = session_manager.log_queue
        self.session_manager = session_manager
        self.sqlite_logger = None
        self.json_logger = None
        self.friends_feeder = None
        self.syslog_client = None
        self.public_ip = public_ip
        self.template = template
        if template_directory:
            self.template_name = os.path.basename(os.path.normpath(template_directory))
        else:
            self.template_name = None
        try:
            self.sensorid = config.get("common", "sensorid")
        except configparser.NoSectionError, configparser.NoOptionError:
            self.sensorid = "default"

        if config.getboolean("sqlite", "enabled"):
            self.sqlite_logger = SQLiteLogger()

        if config.getboolean("json", "enabled"):
            filename = config.get("json", "filename")
            self.json_logger = JsonLogger(filename)

        if config.getboolean("hpfriends", "enabled"):
            host = config.get("hpfriends", "host")
            port = config.getint("hpfriends", "port")
            ident = config.get("hpfriends", "ident")
            secret = config.get("hpfriends", "secret")
            channels = ast.literal_eval(config.get("hpfriends", "channels"))
            try:
                self.friends_feeder = HPFriendsLogger(
                    host, port, ident, secret, channels
                )
            except Exception as e:
                logger.exception(e)
                self.friends_feeder = None

        if config.getboolean("syslog", "enabled"):
            host = config.get("syslog", "host")
            port = config.getint("syslog", "port")
            facility = config.get("syslog", "facility")
            logdevice = config.get("syslog", "device")
            logsocket = config.get("syslog", "socket")
            self.syslog_client = SysLogger(host, port, facility, logdevice, logsocket)

        self.enabled = True
        self._stop = asyncio.Event()

    def _process_sessions(self):
        try:
            session_timeout = self.config.get("session", "timeout")
        except configparser.NoSectionError, configparser.NoOptionError:
            session_timeout = 5
        self.session_manager.prune_sessions(float(session_timeout))

    def _dispatch(self, event):
        if self.public_ip:
            event["public_ip"] = self.public_ip

        sinks = (
            (
                "hpfriends",
                self.friends_feeder,
                lambda s: s.log(json.dumps(event, default=json_default)),
            ),
            ("sqlite", self.sqlite_logger, lambda s: s.log(event)),
            ("syslog", self.syslog_client, lambda s: s.log(event)),
            ("json", self.json_logger, lambda s: s.log(event)),
        )
        # Events carry attacker-controlled data. A sink that cannot handle one
        # event must not stop the other sinks or the LogWorker itself.
        for name, sink, write in sinks:
            if not sink:
                continue
            try:
                write(sink)
            except Exception:
                logger.exception(
                    "%s logger failed to write %s event for session %s",
                    name,
                    event.get("protocol"),
                    event.get("session_id"),
                )

    async def start(self):
        """Async consumer loop (supervisor TaskGroup entrypoint)."""
        self.enabled = True
        self._stop.clear()
        loop = asyncio.get_running_loop()
        # Sinks run on their own thread, not the default executor, so busy
        # protocol handlers cannot stop logging (#707). One worker keeps the
        # events in order.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="log-worker")
        try:
            await self._consume(loop, executor)
        finally:
            executor.shutdown(wait=False)

    async def _consume(self, loop, executor):
        next_prune = loop.time() + self.PRUNE_INTERVAL
        while self.enabled and not self._stop.is_set():
            # Prune on a fixed schedule. Waiting for an idle queue would let
            # any steady trickle of events stop pruning forever.
            if loop.time() >= next_prune:
                self._process_sessions()
                next_prune = loop.time() + self.PRUNE_INTERVAL
            try:
                event = await asyncio.wait_for(
                    self.log_queue.get(), timeout=max(0, next_prune - loop.time())
                )
            except asyncio.TimeoutError:
                continue
            event["sensorid"] = self.sensorid
            event["template"] = self.template_name
            event["conpot_version"] = conpot.__version__
            try:
                await loop.run_in_executor(executor, self._dispatch, event)
            except Exception:
                logger.exception("Failed to dispatch log event")

    def stop(self):
        self.enabled = False
        self._stop.set()
