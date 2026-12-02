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

import queue
import select
import socket
import socketserver
import threading
import conpot.core as conpot_core
from conpot.core.filesystem import FilesystemError
import logging
import errno
import time
import fs
from datetime import datetime
import os
from conpot.protocols.ftp.ftp_utils import FTPPrivilegeException
from conpot.utils.networking import sanitize_file_name

logger = logging.getLogger(__name__)

# -----------------------------------------------------------
# Implementation Note: DTP channel that would have two queues for Input and Output (separate for producer and consumer.)
# There would be 3 threads in place. One for handling the command_channel, one for handling the input/
# output of the data_channel and one that would run the command processor.
# -----------------------------------------------------------


class FTPMetrics(object):
    """Simple class to track total bytes transferred, login attempts etc."""

    def __init__(self):
        self.start_time = time.time()
        self.data_channel_bytes_recv = 0
        self.data_channel_bytes_send = 0
        self.command_chanel_bytes_send = 0
        self.command_chanel_bytes_recv = 0
        self.last_active = self.start_time
        # basically we need a timeout time composite of timeout for
        # data_sock and client_sock. Let us say that timeout of 5 sec for data_sock
        # and command_sock is 300.
        # Implementation note: data sock operations time out after
        # FTPHandlerBase._data_sock_timeout, so an idle data connection is closed.

    @property
    def timeout(self):
        if self.last_active:
            return lambda: int(time.time() - self.last_active)
        else:
            return lambda: int(time.time() - self.start_time)

    def get_elapsed_time(self):
        return self.last_active - self.start_time

    def __repr__(self):
        tot = (
            self.data_channel_bytes_recv
            + self.data_channel_bytes_send
            + self.command_chanel_bytes_recv
            + self.command_chanel_bytes_send
        )
        s = """ 
        Total data transferred      : {}  (bytes)
        Command channel sent        : {}  (bytes)
        Command channel received    : {}  (bytes)
        Data channel sent           : {}  (bytes)
        Data channel received       : {}  (bytes)""".format(
            tot,
            self.command_chanel_bytes_send,
            self.command_chanel_bytes_recv,
            self.data_channel_bytes_send,
            self.data_channel_bytes_recv,
        )
        return s

    def get_metrics(
        self, user_name, uid, failed_login_attempts, max_login_attempts, client_address
    ):
        s = """
        FTP statistics for client     : {}
        ----------------------------------
        Logged in as user :{} with uid: {}
        Failed login attempts         : {}/{}
        Start time                    : {}
        Last active on                : {}
        ----------------------------------
        """.format(
            client_address,
            user_name,
            uid,
            failed_login_attempts,
            max_login_attempts,
            datetime.fromtimestamp(self.start_time).ctime(),
            datetime.fromtimestamp(self.last_active).ctime(),
        )
        s += self.__repr__()
        return s


