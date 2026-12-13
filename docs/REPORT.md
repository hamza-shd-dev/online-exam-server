# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Computer Networks – Assignment 3 (D4 Technical Report)**
Group: Ali (reg. no. ______), Hamza (reg. no. ______), Qais (reg. no. ______) · Code: `online_exam_server/` · Raw data: `results/`

> Every number in this report was measured by the scripts in `experiments/` and `labnet/` and comes from
> `results/RESULTS.md` (mean ± 95 % confidence half-width, Student-t). Anything not measured is marked
> **PENDING** or labelled as *theory*.

---

## 1. Problem analysis and stakeholder requirements

The university needs a timed exam for **2,000 simultaneous students**. Clients come from campus labs (many
behind one NAT address), hostels/homes (broadband) and mobile data (high delay, loss). Five situations stress the
system differently: the **start-of-exam login burst** (handshake queues), the **steady state** (2,000 long-lived
connections with small periodic messages), **connection failures** (in-flight answers with unknown fate), the
**deadline spike** (thousands of durable writes in a few seconds) and **hostile or accidental overload** (SYN
floods, slow clients, retry storms).

### 1.1 Stakeholder–requirement matrix

| Stakeholder | Key requirement (measurable) | Conflicts with | Decision |
|---|---|---|---|
| Students | login p95 < 2 s; never lose an ACKed answer; tolerate flaky links | IT security (strict per-IP limits, short timeouts) | session resume + idempotent saves; heartbeat 20 s / idle timeout 75 s |
| Invigilators / exam cell | server-authoritative timer; reliable submit; 0 lost answers | latency of durable writes | ACK only after commit; group commit; timer stored in the database |
| IT security | resist SYN floods, slow clients, abuse | NAT-ed labs (one IP = 200 students) | SYN cookies; read/login timeouts; loose per-IP limits before login, strict per-session limits after |
| Network administrators | uplink not saturated; fair sharing | more connections, bigger buffers | persistent connections; tiny messages; buffer auto-tuning |
| Management | modest hardware | over-provisioning | one laptop-class machine; CPU/memory measured |
| Helpdesk | predictable behaviour, clear failure modes | complex tuning | explicit error codes (`BUSY` + `retry_after_ms`, `TIME_UP`, …); per-second metrics CSV |

**Priorities when goals conflict:** correctness (no lost answers) > availability for legitimate students >
security hardening > latency > cost. In practice: we pay fsync latency for durability, and we give up a strict
per-IP defence so that NAT-ed labs are not locked out.

### 1.2 Targets (assignment §2.3), checked in §6
Login p95 < 2 s for 2,000 arrivals in 60 s · connect failures < 0.5 % after retries · SAVE p99 < 1 s ·
2,000 submissions in 5 s all ACKed within 10 s · **0** lost ACKed answers including a crash · Jain ≥ 0.9 within
a path group · CPU/memory/FDs documented at 2,000 clients.

## 2. Transport-layer background

* **TCP is a reliable, ordered byte stream** (RFC 9293). It has no message boundaries, which is why we need
  application framing. Connection setup is the three-way handshake. On the server, a SYN creates an entry in the
  **SYN queue** (SYN_RECV); the final ACK moves it to the **accept queue**, from which `accept()` takes it. The
  accept queue length is the `listen()` backlog, capped on Linux at `net.core.somaxconn`; the SYN queue is
  bounded by `tcp_max_syn_backlog`.
* **Retransmission timer** (RFC 6298): the initial RTO is 1 s, doubled on each timeout. A lost SYN therefore costs
  1 s, then 3 s, 7 s, … of setup delay (Linux: `tcp_syn_retries` = 6).
* **Connection termination:** the side that sends the first FIN enters **TIME_WAIT** for 2·MSL (Linux 60 s,
  Windows 120 s by default). This protects new connections from old duplicate segments and allows the last ACK
  to be resent. TIME_WAIT pins a 4-tuple, so a client making many short connections to one server can run out of
  **ephemeral ports**.
* **Keep-alive** (RFC 1122 §4.2.3.6): optional probes after an idle period (default 2 h); detects dead peers and
  half-open connections. An **application heartbeat** does the same at the application level, and also proves
  the peer *application* is responsive.
* **Nagle's algorithm** (RFC 896/1122) delays small segments while data is unacknowledged. **Delayed ACK**
  (RFC 1122, up to 500 ms; Linux ~40 ms, Windows ~200 ms) holds ACKs to piggy-back them. Together they hurt
  write-write-read patterns; `TCP_NODELAY` disables Nagle.
* **Flow control:** the receive window advertises free buffer space. Throughput ≤ window / RTT, so socket buffer
  sizes matter on long, slow paths.
* **Congestion control** (RFC 5681): slow start, congestion avoidance, fast retransmit/recovery; Linux uses
  CUBIC (RFC 9438) by default. Loss on the mobile path reduces cwnd; repeated loss triggers RTO back-off.
* **SYN flooding** (RFC 4987): spoofed SYNs fill the SYN queue. **SYN cookies** encode the connection state in the
  SYN-ACK sequence number, so no queue entry is needed (at the cost of some TCP options).

## 3. System and protocol design

### 3.1 Architecture

```
 clients (client.py / loadgen) ── 1 persistent TCP connection each ──►  server_threaded.py (V1)  |  server_async.py (V3)
                                                                                  │ protocol.py: 4-byte length + JSON
                                                                                  ▼
                                                                   service.py (one protocol logic for both)
                                                          limits.py · session.py · metrics.py (CSV each second)
                                                                                  ▼
                                                    store.py: ONE writer thread, queue, group commit
                                                                                  ▼
                                                              SQLite WAL, synchronous=FULL (fsync)
```
Both servers call the same `ExamService.process()`; only the **waiting** differs (a blocked thread vs.
`await asyncio.wrap_future`). The E1 comparison therefore isolates the concurrency model.

### 3.2 Protocol
Frame = 4-byte big-endian length + UTF-8 JSON (max 4 MB). Messages: LOGIN → LOGIN_OK{token, saved, last_seq,
remaining_ms}; GET_PAPER → PAPER; SAVE{token, seq, question_id, answer} → ACK{ack_seq, question_id, duplicate,
remaining_ms}; HEARTBEAT → HEARTBEAT_ACK; SUBMIT → SUBMIT_ACK{duplicate}; RESUME{token} → RESUME_OK{saved{q: seq},
last_seq}; ERROR{code, retry_after_ms}. Full specification with examples: `docs/PROTOCOL.md`.

**Message sequence (normal exam, with a disconnect):**
```
Client                                 Server                         SQLite
 |--SYN / SYN-ACK / ACK--------------->|                                |
 |--LOGIN----------------------------->|--INSERT session-------------->|
 |<--LOGIN_OK{token,remaining_ms}------|<--COMMIT (fsync)--------------|
 |--SAVE{seq=1,Q3,"B"}---------------->|--UPSERT if seq>stored-------->|
 |<--ACK{ack_seq=1}--------------------|<--COMMIT (fsync)--------------|   ACK only after commit
 |   X connection lost                 |                                |
 |--new TCP connection, RESUME{token}->|                                |
 |<--RESUME_OK{saved:{Q3:1},last_seq}--|                                |
 |--SUBMIT---------------------------->|--INSERT OR IGNORE------------>|
 |<--SUBMIT_ACK------------------------|<--COMMIT----------------------|
 |--FIN (client closes first)--------->|                                |
```

**Connection state machine:** UNAUTHENTICATED (login timeout 20 s, counted against the per-IP pre-login cap) →
LOGIN/RESUME → AUTHENTICATED (idle timeout 75 s, read timeout 15 s per frame, per-session rate limit) → CLOSED.
Sessions live in the database and outlive connections and server restarts.

