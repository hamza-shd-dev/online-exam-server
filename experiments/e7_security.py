"""
E7 - Security hardening and its side effects (LOCAL part: slow clients + NAT).
The SYN-flood part needs raw packets and kernel settings -> labnet/e7_synflood.sh (Docker,
isolated network only).

Configurations (1,000 legitimate students arriving over 20 s, all from ONE address as if
behind one campus NAT; the attacker uses a DIFFERENT address, 127.0.0.66):
  baseline         no attack, default defences
  slow_weak        2,900 slow-client connections, defences OFF
                   (read/login timeout 600 s, no per-IP cap) -> attacker fills max_connections
  slow_defended    same attack, default defences (per-IP pre-login cap 500,
                   login timeout 20 s, read timeout 15 s)
  nat_strict       NO attack, but a NAIVE strict per-IP policy (20 pre-login connections,
                   5 logins/s per IP) -> shows the collateral damage to a NAT-ed lab

Measured: legitimate login failure rate, login p95/max, students failed, BUSY / RATE_LIMITED
counts, connections the attacker managed to hold, server read/idle timeouts.

Run:  python experiments/e7_security.py
"""
import csv
import os
import subprocess
from common import PY, ROOT, base_parser, run_matrix, run_loadgen, server_metrics_summary, start_server, stop_server

CONFIGS = {
    "baseline":      {"attack": 0,    "server": []},
    "slow_weak":     {"attack": 2900, "server": ["--read-timeout", 600, "--login-timeout", 600,
                                                 "--max-unauth-per-ip", 100000]},
    "slow_defended": {"attack": 2900, "server": []},
    "nat_strict":    {"attack": 0,    "server": ["--max-unauth-per-ip", 20, "--login-rate-per-ip", 5,
                                                 "--login-burst-per-ip", 10]},
}
KEEP = ["login_count", "login_failed", "login_p50_ms", "login_p95_ms", "login_max_ms", "login_failure_rate",
        "students_failed", "students_submitted", "busy", "rate_limited", "connect_failures", "save_p99_ms"]


def main():
    p = base_parser(__doc__)
    p.add_argument("--model", default="threaded")
    p.add_argument("--cases", default=",".join(CONFIGS), help="comma list of cases to run")
    p.add_argument("--exp", default="E7", help="results folder name (E7b = rerun after the lingering-close fix)")
    args = p.parse_args()
    n = 50 if args.quick else 1000
    configs = [{"model": args.model, "case": c} for c in args.cases.split(",")]

    def run_one(cfg, rep, run_dir):
        case = CONFIGS[cfg["case"]]
        proc, db = start_server(cfg["model"], args.port, run_dir, case["server"])
        attacker = None
        try:
            if case["attack"]:
                attacker = subprocess.Popen(
                    [PY, os.path.join(ROOT, "experiments", "slow_attacker.py"), "--port", str(args.port),
                     "--connections", str(case["attack"] if not args.quick else 100), "--duration", "90",
                     "--out", os.path.join(run_dir, "attacker.csv")], cwd=ROOT)
                import time
                time.sleep(8)                           # attack is in place before the exam starts
            s = run_loadgen(["--port", args.port, "--students", n, "--arrival", "uniform",
                             "--arrival-window", 20, "--save-interval", 10, "--heartbeat-interval", 10,
                             "--submit-after", 50, "--group", "campus", "--campus-ip", "127.0.0.10",
                             "--max-retries", 6, "--seed", rep, "--verify-db", db], run_dir)
        finally:
            if attacker:
                attacker.kill()
                attacker.wait()
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        path = os.path.join(run_dir, "attacker.csv")
        if os.path.exists(path):
            rows = list(csv.DictReader(open(path, encoding="utf-8")))
            out["attacker_peak_held"] = max(int(r["held"]) for r in rows) if rows else 0
            out["attacker_closed_by_server"] = int(rows[-1]["closed_by_server"]) if rows else 0
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix(args.exp + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
