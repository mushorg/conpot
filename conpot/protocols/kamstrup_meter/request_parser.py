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

import logging

from crc16.crc16pure import crc16xmodem

from . import kamstrup_constants
from .messages import (
    KamstrupRequestGetRegisters,
    KamstrupRequestLogin,
    KamstrupRequestUnknown,
)

logger = logging.getLogger(__name__)

# magic + communication address + command byte + two CRC bytes
MIN_FRAME_SIZE = 5
# real KMP requests are well below 100 bytes; anything larger is junk
MAX_FRAME_SIZE = 512


class KamstrupRequestParser(object):
    def __init__(self):
        # raw bytes received but not yet consumed
        self.bytes = list()
        # un-escaped bytes of the frame being assembled, starting with the magic
        self.frame = list()
        self.parsing = False
        self.data_escaped = False
        self.request_map = {
            KamstrupRequestGetRegisters.command_byte: KamstrupRequestGetRegisters,
            KamstrupRequestLogin.command_byte: KamstrupRequestLogin,
        }

    def add_byte(self, byte):
        self.bytes.append(ord(byte))

    def _reset_frame(self):
        self.frame = list()
        self.parsing = False
        self.data_escaped = False

    def get_request(self):
        # Every received byte is looked at exactly once: consumed input is
        # dropped from self.bytes and the partial frame is kept in self.frame,
        # so repeated calls on a growing buffer stay linear.
        for position, d in enumerate(self.bytes):
            if not self.parsing:
                if d == kamstrup_constants.REQUEST_MAGIC:
                    self.parsing = True
                    self.frame = [d]
                else:
                    # one line per byte would let any client flood the log
                    logger.debug(
                        "Kamstrup skipping byte, expected request magic but got: %s",
                        hex(d),
                    )
                continue

            if self.data_escaped:
                self.frame.append(d ^ 0xFF)
                self.data_escaped = False
            elif d == kamstrup_constants.ESCAPE:
                self.data_escaped = True
            elif d == kamstrup_constants.REQUEST_MAGIC:
                # an unescaped magic can only start a new frame
                logger.debug("Kamstrup request magic inside frame, resyncing.")
                self.frame = [d]
            elif d == kamstrup_constants.EOT_MAGIC:
                frame = self.frame
                self._reset_frame()
                request = self._build_request(frame)
                if request is not None:
                    del self.bytes[: position + 1]
                    return request
            else:
                self.frame.append(d)

            if len(self.frame) > MAX_FRAME_SIZE:
                logger.debug(
                    "Kamstrup request exceeds %s bytes, discarding.", MAX_FRAME_SIZE
                )
                self._reset_frame()

        self.bytes.clear()
        return None

    def _build_request(self, frame):
        # frame: request magic, communication address, command byte,
        # payload..., CRC high, CRC low
        if len(frame) < MIN_FRAME_SIZE:
            logger.debug("Kamstrup request too short (%s bytes).", len(frame))
            return None
        if not self.valid_crc(frame[1:]):
            logger.debug("Kamstrup CRC check failed for request.")
            return None

        comm_address = frame[1]
        command_byte = frame[2]
        payload = frame[3:-2]
        request_class = self.request_map.get(command_byte, KamstrupRequestUnknown)
        try:
            return request_class(comm_address, command_byte, payload)
        except Exception as e:
            # payload passed the CRC but does not fit the command
            logger.debug("Kamstrup malformed request payload: %s", e)
            return None

    @classmethod
    def valid_crc(cls, message):
        if len(message) < 2:
            return False
        supplied_crc = message[-2] * 256 + message[-1]
        calculated_crc = crc16xmodem(bytes(message[:-2]))
        return supplied_crc == calculated_crc
