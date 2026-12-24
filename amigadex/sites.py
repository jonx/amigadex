"""The community web index: find Amiga websites by following links, and index their pages.

Unlike a hand-curated directory, nothing here is entered by hand except a few
seeds. Each run:

1. seeds: sites from config, news sources and project homepages become candidates;
2. probe: each candidate's home page is fetched and scored for Amiga content,
   then marked active or rejected;
3. crawl: active sites are crawled politely (robots.txt, a delay per request,
   a page budget per site); their text goes into the full-text index and every
   link to another host is recorded; unknown hosts become new candidates.

So the index grows on its own, the way the community links to itself:
forums lead to members' homepages, homepages lead to their friends' pages.
"""

import re
import time
from html import unescape as html_unescape
from collections import Counter, deque
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from . import BOT_URL, outbound, tagging
from .db import log_error
from .news import now_iso
from .repos import RELEVANT_RE

BOT_NAME = "AmigadexBot"
USER_AGENT = f"{BOT_NAME}/0.1 (+{BOT_URL})"
PAGE_TEXT_CHARS = 20000
MAX_BYTES = 1_000_000

# Never crawled or proposed as community sites: big platforms, covered elsewhere or not ours to index.
DEFAULT_BLOCK = """
google.com youtube.com youtu.be facebook.com fb.com instagram.com twitter.com x.com t.co tiktok.com linkedin.com
reddit.com redd.it discord.com discord.gg patreon.com ko-fi.com paypal.com paypal.me amazon.com amazon.de amazon.co.uk
ebay.com ebay.de ebay.co.uk wikipedia.org wikimedia.org archive.org web.archive.org github.com gitlab.com codeberg.org
sourceforge.net bitbucket.org apple.com microsoft.com mozilla.org w3.org creativecommons.org gnu.org
twitch.tv vimeo.com flickr.com imgur.com pinterest.com tumblr.com medium.com blogger.com wordpress.com wordpress.org
cloudflare.com googleapis.com gstatic.com bit.ly tinyurl.com mastodon.social bsky.app telegram.org whatsapp.com
""".split()

SKIP_EXT = re.compile(
    r"\.(?:lha|lzh|lzx|adf|adz|dms|hdf|zip|rar|7z|gz|tgz|bz2|xz|tar|iso|img|bin|exe|dmg|pdf|ps|"
    r"jpe?g|png|gif|bmp|iff|ilbm|webp|svg|ico|mp[34]|mod|wav|ogg|flac|avi|mov|mkv|webm|css|js|json|xml|rss|atom)$",
    re.I,
)
# Query parameters that only identify a session or a tracker: dropped so one page has one URL.
SESSION_PARAMS = re.compile(r"^(?:sid|phpsessid|s|sessionid|jsessionid|utm_\w+|fbclid|gclid|ref)$", re.I)

# (kind, pattern over the host and sampled URLs, pattern over the sampled text).
# URLs and software names are strong signals; plain words in text are not, so they are used sparingly.
KINDS = [
    ("forum", re.compile(r"forum|viewtopic|viewforum|showthread|forumdisplay|index\.php\?topic=|/threads?/|/boards?/", re.I),
              re.compile(r"powered by (?:phpbb|xenforo|vbulletin|smf|simple machines|mybb)|\bnew posts\b", re.I)),
    ("wiki", re.compile(r"wiki", re.I), re.compile(r"powered by (?:mediawiki|dokuwiki)", re.I)),
    ("shop", re.compile(r"shop|store|/cart|/basket|/checkout|/product", re.I),
             re.compile(r"add to (?:cart|basket)|shopping (?:cart|basket)", re.I)),
    ("archive", re.compile(r"aminet|os4depot|archive|/files/|/downloads?/|/pub/|ftp\.", re.I), None),
    ("news", re.compile(r"news|magazine|podcast", re.I), None),
]


