#!/usr/bin/env bash
# End to end under a real systemd: the install script at the REAL paths, then the shipped units. Run with
#   deploy/linode/tests/run-in-systemd.sh deploy/linode/tests/units-boot.test.sh
# Releases are fake, signed with a throwaway key and served from file:// URLs; the post-swap check talks to a small
# HTTPS server on the loopback port 443 with a throwaway certificate; the mail program is a stub that records what it
# was given. Only the test hooks of the puller are added to the units (a drop-in); nothing else of them is changed.
# The steps build on each other. Prints PASS <n>/<total> or FAIL lines. UNITS_DIR=<dir> installs other unit files.
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
UNITS_DIR=${UNITS_DIR:-$HERE/..}
[ "$(id -u)" -eq 0 ] && [ -e /.dockerenv ] && [ "$(ps -o comm= 1)" = systemd ] \
  || { echo "FAIL run it through run-in-systemd.sh (a throwaway container with systemd as PID 1)" >&2; exit 1; }

U=shoonya-frontend
ZERO=frontend-00000000-0000-0000000
TB=frontend-20261202-1000-bbbbbbb
TC=frontend-20261203-1000-ccccccc
ROOT=/opt/shoonya; REL=$ROOT/frontend-releases; STATE=$ROOT/frontend-state
MAIL=/var/log/fake-mail.log
S=frontend-puller.service; F=frontend-puller-failed.service

