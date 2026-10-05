"""Messages sent from /contact, read on the admin page.

A message keeps what the visitor wrote and, only if they give it, where to answer. To stop floods, a scrambled form
of the sender's address is kept for one hour next to it (as for /submit), then erased: nothing says who wrote what.
"""

import hashlib
import hmac
import re
from datetime import datetime, timedelta, timezone

from .submit import ip_hash

TOPICS = {"question": "A question", "idea": "An idea for the site", "bug": "Something does not work",
          "source": "A source to add or fix", "other": "Something else"}
MAX_PER_HOUR = 5
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


class ContactError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def add(conn, form, addr):
    """Store a message from the contact form. Raises ContactError with a sentence for the visitor."""
    body = (form.get("message") or "").strip()
    name = " ".join((form.get("name") or "").split())[:80]
    reply_to = (form.get("reply_to") or "").strip()[:200]
    topic = form.get("topic") if form.get("topic") in TOPICS else "other"
    if len(body) < 10:
        raise ContactError("Please write a few words (10 characters at least).")
    if len(body) > 5000:
        raise ContactError("That is a long message: 5000 characters at most, please.")
    if reply_to and not EMAIL_RE.match(reply_to):
        raise ContactError("The address to answer you does not look like an e-mail address.")
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    conn.execute("UPDATE messages SET ip_hash = '' WHERE ip_hash != '' AND at <= ?", (hour_ago,))
    h = ip_hash(addr)
    if conn.execute("SELECT COUNT(*) FROM messages WHERE ip_hash = ? AND at > ?", (h, hour_ago)).fetchone()[0] >= MAX_PER_HOUR:
        raise ContactError("Several messages already came from your address this hour. Please try again later.")
    conn.execute("INSERT INTO messages (at, topic, name, reply_to, body, page, ip_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (now(), topic, name, reply_to, body, (form.get("page") or "")[:300], h))
    conn.commit()


def listing(conn, status=None, limit=100):
    where, args = ("WHERE status = ?", (status,)) if status else ("WHERE status != 'archived'", ())
    return conn.execute(f"SELECT * FROM messages {where} ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()


def count_new(conn):
    return conn.execute("SELECT COUNT(*) FROM messages WHERE status = 'new'").fetchone()[0]


def set_status(conn, mid, status):
    if status == "delete":
        conn.execute("DELETE FROM messages WHERE id = ?", (mid,))
    elif status in ("new", "read", "archived"):
        conn.execute("UPDATE messages SET status = ? WHERE id = ?", (status, mid))
    conn.commit()


def feed_key(secret):
    """The key in the private Atom feed's address: a feed reader cannot sign in, so the address itself is the secret."""
    return hmac.new(secret if isinstance(secret, bytes) else str(secret).encode(), b"amigadex-messages-feed",
                    hashlib.sha256).hexdigest()[:32]
