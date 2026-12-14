# D5 – Demo plan, failure-and-recovery run, code walkthrough, viva question bank

## How to start the project: two terminals

The project is terminal-based. The **server** (the university's exam computer) and the **client** (one student's
laptop) are two separate programs that run at the same time, so each needs its own PowerShell window.

**Terminal 1: the server**
1. Press the Windows key, type `powershell`, press Enter.
2. Go into the project folder: `cd D:\cn\online_exam_server` (or the folder where you cloned the repository, e.g. `cd C:\Users\<you>\online-exam-server`; the prompt must end in the project folder name).
3. Start the server with a fresh exam: `python server_async.py --new-exam 1`
4. Wait for `listening on 0.0.0.0:9000`. Leave this window open and type nothing more in it.

**Terminal 2: the client (a student)**
1. Open a second PowerShell window the same way and put it next to the first one.
2. `cd D:\cn\online_exam_server`
3. Either run the automatic demo: `python client.py demo`
4. Or play a student yourself: `python client.py --student S0020 interactive`, then type the commands below.
5. Or use the desktop window (easiest to show in the demo): `python gui_client.py --student S0030`, click
   **Log in**, pick an answer, **Save answer**, **Simulate Wi-Fi drop**, save again, **Submit exam**. The log at the bottom
   shows every ACK seq and the reconnect + RESUME; the timer at the top comes from the server clock.

| Command typed inside the client | What it does |
|---|---|
| `login` | log in and receive a session token |
| `paper` | show the questions |
| `save Q1 B` | save answer B for question Q1 (question ids are case-sensitive: Q1, not q1) |
| `hb` | send a heartbeat |
| `status` | show which answers the server has confirmed |
| `drop` | simulate the Wi-Fi cutting out; the next command reconnects and resumes |
| `submit` | final submission |
| `quit` | leave the client and return to PowerShell |

**Other useful commands (in the project folder)**

| Purpose | Command |
|---|---|
| threaded server instead of asyncio | `python server_threaded.py --new-exam 1` |
| restart after a crash, keeping answers and timer | `python server_async.py` (without `--new-exam`) |
| kill the server hard (crash demo, third window) | `Get-Process python \| Where-Object {$_.CommandLine -like "*server_async*"} \| Stop-Process -Force` |
| load test with 500 simulated students | `python loadgen/loadgen.py --students 500 --arrival-window 10 --save-interval 5 --submit-after 40 --disconnect-frac 0.05 --verify-db data/exam.db --out results/demo` |
| run all 62 tests | `python -m unittest discover -s tests` |
| stop the server | Ctrl+C in Terminal 1 |

**Common problems:** "can't open file" means you are not in `D:\cn\online_exam_server` (repeat the `cd`);
"connection refused" means the server window is not running; "ALREADY_SUBMITTED" means that student already
submitted, so use another number such as `S0021`.

## 1. Ten-minute demo plan

Prepare two terminals in the project folder before the viva, plus Task Manager (or a third terminal for `Stop-Process`).

| Time | What you do | What you say |
|---|---|---|
| 0:00–1:00 | show `docs/PHASE1_ANALYSIS.md` architecture diagram | "Clients keep ONE TCP connection. Our protocol is length-prefixed JSON. Two server models share `service.py`, and every answer is committed to SQLite (WAL) *before* we ACK it." |
| 1:00–2:30 | T1: `python server_threaded.py --new-exam 1` · T2: `python client.py demo` | point at: LOGIN_OK token + remaining_ms; ACK with ack_seq; **duplicate=True** for the retried old seq; drop → automatic RESUME shows `{Q1:3, Q2:2}`; SUBMIT twice → second is duplicate |
| 2:30–5:00 | **failure and recovery (next section)** | "No acknowledged answer may be lost, so we prove it with a hard kill." |
| 5:00–6:30 | run `python loadgen/loadgen.py --students 500 --arrival-window 10 --save-interval 5 --submit-after 40 --disconnect-frac 0.05 --verify-db data/exam.db --out results/demo` against the **async** server | the summary prints latency percentiles, reconnects and `lost_answers: 0` |
| 6:30–8:30 | open `results/figures/` (E1 memory/latency, E3 spike, E4 TIME_WAIT timeline, lab E2 setup CDF with 1 s/3 s steps) | one sentence per figure: what we changed, what we saw, why (TCP theory) |
| 8:30–10:00 | recommendation table from the report | asyncio + group commit + backlog 4096 + NODELAY + heartbeat 20 s / idle 75 s + NAT-aware limits |

