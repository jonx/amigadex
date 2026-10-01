"""Who may start a crawl from outside the site: a GitHub Actions workflow of this repository.

GitHub gives every workflow run that asks for it (permissions: id-token: write)
a short-lived OpenID Connect token, a JWT signed by GitHub, that says which
repository, branch and workflow file the run comes from. The site checks the
signature against GitHub's published keys and those claims: no secret is
shared or stored anywhere, and whoever may run the workflow on the default
branch (the repository's owner, or a tool acting for them) may start a crawl.

RS256 is checked here in plain Python (RSA PKCS#1 v1.5 with SHA-256): one
modular exponentiation and a byte comparison, no extra dependency.
"""

import base64
import hashlib
import hmac
import json
import time

ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URL = ISSUER + "/.well-known/jwks"
AUDIENCE = "amigadex"
WORKFLOW = ".github/workflows/crawl.yml"
SKEW = 60                      # seconds of clock difference tolerated on exp / nbf / iat
_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")   # DER prefix of a SHA-256 DigestInfo
_cache = {"at": 0.0, "keys": {}}


class Refused(Exception):
    """The token does not prove what the site needs; the message says what failed."""


def _b64(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _keys(http, refresh=False):
    if refresh or not _cache["keys"] or time.time() - _cache["at"] > 3600:
        r = http.get(JWKS_URL, timeout=10)
        r.raise_for_status()
        _cache["keys"] = {k["kid"]: k for k in r.json().get("keys", []) if k.get("kty") == "RSA" and "kid" in k}
        _cache["at"] = time.time()
    return _cache["keys"]


def rs256_valid(key, signed, signature):
    """True when `signature` is the RS256 signature of `signed` by the JWK `key`."""
    n = int.from_bytes(_b64(key["n"]), "big")
    e = int.from_bytes(_b64(key["e"]), "big")
    size = (n.bit_length() + 7) // 8
    if len(signature) != size or size < 256:            # 2048-bit keys at least
        return False
    decoded = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    digest = _DIGEST_INFO + hashlib.sha256(signed).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return hmac.compare_digest(decoded, expected)


def verify(token, repository, http, workflow=WORKFLOW, branch="main", now=None):
    """The token's claims when it is a valid GitHub OIDC token from `workflow` of `repository` on `branch`."""
    try:
        head_part, body_part, sig_part = token.split(".")
        head, claims = json.loads(_b64(head_part)), json.loads(_b64(body_part))
        signature = _b64(sig_part)
    except (ValueError, AttributeError):
        raise Refused("not a JWT")
    if head.get("alg") != "RS256":
        raise Refused("only RS256 tokens are accepted")
    key = _keys(http).get(head.get("kid")) or _keys(http, refresh=True).get(head.get("kid"))
    if key is None:
        raise Refused("signed with a key GitHub does not publish")
    if not rs256_valid(key, f"{head_part}.{body_part}".encode(), signature):
        raise Refused("bad signature")
    now = time.time() if now is None else now
    audience = claims.get("aud")
    ref = f"{repository}/{workflow}@refs/heads/{branch}".lower()
    checks = [
        (claims.get("iss") == ISSUER, "not issued by GitHub Actions"),
        (AUDIENCE in (audience if isinstance(audience, list) else [audience]), f"audience must be {AUDIENCE!r}"),
        (float(claims.get("exp", 0)) > now - SKEW, "expired"),
        (float(claims.get("nbf", claims.get("iat", 0))) <= now + SKEW, "not valid yet"),
        (str(claims.get("repository", "")).lower() == repository.lower(), "from another repository"),
        (claims.get("ref") == f"refs/heads/{branch}", f"not from the {branch} branch"),
        (str(claims.get("job_workflow_ref", "")).lower() == ref, f"not from {workflow}"),
    ]
    for ok, why in checks:
        if not ok:
            raise Refused(why)
    return claims
