import json

import pytest

from amigadex import auth, scheduler, submit
from amigadex.web import create_app
from conftest import FakeResponse


class FakeOAuth:
    """GitHub's two OAuth endpoints, as the tests see them."""

    def __init__(self, login="jonx"):
        self.login, self.calls = login, []

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(("post", url, data))
        assert data["code"] == "the-code" and data["client_secret"] == "sekret"
        return FakeResponse(200, json.dumps({"access_token": "gho_fake_access_token"}))

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("get", url, headers))
        assert headers["Authorization"] == "Bearer gho_fake_access_token"
        return FakeResponse(200, json.dumps({"login": self.login, "id": 42}))


@pytest.fixture
def site(filled, monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "sekret")
    monkeypatch.setenv("AMIGADEX_ADMINS", "Jonx, other")
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    oauth = FakeOAuth()
    app = create_app(filled.execute("PRAGMA database_list").fetchone()["file"], oauth_http=oauth)
    return app.test_client(), filled, oauth


def sign_in(client, login="jonx"):
    with client.session_transaction() as s:
        s["user"] = {"login": login, "id": 1}
        s["csrf"] = "tok"


def test_sign_in_with_github(site):
    c, conn, oauth = site
    assert b"Sign in with GitHub" in c.get("/").data
    r = c.get("/login?next=/projects")
    assert r.status_code == 302 and r.location.startswith(auth.AUTHORIZE_URL) and "client_id=cid" in r.location
    assert c.get("/auth/github/callback?code=the-code&state=wrong").status_code == 400   # and the state is spent
    c.get("/login?next=/projects")
    with c.session_transaction() as s:
        state = s["oauth_state"]
    r = c.get(f"/auth/github/callback?code=the-code&state={state}")
    assert r.status_code == 302 and r.location.endswith("/projects")
    body = c.get("/").data
    assert b"jonx" in body and b"/admin" in body and b"sign out" in body
    assert b"admin page" in c.get("/account").data
    assert [k for k, *_ in oauth.calls] == ["post", "get"]
    with c.session_transaction() as s:
        assert "gho_fake_access_token" not in json.dumps(s)          # the token is never kept
    c.post("/logout", data={"csrf": "x"})
    assert b"Sign in with GitHub" in c.get("/").data


def test_secret_key_is_generated_once(filled, monkeypatch):
    monkeypatch.delenv("AMIGADEX_SECRET_KEY", raising=False)
    assert auth.secret_key(filled) == auth.secret_key(filled) and len(auth.secret_key(filled)) == 64


def test_without_oauth_settings_nothing_shows(filled, monkeypatch):
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_ID", raising=False)
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    assert b"Sign in" not in c.get("/").data and c.get("/login").status_code == 404 and c.get("/admin").status_code == 403


