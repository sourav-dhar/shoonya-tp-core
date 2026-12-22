#!/usr/bin/env bash
# Tests of the guard in deploy/linode/compose.sh, with a stub `docker` that only records its arguments (runs on the
# host, bash 3.2 is enough):  deploy/linode/tests/compose-guard.test.sh
# `up` and `create` must be refused BEFORE docker is called while the frontend releases are not there: compose would
# otherwise recreate web and the workers, fail at Caddy and leave them stopped. COMPOSE_SH=<file> tests another copy.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
COMPOSE_SH=${COMPOSE_SH:-$HERE/../compose.sh}
REPO=$(cd "$HERE/../../.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s/docker.log"\n' "$T" > "$T/bin/docker"; chmod 755 "$T/bin/docker"

CASE_FAILS=0; passed=0; total=0; n=0; ROOT=""; OUT=""; RC=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
new_server() {   # a server tree with the compose file of this change, and nothing else
  n=$((n + 1)); ROOT=$T/$n; mkdir -p "$ROOT/backend/deploy/linode"; : > "$ROOT/.env.prod"; : > "$T/docker.log"
  cp "$REPO/docker-compose-linode.yml" "$ROOT/backend/"; cp "$REPO/deploy/linode/Caddyfile" "$ROOT/backend/deploy/linode/"
}
compose_sh() {
  OUT=$(env -u FRONTEND_RELEASES_DIR PATH="$T/bin:$PATH" SHOONYA_ROOT="$ROOT" ${EXTRA:+"$EXTRA"} sh "$COMPOSE_SH" "$@" 2>&1); RC=$?
}
EXTRA=""
refused() {
  : > "$T/docker.log"; compose_sh "$@"
  [ "$RC" != 0 ] || fail "'$*' was not refused"
  [ ! -s "$T/docker.log" ] || fail "'$*' reached docker"
  case "$OUT" in *frontend*) ;; *) fail "'$*': the message does not say why: $OUT" ;; esac
}
passes() {
  : > "$T/docker.log"; compose_sh "$@"
  [ "$RC" = 0 ] || fail "'$*' was refused: $OUT"
  case "$(cat "$T/docker.log")" in "compose --project-directory $ROOT/backend --env-file $ROOT/.env.prod -f $ROOT/backend/docker-compose-linode.yml $*") ;;
    *) fail "'$*': docker got: $(cat "$T/docker.log")" ;; esac
}
release() { mkdir -p "$1/releases/a"; : > "$1/releases/a/index.html"; ln -s releases/a "$1/current"; }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; fi
}

refuses_up_and_create_before_the_install() {
  new_server
  refused up -d --build; refused up -d --force-recreate --no-deps caddy; refused create
  refused --profile x up -d; refused -p other --ansi never up
  refused up -d; case "$OUT" in *"compose.sh start"*) ;; *) fail "the message does not offer 'compose.sh start': $OUT" ;; esac
}
# `down` or `rm` would remove containers that `up` then refuses to create again: the site would stay down
refuses_to_remove_containers_it_could_not_create_again() {
  new_server
  refused down; refused down --remove-orphans; refused rm -sf caddy; refused -p other down
  release "$ROOT/frontend-releases"
  passes down; passes rm -sf caddy
}
other_commands_are_not_touched() {
  new_server
  passes ps; passes exec -T web true; passes logs --tail 5 web; passes config --quiet; passes pull db
  passes exec web echo up; passes exec web echo down; passes stop; passes start; passes restart web; passes build web
}
allows_up_once_a_release_is_current() {
  new_server; release "$ROOT/frontend-releases"
  passes up -d --build; passes create
}
refuses_to_replace_a_hand_built_site_with_nothing() {
  new_server; mkdir -p "$ROOT/frontend-releases/releases" "$ROOT/frontend"; : > "$ROOT/frontend/index.html"
  refused up -d
}
allows_a_new_server_without_any_frontend_yet() {
  new_server; mkdir -p "$ROOT/frontend-releases/releases"
  passes up -d --build
}
leaves_the_compose_file_from_before_the_puller_alone() {
  new_server
  printf 'services:\n  caddy:\n    volumes:\n      - ${FRONTEND_DIR:-../frontend}:/srv/frontend:ro\n' > "$ROOT/backend/docker-compose-linode.yml"
  passes up -d --build; passes down
}
# the new compose file next to a Caddyfile from before it: the old Caddyfile serves a directory that is no longer mounted
refuses_the_new_compose_file_without_the_new_caddyfile() {
  new_server; release "$ROOT/frontend-releases"
  printf 'x {\n\troot * /srv/frontend\n\t# FRONTEND_ROOT is only mentioned here\n}\n' > "$ROOT/backend/deploy/linode/Caddyfile"
  refused up -d
  case "$OUT" in *Caddyfile*) ;; *) fail "the message does not name the Caddyfile: $OUT" ;; esac
}
honours_the_releases_directory_setting() {
  new_server; release "$ROOT/elsewhere"
  printf 'FRONTEND_RELEASES_DIR=%s\n' "$ROOT/elsewhere" > "$ROOT/.env.prod"
  passes up -d
  local value
  for value in "\"$ROOT/elsewhere\"" "'$ROOT/elsewhere'" '"../elsewhere"' "$ROOT/elsewhere$(printf '\r')"; do
    printf 'FRONTEND_RELEASES_DIR=%s\n' "$value" > "$ROOT/.env.prod"; passes up -d
  done
  : > "$ROOT/.env.prod"; EXTRA="FRONTEND_RELEASES_DIR=../elsewhere"; passes up -d; EXTRA=""
}

run_case refuses_up_and_create_before_the_install
run_case other_commands_are_not_touched
run_case allows_up_once_a_release_is_current
run_case refuses_to_replace_a_hand_built_site_with_nothing
run_case allows_a_new_server_without_any_frontend_yet
run_case leaves_the_compose_file_from_before_the_puller_alone
run_case refuses_to_remove_containers_it_could_not_create_again
run_case refuses_the_new_compose_file_without_the_new_caddyfile
run_case honours_the_releases_directory_setting
if [ "$passed" = "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAILED $((total - passed)) of $total"; exit 1