def read_limited(response, limit):
    """At most `limit` bytes of a streamed response's body, then the connection is closed.

    Never let one link to a disk image or an archive without a known extension
    pull hundreds of MB into memory: the body is read in pieces up to the limit.
    """
    raw = getattr(response, "raw", None)
    if raw is None or not hasattr(raw, "read"):
        return response.content[:limit]
    chunks, size = [], 0
    try:
        while size < limit:
            piece = raw.read(min(65536, limit - size), decode_content=True)
            if not piece:
                break
            chunks.append(piece)
            size += len(piece)
    finally:
        response.close()
    return b"".join(chunks)


def decode_html(body, content_type=""):
    """Bytes to text: the header's charset, else a <meta charset>, else UTF-8 with replacement."""
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I) or re.search(rb"charset=[\"']?([\w-]+)", body[:4096], re.I)
    enc = m.group(1) if m else "utf-8"
    enc = enc.decode() if isinstance(enc, bytes) else enc
    try:
        return body.decode(enc, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def too_big(response, limit):
    length = response.headers.get("Content-Length")
    return bool(length and length.isdigit() and int(length) > limit)


def host_of(url):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:                            # "http://[junk" and other hrefs urlsplit refuses
        return ""
    return host[4:] if host.startswith("www.") else host


def blocked(host, block):
    return any(host == b or host.endswith("." + b) for b in block)


def join(base, href):
    """urljoin that gives "" instead of raising on a href the parser refuses (a bad IPv6 literal, say):
    one broken link on one page must not end the whole crawl."""
    try:
        return urljoin(base, href)
    except ValueError:
        return ""


def canonical(url):
    """One URL per page: no fragment, no session or tracking parameters, no default port."""
    try:
        url, _ = urldefrag(url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:                        # "http://[junk": urlsplit raises on a bad IPv6 literal
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not SESSION_PARAMS.match(k)])
    try:
        port = parts.port
    except ValueError:                        # "http:// https://x" and other junk hrefs
        return None
    netloc = parts.hostname.lower() + (f":{port}" if port and port not in (80, 443) else "")
    return urlunsplit((parts.scheme, netloc, parts.path or "/", query, ""))


class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.description, self.lang = "", "", ""
        self.noindex = self.nofollow = False
        self.links, self.text, self._skip, self._in_title = [], [], 0, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "html":
            self.lang = (a.get("lang") or "")[:2].lower()
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            content = a.get("content") or ""
            if name in ("description", "og:description") and not self.description:
                self.description = content.strip()
            elif name in ("robots", BOT_NAME.lower()):
                self.noindex |= "noindex" in content.lower() or "none" in content.lower()
                self.nofollow |= "nofollow" in content.lower() or "none" in content.lower()
        elif tag == "a" and a.get("href") and "nofollow" not in (a.get("rel") or ""):
            self.links.append(a["href"])
        if tag in self.SKIP:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.text.append(data)

    def result(self):
        text = re.sub(r"\s+", " ", " ".join(self.text)).strip()
        if CHALLENGE_RE.search(self.title):
            # A bot check (Anubis, Cloudflare...) answered instead of the site: nothing of it is the site's own.
            return {"title": "", "description": "", "lang": "", "text": "", "links": [], "noindex": True, "nofollow": True}
        return {"title": re.sub(r"\s+", " ", self.title).strip()[:300], "description": self.description[:500],
                "lang": self.lang, "text": text, "links": self.links,
                "noindex": self.noindex, "nofollow": self.nofollow}


def parse_html(html):
    p = PageParser()
    try:
        p.feed(html)
        p.close()
    except Exception:  # broken markup is common on old homepages; keep what was parsed
        pass
    return p.result()


CHALLENGE_TITLES = ("Making sure you're not a bot", "Just a moment...", "Attention Required!", "Checking your browser",
                    "DDoS-Guard", "Access denied")
CHALLENGE_RE = re.compile("|".join(re.escape(t) for t in CHALLENGE_TITLES), re.I)


