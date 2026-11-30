"""Site login tests: the gate in front of the staff app, the login page, the
Settings list, the command line tool (manage.py) and the proxy/cookie settings.

The login is off for the rest of the suite (conftest.py); the ``login_on``
fixture switches it on for one test through app.config["LOGIN_REQUIRED"].
See conftest.py for TEST_DATABASE_URL.
"""

import ast
import base64
import hashlib
import hmac
import io
import logging
import os
import re
import subprocess
import sys
import threading
import time
import zlib
from datetime import timedelta

import psycopg
import pytest
from flask import Flask, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from conftest import TEST_DSN, flask_app, needs_db
import app as app_module
import auth
import db
import login_views
import manage
import repair_db
import users
from test_portal import RECEIVED, _add, _browser, _linked, _submit, intake_on, public  # noqa: F401  (fixtures, helpers)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "correct horse 42"

# One of each kind of staff page, plus addresses that don't exist.
STAFF_PAGES = (
    "/", "/lookup?ticket_id=500", "/ticket/500", "/queue", "/incoming", "/scan", "/scan/go?ticket_id=500",
    "/t/500", "/t/500/report", "/final-reports", "/t/500/final-report", "/report/", "/ad/", "/admin/",
    "/admin/login", "/tech", "/admin", "/no/such/page", "/repair/intake", "/login/extra", "/static",
)
STAFF_POSTS = (
    "/t/500/add", "/t/500/stage/received", "/t/500/intake/send", "/intake/retry-failed", "/tech",
    "/tech/signout", "/admin/user", "/admin/tech", "/admin/logout", "/no/such/page", "/queue",
)
# Every view anyone may reach without a login. auth.LOGIN_EXEMPT must say the
# same (test_every_route_in_the_app_needs_a_login): opening a view to the
# world is decided in two places on purpose.
PUBLIC = {"static", "healthz", "site.login", "site.logout", "intake.customer_form", "intake.customer_submit"}
# The four addresses the confirm pop-up asks for a preview. Not logged in, they
# answer with exactly this JSON (the pop-up shows the "error" text).
PREVIEWS = {"portal.preview_stage", "portal.preview_action", "portal.preview_delivered",
            "portal.preview_final_report"}
PREVIEW_PATHS = ("/t/500/stage/received/preview", "/t/500/action/preview", "/t/500/delivery/preview",
                 "/t/500/final-report/preview")
LOGGED_OUT = {"ok": False, "error": "You are logged out of the site. Log in again, then reload this page."}


# ---------------------------------------------------------------- fixtures and helpers


@pytest.fixture
def login_on(monkeypatch):
    """The site login is required for this test, with the per-address brake reset."""
    monkeypatch.setattr(auth, "_login_fails", {})
    flask_app.config["LOGIN_REQUIRED"] = True
    yield
    flask_app.config.pop("LOGIN_REQUIRED", None)


@pytest.fixture
def user(clean_db):
    user_id = users.create_user("pat", "Pat Smith", PASSWORD)
    return {"id": user_id, "username": "pat", "name": "Pat Smith"}


@pytest.fixture
def logged_in(login_on, user, client):
    """The test client is logged in as pat."""
    assert _login(client).status_code == 302
    return user


def _login(client, username="pat", password=PASSWORD, **extra):
    return client.post("/login", data={"username": username, "password": password, **extra})


def _message(resp):
    """The warning shown on the login page, or None."""
    found = re.search(r'<div class="notice warn" role="alert">(.*?)</div>', resp.get_data(as_text=True), re.S)
    return found.group(1) if found else None


def _token(client, path="/login"):
    """The CSRF token in a page's form."""
    return re.search(r'name="_csrf" value="([^"]+)"', client.get(path).get_data(as_text=True)).group(1)


def _sql(query, params=()):
    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else None


def _flashes(client):
    """The messages waiting after a Settings post (they show on the next Settings page)."""
    html = client.get("/admin/").get_data(as_text=True)
    return " | ".join(re.findall(r'<div class="notice (?:warn|ok)" role="status">(.*?)</div>', html, re.S))


def _device():
    """Another browser: its own cookies, nobody logged in, and its own app
    context per request (see test_portal._Browser for why that matters)."""
    return _browser()


def _session(client):
    with client.session_transaction() as s:
        return dict(s)


def _every_route():
    """(rule, method, path) for every route the app has, with made-up values in the path.

    A new route with a new kind of value in its address fails here with a
    KeyError: add a value for it to ``sample``.
    """
    sample = {"ticket_id": 500, "entry_id": 500, "file_id": 500, "key": "received", "token": "x" * 43,
              "filename": "x.css"}
    adapter = flask_app.url_map.bind("localhost")
    for rule in flask_app.url_map.iter_rules():
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            values = {name: sample[name] for name in rule.arguments}
            yield rule, method, adapter.build(rule.endpoint, values, method=method)


def _send(client, path, body, method="POST", content_length=True, **kwargs):
    """Send raw bytes as a form post. Returns (response, how many bytes of the body the app read)."""
    stream = io.BytesIO(body)
    if content_length:
        kwargs["content_length"] = len(body)
    resp = client.open(path, method=method, input_stream=stream,
                       content_type="application/x-www-form-urlencoded", **kwargs)
    return resp, stream.tell()


def _cookie_text(client):
    """What anyone holding the device can read from the session cookie, with no key."""
    cookie = client.get_cookie("session")
    if cookie is None:
        return ""
    packed = cookie.value.startswith(".")
    payload = cookie.value.lstrip(".").split(".")[0]
    data = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    return (zlib.decompress(data) if packed else data).decode()


def _to_login(resp, next_path=None):
    """True when the response sends the browser to the login page (and back to next_path)."""
    if resp.status_code != 302:
        return False
    where = resp.headers["Location"]
    if next_path is None:
        return where == "/login"
    with flask_app.test_request_context(where):
        return request.path == "/login" and request.args.get("next") == next_path


# ---------------------------------------------------------------- the setting


def test_login_required_setting_words(monkeypatch):
    def mode(config=None, env=None):
        flask_app.config.pop("LOGIN_REQUIRED", None)
        if config is not None:
            flask_app.config["LOGIN_REQUIRED"] = config
        if env is None:
            monkeypatch.delenv("LOGIN_REQUIRED", raising=False)
        else:
            monkeypatch.setenv("LOGIN_REQUIRED", env)
        with flask_app.app_context():
            return auth.login_mode()

    try:
        assert mode() == "auto" and mode(env="") == "auto" and mode(env="  ") == "auto"
        for word in ("1", "true", "YES", " on "):
            assert mode(env=word) == "on", word
        for word in ("0", "false", "No", " off "):
            assert mode(env=word) == "off", word
        assert mode(env="flase") == "on"       # a typing mistake never opens the site
        assert mode(config=True, env="0") == "on"   # tests override the environment
        assert mode(config=False, env="1") == "off"
        assert mode(config="", env="1") == "auto"
    finally:
        flask_app.config.pop("LOGIN_REQUIRED", None)


@needs_db
def test_unset_means_login_whenever_there_is_a_database(clean_db, client, monkeypatch):
    flask_app.config["LOGIN_REQUIRED"] = ""  # as if LOGIN_REQUIRED were not set at all
    try:
        assert _to_login(client.get("/queue"), "/queue")
        monkeypatch.setattr(db, "_pool", None)  # one-pager only: no database, so no logins to check
        assert client.get("/").status_code == 200
        assert client.get("/queue").status_code == 503 and b"Database not configured" in client.get("/queue").data
        assert client.get("/login").status_code == 302  # nothing to log in to
    finally:
        flask_app.config.pop("LOGIN_REQUIRED", None)


@needs_db
def test_login_works_end_to_end_when_login_required_is_unset(user, client, monkeypatch):
    """LOGIN_REQUIRED unset ("auto", what the plain docker-compose.yml runs): the gate AND the login page agree."""
    monkeypatch.setattr(auth, "_login_fails", {})
    flask_app.config["LOGIN_REQUIRED"] = ""
    try:
        resp = client.get("/queue")
        assert resp.status_code == 302 and resp.headers["Location"].startswith("/login?")
        page = client.get(resp.headers["Location"])
        assert page.status_code == 200 and b'name="password"' in page.data  # the form, not a redirect back
        assert _login(client, password="not the password").status_code == 200
        resp = _login(client, next="/queue")
        assert resp.status_code == 302 and resp.headers["Location"] == "/queue"
        assert client.get("/queue").status_code == 200
        assert client.post("/logout").headers["Location"] == "/login"
        assert client.get("/queue").status_code == 302
    finally:
        flask_app.config.pop("LOGIN_REQUIRED", None)


# ---------------------------------------------------------------- the gate


@needs_db
def test_every_route_in_the_app_needs_a_login(clean_db, login_on, zd):
    """Walks the app's whole route table as a visitor who is not logged in."""
    # Opening a view to the world has to be decided here as well as in auth.py.
    assert auth.LOGIN_EXEMPT == PUBLIC
    assert auth.PREVIEW_ENDPOINTS == PREVIEWS
    assert {rule.endpoint for rule in flask_app.url_map.iter_rules() if rule.rule.endswith("/preview")} == PREVIEWS
    seen = 0
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:  # CSRF checks are on: the gate answers first
        for rule, method, path in _every_route():
            if rule.endpoint in PUBLIC:
                continue
            resp = c.open(path, method=method)
            what = (rule.rule, method, resp.status_code, resp.headers.get("Location"))
            if rule.endpoint in PREVIEWS:
                # The pop-up reads JSON: exactly this answer, and never a redirect.
                assert method == "POST", what
                assert resp.status_code == 401 and resp.is_json and resp.get_json() == LOGGED_OUT, what
                assert "Location" not in resp.headers, what
            elif method == "GET":
                assert _to_login(resp, path), what
            else:
                assert _to_login(resp), what
            seen += 1
    assert seen >= 49  # the sweep really walked the app
    assert zd.updates == [] and zd.tag_calls == []
    assert users.list_users() == [] and repair_db.list_techs() == []


def test_every_route_on_the_form_only_copy_is_404(login_on, monkeypatch):
    monkeypatch.setenv("PORTAL_PUBLIC_ONLY", "1")
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:
        for rule, method, path in _every_route():
            if rule.endpoint in ("static", "healthz", "intake.customer_form", "intake.customer_submit"):
                continue
            resp = c.open(path, method=method)
            assert resp.status_code == 404 and "Location" not in resp.headers, (rule.rule, method, resp.status_code)


@needs_db
@pytest.mark.parametrize("path", STAFF_PAGES)
def test_gate_sends_every_staff_page_to_login(clean_db, login_on, client, path):
    resp = client.get(path)
    assert _to_login(resp, path), (path, resp.status_code, resp.headers.get("Location"))
    assert b"Repair portal" not in resp.data and b"Queue" not in resp.data
    assert _to_login(client.head(path), path)


@needs_db
def test_gate_keeps_the_query_string_for_the_way_back(clean_db, login_on, user, client):
    resp = client.get("/scan/go?ticket_id=%23500&x=a+b")
    assert _to_login(resp, "/scan/go?ticket_id=%23500&x=a+b")
    page = client.get(resp.headers["Location"])
    assert page.status_code == 200
    assert 'name="next" value="/scan/go?ticket_id=%23500&amp;x=a+b"' in page.get_data(as_text=True)
    resp = _login(client, next="/scan/go?ticket_id=%23500&x=a+b")
    assert resp.status_code == 302 and resp.headers["Location"] == "/scan/go?ticket_id=%23500&x=a+b"


@needs_db
@pytest.mark.parametrize("path", STAFF_POSTS)
def test_gate_sends_posts_to_login_before_anything_else(clean_db, login_on, zd, path):
    """Not logged in: a post goes to the login page. It is not run, and it is not a CSRF error."""
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:  # CSRF checks are on here: the gate runs first
        for method in (c.post, c.put, c.delete, c.patch):
            resp = method(path, data={"tech_id": "1", "pin": "1234", "username": "x", "password": "y" * 12})
            assert _to_login(resp), (path, resp.status_code)
    assert zd.updates == [] and zd.tag_calls == []
    assert users.list_users() == [] and repair_db.list_techs() == []


