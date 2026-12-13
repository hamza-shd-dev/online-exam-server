"""
experiments/plot_results.py - turns results/<EXP>/table.csv (mean ± 95 % CI) and raw logs
into PNG figures in results/figures/. Missing experiments are skipped (not faked).

Run:  python experiments/plot_results.py
"""
import csv
import glob
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "results")
FIG = os.path.join(RES, "figures")
COLORS = ["#2a6f97", "#e07a1f", "#4c956c", "#9d4edd", "#c1121f", "#6c757d"]


def table(exp):
    path = os.path.join(RES, exp, "table.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def num(row, key):
    try:
        return float(row.get(key, ""))
    except ValueError:
        return None


def save(fig, name):
    os.makedirs(FIG, exist_ok=True)
    fig.tight_layout()
    fig.savefig(os.path.join(FIG, name), dpi=140)
    plt.close(fig)
    print("wrote", name)


def bars(rows, label_fn, metrics, title, ylabel, name, log=False):
    """Grouped bar chart: one group per row (config), one bar per metric, CI as error bars."""
    if not rows:
        return
    fig, ax = plt.subplots(figsize=(max(6, 1.3 * len(rows)), 4))
    width = 0.8 / len(metrics)
    for j, (key, legend) in enumerate(metrics):
        xs = [i + j * width for i in range(len(rows))]
        ys = [num(r, key) or 0 for r in rows]
        err = [num(r, key + "_ci") or 0 for r in rows]
        ax.bar(xs, ys, width, yerr=err, capsize=3, label=legend, color=COLORS[j % len(COLORS)])
    ax.set_xticks([i + width * (len(metrics) - 1) / 2 for i in range(len(rows))])
    ax.set_xticklabels([label_fn(r) for r in rows], rotation=20, ha="right", fontsize=8)
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=10)
    if log:
        ax.set_yscale("log")
    ax.grid(axis="y", alpha=0.3)
    if len(metrics) > 1:
        ax.legend(fontsize=8)
    save(fig, name)


def e1():
    rows = table("E1")
    if not rows:
        return
    for metric, ylabel, name in (("save_p99_ms", "SAVE p99 latency (ms)", "e1_save_p99.png"),
                                 ("save_p50_ms", "SAVE median latency (ms)", "e1_save_p50.png"),
                                 ("srv_peak_rss_mb", "server peak memory RSS (MB)", "e1_memory.png"),
                                 ("srv_mean_cpu_pct", "server mean CPU (%)", "e1_cpu.png"),
                                 ("srv_peak_threads", "server peak threads", "e1_threads.png"),
                                 ("submit_p99_ms", "SUBMIT p99 latency (ms)", "e1_submit_p99.png")):
        fig, ax = plt.subplots(figsize=(6, 4))
        for i, model in enumerate(("threaded", "async")):
            pts = sorted((num(r, "clients"), num(r, metric), num(r, metric + "_ci") or 0)
                         for r in rows if r.get("model") == model and num(r, metric) is not None)
            if pts:
                ax.errorbar([p[0] for p in pts], [p[1] for p in pts], yerr=[p[2] for p in pts],
                            marker="o", capsize=3, label=model, color=COLORS[i])
        ax.set_xlabel("simultaneous students")
        ax.set_ylabel(ylabel)
        ax.set_title(f"E1: {ylabel} vs load (mean ± 95% CI)", fontsize=10)
        ax.grid(alpha=0.3)
        ax.legend()
        save(fig, name)


def cdf_setup_times(exp, pattern, name, title):
    """CDF of TCP connect setup times from raw connections.csv (shows SYN retransmission steps)."""
    fig, ax = plt.subplots(figsize=(6.5, 4))
    plotted = False
    for i, run in enumerate(sorted(glob.glob(os.path.join(RES, exp, "raw", pattern, "rep1")))):
        path = os.path.join(run, "loadgen", "connections.csv")
        if not os.path.exists(path):
            continue
        vals = sorted(float(r["setup_ms"]) / 1000 for r in csv.DictReader(open(path, encoding="utf-8"))
                      if r["ok"] == "1")
        if not vals:
            continue
        ys = [(k + 1) / len(vals) for k in range(len(vals))]
        ax.plot(vals, ys, label=os.path.basename(os.path.dirname(run)), color=COLORS[i % len(COLORS)])
        plotted = True
    if not plotted:
        plt.close(fig)
        return
    ax.set_xscale("symlog", linthresh=0.01)
    ax.set_xlabel("TCP connection setup time (s)")
    ax.set_ylabel("fraction of connections")
    ax.set_title(title, fontsize=10)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=7)
    save(fig, name)


