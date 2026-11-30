#!/usr/bin/env bash
# Put the repair portal into PRODUCTION on one Ubuntu server (a DigitalOcean
# droplet) with a DigitalOcean managed Postgres database:
#
#   https://tech.carms.app      the staff portal (everyone logs in first)
#   https://repairs.carms.app   the customer repair-intake form, and nothing else
#
# Run it from the cloned repo. It is safe to run again and again: after
# "git pull" it is also the update command. ("sudo bash deploy.sh ..." is the
# same thing, and also works if the file has lost its "executable" mark.)
#
#   sudo ./deploy.sh                  set up or update everything, then check it
#   sudo ./deploy.sh configure        only build or top up .env (asks for what is missing)
#   sudo ./deploy.sh status           are both sites up, and are the locks in place?
#   sudo ./deploy.sh logs [SERVICE]   follow the logs (caddy, staff, intake, delivery-checker)
#   sudo ./deploy.sh restart          restart everything (picks up a hand-edited .env)
#   sudo ./deploy.sh stop             take both sites down (certificates and data are kept)
#   sudo ./deploy.sh create-user      add a site login (asks for the name and password)
#   sudo ./deploy.sh users            list the site logins
#   sudo ./deploy.sh manage ARGS...   run "python manage.py ARGS...", for example
#                                     manage set-password NAME, manage deactivate-user NAME
#
# Options (before the command):
#   --yes, -y           never ask; stop with a list of what is missing instead
#   --skip-dns-check    go on even if the two names don't point at this server
#
# Everything it asks for can be given up front instead of typed (put it AFTER sudo):
#   sudo TECH_DOMAIN=tech.example.com REPAIRS_DOMAIN=repairs.example.com ./deploy.sh
# These are read: TECH_DOMAIN, REPAIRS_DOMAIN, ACME_EMAIL, DATABASE_URL,
# ZENDESK_SUBDOMAIN, ZENDESK_EMAIL, ZENDESK_API_TOKEN, OPENAI_API_KEY,
# ADMIN_PASSWORD, and for the first site login FIRST_USER, FIRST_USER_NAME
# and FIRST_USER_PASSWORD.
# (A secret typed on the command line stays in the shell's history, shows in
# the process list while this runs, and sudo writes it to the system log.
# Leave it out to be asked for it instead: what you type is not shown.)
# A value that is already in .env is never replaced: edit .env to change it,
# then run "sudo ./deploy.sh restart".
#
# What a full run does, in order:
#    1. installs Docker, Compose v2 and buildx if missing (apt)
#    2. firewall (ufw): deny incoming except SSH, 80 and 443; fail2ban for SSH.
#       A firewall that is already on keeps its own rules and defaults: only
#       80 and 443 are opened in it (and SSH, if it has no rule for it yet)
#    3. builds .env (only root can read it), asking only for what is missing
#    4. checks both names point at this server, so Let's Encrypt isn't asked in vain
#    5. checks ports 80 and 443 are free
#    6. builds the image, and fetches the newest Caddy 2.x named in
#       docker-compose.prod.yml (image: caddy:2)
#    7. checks the database answers, and that Zendesk takes the email and
#       token (Zendesk: a warning only)
#    8. runs the database migrations, once
#    9. creates the first site login if there is none
#   10. starts the staff site, the intake form and the delivery checker, and
#       checks the locks straight at them: the staff site must send a visitor
#       who is not logged in to /login, and the form site must answer 404 for
#       every staff page
#   11. only then starts Caddy (HTTPS), waits for both sites and checks the
#       locks again from outside. If a staff page is open, it stops Caddy.
#   12. prints the addresses and what to do next
#
# deploy, configure, restart and stop never run two at a time: a second one
# started while the first is still going says so and stops.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi   # "sh deploy.sh" works too
set -euo pipefail
cd "$(dirname "$0")"

export LC_ALL=C                                            # the checks below match plain bytes, in any locale
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a   # no hidden apt prompts

ENV_FILE=".env"
ENV_TEMPLATE=".env.example"
STACK_FILE="docker-compose.prod.yml"
PROJECT="repair-portal"       # the same name as in docker-compose.prod.yml
SCRIPT="$(basename "$0")"
SELF="./$SCRIPT"              # how to run it again from this folder, for the hints
[ -x "$SCRIPT" ] || SELF="bash $SCRIPT"   # a copy without the "executable" mark: hint the form that works
DEFAULT_TECH_DOMAIN="tech.carms.app"
DEFAULT_REPAIRS_DOMAIN="repairs.carms.app"
SERVICES="caddy staff intake delivery-checker"

say() { printf '%s\n' "$*"; }
tell() { printf '%s\n' "$*" >&2; }   # goes with a question: same stream as the prompts
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
show_help() { awk 'NR == 1 { next } !/^#/ { exit } { print }' "$SCRIPT"; }

ENV_TMP=""
cleanup() { if [ -n "$ENV_TMP" ]; then rm -f -- "$ENV_TMP"; fi; }
trap cleanup EXIT

# ---------------------------------------------------------------- arguments
CMD="deploy"
ASSUME_YES=0
SKIP_DNS=0
ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        deploy | configure | status | restart | stop | users) CMD="$1" ;;
        logs | create-user | manage)   # everything after these belongs to the command
            CMD="$1"
            shift
            ARGS=("$@")
            break ;;
        -y | --yes | --non-interactive) ASSUME_YES=1 ;;
        --skip-dns-check) SKIP_DNS=1 ;;
        -h | --help) show_help; exit 0 ;;
        *) die "Unknown option: $1 (try --help)" ;;
    esac
    shift
done
[ "$(id -u)" -eq 0 ] || die "Run with sudo: sudo $SELF $CMD"
for f in "$STACK_FILE" "$ENV_TEMPLATE" Caddyfile Dockerfile; do
    [ -f "$f" ] || die "$f is missing. Run this from the cloned repo folder."
done

# One at a time. Two runs at once would both top up .env, and each would make
# up its own Settings password, of which only one is kept. Only the commands
# that change something take the lock. Never logs (it follows the logs until
# Ctrl-C and would keep every deploy out for as long as someone watches), and
# never status, users, create-user or manage. The lock is gone when this
# script ends; apt and docker compose are started without it (9>&-), so the
# script is the only holder and "kill" of its process number frees the lock.
# The lock file names that process, for a run whose window has gone.
case "$CMD" in
    deploy | configure | restart | stop)
        if command -v flock >/dev/null 2>&1 && [ -d /run/lock ]; then
            lock="/run/lock/$PROJECT-deploy.lock"
            exec 9<>"$lock"   # <> keeps what is in it: the line of the run that holds it
            if ! flock -n 9; then
                holder="$(head -n 1 "$lock" 2>/dev/null || true)"
                pid="${holder%% *}"
                since="$(printf '%s' "${holder#* }" | tr -cd '0-9: -')"
                case "$pid" in '' | *[!0-9]*) pid="" ;; esac
                tell "ERROR: $SCRIPT is already running on this server${pid:+ (process $pid, started $since)}, maybe in another window."
                tell "Wait until it has finished, then run this again."
                if [ -n "$pid" ]; then
                    tell "If its window is gone (the connection dropped), stop it with: sudo kill $pid"
                    tell "and then run this again. To see it first: ps -p $pid -o pid,lstart,args"
                fi
                if [ "$CMD" = stop ]; then
                    tell "To take both sites off the internet right now without waiting: sudo docker stop $PROJECT-caddy-1"
                fi
                exit 1
            fi
            printf '%s %s\n' "$$" "$(date '+%F %H:%M')" >"$lock"
        fi ;;
esac

# Settings given in front of the command. They are taken out of the environment
# right away: Docker Compose would otherwise prefer them over .env, and .env is
# the one place the running sites are configured from.
declare -A GIVEN=()
for key in TECH_DOMAIN REPAIRS_DOMAIN ACME_EMAIL DATABASE_URL ZENDESK_SUBDOMAIN ZENDESK_EMAIL \
    ZENDESK_API_TOKEN OPENAI_API_KEY ADMIN_PASSWORD REPAIR_INTAKE_ENABLED \
    FIRST_USER FIRST_USER_NAME FIRST_USER_PASSWORD; do
    if [ -n "${!key:-}" ]; then GIVEN[$key]="${!key}"; fi
    unset "$key"
done
unset STAFF_DB_POOL_MAX INTAKE_DB_POOL_MAX CHECKER_DB_POOL_MAX CADDYFILE_SUM
given() { printf '%s' "${GIVEN[$1]:-}"; }

# ---------------------------------------------------------------- .env: read and write, never execute
# The same file is read by Docker Compose (env_file and ${VAR} in the compose
# file), by python-dotenv (when the app runs outside Docker) and by this
# script. Tested against all three (Compose 2.40 and 5.7, python-dotenv 1.2):
#   - plain values (letters, digits and _ . , : / @ % + = ? & -) are written bare;
#   - anything else goes in single quotes, with \' for a quote. All three
#     readers then see exactly what was typed: no $VAR expansion, no "#"
#     comments, spaces kept;
#   - three things the format can't carry are refused: a line break or other
#     control character; a backslash (inside quotes Compose keeps "\\" as two
#     and python-dotenv makes it one, and neither takes one before the closing
#     quote); and "${" (python-dotenv fills in ${NAME} even inside single quotes).

trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

env_raw() {  # KEY -> the text after "=" on the last line that sets KEY ("" if none)
    local key="$1" line raw="" re
    [ -f "$ENV_FILE" ] || return 0
    re="^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=(.*)\$"
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        if [[ "$line" =~ $re ]]; then raw="${BASH_REMATCH[2]}"; fi
    done <"$ENV_FILE"
    printf '%s' "$raw"
}

env_decode() {  # the text after "=" -> the value, the way Compose and python-dotenv read it
    local raw out="" c next quote i n
    raw="$(trim "$1")"
    quote="${raw:0:1}"
    if [ "$quote" = "'" ] || [ "$quote" = '"' ]; then
        n=${#raw}
        i=1
        while [ "$i" -lt "$n" ]; do
            c="${raw:i:1}"
            next="${raw:i+1:1}"
            if [ "$c" = "\\" ] && [ "$next" = "$quote" ]; then   # \' inside '...' is a quote
                out+="$next"
                i=$((i + 2))
                continue
            fi
            if [ "$c" = "$quote" ]; then break; fi
            out+="$c"
            i=$((i + 1))
        done
    else
        out="${raw%%[[:space:]]#*}"   # a "#" after a space starts a comment
        out="$(trim "$out")"
    fi
    printf '%s' "$out"
}

# Placeholders from older copies of .env.example count as "not set".
is_placeholder() {
    case "$1=$2" in
        ZENDESK_SUBDOMAIN=yourcompany | ZENDESK_EMAIL=agent@yourcompany.com) return 0 ;;
        ZENDESK_API_TOKEN=your-zendesk-api-token | OPENAI_API_KEY=sk-...) return 0 ;;
        "DATABASE_URL=postgresql://user:pass@host:25060/db?sslmode=require") return 0 ;;
    esac
    return 1
}

