from amigadex import sites
from conftest import FakeResponse

A = "Amiga AmigaOS Workbench A1200 68k MorphOS AROS "


def page(title, body, links=(), head=""):
    a = "".join(f'<a href="{h}">link</a> ' for h in links)
    return f"<html lang='en'><head><title>{title}</title>{head}</head><body><p>{body}</p>{a}</body></html>"


WEB = {
    "https://forum.example/robots.txt": "User-agent: *\nDisallow: /private/\n",
    "https://forum.example/": page("Amiga Forum", A * 20 + "Powered by phpBB",
                                   ["/viewtopic.php?t=1&sid=abc123", "/viewtopic.php?t=2", "/private/x", "/files/game.lha",
                                    "http://jo-amiga.example/", "https://www.youtube.com/watch?v=1",
                                    "http://cooking.example/"]),
    "https://forum.example/viewtopic.php?t=1": page("Topic 1: exFAT on the A1200", A * 10 + " exfat handler",
                                                    ["http://jo-amiga.example/"]),
    "https://forum.example/viewtopic.php?t=2": page("Topic 2", A * 10, ["/viewtopic.php?t=1"]),
    "https://forum.example/private/x": page("Secret", "should never be fetched"),
    "http://jo-amiga.example/": page("Jo's Amiga corner", A * 15 + " my MorphOS ports", ["/ports.html", "http://friend.example/"]),
    "http://jo-amiga.example/ports.html": page("Ports", "MorphOS ports of SDL games " + A * 5),
    "http://friend.example/": page("Friend's page", "MorphOS and AROS stuff " + A * 8, ["/secret.html"]),
    "http://friend.example/secret.html": page("Hidden", "noindex here", head='<meta name="robots" content="noindex">'),
    "http://cooking.example/": page("Best recipes", "pasta tomato basil garlic olive oil " * 50),
}


class FakeWeb:
    def __init__(self):
        self.headers, self.calls = {}, []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        body = WEB.get(url)
        if body is None:
            return FakeResponse(404, "", {"Content-Type": "text/html"})
        ctype = "text/plain" if url.endswith("robots.txt") else "text/html; charset=utf-8"
        r = FakeResponse(200, body, {"Content-Type": ctype})
        r.url = url
        return r


def run(conn, web=None):
    web = web or FakeWeb()
    cfg = {"seed": [{"url": "https://forum.example/", "max_pages": 10}], "delay": 0, "discovery_rounds": 3}
    sites.crawl(conn, cfg, [], session=web, log=lambda *_: None, sleep=lambda s: None)
    return web


def test_canonical():
    assert sites.canonical("https://WWW.Ex.org:443/a?t=1&sid=x&utm_source=y#top") == "https://www.ex.org/a?t=1"
    assert sites.canonical("mailto:someone@ex.org") is None
    assert sites.host_of("https://www.ex.org/") == "ex.org"


def test_discovery_follows_links_and_rejects_unrelated(conn):
    web = run(conn)
    status = {r["host"]: r["status"] for r in conn.execute("SELECT host, status FROM sites")}
    assert status == {"forum.example": "active", "jo-amiga.example": "active",
                      "friend.example": "active", "cooking.example": "rejected"}   # youtube never added
    assert "https://forum.example/private/x" not in web.calls                       # robots.txt honoured
    assert not [u for u in web.calls if u.endswith(".lha")]                          # binaries skipped
    jo = conn.execute("SELECT * FROM sites WHERE host='jo-amiga.example'").fetchone()
    forum = conn.execute("SELECT * FROM sites WHERE host='forum.example'").fetchone()
    assert jo["discovered_by"] == forum["id"] and jo["origin"] == "link"
    assert forum["kind"] == "forum" and jo["kind"] == "personal"
    assert "morphos" in jo["platforms"].split()


def test_pages_indexed_once_and_noindex_respected(conn):
    run(conn)
    urls = [r["url"] for r in conn.execute("SELECT url FROM pages")]
    assert "https://forum.example/viewtopic.php?t=1" in urls
    assert len(urls) == len(set(urls)) and not any("sid=" in u for u in urls)
    assert "http://friend.example/secret.html" not in urls
    hit = conn.execute("SELECT p.url FROM pages_fts f JOIN pages p ON p.id=f.rowid WHERE pages_fts MATCH 'exfat'").fetchall()
    assert [h["url"] for h in hit] == ["https://forum.example/viewtopic.php?t=1"]


