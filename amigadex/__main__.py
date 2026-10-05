"""Command line: python -m amigadex <command>

  news            fetch every enabled news feed
  repos           discover projects on GitHub, GitLab, Codeberg
  sites           discover and crawl community websites
  embed           compute vectors for new or changed projects and news (needs OPENAI_API_KEY)
  overlaps        recompute which projects duplicate each other
  submissions     check what visitors submitted on /submit (repos, sites, feeds)
  reclassify      re-run the relevance filter over stored projects (after a rule change), then overlaps
  update          submissions + news + repos + embed + sites + overlaps (what the cron job runs)
  check-sources   try every feed URL and report which ones work
  demo            load fictional sample data (config/demo.json) to try the site
  serve           run the website on http://127.0.0.1:8000
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time

import requests

from . import (DEFAULT_DB, DEFAULT_SOURCES, ROOT, capacity, db, embeddings, load_sources, news, repos, similarity, sites, submit,
               tokens_from_env)


def check_sources(cfg):
    s = requests.Session()
    s.headers["User-Agent"] = news.USER_AGENT
    bad = 0
    for src in cfg.get("news", []):
        state = "" if src.get("enabled", True) else " (disabled)"
        try:
            r = s.get(src["feed"], timeout=20)
            r.raise_for_status()
            n = len(news.parse_feed(r.content, src))
            status = f"OK   {n:3d} items" if n else "EMPTY  not a feed?"
            bad += n == 0
        except Exception as exc:
            status, bad = f"FAIL {type(exc).__name__}: {exc}"[:90], bad + 1
        print(f"{status:40s} {src['name']}{state}\n{'':40s} {src['feed']}")
    return 1 if bad else 0


def load_demo_sites(conn, data):
    now = news.now_iso()
    ids = {}
    for s in data.get("sites", []):
        conn.execute(
            """INSERT OR IGNORE INTO sites (host, home, title, description, kind, platforms, status, origin,
                                           discovered_by, pages, first_seen, last_crawled, last_ok)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            (s["host"], f"https://{s['host']}/", s["title"], s["description"], s["kind"], s["platforms"], s["origin"],
             ids.get(s["by"]), len(s["pages"]), now, now, now))
        ids[s["host"]] = conn.execute("SELECT id FROM sites WHERE host = ?", (s["host"],)).fetchone()[0]
        for path, title, text in s["pages"]:
            conn.execute("INSERT OR IGNORE INTO pages (site_id, url, title, text, fetched) VALUES (?, ?, ?, ?, ?)",
                         (ids[s["host"]], f"https://{s['host']}/{path}", title, text, now))
    for src, dst, n in data.get("site_links", []):
        conn.execute("INSERT OR IGNORE INTO site_links (src, dst, count) VALUES (?, ?, ?)", (ids[src], ids[dst], n))


def peak_rss_mb():
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    except Exception:
        return 0


def fresh_hours():
    """How recent a finished phase must be to be skipped by a resumed `update`: three quarters of the crawl
    interval, so a run cut short by a restart picks up where it stopped, and the next scheduled run does everything.
    0 when there is no in-process schedule (cron): then every run does everything."""
    try:
        return 0.75 * float(os.environ.get("AMIGADEX_CRAWL_HOURS", "0"))
    except ValueError:
        return 0.0


CONFIG_PHASES = ("news", "repos", "sites")   # the phases that read config/sources.toml


def config_stamp(path):
    """A short hash of the sources file. A phase done with an older file is not skipped as fresh: a source added
    by a deploy is crawled by the very next run, not by the next full pass hours later."""
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return ""


def config_pending(conn, sources_path):
    """True when a phase that reads the sources file last ran with a different one (or never recorded which)."""
    stamp = config_stamp(sources_path)
    return any(db.get_meta(conn, f"config:{name}") != stamp for name in CONFIG_PHASES)


def phase_age(conn, name):
    """Seconds since the phase last finished; infinite when it never did."""
    from datetime import datetime, timezone
    done = db.get_meta(conn, f"phase:{name}")
    if not done:
        return float("inf")
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(done)).total_seconds()
    except ValueError:
        return float("inf")


