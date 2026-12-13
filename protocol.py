"""
protocol.py - the application protocol that runs on top of TCP.

WHY DO WE NEED FRAMING?
-----------------------
TCP gives us a *byte stream*, not messages. Suppose the client sends two
messages, "SAVE Q1" and "SAVE Q2". The server's recv() might return:
    - both messages glued together:   b"SAVE Q1SAVE Q2"
    - half a message:                 b"SAV"
    - one and a half messages:        b"SAVE Q1SAVE"
TCP only promises that the bytes arrive in order and without errors. It does
not keep message boundaries. So we add our own boundaries ("framing").

OUR FRAME FORMAT
----------------
    +----------------------+-----------------------------------+
    | length (4 bytes,     |  body: JSON text, UTF-8,          |
    | big-endian unsigned) |  exactly `length` bytes           |
    +----------------------+-----------------------------------+

Example: the body {"type":"HEARTBEAT"} is 20 bytes long (0x14), so on the wire we send
    00 00 00 14  7b 22 74 79 70 65 22 ...
     (20 in hex)   {  "  t  y  p  e  " ...

The receiver ALWAYS:
    1. reads exactly 4 bytes (looping, because recv() may return fewer),
    2. decodes the length N,
    3. reads exactly N bytes (looping again),
    4. parses the JSON.

The same applies to sending: socket.send() may send only PART of the buffer
(e.g. when the kernel send buffer is full because the client is slow), so
we loop until every byte has gone out (see send_all()).
"""

import asyncio
import json
import socket
import struct
import time

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
PROTOCOL_VERSION = 1
HEADER_SIZE = 4                       # 4-byte length prefix
HEADER_FORMAT = "!I"                  # "!" = network byte order (big-endian), "I" = unsigned 32-bit
MAX_MESSAGE_SIZE = 4 * 1024 * 1024    # 4 MB: protects the server from a client claiming a 2 GB message

# ---- request types (client -> server) ----
LOGIN = "LOGIN"
GET_PAPER = "GET_PAPER"
SAVE = "SAVE"
HEARTBEAT = "HEARTBEAT"
SUBMIT = "SUBMIT"
RESUME = "RESUME"
REQUEST_TYPES = {LOGIN, GET_PAPER, SAVE, HEARTBEAT, SUBMIT, RESUME}

# ---- response types (server -> client) ----
LOGIN_OK = "LOGIN_OK"
PAPER = "PAPER"
ACK = "ACK"                    # reply to SAVE
HEARTBEAT_ACK = "HEARTBEAT_ACK"
SUBMIT_ACK = "SUBMIT_ACK"
RESUME_OK = "RESUME_OK"
ERROR = "ERROR"

# ---- error codes (inside an ERROR message) ----
E_BAD_REQUEST = "BAD_REQUEST"           # malformed / missing fields / unknown type
E_AUTH_FAILED = "AUTH_FAILED"           # wrong student id or password
E_INVALID_TOKEN = "INVALID_TOKEN"       # unknown session token
E_BUSY = "BUSY"                         # server overloaded, retry after retry_after_ms
E_RATE_LIMITED = "RATE_LIMITED"         # this client/IP is sending too fast
E_TIME_UP = "TIME_UP"                   # exam deadline passed
E_ALREADY_SUBMITTED = "ALREADY_SUBMITTED"
E_TOO_LARGE = "TOO_LARGE"               # frame larger than MAX_MESSAGE_SIZE
E_TIMEOUT = "TIMEOUT"                   # idle / read / login timeout
E_SERVER_ERROR = "SERVER_ERROR"         # e.g. the database failed; answer NOT stored

# Errors the client is allowed to retry automatically (after waiting)
RETRYABLE_ERRORS = {E_BUSY, E_RATE_LIMITED, E_SERVER_ERROR}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class ProtocolError(Exception):
    """The peer sent bytes that break our protocol (bad JSON, missing 'type', ...)."""


class FrameTooLarge(ProtocolError):
    """The length prefix announced a message bigger than MAX_MESSAGE_SIZE."""


class ConnectionClosed(Exception):
    """The peer closed the TCP connection (recv returned b'')."""


class IdleTimeout(Exception):
    """No new message started within the idle timeout."""


class ReadTimeout(Exception):
    """A message started arriving but did not finish within the read timeout (slow client)."""


# ---------------------------------------------------------------------------
# Encoding / decoding (pure functions, no sockets - easy to test)
# ---------------------------------------------------------------------------
def encode_message(message: dict) -> bytes:
    """dict -> framed bytes (4-byte length + JSON body)."""
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_MESSAGE_SIZE:
        raise FrameTooLarge(f"message is {len(body)} bytes, max is {MAX_MESSAGE_SIZE}")
    header = struct.pack(HEADER_FORMAT, len(body))
    return header + body


def decode_header(header: bytes) -> int:
    """4 bytes -> body length. Rejects absurd lengths before we try to read them."""
    (length,) = struct.unpack(HEADER_FORMAT, header)
    if length > MAX_MESSAGE_SIZE:
        raise FrameTooLarge(f"peer announced {length} bytes, max is {MAX_MESSAGE_SIZE}")
    return length


def decode_body(body: bytes) -> dict:
    """JSON bytes -> dict. Every message must be a JSON object with a string 'type'."""
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"body is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ProtocolError("message must be a JSON object with a string field 'type'")
    return message


