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

import io
import queue
import socket
import unittest
import os
from datetime import datetime
from tempfile import NamedTemporaryFile
from unittest import mock
import conpot
import conpot.core as conpot_core
from conpot.protocols.ftp.ftp_handler import FTPCommandChannel
from conpot.protocols.ftp.ftp_server import FTPServer
from conpot.protocols.ftp.ftp_utils import ftp_commands
from conpot.utils.server_tasks import spawn_test_server, teardown_test_server
from slugify import slugify
import ftplib  # Use ftplib's client for more authentic testing

# Fixed timestamp for mdtm/list assertions. Do not use freezegun here: it hands
# real time to the server worker threads but frozen time to others, which
# makes the FTP idle timeout fire on fresh connections.
FIXED_TIME = datetime(2018, 7, 15, 17, 51, 17)


class TestFTPServer(unittest.TestCase):
    """
    All tests are executed in a similar way. We run a valid/invalid FTP request/command and check for valid
    response. Testing is done by sending/receiving files in data channel related commands.
    Implementation Note: There are no explicit tests for active/passive mode. These are covered in list and nlst
    tests
    """

    def setUp(self):
        conpot_core.initialize_vfs()

        self.ftp_server, self.handle = spawn_test_server(FTPServer, "default", "ftp")
        self.client = ftplib.FTP()

        self.vfs, self.data_fs = conpot_core.get_vfs("ftp")

    def tearDown(self):
        if self.client:
            try:
                self.client.close()
            except ftplib.all_errors:
                pass

        teardown_test_server(self.ftp_server, self.handle)

    def client_connect(self):
        return self.client.connect(
            host=self.ftp_server.server.server_host,
            port=self.ftp_server.server.server_port,
        )

    def client_init(self):
        self.client_connect()
        self.client.login(user="nobody", passwd="nobody")

    def client_refresh(self):
        """
        Disconnect and reconnect a client
        """
        if self.client:
            self.client.quit()
            del self.client
        self.client = ftplib.FTP()
        self.client_connect()

    def _remove_data_fs_upload(self, file_name):
        """Remove data_fs copies of an uploaded file.

        Upload names embed a second-precision timestamp from sanitize_file_name(),
        so regenerating that name later is racy. Match on client address + slug.
        """
        host, port = self.client.sock.getsockname()[:2]
        prefix = f"({host}, {port})-"
        suffix = "-" + slugify(file_name)
        for name in self.data_fs.listdir("/"):
            if name.startswith(prefix) and name.endswith(suffix):
                self.data_fs.remove(name)

    def test_auth(self):
        """Test for user, pass and quit commands."""
        # test with anonymous
        self.assertEqual(self.client_connect(), "220 FTP server ready.")
        self.assertIn("Technodrome - Mouser Factory.", self.client.login())
        self.client_refresh()
        # test with registered user nobody:nobody
        self.assertIn(
            "Technodrome - Mouser Factory.",
            self.client.login(user="nobody", passwd="nobody"),
        )
        # testing with incorrect password
        # testing with incorrect username
        # try to access a command that requires auth with being authenticated.
        self.assertEqual(self.client.quit(), "221 Bye.")

    def test_help(self):
        # TODO: test help before login and after login.
        self.client_init()
        cmds = self.ftp_server.handler.config.enabled_commands
        [cmds.remove(i) for i in ("SITE HELP", "SITE CHMOD") if i in cmds]
        help_text = self.client.sendcmd("help")
        self.assertTrue(all([i in help_text for i in cmds]))

        # test command specific help
        for i in cmds:
            response = self.client.sendcmd("help {}".format(i))
            self.assertIn(ftp_commands[i]["help"], response)

        # test unrecognized command
        self.assertRaisesRegex(
            ftplib.error_perm,
            "501 Unrecognized command.",
            self.client.sendcmd,
            "help ABCD",
        )

    def test_noop(self):
        self.client_init()
        self.assertEqual(
            self.client.sendcmd("noop"), "200 I successfully done nothin'."
        )

    def test_command_channel_framing(self):
        """Pipelined and split writes must be framed on CRLF before dispatch."""
        from conpot.protocols.ftp.ftp_base_handler import FTPHandlerBase

        handler = object.__new__(FTPHandlerBase)
        handler.terminator = b"\r\n"
        handler.buffer_limit = 2048
        handler.client_address = ("127.0.0.1", 1234)
        handler.disconnect_client = True
        handler._cmd_channel_remainder = b""
        handler._command_channel_input_q = queue.Queue()
        handler.respond = lambda response: None

        # Two commands in one write (the CI failure mode for PORT+LIST).
        handler._enqueue_framed_commands(b"NOOP\r\nSYST\r\n")
        self.assertEqual(handler._command_channel_input_q.get(), b"NOOP\r\n")
        self.assertEqual(handler._command_channel_input_q.get(), b"SYST\r\n")
        self.assertEqual(handler._cmd_channel_remainder, b"")

        # Incomplete line waits for the terminator.
        handler._enqueue_framed_commands(b"NO")
        self.assertTrue(handler._command_channel_input_q.empty())
        handler._enqueue_framed_commands(b"OP\r\n")
        self.assertEqual(handler._command_channel_input_q.get(), b"NOOP\r\n")

        # End-to-end: pipelined NOOPs over a live connection.
        self.client_init()
        self.client.sock.sendall(b"NOOP\r\nNOOP\r\n")
        self.assertEqual(self.client.getresp(), "200 I successfully done nothin'.")
        self.assertEqual(self.client.getresp(), "200 I successfully done nothin'.")

    def test_stru(self):
        self.client_init()
        self.assertEqual(
            self.client.sendcmd("stru F"), "200 File transfer structure set to: F."
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "504 Unimplemented STRU type.",
            self.client.sendcmd,
            "stru P",
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "504 Unimplemented STRU type.",
            self.client.sendcmd,
            "stru R",
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "501 Unrecognized STRU type.",
            self.client.sendcmd,
            "stru invalid_stru_cmd",
        )

    def test_allo(self):
        self.client_init()
        self.assertEqual(
            self.client.sendcmd("allo 250"), "202 No storage allocation necessary."
        )

    def test_syst(self):
        self.client_init()
        self.assertEqual(self.client.sendcmd("syst"), "215 UNIX Type: L8")

    def test_mode(self):
        self.client_init()
        self.assertRaisesRegex(
            ftplib.error_perm,
            "501 Syntax error: command needs an argument",
            self.client.sendcmd,
            "mode",
        )
        self.assertEqual(self.client.sendcmd("mode S"), "200 Transfer mode set to: S")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "504 Unimplemented MODE type.",
            self.client.sendcmd,
            "mode B",
        )

    def test_site(self):
        self.client_init()
        self.assertRaisesRegex(
            ftplib.error_perm,
            "501 Syntax error: command needs an argument",
            self.client.sendcmd,
            "site",
        )

    def test_site_help(self):
        self.client_init()
        self.assertIn("Help SITE command successful.", self.client.sendcmd("site help"))
        self.assertIn("HELP", self.client.sendcmd("site help"))
        self.assertIn("CHMOD", self.client.sendcmd("site help"))

    def test_type(self):
        self.client_init()
        self.assertEqual(self.client.sendcmd("type I"), "200 Type set to: Binary.")
        self.assertEqual(self.client.sendcmd("type L8"), "200 Type set to: Binary.")
        self.assertEqual(self.client.sendcmd("type A"), "200 Type set to: ASCII.")
        self.assertEqual(self.client.sendcmd("type L7"), "200 Type set to: ASCII.")
        self.assertRaises(ftplib.error_perm, self.client.sendcmd, "type 234")

    def test_size(self):
        # TODO: test for a user who does not has permissions for size
        self.client_init()
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 SIZE not allowed in ASCII mode.",
            self.client.sendcmd,
            "size ftp_data.txt",
        )
        # change to mode to binary
        _ = self.client.sendcmd("type I")
        self.assertEqual(self.client.sendcmd("size ftp_data.txt"), "213 49")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 is not retrievable.",
            self.client.sendcmd,
            "size file_does_not_exist",
        )

    def test_pwd(self):
        self.client_init()
        self.assertEqual(
            self.client.sendcmd("pwd"), '257 "/" is the current directory.'
        )

    def test_mkd(self):
        # TODO: test for a user who does not has permissions to make directory
        self.client_init()
        self.assertEqual(
            self.client.sendcmd("mkd testing"), '257 "/testing" directory created.'
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 'mkd /../../testing/testing' points to a path which is "
            "outside the user's root directory.",
            self.client.sendcmd,
            "mkd /../../testing/testing",
        )
        _ = self.client.sendcmd("mkd testing/testing")
        self.assertEqual(
            self.client.sendcmd("mkd testing/testing/../demo"),
            '257 "/testing/demo" directory created.',
        )
        self.vfs.removedir("testing/testing")
        self.vfs.removedir("testing/demo")
        self.vfs.removedir("testing")

    def test_cwd(self):
        #  TODO: test for a user who does not has permissions to change directory
        self.client_init()
        # create a directory to cwd to.
        self.vfs.makedir("testing")
        self.assertEqual(
            self.client.sendcmd("cwd testing"),
            '250 "/testing" is the current directory.',
        )
        # check consistency with pwd
        self.assertEqual(
            self.client.sendcmd("pwd"), '257 "/testing" is the current directory.'
        )
        # test for cdup.
        self.assertEqual(
            self.client.sendcmd("cdup"), '250 "/" is the current directory.'
        )
        # make sure that user does not go - out of the root path.
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 'cwd ../' points to a path which is outside the user's "
            "root directory.",
            self.client.sendcmd,
            "cwd ../",
        )
        self.vfs.removedir("testing")

    def test_rmd(self):
        self.client_init()
        # let us create a temp dir for deleting
        self.vfs.makedir("tmp")
        self.assertEqual(self.client.sendcmd("rmd tmp"), "250 Directory removed.")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 Remove directory operation failed.",
            self.client.sendcmd,
            "rmd tmp",
        )
        # TODO: Test with user that has no or little permissions.
        # test for a user trying to delete '/'
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 Can't remove root directory.",
            self.client.sendcmd,
            "rmd /",
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 'rmd ../../' points to a path which is outside the user's root directory.",
            self.client.sendcmd,
            "rmd ../../",
        )

    def test_mdtm(self):
        # TODO : test for user that does not have permissions for mdtm
        self.client_init()
        self.vfs.settimes("ftp_data.txt", accessed=FIXED_TIME, modified=FIXED_TIME)
        # test for a file that already exists
        self.assertEqual(self.client.sendcmd("mdtm ftp_data.txt"), "213 20180715175117")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 /this_file_does_not_exist.txt is not retrievable",
            self.client.sendcmd,
            "mdtm this_file_does_not_exist.txt",
        )

    def test_dele(self):
        # TODO: check for a user who does not have permissions to delete a file!
        self.client_init()
        # let us create a temp file just for deleting.
        with self.vfs.open("/temp_file", mode="w") as _tmp:
            _tmp.write("This is just a temp file for testing rm")
        # delete that file
        self.assertEqual(self.client.sendcmd("dele temp_file"), "250 File removed.")
        # check for errors
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 Failed to delete file.",
            self.client.sendcmd,
            "dele temp_file",
        )

    def test_file_rename(self):
        # TODO: check for a user who does not have permissions to rename a file!
        self.client_init()
        # First we would do everything for a valid file and all valid params
        # check with invalid rnfr params
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 Can't rename home directory.",
            self.client.sendcmd,
            "rnfr /",
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "550 No such file or directory.",
            self.client.sendcmd,
            "rnfr file_DNE",
        )
        self.assertRaisesRegex(
            ftplib.error_perm,
            "503 Bad sequence of commands: use RNFR first.",
            self.client.sendcmd,
            "rnto /random_path",
        )
        # create a custom file to play with.
        try:
            # do a rnfr to rename file ftp_data.txt
            with self.vfs.open("/test_rename_file.txt", mode="w") as _test:
                _test.write("This is just a test file for rename testing of FTP server")
            self.assertEqual(
                self.client.sendcmd("rnfr test_rename_file.txt"),
                "350 Ready for destination name.",
            )
            self.assertEqual(
                self.client.sendcmd("rnto new_data.txt"), "250 Renaming ok."
            )
            # try for a case that would fail --
            # fixme: tests fail after trying to rename files once they have been renamed.
            # self.assertEqual(self.client.sendcmd('rnfr new_data.txt'), '350 Ready for destination name.')
            # self.assertRaisesRegex(ftplib.error_perm, '501 can\'t decode command.', self.client.sendcmd,
            #                        'rnto Very / Unsafe / file\nname hähä \n\r .txt')
        finally:
            self.vfs.remove("new_data.txt")

    def test_site_chmod(self):
        # TODO: check for a user who does not have permissions to do chmod!
        self.client_init()
        # change permissions
        self.client.sendcmd("site chmod 644 ftp_data.txt")
        self.assertEqual(self.vfs.get_permissions("ftp_data.txt"), "rw-r--r--")

    def test_stat(self):
        # TODO: check for a user who does not have permissions to do stat!
        self.client_init()
        # do stat without args
        self.assertIn(
            "Logged in as: nobody\n TYPE: ASCII; STRUcture: File; MODE: Stream\n",
            self.client.sendcmd("stat"),
        )
        self.assertIn("ftp_data.txt", self.client.sendcmd("stat /"))

    # ------ Data channel related. -----

    @staticmethod
    def _port_handler():
        handler = object.__new__(FTPCommandChannel)
        handler._data_channel = False
        handler.disconnect_client = True
        handler.active_passive_mode = None
        handler.client_address = ("127.0.0.1", 1234)
        handler.cli_ip = None
        handler.cli_port = None
        handler._data_sock = None
        handler.respond = mock.Mock()
        return handler

    def test_port_rejects_foreign_addresses_before_connect(self):
        for port_arg in (
            "10,0,0,1,195,80",
            "+10,0,0,1,195,80",
            "127,0,0,2,195,80",
        ):
            with self.subTest(port_arg=port_arg):
                handler = self._port_handler()

                with mock.patch(
                    "conpot.protocols.ftp.ftp_handler.socket.socket"
                ) as socket_factory:
                    handler.do_PORT(port_arg)

                socket_factory.assert_not_called()
                handler.respond.assert_called_once_with(
                    b"501 Rejected data connection to foreign address."
                )
                self.assertIsNone(handler.active_passive_mode)
                self.assertIsNone(handler.cli_ip)
                self.assertIsNone(handler.cli_port)
                self.assertIsNone(handler._data_sock)

    def test_port_rejection_preserves_active_data_channel(self):
        handler = self._port_handler()
        existing_socket = object()
        handler._data_channel = True
        handler.active_passive_mode = "PORT"
        handler.cli_ip = "127.0.0.1"
        handler.cli_port = 40000
        handler._data_sock = existing_socket
        handler.stop_data_channel = mock.Mock()

        with mock.patch(
            "conpot.protocols.ftp.ftp_handler.socket.socket"
        ) as socket_factory:
            handler.do_PORT("10,0,0,1,195,80")

        handler.stop_data_channel.assert_not_called()
        socket_factory.assert_not_called()
        handler.respond.assert_called_once_with(
            b"501 Rejected data connection to foreign address."
        )
        self.assertEqual(handler.active_passive_mode, "PORT")
        self.assertEqual(handler.cli_ip, "127.0.0.1")
        self.assertEqual(handler.cli_port, 40000)
        self.assertIs(handler._data_sock, existing_socket)

    def test_port_allows_control_peer(self):
        handler = self._port_handler()

        with mock.patch(
            "conpot.protocols.ftp.ftp_handler.socket.socket"
        ) as socket_factory:
            handler.do_PORT("127,000,0,1,195,80")

        data_socket = socket_factory.return_value
        # Bounded blocking socket: connect/recv/send must not wait forever.
        data_socket.settimeout.assert_called_once_with(handler._data_sock_timeout)
        data_socket.connect.assert_called_once_with(("127.0.0.1", 50000))
        handler.respond.assert_called_once_with(
            b"200 PORT Command Successful. Consider using PASV."
        )
        self.assertEqual(handler.active_passive_mode, "PORT")
        self.assertEqual(handler.cli_ip, "127.0.0.1")
        self.assertEqual(handler.cli_port, 50000)
        self.assertIs(handler._data_sock, data_socket)

    def test_list(self):
        # TODO: check for a user who does not have permissions to do list!
        self.client_init()
        self.vfs.settimes("ftp_data.txt", accessed=FIXED_TIME, modified=FIXED_TIME)
        # Do a list of directory for passive mode
        _pasv_list = list()
        self.client.retrlines("LIST", _pasv_list.append)
        # FIXED_TIME is older than 180 days, so LIST shows the year instead of HH:MM.
        self.assertEqual(
            ["-rwxrwxrwx   1 nobody   ftp            49 Jul 15  2018 ftp_data.txt"],
            _pasv_list,
        )
        # check list for active mode
        _actv_list = list()
        self.client.set_pasv(False)
        self.client.retrlines("LIST", _actv_list.append)
        # FIXED_TIME is older than 180 days, so LIST shows the year instead of HH:MM.
        self.assertEqual(
            ["-rwxrwxrwx   1 nobody   ftp            49 Jul 15  2018 ftp_data.txt"],
            _actv_list,
        )
        # response from active and pasv mode should be same.

    def test_nlist(self):
        # TODO: check for a user who does not have permissions to do nlst!
        self.client_init()
        # Do a list of directory
        _pasv_list = list()
        self.client.retrlines("NLST", _pasv_list.append)
        self.assertEqual(["ftp_data.txt"], _pasv_list)
        # check list for active mode
        _actv_list = list()
        self.client.set_pasv(False)
        self.client.retrlines("NLST", _actv_list.append)
        self.assertEqual(["ftp_data.txt"], _actv_list)

    def test_retr(self):
        """Test retr or downloading a file from the server."""
        self.client_init()
        _path = os.path.join(
            "".join(conpot.__path__), "tests", "data", "data_temp_fs", "ftp"
        )
        with open(_path + "/ftp_testing_retr.txt", mode="wb") as _file:
            self.client.retrbinary("retr ftp_data.txt", _file.write)
        buffer = ""
        with open(_path + "/ftp_testing_retr.txt", mode="r") as _file:
            buffer += _file.readline()
        self.assertEqual(buffer, "This is just a test file for Conpot's FTP server\n")
        os.remove(_path + "/ftp_testing_retr.txt")

    def test_rein(self):
        self.client_init()
        self.assertEqual(self.client.sendcmd("rein"), "230 Ready for new user.")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "503 Login with USER first.",
            self.client.sendcmd,
            "pass testing",
        )
        # TODO: Add test with existing transfer in progress.

    def test_stor(self):
        # let us test by uploading a file called ftp_testing.txt
        self.client_init()
        _path = os.path.join(
            "".join(conpot.__path__), "tests", "data", "test_data_fs", "ftp"
        )
        with open(_path + "/ftp_testing.txt", mode="rb") as _file:
            self.client.storbinary("stor ftp_testing_stor.txt", _file)
        self.assertIn(
            "ftp_testing_stor.txt", self.ftp_server.handler.config.vfs.listdir("/")
        )
        self.vfs.remove("ftp_testing_stor.txt")
        self._remove_data_fs_upload("ftp_testing_stor.txt")

    def _assert_vfs_lock_free(self, timeout=5):
        lock = self.ftp_server.handler.config.vfs.lock()
        self.assertTrue(lock.acquire(timeout=timeout), "VFS lock is still held")
        lock.release()

    def test_stor_without_data_channel_does_not_hang(self):
        # STOR before PORT/PASV used to park the worker thread forever while
        # holding the shared VFS lock (cross-protocol DoS via executor exhaustion).
        self.client.timeout = 10
        self.client_connect()
        self.client.login()  # anonymous, enabled in the default template
        with self.assertRaisesRegex(ftplib.error_temp, "^425"):
            self.client.sendcmd("STOR no_data_channel.txt")
        self.client.close()
        self.client = ftplib.FTP(timeout=10)
        self._assert_vfs_lock_free()
        self.assertNotIn("no_data_channel.txt", self.vfs.listdir("/"))
        # The server must still serve uploads.
        self.test_stor()

    def test_stor_idle_data_channel_times_out(self):
        self.client.timeout = 20
        self.client_init()
        self.client.voidcmd("TYPE I")
        host, port = self.client.makepasv()
        with socket.create_connection((host, port), timeout=10):
            self.assertTrue(self.client.sendcmd("STOR idle.txt").startswith("125"))
            with self.assertRaisesRegex(ftplib.error_temp, "^426"):
                self.client.getresp()
        self._assert_vfs_lock_free()
        self.assertNotIn("idle.txt", self.vfs.listdir("/"))

    def _stor_raw(self, file_name, payload, cmd="STOR"):
        """Upload over a raw PASV socket; return the final control reply."""
        self.client.voidcmd("TYPE I")
        host, port = self.client.makepasv()
        with socket.create_connection((host, port), timeout=10) as data_sock:
            self.assertTrue(self.client.sendcmd(f"{cmd} {file_name}").startswith("125"))
            try:
                data_sock.sendall(payload)
            except OSError:
                pass  # the server may drop the data connection mid-upload
        return self.client.getresp()

    def test_stor_over_size_limit(self):
        # Uploads used to be buffered whole in memory, with no size limit.
        quota = self.ftp_server.handler.config.upload_quota
        quota.max_upload_size = 8192
        stored_before = quota.total_upload_bytes
        self.client.timeout = 20
        self.client_init()
        with self.assertRaisesRegex(ftplib.error_perm, "^552"):
            self._stor_raw("too_big.bin", b"A" * (64 * 1024))
        self._assert_vfs_lock_free()
        self.assertNotIn("too_big.bin", self.vfs.listdir("/"))
        self.assertEqual(quota.total_upload_bytes, stored_before)
        suffix = "-" + slugify("too_big.bin")
        self.assertFalse(
            [n for n in self.data_fs.listdir("/") if n.endswith(suffix)],
            "partial upload was copied to data_fs",
        )
        # An upload of exactly the limit still succeeds.
        self.assertTrue(self._stor_raw("at_limit.bin", b"B" * 8192).startswith("226"))
        self.assertEqual(self.vfs.getsize("at_limit.bin"), 8192)
        self.assertEqual(quota.total_upload_bytes, stored_before + 8192)
        self.vfs.remove("at_limit.bin")
        self._remove_data_fs_upload("at_limit.bin")

    def test_stor_over_total_quota(self):
        quota = self.ftp_server.handler.config.upload_quota
        quota.total_upload_bytes = quota.max_total_upload_size
        self.client.timeout = 10
        self.client_init()
        with self.assertRaisesRegex(ftplib.error_perm, "^552"):
            self.client.storbinary("stor over_quota.txt", io.BytesIO(b"data"))
        self.assertNotIn("over_quota.txt", self.vfs.listdir("/"))
        # The control connection still works.
        self.assertTrue(self.client.voidcmd("NOOP").startswith("200"))

    def test_appe_over_size_limit(self):
        # The limit applies to the resulting file, not just the appended bytes.
        quota = self.ftp_server.handler.config.upload_quota
        quota.max_upload_size = 100
        _file_name = "ftp_appe_limit.txt"
        with self.vfs.open(_file_name, mode="wb") as _server_file:
            _server_file.write(b"x" * 90)
        try:
            self.client.timeout = 20
            self.client_init()
            with self.assertRaisesRegex(ftplib.error_perm, "^552"):
                self._stor_raw(_file_name, b"y" * 20, cmd="APPE")
            self.assertEqual(self.vfs.getsize(_file_name), 90)
        finally:
            self.vfs.remove(_file_name)

    def test_stor_file_count_limit(self):
        # Empty uploads cost no bytes, but each one is a new data_fs file.
        quota = self.ftp_server.handler.config.upload_quota
        quota.max_upload_files = quota.total_upload_files + 1
        self.client.timeout = 10
        self.client_init()
        self.client.storbinary("stor ftp_count_one.txt", io.BytesIO(b""))
        with self.assertRaisesRegex(ftplib.error_perm, "^552"):
            self.client.storbinary("stor ftp_count_two.txt", io.BytesIO(b""))
        self.assertNotIn("ftp_count_two.txt", self.vfs.listdir("/"))
        self.vfs.remove("ftp_count_one.txt")
        self._remove_data_fs_upload("ftp_count_one.txt")

    def test_stor_empty_file(self):
        self.client.timeout = 10
        self.client_init()
        self.client.storbinary("stor ftp_empty_stor.txt", io.BytesIO(b""))
        self.assertEqual(self.vfs.getsize("ftp_empty_stor.txt"), 0)
        self.vfs.remove("ftp_empty_stor.txt")
        self._remove_data_fs_upload("ftp_empty_stor.txt")

    def test_appe(self):
        self.client_init()
        _data_1 = "This is just a test!\n"
        _data_2 = "This is another test\n"
        _file_name = "ftp_appe_test.txt"

        with self.vfs.open(_file_name, mode="w") as _server_file:
            _server_file.write(_data_1)

        try:
            with NamedTemporaryFile(mode="w+") as _temp:
                _temp.write(_data_2)
                _temp.flush()

                with open(_temp.name, mode="rb+") as _source:
                    self.client.storbinary(f"appe {_file_name}", _source)

            with self.vfs.open(_file_name, mode="r") as _server_file:
                _file_contents = _server_file.read()

            self.assertEqual(_file_contents, _data_1 + _data_2)
        finally:
            self.vfs.remove(_file_name)
            self._remove_data_fs_upload(_file_name)

    def test_abor(self):
        self.client_init()
        self.assertEqual(self.client.sendcmd("abor"), "225 No transfer to abort.")

    def test_rest(self):
        self.client_init()
        # Let us test error conditions first.
        self.client.sendcmd("type i")
        self.assertRaises(ftplib.error_perm, self.client.sendcmd, "rest")
        self.assertRaises(ftplib.error_perm, self.client.sendcmd, "rest str")
        self.assertRaises(ftplib.error_perm, self.client.sendcmd, "rest -1")
        self.assertRaises(ftplib.error_perm, self.client.sendcmd, "rest 10.1")
        # REST is not supposed to be allowed in ASCII mode
        self.client.sendcmd("type a")
        self.assertRaisesRegex(
            ftplib.error_perm,
            "501 Resuming transfers not allowed in ASCII mode.",
            self.client.sendcmd,
            "rest 10",
        )
        # Fixme: test rest while an actual transfer is going on.

    def test_stou(self):
        # fixme: incomplete test.
        self.client_init()
        self.client.sendcmd("type i")
        self.client.sendcmd("rest 10")
        self.assertRaisesRegex(
            ftplib.error_temp, "Can't STOU while REST", self.client.sendcmd, "stou"
        )

    def test_max_retries(self):
        """client should raise an error when max retries are reached."""
        self.client_connect()
        self.assertRaises(
            ftplib.error_perm, self.client.login, user="nobody", passwd="incorrect_pass"
        )
        self.assertRaises(
            ftplib.error_perm, self.client.login, user="nobody", passwd="incorrect_pass"
        )
        self.assertRaises(
            ftplib.error_perm, self.client.login, user="nobody", passwd="incorrect_pass"
        )
        self.assertRaisesRegex(
            ftplib.error_temp,
            "421 Too many connections. Service temporarily unavailable.",
            self.client.login,
            user="nobody",
            passwd="incorrect_pass",
        )
