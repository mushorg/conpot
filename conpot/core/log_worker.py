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
    # Default for [session] timeout, in seconds.
    DEFAULT_SESSION_TIMEOUT = 5.0
    # Backoff in seconds before the consumer loop is restarted after a crash.
    RESTART_DELAY = 1.0
    MAX_RESTART_DELAY = 60.0
    # Minimum seconds between repeated prune error logs.
    ERROR_LOG_INTERVAL = 60.0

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
        # Checked once here, not on every prune tick (#712).
        self.session_timeout = self._read_session_timeout(config)

        # A sink that cannot start must not stop conpot or the other sinks
        # (#712). Its error is logged and the sink stays disabled.
        self.sqlite_logger = self._create_sink("sqlite", self._create_sqlite)
        self.json_logger = self._create_sink("json", self._create_json)
        self.friends_feeder = self._create_sink("hpfriends", self._create_hpfriends)
        self.syslog_client = self._create_sink("syslog", self._create_syslog)

        self.enabled = True
        self._stop = asyncio.Event()
        self._last_prune_error = None

    @classmethod
    def _read_session_timeout(cls, config):
        try:
            value = config.get("session", "timeout")
        except configparser.NoSectionError, configparser.NoOptionError:
            return cls.DEFAULT_SESSION_TIMEOUT
        try:
            timeout = float(value)
        except ValueError:
            timeout = None
        if timeout is None or not timeout > 0:
            raise ValueError(
                "[session] timeout must be a positive number of seconds, "
                "not {!r}".format(value)
            )
        return timeout

    def _create_sink(self, name, factory):
        try:
            if not self.config.getboolean(name, "enabled"):
                return None
        except configparser.NoSectionError, configparser.NoOptionError:
            return None
        try:
            return factory()
        except Exception:
            logger.exception("%s logger could not start; it stays disabled", name)
            return None

    def _create_sqlite(self):
        return SQLiteLogger()

    def _create_json(self):
        return JsonLogger(self.config.get("json", "filename"))

    def _create_hpfriends(self):
        config = self.config
        return HPFriendsLogger(
            config.get("hpfriends", "host"),
            config.getint("hpfriends", "port"),
            config.get("hpfriends", "ident"),
            config.get("hpfriends", "secret"),
            ast.literal_eval(config.get("hpfriends", "channels")),
        )

    def _create_syslog(self):
        config = self.config
        return SysLogger(
            config.get("syslog", "host"),
            config.getint("syslog", "port"),
            config.get("syslog", "facility"),
            config.get("syslog", "device"),
            config.get("syslog", "socket"),
        )

    def _process_sessions(self):
        self.session_manager.prune_sessions(self.session_timeout)

    def _prune(self, loop):
        # An error here must not end the consumer loop (#712). The prune runs
        # every PRUNE_INTERVAL, so log a repeated error only now and then.
        try:
            self._process_sessions()
        except Exception:
            now = loop.time()
            if (
                self._last_prune_error is None
                or now - self._last_prune_error >= self.ERROR_LOG_INTERVAL
            ):
                self._last_prune_error = now
                logger.exception("Failed to prune idle sessions")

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
            await self._supervise(loop, executor)
        finally:
            executor.shutdown(wait=False)

    async def _supervise(self, loop, executor):
        """Restart the consumer loop after a crash instead of dying (#712).

        A dead LogWorker task stops the whole honeypot, so only cancellation
        or stop() may end it.
        """
        delay = self.RESTART_DELAY
        while self.enabled and not self._stop.is_set():
            started = loop.time()
            try:
                await self._consume(loop, executor)
                return
            except Exception:
                # A loop that ran for a while before it failed starts over at
                # the shortest delay.
                if loop.time() - started >= self.MAX_RESTART_DELAY:
                    delay = self.RESTART_DELAY
                logger.exception("LogWorker crashed; restarting in %.1fs", delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.MAX_RESTART_DELAY)

    async def _consume(self, loop, executor):
        next_prune = loop.time() + self.PRUNE_INTERVAL
        while self.enabled and not self._stop.is_set():
            # Prune on a fixed schedule. Waiting for an idle queue would let
            # any steady trickle of events stop pruning forever.
            if loop.time() >= next_prune:
                self._prune(loop)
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
