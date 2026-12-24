"""Collect Amiga news from RSS/Atom feeds listed in config/sources.toml."""

import html
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import feedparser

from . import BOT_URL, db, outbound, tagging
from .db import log_error

USER_AGENT = f"AmigadexBot/0.1 (+{BOT_URL})"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_BOARD_PREFIX = re.compile(r"^[^•]{1,40} • ")                    # phpBB feeds: "Board name • Title"
_EMPTY_SUMMARY = re.compile(r"^(?:new|update[d]?|re-?release[d]?)\s*:\s*(?:done )?by \S+\s*$", re.I)   # "new: done by Vesuri"
MIN_SUMMARY = 25
DISCUSSION_EXCERPT = 160            # enough to see what a thread is about, not enough to replace reading it there
_RE_PREFIX = re.compile(r"^(?:re|aw|odp|sv|antw)\s*:\s*", re.I)
_POST_MARKERS = re.compile(r"(?:[?&](?:p|pid|post|postid|post_id|highlight|view|sid|s|goto|viewmode|order|start)=[^&#]*)|#.*$", re.I)
_ARCH_SUFFIX = re.compile(r"^(.*) \((x86_64|aarch64|i386|i686|ppc|m68k|armhf|arm|x86)\)$")
_ARCH_PARAM = re.compile(r"[&?]arch=[^&#]*")
_SMF_TOPIC = re.compile(r"([?&;]topic=\d+)\.(?:msg)?\d+")
_BY_AUTHOR = re.compile(r"\s*\[by [^\]]{1,40}\]\s*$", re.I)    # XOOPS newbb feeds: "Re: Title [by someone]"
_THREAD_ID = re.compile(r"[?&](?:t|tid|topic|topic_id|thread|thread_id|threadid|showtopic|f)=\d+", re.I)


def thread_url(url):
    """One URL per thread: the post number, the anchor, the page and the session go, the topic id stays.

    A feed whose links carry only a post number (no topic id) keeps them,
    minus the anchor: collapsing those would merge every thread into one.
    """
    url = _SMF_TOPIC.sub(r"\1", url)                     # SMF: "topic=77751.msg866362" is a post of topic 77751
    stripped = _POST_MARKERS.sub("", url).rstrip("?&")
    if _THREAD_ID.search(stripped) or "?" not in url:
        # "?" was in the url and the params that survive identify the thread; or a clean path-style URL
        fixed = re.sub(r"([?&])&+", r"\1", stripped).replace("?&", "?")
        return fixed
    return url.split("#")[0]


_EAB_QUOTE = re.compile(r"---Quote(?:\s*\([^)]*\))?---.*?(?:---End Quote---|$)", re.S | re.I)
_SMF_QUOTE = re.compile(r"^Quote from:.{0,80}? on \w+ \d{1,2}, \d{4}, \d{1,2}:\d{2}(?::\d{2})?\s*[AP]M\s*", re.I)
_XOOPS_QUOTE = re.compile(r"Quote:\s*\S{1,30}\s+wrote:\s*", re.I)  # newbb: "Quote: trixie wrote:"
_CUT_TAG = re.compile(r"<[a-zA-Z][^>]*$")                       # a tag cut in half by the feed's own truncation
_BOARD_TITLE = re.compile(r"^([^:]{1,40})::\s*(.*)$", re.S)        # XOOPS newbb: "Board::Title text of the post"


def forum_excerpt(summary, title="", limit=DISCUSSION_EXCERPT):
    """A few words of a forum post, as the thread line shows them: "in Board · what the post says".
    Quotes of earlier posts go (they are someone else's words), and so do escaped tags and the repeated title."""
    text = clean_text(_TAG_RE.sub(" ", html.unescape(summary or "")), 2000)
    board = ""
    m = _BOARD_TITLE.match(text)
    if m:
        board, text = m.group(1).strip(), m.group(2).strip()
        if title and text.lower().startswith(thread_title(title).lower()):
            text = text[len(thread_title(title)):].strip()
    elif text.startswith("in ") and " · " not in text and len(text) < 60:
        return text                                           # a scraper's "in Board" alone
    text = _SMF_QUOTE.sub("", _EAB_QUOTE.sub(" ", text))
    text = _XOOPS_QUOTE.sub(" ", _CUT_TAG.sub("", text)).strip()
    text = clean_text(text, limit) if text else ""
    return " · ".join(x for x in (f"in {board}" if board else "", text) if x)


