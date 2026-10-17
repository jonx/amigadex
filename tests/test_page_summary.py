"""A feed with titles only (amiga-news.de): the first lines of each new article come from its page, read once."""

from amigadex import news
from conftest import FakeResponse, FakeSession

FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Home assistant client: ami2ha 0.5</title><link>https://news.example/AN-88.html</link>
<pubDate>Fri, 16 Oct 2026 22:02:49 +0200</pubDate></item></channel></rss>"""
PAGE = b"""<html><body><table><tr><td width="85%" valign="top"><a href="x">Title</a><br><font size="2">
ami2ha is a native AmigaOS client for the "Home Assistant" system (<a href="/old">we reported</a>).
<br><br>Version 0.5 now features tabs. (<a href="/i#dr">dr</a>)<br><br>
[<a href="/AN-88.html">News message</a>]</font></td></tr></table></body></html>"""
SRC = {"name": "amiga-news.de", "feed": "https://news.example/rss", "language": "en", "summary_from_page": True,
       "summary_pattern": '<td width="85%" valign="top">.*?<font size="2">(.*?)\\[<a href='}


def test_snippet_from_the_article_page(conn):
    session = FakeSession({"news.example/rss": FakeResponse(200, FEED), "news.example/AN-88": FakeResponse(200, PAGE)})
    news.crawl(conn, [SRC], session=session, log=lambda *_: None, sleep=lambda *_: None)
    summary = conn.execute("SELECT summary FROM news").fetchone()[0]
    assert summary == ('ami2ha is a native AmigaOS client for the "Home Assistant" system (we reported). '
                       'Version 0.5 now features tabs.')
    news.crawl(conn, [SRC], session=session, log=lambda *_: None, sleep=lambda *_: None)
    assert sum("AN-88" in u for u, _ in session.calls) == 1                   # the page is read once
    assert conn.execute("SELECT summary FROM news").fetchone()[0] == summary  # the empty feed text does not erase it


def test_articles_indexed_before_get_their_snippet_once(conn):
    news.store(conn, [{"url": "https://news.example/AN-88.html", "title": "Home assistant client: ami2ha 0.5",
                       "summary": "", "source": "amiga-news.de", "language": "en", "published": None, "platforms": ""}])
    session = FakeSession({"news.example/rss": FakeResponse(304, b""), "news.example/AN-88": FakeResponse(200, PAGE)})
    news.crawl(conn, [SRC], session=session, log=lambda *_: None, sleep=lambda *_: None)
    assert conn.execute("SELECT summary FROM news").fetchone()[0].startswith("ami2ha is a native")
