"""
client.py - exam client library + a small command-line program.

The ExamClient class is used by the demo below, by the tests, and later by the
load generator (Phase 4). It implements the client side of the protocol:

  * one PERSISTENT TCP connection per student (no new handshake per request)
  * stop-and-wait: send one request, wait for its reply (matched by req_id)
  * automatic RECONNECT + RESUME when the connection breaks
  * RETRIES that are safe because the server is idempotent:
        a SAVE is retried with the SAME seq -> the server stores it at most once
  * EXPONENTIAL BACKOFF WITH FULL JITTER between retries:
        sleep = random(0, min(max_backoff, base * 2^attempt))
    Without jitter, 2,000 clients that lost their connection at the same moment
    would all retry at exactly 1 s, 2 s, 4 s... and hit the server in waves
    (a "reconnection storm"). Random sleeps spread them out.

Command line:
    python client.py demo                       (scripted walk-through, good for the viva)
    python client.py --student S0002 interactive
"""

import argparse
import random
import socket
import time

import protocol as P
from store import default_password


class ExamError(Exception):
    """The server answered with an ERROR we should not retry (e.g. AUTH_FAILED, TIME_UP)."""

    def __init__(self, code, reply=None):
        super().__init__(f"{code}: {reply.get('message') if reply else ''}")
        self.code = code
        self.reply = reply or {}


class ServerError(Exception):
    """Internal: an ERROR reply (may be retryable)."""

    def __init__(self, reply):
        super().__init__(reply.get("message"))
        self.code = reply.get("code")
        self.reply = reply


NETWORK_ERRORS = (OSError, P.ConnectionClosed, P.ProtocolError, P.IdleTimeout, P.ReadTimeout)