env_get() {  # KEY -> its value in .env ("" when unset, empty or a placeholder)
    local value
    value="$(env_decode "$(env_raw "$1")")"
    if is_placeholder "$1" "$value"; then value=""; fi
    printf '%s' "$value"
}

env_has() {  # KEY -> true when a line of .env sets it, even to nothing
    [ -f "$ENV_FILE" ] && grep -qE "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$ENV_FILE"
}

env_problem() {  # VALUE -> why .env can't carry it ("" when it can)
    local value="$1"
    # shellcheck disable=SC2016  # a literal "${" is meant here, not an expansion
    case "$value" in
        *$'\n'* | *$'\r'*) printf 'it has a line break in it'; return ;;
        *\\*) printf 'it has a backslash in it, which the programs that read the file do not agree on'; return ;;
        *'${'*) printf 'it has the two characters ${ together, which the .env format would try to fill in'; return ;;
    esac
    if [[ "$value" =~ [[:cntrl:]] ]]; then printf 'it has a control character (such as a tab) in it'; fi
}

env_encode() {  # VALUE -> the text to write after "KEY="
    local value="$1" plain='^[A-Za-z0-9_.,:/@%+=?&-]*$'
    if [[ "$value" =~ $plain ]]; then
        printf '%s' "$value"
        return
    fi
    value="${value//\'/\\\'}"   # ' -> \'   (a backslash of its own never gets here: env_problem refuses it)
    printf "'%s'" "$value"
}

env_set() {  # KEY VALUE: replace the (last) line that sets KEY, or add one. Every other line stays as it is.
    local key="$1" value="$2" line re new problem n=0 last=0
    problem="$(env_problem "$value")"
    [ -z "$problem" ] || die "$key can't be saved in $ENV_FILE: $problem."
    new="$key=$(env_encode "$value")"
    re="^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*="
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        if [[ "$line" =~ $re ]]; then last=$n; fi
    done <"$ENV_FILE"
    ENV_TMP="$(mktemp "$ENV_FILE.tmp.XXXXXX")"   # same folder: the swap below is one step; mktemp makes it mode 600
    n=0
    {
        while IFS= read -r line || [ -n "$line" ]; do
            n=$((n + 1))
            if [ "$n" -eq "$last" ]; then printf '%s\n' "$new"; else printf '%s\n' "$line"; fi
        done <"$ENV_FILE"
        if [ "$last" -eq 0 ]; then printf '%s\n' "$new"; fi
    } >"$ENV_TMP"
    chmod 600 "$ENV_TMP"
    mv -f -- "$ENV_TMP" "$ENV_FILE"
    ENV_TMP=""
}

# ---------------------------------------------------------------- asking
ANSWER=""
ask() {  # PROMPT -> one typed line in ANSWER (trimmed). Returns 1 when there is no more input.
    printf '%s' "$1" >&2
    ANSWER=""
    if ! IFS= read -r ANSWER && [ -z "$ANSWER" ]; then echo >&2; return 1; fi
    ANSWER="$(trim "${ANSWER%$'\r'}")"
}
ask_hidden() {  # the same without showing what is typed, and without trimming (a password may end in a space)
    printf '%s' "$1" >&2
    ANSWER=""
    if ! IFS= read -r -s ANSWER && [ -z "$ANSWER" ]; then echo >&2; return 1; fi
    echo >&2
    ANSWER="${ANSWER%$'\r'}"
}
no_answer() { die "No answer for $1 (the input ended). Give it in front of the command, for example: sudo $1=... $SELF"; }
random_text() { tr -dc "$1" </dev/urandom | head -c "$2" || true; }   # ALPHABET LENGTH

# Each check_* takes what was typed, puts the cleaned-up value in CLEAN and
# returns 0, or puts the reason in WHY and returns 1.
CLEAN=""
WHY=""
check_domain() {
    local d
    d="$(trim "$1")"
    d="${d#http://}"; d="${d#https://}"; d="${d%%/*}"; d="${d%.}"; d="${d,,}"
    if [[ "$d" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$ ]]; then CLEAN="$d"; return 0; fi
    WHY="That doesn't look like a domain name (for example $DEFAULT_TECH_DOMAIN)."
    return 1
}
check_email() {
    CLEAN="$(trim "$1")"
    if [[ "$CLEAN" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]]; then return 0; fi
    WHY="That doesn't look like an email address."
    return 1
}
check_database_url() {
    CLEAN="$(trim "$1")"
    if ! [[ "$CLEAN" =~ ^postgres(ql)?://[^[:space:]]+$ ]]; then
        WHY="It must start with postgresql:// and have no spaces. In DigitalOcean it is the database cluster's 'Connection string' (under Connection details)."
        return 1
    fi
    if [[ "$CLEAN" =~ :\*+@ ]]; then
        WHY="The password in that connection string is hidden (***). Press 'show' or use the Copy button in DigitalOcean, then paste again."
        return 1
    fi
    return 0
}
warn_database_url() {  # problems that are worth a warning but may be on purpose
    local has_sslmode='[?&]sslmode=' pool_port=':25061([/?#]|$)' warned=0
    if ! [[ "$1" =~ $has_sslmode ]]; then
        warn "DATABASE_URL has no sslmode. A DigitalOcean database needs ?sslmode=require at the end."
        warned=1
    fi
    if [[ "$1" =~ $pool_port ]]; then
        warn "DATABASE_URL uses port 25061, DigitalOcean's connection POOL. Use the direct connection string"
        warn "(port 25060) instead: the app uses session advisory locks and server-side prepared statements,"
        warn "and neither works through the pool."
        warned=1
    fi
    if [ "$warned" = 1 ]; then
        # A value that is in .env is never asked for again, so say where to change it.
        warn "To correct it: edit the DATABASE_URL line in $ENV_FILE (sudo nano $ENV_FILE), then run this again."
    fi
}
check_subdomain() {
    local s
    s="$(trim "$1")"
    s="${s#http://}"; s="${s#https://}"; s="${s%%/*}"; s="${s%%.zendesk.com*}"; s="${s,,}"
    if [[ "$s" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then CLEAN="$s"; return 0; fi
    WHY="Type just the first part of your Zendesk address: for https://yourcompany.zendesk.com that is yourcompany."
    return 1
}
check_zendesk_email() { check_email "${1%/token}"; }   # the app adds "/token" itself
check_token() {
    CLEAN="$(trim "$1")"
    if [[ "$CLEAN" =~ ^[^[:space:]]+$ ]]; then return 0; fi
    WHY="It can't be empty or contain spaces."
    return 1
}
check_admin_password() {
    CLEAN="$1"
    if [ "${#CLEAN}" -ge 12 ]; then return 0; fi
    WHY="Use at least 12 characters: the Settings pages are on the internet now."
    return 1
}

# setting KEY CHECK HIDDEN PROMPT [DEFAULT]: make sure KEY has a value in .env.
# Order: what .env already has (kept, always), what was given in front of the
# command, the default with --yes, else ask until the answer passes CHECK.
# The value ends up in VALUE.
VALUE=""
setting() {
    local key="$1" check="$2" hidden="$3" prompt="$4" default="${5:-}" shown problem
    VALUE="$(env_get "$key")"
    if [ -n "$VALUE" ]; then return 0; fi
    if [ -n "$(given "$key")" ]; then
        "$check" "$(given "$key")" || die "$key (given in front of the command): $WHY"
        say "Using the $key given in front of the command."
    elif [ "$ASSUME_YES" = 1 ]; then
        [ -n "$default" ] || die "$key is missing."   # the list of what is missing was checked before; just in case
        "$check" "$default" || die "$key: $WHY"
    else
        shown="$prompt"
        if [ -n "$default" ]; then shown="$prompt [$default]"; fi
        while true; do
            if [ "$hidden" = 1 ]; then
                ask_hidden "$shown: " || no_answer "$key"
            else
                ask "$shown: " || no_answer "$key"
            fi
            if [ -z "$ANSWER" ]; then ANSWER="$default"; fi
            if ! "$check" "$ANSWER"; then tell "  $WHY"; continue; fi
            problem="$(env_problem "$CLEAN")"
            if [ -n "$problem" ]; then tell "  That can't be saved in $ENV_FILE: $problem."; continue; fi
            break
        done
    fi
    env_set "$key" "$CLEAN"
    VALUE="$CLEAN"
}

# ---------------------------------------------------------------- step 3: build .env
GENERATED_ADMIN_PASSWORD=""
REQUIRED_KEYS="DATABASE_URL ZENDESK_SUBDOMAIN ZENDESK_EMAIL ZENDESK_API_TOKEN"   # no default, can't be made up

# Checks of a .env that was edited by hand. They run when .env is built or
# topped up, and again before "restart". Each one only warns or stops: none
# of them changes the file.
warn_admin_password() {
    local pw
    pw="$(env_get ADMIN_PASSWORD)"
    if [ -z "$pw" ]; then
        warn "ADMIN_PASSWORD is empty in $ENV_FILE: the Settings pages are open to everyone who can log in."
        warn "Set one (sudo $SELF configure asks for it, or makes one up), then run: sudo $SELF restart"
    elif [ "${#pw}" -lt 12 ]; then
        warn "ADMIN_PASSWORD in $ENV_FILE is shorter than 12 characters, and the Settings pages are on the internet now."
        warn "Pick a longer one: edit $ENV_FILE, then sudo $SELF restart."
    fi
}
warn_base_urls() {  # the two addresses the app prints and emails should be the two sites (needs load_settings)
    local key base want
    for key in PORTAL_BASE_URL REPAIR_INTAKE_BASE_URL; do
        if [ "$key" = PORTAL_BASE_URL ]; then want="https://$TECH_DOMAIN_VALUE"; else want="https://$REPAIRS_DOMAIN_VALUE"; fi
        base="$(env_get "$key")"
        if [ -n "$base" ] && [ "${base%/}" != "$want" ]; then
            warn "$key in $ENV_FILE is $base, not $want. It is left as it is; edit $ENV_FILE if that is a mistake."
        fi
    done
}
# A value with a space in it belongs in single quotes. Without them, every
# program that reads .env stops at a "#" that follows a space and takes the
# rest of the line as a note: "ADMIN_PASSWORD=my new #1 password" is read as
# "my new", and nothing says so. The value itself is never printed here.
warn_unquoted_values() {
    local line key raw n=0
    local setting_line='^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$'
    local note='[[:space:]]#' space='[[:space:]]'
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line="${line%$'\r'}"
        [[ "$line" =~ $setting_line ]] || continue
        key="${BASH_REMATCH[2]}"
        raw="$(trim "${BASH_REMATCH[3]}")"
        case "$raw" in "'"* | '"'*) continue ;; esac
        if [[ "$raw" =~ $note ]]; then
            warn "$key in $ENV_FILE (line $n) has a # after a space and no quotes: the value is cut off before that #,"
            warn "and the rest is read as a note. If the # is part of the value, put the whole value in single quotes."
        elif [[ "$raw" =~ $space ]]; then
            warn "$key in $ENV_FILE (line $n) has a space in it and no quotes. Put the value in single quotes:"
            warn "that is the rule for this file, and without them a # after a space would cut the value off."
        fi
    done <"$ENV_FILE"
}
require_settings() {  # the four settings nothing works without: stop and name the empty ones
    local key missing=""
    for key in $REQUIRED_KEYS; do
        if [ -z "$(env_get "$key")" ]; then missing+=" $key"; fi
    done
    [ -z "$missing" ] || die "Empty in $ENV_FILE:$missing. Nothing was changed. Fill it in (sudo nano $ENV_FILE, or sudo $SELF configure asks for it), then run this again."
}
stop_if_missing() {  # with --yes nobody is asked, so say everything that is missing in one go, before any work
    local key missing=()
    [ "$ASSUME_YES" = 1 ] || return 0
    for key in $REQUIRED_KEYS; do
        if [ -z "$(env_get "$key")" ] && [ -z "$(given "$key")" ]; then missing+=("$key"); fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        printf 'ERROR: these settings are missing, and with --yes nobody is asked:\n' >&2
        for key in "${missing[@]}"; do
            case "$key" in
                DATABASE_URL) printf '  DATABASE_URL        the managed database connection string (postgresql://...:25060/...?sslmode=require)\n' >&2 ;;
                ZENDESK_SUBDOMAIN) printf '  ZENDESK_SUBDOMAIN   yourcompany for https://yourcompany.zendesk.com\n' >&2 ;;
                ZENDESK_EMAIL) printf '  ZENDESK_EMAIL       email of the agent the API token belongs to\n' >&2 ;;
                ZENDESK_API_TOKEN) printf '  ZENDESK_API_TOKEN   Zendesk Admin Center > Apps and integrations > APIs > Zendesk API\n' >&2 ;;
            esac
        done
        printf 'Give them in front of the command (sudo %s=... %s --yes), add them to %s,\nor run without --yes to be asked. Nothing was changed.\n' \
            "${missing[0]}" "$SELF" "$ENV_FILE" >&2
        exit 1
    fi
}

