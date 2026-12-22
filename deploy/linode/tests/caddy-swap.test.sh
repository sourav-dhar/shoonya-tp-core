#!/usr/bin/env bash
# The web server side of the pulled frontend, with the REAL deploy/linode/Caddyfile and the REAL caddy service of
# docker-compose-linode.yml, laid out like the server (needs Docker with compose; runs on the host, bash 3.2 is enough):
#   deploy/linode/tests/caddy-swap.test.sh
# Proven: Caddy serves the release `current` points at; an atomic swap of that relative link changes what is served
# without a restart; /static/* never falls back to index.html; a browser that cached the old index.html gets the new
# one (releases are reproducible: every file has the same fixed modification time, so size alone would separate two
# builds); the security headers stay; the mount is read-only; and compose refuses to (re)create Caddy when the releases
# directory does not exist, leaving the running container alone; and a container from before the puller, reading the new
# Caddyfile after a restart, goes on serving the old directory.
# Uses its own compose project, publishes one random loopback port, and removes only what it created.
# CADDYFILE=<file> / COMPOSE_SRC=<file> test other copies (the mutation proof). Prints PASS <n>/<total> or FAIL lines.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
CADDYFILE=${CADDYFILE:-$REPO/deploy/linode/Caddyfile}
COMPOSE_SRC=${COMPOSE_SRC:-$REPO/docker-compose-linode.yml}
PROJECT=caddyswap-$$-$RANDOM
HOST=app.example.invalid
MTIME=202601010000.00   # the fixed time the release packer gives every file (archive.py MTIME)

command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || { echo "FAIL docker compose is needed" >&2; exit 1; }

T=$(mktemp -d); T=$(cd "$T" && pwd -P)
ROOT=$T/shoonya; R=$ROOT/frontend-releases
compose() {
  env -u APP_HOST -u API_HOST -u FRONTEND_RELEASES_DIR ${RELDIR:+FRONTEND_RELEASES_DIR="$RELDIR"} \
    docker compose -p "$PROJECT" --project-directory "$ROOT/backend" --env-file "$ROOT/.env.prod" \
    -f "$ROOT/backend/docker-compose-linode.yml" -f "$T/override.yml" "$@"
}
RELDIR=""
cleanup() { RELDIR=""; docker rm -f "$PROJECT-old" >/dev/null 2>&1; compose down -v --remove-orphans >/dev/null 2>&1; rm -rf "$T"; }
trap cleanup EXIT

mkdir -p "$ROOT/backend/deploy/linode" "$R/releases"
cp "$CADDYFILE" "$ROOT/backend/deploy/linode/Caddyfile"
cp "$COMPOSE_SRC" "$ROOT/backend/docker-compose-linode.yml"
printf '%s\n' "APP_HOST=http://$HOST" 'API_HOST=http://api.example.invalid' DB_NAME=x DB_USER=x DB_PASSWORD=x > "$ROOT/.env.prod"
# only the published ports differ from the server: one random loopback port instead of 80 and 443
printf '%s\n' 'services:' '  caddy:' '    ports: !override' '      - "127.0.0.1::80"' > "$T/override.yml"

# two releases whose index.html have the same size and the same time, as two CRA builds of one app have
release() {   # <name> <letter> <8-hex hash>
  local d=$R/releases/$1
  mkdir -p "$d/static/js"
  printf '<!doctype html><title>%s</title><script src="/static/js/main.%s.js"></script>\n' "$2" "$3" > "$d/index.html"
  printf 'console.log("%s")\n' "$2" > "$d/static/js/main.$3.js"
  find "$d" -exec touch -t "$MTIME" {} +
}
release a A aaaaaaaa
release b B bbbbbbbb
ln -s releases/a "$R/current"
# The swap as the puller does it: a new relative link beside `current`, renamed over it. It is made from a Linux
# container: a swap made by the macOS host itself is not seen through Docker Desktop's file sharing, which caches the
# target of a symlink (the server has no such layer).
swap() { docker run --rm -v "$R:/r" caddy:2-alpine sh -c 'ln -s "releases/$1" /r/current.new && mv -T /r/current.new /r/current' sh "$1" || fail "the swap failed"; }

