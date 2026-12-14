# Scalable Online-Exam Server (CN Assignment 3)

A TCP-based online exam server with its own length-prefixed application protocol, durable
SQLite (WAL) storage, session resume, idempotent saves, NAT-aware overload protection, and
two concurrency models (thread-per-connection and asyncio).

**Contents:** core server + two concurrency models + tests (Phases 1–3), load generator (Phase 4),
experiments E1–E8 and an isolated Docker lab for the Linux-kernel experiments (Phase 5), measured
results and graphs (Phase 6), and proposal, report, demo and viva material (Phase 7).

## Requirements
* Python 3.10+ (developed on 3.12, Windows 11). Only the standard library is needed.
* Optional: `pip install psutil` adds memory and handle counts to the metrics CSV on Windows
  (on Linux they are read from `/proc` without psutil).

## Quick start (Windows PowerShell or Linux shell)

From inside the `online_exam_server` folder:

```powershell
python server_threaded.py --port 9000 --new-exam 1
```
In a second terminal:
```powershell
python client.py demo --port 9000
```
To try the asyncio server instead:
```powershell
python server_async.py --port 9001 --new-exam 1
```
```powershell
python client.py demo --port 9001 --student S0002
```

* `--new-exam 1` starts a fresh exam (it **wipes** old answers). Without it, the server
  **resumes** the existing exam from `data/exam.db`. This is what you want after a crash.
* Simulated accounts: `S0001` … `S2000`, password = `pw` + the digits (`S0042` → `pw0042`).
* Each student can submit only once. To rerun the demo, use a different `--student`, or restart the server with `--new-exam 1`.
* Interactive client: `python client.py interactive --port 9000 --student S0003`
* Desktop window (GUI, tkinter): `python gui_client.py --port 9000 --student S0004`
  (commands: `paper`, `save Q1 my answer`, `hb`, `drop`, `status`, `submit`, `quit`).
* `python server_threaded.py --help` lists every tunable option (backlog, nodelay, buffers,
  keep-alive, timeouts, limits, durability policy, paper size…).

## Failure-and-recovery demo (crash test by hand)
1. Start the server: `python server_threaded.py --new-exam 1`
2. `python client.py interactive --student S0005`, then `save Q1 hello` and `save Q2 world`
3. Kill the server **hard**. In its terminal, Ctrl+C is a *clean* stop, so instead use Task Manager,
   or `Stop-Process -Id <pid> -Force` (Windows), or `kill -9 <pid>` (Linux).
4. Restart it **without** `--new-exam`: `python server_threaded.py`
5. In the client: `status` shows your old token. Run `save Q3 again`: the client reconnects, RESUMEs,
   and the server reports `saved: {Q1:1, Q2:2}`. The timer has kept counting down.

## Tests
```powershell
python -m unittest discover -s tests -v
```
62 tests, about 45 s. Every end-to-end test runs against **both** servers:

| File | What it proves |
|---|---|
| `tests/test_protocol.py` | framing works with 1-byte-at-a-time delivery, glued frames, 2 MB partial writes; bad/oversized frames are rejected; read/idle timeouts (sync + asyncio) |
| `tests/test_store.py` | newer seq wins, stale/duplicate seq ignored, SUBMIT once, group commit uses fewer commits than writes, data and exam end time survive reopening |
| `tests/test_servers.py` | full exam flow, duplicates, resume, auto-reconnect, errors, 40 concurrent students with no lost or duplicated answers, login/read timeouts, connection limit, per-session rate limit (and that it does **not** affect another student behind the same IP), pre-login per-IP limit, deadline enforced by the server clock |
| `tests/test_crash_recovery.py` | server **hard-killed** while 20 students are saving; every ACKed answer is still in the DB after restart; RESUME works; seq continues |

## Load generator (Phase 4)
```powershell
python loadgen/loadgen.py --port 9000 --students 2000 --processes 2 --arrival uniform --arrival-window 60 --disconnect-frac 0.05 --verify-db data/exam.db --out results/my_run
```
Simulates arrival bursts (`--arrival burst|uniform|poisson`), auto-save (`--save-interval 30`), heartbeats,
random disconnects + resume (`--disconnect-frac`), reconnection storms (`--storm-at`), slow clients
(`--slow-frac`), silent/dead-looking clients (`--silent-frac`), the deadline spike (`--spike-window 5`),
network groups (`--mix campus:0.5,broadband:0.3,mobile:0.2`, `--emulate-delay 1`), per-request connections
(`--mode per-request`), and several source addresses (`--source-ips 127.0.0.2,127.0.0.3`, `--campus-ip`).
Writes `requests.csv`, `connections.csv`, `clients.csv`, `resources.csv`, `acked.json` and `summary.json`;
`--verify-db` checks every ACKed answer against the server database (lost/duplicate answers).

