#!/bin/sh
# Run docker compose for the Linode stack with the right project directory and env file.
#   deploy/linode/compose.sh up -d --build
#   deploy/linode/compose.sh ps
# `up` and `create` are refused, before compose touches anything, while the frontend releases are not there
# (docs/DEPLOY_LINODE.md "Frontend releases (pulled)").
set -eu
ROOT="${SHOONYA_ROOT:-/opt/shoonya}"

# Caddy mounts the releases directory and compose will not create it (create_host_path: false): a plain `up` would
# recreate web and the workers first, fail at Caddy and leave them stopped.
refuse() {
  echo "compose.sh: refused, nothing was touched: $1." >&2
  echo "compose.sh: install the frontend puller first, or put back the docker-compose-linode.yml and deploy/linode/Caddyfile" >&2
  echo "compose.sh: from before it (docs/DEPLOY_LINODE.md, \"Before the puller is installed\")." >&2
  exit 1
}
command=""; value=0
for a in "$@"; do   # the subcommand is the first argument that is neither an option nor an option's value
  if [ "$value" = 1 ]; then value=0; continue; fi
  case "$a" in
    -f|--file|-p|--project-name|--profile|--env-file|--project-directory|--ansi|--progress|--parallel) value=1 ;;
    -*) ;;
    *) command=$a; break ;;
  esac
done
case "$command" in
  up|create)
    if grep -q '^[^#]*FRONTEND_RELEASES_DIR' "$ROOT/backend/docker-compose-linode.yml" 2>/dev/null; then
      releases=${FRONTEND_RELEASES_DIR:-$(sed -n 's/^FRONTEND_RELEASES_DIR=//p' "$ROOT/.env.prod" 2>/dev/null | tail -n 1)}
      releases=${releases:-../frontend-releases}
      case "$releases" in /*) ;; *) releases=$ROOT/backend/$releases ;; esac
      [ -d "$releases" ] || refuse "there is no frontend releases directory"
      if [ ! -e "$releases/current/index.html" ] && [ -e "$ROOT/frontend/index.html" ]; then
        refuse "no release is current, so Caddy would replace the hand-built frontend with nothing"
      fi
    fi ;;
esac

exec docker compose \
  --project-directory "$ROOT/backend" \
  --env-file "$ROOT/.env.prod" \
  -f "$ROOT/backend/docker-compose-linode.yml" \
  "$@"
