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
