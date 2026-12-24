#!/usr/bin/env bash
# Tests of deploy/linode/restore.sh and restore-test.sh against a real Postgres 11 in a throwaway compose project (the
# app services are stand-ins that only sleep):  deploy/linode/tests/restore.test.sh
# Needs docker with compose. Runs on the host (bash 3.2 is enough). The project and its volume are removed at the end.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC=$HERE/..
T=$(mktemp -d)
export SHOONYA_ROOT=$T/root
export COMPOSE_PROJECT_NAME=restore-sh-test-$$
BIN=$SHOONYA_ROOT/backend/deploy/linode
C=$BIN/compose.real.sh
mkdir -p "$BIN" "$T/path"
cp "$SRC/compose.sh" "$C"
cp "$SRC"/restore*.sh "$BIN/"
[ ! -f "$SRC/dump-check.sh" ] || cp "$SRC/dump-check.sh" "$BIN/"
# compose.sh as the scripts under test see it: the real one, unless SHIM asks for a fault.
cat > "$BIN/compose.sh" <<'SHIM'
#!/bin/sh
real=$(dirname "$0")/compose.real.sh
eval "last=\${$#}"
case "${SHIM:-}" in
  swap-lies)   # the swap is done, then the connection "drops"
    if [ "$last" = postgres ]; then "$real" "$@"; exit 3; fi ;;
  drop-fails-once|drop-fails)
    case "$*" in *"DROP DATABASE"*)
      if [ "$SHIM" = drop-fails ] || [ ! -e "$SHOONYA_ROOT/dropped-once" ]; then : > "$SHOONYA_ROOT/dropped-once"; exit 1; fi ;;
    esac ;;
