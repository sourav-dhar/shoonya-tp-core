#!/usr/bin/env bash
# Tests of deploy/linode/frontend-puller.sh. Runs inside Ubuntu 24.04 as root:
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/frontend-puller.test.sh
# Every call of the puller drops to the unprivileged user `fpuller` with setpriv (the puller refuses to run as
# root; one case checks exactly that). Releases are fake, signed with throwaway keys made in a temp dir, and
# served from file:// URLs in the GitHub API shape. Prints PASS <n>/<total>, or FAIL lines, and exits non-zero on
# any failure. CASE=<name>[,<name>] runs only those cases; PULLER_SCRIPT=<path> tests another copy of the script
# (mutation-proof.sh uses that).
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PULLER_SCRIPT=${PULLER_SCRIPT:-$HERE/../frontend-puller.sh}
MAKER=$HERE/make-fake-release.sh

for tool in setpriv flock ssh-keygen curl python3 tar; do
  command -v "$tool" >/dev/null || { echo "FAIL missing tool in the test image: $tool" >&2; exit 1; }
done
id fpuller >/dev/null 2>&1 || { echo "FAIL the test user fpuller does not exist (use run-in-ubuntu.sh)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "FAIL the harness runs as root and drops to fpuller itself" >&2; exit 1; }

# throwaway keys: k1 is trusted, k2 is not. They live in a temp dir and never leave it.
KEYS=$(mktemp -d)
ALL_TMP=("$KEYS")
trap 'rm -rf "${ALL_TMP[@]}"' EXIT
ssh-keygen -q -t ed25519 -N "" -f "$KEYS/k1" -C test </dev/null
ssh-keygen -q -t ed25519 -N "" -f "$KEYS/k2" -C test </dev/null
ALLOWED_LINE="frontend-release namespaces=\"shoonya-frontend-release\" $(cut -d' ' -f1,2 "$KEYS/k1.pub")"

TA=frontend-20261201-1000-aaaaaaa   # the first, older release
TB=frontend-20261202-1000-bbbbbbb   # the one a case tries to deploy next
TC=frontend-20261203-1000-ccccccc

T=""; OUT=""; RC=0; BASE_SNAP=""; CASE_FAILS=0; FAILED_NAMES=()
declare -a PEXTRA=()

fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
assert_rc() { [ "$RC" = "$1" ] || fail "${2:-exit code}: expected $1, got $RC; output: $(printf '%s' "$OUT" | tail -n 5 | tr '\n' '|')"; }
assert_contains() { case "$OUT" in *"$1"*) ;; *) fail "output lacks '$1': $(printf '%s' "$OUT" | tail -n 5 | tr '\n' '|')" ;; esac; }
assert_exists() { [ -e "$1" ] || [ -L "$1" ] || fail "missing: ${1#"$T"/}"; }
assert_absent() { { [ ! -e "$1" ] && [ ! -L "$1" ]; } || fail "should not exist: ${1#"$T"/}"; }

new_case() {
  T=$(mktemp -d); ALL_TMP+=("$T")
  mkdir -p "$T/r/releases" "$T/s" "$T/rel" "$T/home"
  printf '%s\n' "$ALLOWED_LINE" > "$T/allowed"
  chown -R fpuller "$T/r" "$T/s" "$T/home"
  chmod 755 "$T"; chmod 644 "$T/allowed"
  PEXTRA=(); BASE_SNAP=""
}

# release <tag> [maker options]: write a fake release signed by k1 (a later --key wins)
release() { local tag=$1; shift; "$MAKER" "$T/rel" "$tag" --key "$KEYS/k1" "$@" >"$T/maker.log" 2>&1 || { fail "maker failed: $(tail -n 3 "$T/maker.log")"; return 1; }; }

# puller [args]: run the script as fpuller with the test environment; sets OUT and RC
puller() {
  OUT=$(env -i PATH="$PATH" HOME="$T/home" LANG=C \
      FRONTEND_RELEASES_DIR="$T/r" FRONTEND_STATE_DIR="$T/s" \
      FRONTEND_PULLER_API="file://$T/rel/latest.json" FRONTEND_ASSET_URL_PREFIX="file://$T/rel/download/" \
      FRONTEND_CURL_PROTO="=file" FRONTEND_ALLOWED_SIGNERS="$T/allowed" \
      FRONTEND_API_HOST=api.example.invalid FRONTEND_HTTP_CHECK=0 "${PEXTRA[@]}" \
      setpriv --reuid=fpuller --regid=fpuller --clear-groups bash "$PULLER_SCRIPT" "$@" 2>&1)
  RC=$?
}

