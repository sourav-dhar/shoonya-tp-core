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
# Alerts are files in $FRONTEND_STATE_DIR/outbox/ (a root helper turns them into mail; 3.0-8a2). ALERT TEXT IS DATA
# for that root helper, never code or header material: the helper must use a fixed subject chosen from the reason in
# the file name, re-validate the first line (the tag) against the tag pattern, quote the body, and never copy any
# detail into a mail header. The puller itself strips control characters from everything it logs or writes.
#
# Environment (all read by systemd from a root-owned file in production):
#   FRONTEND_RELEASES_DIR [/opt/shoonya/frontend-releases]   FRONTEND_STATE_DIR [/opt/shoonya/frontend-state]
#   FRONTEND_ALLOWED_SIGNERS [/etc/shoonya/frontend-release.allowed_signers]
#   FRONTEND_API_HOST: REQUIRED for a real pull (the bundle must name https://<host>); a dry run may omit it
#   FRONTEND_MAX_FAILURES [6]: checksum mismatches of one tag before it is refused for good
# Test hooks, honoured ONLY when FRONTEND_TEST_MODE=1 (otherwise ignored, so a stray variable cannot redirect a
# production pull): FRONTEND_PULLER_API, FRONTEND_ASSET_URL_PREFIX, FRONTEND_CURL_PROTO (tests use =file),
# FRONTEND_NOW (fixed UTC time YYYYMMDDHHMM), FRONTEND_TEST_PATH, FRONTEND_ALLOW_NO_API_HOST=1.
#
# Notes. The API fetch has no -L on purpose: a renamed repository answers with a redirect, which ends in exit 15
# until someone fixes the URL (the 8a2 stale-fetch alert reports it). Releases are made read-only after the smoke
# checks, so anything that deletes one (stale cleanup here, retention in 8a2) must `chmod -R u+w` it first.
set -euo pipefail
umask 077   # mut:umask
# (state files, the lock, the outbox and the download directory are private; extraction uses 022 below)
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin   # mut:fixed-path
unset TAR_OPTIONS   # mut:unset-tar-options

TEST_MODE=0; [ "${FRONTEND_TEST_MODE:-}" = 1 ] && TEST_MODE=1   # mut:test-mode
API=https://api.github.com/repos/sourav-dhar/shoonya-tp-studio/releases/latest
PREFIX=https://github.com/sourav-dhar/shoonya-tp-studio/releases/download/
PROTO="=https"
NOW_OVERRIDE=""
INSPECTOR_OVERRIDE=""
if [ "$TEST_MODE" = 1 ]; then
  API=${FRONTEND_PULLER_API:-$API}; PREFIX=${FRONTEND_ASSET_URL_PREFIX:-$PREFIX}; PROTO=${FRONTEND_CURL_PROTO:-$PROTO}
  NOW_OVERRIDE=${FRONTEND_NOW:-}
  [ -z "${FRONTEND_TEST_PATH:-}" ] || export PATH=$FRONTEND_TEST_PATH
  INSPECTOR_OVERRIDE=${FRONTEND_ARCHIVE_INSPECTOR:-}
fi
REL=${FRONTEND_RELEASES_DIR:-/opt/shoonya/frontend-releases}
STATE=${FRONTEND_STATE_DIR:-/opt/shoonya/frontend-state}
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

log() {   # control characters (other than newline) never reach the terminal or the journal
  local msg; msg=$(printf '%s' "$*" | tr -c '[:print:]\n' '?')   # mut:log-sanitize
  printf '%s\n' "$msg"; logger -t frontend-puller -- "$msg" >/dev/null 2>&1 || true
}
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
if [ "$DRY" = 0 ] && [ -z "$API_HOST" ] && ! { [ "$TEST_MODE" = 1 ] && [ "${FRONTEND_ALLOW_NO_API_HOST:-}" = 1 ]; }; then   # mut:host-required
  echo "frontend-puller: FRONTEND_API_HOST is not set; a real pull needs it for the bundle's API-origin check" >&2; exit 1
fi

# ---- helpers ----------------------------------------------------------------------------------------------

now() { printf '%s' "${NOW_OVERRIDE:-$(date -u +%Y%m%d%H%M)}"; }
now_epoch() { local n; n=$(now); date -u -d "${n:0:8} ${n:8:2}:${n:10:2}" +%s; }