configure() {
    local key first_time=0 again want

    stop_if_missing
    for key in $REQUIRED_KEYS; do
        if [ -z "$(env_get "$key")" ]; then first_time=1; fi   # a first run, or one that was cut short
    done
    if [ ! -f "$ENV_FILE" ]; then
        (umask 077 && cp "$ENV_TEMPLATE" "$ENV_FILE")
        first_time=1
        say "Created $ENV_FILE from $ENV_TEMPLATE."
    fi
    chmod 600 "$ENV_FILE"   # secrets inside: only root reads it
    for key in "${!GIVEN[@]}"; do
        if [ -n "$(env_get "$key")" ] && [ "$(env_get "$key")" != "${GIVEN[$key]}" ]; then
            say "$key is already set in $ENV_FILE: keeping that, not the one given in front of the command. (Edit $ENV_FILE to change it.)"
        fi
    done
    if [ "$CMD" = configure ]; then first_time=1; fi   # "configure" asks the optional questions again

    # -- Sites and HTTPS
    setting TECH_DOMAIN check_domain 0 "Address of the staff portal" "$DEFAULT_TECH_DOMAIN"
    setting REPAIRS_DOMAIN check_domain 0 "Address of the customer intake form" "$DEFAULT_REPAIRS_DOMAIN"
    load_settings

    if [ -z "$(env_get ACME_EMAIL)" ]; then
        if [ -n "$(given ACME_EMAIL)" ]; then
            setting ACME_EMAIL check_email 0 ""
        elif [ "$ASSUME_YES" = 0 ] && [ "$first_time" = 1 ]; then
            # Let's Encrypt stopped emailing expiry warnings (June 2025), so
            # the address is only the contact of the certificate account.
            tell "Let's Encrypt no longer emails a warning before a certificate runs out. To notice a"
            tell "certificate problem, point an outside uptime check at the two addresses."
            while true; do
                ask "Contact email for the certificate account at Let's Encrypt (optional, Enter to skip): " || break
                if [ -z "$ANSWER" ]; then break; fi
                if check_email "$ANSWER"; then env_set ACME_EMAIL "$CLEAN"; break; fi
                tell "  $WHY"
            done
        fi
    else
        check_email "$(env_get ACME_EMAIL)" || die "ACME_EMAIL in $ENV_FILE doesn't look like an email address. Fix it or leave it empty."
    fi

    # -- Database
    # Hidden like the other secrets: the connection string carries the database password.
    setting DATABASE_URL check_database_url 1 "Database connection string (postgresql://...; not shown as you paste it)"
    warn_database_url "$VALUE"

    # -- Zendesk
    setting ZENDESK_SUBDOMAIN check_subdomain 0 "Zendesk subdomain (yourcompany for https://yourcompany.zendesk.com)"
    setting ZENDESK_EMAIL check_zendesk_email 0 "Email of the Zendesk agent the API token belongs to"
    setting ZENDESK_API_TOKEN check_token 1 "Zendesk API token (not shown as you type)"

    # -- OpenAI (optional)
    if [ -z "$(env_get OPENAI_API_KEY)" ]; then
        if [ -n "$(given OPENAI_API_KEY)" ]; then
            setting OPENAI_API_KEY check_token 1 ""
        elif [ "$ASSUME_YES" = 0 ] && [ "$first_time" = 1 ]; then
            while true; do
                ask_hidden "OpenAI API key (not shown as you type; Enter to skip): " || break
                if [ -z "$ANSWER" ]; then break; fi
                if check_token "$ANSWER" && [ -z "$(env_problem "$CLEAN")" ]; then env_set OPENAI_API_KEY "$CLEAN"; break; fi
                tell "  That doesn't look like an API key."
            done
        fi
        if [ -z "$(env_get OPENAI_API_KEY)" ]; then
            warn "OPENAI_API_KEY is empty: the printed one-page summary will not work until it is set"
            warn "(sudo $SELF configure, or edit $ENV_FILE and run sudo $SELF restart)."
        fi
    fi

    # -- Settings password. Blank would leave /admin/ open, so there is always one.
    if [ -z "$(env_get ADMIN_PASSWORD)" ]; then
        if [ -n "$(given ADMIN_PASSWORD)" ]; then
            setting ADMIN_PASSWORD check_admin_password 1 ""
        else
            CLEAN=""
            while [ "$ASSUME_YES" = 0 ]; do
                ask_hidden "Password for the Settings pages (12 characters or more; Enter to generate one): " || break
                if [ -z "$ANSWER" ]; then break; fi
                # CLEAN is emptied on every refusal: a refused password must never be
                # the one that gets saved when the next answer is Enter ("generate one").
                if ! check_admin_password "$ANSWER"; then tell "  $WHY"; CLEAN=""; continue; fi
                if [ -n "$(env_problem "$CLEAN")" ]; then tell "  That can't be saved in $ENV_FILE: $(env_problem "$CLEAN")."; CLEAN=""; continue; fi
                again="$CLEAN"
                ask_hidden "Again: " || no_answer ADMIN_PASSWORD
                if [ "$ANSWER" = "$again" ]; then break; fi
                tell "  The two don't match. Try again."
                CLEAN=""
            done
            if [ -z "$CLEAN" ]; then
                CLEAN="$(random_text 'A-HJ-NP-Za-km-z2-9' 20)"
                [ "${#CLEAN}" -eq 20 ] || die "Couldn't generate a password (no /dev/urandom?). Set ADMIN_PASSWORD yourself."
                GENERATED_ADMIN_PASSWORD="$CLEAN"
            fi
            env_set ADMIN_PASSWORD "$CLEAN"
        fi
    else
        warn_admin_password
    fi
    if [ -n "$GENERATED_ADMIN_PASSWORD" ]; then
        say ""
        say "Password for the Settings pages (generated; shown only this once):"
        say "    $GENERATED_ADMIN_PASSWORD"
        say "It is saved in $ENV_FILE as ADMIN_PASSWORD (only root can read that file)."
        say ""
    fi

    # -- Session signing key
    if [ -z "$(env_get FLASK_SECRET_KEY)" ]; then
        CLEAN="$(random_text 'A-Za-z0-9' 48)"
        [ "${#CLEAN}" -eq 48 ] || die "Couldn't generate FLASK_SECRET_KEY (no /dev/urandom?)."
        env_set FLASK_SECRET_KEY "$CLEAN"
    fi

    # -- Addresses the app prints and emails
    for key in PORTAL_BASE_URL REPAIR_INTAKE_BASE_URL; do
        if [ "$key" = PORTAL_BASE_URL ]; then want="https://$TECH_DOMAIN_VALUE"; else want="https://$REPAIRS_DOMAIN_VALUE"; fi
        if [ -z "$(env_get "$key")" ]; then env_set "$key" "$want"; fi
    done
    warn_base_urls

    # -- Customer intake emails: never switched on from here. A new .env gets
    # them OFF, and they stay off until the owner has run a live test ticket
    # and sets REPAIR_INTAKE_ENABLED=1 in .env by hand (README, "Go-live
    # checklist"). The form site itself is up either way.
    if [ -z "$(env_get REPAIR_INTAKE_ENABLED)" ]; then
        env_set REPAIR_INTAKE_ENABLED 0
        case "$(given REPAIR_INTAKE_ENABLED | tr '[:upper:]' '[:lower:]')" in
            1 | true | yes | on)
                say "Customer intake emails are left OFF (the REPAIR_INTAKE_ENABLED given in front of the command is not used)."
                say "Run a live test ticket first, then set REPAIR_INTAKE_ENABLED=1 in $ENV_FILE and run: sudo $SELF restart" ;;
        esac
    fi

    # -- Which file a bare "docker compose ..." typed in this folder means.
    # Without this line it is docker-compose.yml, the closed-network setup
    # (plain HTTP on port 5000, published past the firewall), and it would start
    # beside production under the same project name. This script always names
    # its own file (-f), so the line changes nothing for it, and the containers
    # ignore it. Checked with Compose 2.40 and 5.7.
    if ! env_has COMPOSE_FILE; then
        env_set COMPOSE_FILE "$STACK_FILE"
    elif [ "$(env_get COMPOSE_FILE)" != "$STACK_FILE" ]; then
        warn "COMPOSE_FILE in $ENV_FILE is not $STACK_FILE: a \"docker compose\" command typed in this folder"
        warn "without -f would not mean the production stack. On this server, use only sudo $SELF."
    fi

    warn_unquoted_values
    say "Settings are in $ENV_FILE:  staff portal https://$TECH_DOMAIN_VALUE   intake form https://$REPAIRS_DOMAIN_VALUE"
}