CASE_FAILS=0; passed=0; total=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; fi
}

PORT=""
# get <path> [curl args]: sets CODE, BODY and HEAD
get() {
  local path=$1; shift
  CODE=$(curl -s --max-time 10 -H "Host: $HOST" -D "$T/head" -o "$T/body" -w '%{http_code}' "$@" "http://127.0.0.1:$PORT$path")
  BODY=$(cat "$T/body" 2>/dev/null); HEAD=$(tr -d '\r' < "$T/head" 2>/dev/null); rm -f "$T/body" "$T/head"
}
header() { printf '%s\n' "$HEAD" | grep -i "^$1:" | head -n 1 | sed 's/^[^:]*: *//'; }
caddy_id() { compose ps -q caddy; }
wait_up() {
  local _
  PORT=$(compose port caddy 80 2>/dev/null | sed 's/.*://')
  for _ in $(seq 1 50); do get /; [ "$CODE" != 000 ] && return 0; sleep 0.2; done
  return 1
}

if ! out=$(compose up -d --no-deps caddy 2>&1); then echo "FAIL could not start caddy: $(printf '%s' "$out" | tail -n 3)"; exit 1; fi
wait_up || { echo "FAIL caddy does not answer: $(compose logs caddy 2>&1 | tail -n 5)"; exit 1; }

serves_the_current_release() {
  get /; assert_eq "$CODE" 200 "status of /"
  case "$BODY" in *'<title>A</title>'*) ;; *) fail "/ is not release a: ${BODY:-empty}" ;; esac
  get /anything/deeper; assert_eq "$CODE" 200 "deep path"
  case "$BODY" in *'<title>A</title>'*) ;; *) fail "a deep path does not fall back to index.html" ;; esac
  get /static/js/main.aaaaaaaa.js; assert_eq "$CODE" 200 "the main bundle of release a"
}

headers_are_kept() {
  get /
  case "$(header content-security-policy)" in *"script-src 'self'"*) ;; *) fail "no enforced script-src 'self'" ;; esac
  assert_eq "$(header cache-control)" no-cache "Cache-Control of /"
  assert_eq "$(header x-frame-options)" SAMEORIGIN "X-Frame-Options"
  get /static/js/main.aaaaaaaa.js
  assert_eq "$(header cache-control)" 'public, max-age=31536000, immutable' "Cache-Control of a static file"
}

swap_is_served_without_a_restart() {
  local before started etag modified
  before=$(caddy_id); started=$(docker inspect -f '{{.State.StartedAt}}' "$before")
  get /; etag=$(header etag); modified=$(header last-modified)
  swap b
  get /; assert_eq "$CODE" 200 "status after the swap"
  case "$BODY" in *'<title>B</title>'*) ;; *) fail "/ is not release b after the swap: ${BODY:-empty}" ;; esac
  assert_eq "$(docker inspect -f '{{.State.StartedAt}}' "$(caddy_id)")" "$started" "caddy was not restarted"
  # a browser that holds release a asks again with whatever validators it was given
  if [ -n "$etag" ]; then get / -H "If-None-Match: $etag"; assert_eq "$CODE" 200 "revalidation with the old ETag"; fi
  if [ -n "$modified" ]; then get / -H "If-Modified-Since: $modified"; assert_eq "$CODE" 200 "revalidation with the old Last-Modified"; fi
}

a_cached_index_is_never_confirmed() {
  # whatever a browser holds (also from the hand-built site served before this change), index.html is sent again
  get /; assert_eq "$(header etag)" "" "ETag on index.html"; assert_eq "$(header last-modified)" "" "Last-Modified on index.html"
  get / -H 'If-Modified-Since: Thu, 01 Jan 2026 00:00:00 GMT'; assert_eq "$CODE" 200 "If-Modified-Since with the packer's time"
  get / -H 'If-Modified-Since: Fri, 01 Jan 2100 00:00:00 GMT'; assert_eq "$CODE" 200 "If-Modified-Since in the future"
  get / -H 'If-None-Match: *'; assert_eq "$CODE" 200 "If-None-Match: *"
  get /some/route -H 'If-Modified-Since: Fri, 01 Jan 2100 00:00:00 GMT'; assert_eq "$CODE" 200 "the SPA fallback"
}

