#!/usr/bin/env bash
# Tests of deploy/linode/frontend-puller-install.sh. Runs inside Ubuntu 24.04 as root:
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/install.test.sh
# Every case builds a fake server tree (.env.prod with example.invalid hosts, a fake backup-alert.sh, a fake hand-built
# frontend), a staging directory holding this repository's deploy files with a throwaway signing key, and a systemctl
# stub that only logs. The real units and the real puller are exercised under a real systemd by units-boot.test.sh.
# Prints PASS <n>/<total> or FAIL lines. CASE=<name>[,<name>] runs only those; INSTALL_SCRIPT=<path> tests another copy.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INSTALL_SCRIPT=${INSTALL_SCRIPT:-$HERE/../frontend-puller-install.sh}
MAKER=$HERE/make-fake-release.sh

[ "$(id -u)" -eq 0 ] || { echo "FAIL run it as root in the test container" >&2; exit 1; }
# the test creates and deletes the user shoonya-frontend: only ever in a throwaway container
[ -e /.dockerenv ] || { echo "FAIL not in a container: refusing to touch this system" >&2; exit 1; }

U=shoonya-frontend
ZERO=frontend-00000000-0000-0000000
TA=frontend-20261201-1000-aaaaaaa
APP=app.example.invalid; API=api.example.invalid
KEYS=$(mktemp -d); ALL_TMP=("$KEYS")
trap 'rm -rf "${ALL_TMP[@]}"' EXIT
ssh-keygen -q -t ed25519 -N "" -f "$KEYS/k1" -C test </dev/null
KEY_LINE="frontend-release namespaces=\"shoonya-frontend-release\" $(cut -d' ' -f1,2 "$KEYS/k1.pub")"

T=""; ROOT=""; SRC=""; OUT=""; RC=0; CASE_FAILS=0; FAILED_NAMES=()
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
assert_rc() { [ "$RC" = "$1" ] || fail "${2:-exit code}: expected $1, got $RC; output: $(printf '%s' "$OUT" | tail -n 5 | tr '\n' '|')"; }
assert_contains() { case "$OUT" in *"$1"*) ;; *) fail "output lacks '$1': $(printf '%s' "$OUT" | tail -n 5 | tr '\n' '|')" ;; esac; }
assert_lacks() { case "$OUT" in *"$1"*) fail "output shows '$1'" ;; esac; }
assert_exists() { [ -e "$1" ] || [ -L "$1" ] || fail "missing: ${1#"$T"/}"; }
assert_absent() { { [ ! -e "$1" ] && [ ! -L "$1" ]; } || fail "should not exist: ${1#"$T"/}"; }
assert_meta() { assert_eq "$(stat -c '%U %a' "$1" 2>/dev/null)" "$2" "owner and mode of ${1#"$T"/}"; }

new_case() {
  if id "$U" >/dev/null 2>&1; then userdel "$U" 2>/dev/null; fi
  if getent group "$U" >/dev/null 2>&1; then groupdel "$U"; fi
  T=$(mktemp -d); ALL_TMP+=("$T"); chmod 755 "$T"
  ROOT=$T/opt/shoonya; SRC=$T/src
  mkdir -p "$ROOT/backend/deploy/linode" "$SRC/deploy/linode" "$T/rel" "$T/units"
  printf '#!/bin/sh\ncat >/dev/null\n' > "$ROOT/backend/deploy/linode/backup-alert.sh"; chmod 755 "$ROOT/backend/deploy/linode/backup-alert.sh"
  : > "$ROOT/backend/deploy/linode/backup_alert.py"
  cp "$HERE/../../../docker-compose-linode.yml" "$ROOT/backend/"
  env_file "APP_HOST=$APP" "API_HOST=$API"
  local f
  for f in frontend-puller.sh frontend-puller-alert.sh frontend-archive.py frontend-puller.service \
           frontend-puller-failed.service frontend-puller.timer; do cp "$HERE/../$f" "$SRC/deploy/linode/$f"; done
  cp "$HERE/../../../docker-compose-linode.yml" "$SRC/"
  printf '# throwaway test key\n%s\n' "$KEY_LINE" > "$SRC/deploy/linode/frontend-release.allowed_signers"
  printf '#!/bin/sh\necho "$*" >> "%s/systemctl.log"\n' "$T" > "$T/systemctl"; chmod 755 "$T/systemctl"; : > "$T/systemctl.log"
  cp "$HERE/../Caddyfile" "$ROOT/backend/deploy/linode/Caddyfile"
  cat > "$T/docker" <<SH
#!/bin/sh
case "\$1" in
  ps) case "\$*" in *com.docker.compose.project=shoonya*com.docker.compose.service=caddy*) cat "$T/caddy.id" ;; esac ;;
  inspect) cat "$T/caddy.mounts" ;;
  *) exit 1 ;;
