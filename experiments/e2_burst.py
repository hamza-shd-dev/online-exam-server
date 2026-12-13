"""
E2 - Start-of-exam login burst and the listen backlog (accept queue).

2,000 students log in: all at once (burst), within 10 s, or within 60 s; listen() backlog
is 16, 128 or 1024. The burst saturates the accept queue: when it is full, the kernel
drops the handshake and the client retransmits its SYN after ~1 s, 3 s, 7 s (Linux) or
~0.5/1/2 s style timings (Windows). We see this as connection setup times >= ~1 s.

Measured: login p50/p95/p99/max, TCP connect setup time distribution, number of setups
>= 900 ms (= at least one SYN retransmission), connect failures, failure rate after retries.
On Linux, also kernel counters ListenOverflows / ListenDrops / TCPReqQFullDrop / SYN
retransmissions (nstat) - run it inside labnet to vary net.core.somaxconn as well.

Run:  python experiments/e2_burst.py
"""
import os
from common import (IS_LINUX, base_parser, nstat_diff, nstat_snapshot, run_matrix, run_loadgen,
                    save_ss_evidence, server_metrics_summary, start_server, stop_server)

KEEP = ["login_count", "login_failed", "login_p50_ms", "login_p95_ms", "login_p99_ms", "login_max_ms",
        "connect_attempts", "connect_failures", "connect_setup_p50_ms", "connect_setup_p99_ms",
        "connect_setup_max_ms", "connect_setup_over_900ms", "login_failure_rate", "students_failed", "busy",
        "rate_limited"]


def main():
    p = base_parser(__doc__)
    p.add_argument("--model", default="threaded")
    p.add_argument("--clients", type=int, default=2000)
    p.add_argument("--host", default="127.0.0.1")
    args = p.parse_args()
    n = 100 if args.quick else args.clients
    configs = [{"arrival": a, "window": w, "backlog": b}
               for (a, w) in (("burst", 0), ("uniform", 10), ("uniform", 60))
               for b in (16, 128, 1024)]
    if args.quick:
        configs = configs[:2]
    somaxconn = open("/proc/sys/net/core/somaxconn").read().strip() if IS_LINUX else "n/a (Windows)"

    def run_one(cfg, rep, run_dir):
        proc, db = start_server(args.model, args.port, run_dir, ["--backlog", cfg["backlog"],
                                    # all load comes from ONE IP here -> lift the per-IP login limits
                                    # so that only the accept backlog is being measured
                                    "--login-burst-per-ip", 100000, "--login-rate-per-ip", 100000,
                                    "--max-unauth-per-ip", 100000], host=args.host)
        before = nstat_snapshot()
        try:
            s = run_loadgen(["--host", args.host, "--port", args.port, "--students", n,
                             "--processes", 2 if n >= 1000 else 1, "--arrival", cfg["arrival"],
                             "--arrival-window", max(cfg["window"], 0.001), "--save-interval", 1000,
                             "--heartbeat-interval", 1000, "--get-paper", 0, "--final-save", 0,
                             "--submit-after", cfg["window"] + 20, "--spike-window", 5, "--seed", rep], run_dir)
            save_ss_evidence(run_dir, "after")
        finally:
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out.update(nstat_diff(before, nstat_snapshot()))
        out["somaxconn"] = somaxconn
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E2" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