static_never_falls_back_to_index() {
  get /static/js/main.aaaaaaaa.js; assert_eq "$CODE" 404 "a chunk the live release does not hold"
  case "$BODY" in *'<title>'*) fail "a missing static file was answered with index.html" ;; esac
  get /static/js/main.bbbbbbbb.js; assert_eq "$CODE" 200 "the main bundle of release b"
}

the_mount_is_read_only() {
  local id; id=$(caddy_id)
  assert_eq "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/srv/frontend-releases"}}{{.Type}} rw={{.RW}}{{end}}{{end}}' "$id")" 'bind rw=false' "the releases mount"
  assert_eq "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/srv/frontend"}}old{{end}}{{end}}' "$id")" "" "the old /srv/frontend mount"
  ! docker exec "$id" touch /srv/frontend-releases/x 2>/dev/null || fail "caddy can write the releases directory"
}

# `frontend-puller-install.sh --enable` finds the container by these labels and reads these mount lines
the_install_can_see_what_the_running_caddy_mounts() {
  local id
  id=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=caddy)
  [ -n "$id" ] || { fail "the label filters find no caddy container"; return; }
  grep -qE "^/srv/frontend-releases (/host_mnt)?$R\$" <<<"$(docker inspect -f '{{range .Mounts}}{{println .Destination .Source}}{{end}}' "$id")" \
    || fail "no '/srv/frontend-releases $R' among the mounts: $(docker inspect -f '{{range .Mounts}}{{println .Destination .Source}}{{end}}' "$id" | tr '\n' '|')"
}

a_missing_releases_directory_is_refused() {
  local before; before=$(caddy_id)
  RELDIR=$T/no-such-directory
  if compose up -d --force-recreate --no-deps caddy >/dev/null 2>&1; then fail "compose (re)created caddy over a missing releases directory"; fi
  RELDIR=""
  [ ! -e "$T/no-such-directory" ] || fail "docker created the missing directory"
  assert_eq "$(docker inspect -f '{{.State.Running}}' "$before" 2>/dev/null)" true "the old caddy container still runs"
  get /; assert_eq "$CODE" 200 "the site is still served"
}

# A backend deploy that copies the new Caddyfile before the install leaves the old container (old mount, no
# FRONTEND_ROOT) reading it after any restart: it must go on serving the hand-built site.
a_container_from_before_the_puller_keeps_serving_with_the_new_caddyfile() {
  local name=$PROJECT-old port _ code=""
  mkdir -p "$T/oldsite"; printf 'OLD SITE\n' > "$T/oldsite/index.html"
  docker run -d --rm --name "$name" -p 127.0.0.1::80 -e APP_HOST="http://$HOST" -e API_HOST=http://api.example.invalid \
    -v "$ROOT/backend/deploy/linode/Caddyfile:/etc/caddy/Caddyfile:ro" -v "$T/oldsite:/srv/frontend:ro" caddy:2-alpine >/dev/null \
    || { fail "could not start the old-style container"; return; }
  port=$(docker port "$name" 80 | head -n 1 | sed 's/.*://')
  for _ in $(seq 1 50); do code=$(curl -s --max-time 5 -H "Host: $HOST" -o "$T/oldbody" -w '%{http_code}' "http://127.0.0.1:$port/"); [ "$code" != 000 ] && break; sleep 0.2; done
  assert_eq "$code" 200 "status of the old-style container"
  assert_eq "$(cat "$T/oldbody" 2>/dev/null)" "OLD SITE" "what it serves"
  docker rm -f "$name" >/dev/null 2>&1 || true
}

run_case serves_the_current_release
run_case headers_are_kept
run_case swap_is_served_without_a_restart
run_case a_cached_index_is_never_confirmed
run_case static_never_falls_back_to_index
run_case the_mount_is_read_only
run_case the_install_can_see_what_the_running_caddy_mounts
run_case a_missing_releases_directory_is_refused
run_case a_container_from_before_the_puller_keeps_serving_with_the_new_caddyfile
if [ "$passed" = "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAILED $((total - passed)) of $total"; exit 1
