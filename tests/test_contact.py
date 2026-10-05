"""The contact form: messages land on the admin page, the sender's address is kept an hour only."""

from amigadex import contact
from test_auth import sign_in, site  # noqa: F401


def test_a_message_reaches_the_admin(site):  # noqa: F811
    c, conn, _ = site
    page = c.get("/contact").data.decode()
    assert "Contact" in page and 'name="website"' in page and 'href="/contact">Contact</a>' in c.get("/").data.decode()
    r = c.post("/contact", data={"topic": "bug", "message": "The PPA forum shows no date on /my.", "name": "deadwood",
                                 "reply_to": "dw@example.org", "page": "/my?since=24h"},
               headers={"Referer": "http://localhost/my?since=24h"})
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


def test_bad_messages_and_bots(site):  # noqa: F811
    c, conn, _ = site
    assert "a few words" in c.post("/contact", data={"message": "hi"}).data.decode()
    assert "does not look like" in c.post("/contact", data={"message": "A long enough message.", "reply_to": "nope"}).data.decode()
    r = c.post("/contact", data={"message": "Buy cheap things here now!", "website": "http://spam"})
    assert r.status_code == 302 and conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0   # silently dropped
    for i in range(contact.MAX_PER_HOUR):
        c.post("/contact", data={"message": f"Message number {i} from me."})
    assert "Several messages already came" in c.post("/contact", data={"message": "One message too many."}).data.decode()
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
