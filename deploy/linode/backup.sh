#!/bin/bash
# Nightly Postgres backup: compressed pg_dump into /var/backups/shoonya, 14-day retention.
# Run by shoonya-backup.timer (as root); safe to run by hand: sudo /opt/shoonya/backend/deploy/linode/backup.sh
# Off-box copies are NOT done here yet (follow-up: sync BACKUP_DIR to a GCS / object-storage bucket).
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
rm -f "$BACKUP_DIR/BACKUP_FAILED"

# Retention: delete dumps older than RETENTION_DAYS days.
find "$BACKUP_DIR" -maxdepth 1 -name 'shoonya-*.sql.gz' -type f -mtime "+$RETENTION_DAYS" -delete

echo "backup ok: $out ($size bytes)"
