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
