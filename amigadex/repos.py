"""Discover Amiga-related open source projects on public forges.

GitHub (search API, needs a token for sane rate limits), GitLab and any
Gitea/Forgejo instance such as Codeberg. Every forge is normalised to the same
row shape so the rest of the site does not care where a project lives.
"""

import re
import time
from urllib.parse import quote
from datetime import date, timedelta

import emoji
import requests

from . import tagging
from .db import log_error
from .news import USER_AGENT, now_iso

README_BYTES = 8000
RELEVANT_RE = re.compile(
    r"(?<![a-z0-9])(amiga\w*|aros|icaros|morphos|amigaos\d?|aos[34]|workbench|kickstart|"
    r"uae|winuae|fs-uae|amiberry|pistorm|mc?68k|680[0-6]0|aminet|amigaone)(?![a-z0-9])",
    re.I,
)


# "Amiga" means "friend" in Spanish and Portuguese, "aros" means "rings", and
# the name searches on the forges return thousands of birthday pages, school
# projects and earring shops. A bare mention is therefore only a hint: a
# project is kept when it uses a term that exists nowhere but in the Amiga
# world, or when the mention sits in an English or computing context and the
# text does not read as Spanish or Portuguese.
# Bump when the rules below change: the next crawl then re-runs them over the stored projects.
RELEVANCE_VERSION = "3"

UNIQUE_RE = re.compile(
    r"(?<![a-z0-9])(?:amigaos\d?|amigados|amigaone|amigaguide|amigashell|aos[34]|morphos|icaros|aros-?exec|arosworld|"
    r"winuae|fs-uae|p-?uae|uae4\w+|amiberry|pistorm|aminet|os4depot|whdload|mc?68k|680[0-6]0|68080|"
    r"commodore|a500|a600|a1000|a1200|a2000|a3000|a4000|cd32|cdtv|kickstart|workbench\s?[123]\.\d|"
    r"\w+\.library|\w+\.device|\w+\.datatype|arexx|picasso96|cybergraph\w*|sana-?ii|protracker|octamed|tfmx|"
    r"guru\s?meditation|boing\s?ball|vampire\s?v[24]|apollo\s?68080|amigakit|hyperion\s?entertainment|amiga\s?forever|"
    r"lha|adf|hunk|amigabasic|vamiga|action\s?replay|amiga\s?(?:500|600|1000|1200|2000|3000|4000|cd32))(?![a-z0-9])",
    re.I,
)
MENTION_RE = re.compile(r"(?<![a-z0-9])(?:amigas?|aros)(?![a-z0-9])", re.I)
# Amiga vocabulary that is ambiguous on its own (a name, an acronym) but decisive next to a mention.
CONTEXT_RE = re.compile(
    r"(?<![a-z0-9])(?:workbench|uae|aga|ocs|ecs|agnus|denise|paula|blitter|copper|zorro|akiko|mui|rtg|ahi|p96|"
    r"hdf|dms|lzx|amos|blitz\s?basic|asm-?one|devpac|vbcc|vasm|bebbo|intuition|datatypes?|amigans?|amiga-?os|"
    r"assembl\w*|asm|emulat\w*|compil\w*|disassembl\w*|debugg\w*|drivers?|firmware|kernel|library|libraries|"
    r"toolchain|sdk|cross[- ]compil\w*|floppy|disk\s?image|rom|bios|cpu|fpga|verilog|vhdl|pcb|kicad|gerber|"
    r"schematics?|retro\w*|demoscene|intros?|cracktros?|trackers?|chiptunes?|samplers?|joysticks?|gamepads?|"
    r"scsi|ide|pcmcia|accelerators?|homebrew|bootloader|filesystems?|file\s?system|handlers?|"
    r"port(?:ed|ing)?\s+(?:of|to|from)|game\s?engine|68k|hdmi|vga|rgb|ethernet|arduino|raspberry|"
    r"cruncher|packer|decompil\w*|source\s?code|executables?|icons?|fonts?|font\s?editor|ascii)(?![a-z0-9])",
    re.I,
)
# "for Amiga", "the Amiga", "Amiga computers": English around the word, where Spanish has "mi amiga", "una amiga".
ENGLISH_RE = re.compile(
    r"(?<![a-z])(?:for|on|to|the|classic|native|original|real|old|vintage|any|your|an|hosted|running)\s+(?:amigas?|aros)(?![a-z])|"
    r"(?<![a-z])(?:amigas?|aros)\s+(?:computers?|systems?|machines?|users?|versions?|hardware|software|games?|"
    r"sources?|os|scene|community|coding|programming|development|demos?|music|mods?|modules?|video|audio|"
    r"graphics|screen|display|expansions?|memory|ram|keyboards?|mouse|mice|clients?|tools?|utilit\w+|"
    r"files?|disks?|ports?|builds?|research|operating|nightly|distribution|1000|500|600|1200|2000|3000|4000)(?![a-z])",
    re.I,
)
# Common Spanish and Portuguese words; two of them around a bare mention means a friend or an earring.
ROMANCE_RE = re.compile(
    r"(?<![a-z])(?:una|uno|para|por|con|del|los|las|mis|tus|sus|como|m[áa]s|amigos?|amigas|amig[áa]ve(?:l|is)|amig[ãa]o|"
    r"meu|minha|seu|sua|voc[êe]|n[ãa]o|uma|dos|das|nos|nas|ao|aos|ella|ellas|ellos|hola|ol[áa]|mejor|melhor|"
    r"projeto|proyecto|aplica[çc][ãa]o|aplicaci[óo]n|aplicativo|sitio|p[áa]gina|trabalho|trabajo|escola|escuela|"
    r"tienda|loja|feliz|anivers[áa]rio|cumplea[ñn]os|nossa|nuestra|criado|creado|feito|hecho|landing|"
    r"peque[ñn][oa]|permite|sistema|gastos|clientes|evento|informaci[óo]n|atividade|actividad|disciplina|"
    r"instituto|querida|regalo|presente|homenagem|estudiante|estudante|legendarios|medida)(?![a-z])",
    re.I,
)
CODE_LANGUAGES = {"c", "c++", "assembly", "rust", "go", "pascal", "makefile", "shell", "verilog", "vhdl", "systemverilog",
                  "kicad layout", "kicad schematic", "objective-c", "lua", "basic", "amos", "e", "modula-2", "oberon",
                  "ada", "fortran", "cmake", "m4", "nim", "zig", "d", "freebasic", "haxe", "rexx", "batchfile", "tcl"}