@contextlib.contextmanager
def crawl_lock(db_path, name="crawl"):
    """One crawl at a time per database: a long site crawl must not overlap the next cron run.

    Yields True when the lock was taken, False when another crawl holds it.
    The lock file lives on the local disk, not next to the database: on Azure
    App Service the database is on an SMB share where flock is unreliable.
    A lock that cannot be taken for any reason other than "busy" is an error.
    """
    key = hashlib.sha1(os.path.abspath(db_path).encode()).hexdigest()[:12]
    lock_path = os.path.join(tempfile.gettempdir(), f"amigadex-{key}.lock" if name == "crawl" else f"amigadex-{key}-{name}.lock")
    with open(lock_path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def crawl_busy(db_path):
    """True while a crawl holds the lock of this database."""
    with crawl_lock(db_path) as mine:
        return not mine


def news_lock(db_path):
    """The news run has its own lock: feeds are read every hour (scheduler), next to the long crawl, never twice
    at once. The crawl's own news phase takes it too."""
    return crawl_lock(db_path, "news")


def run_phase(conn, name, run, stamp):
    """Run one phase; record when it finished (or the error), and which sources file it read."""
    try:
        run()
    except Exception as exc:                  # one phase must not take the others down
        db.log_error(conn, f"update {name}", exc)
        if name in CONFIG_PHASES:             # tried with this file: the scheduler must not retry for ever
            db.set_meta(conn, f"config:{name}", stamp)
            conn.commit()
        return False
    db.set_meta(conn, f"phase:{name}", news.now_iso())
    db.set_meta(conn, f"mem:{name}", peak_rss_mb())
    if name in CONFIG_PHASES:
        db.set_meta(conn, f"config:{name}", stamp)
    print(f"[amigadex] {name} done, peak memory {peak_rss_mb()} MB", flush=True)
    conn.commit()
    return True


def main(argv=None):
    p = argparse.ArgumentParser(prog="amigadex", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["news", "repos", "sites", "embed", "overlaps", "reclassify", "submissions", "update", "check-sources", "demo", "serve"])
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--sources", default=DEFAULT_SOURCES)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args(argv)

    cfg = load_sources(args.sources)
    if args.command == "check-sources":
        return check_sources(cfg)
    if args.command == "serve":
        from .web import create_app
        create_app(args.db).run(host=args.host, port=args.port)
        return 0

    local = db.working_copy(args.db)
    db.ensure_healthy(local)
    conn = db.connect(local)
    if args.command == "demo":
        data = json.loads((ROOT / "config" / "demo.json").read_text())
        news.store(conn, data["news"])
        for row in data["projects"]:
            repos.store(conn, repos.finish(row))
        load_demo_sites(conn, data)
        conn.commit()
        similarity.compute_overlaps(conn)
        return 0
    with (news_lock(args.db) if args.command == "news" else crawl_lock(args.db)) as mine:
        if not mine:
            print(f"[amigadex] another {'news run' if args.command == 'news' else 'crawl'} is still running on {args.db}; skipping this run")
            return 0
        news_sources = cfg.get("news", []) + submit.feed_sources(conn)
        last_sync = [time.monotonic()]

        def checkpoint(every=600):
            """Write the working copy back during a long phase, at most every ten minutes."""
            if time.monotonic() - last_sync[0] >= every:
                conn.commit()
                if db.sync_back(args.db):
                    print(f"[db] working copy written back to {args.db} (checkpoint)", flush=True)
                last_sync[0] = time.monotonic()

        phases = [
            ("submissions", lambda: submit.process(conn, tokens_from_env())),
            ("news", lambda: news.crawl(conn, news_sources)),
            ("repos", lambda: repos.crawl(conn, cfg.get("repos", {}), tokens_from_env())),
            ("embed", lambda: embeddings.update(conn)),
            ("sites", lambda: sites.crawl(conn, cfg.get("sites", {}), news_sources, checkpoint=checkpoint)),
            ("overlaps", lambda: similarity.compute_overlaps(conn)),
        ]
        if args.command == "reclassify":
            repos.reclassify(conn)
            db.set_meta(conn, "relevance_version", repos.RELEVANCE_VERSION)
            conn.commit()
            phases = [phases[-1]]
        elif args.command != "update":
            phases = [ph for ph in phases if ph[0] == args.command]
        fresh = fresh_hours() if args.command == "update" else 0
        stamp = config_stamp(args.sources)
        for name, run in phases:
            same_config = name not in CONFIG_PHASES or db.get_meta(conn, f"config:{name}") == stamp
            # A site someone submitted is probed by the very next run, not by the next full pass hours later.
            waiting = name == "sites" and conn.execute(
                "SELECT 1 FROM sites WHERE status = 'candidate' AND origin = 'seed:submitted' LIMIT 1").fetchone()
            if fresh and same_config and not waiting and phase_age(conn, name) < fresh * 3600:
                print(f"[amigadex] {name}: done {phase_age(conn, name) / 3600:.1f} h ago, skipped (resumed run)")
                continue
            if name == "news" and args.command != "news":
                with news_lock(args.db) as free:     # the hourly news run may be at it right now
                    if free:
                        run_phase(conn, name, run, stamp)
                    else:
                        print("[amigadex] news: the hourly news run is reading the feeds, skipped", flush=True)
            else:
                run_phase(conn, name, run, stamp)
            # Written back after every phase, so a restart in the middle of a long crawl loses one phase, not the run.
            if db.sync_back(args.db):
                print(f"[db] working copy written back to {args.db} after {name}", flush=True)
            last_sync[0] = time.monotonic()
        if args.command == "update":
            conn.commit()
            db.daily_backup(args.db, log=lambda m: print(m, flush=True))
            try:
                capacity.record(conn, args.db)       # today's sizes, for the admin forecast
            except Exception as exc:
                db.log_error(conn, "capacity", exc)
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