### 3.3 Key design decisions (assignment §3.5)

| # | Question | Decision | Justification (evidence in §6) |
|---|---|---|---|
| 1 | Concurrency model | **asyncio (V3)**, threads as a fallback | see E1/E3 |
| 2 | Who closes / TIME_WAIT | **client closes first**; one persistent connection per student | TIME_WAIT goes to the side that closes first (E4, LAB E4) |
| 3 | Timeouts | heartbeat 20 s; idle 75 s; read 15 s per frame; login 20 s; keep-alive 60 + 5 × 10 s | a mobile student survives 30–40 s stalls; dead peers found in ≤ 75 s (LAB dead-peer, E6) |
| 4 | Limits and NAT | pre-login per IP: 500 connections, 200 logins/s (burst 1000); post-login per session: 10 req/s (burst 30); global: 3,000 connections, 1,000 in flight | E7 `nat_strict` shows the damage a naive per-IP limit does |
| 5 | Flush policy | **group commit** with WAL + `synchronous=FULL` | same durability as per-save, fewer fsyncs (E3) |
| 6 | Overload behaviour | **reject early** with `BUSY` + `retry_after_ms` | bounded latency for accepted requests (LAB E2) |
| 7 | Reconnection storms | exponential backoff **with full jitter**, cap 8 s | crash recovery (E5) |

**Idempotency.** Every SAVE carries a per-student sequence number. For each (student, question) the server
stores the answer only if `seq > stored seq`; otherwise it ACKs with `duplicate: true` and changes nothing. Retries
reuse the same seq, so a lost ACK can never cause a duplicate, and an old retry can never overwrite a newer answer.
SUBMIT is `INSERT OR IGNORE`. LOGIN returns the existing token.

**Durability.** One writer thread takes every queued job (up to 500, plus a 2 ms window), executes them in one
transaction and COMMITs. With `synchronous=FULL`, the WAL is fsynced, and only then are the waiting handlers
released to send ACKs. The in-memory view (`saved {q: seq}`) is updated after the commit, so RESUME never reports
something the disk does not hold. On restart, `Store.load_state()` rebuilds memory from the database; the exam end
time also comes from the database, so the timer continues and is not reset.

## 4. Implementation and testing approach

Python 3.12, standard library only for the server (`socket`, `threading`, `asyncio`, `sqlite3`, `hashlib`,
`hmac`, `secrets`); `psutil`/`matplotlib` only for measurement and graphs.

| Module | Lines of responsibility |
|---|---|
| `protocol.py` | framing; `recv_exact`/`send_all` loops for partial reads/writes; idle vs read timeout; asyncio versions |
| `store.py` | schema, WAL, writer thread, per-save/group/unsafe policies, idempotent SQL, recovery |
| `session.py` | PBKDF2 passwords, 128-bit tokens, server timer, committed-state cache |
| `limits.py` | token buckets, NAT-aware `ConnectionLimiter`, `InflightLimiter` |
| `service.py` | the protocol logic shared by both servers |
| `server_threaded.py`, `server_async.py`, `server_common.py` | V1, V3, socket options |
| `client.py`, `loadgen/` | client library, asyncio load generator, verification of lost answers |

**Testing** (`python -m unittest discover -s tests`, 57 tests, all passing; each end-to-end test runs on both servers):
framing with 1-byte-at-a-time delivery, glued frames and 2 MB partial writes; malformed/oversized frames; store
idempotency and group commit; full exam flow; duplicate/stale saves; resume; auto-reconnect; wrong
password/token; login and read timeouts; connection cap; per-session rate limit not affecting a neighbour on the same IP;
pre-login per-IP cap; deadline enforcement; 40 concurrent students with no lost or duplicated answers; and a
**crash test** that hard-kills the server process while 20 students save, then verifies every ACKed answer in
the database after restart (400 checked, 0 lost, on both servers).

**Platform finding during implementation:** on Windows, `asyncio.sleep(0.002)` took 15.4 ms on average (the
default 15.6 ms timer tick), which turned the 2 ms group-commit window and every short timer into ~15 ms.
`timeBeginPeriod(1)` (in `server_common.improve_timer_resolution`) reduced it to 2.5 ms.

## 5. Experimental setup and methodology

**Hardware/software.** One laptop: Intel Core i5-8365U (4 cores / 8 threads, 1.6 GHz base), 16 GB RAM,
SATA SSD (SanDisk X400), Windows 11 (build 26200), Python 3.12.10. Ephemeral ports: 49152–65535 (16,384). The Linux experiments
run in Docker Desktop on the same laptop: WSL2 kernel 6.18, `ip_local_port_range` 32768–60999, `tcp_syn_retries` 6,
congestion control cubic or reno (BBR is not available in this kernel). Kernel settings are recorded per experiment in
`results/<EXP>/system_info.json` and via `lab.py check`.

**Isolated lab.** Five containers (server, campus, broadband, mobile, attacker) on a Docker network with
`internal: true` (10.77.0.0/24). We verified there is no route to the internet (`ping 8.8.8.8` fails from inside).
`tc netem` gives every client container its path profile (assignment §3.2), and the server shapes the return direction
per client address with HTB + netem. Note: each *group* shares one emulated link (like a cell sector), so we keep
group sizes small where bandwidth matters (lab E8).

**Client behaviour model** (`loadgen/loadgen.py`): arrivals burst / uniform / Poisson over 0–60 s; LOGIN, GET_PAPER;
SAVE of a random question every *s* s (±20 % jitter, random phase; *s* = 30 s real, 5 s in accelerated runs),
200-byte answers; HEARTBEAT every 10–20 s; a configurable fraction of students disconnects 1–3 times (offline 1–10 s);
silent clients; slow clients; final SAVE + SUBMIT uniformly in the last 5 s before the deadline. One persistent TCP
connection per student; exponential backoff with full jitter (base 0.25 s, cap 8 s, 6–8 retries).

**Method.** Each configuration was repeated **5 times** (TIME_WAIT experiments 3 times, because each run must wait ~2 min
for TIME_WAIT to drain) with different seeds, each time with a fresh server process and database. We report
**mean ± 95 % confidence half-width (Student-t)**. Per run we keep per-request and per-connection CSVs, per-second server
metrics, `acked.json` + `verify.json` (lost-answer check against the database file), `tcp_states.csv`
(netstat/ss), nstat deltas, `ss -s`/`ss -tin` snapshots and SYN pcaps (lab). In total 351 runs (all completed; 0 lost answers).

**Runs that were redone (all original data kept in `results/_discarded/`):**
(1) a lab SYN-flood run with random spoofed sources never reached the server (no route back inside an internal
network), so we spoofed unused addresses inside the lab subnet instead; (2) the first lab SYN-flood comparison showed that
Linux keeps accepting SYNs from "proven" peers, so we also disabled the TCP metrics cache (§8); (3) lab Nagle at 200
students saturated the server's CPU inside the VM, so we used 50; (4) lab E8 with 50 students per group saturated the
shared group link, so we used 5; (5) one lab E8 run and lab E6 rep 1 were measured again because the laptop slept during a
run, or the run used an older setting.

