from amigadex import news, scrape
from conftest import FIXTURES, FakeResponse, FakeSession


def test_obligement_home_page():
    src = {"name": "Obligement", "feed": "http://obligement.free.fr/", "scraper": "obligement", "language": "fr"}
    rows = news.parse_feed((FIXTURES / "obligement.html").read_bytes(), src)
    assert len(rows) >= 2
    first = rows[0]
    assert first["published"].startswith("2026-09-16") and first["language"] == "fr"
    assert first["url"] == "http://obligement.free.fr/articles/itwjamesjacobs.php"
    assert "James Jacobs" in first["title"] and "&" not in first["title"]           # decoded, tags stripped
    assert rows[1]["url"].endswith("aca500plus_boitieracrylic.php") and "classic-hw" in rows[1]["platforms"]


def test_morphos_team_news_page():
    src = {"name": "MorphOS Team", "feed": "https://www.morphos-team.net/news", "scraper": "morphos-team",
           "language": "en", "platforms": ["morphos"]}
    rows = news.parse_feed((FIXTURES / "morphos_news.html").read_bytes(), src)
    assert [r["title"] for r in rows][:2] == ["MorphOS 3.20 - Public Release",
                                              "MorphOS Software Development Kit 3.20 (May 2026) - Public Release"]
    assert rows[0]["published"].startswith("2026-05-30") and rows[0]["platforms"] == "morphos"
    assert rows[0]["url"] == "https://www.morphos-team.net/news#morphos-3-20-public-release"
    assert rows[0]["summary"].startswith("The MorphOS development team is proud")
    assert len({r["url"] for r in rows}) == len(rows)


def test_scrapers_run_in_the_news_crawl(conn):
    src = {"name": "MorphOS Team", "feed": "https://www.morphos-team.net/news", "scraper": "morphos-team"}
    session = FakeSession({"morphos-team.net/news": FakeResponse(200, (FIXTURES / "morphos_news.html").read_bytes())})
    assert news.crawl(conn, [src], session=session, log=lambda *_: None) == 3


def test_forum_panels_give_one_line_per_thread():
    cases = [("morphzone", "morph-zone", "Papio-Design", "topic_id=14297", "in Applications"),
             ("amigaworld", "amigaworld", "oh no!!!!", "topic_id=43549", ""),
             ("arosworld", "arosworld", "fatal network on qemu 260912-pc-x86_64", "thread_id=2121", "in General Chat")]
    for fixture, scraper, title, urlpart, forum in cases:
        src = {"name": fixture, "feed": "x", "scraper": scraper, "kind": "discussions"}
        rows = news.parse_feed((FIXTURES / f"{fixture}.html").read_bytes(), src)
        assert rows and rows[0]["title"] == title and urlpart in rows[0]["url"] and rows[0]["summary"] == forum, fixture
        assert rows[0]["published"] and rows[0]["published"].startswith("2026-09-30"), fixture
        assert "#" not in rows[0]["url"] and "pid=" not in rows[0]["url"], fixture        # the thread, not the post
        assert len({r["url"] for r in rows}) == len(rows) and all(r["kind"] == "discussions" for r in rows)


def test_discussion_feeds_collapse_posts_into_threads(conn):
    feed = b'''<rss><channel>
      <item><title>Re: Amelinium - New Amiga Web Browser</title><link>https://eab.abime.net/showthread.php?t=123&amp;p=999#post999</link>
            <description>a long reply that goes on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on and on</description>
            <pubDate>Tue, 30 Sep 2026 10:00:00 GMT</pubDate></item>
      <item><title>Amelinium - New Amiga Web Browser</title><link>https://eab.abime.net/showthread.php?t=123</link>
            <description>the first post</description><pubDate>Mon, 29 Sep 2026 10:00:00 GMT</pubDate></item>
      <item><title>Re: Something else</title><link>https://eab.abime.net/showthread.php?t=124&amp;p=1000#post1000</link>
            <pubDate>Tue, 30 Sep 2026 09:00:00 GMT</pubDate></item></channel></rss>'''
    src = {"name": "EAB", "feed": "x", "kind": "discussions"}
    rows = news.parse_feed(feed, src)
    assert [r["url"] for r in rows] == ["https://eab.abime.net/showthread.php?t=123", "https://eab.abime.net/showthread.php?t=124"]
    assert rows[0]["title"] == "Amelinium - New Amiga Web Browser" and rows[0]["published"].startswith("2026-09-30")
    assert len(rows[0]["summary"]) <= news.DISCUSSION_EXCERPT + 1                         # an excerpt, not the post
    assert news.store(conn, rows) == 2
    assert news.store(conn, rows) == 0                                                     # nothing new
    rows[0]["published"] = "2026-10-01T00:00:00+00:00"                                     # a new reply
    assert news.store(conn, rows) == 1
    assert conn.execute("SELECT published FROM news WHERE url LIKE '%t=123'").fetchone()[0].startswith("2026-10-01")


