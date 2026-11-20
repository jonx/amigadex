"""Sources failing run after run are paused, longer each time; an admin pauses and resumes them on /sources."""

from amigadex import db, news
from conftest import FakeResponse, FakeSession

SRC = {"name": "Refusing", "feed": "https://refusing.example/feed", "language": "en"}
SLOW = {"name": "Slow", "feed": "https://slow.example/feed", "language": "en"}


def run(conn, session, sources):
    news.crawl(conn, sources, session=session, log=lambda *_: None, sleep=lambda *_: None)


def test_a_403_is_paused_after_two_runs_other_errors_after_three(conn):
    session = FakeSession({"refusing.example": FakeResponse(403, b""), "slow.example": FakeResponse(503, b"")})
    run(conn, session, [SRC, SLOW])
    assert not db.paused(conn, "news", "Refusing")
    run(conn, session, [SRC, SLOW])
    assert db.paused(conn, "news", "Refusing") and not db.paused(conn, "news", "Slow")
    run(conn, session, [SRC, SLOW])
    assert db.paused(conn, "news", "Slow")
    calls = len(session.calls)
    run(conn, session, [SRC, SLOW])
    assert len(session.calls) == calls                                       # paused sources are not read
    # the pause ends: one more try, and a failure doubles it
    conn.execute("UPDATE source_pauses SET until = '2000-01-01T00:00:00+00:00'")
    run(conn, session, [SRC])
    first = conn.execute("SELECT until FROM source_pauses WHERE source = 'Refusing'").fetchone()[0]
    assert first > "2026" and "3 failures" in db.paused(conn, "news", "Refusing")["reason"]


def test_admin_pauses_and_resumes(filled, monkeypatch):
    from test_maintainers import sign_in
    from test_my import client_for
    c = client_for(filled, monkeypatch)
    monkeypatch.setenv("AMIGADEX_ADMINS", "jonx")
    assert c.post("/admin/sources/pause", data={"source": "Sample", "action": "pause"}).status_code in (302, 401, 403)
    sign_in(c, "jonx")
    page = c.get("/sources").data.decode()
    assert 'id="feeds"' in page and ">Pause</button>" in page
    c.post("/admin/sources/pause", data={"csrf": "tok", "source": "Sample", "action": "pause"})
    assert db.paused(filled, "news", "Sample")["manual"] == 1
    assert "until resumed" in c.get("/sources").data.decode()
    c.post("/admin/sources/pause", data={"csrf": "tok", "source": "Sample", "action": "resume"})
    assert db.paused(filled, "news", "Sample") is None


def test_codeberg_asking_to_slow_down_pauses_the_query(conn):
    for _ in range(2):
        conn.execute("INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES "
                     "('repos', 'codeberg amiga', '2026-11-10T00:00:00+00:00', 0, 0, 'HTTPError: 429 Client Error')")
    assert db.pause_after_failure(conn, "repos", "codeberg amiga", "HTTPError: 429 Client Error: Too Many Requests")
    assert db.paused(conn, "repos", "codeberg amiga")


def test_leftovers_of_interrupted_copies_are_removed(tmp_path):
    import os, time
    store = tmp_path / "amigadex.db"
    store.write_bytes(b"db")
    os.makedirs(db.backup_dir(str(store)))
    old = [tmp_path / "amigadex.db.4242.tmp", tmp_path / "amigadex.db.backups" / "amigadex-2026-11-15.db.gz.77.tmp"]
    new = tmp_path / "amigadex.db.99.tmp"
    for f in old + [new]:
        f.write_bytes(b"x" * 1000)
    for f in old:
        os.utime(f, (time.time() - 7 * 3600,) * 2)
    assert db.remove_leftovers(str(store), log=lambda *_: None) == 2000
    assert not any(f.exists() for f in old) and new.exists() and store.exists()   # a copy under way is left alone
