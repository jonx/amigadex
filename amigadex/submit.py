"""Submissions: anyone can propose a repository, a website or a news feed.

Nothing goes live on submission. The URL is stored with a status, and the
next crawl processes it: a repository is fetched from its forge and must pass
the same relevance filter as the search results; a website becomes a
candidate of the community web crawl, which probes it like any discovered
site; a feed must parse and then becomes a news source stored in the
database, alongside those of config/sources.toml. The submitter sees the
outcome and its reason on the submission page.
"""

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from . import news, outbound, repos, sites
from .db import log_error

MAX_PER_HOUR = 10          # submissions from one address
GIVE_UP_DAYS = 7           # a submission that could not be checked for this long is rejected
FEED_HINT = re.compile(r"(?:\.(?:xml|rss|atom)$|/feeds?(?:/|$)|/rss(?:/|$)|type=(?:rss|atom)|format=feed|backend\.php$)", re.I)
_KEY = secrets.token_bytes(32)   # drawn at each start and never written: a stored hash cannot be turned back
FORGES = {"github.com": "github", "gitlab.com": "gitlab", "codeberg.org": "codeberg"}


class SubmissionError(ValueError):
    pass


def classify(url):
    """Return (kind, canonical url): kind is repo, feed or site."""
    url = sites.canonical(url.strip())
    if not url:
        raise SubmissionError("That is not a web address. It must start with http:// or https://.")
    parts = urlsplit(url)
    host = sites.host_of(url)
    if not outbound.public_host(parts.hostname):
        raise SubmissionError("That address is not on the public internet.")
    segments = [s for s in parts.path.split("/") if s]
    if host in FORGES and len(segments) >= 2:
        owner, name = segments[0], re.sub(r"\.git$", "", segments[1])
        if segments[1] in ("-", "issues", "pulls") or owner in ("orgs", "topics", "search", "explore", "settings"):
            raise SubmissionError("Give the address of a repository, like https://github.com/owner/name.")
        return "repo", f"https://{host}/{owner}/{name}"
    if host in FORGES:
        raise SubmissionError("Give the address of a repository, like https://github.com/owner/name.")
    if FEED_HINT.search(parts.path + ("?" + parts.query if parts.query else "")):
        return "feed", url
    if sites.blocked(host, sites.DEFAULT_BLOCK):
        raise SubmissionError(f"{host} is a platform Amigadex does not index. Submit the project's own site or repository.")
    return "site", url


def ip_hash(addr):
    return hmac.new(_KEY, (addr or "").encode(), hashlib.sha256).hexdigest()[:16]


def known(conn, kind, url, config_feeds=()):
    """What Amigadex already has for this address, as {status, message, link} or None."""
    host = sites.host_of(url)
    if kind == "repo":
        owner, name = [s for s in urlsplit(url).path.split("/") if s][:2]
        row = conn.execute("SELECT id, full_name, forge FROM projects WHERE forge = ? AND LOWER(full_name) = LOWER(?)",
                           (FORGES[host], f"{owner}/{name}")).fetchone()
        if row:
            return {"status": "known", "message": f"Already indexed as {row['full_name']}.", "link": f"/projects/{row['id']}",
                    "pin": ("proj", row["id"])}
    elif kind == "feed":
        names = {f["feed"]: f.get("name") or f["feed"] for f in config_feeds}
        names.update({r["feed"]: r["name"] for r in conn.execute("SELECT feed, name FROM feeds")})
        for candidate in (url, url.replace("https://", "http://"), url.replace("http://", "https://")):
            if candidate in names:
                return {"status": "known", "message": f"This feed is already the news source “{names[candidate]}”.",
                        "link": "/sources", "pin": ("src", names[candidate])}
    else:
        row = conn.execute("SELECT id, status, title, pages, last_error FROM sites WHERE host = ?", (host,)).fetchone()
        if row and row["status"] == "dead" and not row["pages"]:
            # Probed, never read: saying "already in the index" would hide that the crawler was turned away.
            return {"status": "failed", "link": f"/sites/{row['id']}",
                    "message": f"The crawler could not read {host}" + (f": {row['last_error']}" if row["last_error"] else "") + "."}
        if row and row["status"] in ("active", "dead"):
            return {"status": "known", "message": f"{row['title'] or host} is already in the community web index.",
                    "link": f"/sites/{row['id']}", "pin": ("site", row["id"])}
        if row and row["status"] == "candidate":
            return {"status": "known", "message": f"{host} is already queued for the crawl.", "link": "/sites"}
    return None


