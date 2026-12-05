"""SQLite storage. One file, FTS5 for search, no server to run."""

import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

# WAL gives the best concurrency on a local disk. It does not work on network
# filesystems (SMB/CIFS shares such as the /home mount of Azure App Service):
# set AMIGADEX_JOURNAL=delete there and keep a single instance.
JOURNAL_MODE = os.environ.get("AMIGADEX_JOURNAL", "wal").lower()
BUSY_TIMEOUT = float(os.environ.get("AMIGADEX_BUSY_TIMEOUT", "30"))  # seconds to wait for a lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    id          INTEGER PRIMARY KEY,
    url         TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    summary     TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL,
    language    TEXT NOT NULL DEFAULT 'en',
    published   TEXT,               -- ISO 8601, UTC
    fetched     TEXT NOT NULL,
    platforms   TEXT NOT NULL DEFAULT '',  -- space-separated tags
    kind        TEXT NOT NULL DEFAULT '',  -- '' for news, 'blogs', 'discussions', 'releases' for upload feeds (Aminet...)
    weight      REAL NOT NULL DEFAULT 1    -- the source's importance (config), lifts the item in search and digests
);
CREATE INDEX IF NOT EXISTS news_published ON news(published DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS news_fts USING fts5(
    title, summary, source, platforms,
    content='news', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS news_ai AFTER INSERT ON news BEGIN
    INSERT INTO news_fts(rowid, title, summary, source, platforms)
    VALUES (new.id, new.title, new.summary, new.source, new.platforms);
END;
CREATE TRIGGER IF NOT EXISTS news_ad AFTER DELETE ON news BEGIN
    INSERT INTO news_fts(news_fts, rowid, title, summary, source, platforms)
    VALUES ('delete', old.id, old.title, old.summary, old.source, old.platforms);
END;
CREATE TRIGGER IF NOT EXISTS news_au AFTER UPDATE ON news BEGIN
    INSERT INTO news_fts(news_fts, rowid, title, summary, source, platforms)
    VALUES ('delete', old.id, old.title, old.summary, old.source, old.platforms);
    INSERT INTO news_fts(rowid, title, summary, source, platforms)
    VALUES (new.id, new.title, new.summary, new.source, new.platforms);
END;

CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY,
    forge       TEXT NOT NULL,       -- github, gitlab, codeberg, ...
    full_name   TEXT NOT NULL,       -- owner/name
    url         TEXT NOT NULL,
    homepage    TEXT NOT NULL DEFAULT '',   -- project or author website, seeds the site crawler
    fork_of     TEXT NOT NULL DEFAULT '',   -- for a port kept from a trusted organisation: the project it forks
    ahead       INTEGER NOT NULL DEFAULT 0, -- and how many commits of its own it carries over that project
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    topics      TEXT NOT NULL DEFAULT '',   -- space-separated
    language    TEXT NOT NULL DEFAULT '',
    stars       INTEGER NOT NULL DEFAULT 0,
    forks       INTEGER NOT NULL DEFAULT 0,
    is_fork     INTEGER NOT NULL DEFAULT 0,
    archived    INTEGER NOT NULL DEFAULT 0,
    license     TEXT NOT NULL DEFAULT '',
    created     TEXT,
    pushed      TEXT,
    readme      TEXT NOT NULL DEFAULT '',   -- first few KB, for search and similarity
    platforms   TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    fetched     TEXT NOT NULL,
    UNIQUE(forge, full_name)
);
CREATE INDEX IF NOT EXISTS projects_pushed ON projects(pushed DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS projects_fts USING fts5(
    name, description, topics, readme, platforms,
    content='projects', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS projects_ai AFTER INSERT ON projects BEGIN
    INSERT INTO projects_fts(rowid, name, description, topics, readme, platforms)
    VALUES (new.id, new.name, new.description, new.topics, new.readme, new.platforms);
END;
CREATE TRIGGER IF NOT EXISTS projects_ad AFTER DELETE ON projects BEGIN
    INSERT INTO projects_fts(projects_fts, rowid, name, description, topics, readme, platforms)
    VALUES ('delete', old.id, old.name, old.description, old.topics, old.readme, old.platforms);
END;
CREATE TRIGGER IF NOT EXISTS projects_au AFTER UPDATE ON projects BEGIN
    INSERT INTO projects_fts(projects_fts, rowid, name, description, topics, readme, platforms)
    VALUES ('delete', old.id, old.name, old.description, old.topics, old.readme, old.platforms);
    INSERT INTO projects_fts(rowid, name, description, topics, readme, platforms)
    VALUES (new.id, new.name, new.description, new.topics, new.readme, new.platforms);
END;

-- Pairs of projects that look like they solve the same problem.
-- Recomputed in full by `amigadex overlaps`; a < b always.
CREATE TABLE IF NOT EXISTS overlaps (
    a      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    b      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    score  REAL NOT NULL,
    shared TEXT NOT NULL DEFAULT '',   -- the terms that drove the match
    PRIMARY KEY (a, b)
);
CREATE INDEX IF NOT EXISTS overlaps_b ON overlaps(b);

-- The community web: every Amiga-related website the crawler knows about.
-- Sites come from seeds (config, news sources, project homepages) or are
-- discovered by following links out of sites already known.
CREATE TABLE IF NOT EXISTS sites (
    id            INTEGER PRIMARY KEY,
    host          TEXT NOT NULL UNIQUE,     -- www. stripped, lower case
    home          TEXT NOT NULL,            -- URL crawling starts from
    title         TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '', -- forum, news, wiki, personal, project, shop, archive, other
    language      TEXT NOT NULL DEFAULT '',
    platforms     TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'candidate', -- candidate, active, rejected, dead, blocked
    origin        TEXT NOT NULL DEFAULT '', -- seed:config, seed:news, seed:project, link
    discovered_by INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    amiga_score   REAL NOT NULL DEFAULT 0,  -- share of crawled text that is about the Amiga
    pages         INTEGER NOT NULL DEFAULT 0,
    first_seen    TEXT NOT NULL,
    last_crawled  TEXT,
    last_ok       TEXT,                     -- last time the site answered
    last_error    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sites_status ON sites(status);

CREATE TABLE IF NOT EXISTS pages (
    id        INTEGER PRIMARY KEY,
    site_id   INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    url       TEXT NOT NULL UNIQUE,
    title     TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL DEFAULT '',
    platforms TEXT NOT NULL DEFAULT '',
    fetched   TEXT NOT NULL,
    modified  TEXT                        -- Last-Modified header, when given
);
CREATE INDEX IF NOT EXISTS pages_site ON pages(site_id);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    title, text,
    content='pages', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
    INSERT INTO pages_fts(rowid, title, text) VALUES (new.id, new.title, new.text);
END;

-- Which site links to which: drives discovery and shows how the community is connected.
CREATE TABLE IF NOT EXISTS site_links (
    src   INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    dst   INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (src, dst)
);
CREATE INDEX IF NOT EXISTS site_links_dst ON site_links(dst);

-- Search hits that turned out not to be Amiga-related, so the next crawl
-- skips them (and their README download) until they are pushed again.
CREATE TABLE IF NOT EXISTS rejected (
    forge     TEXT NOT NULL,
    full_name TEXT NOT NULL,
    pushed    TEXT,
    PRIMARY KEY (forge, full_name)
);

-- What visitors proposed through /submit, and what the crawl made of it.
CREATE TABLE IF NOT EXISTS submissions (
    id        INTEGER PRIMARY KEY,
    url       TEXT NOT NULL UNIQUE,
    kind      TEXT NOT NULL,                 -- repo, site, feed
    note      TEXT NOT NULL DEFAULT '',
    submitted TEXT NOT NULL,
    ip_hash   TEXT NOT NULL DEFAULT '',
    status    TEXT NOT NULL DEFAULT 'pending', -- pending, accepted, rejected
    processed TEXT,
    message   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS submissions_ip ON submissions(ip_hash, submitted);

-- News sources added by submission; the crawl reads them after config/sources.toml.
CREATE TABLE IF NOT EXISTS feeds (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL,
    site     TEXT NOT NULL DEFAULT '',
    feed     TEXT NOT NULL UNIQUE,
    language TEXT NOT NULL DEFAULT 'en',
    enabled  INTEGER NOT NULL DEFAULT 1,
    added    TEXT NOT NULL
);

-- One vector per project and per news item, from the embeddings API (see embeddings.py).
CREATE TABLE IF NOT EXISTS embeddings (
    kind      TEXT NOT NULL,        -- project, news
    id        INTEGER NOT NULL,     -- the row in that table
    model     TEXT NOT NULL,
    dim       INTEGER NOT NULL,
    vec       BLOB NOT NULL,        -- float32, unit length
    text_hash TEXT NOT NULL,        -- of the text embedded: unchanged text is not embedded again
    PRIMARY KEY (kind, id)
);

-- What went wrong, in the crawl or in the web app, with the traceback: shown on /sources.
CREATE TABLE IF NOT EXISTS errors (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    place   TEXT NOT NULL,           -- "news amiga-news.de", "web /check"...
    error   TEXT NOT NULL,           -- type and message
    trace   TEXT NOT NULL DEFAULT ''
);

-- What a project's maintainer (its GitHub owner, signed in) says about a neighbour: same thing,
-- not the same (the pair is then hidden), or builds on ours. Symmetric: either project's maintainer may say it.
CREATE TABLE IF NOT EXISTS verdicts (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    other_id   INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    verdict    TEXT NOT NULL,          -- same, different, builds-on
    by         TEXT NOT NULL,
    at         TEXT NOT NULL,
    PRIMARY KEY (project_id, other_id)
);
CREATE INDEX IF NOT EXISTS verdicts_other ON verdicts(other_id);

-- Flags a maintainer sets on their own project: contributors-wanted, happy-to-merge.
-- The platforms of a project as its maintainer or an admin set them, instead of the ones read from its README
-- ("Workbench 3.1" in a description does not make a web desktop an AmigaOS 3 program). The crawl keeps them.
CREATE TABLE IF NOT EXISTS platform_fixes (
    project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    platforms  TEXT NOT NULL,      -- space-separated tags, as in projects.platforms
    by         TEXT NOT NULL,
    at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_flags (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    flag       TEXT NOT NULL,
    by         TEXT NOT NULL,
    at         TEXT NOT NULL,
    PRIMARY KEY (project_id, flag)
);

-- My Amigadex settings of a signed-in visitor (pins, followed topics, muted words...), as the JSON the cookie
-- carries. Only for those who sign in; everyone else keeps them in their own cookie.
-- How often each function of the site is used, per day: never who. No IP, no cookie id, no search text.
CREATE TABLE IF NOT EXISTS usage (
    day   TEXT NOT NULL,
    name  TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, name)
);

-- Messages from /contact. ip_hash only serves the hourly limit and is erased after the hour (contact.py).
CREATE TABLE IF NOT EXISTS messages (
    id       INTEGER PRIMARY KEY,
    at       TEXT NOT NULL,
    topic    TEXT NOT NULL DEFAULT 'other',
    name     TEXT NOT NULL DEFAULT '',
    reply_to TEXT NOT NULL DEFAULT '',
    body     TEXT NOT NULL,
    page     TEXT NOT NULL DEFAULT '',
    status   TEXT NOT NULL DEFAULT 'new',
    ip_hash  TEXT NOT NULL DEFAULT ''
);

-- One row per day: how big the index is, the disk and the memory it takes (capacity.py, for the admin forecast).
CREATE TABLE IF NOT EXISTS capacity (
    day           TEXT PRIMARY KEY,
    db_bytes      INTEGER, backups_bytes INTEGER, disk_used INTEGER, disk_total INTEGER,
    mem_peak_mb   INTEGER, mem_limit_mb  INTEGER,
    news INTEGER, projects INTEGER, pages INTEGER, sites INTEGER, vectors INTEGER
);

CREATE TABLE IF NOT EXISTS user_prefs (
    login   TEXT PRIMARY KEY,          -- GitHub login, lower case
    data    TEXT NOT NULL,
    updated TEXT NOT NULL
);

-- What the maintainers did from the site, for the record.
CREATE TABLE IF NOT EXISTS admin_log (
    id     INTEGER PRIMARY KEY,
    at     TEXT NOT NULL,
    who    TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT ''
);

-- Small key/value store: versions of rules applied to the data, so a deploy
-- with new rules can re-process what is already stored.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crawl_log (
    id       INTEGER PRIMARY KEY,
    kind     TEXT NOT NULL,
    source   TEXT NOT NULL,
    started  TEXT NOT NULL,
    ok       INTEGER NOT NULL,
    items    INTEGER NOT NULL DEFAULT 0,
    message  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS crawl_log_source ON crawl_log (kind, source, id);

-- A source the crawl leaves alone for a while: by itself after failures in a row (until a date), or by an admin
-- (manual, until resumed).
CREATE TABLE IF NOT EXISTS source_pauses (
    kind     TEXT NOT NULL,
    source   TEXT NOT NULL,
    until    TEXT,                 -- NULL: until an admin resumes it
    reason   TEXT NOT NULL DEFAULT '',
    manual   INTEGER NOT NULL DEFAULT 0,
    at       TEXT NOT NULL,
    PRIMARY KEY (kind, source)
);
"""


class short_wait:
    """`with short_wait(conn):` a write that can wait: while the crawl holds the lock, give up after `seconds`
    instead of BUSY_TIMEOUT. For what a page writes on the side (counters, a daily measure): a visitor must not
    wait half a minute for it."""

    def __init__(self, conn, seconds=1.0):
        self.conn, self.ms = conn, int(seconds * 1000)

    def __enter__(self):
        self.conn.execute(f"PRAGMA busy_timeout = {self.ms}")
        return self.conn

    def __exit__(self, *exc):
        self.conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT * 1000)}")
        return False


def locked(exc):
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)


def connect(path, journal_mode=None):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # AMIGADEX_JOURNAL is for a database on the store (an SMB share on Azure, where WAL does not work). The working
    # copy the site and the crawl share is on the local disk: WAL there, so reads never block writes.
    mode = journal_mode or (JOURNAL_MODE if is_store(str(path)) else "wal")
    if mode not in ("wal", "delete", "truncate", "persist", "memory"):
        raise ValueError(f"unknown journal mode {mode!r}")
    conn.execute(f"PRAGMA journal_mode = {mode}")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn):
    """Add columns introduced after a database was created."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(projects)")}
    if "homepage" not in cols:
        conn.execute("ALTER TABLE projects ADD COLUMN homepage TEXT NOT NULL DEFAULT ''")
        conn.commit()
    if "fork_of" not in cols:
        conn.execute("ALTER TABLE projects ADD COLUMN fork_of TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE projects ADD COLUMN ahead INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(news)")}
    if "kind" not in cols:
        conn.execute("ALTER TABLE news ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
        conn.commit()
    if "weight" not in cols:
        conn.execute("ALTER TABLE news ADD COLUMN weight REAL NOT NULL DEFAULT 1")
        conn.commit()
    if "image" not in cols:         # the picture of a blog post, shown on /blogs
        conn.execute("ALTER TABLE news ADD COLUMN image TEXT NOT NULL DEFAULT ''")
        conn.commit()


def fts_query_any(text, stopwords=(), max_words=12):
    """An FTS5 query that matches any of the telling words of a text (for a description, where all-words would match nothing)."""
    words, seen = [], set()
    for w in "".join(c if c.isalnum() else " " for c in text.lower()).split():
        if len(w) > 2 and w not in stopwords and w not in seen:
            seen.add(w)
            words.append(w)
    return " OR ".join(f'"{w}"' for w in words[:max_words])


def fts_query(text):
    """Turn free text into a safe FTS5 query: every word must match, prefix allowed.

    User input goes through here so that quotes, colons or operators typed into
    the search box never raise an FTS5 syntax error.
    """
    words = [w for w in "".join(c if c.isalnum() else " " for c in text).split() if w]
    return " ".join(f'"{w}"*' for w in words)


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, str(value)))


# ------------------------------------------------------------------- repair

# Base tables, in an order that respects foreign keys. FTS tables are rebuilt by
# the triggers as rows are inserted.
BASE_TABLES = ["news", "projects", "overlaps", "sites", "pages", "site_links", "rejected", "crawl_log",
               "submissions", "feeds", "embeddings", "meta", "errors", "admin_log", "verdicts", "project_flags",
               "user_prefs", "usage", "capacity", "messages"]


def quick_check(path):
    """SQLite's own verdict on the file: 'ok' or the first problems found."""
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA quick_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        return str(exc)
    finally:
        conn.close()


def repair(path, log=print):
    """Rebuild a damaged database from whatever is still readable. Returns the row counts, or None when it was fine.

    Every table is copied into a fresh file, whole when possible, else in
    rowid ranges that shrink around the unreadable pages. The index is
    rebuilt by the next crawl anyway, so losing a few rows costs nothing.
    """
    verdict = quick_check(path)
    if verdict == "ok":
        return None
    log(f"[db] {path} is damaged ({verdict[:120]}); rebuilding from what is readable")
    fresh = f"{path}.repaired"
    if os.path.exists(fresh):
        os.remove(fresh)
    dst = connect(fresh)
    dst.execute("PRAGMA foreign_keys = OFF")          # a parent row may be among the unreadable ones
    dst.execute("ATTACH DATABASE ? AS old", (path,))
    counts = {}
    for table in BASE_TABLES:
        try:
            old_cols = [r[1] for r in dst.execute(f"PRAGMA old.table_info({table})")]
        except sqlite3.DatabaseError:
            old_cols = []
        cols = [c for c in old_cols if c in {r[1] for r in dst.execute(f"PRAGMA main.table_info({table})")}]
        if not cols:
            counts[table] = 0
            continue
        collist = ", ".join(cols)
        try:
            dst.execute(f"INSERT OR IGNORE INTO main.{table} ({collist}) SELECT {collist} FROM old.{table}")
            dst.commit()
        except sqlite3.DatabaseError:
            dst.rollback()
            _salvage(dst, table, collist, log)
        counts[table] = dst.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
    dst.execute("DETACH DATABASE old")
    dst.close()
    os.replace(fresh, path)
    log(f"[db] rebuilt: " + ", ".join(f"{t} {n}" for t, n in counts.items() if n))
    return counts


def _salvage(dst, table, collist, log):
    """Copy a table in rowid ranges, halving a range that fails until single rows are skipped."""
    try:
        lo, hi = dst.execute(f"SELECT MIN(rowid), MAX(rowid) FROM old.{table}").fetchone()
    except sqlite3.DatabaseError:
        lo, hi = 1, 1 << 24
    if lo is None:
        return
    todo, lost = [(lo, hi)], 0
    while todo:
        a, b = todo.pop()
        try:
            dst.execute(f"INSERT OR IGNORE INTO main.{table} ({collist}) SELECT {collist} FROM old.{table} "
                        f"WHERE rowid BETWEEN ? AND ?", (a, b))
            dst.commit()
        except sqlite3.DatabaseError:
            dst.rollback()
            if a == b:
                lost += 1
            else:
                mid = (a + b) // 2
                todo += [(mid + 1, b), (a, mid)]
    log(f"[db] {table}: salvaged in pieces, {lost} rows unreadable")


def ensure_healthy(path, log=print):
    """Repair `path` if SQLite finds it damaged; safe to call from several processes."""
    if not os.path.exists(path):
        return
    with open(f"{path}.repair-lock", "w") as f:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            repair(path, log)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def log_error(conn, place, exc, log=print):
    """Record an exception in the errors table and print its traceback, so both /sources and the container log show it."""
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:]
    log(f"[error] {place}: {type(exc).__name__}: {exc}\n{trace}", file=sys.stderr) if log is print else log(f"[error] {place}: {trace}")
    try:
        conn.execute("INSERT INTO errors (at, place, error, trace) VALUES (?, ?, ?, ?)",
                     (datetime.now(timezone.utc).replace(microsecond=0).isoformat(), place, f"{type(exc).__name__}: {exc}"[:500], trace))
        conn.execute("DELETE FROM errors WHERE id NOT IN (SELECT id FROM errors ORDER BY id DESC LIMIT 200)")
        conn.commit()
    except sqlite3.Error:
        pass                                  # the database itself may be the problem


def recent_errors(conn, limit=20):
    return conn.execute("SELECT * FROM errors ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


USAGE_DAYS = 400


def add_usage(conn, counts):
    """Add {(day, name): n} to the usage counters, and forget days older than USAGE_DAYS."""
    if not counts:
        return
    conn.executemany("""INSERT INTO usage (day, name, count) VALUES (?, ?, ?)
                        ON CONFLICT(day, name) DO UPDATE SET count = count + excluded.count""",
                     [(day, name, n) for (day, name), n in counts.items()])
    oldest = (datetime.now(timezone.utc) - timedelta(days=USAGE_DAYS)).date().isoformat()
    conn.execute("DELETE FROM usage WHERE day < ?", (oldest,))
    conn.commit()


# A source failing run after run is paused, longer each time: a site that refuses robots (403, 401), asks us to slow
# down (429) or lost its feed (404, 410) after 2 runs, any other error (timeouts, 5xx) after 3. The pause doubles with each new failure after it
# ends, up to a month. An admin can pause or resume any source on /sources.
REFUSED_RE = re.compile(r"\b(401|403|404|410|429)\b")


def pause_after_failure(conn, kind, source, message):
    """Called after a failed run: pause the source when its failures in a row call for it. Returns the pause or None."""
    if conn.execute("SELECT 1 FROM source_pauses WHERE kind = ? AND source = ? AND manual", (kind, source)).fetchone():
        return None
    streak = conn.execute(
        """SELECT COUNT(*) FROM crawl_log WHERE kind = ? AND source = ?
           AND id > COALESCE((SELECT MAX(id) FROM crawl_log WHERE kind = ? AND source = ? AND ok), 0)""",
        (kind, source, kind, source)).fetchone()[0]
    refused = bool(REFUSED_RE.search(message or ""))
    first = 2 if refused else 3
    if streak < first:
        return None
    hours = min((24 if refused else 6) * 2 ** (streak - first), 30 * 24)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    until = (now + timedelta(hours=hours)).isoformat()
    reason = f"{streak} failures in a row, last: {(message or '')[:200]}"
    conn.execute("""INSERT INTO source_pauses (kind, source, until, reason, manual, at) VALUES (?, ?, ?, ?, 0, ?)
                    ON CONFLICT(kind, source) DO UPDATE SET until = excluded.until, reason = excluded.reason,
                    at = excluded.at WHERE NOT source_pauses.manual""", (kind, source, until, reason, now.isoformat()))
    conn.commit()
    return {"until": until, "hours": hours}


def paused(conn, kind, source):
    """The pause in force for this source now, or None (an automatic pause that ended no longer holds)."""
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return conn.execute("""SELECT * FROM source_pauses WHERE kind = ? AND source = ? AND (until IS NULL OR until > ?)""",
                        (kind, source, now)).fetchone()


def failing_sources(conn, min_streak=2, recent_days=3):
    """Sources whose last runs all failed: one bad run is often the other site having a bad minute, two in a row
    (six hours apart) means something to look at. Each row says since when, how many runs, and the last error.
    Only sources tried in the last `recent_days`: one removed from the configuration stops being reported."""
    since = (datetime.now(timezone.utc) - timedelta(days=recent_days)).replace(microsecond=0).isoformat()
    return conn.execute(
        """WITH s AS (SELECT kind, source, MAX(id) AS last_id, MAX(CASE WHEN ok THEN id END) AS ok_id
                      FROM crawl_log GROUP BY kind, source),
                f AS (SELECT s.kind, s.source, s.ok_id, last.started AS last, last.message,
                             (SELECT started FROM crawl_log WHERE id = s.ok_id) AS last_ok,
                             (SELECT COUNT(*) FROM crawl_log c WHERE c.kind = s.kind AND c.source = s.source
                                                                AND c.id > COALESCE(s.ok_id, 0)) AS streak,
                             (SELECT MIN(c.id) FROM crawl_log c WHERE c.kind = s.kind AND c.source = s.source
                                                                  AND c.id > COALESCE(s.ok_id, 0)) AS first_id
                      FROM s JOIN crawl_log last ON last.id = s.last_id
                      WHERE NOT last.ok AND last.started >= ?)
           SELECT f.kind, f.source, f.last, f.message, f.last_ok, f.streak, first.started AS since
           FROM f JOIN crawl_log first ON first.id = f.first_id
           WHERE f.streak >= ? ORDER BY first.started, f.kind, f.source""", (since, min_streak)).fetchall()


# ------------------------------------------------- working copy on a network share
#
# On Azure App Service the persistent disk (/home) is an SMB share, where SQLite
# suffers from unreliable locks and "disk I/O error". So the database configured
# there is only the *store*: the app works on a copy on the local disk, restored
# from the store when the container starts and written back after each crawl.

SHARE_PREFIX = os.environ.get("AMIGADEX_SHARE_PREFIX", "/home/")


def is_store(path):
    """True when `path` lives on the network share and needs a local working copy."""
    if os.environ.get("AMIGADEX_LOCAL_COPY") == "0":
        return False
    return os.path.abspath(path).startswith(SHARE_PREFIX)


def working_copy(path):
    """The path to open: `path` itself, or its local working copy (restored from the store if missing)."""
    if not is_store(path):
        return path
    local = os.path.join(tempfile.gettempdir(), "amigadex", os.path.basename(path))
    os.makedirs(os.path.dirname(local), exist_ok=True)
    if not os.path.exists(local) and os.path.exists(path):
        # The store is a plain, consistent file (written whole, then renamed): a byte copy is enough,
        # and SQLite never opens a file on the share.
        shutil.copyfile(path, local + ".restoring")
        os.replace(local + ".restoring", local)
    return local


def sync_back(path, log=print):
    """Write the local working copy back to the store, atomically. No-op when there is no store.

    SQLite's backup API makes a consistent snapshot on the local disk; that
    file is then copied to the share as bytes and renamed into place, so
    SQLite itself never touches the SMB mount (where it gets I/O errors).
    """
    if not is_store(path):
        return False
    local = working_copy(path)
    if not os.path.exists(local):
        return False
    snapshot = f"{local}.{os.getpid()}.snapshot"
    try:
        _snapshot(local, snapshot)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"          # the web process and the crawl may both write back
        shutil.copyfile(snapshot, tmp)
        os.replace(tmp, path)
        return True
    except Exception as exc:                       # the share is the fragile part: say so, do not die
        log(f"[db] could not write the working copy back to {path}: {type(exc).__name__}: {exc}")
        try:
            conn = sqlite3.connect(local)
            log_error(conn, "db sync_back", exc, log)
            conn.close()
        except sqlite3.Error:
            pass
        return False
    finally:
        if os.path.exists(snapshot):
            os.remove(snapshot)


LEFTOVER_RE = re.compile(r"\.\d+\.(tmp|snapshot|backup)$")
LEFTOVER_AGE = 6 * 3600     # seconds: no copy or backup takes that long, so an older one was cut short


def remove_leftovers(store, log=print):
    """Delete what a copy or a backup cut short left behind (a restart in the middle of one: each deploy restarts the
    site): `<store>.<pid>.tmp` beside the store, `<backup>.<pid>.tmp` among the backups. Each can weigh as much as
    the database; nothing else ever removed them. Returns the bytes freed."""
    freed = 0
    now = time.time()
    for folder in {os.path.dirname(os.path.abspath(store)) or ".", backup_dir(store)}:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            try:
                if LEFTOVER_RE.search(name) and now - os.path.getmtime(path) > LEFTOVER_AGE and os.path.isfile(path):
                    size = os.path.getsize(path)
                    os.remove(path)
                    freed += size
                    log(f"[db] removed a leftover of an interrupted copy: {name} ({size // (1024 * 1024)} MB)")
            except OSError:
                continue
    return freed


BACKUP_DAYS = int(os.environ.get("AMIGADEX_BACKUP_DAYS", "14"))
# What a crawl cannot bring back: what visitors and maintainers wrote. Copied every day, it weighs a few hundred KB.
KEEP_TABLES = ("user_prefs", "submissions", "messages", "usage", "feeds", "admin_log", "verdicts", "project_flags",
               "meta", "capacity", "source_pauses", "platform_fixes")
# The whole database (news, projects, pages: all of it could be crawled again, at length) once a week, two kept.
FULL_EVERY_DAYS, FULL_KEEP = 7, 2


def backup_dir(store):
    return f"{store}.backups"


def daily_backup(store, keep=None, log=print, today=None):
    """Backups in `<store>.backups/`, from the working copy (call it right after a sync_back):

    - every day, `<base>-<day>.keep.json.gz`: the tables people wrote (KEEP_TABLES), plus the settings mirror;
      the `keep` most recent days are kept (AMIGADEX_BACKUP_DAYS, 14; 0 turns backups off);
    - once a week, `<base>-<day>.db.gz`: the whole database, compacted (VACUUM INTO) and compressed; the two
      most recent are kept. A daily full copy cost ~150 MB a day for data the crawl can rebuild.

    Returns the path written today, or None when today's backup exists already or backups are off."""
    import gzip
    import json
    keep = BACKUP_DAYS if keep is None else keep
    if keep <= 0:
        return None
    today = today or datetime.now(timezone.utc).date()
    day = today.isoformat()
    folder = backup_dir(store)
    base = os.path.basename(store)
    if base.endswith(".db"):
        base = base[:-3]
    small = os.path.join(folder, f"{base}-{day}.keep.json.gz")
    remove_leftovers(store, log)
    if os.path.exists(small):
        return None
    local = working_copy(store)
    snapshot = f"{local}.{os.getpid()}.backup"
    written = small
    try:
        os.makedirs(folder, exist_ok=True)
        src = sqlite3.connect(local)
        src.row_factory = sqlite3.Row
        try:
            have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            dump = {t: [dict(r) for r in src.execute(f"SELECT * FROM {t}")] for t in KEEP_TABLES if t in have}
            tmp = f"{small}.{os.getpid()}.tmp"
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump({"day": day, "tables": dump}, f, separators=(",", ":"))
            os.replace(tmp, small)
            mirror = prefs_mirror_path(store)
            if os.path.exists(mirror):
                shutil.copyfile(mirror, os.path.join(folder, f"{base}-{day}.user_prefs.json"))
            recent_full = [n for n, _ in list_backups(store)
                           if n[len(base) + 1:len(base) + 11] > (today - timedelta(days=FULL_EVERY_DAYS)).isoformat()]
            if not recent_full:
                if os.path.exists(snapshot):
                    os.remove(snapshot)
                src.execute("VACUUM INTO ?", (snapshot,))       # compact: no free pages, indexes rebuilt
                full = os.path.join(folder, f"{base}-{day}.db.gz")
                tmp = f"{full}.{os.getpid()}.tmp"
                with open(snapshot, "rb") as raw, gzip.open(tmp, "wb", compresslevel=6) as dst:
                    shutil.copyfileobj(raw, dst, 1 << 20)
                os.replace(tmp, full)
                written = full
        finally:
            src.close()
        days = sorted({n[len(base) + 1:len(base) + 11] for n in os.listdir(folder)
                       if n.startswith(base + "-") and n[len(base) + 1:len(base) + 11].count("-") == 2}, reverse=True)
        for old in days[keep:]:                                   # daily files past `keep` days
            for name in os.listdir(folder):
                if name.startswith(f"{base}-{old}.") and not name.endswith(".db.gz"):
                    os.remove(os.path.join(folder, name))
        for name, _ in list_backups(store)[FULL_KEEP:]:          # full copies past the newest two
            os.remove(os.path.join(folder, name))
        log(f"[db] backup written: {written} ({os.path.getsize(written) // 1024} KB)")
        return written
    except Exception as exc:
        log(f"[db] daily backup failed: {type(exc).__name__}: {exc}")
        try:
            conn = sqlite3.connect(local)
            log_error(conn, "db daily_backup", exc, log)
            conn.close()
        except sqlite3.Error:
            pass
        return None
    finally:
        if os.path.exists(snapshot):
            os.remove(snapshot)


def list_backups(store):
    """The backups on disk, newest first: (file name, size in bytes)."""
    folder = backup_dir(store)
    if not os.path.isdir(folder):
        return []
    return [(n, os.path.getsize(os.path.join(folder, n))) for n in sorted(os.listdir(folder), reverse=True)
            if n.endswith(".db.gz")]


def _snapshot(src, dst):
    """A consistent copy of a live SQLite file, on the same local disk, through SQLite's backup API."""
    if os.path.exists(dst):
        os.remove(dst)
    a, b = sqlite3.connect(src), sqlite3.connect(dst)
    try:
        a.backup(b)
        b.execute("PRAGMA journal_mode = delete")      # the copy goes to the share: a plain file, no WAL
    finally:
        b.close()
        a.close()


# ------------------------------------------------------------- user settings
#
# The settings of signed-in visitors ("Your index") must never be lost. The database the site writes to is a local
# working copy, copied back to the store by the crawl and shortly after a write: a restart in between, or a repair
# of a damaged file, would lose recent changes. So every change is also written at once to a small JSON file next to
# the store, and the site restores from it when it starts. Deletions are kept there too, so a deleted account's
# settings do not come back from an older copy of the database.

def prefs_mirror_path(store):
    return f"{store}.user_prefs.json"


def write_prefs_mirror(conn, store, deleted=None, log=print):
    """Rewrite the mirror from the user_prefs table; `deleted` is a login just deleted (kept as a tombstone)."""
    import json
    path = prefs_mirror_path(store)
    try:
        old = json.load(open(path)) if os.path.exists(path) else {}
    except (OSError, ValueError):
        old = {}
    tombstones = old.get("deleted", {}) if isinstance(old.get("deleted"), dict) else {}
    rows = {r["login"]: {"data": r["data"], "updated": r["updated"]}
            for r in conn.execute("SELECT login, data, updated FROM user_prefs")}
    if deleted:
        from datetime import datetime, timezone
        tombstones[deleted] = datetime.now(timezone.utc).isoformat()
    tombstones = {k: v for k, v in tombstones.items() if k not in rows or rows[k]["updated"] < v}
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"prefs": rows, "deleted": tombstones}, f, separators=(",", ":"))
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log(f"[db] could not write the settings mirror {path}: {exc}")
        return False


def restore_prefs_mirror(conn, store, log=print):
    """Bring the user_prefs table up to the mirror: newer settings in, settings deleted since out. Returns changes."""
    import json
    path = prefs_mirror_path(store)
    if not os.path.exists(path):
        return 0
    try:
        mirror = json.load(open(path))
    except (OSError, ValueError) as exc:
        log(f"[db] settings mirror unreadable, left as is: {exc}")
        return 0
    have = {r["login"]: r["updated"] for r in conn.execute("SELECT login, updated FROM user_prefs")}
    changes = 0
    for login, row in (mirror.get("prefs") or {}).items():
        if login not in have or have[login] < row.get("updated", ""):
            conn.execute("""INSERT INTO user_prefs (login, data, updated) VALUES (?, ?, ?)
                            ON CONFLICT(login) DO UPDATE SET data = excluded.data, updated = excluded.updated""",
                         (login, row["data"], row["updated"]))
            changes += 1
    for login, when in (mirror.get("deleted") or {}).items():
        if login in have and have[login] <= when:
            conn.execute("DELETE FROM user_prefs WHERE login = ?", (login,))
            changes += 1
    conn.commit()
    if changes:
        log(f"[db] {changes} user settings restored from {path}")
    return changes
