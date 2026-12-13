"""
labnet/lab.py - runs the Linux-kernel experiments inside the ISOLATED Docker lab.

Topology (assignment section 3.2), network 10.77.0.0/24, internal (no outside access):

    campus    10.77.0.21  (NAT-ed lab: many students, ONE address)  100 Mbit/s, 2 ms
    broadband 10.77.0.22                                             10 Mbit/s, 15 ms, 0.1 % loss
    mobile    10.77.0.23                                              2 Mbit/s, 60±20 ms, 2 % loss
    attacker  10.77.0.66  (E7 only)
         \\        |        /
          [ docker bridge "examnet" ]  ==  server 10.77.0.10

tc netem shapes BOTH directions:
  * client egress  : netem delay/jitter/loss + rate on the client container's eth0
  * server egress  : HTB class per client address (rate) with a netem child (delay/loss)

Commands (run on the host, from the project folder; Docker Desktop or Docker Engine needed):
    python labnet/lab.py up                 build + start the lab
    python labnet/lab.py check              show kernel settings, netem, connectivity
    python labnet/lab.py e2 | e4 | e6 | e7 | e8 [--reps N]
    python labnet/lab.py all --reps 3
    python labnet/lab.py down
Results go to results/LAB_E*/ (runs.csv, table.csv, raw/... with ss/nstat/pcap evidence).
"""

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "experiments"))
sys.path.insert(0, os.path.join(ROOT, "loadgen"))
from common import run_matrix, server_metrics_summary  # noqa: E402

COMPOSE = ["docker", "compose", "-f", os.path.join(HERE, "docker-compose.yml")]
SERVER_IP = "10.77.0.10"
PORT = 9000
CLIENT_IPS = {"campus": "10.77.0.21", "broadband": "10.77.0.22", "mobile": "10.77.0.23"}
PROFILES = {   # rate, one-way delay, jitter, loss  (assignment table 3.2)
    "campus":    {"rate": "100mbit", "delay": "2ms",  "jitter": "0ms",  "loss": "0%"},
    "broadband": {"rate": "10mbit",  "delay": "15ms", "jitter": "0ms",  "loss": "0.1%"},
    "mobile":    {"rate": "2mbit",   "delay": "60ms", "jitter": "20ms", "loss": "2%"},
}
DEFAULT_ENV = {"SOMAXCONN": "4096", "SYN_BACKLOG": "4096", "SYNCOOKIES": "1", "CC": "cubic", "FIN_TIMEOUT": "60",
               "NO_METRICS": "0"}
_current_env = {}


# ---------------------------------------------------------------------- docker helpers
def sh(cmd, check=True, capture=True, timeout=None, env=None):
    full_env = dict(os.environ, **(env or {}))
    r = subprocess.run(cmd, capture_output=capture, text=True, timeout=timeout, env=full_env, cwd=ROOT)
    if check and r.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{r.stdout}\n{r.stderr}")
    return r.stdout if capture else ""


def ex(service, command, detach=False, check=True, timeout=None):
    """Run a shell command inside a lab container."""
    cmd = COMPOSE + ["exec", "-T"] + (["-d"] if detach else []) + [service, "sh", "-c", command]
    return sh(cmd, check=check, timeout=timeout)


def up(env=None, build=False):
    """(Re)create the containers with the given kernel settings (sysctls are fixed at creation)."""
    global _current_env
    wanted = dict(DEFAULT_ENV, **(env or {}))
    if wanted == _current_env and not build:
        return
    args = COMPOSE + ["up", "-d", "--force-recreate"] + (["--build"] if build else [])
    sh(args, env=wanted, timeout=1800)
    _current_env = wanted
    time.sleep(2)


def down():
    sh(COMPOSE + ["down"], check=False)


