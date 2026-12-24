#!/bin/bash
# Real restore: replace the live database with a dump. DESTRUCTIVE: what was written after the dump is not in it.
#   sudo /opt/shoonya/backend/deploy/linode/restore.sh /var/backups/shoonya/shoonya-<stamp>.sql.gz
# The dump is loaded into a new, empty database, never into the one in use: its DROP statements name only what the dump
# holds, so a table added since (by a later migration) stops the load half way. Only after a complete load are the app
# services stopped and the two databases swapped by name. The old one is kept as <db>_before_restore_<stamp>.
# Until the swap, a failure leaves the live database as it was. The services are left stopped: put the code that goes
# with the dump in place, then `compose.sh up -d` (docs/DEPLOY_LINODE.md "Backup and restore").
set -euo pipefail

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
COMPOSE="$ROOT/backend/deploy/linode/compose.sh"

die() { echo "restore: $*" >&2; exit 1; }

[ "$#" -eq 1 ] || die "usage: restore.sh <dump.sql.gz>"
dump="$1"
[ -f "$dump" ] || die "no such dump: $dump"
gzip -t "$dump" || die "not a complete gzip file: $dump"
# psql loads a dump that was cut short and says nothing, so look for pg_dump's last words.
gunzip -c "$dump" | tail -n 20 | grep -c 'PostgreSQL database dump complete' >/dev/null \
  || die "the dump does not end as a pg_dump does (cut short?): $dump"

psql_db() {  # psql_db <database> [psql args...]; reads SQL from stdin when no -c is given
  local db="$1"; shift
  "$COMPOSE" exec -T db sh -c 'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -q -d "$0" "$@"' "$db" "$@"
}

live="$("$COMPOSE" exec -T db sh -c 'printf %s "$POSTGRES_DB"' </dev/null)" \
  || die "the db service is not running (compose.sh up -d db)"
[ -n "$live" ] || die "the db service has no POSTGRES_DB"
stamp="$(date -u +%Y%m%d%H%M%S)"
new="${live}_restore_$stamp"
old="${live}_before_restore_$stamp"

swapped=0
cleanup() {
  [ "$swapped" = 1 ] && return 0
  psql_db postgres -c "DROP DATABASE IF EXISTS \"$new\"" </dev/null >/dev/null 2>&1 \
    || echo "restore: could not drop the unfinished database $new, drop it by hand" >&2
  echo "restore: FAILED. The database $live was not changed." >&2
}
trap cleanup EXIT

echo "restore: loading $dump into the new database $new"
psql_db postgres -c "CREATE DATABASE \"$new\"" </dev/null
gunzip -c "$dump" | psql_db "$new" >/dev/null

tables="$(psql_db "$new" -At -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'" </dev/null)"
users="$(psql_db "$new" -At -c 'SELECT count(*) FROM "user"' </dev/null)"
orgs="$(psql_db "$new" -At -c "SELECT count(*) FROM organizations_organization" </dev/null)"
migrations="$(psql_db "$new" -At -c "SELECT count(*) FROM django_migrations" </dev/null)"
echo "restore: loaded public tables=$tables users=$users organizations=$orgs django_migrations=$migrations"
[ "$tables" -gt 20 ] && [ "$migrations" -gt 0 ] || die "the dump looks empty"

# Everything that holds a connection to the database. celery-hub is there only in a tree that has hub-io.
services="$("$COMPOSE" --profile hub config --services </dev/null)"
writers=()
for s in web celery celery-low celery-beat celery-hub; do
  case $'\n'"$services"$'\n' in *$'\n'"$s"$'\n'*) writers+=("$s") ;; esac
done
echo "restore: stopping ${writers[*]}"
"$COMPOSE" --profile hub stop "${writers[@]}" </dev/null

echo "restore: swapping the databases"
psql_db postgres >/dev/null <<SQL || die "could not swap: is something else still connected to $live? The services are stopped; 'compose.sh start' brings them back"
BEGIN;
ALTER DATABASE "$live" RENAME TO "$old";
ALTER DATABASE "$new" RENAME TO "$live";
COMMIT;
SQL
swapped=1

echo "restore: DONE. $live now holds the dump; what it held before is kept as $old."
echo "restore: the app services are STOPPED. Put the code that goes with this dump in place, then: compose.sh up -d"
