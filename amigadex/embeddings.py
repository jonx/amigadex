"""Vector embeddings for projects and news, for search by meaning.

TF-IDF and BM25 match words; embeddings match what a text is about, so a
"C64 SID replayer" finds a "SID player" and a Czech news item about the same
release as an English one. Vectors come from the OpenAI embeddings API
(OPENAI_API_KEY in the environment; without it everything else still works
on words alone), reduced to a few hundred dimensions, and live as BLOBs in
SQLite. Similarity is a dot product over an in-memory numpy matrix: ten
thousand projects take ten megabytes and a millisecond, no vector database.

Each stored vector remembers a hash of the text it was made from, so a crawl
only pays for what is new or changed.
"""

import hashlib
import os
import re
import time

import numpy as np
import requests

MODEL = os.environ.get("AMIGADEX_EMBED_MODEL", "text-embedding-3-small")
DIMENSIONS = int(os.environ.get("AMIGADEX_EMBED_DIMENSIONS", "256"))
MAX_PER_RUN = int(os.environ.get("AMIGADEX_EMBED_MAX_PER_RUN", "6000"))   # a cost ceiling per crawl
BATCH = 64
TEXT_CHARS = 2500            # about 600 tokens; enough to say what a project is
API_URL = "https://api.openai.com/v1/embeddings"


def api_key():
    return os.environ.get("OPENAI_API_KEY", "").strip()


def available():
    return bool(api_key())


# ------------------------------------------------------------- the texts

def _clean(text):
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)|```.*?```|<[^>]+>|https?://\S+", " ", text or "", flags=re.S)
    return re.sub(r"\s+", " ", text).strip()


def project_text(row):
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", row["name"]).replace("-", " ").replace("_", " ")
    parts = [name, row["description"] or "", ("topics: " + row["topics"]) if row["topics"] else "", _clean(row["readme"])]
    return " . ".join(p for p in parts if p)[:TEXT_CHARS]


def news_text(row):
    return " . ".join(p for p in (row["title"], row["summary"]) if p)[:TEXT_CHARS]


def text_hash(text):
    return hashlib.sha1(f"{MODEL}/{DIMENSIONS}:{text}".encode()).hexdigest()[:16]


# ------------------------------------------------------------- the API

class Client:
    def __init__(self, key=None, session=None, log=print, sleep=time.sleep):
        self.key = key or api_key()
        self.s = session or requests.Session()
        self.log, self.sleep = log, sleep

    def embed(self, texts):
        """Return one float32 unit vector per text, in order."""
        out = []
        for i in range(0, len(texts), BATCH):
            out.extend(self._call([t or " " for t in texts[i:i + BATCH]]))
        return out

    def _call(self, batch):
        for attempt in range(5):
            r = self.s.post(API_URL, json={"model": MODEL, "input": batch, "dimensions": DIMENSIONS},
                            headers={"Authorization": f"Bearer {self.key}"}, timeout=60)
            if r.status_code == 200:
                data = sorted(r.json()["data"], key=lambda d: d["index"])
                return [_unit(np.asarray(d["embedding"], dtype=np.float32)) for d in data]
            if r.status_code in (429, 500, 502, 503, 504):
                wait = int(r.headers.get("Retry-After") or 2 ** attempt)
                self.log(f"[embed] HTTP {r.status_code}, retrying in {wait}s")
                self.sleep(wait)
                continue
            raise RuntimeError(f"embeddings API: HTTP {r.status_code}: {r.text[:200]}")
        raise RuntimeError("embeddings API: gave up after 5 attempts")


def _unit(v):
    n = float(np.linalg.norm(v))
    return v / n if n else v


# ------------------------------------------------------------- storage

