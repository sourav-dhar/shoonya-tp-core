#!/usr/bin/env bash
# Tests of deploy/linode/frontend-puller-alert.sh (the root helper that turns the puller's outbox files into mails).
# Runs inside Ubuntu 24.04 as root, like the helper does in production:
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/frontend-puller-alert.test.sh
# The outbox belongs to the unprivileged user `fpuller` and is the trust boundary: every file in it is DATA that a
# compromised puller could have written. `--send` is a fake mail program that records its one argument (the subject)
# and its stdin (the body). Prints PASS <n>/<total>, or FAIL lines, and exits non-zero on any failure.
# CASE=<name>[,<name>] runs only those cases; ALERT_SCRIPT=<path> tests another copy of the helper (mutation-proof.sh).
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ALERT_SCRIPT=${ALERT_SCRIPT:-$HERE/../frontend-puller-alert.sh}

for tool in setpriv flock python3 timeout; do
  command -v "$tool" >/dev/null || { echo "FAIL missing tool in the test image: $tool" >&2; exit 1; }
done
id fpuller >/dev/null 2>&1 || { echo "FAIL the test user fpuller does not exist (use run-in-ubuntu.sh)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "FAIL the helper runs as root, so does this test" >&2; exit 1; }

ALL_TMP=()
trap 'rm -rf "${ALL_TMP[@]}"' EXIT

T=""; OUT=""; RC=0; CASE_FAILS=0; FAILED_NAMES=(); SENT=""
as_user() { setpriv --reuid=fpuller --regid=fpuller --clear-groups "$@"; }
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
assert_rc() { [ "$RC" = "$1" ] || fail "${2:-exit code}: expected $1, got $RC; output: $(printf '%s' "$OUT" | tail -n 5 | tr '\n' '|')"; }
assert_exists() { [ -e "$1" ] || [ -L "$1" ] || fail "missing: ${1#"$T"/}"; }
assert_absent() { { [ ! -e "$1" ] && [ ! -L "$1" ]; } || fail "should not exist: ${1#"$T"/}"; }
assert_not_sent() { if grep -qF -- "$1" "$SENT" 2>/dev/null; then fail "the mail log contains '$1'"; fi; }
sent_count() { grep -c '^SUBJECT:' "$SENT" 2>/dev/null || true; }

new_case() {
  T=$(mktemp -d); ALL_TMP+=("$T"); chmod 755 "$T"
  mkdir -p "$T/s/outbox" "$T/s/outbox-failed"
  chown -R fpuller "$T/s"; chmod 700 "$T/s/outbox" "$T/s/outbox-failed"
  SENT=$T/sent.log; : > "$SENT"; chmod 666 "$SENT"
  cat > "$T/send.sh" <<'SH'
#!/bin/bash
{ printf 'SUBJECT:%s\n' "$1"; printf 'ARGC:%s\n' "$#"; sed 's/^/B|/'; printf 'END\n'; } >> "$SENT_LOG"
if [ -n "${MUTATE:-}" ]; then setpriv --reuid=fpuller --regid=fpuller --clear-groups sh -c 'printf "a different alert\n" > "$1"' _ "$MUTATE"; fi
[ -z "${SLOW:-}" ] || sleep "$SLOW"
exit "${FAKE_SEND_RC:-0}"
SH
  chmod 755 "$T/send.sh"
}

# helper: run the helper as root against the case's outbox with the fake mail program; sets OUT and RC
helper() {
  OUT=$(env -i PATH="$PATH" SENT_LOG="$SENT" FAKE_SEND_RC="${FAKE_SEND_RC:-0}" MUTATE="${MUTATE:-}" SLOW="${SLOW:-}" \
      timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/outbox" --user fpuller --send "$T/send.sh" 2>&1)
  RC=$?
}

# put <name> <python bytes expression>: write a file into the outbox as the puller's user
put() { as_user python3 -I -c 'import sys; open(sys.argv[1], "wb").write(eval(sys.argv[2]))' "$T/s/outbox/$1" "$2"; }

TAGX=frontend-20261201-1000-aaaaaaa
N1=20261219T000000Z-verify-failed.msg
N2=20261219T000001Z-crashed.msg
SUBJ_VF="SUBJECT:Shoonya frontend deploy FAILED: verify-failed"

test_sends_and_deletes() {
  put "$N1" "b'$TAGX\\nsignature check failed\\n'"
  helper
  assert_rc 0
  assert_eq "$(sent_count)" 1 "mails"
  assert_eq "$(grep '^SUBJECT:' "$SENT")" "$SUBJ_VF" "subject"
  assert_eq "$(grep -c '^ARGC:1$' "$SENT")" 1 "arguments of the mail program"
  grep -qxF "B|Release: $TAGX" "$SENT" || fail "the body does not name the release"
  grep -qxF "B|> signature check failed" "$SENT" || fail "the body does not quote the detail"
  assert_absent "$T/s/outbox/$N1"
}

test_every_reason_has_a_fixed_subject() {
  local r
  for r in verify-failed smoke-failed rolled-back-after-check disk-low older-tag fetch-stale crashed manual-rollback; do
    put "20261219T000000Z-$r.msg" "b'-\\nx\\n'"
    : > "$SENT"; helper
    assert_eq "$(sent_count)" 1 "mails for $r"
    if [ "$r" = manual-rollback ]; then assert_eq "$(grep '^SUBJECT:' "$SENT")" "SUBJECT:Shoonya frontend rolled back by hand" "subject for $r"
    else assert_eq "$(grep '^SUBJECT:' "$SENT")" "SUBJECT:Shoonya frontend deploy FAILED: $r" "subject for $r"; fi
  done
}

test_symlink_to_a_protected_file_is_not_read() {
  printf 'TOPSECRET\n' > "$T/secret"; chmod 600 "$T/secret"
  printf 'PUBLICDATA\n' > "$T/public"; chmod 644 "$T/public"
  as_user ln -s "$T/secret" "$T/s/outbox/$N1"
  as_user ln -s "$T/public" "$T/s/outbox/$N2"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"
  assert_not_sent TOPSECRET; assert_not_sent PUBLICDATA
  assert_exists "$T/s/outbox/$N1"; assert_exists "$T/s/outbox/$N2"
  case "$OUT" in *TOPSECRET*|*PUBLICDATA*) fail "the helper printed the target's content" ;; esac
}

test_a_root_only_file_in_the_outbox_is_not_read() {
  # the helper reads as the puller's user, never as root: a file only root can read is unreadable to it
  printf '%s\nROOTONLY\n' "$TAGX" > "$T/s/outbox/$N1"; chown root "$T/s/outbox/$N1"; chmod 600 "$T/s/outbox/$N1"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"; assert_not_sent ROOTONLY; assert_exists "$T/s/outbox/$N1"
}

test_unknown_names_are_ignored() {
  put x.msg "b'-\\nx\\n'"
  put 20261219T000000Z-rm-rf.msg "b'-\\nx\\n'"
  put "$N1.bak" "b'-\\nx\\n'"
  put "${N1}x" "b'-\\nx\\n'"
  put 20261219T000000Z-CRASHED.msg "b'-\\nx\\n'"
  put "2026-12-19T000000Z-crashed.msg" "b'-\\nx\\n'"
  put ".tmp.123" "b'-\\nx\\n'"
  as_user python3 -I -c 'import sys; open(sys.argv[1], "wb").write(b"-\nx\n")' "$T/s/outbox/$(printf 'evil\n%s' "$N1")"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"
  assert_eq "$(find "$T/s/outbox" -mindepth 1 -printf x | wc -c | tr -d ' ')" 8 "files left in place"
  case "$OUT" in *ignored*) ;; *) fail "no note about the ignored entries: $OUT" ;; esac
}

