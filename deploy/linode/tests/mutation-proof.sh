#!/usr/bin/env bash
# Mutation proof for frontend-puller.sh: every check in the pull path is switched off, one at a time, in a copy of
# the script, and the named test cases must then FAIL. A check whose removal leaves the tests green is not tested.
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/mutation-proof.sh
# Each check line of the puller ends in a marker comment `# mut:<name>`. Prints KILLED or SURVIVED per mutation and
# exits non-zero if any mutation survived or did not apply.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC=$HERE/../frontend-puller.sh
M=$(mktemp -d); chmod 755 "$M"
trap 'rm -rf "$M"' EXIT
bad=0; killed=0; total=0

# run_mut <name> <comma-separated cases that must fail> <sed args...>
run_mut() {
  local name=$1 cases=$2; shift 2
  local f="$M/$name.sh" out failed
  total=$((total + 1))
  sed "$@" "$SRC" > "$f"; chmod 644 "$f"
  if cmp -s "$f" "$SRC"; then echo "NOT-APPLIED $name"; bad=$((bad + 1)); return; fi
  if ! bash -n "$f"; then echo "SYNTAX-ERROR $name"; bad=$((bad + 1)); return; fi
  out=$(CASE="$cases" PULLER_SCRIPT="$f" bash "$HERE/frontend-puller.test.sh" 2>&1) && {
    echo "SURVIVED $name (cases stayed green: $cases)"; bad=$((bad + 1)); return; }
  failed=$(printf '%s\n' "$out" | sed -n 's/^FAIL \(test_[a-z0-9_]*\)$/\1/p' | tr '\n' ' ')
  echo "KILLED   $name -> failed: ${failed:-?}"
  killed=$((killed + 1))
}
# mut_sh <name>: replace the marked bash line with a no-op; mut_py <name>: replace the marked python line with `pass`
mut_sh() { run_mut "$1" "$2" "/# mut:$1\$/s/.*/:/"; }
mut_py() { run_mut "$1" "$2" "s/^\\( *\\).*# mut:$1\$/\\1pass/"; }
# mut_if <name>: turn the marked `if ...; then` line into `if false; then`
mut_if() { run_mut "$1" "$2" "/# mut:$1\$/s/.*/if false; then/"; }

mut_sh root-guard        refuses_to_run_as_root
mut_sh lock              lock_held_exits_quietly
mut_sh writable          unwritable_targets_fail_closed
mut_sh allowed-file      missing_allowed_signers_fails_closed
mut_sh cleanup-trap      incoming_is_cleaned_on_failure
mut_sh cleanup-stale     incoming_is_cleaned_on_failure
run_mut tag-regex     hostile_tag_in_json_is_rejected -e '/# mut:tag-regex$/d' -e '/# mut:tag-regex-bash$/d'
mut_sh draft             prerelease_and_draft_are_ignored
mut_sh skip-marker       bad_signature_never_swaps
mut_if older-tag        older_tag_replay_is_refused
mut_sh missing-assets    release_with_missing_assets_waits_quietly
mut_sh url-prefix        asset_url_outside_prefix_is_rejected
mut_sh size-cap-archive  oversize_declared_archive_is_rejected_before_download
mut_sh size-cap-small    oversize_declared_signature_is_rejected
mut_sh size-match        size_different_from_json_is_not_deployed
mut_sh signature         bad_signature_never_swaps,signature_in_other_namespace_is_rejected,edited_sums_after_signing_is_rejected,corrupt_signature_file_is_rejected
mut_py sums-format       sums_naming_another_tag_is_rejected,sums_with_two_lines_is_rejected
run_mut sums-tag-name sums_naming_another_tag_is_rejected "s/re.escape(tag.encode())/rb'[a-z0-9-]+'/"
mut_if checksum         bad_checksum_retries_then_skips_and_alerts_once,truncated_download_retries_quietly
mut_py tar-count         too_many_members_are_rejected
mut_py tar-type          symlink_member_is_rejected,hardlink_member_is_rejected,device_and_fifo_members_are_rejected
mut_py tar-ctrl          member_with_newline_in_name_is_rejected
mut_py tar-prefix        absolute_member_is_rejected,member_without_dot_slash_prefix_is_rejected
mut_py tar-dotdot        path_traversal_archive_is_rejected
mut_py tar-size          oversize_unpacked_archive_is_rejected
mut_py smoke-small       smoke_checks_index_size
mut_py smoke-root        smoke_failure_never_swaps
mut_py smoke-title       smoke_checks_title
mut_py smoke-main        smoke_checks_main_bundle_exists
mut_py smoke-manifest    smoke_checks_manifest_files_exist
mut_py smoke-size        smoke_checks_build_size
mut_py smoke-host        smoke_checks_api_host

echo "mutation proof: $killed/$total killed"
[ "$bad" -eq 0 ]
