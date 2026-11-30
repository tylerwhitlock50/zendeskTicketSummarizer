"""Site logins: the people allowed onto the staff app at all.

One flat list (table ``repair.app_user``): a username, a full name and a
password, everybody at the same level. It is separate from the tech name + PIN,
which still says who is posting.

The rules and the SQL here are shared by the login page (auth.py), Settings
(admin_views.py) and the command line tool (manage.py), so this module must
not import Flask or app.py.
"""

from __future__ import annotations

import re
import secrets
from typing import Any, Optional

from werkzeug.security import check_password_hash, generate_password_hash

from db import _conn

# ---------------------------------------------------------------- rules

USERNAME_RE = re.compile(r"[a-z0-9._@-]{3,40}")
PASSWORD_MIN = 10
PASSWORD_MAX = 200
NAME_MAX = 80

LOGIN_MAX_FAILS = 8        # wrong passwords in a row before a login pauses
LOGIN_LOCK_MINUTES = 15

# First number of the advisory lock check_login takes per username. It must
# stay different from 4242, which repair_db uses for its per-ticket locks.
LOGIN_LOCK_CLASS = 4243

USERNAME_RULE = "A username is 3 to 40 characters: letters, numbers and . _ @ - (an email address works)."
PASSWORD_RULE = f"A password is at least {PASSWORD_MIN} characters and not the same as the username."


def clean_username(raw: str | None) -> str:
    """Usernames are stored and compared lower-case."""
    return (raw or "").strip().lower()


def clean_name(raw: str | None) -> str:
    return " ".join((raw or "").split())[:NAME_MAX]


def username_problem(username: str) -> Optional[str]:
    """Why this (already cleaned) username can't be used, or None when it is fine."""
    if not USERNAME_RE.fullmatch(username or ""):
        return USERNAME_RULE
    return None


def password_problem(password: str, username: str) -> Optional[str]:
    """Why this password can't be used for this username, or None when it is fine."""
    if len(password or "") < PASSWORD_MIN:
        return f"That password is too weak: use at least {PASSWORD_MIN} characters."
    if len(password) > PASSWORD_MAX:
        return f"That password is too long: {PASSWORD_MAX} characters at most."
    if password.lower() == (username or "").lower():
        return "That password is too weak: it can't be the same as the username."
    return None


def generate_password() -> str:
    """A strong random password (24 letters, digits, - and _) for --generate."""
    return secrets.token_urlsafe(18)


# ---------------------------------------------------------------- data


def list_users() -> list[dict[str, Any]]:
    with _conn() as conn:
        return conn.execute(
            "SELECT id, username, name, active, last_login_at, created_at, "
            "  locked_until IS NOT NULL AND locked_until > now() AS locked "
            "FROM repair.app_user ORDER BY username"
        ).fetchall()


