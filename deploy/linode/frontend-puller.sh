#!/usr/bin/env bash
# Pull the newest signed frontend release from GitHub and switch the served build to it, or change nothing.
#
#   frontend-puller.sh [pull [--dry-run]]      the default: fetch, verify, switch, check, prune
#   frontend-puller.sh status | list           read-only (no lock, no writes, no secrets, no host names)
#   frontend-puller.sh rollback [<tag>]        switch back to the previous (or the named) release; skips the one left
#   frontend-puller.sh unskip <tag>            forget that a release was refused or rolled back; reset its counters
#   frontend-puller.sh prune                   apply the retention now (also runs after every deploy)
#   frontend-puller.sh crash-alert             queue one "crashed" alert a day (run by the unit's OnFailure=)
#   frontend-puller.sh adopt                   once, run by frontend-puller-install.sh: the hand-built site, copied to
#                                              releases/frontend-00000000-0000-0000000, becomes the first release
#
# Runs every few minutes as an unprivileged user (never root: exit 2, for every command). It holds no secret; its only
# trust anchor is the allowed-signers file (a public key). It writes only under FRONTEND_RELEASES_DIR and
# FRONTEND_STATE_DIR. pull, rollback, unskip, prune and adopt hold one lock (puller.lock), so they never overlap.
# A release is deployed only when ALL of these pass, in this order:
#   asset URLs under the release prefix and sizes within caps -> disk space -> download -> signature by the pinned
#   principal in the pinned namespace -> SHA256SUMS is exactly one line naming this tag's archive -> checksum ->
#   archive inspector and name rules -> extraction -> smoke checks.
# Then, in this order: the live release's lazy chunks are hard-linked into the new build (carry-forward: only files
# its manifest lists under /static/, never over the new build's own files), a digest of the tree is recorded, the
# release is made read-only, `current` (a relative symlink) is switched with one rename(2), and the web server is asked
# for the index and the main bundle (post-swap check, three tries 10 seconds apart): on a mismatch the old build is
# switched back, the tag is skipped and exit 12 follows. A marker postcheck-pending-<tag> exists from before the switch
# until the verdict, so a run killed in between is caught by the next run, which runs the check (or goes back). Last, the retention keeps `current`, the previous release, `keep-<tag>` markers and the
# newest FRONTEND_KEEP releases that were not refused. Anything else leaves the live site untouched.
# rollback only accepts a release this puller deployed (it is in the history), still a plain real directory owned by
# the puller's user, without a link or special file, whose files, modes and directories still match the digest
# recorded at deploy time (the pre-puller build frontend-00000000-0000-0000000 has none: it needs the explicit flag
# FRONTEND_ALLOW_PREPULLER_ROLLBACK=1 until the install records a digest for it) and that passes the smoke checks again.
#
# Exit codes: 0 deployed, nothing to do, or ignored (draft, prerelease, skipped tag); 1 setup problem (unwritable
# target, missing allowed-signers file) or crash; 2 usage, run as root, or a refused rollback/unskip/prune; 10
# verification failed (alert, skip the tag); 11 smoke failed (alert, skip); 12 post-swap check failed, rolled back
# (alert, skip); 13 another run holds the lock (quiet); 14 release incomplete (quiet); 15 transient download, size,
# checksum or fetch failure (quiet; one alert a day once no fetch has worked for FRONTEND_STALE_HOURS); 16 not enough
# free disk (alert once a day); 17 the latest tag is older than `current` (alert once). Systemd treats 10-17 as
# handled; any other code, a signal or a timeout is a crash.
#
# Alerts are files in $FRONTEND_STATE_DIR/outbox/ (frontend-puller-alert.sh, run as root, turns them into mail).
# ALERT TEXT IS DATA for that root helper, never code or header material: the helper chooses a fixed subject from the
# reason in the file name, re-validates the first line (the tag), quotes the body, and never copies any detail into a
# mail header. The puller itself strips control characters from everything it logs or writes. Rate limits: one alert
# per tag and reason (one a day when there is no tag), and at most 5 per reason per day, whatever tags are published.
#
# Environment (all read by systemd from a root-owned file in production):
#   FRONTEND_RELEASES_DIR [/opt/shoonya/frontend-releases]   FRONTEND_STATE_DIR [/opt/shoonya/frontend-state]
#   FRONTEND_ALLOWED_SIGNERS [/etc/shoonya/frontend-release.allowed_signers]
#   FRONTEND_API_HOST: REQUIRED for a real pull, for rollback and for adopt (the bundle must name https://<host>)
#   FRONTEND_APP_HOST: the web server's host name for the post-swap check. A pull REFUSES to run (exit 1) without it,
#   unless FRONTEND_POSTCHECK=off says knowingly that there is no check (then `status` shows "post-swap check: OFF")
#   FRONTEND_ALLOW_PREPULLER_ROLLBACK [0]: 1 lets rollback accept the pre-puller build, which has no recorded digest;
#   leave it 0 once the install has recorded digest-frontend-00000000-0000-0000000 (a digest makes the flag unnecessary)
#   FRONTEND_MAX_FAILURES [6]: checksum mismatches of one tag before it is refused for good
#   FRONTEND_KEEP [5], FRONTEND_MIN_FREE_MB [200], FRONTEND_STALE_HOURS [24]
# Test hooks, honoured ONLY when FRONTEND_TEST_MODE=1 (otherwise ignored, so a stray variable cannot redirect a
# production pull or switch a check off): FRONTEND_PULLER_API, FRONTEND_ASSET_URL_PREFIX, FRONTEND_CURL_PROTO (tests use
# =file), FRONTEND_NOW (fixed UTC time YYYYMMDDHHMM), FRONTEND_TEST_PATH, FRONTEND_ALLOW_NO_API_HOST=1,
# FRONTEND_HTTP_CHECK_CMD (a program that prints the body served
# for the path given as its argument, instead of the built-in curl), FRONTEND_HTTP_CHECK_CACERT, FRONTEND_CHECK_SLEEP [10],
# FRONTEND_ALERT_STATE_DIR (where `status` looks for the mail helper's counters).
#
# Notes. The API fetch has no -L on purpose: a renamed repository answers with a redirect, which ends in exit 15
# until someone fixes the URL (the stale-fetch alert reports it). Releases are read-only once built, so whatever
# deletes one (stale cleanup, retention) makes only its DIRECTORIES writable first: its files are shared with other
# releases by hard links, and a chmod of a doomed release must not reopen a release that is kept.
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
CHECK_CMD=""; CHECK_CACERT=""; CHECK_SLEEP=10; ALERT_COUNT_DIR=/var/lib/frontend-puller-alert
if [ "$TEST_MODE" = 1 ]; then
  API=${FRONTEND_PULLER_API:-$API}; PREFIX=${FRONTEND_ASSET_URL_PREFIX:-$PREFIX}; PROTO=${FRONTEND_CURL_PROTO:-$PROTO}
  NOW_OVERRIDE=${FRONTEND_NOW:-}
  [ -z "${FRONTEND_TEST_PATH:-}" ] || export PATH=$FRONTEND_TEST_PATH
  INSPECTOR_OVERRIDE=${FRONTEND_ARCHIVE_INSPECTOR:-}
  CHECK_CMD=${FRONTEND_HTTP_CHECK_CMD:-}; CHECK_CACERT=${FRONTEND_HTTP_CHECK_CACERT:-}; CHECK_SLEEP=${FRONTEND_CHECK_SLEEP:-10}; ALERT_COUNT_DIR=${FRONTEND_ALERT_STATE_DIR:-$ALERT_COUNT_DIR}
