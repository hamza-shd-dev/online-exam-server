"""
loadgen/async_client.py - asyncio version of the exam client, used by the load generator.

Why a second client? client.py uses blocking sockets, so simulating 2,000 students would
need 2,000 client threads. That is heavy, and the CLIENT machine would become the bottleneck
instead of the server we want to measure. One asyncio event loop can drive 2,000
connections cheaply.

It follows exactly the same protocol rules as client.py:
  persistent connection, req_id matching, reconnect + RESUME, retry with the SAME seq,
  exponential backoff with full jitter.

Extra features for load testing:
  * every request is RECORDED (type, end-to-end latency, attempts, success, error code)
  * every TCP connect is recorded (setup time, success/failure)
  * "slow client": frames are sent in small pieces at `slow_bps` bytes/second
  * "per-request" mode: a NEW TCP connection for every request (experiment E4)
  * app-level delay emulation (one-way delay + jitter), a Windows fallback when tc netem
    is not available. It does NOT emulate packet loss or bandwidth; real netem does (labnet/).
"""

import asyncio
import os
import random
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import protocol as P  # noqa: E402
from store import default_password  # noqa: E402

NETWORK_ERRORS = (OSError, P.ConnectionClosed, P.ProtocolError, P.IdleTimeout, P.ReadTimeout,
                  asyncio.TimeoutError, asyncio.IncompleteReadError)


