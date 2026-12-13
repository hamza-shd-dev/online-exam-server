"""
store.py - durable storage of sessions, answers and submissions in SQLite (WAL mode).

THE GOLDEN RULE (requirement F5)
--------------------------------
The server sends "ACK seq=7" ONLY AFTER answer #7 is committed to disk.
If the server crashes one microsecond after sending the ACK, the answer is
already in the database file and will be there after a restart.

HOW WRITES FLOW
---------------
    request handler                    writer thread (only one!)
    ---------------                    ------------------------
    future = store.submit_save(...) -> [ queue ] -> takes job(s) from queue
    ... waits on future ...                         BEGIN
                                                    run job 1, job 2, ... job k
                                                    COMMIT   (fsync to disk)
    <- future.set_result(...) ---------------------  wakes up all k waiters
    send ACK to client

Only one thread talks to SQLite, so there is no lock fighting and no
"database is locked" errors. Handlers wait on a concurrent.futures.Future:
  - the threaded server calls   future.result()            (blocks its thread)
  - the asyncio server does     await asyncio.wrap_future(future)  (no blocking)

FLUSH (DURABILITY) POLICIES
---------------------------
  per-save : 1 job per transaction, 1 fsync per answer. Simple, slowest.
  group    : the writer takes EVERY job waiting in the queue (up to group_max),
             waits up to group_window_ms for more, then commits them all in ONE
             transaction = ONE fsync. Under the deadline spike (2,000 submits in 5 s)
             this turns ~2,000 fsyncs into a few dozen. Each answer is still
             ACKed only after its commit, so it is just as safe as per-save.
  unsafe   : synchronous=OFF - commit does not wait for the disk. ONLY for the E3
             experiment, to measure how much durability costs. Never use in an exam.

WHY WAL + synchronous=FULL?
  In WAL (write-ahead log) mode, a commit appends to the -wal file and readers do
  not block the writer. synchronous=FULL makes SQLite fsync the WAL on every
  commit, so a committed transaction survives even a power cut. (NORMAL would
  survive a process crash but might lose the last commits on power loss.)

IDEMPOTENCY RULE FOR SAVE (requirement F4)
------------------------------------------
Each SAVE carries a sequence number `seq` that the client increases for every
new save. For one (student, question) pair we keep the answer with the
HIGHEST seq seen so far:
    new seq >  stored seq  -> store it (newer answer)
    new seq <= stored seq  -> duplicate or stale retry -> do not change anything,
                              but still ACK (the client must stop retrying)
The PRIMARY KEY (student_id, question_id) means duplicates are impossible by design.
"""

import hashlib
import logging
import os
import queue
import sqlite3
import threading
import time
from concurrent.futures import Future