test_body_is_truncated_and_sanitised() {
  put "$N1" "b'$TAGX\\n' + bytes(range(256)) * 40 + b'\\nlast line\\n'"
  helper
  assert_eq "$(sent_count)" 1 "mails"
  local bytes size
  bytes=$(sed -n '/^B|/p' "$SENT" | sed 's/^B|//' | tr -d '\n' | tr -d '[:print:]\t' | wc -c | tr -d ' ')
  assert_eq "$bytes" 0 "bytes other than printable ASCII in the body"
  size=$(sed -n '/^B|/p' "$SENT" | wc -c | tr -d ' ')
  [ "$size" -le 6500 ] || fail "the body is $size bytes"
  grep -q 'truncated' "$SENT" || fail "no truncation note"
  if grep -q 'last line' "$SENT"; then fail "text past 4 KB reached the mail"; fi
}

test_hostile_fields_cannot_inject_headers_or_commands() {
  # the tag line, the detail lines: newline, Bcc:, $(), backticks, NUL, CR, unicode, a very long line
  put "$N1" "b'$TAGX Bcc: evil@example.invalid\\nSubject: pwned\\r\\nBcc: a@example.invalid\\n\\n\$(touch $T/pwned1)\\n\`touch $T/pwned2\`\\n;touch $T/pwned3;\\nz\\x00y\\xc3\\xa9\\xe2\\x9c\\x93\\n' + b'A' * 3000"
  put "$N2" "b'frontend-20261201-1000-aaaaaaa\\nBcc: evil@example.invalid\\nTo: evil@example.invalid\\n'"
  put 20261219T000002Z-disk-low.msg "b'\\nBcc: evil@example.invalid\\n'"
  put 20261219T000003Z-older-tag.msg "b'-\\n\\r\\nSubject: x\\r\\n'"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 4 "mails"
  assert_eq "$(grep -c '^ARGC:1$' "$SENT")" 4 "every mail program call has exactly one argument"
  assert_eq "$(grep '^SUBJECT:' "$SENT" | sort -u | wc -l | tr -d ' ')" 4 "one subject per reason, none from the files"
  case "$(grep '^SUBJECT:' "$SENT")" in *pwned*|*evil*|*Bcc*) fail "file text reached a subject" ;; esac
  assert_absent "$T/pwned1"; assert_absent "$T/pwned2"; assert_absent "$T/pwned3"
  # every body line is one of the helper's own header lines or starts with "> "
  local bad
  bad=$(sed -n 's/^B|//p' "$SENT" | grep -vE '^(> .*|Shoonya frontend puller alert|Reason: [a-z-]+|Release: (none|frontend-[0-9]{8}-[0-9]{4}-[0-9a-f]{7}|\(not valid in the file\))|Queued: [0-9]{8}T[0-9]{6}Z|Details from the puller \(quoted, untrusted\):|\(truncated at 4096 bytes\)|\(no details\))$' | head -n 3)
  [ -z "$bad" ] || fail "an unquoted line in a body: $bad"
  if [ -n "$(sed -n 's/^B|//p' "$SENT" | LC_ALL=C grep '^[A-Za-z-]*: .*evil@')" ]; then fail "a header-looking line reached the body unquoted"; fi
  assert_eq "$(sed -n 's/^B|//p' "$SENT" | LC_ALL=C grep -c '[^ -~]')" 0 "lines with a byte outside printable ASCII"
  [ "$(sed -n 's/^B|//p' "$SENT" | awk '{ if (length($0) > m) m = length($0) } END { print m + 0 }')" -le 210 ] || fail "a body line is longer than 210 characters"
  # a tag line that is not a tag is not echoed as the release
  grep -qxF "B|Release: (not valid in the file)" "$SENT" || fail "an invalid tag was not replaced"
  if grep -q "Release: .*evil" "$SENT"; then fail "the invalid tag was echoed"; fi
}

