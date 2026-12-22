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
trap 'stop_tls; rm -rf "${ALL_TMP[@]}"' EXIT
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
  stop_tls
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
      FRONTEND_API_HOST=api.example.invalid FRONTEND_POSTCHECK=off FRONTEND_TEST_MODE=1 FRONTEND_ARCHIVE_INSPECTOR="$HERE/../frontend-archive.py" "${PEXTRA[@]}" \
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
  assert_eq "$(stat -c %a "$T/r/releases/$TA/index.html")" 444 "file mode (read-only after deploy)"
  assert_eq "$(stat -c %a "$T/r/releases/$TA/static")" 555 "directory mode (read-only after deploy)"
  assert_eq "$(find "$T/r/releases/$TA" -perm /222 | wc -l | tr -d ' ')" 0 "writable entries in the release"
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
  assert_rc 10 "traversal in the middle of a name"; assert_alert_mentions "not clean"; assert_absent "$T/r/evil.txt"; assert_absent "$T/evil.txt"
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
  PEXTRA=(FRONTEND_API_HOST= FRONTEND_ALLOW_NO_API_HOST=1)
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
  mkdir "$T/r/releases/.incoming-ro" && : > "$T/r/releases/.incoming-ro/f" && chmod 444 "$T/r/releases/.incoming-ro/f" && chmod 555 "$T/r/releases/.incoming-ro"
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

# ---- the second review round -------------------------------------------------------------------------------

test_garbage_block_hiding_a_symlink_is_rejected_by_the_listing() {
  # Python's tarfile stops silently at the garbage block and lists a clean prefix; GNU tar keeps scanning
  prime || return
  release "$TB" --evil gap-symlink; puller
  assert_rc 10; assert_untouched; assert_alert_mentions "archive refused"; assert_alert_mentions "magic is not the GNU ustar one"
  assert_absent "$T/r/releases/.incoming-$TB"
}

test_garbage_block_hiding_a_symlink_never_gets_in() {
  # the same archive, judged only by its outcome (each defence layer is proven alone with this case)
  prime || return
  release "$TB" --evil gap-symlink; puller
  assert_rc 10; assert_untouched
  assert_eq "$(find "$T/r" -name leak | wc -l | tr -d ' ')" 0 "leaked symlinks anywhere under the releases directory"
}

test_archive_that_tar_cannot_extract_is_rejected() {
  # the listing is clean (a file ./coll, then ./coll/b) but GNU tar exits 2
  prime || return
  release "$TB" --evil collision; puller
  assert_rc 10; assert_untouched
}

test_pax_sparse_member_is_rejected() {
  prime || return
  release "$TB" --evil pax-sparse; puller
  assert_rc 10; assert_untouched; assert_alert_mentions "a header has the type"
}

test_pax_after_pax_is_rejected() {
  prime || return
  release "$TB" --evil pax-pax; puller
  assert_rc 10; assert_untouched; assert_alert_mentions "a header has the type"
}

test_global_pax_path_is_rejected() {
  prime || return
  release "$TB" --evil pax-global-path; puller
  assert_rc 10; assert_untouched
}

test_names_outside_the_allow_list_are_rejected() {
  prime || return
  release "$TB" --evil space; puller; assert_rc 10 "a space in a name"; assert_untouched; assert_alert_mentions "A-Za-z0-9._@+/-"
  release "$TC" --evil unicode; puller; assert_rc 10 "a non-ASCII name"; assert_untouched
}

test_dotfiles_and_dash_names_are_rejected() {
  prime || return
  release "$TB" --evil dotfile; puller; assert_rc 10 "a dotfile"; assert_untouched; assert_alert_mentions "dot or dash"
  release "$TC" --evil dashname; puller; assert_rc 10 "a name starting with -"; assert_untouched
}

test_unlisted_file_under_static_is_refused() {
  prime || return
  release "$TB" --extra-file static/js/extra.js; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "not in asset-manifest"
}

test_unlisted_top_level_file_is_allowed() {
  prime || return
  release "$TB" --extra-file robots.txt; puller
  assert_rc 0; assert_current "$TB"
}

test_service_worker_is_refused() {
  prime || return
  release "$TB" --extra-file service-worker.js; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "service worker"
}

test_file_over_the_per_file_cap_is_refused() {
  prime || return
  release "$TB" --big-unpacked 60; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "50 MB"
}

test_script_from_another_origin_is_refused() {
  prime || return
  release "$TB" --external-script https://cdn.example.invalid/x.js; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "another origin"
  release "$TC" --external-script //cdn.example.invalid/x.js; puller
  assert_rc 11 "protocol-relative"; assert_untouched
}

test_manifest_entry_that_is_a_directory_is_refused() {
  prime || return
  release "$TB" --manifest-dir-entry; puller
  assert_rc 11; assert_untouched
}

test_unreadable_directory_in_the_archive_is_made_readable() {
  prime || return
  release "$TB" --locked-dir; puller
  assert_rc 0; assert_current "$TB"
  assert_eq "$(stat -c %a "$T/r/releases/$TB/static/locked")" 555 "mode of the formerly locked directory"
  setpriv --reuid=nobody --regid=nogroup --clear-groups cat "$T/r/current/static/locked/asset.js" >/dev/null 2>&1 || fail "another user cannot read the formerly locked file"
}

test_api_host_is_required() {
  prime || return
  release "$TB"; PEXTRA=(FRONTEND_API_HOST=); puller
  assert_rc 1; assert_contains "FRONTEND_API_HOST"; assert_untouched; assert_absent "$T/s/skip-$TB"
  puller pull --dry-run; assert_rc 0 "a dry run may omit it"
  PEXTRA=(FRONTEND_API_HOST= FRONTEND_ALLOW_NO_API_HOST=1); puller; assert_rc 0 "explicit test-mode opt-out"; assert_current "$TB"
}

test_api_host_must_end_at_a_delimiter() {
  prime || return
  release "$TB" --api-host api.example.invalid.evil.example; puller
  assert_rc 11; assert_untouched; assert_alert_mentions "API origin"
}

test_current_that_is_not_a_release_link_is_refused() {
  prime || return
  release "$TB"
  rm "$T/r/current"; ln -s "$T/r/releases/$TA" "$T/r/current"; chown -h fpuller "$T/r/current"   # an absolute target
  puller; assert_rc 17 "absolute symlink"; assert_eq "$(outbox_reasons)" "older-tag " "alerts"; assert_eq "$(release_dirs)" "$TA " "directories"
  rm "$T/r/current"; mkdir "$T/r/current"; chown fpuller "$T/r/current"
  puller; assert_rc 17 "a plain directory"; assert_eq "$(release_dirs)" "$TA " "directories"
}

test_placeholder_allowed_signers_is_a_setup_error() {
  prime || return
  release "$TB"; printf '# frontend release public key: copied from shoonya-tp-studio ops/release/allowed_signers (3.0-7b)\n' > "$T/allowed"
  puller
  assert_rc 1; assert_contains "allowed-signers"; assert_untouched; assert_absent "$T/s/skip-$TB"; assert_eq "$(outbox_count)" 0 "alerts"
}

test_missing_tool_is_a_setup_error() {
  prime || return
  release "$TB"
  mkdir "$T/bin"; local f
  for f in /usr/bin/*; do [ "${f##*/}" = ssh-keygen ] || ln -s "$f" "$T/bin/${f##*/}"; done
  PEXTRA=(FRONTEND_TEST_PATH="$T/bin"); puller
  assert_rc 1; assert_contains "ssh-keygen"; assert_untouched; assert_absent "$T/s/skip-$TB"
}

test_download_blips_do_not_count_toward_the_checksum_limit() {
  prime || return
  PEXTRA=(FRONTEND_MAX_FAILURES=2)
  release "$TB" --truncate
  puller; assert_rc 15; puller; assert_rc 15; puller; assert_rc 15
  release "$TB" --tamper
  puller; assert_rc 15 "first checksum mismatch"; assert_eq "$(outbox_count)" 0 "alerts"; assert_absent "$T/s/skip-$TB"
  puller; assert_rc 10 "second checksum mismatch reaches the limit"
}