def update(conn, client=None, log=print, limit=MAX_PER_RUN):
    """Embed new or changed projects and news; drop vectors of rows that are gone. Returns how many were embedded."""
    if client is None:
        if not available():
            log("[embed] no OPENAI_API_KEY, skipping")
            return 0
        client = Client(log=log)
    conn.execute("DELETE FROM embeddings WHERE kind='project' AND id NOT IN (SELECT id FROM projects)")
    conn.execute("DELETE FROM embeddings WHERE kind='news' AND id NOT IN (SELECT id FROM news)")
    conn.commit()
    done = 0
    for kind, sql, to_text in (
        ("project", "SELECT id, name, description, topics, readme FROM projects", project_text),
        ("news", "SELECT id, title, summary FROM news", news_text),
    ):
        known = dict(conn.execute("SELECT id, text_hash FROM embeddings WHERE kind = ?", (kind,)).fetchall())
        todo = []
        for r in conn.execute(sql):
            text = to_text(r)
            h = text_hash(text)
            if known.get(r["id"]) != h:
                todo.append((r["id"], text, h))
        todo = todo[: max(0, limit - done)]
        for i in range(0, len(todo), BATCH * 4):
            chunk = todo[i:i + BATCH * 4]
            vecs = client.embed([t for _, t, _ in chunk])
            conn.executemany(
                "INSERT OR REPLACE INTO embeddings (kind, id, model, dim, vec, text_hash) VALUES (?, ?, ?, ?, ?, ?)",
                [(kind, i_, MODEL, DIMENSIONS, v.tobytes(), h) for (i_, _, h), v in zip(chunk, vecs)])
            conn.commit()
            done += len(chunk)
            log(f"[embed] {kind}: {min(i + len(chunk), len(todo))}/{len(todo)}")
    log(f"[embed] {done} vectors computed")
    return done


class Matrix:
    """All vectors of one kind, as a matrix for fast similarity."""

    def __init__(self, conn, kind):
        rows = conn.execute("SELECT id, vec FROM embeddings WHERE kind = ? AND dim = ? ORDER BY id", (kind, DIMENSIONS)).fetchall()
        self.ids = np.asarray([r["id"] for r in rows], dtype=np.int64)
        self.m = (np.stack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
                  if rows else np.zeros((0, DIMENSIONS), dtype=np.float32))
        self.pos = {int(i): n for n, i in enumerate(self.ids)}

    def __len__(self):
        return len(self.ids)

    def search(self, vec, limit=50, exclude=None):
        """[(id, cosine)] best first."""
        if not len(self.ids):
            return []
        scores = self.m @ vec
        if exclude is not None and exclude in self.pos:
            scores[self.pos[exclude]] = -1.0
        k = min(limit, len(scores))
        top = np.argpartition(-scores, k - 1)[:k]
        top = top[np.argsort(-scores[top])]
        return [(int(self.ids[i]), float(scores[i])) for i in top]

    def vector(self, id_):
        n = self.pos.get(int(id_))
        return self.m[n] if n is not None else None


def stamp(conn, kind):
    """Changes whenever the stored vectors of a kind change: a cache key for Matrix."""
    return tuple(conn.execute("SELECT COUNT(*), MAX(rowid) FROM embeddings WHERE kind = ?", (kind,)).fetchone())


def rrf(*rankings, k=60):
    """Reciprocal rank fusion of several [id, ...] lists (best first). Returns [(id, score)] best first."""
    scores = {}
    for ranking in rankings:
        for rank, id_ in enumerate(ranking, 1):
            scores[id_] = scores.get(id_, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


# ------------------------------------------------------------- anchors
#
# A cheap second opinion on relevance, independent of language: how close a
# project's vector is to "the Amiga computer" versus "a friend's website".

POSITIVE = ["Software, hardware, emulators, games, demos and tools for the Commodore Amiga computer, "
            "AmigaOS, AROS and MorphOS; 68k assembly; Workbench, Kickstart, Aminet"]
NEGATIVE = ["A personal website, gift, birthday page or school project made for a friend "
            "(amiga means friend in Spanish and Portuguese); a shop or portfolio",
            "Earrings, rings and hoops (aros in Spanish); jewellery"]
_anchors = {}


def anchor_scores(matrix, client=None):
    """[(id, score)] for every project, lowest first: cosine to the Amiga anchor minus the best friend/earrings anchor."""
    if not len(matrix):
        return []
    if "vectors" not in _anchors:
        client = client or Client()
        vecs = client.embed(POSITIVE + NEGATIVE)
        _anchors["vectors"] = (np.stack(vecs[:len(POSITIVE)]), np.stack(vecs[len(POSITIVE):]))
    pos, neg = _anchors["vectors"]
    score = (matrix.m @ pos.T).max(axis=1) - (matrix.m @ neg.T).max(axis=1)
    order = np.argsort(score)
    return [(int(matrix.ids[i]), float(score[i])) for i in order]