esac
exec "$real" "$@"
SHIM
chmod 755 "$BIN"/*.sh

env_file() { printf 'DB_NAME=%s\n' "$1" > "$SHOONYA_ROOT/.env.prod"; }
env_file main
cat > "$SHOONYA_ROOT/backend/docker-compose-linode.yml" <<'YML'
x-app: &app
  image: postgres:11
  entrypoint: ["sleep", "infinity"]
  init: true
  stop_grace_period: 1s
services:
  db:
    image: postgres:11
    environment:
      POSTGRES_USER: shoonya
      POSTGRES_PASSWORD: throwaway
      POSTGRES_DB: "${DB_NAME}"
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U shoonya -h 127.0.0.1"]
      interval: 1s
      retries: 60
  web: *app
  celery: *app
  celery-low: *app
  celery-beat: *app
  celery-hub:
    <<: *app
    profiles: ["hub"]
volumes:
  pgdata:
YML

cleanup() { "$C" --profile hub down -v >/dev/null 2>&1; rm -rf "$T"; }
trap cleanup EXIT

sql() { "$C" exec -T db psql -U shoonya -d "${2:-main}" -At -v ON_ERROR_STOP=1 -c "$1" </dev/null; }
dbs() { sql "SELECT string_agg(datname, ' ' ORDER BY datname) FROM pg_database WHERE NOT datistemplate" postgres; }
"$C" up -d --wait db >/dev/null 2>&1 || { echo "the db service did not start"; "$C" logs db; exit 1; }
"$C" up -d >/dev/null 2>&1 || { echo "the stack did not start"; exit 1; }

"$C" exec -T db psql -U shoonya -d main -q -v ON_ERROR_STOP=1 >/dev/null <<'SQL' || { echo "seeding failed"; exit 1; }
CREATE TABLE "user"(id serial PRIMARY KEY, name text);
CREATE TABLE organizations_organization(id serial PRIMARY KEY, name text);
CREATE TABLE django_migrations(id serial PRIMARY KEY, app text);
CREATE TABLE notes(id serial PRIMARY KEY, body text);
-- rows whose first column reads like the statements a dump is refused for
CREATE TABLE words(w text PRIMARY KEY);
INSERT INTO words VALUES ('DROP DATABASE main'), ('CREATE DATABASE other'), (E'\\connect main');
DO $$ BEGIN FOR i IN 1..22 LOOP EXECUTE format('CREATE TABLE t%s(id int PRIMARY KEY, u int REFERENCES "user"(id))', i); END LOOP; END $$;
INSERT INTO "user"(name) SELECT 'dumped' || g FROM generate_series(1, 5) g;
INSERT INTO organizations_organization(name) VALUES ('org');
INSERT INTO django_migrations(app) VALUES ('a');
INSERT INTO notes(body) VALUES ('dumped');
SQL

in_db() { "$C" exec -T db sh -c "$1" </dev/null; }
in_db 'pg_dump -U shoonya -d main --no-owner --clean --if-exists' | gzip > "$T/good.sql.gz"
in_db 'pg_dump -U shoonya -d main --no-owner --clean --if-exists --create' | gzip > "$T/create.sql.gz"
in_db 'pg_dumpall -U shoonya --clean --if-exists' | gzip > "$T/all.sql.gz"
# cut short, and a comment in it mentions the closing line
{ gunzip -c "$T/good.sql.gz" | head -n 60; echo "-- the PostgreSQL database dump complete line was lost"; } | gzip > "$T/cut.sql.gz"
# complete, but holds no users
gunzip -c "$T/good.sql.gz" | awk '/^COPY public\."user" / { print; skip = 1; next } skip && $0 != "\\." { next } { skip = 0; print }' \
  | gzip > "$T/nousers.sql.gz"
# complete, and slow to load
gunzip -c "$T/good.sql.gz" | awk '/^COPY / && !done { print "SELECT pg_sleep(60);"; done = 1 } { print }' | gzip > "$T/slow.sql.gz"

fresh() {   # the live database again as dumped, plus one row written since: it tells whether it was touched
  env_file main; "$C" up -d --wait db >/dev/null 2>&1; "$C" up -d >/dev/null 2>&1
  local d
  sql "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname <> 'postgres' AND pid <> pg_backend_pid()" postgres >/dev/null
  for d in $(dbs); do [ "$d" = postgres ] || sql "DROP DATABASE \"$d\"" postgres >/dev/null; done
  sql 'CREATE DATABASE main' postgres >/dev/null
  gunzip -c "$T/good.sql.gz" | "$C" exec -T db psql -U shoonya -d main -q -v ON_ERROR_STOP=1 >/dev/null
  sql "INSERT INTO notes(body) VALUES ('since the dump')" >/dev/null
  rm -f "$SHOONYA_ROOT/dropped-once"
}

CASE_FAILS=0; passed=0; total=0; OUT=""; RC=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
restore() { OUT=$(bash "$BIN/restore.sh" "$T/$1" 2>&1); RC=$?; }
failed() { [ "$RC" != 0 ] || fail "exit 0: $OUT"; }
says() { case "$OUT" in *"$1"*) ;; *) fail "the output does not say '$1': $OUT" ;; esac; }
says_not() { case "$OUT" in *"$1"*) fail "the output says '$1': $OUT" ;; esac; }
untouched() {
  [ "$(sql "SELECT count(*) FROM notes WHERE body = 'since the dump'" 2>&1)" = 1 ] || fail "the live database was changed or is gone"
}
only_live() { [ "$(dbs)" = "main postgres" ] || fail "databases: $(dbs)"; }
swapped() {
  [ "$(sql 'SELECT count(*) FROM notes')" = 1 ] || fail "the live database does not hold the dump"
  case "$(dbs)" in "main main_before_restore_"*" postgres") ;; *) fail "databases: $(dbs)" ;; esac
}
running() { "$C" ps --status running --services 2>/dev/null | grep -cx "$1"; }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); fresh; "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; fi
}

restores_a_dump_and_keeps_the_old_database() {
  restore good.sql.gz
  [ "$RC" = 0 ] || fail "exit $RC: $OUT"
  swapped
  [ "$(running web)" = 0 ] || fail "web is still running"
  [ "$(sql 'SELECT count(*) FROM words')" = 3 ] || fail "rows that read like statements were lost"
  says "up -d --build"; says "FLUSHALL"
}
refuses_a_dump_made_with_create() {
  restore create.sql.gz; failed; untouched; only_live; [ "$(running web)" = 1 ] || fail "web was stopped"
}
refuses_a_dump_of_the_whole_cluster() { restore all.sql.gz; failed; untouched; only_live; }
refuses_a_cut_dump_that_mentions_the_closing_line() { restore cut.sql.gz; failed; untouched; only_live; says "cut short"; }
refuses_a_dump_without_users() { restore nousers.sql.gz; failed; untouched; only_live; says "no users"; }
refuses_without_room_for_a_second_copy() {
  OUT=$(RESTORE_MARGIN_MB=999999999 bash "$BIN/restore.sh" "$T/good.sql.gz" 2>&1); RC=$?
  failed; untouched; only_live; says "free disk"; says_not "loading"
}
refuses_a_database_name_too_long_to_rename() {
  env_file a_database_name_of_34_characters__; "$C" up -d --wait db >/dev/null 2>&1
  restore good.sql.gz; failed; says "too long"
  env_file main; "$C" up -d --wait db >/dev/null 2>&1; untouched; only_live
}
does_not_drop_a_database_it_did_not_create() {
  sql 'CREATE DATABASE main_restore_20000101000000' postgres >/dev/null
  printf '#!/bin/sh\necho 20000101000000\n' > "$T/path/date"; chmod 755 "$T/path/date"
  OUT=$(PATH="$T/path:$PATH" bash "$BIN/restore.sh" "$T/good.sql.gz" 2>&1); RC=$?
  failed; untouched
  [ "$(dbs)" = "main main_restore_20000101000000 postgres" ] || fail "databases: $(dbs)"
}
says_the_swap_happened_when_only_psql_failed() {
  OUT=$(SHIM=swap-lies bash "$BIN/restore.sh" "$T/good.sql.gz" 2>&1); RC=$?
  [ "$RC" = 0 ] || fail "exit $RC"
  says "did happen"; says "DONE"; says_not "was not changed"; swapped
}
leaves_the_database_alone_when_something_is_connected() {
  "$C" exec -T db psql -U shoonya -d main -c 'SELECT pg_sleep(40)' </dev/null >/dev/null 2>&1 &
  local holder=$!
  sleep 2
  restore good.sql.gz; failed; says "was not changed"; untouched; only_live
  sql "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep%' AND pid <> pg_backend_pid()" postgres >/dev/null
  wait "$holder" 2>/dev/null
}
drops_the_unfinished_database_after_an_interrupt() {
  local pid i=0
  set -m   # a process group of its own, so that the signal reaches what Ctrl-C would reach
  bash "$BIN/restore.sh" "$T/slow.sql.gz" > "$T/int.log" 2>&1 &
  pid=$!
  set +m
  while [ "$(sql "SELECT count(*) FROM pg_stat_activity WHERE datname LIKE 'main_restore%' AND query LIKE 'SELECT pg_sleep%'" postgres)" != 1 ]; do
    i=$((i + 1)); [ "$i" -lt 60 ] || { fail "the load never started: $(cat "$T/int.log")"; break; }; sleep 0.5
  done
  kill -INT -- "-$pid" 2>/dev/null
  wait "$pid"; RC=$?; OUT=$(cat "$T/int.log")
  failed; says "was not changed"; untouched; only_live
}
retries_the_drop_of_the_unfinished_database() {
  { gunzip -c "$T/good.sql.gz" | awk '/^COPY / && !done { print "SELECT broken;"; done = 1 } { print }'; } | gzip > "$T/bad.sql.gz"
  OUT=$(SHIM=drop-fails-once bash "$BIN/restore.sh" "$T/bad.sql.gz" 2>&1); RC=$?
  failed; untouched; only_live
}
says_how_to_drop_a_database_it_could_not_drop() {
  { gunzip -c "$T/good.sql.gz" | awk '/^COPY / && !done { print "SELECT broken;"; done = 1 } { print }'; } | gzip > "$T/bad.sql.gz"
  OUT=$(SHIM=drop-fails bash "$BIN/restore.sh" "$T/bad.sql.gz" 2>&1); RC=$?
  failed; untouched; says "DROP DATABASE"; says "main_restore_"
}
restore_test_refuses_a_dump_that_reaches_the_live_database() {
  OUT=$(bash "$BIN/restore-test.sh" "$T/create.sql.gz" 2>&1); RC=$?
  failed; untouched; only_live
}
restore_test_passes_a_good_dump() {
  OUT=$(bash "$BIN/restore-test.sh" "$T/good.sql.gz" 2>&1); RC=$?
  [ "$RC" = 0 ] || fail "exit $RC: $OUT"
  says "RESTORE TEST PASSED"; untouched; only_live
}

for c in restores_a_dump_and_keeps_the_old_database refuses_a_dump_made_with_create refuses_a_dump_of_the_whole_cluster \
  refuses_a_cut_dump_that_mentions_the_closing_line refuses_a_dump_without_users refuses_without_room_for_a_second_copy \
  refuses_a_database_name_too_long_to_rename does_not_drop_a_database_it_did_not_create \
  says_the_swap_happened_when_only_psql_failed leaves_the_database_alone_when_something_is_connected \
  drops_the_unfinished_database_after_an_interrupt retries_the_drop_of_the_unfinished_database \
  says_how_to_drop_a_database_it_could_not_drop restore_test_refuses_a_dump_that_reaches_the_live_database \
  restore_test_passes_a_good_dump; do
  run_case "$c"
done

echo "restore.test.sh: $passed/$total cases passed"
[ "$passed" = "$total" ]