def add(conn, url, note="", addr="", config_feeds=()):
    """Store a submission. Returns the row (existing or new), or a `known` dict when Amigadex already has it."""
    kind, url = classify(url)
    have = known(conn, kind, url, config_feeds)
    if have and have.get("status") == "failed":
        have = None                          # a site the crawler could not read gets another look
    if have:
        return {"url": url, "kind": kind, **have}
    row = conn.execute("SELECT * FROM submissions WHERE url = ?", (url,)).fetchone()
    if row:
        return row
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    # the address hash only serves the hourly limit: past the hour it is erased, nothing says who submitted what
    conn.execute("UPDATE submissions SET ip_hash = '' WHERE ip_hash != '' AND submitted <= ?", (since,))
    h = ip_hash(addr)
    n = conn.execute("SELECT COUNT(*) FROM submissions WHERE ip_hash = ? AND submitted > ?", (h, since)).fetchone()[0]
    if n >= MAX_PER_HOUR:
        raise SubmissionError("Too many submissions from your address in the last hour. Please come back later.")
    conn.execute("INSERT INTO submissions (url, kind, note, submitted, ip_hash) VALUES (?, ?, ?, ?, ?)",
                 (url, kind, (note or "").strip()[:500], news.now_iso(), h))
    conn.commit()
    return conn.execute("SELECT * FROM submissions WHERE url = ?", (url,)).fetchone()


