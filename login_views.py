"""The site login page: GET/POST /login and POST /logout.

The login (username + password) gets a person onto the staff app at all; the
gate is auth.require_login. The tech name + PIN sign-in (/tech) is separate
and comes after it. The page shows the form and nothing else: no navigation,
and nothing is read from the database for someone who is not logged in.

Both addresses read a posted form from someone who is not logged in. A hook in
app.py (_cap_login_body) turns away anything over 64 KB before it gets here.
"""

from __future__ import annotations

import logging

from flask import Blueprint, make_response, redirect, render_template, request, url_for

import auth
import db
import users

logger = logging.getLogger(__name__)

site_bp = Blueprint("site", __name__)

# One message for an unknown username, a wrong password, a login that is
# switched off and one that is paused, so the page never says which usernames
# exist. It mentions the pause so a locked-out person knows why to wait.
MISMATCH = (
    f"That username and password don't match. After {users.LOGIN_MAX_FAILS} wrong tries in a row "
    f"a login pauses for {users.LOGIN_LOCK_MINUTES} minutes."
)
PAUSED = (
    "Too many wrong tries from this address. "
    f"Try again in {auth.LOGIN_CLIENT_WINDOW_SECONDS // 60} minutes."
)
STALE = "This page was open for a while, so nothing was sent. Type your username and password again."


def _home():
    return url_for("portal.queue") if db.available() else url_for("index")


def _page(next_url, error=None, username="", status=200):
    response = make_response(
        render_template("site_login.html", next_url=next_url, error=error, username=username[:80]), status
    )
    response.headers["Cache-Control"] = "no-store"  # a restored tab must not show a dead form
    return response


@site_bp.route("/login", methods=["GET", "POST"])
def login():
    next_url = auth.safe_next(request.values.get("next"), "")
    if not auth.login_required():
        return redirect(next_url or _home())  # nothing to log in to
    if not db.available():
        return auth.login_unavailable()
    try:
        if auth.current_user():
            return redirect(next_url or _home())
    except Exception:
        logger.exception("Could not check the login")
        return auth.login_unavailable()
    if request.method != "POST":
        return _page(next_url)

    username = request.form.get("username") or ""
    client = request.remote_addr or "?"
    if not auth.csrf_ok():
        return _page(next_url, STALE, username, 400)
    if auth.login_paused(client):
        return _page(next_url, PAUSED, username, 429)
    try:
        user = auth.try_login(username, request.form.get("password") or "", client)
    except Exception:
        logger.exception("Could not check the login")
        return auth.login_unavailable()
    if user:
        return redirect(next_url or _home())
    return _page(next_url, MISMATCH, username)


@site_bp.route("/logout", methods=["POST"])
def logout():
    auth.log_out()
    return redirect(url_for("site.login"))
