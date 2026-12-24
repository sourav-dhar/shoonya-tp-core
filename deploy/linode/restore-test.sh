#!/bin/bash
# Prove a dump restores: load it into a scratch database, sanity-check it, then drop the scratch database.
# The live database is never touched.
#   sudo /opt/shoonya/backend/deploy/linode/restore-test.sh [/var/backups/shoonya/shoonya-<stamp>.sql.gz]
# Without an argument the newest dump in /var/backups/shoonya is used.
set -euo pipefail

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/shoonya}"
COMPOSE="$ROOT/backend/deploy/linode/compose.sh"
# shellcheck source=deploy/linode/dump-check.sh
. "$(dirname "${BASH_SOURCE[0]}")/dump-check.sh"

dump="${1:-$(ls -1t "$BACKUP_DIR"/shoonya-*.sql.gz | head -n1)}"
[ -f "$dump" ] || { echo "no dump found" >&2; exit 1; }
# before anything is loaded: a dump made with --create would leave the scratch database and replace the live one
check_dump "$dump" >/dev/null || { echo "RESTORE TEST FAILED" >&2; exit 1; }
scratch="restore_test_$(date -u +%Y%m%d%H%M%S)"

psql_db() {  # psql_db <database> [psql args...]; reads SQL from stdin when no -c is given
  local db="$1"; shift
  "$COMPOSE" exec -T db sh -c 'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -q -d "$0" "$@"' "$db" "$@"
}
cleanup() { psql_db postgres -c "DROP DATABASE IF EXISTS $scratch" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "restoring $dump into scratch database $scratch"
psql_db postgres -c "CREATE DATABASE $scratch"
gunzip -c "$dump" | psql_db "$scratch" >/dev/null

tables="$(psql_db "$scratch" -At -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")"
users="$(psql_db "$scratch" -At -c "SELECT count(*) FROM \"user\"")"
orgs="$(psql_db "$scratch" -At -c "SELECT count(*) FROM organizations_organization")"
migrations="$(psql_db "$scratch" -At -c "SELECT count(*) FROM django_migrations")"
echo "restored: public tables=$tables users=$users organizations=$orgs django_migrations=$migrations"

[ "$tables" -gt 20 ] && [ "$migrations" -gt 0 ] || { echo "RESTORE TEST FAILED: dump looks empty" >&2; exit 1; }
echo "RESTORE TEST PASSED (scratch database dropped)"
