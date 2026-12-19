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
bad=0; killed=0; total=0; ctl_total=0; ctl_held=0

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
# run_ctl <name> <cases> <sed args...>: a CONTROL. The cases must stay green: this layer alone still blocks them.
run_ctl() {
  local name=$1 cases=$2; shift 2
  local f="$M/$name.sh" out
  ctl_total=$((ctl_total + 1))
  sed "$@" "$SRC" > "$f"; chmod 644 "$f"
  if cmp -s "$f" "$SRC" || ! bash -n "$f"; then echo "CONTROL-BROKEN $name"; bad=$((bad + 1)); return; fi
  if out=$(CASE="$cases" PULLER_SCRIPT="$f" bash "$HERE/frontend-puller.test.sh" 2>&1); then
    echo "HELD     $name (the remaining layer blocks $cases)"; ctl_held=$((ctl_held + 1))
  else
    echo "CONTROL-FAILED $name: $(printf '%s\n' "$out" | sed -n 's/^FAIL \(test_[a-z0-9_]*\)$/\1/p' | tr '\n' ' ')"; bad=$((bad + 1))
  fi
}
# mut_sh <name>: replace the marked bash line with a no-op; mut_py <name>: replace the marked python line with `pass`
mut_sh() { run_mut "$1" "$2" "/# mut:$1\$/s/.*/:/"; }
mut_py() { run_mut "$1" "$2" "s/^\\( *\\).*# mut:$1\$/\\1pass/"; }
# mut_if <name>: turn the marked `if ...; then` line into `if false; then`
mut_if() { run_mut "$1" "$2" "/# mut:$1\$/s/.*/if false; then/"; }

