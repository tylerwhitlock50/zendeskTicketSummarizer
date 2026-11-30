"""Flask app: look up a Zendesk ticket and render a printable one-page summary sheet."""

import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import barcodes
from summarizer import build_transcript, summarize_ticket
from repair_db import REPORT_TZ
from zendesk_client import ZendeskClient, ZendeskError, resolve_custom_fields

load_dotenv()

# Log lines go to standard error with a time, a level and where they came from.
# Without this, Python prints only warnings and worse, bare, and a successful
# login (an INFO line) never reached the log. The root logger stays at WARNING
# so libraries keep quiet; only the app's own modules that log at INFO are let
# through (intake_views logs under "intake"). None of their INFO lines carries
# a password or a customer's link key: they name the login and the address it
# came from, or RI-<id> for an intake form. basicConfig does nothing if
# whatever started the app has already set logging up.
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s")
for _name in ("auth", "login_views", "intake", "intake_views"):
    logging.getLogger(_name).setLevel(logging.INFO)

REQUIRED_ENV_VARS = ["ZENDESK_SUBDOMAIN", "ZENDESK_EMAIL", "ZENDESK_API_TOKEN", "OPENAI_API_KEY"]

app = Flask(__name__)
_client = None

# Scan portal (queue, stage screens, settings, report). The ticket-print routes
# must keep working even if the portal database is not configured.
import auth
import db
from admin_views import admin_bp
from portal_views import portal_bp
from report_views import report_bp
from atf_views import atf_bp
import intake_views
from intake_views import intake_bp
from login_views import site_bp


def apply_web_settings(flask_app, environ=None):
    """Session-cookie and reverse-proxy settings, read from the environment.

    Always: the session cookie is HttpOnly and SameSite=Lax (a phone scanning
    the QR code is a top-level GET, which Lax allows), and it is kept as long
    as the longest sign-in it carries. Each sign-in inside it (site login,
    tech PIN, Settings password) still runs out on its own clock in auth.py.

    BEHIND_PROXY=1: exactly one reverse proxy (Caddy) is in front. Take the
    visitor's address, the https scheme and the host name from its
    X-Forwarded-* headers, send the session cookie over HTTPS only, and build
    https links. Never set it unless the app can only be reached through that
    proxy: anyone who can reach the app directly could then forge those headers.

    Returns True when the proxy settings were applied.
    """
    environ = os.environ if environ is None else environ
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = True
    flask_app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    hours = []
    for name, default in (("LOGIN_SESSION_HOURS", 720), ("TECH_SESSION_HOURS", 12), ("ADMIN_SESSION_HOURS", 8)):
        try:
            value = float(environ.get(name) or default)
        except ValueError:
            value = default
        hours.append(min(value, 87600) if value > 0 else default)
    flask_app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=max(hours))
    # Only write the cookie when something in it changed. Re-sending it on every
    # response would let a slow request that started before "Log out" put the
    # old login back when it finished.
    flask_app.config["SESSION_REFRESH_EACH_REQUEST"] = False

    behind_proxy = (environ.get("BEHIND_PROXY") or "").strip().lower() in auth.TRUE_WORDS
    if behind_proxy:
        flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
        flask_app.config["SESSION_COOKIE_SECURE"] = True
        flask_app.config["PREFERRED_URL_SCHEME"] = "https"
    return behind_proxy


