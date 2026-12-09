"""Shared setup for the tests: a faked Zendesk client and a real Postgres test database.

Set TEST_DATABASE_URL to an EMPTY, throwaway database to run the database
tests; it is wiped (schemas portal, repair, rtm) and migrated at session start.
Without it, only the database-free tests run.

    $env:TEST_DATABASE_URL = "postgresql://postgres:portal_dev@localhost:5433/portal_test"
    venv\\Scripts\\python -m pytest tests

The port is whatever your local Postgres publishes: 5433 with docker-compose.dev.yml.

pytest loads this file before any test file, so the settings below are pinned
before the app is imported. Test files take the fixtures by name and import
the rest from here (``from conftest import flask_app, needs_db``).
"""

import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DSN = os.environ.get("TEST_DATABASE_URL", "")
# Must be set before app import: app opens the pool from DATABASE_URL, and an
# empty value here keeps a developer .env from pointing tests at a real database.
os.environ["DATABASE_URL"] = TEST_DSN
os.environ["RTM_DATABASE_URL"] = ""
os.environ["ADMIN_PASSWORD"] = ""
# The site login is off unless a test switches it on (tests/test_login.py does,
# through app.config["LOGIN_REQUIRED"]): the portal tests are about the portal.
os.environ["LOGIN_REQUIRED"] = "0"
os.environ["BEHIND_PROXY"] = ""
# The tests assume the default for each of these. Pinned to empty (which every
# one of them reads as "use the default") so a developer's shell or .env can't
# change a result. python-dotenv finds a .env in a folder above this one too,
# and it never replaces a name that is already set, even to empty.
# Not PORTAL_TAG or INTAKE_TAG: for those an empty value would replace the default.
for _name in ("PORTAL_PUBLIC_ONLY", "TECH_SESSION_HOURS", "ADMIN_SESSION_HOURS", "LOGIN_SESSION_HOURS",
              "DB_POOL_MAX", "REPAIR_INTAKE_ENABLED", "REPAIR_INTAKE_BASE_URL", "PORTAL_BASE_URL",
              "ZENDESK_STAGE_FIELD_ID", "TRACKING_PROVIDER"):
    os.environ[_name] = ""
os.environ.setdefault("ZENDESK_SUBDOMAIN", "example")
os.environ.setdefault("ZENDESK_EMAIL", "test@example.com")
os.environ.setdefault("ZENDESK_API_TOKEN", "token")
os.environ.setdefault("OPENAI_API_KEY", "test")

import psycopg  # noqa: E402

from app import app as flask_app  # noqa: E402
import db  # noqa: E402
import portal_views  # noqa: E402
import repair_db  # noqa: E402

needs_db = pytest.mark.skipif(not TEST_DSN, reason="TEST_DATABASE_URL not set")


# ---------------------------------------------------------------- fakes


