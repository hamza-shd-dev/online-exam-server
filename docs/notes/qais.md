# Qais – notes (13 Dec 2026)

## 1. My laptop (second machine)

| Item | Value |
|---|---|
| Model | HP EliteBook 840 G7 Notebook PC |
| CPU | Intel Core i5-10310U @ 1.70 GHz (4 cores / 8 threads) |
| RAM | 7.8 GB |
| OS | Windows 11 Pro (10.0.26300) |
| Python | 3.12.5 (standard library only) |

## 2. Unit tests

`python -m unittest discover -s tests` → **all OK** on my laptop (including the crash-recovery test:
400 ACKed answers before the kill, 0 lost, for both `server_async.py` and `server_threaded.py`).

## 3. 500-student load test

Server (async) and load generator both ran on this same laptop, over loopback.

```powershell
python server_async.py --new-exam 1
python loadgen/loadgen.py --students 500 --arrival-window 10 --save-interval 5 --submit-after 40 --disconnect-frac 0.05 --verify-db data/exam.db --out results/second_machine
```

Raw output is in `results/second_machine/` (`summary.json`, `verify.json`, CSV files).

### Results

| Metric | Result |
|---|---|
| Students logged in / submitted | 500 / 500 (0 failed) |
| Login failure rate | 0.0 |
| Login latency p50 / p95 / p99 | 20.2 ms / 557.5 ms / 1061.3 ms |
| SAVE ok / failed | 3748 / 0 |
| SAVE latency p50 / p95 / p99 / max | 16.3 / 26.1 / 47.0 / 80.8 ms |
| SUBMIT ok / failed | 500 / 0 |
| SUBMIT latency p50 / p95 / p99 | 16.6 / 33.8 / 58.4 ms |
| Connect attempts / failures | 535 / 0 |
| Connection setup p50 / p99 | 2.3 ms / 1018 ms (21 connects over 900 ms) |
| Disconnects → reconnects / resumes | 35 / 35 |
| BUSY / rate-limited / timeouts / duplicates | 0 / 0 / 0 / 0 |
| Fairness (Jain index, saves) | 0.984 overall (0.986 broadband, 0.983 campus, 0.982 mobile) |
| **Lost answers** (checked against DB) | **0** of 3191 ACKed answers |
| Wrong content / duplicate rows / lost submissions | 0 / 0 / 0 |

### What it shows

- No answer was lost or duplicated: every ACKed answer was found in the database with the right content.
- All 35 dropped clients resumed successfully (5% disconnect fraction), and no timer problems occurred.
- Most latencies stay low (p95 SAVE about 26 ms). The long tail on login and connect setup
  (p99 about 1 s, 21 connects over 900 ms) matches a 1-second delay on some connections. I did not
  investigate the cause (SYN retransmit/backlog during the 10 s arrival burst is my guess, not verified).
- Limits: this was one machine running both server and clients over loopback, so there is no real
  network latency, and the load generator competes with the server for the same CPU.

---

# Day 2 notes (14 Dec 2026): limits.py and loadgen

Read: `limits.py`, `client.py` (retry engine), `loadgen/loadgen.py`.

## 1. Why per-IP limits must be loose (NAT)

Many students in one lab sit behind a single NAT, so the server sees one public IP for all of them.
A strict rule like "5 connections per IP" would block almost the whole lab at the start of the exam.
So before login (when the server only knows the IP) the limits are generous: up to 500 not-yet-logged-in
connections per IP and 200 logins/s per IP (burst 1000). That still stops one machine opening 50,000 sockets.
After login the server knows the student, so the strict limit is per session token (10 requests/s, burst 30).
A normal client sends about 1 request every 10-30 s, so only a buggy client hits it, and it only hurts that one
student, not the lab. (Experiment E7 `nat_strict` shows what happens with a strict per-IP rule.)
Limit: this is not DoS immunity. A botnet with many IPs still gets through stage 1.

## 2. How the token bucket works (`TokenBucket` in limits.py)

- The bucket holds at most `burst` tokens and starts full. It refills at `rate` tokens per second.
- Each request calls `try_take()`. It first adds the tokens earned since the last call
  (`min(burst, tokens + elapsed * rate)`), then takes 1 token if at least 1 is there. No token means the request is rejected.
- So short bursts are allowed (up to `burst` requests at once), but the long-term average cannot go above `rate`.
- `wait_time_ms()` says how long until 1 token is available. That number goes to the client as `retry_after_ms`.
- `KeyedRateLimiter` keeps one bucket per key (an IP, or a student session) so one client cannot use up another's tokens.

## 3. Backoff with jitter (`client.py` `_sleep_backoff`)

After a failure or a BUSY reply the client waits `random(0, min(max_backoff, base * 2^attempt))`
(base 0.25 s, cap 8 s, up to 8 retries). The wait grows exponentially so a struggling server gets breathing room.
The randomness (full jitter) is the important part: if 2,000 clients lost their connection at the same moment and all
retried at exactly 1 s, 2 s, 4 s, they would hit the server in synchronized waves (a reconnection storm).
Random sleeps spread them out. If the server sent `retry_after_ms`, the client waits at least that long.
Retries are safe because SAVE is idempotent: the same seq is stored at most once.
In loadgen, `--storm-at N` makes all students drop at second N to test exactly this.

## 4. Little's Law

L = lambda * W: the average number of requests inside the system (L) equals the arrival rate (lambda)
times the average time each one spends there (W). Report section 7.2 uses it to size `max_inflight`.
For the real exam: 2,000 students, SAVE every 30 s plus heartbeat every 20 s gives lambda of about 167 req/s.
With W of about 20 ms, L = 167 * 0.02, about 3 requests at once. `max_inflight` is 1,000, so it is far from full.
The measured L in the report is a bit lower than predicted because W is measured at the client and includes
network and queue time outside the server.

## 5. SYN cookies

A TCP connection starts with SYN, SYN-ACK, ACK. Normally the server keeps state for every half-open connection in
the SYN queue. In a SYN flood (spoofed SYNs) this queue fills up and real clients' SYNs are dropped. They retransmit
after 1 s, then 3 s, which shows up as slow connection setup. With SYN cookies the server encodes the connection
info in the SYN-ACK sequence number and keeps no state until the client's ACK comes back. So the queue cannot be
filled by fake SYNs. Report section 7: with cookies off, 482 of 500 setups took 0.9 s or more and login p95 was about
39.7 s; with cookies on, login p95 was about 27 ms. Cost: some TCP options (such as window scaling) may be lost
under attack only. Recommendation: `tcp_syncookies = 1` (the Linux default).
This also explains the 1-second connect setups in my own load test (21 of 535 took over 900 ms), which look like one
SYN retransmit. That is my guess and I did not verify it.
