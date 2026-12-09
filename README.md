# Zendesk Ticket Print + Repair Portal

A small Flask app for the repair shop. Zendesk keeps the customer conversation
and sends the emails; this app keeps the shop-side repair record.

1. **One-pager**: look up a Zendesk ticket, pull the conversation and custom
   fields, summarize with OpenAI, and print a one-page sheet that travels with
   the rifle. The sheet carries a **Code 128 barcode** (the bare ticket ID, for
   handheld scanners) and a **QR code** (opens the ticket in the portal on a phone).
2. **Incoming**: CS tags an approved RMA ticket `repair_process` in Zendesk.
   `/incoming` runs a Zendesk search for that tag and lists tickets not yet in
   the queue; adding one starts its repair record (nothing is sent to the customer).
   With `REPAIR_INTAKE_ENABLED` on, adding a ticket also emails the customer a
   private link to the **intake form** (see "Customer intake form" below).
3. **Stage screen**: scan the sheet (or the rifle's serial, or the box's
   tracking label) to open `/t/<id>` and post a stage. Each form is a QC step:
   - **Received**: chamber/magazine safety check, serial scanned from the rifle
     and checked against the ticket, inbound tracking checked against the ticket,
     model / caliber / part number confirmed, accessories, arrival condition.
     A serial that doesn't match is saved as an internal note and flagged for CS
     (the customer is not emailed).
   - **Inspected**: inspection checklist, headspace, trigger pull as found,
     problems found, complaint match.
   - **Repair complete**: repairs, work done, parts replaced, root cause and
     coverage (warranty / customer pay / goodwill; internal), trigger pull after.
   - **Final test**: final safety and function check plus the accuracy test.
   - **Shipped**: the serial going in the box must match the rifle received,
     unloaded / no-ammo confirmation, return tracking (carrier detected). It is
     blocked until the final check passes unless a manager OKs "Ship anyway".

   Each stage is ONE Zendesk ticket update: a public comment, the tags
   `repair-portal` + `rp-<stage>`, and optionally an "RMA Stage" field. Zendesk's
   standard "Notify requester and CCs of comment update" trigger emails the customer.

   **New on the Zendesk ticket**: the page reads the ticket from Zendesk every
   time it opens. A comment that came in after the ticket joined the queue (the
   customer replying to an email, a CS note) or a ticket field CS changed
   (serial, model...) shows at the top in its own panel until a signed-in tech
   presses **Got it, mark as read**; who read it is kept in the history. The
   portal's own posts never count (comments made through the API as the API
   user). Without a name and PIN the page shows only how many are new. The whole
   conversation is under **Zendesk conversation**, for techs without a Zendesk seat.
4. **Repair record**: every add, stage, quick action and note is saved in
   Postgres (schema `repair`) with who and when, plus the form answers.
5. **Delivery**: shipped RMAs are tracked (EasyPost or Shippo, via the
   `delivery-checker` service). When the carrier shows the rifle delivered, a
   "delivered" public comment emails the customer, once. Without a tracking
   service, techs press **Mark delivered** on the ticket.
6. **Final reports** (`/final-reports`): every repair gets a customer-facing
   report drafted from its record (internal notes, root cause and coverage left
   out). Review it, edit if needed, and send: one public comment.