def get_user(username: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        return conn.execute(
            "SELECT id, username, name, active, last_login_at FROM repair.app_user WHERE username = %s",
            (clean_username(username),),
        ).fetchone()


def get_user_by_id(user_id: int) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        return conn.execute(
            "SELECT id, username, name, active, last_login_at FROM repair.app_user WHERE id = %s",
            (user_id,),
        ).fetchone()


def get_user_auth(user_id: int) -> Optional[dict[str, Any]]:
    """id, username, name, active, password_hash and session_epoch, for re-checking a logged-in session."""
    with _conn() as conn:
        return conn.execute(
            "SELECT id, username, name, active, password_hash, session_epoch "
            "FROM repair.app_user WHERE id = %s",
            (user_id,),
        ).fetchone()


def count_active() -> int:
    """How many logins are switched on."""
    with _conn() as conn:
        return conn.execute("SELECT count(*) AS n FROM repair.app_user WHERE active").fetchone()["n"]


def count_all() -> int:
    """How many logins there are, switched on or off."""
    with _conn() as conn:
        return conn.execute("SELECT count(*) AS n FROM repair.app_user").fetchone()["n"]


def create_user(username: str, name: str, password: str) -> int:
    """Add a login and return its id. A taken username raises psycopg's UniqueViolation.

    The caller checks the rules first (username_problem / password_problem).
    """
    with _conn() as conn:
        row = conn.execute(
            "INSERT INTO repair.app_user (username, name, password_hash) VALUES (%s, %s, %s) RETURNING id",
            (clean_username(username), clean_name(name), generate_password_hash(password)),
        ).fetchone()
    return row["id"]


# Every save that leaves a login switched off moves its session_epoch on by
# one. A device's cookie is tied to the number it was made under (auth.log_in),
# so cookies from before the switch-off stay dead after the login is switched
# back on, including on a device that was not used in between.
_EPOCH = "session_epoch = session_epoch + %s"


def _epoch_step(active: bool) -> int:
    return 0 if active else 1


def update_user(
    user_id: int, name: str, active: bool, new_password: str | None = None, *, keep_one_on: bool = False
) -> bool:
    """Save a login's name and active flag, and a new password when one is given.

    A new password also clears a lockout. Either a new password or switching
    the login off signs the person out everywhere, for good: sessions are
    re-checked against this row on every request (see auth.current_user), and
    saving the login as switched off moves session_epoch on (see _EPOCH).

    With keep_one_on (Settings, while a login is required) it will not switch
    off the last login that is on: it saves nothing and returns False. The
    check and the save are one transaction, and the rows of the logins that
    are on are locked before they are counted. So two saves at once (two app
    workers, two tabs) can't each see "two on" and switch one off each: the
    second waits until the first is saved, then counts again.
    """
    hashed = generate_password_hash(new_password) if new_password else None  # slow: before any row is locked
    with _conn() as conn, conn.transaction():
        if keep_one_on and not active:
            on = [row["id"] for row in conn.execute(
                "SELECT id FROM repair.app_user WHERE active ORDER BY id FOR UPDATE"  # same order every time: no deadlock
            ).fetchall()]
            if user_id in on and len(on) <= 1:
                return False
        if hashed:
            conn.execute(
                f"UPDATE repair.app_user SET name = %s, active = %s, {_EPOCH}, password_hash = %s, "
                "failed_logins = 0, locked_until = NULL WHERE id = %s",
                (clean_name(name), active, _epoch_step(active), hashed, user_id),
            )
        else:
            conn.execute(
                f"UPDATE repair.app_user SET name = %s, active = %s, {_EPOCH} WHERE id = %s",
                (clean_name(name), active, _epoch_step(active), user_id),
            )
    return True


def set_password(user_id: int, password: str) -> None:
    """Give a login a new password and clear any lockout."""
    with _conn() as conn:
        conn.execute(
            "UPDATE repair.app_user SET password_hash = %s, failed_logins = 0, locked_until = NULL "
            "WHERE id = %s",
            (generate_password_hash(password), user_id),
        )


def set_active(user_id: int, active: bool) -> None:
    """Switch a login on or off. Switching it off logs it out on every device, for good."""
    with _conn() as conn:
        conn.execute(
            f"UPDATE repair.app_user SET active = %s, {_EPOCH} WHERE id = %s",
            (active, _epoch_step(active), user_id),
        )


_dummy: str | None = None


def _dummy_hash() -> str:
    """A hash nobody's password matches, checked when the username doesn't exist."""
    global _dummy
    if _dummy is None:
        _dummy = generate_password_hash(secrets.token_urlsafe(24))
    return _dummy


def check_login(username: str, password: str) -> tuple[Optional[dict[str, Any]], str]:
    """Check a username and password. Returns (user or None, outcome).

    The outcome ("ok", "unknown", "inactive", "locked" or "wrong") is for the
    server log only. The person at the keyboard gets one message for every
    failure, and every path does exactly one password-hash check, so neither
    the wording nor the time taken says whether a username exists.

    Tries for one username are checked one after another, whether or not the
    username exists: the first statement takes a lock on the username itself.
    (The row lock alone would make only real usernames wait, and two tries at
    the same moment would then show which usernames exist.)

    After LOGIN_MAX_FAILS wrong passwords in a row the login pauses for
    LOGIN_LOCK_MINUTES. The count lives in the database, so every app worker
    shares it. While it is paused even the right password is turned away.
    """
    username = clean_username(username)
    if not USERNAME_RE.fullmatch(username):
        # No login made by create-user or Settings breaks the rule, so this
        # one is unknown. Asking the database would only risk an error:
        # Postgres refuses a NUL byte.
        username = ""
    password = password or ""
    too_long = len(password) > PASSWORD_MAX  # never hash an enormous value
    dummy = _dummy_hash()
    with _conn() as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (LOGIN_LOCK_CLASS, username))
            row = conn.execute(
                "SELECT id, username, name, active, password_hash, session_epoch, failed_logins, "
                "  locked_until IS NOT NULL AND locked_until > now() AS locked "
                "FROM repair.app_user WHERE username = %s FOR UPDATE",
                (username,),
            ).fetchone()
            matches = check_password_hash(row["password_hash"] if row else dummy, "" if too_long else password)
            if not row:
                return None, "unknown"
            if not row["active"]:
                return None, "inactive"
            if row["locked"]:
                return None, "locked"
            if matches and not too_long:
                conn.execute(
                    "UPDATE repair.app_user SET failed_logins = 0, locked_until = NULL, last_login_at = now() "
                    "WHERE id = %s",
                    (row["id"],),
                )
                return {"id": row["id"], "username": row["username"], "name": row["name"],
                        "password_hash": row["password_hash"], "session_epoch": row["session_epoch"]}, "ok"
            fails = row["failed_logins"] + 1
            locked = fails >= LOGIN_MAX_FAILS
            conn.execute(
                "UPDATE repair.app_user SET failed_logins = %s, "
                "locked_until = CASE WHEN %s THEN now() + make_interval(mins => %s) END "
                "WHERE id = %s",
                (0 if locked else fails, locked, LOGIN_LOCK_MINUTES, row["id"]),
            )
            return None, "wrong"