fi
REL=${FRONTEND_RELEASES_DIR:-/opt/shoonya/frontend-releases}
STATE=${FRONTEND_STATE_DIR:-/opt/shoonya/frontend-state}
ALLOWED=${FRONTEND_ALLOWED_SIGNERS:-/etc/shoonya/frontend-release.allowed_signers}
API_HOST=${FRONTEND_API_HOST:-}
MAX_FAILURES=${FRONTEND_MAX_FAILURES:-6}
KEEP=${FRONTEND_KEEP:-5}
MIN_FREE_MB=${FRONTEND_MIN_FREE_MB:-200}
STALE_HOURS=${FRONTEND_STALE_HOURS:-24}
APP_HOST=${FRONTEND_APP_HOST:-}
POSTCHECK=${FRONTEND_POSTCHECK:-on}
ALLOW_PREPULLER=${FRONTEND_ALLOW_PREPULLER_ROLLBACK:-0}

CACERT_ARGS=()   # test mode only: trust a throwaway certificate
TAG_RE='^frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}$'
ARCHIVE_CAP=209715200   # 200 MB
SMALL_CAP=65536         # 64 KB: SHA256SUMS and its signature

DRY=0
LIVE=""      # the tag `current` points at when the pull starts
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
if [ $# -gt 0 ]; then shift; fi
TARGET=""; HAVE_TARGET=0
case "$cmd" in
  pull)
    for a in "$@"; do
      case "$a" in
        --dry-run) DRY=1 ;;
        *) usage; exit 2 ;;
      esac
    done ;;
  status|list|prune|crash-alert|adopt) [ $# -eq 0 ] || { usage; exit 2; } ;;
  rollback) [ $# -le 1 ] || { usage; exit 2; }; if [ $# -eq 1 ]; then TARGET=$1; HAVE_TARGET=1; fi ;;
  unskip) [ $# -eq 1 ] || { usage; exit 2; }; TARGET=$1; HAVE_TARGET=1 ;;
  *) usage; exit 2 ;;
