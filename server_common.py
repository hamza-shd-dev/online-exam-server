"""
server_common.py - socket setup shared by all server models.

TCP OPTIONS WE SET (and why)
----------------------------
SO_REUSEADDR   : lets us restart the server right away even if old connections of the
                 previous run are still in TIME_WAIT on the server port (crash/restart demo).
listen(backlog): size of the ACCEPT QUEUE: connections that finished the 3-way handshake
                 but that our code has not accept()ed yet. During the start-of-exam burst
                 this queue fills up; if it overflows, Linux drops the final ACK / SYN and
                 the client retransmits its SYN after 1 s, 3 s, 7 s... (experiment E2).
                 Linux silently caps it at net.core.somaxconn.
TCP_NODELAY    : turns off Nagle's algorithm. Nagle holds back a small segment while an
                 earlier one is still un-ACKed; combined with the peer's delayed ACK
                 (up to 40 ms on Linux, 200 ms on Windows) that can delay our small ACK
                 replies. Exam messages are small request/response pairs -> NODELAY on.
                 (experiments E3, E8)
SO_KEEPALIVE   : the kernel sends probes on a silent connection and resets it if the peer
                 is dead (e.g. the student's laptop lost power - no FIN is ever sent:
                 a "half-open" connection). (experiment E6, item 4)
SO_SNDBUF/RCVBUF: kernel buffer sizes. The receive buffer limits the TCP receive window
                 advertised to the peer (flow control). 0 = keep OS auto-tuning. (E8)
"""

import logging
import socket
import sys
import time

log = logging.getLogger("server")


def improve_timer_resolution():
    """
    Windows normally wakes sleeping threads/timers only every ~15.6 ms. We measured
    asyncio.sleep(0.002) taking 15.4 ms on average, so short waits (the 2 ms group-commit
    window, asyncio timers) became 15 ms waits. timeBeginPeriod(1) asks Windows for 1 ms
    timer resolution while this process runs. Linux already has fine-grained timers.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.winmm.timeBeginPeriod(1)
        except Exception:
            pass


def setup_logging(level: str):
    """Log format used by both servers: time, level, module, message."""
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")


def make_listen_socket(config) -> socket.socket:
    """Create, configure, bind and listen() the server socket (backlog = accept-queue size)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Buffer sizes must be set on the LISTENING socket so that accepted sockets
    # inherit them before the handshake (the TCP window scale is chosen in the SYN).
    if config.sndbuf > 0:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, config.sndbuf)
    if config.rcvbuf > 0:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, config.rcvbuf)
    sock.bind((config.host, config.port))
    sock.listen(config.backlog)
    return sock


def enable_keepalive(sock, idle: int, interval: int, count: int):
    """Turn on TCP keep-alive with our timing (works on Linux, Windows 10+, macOS)."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    try:
        if hasattr(socket, "TCP_KEEPIDLE"):                       # Linux, Windows 10 1709+
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, count)
        elif sys.platform == "darwin":                            # macOS name for idle time
            sock.setsockopt(socket.IPPROTO_TCP, 0x10, idle)
    except OSError as exc:
        log.debug("could not set keep-alive timings: %s", exc)


def configure_connection(sock, config):
    """Options applied to every accepted connection."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if config.tcp_nodelay else 0)
        if config.keepalive:
            enable_keepalive(sock, config.keepalive_idle, config.keepalive_interval, config.keepalive_count)
    except OSError as exc:            # the client may already have gone away
        log.debug("socket option failed: %s", exc)


def lingering_close(sock, wait=0.5):
    """
    Close WITHOUT losing our last message.
    If we close() a socket while the peer's data (e.g. its LOGIN request) is still unread in our receive
    buffer, the kernel sends a RST instead of a FIN (RFC 1122 4.2.2.13), and the client may never read
    the BUSY reply we just sent. We measured exactly this in E7 (ConnectionAbortedError on the client).
    So: send FIN (shutdown write), read and discard what the client sent for a short time, then close.
    """
    try:
        sock.shutdown(socket.SHUT_WR)
        sock.settimeout(wait)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not sock.recv(4096):
                break
    except OSError:
        pass
    finally:
        sock.close()


def describe(config, model: str) -> str:
    """One-line summary of the settings, printed when the server starts."""
    return (f"[{model}] listening on {config.host}:{config.port} | backlog={config.backlog} "
            f"nodelay={int(config.tcp_nodelay)} durability={config.durability} "
            f"max_conn={config.max_connections} max_inflight={config.max_inflight} "
            f"idle={config.idle_timeout}s read={config.read_timeout}s db={config.db_path}")
