#!/usr/bin/env bash
# Static checks of the three systemd units of the frontend puller. Runs inside Ubuntu 24.04 as root:
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/units.test.sh
# 1. systemd-analyze verify says nothing; 2. the settings the design depends on are exactly as written here;
# 3. systemd-analyze security rates both services at most 3.0. Prints PASS 3/3, or FAIL lines and exits 1.
# Behaviour under a real systemd (sandbox, "+" ExecStartPost, OnFailure, the timer) is units-boot.test.sh.
# UNITS_DIR=<dir> checks another copy of the units.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
UNITS_DIR=${UNITS_DIR:-$HERE/..}
S=frontend-puller.service; F=frontend-puller-failed.service; TM=frontend-puller.timer
LIB=/usr/local/lib/shoonya

[ "$(id -u)" -eq 0 ] || { echo "FAIL run it as root in the test container" >&2; exit 1; }
command -v systemd-analyze >/dev/null || { echo "FAIL systemd-analyze is missing from the test image" >&2; exit 1; }
# this test writes a user and stubs to system paths: only ever in a throwaway container
[ -e /.dockerenv ] || { echo "FAIL not in a container: refusing to touch this system" >&2; exit 1; }

T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
CASE_FAILS=0; passed=0; total=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; fi
}

# the lines of one section of a unit, without comments and blank lines
section() { awk -v want="[$2]" '/^\[/{on = ($0 == want); next} on && !/^[[:space:]]*(#|;|$)/' "$UNITS_DIR/$1"; }
has() { grep -qxF -- "$3" <<<"$(section "$1" "$2")" || fail "$1 [$2] lacks '$3'"; }
# every line of a setting, in order (a repeated setting adds to the first one, so the whole list is compared)
is() { local got; got=$(section "$1" "$2" | grep "^$3=" || true); [ "$got" = "$3=$4" ] || fail "$1 [$2] $3: expected '$3=$4', got '$(printf '%s' "$got" | tr '\n' '|')'"; }
none() { ! grep -q "^$3=" <<<"$(section "$1" "$2")" || fail "$1 [$2] must not set $3="; }

units_verify_clean() {
  id shoonya-frontend >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --user-group shoonya-frontend
  mkdir -p "$LIB" /etc/shoonya "$T/u" /opt/shoonya/backend/docs
  local f out
  for f in frontend-puller.sh frontend-puller-alert.sh; do [ -x "$LIB/$f" ] || printf '#!/bin/sh\n' > "$LIB/$f"; chmod 755 "$LIB/$f"; done
  for f in $S $F $TM; do cp "$UNITS_DIR/$f" "$T/u/$f" || { fail "no such unit: $f"; return; }; done
  out=$(systemd-analyze verify --man=no "$T/u/$S" "$T/u/$F" "$T/u/$TM" 2>&1) || fail "systemd-analyze verify failed"
  [ -z "$out" ] || fail "systemd-analyze verify says: $(printf '%s' "$out" | head -n 5 | tr '\n' '|')"
}

# the settings both services must carry (user, sandbox, environment, the alert helper run as root by "+")
common_settings() {
  local u=$1
  is "$u" Service Type oneshot
  is "$u" Service User shoonya-frontend
  is "$u" Service Group shoonya-frontend
  is "$u" Service EnvironmentFile /etc/shoonya/frontend-puller.conf
  is "$u" Service Environment FRONTEND_ALLOWED_SIGNERS=/etc/shoonya/frontend-release.allowed_signers
  is "$u" Service ExecStartPost "+$LIB/frontend-puller-alert.sh"
  is "$u" Service ProtectSystem strict
  is "$u" Service ReadWritePaths '/opt/shoonya/frontend-releases /opt/shoonya/frontend-state'
  is "$u" Service NoNewPrivileges yes
  is "$u" Service CapabilityBoundingSet ''
  is "$u" Service UMask 0022
  local k
  for k in ProtectHome PrivateTmp PrivateDevices ProtectKernelTunables ProtectKernelModules ProtectKernelLogs \
           ProtectControlGroups ProtectClock ProtectHostname RestrictNamespaces RestrictRealtime RestrictSUIDSGID \
           LockPersonality MemoryDenyWriteExecute; do is "$u" Service "$k" yes; done
  is "$u" Service ProtectProc invisible
  is "$u" Service RestrictAddressFamilies 'AF_INET AF_INET6 AF_UNIX'
  is "$u" Service SystemCallArchitectures native
  is "$u" Service SystemCallFilter @system-service
  is "$u" Service MemoryMax 512M
  for k in SupplementaryGroups AmbientCapabilities ExecStartPre ExecStopPost ExecStop ExecReload PermissionsStartOnly DynamicUser; do
    none "$u" Service "$k"
  done
  # the only command that runs with full privileges is the fixed helper path
  [ "$(section "$u" Service | grep -cE '^Exec[A-Za-z]*=[@:|-]*[+!]')" = 1 ] || fail "$u: exactly one command may run with full privileges"
}

units_settings() {
  common_settings $S
  common_settings $F
  is $S Service ExecStart "$LIB/frontend-puller.sh pull"
  is $F Service ExecStart "$LIB/frontend-puller.sh crash-alert"
  is $S Service SuccessExitStatus '10 11 12 13 14 15 16 17'
  is $S Service TimeoutStartSec 15min
  is $S Service Nice 10
  is $S Service IOSchedulingClass idle
  is $S Unit OnFailure $F
  is $S Unit After network-online.target
  is $S Unit Wants network-online.target
  none $F Unit OnFailure
  none $F Service SuccessExitStatus
  is $TM Timer OnBootSec 3min
  is $TM Timer OnUnitActiveSec 5min
  is $TM Timer RandomizedDelaySec 30
  is $TM Timer AccuracySec 30s
  none $TM Timer Unit
  has $TM Install WantedBy=timers.target
  local u
  for u in $S $F; do ! grep -q '^\[Install\]' "$UNITS_DIR/$u" || fail "$u must not be enabled by itself"; done
}

units_exposure_at_most_3() {
  local u score
  for u in $S $F; do
    score=$(systemd-analyze security --offline=yes "$UNITS_DIR/$u" 2>/dev/null | sed -n 's/.*Overall exposure level for .*: \([0-9.]*\) .*/\1/p')
    if [ -z "$score" ]; then fail "no exposure score for $u"; continue; fi
    echo "exposure of $u: $score"
    awk -v s="$score" 'BEGIN { exit !(s <= 3.0) }' || fail "$u: exposure $score is above 3.0"
  done
}

run_case units_verify_clean
run_case units_settings
run_case units_exposure_at_most_3
if [ "$passed" = "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAILED $((total - passed)) of $total"; exit 1
