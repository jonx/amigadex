"""Usage counts for the admin page: which function, how often, per day. Never who, never what was searched."""

from test_auth import sign_in, site  # noqa: F401  (the signed-in site fixture)


BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/131.0"}


def usage(conn):
    return {r["name"]: r["count"] for r in conn.execute("SELECT name, SUM(count) AS count FROM usage GROUP BY name")}


def test_functions_are_counted_never_who_or_what(site):  # noqa: F811
    c, conn, _ = site
    c.get("/search?q=exfat&sort=newest", headers=BROWSER)
    c.get("/search?q=zzzqqqxxx", headers=BROWSER)
    c.get("/news?kind=discussions&q=private", headers=BROWSER)
    c.get("/news.atom?kind=all", headers={"User-Agent": "Feedbin feed-id:1 bot"})   # a feed reader is a reader
    c.post("/pin", data={"kind": "src", "value": "Sample"}, headers=BROWSER)
    c.post("/my/watch", data={"q": "my hobby"}, headers=BROWSER)
    c.get("/", headers={"User-Agent": "Googlebot/2.1"})
    c.get("/", headers={"User-Agent": "curl/8.5.0"})
    c.get("/static/style.css", headers=BROWSER)
    c.application.flush_usage(force=True)
    got = usage(conn)
    assert got["search · sort=newest"] == 1 and got["search · no result"] == 1
    assert got["news_page · kind=discussions · with words"] == 1
    assert got["news_feed · kind=all · fmt=atom"] == 1
    assert got["pin · kind=src"] == 1 and got["my_watch"] == 1
    assert got["(robots and scripts)"] == 2
    stored = " ".join(got)
    for secret in ("exfat", "zzzqqqxxx", "private", "hobby", "Sample", "Mozilla", "127.0.0.1", "static"):
        assert secret not in stored
    cols = [r[1] for r in conn.execute("PRAGMA table_info(usage)")]
    assert cols == ["day", "name", "count"]                              # nothing else to keep


def test_admin_sees_usage_by_area(site):  # noqa: F811
    c, conn, _ = site
    for _ in range(3):
        c.get("/news", headers=BROWSER)
    c.get("/my?since=24h", headers=BROWSER)
    c.get("/admin", headers=BROWSER)                                     # not counted: forbidden, then admin
    sign_in(c)
    page = c.get("/admin", headers=BROWSER).data.decode()
    assert 'id="usage"' in page and "Your index" in page and "news page" in page
    assert "since=24h" in page and "People with settings" in page
    assert 'class="day"' in page
    assert "admin" not in " ".join(usage(conn))


def test_privacy_note_closes_for_good(site):  # noqa: F811
    c, _, _ = site
    page = c.get("/news").data.decode()
    assert "Amigadex tracks no one" in page and 'href="/privacy"' in page
    r = c.post("/my/close", data={"tip": "privacy", "back": "/news?kind=releases"})
    assert r.status_code == 302 and r.location.endswith("/news?kind=releases")
    assert "Amigadex tracks no one" not in c.get("/news").data.decode()
    assert "no analytics" in c.get("/privacy").data.decode()
    assert c.post("/my/close", data={"tip": "whatever"}).status_code == 400


def test_submission_address_hash_is_forgotten_after_the_hour(filled):
    from amigadex import submit
    filled.execute("INSERT INTO submissions (url, kind, note, submitted, ip_hash) "
                   "VALUES ('https://old.example/', 'site', '', '2026-01-01T00:00:00+00:00', 'abc')")
    submit.add(filled, "https://new-amiga-site.example/", "", "10.0.0.1")
    rows = dict(filled.execute("SELECT url, ip_hash FROM submissions").fetchall())
    assert rows["https://old.example/"] == "" and rows["https://new-amiga-site.example/"]


def test_browsers_with_settings_are_counted_once_a_day_without_an_id(filled, monkeypatch):
    from test_my import client_for
    c = client_for(filled, monkeypatch)
    c.get("/")                                                          # no cookie: not counted
    c.post("/pin", data={"kind": "src", "value": "Sample"})             # now this browser has settings
    c.get("/news")
    c.get("/news")
    c.application.flush_usage(force=True)
    rows = filled.execute("SELECT name, count FROM usage WHERE name LIKE '(browsers%'").fetchall()
    assert [tuple(r) for r in rows] == [("(browsers with settings)", 1)]
    kept = [tuple(r) for r in filled.execute("SELECT * FROM usage")]          # only the day, a name and a number
    assert all(len(r) == 3 and isinstance(r[2], int) and "cd" not in r[1] for r in kept)
    from test_my import client_for as again
    other = again(filled, monkeypatch)
    other.post("/pin", data={"kind": "src", "value": "Sample"})
    other.get("/news")
    other.application.flush_usage(force=True)
    assert filled.execute("SELECT SUM(count) FROM usage WHERE name = '(browsers with settings)'").fetchone()[0] == 2


def test_admin_parts_come_from_the_cache_and_refresh_behind(site):  # noqa: F811
    c, conn, _ = site
    sign_in(c)
    first = c.get("/admin", headers=BROWSER).data.decode()
    assert "Page built in" in first and 'id="usage"' in first
    again = c.get("/admin", headers=BROWSER).data.decode()
    assert "From the cache, computed just now" in again                 # served at once, with its age


def test_robots_banner_shows_without_script_and_closes_for_good(site):  # noqa: F811
    c, conn, _ = site
    page = c.get("/", headers=BROWSER).data.decode()
    assert 'class="site-banner"' in page and "JavaScript check" in page
    c.post("/my/close", data={"tip": "robots", "back": "/"}, headers=BROWSER)
    assert 'class="site-banner"' not in c.get("/", headers=BROWSER).data.decode()
