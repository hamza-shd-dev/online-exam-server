"""
session.py - students, session tokens, the exam timer and the in-memory view
of what each student has saved.

WHY KEEP STATE IN MEMORY TOO?
  Answering RESUME or spotting a duplicate SAVE should not need a disk read.
  So we keep a small cache in RAM:
        student_id -> StudentState(token, saved={question_id: seq}, last_seq, submitted_ts)
  The cache is updated ONLY AFTER the database commit succeeded. So the cache
  never claims to hold something the disk does not hold. After a crash the cache
  is rebuilt from the database (Store.load_state), so nothing ACKed is forgotten.

THE SERVER CLOCK IS AUTHORITATIVE
  The exam end time is stored in the DB. Every reply carries remaining_ms computed
  from the SERVER clock. A student cannot get extra time by changing their PC clock,
  and a server restart does not reset the timer.
"""

import hmac
import secrets
import threading
import time

from store import hash_password


class StudentState:
    def __init__(self, token=None):
        self.token = token            # session token (None = never logged in)
        self.saved = {}               # question_id -> highest stored seq
        self.last_seq = 0             # highest seq ever stored (client continues from here)
        self.submitted_ts = None      # time of final submission, or None


class SessionManager:
    def __init__(self, state: dict, submit_grace_s: float = 5.0):
        self.lock = threading.Lock()  # the threaded server uses this from many threads
        self.start_ts = state["exam"]["start_ts"]
        self.end_ts = state["exam"]["end_ts"]
        self.title = state["exam"]["title"]
        self.submit_grace_s = submit_grace_s
        self.passwords = state["students"]                   # student_id -> (salt, hash)
        self.students = {}                                   # student_id -> StudentState
        self.token_owner = {}                                # token -> student_id

        # --- rebuild memory from what was on disk (crash recovery) ---
        for student_id, token in state["sessions"].items():
            self._state(student_id).token = token
            self.token_owner[token] = student_id
        for student_id, question_id, seq in state["answers"]:
            self._remember_save(student_id, question_id, seq)
        for student_id, ts in state["submissions"].items():
            self._state(student_id).submitted_ts = ts

    # ---------------- helpers ----------------
    def _state(self, student_id) -> StudentState:
        if student_id not in self.students:
            self.students[student_id] = StudentState()
        return self.students[student_id]

    def _remember_save(self, student_id, question_id, seq):
        st = self._state(student_id)
        if seq > st.saved.get(question_id, 0):
            st.saved[question_id] = seq
        st.last_seq = max(st.last_seq, seq)

    # ---------------- timer ----------------
    def remaining_ms(self, now=None) -> int:
        now = time.time() if now is None else now
        return max(0, int((self.end_ts - now) * 1000))

    def exam_over(self, now=None) -> bool:
        return (time.time() if now is None else now) >= self.end_ts

    def submit_window_closed(self, now=None) -> bool:
        return (time.time() if now is None else now) >= self.end_ts + self.submit_grace_s

    # ---------------- authentication ----------------
    def check_password(self, student_id: str, password: str) -> bool:
        record = self.passwords.get(student_id)
        if record is None:
            return False
        salt, stored_hash = record
        # compare_digest takes the same time whether the first or last char differs (no timing leak)
        return hmac.compare_digest(hash_password(password, salt), stored_hash)

    @staticmethod
    def new_token() -> str:
        return secrets.token_hex(16)      # 128 random bits: impossible to guess

    def existing_token(self, student_id: str):
        with self.lock:
            st = self.students.get(student_id)
            return st.token if st else None

    def register_session(self, student_id: str, token: str):
        """Called after the session row was committed."""
        with self.lock:
            self._state(student_id).token = token
            self.token_owner[token] = student_id

    def student_for_token(self, token):
        if not isinstance(token, str):
            return None
        with self.lock:
            return self.token_owner.get(token)

    # ---------------- answers ----------------
    def stored_seq(self, student_id: str, question_id: str) -> int:
        with self.lock:
            return self._state(student_id).saved.get(question_id, 0)

    def record_save(self, student_id: str, question_id: str, seq: int):
        """Called after the answer row was committed."""
        with self.lock:
            self._remember_save(student_id, question_id, seq)

    def record_submit(self, student_id: str, ts: float):
        with self.lock:
            st = self._state(student_id)
            if st.submitted_ts is None:
                st.submitted_ts = ts

    def snapshot(self, student_id: str) -> dict:
        """What RESUME / LOGIN tell the client: which saves the server already holds."""
        with self.lock:
            st = self._state(student_id)
            return {"saved": dict(st.saved), "last_seq": st.last_seq,
                    "submitted": st.submitted_ts is not None}

    def submitted(self, student_id: str) -> bool:
        with self.lock:
            return self._state(student_id).submitted_ts is not None
