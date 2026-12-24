"""What strangers can point the site at: submitted addresses, feed links, sign-in redirects, forged headers."""

import gzip
import http.server
import threading
from types import SimpleNamespace

import pytest
import requests

from amigadex import auth, news, outbound, sites, submit
from amigadex.web import create_app


@pytest.fixture
def local_server():
    class Page(http.server.BaseHTTPRequestHandler):
        hits = []

        def do_GET(self):
            self.hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, Page.hits
    server.shutdown()


def test_a_connection_inside_is_refused_before_anything_is_sent(local_server, monkeypatch):
    port, hits = local_server
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for host in ("127.0.0.1", "localhost"):                       # by address, and by a name that resolves to it
        with pytest.raises((requests.ConnectionError, outbound.PrivateAddress)):
            outbound.session().get(f"http://{host}:{port}/secret", timeout=5)
    assert hits == []
    assert requests.get(f"http://127.0.0.1:{port}/", timeout=5).ok and hits == ["/"]    # the server did answer


def test_public_addresses():
    for a in ("93.184.216.34", "2606:4700::1111"):
        assert outbound.is_public(a)
    for a in ("127.0.0.1", "10.1.2.3", "192.168.0.1", "169.254.169.254", "::1", "fe80::1%eth0", "::ffff:10.0.0.1", "0.0.0.0"):
        assert not outbound.is_public(a)


def test_submissions_inside_are_refused():
    for url in ("http://169.254.169.254/feed.xml", "http://127.0.0.1:8000/", "http://localhost/feed", "http://[::1]/", "http://intranet/"):
        with pytest.raises(submit.SubmissionError):
            submit.classify(url)


def test_a_feed_cannot_put_a_script_behind_a_title(conn):
    rows = [{"url": u, "title": "An Amiga story", "summary": "", "source": "x", "language": "en",
             "published": "2026-01-01T00:00:00+00:00", "platforms": ""}
            for u in ("javascript:alert(1)", " data:text/html,x", "https://example.org/a")]
    assert news.store(conn, rows) == 1
    assert [r["url"] for r in conn.execute("SELECT url FROM news WHERE source = 'x'")] == ["https://example.org/a"]


def test_a_small_sitemap_cannot_fill_the_memory(conn, monkeypatch):
    monkeypatch.setattr(sites, "MAX_BYTES", 1000)
    entry = "<url><loc>https://ex.org/p{}</loc></url>"
    body = gzip.compress("".join(entry.format(i) for i in range(5000)).encode())
    monkeypatch.setattr(sites, "read_limited", lambda r, limit: r.content)

    class Session:
        headers = {}

        def get(self, url, **kw):
            found = url.endswith("sitemap.xml")
            return SimpleNamespace(status_code=200 if found else 404, headers={}, content=body, text="", close=lambda: None)
    crawler = sites.Crawler(conn, {}, Session())
    assert 0 < len(crawler.sitemap_urls({"home": "https://ex.org/", "host": "ex.org"}, 5000)) < 1000


def test_sign_in_never_leads_to_another_site():
    assert auth.local_path("/projects?q=a") == "/projects?q=a"
    for p in ("//evil.example/", "/\\evil.example", "https://evil.example/", "/\t/evil.example", "", None):
        assert auth.local_path(p) == "/"


def test_a_forged_address_does_not_reset_the_limit(conn, tmp_path, monkeypatch):
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    client = create_app(path).test_client()
    for i in range(submit.MAX_PER_HOUR + 1):
        r = client.post("/submit", data={"url": f"https://site{i}.example/"},
                        headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.7"})
    assert b"Too many submissions" in r.data
