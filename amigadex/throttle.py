"""Keeping the site up when robots ask too much.

Two guards, both in memory and both forgetful:

- shedding: the expensive pages (searches, "Does it exist?", filtered listings) run a few at a time; past that, a
  request waits a moment for its turn, then is told to come back (503) instead of piling up behind the others while
  the plain pages, the feeds and "Your index" stay quick;
- a limit per address: past so many requests a minute from one address, the rest of the minute is refused (429).

An address is never kept as such: only a keyed hash of it (the key is drawn at each start and never written), for the
current minute, then dropped. Nothing here is logged. IPv6 addresses count per /64, what one connection usually has.
"""

import hashlib
import hmac
import ipaddress
import os
import secrets
import threading
import time

# Cloudflare's addresses (https://www.cloudflare.com/ips/): a request coming from one of them carries the visitor's
# address in CF-Connecting-IP. From anywhere else that header is whatever the client wrote, and is ignored.
CLOUDFLARE = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29",
    "2c0f:f248::/32")]


def _ip(text):
    """An address from a header entry, with or without a port ("1.2.3.4:5678", "[2001:db8::1]:443")."""
    text = (text or "").strip()
    if text.startswith("["):
        text = text[1:].partition("]")[0]
    elif text.count(":") == 1:
        text = text.partition(":")[0]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def client_address(remote_addr, forwarded_for="", cf_connecting_ip=""):
    """Who is asking, as well as the server can tell: the last X-Forwarded-For entry is the one App Service's front
    end added (what the client wrote comes before it); when that is Cloudflare, Cloudflare's header says who."""
    hops = [h for h in (forwarded_for or "").split(",") if h.strip()]
    addr = _ip(hops[-1]) if hops else None
    addr = addr or _ip(remote_addr)
    if addr is not None and cf_connecting_ip and any(addr in n for n in CLOUDFLARE if n.version == addr.version):
        addr = _ip(cf_connecting_ip) or addr
    if addr is None:
        return ""
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Throttle:
    def __init__(self, per_minute=None, heavy_per_minute=None, heavy_slots=None, heavy_wait=3.0, clock=time.monotonic):
        self.per_minute = per_minute or _int_env("AMIGADEX_LIMIT_PER_MINUTE", 120)
        self.heavy_per_minute = heavy_per_minute or _int_env("AMIGADEX_LIMIT_HEAVY_PER_MINUTE", 30)
        self.heavy_slots = heavy_slots or _int_env("AMIGADEX_HEAVY_SLOTS", 2)
        self.heavy_wait = heavy_wait
        self.clock = clock
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._minute = None
        self._counts = {}                     # hash of an address -> [requests, heavy requests], this minute only
        self._slots = threading.BoundedSemaphore(self.heavy_slots)
        self._waiting = 0

    def _hash(self, addr):
        return hmac.new(self._key, addr.encode(), hashlib.sha256).digest()[:12]

    def check(self, addr, heavy):
        """None when the request may go on, else the seconds until this address may ask again."""
        if not addr:
            return None
        now = self.clock()
        minute = int(now // 60)
        with self._lock:
            if minute != self._minute:        # a new minute: last minute's counts (and addresses) are gone
                self._minute, self._counts = minute, {}
            n = self._counts.setdefault(self._hash(addr), [0, 0])
            n[0] += 1
            n[1] += bool(heavy)
            if n[0] > self.per_minute or (heavy and n[1] > self.heavy_per_minute):
                return max(1, int(60 - now % 60))
        return None

    def enter_heavy(self):
        """Take one of the slots for expensive work, waiting a moment if they are all busy; False: come back later.
        Only a few wait at a time, so that a flood of searches cannot hold every thread of the server."""
        if self._slots.acquire(blocking=False):
            return True
        with self._lock:
            if self._waiting >= 2 * self.heavy_slots:
                return False
            self._waiting += 1
        try:
            return self._slots.acquire(timeout=self.heavy_wait)
        finally:
            with self._lock:
                self._waiting -= 1

    def leave_heavy(self):
        self._slots.release()
