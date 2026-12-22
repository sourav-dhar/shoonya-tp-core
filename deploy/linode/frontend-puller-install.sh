#!/usr/bin/env bash
# Install (or upgrade) the frontend puller on the server. Runbook: docs/DEPLOY_LINODE.md "Frontend releases (pulled)".
#
#   sudo bash frontend-puller-install.sh --source <dir> [--live-build <dir>] [--enable] [--dry-run]
#
#   --source      a staging directory holding deploy/linode/ and docker-compose-linode.yml of ONE reviewed commit
#                 (`git archive <sha> deploy/linode docker-compose-linode.yml`; the server has no git checkout)
#   --live-build  the frontend the web server serves today [/opt/shoonya/frontend]; it becomes release zero
#   --enable      also enable and start the timer. Only once the web server serves .../frontend-releases/current
#   --dry-run     run the checks, print what would be done, change nothing
#
# It checks everything first, then: creates the system user shoonya-frontend (no group but its own, no login shell);
# installs root-owned copies of the puller, the alert helper (root only), the archive inspector, the release public key
# and a config file with the two host names; creates the two directories the puller may write; copies the live build in
# as release zero and has the puller adopt it (digest, history, keep marker, `current`); installs the three units.
# It never copies or starts anything else, never touches the web server, and never prints a host name. A second run
# upgrades the copies and leaves releases and state alone.
# Exit codes: 0 done; 1 unexpected failure; 2 usage; 3 a precondition is not met (nothing was changed, except when the
# new user turns out to be unable to reach $SHOONYA or its copies); 4 the user
# shoonya-frontend exists but is not the plain user this needs; 5 the releases, the state or the live build are not
# as expected (no unit is installed).
# For the test only, honoured ONLY with FRONTEND_INSTALL_TEST_MODE=1: SHOONYA_ROOT, ETC_DIR, LIB_DIR, UNIT_DIR,
# SYSTEMCTL, OS_RELEASE. (The units name the real paths.)
set -euo pipefail
umask 022
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

PUSER=shoonya-frontend
ZERO=frontend-00000000-0000-0000000
SHOONYA=/opt/shoonya; ETC=/etc/shoonya; LIB=/usr/local/lib/shoonya; UNITS=/etc/systemd/system
CTL=systemctl; OS_FILE=/etc/os-release
if [ "${FRONTEND_INSTALL_TEST_MODE:-}" = 1 ]; then   # mut:in-test-mode
  SHOONYA=${SHOONYA_ROOT:-$SHOONYA}; ETC=${ETC_DIR:-$ETC}; LIB=${LIB_DIR:-$LIB}; UNITS=${UNIT_DIR:-$UNITS}
  CTL=${SYSTEMCTL:-$CTL}; OS_FILE=${OS_RELEASE:-$OS_FILE}
fi

say() { printf 'install: %s\n' "$*"; }
die() { local code=$1; shift; printf 'install: %s\n' "$*" >&2; exit "$code"; }
usage() { sed -n '2,/^set -e/p' "$0" | sed '$d; s/^# \{0,1\}//' >&2; exit 2; }

SOURCE=""; LIVE=""; LIVE_GIVEN=0; ENABLE=0; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --source) [ $# -ge 2 ] || usage; SOURCE=$2; shift 2 ;;
    --live-build) [ $# -ge 2 ] || usage; LIVE=$2; LIVE_GIVEN=1; shift 2 ;;
    --enable) ENABLE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    *) usage ;;
  esac