esac
if [ "$HAVE_TARGET" = 1 ] && ! [[ $TARGET =~ $TAG_RE ]]; then echo "frontend-puller: '$TARGET' is not a release tag" >&2; exit 2; fi   # mut:target-tag
[[ $MIN_FREE_MB =~ ^[0-9]{1,9}$ ]] || { echo "frontend-puller: FRONTEND_MIN_FREE_MB must be a number" >&2; exit 2; }   # mut:numbers-valid
[[ $STALE_HOURS =~ ^[0-9]{1,6}$ ]] || { echo "frontend-puller: FRONTEND_STALE_HOURS must be a number" >&2; exit 2; }   # mut:numbers-valid-stale
[[ $KEEP =~ ^[1-9][0-9]{0,3}$ ]] || { echo "frontend-puller: FRONTEND_KEEP must be a number from 1 to 9999" >&2; exit 2; }   # mut:keep-valid
[[ $MAX_FAILURES =~ ^[0-9]+$ ]] || { echo "frontend-puller: FRONTEND_MAX_FAILURES must be a number" >&2; exit 2; }
[[ $POSTCHECK =~ ^(on|off)$ ]] || { echo "frontend-puller: FRONTEND_POSTCHECK must be on or off" >&2; exit 2; }
[[ $ALLOW_PREPULLER =~ ^[01]$ ]] || { echo "frontend-puller: FRONTEND_ALLOW_PREPULLER_ROLLBACK must be 0 or 1" >&2; exit 2; }
[[ $APP_HOST =~ ^([A-Za-z0-9][A-Za-z0-9.-]{0,252})?$ ]] || { echo "frontend-puller: FRONTEND_APP_HOST is not a host name" >&2; exit 2; }   # mut:app-host-valid
if [ -n "$CHECK_CACERT" ]; then CACERT_ARGS=(--cacert "$CHECK_CACERT"); fi
[[ $CHECK_SLEEP =~ ^[0-9]{1,3}$ ]] || { echo "frontend-puller: FRONTEND_CHECK_SLEEP must be a number" >&2; exit 2; }
[[ $API_HOST =~ ^[A-Za-z0-9.-]*$ ]] || { echo "frontend-puller: FRONTEND_API_HOST is not a host name" >&2; exit 2; }
if [ "$DRY" = 0 ] && { [ "$cmd" = pull ] || [ "$cmd" = rollback ] || [ "$cmd" = adopt ]; } && [ -z "$API_HOST" ] && ! { [ "$TEST_MODE" = 1 ] && [ "${FRONTEND_ALLOW_NO_API_HOST:-}" = 1 ]; }; then   # mut:host-required
  echo "frontend-puller: FRONTEND_API_HOST is not set; a pull, a rollback or an adopt needs it for the bundle's API-origin check" >&2; exit 1
fi

if [ "$DRY" = 0 ] && [ "$cmd" = pull ] && [ "$POSTCHECK" = on ] && [ -z "$APP_HOST" ]; then   # mut:app-host-required
  echo "frontend-puller: FRONTEND_APP_HOST is not set; a pull needs it for the post-swap check (or FRONTEND_POSTCHECK=off, knowingly)" >&2; exit 1
fi

# ---- helpers ----------------------------------------------------------------------------------------------

post_swap_enabled() { [ -n "$APP_HOST" ] && [ "$POSTCHECK" = on ]; }

now() { printf '%s' "${NOW_OVERRIDE:-$(date -u +%Y%m%d%H%M)}"; }
now_epoch() { local n; n=$(now); date -u -d "${n:0:8} ${n:8:2}:${n:10:2}" +%s; }

