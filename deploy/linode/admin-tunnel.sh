#!/bin/sh
# Open the Django admin on http://localhost:8001/admin/ through an SSH tunnel to the web container.
# The admin is not served on the public hostnames. Run this on your own machine:
#   SHOONYA_HOST=172.232.101.109 SHOONYA_KEY=~/.ssh/shoonya_linode deploy/linode/admin-tunnel.sh
# Leave it running while you use the admin; Ctrl-C closes the tunnel.
set -eu
HOST="${SHOONYA_HOST:?set SHOONYA_HOST to the server address}"
KEY="${SHOONYA_KEY:-$HOME/.ssh/id_ed25519}"
LOCAL_PORT="${LOCAL_PORT:-8001}"
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes shoonya@$HOST"
WEB_IP="$($SSH "docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' shoonya-web-1")"
[ -n "$WEB_IP" ] || { echo "could not find the web container" >&2; exit 1; }
echo "Admin: http://localhost:$LOCAL_PORT/admin/   (Ctrl-C to close)"
exec ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ExitOnForwardFailure=yes -N -L "127.0.0.1:$LOCAL_PORT:$WEB_IP:8000" "shoonya@$HOST"