done
[ -n "$SOURCE" ] || usage
# relative paths are resolved now: everything below runs from / (the puller's user must be able to stand where we stand)
[[ $SOURCE == /* ]] || SOURCE=$PWD/$SOURCE
if [ "$LIVE_GIVEN" = 1 ]; then [[ $LIVE == /* ]] || LIVE=$PWD/$LIVE; else LIVE=$SHOONYA/frontend; fi
cd /

REL=$SHOONYA/frontend-releases
STATE=$SHOONYA/frontend-state
SRC=$SOURCE/deploy/linode
SIGNERS=$SRC/frontend-release.allowed_signers
COPIES="frontend-puller.sh frontend-puller-alert.sh frontend-archive.py"
UNIT_FILES="frontend-puller.service frontend-puller-failed.service frontend-puller.timer"

# ---- 1. preconditions: nothing is changed before all of them hold -----------------------------------------

[ "$(id -u)" -eq 0 ] || die 3 "run it as root (sudo)"   # mut:in-root
{ grep -qxE 'ID="?ubuntu"?' "$OS_FILE" && grep -qxE 'VERSION_ID="?24\.04"?' "$OS_FILE"; } 2>/dev/null || die 3 "this needs Ubuntu 24.04"   # mut:in-os
for c in ssh-keygen curl python3 flock setpriv sha256sum tar logger useradd install "$CTL"; do
  command -v "$c" >/dev/null 2>&1 || die 3 "a required command is missing: $c"
done
for f in $COPIES $UNIT_FILES frontend-release.allowed_signers; do
  { [ -f "$SRC/$f" ] && [ ! -L "$SRC/$f" ]; } || die 3 "the staging directory lacks deploy/linode/$f"   # mut:in-source
done
[ -f "$SOURCE/docker-compose-linode.yml" ] || die 3 "the staging directory lacks docker-compose-linode.yml"
BACKEND=$SHOONYA/backend/deploy/linode
{ [ -x "$BACKEND/backup-alert.sh" ] && [ -f "$BACKEND/backup_alert.py" ]; } \
  || die 3 "the alert mail path is missing: $BACKEND/backup-alert.sh (executable) and backup_alert.py must be deployed"   # mut:in-alert-path
if [ "$ENABLE" = 1 ]; then   # a pull fails its post-swap check, and skips the good release, while the old directory is served
  grep -q '^[^#]*frontend-releases/current' "$SHOONYA/backend/docker-compose-linode.yml" 2>/dev/null \
    || die 3 "--enable: the deployed docker-compose-linode.yml does not serve frontend-releases/current yet; install without --enable, switch the web server, then enable the timer"   # mut:in-enable-guard
fi

# the release public key: only comments and key lines of the release principal, at least one, every one a real key
keys=0; fingerprints=""
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in ''|'#'*) continue ;; esac
  [[ $line =~ ^frontend-release\ namespaces=\"shoonya-frontend-release\"\ (ssh-ed25519)\ ([A-Za-z0-9+/=]+)(\ .*)?$ ]] \
    || die 3 "the allowed-signers file holds a line that is not a release key line"   # mut:in-signer-line
  fp=$(printf '%s %s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" | ssh-keygen -lf - 2>/dev/null) \
    || die 3 "the allowed-signers file holds no release key that can be read (a placeholder?)"   # mut:in-signer-real
  keys=$((keys + 1)); fingerprints="$fingerprints $(printf '%s' "$fp" | cut -d' ' -f2)"
done < "$SIGNERS"
[ "$keys" -gt 0 ] || die 3 "the allowed-signers file holds no release key (still the placeholder): the owner's release setup comes first"   # mut:in-signer-none

# the two host names, as compose reads them: the last definition counts; only a plain host name is accepted
host_value() { sed -n "s/^$1=//p" "$SHOONYA/.env.prod" 2>/dev/null | tail -n 1 | tr -d '\r'; }
HOST_RE='^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$'
APP_HOST=$(host_value APP_HOST); API_HOST=$(host_value API_HOST)
[[ $APP_HOST =~ $HOST_RE ]] || die 3 "APP_HOST in .env.prod is missing or is not a plain host name"   # mut:in-app-host
[[ $API_HOST =~ $HOST_RE ]] || die 3 "API_HOST in .env.prod is missing or is not a plain host name"   # mut:in-api-host
say "release key:$fingerprints"
say "host values: found"

# ---- 2. the user ------------------------------------------------------------------------------------------

USER_EXISTS=0
if id "$PUSER" >/dev/null 2>&1; then
  USER_EXISTS=1
  [ "$(id -u "$PUSER")" != 0 ] || die 4 "the user $PUSER is root"
  [ "$(id -nG "$PUSER")" = "$PUSER" ] || die 4 "the user $PUSER must have no group but its own"   # mut:in-groups
  case "$(getent passwd "$PUSER" | cut -d: -f7)" in
    */nologin|*/false) ;;
    *) die 4 "the user $PUSER has a login shell" ;;   # mut:in-shell
  esac
else
  ! getent group "$PUSER" >/dev/null 2>&1 || die 4 "a group named $PUSER exists without the user"
fi

if [ "$DRY" = 1 ]; then
  [ "$USER_EXISTS" = 1 ] || say "would: create the system user $PUSER"
  say "would: copy $COPIES to $LIB, the release key and frontend-puller.conf to $ETC (root-owned)"
  say "would: create $REL/releases and $STATE (owned by $PUSER)"
  if [ -e "$REL/current" ] || [ -L "$REL/current" ]; then say "would: keep the current release"
  elif [ "$LIVE_GIVEN" = 0 ] && [ ! -e "$LIVE" ]; then say "would: migrate nothing (there is no live build)"
  else say "would: copy $LIVE to $REL/releases/$ZERO, adopt it and point current at it"; fi
  say "would: install $UNIT_FILES into $UNITS and reload systemd"
  [ "$ENABLE" = 0 ] || say "would: enable and start frontend-puller.timer"
  say "dry run: nothing was changed"
  exit 0
fi

[ "$USER_EXISTS" = 1 ] || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --user-group "$PUSER"
PUID=$(id -u "$PUSER"); PGID=$(id -g "$PUSER")
# everything inside the puller's own directories is done AS that user, so nothing it planted there can lead root astray
as_puller() { setpriv --reuid="$PUID" --regid="$PGID" --clear-groups --inh-caps=-all --no-new-privs env -i PATH="$PATH" LC_ALL=C "$@"; }
as_puller test -x "$SHOONYA" || die 3 "$PUSER cannot enter $SHOONYA"   # mut:in-traverse

# ---- 3. the root-owned copies -----------------------------------------------------------------------------

