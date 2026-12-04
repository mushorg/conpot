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
from concurrent.futures import ThreadPoolExecutor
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


class ThreadRecordingHandler:
    def __init__(self):
        self.handled = threading.Event()
        self.thread_name = None

    def handle(self, sock, addr):
        self.thread_name = threading.current_thread().name
        self.handled.set()


class TestExecutorIsolation(unittest.TestCase):
    """Handlers must not depend on the shared default executor (#707)."""

    def test_handler_runs_while_default_executor_is_busy(self):
        async def main():
            loop = asyncio.get_running_loop()
            # A one-thread default executor, kept busy for the whole test.
            default = ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(default)
            release = threading.Event()
            blocker = loop.run_in_executor(None, release.wait, 10)

            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = ThreadRecordingHandler()
            task = asyncio.create_task(
                serve_tcp_sync_handler(
                    "127.0.0.1",
                    0,
                    handler,
                    stop_event=stop,
                    ready_event=ready,
                    name="IsolatedServer",
                )
            )
            await ready.wait()
            # Not asyncio.to_thread: that would need the busy default executor.
            client = socket.create_connection(("127.0.0.1", handler.server_port))
            handled = False
            for _ in range(100):
                if handler.handled.is_set():
                    handled = True
                    break
                await asyncio.sleep(0.02)
            client.close()
            release.set()
            await blocker
            stop.set()
            await task
            return handled, handler.thread_name

        handled, thread_name = asyncio.run(main())
        self.assertTrue(handled, "handler waited for the default executor")
        self.assertTrue(thread_name.startswith("IsolatedServer-worker"))


class IdleReader:
    """Reads until EOF without a socket timeout, like a careless handler."""

    def __init__(self):
        self.returned = threading.Event()

    def handle(self, sock, addr):
        try:
            while sock.recv(1024):
                pass
        except OSError:
            pass
        finally:
            self.returned.set()


class TestConnectionTimeLimit(unittest.TestCase):
    def _serve_idle_client(self, max_connection_time, wait):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = IdleReader()
            task = asyncio.create_task(
                serve_tcp_sync_handler(
                    "127.0.0.1",
                    0,
                    handler,
                    stop_event=stop,
                    ready_event=ready,
                    name="TestServer",
                    max_connection_time=max_connection_time,
                )
            )
            await ready.wait()
            client = await asyncio.to_thread(
                socket.create_connection, ("127.0.0.1", handler.server_port)
            )
            returned = await asyncio.to_thread(handler.returned.wait, wait)
            client.close()
            stop.set()
            await task
            return returned

        return asyncio.run(main())

    def test_idle_connection_is_closed_after_limit(self):
        with self.assertLogs("conpot.utils.asyncio_serve", level="INFO") as logs:
            returned = self._serve_idle_client(0.2, 5)
        self.assertTrue(returned, "idle connection outlived max_connection_time")
        self.assertIn("after 0.2s limit", "\n".join(logs.output))

    def test_no_limit_keeps_connection(self):
        self.assertFalse(self._serve_idle_client(None, 0.5))

    def test_invalid_time_limit_is_rejected(self):
        async def main():
            await serve_tcp_sync_handler(
                "127.0.0.1",
                0,
                object(),
                stop_event=asyncio.Event(),
                max_connection_time=0,
            )

        with self.assertRaises(ValueError):
            asyncio.run(main())


def _ipv6_loopback_available():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


class TestAddressFamily(unittest.TestCase):
    def test_family_from_host(self):
        self.assertEqual(asyncio_serve.address_family("0.0.0.0"), socket.AF_INET)
        self.assertEqual(asyncio_serve.address_family("127.0.0.1"), socket.AF_INET)
        self.assertEqual(asyncio_serve.address_family(""), socket.AF_INET)
        self.assertEqual(asyncio_serve.address_family("localhost"), socket.AF_INET)
        self.assertEqual(asyncio_serve.address_family("::"), socket.AF_INET6)
        self.assertEqual(asyncio_serve.address_family("::1"), socket.AF_INET6)
        self.assertEqual(asyncio_serve.address_family("2001:db8::10"), socket.AF_INET6)


async def _wait_ready(task, ready):
    waiter = asyncio.ensure_future(ready.wait())
    done, _pending = await asyncio.wait(
        {task, waiter}, timeout=5, return_when=asyncio.FIRST_COMPLETED
    )
    waiter.cancel()
    if task in done:
        task.result()
    if not ready.is_set():
        raise TimeoutError("server did not start")


