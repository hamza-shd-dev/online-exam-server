# Phase 1 – Requirement Analysis and Architecture

Project: **Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server**

This file sums up what the assignment asks for, how the project is built to meet it, and the order of work.

---

## 1. The project in plain words

The university wants 2,000 students to take a timed exam at the same moment. Each student runs a
**client program**, which opens one **TCP connection** to our **exam server**. Over that connection
the client:

1. **logs in** (and gets a *session token*, like a ticket),
2. **downloads the question paper**,
3. **auto-saves answers** about every 30 s (each save has a *sequence number*),
4. sends a **heartbeat** now and then ("I'm still here"),
5. **submits** at the end.

TCP only carries a *stream of bytes*. It does not know where one message ends and the next one starts.
So we design our own **application protocol** on top of TCP. Each message is sent as
`[4-byte length][JSON text]`, so the receiver always knows how many bytes to read.

Things that make the project hard (and interesting):

| Situation | What goes wrong | Our answer |
|---|---|---|
| 2,000 logins in ~1 minute | the listen/accept queue overflows, SYNs are dropped, clients wait 1 s, 3 s, 7 s… | large `listen()` backlog, fast accept loop, client retry with backoff + jitter |
| Wi-Fi/mobile drops | connection dies mid-save, so the client doesn't know if the answer was stored | session token + `RESUME` + idempotent `SAVE` (same seq means it's a duplicate, not a new answer) |
| Server crash | answers held only in RAM are lost | ACK only **after** a SQLite (WAL) commit, so data is on disk before the student is told "saved" |
| Deadline spike | 2,000 SUBMITs in 5 s, and each disk flush costs time | **group commit**: many answers share one disk flush |
| SYN flood / slow clients | sockets and threads used up | connection caps, read/idle/login timeouts, SYN cookies (kernel), rate limits |
| Lab behind NAT | 200 students share **one** IP, so a strict per-IP limit blocks the whole lab | loose per-IP limits **before** login, strict per-session limits **after** login |

---

## 2. Requirement checklist (from the PDF)

Status key: ✅ done in Phases 1–3 · 🔜 planned for a later phase

### Functional requirements (Section 2.2)

| ID | Requirement | Where | Status |
|---|---|---|---|
| F1 | Protocol with LOGIN, GET_PAPER, SAVE(seq, question_id), HEARTBEAT, SUBMIT, RESUME; ACK carries seq + remaining time; server clock authoritative | `protocol.py`, `service.py`, `docs/PROTOCOL.md` | ✅ |
| F2 | Framing over byte stream; partial reads **and** writes | `protocol.py` (`recv_exact`, `send_all`, async versions) + `tests/test_protocol.py` | ✅ |
| F3 | Session token at login; RESUME restores the session and lists the saves the server holds | `session.py`, `service.py` | ✅ |
| F4 | Idempotent SAVE / SUBMIT (no duplicates, no corruption) | `store.py` (per-question seq rule, primary keys), `service.py` | ✅ |
| F5 | ACK only after durable store; justified flush policy (per-save vs group commit) | `store.py` (`per-save`, `group`, and an `unsafe` baseline for experiments) | ✅ |
| F6 | ≥ 2 concurrency models: V1 thread-per-connection, V3 event-driven (V2 thread-pool optional) | `server_threaded.py`, `server_async.py` | ✅ (V2 🔜 optional) |
| F7 | Idle and read timeouts, TCP keep-alive and/or app heartbeat, with justified values | `config.py`, `server_common.py`, both servers | ✅ |
| F8 | Bounded connections and in-flight requests, graceful rejection, NAT-aware limits | `limits.py`, `service.py` | ✅ |
| F9 | Server logging + counters (connections, accepts, errors, latency, queue lengths) usable for graphs | `metrics.py` → `results/server_metrics_*.csv` | ✅ |
| F10 | Load generator: burst, autosave, heartbeat, disconnects, slow clients, deadline spike, multiple source IPs | `loadgen/` | 🔜 Phase 4 |

### Non-functional targets (Section 2.3), checked in Phases 4–6

| Metric | Target |
|---|---|
| Login latency, 2,000 clients over 60 s | p95 < 2 s |
| Connection failure rate during the burst | < 0.5 % after retries |
| SAVE RTT at steady state | p99 < 1 s |
| Deadline spike, 2,000 submits in 5 s | all ACKed within 10 s, none lost |
| Lost acknowledged answers (including a crash) | **0** (already tested in Phase 2, `tests/test_crash_recovery.py`) |
| Jain's fairness index | ≥ 0.9 |
| Resources at 2,000 clients | CPU, memory, file descriptors documented (`metrics.py` logs CPU %, RSS, threads, FDs) |

