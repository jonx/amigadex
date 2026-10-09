"""Reliability: dated backups that keep visitors' settings, sources that keep failing, a stalled crawl."""

import gzip
import sqlite3
from datetime import date, datetime, timedelta, timezone

from amigadex import db
from amigadex.web import create_app


def _iso(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()


def _run(conn, source, ok, hours_ago, message="", kind="news"):
    conn.execute("INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES (?, ?, ?, ?, 0, ?)",
                 (kind, source, _iso(hours_ago), ok, message or ("12 items" if ok else "HTTPError: 503")))


def test_failing_sources_need_two_failed_runs_in_a_row(tmp_path):
    conn = db.connect(str(tmp_path / "a.db"))
    for h, ok in [(12, True), (9, False), (6, False), (3, False)]:
        _run(conn, "Broken", ok, h)
    for h, ok in [(9, False), (6, True), (3, False)]:                 # one bad minute: not reported
        _run(conn, "Flaky", ok, h)
    _run(conn, "Fine", True, 3)
    _run(conn, "Never worked", False, 6)
    _run(conn, "Never worked", False, 3)
    _run(conn, "Removed", False, 100)                                  # no longer crawled: not reported
    _run(conn, "Removed", False, 97)
    conn.commit()
    rows = {r["source"]: r for r in db.failing_sources(conn)}
    assert set(rows) == {"Broken", "Never worked"}
    assert rows["Broken"]["streak"] == 3 and rows["Broken"]["since"] == _iso(9) and rows["Broken"]["last_ok"] == _iso(12)
    assert rows["Never worked"]["last_ok"] is None and rows["Never worked"]["message"] == "HTTPError: 503"


def test_daily_backup_keeps_settings_and_prunes_old_days(tmp_path):
    store = str(tmp_path / "amigadex.db")
    conn = db.connect(store)
    conn.execute("INSERT INTO user_prefs VALUES ('visitor', '{\"watch\":[\"pistorm\"]}', '2026-10-01T00:00:00+00:00')")
    conn.commit()
    db.write_prefs_mirror(conn, store)
    conn.close()
    quiet = lambda *_: None                                            # noqa: E731
    for day in range(1, 16):
        assert db.daily_backup(store, keep=3, log=quiet, today=date(2026, 10, day))
    assert db.daily_backup(store, keep=3, log=quiet, today=date(2026, 10, 15)) is None   # once a day
    folder = tmp_path / "amigadex.db.backups"
    names = sorted(p.name for p in folder.iterdir())
    # every day what people wrote, three days kept; the whole database once a week, the last two kept
    assert names == sorted(["amigadex-2026-10-08.db.gz", "amigadex-2026-10-15.db.gz"] + [
        f"amigadex-2026-10-{d}.{ext}" for d in (13, 14, 15) for ext in ("keep.json.gz", "user_prefs.json")])
    assert [n for n, _ in db.list_backups(store)] == ["amigadex-2026-10-15.db.gz", "amigadex-2026-10-08.db.gz"]
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress((folder / "amigadex-2026-10-15.db.gz").read_bytes()))
    r = sqlite3.connect(restored)
    assert r.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert r.execute("SELECT data FROM user_prefs WHERE login = 'visitor'").fetchone()[0] == '{"watch":["pistorm"]}'
    import json
    kept = json.loads(gzip.decompress((folder / "amigadex-2026-10-14.keep.json.gz").read_bytes()))
    assert kept["tables"]["user_prefs"][0]["login"] == "visitor" and "news" not in kept["tables"]
    assert db.daily_backup(store, keep=0, log=quiet, today=date(2026, 10, 9)) is None    # turned off


def test_health_feed_status_and_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    monkeypatch.setenv("AMIGADEX_CRAWL_HOURS", "3")
    store = str(tmp_path / "amigadex.db")
    conn = db.connect(store)
    _run(conn, "EAB", False, 6, "ConnectionError: <reset>")
    _run(conn, "EAB", False, 3, "ConnectionError: <reset>")
    _run(conn, "Amiga Future", True, 3)
    db.set_meta(conn, "phase:news", _iso(9))                           # two scheduled runs missed
    conn.commit()
    c = create_app(store).test_client()

    feed = c.get("/health.atom")
    assert feed.status_code == 200 and feed.content_type.startswith("application/atom+xml")
    body = feed.data.decode()
    assert "EAB (news) fails: 2 runs in a row" in body and "ConnectionError: &lt;reset&gt;" in body
    assert "No crawl has finished for 9 hours" in body and "Amiga Future" not in body

    status = c.get("/api/status").get_json()
    assert [f["source"] for f in status["failing_sources"]] == ["EAB"]
    assert status["crawl_stalled"]["hours"] == 9 and status["last_backup"] is None

    page = c.get("/sources").data.decode()
    assert 'id="failing"' in page and "Needs a look" in page and "No crawl has finished for 9 hours" in page
    assert 'href="/health.atom"' in page

    db.daily_backup(store, log=lambda *_: None)
    conn.execute("DELETE FROM crawl_log WHERE source = 'EAB'")
    db.set_meta(conn, "phase:news", _iso(1))
    conn.commit()
    page = c.get("/sources").data.decode()
    assert "Every source worked on its last run" in page and "Last daily backup: amigadex-" in page
    assert "<entry>" not in c.get("/health.atom").data.decode()
