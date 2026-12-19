#!/usr/bin/env bash
# Run a test script inside the server's OS (Ubuntu 24.04), with the repository mounted read-only at /w.
#   deploy/linode/tests/run-in-ubuntu.sh deploy/linode/tests/frontend-puller.test.sh [args]
# The image (tag shoonya-deploy-test:24.04-2) is built on first use: openssh-client, curl, python3, util-linux
# (flock, setpriv), openssl (a throwaway TLS certificate for the post-swap check test), shellcheck, and a system user `fpuller` that stands in for the server's unprivileged user.
# Environment passed through when set: CASE (comma-separated test names), PULLER_SCRIPT (script under test).
# Uses a uniquely named container that is removed on exit; no compose project, no published port, no network at all
# (--network none: the tests only talk to the loopback interface).
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: $0 <test script relative to the repository root> [args]" >&2; exit 2; }
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
image=shoonya-deploy-test:24.04-2

if ! docker image inspect "$image" >/dev/null 2>&1; then
  docker build -q -t "$image" - >/dev/null <<'DOCKERFILE'
FROM ubuntu:24.04
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      openssh-client curl python3 util-linux shellcheck ca-certificates openssl >/dev/null \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --no-create-home --shell /usr/sbin/nologin fpuller
DOCKERFILE
fi

script=$1; shift
exec docker run --rm --network none --name "shoonya-deploy-test-$$-$RANDOM" \
  -v "$repo":/w:ro -e CASE -e PULLER_SCRIPT \
  "$image" bash "/w/$script" "$@"
