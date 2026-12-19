#!/usr/bin/env bash
# Check the committed allowed-signers file for the frontend release key. CI runs it on every pull request.
#   check-allowed-signers.sh <file>
# Every non-comment line must be `frontend-release namespaces="shoonya-frontend-release" ssh-ed25519 <base64>
# [comment]`. At least one such line must exist, OR the file must hold only the placeholder comment (so the puller can
# merge before the release key exists; the puller then refuses every release because nothing verifies).
# Exit 0 on a good file (prints `allowed-signers: OK` or `allowed-signers: placeholder`), 1 otherwise.
set -euo pipefail

file=${1:-}
[ -n "$file" ] && [ -f "$file" ] || { echo "allowed-signers: no such file: ${file:-<none>}" >&2; exit 1; }

placeholder='# frontend release public key: copied from shoonya-tp-studio ops/release/allowed_signers (3.0-7b)'
line_re='^frontend-release namespaces="shoonya-frontend-release" ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$'

keys=0; has_placeholder=0; n=0
while IFS= read -r line || [ -n "$line" ]; do
  n=$((n + 1))
  case "$line" in
    '') continue ;;
    "$placeholder") has_placeholder=1; continue ;;
    '#'*) continue ;;
  esac
  if [[ $line =~ $line_re ]]; then
    keys=$((keys + 1))
  else
    echo "allowed-signers: line $n is not a frontend-release ed25519 key line for the shoonya-frontend-release namespace" >&2
    exit 1
  fi
done < "$file"

if [ "$keys" -gt 0 ]; then echo "allowed-signers: OK ($keys key line(s))"; exit 0; fi
if [ "$has_placeholder" -eq 1 ]; then echo "allowed-signers: placeholder"; exit 0; fi
echo "allowed-signers: no key line and no placeholder comment" >&2
exit 1
