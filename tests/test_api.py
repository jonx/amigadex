import base64
import hashlib
import json
import random
import time

import pytest

from amigadex import oidc
from amigadex.web import create_app
from conftest import FakeResponse


def _prime(rnd, bits):
    def probable(n):
        if n % 2 == 0:
            return False
        d, r = n - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(20):
            x = pow(rnd.randrange(2, n - 1), d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                return False
        return True
    while True:
        n = rnd.getrandbits(bits) | (1 << (bits - 1)) | 1
        if probable(n):
            return n


def _b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Signer:
    """A throwaway 2048-bit RSA key standing in for GitHub's, and the JWKS that publishes it."""

    def __init__(self, kid="k1", seed=7):
        rnd, e = random.Random(seed), 65537
        while True:
            p, q = _prime(rnd, 1024), _prime(rnd, 1024)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e:
                break
        self.n, self.e, self.d, self.kid = p * q, e, pow(e, -1, phi), kid

    def jwk(self):
        return {"kty": "RSA", "kid": self.kid, "alg": "RS256", "e": _b64(self.e.to_bytes(3, "big")),
                "n": _b64(self.n.to_bytes(256, "big"))}

    def token(self, **claims):
        head = _b64(json.dumps({"alg": "RS256", "kid": self.kid, "typ": "JWT"}).encode())
        body = _b64(json.dumps(claims).encode())
        digest = oidc._DIGEST_INFO + hashlib.sha256(f"{head}.{body}".encode()).digest()
        em = b"\x00\x01" + b"\xff" * (256 - len(digest) - 3) + b"\x00" + digest
        sig = pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(256, "big")
        return f"{head}.{body}.{_b64(sig)}"


class FakeGitHub:
    def __init__(self, *signers):
        self.signers, self.calls = signers, 0

    def get(self, url, timeout=None):
        assert url == oidc.JWKS_URL
        self.calls += 1
        return FakeResponse(200, json.dumps({"keys": [s.jwk() for s in self.signers]}))


GOOD = {"iss": oidc.ISSUER, "aud": "amigadex", "repository": "jonx/amigadex", "ref": "refs/heads/main",
        "job_workflow_ref": "jonx/amigadex/.github/workflows/crawl.yml@refs/heads/main", "actor": "jonx", "run_id": "42"}


@pytest.fixture(scope="module")
def signer():
    return Signer()


def claims(**over):
    now = time.time()
    return {**GOOD, "iat": now, "nbf": now, "exp": now + 300, **over}


def test_a_github_token_is_checked_for_signature_and_origin(signer):
    oidc._cache.update(at=0.0, keys={})
    gh = FakeGitHub(signer)
    assert oidc.verify(signer.token(**claims()), "jonx/amigadex", gh)["actor"] == "jonx"
    refused = {
        "another repository": claims(repository="evil/amigadex"),
        "another branch": claims(ref="refs/heads/feature"),
        "another workflow": claims(job_workflow_ref="jonx/amigadex/.github/workflows/deploy.yml@refs/heads/main"),
        "another audience": claims(aud="sts.amazonaws.com"),
        "another issuer": claims(iss="https://example.org"),
        "expired": claims(exp=time.time() - 3600),
    }
    for why, c in refused.items():
        with pytest.raises(oidc.Refused):
            oidc.verify(signer.token(**c), "jonx/amigadex", gh)
    good = signer.token(**claims())
    head, body, sig = good.split(".")
    forged = _b64(json.dumps(claims(repository="jonx/amigadex", actor="mallory")).encode())
    with pytest.raises(oidc.Refused, match="bad signature"):
        oidc.verify(f"{head}.{forged}.{sig}", "jonx/amigadex", gh)                   # claims changed after signing
    with pytest.raises(oidc.Refused, match="RS256"):
        none_head = _b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
        oidc.verify(f"{none_head}.{body}.", "jonx/amigadex", gh)                      # the classic "alg: none"
    stranger = Signer(kid="k2", seed=11)
    with pytest.raises(oidc.Refused, match="key GitHub does not publish"):
        oidc.verify(stranger.token(**claims()), "jonx/amigadex", gh)
    with pytest.raises(oidc.Refused, match="not a JWT"):
        oidc.verify("garbage", "jonx/amigadex", gh)


def test_the_api_starts_a_crawl_for_the_workflow_only(filled, monkeypatch, signer):
    from amigadex import scheduler
    started = []
    monkeypatch.setattr(scheduler, "run_command", lambda db_path, command: started.append(command))
    monkeypatch.setenv("AMIGADEX_DEV", "1")
    oidc._cache.update(at=0.0, keys={})
    app = create_app(filled.execute("PRAGMA database_list").fetchone()["file"], oidc_http=FakeGitHub(signer))
    c = app.test_client()
    status = c.get("/api/status").get_json()
    assert status["crawl_running"] is False and "phases_finished" in status
    assert c.post("/api/run/news").status_code == 403                                            # no token
    assert c.post("/api/run/news", headers={"Authorization": "Bearer x.y.z"}).status_code == 403
    other = signer.token(**claims(job_workflow_ref="jonx/amigadex/.github/workflows/deploy.yml@refs/heads/main"))
    assert c.post("/api/run/news", headers={"Authorization": f"Bearer {other}"}).status_code == 403
    assert c.post("/api/run/rm-rf", headers={"Authorization": f"Bearer {signer.token(**claims())}"}).status_code == 404
    assert started == []
    r = c.post("/api/run/news", headers={"Authorization": f"Bearer {signer.token(**claims())}"})
    assert r.status_code == 202 and r.get_json()["started"] is True and started == ["news"]
    assert filled.execute("SELECT who, action, target FROM admin_log").fetchall()[-1][:] == ("github-actions:jonx", "run", "news")
    from amigadex.__main__ import crawl_lock
    with crawl_lock(app.config["STORE"]):                                                        # a crawl is running
        r = c.post("/api/run/news", headers={"Authorization": f"Bearer {signer.token(**claims())}"})
        assert r.status_code == 409 and started == ["news"]