def netem(enabled=True, cut=None):
    """Apply the path profiles. cut='mobile' -> 100 % loss on that client (simulates a dead peer)."""
    for name, ip in CLIENT_IPS.items():
        ex(name, "tc qdisc del dev eth0 root 2>/dev/null; true")
        if enabled:
            p = PROFILES[name]
            loss = "100%" if cut == name else p["loss"]
            jitter = f" {p['jitter']} distribution normal" if p["jitter"] != "0ms" else ""
            ex(name, f"tc qdisc add dev eth0 root netem delay {p['delay']}{jitter} loss {loss} rate {p['rate']} limit 100000")
    ex("server", "tc qdisc del dev eth0 root 2>/dev/null; true")
    if not enabled:
        return
    cmds = ["tc qdisc add dev eth0 root handle 1: htb default 99",
            "tc class add dev eth0 parent 1: classid 1:99 htb rate 10gbit"]
    for i, (name, ip) in enumerate(CLIENT_IPS.items(), start=1):
        p = PROFILES[name]
        jitter = f" {p['jitter']} distribution normal" if p["jitter"] != "0ms" else ""
        loss = "100%" if cut == name else p["loss"]
        cmds += [f"tc class add dev eth0 parent 1: classid 1:{i}0 htb rate {p['rate']}",
                 f"tc qdisc add dev eth0 parent 1:{i}0 handle {i}0: netem delay {p['delay']}{jitter} loss {loss} limit 100000",
                 f"tc filter add dev eth0 protocol ip parent 1: prio 1 u32 match ip dst {ip}/32 flowid 1:{i}0"]
    ex("server", " && ".join(cmds))


def kernel_settings(service="server"):
    keys = ["net.core.somaxconn", "net.ipv4.tcp_max_syn_backlog", "net.ipv4.tcp_syncookies",
            "net.ipv4.tcp_congestion_control", "net.ipv4.tcp_fin_timeout", "net.ipv4.tcp_syn_retries",
            "net.ipv4.tcp_synack_retries", "net.ipv4.tcp_keepalive_time", "net.ipv4.ip_local_port_range",
            "net.ipv4.tcp_available_congestion_control"]
    out = ex(service, "for k in " + " ".join(k.replace(".", "/") for k in keys) +
             "; do printf '%s=' $k; cat /proc/sys/$k; done; uname -r", check=False)
    return out.strip()


def nstat(service="server"):
    out = ex(service, "nstat -az", check=False)
    values = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            values[parts[0]] = int(parts[1])
    return values


def nstat_delta(before, after, keys):
    return {"k_" + k: after.get(k, 0) - before.get(k, 0) for k in keys}


def start_server(model, run_dir_rel, extra=""):
    ex("server", "pkill -f 'server_(threaded|async).py' ; true", check=False)
    time.sleep(0.5)
    ex("server", f"mkdir -p {run_dir_rel} && python server_{model}.py --host 0.0.0.0 --port {PORT} "
                 f"--db-path /tmp/exam.db --new-exam 1 --metrics-dir {run_dir_rel} --log-level WARNING {extra} "
                 f"> {run_dir_rel}/server.log 2>&1", detach=True)
    ex("campus", f"python -c \"import socket,time\nfor i in range(120):\n  try:\n    socket.create_connection(('{SERVER_IP}',{PORT}),1).close(); break\n  except OSError: time.sleep(0.5)\"",
       timeout=120)


def stop_server():
    ex("server", "pkill -f 'server_(threaded|async).py' ; true", check=False)
    time.sleep(1)


def loadgen(service, args, out_rel, detach=False):
    cmd = f"python loadgen/loadgen.py --host {SERVER_IP} --port {PORT} {args} --out {out_rel} --quiet 1"
    return ex(service, cmd, detach=detach, timeout=1800)


def load_summary(out_rel):
    with open(os.path.join(ROOT, out_rel, "summary.json"), encoding="utf-8") as f:
        return json.load(f)


def wait_loadgens(services, limit=600):
    """Wait until no loadgen.py runs in the given containers (never longer than `limit` seconds)."""
    start = time.time()
    while time.time() - start < limit:
        if not any("loadgen.py" in ex(s, "ps aux", check=False) for s in services):
            return
        time.sleep(3)
    for s in services:
        ex(s, "pkill -f loadgen.py; true", check=False)
    raise RuntimeError(f"load generators still running after {limit} s")


def rel(run_dir):
    return os.path.relpath(run_dir, ROOT).replace("\\", "/")


def save_text(run_dir, name, text):
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, name), "w", encoding="utf-8") as f:
        f.write(text)


