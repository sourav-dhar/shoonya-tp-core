# Deploying Shoonya TP on a single Linode server

Runbook for the stack defined in `docker-compose-linode.yml`. It contains no secrets: every secret lives
in files on the server (`/opt/shoonya/.env.prod`, `/opt/shoonya/smtp.env`, `/opt/shoonya/admin-credentials.txt`)
and is generated there.

## Architecture

```
Internet --80/443--> Caddy (TLS, compression, security headers)
                       |-- app host --> static frontend build  (/opt/shoonya/frontend, SPA with HashRouter)
                       `-- api host --> web (gunicorn, 3 workers, :8000, internal)
                                          |-- db     Postgres 11   (named volume, internal)
                                          `-- redis  Redis 7       (named volume, internal)
                     celery           worker, queue "default"
                     celery-low       worker, queue "functions" (low priority)
                     celery-beat      scheduler (DatabaseScheduler, schedule lives in Postgres)
                     migrate          one-shot: migrate + collectstatic on every `up`
```

- Only Caddy publishes ports (80 and 443). Postgres, Redis and gunicorn exist only on the compose network.
  The Linode cloud firewall (TCP 22/80/443 and ICMP) and `ufw` (same ports, default deny) sit in front.
  Note that Docker-published ports bypass `ufw`, so never add `ports:` to any service except Caddy.
- Hostnames: free `sslip.io` names that resolve to the server IP. Caddy obtains real Let's Encrypt certificates
  for them. The two hostnames are set in one place, `APP_HOST` and `API_HOST` in `/opt/shoonya/.env.prod`;
  CORS, CSRF, `ALLOWED_HOSTS`, `FRONTEND_URL` and the Caddy site addresses are all derived from them.
- Django runs with `ENV=prod` (so `DEBUG` is off) and `PROD_SECURITY=true` (secure cookies, HSTS, trust of the
  proxy's `X-Forwarded-Proto`). Without `PROD_SECURITY` the settings behave exactly as in development.
- Email is optional. With no `EMAIL_HOST` in `smtp.env`, outgoing mail (password resets, invites) is written to
  the `web` log instead of being sent; nothing fails.
- Containers log to stdout; Docker rotates the logs (10 MB x 5 per container).
- The Django containers run as an unprivileged user (uid 10001, all capabilities dropped). The upstream code calls
  `nltk.download("punkt")` at import time, so the one-shot `migrate` service (root) downloads it into the
  `nltkdata` volume on each `up` (this needs outbound internet; if it is unreachable the existing copy is used).

Server layout:

| Path | What |
|---|---|
| `/opt/shoonya/backend` | this repository's working tree (rsync'd, no `.git`) |
| `/opt/shoonya/frontend` | frontend `build/` output served by Caddy |
| `/opt/shoonya/.env.prod` | hostnames and secrets, mode 600 |
| `/opt/shoonya/smtp.env` | SMTP settings, mode 600 (optional, template-first) |
| `/opt/shoonya/admin-credentials.txt` | first admin login, mode 600 |
| `/var/backups/shoonya` | nightly database dumps |

Helper: `deploy/linode/compose.sh <docker compose args>` runs compose with the right project directory and
`--env-file`. Use it for everything below (on the server: `/opt/shoonya/backend/deploy/linode/compose.sh`).

## First-time setup

### 1. Server hardening (once, in this order)

Run as root over SSH key, keep a second session open until each step is verified.

1. Install Docker from the official apt repository (`docker-ce`, `docker-compose-plugin`); set the daemon's
   default log options in `/etc/docker/daemon.json` (`json-file`, `max-size 10m`, `max-file 5`).
2. Create the deploy user: `adduser --disabled-password shoonya`, copy root's `authorized_keys` to it,
   `usermod -aG docker shoonya`, and give it passwordless sudo through `/etc/sudoers.d/90-shoonya`
   (key-only login, so there is no password to type). Verify from a second connection:
   `ssh shoonya@HOST 'sudo -n true && docker ps'`.