def clean_description(text):
    """GitHub descriptions carry emoji shortcodes (:closed_lock_with_key:); turn them into the characters."""
    return " ".join(emoji.emojize(text or "", language="alias").split())


def is_relevant(row):
    blob = " ".join((row["name"], row["description"], row["topics"], row["readme"][:3000]))
    if UNIQUE_RE.search(blob):
        return True
    if not MENTION_RE.search(blob):
        return False
    if len(ROMANCE_RE.findall(blob)) >= 2:
        return False
    return bool(CONTEXT_RE.search(blob) or ENGLISH_RE.search(blob)
                or (row.get("language") or "").lower() in CODE_LANGUAGES)


def finish(row):
    """Derive platforms and category once the raw fields are filled in."""
    blob = (row["name"], row["description"], row["topics"], row["readme"][:3000])
    row["platforms"] = " ".join(tagging.platforms(*blob))
    row["category"] = tagging.category(row["topics"], row["description"], row["name"])
    return row


# --------------------------------------------------------------------- GitHub

class GitHub:
    API = "https://api.github.com"

    # GitHub allows 30 searches a minute with a token, 10 without, and adds a
    # "secondary" limit on bursts. Spacing the searches keeps under both.
    SEARCH_INTERVAL = {True: 2.5, False: 7.0}

    def __init__(self, token=None, session=None, log=print, sleep=time.sleep, clock=time.monotonic):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"
        self.log, self.sleep, self.clock = log, sleep, clock
        self.search_interval = self.SEARCH_INTERVAL[bool(token)]
        self._last_search = None

    def _pace(self, path):
        if not path.startswith("/search/"):
            return
        if self._last_search is not None:
            wait = self._last_search + self.search_interval - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last_search = self.clock()

    def _get(self, path, **params):
        for _ in range(5):
            self._pace(path)
            r = self.s.get(self.API + path, params=params, timeout=30)
            if r.status_code not in (403, 429):
                return r
            if r.headers.get("X-RateLimit-Remaining") == "0":
                # Primary limit: wait for the window to reset.
                wait = max(1, int(r.headers.get("X-RateLimit-Reset", time.time() + 60)) - int(time.time())) + 1
            elif r.headers.get("Retry-After"):
                # Secondary limit: GitHub says how long to back off.
                wait = int(r.headers["Retry-After"]) + 1
            elif r.status_code == 429:
                wait = 60
            else:
                return r                                  # a plain 403 is not a rate limit
            self.log(f"[github] rate limited ({r.status_code}), sleeping {wait}s")
            self.sleep(min(wait, 900))
        return r

    def search(self, query, created=None):
        """Yield every repo for `query`, slicing by creation date past GitHub's 1000-result cap."""
        lo, hi = created or (date(2007, 1, 1), date.today())
        q = f"{query} created:{lo.isoformat()}..{hi.isoformat()}"
        r = self._get("/search/repositories", q=q, per_page=100, page=1)
        r.raise_for_status()
        data = r.json()
        if data["total_count"] > 1000 and hi > lo:
            mid = lo + (hi - lo) // 2
            yield from self.search(query, (lo, mid))
            yield from self.search(query, (mid + timedelta(days=1), hi))
            return
        items, page = data["items"], 1
        while True:
            yield from items
            if len(items) < 100 or page * 100 >= data["total_count"]:
                return
            page += 1
            r = self._get("/search/repositories", q=q, per_page=100, page=page)
            r.raise_for_status()
            items = r.json()["items"]

    def fork_info(self, item):
        """(the forked project's full name, commits the fork has of its own), or ("", 0) when GitHub cannot say."""
        r = self._get(f"/repos/{item['full_name']}")
        parent = (r.json() if r.status_code == 200 else {}).get("parent") or {}
        if not parent.get("full_name"):
            return "", 0
        own = r.json()
        base = f"{parent['full_name'].split('/')[0]}:{parent.get('default_branch', 'master')}"
        head = f"{own['full_name'].split('/')[0]}:{own.get('default_branch', 'master')}"
        c = self._get(f"/repos/{item['full_name']}/compare/{quote(base, safe=':')}...{quote(head, safe=':')}")
        ahead = int((c.json() if c.status_code == 200 else {}).get("ahead_by", 0) or 0)
        return parent["full_name"], ahead

    def readme(self, full_name):
        r = self.s.get(f"{self.API}/repos/{full_name}/readme",
                       headers={"Accept": "application/vnd.github.raw+json"}, timeout=30)
        return r.text[:README_BYTES] if r.status_code == 200 else ""

    @staticmethod
    def normalise(item):
        return {
            "forge": "github",
            "full_name": item["full_name"],
            "url": item["html_url"],
            "homepage": item.get("homepage") or "",
            "name": item["name"],
            "description": clean_description(item.get("description")),
            "topics": " ".join(item.get("topics") or []),
            "language": item.get("language") or "",
            "stars": item.get("stargazers_count", 0),
            "forks": item.get("forks_count", 0),
            "is_fork": int(bool(item.get("fork"))),
            "archived": int(bool(item.get("archived"))),
            "license": ((item.get("license") or {}).get("spdx_id") or "").replace("NOASSERTION", ""),
            "created": item.get("created_at"),
            "pushed": item.get("pushed_at"),
            "readme": "",
        }