def test_link_graph(conn):
    run(conn)
    rows = conn.execute("""SELECT s1.host src, s2.host dst, l.count FROM site_links l
                           JOIN sites s1 ON s1.id=l.src JOIN sites s2 ON s2.id=l.dst""").fetchall()
    links = {(r["src"], r["dst"]): r["count"] for r in rows}
    assert links[("forum.example", "jo-amiga.example")] == 2
    assert ("jo-amiga.example", "friend.example") in links


def test_recrawl_is_not_immediate(conn):
    run(conn)
    web = run(conn)
    assert not [u for u in web.calls if "forum.example/viewtopic" in u]


def test_unreachable_candidate_marked_dead(conn):
    WEB["https://forum.example/"] += '<a href="http://gone.example/">gone</a>'
    try:
        run(conn)
    finally:
        WEB["https://forum.example/"] = WEB["https://forum.example/"].replace('<a href="http://gone.example/">gone</a>', "")
    assert conn.execute("SELECT status FROM sites WHERE host='gone.example'").fetchone()[0] == "dead"


def test_opt_out_removes_indexed_pages(conn):
    run(conn)
    assert conn.execute("SELECT COUNT(*) FROM pages p JOIN sites s ON s.id=p.site_id WHERE s.host='jo-amiga.example'").fetchone()[0] == 2
    WEB["http://jo-amiga.example/robots.txt"] = "User-agent: AmigadexBot\nDisallow: /\n"
    try:
        conn.execute("UPDATE sites SET last_crawled = '2000-01-01T00:00:00+00:00'")
        run(conn)
    finally:
        del WEB["http://jo-amiga.example/robots.txt"]
    jo = conn.execute("SELECT id, status FROM sites WHERE host='jo-amiga.example'").fetchone()
    assert jo["status"] == "blocked"
    assert conn.execute("SELECT COUNT(*) FROM pages WHERE site_id=?", (jo["id"],)).fetchone()[0] == 0


