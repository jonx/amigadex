"""News from sites that publish no feed, read straight from their HTML.

Each scraper turns one page into the rows parse_feed would produce. They are
deliberately narrow: a site's markup changes rarely, and when it does the
source shows up as EMPTY on /sources and the scraper is fixed by hand.
Configured with `scraper = "<name>"` on a [[news]] entry, whose `feed` is
then the page to fetch.
"""

import html
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

from . import tagging

FR_MONTHS = {m: i for i, m in enumerate(
    ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"], 1)}
EN_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}


def _text(fragment, limit=1000):
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    text = re.sub(r"\s+", " ", text).strip(" · ")
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _date(day, month, year):
    return datetime(int(year), month, int(day), tzinfo=timezone.utc).isoformat()


def _row(url, title, summary, source, published):
    tags = set(tagging.platforms(title, summary)) | set(source.get("platforms", []))
    return {"url": url, "title": title, "summary": summary, "source": source["name"],
            "language": source.get("language", "en"), "published": published,
            "platforms": " ".join(sorted(tags)), "kind": source.get("kind", ""), "weight": float(source.get("weight", 1))}


def obligement(page, source, base="http://obligement.free.fr/"):
    """The home page of Obligement: dated blocks, each a sentence linking to the new article."""
    rows = []
    blocks = re.split(r'<b>&nbsp;(\d{1,2}(?:er)?) (\w+) (\d{4})</b>', page)
    # re.split with 3 groups: [before, day, month, year, body, day, month, year, body, ...]
    for i in range(1, len(blocks) - 3, 4):
        day, month, year, body = blocks[i], blocks[i + 1].lower(), blocks[i + 2], blocks[i + 3]
        if month not in FR_MONTHS:
            continue
        published = _date(day.rstrip("er"), FR_MONTHS[month], year)
        for item in re.split(r"<b>&middot;</b>", body)[1:]:
            item = item.split("</td>")[0]
            link = re.search(r'<a href="([^"]+)"', item)
            text = _text(item, 600)
            if not link or not text:
                continue
            url = urljoin(base, html.unescape(link.group(1)))
            rows.append(_row(url, text[:300], "", source, published))
    return rows


def morphos_team(page, source, base="https://www.morphos-team.net/news"):
    """The MorphOS Team news page: <story><headline>…</headline> … <date>Month D, YYYY</date></story>."""
    rows = []
    for n, story in enumerate(re.findall(r"<story>(.*?)</story>", page, re.S)):
        head = re.search(r"<headline>(.*?)</headline>", story, re.S)
        if not head:
            continue
        # "<date>April 1, 2008</date>", sometimes with a style attribute, and on old stories "<date>10.10.10 10:10</date>"
        words = re.search(r"<date[^>]*>\s*(\w+) (\d{1,2}), (\d{4})\s*</date>", story)
        dots = re.search(r"<date[^>]*>\s*(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})\b", story)
        published = None
        if words and words.group(1).lower() in EN_MONTHS:
            published = _date(words.group(2), EN_MONTHS[words.group(1).lower()], words.group(3))
        elif dots and 1 <= int(dots.group(2)) <= 12:
            year = dots.group(3) if len(dots.group(3)) == 4 else "20" + dots.group(3)
            published = _date(dots.group(1), int(dots.group(2)), year)
        title = _text(head.group(1), 300)
        body = re.sub(r"<headline>.*?</headline>|<date[^>]*>.*?</date>", " ", story, flags=re.S)
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
        rows.append(_row(f"{base}#{slug}", title, _text(body), source, published))
    return rows


# ------------------------------------------------ forums' "latest threads" panels
#
# These give one line per active thread: title, forum, time of the last post,
# no text at all. That is the point: enough to know a conversation is going on,
# and the link to join it there.

def _thread(url, title, source, published, forum=""):
    row = _row(url, title, "", source, published)
    row["summary"] = f"in {forum}" if forum else ""
    return row


def morph_zone(page, source, base="https://morph.zone/"):
    """morph.zone home page, "Latest Discussions": newbb_plus topic links with a Unix time in the posttime div."""
    rows = []
    for item in re.findall(r"<li>(.*?)</li>", page, re.S):
        link = re.search(r"<a href=\"([^\"]*viewtopic\.php\?topic_id=\d+[^\"]*)\"[^>]*title=\"([^\"]*)\"[^>]*>(.*?)</a>", item, re.S)
        when = re.search(r"class='posttime' id='(\d+)'", item)
        if not link:
            continue
        forum = html.unescape(link.group(2)).split(":")[0].strip() if ":" in link.group(2) else ""
        published = datetime.fromtimestamp(int(when.group(1)), timezone.utc).isoformat() if when else None
        rows.append(_thread(urljoin(base, html.unescape(link.group(1))), _text(link.group(3), 300), source, published, forum))
    return rows


def amigaworld(page, source, base="https://amigaworld.net/"):
    """amigaworld.net home page, "Recent Discussions": newbb topic links whose title says when the last post was."""
    rows = []
    start = page.find("Recent Discussions")
    for m in re.finditer(r"<a title='Last post by [^']* on (\d{1,2})-(\w{3})-(\d{4}) (\d{1,2}):(\d{2})[^']*' href='([^']*viewtopic\.php\?topic_id=\d+[^']*)'>(.*?)</a>",
                         page[start:] if start >= 0 else page, re.S):
        day, mon, year, hour, minute, url, title = m.groups()
        month = EN_MONTHS.get({"jan": "january", "feb": "february", "mar": "march", "apr": "april", "may": "may", "jun": "june", "jul": "july",
                               "aug": "august", "sep": "september", "oct": "october", "nov": "november", "dec": "december"}.get(mon.lower(), ""))
        published = datetime(int(year), month, int(day), int(hour), int(minute), tzinfo=timezone.utc).isoformat() if month else None
        rows.append(_thread(urljoin(base, html.unescape(url)), _text(title, 300), source, published))
    return rows


def arosworld(page, source, base="https://arosworld.org/"):
    """arosworld.org home page, "Latest Active Forum Threads": a table with the thread, its forum and the last post's time."""
    rows = []
    start = page.find("Latest Active Forum Threads")
    for tr in re.findall(r"<tr>(.*?)</tr>", page[start:] if start >= 0 else page, re.S):
        link = re.search(r"<a class='strong' href='([^']*viewthread\.php\?thread_id=\d+[^']*)'[^>]*>(.*?)</a>", tr, re.S)
        forum = re.search(r"in <a href='[^']*viewforum[^']*'[^>]*>(.*?)</a>", tr, re.S)
        when = re.search(r"(\d{2})-(\d{2})-(\d{4}) (\d{2}):(\d{2})", tr)
        if not link:
            continue
        published = datetime(int(when.group(3)), int(when.group(2)), int(when.group(1)), int(when.group(4)), int(when.group(5)),
                             tzinfo=timezone.utc).isoformat() if when else None
        rows.append(_thread(urljoin(base, html.unescape(link.group(1))), _text(link.group(2), 300), source, published,
                            _text(forum.group(1), 80) if forum else ""))
    return rows


def _warsaw_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Warsaw"))
    except Exception:                                   # no time zone database: Polish summer time is close enough
        from datetime import timedelta
        return datetime.now(timezone(timedelta(hours=2)))


def ppa_forum(page, source, base="https://www.ppa.pl/", now=None):
    """PPA.pl "ostatnie wątki" (latest threads): one table row per thread, with its board, the time of the last post
    ("dzisiaj 12:52", "wczoraj 21:42" or "03.09 15:16", Polish time) and the thread link. The comment threads
    of PPA's own news ("komentarze") are left out: those news are already a source."""
    from datetime import timedelta
    now = now or _warsaw_now()
    rows = []
    for tr in re.findall(r"<tr class=\"f_t_tr[^\"]*\">(.*?)</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(cells) < 3:
            continue
        link = re.search(r'<a href="(/forum/(?!komentarze/)[^"#]+)(?:#[^"]*)?">(.*?)</a>', cells[2], re.S)
        if not link:
            continue
        board = re.search(r'title="([^"]+)"', cells[0])
        when = re.sub(r"<span>.*?</span>", "", cells[1], flags=re.S).strip()
        # "dzisiaj 12:52", "wczoraj 21:42", "03.09 15:16" (this year, or last year if that would be ahead), "03.09.2025 15:16"
        m = re.match(r"(dzisiaj|wczoraj|(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?)\s+(\d{1,2}):(\d{2})", when)
        published = None
        if m:
            if m.group(2):
                year = int(m.group(4)) if m.group(4) else now.year
                day = datetime(year, int(m.group(3)), int(m.group(2)), tzinfo=now.tzinfo)
                if not m.group(4) and day > now + timedelta(days=1):
                    day = day.replace(year=year - 1)
            else:
                day = now - timedelta(days=1 if m.group(1) == "wczoraj" else 0)
            local = day.replace(hour=int(m.group(5)), minute=int(m.group(6)), second=0, microsecond=0)
            published = local.astimezone(timezone.utc).isoformat()
        rows.append(_thread(urljoin(base, html.unescape(link.group(1))), _text(link.group(2), 300), source, published,
                            html.unescape(board.group(1)) if board else ""))
    return rows


SCRAPERS = {"obligement": obligement, "morphos-team": morphos_team, "morph-zone": morph_zone, "amigaworld": amigaworld,
            "arosworld": arosworld, "ppa-forum": ppa_forum}


def scrape(name, content, source, encoding=None):
    """Decode the page and run the named scraper. Returns rows like parse_feed."""
    if isinstance(content, bytes):
        m = re.search(rb'charset=["\']?([\w-]+)', content[:2000])
        enc = (m.group(1).decode() if m else None) or encoding or "utf-8"
        content = content.decode(enc, errors="replace")
    return SCRAPERS[name](content, source)