# --------------------------------------------------------------------- GitLab

class GitLab:
    def __init__(self, base="https://gitlab.com", token=None, session=None, log=print):
        self.base = base.rstrip("/")
        self.s = session or requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        if token:
            self.s.headers["PRIVATE-TOKEN"] = token
        self.log = log

    def search(self, query):
        """`query` is either 'topic:<name>' or free text."""
        params = {"per_page": 100, "simple": "true", "order_by": "last_activity_at"}
        if query.startswith("topic:"):
            params["topic"] = query[6:]
        else:
            params["search"] = query
        page = 1
        while page <= 20:
            r = self.s.get(f"{self.base}/api/v4/projects", params={**params, "page": page}, timeout=30)
            r.raise_for_status()
            items = r.json()
            yield from items
            if len(items) < 100:
                return
            page += 1

    def readme(self, item):
        url = item.get("readme_url")
        if not url:
            return ""
        raw = url.replace("/-/blob/", "/-/raw/")
        r = self.s.get(raw, timeout=30)
        return r.text[:README_BYTES] if r.ok else ""

    def normalise(self, item):
        return {
            "forge": "gitlab" if "gitlab.com" in self.base else self.base.split("//")[-1],
            "full_name": item["path_with_namespace"],
            "url": item["web_url"],
            "homepage": "",
            "name": item["name"],
            "description": clean_description(item.get("description")),
            "topics": " ".join(item.get("topics") or item.get("tag_list") or []),
            "language": "",
            "stars": item.get("star_count", 0),
            "forks": item.get("forks_count", 0),
            "is_fork": int("forked_from_project" in item),
            "archived": int(bool(item.get("archived"))),
            "license": "",
            "created": item.get("created_at"),
            "pushed": item.get("last_activity_at"),
            "readme": "",
        }


