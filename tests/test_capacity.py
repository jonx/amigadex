"""Index size and capacity: daily measures, and when the trend meets the disk or memory limit."""

import gzip
from datetime import date, datetime, timedelta, timezone

from amigadex import capacity, db
from test_auth import sign_in, site  # noqa: F401


TODAY = date(2026, 10, 5)


def test_forecast_meets_the_limit_on_the_trend():
    pts = [(TODAY - timedelta(days=i), 5.0 - 0.1 * i) for i in range(10)]        # 0.1 a day, 5.0 today
    fc = capacity.forecast(pts, 10.0, TODAY)
    assert round(fc["per_day"], 3) == 0.1 and fc["days"] == 50 and fc["date"] == "2026-11-24"
    flat = [(TODAY - timedelta(days=i), 5.0 + (i % 2) * 0.01) for i in range(10)]
    assert capacity.forecast([(d, 5.0) for d, _ in flat], 10.0, TODAY)["days"] is None     # not growing
    assert capacity.forecast(pts[:2], 10.0, TODAY) is None                                # too few days
    assert capacity.forecast(pts, None, TODAY) is None                                    # no known limit


def test_chart_draws_measures_trend_and_limit():
    pts = [(TODAY - timedelta(days=i), 5.0 - 0.1 * i) for i in range(10)]
    c = capacity.chart(pts, 10.0, "GB", TODAY)
    assert len(c["points"]) == 10 and c["limit_y"] is not None and c["trend"]
    assert c["trend"]["y2"] == c["limit_y"]                     # the dashed line stops where it meets the limit
    assert all(c["left"] <= p["x"] <= c["right"] for p in c["points"])
    assert capacity.chart([], 10.0, "GB", TODAY) is None


def test_backups_tell_the_database_size_of_past_days(tmp_path):
    store = str(tmp_path / "amigadex.db")
    folder = tmp_path / "amigadex.db.backups"
    folder.mkdir()
    (folder / "amigadex-2026-10-03.db.gz").write_bytes(gzip.compress(b"x" * 12345))
    assert capacity.backup_sizes(store) == {"2026-10-03": 12345}


def test_admin_shows_size_and_forecast(site, monkeypatch):  # noqa: F811
    c, conn, _ = site
    monkeypatch.setenv("AMIGADEX_DISK_LIMIT_GB", "10")
    monkeypatch.setenv("AMIGADEX_MEMORY_LIMIT_MB", "1700")
    today = datetime.now(timezone.utc).date()            # the day the site measures, in UTC
    for i in range(1, 15):
        conn.execute("INSERT INTO capacity (day, db_bytes, disk_used, disk_total, mem_peak_mb) VALUES (?, ?, ?, ?, ?)",
                     ((today - timedelta(days=i)).isoformat(), 1, (4 - 0.05 * i) * capacity.GB, 10 * capacity.GB, 900 - 5 * i))
    conn.commit()
    sign_in(c)
    page = c.get("/admin").data.decode()
    assert 'id="size"' in page and "Index size and capacity" in page
    assert "limit 10.0 GB" in page and "limit 1700 MB" in page and "<polyline" in page
    row = conn.execute("SELECT * FROM capacity WHERE day = ?", (today.isoformat(),)).fetchone()
    assert row["news"] > 0 and row["disk_total"] == 10 * capacity.GB          # today measured on the way


def test_table_sizes_are_measured_once_a_day(conn):
    from datetime import date
    from amigadex import capacity, db
    first = capacity.table_sizes(conn, date(2026, 10, 9))
    db.set_meta(conn, "table_sizes", '{"day": "2026-10-09", "tables": [["news", 1]]}')
    assert capacity.table_sizes(conn, date(2026, 10, 9)) == [("news", 1)]          # kept for the day
    assert capacity.table_sizes(conn, date(2026, 10, 10)) == first or first == []  # measured again the next day


def test_a_step_then_flat_days_is_not_a_trend():
    from datetime import date, timedelta
    from amigadex import capacity
    t = date(2026, 10, 13)
    step = [(t - timedelta(days=4), 290), *((t - timedelta(days=d), 440) for d in range(4))]
    assert capacity.forecast(step, 578, t)["days"] is None                    # the admin page said "out of memory in 3 days"
    growing = [(t - timedelta(days=d), 400 - 10 * d) for d in range(6)]
    assert capacity.forecast(growing, 500, t)["days"] == 10                    # a real trend is still seen


def test_the_admin_page_does_not_wait_for_the_crawl(conn, tmp_path):
    """The crawl holding the write lock: the daily measure is shown, not stored, after a second instead of 30."""
    import sqlite3, time
    from amigadex import capacity
    path = conn.execute("PRAGMA database_list").fetchone()["file"]
    crawl = sqlite3.connect(path)
    crawl.execute("BEGIN IMMEDIATE")                       # what a crawl writing holds
    try:
        t = time.monotonic()
        m = capacity.record(conn, str(tmp_path / "store.db"))
        assert m["news"] >= 0 and time.monotonic() - t < 5
    finally:
        crawl.rollback()
        crawl.close()
