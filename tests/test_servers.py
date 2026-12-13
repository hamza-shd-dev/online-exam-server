"""
End-to-end tests. EVERY test runs against BOTH servers (threaded and asyncio),
which proves they implement the same protocol.

Run: python -m unittest discover -s tests -v
"""

import struct
import tempfile
import threading
import time
import unittest

from helpers import RawConnection, make_config
import protocol as P
from client import ExamClient, ExamError
from server_async import AsyncServer
from server_threaded import ThreadedServer
from store import read_all_answers, read_submissions


class ServerTestsMixin:
    server_class = None
    config_overrides = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(self.tmp.name, **self.config_overrides)
        self.server = self.server_class(self.config)
        self.port = self.server.start_background()

    def tearDown(self):
        RawConnection.close_all()
        self.server.stop()
        self.tmp.cleanup()

    def client(self, student="S0001", **kw):
        return ExamClient("127.0.0.1", self.port, student, **kw)

    def raw_login(self, student="S0001"):
        raw = RawConnection(self.port)
        reply = raw.request({"type": "LOGIN", "student_id": student, "password": "pw" + student[1:]})
        self.assertEqual(reply["type"], P.LOGIN_OK)
        return raw, reply["token"]

    # ---------------------------------------------------------------- happy path
    def test_full_exam_flow(self):
        c = self.client()
        login = c.login()
        self.assertEqual(login["type"], P.LOGIN_OK)
        self.assertGreater(login["remaining_ms"], 0)
        paper = c.get_paper()
        self.assertEqual(len(paper["paper"]["questions"]), self.config.num_questions)
        ack = c.save("Q1", "B")
        self.assertEqual((ack["type"], ack["ack_seq"], ack["duplicate"]), (P.ACK, 1, False))
        self.assertIn("remaining_ms", ack)
        self.assertEqual(c.heartbeat()["type"], P.HEARTBEAT_ACK)
        self.assertEqual(c.submit()["type"], P.SUBMIT_ACK)
        c.close()
        self.assertEqual(read_all_answers(self.config.db_path), {("S0001", "Q1"): (1, "B")})

    # ---------------------------------------------------------------- idempotency (F4)
    def test_duplicate_and_stale_saves_do_not_change_data(self):
        raw, token = self.raw_login()
        save = {"type": "SAVE", "token": token, "question_id": "Q2"}
        self.assertFalse(raw.request(save | {"seq": 5, "answer": "new"})["duplicate"])
        dup = raw.request(save | {"seq": 5, "answer": "new"})
        stale = raw.request(save | {"seq": 4, "answer": "old"})
        self.assertTrue(dup["duplicate"])
        self.assertTrue(stale["duplicate"])
        self.assertEqual(stale["ack_seq"], 4)
        raw.close()
        self.assertEqual(read_all_answers(self.config.db_path), {("S0001", "Q2"): (5, "new")})

    def test_submit_twice_records_once(self):
        c = self.client("S0002")
        c.login()
        first, second = c.submit(), c.submit()
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(list(read_submissions(self.config.db_path)), ["S0002"])
        with self.assertRaises(ExamError) as ctx:
            c.save("Q1", "late")
        self.assertEqual(ctx.exception.code, P.E_ALREADY_SUBMITTED)

    # ---------------------------------------------------------------- sessions & resume (F3)
    def test_resume_after_disconnect_reports_saved_answers(self):
        c = self.client("S0003")
        c.login()
        c.save("Q1", "A")
        c.save("Q7", "TCP")
        token = c.token
        c.drop_connection()                       # network failure
        raw = RawConnection(self.port)
        reply = raw.request({"type": "RESUME", "token": token})
        self.assertEqual(reply["type"], P.RESUME_OK)
        self.assertEqual(reply["saved"], {"Q1": 1, "Q7": 2})
        self.assertEqual(reply["last_seq"], 2)
        raw.close()

    def test_client_auto_reconnects_and_retries(self):
        c = self.client("S0004")
        c.login()
        c.save("Q1", "first")
        c.drop_connection()
        ack = c.save("Q2", "after reconnect")      # client reconnects + RESUMEs by itself
        self.assertEqual(ack["type"], P.ACK)
        self.assertEqual(c.stats["resumes"], 1)
        self.assertEqual(len(read_all_answers(self.config.db_path)), 2)

    def test_login_again_returns_same_session(self):
        _, token1 = self.raw_login("S0005")
        _, token2 = self.raw_login("S0005")
        self.assertEqual(token1, token2)

    # ---------------------------------------------------------------- errors
    def test_wrong_password(self):
        raw = RawConnection(self.port)
        reply = raw.request({"type": "LOGIN", "student_id": "S0001", "password": "nope"})
        self.assertEqual(reply["code"], P.E_AUTH_FAILED)

    def test_invalid_token(self):
        raw = RawConnection(self.port)
        reply = raw.request({"type": "SAVE", "token": "forged", "seq": 1, "question_id": "Q1", "answer": "x"})
        self.assertEqual(reply["code"], P.E_INVALID_TOKEN)

    def test_bad_fields_and_unknown_type_keep_connection_open(self):
        raw, token = self.raw_login()
        self.assertEqual(raw.request({"type": "DANCE"})["code"], P.E_BAD_REQUEST)
        self.assertEqual(raw.request({"type": "SAVE", "token": token, "seq": "one",
                                      "question_id": "Q1", "answer": "x"})["code"], P.E_BAD_REQUEST)
        self.assertEqual(raw.request({"type": "SAVE", "token": token, "seq": 1,
                                      "question_id": "Q999", "answer": "x"})["code"], P.E_BAD_REQUEST)
        self.assertEqual(raw.request({"type": "HEARTBEAT", "token": token})["type"], P.HEARTBEAT_ACK)

    def test_garbage_bytes_close_connection(self):
        raw = RawConnection(self.port)
        body = b"this is not json"
        raw.sock.sendall(struct.pack("!I", len(body)) + body)
        self.assertEqual(raw.read()["code"], P.E_BAD_REQUEST)
        self.assertTrue(raw.is_closed_by_server())

    def test_oversized_frame_rejected(self):
        raw = RawConnection(self.port)
        raw.sock.sendall(struct.pack("!I", P.MAX_MESSAGE_SIZE + 10))
        self.assertEqual(raw.read()["code"], P.E_TOO_LARGE)
        self.assertTrue(raw.is_closed_by_server())

    # ---------------------------------------------------------------- concurrency + durability
    def test_many_concurrent_students_no_lost_or_duplicated_answers(self):
        acked = {}
        errors = []

        def student(n):
            sid = f"S{n:04d}"
            try:
                c = self.client(sid)
                c.login()
                for q in range(1, 6):
                    c.save(f"Q{q}", f"{sid}-answer-{q}")
                acked.update({(sid, q): v for q, v in c.acked.items()})
                c.close()
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=student, args=(n,)) for n in range(1, 41)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        stored = read_all_answers(self.config.db_path)
        self.assertEqual(len(stored), 40 * 5)          # no duplicates possible (primary key), none lost
        for key, value in acked.items():
            self.assertEqual(stored[key], value)


