# Copyright (C) 2014  Johnny Vestergaard <jkv@unixcluster.dk>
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

import os
import socket
import unittest

from crc16.crc16pure import crc16xmodem

import conpot
from conpot.protocols.kamstrup_meter import kamstrup_constants, messages
from conpot.protocols.kamstrup_meter.command_responder import CommandResponder
from conpot.protocols.kamstrup_meter.kamstrup_server import KamstrupServer
from conpot.protocols.kamstrup_meter.request_parser import (
    MAX_FRAME_SIZE,
    KamstrupRequestParser,
)
from conpot.templates.parse import parse_toml_config
from conpot.utils.networking import chr_py3
from conpot.utils.server_tasks import spawn_test_server, teardown_test_server


def _build_login_request(comm_address, pin_code):
    """Build a framed KMP login request (CID 0x92) with CRC and EOT."""
    body = [
        comm_address,
        messages.KamstrupRequestLogin.command_byte,
        (pin_code >> 8) & 0xFF,
        pin_code & 0xFF,
    ]
    crc = crc16xmodem(bytes(body))
    frame = [0x80] + body + [crc >> 8, crc & 0xFF, 0x0D]
    return bytes(frame)


def _build_frame(body):
    """Frame a KMP request body (address, command, payload) with CRC, escaping and EOT."""
    crc = crc16xmodem(bytes(body))
    frame = [0x80]
    for b in list(body) + [crc >> 8, crc & 0xFF]:
        if b in kamstrup_constants.NEED_ESCAPE:
            frame += [kamstrup_constants.ESCAPE, b ^ 0xFF]
        else:
            frame.append(b)
    frame.append(0x0D)
    return bytes(frame)