TECH_DOMAIN_VALUE=""
REPAIRS_DOMAIN_VALUE=""
load_settings() {  # the two site names from .env, checked: they go into addresses, Caddy and the DNS check
    local key value
    [ -f "$ENV_FILE" ] || die "There is no $ENV_FILE yet. Run: sudo $SELF"
    for key in TECH_DOMAIN REPAIRS_DOMAIN; do
        value="$(env_get "$key")"
        [ -n "$value" ] || die "$key isn't set in $ENV_FILE yet. Run: sudo $SELF configure"
        if ! check_domain "$value" || [ "$CLEAN" != "$value" ]; then
            die "$key in $ENV_FILE is \"$value\". It must be just the name, in small letters, like $DEFAULT_TECH_DOMAIN. Edit $ENV_FILE."
        fi
    done
    TECH_DOMAIN_VALUE="$(env_get TECH_DOMAIN)"
    REPAIRS_DOMAIN_VALUE="$(env_get REPAIRS_DOMAIN)"
    [ "$TECH_DOMAIN_VALUE" != "$REPAIRS_DOMAIN_VALUE" ] \
        || die "TECH_DOMAIN and REPAIRS_DOMAIN are both $TECH_DOMAIN_VALUE. They must be two different names. Edit $ENV_FILE."
}

if [ "$CMD" = configure ]; then
    configure
    say "Nothing was started or restarted. To put the settings to work: sudo $SELF"
    exit 0
fi

# ---------------------------------------------------------------- step 1: Docker + Compose v2
# apt_install PACKAGE...: silent while it works. When it fails, what apt said
# is kept in APT_SAID and apt_said shows its last lines. Call apt_said after
# the LAST try of a fallback chain only ("A || B"): a first choice that this
# Ubuntu doesn't have then makes no noise when the second one works.
APT_SAID=""
apt_install() {
    local waited=0 update_said="" install_said=""
    APT_SAID=""
    command -v apt-get >/dev/null 2>&1 || return 1
    # A droplet that has just booted is still fetching its own first updates.
    # "apt-get update" does not wait for the lock on the package lists (the
    # DPkg::Lock::Timeout option covers only the dpkg lock that "install"
    # takes), so try again for up to 2 minutes while that lock is the reason.
    # Any other failed update is not the end: the install may still work.
    # (9>&-: apt never gets this script's own lock, see "One at a time" above.)
    while ! update_said="$(apt-get update -qq 2>&1 </dev/null 9>&-)"; do
        case "$update_said" in *"Could not get lock"*) ;; *) break ;; esac
        [ "$waited" -lt 120 ] || break
        if [ "$waited" = 0 ]; then say "Another package update is running on this server. Waiting for it (up to 2 minutes)..."; fi
        sleep 5
        waited=$((waited + 5))
    done
    # "install" does wait for the dpkg lock by itself, here up to 5 minutes.
    if install_said="$(apt-get -o DPkg::Lock::Timeout=300 install -y -qq "$@" 2>&1 </dev/null 9>&-)"; then
        return 0
    fi
    APT_SAID="$install_said"
    # A quiet update says nothing when it works. What it did say (package lists
    # it could not fetch, a lock) is usually why the install then failed.
    if [ -n "$update_said" ]; then APT_SAID="$update_said"$'\n'"$install_said"; fi
    return 1
}
apt_said() {  # after a failed apt_install: the last lines of what apt said. Never fails.
    [ -n "$APT_SAID" ] || return 0
    tell "What apt said (its last lines):"
    printf '%s\n' "$APT_SAID" | tail -n 8 | sed 's/^/  /' >&2 || true
}
install_docker() {
    if ! command -v docker >/dev/null 2>&1; then
        say "Installing Docker (one time; this can take a few minutes)..."
        apt_install docker.io || { apt_said; die "Couldn't install Docker. Install it, then run this again."; }
    fi
    systemctl enable --now docker >/dev/null 2>&1 || true   # also brings the sites back after a reboot
    # The old docker-compose 1.x breaks on current Docker, so use Compose v2 ("docker compose").
    if ! docker compose version >/dev/null 2>&1; then
        say "Installing Docker Compose v2 (one time)..."
        apt_install docker-compose-v2 || apt_install docker-compose-plugin || true
        if ! docker compose version >/dev/null 2>&1; then
            apt_said
            die "Docker Compose v2 isn't available. Install the docker-compose-v2 (Ubuntu) or docker-compose-plugin package."
        fi
    fi
    # Compose v2 builds with buildx; Ubuntu's docker.io doesn't include it.
    if ! docker buildx version >/dev/null 2>&1; then
        apt_install docker-buildx || apt_install docker-buildx-plugin || apt_said
    fi
    local tries=0
    until docker info >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt 30 ] || die "Docker is installed but not answering. Check: systemctl status docker"
        sleep 1
    done
}

CADDYFILE_SUM="$(sha256sum Caddyfile 2>/dev/null | cut -c1-16 || true)"
compose() {
    # CADDYFILE_SUM: a changed Caddyfile makes "up" restart Caddy (see docker-compose.prod.yml).
    # 9>&-: never this script's run lock, see "One at a time" above.
    CADDYFILE_SUM="$CADDYFILE_SUM" docker compose -p "$PROJECT" -f "$STACK_FILE" --env-file "$ENV_FILE" "$@" 9>&-
}
# "python ARGS..." once, in a fresh container with the staff site's settings.
# It doesn't start the web app and doesn't publish anything.
python_once() { compose run --rm --no-deps -T --entrypoint python staff "$@" </dev/null; }
python_ask() { compose run --rm --no-deps --entrypoint python staff "$@"; }   # may ask questions

need_docker() {
    if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
        die "Docker isn't installed yet. Run: sudo $SELF"
    fi
}

# Before anything is started or replaced: can Docker Compose read the settings
# at all? When it can't, "up" changes nothing, the old containers go on
# serving, and every check after it would report the running sites as down.
open_quote_lines() {  # the lines of .env whose value opens a quote and does not close it: "LINE (KEY)", comma-separated
    local line raw q i closed n=0 found=""
    local setting_line='^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$'
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line="${line%$'\r'}"
        [[ "$line" =~ $setting_line ]] || continue
        raw="$(trim "${BASH_REMATCH[3]}")"
        q="${raw:0:1}"
        if [ "$q" != "'" ] && [ "$q" != '"' ]; then continue; fi
        # Walked as env_decode does: \' inside '...' is a quote, not the end,
        # and what follows the closing quote (KEY='x' # note) doesn't count.
        i=1 closed=0
        while [ "$i" -lt "${#raw}" ]; do
            if [ "${raw:i:1}" = "\\" ] && [ "${raw:i+1:1}" = "$q" ]; then i=$((i + 2)); continue; fi
            if [ "${raw:i:1}" = "$q" ]; then closed=1; break; fi
            i=$((i + 1))
        done
        if [ "$closed" = 0 ]; then found+="${found:+, }$n (${BASH_REMATCH[2]})"; fi
    done <"$ENV_FILE"
    printf '%s' "$found"
}
check_env_file() {
    local again="sudo $SELF" open
    [ "$CMD" = deploy ] || again+=" $CMD"
    compose config -q && return 0
    open="$(open_quote_lines)"
    {
        echo
        echo "ERROR: Docker Compose can't read $ENV_FILE (its reason is on the lines above). The line it"
        echo "names is where it gave up, which can be further down than the line that is wrong: look at what"
        echo "was edited last. A value with a space or one of \$ # ' \" in it goes in single quotes, and"
        echo "every quote needs its partner."
        if [ -n "$open" ]; then echo "A quote that is opened and not closed: line $open."; fi
        echo "Nothing was changed: if the sites were running, they still are, with the old settings."
        echo "After a fix, run: $again"
    } >&2
    exit 1
}