class ExamClient:
    def __init__(self, host, port, student_id, password=None, *, connect_timeout=5.0,
                 request_timeout=15.0, nodelay=True, source_ip=None, max_retries=8,
                 base_backoff=0.25, max_backoff=8.0, rng=None):
        self.host, self.port = host, port
        self.student_id = student_id
        self.password = password if password is not None else default_password(student_id)
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.nodelay = nodelay
        self.source_ip = source_ip           # bind to a specific local IP (multi-source load tests)
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.rng = rng or random.Random()

        self.sock = None
        self.session_ready = False           # True after LOGIN/RESUME on the CURRENT connection
        self.token = None
        self.next_seq = 1
        self.req_counter = 0
        self.remaining_ms = None
        self.server_saved = {}               # what the server said it holds (from LOGIN/RESUME)
        self.submitted = False
        self.acked = {}                      # question_id -> (seq, answer) that the server ACKed
        self.stats = {"connects": 0, "connect_failures": 0, "reconnects": 0, "resumes": 0,
                      "retries": 0, "busy": 0, "duplicates": 0}

    # ------------------------------------------------------------------ connection
    def connect(self):
        source = (self.source_ip, 0) if self.source_ip else None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout,
                                            source_address=source)
        except OSError:
            self.stats["connect_failures"] += 1
            raise
        if self.nodelay:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self.stats["connects"] > 0:
            self.stats["reconnects"] += 1
        self.stats["connects"] += 1
        self.sock = sock
        self.session_ready = False

    def close(self):
        """The CLIENT closes first, so the TIME_WAIT state ends up on the client side, not on the server."""
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.session_ready = False

    def drop_connection(self):
        """Simulate a network failure (used by the demo, tests and load generator)."""
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.close()

    # ------------------------------------------------------------------ one request on the wire
    def _call(self, message: dict) -> dict:
        self.req_counter += 1
        message = dict(message, req_id=self.req_counter)
        P.write_message(self.sock, message, self.request_timeout)
        while True:
            reply = P.read_message(self.sock, idle_timeout=self.request_timeout,
                                   read_timeout=self.request_timeout)
            if reply.get("req_id") == self.req_counter:
                break
            if reply.get("type") == P.ERROR:            # connection-level error (rejected, timeout...)
                self.close()
                raise ServerError(reply)
            # anything else is a stale reply - ignore it and keep reading
        if reply.get("type") == P.ERROR:
            raise ServerError(reply)
        if "remaining_ms" in reply:
            self.remaining_ms = reply["remaining_ms"]
        return reply

    def _on_session(self, reply):
        self.token = reply["token"] if "token" in reply else self.token
        self.server_saved = reply.get("saved", {})
        self.next_seq = max(self.next_seq, reply.get("last_seq", 0) + 1)   # never reuse a seq
        self.submitted = reply.get("submitted", False)
        self.session_ready = True

    def _ensure_session(self):
        """Make sure we have a connection AND a session on it (connect + RESUME or LOGIN)."""
        if self.sock is None:
            self.connect()
        if self.session_ready:
            return None
        if self.token:
            try:
                reply = self._call({"type": P.RESUME, "token": self.token})
                self.stats["resumes"] += 1
                self._on_session(reply)
                return reply
            except ServerError as exc:
                if exc.code != P.E_INVALID_TOKEN:
                    raise
                self.token = None
        reply = self._call({"type": P.LOGIN, "student_id": self.student_id, "password": self.password})
        self._on_session(reply)
        return reply

    # ------------------------------------------------------------------ retry engine
    def _sleep_backoff(self, attempt, retry_after_ms=None):
        delay = self.rng.uniform(0, min(self.max_backoff, self.base_backoff * (2 ** attempt)))
        if retry_after_ms:
            delay = max(delay, retry_after_ms / 1000 * (1 + self.rng.random()))  # wait at least what server asked
        time.sleep(delay)

    def _with_retries(self, action):
        last_problem = None
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                self.stats["retries"] += 1
            try:
                return action()
            except ServerError as exc:
                last_problem = exc
                if exc.code == P.E_INVALID_TOKEN:
                    self.token, self.session_ready = None, False
                    continue
                if exc.code in P.RETRYABLE_ERRORS:
                    if exc.code == P.E_BUSY:
                        self.stats["busy"] += 1
                    self._sleep_backoff(attempt, exc.reply.get("retry_after_ms"))
                    continue
                raise ExamError(exc.code, exc.reply) from None
            except NETWORK_ERRORS as exc:
                # Connection broke (or timed out). We do NOT know if the server got the
                # request -> reconnect, RESUME, and send the SAME request again (idempotent).
                last_problem = exc
                self.close()
                self._sleep_backoff(attempt)
        raise ExamError("GAVE_UP", {"message": f"no success after {self.max_retries} retries: {last_problem}"})

    def _session_call(self, message):
        self._ensure_session()
        return self._call(dict(message, token=self.token))

    # ------------------------------------------------------------------ protocol operations
    def login(self) -> dict:
        def action():
            if self.sock is None:
                self.connect()
            reply = self._call({"type": P.LOGIN, "student_id": self.student_id, "password": self.password})
            self._on_session(reply)
            return reply
        return self._with_retries(action)

    def resume(self) -> dict:
        self.session_ready = False
        return self._with_retries(self._ensure_session)

    def get_paper(self) -> dict:
        return self._with_retries(lambda: self._session_call({"type": P.GET_PAPER}))

    def heartbeat(self) -> dict:
        return self._with_retries(lambda: self._session_call({"type": P.HEARTBEAT}))

    def save(self, question_id: str, answer: str) -> dict:
        seq = self.next_seq                  # the seq is chosen ONCE; every retry reuses it
        self.next_seq += 1
        reply = self._with_retries(lambda: self._session_call(
            {"type": P.SAVE, "seq": seq, "question_id": question_id, "answer": answer}))
        if reply.get("duplicate"):
            self.stats["duplicates"] += 1
        if seq > self.acked.get(question_id, (0, None))[0]:
            self.acked[question_id] = (seq, answer)
        return reply

    def submit(self) -> dict:
        reply = self._with_retries(lambda: self._session_call({"type": P.SUBMIT}))
        self.submitted = True
        return reply