def amiga_score(title, description, text):
    """Amiga-related terms per 1000 words, title and description counting extra."""
    words = max(len(text.split()), 1)
    hits = len(RELEVANT_RE.findall(text)) + 5 * len(RELEVANT_RE.findall(f"{title} {description}"))
    return round(hits * 1000 / max(words, 200), 2)


def guess_kind(host, origin, pages):
    """`pages` is a list of (url, title, text) samples from the site."""
    urls = host + " " + " ".join(u for u, _, _ in pages)
    text = " ".join(x[:3000] for _, _, x in pages)
    # A kind needs two URLs pointing at it, or its software named in the text.
    for kind, url_rx, text_rx in KINDS:
        if len(url_rx.findall(urls)) >= 2 or url_rx.search(host) or (text_rx and text_rx.search(text)):
            return kind
    if origin == "seed:news":
        return "news"
    if origin == "seed:project":
        return "project"
    return "personal" if len(pages) < 60 else "other"


# ------------------------------------------------------------------ crawler

class Crawler:
    def __init__(self, conn, config, session=None, log=print, sleep=time.sleep, clock=time.monotonic, checkpoint=None):
        self.conn, self.cfg, self.log, self.sleep, self.clock = conn, config, log, sleep, clock
        self.checkpoint = checkpoint or (lambda: None)     # called after each site: a long crawl saves its progress
        self.s = session or outbound.session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.block = set(DEFAULT_BLOCK) | set(config.get("block", []))
        self.delay = float(config.get("delay", 1.0))
        self.robots, self.last_hit = {}, {}

    # ---- politeness

    def _robots(self, url):
        parts = urlsplit(url)
        key = f"{parts.scheme}://{parts.netloc}"
        if key not in self.robots:
            rp = RobotFileParser()
            try:
                r = self.get(key + "/robots.txt", timeout=15)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except Exception:
                rp.parse([])
            self.robots[key] = rp
        return self.robots[key]

    def get(self, url, **kw):
        """Every request of the crawl goes through here: what was written before is committed first, so the
        database is never locked while the crawler waits on the network (the site writes to it too)."""
        if self.conn.in_transaction:
            self.conn.commit()
        return self.s.get(url, **kw)

    def allowed(self, url):
        return self._robots(url).can_fetch(BOT_NAME, url)

    # ---- sitemaps

    SITEMAP_MAX = 5           # sitemap files read per site (an index can list hundreds)

    def sitemap_urls(self, site, limit):
        """Page URLs a site lists in its sitemaps (robots.txt `Sitemap:` lines, else /sitemap.xml), newest first
        when the sitemap gives dates. Large forums list every thread there: far better than following links."""
        home = canonical(site["home"])
        rp = self._robots(home)
        starts = list(rp.site_maps() or []) or [urljoin(home, "/sitemap.xml")]
        found, todo, read = [], deque(starts), 0
        while todo and read < self.SITEMAP_MAX and len(found) < limit * 3:
            url = todo.popleft()
            read += 1
            try:
                r = self.get(url, timeout=20, stream=True)
                if r.status_code != 200 or too_big(r, MAX_BYTES * 16):
                    r.close()
                    continue
                body = read_limited(r, MAX_BYTES * 4)
                if url.endswith(".gz") or body[:2] == b"\x1f\x8b":
                    import gzip
                    import io
                    # read up to a limit: a few KB can unpack to gigabytes
                    body = gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_BYTES * 16)
                text = body.decode("utf-8", errors="replace")
            except Exception:
                continue
            is_index = "<sitemapindex" in text[:2000]
            for m in re.finditer(r"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", text, re.S):
                loc = re.search(r"<loc>\s*(.*?)\s*</loc>", m.group(1), re.S)
                if not loc:
                    continue
                link = canonical(html_unescape(loc.group(1)))
                if not link or host_of(link) != site["host"]:
                    continue
                if is_index:
                    todo.append(link)
                else:
                    mod = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", m.group(1))
                    found.append((mod.group(1) if mod else "", link))
        found.sort(key=lambda x: x[0], reverse=True)
        return [link for _, link in found if not SKIP_EXT.search(urlsplit(link).path)][:limit]

    def fetch(self, url):
        """GET one HTML page, honouring robots.txt and the per-host delay. None if not usable."""
        if not self.allowed(url):
            return None
        host = host_of(url)
        delay = max(self.delay, min(float(self._robots(url).crawl_delay(BOT_NAME) or 0), 10.0))
        wait = self.last_hit.get(host, -1e9) + delay - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.last_hit[host] = self.clock()
        r = self.get(url, timeout=20, stream=True)
        ctype = r.headers.get("Content-Type", "text/html")
        if r.status_code != 200 or "html" not in ctype.lower() or too_big(r, MAX_BYTES * 4):
            r.close()
            return None
        body = decode_html(read_limited(r, MAX_BYTES), ctype)
        final = canonical(getattr(r, "url", None) or url) or url
        return final, body, r.headers.get("Last-Modified")

    # ---- site table

    def add_site(self, url, origin, discovered_by=None, status="candidate"):
        url = canonical(url)
        if not url:
            return None
        host = host_of(url)
        if not host or blocked(host, self.block):
            return None
        row = self.conn.execute("SELECT id, status FROM sites WHERE host = ?", (host,)).fetchone()
        if row:
            # A seed from config can revive a site that link discovery rejected.
            if status == "active" and row["status"] in ("candidate", "rejected"):
                self.conn.execute("UPDATE sites SET status='active', origin=? WHERE id=?", (origin, row["id"]))
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO sites (host, home, status, origin, discovered_by, first_seen) VALUES (?, ?, ?, ?, ?, ?)",
            (host, url, status, origin, discovered_by, now_iso()))
        return cur.lastrowid

    def seed(self, seeds, news_sources):
        for s in seeds:
            if s.get("enabled", True):
                self.add_site(s["url"], "seed:config", status="active")
        for n in news_sources:
            if n.get("site"):
                self.add_site(n["site"], "seed:news", status="active")
        for r in self.conn.execute("SELECT homepage FROM projects WHERE homepage != ''"):
            self.add_site(r["homepage"], "seed:project")
        self.conn.commit()

    def seed_overrides(self, seeds):
        return {host_of(s["url"]): s for s in seeds}

    # ---- probe candidates

    def probe(self, limit):
        min_score = float(self.cfg.get("min_score", 3.0))
        rows = self.conn.execute(
            # Sites people submitted go first; link discovery can produce hundreds of candidates per run.
            """SELECT id, host, home, origin FROM sites WHERE status='candidate'
               ORDER BY origin = 'seed:submitted' DESC, id LIMIT ?""", (limit,)).fetchall()
        for site in rows:
            if not self.allowed(site["home"]):
                self.conn.execute("UPDATE sites SET status='blocked', last_crawled=? WHERE id=?", (now_iso(), site["id"]))
                continue
            try:
                got = self.fetch(site["home"])
            except Exception as exc:
                got, err = None, f"{type(exc).__name__}: {exc}"
            else:
                err = "" if got else "no HTML page (or blocked by robots.txt)"
            if not got:
                self.conn.execute("UPDATE sites SET status='dead', last_crawled=?, last_error=? WHERE id=?",
                                  (now_iso(), err[:300], site["id"]))
                continue
            page = parse_html(got[1])
            score = amiga_score(page["title"], page["description"], page["text"])
            # Project homepages are Amiga-related by construction; be lenient with them.
            ok = score >= (min_score / 3 if site["origin"] == "seed:project" else min_score)
            self.conn.execute(
                # last_crawled stays empty for accepted sites so the full crawl picks them up right away.
                """UPDATE sites SET status=?, title=?, description=?, language=?, amiga_score=?,
                   last_crawled=?, last_ok=?, last_error='' WHERE id=?""",
                ("active" if ok else "rejected", page["title"], page["description"], page["lang"], score,
                 None if ok else now_iso(), now_iso(), site["id"]))
            self.log(f"[sites] probe {site['host']}: score {score} -> {'active' if ok else 'rejected'}")
        self.conn.commit()

    # ---- crawl active sites

    def crawl_site(self, site, max_pages):
        start = canonical(site["home"])
        if not self.allowed(start):
            # The owner opted out: forget what was indexed before.
            self.conn.execute("DELETE FROM pages WHERE site_id = ?", (site["id"],))
            self.conn.execute("UPDATE sites SET status='blocked', pages=0, last_crawled=? WHERE id=?",
                              (now_iso(), site["id"]))
            self.conn.commit()
            return 0
        queue, seen, samples = deque([start]), {start}, []
        for link in self.sitemap_urls(site, max_pages):
            if link not in seen:
                seen.add(link)
                queue.append(link)
        out_hosts, stored, first_ok = Counter(), 0, None
        while queue and len(samples) < max_pages:
            url = queue.popleft()
            if not self.allowed(url):
                self.conn.execute("DELETE FROM pages WHERE url = ?", (url,))
                continue
            try:
                got = self.fetch(url)
            except Exception as exc:
                if url == start:
                    self.conn.execute("UPDATE sites SET last_error=?, last_crawled=? WHERE id=?",
                                      (f"{type(exc).__name__}: {exc}"[:300], now_iso(), site["id"]))
                    return 0
                continue
            if not got:
                continue
            final, body, modified = got
            first_ok = first_ok or now_iso()
            page = parse_html(body)
            samples.append((final, page["title"], page["text"]))
            if page["noindex"]:
                self.conn.execute("DELETE FROM pages WHERE url = ?", (final,))
            elif page["text"]:
                text = page["text"][:PAGE_TEXT_CHARS]
                self.conn.execute(
                    """INSERT INTO pages (site_id, url, title, text, platforms, fetched, modified)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(url) DO UPDATE SET title=excluded.title, text=excluded.text,
                         platforms=excluded.platforms, fetched=excluded.fetched, modified=excluded.modified""",
                    (site["id"], final, page["title"] or final, text,
                     " ".join(tagging.platforms(page["title"], text[:5000])), now_iso(), modified))
                stored += 1
            if page["nofollow"]:
                continue
            for href in page["links"]:
                link = canonical(join(final, href))
                if not link or SKIP_EXT.search(urlsplit(link).path):
                    continue
                h = host_of(link)
                if h == site["host"]:
                    if link not in seen:
                        seen.add(link)
                        queue.append(link)
                elif h and not blocked(h, self.block):
                    out_hosts[f"{urlsplit(link).scheme}://{urlsplit(link).netloc}/"] += 1
        self._record_links(site["id"], out_hosts)
        self._summarise(site, samples, first_ok)
        self.conn.commit()
        return stored

    def _record_links(self, site_id, out_hosts):
        self.conn.execute("DELETE FROM site_links WHERE src = ?", (site_id,))
        for home, n in out_hosts.items():
            dst = self.add_site(home, "link", discovered_by=site_id)
            if dst and dst != site_id:
                self.conn.execute(
                    "INSERT INTO site_links (src, dst, count) VALUES (?, ?, ?) "
                    "ON CONFLICT(src, dst) DO UPDATE SET count = excluded.count", (site_id, dst, n))

    def _summarise(self, site, samples, first_ok):
        if not samples:
            self.conn.execute("UPDATE sites SET last_crawled=?, last_error=? WHERE id=?",
                              (now_iso(), "no crawlable page", site["id"]))
            return
        text = " ".join(t for _, _, t in samples)
        home_title = samples[0][1]
        platforms = Counter(p for _, t, x in samples for p in tagging.platforms(t, x[:5000]))
        top = [p for p, n in platforms.most_common() if n >= max(1, len(samples) // 10)][:4]
        pages = self.conn.execute("SELECT COUNT(*) FROM pages WHERE site_id=?", (site["id"],)).fetchone()[0]
        kind = site["kind"] or guess_kind(site["host"], site["origin"], samples)
        self.conn.execute(
            """UPDATE sites SET title=COALESCE(NULLIF(?, ''), title), kind=?, platforms=?, pages=?, amiga_score=?,
               last_crawled=?, last_ok=COALESCE(?, last_ok), last_error='' WHERE id=?""",
            (home_title, kind, " ".join(sorted(top)), pages, amiga_score(home_title, "", text),
             now_iso(), first_ok, site["id"]))

    def crawl(self, seeds, news_sources):
        self.seed(seeds, news_sources)
        overrides = self.seed_overrides(seeds)
        # A time budget per run: the phase must end so that the run reaches the overlaps and the next
        # crawl starts on time. Sites left over are simply the first ones due next time.
        deadline = self.clock() + 60 * float(self.cfg.get("minutes_per_run", 45))
        for rnd in range(int(self.cfg.get("discovery_rounds", 2))):
            self.probe(int(self.cfg.get("probe_per_run", 200)))
            due = self.conn.execute(
                """SELECT * FROM sites WHERE status='active' AND (last_crawled IS NULL OR
                   julianday('now') - julianday(last_crawled) >= ?) ORDER BY last_crawled
                   LIMIT ?""",
                (float(self.cfg.get("recrawl_days", 7)), int(self.cfg.get("sites_per_run", 100)))).fetchall()
            if not due:
                break
            for site in due:
                if self.clock() > deadline:
                    self.log("[sites] time budget spent, the rest waits for the next run")
                    break
                o = overrides.get(site["host"], {})
                if o.get("kind") and not site["kind"]:
                    self.conn.execute("UPDATE sites SET kind=? WHERE id=?", (o["kind"], site["id"]))
                    site = {**dict(site), "kind": o["kind"]}
                n = self.crawl_site(site, int(o.get("max_pages", self.cfg.get("max_pages", 40))))
                self.log(f"[sites] crawled {site['host']}: {n} pages")
                self.checkpoint()
        self._mark_dead()
        self.conn.commit()

    def _mark_dead(self):
        """Sites that have not answered for 90 days are shown as gone, not deleted: their history matters."""
        self.conn.execute(
            """UPDATE sites SET status='dead' WHERE status='active' AND last_ok IS NOT NULL
               AND julianday('now') - julianday(last_ok) > 90""")


def forget_challenges(conn):
    """Titles and pages recorded from a bot check's page before such pages were recognised."""
    for (pattern,) in ((p,) for p in CHALLENGE_TITLES):
        conn.execute("UPDATE sites SET title = '', description = '' WHERE title LIKE ?", (f"%{pattern}%",))
        conn.execute("DELETE FROM pages WHERE title LIKE ?", (f"%{pattern}%",))
    conn.commit()


def crawl(conn, config, news_sources, session=None, log=print, sleep=time.sleep, checkpoint=None):
    started = now_iso()
    forget_challenges(conn)
    try:
        Crawler(conn, config, session, log, sleep, checkpoint=checkpoint).crawl(config.get("seed", []), news_sources)
        ok, msg = True, "ok"
    except Exception as exc:
        ok, msg = False, f"{type(exc).__name__}: {exc}"
        log_error(conn, "sites community web", exc, log)
    counts = conn.execute(
        "SELECT (SELECT COUNT(*) FROM sites WHERE status='active'), (SELECT COUNT(*) FROM pages)").fetchone()
    conn.execute(
        "INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES ('sites', 'community web', ?, ?, ?, ?)",
        (started, ok, counts[1], f"{msg}; {counts[0]} active sites, {counts[1]} pages"[:500]))
    conn.commit()
    log(f"[sites] {msg}: {counts[0]} active sites, {counts[1]} pages")