# alert <reason> <tag or -> <detail>: one outbox file per tag and reason (per day when there is no tag)
alert() {
  local reason=$1 tag=$2 detail=$3 marker epoch n=0 name tmp
  if [ "$DRY" = 1 ]; then log "dry-run: would alert $reason"; return 0; fi
  if [ "$tag" = - ]; then marker="$STATE/alerted-$reason-$(now | cut -c1-8)"; else marker="$STATE/alerted-$tag-$reason"; fi
  [ ! -e "$marker" ] || return 0
  epoch=$(now_epoch) || return 1
  while :; do   # the file name has second resolution: take the next free second
    name="$STATE/outbox/$(date -u -d "@$((epoch + n))" +%Y%m%dT%H%M%SZ)-$reason.msg"
    [ ! -e "$name" ] && break
    n=$((n + 1))
  done
  tmp="$STATE/outbox/.tmp.$$"
  { printf '%s\n' "$tag"; printf '%s\n' "$detail" | tr -c '[:print:]\n\t' '?'; } | head -c 4096 > "$tmp"
  mv -T "$tmp" "$name" || return 1
  : > "$marker"
}

# reject <code> <reason> <tag or -> <detail>: alert, skip this tag from now on, exit
reject() {
  local code=$1 reason=$2 tag=$3 detail=$4
  log "refused $tag: $detail"
  if [ "$tag" != - ] && [ "$DRY" = 0 ]; then : > "$STATE/skip-$tag"; fi   # the marker first: a failing alert must not undo it
  alert "$reason" "$tag" "$detail" || true   # mut:alert-nonfatal
  exit "$code"
}

# bump_failures <counter> <tag>: count a failure of this tag in its own counter file, print the new count.
# Download failures and checksum mismatches are counted apart: network blips must not use up the checksum limit.
bump_failures() {
  local f="$STATE/$1-$2" n=0
  if [ -f "$f" ]; then n=$(head -c 12 "$f"); fi
  [[ $n =~ ^[0-9]+$ ]] || n=0
  n=$((n + 1))
  if [ "$DRY" = 0 ]; then printf '%s\n' "$n" > "$f"; fi
  printf '%s' "$n"
}

# remove_tree <path>: releases are read-only once built, so make them writable first
remove_tree() { chmod -R u+w "$1" 2>/dev/null || true; rm -rf "$1"; }

cleanup() {
  if [ -n "$DL" ]; then remove_tree "$DL"; fi
  if [ -n "$INC" ]; then remove_tree "$INC"; fi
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

# The archive inspector is the frontend release job's own checker (frontend repository, scripts/release/archive.py,
# `inspect` mode), copied byte for byte to frontend-archive.py next to this script and pinned by hash below. It runs
# from the server's copy; the release archive can never supply its own checker. What it refuses: PAX and sparse
# records, anything but plain files and directories, owners other than root, unsafe modes, duplicate or
# directory/file-confused members, unclean paths, data after the end of the tar stream (including a second gzip
# member), an unpacked size or member count over the limits, and an archive without ./index.html.
INSPECTOR_SHA256=b8ca927bc3d355566d69ecc0f4182e39a18f8b5af7ac542fb5bbfbdb745b0774   # frontend commit 283ad9e6 (pending the final hardened file)
# the limits are set here, not read from the caller's environment (the inspector only lets a limit go down)
INSPECTOR_ENV=(RELEASE_MAX_MEMBERS=5000 RELEASE_MAX_UNPACKED_BYTES=209715200 RELEASE_MAX_ARCHIVE_BYTES=209715200)   # 5000 members, 200 MB

# On top of the inspector the puller allows only a plain-ASCII set of names (a build has no spaces, non-ASCII or
# control characters, no dotfiles, no component starting with -) and counts the members for the tree check below.
PY_NAMES=$(cat <<'PY'
import re, sys, tarfile
NAME = re.compile(r'\./[A-Za-z0-9._@+/-]+')
def bad(why):
    sys.stderr.write(why + '\n')
    sys.exit(1)
listed = 0
try:
    with tarfile.open(sys.argv[1], 'r:gz') as tf:
        for m in tf:
            n = m.name
            if n == '.': continue
            if not NAME.fullmatch(n): bad('a member name is not ./ followed by characters from A-Za-z0-9._@+/- (a space, non-ASCII or control character)')  # mut:tar-names
            if any(c == '' or c[0] in '.-' for c in n.split('/')[1:]): bad('an empty, dot or dash-leading name component')  # mut:tar-dot
            listed += 1
except SystemExit:
    raise
except Exception:
    bad('archive unreadable')
print(listed)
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
srcs = re.findall(rb'<script\b[^>]*?\bsrc\s*=\s*["\']?([^"\'\s>]+)', html, re.I)
if any(re.match(rb'(?i)([a-z][a-z0-9+.-]*:|//)', s) for s in srcs): bad('index.html loads a script from another origin')  # mut:smoke-script-origin
try:
    files = json.load(open(os.path.join(root, 'asset-manifest.json'), 'rb'))['files']
    values = list(files.values())
except Exception:
    bad('asset-manifest.json is unreadable')
missing = [v for v in values if not isinstance(v, str) or '..' in v.split('/') or not os.path.isfile(os.path.join(root, v.lstrip('/')))]
if missing: bad('asset-manifest.json names a file the build does not hold')  # mut:smoke-manifest
allfiles = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs]
listed = {v.lstrip('/') for v in values}
unlisted = [f for f in allfiles if f.startswith('static/') and f not in listed and not f.endswith('.LICENSE.txt')]
if unlisted: bad('a file under static/ is not in asset-manifest.json')  # mut:smoke-unlisted
if any(os.path.basename(f).startswith('service-worker') for f in allfiles): bad('a service worker file is present')  # mut:smoke-sw
if any(os.path.getsize(os.path.join(root, f)) > 50 * 1024 * 1024 for f in allfiles): bad('a file is over 50 MB')  # mut:smoke-filecap
total = sum(os.path.getsize(os.path.join(root, f)) for f in allfiles)
if not (1024 * 1024 <= total <= 200 * 1024 * 1024): bad('build size is outside 1-200 MB')  # mut:smoke-size
js = os.path.join(root, 'static', 'js')
DELIM = rb'(?:[/"\'`\\\s]|$)'  # mut:host-delim
origin = re.compile(re.escape(('https://' + host).encode()) + DELIM)   # the host must END at a delimiter
hit = any(origin.search(open(os.path.join(js, f), 'rb').read()) for f in os.listdir(js) if f.endswith('.js')) if os.path.isdir(js) else False
if host and not hit: bad('no bundle names the expected API origin')  # mut:smoke-host
PY
)

