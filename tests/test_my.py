import json

from amigadex import news
from amigadex.web import create_app


def client_for(conn, monkeypatch):
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    return create_app(conn.execute("PRAGMA database_list").fetchone()["file"]).test_client()


import base64
import zlib

OLD = "2000-01-01T00:00:00+00:00"


def cookie(c):
    raw = c.get_cookie("amigadex")
    if not raw:
        return {}
    v = raw.value
    if v.startswith("z"):
        return json.loads(zlib.decompress(base64.urlsafe_b64decode(v[1:] + "=" * (-len(v[1:]) % 4))))
    return json.loads(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))


def set_prefs(c, **p):
    """The cookie as an older version of the site wrote it (plain base64 JSON): still read."""
    data = {"src": [], "pf": [], "site": [], "proj": [], "seen": None, **p}
    c.set_cookie("amigadex", base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("="))


def test_pins_live_in_a_cookie_only(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    r = c.get("/my")
    assert r.status_code == 200 and b"kept in a cookie on this browser" in r.data and b"Sample" in r.data   # every source, to pin
    r = c.post("/pin", data={"kind": "src", "value": "Sample", "back": "/news"})
    assert r.status_code == 302 and r.location.endswith("/news")
    assert cookie(c)["src"] == ["Sample"]
    assert c.get_cookie("amigadex").value.startswith("z")                    # compressed
    assert b"Pinned in your index, click to unpin" in c.get("/news").data                       # the source shows as pinned on its items
    c.post("/pin", data={"kind": "pf", "value": "aros"})
    c.post("/pin", data={"kind": "src", "value": "Sample"})                     # toggle off
    assert cookie(c)["src"] == [] and cookie(c)["pf"] == ["aros"]
    assert c.post("/pin", data={"kind": "nope", "value": "x"}).status_code == 400
    assert c.post("/pin", data={"kind": "site", "value": "abc"}).status_code == 400
    assert c.post("/pin", data={"kind": "src", "value": "x" * 300}).status_code == 400
    assert filled.execute("SELECT COUNT(*) FROM user_prefs").fetchone()[0] == 0    # nothing server-side without an account
    assert c.post("/pin", data={"kind": "src", "value": "Sample", "back": "//evil.example/"}).location == "/my"   # no open redirect


def test_digest_shows_sources_or_platforms(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    filled.execute("INSERT INTO news (url, title, source, fetched, published) VALUES ('https://x/o', 'Other item', 'Other', "
                   "'2026-09-22T00:00:00+00:00', '2026-09-22T00:00:00+00:00')")
    filled.commit()
    pid = filled.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    set_prefs(c, src=["Sample"], proj=[pid], seen=OLD)
    r = c.get("/my")
    assert b"MorphOS 3.20" in r.data and b"Other item" not in r.data and b"alice/exfat-handler" in r.data
    assert b"/news.atom?kind=all&amp;source=Sample" in r.data                        # the same digest for a feed reader
    # a source OR a platform: Other's item comes in by its source, MorphOS news by its platform, PiStorm by neither
    set_prefs(c, src=["Other"], pf=["morphos"], seen=OLD)
    r = c.get("/my")
    assert b"Other item" in r.data and b"MorphOS 3.20" in r.data and b"PiStorm firmware" not in r.data
    assert b"either=1" in r.data
    # nothing pinned: every source, with a word on how to narrow it
    set_prefs(c, seen=OLD)
    r = c.get("/my")
    assert b"Other item" in r.data and b"PiStorm firmware" in r.data and b"shows every source for now" in r.data
    # a broken cookie is just an empty one
    c.set_cookie("amigadex", "{not json")
    assert c.get("/my").status_code == 200


def test_unread_moves_only_on_mark_all_as_read(filled, monkeypatch):
    """"Unread" is what came after the last "Mark all as read": coming back hours later does not read anything.
    The 24 h / 7 days / 30 days views are plain time windows, whatever was marked read; they flag what is unread."""
    from datetime import datetime, timedelta, timezone
    c = client_for(filled, monkeypatch)
    now = datetime.now(timezone.utc)
    # the fixture's items, dated a few days back whatever today is (the 30-day window must still hold them)
    filled.execute("UPDATE news SET published = ?", ((now - timedelta(days=3)).isoformat(),))
    filled.commit()
    set_prefs(c, src=["Sample"], seen=OLD, last=(now - timedelta(minutes=10)).isoformat())
    assert b"MorphOS 3.20" in c.get("/my").data
    assert b"MorphOS 3.20" in c.get("/my").data                      # a reload keeps what is unread
    assert cookie(c)["seen"] == OLD
    set_prefs(c, src=["Sample"], seen=OLD, last=(now - timedelta(hours=30)).isoformat())
    assert b"MorphOS 3.20" in c.get("/my").data                      # so does a new visit, a day later
    assert cookie(c)["seen"] == OLD
    page = c.get("/my?since=30d").data.decode()
    assert "MorphOS 3.20" in page and 'class="unread"' in page        # unread, flagged as such
    c.post("/my/read")
    assert b"MorphOS 3.20" not in c.get("/my").data
    page = c.get("/my?since=30d").data.decode()
    assert "MorphOS 3.20" in page                                     # a time window ignores "read"...
    assert page.count('class="unread"') == 1                         # ...and flags nothing (the legend only)
    # a first visit: unread starts a week back, and stays there
    c.delete_cookie("amigadex")
    c.get("/my")
    first = cookie(c)["seen"]
    assert datetime.fromisoformat(first) < now - timedelta(days=6)
    c.get("/my")
    assert cookie(c)["seen"] == first


def test_a_busy_forum_does_not_hide_the_others(filled, monkeypatch):
    """Each source shows its newest few threads: 50 fresh EAB threads must leave room for one on AROSWorld."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    rows = [{"source": "English Amiga Board", "url": f"https://eab.example/t{i}", "title": f"EAB thread {i}",
             "published": (now - timedelta(minutes=i)).isoformat(), "kind": "discussions", "weight": 1.5, "summary": "", "language": "en", "platforms": ""}
            for i in range(50)]
    rows.append({"source": "AROSWorld forum", "url": "https://arosworld.example/t1", "title": "Icaros on a ThinkPad",
                 "published": (now - timedelta(hours=5)).isoformat(), "kind": "discussions",
                 "summary": "", "language": "en", "platforms": "aros"})
    news.store(filled, rows)
    filled.commit()
    c = client_for(filled, monkeypatch)
    page = c.get("/my?since=24h").data.decode()
    threads = page.split('id="threads"')[1].split("</section>")[0]
    assert "Icaros on a ThinkPad" in threads
    assert threads.count("EAB thread") == 8 and "42 more →" in threads
    assert 'Forum threads <span class="count">51</span>' in page


def test_followed_topics_and_muted_words(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    set_prefs(c, seen=OLD)
    r = c.post("/my/watch", data={"q": "exfat", "back": "/my#topics"})
    assert r.status_code == 302 and cookie(c)["watch"] == ["exfat"]
    c.post("/my/watch", data={"q": "EXFAT"})                                   # once only
    assert cookie(c)["watch"] == ["exfat"]
    assert "error=" in c.post("/my/watch", data={"q": "x"}).location           # too short
    r = c.get("/my").data.decode()
    assert "Followed topics" in r and "“exfat”" in r
    assert "exFAT handler now reads USB sticks" in r.split('id="news"')[0]      # a news item, under the topic
    assert "alice/exfat-handler" in r.split('id="news"')[0]                    # and a project pushed since
    assert "Following “exfat”" in c.get("/search?q=exfat").data.decode()       # followed from the search page too
    c.post("/my/watch", data={"remove": "exfat"})
    assert cookie(c)["watch"] == []
    c.post("/my/watch", data={"q": "pistorm", "back": "/search?q=pistorm"})
    assert cookie(c)["watch"] == ["pistorm"]
    # muted words: hidden everywhere the visitor reads news, said so, and one click away
    c.post("/my/mute", data={"q": "MorphOS"})
    assert cookie(c)["mute"] == ["MorphOS"]
    page = c.get("/news").data.decode()
    assert "MorphOS 3.20" not in page and "1 item hidden by your muted words" in page
    assert "MorphOS 3.20" in c.get("/news?unmuted=1").data.decode()
    assert "MorphOS 3.20" not in c.get("/").data.decode()
    assert "MorphOS 3.20" not in c.get("/my").data.decode()
    assert "MorphOS 3.20" in c.get("/news.atom").data.decode()                  # a feed is the same for everyone
    assert "MorphOS 3.20" not in c.get("/news.atom?mute=morphos").data.decode() # unless it says otherwise
    c.post("/my/mute", data={"remove": "morphos"})
    assert cookie(c)["mute"] == [] and "MorphOS 3.20" in c.get("/news").data.decode()


def test_settings_follow_the_account(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    c.post("/pin", data={"kind": "src", "value": "Sample"})
    c.post("/my/watch", data={"q": "exfat"})
    with c.session_transaction() as s:                                          # signs in on this browser
        s["user"] = {"login": "Visitor", "id": 7}
    assert b"saved with your GitHub account" in c.get("/my").data
    row = filled.execute("SELECT data FROM user_prefs WHERE login = 'visitor'").fetchone()
    assert row and json.loads(row[0])["src"] == ["Sample"] and json.loads(row[0])["watch"] == ["exfat"]
    # another browser: its own cookie joins what the account has
    other = client_for(filled, monkeypatch)
    other.post("/my/mute", data={"q": "pistorm"})
    with other.session_transaction() as s:
        s["user"] = {"login": "visitor", "id": 7}
    page = other.get("/my").data.decode()
    assert "“exfat”" in page and "★ Sample" in page
    assert json.loads(filled.execute("SELECT data FROM user_prefs").fetchone()[0])["mute"] == ["pistorm"]
    other.post("/my/watch", data={"q": "mui"})
    assert "“mui”" in c.get("/my").data.decode()                                # the first browser sees it at once
    # the account page says what is kept, and can delete it
    with c.session_transaction() as s:
        token = s.setdefault("csrf", "tok")
    acc = c.get("/account").data.decode()
    assert "2 followed topics" in acc and "1 muted word" in acc
    assert c.post("/account/forget", data={}).status_code == 400                # needs the form's token
    r = c.post("/account/forget", data={"csrf": token})
    assert r.status_code == 302 and filled.execute("SELECT COUNT(*) FROM user_prefs WHERE data LIKE '%mui%'").fetchone()[0] == 0


def test_a_cookie_never_outgrows_what_browsers_keep(filled, monkeypatch):
    import random
    import string
    c = client_for(filled, monkeypatch)
    rnd = random.Random(1)
    refused = False
    for _ in range(40):
        value = "".join(rnd.choice(string.ascii_letters) for _ in range(190))
        r = c.post("/pin", data={"kind": "src", "value": value})
        if "error=" in (r.location or ""):
            refused = True
            break
    assert refused and len(c.get_cookie("amigadex").value) <= 3800
    assert "Sign in with GitHub to keep more" in c.get(r.location).data.decode()


def test_news_page_takes_several_sources(filled):
    import feedparser
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    filled.execute("INSERT INTO news (url, title, source, fetched, published) VALUES ('https://x/o', 'Other item', 'Other', '2026-01-01', '2026-01-01')")
    filled.commit()
    both = feedparser.parse(c.get("/news.atom?source=Sample&source=Other").data).entries
    one = feedparser.parse(c.get("/news.atom?source=Other").data).entries
    assert len(both) == 4 and len(one) == 1


def test_sources_added_by_hand(filled, monkeypatch):
    from amigadex import submit
    from conftest import FIXTURES, FakeResponse, FakeSession
    monkeypatch.setenv("AMIGADEX_CRAWL_HOURS", "3")
    c = client_for(filled, monkeypatch)
    # something already indexed: pinned on the spot, and said so
    r = c.post("/my/add", data={"url": "https://github.com/alice/exfat-handler"}, follow_redirects=True)
    assert b"Already indexed as alice/exfat-handler" in r.data and b"Pinned for you" in r.data
    pid = filled.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    assert cookie(c)["proj"] == [pid]
    # something new: queued for everyone, shown as not indexed yet with the next refresh
    r = c.post("/my/add", data={"url": "https://example.org/rss"}, follow_redirects=True)
    assert b"Not indexed yet" in r.data and b"next refresh is in about" in r.data
    assert cookie(c)["wait"] == ["https://example.org/rss"]
    assert filled.execute("SELECT status, note FROM submissions WHERE url='https://example.org/rss'").fetchone()[:] == ("pending", "added from Your index")
    # a bad address is refused with the reason
    r = c.post("/my/add", data={"url": "https://www.youtube.com/watch?v=1"}, follow_redirects=True)
    assert b"does not index" in r.data
    # the refresh processes the queue: the feed becomes a source, and the visitor's next visit pins it
    web = FakeSession({"example.org/rss": FakeResponse(200, (FIXTURES / "news.rss").read_bytes())})
    submit.process(filled, {}, log=lambda *_: None, session=web)
    r = c.get("/my")
    assert b"Indexed." in r.data and b"Pinned for you" in r.data
    assert cookie(c)["wait"] == [] and "Sample Amiga news" in cookie(c)["src"]
    assert b"Sample Amiga news" in c.get("/my").data                              # a pinned source, from now on


def test_language_popup_hides_languages_everywhere(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    filled.execute("INSERT INTO news (url, title, source, language, fetched, published) VALUES ('https://x/cs', 'Česká zpráva', 'CZ', 'cs', '2026-09-29', '2026-09-29')")
    filled.commit()
    body = c.get("/").data
    assert b"\xf0\x9f\x8c\x90<span class=\"lang-codes\"> EN CS" in body and b"\xc4\x8ce\xc5\xa1tina" in body        # the popup lists what exists
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news").data
    r = c.post("/languages", data={"lang": ["en"], "back": "/news"})
    assert r.status_code == 302 and r.location.endswith("/news") and cookie(c)["nolang"] == ["cs"]
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/news").data                 # hidden on the news page
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/").data                     # and on the home page
    assert b"lang-codes\"> EN<" in c.get("/").data and b"EN CS" not in c.get("/").data
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news?language=cs").data         # asking for it explicitly still works
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news.atom").data                # feeds never read the cookie
    c.post("/pin", data={"kind": "src", "value": "CZ"})
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/my").data                   # the digest respects it too


def test_home_has_one_field_and_two_buttons(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    body = c.get("/").data
    assert body.count(b'name="q"') >= 1 and b"Who already did it?" in body and b'formaction="/check"' in body and b"required" in body
    r = c.get("/check?q=exfat+usb+handler")
    assert b"projects about" in r.data or b"look close to your idea" in r.data or b"Nothing very close" in r.data


def test_home_forum_panel_shows_two_threads_per_forum_with_their_words(filled, monkeypatch):
    from datetime import datetime, timedelta, timezone
    c = client_for(filled, monkeypatch)
    now = datetime.now(timezone.utc)
    for i in range(4):
        when = (now - timedelta(minutes=10 + i)).isoformat()
        filled.execute("INSERT INTO news (url, title, summary, source, fetched, published, kind, platforms) VALUES (?, ?, ?, ?, ?, ?, 'discussions', 'aros')",
                       (f"https://busy/t{i}", f"Busy thread {i}", "in Development · what the reply says", "Busy forum", when, when))
    filled.execute("INSERT INTO news (url, title, summary, source, fetched, published, kind) VALUES ('https://quiet/t', 'Quiet thread', '', "
                   "'Quiet forum', ?, ?, 'discussions')", ((now - timedelta(hours=5)).isoformat(),) * 2)
    filled.commit()
    page = c.get("/").data.decode()
    assert "Busy thread 0" in page and "Busy thread 1" in page and "Busy thread 2" not in page    # two per forum
    assert "Quiet thread" in page and "what the reply says" in page and "Development" in page
    assert "10 min ago" in page and "5 h ago" in page
    with c.session_transaction() as s:                                                           # an admin sees delete
        s["user"] = {"login": "jonx", "id": 1}
    monkeypatch.setenv("AMIGADEX_ADMINS", "jonx")
    disc = c.get("/news?kind=discussions").data.decode()
    assert "delete" in disc and 'class="inline admin"' not in disc


def test_the_intro_tip_closes_and_items_come_grouped_by_source(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    filled.execute("INSERT INTO news (url, title, source, fetched, published) VALUES ('https://x/o', 'Other item', 'Other', "
                   "'2026-09-22T00:00:00+00:00', '2026-09-22T00:00:00+00:00')")
    filled.commit()
    set_prefs(c, seen=OLD)
    page = c.get("/my").data.decode()
    assert "shows every source for now" in page
    news = page.split('id="news"')[1].split('id="threads"')[0]
    assert "Everything from Sample" in news and "Everything from Other" in news
    after_sample = news.split("Everything from Sample")[1]
    sample = after_sample.split("Everything from Other")[0]
    assert "MorphOS 3.20" in sample and "Other item" not in sample                 # each item under its own source
    assert c.post("/my/close", data={"tip": "nope"}).status_code == 400
    c.post("/my/close", data={"tip": "intro"})
    assert cookie(c)["closed"] == ["intro"] and "shows every source for now" not in c.get("/my").data.decode()


def test_results_can_be_sorted(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    page = c.get("/search?q=exfat").data.decode()
    assert "Sort:" in page and "<strong>most relevant</strong>" in page and "sort=newest" in page
    assert "<strong>newest</strong>" in c.get("/search?q=exfat&sort=newest").data.decode()
    assert c.get("/search?q=exfat&sort=bogus").status_code == 200                      # unknown sort: relevance
    news = c.get("/news?q=amiga&sort=newest").data.decode()
    assert "<strong>newest</strong>" in news
    check = c.get("/check?q=exfat+usb+filesystem&sort=stars").data.decode()
    assert "<strong>most stars</strong>" in check
    stars = [int(x) for x in __import__("re").findall(r"★ (\d+)", check)]
    assert stars == sorted(stars, reverse=True) and len(stars) > 1


def test_relevance_reads_short_queries_by_their_words():
    from amigadex import similarity as sim
    idf = {"ssh": 3.9, "client": 3.0, "web": 2.9, "browser": 3.1}
    terms = sim.query_terms("ssh client")
    assert terms == ["ssh", "client"]
    assert sim.coverage(terms, idf, "bebbossh-aros", "BebboSSH client for AROS", "") == 1.0     # glued words count
    assert sim.coverage(["web", "browser"], idf, "Voyager", "A Web Browser for Amiga computers", "") == 1.0
    assert sim.coverage(["web", "browser"], idf, "Amiga-E-Web-IDE", "", "", "runs in a browser") == \
        (2.9 + 0.5 * 3.1) / (2.9 + 3.1)                                                         # README counts half
    # a one-word query that a project is plainly about is close, though its cosine is low
    assert sim.relevance(0.45, 1.0, 1) >= 0.7 and sim.relevance(0.45, 0.0, 1) < 0.2
    # a described idea is mostly a matter of meaning
    assert sim.relevance(0.75, 0.3, 6) >= 0.7 > sim.relevance(0.5, 1.0, 6)


def test_footer_says_when_the_index_refreshes(filled, monkeypatch):
    from amigadex import db as _db, news as _news
    monkeypatch.setenv("AMIGADEX_CRAWL_HOURS", "3")
    c = client_for(filled, monkeypatch)
    page = c.get("/news").data.decode()
    assert "News and forums every hour. Everything else every 3 hours, next in a few minutes." in " ".join(page.split())
    _db.set_meta(filled, "phase:overlaps", _news.now_iso())
    _db.set_meta(filled, "phase:news", _news.now_iso())
    filled.commit()
    from amigadex.__main__ import CONFIG_PHASES, config_stamp
    from amigadex import DEFAULT_SOURCES
    for name in CONFIG_PHASES:
        _db.set_meta(filled, f"config:{name}", config_stamp(DEFAULT_SOURCES))
    filled.commit()
    page = c.get("/").data.decode()
    page = " ".join(page.split())
    assert "News and forums every hour, last read 1 min ago." in page                    # never "0 min"
    assert "Everything else every 3 hours, next in 2 h 59 min." in page or "Everything else every 3 hours, next in 3 h." in page


def test_package_feed_versions_are_one_line_for_all_architectures():
    from amigadex import news as _news
    feed = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>AROS Packages: new versions</title>
      <entry><title>pkg 1.8.0 (x86_64)</title><link href="https://p/packages/pkg/pkg?version=1.8.0&amp;arch=x86_64"/>
        <updated>2026-09-23T04:02:58Z</updated><summary>Installs and updates AROS software</summary></entry>
      <entry><title>pkg 1.8.0 (aarch64)</title><link href="https://p/packages/pkg/pkg?version=1.8.0&amp;arch=aarch64"/>
        <updated>2026-09-23T04:02:58Z</updated><summary>Installs and updates AROS software</summary></entry>
      <entry><title>yahzee 2.4 (x86_64)</title><link href="https://p/packages/contrib/yahzee?version=2.4&amp;arch=x86_64"/>
        <updated>2026-09-22T11:33:00Z</updated></entry></feed>"""
    rows = _news.parse_feed(feed, {"name": "aros-pkg", "feed": "x", "kind": "releases", "merge_arch": True})
    assert [(r["title"], r["url"]) for r in rows] == [
        ("pkg 1.8.0 (x86_64, aarch64)", "https://p/packages/pkg/pkg?version=1.8.0"),
        ("yahzee 2.4 (x86_64)", "https://p/packages/contrib/yahzee?version=2.4")]


def test_signed_in_settings_survive_a_lost_database_write(tmp_path, monkeypatch):
    """The database the site writes to is a working copy that can go back in time (a restart before it is copied
    back, a repair). The settings of signed-in visitors must not: a JSON mirror next to the store brings them back."""
    import shutil
    from amigadex import db as _db
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    store = str(tmp_path / "amigadex.db")
    _db.connect(store).close()
    app = create_app(store)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user"] = {"login": "Visitor", "id": 7}
    shutil.copyfile(store, tmp_path / "before.db")                       # the copy a restart would come back to
    c.post("/my/watch", data={"q": "pistorm"})
    c.post("/pin", data={"kind": "src", "value": "Sample"})
    assert (tmp_path / "amigadex.db.user_prefs.json").exists()
    shutil.copyfile(tmp_path / "before.db", store)                       # the write is lost...
    c2 = create_app(store).test_client()                                 # ...and the site starts again
    with c2.session_transaction() as s:
        s["user"] = {"login": "visitor", "id": 7}
        s["prefs_merged"] = True
    page = c2.get("/my").data.decode()
    assert "“pistorm”" in page and "★ Sample" in page                     # nothing lost
    # a deletion is not undone by an older copy either
    with c2.session_transaction() as s:
        token = s.setdefault("csrf", "tok")
    shutil.copyfile(store, tmp_path / "with_row.db")
    c2.post("/account/forget", data={"csrf": token})
    shutil.copyfile(tmp_path / "with_row.db", store)                      # the deletion is lost...
    conn = _db.connect(store)
    _db.restore_prefs_mirror(conn, store, log=lambda *_: None)           # ...the mirror removes the row again
    assert conn.execute("SELECT COUNT(*) FROM user_prefs WHERE login = 'visitor'").fetchone()[0] == 0
    # and settings newer than the mirror stay as they are
    conn.execute("INSERT INTO user_prefs VALUES ('other', '{}', '2999-01-01T00:00:00+00:00')")
    conn.commit()
    _db.restore_prefs_mirror(conn, store, log=lambda *_: None)
    assert conn.execute("SELECT COUNT(*) FROM user_prefs WHERE login = 'other'").fetchone()[0] == 1


def test_releases_show_a_few_per_source_on_home_and_in_the_index(filled, monkeypatch):
    from datetime import datetime, timedelta, timezone
    c = client_for(filled, monkeypatch)
    now = datetime.now(timezone.utc)
    for i in range(8):                                                     # a busy upload feed...
        when = (now - timedelta(minutes=i)).isoformat()
        filled.execute("INSERT INTO news (url, title, source, fetched, published, kind) VALUES (?, ?, 'Aminet uploads', ?, ?, 'releases')",
                       (f"https://aminet/{i}", f"file{i}.lha", when, when))
    when = (now - timedelta(hours=5)).isoformat()                          # ...and a quiet package feed
    filled.execute("INSERT INTO news (url, title, source, fetched, published, kind) VALUES ('https://pkg/1', 'pkg 1.8.0 (x86_64)', "
                   "'AROS packages (aros-pkg)', ?, ?, 'releases')", (when, when))
    filled.commit()
    home = c.get("/").data.decode()
    assert "New releases" in home and "pkg 1.8.0" in home and "file2.lha" in home and "file3.lha" not in home
    set_prefs(c, seen=OLD)
    mine = c.get("/my").data.decode().split('id="releases"')[1]
    assert "pkg 1.8.0" in mine and "file3.lha" in mine and "file4.lha" not in mine     # every source, four each


def test_links_per_source_is_a_setting(filled, monkeypatch):
    """A long list to scan in one go: the visitor chooses how many links each source shows, and it is kept."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    news.store(filled, [{"source": "English Amiga Board", "url": f"https://eab.example/t{i}", "title": f"EAB thread {i}",
                         "published": (now - timedelta(minutes=i)).isoformat(), "kind": "discussions",
                         "summary": "", "language": "en", "platforms": ""} for i in range(120)])
    filled.commit()
    c = client_for(filled, monkeypatch)
    threads = lambda: c.get("/my?since=24h").data.decode().split('id="threads"')[1].split("</section>")[0]  # noqa: E731
    assert threads().count("EAB thread") == 8                         # a few by default
    r = c.post("/my/per", data={"per": "100", "back": "/my?since=24h"})
    assert r.status_code == 302 and r.location.endswith("/my?since=24h") and cookie(c)["per"] == 100
    assert threads().count("EAB thread") == 100 and "20 more →" in threads()
    c.post("/my/per", data={"per": "500"})
    assert threads().count("EAB thread") == 120 and "all →" in threads()
    assert c.post("/my/per", data={"per": "7"}).status_code == 400   # only the offered choices
    set_prefs(c, src=["Sample"])                                      # an older cookie, without the setting
    assert cookie(c).get("per") is None and threads().count("EAB thread") == 0
    assert 'value="0" selected' in c.get("/my").data.decode()


def test_an_item_that_appears_late_is_still_unread(filled, monkeypatch):
    """amiga-news.de's English feed dates a story from the German original, hours before it appears: what a
    reader has not seen yet must count as unread, whatever date it carries."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    news.store(filled, [{"source": "amiga-news.de", "url": "https://amiga-news.de/late", "title": "Tetris variant: Kestrel 1.4",
                         "published": (now - timedelta(hours=14)).isoformat(), "kind": "", "summary": "",
                         "language": "en", "platforms": ""}])
    filled.commit()
    c = client_for(filled, monkeypatch)
    set_prefs(c, seen=(now - timedelta(hours=2)).isoformat())       # marked read two hours ago, before it arrived
    assert "Tetris variant: Kestrel 1.4" in c.get("/my").data.decode()
    page = c.get("/my?since=24h").data.decode()
    item = page.split("Tetris variant")[0].rsplit("<li>", 1)[1]
    assert 'class="unread"' in item                                   # and flagged unread in a time window


def test_news_page_tells_about_the_chosen_source(filled, monkeypatch):
    news.store(filled, [{"source": "amiga-news.de", "url": "https://amiga-news.de/a", "title": "Lower case first",
                         "published": "2026-10-01T10:00:00+00:00", "kind": "", "summary": "", "language": "en",
                         "platforms": ""}])
    filled.execute("INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES "
                   "('news', 'amiga-news.de', '2026-10-06T05:42:00+00:00', 1, 3, '30 items, 3 new')")
    filled.commit()
    c = client_for(filled, monkeypatch)
    page = c.get("/news").data.decode()
    options = page.split('<legend>Sites</legend>')[1].split("</fieldset>")[0]
    assert options.index("amiga-news.de") < options.index("Sample")    # sorted without regard to case
    card = c.get("/news?source=amiga-news.de").data.decode().split('class="source-card"')[1].split("</section>")[0]
    assert "In the index since" in card and "30 items, 3 new" in card
    assert "Feed read" in card and "every hour" in card and "Lower case first" in card
    assert 'class="source-card"' not in c.get("/news").data.decode()
