# Copyright (C) 2014 Johnny Vestergaard <jkv@unixcluster.dk>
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

from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

from fs.subfs import SubFS

from .databus import Databus
from .filesystem import AbstractFS, SubAbstractFS
from .internal_interface import Interface
from .session_manager import SessionManager
from .virtual_fs import VirtualFS

if TYPE_CHECKING:
    from .attack_session import AttackSession

databus = Databus()
sessionManager = SessionManager()
virtualFS = VirtualFS()
core_interface = Interface()

# databus related  --


def get_sessionManager() -> SessionManager:
    return sessionManager


def get_databus() -> Databus:
    return databus


def get_session(
    protocol: str,
    source_ip: str,
    source_port: int,
    destination_ip: str | Callable[[], str] | None = None,
    destination_port: int | None = None,
) -> "AttackSession":
    return sessionManager.get_session(
        protocol, source_ip, source_port, destination_ip, destination_port
    )


def delete_session(id: UUID) -> None:
    sessionManager.delete_session(id)


# file-system related  --


def initialize_vfs(
    fs_path: str | None = None,
    data_fs_path: str | None = None,
    temp_dir: str | None = None,
) -> None:
    virtualFS.initialize_vfs(
        fs_path=fs_path, data_fs_path=data_fs_path, temp_dir=temp_dir
    )


def add_protocol(
    protocol_name: str,
    data_fs_subdir: str,
    vfs_dst_path: str,
    src_path: str | None = None,
    owner_uid: int = 0,
    group_gid: int = 0,
    perms: int = 0o755,
) -> tuple[SubAbstractFS, SubFS]:
    return virtualFS.add_protocol(
        protocol_name,
        data_fs_subdir,
        vfs_dst_path,
        src_path,
        owner_uid,
        group_gid,
        perms,
    )


def get_vfs(
    protocol_name: str | None = None,
) -> AbstractFS | tuple[SubAbstractFS, SubFS]:
    """
    Get the File System.
    :param protocol_name: Name of the protocol to be fetched. If omitted, the
        root protocol file system is returned.
    """
    if protocol_name:
        return virtualFS._conpot_vfs[protocol_name]
    else:
        return virtualFS.protocol_fs


def close_fs() -> None:
    """Close the file system. Remove all the temp files."""
    virtualFS.close()


# internal-interface related   --


def get_interface() -> Interface:
    return globals()["core_interface"]