# alert <reason> <tag or -> <detail>: queue one outbox file (a root helper turns it into a mail).
# Rate limits: once per tag and reason (once per day when there is no tag), and at most ALERT_CAP files per reason per
# day however many tags a signer publishes. A manual rollback is an operator's action and has no per-tag limit.
ALERT_CAP=5
alert() {
  local reason=$1 tag=$2 detail=$3 marker="" counter sent=0 epoch n=0 name tmp
  if [ "$DRY" = 1 ]; then log "dry-run: would alert $reason"; return 0; fi
  if [ "$reason" != manual-rollback ]; then
    if [ "$tag" = - ]; then marker="$STATE/alerted-$reason-$(now | cut -c1-8)"; else marker="$STATE/alerted-$tag-$reason"; fi
    [ ! -e "$marker" ] || return 0   # mut:alert-dedup
  fi
  counter="$STATE/alert-count-$reason-$(now | cut -c1-8)"
  if [ -f "$counter" ]; then sent=$(head -c 6 "$counter"); fi
  [[ $sent =~ ^[0-9]+$ ]] || sent=0
  if [ "$sent" -ge "$ALERT_CAP" ]; then   # mut:alert-cap
    log "alert suppressed ($reason): $ALERT_CAP already queued today"
    if [ -n "$marker" ]; then : > "$marker"; fi
    return 0
  fi
  epoch=$(now_epoch) || return 1
  tmp="$STATE/outbox/.tmp.$$"
  { printf '%s\n' "$tag"; printf '%s\n' "$detail" | tr -c '[:print:]\n\t' '?'; } | head -c 4096 > "$tmp"
  while :; do   # the file name has second resolution: claim the first free second with a hard link (it never replaces a file)
    name="$STATE/outbox/$(date -u -d "@$((epoch + n))" +%Y%m%dT%H%M%SZ)-$reason.msg"
    if ln -- "$tmp" "$name" 2>/dev/null; then break; fi   # mut:alert-claim
    n=$((n + 1))
    [ "$n" -lt 200 ] || { rm -f "$tmp"; return 1; }
  done
  rm -f "$tmp"
  printf '%s\n' "$((sent + 1))" > "$counter"
  if [ -n "$marker" ]; then : > "$marker"; fi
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

# remove_tree <path>: releases are read-only once built. Deleting a file needs write access to its DIRECTORY only, so
# only directories are made writable: files are never chmod-ed, because releases share files (hard links from the
# carry-forward) and a chmod of a doomed release would reopen the same files in a release that is kept.
remove_tree() {
  if [ -d "$1" ] && [ ! -L "$1" ]; then find "$1" -type d -exec chmod u+rwx {} \; 2>/dev/null || true; fi   # mut:remove-dirs-only
  rm -rf -- "$1"
}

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
INSPECTOR_SHA256=bfa94e9f3766535ac35b8341bdd3321c45cdacbe0cb4c0f328183aa6fb21f781   # frontend commit 76b33d4b (PR 35, final)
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
carried = set()   # files carried forward from the previous release (a record written at deploy time); a fresh build has none
if len(sys.argv) > 3:
    try: carried = set(open(sys.argv[3]).read().split('\n'))
    except OSError: pass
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
unlisted = [f for f in allfiles if f.startswith('static/') and f not in listed and f not in carried and not f.endswith('.LICENSE.txt')]  # mut:smoke-carried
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

PY_CARRY=$(cat <<'PY'
import json, os, re, sys
manifest, root = sys.argv[1], sys.argv[2]
RX = re.compile(r'/static/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*')   # no empty component, no space, no newline (fullmatch)
try:
    values = list(json.load(open(manifest, 'rb'))['files'].values())
except Exception:
    sys.exit(0)
out = set()
for v in values:
    if not (isinstance(v, str) and RX.fullmatch(v)): continue
    parts = v.split('/')[1:]
    if any(c in ('.', '..') for c in parts): continue
    cur, ok = root, True
    for c in parts[:-1]:   # no symlink on the way, every step a real directory
        cur = os.path.join(cur, c)
        if os.path.islink(cur) or not os.path.isdir(cur): ok = False; break  # mut:carry-chain
    path = os.path.join(root, *parts)
    if ok and not os.path.islink(path) and os.path.isfile(path): out.add('/'.join(parts))  # mut:carry-regular
for rel in sorted(out): print(rel)
PY
)

# ---- shared pieces of the commands ------------------------------------------------------------------------

ZERO_TAG=frontend-00000000-0000-0000000   # the pre-puller build the server install migrates in: made by no pull, so no digest
ALERT_REASONS="verify-failed smoke-failed rolled-back-after-check disk-low older-tag fetch-stale crashed manual-rollback"

setup_tools() { local t; for t in "$@"; do command -v "$t" >/dev/null 2>&1 || die 1 "required tool is missing: $t"; done; }   # mut:setup-tools
setup_state() {
  mkdir -p "$STATE/outbox" 2>/dev/null || die 1 "cannot create the state directory"
  if [ ! -w "$STATE" ] || [ ! -w "$STATE/outbox" ]; then die 1 "the state directory is not writable"; fi
}
setup_dirs() {
  mkdir -p "$STATE/outbox" "$REL/releases" 2>/dev/null || die 1 "cannot create the state and releases directories"
  if [ ! -w "$STATE" ] || [ ! -w "$STATE/outbox" ] || [ ! -w "$REL" ] || [ ! -w "$REL/releases" ]; then die 1 "the state or releases directory is not writable"; fi   # mut:writable
}
take_lock() {
  exec 9>"$STATE/puller.lock"
  flock -n 9 || die 13 "another run holds the lock"   # mut:lock
}

# swap_to <tag>: point `current` at releases/<tag> with one rename(2) (a relative link made beside it first)
swap_to() {
  NEWLINK="$REL/current.new.$$"
  ln -s "releases/$1" "$NEWLINK"
  mv -T "$NEWLINK" "$REL/current"   # mut:swap-atomic
  NEWLINK=""
}

# current_tag: the tag `current` points at, or nothing when it is missing or not a link to releases/<tag>
current_tag() {
  local l; l=$(readlink "$REL/current" 2>/dev/null || true)
  if [[ $l =~ ^releases/(frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7})$ ]]; then printf '%s' "${BASH_REMATCH[1]}"; fi
}

# tree_digest <dir>: one SHA-256 over every directory and file under <dir>: names, modes and the contents of the files
tree_digest() {
  ( cd "$1" && { find . -type d -printf 'd %m %p\n'; find . -type f -printf 'f %m %p\n'; find . -type f -print0 | sort -z | xargs -0 -r sha256sum; } | sort | sha256sum | cut -d' ' -f1 )   # mut:digest-modes
}

# verify_release <tag>: is releases/<tag> a release this puller deployed, still as it was deployed? Sets WHY on failure.
# The signature cannot be checked again (only the extracted tree is kept), so the proof is the digest recorded after
# the signature, checksum, inspector and smoke checks had passed, plus the smoke checks themselves.
verify_release() {
  local tag=$1 dir="$REL/releases/$1" want got odd
  WHY=""
  [[ $tag =~ $TAG_RE ]] || { WHY="not a release tag"; return 1; }
  if [ -L "$dir" ] || [ ! -d "$dir" ]; then WHY="releases/$tag is not a directory"; return 1; fi   # mut:rb-dir
  if [ -n "$(find "$dir" ! -uid "$(id -u)" -print -quit)" ]; then WHY="an entry of releases/$tag belongs to another user"; return 1; fi   # mut:rb-owner
  grep -qxF -- "$tag" "$STATE/history" 2>/dev/null || { WHY="not a release this puller deployed (it is not in the history)"; return 1; }   # mut:rb-history
  odd=$(find "$dir" -mindepth 1 \( -type l -o ! \( -type f -o -type d \) \) -print -quit)
  [ -z "$odd" ] || { WHY="an entry is not a plain file or directory"; return 1; }   # mut:rb-links
  # (the pre-puller build is accepted without a digest only with the explicit flag, or once the install records its digest)
  if [ -f "$STATE/digest-$tag" ]; then
    want=$(head -c 64 "$STATE/digest-$tag"); got=$(tree_digest "$dir")
    [ "$want" = "$got" ] || { WHY="its files have changed since it was deployed"; return 1; }   # mut:rb-digest
  elif [ "$tag" != "$ZERO_TAG" ] || [ "$ALLOW_PREPULLER" != 1 ]; then   # mut:prepuller-flag
    WHY="there is no recorded digest for it"; return 1   # mut:rb-digest-required
  fi
  got=$(python3 -I -c "$PY_SMOKE" "$dir" "$API_HOST" "$STATE/carried-$tag" 2>&1 >/dev/null) || { WHY="smoke check failed: $(printf '%s' "$got" | head -c 200)"; return 1; }   # mut:rb-smoke
}

