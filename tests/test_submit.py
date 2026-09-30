import json

import pytest

from amigadex import submit
from amigadex.web import create_app
from conftest import FIXTURES, FakeResponse, FakeSession


def test_classify():
    assert submit.classify("https://github.com/alice/exfat-handler.git#readme") == ("repo", "https://github.com/alice/exfat-handler")
    assert submit.classify("https://gitlab.com/group/sub/proj") == ("repo", "https://gitlab.com/group/sub")
    assert submit.classify("https://www.example.org/feed/") == ("feed", "https://www.example.org/feed/")
    assert submit.classify("https://example.org/news.xml") == ("feed", "https://example.org/news.xml")
    assert submit.classify("https://eab.abime.net/external.php?type=RSS2")[0] == "feed"
    assert submit.classify("https://example.org/forum/")[0] == "site"
    for bad in ("not a url", "https://github.com/topics/amiga", "https://www.youtube.com/watch?v=1", "ftp://x.org/"):
        with pytest.raises(submit.SubmissionError):
            submit.classify(bad)


def test_add_dedupes_and_rate_limits(conn):
    a = submit.add(conn, "https://example.org/", "an Amiga forum", "1.2.3.4")
    b = submit.add(conn, "https://EXAMPLE.org/#top", "", "1.2.3.4")
    assert a["id"] == b["id"] and a["status"] == "pending" and a["note"] == "an Amiga forum"
    for i in range(submit.MAX_PER_HOUR - 1):
        submit.add(conn, f"https://site{i}.example/", "", "1.2.3.4")
    with pytest.raises(submit.SubmissionError):
        submit.add(conn, "https://one-too-many.example/", "", "1.2.3.4")
    submit.add(conn, "https://one-too-many.example/", "", "5.6.7.8")     # another address is fine


def test_process_repo_feed_and_site(conn):
    item = json.load(open(FIXTURES / "github_search.json"))["items"][0]
    friend = {**item, "full_name": "x/mi-amiga", "name": "mi-amiga", "html_url": "https://github.com/x/mi-amiga",
              "description": "Página para mi mejor amiga", "topics": [], "language": "HTML"}
    gh = FakeSession({
        "/repos/alice/exfat-handler/readme": FakeResponse(200, "# exfat\nMounts exFAT sticks on AmigaOS"),
        "/repos/alice/exfat-handler": FakeResponse(200, json.dumps(item)),
        "/repos/x/mi-amiga/readme": FakeResponse(404, "{}"),
        "/repos/x/mi-amiga": FakeResponse(200, json.dumps(friend)),
        "/repos/gone/gone": FakeResponse(404, "{}"),
        "/repos/flaky/flaky": FakeResponse(503, "{}"),
    })
    web = FakeSession({"example.org/rss": FakeResponse(200, (FIXTURES / "news.rss").read_bytes()),
                       "nofeed.example/feed": FakeResponse(200, "<html>hello</html>")})
    for url in ("https://github.com/alice/exfat-handler", "https://github.com/x/mi-amiga", "https://github.com/gone/gone",
                "https://example.org/rss", "https://nofeed.example/feed", "https://forum.example/",
                "https://github.com/flaky/flaky"):
        submit.add(conn, url)
    assert submit.process(conn, {}, log=lambda *_: None, sessions={"github": gh}, session=web) == 7
    out = {r["url"]: (r["status"], r["message"]) for r in submit.recent(conn)}
    assert out["https://github.com/alice/exfat-handler"] == ("accepted", "Indexed as alice/exfat-handler.")
    assert out["https://github.com/x/mi-amiga"][0] == "rejected"
    assert "does not know" in out["https://github.com/gone/gone"][1]
    assert out["https://example.org/rss"][0] == "accepted" and "3 entries" in out["https://example.org/rss"][1]
    assert out["https://nofeed.example/feed"][0] == "rejected"
    assert out["https://forum.example/"] == ("accepted", "Queued for the community web crawl, which probes it at its next run.")
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] == 3
    assert [s["feed"] for s in submit.feed_sources(conn)] == ["https://example.org/rss"]
    assert conn.execute("SELECT status, origin FROM sites WHERE host='forum.example'").fetchone()[:] == ("candidate", "seed:submitted")
    assert out["https://github.com/flaky/flaky"][0] == "pending" and "HTTP 503" in out["https://github.com/flaky/flaky"][1]
    assert submit.process(conn, {}, log=lambda *_: None, sessions={"github": gh}) == 1   # the flaky one is retried
    conn.execute("UPDATE submissions SET submitted='2020-01-01T00:00:00+00:00' WHERE url LIKE '%flaky%'")
    submit.process(conn, {}, log=lambda *_: None, sessions={"github": gh})
    assert conn.execute("SELECT status FROM submissions WHERE url LIKE '%flaky%'").fetchone()[0] == "rejected"
    assert submit.process(conn, {}, log=lambda *_: None) == 0            # nothing pending any more


