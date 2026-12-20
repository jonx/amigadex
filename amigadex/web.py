"""The website. Server-rendered pages plus a small JSON API with the same data."""

import atexit
import base64
import json
import hmac
import math
import os
import sqlite3
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from flask import Flask, abort, g, jsonify, make_response, redirect, render_template, request, session, url_for
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix

from . import (DEFAULT_DB, auth, capacity, contact, db, embeddings, feeds, load_sources, oidc, scheduler, similarity, submit, tagging,
               throttle, tokens_from_env)
from . import news

PAGE = 25
CANDIDATES = 200          # results each ranker contributes to the hybrid fusion
CLOSE = 0.55              # cosine above which two texts are about the same thing (text-embedding-3-small)
PLATFORM_LABELS = {
    "amigaos3": "AmigaOS 3 / 68k",
    "amigaos4": "AmigaOS 4",
    "morphos": "MorphOS",
    "aros": "AROS",
    "classic-hw": "Classic hardware",
    "emulation": "Emulation",
    "other": "Other systems",          # Amiga-inspired, running elsewhere (set by hand on a project page)
}
SITE_KINDS = ["forum", "news", "wiki", "archive", "shop", "project", "personal", "other"]
SITE_SORTS = {
    "linked": "inbound DESC, s.pages DESC",
    "pages": "s.pages DESC",
    "new": "s.first_seen DESC",
    "name": "LOWER(COALESCE(NULLIF(s.title, ''), s.host))",
}
SEARCH_SORTS = {"relevance": "most relevant", "newest": "newest", "stars": "most stars (projects)"}
CHECK_SORTS = {"relevance": "closest", "recent": "recently active", "stars": "most stars", "new": "newest"}
SORTS = {
    "relevance": None,
    "recent": "p.pushed DESC",
    "stars": "p.stars DESC",
    "new": "p.created DESC",
}