class TestKamstrup(unittest.TestCase):
    def setUp(self):
        # get the conpot directory
        self.dir_name = os.path.dirname(conpot.__file__)
        self.request_parser = KamstrupRequestParser()
        meter_cfg = parse_toml_config(
            os.path.join(
                self.dir_name, "templates", "kamstrup_382", "kamstrup_meter.toml"
            )
        )["kamstrup_meter"]
        self.command_responder = CommandResponder(meter_cfg)
        self.login_pin = meter_cfg.get("login_pin", 12345)

        self.kamstrup_management_server, self.server_handle = spawn_test_server(
            KamstrupServer, "kamstrup_382", "kamstrup_meter"
        )

    def tearDown(self):
        teardown_test_server(self.kamstrup_management_server, self.server_handle)

    def test_request_get_register(self):
        # requesting register 1033
        request_bytes = (0x80, 0x3F, 0x10, 0x01, 0x04, 0x09, 0x18, 0x6D, 0x0D)
        for i in range(0, len(request_bytes)):
            self.request_parser.add_byte(chr(request_bytes[i]))
            if i < len(request_bytes) - 1:
                # parser returns None until it can put together an entire message
                self.assertEqual(self.request_parser.get_request(), None)

        parsed_request = self.request_parser.get_request()
        response = self.command_responder.respond(parsed_request)

        self.assertEqual(len(response.registers), 1)
        self.assertEqual(response.registers[0].name, 1033)
        # we should have no left overs
        self.assertEqual(len(self.request_parser.bytes), 0)

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", self.kamstrup_management_server.server.server_port))
        s.sendall(
            chr_py3(0x80)
            + chr_py3(0x3F)
            + chr_py3(0x10)
            + chr_py3(0x01)
            + chr_py3(0x04)
            + chr_py3(0x09)
            + chr_py3(0x18)
            + chr_py3(0x6D)
            + chr_py3(0x0D)
        )
        data = s.recv(1024)
        s.close()
        # FIXME: verify bytes received from server - ask jkv?
        pkt = [hex(data[i]) for i in range(len(data))]
        self.assertTrue(("0x40" in pkt) and ("0x3f" in pkt) and ("0xd" in pkt))

    def test_login_accepted(self):
        frame = _build_login_request(0x3F, self.login_pin)
        for b in frame:
            self.request_parser.add_byte(chr(b))
        parsed = self.request_parser.get_request()
        self.assertIsInstance(parsed, messages.KamstrupRequestLogin)
        self.assertEqual(parsed.pin_code, self.login_pin)

        response = self.command_responder.respond(parsed)
        self.assertIsInstance(response, messages.KamstrupResponseLogin)
        self.assertEqual(response.status, messages.KamstrupResponseLogin.STATUS_OK)

        serialized = response.serialize()
        self.assertEqual(serialized[0], 0x40)
        self.assertEqual(serialized[1], 0x3F)
        self.assertEqual(serialized[2], 0x92)
        self.assertEqual(serialized[3], 0x00)
        self.assertEqual(serialized[-1], 0x0D)

    def test_login_denied(self):
        wrong_pin = (self.login_pin + 1) % 65536
        frame = _build_login_request(0x3F, wrong_pin)
        for b in frame:
            self.request_parser.add_byte(chr(b))
        parsed = self.request_parser.get_request()
        response = self.command_responder.respond(parsed)
        self.assertEqual(response.status, messages.KamstrupResponseLogin.STATUS_DENIED)

    def test_login_over_socket(self):
        frame = _build_login_request(0x3F, self.login_pin)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(("127.0.0.1", self.kamstrup_management_server.server.server_port))
        s.sendall(frame)
        data = s.recv(1024)
        s.close()
        self.assertEqual(data[0], 0x40)
        self.assertEqual(data[1], 0x3F)
        self.assertEqual(data[2], 0x92)
        self.assertEqual(data[3], 0x00)
        self.assertEqual(data[-1], 0x0D)

    def test_skipped_bytes_not_logged_per_byte(self):
        with self.assertNoLogs(
            "conpot.protocols.kamstrup_meter.request_parser", level="INFO"
        ):
            for _ in range(1000):
                self.request_parser.add_byte(chr(0))
            self.assertIsNone(self.request_parser.get_request())

    def _feed(self, data):
        for b in data:
            self.request_parser.add_byte(chr(b))

    def test_short_frames_dropped(self):
        for frame in (b"\x80\x0d", b"\x80\x01\x0d", b"\x80\x01\x02\x03\x0d"):
            self._feed(frame)
            self.assertIsNone(self.request_parser.get_request())
            self.assertEqual(len(self.request_parser.bytes), 0)
        # the parser is still usable afterwards
        self._feed(_build_login_request(0x3F, self.login_pin))
        parsed = self.request_parser.get_request()
        self.assertIsInstance(parsed, messages.KamstrupRequestLogin)

    def test_bad_crc_dropped(self):
        frame = bytearray(_build_login_request(0x3F, self.login_pin))
        frame[-2] ^= 0x01
        self._feed(frame)
        self.assertIsNone(self.request_parser.get_request())
        self.assertEqual(len(self.request_parser.bytes), 0)

    def test_malformed_payload_with_valid_crc_dropped(self):
        # register request with no register count byte
        self._feed(
            _build_frame([0x3F, messages.KamstrupRequestGetRegisters.command_byte])
        )
        self.assertIsNone(self.request_parser.get_request())

    def test_oversized_frame_discarded(self):
        self._feed(b"\x80" + b"\x41" * (MAX_FRAME_SIZE * 2))
        self.assertIsNone(self.request_parser.get_request())
        self.assertLessEqual(len(self.request_parser.frame), MAX_FRAME_SIZE)
        self.assertFalse(self.request_parser.parsing)
        self._feed(_build_login_request(0x3F, self.login_pin))
        parsed = self.request_parser.get_request()
        self.assertIsInstance(parsed, messages.KamstrupRequestLogin)

    def test_unterminated_frame_does_not_accumulate(self):
        # each call must consume its input, not rescan everything sent so far
        self._feed(b"\x80")
        for _ in range(256):
            self._feed(b"\x41" * 1024)
            self.assertIsNone(self.request_parser.get_request())
            self.assertEqual(len(self.request_parser.bytes), 0)
            self.assertLessEqual(len(self.request_parser.frame), MAX_FRAME_SIZE + 1)

    def test_escaped_bytes_decoded_once(self):
        # 0x1b and 0x0d in the PIN must be escaped on the wire; calling
        # get_request after every byte must not decode them a second time
        pin = 0x1B0D
        frame = _build_frame(
            [0x3F, messages.KamstrupRequestLogin.command_byte, pin >> 8, pin & 0xFF]
        )
        parsed = None
        for b in frame:
            self.request_parser.add_byte(chr(b))
            parsed = self.request_parser.get_request()
        self.assertIsInstance(parsed, messages.KamstrupRequestLogin)
        self.assertEqual(parsed.pin_code, pin)

    def test_back_to_back_frames(self):
        self._feed(_build_login_request(0x3F, 1111) + _build_login_request(0x3F, 2222))
        first = self.request_parser.get_request()
        second = self.request_parser.get_request()
        self.assertEqual(first.pin_code, 1111)
        self.assertEqual(second.pin_code, 2222)
        self.assertIsNone(self.request_parser.get_request())
        self.assertEqual(len(self.request_parser.bytes), 0)

    def test_short_frame_over_socket_then_login(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(("127.0.0.1", self.kamstrup_management_server.server.server_port))
        s.sendall(b"\x80\x0d" + _build_login_request(0x3F, self.login_pin))
        data = s.recv(1024)
        s.close()
        self.assertEqual(data[0], 0x40)
        self.assertEqual(data[2], 0x92)
        self.assertEqual(data[3], 0x00)