# ---------------------------------------------------------------------- LAB E2: backlog / somaxconn / SYN retransmissions
def lab_e2(reps):
    """2,000 logins from the campus host: burst vs 10 s; somaxconn 128 vs 4096; backlog 128 vs 4096."""
    keys = ["TcpExtListenOverflows", "TcpExtListenDrops", "TcpExtTCPReqQFullDrop", "TcpExtSyncookiesSent",
            "TcpPassiveOpens"]
    configs = [{"somaxconn": s, "backlog": b, "arrival": a}
               for s in (128, 4096) for b in (128, 4096) for a in ("burst", "uniform10")
               if not (s == 128 and b == 4096)]           # backlog is capped by somaxconn anyway

    def run_one(cfg, rep, run_dir):
        up({"SOMAXCONN": str(cfg["somaxconn"]), "SYN_BACKLOG": "4096"})
        netem(False)
        r = rel(run_dir)
        start_server("threaded", r, f"--backlog {cfg['backlog']} --login-burst-per-ip 100000 "
                                    f"--login-rate-per-ip 100000 --max-unauth-per-ip 100000")
        before_srv, before_cli = nstat("server"), nstat("campus")
        ex("campus", f"mkdir -p {r} && (timeout 40 tcpdump -i eth0 -s 96 -w {r}/syn.pcap "
                     f"'tcp[tcpflags] & tcp-syn != 0' >/dev/null 2>&1 &)", check=False)
        window = 0.001 if cfg["arrival"] == "burst" else 10
        arrival = "burst" if cfg["arrival"] == "burst" else "uniform"
        loadgen("campus", f"--students 2000 --processes 2 --arrival {arrival} --arrival-window {window} "
                          f"--save-interval 1000 --heartbeat-interval 1000 --get-paper 0 --final-save 0 "
                          f"--submit-after {window + 25} --spike-window 3 --seed {rep}", f"{r}/loadgen")
        save_text(run_dir, "ss_server.txt", ex("server", "ss -s; ss -ltn", check=False))
        after_srv, after_cli = nstat("server"), nstat("campus")
        stop_server()
        s = load_summary(f"{r}/loadgen")
        out = {k: s.get(k) for k in ("login_p50_ms", "login_p95_ms", "login_p99_ms", "login_max_ms",
                                     "connect_attempts", "connect_failures", "connect_setup_p50_ms",
                                     "connect_setup_p99_ms", "connect_setup_max_ms", "connect_setup_over_900ms",
                                     "login_failure_rate", "students_failed")}
        out.update(nstat_delta(before_srv, after_srv, keys))
        out["k_client_TcpExtTCPSynRetrans"] = after_cli.get("TcpExtTCPSynRetrans", 0) - before_cli.get("TcpExtTCPSynRetrans", 0)
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("LAB_E2", configs, reps, run_one)


# ---------------------------------------------------------------------- LAB E4: TIME_WAIT on Linux, tcp_fin_timeout myth
def lab_e4(reps):
    """Per-request connections from campus; who closes first; does tcp_fin_timeout shorten TIME_WAIT?"""
    configs = [{"closer": c, "fin_timeout": f} for c in ("client", "server") for f in (60, 10)]

    def tw_count(service):
        out = ex(service, f"ss -tan state time-wait '( sport = :{PORT} or dport = :{PORT} )' | tail -n +2 | wc -l",
                 check=False)
        return int(out.strip() or 0)

    def run_one(cfg, rep, run_dir):
        up({"FIN_TIMEOUT": str(cfg["fin_timeout"])})
        netem(False)
        r = rel(run_dir)
        start_server("threaded", r)
        extra = "--server-closes 1" if cfg["closer"] == "server" else ""
        loadgen("campus", f"--students 200 --mode per-request {extra} --arrival uniform --arrival-window 2 "
                          f"--save-interval 0.5 --heartbeat-interval 1000 --get-paper 0 --submit-after 30 "
                          f"--spike-window 1 --max-retries 3 --seed {rep}", f"{r}/loadgen")
        t_end = time.time()
        peak_cli, peak_srv = tw_count("campus"), tw_count("server")
        save_text(run_dir, "ss_timewait.txt", ex("campus", "ss -s", check=False) + ex("server", "ss -s", check=False))
        drain = None
        while time.time() - t_end < 200:
            if tw_count("campus") + tw_count("server") == 0:
                drain = round(time.time() - t_end, 1)
                break
            time.sleep(2)
        stop_server()
        s = load_summary(f"{r}/loadgen")
        return {"tw_client_at_end": peak_cli, "tw_server_at_end": peak_srv, "tw_drain_s": drain,
                "connect_attempts": s.get("connect_attempts"), "connect_failures": s.get("connect_failures"),
                "save_p50_ms": s.get("save_p50_ms"), "save_p99_ms": s.get("save_p99_ms")}

    run_matrix("LAB_E4", configs, reps, run_one)