# ---------------------------------------------------------------- the containers
# What Docker itself says about this stack's containers. Read with "docker ps"
# and the labels Compose puts on its containers, not with "docker compose ps
# -a": that also lists one-off "compose run" containers (a create-user going
# on in another window) under the service's name.
stack_rows() {  # one line per container: SERVICE|STATE|STATUS
    docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.Label "com.docker.compose.service"}}|{{.State}}|{{.Status}}' 2>/dev/null || true
}
# Every service must be there, running, and healthy where it has a health
# check. A container that fails every time it starts shows as "restarting",
# and for a moment in between as running with its health check still
# "starting". So "starting" is looked at again for up to 20 seconds before it
# is reported: a healthy container has become healthy by then, and one that
# keeps failing has shown itself.
# check_containers [SERVICES]: prints one line per service, sets STACK_BAD and
# the names in STACK_BAD_NAMES.
STACK_BAD=0
STACK_BAD_NAMES=""
check_containers() {
    local wanted="${1:-$SERVICES}" rows svc name state status lines line starting seen tries=0
    while true; do
        rows="$(stack_rows)"
        lines=""
        starting=0
        STACK_BAD=0
        STACK_BAD_NAMES=""
        for svc in $wanted; do
            seen=0
            while IFS='|' read -r name state status; do
                [ "$name" = "$svc" ] || continue
                seen=1
                line=""
                if [ "$state" = running ]; then
                    case "$status" in
                        *"(unhealthy)"*) line="DOWN|is running, but its health check fails ($status)" ;;
                        *"(health: starting)"*) line="??|is still starting ($status)"; starting=1 ;;
                    esac
                elif [ "$state" = restarting ]; then
                    line="DOWN|keeps stopping and being started again: it fails as soon as it starts ($status)"
                else
                    line="DOWN|is not running ($status)"
                fi
                if [ -z "$line" ]; then
                    lines+="$(printf '  %-6s %-17s %s' ok "$svc" "$status")"$'\n'
                else
                    lines+="$(printf '  %-6s %-17s %s' "${line%%|*}" "$svc" "${line#*|}")"$'\n'
                    STACK_BAD=1
                    STACK_BAD_NAMES+=" $svc"
                fi
            done <<<"$rows"
            if [ "$seen" = 0 ]; then
                lines+="$(printf '  %-6s %-17s %s' DOWN "$svc" "has no container")"$'\n'
                STACK_BAD=1
                STACK_BAD_NAMES+=" $svc"
            fi
        done
        if [ "$starting" = 0 ] || [ "$tries" -ge 10 ]; then break; fi
        tries=$((tries + 1))
        sleep 2
    done
    printf '%s' "$lines"
}
containers_hint() {  # what to look at for the services named in STACK_BAD_NAMES
    local first="${STACK_BAD_NAMES# }"
    printf 'Not running as it should:%s (the lines marked DOWN or ?? above). Look at: sudo %s logs %s' \
        "$STACK_BAD_NAMES" "$SELF" "${first%% *}"
}

# Containers that publish a port on this server, apart from this stack's Caddy.
# A Docker-published port is open to the internet whatever the ufw firewall says.
#   STRAY_MINE    containers that carry this stack's project name. Only Caddy
#                 may publish anything, so these are not part of production:
#                 "docker compose up -d" typed in this folder for
#                 docker-compose.yml (the closed-network setup, port 5000) makes one.
#   STRAY_OTHERS  anybody else's containers that publish to every address.
STRAY_MINE=""
STRAY_OTHERS=""
find_published_ports() {
    local name proj svc ports any_public='(0\.0\.0\.0|\[::\]|::):[0-9-]+->'
    STRAY_MINE=""
    STRAY_OTHERS=""
    while IFS='|' read -r name proj svc ports; do
        [ -n "$name" ] || continue
        if [ "$proj" = "$PROJECT" ]; then
            if [ "$svc" != caddy ] && [[ "$ports" == *"->"* ]]; then STRAY_MINE+="  $name  $ports"$'\n'; fi
        elif [[ "$ports" =~ $any_public ]]; then
            STRAY_OTHERS+="  $name  $ports"$'\n'
        fi
    done < <(docker ps --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Ports}}' 2>/dev/null || true)
}
report_published_ports() {  # HOW-IT-GOES-AWAY: the closing sentence for a container found in STRAY_MINE
    if [ -n "$STRAY_MINE" ]; then
        warn "a container that carries this stack's project name, other than Caddy, publishes a port on this server:"
        printf '%s' "$STRAY_MINE" >&2
        warn "It is not part of production, and the ufw firewall does not hold back a port that Docker publishes."
        warn "A \"docker compose up -d\" for docker-compose.yml in this folder starts such a container. $1"
    fi
    if [ -n "$STRAY_OTHERS" ]; then
        warn "these other containers publish ports straight to the internet (Docker-published ports bypass the ufw firewall):"
        printf '%s' "$STRAY_OTHERS" >&2
        warn "If one of them should not be running, stop and remove it by its name: docker stop NAME, then docker rm NAME"
    fi
}
# curl asks both sites for /healthz and checks the locks from outside. Without
# it every check would read as "no answer", so say what is really wrong.
need_curl() {
    command -v curl >/dev/null 2>&1 || die "curl isn't installed. Run: sudo $SELF  (it installs it), or: apt-get install curl"
}

# ---------------------------------------------------------------- the locks
# Every staff page must send a visitor who is not logged in to /login, and the
# form site must answer 404 for every staff page. Checked twice: straight at
# the app containers, and from outside through Caddy.
PROBE_PY='
import http.client, sys
for path in sys.argv[1:]:
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 5000, timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        print(path, resp.status, resp.getheader("Location") or "-")
    except Exception as exc:
        print(path, "000", type(exc).__name__)
'
LOCK_OPEN=0
LOCK_UNSURE=0
staff_verdict() {  # HTTP-CODE LOCATION -> locked | open | unsure
    local to_login='^(https?://[^/]+)?/login([?#].*)?$'
    case "$1" in
        30[12378]) if [[ "$2" =~ $to_login ]]; then echo locked; else echo open; fi ;;
        2??) echo open ;;
        *) echo unsure ;;
    esac
}
form_verdict() {  # HTTP-CODE -> locked | open | unsure   (a staff path on the form site must be 404)
    case "$1" in
        404) echo locked ;;
        2?? | 3??) echo open ;;
        *) echo unsure ;;
    esac
}
lock_line() {  # VERDICT WHAT-WAS-ASKED WHAT-IT-MUST-DO WHAT-IT-DID
    case "$1" in
        locked) say "  ok     $2  ->  $3" ;;
        open) say "  OPEN   $2  answered \"$4\"; it must be: $3"; LOCK_OPEN=1 ;;
        *) say "  ??     $2  answered \"${4:-nothing}\"; it must be: $3"; LOCK_UNSURE=1 ;;
    esac
}
TO_LOGIN="a redirect to /login"
NOT_THERE="404, not found"
check_locks_inside() {
    local out path code loc
    out="$(compose exec -T staff python -c "$PROBE_PY" /queue / </dev/null 2>/dev/null || true)"
    if [ -z "$out" ]; then lock_line unsure "staff container" "$TO_LOGIN" "nothing: is it running?"; fi
    while read -r path code loc; do
        [ -n "$path" ] || continue
        lock_line "$(staff_verdict "$code" "$loc")" "staff container $path" "$TO_LOGIN" "$code $loc"
    done <<<"$out"
    out="$(compose exec -T intake python -c "$PROBE_PY" /queue /login /admin/ / </dev/null 2>/dev/null || true)"
    if [ -z "$out" ]; then lock_line unsure "intake container" "$NOT_THERE" "nothing: is it running?"; fi
    while read -r path code loc; do
        [ -n "$path" ] || continue
        lock_line "$(form_verdict "$code")" "intake container $path" "$NOT_THERE" "$code"
    done <<<"$out"
}
# URL -> "CODE LOCATION": the status and the Location header exactly as the site
# sent it ("-" when there is none, "000" when there was no answer). The header
# is read from the answer itself, not through curl's %{redirect_url}: some curl
# versions leave that empty for a Location without a host name ("/login?..."),
# and an empty answer here would read as "this page is open".
fetch() {
    curl -s -o /dev/null -D - -m 10 "$1" 2>/dev/null | awk '
        /^HTTP\// { code = $2; loc = "-" }
        tolower($1) == "location:" { loc = $2; sub(/\r$/, "", loc) }
        END { print (code == "" ? "000" : code), (loc == "" ? "-" : loc) }' || true
}
check_locks_outside() {
    local path code loc
    for path in /queue /; do
        read -r code loc <<<"$(fetch "https://$TECH_DOMAIN_VALUE$path")" || true
        lock_line "$(staff_verdict "$code" "$loc")" "https://$TECH_DOMAIN_VALUE$path" "$TO_LOGIN" "$code $loc"
    done
    for path in /queue /login /admin/; do
        read -r code loc <<<"$(fetch "https://$REPAIRS_DOMAIN_VALUE$path")" || true
        lock_line "$(form_verdict "$code")" "https://$REPAIRS_DOMAIN_VALUE$path" "$NOT_THERE" "$code"
    done
}
healthz() { curl -s -o /dev/null -m 8 -w '%{http_code}' "https://$1/healthz" 2>/dev/null || true; }
caddy_containers() {  # ids of this stack's running Caddy container(s)
    docker ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.service=caddy" 2>/dev/null || true
}
stop_caddy_if_open() {
    local ids=() was_running=0
    [ "$LOCK_OPEN" = 1 ] || return 0
    # Caddy is the only door to the internet: with it stopped, nothing is reachable.
    mapfile -t ids < <(caddy_containers)
    if [ "${#ids[@]}" -gt 0 ]; then was_running=1; fi
    compose stop caddy >/dev/null 2>&1 || true
    mapfile -t ids < <(caddy_containers)
    if [ "${#ids[@]}" -gt 0 ]; then docker stop "${ids[@]}" >/dev/null 2>&1 || true; fi
    mapfile -t ids < <(caddy_containers)
    {
        echo
        echo "################################################################################"
        echo "ERROR: A STAFF PAGE ANSWERED A VISITOR WHO IS NOT LOGGED IN (the lines marked OPEN)."
        if [ "${#ids[@]}" -gt 0 ]; then
            echo "Caddy could NOT be stopped. Stop it by hand NOW:  docker stop ${ids[*]}"
        elif [ "$was_running" = 1 ]; then
            echo "Caddy has been STOPPED, so neither site can be reached from the internet now."
        else
            echo "Caddy was NOT STARTED, so neither site can be reached from the internet."
        fi
        echo "Do not start it again until this is understood. Look at:"
        echo "  - LOGIN_REQUIRED and PORTAL_PUBLIC_ONLY in $STACK_FILE (staff: LOGIN_REQUIRED=1,"
        echo "    intake: PORTAL_PUBLIC_ONLY=1), and that the code is up to date (git status, git log -1)"
        echo "  - sudo $SELF logs staff"
        echo "After a fix, run sudo $SELF again: it rebuilds, restarts and re-checks."
        echo "################################################################################"
    } >&2
    exit 1
}

