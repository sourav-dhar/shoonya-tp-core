#!/usr/bin/env bash
# Pull the newest signed frontend release from GitHub and switch the served build to it, or change nothing.
#
#   frontend-puller.sh [pull [--dry-run]]
#
# Runs every few minutes as an unprivileged user (never root: exit 2). It holds no secret; its only trust anchor
# is the allowed-signers file (a public key). It writes only under FRONTEND_RELEASES_DIR and FRONTEND_STATE_DIR.
# A release is deployed only when ALL of these pass, in this order:
#   asset URLs under the release prefix and sizes within caps -> download -> signature by the pinned principal in
#   the pinned namespace -> SHA256SUMS is exactly one line naming this tag's archive -> checksum -> archive listing
#   (only plain files and directories, ./ names, no .., member and size caps) -> extraction -> smoke checks.
# Then `current` (a relative symlink) is switched with one rename(2). Anything else leaves the live site untouched.
#
# Exit codes: 0 deployed, nothing to do, or ignored (draft, prerelease, skipped tag); 1 setup problem (unwritable
# target, missing allowed-signers file) or crash; 2 usage, or run as root; 10 verification failed (alert, skip the
# tag); 11 smoke failed (alert, skip); 13 another run holds the lock (quiet); 14 release incomplete (quiet);
# 15 transient download, size or checksum failure (quiet); 17 the latest tag is older than `current` (alert once).
#
# Alerts are files in $FRONTEND_STATE_DIR/outbox/ (a root helper turns them into mail; 3.0-8a2). Environment:
#   FRONTEND_RELEASES_DIR [/opt/shoonya/frontend-releases]   FRONTEND_STATE_DIR [/opt/shoonya/frontend-state]
#   FRONTEND_PULLER_API, FRONTEND_ASSET_URL_PREFIX, FRONTEND_CURL_PROTO [=https] (tests use =file)
#   FRONTEND_ALLOWED_SIGNERS [/etc/shoonya/frontend-release.allowed_signers]
#   FRONTEND_API_HOST (when set, the bundle must name https://<host>)   FRONTEND_MAX_FAILURES [6]
#   FRONTEND_NOW (tests only: fixed UTC time YYYYMMDDHHMM)
set -euo pipefail
umask 022
export LC_ALL=C

REL=${FRONTEND_RELEASES_DIR:-/opt/shoonya/frontend-releases}
STATE=${FRONTEND_STATE_DIR:-/opt/shoonya/frontend-state}
API=${FRONTEND_PULLER_API:-https://api.github.com/repos/sourav-dhar/shoonya-tp-studio/releases/latest}
PREFIX=${FRONTEND_ASSET_URL_PREFIX:-https://github.com/sourav-dhar/shoonya-tp-studio/releases/download/}
PROTO=${FRONTEND_CURL_PROTO:-=https}
ALLOWED=${FRONTEND_ALLOWED_SIGNERS:-/etc/shoonya/frontend-release.allowed_signers}
API_HOST=${FRONTEND_API_HOST:-}
MAX_FAILURES=${FRONTEND_MAX_FAILURES:-6}

TAG_RE='^frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}$'
ARCHIVE_CAP=209715200   # 200 MB
SMALL_CAP=65536         # 64 KB: SHA256SUMS and its signature

DRY=0
DL=""        # this run's download directory
INC=""       # releases/.incoming-<tag> until it is moved into place
NEWLINK=""   # current.new.<pid> until it is renamed over `current`

log() { printf '%s\n' "$*"; logger -t frontend-puller -- "$*" >/dev/null 2>&1 || true; }
die() { local code=$1; shift; log "$*"; exit "$code"; }
usage() { sed -n '2,/^set -e/p' "$0" | sed '$d; s/^# \{0,1\}//' >&2; }

[ "$(id -u)" -ne 0 ] || { echo "frontend-puller: refusing to run as root" >&2; exit 2; }   # mut:root-guard

cmd=${1:-pull}
case "$cmd" in
  pull)
    [ $# -eq 0 ] || shift
    for a in "$@"; do
      case "$a" in
        --dry-run) DRY=1 ;;
        *) usage; exit 2 ;;
      esac
    done ;;
  status|list|rollback|unskip|crash-alert) echo "frontend-puller: '$cmd' is not available in this version" >&2; exit 2 ;;
  *) usage; exit 2 ;;