test_failed_send_keeps_the_file_then_parks_it_after_a_day() {
  put "$N1" "b'$TAGX\\nx\\n'"
  FAKE_SEND_RC=1 helper
  assert_rc 0 "failed send"; assert_exists "$T/s/outbox/$N1"; assert_eq "$(sent_count)" 1 "attempts"
  as_user touch -d '25 hours ago' "$T/s/outbox/$N1"
  FAKE_SEND_RC=1 helper
  assert_rc 0 "still failing after a day"; assert_absent "$T/s/outbox/$N1"; assert_exists "$T/s/outbox-failed/$N1"
  case "$OUT" in *parked*|*failed*) ;; *) fail "no journal note about parking: $OUT" ;; esac
}

test_a_successful_send_is_not_parked() {
  put "$N1" "b'$TAGX\\nx\\n'"; as_user touch -d '25 hours ago' "$T/s/outbox/$N1"
  helper
  assert_rc 0; assert_absent "$T/s/outbox/$N1"; assert_absent "$T/s/outbox-failed/$N1"
}

test_parking_does_not_follow_a_symlinked_failed_directory() {
  rm -rf "${T:?}/s/outbox-failed"; mkdir "$T/elsewhere"; chown fpuller "$T/elsewhere"; as_user ln -s "$T/elsewhere" "$T/s/outbox-failed"
  put "$N1" "b'$TAGX\\nx\\n'"; as_user touch -d '25 hours ago' "$T/s/outbox/$N1"
  FAKE_SEND_RC=1 helper
  assert_rc 0; assert_exists "$T/s/outbox/$N1"; assert_eq "$(find "$T/elsewhere" -type f | wc -l | tr -d ' ')" 0 "files moved through the symlink"
}