# Start (or re-create) the containers, wait for both sites, check the locks.
#
# In two steps, so that an open staff copy is never put behind Caddy on a
# first start or on a start after "stop": first the three app containers, then
# the lock check straight at them, and only then Caddy, the one door to the
# internet. On an update or a "restart" Caddy is already running, so there a
# short window is left: from the moment the new staff container answers until
# the check has run and has stopped Caddy.
start_and_check() {  # extra arguments go to "docker compose up"
    local code_t="" code_r="" up_failed=0 give_up
    say "Starting the sites..."
    if ! compose up -d --wait --wait-timeout 180 "$@" staff intake delivery-checker; then
        up_failed=1
        warn "not every container came up healthy:"
        check_containers "staff intake delivery-checker"
        say "Recent log lines of${STACK_BAD_NAMES:- all three}:"
        # shellcheck disable=SC2086  # the names are split on purpose: one argument per service
        compose logs --tail 15 ${STACK_BAD_NAMES:-staff intake delivery-checker} 2>&1 | sed 's/^/  /' || true
    fi

    say "Checking the locks, straight at the app containers:"
    check_locks_inside
    stop_caddy_if_open
    if [ "$up_failed" = 1 ] && [ "$LOCK_UNSURE" = 1 ]; then
        die "The sites are not running properly (see the container list and log lines above). Nothing is open. After a fix, run: sudo $SELF"
    fi

    # Caddy, and by name: with --force-recreate ("restart") an "up" without a
    # name would replace staff and intake a second time, after their locks were
    # checked. --remove-orphans also takes away a container that carries this
    # stack's name but is not part of it (see find_published_ports).
    if ! compose up -d --remove-orphans --wait --wait-timeout 180 "$@" caddy; then
        up_failed=1
        warn "Caddy didn't start. Its recent log lines:"
        compose logs --tail 15 caddy 2>&1 | sed 's/^/  /' || true
    fi

    say "Waiting for https://$TECH_DOMAIN_VALUE and https://$REPAIRS_DOMAIN_VALUE (the first certificate can take a minute)..."
    give_up=$((SECONDS + 180))   # by the clock, not by tries: a try that hangs takes its full time-out
    while true; do
        code_t="$(healthz "$TECH_DOMAIN_VALUE")"
        code_r="$(healthz "$REPAIRS_DOMAIN_VALUE")"
        if [ "$code_t" = 200 ] && [ "$code_r" = 200 ]; then break; fi
        [ "$SECONDS" -lt "$give_up" ] || break
        sleep 3
    done
    if [ "$code_t" != 200 ] || [ "$code_r" != 200 ]; then
        say ""
        say "The sites didn't answer over HTTPS yet (staff: ${code_t:-none}, intake form: ${code_r:-none}). Caddy's recent log:"
        compose logs --tail 25 caddy 2>&1 | sed 's/^/  /' || true
        say ""
        say "Common causes: a DigitalOcean Cloud Firewall on the droplet that doesn't allow 80 and 443;"
        say "the DNS records don't point here yet; or Let's Encrypt is busy or has rate-limited the name"
        say "(Caddy keeps trying by itself). The containers are left running. Check again in a few minutes:"
        say "  sudo $SELF status"
        exit 1
    fi

    say "Both sites answer. Checking the locks from outside:"
    check_locks_outside
    stop_caddy_if_open
    if [ "$LOCK_UNSURE" = 1 ]; then
        say ""
        die "Nothing is open, but the lines marked ?? didn't answer as they should. Look at: sudo $SELF logs staff"
    fi
    say "The locks are in place: staff pages need a login, and the form site serves only the form."

    # Last, what Docker says about all four containers. A delivery checker that
    # fails and is started again over and over shows in none of the checks above.
    say "The containers:"
    check_containers
    if [ "$STACK_BAD" = 1 ]; then
        die "Both sites answer, but not every container is running. $(containers_hint)"
    fi
    if [ "$up_failed" = 1 ]; then
        die "Both sites answer and all four containers are running now, but one did not come up in time when it was started (see above). Check again: sudo $SELF status"
    fi
}

# ---------------------------------------------------------------- the small commands
case "$CMD" in
    status)
        need_docker
        need_curl
        load_settings
        docker info >/dev/null 2>&1 || die "Docker isn't running on this server, so neither site is up. Start it: sudo systemctl start docker"
        if [ -z "$(stack_rows)" ]; then
            say "Both sites are stopped: none of their containers exists on this server."
            say "Start them: sudo $SELF"
            exit 1
        fi
        say "Staff portal:          https://$TECH_DOMAIN_VALUE   (/healthz answers: $(healthz "$TECH_DOMAIN_VALUE"); 200 = up)"
        say "Customer intake form:  https://$REPAIRS_DOMAIN_VALUE   (/healthz answers: $(healthz "$REPAIRS_DOMAIN_VALUE"); 200 = up)"
        say "The containers:"
        check_containers
        find_published_ports
        report_published_ports "Remove it: sudo $SELF restart"
        say "The locks, straight at the app containers:"
        check_locks_inside
        say "The locks, from outside:"
        check_locks_outside
        if [ "$LOCK_OPEN" = 1 ]; then
            die "A STAFF PAGE IS OPEN to visitors who are not logged in (the lines marked OPEN). Take the sites down now: sudo $SELF stop"
        fi
        if [ -n "$STRAY_MINE" ]; then
            die "A container that is not part of production publishes a port past the firewall (named above). Remove it: sudo $SELF restart"
        fi
        [ "$STACK_BAD" = 0 ] || die "$(containers_hint)"
        [ "$LOCK_UNSURE" = 0 ] || die "Nothing is open, but the lines marked ?? didn't answer as they should. Look at: sudo $SELF logs"
        say "All good."
        exit 0 ;;
    logs)
        need_docker
        load_settings
        for f in ${ARGS[@]+"${ARGS[@]}"}; do
            case " $SERVICES " in
                *" $f "*) ;;
                *) die "Unknown service: $f (the services are: $SERVICES)" ;;
            esac
        done
        compose logs -f --tail 100 ${ARGS[@]+"${ARGS[@]}"}
        exit 0 ;;
    stop)
        need_docker
        load_settings
        compose down
        say "Both sites are stopped. Certificates, settings and the database are untouched. Start again: sudo $SELF"
        exit 0 ;;
    restart)
        need_docker
        need_curl
        load_settings
        # "restart" is what follows a hand-edited .env, so look at the file
        # before anything is replaced.
        require_settings
        check_env_file
        warn_unquoted_values
        warn_admin_password
        warn_base_urls
        start_and_check --force-recreate
        exit 0 ;;
    create-user)
        need_docker
        load_settings
        python_ask manage.py create-user ${ARGS[@]+"${ARGS[@]}"}
        exit $? ;;
    users)
        need_docker
        load_settings
        python_once manage.py list-users
        exit $? ;;
    manage)
        need_docker
        load_settings
        [ "${#ARGS[@]}" -gt 0 ] || die "Say what to run, for example: sudo $SELF manage list-users"
        python_ask manage.py "${ARGS[@]}"
        exit $? ;;
esac

# ================================================================ the full run
stop_if_missing
install_docker
# The checks further down need curl (this server's address, DNS, both sites at
# the end). DigitalOcean's Ubuntu images have it; a minimal image may not.
command -v curl >/dev/null 2>&1 || apt_install curl || {
    apt_said
    die "curl is needed for the checks and couldn't be installed. Install it (apt-get install curl), then run this again."
}

# ---------------------------------------------------------------- step 2: firewall + fail2ban
# SSH ports: whatever sshd actually listens on (sudo hides SSH_CONNECTION), plus 22.
# On Ubuntu 24.04 systemd holds the SSH port until someone connects (ssh.socket),
# so there may be no sshd process to find yet. That port is read from the
# socket unit itself (the last line below, drop-in files included), not from
# "every port systemd holds": that would also open the port of any other
# service systemd starts on demand.
ssh_ports() {
    {
        echo 22
        echo "${SSH_CONNECTION:-}" | awk 'NF>=4 {print $4}'
        sshd -T 2>/dev/null | awk '$1=="port" {print $2}'
        ss -ltnpH 2>/dev/null | awk '/"sshd"/ {n=split($4,a,":"); print a[n]}'
        systemctl cat ssh.socket 2>/dev/null | awk -F'[=:]' '/^ListenStream/ {print $NF}'
    } | grep -E '^[0-9]+$' | sort -un
}
command -v ufw >/dev/null 2>&1 || apt_install ufw || apt_said
# What ufw says is always read whole first and searched afterwards (grep <<<),
# never piped into "grep -q": grep -q stops reading at the first match, and a
# program that is still writing then fails with a broken pipe, which
# "set -o pipefail" turns into "no match". For "Status: active" that would
# read a firewall that is on as off, and give it the defaults of a new one.
ufw_has_rule() {  # PORT RULES (the text of "ufw show added") -> true when a rule there is about that TCP port
    grep -qE "^ufw .*[ ,]$1([ ,]|/tcp|\$)" <<<"$2" && return 0
    # A rule with no port lets in every TCP port, SSH too: "ufw allow from
    # 203.0.113.5" (the office only), "from 10.0.0.0/8" (VPC only), "in on eth1".
    grep -qE "^ufw (allow|limit)( in)?( on [^ ]+)?( from [^ ]+)?( to [^ ]+)?( proto tcp)?( comment .*)?\$" <<<"$2" && return 0
    # "ufw allow OpenSSH" names the port by its application profile.
    [ "$1" = 22 ] && grep -qiE '^ufw .* OpenSSH( |$)' <<<"$2"
}
setup_firewall() {
    local p active=0 rules="" said
    # Every step is checked by hand ("|| return 1"): this function runs inside
    # an "if", where "set -e" is off, and the firewall must never be switched
    # on after SSH failed to open. A firewall whose state can't be read is
    # left alone: it may be on, with rules of its own.
    said="$(ufw status 2>/dev/null)" || return 1
    if grep -q '^Status: active' <<<"$said"; then
        active=1
        rules="$(ufw show added 2>/dev/null)" || return 1
    fi
    # SSH first, so enabling can't cut you off. A firewall that is already on
    # is not widened: an SSH port it already has a rule for (say, SSH from the
    # office address only) keeps that rule and gets no "from anywhere" beside
    # it. Leaving it alone can't cut anyone off: that firewall is the one in
    # force right now.
    for p in $(ssh_ports); do
        if [ "$active" = 1 ] && ufw_has_rule "$p" "$rules"; then continue; fi
        ufw allow "$p"/tcp >/dev/null || return 1
        ufw limit "$p"/tcp >/dev/null || true   # slow down SSH password guessing; "allow" above stays if this fails
    done
    ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null && ufw allow 443/udp >/dev/null || return 1
    if [ "$active" = 0 ]; then
        # Only a firewall that was off gets these defaults and is switched on.
        # One that was already on keeps its own: the owner may have tightened them.
        ufw default deny incoming >/dev/null && ufw default allow outgoing >/dev/null && ufw --force enable >/dev/null || return 1
    elif grep -q '^Default: allow (incoming)' <<<"$(ufw status verbose 2>/dev/null || true)"; then
        warn "the ufw firewall is on, but it lets in everything that no rule refuses (its default is \"allow incoming\")."
        warn "It was left that way. To close it, after checking that SSH has a rule of its own: sudo ufw default deny incoming"
    fi
    return 0
}
if command -v ufw >/dev/null 2>&1; then
    if setup_firewall; then
        say "Firewall on. Open incoming ports:"
        ufw status | awk '/ALLOW|LIMIT/ {print "  " $0}' || true
    else
        warn "couldn't set up the ufw firewall; use the droplet's Cloud Firewall instead (SSH, 80 and 443 only)."
    fi
