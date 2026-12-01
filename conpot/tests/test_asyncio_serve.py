# Copyright (C) 2026 MushMush Foundation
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

"""serve_tcp_sync_handler error handling."""

import asyncio
import errno
import socket
import threading
import unittest
from unittest import mock

from conpot.utils import asyncio_serve
from conpot.utils.asyncio_serve import serve_tcp_sync_handler


class RaisingHandler:
    def __init__(self, exc):
        self.exc = exc
        self.done = threading.Event()

    def handle(self, sock, addr):
        try:
            raise self.exc
        finally:
            self.done.set()


def _serve_one_connection(exc):
    async def main():
        stop = asyncio.Event()
        ready = asyncio.Event()
        handler = RaisingHandler(exc)
        task = asyncio.create_task(
            serve_tcp_sync_handler(
                "127.0.0.1",
                0,
                handler,
                stop_event=stop,
                ready_event=ready,
                name="TestServer",
            )
        )
        await ready.wait()
        await asyncio.to_thread(
            lambda: socket.create_connection(("127.0.0.1", handler.server_port)).close()
        )
        await asyncio.to_thread(handler.done.wait, 2)
        await asyncio.sleep(0.1)
        stop.set()
        await task

    asyncio.run(main())


class RecordingHandler:
    def __init__(self):
        self.handled = threading.Event()

    def handle(self, sock, addr):
        self.handled.set()


def _serve_after_accept_errors(errors):
    """Make the first sock_accept calls raise errors, then serve one client.

    Returns True if the client connection reached the handler.
    """

    async def main():
        loop = asyncio.get_running_loop()
        real_sock_accept = loop.sock_accept
        pending = list(errors)

        async def flaky_sock_accept(sock):
            if pending:
                raise pending.pop(0)
            return await real_sock_accept(sock)

        loop.sock_accept = flaky_sock_accept

        stop = asyncio.Event()
        ready = asyncio.Event()
        handler = RecordingHandler()
        task = asyncio.create_task(
            serve_tcp_sync_handler(
                "127.0.0.1",
                0,
                handler,
                stop_event=stop,
                ready_event=ready,
                name="TestServer",
                # A slot leaked on an error path would block this client.
                max_connections=1,
            )
        )
        await ready.wait()
        await asyncio.to_thread(
            lambda: socket.create_connection(("127.0.0.1", handler.server_port)).close()
        )
        handled = await asyncio.to_thread(handler.handled.wait, 5)
        stop.set()
        # Shutdown must not re-raise an accept error.
        await task
        return handled

    with mock.patch.object(asyncio_serve, "ACCEPT_RETRY_DELAY", 0.01):
        return asyncio.run(main())


class TestServeTcpSyncHandler(unittest.TestCase):
    def _log_of_one_connection(self, exc):
        with self.assertLogs("conpot.utils.asyncio_serve", level="INFO") as logs:
            _serve_one_connection(exc)
        return "\n".join(logs.output)

    def test_client_reset_is_not_logged_as_crash(self):
        output = self._log_of_one_connection(BrokenPipeError(32, "Broken pipe"))
        self.assertNotIn("crashed", output)
        self.assertIn("connection closed by", output)

    def test_handler_error_is_logged_as_crash(self):
        output = self._log_of_one_connection(ValueError("handler bug"))
        self.assertIn("connection handler crashed", output)


class TestAcceptLoopErrors(unittest.TestCase):
    """The accept loop must survive accept() errors (#699)."""

    def _assert_survives(self, errors, level):
        with self.assertLogs("conpot.utils.asyncio_serve", level=level) as logs:
            handled = _serve_after_accept_errors(errors)
        self.assertTrue(handled, "listener stopped accepting after accept() error")
        return "\n".join(logs.output)

    def test_descriptor_exhaustion_is_retried(self):
        errors = [
            OSError(errno.EMFILE, "Too many open files"),
            OSError(errno.ENFILE, "Too many open files in system"),
        ]
        output = self._assert_survives(errors, "WARNING")
        self.assertIn("out of system resources", output)
        self.assertNotIn("crashed", output)

    def test_unexpected_accept_error_is_logged_and_retried(self):
        output = self._assert_survives(
            [OSError(errno.EPROTO, "Protocol error")], "ERROR"
        )
        self.assertIn("accept() failed", output)

    def test_aborted_connection_is_skipped(self):
        self.assertTrue(
            _serve_after_accept_errors([ConnectionAbortedError(errno.ECONNABORTED)])
        )


class BlockingHandler:
    """Holds each connection open until release is set."""

    def __init__(self):
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.count = 0
        self.first = threading.Event()
        self.second = threading.Event()

    def handle(self, sock, addr):
        with self.lock:
            self.count += 1
            current = self.count
        if current == 1:
            self.first.set()
            self.release.wait(5)
        else:
            self.second.set()


class TestConnectionLimit(unittest.TestCase):
    """serve_tcp_sync_handler caps open connections per listener (#699)."""

    def test_extra_client_waits_until_a_slot_is_free(self):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = BlockingHandler()
            task = asyncio.create_task(
                serve_tcp_sync_handler(
                    "127.0.0.1",
                    0,
                    handler,
                    stop_event=stop,
                    ready_event=ready,
                    name="TestServer",
                    max_connections=1,
                )
            )
            await ready.wait()
            addr = ("127.0.0.1", handler.server_port)
            first = await asyncio.to_thread(socket.create_connection, addr)
            self.assertTrue(await asyncio.to_thread(handler.first.wait, 5))
            # The kernel completes the handshake, but the server must not
            # accept() it while the only slot is in use.
            second = await asyncio.to_thread(socket.create_connection, addr)
            waited = not await asyncio.to_thread(handler.second.wait, 1)
            handler.release.set()
            served_later = await asyncio.to_thread(handler.second.wait, 5)
            first.close()
            second.close()
            stop.set()
            await task
            return waited, served_later

        with self.assertLogs("conpot.utils.asyncio_serve", level="WARNING") as logs:
            waited, served_later = asyncio.run(main())
        self.assertTrue(waited, "second client was served above the limit")
        self.assertTrue(served_later, "second client was not served after release")
        self.assertIn("reached 1 open connections", "\n".join(logs.output))

    def test_invalid_limit_is_rejected(self):
        async def main():
            await serve_tcp_sync_handler(
                "127.0.0.1",
                0,
                object(),
                stop_event=asyncio.Event(),
                max_connections=0,
            )

        with self.assertRaises(ValueError):
            asyncio.run(main())
