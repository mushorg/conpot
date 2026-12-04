import socket
import unittest

from conpot.utils.networking import get_interface_ip


def _ipv6_loopback_available():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


class TestGetInterfaceIp(unittest.TestCase):
    def test_ipv4_destination(self):
        self.assertEqual(get_interface_ip("127.0.0.1"), "127.0.0.1")

    @unittest.skipUnless(_ipv6_loopback_available(), "IPv6 loopback not available")
    def test_ipv6_destination(self):
        self.assertEqual(get_interface_ip("::1"), "::1")