mut_sh root-guard        refuses_to_run_as_root
mut_sh lock              lock_held_exits_quietly
mut_sh writable          unwritable_targets_fail_closed
mut_sh setup-signers     missing_allowed_signers_fails_closed,placeholder_allowed_signers_is_a_setup_error
mut_sh setup-tools       missing_tool_is_a_setup_error
mut_if host-required     api_host_is_required
mut_sh cleanup-trap      incoming_is_cleaned_on_failure
mut_sh cleanup-stale     incoming_is_cleaned_on_failure
run_mut tag-regex     hostile_tag_in_json_is_rejected -e '/# mut:tag-regex$/d' -e '/# mut:tag-regex-bash$/d'
mut_sh draft             prerelease_and_draft_are_ignored
mut_sh skip-marker       bad_signature_never_swaps
mut_if older-tag         older_tag_replay_is_refused
mut_sh current-valid     current_that_is_not_a_release_link_is_refused
mut_sh missing-assets    release_with_missing_assets_waits_quietly
mut_sh url-prefix        asset_url_outside_prefix_is_rejected
run_mut url-exact     url_under_the_prefix_with_another_tag_is_rejected 's|\[ "\${URL\[\$n\]}" = "\${PREFIX}\${TAG}/\${n}" \]|[[ "${URL[$n]}" == "${PREFIX}"* ]]|'
mut_sh size-cap-archive  oversize_declared_archive_is_rejected_before_download
mut_sh size-cap-small    oversize_declared_signature_is_rejected
mut_sh size-match        size_different_from_json_is_not_deployed
mut_sh signature         bad_signature_never_swaps,signature_in_other_namespace_is_rejected,corrupt_signature_file_is_rejected
mut_py sums-format       sums_naming_another_tag_is_rejected,sums_with_two_lines_is_rejected
run_mut sums-tag-name sums_naming_another_tag_is_rejected "s/re.escape(tag.encode())/rb'[a-z0-9-]+'/"
mut_if checksum          bad_checksum_retries_then_skips_and_alerts_once,truncated_download_retries_quietly
run_mut cs-counter    download_blips_do_not_count_toward_the_checksum_limit 's/bump_failures checksum-failures/bump_failures failures/'
mut_py tar-count         too_many_members_are_rejected
mut_py tar-type          symlink_member_is_rejected,hardlink_member_is_rejected,device_and_fifo_members_are_rejected
mut_py tar-pax           pax_sparse_member_is_rejected,pax_after_pax_is_rejected,global_pax_path_is_rejected
mut_py tar-names         absolute_member_is_rejected,member_without_dot_slash_prefix_is_rejected,member_with_newline_in_name_is_rejected,names_outside_the_allow_list_are_rejected
mut_py tar-dotdot        path_traversal_archive_is_rejected
mut_py tar-dot           dotfiles_and_dash_names_are_rejected
mut_py tar-trailing      garbage_block_hiding_a_symlink_is_rejected_by_the_listing
mut_py tar-size          oversize_unpacked_archive_is_rejected
mut_sh chmod             unreadable_directory_in_the_archive_is_made_readable
mut_sh readonly          first_deploy_switches_current
mut_sh umask             state_files_are_private
mut_py smoke-small       smoke_checks_index_size
mut_py smoke-root        smoke_failure_never_swaps
mut_py smoke-title       smoke_checks_title
mut_py smoke-main        smoke_checks_main_bundle_exists
mut_py smoke-script-origin script_from_another_origin_is_refused
mut_py smoke-manifest    smoke_checks_manifest_files_exist
run_mut smoke-manifest-isfile manifest_entry_that_is_a_directory_is_refused 's/os.path.isfile(os.path.join(root, v.lstrip/os.path.exists(os.path.join(root, v.lstrip/'
mut_py smoke-unlisted    unlisted_file_under_static_is_refused
mut_py smoke-sw          service_worker_is_refused
mut_py smoke-filecap     file_over_the_per_file_cap_is_refused
mut_py smoke-size        smoke_checks_build_size
mut_py smoke-host        smoke_checks_api_host
run_mut host-delim    api_host_must_end_at_a_delimiter 's/^DELIM = .*# mut:host-delim$/DELIM = b""/'
run_mut swap-atomic   swap_keeps_current_resolvable 's|^mv -T "\$NEWLINK" "\$REL/current".*$|rm -f "$REL/current"; ln -s "releases/$TAG" "$REL/current"|'
run_mut test-mode     test_hooks_are_ignored_without_test_mode 's/^TEST_MODE=0;.*# mut:test-mode$/TEST_MODE=1/'
mut_sh unset-tar-options tar_options_from_the_environment_are_ignored
mut_sh fixed-path        path_is_fixed
run_mut log-sanitize  log_output_has_no_control_characters 's/^\( *\)local msg; msg=.*# mut:log-sanitize$/\1local msg; msg=$*/'
run_mut alert-nonfatal a_failing_alert_still_skips_the_tag_and_keeps_the_exit_code 's/ || true   # mut:alert-nonfatal$//'

# The archive checks overlap on purpose (defence in depth). For an archive that every layer is meant to stop, prove
# (a) with all the layers switched off the archive gets in (the cases fail), and (b) with exactly one layer left on,
# that layer alone stops it (the cases stay green).
OFF_TRAILING=(-e 's/^\( *\).*# mut:tar-trailing$/\1pass/')
OFF_RC=(-e 's/ || reject 10 verify-failed "\$TAG" "the archive could not be extracted".*$/ || true/')
OFF_LINKS=(-e '/# mut:tree-links$/s/.*/:/')
OFF_COUNT=(-e '/# mut:tree-count$/s/.*/:/')
GAP=garbage_block_hiding_a_symlink_never_gets_in
COLL=archive_that_tar_cannot_extract_is_rejected
run_mut gap-all-layers-off   $GAP "${OFF_TRAILING[@]}" "${OFF_RC[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-trailing    $GAP "${OFF_RC[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tar-rc      $GAP "${OFF_TRAILING[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tree-links  $GAP "${OFF_TRAILING[@]}" "${OFF_RC[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tree-count  $GAP "${OFF_TRAILING[@]}" "${OFF_RC[@]}" "${OFF_LINKS[@]}"
run_mut collision-all-layers-off $COLL "${OFF_RC[@]}" "${OFF_COUNT[@]}"
run_ctl collision-only-tar-rc    $COLL "${OFF_COUNT[@]}"
run_ctl collision-only-tree-count $COLL "${OFF_RC[@]}"

echo "mutation proof: $killed/$total killed; layer controls: $ctl_held/$ctl_total held"
[ "$bad" -eq 0 ]