test_state_files_are_private() {
  prime || return
  release "$TB" --key "$KEYS/k2"; puller; assert_rc 10
  assert_eq "$(stat -c %a "$T/s/outbox")" 700 "outbox mode"
  assert_eq "$(stat -c %a "$T/s/puller.lock")" 600 "lock mode"
  assert_eq "$(stat -c %a "$T/s/history")" 600 "history mode"
  assert_eq "$(stat -c %a "$T/s/skip-$TB")" 600 "skip marker mode"
  assert_eq "$(find "$T/s/outbox" -name '*.msg' -perm /077 | wc -l | tr -d ' ')" 0 "outbox files readable by others"
}

test_leftover_read_only_release_directory_is_replaced() {
  prime || return
  mkdir -p "$T/r/releases/$TB/static" && : > "$T/r/releases/$TB/static/old.js"
  chmod 444 "$T/r/releases/$TB/static/old.js"; chmod 555 "$T/r/releases/$TB/static" "$T/r/releases/$TB"; chown -R fpuller "$T/r/releases/$TB"
  release "$TB"; puller
  assert_rc 0; assert_current "$TB"; assert_absent "$T/r/releases/$TB/static/old.js"
}

test_swap_keeps_current_resolvable() {
  # a reader hammers current/index.html while eight releases are switched in one after another
  release frontend-20261201-1000-aaaaaa1; puller; assert_rc 0 "first deploy"
  local stop="$T/stop" log="$T/reader.log" i
  python3 -I -c '
import os, sys, time
path, stop, log = sys.argv[1:4]
ok = bad = 0
while not os.path.exists(stop):
    try: os.stat(path); ok += 1
    except OSError: bad += 1
open(log, "w").write("%d %d\n" % (ok, bad))
' "$T/r/current/index.html" "$stop" "$log" &
  local reader=$!
  for i in 2 3 4 5 6 7 8 9; do
    release "frontend-2026120$i-1000-aaaaaa$i"; puller; assert_rc 0 "deploy $i"
  done
  : > "$stop"; wait "$reader"
  read -r ok bad < "$log"
  [ "${bad:-1}" = 0 ] || fail "current/index.html did not resolve $bad times during the swaps ($ok good reads)"
  [ "${ok:-0}" -gt 1000 ] || fail "the reader made only ${ok:-0} reads"
}

test_url_under_the_prefix_with_another_tag_is_rejected() {
  prime || return
  release "$TB"; cp -R "$T/rel/download/$TB" "$T/rel/download/$TC"; chmod -R a+rX "$T/rel"
  python3 -I - "$T/rel/latest.json" "$TB" "$TC" "$T/rel/download/" <<'PY'
import json, sys
p, tb, tc, prefix = sys.argv[1:5]
j = json.load(open(p))
for a in j["assets"]:
    a["browser_download_url"] = "file://" + prefix + tc + "/" + a["name"]   # a real file, but another tag's directory
json.dump(j, open(p, "w"))
PY
  puller
  assert_rc 10; assert_untouched
}

test_test_hooks_are_ignored_without_test_mode() {
  prime || return
  release "$TB"
  # without FRONTEND_TEST_MODE=1 the file:// API and prefix are ignored and the real GitHub URL is used; a dead proxy keeps it offline
  PEXTRA=(FRONTEND_TEST_MODE= https_proxy=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9); puller
  assert_rc 15; assert_untouched
}

test_tar_options_from_the_environment_are_ignored() {
  prime || return
  release "$TB"; PEXTRA=(TAR_OPTIONS=--exclude=index.html); puller
  assert_rc 0; assert_current "$TB"; assert_exists "$T/r/releases/$TB/index.html"
}

test_path_is_fixed() {
  prime || return
  release "$TB"; mkdir "$T/evil"
  printf '#!/bin/sh\ntouch "%s/pwned"\nexit 0\n' "$T" > "$T/evil/tar"; chmod 755 "$T/evil/tar"
  PEXTRA=(PATH="$T/evil:$PATH"); puller
  assert_rc 0; assert_current "$TB"; assert_absent "$T/pwned"
}

test_log_output_has_no_control_characters() {
  prime || return
  PEXTRA=(FRONTEND_PULLER_API="file://$T/rel/x$(printf '\033')[31my"); puller
  assert_rc 15
  case "$OUT" in *$'\033'*) fail "the output contains an ESC byte" ;; esac
}

test_a_failing_alert_still_skips_the_tag_and_keeps_the_exit_code() {
  prime || return
  release "$TB" --key "$KEYS/k2"
  PEXTRA=(FRONTEND_NOW=garbage); puller
  assert_rc 10; assert_exists "$T/s/skip-$TB"; assert_untouched
}

# ---- the vendored inspector and the reviewer's corpus ---------------------------------------------------------

# The archive inspector is the frontend's scripts/release/archive.py, copied byte for byte. Its sha256 is pinned here,
# in frontend-puller.sh (INSPECTOR_SHA256) and in the PR text; the frontend's own test pins the same value.
PINNED_INSPECTOR_SHA256=bfa94e9f3766535ac35b8341bdd3321c45cdacbe0cb4c0f328183aa6fb21f781

test_vendored_inspector_matches_the_pinned_hash() {
  assert_eq "$(sha256sum "$HERE/../frontend-archive.py" | cut -d' ' -f1)" "$PINNED_INSPECTOR_SHA256" "sha256 of deploy/linode/frontend-archive.py"
  grep -q "^INSPECTOR_SHA256=$PINNED_INSPECTOR_SHA256 " "$PULLER_SCRIPT" || fail "the puller pins another hash than this test"
}

test_a_modified_inspector_is_refused_as_a_setup_error() {
  prime || return
  release "$TB"
  { cat "$HERE/../frontend-archive.py"; printf '# changed\n'; } > "$T/inspector.py"; chmod 644 "$T/inspector.py"
  PEXTRA=(FRONTEND_ARCHIVE_INSPECTOR="$T/inspector.py"); puller
  assert_rc 1; assert_contains "pinned version"; assert_untouched; assert_absent "$T/s/skip-$TB"
  PEXTRA=(FRONTEND_ARCHIVE_INSPECTOR="$T/nothing.py"); puller
  assert_rc 1 "a missing inspector"
}

