# Ali – notes (14 Dec 2026)

My part: `protocol.py` and `server_threaded.py` (V1 thread-per-connection server), plus how the codebase handles framing, partial reads, `TIME_WAIT`, and Nagle's algorithm.

## 1. Framing (`protocol.py`)

TCP does not know what a "message" is — it only gives us a continuous stream of bytes. If a client sends `SAVE Q1` and `SAVE Q2` back-to-back, the server's `recv()` might get both glued together in one call, or half of one message, or one and a half messages.

To solve this, `protocol.py` adds a 4-byte length-prefix header in front of every JSON body:

- **Format:** `[4-byte unsigned big-endian length][UTF-8 JSON body]`
- `HEADER_SIZE = 4` and `HEADER_FORMAT = "!I"` (`!` = network byte order / big-endian, `I` = 32-bit unsigned int).
- **Sending (`encode_message`):** converts the `dict` to compact UTF-8 JSON (`separators=(",", ":")`), checks that `len(body) <= MAX_MESSAGE_SIZE` (4 MB, so nobody can claim a 2 GB frame and crash our RAM), packs the length with `struct.pack("!I", len(body))`, and returns `header + body`.
- **Receiving (`read_message`):** reads the 4-byte header first, unpacks the length in `decode_header` (rejecting anything above `MAX_MESSAGE_SIZE` with `FrameTooLarge` before allocating memory for the body), then reads that exact number of bytes and parses the JSON in `decode_body` (checking that it is a JSON object with a string `"type"` field).

## 2. Partial reads (and partial writes) (`protocol.py`)

Even after we know how many bytes we want (4 bytes for the header, then `length` bytes for the body), a single `sock.recv(n)` call is **not** guaranteed to return all `n` bytes. It can return anywhere from `1` to `n` bytes depending on what has arrived in the kernel buffer so far, or `b""` if the peer closed the connection.

- **`recv_exact(sock, n, deadline=None)`** handles partial reads by looping `while received < n`:
  - It calls `sock.recv(min(n - received, 65536))` and appends each chunk to a list until it has collected all `n` bytes, then joins them with `b"".join(chunks)`.
  - If `recv()` returns `b""`, it raises `ConnectionClosed`.
  - **Two-stage timeout (`read_message`):** first it waits up to `idle_timeout` with `sock.recv(1)` for the *first* byte of the next message (a healthy client sends at least a `HEARTBEAT` every 20 s). Once that first byte arrives, it sets a `deadline = time.monotonic() + read_timeout` and passes it to `recv_exact`. On every loop iteration, `recv_exact` updates `sock.settimeout(deadline - time.monotonic())` — if the client stalls mid-frame (like a Slowloris attack sending 1 byte every 10 s), it raises `ReadTimeout`.
- **`send_all(sock, data)`** handles partial writes the same way: `sock.send()` only returns how many bytes the kernel accepted (which can be less than `len(data)` if the send buffer is full for a slow client), so it loops with a `memoryview(data)` slice until all bytes are sent.
- Note: `server_async.py` uses `read_message_async` and `write_message_async` in `protocol.py`, where `reader.readexactly(n)` and `await writer.drain()` do the same partial-read / partial-write handling for `asyncio`.

## 3. `TIME_WAIT` (`server_threaded.py` & `server_common.py`)

In TCP, whichever side calls `close()` **first** (sends the first `FIN`) enters the `TIME_WAIT` state for `2 * MSL` (about 60–120 seconds) after the 4-way close handshake finishes. The OS keeps that socket entry around so delayed packets from the old connection don't get mixed into a brand-new connection on the same 4-tuple, and so the final `ACK` can be retransmitted if lost.

In our codebase, `TIME_WAIT` shows up in three places:

1. **Normal exam flow:** clients usually close first when they disconnect, so `TIME_WAIT` stays on the client side and the server does not pile up thousands of `TIME_WAIT` sockets. In `server_threaded.py` (`handle_connection`), when the client closes first, `read_message` raises `ConnectionClosed`, and the `finally` block calls `sock.close()`.
2. **Experiment E4 (`msg.get("close")` in `server_threaded.py`):** inside `handle_connection`, if `msg.get("close")` is true, the server breaks out of the loop and calls `sock.close()` *first*. That forces `TIME_WAIT` onto the server side so we can measure `TIME_WAIT` accumulation and ephemeral port / socket pressure on the server.
3. **Fast server restarts (`SO_REUSEADDR` in `server_common.py`):** `make_listen_socket` sets `sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)` before `bind()`. Without `SO_REUSEADDR`, if the server crashes or restarts while old connections on its port are still in `TIME_WAIT`, `bind()` would fail with `Address already in use`.
4. **Cleanly rejecting clients (`lingering_close` in `server_common.py`):** when `ThreadedServer._rejector` rejects an overloaded client, it sends `ERROR(BUSY)` and calls `lingering_close(sock)` (`shutdown(SHUT_WR)` + draining incoming bytes briefly before `close()`). If it called `close()` immediately while the client's `LOGIN` bytes were still unread in the receive buffer, the kernel would send a `RST` and wipe out the `BUSY` reply before the client could read it.

## 4. Nagle's algorithm (`server_threaded.py` & `server_common.py`)

Nagle's algorithm tries to save bandwidth by holding back small outgoing TCP segments if there is already an unacknowledged (`un-ACKed`) packet in flight, waiting until either an `ACK` comes back or enough data builds up to fill a full MSS packet.

The problem is **Nagle + Delayed ACK**: the receiver's OS often waits ~40 ms on Linux (or up to ~200 ms on Windows) before sending a standalone `ACK`, hoping to piggyback it on a reply. If the sender has Nagle on and sends small messages (like our `SAVE`, `ACK`, or `HEARTBEAT` JSON frames, which are ~20–100 bytes), both sides can end up waiting on each other and adding ~40–200 ms of artificial latency per message.

- **How we handle it:** in `server_threaded.py`, `handle_connection` calls `configure_connection(sock, config)` right after accepting a student. Inside `server_common.py`, `configure_connection` sets `TCP_NODELAY`:
  `sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if config.tcp_nodelay else 0)`
- Turning `TCP_NODELAY = 1` disables Nagle's algorithm so small exam frames (`SAVE`, `ACK`, `SUBMIT_ACK`) go out immediately without waiting for earlier segments to be ACKed. (In E8 we can also toggle `tcp_nodelay` to measure the latency difference.)
