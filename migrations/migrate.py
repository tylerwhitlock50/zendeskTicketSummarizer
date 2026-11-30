"""Apply migrations/NNN_*.sql to the Postgres database, in order, once each.

Migration history lives in rtm.schema_migrations (kept under the legacy schema
name so databases that ran the old RTM tracker migrations keep working).

Safe to start twice at the same moment (two containers, or a deploy while the
app is starting): a Postgres advisory lock lets one copy through at a time,
and the second finds everything already applied.
"""

import os
import sys
from pathlib import Path

import psycopg

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

MIGRATIONS_DIR = Path(__file__).resolve().parent

# Advisory lock held while migrations run. Any fixed number works as long as
# every copy uses the same one. It is a single-number key, so it can never
# collide with the per-ticket locks in repair_db (those use two numbers).
MIGRATION_LOCK_ID = 4242_2026_01


def _take_lock(conn) -> None:
    """Wait until this is the only copy running migrations on this database.

    A session lock (not a transaction lock): it stays held across the
    per-file transactions below and Postgres drops it when the connection
    closes, even if this process is killed. It needs a direct connection to
    Postgres: a transaction-mode connection pool (PgBouncer) would not keep it.
    """
    got = conn.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_ID,)).fetchone()[0]
    if not got:
        print("another copy is running the migrations; waiting for it to finish...", flush=True)
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))


def main() -> int:
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("RTM_DATABASE_URL")
    if not dsn:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1

    # autocommit: the lock is taken outside any transaction, and each
    # "with conn.transaction()" below is its own real transaction.
    with psycopg.connect(dsn, autocommit=True) as conn:
        _take_lock(conn)

        with conn.transaction():
            conn.execute("CREATE SCHEMA IF NOT EXISTS rtm")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rtm.schema_migrations "
                "(filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )

        # Read the list only now, while holding the lock: whatever another
        # copy applied while this one waited is already in it.
        applied = {
            row[0] for row in conn.execute("SELECT filename FROM rtm.schema_migrations").fetchall()
        }

        for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            if path.name in applied:
                print(f"skip  {path.name} (already applied)")
                continue
            try:
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO rtm.schema_migrations (filename) VALUES (%s)", (path.name,)
                    )
            except Exception as exc:
                print(f"FAIL  {path.name}: {exc}", file=sys.stderr)
                return 1
            print(f"apply {path.name}")

    print("migrations up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