@unittest.skipUnless(_ipv6_loopback_available(), "IPv6 loopback not available")
class TestIPv6Listeners(unittest.TestCase):
    def _tcp_connect(self, host, connect_host):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = RecordingHandler()
            task = asyncio.create_task(
                serve_tcp_sync_handler(
                    host,
                    0,
                    handler,
                    stop_event=stop,
                    ready_event=ready,
                    name="TestServer",
                )
            )
            await _wait_ready(task, ready)
            await asyncio.to_thread(
                lambda: socket.create_connection(
                    (connect_host, handler.server_port), timeout=2
                ).close()
            )
            handled = await asyncio.to_thread(handler.handled.wait, 2)
            stop.set()
            await task
            return handler, handled

        return asyncio.run(main())

    def test_tcp_ipv6_literal(self):
        handler, handled = self._tcp_connect("::1", "::1")
        self.assertTrue(handled)
        self.assertEqual(handler.server_host, "::1")

    def test_tcp_unspecified_ipv6_accepts_ipv4(self):
        _handler, handled = self._tcp_connect("::", "127.0.0.1")
        self.assertTrue(handled)

    def test_udp_ipv6_literal(self):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = RecordingHandler()
            task = asyncio.create_task(
                asyncio_serve.serve_udp_datagram(
                    "::1",
                    0,
                    handler,
                    stop_event=stop,
                    ready_event=ready,
                    name="TestUDP",
                )
            )
            await _wait_ready(task, ready)
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as client:
                client.sendto(b"ping", ("::1", handler.server_port))
            handled = await asyncio.to_thread(handler.handled.wait, 2)
            stop.set()
            await task
            return handler, handled

        handler, handled = asyncio.run(main())
        self.assertTrue(handled)
        self.assertEqual(handler.server_host, "::1")


class TestNormalizePeer(unittest.TestCase):
    def test_mapped_ipv4_becomes_ipv4(self):
        self.assertEqual(
            asyncio_serve.normalize_peer(("::ffff:203.0.113.5", 4000, 0, 0)),
            ("203.0.113.5", 4000),
        )

    def test_ipv4_is_unchanged(self):
        self.assertEqual(
            asyncio_serve.normalize_peer(("203.0.113.5", 4000)), ("203.0.113.5", 4000)
        )

    def test_ipv6_is_host_and_port(self):
        self.assertEqual(
            asyncio_serve.normalize_peer(("2001:db8::5", 4000, 0, 0)),
            ("2001:db8::5", 4000),
        )

    def test_link_local_keeps_scope(self):
        self.assertEqual(
            asyncio_serve.normalize_peer(("fe80::5", 4000, 0, 3)),
            ("fe80::5%3", 4000),
        )
        self.assertEqual(
            asyncio_serve.normalize_peer(("fe80::5%eth0", 4000, 0, 3)),
            ("fe80::5%eth0", 4000),
        )


class PeerRecordingHandler:
    def __init__(self):
        self.peer = None
        self.handled = threading.Event()

    def handle(self, sock, addr):
        self.peer = addr
        self.handled.set()


class EchoDatagramHandler:
    def __init__(self):
        self.peer = None

    def handle(self, data, addr):
        self.peer = addr
        self.server.sendto(b"facade:" + data, addr)
        self.server.socket.sendto(b"socket:" + data, addr)


@unittest.skipUnless(_ipv6_loopback_available(), "IPv6 loopback not available")
class TestDualStackPeers(unittest.TestCase):
    def test_tcp_ipv4_peer_is_unmapped(self):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = PeerRecordingHandler()
            task = asyncio.create_task(
                serve_tcp_sync_handler(
                    "::", 0, handler, stop_event=stop, ready_event=ready
                )
            )
            await _wait_ready(task, ready)
            client = await asyncio.to_thread(
                socket.create_connection, ("127.0.0.1", handler.server_port), 2
            )
            local_port = client.getsockname()[1]
            await asyncio.to_thread(handler.handled.wait, 2)
            client.close()
            stop.set()
            await task
            return handler.peer, local_port

        peer, local_port = asyncio.run(main())
        self.assertEqual(peer, ("127.0.0.1", local_port))

    def test_udp_ipv4_peer_is_unmapped_and_gets_replies(self):
        async def main():
            stop = asyncio.Event()
            ready = asyncio.Event()
            handler = EchoDatagramHandler()
            task = asyncio.create_task(
                asyncio_serve.serve_udp_datagram(
                    "::", 0, handler, stop_event=stop, ready_event=ready
                )
            )
            await _wait_ready(task, ready)

            def exchange():
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                    client.settimeout(2)
                    client.bind(("127.0.0.1", 0))
                    client.sendto(b"ping", ("127.0.0.1", handler.server_port))
                    replies = {client.recvfrom(64)[0], client.recvfrom(64)[0]}
                    return replies, client.getsockname()[1]

            replies, local_port = await asyncio.to_thread(exchange)
            stop.set()
            await task
            return handler.peer, replies, local_port

        peer, replies, local_port = asyncio.run(main())
        self.assertEqual(peer, ("127.0.0.1", local_port))
        self.assertEqual(replies, {b"facade:ping", b"socket:ping"})