esac
[[ $MAX_FAILURES =~ ^[0-9]+$ ]] || { echo "frontend-puller: FRONTEND_MAX_FAILURES must be a number" >&2; exit 2; }
[[ $API_HOST =~ ^[A-Za-z0-9.-]*$ ]] || { echo "frontend-puller: FRONTEND_API_HOST is not a host name" >&2; exit 2; }

# ---- helpers ----------------------------------------------------------------------------------------------

now() { printf '%s' "${FRONTEND_NOW:-$(date -u +%Y%m%d%H%M)}"; }
now_epoch() { local n; n=$(now); date -u -d "${n:0:8} ${n:8:2}:${n:10:2}" +%s; }

# alert <reason> <tag or -> <detail>: one outbox file per tag and reason (per day when there is no tag)
alert() {
  local reason=$1 tag=$2 detail=$3 marker epoch n=0 name tmp
  if [ "$DRY" = 1 ]; then log "dry-run: would alert $reason"; return 0; fi
  if [ "$tag" = - ]; then marker="$STATE/alerted-$reason-$(now | cut -c1-8)"; else marker="$STATE/alerted-$tag-$reason"; fi
  [ ! -e "$marker" ] || return 0
  epoch=$(now_epoch)
  while :; do   # the file name has second resolution: take the next free second
    name="$STATE/outbox/$(date -u -d "@$((epoch + n))" +%Y%m%dT%H%M%SZ)-$reason.msg"
    [ ! -e "$name" ] && break
    n=$((n + 1))
  done
  tmp="$STATE/outbox/.tmp.$$"
  { printf '%s\n' "$tag"; printf '%s\n' "$detail" | tr -c '[:print:]\n\t' '?'; } | head -c 4096 > "$tmp"
  mv -T "$tmp" "$name"
  : > "$marker"
}

# reject <code> <reason> <tag or -> <detail>: alert, skip this tag from now on, exit
reject() {
  local code=$1 reason=$2 tag=$3 detail=$4
  log "refused $tag: $detail"
  alert "$reason" "$tag" "$detail"
  if [ "$tag" != - ] && [ "$DRY" = 0 ]; then : > "$STATE/skip-$tag"; fi
  exit "$code"
}

# bump_failures <tag>: count a transient failure of this tag, print the new count
bump_failures() {
  local f="$STATE/failures-$1" n=0
  if [ -f "$f" ]; then n=$(head -c 12 "$f"); fi
  [[ $n =~ ^[0-9]+$ ]] || n=0
  n=$((n + 1))
  if [ "$DRY" = 0 ]; then printf '%s\n' "$n" > "$f"; fi
  printf '%s' "$n"
}

cleanup() {
  if [ -n "$DL" ]; then rm -rf "$DL"; fi
  if [ -n "$INC" ]; then rm -rf "$INC"; fi
  if [ -n "$NEWLINK" ]; then rm -f "$NEWLINK"; fi
}

# ---- the validators (python3 -I: no site, no cwd or environment imports) ----------------------------------

