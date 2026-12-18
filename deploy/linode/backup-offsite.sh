#!/bin/bash
# Encrypt one database dump with age and upload it to the GCS backup bucket, then verify the upload.
#   backup-offsite.sh /var/backups/shoonya/shoonya-<stamp>.sql.gz
# Called by backup.sh after the local dump succeeded. Only the encrypted ".age" file leaves the server; it is
# encrypted to the PUBLIC key in /etc/shoonya/backup-recipient.txt, so the server cannot decrypt it.
# Object name: gs://<bucket>/db/YYYY/MM/<dump name>.age
set -euo pipefail
umask 077

# shellcheck source=backup-common.sh
. "$(dirname "$(readlink -f "$0")")/backup-common.sh"

dump="${1:?usage: backup-offsite.sh <dump.sql.gz>}"
[ -f "$dump" ] || { echo "dump not found: $dump" >&2; exit 1; }
offsite_preflight

base="$(basename "$dump")"
stamp="${base#shoonya-}"; stamp="${stamp%%.*}"            # 20261218T023000Z
year="${stamp:0:4}"; month="${stamp:4:2}"
case "$year$month" in *[!0-9]*|"") echo "cannot derive year/month from $base" >&2; exit 1 ;; esac
dest_dir="$GCS_PREFIX/$year/$month"
dest_name="$base.age"

enc="$dump.age.partial"
trap 'rm -f "$enc"' EXIT

age -R "$AGE_RECIPIENT_FILE" -o "$enc" "$dump"
[ "$(head -c 21 "$enc")" = "age-encryption.org/v1" ] || { echo "encrypted file has no age header" >&2; exit 1; }
local_size="$(stat -c %s "$enc")"
local_md5="$(md5sum "$enc" | cut -d' ' -f1)"

# The writer role can create objects but not overwrite or delete them. rclone also checks the hash itself.
rclone copyto "$enc" "gcs:$GCS_BUCKET/$dest_dir/$dest_name"

# Independent verification: list the object and compare size and MD5 with the local encrypted file.
remote="$(rclone lsjson --hash --files-only --include "/$dest_name" "gcs:$GCS_BUCKET/$dest_dir")"
printf '%s' "$remote" | python3 -c '
import json, sys
size, md5 = int(sys.argv[1]), sys.argv[2]
items = json.load(sys.stdin)
if len(items) != 1:
    sys.exit("verify FAILED: expected exactly one remote object, found %d" % len(items))
o = items[0]
if o["Size"] != size:
    sys.exit("verify FAILED: size local=%d remote=%d" % (size, o["Size"]))
if o.get("Hashes", {}).get("md5") != md5:
    sys.exit("verify FAILED: md5 differs")
' "$local_size" "$local_md5"

echo "offsite ok: gs://$GCS_BUCKET/$dest_dir/$dest_name ($local_size bytes, size and md5 verified)"