# ---------------------------------------------------------------------- LAB E6: heterogeneous + dead peer detection
def lab_e6(reps):
    """1,000 students split 50/30/20 over campus/broadband/mobile with real netem, then dead-peer tests."""
    configs = [{"model": m} for m in ("threaded", "async")]
    shares = {"campus": 500, "broadband": 300, "mobile": 200}

    def run_one(cfg, rep, run_dir):
        up({})
        netem(True)
        r = rel(run_dir)
        start_server(cfg["model"], r, "--durability unsafe")     # isolate network effects (see lab_nagle)
        start_ids = {"campus": 1, "broadband": 501, "mobile": 801}
        for name, count in shares.items():
            loadgen(name, f"--students {count} --start-id {start_ids[name]} --group {name} --arrival uniform "
                          f"--arrival-window 20 --save-interval 10 --heartbeat-interval 10 --submit-after 80 "
                          f"--seed {rep} --t0 0", f"{r}/{name}", detach=True)
        time.sleep(30)
        save_text(run_dir, "ss_ti_server.txt", ex("server", "ss -tin", check=False))   # cwnd / rtt / retrans per conn
        wait_loadgens(["campus", "broadband", "mobile"])
        stop_server()
        out = {}
        for name in shares:
            s = load_summary(f"{r}/{name}")
            out[f"{name}_save_p50_ms"] = s.get("save_p50_ms")
            out[f"{name}_save_p95_ms"] = s.get("save_p95_ms")
            out[f"{name}_paper_p95_ms"] = s.get("get_paper_p95_ms")
            out[f"{name}_login_p95_ms"] = s.get("login_p95_ms")
            out[f"{name}_jain"] = s.get(f"jain_save_{name}")
            out[f"{name}_failed"] = s.get("students_failed")
            out[f"{name}_retries"] = s.get("retries")
        out.update(server_metrics_summary(run_dir))
        return out

    run_matrix("LAB_E6", configs, reps, run_one)


def lab_deadpeer(reps):
    """
    Dead-peer detection: a mobile client logs in, then its link is CUT (netem loss 100 %),
    so no FIN/RST ever reaches the server (a half-open connection). We measure how long the
    server keeps the connection:
       heartbeat : app idle timeout 30 s, keep-alive effectively off (idle 7200 s)
       keepalive : app idle timeout 600 s, TCP keep-alive idle 10 s, intvl 5 s, cnt 3 (-> ~25 s)
    """
    configs = [{"detector": d} for d in ("heartbeat", "keepalive")]

    def run_one(cfg, rep, run_dir):
        up({})
        netem(True)
        r = rel(run_dir)
        extra = ("--idle-timeout 30 --keepalive-idle 7200" if cfg["detector"] == "heartbeat"
                 else "--idle-timeout 600 --keepalive-idle 10 --keepalive-interval 5 --keepalive-count 3")
        start_server("threaded", r, extra)
        # one mobile student logs in and then just sits there with the socket open
        ex("mobile", f"python -c \"import sys,time; sys.path.insert(0,'.'); from client import ExamClient; "
                     f"c=ExamClient('{SERVER_IP}',{PORT},'S0900'); c.login(); time.sleep(600)\"", detach=True)
        established = lambda: int(ex("server", f"ss -tn state established '( sport = :{PORT} )' | tail -n +2 | wc -l",
                                     check=False).strip() or 0)
        t_wait = time.time()
        while established() < 1:
            if time.time() - t_wait > 30:
                raise RuntimeError("client did not connect")
            time.sleep(0.2)
        seen_at = time.time()
        time.sleep(1.0)                                # let the LOGIN exchange finish (last data)
        netem(True, cut="mobile")                      # pull the plug: no FIN, no RST
        cut_at = time.time()
        detected = None
        while time.time() - cut_at < 200:
            if established() == 0:
                detected = round(time.time() - cut_at, 1)
                break
            time.sleep(0.5)
        ex("mobile", "pkill -f ExamClient; true", check=False)
        netem(True)
        stop_server()
        # timers start at the LAST DATA exchanged (the login), so also report time since then
        return {"detection_s": detected,
                "detection_since_last_data_s": round(detected + (cut_at - seen_at), 1) if detected else None}

    run_matrix("LAB_DEADPEER", configs, reps, run_one)


