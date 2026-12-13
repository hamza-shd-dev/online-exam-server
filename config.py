"""
config.py - every tunable value of the server in ONE place.

Each value can be changed from the command line, e.g.
    python server_threaded.py --port 9000 --durability per-save --nodelay 0
so that experiments (E1-E8) can change one variable at a time without editing code.

How the timeout values were chosen (Design decision 3.5-3):
  * client heartbeat interval = 20 s
  * idle_timeout = 75 s  -> the server drops a connection only after ~3 missed
    heartbeats plus slack. A mobile student whose link stalls for 30-40 s
    (e.g. during a handover) is NOT disconnected.
  * read_timeout = 15 s  -> once a frame starts, it must finish within 15 s.
    The biggest client->server frame is a SAVE (a few KB), which needs well under
    1 s even at 2 Mbps with 2 % loss. A client that dribbles 1 byte every few
    seconds (slowloris) is cut off.
  * login_timeout = 20 s -> a new connection must LOGIN or RESUME within 20 s,
    otherwise it is just holding a socket.
  * write_timeout = 60 s -> the largest server->client frame is the paper. With
    --paper-kb 1024 at 2 Mbps that is ~4 s; 60 s leaves room for heavy loss.
  * TCP keep-alive 60 s idle + 5 probes x 10 s -> a dead peer whose app is
    silent is detected in at most 60 + 5*10 = 110 s, even if heartbeats were
    disabled. Shorter than typical NAT idle timeouts (often 2-5 min), so it
    also keeps NAT mappings alive.
"""

import argparse
from dataclasses import dataclass, asdict


@dataclass
class ServerConfig:
    # --- network ---
    host: str = "0.0.0.0"
    port: int = 9000
    backlog: int = 1024            # listen() backlog (accept queue). Linux caps it at net.core.somaxconn.
    tcp_nodelay: bool = True       # disable Nagle's algorithm (small SAVE/ACK messages go out immediately)
    sndbuf: int = 0                # SO_SNDBUF in bytes, 0 = OS default (auto-tuning)
    rcvbuf: int = 0                # SO_RCVBUF in bytes, 0 = OS default
    keepalive: bool = True
    keepalive_idle: int = 60       # seconds of silence before the first keep-alive probe
    keepalive_interval: int = 10   # seconds between probes
    keepalive_count: int = 5       # failed probes before the kernel declares the peer dead

    # --- timeouts (seconds) ---
    idle_timeout: float = 75.0
    read_timeout: float = 15.0
    write_timeout: float = 60.0
    login_timeout: float = 20.0

    # --- overload protection / NAT-aware limits ---
    max_connections: int = 3000        # hard cap on open connections
    max_inflight: int = 1000           # requests being processed at the same time
    max_unauth_per_ip: int = 500       # connections per IP that have NOT logged in yet (a big NAT-ed lab fits)
    login_rate_per_ip: float = 200.0   # LOGIN/RESUME attempts per second per IP ...
    login_burst_per_ip: float = 1000.0 # ... with this burst allowance (whole lab logs in at once)
    session_rate: float = 10.0         # requests per second per logged-in student
    session_burst: float = 30.0
    busy_retry_ms: int = 500           # retry_after_ms we tell clients when we reject them

    # --- storage ---
    db_path: str = "data/exam.db"
    durability: str = "group"          # "per-save" | "group" | "unsafe" (experiment baseline only)
    group_window_ms: float = 2.0       # how long the writer waits to collect more writes into one commit
    group_max: int = 500               # max writes per commit

    # --- exam ---
    exam_minutes: float = 60.0
    new_exam: bool = False             # start a fresh exam (wipes old answers) instead of resuming the old one
    num_students: int = 2000
    num_questions: int = 20
    paper_kb: int = 0                  # extra padding in the paper, for socket-buffer experiments (E8)
    submit_grace_s: float = 5.0        # SUBMIT accepted this long after the deadline (network delay)
    max_answer_chars: int = 5000
    hash_in_thread: bool = False       # check LOGIN passwords in a small thread pool (keeps the asyncio loop free)

    # --- observability ---
    metrics_interval: float = 1.0      # seconds between metric CSV rows
    metrics_dir: str = "results"
    metrics_tag: str = ""              # extra tag in the CSV file name (e.g. experiment id)
    log_level: str = "INFO"


def _bool(text: str) -> bool:
    return str(text).lower() in ("1", "true", "yes", "on")


def parse_args(description: str, argv=None) -> ServerConfig:
    """Build an argparse parser automatically from the dataclass fields."""
    defaults = ServerConfig()
    parser = argparse.ArgumentParser(description=description)
    for name, value in asdict(defaults).items():
        flag = "--" + name.replace("_", "-")
        if isinstance(value, bool):
            parser.add_argument(flag, type=_bool, default=value, metavar="0/1")
        else:
            parser.add_argument(flag, type=type(value), default=value)
    args = parser.parse_args(argv)
    config = ServerConfig(**vars(args))
    if config.durability not in ("per-save", "group", "unsafe"):
        parser.error("--durability must be per-save, group or unsafe")
    return config
