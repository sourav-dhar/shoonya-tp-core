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
- The Django containers run as an unprivileged user (uid 10001, all capabilities dropped, `no-new-privileges`),
  with a 512 MB tmpfs `/tmp` (JSON exports go to `EXPORT_DIR=/tmp/exports`) and memory and pids limits per service
  (web 1.5 GB, celery 1 GB, celery-low 1.5 GB, beat 512 MB, db 1.5 GB). gunicorn runs 3 `gthread` workers with 4
  threads each and recycles a worker after about 2000 requests. The nltk `punkt` tokenizer is baked into the image,
  so starting a container needs no network.
- **Every API route requires a login by default** (`DEFAULT_PERMISSION_CLASSES = IsAuthenticated`). The only
  anonymous routes are the ones the frontend needs before login: `POST /users/auth/jwt/create` (login),
  `POST /users/auth/reset_password` (forgot and reset password), `PATCH /users/invite/<code>/accept/` (sign-up from an
  invite). A new view is therefore private unless it opts out in `shoonya_backend/access.py` style. Never rely on a `@permission_classes`
  decorator on a ViewSet method: DRF ignores it. `python manage.py test shoonya_backend` (see "Tests") fails if any
  other route answers an anonymous request.
- Rate limits (per client IP, counted in Redis so all workers share them): login 10 per minute and 100 per hour,
  password reset 5 per minute and 20 per hour, invite sign-up 10 per minute. Over the limit the API answers
  `429` with a `Retry-After` header. Override with `LOGIN_THROTTLE_MINUTE`, `LOGIN_THROTTLE_HOUR`,
  `RESET_THROTTLE_MINUTE`, `RESET_THROTTLE_HOUR`, `SIGNUP_THROTTLE_MINUTE` in `.env.prod` (for example `30/min`
  when many annotators sign in from one office network).
- Login and reset give no hints: unknown email and wrong password return the same message, and "forgot password"
  answers the same for every address (the mail only goes to real, active, approved accounts). Reset links are bound
  to the account, single use and valid for two hours. Accounts that are not approved (`is_approved`, set when an
  organisation owner approves a requested user) or are inactive cannot log in; superusers are exempt from the
  approval flag.
- Token lifetimes: access token 1 day, refresh token 7 days (`JWT_ACCESS_DAYS`, `JWT_REFRESH_DAYS`). The frontend
  does not refresh expired access tokens (its refresh helper is used only by the Label Studio screens, and the
  backend has no `/users/auth/jwt/refresh` route), so users sign in again after a day. A 1-hour access token
  would log annotators out mid-task until the frontend learns to refresh.
- The Django admin, `/session/`, `/swagger/` and `/redoc/` are not served on the public hostnames (Caddy answers
  404). Caddy also rejects, before they reach Django, writes to `/organizations/public/*`, its detail route, and
  `/users/invite/pending_users*` / `request_user*` without an `Authorization: JWT` header. These edge rules are
  defence in depth; the application enforces the same through permissions.
- Content-Security-Policy: the app host enforces `object-src 'none'; base-uri 'self'; frame-ancestors 'self';
  form-action 'self'` and sends the full policy as `Content-Security-Policy-Report-Only` (self-hosted scripts, Google
  Fonts, the API host and the third-party hosts listed below). The landing, sign-in, sign-up and forgot-password pages
  produce no violations, but the annotation screens could not be exercised against real project data. Known gaps: the vendored Label Studio bundle uses `eval` / `new Function` (about 33 places), so enforcing will probably need `'unsafe-eval'` in `script-src`; `https://sosnm1.shakticloud.ai:9024` (task audio) is not in `connect-src`; there is no `report-uri`, so violations are visible only in the browser console. Open the
  logged-in pages in a browser with the console open for a while, and when it stays clean change the header name in
  `deploy/linode/Caddyfile` from `Content-Security-Policy-Report-Only` to `Content-Security-Policy`.

Server layout:

