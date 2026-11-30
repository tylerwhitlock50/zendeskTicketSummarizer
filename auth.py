"""Who is here and who is posting: the site login, tech sign-in (name + PIN),
the Settings password, and CSRF.

The site login (username + password, LOGIN_REQUIRED) gets a person onto the
staff app at all: without it every page answers with the login page. It lasts
LOGIN_SESSION_HOURS (default 720, 30 days) per device.

Techs then sign in on a shop device with their name and PIN to post; that
sign-in lasts a shift (TECH_SESSION_HOURS, default 12). Both live in the signed
session cookie and are re-checked against the database on every request, so
deactivating someone or changing their password or PIN signs them out
everywhere. Settings pages need ADMIN_PASSWORD when it is set. Every POST must
carry the session's CSRF token (templates render it with ``csrf_field()``).

The cookie is signed, not hidden: anyone holding the device can read what is
in it. So it only carries fingerprints of values that never leave the server
(a salted password or PIN hash), or one keyed with the app's secret (the
Settings password). Nothing in it lets a password be guessed.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from functools import wraps
from urllib.parse import urlsplit

from flask import abort, current_app, g, redirect, request, session, url_for
from markupsafe import Markup

import db
import repair_db
import users

logger = logging.getLogger(__name__)

TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")


def safe_next(target: str | None, default: str) -> str:
    """Where to go after signing in: ``target`` if it is a path on this site, else ``default``.

    Only a path starting with a single "/" is local. "//host" and "/\\host"
    both send a browser to another site (browsers read a backslash as a slash),
    and browsers drop tabs and line breaks before reading a URL, so any
    backslash or control character is refused too.
    """
    target = target or ""
    if not target.startswith("/") or target.startswith("//"):
        return default
    if "\\" in target or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return default
    return target


# ---------------------------------------------------------------- CSRF


def csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def csrf_field() -> Markup:
    return Markup(f'<input type="hidden" name="_csrf" value="{csrf_token()}">')


# Posts this hook leaves alone:
# - the customer intake form carries its own unguessable key in the URL and
#   uses no session. Mail-app browsers often drop cookies, which would
#   otherwise leave the customer unable to send the form at all.
# - the login page checks the token itself (csrf_ok), so a login page that sat
#   open overnight shows the form again instead of a bare error.
CSRF_EXEMPT = {"intake.customer_submit", "site.login"}


def csrf_ok() -> bool:
    """True when this POST carries the session's CSRF token (or checks are off in tests)."""
    if not current_app.config.get("CSRF_CHECK", True):
        return True
    sent = request.form.get("_csrf", "")
    expected = session.get("_csrf", "")
    return bool(expected) and hmac.compare_digest(sent.encode(), expected.encode())


