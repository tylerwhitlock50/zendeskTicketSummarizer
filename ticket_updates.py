"""What's new on a Zendesk ticket since the shop last read it.

Techs don't have Zendesk seats, so a customer's reply ("the scope mount is
loose too") or a CS note ("customer wants it back by Friday") never reached
the bench: the ticket page showed only the original complaint. The page reads
the ticket's comments each time it opens and shows the ones that came in after
the ticket joined the queue, until a signed-in tech marks them read
(``repair.rma.zd_read_comment_id``). Ticket fields CS changes in Zendesk are
logged as 'zendesk' events when the page notices them and shown the same way
(``zd_read_event_id``).

The portal's own posts (stages, notes, the intake link) are not news: they are
comments made through the API as the API user. Someone who uses that same
Zendesk login in the browser still counts, because their comments come in on
the web channel.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from zendesk_client import ZendeskError

logger = logging.getLogger(__name__)

TEXT_LIMIT = 20_000  # a forwarded email thread can be huge; the page scrolls the rest
ID_LIMIT = 200       # ids accepted in one "Mark as read"
# The customer's private intake-form link (intake_views.PUBLIC_PREFIX + token) is
# never shown to staff: in the portal's own link email, or quoted back in a reply.
INTAKE_LINK_RE = re.compile(r"(/repair/intake/)[A-Za-z0-9_-]+")


def portal_user_id(zendesk) -> int | None:
    """Id of the Zendesk user the portal posts as, or None if Zendesk won't say."""
    try:
        return (zendesk.get_me() or {}).get("id")
    except ZendeskError:
        logger.warning("Could not read the Zendesk API user; every API comment counts as the portal's")
        return None


def is_portal_post(comment: dict[str, Any], portal_id: int | None) -> bool:
    """A comment the portal made: through the API, as the API user.

    If the API user is unknown, every API comment counts as the portal's, so
    techs are never told about their own posts.
    """
    if (comment.get("via") or {}).get("channel") != "api":
        return False
    return portal_id is None or comment.get("author_id") == portal_id


def parse_time(value: Any) -> datetime | None:
    """A Zendesk timestamp ("2026-12-09T15:04:05Z") as an aware datetime."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _after_read_mark(comments: list[dict[str, Any]], rma: dict[str, Any]) -> list[bool]:
    """For each comment (oldest first), whether it came in after what the shop last read.

    Before anything is marked read, that is everything after the ticket joined
    the queue: the conversation before it is CS's, and the complaint is on the page.
    """
    mark = rma.get("zd_read_comment_id")
    if mark:
        ids = [c.get("id") for c in comments]
        if mark in ids:
            cut = ids.index(mark)
            return [i > cut for i in range(len(comments))]
        return [(c.get("id") or 0) > mark for c in comments]
    since = rma.get("added_at")
    flags = []
    for c in comments:
        at = parse_time(c.get("created_at"))
        flags.append(bool(since and at and at > since))
    return flags


def comment_rows(
    comments: list[dict[str, Any]],
    users: dict[int, dict[str, Any]],
    rma: dict[str, Any] | None,
    portal_id: int | None,
    requester_id: int | None,
) -> list[dict[str, Any]]:
    """The ticket's comments for the page, oldest first, each marked new or not.

    ``who`` is customer, staff (CS in Zendesk) or portal. Nothing is new on a
    ticket that isn't in the queue (``rma`` None).
    """
    flags = _after_read_mark(comments, rma) if rma else [False] * len(comments)
    rows = []
    for c, after in zip(comments, flags):
        portal = is_portal_post(c, portal_id)
        author = users.get(c.get("author_id")) or {}
        if portal:
            who = "portal"
        elif c.get("author_id") == requester_id or author.get("role") == "end-user":
            who = "customer"
        else:
            who = "staff"
        text = INTAKE_LINK_RE.sub(r"\1[link]", (c.get("plain_body") or c.get("body") or "").strip())
        rows.append(
            {
                "id": c.get("id"),
                "author": author.get("name") or ("Repair portal" if portal else "Unknown"),
                "who": who,
                "public": bool(c.get("public")),
                "created_at": parse_time(c.get("created_at")),
                "text": text[:TEXT_LIMIT],
                "files": len(c.get("attachments") or []),
                "new": after and not portal,
            }
        )
    return rows


def field_changes(old_fields: list[dict[str, Any]] | None, new_fields: list[dict[str, Any]] | None,
                  ignore_titles: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """What changed between two copies of the ticket's filled-in fields ([{title, value}]).

    A field that was emptied shows with new None. No earlier copy (None) means
    nothing to compare with, so nothing changed. ``ignore_titles`` are fields
    the portal sets itself (the RMA Stage drop-down).
    """
    if old_fields is None:
        return []
    old = {f.get("title"): f.get("value") for f in old_fields}
    new = {f.get("title"): f.get("value") for f in new_fields or []}
    changes = []
    for title in [*new, *(t for t in old if t not in new)]:
        if title in ignore_titles or old.get(title) == new.get(title):
            continue
        changes.append({"title": title, "old": old.get(title), "new": new.get(title)})
    return changes


def read_ids(raw: str | None, limit: int) -> list[int]:
    """Comma-separated ids from the "Mark as read" form; anything else is dropped."""
    out = []
    for part in (raw or "").split(",")[:ID_LIMIT]:
        part = part.strip()
        if part.isascii() and part.isdigit() and 0 < int(part) <= limit:
            out.append(int(part))
    return out
