#!/usr/bin/env bash
# Turn the frontend puller's outbox files into alert mails, through the backend's existing mail path.
#
#   frontend-puller-alert.sh [--outbox <dir>] [--user <name>] [--send <program>]
#
# Runs as ROOT, by systemd after each puller run (ExecStartPost=+, installed by 3.0-8b). Root is needed only to reach
# the mail path (backup-alert.sh needs docker and a mode-600 credentials file). The OUTBOX, however, belongs to the
# unprivileged puller user, so everything in it is DATA from a less trusted party: a compromised puller can write any
# file it likes there. The rules that keep that harmless:
#   * Root never opens, lists, follows, reads, renames or deletes anything in the outbox. Every such step runs as the
#     puller's user (setpriv: reuid, regid, no supplementary groups, no new privileges, empty environment), through
#     one small Python program defined in this file, so a planted symlink cannot make root read a protected file.
#   * Entries are opened relative to the directory (no path races) with O_NOFOLLOW, must be plain files (a FIFO or
#     directory is skipped, never waited on) and are read up to 4 KB only. The outbox directory itself must not be a
#     symlink.
#   * A file is taken only when its NAME is exactly <YYYYMMDDTHHMMSSZ>-<reason>.msg with the reason from a fixed list.
#     The SUBJECT comes from that reason alone ("Shoonya frontend deploy FAILED: <reason>", or "Shoonya frontend rolled
#     back by hand"): no text of the file is ever used in a header, an argument or a command.
#   * The BODY is built here: our own header lines (reason from the name, the timestamp from the name, the release only
#     if the first line of the file is exactly a release tag or "-") followed by the rest of the file, quoted line by
#     line with "> ", wrapped at 200 characters, at most 80 lines, every byte but printable ASCII, newline and tab
#     replaced by "?" (NUL, CR, ESC, UTF-8 included). It reaches the mail program on stdin only.
#   * The mail program (default the backend's backup-alert.sh) is called with exactly one argument, the subject; it
#     sends the subject and body base64-wrapped, so neither can add a header or a recipient.
# At most 10 mails are attempted per run, oldest first; entries that are not plain readable files (links, FIFOs,
# directories, files the puller's user cannot read) are moved out of the outbox AT ONCE (to the sibling directory
# outbox-failed/, or deleted when that is not possible) and never use up that window.
# A sent file is deleted (as the user) only if it has not changed since it was read. A file whose mail
# failed stays for the next run; once it is more than 24 hours old it is moved to outbox-failed/. Limits kept in a
# ROOT-owned directory outside the outbox (the puller's own limits live in the distrusted party): per UTC day at most
# 20 mails and 5 per reason, and 60 failed mail attempts; excess files are deleted (as the user) and ONE summary mail
# "alerts suppressed" says how many. The lock is a root-only file (a lock on this script could be held by anyone who
# can read it); a busy lock is logged and counted. The helper exits 0 for mail and file problems (a mail problem must
# never mark the puller failed); exit 2 means bad arguments.
# A run looks at no more than 20000 directory entries (bounded time and memory); the listing order is the file system's
# and cannot be resumed. An outbox that fits is looked at in full and what is not an alert is left alone. When it holds
# more, an alert could stay behind the other entries for ever, so the entries looked at that do not have an alert's name
# are removed (as the user, by name, inside the outbox): a file or link is deleted, never followed; an empty directory
# is removed; a directory with content is moved to outbox-failed/, never walked. The puller's temporary files
# (.tmp.<pid>) changed less than 10 minutes ago are kept. So a later run usually reaches further. That is no guarantee
# against the puller's user: if outbox-failed/ cannot be used, directories with content stay, and temporary files kept
# fresh stay; 20000 of either can still hide an alert (that user owns the outbox and can delete an alert anyway).
set -uo pipefail
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
cd / || exit 0

