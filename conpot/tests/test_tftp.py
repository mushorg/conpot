import asyncio
import unittest
import filecmp
import gc
import os
import socket
import tempfile
import time
from tftpy import TftpClient, TftpException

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

    # Upload limits and multi-block transfers (#710).

    def _source_file(self, size):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "wb") as f:
            f.write(os.urandom(size))
        self.addCleanup(os.remove, path)
        return path

    def _data_fs_uploads(self, needle):
        _, data_fs = conpot_core.get_vfs("tftp")
        return [name for name in data_fs.listdir("./") if needle in name]

    def _wait_until(self, condition, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return condition()

    def test_multi_block_upload(self):
        # 120 blocks of 512 bytes; only the first block used to be handled.
        src = self._source_file(60 * 1024)
        self.client.upload("multiblock.bin", src, timeout=5)
        _, data_fs = conpot_core.get_vfs("tftp")
        name = self._wait_uploaded(data_fs, needle="multiblock-bin")
        self.addCleanup(data_fs.remove, name)
        with open(src, "rb") as f:
            self.assertEqual(data_fs.readbytes(name), f.read())

    def test_multi_block_download(self):
        vfs = self.tftp_server.vfs
        payload = os.urandom(10 * 1024)
        with vfs.open("bigdownload.bin", "wb") as f:
            f.write(payload)
        self.addCleanup(vfs.remove, "bigdownload.bin")
        fd, dst = tempfile.mkstemp()
        os.close(fd)
        self.addCleanup(os.remove, dst)
        self.client.download("bigdownload.bin", dst, timeout=5)
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_upload_over_size_limit_is_refused_and_removed(self):
        quota = self.tftp_server.upload_quota
        quota.max_upload_size = 2048
        before = (quota.total_upload_bytes, quota.total_upload_files)
        with self.assertRaises(TftpException):
            self.client.upload("toobig.bin", self._source_file(8 * 1024), timeout=5)
        vfs = self.tftp_server.vfs
        self.assertTrue(
            self._wait_until(lambda: not vfs.exists("toobig.bin")),
            "partial upload left in the VFS",
        )
        self.assertEqual(self._data_fs_uploads("toobig-bin"), [])
        self.assertEqual((quota.total_upload_bytes, quota.total_upload_files), before)

    def test_upload_refused_when_quota_full_keeps_existing_file(self):
        quota = self.tftp_server.upload_quota
        vfs = self.tftp_server.vfs
        with vfs.open("keep.bin", "wb") as f:
            f.write(b"original")
        self.addCleanup(vfs.remove, "keep.bin")
        src = self._source_file(100)
        for counter, limit in (
            ("total_upload_bytes", "max_total_upload_size"),
            ("total_upload_files", "max_upload_files"),
        ):
            saved = getattr(quota, counter)
            setattr(quota, counter, getattr(quota, limit))
            try:
                with self.assertRaises(TftpException):
                    self.client.upload("keep.bin", src, timeout=5)
            finally:
                setattr(quota, counter, saved)
            time.sleep(0.2)
            with vfs.open("keep.bin", "rb") as f:
                self.assertEqual(f.read(), b"original", counter)
        self.assertEqual(self._data_fs_uploads("keep-bin"), [])

    def test_upload_file_count_limit(self):
        quota = self.tftp_server.upload_quota
        quota.max_upload_files = quota.total_upload_files + 1
        src = self._source_file(100)
        self.client.upload("countone.bin", src, timeout=5)
        _, data_fs = conpot_core.get_vfs("tftp")
        self.addCleanup(self.tftp_server.vfs.remove, "countone.bin")
        name = self._wait_uploaded(data_fs, needle="countone-bin")
        self.addCleanup(data_fs.remove, name)
        with self.assertRaises(TftpException):
            self.client.upload("counttwo.bin", src, timeout=5)
        self.assertEqual(self._data_fs_uploads("counttwo-bin"), [])

    def test_session_time_limit(self):
        # conpot_protocol's wrapper forwards reads only; set on the server.
        self.tftp_server.wrapped.MAX_SESSION_TIME = 0
        with self.assertRaises(TftpException):
            self.client.upload("slow.bin", self._source_file(4096), timeout=5)
        vfs = self.tftp_server.vfs
        self.assertTrue(self._wait_until(lambda: not vfs.exists("slow.bin")))

    def test_abandoned_wrq_ends_after_one_timeout(self):
        # A bare WRQ used to hold a worker for every retry once transfers
        # looped; without any DATA it must give up after one timeout.
        self.tftp_server.wrapped.timeout = 0.5
        addr = (
            self.tftp_server.server.server_host,
            self.tftp_server.server.server_port,
        )
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(2)
        try:
            client.sendto(b"\x00\x02abandoned.bin\x00octet\x00", addr)
            ack, _ = client.recvfrom(516)
        finally:
            client.close()
        self.assertEqual(ack[:4], b"\x00\x04\x00\x00")
        started = time.monotonic()
        self.assertTrue(
            self._wait_until(lambda: self.tftp_server._active_sessions == 0, 3.0)
        )
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(self.tftp_server.vfs.exists("abandoned.bin"))

    def test_ipv6_only_host_is_refused(self):
        with self.assertRaises(ValueError):
            asyncio.run(self.tftp_server.start("::1", 0))

    def test_ipv6_peer_is_ignored(self):
        result = self.tftp_server.handle(
            b"\x00\x02ipv6.bin\x00octet\x00", ("2001:db8::5", 4000)
        )
        self.assertIsNone(result)
        self.assertEqual(self.tftp_server._active_sessions, 0)
        self.assertFalse(self.tftp_server.vfs.exists("ipv6.bin"))
