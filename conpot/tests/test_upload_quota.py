# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

import threading

import pytest
from fs.memoryfs import MemoryFS

from conpot.core.upload_quota import (
    DEFAULT_MAX_UPLOAD_FILES,
    DEFAULT_MAX_UPLOAD_SIZE,
    UploadQuota,
)


def _quota(data_fs=None, **limits):
    return UploadQuota(data_fs or MemoryFS(), "TEST", **limits)


def test_counts_existing_files():
    data_fs = MemoryFS()
    data_fs.writebytes("a", b"x" * 10)
    data_fs.makedir("sub")
    data_fs.writebytes("sub/b", b"")
    quota = _quota(data_fs)
    assert (quota.total_upload_bytes, quota.total_upload_files) == (10, 2)


def test_allowance_is_bounded_by_file_size_and_remaining_total():
    quota = _quota(max_upload_size=100, max_total_upload_size=150)
    assert quota.allowance() == 100
    assert quota.reserve(100)
    assert quota.allowance() == 50
    # APPE/REST: the first file_pos bytes are stored too
    assert quota.allowance(file_pos=40) == 10


def test_reserve_refuses_over_byte_quota():
    quota = _quota(max_total_upload_size=10)
    assert quota.reserve(10)
    assert not quota.reserve(1)
    assert quota.allowance() < 0 or quota.allowance() == 0


def test_empty_uploads_count_against_file_limit():
    quota = _quota(max_upload_files=2)
    assert quota.reserve(0)
    assert quota.reserve(0)
    assert not quota.reserve(0)
    assert quota.allowance() < 0
    assert quota.total_upload_bytes == 0


def test_from_config_uses_defaults_for_missing_keys():
    quota = UploadQuota.from_config(MemoryFS(), "TEST", {"max_upload_files": 5})
    assert quota.max_upload_files == 5
    assert quota.max_upload_size == DEFAULT_MAX_UPLOAD_SIZE
    assert (
        UploadQuota.from_config(MemoryFS(), "TEST", {}).max_upload_files
        == DEFAULT_MAX_UPLOAD_FILES
    )


@pytest.mark.parametrize(
    "limits",
    [{"max_upload_size": -1}, {"max_total_upload_size": -1}, {"max_upload_files": -1}],
)
def test_negative_limits_are_rejected(limits):
    with pytest.raises(ValueError):
        _quota(**limits)


def test_reserve_is_atomic():
    quota = _quota(max_upload_files=50, max_total_upload_size=10**9)
    results = []

    def worker():
        for _ in range(20):
            results.append(quota.reserve(1))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 50
    assert quota.total_upload_files == 50
