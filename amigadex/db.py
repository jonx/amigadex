"""SQLite storage. One file, FTS5 for search, no server to run."""

import os
import sqlite3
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
    platforms   TEXT NOT NULL DEFAULT ''   -- space-separated tags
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
"""


def connect(path, journal_mode=None):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    mode = (journal_mode or JOURNAL_MODE)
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
