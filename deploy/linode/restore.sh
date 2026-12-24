#!/bin/bash
# Real restore: replace the live database with a dump. DESTRUCTIVE: what was written after the dump is not in it.
#   sudo /opt/shoonya/backend/deploy/linode/restore.sh /var/backups/shoonya/shoonya-<stamp>.sql.gz
# The dump is loaded into a new, empty database, never into the one in use: its DROP statements name only what the dump
# holds, so a table added since (by a later migration) stops the load half way. Only after a complete load are the app
# services stopped and the two databases swapped by name. The old one is kept as <db>_before_restore_<stamp>.
# Until the swap, a failure leaves the live database as it was. The services are left stopped: clear the queued tasks,
# put the code that goes with the dump in place, then `compose.sh up -d --build` (docs/DEPLOY_LINODE.md "Backup and
# restore"). RESTORE_MARGIN_MB (default 1024) is the free disk to leave over while the second copy is loaded.
set -euo pipefail

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
COMPOSE="$ROOT/backend/deploy/linode/compose.sh"
# shellcheck source=deploy/linode/dump-check.sh
. "$(dirname "${BASH_SOURCE[0]}")/dump-check.sh"

say() { echo "restore: $*"; }
die() { echo "restore: $*" >&2; exit 1; }

[ "$#" -eq 1 ] || die "usage: restore.sh <dump.sql.gz>"
dump="$1"
[ -f "$dump" ] || die "no such dump: $dump"
margin="${RESTORE_MARGIN_MB:-1024}"
case "$margin" in ''|*[!0-9]*) die "RESTORE_MARGIN_MB must be a number of megabytes: $margin" ;; esac
dump_bytes="$(check_dump "$dump")" || die "nothing was loaded"

psql_db() {  # psql_db <database> [psql args...]; reads SQL from stdin when no -c is given
  local db="$1"; shift
  "$COMPOSE" exec -T db sh -c 'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -q -d "$0" "$@"' "$db" "$@"
}

live="$("$COMPOSE" exec -T db sh -c 'printf %s "$POSTGRES_DB"' </dev/null)" \
  || die "the db service is not running (compose.sh up -d db)"
case "$live" in ''|*[!A-Za-z0-9_-]*) die "unexpected database name in the db service: '$live'" ;; esac
# Postgres cuts a name at 63 characters without failing; _before_restore_<stamp> takes 30 of them.
[ "${#live}" -le 33 ] || die "the database name $live is too long to keep a copy under another name (33 characters at most)"
stamp="$(date -u +%Y%m%d%H%M%S)"
new="${live}_restore_$stamp"
old="${live}_before_restore_$stamp"

# The dump is loaded next to the live database, so the disk must hold both; a full disk stops Postgres altogether.
live_bytes="$(psql_db postgres -At -c "SELECT pg_database_size('$live')" </dev/null)" || die "could not size $live"
free_kb="$("$COMPOSE" exec -T db sh -c 'df -Pk "$PGDATA"' </dev/null | awk 'END { print $4 }')"
case "$free_kb" in ''|*[!0-9]*) die "could not read the free disk space of the db service" ;; esac
need_kb=$(( (live_bytes > dump_bytes ? live_bytes : dump_bytes) / 1024 + margin * 1024 ))
[ "$free_kb" -ge "$need_kb" ] || die "not enough free disk for a second copy: $((need_kb / 1024)) MB wanted," \
  "$((free_kb / 1024)) MB free. Drop old *_before_restore_* databases, or lower RESTORE_MARGIN_MB (now $margin)."

created=0    # this run made $new
stopped=0    # this run stopped the app services
swapping=0   # the swap was sent to Postgres
finished=0

old_exists() {  # 1 or 0; nothing when the databases cannot be listed
  psql_db postgres -At -c "SELECT count(*) FROM pg_database WHERE datname = '$old'" </dev/null 2>/dev/null
}
drop_new() {
  local _
  for _ in 1 2 3 4 5; do
    # an interrupted load can still be running inside the server: end it, or the database cannot be dropped
    psql_db postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$new'" \
      -c "DROP DATABASE IF EXISTS \"$new\"" </dev/null >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}
cleanup() {
  [ "$finished" = 1 ] && return 0
  set +e
  trap '' HUP INT TERM PIPE
  local left=0 state=0
  # Drop first: without $new, a swap still under way inside the server cannot go through. Then look.
  if [ "$created" = 1 ]; then drop_new || left=1; fi
  if [ "$swapping" = 1 ]; then state="$(old_exists)"; fi
  case "$state" in
    1) say "stopped early, but the swap DID happen: $live now holds the dump, and what it held before is kept as" \
         "$old. The app services are stopped." >&2
       return ;;
    0) say "FAILED. The database $live was not changed." >&2
       [ "$stopped" = 0 ] || say "The app services are stopped; 'compose.sh start' brings them back." >&2 ;;
    *) say "FAILED, and the databases could not be listed. Before starting anything, see whether $old exists (psql -l):" \
         "if it does, the swap happened." >&2 ;;
  esac
  [ "$left" = 0 ] || say "could not drop the unfinished database $new. Drop it by hand: compose.sh exec -T db sh -c" \
    "'psql -U \"\$POSTGRES_USER\" -d postgres -c \"DROP DATABASE \\\"$new\\\"\"'" >&2
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 141' PIPE

say "loading $dump into the new database $new"
created=1
psql_db postgres -c "CREATE DATABASE \"$new\"" </dev/null || { created=0; die "could not create the database $new"; }
gunzip -c "$dump" | psql_db "$new" >/dev/null

tables="$(psql_db "$new" -At -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'" </dev/null)"
users="$(psql_db "$new" -At -c 'SELECT count(*) FROM "user"' </dev/null)"
orgs="$(psql_db "$new" -At -c "SELECT count(*) FROM organizations_organization" </dev/null)"
migrations="$(psql_db "$new" -At -c "SELECT count(*) FROM django_migrations" </dev/null)"
say "loaded public tables=$tables users=$users organizations=$orgs django_migrations=$migrations"
[ "$tables" -gt 20 ] && [ "$migrations" -gt 0 ] || die "the dump looks empty"
[ "$users" -gt 0 ] || die "the dump has no users (taken before there was any data?): not restored"

# Everything that holds a connection to the database. celery-hub is there only in a tree that has hub-io.
services="$("$COMPOSE" --profile hub config --services </dev/null)"
writers=()
for s in web celery celery-low celery-beat celery-hub; do
  case $'\n'"$services"$'\n' in *$'\n'"$s"$'\n'*) writers+=("$s") ;; esac
done
say "stopping ${writers[*]}"
stopped=1
"$COMPOSE" --profile hub stop "${writers[@]}" </dev/null

say "swapping the databases"
swapping=1
if ! psql_db postgres >/dev/null <<SQL
BEGIN;
ALTER DATABASE "$live" RENAME TO "$old";
ALTER DATABASE "$new" RENAME TO "$live";
COMMIT;
SQL
then
  # an error here does not say that nothing happened (the connection can drop after the COMMIT): ask the server
  [ "$(old_exists)" = 1 ] || die "could not swap: is something else still connected to $live?"
  say "psql reported an error, but the swap did happen."
fi
finished=1

say "DONE. $live now holds the dump; what it held before is kept as $old."
say "The app services are STOPPED. Before you start them:"
say "  1. clear the tasks queued for the replaced database: compose.sh exec -T redis redis-cli FLUSHALL"
say "  2. put the code that goes with this dump in place, then: compose.sh up -d --build"
say "  Do not use 'compose.sh start' for older code: it runs migrate again from the newer containers."
