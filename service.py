"""
service.py - the exam protocol logic, shared by ALL server models.

Both server_threaded.py and server_async.py do the same thing:
    msg = read a framed message
    out = service.process(msg, conn)        <- this file
    if out is Pending: wait for the database commit, then out = out.finish(result)
    write out back to the client

So the protocol behaves exactly the same in every concurrency model. Only the
way of WAITING differs (blocking a thread vs. awaiting in the event loop).

process() returns either
    * a dict  -> a reply that can be sent at once (no disk write needed), or
    * Pending -> a database write was queued; the reply may only be sent after
                 the write is committed (ACK-after-durable rule).
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

import protocol as P
from limits import ConnectionLimiter, InflightLimiter, KeyedRateLimiter
from metrics import Metrics
from session import SessionManager
from store import Store

log = logging.getLogger("service")


class ConnInfo:
    """Per-connection data that the service needs."""

    def __init__(self, ip: str, port: int):
        self.ip = ip
        self.port = port
        self.student_id = None          # set after LOGIN / RESUME succeeds
        self.opened = time.monotonic()

    @property
    def authenticated(self):
        """True once this connection has logged in or resumed."""
        return self.student_id is not None


class Pending:
    """A reply that must wait for a database commit."""

    def __init__(self, future, finish):
        self.future = future            # concurrent.futures.Future from store.py
        self.finish = finish            # function(result_dict) -> reply dict


def build_paper(num_questions: int, paper_kb: int) -> dict:
    """A simulated question paper. paper_kb adds padding to make it big (for buffer experiments)."""
    topics = ["TCP three-way handshake", "TIME_WAIT state", "Nagle's algorithm", "congestion window",
              "flow control", "SYN cookies", "keep-alive probes", "NAT", "Little's Law", "RTO backoff"]
    questions = []
    for i in range(1, num_questions + 1):
        topic = topics[(i - 1) % len(topics)]
        if i % 2:
            questions.append({"id": f"Q{i}", "kind": "mcq", "marks": 2,
                              "text": f"Q{i}. Which statement about the {topic} is correct?",
                              "options": ["A", "B", "C", "D"]})
        else:
            questions.append({"id": f"Q{i}", "kind": "short", "marks": 5,
                              "text": f"Q{i}. Explain the {topic} in your own words."})
    paper = {"questions": questions}
    if paper_kb > 0:
        paper["padding"] = "x" * (paper_kb * 1024)
    return paper


class ExamService:
    """All exam rules (LOGIN, GET_PAPER, SAVE, HEARTBEAT, SUBMIT, RESUME), shared by both servers."""
    def __init__(self, config):
        """Open the database, load saved state (crash recovery) and create the limiters."""
        self.config = config
        self.metrics = Metrics()
        self.store = Store(config.db_path, config.durability, config.group_window_ms, config.group_max)
        self.store.setup_exam(config.exam_minutes, config.new_exam, config.num_students)
        self.sessions = SessionManager(self.store.load_state(), config.submit_grace_s)
        self.store.start()

        self.paper = build_paper(config.num_questions, config.paper_kb)
        self.question_ids = {q["id"] for q in self.paper["questions"]}

        self.connections = ConnectionLimiter(config.max_connections, config.max_unauth_per_ip)
        self.inflight = InflightLimiter(config.max_inflight)
        self.login_limiter = KeyedRateLimiter(config.login_rate_per_ip, config.login_burst_per_ip)
        self.session_limiter = KeyedRateLimiter(config.session_rate, config.session_burst)
        # Password hashing (PBKDF2) is CPU work. In the asyncio server it would run ON the event loop and
        # stall every connection, so it can be moved to a small pool (hashlib releases the GIL while hashing).
        self.hash_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="login") if config.hash_in_thread else None

    def close(self):
        """Stop metrics and close the database (finishes queued writes first)."""
        self.metrics.stop()
        self.store.close()

    def gauges(self) -> dict:
        """Current values for the metrics CSV."""
        return {
            "active_connections": self.connections.total,
            "authenticated_connections": self.connections.authenticated,
            "inflight": self.inflight.current,
            "store_queue": self.store.queue_length(),
            "store_commits": self.store.commits,
            "store_last_batch": self.store.last_batch_size,
        }

    def busy_error(self, req_id=None):
        """Reply used when the server is overloaded: BUSY + how long to wait before retrying."""
        self.metrics.inc("busy_rejections")
        return P.make_error(P.E_BUSY, "server busy, retry later", req_id, self.config.busy_retry_ms)

    # ------------------------------------------------------------------
    def process(self, msg: dict, conn: ConnInfo):
        """Validate and handle one request. Returns a reply dict or a Pending."""
        msg_type = msg.get("type")
        req_id = msg.get("req_id")

        if msg_type not in P.REQUEST_TYPES:
            return P.make_error(P.E_BAD_REQUEST, f"unknown message type {msg_type!r}", req_id)

        # ---- messages that do not need a token ----
        if msg_type in (P.LOGIN, P.RESUME):
            allowed, wait_ms = self.login_limiter.check(conn.ip)      # loose per-IP limit (NAT friendly)
            if not allowed:
                self.metrics.inc("rate_limited")
                return P.make_error(P.E_RATE_LIMITED, "too many login attempts", req_id, wait_ms)
            if msg_type == P.LOGIN:
                if (self.hash_pool is not None and isinstance(msg.get("student_id"), str)
                        and isinstance(msg.get("password"), str)):
                    # ONLY the hashing runs in the pool; the rest of LOGIN (incl. waiting for the session
                    # commit) continues in the normal request path. (A first version also waited for the
                    # commit inside the pool, which capped logins at ~4 workers / 16 ms; see report E1b.)
                    future = self.hash_pool.submit(self.sessions.check_password, msg["student_id"], msg["password"])
                    return Pending(future, lambda ok: self._login(msg, conn, req_id, password_ok=ok))
                return self._login(msg, conn, req_id)
            return self._resume(msg, conn, req_id)

        # ---- everything else needs a valid token ----
        student_id = self.sessions.student_for_token(msg.get("token"))
        if student_id is None:
            return P.make_error(P.E_INVALID_TOKEN, "missing or unknown session token; LOGIN again", req_id)
        if conn.student_id is None:
            self._bind(conn, student_id)
        elif conn.student_id != student_id:
            return P.make_error(P.E_BAD_REQUEST, "token belongs to another student", req_id)

        allowed, wait_ms = self.session_limiter.check(student_id)    # strict per-session limit
        if not allowed:
            self.metrics.inc("rate_limited")
            return P.make_error(P.E_RATE_LIMITED, "too many requests from this session", req_id, wait_ms)

        if msg_type == P.HEARTBEAT:
            return {"type": P.HEARTBEAT_ACK, "req_id": req_id,
                    "remaining_ms": self.sessions.remaining_ms(), "server_time": time.time()}
        if msg_type == P.GET_PAPER:
            return {"type": P.PAPER, "req_id": req_id, "title": self.sessions.title,
                    "paper": self.paper, "remaining_ms": self.sessions.remaining_ms()}
        if msg_type == P.SAVE:
            return self._save(msg, student_id, req_id)
        if msg_type == P.SUBMIT:
            return self._submit(student_id, req_id)
        return P.make_error(P.E_BAD_REQUEST, "unhandled message", req_id)

    def _bind(self, conn: ConnInfo, student_id: str):
        """Attach a student to this connection (only once per connection)."""
        if conn.student_id is None:
            conn.student_id = student_id
            self.connections.mark_authenticated(conn.ip)

    # ------------------------------------------------------------------
    def _login_reply(self, student_id, token, req_id):
        """Build LOGIN_OK: token, remaining time, and which answers the server already holds."""
        reply = {"type": P.LOGIN_OK, "req_id": req_id, "student_id": student_id, "token": token,
                 "remaining_ms": self.sessions.remaining_ms(), "server_time": time.time()}
        reply.update(self.sessions.snapshot(student_id))      # saved, last_seq, submitted
        return reply

    def _login(self, msg, conn, req_id, password_ok=None):
        """Check the password, then reuse the student's session or create a new one (saved to disk first)."""
        student_id, password = msg.get("student_id"), msg.get("password")
        if not isinstance(student_id, str) or not isinstance(password, str):
            return P.make_error(P.E_BAD_REQUEST, "LOGIN needs student_id and password", req_id)
        if password_ok is None:
            password_ok = self.sessions.check_password(student_id, password)
        if not password_ok:
            return P.make_error(P.E_AUTH_FAILED, "wrong student id or password", req_id)
        if conn.student_id not in (None, student_id):
            return P.make_error(P.E_BAD_REQUEST, "this connection belongs to another student", req_id)

        token = self.sessions.existing_token(student_id)
        if token is not None:
            # Logging in again (e.g. after a client crash) returns the SAME session -> idempotent.
            self._bind(conn, student_id)
            return self._login_reply(student_id, token, req_id)

        new_token = self.sessions.new_token()
        future = self.store.submit_session(student_id, new_token)

        def finish(result):
            self.sessions.register_session(student_id, result["token"])
            if conn.student_id is None:
                self._bind(conn, student_id)
            return self._login_reply(student_id, result["token"], req_id)

        return Pending(future, finish)

    def _resume(self, msg, conn, req_id):
        """Reconnect with an existing token; tell the client which saves the server already has."""
        student_id = self.sessions.student_for_token(msg.get("token"))
        if student_id is None:
            return P.make_error(P.E_INVALID_TOKEN, "unknown session token; LOGIN again", req_id)
        if conn.student_id is None:
            self._bind(conn, student_id)
        reply = {"type": P.RESUME_OK, "req_id": req_id, "student_id": student_id,
                 "remaining_ms": self.sessions.remaining_ms(), "server_time": time.time()}
        reply.update(self.sessions.snapshot(student_id))
        return reply

    def _save(self, msg, student_id, req_id):
        """Validate a SAVE; ACK duplicates at once, otherwise queue the write and ACK after the commit."""
        seq, question_id, answer = msg.get("seq"), msg.get("question_id"), msg.get("answer")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            return P.make_error(P.E_BAD_REQUEST, "SAVE needs a positive integer seq", req_id)
        if question_id not in self.question_ids:
            return P.make_error(P.E_BAD_REQUEST, f"unknown question_id {question_id!r}", req_id)
        if not isinstance(answer, str) or len(answer) > self.config.max_answer_chars:
            return P.make_error(P.E_BAD_REQUEST, "answer must be a string (max "
                                f"{self.config.max_answer_chars} chars)", req_id)

        # Duplicate / stale retry? The cache only holds COMMITTED data, so it is safe
        # to ACK straight away: the answer with this (or a newer) seq is already on disk.
        if seq <= self.sessions.stored_seq(student_id, question_id):
            self.metrics.inc("saves_duplicate")
            return self._ack(seq, question_id, duplicate=True, req_id=req_id)
        if self.sessions.submitted(student_id):
            return P.make_error(P.E_ALREADY_SUBMITTED, "exam already submitted; answers are final", req_id)
        if self.sessions.exam_over():
            return P.make_error(P.E_TIME_UP, "the exam time is over", req_id)

        future = self.store.submit_save(student_id, question_id, seq, answer)

        def finish(result):
            if result["stored"]:
                self.sessions.record_save(student_id, question_id, seq)
                self.metrics.inc("saves_stored")
            else:
                self.metrics.inc("saves_duplicate")
            return self._ack(seq, question_id, duplicate=not result["stored"], req_id=req_id)

        return Pending(future, finish)

    def _ack(self, seq, question_id, duplicate, req_id):
        """Build the ACK reply: sequence number, question, duplicate flag and remaining time."""
        return {"type": P.ACK, "req_id": req_id, "ack_seq": seq, "question_id": question_id,
                "duplicate": duplicate, "remaining_ms": self.sessions.remaining_ms()}

    def _submit(self, student_id, req_id):
        """Final submission; a repeated SUBMIT is ACKed as a duplicate and changes nothing."""
        if self.sessions.submitted(student_id):
            return {"type": P.SUBMIT_ACK, "req_id": req_id, "duplicate": True,
                    "remaining_ms": self.sessions.remaining_ms()}
        if self.sessions.submit_window_closed():
            return P.make_error(P.E_TIME_UP, "submission window closed (saved answers are kept)", req_id)

        future = self.store.submit_submit(student_id)

        def finish(result):
            self.sessions.record_submit(student_id, result["submitted_ts"])
            return {"type": P.SUBMIT_ACK, "req_id": req_id, "duplicate": result["duplicate"],
                    "submitted_ts": result["submitted_ts"], "remaining_ms": self.sessions.remaining_ms()}

        return Pending(future, finish)

    def store_failed_reply(self, msg: dict, exc: Exception) -> dict:
        """The commit failed -> tell the client the truth (NOT an ACK); it will retry."""
        self.metrics.inc("store_failures")
        log.error("storage failure for %s: %s", msg.get("type"), exc)
        return P.make_error(P.E_SERVER_ERROR, "could not store your request; please retry",
                            msg.get("req_id"), self.config.busy_retry_ms)
