#!/bin/sh
# Container start: run the migrations, then serve the app with gunicorn.
#
# Optional settings (from the environment):
#   RUN_MIGRATIONS    0/false/no/off skips the migrations. For a second copy of
#                     the app on the same database (the intake form in
#                     docker-compose.prod.yml), so only one container runs them.
#   GUNICORN_WORKERS  worker processes (default 2)
#   GUNICORN_THREADS  threads per worker (default 4)
#
# No gunicorn access log on purpose: customer intake links carry their private
# key in the URL, and it must never be written to a log.
set -e

# A command after the image name runs instead of the app, e.g.
#   docker compose run --rm zendesk-ticket-print python manage.py list-users
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

case "$(printf '%s' "${RUN_MIGRATIONS:-1}" | tr '[:upper:]' '[:lower:]')" in
    0 | false | no | off) run_migrations=0 ;;
    *) run_migrations=1 ;;
esac

if [ "$run_migrations" = 0 ]; then
    echo "RUN_MIGRATIONS is off; skipping database migrations (another container runs them)."
elif [ -n "$DATABASE_URL" ] || [ -n "$RTM_DATABASE_URL" ]; then
    echo "Running database migrations..."
    python migrations/migrate.py
    # One hint for an install where nobody can log in (for example right after
    # the update that brought site logins): every page is then the login page,
    # and nothing on it can say why. Only here, in the copy that runs the
    # migrations, so a second copy does not repeat it. It must never keep the
    # app from starting: a count that fails prints nothing and is ignored.
    # "user-count" is the number of logins switched on, "user-count --all" of
    # every login: logins that exist but are all switched off get their own
    # line, because making a new one is then the wrong advice.
    case "$(printf '%s' "${LOGIN_REQUIRED:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')" in
        0 | false | no | off) ;;
        *)
            login_count="$(python manage.py user-count 2>/dev/null || true)"
            if [ "$login_count" = "0" ]; then
                all_count="$(python manage.py user-count --all 2>/dev/null || true)"
                case "$all_count" in
                    "" | 0 | *[!0-9]*)
                        echo "NOTE: no site login exists yet, so every page will ask for one. Create it in this container with: python manage.py create-user  (see \"Site logins\" in the README). Or set LOGIN_REQUIRED=0 on a closed network." ;;
                    *)
                        echo "NOTE: every site login is switched off ($all_count in all), so nobody can log in. Switch one back on in this container with: python manage.py activate-user NAME  (python manage.py list-users shows them; see \"Site logins\" in the README)." ;;
                esac
            fi ;;
    esac
else
    echo "WARNING: DATABASE_URL not set; skipping migrations (scan portal quick actions disabled)." >&2
fi

# IO-bound workload (Zendesk + OpenAI + DB calls); generous timeout for long tickets
exec gunicorn --bind 0.0.0.0:5000 \
    --workers "${GUNICORN_WORKERS:-2}" --threads "${GUNICORN_THREADS:-4}" \
    --timeout 120 app:app
