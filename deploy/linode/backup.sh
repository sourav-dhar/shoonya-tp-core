#!/bin/bash
# Nightly Postgres backup: compressed pg_dump into /var/backups/shoonya, 14-day retention.
# Run by shoonya-backup.timer (as root); safe to run by hand: sudo /opt/shoonya/backend/deploy/linode/backup.sh
# After the local dump succeeds it is encrypted with age and uploaded to Google Cloud Storage by backup-offsite.sh
# (see "Off-box backups (Google Cloud Storage)" in docs/DEPLOY_LINODE.md). Set SHOONYA_OFFSITE=off to skip that step.
# Persistent state: only the Postgres volume holds user data (no uploads or media volumes exist), so the dump is
# the whole backup. Secret files (.env.prod, smtp.env, admin-credentials.txt, key files) are never included.
set -euo pipefail
umask 077

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/shoonya}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
COMPOSE="$ROOT/backend/deploy/linode/compose.sh"

mkdir -p "$BACKUP_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$BACKUP_DIR/shoonya-$stamp.sql.gz"
tmp="$out.partial"
trap 'rm -f "$tmp"' EXIT

# pg_dump runs inside the db container; credentials come from that container's own environment.
"$COMPOSE" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --clean --if-exists' </dev/null \
  | gzip -9 > "$tmp"

# Refuse to keep a truncated or empty dump.
gzip -t "$tmp"
size="$(stat -c %s "$tmp")"
if [ "$size" -lt 1024 ]; then
  echo "backup too small ($size bytes), discarding" >&2
  exit 1
fi

mv "$tmp" "$out"
trap - EXIT

# Retention: delete dumps older than RETENTION_DAYS days.
find "$BACKUP_DIR" -maxdepth 1 -name 'shoonya-*.sql.gz' -type f -mtime "+$RETENTION_DAYS" -delete

echo "backup ok: $out ($size bytes)"

# Off-box copy: encrypt and upload. A failure here fails the whole run (exit non-zero), which raises the alert mail.
if [ "${SHOONYA_OFFSITE:-on}" = "off" ]; then
  echo "off-box upload skipped (SHOONYA_OFFSITE=off)"
else
  "$(dirname "$(readlink -f "$0")")/backup-offsite.sh" "$out"
fi

# Only a fully successful run (local dump and upload) clears the failure marker.
rm -f "$BACKUP_DIR/BACKUP_FAILED"
