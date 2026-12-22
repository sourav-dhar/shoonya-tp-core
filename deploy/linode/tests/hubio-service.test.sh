#!/usr/bin/env bash
# The hubio service of docker-compose-linode.yml as compose reads it, through deploy/linode/compose.sh (needs Docker with
# compose and python3; runs on the host, bash 3.2 is enough; creates no container, network or volume):
#   deploy/linode/tests/hubio-service.test.sh
# Proven: hub-io, its own Redis (hubredis) and the Django worker of its messages (celery-hub) are off unless the `hub`
# profile is chosen (in .env.prod or on the command line), so a normal deploy neither builds nor starts them; hub-io is
# hardened and limited and gets nothing of .env.prod but the password of hubredis; the only container it shares a network
# with is hubredis, so it cannot reach the platform's Redis, Postgres or web; the platform's Redis is as it was.
# COMPOSE_SRC=<file> tests another copy of the compose file. Prints PASS <n>/<total> or FAIL lines.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
COMPOSE_SRC=${COMPOSE_SRC:-$REPO/docker-compose-linode.yml}
command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || { echo "FAIL docker compose is needed" >&2; exit 1; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
ROOT=""; n=0; CASE_FAILS=0; passed=0; total=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
new_server() {
  n=$((n + 1)); ROOT=$T/$n; mkdir -p "$ROOT/backend/deploy/linode"
  cp "$COMPOSE_SRC" "$ROOT/backend/docker-compose-linode.yml"
  printf '%s\n' APP_HOST=app.example.invalid API_HOST=api.example.invalid DB_NAME=x DB_USER=x \
    DB_PASSWORD=SENTINEL-db-password SECRET_KEY=SENTINEL-secret-key HUB_REDIS_PASSWORD=SENTINEL-hub-password \
    "$@" > "$ROOT/.env.prod"
}
compose_sh() { env -u COMPOSE_PROFILES -u FRONTEND_RELEASES_DIR SHOONYA_ROOT="$ROOT" sh "$HERE/../compose.sh" "$@"; }
services() { compose_sh "$@" config --services 2>"$T/err" | sort | tr '\n' ' '; }
EVERYTHING_ELSE="caddy celery celery-beat celery-low db migrate redis web "
WITH_HUBIO="caddy celery celery-beat celery-hub celery-low db hubio hubredis migrate redis web "
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; fi
}

off_by_default() {
  new_server
  assert_eq "$(services)" "$EVERYTHING_ELSE" "services of a server that chose nothing ($(cat "$T/err"))"
  # a token file alone switches nothing on
  printf 'X=1\n' > "$ROOT/hub.env"
  assert_eq "$(services)" "$EVERYTHING_ELSE" "services with only hub.env present"
}

on_with_the_profile() {
  new_server COMPOSE_PROFILES=hub
  assert_eq "$(services)" "$WITH_HUBIO" "services with COMPOSE_PROFILES=hub in .env.prod, without hub.env ($(cat "$T/err"))"
  new_server
  assert_eq "$(services --profile hub)" "$WITH_HUBIO" "services with --profile hub"
}

# reads `compose config` as JSON and runs the assertions of the python program on stdin
check_config() {
  compose_sh --profile hub config --format json > "$T/config.json" 2>"$T/err" || { fail "compose config failed: $(cat "$T/err")"; return; }
  local out
  out=$(python3 -I - "$T/config.json" 2>&1) || fail "$out"
}

hubio_is_hardened_and_limited() {
  new_server
  check_config <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))["services"]["hubio"]
want = {"read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "user": "10001:10001",
        "restart": "unless-stopped"}
bad = {k: s.get(k) for k, v in want.items() if s.get(k) != v}
if int(s.get("mem_limit", 0)) != 512 * 1024 * 1024:
    bad["mem_limit"] = s.get("mem_limit")
if int(s.get("pids_limit", 0)) != 128:
    bad["pids_limit"] = s.get("pids_limit")
if s.get("tmpfs") != ["/tmp:size=64m,mode=1777"]:
    bad["tmpfs"] = s.get("tmpfs")
for k in ("ports", "cap_add", "privileged", "network_mode", "extra_hosts", "devices", "pid", "ipc"):
    if s.get(k):
        bad[k] = s[k]
mounts = [(v["type"], v.get("source"), v["target"]) for v in s.get("volumes", [])]
if mounts != [("volume", "hubjobs", "/var/lib/shoonya-hub")]:
    bad["volumes"] = mounts
if not s.get("healthcheck", {}).get("test"):
    bad["healthcheck"] = s.get("healthcheck")
if "-n hubio@%h" not in " ".join(s.get("command") or []):
    bad["command"] = s.get("command")
sys.exit("hubio: " + repr(bad) if bad else 0)
PY
}

