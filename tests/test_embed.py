"""Other sites linking to Amigadex or embedding it: the page, the widget, the badge, OpenSearch, CORS."""

from conftest import FakeResponse  # noqa: F401
from test_my import client_for


def test_embed_page_lists_every_way(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    page = c.get("/embed").data.decode()
    for part in ('id="link"', 'id="badge"', 'id="searchbox"', 'id="browser"', 'id="widget"', 'id="feeds"', 'id="api"'):
        assert part in page
    assert "/embed/news?n=10" in page and "badge.svg?style=listed" in page
    assert 'href="/embed"' in c.get("/").data.decode()                       # linked from every page's footer


def test_news_widget_can_be_framed_and_sets_no_cookie(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    r = c.get("/embed/news?kind=releases&n=2&theme=dark")
    body = r.data.decode()
    assert r.status_code == 200 and r.headers["Content-Security-Policy"] == "frame-ancestors *"
    assert "X-Frame-Options" not in r.headers and "Set-Cookie" not in r.headers
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert 'data-theme="dark"' in body and '<base target="_blank">' in body and body.count("<li>") <= 2
    assert "privacy-note" not in body and "<script" not in body
    assert c.get("/embed/news?n=999").status_code == 200                      # clamped, not an error
    assert c.get("/news").headers["X-Frame-Options"] == "SAMEORIGIN"           # the rest of the site is not framed


def test_badge_opensearch_and_cors(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    r = c.get("/badge.svg?style=listed")
    assert r.content_type.startswith("image/svg+xml") and "listed" in r.data.decode()
    assert "search the Amiga world" in c.get("/badge.svg?style=<script>").data.decode()   # only the two styles
    o = c.get("/opensearch.xml")
    assert o.content_type.startswith("application/opensearchdescription+xml") and "/search?q={searchTerms}" in o.data.decode()
    assert 'rel="search"' in c.get("/").data.decode()
    assert c.get("/api/news?kind=releases").headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Origin" not in c.get("/my").headers
    assert "Badge for your README" in c.get(f"/projects/{filled.execute('SELECT id FROM projects LIMIT 1').fetchone()[0]}").data.decode()


def test_where_is_the_rest(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    assert 'href="/bot#pace">Where is the rest?' in c.get("/news").data.decode()      # in every page's footer
    page = c.get("/bot").data.decode()
    assert 'id="pace"' in page and "pages per visit" in page and "Submit it" in page


def test_source_names_and_platform_badges_are_filters(filled, monkeypatch):
    from amigadex import news as _news
    _news.store(filled, [{"source": "amiga-news.de", "url": "https://amiga-news.de/x", "title": "AmiVision 1.0",
                          "published": "2026-10-05T16:00:00+00:00", "kind": "", "summary": "", "language": "en",
                          "platforms": "amigaos3"}])
    filled.commit()
    c = client_for(filled, monkeypatch)
    page = c.get("/news?kind=news&language=en&page=1").data.decode()
    assert 'href="/news?kind=news&amp;language=en&amp;source=amiga-news.de"' in page        # added to the filters
    assert 'href="/news?kind=news&amp;language=en&amp;platform=amigaos3"' in page
    page = c.get("/news?kind=news&platform=amigaos3").data.decode()
    assert 'href="/news?kind=news"' in page                                                    # the active one: removed
    home = c.get("/").data.decode()
    assert 'href="/news?source=amiga-news.de&amp;kind=news"' in home                          # elsewhere: the list, filtered
    assert 'href="/projects?platform=' in c.get("/projects").data.decode()


def test_counts_and_keywords_lead_to_their_list(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    home = c.get("/").data.decode()
    for target in ('href="/news"', 'href="/sources"', 'href="/projects"', 'href="/sites"', 'href="/web"', 'href="/overlaps"'):
        assert target in home.split('class="hero"')[1].split("</section>")[0]
    projects = c.get("/projects").data.decode()
    assert 'class="facet" href="/projects?category=' in projects               # a project's kind filters the list
    pid = filled.execute("SELECT id FROM projects WHERE topics != '' LIMIT 1").fetchone()
    if pid:
        assert 'class="word" href="/search?q=' in c.get(f"/projects/{pid[0]}").data.decode()


def test_robots_keep_crawlers_off_searches_and_filters(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    body = c.get("/robots.txt").data.decode()
    for rule in ("Disallow: /search", "Disallow: /check", "Disallow: /*?*q=", "Disallow: /my", "Disallow: /*?*source="):
        assert rule in body
    assert "Disallow: /news\n" not in body and "Disallow: /projects\n" not in body      # the pages stay indexable


def test_link_previews_have_a_card(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    page = c.get("/").data.decode()
    for tag in ('property="og:title" content="Amigadex: search the Amiga world"', 'property="og:image" content="',
                '/static/og.png"', 'name="twitter:card" content="summary_large_image"', 'name="description" content="Search the Amiga world'):
        assert tag in page
    assert c.get("/static/og.png").status_code == 200
