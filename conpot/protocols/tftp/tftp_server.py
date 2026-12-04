# Copyright (C) 2018  Abhinav Saxena <xandfury@gmail.com>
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

# Author: Abhinav Saxena <xandfury@gmail.com>
# Institute of Informatics and Communication, University of Delhi, South Campus.

import asyncio
import os
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from tftpy import TftpErrors, TftpException, TftpTimeout

import conpot.core as conpot_core
from conpot.core.upload_quota import UploadQuota
from conpot.protocols.tftp import tftp_handler
from conpot.core.protocol_wrapper import conpot_protocol
from conpot.utils.asyncio_serve import address_family, serve_udp_datagram
from conpot.utils.networking import get_interface_ip

logger = logging.getLogger(__name__)


@conpot_protocol
class TftpServer(object):
    """TFTP Server"""

    TIMEOUT_RETRIES = 5
    # Cap concurrent upload/download sessions. Each session parks a worker
    # thread on a blocking recvfrom for up to self.timeout seconds while it
    # waits for a DATA packet. A dedicated bounded executor stops a flood of
    # unauthenticated single-datagram requests (e.g. a bare WRQ) from starving
    # the supervisor's shared default executor used by every other protocol.
    MAX_SESSIONS = 32
    # Upper bound in seconds on one transfer. The size limit bounds the number
    # of blocks, but a client may send each block just before the timeout.
    MAX_SESSION_TIME = 600

    def __init__(self, template, template_directory, args, timeout=5):
        self.timeout = float(timeout)
        self.server = None  # server attr - Initialize in start
        self.root = None
        self.listener = None  # listener socket
        # A dict of sessions, where each session is keyed by a string like
        # ip:tid for the remote end.
        self.sessions = {}
        # Event to help threads synchronize with the server is_running state.
        self.is_running = asyncio.Event()

        self.shutdown = False
        # Dedicated bounded executor so TFTP cannot exhaust the shared pool.
        self._executor = ThreadPoolExecutor(
            max_workers=self.MAX_SESSIONS, thread_name_prefix="tftp-session"
        )
        self._active_sessions = 0
        self._init_vfs(template)
        logger.debug("TFTP server initialized.")

    def _init_vfs(self, template):
        self.root_path = template["tftp_root_path"].lower()
        if len(template["add_src"]) == 0:
            self.add_src = None
        else:
            self.add_src = template["add_src"].lower()
        self.data_fs_subdir = template["data_fs_subdir"].lower()
        # Create a file system.
        self.vfs, self.data_fs = conpot_core.add_protocol(
            protocol_name="tftp",
            data_fs_subdir=self.data_fs_subdir,
            vfs_dst_path=self.root_path,
            src_path=self.add_src,
        )
        # Limits for uploads stored in the persistent data_fs (#710).
        self.upload_quota = UploadQuota.from_config(self.data_fs, "TFTP", template)
        if self.add_src:
            logger.info(
                "TFTP Serving File System from {} at {} in vfs. TFTP data_fs sub directory: {}".format(
                    self.add_src, self.root_path, self.data_fs._sub_dir
                )
            )
        else:
            logger.info(
                "TFTP Serving File System at {} in vfs. TFTP data_fs sub directory: {}".format(
                    self.root_path, self.data_fs._sub_dir
                )
            )
        logger.debug(
            "TFTP serving list of files : {}".format(", ".join(self.vfs.listdir(".")))
        )
        self.root = "/"  # Setup root dir.
        # check for permissions etc.
        logger.debug(
            "TFTP root {} is a directory".format(self.vfs.getcwd() + self.root)
        )
        if self.vfs.access(self.root, 0, os.R_OK):
            logger.debug(
                "TFTP root {} is readable".format(self.vfs.getcwd() + self.root)
            )
        else:
            raise TftpException("The TFTP root must be readable")
        if self.vfs.access(self.root, 0, os.W_OK):
            logger.debug(
                "TFTP root {} is writable".format(self.vfs.getcwd() + self.root)
            )
        else:
            logger.warning(
                "The TFTP root {} is not writable".format(self.vfs.getcwd() + self.root)
            )

    def _serve_client(self, buffer, client_addr):
        session = conpot_core.get_session(
            "tftp",
            client_addr[0],
            client_addr[1],
            get_interface_ip(client_addr[0]),
            self.server.server_port,
        )
        logger.info(
            "New TFTP client has connected. Connection from {}:{}. ".format(
                client_addr[0], client_addr[1]
            )
        )
        session.log_event(event_type="NEW_CONNECTION")
        logger.debug("Read %d bytes", len(buffer))
        context = tftp_handler.TFTPContextServer(
            client_addr[0], client_addr[1], self.timeout, self.root, None, None
        )
        context.vfs, context.data_fs = self.vfs, self.data_fs
        context.upload_quota = self.upload_quota
        if self.shutdown:
            logger.info("Shutting down now. Disconnecting {}".format(client_addr))
            session.log_event(event_type="CONNECTION_TERMINATED")
        try:
            context.start(buffer)
            self._run_transfer(context, session)
        except TftpException as err:
            logger.info(
                "TFTP: Fatal exception thrown from session {}: {}".format(
                    context, str(err)
                )
            )
            session.log_event(event_type="CONNECTION_LOST")
        except Exception as err:
            # e.g. fs.errors.IllegalBackReference (a ValueError) for filenames
            # that escape the TFTP root. Without this the transfer socket leaks.
            logger.info(
                "TFTP: Unexpected error in session {}: {!r}".format(context, err)
            )
            session.log_event(event_type="CONNECTION_LOST", error=repr(err))
        finally:
            logger.info("TFTP: terminating connection: {}".format(context))
            session.set_ended()
            context.end()
        # Gathering up metrics before terminating the connection.
        metrics = context.metrics
        if metrics.duration == 0:
            logger.info("Duration too short, rate undetermined")
        else:
            logger.info(
                "Transferred %d bytes in %.2f seconds"
                % (metrics.bytes, metrics.duration)
            )
            logger.info("Average rate: %.2f kbps" % metrics.kbps)
        logger.info("%.2f bytes in resent data" % metrics.resent_bytes)
        logger.info("%d duplicate packets" % metrics.dupcount)
        del context

    def _run_transfer(self, context, session):
        """Handle packets until the transfer ends, stalls or runs out of time.

        Each cycle() handles one packet. A transfer used to stop after the
        first one, so uploads and downloads of more than one block failed.
        """
        deadline = time.monotonic() + self.MAX_SESSION_TIME
        received = False
        while context.state is not None:
            if time.monotonic() >= deadline:
                context.state.sendError(TftpErrors.NotDefined)
                raise TftpException(
                    "Session exceeded {}s, giving up".format(self.MAX_SESSION_TIME)
                )
            try:
                context.cycle()
                received = True
            except TftpTimeout as err:
                logger.info("Timeout occurred %s: %s" % (context, str(err)))
                session.log_event(event_type="CONNECTION_TIMEOUT")
                context.retry_count += 1
                # A request that is never followed up (e.g. a bare WRQ) gets
                # no retries, so it holds a worker for one timeout only.
                if not received or context.retry_count >= self.TIMEOUT_RETRIES:
                    logger.info("TFTP: giving up on {}".format(context))
                    return
                logger.info("TFTP: resending on session %s" % context)
                context.state.resendLast()

    def handle(self, buffer, client_addr):
        if address_family(client_addr[0]) == socket.AF_INET6:
            logger.debug(
                "Ignoring datagram from IPv6 peer %s, TFTP transfers are IPv4 only",
                client_addr[0],
            )
            return None
        # tftpy cycle() blocks on a TID socket; run it off the event loop.
        # serve_udp_datagram schedules returned coroutines on the loop.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._serve_client(buffer, client_addr)
            return None
        return self._handle_async(buffer, client_addr)

    async def _handle_async(self, buffer, client_addr):
        # Runs on the event-loop thread (scheduled from datagram_received), so
        # the session counter needs no lock.
        if self._active_sessions >= self.MAX_SESSIONS:
            logger.warning(
                "TFTP: session limit %d reached, dropping datagram from %s:%s",
                self.MAX_SESSIONS,
                client_addr[0],
                client_addr[1],
            )
            return
        loop = asyncio.get_running_loop()
        self._active_sessions += 1
        try:
            await loop.run_in_executor(
                self._executor, self._serve_client, buffer, client_addr
            )
        finally:
            self._active_sessions -= 1

    async def start(self, host, port):
        if address_family(host) == socket.AF_INET6 and host != "::":
            raise ValueError(
                f"TFTP transfers are IPv4 only (tftpy) and cannot listen on {host}, "
                "use 0.0.0.0 or :: instead"
            )
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        logger.info("Starting TFTP server at {}".format((host, port)))
        await serve_udp_datagram(
            host,
            port,
            self,
            stop_event=self._stop,
            ready_event=self._ready,
            name="TftpServer",
        )

    def stop(self):
        self.shutdown = True
        if hasattr(self, "_stop"):
            self._stop.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