# ------------------------------------------------------- Gitea / Forgejo

class Gitea:
    def __init__(self, base="https://codeberg.org", name="codeberg", token=None, session=None, log=print):
        self.base, self.name = base.rstrip("/"), name
        self.s = session or requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        if token:
            self.s.headers["Authorization"] = f"token {token}"
        self.log = log

    def search(self, query):
        params = {"limit": 50}
        if query.startswith("topic:"):
            params.update(q=query[6:], topic="true")
        else:
            params.update(q=query, includeDesc="true")
        page = 1
        while page <= 20:
            r = self.s.get(f"{self.base}/api/v1/repos/search", params={**params, "page": page}, timeout=30)
            r.raise_for_status()
            items = r.json().get("data", [])
            yield from items
            if len(items) < 50:
                return
            page += 1

    def readme(self, item):
        branch = item.get("default_branch") or "main"
        r = self.s.get(f"{self.base}/api/v1/repos/{item['full_name']}/raw/README.md", params={"ref": branch}, timeout=30)
        return r.text[:README_BYTES] if r.ok else ""

    def normalise(self, item):
        return {
            "forge": self.name,
            "full_name": item["full_name"],
            "url": item["html_url"],
            "homepage": item.get("website") or "",
            "name": item["name"],
            "description": clean_description(item.get("description")),
            "topics": " ".join(item.get("topics") or []),
            "language": item.get("language") or "",
            "stars": item.get("stars_count", 0),
            "forks": item.get("forks_count", 0),
            "is_fork": int(bool(item.get("fork"))),
            "archived": int(bool(item.get("archived"))),
            "license": "",
            "created": item.get("created_at"),
            "pushed": item.get("updated_at"),
            "readme": "",
        }


# ---------------------------------------------------------------- storage

def known_pushed(conn, forge, full_name):
    row = conn.execute("SELECT pushed, readme FROM projects WHERE forge=? AND full_name=?", (forge, full_name)).fetchone()
    return (row["pushed"], row["readme"]) if row else (None, None)


def trusted(full_name, orgs):
    """True when the repository belongs to an organisation whose every repository is about the Amiga."""
    return full_name.split("/", 1)[0].lower() in orgs