def thread_title(title):
    """The thread's own title: no "Re:", no "[by author]" suffix of the post that bumped it."""
    return _RE_PREFIX.sub("", _BY_AUTHOR.sub("", title)).strip()


def thread_key(url, title):
    """What identifies a thread in a feed: its URL when the URL names the thread, its title when the URL
    only names a post (XOOPS newbb links carry only post_id: two replies, two URLs, one thread)."""
    return url if _THREAD_ID.search(url) or "?" not in url else "title:" + thread_title(title).lower()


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


_IMG_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""", re.I)
# WordPress adds "The post <title> appeared first on <blog>." to every summary: it says nothing
_APPEARED_FIRST = re.compile(r"\s*(The post|L['’]article|Der Beitrag) .{1,400}? (appeared first on|est apparu en premier sur|erschien zuerst auf) [^.]{1,100}\s*\.?\s*$")
_BLOGGER_THUMB = re.compile(r"/s72(-[\w-]*)?/(?=[^/]+$)")
_NOT_A_PICTURE = re.compile(r"feedburner|feeds\.wordpress|pixel|gravatar|emoji|smilies|/icons?/|1x1|spacer|\.gif$", re.I)


def entry_image(entry, base=""):
    """The picture a blog reader would show for an entry: its media thumbnail or content, an image enclosure, or the
    first picture of its text. Only http(s) addresses; tracking pixels, smileys and avatars are skipped."""
    found = [m.get("url") for m in entry.get("media_thumbnail") or []]
    found += [m.get("url") for m in entry.get("media_content") or []
              if (m.get("medium") == "image" or (m.get("type") or "").startswith("image/") or
                  re.search(r"\.(jpe?g|png|webp)(\?|$)", m.get("url") or "", re.I))]
    found += [e.get("href") for e in entry.get("enclosures") or [] if (e.get("type") or "").startswith("image/")]
    for text in [c.get("value", "") for c in entry.get("content") or []] + [entry.get("summary") or ""]:
        found += _IMG_RE.findall(text)
    for url in found:
        url = urljoin(base, html.unescape((url or "").strip()))
        if url.startswith(("http://", "https://")) and len(url) < 1000 and not _NOT_A_PICTURE.search(url):
            return _BLOGGER_THUMB.sub("/s640/", url)       # Blogger feeds give a 72-pixel thumbnail
    return ""


_OG_IMAGE_RE = re.compile(r"""<meta\b[^>]*?(?:property|name)\s*=\s*["'](?:og:image|twitter:image)["'][^>]*>""", re.I)
_CONTENT_RE = re.compile(r"""\bcontent\s*=\s*["']([^"']+)["']""", re.I)
PAGE_IMAGES_PER_RUN = 10      # posts whose page is read for a picture, per blog and per crawl


def page_image(page, base):
    """The picture a page offers to link previews (og:image, twitter:image), or ""."""
    for tag in _OG_IMAGE_RE.findall(page[:300_000]):
        m = _CONTENT_RE.search(tag)
        url = urljoin(base, html.unescape(m.group(1).strip())) if m else ""
        if url.startswith(("http://", "https://")) and not _NOT_A_PICTURE.search(url):
            return url
    return ""


def _page_images(conn, session, rows, sleep):
    """A blog feed without pictures: read the page of each new post once, for the picture it shows in link previews."""
    missing = [r for r in rows if not r.get("image")
               and conn.execute("SELECT 1 FROM news WHERE url = ?", (r["url"],)).fetchone() is None]
    for r in missing[:PAGE_IMAGES_PER_RUN]:
        try:
            resp = session.get(r["url"], timeout=20)
            if resp.status_code == 200:
                r["image"] = page_image(resp.text, r["url"])
        except Exception:                           # no picture is fine: the page shows the blog's initial
            pass
        sleep(1)


_META_DESC_RE = re.compile(r"""<meta\b[^>]*?(?:property|name)\s*=\s*["'](?:og:description|description)["'][^>]*>""", re.I)
PAGE_SUMMARIES_PER_RUN = 10   # articles whose page is read for a snippet, per source and per crawl
SUMMARY_FROM_PAGE = 400       # how much of the article is kept: a snippet, the article stays on its site


def page_summary(page, source):
    """The first lines of an article, from its page: the part `summary_pattern` (config) names, else the
    description the page gives link previews."""
    text = ""
    if source.get("summary_pattern"):
        m = re.search(source["summary_pattern"], page, re.S | re.I)
        text = m.group(1) if m else ""
    if not text:
        tag = next(iter(_META_DESC_RE.findall(page[:300_000])), "")
        m = _CONTENT_RE.search(tag)
        text = m.group(1) if m else ""
    text = _APPEARED_FIRST.sub("", clean_text(text, SUMMARY_FROM_PAGE))
    text = re.sub(r"\(\s+", "(", re.sub(r"\s+([).,;:])", r"\1", text))      # what the removed links left
    text = re.sub(r"\s*\(\w{1,4}\)\s*$", "", text)                          # the editor's initials: "(dr)"
    return text if len(text) >= MIN_SUMMARY else ""


def _page_summaries(conn, session, rows, src, sleep):
    """A feed that gives titles only (amiga-news.de): read the page of each new article once, for a snippet.
    The first time, also the articles already indexed without one (once: a flag in meta remembers it)."""
    known = {r["url"] for r in rows if conn.execute("SELECT 1 FROM news WHERE url = ?", (r["url"],)).fetchone()}
    todo = [r for r in rows if not r.get("summary") and r["url"] not in known]
    backfill_key = f"backfill:{src['name']}"
    if db.get_meta(conn, backfill_key) is None:
        todo += [{"url": u} for (u,) in conn.execute(
            "SELECT url FROM news WHERE source = ? AND summary = '' ORDER BY COALESCE(published, fetched) DESC LIMIT 30",
            (src["name"],))]
        db.set_meta(conn, backfill_key, now_iso())
        conn.commit()                                   # nothing held open across the reads below
    late = {}
    for r in todo[:PAGE_SUMMARIES_PER_RUN + 30]:
        try:
            resp = session.get(r["url"], timeout=20)
            if resp.status_code == 200:
                text = page_summary(resp.content.decode(resp.encoding or "utf-8", "replace")
                                    if hasattr(resp, "encoding") else resp.text, src)
                if text:
                    if "title" in r:
                        r["summary"] = text
                    else:
                        late[r["url"]] = text
        except Exception:                               # no snippet is fine: the title still links to the article
            pass
        sleep(1)
    for url, text in late.items():                      # the articles indexed before, and given a snippet now
        conn.execute("UPDATE news SET summary = ? WHERE url = ? AND summary = ''", (text, url))
    conn.commit()


def parse_feed(content, source):
    """Parse feed bytes into news rows. `source` is one [[news]] entry from the config.

    A source with `scraper` names a page scraper (scrape.py) instead of a feed.
    """
    if source.get("scraper"):
        from . import scrape
        rows = scrape.scrape(source["scraper"], content, source)
        if source.get("kind") == "discussions":
            seen, out = set(), []
            for r in rows:
                r["url"], r["title"] = thread_url(r["url"]), thread_title(r["title"])
                if thread_key(r["url"], r["title"]) not in seen:
                    seen.add(thread_key(r["url"], r["title"]))
                    out.append(r)
            return out
        return rows
    feed = feedparser.parse(content)
    rows = []
    for entry in feed.entries:
        url = entry.get("link") or entry.get("id")
        title = _BOARD_PREFIX.sub("", clean_text(entry.get("title"), 300))
        if not url or not title:
            continue
        summary = _APPEARED_FIRST.sub("", clean_text(entry.get("summary") or entry.get("description")))
        if len(summary) < MIN_SUMMARY or _EMPTY_SUMMARY.match(summary) or summary.lower() == title.lower():
            summary = ""                                  # says nothing the title does not
        if source.get("kind") == "discussions":
            # A forum feed gives one entry per post; Amigadex keeps one line per thread, with the latest post's
            # time, and only a short excerpt: the conversation is on the forum, and that is where readers go.
            url, title = thread_url(url.strip()), thread_title(title)
            summary = forum_excerpt(entry.get("summary") or entry.get("description") or summary, title)
            board = next((t.get("term") for t in entry.get("tags") or [] if t.get("term")), "")
            if board and not summary.startswith("in "):
                summary = " · ".join(x for x in (f"in {clean_text(board, 60)}", summary) if x)
            if any(thread_key(r["url"], r["title"]) == thread_key(url, title) for r in rows):
                continue                                  # feeds list the newest post first: that one is kept
        if source.get("merge_arch"):
            # one entry per architecture ("pkg 1.8.0 (x86_64)", "pkg 1.8.0 (aarch64)"): one line per version
            m = _ARCH_SUFFIX.match(title)
            if m:
                url = _ARCH_PARAM.sub("", url).rstrip("?&")
                twin = next((r for r in rows if r["url"] == url.strip()), None)
                if twin is not None:
                    twin["title"] = twin["title"][:-1] + f", {m.group(2)})"
                    continue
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
            "kind": source.get("kind", ""),
            "weight": float(source.get("weight", 1)),
            "image": entry_image(entry, url.strip()) if source.get("kind") not in ("discussions", "releases") else "",
        })
    return rows