7. **Queue** (`/queue`): RMAs by stage. **Weekly report** (`/report`): stage
   counts, turnaround, problems, repairs, root causes, coverage, QC checks,
   deliveries and work by person, with CSV downloads of RMAs (including the
   ticket's product fields, for matching to products) and all activity.

8. **A&D log** (`/ad/`): the ATF acquisition & disposition record for every
   firearm that passes through the portal. **Received** opens an entry (date,
   serial, make/model/caliber, received from: the requester's name plus the
   ticket's address and dealer FFL fields); **Shipped** closes it (date, shipped
   to, serial at pack-out, tracking). Views: what's in the building now,
   acquisitions, dispositions, the bound book for a period, entries that need
   review (e.g. no address), and search by serial or ticket. Print or download CSV.
   Entries are never deleted: re-posted stages and the compliance officer's
   corrections (Settings password + name/PIN, with a reason) are kept with the
   old and new values. Moving a shipped RMA back to a repair stage clears the
   disposition (it never left); posting Received again opens a new entry.
   Map the **Customer address** and **Dealer FFL number** Zendesk fields in
   Settings, and set the manufacturer / firearm type written on new entries.
   Only rifles scanned through the portal are in this log.

People sign in on a shop device with their **name and PIN** (set up in
Settings). They don't need Zendesk seats: posts go through the API user.

Before that, the portal asks for a **site login** (a username and password
for each person, see "Site logins" below). The site login decides who gets
onto the portal at all; the name and PIN still say who is posting.

To put it on the internet for the shop and for customers, see
"Deploy to production (DigitalOcean)".

## Setup

```powershell
python -m venv venv
venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # then fill in your credentials
```

Values in `.env` (`.env.example` lists every one, with the same notes):

| Variable | Description |
|---|---|
| `ZENDESK_SUBDOMAIN` | `yourcompany` for `https://yourcompany.zendesk.com` |
| `ZENDESK_EMAIL` | Email of the agent/admin the API token belongs to |
| `ZENDESK_API_TOKEN` | Admin Center → Apps and integrations → APIs → Zendesk API |
| `OPENAI_API_KEY` | OpenAI API key (for the one-pager summary) |
| `OPENAI_MODEL` | Optional, defaults to `gpt-4o-mini` |
| `DATABASE_URL` | Postgres for the repair record, settings and site logins. Unset → one-pager only. (`RTM_DATABASE_URL` still works as a legacy name.) |
| `DB_POOL_MAX` | The most database connections one process keeps open, default 8. Never below 2: a 1 is counted as 2. The production stack sets its own smaller numbers (see `docker-compose.prod.yml`) |
| `PORTAL_BASE_URL` | Absolute URL of this app as reachable from a phone (for the printed QR code). Unset → the request host is used. |
| `PORTAL_TAG` | Base tag added on every portal post, default `repair-portal` |
| `INTAKE_TAG` | Tag that puts a ticket on the Incoming list, default `repair_process` |
| `ZENDESK_STAGE_FIELD_ID` | Optional id of a Zendesk "RMA Stage" drop-down field; each stage sets it to the option value configured in Settings |
| `LOGIN_REQUIRED` | The site login. Unset → needed whenever `DATABASE_URL` is set. `1` / `true` / `yes` / `on` → always needed; if the logins can't be checked (no database, or it is down) the staff pages answer 503 instead of opening up. `0` / `false` / `no` / `off` → no site login: a closed shop network, development or the demo only. Anything else counts as on, so a typing mistake can't open the site |
| `LOGIN_SESSION_HOURS` | How long a site login lasts on a device, default 720 (30 days) |
| `ADMIN_PASSWORD` | Password for Settings (stages, lists, people, site logins). Unset → Settings are open to everyone who can get onto the portal, so always set it on a server |
| `ADMIN_SESSION_HOURS` | How long Settings stay unlocked on a device after the password, default 8 |
| `TECH_SESSION_HOURS` | How long a name + PIN sign-in lasts on a device, default 12 |
| `FLASK_SECRET_KEY` | Random string in production (sessions, logins, sign-ins, CSRF). Changing it logs everyone out |
| `BEHIND_PROXY` | `1` when exactly one reverse proxy (Caddy, nginx) is in front and the app can't be reached any other way: the app trusts the proxy's `X-Forwarded-*` headers and marks its cookies HTTPS-only. The production stack sets it itself |
| `TRACKING_PROVIDER` | `easypost` or `shippo` to detect deliveries automatically. Unset → "Mark delivered" by hand |
| `EASYPOST_API_KEY` / `SHIPPO_API_KEY` | The tracking service's API key |
| `REPAIR_INTAKE_ENABLED` | `1` / `true` / `yes` / `on` to email the customer the intake form link when a ticket is added to the queue. Default off |
| `REPAIR_INTAKE_GO_LIVE_AT` | Only tickets created in Zendesk on or after this date/time get a link, e.g. `2026-12-01T08:00:00Z` (no time zone = UTC). Unset → no cutoff. A value that can't be read → no links are sent |
| `REPAIR_INTAKE_BASE_URL` | Public address of the intake form, e.g. `https://repairs.yourcompany.com`. Unset → no link is sent (`PORTAL_BASE_URL` is the staff portal's address and is never used for this) |
| `PORTAL_PUBLIC_ONLY` | `1` on the internet-facing copy only: it serves the customer intake form (`/repair/intake/*`) and nothing else. Unset on the staff portal. The compose files set it on the right container; leave it out of `.env` |
| `ZENDESK_INTAKE_SERIAL_FIELD_ID` / `ZENDESK_INTAKE_MODEL_FIELD_ID` / `ZENDESK_INTAKE_CALIBER_FIELD_ID` | Optional ids of Zendesk text fields to fill from the customer's answers. Blank → that field is skipped |
| `REPAIR_INTAKE_REMINDER_HOURS` | Hours after the link before one reminder is sent (e.g. `48`). Default `0` = no reminder |
| `TECH_DOMAIN` / `REPAIRS_DOMAIN` | Production only: the names of the staff portal and of the customer form site, defaults `tech.carms.app` and `repairs.carms.app` |
| `ACME_EMAIL` | Production only, optional: the contact address of the certificate account at Let's Encrypt. Let's Encrypt no longer emails a warning before a certificate runs out; to notice a certificate problem, use an outside uptime check |
| `STAFF_DB_POOL_MAX` / `INTAKE_DB_POOL_MAX` / `CHECKER_DB_POOL_MAX` | Production only, optional: `DB_POOL_MAX` for each container, defaults 5, 3 and 2. Never below 2 (a 1 is counted as 2), and keep the staff one above `GUNICORN_THREADS` |
| `RUN_MIGRATIONS` | Docker only: `0` makes a container skip the migrations when it starts. The production stack sets it on the form site |
| `GUNICORN_WORKERS` / `GUNICORN_THREADS` | Docker only, optional: worker processes and threads per worker, defaults 2 and 4 |

With `DATABASE_URL` set, create the tables (also run automatically on container
start):

```powershell
venv\Scripts\python migrations\migrate.py
```

With a database set, the portal asks for a site login before anything else.
Create the first one (see "Site logins" below), or set `LOGIN_REQUIRED=0`
while developing:

```powershell
venv\Scripts\python manage.py create-user
```

Then open **Settings** (`/admin/`) and:

- add the site logins for everyone else (username + password);
- add the people who post (name + 4–8 digit PIN);
- replace the starter **Problems**, **Solutions** and **Root causes** lists with the Repair Center's;
- check **Zendesk ticket fields**: which ticket fields hold the serial number,
  model, caliber, part number and inbound tracking (matched by title until you pick);
- adjust each stage's customer message, the **delivered** message and the
  **final report template** (placeholders are listed next to each).

### Site logins

With a database set, every staff page asks for a site login first: a username
and a password. It is one flat list with everybody at the same level. The
Settings pages stay behind `ADMIN_PASSWORD` on top of it, and posting still
needs the tech's name and PIN. The customer intake form needs no login: the
emailed link is the key.

- **The first login** comes from the command line, because nobody can get into
  Settings before there is one. It asks for the username, the person's name
  and the password (typed twice, not shown):

  ```powershell
  venv\Scripts\python manage.py create-user
  ```

  In Docker: `docker compose exec zendesk-ticket-print python manage.py create-user`.
  In production: `sudo ./deploy.sh create-user`.
- **Everyone else**: Settings → **Site logins**, or the same command.
- A username is 3 to 40 characters from `a-z 0-9 . _ @ -` (an email address
  works) and is kept in small letters. A password is at least 10 characters
  and not the same as the username.
- A login lasts 30 days on a device (`LOGIN_SESSION_HOURS`), counted from the
  moment of logging in. Switching a login off or giving it a new password
  signs that person out everywhere. Switching it back on does not bring the
  old sessions back: the person logs in again.
- **Log out** is at the right of the top bar (and on the Ticket print page).
  It ends the login on that device, together with the name + PIN sign-in and
  the Settings unlock.
- **Wrong passwords.** After 8 wrong passwords in a row a login pauses for 15
  minutes; during the pause even the right password is turned away. The page
  shows the same "don't match" message for a wrong password, a paused login, a
  login that is switched off and a username that doesn't exist, so it never
  tells a stranger which usernames are real. The pause ends by itself, or
  right away when the login gets a new password (Settings → Site logins, or
  `manage.py set-password`). Apart from that, an address that keeps sending
  wrong tries (20 within 10 minutes, counted by each of the app's worker
  processes) is told "Too many wrong tries from this address" and has to
  wait 10 minutes.
- The other commands of `manage.py`: `set-password NAME` (also ends a pause
  after too many wrong passwords), `list-users`, `deactivate-user NAME`,
  `activate-user NAME` and `user-count` (the number of logins switched on;
  `user-count --all` counts every login, on or off).
  With `--generate` a password is made up and shown once; with
  `--password-stdin` it is read from standard input, for scripts.
- Settings will not switch off the last login that is still on (nobody could
  get in). The command line has no such guard: it is the way back in.
- On a closed shop network the site login can be switched off with
  `LOGIN_REQUIRED=0`. Never do that on a server the internet can reach.

### Zendesk checklist before going live

1. Admin Center → Objects and rules → Triggers: confirm **Notify requester and
   CCs of comment update** is active and unmodified. It is what emails the customer.
2. Add the `repair_process` tag to the CS approval macro.
3. Keep RMA tickets out of **Closed** while in repair: Zendesk can't add comments
   to closed tickets. Use Pending or On-hold.
4. Optional: create an "RMA Stage" drop-down field, put its id in
   `ZENDESK_STAGE_FIELD_ID`, and enter each option's value on the stage in Settings.
5. Post one stage on a test ticket you own and confirm the email arrives.

### Customer intake form

Off until `REPAIR_INTAKE_ENABLED` is set. When it is on:

- **Add to repair queue** posts one public comment on the ticket with a private
  link (`/repair/intake/<token>`) and the tag `repair_intake_sent`. Zendesk
  emails it to the customer. One link per ticket; it works for 30 days.
- The customer fills in the rifle details, what's going on, anything specific
  they want looked at, and up to 6 photos (20 MB each). Tick boxes for the
  common problems (accuracy, pressure signs, feeding, ...) make the ticket easy
  to sort; edit the list under Settings. The form asks for no name, address
  or phone number: contact details stay with customer service in Zendesk.
  No sign-in is needed: the link is the key.
- The answers are saved in the portal first, then added to the same ticket as
  a comment from the customer, with the photos and the tag
  `repair_intake_received`. If Zendesk refuses, the answers stay saved and the
  portal tries again.
- The ticket page has a **Customer intake form** panel: where the form stands,
  the answers (signed-in staff only), **Send link** / **Send a new link** and
  **Retry Zendesk**. A new link replaces the old one. The queue shows which
  tickets have a form out or in, and lists the ones that need a look, with
  **Retry all**.
- Tickets already in the queue when the form is switched on get no link unless
  a tech presses **Send link**. Solved and closed tickets never get one.
- The model, serial and caliber the customer types do not change the repair
  record or the A&D log. The tech still verifies them at **Received**.

#### Go-live checklist

Before turning it on:

1. Tell CS and the techs: **Add to repair queue** now emails the customer.
2. The form has to be reachable from the customer's phone, and the staff pages
   must not be reachable there. That takes a second copy of the app for the
   internet with `PORTAL_PUBLIC_ONLY=1`, pointed at the same database, e.g. on
   `repairs.yourcompany.com`. That copy serves the customer form and nothing
   else: every staff page answers 404. `deploy.sh` sets it up (see "Deploy to
   production (DigitalOcean)"); on a setup of your own use
   `docker-compose.public.yml`. Set `REPAIR_INTAKE_BASE_URL` on the staff
   portal to that copy's public https address (`deploy.sh` does).
   The staff portal has its own site login now, so it can be on the internet
   too, but only over HTTPS and with the site login on, the way `deploy.sh`
   sets it up. A portal run with `LOGIN_REQUIRED=0` stays on the shop network
   or behind a VPN / access proxy, never open on the internet.
3. Zendesk must email the requester for the link comment: the standard
   comment-update trigger does it, or add a trigger on the tag
   `repair_intake_sent`. Add a test ticket you own and confirm the email arrives.
4. The answers are posted as the customer, so the API user must be allowed to
   set a comment's author. Fill in the form on the test
   ticket and confirm the comment and photos appear on it.
5. Keep the `delivery-checker` container running. It also retries links and
   answers that Zendesk did not take, every 30 minutes. Without it, retries
   happen only when someone presses the buttons.

To run steps 3 and 4 on one test ticket without emailing real customers: set
`REPAIR_INTAKE_ENABLED=1` and `REPAIR_INTAKE_GO_LIVE_AT` to a date that has
not come yet. Tickets created before that date get no link when they are
added, but every ticket page now has the **Customer intake form** panel:
press **Send link** on a test ticket you own. When it all works, set
`REPAIR_INTAKE_GO_LIVE_AT` to the moment the links should start (or empty
it). In production, change `.env` and run `sudo ./deploy.sh restart` each time.

## Run

```powershell
venv\Scripts\python app.py
```

- http://localhost:5000: ticket lookup → printable sheet
- http://localhost:5000/queue: repair queue board
- http://localhost:5000/incoming: tagged tickets waiting to be added
- http://localhost:5000/scan: scan station: the one-pager barcode, a rifle serial or a box's tracking label
- http://localhost:5000/final-reports: final repair reports to review and send
- http://localhost:5000/t/&lt;ticket_id&gt;: stage screen (what the QR opens)
- http://localhost:5000/report/: weekly repair report + CSV downloads
- http://localhost:5000/ad/: ATF A&D log (in the building, acquisitions, dispositions, bound book)
- http://localhost:5000/admin/: Settings
- http://localhost:5000/login: the site login (every page above sends you here first)

Run this way, the app speaks plain HTTP: keep it on your own machine or the
shop network. Every form is CSRF-protected, and posting requires a name + PIN
sign-in, but PINs are short by design. To reach it from the internet, use
"Deploy to production (DigitalOcean)" below: HTTPS, and a site login in front
of every staff page.

### Try it without touching Zendesk

`tests/demo_server.py` runs the app against a fake Zendesk (posts are printed
to the console, never sent) and a throwaway database. It seeds "Demo Tech", PIN 1234,
and, on an empty database, about four months of made-up repair history (tickets 6001
and up, `tests/demo_history.py`) so the report, queue and final reports have something
to show. Tickets 7101-7104 are left for you to add from Incoming. Set
`DEMO_SAMPLE_HISTORY=0` to start empty. The customer intake form is on in the
demo: adding one of those tickets prints its link in the console; open it to
fill in the form as the customer would. The demo has no site login (on a
server, `run_demo.sh` puts its own password in front instead).

```powershell
$env:DEMO_DATABASE_URL = "postgresql://postgres:portal_dev@localhost:5433/portal_demo"
venv\Scripts\python tests\demo_server.py   # http://localhost:5055
```

To show it to people from a server (for example a throwaway DigitalOcean
droplet), clone the repo and run `run_demo.sh`. On a fresh Ubuntu droplet it:

- installs Docker and Compose v2 if they're missing;
- asks for a password that every visitor must enter (or generates one);
- turns on the firewall (SSH, 80 and 443 only) and fail2ban for SSH;
- starts the demo with its own throwaway database (never published; your real
  `.env` is never read) behind **HTTPS**: Caddy gets a real certificate for
  `<droplet-ip-with-dashes>.sslip.io`, a free name that points at the droplet;
- waits until the site answers, then prints the address.

```bash
sudo ./run_demo.sh            # start or restart; prints https://…sslip.io/incoming
sudo ./run_demo.sh status     # is it up?
sudo ./run_demo.sh logs       # follow the logs
sudo ./run_demo.sh stop       # stop; the demo database is deleted (certificate kept)
sudo ./run_demo.sh purge      # stop and delete the saved certificate too
```

As root you can set options in front of the command: your own domain with
`DEMO_DOMAIN=demo.example.com ./run_demo.sh` (point its DNS at the droplet
first), or plain HTTP with `DEMO_HTTPS=0 ./run_demo.sh`.

## Deploy with Docker

This is the plain setup for a closed shop network: one container on port 5000,
plain HTTP, no certificate. For the internet, use "Deploy to production
(DigitalOcean)" below instead. None of the `docker compose` commands in this
section are for the production droplet: there, only `deploy.sh` is used.

With a filled-in `.env` next to `docker-compose.yml`:

```bash
docker compose up -d --build
```

This also starts `delivery-checker`, which checks return tracking every 30
minutes (`python delivery.py --loop 1800`); that part idles until
`TRACKING_PROVIDER` is set. The same loop retries customer intake links and
answers that Zendesk did not take. Run one pass by hand with `python delivery.py`.

**Upgrading an install from before site logins:** once this version is
running with `DATABASE_URL` set, every page asks for a site login, and there
is none yet. The container's log says so in one line when it starts ("NOTE:
no site login exists yet ..."). Create the first one, then add the rest in
Settings → Site logins:

```bash
docker compose exec zendesk-ticket-print python manage.py create-user
```

On a closed network where a login is not wanted, put `LOGIN_REQUIRED=0` in
`.env` and run `docker compose up -d` instead. Docker publishes port 5000 past
the server's firewall, so never run this setup on a machine the internet can
reach.

Dev overlay with a local Postgres (port 5433):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

The app is served by gunicorn on port 5000; migrations run on container start.
The `.env` file is injected at runtime by compose: in this plain setup, after
changing it, run `docker compose up -d` (not `restart`, which keeps the old
values). No rebuild is needed. On the production droplet, never: there it is
`sudo ./deploy.sh restart`.

## Deploy to production (DigitalOcean)

One droplet runs everything, with the data in a DigitalOcean managed Postgres
database:

- `https://tech.carms.app`: the staff portal. Every page needs a site login.
- `https://repairs.carms.app`: the customer intake form and nothing else. It
  is the same app started with `PORTAL_PUBLIC_ONLY=1`; every staff page
  answers 404 there.
- Caddy in front of both, with free Let's Encrypt certificates that it gets
  and renews by itself.

The files: `deploy.sh` (the script you run), `docker-compose.prod.yml` (the
four containers: `caddy`, `staff`, `intake`, `delivery-checker`), `Caddyfile`
and `.env.example`.

**On the droplet, use only `deploy.sh`.** Don't type `docker compose ...`
commands in the repo folder there. The ones in "Deploy with Docker" above
belong to the closed-network setup (`docker-compose.yml`): on the droplet they
would start a second, plain-HTTP copy on port 5000, past the firewall, beside
production. Two safety nets are in place. `deploy.sh` writes
`COMPOSE_FILE=docker-compose.prod.yml` into `.env`, so a `docker compose`
command typed there without `-f` means the production stack. And
`sudo ./deploy.sh status` reports a container that should not be there;
`sudo ./deploy.sh restart` removes it.

### What you need first

1. **A droplet** with Ubuntu 24.04. Seven Python processes and Caddy run on
   it: about 330 MB of memory for the four containers after light use (measured
   on a test machine), plus Docker and Ubuntu themselves, and more while the
   image is being built. So 2 GB of memory is a safer choice than the
   smallest size. If you put a DigitalOcean Cloud Firewall on it, allow SSH,
   80 and 443 (TCP) and 443 (UDP) in.
2. **A managed Postgres database** in the same region as the droplet. Add the
   droplet to the cluster's **Trusted sources**. A new cluster with an empty
   list accepts connections from anywhere on the internet, protected by its
   password and TLS only; once a source is listed, only listed sources can
   connect. `deploy.sh` can't see that list, so check it yourself. Copy
   the **Connection string** from its connection details (pick "VPC network"
   first: the host name then starts with `private-`). Use the direct
   connection on port 25060, not a connection pool (port 25061). The smallest
   plan (1 GB) allows 22 connections, and the stack is set up to stay under
   that: it uses up to 20 (`docker-compose.prod.yml` says how to raise it on
   a bigger plan).
3. **Two DNS records** where the domain's DNS is managed, both pointing at
   the droplet's IP address: an `A` record for `tech.carms.app` and one for
   `repairs.carms.app`. At Cloudflare, set both records to "DNS only" (the
   grey cloud): the sites are not made to sit behind Cloudflare's proxy.
4. The Zendesk subdomain, agent email and API token, and the OpenAI API key.

### Deploy

A private repository needs read access set up on the droplet first (for
example a read-only deploy key), and the same user runs `git pull` for every
later update.

On the droplet:

```bash
git clone <address of this repo> repair-portal
cd repair-portal
sudo bash deploy.sh
```

(`sudo ./deploy.sh` is the same thing; the script's own hints show the form
that works on your copy. The examples below use `sudo ./deploy.sh`.)

It asks for what it needs (the two addresses, the database connection string,
the Zendesk and OpenAI details, a password for Settings) and saves the answers
in `.env`, which only root can read. Then, in order, it:

1. installs Docker and Compose v2 if they're missing;
2. turns on the firewall (SSH, 80 and 443 only) and fail2ban for SSH. A `ufw`
   firewall that is already on keeps its own rules and defaults: the script
   only opens 80 and 443 in it (and SSH, if it has no rule for SSH yet);
3. builds `.env`: it never changes a value that is already there, and on a
   later run only asks for what is missing. Customer intake emails are always
   written as off (see "Customer intake emails" below);
4. checks that both names point at this droplet, and stops with the exact
   records to create if they don't (Let's Encrypt limits failed attempts);
5. checks that ports 80 and 443 are free (a running demo has to be stopped
   first: `sudo ./run_demo.sh stop`);
6. builds the image, and fetches the newest Caddy 2.x, so the part that
   faces the internet gets its fixes with every run. Caddy only patches its
   newest version line, so `docker-compose.prod.yml` names `image: caddy:2`
   rather than one fixed line;
7. checks that the database answers, and that Zendesk accepts the email and
   API token (a refusal there is a warning, and the run goes on);
8. runs the database migrations, once;
9. creates the first site login if there is none (it asks for the username,
   name and password);
10. starts the staff site, the intake form and the delivery checker, and
    checks the locks straight at them: without a login the staff portal must
    send a visitor to `/login`, and the form site must answer 404 for
    `/queue`, `/login` and `/admin/`;
11. only then starts Caddy, waits for both sites and checks the same locks
    from outside. If a staff page is open, Caddy is stopped (or never
    started), so nothing is reachable, and the script says so loudly;
12. prints both addresses and what to do next.

Nothing has to be typed if the values are given up front (put them after
`sudo`); `--yes` never asks and stops with a list of what is missing. A
password or key given this way stays in the shell's history and in the
system log that `sudo` keeps, so for a one-off setup it is better to leave
the secrets out and type them when asked (they are not shown):

```bash
sudo DATABASE_URL='postgresql://…' ZENDESK_SUBDOMAIN=yourcompany ZENDESK_EMAIL=agent@yourcompany.com \
     ZENDESK_API_TOKEN=… OPENAI_API_KEY=… FIRST_USER=you@yourcompany.com FIRST_USER_PASSWORD='…' \
     ./deploy.sh --yes
```

Other names than `tech.carms.app` and `repairs.carms.app`: answer the first
two questions, or give `TECH_DOMAIN` and `REPAIRS_DOMAIN` the same way.
`sudo ./deploy.sh --help` lists everything.

To change a setting later, edit `.env` (`sudo nano .env`) and run
`sudo ./deploy.sh restart`. (`sudo ./deploy.sh configure` asks again for
anything that is still empty.) A value with a space or one of `$ # ' "` in it
goes in single quotes; the top of `.env.example` has the rules. Three lines
are set by `docker-compose.prod.yml` itself and don't belong in `.env`:
`BEHIND_PROXY`, `PORTAL_PUBLIC_ONLY` and `RUN_MIGRATIONS`. It also forces
`LOGIN_REQUIRED=1`, whatever `.env` says.

### Logins

Everyone opens `https://tech.carms.app` and logs in with their own username
and password; a login lasts 30 days on a device. To post, a tech still picks
their name and types their PIN, exactly as before. The rules are under
"Site logins" above.

```bash
sudo ./deploy.sh create-user                      # add a login (asks for the name and password)
sudo ./deploy.sh users                            # list them
sudo ./deploy.sh manage set-password NAME         # new password; also ends a lockout
sudo ./deploy.sh manage deactivate-user NAME      # switch a login off: signed out everywhere
sudo ./deploy.sh manage activate-user NAME
```

Logins can also be added, changed and switched off in Settings → **Site
logins**, behind the Settings password.

**One person is locked out**: a login pauses for 15 minutes after 8 wrong
passwords in a row. It clears by itself; a new password (Settings → Site
logins, or `manage set-password NAME`) clears it at once.

A login that keeps pausing is being targeted: someone keeps sending wrong
passwords for that username. The failed tries, with the address they come
from, are in `sudo ./deploy.sh logs staff` ("Login failed (wrong) for NAME
from ADDRESS", with "(locked)" in place of "(wrong)" while the login is
paused). Block that address in the droplet's firewall with
`sudo iptables -I DOCKER-USER -s ADDRESS -j DROP` (the same line with `-D` in
place of `-I` takes the block away again, and a reboot clears it). A `ufw`
rule does not do it: `ufw` does not cover the ports Docker publishes, and
that is how both sites are reached. Devices that are already logged in keep
working all the while. If it goes on, replace the login with one whose
username is hard to guess.

**Everyone is locked out** (forgotten passwords, or the only login was
switched off): SSH to the droplet and use the commands above. They work
straight on the database, without logging in to the site. The Settings
password is `ADMIN_PASSWORD` in `.env` (`sudo grep ADMIN_PASSWORD .env`).

### Updating, status, logs

```bash
git pull && sudo ./deploy.sh      # update: rebuilds, migrates, restarts, checks the locks again
sudo ./deploy.sh status           # are both sites up, and are the locks in place?
sudo ./deploy.sh logs             # follow all logs; or: logs staff, logs intake, logs caddy, logs delivery-checker
sudo ./deploy.sh restart          # after editing .env
sudo ./deploy.sh stop             # take both sites down; nothing is deleted
```

There is no access log, on purpose: a customer's intake link carries its
private key in the address. Each container keeps at most 50 MB of logs.

`status` ends with "All good." only when both sites answer, all four
containers are running and healthy, the locks are in place, and no container
of this stack other than Caddy publishes a port. Otherwise it names what is
wrong and what to run. A container of some other program that publishes a
port is named in a warning, but that alone does not stop "All good."

### Good to know

- **After a reboot** of the droplet both sites come back by themselves.
  **After `sudo ./deploy.sh stop`** they stay down, also across a reboot,
  until `sudo ./deploy.sh` is run again.
- **Who logged in.** Successful and failed logins are in
  `sudo ./deploy.sh logs staff`, with the time, the username and the address.
  A username that doesn't exist is written as "an unknown username": people
  sometimes type their password into that box.
- **Logs start empty** after every update and every `restart`: both make new
  containers, and a container's log goes with it. Look at the logs before
  restarting if you need them.
- **Rolling back a bad update.** Check out the commit that worked and run the
  script: `git log --oneline -5`, `git checkout <commit>`, `sudo ./deploy.sh`.
  Caddy is not rolled back: it stays on the newest 2.x. If a new Caddy is
  what broke, hold it at the line before in `docker-compose.prod.yml` (for
  example `image: caddy:2.11`), run the script, and raise it again later.
  Database migrations only go forward: the older code then runs on the newer
  tables. To move forward again: `git checkout main`, `git pull`,
  `sudo ./deploy.sh`.
- **Restoring a database backup** in DigitalOcean makes a new cluster with a
  new connection string. Put it in `.env` as `DATABASE_URL`, add the droplet
  to the new cluster's Trusted sources, then `sudo ./deploy.sh restart`.
- **A safe copy of `.env`.** Only root can read it, so print it on the droplet
  with `sudo cat .env` and paste it into a password manager, or copy it to
  your own computer with
  `scp root@DROPLET-IP:repair-portal/.env repair-portal.env` (when you log in
  as root). Treat the copy like a password: it holds the database password,
  the Zendesk token and the Settings password.
- **Locked out of SSH.** The firewall slows down an address that opens SSH
  connections too fast, and fail2ban bans one for ten minutes after several
  failed logins. Wait ten minutes, or use the droplet's console in the
  DigitalOcean control panel.
- **Changing an address.** After changing `TECH_DOMAIN` or `REPAIRS_DOMAIN` in
  `.env`, change `PORTAL_BASE_URL` and `REPAIR_INTAKE_BASE_URL` to match
  (the script warns when they differ), point the DNS record at the droplet,
  and run `sudo ./deploy.sh`.
- **Certificates** renew by themselves, and nobody emails a warning when one
  doesn't. `sudo ./deploy.sh status` shows a problem only once the site has
  stopped answering, so point an outside uptime check at both addresses.
- **One run at a time.** A second `deploy.sh` (deploy, configure, restart or
  stop) started while one is still going says so and stops.

### Where things live

- **The managed database is the only state.** Repair records, the A&D log,
  the portal's settings and the site logins are all in it, so the backups
  are DigitalOcean's daily backups of the database cluster. The droplet can
  be thrown away and rebuilt with `deploy.sh`; keep a copy of `.env`
  somewhere safe to make that quick.
- **Certificates** are in the Docker volume `repair-portal_caddy_data` on the
  droplet. They survive restarts, updates and `stop`. If the volume is lost,
  Caddy simply gets new ones.
- **Passwords, keys and addresses** are in `.env` in the repo folder on the
  droplet (not in git; only root can read it).
- Photos and files are in Zendesk, not on the droplet.

### Customer intake emails

`deploy.sh` always writes `REPAIR_INTAKE_ENABLED=0` into a new `.env`, and
never asks about it: the form site is up, but no customer is emailed a link
yet. Go through the [go-live checklist](#go-live-checklist) with a live test
ticket first, then set `REPAIR_INTAKE_ENABLED=1` in `.env` yourself and run
`sudo ./deploy.sh restart`.

## Tests

```powershell
$env:TEST_DATABASE_URL = "postgresql://postgres:portal_dev@localhost:5433/portal_test"
venv\Scripts\python -m pytest tests\
```

Zendesk is faked. The database tests need `TEST_DATABASE_URL` pointing at an
**empty throwaway** database: it is wiped and migrated at the start of the run.
Without it, only the database-free tests run.

`tests/conftest.py` holds the shared setup (the fake Zendesk, the test
database, the fixtures); it switches the site login off for the portal tests
in `tests/test_portal.py`, and `tests/test_login.py` switches it on test by
test for the login, Settings → Site logins, `manage.py` and the proxy
settings.

## Updating the Python packages

`requirements.txt` pins every package the app runs on to an exact version,
so the droplet builds the same thing that was tested, whenever it is built.
It is made from `requirements.in`, the short list of packages the app uses
directly. Nothing moves to a newer version by itself: that only happens when
you rebuild `requirements.txt`, on your own computer, with Docker running.

Move everything to the newest versions:

```powershell
docker run --rm -v "${PWD}:/src" -w /src python:3.12-slim sh -c "pip install -q --root-user-action=ignore -r requirements.in && pip freeze -r requirements.in > requirements.txt"
```

Or move one package and leave the rest alone (here `openai`):

```powershell
docker run --rm -v "${PWD}:/src" -w /src python:3.12-slim sh -c "pip install -q --root-user-action=ignore -r requirements.txt && pip install -q --root-user-action=ignore -U openai && pip freeze -r requirements.in > requirements.txt"
```

Then look at what changed (`git diff requirements.txt`), install it
(`venv\Scripts\pip install -r requirements.txt`), run the tests, and only
then commit and deploy. A new package goes into `requirements.in` first.

The Python image itself (`python:3.12-slim` in the `Dockerfile`) is not
pinned to an exact release. The droplet keeps the copy it fetched for its
first build; `deploy.sh` does not fetch a newer one.

## History

This app once contained a full RTM workflow tracker (branch `rtm-tracker`
era). It was replaced by the scan portal, and then by this repair queue, which
keeps Zendesk as the customer-facing system. Migrations `001`–`003` are kept so
existing databases stay consistent; the old `rtm` schema is left untouched.
