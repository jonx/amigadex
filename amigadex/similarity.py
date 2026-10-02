"""Find projects that do the same thing.

TF-IDF over name, description, topics and the start of the README, then cosine
similarity through an inverted index (no n^2 loop, no numpy). Good enough for
tens of thousands of projects and easy to reason about: every match can show
the words that caused it.
"""

import math
import re
from collections import Counter, defaultdict

# Words that appear in almost every Amiga repo and say nothing about what it does.
STOPWORDS = set("""
a an and are as at be by for from has have in is it its of on or that the this to was were will with
you your we our can not no all any use using used also into more other only than then there these
they which who how what when where why about via per just like some such very so
amiga amigaos aros morphos os os3 os4 aos3 aos4 m68k 68k 68000 680x0 ppc classic commodore
project repo repository source code sources github gitlab codeberg readme license mit gpl gplv2 gplv3 lgpl bsd
version release releases build building install installation make makefile cmake file files directory
support supports supported new old based work works working version v1 v2 v3 x86 linux windows macos
http https www com org net html md png jpg img src href
""".split())

TOKEN_RE = re.compile(r"[a-z][a-z0-9+#]{1,30}")
_MD_NOISE = re.compile(r"!\[[^\]]*\]\([^)]*\)|\[[^\]]*\]\([^)]*\)|```.*?```|`[^`]*`|https?://\S+|<[^>]+>", re.S)


def tokens(text):
    return [t for t in TOKEN_RE.findall(_MD_NOISE.sub(" ", text.lower())) if t not in STOPWORDS]


def document(name, description, topics, readme):
    """Weight fields by how much they say: name and topics are dense, README is noisy."""
    name_words = re.sub(r"([a-z])([A-Z])", r"\1 \2", name).replace("-", " ").replace("_", " ")
    tf = Counter()
    for weight, text in ((3, name_words), (3, topics), (2, description), (1, readme[:3000])):
        for t in tokens(text):
            tf[t] += weight
    return tf


class Index:
    def __init__(self, docs, max_df=0.15, min_df_cap=50):
        """`docs` maps id -> Counter of term weights.

        Terms in more than max_df of the docs carry no signal and are dropped,
        but never below min_df_cap docs so small indexes keep their vocabulary.
        """
        n = max(len(docs), 1)
        df = Counter(t for tf in docs.values() for t in tf)
        limit = max(min_df_cap, int(max_df * n))
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1 for t, c in df.items() if c <= limit}
        self.vectors = {i: self._vector(tf) for i, tf in docs.items()}
        self.postings = defaultdict(list)
        for i, vec in self.vectors.items():
            for t, w in vec.items():
                self.postings[t].append((i, w))

    def _vector(self, tf):
        vec = {t: (1 + math.log(c)) * self.idf[t] for t, c in tf.items() if t in self.idf}
        norm = math.sqrt(sum(w * w for w in vec.values())) or 1.0
        return {t: w / norm for t, w in vec.items()}

    def query(self, tf, limit=20):
        """Return [(id, score, shared_terms)] most similar to the term counter `tf`."""
        return self.rank(self._vector(tf), limit)

    def neighbours(self, i, limit=10):
        return self.rank(self.vectors[i], limit, exclude=i)

    def rank(self, vec, limit, exclude=None):
        scores, why = defaultdict(float), defaultdict(list)
        for t, w in vec.items():
            for j, w2 in self.postings.get(t, ()):
                if j != exclude:
                    scores[j] += w * w2
                    why[j].append((w * w2, t))
        best = sorted(scores.items(), key=lambda kv: -kv[1])[:limit]
        return [(j, s, [t for _, t in sorted(why[j], reverse=True)[:6]]) for j, s in best]


def load_index(conn):
    docs = {
        r["id"]: document(r["name"], r["description"], r["topics"], r["readme"])
        for r in conn.execute("SELECT id, name, description, topics, readme FROM projects")
    }
    return Index(docs)


# Scores mean different things depending on how the pairs were computed:
# (same thing, related) thresholds per method. Vector cosines come from
# text-embedding-3-small, TF-IDF cosines from the index above.
THRESHOLDS = {"vector": (0.75, 0.55), "tfidf": (0.60, 0.35)}


def shared_terms(index, i, j, n=6):
    """The words that two projects' TF-IDF vectors have most in common: the human-readable reason for a match."""
    vi, vj = index.vectors.get(i, {}), index.vectors.get(j, {})
    return [t for _, t in sorted(((vi[t] * vj[t], t) for t in vi.keys() & vj.keys()), reverse=True)[:n]]


TOP_TERMS = 40