### Constraints (Section 2.4)
- NAT: per-session limits after login, looser per-IP limits before login. ✅ (`limits.py`)
- Single commodity machine; record CPU and memory. ✅ (metrics CSV)
- Attack experiments only in an isolated lab (Docker network with `internal: true` or Mininet). 🔜 Phase 5
- Declare AI-generated code. Use the AI-assistance declaration in the report (Phase 7).
  **You must understand and be able to change every line yourself.**

### Transport-layer items to investigate (Section 3.4) → Phase 5 experiments
1. Listen backlog / accept queue (`somaxconn`, `ListenOverflows`, `ListenDrops`)
2. SYN queue (`tcp_max_syn_backlog`), SYN retransmit delays of 1 s, 3 s, 7 s…
3. TIME_WAIT: who closes first, ephemeral port exhaustion, whether `tcp_fin_timeout` really shortens it
4. Keep-alive vs app heartbeat: detection time, mobile cost, NAT idle timeouts
5. Nagle + delayed ACK: `TCP_NODELAY` on SAVE/ACK (packet traces)
6. Socket buffers and flow control for large paper downloads to slow clients (`--paper-kb`, `--sndbuf`)
7. Congestion control under loss (mobile profile; cubic vs bbr optional)
8. Persistent connection vs one connection per request

The server already exposes every knob these experiments need:
`--backlog`, `--nodelay`, `--sndbuf`, `--rcvbuf`, `--keepalive-*`, `--idle-timeout`, `--read-timeout`,
`--durability`, `--paper-kb`, `--max-connections`, `--max-inflight`…

### Design decisions to justify (Section 3.5)