# ---- the pull ---------------------------------------------------------------------------------------------

INSPECTOR=${INSPECTOR_OVERRIDE:-$(dirname "$(readlink -f "$0")")/frontend-archive.py}
# setup problems are exit 1 and never a verdict on a release: no skip marker, no alert
for t in ssh-keygen python3 curl tar sha256sum flock find du head; do command -v "$t" >/dev/null 2>&1 || die 1 "required tool is missing: $t"; done   # mut:setup-tools
grep -Eqs '^frontend-release namespaces="shoonya-frontend-release" ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$' "$ALLOWED" || die 1 "the allowed-signers file is missing, unreadable or has no usable key line"   # mut:setup-signers
[ "$(sha256sum "$INSPECTOR" 2>/dev/null | cut -d' ' -f1)" = "$INSPECTOR_SHA256" ] || die 1 "the archive inspector is missing or is not the pinned version"   # mut:inspector-pin
mkdir -p "$STATE/outbox" "$REL/releases" 2>/dev/null || die 1 "cannot create the state and releases directories"
if [ ! -w "$STATE" ] || [ ! -w "$STATE/outbox" ] || [ ! -w "$REL" ] || [ ! -w "$REL/releases" ]; then die 1 "the state or releases directory is not writable"; fi   # mut:writable

exec 9>"$STATE/puller.lock"
flock -n 9 || die 13 "another run holds the lock"   # mut:lock
: > "$STATE/last-run-start"

trap cleanup EXIT   # mut:cleanup-trap
rm -f "$REL"/current.new.*; for d in "$REL"/releases/.incoming-* "$STATE"/incoming.*; do [ ! -e "$d" ] || remove_tree "$d"; done   # mut:cleanup-stale
DL="$STATE/incoming.$$"
mkdir "$DL"