def store(conn, rows):
    """Upsert news rows keyed by URL. Returns how many were new."""
    fetched = now_iso()
    new = 0
    for r in rows:
        if not r["url"].lower().startswith(("http://", "https://")):
            continue                                          # a feed's "javascript:" link would run on our pages
        if r.get("kind") == "discussions" and thread_key(r["url"], r["title"]).startswith("title:"):
            # A thread known only by its title: the line of an older post of the same thread gives way to this one,
            # which links to the newest reply. Older lines of this thread may still carry "[by author]" in the title.
            key = thread_key(r["url"], r["title"])
            older = [o for o in conn.execute(
                "SELECT id, url, title, published FROM news WHERE source = ? AND kind = 'discussions' AND url != ?",
                (r["source"], r["url"])) if thread_key(o["url"], o["title"]) == key]
            if older:
                last = max((o["published"] or "") for o in older)
                if (r.get("published") or "") < last:
                    continue                                  # an older post than the one already shown
                conn.executemany("DELETE FROM news WHERE id = ?", [(o["id"],) for o in older])
                new += (r.get("published") or "") > last      # a new reply: new again, as for any thread
                conn.execute(
                    """INSERT INTO news (url, title, summary, source, language, published, fetched, platforms, kind, weight)
                       VALUES (:url, :title, :summary, :source, :language, :published, :fetched, :platforms, :kind, :weight)
                       ON CONFLICT(url) DO NOTHING""",
                    {"weight": 1.0, **r, "fetched": fetched})
                continue
        existing = conn.execute("SELECT published FROM news WHERE url = ?", (r["url"],)).fetchone()
        # A thread with a new reply counts as new again: it is what a reader of forums wants to see.
        new += existing is None or (r.get("kind") == "discussions" and (r.get("published") or "") > (existing[0] or ""))
        conn.execute(
            """INSERT INTO news (url, title, summary, source, language, published, fetched, platforms, kind, weight, image)
               VALUES (:url, :title, :summary, :source, :language, :published, :fetched, :platforms, :kind, :weight, :image)
               ON CONFLICT(url) DO UPDATE SET
                 title=excluded.title, summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE news.summary END,
                 platforms=excluded.platforms, kind=excluded.kind, weight=excluded.weight, image=CASE WHEN excluded.image != '' THEN excluded.image ELSE news.image END,
                 published=CASE WHEN excluded.kind = 'discussions' THEN MAX(COALESCE(news.published, ''), COALESCE(excluded.published, ''))
                                ELSE COALESCE(news.published, excluded.published) END""",
            {"kind": "", "weight": 1.0, "image": "", **r, "fetched": fetched},
        )
    conn.commit()
    return new