def query_terms(*texts, most=12):
    """The distinct telling words of a query, in order."""
    out = []
    for t in tokens(" ".join(x for x in texts if x)):
        if t not in out:
            out.append(t)
    return out[:most]


def _has(term, words):
    # "player" finds "players"; "ssh" finds "bebbossh" and "client" "tftpclient" (names glue words together);
    # a two-letter term must match a whole word
    return term in words or (len(term) >= 4 and any(w.startswith(term) for w in words)) \
        or (len(term) >= 3 and any(w.endswith(term) for w in words))


def coverage(terms, idf, name, description, topics, readme=""):
    """How much of a query a project's own words cover, 0..1: each query word counts by its rarity (idf),
    fully when the name, description or topics have it, half when only the README does."""
    if not terms:
        return 0.0
    name_words = re.sub(r"([a-z])([A-Z])", r"\1 \2", name or "").replace("-", " ").replace("_", " ")
    strong = set(tokens(" ".join((name_words, topics or "", description or ""))))
    weak = set(tokens((readme or "")[:3000]))
    weight = {t: min(idf.get(t, 1.0), IDF_CAP) for t in terms}     # a rare filler word ("sticks") must not dominate
    total = sum(weight.values())
    got = sum(weight[t] * (1.0 if _has(t, strong) else 0.5 if _has(t, weak) else 0.0) for t in terms)
    return got / total if total else 0.0


IDF_CAP = 4.0
SHORT_QUERY = 3          # a query of this many telling words or fewer is a few keywords, not an idea


def relevance(cosine, cover, n_terms):
    """How well a project answers a query, 0..1, from its meaning (cosine of text-embedding-3-small, where
    0.3 is unrelated and 0.75 the same thing) and its words. A short query ("midi", "ssh client") embeds
    poorly, so its words weigh more; a described idea is mostly a matter of meaning."""
    meaning = min(1.0, max(0.0, (cosine - 0.30) / 0.45))
    words = 0.7 if n_terms <= SHORT_QUERY else 0.3
    return (1 - words) * meaning + words * cover


def light_terms(name, description, topics, readme, top=TOP_TERMS):
    """A project's most telling words with their weights, from name, topics, description and README start.

    A few dozen words per project, so five thousand projects fit in a few
    megabytes: enough to explain a match without the full TF-IDF index.
    """
    return dict(document(name, description, topics, readme).most_common(top))


def light_docs(conn, top=TOP_TERMS):
    return {r["id"]: light_terms(r["name"], r["description"], r["topics"], r["readme"], top)
            for r in conn.execute("SELECT id, name, description, topics, readme FROM projects")}


def common_terms(a, b, n=6):
    """Words two light term lists share, the heaviest first."""
    return [t for _, t in sorted(((a[t] * b[t], t) for t in a.keys() & b.keys()), reverse=True)[:n]]


def compute_overlaps(conn, threshold=0.35, per_project=10, log=print):
    """Rebuild the overlaps table: each project's closest neighbours, by meaning when vectors exist, else by words.

    Returns the number of pairs stored. The method used is kept in meta
    (overlaps_method) so the site reads the scores with the right thresholds.
    """
    from . import db, embeddings

    matrix = embeddings.Matrix(conn, "project")
    pairs = {}
    if len(matrix) >= 2:
        # By meaning. The full TF-IDF index (hundreds of MB) is not built here: a few words per project suffice
        # to say what a pair has in common.
        method, floor = "vector", THRESHOLDS["vector"][1] - 0.05
        terms = light_docs(conn)
        n_docs = len(terms)
        for i in matrix.ids:
            i = int(i)
            for j, score in matrix.search(matrix.vector(i), per_project, exclude=i):
                if score >= floor:
                    key = (min(i, j), max(i, j))
                    if key not in pairs or pairs[key][0] < score:
                        pairs[key] = (score, common_terms(terms.get(i, {}), terms.get(j, {})))
    else:
        method = "tfidf"
        index = load_index(conn)
        n_docs = len(index.vectors)
        for i, vec in index.vectors.items():
            if not vec:
                continue
            for j, score, shared in index.neighbours(i, per_project):
                if score >= threshold:
                    key = (min(i, j), max(i, j))
                    if key not in pairs or pairs[key][0] < score:
                        pairs[key] = (score, shared)
    conn.execute("DELETE FROM overlaps")
    conn.executemany(
        "INSERT INTO overlaps (a, b, score, shared) VALUES (?, ?, ?, ?)",
        [(a, b, round(s, 4), " ".join(sh)) for (a, b), (s, sh) in pairs.items()],
    )
    db.set_meta(conn, "overlaps_method", method)
    conn.commit()
    log(f"[overlaps] {len(pairs)} pairs by {method} among {n_docs} projects")
    return len(pairs)


