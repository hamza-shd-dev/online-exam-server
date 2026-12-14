# Hamza – notes (14 Dec 2026)

My part: `server_async.py` (V3), `service.py`, `store.py`, `session.py`; experiments E1 (threads vs asyncio),
E3 (deadline spike and flush policy), E5 (crash recovery). Viva questions 13–17 and 21–24.

## 1. How one SAVE travels through the server

1. `server_async.py` reads one frame (4-byte length + JSON) with `protocol.read_message_async`.
2. It calls `ExamService.process(msg, conn)`. Both servers call the same function; only the waiting differs.
3. `service._save` checks the request: positive integer `seq`, a known question, an answer that is not too long.
4. **Duplicate check.** If `seq <= stored seq` for this question, it ACKs at once with `duplicate: true`.
   This is safe because the in-memory `stored seq` only ever holds data that is already committed.
5. Otherwise it queues a job for the writer thread (`store.submit_save`) and gets back a `Future`.
6. `server_async.py` waits with `await asyncio.wrap_future(future)`. The event loop keeps serving the other
   2,000 connections while this one waits. (The threaded server simply blocks its own thread here.)
7. The writer thread commits. Only then does `finish()` run, update memory and build the ACK.
8. The server writes the ACK frame back on the same TCP connection.

## 2. ACK only after commit (the main rule)

The ACK is a promise: "your answer is on disk". So the server must not send it before `COMMIT` has returned.
In `store._writer_loop` the futures are completed **after** `self.db.execute("COMMIT")`. With
`PRAGMA synchronous=FULL` in WAL mode, SQLite fsyncs the WAL file during the commit, so the data survives a
process crash and a power cut. If the commit fails (disk full, I/O error), every waiting request gets an
`ERROR` reply, never an ACK, and the client retries with the same seq.

## 3. Group commit (why it is fast enough)

An fsync costs a few milliseconds whether it writes 1 answer or 500. With **per-save** commits, 2,000 answers at
the deadline need 2,000 fsyncs one after another, which took 16–17 s in E3 and missed the 10 s target.
With **group commit**, the writer takes the first job, then collects everything else that is waiting
(plus anything arriving in a 2 ms window, up to 500 jobs) and commits them in **one** transaction with one fsync.
Every answer is still on disk before its ACK, so durability is identical, but there are far fewer fsyncs.
In E3 all 2,000 submissions were acknowledged within about 5.5 s.
Cost: each request waits up to about 2 ms extra for the batch to fill (on Windows, 15 ms until we fixed the
timer resolution with `timeBeginPeriod(1)`).

## 4. Idempotency (why retries are safe)

- **SAVE:** every save carries a per-student sequence number. The SQL in `store._run_job` only writes if the new
  seq is larger than the stored one; otherwise it changes nothing and the reply says `duplicate: true`.
  If the ACK is lost and the client retries with the **same** seq, the answer is not stored twice.
  An old, delayed retry can never overwrite a newer answer, because its seq is smaller.
- **SUBMIT:** `INSERT OR IGNORE` into `submissions`; a second SUBMIT returns `duplicate: true`.
- **LOGIN:** `INSERT OR IGNORE` on the session, then read back the stored token, so two LOGINs that race
  both get the same token.

## 5. RESUME after a dropped connection

The session lives in the database and in `SessionManager`, not in the TCP connection. When the Wi-Fi drops, the
client opens a new TCP connection and sends `RESUME{token}`. The server answers `RESUME_OK{saved: {q: seq}, last_seq}`:
exactly what is on disk. The client compares that with what it was waiting for and re-sends only the missing
answers, with their original seq. (In the GUI: "Simulate Wi-Fi drop", then the log shows "reconnected + RESUME".)

## 6. Crash recovery and the server-side timer

On start, `Store.load_state()` reads students, sessions, answers and submissions from SQLite and
`SessionManager.__init__` rebuilds the in-memory view from it. The exam end time is stored in the database too, so
after a crash the timer continues from where it was and is not reset. `remaining_ms` is computed from the
**server** clock in every reply, so a student cannot gain time by changing the laptop clock.
E5 / crash test: the server process was hard-killed while students were saving; after restart every ACKed answer
was found in the database (400 checked in the unit test, ~10,450 per E5 run, 0 lost on both servers).

## 7. Threads (V1) vs asyncio (V3), from E1

| at 2,000 students | threads | asyncio |
|---|---|---|
| OS threads | 2,003 (one per connection) | 3 |
| SAVE p99 | 685 ms | 332 ms |
| Jain fairness | 0.89 | 0.93 |
| peak memory (Windows) | 101 MB | 186 MB |

asyncio wins on tail latency and thread count, but the event loop must never do slow CPU work. In E1 its LOGIN p95
at 2,000 students was about 3 s, because one thread was busy during the arrival burst. E1b tested the likely cause,
PBKDF2 password hashing on the loop: moving it to a 4-thread pool (`--hash-in-thread 1`) cut LOGIN p95 from about
1.4 s to about 0.2 s and connect failures from 26.6 to 0. Threads are simpler to read and are kept as a fallback.

## 8. Things I would say if asked "what are the limits?"

- One machine, one SQLite file: the single writer is the bottleneck for writes, by design (simple and correct).
- Durability depends on the disk honouring fsync; a disk with a volatile write cache could still lose data.
- Most tests ran on one laptop over loopback, so real network delay comes only from the Linux lab (tc netem).
