"""
metrics.py - server-side counters and latency statistics (requirement F9).

Every `interval` seconds one row is appended to
    results/server_metrics_<model>_<tag>_<time>.csv
with connection counts, request counts, latency percentiles for the last
interval, store queue length, CPU % and memory. These CSVs are the raw data
for the graphs in Phases 5-6.

CPU % is measured with the standard library: time.process_time() is the CPU
time used by this process, so
    cpu% = (CPU seconds used in the interval) / (wall seconds in the interval) * 100
(can exceed 100 % on several cores; Python's GIL usually keeps it near 100 %).
Memory/FDs: from psutil if installed, otherwise /proc on Linux (blank on Windows).
"""

import csv
import os
import threading
import time

TRACKED_TYPES = ("LOGIN", "GET_PAPER", "SAVE", "HEARTBEAT", "SUBMIT", "RESUME")


def percentile(sorted_values, p):
    """p in [0,100]; nearest-rank method on an already sorted list."""
    if not sorted_values:
        return ""
    index = min(len(sorted_values) - 1, max(0, int(round(p / 100 * len(sorted_values) + 0.5)) - 1))
    return round(sorted_values[index], 3)


def memory_and_fds():
    """Returns (rss_mb, open_fds) or blanks if not available on this OS."""
    try:
        import psutil
        proc = psutil.Process()
        fds = proc.num_fds() if hasattr(proc, "num_fds") else proc.num_handles()
        return round(proc.memory_info().rss / 1e6, 1), fds
    except ImportError:
        pass
    if os.path.exists("/proc/self/statm"):
        with open("/proc/self/statm") as f:
            rss_pages = int(f.read().split()[1])
        return round(rss_pages * os.sysconf("SC_PAGE_SIZE") / 1e6, 1), len(os.listdir("/proc/self/fd"))
    return "", ""


class Metrics:
    """Thread-safe counters and per-interval latency lists, written to a CSV every second."""
    def __init__(self):
        """Start with empty counters and latency lists."""
        self.lock = threading.Lock()
        self.counters = {}                 # name -> total since start
        self.latencies = {t: [] for t in TRACKED_TYPES}   # ms, only for the current interval
        self.gauges = None                 # function returning a dict of current values
        self.started = time.time()
        self._stop = threading.Event()
        self.path = None

    def inc(self, name: str, amount: int = 1):
        """Add to a named counter (e.g. 'accepted', 'busy_rejections')."""
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + amount

    def observe(self, msg_type: str, latency_ms: float):
        """Record how long one request of this type took (milliseconds)."""
        with self.lock:
            if msg_type in self.latencies:
                self.latencies[msg_type].append(latency_ms)
            self.counters["requests_total"] = self.counters.get("requests_total", 0) + 1

    def get(self, name: str) -> int:
        """Current value of a counter."""
        with self.lock:
            return self.counters.get(name, 0)

    # ---------------- CSV reporter ----------------
    def start_reporter(self, folder: str, model: str, tag: str, interval: float, gauges):
        """Start a background thread that appends one CSV row per interval; returns the file path."""
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        name = f"server_metrics_{model}_{tag + '_' if tag else ''}{stamp}.csv"
        self.path = os.path.join(folder, name)
        self.gauges = gauges
        thread = threading.Thread(target=self._report_loop, args=(interval,), name="metrics", daemon=True)
        thread.start()
        return self.path

    def stop(self):
        """Ask the reporter thread to stop."""
        self._stop.set()

    def _report_loop(self, interval):
        """Every interval: write counters, latency percentiles, CPU, memory and open files to the CSV."""
        counter_names = ["accepted", "rejected_connections", "closed", "idle_timeouts", "read_timeouts",
                         "protocol_errors", "requests_total", "errors_sent", "busy_rejections",
                         "rate_limited", "saves_stored", "saves_duplicate", "store_failures"]
        lat_cols = [f"{t.lower()}_{x}" for t in TRACKED_TYPES for x in ("n", "p50_ms", "p95_ms", "p99_ms")]
        first_gauges = self.gauges()
        header = (["time", "uptime_s"] + list(first_gauges) + counter_names + lat_cols
                  + ["cpu_percent", "rss_mb", "open_fds"])
        last_wall, last_cpu = time.monotonic(), time.process_time()
        with open(self.path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            while not self._stop.wait(interval):
                with self.lock:
                    samples = {t: sorted(v) for t, v in self.latencies.items()}
                    for t in self.latencies:
                        self.latencies[t] = []
                    counters = dict(self.counters)
                wall, cpu = time.monotonic(), time.process_time()
                cpu_percent = round((cpu - last_cpu) / max(1e-9, wall - last_wall) * 100, 1)
                last_wall, last_cpu = wall, cpu
                rss, fds = memory_and_fds()
                row = [time.strftime("%H:%M:%S"), round(time.time() - self.started, 1)]
                row += list(self.gauges().values())
                row += [counters.get(n, 0) for n in counter_names]
                for t in TRACKED_TYPES:
                    s = samples[t]
                    row += [len(s), percentile(s, 50), percentile(s, 95), percentile(s, 99)]
                row += [cpu_percent, rss, fds]
                writer.writerow(row)
                f.flush()