3. Only then lock SSH down in `/etc/ssh/sshd_config.d/00-hardening.conf`
   (`PermitRootLogin no`, `PasswordAuthentication no`, `KbdInteractiveAuthentication no`; the `00-` prefix makes
   it win over cloud-init's drop-in). `sshd -t && systemctl reload ssh`, then verify a *new* connection works as
   `shoonya` and that root and password logins are refused. Check with `sudo sshd -T | grep -E 'permitroot|passwordauth'`.
4. `ufw`: `default deny incoming`, `allow 22/tcp`, `allow 80/tcp`, `allow 443/tcp`, then `ufw enable`.
5. `fail2ban` with an `sshd` jail (`backend = systemd`, 5 tries in 10 minutes, 1 hour ban).
6. `unattended-upgrades` for security updates (`/etc/apt/apt.conf.d/20auto-upgrades`; no automatic reboot).
7. A 2 GB swapfile (`/swapfile`, in `/etc/fstab`, `vm.swappiness=10`).
8. Time sync: `timedatectl set-ntp true` (systemd-timesyncd is on by default on Ubuntu 24.04).

### 2. Secrets and env files

On the server, as `shoonya`, create `/opt/shoonya/.env.prod` from `.env.prod.example` (mode 600):

```
umask 077
cp /opt/shoonya/backend/.env.prod.example /opt/shoonya/.env.prod
# then fill SECRET_KEY, SECRET_KEY_RESET_PASSWORD and DB_PASSWORD with `openssl rand -hex ...`
# (see the comments in the template; hex avoids characters Compose would interpolate)
chmod 600 /opt/shoonya/.env.prod
```

Create `/opt/shoonya/smtp.env` (mode 600) from `smtp.env.example`; leave `EMAIL_HOST` empty until you have an SMTP
account.

### 3. Frontend build (on your laptop)

In the frontend repository on `master` (`git pull` first):

```
CI=false PUBLIC_URL=/ REACT_APP_BASE_URL=https://api.<ip-with-dashes>.sslip.io npm run build
rsync -az --delete -e "ssh -i ~/.ssh/shoonya_linode" build/ shoonya@HOST:/opt/shoonya/frontend/
```

`REACT_APP_BASE_URL` is baked into the bundle, so a hostname change needs a rebuild (see "Change the domain").
Set `REACT_APP_JOIN_EMAIL` (a bare address, never `mailto:`) in the same command when you want the Join panel's
contact link; unset, the panel says the address is not set up.

### 4. Backend: copy and start

```
rsync -az --delete -e "ssh -i ~/.ssh/shoonya_linode" \
  --include='.env*.example' --exclude='.env*' --exclude='.git/' --exclude='.github/' \
  --exclude='postgres_data/' --exclude='node_modules/' --exclude='__pycache__/' --exclude='*.pyc' \
  --exclude='logs/' --exclude='*.sql' ./ shoonya@HOST:/opt/shoonya/backend/
ssh shoonya@HOST
cd /opt/shoonya/backend && deploy/linode/compose.sh up -d --build
```

The first image build is slow (it compiles Python 3.7 dependencies; several minutes on this server).
`up` runs the one-shot `migrate` service first (migrations and `collectstatic`), then starts `web`, the three Celery
services and Caddy. Caddy requests the certificates on first start; the DNS names must resolve to the server and
ports 80 and 443 must be reachable.

### 5. First data: organisation and admin

Generate the admin password on the server into `/opt/shoonya/admin-credentials.txt` (mode 600, `KEY=value` lines
`ADMIN_EMAIL` and `ADMIN_PASSWORD`), then:

```
cd /opt/shoonya/backend
deploy/linode/compose.sh run --rm --no-deps --user "$(id -u):$(id -g)" \
  -v /opt/shoonya/admin-credentials.txt:/run/admin-credentials:ro \
  web python manage.py shell < deploy/linode/create_admin.py
```

`create_admin.py` is idempotent. It creates the organisation "Shoonya TP" and an admin user with role 5
(Organization Owner, the same as the local setup), staff and superuser flags, approved, and attached to the
organisation, which the frontend profile and project pages need. It prints no secrets. Read the credentials from the
file when you log in, then consider changing the password in the app.

### 6. Backups

```
sudo install -m 644 /opt/shoonya/backend/deploy/linode/shoonya-backup.service /etc/systemd/system/
sudo install -m 644 /opt/shoonya/backend/deploy/linode/shoonya-backup.timer   /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now shoonya-backup.timer
sudo systemctl start shoonya-backup.service      # run once now
systemctl list-timers shoonya-backup.timer
```

See "Backup and restore" below.

## Deploy and update

Code change:

```
# laptop, backend repo, on the branch you want live
rsync ... (the command from step 4)
ssh shoonya@HOST 'cd /opt/shoonya/backend && deploy/linode/compose.sh up -d --build'
```

`up -d --build` rebuilds the image, re-runs `migrate`, and recreates only the containers whose image or
configuration changed. Frontend change: rebuild and rsync `build/` as in step 3; Caddy serves the new files with no
restart (`index.html` is sent with `no-cache`).

Check the result:

```
deploy/linode/compose.sh ps                    # all services should be (healthy); migrate exits 0
curl -sI https://<app-host>/ | head -1
```

Rollback: rsync the previous working tree (or check out the previous commit and rsync) and run `up -d --build`
again. Migrations are forward-only; restore a backup if a migration must be undone.

## Logs

```
deploy/linode/compose.sh logs --tail 100 web          # gunicorn access and error log
deploy/linode/compose.sh logs --tail 100 celery celery-low celery-beat
deploy/linode/compose.sh logs --tail 100 caddy        # TLS issuance, proxy errors
journalctl -u shoonya-backup.service                  # nightly backup runs
sudo journalctl -u ssh -u fail2ban                    # SSH and bans
```

Docker keeps at most 5 x 10 MB per container. If SMTP is not configured, mails appear in the `web` log.

## Change the domain

Everything derives from two values, so moving to a real domain is one edit plus a rebuild of the frontend:

1. Point two DNS A records (for example `app.example.org` and `api.example.org`) at the server IP and wait for them to resolve.
2. Edit `APP_HOST` and `API_HOST` in `/opt/shoonya/.env.prod`.
3. `deploy/linode/compose.sh up -d` (recreates `web`, Celery and Caddy; Caddy fetches new certificates).
4. Rebuild the frontend with the new `REACT_APP_BASE_URL=https://<api-host>` and rsync it (step 3).
5. Check `curl -sI https://<app-host>/` and a login. Old tokens keep working (same `SECRET_KEY`).

## Backup and restore

Nightly at 02:30 UTC (08:00 IST, with up to 5 minutes of random delay) `shoonya-backup.timer` runs
`deploy/linode/backup.sh`: a compressed plain-SQL `pg_dump` (`--clean --if-exists --no-owner`) written to
`/var/backups/shoonya/shoonya-<UTC stamp>.sql.gz` (directory mode 700, files mode 600), integrity-checked with
`gzip -t`, and dumps older than 14 days are deleted. A dump is written to a `.partial` file first, so a failed run
never leaves a bad file behind.

Run one by hand: `sudo systemctl start shoonya-backup.service` (or `sudo deploy/linode/backup.sh`).

**Prove a dump restores (non-destructive):**

```
sudo /opt/shoonya/backend/deploy/linode/restore-test.sh [/var/backups/shoonya/shoonya-<stamp>.sql.gz]
```

It restores into a scratch database `restore_test_<stamp>`, counts tables, users, organisations and migrations,
prints `RESTORE TEST PASSED`, and drops the scratch database. The live database is not touched. Do this after the
first backup and now and then afterwards.

**Real restore (disaster recovery or moving servers):**

```
cd /opt/shoonya/backend
deploy/linode/compose.sh stop web celery celery-low celery-beat
gunzip -c /var/backups/shoonya/shoonya-<stamp>.sql.gz | \
  deploy/linode/compose.sh exec -T db sh -c 'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -d "$POSTGRES_DB"'
deploy/linode/compose.sh up -d
```

The dump contains `DROP ... IF EXISTS` statements, so it replaces the existing tables in place. For a fresh server,
bring the stack up first (empty database), then run the restore command.

**Off-box copies are a follow-up.** Backups currently live on the same disk as the database, so they do not protect
against losing the server. Next step: sync `/var/backups/shoonya` to a GCS or other object-storage bucket (for
example `rclone sync` from a second systemd unit), with credentials kept on the server only.

## Rotate secrets

- **`SECRET_KEY`**: edit `.env.prod`, then `deploy/linode/compose.sh up -d`. This invalidates every issued login
  token and session, so all users sign in again.
- **`SECRET_KEY_RESET_PASSWORD`**: same; only outstanding reset links stop working.
- **`DB_PASSWORD`**: the database keeps the password it was created with, so change both:
  `deploy/linode/compose.sh exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "ALTER USER \"$POSTGRES_USER\" PASSWORD '"'"'<new>'"'"'"'`,
  update `DB_PASSWORD` in `.env.prod` (use a hex value), then `deploy/linode/compose.sh up -d`.
  Take a backup first.
- **SMTP credentials**: edit `smtp.env`, then `deploy/linode/compose.sh up -d`.
- **Admin password**: change it in the app, or rerun the `create_admin.py` step after editing the credentials
  file *and* resetting the user with `manage.py changepassword`.
- **SSH key**: add the new key to `/home/shoonya/.ssh/authorized_keys`, verify a new session, then remove the old one.

Never paste secrets into commands that other users can see in `ps`, into the repository, or into chat.

## Troubleshooting

- Certificate not issued: `compose.sh logs caddy`. Check that both names resolve to the server IP
  (`dig +short <host>`), that ports 80/443 are open in the cloud firewall and `ufw`, and mind Let's Encrypt rate limits.
  `caddy_data` persists certificates across restarts; do not delete that volume.
- `web` unhealthy: `compose.sh logs web`; the usual cause is a missing or wrong value in `.env.prod`.
- Compose says a variable is missing: you ran `docker compose` directly; use `deploy/linode/compose.sh`.
- Disk usage: `docker system df` (read-only) and `du -sh /var/backups/shoonya`.