@needs_db
def test_preview_requests_are_told_in_json_that_the_login_ended(logged_in, client, zd):
    """The confirm pop-up asks for a preview with fetch and reads JSON; a redirect would read as "no answer"."""
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    _add(client)
    posted = len(zd.updates)
    resp = client.post(PREVIEW_PATHS[0], data=RECEIVED)  # logged in: the preview itself
    assert resp.status_code == 200 and resp.get_json()["ok"] is True

    stranger = _device()
    for path in PREVIEW_PATHS:
        resp = stranger.post(path, data=RECEIVED, headers={"Referer": "http://localhost/t/500"})
        assert resp.status_code == 401 and resp.is_json and resp.get_json() == LOGGED_OUT, path
        assert "Location" not in resp.headers, path
    # The same when the login ends while the form is open: a manager switched it off.
    users.set_active(logged_in["id"], False)
    for path in PREVIEW_PATHS:
        resp = client.post(path, data=RECEIVED)
        assert resp.status_code == 401 and resp.get_json() == LOGGED_OUT, path
    assert len(zd.updates) == posted and repair_db.get_rma(500)["stage"] != "received"
    # Only the post is answered this way. These addresses take nothing else.
    assert _to_login(stranger.get(PREVIEW_PATHS[0]), PREVIEW_PATHS[0])
    assert _to_login(stranger.put(PREVIEW_PATHS[0]))
    assert _to_login(stranger.post("/t/500/stage/received", data=RECEIVED))


@needs_db
def test_a_post_after_the_login_ended_comes_back_to_the_page_it_was_sent_from(clean_db, login_on, user, zd):
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:  # CSRF checks on: the gate answers first

        def post(referer=None, path="/t/500/final-report/save", method="POST"):
            headers = {} if referer is None else {"Referer": referer}
            return c.open(path, method=method, data={"notes": "typed for a while"}, headers=headers)

        assert _to_login(post())  # no page named: the login page, then the queue
        assert _to_login(post("http://localhost/t/500/final-report"), "/t/500/final-report")
        assert _to_login(post("https://localhost/scan/go?ticket_id=%23500&x=a+b#notes"),
                         "/scan/go?ticket_id=%23500&x=a+b")
        assert _to_login(post("http://LOCALHOST/admin/#users", path="/admin/tech"), "/admin/")
        assert _to_login(post("http://localhost/ad/7", path="/ad/7", method="PUT"), "/ad/7")
        assert _to_login(post("http://localhost/queue", path="/no/such/page", method="DELETE"), "/queue")
        # Another site's address, or one that only looks like this site, is never used.
        for bad in ("https://evil.example/t/500", "http://evil.example", "//evil.example/t/500",
                    "http://localhost.evil.example/t/500", "http://localhost:8080/t/500",
                    "http://pat@localhost/t/500", "http://localhost//evil.example", "http://localhost/\\evil.example",
                    "ftp://localhost/t/500", "javascript:alert(1)", "/t/500", "t/500", "", "http://[oops",
                    "http://localhost", "http://localhost/" + "a" * 3000):
            assert _to_login(post(bad)), bad

        # The way back works: log in on that page and land where the post was made.
        resp = post("http://localhost/t/500/final-report?draft=1")
        page = c.get(resp.headers["Location"]).get_data(as_text=True)
        assert 'name="next" value="/t/500/final-report?draft=1"' in page
        token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
        resp = _login(c, _csrf=token, next="/t/500/final-report?draft=1")
        assert resp.status_code == 302 and resp.headers["Location"] == "/t/500/final-report?draft=1"
    assert zd.updates == []


def test_the_page_a_post_came_from_is_read_behind_the_proxy_too():
    """Behind Caddy the host is the public name; only the path and query of the Referer are ever kept."""
    def came_from(referer):
        with flask_app.test_request_context("/t/5/add", method="POST", base_url="https://tech.example.com",
                                            headers={"Referer": referer}):
            return auth._came_from()

    assert came_from("https://tech.example.com/t/5?x=1#top") == "/t/5?x=1"
    assert came_from("https://TECH.example.com/queue") == "/queue"
    assert came_from("https://repairs.example.com/t/5") == ""
    assert came_from("https://tech.example.com.evil.example/t/5") == ""
    assert came_from("https://tech.example.com") == ""
    assert came_from("https://tech.example.com//evil.example/") == ""


@needs_db
def test_gate_lets_healthz_static_and_the_login_page_through(clean_db, login_on, client):
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.data == b"ok"
    assert client.get("/static/theme.css").status_code == 200
    assert client.get("/static/portal.css").status_code == 200
    assert client.get("/static/no-such-file.css").status_code == 404  # still not the login page
    assert client.get("/login").status_code == 200


@needs_db
def test_gate_lets_the_customer_intake_form_through(logged_in, client, zd, intake_on, public):
    """The customer's emailed link is the key: no login for the form, GET or POST."""
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    url = _linked(client, zd)
    resp = public.get(url)
    assert resp.status_code == 200 and b"/login" not in resp.data
    assert _submit(public, url).status_code == 303
    assert public.get(url).status_code == 200  # the confirmation page
    # A dead link is the customer's "no longer active" page, not the staff login.
    assert public.get("/repair/intake/" + "x" * 43).status_code == 404
    assert public.post("/repair/intake/" + "x" * 43, data={}).status_code == 404
    # Everything else is still closed to that browser.
    assert _to_login(public.get("/t/500"), "/t/500")
    assert _to_login(public.post("/t/500/intake/send"))


@needs_db
def test_public_only_copy_is_still_404_everywhere_and_never_shows_login(
        logged_in, client, zd, intake_on, public, monkeypatch):
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    url = _linked(client, zd)
    monkeypatch.setenv("PORTAL_PUBLIC_ONLY", "1")
    pages = STAFF_PAGES + ("/login", "/login?next=/queue", "/logout", "/repair/intake/a/b", "/repair/intake/")
    for who in (public, client):  # even a logged-in cookie opens nothing here
        for path in pages:
            resp = who.get(path)
            assert resp.status_code == 404 and "Location" not in resp.headers, path
            assert b"Log in" not in resp.data and b"password" not in resp.data, path
        for path in STAFF_POSTS + ("/login", "/logout", "/repair/intake/a/b"):
            resp = who.post(path, data={"username": "pat", "password": PASSWORD})
            assert resp.status_code == 404 and "Location" not in resp.headers, path
    assert "user" in _session(client)  # the refused /logout changed nothing

    assert public.get("/healthz").status_code == 200
    assert public.get("/static/portal.css").status_code == 200
    assert public.get(url).status_code == 200
    assert _submit(public, url).status_code == 303


def test_forced_on_without_a_database_answers_503(monkeypatch):
    """LOGIN_REQUIRED=1 fails closed: with no database nothing on the staff app opens."""
    monkeypatch.setattr(db, "_pool", None)
    flask_app.config["TESTING"] = True
    flask_app.config["LOGIN_REQUIRED"] = True
    try:
        with flask_app.test_client() as c:
            for path in STAFF_PAGES + ("/login",):
                resp = c.get(path)
                assert resp.status_code == 503, path
                assert resp.mimetype == "text/plain" and b"can't check logins" in resp.data
                assert b"<" not in resp.data  # a short plain message, no page
            for path in STAFF_POSTS + ("/login",):
                assert c.post(path, data={"username": "pat", "password": PASSWORD}).status_code == 503, path
            assert c.get("/healthz").status_code == 200
            assert c.get("/static/theme.css").status_code == 200
    finally:
        flask_app.config.pop("LOGIN_REQUIRED", None)


@needs_db
def test_failed_lookup_answers_503_never_open(logged_in, client, monkeypatch):
    def down(_user_id):
        raise psycopg.OperationalError("connection refused")

    working = users.get_user_auth
    monkeypatch.setattr(users, "get_user_auth", down)
    for path in ("/queue", "/", "/admin/", "/login"):
        resp = client.get(path)
        assert resp.status_code == 503 and b"can't check logins" in resp.data, path
    assert client.post("/t/500/add").status_code == 503
    assert client.get("/healthz").status_code == 200  # never asks the database
    assert client.get("/static/theme.css").status_code == 200
    assert "user" in _session(client)  # a database hiccup does not log anyone out
    monkeypatch.setattr(users, "get_user_auth", working)  # the database is back
    assert client.get("/queue").status_code == 200


@needs_db
def test_failed_login_check_answers_503(clean_db, login_on, client, monkeypatch):
    def down(_username, _password):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(users, "check_login", down)
    resp = _login(client)
    assert resp.status_code == 503 and "user" not in _session(client)


# ---------------------------------------------------------------- logging in


@needs_db
def test_login_page_shows_only_the_form_and_reads_nothing(clean_db, login_on, client, monkeypatch):
    # Counted, not refused: the nav helpers swallow errors, so a read made
    # through one of them would fail quietly and the page would still render.
    asked = []
    real = db._pool.connection
    monkeypatch.setattr(db._pool, "connection", lambda *a, **k: asked.append(1) or real(*a, **k))
    resp = client.get("/login?next=/queue")
    assert asked == [], "the login page must not read the database for a visitor"
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    # An install where nobody has a login yet: the page says where to look. Fixed text, the same for everyone.
    assert "Nobody has a login yet? See “Site logins” in the README." in html
    assert 'name="username"' in html and 'name="password"' in html and 'name="_csrf"' in html
    assert "<nav" not in html and "<a " not in html  # no navigation, no links at all
    for word in ("Queue", "Incoming", "Final reports", "Settings</a>", "nav-count", "Sign in"):
        assert word not in html, word
    assert resp.headers["Cache-Control"] == "no-store"


@needs_db
def test_login_success(login_on, user, client):
    resp = _login(client, next="/t/500")
    assert resp.status_code == 302 and resp.headers["Location"] == "/t/500"
    s = _session(client)
    assert s["user"]["id"] == user["id"] and s["_permanent"] is True
    assert set(s["user"]) == {"id", "at", "fp"}  # no name, no password in the cookie
    cookie = resp.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Expires=" in cookie
    assert _sql("SELECT last_login_at IS NOT NULL FROM repair.app_user")[0][0] is True

    page = client.get("/queue")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Pat Smith" in html and "Log out" in html and 'action="/logout"' in html
    # The cookie is only re-sent when something in it changes (the first page added a CSRF token).
    assert "Set-Cookie" not in client.get("/queue").headers
    assert "Set-Cookie" not in client.get("/static/theme.css").headers
    # Already logged in: the login page has nothing to ask.
    assert client.get("/login").headers["Location"] == "/queue"
    assert client.get("/login?next=/scan").headers["Location"] == "/scan"