def known_fork(conn, forge, full_name):
    row = conn.execute("SELECT pushed, fork_of, ahead FROM projects WHERE forge=? AND full_name=?", (forge, full_name)).fetchone()
    return (row["pushed"], row["fork_of"], row["ahead"]) if row else (None, "", 0)


def store(conn, row):
    row = {"homepage": "", "fork_of": "", "ahead": 0, **row, "fetched": now_iso()}
    conn.execute(
        """INSERT INTO projects (forge, full_name, url, homepage, name, description, topics, language, stars, forks,
                                 is_fork, archived, license, created, pushed, readme, platforms, category, fetched,
                                 fork_of, ahead)
           VALUES (:forge, :full_name, :url, :homepage, :name, :description, :topics, :language, :stars, :forks,
                   :is_fork, :archived, :license, :created, :pushed, :readme, :platforms, :category, :fetched,
                   :fork_of, :ahead)
           ON CONFLICT(forge, full_name) DO UPDATE SET
             fork_of=excluded.fork_of, ahead=excluded.ahead,
             url=excluded.url, homepage=excluded.homepage, name=excluded.name, description=excluded.description, topics=excluded.topics,
             language=excluded.language, stars=excluded.stars, forks=excluded.forks, is_fork=excluded.is_fork,
             archived=excluded.archived, license=excluded.license, pushed=excluded.pushed,
             readme=excluded.readme, category=excluded.category,
             platforms=COALESCE((SELECT f.platforms FROM platform_fixes f WHERE f.project_id = projects.id), excluded.platforms),
             fetched=excluded.fetched""",
        row,
    )


def _ingest(conn, forge_name, items, normalise, fetch_readme, include_forks, seen, log, orgs=frozenset(), fork_info=None):
    """`orgs`: trusted organisations (lower case). Their repositories skip the relevance filter, and their forks
    are kept when they carry commits of their own over the project they fork (`fork_info` says which and how many):
    that is where a port lives. A fork with nothing of its own is a mirror, and stays out."""
    count = 0
    for item in items:
        row = normalise(item)
        key = (row["forge"], row["full_name"])
        is_trusted = trusted(row["full_name"], orgs)
        if key in seen or (row["is_fork"] and not include_forks and not (is_trusted and fork_info)):
            continue
        seen.add(key)
        rej = conn.execute("SELECT pushed FROM rejected WHERE forge=? AND full_name=?", key).fetchone()
        if rej is not None and rej["pushed"] == row["pushed"]:
            continue
        if row["is_fork"] and is_trusted and fork_info:
            pushed, fork_of, ahead = known_fork(conn, *key)
            if pushed != row["pushed"] or not fork_of:
                fork_of, ahead = fork_info(item)
            if not fork_of or ahead <= 0:
                conn.execute("INSERT OR REPLACE INTO rejected VALUES (?, ?, ?)", (*key, row["pushed"]))
                conn.commit()
                continue
            row["fork_of"], row["ahead"] = fork_of, ahead
        pushed, readme = known_pushed(conn, *key)
        # README only when the repo is new or has moved since last time: saves API quota.
        row["readme"] = readme if readme is not None and pushed == row["pushed"] else fetch_readme(item)
        if not is_trusted and not is_relevant(row):
            conn.execute("INSERT OR REPLACE INTO rejected VALUES (?, ?, ?)", (*key, row["pushed"]))
            conn.commit()
            continue
        store(conn, finish(row))
        conn.commit()            # before the next request: the database is never locked while waiting on a forge
        count += 1
        if count % 50 == 0:
            log(f"[{forge_name}] {count} projects so far")
    conn.commit()
    return count