hubio_gets_nothing_of_the_django_secrets() {
  new_server
  printf 'SENTINEL_HUB=in-hub-env\n' > "$ROOT/hub.env"
  check_config <<'PY'
import json, sys
services = json.load(open(sys.argv[1]))["services"]
env = services["hubio"].get("environment", {})
want = {"CELERY_BROKER_URL": "redis://:SENTINEL-hub-password@hubredis:6379", "SENTINEL_HUB": "in-hub-env"}
if env != want:
    sys.exit("hubio's environment is not just its broker and hub.env: %s" % sorted(env))
others = [n for n, s in services.items() if n != "hubio" and "SENTINEL_HUB" in s.get("environment", {})]
if others:
    sys.exit("hub.env reaches %s" % others)
redis_env = services["hubredis"].get("environment", {})
sys.exit("hubredis gets %s" % sorted(redis_env) if sorted(redis_env) != ["HUB_REDIS_PASSWORD"] else 0)
PY
}

# hubio -> hubredis <- web and celery-hub: no other path
hubio_reaches_its_own_redis_only() {
  new_server
  check_config <<'PY'
import json, sys
config = json.load(open(sys.argv[1]))
nets = {name: sorted(s.get("networks", {})) for name, s in config["services"].items()}
want = {name: ["default"] for name in nets}
want.update({"hubio": ["hub"], "hubredis": ["hub", "hublink"], "web": ["default", "hublink"],
             "celery-hub": ["default", "hublink"]})
if nets != want:
    sys.exit("networks: %s" % {k: v for k, v in nets.items() if v != want.get(k)})
if config["networks"]["hub"].get("internal"):
    sys.exit("the hub network is internal: hub-io could not reach the Hub")
if not config["networks"]["hublink"].get("internal"):
    sys.exit("the hublink network is not internal")
PY
}

hubredis_is_closed_and_limited() {
  new_server
  check_config <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))["services"]["hubredis"]
bad = {k: s.get(k) for k, v in {"read_only": True, "cap_drop": ["ALL"], "user": "999:1000",
                                "security_opt": ["no-new-privileges:true"]}.items() if s.get(k) != v}
if int(s.get("mem_limit", 0)) != 128 * 1024 * 1024:
    bad["mem_limit"] = s.get("mem_limit")
if int(s.get("pids_limit", 0)) != 64:
    bad["pids_limit"] = s.get("pids_limit")
if s.get("ports") or s.get("cap_add") or s.get("privileged"):
    bad["extra"] = True
command = " ".join(s.get("command") or [])
# a password is required; one user, without the commands that reconfigure the server or reach another one
for needed in ('test -n "$$HUB_REDIS_PASSWORD"', "--user default on", "-@admin", "-@dangerous", "--maxmemory 64mb",
               "noeviction"):
    if needed not in command:
        bad.setdefault("command lacks", []).append(needed)
sys.exit("hubredis: " + repr(bad) if bad else 0)
PY
}

the_platform_redis_is_not_changed() {
  new_server
  check_config <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))["services"]["redis"]
if sorted(s.get("networks", {})) != ["default"] or "--requirepass" in s["command"]:
    sys.exit("redis changed: %s %s" % (s.get("networks"), s.get("command")))
PY
}

the_job_volume_is_shared_with_the_hub_worker_only() {
  new_server
  check_config <<'PY'
import json, sys
services = json.load(open(sys.argv[1]))["services"]
users = sorted(n for n, s in services.items() for v in s.get("volumes", []) if v.get("source") == "hubjobs")
if users != ["celery-hub", "hubio"]:
    sys.exit("hubjobs is mounted by %s" % users)
command = " ".join(services["celery-hub"]["command"])
if "celery -A hub.worker worker" not in command or " -B " not in command:
    sys.exit("celery-hub does not run the minimal app with its schedule: %s" % command)
if any("hub.worker" in " ".join(s.get("command") or []) for n, s in services.items() if n != "celery-hub"):
    sys.exit("another service runs hub.worker")
PY
}

# `up` recreates the platform's containers and then starts them in dependency order: if it gave up waiting for a hub
# service to become healthy (a missing HUB_REDIS_PASSWORD is enough), web and the workers would stay created and not
# started. So nothing waits for more than a start of a hub service.
a_broken_hub_cannot_hold_back_the_platform() {
  new_server
  check_config <<'PY'
import json, sys
services = json.load(open(sys.argv[1]))["services"]
hub = {"hubio", "hubredis", "celery-hub"}
bad = ["%s waits for %s: %s" % (name, other, how.get("condition"))
       for name, s in services.items() for other, how in (s.get("depends_on") or {}).items()
       if other in hub and (name not in hub or how.get("condition") != "service_started")]
sys.exit("; ".join(sorted(bad)) if bad else 0)
PY
}

run_case a_broken_hub_cannot_hold_back_the_platform
run_case off_by_default
run_case on_with_the_profile
run_case hubio_is_hardened_and_limited
run_case hubio_gets_nothing_of_the_django_secrets
run_case hubio_reaches_its_own_redis_only
run_case hubredis_is_closed_and_limited
run_case the_platform_redis_is_not_changed
run_case the_job_volume_is_shared_with_the_hub_worker_only
if [ "$passed" = "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAILED $((total - passed)) of $total"; exit 1