esac
SH
  chmod 755 "$T/docker"
  echo 0123456789ab > "$T/caddy.id"
  printf '/etc/caddy/Caddyfile /x\n/srv/frontend-releases %s\n' "$ROOT/frontend-releases" > "$T/caddy.mounts"
  live_build "$ROOT/frontend"
}
env_file() { printf '%s\n' "DB_PASSWORD=not-a-secret" "$@" > "$ROOT/.env.prod"; chmod 600 "$ROOT/.env.prod"; }
# the hand-built frontend: what the old `rsync build/` left (here readable by root only, the strictest case)
live_build() {   # <dir> [maker options]
  local dir=$1; shift
  "$MAKER" "$T/rel" "$TA" --key "$KEYS/k1" --chunk-prefix old "$@" >"$T/maker.log" 2>&1 || { fail "maker failed"; return 1; }
  mkdir -p "$dir"; tar -xzf "$T/rel/download/$TA/$TA.tar.gz" -C "$dir"; chmod -R go-rwx "$dir"
}

# install [args]: run the script as root with the test paths; sets OUT and RC
install_() {
  OUT=$(env -i PATH="$PATH" LANG=C FRONTEND_INSTALL_TEST_MODE=1 SHOONYA_ROOT="$ROOT" ETC_DIR="$T/etc/shoonya" \
      LIB_DIR="$T/lib/shoonya" UNIT_DIR="$T/units" SYSTEMCTL="$T/systemctl" DOCKER="$T/docker" ${OS_RELEASE:+OS_RELEASE="$OS_RELEASE"} \
      bash "$INSTALL_SCRIPT" "$@" 2>&1)
  RC=$?
}
# everything under the case's tree: names, types, owners, modes, sizes and link targets
tree() { (cd "$T" && find opt etc lib units -printf '%p %y %U %m %s %l\n' 2>/dev/null | sort); }
content() { (cd "$T" && find opt etc lib units -type f -print0 2>/dev/null | sort -z | xargs -0 -r sha256sum); }
# the installed puller, as its user, with the installed conf and the test's file:// release
as_puller() {
  local conf=()
  mapfile -t conf < <(grep -v '^#' "$T/etc/shoonya/frontend-puller.conf")
  OUT=$(env -i PATH="$PATH" "${conf[@]}" FRONTEND_RELEASES_DIR="$ROOT/frontend-releases" FRONTEND_STATE_DIR="$ROOT/frontend-state" \
      FRONTEND_ALLOWED_SIGNERS="$T/etc/shoonya/frontend-release.allowed_signers" FRONTEND_TEST_MODE=1 FRONTEND_POSTCHECK=off \
      FRONTEND_PULLER_API="file://$T/rel/latest.json" FRONTEND_ASSET_URL_PREFIX="file://$T/rel/download/" FRONTEND_CURL_PROTO="=file" \
      setpriv --reuid="$U" --regid="$U" --clear-groups bash "$T/lib/shoonya/frontend-puller.sh" "$@" 2>&1)
  RC=$?
}
current() { readlink "$ROOT/frontend-releases/current" 2>/dev/null || echo none; }
nothing_was_created() {
  ! id "$U" >/dev/null 2>&1 || fail "the user was created"
  assert_absent "$ROOT/frontend-releases"; assert_absent "$ROOT/frontend-state"; assert_absent "$T/lib"; assert_absent "$T/etc"
  assert_eq "$(find "$T/units" -type f | wc -l)" 0 "units installed"; assert_eq "$(cat "$T/systemctl.log")" "" "systemctl calls"
}

