# Copyright (C) 2014 Johnny Vestergaard <jkv@unixcluster.dk>
# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import asyncio
import logging
import time

from collections import OrderedDict

from conpot.core.attack_session import AttackSession

logger = logging.getLogger(__name__)

# Upper bound on session events waiting for the LogWorker. Events carry
# attacker data, and the sinks can be slower than a flood (#707).
MAX_LOG_QUEUE = 10000
# Minimum seconds between "log queue full" warnings.
_DROP_WARNING_INTERVAL = 60.0


class LogQueue(asyncio.Queue):
    """Bounded event queue that drops new events when it is full.

    Call ``offer`` from the event loop thread only.
    """

    def __init__(self, maxsize=MAX_LOG_QUEUE):
        super().__init__(maxsize)
        self.dropped = 0
        self._last_drop_warning = None

    def offer(self, item):
        """Queue item without waiting. Return False if it was dropped."""
        try:
            self.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            now = time.monotonic()
            if (
                self._last_drop_warning is None
                or now - self._last_drop_warning >= _DROP_WARNING_INTERVAL
            ):
                self._last_drop_warning = now
                logger.warning(
                    "Log queue full (%d events), dropping session events "
                    "(%d dropped so far)",
                    self.maxsize,
                    self.dropped,
                )
            return False


# one instance only
class SessionManager:
    # Upper bound on live sessions. Sources are spoofable for UDP protocols,
    # so without a cap an attacker controls how much memory the store uses.
    MAX_SESSIONS = 10000

    def __init__(self):
        # (protocol, source_ip) -> AttackSession, least recently used first.
        self._sessions = OrderedDict()
        self.log_queue = LogQueue()
        self._loop = None

    def attach_event_loop(self, loop):
        """Bind the supervisor / test event loop used for thread-safe puts."""
        self._loop = loop

    def _find_sessions(self, protocol, source_ip):
        key = (protocol, source_ip)
        session = self._sessions.get(key)
        if session is not None:
            self._sessions.move_to_end(key)
        return session

    def get_session(
        self,
        protocol,
        source_ip,
        source_port,
        destination_ip=None,
        destination_port=None,
    ):
        """Return the live session for (protocol, source_ip), or create one.

        ``destination_ip`` may be a zero-argument callable. It is only called
        when a new session is created, so per-packet callers can defer an
        expensive lookup such as ``get_interface_ip``.
        """
        attack_session = self._find_sessions(protocol, source_ip)
        if attack_session is None:
            if callable(destination_ip):
                destination_ip = destination_ip()
            attack_session = AttackSession(
                protocol,
                source_ip,
                source_port,
                destination_ip,
                destination_port,
                self.log_queue,
                self._loop,
            )
            self._sessions[(protocol, source_ip)] = attack_session
            self._evict_overflow()
        return attack_session

    def _evict_overflow(self):
        while len(self._sessions) > self.MAX_SESSIONS:
            _, session = self._sessions.popitem(last=False)
            logger.debug("Session store full, evicting %s", session.id)
            session.set_ended()

    def prune_sessions(self, timeout):
        """End and drop sessions idle for at least ``timeout`` seconds."""
        now = time.monotonic()
        expired = [
            key
            for key, session in self._sessions.items()
            if now - session.last_activity >= timeout
        ]
        for key in expired:
            session = self._sessions.pop(key)
            logger.debug("Session timed out: %s", session.id)
            session.set_ended()
        if expired:
            logger.info("Pruned %d idle sessions", len(expired))
        return len(expired)

    def delete_session(self, id):
        for key, session in self._sessions.items():
            if session.id == id:
                del self._sessions[key]
                break

    def purge_sessions(self):
        self._sessions = OrderedDict()
        self.log_queue = LogQueue()