OUTBOX=/opt/shoonya/frontend-state/outbox
PUSER=shoonya-frontend
SEND=/opt/shoonya/backend/deploy/linode/backup-alert.sh
MAX_PER_RUN=10   # mut:al-max
TOTAL_CAP=20     # mails per day
REASON_CAP=5     # mails per reason per day
FAIL_CAP=60      # failed mail attempts per day
LOCK=/run/frontend-puller-alert.lock
STATE_DIR=/var/lib/frontend-puller-alert
DAY=$(date -u +%Y%m%d)
# test hooks, honoured ONLY with FRONTEND_ALERT_TEST_MODE=1
if [ "${FRONTEND_ALERT_TEST_MODE:-}" = 1 ]; then
  LOCK=${FRONTEND_ALERT_LOCK:-$LOCK}; STATE_DIR=${FRONTEND_ALERT_STATE_DIR:-$STATE_DIR}; DAY=${FRONTEND_ALERT_DAY:-$DAY}
fi

usage() { sed -n '2,/^set -/p' "$0" | sed '$d; s/^# \{0,1\}//' >&2; exit 2; }
log() {
  local msg; msg=$(printf '%s' "$*" | tr -c '[:print:]' '?')
  printf 'frontend-puller-alert: %s\n' "$msg" >&2
  logger -t frontend-puller-alert -p user.err -- "$msg" >/dev/null 2>&1 || true
}

while [ $# -gt 0 ]; do
  case "$1" in
    --outbox) [ $# -ge 2 ] || usage; OUTBOX=$2; shift 2 ;;
    --user) [ $# -ge 2 ] || usage; PUSER=$2; shift 2 ;;
    --send) [ $# -ge 2 ] || usage; SEND=$2; shift 2 ;;
    *) usage ;;
  esac