@needs_db
def test_login_and_logout_refuse_a_big_body_before_reading_it(login_on, user):
    """A stranger must not be able to make the app read megabytes: these two are the only open staff posts."""
    limit = app_module.LOGIN_BODY_MAX_BYTES
    assert limit == 64 * 1024
    big = b"a&" * (limit // 2) + b"a"  # one byte over
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:  # CSRF checks on, nobody logged in
        for path, method in (("/login", "POST"), ("/logout", "POST"), ("/login", "HEAD")):
            resp, read = _send(c, path, big, method=method)
            assert resp.status_code == 413 and read == 0, (path, method, resp.status_code, read)
            assert resp.mimetype == "text/plain", (path, method)
            # A short plain line, not the app's 413 page (that one is about photo uploads).
            assert b"<" not in resp.data and b"120 MB" not in resp.data and b"files" not in resp.data
        assert _send(c, "/login", big)[0].get_data(as_text=True) == "That is too much to send to the login page.\n"
        # No length given (a chunked post): its size can't be known, so it is refused unread too.
        for path in ("/login", "/logout"):
            resp, read = _send(c, path, b"username=pat", content_length=False, headers={"Transfer-Encoding": "chunked"})
            assert resp.status_code == 413 and read == 0, path
        # A header that only claims the size is enough: nothing is read to find out.
        resp = c.post("/login", data={"username": "pat"}, environ_overrides={"CONTENT_LENGTH": str(30 * 1024 * 1024)})
        assert resp.status_code == 413

        # At the limit the post is read and gets its usual answer (here: no token, so "open for a while").
        resp, read = _send(c, "/login", big[:-1])
        assert resp.status_code == 400 and read == limit and "open for a while" in _message(resp)
        resp, read = _send(c, "/logout", big[:-1])
        assert resp.status_code == 400 and read == limit
        # Every other staff address answers a stranger without reading anything, as before.
        resp, read = _send(c, "/queue", big * 4)
        assert _to_login(resp) and read == 0

        # A normal login still works with the longest "next" a browser would carry, and so does logging out.
        long_next = "/scan/go?ticket_id=" + "%23" * 1300  # about 4 KB, nearly 7 KB once the form encodes it
        resp = _login(c, _csrf=_token(c), next=long_next)
        assert resp.status_code == 302 and resp.headers["Location"] == long_next
        assert c.get("/queue").status_code == 200
        assert c.post("/logout", data={"_csrf": _token(c, "/queue")}).status_code == 302
        assert "user" not in _session(c)


@needs_db
def test_a_good_login_is_logged_with_the_address(login_on, user, client, caplog):
    """Nothing here raises the log level: app.py lets the app's own INFO lines through."""
    assert _login(client).status_code == 302
    lines = [r for r in caplog.records if r.name == "auth" and "logged in from" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    assert lines[0].getMessage() == "Login: pat logged in from 127.0.0.1"
    assert PASSWORD not in caplog.text
    assert logging.getLogger().getEffectiveLevel() >= logging.WARNING  # libraries are not switched to INFO


@needs_db
def test_failed_login_log_never_holds_what_was_typed_for_an_unknown_username(login_on, user, client, caplog):
    """People type a password into the username box. That must never reach the log."""
    with caplog.at_level(logging.INFO):
        _login(client, username="MyPassw0rd-typed-in-the-wrong-box", password="x" * 12)
        _login(client, username="pat", password="wrong guess 1")
    text = caplog.text
    assert "typed-in-the-wrong-box" not in text.lower()
    assert "an unknown username" in text and "for pat from" in text
    assert "wrong guess 1" not in text and "x" * 12 not in text


@needs_db
def test_a_username_that_breaks_the_rule_is_an_ordinary_wrong_try(login_on, user, client, caplog, monkeypatch):
    """A NUL byte (or anything else no username can hold) is "unknown": no database error, no 503."""
    checks = []
    real = users.check_password_hash
    monkeypatch.setattr(users, "check_password_hash", lambda h, p: checks.append(h) or real(h, p))
    typed = ("x\x00", "pat\x00", "\x00", "a b", "ab", "x" * 41, "pät")
    for username in typed:
        resp = _login(client, username=username, password=PASSWORD)
        assert resp.status_code == 200 and "match" in _message(resp), repr(username)
        assert "can't check logins" not in resp.get_data(as_text=True)
    assert "user" not in _session(client)
    assert users.check_login("pat\x00", PASSWORD) == (None, "unknown")
    # One hash check each, against the dummy, like any unknown username.
    assert checks == [users._dummy_hash()] * (len(typed) + 1)
    assert len(auth._login_fails["127.0.0.1"]) == len(typed)  # counted by the per-address brake
    assert [r.levelname for r in caplog.records if r.levelno >= logging.ERROR] == []
    failed = [r.getMessage() for r in caplog.records if r.name == "auth"]
    assert failed == ["Login failed (unknown) for an unknown username from 127.0.0.1"] * len(typed)
    # pat's own count of wrong tries was not touched.
    assert _sql("SELECT failed_logins, locked_until FROM repair.app_user")[0] == (0, None)
    assert _login(client).status_code == 302


def _waiting_for_a_login_lock():
    """How many database sessions are waiting for a per-username login lock right now."""
    return _sql("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = %s AND NOT granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                (users.LOGIN_LOCK_CLASS,))[0][0]


@needs_db
@pytest.mark.parametrize("username, locked_on, outcome", [
    ("pat", "pat", "ok"), (" PAT ", "pat", "ok"), ("nobody", "nobody", "unknown"), ("x\x00", "", "unknown"),
])
def test_tries_for_one_username_wait_their_turn_whether_it_exists_or_not(user, username, locked_on, outcome):
    """Two tries at once must not show which usernames exist. No timing guess: the lock is held and watched."""
    assert users.LOGIN_LOCK_CLASS == 4243  # must stay different from repair_db's per-ticket locks (4242)
    result = []
    with psycopg.connect(TEST_DSN) as holder:  # another try for the same username is being checked
        holder.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (users.LOGIN_LOCK_CLASS, locked_on))
        assert users.check_login("somebody.else", PASSWORD) == (None, "unknown")  # other usernames are not held up
        thread = threading.Thread(target=lambda: result.append(users.check_login(username, PASSWORD)))
        thread.start()
        try:
            deadline = time.time() + 30
            while not _waiting_for_a_login_lock():
                assert thread.is_alive() and time.time() < deadline, "the try did not wait for the username's lock"
                time.sleep(0.02)
            assert result == []  # it is waiting, and has checked nothing yet
            # The lock is the first thing it takes: the login's row is still free.
            holder.execute("SELECT 1 FROM repair.app_user WHERE username = %s FOR UPDATE NOWAIT", (locked_on,))
        finally:
            holder.rollback()  # the other try is done
            thread.join(30)
    assert not thread.is_alive() and len(result) == 1
    assert result[0][1] == outcome and (result[0][0] is not None) == (outcome == "ok")


@needs_db
def test_wrong_tries_at_the_same_moment_are_still_counted_one_by_one(user):
    """Ten wrong passwords at once: exactly LOGIN_MAX_FAILS are checked, the rest find the login paused."""
    outcomes = []
    threads = [threading.Thread(target=lambda n=n: outcomes.append(users.check_login("pat", f"wrong guess {n}")[1]))
               for n in range(users.LOGIN_MAX_FAILS + 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["locked"] * 2 + ["wrong"] * users.LOGIN_MAX_FAILS
    assert users.check_login("pat", PASSWORD) == (None, "locked")


@needs_db
def test_login_without_next_goes_to_the_queue(login_on, user, client):
    assert _login(client).headers["Location"] == "/queue"


@needs_db
def test_username_is_trimmed_and_case_blind_but_the_password_is_not(login_on, user, client):
    assert _login(client, password=PASSWORD.upper()).status_code == 200
    assert _login(client, password=PASSWORD + " ").status_code == 200
    assert "user" not in _session(client)
    assert _login(client, username="  PaT ").status_code == 302


@needs_db
def test_wrong_password_and_unknown_user_look_the_same(login_on, user, client, monkeypatch):
    checks = []
    real = users.check_password_hash
    monkeypatch.setattr(users, "check_password_hash", lambda h, p: checks.append(h) or real(h, p))

    wrong = _login(client, password="not the password")
    unknown = _login(client, username="nobody", password="not the password")
    users.set_active(user["id"], False)
    inactive = _login(client)
    for resp in (wrong, unknown, inactive):
        assert resp.status_code == 200 and "user" not in _session(client)
    assert _message(wrong) == _message(unknown) == _message(inactive)
    assert "match" in _message(wrong)
    # Every attempt cost exactly one password-hash check, so the time taken says nothing either.
    assert len(checks) == 3
    assert checks[1] == users._dummy_hash() and checks[1] != checks[0]
    # Only the username box differs between the pages (and it only echoes what was typed).
    strip = lambda r, name: r.get_data(as_text=True).replace(f'value="{name}"', 'value=""')  # noqa: E731
    assert strip(wrong, "pat") == strip(unknown, "nobody")


@needs_db
def test_lockout_after_repeated_wrong_passwords_and_its_expiry(login_on, user, client, monkeypatch):
    checks = []
    real = users.check_password_hash
    monkeypatch.setattr(users, "check_password_hash", lambda h, p: checks.append(h) or real(h, p))
    for n in range(users.LOGIN_MAX_FAILS):
        resp = _login(client, password=f"wrong guess {n}")
        assert resp.status_code == 200
    first_message = _message(resp)
    row = _sql("SELECT failed_logins, locked_until > now(), locked_until < now() + interval '16 minutes' "
               "FROM repair.app_user")[0]
    assert row == (0, True, True)

    # Paused: even the right password is turned away, with the same message and the same one hash check.
    resp = _login(client)
    assert resp.status_code == 200 and "user" not in _session(client)
    assert _message(resp) == first_message and str(users.LOGIN_LOCK_MINUTES) in first_message
    assert len(checks) == users.LOGIN_MAX_FAILS + 1
    assert users.list_users()[0]["locked"] is True

    _sql("UPDATE repair.app_user SET locked_until = now() - interval '1 second'")  # 15 minutes later
    assert _login(client).status_code == 302
    assert _sql("SELECT failed_logins, locked_until FROM repair.app_user")[0] == (0, None)


@needs_db
def test_a_good_login_resets_the_count_of_wrong_tries(login_on, user, client):
    for _ in range(users.LOGIN_MAX_FAILS - 1):
        _login(client, password="wrong guess")
    assert _sql("SELECT failed_logins FROM repair.app_user")[0][0] == users.LOGIN_MAX_FAILS - 1
    assert _login(client).status_code == 302
    assert _sql("SELECT failed_logins, locked_until FROM repair.app_user")[0] == (0, None)


@needs_db
def test_lockout_is_per_login_not_per_site(login_on, user, client):
    users.create_user("sam", "Sam", PASSWORD)
    for _ in range(users.LOGIN_MAX_FAILS):
        _login(client, password="wrong guess")
    assert _login(client).status_code == 200            # pat is paused
    assert _login(client, username="sam").status_code == 302  # sam is not


@needs_db
def test_inactive_user_cannot_log_in(login_on, user, client):
    users.set_active(user["id"], False)
    assert _login(client).status_code == 200 and "user" not in _session(client)
    assert _sql("SELECT failed_logins, last_login_at FROM repair.app_user")[0] == (0, None)
    users.set_active(user["id"], True)
    assert _login(client).status_code == 302


@needs_db
def test_enormous_password_is_refused_without_hashing_it(login_on, user, client, monkeypatch):
    seen = []
    real = users.check_password_hash
    monkeypatch.setattr(users, "check_password_hash", lambda h, p: seen.append(len(p)) or real(h, p))
    assert _login(client, password="x" * 5000).status_code == 200
    assert seen == [0]


@needs_db
def test_per_address_brake(login_on, user, client, monkeypatch):
    monkeypatch.setattr(auth, "LOGIN_CLIENT_MAX_FAILS", 3)
    for n in range(3):
        assert _login(client, username=f"guess{n}", password="wrong guess").status_code == 200
    resp = _login(client)  # the right password, but this address is paused
    assert resp.status_code == 429 and "user" not in _session(client)
    assert "Too many wrong tries from this address" in _message(resp)
    assert _sql("SELECT last_login_at FROM repair.app_user")[0][0] is None
    # Another address is not held back by it.
    resp = client.post("/login", data={"username": "pat", "password": PASSWORD},
                       environ_base={"REMOTE_ADDR": "203.0.113.50"})
    assert resp.status_code == 302


def test_per_address_brake_forgets_old_tries(monkeypatch):
    now = time.time()
    monkeypatch.setattr(auth, "_login_fails", {"198.51.100.7": [now - 30] * auth.LOGIN_CLIENT_MAX_FAILS})
    assert auth.login_paused("198.51.100.7") is True
    old = now - auth.LOGIN_CLIENT_WINDOW_SECONDS - 1
    monkeypatch.setattr(auth, "_login_fails", {"198.51.100.7": [old] * auth.LOGIN_CLIENT_MAX_FAILS})
    assert auth.login_paused("198.51.100.7") is False


@needs_db
def test_login_form_is_csrf_protected_and_a_stale_page_gets_the_form_back(login_on, user):
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as c:  # CSRF checks on
        resp = _login(c)  # no token at all
        assert resp.status_code == 400 and "user" not in _session(c)
        assert "open for a while" in _message(resp) and 'name="password"' in resp.get_data(as_text=True)
        token = _token(c)
        assert _login(c, _csrf="not-the-token").status_code == 400
        assert _login(c, _csrf=token).status_code == 302
        assert _session(c).get("_csrf") != token  # logging in starts a clean session
        # Logging out needs the token too.
        assert c.post("/logout").status_code == 400 and "user" in _session(c)
        assert c.post("/logout", data={"_csrf": _token(c, "/queue")}).status_code == 302
        assert "user" not in _session(c)


@needs_db
def test_login_starts_from_a_clean_session(login_on, user, client):
    with client.session_transaction() as s:
        s["tech"] = {"id": 99, "name": "Left over", "at": time.time(), "fp": "x"}
        s["admin"] = {"at": time.time(), "fp": "x"}
        s["_csrf"] = "old-token"
    assert _login(client).status_code == 302
    assert set(_session(client)) == {"user", "_permanent"}


# ---------------------------------------------------------------- where "next" may point


BAD_NEXT = (
    "//evil.example", "//evil.example/queue", "/\\evil.example", "/\\/evil.example", "\\\\evil.example",
    "https://evil.example", "http://evil.example/queue", "javascript:alert(1)", "evil.example", "queue",
    "/queue\nSet-Cookie: x=1", "/\tevil.example", "/\t/evil.example", "/queue\r", "/a\x00b", "/a\x7fb",
    " /queue", "", None,
)


def test_safe_next_only_takes_local_paths():
    for target in BAD_NEXT:
        assert auth.safe_next(target, "/home") == "/home", repr(target)
    for target in ("/", "/queue", "/t/500?x=1&y=2", "/scan/go?ticket_id=%23500", "/a//b", "/a b", "/é"):
        assert auth.safe_next(target, "/home") == target


@needs_db
@pytest.mark.parametrize("target", [t for t in BAD_NEXT if t])
def test_login_never_redirects_off_site(login_on, user, client, target):
    resp = _login(client, next=target)
    assert resp.status_code == 302 and resp.headers["Location"] == "/queue"
    client.post("/logout")
    page = client.get("/login", query_string={"next": target})
    assert 'name="next" value=""' in page.get_data(as_text=True)


@needs_db
@pytest.mark.parametrize("target", ["//evil.example", "/\\evil.example", "https://evil.example", "/queue\n"])
def test_tech_and_settings_sign_in_use_the_same_check(clean_db, client, monkeypatch, target):
    repair_db.create_tech("Kyler", "1234")
    tid = repair_db.list_techs()[0]["id"]
    resp = client.post("/tech", data={"tech_id": tid, "pin": "1234", "next": target})
    assert resp.status_code == 302 and resp.headers["Location"] == "/queue"
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(auth, "_admin_fails", {})
    resp = client.post("/admin/login", data={"password": "s3cret", "next": target})
    assert resp.status_code == 302 and resp.headers["Location"] == "/admin/"
    # A local target still works for both.
    assert client.post("/tech", data={"tech_id": tid, "pin": "1234", "next": "/t/500"}).headers["Location"] == "/t/500"
    resp = client.post("/admin/login", data={"password": "s3cret", "next": "/ad/"})
    assert resp.headers["Location"] == "/ad/"


# ---------------------------------------------------------------- logging out, being logged out


@needs_db
def test_logout_clears_the_tech_sign_in_and_the_settings_grant_too(logged_in, client, zd, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(auth, "_admin_fails", {})
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    client.post("/admin/login", data={"password": "s3cret"})
    assert {"user", "tech", "admin"} <= set(_session(client))
    assert client.get("/admin/").status_code == 200

    resp = client.post("/logout")
    assert resp.status_code == 302 and resp.headers["Location"] == "/login"
    assert _session(client) == {}
    assert _to_login(client.get("/queue"), "/queue")
    assert _to_login(client.get("/admin/"), "/admin/")
    # Logging back in does not bring the tech or the Settings grant back.
    _login(client)
    assert set(_session(client)) == {"user", "_permanent"}
    assert client.get("/admin/").status_code == 302


@needs_db
def test_logout_needs_no_get(logged_in, client):
    assert client.get("/logout").status_code == 405
    assert "user" in _session(client)


@needs_db
def test_deactivating_a_user_logs_them_out_everywhere(logged_in, client):
    other = _device()  # the same person on a second device
    idle = _device()   # and a third (a lost phone) that makes NO request while the login is off
    assert _login(other).status_code == 302 and _login(idle).status_code == 302
    assert client.get("/queue").status_code == 200 and other.get("/queue").status_code == 200
    assert idle.get("/queue").status_code == 200
    held = _session(idle)["user"]
    users.set_active(logged_in["id"], False)
    assert _to_login(client.get("/queue"), "/queue")
    assert _to_login(other.get("/t/500"), "/t/500")
    assert "user" not in _session(client) and "user" not in _session(other)

    users.set_active(logged_in["id"], True)
    # Switching it back on does not revive old sessions. The two devices above
    # asked while the login was off, and that request erased their cookies. The
    # idle one still holds its cookie exactly as it was. It is refused because
    # switching the login off moved session_epoch on, which the cookie is tied to.
    assert _to_login(client.get("/queue"), "/queue")
    assert _session(idle)["user"] == held
    assert _to_login(idle.get("/queue"), "/queue")
    assert _to_login(idle.post("/t/500/add"))
    assert "user" not in _session(idle)
    assert _sql("SELECT session_epoch FROM repair.app_user")[0][0] == 1
    # Logging in again works, with the same password.
    assert _login(idle).status_code == 302 and idle.get("/queue").status_code == 200


@needs_db
def test_switching_a_login_off_and_on_in_settings_keeps_its_old_sessions_dead(logged_in, client, zd):
    """The same through the Settings page: off, then on again with the same password."""
    sam = users.create_user("sam", "Sam Lee", PASSWORD)
    phone = _device()  # sam's lost phone: logged in, then not used while the login is off
    assert _login(phone, username="sam").status_code == 302 and phone.get("/queue").status_code == 200
    held = _session(phone)["user"]

    # Saving with the login left on (a new name) logs nobody out.
    client.post("/admin/user", data={"id": sam, "name": "Samantha Lee", "active": "on"})
    assert phone.get("/queue").status_code == 200

    client.post("/admin/user", data={"id": sam, "name": "Samantha Lee"})  # Active unticked
    assert "switched off and logged out everywhere" in _flashes(client)
    client.post("/admin/user", data={"id": sam, "name": "Samantha Lee", "active": "on"})  # and ticked again
    assert users.get_user("sam")["active"] is True

    assert _session(phone)["user"] == held  # the phone made no request in between
    assert _to_login(phone.get("/queue"), "/queue")
    assert "user" not in _session(phone)
    assert _login(phone, username="sam").status_code == 302  # a fresh login with the same password is fine
    assert client.get("/queue").status_code == 200  # the manager's own login is untouched


@needs_db
def test_changing_the_password_logs_them_out_everywhere(logged_in, client):
    other = _device()
    assert _login(other).status_code == 302
    users.set_password(logged_in["id"], "a brand new password")
    assert _to_login(client.get("/queue"), "/queue")
    assert _to_login(other.get("/queue"), "/queue")
    assert _login(client).status_code == 200  # the old password is gone
    assert _login(client, password="a brand new password").status_code == 302
    assert _to_login(other.get("/queue"), "/queue")  # the other device has to log in again too


@needs_db
def test_deleted_user_and_tampered_session_are_logged_out(logged_in, client):
    with client.session_transaction() as s:
        s["user"] = {**s["user"], "fp": "0" * 16}
    assert _to_login(client.get("/queue"), "/queue")
    for junk in ("pat", {"id": "pat"}, {"id": logged_in["id"]}, {"id": logged_in["id"], "at": "soon"}, []):
        with client.session_transaction() as s:
            s["user"] = junk
        assert _to_login(client.get("/queue"), "/queue"), junk
    _login(client)
    _sql("DELETE FROM repair.app_user")
    assert _to_login(client.get("/queue"), "/queue")


@needs_db
def test_login_expires_after_login_session_hours(logged_in, client, monkeypatch):
    def age(hours):
        with client.session_transaction() as s:
            s["user"] = {**s["user"], "at": time.time() - hours * 3600}

    monkeypatch.delenv("LOGIN_SESSION_HOURS", raising=False)
    age(719)  # default: 720 hours, 30 days
    assert client.get("/queue").status_code == 200
    age(721)
    assert _to_login(client.get("/queue"), "/queue")
    assert "user" not in _session(client)

    monkeypatch.setenv("LOGIN_SESSION_HOURS", "2")
    _login(client)
    age(1)
    assert client.get("/queue").status_code == 200
    age(3)
    assert _to_login(client.get("/queue"), "/queue")

    for junk in ("soon", "0", "-5", "nan"):  # a bad value falls back to 30 days, never to "forever"
        monkeypatch.setenv("LOGIN_SESSION_HOURS", junk)
        assert auth.login_session_hours() == 720


# ---------------------------------------------------------------- the tech PIN step is unchanged


@needs_db
def test_tech_pin_flow_still_works_when_logged_in(logged_in, client, zd):
    assert _to_login(_device().get("/tech"), "/tech")  # the PIN page itself is behind the login
    page = client.get("/queue").get_data(as_text=True)
    assert 'href="/tech?next=/queue"' in page and ">Sign in<" in page and "Log out" in page

    # Posting still needs the name + PIN, exactly as before.
    resp = client.post("/t/500/add")
    assert resp.status_code == 302 and "/tech" in resp.headers["Location"]
    assert repair_db.get_rma(500) is None

    repair_db.create_tech("Kyler", "1234")
    tid = repair_db.list_techs()[0]["id"]
    assert b"don&#39;t match" in client.post("/tech", data={"tech_id": tid, "pin": "0000"}).data
    resp = client.post("/tech", data={"tech_id": tid, "pin": "1234", "next": "/t/500"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/t/500"
    assert client.post("/t/500/add").status_code == 302
    assert repair_db.get_rma(500)["added_by"] == "Kyler"  # the record names the tech, not the login

    page = client.get("/queue").get_data(as_text=True)
    assert "Kyler" in page and "Sign out" in page and "Pat Smith" in page and "Log out" in page
    # Signing the tech out leaves the site login alone.
    assert client.post("/tech/signout").status_code == 302
    s = _session(client)
    assert "tech" not in s and "user" in s
    assert client.get("/queue").status_code == 200


@needs_db
def test_tech_and_settings_sign_ins_still_run_out_on_their_own_clocks(logged_in, client, zd, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(auth, "_admin_fails", {})
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    client.post("/admin/login", data={"password": "s3cret"})
    with client.session_transaction() as s:
        s["tech"] = {**s["tech"], "at": time.time() - 13 * 3600}   # TECH_SESSION_HOURS is 12
        s["admin"] = {**s["admin"], "at": time.time() - 9 * 3600}  # ADMIN_SESSION_HOURS is 8
    page = client.get("/queue")
    assert page.status_code == 200 and b"Sign out" not in page.data and b"Log out" in page.data
    assert "/admin/login" in client.get("/admin/").headers["Location"]
    s = _session(client)
    assert "tech" not in s and "admin" not in s and "user" in s  # each one that ran out is gone from the cookie


def test_settings_grant_in_the_cookie_says_nothing_about_the_password(client, monkeypatch):
    """The cookie is signed, not hidden. A plain hash of the Settings password in it could be guessed at home."""
    password = "Ridgeline2026!"
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    monkeypatch.setattr(auth, "_admin_fails", {})
    assert client.post("/admin/login", data={"password": password}).status_code == 302
    grant = _session(client)["admin"]
    text = _cookie_text(client)
    assert '"admin"' in text and grant["fp"] in text  # this is what the device holds
    assert password not in text
    assert hashlib.sha256(password.encode()).hexdigest()[:16] not in text  # what it held before
    for digest in (hashlib.sha256, hashlib.sha1, hashlib.md5, hashlib.sha512):
        assert grant["fp"] not in digest(password.encode()).hexdigest()
    # It is keyed with the app's secret, which never leaves the server.
    key = flask_app.secret_key
    key = key.encode() if isinstance(key, str) else key
    assert grant["fp"] == hmac.new(key, password.encode(), hashlib.sha256).hexdigest()[:16]
    with flask_app.test_request_context():
        mine = auth._admin_fingerprint(password)
        assert mine == grant["fp"] and auth._admin_fingerprint(password + "x") != mine
        monkeypatch.setattr(flask_app, "secret_key", b"another server's key, as bytes")
        assert auth._admin_fingerprint(password) != mine


def test_a_settings_grant_that_is_no_longer_good_is_taken_out_of_the_cookie(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(auth, "_admin_fails", {})

    def settings_asks_for_the_password():
        resp = client.get("/admin/")
        return resp.status_code == 302 and "/admin/login" in resp.headers["Location"]

    # After ADMIN_SESSION_HOURS (8) the grant is gone from the cookie, not just ignored.
    client.post("/admin/login", data={"password": "s3cret"})
    assert "admin" in _session(client)
    with client.session_transaction() as s:
        s["admin"] = {**s["admin"], "at": time.time() - 9 * 3600}
    assert settings_asks_for_the_password()
    assert "admin" not in _session(client) and '"admin"' not in _cookie_text(client)

    # A changed ADMIN_PASSWORD still ends the grant, and removes it too.
    client.post("/admin/login", data={"password": "s3cret"})
    assert "admin" in _session(client)
    monkeypatch.setenv("ADMIN_PASSWORD", "changed since")
    assert settings_asks_for_the_password()
    assert "admin" not in _session(client)

    # Anything that is not a grant this app wrote is refused and removed, never an error.
    old_style = hashlib.sha256(b"changed since").hexdigest()[:16]  # what the cookie held before: a plain hash
    for junk in ("x", ["x"], 7, None, {}, {"at": "soon", "fp": "x"}, {"at": time.time()},
                 {"at": time.time(), "fp": "é"}, {"at": time.time(), "fp": old_style}):
        with client.session_transaction() as s:
            s["admin"] = junk
        assert settings_asks_for_the_password(), junk
        assert "admin" not in _session(client), junk

    # With no ADMIN_PASSWORD, Settings is open and the cookie is left alone.
    client.post("/admin/login", data={"password": "changed since"})
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    with flask_app.test_request_context():
        assert auth.is_admin() is True
    assert "admin" in _session(client)


@needs_db
def test_nav_is_unchanged_when_the_login_is_off(tech, client, zd):
    """LOGIN_REQUIRED=0: no name, no Log out; an old login cookie is ignored."""
    users.create_user("pat", "Pat Smith", PASSWORD)
    with client.session_transaction() as s:
        s["user"] = {"id": 1, "at": time.time(), "fp": "x"}
    for path in ("/queue", "/", "/admin/"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert b"Log out" not in page.data and b"/logout" not in page.data and b"nav-user" not in page.data
    assert b"Sign out" in client.get("/queue").data
    # The login page has nothing to do, and logging out is harmless.
    assert client.get("/login").headers["Location"] == "/queue"
    assert client.get("/login?next=/scan").headers["Location"] == "/scan"
    assert client.post("/login", data={"username": "pat", "password": PASSWORD}).headers["Location"] == "/queue"
    assert "_permanent" not in _session(client)
    assert client.post("/logout").headers["Location"] == "/login"
    assert _session(client) == {}


@needs_db
def test_one_pager_pages_are_gated_and_offer_log_out(logged_in, client, monkeypatch):
    page = client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Logged in as Pat Smith" in html and 'action="/logout"' in html
    assert client.get("/lookup?ticket_id=77").headers["Location"] == "/ticket/77"
    client.post("/logout")
    for path in ("/", "/lookup?ticket_id=77", "/ticket/77"):
        assert _to_login(client.get(path), path)


@needs_db
def test_a_login_without_a_full_name_shows_its_username(login_on, clean_db, client):
    users.create_user("shipping@example.com", "", PASSWORD)
    assert _login(client, username="shipping@example.com").status_code == 302
    assert b"shipping@example.com" in client.get("/queue").data


# ---------------------------------------------------------------- Settings: site logins


@needs_db
def test_settings_lists_adds_and_edits_logins(logged_in, client, zd):
    page = client.get("/admin/").get_data(as_text=True)
    assert 'id="users"' in page and "Site logins" in page and ">pat<" in page
    assert "switched off" not in page

    resp = client.post("/admin/user", data={"op": "create", "username": " Sam.Lee@Example.com ",
                                             "name": "  Sam   Lee ", "password": "another good one"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/admin/#users")
    sam = users.get_user("sam.lee@example.com")
    assert sam["name"] == "Sam Lee" and sam["active"] is True
    assert "Added the login sam.lee@example.com" in _flashes(client)

    other = _device()
    assert _login(other, username="sam.lee@example.com", password="another good one").status_code == 302
    # A new name only: still logged in.
    client.post("/admin/user", data={"id": sam["id"], "name": "Samantha Lee", "active": "on"})
    assert _flashes(client) == "Saved sam.lee@example.com."
    assert users.get_user("sam.lee@example.com")["name"] == "Samantha Lee"
    assert b"Samantha Lee" in other.get("/queue").data
    # A new password: logged out everywhere, old password dead, lockout cleared.
    _sql("UPDATE repair.app_user SET failed_logins = 5, locked_until = now() + interval '10 minutes' "
         "WHERE id = %s", (sam["id"],))
    assert "Paused after too many wrong passwords" in client.get("/admin/").get_data(as_text=True)
    client.post("/admin/user", data={"id": sam["id"], "name": "Samantha Lee", "active": "on",
                                      "password": "third time lucky"})
    assert "with a new password" in _flashes(client)
    assert _to_login(other.get("/queue"), "/queue")
    assert _login(other, username="sam.lee@example.com", password="another good one").status_code == 200
    assert _login(other, username="sam.lee@example.com", password="third time lucky").status_code == 302
    # Switched off: logged out, and can't log back in.
    client.post("/admin/user", data={"id": sam["id"], "name": "Samantha Lee"})
    assert "switched off and logged out everywhere" in _flashes(client)
    assert users.get_user("sam.lee@example.com")["active"] is False
    assert _to_login(other.get("/queue"), "/queue")
    assert _login(other, username="sam.lee@example.com", password="third time lucky").status_code == 200
    assert client.get("/queue").status_code == 200  # the person doing the editing is untouched


@needs_db
def test_settings_refuses_bad_usernames_weak_passwords_and_duplicates(logged_in, client, zd):
    def add(username, password, name="X"):
        client.post("/admin/user", data={"op": "create", "username": username, "name": name, "password": password})
        return _flashes(client)

    assert add("ab", "long enough pw").startswith("A username is 3 to 40 characters")
    assert add("has space", "long enough pw").startswith("A username is 3 to 40 characters")
    assert add("x" * 41, "long enough pw").startswith("A username is 3 to 40 characters")
    assert "too weak" in add("sam", "short")
    assert "too weak" in add("samantha.lee", "Samantha.Lee")  # the same as the username
    assert "too long" in add("sam", "x" * 201)
    assert add("PAT", "long enough pw") == "There is already a login named pat."
    assert [u["username"] for u in users.list_users()] == ["pat"]

    # Editing: a weak new password is refused and nothing else is saved either.
    client.post("/admin/user", data={"id": logged_in["id"], "name": "Changed", "active": "on", "password": "short"})
    assert "too weak" in _flashes(client)
    assert users.get_user("pat")["name"] == "Pat Smith"
    assert client.get("/queue").status_code == 200  # still logged in: the password did not change
    client.post("/admin/user", data={"id": 9999, "name": "Ghost", "active": "on"})
    assert "no longer exists" in _flashes(client)
    client.post("/admin/user", data={"id": "not-a-number", "name": "Ghost", "active": "on"})
    assert "no longer exists" in _flashes(client)


@needs_db
def test_settings_will_not_switch_off_the_last_login(logged_in, client, zd):
    client.post("/admin/user", data={"id": logged_in["id"], "name": "Pat Smith"})  # active box unticked
    assert users.get_user("pat")["active"] is True
    assert "only login switched on" in _flashes(client)
    users.create_user("sam", "Sam", PASSWORD)
    client.post("/admin/user", data={"id": logged_in["id"], "name": "Pat Smith"})
    assert users.get_user("pat")["active"] is False
    assert _to_login(client.get("/queue"), "/queue")  # pat switched their own login off


def _waiting_for_a_row_lock(fragment):
    """How many database sessions running a statement with this text are waiting for a lock right now."""
    return _sql("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND query LIKE %s", ("%" + fragment + "%",))[0][0]


@needs_db
def test_two_saves_at_once_cannot_switch_off_the_last_two_logins(user):
    """Pat and Sam are the only logins on, and two saves at once switch off one each. The second
    must wait for the first, count again and refuse, so one login stays on. No timing guess: the
    first save is held open in its transaction while the second is watched waiting for it."""
    sam = users.create_user("sam", "Sam", PASSWORD)
    result = []
    with psycopg.connect(TEST_DSN) as first:  # the first save: pat switched off, not committed yet
        first.execute("UPDATE repair.app_user SET active = false WHERE id = %s", (user["id"],))
        second = threading.Thread(target=lambda: result.append(users.update_user(sam, "Sam", False, keep_one_on=True)))
        second.start()
        try:
            deadline = time.time() + 30
            while not _waiting_for_a_row_lock("WHERE active ORDER BY id FOR UPDATE"):
                assert second.is_alive() and time.time() < deadline, "the second save did not wait for the first"
                time.sleep(0.02)
            assert result == []  # still waiting: it has neither counted nor saved
        finally:
            first.commit()
            second.join(30)
    assert not second.is_alive() and result == [False]
    assert users.get_user("sam")["active"] is True and users.get_user("pat")["active"] is False
    assert users.count_active() == 1
    # Without the rule (no login required), the same save goes through.
    assert users.update_user(sam, "Sam", False) is True and users.count_active() == 0


@needs_db
def test_keep_one_on_only_stops_the_last_login_that_is_on(user):
    sam = users.create_user("sam", "Sam", PASSWORD)
    assert users.update_user(sam, "Sam Lee", False, keep_one_on=True) is True  # pat is still on
    assert users.get_user("sam")["name"] == "Sam Lee" and users.get_user("sam")["active"] is False
    assert users.update_user(user["id"], "Pat", False, "a brand new password", keep_one_on=True) is False
    assert users.get_user("pat")["name"] == "Pat Smith" and users.check_login("pat", PASSWORD)[1] == "ok"
    assert users.update_user(sam, "Sam", False, keep_one_on=True) is True  # already off: saving it off again is fine
    assert users.update_user(user["id"], "Pat", True, "a brand new password", keep_one_on=True) is True
    assert users.check_login("pat", "a brand new password")[1] == "ok"


@needs_db
def test_settings_logins_still_need_the_settings_password(logged_in, client, zd, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(auth, "_admin_fails", {})
    new = {"op": "create", "username": "sam", "name": "Sam", "password": "another good one"}
    resp = client.post("/admin/user", data=new)
    assert resp.status_code == 302 and "/admin/login" in resp.headers["Location"]
    resp = client.post("/admin/user", data={"id": logged_in["id"], "name": "Hacked", "active": "on",
                                             "password": "attacker chosen"})
    assert "/admin/login" in resp.headers["Location"]
    assert [u["username"] for u in users.list_users()] == ["pat"]
    assert users.get_user("pat")["name"] == "Pat Smith" and client.get("/queue").status_code == 200
    assert b"Site logins" not in client.get("/admin/", follow_redirects=True).data

    assert client.post("/admin/login", data={"password": "s3cret"}).status_code == 302
    assert client.post("/admin/user", data=new).status_code == 302
    assert users.get_user("sam") is not None
    # And without a site login the Settings password alone opens nothing.
    other = _device()
    assert _to_login(other.post("/admin/login", data={"password": "s3cret"}))
    assert _to_login(other.post("/admin/user", data={**new, "username": "eve"}))
    assert users.get_user("eve") is None


@needs_db
def test_settings_says_when_the_login_is_off(clean_db, client, zd):
    users.create_user("pat", "Pat Smith", PASSWORD)
    page = client.get("/admin/").get_data(as_text=True)
    assert "Site logins" in page and "The site login is switched off" in page and "LOGIN_REQUIRED=0" in page
    # The list still works, so logins can be set up before the login is switched on.
    # (With it off nobody can be locked out, so even the only login may be switched off.)
    client.post("/admin/user", data={"id": users.get_user("pat")["id"], "name": "Pat Smith"})
    assert users.get_user("pat")["active"] is False
    client.post("/admin/user", data={"op": "create", "username": "sam", "name": "Sam", "password": "another good one"})
    assert users.get_user("sam") is not None


@needs_db
def test_every_post_form_carries_the_csrf_token(logged_in, client, zd):
    """Every other Settings test posts with CSRF checks off, so a form that lost its token would pass them."""
    repair_db.create_tech("Kyler", "1234")
    client.post("/tech", data={"tech_id": repair_db.list_techs()[0]["id"], "pin": "1234"})
    _add(client)
    users.create_user("sam", "Sam", PASSWORD)
    forms = 0
    for path in ("/", "/queue", "/incoming", "/scan", "/t/500", "/admin/", "/ad/", "/report/", "/final-reports",
                 "/tech"):
        page = client.get(path)
        assert page.status_code == 200, path
        for form in re.findall(r"<form\b[^>]*>.*?</form>", page.get_data(as_text=True), re.S | re.I):
            if re.search(r"<form\b[^>]*method=[\"']?post", form, re.I):
                forms += 1
                assert 'name="_csrf"' in form, (path, form[:160])
    assert forms >= 10


# ---------------------------------------------------------------- the rules and the data functions


def test_username_and_password_rules():
    for good in ("pat", "pat.smith", "pat_smith-2", "pat@example.com", "a" * 40, "007"):
        assert users.username_problem(users.clean_username(good)) is None, good
    for bad in ("", "ab", "a" * 41, "pat smith", "pat/smith", "pät", "pat\n", "<pat>", "pat;"):
        assert users.username_problem(bad) is not None, repr(bad)
    assert users.clean_username("  Pat@Example.COM ") == "pat@example.com"
    assert users.username_problem("PAT") is not None  # rules apply to the cleaned, lower-case form

    assert users.password_problem("x" * 10, "pat") is None
    assert users.password_problem("x" * 200, "pat") is None
    assert "too weak" in users.password_problem("x" * 9, "pat")
    assert "too weak" in users.password_problem("", "pat")
    assert "too long" in users.password_problem("x" * 201, "pat")
    assert "too weak" in users.password_problem("Pat@Example.com", "pat@example.com")
    generated = users.generate_password()
    assert len(generated) >= 20 and users.password_problem(generated, "pat") is None
    assert generated != users.generate_password()


@needs_db
def test_migrations_011_and_012_make_the_login_table(migrated):
    columns = {row[0] for row in _sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'repair' AND table_name = 'app_user'")}
    assert columns == {"id", "username", "name", "password_hash", "active", "failed_logins", "locked_until",
                       "last_login_at", "created_at", "session_epoch"}
    for name in ("011_app_user.sql", "012_app_user_session_epoch.sql"):
        assert _sql("SELECT 1 FROM rtm.schema_migrations WHERE filename = %s", (name,)), name


@needs_db
def test_migration_012_adds_the_column_to_a_database_that_already_ran_011(clean_db):
    """012 is its own file so a database that ran 011 before it existed still gets the column."""
    text = open(os.path.join(ROOT, "migrations", "012_app_user_session_epoch.sql"), encoding="utf-8").read()
    with psycopg.connect(TEST_DSN) as conn:  # one transaction, rolled back at the end: nothing is left changed
        conn.execute("ALTER TABLE repair.app_user DROP COLUMN session_epoch")  # the table as 011 made it
        conn.execute("INSERT INTO repair.app_user (username, password_hash) VALUES ('early', 'x')")
        conn.execute(text)
        assert conn.execute("SELECT session_epoch FROM repair.app_user").fetchall() == [(0,)]
        with pytest.raises(psycopg.errors.NotNullViolation):
            with conn.transaction():
                conn.execute("UPDATE repair.app_user SET session_epoch = NULL")
        conn.execute("UPDATE repair.app_user SET session_epoch = 3")
        conn.execute(text)  # running it again changes nothing
        assert conn.execute("SELECT session_epoch FROM repair.app_user").fetchall() == [(3,)]
        conn.rollback()
    assert users.list_users() == []


@needs_db
def test_user_data_functions(clean_db):
    user_id = users.create_user("  Pat ", "  Pat   Smith ", PASSWORD)
    row = users.get_user("PAT")
    assert row["id"] == user_id and row["username"] == "pat" and row["name"] == "Pat Smith"
    stored = users.get_user_auth(user_id)["password_hash"]
    assert PASSWORD not in stored and stored.startswith(("scrypt:", "pbkdf2:"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        users.create_user("PAT", "Other", PASSWORD)
    with pytest.raises(psycopg.errors.CheckViolation):  # the table itself refuses mixed case
        _sql("INSERT INTO repair.app_user (username, password_hash) VALUES ('Pat2', 'x')")
    assert users.count_active() == 1 and users.count_all() == 1
    sam_id = users.create_user("sam", "", PASSWORD)
    users.set_active(user_id, False)
    assert users.count_active() == 1 and users.count_all() == 2
    assert [(u["username"], u["active"], u["locked"]) for u in users.list_users()] == [
        ("pat", False, False), ("sam", True, False)]

    assert users.check_login("sam", PASSWORD)[1] == "ok"
    assert users.check_login("sam", "wrong")[1] == "wrong"
    assert users.check_login("pat", PASSWORD) == (None, "inactive")
    assert users.check_login("nobody", PASSWORD) == (None, "unknown")
    found, outcome = users.check_login(" SAM ", PASSWORD)
    assert outcome == "ok" and found["username"] == "sam" and "password_hash" in found

    users.update_user(user_id, "Patricia", True, None)
    assert users.get_user_auth(user_id)["password_hash"] == stored  # no new password: the hash is untouched
    users.update_user(user_id, "Patricia", True, "a brand new password")
    assert users.get_user_auth(user_id)["password_hash"] != stored
    assert users.check_login("pat", "a brand new password")[1] == "ok"

    # session_epoch moves on every time the login is saved as switched off, and only then.
    def epoch():
        return users.get_user_auth(user_id)["session_epoch"]

    assert epoch() == 1 and users.get_user_auth(sam_id)["session_epoch"] == 0  # pat was switched off once above
    users.set_active(user_id, True)
    users.update_user(user_id, "Patricia", True, None)
    users.update_user(user_id, "Patricia", True, "yet another password")
    users.set_password(user_id, "a brand new password")
    assert epoch() == 1
    assert users.check_login("pat", "a brand new password")[0]["session_epoch"] == 1
    users.set_active(user_id, False)
    assert epoch() == 2
    users.update_user(user_id, "Patricia", False, None)
    assert epoch() == 3
    users.update_user(user_id, "Patricia", False, "a brand new password")
    assert epoch() == 4 and users.get_user_auth(sam_id)["session_epoch"] == 0
    assert users.count_active() == 1 and users.count_all() == 2


# ---------------------------------------------------------------- manage.py (run as a real command)


def _manage(*args, stdin=None, dsn=None, text=True):
    env = {**os.environ, "DATABASE_URL": TEST_DSN if dsn is None else dsn, "RTM_DATABASE_URL": ""}
    return subprocess.run(
        [sys.executable, os.path.join(ROOT, "manage.py"), *args],
        input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True, text=text, cwd=ROOT, env=env, timeout=60,
    )


def _failed(result, words):
    """Exit 1, nothing on stdout, and one clean line on stderr containing ``words``."""
    err = result.stderr.strip()
    return (result.returncode == 1 and result.stdout == "" and words in err
            and "Traceback" not in err and len(err.splitlines()) == 1)


@needs_db
def test_manage_create_user_with_password_stdin(clean_db):
    result = _manage("create-user", "Pat@Example.com", "--name", "Pat Smith", "--password-stdin",
                     stdin=PASSWORD + "\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Created the login pat@example.com."
    assert PASSWORD not in result.stdout + result.stderr
    row = users.get_user("pat@example.com")
    assert row["name"] == "Pat Smith" and row["active"] is True
    assert users.check_login("pat@example.com", PASSWORD)[1] == "ok"

    # Windows line ending on the piped line, and no --name.
    assert _manage("create-user", "sam", "--password-stdin", stdin=PASSWORD + "\r\n").returncode == 0
    assert users.get_user("sam")["name"] == "" and users.check_login("sam", PASSWORD)[1] == "ok"
    # Not plain ASCII: the bytes are read as UTF-8, the same as the login page sends them.
    result = _manage("create-user", "zoe", "--password-stdin", stdin="pässwört-ünïcödé\n".encode("utf-8"), text=False)
    assert result.returncode == 0 and users.check_login("zoe", "pässwört-ünïcödé")[1] == "ok"


@needs_db
def test_manage_create_user_failures_are_one_clean_line(clean_db):
    assert _manage("create-user", "pat", "--password-stdin", stdin=PASSWORD + "\n").returncode == 0
    assert _failed(_manage("create-user", "PAT", "--password-stdin", stdin=PASSWORD + "\n"), "the username pat is taken")
    assert _failed(_manage("create-user", "sam", "--password-stdin", stdin="short\n"), "too weak")
    assert _failed(_manage("create-user", "samantha", "--password-stdin", stdin="Samantha\n"), "too weak")
    assert _failed(_manage("create-user", "sam", "--password-stdin", stdin="x" * 201 + "\n"), "too long")
    assert _failed(_manage("create-user", "sam", "--password-stdin", stdin=""), "no password on standard input")
    assert _failed(_manage("create-user", "a b", "--password-stdin", stdin=PASSWORD + "\n"), "A username is 3 to 40")
    assert _failed(_manage("create-user", "ab", "--generate"), "A username is 3 to 40")
    # No terminal to ask on, and nothing given: say what to do instead of hanging.
    assert _failed(_manage("create-user", "sam"), "--password-stdin or --generate")
    assert _failed(_manage("create-user"), "give a username: create-user USERNAME")
    assert _failed(_manage("create-user", "--generate"), "give a username")
    assert [u["username"] for u in users.list_users()] == ["pat"]
    # The two ways of giving a password can't be combined (argparse's own usage error).
    result = _manage("create-user", "sam", "--generate", "--password-stdin", stdin=PASSWORD + "\n")
    assert result.returncode == 2 and "not allowed with" in result.stderr


@needs_db
def test_manage_generate_prints_the_password_once(clean_db):
    result = _manage("create-user", "pat", "--name", "Pat Smith", "--generate")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "Created the login pat." and lines[1].startswith("Password: ")
    assert result.stdout.count("Password: ") == 1
    password = lines[1].split("Password: ", 1)[1]
    assert len(password) >= 20 and users.check_login("pat", password)[1] == "ok"

    result = _manage("set-password", "pat", "--generate")
    assert result.returncode == 0
    second = re.search(r"^Password: (\S+)$", result.stdout, re.M).group(1)
    assert second != password
    assert users.check_login("pat", password)[1] == "wrong" and users.check_login("pat", second)[1] == "ok"


@needs_db
def test_manage_set_password_clears_a_lockout_and_logs_out(logged_in, client):
    _sql("UPDATE repair.app_user SET failed_logins = 3, locked_until = now() + interval '10 minutes'")
    assert users.check_login("pat", PASSWORD)[1] == "locked"
    result = _manage("set-password", "PAT", "--password-stdin", stdin="a brand new password\n")
    assert result.returncode == 0 and "Set a new password for pat" in result.stdout
    assert _sql("SELECT failed_logins, locked_until FROM repair.app_user")[0] == (0, None)
    assert users.check_login("pat", "a brand new password")[1] == "ok"
    assert _to_login(client.get("/queue"), "/queue")  # the old password's session is over

    assert _failed(_manage("set-password", "nobody", "--password-stdin", stdin=PASSWORD + "\n"),
                   "there is no login named nobody")
    assert _failed(_manage("set-password", "pat", "--password-stdin", stdin="short\n"), "too weak")
    assert _failed(_manage("set-password", "pat"), "--password-stdin or --generate")
    assert users.check_login("pat", "a brand new password")[1] == "ok"


@needs_db
def test_manage_list_deactivate_activate_and_count(logged_in, client):
    assert _manage("user-count").stdout == "1\n"
    users.create_user("sam@example.com", "Sam Lee", PASSWORD)
    result = _manage("user-count")
    assert result.returncode == 0 and result.stdout.strip() == "2" and result.stderr == ""

    result = _manage("deactivate-user", "Sam@Example.com")
    assert result.returncode == 0 and "Switched off the login sam@example.com" in result.stdout
    assert users.get_user("sam@example.com")["active"] is False
    assert _manage("user-count").stdout.strip() == "1"  # only logins that are switched ON are counted
    result = _manage("user-count", "--all")  # every login, on or off: a bare number, as deploy.sh reads it
    assert result.returncode == 0 and result.stdout == "2\n" and result.stderr == ""

    result = _manage("list-users")
    assert result.returncode == 0
    lines = [line.split() for line in result.stdout.strip().splitlines()]
    assert lines[0] == ["USERNAME", "NAME", "ACTIVE", "LAST", "LOGIN"]
    assert lines[1][:4] == ["pat", "Pat", "Smith", "yes"] and lines[1][-1] == "UTC"  # logged in by the fixture
    assert lines[2] == ["sam@example.com", "Sam", "Lee", "no", "never"]

    result = _manage("activate-user", "sam@example.com")
    assert result.returncode == 0 and "Switched on the login sam@example.com" in result.stdout
    assert users.get_user("sam@example.com")["active"] is True

    # Switching pat off ends pat's session in the web app.
    assert client.get("/queue").status_code == 200
    assert _manage("deactivate-user", "pat").returncode == 0
    assert _to_login(client.get("/queue"), "/queue")

    assert _failed(_manage("deactivate-user", "nobody"), "there is no login named nobody")
    assert _failed(_manage("activate-user", "nobody"), "there is no login named nobody")


@needs_db
def test_manage_with_no_users_and_bad_databases(clean_db):
    assert _manage("user-count").stdout == "0\n" and _manage("user-count", "--all").stdout == "0\n"
    result = _manage("list-users")
    assert result.returncode == 0 and result.stdout == "No logins yet. Add one with the create-user command.\n"

    assert _failed(_manage("user-count", dsn=""), "DATABASE_URL is not set")
    dead = "postgresql://postgres:not-a-real-password@127.0.0.1:1/nothing?connect_timeout=3"
    result = _manage("user-count", dsn=dead)
    assert _failed(result, "cannot reach the database") and "not-a-real-password" not in result.stderr

    _sql("ALTER TABLE repair.app_user RENAME TO app_user_hidden")  # as if migration 011 had not run
    try:
        for args in (("user-count",), ("list-users",), ("create-user", "pat", "--generate"),
                     ("set-password", "pat", "--generate"), ("deactivate-user", "pat")):
            assert _failed(_manage(*args), "run the migrations first"), args
    finally:
        _sql("ALTER TABLE repair.app_user_hidden RENAME TO app_user")

    # The table is there but migration 012 has not run: the same one clean line, not a database error.
    users.create_user("pat", "Pat Smith", PASSWORD)
    _sql("ALTER TABLE repair.app_user RENAME COLUMN session_epoch TO session_epoch_hidden")
    try:
        assert _failed(_manage("deactivate-user", "pat"), "run the migrations first")
    finally:
        _sql("ALTER TABLE repair.app_user RENAME COLUMN session_epoch_hidden TO session_epoch")
    assert users.get_user("pat")["active"] is True

    # A usage mistake is argparse's own: the usage and an error line, exit 2 (not the tool's exit 1).
    result = _manage()
    assert result.returncode == 2 and "usage:" in result.stderr
    result = _manage("set-password")
    assert result.returncode == 2 and result.stderr.startswith("usage:") and "USERNAME" in result.stderr
    assert len(result.stderr.strip().splitlines()) >= 2 and result.stdout == ""
    result = _manage("--help")
    assert result.returncode == 0 and "create-user" in result.stdout and "user-count" in result.stdout
    result = _manage("user-count", "--help")
    assert result.returncode == 0 and "--all" in result.stdout


@needs_db
def test_manage_legacy_database_setting(clean_db):
    env = {**os.environ, "DATABASE_URL": "", "RTM_DATABASE_URL": TEST_DSN}
    result = subprocess.run([sys.executable, os.path.join(ROOT, "manage.py"), "user-count"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=ROOT, env=env, timeout=60)
    assert result.returncode == 0 and result.stdout == "0\n"


@needs_db
def test_manage_asks_at_a_terminal(clean_db, monkeypatch, capsys):
    """With a terminal and no flags it asks for the username, the full name and the password twice."""
    answers = iter(["  Pat  ", "Pat Smith"])
    asked = []
    hidden = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(manage, "_has_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or next(answers))
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt="": asked.append(prompt) or next(hidden))
    assert manage.main(["create-user"]) == 0
    assert asked == ["Username: ", "Full name: ", "Password: ", "Password again: "]
    assert users.get_user("pat")["name"] == "Pat Smith" and users.check_login("pat", PASSWORD)[1] == "ok"
    assert "Created the login pat." in capsys.readouterr().out
    assert db.available()  # run inside the app's process, it leaves the app's pool open

    # What was given on the command line is not asked for again; a mistyped repeat changes nothing.
    asked.clear()
    hidden = iter([PASSWORD, PASSWORD + "x"])
    assert manage.main(["create-user", "sam", "--name", "Sam"]) == 1
    assert asked == ["Password: ", "Password again: "]
    assert "the two passwords are not the same" in capsys.readouterr().err and users.get_user("sam") is None
    # A weak password is refused before it is asked for twice.
    asked.clear()
    hidden = iter(["short"])
    assert manage.main(["set-password", "pat"]) == 1
    assert asked == ["Password: "] and "too weak" in capsys.readouterr().err
    # Ctrl-C at a prompt: one line, exit 1, nothing changed.
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt="": (_ for _ in ()).throw(KeyboardInterrupt()))
    assert manage.main(["set-password", "pat"]) == 1
    assert "cancelled" in capsys.readouterr().err and users.check_login("pat", PASSWORD)[1] == "ok"


@needs_db
def test_manage_user_count_all_also_counts_logins_that_are_switched_off(clean_db, capsys):
    """deploy.sh tells "no login was ever made" from "every login is switched off" with these two numbers."""
    def count(*flags):
        assert manage.main(["user-count", *flags]) == 0
        printed = capsys.readouterr()
        assert printed.err == ""
        return printed.out

    assert count() == "0\n" and count("--all") == "0\n"
    pat = users.create_user("pat", "Pat Smith", PASSWORD)
    sam = users.create_user("sam", "", PASSWORD)
    assert count() == "2\n" and count("--all") == "2\n"
    users.set_active(pat, False)
    assert count() == "1\n" and count("--all") == "2\n"
    users.set_active(sam, False)
    assert count() == "0\n" and count("--all") == "2\n"  # nobody can log in, yet there are logins


def test_manage_messages_name_a_command_without_a_command_line():
    """On the server the tool is started through deploy.sh, so "python manage.py ..." in a hint would not work."""
    source = open(os.path.join(ROOT, "manage.py"), encoding="utf-8").read()
    tree = ast.parse(source)
    usage = ast.get_docstring(tree, clean=False)  # the file's own header shows the ways to start it
    assert "python manage.py user-count [--all]" in usage
    assert "exits 1" in usage and "exits 2" in usage
    said = [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != usage]
    assert said and not [text for text in said if "python m" in text or "manage.py " in text]


def test_manage_does_not_import_the_web_app():
    """It must work before Zendesk is set up: importing app.py would need those settings."""
    code = "import sys, manage; sys.exit(1 if {'app', 'flask', 'portal_views', 'auth'} & set(sys.modules) else 0)"
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------- proxy, cookie and pool settings


def _probe_app(environ):
    fresh = Flask("probe")
    fresh.secret_key = "test"
    applied = app_module.apply_web_settings(fresh, environ)

    @fresh.route("/who")
    def who():
        session["seen"] = True
        return f"{request.remote_addr} {request.scheme} {request.host} {url_for('who', _external=True)}"

    return fresh, applied


FORWARDED = {"X-Forwarded-For": "6.6.6.6, 203.0.113.9", "X-Forwarded-Proto": "https",
             "X-Forwarded-Host": "tech.example.com"}


def test_web_settings_without_a_proxy():
    fresh, applied = _probe_app({})
    assert applied is False and not isinstance(fresh.wsgi_app, ProxyFix)
    assert fresh.config["SESSION_COOKIE_HTTPONLY"] is True
    assert fresh.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert not fresh.config["SESSION_COOKIE_SECURE"]
    assert fresh.config["PERMANENT_SESSION_LIFETIME"] == timedelta(hours=720)
    assert fresh.config["SESSION_REFRESH_EACH_REQUEST"] is False
    resp = fresh.test_client().get("/who", headers=FORWARDED)
    # Not behind a proxy: the forwarded headers are someone's claim, and are ignored.
    assert resp.get_data(as_text=True) == "127.0.0.1 http localhost http://localhost/who"
    cookie = resp.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" not in cookie
    for off in ("", "0", "false", "no", "off"):
        assert _probe_app({"BEHIND_PROXY": off})[1] is False


def test_web_settings_behind_the_proxy():
    for on in ("1", "true", "YES", " on "):
        assert _probe_app({"BEHIND_PROXY": on})[1] is True
    fresh, applied = _probe_app({"BEHIND_PROXY": "1"})
    proxy = fresh.wsgi_app
    assert isinstance(proxy, ProxyFix)
    assert (proxy.x_for, proxy.x_proto, proxy.x_host, proxy.x_port, proxy.x_prefix) == (1, 1, 1, 0, 0)
    assert fresh.config["SESSION_COOKIE_SECURE"] is True
    assert fresh.config["PREFERRED_URL_SCHEME"] == "https"
    resp = fresh.test_client().get("/who", headers=FORWARDED)
    # Exactly one proxy is trusted: the last address in the list is the one Caddy saw.
    assert resp.get_data(as_text=True) == "203.0.113.9 https tech.example.com https://tech.example.com/who"
    cookie = resp.headers["Set-Cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_cookie_lasts_as_long_as_the_longest_sign_in():
    def lifetime(**environ):
        return _probe_app(environ)[0].config["PERMANENT_SESSION_LIFETIME"]

    assert lifetime(LOGIN_SESSION_HOURS="48") == timedelta(hours=48)
    assert lifetime(LOGIN_SESSION_HOURS="1") == timedelta(hours=12)  # the tech sign-in still needs its 12
    assert lifetime(LOGIN_SESSION_HOURS="1", TECH_SESSION_HOURS="2", ADMIN_SESSION_HOURS="30") == timedelta(hours=30)
    for junk in ("soon", "", "0", "-3", "nan"):
        assert lifetime(LOGIN_SESSION_HOURS=junk) == timedelta(hours=720), junk


def test_the_real_app_has_the_cookie_settings():
    assert flask_app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert flask_app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert flask_app.config["SESSION_REFRESH_EACH_REQUEST"] is False
    assert flask_app.config["PERMANENT_SESSION_LIFETIME"] >= timedelta(hours=12)
    assert not isinstance(flask_app.wsgi_app, ProxyFix)  # BEHIND_PROXY is off in the tests
    hooks = [hook.__name__ for hook in flask_app.before_request_funcs[None]]
    assert hooks == ["_public_only", "guard_request", "_cap_login_body", "require_login", "check_csrf"]
    assert {"site.login", "site.logout", "healthz", "static"} <= set(flask_app.view_functions)
    assert auth.LOGIN_EXEMPT <= set(flask_app.view_functions)
    assert login_views.site_bp.name == "site"


def test_the_real_app_reads_its_settings_from_the_environment():
    """A fresh process, as in production: BEHIND_PROXY=1 and LOGIN_REQUIRED=1, and here no database."""
    code = "\n".join((
        "from werkzeug.middleware.proxy_fix import ProxyFix",
        "from app import app",
        "assert isinstance(app.wsgi_app, ProxyFix), 'no ProxyFix'",
        "assert app.config['SESSION_COOKIE_SECURE'] is True and app.config['PREFERRED_URL_SCHEME'] == 'https'",
        "assert app.config['PERMANENT_SESSION_LIFETIME'].total_seconds() == 100 * 3600",
        "client = app.test_client()",
        "proxied = {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'tech.example.com'}",
        "assert client.get('/healthz', headers=proxied).status_code == 200",
        "for path in ('/', '/queue', '/admin/', '/login', '/nope'):",
        "    assert client.get(path, headers=proxied).status_code == 503, path  # fails closed",
        # Log lines carry a time; the app's own INFO lines are let through, libraries are not.
        "import logging",
        "root = logging.getLogger()",
        "assert root.level == logging.WARNING, root.level",
        "assert len(root.handlers) == 1 and root.handlers[0].formatter._fmt.startswith('%(asctime)s %(levelname)s')",
        "for name in ('auth', 'login_views', 'intake'):",
        "    assert logging.getLogger(name).isEnabledFor(logging.INFO), name",
        "for name in ('werkzeug', 'httpx', 'openai', 'psycopg', 'psycopg.pool', 'urllib3', 'portal_views', 'app'):",
        "    assert not logging.getLogger(name).isEnabledFor(logging.INFO), name",
    ))
    env = {**os.environ, "BEHIND_PROXY": "1", "LOGIN_REQUIRED": "1", "LOGIN_SESSION_HOURS": "100",
           "DATABASE_URL": "", "RTM_DATABASE_URL": "", "FLASK_SECRET_KEY": "made-up-test-key"}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stderr


@needs_db
def test_logins_reach_the_log_with_a_time_in_a_fresh_process(user):
    """As under gunicorn, where nothing else sets up logging: a good login and a wrong one, each with a time."""
    code = "\n".join((
        "from app import app",
        "app.config['CSRF_CHECK'] = False",
        "client = app.test_client()",
        "assert client.post('/login', data={'username': 'pat', 'password': 'not the password'}).status_code == 200",
        f"assert client.post('/login', data={{'username': 'pat', 'password': {PASSWORD!r}}}).status_code == 302",
    ))
    env = {**os.environ, "LOGIN_REQUIRED": "1", "DATABASE_URL": TEST_DSN, "RTM_DATABASE_URL": "",
           "FLASK_SECRET_KEY": "made-up-test-key"}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 0, result.stderr
    stamp = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} "
    assert re.search(stamp + r"WARNING auth Login failed \(wrong\) for pat from 127\.0\.0\.1$", result.stderr, re.M)
    assert re.search(stamp + r"INFO auth Login: pat logged in from 127\.0\.0\.1$", result.stderr, re.M)
    assert PASSWORD not in result.stderr and "not the password" not in result.stderr
    info = [line for line in result.stderr.splitlines() if " INFO " in line]
    assert len(info) == 1, result.stderr  # no other module, and no library, was switched to INFO


def test_deploy_sh_is_committed_with_its_executable_bit():
    """README runs it as ./deploy.sh. A Windows checkout does not keep the bit, so it is checked in git itself."""
    try:
        listed = subprocess.run(["git", "ls-files", "-s", "deploy.sh"], cwd=ROOT, capture_output=True, text=True,
                                timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("git is not available")
    if listed.returncode != 0:
        pytest.skip("this folder is not a git checkout")
    if not listed.stdout.strip():
        pytest.skip("deploy.sh is not tracked by git yet")
    assert listed.stdout.startswith("100755 "), (
        "deploy.sh is committed without its executable bit. Fix it with: git update-index --chmod=+x deploy.sh"
    )


@needs_db
def test_migrations_wait_for_another_copy(migrated):
    """Two containers starting at once: the second waits for the first, then finds nothing left to do."""
    from migrations import migrate

    env = {**os.environ, "DATABASE_URL": TEST_DSN, "RTM_DATABASE_URL": "", "PYTHONUNBUFFERED": "1"}
    with psycopg.connect(TEST_DSN, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.MIGRATION_LOCK_ID,))  # "another copy" is running
        proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "migrations", "migrate.py")], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            first = proc.stdout.readline()  # no timing guess: the first thing it says must be that it is waiting
            assert "waiting for it to finish" in first, first
            assert proc.poll() is None      # and it has applied or skipped nothing yet
            holder.execute("SELECT pg_advisory_unlock(%s)", (migrate.MIGRATION_LOCK_ID,))
            out, err = proc.communicate(timeout=60)
        finally:
            proc.kill()
            proc.wait(30)
    assert proc.returncode == 0, err
    assert "migrations up to date" in out and "apply " not in out  # the first copy had applied everything


@needs_db
def test_pool_replaces_connections_the_database_closed(migrated):
    """After the database restarts, the next query gets a working connection, not a dead one from the pool."""
    def pids():
        with db._conn() as one, db._conn() as two:  # both of the test pool's connections
            return {conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"] for conn in (one, two)}

    before = pids()
    assert len(before) == 2
    ended = _sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = ANY(%s)", (list(before),))
    assert [row[0] for row in ended] == [True, True]
    deadline = time.time() + 30
    while _sql("SELECT 1 FROM pg_stat_activity WHERE pid = ANY(%s)", (list(before),)):  # wait until they are gone
        assert time.time() < deadline
        time.sleep(0.02)
    after = pids()  # without the check this raises OperationalError: the connection is closed
    assert len(after) == 2 and not after & before
    assert users.count_all() >= 0  # and the app's own queries work


def test_db_pool_max_setting(monkeypatch):
    monkeypatch.delenv("DB_POOL_MAX", raising=False)
    assert db.pool_max() == 8
    # 1 is read as 2: the app holds two connections at once in places (db.POOL_MAX_FLOOR).
    for raw, size in (("3", 3), ("2", 2), ("1", 2), ("20", 20), ("", 8), ("lots", 8), ("4.0", 8), ("0", 8),
                      ("-2", 8)):
        monkeypatch.setenv("DB_POOL_MAX", raw)
        assert db.pool_max() == size, raw
    assert db.POOL_MAX_FLOOR == 2

    made = []

    class FakePool:
        def __init__(self, dsn, **kwargs):
            made.append((dsn, kwargs["min_size"], kwargs["max_size"]))
            # Every connection is tested as it is handed out (see test_pool_replaces_...).
            assert kwargs["check"] is FakePool.check_connection

        @staticmethod
        def check_connection(conn):
            pass

        def close(self):
            pass

    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "ConnectionPool", FakePool)
    monkeypatch.setenv("DB_POOL_MAX", "3")
    db.init_pool("postgresql://example/one")
    db.init_pool("postgresql://example/again")  # a second call keeps the first pool
    assert made == [("postgresql://example/one", 1, 3)]
    monkeypatch.setattr(db, "_pool", None)
    db.init_pool("postgresql://example/two", max_size=1)  # what manage.py asks for
    assert made[-1] == ("postgresql://example/two", 1, 1)


# ---------------------------------------------------------------- the deploy files


def _file(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
        return handle.read()


def test_the_deploy_files_agree_with_each_other():
    """Numbers and names that are written in more than one file: deploy.sh, the stack file, the app, the notes.

    deploy.sh adds up the database connections from its own copy of the pool
    defaults, and finds the stack's containers by its own copy of their names.
    If one file changes and the other does not, "this stack uses up to N" and
    "All good." stop being true, and no other test would notice.
    """
    deploy, stack = _file("deploy.sh"), _file("docker-compose.prod.yml")
    entrypoint, example = _file("entrypoint.sh"), _file(".env.example")

    # The pool sizes: the stack file's defaults are the ones deploy.sh counts with.
    pools = {}
    for key in ("STAFF_DB_POOL_MAX", "INTAKE_DB_POOL_MAX", "CHECKER_DB_POOL_MAX"):
        in_stack = re.findall(r"DB_POOL_MAX: \$\{%s:-(\d+)\}" % key, stack)
        in_deploy = re.findall(r"pool_size %s (\d+)\)" % key, deploy)
        assert len(in_stack) == 1 and in_stack == in_deploy, key
        assert re.search(r"^#%s=%s$" % (key, in_stack[0]), example, re.M), key
        pools[key] = int(in_stack[0])
    assert min(pools.values()) >= db.POOL_MAX_FLOOR  # the app would count a smaller one as 2
    # deploy.sh counts a 1 as the app's floor, and junk as the app's default.
    assert "-lt %d ]; then printf '%d'" % (db.POOL_MAX_FLOOR, db.POOL_MAX_FLOOR) in deploy
    assert "printf '%d'\n        return" % db.POOL_MAX_DEFAULT in deploy
    # One connection more than the threads of a worker (see the stack file's header).
    workers, threads = (int(re.search(r'\$\{GUNICORN_%s:-(\d+)\}' % name, entrypoint).group(1))
                        for name in ("WORKERS", "THREADS"))
    assert pools["STAFF_DB_POOL_MAX"] > threads
    assert 'number_or "$(env_get GUNICORN_WORKERS)" %d)' % workers in deploy
    # The sum that the stack file, .env.example and the README give.
    apps = workers * (pools["STAFF_DB_POOL_MAX"] + pools["INTAKE_DB_POOL_MAX"]) + pools["CHECKER_DB_POOL_MAX"]
    assert "+ 2 for deploy.sh and manage.py = %d of 22" % (apps + 2) in stack
    assert "= %d connections, plus 2 for deploy.sh" % apps in example
    assert "it uses up to %d (" % (apps + 2) in " ".join(_file("README.md").split())

    # The names: the project, the stack file and the four containers.
    project = re.search(r"^name: (\S+)$", stack, re.M).group(1)
    assert re.search(r'^PROJECT="%s" ' % re.escape(project), deploy, re.M)
    assert re.search(r'^PROD_PROJECT="%s"$' % re.escape(project), _file("run_demo.sh"), re.M)
    services = re.findall(r"^  ([a-z][a-z-]*):$", stack.split("\nservices:\n")[1].split("\nvolumes:\n")[0], re.M)
    assert sorted(services) == sorted(re.search(r'^SERVICES="([^"]+)"$', deploy, re.M).group(1).split())
    stack_file = re.search(r'^STACK_FILE="([^"]+)"$', deploy, re.M).group(1)
    assert os.path.isfile(os.path.join(ROOT, stack_file))
    assert "#COMPOSE_FILE=%s\n" % stack_file in example
    # Only Caddy publishes a port: a Docker-published port is open past the firewall.
    caddy = re.search(r"\n  caddy:\n(?:    #.*\n)*    image: (caddy:\S+)\n    ports:\n", stack)
    assert stack.count("\n    ports:\n") == 1 and caddy
    # Caddy follows the newest 2.x: it only patches its newest line, and it faces the internet.
    # The notes name the same tag.
    assert caddy.group(1) == "caddy:2"
    assert "(image: caddy:2)" in deploy and "`image: caddy:2`" in _file("README.md")

    # What deploy.sh must have before it starts anything is in the list of settings it copies.
    required = re.search(r'^REQUIRED_KEYS="([^"]+)"', deploy, re.M).group(1).split()
    assert required == ["DATABASE_URL", "ZENDESK_SUBDOMAIN", "ZENDESK_EMAIL", "ZENDESK_API_TOKEN"]
    for key in required + ["TECH_DOMAIN", "REPAIRS_DOMAIN", "ADMIN_PASSWORD", "FLASK_SECRET_KEY",
                           "PORTAL_BASE_URL", "REPAIR_INTAKE_BASE_URL", "REPAIR_INTAKE_ENABLED"]:
        assert re.search(r"^%s=$" % key, example, re.M), key  # there, and empty: deploy.sh fills it in

    # The command-line calls deploy.sh and the container make are ones manage.py has.
    commands = set(manage._parser()._subparsers._group_actions[0].choices)
    called = set(re.findall(r"manage\.py ([a-z][a-z-]+)", deploy + entrypoint))
    assert {"user-count", "create-user", "list-users", "activate-user"} <= called <= commands, called - commands
    assert manage._parser().parse_args(["user-count", "--all"]).all is True


def test_the_shell_scripts_never_pipe_a_command_into_grep_q():
    """With "set -o pipefail", "COMMAND | grep -q" can say "no match" when the match is there.

    grep -q stops reading at the first match. A program that is still writing then fails with
    a broken pipe, and pipefail reports that failure. deploy.sh once read a firewall that was
    on as off this way (with a ufw stand-in that writes line by line) and gave it the defaults
    of a new one. The scripts read the answer first and search it with grep ... <<<"$TEXT".
    """
    pipe_into_grep_q = re.compile(r"(?<!\|)\|(?!\|)\s*grep\s+(-\S+\s+)*-[A-Za-z]*q")
    for name in ("deploy.sh", "run_demo.sh"):
        script = _file(name)
        assert re.search(r"^set -euo pipefail$", script, re.M), name
        found = [line.strip() for line in script.splitlines()
                 if pipe_into_grep_q.search(line) and not line.lstrip().startswith("#")]
        assert not found, (name, found)


def _deploy_python(name):
    """The Python that deploy.sh keeps in NAME='...' and runs inside the app's image."""
    found = re.search(r"^%s='\n(.*?)\n'$" % name, _file("deploy.sh"), re.M | re.S)
    assert found, name
    # The shell string is in single quotes: one inside would end it early, and
    # the code that runs would not be the code written here.
    assert "'" not in found.group(1), name
    return found.group(1)


class _FakeAnswer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_the_zendesk_check_in_deploy_sh_asks_the_way_the_app_does(monkeypatch, capsys):
    """deploy.sh's Zendesk check uses the app's own ZendeskClient: its address, its sign-in, one GET."""
    import requests

    for name in ("PROBE_PY", "DB_CHECK_PY", "ZENDESK_CHECK_PY"):
        compile(_deploy_python(name), name, "exec")
    check = compile(_deploy_python("ZENDESK_CHECK_PY"), "ZENDESK_CHECK_PY", "exec")
    monkeypatch.setenv("ZENDESK_SUBDOMAIN", "examplesmoke")
    monkeypatch.setenv("ZENDESK_EMAIL", "agent@example.com")
    monkeypatch.setenv("ZENDESK_API_TOKEN", "made-up-token")
    asked = []

    def run(answer):
        def get(session, url, **kwargs):
            asked.append((url, session.auth, kwargs))
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(requests.Session, "get", get)
        try:
            exec(check, {"__name__": "__main__"})
        except SystemExit as stop:
            assert stop.code in (0, None)
        return capsys.readouterr().out.strip().splitlines()[-1]

    assert run(_FakeAnswer(200, {"user": {"id": 7, "role": "admin"}})) == "ok admin"
    assert asked[-1] == ("https://examplesmoke.zendesk.com/api/v2/users/me.json",
                         ("agent@example.com/token", "made-up-token"), {"timeout": 10, "allow_redirects": False})
    assert run(_FakeAnswer(200, {"user": {"id": None, "role": "end-user"}})) == "refused"  # anonymous
    assert run(_FakeAnswer(401, {})) == "refused"
    assert run(_FakeAnswer(503, {})) == "unsure examplesmoke.zendesk.com answered 503"
    assert run(_FakeAnswer(200, ValueError("not JSON"))).startswith("unsure examplesmoke.zendesk.com sent an answer")
    assert run(requests.ConnectionError("no route")) == "unsure no answer from examplesmoke.zendesk.com (ConnectionError)"
    monkeypatch.delenv("ZENDESK_API_TOKEN")
    assert run(_FakeAnswer(200, {})) == "unsure ZENDESK_API_TOKEN is not set"


@needs_db
def test_the_database_check_in_deploy_sh(migrated):
    """deploy.sh's database check prints how many connections the database allows, and never the password."""
    code = _deploy_python("DB_CHECK_PY")
    env = {**os.environ, "DATABASE_URL": TEST_DSN, "RTM_DATABASE_URL": ""}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"\d+\n", result.stdout) and int(result.stdout) > 0, result.stdout
    # A connection string that can't be read: one line that says why, without the password in it.
    env["DATABASE_URL"] = "host=127.0.0.1 password=made-up-secret-42 user"
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 1 and not result.stdout
    assert "cannot be read" in result.stderr and "made-up-secret-42" not in result.stderr

