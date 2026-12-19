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
# At most 10 files are sent per run, oldest first. A sent file is deleted (as the user) only if it has not changed since
# it was read. A file whose mail failed stays for the next run; once it is more than 24 hours old it is moved to the
# sibling directory outbox-failed/ (also as the user) with an error in the journal. A second run at the same time exits
# at once. The helper always exits 0 for mail and file problems (a mail problem must never mark the puller failed);
# exit 2 means bad arguments.
set -uo pipefail
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
cd / || exit 0

OUTBOX=/opt/shoonya/frontend-state/outbox
PUSER=shoonya-frontend
SEND=/opt/shoonya/backend/deploy/linode/backup-alert.sh
MAX_PER_RUN=10   # mut:al-max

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

exec 8<"$0" || exit 0
# another run is sending: it will handle the files
flock -n 8 || exit 0   # mut:al-flock

if [ "$(id -u)" -ne 0 ]; then log "must run as root (it drops to the puller's user to read the outbox)"; exit 0; fi
puid=$(id -u -- "$PUSER" 2>/dev/null) || { log "the user $PUSER does not exist"; exit 0; }
[ "$puid" != 0 ] || { log "refusing to read the outbox as root"; exit 0; }   # mut:al-user-not-root
PYBIN=$(command -v python3) || { log "python3 is missing"; exit 0; }

PY=$(cat <<'PY'
import os, re, stat, sys, time

CMD, OUTBOX = sys.argv[1], sys.argv[2]
NAME = re.compile(r'([0-9]{8}T[0-9]{6}Z)-(verify-failed|smoke-failed|rolled-back-after-check|disk-low|older-tag|fetch-stale|crashed|manual-rollback)\.msg')
TAG = re.compile(r'frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}')
MAXREAD, WRAP, MAXLINES = 4096, 200, 80
DIRFLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW   # mut:al-dir-nofollow
# printable ASCII, newline and tab survive; every other byte becomes '?'
TABLE = bytes(c if (0x20 <= c <= 0x7e or c in (0x09, 0x0a)) else 0x3f for c in range(256))   # mut:al-clean


def fingerprint(st):
    return '%d:%d:%d' % (st.st_ino, st.st_mtime_ns, st.st_size)


def do_list():
    limit = int(sys.argv[3])
    names = os.listdir(os.open(OUTBOX, DIRFLAGS))
    good = sorted(n for n in names if NAME.fullmatch(n))   # mut:al-name
    for n in good[:limit]:
        print('N ' + n)
    print('X %d %d' % (len(names) - len(good), max(0, len(good) - limit)))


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


def do_park():
    name = sys.argv[3]
    if not NAME.fullmatch(name):
        sys.exit(3)
    fd = os.open(OUTBOX, DIRFLAGS)
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if time.time() - st.st_mtime < 24 * 3600:   # mut:al-park-age
        print('kept')
        return
    pfd = os.open(os.path.dirname(OUTBOX.rstrip('/')) or '/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.mkdir('outbox-failed', 0o700, dir_fd=pfd)
    except FileExistsError:
        pass
    ffd = os.open('outbox-failed', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)   # mut:al-failed-nofollow
    os.rename(name, name, src_dir_fd=fd, dst_dir_fd=ffd)
    print('parked')


try:
    {'list': do_list, 'read': do_read, 'delete': do_delete, 'park': do_park}[CMD]()
except SystemExit:
    raise
except Exception:
    sys.exit(3)
PY
)

# run_as <list|read|delete|park> <outbox> [args]: the only way this script touches the outbox
run_as() { setpriv --reuid="$PUSER" --regid="$PUSER" --clear-groups --no-new-privs env -i PATH=/usr/bin:/bin LC_ALL=C "$PYBIN" -I -c "$PY" "$@"; }   # mut:al-drop-user

listing=$(run_as list "$OUTBOX" "$MAX_PER_RUN" 2>/dev/null) || { log "cannot read the outbox directory"; exit 0; }

while IFS= read -r line; do
  case "$line" in
    "X "*)
      read -r _ ignored waiting <<<"$line"
      [[ $ignored =~ ^[0-9]+$ ]] && [ "$ignored" -gt 0 ] && log "ignored $ignored entries in the outbox that are not alert files"
      [[ $waiting =~ ^[0-9]+$ ]] && [ "$waiting" -gt 0 ] && log "$waiting more alert files wait for the next run"
      continue ;;
    "N "*) name=${line#N } ;;
    *) continue ;;
  esac
  [[ $name =~ ^[0-9]{8}T[0-9]{6}Z-(verify-failed|smoke-failed|rolled-back-after-check|disk-low|older-tag|fetch-stale|crashed|manual-rollback)\.msg$ ]] || continue   # mut:al-name-bash
  reason=${BASH_REMATCH[1]}
  case "$reason" in   # the subject comes from this list and from nowhere else
    manual-rollback) subject="Shoonya frontend rolled back by hand" ;;
    *) subject="Shoonya frontend deploy FAILED: $reason" ;;
  esac
  if ! out=$(run_as read "$OUTBOX" "$name" 2>/dev/null); then
    log "cannot read $name (not a plain file, or not readable by the puller's user)"
    res=$(run_as park "$OUTBOX" "$name" 2>/dev/null); [ "$res" != parked ] || log "moved $name to outbox-failed/"
    continue
  fi
  fp=${out%%$'\n'*}; body=${out#*$'\n'}
  [[ $fp =~ ^FP\ ([0-9]+:[0-9]+:[0-9]+)$ ]] || { log "unexpected reader output for $name"; continue; }
  fp=${BASH_REMATCH[1]}
  if printf '%s\n' "$body" | timeout 120 "$SEND" "$subject"; then   # mut:al-send
    run_as delete "$OUTBOX" "$name" "$fp" 2>/dev/null || log "$name was sent but could not be deleted (it changed, or is not deletable); it stays"
  else
    log "the mail for $name was not sent; it stays for the next run"
    res=$(run_as park "$OUTBOX" "$name" 2>/dev/null); [ "$res" != parked ] || log "moved $name to outbox-failed/ after more than a day of failed mail"
  fi
done <<<"$listing"
exit 0