# ======================================================================
# Command-line program
# ======================================================================
def show(title, reply):
    shown = {k: v for k, v in reply.items() if k not in ("paper",)}
    print(f"  {title:<34} -> {shown}")


def run_demo(client: ExamClient):
    print(f"\n=== Demo for {client.student_id} against {client.host}:{client.port} ===\n")
    t0 = time.perf_counter()
    reply = client.login()
    show(f"LOGIN ({(time.perf_counter() - t0) * 1000:.1f} ms)", reply)

    paper = client.get_paper()
    questions = paper["paper"]["questions"]
    print(f"  GET_PAPER                          -> {len(questions)} questions, "
          f"remaining {paper['remaining_ms'] / 1000:.0f} s (server clock)")
    for q in questions[:3]:
        print(f"      {q['id']}: {q['text']}")

    show("SAVE Q1='B'", client.save("Q1", "B"))
    show("SAVE Q2='TCP uses a 3-way handshake'", client.save("Q2", "TCP uses a 3-way handshake"))
    show("SAVE Q1='C' (changed my mind)", client.save("Q1", "C"))

    # Re-send an OLD seq on purpose, like a retry after a lost ACK.
    old_seq = client.acked["Q1"][0] - 2
    raw = client._call({"type": P.SAVE, "token": client.token, "seq": old_seq,
                        "question_id": "Q1", "answer": "B"})
    show(f"SAVE retry of old seq={old_seq}", raw)
    print("      ^ duplicate=True: the server did NOT overwrite the newer answer 'C'")

    show("HEARTBEAT", client.heartbeat())

    print("\n  -- simulating a network failure (connection dropped) --")
    client.drop_connection()
    show("SAVE Q3='A' (auto reconnect+RESUME)", client.save("Q3", "A"))
    print(f"      server says it holds: {client.server_saved}  (seq per question)")

    show("SUBMIT", client.submit())
    show("SUBMIT again (retry)", client.submit())
    try:
        client.save("Q4", "too late")
    except ExamError as exc:
        print(f"  {'SAVE after submit':<34} -> refused: {exc.code}")
    print(f"\n  client stats: {client.stats}")
    client.close()


def run_interactive(client: ExamClient):
    print("Commands: login | paper | save <QID> <answer...> | hb | submit | drop | status | quit")
    while True:
        try:
            line = input("exam> ").strip()
        except EOFError:
            break
        if not line:
            continue
        cmd, *rest = line.split(maxsplit=2)
        try:
            if cmd == "login":
                show("LOGIN", client.login())
            elif cmd == "paper":
                for q in client.get_paper()["paper"]["questions"]:
                    print(f"  {q['id']:>4}: {q['text']}")
            elif cmd == "save" and len(rest) == 2:
                show("SAVE", client.save(rest[0], rest[1]))
            elif cmd == "hb":
                show("HEARTBEAT", client.heartbeat())
            elif cmd == "submit":
                show("SUBMIT", client.submit())
            elif cmd == "drop":
                client.drop_connection()
                print("  connection dropped; the next command will reconnect and RESUME")
            elif cmd == "status":
                print(f"  token={client.token} next_seq={client.next_seq} acked={client.acked} "
                      f"remaining_ms={client.remaining_ms} stats={client.stats}")
            elif cmd == "quit":
                break
            else:
                print("  unknown command")
        except ExamError as exc:
            print(f"  ERROR {exc.code}: {exc.reply.get('message')}")
    client.close()


def main():
    parser = argparse.ArgumentParser(description="Online exam client")
    parser.add_argument("mode", choices=["demo", "interactive"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--student", default="S0001")
    parser.add_argument("--password", default=None, help="default: pw + digits of the student id")
    parser.add_argument("--source-ip", default=None)
    args = parser.parse_args()
    client = ExamClient(args.host, args.port, args.student, args.password, source_ip=args.source_ip)
    if args.mode == "demo":
        run_demo(client)
    else:
        run_interactive(client)


if __name__ == "__main__":
    main()