def thresholds(conn):
    from . import db
    return THRESHOLDS.get(db.get_meta(conn, "overlaps_method", "tfidf"), THRESHOLDS["tfidf"])


def owner(project):
    return project["full_name"].split("/")[0].lower()


def label(p, q, score, same, related):
    """How q relates to p: mirror (same author, same name), same author, copy (same name and description elsewhere),
    same thing, related."""
    if owner(p) == owner(q):
        return "mirror" if p["name"].lower() == q["name"].lower() else "same author"
    dp, dq = p["description"].strip().lower(), q["description"].strip().lower()
    if p["name"].lower() == q["name"].lower() and dp == dq or (dp == dq and len(dp) > 20):
        return "copy"
    return "same thing" if score >= same else "related"


def distinct(p, q):
    """True when q is another project, not a mirror, a copy or a sibling repository of p's author."""
    return label(p, q, 1.0, 1.0, 1.0) not in ("mirror", "same author", "copy")


def neighbourhood(conn, min_score):
    """{project id: {neighbour id: score}} over the overlaps at or above min_score, minus the pairs a
    maintainer dismissed as "not the same"."""
    nb = defaultdict(dict)
    for r in conn.execute(
            """SELECT a, b, score FROM overlaps o WHERE score >= ? AND NOT EXISTS (
                 SELECT 1 FROM verdicts v WHERE v.verdict = 'different'
                 AND ((v.project_id = o.a AND v.other_id = o.b) OR (v.project_id = o.b AND v.other_id = o.a)))""",
            (min_score,)):
        nb[r["a"]][r["b"]] = r["score"]
        nb[r["b"]][r["a"]] = r["score"]
    return nb


def verdict_map(conn):
    """{(id, id): verdict} in both directions."""
    out = {}
    for r in conn.execute("SELECT project_id, other_id, verdict FROM verdicts"):
        out[(r["project_id"], r["other_id"])] = r["verdict"]
        out.setdefault((r["other_id"], r["project_id"]), r["verdict"])
    return out


def families(conn, projects, per_family=5, mutual_top=5, limit=100):
    """Tight groups of projects that look like the same thing, most notable first.

    `projects` maps id -> row for every project in the overlaps. A family is a
    seed and the neighbours that are mutually among each other's closest, at
    the "same thing" threshold; members of one family are not reused, so a
    chain A-B-C never becomes one blob. Mirrors, copies and repositories of
    one author do not make a family, and a seed without a description does
    not either (it would only gather the other "amiga stuff").
    """
    same, _ = thresholds(conn)
    nb = neighbourhood(conn, same)
    top = {i: sorted(n, key=lambda j: -n[j])[:mutual_top] for i, n in nb.items()}
    seeds = sorted((i for i in nb if i in projects),
                   key=lambda i: (projects[i]["archived"], -(projects[i]["stars"] or 0), projects[i]["name"].lower()))
    used, out = set(), []
    verdicts = verdict_map(conn)
    for seed in seeds:
        if seed in used:
            continue
        p = projects[seed]
        if not p["description"].strip():
            continue
        members = [j for j in sorted(nb[seed], key=lambda j: -nb[seed][j])
                   if j not in used and j in projects and seed in top.get(j, ()) and distinct(p, projects[j])]
        members = members[:per_family]
        if not members:
            continue
        used.update([seed] + members)
        words = Counter()
        for r in conn.execute("SELECT shared FROM overlaps WHERE (a = ? AND b IN (%s)) OR (b = ? AND a IN (%s))"
                              % (",".join("?" * len(members)), ",".join("?" * len(members))),
                              [seed, *members, seed, *members]):
            words.update(r["shared"].split())
        out.append({"seed": p, "members": [{"project": projects[j], "score": nb[seed][j],
                                            "verdict": verdicts.get((seed, j))} for j in members],
                    "subject": [w for w, _ in words.most_common(5)]})
        if len(out) >= limit:
            break
    return out


def group_results(conn, rows):
    """Group search results that look like the same thing (families of a concept). Returns [[row, ...], ...], groups first."""
    same, related = thresholds(conn)
    ids = [r["id"] for r in rows]
    nb = neighbourhood(conn, (same + related) / 2)      # between "related" and "same thing": a concept is looser than a family
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    present = set(ids)
    for i in ids:
        for j in nb.get(i, ()):
            if j in present:
                parent[find(i)] = find(j)
    groups = defaultdict(list)
    for r in rows:
        groups[find(r["id"])].append(r)
    ordered = sorted(groups.values(), key=lambda g: (-len(g), ids.index(g[0]["id"])))
    return [sorted(g, key=lambda p: (p["archived"], -(p["stars"] or 0))) for g in ordered]
