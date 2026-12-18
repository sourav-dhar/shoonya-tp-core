#!/bin/bash
# Run by shoonya-backup-failed.service (OnFailure= of the nightly backup): leave a marker file next to the backups,
# write a journal line at error priority, and email the owner. backup.sh removes the marker after a good run.
set -uo pipefail
BACKUP_DIR="${BACKUP_DIR:-/var/backups/shoonya}"
HERE="$(dirname "$(readlink -f "$0")")"

mkdir -p "$BACKUP_DIR"
echo "$(date -u +%FT%TZ) nightly backup FAILED, see: journalctl -u shoonya-backup.service" > "$BACKUP_DIR/BACKUP_FAILED"
echo "shoonya backup FAILED" | systemd-cat -t shoonya-backup -p err

{
  echo "The nightly Shoonya backup (database dump, encryption or upload to Google Cloud Storage) failed."
  echo "The previous good backups are untouched. Last lines of the run:"
  echo
  journalctl -u shoonya-backup.service -n 20 --no-pager -o cat 2>/dev/null
  echo
  echo "Investigate: journalctl -u shoonya-backup.service ; then run: sudo systemctl start shoonya-backup.service"
} | "$HERE/backup-alert.sh" "Shoonya backup FAILED"
