import pytest

from amigadex import db, similarity
from amigadex.web import create_app


@pytest.fixture
def site(filled, monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "sekret")
    monkeypatch.setenv("AMIGADEX_ADMINS", "jonx")
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    return create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client(), filled


def sign_in(client, login):
    with client.session_transaction() as s:
        s["user"] = {"login": login, "id": 1}
        s["csrf"] = "tok"


def ids(conn):
    return {r["full_name"]: r["id"] for r in conn.execute("SELECT id, full_name FROM projects")}


def test_owner_sees_the_panel_others_do_not(site):
    c, conn = site
    alice, bob = ids(conn)["alice/exfat-handler"], ids(conn)["bob/exfat-amiga"]
    assert b"<strong>You maintain this project.</strong>" not in c.get(f"/projects/{alice}").data
    sign_in(c, "Alice")                                                      # GitHub logins compare without case
    assert b"You maintain this project" in c.get(f"/projects/{alice}").data
    assert b"<strong>You maintain this project.</strong>" not in c.get(f"/projects/{bob}").data
    assert c.post(f"/projects/{bob}/verdict/{alice}", data={"csrf": "tok", "verdict": "same"}).status_code == 403
    assert c.post(f"/projects/{alice}/verdict/{bob}", data={"verdict": "same"}).status_code == 400   # no CSRF token
    r = c.get("/account")
    assert b"alice/exfat-handler" in r.data and b"Nothing here" not in r.data


def test_verdicts_change_what_everyone_sees(site):
    c, conn = site
    alice, bob = ids(conn)["alice/exfat-handler"], ids(conn)["bob/exfat-amiga"]
    sign_in(c, "alice")
    # "not the same": hidden for visitors, still shown (struck) to the maintainer, gone from the families
    assert c.post(f"/projects/{alice}/verdict/{bob}", data={"csrf": "tok", "verdict": "different"}).status_code == 302
    assert b"not the same, says a maintainer" in c.get(f"/projects/{alice}").data
    with c.session_transaction() as s:
        s.clear()
    assert b"bob/exfat-amiga" not in c.get(f"/projects/{alice}").data
    assert b"bob/exfat-amiga" not in c.get(f"/projects/{bob}").data or b"alice/exfat-handler" not in c.get(f"/projects/{bob}").data
    assert b"0 families" in c.get("/").data
    found = {r["id"]: r for r in conn.execute("SELECT * FROM projects")}
    assert similarity.families(conn, found) == []
    # "same thing": confirmed for everyone, marked in the family
    sign_in(c, "bob")                                                        # the other side may speak too
    assert c.post(f"/projects/{bob}/verdict/{alice}", data={"csrf": "tok", "verdict": "same"}).status_code == 302
    with c.session_transaction() as s:
        s.clear()
    assert b"confirmed: same thing" in c.get(f"/projects/{alice}").data
    assert b"confirmed" in c.get("/overlaps").data and b"1 families" in c.get("/").data
    # clear
    sign_in(c, "jonx")                                                       # a site admin may act on any project
    c.post(f"/projects/{alice}/verdict/{bob}", data={"csrf": "tok", "verdict": "clear"})
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 0


def test_flags(site):
    c, conn = site
    alice = ids(conn)["alice/exfat-handler"]
    sign_in(c, "alice")
    c.post(f"/projects/{alice}/flags", data={"csrf": "tok", "flag": ["contributors-wanted", "bogus"]})
    with c.session_transaction() as s:
        s.clear()
    body = c.get(f"/projects/{alice}").data
    assert b"looking for contributors" in body and b"happy to merge" not in body
    assert [r[0] for r in conn.execute("SELECT flag FROM project_flags")] == ["contributors-wanted"]


def test_platforms_set_by_hand_survive_the_crawl(site):
    from amigadex import repos
    c, conn = site
    alice = ids(conn)["alice/exfat-handler"]
    before = conn.execute("SELECT platforms FROM projects WHERE id = ?", (alice,)).fetchone()[0]
    sign_in(c, "bob")                                                        # not the maintainer
    assert c.post(f"/projects/{alice}/platforms", data={"csrf": "tok", "platform": "other"}).status_code == 403
    sign_in(c, "jonx")                                                       # an admin may, as the maintainer
    assert b"Wrong? Set them" in c.get(f"/projects/{alice}").data
    c.post(f"/projects/{alice}/platforms", data={"csrf": "tok", "platform": ["other", "bogus"]})
    assert conn.execute("SELECT platforms FROM projects WHERE id = ?", (alice,)).fetchone()[0] == "other"
    page = c.get(f"/projects/{alice}").data.decode()
    assert "Other systems" in page and "set by hand" in page
    # the next crawl stores the project again, with the README's platforms: the hand-set ones stay
    row = dict(conn.execute("SELECT * FROM projects WHERE id = ?", (alice,)).fetchone())
    row["platforms"] = "amigaos3"
    repos.store(conn, {k: row[k] for k in ("forge", "full_name", "url", "homepage", "name", "description", "topics",
                                            "language", "stars", "forks", "is_fork", "archived", "license", "created",
                                            "pushed", "readme", "platforms", "category", "fork_of", "ahead")})
    conn.commit()
    assert conn.execute("SELECT platforms FROM projects WHERE id = ?", (alice,)).fetchone()[0] == "other"
    r = c.post(f"/projects/{alice}/platforms", data={"csrf": "tok", "action": "automatic"})
    assert r.status_code == 302, r.data[:300]
    assert conn.execute("SELECT platforms FROM projects WHERE id = ?", (alice,)).fetchone()[0] == before


def test_visitors_learn_that_maintainers_can_log_in(site):
    c, conn = site
    alice = ids(conn)["alice/exfat-handler"]
    assert b"You maintain this project? <a" in c.get(f"/projects/{alice}").data
    sign_in(c, "bob")
    assert b"You maintain this project?" not in c.get(f"/projects/{alice}").data
