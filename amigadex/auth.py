"""Sign in with GitHub, the way the aros-pkg portal does it.

The OAuth app asks for no scope: Amigadex reads the account's number and
login from the public profile, keeps no token, and stores the login in a
signed session cookie. The logins in AMIGADEX_ADMINS are the maintainers,
who get the admin actions on the pages.

Settings (environment): GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET,
AMIGADEX_ADMINS ("jonx,other"), or the aros-pkg portal's own names
(Portal__GitHub__ClientId, Portal__GitHub__ClientSecret, Portal__Admins), so
the same OAuth app and the same settings serve both sites. AMIGADEX_SECRET_KEY
signs the cookies; when unset, a key is generated once and kept in the
database's meta table.
"""

import functools
import os
import secrets
from urllib.parse import urlencode

import requests
from flask import abort, g, redirect, request, session, url_for

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"
COOKIE_DAYS = 30


def _setting(*names):
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


def client():
    return (_setting("GITHUB_OAUTH_CLIENT_ID", "Portal__GitHub__ClientId"),
            _setting("GITHUB_OAUTH_CLIENT_SECRET", "Portal__GitHub__ClientSecret"))


def enabled():
    cid, secret = client()
    return bool(cid and secret)


def admins():
    raw = _setting("AMIGADEX_ADMINS", "Portal__Admins")
    return {a.strip().lower() for a in raw.replace(";", ",").split(",") if a.strip()}


def secret_key(conn):
    """The cookie signing key: from the environment, else generated once and kept in meta."""
    from . import db
    key = os.environ.get("AMIGADEX_SECRET_KEY", "").strip()
    if key:
        return key
    key = db.get_meta(conn, "secret_key")
    if not key:
        key = secrets.token_hex(32)
        db.set_meta(conn, "secret_key", key)
        conn.commit()
    return key


def current_user():
    """{"login", "id", "admin"} for the signed-in visitor, or None."""
    u = session.get("user")
    if not u or not isinstance(u, dict) or "login" not in u:
        return None
    return {**u, "admin": u["login"].lower() in admins()}


def is_admin():
    u = current_user()
    return bool(u and u["admin"])


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def csrf_ok():
    """The form carries this session's token; a session without one accepts no form."""
    known = session.get("csrf")
    return bool(known) and secrets.compare_digest(request.form.get("csrf", "").encode(), known.encode())


def local_path(path):
    """`path` when it stays on this site, else "/": browsers read "//host" and "/\\host" as another site."""
    path = path or ""
    if not path.startswith("/") or path[1:2] in ("/", "\\") or any(ord(c) < 32 for c in path):
        return "/"
    return path


def check_csrf():
    if not csrf_ok():
        abort(400, "The form has expired; reload the page and try again.")


def admin_required(view):
    """The view runs only for an admin; POSTs must carry the session's CSRF token."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not is_admin():
            abort(403)
        if request.method == "POST" and not csrf_ok():
            abort(400, "The form has expired; reload the page and try again.")
        return view(*args, **kwargs)
    return wrapper


def register(app, http=None):
    """Add /login, /auth/github/callback and /logout. `http` is a requests-like session, for tests."""
    http = http or requests.Session()

    @app.context_processor
    def _user():
        return {"user": current_user(), "auth_enabled": enabled(), "csrf_token": csrf_token}

    @app.route("/login")
    def login():
        if not enabled():
            abort(404)
        state = secrets.token_urlsafe(24)
        session["oauth_state"] = state
        session["after_login"] = local_path(request.args.get("next"))
        cid, _ = client()
        params = {"client_id": cid, "state": state,
                  "redirect_uri": url_for("github_callback", _external=True)}
        return redirect(f"{AUTHORIZE_URL}?{urlencode(params)}")

    @app.route("/auth/github/callback")
    def github_callback():
        if not enabled():
            abort(404)
        if not request.args.get("code") or request.args.get("state") != session.pop("oauth_state", None):
            abort(400, "Sign-in did not complete (state mismatch). Try again.")
        cid, secret = client()
        r = http.post(TOKEN_URL, data={"client_id": cid, "client_secret": secret, "code": request.args["code"],
                                       "redirect_uri": url_for("github_callback", _external=True)},
                      headers={"Accept": "application/json"}, timeout=20)
        token = r.json().get("access_token") if r.status_code == 200 else None
        if not token:
            abort(502, "GitHub did not give a token.")
        r = http.get(USER_URL, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                        "User-Agent": "Amigadex"}, timeout=20)
        if r.status_code != 200:
            abort(502, "GitHub did not give the profile.")
        profile = r.json()
        # The account's number and its login: all Amigadex ever keeps of it. The token is dropped here.
        after = session.get("after_login") or "/"
        session.clear()
        session.permanent = True
        session["user"] = {"login": profile["login"], "id": profile["id"]}
        # Back where they signed in (My Amigadex, a project...); from the home page, to their own page.
        return redirect(after if is_admin() or after != "/" else url_for("account_page"))

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect("/")