test_at_most_ten_per_run() {
  local i
  for i in $(seq 10 21); do put "20261219T0000${i}Z-crashed.msg" "b'-\\nx\\n'"; done
  helper
  assert_rc 0; assert_eq "$(sent_count)" 10 "mails in one run"
  assert_eq "$(find "$T/s/outbox" -name '*.msg' | wc -l | tr -d ' ')" 2 "files left for the next run"
  helper; assert_eq "$(find "$T/s/outbox" -name '*.msg' | wc -l | tr -d ' ')" 0 "files left after the next run"
}

test_oldest_files_are_sent_first() {
  local n
  for n in 07 02 09 04 01 08 03 06 05; do put "20261219T0000${n}Z-crashed.msg" "b'-\\nn$n\\n'"; done
  helper
  assert_eq "$(sed -n 's/^B|> //p' "$SENT" | head -n 9 | tr '\n' ' ')" "n01 n02 n03 n04 n05 n06 n07 n08 n09 " "order of the mails"
}

test_body_is_cut_at_four_kilobytes() {
  put "$N1" "b'$TAGX\\n' + b''.join(b'%02d ' % i + b'x' * 96 + b'\\n' for i in range(60)) + b'last line\\n'"
  helper
  assert_eq "$(sent_count)" 1 "mails"
  if grep -q 'last line' "$SENT"; then fail "text past 4 KB reached the mail"; fi
  grep -q 'truncated at 4096' "$SENT" || fail "no truncation note"
}

test_at_most_eighty_quoted_lines() {
  put "$N1" "b'$TAGX\\n' + b'x\\n' * 300"
  helper
  assert_eq "$(grep -c '^B|> x$' "$SENT")" 80 "quoted lines"
  grep -q 'truncated' "$SENT" || fail "no truncation note"
}

test_a_file_changed_after_it_was_read_is_not_deleted() {
  put "$N1" "b'$TAGX\\nold\\n'"
  MUTATE="$T/s/outbox/$N1" helper
  assert_rc 0; assert_exists "$T/s/outbox/$N1"
  grep -q 'a different alert' "$T/s/outbox/$N1" || fail "the replacement was not kept"
}