## 2. Failure-and-recovery demonstration (≈ 2.5 min)
1. T1: `python server_async.py --new-exam 1` (note the "exam ends in 60.0 minutes" line).
2. T2: `python client.py interactive --student S0007`, then `save Q1 first`, `save Q2 second`, `status`.
3. **Crash the server hard.** Task Manager → python.exe (server) → End task, or in PowerShell
   `Get-Process python | Where-Object {$_.CommandLine -like "*server_async*"} | Stop-Process -Force`.
   Ctrl+C would be a clean shutdown and proves less.
4. T2: `save Q3 third`. The client retries with backoff and fails while the server is down. Say:
   "the client does not know if Q3 arrived, so it will resend the **same seq**."
5. T1: restart **without** `--new-exam`: `python server_async.py`. Show that the remaining time continued
   from where it was (it is stored in the DB), not reset to 60 minutes.
6. T2: `save Q3 third` (or `hb`) → reconnect + RESUME → `status` shows `acked` with Q1, Q2, Q3.
7. Optional proof: `python -m unittest tests.test_crash_recovery -v` (20 students saving, hard kill,
   all ACKed answers still present).

## 3. Code walkthrough (what to say about each file)

**protocol.py**
* `encode_message` uses `struct.pack("!I", len)`: 4 bytes, network byte order, then the JSON.
* `recv_exact` loops because `recv(n)` can return fewer than n bytes. `b''` means the peer sent FIN.
* `read_message` has two timeouts. The *idle* timeout waits for the first byte. The *read* timeout is a
  deadline for the rest of the frame, which stops slowloris clients.
* `send_all` loops because `send` may accept only part of the buffer when the socket send buffer is full.
* The asyncio versions use `readexactly` and `drain()`. `drain()` is where TCP flow control pushes back.

**store.py**
* One writer thread owns the SQLite connection. Handlers put a `StoreJob` in a queue and wait on its `Future`.
* `_collect_batch` takes everything already queued (plus up to 2 ms more): this is **group commit**.
* `COMMIT` with `synchronous=FULL` means the WAL is fsynced. Only after that do we call `future.set_result`.
* SAVE rule: store only if `seq > stored seq` for that (student, question). The PRIMARY KEY makes duplicates impossible.

**session.py**: salted PBKDF2 password check with `hmac.compare_digest`; 128-bit random token; the in-memory map
`saved {q: seq}` is updated **after** the commit, so it never claims more than the disk holds; the timer comes from `end_ts` in the DB.

**limits.py**: token bucket (rate + burst); `ConnectionLimiter` counts *unauthenticated* connections per IP and
releases them at login; `InflightLimiter` makes us reply BUSY quickly instead of queueing without limit.

**service.py**: one `process()` for both servers; returns a reply or a `Pending` (a reply that must wait for a commit).

**server_threaded.py**: the accept loop, then one thread per connection doing read → process → (block on future) → write.
**server_async.py**: `asyncio.start_server`, one coroutine per connection, `await asyncio.wrap_future(future)`.
**server_common.py**: backlog, SO_REUSEADDR, TCP_NODELAY, keep-alive timings, buffer sizes, Windows 1 ms timer.
**gui_client.py**: a tkinter window on top of the same `ExamClient`. Network calls run on ONE worker thread (so the
window never freezes); results come back through a queue that the window checks every 50 ms, because only the tkinter
thread may touch widgets. Heartbeat every 20 s; the countdown restarts from every server `remaining_ms`.
**client.py / loadgen/async_client.py**: reconnect + RESUME, retry with the same seq, full-jitter backoff, req_id matching.
**loadgen/loadgen.py**: per-student event loop (save / heartbeat / drop / silent / submit), recorder, multi-process.