# carry_forward <live tag>: hard-link the files the LIVE release's manifest lists under /static/ into the new build
# (never over a file of the new build), so tabs that are still open on the old build find their lazy chunks. Only the
# live release's own manifest counts, so a chunk survives one release, not forever. Best effort: it never blocks a deploy.
carry_forward() {
  local live=$1 list rel n=0
  : > "$STATE/carried-$TAG"
  list=$(python3 -I -c "$PY_CARRY" "$REL/releases/$live/asset-manifest.json" "$REL/releases/$live" 2>/dev/null) || list=""
  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    if [ -e "$INC/$rel" ] || [ -L "$INC/$rel" ]; then continue; fi   # mut:carry-no-overwrite
    ( umask 022; mkdir -p -- "$INC/$(dirname -- "$rel")" ) 2>/dev/null || continue
    if cp -a -l --update=none -- "$REL/releases/$live/$rel" "$INC/$rel" 2>/dev/null; then
      printf '%s\n' "$rel" >> "$STATE/carried-$TAG"; n=$((n + 1))
    fi
  done <<<"$list"
  log "carried forward $n files from $live"
}

# previous_tag <current tag>: the latest earlier release that is still on disk and not refused (what rollback picks)
previous_tag() {
  local cand
  while IFS= read -r cand; do   # newest entry of the history first
    [[ $cand =~ $TAG_RE ]] || continue
    [ "$cand" != "$1" ] || continue
    [ ! -e "$STATE/skip-$cand" ] || continue   # mut:prev-skip
    { [ -d "$REL/releases/$cand" ] && [ ! -L "$REL/releases/$cand" ]; } || continue
    printf '%s' "$cand"; return 0
  done < <(tac "$STATE/history" 2>/dev/null || true)
  return 1
}