def test_admin_actions(site, monkeypatch):
    c, conn, _ = site
    pid = conn.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    assert c.get("/admin").status_code == 403
    assert c.post(f"/admin/projects/{pid}/remove", data={"csrf": "tok"}).status_code == 403
    sign_in(c, "someone-else")
    assert c.get("/admin").status_code == 403                        # signed in, not a maintainer
    sign_in(c)
    r = c.get("/admin")
    assert r.status_code == 200 and b"Run update now" in r.data and b"Least Amiga-like" not in r.data   # no vectors here
    assert c.post(f"/admin/projects/{pid}/remove", data={}).status_code == 400          # no CSRF token
    assert b"Not an Amiga project" in c.get(f"/projects/{pid}").data
    assert c.post(f"/admin/projects/{pid}/remove", data={"csrf": "tok"}).status_code == 302
    assert c.get(f"/projects/{pid}").status_code == 404
    assert conn.execute("SELECT COUNT(*) FROM rejected WHERE full_name='alice/exfat-handler'").fetchone()[0] == 1
    # sites: kind, recrawl, block
    conn.execute("INSERT INTO sites (id, host, home, title, status, first_seen, pages) VALUES (7, 'x.org', 'https://x.org/', 'X', 'active', 'x', 1)")
    conn.execute("INSERT INTO pages (site_id, url, title, text, fetched) VALUES (7, 'https://x.org/p', 't', 'amiga', 'x')")
    conn.commit()
    assert c.post("/admin/sites/7/kind", data={"csrf": "tok", "kind": "forum"}).status_code == 302
    assert conn.execute("SELECT kind FROM sites WHERE id=7").fetchone()[0] == "forum"
    assert c.post("/admin/sites/7/kind", data={"csrf": "tok", "kind": "junk"}).status_code == 404
    c.post("/admin/sites/7/block", data={"csrf": "tok"})
    assert conn.execute("SELECT status, pages FROM sites WHERE id=7").fetchone()[:] == ("blocked", 0)
    assert conn.execute("SELECT COUNT(*) FROM pages WHERE site_id=7").fetchone()[0] == 0
    c.post("/admin/sites/7/recrawl", data={"csrf": "tok"})
    assert conn.execute("SELECT status, last_crawled FROM sites WHERE id=7").fetchone()[:] == ("active", None)
    # news: delete
    nid = conn.execute("SELECT id FROM news LIMIT 1").fetchone()[0]
    c.post(f"/admin/news/{nid}/delete", data={"csrf": "tok"})
    assert conn.execute("SELECT COUNT(*) FROM news WHERE id=?", (nid,)).fetchone()[0] == 0
    # submissions: decline one, check one now
    a = submit.add(conn, "https://forum.example/")
    b = submit.add(conn, "https://github.com/nobody/nothing")
    c.post(f"/admin/submissions/{a['id']}/reject", data={"csrf": "tok", "why": "spam"})
    assert conn.execute("SELECT status, message FROM submissions WHERE id=?", (a["id"],)).fetchone()[:] == ("rejected", "Declined by a maintainer. spam")
    c.post(f"/admin/submissions/{b['id']}/check", data={"csrf": "tok"})
    assert conn.execute("SELECT status FROM submissions WHERE id=?", (b["id"],)).fetchone()[0] in ("pending", "rejected")   # forge unreachable in tests
    # runs
    started = []
    monkeypatch.setattr(scheduler, "run_command", lambda db_path, cmd: started.append(cmd))
    assert c.post("/admin/run/news", data={"csrf": "tok"}).status_code == 302
    assert c.post("/admin/run/rm-rf", data={"csrf": "tok"}).status_code == 404
    assert started == ["news"]
    log = [r["action"] for r in conn.execute("SELECT action FROM admin_log ORDER BY id")]
    assert log[0] == "project removed" and "run" in log and "submission reject" in log
    assert b"project removed" in c.get("/admin").data


def test_portal_setting_names_work_too(filled, monkeypatch):
    for n in ("GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET", "AMIGADEX_ADMINS"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("Portal__GitHub__ClientId", "pid")
    monkeypatch.setenv("Portal__GitHub__ClientSecret", "psecret")
    monkeypatch.setenv("Portal__Admins", "jonx;other")
    assert auth.client() == ("pid", "psecret") and auth.admins() == {"jonx", "other"}
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    assert "client_id=pid" in c.get("/login").location


def test_plain_visitor_is_told_sign_in_changes_nothing_yet(filled, monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "sekret")
    monkeypatch.setenv("AMIGADEX_ADMINS", "jonx")
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"], oauth_http=FakeOAuth("visitor")).test_client()
    c.get("/login")
    with c.session_transaction() as s:
        state = s["oauth_state"]
    r = c.get(f"/auth/github/callback?code=the-code&state={state}")
    assert r.status_code == 302 and r.location.endswith("/account")          # not back to the page: to their own page
    r = c.get("/account")
    assert b"Nothing here for now" in r.data and b"visitor" in r.data and b"/admin" not in r.data
    assert b"saved with your account" in c.get("/").data and b'href="/account"' in c.get("/").data
    c.post("/logout", data={})
    assert c.get("/account").status_code == 302                              # signed out: sent to sign in