def test_submit_page(conn):
    c = create_app(conn.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    assert c.get("/submit").status_code == 200
    r = c.post("/submit", data={"url": "https://github.com/alice/exfat-handler", "note": "exFAT"})
    assert b"queued as a repo" in r.data and b"exFAT" in r.data
    r = c.post("/submit", data={"url": "https://x.org/", "website": "spam"})       # honeypot filled: ignored
    assert b"queued" not in r.data
    r = c.post("/submit", data={"url": "nope"})
    assert b"not a web address" in r.data
    assert b"github.com/alice/exfat-handler" in c.get("/sources").data or b"Submit it" in c.get("/sources").data


def test_known_items_are_reported_at_once(filled):
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    r = c.post("/submit", data={"url": "https://github.com/Alice/exfat-handler"})
    assert b"Already indexed as alice/exfat-handler" in r.data and b"/projects/" in r.data
    assert filled.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] == 0        # nothing queued
    filled.execute("INSERT INTO sites (host, home, title, status, first_seen) VALUES ('forum.example', 'https://forum.example/', 'The Forum', 'active', 'x')")
    filled.commit()
    r = c.post("/submit", data={"url": "https://www.forum.example/index.php"})
    assert b"The Forum is already in the community web index" in r.data
    have = submit.known(filled, "feed", "https://www.amiga-news.de/en/backends/news/rss20.xml",
                        [{"feed": "https://www.amiga-news.de/en/backends/news/rss20.xml"}])
    assert have["status"] == "known"
    assert submit.known(filled, "repo", "https://github.com/nobody/nothing") is None


def test_emoji_shortcodes_become_characters():
    from amigadex import repos
    assert repos.clean_description(":closed_lock_with_key: AmiSSL is the AmigaOS  SSL library") == "🔐 AmiSSL is the AmigaOS SSL library"
    assert repos.GitHub.normalise({"full_name": "a/b", "name": "b", "html_url": "u", "description": ":rocket: fast"})["description"] == "🚀 fast"


def test_a_site_the_crawler_could_not_read_is_not_called_indexed(filled):
    filled.execute("INSERT INTO sites (host, home, status, origin, first_seen, last_error) VALUES "
                   "('walled.example', 'https://walled.example/', 'dead', 'seed:submitted', '2026-01-01T00:00:00+00:00', "
                   "'HTTPError: 429 Client Error')")
    filled.commit()
    have = submit.known(filled, "site", "https://walled.example/")
    assert have["status"] == "failed" and "429" in have["message"] and "pin" not in have
    assert submit.add(filled, "https://walled.example/")["status"] == "pending"     # another look, not "known"
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    c.post("/my/add", data={"url": "https://walled.example/"})
    page = c.get("/my").data.decode()
    assert "could not read walled.example" in page and "Not taken" in page and "Pinned for you" not in page
    site = c.get("/sites/%d" % filled.execute("SELECT id FROM sites WHERE host='walled.example'").fetchone()[0]).data.decode()
    assert "429" in site and "submitted by a visitor" in site
