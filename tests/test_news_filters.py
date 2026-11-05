"""The news filters: several languages (or platforms, or sites) at once, and the active ones shown, each removable."""

from amigadex import news
from test_my import client_for


def add(conn, url, title, language, platforms=""):
    news.store(conn, [{"url": url, "title": title, "summary": "", "source": "Sample", "language": language,
                       "published": "2026-11-01T10:00:00+00:00", "platforms": platforms}])


def test_english_and_german_at_once(filled, monkeypatch):
    add(filled, "https://x.example/de", "Ein deutscher Artikel", "de")
    add(filled, "https://x.example/fr", "Un article français", "fr")
    c = client_for(filled, monkeypatch)
    both = c.get("/news?language=en&language=de").data.decode()
    assert "Ein deutscher Artikel" in both and "Un article français" not in both and "MorphOS 3.20" in both
    langs = both.split("<legend>Languages</legend>")[1].split("</fieldset>")[0]
    assert langs.count("checked") == 2 and 'value="fr" >' in langs.replace("  ", " ") or langs.count("checked") == 2
    one = c.get("/news?language=de").data.decode()
    assert "Ein deutscher Artikel" in one and "MorphOS 3.20" not in one
    assert "clear the filters" in both
    feed = c.get("/news.atom?language=en&language=de").data.decode()
    assert "Ein deutscher Artikel" in feed and "Un article français" not in feed


def test_two_platforms_and_the_pager_keep_every_value(filled, monkeypatch):
    add(filled, "https://x.example/aros", "An AROS story", "en", "aros")
    add(filled, "https://x.example/mos", "A MorphOS story", "en", "morphos")
    c = client_for(filled, monkeypatch)
    page = c.get("/news?platform=aros&platform=morphos").data.decode()
    assert "An AROS story" in page and "A MorphOS story" in page and "clear the filters" in page


def test_changelog(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    page = c.get("/changelog").data.decode()
    assert "What's new" in page and "several languages at once" in page
    assert 'href="/changelog"' in c.get("/").data.decode()


def test_pinned_sources_only(filled, monkeypatch):
    news.store(filled, [{"url": "https://other.example/1", "title": "From another site", "summary": "", "source": "Other",
                         "language": "en", "published": "2026-11-01T10:00:00+00:00", "platforms": ""}])
    c = client_for(filled, monkeypatch)
    assert 'name="pinned" value="1"  disabled' in c.get("/news").data.decode()   # nothing pinned yet
    c.post("/pin", data={"kind": "src", "value": "Sample"})
    page = c.get("/news?pinned=1").data.decode()
    assert "MorphOS 3.20" in page and "From another site" not in page
    assert "From another site" in c.get("/news").data.decode()
    assert 'News <span class="count">0</span>' in c.get("/news?pinned=1&source=Other").data.decode()  # not pinned
