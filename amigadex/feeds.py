"""Outgoing feeds: what Amigadex collects, as Atom or RSS, with the same filters as the pages.

Atom (RFC 4287) is the cleaner format and every reader takes it; RSS 2.0 is
offered for the readers and forum software that still expect it. Both are
built by hand: the documents are small and the escaping is the only subtlety.
"""

from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

GENERATOR = "Amigadex"


def _iso(value):
    if not value:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return value if "T" in value else f"{value}T00:00:00+00:00"


def _rfc822(value):
    try:
        return format_datetime(datetime.fromisoformat(_iso(value).replace("Z", "+00:00")))
    except ValueError:
        return format_datetime(datetime.now(timezone.utc))


def atom(title, site_url, self_url, entries, subtitle=""):
    """`entries`: dicts with id, title, link, updated (ISO), summary, categories (list), author (optional)."""
    updated = max((e["updated"] for e in entries if e.get("updated")), default=None)
    out = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"<title>{escape(title)}</title>",
        f"<subtitle>{escape(subtitle)}</subtitle>" if subtitle else "",
        f'<link href="{escape(site_url)}"/>',
        f'<link rel="self" type="application/atom+xml" href="{escape(self_url)}"/>',
        f"<id>{escape(self_url)}</id>",
        f"<updated>{_iso(updated)}</updated>",
        f"<generator>{GENERATOR}</generator>",
    ]
    for e in entries:
        out.append("<entry>")
        out.append(f"<id>{escape(e['id'])}</id>")
        out.append(f"<title>{escape(e['title'])}</title>")
        out.append(f'<link href="{escape(e["link"])}"/>')
        out.append(f"<updated>{_iso(e.get('updated'))}</updated>")
        if e.get("author"):
            out.append(f"<author><name>{escape(e['author'])}</name></author>")
        for c in e.get("categories", ()):
            out.append(f'<category term="{escape(c)}"/>')
        if e.get("summary"):
            out.append(f'<summary type="text">{escape(e["summary"])}</summary>')
        out.append("</entry>")
    out.append("</feed>")
    return "\n".join(line for line in out if line)


def rss(title, site_url, self_url, entries, subtitle=""):
    out = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "<channel>",
        f"<title>{escape(title)}</title>",
        f"<link>{escape(site_url)}</link>",
        f"<description>{escape(subtitle or title)}</description>",
        f'<atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml"/>',
        f"<generator>{GENERATOR}</generator>",
    ]
    for e in entries:
        out.append("<item>")
        out.append(f"<title>{escape(e['title'])}</title>")
        out.append(f"<link>{escape(e['link'])}</link>")
        out.append(f'<guid isPermaLink="false">{escape(e["id"])}</guid>')
        out.append(f"<pubDate>{_rfc822(e.get('updated'))}</pubDate>")
        for c in e.get("categories", ()):
            out.append(f"<category>{escape(c)}</category>")
        if e.get("summary"):
            out.append(f"<description>{escape(e['summary'])}</description>")
        out.append("</item>")
    out.append("</channel></rss>")
    return "\n".join(out)
