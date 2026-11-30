"""Site logins from the command line: add people, set passwords, switch logins off.

    python manage.py create-user [USERNAME] [--name "Full Name"] [--password-stdin | --generate]
    python manage.py set-password USERNAME [--password-stdin | --generate]
    python manage.py list-users
    python manage.py deactivate-user USERNAME
    python manage.py activate-user USERNAME
    python manage.py user-count [--all]

It needs only the database setting (DATABASE_URL, or RTM_DATABASE_URL) and the
tables from the migrations. It does not start the web app, so it works before
Zendesk is set up. In Docker, run it inside the app container:

    sudo ./deploy.sh create-user            (production; "sudo ./deploy.sh manage ARGS" for the rest)
    docker compose exec zendesk-ticket-print python manage.py create-user     (the plain docker-compose.yml)

The same list is in Settings ("Site logins"). The rules are in users.py:
usernames are 3 to 40 of a-z 0-9 . _ @ - and passwords are 10 to 200 characters.
A failure prints one line on standard error and exits 1. A mistyped command or
a missing argument prints the usage and exits 2.

Its messages name a command without "python manage.py" in front ("Add one with
the create-user command"), because how the tool is started differs: see above.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

import psycopg

import db
import users

NO_TABLES = "the login table is missing or out of date: run the migrations first (migrations/migrate.py)"


class Problem(Exception):
    """A one-line reason to print before exiting 1."""


# ---------------------------------------------------------------- helpers


def _one_line(exc: Exception) -> str:
    return " ".join(str(exc).split()) or exc.__class__.__name__


def _has_terminal() -> bool:
    """True when there is a person at a keyboard to ask."""
    try:
        if not sys.stdin.isatty():
            return False
        if os.name == "nt":
            # Windows also calls the NUL device a terminal; asking it for a
            # password would wait forever. Only a real console has a mode.
            import ctypes
            import msvcrt

            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_ulong())))
        return True
    except (AttributeError, ValueError, OSError):
        return False


def _need_user(username: str) -> dict:
    user = users.get_user(username)
    if user is None:
        raise Problem(f"there is no login named {users.clean_username(username)}")
    return user


def _read_password(args, username: str) -> str:
    """The new password: made up (--generate), one line of standard input, or typed twice."""
    if args.generate:
        return users.generate_password()
    if args.password_stdin:
        raw = getattr(sys.stdin, "buffer", None)
        try:
            line = raw.readline().decode("utf-8") if raw is not None else sys.stdin.readline()
        except UnicodeDecodeError:
            raise Problem("the password on standard input is not UTF-8 text") from None
        password = line.rstrip("\r\n")
        if not password:
            raise Problem("no password on standard input")
    elif _has_terminal():
        password = getpass.getpass("Password: ")
    else:
        raise Problem("there is no terminal to ask for a password: use --password-stdin or --generate")
    problem = users.password_problem(password, username)
    if problem:
        raise Problem(problem)
    if not args.password_stdin and getpass.getpass("Password again: ") != password:
        raise Problem("the two passwords are not the same")
    return password


def _show_generated(args, password: str) -> None:
    if args.generate:
        print(f"Password: {password}")
        print("Write it down now: it is not shown again.")


# ---------------------------------------------------------------- commands


def create_user(args) -> None:
    asking = _has_terminal() and not args.password_stdin  # with a terminal, ask for what is missing
    username = args.username
    if username is None:
        if not asking:
            raise Problem("give a username: create-user USERNAME")
        username = input("Username: ")
    username = users.clean_username(username)
    problem = users.username_problem(username)
    if problem:
        raise Problem(problem)
    if users.get_user(username):
        raise Problem(f"the username {username} is taken")
    name = args.name
    if name is None:
        name = input("Full name: ") if asking else ""
    password = _read_password(args, username)
    try:
        users.create_user(username, name, password)
    except psycopg.errors.UniqueViolation:
        raise Problem(f"the username {username} is taken") from None
    print(f"Created the login {username}.")
    _show_generated(args, password)


def set_password(args) -> None:
    user = _need_user(args.username)
    password = _read_password(args, user["username"])
    users.set_password(user["id"], password)
    print(f"Set a new password for {user['username']}. Devices logged in with the old one are logged out; "
          "any pause after wrong passwords is cleared.")
    _show_generated(args, password)


def list_users(_args) -> None:
    rows = users.list_users()
    if not rows:
        print("No logins yet. Add one with the create-user command.")
        return
    table = [("USERNAME", "NAME", "ACTIVE", "LAST LOGIN")]
    for row in rows:
        active = "no" if not row["active"] else "yes (paused)" if row["locked"] else "yes"
        last = row["last_login_at"].strftime("%Y-%m-%d %H:%M UTC") if row["last_login_at"] else "never"
        table.append((row["username"], row["name"] or "-", active, last))
    widths = [max(len(line[col]) for line in table) for col in range(4)]
    for line in table:
        print("  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())


def deactivate_user(args) -> None:
    user = _need_user(args.username)
    users.set_active(user["id"], False)
    print(f"Switched off the login {user['username']}. It is logged out everywhere.")


def activate_user(args) -> None:
    user = _need_user(args.username)
    users.set_active(user["id"], True)
    print(f"Switched on the login {user['username']}.")


def user_count(args) -> None:
    """The bare number of logins switched on; with --all, of every login, on or off."""
    print(users.count_all() if args.all else users.count_active())


# ---------------------------------------------------------------- main


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manage.py", description="Site logins for the repair portal (username + password)."
    )
    commands = parser.add_subparsers(dest="command", metavar="command", required=True)

    def add(name, func, help_text, username=None, password=False):
        sub = commands.add_parser(name, help=help_text, description=help_text)
        sub.set_defaults(func=func)
        if username == "optional":
            sub.add_argument("username", nargs="?", metavar="USERNAME", help="asked for when left out")
        elif username:
            sub.add_argument("username", metavar="USERNAME")
        if password:
            how = sub.add_mutually_exclusive_group()
            how.add_argument("--password-stdin", action="store_true",
                             help="read the password as one line from standard input (for scripts)")
            how.add_argument("--generate", action="store_true",
                             help="make a strong random password and print it once")
        return sub

    create = add("create-user", create_user, "Add a login.", username="optional", password=True)
    create.add_argument("--name", metavar='"Full Name"', help="the person's full name, shown in the nav")
    add("set-password", set_password, "Give a login a new password (also clears a lockout).",
        username=True, password=True)
    add("list-users", list_users, "Show every login: username, name, active, last login.")
    add("deactivate-user", deactivate_user, "Switch a login off; it is logged out everywhere.", username=True)
    add("activate-user", activate_user, "Switch a login back on.", username=True)
    count = add("user-count", user_count, "Print the number of logins that are switched on.")
    count.add_argument("--all", action="store_true", help="count every login, switched on or off")
    return parser


def _open_database() -> bool:
    """Connect, check the table is there, and open the pool. True if this call opened the pool."""
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("RTM_DATABASE_URL")
    if not dsn:
        raise Problem("DATABASE_URL is not set")
    try:
        # A plain connection first: it fails fast and says why, where the pool would only time out.
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            ready = conn.execute("SELECT to_regclass('repair.app_user') IS NOT NULL").fetchone()[0]
    except psycopg.Error as exc:
        raise Problem(f"cannot reach the database: {_one_line(exc)}") from None
    if not ready:
        raise Problem(NO_TABLES)
    if db.available():
        return False
    db.init_pool(dsn, max_size=1)
    return True


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a name the console can't show must not stop the listing
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = _parser().parse_args(argv)
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    opened = False
    try:
        opened = _open_database()
        args.func(args)
    except Problem as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        print(f"Error: {NO_TABLES}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"Error: database error: {_one_line(exc)}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nError: cancelled, nothing was changed", file=sys.stderr)
        return 1
    finally:
        if opened:
            db.close_pool()
    return 0


if __name__ == "__main__":
    sys.exit(main())