# retain: keep the live release, the previous one, every keep-<tag>, and the newest $KEEP releases that were not
# refused; delete every other directory releases/<tag>. Only names of the exact tag form that are real directories
# (never a symlink) are ever touched. Also bounds the history file.
retain() {
  local cur prev f t i protected all=() newest=0
  cur=$(current_tag)
  if [ -z "$cur" ]; then log "retention skipped: there is no live release"; return 1; fi   # mut:retain-needs-current
  protected=" $cur "   # mut:retain-current
  prev=$(previous_tag "$cur" || true)
  [ -z "$prev" ] || protected="$protected$prev "   # mut:retain-previous
  for f in "$STATE"/keep-*; do
    t=${f##*/keep-}
    if [ -e "$f" ] && [[ $t =~ $TAG_RE ]]; then protected="$protected$t "; fi   # mut:retain-keep
  done
  for f in "$REL"/releases/*; do
    t=${f##*/}
    if [[ $t =~ $TAG_RE ]] && [ -d "$f" ] && [ ! -L "$f" ]; then all+=("$t"); fi   # mut:retain-names
  done
  for ((i = ${#all[@]} - 1; i >= 0; i--)); do   # newest first (the tag sorts by date)
    t=${all[$i]}
    [ ! -e "$STATE/skip-$t" ] || continue
    newest=$((newest + 1))
    [ "$newest" -gt "$KEEP" ] || protected="$protected$t "   # mut:retain-newest
  done
  for t in "${all[@]}"; do
    case "$protected" in *" $t "*) continue ;; esac
    remove_tree "$REL/releases/$t"
    rm -f -- "$STATE/digest-$t" "$STATE/carried-$t"
    log "removed $t"
  done
  find "$STATE" -maxdepth 1 -type f \( -name 'alert-count-*' -o -name 'alerted-*-????????' \) -mtime +30 -delete 2>/dev/null || true   # mut:bookkeeping-prune
  if [ -f "$STATE/history" ] && [ "$(wc -l < "$STATE/history" | tr -d ' ')" -gt 200 ]; then
    tail -n 200 "$STATE/history" > "$STATE/history.new.$$" && mv -T "$STATE/history.new.$$" "$STATE/history"   # mut:history-trim
  fi
}

cmd_prune() { retain || die 2 "nothing was pruned"; }

# http_get <path> <file>: GET https://$APP_HOST<path> from the web server on THIS machine and save the body.
# The connection goes to the loopback address whatever the host name resolves to (--resolve), takes no proxy, no curl
# config and no redirect, accepts only https, and a file-size limit stops a body that never ends.
http_get() {
  local code
  if [ -n "$CHECK_CMD" ]; then "$CHECK_CMD" "$1" > "$2" 2>/dev/null; return; fi
  code=$( ( ulimit -f 102400; curl -q -sS --noproxy '*' --proto =https --max-redirs 0 --max-time 15 --max-filesize 52428800 \
      --resolve "$APP_HOST:443:127.0.0.1" "${CACERT_ARGS[@]}" -H 'Cache-Control: no-cache' \
      -o "$2" -w '%{http_code}' -- "https://$APP_HOST$1" ) 2>/dev/null ) || return 1
  [ "$code" = 200 ]
}

# undo_deploy <tag> <previous tag or empty>: the post-swap check failed. The marker first, then the old build back with
# one rename (or no link at all on a first install), an alert, exit 12.
undo_deploy() {
  local tag=$1 prev=$2
  : > "$STATE/skip-$tag"
  rm -f "$STATE/postcheck-pending-$tag"
  if [ -n "$prev" ] && [ -d "$REL/releases/$prev" ]; then swap_to "$prev"; printf '%s\n' "$prev" >> "$STATE/history"; else rm -f "$REL/current"; fi
  alert rolled-back-after-check "$tag" "the web server did not serve $tag after the switch; went back to ${prev:-no release}" || true
  die 12 "post-swap check failed for $tag; went back to ${prev:-no release}"
}

# resolve_pending: a previous run was killed between the switch and the verdict of its post-swap check. Run the check now
# (or go back to the release that was live before) instead of calling the live release "up to date".
resolve_pending() {
  local f t prev cur
  cur=$(current_tag)
  for f in "$STATE"/postcheck-pending-*; do
    [ -e "$f" ] || continue
    t=${f##*/postcheck-pending-}
    if ! [[ $t =~ $TAG_RE ]]; then rm -f -- "$f"; continue; fi
    prev=$(head -c 40 "$f" 2>/dev/null || true); prev=${prev%%$'\n'*}; [[ $prev =~ $TAG_RE ]] || prev=""
    if [ "$t" != "$cur" ]; then log "dropping the pending check of $t: it is not the live release"; rm -f -- "$f"; continue; fi
    if ! post_swap_enabled; then log "dropping the pending check of $t: the check is switched off"; rm -f -- "$f"; continue; fi
    if post_swap_check "$t"; then
      rm -f -- "$f"; log "post-swap check passed for $t (it was still pending: an earlier run was cut short)"
    else
      undo_deploy "$t" "$prev"
    fi
  done
}

# served_is <path> <file>: does the web server answer <path> with exactly the bytes of <file>?
served_is() {
  http_get "$1" "$DL/served" && [ "$(sha256sum < "$DL/served")" = "$(sha256sum < "$2")" ]   # mut:postswap-compare
}

# post_swap_check <tag>: does the web server now serve this release's index.html and main bundle, byte for byte?
# Three tries a few seconds apart, because the web server may be restarting for a moment.
post_swap_check() {
  local dir="$REL/releases/$1" main attempt
  main=$(grep -aoE '/static/js/main\.[A-Za-z0-9._-]+\.js' "$dir/index.html" | head -n 1)
  [ -n "$main" ] || return 1
  for attempt in 1 2 3; do
    if served_is / "$dir/index.html" && served_is "$main" "$dir$main"; then return 0; fi   # mut:postswap-main
    [ "$attempt" = 3 ] || sleep "$CHECK_SLEEP"
  done
  return 1
}

# fetch_failed: the latest release could not be fetched. Quiet (exit 15) until the last successful fetch is older than
# STALE_HOURS; from then on one alert a day. (A renamed repository, a revoked network route or GitHub being down all end here.)
fetch_failed() {
  local err now_e mt
  err=$(head -c 200 "$DL/curl.err" 2>/dev/null || true)
  now_e=$(now_epoch) || now_e=""
  mt=$(stat -c %Y "$STATE/last-success" 2>/dev/null) || mt=""
  if [[ $now_e =~ ^[0-9]+$ ]] && [[ $mt =~ ^[0-9]+$ ]] && [ $((now_e - mt)) -gt $((STALE_HOURS * 3600)) ]; then   # mut:stale-alert
    alert fetch-stale - "the latest release has not been fetched for more than $STALE_HOURS hours; last error: $err" || true
  fi
  die 15 "could not fetch the latest release: $err"
}

cmd_crash_alert() {
  alert crashed - "the frontend puller exited unexpectedly or was killed; see the journal of frontend-puller.service" || true
  log "crash alert queued"
}

cmd_status() {
  local cur f t unsent=0 pend day line any=0 a b c d v other=0 skips="" nrel=0 hist=0
  cur=$(current_tag)
  if [ -z "$cur" ]; then if [ -e "$REL/current" ] || [ -L "$REL/current" ]; then cur="(not a release link)"; else cur=none; fi; fi
  printf 'current: %s\n' "$cur"
  for f in last-success last-run-start; do
    if [ -e "$STATE/$f" ]; then t=$(date -u -d "@$(stat -c %Y "$STATE/$f")" +%Y-%m-%dT%H:%MZ); else t=never; fi
    printf '%s: %s\n' "$f" "$t"
  done
  for f in "$STATE"/skip-*; do
    { [ -e "$f" ] || [ -L "$f" ]; } || continue
    t=${f##*/skip-}
    if [[ $t =~ $TAG_RE ]]; then skips="$skips $t"; else other=$((other + 1)); fi
  done
  printf 'skips:%s\n' "${skips:- none}"
  printf 'ignored markers: %s\n' "$other"
  for f in "$STATE"/outbox/*.msg; do { [ -e "$f" ] || [ -L "$f" ]; } && unsent=$((unsent + 1)); done
  printf 'unsent alerts: %s\n' "$unsent"
  [ -f "$STATE/history" ] && hist=$(wc -l < "$STATE/history" | tr -d ' ')
  printf 'history entries: %s\n' "$hist"
  for f in "$REL"/releases/*; do [ -d "$f" ] && [ ! -L "$f" ] && nrel=$((nrel + 1)); done
  printf 'releases on disk: %s\n' "$nrel"
  if [ -n "$API_HOST" ]; then printf 'api host check: on\n'; else printf 'api host check: off\n'; fi
  if post_swap_enabled; then printf 'post-swap check: on\n'; else printf 'post-swap check: OFF\n'; fi
  pend=""
  for f in "$STATE"/postcheck-pending-*; do
    t=${f##*/postcheck-pending-}
    if [ -e "$f" ] && [[ $t =~ $TAG_RE ]]; then pend="$pend $t"; fi
  done
  printf 'post-swap check pending:%s\n' "${pend:- none}"
  day=$(date -u +%Y%m%d); line=""
  for f in total suppressed lock-busy failed; do
    v=$(head -c 6 "$ALERT_COUNT_DIR/$f-$day" 2>/dev/null || true); [[ $v =~ ^[0-9]+$ ]] || v=""
    if [ -n "$v" ]; then any=1; else v=0; fi
    line="$line$v "
  done
  if [ "${any:-0}" = 1 ]; then read -r a b c d <<<"$line"; printf 'mail helper today: sent %s, suppressed %s, lock busy %s, failed attempts %s\n' "$a" "$b" "$c" "$d"
  else printf 'mail helper today: no counters\n'; fi
}

cmd_list() {
  local cur t flags mark
  cur=$(current_tag)
  [ -f "$STATE/history" ] || { printf '(no history)\n'; return 0; }
  while IFS= read -r t; do
    [[ $t =~ $TAG_RE ]] || continue
    mark=" "; [ "$t" != "$cur" ] || mark="*"
    flags=""
    { [ -e "$STATE/skip-$t" ] && flags="$flags [skipped]"; } || true
    { [ -e "$STATE/keep-$t" ] && flags="$flags [kept]"; } || true
    { { [ -d "$REL/releases/$t" ] && [ ! -L "$REL/releases/$t" ]; } || flags="$flags [missing]"; } || true
    printf '%s %s%s\n' "$mark" "$t" "$flags"
  done < <(tail -n 50 "$STATE/history")
}

cmd_unskip() {
  local r
  { [ -e "$STATE/skip-$TARGET" ] || [ -L "$STATE/skip-$TARGET" ]; } || die 2 "no skip marker for $TARGET"
  rm -f -- "$STATE/skip-$TARGET" "$STATE/failures-$TARGET" "$STATE/checksum-failures-$TARGET"   # mut:unskip-counters
  for r in $ALERT_REASONS; do rm -f -- "$STATE/alerted-$TARGET-$r"; done
  log "unskipped $TARGET; the next run will try it again"
}

cmd_rollback() {
  local curtag target
  curtag=$(current_tag)
  [ -n "$curtag" ] || die 2 "there is no live release to roll back from"
  if [ -n "$TARGET" ]; then
    target=$TARGET
  else
    target=$(previous_tag "$curtag") || die 2 "no earlier release to roll back to"
  fi
  [ "$target" != "$curtag" ] || die 2 "$target is already the live release"
  [ ! -e "$STATE/skip-$target" ] || die 2 "$target is skipped (refused or rolled back from earlier); use unskip first"   # mut:rb-skipped
  verify_release "$target" || die 2 "refusing to roll back to $target: $WHY"
  : > "$STATE/skip-$curtag"   # the marker first: a crash after the swap must not let the next pull redeploy the release just left
  swap_to "$target"
  printf '%s\n' "$target" >> "$STATE/history"
  alert manual-rollback "$curtag" "rolled back by hand from $curtag to $target" || true
  log "rolled back to $target (skipping $curtag)"
}

# adopt: the build the server served before there was a puller (copied to releases/$ZERO_TAG by the install script)
# becomes the first release. It is made read-only like every release BEFORE it is digested, because the next release
# hard-links its files (carry-forward) and is then made read-only itself: that must not change what was digested, or
# rollback would refuse this build. It is recorded first in the history, never pruned, and made live only when
# rollback would accept it. Refused once anything else has been live.
cmd_adopt() {
  local dir="$REL/releases/$ZERO_TAG" digest
  if [ -e "$REL/current" ] || [ -L "$REL/current" ]; then die 2 "there is already a live release: nothing to adopt"; fi   # mut:adopt-no-current
  if [ -f "$STATE/history" ] && grep -qvxF -- "$ZERO_TAG" "$STATE/history"; then die 2 "the history already holds pulled releases: not adopting"; fi   # mut:adopt-history
  if [ -L "$dir" ] || [ ! -d "$dir" ]; then die 2 "releases/$ZERO_TAG is not a directory"; fi   # mut:adopt-dir
  chmod -R a-w "$dir"   # mut:adopt-readonly
  digest=$(tree_digest "$dir") && [ -n "$digest" ] && printf '%s\n' "$digest" > "$STATE/digest-$ZERO_TAG" || die 1 "could not record the digest of the pre-puller build"
  printf '%s\n' "$ZERO_TAG" > "$STATE/history"
  : > "$STATE/keep-$ZERO_TAG"   # mut:adopt-keep
  verify_release "$ZERO_TAG" || die 2 "rollback would refuse the pre-puller build: $WHY"   # mut:adopt-verify
  swap_to "$ZERO_TAG"
  log "adopted the pre-puller build as $ZERO_TAG"
}

case "$cmd" in
  status) cmd_status; exit 0 ;;
  list) cmd_list; exit 0 ;;
  unskip) setup_tools flock; setup_state; take_lock; trap cleanup EXIT; cmd_unskip; exit 0 ;;
  rollback)
    setup_tools python3 flock sha256sum find du head tac xargs sort
    setup_dirs; take_lock; trap cleanup EXIT
    cmd_rollback; exit 0 ;;
  prune)
    setup_tools find sort tac flock head wc tail
    setup_dirs; take_lock; trap cleanup EXIT
    cmd_prune; exit 0 ;;
  crash-alert) setup_state; cmd_crash_alert; exit 0 ;;
  adopt)
    setup_tools python3 flock sha256sum find head grep xargs sort
    setup_dirs; take_lock; trap cleanup EXIT
    cmd_adopt; exit 0 ;;
