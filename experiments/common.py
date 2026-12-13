"""
experiments/common.py - shared machinery for experiments E1-E8.

Every experiment is a MATRIX of configurations x repetitions:

    for config in configs:            e.g. {"model": "async", "clients": 1000}
        for rep in 1..reps:           each rep uses a different random seed
            start a fresh server (new database)
            run the load generator
            collect: loadgen summary + server metrics + TCP state counts
            append ONE row to results/<EXP>/runs.csv

Then aggregate() writes results/<EXP>/table.csv with mean and 95 % CI per config.

Runs are RESUMABLE: a (config, rep) whose row is already in runs.csv is skipped,
so a long experiment can be stopped and continued.

Everything here is measured: no number is ever typed in by hand.
"""

import csv
import glob
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "loadgen"))
from stats import mean_ci95  # noqa: E402

PY = sys.executable
RESULTS = os.path.join(ROOT, "results")
SERVER_SCRIPTS = {"threaded": "server_threaded.py", "async": "server_async.py"}
IS_LINUX = sys.platform.startswith("linux")


# ---------------------------------------------------------------------- server control
def wait_for_port(host, port, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection((host, port), timeout=1).close()
            return True
        except OSError:
            time.sleep(0.25)
    return False


def start_server(model, port, run_dir, extra=None, new_exam=True, exam_minutes=30, host="127.0.0.1"):
    """Start a server process with its own DB + metrics folder inside run_dir."""
    os.makedirs(run_dir, exist_ok=True)
    db = os.path.join(run_dir, "exam.db")
    cmd = [PY, os.path.join(ROOT, SERVER_SCRIPTS[model]), "--host", host, "--port", str(port),
           "--db-path", db, "--metrics-dir", run_dir, "--new-exam", "1" if new_exam else "0",
           "--exam-minutes", str(exam_minutes), "--log-level", "WARNING"] + [str(x) for x in (extra or [])]
    log = open(os.path.join(run_dir, "server.log"), "a", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
    if not wait_for_port("127.0.0.1" if host == "0.0.0.0" else host, port):
        proc.kill()
        raise RuntimeError(f"server {model} did not start, see {run_dir}/server.log")
    return proc, db


def stop_server(proc, hard=False):
    """hard=True is a CRASH (SIGKILL / TerminateProcess): no cleanup at all."""
    if proc.poll() is None:
        proc.kill() if hard else proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run_loadgen(args, run_dir, timeout=1800):
    out = os.path.join(run_dir, "loadgen")
    cmd = [PY, os.path.join(ROOT, "loadgen", "loadgen.py")] + [str(a) for a in args] + ["--out", out, "--quiet", "1"]
    with open(os.path.join(run_dir, "loadgen.log"), "w", encoding="utf-8") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, cwd=ROOT)
    with open(os.path.join(out, "summary.json"), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------- server metrics
def server_metrics_summary(run_dir):
    """Peak / mean values from the server's per-second metrics CSV."""
    files = sorted(glob.glob(os.path.join(run_dir, "server_metrics_*.csv")))
    if not files:
        return {}
    rows = []
    for path in files:
        with open(path, newline="", encoding="utf-8") as f:
            rows += list(csv.DictReader(f))

    def num(r, k):
        try:
            return float(r[k])
        except (KeyError, ValueError, TypeError):
            return None

    def peak(k):
        vals = [num(r, k) for r in rows if num(r, k) is not None]
        return max(vals) if vals else None

    busy = [r for r in rows if (num(r, "active_connections") or 0) > 0]
    cpu = [num(r, "cpu_percent") for r in busy if num(r, "cpu_percent") is not None]
    last = rows[-1]
    return {
        "srv_peak_connections": peak("active_connections"),
        "srv_peak_threads": peak("threads"),
        "srv_peak_rss_mb": peak("rss_mb"),
        "srv_peak_fds": peak("open_fds"),
        "srv_peak_inflight": peak("inflight"),
        "srv_peak_store_queue": peak("store_queue"),
        "srv_mean_cpu_pct": round(sum(cpu) / len(cpu), 1) if cpu else None,
        "srv_peak_cpu_pct": max(cpu) if cpu else None,
        "srv_commits": num(last, "store_commits"),
        "srv_rejected_connections": num(last, "rejected_connections"),
        "srv_idle_timeouts": num(last, "idle_timeouts"),
        "srv_read_timeouts": num(last, "read_timeouts"),
        "srv_busy_rejections": num(last, "busy_rejections"),
        "srv_rate_limited": num(last, "rate_limited"),
        "srv_requests_total": num(last, "requests_total"),
    }


# ---------------------------------------------------------------------- TCP state counting
def tcp_states(server_port):
    """
    Count TCP sockets by state, split into the SERVER side (local port = server_port)
    and the CLIENT side (remote port = server_port). Uses `ss` on Linux, `netstat` on Windows.
    """
    counts = {"tw_server": 0, "tw_client": 0, "established": 0, "syn_recv": 0}
    if IS_LINUX:
        out = subprocess.run(["ss", "-tan"], capture_output=True, text=True).stdout
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 5:
                continue
            state, local, remote = parts[0], parts[3], parts[4]
            _tally(counts, state, local, remote, server_port)
    else:
        out = subprocess.run(["netstat", "-an", "-p", "tcp"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 4 and parts[0] == "TCP":
                _tally(counts, parts[3], parts[1], parts[2], server_port)
    return counts


def _tally(counts, state, local, remote, port):
    state = state.upper().replace("-", "_")
    local_port = local.rsplit(":", 1)[-1]
    remote_port = remote.rsplit(":", 1)[-1]
    if state in ("TIME_WAIT", "TIMEWAIT"):
        if local_port == str(port):
            counts["tw_server"] += 1
        elif remote_port == str(port):
            counts["tw_client"] += 1
    elif state in ("ESTAB", "ESTABLISHED") and local_port == str(port):
        counts["established"] += 1
    elif state in ("SYN_RECV", "SYN_RECEIVED"):
        counts["syn_recv"] += 1


class StateSampler(threading.Thread):
    """Samples tcp_states() every `interval` s into tcp_states.csv (evidence for E4)."""

    def __init__(self, port, path, interval=1.0):
        super().__init__(daemon=True)
        self.port, self.path, self.interval = port, path, interval
        self.stop_event = threading.Event()
        self.peak = {}

    def run(self):
        t0 = time.time()
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            w = None
            while not self.stop_event.is_set():
                c = tcp_states(self.port)
                if w is None:
                    w = csv.writer(f)
                    w.writerow(["t"] + list(c))
                w.writerow([round(time.time() - t0, 1)] + list(c.values()))
                f.flush()
                for k, v in c.items():
                    self.peak[k] = max(self.peak.get(k, 0), v)
                self.stop_event.wait(self.interval)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=30)


# ---------------------------------------------------------------------- Linux kernel counters
NSTAT_KEYS = ["TcpExtListenOverflows", "TcpExtListenDrops", "TcpExtTCPReqQFullDrop",
              "TcpExtSyncookiesSent", "TcpExtSyncookiesRecv", "TcpRetransSegs", "TcpExtTCPTimeouts",
              "TcpActiveOpens", "TcpPassiveOpens", "TcpAttemptFails", "TcpExtTCPSynRetrans"]


def nstat_snapshot():
    """Absolute kernel TCP counters (Linux only). Diff two snapshots to get per-run values."""
    if not IS_LINUX:
        return {}
    out = subprocess.run(["nstat", "-az"], capture_output=True, text=True).stdout
    values = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in NSTAT_KEYS:
            values[parts[0]] = int(parts[1])
    return values


def nstat_diff(before, after):
    return {"k_" + k: after.get(k, 0) - before.get(k, 0) for k in NSTAT_KEYS if k in after}


def save_ss_evidence(run_dir, tag):
    """ss -s / ss -ti / sockstat snapshots for the report (Linux only)."""
    if not IS_LINUX:
        return
    with open(os.path.join(run_dir, f"ss_{tag}.txt"), "w", encoding="utf-8") as f:
        for cmd in (["ss", "-s"], ["ss", "-tin"], ["cat", "/proc/net/sockstat"]):
            f.write("$ " + " ".join(cmd) + "\n")
            f.write(subprocess.run(cmd, capture_output=True, text=True).stdout[:200000] + "\n")


# ---------------------------------------------------------------------- environment record
def system_info():
    info = {"platform": platform.platform(), "python": sys.version.split()[0],
            "machine": platform.machine(), "processor": platform.processor(), "cpu_count": os.cpu_count()}
    try:
        import psutil
        info["ram_gb"] = round(psutil.virtual_memory().total / 1e9, 1)
    except ImportError:
        pass
    if IS_LINUX:
        for key in ("net.core.somaxconn", "net.ipv4.tcp_max_syn_backlog", "net.ipv4.tcp_syncookies",
                    "net.ipv4.tcp_fin_timeout", "net.ipv4.ip_local_port_range", "net.ipv4.tcp_congestion_control",
                    "net.ipv4.tcp_keepalive_time", "net.ipv4.tcp_syn_retries", "net.ipv4.tcp_tw_reuse"):
            path = "/proc/sys/" + key.replace(".", "/")
            if os.path.exists(path):
                with open(path) as f:
                    info[key] = f.read().strip()
    else:
        out = subprocess.run(["netsh", "int", "ipv4", "show", "dynamicport", "tcp"],
                             capture_output=True, text=True).stdout
        m = re.findall(r":\s*(\d+)", out)
        if len(m) >= 2:
            info["ephemeral_ports"] = f"start {m[0]}, count {m[1]}"
    return info


# ---------------------------------------------------------------------- experiment matrix
def config_key(config):
    return "_".join(f"{k}-{v}" for k, v in config.items())


def run_matrix(exp, configs, reps, run_one, cooldown=0.0):
    """
    run_one(config, rep, run_dir) -> dict of measured values.
    Appends rows to results/<exp>/runs.csv; skips (config, rep) pairs already done.
    """
    exp_dir = os.path.join(RESULTS, exp)
    os.makedirs(exp_dir, exist_ok=True)
    with open(os.path.join(exp_dir, "system_info.json"), "w", encoding="utf-8") as f:
        json.dump(system_info(), f, indent=2)
    runs_path = os.path.join(exp_dir, "runs.csv")
    done = set()
    if os.path.exists(runs_path):
        with open(runs_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                done.add((row["config"], row["rep"]))

    total = len(configs) * reps
    count = 0
    # INTERLEAVED order (rep 1 of every config, then rep 2, ...): if the machine gets slower or faster
    # during a long session (we measured such drift between night and day), every configuration is
    # affected equally instead of biasing the comparison.
    for rep in range(1, reps + 1):
        for config in configs:
            key = config_key(config)
            count += 1
            if (key, str(rep)) in done:
                continue
            run_dir = os.path.join(exp_dir, "raw", key, f"rep{rep}")
            print(f"[{exp}] {count}/{total} {key} rep {rep} ...", flush=True)
            started = time.time()
            try:
                values = run_one(config, rep, run_dir)
                values["status"] = "ok"
            except Exception as exc:                      # record the failure, keep going
                values = {"status": f"error: {exc!r}"[:200]}
            values["duration_s"] = round(time.time() - started, 1)
            row = {"config": key, "rep": rep, **config, **values}
            _append_row(runs_path, row)
            print(f"[{exp}]   -> {values.get('status')} in {values['duration_s']} s", flush=True)
            if cooldown:
                time.sleep(cooldown)
    aggregate(exp)


def _append_row(path, row):
    """Append a row; if new columns appear, rewrite the file with the union of columns."""
    rows = []
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    rows.append({k: ("" if v is None else v) for k, v in row.items()})
    columns = []
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    # Write a temp file and swap it in, so a crash or a full disk mid-write never truncates runs.csv
    # (this happened once: a full disk left E1b/runs.csv empty and its 15 rows had to be re-measured).
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in columns})
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def aggregate(exp):
    """table.csv: for every config, mean and 95 % CI half-width of every numeric column."""
    exp_dir = os.path.join(RESULTS, exp)
    runs_path = os.path.join(exp_dir, "runs.csv")
    if not os.path.exists(runs_path):
        return None
    with open(runs_path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("status") == "ok"]
    if not rows:
        return None
    by_config = {}
    for r in rows:
        by_config.setdefault(r["config"], []).append(r)
    skip = {"config", "rep", "status"}
    columns = [c for c in rows[0] if c not in skip]
    out_rows = []
    for key, group in by_config.items():
        out = {"config": key, "reps": len(group)}
        for c in columns:
            vals = []
            for r in group:
                try:
                    vals.append(float(r[c]))
                except (ValueError, TypeError, KeyError):
                    vals = None
                    break
            if vals is None:
                out[c] = group[0].get(c, "")
                continue
            mean, half = mean_ci95(vals)
            out[c] = round(mean, 3)
            out[c + "_ci"] = round(half, 3)
        out_rows.append(out)
    cols = []
    for r in out_rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with open(os.path.join(exp_dir, "table.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, "") for k in cols})
    return out_rows


def base_parser(description):
    import argparse
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--reps", type=int, default=5)
    p.add_argument("--quick", type=int, default=0, help="1 = tiny version to check the script works")
    p.add_argument("--port", type=int, default=9400)
    return p