TIDY_VERSION = "2"


def tidy_discussions(conn):
    """Once per TIDY_VERSION: forum lines stored before titles were cleaned ("Re: Title [by someone]", one line per
    reply) get the thread's own title, and the lines of one thread known only by its title become one, the newest."""
    if db.get_meta(conn, "discussions_tidy") == TIDY_VERSION:
        return 0
    rows = conn.execute("SELECT id, url, title, summary, source, published FROM news WHERE kind = 'discussions'").fetchall()
    keep, gone, changes = {}, [], []
    for r in sorted(rows, key=lambda r: r["published"] or "", reverse=True):
        title, url = thread_title(r["title"]), thread_url(r["url"])
        key = (r["source"], thread_key(url, title))
        if key in keep:
            gone.append(r["id"])
            continue
        keep[key] = r["id"]
        summary = forum_excerpt(r["summary"], title)
        if (title, url, summary) != (r["title"], r["url"], r["summary"]):
            changes.append((title, url, summary, r["id"]))
    conn.executemany("DELETE FROM news WHERE id = ?", [(i,) for i in gone])
    for title, url, summary, nid in changes:
        taken = conn.execute("SELECT id FROM news WHERE url = ? AND id != ?", (url, nid)).fetchone()
        conn.execute("UPDATE news SET title = ?, summary = ?, url = ? WHERE id = ?",
                     (title, summary, url if taken is None else conn.execute("SELECT url FROM news WHERE id = ?", (nid,)).fetchone()[0], nid))
    db.set_meta(conn, "discussions_tidy", TIDY_VERSION)
    conn.commit()
    return len(gone)


