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


def compute_overlaps(conn, threshold=0.35, per_project=10, log=print):
    """Rebuild the overlaps table. Returns the number of pairs stored."""
    index = load_index(conn)
    pairs = {}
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
    conn.commit()
    log(f"[overlaps] {len(pairs)} pairs above {threshold} among {len(index.vectors)} projects")
    return len(pairs)


def clusters(conn, min_score=0.45):
    """Group overlapping projects into connected components (union-find), biggest first."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in conn.execute("SELECT a, b FROM overlaps WHERE score >= ?", (min_score,)):
        parent[find(r["a"])] = find(r["b"])
    groups = defaultdict(list)
    for x in list(parent):
        groups[find(x)].append(x)
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)