## 4. Viva question bank (with short answers)

### TCP basics in our project
1. **Why do you need framing?** TCP is a byte stream with no message boundaries. One `recv` may return half a
   SAVE or two SAVEs glued together. The 4-byte length tells us exactly how many bytes belong to the message.
2. **What is a partial read/write and where do you handle it?** `recv`/`send` may move fewer bytes than asked.
   `recv_exact` and `send_all` loop; `readexactly`/`drain` do it in asyncio. Test: `test_partial_reads_one_byte_at_a_time`.
3. **What happens in the three-way handshake during the login burst?** SYN → the server puts the entry in the SYN
   queue and sends SYN-ACK. The client's ACK moves it to the accept queue, and `accept()` removes it. If the accept
   queue is full, Linux drops the ACK/SYN, and the client retransmits the SYN after 1 s, then 3 s, 7 s total.
4. **What do backlog and somaxconn do?** backlog = accept-queue length requested in `listen()`. Linux caps it at
   `net.core.somaxconn`. Overflows show in `nstat` as `ListenOverflows`/`ListenDrops`.
5. **Why TIME_WAIT, and who gets it?** The side that closes first keeps the 4-tuple for 2·MSL, so delayed
   segments of the old connection can't corrupt a new one, and the last ACK can be resent. Our clients close
   first, so TIME_WAIT is spread across 2,000 machines instead of piling up on the server.
6. **Does tcp_fin_timeout shorten TIME_WAIT?** No. It is the FIN_WAIT_2 timeout; Linux TIME_WAIT is fixed at 60 s
   (we measured it in LAB E4).
7. **Why is per-request connection bad?** Each request costs a handshake (1 RTT) plus TIME_WAIT. At 400 conn/s
   from one IP on Windows (16,384 ports, 120 s TIME_WAIT, max ≈ 136 conn/s), ports run out → connect failures (E4).
8. **Nagle + delayed ACK?** Nagle holds a small segment while earlier data is unACKed; the receiver delays ACKs
   (40 ms Linux, ~200 ms Windows). If a client writes the header and body separately, the body waits for that
   delayed ACK. We send each message in one write *and* set TCP_NODELAY (E8). Measured: +47 ms per request on a
   real 4 ms Linux link (lab, visible in the pcap); no measurable effect on Windows loopback, because loopback ACKs
   arrive almost at once (an earlier "effect" there was session drift, found by re-measuring in one session).
9. **Keep-alive vs heartbeat?** Keep-alive is kernel probes after idle time (default 2 h, which is useless here).
   Our values: 60 s + 5×10 s = 110 s worst case. Heartbeat: the client sends every 20 s; the server closes after
   75 s of silence. The heartbeat also proves the *application* is alive and keeps NAT mappings fresh.
10. **What is a half-open connection?** One side died without sending FIN/RST (power loss, link cut). The other side
    thinks the connection is up until it sends something or a timer fires. We measured detection in the lab by cutting the link with netem.
11. **Flow control vs congestion control?** Flow control: the receiver's window stops the sender from overrunning the
    *receiver* (socket buffer sizes matter). Congestion control: cwnd stops the sender from overrunning the
    *network*; loss → cwnd reduction, RTO backoff (mobile group).
12. **Why can a small SO_SNDBUF slow a paper download?** Throughput ≤ window / RTT; 16 KB / 120 ms ≈ 133 KB/s < 2 Mbit/s.

### Design decisions
13. **Why ACK only after commit?** If we ACK first and crash, the student believes the answer is saved, but it is gone.
    The rule makes "acknowledged" mean "on disk".
