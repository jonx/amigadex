import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from amigadex import db, news, repos, similarity  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code, self.headers = status, headers or {}
        self.content = body if isinstance(body, bytes) else body.encode()
        self.text = self.content.decode()
        self.ok = status < 400

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """Answers GETs from a {url-substring: FakeResponse} map; records every call."""

    def __init__(self, routes):
        self.routes, self.headers, self.calls = routes, {}, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        for key, resp in self.routes.items():
            if key in url:
                return resp
        return FakeResponse(404, b"{}")


READMES = {
    "alice/exfat-handler": "# exfat-handler\nMounts exFAT USB sticks and SD cards. Supports long file names and large files.",
    "bob/exfat-amiga": "# exfat-amiga\nMount exFAT volumes, USB sticks and SD cards, long file names.",
}


def github_session():
    routes = {f"/repos/{k}/readme": FakeResponse(200, v) for k, v in READMES.items()}
    routes["/readme"] = FakeResponse(404, b"{}")
    routes["/search/repositories"] = FakeResponse(200, (FIXTURES / "github_search.json").read_bytes())
    return FakeSession(routes)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


@pytest.fixture
def filled(conn):
    src = {"name": "Sample", "feed": "https://example.org/rss", "language": "en"}
    session = FakeSession({"example.org/rss": FakeResponse(200, (FIXTURES / "news.rss").read_bytes())})
    news.crawl(conn, [src], session=session, log=lambda *_: None)
    repos.crawl(conn, {"github": {"queries": ["topic:amiga"]}}, {}, log=lambda *_: None,
                sessions={"github": github_session()})
    similarity.compute_overlaps(conn, log=lambda *_: None)
    return conn