| # | Question | Current decision (to be confirmed with measurements) |
|---|---|---|
| 1 | Recommended concurrency model | Hypothesis: asyncio uses far less memory per connection; threads cost ~1 thread stack each. Measure in E1. |
| 2 | Who closes, and TIME_WAIT | The **client** closes normally, so TIME_WAIT lands on the 2,000 clients (spread out), not on the server. The server only closes on errors/timeouts. |
| 3 | Timeouts | heartbeat 20 s (client), idle timeout 75 s (3 missed heartbeats + slack), read timeout 15 s (a frame must finish within 15 s once started), login timeout 20 s, keep-alive 60 s idle + 5 × 10 s probes |
| 4 | Limits and NAT | pre-login: ≤ 500 unauthenticated connections per IP, login rate 200/s per IP (burst 1000); after login: 10 req/s per *session* (burst 30); global: 3,000 connections, 1,000 in-flight requests |
| 5 | Flush policy | **group commit** with SQLite WAL + `synchronous=FULL`: one fsync covers many answers, and no ACK is sent before the fsync |
| 6 | Overload behaviour | reject early with `ERROR BUSY` + `retry_after_ms` (don't queue without limit) |
| 7 | Reconnection storms | client uses exponential backoff with **full jitter**: `sleep = random(0, min(cap, base·2^attempt))` |

### Experiments (Section 4) → Phases 4–6
E1 concurrency models 100→2,000 · E2 login burst/backlog · E3 deadline spike × NODELAY × flush policy ·
E4 TIME_WAIT · E5 failures/crash · E6 heterogeneous clients · E7 security (isolated lab) · E8 TCP tuning.
≥ 5 repetitions, mean + 95 % CI.

### Analytical model (Section 4.4) → Phase 6/7
Arrival rate and queue sizing, Little's Law, M/M/1 or M/M/c, TIME_WAIT = rate × 60 s, SYN-loss setup delay,
dead-peer detection time.

### Deliverables (Section 5)
D1 proposal · D2 code repo (this) · D3 experiment data · D4 report 12–15 pages · D5 demo + viva · D6 statements.

---

## 3. Architecture

```
               +-------------------------------------------------------------+
  clients      |                         EXAM SERVER                         |
 (client.py,   |                                                             |
  loadgen/)    |  server_threaded.py  (V1: 1 thread per connection)          |
     |         |        or                                                   |
     |  TCP    |  server_async.py     (V3: asyncio event loop)               |
     +-------->|        |   uses protocol.py to read/write framed messages   |
               |        v                                                    |
               |  service.py   ExamService.process(msg)  <- the SAME logic   |
               |        |        for both servers                            |
               |        |-- limits.py   (connections, in-flight, rate, NAT)  |
               |        |-- session.py  (tokens, timer, in-memory state)     |
               |        |-- metrics.py  (counters, latency -> CSV)           |
               |        v                                                    |
               |  store.py  single WRITER THREAD + queue                     |
               |        |   per-save or GROUP COMMIT                         |
               |        v                                                    |
               |   SQLite  (WAL mode, synchronous=FULL)   data/exam.db       |
               +-------------------------------------------------------------+
```

**Why `service.py`?** It isn't in the suggested structure. Both servers must speak *exactly* the same
protocol, so all the request logic (validation, idempotency, timer, limits) lives in one place. The two
servers only differ in *how they wait*: a thread blocks on `future.result()`, while asyncio uses
`await asyncio.wrap_future(future)`. This makes the comparison in E1 fair: only the concurrency model changes.

**Why one writer thread in `store.py`?** SQLite allows only one writer at a time. If 2,000 threads all
tried to write, they would fight over the database lock. Instead, every write goes into a queue. One
thread takes **all waiting writes**, runs them in **one transaction**, does **one fsync**, and then
tells every waiting request "done". That is *group commit*.

### Message sequence (normal exam)

```
Client                                   Server                      SQLite
  |--- TCP SYN / SYN-ACK / ACK ---------->|                             |
  |--- LOGIN {student_id,password} ------>|-- INSERT session --------->|
  |<-- LOGIN_OK {token, remaining_ms} ----|<- commit ------------------|
  |--- GET_PAPER {token} ---------------->|                             |
  |<-- PAPER {questions...} --------------|                             |
  |--- SAVE {token, seq=1, Q3, "B"} ----->|-- UPSERT answer ---------->|
  |                                       |<- COMMIT + fsync ----------|
  |<-- ACK {ack_seq=1, remaining_ms} -----|   (ACK only after this!)   |
  |--- HEARTBEAT ------------------------>|                             |
  |<-- HEARTBEAT_ACK {remaining_ms} ------|                             |
  |   ...connection lost...  X            |                             |
  |--- (new TCP connection) RESUME ------>|                             |
  |<-- RESUME_OK {saved:{Q3:1}, last_seq} |                             |
  |--- SUBMIT {token} ------------------->|-- INSERT submission ------>|
  |<-- SUBMIT_ACK ------------------------|<- commit ------------------|
  |--- FIN (client closes first) -------->|                             |
```

---

## 4. Folder structure

```
online_exam_server/
├── protocol.py          framing (4-byte length + JSON), message types, error codes
├── config.py            all tunable values + command-line arguments (one place)
├── store.py             SQLite WAL storage, writer thread, flush policies, recovery
├── session.py           students, tokens, exam timer, in-memory answer state
├── limits.py            token buckets, connection limiter, in-flight limiter (NAT-aware)
├── metrics.py           counters, latency percentiles, CPU/memory -> CSV
├── service.py           ExamService: the protocol logic shared by all servers
├── server_common.py     socket setup (backlog, NODELAY, keep-alive, buffers), startup
├── server_threaded.py   V1 thread-per-connection
├── server_async.py      V3 asyncio
├── client.py            client library + demo / interactive CLI (retry, backoff, resume)
├── loadgen/             (Phase 4) load generator
├── experiments/         (Phase 5) E1–E8 scripts
├── labnet/              (Phase 5) Docker/Mininet + tc netem scripts
├── tests/               unit + end-to-end + crash-recovery tests (unittest, no extra installs)
├── results/             CSV output, ss/nstat/pcap captures
├── data/                SQLite database files
├── docs/                this file, PROTOCOL.md, later the report
└── README.md
```

---

## 5. Roadmap

| Phase | Work | Done when |
|---|---|---|
| 1 | Analysis, architecture (this file) | ✅ |
| 2 | protocol, store, session, limits, metrics, service, threaded server, client | all tests pass, incl. crash test |
| 3 | asyncio server with the same protocol | same end-to-end tests pass on both servers |
| 4 | load generator + client-side metrics CSV | 2,000 simulated students run against both servers |
| 5 | E1–E8 scripts, labnet (Docker + netem), ss/nstat capture helpers | each script produces raw CSV |
| 6 | Run experiments (5 reps), stats (mean, 95 % CI), graphs, bug fixes | real numbers only; anything not run is marked PENDING |
| 7 | Proposal, report, demo plan, viva bank | |

### Testing strategy
- **Unit:** framing with 1-byte-at-a-time delivery (partial reads), oversized/invalid frames, store idempotency.
- **End-to-end:** each test runs against **both** servers: login, paper, save, duplicate save, stale save,
  resume after disconnect, submit twice, save after submit, bad token, garbage bytes.
- **Crash recovery:** start the server as a separate process, save answers, **hard-kill** it
  (like pulling the power cable for the process), restart it, and check that every ACKed answer is still there.
