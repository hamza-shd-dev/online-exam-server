"""
loadgen/loadgen.py - realistic load generator for the exam server (requirement F10).

Each simulated student is one asyncio task following this BEHAVIOUR MODEL:

  1. ARRIVAL   wait until its arrival time:
                 burst   -> everybody at t=0 (worst case)
                 uniform -> spread evenly over --arrival-window seconds
                 poisson -> random arrivals (exponential gaps), same mean rate
  2. LOGIN, then GET_PAPER
  3. STEADY STATE until the submit time:
                 SAVE a random question every --save-interval s (±20 % jitter, random phase)
                 HEARTBEAT every --heartbeat-interval s
                 a fraction --disconnect-frac of students lose the connection 1..--max-disconnects
                   times; each time they stay offline 1-10 s, then reconnect + RESUME
                 a fraction --silent-frac goes silent once (socket open, nothing sent) to measure
                   how fast the server notices a dead-looking peer
  4. DEADLINE  SUBMIT at (deadline - U(0, --spike-window)) using the SERVER's remaining time,
               or after --submit-after seconds if given
  5. close (the client closes first)

Network groups (assignment section 3.2): campus 50 %, broadband 30 %, mobile 20 % by default.
With --emulate-delay 1 the client adds the group's one-way delay/jitter in the application
(Windows fallback). For real bandwidth/loss emulation run inside labnet/ with tc netem.

Outputs in --out:
  requests.csv     one row per logical request (end-to-end latency incl. retries)
  connections.csv  one row per TCP connect attempt (setup time, success)
  clients.csv      one row per student (reconnects, retries, login time, ...)
  acked.json       newest ACKed answer per student/question (for verify.py)
  resources.csv    CPU / memory of the load generator itself (proves it was not the bottleneck)
  summary.json     all key numbers (also printed)

Examples:
  python loadgen/loadgen.py --students 200 --arrival uniform --arrival-window 10 --submit-after 40
  python loadgen/loadgen.py --students 2000 --processes 4 --arrival uniform --arrival-window 60 \
        --verify-db data/exam.db --out results/run_2000
"""

import argparse
import asyncio
import csv
import json
import os
import random
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from async_client import AsyncExamClient, ExamFailure  # noqa: E402
from stats import summarize_run  # noqa: E402
import verify as verify_mod  # noqa: E402

# Section 3.2 path profiles: (bandwidth Mbit/s, one-way delay ms, jitter ms, loss %)
PROFILES = {
    "campus":    {"rate_mbit": 100, "delay_ms": 2,  "jitter_ms": 0,  "loss_pct": 0.0},
    "broadband": {"rate_mbit": 10,  "delay_ms": 15, "jitter_ms": 0,  "loss_pct": 0.1},
    "mobile":    {"rate_mbit": 2,   "delay_ms": 60, "jitter_ms": 20, "loss_pct": 2.0},
}

REQUEST_COLS = ["t", "student", "group", "type", "latency_ms", "attempts", "ok", "code"]
CONN_COLS = ["t", "student", "group", "setup_ms", "ok", "error"]
CLIENT_COLS = ["student", "group", "slow", "planned_disconnects", "connects", "connect_failures",
               "reconnects", "resumes", "retries", "busy", "rate_limited", "duplicates",
               "server_timeouts", "timer_problems", "saves_acked", "login_ms", "submitted",
               "silent_detect_s", "final_error"]


class Recorder:
    """Collects rows in memory and writes CSVs at the end (no disk I/O during the test)."""

    def __init__(self, t0):
        self.t0 = t0
        self.requests = []
        self.connections = []

    def request(self, client, msg_type, latency_ms, attempts, ok, code):
        self.requests.append([round(time.time() - self.t0, 3), client.student_id, client.group, msg_type,
                              round(latency_ms, 3), attempts, int(ok), code])

    def connection(self, client, setup_ms, ok, error):
        self.connections.append([round(time.time() - self.t0, 3), client.student_id, client.group,
                                 round(setup_ms, 3), int(ok), error])


def parse_mix(text):
    mix = {}
    for part in text.split(","):
        name, share = part.split(":")
        if name not in PROFILES:
            raise SystemExit(f"unknown profile {name}; choose from {list(PROFILES)}")
        mix[name] = float(share)
    total = sum(mix.values())
    return {k: v / total for k, v in mix.items()}