PY_PARSE=$(cat <<'PY'
import json, re, sys
def bad(): sys.exit(3)
try:
    d = json.load(open(sys.argv[1], 'rb'))
except Exception:
    bad()
if not isinstance(d, dict): bad()
tag = d.get('tag_name')
if not (isinstance(tag, str) and re.fullmatch(r'frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}', tag)): bad()  # mut:tag-regex
draft, pre, assets = d.get('draft'), d.get('prerelease'), d.get('assets')
if not (isinstance(draft, bool) and isinstance(pre, bool) and isinstance(assets, list)): bad()
want = {tag + '.tar.gz', 'SHA256SUMS', 'SHA256SUMS.sig'}
seen = {}
for a in assets:
    if not isinstance(a, dict): bad()
    name = a.get('name')
    if not isinstance(name, str) or name not in want: continue
    size, url = a.get('size'), a.get('browser_download_url')
    if name in seen: bad()
    if not (isinstance(size, int) and not isinstance(size, bool) and 1 <= size <= 2 ** 40): bad()
    if not (isinstance(url, str) and re.fullmatch(r'[!-~]{1,2048}', url)): bad()
    seen[name] = (size, url)
print('tag\t%s\t%d\t%d' % (tag, draft, pre))
for name, (size, url) in sorted(seen.items()):
    print('asset\t%s\t%d\t%s' % (name, size, url))
PY
)

PY_SUMS=$(cat <<'PY'
import re, sys
tag, path = sys.argv[1], sys.argv[2]
data = open(path, 'rb').read()
if not re.fullmatch(rb'[0-9a-f]{64}  ' + re.escape(tag.encode()) + rb'\.tar\.gz\n', data): sys.exit(1)  # mut:sums-format
PY
)

PY_LIST=$(cat <<'PY'
import sys, tarfile
MAX_MEMBERS, MAX_BYTES = 5000, 200 * 1024 * 1024
def bad(why):
    sys.stderr.write(why + '\n')
    sys.exit(1)
try:
    tf = tarfile.open(sys.argv[1], 'r:gz')
except Exception:
    bad('archive unreadable')
count = total = 0
try:
    for m in tf:
        count += 1
        n = m.name
        if count > MAX_MEMBERS: bad('too many members')  # mut:tar-count
        if m.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE): bad('a member is not a plain file or directory')  # mut:tar-type
        if '\0' in n or '\n' in n or '\r' in n: bad('control character in a member name')  # mut:tar-ctrl
        if n != '.' and not n.startswith('./'): bad('a member name does not start with ./')  # mut:tar-prefix
        if '..' in n.split('/'): bad('.. in a member name')  # mut:tar-dotdot
        total += m.size if m.isreg() else 0
        if total > MAX_BYTES: bad('unpacked size over the limit')  # mut:tar-size
except SystemExit:
    raise
except Exception:
    bad('archive unreadable')
if count == 0: bad('archive is empty')
PY
)

PY_SMOKE=$(cat <<'PY'
import json, os, re, sys
root, host = sys.argv[1], sys.argv[2]
def bad(why):
    sys.stderr.write(why + '\n')
    sys.exit(1)
try:
    html = open(os.path.join(root, 'index.html'), 'rb').read()
except OSError:
    bad('no index.html')
if len(html) < 500: bad('index.html is under 500 bytes')  # mut:smoke-small
if b'id="root"' not in html: bad('index.html has no root element')  # mut:smoke-root
if b'<title>Shoonya TP Studio</title>' not in html: bad('index.html has the wrong title')  # mut:smoke-title
m = re.search(rb'/static/js/main\.[A-Za-z0-9._-]+\.js', html)
if not m or not os.path.isfile(os.path.join(root, m.group(0).decode().lstrip('/'))): bad('the main bundle named by index.html is missing')  # mut:smoke-main
try:
    files = json.load(open(os.path.join(root, 'asset-manifest.json'), 'rb'))['files']
    values = list(files.values())
except Exception:
    bad('asset-manifest.json is unreadable')
missing = [v for v in values if not isinstance(v, str) or '..' in v.split('/') or not os.path.isfile(os.path.join(root, v.lstrip('/')))]
if missing: bad('asset-manifest.json names a file the build does not hold')  # mut:smoke-manifest
total = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(root) for f in fs)
if not (1024 * 1024 <= total <= 200 * 1024 * 1024): bad('build size is outside 1-200 MB')  # mut:smoke-size
js = os.path.join(root, 'static', 'js')
hit = any(('https://' + host).encode() in open(os.path.join(js, f), 'rb').read() for f in os.listdir(js) if f.endswith('.js')) if os.path.isdir(js) else False
if host and not hit: bad('no bundle names the expected API origin')  # mut:smoke-host
PY
)

