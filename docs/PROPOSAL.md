# D1 – Proposal: Scalable, Hardened Online-Exam Server over TCP

**Course:** Computer Networks · **Assignment 3** · **Group:** Ali Abbas (SP25-BSE-014), Hamza Shahzad (SP25-BSE-047), Muhammad Qais Shah (SP25-BSE-095)

## 1. Problem analysis
2,000 students take a timed exam at the same time. They connect from campus labs (many behind one NAT
address), hostels/homes (broadband) and mobile data (high delay, 2 % loss). Five situations stress the
transport layer in different ways:

| Situation | Transport-layer stress | Main risk |
|---|---|---|
| start-of-exam burst (2,000 logins in ≤ 60 s) | SYN queue / accept queue overflow → SYN retransmissions (1 s, 3 s, 7 s) | slow or failed logins |
| steady state (auto-save every 30 s + heartbeat) | 2,000 long-lived connections; small request/response messages (Nagle/delayed ACK) | memory/threads per connection |
| disconnects / reconnects | half-open connections; unknown fate of in-flight saves | **lost or duplicated answers** |
| deadline spike (2,000 submits in 5 s) | burst of writes that must each be durable (fsync) | tail latency, missed deadline |
| hostile / accidental overload | SYN flood, slow clients holding sockets, retry storms | denial of service, collateral damage to NAT users |

## 2. Stakeholder–requirement matrix

| Stakeholder | Requirement (measurable) | Conflicts with | Our resolution / priority |
|---|---|---|---|
| Students | login p95 < 2 s; never lose an ACKed answer; survive flaky links | IT security (strict limits / timeouts) | **P1.** Resume + idempotent saves; heartbeat-based idle timeout of 75 s (tolerates 30–40 s stalls) |
| Invigilators / exam cell | server-authoritative timer; reliable final submission; zero lost answers | latency (fsync on every save) | **P1.** ACK only after commit; group commit to keep latency low; timer stored in the DB |
| IT security | resist SYN floods, slow clients, abuse | students behind NAT | **P2.** SYN cookies; read/login timeouts; per-IP limits only *before* login and generous (500 conns, 200 logins/s); strict per-*session* limits after login |
| Network administrators | do not saturate the uplink; fair sharing | bigger buffers / more connections | **P3.** Persistent connections (no handshake storms); small messages; default buffer auto-tuning |
| University management | modest hardware | over-provisioning | **P3.** Single commodity machine; measure CPU/memory at 2,000 clients |
| Helpdesk | predictable behaviour, clear errors | complex tuning | **P3.** Explicit error codes (BUSY + retry_after, TIME_UP…); metrics CSV every second |

Priority order when goals conflict: **correctness (no lost answers) > availability for legitimate students >
security hardening > performance > cost.** For example, we accept extra fsync latency to get durability, and we
accept a weaker per-IP defence so that NAT-ed labs are not blocked.

## 3. Requirements
**Functional:** F1 protocol (LOGIN, GET_PAPER, SAVE{seq, question_id}, HEARTBEAT, SUBMIT, RESUME; ACK with seq and
remaining time) · F2 length-prefixed framing with partial reads/writes · F3 tokens + resume · F4 idempotent SAVE/SUBMIT ·
F5 durable ACK (SQLite WAL) · F6 thread-per-connection + asyncio · F7 idle/read/login timeouts, keep-alive, heartbeat ·
F8 connection/in-flight caps, graceful BUSY, NAT-aware limits · F9 metrics CSV · F10 load generator.

**Non-functional targets:** login p95 < 2 s (2,000 in 60 s) · connection failures < 0.5 % after retries ·
SAVE p99 < 1 s · 2,000 submits in 5 s all ACKed within 10 s · **0** lost ACKed answers including a crash ·
Jain ≥ 0.9 within a path group · CPU/memory/FDs documented at 2,000 clients.

## 4. Architecture

```
 clients (client.py / loadgen) --TCP, 1 persistent conn each-->  server_threaded.py (V1)  or  server_async.py (V3)
                                                                         |   protocol.py (4-byte length + JSON)
                                                                         v
                                                         service.py  (shared protocol logic)
                                                limits.py | session.py | metrics.py
                                                                         v
                                              store.py: ONE writer thread, group commit
                                                                         v
                                                        SQLite (WAL, synchronous=FULL)
```

## 5. Application protocol (summary; full spec in `docs/PROTOCOL.md`)
Frame = 4-byte big-endian length + UTF-8 JSON. SAVE carries a per-student increasing `seq`; for each
(student, question) the server keeps the highest seq. Retries reuse the seq, so a duplicate is ACKed with
`duplicate: true` and stored only once. RESUME returns `{question: seq}` of everything durably stored. Every
reply carries `remaining_ms` from the server clock. Errors carry codes and, when retryable, `retry_after_ms`.
The client retries with exponential backoff and full jitter.

## 6. Experimental plan
E1 concurrency 100→2,000 (V1 vs V3) · E2 login burst × backlog/somaxconn · E3 deadline spike × NODELAY × flush
policy · E4 persistent vs per-request, TIME_WAIT · E5 5 % disconnects + server crash/restart · E6 campus/broadband/mobile
(tc netem) + dead-peer detection · E7 slow clients, NAT side effects, SYN flood ± SYN cookies (isolated Docker network) ·
E8 NODELAY, socket buffers, reno vs cubic. ≥ 5 seeds per configuration, mean ± 95 % CI; raw CSV, ss/nstat output and pcaps kept.

## 7. Risks and limitations

| Risk | Mitigation |
|---|---|
| one laptop cannot generate 2,000 clients and serve them without interference | asyncio load generator in several processes; record the load generator's CPU; document the limitation |
| Windows lacks `somaxconn`, `nstat`, `tc netem` | Linux kernel experiments in Docker (WSL2 kernel) on an `internal` network |
| attack tests leaking onto a real network | Docker network has no external route (verified); attack scripts check `LAB_ISOLATED` and the target subnet |
| fsync is slow on a laptop SSD / Windows | group commit; measure the cost (E3) instead of hiding it |
| emulation ≠ real exam day | state the differences explicitly in the report |

## 8. Work split
| Member | Owns (code) | Owns (experiments / report) |
|---|---|---|
| Ali Abbas | `protocol.py` (framing), `server_threaded.py` (V1), `server_common.py`, `client.py`, protocol tests | E2 login burst / backlog, E4 TIME_WAIT, E8 Nagle; report §2 background |
| Hamza Shahzad | `server_async.py` (V3), `service.py`, `session.py`, `store.py` (durability, group commit, recovery), store and crash tests | E1 concurrency, E3 deadline spike, E5 failures and recovery; report §3–4 design and implementation |
| Muhammad Qais Shah | `limits.py`, `metrics.py`, `loadgen/`, `labnet/` (Docker + tc netem), plotting scripts | E6 heterogeneous clients, E7 security, analytical capacity model; report §7–8 |

All three members review the report, the trade-off discussion and the recommendation together, and each
member prepares to explain their own modules and experiments in the viva.