# ---- the cases --------------------------------------------------------------------------------------------

test_fresh_install_creates_user_dirs_copies_and_migrates() {
  local live_before; live_before=$(cd "$ROOT/frontend" && find . -printf '%p %U %m %s\n' | sort)
  install_ --source "$SRC"
  assert_rc 0; assert_contains "install: OK (enable: no)"; assert_contains "host values: found"; assert_contains "SHA256:"
  assert_lacks "$APP"; assert_lacks "$API"
  assert_eq "$(getent passwd "$U" | cut -d: -f6,7)" "/nonexistent:/usr/sbin/nologin" "home and shell"
  assert_eq "$(id -nG "$U")" "$U" "groups"
  assert_meta "$T/lib/shoonya/frontend-puller.sh" "root 755"
  assert_meta "$T/lib/shoonya/frontend-puller-alert.sh" "root 700"
  assert_meta "$T/lib/shoonya/frontend-archive.py" "root 644"
  assert_meta "$T/etc/shoonya/frontend-release.allowed_signers" "root 644"
  assert_meta "$T/etc/shoonya/frontend-puller.conf" "root 644"
  assert_eq "$(grep -v '^#' "$T/etc/shoonya/frontend-puller.conf")" "$(printf 'FRONTEND_APP_HOST=%s\nFRONTEND_API_HOST=%s' "$APP" "$API")" "conf settings"
  local u
  for u in frontend-puller.service frontend-puller-failed.service frontend-puller.timer; do
    assert_meta "$T/units/$u" "root 644"; cmp -s "$T/units/$u" "$SRC/deploy/linode/$u" || fail "$u differs"
  done
  cmp -s "$T/lib/shoonya/frontend-puller.sh" "$SRC/deploy/linode/frontend-puller.sh" || fail "puller differs"
  assert_meta "$ROOT/frontend-releases" "$U 755"
  assert_meta "$ROOT/frontend-releases/releases" "$U 755"
  assert_meta "$ROOT/frontend-state" "$U 750"
  assert_meta "$ROOT/frontend-state/outbox" "$U 700"
  assert_meta "$ROOT/frontend-state/outbox-failed" "$U 700"
  assert_eq "$(current)" "releases/$ZERO" "current"
  assert_eq "$(cat "$ROOT/frontend-state/history")" "$ZERO" "history"
  assert_exists "$ROOT/frontend-state/keep-$ZERO"; assert_exists "$ROOT/frontend-state/digest-$ZERO"
  assert_eq "$(stat -c %U "$ROOT/frontend-state/history")" "$U" "owner of history"
  diff -r "$ROOT/frontend" "$ROOT/frontend-releases/releases/$ZERO" >/dev/null || fail "release zero differs from the live build"
  assert_eq "$(find "$ROOT/frontend-releases/releases/$ZERO" ! -user "$U" | wc -l)" 0 "entries of another user in release zero"
  assert_meta "$ROOT/frontend-releases/releases/$ZERO/index.html" "$U 444"
  assert_eq "$(cd "$ROOT/frontend" && find . -printf '%p %U %m %s\n' | sort)" "$live_before" "the live build was changed"
  assert_eq "$(cat "$T/systemctl.log")" "daemon-reload" "systemctl calls"
}

test_second_run_is_idempotent() {
  install_ --source "$SRC"; assert_rc 0 "first run"
  local before conf; before=$(tree); conf=$(content)
  install_ --source "$SRC"; assert_rc 0 "second run"
  assert_eq "$(tree)" "$before" "tree after the second run"; assert_eq "$(content)" "$conf" "contents after the second run"
  # after a release was pulled, a re-run (how the puller is upgraded) leaves the releases and the state alone
  "$MAKER" "$T/rel" frontend-20261202-1000-bbbbbbb --key "$KEYS/k1" >/dev/null 2>&1; as_puller; assert_rc 0 "pull"
  before=$(tree)
  install_ --source "$SRC" --enable; assert_rc 0 "upgrade run"; assert_contains "install: OK (enable: yes)"
  assert_eq "$(tree)" "$before" "tree after the upgrade run"
  assert_eq "$(current)" "releases/frontend-20261202-1000-bbbbbbb" "current"
  assert_eq "$(tail -n 1 "$T/systemctl.log")" "enable --now frontend-puller.timer" "the timer is enabled"
}