class ExamFailure(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.code = code


class _ServerError(Exception):
    def __init__(self, reply):
        super().__init__(reply.get("message"))
        self.code = reply.get("code")
        self.reply = reply


class AsyncExamClient:
    def __init__(self, host, port, student_id, *, recorder=None, group="campus", source_ip=None,
                 nodelay=True, per_request=False, server_closes=False, slow_bps=0, split_writes=False,
                 delay_ms=0.0, jitter_ms=0.0, connect_timeout=10.0, request_timeout=20.0,
                 max_retries=8, base_backoff=0.25, max_backoff=8.0, rng=None):
        self.host, self.port = host, port
        self.student_id = student_id
        self.password = default_password(student_id)
        self.recorder = recorder              # object with .request(...) and .connection(...)
        self.group = group
        self.source_ip = source_ip
        self.nodelay = nodelay
        self.per_request = per_request
        self.server_closes = server_closes
        self.slow_bps = slow_bps
        self.split_writes = split_writes      # E8: header and body as two separate send() calls
        self.delay = delay_ms / 1000
        self.jitter = jitter_ms / 1000
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.rng = rng or random.Random()

        self.reader = self.writer = None
        self.session_ready = False
        self.token = None
        self.next_seq = 1
        self.req_counter = 0
        self.paper_ids = []
        self.remaining_ms = None
        self.acked = {}                       # question_id -> [seq, answer]
        self.timer_problems = 0               # remaining_ms went UP (should never happen)
        self._last_timer = None               # (local monotonic, remaining_ms)
        self.stats = {"connects": 0, "connect_failures": 0, "reconnects": 0, "resumes": 0,
                      "retries": 0, "busy": 0, "rate_limited": 0, "duplicates": 0, "server_timeouts": 0}

    # ------------------------------------------------------------------ connection
    async def connect(self):
        started = time.perf_counter()
        local = (self.source_ip, 0) if self.source_ip else None
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, local_addr=local), self.connect_timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            self.stats["connect_failures"] += 1
            if self.recorder:
                self.recorder.connection(self, (time.perf_counter() - started) * 1000, False, type(exc).__name__)
            raise
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            # Set it EXPLICITLY both ways: asyncio turns TCP_NODELAY ON by default for every TCP connection,
            # so "nodelay off" must be switched off on purpose (we first missed this; see report E8).
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if self.nodelay else 0)
        if self.stats["connects"] > 0 and not self.per_request:
            self.stats["reconnects"] += 1
        self.stats["connects"] += 1
        self.session_ready = False
        if self.recorder:
            self.recorder.connection(self, (time.perf_counter() - started) * 1000, True, "")

    def close(self):
        """Graceful close: client sends FIN first -> TIME_WAIT stays on the client."""
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
        self.reader = self.writer = None
        self.session_ready = False

    def drop(self):
        """Abrupt failure (like Wi-Fi dying): abort() sends RST and frees the socket at once."""
        if self.writer is not None:
            try:
                self.writer.transport.abort()
            except Exception:
                pass
        self.reader = self.writer = None
        self.session_ready = False

    # ------------------------------------------------------------------ wire
    async def _emulated_delay(self):
        if self.delay:
            await asyncio.sleep(max(0.0, self.delay + self.rng.uniform(-self.jitter, self.jitter)))

    async def _send(self, message):
        frame = P.encode_message(message)
        await self._emulated_delay()
        if self.slow_bps > 0:                 # slow client: dribble the frame out
            piece = 64
            for i in range(0, len(frame), piece):
                self.writer.write(frame[i:i + piece])
                await self.writer.drain()
                await asyncio.sleep(piece / self.slow_bps)
        elif self.split_writes:
            # naive "write header, then write body": the classic write-write-read pattern
            # that interacts badly with Nagle + delayed ACK when TCP_NODELAY is off
            self.writer.write(frame[:4])
            await self.writer.drain()
            self.writer.write(frame[4:])
            await asyncio.wait_for(self.writer.drain(), self.request_timeout)
        else:
            self.writer.write(frame)
            await asyncio.wait_for(self.writer.drain(), self.request_timeout)

    async def _call(self, message):
        self.req_counter += 1
        message = dict(message, req_id=self.req_counter)
        if self.server_closes:
            message["close"] = True
        await self._send(message)
        while True:
            reply = await P.read_message_async(self.reader, self.request_timeout, self.request_timeout)
            if reply.get("req_id") == self.req_counter:
                break
            if reply.get("type") == P.ERROR:              # connection-level error (rejected / timeout)
                if reply.get("code") == P.E_TIMEOUT:
                    self.stats["server_timeouts"] += 1
                self.drop()
                raise _ServerError(reply)
        await self._emulated_delay()
        if "remaining_ms" in reply:
            self._check_timer(reply["remaining_ms"])
        if reply.get("type") == P.ERROR:
            raise _ServerError(reply)
        return reply

    def _check_timer(self, remaining_ms):
        """Correctness metric: the server countdown must never jump UP by more than measurement noise."""
        now = time.monotonic()
        if self._last_timer is not None:
            last_now, last_remaining = self._last_timer
            expected = max(0.0, last_remaining - (now - last_now) * 1000)
            if remaining_ms > expected + 1000:            # 1 s tolerance for delay variation
                self.timer_problems += 1
        self._last_timer = (now, remaining_ms)
        self.remaining_ms = remaining_ms

    def _on_session(self, reply):
        self.token = reply.get("token", self.token)
        self.next_seq = max(self.next_seq, reply.get("last_seq", 0) + 1)
        self.session_ready = True

    async def _ensure_session(self):
        if self.writer is None:
            await self.connect()
        if self.session_ready:
            return
        if self.token:
            if self.per_request:              # per-request mode: the token is enough, no RESUME needed
                self.session_ready = True
                return
            try:
                reply = await self._call({"type": P.RESUME, "token": self.token})
                self.stats["resumes"] += 1
                self._on_session(reply)
                return
            except _ServerError as exc:
                if exc.code != P.E_INVALID_TOKEN:
                    raise
                self.token = None
        reply = await self._call({"type": P.LOGIN, "student_id": self.student_id, "password": self.password})
        self._on_session(reply)

    # ------------------------------------------------------------------ retry engine
    async def _backoff(self, attempt, retry_after_ms=None):
        delay = self.rng.uniform(0, min(self.max_backoff, self.base_backoff * (2 ** attempt)))
        if retry_after_ms:
            delay = max(delay, retry_after_ms / 1000 * (1 + self.rng.random()))
        await asyncio.sleep(delay)

    async def request(self, msg_type, fields=None, needs_session=True):
        """Send one logical request with retries. Records end-to-end latency (incl. retries)."""
        started = time.perf_counter()
        attempts = 0
        last_code = ""
        for attempt in range(self.max_retries + 1):
            attempts += 1
            if attempt:
                self.stats["retries"] += 1
            try:
                if needs_session:
                    await self._ensure_session()
                    message = dict(fields or {}, type=msg_type, token=self.token)
                else:
                    if self.writer is None:
                        await self.connect()
                    message = dict(fields or {}, type=msg_type)
                reply = await self._call(message)
                if self.per_request or self.server_closes:
                    self.close()
                self._record(msg_type, started, attempts, True, "")
                return reply
            except _ServerError as exc:
                last_code = exc.code
                if exc.code == P.E_INVALID_TOKEN:
                    self.token, self.session_ready = None, False
                    continue
                if exc.code in P.RETRYABLE_ERRORS:
                    if exc.code == P.E_BUSY:
                        self.stats["busy"] += 1
                    elif exc.code == P.E_RATE_LIMITED:
                        self.stats["rate_limited"] += 1
                    await self._backoff(attempt, exc.reply.get("retry_after_ms"))
                    continue
                self._record(msg_type, started, attempts, False, exc.code)
                raise ExamFailure(exc.code, exc.reply.get("message", "")) from None
            except NETWORK_ERRORS as exc:
                last_code = type(exc).__name__
                self.drop()
                await self._backoff(attempt)
        self._record(msg_type, started, attempts, False, "GAVE_UP:" + last_code)
        raise ExamFailure("GAVE_UP", last_code)

    def _record(self, msg_type, started, attempts, ok, code):
        if self.recorder:
            self.recorder.request(self, msg_type, (time.perf_counter() - started) * 1000, attempts, ok, code)

    # ------------------------------------------------------------------ operations
    async def login(self):
        reply = await self.request(P.LOGIN, {"student_id": self.student_id, "password": self.password},
                                   needs_session=False)
        self._on_session(reply)
        return reply

    async def get_paper(self):
        reply = await self.request(P.GET_PAPER)
        self.paper_ids = [q["id"] for q in reply["paper"]["questions"]]
        return reply

    async def heartbeat(self):
        return await self.request(P.HEARTBEAT)

    async def save(self, question_id, answer):
        seq = self.next_seq
        self.next_seq += 1
        reply = await self.request(P.SAVE, {"seq": seq, "question_id": question_id, "answer": answer})
        if reply.get("duplicate"):
            self.stats["duplicates"] += 1
        if seq > self.acked.get(question_id, [0])[0]:
            self.acked[question_id] = [seq, answer]
        return reply

    async def submit(self):
        return await self.request(P.SUBMIT)

    async def go_silent_until_server_notices(self, limit_s):
        """Half-open-style test: keep the socket open but send NOTHING (no heartbeats).
        Returns how many seconds it took the server to notice and close us (or None)."""
        if self.writer is None:
            return None
        started = time.monotonic()
        try:
            while time.monotonic() - started < limit_s:
                data = await asyncio.wait_for(self.reader.read(4096), limit_s)
                if not data:
                    break
        except (OSError, asyncio.TimeoutError):
            pass
        detected = time.monotonic() - started
        self.drop()
        return detected if detected < limit_s else None
