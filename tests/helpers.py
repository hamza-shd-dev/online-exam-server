"""Shared helpers for the tests."""

import os
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from config import ServerConfig  # noqa: E402
import protocol as P  # noqa: E402


def make_config(tmpdir, **overrides) -> ServerConfig:
    values = dict(host="127.0.0.1", port=0, db_path=os.path.join(tmpdir, "exam.db"),
                  metrics_dir=os.path.join(tmpdir, "metrics"), num_students=50, new_exam=True,
                  metrics_interval=0.5, log_level="WARNING")
    values.update(overrides)
    return ServerConfig(**values)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_for_port(port, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


class RawConnection:
    """A bare socket speaking our framing - lets tests send exactly what they want."""

    opened = []          # every RawConnection, so tests can close them all in tearDown

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        RawConnection.opened.append(self)

    @classmethod
    def close_all(cls):
        for conn in cls.opened:
            conn.close()
        cls.opened.clear()

    def send(self, message):
        P.write_message(self.sock, message, 5)

    def request(self, message):
        self.send(message)
        return P.read_message(self.sock, idle_timeout=5, read_timeout=5)

    def read(self, timeout=5):
        return P.read_message(self.sock, idle_timeout=timeout, read_timeout=timeout)

    def is_closed_by_server(self, timeout=3):
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(1) == b""
        except ConnectionResetError:
            return True
        except socket.timeout:
            return False

    def close(self):
        self.sock.close()