def check_csrf() -> None:
    """before_request hook: reject state-changing requests without the token."""
    if request.method != "POST" or request.endpoint in CSRF_EXEMPT:
        return
    if not csrf_ok():
        abort(400, "This form expired. Go back, refresh the page and try again.")


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _hours(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# ---------------------------------------------------------------- site login

# Views anyone may reach without a login. Everything else on the staff app,
# including addresses that don't exist, is turned away by require_login.
LOGIN_EXEMPT = {
    "static", "healthz", "site.login", "site.logout",
    "intake.customer_form", "intake.customer_submit",  # the customer's emailed link is the key
}

# A basic brake per remote address, kept in memory per gunicorn worker, on top
# of the per-login lockout in the database (users.check_login). It is generous
# because a whole shop can sit behind one address.
LOGIN_CLIENT_MAX_FAILS = 20
LOGIN_CLIENT_WINDOW_SECONDS = 600
_login_fails: dict[str, list[float]] = {}
_login_lock = threading.Lock()

LOGIN_UNAVAILABLE = "The repair portal can't check logins right now. Try again in a minute.\n"

# The four addresses the confirm pop-up asks (with fetch) for a preview before
# anything is sent. They answer in JSON, so "you are logged out" must be JSON too.
PREVIEW_ENDPOINTS = {
    "portal.preview_stage", "portal.preview_action", "portal.preview_delivered", "portal.preview_final_report",
}
LOGGED_OUT = "You are logged out of the site. Log in again, then reload this page."


def public_only() -> bool:
    """PORTAL_PUBLIC_ONLY=1: this copy serves the customer intake form and nothing else."""
    return os.environ.get("PORTAL_PUBLIC_ONLY", "").strip().lower() in TRUE_WORDS


def login_mode() -> str:
    """How LOGIN_REQUIRED is set: "on", "off" or "auto".

    Unset is "auto": a login is needed whenever a database is configured.
    1/true/yes/on is "on": always needed, and with no database the staff pages
    answer 503 rather than open up. 0/false/no/off is "off": no login (a closed
    shop network, development, the demo). Any other value counts as "on", so a
    typing mistake can't open the site. Tests set app.config["LOGIN_REQUIRED"].
    """
    raw = current_app.config.get("LOGIN_REQUIRED")
    if raw is None:
        raw = os.environ.get("LOGIN_REQUIRED", "")
    if isinstance(raw, bool):
        return "on" if raw else "off"
    word = str(raw).strip().lower()
    if not word:
        return "auto"
    return "off" if word in FALSE_WORDS else "on"


def login_required() -> bool:
    """True when the staff pages need a login."""
    mode = login_mode()
    return mode == "on" or (mode == "auto" and db.available())


def login_session_hours() -> float:
    hours = _hours("LOGIN_SESSION_HOURS", 720)
    return min(hours, 87600) if hours > 0 else 720  # a NaN or a minus value falls back to 30 days


def login_unavailable():
    """The answer when a login is needed but can't be checked: never let the request through."""
    return LOGIN_UNAVAILABLE, 503, {"Content-Type": "text/plain; charset=utf-8", "Retry-After": "30"}


def _login_fingerprint(row: dict) -> str:
    """Ties a login cookie to the password and to how often the login has been switched off.

    A new password changes the hash. Switching the login off moves
    session_epoch on (users.set_active). Either way every cookie made before
    then stops matching, and switching the login back on does not revive them.
    """
    return _fingerprint(f"{row['password_hash']}:{row['session_epoch']}")


def log_in(user: dict) -> None:
    """Start this device's login from a clean session (new CSRF token, no leftover sign-ins)."""
    session.clear()
    session["user"] = {
        "id": user["id"],
        "at": time.time(),
        "fp": _login_fingerprint(user),
    }
    session.permanent = True  # the cookie outlives the browser window; see app.apply_web_settings
    g.pop("current_user", None)


def log_out() -> None:
    """Forget everything on this device: the login, the tech sign-in and the Settings grant."""
    session.clear()
    g.pop("current_user", None)
    g.pop("current_tech", None)


def current_user() -> dict | None:
    """The person logged in on this device, or None.

    None when there is no login, it is older than LOGIN_SESSION_HOURS, or the
    login was switched off (even if it is back on now) or given a new password
    since. Raises when the database can't be asked: require_login turns that
    into a 503.
    """
    if "current_user" in g:
        return g.current_user
    g.current_user = _load_user() if login_mode() != "off" else None
    return g.current_user


def site_user() -> dict | None:
    """current_user for templates: a page never breaks over the name in the nav."""
    try:
        return current_user()
    except Exception:
        return None


def _load_user() -> dict | None:
    login = session.get("user")
    if not isinstance(login, dict) or not db.available():
        return None
    try:
        user_id, at = int(login.get("id")), float(login.get("at", 0))
    except (TypeError, ValueError):
        session.pop("user", None)
        return None
    if time.time() - at > login_session_hours() * 3600:
        session.pop("user", None)
        return None
    row = users.get_user_auth(user_id)
    if not row or not row["active"] or _login_fingerprint(row) != login.get("fp"):
        session.pop("user", None)
        return None
    return {"id": row["id"], "username": row["username"], "name": row["name"]}


def login_paused(client: str) -> bool:
    """True while this address has had too many wrong tries in the last ten minutes."""
    now = time.time()
    with _login_lock:
        if len(_login_fails) > 5000:  # forget idle addresses so the table can't grow without end
            for stale in [k for k, hits in _login_fails.items()
                          if not hits or now - hits[-1] > LOGIN_CLIENT_WINDOW_SECONDS]:
                del _login_fails[stale]
        fails = [t for t in _login_fails.get(client, []) if now - t < LOGIN_CLIENT_WINDOW_SECONDS]
        if fails:
            _login_fails[client] = fails
        else:
            _login_fails.pop(client, None)
        return len(fails) >= LOGIN_CLIENT_MAX_FAILS


def try_login(username: str, password: str, client: str) -> dict | None:
    """Check a username and password; when they match, log this device in and return the user.

    None for every failure alike (see users.check_login). The log line names
    the login only when it exists: people sometimes type a password into the
    username box, and that must never reach the log.
    """
    if login_paused(client):
        return None
    user, outcome = users.check_login(username, password)
    if user:
        log_in(user)
        logger.info("Login: %s logged in from %s", user["username"], client)
        return user
    with _login_lock:
        _login_fails.setdefault(client, []).append(time.time())
    known = users.clean_username(username) if outcome != "unknown" else "an unknown username"
    logger.warning("Login failed (%s) for %s from %s", outcome, known, client)
    return None


def require_login():
    """before_request hook: the staff app needs a login.

    Runs after the public-only and intake guards and before check_csrf. A GET
    without a login goes to the login page and comes back afterwards. A post
    goes to the login page too, and afterwards to the page it was sent from
    (the post itself is never run). The confirm pop-up's preview requests get
    the same news as JSON, which is what the pop-up reads. When the login
    can't be checked (no database with LOGIN_REQUIRED on, or the lookup fails)
    the answer is 503: the request is never let through.
    """
    mode = login_mode()
    if mode == "off" or public_only():  # the public copy has already turned away every staff page
        return None
    if request.endpoint in LOGIN_EXEMPT:
        return None
    if not db.available():
        return None if mode == "auto" else login_unavailable()  # auto with no database: one-pager only, as before
    try:
        user = current_user()
    except Exception:
        logger.exception("Could not check the login")
        return login_unavailable()
    if user:
        return None
    if request.method in ("GET", "HEAD"):
        return redirect(url_for("site.login", next=request.full_path.rstrip("?")))
    if request.endpoint in PREVIEW_ENDPOINTS:
        return {"ok": False, "error": LOGGED_OUT}, 401
    return redirect(url_for("site.login", next=_came_from() or None))


def _came_from() -> str:
    """The page this request was sent from, as a path on this site, or "".

    Read from the Referer header, which the sender controls. It counts only
    when it names this same host, and only its path and query are kept, checked
    by safe_next like every other "next".
    """
    try:
        parts = urlsplit(request.referrer or "")
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != (request.host or "").lower():
        return ""
    path = parts.path + ("?" + parts.query if parts.query else "")
    return safe_next(path, "") if len(path) <= 2000 else ""


# ---------------------------------------------------------------- techs


def sign_in_tech(tech: dict) -> None:
    session["tech"] = {
        "id": tech["id"],
        "name": tech["name"],
        "at": time.time(),
        "fp": _fingerprint(tech["pin_hash"]),
    }


def sign_out_tech() -> None:
    session.pop("tech", None)


def current_tech() -> dict | None:
    """The signed-in tech for this device, or None.

    None when there is no sign-in, it is older than TECH_SESSION_HOURS, or the
    person was deactivated or given a new PIN since signing in.
    """
    if "current_tech" in g:
        return g.current_tech
    g.current_tech = _load_tech()
    return g.current_tech


def _load_tech() -> dict | None:
    tech = session.get("tech")
    if not tech or not db.available():
        return None
    if time.time() - float(tech.get("at", 0)) > _hours("TECH_SESSION_HOURS", 12) * 3600:
        session.pop("tech", None)
        return None
    row = repair_db.get_tech_auth(int(tech["id"]))
    if not row or not row["active"] or _fingerprint(row["pin_hash"]) != tech.get("fp"):
        session.pop("tech", None)
        return None
    return {"id": row["id"], "name": row["name"]}


# ---------------------------------------------------------------- admin

ADMIN_MAX_FAILS = 5
ADMIN_LOCK_SECONDS = 600
_admin_fails: dict[str, list[float]] = {}
_admin_lock = threading.Lock()


def admin_password() -> str:
    return os.environ.get("ADMIN_PASSWORD", "")


def _admin_fingerprint(password: str) -> str:
    """Ties a Settings grant to the current ADMIN_PASSWORD.

    Keyed with the app's secret (HMAC-SHA256). The cookie can be read by
    anyone holding the device, and a plain hash of the password in it could be
    tested against guesses at home, with no lockout. Without the secret, which
    never leaves the server, this value says nothing about the password.
    """
    key = current_app.secret_key or b""
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(key, password.encode(), hashlib.sha256).hexdigest()[:16]


def is_admin() -> bool:
    """Open when ADMIN_PASSWORD is unset; else a recent login with the CURRENT password.

    A grant that has run out, or was made with another password, is taken out
    of the cookie, so nothing about it stays on the device.
    """
    password = admin_password()
    if not password:
        return True
    if "admin" not in session:
        return False
    grant = session["admin"]
    try:
        fresh = time.time() - float(grant.get("at", 0)) < _hours("ADMIN_SESSION_HOURS", 8) * 3600
        current = hmac.compare_digest(str(grant.get("fp")), _admin_fingerprint(password))
    except (AttributeError, TypeError, ValueError):  # not a grant this app wrote
        fresh = current = False
    if fresh and current:
        return True
    session.pop("admin", None)
    return False


def admin_login_locked(client: str) -> bool:
    now = time.time()
    with _admin_lock:
        fails = [t for t in _admin_fails.get(client, []) if now - t < ADMIN_LOCK_SECONDS]
        _admin_fails[client] = fails
        return len(fails) >= ADMIN_MAX_FAILS


def try_admin_login(password: str, client: str) -> bool:
    """Check the Settings password, with a per-client lockout after repeated misses."""
    expected = admin_password()
    if admin_login_locked(client):
        return False
    if expected and hmac.compare_digest(password.encode(), expected.encode()):
        with _admin_lock:
            _admin_fails.pop(client, None)
        session["admin"] = {"at": time.time(), "fp": _admin_fingerprint(expected)}
        return True
    with _admin_lock:
        _admin_fails.setdefault(client, []).append(time.time())
    return False


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            return redirect(url_for("admin.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped
