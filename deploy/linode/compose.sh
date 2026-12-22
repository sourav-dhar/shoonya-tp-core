#!/bin/sh
# Run docker compose for the Linode stack with the right project directory and env file.
#   deploy/linode/compose.sh up -d --build
#   deploy/linode/compose.sh ps
# `up`, `create`, `down` and `rm` are refused, before compose touches anything, while Caddy could not be created: the
# frontend releases are not there, or the Caddyfile is from before them (docs/DEPLOY_LINODE.md "Frontend releases
# (pulled)"). `stop`, `start` and `restart` always work.
set -eu
ROOT="${SHOONYA_ROOT:-/opt/shoonya}"

# Caddy mounts the releases directory and compose will not create it (create_host_path: false): a plain `up` would
# recreate web and the workers first, fail at Caddy and leave them stopped, and `down` or `rm` would remove containers
# that cannot be created again.
refuse() {
  echo "compose.sh: refused, nothing was touched: $1." >&2
  echo "compose.sh: install the frontend puller first, or put back the docker-compose-linode.yml and deploy/linode/Caddyfile" >&2
  echo "compose.sh: from before it (docs/DEPLOY_LINODE.md, \"Before the puller is installed\")." >&2
  echo "compose.sh: containers that are only stopped are started again with: deploy/linode/compose.sh start" >&2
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
  up|create|down|rm)
    if grep -q '^[^#]*FRONTEND_RELEASES_DIR' "$ROOT/backend/docker-compose-linode.yml" 2>/dev/null; then
      grep -q '^[^#]*FRONTEND_ROOT' "$ROOT/backend/deploy/linode/Caddyfile" 2>/dev/null \
        || refuse "deploy/linode/Caddyfile is from before the puller and docker-compose-linode.yml is not"
      # as compose reads it: the shell's value first, else the last one of .env.prod, without its quotes
      releases=${FRONTEND_RELEASES_DIR:-$(sed -n 's/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}FRONTEND_RELEASES_DIR=//p' "$ROOT/.env.prod" 2>/dev/null | tail -n 1 | tr -d '\r')}
      case "$releases" in
        \"*\") releases=${releases#\"}; releases=${releases%\"} ;;
        \'*\') releases=${releases#\'}; releases=${releases%\'} ;;
      esac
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