def reclassify(conn, log=print):
    """Re-run the relevance filter over the stored projects, after its rules changed.

    Dropped projects go to `rejected`, so the next crawl skips them until they
    are pushed again. Returns (kept, dropped).
    """
    kept = dropped = 0
    from . import db
    orgs = {o for o in (db.get_meta(conn, "trusted_orgs") or "").split() if o}
    rows = conn.execute("SELECT id, forge, full_name, name, description, topics, language, readme, pushed FROM projects").fetchall()
    for r in rows:
        if trusted(r["full_name"], orgs) or is_relevant(dict(r)):
            kept += 1
            if clean_description(r["description"]) != r["description"]:      # older rows kept emoji shortcodes
                conn.execute("UPDATE projects SET description = ? WHERE id = ?", (clean_description(r["description"]), r["id"]))
            continue
        conn.execute("DELETE FROM projects WHERE id = ?", (r["id"],))
        conn.execute("INSERT OR REPLACE INTO rejected VALUES (?, ?, ?)", (r["forge"], r["full_name"], r["pushed"]))
        dropped += 1
    conn.commit()
    log(f"[repos] reclassify (rules v{RELEVANCE_VERSION}): {kept} kept, {dropped} dropped")
    return kept, dropped


def reclassify_if_rules_changed(conn, log=print):
    from . import db
    if db.get_meta(conn, "relevance_version") != RELEVANCE_VERSION:
        reclassify(conn, log)
        db.set_meta(conn, "relevance_version", RELEVANCE_VERSION)
        conn.commit()
        return True
    return False


def crawl(conn, config, tokens, log=print, sessions=None, sleep=time.sleep):
    """`config` is the [repos] table of sources.toml; `tokens` maps forge -> token."""
    reclassify_if_rules_changed(conn, log)
    sessions = sessions or {}
    include_forks = config.get("include_forks", False)
    orgs = frozenset(o.lower() for o in config.get("trusted_orgs", []))
    from . import db
    db.set_meta(conn, "trusted_orgs", " ".join(sorted(orgs)))
    seen, total = set(), 0

    def run(label, fn):
        nonlocal total
        if db.paused(conn, "repos", label):
            return                                     # failing run after run (Codeberg's 429), or paused by an admin
        started = now_iso()
        try:
            n = fn()
            total += n
            ok, msg = True, f"{n} projects"
        except Exception as exc:
            n, ok, msg = 0, False, f"{type(exc).__name__}: {exc}"
            log_error(conn, f"repos {label}", exc, log)
        conn.execute(
            "INSERT INTO crawl_log (kind, source, started, ok, items, message) VALUES ('repos', ?, ?, ?, ?, ?)",
            (label, started, ok, n, msg[:500]),
        )
        conn.commit()
        if not ok:
            pause = db.pause_after_failure(conn, "repos", label, msg)
            if pause:
                msg += f" (paused for {pause['hours']} h)"
        log(f"[repos] {label}: {msg}")

    gh_cfg = config.get("github", {})
    if gh_cfg.get("enabled", True):
        gh = GitHub(tokens.get("github"), sessions.get("github"), log, sleep)
        for q in gh_cfg.get("queries", []):
            org = q[len("org:"):].strip().lower() if q.startswith("org:") else ""
            # GitHub's search leaves forks out unless asked; a trusted organisation's ports are forks
            search_q = f"{q} fork:true" if org in orgs else q
            run(f"github {q}", lambda q=search_q: _ingest(
                conn, "github", gh.search(q), gh.normalise,
                lambda item: gh.readme(item["full_name"]), include_forks, seen, log, orgs, gh.fork_info))

    for inst in config.get("gitlab", []):
        if not inst.get("enabled", True):
            continue
        gl = GitLab(inst.get("base", "https://gitlab.com"), tokens.get("gitlab"), sessions.get("gitlab"), log)
        for q in inst.get("queries", []):
            run(f"gitlab {q}", lambda q=q: _ingest(
                conn, "gitlab", gl.search(q), gl.normalise, gl.readme, include_forks, seen, log))

    for inst in config.get("gitea", []):
        if not inst.get("enabled", True):
            continue
        gt = Gitea(inst["base"], inst["name"], tokens.get(inst["name"]), sessions.get(inst["name"]), log)
        for q in inst.get("queries", []):
            run(f"{inst['name']} {q}", lambda q=q: _ingest(
                conn, inst["name"], gt.search(q), gt.normalise, gt.readme, include_forks, seen, log))

    return total