current_tag() { local l; l=$(readlink "$T/r/current" 2>/dev/null) || { echo none; return; }; echo "${l#releases/}"; }
assert_current() { assert_eq "$(current_tag)" "$1" "current points at"; }
snap() { sha256sum "$T/r/current/index.html" 2>/dev/null | cut -d' ' -f1 || true; }
outbox_count() { find "$T/s/outbox" -maxdepth 1 -name '*.msg' 2>/dev/null | wc -l | tr -d ' '; }
# the text of every alert file (the details a person would read)
outbox_text() { cat "$T"/s/outbox/*.msg 2>/dev/null || true; }
assert_alert_mentions() { case "$(outbox_text)" in *"$1"*) ;; *) fail "no alert mentions '$1': $(outbox_text | tr '\n' '|')" ;; esac; }
outbox_reasons() { find "$T/s/outbox" -maxdepth 1 -name '*.msg' 2>/dev/null | sed 's/.*Z-//; s/\.msg$//' | sort | tr '\n' ' '; }
release_dirs() { find "$T/r/releases" -mindepth 1 -maxdepth 1 | sed "s|$T/r/releases/||" | sort | tr '\n' ' '; }

# deploy $TA once, so that a failing case has a live release that must stay untouched
prime() {
  release "$TA" || return 1
  puller; assert_rc 0 "priming deploy"
  assert_current "$TA"
  BASE_SNAP=$(snap)
  [ -n "$BASE_SNAP" ] || fail "priming left no index.html"
}
# after a refused release: the live site is byte-identical and no partial directory exists
assert_untouched() {
  assert_current "$TA"
  assert_eq "$(snap)" "$BASE_SNAP" "served index.html"
  assert_eq "$(release_dirs)" "$TA " "directories under releases/"
  assert_eq "$(find "$T/s" -maxdepth 1 -name 'incoming.*' | wc -l | tr -d ' ')" 0 "download directories left"
}

# ---- the cases --------------------------------------------------------------------------------------------

test_first_deploy_switches_current() {
  release "$TA"; puller
  assert_rc 0; assert_current "$TA"
  assert_eq "$(cat "$T/s/history" 2>/dev/null)" "$TA" "history"
  assert_eq "$(stat -c %a "$T/r/releases/$TA/index.html")" 644 "file mode"
  assert_eq "$(stat -c %a "$T/r/releases/$TA/static")" 755 "directory mode"
  assert_eq "$(readlink "$T/r/current")" "releases/$TA" "relative symlink target"
  assert_eq "$(find "$T/s" -maxdepth 1 -name 'incoming.*' | wc -l | tr -d ' ')" 0 "download directories left"
  assert_eq "$(release_dirs)" "$TA " "directories under releases/"
  assert_eq "$(stat -c %U "$T/r/releases/$TA/index.html")" fpuller "owner (no-same-owner)"
}

test_second_run_is_noop() {
  release "$TA"; puller; assert_rc 0
  local before; before=$(release_dirs)
  puller; assert_rc 0; assert_contains "up to date"
  assert_eq "$(release_dirs)" "$before" "directories under releases/"
  assert_eq "$(wc -l < "$T/s/history" | tr -d ' ')" 1 "history lines"
}

test_bad_signature_never_swaps() {
  prime || return
  release "$TB" --key "$KEYS/k2"; puller
  assert_rc 10; assert_untouched
  assert_exists "$T/s/skip-$TB"
  assert_eq "$(outbox_reasons)" "verify-failed " "alerts"
  puller; assert_rc 0 "a skipped tag is quiet"; assert_eq "$(outbox_count)" 1 "alerts after the second run"
}

test_signature_in_other_namespace_is_rejected() {
  prime || return
  release "$TB" --namespace other; puller
  assert_rc 10; assert_untouched
}

test_edited_sums_after_signing_is_rejected() {
  prime || return
  release "$TB" --edit-sums; puller
  assert_rc 10; assert_untouched
  assert_eq "$(outbox_reasons)" "verify-failed " "alerts"
}

test_corrupt_signature_file_is_rejected() {
  prime || return
  release "$TB" --corrupt-sig; puller
  assert_rc 10; assert_untouched
}

test_bad_checksum_retries_then_skips_and_alerts_once() {
  prime || return
  PEXTRA=(FRONTEND_MAX_FAILURES=2)
  release "$TB" --tamper
  puller; assert_rc 15 "first run"; assert_eq "$(outbox_count)" 0 "alerts after a first checksum failure"
  puller; assert_rc 10 "second run"; assert_eq "$(outbox_count)" 1 "alerts after the limit"
  puller; assert_rc 0 "third run (skipped)"; assert_eq "$(outbox_count)" 1 "alerts after the third run"
  assert_untouched
}

test_truncated_download_retries_quietly() {
  prime || return
  release "$TB" --truncate; puller
  assert_rc 15; assert_eq "$(outbox_count)" 0 "alerts"; assert_absent "$T/s/skip-$TB"; assert_untouched
  release "$TB"; puller
  assert_rc 0 "after the full asset appears"; assert_current "$TB"
}

test_sums_naming_another_tag_is_rejected() {
  prime || return
  release "$TB" --sums-tag "$TA"; puller
  assert_rc 10; assert_untouched
}

test_sums_with_two_lines_is_rejected() {
  prime || return
  release "$TB" --extra-sums-line; puller
  assert_rc 10; assert_untouched
}

test_asset_url_outside_prefix_is_rejected() {
  prime || return
  release "$TB" --url-prefix file:///elsewhere/
  chmod 000 "$T/rel/download"   # a download attempt would fail with 15, not 10
  puller
  assert_rc 10; assert_untouched
}

test_oversize_declared_archive_is_rejected_before_download() {
  prime || return
  release "$TB" --json-size-archive 300000000
  chmod 000 "$T/rel/download"
  puller
  assert_rc 10; assert_untouched
}

test_oversize_declared_signature_is_rejected() {
  prime || return
  release "$TB"
  python3 -I - "$T/rel/latest.json" <<'PY'
import json, sys
p = sys.argv[1]
j = json.load(open(p))
for a in j["assets"]:
    if a["name"] == "SHA256SUMS.sig": a["size"] = 70000
json.dump(j, open(p, "w"))
PY
  chmod 000 "$T/rel/download"
  puller
  assert_rc 10; assert_untouched
}

test_size_different_from_json_is_not_deployed() {
  prime || return
  release "$TB" --json-size-archive 12345
  puller
  assert_rc 15; assert_untouched; assert_eq "$(outbox_count)" 0 "alerts"
}

test_path_traversal_archive_is_rejected() {
  prime || return
  release "$TB" --traversal; puller
  assert_rc 10; assert_untouched; assert_alert_mentions "archive refused"
  assert_absent "$T/r/evil.txt"; assert_absent "$T/evil.txt"
  release "$TC" --evil traversal-inner; puller
  assert_rc 10 "traversal in the middle of a name"; assert_alert_mentions ".. in a member name"; assert_absent "$T/r/evil.txt"; assert_absent "$T/evil.txt"
}

test_absolute_member_is_rejected() {
  prime || return
  release "$TB" --evil absolute; puller
  assert_rc 10; assert_untouched; assert_absent /tmp/evil-absolute.txt
}

test_member_without_dot_slash_prefix_is_rejected() {
  prime || return
  release "$TB" --evil noprefix; puller
  assert_rc 10; assert_untouched
}

test_member_with_newline_in_name_is_rejected() {
  prime || return
  release "$TB" --evil newline; puller
  assert_rc 10; assert_untouched
}

test_symlink_member_is_rejected() {
  prime || return
  release "$TB" --symlink-member; puller
  assert_rc 10; assert_untouched
}

test_hardlink_member_is_rejected() {
  prime || return
  release "$TB" --evil hardlink; puller
  assert_rc 10; assert_untouched
}

test_device_and_fifo_members_are_rejected() {
  prime || return
  release "$TB" --evil device; puller; assert_rc 10 "device"; assert_untouched
  release "$TC" --evil fifo; puller; assert_rc 10 "fifo"; assert_untouched
}

test_oversize_unpacked_archive_is_rejected() {
  prime || return
  release "$TB" --big-unpacked 201; puller
  assert_rc 10; assert_untouched
}

test_too_many_members_are_rejected() {
  prime || return
  release "$TB" --many 5001; puller
  assert_rc 10; assert_untouched
}

test_smoke_failure_never_swaps() {
  prime || return
  release "$TB" --no-marker; puller
  assert_rc 11; assert_untouched
  assert_exists "$T/s/skip-$TB"; assert_eq "$(outbox_reasons)" "smoke-failed " "alerts"
}

test_smoke_checks_index_size() {
  prime || return
  release "$TB" --small-index; puller
  assert_rc 11; assert_untouched
}

test_smoke_checks_main_bundle_exists() {
  prime || return
  PEXTRA=(FRONTEND_API_HOST=)
  release "$TB" --no-main-file --api-host ""; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "main bundle"
}

test_smoke_checks_build_size() {
  prime || return
  release "$TB" --main-bytes 2000; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "1-200 MB"
}

test_smoke_checks_title() {
  prime || return
  release "$TB" --no-title; puller
  assert_rc 11; assert_untouched
}

test_smoke_checks_manifest_files_exist() {
  prime || return
  release "$TB"
  # a manifest that lists a file the archive does not hold: rebuild the release with one chunk removed from disk
  mkdir "$T/x" && tar -xzf "$T/rel/download/$TB/$TB.tar.gz" -C "$T/x" && rm "$T/x/static/js/lazy1.chunk.js"
  tar --sort=name --owner=0 --group=0 --numeric-owner -C "$T/x" -cf - . | gzip -n -9 > "$T/rel/download/$TB/$TB.tar.gz"
  ( cd "$T/rel/download/$TB" && sha256sum "$TB.tar.gz" > SHA256SUMS && rm -f SHA256SUMS.sig \
      && ssh-keygen -Y sign -q -f "$KEYS/k1" -n shoonya-frontend-release SHA256SUMS </dev/null )
  python3 -I - "$T/rel/latest.json" "$T/rel/download/$TB" <<'PY'
import json, os, sys
p, d = sys.argv[1:3]
j = json.load(open(p))
for a in j["assets"]:
    a["size"] = os.path.getsize(os.path.join(d, a["name"]))
json.dump(j, open(p, "w"))
PY
  chmod -R a+rX "$T/rel"
  puller
  assert_rc 11; assert_untouched
}

test_smoke_checks_api_host() {
  prime || return
  release "$TB" --api-host other.invalid; puller
  assert_rc 11; assert_untouched
}

test_prerelease_and_draft_are_ignored() {
  release "$TA" --prerelease
  chmod 000 "$T/rel/download"   # any download attempt would end in 15
  puller; assert_rc 0; puller; assert_rc 0
  assert_current none; assert_eq "$(release_dirs)" "" "directories under releases/"; assert_eq "$(outbox_count)" 0 "alerts"
  chmod 755 "$T/rel/download"
  release "$TA" --draft; chmod 000 "$T/rel/download"
  puller; assert_rc 0; assert_current none
}

test_release_with_missing_assets_waits_quietly() {
  prime || return
  release "$TB" --missing-sig; puller
  assert_rc 14; assert_eq "$(outbox_count)" 0 "alerts"; assert_untouched
  release "$TB"; puller
  assert_rc 0; assert_current "$TB"
}

test_lock_held_exits_quietly() {
  prime || return
  release "$TB"
  # the holder is one bash process (no child keeps the lock after it is killed): flock on fd 9, then wait on a fifo
  mkfifo "$T/hold"; chmod 666 "$T/hold"
  setpriv --reuid=fpuller --regid=fpuller --clear-groups bash -c 'exec 9>"$1"; flock -n 9 || exit 1; read -r -t 30 _ <>"$2"' _ "$T/s/puller.lock" "$T/hold" &
  local holder=$!
  sleep 1
  puller; assert_rc 13; assert_eq "$(outbox_count)" 0 "alerts"; assert_untouched
  kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
  puller; assert_rc 0 "after the lock is released"; assert_current "$TB"
}

test_refuses_to_run_as_root() {
  release "$TA"
  OUT=$(env -i PATH="$PATH" HOME="$T/home" FRONTEND_RELEASES_DIR="$T/r" FRONTEND_STATE_DIR="$T/s2" \
      FRONTEND_PULLER_API="file://$T/rel/latest.json" FRONTEND_ASSET_URL_PREFIX="file://$T/rel/download/" \
      FRONTEND_CURL_PROTO="=file" FRONTEND_ALLOWED_SIGNERS="$T/allowed" bash "$PULLER_SCRIPT" 2>&1); RC=$?
  assert_rc 2; assert_absent "$T/s2"; assert_eq "$(find "$T/r" -mindepth 1 | wc -l | tr -d ' ')" 1 "entries written (only releases/)"
  assert_current none
}

test_dry_run_changes_nothing() {
  prime || return
  release "$TB"
  local hist; hist=$(cat "$T/s/history")
  puller pull --dry-run
  assert_rc 0; assert_contains "would deploy $TB"; assert_untouched
  assert_eq "$(cat "$T/s/history")" "$hist" "history"
  assert_eq "$(find "$T/s" -maxdepth 1 -name 'skip-*' | wc -l | tr -d ' ')" 0 "skip files"
}

test_dry_run_of_a_bad_release_writes_no_alert_or_skip() {
  prime || return
  release "$TB" --key "$KEYS/k2"
  puller pull --dry-run
  assert_rc 10; assert_untouched; assert_eq "$(outbox_count)" 0 "alerts"; assert_absent "$T/s/skip-$TB"
}

test_incoming_is_cleaned_on_failure() {
  prime || return
  # leftovers of a killed run
  mkdir -p "$T/r/releases/.incoming-old" "$T/s/incoming.999"
  : > "$T/r/releases/.incoming-old/f"; : > "$T/s/incoming.999/f"
  ln -s releases/zzz "$T/r/current.new.77"
  chown -R fpuller "$T/r" "$T/s"
  release "$TB" --no-marker; puller
  assert_rc 11
  assert_eq "$(find "$T/r/releases" -maxdepth 1 -name '.incoming-*' | wc -l | tr -d ' ')" 0 "releases/.incoming-*"
  assert_eq "$(find "$T/s" -maxdepth 1 -name 'incoming.*' | wc -l | tr -d ' ')" 0 "incoming.*"
  assert_absent "$T/r/current.new.77"
  assert_untouched
}

test_network_failure_is_quiet_and_changes_nothing() {
  prime || return
  rm -f "$T/rel/latest.json"; puller
  assert_rc 15; assert_eq "$(outbox_count)" 0 "alerts"; assert_untouched
  PEXTRA=(FRONTEND_PULLER_API="file://$T/rel/nothing-here.json"); puller
  assert_rc 15; assert_untouched
}

test_unwritable_targets_fail_closed() {
  prime || return
  release "$TB"
  chown root "$T/r/releases"; chmod 755 "$T/r/releases"
  puller; assert_rc 1 "unwritable releases dir"; assert_contains "not writable"; assert_untouched; assert_absent "$T/r/releases/$TB"
  chown fpuller "$T/r/releases"
  chown root "$T/s"; chmod 755 "$T/s"
  puller; assert_rc 1 "unwritable state dir"; assert_contains "not writable"; assert_untouched
  chown fpuller "$T/s"
}

test_missing_allowed_signers_fails_closed() {
  prime || return
  release "$TB"; rm -f "$T/allowed"; puller
  assert_rc 1; assert_untouched; assert_absent "$T/s/skip-$TB"
}

test_older_tag_replay_is_refused() {
  release "$TB"; puller; assert_rc 0; assert_current "$TB"
  local old=frontend-20261101-0900-ddddddd
  release "$old"; puller            # a validly signed, older release served as the latest
  assert_rc 17; assert_current "$TB"; assert_eq "$(outbox_reasons)" "older-tag " "alerts"
  puller; assert_rc 17 "second run"; assert_eq "$(outbox_count)" 1 "alerts after the second run"
  assert_eq "$(release_dirs)" "$TB " "directories under releases/"
}

test_malformed_json_is_rejected() {
  prime || return
  printf '{"tag_name": ' > "$T/rel/latest.json"; puller; assert_rc 10 "truncated json"
  printf '[]' > "$T/rel/latest.json"; puller; assert_rc 10 "json list"
  printf '{"tag_name": "%s", "draft": false, "prerelease": false, "assets": "x"}' "$TB" > "$T/rel/latest.json"
  puller; assert_rc 10 "assets not a list"
  assert_untouched; assert_eq "$(outbox_reasons)" "verify-failed " "one alert a day"
}

test_hostile_tag_in_json_is_rejected() {
  prime || return
  release "$TB"
  local t
  for t in '../../etc/passwd' "$TB/../x" 'frontend-20261202-1000-BBBBBBB' 'frontend-latest' "$TB
extra" '$(touch pwned)'; do
    python3 -I - "$T/rel/latest.json" "$t" <<'PY'
import json, sys
p, t = sys.argv[1:3]
j = json.load(open(p)); j["tag_name"] = t
json.dump(j, open(p, "w"))
PY
    puller; assert_rc 10 "tag '$(printf '%s' "$t" | tr '\n' '~')'"
  done
  assert_untouched; assert_absent "$T/r/pwned"; assert_absent "$T/pwned"; assert_absent "$T/etc"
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