**How emulation differs from a real exam day.** Clients and server share one machine (client CPU competes with the
server; we record the load generator's own CPU); all students in a group share one emulated link; loopback and Docker
bridges have no real router queues; app-level delay (Windows E6) does not delay TCP ACKs; real students save less often
than our accelerated runs but sit behind real Wi-Fi/NAT middleboxes; the laptop SSD (host) and the virtual disk (lab)
have very different fsync costs.

## 6. Results and analysis

All targets of §1.2 in one place (details below):

| Target | Result | Evidence |
|---|---|---|
| login p95 < 2 s, 2,000 in 60 s | **34 ms** (Windows); ~0.6 s with 2,000 in 10 s (Linux lab) | E2, LAB E2 |
| connect failures < 0.5 % after retries | **0 %** of students failed for uniform arrivals; 0 % even for the burst after retries | E2, LAB E2 |
| SAVE p99 < 1 s at steady state | **30–86 ms** up to 1,000 students; 332 ms (async) / 685 ms (threads) at 2,000 with 6× the real save rate | E1 |
| 2,000 submits in 5 s ACKed within 10 s, none lost | **5.4–5.5 s** with group commit, 0 lost; ✗ 16–17 s with per-save flush | E3 |
| 0 lost ACKed answers incl. crash | **0 lost of ~10,450 per run**, 10 hard kills; 0 in all 351 runs | E5, all |
| Jain ≥ 0.9 on comparable paths | 0.985–0.998 within groups (E6); 0.93 (async) / 0.89 (threads) overall at 2,000 | E1, E6 |
| resources at 2,000 clients | threads: 101 MB, 2,003 threads, 10,326 handles, CPU 109 % mean; async: 186 MB, 3 threads, 2,276 handles, 70 % | E1 |

### 6.1 E1: Concurrency models (V1 threads vs V3 asyncio)
SAVE every 5 s (6× the real rate), heartbeat every 10 s, final SAVE + SUBMIT at 45 s. Figures: `e1_save_p99.png`,
`e1_memory.png`, `e1_cpu.png`, `e1_threads.png`.

| students | model | LOGIN p95 (ms) | SAVE p50 (ms) | SAVE p99 (ms) | SUBMIT p99 (ms) | CPU mean (%) | peak RSS (MB) | threads | handles | Jain |
|---|---|---|---|---|---|---|---|---|---|---|
| 100 | threads | 35.1 ± 1.1 | 16.0 ± 0.4 | 29.5 ± 0.5 | 21.0 ± 1.1 | 5.0 | 35.0 | 103 | 702 | 0.988 |
| 100 | asyncio | 36.6 ± 1.2 | 16.7 ± 0.2 | 31.0 ± 1.2 | 23.6 ± 1.9 | 7.8 | 39.3 | 3 | 310 | 0.988 |
| 500 | threads | 36.2 ± 1.2 | 15.9 ± 0.1 | 30.4 ± 1.8 | 38.3 ± 13.3 | 19.6 | 49.3 | 503 | 2,707 | 0.992 |
| 500 | asyncio | 37.4 ± 1.0 | 16.4 ± 0.1 | 37.2 ± 2.3 | 41.0 ± 8.8 | 23.7 | 70.5 | 3 | 714 | 0.991 |
| 1,000 | threads | 39.9 ± 3.7 | 16.4 ± 0.0 | 86.0 ± 19.2 | 109.3 ± 30.5 | 47.8 | 67.1 | 1,003 | 5,219 | 0.964 |
| 1,000 | asyncio | 68.9 ± 37.4 | 17.4 ± 0.2 | 78.3 ± 20.3 | 92.4 ± 24.2 | 43.9 | 109.3 | 3 | 1,222 | 0.966 |
| 2,000 | threads | 119.2 ± 15.7 | 24.1 ± 1.8 | 684.8 ± 335.4 | 830.4 ± 412.3 | 109.3 | 100.5 | 2,003 | 10,326 | 0.886 |
| 2,000 | asyncio | 3,069.8 ± 1,037.5 | 27.2 ± 3.7 | 331.9 ± 127.3 | 359.3 ± 130.7 | 70.4 | 185.7 | 3 | 2,276 | 0.933 |

Zero lost answers and zero failed students in all 40 runs.

**Repeat at 2,000 students in a second session (E1r, daytime, 5 reps each):**

| model | LOGIN p95 (ms) | SAVE p50 (ms) | SAVE p99 (ms) | SUBMIT p99 (ms) | CPU mean (%) | peak RSS (MB) | threads | handles | Jain |
|---|---|---|---|---|---|---|---|---|---|
| threads | 70.4 ± 10.5 | 28.8 ± 0.8 | **133.6 ± 58.2** | 167.3 ± 71.5 | 100.2 ± 3.3 | 100.1 | 2,004 | 10,252 | 0.956 ± 0.019 |
| asyncio | **111.3 ± 31.2** | 32.6 ± 0.9 | **116.7 ± 37.4** | 135.9 ± 56.3 | 76.7 ± 2.9 | 186.1 | 3 | 2,246 | 0.968 ± 0.011 |

**The machine's speed drifted between sessions.** E1 ran during the night; E1r ran the next day with identical code and
settings. At 2,000 students the night session had 5× worse SAVE tails for threads (685 vs 134 ms), 3× worse for asyncio
(332 vs 117 ms), and an asyncio login p95 of 3.1 s instead of 0.11 s. We cannot say for sure what was different
(power/thermal state of the laptop or background activity are the likely causes). Two consequences: (1) we only compare
configurations measured **in the same session** (later reruns interleave configurations, rep 1 of each, then rep 2 …);
(2) we only draw conclusions that hold in **both** sessions.

**Analysis (conclusions that hold in both sessions).**
* Up to 1,000 students both models are equivalent. The median SAVE (16–17 ms) is the cost of one fsync on this SSD, so
  the disk, not the concurrency model, sets the latency.
* At 2,000 students (≈ 520 req/s, 6× the real save rate) both slow down. Threads have the larger tail in both sessions
  (685 vs 332 ms; 134 vs 117 ms) and lower fairness (0.89 vs 0.93; 0.96 vs 0.97).
* **CPU:** asyncio needs ~25–30 % less CPU (70–77 % vs 100–109 % of one core): no thread switching, and no
  2,000 threads competing for the GIL.
* **Threads and handles:** 2,003 OS threads and ~10,300 handles vs 3 threads and ~2,250 handles.
* **Memory (surprise):** asyncio used **more** (186 MB vs 100 MB). On Windows a thread's 512 KB stack is only reserved,
  not committed, while every asyncio (Proactor) connection keeps its own read buffers.
* **Session-dependent:** in the slow (night) session, the asyncio server could not accept connections fast enough during
  the arrival phase. Its single event-loop thread was CPU-bound (≈ 105–117 %), connections waited in the accept queue
  (in rep 1, 187 took ≥ 0.9 s ≈ the first SYN retransmission on Windows, and 62 connects failed and were retried),
  while logins took only 25–40 ms inside the server. One candidate cause is **PBKDF2 password hashing on the event loop**
  (in the threaded server the same hashing runs in parallel, because `hashlib` releases the GIL). E1b tests this.

**E1b: password hashing off the event loop.** Same load as E1, asyncio server only, with PBKDF2 either on the event loop
(`--hash-in-thread 0`, the E1 behaviour) or in a 4-thread pool (`--hash-in-thread 1`). All 20 runs (5 reps each)
were measured interleaved in one session on 2026-12-02. Figures: none separate; raw data in `results/E1b/`.

| students | hashing | LOGIN p50 (ms) | LOGIN p95 (ms) | connects ≥ 0.9 s | connect failures | SAVE p99 (ms) | CPU mean / peak (%) | threads | Jain |
|---|---|---|---|---|---|---|---|---|---|
| 1,000 | on loop | 22.4 ± 3.9 | 40.6 ± 4.4 | 0 | 0 | 75.2 ± 22.9 | 81 / 117 | 3 | 0.971 |
| 1,000 | thread pool | 25.8 ± 4.6 | 40.7 ± 5.7 | 0 | 0 | 140.0 ± 164.7 | 86 / 138 | 7 | 0.913 |
| 2,000 | on loop | 297.9 ± 493.2 | 1,416.7 ± 1,418.7 | 54.4 (all in rep 1: 272) | 26.6 (all in rep 1: 133) | 485.6 ± 496.8 | 102 / 118 | 3 | 0.924 |
| 2,000 | thread pool | **58.7 ± 76.0** | **215.5 ± 428.9** | **0** | **0** | 447.1 ± 326.4 | 111 / 176 | 7 | 0.913 |

Login p95 per repetition at 2,000 students (on loop → thread pool, same seed): 3,453 → 833, 853 → 47, 1,023 → 91,
988 → 57, 767 → 50 ms.

**Analysis.**
* **The hypothesis holds.** At 2,000 students, hashing in a thread pool lowered the login p95 in **every** paired repetition
  (by 4–20×), and the slow connection set-ups and connect failures disappeared. The confidence intervals are wide because
  rep 1 was much slower than the others for both settings (session drift again), but the paired comparison is one-sided.
* **Why:** PBKDF2 holds the CPU for several ms per login. On the event loop that blocks `accept()` and every other
  connection, so during the 10 s arrival phase the accept queue fills up and SYNs are retransmitted. In the pool,
  `hashlib` releases the GIL, so hashing runs on other cores in parallel (peak CPU 118 % → 176 %) while the loop keeps
  accepting.
* **What it does not change:** SAVE latency (p50 25–28 ms, p99 ≈ 450–490 ms with overlapping intervals) is set by the
  disk and the request rate, not by logins. At 1,000 students there is no measurable benefit, because the loop is not yet
  saturated during arrivals; the larger SAVE p99 there (140 ± 165 ms) comes from one slow repetition and is not significant.
* **Cost:** 4 extra threads and slightly higher mean CPU; memory unchanged (109 / 186 MB).
* **Conclusion:** the recommended configuration (§9) is asyncio **with** CPU-heavy work (password hashing) in a thread pool.

**Degradation points:** both models meet the targets up to 1,000 students at 6× the real save rate. At 2,000 students
(≈ 520 req/s) tails grow, and how much depends on the machine's state; under a slower CPU, threads lose on tail
latency and asyncio on accepting new connections. At the *real* exam rate (≈ 167 req/s for 2,000 students, §7.2), both
stay well below these points.

### 6.2 E2 / LAB E2: Start-of-exam burst, listen backlog and SYN retransmissions (items 1, 2)
2,000 logins (threaded server, per-IP login limits lifted so only the backlog is measured). Figures: `e2_login.png`,
`e2_setup_cdf.png`, `lab_e2_counters.png`, `lab_e2_setup_cdf.png`; pcaps `results/LAB_E2/raw/*/rep*/syn.pcap`.

Windows host:

| arrival | backlog | login p50 (ms) | login p95 (ms) | login max (ms) | setups ≥ 0.9 s | connect errors (retried) | students failed |
|---|---|---|---|---|---|---|---|
| all at once | 16 | 2,036.8 ± 266.8 | 3,224.5 ± 307.9 | 4,344 | 1,526 | 442.8 ± 31.6 | 0 |
| all at once | 128 | 2,102.2 ± 335.1 | 2,722.8 ± 331.9 | 3,550 | 1,622 | 324.0 ± 102.9 | 0 |
| all at once | 1024 | 2,160.3 ± 183.5 | 2,627.3 ± 230.8 | 3,270 | 1,838 | 174.2 ± 83.8 | 0 |
| over 10 s | 16–1024 | 32–33 | 49–51 | 81–105 | 0 | 0–0.2 | 0 |
| over 60 s | 16–1024 | 23 | 33–34 | 67–95 | 0 | 0 | 0 |

Linux lab (kernel counters from `nstat` on the server, client SYN retransmissions on the campus host):

| somaxconn | backlog | arrival | ListenOverflows = ListenDrops | client SYN retransmits | setups ≥ 0.9 s | login p95 (ms) |
|---|---|---|---|---|---|---|
| 128 | 128 | burst | 6,589 ± 804 | 2,249 ± 421 | 1,327 ± 142 | 7,411 ± 5,598 |
| 4096 | 128 | burst | 6,507 ± 488 | 2,049 ± 346 | 1,288 ± 24 | 7,740 ± 5,459 |
| 4096 | 4096 | burst | **0** | **0** | **0** | 5,677 ± 3,537 |
| any | any | over 10 s | 0 | 0 | 0 | 569–641 |

**Analysis.**
* **Item 1 (accept queue):** with backlog 128, Linux counted ~6,500 accept-queue overflows (`ListenOverflows`).
  Each overflow made the client retransmit its SYN, and the setup-time CDF shows steps at ~1 s and ~3 s (RFC 6298:
  initial RTO 1 s, doubled: the 1st retransmission at 1 s, the 2nd at 3 s), plus a step near 2 s that we did not
  isolate further. With **backlog = somaxconn = 4096** the counters are exactly 0. Raising somaxconn alone (4096 with
  backlog 128) changes nothing: the effective queue is min(backlog, somaxconn).
* **Windows behaves differently:** when the queue is full it actively **refuses** (RST) instead of silently dropping,
  so clients see connection errors (442 → 174 as the backlog grows) and retry. Every student still logged in.
* **Item 2 (SYN queue):** for legitimate traffic the SYN queue never filled (no `TCPReqQFullDrop`), matching the
  calculation (§7.1: < 240 entries even for the worst burst). The SYN queue only becomes the problem under attack (§8).
* With 0 overflows, the burst login p95 in the lab was still several seconds. That is **our own overload control**:
  2,000 simultaneous logins hit `max_inflight` = 1,000, so the server answered `BUSY` + `retry_after_ms`, and each new
  session also needs a durable commit on the lab's slow virtual disk. Spreading the start over ≥ 10 s removes all of it
  (p95 0.03–0.6 s).

### 6.3 E3: Deadline spike: durability policy and TCP_NODELAY
2,000 students, final SAVE + SUBMIT spread over the last 5 s (threaded server). Figures: `e3_submit.png`, `e3_all_acked.png`.
All 30 runs (6 configurations × 5 reps) were measured interleaved in **one session** on 2026-12-02 (see the note on
session drift in §6.1; an earlier set whose NODELAY-on and NODELAY-off rows came from different sessions is kept in
`results/_discarded/`).

| flush policy | NODELAY | SUBMIT p50 (ms) | SUBMIT p99 (ms) | SUBMIT max (ms) | all ACKed within (s) | DB commits | lost |
|---|---|---|---|---|---|---|---|
| per-save | on | 2,919 ± 325 | 7,640 ± 1,961 | 10,965 ± 2,328 | **16.2 ± 1.6** ✗ | 6,044 | 0 |
| per-save | off | 3,009 ± 314 | 9,254 ± 908 | 12,239 ± 1,179 | 16.6 ± 0.6 ✗ | 6,044 | 0 |
| **group** | on | **371 ± 141** | **617 ± 136** | 694 ± 141 | **5.47 ± 0.26** ✓ | 569 | 0 |
| group | off | 335 ± 230 | 558 ± 351 | 660 ± 425 | 5.43 ± 0.31 ✓ | 614 | 0 |
| unsafe (no fsync) | on | 240 ± 213 | 521 ± 698 | 669 ± 980 | 5.40 ± 0.66 | 599 | 0 |
| unsafe (no fsync) | off | 222 ± 37 | 402 ± 71 | 477 ± 82 | 5.24 ± 0.20 | 574 | 0 |

**Analysis.** With one fsync per write (~16 ms each), the single writer can commit only ~60 writes/s, but the spike
brings ~800 writes/s. Requests queue up, and the last ACK arrives after 16–17 s, **missing the 10 s target**. Group
commit puts ~10 writes into each fsync (570–610 instead of 6,044 commits), so every submission is acknowledged
~0.5 s after the spike ends (5.4–5.5 s). Durability with group commit costs ~110–130 ms of median latency compared with
no fsync at all, which is a small price for "acknowledged = on disk". **TCP_NODELAY makes no measurable difference**
here (all on/off intervals overlap), because every message is written with a single `send()`, so Nagle never holds
anything back (see E8).

### 6.4 E4 / LAB E4: TIME_WAIT, ephemeral ports and connection reuse (items 3, 8)
200 students, one SAVE per 0.5 s each (~400 requests/s) for 40 s. Figures: `e4_timewait_timeline.png`,
`e4_peak_tw.png`, `e4_failures.png`, `lab_e4_fin_timeout.png`.

Windows:

| mode | new conn/s | peak TIME_WAIT client | peak TIME_WAIT server | connect failures | students failed | SAVE p50 (ms) | SAVE p99 (ms) | TIME_WAIT gone after (s) |
|---|---|---|---|---|---|---|---|---|
| persistent | 5 | 201 | 0 | 0 | 0 | **19.1 ± 0.2** | 46.8 ± 6.9 | 120.4 ± 2.7 |
| per request, client closes | 392 | **14,893** | 0 | **800** | **200 (all)** | 489 ± 154 | 728 ± 136 | 115.4 ± 1.7 |
| per request, server closes | 399 | 10 | **14,192 ± 2,983** | 0 | 0 | 154 ± 121 | 524 ± 82 | 119.8 ± 3.8 |

Linux lab (per request, 200 students):

| who closes | tcp_fin_timeout | TIME_WAIT client | TIME_WAIT server | TIME_WAIT lifetime (s) |
|---|---|---|---|---|
| client | 60 | 11,970 ± 103 | 0 | 63.2 ± 0.6 |
| client | **10** | 11,973 ± 91 | 0 | **63.6 ± 1.1** |
| server | 60 | 2,155 ± 1,347 | 8,695 ± 1,483 | 63.4 ± 2.9 |
| server | **10** | 1,905 ± 650 | 8,898 ± 1,283 | **61.5 ± 1.4** |

**Analysis.**
* TIME_WAIT always appears on **the side that closes first**. The timeline shows it growing linearly at the connection
  rate and then flattening at ~14,900. That is the client running out of its 16,384 ephemeral ports: after that, every
  connect fails, and all 200 students gave up. This matches the estimate (§7.4): max ≈ 16,384 / 120 s ≈ 137 conn/s
  per client IP on Windows, and we opened 392/s.
* The measured TIME_WAIT lifetime is **~120 s on Windows** and **~60 s on Linux** (drain time incl. our 2 s polling).
* **Myth check:** `tcp_fin_timeout` = 10 instead of 60 did **not** shorten TIME_WAIT (61.5–63.6 s in both cases). It
  only limits FIN_WAIT_2; Linux TIME_WAIT is fixed at 60 s.
* Persistent connections need one handshake per student: 25× lower median latency (19 vs 489 ms), no port pressure.
  **Decision:** one persistent connection per student, and the **client closes first**. This spreads the 2,000
  TIME_WAIT entries over 2,000 machines, instead of keeping ~14,000 on the server as in the server-closes row.

### 6.5 E5: Disconnects, crash and recovery
1,000 students; 5 % disconnect 1–3 times; the server is **hard-killed at t = 30 s** and restarted 3 s later on the same
database. Figure: `e5_recovery.png`.

| model | ACKed answers checked | lost | wrong content | duplicate rows | lost submissions | timer jumps | reconnected after crash | recovery p50 (s) | p95 (s) | last (s) | students failed |
|---|---|---|---|---|---|---|---|---|---|---|---|
| threads | 10,453 ± 62 | **0** | **0** | **0** | **0** | **0** | 1,000 | 0.76 ± 0.11 | 2.03 ± 0.40 | 4.3 ± 2.4 | 0 |
| asyncio | 10,456 ± 53 | **0** | **0** | **0** | **0** | **0** | 1,000 | 0.88 ± 0.22 | 2.39 ± 0.32 | 4.5 ± 2.0 | 0 |

(Recovery is measured from the moment the restarted server first accepted a connection. Clients saw it down for
2.4–2.5 s on average.)

**Analysis.** Across 10 crashes, every one of ~10,450 ACKed answers per run was found in the database with the same
or a newer sequence number, and no student lost a submission or saw the exam clock jump. This is the ACK-after-commit
rule plus idempotent retries working as designed. The crash makes **all** 1,000 students reconnect at once. Thanks to
backoff with full jitter, they are spread over ~4 s instead of arriving in one wave: half are back within 0.8 s,
95 % within 2–2.4 s. During the outage SAVE p99 rises to ~5.2 s, because saves made while the server is down wait for
it to return; none are lost.

### 6.6 E6 / LAB E6 / dead peer: Heterogeneous clients and keep-alive vs heartbeat (items 4, 6, 7)
Windows (application-level delay, 1,000 students, asyncio). Figures: `e6_groups.png`, `e6_silent.png`, `lab_e6_*.png`,
`lab_deadpeer.png`.

| idle timeout | SAVE p95 campus / broadband / mobile (ms) | Jain campus / mobile / all | silent client dropped after: mean / max (s) |
|---|---|---|---|
| 30 s | 37.1 / 45.8 / 158.1 | 0.985 / 0.997 / 0.54 | 27.0 ± 0.4 / 29.7 |
| 75 s | 33.6 / 44.8 / 158.8 | 0.987 / 0.998 / 0.54 | 72.3 ± 1.0 / 74.9 |

Linux lab with real `tc netem` (1,000 students: 500 campus, 300 broadband, 200 mobile; SAVE and heartbeat every 10 s;
`durability=unsafe` so the lab's slow virtual disk does not hide network effects):

| model | SAVE p50 campus / broadband / mobile (ms) | SAVE p95 campus / broadband / mobile (ms) | LOGIN p95 campus / mobile (ms) | Jain campus / broadband / mobile | failed |
|---|---|---|---|---|---|
| threads | 8.4 / 34.7 / 139.7 | 11.9 ± 0.8 / 38.0 ± 0.7 / 198.4 ± 5.1 | 20.4 / 924.6 | 0.987 / 0.990 / 0.968 | 0 |
| asyncio | 8.5 / 34.8 / 139.8 | 11.9 ± 0.7 / 37.9 ± 0.7 / 194.5 ± 2.8 | 19.2 / 782.1 | 0.996 / 0.988 / 0.957 | 0 |

The medians sit just above each path's base RTT (4 / 30 / ~120 ms). Mobile is the only group with a large gap between
median and p95 (+55–60 ms, jitter and retransmissions), and its login p95 is ~0.8–0.9 s against ~20 ms on campus:
a 2 % loss each way means about 1 in 25 handshakes loses a SYN or SYN-ACK and waits for the 1 s retransmission (§7.5).
Both server models behave the same at this load (≈ 21 % CPU).

Dead-peer detection in the Linux lab (a mobile client logs in, then its link is cut with netem loss 100 %, so no FIN
or RST ever arrives: a half-open connection):

| detector | theory (from last data) | measured from last data (s) |
|---|---|---|
| app heartbeat / idle timeout 30 s | 30 s | **30.7 ± 0.7** |
| TCP keep-alive 10 s + 3 × 5 s | 25 s | **26.1 ± 0.5** |

**Analysis.** Latency per group follows the path RTT, and fairness **within** each group is 0.985–0.998, above the 0.9
target. Across groups Jain is 0.54, as expected for paths with ~30× different RTT; the assignment target applies only
to comparable paths. Both dead-peer mechanisms match their formulas within ~1 s. Our heartbeat (20 s) + idle timeout
(75 s) detects a dead or frozen client in ≤ 75 s. Unlike default keep-alive (2 h) it also covers a *frozen
application* whose kernel still ACKs. It costs ~15–20 bytes/s per student and keeps NAT mappings warm. Keep-alive
(60 + 5 × 10 = 110 s) stays enabled as a second line for connections whose application stalls on the server side.

### 6.7 E7: Slow clients and NAT side effects (local part of security; SYN flood in §8)
1,000 legitimate students arriving over 20 s, **all from one address** (one NAT-ed lab); the attacker uses a separate
address. Figures: `e7_failure_rate.png`, `e7_login.png`.

| case | students who could not log in | login p95 (ms) | attacker connections held | server read timeouts |
|---|---|---|---|---|
| baseline | 0 % | 38.8 ± 1.2 | – | 0 |
| 2,900 slow clients, defences off | **26.1 ± 4.2 %** | 10,186 ± 596 | 2,900 | 0 |
| 2,900 slow clients, our defences | **0 %** | 30.2 ± 4.5 | 1,617 ± 662 (attacker's own count) | 1,500 |
| naive strict per-IP limit (20 conns, 5 logins/s), no attack | **83.1 ± 0.2 %** | 12,530 ± 114 | – | 0 |

**E7b, re-measured after the lingering-close fix (§8):**

| case | could not log in (before → after) | BUSY replies the clients actually received (rep 1) | how they failed |
|---|---|---|---|
| slow clients, defences off | 26.1 % → **18.4 ± 2.8 %** | ~3 → **3,656** | before: `ConnectionAbortedError` (RST); after: gave up after repeated `BUSY` |
| naive strict per-IP limit | 83.1 % → **82.3 ± 0.1 %** | ~1 → **6,068** | before: RST; after: `BUSY` (753) / `RATE_LIMITED` (70) |

Clients now receive the reason and `retry_after_ms` and back off as designed. The failure rate for slow_weak fell by
~8 percentage points, but E7 and E7b were measured in different sessions (and we found the machine's speed drifted
between sessions, §6.1), so we treat that number as indicative only. The clear, session-independent result is the
mechanism: rejected clients now receive `BUSY` instead of a reset. It cannot rescue a lab that a per-IP policy rejects
by design.

**Analysis.** Without read/login timeouts and a pre-login per-IP cap, 2,900 connections that send one byte every
5 s occupy almost all of the 3,000 connection slots (and 2,900 threads), and a quarter of the students are locked out.
With our defaults, each slow connection is cut after ≤ 15–20 s (1,500 read timeouts) and capped per address, and no
student is affected. The last row is the NAT lesson: a "reasonable-looking" limit of 20 connections / 5 logins per
second per IP rejects **83 %** of a lab that shares one public address. That is more damage than the attack did.
Per-IP limits must therefore stay loose, and strictness belongs to per-session limits after login.

### 6.8 E8 / LAB Nagle / LAB E8: Nagle, socket buffers, congestion control (items 5, 6, 7)

Windows loopback, 200 students, SAVE every 0.5 s (all 20 runs interleaved in one session on 2026-12-02):

| NODELAY | header and body sent | SAVE p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|---|
| on | one write | 18.7 ± 0.2 | 29.2 ± 1.9 | 38.6 ± 8.1 |
| on | two writes | 20.2 ± 0.1 | 35.0 ± 0.6 | 41.8 ± 2.7 |
| off | one write | 18.8 ± 0.1 | 29.0 ± 1.3 | 37.7 ± 4.0 |
| off | two writes | 20.1 ± 0.1 | 34.7 ± 0.3 | 41.3 ± 0.8 |

Linux lab, real link (campus, RTT 4 ms), 50 students, SAVE every 0.5 s, `durability=unsafe`:

| NODELAY (client and server) | header and body sent | SAVE p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|---|
| on | one write | 8.41 ± 0.43 | 10.7 | 12.3 ± 0.5 |
| on | two writes | 8.56 ± 0.47 | 10.9 | 12.4 ± 0.5 |
| off | one write | 8.73 ± 0.40 | 11.0 | 12.5 ± 0.3 |
| **off** | **two writes** | **55.76 ± 0.17** | **60.1** | **62.3 ± 0.3** |

Packet trace (`results/LAB_NAGLE/raw/nodelay-0_split_writes-1/rep*/nagle.pcap`): after the 4-byte header, the client's
kernel holds the body back (Nagle: unacknowledged data is in flight) until the server's ACK arrives. That ACK came after
**~2 ms** when the server ACKed immediately (Linux quick-ACK mode, e.g. on a connection's first requests), and after
**~43–48 ms** when it delayed the ACK (the 40 ms delayed-ACK timer), so the body left 4.4 ms or ~46 ms after the header.
This is the +47 ms seen in the median.

Linux lab, 1 MB question paper (`--paper-kb 1024`) downloaded by 5 mobile (2 Mbit/s, RTT ≈ 120 ms, 2 % loss) and 5
broadband (10 Mbit/s, RTT 30 ms, 0.1 % loss) students:

| congestion control | server SO_SNDBUF | mobile p50 (s) | mobile p95 (s) | broadband p50 (s) |
|---|---|---|---|---|
| cubic | 16 KB | 8.56 ± 1.76 | 13.8 ± 3.3 | 1.074 ± 0.015 |
| cubic | 64 KB | 7.52 ± 1.76 | 10.8 ± 1.4 | 0.964 ± 0.012 |
| cubic | auto | 8.60 ± 2.65 | 10.9 ± 2.1 | 0.954 ± 0.013 |
| reno | 16 KB | 10.96 ± 1.39 | 14.2 ± 2.8 | 1.067 ± 0.024 |
| reno | 64 KB | 8.58 ± 1.36 | 13.6 ± 3.2 | 0.960 ± 0.017 |
| reno | auto | 9.81 ± 1.82 | 14.4 ± 3.8 | 0.956 ± 0.015 |

**Analysis.**
* **Nagle (item 5).** On a real Linux link, the write-write-read pattern with Nagle **on** costs **+47 ms per request**
  (8.4 → 55.8 ms median), exactly one delayed-ACK period, and the packet trace shows the body waiting for the ACK of the
  header. TCP_NODELAY removes it completely, and so does sending each message in **one** `send()` (our protocol does
  both). **On Windows loopback, Nagle has no measurable effect**: with all four configurations measured in the same
  session, NODELAY off and on differ by ≤ 0.1 ms on the median and the intervals overlap everywhere. Loopback has no real
  RTT and Windows acknowledges loopback data almost at once, so the header's ACK arrives before the body would have to
  wait. Splitting the message costs ~1.5 ms whether NODELAY is on or off (one extra system call and segment). An earlier
  comparison that showed +9.6 ms and a p99 of 123 ms for "off, two writes" mixed rows from two sessions; it was a session
  effect, not Nagle, and is kept in `results/_discarded/`. Nagle therefore has to be studied on a real link (the lab).
* **Measurement lesson:** our first Nagle runs showed no effect anywhere. The trace showed header and body leaving
  0.05 ms apart even with "NODELAY off", because **Python's asyncio enables TCP_NODELAY on every connection by default**,
  and our load generator never switched it off. After setting the option explicitly both ways, all "NODELAY off"
  configurations (E3, E8, lab) were measured again; the old runs are kept in `results/_discarded/`.
* **Buffers / flow control (item 6).** On broadband, a 16 KB send buffer is measurably slower (1.074 vs 0.954 s): Linux
  doubles `SO_SNDBUF` to ~32 KB, and 32 KB / 30 ms ≈ 1.1 MB/s caps throughput just below the 10 Mbit/s link
  (1.25 MB/s). On mobile, the ideal transfer time is 1 MB / 2 Mbit/s ≈ 4.2 s. The measured 7.5–11 s is dominated by
  **loss recovery and queueing**. `ss -ti` on the server during the download shows mobile connections with rtt ≈ 240 ms
  (twice the 120 ms base RTT: packets queue in front of the 2 Mbit/s link), rto 460–480 ms, cwnd 16–21 segments and
  tens of retransmissions per connection. CIs are wide because loss events are random. Buffer size matters less there because cwnd, not the
  receive window, is the limit.
* **Congestion control (item 7).** On the lossy mobile path, **cubic** finished faster than **reno** in all three buffer
  settings (p50 7.5–8.6 s vs 8.6–11.0 s), as expected: cubic regrows its window faster after each loss. The confidence
  intervals overlap, so with 5 repetitions this is a trend, not a proven difference. On broadband the two are identical.
* **Practical consequence:** keep the question paper small (our default paper is ~2 KB), so it is not a 1 MB download
  per student. At 2,000 students × 1 MB the campus uplink would carry 2 GB at the exam start.

## 7. Analytical capacity model vs measurements
The full generated comparison is in `results/analysis/capacity_model.md`. Summary:

**7.1 Queue sizing.** λ = N/T: 33/s (60 s), 200/s (10 s), 2,000/s (1 s burst). SYN-queue occupancy = λ × RTT ≤ 8 entries
(campus) or 240 (mobile, worst burst), far below `tcp_max_syn_backlog` = 4096. *Measured:* no SYN-queue drops for
legitimate bursts. Accept queue: in a burst the queue must hold (λ − μ_accept) × T. With backlog 128 it overflowed ~6,500
times (each overflow is one retried SYN), and with 4096 ≥ N it never overflowed. **Backlog = somaxconn = 4096.**

**7.2 Little's Law** (predicted L = λW from client logs, measured L = mean of the server's in-flight counter):

| window | λ (req/s) | W (ms) | predicted L | measured L |
|---|---|---|---|---|
| E1 threads, 1,000 students, steady state | 262 | 13.4 | 3.5 | 2.7 |
| E1 threads, 2,000 students, steady state | 523 | 20.8 | 10.9 | 7.0 |
| E1 asyncio, 2,000 students, steady state | 522 | 21.6 | 11.2 | 9.0 |
| E3 spike, group commit | 685 | 333 | 226.9 | 163.0 |
| E3 spike, per-save | 241 | 3,178 | 757 | 620 |

The prediction is consistently a little higher. W is measured at the client and includes time *outside* the server
(network, accept and receive queues, client scheduling), while the server only counts a request once it has read it. For
the real exam (2,000 students, SAVE every 30 s + heartbeat every 20 s) λ ≈ 167 req/s; with W ≈ 20 ms, L ≈ 3 requests,
two orders of magnitude below `max_inflight` = 1,000.

**7.3 M/M/1.** Service time S ≈ one commit ≈ 16 ms (median SAVE at 100 students) → μ ≈ 63/s. M/M/1 predicts W = S/(1−ρ):
26 ms at 100 students, but **ρ > 1 (unstable, W → ∞) from 500 students on**. The measured latency stays almost flat
(16.5 ms at 500 students) because group commit raises the effective service rate with the load. Measured writes per
commit grow from 1.3 (100 students) to 9.3 (2,000). The writer is a *bulk-service* queue (M/M^[b]/1); M/M/1 holds only
for per-save flushing, and E3 per-save confirms it (writes pile up, 16–17 s to clear the spike). The model also ignores
CPU/GIL contention, which is what actually limits both servers at 2,000 students (E1).

**7.4 TIME_WAIT.** N_TW = rate × T_TW: 392/s × 40 s = 15,692 predicted vs **14,893** measured on the client (capped by the
16,384-port range minus ports in use), limit ≈ 16,384 / 120 s = **137 conn/s** per client IP on Windows; Linux ≈ 28,232 / 60
s = **471 conn/s**. Measured TIME_WAIT duration ≈ 120 s (Windows) and ≈ 60 s (Linux, independent of `tcp_fin_timeout`).

**7.5 SYN loss.** With loss probability p per handshake attempt and Linux retransmissions at 1, 3, 7, 15, 31, 63 s:
E[extra delay] = Σ p^k(1−p)(2^k−1) s, and P(fail) = p^7. Mobile (2 % each way → p ≈ 4 %): E ≈ 43 ms, but 4 % of mobile
logins wait ≥ 1 s. *Measured* in LAB E6: mobile login p95 is several hundred ms higher than campus (handshake + loss).
Under SYN flood without cookies, 482/500 setups took ≥ 0.9 s and the setup p99 was 19.6 s: setups were still waiting
for later SYN retransmissions (7 s, 15 s, …) when the client's 20 s connect timeout cut them off and retried (§8).

**7.6 Dead peer.** Keep-alive worst case = idle + interval × probes (lab: 10 + 3 × 5 = 25 s, measured 26.1 s; ours:
60 + 5 × 10 = 110 s; Linux default 7,875 s). Heartbeat + idle timeout I: ≤ I (30 s: measured 30.7 s; 75 s: measured max 74.9 s).

## 8. Security hardening and side effects

**SYN flood (isolated lab only).** hping3 in the attacker container sent ~20,000 spoofed SYNs/s at the server
(`tcp_max_syn_backlog` 256) while 500 campus students logged in. The spoofed sources were unused addresses inside the
lab subnet. Our first attempt used random internet addresses, but the isolated network has no route back, so those
SYNs never even reached the SYN queue.

| case | students who could not log in | login p95 (ms) | setup p99 (ms) | setups ≥ 0.9 s | SyncookiesSent | ListenDrops |
|---|---|---|---|---|---|---|
| no flood (cookies on) | 0 % | 20.3 ± 4.0 | 3.4 | 0 | 0 | 0 |
| flood, **SYN cookies off** | 0 % (after retries) | **39,745 ± 21** | **19,591** | **482 / 500** | 0 | 405,452 |
| flood, **SYN cookies on** | 0 % | **26.7 ± 44.3** | 3.0 | 0 | 444,001 | 35 |

* Without cookies, the SYN queue stayed at its limit (193 SYN_RECV entries = ¾ of `tcp_max_syn_backlog` 256, where
  Linux starts dropping SYNs from unknown peers); the kernel dropped ~405,000 SYNs, legitimate ones included. Students only got in through SYN retransmissions at 1, 3, 7, 15 s… (p95 ≈ 40 s): unusable for an exam.
* With cookies, the queue was full too (1,025–1,040 SYN_RECV = the listen backlog), but every SYN beyond it was answered
  with a cookie: ~444,000 SYN-ACKs **without storing state**, and logins were as fast as without the flood.
  Side effects: cookie connections lose some TCP options (on older kernels window scaling/SACK), and cookies are only
  used while the queue is full. **Recommendation: `tcp_syncookies = 1` (the Linux default).**
* **Observation:** in our first comparison (cookies off) legitimate students were *not* hurt. When the SYN queue is
  ¾ full, Linux still accepts SYNs from **"proven" peers**, i.e. addresses it remembers from earlier connections
  (TCP metrics cache). Behind a NAT, one student's successful connection "proves" the whole lab. We report the main
  table with the cache disabled (`tcp_no_metrics_save = 1`), which corresponds to students the server has never seen.

**Slow clients (E7).** Read timeout 15 s per frame, login timeout 20 s, ≤ 500 unauthenticated connections per address,
3,000 connections in total: 0 % of students affected by 2,900 slow connections (26 % without these defences).

**Graceful rejection: the RST we did not expect.** In E7 most rejected clients saw `ConnectionAbortedError`, not our
`BUSY` reply. The server wrote BUSY and closed the socket while the client's LOGIN was still unread in the receive
buffer. **Closing a TCP socket with unread data sends a RST instead of a FIN** (RFC 1122 §4.2.2.13), and the RST made the
client discard our reply. We changed the rejection to a *lingering close*: send BUSY, `shutdown(SHUT_WR)`, drain the
client's bytes for ≤ 0.5 s, then close (in a separate thread, so the accept loop never waits). E7b above re-measures it.

**What we traded away / limits.** Per-IP limits are deliberately loose (500 pre-login connections per address), so a
distributed attack from many addresses would still get through stage 1. We do not claim DoS immunity: SYN cookies
protect the SYN queue but not the CPU, and an application-level flood of valid logins is only limited by rate limits and
`max_inflight`. Production systems would add upstream filtering, a reverse proxy, or more servers.

## 9. Trade-offs and recommended configuration

| setting | recommended value | trade-off (measured) |
|---|---|---|
| concurrency model | **asyncio**, with password hashing in a thread pool | half the SAVE tail of threads at 2,000 students and 3 instead of 2,003 threads; needs CPU work moved off the loop (E1, E1b); uses more memory on Windows (186 vs 101 MB) |
| durability | **WAL + synchronous=FULL + group commit** | +110–130 ms median in the spike vs no fsync; per-save misses the 10 s deadline target (16–17 s) |
| connection model | **one persistent connection, client closes first** | 25× lower latency than per-request; no port exhaustion; TIME_WAIT spread over clients |
| listen backlog / somaxconn | **4096 / 4096** | 0 overflows for a 2,000-login burst (vs ~6,500 with 128); costs only kernel memory |
| SYN cookies | **on** | logins unaffected by a 20k SYN/s flood; some TCP options lost under attack only |
| timeouts | heartbeat 20 s, idle 75 s, read 15 s/frame, login 20 s, keep-alive 60 + 5 × 10 s | a mobile student survives 30–40 s stalls; dead clients freed in ≤ 75 s; slow clients cut in ≤ 15–20 s |
| limits | pre-login per IP: 500 conns, 200 logins/s (burst 1000); per session: 10 req/s; global 3,000 conns, 1,000 in flight | NAT labs unaffected (naive per-IP limit: 83 % locked out); BUSY + retry_after under overload |
| retries | exponential backoff with full jitter, base 0.25 s, cap 8 s | crash recovery: 95 % of 1,000 students back within ~2–2.4 s, no thundering herd |
| TCP_NODELAY | on (and always one `send()` per message) | no effect when messages are single writes (and none at all on Windows loopback); protects against write-write-read, +47 ms per request on a real 4 ms link (lab) |
| exam start | open the exam over ≥ 10–60 s (staggered "start" button per room) | 2,000-at-once burst: p95 2.6–7 s; over 10 s: < 0.6 s |

**Per stakeholder.** *Students:* answers are never lost (0 in 351 runs), logins < 0.1 s for a staggered start, mobile
students tolerated by long idle timeouts and retries. *Exam cell:* server-side timer survives crashes (0 timer
jumps); all submissions in a 5 s spike acknowledged within 5.5 s. *IT security:* SYN cookies, read/login timeouts and
per-IP pre-login caps defeat SYN floods and slow clients in our tests, without punishing NAT. *Network admins:*
2,000 persistent connections with ~20 B/s heartbeats each; keep the paper small (a 1 MB paper per student = 2 GB at
start). *Management:* one laptop-class machine handled 2,000 students at 6× the real save rate at 70–110 % of one core.
*Helpdesk:* every failure has an explicit code (BUSY with retry_after, TIME_UP, ALREADY_SUBMITTED…), and per-second
metrics CSVs show what happened.

## 10. Ethics, limitations and lessons learned
**Ethics.** All attack-style traffic (SYN flood, slow clients) targeted only our own server, either on loopback or
inside the Docker network with no external route (verified). The attack scripts refuse other targets (`slow_attacker.py`
accepts only 127.0.0.0/8 and 10.77.0.0/24; the hping3 command only runs when `LAB_ISOLATED=1`, which is set in the lab
image). Simulated students have generated accounts; no personal data is used. Undertaking: `docs/STATEMENTS.md`.

**Limitations.** One machine for clients and server; Docker Desktop's VM shares the laptop CPU, and its virtual disk made
fsync ~10× slower than the host SSD (so network-focused lab runs used `durability=unsafe`); group links share bandwidth;
app-level delay on Windows ignores loss; the laptop went to sleep during the long run (the affected run was redone);
5 repetitions give wide CIs for loss-dominated results (mobile downloads); BBR was not available; no real NAT box,
Wi-Fi or campus router was involved.

**Lessons learned.**
1. Durability is cheap if it is batched: group commit made the deadline target reachable.
2. asyncio is not automatically faster. One CPU-heavy call on the loop (password hashing) dominated its login latency.
3. Small OS details matter: the Windows 15.6 ms timer tick, RST on close with unread data, "proven peers" during SYN
   floods, Windows refusing rather than dropping on accept-queue overflow, and a WSL VM clock that runs 5 h behind after sleep.
4. Measure before believing: two of our own measurement scripts had bugs (E5 recovery timing, a text-vs-number lookup),
   which we only found because the numbers looked implausible.

## 11. References and declaration
1. RFC 9293 – Transmission Control Protocol (TCP). 2. RFC 1122 – Requirements for Internet Hosts (keep-alive §4.2.3.6,
delayed ACK §4.2.3.2, RST on close §4.2.2.13). 3. RFC 6298 – Computing TCP's Retransmission Timer. 4. RFC 5681 – TCP
Congestion Control. 5. RFC 9438 – CUBIC for Fast and Long-Distance Networks. 6. RFC 4987 – TCP SYN Flooding Attacks and
Common Mitigations. 7. RFC 896 – Congestion Control in IP/TCP Internetworks (Nagle). 8. Linux kernel documentation:
`ip-sysctl.rst` (somaxconn, tcp_max_syn_backlog, tcp_syncookies, tcp_fin_timeout, keep-alive). 9. SQLite documentation: Write-Ahead
Logging; PRAGMA synchronous. 10. Python documentation: `socket`, `asyncio`, `sqlite3`, `hashlib`. 11. J. Little, "A Proof
for the Queuing Formula L = λW", Operations Research, 1961. 12. R. Jain, D. Chiu, W. Hawe, "A Quantitative Measure of Fairness
and Discrimination", DEC-TR-301, 1984. 13. M. Brooker, "Exponential Backoff and Jitter", AWS Architecture Blog, 2015.

**Tools and AI assistance.** Python 3.12, SQLite, matplotlib, psutil, Docker Desktop (WSL2), iproute2/tc netem, tcpdump,
hping3, ss, nstat. An AI assistant (Claude, Anthropic) was used to draft code, tests, experiment scripts and parts of this
text. All of it was run, tested and checked by us; every number comes from our own measurements in `results/`.