test_dry_run_changes_nothing() {
  local before; before=$(tree; content)
  install_ --source "$SRC" --dry-run --enable
  assert_rc 0; assert_contains "would:"; assert_lacks "$APP"; assert_lacks "$API"
  assert_eq "$(tree; content)" "$before" "tree"
  nothing_was_created
}

test_refuses_placeholder_signers() {
  printf '# frontend release public key: copied from shoonya-tp-studio ops/release/allowed_signers (3.0-7b)\n' > "$SRC/deploy/linode/frontend-release.allowed_signers"
  install_ --source "$SRC"; assert_rc 3 "placeholder"; assert_contains "no release key"; nothing_was_created
  printf 'frontend-release namespaces="shoonya-frontend-release" ssh-ed25519 AAAAplaceholder\n' > "$SRC/deploy/linode/frontend-release.allowed_signers"
  install_ --source "$SRC"; assert_rc 3 "a key that is not a key"; nothing_was_created
  printf '%s\nsomebody-else ssh-ed25519 %s\n' "$KEY_LINE" "$(cut -d' ' -f2 "$KEYS/k1.pub")" > "$SRC/deploy/linode/frontend-release.allowed_signers"
  install_ --source "$SRC"; assert_rc 3 "a second principal"; assert_contains "not a release key line"; nothing_was_created
}

test_refuses_missing_backup_alert() {
  chmod 644 "$ROOT/backend/deploy/linode/backup-alert.sh"
  install_ --source "$SRC"; assert_rc 3 "not executable"; assert_contains "backup-alert.sh"; nothing_was_created
  rm "$ROOT/backend/deploy/linode/backup-alert.sh"
  install_ --source "$SRC"; assert_rc 3 "missing"; nothing_was_created
}

test_refuses_bad_host_value() {
  local bad
  for bad in 'API_HOST=two words' 'API_HOST="api.example.invalid"' 'API_HOST=' 'API_HOST=-x' 'API_HOST=a.invalid;id' 'API_HOST=https://api.example.invalid'; do
    env_file "APP_HOST=$APP" "$bad"
    install_ --source "$SRC"; assert_rc 3 "$bad"; assert_contains "API_HOST"; nothing_was_created
  done
  env_file "API_HOST=$API"
  install_ --source "$SRC"; assert_rc 3 "no APP_HOST"; assert_contains "APP_HOST"; nothing_was_created
  env_file "APP_HOST=other.example.invalid" "APP_HOST=$APP" "API_HOST=$API"
  install_ --source "$SRC"; assert_rc 0 "the last definition wins, as for compose"
  assert_eq "$(grep '^FRONTEND_APP_HOST=' "$T/etc/shoonya/frontend-puller.conf")" "FRONTEND_APP_HOST=$APP" "app host"
}

test_refuses_a_missing_env_file() {
  rm "$ROOT/.env.prod"
  install_ --source "$SRC"; assert_rc 3; assert_contains ".env.prod is missing"; nothing_was_created
}

test_refuses_an_incomplete_staging_directory() {
  rm "$SRC/deploy/linode/frontend-archive.py"
  install_ --source "$SRC"; assert_rc 3; assert_contains "frontend-archive.py"; nothing_was_created
  install_ --source "$T/no-such-dir"; assert_rc 3 "no directory"
  install_; assert_rc 2 "no --source"
  install_ --source "$SRC" --surprise; assert_rc 2 "unknown argument"
}