def make_error(code: str, text: str, req_id=None, retry_after_ms=None) -> dict:
    """Build an ERROR response."""
    message = {"type": ERROR, "code": code, "message": text}
    if req_id is not None:
        message["req_id"] = req_id
    if retry_after_ms is not None:
        message["retry_after_ms"] = int(retry_after_ms)
    return message


# ---------------------------------------------------------------------------
# Blocking socket helpers (used by the threaded server and by client.py)
# ---------------------------------------------------------------------------
def recv_exact(sock: socket.socket, n: int, deadline=None) -> bytes:
    """
    Read EXACTLY n bytes from a TCP socket.

    sock.recv(n) may return anything from 1 to n bytes (a "partial read"),
    so we keep calling it and collect the pieces until we have n bytes.
    recv() returning b'' means the peer closed the connection (it sent FIN).

    deadline: time.monotonic() value by which all n bytes must have arrived.
    This is how we defeat "slowloris" clients that send 1 byte every 10 seconds.
    """
    chunks = []
    received = 0
    while received < n:
        if deadline is not None:
            time_left = deadline - time.monotonic()
            if time_left <= 0:
                raise ReadTimeout(f"only {received}/{n} bytes arrived before the read deadline")
            sock.settimeout(time_left)
        try:
            chunk = sock.recv(min(n - received, 65536))
        except socket.timeout:
            raise ReadTimeout(f"only {received}/{n} bytes arrived before the read deadline") from None
        if not chunk:
            raise ConnectionClosed("peer closed the connection")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def send_all(sock: socket.socket, data: bytes) -> None:
    """
    Send ALL bytes. sock.send() returns how many bytes the kernel accepted,
    which can be less than len(data) when the socket send buffer is full
    (e.g. a slow mobile client is downloading a big paper). We loop until done.
    (Python's sock.sendall() does the same thing internally; we write the loop
    ourselves so the "partial write" handling is visible.)
    A timeout set on the socket bounds how long we wait for a stuck reader.
    """
    view = memoryview(data)          # memoryview slicing avoids copying the data
    total_sent = 0
    while total_sent < len(data):
        sent = sock.send(view[total_sent:])
        if sent == 0:
            raise ConnectionClosed("socket connection broken while sending")
        total_sent += sent


def read_message(sock: socket.socket, idle_timeout=None, read_timeout=None) -> dict:
    """
    Read one framed message.

    idle_timeout: how long we wait for the FIRST byte of the next message.
                  A healthy client sends at least a heartbeat every 20 s.
    read_timeout: once the first byte arrived, the rest of the frame must arrive
                  within this many seconds (protects against slow / stuck clients).
    """
    # 1) wait (up to idle_timeout) for the first byte of the header
    sock.settimeout(idle_timeout)
    try:
        first = sock.recv(1)
    except socket.timeout:
        raise IdleTimeout("no message within the idle timeout") from None
    if not first:
        raise ConnectionClosed("peer closed the connection")

    # 2) the rest of the frame must arrive before the read deadline
    deadline = None if read_timeout is None else time.monotonic() + read_timeout
    header = first + recv_exact(sock, HEADER_SIZE - 1, deadline)
    length = decode_header(header)
    body = recv_exact(sock, length, deadline) if length else b""
    return decode_body(body)


def write_message(sock: socket.socket, message: dict, write_timeout=None) -> None:
    """Encode and send one message (handles partial writes)."""
    sock.settimeout(write_timeout)
    send_all(sock, encode_message(message))


# ---------------------------------------------------------------------------
# asyncio helpers (used by server_async.py)
# ---------------------------------------------------------------------------
async def read_message_async(reader: asyncio.StreamReader, idle_timeout=None, read_timeout=None) -> dict:
    """
    asyncio version of read_message().
    reader.readexactly(n) does the "loop until n bytes" for us; it raises
    IncompleteReadError if the peer closes the connection in the middle.
    """
    try:
        first = await asyncio.wait_for(reader.readexactly(1), timeout=idle_timeout)
    except asyncio.TimeoutError:
        raise IdleTimeout("no message within the idle timeout") from None
    except asyncio.IncompleteReadError:
        raise ConnectionClosed("peer closed the connection") from None

    async def read_rest():
        header = first + await reader.readexactly(HEADER_SIZE - 1)
        length = decode_header(header)
        body = await reader.readexactly(length) if length else b""
        return body

    try:
        body = await asyncio.wait_for(read_rest(), timeout=read_timeout)
    except asyncio.TimeoutError:
        raise ReadTimeout("frame did not finish before the read deadline") from None
    except asyncio.IncompleteReadError:
        raise ConnectionClosed("peer closed the connection mid-message") from None
    return decode_body(body)


async def write_message_async(writer: asyncio.StreamWriter, message: dict, write_timeout=None) -> None:
    """
    writer.write() only puts the bytes into a user-space buffer.
    await writer.drain() waits until that buffer drops below the "high-water
    mark", i.e. this is where asyncio handles partial writes / slow readers
    (TCP flow control pushes back -> drain() waits).
    """
    writer.write(encode_message(message))
    await asyncio.wait_for(writer.drain(), timeout=write_timeout)
