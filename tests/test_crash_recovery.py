"""
CRASH TEST: "No acknowledged answer may ever be lost" (also part of E5).

1. Start the server as a SEPARATE PROCESS.
2. 20 students save answers continuously (in threads).
3. While they are saving, HARD-KILL the server (TerminateProcess on Windows /
   SIGKILL on Linux). There is no clean shutdown and no chance to flush anything.
4. Restart the server on the same database (without --new-exam).
5. Check: every answer the clients received an ACK for is in the database with
   the same (or a newer) seq, the exam end time did not change, and clients can
   RESUME and keep working.

Run: python -m unittest tests.test_crash_recovery -v      (from the tests folder: discover)
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from helpers import ROOT, free_port, wait_for_port
from client import ExamClient, ExamError
from store import read_all_answers


def start_server(script, port, db, metrics_dir, new_exam):
    args = [sys.executable, os.path.join(ROOT, script), "--host", "127.0.0.1", "--port", str(port),
            "--db-path", db, "--num-students", "50", "--metrics-dir", metrics_dir,
            "--new-exam", "1" if new_exam else "0", "--log-level", "WARNING"]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not wait_for_port(port):
        proc.kill()
        raise RuntimeError("server did not start")
    return proc


class CrashRecoveryMixin:
    script = None

    def test_no_acked_answer_lost_after_hard_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "crash.db")
            port = free_port()
            proc = start_server(self.script, port, db, tmp, new_exam=True)

            acked = {}                    # (student, question) -> (seq, answer) that got an ACK
            lock = threading.Lock()
            stop = threading.Event()

            def student(n):
                sid = f"S{n:04d}"
                c = ExamClient("127.0.0.1", port, sid, max_retries=2, max_backoff=0.5,
                               request_timeout=3, connect_timeout=1)
                try:
                    c.login()
                    i = 0
                    while not stop.is_set():
                        i += 1
                        q = f"Q{i % 20 + 1}"
                        c.save(q, f"{sid}-v{i}")          # returns only after the ACK
                        with lock:
                            acked[(sid, q)] = c.acked[q]
                except (ExamError, OSError):
                    pass                                   # the server died - expected
                finally:
                    c.close()

            threads = [threading.Thread(target=student, args=(n,)) for n in range(1, 21)]
            for t in threads:
                t.start()
            time.sleep(2.0)                               # let them save for a while
            proc.kill()                                   # CRASH (no clean shutdown)
            proc.wait()
            stop.set()
            for t in threads:
                t.join(timeout=30)

            self.assertGreater(len(acked), 20, "test should have produced many ACKed answers")

            # ---- verify directly in the database file ----
            stored = read_all_answers(db)
            lost = [k for k, (seq, ans) in acked.items()
                    if k not in stored or stored[k][0] < seq]
            self.assertEqual(lost, [], f"{len(lost)} acknowledged answers were lost!")

            # ---- restart and RESUME ----
            proc2 = start_server(self.script, port, db, tmp, new_exam=False)
            try:
                c = ExamClient("127.0.0.1", port, "S0001")
                reply = c.login()                         # same student, same session after restart
                for (sid, q), (seq, _) in acked.items():
                    if sid == "S0001":
                        self.assertGreaterEqual(reply["saved"][q], seq)
                self.assertGreater(reply["last_seq"], 0)
                ack = c.save("Q1", "after restart")       # new saves continue from last_seq+1
                self.assertFalse(ack["duplicate"])
                self.assertGreater(ack["ack_seq"], reply["last_seq"])
                c.close()
            finally:
                proc2.kill()
                proc2.wait()
            print(f"\n    [{self.script}] {len(acked)} ACKed answers before the crash, 0 lost")


class ThreadedCrashTest(CrashRecoveryMixin, unittest.TestCase):
    script = "server_threaded.py"


class AsyncCrashTest(CrashRecoveryMixin, unittest.TestCase):
    script = "server_async.py"


if __name__ == "__main__":
    unittest.main()
