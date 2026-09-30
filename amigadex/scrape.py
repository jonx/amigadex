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
        date = re.search(r"<date>\s*(\w+) (\d{1,2}), (\d{4})\s*</date>", story)
        if not head:
            continue
        title = _text(head.group(1), 300)
        body = re.sub(r"<headline>.*?</headline>|<date>.*?</date>", " ", story, flags=re.S)
        published = _date(date.group(2), EN_MONTHS[date.group(1).lower()], date.group(3)) \
            if date and date.group(1).lower() in EN_MONTHS else None
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
        rows.append(_row(f"{base}#{slug}", title, _text(body), source, published))
    return rows


SCRAPERS = {"obligement": obligement, "morphos-team": morphos_team}


def scrape(name, content, source, encoding=None):
    """Decode the page and run the named scraper. Returns rows like parse_feed."""
    if isinstance(content, bytes):
        m = re.search(rb'charset=["\']?([\w-]+)', content[:2000])
        enc = (m.group(1).decode() if m else None) or encoding or "utf-8"
        content = content.decode(enc, errors="replace")
    return SCRAPERS[name](content, source)