def build_arguments(argv=None):
    p = argparse.ArgumentParser(description="Exam server load generator")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9000)
    p.add_argument("--students", type=int, default=100)
    p.add_argument("--start-id", type=int, default=1, help="first student number (S0001 = 1)")
    p.add_argument("--arrival", choices=["burst", "uniform", "poisson"], default="uniform")
    p.add_argument("--arrival-window", type=float, default=60.0)
    p.add_argument("--save-interval", type=float, default=30.0)
    p.add_argument("--heartbeat-interval", type=float, default=20.0)
    p.add_argument("--submit-after", type=float, default=0.0,
                   help="submit this many seconds after t0 (0 = use the server's deadline)")
    p.add_argument("--spike-window", type=float, default=5.0, help="submits spread over the last N s")
    p.add_argument("--disconnect-frac", type=float, default=0.0)
    p.add_argument("--max-disconnects", type=int, default=2)
    p.add_argument("--storm-at", type=float, default=0.0,
                   help="if >0: ALL connected students drop at this second (reconnection storm)")
    p.add_argument("--silent-frac", type=float, default=0.0)
    p.add_argument("--silent-limit", type=float, default=200.0)
    p.add_argument("--slow-frac", type=float, default=0.0)
    p.add_argument("--slow-bps", type=float, default=2000.0)
    p.add_argument("--mix", default="campus:0.5,broadband:0.3,mobile:0.2")
    p.add_argument("--emulate-delay", type=int, default=0, help="1 = add group delay in the app (no loss)")
    p.add_argument("--group", default="", help="force every student into this group (labnet hosts)")
    p.add_argument("--mode", choices=["persistent", "per-request"], default="persistent")
    p.add_argument("--server-closes", type=int, default=0, help="1 = ask the server to close after each reply")
    p.add_argument("--nodelay", type=int, default=1)
    p.add_argument("--split-writes", type=int, default=0, help="1 = send header and body separately (E8)")
    p.add_argument("--answer-bytes", type=int, default=200)
    p.add_argument("--get-paper", type=int, default=1)
    p.add_argument("--final-save", type=int, default=1, help="1 = SAVE the last answer right before SUBMIT")
    p.add_argument("--source-ips", default="", help="comma list of local IPs to spread students over")
    p.add_argument("--campus-ip", default="", help="all campus students share this source IP (NAT)")
    p.add_argument("--max-retries", type=int, default=8)
    p.add_argument("--connect-timeout", type=float, default=10.0)
    p.add_argument("--request-timeout", type=float, default=20.0)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--processes", type=int, default=1)
    p.add_argument("--t0", type=float, default=0.0, help="(internal) common start time for workers")
    p.add_argument("--out", default="results/loadgen_run")
    p.add_argument("--verify-db", default="", help="server DB path -> check for lost answers")
    p.add_argument("--quiet", type=int, default=0)
    return p.parse_args(argv)


