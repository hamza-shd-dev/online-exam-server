"""
E4 - TIME_WAIT and ephemeral-port exhaustion: persistent connection vs one connection per request.

Modes:
  persistent           one TCP connection per student for the whole exam (our design)
  per_request          new connection for EVERY request, CLIENT closes first
  per_request_srvclose new connection for every request, SERVER closes first ("close": true)

200 students, one SAVE every 0.5 s each (~400 requests/s) for ~40 s.
In per-request mode that is ~400 new connections per second. Each closed connection leaves
one socket in TIME_WAIT on the side that closed FIRST, for 2*MSL (Linux: fixed 60 s;
Windows: TcpTimedWaitDelay, default 120 s). Ephemeral ports on the client side are limited
(Windows: 16,384 ports, 49152-65535), so: max sustainable rate ~ ports / TIME_WAIT duration.

Measured: TIME_WAIT counts on the server side and the client side (sampled every second with
netstat/ss -> tcp_states.csv), connect failures (port exhaustion), SAVE latency, and how long
it takes for TIME_WAIT sockets to disappear after the run (= the TIME_WAIT duration on this OS).

Run:  python experiments/e4_timewait.py --reps 3
"""
import time
from common import (StateSampler, base_parser, run_matrix, run_loadgen, server_metrics_summary,
                    start_server, stop_server, tcp_states)
import os

KEEP = ["save_count", "save_failed", "save_p50_ms", "save_p95_ms", "save_p99_ms", "connect_attempts",
        "connect_failures", "students_failed", "login_p95_ms"]


def wait_tw_drain(port, limit=300):
    """Seconds until no TIME_WAIT sockets for this port are left (measures the TIME_WAIT length)."""
    start = time.time()
    while time.time() - start < limit:
        c = tcp_states(port)
        if c["tw_client"] + c["tw_server"] == 0:
            return round(time.time() - start, 1)
        time.sleep(2)
    return None


def main():
    p = base_parser(__doc__)
    p.add_argument("--duration", type=float, default=40)
    args = p.parse_args()
    n = 20 if args.quick else 200
    configs = [{"mode": m} for m in ("persistent", "per_request", "per_request_srvclose")]

    def run_one(cfg, rep, run_dir):
        wait_tw_drain(args.port)                      # start from a clean state
        proc, db = start_server("threaded", args.port, run_dir)
        sampler = StateSampler(args.port, os.path.join(run_dir, "tcp_states.csv"))
        sampler.start()
        lg = ["--port", args.port, "--students", n, "--arrival", "uniform", "--arrival-window", 2,
              "--save-interval", 0.5, "--heartbeat-interval", 1000, "--submit-after", args.duration,
              "--spike-window", 1, "--get-paper", 0, "--max-retries", 3, "--seed", rep, "--verify-db", db]
        if cfg["mode"] != "persistent":
            lg += ["--mode", "per-request"]
        if cfg["mode"] == "per_request_srvclose":
            lg += ["--server-closes", 1]
        try:
            s = run_loadgen(lg, run_dir)
        finally:
            run_end = time.time()
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out["lost_answers"] = s.get("lost_answers")
        drain = wait_tw_drain(args.port)
        sampler.stop()
        out["peak_tw_client"] = sampler.peak.get("tw_client", 0)
        out["peak_tw_server"] = sampler.peak.get("tw_server", 0)
        out["tw_drain_s_after_run"] = drain
        out["connections_per_s"] = round(s.get("connect_attempts", 0) / args.duration, 1)
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E4" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