def _get(conn, session, url):
    """GET a feed; None when it has not changed since the last read. The ETag and Last-Modified of each feed are kept,
    so polling every hour costs a site a "304 Not Modified" when nothing is new. Commits first: never hold the
    database across a network request."""
    if conn.in_transaction:
        conn.commit()
    key = f"http:{url}"[:400]
    etag, _, modified = (db.get_meta(conn, key) or "").partition("\n")
    headers = {k: v for k, v in (("If-None-Match", etag), ("If-Modified-Since", modified)) if v}
    r = session.get(url, timeout=30, **({"headers": headers} if headers else {}))
    if r.status_code == 304:
        return None
    r.raise_for_status()
    seen = f"{r.headers.get('ETag', '')}\n{r.headers.get('Last-Modified', '')}"
    if seen.strip():
        db.set_meta(conn, key, seen)
        conn.commit()
    return r


def _more_feeds(session, src, sleep, conn=None):
    """A source can read several feeds as one: `feed_template` with "{id}" and `feed_ids` (EAB gives one feed per
    forum, 15 items each, and no feed for all of them). Returns (rows, how many feeds failed)."""
    rows, failed = [], 0
    for fid in src.get("feed_ids", []):
        sleep(src.get("feed_delay", 0.5))                       # one small request at a time
        try:
            url = src["feed_template"].format(id=fid)
            if conn is None:
                r = session.get(url, timeout=30)
                r.raise_for_status()
            else:
                r = _get(conn, session, url)
            if r is not None:
                rows += parse_feed(r.content, src)
        except Exception:
            failed += 1
    return rows, failed


def _merge_threads(rows):
    """One line per thread across several feeds: the newest post wins."""
    best = {}
    for r in rows:
        key = thread_key(r["url"], r["title"])
        if key not in best or (r.get("published") or "") > (best[key].get("published") or ""):
            best[key] = r
    return list(best.values())


def crawl(conn, sources, session=None, log=print, sleep=time.sleep):
    session = session or outbound.session()
    session.headers.setdefault("User-Agent", USER_AGENT)
    merged = tidy_discussions(conn)
    if merged:
        log(f"[news] {merged} older forum lines merged into their threads")
    total = 0
    for src in sources:
        if not src.get("enabled", True):
            continue
        if db.paused(conn, "news", src["name"]):
            continue                                    # failing run after run, or paused by an admin: see /sources
        started = now_iso()
        try:
            resp = _get(conn, session, src["feed"])
            rows = parse_feed(resp.content, src) if resp is not None else []
            extra, failed = _more_feeds(session, src, sleep, conn)
            rows = _merge_threads(rows + extra) if src.get("kind") == "discussions" else rows + extra
            if src.get("kind") == "blogs":
                _page_images(conn, session, rows, sleep)
            if src.get("summary_from_page"):
                _page_summaries(conn, session, rows, src, sleep)
            new = store(conn, rows)
            total += new
            msg = (f"{len(rows)} items, {new} new" if rows or resp is not None else "not changed since the last read") + (
                f" ({failed} of its feeds failed)" if failed else "")
            ok = True
        except Exception as exc:  # one broken site must not stop the crawl
            msg, ok, new = f"{type(exc).__name__}: {exc}", False, 0
            log_error(conn, f"news {src['name']}", exc, log)
        conn.execute(
            "INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES ('news', ?, ?, ?, ?, ?)",
            (src["name"], started, ok, new, msg[:500]),
        )
        conn.commit()
        if not ok:
            pause = db.pause_after_failure(conn, "news", src["name"], msg)
            if pause:
                msg += f" (paused for {pause['hours']} h)"
        log(f"[news] {src['name']}: {msg}")
    return total