# ---------------------------------------------------------------------- one student
async def student_task(args, n, t0, arrival, group, rec, results, rng, source_ip):
    student_id = f"S{n:04d}"
    prof = PROFILES[group]
    slow = rng.random() < args.slow_frac
    client = AsyncExamClient(
        args.host, args.port, student_id, recorder=rec, group=group, source_ip=source_ip,
        nodelay=bool(args.nodelay), per_request=args.mode == "per-request",
        server_closes=bool(args.server_closes), slow_bps=args.slow_bps if slow else 0,
        split_writes=bool(args.split_writes),
        delay_ms=prof["delay_ms"] if args.emulate_delay else 0,
        jitter_ms=prof["jitter_ms"] if args.emulate_delay else 0,
        connect_timeout=args.connect_timeout, request_timeout=args.request_timeout,
        max_retries=args.max_retries, rng=rng)
    info = {"student": student_id, "group": group, "slow": int(slow), "planned_disconnects": 0,
            "login_ms": "", "submitted": 0, "silent_detect_s": "", "final_error": ""}
    results[student_id] = (client, info)

    await asyncio.sleep(max(0.0, t0 + arrival - time.time()))
    try:
        started = time.perf_counter()
        reply = await client.login()
        info["login_ms"] = round((time.perf_counter() - started) * 1000, 2)
        if args.get_paper:
            await client.get_paper()
        questions = client.paper_ids or [f"Q{i}" for i in range(1, 21)]

        now = time.time()
        if args.submit_after > 0:
            submit_at = t0 + args.submit_after - rng.uniform(0, args.spike_window)
        else:
            submit_at = now + reply["remaining_ms"] / 1000 - rng.uniform(0, args.spike_window)
        next_save = now + rng.uniform(0, args.save_interval)          # random phase
        next_hb = now + args.heartbeat_interval
        drops = []
        if rng.random() < args.disconnect_frac:
            k = rng.randint(1, args.max_disconnects)
            drops = sorted(rng.uniform(now, max(now, submit_at - 10)) for _ in range(k))
            info["planned_disconnects"] = k
        if args.storm_at > 0 and t0 + args.storm_at < submit_at:
            drops = sorted(drops + [t0 + args.storm_at])
        silent_at = rng.uniform(now, max(now, submit_at - 30)) if rng.random() < args.silent_frac else None
        save_no = 0

        while True:
            now = time.time()
            events = [(submit_at, "submit"), (next_save, "save"), (next_hb, "hb")]
            if drops:
                events.append((drops[0], "drop"))
            if silent_at:
                events.append((silent_at, "silent"))
            when, what = min(events)
            if when > now:
                await asyncio.sleep(when - now)
            if what == "submit":
                break
            if what == "save":
                save_no += 1
                q = rng.choice(questions)
                text = f"{student_id}|{q}|{save_no}|".ljust(args.answer_bytes, "x")
                await client.save(q, text)
                next_save += args.save_interval * rng.uniform(0.8, 1.2)
                next_hb = max(next_hb, time.time() + args.heartbeat_interval * 0.5)
            elif what == "hb":
                await client.heartbeat()
                next_hb += args.heartbeat_interval
            elif what == "drop":
                drops.pop(0)
                client.drop()                                         # connection lost
                await asyncio.sleep(rng.uniform(1, 10))               # offline for a while
                # the next save/heartbeat reconnects + RESUMEs automatically
            elif what == "silent":
                silent_at = None
                detected = await client.go_silent_until_server_notices(args.silent_limit)
                info["silent_detect_s"] = round(detected, 2) if detected else ""
                next_hb = time.time()

        if args.final_save:                                           # last-second save, then submit
            q = rng.choice(questions)
            await client.save(q, f"{student_id}|{q}|final|".ljust(args.answer_bytes, "x"))
        await client.submit()
        info["submitted"] = 1
    except ExamFailure as exc:
        info["final_error"] = exc.code
    except Exception as exc:                                          # never crash the whole run
        info["final_error"] = type(exc).__name__
    finally:
        client.close()


def arrival_times(args, rng):
    n = args.students
    if args.arrival == "burst":
        return [0.0] * n
    if args.arrival == "uniform":
        return [args.arrival_window * i / max(1, n) for i in range(n)]
    times, t, rate = [], 0.0, n / max(args.arrival_window, 1e-9)
    for _ in range(n):
        t += rng.expovariate(rate)
        times.append(min(t, args.arrival_window))
    return times


async def resource_sampler(path, stop):
    """CPU and memory of THIS load generator process (it must not be the bottleneck)."""
    try:
        import psutil
        proc = psutil.Process()
        proc.cpu_percent(None)
    except ImportError:
        proc = None
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time", "cpu_percent", "rss_mb", "tasks"])
        while not stop.is_set():
            await asyncio.sleep(1.0)
            cpu = proc.cpu_percent(None) if proc else ""
            rss = round(proc.memory_info().rss / 1e6, 1) if proc else ""
            w.writerow([round(time.time(), 1), cpu, rss, len(asyncio.all_tasks())])