test_refuses_another_operating_system_and_a_plain_user() {
  printf 'ID=debian\nVERSION_ID="12"\n' > "$T/os-release"
  OS_RELEASE=$T/os-release; install_ --source "$SRC"; OS_RELEASE=""
  assert_rc 3; assert_contains "Ubuntu 24.04"; nothing_was_created
  chmod -R a+rX "$T"
  OUT=$(env -i PATH="$PATH" FRONTEND_INSTALL_TEST_MODE=1 SHOONYA_ROOT="$ROOT" setpriv --reuid=fpuller --regid=fpuller --clear-groups bash "$INSTALL_SCRIPT" --source "$SRC" 2>&1); RC=$?
  assert_rc 3 "not root"; assert_contains "root"
}

test_path_overrides_are_ignored_outside_test_mode() {
  [ ! -e /opt/shoonya ] || { fail "the test image has /opt/shoonya"; return; }
  OUT=$(env -i PATH="$PATH" SHOONYA_ROOT="$ROOT" ETC_DIR="$T/etc/shoonya" LIB_DIR="$T/lib" UNIT_DIR="$T/units" SYSTEMCTL="$T/systemctl" bash "$INSTALL_SCRIPT" --source "$SRC" 2>&1); RC=$?
  assert_rc 3; assert_contains "/opt/shoonya/backend"; assert_absent /opt/shoonya
}

test_refuses_an_existing_user_with_groups() {
  getent group docker >/dev/null || groupadd docker
  useradd --system --no-create-home --shell /usr/sbin/nologin --user-group --groups docker "$U"
  install_ --source "$SRC"; assert_rc 4 "in the docker group"; assert_contains "group"
  assert_absent "$ROOT/frontend-releases"; assert_absent "$T/lib"
  userdel "$U"
  useradd --system --no-create-home --shell /bin/bash --user-group "$U"
  install_ --source "$SRC"; assert_rc 4 "with a login shell"; assert_contains "shell"
  assert_absent "$ROOT/frontend-releases"
  userdel "$U"; groupadd "$U"
  install_ --source "$SRC"; assert_rc 4 "a stray group of that name"
  assert_absent "$ROOT/frontend-releases"
}

test_the_installed_puller_deploys_a_release_and_rolls_back_to_release_zero() {
  install_ --source "$SRC"; assert_rc 0 "install"
  "$MAKER" "$T/rel" frontend-20261202-1000-bbbbbbb --key "$KEYS/k1" >/dev/null 2>&1
  as_puller pull --dry-run; assert_rc 0; assert_contains "would deploy frontend-20261202-1000-bbbbbbb"
  as_puller; assert_rc 0; assert_contains "deployed frontend-20261202-1000-bbbbbbb"
  assert_exists "$ROOT/frontend-releases/releases/frontend-20261202-1000-bbbbbbb/static/js/old1.chunk.js"
  as_puller rollback; assert_rc 0; assert_eq "$(current)" "releases/$ZERO" "current after rollback"
}

test_refuses_a_live_build_that_rollback_would_refuse() {
  find "$ROOT/frontend" -delete; live_build "$ROOT/frontend" --no-title
  install_ --source "$SRC"; assert_rc 5; assert_contains "wrong title"; assert_eq "$(current)" none "current"
  assert_eq "$(find "$T/units" -type f | wc -l)" 0 "no unit is installed"
  find "$ROOT/frontend" -delete; live_build "$ROOT/frontend"
  install_ --source "$SRC"; assert_rc 0 "after the build was put right"; assert_eq "$(current)" "releases/$ZERO" "current"
  diff -r "$ROOT/frontend" "$ROOT/frontend-releases/releases/$ZERO" >/dev/null || fail "release zero is not the corrected build"
}

test_refuses_an_unusable_live_build() {
  rm "$ROOT/frontend/asset-manifest.json"
  install_ --source "$SRC"; assert_rc 5 "no manifest"; assert_contains "asset-manifest.json"; assert_eq "$(current)" none "current"
  find "$ROOT/frontend" -delete; live_build "$ROOT/frontend"; ln -s /etc/shadow "$ROOT/frontend/static/js/link"
  install_ --source "$SRC"; assert_rc 5 "a link in the build"; assert_eq "$(current)" none "current"
  assert_absent "$ROOT/frontend-releases/releases/$ZERO"
  find "$ROOT/frontend" -delete
  install_ --source "$SRC" --live-build "$ROOT/frontend"; assert_rc 5 "a named live build that is missing"
}

