"""
E8 - TCP tuning on a single machine: TCP_NODELAY x write pattern.

Nagle's algorithm (TCP_NODELAY off) holds back a small segment while earlier data is
still unacknowledged. The receiver delays its ACK (Linux up to 40 ms, Windows ~200 ms
by default) hoping to piggy-back it on a reply. If the client writes the 4-byte header
and the body with TWO send() calls (split_writes=1), the body waits for the ACK of the
header -> each SAVE can gain tens or hundreds of ms. One write per message, or
TCP_NODELAY, avoids it.

Configurations: nodelay {1,0} (both sides) x split_writes {0,1}; 200 students saving every
0.5 s for 30 s.
Socket-buffer and congestion-control tuning needs real delay/loss (tc netem) ->
labnet/e8_buffers_cc.sh.

Run:  python experiments/e8_tuning.py
"""
from common import base_parser, run_matrix, run_loadgen, server_metrics_summary, start_server, stop_server

KEEP = ["save_count", "save_p50_ms", "save_p95_ms", "save_p99_ms", "save_mean_ms", "heartbeat_p50_ms",
        "students_failed", "lost_answers"]


def main():
    p = base_parser(__doc__)
    args = p.parse_args()
    n = 20 if args.quick else 200
    configs = [{"nodelay": nd, "split_writes": sw} for nd in (1, 0) for sw in (0, 1)]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server("threaded", args.port, run_dir, ["--tcp-nodelay", cfg["nodelay"]])
        try:
            s = run_loadgen(["--port", args.port, "--students", n, "--arrival", "uniform", "--arrival-window", 2,
                             "--save-interval", 0.5, "--heartbeat-interval", 5, "--submit-after", 32,
                             "--get-paper", 0, "--nodelay", cfg["nodelay"], "--split-writes", cfg["split_writes"],
                             "--seed", rep, "--verify-db", db], run_dir)
        finally:
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E8" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