CASE_FAILS=0; passed=0; total=0
fail() { echo "  - $*"; CASE_FAILS=$((CASE_FAILS + 1)); }
assert_eq() { [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"; }
run_case() {
  CASE_FAILS=0; total=$((total + 1)); echo "== $1"; "$1"
  if [ "$CASE_FAILS" = 0 ]; then passed=$((passed + 1)); else echo "FAIL $1"; journalctl -n 30 --no-pager -o cat -u $S -u $F 2>/dev/null | sed 's/^/    | /'; fi
}
current() { readlink "$REL/current" 2>/dev/null | sed 's|^releases/||' || true; }
prop() { systemctl show "$1" -p "$2" --value; }
# systemd unloads an idle unit, and `systemctl show` then answers with defaults: how a run ended is recorded by an
# ExecStopPost added for the test, and what ran is read from the journal after a remembered position
ran() { cat "/srv/exit/$1" 2>/dev/null || echo "(never ran)"; }
mark() { journalctl -n 0 --show-cursor --no-pager 2>/dev/null | sed -n 's/^-- cursor: //p'; }
since() { journalctl --after-cursor="$1" -u "$2" -o cat --no-pager 2>/dev/null; }
mails() { cat "$MAIL" 2>/dev/null | grep -c "^SUBJECT:$1\$" || true; }
outbox() { find "$STATE/outbox" -maxdepth 1 -name '*.msg' | wc -l | tr -d ' '; }
# the commands of the runbook, run the way the runbook writes them
operator() {
  systemd-run --quiet --wait --pipe --collect --uid=$U --gid=$U -p EnvironmentFile=/etc/shoonya/frontend-puller.conf \
    /usr/local/lib/shoonya/frontend-puller.sh "$@" 2>&1
}

# ---- the fake server --------------------------------------------------------------------------------------
mkdir -p $ROOT/backend/deploy/linode /srv/rel /srv/tls /root/keys /srv/staging/deploy/linode
cat > $ROOT/backend/deploy/linode/backup-alert.sh <<SH
#!/bin/sh
# stands in for the backend's mail path; it must be run as root (the real one needs docker and a root-only file)
{ echo "SUBJECT:\$1"; echo "UID:\$(id -u)"; sed 's/^/B|/'; } >> $MAIL
SH
chmod 755 $ROOT/backend/deploy/linode/backup-alert.sh
: > $ROOT/backend/deploy/linode/backup_alert.py
cp "$HERE/../../../docker-compose-linode.yml" $ROOT/backend/
cp "$HERE/../Caddyfile" $ROOT/backend/deploy/linode/Caddyfile
# a stand-in for docker: the running caddy container, as `install --enable` asks about it
cat > /usr/local/bin/docker <<SH
#!/bin/sh
case "\$1" in ps) echo 0123456789ab ;; inspect) echo "/srv/frontend-releases $REL" ;; *) exit 1 ;; esac
SH
chmod 755 /usr/local/bin/docker
printf 'APP_HOST=app.example.invalid\nAPI_HOST=api.example.invalid\n' > $ROOT/.env.prod; chmod 600 $ROOT/.env.prod
ssh-keygen -q -t ed25519 -N "" -f /root/keys/trusted -C test </dev/null
ssh-keygen -q -t ed25519 -N "" -f /root/keys/other -C test </dev/null
release() { local tag=$1; shift; "$HERE/make-fake-release.sh" /srv/rel "$tag" --key /root/keys/trusted "$@" >/tmp/maker.log 2>&1 || { cat /tmp/maker.log; exit 1; }; }
release frontend-20261201-1000-aaaaaaa --chunk-prefix old
mkdir -p $ROOT/frontend; tar -xzf /srv/rel/download/frontend-20261201-1000-aaaaaaa/*.tar.gz -C $ROOT/frontend
for f in frontend-puller.sh frontend-puller-alert.sh frontend-archive.py; do cp "$HERE/../$f" /srv/staging/deploy/linode/; done
for f in $S $F frontend-puller.timer; do cp "$UNITS_DIR/$f" /srv/staging/deploy/linode/; done
cp "$HERE/../../../docker-compose-linode.yml" /srv/staging/
printf 'frontend-release namespaces="shoonya-frontend-release" %s\n' "$(cut -d' ' -f1,2 /root/keys/trusted.pub)" > /srv/staging/deploy/linode/frontend-release.allowed_signers

# the web server: HTTPS on the loopback port 443, serving whatever `current` points at
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout /srv/tls/key.pem -out /srv/tls/cert.pem -subj /CN=app.example.invalid \
  -addext subjectAltName=DNS:app.example.invalid >/dev/null 2>&1
cat > /srv/tls/server.py <<'PY'
import functools, http.server, ssl
h = functools.partial(http.server.SimpleHTTPRequestHandler, directory='/opt/shoonya/frontend-releases/current')
s = http.server.ThreadingHTTPServer(('127.0.0.1', 443), h)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain('/srv/tls/cert.pem', '/srv/tls/key.pem')
s.socket = c.wrap_socket(s.socket, server_side=True); s.serve_forever()
PY
chmod -R a+rX /srv
ip link set lo up 2>/dev/null || true
systemd-run --quiet --unit=fake-web /usr/bin/python3 /srv/tls/server.py

# only the puller's test hooks are added to the shipped units
for u in $S $F; do
  mkdir -p "/etc/systemd/system/$u.d"
  printf '[Service]\nEnvironment=FRONTEND_TEST_MODE=1 FRONTEND_PULLER_API=file:///srv/rel/latest.json FRONTEND_ASSET_URL_PREFIX=file:///srv/rel/download/ FRONTEND_CURL_PROTO==file FRONTEND_HTTP_CHECK_CACERT=/srv/tls/cert.pem FRONTEND_CHECK_SLEEP=1\n' \
    > "/etc/systemd/system/$u.d/test-hooks.conf"
  printf '[Service]\nExecStopPost=+/bin/sh -c '"'"'echo "$$SERVICE_RESULT $$EXIT_STATUS" > /srv/exit/%%n'"'"'\n' > "/etc/systemd/system/$u.d/record.conf"
done
mkdir -p /srv/exit

# ---- the steps --------------------------------------------------------------------------------------------

install_at_the_real_paths() {
  local out
  out=$(bash "$HERE/../frontend-puller-install.sh" --source /srv/staging 2>&1) || { fail "install failed: $out"; return; }
  assert_eq "$(current)" "$ZERO" "current after the install"
  assert_eq "$(prop frontend-puller.timer ActiveState)" inactive "the timer is not started without --enable"
  assert_eq "$(prop $S LoadState)" loaded "the service"
}

a_run_deploys_and_passes_the_post_swap_check() {
  release $TB
  systemctl start $S || { fail "the service failed"; return; }
  assert_eq "$(current)" $TB "current"
  assert_eq "$(ran $S)" "success 0" "how the run ended"
  grep -qx "post-swap check passed for $TB" <<<"$(journalctl -u $S -o cat --no-pager)" || fail "no post-swap check in the journal"
  assert_eq "$(mails '.*')" 0 "mails"
}

# the shipped sandbox, probed by running another command inside the unit
the_sandbox_holds() {
  cat > /srv/probe.sh <<'SH'
#!/bin/sh
for d in /opt/shoonya /opt/shoonya/frontend /opt/shoonya/backend /etc /etc/shoonya /usr/local/lib/shoonya /var/lib /run /var/tmp /tmp /srv/anyone /opt/shoonya/frontend-releases /opt/shoonya/frontend-state; do
  if touch "$d/.probe" 2>/dev/null; then echo "write $d yes"; rm -f "$d/.probe"; else echo "write $d no"; fi
done
grep -E '^(CapEff|CapBnd|NoNewPrivs):' /proc/self/status | tr -d '\t'
echo "groups $(id -nG)"
if cat /opt/shoonya/.env.prod >/dev/null 2>&1; then echo "env readable"; else echo "env unreadable"; fi
SH
  chmod 755 /srv/probe.sh
  mkdir -p /srv/anyone; chmod 1777 /srv/anyone   # permissions allow it: only ProtectSystem=strict can refuse the write
  printf '[Service]\nExecStart=\nExecStart=/srv/probe.sh\nExecStartPost=\n' > /etc/systemd/system/$S.d/zz-probe.conf
  local at out
  systemctl daemon-reload; at=$(mark); systemctl start $S || fail "the probe did not run"
  journalctl --sync; out=$(since "$at" $S)
  rm /etc/systemd/system/$S.d/zz-probe.conf; systemctl daemon-reload
  local want
  for want in 'write /opt/shoonya no' 'write /opt/shoonya/frontend no' 'write /opt/shoonya/backend no' 'write /etc no' \
      'write /etc/shoonya no' 'write /usr/local/lib/shoonya no' 'write /var/lib no' 'write /run no' 'write /srv/anyone no' \
      'write /opt/shoonya/frontend-releases yes' 'write /opt/shoonya/frontend-state yes' 'write /tmp yes' \
      'CapEff:0000000000000000' 'CapBnd:0000000000000000' 'NoNewPrivs:1' "groups $U" 'env unreadable'; do
    grep -qxF "$want" <<<"$out" || fail "the sandbox: expected '$want'; got: $(printf '%s' "$out" | tr '\n' '|')"
  done
}

a_refused_release_is_handled_and_mailed() {
  release $TC --key /root/keys/other
  local at; at=$(mark)
  systemctl start $S || fail "a refused release must not fail the unit"
  assert_eq "$(ran $S)" "success 10" "how the run ended"
  assert_eq "$(current)" $TB "current"
  assert_eq "$(mails 'Shoonya frontend deploy FAILED: verify-failed')" 1 "mails"
  assert_eq "$(grep -c '^UID:0$' "$MAIL")" 1 "the mail program ran as root"
  assert_eq "$(outbox)" 0 "outbox after the helper"
  journalctl --sync
  assert_eq "$(since "$at" $F)" "" "the failed service did not run"
}

the_runbook_rollback_and_unskip_work() {
  release $TB
  local out
  out=$(operator rollback) || fail "rollback failed: $out"
  assert_eq "$(current)" $ZERO "current after rollback"
  systemctl start $S || fail "the service after the rollback"
  assert_eq "$(current)" $ZERO "the next run keeps the rollback"
  assert_eq "$(mails 'Shoonya frontend rolled back by hand')" 1 "rollback mails"
  out=$(operator unskip $TB) || fail "unskip failed: $out"
  systemctl start $S || fail "the service after unskip"
  assert_eq "$(current)" $TB "current after unskip"
}

a_crash_is_mailed_through_the_failed_service() {
  mv /etc/shoonya/frontend-release.allowed_signers /srv/signers.away
  ! systemctl start $S 2>/dev/null || fail "a setup problem must fail the unit"
  assert_eq "$(ran $S)" "exit-code 1" "how the run ended"
  local _; for _ in $(seq 1 30); do [ "$(mails 'Shoonya frontend deploy FAILED: crashed')" != 0 ] && break; sleep 1; done
  assert_eq "$(mails 'Shoonya frontend deploy FAILED: crashed')" 1 "crash mails"
  systemctl start $F || fail "the failed service"
  assert_eq "$(mails 'Shoonya frontend deploy FAILED: crashed')" 1 "at most one crash mail a day"
  mv /srv/signers.away /etc/shoonya/frontend-release.allowed_signers
  systemctl reset-failed
}

the_enabled_timer_runs_the_service() {
  rm -f /srv/exit/$S
  # the shipped two triggers, only shorter: once after boot (already past: at once), then again and again
  mkdir -p /etc/systemd/system/frontend-puller.timer.d
  printf '[Timer]\nOnBootSec=\nOnBootSec=1s\nOnUnitActiveSec=3s\nRandomizedDelaySec=0\nAccuracySec=1s\n' > /etc/systemd/system/frontend-puller.timer.d/test.conf
  local at; at=$(mark)
  systemctl daemon-reload
  bash "$HERE/../frontend-puller-install.sh" --source /srv/staging --enable >/dev/null 2>&1 || fail "install --enable"
  assert_eq "$(prop frontend-puller.timer ActiveState)" active "timer"
  assert_eq "$(systemctl is-enabled frontend-puller.timer)" enabled "timer enabled"
  local _ runs=0
  for _ in $(seq 1 40); do journalctl --sync; runs=$(since "$at" $S | grep -c '^Finished ' || true); [ "$runs" -ge 2 ] && break; sleep 1; done
  [ "$runs" -ge 2 ] || fail "the timer started the service $runs times, expected it to repeat"
  assert_eq "$(ran $S)" "success 0" "a run started by the timer"
}

run_case install_at_the_real_paths
run_case a_run_deploys_and_passes_the_post_swap_check
run_case the_sandbox_holds
run_case a_refused_release_is_handled_and_mailed
run_case the_runbook_rollback_and_unskip_work
run_case a_crash_is_mailed_through_the_failed_service
run_case the_enabled_timer_runs_the_service
if [ "$passed" = "$total" ]; then echo "PASS $passed/$total"; exit 0; fi
echo "FAILED $((total - passed)) of $total"; exit 1