test_a_server_without_a_frontend_gets_no_release_zero() {
  find "$ROOT/frontend" -delete
  install_ --source "$SRC"; assert_rc 0; assert_contains "nothing to migrate"
  assert_eq "$(current)" none "current"; assert_absent "$ROOT/frontend-state/history"
}

test_live_build_option_names_another_directory() {
  mv "$ROOT/frontend" "$T/elsewhere"
  install_ --source "$SRC" --live-build "$T/elsewhere"; assert_rc 0; assert_eq "$(current)" "releases/$ZERO" "current"
}

test_refuses_to_follow_what_the_puller_user_planted() {
  install_ --source "$SRC"; assert_rc 0 "install"
  mkdir "$T/victim"; chmod 700 "$T/victim"
  local R=$ROOT/frontend-releases
  setpriv --reuid="$U" --regid="$U" --clear-groups sh -c 'mv "$1/releases" "$1/releases.real" && ln -s "$2" "$1/releases" && rm "$1/current"' sh "$R" "$T/victim"
  install_ --source "$SRC"; assert_rc 5 "releases is a link"
  assert_meta "$T/victim" "root 700"; assert_eq "$(find "$T/victim" -mindepth 1 | wc -l)" 0 "files written through the link"
}

test_refuses_a_releases_directory_owned_by_someone_else() {
  mkdir -p "$ROOT/frontend-releases/releases"; chown -R fpuller "$ROOT/frontend-releases"
  install_ --source "$SRC" --dry-run; assert_rc 5 "dry run"; assert_contains "frontend-releases"
  install_ --source "$SRC"; assert_rc 5; assert_contains "frontend-releases"
  assert_eq "$(stat -c %U "$ROOT/frontend-releases")" fpuller "owner unchanged"
  find "$ROOT/frontend-releases" -delete; mkdir "$ROOT/frontend-releases"
  install_ --source "$SRC"; assert_rc 0 "an empty root-owned directory is taken over"
}

test_current_missing_after_releases_were_deployed_is_not_migrated_again() {
  install_ --source "$SRC"; assert_rc 0 "install"
  "$MAKER" "$T/rel" frontend-20261202-1000-bbbbbbb --key "$KEYS/k1" >/dev/null 2>&1; as_puller; assert_rc 0 "pull"
  rm "$ROOT/frontend-releases/current"
  local h; h=$(cat "$ROOT/frontend-state/history")
  install_ --source "$SRC"; assert_rc 5; assert_contains "current"
  assert_eq "$(cat "$ROOT/frontend-state/history")" "$h" "history untouched"
}

test_enable_waits_for_the_web_server_to_serve_current() {
  sed -i 's|/srv/frontend-releases/current|/srv/frontend|' "$ROOT/backend/docker-compose-linode.yml"
  install_ --source "$SRC" --enable; assert_rc 3; assert_contains "docker-compose-linode.yml"; nothing_was_created
  install_ --source "$SRC"; assert_rc 0 "installing without enabling is allowed (the order of the runbook)"
}

test_refuses_a_server_directory_the_puller_user_cannot_enter() {
  chmod 700 "$ROOT"
  install_ --source "$SRC"; assert_rc 3; assert_contains "cannot enter"
  assert_absent "$ROOT/frontend-releases"; assert_absent "$T/lib"; assert_eq "$(cat "$T/systemctl.log")" "" "systemctl calls"
}

