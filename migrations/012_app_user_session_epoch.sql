-- Switching a site login off must end its sessions for good.
--
-- A logged-in device holds a cookie tied to the login's password and to this
-- number. Every time a login is switched off the number goes up by one
-- (users.set_active, users.update_user), so every cookie made before that stops
-- working and stays dead when the login is switched back on. Without it, a
-- lost phone that was not used while the login was off would be logged in
-- again the moment the login was switched back on.
--
-- A new file, not a change to 011: a database that already ran 011 gets the
-- column here. Safe to run again.

ALTER TABLE repair.app_user ADD COLUMN IF NOT EXISTS session_epoch integer NOT NULL DEFAULT 0;
