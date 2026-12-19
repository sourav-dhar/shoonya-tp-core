#!/usr/bin/env bash
# Tests of check-allowed-signers.sh. No Docker needed:  bash deploy/linode/tests/check-allowed-signers.test.sh
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHECK=${CHECK_SCRIPT:-$HERE/check-allowed-signers.sh}
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT

KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UoRDA0tTzRQKW1N7Z9Vqk0cVxcIw'
PLACEHOLDER='# frontend release public key: copied from shoonya-tp-studio ops/release/allowed_signers (3.0-7b)'
pass=0; total=0; failed=()

# expect <name> <exit code> <file content>
expect() {
  local name=$1 want=$2; shift 2
  printf '%s' "$1" > "$T/f"
  local rc=0; bash "$CHECK" "$T/f" >"$T/out" 2>&1 || rc=$?
  total=$((total + 1))
  if [ "$rc" = "$want" ]; then pass=$((pass + 1)); else failed+=("$name (exit $rc, wanted $want: $(head -c 120 "$T/out"))"); fi
}

expect "the placeholder alone is accepted" 0 "$PLACEHOLDER
"
expect "one well-formed line is accepted" 0 "frontend-release namespaces=\"shoonya-frontend-release\" $KEY shoonya-frontend-release
"
expect "a comment, a blank line and a key line are accepted" 0 "$PLACEHOLDER

frontend-release namespaces=\"shoonya-frontend-release\" $KEY
"
expect "an empty file is refused" 1 ""
expect "a file of other comments only is refused" 1 "# some other comment
"
expect "another principal is refused" 1 "someone-else namespaces=\"shoonya-frontend-release\" $KEY
"
expect "another namespace is refused" 1 "frontend-release namespaces=\"git\" $KEY
"
expect "no namespaces option is refused" 1 "frontend-release $KEY
"
expect "an RSA key is refused" 1 "frontend-release namespaces=\"shoonya-frontend-release\" ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC
"
expect "a private key block is refused" 1 "-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAA
-----END OPENSSH PRIVATE KEY-----
"
expect "a bad line next to a good one is refused" 1 "frontend-release namespaces=\"shoonya-frontend-release\" $KEY
junk line
"
expect "a missing file is refused" 1 ""
rm -f "$T/f"; total=$((total + 1))
if bash "$CHECK" "$T/f" >/dev/null 2>&1; then failed+=("a missing file was accepted"); else pass=$((pass + 1)); fi

if [ "$pass" -eq "$total" ]; then echo "PASS $pass/$total"; exit 0; fi
printf 'FAIL %s\n' "${failed[@]}"; echo "FAIL $pass/$total"; exit 1