def e4_timeline():
    fig, ax = plt.subplots(figsize=(7, 4))
    plotted = False
    for i, mode in enumerate(("mode-persistent", "mode-per_request", "mode-per_request_srvclose")):
        path = os.path.join(RES, "E4", "raw", mode, "rep1", "tcp_states.csv")
        if not os.path.exists(path):
            continue
        rows = list(csv.DictReader(open(path, encoding="utf-8")))
        t = [float(r["t"]) for r in rows]
        ax.plot(t, [int(r["tw_client"]) for r in rows], color=COLORS[i], label=f"{mode[5:]}: client side")
        ax.plot(t, [int(r["tw_server"]) for r in rows], color=COLORS[i], ls="--", label=f"{mode[5:]}: server side")
        plotted = True
    if not plotted:
        plt.close(fig)
        return
    ax.set_xlabel("time since run start (s)")
    ax.set_ylabel("sockets in TIME_WAIT")
    ax.set_title("E4: TIME_WAIT accumulation (netstat, sampled every second)", fontsize=10)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=7)
    save(fig, "e4_timewait_timeline.png")


def main():
    e1()
    bars(table("E2"), lambda r: f"{r['arrival']}/{r['window']}s b={r['backlog']}",
         [("login_p95_ms", "login p95"), ("login_max_ms", "login max")],
         "E2: login latency during the burst (ms)", "ms", "e2_login.png", log=True)
    bars(table("E2"), lambda r: f"{r['arrival']}/{r['window']}s b={r['backlog']}",
         [("connect_setup_over_900ms", "setups >= 0.9 s (SYN retransmitted)")],
         "E2: connections that needed a SYN retransmission", "connections", "e2_syn_retrans.png")
    cdf_setup_times("E2", "*", "e2_setup_cdf.png", "E2: TCP setup time CDF (rep 1 of each config)")
    bars(table("E3"), lambda r: f"{r['durability']} nodelay={r['nodelay']}",
         [("submit_p50_ms", "p50"), ("submit_p95_ms", "p95"), ("submit_p99_ms", "p99")],
         "E3: SUBMIT latency in the deadline spike (ms)", "ms", "e3_submit.png", log=True)
    bars(table("E3"), lambda r: f"{r['durability']} nodelay={r['nodelay']}",
         [("spike_all_acked_within_s", "all ACKed within (s)")],
         "E3: time until every submission was acknowledged", "s", "e3_all_acked.png")
    bars(table("E4"), lambda r: r["mode"], [("peak_tw_client", "client side"), ("peak_tw_server", "server side")],
         "E4: peak TIME_WAIT sockets", "sockets", "e4_peak_tw.png")
    bars(table("E4"), lambda r: r["mode"], [("connect_failures", "connect failures")],
         "E4: connection failures (ephemeral port exhaustion)", "count", "e4_failures.png")
    bars(table("E4"), lambda r: r["mode"], [("save_p50_ms", "p50"), ("save_p99_ms", "p99")],
         "E4: SAVE latency, persistent vs per-request", "ms", "e4_latency.png")
    e4_timeline()
    bars(table("E5"), lambda r: r["model"], [("recovery_p50_s", "50 %"), ("recovery_p95_s", "95 %"),
                                            ("recovery_p100_s", "100 %")],
         "E5: time after restart until students reconnected", "s", "e5_recovery.png")
    rows = table("E6")
    bars(rows, lambda r: f"idle={r['idle_timeout']}s",
         [("save_p95_ms_campus", "campus"), ("save_p95_ms_broadband", "broadband"), ("save_p95_ms_mobile", "mobile")],
         "E6: SAVE p95 per network group (app-level delay emulation)", "ms", "e6_groups.png")
    bars(rows, lambda r: f"idle={r['idle_timeout']}s", [("silent_detect_mean_s", "mean"), ("silent_detect_max_s", "max")],
         "E6: time for the server to drop a silent client", "s", "e6_silent.png")
    bars(table("E7"), lambda r: r["case"], [("login_failure_rate", "login failure rate")],
         "E7: legitimate students that could not log in", "fraction", "e7_failure_rate.png")
    bars(table("E7"), lambda r: r["case"], [("login_p95_ms", "p95"), ("login_max_ms", "max")],
         "E7: legitimate login latency", "ms", "e7_login.png", log=True)
    bars(table("E8"), lambda r: f"nodelay={r['nodelay']} split={r['split_writes']}",
         [("save_p50_ms", "p50"), ("save_p99_ms", "p99")], "E8: SAVE latency, Nagle x write pattern", "ms",
         "e8_nagle.png", log=True)
    # ---- lab (Linux kernel) experiments ----
    bars(table("LAB_E2"), lambda r: f"somax={r['somaxconn']} b={r['backlog']} {r['arrival']}",
         [("k_TcpExtListenOverflows", "ListenOverflows"), ("k_TcpExtListenDrops", "ListenDrops"),
          ("k_client_TcpExtTCPSynRetrans", "client SYN retrans")],
         "LAB E2: kernel counters during 2,000 logins (nstat)", "count", "lab_e2_counters.png")
    bars(table("LAB_E2"), lambda r: f"somax={r['somaxconn']} b={r['backlog']} {r['arrival']}",
         [("login_p95_ms", "p95"), ("login_max_ms", "max")], "LAB E2: login latency", "ms", "lab_e2_login.png",
         log=True)
    cdf_setup_times("LAB_E2", "*", "lab_e2_setup_cdf.png", "LAB E2: TCP setup time CDF (Linux, rep 1)")
    bars(table("LAB_E4"), lambda r: f"{r['closer']} closes, fin_timeout={r['fin_timeout']}",
         [("tw_drain_s", "TIME_WAIT lifetime (s)")], "LAB E4: does tcp_fin_timeout shorten TIME_WAIT?", "s",
         "lab_e4_fin_timeout.png")
    bars(table("LAB_E6"), lambda r: r["model"],
         [("campus_save_p95_ms", "campus"), ("broadband_save_p95_ms", "broadband"), ("mobile_save_p95_ms", "mobile")],
         "LAB E6: SAVE p95 per group (tc netem)", "ms", "lab_e6_groups.png")
    bars(table("LAB_E6"), lambda r: r["model"],
         [("campus_paper_p95_ms", "campus"), ("broadband_paper_p95_ms", "broadband"), ("mobile_paper_p95_ms", "mobile")],
         "LAB E6: paper download p95 per group", "ms", "lab_e6_paper.png", log=True)
    bars(table("LAB_DEADPEER"), lambda r: r["detector"], [("detection_s", "detection time")],
         "LAB: dead-peer detection, heartbeat vs TCP keep-alive", "s", "lab_deadpeer.png")
    bars(table("LAB_E7"), lambda r: f"flood={r['flood']} cookies={r['syncookies']}",
         [("login_failure_rate", "login failure rate")], "LAB E7: SYN flood vs legitimate logins", "fraction",
         "lab_e7_failures.png")
    bars(table("LAB_E7"), lambda r: f"flood={r['flood']} cookies={r['syncookies']}",
         [("connect_setup_p50_ms", "setup p50"), ("connect_setup_p99_ms", "setup p99")],
         "LAB E7: connection setup time under SYN flood", "ms", "lab_e7_setup.png", log=True)
    bars(table("LAB_NAGLE"), lambda r: f"nodelay={r['nodelay']} split={r['split_writes']}",
         [("save_p50_ms", "p50"), ("save_p99_ms", "p99")], "LAB: SAVE latency, Nagle x write pattern (Linux, 4 ms RTT)",
         "ms", "lab_nagle.png", log=True)
    bars(table("LAB_E8"), lambda r: f"{r['cc']} sndbuf={r['sndbuf'] or 'auto'}",
         [("mobile_paper_p50_ms", "mobile p50"), ("mobile_paper_p95_ms", "mobile p95"),
          ("broadband_paper_p50_ms", "broadband p50")],
         "LAB E8: 1 MB paper download time", "ms", "lab_e8_paper.png")


if __name__ == "__main__":
    sys.exit(main())