# 1. the latest release
curl -q -fsS --proto "$PROTO" --proto-redir "$PROTO" --max-redirs 5 --max-time 30 --max-filesize 1048576 \
  -H 'Accept: application/vnd.github+json' -o "$DL/latest.json" -- "$API" 2>"$DL/curl.err" \
  || die 15 "could not fetch the latest release: $(head -c 200 "$DL/curl.err")"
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
if [ -e "$REL/current" ] || [ -L "$REL/current" ]; then   # a missing current is a first install and has nothing to compare
  # a current that is not releases/<tag> (an absolute link, a plain directory) cannot be compared: refuse rather than skip the replay check
  [[ $cur =~ ^releases/frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}$ ]] || { alert older-tag "$TAG" "current is not a link to releases/<tag>; the replay check cannot run" || true; die 17 "refusing $TAG: current is not a release link"; }   # mut:current-valid
  cur=${cur#releases/}
  if [[ "${TAG:9:13}" < "${cur:9:13}" ]]; then   # mut:older-tag
    alert older-tag "$TAG" "the latest release $TAG is older than the live $cur; use rollback by hand" || true
    die 17 "refusing $TAG: older than the live $cur"
  fi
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
    f=$(bump_failures failures "$TAG"); die 15 "download of $n failed (failure $f)"
  fi
  [ "$(stat -c %s "$DL/$n")" = "${SIZE[$n]}" ] || { f=$(bump_failures failures "$TAG"); die 15 "$n has the wrong size (failure $f)"; }   # mut:size-match
done

# 3. signature, then SHA256SUMS format and name, then checksum
ssh-keygen -Y verify -f "$ALLOWED" -I frontend-release -n shoonya-frontend-release -s "$DL/SHA256SUMS.sig" < "$DL/SHA256SUMS" >/dev/null 2>&1 || reject 10 verify-failed "$TAG" "signature check failed"   # mut:signature
python3 -I -c "$PY_SUMS" "$TAG" "$DL/SHA256SUMS" || reject 10 verify-failed "$TAG" "SHA256SUMS is not exactly one line naming $ARCHIVE"
if ! (cd "$DL" && sha256sum -c --status --strict SHA256SUMS); then   # mut:checksum
  f=$(bump_failures checksum-failures "$TAG")   # mut:cs-counter
  [ "$f" -lt "$MAX_FAILURES" ] || reject 10 verify-failed "$TAG" "the checksum of $ARCHIVE still does not match after $f tries"
  die 15 "checksum mismatch (failure $f of $MAX_FAILURES)"
fi

# 4. the inspector, the name rules, extraction, then a look at what was extracted
why=$(env "${INSPECTOR_ENV[@]}" python3 -I "$INSPECTOR" inspect "$DL/$ARCHIVE" 2>&1) || reject 10 verify-failed "$TAG" "archive refused: $(printf '%s' "$why" | head -c 200)"   # mut:inspect
listing=$(python3 -I -c "$PY_NAMES" "$DL/$ARCHIVE" 2>"$DL/py.err") || reject 10 verify-failed "$TAG" "archive refused: $(head -c 200 "$DL/py.err")"
INC="$REL/releases/.incoming-$TAG"
mkdir "$INC"
( umask 022; tar -xzf "$DL/$ARCHIVE" --no-same-owner --no-same-permissions --no-overwrite-dir --force-local -C "$INC" ) 2>/dev/null || reject 10 verify-failed "$TAG" "the archive could not be extracted"   # mut:tar-rc
chmod -R u=rwX,go=rX "$INC"   # mut:chmod
odd=$(find "$INC" \( -type l -o ! \( -type f -o -type d \) \) -print -quit)
[ -z "$odd" ] || reject 10 verify-failed "$TAG" "an extracted entry is not a plain file or directory"   # mut:tree-links
[ "$(find "$INC" -mindepth 1 | wc -l | tr -d ' ')" = "$listing" ] || reject 10 verify-failed "$TAG" "the extracted tree does not match the archive listing"   # mut:tree-count
[ "$(du -sb "$INC" | cut -f1)" -le "$((ARCHIVE_CAP + 5001 * 4096))" ] || reject 10 verify-failed "$TAG" "the extracted tree is larger than the limit"   # mut:tree-du

# 5. smoke checks
why=$(python3 -I -c "$PY_SMOKE" "$INC" "$API_HOST" 2>&1 >/dev/null) || reject 11 smoke-failed "$TAG" "smoke check failed: $(printf '%s' "$why" | head -c 200)"
if [ "$DRY" = 1 ]; then log "would deploy $TAG"; exit 0; fi
chmod -R a-w "$INC"   # mut:readonly

# 6. put it in place: the directory first, then one rename of the symlink
if [ -e "$REL/releases/$TAG" ] || [ -L "$REL/releases/$TAG" ]; then remove_tree "${REL:?}/releases/$TAG"; fi
mv -T "$INC" "$REL/releases/$TAG"
INC=""
NEWLINK="$REL/current.new.$$"
ln -s "releases/$TAG" "$NEWLINK"
mv -T "$NEWLINK" "$REL/current"   # mut:swap-atomic
NEWLINK=""
printf '%s\n' "$TAG" >> "$STATE/history"
rm -f "$STATE/failures-$TAG" "$STATE/checksum-failures-$TAG"
log "deployed $TAG"
