"""Pinning a forum thread (not its forum), a quiet pinned blog, and sites that answer with a bot check."""

from datetime import datetime, timedelta, timezone

from amigadex import news, sites
from test_blogs import blog_crawl
from test_my import client_for


def thread(conn, url, title, minutes_ago):
    t = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    news.store(conn, [{"url": url, "title": title, "summary": "in Hardware · words", "source": "A forum", "language": "en",
                       "published": t, "platforms": "", "kind": "discussions", "weight": 1}])


def test_pin_a_thread_not_its_forum(filled, monkeypatch):
    thread(filled, "https://forum.example/thread/42", "My A1200 will not boot", 30)
    thread(filled, "https://forum.example/viewtopic.php?post_id=7", "Gotek firmware", 20)
    c = client_for(filled, monkeypatch)
    page = c.get("/news?kind=discussions").data.decode()
    assert "Pin this thread in your index" in page and "Pin this forum in your index" in page
    c.post("/pin", data={"kind": "thr", "value": "https://forum.example/thread/42"})
    c.post("/pin", data={"kind": "thr", "value": "title:gotek firmware"})
    my = c.get("/my").data.decode()
    pinned = my.split('id="pinned-threads"')[1].split("</section>")[0]
    assert "My A1200 will not boot" in pinned and "Gotek firmware" in pinned
    # a forum whose links name a post: a new reply has another URL, the pin follows the thread
    thread(filled, "https://forum.example/viewtopic.php?post_id=9", "Re: Gotek firmware", 1)
    pinned = c.get("/my").data.decode().split('id="pinned-threads"')[1].split("</section>")[0]
    assert "post_id=9" in pinned and "no longer in the index" not in pinned
    assert "A forum" not in c.get("/my").data.decode().split('id="sources"')[1].split('class="chip on"')[0][-200:]


def test_a_pinned_blog_shows_its_latest_post_when_nothing_is_unread(filled, monkeypatch):
    blog_crawl(filled)                          # posts dated days before: already read
    c = client_for(filled, monkeypatch)
    c.post("/pin", data={"kind": "src", "value": "A blog"})
    c.post("/my/read")
    blogs = c.get("/my").data.decode().split('id="blogs"')[1].split("</section>")[0]
    assert "nothing new" in blogs and "latest:" in blogs and "blog.example" in blogs and "source pinned" not in blogs


def test_a_bot_check_page_is_not_the_site():
    page = sites.parse_html("<html><head><title>Making sure you're not a bot!</title></head><body>Anubis</body></html>")
    assert page["title"] == "" and page["text"] == "" and page["noindex"]


def test_old_bot_check_titles_are_forgotten(conn):
    conn.execute("INSERT INTO sites (host, home, title, status, first_seen) VALUES ('eab.abime.net', 'https://eab.abime.net/', "
                 "'Making sure you''re not a bot!', 'active', '2026-01-01')")
    sites.forget_challenges(conn)
    assert conn.execute("SELECT title FROM sites WHERE host = 'eab.abime.net'").fetchone()[0] == ""