# ---- the pull ---------------------------------------------------------------------------------------------

mkdir -p "$STATE/outbox" "$REL/releases" 2>/dev/null || die 1 "cannot create the state and releases directories"
if [ ! -w "$STATE" ] || [ ! -w "$STATE/outbox" ] || [ ! -w "$REL" ] || [ ! -w "$REL/releases" ]; then die 1 "the state or releases directory is not writable"; fi   # mut:writable
[ -r "$ALLOWED" ] || die 1 "the allowed-signers file is not readable"   # mut:allowed-file

exec 9>"$STATE/puller.lock"
flock -n 9 || die 13 "another run holds the lock"   # mut:lock
: > "$STATE/last-run-start"

trap cleanup EXIT   # mut:cleanup-trap
rm -rf "$REL"/current.new.* "$REL"/releases/.incoming-* "$STATE"/incoming.*   # mut:cleanup-stale
DL="$STATE/incoming.$$"
mkdir "$DL"

# 1. the latest release
curl -q -fsS --proto "$PROTO" --proto-redir "$PROTO" --max-redirs 5 --max-time 30 --max-filesize 1048576 \
  -H 'Accept: application/vnd.github+json' -o "$DL/latest.json" -- "$API" 2>"$DL/curl.err" \
  || die 15 "could not fetch the latest release: $(head -c 200 "$DL/curl.err" | tr -c '[:print:]' '?')"
: > "$STATE/last-success"
parsed=$(python3 -I -c "$PY_PARSE" "$DL/latest.json" 2>/dev/null) || reject 10 verify-failed - "release JSON is malformed or names an unacceptable tag"   # mut:json-parse

declare -A SIZE=() URL=()
TAG=""; DRAFT=1; PRE=1
while IFS=$'\t' read -r kind a b c; do
  case "$kind" in
    tag) TAG=$a; DRAFT=$b; PRE=$c ;;
    asset) SIZE[$a]=$b; URL[$a]=$c ;;
  esac
done <<<"$parsed"
[[ $TAG =~ $TAG_RE ]] || reject 10 verify-failed - "release JSON names an unacceptable tag"   # mut:tag-regex-bash

