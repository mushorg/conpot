# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

# Shared asyncio TCP/UDP helpers for Conpot protocol servers.
# Sync handle(sock, addr) methods run in a thread-pool executor so existing
# protocol logic stays unchanged; the event loop only owns accept/listen.

from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

logger = logging.getLogger(__name__)

# accept() errnos caused by resource exhaustion (descriptors, buffers, memory).
# Back off and retry, like asyncio's own _accept_connection does for
# start_server listeners, instead of letting the accept loop die (#699).
_ACCEPT_RESOURCE_ERRNOS = frozenset(
    {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM}
)
# Seconds to wait before accept() is tried again after an error.
ACCEPT_RETRY_DELAY = 1.0
# Default cap on open client connections per serve_tcp_sync_handler listener.
# Each open connection holds a descriptor and a worker thread of the
# listener's executor, so idle clients could otherwise exhaust descriptors
# for the whole process (#699).
DEFAULT_MAX_CONNECTIONS = 64
# Default upper bound in seconds on the lifetime of one client connection.
# Handler timeouts bound each recv(), not the connection, so a client that
# sends a byte now and then could otherwise hold a worker forever (#707).
DEFAULT_MAX_CONNECTION_TIME = 600.0
# Minimum seconds between "connection limit reached" warnings per listener.
_LIMIT_WARNING_INTERVAL = 60.0


def address_family(host: str) -> socket.AddressFamily:
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return socket.AF_INET
    return socket.AF_INET6


def _new_socket(host: str, sock_type: socket.SocketKind) -> socket.socket:
    family = address_family(host)
    sock = socket.socket(family, sock_type)
    if family == socket.AF_INET6 and ipaddress.IPv6Address(host).is_unspecified:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    return sock


def normalize_peer(addr):
    if not isinstance(addr, tuple) or len(addr) < 2:
        return addr
    host, port = addr[0], addr[1]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return addr
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return (str(ip.ipv4_mapped), port)
        if len(addr) > 3 and addr[3] and "%" not in host:
            return (f"{host}%{addr[3]}", port)
    return (host, port)


def _reply_addr(sock: socket.socket, addr):
    if sock.family != socket.AF_INET6:
        return addr
    try:
        ip = ipaddress.ip_address(addr[0])
    except ValueError, TypeError, IndexError:
        return addr
    if ip.version == 4:
        return ("::ffff:" + str(ip), addr[1])
    return addr


class _ReplySocket:
    def __init__(self, sock: socket.socket):
        self._sock = sock

    def sendto(self, data, *args):
        *flags, addr = args
        return self._sock.sendto(data, *flags, _reply_addr(self._sock, addr))

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _set_listener_addrs(server_obj, host: str, port: int) -> None:
    """Expose legacy server_host/server_port on server_obj.server."""
    info = getattr(server_obj, "server", None)
    if info is None or not hasattr(info, "server_host"):
        info = SimpleNamespace(server_host=host, server_port=port)
        server_obj.server = info
    else:
        info.server_host = host
        info.server_port = port
    server_obj.server_host = host
    server_obj.server_port = port
    server_obj.host = host
    server_obj.port = port