class FakeZendesk:
    def __init__(self):
        self.updates = []
        self.fail = False
        self.status = "open"
        self.search_results = []
        self.queries = []
        self.tag_calls = []
        self.delay = 0.0
        self.uploaded = {}
        self.comments = {}
        self.next_comment_id = 1000  # Zendesk comment ids only grow
        self.custom_fields = []  # [{"id", "value"}] on every ticket
        self.tags = []
        self.created_at = "2026-11-01T10:00:00Z"
        self.fail_status = 422    # status of the error raised while self.fail is set
        self.fail_fields = False  # reject (422) any update that sets custom fields
        self.fields = {
            301: {"id": 301, "title": "Serial number", "active": True},
            302: {"id": 302, "title": "Model", "active": True,
                  "custom_field_options": [{"name": "Ridgeline FFT", "value": "ridgeline_fft"}]},
            303: {"id": 303, "title": "Caliber", "active": True},
            304: {"id": 304, "title": "Inbound tracking number", "active": True},
        }

    def get_ticket(self, ticket_id):
        ticket = {
            "id": ticket_id,
            "subject": "Rifle will not group",
            "status": self.status,
            "updated_at": "2026-11-20T10:00:00Z",
            "created_at": self.created_at,
            "custom_fields": list(self.custom_fields),
            "tags": list(self.tags),
            "requester_id": 1,
            "description": "My rifle won't group under 3 MOA since the last trip.",
        }
        requester = {"id": 1, "name": "Jane Hunter", "email": "jane@example.com"}
        return ticket, requester, None

    def upload_file(self, filename, data, content_type):
        token = f"tok{len(self.uploaded) + 1}"
        self.uploaded[token] = (filename, data, content_type)
        return token

    def get_comments(self, ticket_id):
        return list(self.comments.get(ticket_id, [])), {
            1: {"id": 1, "name": "Jane Hunter", "role": "end-user"},
            7: {"id": 7, "name": "Kyler", "role": "admin"},
            8: {"id": 8, "name": "Casey", "role": "agent"},
        }

    def get_me(self):
        return {"id": 7, "name": "Kyler"}  # the API user: post_update's comments are its own

    def _comment_id(self):
        self.next_comment_id += 1
        return self.next_comment_id

    def add_comment_from(self, ticket_id, body, author_id=1, public=True, channel="email", minutes=1):
        """A comment someone made in Zendesk (default: the customer replying by email), dated just now."""
        at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        comment = {"id": self._comment_id(), "author_id": author_id, "public": public,
                   "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "body": body, "plain_body": body,
                   "html_body": None, "attachments": [], "via": {"channel": channel}}
        self.comments.setdefault(ticket_id, []).append(comment)
        return comment

    def download(self, content_url, max_bytes=None):
        for name, data, ctype in self.uploaded.values():
            if content_url.endswith("/" + name):
                return data, ctype
        raise portal_views.ZendeskError("not found", status=404)

    def post_update(self, ticket_id, body, public=True, tags=None, custom_fields=None, uploads=None,
                    html_body=None, author_id=None):
        if self.fail:
            raise portal_views.ZendeskError(f"Zendesk API error {self.fail_status}: closed", status=self.fail_status)
        if self.fail_fields and custom_fields:
            raise portal_views.ZendeskError("Zendesk API error 422: bad field value", status=422)
        if self.delay:
            time.sleep(self.delay)
        attachments = []
        for tok in uploads or []:
            name, data, ctype = self.uploaded[tok]
            attachments.append({"id": 9000 + len(self.uploaded) * 10 + len(attachments), "file_name": name,
                                "content_type": ctype, "size": len(data),
                                "content_url": f"https://example.zendesk.com/attachments/{name}", "thumbnails": []})
        self.comments.setdefault(ticket_id, []).append(
            {"id": self._comment_id(), "author_id": author_id or 7, "public": public,
             "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "body": body, "html_body": html_body, "attachments": attachments, "via": {"channel": "api"}}
        )
        self.tags.extend(t for t in tags or [] if t not in self.tags)
        self.updates.append(
            {
                "uploads": list(uploads or []),
                "ticket_id": ticket_id,
                "body": body,
                "html_body": html_body,
                "author_id": author_id,
                "public": public,
                "tags": list(tags or []),
                "custom_fields": dict(custom_fields or {}),
            }
        )

    def add_tags(self, ticket_id, tags):
        self.tag_calls.append((ticket_id, list(tags)))

    def search_export(self, query, max_pages=20):
        self.queries.append(query)
        yield from self.search_results

    def get_ticket_fields(self):
        return self.fields


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="session")
def migrated():
    if not TEST_DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        for schema in ("repair", "portal", "rtm"):
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    from migrations import migrate

    assert migrate.main() == 0
    db.close_pool()
    # The smallest pool the app accepts (db.POOL_MAX_FLOOR). If a code path ever
    # needs a third connection at once, a test waits 30 seconds and fails here,
    # not on a production server with its pools capped.
    db.init_pool(TEST_DSN, max_size=db.POOL_MAX_FLOOR)
    yield
    db.close_pool()


@pytest.fixture
def clean_db(migrated):
    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE repair.event, repair.intake, repair.rma, repair.tech, repair.app_user, repair.setting, "
            "portal.action_log "
            "RESTART IDENTITY CASCADE"
        )
    yield


@pytest.fixture
def zd(monkeypatch):
    fake = FakeZendesk()
    monkeypatch.setattr(portal_views, "_get_zendesk", lambda: fake)
    return fake


@pytest.fixture
def client():
    flask_app.config["TESTING"] = True
    flask_app.config["CSRF_CHECK"] = False
    with flask_app.test_client() as c:
        yield c
    flask_app.config["CSRF_CHECK"] = True


@pytest.fixture
def tech(clean_db, client):
    """Create a tech and sign them in on the test client."""
    repair_db.create_tech("Kyler", "1234")
    tid = repair_db.list_techs()[0]["id"]
    resp = client.post("/tech", data={"tech_id": tid, "pin": "1234"})
    assert resp.status_code == 302
    return {"id": tid, "name": "Kyler"}