def test_web_pages_for_sites(conn):
    from amigadex.web import create_app
    run(conn)
    conn.execute("INSERT INTO pages (site_id, url, title, text, fetched) VALUES (1, 'https://forum.example/x', "
                 "'XSS', 'exfat <script>alert(1)</script>', '2026-01-01')")
    conn.commit()
    c = create_app(conn.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    for url in ["/", "/sites", "/sites?kind=forum&sort=new", "/sites?status=dead", "/sites/1", "/sites/1?q=exfat",
                "/web", "/web?q=exfat", "/search?q=morphos", "/bot", "/api/sites", "/api/web?q=exfat"]:
        assert c.get(url).status_code == 200, url
    body = c.get("/web?q=exfat").data
    assert b"<mark>exfat</mark>" in body and b"<script>alert" not in body            # snippet escaped
    assert b"Jo&#39;s Amiga corner" in c.get("/sites").data
    cooking = conn.execute("SELECT id FROM sites WHERE host='cooking.example'").fetchone()[0]
    assert c.get(f"/sites/{cooking}").status_code == 404                            # rejected sites stay hidden


def test_sitemap_urls_are_crawled_first(conn):
    WEB["https://forum.example/robots.txt"] = "User-agent: *\nDisallow: /private/\nSitemap: https://forum.example/sitemap-index.xml\n"
    WEB["https://forum.example/sitemap-index.xml"] = ('<?xml version="1.0"?><sitemapindex><sitemap><loc>https://forum.example/sitemap-1.xml</loc></sitemap>'
                                                      '<sitemap><loc>https://elsewhere.example/sm.xml</loc></sitemap></sitemapindex>')
    WEB["https://forum.example/sitemap-1.xml"] = ('<?xml version="1.0"?><urlset>'
                                                  '<url><loc>https://forum.example/viewtopic.php?t=2</loc><lastmod>2026-01-01</lastmod></url>'
                                                  '<url><loc>https://forum.example/viewtopic.php?t=9</loc><lastmod>2026-09-01</lastmod></url>'
                                                  '<url><loc>https://forum.example/files/big.lha</loc></url>'
                                                  '<url><loc>https://forum.example/private/x</loc></url></urlset>')
    WEB["https://forum.example/viewtopic.php?t=9"] = page("Topic 9: newest thread", A * 10 + " sitemap found me")
    try:
        web = run(conn)
    finally:
        for k in ("https://forum.example/sitemap-index.xml", "https://forum.example/sitemap-1.xml", "https://forum.example/viewtopic.php?t=9"):
            del WEB[k]
        WEB["https://forum.example/robots.txt"] = "User-agent: *\nDisallow: /private/\n"
    calls = [u for u in web.calls if "forum.example" in u]
    assert calls.index("https://forum.example/viewtopic.php?t=9") < calls.index("https://forum.example/viewtopic.php?t=1")  # sitemap first, newest first
    assert "https://elsewhere.example/sm.xml" not in web.calls                       # another host's sitemap is ignored
    assert "https://forum.example/private/x" not in web.calls                        # robots.txt still wins
    assert not [u for u in web.calls if u.endswith(".lha")]
    assert conn.execute("SELECT COUNT(*) FROM pages WHERE url='https://forum.example/viewtopic.php?t=9'").fetchone()[0] == 1


def test_checkpoint_is_called_after_each_site(conn):
    calls = []
    cfg = {"seed": [{"url": "https://forum.example/", "max_pages": 10}], "delay": 0, "discovery_rounds": 3}
    sites.crawl(conn, cfg, [], session=FakeWeb(), log=lambda *_: None, sleep=lambda s: None, checkpoint=lambda: calls.append(1))
    assert len(calls) == conn.execute("SELECT COUNT(*) FROM sites WHERE status='active' AND last_crawled IS NOT NULL").fetchone()[0]


def test_time_budget_ends_the_sites_phase(conn):
    import itertools
    ticks = itertools.count(step=30.0)       # every look at the clock is 30 s later: the budget is spent at once
    cfg = {"seed": [{"url": "https://forum.example/", "max_pages": 10}], "delay": 0, "discovery_rounds": 3, "minutes_per_run": 0.01}
    logs = []
    crawler = sites.Crawler(conn, cfg, FakeWeb(), logs.append, lambda s: None, clock=lambda: next(ticks))
    crawler.crawl(cfg["seed"], [])
    assert any("time budget" in m for m in logs)
    assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0


def test_big_or_binary_bodies_are_never_read_whole():
    import io

    class Raw:
        def __init__(self, size):
            self.left, self.reads = size, 0

        def read(self, n, decode_content=True):
            self.reads += 1
            n = min(n, self.left)
            self.left -= n
            return b"x" * n

    class Resp:
        def __init__(self, size, headers):
            self.raw, self.headers, self.status_code, self.closed = Raw(size), headers, 200, False

        def close(self):
            self.closed = True

    r = Resp(500 * 1024 * 1024, {"Content-Type": "text/html"})            # a 500 MB "page"
    body = sites.read_limited(r, sites.MAX_BYTES)
    assert len(body) == sites.MAX_BYTES and r.closed and r.raw.left > 400 * 1024 * 1024
    assert sites.too_big(Resp(1, {"Content-Length": str(10 * sites.MAX_BYTES)}), sites.MAX_BYTES)
    assert not sites.too_big(Resp(1, {}), sites.MAX_BYTES)
    assert sites.decode_html("caf\u00e9".encode("latin-1"), "text/html; charset=ISO-8859-1") == "caf\u00e9"
    assert sites.decode_html(b'<meta charset="utf-8">\xc3\xa9') == '<meta charset="utf-8">\u00e9'


def test_bad_hrefs_do_not_end_the_crawl():
    assert sites.canonical("http://[junk/page") is None
    assert sites.host_of("http://[junk/page") == ""
    assert sites.join("https://example.org/a/", "http://[junk") == ""
    assert sites.canonical(sites.join("https://example.org/a/", "b?sid=1&x=2#top")) == "https://example.org/a/b?x=2"