test_refuses_to_guess_the_live_build_when_frontend_dir_is_set() {
  mv "$ROOT/frontend" "$T/elsewhere"; live_build "$ROOT/frontend"
  local line
  for line in "FRONTEND_DIR=$T/elsewhere" "FRONTEND_DIR=\"$T/elsewhere\"" "export FRONTEND_DIR=$T/elsewhere"; do
    env_file "APP_HOST=$APP" "API_HOST=$API" "$line"
    install_ --source "$SRC"; assert_rc 3 "$line"; assert_contains "FRONTEND_DIR"; assert_contains "--live-build"; nothing_was_created
  done
  install_ --source "$SRC" --live-build "$T/elsewhere"; assert_rc 0 "with --live-build"
  install_ --source "$SRC"; assert_rc 0 "an upgrade run migrates nothing and needs no --live-build"
}

test_an_empty_frontend_dir_is_the_default() {
  env_file "APP_HOST=$APP" "API_HOST=$API" 'FRONTEND_DIR=' 'FRONTEND_DIR=""'
  install_ --source "$SRC"; assert_rc 0; assert_eq "$(current)" "releases/$ZERO" "current"
}

test_enable_looks_at_the_running_web_server() {
  : > "$T/caddy.id"
  install_ --source "$SRC" --enable; assert_rc 3 "caddy is not running"; assert_contains "caddy"; nothing_was_created
  echo 0123456789ab > "$T/caddy.id"; printf '/srv/frontend %s\n' "$ROOT/frontend" > "$T/caddy.mounts"
  install_ --source "$SRC" --enable; assert_rc 3 "a container from before the switch"; assert_contains "recreate"; nothing_was_created
  printf '/srv/frontend-releases /somewhere/else\n' > "$T/caddy.mounts"
  install_ --source "$SRC" --enable; assert_rc 3 "another directory is mounted"; nothing_was_created
  printf '/srv/frontend-releases %s\n' "$ROOT/frontend-releases" > "$T/caddy.mounts"
  printf 'x {\n\troot * /srv/frontend\n}\n' > "$ROOT/backend/deploy/linode/Caddyfile"
  install_ --source "$SRC" --enable; assert_rc 3 "the old Caddyfile"; assert_contains "Caddyfile"; nothing_was_created
  install_ --source "$SRC"; assert_rc 0 "without --enable none of this matters"
}

test_dry_run_reports_what_the_install_would_refuse() {
  rm "$ROOT/frontend/asset-manifest.json"
  install_ --source "$SRC" --dry-run; assert_rc 5 "no manifest"; assert_contains "asset-manifest.json"; nothing_was_created
  find "$ROOT/frontend" -delete; live_build "$ROOT/frontend"; ln -s /etc/shadow "$ROOT/frontend/static/js/link"
  install_ --source "$SRC" --dry-run; assert_rc 5 "a link in the build"; nothing_was_created
  rm "$ROOT/frontend/static/js/link"
  mkdir "$ROOT/frontend-state"; : > "$ROOT/frontend-state/x"; chown -R fpuller "$ROOT/frontend-state"
  install_ --source "$SRC" --dry-run; assert_rc 5 "state owned by someone else"; assert_contains "frontend-state"
  find "$ROOT/frontend-state" -delete
  install_ --source "$SRC" --dry-run; assert_rc 0 "all in order"; nothing_was_created
}

# ---- runner -----------------------------------------------------------------------------------------------

ALL_CASES=$(declare -F | sed -n 's/^declare -f \(test_.*\)$/\1/p')
if [ -n "${CASE:-}" ]; then
  SELECTED=""
  IFS=',' read -r -a want <<<"$CASE"
  for c in "${want[@]}"; do
    case "$c" in test_*) ;; *) c="test_$c" ;; esac
    grep -qx "$c" <<<"$ALL_CASES" || { echo "FAIL unknown case $c" >&2; exit 1; }
    SELECTED="$SELECTED $c"
  done
else
  SELECTED=$ALL_CASES
fi

total=0; passed=0
for c in $SELECTED; do
  total=$((total + 1)); CASE_FAILS=0; OS_RELEASE=""
  new_case
  echo "== $c"
  $c
  if [ "$CASE_FAILS" -eq 0 ]; then passed=$((passed + 1)); else FAILED_NAMES+=("$c"); echo "FAIL $c"; fi
done

if [ "$passed" -eq "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAIL $passed/$total: ${FAILED_NAMES[*]}"
exit 1