async def serve_tcp_sync_handler(
    host: str,
    port: int,
    handler_obj,
    *,
    stop_event: asyncio.Event,
    ready_event: asyncio.Event | None = None,
    name: str = "TCPServer",
    ssl_context=None,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    max_connection_time: float | None = DEFAULT_MAX_CONNECTION_TIME,
):
    """Accept TCP connections and run handler_obj.handle(sock, addr) in an executor.

    Client sockets are accepted via ``sock_accept`` and handed exclusively to the
    worker thread (no StreamReader/Writer). Sharing an asyncio transport socket
    with a sync ``recv``/``send`` loop races and resets connections under load.

    At most ``max_connections`` clients are open at once. When the limit is
    reached, the listener stops calling ``accept()`` and new clients wait in the
    kernel listen backlog, where they hold no descriptor in this process.

    Each listener has its own executor with one worker per connection slot, so
    an accepted client always gets a worker at once and one protocol cannot
    starve the others or the shared default executor (#707).

    A connection still open after ``max_connection_time`` seconds is shut down,
    which makes the handler's blocking ``recv`` return. ``None`` disables this.
    """
    if ssl_context is not None:
        raise NotImplementedError(
            "ssl_context is not supported with sock_accept handoff; "
            "use an asyncio TLS protocol server instead"
        )
    if max_connections < 1:
        raise ValueError("max_connections must be at least 1")
    if max_connection_time is not None and max_connection_time <= 0:
        raise ValueError("max_connection_time must be positive or None")

    loop = asyncio.get_running_loop()

    listen_sock = _new_socket(host, socket.SOCK_STREAM)
    listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listen_sock.bind((host, port))
    listen_sock.listen(100)
    listen_sock.setblocking(False)

    bound_host, bound_port = listen_sock.getsockname()[:2]
    _set_listener_addrs(handler_obj, bound_host, bound_port)
    logger.info("%s listening on %s:%s", name, bound_host, bound_port)
    if ready_event is not None:
        ready_event.set()

    client_tasks: set[asyncio.Task] = set()
    # One slot per open client connection, taken before accept().
    slots = asyncio.Semaphore(max_connections)
    # One worker per slot: a handler never waits for a thread.
    executor = ThreadPoolExecutor(
        max_workers=max_connections, thread_name_prefix=f"{name}-worker"
    )

    async def _run_handler(conn: socket.socket, peer) -> None:
        # Blocking recv/send/timeouts belong in the worker thread.
        conn.setblocking(True)
        try:
            await loop.run_in_executor(executor, handler_obj.handle, conn, peer)
        except ConnectionError as exc:
            # reset / broken pipe by the client is not a handler bug
            logger.info("%s connection closed by %s: %s", name, peer, exc)
        except Exception:
            logger.exception("%s connection handler crashed for %s", name, peer)

    def _expire(conn: socket.socket, peer) -> None:
        logger.info(
            "%s closing connection from %s after %ss limit",
            name,
            peer,
            max_connection_time,
        )
        try:
            # Wakes the worker blocked in recv(); _client_done closes it.
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _client_done(
        task: asyncio.Task, conn: socket.socket, expiry: asyncio.TimerHandle | None
    ) -> None:
        # Close and free the slot here, not in _run_handler: this callback also
        # runs if the task was cancelled before _run_handler started.
        if expiry is not None:
            expiry.cancel()
        client_tasks.discard(task)
        try:
            conn.close()
        except Exception:
            pass
        slots.release()

    async def _accept_loop() -> None:
        # Nothing awaits this task until shutdown, so it must never die on a
        # recoverable error: the listener would stay bound but stop accepting.
        last_limit_warning = None
        while not stop_event.is_set():
            if slots.locked():
                now = loop.time()
                if (
                    last_limit_warning is None
                    or now - last_limit_warning >= _LIMIT_WARNING_INTERVAL
                ):
                    last_limit_warning = now
                    logger.warning(
                        "%s reached %d open connections; "
                        "new clients wait in the listen backlog",
                        name,
                        max_connections,
                    )
            await slots.acquire()
            try:
                started = await _accept_one()
            except BaseException:
                slots.release()
                raise
            if not started:
                slots.release()

    async def _accept_one() -> bool:
        """Accept one client and start its handler task.

        Return True if a task now owns the connection slot.
        """
        try:
            conn, peer = await asyncio.wait_for(
                loop.sock_accept(listen_sock), timeout=0.5
            )
        except asyncio.TimeoutError:
            return False
        except ConnectionAbortedError:
            # Peer gave up before accept(); nothing to serve.
            return False
        except OSError as exc:
            if stop_event.is_set():
                return False
            if exc.errno in _ACCEPT_RESOURCE_ERRNOS:
                logger.warning(
                    "%s accept() out of system resources (%s); " "retrying in %.1fs",
                    name,
                    exc,
                    ACCEPT_RETRY_DELAY,
                )
            else:
                logger.exception(
                    "%s accept() failed; retrying in %.1fs",
                    name,
                    ACCEPT_RETRY_DELAY,
                )
            await asyncio.sleep(ACCEPT_RETRY_DELAY)
            return False
        except Exception:
            logger.exception("%s accept loop crashed; listener is dead", name)
            raise
        peer = normalize_peer(peer)
        task = asyncio.create_task(_run_handler(conn, peer), name=f"{name}-client")
        client_tasks.add(task)
        expiry = None
        if max_connection_time is not None:
            expiry = loop.call_later(max_connection_time, _expire, conn, peer)
        task.add_done_callback(lambda t: _client_done(t, conn, expiry))
        return True

    accept_task = asyncio.create_task(_accept_loop(), name=f"{name}-accept")
    try:
        await stop_event.wait()
    finally:
        # Closing the listener unblocks sock_accept immediately.
        try:
            listen_sock.close()
        except OSError:
            pass
        accept_task.cancel()
        # A failed accept loop already logged its error; do not let it skip
        # client cleanup below.
        await asyncio.gather(accept_task, return_exceptions=True)
        for task in list(client_tasks):
            task.cancel()
        if client_tasks:
            await asyncio.gather(*client_tasks, return_exceptions=True)
        # Workers still in a handler see their socket closed and return.
        executor.shutdown(wait=False, cancel_futures=True)


