# Experiment guide (E1–E8 and the 8 transport-layer items)

This guide covers how to run each experiment and what TCP theory predicts. The **measured** numbers are
not in this file. They come only from the scripts, are collected in `results/RESULTS.md`, and are
discussed in `docs/REPORT.md`. *Expected* = theory before measuring; *Observed* = see the report section named.

## Where things run

| Part | Where | Why |
|---|---|---|
| E1, E3, E5, E8 (Nagle) | Windows host, loopback | real server code paths; no kernel tuning needed |
| E2, E4 | host (Windows) **and** lab (Linux) | Windows shows its own SYN/TIME_WAIT behaviour; `somaxconn`, `nstat` and `tcp_fin_timeout` are Linux-only |
| E6 | host (app-level delay) **and** lab (`tc netem`: delay, jitter, loss, rate) | real loss/bandwidth needs netem |
| E7 slow clients, NAT | host loopback, attacker on its own address 127.0.0.66 | own server, own machine |
| E7 SYN flood | **lab only** (`internal: true` Docker network, verified to have no internet access) | raw spoofed SYNs must never leave the lab |
| E8 buffers / congestion control | lab only | needs real RTT and loss |

Common method: a fresh server and database for every run; ≥ 5 repetitions with different seeds (`--reps`);
mean ± 95 % CI (Student-t, `loadgen/stats.py`); raw CSV kept for every run.
Client behaviour model: arrivals uniform / burst / Poisson; SAVE every *s* seconds with ±20 % jitter and a
random phase; heartbeat every 20 s (10 s in accelerated runs); answer size 200 bytes; final SAVE + SUBMIT
spread uniformly over the last 5 s; disconnect probability and offline time are configurable.

**How emulation differs from a real exam day:** all clients share one machine or one Docker host, so
client CPU competes with the server; loopback/bridge links have no real router queues; app-level delay does
not affect TCP ACK timing; real students are slower (fewer saves) but sit behind real NAT boxes, Wi-Fi
retries and middleboxes with their own timeouts; the database disk is a laptop SSD.

---

## E1: Concurrency model comparison
* **Objective:** how V1 (thread per connection) and V3 (asyncio) scale from 100 to 2,000 students; where each degrades.
* **Setup / command:** `python experiments/e1_concurrency.py --reps 5`
* **Variables:** model ∈ {threaded, async}; clients ∈ {100, 500, 1000, 2000}. SAVE every 5 s (6× the real rate, to put load on the server).
* **Metrics:** LOGIN/SAVE/SUBMIT p50/p95/p99, failures, server CPU %, peak RSS, threads, handles, Jain index, lost answers.
* **Expected:** threads cost a stack + kernel object each, so memory and context switches grow with N; the GIL serialises Python code in both models. asyncio has one thread, cheap idle connections and no lock contention, but any blocking call stalls everyone. At this request rate both should stay far below saturation (the disk-commit thread is the shared bottleneck).
* **Interpretation:** compare the slopes of the latency and memory curves; the "failure point" is where p99 or failures jump.

## E2: Start-of-exam burst (items 1 & 2)
* **Command:** `python experiments/e2_burst.py` (Windows) and `python labnet/lab.py e2` (Linux kernel counters).
* **Variables:** arrival ∈ {burst, 10 s, 60 s}; listen backlog ∈ {16, 128, 1024}; Linux: somaxconn ∈ {128, 4096}.
* **Metrics:** login latency, TCP setup-time CDF, setups ≥ 0.9 s (a SYN was retransmitted), connect failures; Linux: `ListenOverflows`, `ListenDrops`, `TCPReqQFullDrop`, client `TCPSynRetrans`; pcap of SYNs (`syn.pcap`, open in Wireshark).
* **Expected:** when the accept queue is full, Linux drops the final ACK / ignores the SYN. The client retransmits its SYN after 1 s, 3 s, 7 s… (RFC 6298 initial RTO 1 s with doubling), so the setup-time CDF shows steps at those values. A larger backlog removes the overflows; the effective backlog = min(backlog, somaxconn).

