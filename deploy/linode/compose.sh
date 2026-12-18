#!/bin/sh
# Run docker compose for the Linode stack with the right project directory and env file.
#   deploy/linode/compose.sh up -d --build
#   deploy/linode/compose.sh ps
set -eu
ROOT="${SHOONYA_ROOT:-/opt/shoonya}"
exec docker compose \
  --project-directory "$ROOT/backend" \
  --env-file "$ROOT/.env.prod" \
  -f "$ROOT/backend/docker-compose-linode.yml" \
  "$@"