for d in "$LIB" "$ETC" "$UNITS"; do [ -d "$d" ] || install -d -o root -g root -m 0755 "$d"; done
install -o root -g root -m 0755 "$SRC/frontend-puller.sh" "$LIB/frontend-puller.sh"
install -o root -g root -m 0700 "$SRC/frontend-puller-alert.sh" "$LIB/frontend-puller-alert.sh"   # only root runs it
install -o root -g root -m 0644 "$SRC/frontend-archive.py" "$LIB/frontend-archive.py"
install -o root -g root -m 0644 "$SIGNERS" "$ETC/frontend-release.allowed_signers"
conf=$(mktemp "$ETC/.frontend-puller.conf.XXXXXX")
printf '%s\n' "# written by frontend-puller-install.sh from APP_HOST / API_HOST of $SHOONYA/.env.prod" \
  "FRONTEND_APP_HOST=$APP_HOST" "FRONTEND_API_HOST=$API_HOST" > "$conf"
chmod 0644 "$conf"; mv -T "$conf" "$ETC/frontend-puller.conf"
as_puller test -r "$ETC/frontend-release.allowed_signers" || die 3 "$PUSER cannot read the release key in $ETC"
as_puller test -x "$LIB/frontend-puller.sh" || die 3 "$PUSER cannot run the puller in $LIB"

# ---- 4. the two directories the puller may write ----------------------------------------------------------

# a directory directly under $SHOONYA, which the puller's user cannot write: root creates it, or takes over an empty
# root-owned one, and never changes the owner of anything else
own_dir() {
  local d=$1 mode=$2
  if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then die 5 "$d is not a directory"; fi
  if [ ! -e "$d" ]; then install -d -o "$PUID" -g "$PGID" -m "$mode" "$d"; return; fi
  if [ "$(stat -c %u "$d")" = 0 ] && [ -z "$(ls -A "$d")" ]; then chown "$PUID:$PGID" "$d"; chmod "$mode" "$d"; return; fi
  [ "$(stat -c %u "$d")" = "$PUID" ] || die 5 "$d exists and is not owned by $PUSER"   # mut:in-owner
}
sub_dir() {   # <dir> <umask>: inside the puller's directory, so made by the puller's user
  local d=$1
  [ ! -L "$d" ] || die 5 "$d is a link"   # mut:in-sublink
  as_puller sh -c 'umask "$2" && mkdir -p -- "$1"' sh "$d" "$2" || die 5 "cannot create $d"
}
own_dir "$REL" 0755
own_dir "$STATE" 0750
sub_dir "$REL/releases" 022
sub_dir "$STATE/outbox" 077
sub_dir "$STATE/outbox-failed" 077

# ---- 5. the live build becomes release zero (only while nothing is current) -------------------------------

if [ -e "$REL/current" ] || [ -L "$REL/current" ]; then
  say "current exists: the live build is not migrated again"
elif as_puller test -f "$STATE/history" && as_puller grep -qvxF -- "$ZERO" "$STATE/history"; then
  die 5 "current is missing but releases were deployed before: not migrating; see the runbook"   # mut:in-history
elif [ "$LIVE_GIVEN" = 0 ] && [ ! -e "$LIVE" ]; then
  say "there is no live build at $LIVE: nothing to migrate (the first pull brings the frontend)"
else
  { [ -f "$LIVE/index.html" ] && [ -f "$LIVE/asset-manifest.json" ]; } \
    || die 5 "the live build $LIVE lacks index.html or asset-manifest.json"   # mut:in-live-files
  [ -z "$(find "$LIVE/" -mindepth 1 ! -type f ! -type d -print -quit)" ] \
    || die 5 "the live build holds a link or a special file"   # mut:in-live-links
  dest=$REL/releases/$ZERO
  # an earlier attempt that did not finish is removed first (it was never current)
  as_puller sh -c 'if [ -d "$1" ] && [ ! -L "$1" ]; then find "$1" -type d -exec chmod u+rwx {} +; fi; rm -rf -- "$1"' sh "$dest"   # mut:in-partial
  as_puller mkdir -- "$dest"
  # root only reads the live build; the puller's user writes the copy, so it owns it whatever the source's owner is
  tar -C "$LIVE" -cf - . | as_puller tar -C "$dest" -xf -
  as_puller chmod -R u=rwX,go=rX "$dest"   # mut:in-modes
  as_puller env FRONTEND_RELEASES_DIR="$REL" FRONTEND_STATE_DIR="$STATE" FRONTEND_API_HOST="$API_HOST" \
    "$LIB/frontend-puller.sh" adopt || die 5 "the live build was not adopted (see above); current is not set"
  say "the live build is release zero"
fi

# ---- 6. the units -----------------------------------------------------------------------------------------

for f in $UNIT_FILES; do install -o root -g root -m 0644 "$SRC/$f" "$UNITS/$f"; done
"$CTL" daemon-reload
if [ "$ENABLE" = 1 ]; then
  "$CTL" enable --now frontend-puller.timer   # mut:in-enable
  say "OK (enable: yes)"
else
  say "OK (enable: no)"
fi