if [ "$DRAFT$PRE" != 00 ]; then log "ignoring $TAG: draft or prerelease"; exit 0; fi   # mut:draft
[ ! -e "$STATE/skip-$TAG" ] || die 0 "skipping $TAG (refused earlier)"   # mut:skip-marker
cur=$(readlink "$REL/current" 2>/dev/null || true)
[ "$cur" != "releases/$TAG" ] || die 0 "up to date ($TAG)"
cur=${cur#releases/}
if [[ $cur =~ $TAG_RE ]] && [[ "${TAG:9:13}" < "${cur:9:13}" ]]; then   # mut:older-tag
  alert older-tag "$TAG" "the latest release $TAG is older than the live $cur; use rollback by hand"
  die 17 "refusing $TAG: older than the live $cur"
fi

ARCHIVE="$TAG.tar.gz"
for n in "$ARCHIVE" SHA256SUMS SHA256SUMS.sig; do
  [ -n "${URL[$n]:-}" ] || die 14 "release $TAG is incomplete (no $n yet)"   # mut:missing-assets
done
for n in "$ARCHIVE" SHA256SUMS SHA256SUMS.sig; do
  [ "${URL[$n]}" = "${PREFIX}${TAG}/${n}" ] || reject 10 verify-failed "$TAG" "the URL of $n is outside the release prefix"   # mut:url-prefix
done
[ "${SIZE[$ARCHIVE]}" -le "$ARCHIVE_CAP" ] || reject 10 verify-failed "$TAG" "the archive is larger than $ARCHIVE_CAP bytes"   # mut:size-cap-archive
[ "${SIZE[SHA256SUMS]}" -le "$SMALL_CAP" ] && [ "${SIZE[SHA256SUMS.sig]}" -le "$SMALL_CAP" ] || reject 10 verify-failed "$TAG" "SHA256SUMS or its signature is larger than $SMALL_CAP bytes"   # mut:size-cap-small

# 2. download
for n in "$ARCHIVE" SHA256SUMS SHA256SUMS.sig; do
  cap=$SMALL_CAP; [ "$n" != "$ARCHIVE" ] || cap=$ARCHIVE_CAP
  if ! curl -q -fsSL --proto "$PROTO" --proto-redir "$PROTO" --max-redirs 5 --retry 3 --max-time 300 --max-filesize "$cap" \
       -o "$DL/$n" -- "${URL[$n]}" 2>/dev/null; then
    f=$(bump_failures "$TAG"); die 15 "download of $n failed (failure $f)"
  fi
  [ "$(stat -c %s "$DL/$n")" = "${SIZE[$n]}" ] || { f=$(bump_failures "$TAG"); die 15 "$n has the wrong size (failure $f)"; }   # mut:size-match
done

# 3. signature, then SHA256SUMS format and name, then checksum
ssh-keygen -Y verify -f "$ALLOWED" -I frontend-release -n shoonya-frontend-release -s "$DL/SHA256SUMS.sig" < "$DL/SHA256SUMS" >/dev/null 2>&1 || reject 10 verify-failed "$TAG" "signature check failed"   # mut:signature
python3 -I -c "$PY_SUMS" "$TAG" "$DL/SHA256SUMS" || reject 10 verify-failed "$TAG" "SHA256SUMS is not exactly one line naming $ARCHIVE"
if ! (cd "$DL" && sha256sum -c --status --strict SHA256SUMS); then   # mut:checksum
  f=$(bump_failures "$TAG")
  [ "$f" -lt "$MAX_FAILURES" ] || reject 10 verify-failed "$TAG" "the checksum of $ARCHIVE still does not match after $f tries"
  die 15 "checksum mismatch (failure $f of $MAX_FAILURES)"
fi

# 4. the archive's listing, then extraction
why=$(python3 -I -c "$PY_LIST" "$DL/$ARCHIVE" 2>&1 >/dev/null) || reject 10 verify-failed "$TAG" "archive refused: $(printf '%s' "$why" | head -c 200)"
INC="$REL/releases/.incoming-$TAG"
mkdir "$INC"
tar -xzf "$DL/$ARCHIVE" --no-same-owner --no-same-permissions -C "$INC" 2>/dev/null || reject 10 verify-failed "$TAG" "the archive could not be extracted"
chmod -R u=rwX,go=rX "$INC"

# 5. smoke checks
why=$(python3 -I -c "$PY_SMOKE" "$INC" "$API_HOST" 2>&1 >/dev/null) || reject 11 smoke-failed "$TAG" "smoke check failed: $(printf '%s' "$why" | head -c 200)"
if [ "$DRY" = 1 ]; then log "would deploy $TAG"; exit 0; fi

# 6. put it in place: the directory first, then one rename of the symlink
if [ -e "$REL/releases/$TAG" ] || [ -L "$REL/releases/$TAG" ]; then rm -rf "${REL:?}/releases/$TAG"; fi
mv -T "$INC" "$REL/releases/$TAG"
INC=""
NEWLINK="$REL/current.new.$$"
ln -s "releases/$TAG" "$NEWLINK"
mv -T "$NEWLINK" "$REL/current"
NEWLINK=""
printf '%s\n' "$TAG" >> "$STATE/history"
rm -f "$STATE/failures-$TAG"
log "deployed $TAG"