class FTPHandlerBase(socketserver.BaseRequestHandler):
    """Base class for a full duplex connection"""

    config = None  # Config of FTP server. FTPConfig class instance.
    host, port = None, None  # FTP Sever's host and port.
    _local_ip = "127.0.0.1"  # IP to bind the _data_listener_sock with.
    _ac_in_buffer_size = 4096  # incoming data buffer size (defaults 4096)
    _ac_out_buffer_size = 4096  # outgoing data buffer size (defaults 4096)
    _data_sock_timeout = 5  # seconds; bounds connect/recv/send on the data channel
    _EXCEEDED_STORAGE = (
        b"552 Requested file action aborted. Exceeded storage allocation."
    )

    def __init__(self, request, client_address, server):
        # ------------------------ Environment -------------------------
        self.client_sock = request._sock
        # only commands that are enabled should work! This is configured in the FTPConfig class.
        if not self._local_ip:
            self._local_ip = self.client_sock.getsockname()[
                0
            ]  # for masquerading.. Local IP would work just fine.
        # Username of the current user
        self.username = None
        self._uid = None  # UID of the current username
        # The flag to check whether a user is already authenticated!
        self.authenticated = False

        # What commands does this FTP support
        self.COMMANDS = {}
        # conpot session
        self.session = None
        # terminate character - CR+LF
        self.terminator = b"\r\n"
        # tracking login attempts
        self.invalid_login_attempt = 0
        # max login attempts
        self.max_login_attempts = self.config.max_login_attempts

        # ftp absolute path of the file system
        self.root = self.config.vfs.getcwd()
        # get the current working directory of the current user
        self.working_dir = "/"
        # flag to check whether we need to disconnect the client
        self.disconnect_client = False
        # keep state of the last command/response
        self._last_command = None
        # Note: From stream, block or compressed - only stream is supported.
        self._transfer_mode = None  # For APPE and REST commands
        self._restart_position = 0  # For APPE and REST commands
        # binary ('i') or ascii mode ('a')
        self._current_type = "a"
        # buffer-size for FTP **commands**, send error if this is exceeded
        self.buffer_limit = 2048  # command channel would not accept more data than this for one command.
        self.active_passive_mode = (
            None  # Flag to check the current mode. Would be set to 'PASV' or 'PORT'
        )

        self._data_channel = False  # check whether the data channel is running or not. This would trigger
        # the start and end of the data channel.
        self._data_channel_send = (
            threading.Event()
        )  # Event when we are trying to send a file.
        self._data_channel_recv = threading.Event()  # Event for receiving a file.
        # Set when the data channel was stopped with abort=True (timeout, reset,
        # ABOR, disconnect) so a waiting STOR does not store a partial upload.
        self._data_channel_aborted = False
        # Upload accounting for the current receive transfer. The data channel
        # aborts once _recv_bytes exceeds _recv_limit, so at most _recv_limit
        # bytes are ever buffered in _data_channel_input_q.
        self._recv_limit = 0
        self._recv_bytes = 0
        self._recv_over_limit = False
        self.cli_ip, self.cli_port = (
            None,
            None,
        )  # IP and port received from client in active/passive mode.
        self._data_sock = None
        self._data_listener_sock = None
        # socket for accepting cli_ip and cli_port in passive mode.

        self._rnfr = None  # For RNFR and RNTO
        self.metrics = FTPMetrics()  # track session related metrics.

        # Input and output queues.
        self._command_channel_input_q = queue.Queue()
        self._command_channel_output_q = queue.Queue()
        self._data_channel_output_q = queue.Queue()
        self._data_channel_input_q = queue.Queue()
        # Incomplete command-channel bytes waiting for a CRLF terminator.
        self._cmd_channel_remainder = b""
        self.ftp_threads = None  # Keep track of command/data worker threads
        self._finish_lock = threading.Lock()
        socketserver.BaseRequestHandler.__init__(
            self, request=request, client_address=client_address, server=server
        )

    def ftp_path(self, path):
        """Clean and sanitize ftp paths relative fs instance it is hosted in."""
        _path = self.config.vfs.norm_path(os.path.join(self.working_dir, path))
        _path = _path.replace(self.root, "/")
        return _path

    # -- Wrappers for serve_tcp_sync_handler -------

    class false_request(object):
        def __init__(self):
            self._sock = None

        def __del__(self):
            if self._sock:
                if self._sock.fileno() != -1:
                    self._sock.close()
                del self._sock

    @classmethod
    def stream_server_handle(cls, sock, address):
        """Translate this class for use with serve_tcp_sync_handler."""
        try:
            sock.setblocking(True)
        except Exception:
            pass
        request = cls.false_request()
        request._sock = sock
        server = None
        _ftp = None
        try:
            _ftp = cls(request, address, server)
        except socket.error:
            logger.warning("Unexpected Error Occurred!")
            del _ftp

    def setup(self):
        """Connect incoming connection to a FTP session"""
        self.session = conpot_core.get_session(
            "ftp",
            self.client_address[0],
            self.client_address[1],
            self.request._sock.getsockname()[0],
            self.request._sock.getsockname()[1],
        )
        logger.info(
            "New FTP connection from {}:{}. ({})".format(
                self.client_address[0], self.client_address[1], self.session.id
            )
        )
        self.session.log_event(event_type="NEW_CONNECTION")
        # send 220 + banner -- new client has connected! (RFC 959 greeting code)
        self.respond(b"220 " + self.config.banner.encode())
        return socketserver.BaseRequestHandler.setup(self)

    def finish(self):
        """End this client session"""
        with getattr(self, "_finish_lock", threading.Lock()):
            if self.disconnect_client is False:
                logger.info(
                    "FTP client {} disconnected. ({})".format(
                        self.client_address, self.session.id
                    )
                )
                self.stop_data_channel(
                    abort=True,
                    purge=True,
                    reason="Closing connection to {}. "
                    "Client disconnected".format(self.client_address),
                )
                if self._data_listener_sock:
                    if self._data_listener_sock.fileno() != -1:
                        self._data_sock.close()
                # Flush any pending command replies (e.g. 221 Bye) before close.
                while not self._command_channel_output_q.empty():
                    try:
                        pending = self._command_channel_output_q.get_nowait()
                        if pending:
                            self.client_sock.send(pending)
                    except Exception:
                        break
                socketserver.BaseRequestHandler.finish(self)
                self.client_sock.close()
                logger.info(
                    "{}".format(
                        self.metrics.get_metrics(
                            client_address=self.client_address,
                            user_name=self.username,
                            uid=self._uid,
                            failed_login_attempts=self.invalid_login_attempt,
                            max_login_attempts=self.max_login_attempts,
                        )
                    )
                )
                self.disconnect_client = True
            else:
                logger.debug(
                    "Client {} already disconnected.".format(self.client_address)
                )

    def __del__(self):
        if self.disconnect_client is False:
            self.finish()

    # -- FTP Command Channel ------------

    def _enqueue_framed_commands(self, data):
        """
        Split raw command-channel bytes on CRLF and enqueue one complete line at a
        time. Partial lines stay in ``_cmd_channel_remainder`` until a terminator
        arrives. Clients often pipeline commands (e.g. PORT + LIST) into one TCP
        segment; treating that as a single command breaks active-mode transfers.
        """
        self._cmd_channel_remainder += data
        while self.terminator in self._cmd_channel_remainder:
            line, self._cmd_channel_remainder = self._cmd_channel_remainder.split(
                self.terminator, 1
            )
            if len(line) > self.buffer_limit:
                # Flush buffer if a single command gets too long (possible DOS).
                # RFC-959 specifies that a 500 response should be given in such cases.
                logger.info(
                    "FTP command input exceeded buffer from client {}".format(
                        self.client_address
                    )
                )
                self.respond(b"500 Command too long.")
                self._cmd_channel_remainder = b""
                return
            self._command_channel_input_q.put(line + self.terminator)
        if len(self._cmd_channel_remainder) > self.buffer_limit:
            logger.info(
                "FTP command input exceeded buffer from client {}".format(
                    self.client_address
                )
            )
            self.respond(b"500 Command too long.")
            self._cmd_channel_remainder = b""

    def handle_cmd_channel(self):
        """Read data from the socket and add it to the _command_channel_input_q for processing"""
        log_data = dict()
        try:
            if self._sock_closed(self.client_sock):
                logger.info(
                    "FTP socket is closed, connection lost. Remote: {} ({}).".format(
                        self.client_address, self.session.id
                    )
                )
                self.session.log_event(event_type="CONNECTION_LOST")
                self.finish()
                return
            socket_read, socket_write, _ = select.select(
                [self.client_sock], [self.client_sock], [], 1
            )
            # make sure the socket is ready to read - we would read from the command channel.
            if self.client_sock in socket_read:
                data = self.client_sock.recv(self.buffer_limit)
                if not data:
                    logger.info(
                        "FTP client disconnected. Remote: {} ({}).".format(
                            self.client_address, self.session.id
                        )
                    )
                    self.session.log_event(event_type="CONNECTION_LOST")
                    self.finish()
                    return
                # Frame on CRLF before enqueue so pipelined commands stay separate.
                if data and data != b"":
                    log_data["request"] = data
                    self.metrics.command_chanel_bytes_recv += len(data)
                    self.metrics.last_active = time.time()
                    self._enqueue_framed_commands(data)
            # make sure the socket is ready to write
            elif self.client_sock in socket_write and (
                not self._command_channel_output_q.empty()
            ):
                response = self._command_channel_output_q.get()
                if response is not None:
                    logger.debug(
                        "Sending packet {} to client {}".format(
                            self.client_address, response
                        )
                    )
                    log_data["response"] = response
                    # add len to metrics
                    self.metrics.command_chanel_bytes_send += len(response)
                    self.metrics.last_active = time.time()
                    self.client_sock.send(response)
            if "request" in log_data or "response" in log_data:
                logger.info(
                    "FTP traffic to {}: {} ({})".format(
                        self.client_address, log_data, self.session.id
                    )
                )
                self.session.log_event(
                    request=log_data.get("request"),
                    response=log_data.get("response"),
                )
        except (ValueError, OSError, socket.error) as se:
            err_no = getattr(se, "errno", None)
            if err_no == errno.EWOULDBLOCK:
                time.sleep(0.1)
            else:
                logger.info(
                    "Socket error, remote: {}. ({}). Error {}".format(
                        self.client_address, self.session.id, se
                    )
                )
                self.session.log_event(event_type="CONNECTION_LOST")
                self.finish()

    def respond(self, response):
        """Send processed command/data as reply to the client"""
        response = (
            response.encode("utf-8") if not isinstance(response, bytes) else response
        )
        response = (
            response + self.terminator if response[-2:] != self.terminator else response
        )
        self._command_channel_output_q.put(response)

    def process_ftp_command(self):
        raise NotImplementedError

    # -- FTP Data Channel --------------

    def start_data_channel(self, send_recv="send", recv_limit=0):
        """
        Starts the data channel. To be called from the command-processing path.
        :param send_recv: Whether the event is a send event or recv event. When set to 'send' data channel's socket
        writes data in the output queues else when set to 'read' data channel's socket reads data into the input queue.
        :type send_recv: str
        :param recv_limit: Max bytes a 'recv' transfer may receive before it is aborted.
        :return: True if the data channel was started, else False (a reply was sent).
        """
        if not (self.cli_ip and self.cli_port and self._data_sock):
            self.respond(b"425 Use PORT or PASV first.")
            logger.info(
                "Can't initiate {} mode since either of IP or Port supplied by the "
                "client are None".format(self.active_passive_mode)
            )
            return False
        if self._data_channel is True:
            logger.debug("Already sending some data that has to finish first.")
            # wait till that process finishes.
            if not (
                self._wait_for_event(self._data_channel_send)
                and self._wait_for_event(self._data_channel_recv)
            ):
                self.respond(b"425 Can't open data connection.")
                return False
        if send_recv == "send":
            # we just want to do send and not receive
            self._data_channel_send.clear()
            self._data_channel_recv.set()
        else:
            # we just want to do receive and not send
            self._recv_limit = recv_limit
            self._recv_bytes = 0
            self._recv_over_limit = False
            self._data_channel_recv.clear()
            self._data_channel_send.set()
        self._data_channel_aborted = False
        self._data_channel = True
        return True

    def _wait_for_event(self, event):
        """
        Wait for a data channel event without parking the worker thread forever.
        Gives up when the client disconnects or has been idle for longer than the
        server timeout.
        :return: True if the event was set, else False.
        """
        while not event.wait(timeout=1):
            if self.disconnect_client:
                return False
            if self.metrics.timeout() >= self.config.timeout:
                return False
        return True

    def stop_data_channel(self, abort=False, purge=False, reason=None):
        if reason:
            logger.info("Closing data channel. Reason: {}".format(reason))
        if (not self._data_channel_output_q.empty()) or (
            not self._command_channel_input_q.empty()
        ):
            if not abort:
                # Wait for all transfers to complete (bounded).
                self._wait_for_event(self._data_channel_send)
                self._wait_for_event(self._data_channel_recv)
        if abort:
            self._data_channel_aborted = True
        self._data_channel = False
        if self._data_sock and self._data_sock.fileno() != -1:
            self._data_sock.close()
        # don't want to do either send and receive.
        # Although this is done while sending - we're doing it just to be safe.
        self._data_channel_recv.set()
        self._data_channel_send.set()
        if purge:
            self.cli_ip = None
            self.cli_port = None
            # purge data in buffers .i.e the data queues.
            while self._data_channel_input_q.qsize() != 0:
                _ = self._data_channel_input_q.get()
            while self._data_channel_output_q.qsize() != 0:
                _ = self._data_channel_output_q.get()

    def handle_data_channel(self):
        if not self._data_channel:
            time.sleep(0.05)
            return
        if self._data_channel:
            try:
                # Need to know what kind of event are we expecting.
                if not self._data_channel_send.is_set():
                    # must be a sending event. Get from the output_q and write it to socket.
                    # pick an item from the _data_channel_output_q and send it to the requisite socket
                    if not self._data_channel_output_q.empty():
                        # Consumes data from the data channel output queue. Log it and sends it across to the client.
                        # If a file needs to be send, pass the file name directly as file parameter. sendfile is used
                        # in this case.
                        data = self._data_channel_output_q.get()
                        if data["type"] == "raw_data":
                            logger.info(
                                "Send %s bytes at %s:%s for client : %s",
                                len(data["data"]),
                                self.cli_ip,
                                self.cli_port,
                                self.client_address,
                            )
                            self.metrics.last_active = time.time()
                            self._data_sock.send(data["data"])
                            self.metrics.data_channel_bytes_send += len(data["data"])
                        elif data["type"] == "file":
                            file_name = data["file"]
                            if self.config.vfs.isfile(file_name):
                                logger.info(
                                    "Sending file {} to client {} at {}:{}".format(
                                        file_name,
                                        self.client_address,
                                        self.cli_ip,
                                        self.cli_port,
                                    )
                                )
                                try:
                                    self.metrics.last_active = time.time()
                                    with self.config.vfs.open(
                                        file_name, mode="rb"
                                    ) as file_:
                                        self._data_sock.sendfile(file_, 0)
                                    _size = self.config.vfs.getsize(file_name)
                                    self.metrics.data_channel_bytes_send += _size
                                except fs.errors.FSError, FilesystemError:
                                    raise
                        if self._data_channel_output_q.qsize() == 0:
                            logger.debug(
                                "No more data to read. Either transfer finished or error occurred."
                            )
                            self._data_channel_send.set()
                            self.respond(b"226 Transfer complete.")
                elif not self._data_channel_recv.is_set():
                    # must be a receiving event. Get data from socket and add it to input_q
                    # Receive data, log it and add it to the data channel input queue.
                    self.respond(b"125 Transfer starting.")
                    while True:
                        data = self._data_sock.recv(self._ac_in_buffer_size)
                        if not data:
                            break
                        self.metrics.last_active = time.time()
                        logger.debug(
                            "Received %s bytes from client %s on %s:%s",
                            len(data),
                            self.client_address,
                            self.cli_ip,
                            self.cli_port,
                        )
                        self.metrics.data_channel_bytes_recv += len(data)
                        self._recv_bytes += len(data)
                        if self._recv_bytes > self._recv_limit:
                            # Stop before buffering more than the limit.
                            # recv_file() sees the abort and replies 552.
                            self._recv_over_limit = True
                            self.stop_data_channel(
                                abort=True,
                                purge=True,
                                reason="Upload from {} exceeds {} bytes.".format(
                                    self.client_address, self._recv_limit
                                ),
                            )
                            return
                        self._data_channel_input_q.put(data)
                    # Data is in the input queue. recv_file() writes it and
                    # sends 226 after VFS metadata is updated.
                    self._data_channel_recv.set()
                else:
                    # assume that the read/write event has finished
                    # send a nice resp to the client saying everything has finished.
                    # set the self._data_channel(_recv/_send) markers. This would also wait for read write to finish.
                    self.stop_data_channel(reason="Transfer has completed!.")
            except (socket.error, socket.timeout) as se:
                # TODO: send appropriate response
                # Flush contents of the data channel
                reason = (
                    "connection timed out"
                    if isinstance(se, socket.timeout)
                    else "socket error"
                )
                msg = "Stopping FTP data channel {}:{}. Reason: {}".format(
                    self.cli_ip, self.cli_port, reason
                )
                self.stop_data_channel(abort=True, purge=True, reason=msg)
            except (
                fs.errors.FSError,
                FilesystemError,
                FTPPrivilegeException,
                FilesystemError,
            ) as fe:
                self.respond(b"550 Transfer failed.")
                self.stop_data_channel(
                    abort=True,
                    reason="VFS related exception occurred: {}".format(str(fe)),
                )

    def recv_file(self, _file, _file_pos=0, cmd="STOR"):
        """
        Receive a file - to be used with STOR, REST and APPE. A copy would be made on the _data_fs.
        :param _file: File Name to the file that would be written to fs.
        :param _file_pos: Seek file to position before receiving.
        :param cmd: Command used for receiving file.
        """
        allowance = self.config.upload_allowance(_file_pos)
        if allowance < 0:
            logger.info(
                "Refusing %s of %s from %s: upload limit or quota reached.",
                cmd,
                _file,
                self.client_address,
            )
            if not self._data_channel:
                # Drop the data connection the client opened for this upload.
                self.stop_data_channel(abort=True, purge=True)
            self.respond(self._EXCEEDED_STORAGE)
            return
        if not self.start_data_channel(send_recv="recv", recv_limit=allowance):
            # No data connection (425 already sent). Nothing will ever arrive.
            return
        recv_err = None
        logger.info("Receiving data from {}:{}".format(self.cli_ip, self.cli_port))
        _data_fs_file = sanitize_file_name(
            _file, self.client_address[0], str(self.client_address[1])
        )
        _data_fs_d = None
        _file_d = None
        # Wait till the transfer has finished. This depends on the remote client,
        # so it is bounded and must not hold the (shared) VFS lock.
        if (
            not self._wait_for_event(self._data_channel_recv)
            or self._data_channel_aborted
            or self.disconnect_client
        ):
            self.stop_data_channel(
                abort=True, purge=True, reason="{} transfer aborted.".format(cmd)
            )
            if not self.disconnect_client:
                if self._recv_over_limit:
                    self.respond(self._EXCEEDED_STORAGE)
                else:
                    self.respond(b"426 Connection closed; transfer aborted.")
            return
        # data_fs stores the first _file_pos bytes of the target too (APPE/REST).
        # Parallel uploads share the quota, so reserve it atomically.
        if not self.config.reserve_upload(_file_pos + self._recv_bytes):
            self.stop_data_channel(
                abort=True, purge=True, reason="{} over upload quota.".format(cmd)
            )
            self.respond(self._EXCEEDED_STORAGE)
            return
        # FIXME: acquire lock to files - both data_fs and vfs.
        with self.config.vfs.lock():
            try:
                _data_fs_d = self.config.data_fs.open(path=_data_fs_file, mode="wb")
                if _file_pos == 0 and cmd == "STOR":
                    # overwrite file or create a new one.
                    # we don't need to seek at all. Normal write process by STOR
                    _file_d = self.config.vfs.open(path=_file, mode="wb")
                else:
                    assert _file_pos != 0
                    # must seek file. This is done in append or rest(resume transfer) command.
                    # in that case, we should create a duplicate copy of this file till that seek position.
                    with self.config.vfs.open(path=_file, mode="rb") as _file_d:
                        _data_fs_d.write(_file_d.read(_file_pos))
                    # finally we should let the file to be written as requested.
                    if cmd == "APPE":
                        _file_d = self.config.vfs.open(path=_file, mode="ab")
                    else:
                        # cmd is REST
                        _file_d = self.config.vfs.open(path=_file, mode="rb+")
                        _file_d.seek(_file_pos)
                # The data channel queues every chunk before it sets
                # _data_channel_recv, so never block here. An empty queue is
                # an empty upload.
                while True:
                    try:
                        _data = self._data_channel_input_q.get_nowait()
                    except queue.Empty:
                        break
                    _file_d.write(_data)
                    _data_fs_d.write(_data)
                logger.info(
                    "Files {} and {} written successfully to disk".format(
                        _file, _data_fs_file
                    )
                )
            except (
                AssertionError,
                IOError,
                fs.errors.FSError,
                FilesystemError,
                FTPPrivilegeException,
            ) as fe:
                recv_err = fe
                self.stop_data_channel(abort=True, reason=str(fe))
                self.respond("554 {} command failed.".format(cmd))
            finally:
                if _file_d and _file_d.fileno() != -1:
                    _file_d.close()
                if _data_fs_d and _data_fs_d.fileno() != -1:
                    _data_fs_d.close()
                if not recv_err:
                    self.config.vfs.chmod(_file, self.config.file_default_perms)
                    if cmd == "STOR":
                        self.config.vfs.chown(
                            _file, uid=self._uid, gid=self.config.get_gid(self._uid)
                        )
                    self.config.vfs.settimes(
                        _file, accessed=datetime.now(), modified=datetime.now()
                    )
                    self.respond(b"226 Transfer complete.")

    def push_data(self, data):
        """Handy utility to push some data using the data channel"""
        # ensure data is encoded in bytes
        data = data.encode("utf8") if not isinstance(data, bytes) else data
        self._data_channel_output_q.put({"type": "raw_data", "data": data})

    def send_file(self, file_name):
        """Handy utility to send a file using the data channel"""
        if self._data_channel:
            self.respond("125 Data connection already open. Transfer starting.")
        else:
            self.respond("150 File status okay. About to open data connection.")
        self._data_channel_output_q.put({"type": "file", "file": file_name})
        self.start_data_channel()

    # -- FTP Authentication and other unities --------

    # FIXME: Refactor this. Move this to the auth module.
    def authentication_ok(self, user_pass):
        """
        Verifies authentication and sets the username of the currently connected client. Returns True or False
        Checks user names and passwords pairs. Sets the current user and uid.
        """
        # if anonymous ftp is enabled - accept any password.
        try:
            if self.username == "anonymous" and self.config.anon_auth:
                self.authenticated = True
                self._uid = self.config.anon_uid
                self.username = self.config.user_db[self._uid]["uname"]
                return True
            else:
                if (self.username, user_pass) in self.config.user_pass:
                    # user/pass match and correct!
                    self.authenticated = True
                    self._uid = self.config.get_uid(self.username)
                    return True
                return False
        except KeyError, ValueError:
            return False

    # -- Actual FTP Handler -----------

    @staticmethod
    def _sock_closed(sock):
        if sock is None:
            return True
        if getattr(sock, "closed", False):
            return True
        try:
            return sock.fileno() == -1
        except Exception:
            return True

    def handle(self):
        """Actual FTP service to which the user has connected."""

        def _loop(fn):
            while not self.disconnect_client:
                try:
                    fn()
                except Exception:
                    logger.exception(
                        "FTP worker %s crashed for %s",
                        fn.__name__,
                        self.client_address,
                    )
                    self.finish()
                    break

        try:
            self.ftp_threads = [
                threading.Thread(
                    target=_loop,
                    args=(self.handle_cmd_channel,),
                    name="ftp-cmd-channel",
                    daemon=True,
                ),
                threading.Thread(
                    target=_loop,
                    args=(self.process_ftp_command,),
                    name="ftp-cmd-processor",
                    daemon=True,
                ),
                threading.Thread(
                    target=_loop,
                    args=(self.handle_data_channel,),
                    name="ftp-data-channel",
                    daemon=True,
                ),
            ]
            for thread in self.ftp_threads:
                thread.start()
            for thread in self.ftp_threads:
                thread.join()
        except KeyboardInterrupt:
            logger.info("Shutting FTP server.")
            self.finish()