log = logging.getLogger("store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS exam (
    id        INTEGER PRIMARY KEY CHECK (id = 1),   -- exactly one exam row
    title     TEXT NOT NULL,
    start_ts  REAL NOT NULL,                        -- unix time (server clock)
    end_ts    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
    student_id TEXT PRIMARY KEY,
    salt       TEXT NOT NULL,
    pw_hash    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    student_id TEXT PRIMARY KEY,
    token      TEXT NOT NULL UNIQUE,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS answers (
    student_id  TEXT NOT NULL,
    question_id TEXT NOT NULL,
    answer      TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    saved_ts    REAL NOT NULL,
    PRIMARY KEY (student_id, question_id)
);
CREATE TABLE IF NOT EXISTS submissions (
    student_id   TEXT PRIMARY KEY,
    submitted_ts REAL NOT NULL
);
"""


def hash_password(password: str, salt: str) -> str:
    """Salted SHA-256 with many rounds (PBKDF2), so the DB never holds plain passwords."""
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 1000).hex()


def default_password(student_id: str) -> str:
    """Simulated students: S0001 -> pw0001 (documented in README)."""
    return "pw" + student_id[1:]


def _complete(future, result=None, error=None):
    """Finish a future, unless the waiting handler gave up (cancelled it). The data is
    committed either way; a client that retries simply gets a 'duplicate' ACK."""
    if future.cancelled():
        return
    try:
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)
    except Exception:          # InvalidStateError if it was cancelled in between
        pass


class StoreJob:
    """One unit of work for the writer thread."""

    def __init__(self, kind: str, args: tuple):
        self.kind = kind          # "session" | "save" | "submit"
        self.args = args
        self.future = Future()    # completed by the writer AFTER the commit
        self.enqueued_at = time.monotonic()


class Store:
    """The SQLite database plus the single writer thread that commits all writes."""
    def __init__(self, db_path: str, durability: str = "group",
                 group_window_ms: float = 2.0, group_max: int = 500):
        """Open the database in WAL mode and choose the flush policy (per-save, group or unsafe)."""
        self.db_path = db_path
        self.durability = durability
        self.group_window = group_window_ms / 1000.0
        self.group_max = group_max if durability != "per-save" else 1
        self.jobs = queue.Queue()
        self.thread = None
        # statistics for metrics.py
        self.commits = 0
        self.jobs_done = 0
        self.last_batch_size = 0

        folder = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(folder, exist_ok=True)
        # isolation_level=None -> we write BEGIN/COMMIT ourselves (clear transaction boundaries)
        self.db = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        sync = "OFF" if durability == "unsafe" else "FULL"
        self.db.execute(f"PRAGMA synchronous={sync}")
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------------------
    # Start-up (runs BEFORE the writer thread starts, so no locking needed)
    # ------------------------------------------------------------------
    def setup_exam(self, minutes: float, new_exam: bool, num_students: int):
        """Create or reuse the exam. On a restart we KEEP the old end time:
        the timer is stored on disk, so a crash does not give students extra time."""
        row = self.db.execute("SELECT start_ts, end_ts FROM exam WHERE id=1").fetchone()
        if row is None or new_exam:
            now = time.time()
            self.db.execute("BEGIN")
            for table in ("exam", "sessions", "answers", "submissions"):
                self.db.execute(f"DELETE FROM {table}")
            self.db.execute("INSERT INTO exam VALUES (1, ?, ?, ?)",
                            ("CN Mid-Term (simulated)", now, now + minutes * 60))
            self.db.execute("COMMIT")
            log.info("new exam created: %.1f minutes", minutes)
        else:
            log.info("resuming existing exam from %s (data recovered from disk)", self.db_path)
        self._seed_students(num_students)

    def _seed_students(self, num_students: int):
        """Create the simulated student accounts (S0001, S0002, ...) if they do not exist yet."""
        count = self.db.execute("SELECT COUNT(*) FROM students").fetchone()[0]
        if count >= num_students:
            return
        log.info("creating %d simulated student accounts...", num_students - count)
        self.db.execute("BEGIN")
        for i in range(count + 1, num_students + 1):
            student_id = f"S{i:04d}"
            salt = os.urandom(8).hex()
            self.db.execute("INSERT OR IGNORE INTO students VALUES (?, ?, ?)",
                            (student_id, salt, hash_password(default_password(student_id), salt)))
        self.db.execute("COMMIT")

    def load_state(self) -> dict:
        """Read everything the server keeps in memory. This IS the crash recovery:
        whatever was committed before the crash is loaded back here."""
        start_ts, end_ts, title = self.db.execute(
            "SELECT start_ts, end_ts, title FROM exam WHERE id=1").fetchone()
        return {
            "exam": {"start_ts": start_ts, "end_ts": end_ts, "title": title},
            "students": {sid: (salt, pw) for sid, salt, pw in
                         self.db.execute("SELECT student_id, salt, pw_hash FROM students")},
            "sessions": dict(self.db.execute("SELECT student_id, token FROM sessions")),
            "answers": list(self.db.execute("SELECT student_id, question_id, seq FROM answers")),
            "submissions": dict(self.db.execute("SELECT student_id, submitted_ts FROM submissions")),
        }

    # ------------------------------------------------------------------
    # Public API used by the request handlers (thread-safe: just puts a job in a queue)
    # ------------------------------------------------------------------
    def submit_session(self, student_id: str, token: str) -> Future:
        """Queue 'save this session token'; the Future completes after the commit."""
        return self._enqueue("session", (student_id, token, time.time()))

    def submit_save(self, student_id: str, question_id: str, seq: int, answer: str) -> Future:
        """Queue 'save this answer'; the Future completes after the commit."""
        return self._enqueue("save", (student_id, question_id, seq, answer, time.time()))

    def submit_submit(self, student_id: str) -> Future:
        """Queue 'record this submission'; the Future completes after the commit."""
        return self._enqueue("submit", (student_id, time.time()))

    def queue_length(self) -> int:
        """How many writes are waiting for the writer thread (shown in metrics)."""
        return self.jobs.qsize()

    def _enqueue(self, kind, args) -> Future:
        """Wrap the request in a StoreJob, put it in the queue, return its Future."""
        job = StoreJob(kind, args)
        self.jobs.put(job)
        return job.future

    # ------------------------------------------------------------------
    # Writer thread
    # ------------------------------------------------------------------
    def start(self):
        """Start the single writer thread."""
        self.thread = threading.Thread(target=self._writer_loop, name="store-writer", daemon=True)
        self.thread.start()

    def close(self):
        """Finish the queued jobs, then stop the writer and close the DB."""
        if self.thread is not None:
            self.jobs.put(None)            # None = "stop" signal
            self.thread.join(timeout=10)
            self.thread = None
        self.db.close()

    def _collect_batch(self, first_job):
        """per-save: batch of 1. group: everything waiting + whatever arrives within the window."""
        batch = [first_job]
        stop = False
        deadline = time.monotonic() + self.group_window
        while len(batch) < self.group_max:
            try:
                remaining = deadline - time.monotonic()
                job = self.jobs.get(timeout=remaining) if remaining > 0 else self.jobs.get_nowait()
            except queue.Empty:
                break
            if job is None:
                stop = True
                break
            batch.append(job)
        return batch, stop

    def _writer_loop(self):
        """Writer thread: take a batch of jobs, run them in ONE transaction, COMMIT, then wake the waiters."""
        stop = False
        while not stop:
            job = self.jobs.get()
            if job is None:
                break
            batch, stop = self._collect_batch(job)
            try:
                self.db.execute("BEGIN IMMEDIATE")
                results = [self._run_job(j) for j in batch]
                self.db.execute("COMMIT")          # <- durability point (fsync with synchronous=FULL)
            except Exception as exc:               # disk full, I/O error, ...
                log.exception("commit failed; %d requests will get SERVER_ERROR", len(batch))
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                for j in batch:
                    _complete(j.future, error=exc)  # handler sends ERROR, NOT an ACK
                continue
            self.commits += 1
            self.jobs_done += len(batch)
            self.last_batch_size = len(batch)
            # Only NOW (after COMMIT returned) do we release the waiting handlers.
            for j, result in zip(batch, results):
                _complete(j.future, result=result)

    def _run_job(self, job: StoreJob) -> dict:
        """Run one job's SQL inside the current transaction (session, save or submit)."""
        if job.kind == "session":
            student_id, token, ts = job.args
            # INSERT OR IGNORE + SELECT: if a session already exists (e.g. two LOGINs raced),
            # everybody gets the same token -> LOGIN is idempotent too.
            self.db.execute("INSERT OR IGNORE INTO sessions VALUES (?, ?, ?)", (student_id, token, ts))
            (stored_token,) = self.db.execute(
                "SELECT token FROM sessions WHERE student_id=?", (student_id,)).fetchone()
            return {"token": stored_token}

        if job.kind == "save":
            student_id, question_id, seq, answer, ts = job.args
            row = self.db.execute("SELECT seq FROM answers WHERE student_id=? AND question_id=?",
                                  (student_id, question_id)).fetchone()
            if row is not None and seq <= row[0]:
                return {"stored": False, "seq": row[0]}       # duplicate / stale -> no change
            self.db.execute(
                "INSERT INTO answers VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(student_id, question_id) DO UPDATE SET "
                "answer=excluded.answer, seq=excluded.seq, saved_ts=excluded.saved_ts",
                (student_id, question_id, answer, seq, ts))
            return {"stored": True, "seq": seq}

        if job.kind == "submit":
            student_id, ts = job.args
            self.db.execute("INSERT OR IGNORE INTO submissions VALUES (?, ?)", (student_id, ts))
            (submitted_ts,) = self.db.execute(
                "SELECT submitted_ts FROM submissions WHERE student_id=?", (student_id,)).fetchone()
            return {"submitted_ts": submitted_ts, "duplicate": submitted_ts != ts}

        raise ValueError(f"unknown job kind {job.kind}")


# ----------------------------------------------------------------------
# Read-only helpers for tests and verification scripts (separate connection)
# ----------------------------------------------------------------------
def read_all_answers(db_path: str) -> dict:
    """{(student_id, question_id): (seq, answer)} - used to verify zero lost answers."""
    db = sqlite3.connect(db_path)
    try:
        return {(s, q): (seq, a) for s, q, a, seq in
                db.execute("SELECT student_id, question_id, answer, seq FROM answers")}
    finally:
        db.close()


def read_submissions(db_path: str) -> dict:
    """All submissions in the database file (used by tests and verification)."""
    db = sqlite3.connect(db_path)
    try:
        return dict(db.execute("SELECT student_id, submitted_ts FROM submissions"))
    finally:
        db.close()
