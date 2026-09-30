import json

from amigadex.web import create_app


def client_for(conn, monkeypatch):
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    return create_app(conn.execute("PRAGMA database_list").fetchone()["file"]).test_client()


import base64


def cookie(c):
    raw = c.get_cookie("amigadex")
    return json.loads(base64.urlsafe_b64decode(raw.value + "=" * (-len(raw.value) % 4))) if raw else {}


def set_prefs(c, **p):
    data = {"src": [], "pf": [], "site": [], "proj": [], "seen": None, **p}
    c.set_cookie("amigadex", base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("="))


def test_pins_live_in_a_cookie_only(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    r = c.get("/my")
    assert r.status_code == 200 and b"without an account" in r.data and b"Sample" in r.data   # every source, to pin
    r = c.post("/pin", data={"kind": "src", "value": "Sample", "back": "/news"})
    assert r.status_code == 302 and r.location.endswith("/news")
    assert cookie(c)["src"] == ["Sample"]
    assert b"\xe2\x98\x85 pinned" in c.get("/news").data                       # the source shows as pinned on its items
    c.post("/pin", data={"kind": "pf", "value": "aros"})
    c.post("/pin", data={"kind": "src", "value": "Sample"})                     # toggle off
    assert cookie(c)["src"] == [] and cookie(c)["pf"] == ["aros"]
    assert c.post("/pin", data={"kind": "nope", "value": "x"}).status_code == 400
    assert c.post("/pin", data={"kind": "site", "value": "abc"}).status_code == 400
    assert filled.execute("SELECT COUNT(*) FROM meta WHERE key LIKE '%pin%'").fetchone()[0] == 0   # nothing server-side


def test_digest_shows_what_is_new_from_the_pins(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    c.post("/pin", data={"kind": "src", "value": "Sample"})
    pid = filled.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    c.post("/pin", data={"kind": "proj", "value": str(pid)})
    set_prefs(c, src=["Sample"], proj=[pid], seen="2020-01-01T00:00:00+00:00")   # last visit long ago
    r = c.get("/my")
    assert b"MorphOS 3.20" in r.data and b"digest" in r.data and b"alice/exfat-handler" in r.data
    assert b"/news.atom?source=Sample" in r.data                               # the same digest for a feed reader
    seen = cookie(c)["seen"]
    assert seen
    set_prefs(c, src=["Sample"], proj=[pid], seen="2030-01-01T00:00:00+00:00")
    assert b"Nothing new from your sources" in c.get("/my").data              # already seen everything
    # platforms narrow the digest
    set_prefs(c, src=["Sample"], pf=["morphos"])
    r = c.get("/my")
    assert b"MorphOS 3.20" in r.data and b"PiStorm" not in r.data
    # a broken cookie is just an empty one
    c.set_cookie("amigadex", "{not json")
    assert c.get("/my").status_code == 200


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
    assert filled.execute("SELECT status, note FROM submissions WHERE url='https://example.org/rss'").fetchone()[:] == ("pending", "added from My Amigadex")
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
    assert b"\xf0\x9f\x8c\x90 EN CS" in body and b"\xc4\x8ce\xc5\xa1tina" in body        # the popup lists what exists
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news").data
    r = c.post("/languages", data={"lang": ["en"], "back": "/news"})
    assert r.status_code == 302 and r.location.endswith("/news") and cookie(c)["nolang"] == ["cs"]
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/news").data                 # hidden on the news page
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/").data                     # and on the home page
    assert b"\xf0\x9f\x8c\x90 EN" in c.get("/").data and b"EN CS" not in c.get("/").data
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news?language=cs").data         # asking for it explicitly still works
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" in c.get("/news.atom").data                # feeds never read the cookie
    c.post("/pin", data={"kind": "src", "value": "CZ"})
    assert b"\xc4\x8cesk\xc3\xa1 zpr\xc3\xa1va" not in c.get("/my").data                   # the digest respects it too


def test_home_has_one_field_and_two_buttons(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    body = c.get("/").data
    assert body.count(b'name="q"') >= 1 and b"Who already did it?" in body and b'formaction="/check"' in body and b"required" in body
    r = c.get("/check?q=exfat+usb+handler")
    assert b"look close to your idea" in r.data or b"Nothing very close" in r.data
