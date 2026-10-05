"""The own domain: with AMIGADEX_PUBLIC_URL set, other hosts redirect there, and "Your index" comes along."""

import base64
import json

import pytest

from amigadex.web import create_app

NEW = "https://amigadex.example"


@pytest.fixture
def app(filled, monkeypatch):
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    monkeypatch.setenv("AMIGADEX_PUBLIC_URL", NEW + "/")
    return create_app(filled.execute("PRAGMA database_list").fetchone()["file"])


def old_cookie(**p):
    return base64.urlsafe_b64encode(json.dumps({"src": ["Sample"], "watch": ["pistorm"], **p}).encode()).decode().rstrip("=")


def test_nothing_changes_without_the_setting(filled, monkeypatch):
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    monkeypatch.delenv("AMIGADEX_PUBLIC_URL", raising=False)
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    r = c.get("/news")
    assert r.status_code == 200 and '<link rel="canonical" href="http://localhost/news">' in r.data.decode()


def test_other_hosts_redirect_to_the_own_domain(app):
    c = app.test_client()
    r = c.get("/news?kind=releases", base_url="https://amigadex.azurewebsites.net")
    assert r.status_code == 301 and r.location == NEW + "/news?kind=releases"
    r = c.post("/my/read", base_url="https://amigadex.azurewebsites.net")
    assert r.status_code == 308 and r.location == NEW + "/my/read"
    assert c.post("/api/run/news", base_url="https://amigadex.azurewebsites.net").status_code != 301   # GitHub's call
    r = c.get("/news", base_url=NEW)                                          # the own domain itself
    assert r.status_code == 200 and f'<link rel="canonical" href="{NEW}/news">' in r.data.decode()
    assert f'<link href="{NEW}/news"/>' in c.get("/news.atom", base_url=NEW).data.decode()


def test_your_index_travels_with_the_redirect(app):
    old = app.test_client()
    old.set_cookie("amigadex", old_cookie(), domain="amigadex.azurewebsites.net")
    r = old.get("/my?since=7d", base_url="https://amigadex.azurewebsites.net")
    assert r.status_code == 302 and r.location.startswith(NEW + "/move-settings?d=")
    assert old.get_cookie("amigadex", domain="amigadex.azurewebsites.net")      # nothing deleted on the old host
    new = app.test_client()
    path = r.location[len(NEW):]
    r = new.get(path, base_url=NEW)
    assert r.status_code == 302 and r.location.endswith("/my?since=7d")
    page = new.get("/my", base_url=NEW).data.decode()
    assert "“pistorm”" in page and "★ Sample" in page                          # the settings arrived


def test_a_forged_or_foreign_move_changes_nothing(app):
    c = app.test_client()
    forged = base64.urlsafe_b64encode(b'"zzz"').decode()
    r = c.get(f"/move-settings?d={forged}&next=/news", base_url=NEW)
    assert r.status_code == 302 and r.location.endswith("/news") and not c.get_cookie("amigadex")
    r = c.get("/move-settings?d=x&next=//evil.example/", base_url=NEW)
    assert r.location.endswith("/") and "evil" not in r.location


def test_plain_http_stays_plain_http_for_old_amiga_browsers(app):
    """IBrowse or AWeb on a 68k cannot do today's TLS: http is served, and redirects keep the scheme."""
    c = app.test_client()
    r = c.get("/news", base_url="http://amigadex.example")
    assert r.status_code == 200                                                # the own domain, over http: served
    r = c.get("/news", base_url="http://amigadex.azurewebsites.net")
    assert r.status_code == 301 and r.location == "http://amigadex.example/news"
    r = c.get("/news", base_url="http://www.amigadex.example")
    assert r.location == "http://amigadex.example/news"
    c.post("/pin", data={"kind": "src", "value": "Sample"}, base_url="http://amigadex.example")
    assert "Secure" not in c.post("/pin", data={"kind": "src", "value": "Other"},
                                  base_url="http://amigadex.example").headers.get("Set-Cookie", "")