## Experiments (Phases 5–6)
| Script | What |
|---|---|
| `experiments/e1_concurrency.py` … `e8_tuning.py` | E1–E8 on this machine (`--reps 5`, `--quick 1` for a smoke test) |
| `labnet/lab.py up / check / e2 / e4 / e6 / deadpeer / e7 / nagle / e8 / all / down` | Linux-kernel experiments in the isolated Docker lab (`internal: true`, no internet), with tc netem path profiles, sysctls, nstat, ss, tcpdump |
| `experiments/results_report.py` | → `results/RESULTS.md` (mean ± 95 % CI tables) |
| `experiments/plot_results.py` | → `results/figures/*.png` |
| `experiments/capacity_model.py` | → `results/analysis/capacity_model.md` (analytical model vs measurements) |
| `run_all.sh` | everything in order (`REPS=5 ./run_all.sh`, `QUICK=1 ./run_all.sh`) |

See `docs/EXPERIMENTS.md` for each experiment's objective, variables, metrics and expected behaviour.
Attack-style tests (`experiments/slow_attacker.py`, hping3 in `labnet/lab.py e7`) are only allowed against
your own loopback server or inside the isolated lab; the scripts refuse other targets.

## Documents (Phase 7)
`docs/PROPOSAL.md` (D1) · `docs/REPORT.md` (D4) · `docs/VIVA_AND_DEMO.md` (D5) · `docs/STATEMENTS.md` (D6).

## Files
| File | Purpose |
|---|---|
| `protocol.py` | framing, message types, error codes, partial read/write handling |
| `config.py` | every tunable value + command-line flags, with the reasons for the timeout values |
| `store.py` | SQLite WAL, single writer thread, flush policies `per-save` / `group` / `unsafe` |
| `session.py` | passwords, tokens, server-authoritative timer, in-memory saved-answer view |
| `limits.py` | token buckets, NAT-aware connection limiter, in-flight limiter |
| `metrics.py` | counters + per-interval latency percentiles + CPU/memory → `results/server_metrics_*.csv` |
| `service.py` | the protocol logic, **shared** by every server model (keeps the comparison fair) |
| `server_common.py` | listen socket (backlog, buffers), TCP_NODELAY, keep-alive |
| `server_threaded.py` | V1 thread-per-connection |
| `server_async.py` | V3 asyncio event loop |
| `client.py` | client library (reconnect, RESUME, retry with exponential backoff + full jitter) and CLI |
| `gui_client.py` | desktop window (tkinter) for one student, built on `ExamClient`; same TCP protocol |
| `docs/PHASE1_ANALYSIS.md` | requirement checklist, architecture, roadmap |
| `docs/PROTOCOL.md` | protocol specification with example messages |

## Durability policy (short version)
An ACK is sent only after the answer's SQLite transaction has **committed** with `synchronous=FULL`
(the WAL is fsynced). The default policy is **group commit**: one writer thread commits every save
waiting in its queue as one transaction, so one fsync covers many answers. `--durability per-save`
(one fsync per answer) and `--durability unsafe` (no fsync; *for measuring the cost only*) exist for
experiment E3.

## Linux notes
Everything runs unchanged on Ubuntu. The kernel experiments in later phases (somaxconn, SYN
cookies, `ss`, `nstat`, `tc netem`) need Linux, or a Linux Docker/VM. Raise the file limit before
large tests: `ulimit -n 65535`.

## AI assistance
Parts of the code and text were written with help from an AI assistant (Claude), as declared in the report.

## Data kept in this repository
To stay within GitHub limits, the repository keeps every summary table (`results/<EXP>/runs.csv`, `table.csv`),
`results/RESULTS.md`, all figures, pcaps, ss/nstat captures, server metrics, logs, `verify.json` results and the
per-request CSV of repetition 1 for each configuration. The SQLite databases, the client ACK logs (`acked.json`)
and the per-request CSVs of repetitions 2–5 (about 3 GB) are kept locally and are regenerated by `run_all.sh`.
