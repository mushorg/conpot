import ipaddress
import socket
from datetime import datetime

from slugify import slugify


def sanitize_file_name(name, host, port):
    """
    Ensure that file_name is legal. Slug the filename and store it onto the server.
    This would ensure that there are no duplicates as far as writing a file is concerned. Also client addresses are
    noted so that one can verify which client uploaded the file.
    :param name: Name of the file
    :param host: host/client address
    :param port port/client port
    :type name: str
    """
    return (
        "("
        + host
        + ", "
        + str(port)
        + ")-"
        + datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        + "-"
        + slugify(name)
    )


# py3 chr
def chr_py3(x):
    return bytearray((x,))


# convert a string to an ascii byte string
def str_to_bytes(x):
    return x if isinstance(x, bytes) else str(x).encode("ascii")


def get_interface_ip(destination_ip: str):
    # returns interface ip from socket in case direct udp socket access not possible
    try:
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(destination_ip).version == 6
            else socket.AF_INET
        )
    except ValueError:
        family = socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.connect((destination_ip, 80))
        return s.getsockname()[0]
