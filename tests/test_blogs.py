"""Blogs: their posts keep a picture, have their own page, and are found by the site search."""

from amigadex import news
from conftest import FakeResponse, FakeSession
from test_my import client_for

BLOG = b"""<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"
  xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>A blog</title>
<item><title>Restoring a dusty A1200 motherboard</title><link>https://blog.example/a1200</link>
  <pubDate>Mon, 05 Oct 2026 10:00:00 GMT</pubDate>
  <description>Recapping and cleaning an A1200 board found in an attic, step by step with photos.</description>
  <content:encoded><![CDATA[<p><img src="https://blog.example/wp-includes/images/smilies/smile.png">
  <img src="/uploads/board.jpg" alt=""> Recapping the board.</p>]]></content:encoded></item>
<item><title>Thumbnail post about Workbench</title><link>https://blog.example/wb</link>
  <media:thumbnail url="https://cdn.example/wb.png"/>
  <description>Workbench 3.2 tips for everyday use on a real Amiga.</description></item>
<item><title>No picture at all for this post</title><link>https://blog.example/text</link>
  <description>Only words here, about AmigaOS 4 and its new update.</description></item>
</channel></rss>"""


def blog_crawl(conn):
    src = {"name": "A blog", "feed": "https://blog.example/feed", "language": "en", "kind": "blogs"}
    news.crawl(conn, [src], session=FakeSession({"blog.example/feed": FakeResponse(200, BLOG)}), log=lambda *_: None)


def test_blog_posts_keep_their_picture(conn):
    blog_crawl(conn)
    images = dict(conn.execute("SELECT url, image FROM news WHERE kind = 'blogs'").fetchall())
    assert images == {"https://blog.example/a1200": "https://blog.example/uploads/board.jpg",   # smiley skipped, made absolute
                      "https://blog.example/wb": "https://cdn.example/wb.png", "https://blog.example/text": ""}


def test_blogs_page_and_search(filled, monkeypatch):
    blog_crawl(filled)
    c = client_for(filled, monkeypatch)
    page = c.get("/blogs").data.decode()
    assert "Restoring a dusty A1200" in page and 'src="https://cdn.example/wb.png"' in page
    assert 'referrerpolicy="no-referrer"' in page and "A blog" in page
    assert "Restoring" not in c.get("/news").data.decode()                   # not in the news list
    assert "Restoring" in c.get("/news?kind=blogs").data.decode()
    assert "Restoring" in c.get("/search?q=attic").data.decode()              # but found by the site search
    assert "Restoring" not in c.get("/blogs?source=Other").data.decode()
    assert c.get("/blogs?kind=x&page=2").status_code == 200
    assert 'href="/blogs"' in c.get("/").data.decode()


def test_a_post_without_picture_takes_its_link_preview(conn):
    page = b'<html><head><meta property="og:image" content="/img/cover.jpg"></head></html>'
    src = {"name": "A blog", "feed": "https://blog.example/feed", "language": "en", "kind": "blogs"}
    session = FakeSession({"blog.example/feed": FakeResponse(200, BLOG), "blog.example/text": FakeResponse(200, page)})
    news.crawl(conn, [src], session=session, log=lambda *_: None, sleep=lambda *_: None)
    assert conn.execute("SELECT image FROM news WHERE url = 'https://blog.example/text'").fetchone()[0] == \
        "https://blog.example/img/cover.jpg"
    assert sum("blog.example/a1200" in u for u, _ in session.calls) == 0       # a post with a picture: page not read
    news.crawl(conn, [src], session=session, log=lambda *_: None, sleep=lambda *_: None)
    assert sum("blog.example/text" in u for u, _ in session.calls) == 1       # read once, not at every crawl


def test_blogs_in_your_index(filled, monkeypatch):
    blog_crawl(filled)
    filled.execute("UPDATE news SET fetched = ?, published = ? WHERE kind = 'blogs'", (news.now_iso(), news.now_iso()))
    filled.commit()
    c = client_for(filled, monkeypatch)
    page = c.get("/my").data.decode()
    assert 'id="blogs"' in page and "Restoring a dusty A1200" in page and "/blogs?source=A+blog" in page
    c.post("/my/read")
    assert "Restoring a dusty A1200" not in c.get("/my").data.decode().split('id="blogs"')[1].split("</section>")[0]


def test_the_address_of_a_blog_chooses_that_blog(filled, monkeypatch):
    blog_crawl(filled)
    c = client_for(filled, monkeypatch)
    for q in ("https://arosnews.github.io/", "arosnews.github.io", "www.arosnews.github.io/feed.xml",
              "https://arosnews.github.io/aros-x86-spring-2026/"):                # its site, its feed, one of its posts
        r = c.get("/blogs", query_string={"q": q})
        assert r.status_code == 302 and r.location.endswith("/blogs?source=AROS+News"), q
    r = c.get("/blogs", query_string={"q": "http://blog.example/wb"})                # known by its posts only
    assert r.status_code == 302 and r.location.endswith("/blogs?source=A+blog")
    page = c.get(r.location).data.decode()
    assert "<option selected>A blog</option>" in page and "Restoring a dusty A1200" in page
    for q in ("A1200 motherboard", "exfat.device", "https://unknown.example/"):  # words, a file name, another site
        assert c.get("/blogs", query_string={"q": q}).status_code == 200, q
    assert c.get("/blogs", query_string={"q": "blog.example", "source": "A blog"}).status_code == 200
