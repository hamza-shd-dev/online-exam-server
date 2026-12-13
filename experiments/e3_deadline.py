"""
E3 - Deadline spike: 2,000 students make a final SAVE and press SUBMIT within 5 s.

Varied: TCP_NODELAY on/off (server AND client) x durability policy:
   per-save : one fsync per write
   group    : group commit (default)
   unsafe   : no fsync (NOT acceptable for a real exam; shows the cost of durability)

Measured: SUBMIT and final-SAVE latency distribution, "all acknowledged within 10 s?",
Jain fairness of submit latency, number of DB commits, lost submissions (must be 0).

Run:  python experiments/e3_deadline.py
"""
import csv
import os
from common import base_parser, run_matrix, run_loadgen, server_metrics_summary, start_server, stop_server
from stats import jain, percentile

KEEP = ["submit_count", "submit_failed", "submit_p50_ms", "submit_p95_ms", "submit_p99_ms", "submit_max_ms",
        "save_p99_ms", "students_submitted", "lost_answers", "lost_submissions", "busy"]


def spike_numbers(run_dir):
    """Extra analysis of the spike from the raw request log."""
    with open(os.path.join(run_dir, "loadgen", "requests.csv"), newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    submits = [r for r in rows if r["type"] == "SUBMIT" and r["ok"] == "1"]
    if not submits:
        return {}
    t_first = min(float(r["t"]) - float(r["latency_ms"]) / 1000 for r in submits)
    t_last_ack = max(float(r["t"]) for r in submits)
    lat = [float(r["latency_ms"]) for r in submits]
    finals = [float(r["latency_ms"]) for r in rows if r["type"] == "SAVE" and r["ok"] == "1"
              and float(r["t"]) >= t_first - 1]
    return {"spike_all_acked_within_s": round(t_last_ack - t_first, 2),
            "jain_submit_latency": round(jain(lat), 4),
            "final_save_p99_ms": round(percentile(finals, 99), 2) if finals else None}


def main():
    p = base_parser(__doc__)
    p.add_argument("--model", default="threaded")
    args = p.parse_args()
    n = 100 if args.quick else 2000
    configs = [{"model": args.model, "nodelay": nd, "durability": d}
               for d in ("per-save", "group", "unsafe") for nd in (1, 0)]
    if args.quick:
        configs = configs[:2]

    def run_one(cfg, rep, run_dir):
        proc, db = start_server(cfg["model"], args.port, run_dir,
                                ["--durability", cfg["durability"], "--tcp-nodelay", cfg["nodelay"]])
        try:
            s = run_loadgen(["--port", args.port, "--students", n, "--processes", 2 if n >= 1000 else 1,
                             "--arrival", "uniform", "--arrival-window", 10, "--save-interval", 1000,
                             "--heartbeat-interval", 20, "--submit-after", 30, "--spike-window", 5,
                             "--final-save", 1, "--nodelay", cfg["nodelay"], "--seed", rep,
                             "--verify-db", db], run_dir)
        finally:
            stop_server(proc)
        out = {k: s.get(k) for k in KEEP}
        out.update(spike_numbers(run_dir))
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("E3" + ("_quick" if args.quick else ""), configs, 1 if args.quick else args.reps, run_one)


if __name__ == "__main__":
    main()
