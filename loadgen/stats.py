"""
loadgen/stats.py - statistics shared by the load generator and the experiment scripts.

  percentile()  nearest-rank percentile
  mean_ci95()   mean and 95 % confidence interval using Student's t distribution
                (we only have ~5 repetitions, so the normal 1.96 would be too optimistic)
  jain()        Jain's fairness index  J = (sum x)^2 / (n * sum x^2)
                J = 1.0 -> everyone got exactly the same; J = 1/n -> one client got everything
  summarize_run() reads one run's CSVs and produces the summary dictionary
"""

import csv
import json
import math
import os

# two-sided 95 % critical values of Student's t for df = 1..30 (df > 30 -> ~1.96)
T95 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
       2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
       2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042]


def percentile(values, p):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))
    return s[k]


def mean_ci95(values):
    """Returns (mean, half_width). Report as mean ± half_width."""
    values = [v for v in values if v is not None]
    n = len(values)
    if n == 0:
        return None, None
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    t = T95[n - 2] if n - 1 <= len(T95) else 1.96
    return mean, t * math.sqrt(var / n)


def jain(values):
    values = [v for v in values if v is not None and v > 0]
    if not values:
        return None
    return sum(values) ** 2 / (len(values) * sum(v * v for v in values))


def _read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def summarize_run(out_dir):
    """Summary of one load-generator run (all numbers come from the raw CSVs)."""
    requests = _read_csv(os.path.join(out_dir, "requests.csv"))
    conns = _read_csv(os.path.join(out_dir, "connections.csv"))
    clients = _read_csv(os.path.join(out_dir, "clients.csv"))

    summary = {"clients": len(clients)}
    for msg_type in ("LOGIN", "GET_PAPER", "SAVE", "HEARTBEAT", "SUBMIT"):
        rows = [r for r in requests if r["type"] == msg_type]
        ok = [float(r["latency_ms"]) for r in rows if r["ok"] == "1"]
        key = msg_type.lower()
        summary[f"{key}_count"] = len(rows)
        summary[f"{key}_ok"] = len(ok)
        summary[f"{key}_failed"] = len(rows) - len(ok)
        summary[f"{key}_mean_ms"] = round(sum(ok) / len(ok), 2) if ok else None
        for p in (50, 95, 99):
            v = percentile(ok, p)
            summary[f"{key}_p{p}_ms"] = round(v, 2) if v is not None else None
        summary[f"{key}_max_ms"] = round(max(ok), 2) if ok else None

    summary["connect_attempts"] = len(conns)
    summary["connect_failures"] = sum(1 for c in conns if c["ok"] != "1")
    setups = [float(c["setup_ms"]) for c in conns if c["ok"] == "1"]
    summary["connect_setup_p50_ms"] = round(percentile(setups, 50), 2) if setups else None
    summary["connect_setup_p99_ms"] = round(percentile(setups, 99), 2) if setups else None
    summary["connect_setup_max_ms"] = round(max(setups), 2) if setups else None
    # setups that took >= 900 ms almost always mean a SYN (or SYN-ACK) was retransmitted
    summary["connect_setup_over_900ms"] = sum(1 for s in setups if s >= 900)

    def total(col):
        return sum(int(float(c[col])) for c in clients if c.get(col) not in (None, ""))
    for col in ("reconnects", "resumes", "retries", "busy", "rate_limited", "duplicates",
                "server_timeouts", "timer_problems", "saves_acked"):
        summary[col] = total(col)
    summary["students_logged_in"] = sum(1 for c in clients if c["login_ms"])
    summary["students_submitted"] = sum(1 for c in clients if c["submitted"] == "1")
    summary["students_failed"] = sum(1 for c in clients if c["final_error"])
    login_failed = len(clients) - summary["students_logged_in"]
    summary["login_failure_rate"] = round(login_failed / len(clients), 5) if clients else None

    # Jain's fairness over per-client mean SAVE latency, separately for each network group
    per_client = {}
    for r in requests:
        if r["type"] == "SAVE" and r["ok"] == "1":
            per_client.setdefault((r["group"], r["student"]), []).append(float(r["latency_ms"]))
    groups = sorted({g for g, _ in per_client})
    for g in groups:
        means = [sum(v) / len(v) for (gg, _), v in per_client.items() if gg == g]
        summary[f"jain_save_{g}"] = round(jain(means), 4) if means else None
        lat = [x for (gg, _), v in per_client.items() if gg == g for x in v]
        summary[f"save_p95_ms_{g}"] = round(percentile(lat, 95), 2) if lat else None
    all_means = [sum(v) / len(v) for v in per_client.values()]
    summary["jain_save_all"] = round(jain(all_means), 4) if all_means else None

    silent = [float(c["silent_detect_s"]) for c in clients if c.get("silent_detect_s")]
    if silent:
        summary["silent_detect_mean_s"] = round(sum(silent) / len(silent), 2)
        summary["silent_detect_max_s"] = round(max(silent), 2)

    verify_path = os.path.join(out_dir, "verify.json")
    if os.path.exists(verify_path):
        with open(verify_path, encoding="utf-8") as f:
            summary.update(json.load(f))
    return summary
