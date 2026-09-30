import hashlib
import json
import re

import numpy as np
import pytest

from amigadex import embeddings
from amigadex.web import create_app

SYNONYMS = {"replayer": "player", "c64": "sid", "thumbdrive": "usb", "pendrive": "usb"}


class FakeClient:
    """Deterministic stand-in for the embeddings API: a hashed bag of words, unit length."""

    calls = []

    def __init__(self, key=None, session=None, log=print, sleep=None):
        pass

    def embed(self, texts):
        FakeClient.calls.append(len(texts))
        out = []
        for t in texts:
            v = np.zeros(embeddings.DIMENSIONS, dtype=np.float32)
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                w = SYNONYMS.get(w, w)
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % embeddings.DIMENSIONS] += 1
            out.append(embeddings._unit(v))
        return out


@pytest.fixture
def vectors(filled, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(embeddings, "Client", FakeClient)
    FakeClient.calls.clear()
    embeddings.update(filled, log=lambda *_: None)
    return filled


def test_update_embeds_only_new_or_changed(vectors):
    n_projects = vectors.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
    n_news = vectors.execute("SELECT COUNT(*) FROM news").fetchone()[0]
    assert vectors.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == n_projects + n_news
    assert embeddings.update(vectors, log=lambda *_: None) == 0                      # nothing changed
    vectors.execute("UPDATE projects SET description = 'now an exFAT thumbdrive tool' WHERE full_name = 'bob/exfat-amiga'")
    vectors.execute("DELETE FROM news WHERE id = (SELECT MIN(id) FROM news)")
    vectors.commit()
    assert embeddings.update(vectors, log=lambda *_: None) == 1
    assert vectors.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == n_projects + n_news - 1


def test_matrix_search_and_rrf(vectors):
    m = embeddings.Matrix(vectors, "project")
    alice = vectors.execute("SELECT id FROM projects WHERE full_name = 'alice/exfat-handler'").fetchone()[0]
    hits = m.search(FakeClient().embed(["handler for exfat usb sticks"])[0], limit=3)
    assert hits[0][0] == alice and hits[0][1] > hits[-1][1]
    assert m.search(m.vector(alice), limit=2, exclude=alice)[0][0] != alice
    assert [i for i, _ in embeddings.rrf([1, 2, 3], [3, 1, 4])][:2] == [1, 3]


def test_update_skips_without_key(filled, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert embeddings.update(filled, log=lambda *_: None) == 0
    assert filled.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0


def test_client_batches_and_retries():
    class Session:
        def __init__(self):
            self.n = 0

        def post(self, url, json=None, headers=None, timeout=None):
            self.n += 1
            if self.n == 1:
                return type("R", (), {"status_code": 429, "headers": {"Retry-After": "0"}, "text": ""})()
            data = [{"index": i, "embedding": [1.0] + [0.0] * (embeddings.DIMENSIONS - 1)} for i in range(len(json["input"]))]
            assert json["dimensions"] == embeddings.DIMENSIONS and headers["Authorization"] == "Bearer k"
            return type("R", (), {"status_code": 200, "headers": {}, "json": lambda self: {"data": data}})()

    s = Session()
    vecs = embeddings.Client("k", s, log=lambda *_: None, sleep=lambda t: None).embed(["a"] * (embeddings.BATCH + 1))
    assert len(vecs) == embeddings.BATCH + 1 and s.n == 3 and float(vecs[0][0]) == 1.0


def test_web_uses_vectors(vectors, monkeypatch):
    from amigadex import web
    monkeypatch.setattr(web, "CLOSE", 0.25)                       # bags of words overlap less than real embeddings
    c = create_app(vectors.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    # Hybrid project search: words and meaning fused; a synonym the words never see still ranks the right project.
    body = c.get("/projects?q=exfat+pendrive").data
    assert b"alice/exfat-handler" in body and b"quake-68k" not in body
    assert c.get("/api/projects?q=exfat").get_json()["total"] >= 2
    # Sorting by stars keeps the plain word search.
    assert c.get("/projects?q=exfat&sort=stars").status_code == 200
    # News: no word match falls back to meaning, and says so.
    r = c.get("/news?q=exfat+thumbdrive")
    assert b"closest in meaning" in r.data and b"exfat-handler" in r.data
    # Does it exist: vectors first, the shared words still explain the match.
    r = c.post("/check", data={"description": "mount exfat pendrive on aros"})
    assert b"by meaning" in r.data and b"exfat-handler" in r.data and b"Shared:" in r.data
    # Project page: neighbours by meaning.
    pid = vectors.execute("SELECT id FROM projects WHERE full_name='alice/exfat-handler'").fetchone()[0]
    r = c.get(f"/projects/{pid}")
    assert b"About the same thing" in r.data and b"bob/exfat-amiga" in r.data


def test_overlaps_from_vectors(vectors):
    from amigadex import similarity
    from amigadex import db as dbm
    from amigadex import web
    similarity.compute_overlaps(vectors, log=lambda *_: None)
    assert dbm.get_meta(vectors, "overlaps_method") == "vector"
    pairs = {frozenset((r["a"], r["b"])): r for r in vectors.execute("SELECT * FROM overlaps")}
    names = {r["id"]: r["full_name"] for r in vectors.execute("SELECT id, full_name FROM projects")}
    assert any({names[i] for i in k} == {"alice/exfat-handler", "bob/exfat-amiga"} for k in pairs)
    assert all(r["shared"] for r in pairs.values())                       # words still explain a vector match
    c = create_app(vectors.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    assert b"by meaning" in c.get("/overlaps").data


def test_anchor_scores_rank_the_friend_lowest(vectors, monkeypatch):
    from amigadex import repos
    repos.store(vectors, repos.finish({"forge": "github", "full_name": "x/amiga-friend", "url": "u", "name": "amiga-friend",
                                       "description": "birthday gift website for a friend", "topics": "", "language": "HTML",
                                       "stars": 0, "forks": 0, "is_fork": 0, "archived": 0, "license": "", "created": None,
                                       "pushed": None, "readme": ""}))
    vectors.commit()
    embeddings.update(vectors, log=lambda *_: None)
    embeddings._anchors.clear()
    m = embeddings.Matrix(vectors, "project")
    lowest = embeddings.anchor_scores(m)
    name = vectors.execute("SELECT full_name FROM projects WHERE id = ?", (lowest[0][0],)).fetchone()[0]
    assert name == "x/amiga-friend"
    embeddings._anchors.clear()


def test_with_vectors_the_big_index_is_never_built(vectors, monkeypatch):
    from amigadex import similarity, web
    monkeypatch.setattr(similarity, "load_index", lambda conn: (_ for _ in ()).throw(AssertionError("TF-IDF index built")))
    monkeypatch.setattr(web, "CLOSE", 0.25)
    similarity.compute_overlaps(vectors, log=lambda *_: None)                 # vector branch: light terms only
    assert vectors.execute("SELECT COUNT(*) FROM overlaps WHERE shared != ''").fetchone()[0] > 0
    c = create_app(vectors.execute("PRAGMA database_list").fetchone()["file"]).test_client()
    r = c.post("/check", data={"description": "mount exfat pendrive on aros"})
    assert r.status_code == 200 and b"exfat-handler" in r.data and b"Shared:" in r.data
