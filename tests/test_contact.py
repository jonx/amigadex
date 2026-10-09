"""The contact form: messages land on the admin page, the sender's address is kept an hour only."""

import re
import time

from amigadex import contact
from test_auth import sign_in, site  # noqa: F401


def human(c, monkeypatch, data):
    """What a person does: open the form, read it a while, send it."""
    t = re.search(r'name="t" value="([^"]+)"', c.get("/contact").data.decode()).group(1)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 10)
    try:
        return c.post("/contact", data={"t": t, **data}, headers={"Referer": data.pop("_referer", "")} if "_referer" in data else None)
    finally:
        monkeypatch.setattr(time, "time", real)


def test_a_message_reaches_the_admin(site, monkeypatch):  # noqa: F811
    c, conn, _ = site
    page = c.get("/contact").data.decode()
    assert "Contact" in page and 'name="website"' in page and 'href="/contact">Contact</a>' in c.get("/").data.decode()
    r = human(c, monkeypatch, {"topic": "bug", "message": "The PPA forum shows no date on /my.", "name": "deadwood",
                               "reply_to": "dw@example.org", "page": "/my?since=24h"})
    assert r.status_code == 302 and r.location.endswith("/contact?sent=1")
    assert "Thanks, your message is on its way" in c.get("/contact?sent=1").data.decode()
    m = conn.execute("SELECT * FROM messages").fetchone()
    assert (m["topic"], m["name"], m["reply_to"], m["status"], m["page"]) == ("bug", "deadwood", "dw@example.org", "new", "/my?since=24h")
    sign_in(c)
    admin = c.get("/admin").data.decode()
    assert 'id="message-1"' in admin and "Something does not work" in admin and "mailto:dw@example.org" in admin
    assert 'class="badge"' in c.get("/news").data.decode()                       # the admin sees there is mail
    c.post("/admin/messages/1/read", data={"csrf": "tok"})
    assert conn.execute("SELECT status FROM messages").fetchone()[0] == "read"
    assert 'class="badge"' not in c.get("/news").data.decode()
    c.post("/admin/messages/1/delete", data={"csrf": "tok"})
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_bad_messages_and_bots(site, monkeypatch):  # noqa: F811
    c, conn, _ = site
    assert "a few words" in human(c, monkeypatch, {"message": "hi"}).data.decode()
    assert "does not look like" in human(c, monkeypatch, {"message": "A long enough message.", "reply_to": "nope"}).data.decode()
    c.post("/contact", data={"message": "Posted at once, from no page at all."})                # no token: a bot
    human(c, monkeypatch, {"message": "Buy https://a.example https://b.example https://c.example now"})   # links
    t = re.search(r'name="t" value="([^"]+)"', c.get("/contact").data.decode()).group(1)
    c.post("/contact", data={"t": t, "message": "Sent the instant the form showed up."})        # too fast
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    r = c.post("/contact", data={"message": "Buy cheap things here now!", "website": "http://spam"})
    assert r.status_code == 302 and conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0   # silently dropped
    for i in range(contact.MAX_PER_HOUR):
        human(c, monkeypatch, {"message": f"Message number {i} from me."})
    assert "Several messages already came" in human(c, monkeypatch, {"message": "One message too many."}).data.decode()
    assert c.get("/contact", headers={"Referer": "https://elsewhere.example/forum/thread"}).data.decode().count(
        'name="page" value=""') == 1                                              # a referrer elsewhere is not kept


def test_address_hash_is_erased_after_the_hour_and_the_feed_needs_its_key(site):  # noqa: F811
    c, conn, _ = site
    conn.execute("INSERT INTO messages (at, body, ip_hash) VALUES ('2026-01-01T00:00:00+00:00', 'an old message', 'abc')")
    conn.commit()
    contact.add(conn, {"message": "A new message, long enough."}, "10.0.0.1")
    hashes = [r[0] for r in conn.execute("SELECT ip_hash FROM messages ORDER BY id")]
    assert hashes[0] == "" and hashes[1]
    assert c.get("/admin/messages.atom").status_code == 404
    assert c.get("/admin/messages.atom?key=wrong").status_code == 404
    key = contact.feed_key(c.application.config["SECRET_KEY"])
    feed = c.get(f"/admin/messages.atom?key={key}")
    assert feed.status_code == 200 and "A new message, long enough." in feed.data.decode()