async def serve_tcp_async_handler(
    host: str,
    port: int,
    handler_obj,
    *,
    stop_event: asyncio.Event,
    ready_event: asyncio.Event | None = None,
    name: str = "TCPServer",
):
    """Accept TCP connections and await handler_obj.handle(reader, writer).

    One Task per connection (asyncio.start_server). Bound for native-async
    protocol stacks (e.g. DNP3 via dnp3py) that must not run in a thread pool.
    """
    client_tasks: set[asyncio.Task] = set()

    async def _on_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            client_tasks.add(task)
        peer = writer.get_extra_info("peername")
        try:
            await handler_obj.handle(reader, writer)
        except Exception:
            logger.exception("%s connection handler crashed for %s", name, peer)
        finally:
            if task is not None:
                client_tasks.discard(task)
            try:
                writer.close()
            except Exception:
                pass
            try:
                await writer.wait_closed()
            except Exception, BaseExceptionGroup:
                pass

    server = await asyncio.start_server(
        _on_client, host=host, port=port, reuse_address=True
    )
    bound_host, bound_port = server.sockets[0].getsockname()[:2]
    _set_listener_addrs(handler_obj, bound_host, bound_port)
    logger.info("%s listening on %s:%s", name, bound_host, bound_port)
    if ready_event is not None:
        ready_event.set()

    try:
        await stop_event.wait()
    finally:
        server.close()
        await server.wait_closed()
        for task in list(client_tasks):
            task.cancel()
        if client_tasks:
            await asyncio.gather(*client_tasks, return_exceptions=True)


class _DatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, handler_obj, loop: asyncio.AbstractEventLoop):
        self.handler_obj = handler_obj
        self.loop = loop
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        addr = normalize_peer(addr)
        try:
            result = self.handler_obj.handle(data, addr)
            if asyncio.iscoroutine(result):
                self.loop.create_task(result)
        except Exception:
            logger.exception(
                "UDP handler crashed for %s (%s)",
                addr,
                type(self.handler_obj).__name__,
            )

    def error_received(self, exc):
        logger.debug("UDP error_received: %s", exc)

    def sendto(self, data: bytes, addr):
        if self.transport is not None:
            sock = self.transport.get_extra_info("socket")
            if sock is not None:
                addr = _reply_addr(sock, addr)
            self.transport.sendto(data, addr)


async def serve_udp_datagram(
    host: str,
    port: int,
    handler_obj,
    *,
    stop_event: asyncio.Event,
    ready_event: asyncio.Event | None = None,
    name: str = "UDPServer",
    reuse_address: bool = False,
    broadcast: bool = False,
):
    """Bind a UDP endpoint and dispatch datagrams to handler_obj.handle(data, addr).

    Sets ``handler_obj.server`` to an object with ``sendto``, ``server_host``,
    ``server_port``, and ``socket`` (for SO_* tweaks already applied at bind).
    """
    loop = asyncio.get_running_loop()
    protocol = _DatagramProtocol(handler_obj, loop)

    # Exclusive bind for BACnet-style scanners (see bacnet_server comments).
    sock = _new_socket(host, socket.SOCK_DGRAM)
    if reuse_address:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    if broadcast:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    sock.bind((host, port))

    transport, _proto = await loop.create_datagram_endpoint(lambda: protocol, sock=sock)
    bound_host, bound_port = sock.getsockname()[:2]

    class _ServerFacade:
        def __init__(self):
            self.server_host = bound_host
            self.server_port = bound_port
            self.socket = sock if sock.family != socket.AF_INET6 else _ReplySocket(sock)

        def sendto(self, data, addr):
            transport.sendto(data, _reply_addr(sock, addr))

    facade = _ServerFacade()
    handler_obj.server = facade
    handler_obj.server_host = bound_host
    handler_obj.server_port = bound_port
    handler_obj.host = bound_host
    handler_obj.port = bound_port

    logger.info("%s listening on %s:%s", name, bound_host, bound_port)
    if ready_event is not None:
        ready_event.set()

    try:
        await stop_event.wait()
    finally:
        transport.close()