apply_web_settings(app)
app.config["MAX_CONTENT_LENGTH"] = 120 * 1024 * 1024  # several phone photos per post
app.register_blueprint(portal_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(report_bp)
app.register_blueprint(atf_bp)
app.register_blueprint(intake_bp)
app.register_blueprint(site_bp)


def _public_only():
    """PORTAL_PUBLIC_ONLY=1: this copy faces the internet (e.g. repairs.example.com)
    and serves the customer intake form and nothing else. The staff portal runs
    as a second copy, without the setting, on the same database."""
    if not auth.public_only():
        return None
    path = request.path
    if path.startswith(intake_views.PUBLIC_PREFIX) or path.startswith("/static/") or path == "/healthz":
        return None
    return "Not found", 404, {"Content-Type": "text/plain; charset=utf-8"}


# The most a request to /login or /logout may carry. The form is a username, a
# password, a token and the address to go back to (up to about 12 KB once
# encoded), so 64 KB is generous.
LOGIN_BODY_MAX_BYTES = 64 * 1024


def _cap_login_body():
    """Turn away an oversized request to /login or /logout before anything reads it.

    These two are the only staff addresses that read a body from someone who
    is not logged in (the gate answers every other one first). A plain form
    body is read into memory whole and can cost about 45 MB of memory for each
    MB sent, so without this a stranger could run the server out of memory
    with one post. Any method counts: a HEAD with a body is read like a POST.

    A chunked request declares no length, so its size can't be checked before
    it is read: refuse it. (No length and not chunked means an empty body.)
    The answer is a short plain line, not the app's 413 page, which is about
    photo uploads.
    """
    if request.endpoint not in ("site.login", "site.logout"):
        return None
    length = request.content_length
    if (length is None and request.headers.get("Transfer-Encoding")) or (length or 0) > LOGIN_BODY_MAX_BYTES:
        return "That is too much to send to the login page.\n", 413, {"Content-Type": "text/plain; charset=utf-8"}
    return None


app.before_request(_public_only)
# Before check_csrf, which parses the whole upload: the customer form's guard
# turns away floods, oversized posts and dead links first.
app.before_request(intake_views.guard_request)
# Before the login page or check_csrf can read the body of a login post.
app.before_request(_cap_login_body)
# The staff app needs a login (LOGIN_REQUIRED). After the hooks above, so
# the customer form never meets it, and before check_csrf, so a post from
# someone who is not logged in goes to the login page, not to a "form expired".
app.before_request(auth.require_login)
app.before_request(auth.check_csrf)


def _log_exception(exc_info):
    """Log an unhandled error without the customer's private link key.

    Flask's own version logs the address that was asked for. For the customer
    form that address ends in the key that opens the form, and the key must
    never reach a log. Everything under the public form's address is logged as
    "/repair/intake/[link]"; every other address is logged as before.
    """
    path = request.path
    if path.startswith(intake_views.PUBLIC_PREFIX):
        path = intake_views.PUBLIC_PREFIX + "[link]"
    app.logger.error("Exception on %s [%s]", path, request.method, exc_info=exc_info)


app.log_exception = _log_exception


def _reports_waiting():
    """How many final repair reports are ready to review (nav badge); 0 if unknown."""
    if not db.available():
        return 0
    try:
        import repair_db

        return repair_db.final_reports_ready_count()
    except Exception:  # never break a page over the badge
        return 0


@app.context_processor
def _portal_context():
    return {
        "csrf_field": auth.csrf_field,
        "current_tech": auth.current_tech,
        "site_user": auth.site_user,
        "admin_locked": bool(auth.admin_password()),
        "reports_waiting": _reports_waiting,
    }

_dsn = os.environ.get("DATABASE_URL", "") or os.environ.get("RTM_DATABASE_URL", "")
if _dsn:
    db.init_pool(_dsn)
else:
    logging.getLogger(__name__).warning(
        "DATABASE_URL is not set; the repair portal will be unavailable."
    )

# Session signing key (sign-ins, CSRF, flash). Never a guessable default:
# FLASK_SECRET_KEY if set, else a random key kept in the database so every
# gunicorn worker shares it, else a per-process random key (one-pager only).
app.secret_key = (
    os.environ.get("FLASK_SECRET_KEY")
    or (db.shared_secret() if db.available() else None)
    or secrets.token_urlsafe(48)
)


def missing_config():
    return [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]


def get_client():
    global _client
    if _client is None:
        _client = ZendeskClient(
            subdomain=os.environ["ZENDESK_SUBDOMAIN"],
            email=os.environ["ZENDESK_EMAIL"],
            api_token=os.environ["ZENDESK_API_TOKEN"],
        )
    return _client


@app.template_filter("datefmt")
def datefmt(value):
    """Format a Zendesk ISO 8601 timestamp as a readable local-agnostic date."""
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return parsed.strftime("%b %d, %Y %H:%M UTC")


@app.template_filter("initials")
def initials(name):
    """'Kyler Smith' -> 'KS'; a single name keeps its first two letters."""
    parts = [p for p in re.split(r"[\s.\-]+", name or "") if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


@app.errorhandler(413)
def too_large(_exc):
    if request.path.startswith(intake_views.PUBLIC_PREFIX):
        return intake_views.too_large_page(_exc)
    return render_template(
        "error.html", ticket_id=None, message="Those files are too big to upload together (120 MB max). Attach fewer at a time."
    ), 413


@app.errorhandler(400)
def bad_request(exc):
    """The customer form gets its typed answers back; every other page keeps the plain 400."""
    if request.path.startswith(intake_views.PUBLIC_PREFIX):
        return intake_views.bad_request_page(exc)
    return exc


@app.template_filter("localtime")
def localtime(value, fmt="%b %d %I:%M %p"):
    """Show a database timestamp (UTC) in shop-local time."""
    if not value:
        return "—"
    return value.astimezone(ZoneInfo(REPORT_TZ)).strftime(fmt)


@app.route("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/")
def index():
    return render_template("index.html", missing=missing_config(), error=request.args.get("error"))


@app.route("/lookup")
def lookup():
    raw = (request.args.get("ticket_id") or "").strip()
    match = re.search(r"(\d+)\s*/?\s*$", raw)  # accepts a bare ID or an agent URL ending in the ID
    if not match:
        return redirect(url_for("index", error="Enter a numeric ticket ID or paste a Zendesk ticket URL."))
    return redirect(url_for("ticket_sheet", ticket_id=int(match.group(1))))


@app.route("/ticket/<int:ticket_id>")
def ticket_sheet(ticket_id):
    missing = missing_config()
    if missing:
        return render_template("index.html", missing=missing, error=None), 503

    client = get_client()
    try:
        ticket, requester, organization = client.get_ticket(ticket_id)
        comments, users_by_id = client.get_comments(ticket_id)
        fields_map = client.get_ticket_fields()
        form = client.get_ticket_form(ticket.get("ticket_form_id"))
    except ZendeskError as exc:
        status = 404 if exc.status == 404 else 502
        return render_template("error.html", ticket_id=ticket_id, message=str(exc)), status

    custom_fields = resolve_custom_fields(ticket, fields_map, form)
    transcript = build_transcript(comments, users_by_id)

    summary = None
    summary_error = None
    try:
        summary = summarize_ticket(ticket, custom_fields, transcript)
    except Exception as exc:  # render the sheet even if OpenAI fails
        summary_error = f"AI summary unavailable: {exc}"

    portal_url = url_for("portal.action_page", ticket_id=ticket_id, _external=True)
    base = os.environ.get("PORTAL_BASE_URL", "").rstrip("/")
    if base:  # printed QR should point at the deployed portal, not the dev host
        portal_url = f"{base}/t/{ticket_id}"

    return render_template(
        "ticket_sheet.html",
        barcode_svg=barcodes.code128_svg(ticket_id),
        qr_svg=barcodes.qr_svg(portal_url),
        ticket=ticket,
        requester=requester,
        organization=organization,
        form=form,
        custom_fields=custom_fields,
        summary=summary,
        summary_error=summary_error,
        comment_count=len(comments),
        generated_at=datetime.now(timezone.utc),
    )


if __name__ == "__main__":
    app.run(debug=True, port=5000)