test_two_runs_at_once_send_once() {
  put "$N1" "b'$TAGX\\nx\\n'"
  SLOW=3 helper & local first=$!
  sleep 1
  local out2 rc2
  out2=$(env -i PATH="$PATH" SENT_LOG="$SENT" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/outbox" --user fpuller --send "$T/send.sh" 2>&1); rc2=$?
  wait "$first"
  assert_eq "$rc2" 0 "second run exit code"; assert_eq "$(sent_count)" 1 "mails"
  : "$out2"
}

test_the_user_must_not_be_root() {
  put "$N1" "b'$TAGX\\nx\\n'"
  OUT=$(env -i PATH="$PATH" SENT_LOG="$SENT" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/outbox" --user root --send "$T/send.sh" 2>&1); RC=$?
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"; assert_exists "$T/s/outbox/$N1"
  OUT=$(env -i PATH="$PATH" SENT_LOG="$SENT" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/outbox" --user nosuchuser --send "$T/send.sh" 2>&1); RC=$?
  assert_rc 0 "unknown user"; assert_eq "$(sent_count)" 0 "mails"
}

test_a_symlinked_outbox_is_refused() {
  put "$N1" "b'$TAGX\\nx\\n'"
  as_user ln -s "$T/s/outbox" "$T/s/link"
  OUT=$(env -i PATH="$PATH" SENT_LOG="$SENT" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/link" --user fpuller --send "$T/send.sh" 2>&1); RC=$?
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"; assert_exists "$T/s/outbox/$N1"
}

test_fifos_and_directories_do_not_hang_or_send() {
  as_user mkfifo "$T/s/outbox/20261219T000000Z-crashed.msg"
  # a FIFO that already holds data and has no writer left (a reader kept it open) must not be read as if it were a file
  as_user python3 -I -c '
import os, sys, time
r = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
w = os.open(sys.argv[1], os.O_WRONLY)
os.write(w, b"-\nfifo data\n")
os.close(w)
time.sleep(20)
' "$T/s/outbox/20261219T000000Z-crashed.msg" &
  local holder=$!
  sleep 1
  as_user mkdir "$T/s/outbox/20261219T000001Z-crashed.msg"
  put 20261219T000002Z-disk-low.msg "b'-\\nreal\\n'"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 1 "mails"
  assert_exists "$T/s/outbox/20261219T000000Z-crashed.msg"; assert_exists "$T/s/outbox/20261219T000001Z-crashed.msg"
  assert_not_sent "fifo data"
  kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
}

test_a_huge_outbox_is_handled() {
  as_user python3 -I -c '
import os, sys
d = sys.argv[1]
for i in range(3000): open(os.path.join(d, "junk%05d" % i), "wb").close()
' "$T/s/outbox"
  put "$N1" "b'$TAGX\\nx\\n'"
  helper
  assert_rc 0; assert_eq "$(sent_count)" 1 "mails"
}

test_a_missing_outbox_is_not_an_error() {
  OUT=$(env -i PATH="$PATH" SENT_LOG="$SENT" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/nothing" --user fpuller --send "$T/send.sh" 2>&1); RC=$?
  assert_rc 0; assert_eq "$(sent_count)" 0 "mails"
}

test_a_missing_mail_program_keeps_the_files() {
  put "$N1" "b'$TAGX\\nx\\n'"
  OUT=$(env -i PATH="$PATH" timeout 60 bash "$ALERT_SCRIPT" --outbox "$T/s/outbox" --user fpuller --send "$T/nothing.sh" 2>&1); RC=$?
  assert_rc 0; assert_exists "$T/s/outbox/$N1"
}

test_bad_arguments_are_usage_errors() {
  OUT=$(bash "$ALERT_SCRIPT" --bogus 2>&1); RC=$?; assert_rc 2 "unknown option"
  OUT=$(bash "$ALERT_SCRIPT" --user 'a b' 2>&1); RC=$?; assert_rc 2 "user with a space"
  OUT=$(bash "$ALERT_SCRIPT" --outbox 2>&1); RC=$?; assert_rc 2 "option without a value"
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
  total=$((total + 1)); CASE_FAILS=0
  new_case
  echo "== $c"
  $c
  if [ "$CASE_FAILS" -eq 0 ]; then passed=$((passed + 1)); else FAILED_NAMES+=("$c"); echo "FAIL $c"; fi
done

if [ "$passed" -eq "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAIL $passed/$total: ${FAILED_NAMES[*]}"
exit 1
