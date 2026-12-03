# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

"""Limits for attacker uploads stored in a protocol's data_fs (#703, #710).

data_fs is persistent, so without limits an unauthenticated client could fill
the sensor's disk across restarts. Every upload is stored as a new file, so
the number of files is limited too: empty uploads cost no bytes.
"""

import logging
import threading

logger = logging.getLogger(__name__)

# Largest file in bytes one upload may produce.
DEFAULT_MAX_UPLOAD_SIZE = 16 * 1024 * 1024
# Total bytes uploads may store in data_fs, including earlier runs.
DEFAULT_MAX_TOTAL_UPLOAD_SIZE = 256 * 1024 * 1024
# Total files uploads may store in data_fs, including earlier runs.
DEFAULT_MAX_UPLOAD_FILES = 1000


class UploadQuota(object):
    """Byte and file budget for the uploads one protocol stores in data_fs.

    Thread safe: protocol handlers run in worker threads.
    """

    def __init__(
        self,
        data_fs,
        name,
        max_upload_size=DEFAULT_MAX_UPLOAD_SIZE,
        max_total_upload_size=DEFAULT_MAX_TOTAL_UPLOAD_SIZE,
        max_upload_files=DEFAULT_MAX_UPLOAD_FILES,
    ):
        self.name = name
        self.max_upload_size = int(max_upload_size)
        self.max_total_upload_size = int(max_total_upload_size)
        self.max_upload_files = int(max_upload_files)
        if min(self.max_upload_size, self.max_total_upload_size) < 0 or (
            self.max_upload_files < 0
        ):
            raise ValueError("{} upload limits must not be negative".format(name))
        self.lock = threading.Lock()
        self.total_upload_bytes, self.total_upload_files = self._usage(data_fs)
        if (
            self.total_upload_bytes >= self.max_total_upload_size
            or self.total_upload_files >= self.max_upload_files
        ):
            logger.warning(
                "%s data_fs already holds %s bytes in %s files (quota %s bytes, "
                "%s files). Uploads will be refused.",
                name,
                self.total_upload_bytes,
                self.total_upload_files,
                self.max_total_upload_size,
                self.max_upload_files,
            )

    @classmethod
    def from_config(cls, data_fs, name, config):
        """Build from a protocol config dict; missing keys use the defaults."""
        return cls(
            data_fs,
            name,
            max_upload_size=config.get("max_upload_size", DEFAULT_MAX_UPLOAD_SIZE),
            max_total_upload_size=config.get(
                "max_total_upload_size", DEFAULT_MAX_TOTAL_UPLOAD_SIZE
            ),
            max_upload_files=config.get("max_upload_files", DEFAULT_MAX_UPLOAD_FILES),
        )

    def _usage(self, data_fs):
        try:
            sizes = [data_fs.getsize(path) for path in data_fs.walk.files()]
        except Exception:
            logger.exception("Unable to compute %s data_fs usage", self.name)
            return 0, 0
        return sum(sizes), len(sizes)

    def allowance(self, file_pos=0):
        """Bytes a new upload may receive.

        A copy that starts at file_pos (FTP APPE/REST) also stores the first
        file_pos bytes, so they count too.

        :return: allowance in bytes, negative if no upload is allowed.
        """
        with self.lock:
            if self.total_upload_files >= self.max_upload_files:
                return -1
            remaining_total = self.max_total_upload_size - self.total_upload_bytes
        return min(self.max_upload_size, remaining_total) - file_pos

    def reserve(self, nbytes):
        """Atomically account one new file of nbytes. False if over quota."""
        with self.lock:
            if (
                self.total_upload_files + 1 > self.max_upload_files
                or self.total_upload_bytes + nbytes > self.max_total_upload_size
            ):
                return False
            self.total_upload_bytes += nbytes
            self.total_upload_files += 1
            return True