else
    warn "ufw isn't available; use the droplet's Cloud Firewall instead (SSH, 80 and 443 only)."
fi
if ! systemctl is-active --quiet fail2ban 2>/dev/null; then
    if apt_install fail2ban; then systemctl enable --now fail2ban >/dev/null 2>&1 || true; else apt_said; fi
fi
if systemctl is-active --quiet fail2ban 2>/dev/null; then
    say "fail2ban is protecting SSH."
else
    say "Note: fail2ban isn't running (SSH is still rate-limited by the firewall)."
fi

# ---------------------------------------------------------------- step 3: .env
configure
check_env_file

# ---------------------------------------------------------------- step 4: DNS
# Caddy asks Let's Encrypt for a certificate as soon as it starts, and failed
# attempts are rate-limited, so make sure both names really point here first.
server_ips() {  # this server's public IPv4 address(es): DigitalOcean's metadata service, else the first address
    local md="http://169.254.169.254/metadata/v1" found
    found="$(
        {
            curl -s -m 2 "$md/interfaces/public/0/ipv4/address" 2>/dev/null || true
            echo
            if [ "$(curl -s -m 2 "$md/reserved_ip/ipv4/active" 2>/dev/null || true)" = "true" ]; then
                curl -s -m 2 "$md/reserved_ip/ipv4/ip_address" 2>/dev/null || true   # a Reserved IP counts too
                echo
            fi
        } | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | sort -u || true
    )"
    if [ -z "$found" ]; then found="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"; fi
    printf '%s' "$found"
}
# NAME TYPE -> the records the world sees, one per line (a public resolver: no
# /etc/hosts, no local cache). Returns 1 when no lookup got any answer at all,
# which is not the same thing as "there is no such record".
dns_lookup() {
    local name="$1" type="$2" out="" raw="" answered=0
    if command -v dig >/dev/null 2>&1; then
        # When dig can't reach the resolver it prints its trouble on standard
        # output (";; communications error ...", ";; no servers could be
        # reached"). Those lines are dropped: left in, they would count as an
        # answer and switch off the two other ways below.
        if raw="$(dig +short +time=3 +tries=2 "$type" "$name" @1.1.1.1 2>/dev/null)"; then answered=1; fi
        out="$(printf '%s\n' "$raw" | grep -v '^;' || true)"
    fi
    if [ -z "$out" ]; then
        raw="$(curl -s -m 6 -H 'accept: application/dns-json' "https://cloudflare-dns.com/dns-query?name=$name&type=$type" 2>/dev/null || true)"
        case "$raw" in *'"Status"'*) answered=1 ;; esac
        out="$(printf '%s' "$raw" | grep -oE '"data":"[0-9A-Fa-f:.]+"' | cut -d'"' -f4 || true)"
    fi
    if [ -z "$out" ] && [ "$type" = A ]; then
        out="$(getent ahostsv4 "$name" 2>/dev/null | awk '{print $1}' || true)"
        if [ -n "$out" ]; then answered=1; fi
    fi
    if [ "$type" = A ]; then
        printf '%s\n' "$out" | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | grep -v '^127\.' | sort -u || true
    else
        printf '%s\n' "$out" | grep -E '^[0-9A-Fa-f:]*:[0-9A-Fa-f:]*$' | sort -u || true
    fi
    [ "$answered" = 1 ]
}
check_dns() {
    local ips name got ip bad=0 blind=0 first
    ips="$(server_ips)"
    [ -n "$ips" ] || die "Couldn't work out this server's public IP address. Check the DNS records yourself, then use --skip-dns-check."
    first="$(printf '%s\n' "$ips" | head -1)"
    for name in "$TECH_DOMAIN_VALUE" "$REPAIRS_DOMAIN_VALUE"; do
        if ! got="$(dns_lookup "$name" A)"; then
            say "  Couldn't look up $name: no DNS service answered this server."
            blind=1
            continue
        fi
        if [ -z "$got" ]; then
            say "  $name has no A record yet."
            bad=1
            continue
        fi
        for ip in $got; do
            if ! grep -qxF "$ip" <<<"$ips"; then
                say "  $name points at $ip, but this server is $first."
                bad=1
            fi
        done
        if [ -n "$(dns_lookup "$name" AAAA)" ]; then
            warn "$name also has an AAAA (IPv6) record. Let's Encrypt tries IPv6 first: make sure it is this"
            warn "droplet's IPv6 address (with IPv6 switched on for the droplet), or remove the record."
        fi
    done
    if [ "$bad" = 1 ]; then
        say ""
        say "Where the domain's DNS is managed, create (or correct) these records, with nothing else on the two names:"
        say "    A    $TECH_DOMAIN_VALUE      ->  $first"
        say "    A    $REPAIRS_DOMAIN_VALUE   ->  $first"
        say "Then wait a few minutes and run this again. Nothing was started."
        say "If the DNS is at Cloudflare: switch both records to \"DNS only\" (the grey cloud), then run this again."
        say "The sites are not made to sit behind Cloudflare's proxy."
        say "(If the records really are right and this check still says no: sudo $SELF --skip-dns-check)"
        exit 1
    fi
    if [ "$blind" = 1 ]; then
        say ""
        say "This server couldn't ask a DNS service (1.1.1.1 on port 53, or https://cloudflare-dns.com), so the"
        say "records could not be checked. Look at them yourself, where the domain's DNS is managed:"
        say "    A    $TECH_DOMAIN_VALUE      ->  $first"
        say "    A    $REPAIRS_DOMAIN_VALUE   ->  $first"
        say "If they are right, run: sudo $SELF --skip-dns-check      Nothing was started."
        exit 1
    fi
    say "DNS is right: $TECH_DOMAIN_VALUE and $REPAIRS_DOMAIN_VALUE point at this server ($first)."
}
if [ "$SKIP_DNS" = 1 ]; then
    say "Skipping the DNS check (--skip-dns-check)."
else
    check_dns
fi

# ---------------------------------------------------------------- step 5: ports 80 and 443
# Only containers of this stack may hold them. Nobody else's container is stopped from here.
check_ports() {
    local name proj ports busy mine=0
    local web='(^|[ ,])[^ ,]*:(80|443)->'
    while IFS='|' read -r name proj ports; do
        [ -n "$name" ] || continue
        [[ "$ports" =~ $web ]] || continue
        if [ "$proj" = "$PROJECT" ]; then
            mine=1
        elif [ "$proj" = "rma-demo" ]; then
            die "The demo is running on ports 80 and 443. Stop it first: sudo ./run_demo.sh stop"
        else
            die "The container \"$name\" is using port 80 or 443. Stop it (docker stop $name), then run this again."
        fi
    done < <(docker ps --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Ports}}')
    if [ "$mine" = 0 ]; then
        busy="$(ss -ltnpH 2>/dev/null | awk '$4 ~ /:(80|443)$/ {print $4, $NF}' || true)"
        [ -z "$busy" ] || die "Port 80 or 443 is already in use by another program. Stop it (for example: systemctl disable --now nginx apache2) and run this again:
$busy"
    fi
    # Anything else that is published. No "docker compose ... down" is ever
    # suggested here: for docker-compose.yml in this folder it would also
    # remove production's delivery checker, which has the same service name.
    find_published_ports
    report_published_ports "This run removes it when it starts the sites."
}
check_ports

# ---------------------------------------------------------------- step 6: build
say "Building the image (the first time takes a few minutes)..."
compose build || die "The build failed (see above). Nothing was started or restarted."
# The app's image is built here. Caddy's comes from Docker Hub, and "up" alone
# would go on using the copy that was fetched on the very first run. So fetch
# the current one each time: Caddy is the part that faces the internet, and
# this is how it gets its fixes. $STACK_FILE names the newest 2.x
# (image: caddy:2), because Caddy only patches its newest version line. If the
# fetch fails, the copy on this server is used and the run goes on; with no
# copy, Caddy can't start, so stop here, before anything is restarted.
if ! compose pull -q caddy >/dev/null 2>&1; then
    caddy_image="$(compose config --images 2>/dev/null || true)"   # every service's image, one a line
    caddy_image="$(grep -m 1 caddy <<<"$caddy_image" || true)"
    if [ -n "$caddy_image" ] && docker image inspect "$caddy_image" >/dev/null 2>&1; then
        say "Note: couldn't fetch the current Caddy image; the copy already on this server is used."
    else
        die "Couldn't fetch the Caddy image (${caddy_image:-see $STACK_FILE}), and this server has no copy of it, so the sites can't start. Nothing was started or restarted. Check that this server can reach Docker Hub, then run this again."
    fi
fi

# ---------------------------------------------------------------- step 7: database
DB_CHECK_PY='
import os, sys
import psycopg
from psycopg.conninfo import conninfo_to_dict

dsn = os.environ.get("DATABASE_URL") or os.environ.get("RTM_DATABASE_URL") or ""
try:
    password = conninfo_to_dict(dsn).get("password") or ""
except Exception:
    print("the connection string cannot be read. A special character in the password must be"
          " percent-encoded (@ as %40, / as %2F, : as %3A).", file=sys.stderr)
    sys.exit(1)
try:
    with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as conn:
        row = conn.execute(
            "select current_setting(%s)::int - current_setting(%s)::int"
            " - coalesce(nullif(current_setting(%s, true), %s)::int, 0)",
            ("max_connections", "superuser_reserved_connections", "reserved_connections", ""),
        ).fetchone()
        print(row[0])
except Exception as exc:
    text = " ".join(str(exc).split()) or type(exc).__name__
    if password:
        text = text.replace(password, "***")
    print(text, file=sys.stderr)
    sys.exit(1)
