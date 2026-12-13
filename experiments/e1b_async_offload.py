"""
E1b - follow-up to E1: does moving password hashing off the asyncio event loop fix the
login latency we measured for the async server at 2,000 students?

Same load as E1 (arrive over 10 s, SAVE every 5 s, ...). Configurations: async server with
--hash-in-thread 0 (= E1 behaviour) and 1 (PBKDF2 in a 4-thread pool), at 1,000 and 2,000 students.

Run:  python experiments/e1b_async_offload.py --reps 5
"""
from common import base_parser, run_matrix, run_loadgen, server_metrics_summary, start_server, stop_server
from e1_concurrency import KEEP


def main():
    p = base_parser(__doc__)
    args = p.parse_args()
    sizes = [50] if args.quick else [1000, 2000]
    configs = [{"model": "async", "clients": n, "hash_in_thread": h} for n in sizes for h in (0, 1)]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server("async", args.port, run_dir, ["--hash-in-thread", cfg["hash_in_thread"]])
        try:
            n = cfg["clients"]
            s = run_loadgen(["--port", args.port, "--students", n, "--processes", 2 if n >= 1000 else 1,
                             "--arrival", "uniform", "--arrival-window", 10, "--save-interval", 5,
                             "--heartbeat-interval", 10, "--submit-after", 45, "--spike-window", 5,
                             "--seed", rep, "--verify-db", db], run_dir)
        finally:
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out["connect_setup_over_900ms"] = s.get("connect_setup_over_900ms")
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E1b" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