esac

# ---- the pull ---------------------------------------------------------------------------------------------

INSPECTOR=${INSPECTOR_OVERRIDE:-$(dirname "$(readlink -f "$0")")/frontend-archive.py}
# setup problems are exit 1 and never a verdict on a release: no skip marker, no alert
setup_tools ssh-keygen python3 curl tar sha256sum flock find du head xargs sort df tail tr cut
grep -Eqs '^frontend-release namespaces="shoonya-frontend-release" ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$' "$ALLOWED" || die 1 "the allowed-signers file is missing, unreadable or has no usable key line"   # mut:setup-signers
[ "$(sha256sum "$INSPECTOR" 2>/dev/null | cut -d' ' -f1)" = "$INSPECTOR_SHA256" ] || die 1 "the archive inspector is missing or is not the pinned version"   # mut:inspector-pin
setup_dirs
take_lock
: > "$STATE/last-run-start"
[ -e "$STATE/last-success" ] || : > "$STATE/last-success"   # the stale-fetch clock starts at the first run

trap cleanup EXIT   # mut:cleanup-trap
rm -f "$REL"/current.new.*; for d in "$REL"/releases/.incoming-* "$STATE"/incoming.*; do [ ! -e "$d" ] || remove_tree "$d"; done   # mut:cleanup-stale
DL="$STATE/incoming.$$"
mkdir "$DL"
find "$STATE/outbox" -maxdepth 1 -name '.tmp.*' -mmin +10 -delete 2>/dev/null || true   # mut:tmp-clean
if [ "$DRY" = 0 ]; then resolve_pending; fi   # mut:pending-resolve