# Every archive of the security review's corpus goes through the puller as a signed release. Hostile ones must end in
# exit 10 (verification refused). The ones the inspector and the name rules accept still never deploy: the corpus
# builds hold only an index.html, so they stop at the smoke check (exit 11) and the live site stays as it was.
# Valid archives (reach the smoke check; the inspector also refuses the non-canonical forms 43, 49, 51 and 73, which a
# real tar never writes):
CORPUS_PASS_LISTING=" 000-baseline 08b-gzip-trailing-zeros 17-case-collision 30b-exec-bit 45-dir-0700 53-gzip-ok-baseline-copy 81-second-gzip-zeros "
test_corpus_of_hostile_archives() {
  prime || return
  "$HERE/corpus/make-corpus.sh" "$T/corpus" >"$T/corpus.log" 2>&1 || { fail "corpus generation failed: $(tail -n 3 "$T/corpus.log")"; return; }
  local f name n=0 want tag
  for f in "$T"/corpus/arch*/*.tar.gz; do
    name=$(basename "$f" .tar.gz); n=$((n + 1))
    tag=$(printf 'frontend-20261202-1000-%07x' "$n")
    release "$tag" --archive "$f" || continue
    puller
    case "$CORPUS_PASS_LISTING" in *" $name "*) want=11 ;; *) want=10 ;; esac
    if [ -n "${CORPUS_PRINT:-}" ]; then echo "CORPUS $RC $name"; continue; fi
    [ "$RC" = "$want" ] || fail "corpus $name: expected exit $want, got $RC ($(printf '%s' "$OUT" | tail -n 1 | cut -c1-120))"
    assert_current "$TA"
  done
  [ "$n" -ge 76 ] || fail "the corpus holds only $n archives"
  assert_eq "$(release_dirs)" "$TA " "directories under releases/"
}

# ---- 3.0-8a2: rollback, unskip, status, list ----------------------------------------------------------------

TD=frontend-20261204-1000-ddddddd
TE=frontend-20261205-1000-eeeeeee
ZERO=frontend-00000000-0000-0000000   # the pre-puller build the server install migrates in (no recorded digest)

# deploy <tag> [maker options]: make the release, run the puller, expect it to become current
deploy() { local tag=$1; shift; release "$tag" "$@" || return 1; puller; assert_rc 0 "deploy $tag"; assert_current "$tag"; }
HOLDER=""
hold_lock() {
  mkfifo "$T/hold"; chmod 666 "$T/hold"
  setpriv --reuid=fpuller --regid=fpuller --clear-groups bash -c 'exec 9>"$1"; flock -n 9 || exit 1; read -r -t 30 _ <>"$2"' _ "$T/s/puller.lock" "$T/hold" &
  HOLDER=$!; sleep 1
}
drop_lock() { kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null; HOLDER=""; }
as_fp() { setpriv --reuid=fpuller --regid=fpuller --clear-groups "$@"; }   # what a compromised puller could do itself
skip_files() { find "$T/s" -maxdepth 1 -name 'skip-*' | sed "s|$T/s/skip-||" | sort | tr '\n' ' '; }
history_text() { tr '\n' ' ' < "$T/s/history" 2>/dev/null; }

test_rollback_switches_to_previous_and_skips_bad_tag() {
  prime || return
  deploy "$TB" || return
  puller rollback
  assert_rc 0; assert_contains "rolled back to $TA"; assert_current "$TA"
  assert_eq "$(snap)" "$BASE_SNAP" "served index.html is the old build again"
  assert_eq "$(skip_files)" "$TB " "skip markers"
  assert_eq "$(outbox_reasons)" "manual-rollback " "alerts"
  assert_eq "$(history_text)" "$TA $TB $TA " "history"
  puller; assert_rc 0 "a pull of the same latest"; assert_contains "skipping $TB"; assert_current "$TA"
  assert_eq "$(snap)" "$BASE_SNAP" "served index.html after the next pull"
}

test_rollback_to_named_tag() {
  prime || return
  deploy "$TB" || return; deploy "$TC" || return
  puller rollback "$TA"
  assert_rc 0; assert_current "$TA"; assert_eq "$(skip_files)" "$TC " "only the tag that was live is skipped"
  # a tag that is not under releases/, a malformed tag, and the live one are all refused without a change
  puller rollback frontend-20260101-0000-0000000; assert_rc 2 "missing tag"; assert_current "$TA"
  puller rollback '../../x'; assert_rc 2 "malformed tag"
  puller rollback "$TA"; assert_rc 2 "already live"; assert_contains "already"
  puller rollback "$TC"; assert_rc 2 "a skipped tag"; assert_contains "skipped"
  assert_current "$TA"; assert_eq "$(skip_files)" "$TC " "skip markers after the refusals"
  puller rollback "$TA" extra; assert_rc 2 "too many arguments"
}

test_rollback_without_a_previous_release_is_refused() {
  prime || return
  puller rollback; assert_rc 2; assert_contains "no earlier release"; assert_current "$TA"; assert_eq "$(skip_files)" "" "skip markers"
  rm -f "$T/r/current"; puller rollback; assert_rc 2 "no current at all"
}

test_default_rollback_walks_past_missing_and_skipped_releases() {
  prime || return
  deploy "$TB" || return; deploy "$TC" || return
  find "$T/r/releases/$TB" -type d -exec chmod u+w {} \;; rm -rf "${T:?}/r/releases/$TB"       # pruned by hand (directories only: the files are shared)
  puller rollback; assert_rc 0; assert_current "$TA"
  assert_eq "$(skip_files)" "$TC " "skip markers"
}

test_rollback_refuses_a_poisoned_or_unknown_target() {
  prime || return
  deploy "$TB" || return; deploy "$TC" || return
  local rel=$T/r/releases
  refused() { assert_rc 2 "$1"; assert_current "$TC"; assert_eq "$(skip_files)" "" "skip markers after: $1"; assert_eq "$(outbox_count)" 0 "alerts after: $1"; }
  # 1. a directory nobody deployed (planted)
  cp -a "$rel/$TB" "$rel/$TD"; puller rollback "$TD"; refused "planted directory"; assert_contains "not a release this puller deployed"
  # 2. a file changed after the deploy
  chmod u+w "$rel/$TA/static/js" "$rel/$TA/static/js/lazy1.chunk.js"; printf 'x' >> "$rel/$TA/static/js/lazy1.chunk.js"
  puller rollback "$TA"; refused "modified file"; assert_contains "changed since"
  # 3. a recorded digest that is missing (only the pre-puller build may lack one)
  mv "$T/s/digest-$TB" "$T/s/digest-$TB.saved"; puller rollback "$TB"; refused "missing digest"; assert_contains "digest"
  mv "$T/s/digest-$TB.saved" "$T/s/digest-$TB"
  # 4. a symlink inside the release (at the top, where neither the digest nor the smoke checks look)
  chmod u+w "$rel/$TB"; as_fp ln -s /etc/hostname "$rel/$TB/link"; chmod a-w "$rel/$TB"
  puller rollback "$TB"; refused "symlink inside"; chmod u+w "$rel/$TB"; rm -f "$rel/$TB/link"; chmod a-w "$rel/$TB"
  # 5. the release directory replaced by a symlink to a copy elsewhere
  mkdir "$T/elsewhere"; cp -a "$rel/$TB/." "$T/elsewhere/"; mv "$rel/$TB" "$T/orig-$TB"; as_fp ln -s "$T/elsewhere" "$rel/$TB"
  puller rollback "$TB"; refused "directory replaced by a symlink"; rm -f "$rel/$TB"; mv "$T/orig-$TB" "$rel/$TB"
  # 6. a directory owned by somebody else
  chown -R root "$rel/$TB"; puller rollback "$TB"; refused "foreign owner"; chown -R fpuller "$rel/$TB"
  # the untouched previous release is still accepted afterwards
  puller rollback; assert_rc 0 "the intact previous release"; assert_current "$TB"
}

test_rollback_checks_the_api_host_again() {
  prime || return
  deploy "$TB" || return
  PEXTRA=(FRONTEND_API_HOST=other.invalid); puller rollback "$TA"
  assert_rc 2; assert_contains "API origin"; assert_current "$TB"; assert_eq "$(skip_files)" "" "skip markers"
  PEXTRA=(FRONTEND_API_HOST=); puller rollback "$TA"; assert_rc 1 "the host is required"; assert_current "$TB"
}

test_rollback_accepts_the_pre_puller_build_without_a_digest() {
  prime || return
  cp -a "$T/r/releases/$TA" "$T/r/releases/$ZERO"; chown -R fpuller "$T/r/releases/$ZERO"
  printf '%s\n%s\n' "$ZERO" "$TA" > "$T/s/history"; chown fpuller "$T/s/history"
  deploy "$TB" || return
  PEXTRA=(FRONTEND_ALLOW_PREPULLER_ROLLBACK=1); puller rollback "$ZERO"; assert_rc 0; assert_current "$ZERO"
  # its smoke checks still apply: an unlisted file under static/ and no carried-forward record is refused
  puller unskip "$TB"; deploy "$TC" || return
  chmod u+w "$T/r/releases/$ZERO/static/js"; printf 'x' > "$T/r/releases/$ZERO/static/js/extra.js"; chown fpuller "$T/r/releases/$ZERO/static/js/extra.js"
  PEXTRA=(FRONTEND_ALLOW_PREPULLER_ROLLBACK=1); puller rollback "$ZERO"; assert_rc 2; assert_contains "not in asset-manifest"; assert_current "$TC"
}

test_unskip_redeploys_next_run() {
  prime || return
  deploy "$TB" || return
  puller rollback; assert_rc 0
  puller; assert_rc 0; assert_current "$TA"
  printf '2\n' > "$T/s/failures-$TB"; printf '1\n' > "$T/s/checksum-failures-$TB"; : > "$T/s/alerted-$TB-verify-failed"
  chown fpuller "$T/s"/failures-* "$T/s"/checksum-failures-* "$T/s"/alerted-*
  puller unskip "$TB"; assert_rc 0; assert_contains "unskipped $TB"
  assert_absent "$T/s/skip-$TB"; assert_absent "$T/s/failures-$TB"; assert_absent "$T/s/checksum-failures-$TB"; assert_absent "$T/s/alerted-$TB-verify-failed"
  puller; assert_rc 0 "the next run"; assert_contains "deployed $TB"; assert_current "$TB"
}

test_unskip_refuses_bad_input() {
  prime || return
  puller unskip "$TB"; assert_rc 2 "no skip marker"
  puller unskip '../x'; assert_rc 2 "malformed tag"
  puller unskip; assert_rc 2 "no tag"
  puller unskip "$TB" "$TC"; assert_rc 2 "two tags"
  : > "$T/s/skip-$TB"; mkdir "$T/s/skip-d"; chown -R fpuller "$T/s/skip-$TB" "$T/s/skip-d"
  puller unskip "$(printf '%s\n%s' "$TB" "$TC")"; assert_rc 2 "tag with a newline"; assert_exists "$T/s/skip-$TB"
  puller unskip "d/../skip-$TB"; assert_rc 2 "a path that resolves to a real marker"; assert_exists "$T/s/skip-$TB"
}

test_rollback_and_unskip_exit_13_while_the_lock_is_held() {
  prime || return
  deploy "$TB" || return
  : > "$T/s/skip-$TC"; chown fpuller "$T/s/skip-$TC"
  hold_lock
  puller rollback; assert_rc 13 "rollback"; assert_current "$TB"
  puller unskip "$TC"; assert_rc 13 "unskip"; assert_exists "$T/s/skip-$TC"
  drop_lock
  puller rollback; assert_rc 0 "after the lock is released"; assert_current "$TA"
}

test_newer_release_after_rollback_deploys() {
  prime || return
  deploy "$TB" || return
  puller rollback; assert_rc 0; assert_current "$TA"
  deploy "$TC" || return
  assert_eq "$(skip_files)" "$TB " "the old skip marker stays"
  assert_eq "$(history_text)" "$TA $TB $TA $TC " "history"
}

test_a_skipped_release_never_blocks_a_later_one() {
  # skip is per tag: a refused release does not stop the next valid release from deploying
  prime || return
  release "$TB" --key "$KEYS/k2"; puller; assert_rc 10; assert_current "$TA"
  deploy "$TC" || return
  assert_eq "$(skip_files)" "$TB " "skip markers"
}

test_status_and_list_are_read_only() {
  prime || return
  deploy "$TB" || return
  puller rollback; assert_rc 0
  chown -R fpuller "$T/s"
  local before after
  hold_lock   # neither command takes the lock
  before=$(find "$T/s" "$T/r" -printf '%p %T@ %s %m\n' | sort)
  puller status
  assert_rc 0; assert_contains "current: $TA"; assert_contains "last-success:"; assert_contains "skips: $TB"
  assert_contains "unsent alerts: 1"; assert_contains "api host check: on"; assert_contains "post-swap check: OFF"
  case "$OUT" in *example.invalid*|*"$T"*) fail "status prints a host name or a path: $OUT" ;; esac
  puller list
  assert_rc 0; assert_contains "* $TA"; assert_contains "  $TB [skipped]"
  drop_lock
  after=$(find "$T/s" "$T/r" -printf '%p %T@ %s %m\n' | sort)
  [ "$before" = "$after" ] || fail "status or list changed a file: $(diff <(printf '%s' "$before") <(printf '%s' "$after") | head -n 4 | tr '\n' '|')"
}

test_status_without_state_creates_nothing() {
  PEXTRA=(FRONTEND_STATE_DIR="$T/nostate" FRONTEND_RELEASES_DIR="$T/noreleases")
  puller status; assert_rc 0; assert_contains "current: none"; assert_contains "last-success: never"
  puller list; assert_rc 0
  assert_absent "$T/nostate"; assert_absent "$T/noreleases"
}

test_status_ignores_hostile_marker_names() {
  prime || return
  : > "$T/s/skip-$TB"; : > "$T/s/skip-evil\$(touch pwned)name"; : > "$T/s/skip-$(printf 'esc\033[31mx')"
  chown -R fpuller "$T/s"
  puller status; assert_rc 0; assert_contains "skips: $TB"; assert_contains "ignored markers: 2"
  case "$OUT" in *$'\033'*|*pwned*) fail "status echoed a hostile marker name" ;; esac
  assert_absent "$T/s/pwned"
}

test_every_command_refuses_root() {
  local c
  for c in pull status list rollback unskip prune crash-alert adopt bogus; do
    OUT=$(env -i PATH="$PATH" HOME="$T/home" FRONTEND_RELEASES_DIR="$T/r" FRONTEND_STATE_DIR="$T/s2" FRONTEND_API_HOST=api.example.invalid \
        bash "$PULLER_SCRIPT" "$c" 2>&1); RC=$?
    assert_rc 2 "$c as root"
  done
  assert_absent "$T/s2"
}

test_unknown_command_and_extra_arguments_are_usage_errors() {
  puller bogus; assert_rc 2
  puller status extra; assert_rc 2 "status with an argument"
  puller list extra; assert_rc 2 "list with an argument"
  puller crash-alert extra; assert_rc 2 "crash-alert with an argument"
  puller adopt extra; assert_rc 2 "adopt with an argument"
  puller pull --bogus; assert_rc 2 "pull with an unknown flag"
}

# ---- 3.0-8a2: carry-forward and retention -----------------------------------------------------------------------

tagn() { printf 'frontend-2026120%s-1000-aaaaaa%s' "$1" "$1"; }
inode() { stat -c %i "$1"; }

test_only_previous_manifest_chunks_are_carried_forward() {
  deploy "$TA" --chunk-prefix a || return
  deploy "$TB" --chunk-prefix b || return
  deploy "$TC" --chunk-prefix c || return
  local js=$T/r/releases
  assert_exists "$js/$TC/static/js/c1.chunk.js"; assert_exists "$js/$TC/static/js/c2.chunk.js"
  assert_exists "$js/$TC/static/js/b1.chunk.js"; assert_exists "$js/$TC/static/js/b2.chunk.js"
  assert_absent "$js/$TC/static/js/a1.chunk.js"; assert_absent "$js/$TC/static/js/a2.chunk.js"
  assert_eq "$(inode "$js/$TC/static/js/b1.chunk.js")" "$(inode "$js/$TB/static/js/b1.chunk.js")" "b1 is a hard link of the previous release's file"
  assert_eq "$(stat -c %a "$js/$TC/static/js/b1.chunk.js")" 444 "mode of a carried file"
  assert_eq "$(sort "$T/s/carried-$TC" | grep -c 'static/js/b[12].chunk.js')" 2 "carried record"
  assert_eq "$(grep -c -e index.html -e a1.chunk -e c1.chunk "$T/s/carried-$TC")" 0 "the record names only carried files"
  assert_eq "$(find "$js/$TC" -perm /222 | wc -l | tr -d ' ')" 0 "writable entries in the release"
}

test_carry_forward_never_overwrites_the_new_build() {
  deploy "$TA" --chunk-prefix x || return
  deploy "$TB" --chunk-prefix x || return
  local js=$T/r/releases
  grep -q "of $TB" "$js/$TB/static/js/x1.chunk.js" || fail "the new build's own chunk was replaced"
  [ "$(inode "$js/$TB/static/js/x1.chunk.js")" != "$(inode "$js/$TA/static/js/x1.chunk.js")" ] || fail "the new build's chunk is a link to the old one"
  assert_eq "$(grep -c x1.chunk "$T/s/carried-$TB")" 0 "carried record"
}

test_carry_forward_ignores_unsafe_manifest_paths() {
  deploy "$TA" || return
  local js=$T/r/releases
  chmod u+w "$js/$TA/static" "$js/$TA/static/js"
  as_fp ln -s /etc/hostname "$js/$TA/static/js/lnk"; as_fp ln -s /etc "$js/$TA/static/evildir"
  python3 -I - "$js/$TA/asset-manifest.json" <<'PY'
import json, sys
files = {
    "ok": "/static/js/lazy1.chunk.js",
    "up": "/static/../../x", "abs": "/etc/hostname", "norslash": "static/js/lazy2.chunk.js", "dir": "/static/js",
    "link": "/static/js/lnk", "dslash": "/static//js/lazy2.chunk.js", "dots": "/static/js/../../index.html",
    "chain": "/static/evildir/hostname", "space": "/static/ok bad.js", "num": 5, "dot": "/static/./js/lazy2.chunk.js", "nl": "/static/js/lazy2.chunk.js\n",
}
open(sys.argv[1], "w").write(json.dumps({"files": files}))
PY
  deploy "$TB" --chunk-prefix b || return
  assert_exists "$js/$TB/static/js/lazy1.chunk.js"
  assert_absent "$js/$TB/static/js/lazy2.chunk.js"; assert_absent "$js/$TB/static/js/lnk"; assert_absent "$js/x"; assert_absent "$T/r/x"
  assert_absent "$js/$TB/static/evildir"
  assert_eq "$(tr '\n' ' ' < "$T/s/carried-$TB")" "static/js/lazy1.chunk.js " "carried record"
}

test_carry_forward_survives_a_garbage_manifest() {
  deploy "$TA" || return
  printf 'not json {' > "$T/r/releases/$TA/asset-manifest.json"
  deploy "$TB" --chunk-prefix b || return
  assert_absent "$T/r/releases/$TB/static/js/lazy1.chunk.js"
  assert_eq "$(wc -c < "$T/s/carried-$TB" | tr -d ' ')" 0 "carried record"
}

test_rollback_target_with_carried_chunks_passes_its_smoke_checks() {
  prime || return
  deploy "$TB" --chunk-prefix b || return; deploy "$TC" --chunk-prefix c || return
  assert_exists "$T/r/releases/$TB/static/js/lazy1.chunk.js"   # carried from the first release
  puller rollback "$TB"; assert_rc 0; assert_current "$TB"
}

test_retention_keeps_five_and_keep_markers() {
  local i
  : > "$T/s/keep-$(tagn 1)"; chown fpuller "$T/s/keep-$(tagn 1)"
  for i in 1 2 3 4 5 6 7; do deploy "$(tagn $i)" || return; done
  assert_eq "$(release_dirs)" "$(tagn 1) $(tagn 3) $(tagn 4) $(tagn 5) $(tagn 6) $(tagn 7) " "directories under releases/"
  assert_current "$(tagn 7)"
  assert_absent "$T/s/digest-$(tagn 2)"; assert_absent "$T/s/carried-$(tagn 2)"
  assert_exists "$T/s/digest-$(tagn 1)"; assert_exists "$T/s/digest-$(tagn 7)"
}

test_retention_removes_read_only_releases_without_reopening_shared_files() {
  PEXTRA=(FRONTEND_KEEP=1)
  deploy "$TA" --chunk-prefix a || return
  deploy "$TB" --chunk-prefix b || return   # carries a1/a2 from the first release (hard links)
  deploy "$TC" --chunk-prefix c || return   # the first release is now pruned: only the live and the previous one stay
  assert_eq "$(release_dirs)" "$TB $TC " "directories under releases/"
  assert_exists "$T/r/releases/$TB/static/js/a1.chunk.js"
  assert_eq "$(stat -c %a "$T/r/releases/$TB/static/js/a1.chunk.js")" 444 "mode of a file shared with a deleted release"
  assert_eq "$(stat -c %a "$T/r/releases/$TB/static/js")" 555 "mode of a kept directory"
  grep -q "chunk 1 of $TA" "$T/r/releases/$TB/static/js/a1.chunk.js" || fail "the shared file lost its content"
}

test_prune_never_deletes_current_or_previous() {
  local i
  for i in 1 2 3 4; do deploy "$(tagn $i)" || return; done
  puller rollback "$(tagn 2)"; assert_rc 0; assert_current "$(tagn 2)"
  PEXTRA=(FRONTEND_KEEP=1); puller prune
  assert_rc 0; assert_contains "removed $(tagn 1)"; assert_contains "removed $(tagn 4)"
  # kept: the live release (2), the newest release that is not skipped (3, also the previous one), nothing else
  assert_eq "$(release_dirs)" "$(tagn 2) $(tagn 3) " "directories under releases/"
  assert_current "$(tagn 2)"
  assert_exists "$T/s/skip-$(tagn 4)"   # the marker outlives the directory
  assert_absent "$T/s/digest-$(tagn 1)"; assert_absent "$T/s/digest-$(tagn 4)"
}

test_prune_ignores_foreign_names_and_symlinks() {
  deploy "$TA" || return; deploy "$TB" || return
  local old=frontend-20260101-0000-0000000
  mkdir "$T/outside"; : > "$T/outside/precious"; ln -s "$T/outside" "$T/r/releases/$old"
  mkdir "$T/r/releases/0notes"; : > "$T/r/releases/0readme"; : > "$T/r/releases/frontend-20260102-0000-0000000"
  chown -R fpuller "$T/outside" "$T/r/releases/0notes" "$T/r/releases/0readme" "$T/r/releases/frontend-20260102-0000-0000000"
  PEXTRA=(FRONTEND_KEEP=1); puller prune; assert_rc 0
  assert_exists "$T/outside/precious"; assert_exists "$T/r/releases/$old"; assert_exists "$T/r/releases/0notes"
  assert_exists "$T/r/releases/0readme"; assert_exists "$T/r/releases/frontend-20260102-0000-0000000"
  assert_current "$TB"
}

test_prune_refuses_without_a_live_release() {
  deploy "$TA" || return; deploy "$TB" || return
  rm -f "$T/r/current"
  puller prune; assert_rc 2; assert_eq "$(release_dirs)" "$TA $TB " "directories under releases/"
  ln -s "$T/r/releases/$TA" "$T/r/current"; chown -h fpuller "$T/r/current"   # an absolute link is not a release link
  PEXTRA=(FRONTEND_KEEP=1); puller prune; assert_rc 2; assert_eq "$(release_dirs)" "$TA $TB " "directories under releases/"
}

test_keep_must_be_a_positive_number() {
  deploy "$TA" || return; deploy "$TB" || return
  local v
  for v in 0 abc -1; do PEXTRA=(FRONTEND_KEEP="$v"); puller prune; assert_rc 2 "FRONTEND_KEEP=$v"; done
  assert_eq "$(release_dirs)" "$TA $TB " "directories under releases/"
}

test_history_stays_bounded() {
  deploy "$TA" || return
  local i; for i in $(seq 1 300); do printf '%s\n' "$TA"; done > "$T/s/history"; chown fpuller "$T/s/history"
  puller prune; assert_rc 0
  assert_eq "$(wc -l < "$T/s/history" | tr -d ' ')" 200 "history lines"
}

# ---- 3.0-8a2: the post-swap check ---------------------------------------------------------------------------

# The check asks the web server (Caddy, in production) for the index and the main bundle and compares them with the
# files of the release that was just switched in. In most cases here the "web server" is a script that serves
# whatever `current` points at (so the check only passes when it runs AFTER the switch); two cases use a real
# local HTTPS server on the loopback port 443.
post_env() { PEXTRA=(FRONTEND_APP_HOST=app.example.invalid FRONTEND_POSTCHECK=on FRONTEND_CHECK_SLEEP=0 "$@"); }
write_check() {   # write_check good|bad|fail: the stand-in for the web server
  local kind=$1
  {
    printf '#!/bin/bash\necho "$1" >> "%s/calls"\n' "$T"
    case "$kind" in
      good) printf 'p=$1; [ "$p" = / ] && p=/index.html\ncat "%s/r/current$p"\n' "$T" ;;
      bad) printf 'echo "<html>some other page</html>"\n' ;;
      main-bad) printf 'p=$1; if [ "$p" = / ]; then cat "%s/r/current/index.html"; else echo "console.log(1)"; fi\n' "$T" ;;
      fail) printf 'exit 7\n' ;;
      flaky) printf 'n=$(wc -l < "%s/calls"); [ "$n" -gt 2 ] || exit 7\np=$1; [ "$p" = / ] && p=/index.html\ncat "%s/r/current$p"\n' "$T" "$T" ;;
    esac
  } > "$T/check.sh"
  chmod 755 "$T/check.sh"; : > "$T/calls"; chmod 666 "$T/calls"
  post_env FRONTEND_HTTP_CHECK_CMD="$T/check.sh"
}
calls() { wc -l < "$T/calls" | tr -d ' '; }

test_post_swap_check_passes_when_the_new_build_is_served_through_current() {
  prime || return
  release "$TB"; write_check good; puller
  assert_rc 0; assert_current "$TB"; assert_contains "post-swap check passed"
  assert_eq "$(calls)" 2 "requests (index and main bundle)"
}

test_post_swap_http_failure_rolls_back() {
  prime || return
  release "$TB"; write_check bad; puller
  assert_rc 12; assert_current "$TA"; assert_eq "$(snap)" "$BASE_SNAP" "served index.html"
  assert_exists "$T/s/skip-$TB"; assert_eq "$(outbox_reasons)" "rolled-back-after-check " "alerts"
  assert_alert_mentions "$TB"
  assert_eq "$(history_text)" "$TA $TB $TA " "history"
  assert_eq "$(find "$T/r" -maxdepth 1 -name 'current.new.*' | wc -l | tr -d ' ')" 0 "link leftovers"
  puller; assert_rc 0 "the next run skips it"; assert_contains "skipping $TB"
}

test_post_swap_check_also_compares_the_main_bundle() {
  prime || return
  release "$TB"; write_check main-bad; puller
  assert_rc 12; assert_current "$TA"; assert_eq "$(outbox_reasons)" "rolled-back-after-check " "alerts"
}

test_post_swap_check_retries_before_it_rolls_back() {
  prime || return
  release "$TB"; write_check flaky; puller
  assert_rc 0 "two failed requests, then the web server answers"; assert_current "$TB"
  release "$TC"; write_check fail; puller
  assert_rc 12; assert_current "$TB"; assert_eq "$(calls)" 3 "attempts"
}

test_post_swap_check_switched_off_is_skipped_with_a_log_line() {
  prime || return
  release "$TB"; write_check bad; PEXTRA+=(FRONTEND_APP_HOST= FRONTEND_POSTCHECK=off); puller
  assert_rc 0; assert_current "$TB"; assert_contains "post-swap check skipped"; assert_eq "$(calls)" 0 "requests"
}

test_post_swap_failure_on_a_first_install_leaves_no_current() {
  release "$TA"; write_check bad; puller
  assert_rc 12; assert_current none; assert_exists "$T/s/skip-$TA"; assert_eq "$(outbox_reasons)" "rolled-back-after-check " "alerts"
}

test_app_host_must_be_a_host_name() {
  local v
  for v in 'a:1' 'a@b' 'a/b' 'a b' '-x' 'a?b' 'a#b' '[::1]' 'a.b:443' "$(printf 'a\nb')"; do
    PEXTRA=(FRONTEND_APP_HOST="$v"); puller status; assert_rc 2 "app host '$(printf '%s' "$v" | tr '\n' '~')'"
  done
  PEXTRA=(FRONTEND_APP_HOST=app.example.invalid); puller status; assert_rc 0 "a plain host name"
}

TLSPID=""
stop_tls() { if [ -n "$TLSPID" ]; then kill "$TLSPID" 2>/dev/null; wait "$TLSPID" 2>/dev/null; TLSPID=""; fi; }
start_tls() {   # a real HTTPS server on the loopback port 443 for app.example.invalid, serving what `current` points at
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$T/tls.key" -out "$T/tls.pem" -days 2 \
    -subj /CN=app.example.invalid -addext subjectAltName=DNS:app.example.invalid >/dev/null 2>&1 || { fail "openssl could not make the test certificate"; return 1; }
  cat > "$T/srv.py" <<'PY'
import http.server, os, ssl, sys
root, cert, key, modefile, logfile = sys.argv[1:6]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        mode = open(modefile).read().strip()
        with open(logfile, 'a') as f:
            f.write('%s|%s|%s\n' % (self.path, self.headers.get('Host'), self.headers.get('Cache-Control')))
        path, _, query = self.path.partition('?')
        if mode == 'redirect' and query != 'r=1':   # the redirect leads back to this very server, where the page is right
            self.send_response(302); self.send_header('Location', 'https://app.example.invalid' + path + '?r=1'); self.end_headers(); return
        if mode == 'bad':
            body = b'<html>some other page</html>'
        else:
            p = 'index.html' if path in ('/', '') else path.lstrip('/')
            try: body = open(os.path.join(root, p), 'rb').read()
            except OSError: self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
srv = http.server.HTTPServer(('127.0.0.1', 443), H)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(cert, key)
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
srv.serve_forever()
PY
  echo good > "$T/mode"; : > "$T/req.log"
  python3 -I "$T/srv.py" "$T/r/current" "$T/tls.pem" "$T/tls.key" "$T/mode" "$T/req.log" &
  TLSPID=$!
  local i
  for i in $(seq 1 50); do
    python3 -I -c 'import socket; socket.create_connection(("127.0.0.1", 443), 1).close()' 2>/dev/null && return 0
    sleep 0.1
  done
  fail "the test HTTPS server did not start"; return 1
}

test_post_swap_builtin_check_asks_only_the_local_web_server() {
  prime || return
  start_tls || return
  # a dead proxy in the environment and in the curl config must not matter: the request goes straight to the loopback
  printf 'proxy = "http://127.0.0.1:9"\n' > "$T/home/.curlrc"
  post_env FRONTEND_HTTP_CHECK_CACERT="$T/tls.pem" https_proxy=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9
  release "$TB"; puller
  assert_rc 0 "a matching page"; assert_current "$TB"
  assert_eq "$(head -n 1 "$T/req.log")" "/|app.example.invalid|no-cache" "first request (path, Host header, Cache-Control)"
  assert_eq "$(wc -l < "$T/req.log" | tr -d ' ')" 2 "requests"
  # another page is served: rolled back
  echo bad > "$T/mode"; release "$TC"; puller
  assert_rc 12 "a different page"; assert_current "$TB"
  # a redirect is not followed (it would lead back to this server, with the right page)
  echo redirect > "$T/mode"; : > "$T/req.log"; release "$TD"; puller
  assert_rc 12 "a redirect"; assert_current "$TB"
  assert_eq "$(grep -c . "$T/req.log" | tr -d ' ')" 3 "requests: one per attempt, none after the redirect"
  # no server at all
  stop_tls; release "$TE"; puller
  assert_rc 12 "no web server"; assert_current "$TB"
  stop_tls
}

test_post_swap_builtin_check_rejects_an_untrusted_certificate() {
  prime || return
  start_tls || return
  post_env   # no FRONTEND_HTTP_CHECK_CACERT: the system trust store does not know the test certificate
  printf 'insecure\n' > "$T/home/.curlrc"   # a curl config that would switch the verification off must not be read
  release "$TB"; puller
  assert_rc 12; assert_current "$TA"
  stop_tls
}

# ---- 3.0-8a2: disk, stale fetches, rate limits, crash alerts -------------------------------------------------

DAY1=202612191200
DAY2=202612201200

test_low_disk_refuses_and_alerts_once_a_day() {
  prime || return
  release "$TB"
  chmod 000 "$T/rel/download"   # a download attempt would end in 15, not 16
  PEXTRA=(FRONTEND_MIN_FREE_MB=999999999 FRONTEND_NOW="$DAY1")
  puller; assert_rc 16; assert_untouched; assert_eq "$(outbox_reasons)" "disk-low " "alerts"; assert_absent "$T/s/skip-$TB"
  puller; assert_rc 16 "second run"; assert_eq "$(outbox_count)" 1 "alerts on the same day"
  PEXTRA=(FRONTEND_MIN_FREE_MB=999999999 FRONTEND_NOW="$DAY2")
  puller; assert_rc 16 "next day"; assert_eq "$(outbox_count)" 2 "alerts the next day"
  chmod 755 "$T/rel/download"; PEXTRA=()
  puller; assert_rc 0 "enough space again"; assert_current "$TB"
}

test_low_disk_check_passes_with_enough_space() {
  prime || return
  release "$TB"
  local free_mb; free_mb=$(df -Pm "$T/r" | tail -n 1 | tr -s ' ' | cut -d' ' -f4)
  PEXTRA=(FRONTEND_MIN_FREE_MB=$((free_mb - 8))); puller
  assert_rc 0 "free space above the margin plus three times a small archive"; assert_current "$TB"
}

test_numeric_settings_are_validated() {
  local v
  for v in FRONTEND_MIN_FREE_MB FRONTEND_STALE_HOURS; do
    PEXTRA=("$v=abc"); puller status; assert_rc 2 "$v=abc"
    PEXTRA=("$v=-1"); puller status; assert_rc 2 "$v=-1"
  done
}

test_fetch_failure_is_quiet_until_stale() {
  prime || return
  rm -f "$T/rel/latest.json"
  puller; assert_rc 15 "fresh last-success"; assert_eq "$(outbox_count)" 0 "alerts"
  touch -d '25 hours ago' "$T/s/last-success"; local before; before=$(stat -c %Y "$T/s/last-success")
  PEXTRA=(FRONTEND_STALE_HOURS=48); puller; assert_rc 15 "under the configured limit"; assert_eq "$(outbox_count)" 0 "alerts under 48 hours"
  PEXTRA=(); puller; assert_rc 15 "stale"; assert_eq "$(outbox_reasons)" "fetch-stale " "alerts"
  puller; assert_rc 15; assert_eq "$(outbox_count)" 1 "alerts on the same day"
  assert_eq "$(stat -c %Y "$T/s/last-success")" "$before" "a failed fetch does not refresh last-success"
  PEXTRA=(FRONTEND_NOW="$(date -u -d '+1 day' +%Y%m%d1200)"); puller; assert_rc 15 "next day"; assert_eq "$(outbox_count)" 2 "alerts the next day"
  assert_untouched
}

test_first_run_starts_the_stale_clock() {
  rm -f "$T/rel/latest.json"
  puller; assert_rc 15; assert_exists "$T/s/last-success"; assert_eq "$(outbox_count)" 0 "alerts"
}

test_alert_files_never_hold_control_characters() {
  prime || return
  touch -d '25 hours ago' "$T/s/last-success"
  PEXTRA=(FRONTEND_PULLER_API="file://$T/rel/x$(printf '\033')[31my$(printf '\001')z"); puller; assert_rc 15
  assert_eq "$(outbox_count)" 1 "alerts"
  local f bytes
  for f in "$T"/s/outbox/*.msg; do
    bytes=$(tr -d '[:print:]\n\t' < "$f" | wc -c | tr -d ' ')
    assert_eq "$bytes" 0 "bytes other than printable, newline and tab in $(basename "$f")"
    [ "$(wc -c < "$f")" -le 4096 ] || fail "alert file over 4 KB"
  done
}

test_alerts_are_capped_per_reason_per_day() {
  local i
  PEXTRA=(FRONTEND_NOW="$DAY1")
  for i in 1 2 3 4 5 6 7; do release "$(tagn $i)" --key "$KEYS/k2"; puller; assert_rc 10 "bad release $i"; done
  assert_eq "$(outbox_count)" 5 "verify-failed alerts after seven bad releases in one day"
  assert_contains "suppressed"
  assert_eq "$(find "$T/s" -maxdepth 1 -name 'skip-*' | wc -l | tr -d ' ')" 7 "every bad release is still skipped"
  release "$(tagn 8)" --no-marker; puller; assert_rc 11
  assert_eq "$(find "$T/s/outbox" -name '*smoke-failed.msg' | wc -l | tr -d ' ')" 1 "another reason is not blocked by the cap"
  PEXTRA=(FRONTEND_NOW="$DAY2"); release "$(tagn 9)" --key "$KEYS/k2"; puller; assert_rc 10; assert_eq "$(outbox_count)" 7 "the next day"
}

test_manual_rollback_alerts_every_time() {
  prime || return
  deploy "$TB" || return
  puller rollback; assert_rc 0
  puller unskip "$TB"; assert_rc 0
  puller; assert_rc 0 "redeploy"; assert_current "$TB"
  puller rollback; assert_rc 0
  assert_eq "$(outbox_reasons)" "manual-rollback manual-rollback " "alerts"
}

test_crash_alert_once_a_day() {
  PEXTRA=(FRONTEND_NOW="$DAY1")
  puller crash-alert; assert_rc 0; assert_eq "$(outbox_reasons)" "crashed " "alerts"
  puller crash-alert; assert_rc 0; assert_eq "$(outbox_count)" 1 "alerts on the same day"
  PEXTRA=(FRONTEND_NOW="$DAY2"); puller crash-alert; assert_rc 0; assert_eq "$(outbox_count)" 2 "alerts the next day"
  assert_eq "$(head -n 1 "$(find "$T/s/outbox" -name '*.msg' | head -n 1)")" "-" "first line (no tag)"
}

test_crash_alert_needs_no_lock_and_no_release_directory() {
  PEXTRA=(FRONTEND_RELEASES_DIR="$T/nowhere" FRONTEND_API_HOST=)
  hold_lock
  puller crash-alert; assert_rc 0; assert_eq "$(outbox_count)" 1 "alerts"; assert_absent "$T/nowhere"
  drop_lock
}

test_crash_alert_fails_when_the_state_directory_is_unwritable() {
  chown root "$T/s"; chmod 755 "$T/s"
  puller crash-alert; assert_rc 1; assert_contains "state directory"
  chown fpuller "$T/s"
}

test_a_real_crash_is_not_an_exit_code_of_the_puller() {
  # exit codes 10-17 are handled (alerted) by the puller; anything else is a crash for systemd. Nothing the puller
  # does on purpose exits with another code than these.
  local allowed=" 0 1 2 10 11 12 13 14 15 16 17 " rc
  for rc in $(grep -oE '(die|reject|exit) +[0-9]+' "$PULLER_SCRIPT" | grep -oE '[0-9]+$' | sort -un); do
    case "$allowed" in *" $rc "*) ;; *) fail "the puller exits with the undocumented code $rc" ;; esac
  done
}

test_old_alert_bookkeeping_is_pruned() {
  deploy "$TA" || return
  : > "$T/s/alert-count-crashed-20200101"; : > "$T/s/alerted-crashed-20200101"; : > "$T/s/alerted-$TA-verify-failed"
  touch -d '40 days ago' "$T/s/alert-count-crashed-20200101" "$T/s/alerted-crashed-20200101" "$T/s/alerted-$TA-verify-failed"
  : > "$T/s/alert-count-crashed-20261219"; chown fpuller "$T/s"/alert*
  puller prune; assert_rc 0
  assert_absent "$T/s/alert-count-crashed-20200101"; assert_absent "$T/s/alerted-crashed-20200101"
  assert_exists "$T/s/alert-count-crashed-20261219"
  assert_exists "$T/s/alerted-$TA-verify-failed"   # a per-tag marker may be what keeps a stuck tag quiet: never pruned
}

# ---- 3.0-8a2 review round: pending post-swap check, digest of modes and directories, empty arguments -------------

test_a_pull_without_an_app_host_is_refused_unless_the_check_is_switched_off() {
  prime || return
  release "$TB"; write_check bad; PEXTRA=(FRONTEND_APP_HOST= FRONTEND_POSTCHECK=on)
  puller; assert_rc 1; assert_contains "FRONTEND_APP_HOST"; assert_current "$TA"; assert_absent "$T/s/skip-$TB"
  PEXTRA=(FRONTEND_APP_HOST= FRONTEND_POSTCHECK=); puller; assert_rc 1 "unset means on"
  puller pull --dry-run; assert_rc 0 "a dry run may omit it"
  PEXTRA=(FRONTEND_APP_HOST= FRONTEND_POSTCHECK=bogus); puller status; assert_rc 2 "a bad value"
  PEXTRA=(FRONTEND_APP_HOST= FRONTEND_POSTCHECK=off); puller; assert_rc 0 "explicit opt-out"; assert_current "$TB"
  puller status; assert_contains "post-swap check: OFF"
}

write_kill_check() {   # the web server check that kills the puller (SIGKILL) between the switch and its verdict
  printf '#!/bin/bash\nkill -9 "$PPID"\n' > "$T/check.sh"; chmod 755 "$T/check.sh"
  post_env FRONTEND_HTTP_CHECK_CMD="$T/check.sh"
}

test_a_puller_killed_after_the_switch_is_caught_by_the_next_run() {
  prime || return
  release "$TB"; write_kill_check; puller
  assert_eq "$RC" 137 "the puller was killed"; assert_current "$TB"; assert_exists "$T/s/postcheck-pending-$TB"
  puller status; assert_contains "post-swap check pending: $TB"
  write_check good; puller
  assert_rc 0; assert_contains "post-swap check passed for $TB"; assert_current "$TB"; assert_absent "$T/s/postcheck-pending-$TB"
}

test_a_killed_puller_whose_release_fails_the_check_is_rolled_back_by_the_next_run() {
  prime || return
  release "$TB"; write_kill_check; puller
  assert_eq "$RC" 137 "the puller was killed"
  write_check bad; puller
  assert_rc 12; assert_current "$TA"; assert_exists "$T/s/skip-$TB"; assert_absent "$T/s/postcheck-pending-$TB"
  assert_eq "$(outbox_reasons)" "rolled-back-after-check " "alerts"
}

test_a_pending_marker_of_a_release_that_is_no_longer_live_is_dropped() {
  prime || return
  printf '%s\n' "$TA" > "$T/s/postcheck-pending-$TB"; chown fpuller "$T/s/postcheck-pending-$TB"
  write_check good; puller
  assert_rc 0; assert_absent "$T/s/postcheck-pending-$TB"; assert_current "$TA"
}

test_rollback_refuses_when_the_modes_or_the_directories_of_a_release_changed() {
  prime || return
  deploy "$TB" || return; deploy "$TC" || return
  local rel=$T/r/releases
  as_fp chmod 666 "$rel/$TB/index.html"
  puller rollback "$TB"; assert_rc 2 "a changed file mode"; assert_contains "changed since"; assert_current "$TC"
  as_fp chmod 444 "$rel/$TB/index.html"
  chmod u+w "$rel/$TB"; as_fp mkdir "$rel/$TB/emptydir"; chmod a-w "$rel/$TB"
  puller rollback "$TB"; assert_rc 2 "an added empty directory"; assert_contains "changed since"
  chmod u+w "$rel/$TB"; rmdir "$rel/$TB/emptydir"; chmod a-w "$rel/$TB"
  chmod u+w "$rel/$TB/static"; as_fp chmod 777 "$rel/$TB/static"
  puller rollback "$TB"; assert_rc 2 "a changed directory mode"
  as_fp chmod 555 "$rel/$TB/static"
  puller rollback "$TB"; assert_rc 0 "restored"; assert_current "$TB"
}

test_the_pre_puller_exemption_needs_an_explicit_flag_and_a_recorded_digest_removes_it() {
  prime || return
  cp -a "$T/r/releases/$TA" "$T/r/releases/$ZERO"; chown -R fpuller "$T/r/releases/$ZERO"
  printf '%s\n%s\n' "$ZERO" "$TA" > "$T/s/history"; chown fpuller "$T/s/history"
  deploy "$TB" || return
  PEXTRA=(); puller rollback "$ZERO"; assert_rc 2 "no flag"; assert_contains "digest"; assert_current "$TB"
  PEXTRA=(FRONTEND_ALLOW_PREPULLER_ROLLBACK=0); puller rollback "$ZERO"; assert_rc 2 "flag off"
  PEXTRA=(FRONTEND_ALLOW_PREPULLER_ROLLBACK=maybe); puller rollback "$ZERO"; assert_rc 2 "bad value"
  # a digest recorded by the install makes the flag unnecessary (and it would still be refused if files changed)
  cp "$T/s/digest-$TA" "$T/s/digest-$ZERO"; chown fpuller "$T/s/digest-$ZERO"
  PEXTRA=(); puller rollback "$ZERO"; assert_rc 0 "digest recorded"; assert_current "$ZERO"
}

test_empty_tag_arguments_are_usage_errors() {
  prime || return
  deploy "$TB" || return
  puller rollback ''; assert_rc 2 "rollback with an empty argument"; assert_current "$TB"
  : > "$T/s/skip-$TC"; chown fpuller "$T/s/skip-$TC"
  puller unskip ''; assert_rc 2 "unskip with an empty argument"; assert_exists "$T/s/skip-$TC"
}

test_leftover_outbox_temp_files_are_cleaned() {
  prime || return
  : > "$T/s/outbox/.tmp.4242"; : > "$T/s/outbox/.tmp.4343"; chown fpuller "$T/s/outbox"/.tmp.*
  touch -d '2 hours ago' "$T/s/outbox/.tmp.4242"
  puller; assert_rc 0
  assert_absent "$T/s/outbox/.tmp.4242"; assert_exists "$T/s/outbox/.tmp.4343"   # a fresh one may belong to a crash-alert that is running now
}

test_alert_never_overwrites_an_existing_file() {
  # two alerts of one reason in one second get two files: the name is claimed with a hard link, which cannot replace
  PEXTRA=(FRONTEND_NOW=202612191200)
  mkdir -p "$T/s/outbox"; printf 'precious\n' > "$T/s/outbox/20261219T120000Z-crashed.msg"; chown -R fpuller "$T/s"
  puller crash-alert; assert_rc 0
  assert_eq "$(cat "$T/s/outbox/20261219T120000Z-crashed.msg")" "precious" "the existing file"
  assert_eq "$(outbox_count)" 2 "files"
}

test_status_shows_what_the_mail_helper_did_today() {
  mkdir "$T/hstate"; local day; day=$(date -u +%Y%m%d)
  printf '7\n' > "$T/hstate/total-$day"; printf '3\n' > "$T/hstate/suppressed-$day"; printf '2\n' > "$T/hstate/lock-busy-$day"
  printf 'evil\033[31m\n' > "$T/hstate/failed-$day"
  PEXTRA=(FRONTEND_ALERT_STATE_DIR="$T/hstate"); puller status
  assert_rc 0; assert_contains "mail helper today: sent 7, suppressed 3, lock busy 2, failed attempts 0"
  case "$OUT" in *$'\033'*) fail "status echoed a control character" ;; esac
  PEXTRA=(FRONTEND_ALERT_STATE_DIR="$T/nothing"); puller status; assert_contains "mail helper today: no counters"
}

# ---- adopt: the hand-built site becomes release zero (run once, by the install script) -------------------

# put the files of a fake release where the install puts the hand-built build: plain files of the puller's user
place_zero() {   # [maker options]
  release "$TA" "$@" || return 1
  mkdir -p "$T/r/releases/$ZERO"
  tar -xzf "$T/rel/download/$TA/$TA.tar.gz" -C "$T/r/releases/$ZERO"
  chmod -R u=rwX,go=rX "$T/r/releases/$ZERO"; chown -R fpuller "$T/r/releases/$ZERO"
}

test_adopt_makes_the_prepuller_build_the_first_release() {
  place_zero; puller adopt
  assert_rc 0; assert_current "$ZERO"
  assert_eq "$(cat "$T/s/history" 2>/dev/null)" "$ZERO" "history"
  assert_exists "$T/s/keep-$ZERO"
  assert_eq "$(head -c 64 "$T/s/digest-$ZERO" 2>/dev/null | grep -cE '^[0-9a-f]{64}$')" 1 "a recorded digest"
  assert_eq "$(find "$T/r/releases/$ZERO" -perm /222 | wc -l | tr -d ' ')" 0 "writable entries"
  assert_eq "$(outbox_count)" 0 "alerts"
}

# carry-forward hard-links the pre-puller build's files into the next release, which is then made read-only: that must
# not change what was digested, or rollback to the pre-puller build would be refused from the first deploy on
test_adopted_build_can_be_rolled_back_to_after_a_carry_forward() {
  place_zero --chunk-prefix old; puller adopt; assert_rc 0 "adopt"
  release "$TB"; puller; assert_rc 0 "first pulled release"; assert_current "$TB"
  assert_exists "$T/r/releases/$TB/static/js/old1.chunk.js"
  puller rollback; assert_rc 0 "rollback without any flag"; assert_current "$ZERO"
}

test_adopt_refuses_when_something_is_already_live() {
  prime || return
  mkdir -p "$T/r/releases/$ZERO"; chown fpuller "$T/r/releases/$ZERO"
  puller adopt; assert_rc 2; assert_current "$TA"; assert_contains "already a live release"
  assert_absent "$T/s/keep-$ZERO"
}

test_adopt_refuses_a_history_with_pulled_releases() {
  prime || return
  rm "$T/r/current"
  mkdir -p "$T/r/releases/$ZERO"; chown fpuller "$T/r/releases/$ZERO"
  puller adopt; assert_rc 2; assert_contains "history"
  assert_eq "$(cat "$T/s/history")" "$TA" "history untouched"; assert_eq "$(current_tag)" none "current"
}

test_adopt_refuses_a_missing_or_linked_directory() {
  puller adopt; assert_rc 2 "no directory"; assert_eq "$(current_tag)" none "current"
  place_zero; mv "$T/r/releases/$ZERO" "$T/elsewhere"; ln -s "$T/elsewhere" "$T/r/releases/$ZERO"
  puller adopt; assert_rc 2 "a link"; assert_eq "$(current_tag)" none "current"; assert_contains "not a directory"
  assert_eq "$(stat -c %a "$T/elsewhere/index.html")" 644 "the linked tree is untouched"
}

test_adopt_refuses_a_build_that_rollback_would_refuse() {
  place_zero --no-title; puller adopt
  assert_rc 2; assert_contains "wrong title"; assert_eq "$(current_tag)" none "current"
  # once the build is put right, the same command succeeds (nothing half-done is in the way)
  chmod -R u+w "$T/r/releases/$ZERO"; find "$T/r/releases/$ZERO" -delete
  place_zero; puller adopt; assert_rc 0 "second attempt"; assert_current "$ZERO"
}

test_adopt_needs_the_api_host() {
  place_zero; PEXTRA=(FRONTEND_API_HOST=); puller adopt
  assert_rc 1; assert_contains "FRONTEND_API_HOST"; assert_eq "$(current_tag)" none "current"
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
