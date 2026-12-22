#!/usr/bin/env bash
# Mutation proof for frontend-puller.sh, frontend-puller-alert.sh and frontend-puller-install.sh: every check is switched off, one at a time, in a
# copy of the script, and the named test cases must then FAIL. A check whose removal leaves the tests green is not tested.
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/mutation-proof.sh
# Each check line ends in a marker comment `# mut:<name>`. Prints KILLED or SURVIVED per mutation and exits non-zero if
# any mutation survived or did not apply. Checks that overlap on purpose (defence in depth) are proven with layer
# controls: all layers off must fail, each layer alone must hold.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC=""; TESTSH=""; SCRIPTVAR=""
use_puller() { SRC=$HERE/../frontend-puller.sh; TESTSH=$HERE/frontend-puller.test.sh; SCRIPTVAR=PULLER_SCRIPT; }
use_alert() { SRC=$HERE/../frontend-puller-alert.sh; TESTSH=$HERE/frontend-puller-alert.test.sh; SCRIPTVAR=ALERT_SCRIPT; }
use_install() { SRC=$HERE/../frontend-puller-install.sh; TESTSH=$HERE/install.test.sh; SCRIPTVAR=INSTALL_SCRIPT; }
use_puller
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
  out=$(env CASE="$cases" "$SCRIPTVAR=$f" bash "$TESTSH" 2>&1) && {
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
  if out=$(env CASE="$cases" "$SCRIPTVAR=$f" bash "$TESTSH" 2>&1); then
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

mut_sh root-guard        refuses_to_run_as_root,every_command_refuses_root
mut_sh lock              lock_held_exits_quietly,rollback_and_unskip_exit_13_while_the_lock_is_held
mut_sh writable          unwritable_targets_fail_closed
mut_sh setup-signers     missing_allowed_signers_fails_closed,placeholder_allowed_signers_is_a_setup_error
run_mut setup-tools   missing_tool_is_a_setup_error 's/ || die 1 "required tool is missing: \$t"//'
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
mut_sh inspect           garbage_block_hiding_a_symlink_is_rejected_by_the_listing,too_many_members_are_rejected,oversize_unpacked_archive_is_rejected,hardlink_member_is_rejected,pax_sparse_member_is_rejected,path_traversal_archive_is_rejected,corpus_of_hostile_archives
mut_sh inspector-pin     a_modified_inspector_is_refused_as_a_setup_error
mut_py tar-names         absolute_member_is_rejected,member_without_dot_slash_prefix_is_rejected,member_with_newline_in_name_is_rejected,names_outside_the_allow_list_are_rejected
mut_py tar-dot           dotfiles_and_dash_names_are_rejected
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
run_mut swap-atomic   swap_keeps_current_resolvable 's|^ *mv -T "\$NEWLINK" "\$REL/current".*$|  rm -f "$REL/current"; ln -s "releases/$1" "$REL/current"|'
run_mut test-mode     test_hooks_are_ignored_without_test_mode 's/^TEST_MODE=0;.*# mut:test-mode$/TEST_MODE=1/'
mut_sh unset-tar-options tar_options_from_the_environment_are_ignored
mut_sh fixed-path        path_is_fixed
run_mut log-sanitize  log_output_has_no_control_characters 's/^\( *\)local msg; msg=.*# mut:log-sanitize$/\1local msg; msg=$*/'
run_mut alert-nonfatal a_failing_alert_still_skips_the_tag_and_keeps_the_exit_code 's/ || true   # mut:alert-nonfatal$//'

# ---- 3.0-8a2: rollback, unskip, status, carry-forward, retention, post-swap check, disk, stale fetch, rate limits ----
mut_sh target-tag        unskip_refuses_bad_input
mut_sh digest-record     rollback_switches_to_previous_and_skips_bad_tag
mut_sh rb-dir            rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-owner          rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-history        rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-links          rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-digest         rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-digest-required rollback_refuses_a_poisoned_or_unknown_target
mut_sh rb-smoke          rollback_checks_the_api_host_again
mut_sh rb-skipped        rollback_to_named_tag
run_mut unskip-counters  unskip_redeploys_next_run 's|"\$STATE/skip-\$TARGET" "\$STATE/failures-\$TARGET" "\$STATE/checksum-failures-\$TARGET"|"$STATE/skip-$TARGET"|'
run_mut smoke-carried-missing rollback_target_with_carried_chunks_passes_its_smoke_checks 's/ and f not in carried//'
run_mut smoke-carried-broad   rollback_accepts_the_pre_puller_build_without_a_digest 's/ and f not in carried/ and False/'
mut_sh remove-dirs-only  leftover_read_only_release_directory_is_replaced,incoming_is_cleaned_on_failure
run_mut remove-chmod-R   retention_removes_read_only_releases_without_reopening_shared_files 's|find "\$1" -type d -exec chmod u+rwx {} \\; 2>/dev/null|chmod -R u+w "$1" 2>/dev/null|'
run_mut carry-regular    carry_forward_ignores_unsafe_manifest_paths 's/ and not os.path.islink(path) and os.path.isfile(path)//'
mut_py carry-chain       carry_forward_ignores_unsafe_manifest_paths
mut_sh carry-call        only_previous_manifest_chunks_are_carried_forward
mut_sh prev-skip         prune_never_deletes_current_or_previous
mut_sh retain-needs-current prune_refuses_without_a_live_release
run_mut retain-current   prune_never_deletes_current_or_previous 's/protected=" \$cur "/protected=" "/'
mut_sh retain-previous   retention_removes_read_only_releases_without_reopening_shared_files
mut_sh retain-keep       retention_keeps_five_and_keep_markers
run_mut retain-names-regex prune_ignores_foreign_names_and_symlinks '/# mut:retain-names$/s/\[\[ \$t =~ \$TAG_RE \]\] && //'
run_mut retain-names-nolink prune_ignores_foreign_names_and_symlinks '/# mut:retain-names$/s/ && \[ ! -L "\$f" \]//'
mut_sh retain-newest     retention_keeps_five_and_keep_markers
mut_sh retain-call       retention_keeps_five_and_keep_markers
mut_sh history-trim      history_stays_bounded
mut_sh keep-valid        keep_must_be_a_positive_number
mut_sh numbers-valid     numeric_settings_are_validated
mut_sh numbers-valid-stale numeric_settings_are_validated
mut_sh app-host-valid    app_host_must_be_a_host_name
mut_sh postswap-compare  post_swap_http_failure_rolls_back,post_swap_builtin_check_asks_only_the_local_web_server
run_mut postswap-main    post_swap_check_also_compares_the_main_bundle '/# mut:postswap-main$/s/ && served_is "\$main" "\$dir\$main"//'
mut_sh alert-dedup       older_tag_replay_is_refused
mut_if alert-cap         alerts_are_capped_per_reason_per_day
mut_if stale-alert       fetch_failure_is_quiet_until_stale
mut_sh bookkeeping-prune old_alert_bookkeeping_is_pruned
mut_if disk-check        low_disk_refuses_and_alerts_once_a_day
run_mut curl-noproxy     post_swap_builtin_check_asks_only_the_local_web_server "s/--noproxy '\*' //"
run_mut curl-resolve     post_swap_builtin_check_asks_only_the_local_web_server 's/--resolve "\$APP_HOST:443:127.0.0.1" //'
run_mut curl-no-redirect post_swap_builtin_check_asks_only_the_local_web_server 's/--max-redirs 0 /--max-redirs 5 -L /'
run_mut curl-no-q        post_swap_builtin_check_rejects_an_untrusted_certificate 's/curl -q -sS --noproxy/curl -sS --noproxy/'

run_mut app-host-required  a_pull_without_an_app_host_is_refused_unless_the_check_is_switched_off '/# mut:app-host-required$/s/if .*; then/if false; then/'
mut_sh pending-write     a_puller_killed_after_the_switch_is_caught_by_the_next_run
mut_sh pending-resolve   a_puller_killed_after_the_switch_is_caught_by_the_next_run,a_killed_puller_whose_release_fails_the_check_is_rolled_back_by_the_next_run
mut_sh tmp-clean         leftover_outbox_temp_files_are_cleaned
run_mut alert-claim      alert_never_overwrites_an_existing_file 's/if ln -- "\$tmp" "\$name" 2>\/dev\/null; then break; fi/if mv -T "$tmp" "$name" 2>\/dev\/null; then break; fi/'
run_mut digest-dirs      rollback_refuses_when_the_modes_or_the_directories_of_a_release_changed '/# mut:digest-modes$/s/find \. -type d -printf .d %m %p\\n.; //'
run_mut digest-file-modes rollback_refuses_when_the_modes_or_the_directories_of_a_release_changed '/# mut:digest-modes$/s/find \. -type f -printf .f %m %p\\n.; //'
mut_sh adopt-no-current  adopt_refuses_when_something_is_already_live
mut_sh adopt-history     adopt_refuses_a_history_with_pulled_releases
mut_sh adopt-dir         adopt_refuses_a_missing_or_linked_directory
mut_sh adopt-readonly    adopted_build_can_be_rolled_back_to_after_a_carry_forward
mut_sh adopt-keep        adopt_makes_the_prepuller_build_the_first_release
mut_sh adopt-verify      adopt_refuses_a_build_that_rollback_would_refuse
run_mut adopt-host       adopt_needs_the_api_host 's/ || \[ "\$cmd" = adopt \]; }/; }/'
run_mut prepuller-flag   the_pre_puller_exemption_needs_an_explicit_flag_and_a_recorded_digest_removes_it '/# mut:prepuller-flag$/s/ || \[ "\$ALLOW_PREPULLER" != 1 \]//'
run_mut have-target      empty_tag_arguments_are_usage_errors '/# mut:target-tag$/s/\[ "\$HAVE_TARGET" = 1 \]/[ -n "$TARGET" ]/'

# The archive checks overlap on purpose (defence in depth). For an archive that every layer is meant to stop, prove
# (a) with all the layers switched off the archive gets in (the cases fail), and (b) with exactly one layer left on,
# that layer alone stops it (the cases stay green).
OFF_INSPECT=(-e '/# mut:inspect$/s/.*/:/')
OFF_RC=(-e 's/ || reject 10 verify-failed "\$TAG" "the archive could not be extracted".*$/ || true/')
OFF_LINKS=(-e '/# mut:tree-links$/s/.*/:/')
OFF_COUNT=(-e '/# mut:tree-count$/s/.*/:/')
GAP=garbage_block_hiding_a_symlink_never_gets_in
COLL=archive_that_tar_cannot_extract_is_rejected
run_mut gap-all-layers-off   $GAP "${OFF_INSPECT[@]}" "${OFF_RC[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-inspector   $GAP "${OFF_RC[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tar-rc      $GAP "${OFF_INSPECT[@]}" "${OFF_LINKS[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tree-links  $GAP "${OFF_INSPECT[@]}" "${OFF_RC[@]}" "${OFF_COUNT[@]}"
run_ctl gap-only-tree-count  $GAP "${OFF_INSPECT[@]}" "${OFF_RC[@]}" "${OFF_LINKS[@]}"
run_mut collision-all-layers-off $COLL "${OFF_INSPECT[@]}" "${OFF_RC[@]}" "${OFF_COUNT[@]}"
run_ctl collision-only-inspector $COLL "${OFF_RC[@]}" "${OFF_COUNT[@]}"
run_ctl collision-only-tar-rc    $COLL "${OFF_INSPECT[@]}" "${OFF_COUNT[@]}"
run_ctl collision-only-tree-count $COLL "${OFF_INSPECT[@]}" "${OFF_RC[@]}"

# carry-forward never overwrites a file of the new build (link(2) cannot overwrite either, but cp --update=none reports
# success for a file it skipped, so without the existence test the carried record would name a file that is not a link)
mut_sh carry-no-overwrite carry_forward_never_overwrites_the_new_build

# ---- the alert helper ----
use_alert
run_mut al-flock         two_runs_at_once_send_once,a_busy_root_lock_is_logged_and_counted '/# mut:al-flock$/s/if ! flock -n 8; then/if false; then/'
run_mut al-lock-file     a_lock_held_by_the_puller_user_does_not_silence_the_helper '/# mut:al-lock-file$/s/exec 8<"\$LOCK"/exec 8<"$0"/'
run_mut al-dir-nofollow  a_symlinked_outbox_is_refused '/# mut:al-dir-nofollow$/s/ | os.O_NOFOLLOW//'
run_mut al-drop-user     a_root_only_file_in_the_outbox_is_not_read '/# mut:al-drop-user$/s/setpriv --reuid="\$puid" --regid="\$pgid" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs //'
run_mut al-clean         body_is_truncated_and_sanitised,hostile_fields_cannot_inject_headers_or_commands '/# mut:al-clean$/s/.*/TABLE = bytes(range(256))/'
run_mut al-truncate      body_is_truncated_and_sanitised '/# mut:al-truncate$/s/= len(data) > MAXREAD/= False/'
# the 4 KB cap is applied twice (the read loop stops at 4 KB + 1 byte, the slice cuts to 4 KB): all off must fail, each alone must hold
OFF_CAP_LOOP=(-e '/# mut:al-cap$/s/while len(data) <= MAXREAD:/while True:/')
OFF_CAP_SLICE=(-e 's/^    data = data\[:MAXREAD\]$/    pass/')
run_mut al-cap-all-layers-off body_is_cut_at_four_kilobytes "${OFF_CAP_LOOP[@]}" "${OFF_CAP_SLICE[@]}"
run_ctl al-cap-only-slice     body_is_cut_at_four_kilobytes "${OFF_CAP_LOOP[@]}"
run_ctl al-cap-only-loop      body_is_cut_at_four_kilobytes "${OFF_CAP_SLICE[@]}"
run_mut al-tag           hostile_fields_cannot_inject_headers_or_commands '/# mut:al-tag$/s/if TAG.fullmatch(first):/if True:/'
run_mut al-wrap          hostile_fields_cannot_inject_headers_or_commands '/# mut:al-wrap$/s/seg, line = line\[:WRAP\], line\[WRAP:\]/seg, line = line, ""/'
run_mut al-maxlines      at_most_eighty_quoted_lines '/# mut:al-maxlines$/s/if shown >= MAXLINES:/if False:/'
run_mut al-fingerprint   a_file_changed_after_it_was_read_is_not_deleted '/# mut:al-fingerprint$/s/if fingerprint(st) != fp:/if False:/'
run_mut al-park-age      failed_send_keeps_the_file_then_parks_it_after_a_day '/# mut:al-park-age$/s/if now - min(st.st_mtime, now) < 24 \* 3600:/if False:/'
run_mut al-failed-nofollow parking_does_not_follow_a_symlinked_failed_directory '/# mut:al-failed-nofollow$/s/ | os.O_NOFOLLOW//'
run_mut al-send-args     sends_and_deletes,hostile_fields_cannot_inject_headers_or_commands '/# mut:al-send$/s/"\$SEND" "\$1"/"$SEND" $1/'
run_mut al-max           at_most_ten_per_run 's/^MAX_PER_RUN=10 /MAX_PER_RUN=1000 /'
run_mut al-sort          oldest_files_are_sent_first 's/for n in sorted(regular)\[:200\]:/for n in list(regular)[:200]:/'
# ---- the alert helper, review round ----
run_mut al-state-dir     a_counter_directory_the_puller_can_write_is_refused '/# mut:al-state-dir$/s/if \[ -L .*; then/if false; then/'
mut_if al-daily-cap      a_flood_is_capped_per_day_across_runs,a_flood_of_one_reason_is_capped_per_reason
mut_sh al-fail-cap       failed_mail_attempts_are_bounded_per_day
mut_py al-drop           a_flood_of_one_reason_is_capped_per_reason
mut_if al-summary        a_flood_of_one_reason_is_capped_per_reason,the_summary_says_how_many_were_suppressed
mut_sh al-discard        planted_entries_cannot_occupy_the_run_window
mut_sh al-discard-unreadable planted_entries_cannot_occupy_the_run_window
run_mut al-numeric-ids   the_user_may_have_a_group_of_another_name '/# mut:al-drop-user$/s/--regid="\$pgid"/--regid="$PUSER"/'
# plain files are classified before they are opened (the read refuses links and FIFOs too, but a planted entry must not use up the window)
run_mut al-classify      the_scan_is_bounded_and_a_real_file_behind_many_planted_names_is_found '/# mut:al-classify$/s/stat.S_ISREG(st.st_mode)/True/'
# an overfull outbox: room is made (and only then: the unknown names above stay), without which an alert listed behind
# the window is never reached
run_mut al-clear-never   a_real_alert_listed_beyond_the_scan_window_is_still_found,clearing_an_overfull_outbox_deletes_nothing_outside_it '/# mut:al-clear-overfull$/s/if over:/if False:/'
run_mut al-clear-always  unknown_names_are_ignored,a_huge_outbox_is_handled '/# mut:al-clear-overfull$/s/if over:/if True:/'
run_mut al-tmp-fresh     an_overfull_outbox_keeps_the_fresh_temporary_files_of_the_puller '/# mut:al-tmp-fresh$/s/if TMPNAME.*:   #/if False:   #/'
run_mut al-tmp-stale     old_and_future_dated_temporary_files_do_not_hold_the_scan_window '/# mut:al-tmp-fresh$/s/ and abs(time.time() - st.st_mtime) < TMPFRESH//'
mut_py al-dir-writable   non_empty_read_only_directories_cannot_hold_the_scan_window,a_read_only_non_empty_directory_with_an_alert_name_is_moved_out
run_mut al-chmod-nofollow making_a_directory_movable_never_follows_a_link '/# mut:al-chmod-nofollow$/s/ | os.O_NOFOLLOW//'
mut_py al-failed-close   non_empty_read_only_directories_cannot_hold_the_scan_window
# root as the "puller's user" is refused twice (the id check, and a root without capabilities cannot read a 0700 directory)
OFF_ROOT_CHECK=(-e '/# mut:al-user-not-root$/s/.*/:/')
OFF_CAPS=(-e '/# mut:al-drop-user$/s/ --inh-caps=-all --bounding-set=-all//')
run_mut al-user-root-all-layers-off the_user_must_not_be_root "${OFF_ROOT_CHECK[@]}" "${OFF_CAPS[@]}"
run_ctl al-user-root-only-check     the_user_must_not_be_root "${OFF_CAPS[@]}"
run_ctl al-user-root-only-caps      the_user_must_not_be_root "${OFF_ROOT_CHECK[@]}"
# a link or FIFO is never read: it is classified in the listing and refused again by the reader (O_NOFOLLOW, plain-file check)
OFF_CLASSIFY=(-e '/# mut:al-classify$/s/stat.S_ISREG(st.st_mode)/True/')
OFF_FNF=(-e '/# mut:al-file-nofollow$/s/ | os.O_NOFOLLOW//')
OFF_REG=(-e '/# mut:al-regular$/s/if not stat.S_ISREG(st.st_mode):/if False:/')
run_mut al-link-all-layers-off symlink_to_a_protected_file_is_not_read "${OFF_CLASSIFY[@]}" "${OFF_FNF[@]}"
run_ctl al-link-only-classify  symlink_to_a_protected_file_is_not_read "${OFF_FNF[@]}"
run_ctl al-link-only-reader    symlink_to_a_protected_file_is_not_read "${OFF_CLASSIFY[@]}"
run_mut al-fifo-all-layers-off fifos_and_directories_do_not_hang_or_send "${OFF_CLASSIFY[@]}" "${OFF_REG[@]}"
run_ctl al-fifo-only-classify  fifos_and_directories_do_not_hang_or_send "${OFF_REG[@]}"
run_ctl al-fifo-only-reader    fifos_and_directories_do_not_hang_or_send "${OFF_CLASSIFY[@]}"
# the file name is checked three times (listing, the bash re-check, the reader); all off must fail, each alone must hold
OFF_NAME_PY=(-e 's|^NAME = re.compile(.*$|NAME = re.compile(r"(.*)-(.*)\\.msg")|')
OFF_NAME_BASH=(-e '/# mut:al-name-bash$/s/.*/  [[ $name =~ ^.*-(.*)\\.msg$ ]] || continue/')
run_mut al-name-all-layers-off unknown_names_are_ignored "${OFF_NAME_PY[@]}" "${OFF_NAME_BASH[@]}"
run_ctl al-name-only-bash      unknown_names_are_ignored "${OFF_NAME_PY[@]}"
run_ctl al-name-only-python    unknown_names_are_ignored "${OFF_NAME_BASH[@]}"

# ---- the install script ------------------------------------------------------------------------------------
use_install
# a check written as `test \` + `|| die` on the next line: the marked line becomes `|| true`
mut_or() { run_mut "$1" "$2" "/# mut:$1\$/s/.*/|| true/"; }
run_mut in-test-mode     path_overrides_are_ignored_outside_test_mode '/# mut:in-test-mode$/s/.*/if true; then/'
mut_sh in-root           refuses_another_operating_system_and_a_plain_user
mut_sh in-os             refuses_another_operating_system_and_a_plain_user
mut_sh in-source         refuses_an_incomplete_staging_directory
mut_or in-alert-path     refuses_missing_backup_alert
run_mut in-enable-guard  enable_waits_for_the_web_server_to_serve_current '/frontend-releases\/current. "\$SHOONYA\/backend/s/grep -q .*yml" 2>\/dev\/null/true/'
mut_or in-enable-caddyfile enable_looks_at_the_running_web_server
mut_sh in-enable-running  enable_looks_at_the_running_web_server
mut_or in-enable-mount    enable_looks_at_the_running_web_server
mut_sh in-env-file        refuses_a_missing_env_file
mut_sh in-frontend-dir    refuses_to_guess_the_live_build_when_frontend_dir_is_set
mut_sh in-dry-releases    refuses_a_releases_directory_owned_by_someone_else,dry_run_reports_what_the_install_would_refuse
mut_sh in-dry-state       dry_run_reports_what_the_install_would_refuse
mut_sh in-dry-live        dry_run_reports_what_the_install_would_refuse
mut_or in-signer-line    refuses_placeholder_signers
mut_or in-signer-real    refuses_placeholder_signers
mut_sh in-signer-none    refuses_placeholder_signers
mut_sh in-app-host       refuses_bad_host_value
mut_sh in-api-host       refuses_bad_host_value
mut_sh in-groups         refuses_an_existing_user_with_groups
run_mut in-shell         refuses_an_existing_user_with_groups '/# mut:in-shell$/s/die 4 "[^"]*"/:/'
mut_sh in-traverse       refuses_a_server_directory_the_puller_user_cannot_enter
mut_sh in-owner          refuses_a_releases_directory_owned_by_someone_else
mut_sh in-sublink        refuses_to_follow_what_the_puller_user_planted
mut_sh in-history        current_missing_after_releases_were_deployed_is_not_migrated_again
mut_or in-live-files     refuses_an_unusable_live_build
mut_or in-live-links     refuses_an_unusable_live_build
mut_sh in-partial        refuses_a_live_build_that_rollback_would_refuse
mut_sh in-modes          fresh_install_creates_user_dirs_copies_and_migrates
mut_sh in-enable         second_run_is_idempotent

echo "mutation proof: $killed/$total killed; layer controls: $ctl_held/$ctl_total held"
[ "$bad" -eq 0 ]
