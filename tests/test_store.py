"""
Storage tests: idempotency rule, submit-once, group commit, data survives reopening.
Run: python -m unittest tests.test_store -v
"""

import os
import tempfile
import threading
import unittest

from helpers import ROOT  # noqa: F401
from store import Store, read_all_answers, read_submissions


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def open(self, durability="group", new=True):
        store = Store(self.path, durability)
        store.setup_exam(minutes=10, new_exam=new, num_students=5)
        store.start()
        return store

    def test_newer_seq_wins_older_ignored(self):
        store = self.open()
        self.assertTrue(store.submit_save("S0001", "Q1", 1, "A").result()["stored"])
        self.assertTrue(store.submit_save("S0001", "Q1", 3, "C").result()["stored"])
        self.assertFalse(store.submit_save("S0001", "Q1", 2, "B").result()["stored"])   # stale
        self.assertFalse(store.submit_save("S0001", "Q1", 3, "C").result()["stored"])   # exact duplicate
        store.close()
        self.assertEqual(read_all_answers(self.path), {("S0001", "Q1"): (3, "C")})

    def test_submit_is_idempotent(self):
        store = self.open()
        first = store.submit_submit("S0002").result()
        second = store.submit_submit("S0002").result()
        store.close()
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["submitted_ts"], second["submitted_ts"])
        self.assertEqual(len(read_submissions(self.path)), 1)

    def test_session_token_is_stable(self):
        store = self.open()
        t1 = store.submit_session("S0003", "token-one").result()["token"]
        t2 = store.submit_session("S0003", "token-two").result()["token"]
        store.close()
        self.assertEqual(t1, "token-one")
        self.assertEqual(t2, "token-one")

    def test_group_commit_batches_many_writes(self):
        store = self.open("group")
        futures = []

        def writer(student):
            for q in range(1, 21):
                futures.append(store.submit_save(student, f"Q{q}", q, "x"))
        threads = [threading.Thread(target=writer, args=(f"S{i:04d}",)) for i in range(1, 6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for f in futures:
            f.result(timeout=10)
        commits = store.commits
        store.close()
        self.assertEqual(len(read_all_answers(self.path)), 100)
        self.assertLess(commits, 100, "group commit should need fewer commits than writes")

    def test_per_save_commits_each_write(self):
        store = self.open("per-save")
        for q in range(1, 11):
            store.submit_save("S0001", f"Q{q}", q, "x").result()
        self.assertEqual(store.commits, 10)
        store.close()

    def test_data_survives_reopen_and_exam_time_is_kept(self):
        store = self.open()
        store.submit_save("S0001", "Q5", 9, "kept").result()
        end_before = store.load_state()["exam"]["end_ts"]
        store.close()
        store2 = Store(self.path)
        store2.setup_exam(minutes=999, new_exam=False, num_students=5)   # must NOT reset the timer
        state = store2.load_state()
        store2.close()
        self.assertEqual(state["exam"]["end_ts"], end_before)
        self.assertIn(("S0001", "Q5", 9), state["answers"])


if __name__ == "__main__":
    unittest.main()