def create_app(db_path=DEFAULT_DB, oauth_http=None, oidc_http=None):
    app = Flask(__name__)
    # Behind App Service (or nginx) the app sees http; the proxy's headers say what the visitor used,
    # and the feeds' self links must carry it.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    app.config["DB"] = db.working_copy(db_path)     # on Azure a local copy of the database on the /home share
    db.ensure_healthy(app.config["DB"], log=lambda m: print(m, flush=True))
    app.config["STORE"] = db_path
    with db.connect(app.config["DB"]) as boot:
        app.config["SECRET_KEY"] = auth.secret_key(boot)
        db.restore_prefs_mirror(boot, db_path, log=lambda m: print(m, flush=True))   # settings never go back in time
    boot.close()
    app.config.update(PERMANENT_SESSION_LIFETIME=timedelta(days=auth.COOKIE_DAYS), SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=not os.environ.get("AMIGADEX_DEV"))
    auth.register(app, oauth_http)
    index_cache = {}
    scheduler.start(db_path, scheduler.hours_from_env())

    import requests as _requests
    oidc_session = oidc_http or _requests.Session()

    def conn():
        if "conn" not in g:
            g.conn = db.connect(app.config["DB"])
        return g.conn

    @app.errorhandler(Exception)
    def on_error(exc):
        """Any unhandled error: keep it (traceback and all) where /sources can show it, then the usual 500."""
        from werkzeug.exceptions import HTTPException
        if isinstance(exc, HTTPException):
            return exc
        try:
            db.log_error(conn(), f"web {request.path}", exc, log=lambda m: app.logger.error(m))
        except Exception:
            app.logger.exception("error while logging an error")
        return "Internal Server Error (recorded on /sources)", 500

    # ------------------------------------------------------- too many requests
    #
    # Robots that ignore robots.txt can ask for searches and filtered listings faster than one core answers them, and
    # then nobody gets a page. The expensive pages run a few at a time, and one address gets so many pages a minute
    # (throttle.py: in memory, hashed, forgotten after the minute). Whoever is turned away is told when to come back.

    guard = throttle.Throttle()
    HEAVY = ("search", "web_page", "check_page", "overlaps_page", "api_web", "api_check", "api_similar")
    LISTINGS = ("projects_page", "news_page", "sites_page", "blogs_page", "api_projects", "api_news", "api_sites",
                "projects_feed", "news_feed", "sites_feed")     # a filtered feed runs the same search as its page
    # The server has THREADS threads (startup.sh). When nearly all of them are taken, an expensive request is told
    # "busy" at once instead of waiting for a slot: a wait holds a thread, and a flood of them left none for the home
    # page (19 December). The plain pages keep the last ones.
    THREADS = int(os.environ.get("AMIGADEX_THREADS", "12"))
    inflight, inflight_lock = [0], threading.Lock()
    UNGUARDED = ("static", "api_run")             # the page's own files; GitHub posting crawl requests
    TURNED_AWAY = {429: "(turned away: too many from one address)", 503: "(turned away: busy)"}

    def turn_away(status, retry_after, text):
        key = (datetime.now(timezone.utc).date().isoformat(), TURNED_AWAY[status])
        with usage_lock:
            usage["counts"][key] = usage["counts"].get(key, 0) + 1
        body = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                f"<meta name=color-scheme content='light dark'>"
                f"<title>Amigadex</title><p style='font:16px/1.5 sans-serif;margin:2em'>{text}</p>")
        return app.response_class(body, status, content_type="text/html; charset=utf-8",
                                  headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"})

    @app.before_request
    def guard_requests():
        if request.endpoint in UNGUARDED:
            return None
        with inflight_lock:
            inflight[0] += 1
            busy = inflight[0]
        g.counted_inflight = True
        heavy = request.endpoint in HEAVY or (request.endpoint in LISTINGS and bool(request.args))
        if heavy and busy > THREADS - 4:
            return turn_away(503, 30, "Amigadex is busy right now. Try again in a minute.")
        if busy > THREADS - 1:
            return turn_away(503, 30, "Amigadex is busy right now. Try again in a minute.")
        wait = guard.check(throttle.client_address(request.remote_addr, request.headers.get("X-Forwarded-For", ""),
                                                   request.headers.get("CF-Connecting-IP", "")), heavy)
        if wait:
            return turn_away(429, wait, f"Too many requests from your address. Try again in {wait} seconds.")
        if heavy:
            if not guard.enter_heavy():
                return turn_away(503, 10, "Amigadex is busy right now. Try again in a few seconds.")
            g.heavy_slot = True
        return None

    @app.teardown_request
    def free_heavy_slot(_exc):
        if g.pop("heavy_slot", False):
            guard.leave_heavy()
        if g.pop("counted_inflight", False):
            with inflight_lock:
                inflight[0] -= 1

    # ------------------------------------------------------- own domain
    #
    # With AMIGADEX_PUBLIC_URL set (the own domain, once it answers), a request on any other host (the
    # azurewebsites.net address, old links, feed readers) is sent there. A visitor's "Your index" lives in a cookie
    # of the old host, which the new one cannot read: it travels with the redirect, signed and short-lived, and the
    # new host adds it to what it has. Nothing is deleted on the old host, so nothing can be lost on the way.

    own_url = (os.environ.get("AMIGADEX_PUBLIC_URL") or "").rstrip("/")
    canonical_host = urlsplit(own_url).netloc
    MOVE_SALT, MOVE_MAX_AGE = "amigadex-move-settings", 600
    REDIRECT_EXEMPT = ("api_run", "static")       # GitHub posts crawl requests; Azure probes the default host

    def public_base():
        """The site's address for links that leave the page (feeds, widgets, badges): the own domain when set."""
        return own_url if canonical_host else request.host_url.rstrip("/")

    def move_signer():
        from itsdangerous import URLSafeTimedSerializer
        return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt=MOVE_SALT)

    def own_url_here():
        """The own domain, in the scheme of this request: plain HTTP stays plain HTTP, for the Amiga browsers that
        cannot speak today's TLS (IBrowse, AWeb, Voyager, NetSurf on a 68k)."""
        return f"{request.scheme}://{canonical_host}"

    @app.before_request
    def to_own_domain():
        if not canonical_host or request.host == canonical_host or request.endpoint in REDIRECT_EXEMPT:
            return None
        target = own_url_here() + request.full_path.rstrip("?")
        if request.method not in ("GET", "HEAD"):
            return redirect(target, 308)              # keeps the method and the body
        raw = request.cookies.get(PIN_COOKIE, "")
        if raw and decode_prefs(raw):                 # their settings come along (302: per visitor, never cached)
            token = move_signer().dumps(raw)
            return redirect(own_url_here() + url_for("move_settings", d=token, next=request.full_path.rstrip("?")), 302)
        return redirect(target, 301)

    @app.route("/move-settings")
    def move_settings():
        """The other end of the move: add the settings signed by the old host to this host's, then go on."""
        from itsdangerous import BadSignature
        nxt = request.args.get("next", "/")
        if not nxt.startswith("/") or nxt.startswith("//") or nxt.startswith("/\\"):
            nxt = "/"
        try:
            moved = clean_prefs(decode_prefs(move_signer().loads(request.args.get("d", ""), max_age=MOVE_MAX_AGE)))
        except (BadSignature, TypeError, ValueError):
            return redirect(nxt)                      # a forged or stale link changes nothing
        return with_prefs(redirect(nxt), merge_prefs(prefs(), moved))

    # ------------------------------------------------------------- usage
    #
    # For the admin page: how often each function of the site is used, per day. Never who: no IP, no cookie or
    # account id, no search text, no user agent kept. A name is the function, plus the few options it was used with
    # when they come from a fixed list (sort=newest, since=24h, fmt=atom...). Counted in memory, written every minute.

    USAGE_AREAS = [("Search", ("search", "check_page")), ("Your index", ("my_", "pin", "set_languages", "account_page",
                   "forget_settings", "login", "github_callback", "logout")), ("Other sites", ("embed_news", "badge", "opensearch")), ("Feeds", ("news_feed", "projects_feed",
                   "sites_feed", "health_feed")), ("API", ("api_",)), ("Pages", ("",))]
    USAGE_OPTIONS = ("sort", "since", "kind", "fmt", "per")      # request values kept when they are a short word
    USAGE_SKIP = ("static", "favicon", "admin_", "project_flags", "project_verdict")
    BOT_WORDS = ("bot", "crawl", "spider", "slurp", "curl", "wget", "python", "httpclient", "headless", "scrapy",
                 "go-http-client", "java/", "okhttp", "axios", "node-fetch", "libwww", "httpx", "aiohttp", "externalhit",
                 "meta-externalagent", "preview", "monitor", "uptime", "feedfetcher", "facebook", "whatsapp", "telegram",
                 "slack", "discord", "lighthouse", "pingdom", "check", "scan", "fetch")
    usage = {"counts": {}, "flushed": 0.0}
    usage_lock = threading.Lock()

    def usage_name():
        """What this request did, as a name the admin page can count: never who did it."""
        endpoint = request.endpoint or ""
        if not endpoint or endpoint.startswith(USAGE_SKIP) or request.method not in ("GET", "POST"):
            return None
        parts = [endpoint]
        for key in USAGE_OPTIONS:
            value = str(request.values.get(key) or (request.view_args or {}).get(key) or "")
            if value and len(value) <= 12 and value.isalnum():
                parts.append(f"{key}={value.lower()}")
        if endpoint in ("news_page", "projects_page", "sites_page", "web_page", "news_feed") and request.args.get("q"):
            parts.append("with words")
        if g.get("usage_note"):
            parts.append(g.usage_note)
        agent = (request.headers.get("User-Agent") or "").lower()
        if endpoint not in ("news_feed", "projects_feed", "sites_feed", "health_feed", "badge", "embed_news") and (
                not agent or any(w in agent for w in BOT_WORDS)):
            return "(robots and scripts)"            # crawlers: one number, not mixed with what people use
        return " · ".join(parts)

    def flush_usage(force=False):
        now = time.monotonic()
        with usage_lock:
            if not usage["counts"] or (not force and now - usage["flushed"] < 60):
                return
            counts, usage["counts"], usage["flushed"] = usage["counts"], {}, now
        try:
            c = db.connect(app.config["DB"])
            try:
                with db.short_wait(c, 2):              # the crawl is writing: try again with the next minute's counts
                    db.add_usage(c, counts)
            finally:
                c.close()
        except sqlite3.Error as exc:
            with usage_lock:                           # kept for the next try, not lost
                for k, n in counts.items():
                    usage["counts"][k] = usage["counts"].get(k, 0) + n
            app.logger.warning("usage counts not written yet: %s", exc)

    @app.after_request
    def count_usage(response):
        if response.status_code < 400:
            name = usage_name()
            if request.cookies.get(PIN_COOKIE) and name and name != "(robots and scripts)" and not auth.current_user():
                prefs()
                if g.get("count_browser"):
                    # one browser with a settings cookie, counted once today: the cookie now says so
                    key = (datetime.now(timezone.utc).date().isoformat(), "(browsers with settings)")
                    with usage_lock:
                        usage["counts"][key] = usage["counts"].get(key, 0) + 1
                    if not any(PIN_COOKIE + "=" in c for c in response.headers.getlist("Set-Cookie")):
                        with_prefs(response, prefs())
            if name:
                key = (datetime.now(timezone.utc).date().isoformat(), name[:120])
                with usage_lock:
                    usage["counts"][key] = usage["counts"].get(key, 0) + 1
                flush_usage()
        return response

    app.flush_usage = flush_usage                     # for the tests, and for whoever needs the counts now
    atexit.register(lambda: flush_usage(force=True))  # a restart (each deploy) keeps the last minute

    @app.teardown_appcontext
    def close(_exc):
        c = g.pop("conn", None)
        if c is not None:
            c.close()

    def similarity_index():
        """Build the TF-IDF index once per crawl, not once per request."""
        stamp = tuple(conn().execute("SELECT COUNT(*), MAX(fetched) FROM projects").fetchone())
        if index_cache.get("stamp") != stamp:
            index_cache.update(stamp=stamp, index=similarity.load_index(conn()))
        return index_cache["index"]

    matrix_cache, query_cache = {}, {}

    def matrix(kind):
        """The vectors of one kind, reloaded when the crawl stored new ones."""
        st = embeddings.stamp(conn(), kind)
        if matrix_cache.get((kind, "stamp")) != st:
            matrix_cache[(kind, "stamp")] = st
            matrix_cache[kind] = embeddings.Matrix(conn(), kind)
        return matrix_cache[kind]

    def query_vector(text):
        """Embed a query, or None when vectors are not in use or the API fails; recent queries are cached."""
        text = " ".join((text or "").split())[:1000]
        if not text or not embeddings.available():
            return None
        if text in query_cache:
            return query_cache[text]
        try:
            vec = embeddings.Client(log=app.logger.warning).embed([text])[0]
        except Exception as exc:                       # search still works on words alone
            app.logger.warning("query embedding failed: %s", exc)
            return None
        if len(query_cache) > 500:
            query_cache.clear()
        query_cache[text] = vec
        return vec

    @app.template_filter("num")
    def num(value):
        """5407 -> "5,407": counts read at a glance."""
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return value

    @app.template_filter("ago")
    def ago(iso):
        if not iso:
            return ""
        try:
            then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError:
            return iso
        if then.tzinfo is None:                 # a bare date or time: read it as UTC
            then = then.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - then).days
        if days < 1:
            return "today"
        if days == 1:
            return "yesterday"
        if days < 60:
            return f"{days} days ago"
        if days < 730:
            return f"{days // 30} months ago"
        return f"{days // 365} years ago"

    @app.template_filter("when")
    def when(iso):
        """A moment people can place: "today at 14:02", "yesterday at 09:10", "Mon 28 Sep" (UTC)."""
        try:
            then = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
        except ValueError:
            return iso or ""
        then = then if then.tzinfo else then.replace(tzinfo=timezone.utc)
        then = then.astimezone(timezone.utc)
        days = (datetime.now(timezone.utc).date() - then.date()).days
        if days == 0:
            return f"today at {then:%H:%M} UTC"
        if days == 1:
            return f"yesterday at {then:%H:%M} UTC"
        return f"{then:%a %d %b}" if days < 300 else f"{then:%d %b %Y}"

    @app.template_filter("day")
    def day_label(iso_day):
        """A day heading: "Today", "Yesterday", "Tue 29 Sep"."""
        try:
            d = datetime.fromisoformat((iso_day or "")[:10]).date()
        except ValueError:
            return iso_day or ""
        days = (datetime.now(timezone.utc).date() - d).days
        return "Today" if days == 0 else "Yesterday" if days == 1 else f"{d:%a %d %b}" if days < 300 else f"{d:%d %b %Y}"

    @app.template_filter("ago_precise")
    def ago_precise(iso):
        """For things dated to the minute (a forum reply): "12 min ago", "3 h ago"; otherwise as `ago`."""
        try:
            then = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
        except ValueError:
            return ago(iso)
        then = then if then.tzinfo else then.replace(tzinfo=timezone.utc)
        if (then.hour, then.minute, then.second) == (0, 0, 0):          # a bare date: no time to be precise about
            return ago(iso)
        minutes = int((datetime.now(timezone.utc) - then).total_seconds() // 60)
        if minutes < 1:
            return "just now"
        if minutes < 60:
            return f"{minutes} min ago"
        if minutes < 24 * 60:
            return f"{minutes // 60} h ago"
        return ago(iso)

    @app.template_filter("thread_pin")
    def thread_pin(n):
        """What a pin of this forum thread holds (news.thread_key)."""
        return news.thread_key(n["url"], n["title"])

    @app.template_filter("forum_parts")
    def forum_parts(summary):
        """A thread line's summary, "in Board · words of the post", as (board, words)."""
        summary = summary or ""
        if summary.startswith("in "):
            board, _, words = summary[3:].partition(" · ")
            return board.strip(), words.strip()
        return "", summary

    @app.template_filter("nonempty")
    def nonempty(args):
        return {k: v for k, v in args.items() if v}

    @app.template_filter("zip_same")
    def zip_same(values):
        return [(v, v) for v in values]

    @app.template_filter("lang_pair")
    def lang_pair(code):
        return (code, LANGUAGE_NAMES.get(code, code))

    @app.template_filter("without_value")
    def without_value(args, key, value):
        """The filters minus one value of one of them (the × of an active filter)."""
        out = {}
        for k, v in args.items():
            if k == "page":
                continue
            values = [x for x in (v if isinstance(v, list) else [v]) if not (k == key and x == value)]
            if values:
                out[k] = values[0] if len(values) == 1 else values
        return out

    @app.template_filter("dict_without")
    def dict_without(args, key):
        return {k: v for k, v in args.items() if k != key}

    @app.template_filter("pager_args")
    def pager_args(args, page):
        """The query string of another page of the same list: every filter kept, those with several values too."""
        pairs = args.items(multi=True) if hasattr(args, "items") and hasattr(args, "getlist") else args.items()
        out = [(k, x) for k, v in pairs if k != "page" for x in (v if isinstance(v, list) else [v])]
        return urlencode(out + [("page", page)])

    @app.template_filter("snippet")
    def snippet(text):
        """FTS snippets come from crawled pages: escape them, then turn the match markers into <mark>."""
        return Markup(str(escape(text or "")).replace("\x02", "<mark>").replace("\x03", "</mark>"))

    FILTER_PAGES = {"news": "news_page", "projects": "projects_page", "sites": "sites_page"}

    def filter_url(page, key, value, kind=""):
        """A badge or a source name as a filter. On its own list page it adds to the filters already chosen (a click
        on the active one removes it); elsewhere it opens that list filtered, for the item's kind of news."""
        endpoint = FILTER_PAGES[page]
        if request.endpoint == endpoint:
            # every value kept (several languages, platforms or sources); the clicked one is added, or removed if on
            args = {k: [x for x in v if x] for k, v in request.args.lists() if k != "page"}
            values = args.get(key, [])
            args[key] = [x for x in values if x != value] if value in values else values + [value]
            args = {k: v for k, v in args.items() if v}
        else:
            args = {key: value}
            if page == "news":
                args["kind"] = {"releases": "releases", "discussions": "discussions", "blogs": "blogs"}.get(kind or "", "news")
        return url_for(endpoint, **args)

    def static_version(filename):
        """A version for a static file's address (its modification time): a new stylesheet reaches every browser
        at once, instead of the one it kept in its cache."""
        try:
            return int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            return 0

    @app.context_processor
    def globals_():
        return {"PLATFORM_LABELS": PLATFORM_LABELS, "static_version": static_version, "CATEGORIES": [c for c, _ in tagging.CATEGORIES] + ["other"],
                "filter_url": filter_url,
                "public_base": public_base, "new_messages": lambda: contact.count_new(conn()) if auth.is_admin() else 0}

    # ------------------------------------------------------------ queries

    def page_arg():
        try:
            return max(1, int(request.args.get("page", 1)))
        except ValueError:
            return 1

    NEWS_KINDS = {"news": "n.kind = ''", "releases": "n.kind = 'releases'", "discussions": "n.kind = 'discussions'",
                  "blogs": "n.kind = 'blogs'", "all": None,
                  "reading": "n.kind IN ('', 'blogs')"}       # the site search: news and blog posts

    def search_news(q="", platform="", source="", page=1, limit=PAGE, kind="news", language="", by_date=False,
                    personal=True, muted=True, mute=(), either=False):
        """`personal`: apply the visitor's own filters (hidden languages, and muted words unless `muted` is False).
        Feeds pass False: a reader sends no cookie, and a feed must mean the same thing for everyone; a feed
        carries its muted words in its URL instead (`mute`). `platform` and `source` take one value or a list;
        with `either`, an item matches the sources or the platforms (the digest), otherwise both."""
        where, params = [], {}
        if NEWS_KINDS.get(kind, NEWS_KINDS["news"]):
            where.append(NEWS_KINDS.get(kind, NEWS_KINDS["news"]))
        languages = [language] if isinstance(language, str) else list(language or [])
        languages = [x for x in languages if x]
        language = languages
        if languages:                                  # one language or several: English and German, say
            where.append("n.language IN (" + ",".join(f":lang{i}" for i in range(len(languages))) + ")")
            params.update({f"lang{i}": x for i, x in enumerate(languages)})
        if personal:
            where += personal_where(params, languages=not language, muted=muted)
        elif mute and mute_query(mute):
            where.append("n.id NOT IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :mute)")
            params["mute"] = mute_query(mute)
        if q:
            where.append("n.id IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :q)")
            params["q"] = db.fts_query(q)
        platforms = [platform] if isinstance(platform, str) else list(platform or [])
        platforms = [x for x in platforms if x]
        sources = [source] if isinstance(source, str) else list(source or [])
        sources = [x for x in sources if x]
        by_platform = "(" + " OR ".join(f"(' ' || n.platforms || ' ') LIKE :pl{i}" for i in range(len(platforms))) + ")"
        by_source = "n.source IN (" + ",".join(f":src{i}" for i in range(len(sources))) + ")"
        params.update({f"pl{i}": f"% {x} %" for i, x in enumerate(platforms)})
        params.update({f"src{i}": x for i, x in enumerate(sources)})
        if either and platforms and sources:
            where.append(f"({by_source} OR {by_platform})")
        else:
            where += ([by_platform] if platforms else []) + ([by_source] if sources else [])
        sql_where = ("WHERE " + " AND ".join(where)) if where else ""
        if q and not params["q"]:
            return [], 0
        total = conn().execute(f"SELECT COUNT(*) FROM news n {sql_where}", params).fetchone()[0]
        if q and total == 0 and page == 1:
            return news_by_meaning(q, platform, source, limit, kind)
        # Within a day, the sources that matter come first (weight); a word search ranks by BM25 lifted by the weight.
        order = ("(SELECT bm25(news_fts) FROM news_fts WHERE news_fts.rowid = n.id) / n.weight"
                 if q and not by_date else "date(COALESCE(n.published, n.fetched)) DESC, n.weight DESC, COALESCE(n.published, n.fetched) DESC")
        rows = conn().execute(
            f"SELECT n.* FROM news n {sql_where} ORDER BY {order} LIMIT :lim OFFSET :off",
            {**params, "lim": limit, "off": (page - 1) * limit},
        ).fetchall()
        return rows, total

    def news_by_meaning(q, platform="", source="", limit=PAGE, kind="news"):
        """No word matched: the news items closest in meaning, if vectors are in use."""
        vec = query_vector(q) if len(matrix("news")) else None
        if vec is None:
            return [], 0
        hits = [(i, c) for i, c in matrix("news").search(vec, limit * 3) if c >= CLOSE - 0.1]
        if not hits:
            return [], 0
        marks = ",".join("?" * len(hits))
        where, params = [f"n.id IN ({marks})"], [i for i, _ in hits]
        if NEWS_KINDS.get(kind, NEWS_KINDS["news"]):
            where.append(NEWS_KINDS.get(kind, NEWS_KINDS["news"]))
        platforms = [x for x in ([platform] if isinstance(platform, str) else list(platform or [])) if x]
        if platforms:
            where.append("(" + " OR ".join("(' ' || n.platforms || ' ') LIKE ?" for _ in platforms) + ")")
            params.extend(f"% {x} %" for x in platforms)
        sources = [source] if isinstance(source, str) else list(source or [])
        sources = [x for x in sources if x]
        if sources:
            where.append("n.source IN (" + ",".join("?" * len(sources)) + ")")
            params.extend(sources)
        if hidden_languages():
            where.append("n.language NOT IN (" + ",".join("?" * len(hidden_languages())) + ")")
            params.extend(hidden_languages())
        found = {r["id"]: r for r in conn().execute(f"SELECT n.* FROM news n WHERE {' AND '.join(where)}", params)}
        rows = [found[i] for i, _ in hits if i in found][:limit]
        g.by_meaning = bool(rows)
        return rows, len(rows)

    def search_projects(q="", platform="", category="", sort="", include_archived=True, page=1, limit=PAGE):
        where, params, join, order = [], {}, "", SORTS.get(sort) or "p.pushed DESC"
        if q and not SORTS.get(sort) and len(matrix("project")):
            hybrid = projects_hybrid(q, platform, category, include_archived, page, limit)
            if hybrid is not None:
                return hybrid
        if q:
            params["q"] = db.fts_query(q)
            if not params["q"]:
                return [], 0
            # bm25 weights: name, description, topics, readme, platforms
            join = ("JOIN (SELECT rowid, bm25(projects_fts, 10.0, 5.0, 5.0, 1.0, 2.0) AS rank "
                    "FROM projects_fts WHERE projects_fts MATCH :q) f ON f.rowid = p.id")
            if not SORTS.get(sort):
                order = "f.rank"
        if platform:
            where.append("(' ' || p.platforms || ' ') LIKE :pl")
            params["pl"] = f"% {platform} %"
        if category:
            where.append("p.category = :cat")
            params["cat"] = category
        if not include_archived:
            where.append("p.archived = 0")
        sql_where = ("WHERE " + " AND ".join(where)) if where else ""
        total = conn().execute(f"SELECT COUNT(*) FROM projects p {join} {sql_where}", params).fetchone()[0]
        rows = conn().execute(
            f"""SELECT p.*, (SELECT COUNT(*) FROM overlaps o WHERE o.a = p.id OR o.b = p.id) AS overlap_count
                FROM projects p {join} {sql_where} ORDER BY {order} LIMIT :lim OFFSET :off""",
            {**params, "lim": limit, "off": (page - 1) * limit},
        ).fetchall()
        return rows, total

    def projects_hybrid(q, platform="", category="", include_archived=True, page=1, limit=PAGE):
        """Words (BM25) and meaning (vectors) fused by reciprocal rank; None when the query cannot be embedded."""
        vec = query_vector(q)
        fq = db.fts_query(q)
        if vec is None or not fq:
            return None
        by_words = [r[0] for r in conn().execute(
            "SELECT rowid FROM projects_fts WHERE projects_fts MATCH ? ORDER BY bm25(projects_fts, 10.0, 5.0, 5.0, 1.0, 2.0) LIMIT ?",
            (fq, CANDIDATES))]
        by_meaning = [i for i, c in matrix("project").search(vec, CANDIDATES) if c >= CLOSE - 0.2]
        candidates = list(dict.fromkeys(by_words + by_meaning))
        if not candidates:
            return [], 0
        order = [i for i, _, _ in rank_projects(candidates, vec, similarity.query_terms(q))]
        where, params = [f"p.id IN ({','.join('?' * len(order))})"], list(order)
        if platform:
            where.append("(' ' || p.platforms || ' ') LIKE ?")
            params.append(f"% {platform} %")
        if category:
            where.append("p.category = ?")
            params.append(category)
        if not include_archived:
            where.append("p.archived = 0")
        found = {r["id"]: r for r in conn().execute(
            f"""SELECT p.*, (SELECT COUNT(*) FROM overlaps o WHERE o.a = p.id OR o.b = p.id) AS overlap_count
                FROM projects p WHERE {' AND '.join(where)}""", params)}
        rows = [found[i] for i in order if i in found]
        return rows[(page - 1) * limit: page * limit], len(rows)

    def similar_by_meaning(pid, limit=8):
        """Projects closest in meaning to one project, from its stored vector."""
        m = matrix("project")
        vec = m.vector(pid) if len(m) else None
        if vec is None:
            return []
        hits = [(i, c) for i, c in m.search(vec, limit, exclude=pid) if c >= CLOSE]
        found = projects_by_id([i for i, _ in hits])
        return [{"project": found[i], "score": c} for i, c in hits if i in found]

    def search_pages(q, site_id=None, page=1, limit=PAGE, newest=False):
        fq = db.fts_query(q)
        if not fq:
            return [], 0
        where, params = "pages_fts MATCH :q AND s.status IN ('active', 'dead')", {"q": fq}
        if site_id:
            where += " AND p.site_id = :sid"
            params["sid"] = site_id
        base = f"FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid JOIN sites s ON s.id = p.site_id WHERE {where}"
        total = conn().execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        rows = conn().execute(
            f"""SELECT p.id, p.url, p.title, p.fetched, p.platforms, s.id AS site_id, s.host, s.title AS site_title,
                       s.kind, snippet(pages_fts, 1, char(2), char(3), '…', 28) AS snip
                {base} ORDER BY {"COALESCE(p.modified, p.fetched) DESC" if newest else "bm25(pages_fts, 5.0, 1.0)"}
                LIMIT :lim OFFSET :off""",
            {**params, "lim": limit, "off": (page - 1) * limit}).fetchall()
        return rows, total

    def list_sites(q="", kind="", platform="", sort="", status="active", page=1, limit=PAGE):
        where, params = ["s.status = :st"], {"st": status}
        if q:
            where.append("(s.host LIKE :like OR s.title LIKE :like OR s.description LIKE :like)")
            params["like"] = f"%{q}%"
        if kind:
            where.append("s.kind = :kind")
            params["kind"] = kind
        if platform:
            where.append("(' ' || s.platforms || ' ') LIKE :pl")
            params["pl"] = f"% {platform} %"
        sql_where = "WHERE " + " AND ".join(where)
        total = conn().execute(f"SELECT COUNT(*) FROM sites s {sql_where}", params).fetchone()[0]
        rows = conn().execute(
            f"""SELECT s.*, (SELECT COUNT(*) FROM site_links l WHERE l.dst = s.id) AS inbound
                FROM sites s {sql_where} ORDER BY {SITE_SORTS.get(sort, SITE_SORTS["linked"])} LIMIT :lim OFFSET :off""",
            {**params, "lim": limit, "off": (page - 1) * limit}).fetchall()
        return rows, total

    def projects_by_id(ids):
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return {r["id"]: r for r in conn().execute(f"SELECT * FROM projects WHERE id IN ({marks})", list(ids))}

    VERDICTS = {"same": "confirmed: same thing", "different": "not the same, says a maintainer", "builds-on": "builds on it"}
    FLAGS = {"contributors-wanted": "looking for contributors", "happy-to-merge": "happy to merge"}

    def maintains(project):
        """The signed-in visitor maintains this project: its GitHub owner (the login GitHub vouched for), or an admin."""
        u = auth.current_user()
        if not u or project is None:
            return False
        return u["admin"] or (project["forge"] == "github" and similarity.owner(project) == u["login"].lower())

    def my_projects():
        u = auth.current_user()
        if not u:
            return []
        return conn().execute("SELECT * FROM projects WHERE forge = 'github' AND LOWER(full_name) LIKE ? ORDER BY stars DESC",
                              (u["login"].lower() + "/%",)).fetchall()

    def flags_of(pid):
        return [r[0] for r in conn().execute("SELECT flag FROM project_flags WHERE project_id = ? ORDER BY flag", (pid,))]

    def overlaps_for(pid, all_of_them=False):
        """This project's neighbours from the overlaps table, each with a label (same thing, related, mirror, same
        author) and the maintainers' verdict when there is one. Pairs dismissed as "not the same" are left out,
        unless `all_of_them` (the maintainer's own view)."""
        p = conn().execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        rows = conn().execute(
            """SELECT CASE WHEN a = ? THEN b ELSE a END AS other, score, shared
               FROM overlaps WHERE a = ? OR b = ? ORDER BY score DESC""",
            (pid, pid, pid),
        ).fetchall()
        found = projects_by_id([r["other"] for r in rows])
        verdicts = similarity.verdict_map(conn())
        same, related = similarity.thresholds(conn())
        out = []
        for r in rows:
            if r["other"] not in found or p is None:
                continue
            v = verdicts.get((pid, r["other"]))
            if v == "different" and not all_of_them:
                continue
            out.append({"project": found[r["other"]], "score": r["score"], "shared": r["shared"].split(),
                        "label": VERDICTS.get(v) or similarity.label(p, found[r["other"]], r["score"], same, related),
                        "verdict": v})
        return out

    def term_idf(terms):
        """Rarity of each word among the projects' names, descriptions and topics (cached per index size)."""
        n = conn().execute("SELECT COUNT(*) FROM projects").fetchone()[0] or 1
        cache = index_cache.setdefault("idf", {})
        if cache.get("_n") != n:
            cache.clear()
            cache["_n"] = n
        out = {}
        for t in terms:
            if t not in cache:
                df = conn().execute("SELECT COUNT(*) FROM projects_fts WHERE projects_fts MATCH ?",
                                    ('{name description topics} : "' + t + '"*',)).fetchone()[0]
                cache[t] = math.log(1 + n / (1 + df))
            out[t] = cache[t]
        return out

    def rank_projects(candidates, vec, terms):
        """[(id, relevance, cosine)] best first, for project ids found by words or by meaning."""
        idf, m = term_idf(terms), matrix("project")
        found = projects_by_id(candidates)
        out = []
        for i in candidates:
            if i not in found:
                continue
            v = m.vector(i) if vec is not None and len(m) else None
            cos = float(v @ vec) if v is not None else 0.0
            p = found[i]
            cover = similarity.coverage(terms, idf, p["name"], p["description"], p["topics"], p["readme"])
            out.append((i, similarity.relevance(cos, cover, len(terms)), cos))
        return sorted(out, key=lambda x: -x[1])

    CHECK_CLOSE = 0.7       # relevance above which a project is "close to your idea"

    def check_idea(text, limit=15):
        """Closest projects to an idea: by meaning when vectors are in use, by words always (they explain the match).

        With vectors, the word ranking comes from SQLite's BM25 and the shared
        words from each hit's own text, so the web process never builds the
        TF-IDF index (hundreds of MB). Without vectors, TF-IDF does the job.
        """
        name, keywords = request.values.get("name", ""), request.values.get("keywords", "")
        vec = query_vector(" . ".join(p for p in (name, text, keywords) if p)) if len(matrix("project")) else None
        if vec is None:
            index = similarity_index()
            tf = similarity.document(name, text, keywords, "")
            hits = [(i, s, shared) for i, s, shared in index.query(tf, limit=limit)]
            g.check_strong = 0.35
        else:
            # Candidates by meaning, by all the words, and by any of them; then one relevance for all of them.
            terms = similarity.query_terms(name, text, keywords)
            candidates = [i for i, _ in matrix("project").search(vec, 40)]
            for fq in (db.fts_query(" ".join(terms)), db.fts_query_any(" ".join(terms), similarity.STOPWORDS)):
                if fq:
                    candidates += [r[0] for r in conn().execute(
                        "SELECT rowid FROM projects_fts WHERE projects_fts MATCH ? ORDER BY bm25(projects_fts, 10.0, 5.0, 5.0, 1.0, 2.0) LIMIT 40",
                        (fq,))]
            ranked = rank_projects(list(dict.fromkeys(candidates)), vec, terms)[:limit]
            query_light = similarity.light_terms(name, text, keywords, "")
            found = projects_by_id([i for i, _, _ in ranked])
            hits = [(i, rel, similarity.common_terms(
                query_light, similarity.light_terms(found[i]["name"], found[i]["description"], found[i]["topics"], found[i]["readme"])))
                for i, rel, _ in ranked if i in found]
            g.check_strong = CHECK_CLOSE
        found = projects_by_id([i for i, _, _ in hits])
        return [{"project": found[i], "score": s, "shared": shared} for i, s, shared in hits if i in found]

    # ---------------------------------------------------------------- pins
    #
    # "My Amigadex": pinned sources, platforms, sites and projects, followed topics, muted words, hidden languages,
    # and when the visitor last read their digest. Without an account it all lives in one cookie on the browser;
    # signed in, it is saved with the account too, so every browser where they sign in shows the same.

    PIN_KINDS = {"src": "source", "pf": "platform", "site": "site", "proj": "project", "wait": "addition", "thr": "thread"}
    TEXT_LISTS = {"watch": (15, 60), "mute": (30, 40)}   # followed topics, muted words: (how many, how long)
    PREF_LISTS = list(PIN_KINDS) + ["nolang"] + list(TEXT_LISTS) + ["closed"]   # nolang: languages the visitor hid;
    TIPS = ("intro", "privacy", "robots")                                                   # closed: tips they closed
    PREF_TIMES = ("seen", "last")      # seen: the digest shows what came after it; last: the visitor's last request to /my
    PER_SOURCE_CHOICES = (0, 10, 25, 50, 100, 500)   # "per": links per source in the digest; 0 = a few, 500 = all
    PIN_COOKIE, PIN_MAX, COOKIE_MAX = "amigadex", 40, 3800
    LANGUAGE_NAMES = {"en": "English", "de": "Deutsch", "fr": "Français", "cs": "Čeština", "pl": "Polski", "it": "Italiano",
                      "es": "Español", "pt": "Português", "nl": "Nederlands", "sv": "Svenska", "hu": "Magyar", "ru": "Русский"}

    def next_refresh_minutes():
        """Minutes until the next index refresh, or None when the crawl is not scheduled here (cron)."""
        hours = scheduler.hours_from_env()
        if hours <= 0:
            return None
        return max(0, int(scheduler.due_in(app.config["STORE"], hours) // 60))

    def refresh_info():
        """For the footer: how often the index refreshes, when it last did, when it next will (or that it is now)."""
        hours = scheduler.hours_from_env()
        if hours <= 0:
            return None
        if "refresh_info" not in g:
            from .__main__ import crawl_busy
            minutes = scheduler.news_minutes_from_env()
            news_done = db.get_meta(conn(), "phase:news")
            try:
                news_age = int((datetime.now(timezone.utc) - datetime.fromisoformat(news_done)).total_seconds() // 60)
            except (TypeError, ValueError):
                news_age = None
            g.refresh_info = {"hours": hours, "running": crawl_busy(app.config["STORE"]),
                              "last": db.get_meta(conn(), "phase:overlaps"), "next": next_refresh_minutes(),
                              "news_every": ("every hour" if minutes == 60 else f"every {minutes:g} minutes") if minutes > 0 else "",
                              "news_age": news_age}
        return g.refresh_info

    @app.template_filter("duration")
    def duration(minutes):
        """45 -> "45 min", 130 -> "2 h 10 min", 180 -> "3 h"."""
        minutes = max(1, int(minutes or 0))
        if minutes < 60:
            return f"{minutes} min"
        return f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")

    @app.context_processor
    def _refresh():
        return {"next_refresh": next_refresh_minutes, "refresh_info": refresh_info}

    def clean_prefs(data):
        """Whatever came from a cookie or the database, reduced to the known keys and sane sizes."""
        data = data if isinstance(data, dict) else {}
        p = {}
        for k in PREF_LISTS:
            items = data.get(k) if isinstance(data.get(k), list) else []
            p[k] = [x for x in items if isinstance(x, (str, int)) and not isinstance(x, bool)][:PIN_MAX]
        for k, (most, size) in TEXT_LISTS.items():
            out = []
            for x in p[k]:
                x = " ".join(str(x).split())[:size]
                if x and x.lower() not in (o.lower() for o in out):
                    out.append(x)
            p[k] = out[:most]
        for k in PREF_TIMES:
            p[k] = data.get(k) if isinstance(data.get(k), str) else None
        if p["last"] is None and p["seen"]:       # a cookie from before "last": its "seen" was the last visit
            p["last"] = p["seen"]
        # cd: the last day this browser was counted among "browsers with settings" (a date, the same for everyone
        # that day: it tells nothing about who). Counting it once a day needs no identifier on the server.
        cd = data.get("cd")
        p["cd"] = cd if isinstance(cd, str) and len(cd) == 10 else None
        per = data.get("per")
        p["per"] = per if per in PER_SOURCE_CHOICES and not isinstance(per, bool) else 0
        return p

    def encode_prefs(p):
        # compressed, then base64url: free of the quotes and commas cookie syntax would mangle, and small
        return "z" + base64.urlsafe_b64encode(zlib.compress(json.dumps(p, separators=(",", ":")).encode(), 9)).decode().rstrip("=")

    def decode_prefs(raw):
        if not raw:
            return {}
        try:
            body = base64.urlsafe_b64decode(raw[1:] + "=" * (-len(raw[1:]) % 4)) if raw.startswith("z") else None
            data = zlib.decompress(body) if body is not None else base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            return json.loads(data.decode())
        except (ValueError, UnicodeDecodeError, zlib.error):
            return {}

    def saved_prefs(login):
        row = conn().execute("SELECT data FROM user_prefs WHERE login = ?", (login.lower(),)).fetchone()
        if not row:
            return None
        try:
            return clean_prefs(json.loads(row[0]))
        except ValueError:
            return None

    def save_prefs(login, p, persist=True):
        conn().execute("""INSERT INTO user_prefs (login, data, updated) VALUES (?, ?, ?)
                          ON CONFLICT(login) DO UPDATE SET data = excluded.data, updated = excluded.updated""",
                       (login.lower(), json.dumps(p, separators=(",", ":")), datetime.now(timezone.utc).isoformat()))
        conn().commit()
        if persist:
            db.write_prefs_mirror(conn(), app.config["STORE"], log=lambda m: app.logger.error(m))
            persist_soon()

    def merge_prefs(account, browser):
        """Signing in on a browser: what the account had, plus what this browser's cookie had."""
        out = {k: account[k] + [x for x in browser[k] if x not in account[k]] for k in PREF_LISTS}
        out.update({k: account[k] or browser[k] for k in PREF_TIMES + ("per",)})
        return clean_prefs(out)

    persist_state = {"timer": None}

    def persist_soon(delay=30):
        """Write the working copy back to the store shortly, so a write made from the site survives a restart
        even when no crawl writes back in the meantime. Several writes within the delay make one write-back."""
        if not db.is_store(app.config["STORE"]) or persist_state["timer"] is not None:
            return
        import threading

        def run():
            persist_state["timer"] = None
            db.sync_back(app.config["STORE"], log=lambda m: print(m, flush=True))

        t = threading.Timer(delay, run)
        t.daemon = True
        persist_state["timer"] = t
        t.start()

    def prefs():
        if "prefs" not in g:
            local = clean_prefs(decode_prefs(request.cookies.get(PIN_COOKIE, "")))
            user = auth.current_user()
            if user:
                saved = saved_prefs(user["login"])
                if saved is None or not session.get("prefs_merged"):
                    # first request after signing in: this browser's settings join the account's
                    g.prefs = merge_prefs(saved, local) if saved else local
                    save_prefs(user["login"], g.prefs)
                    session["prefs_merged"] = True
                else:
                    g.prefs = saved
            else:
                g.prefs = local
                today = datetime.now(timezone.utc).date().isoformat()
                if request.cookies.get(PIN_COOKIE) and local["cd"] != today:
                    local["cd"], g.count_browser = today, True
            g.prefs_loaded = json.dumps({k: g.prefs[k] for k in PREF_LISTS + ["seen", "per"]}, sort_keys=True)
        return g.prefs

    def with_prefs(response, p):
        """Keep the settings: in the account when signed in, and in the cookie (when they fit in one)."""
        user = auth.current_user()
        if user:
            # the time of a visit alone is not worth a write-back of the whole database to the store; "mark all as
            # read" and a setting are
            changed = json.dumps({k: p[k] for k in PREF_LISTS + ["seen", "per"]}, sort_keys=True) != g.get("prefs_loaded")
            save_prefs(user["login"], p, persist=changed)
        raw = encode_prefs(p)
        if len(raw) <= COOKIE_MAX:
            # Secure over HTTPS; over plain HTTP (old Amiga browsers) a Secure cookie would never come back
            response.set_cookie(PIN_COOKIE, raw, max_age=365 * 86400, samesite="Lax",
                                httponly=True, secure=app.config["SESSION_COOKIE_SECURE"] and request.is_secure)
        return response

    def fits_in_cookie(p):
        return auth.current_user() is not None or len(encode_prefs(p)) <= COOKIE_MAX

    def pinned(kind, value):
        return value in prefs().get(kind, [])

    def languages_present():
        """The languages of the news in the index, as (code, name), most items first; cached per request."""
        if "languages" not in g:
            g.languages = [(r[0], LANGUAGE_NAMES.get(r[0], r[0])) for r in conn().execute(
                "SELECT language FROM news WHERE language != '' GROUP BY language ORDER BY COUNT(*) DESC")]
        return g.languages

    def hidden_languages():
        return [x for x in prefs()["nolang"] if isinstance(x, str)]

    def mute_query(words):
        """One FTS5 query matching any muted word or phrase in a title or a summary ("emul" mutes "emulator")."""
        parts = []
        for w in words:
            tokens = "".join(c if c.isalnum() else " " for c in w).split()
            if tokens:
                parts.append('"' + " ".join(tokens) + '"*')
        return "{title summary} : (" + " OR ".join(parts) + ")" if parts else ""

    def personal_where(params, languages=True, muted=True):
        """The visitor's own filters on the news table (alias n): hidden languages, muted words."""
        out = []
        hidden = hidden_languages() if languages else []
        if hidden:
            out.append("n.language NOT IN (" + ",".join(f":nl{i}" for i in range(len(hidden))) + ")")
            params.update({f"nl{i}": x for i, x in enumerate(hidden)})
        mq = mute_query(prefs()["mute"]) if muted else ""
        if mq:
            out.append("n.id NOT IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :mute)")
            params["mute"] = mq
        return out

    @app.context_processor
    def _pins():
        return {"pinned": pinned, "prefs": prefs, "languages_present": languages_present, "hidden_languages": hidden_languages,
                "watched": lambda q: (q or "").strip().lower() in (w.lower() for w in prefs()["watch"])}

    @app.route("/languages", methods=["POST"])
    def set_languages():
        """The language popup: what is checked stays, the rest is hidden from every list on the site."""
        shown = set(request.form.getlist("lang"))
        p = prefs()
        p["nolang"] = [code for code, _ in languages_present() if code not in shown]
        return with_prefs(back("/"), p)

    def too_big():
        return redirect(url_for("my_page", error="That is more than a cookie can hold. Sign in with GitHub to keep "
                                                 "more: your settings are then saved with your account."))

    @app.route("/pin", methods=["POST"])
    def pin():
        kind, value = request.form.get("kind", ""), request.form.get("value", "").strip()
        if kind not in PIN_KINDS or not value or len(value) > (500 if kind == "thr" else 200):
            abort(400)
        if kind in ("site", "proj"):
            if not value.isdigit():
                abort(400)
            value = int(value)
        p = prefs()
        items = p[kind]
        if value in items:
            items.remove(value)
        elif len(items) < PIN_MAX:
            items.append(value)
            if not fits_in_cookie(p):
                return too_big()
        return with_prefs(back(url_for("my_page")), p)

    def edit_text_list(key, anchor):
        """Add (field `q`) or remove (field `remove`) a followed topic or a muted word."""
        p = prefs()
        most, size = TEXT_LISTS[key]
        remove = request.form.get("remove", "").strip().lower()
        if remove:
            p[key] = [x for x in p[key] if x.lower() != remove]
        else:
            q = " ".join(request.form.get("q", "").split())[:size]
            if len(q) < 2:
                return redirect(url_for("my_page", error="Type at least two letters.") + anchor)
            if q.lower() not in (x.lower() for x in p[key]):
                if len(p[key]) >= most:
                    return redirect(url_for("my_page", error=f"{most} at most: remove one first.") + anchor)
                p[key].append(q)
                if not fits_in_cookie(p):
                    return too_big()
        return with_prefs(back(url_for("my_page") + anchor), p)

    @app.route("/my/watch", methods=["POST"])
    def my_watch():
        return edit_text_list("watch", "#topics")

    @app.route("/my/mute", methods=["POST"])
    def my_mute():
        return edit_text_list("mute", "#muted")

    @app.route("/my/read", methods=["POST"])
    def my_read():
        """Mark all as read: "unread" starts again from now. Back to the unread view, where that shows."""
        p = prefs()
        p["seen"] = p["last"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        return with_prefs(redirect(url_for("my_page")), p)

    @app.route("/my/per", methods=["POST"])
    def my_per():
        """How many links each source shows in the digest: a few, or a long list to scan in one go."""
        p = prefs()
        try:
            per = int(request.form.get("per", "0"))
        except ValueError:
            abort(400)
        if per not in PER_SOURCE_CHOICES:
            abort(400)
        p["per"] = per
        return with_prefs(back(url_for("my_page")), p)

    @app.route("/my/add", methods=["POST"])
    def my_add():
        """A source given by hand: indexed for everyone through the submission queue, pinned for this visitor."""
        p = prefs()
        try:
            added = submit.add(conn(), request.form.get("url", ""), "added from Your index", "", config_news_feeds())
        except submit.SubmissionError as exc:
            return with_prefs(redirect(url_for("my_page", error=str(exc)) + "#add"), p)
        persist_soon()
        if isinstance(added, dict) and added.get("pin"):
            kind, value = added["pin"]
            if value not in p[kind] and len(p[kind]) < PIN_MAX:
                p[kind].append(value)
            return with_prefs(redirect(url_for("my_page", added=added["message"]) + "#add"), p)
        url = added["url"]
        if url not in p["wait"] and len(p["wait"]) < 20:
            p["wait"].append(url)
        return with_prefs(redirect(url_for("my_page") + "#add"), p)

    def additions(p):
        """Each address the visitor added, with where it stands; an indexed one becomes a pin and leaves the list."""
        out = []
        for url in list(p["wait"]):
            sub = conn().execute("SELECT * FROM submissions WHERE url = ?", (url,)).fetchone()
            kind = submit.classify(url)[0] if sub is None else sub["kind"]
            have = submit.known(conn(), kind, url, config_news_feeds())
            if have and have.get("pin"):
                k, v = have["pin"]
                if v not in p[k] and len(p[k]) < PIN_MAX:
                    p[k].append(v)
                p["wait"].remove(url)
                out.append({"url": url, "kind": kind, "state": "indexed", "message": have["message"] + " Pinned for you.", "link": have["link"]})
            elif have and have.get("status") == "failed":
                out.append({"url": url, "kind": kind, "state": "rejected", "message": have["message"], "link": have["link"]})
            elif sub is None:
                p["wait"].remove(url)
                out.append({"url": url, "kind": kind, "state": "gone", "message": "No longer in the queue."})
            elif sub["status"] == "pending":
                out.append({"url": url, "kind": kind, "state": "pending",
                            "message": sub["message"] or "Waiting for the next index refresh."})
            elif sub["status"] == "rejected":
                out.append({"url": url, "kind": kind, "state": "rejected", "message": sub["message"]})
            else:
                # accepted, but not yet something to pin: a site in the crawl queue, a repo being indexed
                out.append({"url": url, "kind": kind, "state": "accepted", "message": sub["message"]})
        return out

    WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
    # The digest shows a few items per source, never a few items in all: a busy forum (EAB reads 43 boards) must not
    # push the quieter ones (AROSWorld, PPA) off the page. Each source says how many more it has.
    DIGEST_PER_SOURCE = {"": 6, "blogs": 4, "discussions": 8, "releases": 4}

    # When an item reached the reader, for "unread" and the time windows: the moment Amigadex first saw it, or its
    # date when that is later (a forum thread with a new reply). A site can publish an item hours after the date it
    # carries (amiga-news.de's English feed dates a story from the German original): by its date alone it would
    # already count as read. Items far older than their first sight (a new source's back catalogue) keep their date.
    ARRIVED = """(CASE WHEN COALESCE(n.published, '') = '' THEN n.fetched
                       WHEN n.published >= n.fetched THEN n.published
                       WHEN julianday(n.fetched) - julianday(n.published) > 2 THEN n.published
                       ELSE n.fetched END)"""

    def reading_window(p, now):
        """Where "unread" starts: the moment of the last "Mark all as read", and nothing else. Coming back, reloading
        or looking at "last 24 h" never moves it. Before the first "Mark all as read": the week before the first visit."""
        def parse(x):
            try:
                return datetime.fromisoformat(x) if x else None
            except ValueError:
                return None
        p["last"] = now.isoformat()
        seen = parse(p["seen"])
        if seen is None:
            seen = now - timedelta(days=7)
            p["seen"] = seen.isoformat()
        return seen

    def cap_per_source(rows, most):
        """At most `most` items per source, in the given order: one busy feed (Aminet) must not hide the others."""
        seen, out = {}, []
        for r in rows:
            if seen.get(r["source"], 0) < most:
                seen[r["source"]] = seen.get(r["source"], 0) + 1
                out.append(r)
        return out

    def latest_releases(per_source=3, sources=6):
        """For the home page: the newest releases, a few per source, the source with the newest first."""
        params = {}
        where = ["n.kind = 'releases'"] + personal_where(params)
        rows = conn().execute(f"""SELECT n.* FROM news n WHERE {' AND '.join(where)}
                                  ORDER BY COALESCE(n.published, n.fetched) DESC LIMIT 400""", params).fetchall()
        groups = by_source(cap_per_source(rows, per_source))
        return groups[:sources]

    def digest_news(p, since, kind):
        """News items of one kind since `since`, from the pinned sources or about the pinned platforms (either one),
        grouped by source, the newest few of each (DIGEST_PER_SOURCE, or the visitor's "per"); every group carries its
        full count in `total`.
        Nothing pinned: every source, which makes a useful first page. Releases: only from pinned sources."""
        params = {"since": since, "kind": kind, "per": p.get("per") or DIGEST_PER_SOURCE.get(kind, 6)}
        where = ["n.kind = :kind", f"{ARRIVED} > :since"]
        either = []
        if p["src"]:
            either.append("n.source IN (" + ",".join(f":s{i}" for i in range(len(p["src"]))) + ")")
            params.update({f"s{i}": x for i, x in enumerate(p["src"])})
        if p["pf"] and kind != "releases":
            either.append("(" + " OR ".join(f"(' ' || n.platforms || ' ') LIKE :pf{i}" for i in range(len(p["pf"]))) + ")")
            params.update({f"pf{i}": f"% {x} %" for i, x in enumerate(p["pf"])})
        if either:
            where.append("(" + " OR ".join(either) + ")")
        where += personal_where(params)
        rows = conn().execute(
            f"""SELECT * FROM (SELECT n.*, {ARRIVED} AS arrived, ROW_NUMBER() OVER (PARTITION BY n.source
                                                             ORDER BY COALESCE(n.published, n.fetched) DESC) AS rank_in_source,
                                      COUNT(*) OVER (PARTITION BY n.source) AS source_total
                               FROM news n WHERE {' AND '.join(where)})
                WHERE rank_in_source <= :per""", params).fetchall()
        groups = by_source(rows)
        for grp in groups:
            grp["total"] = grp["items"][0]["source_total"]
        return groups, sum(grp["total"] for grp in groups)

    def by_source(rows):
        """Items grouped by source, the source with the latest item first, newest first within each."""
        groups = {}
        for n in rows:
            groups.setdefault(n["source"], []).append(n)
        out = [{"source": src, "items": sorted(items, key=lambda n: n["published"] or n["fetched"], reverse=True)}
               for src, items in groups.items()]
        return sorted(out, key=lambda grp: grp["items"][0]["published"] or grp["items"][0]["fetched"], reverse=True)

    @app.route("/my/close", methods=["POST"])
    def my_close():
        """Close a tip of the page for good (this visitor's settings remember it)."""
        tip = request.form.get("tip", "")
        if tip not in TIPS:
            abort(400)
        p = prefs()
        if tip not in p["closed"]:
            p["closed"].append(tip)
        return with_prefs(back(url_for("my_page")), p)

    def by_day(rows):
        days = []
        for n in rows:
            day = (n["published"] or n["fetched"])[:10]
            if not days or days[-1]["day"] != day:
                days.append({"day": day, "news": []})
            days[-1]["news"].append(n)
        return days

    def topic_digest(q, since):
        """What is new about one followed topic: news, forum threads and releases that match it, and projects
        that match it by name, description or topics and were created or pushed since."""
        fq = db.fts_query(q)
        if not fq:
            return {"q": q, "news": [], "n_news": 0, "projects": [], "n_projects": 0}
        params = {"q": fq, "since": since}
        where = ["n.id IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :q)",
                 f"{ARRIVED} > :since"] + personal_where(params)
        sql_where = " AND ".join(where)
        n_news = conn().execute(f"SELECT COUNT(*) FROM news n WHERE {sql_where}", params).fetchone()[0]
        news_rows = conn().execute(f"""SELECT n.* FROM news n WHERE {sql_where}
                                       ORDER BY COALESCE(n.published, n.fetched) DESC LIMIT 6""", params).fetchall()
        pq = {"pq": "{name description topics} : (" + fq + ")", "since": since}
        pwhere = """p.id IN (SELECT rowid FROM projects_fts WHERE projects_fts MATCH :pq) AND p.archived = 0
                    AND (p.created > :since OR p.pushed > :since)"""
        n_projects = conn().execute(f"SELECT COUNT(*) FROM projects p WHERE {pwhere}", pq).fetchone()[0]
        project_rows = conn().execute(f"""SELECT p.*, (p.created > :since) AS is_new FROM projects p WHERE {pwhere}
                                          ORDER BY p.pushed DESC LIMIT 4""", pq).fetchall()
        return {"q": q, "news": news_rows, "n_news": n_news, "projects": project_rows, "n_projects": n_projects}

    def sources_by_kind():
        """Every source, grouped as the digest shows them: news sites, forums, release feeds."""
        groups = {"": [], "blogs": [], "discussions": [], "releases": []}
        known = set()
        for name, kind in conn().execute("SELECT source, MIN(kind) FROM news GROUP BY source ORDER BY source COLLATE NOCASE"):
            groups.get(kind, groups[""]).append(name)
            known.add(name)
        # a pin must always be visible, to be removable: a source added by hand may have no item of its own yet
        waiting = [x for x in prefs()["src"] if x not in known]
        return [("News sites", groups[""]), ("Blogs", groups["blogs"]), ("Forums", groups["discussions"]), ("Releases", groups["releases"]),
                ("Pinned, nothing indexed under this name yet", waiting)]

    @app.route("/my")
    def my_page():
        """The visitor's digest: what is new since their last visit, from what they pinned and follow."""
        p = prefs()
        added_now = additions(p)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        window = request.args.get("since", "")
        unread_dt = reading_window(p, now)
        since_dt = now - WINDOWS[window] if window in WINDOWS else unread_dt    # a time window ignores "read"
        since, unread_since = since_dt.isoformat(), unread_dt.isoformat()
        news_groups, n_news = digest_news(p, since, "")
        blog_groups, n_blogs = digest_news(p, since, "blogs")
        thread_groups, n_threads = digest_news(p, since, "discussions")
        release_groups, n_releases = digest_news(p, since, "releases")
        topics = [topic_digest(q, since) for q in p["watch"]]
        threads = []
        if p["thr"]:
            # A pin holds the thread's key: its URL, or "title:..." for forums whose links name a post, not the thread
            # (each new reply has another URL; the title stays).
            found = {r["url"]: r for r in conn().execute(
                f"SELECT n.*, {ARRIVED} AS arrived FROM news n WHERE n.url IN ({','.join('?' * len(p['thr']))})", p["thr"])}
            for key in (k for k in p["thr"] if k.startswith("title:")):
                for r in conn().execute(f"""SELECT n.*, {ARRIVED} AS arrived FROM news n WHERE n.kind = 'discussions'
                                            AND n.title LIKE ? ORDER BY n.published DESC""", (f"%{key[6:]}%",)):
                    if news.thread_key(r["url"], r["title"]) == key:
                        found[key] = r
                        break
            threads = sorted(({"url": u, "row": found.get(u)} for u in p["thr"]),
                             key=lambda t: (t["row"] is not None, t["row"]["published"] or "" if t["row"] else ""), reverse=True)
        # A pinned blog with nothing unread still shows its latest post: blogs write rarely, and an empty section
        # would look as if the pin did nothing.
        shown = {grp["source"] for grp in blog_groups}
        quiet_blogs = [r for r in (conn().execute(
            """SELECT * FROM news WHERE kind = 'blogs' AND source = ? ORDER BY COALESCE(published, fetched) DESC LIMIT 1""",
            (src,)).fetchone() for src in p["src"] if src not in shown) if r is not None]
        sites_rows = projects_rows = []
        if p["site"]:
            marks = ",".join("?" * len(p["site"]))
            sites_rows = conn().execute(
                f"""SELECT s.id, s.host, s.title, s.kind, s.status,
                           (SELECT COUNT(*) FROM pages pg WHERE pg.site_id = s.id AND pg.fetched > ?) AS fresh
                    FROM sites s WHERE s.id IN ({marks})""", [since, *p["site"]]).fetchall()
        if p["proj"]:
            marks = ",".join("?" * len(p["proj"]))
            projects_rows = conn().execute(
                f"""SELECT p.*, (p.pushed > ?) AS fresh,
                           (SELECT COUNT(*) FROM overlaps o WHERE o.a = p.id OR o.b = p.id) AS overlap_count
                    FROM projects p WHERE p.id IN ({marks}) ORDER BY p.pushed DESC""", [since, *p["proj"]]).fetchall()
        muted_today = 0
        if p["mute"]:
            params = {"since": since, "mute": mute_query(p["mute"])}
            muted_today = conn().execute(
                f"""SELECT COUNT(*) FROM news n WHERE {ARRIVED} > :since
                   AND n.id IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :mute)""", params).fetchone()[0]
        feed_args = [("source", x) for x in p["src"]] + [("platform", x) for x in p["pf"]] + [("mute", x) for x in p["mute"]]
        if p["src"] and p["pf"]:
            feed_args.append(("either", "1"))
        resp = make_response(render_template(
            "my.html", p=p, since=since, unread_since=unread_since, window=window, news_groups=news_groups, n_news=n_news,
            blog_groups=blog_groups, n_blogs=n_blogs, quiet_blogs=quiet_blogs, pinned_threads=threads, thread_groups=thread_groups, n_threads=n_threads, release_groups=release_groups, n_releases=n_releases,
            topics=topics, sites=sites_rows, projects=projects_rows, groups=sources_by_kind(), muted_today=muted_today,
            feed_url=url_for("news_feed", fmt="atom") + "?" + urlencode([("kind", "all")] + feed_args),
            additions=added_now, error=request.args.get("error"), added=request.args.get("added"),
            pinned_nothing=not (p["src"] or p["pf"]), per_choices=PER_SOURCE_CHOICES))
        return with_prefs(resp, p)

    # --------------------------------------------------------------- pages

    def families_count():
        """How many families the overlaps page shows, computed once per overlaps table."""
        stamp = tuple(conn().execute("SELECT COUNT(*), MAX(rowid) FROM overlaps").fetchone())
        if index_cache.get("families_stamp") != stamp:
            ids = {r[0] for r in conn().execute("SELECT a FROM overlaps UNION SELECT b FROM overlaps")}
            index_cache["families"] = len(similarity.families(conn(), projects_by_id(ids), limit=10000))
            index_cache["families_stamp"] = stamp
        return index_cache["families"]

    @app.route("/")
    def home():
        latest, _ = search_news(limit=12)
        active, _ = search_projects(sort="recent", include_archived=False, limit=10)
        stats = conn().execute(
            """SELECT (SELECT COUNT(*) FROM news WHERE kind = '') AS news, (SELECT COUNT(*) FROM projects) AS projects,
                      (SELECT COUNT(*) FROM news WHERE kind = 'releases') AS releases,
                      (SELECT COUNT(*) FROM news WHERE kind = 'discussions') AS discussions,
                      (SELECT COUNT(*) FROM overlaps) AS overlaps,
                      (SELECT COUNT(DISTINCT source) FROM news WHERE kind = '') AS sources,
                      (SELECT COUNT(*) FROM sites WHERE status = 'active') AS sites,
                      (SELECT COUNT(*) FROM pages) AS pages""").fetchone()
        fresh, _ = list_sites(sort="new", limit=6)
        # The forums with the latest replies, two threads per forum at most: one busy forum must not fill the panel.
        recent, _ = search_news(limit=60, kind="discussions", by_date=True)
        per, talk = {}, []
        for n in recent:
            if per.get(n["source"], 0) < 2:
                per[n["source"]] = per.get(n["source"], 0) + 1
                talk.append(n)
            if len(talk) == 10:
                break
        talk.sort(key=lambda n: n["published"] or n["fetched"], reverse=True)
        return render_template("home.html", latest=latest, active=active, stats=stats, fresh=fresh, families=families_count(), talk=talk,
                               releases=latest_releases())

    @app.route("/search")
    def search():
        q = request.args.get("q", "").strip()
        sort = request.args.get("sort") if request.args.get("sort") in SEARCH_SORTS else "relevance"
        newest = sort == "newest"
        news_rows, news_total = search_news(q, limit=8, by_date=newest, kind="reading") if q else ([], 0)
        proj_rows, proj_total = search_projects(q, sort={"newest": "recent", "stars": "stars"}.get(sort, ""), limit=8) if q else ([], 0)
        web_rows, web_total = search_pages(q, limit=8, newest=newest) if q else ([], 0)
        if q and not (news_total or proj_total or web_total):
            g.usage_note = "no result"                 # how often a search finds nothing; never what was searched
        return render_template("search.html", q=q, news=news_rows, news_total=news_total, by_meaning=g.get("by_meaning"),
                               projects=proj_rows, projects_total=proj_total, web=web_rows, web_total=web_total,
                               sort=sort, sorts=SEARCH_SORTS)

    @app.route("/web")
    def web_page():
        q = request.args.get("q", "").strip()
        page = page_arg()
        rows, total = search_pages(q, page=page) if q else ([], 0)
        return render_template("web.html", q=q, rows=rows, total=total, page=page, pages=-(-total // PAGE),
                               args=request.args)

    @app.route("/sites")
    def sites_page():
        a = request.args
        page = page_arg()
        status = a.get("status", "active") if a.get("status") in ("active", "dead") else "active"
        rows, total = list_sites(a.get("q", "").strip(), a.get("kind", ""), a.get("platform", ""), a.get("sort", ""),
                                 status, page)
        counts = dict(conn().execute("SELECT kind, COUNT(*) FROM sites WHERE status='active' GROUP BY kind").fetchall())
        return render_template("sites.html", rows=rows, total=total, page=page, pages=-(-total // PAGE), args=a,
                               kinds=SITE_KINDS, counts=counts, sorts=list(SITE_SORTS))

    @app.route("/sites/<int:sid>")
    def site_page(sid):
        site = conn().execute("SELECT * FROM sites WHERE id = ? AND status IN ('active', 'dead')", (sid,)).fetchone()
        if site is None:
            abort(404)
        q = request.args.get("q", "").strip()
        found, found_total = search_pages(q, site_id=sid, limit=50) if q else ([], 0)
        recent = conn().execute("SELECT url, title FROM pages WHERE site_id = ? ORDER BY fetched DESC, id LIMIT 15",
                                (sid,)).fetchall()
        linked = """SELECT s.id, s.host, s.title, s.kind, s.status, l.count FROM site_links l JOIN sites s ON s.id = l.{0}
                    WHERE l.{1} = ? AND s.status IN ('active', 'dead') ORDER BY l.count DESC LIMIT 30"""
        inbound = conn().execute(linked.format("src", "dst"), (sid,)).fetchall()
        outbound = conn().execute(linked.format("dst", "src"), (sid,)).fetchall()
        via = conn().execute("SELECT id, host, title FROM sites WHERE id = ?", (site["discovered_by"],)).fetchone() \
            if site["discovered_by"] else None
        projects = conn().execute(
            "SELECT id, full_name FROM projects WHERE homepage LIKE ? OR homepage LIKE ? LIMIT 20",
            (f"%://{site['host']}%", f"%://www.{site['host']}%")).fetchall()
        return render_template("site.html", site=site, q=q, found=found, found_total=found_total, recent=recent,
                               inbound=inbound, outbound=outbound, via=via, projects=projects)

    def config_news_feeds():
        try:
            return load_sources().get("news", [])
        except OSError:
            return []

    @app.route("/submit", methods=["GET", "POST"])
    def submit_page():
        error = added = None
        form = request.form if request.method == "POST" else {}
        if request.method == "POST" and not form.get("website"):      # the hidden field catches simple bots
            try:
                added = submit.add(conn(), form.get("url", ""), form.get("note", ""),
                                   request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
                                   config_news_feeds())
                form = {}
            except submit.SubmissionError as exc:
                error = str(exc)
        return render_template("submit.html", form=form, error=error, added=added, rows=submit.recent(conn()))

    def contact_form_token():
        from itsdangerous import URLSafeTimedSerializer
        return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="amigadex-contact").dumps(int(time.time()))

    def contact_form_ok(form):
        """Spam bots post at once, from no page, with links: a person reads the page first (4 s at least, a day at
        most) and rarely sends more than two links."""
        from itsdangerous import BadSignature, URLSafeTimedSerializer
        try:
            shown = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="amigadex-contact").loads(
                form.get("t", ""), max_age=86400)
        except (BadSignature, TypeError, ValueError):
            return False
        if time.time() - shown < 4:
            return False
        body = (form.get("message") or "").lower()
        return body.count("http://") + body.count("https://") + body.count("www.") <= 2

    @app.route("/contact", methods=["GET", "POST"])
    def contact_page():
        """Write to the people behind Amigadex: the message waits on the admin page."""
        error, form = None, request.form if request.method == "POST" else {}
        if request.method == "POST":
            if form.get("website") or not contact_form_ok(form):   # a bot: pretend all went well, keep nothing
                return redirect(url_for("contact_page", sent=1))
            try:
                contact.add(conn(), form, request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip())
                persist_soon()
                return redirect(url_for("contact_page", sent=1))
            except contact.ContactError as exc:
                error = str(exc)
        return render_template("contact.html", form=form, error=error, form_token=contact_form_token(), sent=request.args.get("sent"), topics=contact.TOPICS,
                               topic=request.args.get("topic", ""), page=came_from())

    def came_from():
        """The page of this site the visitor wrote from (a bug report needs it); a referrer elsewhere is not kept."""
        ref = urlsplit(request.referrer or "")
        if ref.netloc != request.host or ref.path == url_for("contact_page"):
            return ""
        return ref.path + (f"?{ref.query}" if ref.query else "")

    @app.route("/account")
    def account_page():
        if not auth.current_user():
            return redirect(url_for("login", next="/account")) if auth.enabled() else abort(404)
        p = prefs()
        counts = {"pins": sum(len(p[k]) for k in ("src", "pf", "site", "proj")), "topics": len(p["watch"]),
                  "muted": len(p["mute"]), "languages": len(p["nolang"])}
        return render_template("account.html", mine=my_projects(), counts=counts, forgotten=request.args.get("forgotten"))

    @app.route("/account/forget", methods=["POST"])
    def forget_settings():
        """Delete the "Your index" settings saved with the account; this browser's cookie is cleared too."""
        user = auth.current_user()
        if not user:
            abort(403)
        auth.check_csrf()
        conn().execute("DELETE FROM user_prefs WHERE login = ?", (user["login"].lower(),))
        conn().commit()
        db.write_prefs_mirror(conn(), app.config["STORE"], deleted=user["login"].lower(), log=lambda m: app.logger.error(m))
        persist_soon()
        session.pop("prefs_merged", None)
        resp = redirect(url_for("account_page", forgotten="1"))
        resp.delete_cookie(PIN_COOKIE)
        g.pop("prefs", None)
        return resp

    @app.route("/favicon.ico")
    def favicon():
        return redirect(url_for("static", filename="favicon.svg"), code=301)

    @app.route("/feeds")
    def feeds_page():
        return render_template("feeds.html", base=public_base())

    # ------------------------------------------------------- link and embed
    #
    # For other sites: a page that lists the ways (links, a badge, a search box, the browser's search bar, a news
    # widget, feeds, the JSON API), and what they need. The widget, the badge, the feeds and the API can be used from
    # any site: they answer with CORS "*" and the widget may be framed. None of them reads or sets a cookie.

    OPEN_TO_ALL = ("embed_news", "badge", "opensearch", "news_feed", "projects_feed", "sites_feed", "health_feed")
    EMBED_KINDS = {"news": "News", "blogs": "Blog posts", "discussions": "Forum threads", "releases": "Releases", "all": "Everything"}

    @app.after_request
    def open_to_other_sites(response):
        endpoint = request.endpoint or ""
        if request.method in ("GET", "HEAD") and (endpoint in OPEN_TO_ALL or (endpoint.startswith("api_") and endpoint != "api_run")):
            response.headers["Access-Control-Allow-Origin"] = "*"
        if endpoint == "embed_news":
            response.headers["Content-Security-Policy"] = "frame-ancestors *"
        else:
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")   # the rest of the site is not to be framed
        return response

    @app.route("/embed")
    def embed_page():
        return render_template("embed.html", base=public_base(), kinds=EMBED_KINDS,
                               platforms=PLATFORM_LABELS)

    @app.route("/embed/news")
    def embed_news():
        """The news widget: a small page another site frames. No cookie, no script, links open the original site."""
        a = request.args
        kind = a.get("kind") if a.get("kind") in EMBED_KINDS else "news"
        try:
            n = min(max(int(a.get("n", 10)), 1), 30)
        except ValueError:
            n = 10
        platform = a.get("platform", "") if a.get("platform", "") in PLATFORM_LABELS else ""
        rows, _ = search_news(a.get("q", "").strip()[:80], platform, a.get("source", "")[:80], 1, n, kind=kind,
                              language=a.get("language", "")[:5], by_date=True, personal=False, muted=False)
        theme = a.get("theme") if a.get("theme") in ("light", "dark") else ""
        page = {k: v for k, v in {"kind": kind if kind != "news" else "", "platform": platform,
                                  "source": a.get("source", ""), "q": a.get("q", "")}.items() if v}
        resp = make_response(render_template(
            "embed_news.html", rows=rows, theme=theme, kind=kind, title=a.get("title", "").strip()[:60] or
            " · ".join(x for x in (EMBED_KINDS[kind] if kind != "news" else "Amiga news", PLATFORM_LABELS.get(platform, ""),
                                   a.get("source", "")) if x),
            more=public_base() + url_for("news_page", **page)))
        resp.headers["Cache-Control"] = "public, max-age=900"
        return resp

    @app.route("/badge.svg")
    def badge():
        """A badge for a site or a README: "search the Amiga world" by default, "listed on" with ?style=listed."""
        right = "listed" if request.args.get("style") == "listed" else "search the Amiga world"
        body = render_template("badge.svg", right=right, right_w=46 if right == "listed" else 138)
        return app.response_class(body, content_type="image/svg+xml; charset=utf-8",
                                  headers={"Cache-Control": "public, max-age=86400"})

    @app.route("/robots.txt")
    def robots_txt():
        """Search engines index the pages, not every search, filter and sort a crawler can combine: those cost the
        site work, fill the usage counts and help no one."""
        body = "\n".join([
            "User-agent: *",
            "Disallow: /search", "Disallow: /check", "Disallow: /web", "Disallow: /api/", "Disallow: /my",
            "Disallow: /admin", "Disallow: /move-settings", "Disallow: /embed/", "Disallow: /contact",
            "Disallow: /*?*q=", "Disallow: /*?*sort=", "Disallow: /*?*page=", "Disallow: /*?*platform=",
            "Disallow: /*?*source=", "Disallow: /*?*kind=", "Disallow: /*?*category=", "Disallow: /*?*language=",
            ""])
        return app.response_class(body, content_type="text/plain; charset=utf-8",
                                  headers={"Cache-Control": "public, max-age=86400"})

    @app.route("/opensearch.xml")
    def opensearch():
        """Lets a browser add Amigadex to its search engines (the address bar then searches here)."""
        body = render_template("opensearch.xml", base=public_base())
        return app.response_class(body, content_type="application/opensearchdescription+xml; charset=utf-8",
                                  headers={"Cache-Control": "public, max-age=86400"})

    @app.route("/bot")
    def bot_page():
        """About the crawler, and why the index fills up slowly ("Where is the rest?"), with today's numbers."""
        cfg = load_sources().get("sites", {})
        n = conn().execute("""SELECT (SELECT COUNT(*) FROM sites WHERE status = 'active') AS active,
                                     (SELECT COUNT(*) FROM sites WHERE status = 'candidate') AS waiting,
                                     (SELECT COUNT(*) FROM sites WHERE status = 'active' AND pages = 0) AS unread,
                                     (SELECT COUNT(*) FROM pages) AS pages""").fetchone()
        pace = dict(n) | {"max_pages": int(cfg.get("max_pages", 40)), "delay": float(cfg.get("delay", 2.0)),
                          "recrawl_days": int(cfg.get("recrawl_days", 7)), "sites_per_run": int(cfg.get("sites_per_run", 40)),
                          "minutes": int(cfg.get("minutes_per_run", 45)), "hours": scheduler.hours_from_env() or 3}
        pace["hours"] = int(pace["hours"]) if pace["hours"] == int(pace["hours"]) else pace["hours"]
        return render_template("bot.html", pace=pace)

    @app.route("/news")
    def news_page():
        a = request.args
        page = page_arg()
        kind = a.get("kind") if a.get("kind") in NEWS_KINDS else "news"
        unmuted = a.get("unmuted") == "1"
        # platform, source and language may each be chosen several times (English and German, AROS and MorphOS)
        chosen = {k: [x for x in a.getlist(k) if x][:40] for k in ("platform", "source", "language")}
        pinned_only = a.get("pinned") == "1"
        sources_wanted = chosen["source"]
        if pinned_only:                                # only the visitor's pinned sources (and of them, the ticked)
            pins = [x for x in prefs()["src"] if isinstance(x, str)]
            sources_wanted = [x for x in (sources_wanted or pins) if x in pins] or ["\x00none"]
        query = (a.get("q", "").strip(), chosen["platform"], sources_wanted)
        newest = a.get("sort") == "newest"
        rows, total = search_news(*query, page, kind=kind, language=chosen["language"], muted=not unmuted, by_date=newest)
        muted = 0
        if prefs()["mute"] and not unmuted and not g.get("by_meaning"):
            muted = search_news(*query, 1, 1, kind=kind, language=chosen["language"], muted=False)[1] - total
        sources = [r[0] for r in conn().execute("SELECT DISTINCT source FROM news WHERE kind = ? ORDER BY source COLLATE NOCASE",
                                                 ({"releases": "releases", "discussions": "discussions", "blogs": "blogs"}.get(kind, ""),))]
        languages = sorted((r[0] for r in conn().execute("SELECT DISTINCT language FROM news WHERE language != ''")),
                           key=lambda code: LANGUAGE_NAMES.get(code, code).lower())
        # the filters as they go back into links: one value as a string, several as a list (repeated in the URL)
        args = {k: (v[0] if len(v) == 1 else v) for k, v in ((k, [x for x in vs if x]) for k, vs in a.lists()) if v}
        return render_template("news.html", rows=rows, total=total, page=page, pages=-(-total // PAGE),
                               sources=sources, languages=languages, args=args, chosen=chosen, by_meaning=g.get("by_meaning"),
                               kind=kind, muted=muted, unmuted=unmuted, sort="newest" if newest else "relevance",
                               pinned_only=pinned_only, pinned_count=len(prefs()["src"]),
                               sorts={"relevance": "most relevant", "newest": "newest"},
                               source_card=source_info(chosen["source"][0]) if len(chosen["source"]) == 1 else None,
                               language_names=LANGUAGE_NAMES)

    def address_parts(text):
        """(host without www., path without the trailing slash) of an address someone typed, with or without
        https://; None when it does not look like one."""
        text = text.strip()
        if not text or any(ch.isspace() for ch in text) or "." not in text:
            return None
        parts = urlsplit(text if "://" in text else "https://" + text)
        host = (parts.hostname or "").removeprefix("www.")
        return (host, parts.path.rstrip("/")) if "." in host else None

    def blog_at(text):
        """The blog an address belongs to (its site, its feed or one of its posts), or None."""
        where = address_parts(text)
        if not where:
            return None
        host, path = where
        best = None
        for s in config_news_feeds() + submit.feed_sources(conn()):
            if s.get("kind") != "blogs":
                continue
            for url in (s.get("site", ""), s.get("feed", "")):
                at = address_parts(url)
                if at and at[0] == host and (path + "/").startswith(at[1] + "/") and (not best or len(at[1]) > best[0]):
                    best = (len(at[1]), s["name"])
        if best:
            return best[1]
        like = host.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        names = {r[0] for r in conn().execute(
            """SELECT DISTINCT source FROM news WHERE kind = 'blogs' AND (url LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\')""",
            (f"%://{like}/%", f"%://www.{like}/%"))}
        return names.pop() if len(names) == 1 else None

    @app.route("/blogs")
    def blogs_page():
        """Blog posts as a blog reader shows them: a picture, the title, the first lines, a link to the post."""
        a = request.args
        blog = blog_at(a.get("q", "")) if not a.get("source") else None
        if blog:                                      # the address of a blog: that blog, chosen in the list
            return redirect(url_for("blogs_page", source=blog))
        page = page_arg()
        rows, total = search_news(a.get("q", "").strip(), "", a.get("source", ""), page, kind="blogs", by_date=True)
        blogs = conn().execute(
            """SELECT source, COUNT(*) AS n, MAX(COALESCE(published, fetched)) AS last FROM news WHERE kind = 'blogs'
               GROUP BY source ORDER BY source COLLATE NOCASE""").fetchall()
        sites = {s["name"]: s.get("site", "") for s in config_news_feeds() if s.get("kind") == "blogs"}
        return render_template("blogs.html", rows=rows, total=total, page=page, pages=-(-total // PAGE),
                               args={k: v for k, v in a.items() if k in ("q", "source")},
                               blogs=blogs, sites=sites)

    def source_info(name):
        """What a reader wants to know about one news source: where it comes from, how long Amigadex has read it,
        what arrived lately, and the last reads of its feed (answers "did it work at 7 this morning?")."""
        cfg = next((s for s in config_news_feeds() + submit.feed_sources(conn()) if s.get("name") == name), None)
        stats = conn().execute(
            f"""SELECT COUNT(*) AS items, MIN(fetched) AS first, MAX({ARRIVED}) AS last_arrived,
                       SUM({ARRIVED} > :week) AS week FROM news n WHERE source = :name""",
            {"name": name, "week": (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()}).fetchone()
        if not cfg and not stats["items"]:
            return None
        latest = conn().execute(f"SELECT title, url, {ARRIVED} AS arrived FROM news n WHERE source = ? ORDER BY arrived DESC LIMIT 1",
                                (name,)).fetchone()
        runs = conn().execute("""SELECT started, ok, items, message FROM crawl_log WHERE kind = 'news' AND source = ?
                                 ORDER BY started DESC, id DESC LIMIT 8""", (name,)).fetchall()
        minutes = scheduler.news_minutes_from_env()
        return {"name": name, "site": (cfg or {}).get("site", ""), "feed": (cfg or {}).get("feed", ""),
                "language": (cfg or {}).get("language", ""), "kind": (cfg or {}).get("kind", ""),
                "many_feeds": len((cfg or {}).get("feed_ids", [])), "stats": stats, "latest": latest, "runs": runs,
                "every": ("every hour" if minutes == 60 else f"every {minutes:g} minutes") if minutes > 0 else ""}

    @app.route("/projects")
    def projects_page():
        a = request.args
        page = page_arg()
        rows, total = search_projects(a.get("q", "").strip(), a.get("platform", ""), a.get("category", ""),
                                      a.get("sort", ""), a.get("archived", "1") == "1", page)
        return render_template("projects.html", rows=rows, total=total, page=page, pages=-(-total // PAGE),
                               args=a, sorts=list(SORTS))

    @app.route("/projects/<int:pid>")
    def project_page(pid):
        p = conn().execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if p is None:
            abort(404)
        # Until the overlaps are recomputed from vectors, the vector neighbourhood is shown on its own.
        similar = similar_by_meaning(pid) if db.get_meta(conn(), "overlaps_method", "tfidf") != "vector" else []
        mine = maintains(p)
        # a port kept from a trusted organisation: the project it forks, and the other ports of it in the index
        relatives = []
        if p["fork_of"]:
            relatives = conn().execute(
                """SELECT * FROM projects WHERE id != ? AND (fork_of = ? OR LOWER(full_name) = LOWER(?))
                   ORDER BY stars DESC LIMIT 20""", (pid, p["fork_of"], p["fork_of"])).fetchall()
        return render_template("project.html", p=p, overlaps=overlaps_for(pid, all_of_them=mine), similar=similar, relatives=relatives,
                               maintainer=mine, flags=flags_of(pid), FLAGS=FLAGS, VERDICTS=VERDICTS,
                               platform_fix=conn().execute("SELECT * FROM platform_fixes WHERE project_id = ?", (pid,)).fetchone())

    def maintainer_post(pid):
        """The project, for a POST by its maintainer with a valid CSRF token; aborts otherwise."""
        p = conn().execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if p is None:
            abort(404)
        if not maintains(p):
            abort(403)
        if request.form.get("csrf") != auth.csrf_token():
            abort(400, "The form has expired; reload the page and try again.")
        return p

    @app.route("/projects/<int:pid>/verdict/<int:oid>", methods=["POST"])
    def project_verdict(pid, oid):
        p = maintainer_post(pid)
        verdict = request.form.get("verdict", "")
        if oid == pid or conn().execute("SELECT 1 FROM projects WHERE id = ?", (oid,)).fetchone() is None:
            abort(404)
        if verdict == "clear":
            conn().execute("DELETE FROM verdicts WHERE (project_id = ? AND other_id = ?) OR (project_id = ? AND other_id = ?)",
                           (pid, oid, oid, pid))
        elif verdict in VERDICTS:
            conn().execute("DELETE FROM verdicts WHERE project_id = ? AND other_id = ?", (oid, pid))
            conn().execute("INSERT OR REPLACE INTO verdicts (project_id, other_id, verdict, by, at) VALUES (?, ?, ?, ?, ?)",
                           (pid, oid, verdict, auth.current_user()["login"], datetime.now(timezone.utc).replace(microsecond=0).isoformat()))
        else:
            abort(400)
        conn().commit()
        index_cache.pop("families_stamp", None)
        return redirect(url_for("project_page", pid=pid) + "#similar")

    @app.route("/projects/<int:pid>/platforms", methods=["POST"])
    def project_platforms(pid):
        """The maintainer (or an admin) sets the project's platforms by hand; "automatic" goes back to the README's."""
        p = maintainer_post(pid)
        who, now = auth.current_user()["login"], datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if request.form.get("action") == "automatic":
            conn().execute("DELETE FROM platform_fixes WHERE project_id = ?", (pid,))
            conn().execute("UPDATE projects SET platforms = ? WHERE id = ?",
                           (" ".join(tagging.platforms(p["name"], p["description"], p["topics"], (p["readme"] or "")[:3000])), pid))
        else:
            chosen = " ".join(sorted(x for x in set(request.form.getlist("platform")) if x in PLATFORM_LABELS))
            conn().execute("""INSERT INTO platform_fixes (project_id, platforms, by, at) VALUES (?, ?, ?, ?)
                              ON CONFLICT(project_id) DO UPDATE SET platforms = excluded.platforms, by = excluded.by,
                              at = excluded.at""", (pid, chosen, who, now))
            conn().execute("UPDATE projects SET platforms = ? WHERE id = ?", (chosen, pid))
        conn().commit()
        if auth.is_admin():
            admin_note("project platforms", f"{p['full_name']}: {request.form.get('action') or ' '.join(request.form.getlist('platform'))}")
        persist_soon()
        return redirect(url_for("project_page", pid=pid))

    @app.route("/projects/<int:pid>/flags", methods=["POST"])
    def project_flags(pid):
        maintainer_post(pid)
        conn().execute("DELETE FROM project_flags WHERE project_id = ?", (pid,))
        for flag in request.form.getlist("flag"):
            if flag in FLAGS:
                conn().execute("INSERT INTO project_flags (project_id, flag, by, at) VALUES (?, ?, ?, ?)",
                               (pid, flag, auth.current_user()["login"], datetime.now(timezone.utc).replace(microsecond=0).isoformat()))
        conn().commit()
        return redirect(url_for("project_page", pid=pid))

    @app.route("/check", methods=["GET", "POST"])
    def check_page():
        text = (request.values.get("description") or request.values.get("q") or "").strip()
        results = check_idea(text) if (text or request.values.get("name")) else None
        sort = request.values.get("sort") if request.values.get("sort") in CHECK_SORTS else "relevance"
        if results and sort != "relevance":
            key = {"recent": "pushed", "stars": "stars", "new": "created"}[sort]
            results = sorted(results, key=lambda r: r["project"][key] or "" if key != "stars" else r["project"][key] or 0, reverse=True)
        words = similarity.query_terms(request.values.get("name", ""), text, request.values.get("keywords", ""))
        if results is not None:
            g.usage_note = "found something" if results else "no result"
        return render_template("check.html", text=text, results=results, form=request.values, sort=sort, sorts=CHECK_SORTS,
                               keywords_only=0 < len(words) <= similarity.SHORT_QUERY,
                               strong=g.get("check_strong", 0.35), vectors=len(matrix("project")) > 0)

    @app.route("/overlaps")
    def overlaps_page():
        """Families of projects that look like the same thing, or the projects around a concept, grouped."""
        q = request.args.get("q", "").strip()
        method = db.get_meta(conn(), "overlaps_method", "tfidf")
        if q:
            rows, total = search_projects(q, include_archived=True, limit=40)
            groups = similarity.group_results(conn(), rows)
            return render_template("overlaps.html", q=q, groups=groups, total=total, families=None, method=method)
        ids = {r[0] for r in conn().execute("SELECT a FROM overlaps UNION SELECT b FROM overlaps")}
        found = projects_by_id(ids)
        families = similarity.families(conn(), found)
        return render_template("overlaps.html", q=q, groups=None, total=0, families=families, method=method)

    def health():
        """What needs a look: sources failing run after run, a crawl that stopped finishing, the last backup."""
        failing = [dict(r) for r in db.failing_sources(conn())]
        stalled = None
        hours = scheduler.hours_from_env()
        last = db.get_meta(conn(), "phase:news")
        if hours > 0 and last:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600
            except ValueError:
                age = 0
            if age > 2 * hours + 1:                    # two scheduled runs missed
                stalled = {"since": last, "hours": round(age)}
        backups = db.list_backups(app.config["STORE"])
        return {"failing": failing, "stalled": stalled,
                "backup": {"file": backups[0][0], "size": backups[0][1], "count": len(backups)} if backups else None}

    @app.route("/health.atom")
    def health_feed():
        """One entry per source that keeps failing (a new one when it breaks again) and one when the crawl stalls:
        subscribe in a feed reader to hear about it without watching /sources."""
        h, base = health(), public_base()
        entries = [{"id": f"amigadex:failing:{f['kind']}:{f['source']}:{f['since']}",
                    "title": f"{f['source']} ({f['kind']}) fails: {f['streak']} runs in a row",
                    "link": f"{base}{url_for('sources_page')}#failing", "updated": f["last"],
                    "summary": f"Failing since {f['since']}, last success "
                               f"{f['last_ok'] or 'never'}. Last error: {f['message']}",
                    "categories": [f["kind"]]} for f in h["failing"]]
        if h["stalled"]:
            entries.insert(0, {"id": f"amigadex:stalled:{h['stalled']['since']}",
                               "title": f"No crawl has finished for {h['stalled']['hours']} hours",
                               "link": f"{base}{url_for('sources_page')}#failing", "updated": h["stalled"]["since"],
                               "summary": f"The news phase last finished {h['stalled']['since']}. "
                                          "The crawl may be stuck or failing at start: see the errors on /sources.",
                               "categories": ["crawl"]})
        body = feeds.atom("Amigadex health: what is broken", f"{base}{url_for('sources_page')}", request.url, entries,
                          "Sources that failed twice in a row or more, and a crawl that stopped finishing. Empty is good.")
        return app.response_class(body, content_type="application/atom+xml; charset=utf-8",
                                  headers={"Cache-Control": "public, max-age=600"})

    @app.route("/privacy")
    def privacy_page():
        return render_template("privacy.html")

    @app.route("/changelog")
    def changelog_page():
        return render_template("changelog.html")

    @app.route("/sources")
    def sources_page():
        log = conn().execute(
            """SELECT kind, source, started, ok, items, message FROM crawl_log
               WHERE id IN (SELECT MAX(id) FROM crawl_log GROUP BY kind, source) ORDER BY kind, source""").fetchall()
        mem = {r["key"][4:]: r["value"] for r in conn().execute("SELECT key, value FROM meta WHERE key LIKE 'mem:%'")}
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        pauses = {(r["kind"], r["source"]): r for r in conn().execute(
            "SELECT * FROM source_pauses WHERE until IS NULL OR until > ?", (now,))}
        last = {(r["kind"], r["source"]): r for r in log}
        counts = {r[0]: r[1:] for r in conn().execute(
            "SELECT source, COUNT(*), MAX(COALESCE(published, fetched)) FROM news GROUP BY source")}
        feeds_list = []
        for s in config_news_feeds() + submit.feed_sources(conn()):
            name = s.get("name", "")
            feeds_list.append({"name": name, "kind": s.get("kind") or "news", "site": s.get("site", ""),
                               "feed": s.get("feed", ""), "enabled": s.get("enabled", True),
                               "run": last.get(("news", name)), "pause": pauses.get(("news", name)),
                               "items": counts.get(name, (0, None))[0], "newest": counts.get(name, (0, None))[1]})
        listed = {f["name"] for f in feeds_list}
        for (kind, name), r in last.items():         # read before, no longer in the configuration (or added by hand)
            if kind == "news" and name not in listed:
                feeds_list.append({"name": name, "kind": "news", "site": "", "feed": "", "enabled": True, "run": r,
                                   "pause": pauses.get(("news", name)), "items": counts.get(name, (0, None))[0],
                                   "newest": counts.get(name, (0, None))[1]})
        feeds_list.sort(key=lambda f: (not f["pause"], not (f["run"] and not f["run"]["ok"]), f["kind"], f["name"].lower()))
        return render_template("sources.html", log=[r for r in log if r["kind"] != "news"], feeds=feeds_list,
                               errors=db.recent_errors(conn()), crawl_memory=mem,
                               host_memory=scheduler.memory(), health=health())

    @app.route("/admin/sources/pause", methods=["POST"])
    @auth.admin_required
    def admin_source_pause():
        """Pause a news source until resumed, or resume it (an automatic pause too)."""
        if request.form.get("csrf") != auth.csrf_token():
            abort(400)
        name, action = request.form.get("source", "")[:200], request.form.get("action")
        if not name or action not in ("pause", "resume"):
            abort(400)
        if action == "pause":
            conn().execute("""INSERT INTO source_pauses (kind, source, until, reason, manual, at)
                              VALUES ('news', ?, NULL, 'paused by an admin', 1, ?)
                              ON CONFLICT(kind, source) DO UPDATE SET until = NULL, reason = excluded.reason, manual = 1,
                              at = excluded.at""", (name, datetime.now(timezone.utc).replace(microsecond=0).isoformat()))
        else:
            conn().execute("DELETE FROM source_pauses WHERE kind = 'news' AND source = ?", (name,))
        conn().commit()
        admin_note(f"source {action}", name)
        persist_soon()
        return back(url_for("sources_page") + "#feeds")

    # --------------------------------------------------------------- admin

    RUNNABLE = ("submissions", "news", "repos", "sites", "embed", "overlaps", "update")

    def admin_note(action, target=""):
        conn().execute("INSERT INTO admin_log (at, who, action, target) VALUES (?, ?, ?, ?)",
                       (datetime.now(timezone.utc).replace(microsecond=0).isoformat(), auth.current_user()["login"], action, target[:300]))
        conn().commit()

    def back(default="/"):
        ref = request.form.get("back") or request.referrer or default
        local = ref.startswith("/") and not ref.startswith("//") and not ref.startswith("/\\")   # "//host" leaves the site
        return redirect(ref if local or ref.startswith(request.host_url) else default)

    # The admin page's slow parts are served from the last computation at once, with its age, and computed again
    # in the background when older than ADMIN_FRESH: the page never waits on the crawl, the share or a remote API.
    ADMIN_FRESH, ADMIN_FIRST_WAIT = 300, 2.0
    admin_cache, admin_cache_lock = {}, threading.Lock()

    def admin_part(name, compute):
        """(value, computed at, still being computed): the cached value, refreshed in the background when stale.
        The very first time, it waits ADMIN_FIRST_WAIT seconds for it, then shows the page without it."""
        with admin_cache_lock:
            entry = admin_cache.setdefault(name, {"value": None, "at": None, "busy": None})
            stale = entry["at"] is None or time.time() - entry["at"] > ADMIN_FRESH
            if stale and entry["busy"] is None:
                done = threading.Event()

                def run():
                    try:
                        with app.test_request_context("/admin"):
                            value = compute()
                        with admin_cache_lock:
                            entry["value"], entry["at"] = value, time.time()
                    except Exception as exc:
                        app.logger.warning("admin part %s failed: %s", name, exc)
                    finally:
                        with admin_cache_lock:
                            entry["busy"] = None
                        done.set()
                entry["busy"] = done
                threading.Thread(target=run, name=f"admin-{name}", daemon=True).start()
            busy = entry["busy"]
        if entry["at"] is None and busy is not None:
            busy.wait(ADMIN_FIRST_WAIT)
        with admin_cache_lock:
            return entry["value"], entry["at"], entry["busy"] is not None

    def admin_suspects():
        if not (embeddings.available() and len(matrix("project"))):
            return []
        lowest = embeddings.anchor_scores(matrix("project"))[:25]
        found = projects_by_id([i for i, _ in lowest])
        return [{"project": found[i], "score": sc} for i, sc in lowest if i in found]

    @app.route("/admin")
    @auth.admin_required
    def admin_page():
        pending = conn().execute("SELECT * FROM submissions WHERE status = 'pending' ORDER BY id").fetchall()
        runs = conn().execute(
            """SELECT kind, source, started, ok, items, message FROM crawl_log
               WHERE id IN (SELECT MAX(id) FROM crawl_log GROUP BY kind) ORDER BY started DESC""").fetchall()
        actions = conn().execute("SELECT * FROM admin_log ORDER BY id DESC LIMIT 30").fetchall()
        stats = conn().execute(
            """SELECT (SELECT COUNT(*) FROM news) AS news, (SELECT COUNT(*) FROM projects) AS projects,
                      (SELECT COUNT(*) FROM sites WHERE status='active') AS sites, (SELECT COUNT(*) FROM pages) AS pages,
                      (SELECT COUNT(*) FROM embeddings) AS vectors, (SELECT COUNT(*) FROM overlaps) AS overlaps,
                      (SELECT COUNT(*) FROM rejected) AS rejected, (SELECT COUNT(*) FROM sites WHERE status='candidate') AS candidates""").fetchone()
        timings, mark = {}, [time.monotonic()]

        def took(part):                               # where the admin page spends its time, shown at its foot
            now = time.monotonic()
            timings[part] = round(now - mark[0], 2)
            mark[0] = now
        took("counts")
        parts = {}
        for name, compute in (("suspects", admin_suspects), ("health", health), ("usage", usage_report),
                              ("size", size_report)):
            value, at, busy = admin_part(name, compute)
            parts[name] = {"at": at, "busy": busy, "age": None if at is None else int(time.time() - at)}
            parts[name]["value"] = value
            took(name)
        suspects = parts["suspects"]["value"] or []
        health_now = parts["health"]["value"] or {"failing": [], "stalled": None, "backup": None}
        usage_now, size_now = parts["usage"]["value"], parts["size"]["value"]
        if sum(timings.values()) > 3:
            app.logger.warning("admin page slow: %s", timings)
        return render_template("admin.html", pending=pending, runs=runs, actions=actions, stats=stats, runnable=RUNNABLE,
                               errors=db.recent_errors(conn(), 10), method=db.get_meta(conn(), "overlaps_method", "tfidf"),
                               vectors_on=embeddings.available(), suspects=suspects, memory=scheduler.memory(),
                               health=health_now, usage=usage_now, size=size_now, timings=timings, parts=parts,
                               messages=contact.listing(conn()), new_count=contact.count_new(conn()), topics=contact.TOPICS,
                               messages_feed=public_base() + url_for("admin_messages_feed", key=contact.feed_key(app.config["SECRET_KEY"])))

    USAGE_LABELS = {
        "home": "home page", "news_page": "news page", "projects_page": "projects page", "project_page": "a project",
        "sites_page": "community web", "site_page": "a site", "web_page": "web pages search", "overlaps_page": "overlaps",
        "sources_page": "sources", "feeds_page": "feeds page", "bot_page": "about the crawler", "submit_page": "submit",
        "privacy_page": "privacy", "contact_page": "contact form", "search": "search", "check_page": "check your idea", "my_page": "your index",
        "my_watch": "follow / unfollow a topic", "my_mute": "mute / unmute a word", "my_read": "mark all as read",
        "my_per": "links per source", "my_add": "add a source by hand", "my_close": "close a tip", "pin": "pin / unpin",
        "set_languages": "language filter", "account_page": "account page", "forget_settings": "delete settings",
        "login": "sign in", "github_callback": "sign in done", "logout": "sign out", "news_feed": "news feed",
        "projects_feed": "projects feed", "sites_feed": "sites feed", "health_feed": "health feed",
        "api_check": "API check", "api_news": "API news", "api_projects": "API projects", "api_similar": "API similar",
        "api_sites": "API sites", "embed_page": "link and embed page", "embed_news": "news widget on another site",
        "badge": "badge shown on another site", "opensearch": "added to a browser's search bar", "api_status": "API status", "api_web": "API web", "api_run": "API run (crawl)"}

    SIZE_REPORT_MINUTES = 15       # measuring walks the backups on the file share: not at every admin page view

    def size_report():
        cached = app.config.get("_size_report")
        if cached and (datetime.now(timezone.utc) - cached[0]).total_seconds() < SIZE_REPORT_MINUTES * 60:
            return cached[1]
        try:
            report = capacity.report(conn(), app.config["STORE"])
            app.config["_size_report"] = (datetime.now(timezone.utc), report)
            return report
        except Exception as exc:                       # the forecast must not take the admin page down
            db.log_error(conn(), "capacity report", exc, log=lambda m: app.logger.error(m))
            return None

    def usage_report(days=30):
        """What the admin page shows: per function, today / 7 / 30 days, by area; people per day; robots apart."""
        flush_usage(force=True)
        today = datetime.now(timezone.utc).date()
        first = (today - timedelta(days=days - 1)).isoformat()
        week = (today - timedelta(days=6)).isoformat()
        rows = conn().execute(
            """SELECT name, SUM(CASE WHEN day = :today THEN count ELSE 0 END) AS today,
                      SUM(CASE WHEN day >= :week THEN count ELSE 0 END) AS week, SUM(count) AS month
               FROM usage WHERE day >= :first GROUP BY name ORDER BY month DESC, name""",
            {"today": today.isoformat(), "week": week, "first": first}).fetchall()
        robots = next((r["month"] for r in rows if r["name"] == "(robots and scripts)"), 0)
        browsers = next((r for r in rows if r["name"] == "(browsers with settings)"), None)
        turned_away = {status: next((r["month"] for r in rows if r["name"] == name), 0) for status, name in TURNED_AWAY.items()}
        rows = [r for r in rows if r["name"] != "(browsers with settings)" and r["name"] not in TURNED_AWAY.values()]
        areas = {area: [] for area, _ in USAGE_AREAS}
        for r in rows:
            if r["name"] == "(robots and scripts)":
                continue
            endpoint, _, options = r["name"].partition(" · ")
            area = next(a for a, prefixes in USAGE_AREAS if endpoint.startswith(prefixes) or "" in prefixes)
            label = USAGE_LABELS.get(endpoint, endpoint.replace("_", " "))
            areas[area].append({"label": label, "options": options, "today": r["today"], "week": r["week"], "month": r["month"]})
        per_day = dict(conn().execute(
            "SELECT day, SUM(count) FROM usage WHERE day >= ? AND name NOT IN ('(robots and scripts)', '(browsers with settings)') AND name NOT LIKE '(turned away%' GROUP BY day",
            (first,)))
        browsers_daily = dict(conn().execute(
            "SELECT day, count FROM usage WHERE day >= ? AND name = '(browsers with settings)'", (first,)))
        daily = [{"day": d, "n": per_day.get(d, 0)} for d in
                 ((today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1))]
        return {"areas": [(a, items, sum(i["month"] for i in items)) for a, items in areas.items() if items],
                "daily": daily, "peak": max([x["n"] for x in daily] + [1]), "robots": robots, "turned_away": turned_away,
                "total": sum(x["n"] for x in daily),
                "accounts": conn().execute("SELECT COUNT(*) FROM user_prefs").fetchone()[0],
                "accounts_30d": conn().execute("SELECT COUNT(*) FROM user_prefs WHERE updated >= ?", (first,)).fetchone()[0],
                "browsers_today": browsers["today"] if browsers else 0,
                "browsers_week_peak": max([browsers_daily.get((today - timedelta(days=i)).isoformat(), 0) for i in range(7)] + [0]),
                "browsers_month_peak": max(list(browsers_daily.values()) + [0])}

    @app.route("/admin/messages/<int:mid>/<action>", methods=["POST"])
    @auth.admin_required
    def admin_message(mid, action):
        if action not in ("read", "new", "archived", "delete"):
            abort(404)
        contact.set_status(conn(), mid, action)
        persist_soon()
        return back(url_for("admin_page") + "#messages")

    @app.route("/admin/messages.atom")
    def admin_messages_feed():
        """The messages as a private Atom feed: the address carries a key derived from the site's secret."""
        if not hmac.compare_digest(request.args.get("key", ""), contact.feed_key(app.config["SECRET_KEY"])):
            abort(404)
        base = public_base()
        entries = [{"id": f"{base}/admin#message-{m['id']}", "title": f"{contact.TOPICS.get(m['topic'], m['topic'])}: "
                    f"{m['body'][:80]}", "link": f"{base}{url_for('admin_page')}#message-{m['id']}", "updated": m["at"],
                    "author": m["name"] or "someone", "summary": m["body"] + (f"\n\nAnswer to: {m['reply_to']}" if m["reply_to"] else "")}
                   for m in contact.listing(conn(), limit=50)]
        body = feeds.atom("Amigadex: messages", f"{base}{url_for('admin_page')}", request.url, entries, "Messages sent from /contact.")
        return app.response_class(body, content_type="application/atom+xml; charset=utf-8",
                                  headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"})

    @app.route("/admin/run/<command>", methods=["POST"])
    @auth.admin_required
    def admin_run(command):
        if command not in RUNNABLE:
            abort(404)
        scheduler.run_command(app.config["STORE"], command)
        admin_note("run", command)
        return back("/admin")

    # ---------------------------------------------------------------- api
    #
    # A crawl started from outside: by the "Run a crawl command" workflow of the repository (crawl.yml), which
    # proves where it runs with GitHub's OIDC token. See oidc.py: no secret is shared.

    def crawl_status():
        from .__main__ import crawl_busy
        phases = {r[0][len("phase:"):]: r[1] for r in conn().execute("SELECT key, value FROM meta WHERE key LIKE 'phase:%'")}
        h = health()
        return {"crawl_running": crawl_busy(app.config["STORE"]), "phases_finished": phases,
                "next_refresh_minutes": next_refresh_minutes(),
                "failing_sources": [{k: f[k] for k in ("kind", "source", "since", "streak", "message")} for f in h["failing"]],
                "crawl_stalled": h["stalled"], "last_backup": h["backup"]}

    @app.route("/api/status")
    def api_status():
        return jsonify(crawl_status())

    @app.route("/api/run/<command>", methods=["POST"])
    def api_run(command):
        if command not in RUNNABLE:
            abort(404)
        header = request.headers.get("Authorization", "")
        token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
        repository = os.environ.get("AMIGADEX_TRIGGER_REPO", "jonx/amigadex")
        try:
            claims = oidc.verify(token, repository, oidc_session)
        except oidc.Refused as exc:
            return jsonify(error=f"refused: {exc}"), 403
        except Exception as exc:                        # GitHub's keys could not be read
            return jsonify(error=f"could not check the token: {type(exc).__name__}"), 503
        status = crawl_status()
        if status["crawl_running"]:
            return jsonify(started=False, reason="a crawl is already running", **status), 409
        scheduler.run_command(app.config["STORE"], command)
        conn().execute("INSERT INTO admin_log (at, who, action, target) VALUES (?, ?, ?, ?)",
                       (datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                        f"github-actions:{claims.get('actor', '?')}", "run", command))
        conn().commit()
        return jsonify(started=True, command=command, run_by=claims.get("actor"),
                       workflow_run=f"https://github.com/{repository}/actions/runs/{claims.get('run_id', '')}"), 202

    @app.route("/admin/submissions/<int:sid>/<action>", methods=["POST"])
    @auth.admin_required
    def admin_submission(sid, action):
        sub = conn().execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
        if sub is None or action not in ("check", "reject"):
            abort(404)
        if action == "check":
            submit.process(conn(), tokens_from_env(), log=lambda m: print(m, flush=True), only=sid)
        else:
            conn().execute("UPDATE submissions SET status='rejected', processed=?, message=? WHERE id=?",
                           (datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                            f"Declined by a maintainer. {request.form.get('why', '').strip()}".strip(), sid))
            conn().commit()
        admin_note(f"submission {action}", sub["url"])
        return back("/submit")

    @app.route("/admin/projects/<int:pid>/remove", methods=["POST"])
    @auth.admin_required
    def admin_remove_project(pid):
        p = conn().execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if p is None:
            abort(404)
        conn().execute("DELETE FROM projects WHERE id = ?", (pid,))
        conn().execute("INSERT OR REPLACE INTO rejected VALUES (?, ?, ?)", (p["forge"], p["full_name"], p["pushed"]))
        conn().execute("DELETE FROM embeddings WHERE kind = 'project' AND id = ?", (pid,))
        conn().commit()
        admin_note("project removed", f"{p['forge']} {p['full_name']}")
        return back(url_for("projects_page"))

    @app.route("/admin/sites/<int:sid>/<action>", methods=["POST"])
    @auth.admin_required
    def admin_site(sid, action):
        site = conn().execute("SELECT * FROM sites WHERE id = ?", (sid,)).fetchone()
        if site is None:
            abort(404)
        if action == "block":
            conn().execute("DELETE FROM pages WHERE site_id = ?", (sid,))
            conn().execute("UPDATE sites SET status='blocked', pages=0, last_error='blocked by a maintainer' WHERE id=?", (sid,))
        elif action == "recrawl":
            conn().execute("UPDATE sites SET status='active', last_crawled=NULL, last_error='' WHERE id=?", (sid,))
        elif action == "kind" and request.form.get("kind", "") in SITE_KINDS + [""]:
            conn().execute("UPDATE sites SET kind=? WHERE id=?", (request.form.get("kind", ""), sid))
        else:
            abort(404)
        conn().commit()
        admin_note(f"site {action}", f"{site['host']} {request.form.get('kind', '')}".strip())
        return back(url_for("sites_page")) if action == "block" else redirect(url_for("site_page", sid=sid))

    @app.route("/admin/news/<int:nid>/delete", methods=["POST"])
    @auth.admin_required
    def admin_delete_news(nid):
        n = conn().execute("SELECT url, title FROM news WHERE id = ?", (nid,)).fetchone()
        if n is None:
            abort(404)
        conn().execute("DELETE FROM news WHERE id = ?", (nid,))
        conn().execute("DELETE FROM embeddings WHERE kind = 'news' AND id = ?", (nid,))
        conn().commit()
        admin_note("news deleted", n["url"])
        return back(url_for("news_page"))

    # --------------------------------------------------------------- feeds

    FEED_ITEMS = 50

    def feed_response(kind, fmt, title, page_url, entries, subtitle=""):
        self_url = request.url
        if fmt == "rss":
            body, ctype = feeds.rss(title, page_url, self_url, entries, subtitle), "application/rss+xml"
        else:
            body, ctype = feeds.atom(title, page_url, self_url, entries, subtitle), "application/atom+xml"
        return app.response_class(body, content_type=f"{ctype}; charset=utf-8",
                                  headers={"Cache-Control": "public, max-age=900"})

    def describe(parts):
        return ", ".join(p for p in parts if p)

    @app.route("/news.<any(atom, rss):fmt>")
    def news_feed(fmt):
        a = request.args
        q, platform, source = a.get("q", "").strip(), [x for x in a.getlist("platform") if x], a.getlist("source")
        kind = a.get("kind") if a.get("kind") in NEWS_KINDS else "news"
        rows, _ = search_news(q, platform, source, 1, FEED_ITEMS, kind=kind, language=a.getlist("language"), personal=False,
                              mute=a.getlist("mute"), either=a.get("either") == "1")
        what = describe([f"“{q}”" if q else "", ", ".join(PLATFORM_LABELS.get(x, x) for x in platform), ", ".join(source), ", ".join(a.getlist("language")),
                         {"releases": "releases", "discussions": "discussions", "blogs": "blog posts",
                          "all": "news, blog posts, releases and discussions"}.get(kind, "")])
        entries = [{"id": n["url"], "title": n["title"], "link": n["url"], "updated": n["published"] or n["fetched"],
                    "summary": n["summary"], "author": n["source"],
                    "categories": [PLATFORM_LABELS.get(t, t) for t in n["platforms"].split()]} for n in rows]
        return feed_response("news", fmt, f"Amigadex news{': ' + what if what else ''}",
                             public_base() + url_for("news_page", **{k: v for k, v in a.items() if v}),
                             entries, "Amiga news from every site, in one feed. Filter with ?q=, ?platform=, ?source=, ?mute=.")

    @app.route("/projects.<any(atom, rss):fmt>")
    def projects_feed(fmt):
        a = request.args
        q, platform, category = a.get("q", "").strip(), a.get("platform", ""), a.get("category", "")
        sort = a.get("sort") if a.get("sort") in ("new", "recent") else "new"
        rows, _ = search_projects(q, platform, category, sort, a.get("archived", "0") == "1", 1, FEED_ITEMS)
        what = describe([f"“{q}”" if q else "", PLATFORM_LABELS.get(platform, platform), category,
                         "recently pushed" if sort == "recent" else "new"])
        entries = [{"id": p["url"], "title": f"{p['full_name']}: {p['description']}" if p["description"] else p["full_name"],
                    "link": p["url"], "updated": p["pushed"] if sort == "recent" else p["created"],
                    "summary": describe([p["description"], p["language"], f"★ {p['stars']}", p["category"]]),
                    "author": p["full_name"].split("/")[0],
                    "categories": [p["category"]] + [PLATFORM_LABELS.get(t, t) for t in p["platforms"].split()]} for p in rows]
        return feed_response("projects", fmt, f"Amigadex projects: {what}",
                             public_base() + url_for("projects_page", **{k: v for k, v in a.items() if v}),
                             entries, "Open source Amiga projects found on the forges. Filter with ?q=, ?platform=, ?category=, ?sort=new|recent.")

    @app.route("/sites.<any(atom, rss):fmt>")
    def sites_feed(fmt):
        a = request.args
        kind, platform = a.get("kind", ""), a.get("platform", "")
        rows, _ = list_sites("", kind, platform, "new", "active", 1, FEED_ITEMS)
        what = describe([kind, PLATFORM_LABELS.get(platform, platform)])
        entries = [{"id": s["home"], "title": s["title"] or s["host"], "link": s["home"], "updated": s["first_seen"],
                    "summary": describe([s["description"], s["kind"], f"{s['pages']} pages indexed"]),
                    "categories": ([s["kind"]] if s["kind"] else []) + [PLATFORM_LABELS.get(t, t) for t in s["platforms"].split()]}
                   for s in rows]
        return feed_response("sites", fmt, f"Amigadex: newly found community sites{': ' + what if what else ''}",
                             public_base() + url_for("sites_page", sort="new", **{k: v for k, v in a.items() if v}),
                             entries, "Amiga websites the crawler discovered, newest first. Filter with ?kind=, ?platform=.")

    # ----------------------------------------------------------------- API

    def as_dicts(rows, drop=("readme",)):
        return [{k: r[k] for k in r.keys() if k not in drop} for r in rows]

    @app.route("/api/news")
    def api_news():
        a = request.args
        kind = a.get("kind") if a.get("kind") in NEWS_KINDS else "news"
        rows, total = search_news(a.get("q", ""), a.get("platform", ""), a.get("source", ""), page_arg(), kind=kind,
                                  language=a.getlist("language"), personal=False)   # the same for every caller
        return jsonify(total=total, items=as_dicts(rows))

    @app.route("/api/projects")
    def api_projects():
        a = request.args
        rows, total = search_projects(a.get("q", ""), a.get("platform", ""), a.get("category", ""),
                                      a.get("sort", ""), True, page_arg())
        return jsonify(total=total, items=as_dicts(rows))

    @app.route("/api/projects/<int:pid>/similar")
    def api_similar(pid):
        return jsonify([{"score": o["score"], "shared": o["shared"], **as_dicts([o["project"]])[0]}
                        for o in overlaps_for(pid)])

    @app.route("/api/sites")
    def api_sites():
        a = request.args
        rows, total = list_sites(a.get("q", ""), a.get("kind", ""), a.get("platform", ""), a.get("sort", ""),
                                 "active", page_arg())
        return jsonify(total=total, items=as_dicts(rows))

    @app.route("/api/web")
    def api_web():
        rows, total = search_pages(request.args.get("q", ""), page=page_arg())
        items = [{k: r[k] for k in r.keys() if k != "snip"} | {"snippet": r["snip"].replace("\x02", "").replace("\x03", "")}
                 for r in rows]
        return jsonify(total=total, items=items)

    @app.route("/api/check", methods=["GET", "POST"])
    def api_check():
        text = request.values.get("description", "")
        return jsonify([{"score": round(r["score"], 3), "shared": r["shared"], **as_dicts([r["project"]])[0]}
                        for r in check_idea(text)])

    return app
