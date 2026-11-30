-- Site logins. Once the staff app is reachable from the internet, every page
-- asks for a username and password first (see LOGIN_REQUIRED in auth.py).
-- This is one flat list: everybody is at the same level, there are no roles.
-- The tech name + PIN (repair.tech) is separate and unchanged: the login gets a
-- person onto the site, the PIN says who is posting.
--
-- This migration adds no rows. The first login is made on the server with
--   python manage.py create-user
-- and the rest in Settings ("Site logins") or with the same tool.

CREATE TABLE repair.app_user (
    id             serial PRIMARY KEY,
    -- Always stored lower-case: 3 to 40 of a-z 0-9 . _ @ - (an email address works).
    username       text        NOT NULL CHECK (username = lower(username)),
    name           text        NOT NULL DEFAULT '',   -- full name, shown in the nav
    password_hash  text        NOT NULL,
    active         boolean     NOT NULL DEFAULT true,
    failed_logins  integer     NOT NULL DEFAULT 0,    -- wrong passwords in a row
    locked_until   timestamptz,                       -- login paused after too many
    last_login_at  timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now()
);
-- The CHECK above keeps usernames lower-case, so this is unique whatever the case typed.
CREATE UNIQUE INDEX app_user_username_uq ON repair.app_user (username);
