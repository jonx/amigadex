import pytest

import os

from amigadex import DEFAULT_SOURCES, db, news, repos, similarity, sites, tagging
from amigadex.web import create_app

from conftest import FIXTURES, FakeResponse, FakeSession, github_session


def test_tagging():
    assert tagging.platforms("Port to AmigaOS 4.1 and MorphOS") == ["amigaos4", "morphos"]
    assert tagging.platforms("Runs on 68060 A1200 with AGA") == ["amigaos3", "classic-hw"]
    assert "aros" not in tagging.platforms("Heroes of the sky")      # no substring false positive
    assert tagging.category("usb stack providing usb.device") == "driver"
    assert tagging.category("SDL2 port for AmigaOS 4") == "port"
    assert tagging.category("amiga game quake", "Quake for 68060 with AGA and RTG") == "game"   # topics first
    assert tagging.category("A todo list in React") == "other"


def test_journal_mode_is_configurable(tmp_path):
    c = db.connect(tmp_path / "wal.db")
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    c.close()
    c = db.connect(tmp_path / "rollback.db", journal_mode="delete")   # for SMB/CIFS mounts
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    c.close()
    with pytest.raises(ValueError):
        db.connect(tmp_path / "bad.db", journal_mode="drop table")


def test_resumed_update_skips_fresh_phases(tmp_path, capsys, monkeypatch):
    from amigadex.__main__ import main
    db_path = str(tmp_path / "t.db")
    monkeypatch.setenv("AMIGADEX_CRAWL_HOURS", "3")
    monkeypatch.setattr(news, "crawl", lambda *a, **k: print("[news] ran"))
    monkeypatch.setattr(repos, "crawl", lambda *a, **k: print("[repos] ran"))
    monkeypatch.setattr(sites, "crawl", lambda *a, **k: print("[sites] ran"))
    assert main(["update", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "[news] ran" in out and "[repos] ran" in out and "[sites] ran" in out and "[overlaps]" in out
    c = db.connect(db_path)
    assert db.get_meta(c, "phase:sites") and db.get_meta(c, "phase:overlaps")
    assert c.execute("SELECT COUNT(*) FROM capacity").fetchone()[0] == 1      # today's sizes, for the admin forecast
    db.set_meta(c, "phase:sites", "2000-01-01T00:00:00+00:00")           # long ago: due again
    c.commit(); c.close()
    assert main(["update", "--db", db_path]) == 0
    out = capsys.readouterr().out
    assert "[news] ran" not in out and "news: done" in out and "[sites] ran" in out   # resumed: only what is due
    sources = tmp_path / "sources.toml"                                        # the sources file changed: news and
    sources.write_text(open(DEFAULT_SOURCES).read() + "\n# a new source\n")        # repos run again although fresh
    assert main(["update", "--db", db_path, "--sources", str(sources)]) == 0
    out = capsys.readouterr().out
    assert "[news] ran" in out and "[repos] ran" in out and "overlaps: done" in out
    assert main(["update", "--db", db_path, "--sources", str(sources)]) == 0   # same file again: fresh, skipped
    out = capsys.readouterr().out
    assert "[news] ran" not in out and "[sites] ran" not in out
    c = db.connect(db_path)                                                    # a submitted site waits: the sites
    c.execute("INSERT INTO sites (host, home, status, origin, first_seen) VALUES ('new.example', 'https://new.example/', "
              "'candidate', 'seed:submitted', '2026-01-01T00:00:00+00:00')")  # phase runs although fresh
    c.commit(); c.close()
    assert main(["update", "--db", db_path, "--sources", str(sources)]) == 0
    assert "[sites] ran" in capsys.readouterr().out
    monkeypatch.setenv("AMIGADEX_CRAWL_HOURS", "0")                            # cron mode: everything, every time
    assert main(["update", "--db", db_path]) == 0
    assert "[news] ran" in capsys.readouterr().out
    assert main(["news", "--db", db_path]) == 0                                # a single command always runs
    assert "[news] ran" in capsys.readouterr().out


def test_second_crawl_is_skipped_while_one_runs(tmp_path, capsys):
    from amigadex.__main__ import crawl_lock, main
    db_path = str(tmp_path / "t.db")
    with crawl_lock(db_path) as mine:
        assert mine
        assert main(["overlaps", "--db", db_path]) == 0            # would run compute_overlaps otherwise
        assert "another crawl is still running" in capsys.readouterr().out
    assert main(["overlaps", "--db", db_path]) == 0
    assert "[overlaps]" in capsys.readouterr().out


def test_fts_query_is_safe():
    assert db.fts_query('usb "stack" OR:*') == '"usb"* "stack"* "OR"*'
    assert db.fts_query("   ") == ""


def test_news_parse_and_dedupe(conn):
    src = {"name": "Sample", "feed": "x", "language": "en"}
    rows = news.parse_feed((FIXTURES / "news.rss").read_bytes(), src)
    assert len(rows) == 3                                    # entry without title skipped
    assert rows[0]["summary"].startswith("The native AArch64 exfat-handler")   # HTML stripped
    assert rows[0]["platforms"] == "aros"
    assert rows[0]["published"].startswith("2026-09-23")
    assert news.store(conn, rows) == 3
    assert news.store(conn, rows) == 0                       # same URLs: nothing new


def test_broken_feed_is_logged_not_fatal(conn):
    session = FakeSession({"bad": FakeResponse(500), "good": FakeResponse(200, (FIXTURES / "news.rss").read_bytes())})
    srcs = [{"name": "Bad", "feed": "https://bad/rss"}, {"name": "Good", "feed": "https://good/rss"}]
    assert news.crawl(conn, srcs, session=session, log=lambda *_: None) == 3
    log = {r["source"]: r["ok"] for r in conn.execute("SELECT source, ok FROM crawl_log")}
    assert log == {"Bad": 0, "Good": 1}


def test_repo_crawl_filters_forks_and_irrelevant(filled):
    names = {r[0] for r in filled.execute("SELECT full_name FROM projects")}
    assert names == {"alice/exfat-handler", "bob/exfat-amiga", "carol/sdl2-amigaos4", "dave/quake-68k"}
    alice = filled.execute("SELECT * FROM projects WHERE full_name='alice/exfat-handler'").fetchone()
    assert "long file names" in alice["readme"]
    assert alice["license"] == "GPL-2.0"
    assert "aros" in alice["platforms"].split()


def _row(name, description="", topics="", language="", readme=""):
    return {"name": name, "description": description, "topics": topics, "language": language, "readme": readme}


def test_relevance_filter():
    # Unique Amiga vocabulary is enough on its own, in any language.
    assert repos.is_relevant(_row("recalbox-whdload", "Prepara juegos de amiga whdload para recalbox"))
    assert repos.is_relevant(_row("exfat", "", "", "C", "# exFAT\nFilesystem handler for AmigaOS 4.1 and MorphOS"))
    assert repos.is_relevant(_row("a314", "A314 is a family of expansions for Amiga computers"))
    # A bare "amiga" needs an English or computing context, or a systems language.
    assert repos.is_relevant(_row("vscode-amiga-assembly", "Amiga Assembly extension for Visual Studio Code"))
    assert repos.is_relevant(_row("amiga-stuff", "", "", "C"))
    assert repos.is_relevant(_row("AmigaFontEditor", "Web application to create amiga binary font files", "", "JavaScript"))
    # "Amiga" the friend, "aros" the earrings.
    assert not repos.is_relevant(_row("para-mi-amiga", "Página de feliz cumpleaños para mi mejor amiga", "", "HTML"))
    assert not repos.is_relevant(_row("SandryNails", "Site de uma amiga que trabalha com unhas", "", "CSS"))
    assert not repos.is_relevant(_row("Medida-aros", "Para clientes JV, medida de aros"))
    assert not repos.is_relevant(_row("url-amigaveis-php", "Como criar URL Amigável em PHP", "", "PHP"))
    assert not repos.is_relevant(_row("todo-react", "A todo list in React", "", "TypeScript"))
    assert not repos.is_relevant(_row("amigas", "", "", "HTML"))


def test_reclassify_drops_stored_false_positives(filled):
    repos.store(filled, repos.finish({"forge": "github", "full_name": "x/para-mi-amiga", "url": "u", "name": "para-mi-amiga",
                                      "description": "Regalo para mi mejor amiga", "topics": "", "language": "HTML",
                                      "stars": 0, "forks": 0, "is_fork": 0, "archived": 0, "license": "", "created": None,
                                      "pushed": "2026-01-01T00:00:00Z", "readme": ""}))
    filled.commit()
    kept, dropped = repos.reclassify(filled, log=lambda *_: None)
    assert (kept, dropped) == (4, 1)
    assert filled.execute("SELECT COUNT(*) FROM projects WHERE full_name='x/para-mi-amiga'").fetchone()[0] == 0
    assert filled.execute("SELECT pushed FROM rejected WHERE full_name='x/para-mi-amiga'").fetchone()[0] == "2026-01-01T00:00:00Z"


def test_crawl_reclassifies_once_after_a_rule_change(filled):
    assert db.get_meta(filled, "relevance_version") == repos.RELEVANCE_VERSION   # set by the crawl in the fixture
    db.set_meta(filled, "relevance_version", "0")
    assert repos.reclassify_if_rules_changed(filled, log=lambda *_: None)
    assert not repos.reclassify_if_rules_changed(filled, log=lambda *_: None)


def test_readme_not_refetched_when_unchanged(conn):
    cfg = {"github": {"queries": ["topic:amiga"]}}
    repos.crawl(conn, cfg, {}, log=lambda *_: None, sessions={"github": github_session()})
    s = github_session()
    repos.crawl(conn, cfg, {}, log=lambda *_: None, sessions={"github": s})
    assert not [u for u, _ in s.calls if u.endswith("/readme")]


def test_github_search_slices_past_1000_results():
    calls = []

    class Paged(FakeSession):
        def get(self, url, params=None, headers=None, timeout=None):
            calls.append(params["q"])
            total = 1500 if "2007-01-01..2026" in params["q"] else 10
            return FakeResponse(200, f'{{"total_count": {total}, "items": []}}')

    gh = repos.GitHub(session=Paged({}), log=lambda *_: None, sleep=lambda s: None)
    list(gh.search("topic:amiga"))
    assert len(calls) == 3                                   # full range, then two halves


def test_overlaps_find_the_duplicate(filled):
    pairs = filled.execute(
        """SELECT pa.full_name a, pb.full_name b, o.shared FROM overlaps o
           JOIN projects pa ON pa.id=o.a JOIN projects pb ON pb.id=o.b""").fetchall()
    found = {frozenset((r["a"], r["b"])) for r in pairs}
    assert frozenset(("alice/exfat-handler", "bob/exfat-amiga")) in found
    assert not any("sdl2" in " ".join(p) for p in found)
    assert "exfat" in pairs[0]["shared"].split()
    assert db.get_meta(filled, "overlaps_method") == "tfidf"


def test_families_and_labels(filled):
    ids = {r[0] for r in filled.execute("SELECT a FROM overlaps UNION SELECT b FROM overlaps")}
    found = {r["id"]: r for r in filled.execute("SELECT * FROM projects")}
    fams = similarity.families(filled, found)
    assert len(fams) == 1
    assert fams[0]["seed"]["full_name"] == "alice/exfat-handler"                    # most starred leads
    assert [m["project"]["full_name"] for m in fams[0]["members"]] == ["bob/exfat-amiga"]
    assert "exfat" in fams[0]["subject"]
    # A mirror of alice's repo on another forge never makes a family, and is labelled as such.
    alice = found[[i for i in found if found[i]["full_name"] == "alice/exfat-handler"][0]]
    mirror = {**dict(alice), "forge": "codeberg", "id": None}
    del mirror["id"]
    repos.store(filled, mirror)
    filled.commit()
    similarity.compute_overlaps(filled, log=lambda *_: None)
    found = {r["id"]: r for r in filled.execute("SELECT * FROM projects")}
    m = [p for p in found.values() if p["forge"] == "codeberg"][0]
    assert similarity.label(alice, m, 0.99, 0.6, 0.35) == "mirror"
    assert similarity.label(alice, found[[i for i in found if found[i]["full_name"] == "bob/exfat-amiga"][0]], 0.7, 0.6, 0.35) == "same thing"
    fams = similarity.families(filled, found)
    assert [m["project"]["full_name"] for m in fams[0]["members"]] == ["bob/exfat-amiga"]


def test_overlaps_page_by_concept(filled):
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    r = c.get("/overlaps")
    assert b"Families" in r.data and b"alice/exfat-handler" in r.data and b"most starred" in r.data
    r = c.get("/overlaps?q=exfat")
    assert b"2 projects that overlap" in r.data
    r = c.get("/overlaps?q=quake")
    assert b"On their own" in r.data and b"that overlap" not in r.data
    pid = filled.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    assert b"same thing" in c.get(f"/projects/{pid}").data


def test_idea_check_ranks_matching_project_first(filled):
    index = similarity.load_index(filled)
    hits = index.query(similarity.document("", "handler to mount exFAT USB sticks", "", ""))
    top = filled.execute("SELECT full_name FROM projects WHERE id=?", (hits[0][0],)).fetchone()[0]
    assert top in ("alice/exfat-handler", "bob/exfat-amiga")


def test_web_pages(filled, tmp_path):
    path = filled.execute("PRAGMA database_list").fetchone()["file"]
    app = create_app(path)
    c = app.test_client()
    for url in ["/", "/news", "/projects", "/overlaps", "/sources", "/check",
                "/search?q=exfat", "/projects?q=exfat&sort=stars", "/news?platform=aros",
                "/search?q=%22%3A%2A", "/projects?page=abc"]:
        r = c.get(url)
        assert r.status_code == 200, url
    assert b"exfat-handler" in c.get("/search?q=exfat").data
    assert b"1 families of look-alike projects" in c.get("/").data
    assert b"MorphOS 3.20" in c.get("/news?q=morphos").data
    r = c.post("/check", data={"description": "exFAT filesystem handler for USB sticks"})
    assert b"look close to your idea" in r.data
    pid = filled.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    assert b"bob/exfat-amiga" in c.get(f"/projects/{pid}").data
    assert c.get("/projects/99999").status_code == 404
    api = c.get("/api/projects?q=exfat").get_json()
    assert api["total"] == 2 and "readme" not in api["items"][0]
    assert "exfat" in c.get("/api/check?description=exfat+usb").get_json()[0]["full_name"]


def test_scheduler_waits_for_the_interval(tmp_path):
    from amigadex import scheduler
    db_path = str(tmp_path / "s.db")
    assert scheduler.due_in(db_path, 3) <= 0                       # never ran: due now
    open(scheduler.marker_path(db_path), "w").close()
    assert scheduler.due_in(db_path, 3) <= 0                       # the marker alone proves nothing
    c = db.connect(db_path)
    db.set_meta(c, "phase:overlaps", news.now_iso())                # the database says a crawl just finished
    c.commit(); c.close()
    assert scheduler.due_in(db_path, 3) <= 0                       # ... but no phase recorded which sources file it read
    from amigadex.__main__ import CONFIG_PHASES, config_stamp
    c = db.connect(db_path)
    for name in CONFIG_PHASES:
        db.set_meta(c, f"config:{name}", config_stamp(DEFAULT_SOURCES))
    c.commit(); c.close()
    assert 3 * 3600 - 5 < scheduler.due_in(db_path, 3) <= 3 * 3600
    c = db.connect(db_path)
    db.set_meta(c, "config:news", "stale")                          # the sources file changed since: due now
    c.commit(); c.close()
    assert scheduler.due_in(db_path, 3) <= 0
    c = db.connect(db_path)
    db.set_meta(c, "config:news", config_stamp(DEFAULT_SOURCES))
    db.set_meta(c, "phase:overlaps", "2000-01-01T00:00:00+00:00")   # long overdue
    c.commit(); c.close()
    assert scheduler.due_in(db_path, 3) <= 0
    assert not scheduler.start(db_path, 0)                         # disabled by default


def test_scheduler_marks_only_clean_runs(tmp_path, monkeypatch):
    from amigadex import scheduler
    db_path = str(tmp_path / "s.db")
    codes = iter([1, 0])
    monkeypatch.setattr(scheduler.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": next(codes)})())
    assert scheduler.run_once(db_path) is False and not os.path.exists(scheduler.marker_path(db_path))
    assert scheduler.run_once(db_path) is True and os.path.exists(scheduler.marker_path(db_path))
    codes = iter([-9])
    assert scheduler.run_once(db_path) is False
    c = db.connect(db_path)
    assert "signal 9" in db.recent_errors(c)[0]["error"] and "memory" in db.recent_errors(c)[0]["error"]
    c.close()
    assert isinstance(scheduler.memory(), dict)


def test_empty_home_shows_no_commands(tmp_path):
    from amigadex import web
    app = web.create_app(str(tmp_path / "empty.db"))
    html = app.test_client().get("/").get_data(as_text=True)
    assert "python -m" not in html


def test_github_backs_off_on_secondary_rate_limit():
    slept, answers = [], [FakeResponse(429, "{}", {"Retry-After": "7"}),
                          FakeResponse(200, '{"total_count": 0, "items": []}')]

    class Limited(FakeSession):
        def get(self, url, params=None, headers=None, timeout=None):
            return answers.pop(0)

    gh = repos.GitHub(token="t", session=Limited({}), log=lambda *_: None, sleep=slept.append)
    assert list(gh.search("topic:amiga")) == []
    assert slept[0] == 8                                     # Retry-After + 1, then success


def test_github_searches_are_spaced():
    now, slept = [0.0], []

    def sleep(s):
        slept.append(s)
        now[0] += s

    class Quick(FakeSession):
        def get(self, url, params=None, headers=None, timeout=None):
            return FakeResponse(200, '{"total_count": 0, "items": []}')

    gh = repos.GitHub(token="t", session=Quick({}), log=lambda *_: None, sleep=sleep, clock=lambda: now[0])
    for q in ("a", "b", "c"):
        list(gh.search(q))
    assert slept == [2.5, 2.5]


def test_feeds_out(filled):
    import feedparser
    c = create_app(filled.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    r = c.get("/news.atom")
    assert r.status_code == 200 and r.content_type.startswith("application/atom+xml")
    f = feedparser.parse(r.data)
    assert f.feed.title == "Amigadex news" and len(f.entries) == 3 and f.entries[0].link.startswith("http")
    f = feedparser.parse(c.get("/news.rss?platform=aros").data)
    assert f.version == "rss20" and [e.title for e in f.entries] == ["AROS: exFAT handler now reads USB sticks on the Raspberry Pi 4"]
    assert "AROS" in f.feed.title
    f = feedparser.parse(c.get("/projects.atom?q=exfat&category=driver").data)
    assert {e.title.split(":")[0] for e in f.entries} == {"alice/exfat-handler", "bob/exfat-amiga"} or len(f.entries) <= 2
    assert feedparser.parse(c.get("/projects.rss?sort=recent").data).entries
    assert c.get("/sites.atom").status_code == 200 and c.get("/feeds").status_code == 200
    assert b'rel="alternate" type="application/atom+xml"' in c.get("/news?platform=aros").data
    assert c.get("/news.txt").status_code == 404
    r = c.get("/news.atom", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "amigadex.example"})
    assert b'href="https://amigadex.example/news.atom"' in r.data


def test_working_copy_of_a_database_on_a_share(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setattr(db, "SHARE_PREFIX", str(share) + "/")
    monkeypatch.setattr(db.tempfile, "gettempdir", lambda: str(tmp_path / "local"))
    store = str(share / "data" / "amigadex.db")
    assert not db.is_store(str(tmp_path / "elsewhere.db"))
    local = db.working_copy(store)                          # no store yet: an empty local copy
    assert local.startswith(str(tmp_path / "local")) and not os.path.exists(store)
    c = db.connect(local)
    db.set_meta(c, "k", "v")
    c.commit(); c.close()
    assert db.sync_back(store) and os.path.exists(store)     # written back atomically
    os.remove(local)
    c = db.connect(db.working_copy(store))                   # a new container: restored from the store
    assert db.get_meta(c, "k") == "v"
    c.close()
    monkeypatch.setenv("AMIGADEX_LOCAL_COPY", "0")
    assert db.working_copy(store) == store                   # opt out: open the share directly


def test_errors_are_recorded_with_traceback(filled):
    from amigadex import sites
    assert sites.canonical("http://example.org: https://example.org/") is None   # junk href with a bad port, no crash
    session = FakeSession({"bad": FakeResponse(500)})
    news.crawl(filled, [{"name": "Bad", "feed": "https://bad/rss"}], session=session, log=lambda *_: None)
    errs = db.recent_errors(filled)
    assert errs[0]["place"] == "news Bad" and "RuntimeError" in errs[0]["error"] and "Traceback" in errs[0]["trace"]
    app = create_app(filled.execute("PRAGMA database_list").fetchone()["file"])

    @app.route("/boom")
    def boom():
        raise KeyError("kaboom")

    c = app.test_client()
    assert c.get("/boom").status_code == 500
    r = c.get("/sources")
    assert b"web /boom" in r.data and b"kaboom" in r.data and b"Traceback" in r.data
    assert c.get("/nope").status_code == 404                              # HTTP errors are not "errors"


def test_damaged_database_is_rebuilt(filled, tmp_path):
    path = filled.execute("PRAGMA database_list").fetchone()["file"]
    n_projects = filled.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
    filled.execute("INSERT INTO sites (id, host, home, first_seen) VALUES (1, 'x', 'https://x/', 'x')")
    for i in range(300):
        filled.execute("INSERT INTO pages (site_id, url, title, text, fetched) VALUES (1, ?, 't', ?, 'x')",
                       (f"https://x/{i}", "amiga " * 400))
    filled.commit(); filled.close()
    assert db.quick_check(path) == "ok"
    with open(path, "r+b") as f:                              # trash a few pages in the middle of the file
        size = os.path.getsize(path)
        f.seek(size // 2)
        f.write(b"\xff" * 4096 * 6)
    assert db.quick_check(path) != "ok"
    counts = db.repair(path, log=lambda *_: None)
    assert counts["projects"] == n_projects and counts["news"] == 3
    assert db.quick_check(path) == "ok"
    c = db.connect(path)
    assert c.execute("SELECT COUNT(*) FROM projects_fts WHERE projects_fts MATCH 'exfat'").fetchone()[0] == 2  # FTS rebuilt
    assert db.repair(path, log=lambda *_: None) is None          # fine now
    db.ensure_healthy(path)
    c.close()


def test_news_kinds_titles_and_summaries(conn):
    rss = (FIXTURES / "news.rss").read_bytes()
    rows = news.parse_feed(rss, {"name": "Board", "feed": "x", "kind": "releases"})
    assert all(r["kind"] == "releases" for r in rows)
    forum = b'<rss><channel><item><title>APC&amp;TCP-News &#8226; Amiga Future 182 released</title><link>https://x/1</link>' \
            b'<description>new: done by Vesuri</description></item></channel></rss>'
    row = news.parse_feed(forum, {"name": "F", "feed": "x"})[0]
    assert row["title"] == "Amiga Future 182 released" and row["summary"] == "" and row["kind"] == ""
    news.store(conn, rows + [row])
    c = create_app(conn.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    assert b"Amiga Future 182" in c.get("/news").data and b"MorphOS 3.20" not in c.get("/news").data
    assert b"MorphOS 3.20" in c.get("/news?kind=releases").data and b"release</span>" in c.get("/news?kind=releases").data
    assert b"MorphOS 3.20" in c.get("/news?kind=all").data
    import feedparser
    assert len(feedparser.parse(c.get("/news.atom?kind=releases").data).entries) == 3
    assert len(feedparser.parse(c.get("/news.atom").data).entries) == 1
    conn.execute("UPDATE news SET language = 'fr' WHERE title LIKE 'Amiga Future%'")
    conn.commit()
    assert b"Amiga Future 182" in c.get("/news?language=fr").data and b"Amiga Future 182" not in c.get("/news?language=en").data
    assert len(feedparser.parse(c.get("/news.atom?language=fr").data).entries) == 1


def test_sync_back_failure_is_logged_not_fatal(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setattr(db, "SHARE_PREFIX", str(share) + "/")
    monkeypatch.setattr(db.tempfile, "gettempdir", lambda: str(tmp_path / "local"))
    store = str(share / "amigadex.db")
    c = db.connect(db.working_copy(store)); c.close()
    monkeypatch.setattr(db.shutil, "copyfile", lambda a, b: (_ for _ in ()).throw(OSError("disk I/O error")))
    assert db.sync_back(store, log=lambda *_: None) is False
    c = db.connect(db.working_copy(store))
    assert db.recent_errors(c)[0]["place"] == "db sync_back"
    c.close()


def test_a_trusted_organisation_brings_its_ports_and_leaves_its_mirrors(conn):
    import json as _json
    from conftest import FakeResponse, FakeSession

    def repo(name, fork, description="", pushed="2026-09-01T00:00:00Z"):
        return {"full_name": f"AmigaPorts/{name}", "html_url": f"https://github.com/AmigaPorts/{name}", "name": name,
                "description": description, "topics": [], "language": "C", "stargazers_count": 3, "forks_count": 0,
                "fork": fork, "archived": False, "created_at": "2020-01-01T00:00:00Z", "pushed_at": pushed}

    search = {"total_count": 3, "items": [
        repo("SDL", True, "Simple Directmedia Layer for AmigaOS 4"),     # a port: commits of its own
        repo("tf530", True, "tf530"),                                    # a mirror: nothing of its own
        repo("UUID", False, "UUID library"),                             # no Amiga word, but the organisation is trusted
    ]}
    details = {"SDL": ("libsdl-org/SDL", "main", 42), "tf530": ("terriblefire/tf530", "master", 0)}
    routes = {}
    for name, (parent, branch, ahead) in details.items():
        routes[f"/repos/AmigaPorts/{name}/compare/"] = FakeResponse(200, _json.dumps({"ahead_by": ahead}).encode())
        routes[f"/repos/AmigaPorts/{name}/readme"] = FakeResponse(404, b"{}")
        routes[f"/repos/AmigaPorts/{name}"] = FakeResponse(200, _json.dumps(
            {"full_name": f"AmigaPorts/{name}", "default_branch": branch, "parent": {"full_name": parent, "default_branch": branch}}).encode())
    routes["/readme"] = FakeResponse(404, b"{}")
    routes["/search/repositories"] = FakeResponse(200, _json.dumps(search).encode())
    gh = FakeSession(routes)
    config = {"include_forks": False, "trusted_orgs": ["AmigaPorts"], "github": {"queries": ["org:AmigaPorts"]}}
    repos.crawl(conn, config, {}, log=lambda *_: None, sessions={"github": gh}, sleep=lambda *_: None)
    got = {r["full_name"]: (r["fork_of"], r["ahead"]) for r in conn.execute("SELECT full_name, fork_of, ahead FROM projects")}
    assert got == {"AmigaPorts/SDL": ("libsdl-org/SDL", 42), "AmigaPorts/UUID": ("", 0)}
    assert any("fork:true" in (params or {}).get("q", "") for _, params in gh.calls)      # forks asked for
    assert conn.execute("SELECT COUNT(*) FROM rejected WHERE full_name = 'AmigaPorts/tf530'").fetchone()[0] == 1
    # an unchanged fork is not asked about again
    calls = len(gh.calls)
    repos.crawl(conn, config, {}, log=lambda *_: None, sessions={"github": gh}, sleep=lambda *_: None)
    assert not [u for u, _ in gh.calls[calls:] if "/compare/" in u or u.endswith("/repos/AmigaPorts/SDL")]
    # reclassifying with stricter rules keeps the trusted organisation's projects
    repos.reclassify(conn, log=lambda *_: None)
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 2
    # and the project page says what it is a port of
    app = create_app(conn.execute("PRAGMA database_list").fetchone()["file"])
    pid = conn.execute("SELECT id FROM projects WHERE full_name = 'AmigaPorts/SDL'").fetchone()[0]
    page = app.test_client().get(f"/projects/{pid}").data.decode()
    assert "Port of" in page and "libsdl-org/SDL" in page and "42 commits of its own" in page


def test_unchanged_feeds_cost_a_304(conn):
    """Feeds are read every hour: the second read sends the ETag back, and a 304 changes nothing."""
    body = (FIXTURES / "news.rss").read_bytes()

    class Conditional:
        def __init__(self):
            self.headers, self.sent = {}, []

        def get(self, url, timeout=None, headers=None):
            self.sent.append(headers or {})
            if (headers or {}).get("If-None-Match") == '"v1"':
                return FakeResponse(304)
            return FakeResponse(200, body, headers={"ETag": '"v1"'})

    s = Conditional()
    src = [{"name": "Sample", "feed": "https://sample/rss"}]
    assert news.crawl(conn, src, session=s, log=lambda *_: None) == 3
    assert news.crawl(conn, src, session=s, log=lambda *_: None) == 0
    assert s.sent == [{}, {"If-None-Match": '"v1"'}]
    last = conn.execute("SELECT ok, message FROM crawl_log ORDER BY id DESC LIMIT 1").fetchone()
    assert last["ok"] == 1 and last["message"] == "not changed since the last read"


def test_news_runs_next_to_the_crawl_never_twice(tmp_path, capsys, monkeypatch):
    from amigadex.__main__ import crawl_lock, main, news_lock
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(news, "crawl", lambda *a, **k: print("[news] ran"))
    with crawl_lock(db_path):                                       # a long crawl holds its lock...
        assert main(["news", "--db", db_path]) == 0
        assert "[news] ran" in capsys.readouterr().out             # ...the hourly news run still reads the feeds
    with news_lock(db_path):                                        # the news run is at it...
        assert main(["news", "--db", db_path]) == 0
        assert "another news run is still running" in capsys.readouterr().out
        monkeypatch.setattr(repos, "crawl", lambda *a, **k: None)
        monkeypatch.setattr(sites, "crawl", lambda *a, **k: None)
        assert main(["update", "--db", db_path]) == 0               # ...and the crawl skips its own news phase
        out = capsys.readouterr().out
        assert "the hourly news run is reading the feeds, skipped" in out and "[news] ran" not in out