done
[[ $PUSER =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || usage
[[ $OUTBOX == /* ]] && [[ $SEND == /* ]] || usage

if [ "$(id -u)" -ne 0 ]; then log "must run as root (it drops to the puller's user to read the outbox)"; exit 0; fi
[[ $DAY =~ ^[0-9]{8}$ ]] || { log "bad day"; exit 0; }
puid=$(id -u -- "$PUSER" 2>/dev/null) || { log "the user $PUSER does not exist"; exit 0; }
pgid=$(id -g -- "$PUSER" 2>/dev/null) || { log "the user $PUSER has no group"; exit 0; }
[ "$puid" != 0 ] && [ "$pgid" != 0 ] || { log "refusing to read the outbox as root"; exit 0; }   # mut:al-user-not-root
PYBIN=$(command -v python3) || { log "python3 is missing"; exit 0; }

# the counters live in a root-owned directory the puller's user can read but not write
umask 022
mkdir -p -- "$STATE_DIR" 2>/dev/null
if [ -L "$STATE_DIR" ] || [ ! -d "$STATE_DIR" ] || [ "$(stat -c %u "$STATE_DIR")" != 0 ] || [ $(( 8#$(stat -c %a "$STATE_DIR") & 8#022 )) != 0 ]; then   # mut:al-state-dir
  log "the counter directory is missing, a link, not owned by root or writable by others: not sending"; exit 0
fi
# the lock: a root-only file, never the script (anyone who can read the script could hold a lock on it)
if [ -L "$LOCK" ]; then log "the lock path is a link"; exit 0; fi
( umask 077; : >> "$LOCK" ) 2>/dev/null
exec 8<"$LOCK" || exit 0   # mut:al-lock-file
if ! flock -n 8; then   # mut:al-flock
  n=$(head -c 6 "$STATE_DIR/lock-busy-$DAY" 2>/dev/null); [[ $n =~ ^[0-9]+$ ]] || n=0
  printf '%s\n' "$((n + 1))" > "$STATE_DIR/lock-busy-$DAY"
  log "another run holds the lock (busy $((n + 1)) times today)"; exit 0
fi
find "$STATE_DIR" -maxdepth 1 -type f -mtime +30 -delete 2>/dev/null || true

# counter <name>: today's value; bump <name>: add one
counter() { local v; v=$(head -c 6 "$STATE_DIR/$1-$DAY" 2>/dev/null); [[ $v =~ ^[0-9]+$ ]] && printf '%s' "$v" || printf '0'; }
bump() { printf '%s\n' "$(( $(counter "$1") + 1 ))" > "$STATE_DIR/$1-$DAY"; }

PY=$(cat <<'PY'
import os, re, stat, sys, time

CMD, OUTBOX = sys.argv[1], sys.argv[2]
NAME = re.compile(r'([0-9]{8}T[0-9]{6}Z)-(verify-failed|smoke-failed|rolled-back-after-check|disk-low|older-tag|fetch-stale|crashed|manual-rollback)\.msg')
TAG = re.compile(r'frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}')
MAXREAD, WRAP, MAXLINES = 4096, 200, 80
WINDOW = 20000   # directory entries looked at per run
TMPNAME = re.compile(r'\.tmp\.[0-9]+')   # what the puller calls a file while it writes an alert
TMPFRESH = 600   # seconds
DIRFLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW   # mut:al-dir-nofollow
# printable ASCII, newline and tab survive; every other byte becomes '?'
TABLE = bytes(c if (0x20 <= c <= 0x7e or c in (0x09, 0x0a)) else 0x3f for c in range(256))   # mut:al-clean


def fingerprint(st):
    return '%d:%d:%d' % (st.st_ino, st.st_mtime_ns, st.st_size)


def clear(fd, name):
    # one entry without an alert's name, in an overfull outbox: returns 1 when it is gone from the outbox
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if TMPNAME.fullmatch(name) and abs(time.time() - st.st_mtime) < TMPFRESH:   # mut:al-tmp-fresh
            return 0
        if not stat.S_ISDIR(st.st_mode):
            os.unlink(name, dir_fd=fd)
        else:
            try:
                os.rmdir(name, dir_fd=fd)
            except OSError:   # it has content: moved out under a name of our own
                to_failed(fd, name, 'junk-%d-%d' % (time.time_ns(), st.st_ino))
    except OSError:
        return 0
    return 1


def do_list():
    # look at no more than WINDOW entries; valid names are classified without being opened: plain files first, the rest
    # to be moved out
    fd = os.open(OUTBOX, DIRFLAGS)
    regular, other, junk, scanned, over = [], [], [], 0, False
    with os.scandir(fd) as it:
        for e in it:
            if scanned >= WINDOW:
                over = True
                break
            scanned += 1
            if not NAME.fullmatch(e.name):   # mut:al-name
                junk.append(e.name)
                continue
            try:
                st = os.stat(e.name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            (regular if stat.S_ISREG(st.st_mode) else other).append(e.name)   # mut:al-classify
    # an alert may be listed behind a full window: make room, so that a later run reaches further
    cleared = 0
    if over:   # mut:al-clear-overfull
        for n in junk:
            cleared += clear(fd, n)
    for n in sorted(regular)[:200]:
        print('R ' + n)
    for n in sorted(other)[:200]:
        print('B ' + n)
    print('X %d %d %d' % (len(junk), WINDOW if over else 0, cleared))


def do_read():
    name = sys.argv[3]
    m = NAME.fullmatch(name)
    if not m:
        sys.exit(3)
    fd = os.open(OUTBOX, DIRFLAGS)
    try:
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)   # mut:al-file-nofollow
    except OSError:
        sys.exit(3)
    st = os.fstat(f)
    if not stat.S_ISREG(st.st_mode):   # mut:al-regular
        sys.exit(3)
    data = b''
    while len(data) <= MAXREAD:   # mut:al-cap
        chunk = os.read(f, MAXREAD + 1)
        if not chunk:
            break
        data += chunk
    truncated = len(data) > MAXREAD   # mut:al-truncate
    data = data[:MAXREAD]
    first, _, rest = data.partition(b'\n')
    first = first.decode('latin-1')
    if TAG.fullmatch(first):   # mut:al-tag
        release = first
    elif first == '-':
        release = 'none'
    else:
        release = '(not valid in the file)'
    lines = rest.translate(TABLE).decode('ascii').split('\n')
    while lines and lines[-1] == '':
        lines.pop()
    out = ['Shoonya frontend puller alert', 'Reason: ' + m.group(2), 'Release: ' + release, 'Queued: ' + m.group(1),
           'Details from the puller (quoted, untrusted):']
    shown = 0
    for line in lines:
        while True:
            seg, line = line[:WRAP], line[WRAP:]   # mut:al-wrap
            if shown >= MAXLINES:   # mut:al-maxlines
                truncated = True
                break
            out.append('> ' + seg)
            shown += 1
            if not line:
                break
    if not lines:
        out.append('(no details)')
    if truncated:
        out.append('(truncated at %d bytes)' % MAXREAD)
    print('FP ' + fingerprint(st))
    print('\n'.join(out))


def do_delete():
    name, fp = sys.argv[3], sys.argv[4]
    if not NAME.fullmatch(name):
        sys.exit(3)
    fd = os.open(OUTBOX, DIRFLAGS)
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if fingerprint(st) != fp:   # mut:al-fingerprint
        sys.exit(4)
    os.unlink(name, dir_fd=fd)


def make_movable(fd, name):
    # Moving a directory to another parent needs write permission on it. The mode is changed through a handle that does
    # not follow links, so what is changed is the entry that was checked: this helper runs outside the puller's sandbox
    # (ExecStartPost=+), and a link swapped in must not steer it to something the sandboxed puller could not change.
    h = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)   # mut:al-chmod-nofollow
    try:
        st = os.fstat(h)
        if stat.S_ISDIR(st.st_mode) and st.st_mode & 0o700 != 0o700:
            os.chmod('/proc/self/fd/%d' % h, stat.S_IMODE(st.st_mode) | 0o700)   # mut:al-dir-writable
    finally:
        os.close(h)


def to_failed(fd, name, dest=None):
    # every handle is closed again: an overfull outbox moves thousands of directories out in one run
    make_movable(fd, name)
    pfd = os.open(os.path.dirname(OUTBOX.rstrip('/')) or '/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.mkdir('outbox-failed', 0o700, dir_fd=pfd)
        except FileExistsError:
            pass
        ffd = os.open('outbox-failed', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)   # mut:al-failed-nofollow
        try:
            os.rename(name, dest or name, src_dir_fd=fd, dst_dir_fd=ffd)
        finally:
            os.close(ffd)   # mut:al-failed-close
    finally:
        os.close(pfd)


def do_park():
    # a file whose mail failed: moved out once it is more than a day old (age never negative: a future mtime is "now")
    name = sys.argv[3]
    if not NAME.fullmatch(name):
        sys.exit(3)
    fd = os.open(OUTBOX, DIRFLAGS)
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    now = time.time()
    if now - min(st.st_mtime, now) < 24 * 3600:   # mut:al-park-age
        print('kept')
        return
    to_failed(fd, name)
    print('parked')


def do_discard():
    # an entry that is not an alert file: out of the outbox at once, to outbox-failed/ or, failing that, deleted
    name = sys.argv[3]
    if not NAME.fullmatch(name):
        sys.exit(3)
    fd = os.open(OUTBOX, DIRFLAGS)
    try:
        to_failed(fd, name)
    except OSError:
        try:
            os.unlink(name, dir_fd=fd)
        except IsADirectoryError:
            os.rmdir(name, dir_fd=fd)
    print('discarded')


def do_drop():
    # an alert file over the daily limit: deleted
    name = sys.argv[3]
    if not NAME.fullmatch(name):
        sys.exit(3)
    os.unlink(name, dir_fd=os.open(OUTBOX, DIRFLAGS))   # mut:al-drop


try:
    {'list': do_list, 'read': do_read, 'delete': do_delete, 'park': do_park, 'discard': do_discard, 'drop': do_drop}[CMD]()
except SystemExit:
    raise
except Exception:
    sys.exit(3)
PY
)

# run_as <list|read|delete|park|discard|drop> <outbox> [args]: the only way this script touches the outbox
# (numeric ids: the user's group need not have the user's name; no capabilities are kept or inheritable)
run_as() { setpriv --reuid="$puid" --regid="$pgid" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs env -i PATH=/usr/bin:/bin LC_ALL=C "$PYBIN" -I -c "$PY" "$@"; }   # mut:al-drop-user

listing=$(run_as list "$OUTBOX" 2>/dev/null) || { log "cannot read the outbox directory"; exit 0; }

# send_mail <subject> <body>: one argument to the mail program, the body on stdin
send_mail() { printf '%s\n' "$2" | timeout 120 "$SEND" "$1"; }   # mut:al-send

attempts=0; suppressed_now=0; stop_sending=0
while IFS= read -r line; do
  case "$line" in
    "X "*)
      read -r _ ignored window cleared <<<"$line"
      [[ $ignored =~ ^[0-9]+$ ]] && [ "$ignored" -gt 0 ] && log "ignored $ignored entries in the outbox that are not alert files"
      [[ $window =~ ^[0-9]+$ ]] && [ "$window" -gt 0 ] && log "the outbox holds more than $window entries: removed $cleared that are not alert files; entries past the first $window were not looked at in this run"
      continue ;;
    "B "*)
      name=${line#B }
      [[ $name =~ ^[0-9]{8}T[0-9]{6}Z-[a-z-]+\.msg$ ]] || continue
      if run_as discard "$OUTBOX" "$name" >/dev/null 2>&1; then log "moved $name out of the outbox (it is not a plain file)"; else log "could not move $name out of the outbox"; fi   # mut:al-discard
      continue ;;
    "R "*) name=${line#R } ;;
    *) continue ;;
  esac
  [[ $name =~ ^[0-9]{8}T[0-9]{6}Z-(verify-failed|smoke-failed|rolled-back-after-check|disk-low|older-tag|fetch-stale|crashed|manual-rollback)\.msg$ ]] || continue   # mut:al-name-bash
  reason=${BASH_REMATCH[1]}
  case "$reason" in   # the subject comes from this list and from nowhere else
    manual-rollback) subject="Shoonya frontend rolled back by hand" ;;
    *) subject="Shoonya frontend deploy FAILED: $reason" ;;
  esac
  # the daily limits are kept here, in a directory the puller's user cannot write
  if [ "$(counter total)" -ge "$TOTAL_CAP" ] || [ "$(counter "reason-$reason")" -ge "$REASON_CAP" ]; then   # mut:al-daily-cap
    run_as drop "$OUTBOX" "$name" 2>/dev/null || log "could not delete $name"
    bump suppressed; suppressed_now=$((suppressed_now + 1))
    continue
  fi
  [ "$stop_sending" = 0 ] || continue
  [ "$attempts" -lt "$MAX_PER_RUN" ] || continue   # stays for the next run
  if [ "$(counter failed)" -ge "$FAIL_CAP" ]; then log "too many failed mail attempts today: not sending any more"; stop_sending=1; continue; fi   # mut:al-fail-cap
  if ! out=$(run_as read "$OUTBOX" "$name" 2>/dev/null); then
    log "cannot read $name (not a plain file, or not readable by the puller's user)"
    run_as discard "$OUTBOX" "$name" >/dev/null 2>&1 || true   # mut:al-discard-unreadable
    continue
  fi
  fp=${out%%$'\n'*}; body=${out#*$'\n'}
  [[ $fp =~ ^FP\ ([0-9]+:[0-9]+:[0-9]+)$ ]] || { log "unexpected reader output for $name"; continue; }
  fp=${BASH_REMATCH[1]}
  attempts=$((attempts + 1))
  if send_mail "$subject" "$body"; then
    bump total; bump "reason-$reason"
    run_as delete "$OUTBOX" "$name" "$fp" 2>/dev/null || log "$name was sent but could not be deleted (it changed, or is not deletable); it stays"
  else
    bump failed
    log "the mail for $name was not sent; it stays for the next run"
    res=$(run_as park "$OUTBOX" "$name" 2>/dev/null); [ "$res" != parked ] || log "moved $name to outbox-failed/ after more than a day of failed mail"
  fi
done <<<"$listing"

# one summary a day when files were deleted for the limits (it counts as a mail but is not itself limited)
n=$(counter suppressed)
if [ "$n" -gt 0 ] && [ "$(counter summary)" = 0 ]; then   # mut:al-summary
  if send_mail "Shoonya frontend alerts suppressed" "Shoonya frontend puller alert
Reason: alerts-suppressed
$n alert files were discarded today: the daily limit of $TOTAL_CAP mails ($REASON_CAP per reason) was reached.
The puller's outbox may be flooded: look at the puller and its journal."; then
    bump total; bump summary
  else
    bump failed
  fi
fi
exit 0