## E3: Deadline spike
* **Command:** `python experiments/e3_deadline.py`
* **Variables:** durability ∈ {per-save, group, unsafe}; TCP_NODELAY ∈ {on, off} on both ends.
* **Metrics:** SUBMIT p50/p95/p99/max, time until every submission was ACKed (target ≤ 10 s), Jain index of submit latency, number of commits, lost submissions (must be 0).
* **Expected:** per-save needs one fsync per request, so 4,000 fsyncs queue behind one writer. Group commit merges them, needing far fewer commits and giving lower tail latency. `unsafe` shows the floor (the cost of durability). With single-write messages, NODELAY should matter little (see E8).

## E4: TIME_WAIT and port exhaustion (items 3 & 8)
* **Command:** `python experiments/e4_timewait.py --reps 3` and `python labnet/lab.py e4`.
* **Variables:** persistent / per-request (client closes) / per-request (server closes); Linux: tcp_fin_timeout ∈ {60, 10}.
* **Metrics:** TIME_WAIT on each side over time (`tcp_states.csv`, sampled from netstat/ss every second), connect failures, latency, TIME_WAIT lifetime.
* **Expected:** the side that sends the first FIN gets TIME_WAIT for 2·MSL (Linux 60 s, Windows 120 s). The count ≈ rate × duration, and the per-client-IP connection rate is limited by ports / duration. `tcp_fin_timeout` changes FIN_WAIT_2, not TIME_WAIT.

## E5: Failures and recovery
* **Command:** `python experiments/e5_failures.py`
* **Variables:** model; fixed: 5 % of students disconnect 1–3 times; hard kill of the server at t = 30 s, restart 3 s later.
* **Metrics:** lost / wrong / duplicate answers and lost submissions (all must be 0), timer jumps, reconnects, recovery time (50/95/100 % of students back).
* **Expected:** zero loss, because an ACK is only sent after commit. Recovery time is driven by the client backoff (full jitter, capped at 8 s) and by the restart time.

## E6: Heterogeneous clients (item 4, 6, 7)
* **Command:** `python experiments/e6_heterogeneous.py`, `python labnet/lab.py e6`, `python labnet/lab.py deadpeer`.
* **Variables:** idle timeout 30 / 75 s; lab: real netem profiles; dead peer: heartbeat (idle 30 s) vs keep-alive (10 + 5 × 3 s).
* **Metrics:** per-group SAVE/paper latency, Jain index per group, silent/dead peer detection time, `ss -ti` (rtt, cwnd, retrans) snapshots.
* **Expected:** latency is dominated by RTT for each group; fairness within a group should be ≥ 0.9; mobile loss triggers retransmissions and RTO backoff (seen in `ss -ti`); detection times should match the formulas in the capacity model.

## E7: Security hardening (isolated lab for SYN flood)
* **Command:** `python experiments/e7_security.py` and `python labnet/lab.py e7`.
* **Variables:** slow-client attack with defences off/on; strict per-IP limit for a NAT-ed lab; SYN flood (hping3, spoofed sources, 20k SYN/s, inside the lab only) with SYN cookies off/on and `tcp_max_syn_backlog` 256.
* **Metrics:** legitimate login failure rate and latency, connections held by the attacker, server read timeouts; `SyncookiesSent`, `ListenDrops`, `TCPReqQFullDrop`.
* **Expected:** without timeouts and per-IP pre-login caps, slow clients use up all connection slots. With them, the attacker is capped and cut off quickly. Strict per-IP limits hurt a whole NAT-ed lab. Without SYN cookies, legitimate SYNs are dropped when the SYN queue is full (1 s, 3 s retransmission delays or failures); with SYN cookies, the server answers without keeping state.

## E8: TCP tuning (items 5, 6, 7)
* **Command:** `python experiments/e8_tuning.py` and `python labnet/lab.py e8`.
* **Variables:** TCP_NODELAY × split header/body writes; lab: server SO_SNDBUF 16 KB / 64 KB / auto × congestion control reno / cubic (BBR is not available in this kernel).
* **Metrics:** SAVE latency; 1 MB paper download time per group; `ss -tin` evidence.
* **Expected:** Nagle + delayed ACK adds up to one delayed-ACK timeout per request **only** when a message is sent in two writes. A small send buffer caps throughput at sndbuf / RTT (16 KB / 120 ms ≈ 133 KB/s, below 2 Mbit/s = 250 KB/s). On a lossy path, reno backs off more than cubic.