| Path | What |
|---|---|
| `/opt/shoonya/backend` | this repository's working tree (rsync'd, no `.git`) |
| `/opt/shoonya/frontend` | frontend `build/` output served by Caddy |
| `/opt/shoonya/.env.prod` | hostnames and secrets, mode 600 |
| `/opt/shoonya/smtp.env` | SMTP settings, mode 600 (optional, template-first) |
| `/opt/shoonya/admin-credentials.txt` | first admin login, mode 600 |
| `/var/backups/shoonya` | nightly database dumps (plaintext, 14 days) |
| `/etc/shoonya/backup.conf`, `/etc/shoonya/backup-recipient.txt`, `/opt/shoonya/gcs-backup-key.json` | off-box backup settings, age public key, upload key (mode 600), see "Off-box backups (Google Cloud Storage)" |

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
3. Only then lock SSH down with `deploy/linode/sshd-hardening.conf`, installed as
   `/etc/ssh/sshd_config.d/00-hardening.conf` (no root login, no passwords, no agent forwarding, no remote
   forwarding; the `00-` prefix makes it win over cloud-init's drop-in). Local (`-L`) forwarding stays on only for the
   admin tunnel below; set `AllowTcpForwarding no` if you prefer `docker exec` for admin work. `sshd -t && systemctl reload ssh`, then verify a *new* connection works as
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
GENERATE_SOURCEMAP=false CI=false PUBLIC_URL=/ REACT_APP_BASE_URL=https://api.<ip-with-dashes>.sslip.io npm run build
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
  --exclude='logs/' --exclude='*.log' --exclude='*.sql' --exclude='smtp.env' --exclude='*credentials*' \
  ./ shoonya@HOST:/opt/shoonya/backend/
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

**Off-box copies:** every nightly dump is also encrypted and uploaded to Google Cloud Storage, see "Off-box backups
(Google Cloud Storage)" below. The local copies in `/var/backups/shoonya` are plaintext (directory mode 700, root only)
and are kept for 14 days.

## Off-box backups (Google Cloud Storage)

Every night, after the local dump succeeds, `backup.sh` calls `backup-offsite.sh`, which encrypts the dump on the
server with [age](https://age-encryption.org) and uploads only the encrypted file to a private Google Cloud Storage
bucket. The server holds only the **public** age key, so it cannot decrypt what it uploaded, and the upload account
cannot delete or overwrite objects, so a compromised server cannot erase the history.

| Piece | Value |
|---|---|
| Object name | `gs://<bucket>/db/YYYY/MM/shoonya-<UTC stamp>.sql.gz.age` |
| Bucket | `<bucket>` in project `<project-id>`, region `asia-south1` (Mumbai), class STANDARD, uniform bucket-level access, public access prevention **enforced**, default 7-day soft delete, lifecycle rule "delete objects older than 30 days" |
| Upload account | service account `shoonya-backup-writer@<project-id>.iam.gserviceaccount.com` with `roles/storage.objectCreator` and `roles/storage.objectViewer` **on the bucket only** (no project roles). It can create, list and read objects. It has no `storage.objects.delete`, so it also cannot overwrite an existing name |
| Encryption | `age -R /etc/shoonya/backup-recipient.txt` (X25519 public key, safe to keep on the server). The matching **private key is not on the server**; it lives only with the owner |
| Server files | `/opt/shoonya/gcs-backup-key.json` (service-account key, root, mode 600), `/etc/shoonya/backup-recipient.txt` (public key, mode 644), `/etc/shoonya/backup.conf` (`GCS_BUCKET=...`, not secret; template `deploy/linode/backup.conf.example`), `/var/lib/shoonya-backup/` (alert spacing state) |
| Tools | `age` and `rclone` from the Ubuntu 24.04 apt archive (`apt install age rclone`; age 1.1.x and rclone 1.60.x). The remote is built from environment variables (`backup-common.sh`), so there is no `rclone.conf` and the key file is the only credential. age 1.1.x cannot use the newer post-quantum recipients, so the key pair is a classic X25519 one (`age-keygen -pq=false`) |
| Scripts and units | `backup.sh`, `backup-offsite.sh`, `backup-common.sh`, `backup-alert.sh`, `backup_alert.py`, `backup-failed.sh`, `backup-freshness.sh`, `shoonya-backup.{service,timer}`, `shoonya-backup-failed.service`, `shoonya-backup-freshness.{service,timer}` |

**After a full rsync of the backend tree (see "Deploy and update"), the scripts above must be in the tree you sync**
(`rsync --delete` removes server files that are missing from the source). Check afterwards with
`ls -l /opt/shoonya/backend/deploy/linode/backup-*.sh` and `systemctl list-timers 'shoonya-*'`.

### What is in the backup, and what is not

- **Included:** the Postgres database (everything users and annotators created: accounts, organisations, projects,
  tasks, annotations, the Celery beat schedule). The Django stack has no uploads or media volume; JSON exports go to a
  tmpfs and can be regenerated; Redis holds only queues and rate-limit counters; the Caddy volume holds TLS
  certificates that Let's Encrypt re-issues; `djangostatic` is rebuilt by `collectstatic`. There is therefore no second
  data archive to take.
- **Not included, on purpose: secrets.** Save these separately, offline (password manager), because a restore onto a
  new server needs them and they are in no backup:
  - `/opt/shoonya/.env.prod` (`SECRET_KEY` keeps existing login tokens valid, `SECRET_KEY_RESET_PASSWORD`,
    `DB_PASSWORD`, host names);
  - `/opt/shoonya/smtp.env` (SMTP credentials);
  - `/opt/shoonya/admin-credentials.txt`;
  - the deploy SSH key;
  - **the age private key** (the only way to read the backups, see below). If it is lost, every backup is unreadable.
  The service-account key is replaceable (see "Rotate the service-account key") and need not be saved.

### One-time setup

Google Cloud (run as the project owner; `gcloud` logged in; the billing account must be open):

```
gcloud projects create <project-id> --name="Shoonya TP Backups"
gcloud billing projects link <project-id> --billing-account=<billing-account-id>
gcloud services enable storage.googleapis.com iam.googleapis.com --project=<project-id>
gcloud storage buckets create gs://<bucket> --project=<project-id> --location=asia-south1 \
  --default-storage-class=STANDARD --uniform-bucket-level-access --public-access-prevention
echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":30}}]}' > lifecycle.json
gcloud storage buckets update gs://<bucket> --project=<project-id> --lifecycle-file=lifecycle.json
gcloud iam service-accounts create shoonya-backup-writer --project=<project-id>
for r in roles/storage.objectCreator roles/storage.objectViewer; do
  gcloud storage buckets add-iam-policy-binding gs://<bucket> --project=<project-id> \
    --member=serviceAccount:shoonya-backup-writer@<project-id>.iam.gserviceaccount.com --role=$r
done
```

Keys (on your own machine; the private key never goes to the server):

```
age-keygen -pq=false -o <private-key-file>          # keep this file offline; chmod 600
age-keygen -y <private-key-file> > backup-recipient.txt   # the public key
gcloud iam service-accounts keys create sa-key.json --iam-account=shoonya-backup-writer@<project-id>.iam.gserviceaccount.com --project=<project-id>
```

Server (as the deploy user; the key is copied with `scp`, installed as root, then shredded and deleted locally):

```
sudo apt-get install -y age rclone
sudo install -d -m 755 /etc/shoonya
sudo install -m 644 backup-recipient.txt /etc/shoonya/backup-recipient.txt
sudo install -m 600 -o root -g root sa-key.json /opt/shoonya/gcs-backup-key.json
printf 'GCS_BUCKET=<bucket>\n' | sudo tee /etc/shoonya/backup.conf
sudo install -d -m 700 /var/lib/shoonya-backup
cd /opt/shoonya/backend/deploy/linode
sudo install -m 644 shoonya-backup.service shoonya-backup-failed.service shoonya-backup-freshness.service shoonya-backup-freshness.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shoonya-backup.timer shoonya-backup-freshness.timer
sudo systemctl start shoonya-backup.service          # run once now
journalctl -u shoonya-backup.service -n 5 --no-pager -o cat   # expect: backup ok ... offsite ok ... size and md5 verified
```

Never put the service-account key, the age private key or `.env.prod` in git, a chat or a ticket.

### Alerts

All alerts are mails sent through the web container's Django `send_mail` (the application's own SMTP settings, so
`smtp.env` must be filled in). The recipient is read at run time from `ADMIN_EMAIL=` in
`/opt/shoonya/admin-credentials.txt`; it is not stored in the repository and is never printed.

| Subject | When |
|---|---|
| `Shoonya backup FAILED` | the nightly run failed anywhere (dump, encryption, upload, or the size and MD5 verification); sent by `shoonya-backup-failed.service` (`OnFailure=`), which also writes `/var/backups/shoonya/BACKUP_FAILED` |
| `Shoonya backup STALE: newest off-box backup is <n>h old` / `...no backup in the bucket` | `shoonya-backup-freshness.timer` (four times a day: 05:15, 11:15, 17:15, 23:15 UTC) lists `gs://<bucket>/db/` with the read role and finds the newest object older than 26 hours or none; repeated at most every 12 hours |
| `Shoonya backup freshness check could NOT run` | the check cannot list the bucket (bad key, bucket missing, network) |

If the mail itself cannot be sent (SMTP not configured, web container down), the journal still gets an error line:
`journalctl -t shoonya-backup -p err`, and `shoonya-backup.service` or `shoonya-backup-freshness.service` shows as
failed in `systemctl --failed`. The freshness check runs on the same server as the backup, so it cannot report that
the whole server is down; keep the external uptime monitor from "Owner follow-ups".

Rehearse the alerts without touching the real backup:

```
# backup failure (bogus bucket, run as a transient unit so the OnFailure= mail fires)
sudo systemd-run --wait --collect --unit=shoonya-backup-rehearsal \
  --property=OnFailure=shoonya-backup-failed.service \
  --setenv=GCS_BUCKET=<a-bucket-name-that-does-not-exist> /opt/shoonya/backend/deploy/linode/backup.sh
sudo rm -f /var/backups/shoonya/BACKUP_FAILED        # the rehearsal leaves the marker; a good run also clears it
# stale backup (limit forced below zero; separate state dir so nothing real is suppressed)
sudo MAX_AGE_HOURS=-1 STATE_DIR=/tmp/fresh-test /opt/shoonya/backend/deploy/linode/backup-freshness.sh; sudo rm -rf /tmp/fresh-test
```

### Restore

You need the private key file and a Google login with access to the bucket (the project owner). Do this on your own
machine; the server cannot decrypt.

```
gcloud storage ls -r gs://<bucket>/db/                                   # pick an object
gcloud storage cp gs://<bucket>/db/YYYY/MM/shoonya-<stamp>.sql.gz.age .
age -d -i <private-key-file> -o shoonya.sql.gz shoonya-<stamp>.sql.gz.age
gunzip -t shoonya.sql.gz                                                  # on macOS use gunzip -c, not zcat
```

Drill into a throwaway Postgres 11 (same major version as production) and check it:

```
docker run -d --rm --name restore-drill -e POSTGRES_PASSWORD=drill -e POSTGRES_DB=drill postgres:11
gunzip -c shoonya.sql.gz | docker exec -i restore-drill psql -U postgres -d drill -v ON_ERROR_STOP=1 -q >/dev/null
docker exec restore-drill psql -U postgres -d drill -At -c \
  'select (select count(*) from "user"), (select count(*) from organizations_organization), (select count(*) from django_migrations)'
docker rm -f restore-drill; shred -u shoonya.sql.gz 2>/dev/null || rm -P shoonya.sql.gz
```

Real recovery onto the server: copy `shoonya.sql.gz` to the server with `scp`, put it in `/var/backups/shoonya/`, and
follow "Real restore" under "Backup and restore" (stop the app services, load the dump, `up -d`); delete the copy
afterwards. On a new server first restore `.env.prod`, `smtp.env` and the other saved secrets, then bring the stack up.

### Rotate the service-account key

```
gcloud iam service-accounts keys create sa-key.json --iam-account=shoonya-backup-writer@<project-id>.iam.gserviceaccount.com --project=<project-id>
scp sa-key.json <deploy-user>@<server>:/home/<deploy-user>/.gcs-key.tmp      # then on the server:
sudo install -m 600 -o root -g root ~/.gcs-key.tmp /opt/shoonya/gcs-backup-key.json && shred -u ~/.gcs-key.tmp
sudo systemctl start shoonya-backup-freshness.service                           # proves the new key works
rm -P sa-key.json     # locally
gcloud iam service-accounts keys list --iam-account=shoonya-backup-writer@<project-id>.iam.gserviceaccount.com --project=<project-id> --managed-by=user
gcloud iam service-accounts keys delete <old-key-id> --iam-account=shoonya-backup-writer@<project-id>.iam.gserviceaccount.com --project=<project-id>
```

### Rotate the age key

New backups use whatever public key is in `/etc/shoonya/backup-recipient.txt`; old objects keep needing the old
private key. So:

1. `age-keygen -pq=false -o <new-private-key-file>` and `age-keygen -y <new-private-key-file>` on your machine; store
   the new private key offline.
2. Replace `/etc/shoonya/backup-recipient.txt` on the server with the new public key and run
   `sudo systemctl start shoonya-backup.service`. Then restore that newest object with the **new** private key
   (the drill above) before relying on it.
3. **Keep the old private key until the last object encrypted to it has expired** (30 days, plus the 7-day soft-delete
   window if you may need to undelete). Then it can be destroyed.

If the server is ever compromised, rotate the service-account key (above). The server never held the age private key,
and an attacker holding the upload key can only add objects and read ciphertext, not delete or decrypt anything.

### Cost

The database is tiny (about 22 KB per compressed dump, 23 KB encrypted). Thirty daily objects are under 1 MB, which is
effectively zero at the STANDARD price in `asia-south1` (about 0.02 USD per GB-month): well below 0.01 USD per
month today. Even a 1 GB compressed database (30 GB retained) would cost about 0.7 USD per month. Operations are a
handful of requests per day (free-tier level). Reading the objects back for a restore costs a few cents per GB of
egress. A billing budget on the project (about 5 USD; the billing account is in INR, so 450 INR) emails the billing
account's admins at 50% and 100% of the amount, so a runaway cost would be noticed early. It was created with
`gcloud billing budgets create --billing-account=<billing-account-id> --filter-projects=projects/<project-id> --budget-amount=450INR --threshold-rule=percent=0.5 --threshold-rule=percent=1.0 --billing-project=<project-id>`
(this needs `billingbudgets.googleapis.com` enabled on the project).
