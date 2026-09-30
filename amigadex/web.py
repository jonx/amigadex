"""The website. Server-rendered pages plus a small JSON API with the same data."""

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from flask import Flask, abort, g, jsonify, make_response, redirect, render_template, request, url_for
from markupsafe import Markup, escape
from werkzeug.middleware.proxy_fix import ProxyFix

from . import (DEFAULT_DB, auth, db, embeddings, feeds, load_sources, scheduler, similarity, submit, tagging,
               tokens_from_env)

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
}
SITE_KINDS = ["forum", "news", "wiki", "archive", "shop", "project", "personal", "other"]
SITE_SORTS = {
    "linked": "inbound DESC, s.pages DESC",
    "pages": "s.pages DESC",
    "new": "s.first_seen DESC",
    "name": "LOWER(COALESCE(NULLIF(s.title, ''), s.host))",
}
SORTS = {
    "relevance": None,
    "recent": "p.pushed DESC",
    "stars": "p.stars DESC",
    "new": "p.created DESC",
}


def create_app(db_path=DEFAULT_DB, oauth_http=None):
    app = Flask(__name__)
    # Behind App Service (or nginx) the app sees http; the proxy's headers say what the visitor used,
    # and the feeds' self links must carry it.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    app.config["DB"] = db.working_copy(db_path)     # on Azure a local copy of the database on the /home share
    db.ensure_healthy(app.config["DB"], log=lambda m: print(m, flush=True))
    app.config["STORE"] = db_path
    with db.connect(app.config["DB"]) as boot:
        app.config["SECRET_KEY"] = auth.secret_key(boot)
    boot.close()
    app.config.update(PERMANENT_SESSION_LIFETIME=timedelta(days=auth.COOKIE_DAYS), SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=not os.environ.get("AMIGADEX_DEV"))
    auth.register(app, oauth_http)
    index_cache = {}
    scheduler.start(db_path, scheduler.hours_from_env())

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

    @app.template_filter("pager_args")
    def pager_args(args, page):
        return urlencode({**{k: v for k, v in args.items() if k != "page"}, "page": page})

    @app.template_filter("snippet")
    def snippet(text):
        """FTS snippets come from crawled pages: escape them, then turn the match markers into <mark>."""
        return Markup(str(escape(text or "")).replace("\x02", "<mark>").replace("\x03", "</mark>"))

    @app.context_processor
    def globals_():
        return {"PLATFORM_LABELS": PLATFORM_LABELS, "CATEGORIES": [c for c, _ in tagging.CATEGORIES] + ["other"]}

    # ------------------------------------------------------------ queries

    def page_arg():
        try:
            return max(1, int(request.args.get("page", 1)))
        except ValueError:
            return 1

    NEWS_KINDS = {"news": "n.kind = ''", "releases": "n.kind = 'releases'", "discussions": "n.kind = 'discussions'", "all": None}

    def search_news(q="", platform="", source="", page=1, limit=PAGE, kind="news", language="", by_date=False, personal=True):
        """`personal`: apply the visitor's hidden languages (their cookie). Feeds pass False: a reader sends no cookie,
        and a feed must mean the same thing for everyone."""
        where, params = [], {}
        if NEWS_KINDS.get(kind, NEWS_KINDS["news"]):
            where.append(NEWS_KINDS.get(kind, NEWS_KINDS["news"]))
        if language:
            where.append("n.language = :lang")
            params["lang"] = language
        elif personal and hidden_languages():
            hidden = hidden_languages()
            where.append("n.language NOT IN (" + ",".join(f":nl{i}" for i in range(len(hidden))) + ")")
            params.update({f"nl{i}": x for i, x in enumerate(hidden)})
        if q:
            where.append("n.id IN (SELECT rowid FROM news_fts WHERE news_fts MATCH :q)")
            params["q"] = db.fts_query(q)
        if platform:
            where.append("(' ' || n.platforms || ' ') LIKE :pl")
            params["pl"] = f"% {platform} %"
        sources = [source] if isinstance(source, str) else list(source or [])
        sources = [x for x in sources if x]
        if sources:
            where.append("n.source IN (" + ",".join(f":src{i}" for i in range(len(sources))) + ")")
            params.update({f"src{i}": x for i, x in enumerate(sources)})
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
        if platform:
            where.append("(' ' || n.platforms || ' ') LIKE ?")
            params.append(f"% {platform} %")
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
        order = [i for i, _ in embeddings.rrf(by_words, by_meaning)]
        if not order:
            return [], 0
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

    def search_pages(q, site_id=None, page=1, limit=PAGE):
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
                {base} ORDER BY bm25(pages_fts, 5.0, 1.0) LIMIT :lim OFFSET :off""",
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
            fq = db.fts_query_any(f"{name} {text} {keywords}", similarity.STOPWORDS)
            by_words = [r[0] for r in conn().execute(
                "SELECT rowid FROM projects_fts WHERE projects_fts MATCH ? ORDER BY bm25(projects_fts, 10.0, 5.0, 5.0, 1.0, 2.0) LIMIT ?",
                (fq, limit * 2))] if fq else []
            meaning = dict(matrix("project").search(vec, limit * 2))
            order = [i for i, _ in embeddings.rrf(list(meaning), by_words)][:limit]
            query_terms = similarity.light_terms(name, text, keywords, "")
            found = projects_by_id(order)
            hits = [(i, meaning.get(i, 0.0), similarity.common_terms(
                query_terms, similarity.light_terms(found[i]["name"], found[i]["description"], found[i]["topics"], found[i]["readme"])))
                for i in order if i in found]
            g.check_strong = CLOSE
        found = projects_by_id([i for i, _, _ in hits])
        return [{"project": found[i], "score": s, "shared": shared} for i, s, shared in hits if i in found]

    # ---------------------------------------------------------------- pins
    #
    # "My Amigadex" lives in one cookie on the visitor's browser: pinned sources, platforms, sites and projects,
    # and when they last read their digest. Nothing is stored on the server and no account is involved.

    PIN_KINDS = {"src": "source", "pf": "platform", "site": "site", "proj": "project", "wait": "addition"}
    PREF_LISTS = list(PIN_KINDS) + ["nolang"]           # nolang: languages the visitor hid from the site
    PIN_COOKIE, PIN_MAX = "amigadex", 40
    LANGUAGE_NAMES = {"en": "English", "de": "Deutsch", "fr": "Français", "cs": "Čeština", "pl": "Polski", "it": "Italiano",
                      "es": "Español", "pt": "Português", "nl": "Nederlands", "sv": "Svenska", "hu": "Magyar", "ru": "Русский"}

    def next_refresh_minutes():
        """Minutes until the next index refresh, or None when the crawl is not scheduled here (cron)."""
        hours = scheduler.hours_from_env()
        if hours <= 0:
            return None
        return max(0, int(scheduler.due_in(app.config["STORE"], hours) // 60))

    @app.context_processor
    def _refresh():
        return {"next_refresh": next_refresh_minutes}

    def prefs():
        if "prefs" not in g:
            try:
                raw = request.cookies.get(PIN_COOKIE, "")
                data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()) if raw else {}
                data = data if isinstance(data, dict) else {}
            except (ValueError, UnicodeDecodeError):
                data = {}
            g.prefs = {k: [x for x in data.get(k, []) if isinstance(x, (str, int))][:PIN_MAX] for k in PREF_LISTS}
            g.prefs["seen"] = data.get("seen") if isinstance(data.get("seen"), str) else None
        return g.prefs

    def with_prefs(response, p):
        # base64url keeps the cookie free of quotes and commas, which cookie syntax would otherwise mangle
        raw = base64.urlsafe_b64encode(json.dumps(p, separators=(",", ":")).encode()).decode().rstrip("=")
        response.set_cookie(PIN_COOKIE, raw, max_age=365 * 86400, samesite="Lax",
                            httponly=True, secure=app.config["SESSION_COOKIE_SECURE"])
        return response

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

    @app.context_processor
    def _pins():
        return {"pinned": pinned, "prefs": prefs, "languages_present": languages_present, "hidden_languages": hidden_languages}

    @app.route("/languages", methods=["POST"])
    def set_languages():
        """The language popup: what is checked stays, the rest is hidden from every list on the site."""
        shown = set(request.form.getlist("lang"))
        p = prefs()
        p["nolang"] = [code for code, _ in languages_present() if code not in shown]
        return with_prefs(back("/"), p)

    @app.route("/pin", methods=["POST"])
    def pin():
        kind, value = request.form.get("kind", ""), request.form.get("value", "").strip()
        if kind not in PIN_KINDS or not value:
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
        return with_prefs(back(url_for("my_page")), p)

    @app.route("/my/add", methods=["POST"])
    def my_add():
        """A source given by hand: indexed for everyone through the submission queue, pinned for this visitor."""
        p = prefs()
        try:
            added = submit.add(conn(), request.form.get("url", ""), "added from My Amigadex", "", config_news_feeds())
        except submit.SubmissionError as exc:
            return with_prefs(redirect(url_for("my_page", error=str(exc))), p)
        if isinstance(added, dict) and added.get("pin"):
            kind, value = added["pin"]
            if value not in p[kind] and len(p[kind]) < PIN_MAX:
                p[kind].append(value)
            return with_prefs(redirect(url_for("my_page", added=added["message"])), p)
        url = added["url"]
        if url not in p["wait"] and len(p["wait"]) < 20:
            p["wait"].append(url)
        return with_prefs(redirect(url_for("my_page")), p)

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

    @app.route("/my")
    def my_page():
        """The visitor's digest: what is new since their last visit, from what they pinned; and the pins themselves."""
        p = prefs()
        added_now = additions(p)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        since = p["seen"] or (now - timedelta(days=14)).isoformat()     # two weeks on a first visit
        sources, platforms = p["src"], p["pf"]
        news_rows = conn().execute(
            f"""SELECT * FROM news WHERE kind IN ('', 'discussions') AND COALESCE(published, fetched) > ?
                {"AND source IN (" + ",".join("?" * len(sources)) + ")" if sources else ""}
                {"AND (" + " OR ".join("(' ' || platforms || ' ') LIKE ?" for _ in platforms) + ")" if platforms else ""}
                {"AND language NOT IN (" + ",".join("?" * len(hidden_languages())) + ")" if hidden_languages() else ""}
                ORDER BY date(COALESCE(published, fetched)) DESC, weight DESC, COALESCE(published, fetched) DESC LIMIT 200""",
            [since, *sources, *[f"% {x} %" for x in platforms], *hidden_languages()]).fetchall()
        days = []
        for n in news_rows:
            day = (n["published"] or n["fetched"])[:10]
            if not days or days[-1]["day"] != day:
                days.append({"day": day, "news": []})
            days[-1]["news"].append(n)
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
        all_sources = [r[0] for r in conn().execute("SELECT DISTINCT source FROM news WHERE kind IN ('', 'discussions') ORDER BY source")]
        feed_args = [("source", x) for x in sources] + [("platform", x) for x in platforms]
        resp = make_response(render_template(
            "my.html", days=days, since=since, sites=sites_rows, projects=projects_rows, all_sources=all_sources,
            feed_url=url_for("news_feed", fmt="atom") + ("?" + urlencode(feed_args) if feed_args else ""),
            n_news=len(news_rows), additions=added_now, error=request.args.get("error"), added=request.args.get("added")))
        p["seen"] = now.isoformat()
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
        talk, _ = search_news(limit=10, kind="discussions")
        return render_template("home.html", latest=latest, active=active, stats=stats, fresh=fresh, families=families_count(), talk=talk)

    @app.route("/search")
    def search():
        q = request.args.get("q", "").strip()
        news_rows, news_total = search_news(q, limit=8) if q else ([], 0)
        proj_rows, proj_total = search_projects(q, limit=8) if q else ([], 0)
        web_rows, web_total = search_pages(q, limit=8) if q else ([], 0)
        return render_template("search.html", q=q, news=news_rows, news_total=news_total, by_meaning=g.get("by_meaning"),
                               projects=proj_rows, projects_total=proj_total, web=web_rows, web_total=web_total)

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

    @app.route("/account")
    def account_page():
        if not auth.current_user():
            return redirect(url_for("login", next="/account")) if auth.enabled() else abort(404)
        return render_template("account.html", mine=my_projects())

    @app.route("/favicon.ico")
    def favicon():
        return redirect(url_for("static", filename="favicon.svg"), code=301)

    @app.route("/feeds")
    def feeds_page():
        return render_template("feeds.html", base=request.host_url.rstrip("/"))

    @app.route("/bot")
    def bot_page():
        return render_template("bot.html")

    @app.route("/news")
    def news_page():
        a = request.args
        page = page_arg()
        kind = a.get("kind") if a.get("kind") in NEWS_KINDS else "news"
        rows, total = search_news(a.get("q", "").strip(), a.get("platform", ""), a.get("source", ""), page, kind=kind,
                                  language=a.get("language", ""))
        sources = [r[0] for r in conn().execute("SELECT DISTINCT source FROM news WHERE kind = ? ORDER BY source",
                                                 ({"releases": "releases", "discussions": "discussions"}.get(kind, ""),))]
        languages = [r[0] for r in conn().execute("SELECT DISTINCT language FROM news WHERE language != '' ORDER BY language")]
        return render_template("news.html", rows=rows, total=total, page=page, pages=-(-total // PAGE),
                               sources=sources, languages=languages, args=a, by_meaning=g.get("by_meaning"), kind=kind)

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
        return render_template("project.html", p=p, overlaps=overlaps_for(pid, all_of_them=mine), similar=similar,
                               maintainer=mine, flags=flags_of(pid), FLAGS=FLAGS, VERDICTS=VERDICTS)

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
        return render_template("check.html", text=text, results=results, form=request.values,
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

    @app.route("/sources")
    def sources_page():
        log = conn().execute(
            """SELECT kind, source, started, ok, items, message FROM crawl_log
               WHERE id IN (SELECT MAX(id) FROM crawl_log GROUP BY kind, source) ORDER BY kind, source""").fetchall()
        mem = {r["key"][4:]: r["value"] for r in conn().execute("SELECT key, value FROM meta WHERE key LIKE 'mem:%'")}
        return render_template("sources.html", log=log, errors=db.recent_errors(conn()), crawl_memory=mem,
                               host_memory=scheduler.memory())

    # --------------------------------------------------------------- admin

    RUNNABLE = ("submissions", "news", "repos", "sites", "embed", "overlaps", "update")

    def admin_note(action, target=""):
        conn().execute("INSERT INTO admin_log (at, who, action, target) VALUES (?, ?, ?, ?)",
                       (datetime.now(timezone.utc).replace(microsecond=0).isoformat(), auth.current_user()["login"], action, target[:300]))
        conn().commit()

    def back(default="/"):
        ref = request.form.get("back") or request.referrer or default
        return redirect(ref if ref.startswith("/") or ref.startswith(request.host_url) else default)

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
        suspects = []
        if embeddings.available() and len(matrix("project")):
            try:
                lowest = embeddings.anchor_scores(matrix("project"))[:25]
                found = projects_by_id([i for i, _ in lowest])
                suspects = [{"project": found[i], "score": sc} for i, sc in lowest if i in found]
            except Exception as exc:
                app.logger.warning("anchor scores failed: %s", exc)
        return render_template("admin.html", pending=pending, runs=runs, actions=actions, stats=stats, runnable=RUNNABLE,
                               errors=db.recent_errors(conn(), 10), method=db.get_meta(conn(), "overlaps_method", "tfidf"),
                               vectors_on=embeddings.available(), suspects=suspects, memory=scheduler.memory())

    @app.route("/admin/run/<command>", methods=["POST"])
    @auth.admin_required
    def admin_run(command):
        if command not in RUNNABLE:
            abort(404)
        scheduler.run_command(app.config["STORE"], command)
        admin_note("run", command)
        return back("/admin")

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
        q, platform, source = a.get("q", "").strip(), a.get("platform", ""), a.getlist("source")
        kind = a.get("kind") if a.get("kind") in NEWS_KINDS else "news"
        rows, _ = search_news(q, platform, source, 1, FEED_ITEMS, kind=kind, language=a.get("language", ""), personal=False)
        what = describe([f"“{q}”" if q else "", PLATFORM_LABELS.get(platform, platform), ", ".join(source), a.get("language", ""),
                         {"releases": "releases", "discussions": "discussions", "all": "news, releases and discussions"}.get(kind, "")])
        entries = [{"id": n["url"], "title": n["title"], "link": n["url"], "updated": n["published"] or n["fetched"],
                    "summary": n["summary"], "author": n["source"],
                    "categories": [PLATFORM_LABELS.get(t, t) for t in n["platforms"].split()]} for n in rows]
        return feed_response("news", fmt, f"Amigadex news{': ' + what if what else ''}",
                             request.host_url.rstrip("/") + url_for("news_page", **{k: v for k, v in a.items() if v}),
                             entries, "Amiga news from every site, in one feed. Filter with ?q=, ?platform=, ?source=.")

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
                             request.host_url.rstrip("/") + url_for("projects_page", **{k: v for k, v in a.items() if v}),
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
                             request.host_url.rstrip("/") + url_for("sites_page", sort="new", **{k: v for k, v in a.items() if v}),
                             entries, "Amiga websites the crawler discovered, newest first. Filter with ?kind=, ?platform=.")

    # ----------------------------------------------------------------- API

    def as_dicts(rows, drop=("readme",)):
        return [{k: r[k] for k in r.keys() if k not in drop} for r in rows]

    @app.route("/api/news")
    def api_news():
        a = request.args
        rows, total = search_news(a.get("q", ""), a.get("platform", ""), a.get("source", ""), page_arg())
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
