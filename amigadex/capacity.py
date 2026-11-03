"""How big the index is, and when it will outgrow the disk or the memory of the plan.

Once a day (after a crawl, and when the admin page is opened) the sizes are measured and kept in the `capacity`
table, one row per day. The admin page draws them and extends the trend of the last weeks, a straight line fitted
to the measures, until it meets the limit: that date is the forecast. The daily backups give the database size of
the days before the first measure (a gzip file records the size of what it holds).
"""

import gzip
import os
import shutil
import struct
from datetime import date, datetime, timedelta, timezone

from . import db, scheduler

GB, MB = 1024 ** 3, 1024 ** 2
FIT_DAYS = 30          # the trend is fitted to the last month of measures
MIN_POINTS = 3         # and needs at least three days of them


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _folder_size(path):
    total = 0
    for root, _, files in os.walk(path):
        total += sum(_size(os.path.join(root, f)) for f in files)
    return total


def disk_limit(path):
    """(used, total) bytes of the disk holding `path`. AMIGADEX_DISK_LIMIT_GB overrides the total: an App Service
    plan has a storage quota (10 GB on B1, shared by its apps) that the share does not always report."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None, None
    total = usage.total
    try:
        total = float(os.environ["AMIGADEX_DISK_LIMIT_GB"]) * GB
    except (KeyError, ValueError):
        if total > 2 * 1024 * GB:              # a storage account seen from the inside: no real limit to show
            return usage.used, None
    return usage.used, total


def memory_now(conn):
    """MB: what the site process uses at most, what a crawl used at most, and the limit of the container."""
    mem = scheduler.memory()
    crawl = [int(v) for _, v in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'mem:%'") if str(v).isdigit()]
    # The limit: the container's own when it has one; else what the machine has free plus what Amigadex holds now,
    # since the other apps of the App Service plan share the same memory (1.75 GB on B1).
    limit = mem.get("container_limit")
    if not limit and mem.get("host_available") and mem.get("container_used"):
        limit = mem["host_available"] + mem["container_used"]
    limit = limit or mem.get("host_total")
    try:
        limit = int(os.environ["AMIGADEX_MEMORY_LIMIT_MB"])
    except (KeyError, ValueError):
        pass
    return {"web": mem.get("process_peak_rss", 0), "crawl": max(crawl, default=0), "limit": limit,
            "used_now": mem.get("container_used")}


def measure(conn, store):
    """The sizes of today, as one dict."""
    local = db.working_copy(store)
    store_dir = os.path.dirname(os.path.abspath(store)) or "."
    home_used, home_total = disk_limit(store_dir)
    mem = memory_now(conn)
    counts = conn.execute(
        """SELECT (SELECT COUNT(*) FROM news), (SELECT COUNT(*) FROM projects), (SELECT COUNT(*) FROM pages),
                  (SELECT COUNT(*) FROM sites WHERE status = 'active'), (SELECT COUNT(*) FROM embeddings)""").fetchone()
    return {
        "day": datetime.now(timezone.utc).date().isoformat(),
        "db_bytes": _size(local) + _size(local + "-wal"),
        "store_bytes": _size(store),
        "backups_bytes": _folder_size(db.backup_dir(store)) if os.path.isdir(db.backup_dir(store)) else 0,
        "disk_used": home_used, "disk_total": home_total,
        # both run at once while a crawl runs: the site process, and the crawl in its own process
        "mem_peak_mb": (mem["web"] or 0) + (mem["crawl"] or 0), "mem_limit_mb": mem["limit"],
        "news": counts[0], "projects": counts[1], "pages": counts[2], "sites": counts[3], "vectors": counts[4],
    }


def record(conn, store):
    """Keep today's sizes (the day's highest memory peak). Returns them."""
    m = measure(conn, store)
    try:
        with db.short_wait(conn, 1):
            _store(conn, m)
    except Exception as exc:                  # the crawl holds the lock: shown now, kept at the next view
        if not db.locked(exc):
            raise
        conn.rollback()
    return m


def _store(conn, m):
    conn.execute(
        """INSERT INTO capacity (day, db_bytes, backups_bytes, disk_used, disk_total, mem_peak_mb, mem_limit_mb,
                                 news, projects, pages, sites, vectors)
           VALUES (:day, :db_bytes, :backups_bytes, :disk_used, :disk_total, :mem_peak_mb, :mem_limit_mb,
                   :news, :projects, :pages, :sites, :vectors)
           ON CONFLICT(day) DO UPDATE SET db_bytes = excluded.db_bytes, backups_bytes = excluded.backups_bytes,
               disk_used = excluded.disk_used, disk_total = excluded.disk_total,
               mem_peak_mb = MAX(COALESCE(capacity.mem_peak_mb, 0), COALESCE(excluded.mem_peak_mb, 0)),
               mem_limit_mb = excluded.mem_limit_mb, news = excluded.news, projects = excluded.projects,
               pages = excluded.pages, sites = excluded.sites, vectors = excluded.vectors""", m)
    conn.commit()


def backup_sizes(store):
    """{day: database bytes} read from the daily backups: gzip ends with the size of what it holds (mod 4 GB)."""
    out = {}
    for name, _ in db.list_backups(store):
        day = name.rsplit("-", 3)[-3:]
        try:
            d = date.fromisoformat("-".join(day)[:10]).isoformat()
            with open(os.path.join(db.backup_dir(store), name), "rb") as f:
                f.seek(-4, os.SEEK_END)
                out[d] = struct.unpack("<I", f.read(4))[0]
        except (OSError, ValueError, struct.error, gzip.BadGzipFile):
            continue
    return out


def fit(points, today):
    """A line through [(day, value)] of the last FIT_DAYS, robust to steps: (value today, growth per day) or None."""
    first = today - timedelta(days=FIT_DAYS)
    pts = [((d - today).days, v) for d, v in points if v is not None and d >= first]
    if len(pts) < MIN_POINTS or max(x for x, _ in pts) - min(x for x, _ in pts) < 2:
        return None
    # Theil-Sen: the median of the slopes between every two days, and the median intercept. One step (a new
    # crawl phase, a restart) followed by flat days is a step, not a trend: least squares turned 290 MB then four
    # days at 440 MB into "+30 MB a day, out of memory in 3 days".
    slopes = sorted((y2 - y1) / (x2 - x1) for i, (x1, y1) in enumerate(pts) for x2, y2 in pts[i + 1:] if x2 != x1)
    slope = _median(slopes)
    return _median([y - slope * x for x, y in pts]), slope


def _median(values):
    values = sorted(values)
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def forecast(points, limit, today):
    """When the trend meets `limit`: {"days", "date", "per_day", "now"}; days None when it does not grow."""
    line = fit(points, today)
    if not line or not limit:
        return None
    now, per_day = line
    if per_day <= 0:
        return {"days": None, "date": None, "per_day": per_day, "now": now}
    days = round(max(0, (limit - now) / per_day))
    return {"days": days, "date": (today + timedelta(days=days)).isoformat() if days < 3650 else None,
            "per_day": per_day, "now": now}


def chart(series, limit, unit, today, horizon=None):
    """An SVG-ready description: measured points, the projected line, the limit, and the axis labels.

    `series`: [(day, value)] in `unit`s. The x axis runs from the first measure to the forecast date (at most a year
    ahead, at least a month), the y axis from 0 to a little above the limit."""
    pts = sorted((d, v) for d, v in series if v is not None)
    if not pts:
        return None
    fc = forecast(pts, limit, today)
    start = pts[0][0]
    end = today + timedelta(days=60)            # not growing, or full in more than a year: the next two months
    if fc and fc["days"] is not None and fc["days"] <= 365:
        end = today + timedelta(days=max(int(fc["days"] * 1.1), 30))
    span = max((end - start).days, 1)
    top = max([v for _, v in pts] + [limit or 0]) * 1.08 or 1
    W, H, L, B = 640, 200, 44, 24          # plot box: x from L to W-8, y from 8 to H-B
    x = lambda d: L + (W - 8 - L) * (d - start).days / span          # noqa: E731
    y = lambda v: 8 + (H - B - 8) * (1 - v / top)                     # noqa: E731
    out = {"w": W, "h": H, "left": L, "bottom": H - B, "right": W - 8, "unit": unit,
           "points": [{"x": round(x(d), 1), "y": round(y(v), 1), "label": f"{d:%d %b}: {v:,.1f} {unit}"} for d, v in pts],
           "limit_y": round(y(limit), 1) if limit else None, "limit": limit, "forecast": fc,
           "x_labels": [(round(x(d), 1), f"{d:%d %b}") for d in (start, today, end)
                        if d in (start, end) or min(x(d) - x(start), x(end) - x(d)) > 60],
           "y_labels": [(round(y(v), 1), f"{v:,.1f}" if top < 20 else f"{v:,.0f}") for v in (0, (limit or top / 1.08) / 2, limit or top / 1.08)]}
    if fc and fc["per_day"] is not None:
        a = (today, fc["now"])
        b_day = end
        b_val = fc["now"] + fc["per_day"] * (end - today).days
        if limit and fc["days"] is not None and b_val > limit:
            b_day, b_val = today + timedelta(days=fc["days"]), limit
        out["trend"] = {"x1": round(x(a[0]), 1), "y1": round(y(max(a[1], 0)), 1),
                        "x2": round(x(b_day), 1), "y2": round(y(max(b_val, 0)), 1)}
    return out


def report(conn, store):
    """Everything the admin page shows about size: today's measure, by table, and the two forecasts."""
    now = record(conn, store)
    today = datetime.now(timezone.utc).date()
    rows = conn.execute("SELECT * FROM capacity ORDER BY day").fetchall()
    measured = {date.fromisoformat(r["day"]): r for r in rows}

    disk_limit_b = now["disk_total"]
    if disk_limit_b:     # the whole disk: what else is on it stays as it is today, the index and its backups grow
        other = (now["disk_used"] or 0) - now["store_bytes"] - now["backups_bytes"]
        disk_series = [(d, (r["disk_used"] or 0) / GB) for d, r in measured.items() if r["disk_used"]]
        gz = {name[-16:-6]: n for name, n in db.list_backups(store)}               # backup files by day
        for d, size in backup_sizes(store).items():                   # before the first measure: from the backups
            if date.fromisoformat(d) not in measured:
                kept = sum(n for day, n in gz.items() if day <= d)
                disk_series.append((date.fromisoformat(d), (other + size + kept) / GB))
    else:
        disk_series = [(d, ((r["db_bytes"] or 0) + (r["backups_bytes"] or 0)) / GB) for d, r in measured.items()]
    mem_series = [(d, r["mem_peak_mb"]) for d, r in measured.items() if r["mem_peak_mb"]]
    mem_limit = now["mem_limit_mb"]

    biggest = table_sizes(conn, today)
    return {"now": now, "tables": biggest, "days": len(measured),
            "disk": chart(disk_series, disk_limit_b / GB if disk_limit_b else None, "GB", today),
            "disk_whole": bool(disk_limit_b),
            "memory": chart(mem_series, mem_limit, "MB", today)}


def table_sizes(conn, today):
    """The biggest tables, measured once a day: dbstat reads every page of the database, which takes long on a
    large index (it made the admin page slow)."""
    import json
    try:
        kept = json.loads(db.get_meta(conn, "table_sizes") or "{}")
    except ValueError:
        kept = {}
    if kept.get("day") == today.isoformat():
        return [tuple(t) for t in kept["tables"]]
    tables = {}
    try:
        names = {r[0]: r[1] for r in conn.execute("SELECT name, tbl_name FROM sqlite_master")}
        for name, size in conn.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
            table = names.get(name, name)
            for base in ("news_fts", "projects_fts", "pages_fts"):
                if table.startswith(base):
                    table = f"{base[:-4]} (full-text index)"
            tables[table] = tables.get(table, 0) + size
    except Exception:                                      # dbstat is optional in SQLite builds
        tables = {}
    biggest = sorted(tables.items(), key=lambda kv: -kv[1])[:8]
    if biggest:
        try:
            with db.short_wait(conn, 1):
                db.set_meta(conn, "table_sizes", json.dumps({"day": today.isoformat(), "tables": biggest}))
                conn.commit()
        except Exception as exc:
            if not db.locked(exc):
                raise
            conn.rollback()
    return biggest
