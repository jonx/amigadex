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
    assert "Languages: Deutsch, English" in both or "Languages: English, Deutsch" in both
    one = c.get("/news?language=de").data.decode()
    assert "Ein deutscher Artikel" in one and "MorphOS 3.20" not in one
    # each active filter has its ×: removing German keeps English
    assert 'href="/news?language=en"' in both
    feed = c.get("/news.atom?language=en&language=de").data.decode()
    assert "Ein deutscher Artikel" in feed and "Un article français" not in feed


def test_two_platforms_and_the_pager_keep_every_value(filled, monkeypatch):
    add(filled, "https://x.example/aros", "An AROS story", "en", "aros")
    add(filled, "https://x.example/mos", "A MorphOS story", "en", "morphos")
    c = client_for(filled, monkeypatch)
    page = c.get("/news?platform=aros&platform=morphos").data.decode()
    assert "An AROS story" in page and "A MorphOS story" in page and "clear all" in page


def test_changelog(filled, monkeypatch):
    c = client_for(filled, monkeypatch)
    page = c.get("/changelog").data.decode()
    assert "What's new" in page and "several languages at once" in page
    assert 'href="/changelog"' in c.get("/").data.decode()
