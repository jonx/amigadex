"""Too many requests: a limit per address and a few expensive pages at a time, in memory and never who."""

import threading

from amigadex import throttle
from test_auth import sign_in, site  # noqa: F401
from test_usage import BROWSER, usage


def test_the_address_is_the_hop_azure_saw_or_cloudflares_visitor():
    assert throttle.client_address("10.0.0.1") == "10.0.0.1"
    assert throttle.client_address("10.0.0.1", "203.0.113.7:51234") == "203.0.113.7"
    assert throttle.client_address("10.0.0.1", "1.1.1.1, 203.0.113.7:51234") == "203.0.113.7"   # what the client wrote: ignored
    assert throttle.client_address("10.0.0.1", "203.0.113.7", "198.51.100.9") == "203.0.113.7"  # not from Cloudflare: ignored
    assert throttle.client_address("10.0.0.1", "198.51.100.9, 172.70.1.2:443", "198.51.100.9") == "198.51.100.9"
    assert throttle.client_address("10.0.0.1", "[2001:db8:1:2:3::9]:443") == "2001:db8:1:2::/64"
    assert throttle.client_address("::ffff:203.0.113.7") == "203.0.113.7"
    assert throttle.client_address("", "", "") == ""


def test_an_address_gets_so_many_requests_a_minute():
    now = [120.0]
    t = throttle.Throttle(per_minute=3, heavy_per_minute=1, heavy_slots=1, clock=lambda: now[0])
    assert [t.check("a", False) for _ in range(3)] == [None, None, None]
    now[0] = 130.0
    assert t.check("a", False) == 50                         # the rest of the minute
    assert t.check("b", False) is None                       # another address is another count
    assert t.check("b", True) is None and t.check("b", True) == 50
    now[0] = 180.0
    assert t.check("a", False) is None                       # a new minute forgets the last one
    # only a 12-byte keyed hash is kept, never the address (any byte of the hash may happen to be "a")
    assert t._counts and all(len(k) == 12 for k in t._counts) and "a" not in t._counts and b"a" not in t._counts


def test_expensive_work_runs_a_few_at_a_time():
    t = throttle.Throttle(heavy_slots=1, heavy_wait=0.05)
    assert t.enter_heavy()
    assert not t.enter_heavy()                               # waited a moment, still busy
    t.leave_heavy()
    assert t.enter_heavy()
    t.leave_heavy()


def test_only_a_few_wait_for_a_slot():
    t = throttle.Throttle(heavy_slots=1, heavy_wait=2)
    assert t.enter_heavy()
    def wait_turn():
        if t.enter_heavy():
            t.leave_heavy()
    waiters = [threading.Thread(target=wait_turn) for _ in range(1)]
    for w in waiters:
        w.start()
    while t._waiting < 1:
        pass
    assert not t.enter_heavy()                               # a second waiter is told to come back at once
    t.leave_heavy()                                          # the one waiting gets its turn
    for w in waiters:
        w.join()


def test_the_site_turns_away_too_many_and_counts_it(site, monkeypatch):  # noqa: F811
    c, conn, _ = site
    for _ in range(30):
        assert c.get("/search?q=exfat", headers=BROWSER).status_code == 200
    r = c.get("/search?q=exfat", headers=BROWSER)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1 and b"Try again" in r.data
    assert c.get("/", headers=BROWSER).status_code == 200                 # the plain pages still answer
    other = {**BROWSER, "X-Forwarded-For": "203.0.113.50"}
    assert c.get("/search?q=exfat", headers=other).status_code == 200     # and other addresses still search
    assert c.get("/static/style.css", headers=BROWSER).status_code == 200
    c.application.flush_usage(force=True)
    assert usage(conn)["(turned away: too many from one address)"] == 1
    sign_in(c)
    body = c.get("/admin").data
    assert b"Turned away: 1 for too many requests from one address, 0 while busy." in body


def test_privacy_says_how_addresses_are_counted(site):  # noqa: F811
    c, _, _ = site
    body = c.get("/privacy").data
    assert b"current minute" in body and b"Cloudflare" in body


def test_busy_server_turns_away_expensive_pages_at_once(filled, monkeypatch):
    """With nearly every thread taken, a filtered list or feed gets "busy" at once; the home page still answers."""
    from test_my import client_for
    monkeypatch.setenv("AMIGADEX_THREADS", "4")              # one request in flight already leaves 4 - 1 = 3 free
    c = client_for(filled, monkeypatch)
    assert c.get("/").status_code == 200
    assert c.get("/projects?platform=aros").status_code == 503
    r = c.get("/projects.rss?q=mui")
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    monkeypatch.setenv("AMIGADEX_THREADS", "12")
    c = client_for(filled, monkeypatch)
    assert c.get("/projects?platform=aros").status_code == 200 and c.get("/projects.rss?q=mui").status_code == 200
