"""
experiments/results_report.py - builds results/RESULTS.md: one table per experiment with
mean ± 95 % CI of the key columns, straight from results/<EXP>/table.csv.
Experiments that have not been run are listed as PENDING (nothing is invented).

Run:  python experiments/results_report.py
"""
import csv
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "results")

SECTIONS = [
    ("E1", "Concurrency models (SAVE every 5 s = 6x real rate)", ["model", "clients"],
     ["login_p95_ms", "save_p50_ms", "save_p99_ms", "submit_p99_ms", "save_throughput_per_s", "srv_mean_cpu_pct",
      "srv_peak_rss_mb", "srv_peak_threads", "srv_peak_fds", "jain_save_all", "students_failed", "lost_answers"]),
    ("E2", "Login burst vs listen backlog (Windows host)", ["arrival", "window", "backlog"],
     ["login_p50_ms", "login_p95_ms", "login_p99_ms", "login_max_ms", "connect_setup_over_900ms",
      "connect_failures", "login_failure_rate"]),
    ("E3", "Deadline spike: 2,000 final SAVE + SUBMIT in 5 s", ["durability", "nodelay"],
     ["submit_p50_ms", "submit_p95_ms", "submit_p99_ms", "submit_max_ms", "spike_all_acked_within_s",
      "jain_submit_latency", "srv_commits", "lost_submissions", "lost_answers"]),
    ("E4", "Persistent vs per-request connections (Windows)", ["mode"],
     ["connections_per_s", "peak_tw_client", "peak_tw_server", "connect_failures", "save_p50_ms", "save_p99_ms",
      "tw_drain_s_after_run", "students_failed"]),
    ("E5", "Disconnects + server crash/restart (1,000 students)", ["model"],
     ["acked_answers_checked", "lost_answers", "wrong_content", "lost_submissions", "duplicate_rows",
      "timer_problems", "reconnects", "students_reconnected_after_crash", "recovery_p50_s", "recovery_p95_s",
      "recovery_p100_s", "students_failed"]),
    ("E6", "Heterogeneous groups, app-level delay (Windows)", ["model", "idle_timeout"],
     ["save_p95_ms_campus", "save_p95_ms_broadband", "save_p95_ms_mobile", "jain_save_campus", "jain_save_mobile",
      "jain_save_all", "silent_detect_mean_s", "silent_detect_max_s", "students_failed"]),
    ("E7", "Slow clients and NAT side effects (1,000 legit students)", ["case"],
     ["login_failure_rate", "login_p95_ms", "login_max_ms", "students_failed", "busy", "rate_limited",
      "attacker_peak_held", "srv_read_timeouts"]),
    ("E8", "TCP_NODELAY x write pattern", ["nodelay", "split_writes"],
     ["save_p50_ms", "save_p95_ms", "save_p99_ms", "heartbeat_p50_ms"]),
    ("LAB_E2", "LAB (Linux): backlog / somaxconn, 2,000 logins", ["somaxconn", "backlog", "arrival"],
     ["login_p95_ms", "login_max_ms", "connect_setup_over_900ms", "k_TcpExtListenOverflows", "k_TcpExtListenDrops",
      "k_client_TcpExtTCPSynRetrans", "connect_failures"]),
    ("LAB_E4", "LAB (Linux): TIME_WAIT and tcp_fin_timeout", ["closer", "fin_timeout"],
     ["tw_client_at_end", "tw_server_at_end", "tw_drain_s", "connect_failures", "save_p50_ms"]),
    ("LAB_E6", "LAB (Linux): campus/broadband/mobile with tc netem", ["model"],
     ["campus_save_p95_ms", "broadband_save_p95_ms", "mobile_save_p95_ms", "mobile_paper_p95_ms", "campus_jain",
      "mobile_jain", "mobile_retries", "mobile_failed"]),
    ("LAB_DEADPEER", "LAB (Linux): dead-peer detection", ["detector"], ["detection_s"]),
    ("LAB_E7", "LAB (Linux): SYN flood and SYN cookies", ["flood", "syncookies"],
     ["login_failure_rate", "login_p95_ms", "connect_setup_p99_ms", "connect_setup_over_900ms",
      "k_TcpExtSyncookiesSent", "k_TcpExtListenDrops", "k_TcpExtTCPReqQFullDrop"]),
    ("LAB_NAGLE", "LAB (Linux): TCP_NODELAY x write pattern on a 4 ms RTT link", ["nodelay", "split_writes"],
     ["save_p50_ms", "save_p95_ms", "save_p99_ms"]),
    ("LAB_E8", "LAB (Linux): 1 MB paper download, buffers and congestion control", ["cc", "sndbuf"],
     ["mobile_paper_p50_ms", "mobile_paper_p95_ms", "broadband_paper_p50_ms", "broadband_paper_p95_ms"]),
]


def cell(row, key):
    v = row.get(key, "")
    if v in ("", None):
        return "–"
    ci = row.get(key + "_ci", "")
    try:
        fv = float(v)
        s = f"{fv:,.3f}".rstrip("0").rstrip(".") if abs(fv) < 10 else f"{fv:,.1f}"
        if ci not in ("", None) and float(ci) > 0:
            c = float(ci)
            s += f" ± {c:,.3f}".rstrip("0").rstrip(".") if c < 10 else f" ± {c:,.1f}"
        return s
    except ValueError:
        return str(v)


def main():
    lines = ["# Measured results", "",
             "Every value below is **mean ± 95 % confidence half-width** over the repetitions shown in the "
             "`reps` column (Student-t). Raw data: `results/<EXP>/runs.csv` (one row per run) and "
             "`results/<EXP>/raw/` (per-request CSVs, server metrics, tcp_states, ss/nstat, pcaps).", ""]
    for exp in ("E1",):
        info = os.path.join(RES, exp, "system_info.json")
        if os.path.exists(info):
            lines += ["**Test machine:** `" + json.dumps(json.load(open(info, encoding="utf-8"))) + "`", ""]
    for exp, title, keys, cols in SECTIONS:
        path = os.path.join(RES, exp, "table.csv")
        lines.append(f"## {exp}: {title}")
        lines.append("")
        if not os.path.exists(path):
            lines += ["**PENDING:** not run yet.", ""]
            continue
        rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
        cols = [c for c in cols if any(r.get(c) not in ("", None) for r in rows)]
        lines.append("| " + " | ".join(keys + ["reps"] + cols) + " |")
        lines.append("|" + "---|" * (len(keys) + 1 + len(cols)))
        for r in rows:
            lines.append("| " + " | ".join([str(r.get(k, "")) for k in keys] + [r.get("reps", "")] +
                                           [cell(r, c) for c in cols]) + " |")
        lines.append("")
    with open(os.path.join(RES, "RESULTS.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("wrote results/RESULTS.md")


if __name__ == "__main__":
    main()