class LimitTestsMixin:
    """Tests that need special limit/timeouts settings."""
    server_class = None

    def start(self, **overrides):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config(self.tmp.name, **overrides)
        self.server = self.server_class(self.config)
        self.port = self.server.start_background()

    def tearDown(self):
        RawConnection.close_all()
        self.server.stop()
        self.tmp.cleanup()

    def test_login_timeout_closes_silent_connection(self):
        self.start(login_timeout=0.5)
        raw = RawConnection(self.port)
        reply = raw.read(timeout=5)
        self.assertEqual(reply["code"], P.E_TIMEOUT)
        self.assertTrue(raw.is_closed_by_server())

    def test_slow_client_read_timeout(self):
        self.start(read_timeout=0.5)
        raw = RawConnection(self.port)
        raw.sock.sendall(b"\x00\x00")                   # half a header, then nothing (slowloris)
        self.assertEqual(raw.read(timeout=5)["code"], P.E_TIMEOUT)

    def test_connection_limit_rejects_gracefully(self):
        self.start(max_connections=2)
        a, b = RawConnection(self.port), RawConnection(self.port)
        time.sleep(0.3)
        c = RawConnection(self.port)
        reply = c.read()
        self.assertEqual(reply["code"], P.E_BUSY)
        self.assertIn("retry_after_ms", reply)
        a.close(), b.close(), c.close()

    def test_per_session_rate_limit(self):
        self.start(session_rate=1.0, session_burst=3.0)
        raw = RawConnection(self.port)
        token = raw.request({"type": "LOGIN", "student_id": "S0001", "password": "pw0001"})["token"]
        replies = [raw.request({"type": "HEARTBEAT", "token": token}) for _ in range(6)]
        codes = [r.get("code") for r in replies]
        self.assertIn(P.E_RATE_LIMITED, codes)
        # NAT check: ANOTHER student from the SAME IP is not affected by S0001's limit
        raw2 = RawConnection(self.port)
        token2 = raw2.request({"type": "LOGIN", "student_id": "S0002", "password": "pw0002"})["token"]
        self.assertEqual(raw2.request({"type": "HEARTBEAT", "token": token2})["type"], P.HEARTBEAT_ACK)

    def test_unauthenticated_per_ip_limit(self):
        self.start(max_unauth_per_ip=2)
        a, b = RawConnection(self.port), RawConnection(self.port)
        time.sleep(0.3)
        c = RawConnection(self.port)
        self.assertEqual(c.read()["code"], P.E_BUSY)
        # once a and b log in, they stop counting against the pre-login per-IP cap
        a.request({"type": "LOGIN", "student_id": "S0001", "password": "pw0001"})
        b.request({"type": "LOGIN", "student_id": "S0002", "password": "pw0002"})
        d = RawConnection(self.port)
        self.assertEqual(d.request({"type": "LOGIN", "student_id": "S0003",
                                    "password": "pw0003"})["type"], P.LOGIN_OK)

    def test_deadline_enforced_by_server_clock(self):
        self.start(exam_minutes=0.01, submit_grace_s=0.0)          # 0.6 second exam
        c = ExamClient("127.0.0.1", self.port, "S0001")
        c.login()
        time.sleep(1.0)
        with self.assertRaises(ExamError) as ctx:
            c.save("Q1", "too late")
        self.assertEqual(ctx.exception.code, P.E_TIME_UP)
        self.assertEqual(c.heartbeat()["remaining_ms"], 0)


class ThreadedServerTests(ServerTestsMixin, unittest.TestCase):
    server_class = ThreadedServer


class AsyncServerTests(ServerTestsMixin, unittest.TestCase):
    server_class = AsyncServer


class ThreadedLimitTests(LimitTestsMixin, unittest.TestCase):
    server_class = ThreadedServer


class AsyncLimitTests(LimitTestsMixin, unittest.TestCase):
    server_class = AsyncServer


if __name__ == "__main__":
    unittest.main()
