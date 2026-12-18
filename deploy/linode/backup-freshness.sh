#!/bin/bash
# Alert when the newest object under gs://<bucket>/db/ is older than MAX_AGE_HOURS (default 26), when the bucket holds
# no backup at all, or when the check itself cannot run. Uses the same read-capable service account as the upload.
# Run every few hours by shoonya-backup-freshness.timer. Repeat alerts are spaced at least ALERT_REPEAT_HOURS apart.
# Rehearse: sudo MAX_AGE_HOURS=0 STATE_DIR=/tmp/fresh-test backup-freshness.sh   (alerts although the backup is fine)
set -uo pipefail
umask 077

# shellcheck source=backup-common.sh
. "$(dirname "$(readlink -f "$0")")/backup-common.sh"
HERE="$(dirname "$(readlink -f "$0")")"
MAX_AGE_HOURS="${MAX_AGE_HOURS:-26}"
ALERT_REPEAT_HOURS="${ALERT_REPEAT_HOURS:-12}"
STATE_DIR="${STATE_DIR:-/var/lib/shoonya-backup}"
STATE_FILE="$STATE_DIR/freshness-last-alert"
mkdir -p "$STATE_DIR"

alert() {  # alert <subject> <body>; honours the repeat spacing
  if [ -f "$STATE_FILE" ] && [ -n "$(find "$STATE_FILE" -mmin "-$((ALERT_REPEAT_HOURS * 60))" 2>/dev/null)" ]; then
    echo "$1 (alert suppressed: one was sent in the last ${ALERT_REPEAT_HOURS}h)"
    return 0
  fi
  if printf '%s\n' "$2" | "$HERE/backup-alert.sh" "$1"; then touch "$STATE_FILE"; fi
}

if ! msg="$(offsite_preflight 2>&1)"; then
  alert "Shoonya backup freshness check could NOT run" "The off-box backup check is misconfigured: $msg"
  exit 1
fi

list="$(rclone lsjson -R --files-only "gcs:$GCS_BUCKET/$GCS_PREFIX" 2>&1)"; rc=$?
if [ "$rc" -eq 3 ]; then list="[]"; rc=0; fi      # prefix does not exist yet = no backups
if [ "$rc" -ne 0 ]; then
  echo "freshness check could not list the bucket (rclone exit $rc)" >&2
  alert "Shoonya backup freshness check could NOT run" "Listing gs://$GCS_BUCKET/$GCS_PREFIX failed (rclone exit $rc). Check the service-account key, the bucket and the network."
  exit 1
fi

result="$(printf '%s' "$list" | python3 -c '
import datetime, json, sys
items = json.load(sys.stdin)
if not items:
    print("NONE"); sys.exit(0)
def parse(t):
    t = t.rstrip("Z").split(".")[0]
    return datetime.datetime.strptime(t, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
newest = max(items, key=lambda i: parse(i["ModTime"]))
age = (datetime.datetime.now(datetime.timezone.utc) - parse(newest["ModTime"])).total_seconds() / 3600.0
print("%.2f %s %d %s" % (age, newest["ModTime"], newest["Size"], newest["Path"]))
')"

if [ "$result" = "NONE" ]; then
  alert "Shoonya backup STALE: no backup in the bucket" "gs://$GCS_BUCKET/$GCS_PREFIX contains no objects."
  exit 1
fi
read -r age mod size path <<<"$result"
if python3 -c 'import sys; sys.exit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)' "$age" "$MAX_AGE_HOURS"; then
  alert "Shoonya backup STALE: newest off-box backup is ${age}h old" "The newest object in gs://$GCS_BUCKET/$GCS_PREFIX is $path ($size bytes), written $mod, which is ${age} hours ago (limit ${MAX_AGE_HOURS}h). The nightly backup or upload has probably been failing; see journalctl -u shoonya-backup.service."
  exit 1
fi
rm -f "$STATE_FILE"
echo "freshness ok: newest backup $path is ${age}h old (limit ${MAX_AGE_HOURS}h)"