def recent(conn, limit=30):
    return conn.execute("SELECT * FROM submissions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def feed_sources(conn):
    """News sources added by submission, in the shape of the [[news]] entries of the config."""
    return [dict(r) | {"enabled": bool(r["enabled"])} for r in conn.execute("SELECT * FROM feeds ORDER BY id")]


# --------------------------------------------------------------- processing

def _finish(conn, sid, status, message):
    conn.execute("UPDATE submissions SET status=?, processed=?, message=? WHERE id=?",
                 (status, news.now_iso(), message[:300], sid))
    conn.commit()


def _defer(conn, sub, message):
    """Keep a submission pending after a transient failure, up to GIVE_UP_DAYS."""
    age = datetime.now(timezone.utc) - datetime.fromisoformat(sub["submitted"])
    if age > timedelta(days=GIVE_UP_DAYS):
        _finish(conn, sub["id"], "rejected", f"Could not be checked in {GIVE_UP_DAYS} days. " + message)
    else:
        conn.execute("UPDATE submissions SET message=? WHERE id=?", (message[:300], sub["id"]))
        conn.commit()


def _fetch_repo(url, tokens, sessions, log):
    """Return (row, http status): row is None unless the status is 200."""
    host = sites.host_of(url)
    owner, name = [s for s in urlsplit(url).path.split("/") if s][:2]
    forge = FORGES[host]
    if forge == "github":
        gh = repos.GitHub(tokens.get("github"), sessions.get("github"), log)
        r = gh.s.get(f"{gh.API}/repos/{owner}/{name}", timeout=30)
        if r.status_code != 200:
            return None, r.status_code
        row = gh.normalise(r.json())
        row["readme"] = gh.readme(row["full_name"])
        return row, 200
    if forge == "gitlab":
        gl = repos.GitLab("https://gitlab.com", tokens.get("gitlab"), sessions.get("gitlab"), log)
        r = gl.s.get(f"{gl.base}/api/v4/projects/{quote(f'{owner}/{name}', safe='')}", timeout=30)
        if r.status_code != 200:
            return None, r.status_code
        item = r.json()
        row = gl.normalise(item)
        row["readme"] = gl.readme(item)
        return row, 200
    gt = repos.Gitea("https://codeberg.org", "codeberg", tokens.get("codeberg"), sessions.get("codeberg"), log)
    r = gt.s.get(f"{gt.base}/api/v1/repos/{owner}/{name}", timeout=30)
    if r.status_code != 200:
        return None, r.status_code
    item = r.json()
    row = gt.normalise(item)
    row["readme"] = gt.readme(item)
    return row, 200


def process(conn, tokens=None, log=print, sessions=None, session=None, only=None):
    """Handle every pending submission (or just the one with id `only`). Returns how many were processed."""
    tokens, sessions = tokens or {}, sessions or {}
    session = session or outbound.session()
    session.headers.setdefault("User-Agent", news.USER_AGENT)
    done = 0
    pending = conn.execute("SELECT * FROM submissions WHERE status='pending' AND (? IS NULL OR id = ?) ORDER BY id",
                           (only, only)).fetchall()
    for sub in pending:
        done += 1
        try:
            have = known(conn, sub["kind"], sub["url"])
            if have and sub["kind"] != "site":
                _finish(conn, sub["id"], "accepted", have["message"])
            elif sub["kind"] == "repo":
                row, status = _fetch_repo(sub["url"], tokens, sessions, log)
                if status == 404:
                    _finish(conn, sub["id"], "rejected", "The forge does not know this repository (private, renamed or deleted?).")
                elif row is None:
                    _defer(conn, sub, f"The forge answered HTTP {status}; will try again at the next refresh.")
                elif row["is_fork"]:
                    _finish(conn, sub["id"], "rejected", "This is a fork; Amigadex indexes the original repository.")
                elif not repos.is_relevant(row):
                    _finish(conn, sub["id"], "rejected",
                            "Nothing in the name, description, topics or README says Amiga, AROS or MorphOS. "
                            "Add a line about it to the README and submit again after the next push.")
                else:
                    repos.store(conn, repos.finish(row))
                    conn.execute("DELETE FROM rejected WHERE forge=? AND full_name=?", (row["forge"], row["full_name"]))
                    _finish(conn, sub["id"], "accepted", f"Indexed as {row['full_name']}.")
            elif sub["kind"] == "feed":
                conn.commit()                                  # no lock held while waiting on the network
                r = session.get(sub["url"], timeout=30)
                r.raise_for_status()
                title = news.clean_text(news.feed_title(r.content), 80) or sites.host_of(sub["url"])
                src = {"name": title, "feed": sub["url"], "language": "en"}
                rows = news.parse_feed(r.content, src)
                if not rows:
                    _finish(conn, sub["id"], "rejected", "The address answers, but not with an RSS or Atom feed that has entries.")
                    continue
                conn.execute("INSERT OR IGNORE INTO feeds (name, site, feed, language, added) VALUES (?, ?, ?, ?, ?)",
                             (title, f"https://{sites.host_of(sub['url'])}/", sub["url"], "en", news.now_iso()))
                new = news.store(conn, rows)
                _finish(conn, sub["id"], "accepted", f"Added as news source “{title}”, {len(rows)} entries read, {new} new.")
            else:
                crawler = sites.Crawler(conn, {}, session, log)
                site_id = crawler.add_site(sub["url"], "seed:submitted")
                conn.commit()
                if site_id is None:
                    _finish(conn, sub["id"], "rejected", "This host cannot be crawled.")
                    continue
                site = conn.execute("SELECT status, amiga_score FROM sites WHERE id = ?", (site_id,)).fetchone()
                if site["status"] == "active":
                    _finish(conn, sub["id"], "accepted", "Already in the community web index.")
                elif site["status"] in ("rejected", "dead", "blocked"):
                    why = {"rejected": f"the crawler found too little Amiga content on its home page (score {site['amiga_score']})",
                           "dead": "the site did not answer when the crawler tried",
                           "blocked": "its robots.txt keeps AmigadexBot out"}[site["status"]]
                    # Give a submitted site a second chance: back to the candidate queue.
                    conn.execute("UPDATE sites SET status='candidate', origin='seed:submitted' WHERE id = ?", (site_id,))
                    _finish(conn, sub["id"], "accepted", f"Queued for another look; last time {why}.")
                else:
                    _finish(conn, sub["id"], "accepted", "Queued for the community web crawl, which probes it at its next run.")
        except Exception as exc:
            _defer(conn, sub, f"Could not be checked ({type(exc).__name__}: {exc}); will try again at the next refresh.")
            log_error(conn, f"submission {sub['url']}", exc, log)
        log(f"[submit] {sub['kind']} {sub['url']}: {conn.execute('SELECT message FROM submissions WHERE id=?', (sub['id'],)).fetchone()[0]}")
    return done
