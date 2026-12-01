import unittest
import filecmp
import gc
import os
import socket
import time
from tftpy import TftpClient

import conpot
import conpot.core as conpot_core
from conpot.protocols.tftp.tftp_server import TftpServer
from conpot.utils.server_tasks import (
    drain_log_queue,
    get_log_event,
    spawn_test_server,
    teardown_test_server,
)


class TestTFTPServer(unittest.TestCase):
    def setUp(self):
        conpot_core.initialize_vfs()

        self.tftp_server, self.handle = spawn_test_server(
            TftpServer, template="default", protocol="tftp"
        )

        self.client = TftpClient(
            self.tftp_server.server.server_host, self.tftp_server.server.server_port
        )
        self._test_file = "/".join(
            conpot.__path__ + ["tests/data/test_data_fs/tftp/test.txt"]
        )

    def tearDown(self):
        teardown_test_server(self.tftp_server, self.handle)

    def _wait_uploaded(self, data_fs, needle="test-txt", timeout=3.0):
        # Handle runs in a thread-pool executor; context.end() copies to
        # data_fs after the client has already seen the final ACK.
        deadline = time.time() + timeout
        while time.time() < deadline:
            matches = [i for i in data_fs.listdir("./") if needle in i]
            if matches:
                return matches[0]
            time.sleep(0.05)
        self.fail("uploaded TFTP file matching %r not found" % needle)

    def test_tftp_upload(self):
        """Testing TFTP upload files."""
        self.client.upload("test.txt", self._test_file)
        _, _data_fs = conpot_core.get_vfs("tftp")
        _file = self._wait_uploaded(_data_fs)
        self.assertEqual(
            _data_fs.readtext(_file),
            "This is just a test file for Conpot's TFTP server\n",
        )
        _data_fs.remove(_file)

    def test_mkdir_upload(self):
        """Testing TFTP upload files - while recursively making directories as per the TFTP path."""
        self.client.upload("/dir/dir/test.txt", self._test_file)
        _, _data_fs = conpot_core.get_vfs("tftp")
        _file = self._wait_uploaded(_data_fs)
        self.assertEqual(
            _data_fs.readtext(_file),
            "This is just a test file for Conpot's TFTP server\n",
        )
        _data_fs.remove(_file)

    def test_tftp_download(self):
        _dst_path = "/".join(
            conpot.__path__ + ["tests/data/data_temp_fs/tftp/download"]
        )
        try:
            self.client.download("tftp_data.txt", _dst_path)
            self.assertTrue(filecmp.cmp(_dst_path, self._test_file))
        finally:
            _, _data_fs = conpot_core.get_vfs("tftp")
            _data_fs.remove("download")

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc/self/fd")
    def test_wrq_outside_root_does_not_leak_socket(self):
        """A WRQ whose filename escapes the root must close its transfer socket
        and log CONNECTION_LOST (issue #689)."""
        n_requests = 5
        wrq = b"\x00\x02" + b"../../../../tmp/conpot-tftp-poc" + b"\x00octet\x00"
        addr = (
            self.tftp_server.server.server_host,
            self.tftp_server.server.server_port,
        )
        drain_log_queue(self.handle)
        # Leaked sockets sit in reference cycles; keep the cyclic GC from
        # closing them behind our back so the test sees the leak.
        gc.disable()
        try:
            baseline = len(os.listdir("/proc/self/fd"))
            client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for _ in range(n_requests):
                    client.sendto(wrq, addr)
                    time.sleep(0.05)
            finally:
                client.close()

            lost = 0
            deadline = time.monotonic() + 5.0
            while lost < n_requests and time.monotonic() < deadline:
                try:
                    event = get_log_event(self.handle, timeout=0.5)
                except TimeoutError:
                    continue
                if event.get("event_type") == "CONNECTION_LOST":
                    lost += 1
            self.assertEqual(lost, n_requests)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if len(os.listdir("/proc/self/fd")) <= baseline:
                    break
                time.sleep(0.05)
            self.assertLessEqual(len(os.listdir("/proc/self/fd")), baseline)
        finally:
            gc.enable()
        self.assertFalse(os.path.exists("/tmp/conpot-tftp-poc"))
