"""
limits.py - overload protection that is fair to students behind NAT.

THE NAT PROBLEM
  A campus lab with 200 PCs often reaches the internet through ONE public IP
  address (NAT). To the server, all 200 students look like the same client.
  A "naive" rule such as "max 5 connections per IP" would lock out 195 of them
  at the start of the exam!

OUR TWO-STAGE APPROACH
  Stage 1 - BEFORE login (we only know the IP):
      generous per-IP limits: up to 500 not-yet-logged-in connections per IP and
      200 login attempts/s per IP (burst 1000). This still stops one machine
      from opening 50,000 sockets, but a whole lab logging in at once fits.
  Stage 2 - AFTER login (we know WHO it is):
      strict per-SESSION limits: 10 requests/s per student (burst 30). A normal
      client sends ~1 request every 10-30 s, so only a buggy or abusive client
      ever hits this, and it only hurts that one student, not their lab.
  Global:
      max_connections caps total sockets (file descriptors, memory, threads).
      max_inflight caps requests being processed at once. Above that we answer
      BUSY + retry_after_ms right away instead of building an endless queue
      ("fail fast" keeps latency bounded for the requests we do accept).

None of this makes the server immune to DoS. A large botnet with many IPs
would still get through stage 1. These limits raise the cost of an attack
and contain misbehaving clients.
"""

import threading
import time


class TokenBucket:
    """
    Classic token bucket: holds up to `burst` tokens and refills at `rate` tokens/second.
    Each request takes 1 token. No token -> request rejected.
    Allows short bursts but limits the long-term average to `rate`.
    """

    def __init__(self, rate: float, burst: float):
        """Start with a full bucket."""
        self.rate = rate
        self.burst = burst
        self.tokens = burst
        self.updated = time.monotonic()

    def try_take(self) -> bool:
        """Refill the bucket for the time that passed, then take one token if there is one."""
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False

    def wait_time_ms(self) -> int:
        """How long until one token is available (sent to the client as retry_after_ms)."""
        missing = max(0.0, 1 - self.tokens)
        return int(missing / self.rate * 1000) + 1


class KeyedRateLimiter:
    """One token bucket per key (an IP address or a student id)."""

    def __init__(self, rate: float, burst: float, max_keys: int = 100_000):
        """rate = tokens per second, burst = bucket size, for every key separately."""
        self.rate = rate
        self.burst = burst
        self.max_keys = max_keys
        self.buckets = {}
        self.lock = threading.Lock()

    def check(self, key):
        """Returns (allowed: bool, retry_after_ms: int)."""
        with self.lock:
            bucket = self.buckets.get(key)
            if bucket is None:
                if len(self.buckets) >= self.max_keys:   # forget old keys so memory stays bounded
                    self.buckets.clear()
                bucket = self.buckets[key] = TokenBucket(self.rate, self.burst)
            if bucket.try_take():
                return True, 0
            return False, bucket.wait_time_ms()


class ConnectionLimiter:
    """Tracks open connections: a global cap plus a cap on UNAUTHENTICATED connections per IP."""

    def __init__(self, max_connections: int, max_unauth_per_ip: int):
        """Global connection cap plus a per-IP cap for not-yet-logged-in connections."""
        self.max_connections = max_connections
        self.max_unauth_per_ip = max_unauth_per_ip
        self.total = 0
        self.authenticated = 0
        self.unauth_by_ip = {}
        self.lock = threading.Lock()

    def try_open(self, ip: str):
        """Called right after accept(). Returns (ok, reason)."""
        with self.lock:
            if self.total >= self.max_connections:
                return False, "server connection limit reached"
            if self.unauth_by_ip.get(ip, 0) >= self.max_unauth_per_ip:
                return False, "too many not-logged-in connections from your address"
            self.total += 1
            self.unauth_by_ip[ip] = self.unauth_by_ip.get(ip, 0) + 1
            return True, ""

    def mark_authenticated(self, ip: str):
        """After LOGIN/RESUME succeeds the connection no longer counts against the per-IP cap."""
        with self.lock:
            self._drop_unauth(ip)
            self.authenticated += 1

    def close(self, ip: str, was_authenticated: bool):
        """A connection ended: update the counters."""
        with self.lock:
            self.total -= 1
            if was_authenticated:
                self.authenticated -= 1
            else:
                self._drop_unauth(ip)

    def _drop_unauth(self, ip):
        """Decrease the not-logged-in count for this IP (remove the entry at zero)."""
        count = self.unauth_by_ip.get(ip, 0) - 1
        if count <= 0:
            self.unauth_by_ip.pop(ip, None)
        else:
            self.unauth_by_ip[ip] = count


class InflightLimiter:
    """Counts requests that are currently being processed (including waiting for the disk)."""

    def __init__(self, max_inflight: int):
        """max_inflight = how many requests may be processed at the same time."""
        self.max_inflight = max_inflight
        self.current = 0
        self.peak = 0
        self.lock = threading.Lock()

    def try_acquire(self) -> bool:
        """Take a slot for one request; False means the server is full -> reply BUSY."""
        with self.lock:
            if self.current >= self.max_inflight:
                return False
            self.current += 1
            self.peak = max(self.peak, self.current)
            return True

    def release(self):
        """Give the slot back when the request is finished."""
        with self.lock:
            self.current -= 1
