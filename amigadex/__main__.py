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

import requests

from . import DEFAULT_DB, DEFAULT_SOURCES, ROOT, db, embeddings, load_sources, news, repos, similarity, sites, submit


def tokens_from_env():
    return {
        "github": os.environ.get("GITHUB_TOKEN"),
        "gitlab": os.environ.get("GITLAB_TOKEN"),
        "codeberg": os.environ.get("CODEBERG_TOKEN"),
    }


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


@contextlib.contextmanager
def crawl_lock(db_path):
    """One crawl at a time per database: a long site crawl must not overlap the next cron run.

    Yields True when the lock was taken, False when another crawl holds it.
    The lock file lives on the local disk, not next to the database: on Azure
    App Service the database is on an SMB share where flock is unreliable.
    A lock that cannot be taken for any reason other than "busy" is an error.
    """
    key = hashlib.sha1(os.path.abspath(db_path).encode()).hexdigest()[:12]
    lock_path = os.path.join(tempfile.gettempdir(), f"amigadex-{key}.lock")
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
    with crawl_lock(args.db) as mine:
        if not mine:
            print(f"[amigadex] another crawl is still running on {args.db}; skipping this run")
            return 0
        if args.command in ("submissions", "update"):
            submit.process(conn, tokens_from_env())
        news_sources = cfg.get("news", []) + submit.feed_sources(conn)
        if args.command in ("news", "update"):
            news.crawl(conn, news_sources)
        if args.command in ("repos", "update"):
            repos.crawl(conn, cfg.get("repos", {}), tokens_from_env())
        if args.command in ("embed", "update"):
            embeddings.update(conn)
        if args.command in ("sites", "update"):
            sites.crawl(conn, cfg.get("sites", {}), news_sources)
        if args.command == "reclassify":
            repos.reclassify(conn)
            db.set_meta(conn, "relevance_version", repos.RELEVANCE_VERSION)
            conn.commit()
        if args.command in ("overlaps", "reclassify", "update"):
            similarity.compute_overlaps(conn)
        conn.close()
        if db.sync_back(args.db):
            print(f"[db] working copy written back to {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
