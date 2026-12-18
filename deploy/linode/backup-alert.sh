#!/bin/bash
# Email the owner about a backup problem, using the application's own SMTP settings (Django send_mail inside the
# running web container). The recipient is read at run time from ADMIN_EMAIL= in /opt/shoonya/admin-credentials.txt;
# it is never stored in the repository and never printed.
#   echo "details" | backup-alert.sh "Shoonya backup FAILED"
# Exit 0 only if the SMTP server accepted the mail. Also writes a line to the journal (tag shoonya-backup).
set -uo pipefail

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
CREDS="${ADMIN_CREDENTIALS_FILE:-$ROOT/admin-credentials.txt}"
COMPOSE="$ROOT/backend/deploy/linode/compose.sh"
HERE="$(dirname "$(readlink -f "$0")")"

subject="${1:?usage: backup-alert.sh <subject>   (body on stdin)}"
body="$(cat)"
body="$body

Host: $(hostname)
Time: $(date -u +%FT%TZ)"

logger -t shoonya-backup -p user.err -- "ALERT: $subject"

to="$(grep -m1 '^ADMIN_EMAIL=' "$CREDS" 2>/dev/null | cut -d= -f2- | tr -d '\r\n')"
if [ -z "$to" ]; then
  echo "ALERT NOT SENT: no ADMIN_EMAIL in $CREDS" >&2
  logger -t shoonya-backup -p user.err -- "alert mail NOT sent: no recipient"
  exit 1
fi

b64() { printf '%s' "$1" | base64 -w0; }
if { printf '_T = "%s"\n_S = "%s"\n_B = "%s"\n' "$(b64 "$to")" "$(b64 "$subject")" "$(b64 "$body")"
     cat "$HERE/backup_alert.py"; } | "$COMPOSE" exec -T web python manage.py shell; then
  logger -t shoonya-backup -- "alert mail sent"
else
  echo "ALERT NOT SENT (see above)" >&2
  logger -t shoonya-backup -p user.err -- "alert mail NOT sent: SMTP or web container problem"
  exit 1
fi