# ---------------------------------------------------------------------- LAB E7: SYN flood (isolated lab only!)
def lab_e7(reps):
    """
    hping3 sends spoofed SYNs (2 x 10,000/s) from the attacker container to the server ONLY inside examnet.
    tcp_max_syn_backlog is small (256) so the SYN queue overflows quickly.
    Compare SYN cookies off/on; legitimate campus students log in during the flood.
    """
    configs = [{"syncookies": c, "flood": f} for f in (0, 1) for c in (0, 1) if not (f == 0 and c == 0)]

    def run_one(cfg, rep, run_dir):
        # NO_METRICS=1: the kernel does not remember earlier peers. Otherwise Linux keeps accepting SYNs from
        # "proven" addresses (seen before) while the SYN queue is 3/4 full, and the NAT-ed campus address is
        # proven by its very first connection (observed in our first run; see report section 8).
        up({"SYNCOOKIES": str(cfg["syncookies"]), "SYN_BACKLOG": "256", "SOMAXCONN": "4096", "NO_METRICS": "1"})
        netem(False)
        r = rel(run_dir)
        start_server("threaded", r)
        ex("server", "ip tcp_metrics flush all 2>/dev/null; true", check=False)
        before = nstat("server")
        if cfg["flood"]:
            # guard: target must be the lab server; LAB_ISOLATED is only set inside the lab image
            # Spoofed sources are UNUSED addresses inside the lab subnet (10.77.0.200-201): the lab has no
            # default route, so random internet-style sources would be unroutable and never fill the queue.
            # The server's SYN-ACKs go to addresses that do not exist -> connections stay half-open.
            for spoof in ("10.77.0.200", "10.77.0.201"):
                ex("attacker", f"[ \"$LAB_ISOLATED\" = 1 ] && timeout 45 hping3 -q -S -p {PORT} -i u100 "
                               f"-a {spoof} {SERVER_IP} > /dev/null 2>&1", detach=True)
            time.sleep(5)
        save_text(run_dir, "ss_during_flood.txt", ex("server", "ss -s; echo SYN_RECV=$(ss -tn state syn-recv | tail -n +2 | wc -l)", check=False))
        loadgen("campus", f"--students 500 --arrival uniform --arrival-window 20 --save-interval 1000 "
                          f"--heartbeat-interval 1000 --get-paper 0 --final-save 0 --submit-after 30 "
                          f"--connect-timeout 20 --seed {rep}", f"{r}/loadgen")
        after = nstat("server")
        ex("attacker", "pkill hping3; true", check=False)
        stop_server()
        s = load_summary(f"{r}/loadgen")
        out = {k: s.get(k) for k in ("login_p50_ms", "login_p95_ms", "login_max_ms", "connect_attempts",
                                     "connect_failures", "connect_setup_p50_ms", "connect_setup_p99_ms",
                                     "connect_setup_over_900ms", "login_failure_rate", "students_failed")}
        out.update(nstat_delta(before, after, ["TcpExtSyncookiesSent", "TcpExtSyncookiesRecv",
                                               "TcpExtSyncookiesFailed", "TcpExtListenDrops",
                                               "TcpExtTCPReqQFullDrop", "TcpExtTCPReqQFullDoCookies"]))
        return out

    run_matrix("LAB_E7", configs, reps, run_one)


# ---------------------------------------------------------------------- LAB E8a: Nagle + delayed ACK on a real link
def lab_nagle(reps):
    """50 campus students (2 ms each way) SAVE every 0.5 s; TCP_NODELAY x split header/body writes.
    (With 200 students the server in the lab VM was CPU-saturated and its queueing hid the Nagle effect.)
    A short packet capture per run is kept as evidence (open nagle.pcap in Wireshark)."""
    configs = [{"nodelay": nd, "split_writes": sw} for nd in (1, 0) for sw in (0, 1)]

    def run_one(cfg, rep, run_dir):
        up({})
        netem(True)
        r = rel(run_dir)
        # The lab's database sits on Docker's virtual disk, where fsync takes ~100+ ms. To measure the
        # NETWORK effect only, lab runs use durability=unsafe (durability is measured on the host: E3/E5).
        start_server("threaded", r, f"--tcp-nodelay {cfg['nodelay']} --durability unsafe")
        ex("server", f"(timeout 8 tcpdump -i eth0 -s 128 -w {r}/nagle.pcap 'tcp port {PORT}' "
                     f">/dev/null 2>&1 &)", check=False)
        loadgen("campus", f"--students 50 --group campus --arrival uniform --arrival-window 2 --save-interval 0.5 "
                          f"--heartbeat-interval 5 --submit-after 32 --get-paper 0 --nodelay {cfg['nodelay']} "
                          f"--split-writes {cfg['split_writes']} --seed {rep}", f"{r}/loadgen")
        stop_server()
        s = load_summary(f"{r}/loadgen")
        return {k: s.get(k) for k in ("save_count", "save_p50_ms", "save_p95_ms", "save_p99_ms", "save_mean_ms")}

    run_matrix("LAB_NAGLE", configs, reps, run_one)


