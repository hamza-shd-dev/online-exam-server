"""
E1 - Concurrency model comparison: thread-per-connection (V1) vs asyncio (V3),
ramping from 100 to 2,000 simultaneous students.

Behaviour per student (ACCELERATED steady state so the server is actually loaded):
  arrive uniformly over 10 s, GET_PAPER, SAVE every 5 s (instead of 30 s -> 6x the
  real rate), HEARTBEAT every 10 s, final SAVE + SUBMIT spread over the last 5 s at t=45 s.
  At 2,000 students that is ~400 SAVE/s + ~200 HEARTBEAT/s at steady state.

Measured: SAVE/LOGIN/SUBMIT latency percentiles, failures, server CPU %, peak RSS memory,
peak threads, open handles/FDs, Jain fairness, lost answers (must be 0).

Run:  python experiments/e1_concurrency.py            (5 reps, ~40 min)
      python experiments/e1_concurrency.py --quick 1  (smoke test)
"""
from common import base_parser, run_matrix, start_server, stop_server, run_loadgen, server_metrics_summary

KEEP = ["login_p50_ms", "login_p95_ms", "save_count", "save_failed", "save_mean_ms", "save_p50_ms",
        "save_p95_ms", "save_p99_ms", "heartbeat_p99_ms", "submit_p95_ms", "submit_p99_ms", "submit_max_ms",
        "connect_failures", "students_failed", "jain_save_all", "lost_answers", "lost_submissions", "busy"]


def main():
    p = base_parser(__doc__)
    p.add_argument("--save-interval", type=float, default=5.0)
    p.add_argument("--sizes", default="100,500,1000,2000")
    p.add_argument("--exp", default="E1", help="results folder (E1r = repeat of E1 at another time)")
    args = p.parse_args()
    sizes = [20, 50] if args.quick else [int(x) for x in args.sizes.split(",")]
    configs = [{"model": m, "clients": n} for n in sizes for m in ("threaded", "async")]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server(cfg["model"], args.port, run_dir)
        try:
            n = cfg["clients"]
            s = run_loadgen(["--port", args.port, "--students", n, "--processes", 2 if n >= 1000 else 1,
                             "--arrival", "uniform", "--arrival-window", 10, "--save-interval", args.save_interval,
                             "--heartbeat-interval", 10, "--submit-after", 45, "--spike-window", 5,
                             "--seed", rep, "--verify-db", db], run_dir)
        finally:
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out["save_throughput_per_s"] = round(s["save_count"] / 35.0, 1)   # steady window ~35 s
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix(args.exp + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
