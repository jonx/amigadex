"""Collect Amiga news from RSS/Atom feeds listed in config/sources.toml."""

import html
import re
from datetime import datetime, timezone

import feedparser
import requests

from . import tagging
from .db import log_error

USER_AGENT = "AmigadexBot/0.1 (+https://amigadex.com/bot)"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def clean_text(value, limit=1000):
    text = html.unescape(_TAG_RE.sub(" ", value or ""))
    text = _WS_RE.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _entry_date(entry):
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc).isoformat()
    return None


def feed_title(content):
    return (feedparser.parse(content).feed or {}).get("title", "") or ""


def parse_feed(content, source):
    """Parse feed bytes into news rows. `source` is one [[news]] entry from the config."""
    feed = feedparser.parse(content)
    rows = []
    for entry in feed.entries:
        url = entry.get("link") or entry.get("id")
        title = clean_text(entry.get("title"), 300)
        if not url or not title:
            continue
        summary = clean_text(entry.get("summary") or entry.get("description"))
        tags = set(tagging.platforms(title, summary))
        tags.update(source.get("platforms", []))
        rows.append({
            "url": url.strip(),
            "title": title,
            "summary": summary,
            "source": source["name"],
            "language": source.get("language", "en"),
            "published": _entry_date(entry),
            "platforms": " ".join(sorted(tags)),
        })
    return rows


def store(conn, rows):
    """Upsert news rows keyed by URL. Returns how many were new."""
    fetched = now_iso()
    new = 0
    for r in rows:
        new += conn.execute("SELECT 1 FROM news WHERE url = ?", (r["url"],)).fetchone() is None
        conn.execute(
            """INSERT INTO news (url, title, summary, source, language, published, fetched, platforms)
               VALUES (:url, :title, :summary, :source, :language, :published, :fetched, :platforms)
               ON CONFLICT(url) DO UPDATE SET
                 title=excluded.title, summary=excluded.summary, platforms=excluded.platforms,
                 published=COALESCE(news.published, excluded.published)""",
            {**r, "fetched": fetched},
        )
    conn.commit()
    return new


def crawl(conn, sources, session=None, log=print):
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)
    total = 0
    for src in sources:
        if not src.get("enabled", True):
            continue
        started = now_iso()
        try:
            resp = session.get(src["feed"], timeout=30)
            resp.raise_for_status()
            rows = parse_feed(resp.content, src)
            new = store(conn, rows)
            total += new
            msg = f"{len(rows)} items, {new} new"
            ok = True
        except Exception as exc:  # one broken site must not stop the crawl
            msg, ok, new = f"{type(exc).__name__}: {exc}", False, 0
            log_error(conn, f"news {src['name']}", exc, log)
        conn.execute(
            "INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES ('news', ?, ?, ?, ?, ?)",
            (src["name"], started, ok, new, msg[:500]),
        )
        conn.commit()
        log(f"[news] {src['name']}: {msg}")
    return total