14. **Per-save flush vs group commit?** Both are equally durable. Group commit shares one fsync across many saves,
    so the deadline spike needs fewer commits and has a lower tail latency (E3).
15. **How do you avoid duplicates when the client retries?** The same seq is reused. The server keeps the max seq per
    question, so `seq ≤ stored` → no change, but we still ACK with duplicate=true. SUBMIT is `INSERT OR IGNORE`.
16. **What if an old retry arrives after a newer save?** It has a lower seq, so it is ignored (stale), and the
    newer answer stays. Test: `test_duplicate_and_stale_saves_do_not_change_data`.
17. **Why is the server clock authoritative?** The end time lives in the DB, and every reply carries remaining_ms.
    Client clocks can be wrong or changed; a restart does not reset the timer.
18. **How do you treat NAT-ed labs?** Before login we only know the IP, so the limits there are loose (500
    unauthenticated connections, 200 logins/s per IP). After login, limits are per *session token* (10 req/s).
    E7 `nat_strict` shows what a naive per-IP limit does to a lab.
19. **Overload policy?** Fail fast: above max connections or in-flight requests we reply `BUSY` + `retry_after_ms`
    and the client backs off with jitter. An unbounded queue would only grow latency for everyone.
20. **Why exponential backoff with full jitter?** After a crash, 2,000 clients reconnect at the same moment. Random
    sleeps in [0, min(cap, base·2^n)] spread them out and avoid synchronised waves.
21. **Threads vs asyncio: which do you recommend, and why?** Use the measured E1/E3 numbers from the report.
    Threads: simple, but one OS thread per student (stack, scheduling). asyncio: one thread, cheap idle connections,
    but any blocking or CPU work stalls all students. Both are limited by the single writer and by the GIL.
22. **Why one SQLite writer thread?** SQLite allows one writer at a time. A single writer avoids lock contention and
    "database is locked" errors, and it makes group commit natural.
23. **What happens if the database write fails?** The future gets the exception, the client receives `SERVER_ERROR`
    (not an ACK), and it retries the same seq.
24. **How does RESUME work?** The client reconnects, sends the token, and gets `saved {q: seq}`, `last_seq` and
    `remaining_ms`; it resends unACKed saves and continues numbering from last_seq + 1.

### Experiments and analysis
25. **How did you make results trustworthy?** Fresh server and DB per run; ≥ 5 seeds; mean ± 95 % CI with
    Student-t; raw CSVs kept; loss is checked by comparing ACKs with the DB file (`verify.py`).
26. **Little's Law?** L = λW. Example from E3: the spike λ and the median submit latency give the average number of
    requests in the system, which we compare with the server's in-flight counter.
27. **Where does M/M/1 fail?** Group commit serves a whole batch per fsync, so service capacity rises with load.
    Arrivals are periodic and bursty, not Poisson, and fsync time is not exponential.
28. **Expected setup delay with SYN loss p?** Σ p^k(1−p)(2^k−1) s with Linux's 1 s initial RTO; P(fail) = p^7.
29. **SYN cookies?** With a full SYN queue, the server encodes connection state in the SYN-ACK sequence number and
    keeps no queue entry. Downside: some TCP options are lost (window scaling, SACK on old kernels). Only used under
    pressure. We tested this in the isolated lab only.
30. **How does your emulation differ from a real exam?** One machine for both sides; no real routers or Wi-Fi; app-level
    delay does not affect ACK timing (we use netem in the lab for that); laptop SSD fsync cost; Windows vs Linux kernel differences.

### Ethics
31. **Where did you run attack tests?** Only in a Docker network with `internal: true`: no route to the internet,
    which we verified with ping. Targets are restricted to the lab subnet; the slow-client test only hits our own
    server on loopback.
32. **AI assistance?** Declared in the report. We can explain and modify every module (see the walkthrough above).