# ---------------------------------------------------------------------- LAB E8: buffers + congestion control
def lab_e8(reps):
    """1 MB paper downloaded by 5 mobile students (2 Mbit/s, 60 ms, 2 % loss) and 5 broadband students.
    netem shapes ONE link per group container, so the students of a group SHARE that link (like one cell
    sector). Arrivals are spread over 30 s so that downloads (~4 s each at 2 Mbit/s) rarely overlap and each
    one measures a single student's path.
    Server SO_SNDBUF 16 KB vs 64 KB vs auto; congestion control cubic vs reno (bbr if the kernel has it)."""
    avail = ex("server", "cat /proc/sys/net/ipv4/tcp_available_congestion_control", check=False).split()
    ccs = [c for c in ("cubic", "reno", "bbr") if c in avail] or ["cubic"]
    configs = [{"sndbuf": b, "cc": c} for c in ccs for b in (16384, 65536, 0)]

    def run_one(cfg, rep, run_dir):
        up({"CC": cfg["cc"]})
        netem(True)
        r = rel(run_dir)
        start_server("async", r, f"--paper-kb 1024 --sndbuf {cfg['sndbuf']} --write-timeout 300")
        for name, sid in (("mobile", 1), ("broadband", 101)):
            loadgen(name, f"--students 5 --start-id {sid} --group {name} --arrival uniform --arrival-window 30 "
                          f"--save-interval 1000 --heartbeat-interval 1000 --final-save 0 --submit-after 50 "
                          f"--request-timeout 120 --seed {rep} --t0 0", f"{r}/{name}", detach=True)
        time.sleep(15)
        save_text(run_dir, "ss_ti_server.txt", ex("server", "ss -tin", check=False))
        wait_loadgens(["mobile", "broadband"])
        stop_server()
        out = {}
        for name in ("mobile", "broadband"):
            s = load_summary(f"{r}/{name}")
            out[f"{name}_paper_p50_ms"] = s.get("get_paper_p50_ms")
            out[f"{name}_paper_p95_ms"] = s.get("get_paper_p95_ms")
            out[f"{name}_paper_max_ms"] = s.get("get_paper_max_ms")
            out[f"{name}_jain_paper"] = None
            out[f"{name}_failed"] = s.get("students_failed")
        return out

    run_matrix("LAB_E8", configs, reps, run_one)


def check():
    print(kernel_settings())
    netem(True)
    print(ex("server", "tc -s qdisc show dev eth0 | head -20", check=False))
    print(ex("mobile", "ping -c 3 10.77.0.10", check=False))
    print("internet reachable from lab? (should FAIL):",
          ex("server", "ping -c 1 -W 2 8.8.8.8 >/dev/null 2>&1 && echo YES-NOT-ISOLATED || echo no", check=False))
    netem(False)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["up", "down", "check", "e2", "e4", "e6", "deadpeer", "e7", "e8", "nagle", "all"])
    p.add_argument("--reps", type=int, default=5)
    a = p.parse_args()
    if a.cmd == "down":
        return down()
    up({}, build=True)
    if a.cmd in ("up",):
        return
    if a.cmd == "check":
        return check()
    jobs = {"e2": lab_e2, "e4": lab_e4, "e6": lab_e6, "deadpeer": lab_deadpeer, "e7": lab_e7, "nagle": lab_nagle,
            "e8": lab_e8}
    for name in (jobs if a.cmd == "all" else [a.cmd]):
        jobs[name](a.reps)


if __name__ == "__main__":
    main()
