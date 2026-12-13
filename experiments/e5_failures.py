"""
E5 - Failures and recovery.

During one exam run:
  * 5 % of the students lose their connection 1-3 times (offline 1-10 s each), then RESUME;
  * at t = 30 s the SERVER CRASHES (hard kill, no clean shutdown);
  * it is restarted 3 s later on the same database (no --new-exam).
The crash disconnects EVERY student at the same instant -> a reconnection storm. Clients
use exponential backoff with full jitter.

Measured (must be zero): lost acknowledged answers, wrong content, lost submissions,
duplicate rows, timer jumps. Also: recovery time = how long after the restart until 50 % /
95 % / 100 % of the affected students were reconnected, connect failures during the storm,
BUSY rejections.

Run:  python experiments/e5_failures.py
"""
import csv
import json
import os
import subprocess
import time
from common import PY, ROOT, base_parser, run_matrix, server_metrics_summary, start_server, stop_server
from stats import percentile, summarize_run
import verify as verify_mod

KEEP = ["save_count", "save_failed", "save_p99_ms", "reconnects", "resumes", "retries", "busy",
        "connect_failures", "students_submitted", "students_failed", "timer_problems",
        "acked_answers_checked", "lost_answers", "wrong_content", "newer_in_db", "duplicate_rows",
        "lost_submissions"]


def recovery_from_raw(out_dir):
    """
    Recovery time computed ONLY from the client connection log (no clock comparison with the server):
      crash_seen   = first moment when failed connection attempts cluster (>= 2 % of students in 5 s)
      server_back  = first successful connection after crash_seen
      per student  = first successful connection after crash_seen, minus server_back
    (An earlier version timed from our own port check, which on Windows fires up to ~2 s late because a
    refused connect takes ~2 s there; that excluded the fastest students.)
    """
    rows = list(csv.DictReader(open(os.path.join(out_dir, "connections.csv"), newline="", encoding="utf-8")))
    rows.sort(key=lambda r: float(r["t"]))
    fails = [float(r["t"]) for r in rows if r["ok"] != "1"]
    if not fails:
        return {}
    # the crash is where failures CLUSTER (every student loses the server at once); a single early
    # failure (e.g. one slow connect) must not be mistaken for it
    students = len({r["student"] for r in rows})
    need = max(10, int(0.02 * students))
    crash_seen = None
    for i, t in enumerate(fails):
        if sum(1 for x in fails[i:] if x < t + 5) >= need:
            crash_seen = t
            break
    if crash_seen is None:
        return {}
    ok_after = [r for r in rows if r["ok"] == "1" and float(r["t"]) > crash_seen]
    if not ok_after:
        return {}
    server_back = float(ok_after[0]["t"])
    first = {}
    for r in ok_after:
        first.setdefault(r["student"], float(r["t"]) - server_back)
    delays = sorted(first.values())
    out = {"students_reconnected_after_crash": len(delays),
           "server_down_seen_by_clients_s": round(server_back - crash_seen, 2)}
    for q in (50, 95, 100):
        out[f"recovery_p{q}_s"] = round(percentile(delays, q), 2)
    return out


def recompute():
    """Rewrite the recovery columns of results/E5/runs.csv from the raw logs."""
    from common import RESULTS, aggregate
    path = os.path.join(RESULTS, "E5", "runs.csv")
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    cols = list(rows[0].keys())
    for r in rows:
        out_dir = os.path.join(RESULTS, "E5", "raw", r["config"], f"rep{r['rep']}", "loadgen")
        r.update(recovery_from_raw(out_dir))
    for k in ("server_down_seen_by_clients_s",):
        if k not in cols:
            cols.append(k)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    aggregate("E5")


def main():
    p = base_parser(__doc__)
    p.add_argument("--clients", type=int, default=1000)
    p.add_argument("--crash-at", type=float, default=30)
    p.add_argument("--restart-after", type=float, default=3)
    p.add_argument("--recompute", type=int, default=0, help="1 = only recompute recovery columns from raw logs")
    args = p.parse_args()
    if args.recompute:
        return recompute()
    n = 50 if args.quick else args.clients
    configs = [{"model": m} for m in ("threaded", "async")]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server(cfg["model"], args.port, run_dir)
        out_dir = os.path.join(run_dir, "loadgen")
        cmd = [PY, os.path.join(ROOT, "loadgen", "loadgen.py"), "--port", str(args.port), "--students", str(n),
               "--processes", "2" if n >= 1000 else "1", "--arrival", "uniform", "--arrival-window", "10",
               "--save-interval", "5", "--heartbeat-interval", "10", "--submit-after", "75",
               "--disconnect-frac", "0.05", "--max-disconnects", "3", "--seed", str(rep),
               "--out", out_dir, "--quiet", "1"]
        log = open(os.path.join(run_dir, "loadgen.log"), "w", encoding="utf-8")
        lg = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        time.sleep(3 + args.crash_at)                 # loadgen t0 is ~1-3 s after start
        crash_time = time.time()
        stop_server(proc, hard=True)                  # ----- CRASH -----
        time.sleep(args.restart_after)
        proc2, _ = start_server(cfg["model"], args.port, run_dir, new_exam=False)
        restart_time = time.time()
        try:
            lg.wait(timeout=900)
        finally:
            stop_server(proc2)
        verify_mod.verify(out_dir, db)
        s = summarize_run(out_dir)
        out = {k: s.get(k) for k in KEEP}

        out.update(recovery_from_raw(out_dir))
        out["crash_to_restart_s"] = round(restart_time - crash_time, 2)
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E5" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
