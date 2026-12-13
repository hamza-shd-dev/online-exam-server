"""
E6 - Heterogeneous clients: campus (50 %), broadband (30 %) and mobile (20 %) together.

On Windows / a single machine the group delays are emulated INSIDE the client
(--emulate-delay 1: campus 2 ms, broadband 15 ms, mobile 60 +/- 20 ms one-way). This
adds delay per message only; it does not emulate loss or bandwidth. The full emulation
with tc netem (delay, jitter, loss, rate) is in labnet/ and runs the same load generator.

2 % of students also go SILENT (socket open, nothing sent - like a frozen laptop) to
measure dead-peer detection by the application idle timeout (30 s vs 75 s).

Measured: per-group SAVE p95, Jain fairness inside each group and overall, silent-peer
detection time, idle-timeout closures.

Run:  python experiments/e6_heterogeneous.py
"""
from common import base_parser, run_matrix, run_loadgen, server_metrics_summary, start_server, stop_server


def main():
    p = base_parser(__doc__)
    p.add_argument("--model", default="async")
    p.add_argument("--clients", type=int, default=1000)
    args = p.parse_args()
    n = 50 if args.quick else args.clients
    configs = [{"model": args.model, "idle_timeout": t} for t in (30, 75)]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server(cfg["model"], args.port, run_dir, ["--idle-timeout", cfg["idle_timeout"]])
        try:
            s = run_loadgen(["--port", args.port, "--students", n, "--processes", 2 if n >= 1000 else 1,
                             "--arrival", "uniform", "--arrival-window", 10, "--save-interval", 10,
                             "--heartbeat-interval", 10, "--emulate-delay", 1, "--silent-frac", 0.02,
                             "--silent-limit", 200, "--submit-after", 40 + cfg["idle_timeout"] + 30,
                             "--seed", rep, "--verify-db", db], run_dir)
        finally:
            stop_server(proc)
        keep = [k for k in s if k.startswith(("jain_", "save_p95_ms_", "silent_"))]
        keep += ["save_p50_ms", "save_p99_ms", "login_p95_ms", "students_failed", "lost_answers", "server_timeouts"]
        out = {k: s.get(k) for k in keep}
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E6" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