def test_thread_url_keeps_what_identifies_the_thread():
    assert news.thread_url("https://eab.abime.net/showthread.php?t=122494&goto=newpost") == "https://eab.abime.net/showthread.php?t=122494"
    assert news.thread_url("https://eab.abime.net/showthread.php?t=5&p=99#post99") == "https://eab.abime.net/showthread.php?t=5"
    assert news.thread_url("https://x/viewtopic.php?topic_id=43549&forum=41&start=20") == "https://x/viewtopic.php?topic_id=43549&forum=41"
    assert news.thread_url("https://www.amigans.net/modules/newbb/viewtopic.php?post_id=1234#forumpost1234") == \
        "https://www.amigans.net/modules/newbb/viewtopic.php?post_id=1234"     # only a post number: kept, one line per post
    assert news.thread_url("https://x/forum/thread-slug/#comment-3") == "https://x/forum/thread-slug/"


def test_newbb_replies_to_one_thread_make_one_line(conn):
    feed = b'''<?xml version="1.0"?><rss version="2.0"><channel><title>Amigans</title>
      <item><title>Re: New multi-core kernel [by graff]</title>
            <link>https://www.amigans.net/modules/newbb/viewtopic.php?post_id=20</link>
            <pubDate>Wed, 30 Sep 2026 12:00:00 GMT</pubDate></item>
      <item><title>Re: New multi-core kernel [by A__P]</title>
            <link>https://www.amigans.net/modules/newbb/viewtopic.php?post_id=19</link>
            <pubDate>Wed, 30 Sep 2026 11:00:00 GMT</pubDate></item>
      <item><title>Re: G-Wars [by 328gts]</title>
            <link>https://www.amigans.net/modules/newbb/viewtopic.php?post_id=18</link>
            <pubDate>Wed, 30 Sep 2026 10:00:00 GMT</pubDate></item></channel></rss>'''
    src = {"name": "Amigans.net forum", "feed": "x", "kind": "discussions"}
    rows = news.parse_feed(feed, src)
    assert [(r["title"], r["url"][-2:]) for r in rows] == [("New multi-core kernel", "20"), ("G-Wars", "18")]
    # what an older crawl stored: one line per post, with the author in the title
    for pid, who, when in ((19, "A__P", "2026-09-30T11:00:00+00:00"), (17, "kas1e", "2026-09-30T09:00:00+00:00")):
        conn.execute("INSERT INTO news (url, title, source, published, fetched, kind) VALUES (?, ?, ?, ?, ?, 'discussions')",
                     (f"https://www.amigans.net/modules/newbb/viewtopic.php?post_id={pid}", f"Re: New multi-core kernel [by {who}]",
                      "Amigans.net forum", when, when))
    assert news.store(conn, rows) == 2                         # a new reply, and a new thread
    lines = conn.execute("SELECT title, url FROM news WHERE source = 'Amigans.net forum' ORDER BY url").fetchall()
    assert [(t, u[-2:]) for t, u in lines] == [("G-Wars", "18"), ("New multi-core kernel", "20")]
    assert news.store(conn, rows) == 0                         # the same feed again: nothing new
    older = [dict(rows[0], url="https://www.amigans.net/modules/newbb/viewtopic.php?post_id=16", published="2026-09-29T00:00:00+00:00")]
    assert news.store(conn, older) == 0                        # an older post never replaces the newest one
    assert conn.execute("SELECT COUNT(*) FROM news WHERE url LIKE '%post_id=16'").fetchone()[0] == 0


def test_morphos_team_dates_in_every_format():
    page = """<story><headline>MorphOS 2.6 - Public Release</headline><p>text</p><date>10.10.10 10:10</date></story>
    <story><headline>MorphOS 2.0 - Public Release Scheduled <br></headline>
      <date style="margin-bottom: 10px;">April 1, 2008</date></story>"""
    rows = scrape.morphos_team(page, {"name": "MorphOS Team"})
    assert [r["published"][:10] for r in rows] == ["2010-10-10", "2008-04-01"]     # never undated, so never "today"


def test_older_forum_lines_are_tidied_once(conn):
    rows = [("viewtopic.php?post_id=19", "Re: New multi-core kernel [by A__P]", "2026-09-30T11:00:00+00:00"),
            ("viewtopic.php?post_id=20", "Re: New multi-core kernel [by graff]", "2026-09-30T12:00:00+00:00"),
            ("viewtopic.php?post_id=18", "Re: G-Wars [by 328gts]", "2026-09-30T10:00:00+00:00"),
            ("showthread.php?t=5", "Re: Kept as is", "2026-09-30T10:00:00+00:00")]
    for url, title, when in rows:
        conn.execute("INSERT INTO news (url, title, source, published, fetched, kind) VALUES (?, ?, 'Forum', ?, ?, 'discussions')",
                     (f"https://forum.example/{url}", title, when, when))
    conn.commit()
    news.crawl(conn, [], log=lambda *_: None)                     # no source at all: only the tidying runs
    got = conn.execute("SELECT url, title FROM news ORDER BY url").fetchall()
    assert [(u.rsplit("/", 1)[1], t) for u, t in got] == [
        ("showthread.php?t=5", "Kept as is"), ("viewtopic.php?post_id=18", "G-Wars"),
        ("viewtopic.php?post_id=20", "New multi-core kernel")]
    conn.execute("UPDATE news SET title = 'Re: X [by y]' WHERE url LIKE '%post_id=18'")
    conn.commit()
    news.crawl(conn, [], log=lambda *_: None)                     # once only: later crawls leave titles alone
    assert conn.execute("SELECT title FROM news WHERE url LIKE '%post_id=18'").fetchone()[0] == "Re: X [by y]"