async def run_worker(args):
    os.makedirs(args.out, exist_ok=True)
    rng = random.Random(args.seed * 100003 + args.start_id)
    t0 = args.t0 or time.time() + 1.0
    rec = Recorder(t0)
    with open(os.path.join(args.out, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"t0": t0, "students": args.students, "start_id": args.start_id}, f)
    mix = parse_mix(args.mix)
    ips = [ip for ip in args.source_ips.split(",") if ip]
    arrivals = arrival_times(args, rng)
    rng.shuffle(arrivals)
    results = {}
    stop = asyncio.Event()
    sampler = asyncio.create_task(resource_sampler(os.path.join(args.out, "resources.csv"), stop))
    tasks = []
    for i in range(args.students):
        n = args.start_id + i
        if args.group:
            group = args.group
        else:
            r, group = rng.random(), "campus"
            for name, share in mix.items():
                if r < share:
                    group = name
                    break
                r -= share
        source = args.campus_ip if (group == "campus" and args.campus_ip) else (ips[i % len(ips)] if ips else None)
        student_rng = random.Random(rng.random())
        tasks.append(asyncio.create_task(
            student_task(args, n, t0, arrivals[i], group, rec, results, student_rng, source)))
    await asyncio.gather(*tasks)
    stop.set()
    await sampler

    with open(os.path.join(args.out, "requests.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(REQUEST_COLS)
        w.writerows(rec.requests)
    with open(os.path.join(args.out, "connections.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CONN_COLS)
        w.writerows(rec.connections)
    acked = {}
    with open(os.path.join(args.out, "clients.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CLIENT_COLS)
        w.writeheader()
        for student_id, (client, info) in sorted(results.items()):
            row = dict(info, **client.stats, timer_problems=client.timer_problems,
                       saves_acked=len(client.acked))
            w.writerow({k: row.get(k, "") for k in CLIENT_COLS})
            acked[student_id] = {"answers": client.acked, "submitted": bool(info["submitted"])}
    with open(os.path.join(args.out, "acked.json"), "w", encoding="utf-8") as f:
        json.dump(acked, f)


def merge_workers(out, worker_dirs):
    """Concatenate the CSVs / acked.json written by each worker process."""
    for name in ("requests.csv", "connections.csv", "clients.csv", "resources.csv"):
        header_written = False
        with open(os.path.join(out, name), "w", newline="", encoding="utf-8") as dst:
            for d in worker_dirs:
                path = os.path.join(d, name)
                if not os.path.exists(path):
                    continue
                with open(path, encoding="utf-8") as src:
                    lines = src.readlines()
                if not lines:
                    continue
                if not header_written:
                    dst.write(lines[0])
                    header_written = True
                dst.writelines(lines[1:])
    meta = os.path.join(worker_dirs[0], "meta.json")
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as f, open(os.path.join(out, "meta.json"), "w", encoding="utf-8") as g:
            g.write(f.read())
    acked = {}
    for d in worker_dirs:
        with open(os.path.join(d, "acked.json"), encoding="utf-8") as f:
            acked.update(json.load(f))
    with open(os.path.join(out, "acked.json"), "w", encoding="utf-8") as f:
        json.dump(acked, f)


def main(argv=None):
    args = build_arguments(argv)
    from server_common import improve_timer_resolution
    improve_timer_resolution()          # 1 ms timers on Windows (see server_common.py)
    if sys.platform == "win32" and args.processes == 1 and args.students > 1500 and not args.quiet:
        print("hint: for >1500 students on one machine use --processes 2..4")
    os.makedirs(args.out, exist_ok=True)

    if args.processes > 1 and not args.t0:
        # split the students over several worker processes (more CPU for the client side)
        t0 = time.time() + 3.0
        per = [args.students // args.processes + (1 if i < args.students % args.processes else 0)
               for i in range(args.processes)]
        procs, dirs, start = [], [], args.start_id
        raw = sys.argv[1:] if argv is None else list(argv)
        for i, count in enumerate(per):
            d = os.path.join(args.out, f"worker{i}")
            dirs.append(d)
            cmd = [sys.executable, os.path.abspath(__file__)] + raw + [
                "--students", str(count), "--start-id", str(start), "--processes", "1",
                "--t0", str(t0), "--out", d, "--verify-db", "", "--quiet", "1",
                "--seed", str(args.seed * 1000 + i)]
            procs.append(subprocess.Popen(cmd))
            start += count
        for p in procs:
            p.wait()
        merge_workers(args.out, dirs)
    else:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        asyncio.run(run_worker(args))

    if args.t0:                     # worker: the parent will summarize
        return None
    if args.verify_db:
        verify_mod.verify(args.out, args.verify_db)
    summary = summarize_run(args.out)
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    if not args.quiet:
        print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    main()