'
say "Checking the database..."
if ! db_room="$(python_once -c "$DB_CHECK_PY")"; then
    {
        echo
        echo "ERROR: the database didn't answer (the reason is on the line above). The two usual causes:"
        echo "  1. This droplet is not in the database's Trusted Sources. In DigitalOcean, open the"
        echo "     database cluster and add this droplet under \"Trusted sources\"."
        echo "  2. DATABASE_URL in $ENV_FILE is wrong. It is the cluster's \"Connection string\": it starts with"
        echo "     postgresql://, uses port 25060 and ends in ?sslmode=require."
        echo "Nothing was started or restarted. Fix it, then run: sudo $SELF"
    } >&2
    exit 1
fi
number_or() { if [[ "$1" =~ ^[0-9]+$ ]]; then printf '%s' "$((10#$1))"; else printf '%s' "$2"; fi; }   # VALUE DEFAULT
# KEY DEFAULT -> the pool size that container will really use. Counted the way
# the app counts it (pool_max in db.py): never below 2, so a 1 is 2; and a
# value that is not a whole number of 1 or more makes the app fall back to 8.
pool_size() {
    local raw
    raw="$(env_get "$1")"
    if [ -z "$raw" ]; then printf '%s' "$2"; return; fi   # not set: the default in docker-compose.prod.yml
    if ! [[ "$raw" =~ ^[0-9]+$ ]] || [ "$((10#$raw))" -lt 1 ]; then
        warn "$1 in $ENV_FILE is \"$raw\", not a whole number of 2 or more: the app then uses 8."
        printf '8'
        return
    fi
    if [ "$((10#$raw))" -lt 2 ]; then printf '2'; else printf '%s' "$((10#$raw))"; fi
}
workers="$(number_or "$(env_get GUNICORN_WORKERS)" 2)"
db_use=$((workers * ($(pool_size STAFF_DB_POOL_MAX 5) + $(pool_size INTAKE_DB_POOL_MAX 3)) + $(pool_size CHECKER_DB_POOL_MAX 2) + 2))
db_room="$(number_or "$(printf '%s' "$db_room" | tr -d '[:space:]')" 0)"
if [ "$db_room" -gt 0 ] && [ "$db_use" -gt "$db_room" ]; then
    warn "the database allows $db_room connections, and this stack can open up to $db_use. Lower STAFF_DB_POOL_MAX,"
    warn "INTAKE_DB_POOL_MAX or CHECKER_DB_POOL_MAX in $ENV_FILE (never below 2; see $STACK_FILE), or move to a"
    warn "bigger database plan."
else
    say "The database answers (it allows $db_room connections; this stack uses up to $db_use)."
fi

# Zendesk: one read-only question ("who am I?") with the saved subdomain, email
# and token, asked the way the app asks (zendesk_client.py builds the address
# and the email/token sign-in). A WARNING ONLY, never a reason to stop: the
# sites start fine without Zendesk, and Zendesk may simply be out of reach.
# Only a clear "not signed in" counts as a refusal: a 401, or an answer for an
# anonymous user. Prints one line: "ok ROLE", "refused", or "unsure WHY".
ZENDESK_CHECK_PY='
import os, sys
import requests
from zendesk_client import ZendeskClient

try:
    client = ZendeskClient(os.environ["ZENDESK_SUBDOMAIN"], os.environ["ZENDESK_EMAIL"], os.environ["ZENDESK_API_TOKEN"])
except KeyError as exc:
    print("unsure", exc.args[0], "is not set")
    sys.exit(0)
host = client.base_url.split("/")[2]
try:
    resp = client.session.get(client.base_url + "/users/me.json", timeout=10, allow_redirects=False)
except requests.RequestException as exc:
    print("unsure no answer from", host, "(" + type(exc).__name__ + ")")
    sys.exit(0)
if resp.status_code == 401:
    print("refused")
elif resp.status_code == 200:
    try:
        user = resp.json()["user"]
        signed_in = bool(user.get("id"))
    except (ValueError, KeyError, TypeError, AttributeError):
        print("unsure", host, "sent an answer that is not the one Zendesk gives")
        sys.exit(0)
    print("ok " + str(user.get("role") or "unknown") if signed_in else "refused")
else:
    print("unsure", host, "answered", resp.status_code)
'
say "Checking Zendesk..."
zendesk_says="$(python_once -c "$ZENDESK_CHECK_PY" 2>/dev/null | tail -n 1)" || zendesk_says=""
case "$zendesk_says" in
    "ok "*)
        say "Zendesk accepts the email and API token (signed in with the role: ${zendesk_says#ok })." ;;
    refused)
        warn "Zendesk refused the email or API token, so the portal can't read tickets or post to them yet."
        warn "Check ZENDESK_EMAIL and ZENDESK_API_TOKEN in $ENV_FILE, and that token access is switched on in Zendesk"
        warn "(Admin Center > Apps and integrations > APIs > Zendesk API). After a fix: sudo $SELF restart"
        warn "This run goes on: the sites start without it." ;;
    *)
        zendesk_says="${zendesk_says#unsure }"
        warn "couldn't check Zendesk (${zendesk_says:-the check itself did not run}). The email and token were not tested."
        warn "If ZENDESK_SUBDOMAIN in $ENV_FILE is right, this may pass by itself. This run goes on." ;;
esac

# ---------------------------------------------------------------- step 8: migrations
say "Running the database migrations..."
python_once migrations/migrate.py || die "A migration failed (see above). Nothing was started or restarted."

# ---------------------------------------------------------------- step 9: first site login
user_count="$(python_once manage.py user-count | tr -d '[:space:]')" \
    || die "Couldn't count the site logins (the reason is on the line above). Nothing was started or restarted."
[[ "$user_count" =~ ^[0-9]+$ ]] || die "Counting the site logins gave \"$user_count\" instead of a number. Nothing was started or restarted."
# Logins that exist but are all switched off are not "no login yet": making a
# new one is then the wrong offer (the owner's own username would be refused
# as taken). "user-count --all" counts every login, on or off. An older image
# doesn't know --all: then all_count stays empty and this goes on as before.
all_count=""
if [ "$user_count" -eq 0 ]; then
    all_count="$(python_once manage.py user-count --all 2>/dev/null | tr -d '[:space:]')" || all_count=""
    [[ "$all_count" =~ ^[0-9]+$ ]] || all_count=""
fi
NO_LOGIN_YET=0
ALL_LOGINS_OFF=0
if [ "$user_count" -gt 0 ]; then
    say "Site logins: $user_count."
elif [ -n "$all_count" ] && [ "$all_count" -gt 0 ]; then
    ALL_LOGINS_OFF=1
    warn "every site login is switched off ($all_count in all), so nobody can get into the staff portal."
    warn "Switch one back on:  sudo $SELF manage activate-user NAME     (to list them: sudo $SELF users)"
elif [ -n "$(given FIRST_USER)" ] && [ -n "$(given FIRST_USER_PASSWORD)" ]; then
    say "Creating the first site login ($(given FIRST_USER))..."
    name="$(given FIRST_USER_NAME)"
    if printf '%s\n' "$(given FIRST_USER_PASSWORD)" | compose run --rm --no-deps -T --entrypoint python staff \
        manage.py create-user "$(given FIRST_USER)" --name "${name:-$(given FIRST_USER)}" --password-stdin; then
        say "Site login created: $(given FIRST_USER)"
    else
        NO_LOGIN_YET=1
    fi
elif [ "$ASSUME_YES" = 0 ] && [ -t 0 ] && [ -t 1 ]; then
    say "Nobody can log in to the staff portal yet. Create the first site login now"
    say "(a username, the person's name, and a password of 10 characters or more, typed twice):"
    first_user=()
    if [ -n "$(given FIRST_USER)" ]; then first_user=("$(given FIRST_USER)"); fi
    tries=0
    # A mistyped password is common, so ask again (three goes) instead of going on with no login.
    until python_ask manage.py create-user ${first_user[@]+"${first_user[@]}"}; do
        tries=$((tries + 1))
        if [ "$tries" -ge 3 ]; then NO_LOGIN_YET=1; break; fi
        say "That didn't make a login (the reason is on the line above). Once more:"
    done
else
    NO_LOGIN_YET=1
fi
if [ "$NO_LOGIN_YET" = 1 ]; then
    warn "there is no site login yet, so nobody can get into the staff portal. Create one: sudo $SELF create-user"
fi

# ---------------------------------------------------------------- steps 10 and 11: start, wait, check the locks
start_and_check

# ---------------------------------------------------------------- step 12: summary
say ""
say "Done. Both sites are up:"
say "  Staff portal:          https://$TECH_DOMAIN_VALUE"
say "  Customer intake form:  https://$REPAIRS_DOMAIN_VALUE   (only the emailed links open anything there)"
say ""
if [ "$NO_LOGIN_YET" = 1 ]; then
    say "  FIRST: create a site login, or nobody can get in:  sudo $SELF create-user"
fi
if [ "$ALL_LOGINS_OFF" = 1 ]; then
    say "  FIRST: every site login is switched off, so nobody can get in. Switch one on:"
    say "         sudo $SELF manage activate-user NAME     (to list them: sudo $SELF users)"
fi
say "  More site logins:  Settings > Site logins (https://$TECH_DOMAIN_VALUE/admin/), or: sudo $SELF create-user"
say "  Techs still pick their name and type their PIN to post, as before."
if [ -n "$GENERATED_ADMIN_PASSWORD" ]; then
    say "  Settings password: the one generated above (also in $ENV_FILE as ADMIN_PASSWORD)."
fi
say "  Status: sudo $SELF status   Logs: sudo $SELF logs   Stop: sudo $SELF stop"
say "  Update: git pull, then sudo $SELF"
say "  Database: check that this droplet is on the cluster's \"Trusted sources\" list in DigitalOcean. A list"
say "  that is still empty lets anyone on the internet try the database's password; this script can't see the list."
case "$(env_get REPAIR_INTAKE_ENABLED | tr '[:upper:]' '[:lower:]')" in
    1 | true | yes | on)
        say "  Customer intake emails are ON: \"Add to repair queue\" emails the customer a link to the form." ;;
    *)
        say "  Customer intake emails are OFF. Run a live test ticket first (README.md, \"Go-live checklist\"),"
        say "  then set REPAIR_INTAKE_ENABLED=1 in $ENV_FILE and run: sudo $SELF restart" ;;
esac