def test_forum_excerpts_keep_the_words_of_the_post_only():
    ex = news.forum_excerpt
    assert ex("---Quote (Originally by phx)--- It all becomes pointless ---End Quote--- I disagree, it is fun.") == "I disagree, it is fun."
    assert ex("---Quote (Originally by phx)--- a quote cut by the feed...") == ""            # only someone else's words
    assert ex("AmigaOS4::G-Wars @NovaCoder sweet &lt;img class=\"imgsmile\" src=\"https://x/smil", "Re: G-Wars [by y]") \
        == "in AmigaOS4 · @NovaCoder sweet"
    assert ex("AmigaOS4::Kernel @trixieQuote: trixie wrote:@A__P Thanks", "Kernel") == "in AmigaOS4 · @trixie @A__P Thanks"
    assert ex("Quote from: jaymanu on September 30, 2026, 05:08:37 PM Thanks, my buster chip is -09") == "Thanks, my buster chip is -09"
    assert ex("in Hardware") == "in Hardware"                                                 # a scraper's board alone
    assert len(ex("word " * 200)) <= news.DISCUSSION_EXCERPT + 1


def test_smf_post_links_point_to_their_topic():
    assert news.thread_url("https://forum.amiga.org/index.php?topic=77751.msg866362#msg866362") == \
        "https://forum.amiga.org/index.php?topic=77751"
    assert news.thread_url("https://forum.amiga.org/index.php?topic=77751.15") == "https://forum.amiga.org/index.php?topic=77751"


def test_ppa_forum_latest_threads():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 10, 2, 13, 0, tzinfo=timezone(timedelta(hours=2)))       # the day the fixture was saved
    src = {"name": "PPA.pl forum", "feed": "x", "scraper": "ppa-forum", "kind": "discussions", "language": "pl"}
    page = (FIXTURES / "ppa_forum.html").read_bytes().decode("iso-8859-2")
    rows = scrape.ppa_forum(page, src, now=now)
    assert len(rows) >= 90 and all(r["published"] for r in rows)                   # every date format read
    first = rows[0]
    assert first["title"] == "Aveterna - online - beta testy" and first["summary"] == "in Strefa Gier"
    assert first["url"] == "https://www.ppa.pl/forum/strefa-gier/49382/aveterna-online-beta-testy"
    assert first["published"] == "2026-10-02T10:52:00+00:00"                        # 12:52 in Warsaw
    assert not [r for r in rows if "/komentarze/" in r["url"]]                       # news comments stay out
    assert rows[-1]["published"].startswith("2026-09-01")                            # "01.09 15:44": this year
    assert len({r["url"] for r in rows}) == len(rows)


def test_a_source_can_read_one_feed_per_forum(conn):
    def feed(*items):
        body = "".join(f"<item><title>{t}</title><link>https://eab.example/showthread.php?t={tid}&amp;goto=newpost</link>"
                       f"<category>{forum}</category><pubDate>{when}</pubDate><description>{text} words of the post</description></item>"
                       for t, tid, forum, when, text in items)
        return FakeResponse(200, f'<?xml version="1.0"?><rss version="2.0"><channel><title>EAB</title>{body}</channel></rss>'.encode())
    news_item = ("Sonic 060", 1, "News", "Sat, 03 Oct 2026 18:38:03 GMT", "a reply")
    web = FakeSession({
        "forumids=17": feed(news_item, ("Populous", 2, "Retrogaming General Discussion", "Sat, 03 Oct 2026 18:42:00 GMT", "nice")),
        "forumids=69": feed(news_item, ("Bubble Bobble AGA", 3, "project.Amiga Game Factory", "Sat, 03 Oct 2026 18:01:00 GMT", "port")),
        "lastpost=1": feed(news_item),
    })
    src = {"name": "EAB", "feed": "https://eab.example/external.php?lastpost=1", "kind": "discussions",
           "feed_template": "https://eab.example/external.php?lastpost=1&forumids={id}", "feed_ids": [17, 69]}
    news.crawl(conn, [src], session=web, log=lambda *_: None, sleep=lambda *_: None)
    got = conn.execute("SELECT title, summary FROM news ORDER BY title").fetchall()
    assert [(t, s.split(" · ")[0]) for t, s in got] == [
        ("Bubble Bobble AGA", "in project.Amiga Game Factory"), ("Populous", "in Retrogaming General Discussion"), ("Sonic 060", "in News")]
    assert conn.execute("SELECT message FROM crawl_log").fetchone()[0] == "3 items, 3 new"     # Sonic once, not three times