# 1. the latest release
curl -q -fsS --proto "$PROTO" --proto-redir "$PROTO" --max-redirs 5 --max-time 30 --max-filesize 1048576 \
  -H 'Accept: application/vnd.github+json' -o "$DL/latest.json" -- "$API" 2>"$DL/curl.err" \
  || fetch_failed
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
  LIVE=$cur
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

# 2. enough disk? three times the archive (download, unpacked copy, margin) plus the configured free space, on both directories
need_kb=$(( (SIZE[$ARCHIVE] * 3 + 1023) / 1024 + MIN_FREE_MB * 1024 ))
for d in "$REL" "$STATE"; do
  free_kb=$(df -Pk -- "$d" 2>/dev/null | tail -n 1 | tr -s ' ' | cut -d' ' -f4)
  if ! [[ $free_kb =~ ^[0-9]+$ ]] || [ "$free_kb" -lt "$need_kb" ]; then   # mut:disk-check
    alert disk-low - "not enough free disk space to take $TAG (needs about $((need_kb / 1024)) MB)" || true
    die 16 "not enough free disk space for $TAG (needs about $((need_kb / 1024)) MB)"
  fi
done

# 2b. download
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
if [ -n "$LIVE" ]; then carry_forward "$LIVE"; else : > "$STATE/carried-$TAG"; fi   # mut:carry-call
chmod -R a-w "$INC"   # mut:readonly
digest=$(tree_digest "$INC") && [ -n "$digest" ] && printf '%s\n' "$digest" > "$STATE/digest-$TAG" || die 1 "could not record the digest of the release"   # mut:digest-record

# 6. put it in place: the directory first, then one rename of the symlink
if [ -e "$REL/releases/$TAG" ] || [ -L "$REL/releases/$TAG" ]; then remove_tree "${REL:?}/releases/$TAG"; fi
mv -T "$INC" "$REL/releases/$TAG"
INC=""
# a marker before the switch: a puller killed between the switch and the check is caught by the next run
if post_swap_enabled; then printf '%s\n' "${LIVE:--}" > "$STATE/postcheck-pending-$TAG"; fi   # mut:pending-write
swap_to "$TAG"
printf '%s\n' "$TAG" >> "$STATE/history"
rm -f "$STATE/failures-$TAG" "$STATE/checksum-failures-$TAG"
if post_swap_enabled; then
  if post_swap_check "$TAG"; then
    rm -f "$STATE/postcheck-pending-$TAG"
    log "post-swap check passed for $TAG"
  else
    undo_deploy "$TAG" "$LIVE"
  fi
else
  log "post-swap check skipped (no app host is configured, or the check is switched off)"
fi
log "deployed $TAG"
retain || true   # mut:retain-call
