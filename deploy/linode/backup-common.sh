# Shared settings for the off-box backup scripts (sourced, not executed).
# Reads /etc/shoonya/backup.conf (root-owned, not secret: it only names the bucket) and builds the rclone
# remote "gcs:" from environment variables, so no rclone.conf is needed and no secret is written anywhere.
# An environment variable GCS_BUCKET overrides the file (used to rehearse failures).

ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
BACKUP_CONF="${SHOONYA_BACKUP_CONF:-/etc/shoonya/backup.conf}"

_env_bucket="${GCS_BUCKET-}"
# shellcheck disable=SC1090
[ -r "$BACKUP_CONF" ] && . "$BACKUP_CONF"
[ -n "$_env_bucket" ] && GCS_BUCKET="$_env_bucket"
unset _env_bucket

GCS_BUCKET="${GCS_BUCKET:-}"
GCS_PREFIX="${GCS_PREFIX:-db}"
GCS_KEY_FILE="${GCS_KEY_FILE:-$ROOT/gcs-backup-key.json}"
AGE_RECIPIENT_FILE="${AGE_RECIPIENT_FILE:-/etc/shoonya/backup-recipient.txt}"

export RCLONE_CONFIG_GCS_TYPE="google cloud storage"
export RCLONE_CONFIG_GCS_SERVICE_ACCOUNT_FILE="$GCS_KEY_FILE"
export RCLONE_CONFIG_GCS_BUCKET_POLICY_ONLY=true      # the bucket uses uniform bucket-level access
export RCLONE_CONFIG_GCS_NO_CHECK_BUCKET=true         # the writer role has no bucket-level permissions
export RCLONE_LOG_LEVEL=ERROR

offsite_preflight() {
  [ -n "$GCS_BUCKET" ] || { echo "GCS_BUCKET is not set (see $BACKUP_CONF)" >&2; return 1; }
  [ -r "$GCS_KEY_FILE" ] || { echo "service-account key file not readable: $GCS_KEY_FILE" >&2; return 1; }
  [ -r "$AGE_RECIPIENT_FILE" ] || { echo "age recipient file not readable: $AGE_RECIPIENT_FILE" >&2; return 1; }
  command -v age >/dev/null || { echo "age is not installed (apt install age)" >&2; return 1; }
  command -v rclone >/dev/null || { echo "rclone is not installed (apt install rclone)" >&2; return 1; }
  command -v python3 >/dev/null || { echo "python3 is not installed" >&2; return 1; }
}
