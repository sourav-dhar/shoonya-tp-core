#!/usr/bin/env bash
# Run a test script inside Ubuntu 24.04 with systemd as PID 1, the repository mounted read-only at /w.
#   deploy/linode/tests/run-in-systemd.sh deploy/linode/tests/units-boot.test.sh
# Uses the image of run-in-ubuntu.sh (kernel- and clock-touching units are masked in it). systemd needs a privileged
# container: it gets its own cgroup namespace, no network and no published port, a unique name, and is removed on exit.
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: $0 <test script relative to the repository root> [args]" >&2; exit 2; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../../.." && pwd)
"$here/run-in-ubuntu.sh" --build-only
image=$(sed -n 's/^image=//p' "$here/run-in-ubuntu.sh")
name=shoonya-systemd-test-$$-$RANDOM

trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker run -d --privileged --cgroupns=private --network none --tmpfs /run --tmpfs /run/lock --name "$name" \
  -v "$repo":/w:ro "$image" /usr/lib/systemd/systemd >/dev/null
state=""
for _ in $(seq 1 60); do
  state=$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)
  case "$state" in running|degraded) break ;; esac
  sleep 1
done
case "$state" in running|degraded) ;; *) echo "FAIL systemd did not boot in the container (state: ${state:-none})" >&2; docker logs "$name" 2>&1 | tail -n 20 >&2; exit 1 ;; esac
script=$1; shift
docker exec -e UNITS_DIR "$name" bash "/w/$script" "$@"
