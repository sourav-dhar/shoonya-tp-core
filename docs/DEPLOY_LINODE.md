# Deploying Shoonya TP on a single Linode server

Runbook for the stack defined in `docker-compose-linode.yml`. `<server-ip>`, `<deploy-user>` and `<ssh-key>` are
placeholders: the owner keeps the real values privately. It contains no secrets: every secret lives
in files on the server (`/opt/shoonya/.env.prod`, `/opt/shoonya/smtp.env`, `/opt/shoonya/admin-credentials.txt`)
and is generated there.

## Architecture

```
Internet --80/443--> Caddy (TLS, compression, security headers)
                       |-- app host --> static frontend build  (/opt/shoonya/frontend-releases/current, SPA with HashRouter)
                       `-- api host --> web (gunicorn, 3 workers, :8000, internal)
                                          |-- db     Postgres 11   (named volume, internal)
                                          `-- redis  Redis 7       (named volume, internal)
                     celery           worker, queue "default"
                     celery-low       worker, queue "functions" (low priority)
                     celery-beat      scheduler (DatabaseScheduler, schedule lives in Postgres)
                     migrate          one-shot: migrate + collectstatic on every `up`
                     hubio, hubredis, celery-hub   Hugging Face connection, OFF by default (see "hub-io")

GitHub Release (signed) <-- frontend-puller.timer (systemd on the host, every 5 minutes) --> frontend-releases/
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
  password reset 5 per minute and 20 per hour, invite sign-up 10 per minute; per logged-in account: password change
  5 per minute and 20 per hour, e-mail change (`update_email`, which mails a code to any address named) 3 per minute and 10
  per hour (`EMAIL_CHANGE_THROTTLE_MINUTE`, `EMAIL_CHANGE_THROTTLE_HOUR`), invitations (`invite_users`, `re_invite`,
  `request_user`; each call may name up to 200 addresses) 6 per minute and 40 per hour (`INVITE_THROTTLE_MINUTE`,
  `INVITE_THROTTLE_HOUR`). Over the limit the API answers
  `429` with a `Retry-After` header. Every other route is limited per logged-in account to 600 requests per minute
  (`USER_THROTTLE_RATE`; a route that has its own throttles keeps those instead). A page of a list holds at most 200 rows
  (`records` of the generic lists and of `GET /task/`, `page_size` of the Celery and dataset-task listings;
  `clamp_records` / `CustomPagination.max_page_size`; a value that is not plain digits gives the default page of 10;
  `test_wave6_page_size`). `GET /task/` without `page` is page 1 (in every branch of the list, so no request to `GET /task/` returns
  more than 200 rows; `test_wave7_task_lists`), a `page` that is not a number is page 1 in the dataset task history and the Celery
  listing (`clamp_page`, `test_wave7_pages`) and a 400 in `GET /task/`. Which lists take `page` (and `records`, or
  `page_size` where noted): `GET /task/`, the dataset task history (`/data/instances/<id>/get_async_task_results/`,
  `page_size`), `GET /data/dataitems/get_data_items/`, `annotated_and_reviewed_tasks/get_users_recent_tasks`, the list of
  `/organizations/` (the default `CustomPagination`) and the Celery listing, which is paged only when `page` is sent: the
  superuser's queue screen asks for the whole queue, and the route is superuser only. These lists are **not** paged and
  return everything the caller may see (nothing caps them; each is scoped to the caller): `GET /projects/`,
  `/projects/projects_list/optimized/`, `/workspaces/`, `/workspaces/<id>/projects/`, `/workspaces/<id>/members/`,
  `/data/instances/`, `/data/dataitems/`, `/projects/<id>/get_project_tasks/`, `/organizations/<id>/users/` and
  `/data/instances/<id>/users/` (checked by sending `page=1&records=5` to each of them with more than five rows).
  The bulk id lists and ranges are bounded (100,000 ids, a range of 1,000,000). Override with `LOGIN_THROTTLE_MINUTE`, `LOGIN_THROTTLE_HOUR`,
  `RESET_THROTTLE_MINUTE`, `RESET_THROTTLE_HOUR`, `SIGNUP_THROTTLE_MINUTE` in `.env.prod` (for example `30/min`
  when many annotators sign in from one office network).
- Scheduled report mails (payment reports) re-check the recipient every time they run (active, owner/Admin of the
  organisation or manager of the workspace) and delete the schedule otherwise; demoting or deactivating a person deletes
  their schedules at once. CSV and TSV exports (dataset and project downloads, reports) write a text cell that starts
  with `=`, `+`, `-` or `@` with a leading apostrophe so a spreadsheet does not run it as a formula.
- Login and reset give no hints: unknown email and wrong password return the same message, and "forgot password"
  answers the same for every address (the mail only goes to real, active, approved accounts). Reset links are bound
  to the account, single use and valid for two hours. Accounts that are not approved (`is_approved`, set when an
  organisation owner approves a requested user) or are inactive cannot log in; superusers are exempt from the
  approval flag.
- Token lifetimes: access token 1 day, refresh token 7 days (`JWT_ACCESS_DAYS`, `JWT_REFRESH_DAYS`). The frontend
  does not refresh expired access tokens (its refresh helper is used only by the Label Studio screens, and the
  backend has no `/users/auth/jwt/refresh` route), so users sign in again after a day. A 1-hour access token
  would log annotators out mid-task until the frontend learns to refresh. A token carries a keyed fingerprint of the
  password it was issued for, so a password change or reset ends every earlier token at once (the user signs in again);
  tokens issued before that change carry no fingerprint and are refused too. A deactivated user answers 401.
- The Django admin, `/session/`, `/swagger/` and `/redoc/` are not served on the public hostnames (Caddy answers
  404). Caddy also rejects, before they reach Django, writes to `/organizations/public/*`, its detail route, and
  `/users/invite/pending_users*` / `request_user*` without an `Authorization: JWT` header. These edge rules are
  defence in depth; the application enforces the same through permissions.
- Content-Security-Policy: the app host **enforces** `object-src 'none'; base-uri 'self'; frame-ancestors 'self';
  form-action 'self'; script-src 'self'` (the frontend build has no inline scripts, and the browser tests run under
  it: an injected script cannot run, so it cannot read the login token) and sends the full policy as
  `Content-Security-Policy-Report-Only` (self-hosted scripts, Google Fonts, the API host and the third-party hosts
  listed below): `media-src` and `connect-src` (and the other fetch directives) are still Report-Only, so a media or
  network request that the full policy would refuse is reported in the browser console, not blocked. The landing,
  sign-in, sign-up and forgot-password pages produce no violations; the annotation screens could not be exercised
  against real project data, so the **full** policy is not enforced yet. A second defence is server side: the label config of a project cannot be written through the API (see
  "Label configs" below). The frontend fixes that
  this depended on (escaped task values in the Conversation config generators, `SafeJsonTable` instead of `JsonTable`,
  `image_url` opened through `openSafeUrl`, no `new Function`) are merged in the frontend repository. A
  headless-browser run of the shipped Label Studio 1.4.0 bundle with the report-only policy enforced
  (`script-src 'self'`, no `'unsafe-inline'`, no `'unsafe-eval'`) blocked every payload tried and showed no eval
  violations, so `'unsafe-eval'` is not expected to be needed; the OCR screens were not exercised in a browser. Enforcing
  the rest of the policy (`media-src`, `connect-src` and the other fetch directives: move them from the
  `Content-Security-Policy-Report-Only` header to the enforced `Content-Security-Policy` header in
  `deploy/linode/Caddyfile`) is a separate step once the report-only run is clean. `https://sosnm1.shakticloud.ai:9024`
  (task audio) is not in `connect-src`, and there is no `report-uri`, so violations are visible only in the browser console.
- Label configs: `Project.label_config` is read-only in the API (create and update ignore a value from the request)
  and the server sets it from the project type when the project is created (`projects/serializers.py`,
  `projects/registry_helper.py`). The templates of the registry are checked when the server starts, and a stored value
  is checked again before it is served; `HyperText`, `Style` (other than the one shipped font-size rule), `script`,
  `iframe` and similar tags, event-handler attributes, `javascript:` and `url(` values and inline markup are refused
  (`projects/label_config_policy.py`, `test_wave5_label_config`). A stored value that fails the check is replaced by
  the template of its project type in what is served; rows already in the database are not rewritten.

Server layout:

| Path | What |
|---|---|
| `/opt/shoonya/backend` | this repository's working tree (rsync'd, no `.git`) |
| `/opt/shoonya/frontend-releases` | the frontend releases (`releases/<tag>/`) and the symlink `current`, which Caddy serves; owned by `shoonya-frontend` |
| `/opt/shoonya/frontend-state` | the frontend puller's state (history, skip and keep markers, alert outbox); owned by `shoonya-frontend` |
| `/opt/shoonya/frontend` | the last hand-built frontend, from before the puller; kept only until the first pulled releases have proved themselves |
| `/etc/shoonya/frontend-puller.conf`, `/etc/shoonya/frontend-release.allowed_signers` | the two host names, and the public key releases must be signed with (root, 644) |
| `/usr/local/lib/shoonya/` | root-owned copies of the puller, the archive inspector and the alert helper (the helper is mode 700) |
| `/opt/shoonya/.env.prod` | hostnames and secrets, mode 600 |
| `/opt/shoonya/smtp.env` | SMTP settings, mode 600 (optional, template-first) |
| `/opt/shoonya/hub.env` | Hugging Face settings and tokens, read by hub-io only, mode 600, owned by the deploy user (optional, see "hub-io") |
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
2. Create the deploy user: `adduser --disabled-password <deploy-user>`, copy root's `authorized_keys` to it,
   `usermod -aG docker <deploy-user>`, and give it passwordless sudo through `/etc/sudoers.d/90-<deploy-user>`
   (key-only login, so there is no password to type). Verify from a second connection:
   `ssh <deploy-user>@<server-ip> 'sudo -n true && docker ps'`.
3. Only then lock SSH down with `deploy/linode/sshd-hardening.conf`, installed as
   `/etc/ssh/sshd_config.d/00-hardening.conf` (no root login, no passwords, no agent forwarding, no remote
   forwarding; the `00-` prefix makes it win over cloud-init's drop-in). Local (`-L`) forwarding stays on only for the
   admin tunnel below; set `AllowTcpForwarding no` if you prefer `docker exec` for admin work. `sshd -t && systemctl reload ssh`, then verify a *new* connection works as
   the deploy user and that root and password logins are refused. Check with `sudo sshd -T | grep -E 'permitroot|passwordauth'`.
4. `ufw`: `default deny incoming`, `allow 22/tcp`, `allow 80/tcp`, `allow 443/tcp`, then `ufw enable`.
5. `fail2ban` with an `sshd` jail (`backend = systemd`, 5 tries in 10 minutes, 1 hour ban).
6. `unattended-upgrades` for security updates (`/etc/apt/apt.conf.d/20auto-upgrades`; no automatic reboot).
7. A 2 GB swapfile (`/swapfile`, in `/etc/fstab`, `vm.swappiness=10`).
8. Time sync: `timedatectl set-ntp true` (systemd-timesyncd is on by default on Ubuntu 24.04).

### 2. Secrets and env files

On the server, as the deploy user, create `/opt/shoonya/.env.prod` from `.env.prod.example` (mode 600):

```
umask 077
cp /opt/shoonya/backend/.env.prod.example /opt/shoonya/.env.prod
# then fill SECRET_KEY, SECRET_KEY_RESET_PASSWORD and DB_PASSWORD with `openssl rand -hex ...`
# (see the comments in the template; hex avoids characters Compose would interpolate)
chmod 600 /opt/shoonya/.env.prod
```

Create `/opt/shoonya/smtp.env` (mode 600) from `smtp.env.example`; leave `EMAIL_HOST` empty until you have an SMTP
account.

### 3. Frontend

The server pulls signed frontend releases itself: see "Frontend releases (pulled)". Nothing is built on or copied from a
laptop. Caddy serves `/opt/shoonya/frontend-releases/current`, and compose **refuses to create Caddy until the directory
`/opt/shoonya/frontend-releases` exists**, so on a new server run the install of that section after step 4's `rsync` and
before its `up -d`. On a new or rebuilt server (disaster recovery) where the install cannot run yet, create the
directory by hand instead, `sudo install -d /opt/shoonya/frontend-releases`: root-owned and empty, which the install
takes over later. `up` then works and the app host answers 404 until the puller is installed. After `up -d`, with the certificates issued, start the timer: `sudo systemctl enable --now
frontend-puller.timer`. The app host answers 404 until the first release has been pulled.

### 4. Backend: copy and start

```
rsync -az --delete -e "ssh -i <ssh-key>" \
  --include='.env*.example' --exclude='.env*' --exclude='.git/' --exclude='.github/' \
  --exclude='postgres_data/' --exclude='node_modules/' --exclude='__pycache__/' --exclude='*.pyc' \
  --exclude='logs/' --exclude='*.log' --exclude='*.sql' --exclude='smtp.env' --exclude='hub.env' \
  --exclude='*credentials*' \
  ./ <deploy-user>@<server-ip>:/opt/shoonya/backend/
ssh <deploy-user>@<server-ip>
cd /opt/shoonya/backend && deploy/linode/compose.sh up -d --build
```

If the server holds files in `deploy/linode/` that are not on your branch (for example backup scripts and systemd
units from a branch that is not merged yet), `--delete` would remove them: add `--exclude='deploy/linode/'` and copy
the files you changed in that directory one by one. List the directory before and after, and never touch the backup
key or `/etc/shoonya/`. **Until the puller is installed add `--exclude='docker-compose-linode.yml'` as well**
(`deploy/linode/` covers the Caddyfile). Never put the new `docker-compose-linode.yml` on the server without the new
`deploy/linode/compose.sh`: the old one has no guard, and its `up` takes the API down (see "Deploy and update").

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
ssh <deploy-user>@<server-ip> 'cd /opt/shoonya/backend && deploy/linode/compose.sh up -d --build'
```

`up -d --build` rebuilds the image, re-runs `migrate`, and recreates only the containers whose image or
configuration changed. A frontend change is not part of this: it arrives as a signed release (see "Frontend releases
(pulled)"). Never copy a hand-made `build/` into `frontend-releases/`; to go back to an earlier frontend use `rollback`.
Changes to the puller's own files in `deploy/linode/` take effect only when the install script is run again (below).

**Before the puller is installed** on the server, do not copy the two files that switch Caddy over: add
`--exclude='docker-compose-linode.yml' --exclude='deploy/linode/Caddyfile'` to the `rsync` (excluded files are left as
they are). If they are there all the same, `compose.sh up` and `create` refuse before touching anything, because
compose would recreate `web` and the workers, stop at Caddy and leave them stopped; `down` and `rm` are refused too,
because what they remove could not be created again. `compose.sh stop`, `start` and `restart` keep working: after a
`stop` use `start`. `start` also runs `migrate` again, from the images the containers were made from, so never `start`
after restoring a database for older code (see "Backup and restore"). Never run `docker compose` directly here, and
never put the new compose file on the server without the new `compose.sh`, which holds this guard.

**Never deploy a backend tree older than the frontend puller** (one whose `docker-compose-linode.yml` mounts
`../frontend`): it would point Caddy back at the old hand-built directory and the pulled releases would no longer be
served.

Check the result:

```
deploy/linode/compose.sh ps                    # all services should be (healthy); migrate exits 0
curl -sI https://<app-host>/ | head -1
```

Rollback: rsync the previous working tree (or check out the previous commit and rsync) and run `up -d --build`
again. Migrations are forward-only; restore a backup if a migration must be undone ("Backup and restore": run
`restore.sh` **first**, while the new tree is on the server, then put the previous tree there, then `up -d --build`).
A restored dump from before the upgrade needs none of the `migrate hub` steps below.

**One exception, the Hugging Face import jobs.** If the tree you go back to has no
`backend/hub/migrations/0001_initial.py`, drop their table first, while the new code is still running:

```
deploy/linode/compose.sh exec web python manage.py migrate hub zero
```

This deletes the history of import jobs, and nothing else. The old code does not know the table, so as long as it is
there, deleting a dataset or a user that has an import job fails. If you have rolled back already: deploy the new tree
again, run the command, then go back.

The same holds for the export tables: if the tree you go back to has no
`backend/hub/migrations/0003_hub_export.py`, first run, while the new code is still running:

```
deploy/linode/compose.sh exec web python manage.py migrate hub 0002
```

This deletes the history of exports, with the confirmations of consent and the private copies. Without it, deleting a
project or a user that has an export fails under the old code.

And for the publications: if the tree you go back to has `0004_export_push.py` but no
`backend/hub/migrations/0005_export_publish.py`, first run `deploy/linode/compose.sh exec web python manage.py migrate
hub 0004` (it deletes the record of who published what). Without it the old code cannot store a new export.

**If hub-io is switched on and the tree you go back to has no `hubio` service**, switch it off first, while the new
compose file is still on the server, and delete the `COMPOSE_PROFILES=hub` line from `.env.prod`:

```
deploy/linode/compose.sh --profile hub rm -sf hubio celery-hub hubredis
```

The old compose file does not know these services: its `up` leaves their containers running, and the command above
then answers "no such service". If you have rolled back already, remove them by name:
`docker rm -f shoonya-hubio-1 shoonya-celery-hub-1 shoonya-hubredis-1`.

### Deploying a changed Caddyfile

`deploy/linode/Caddyfile` is bind-mounted into the `caddy` container as a single file. `rsync` replaces a file by writing a
new one and renaming it over the old one, so the container keeps looking at the **old** file (the old inode): after the
rsync, `caddy reload` (or `docker exec <caddy> caddy reload`) reads the old content and reports success without applying
your change. After a deploy that changed the Caddyfile, recreate the container instead:

```
deploy/linode/compose.sh up -d --force-recreate --no-deps caddy
```

`--no-deps` leaves `web`, Postgres and Redis alone; Caddy keeps its certificates because they live in the `caddy_data` volume.
Then check the header that changed, for example
`curl -sI https://<app-host>/ | grep -i content-security-policy`: the live policy **enforces**
`object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'; script-src 'self'` and sends the
full policy as `Content-Security-Policy-Report-Only`, where `media-src` and `connect-src` are still only reported.
(`compose.sh up -d --build` alone does not recreate Caddy for a changed bind-mounted file, because the container
configuration did not change.)

## Frontend releases (pulled)

The server fetches the frontend itself. GitHub never connects to it, and it holds no token or private key for this.

```
GitHub Release (tag frontend-<date>-<time>-<commit>: archive, SHA256SUMS, signature)
   ^ every 5 minutes (frontend-puller.timer -> frontend-puller.service, user shoonya-frontend)
   |  verify the signature, the checksum and the archive  ->  extract  ->  smoke checks
   |  keep the live build's lazy chunks  ->  switch `current` (one rename)  ->  ask Caddy for index.html and the main
   |  bundle; on a mismatch switch back  ->  keep the newest 5 releases
   v
/opt/shoonya/frontend-releases/{releases/<tag>/, current -> releases/<tag>}   <- Caddy, read-only, no restart needed
```

Alerts: the puller writes them as files into its outbox; after every run a helper that runs as root
(`ExecStartPost=+`) mails them through the same path as the backup alerts. A crashed, killed or misconfigured run fails
the unit, and `frontend-puller-failed.service` mails that.

**Why a separate user.** The puller downloads and unpacks files from the internet. It runs as `shoonya-frontend` (no
login, no group but its own, no Docker, no sudo) in a sandbox that may write only `frontend-releases/` and
`frontend-state/`. Its scripts and the public key are root-owned copies, so it cannot change what it trusts.

`index.html` and the other files outside `/static/` are sent without `ETag` and `Last-Modified`. Releases are
reproducible (every file carries the same fixed time), so those validators would be equal for the old and the new
`index.html` and a browser would be told to keep the old one.

### Install and upgrade

The server has no git checkout: export the reviewed commit into a staging directory, then run the install script from
it. The same two commands upgrade the puller, its units or the release key later.

```
# your machine, backend repository
git archive <reviewed sha> deploy/linode docker-compose-linode.yml |
  ssh <deploy-user>@<server> 'S=$(mktemp -d) && tar -x -C "$S" && echo "$S"'          # prints the staging path
# the server
sudo bash <staging>/deploy/linode/frontend-puller-install.sh --source <staging> --dry-run   # checks, changes nothing
sudo bash <staging>/deploy/linode/frontend-puller-install.sh --source <staging>
rm -rf <staging>                         # on a first installation: keep it until step 3 below is done
```

It needs: the backup-alert mail path already deployed, `APP_HOST` and `API_HOST` in `.env.prod`, and the real release
public key in `deploy/linode/frontend-release.allowed_signers` (it refuses the placeholder). It prints the key's
fingerprint: compare it with the one recorded in the frontend repository's `docs/handoff/RELEASE.md`. It rewrites
`/etc/shoonya/frontend-puller.conf`, so re-add anything you added there by hand. On an upgrade stop the timer first
(`sudo systemctl stop frontend-puller.timer`) and start it afterwards. If `.env.prod` sets `FRONTEND_DIR`, the first
installation needs `--live-build <the directory that is served>`. `--enable` (also start the timer) is refused unless
the deployed compose file and Caddyfile serve `frontend-releases/current` and the running `caddy` container mounts it.

### First installation on a server that serves a hand-built frontend

The order matters: the timer is enabled **after** Caddy serves `current`, otherwise the first pull fails its
post-swap check and skips a good release.

1. Back up (`sudo /opt/shoonya/backend/deploy/linode/backup.sh`), note the served page
   (`curl -s https://<app-host>/ | sha256sum`) and save what will change. `-n` keeps the first copy if you repeat this:
   ```
   cd /opt/shoonya/backend
   if grep -q FRONTEND_RELEASES_DIR docker-compose-linode.yml; then
     echo 'STOP: the new compose file is already on the server, a copy of it would be no way back'
   else
     cp -an docker-compose-linode.yml /opt/shoonya/docker-compose-linode.yml.pre-puller
     cp -an deploy/linode/Caddyfile /opt/shoonya/Caddyfile.pre-puller
   fi
   ```
   After a STOP, and with no `.pre-puller` copies from an earlier attempt, put the two old files back first, from your
   machine in the backend repository, then run the block above again:
   ```
   before=$(git log --reverse --format=%H -S FRONTEND_RELEASES_DIR -- docker-compose-linode.yml | head -n 1)~1
   for f in docker-compose-linode.yml deploy/linode/Caddyfile; do
     git show "$before:$f" | ssh <deploy-user>@<server> "cat > /opt/shoonya/backend/$f"
   done
   ```
2. Stage the files and run the install script (above, without `--enable`). It copies `/opt/shoonya/frontend` to
   `releases/frontend-00000000-0000-0000000` ("release zero"), records its digest and history so that `rollback` can
   return to it, and points `current` at it. It refuses a build that `rollback` would not accept. Check:
   `sudo -u shoonya-frontend /usr/local/lib/shoonya/frontend-puller.sh status` shows that tag as `current` (its two
   `check` lines say off here: the command was not given the conf file, see "Commands").
3. Switch Caddy. Copy from the staging directory, the guarded wrapper first:
   `install -m 0755 <staging>/deploy/linode/compose.sh /opt/shoonya/backend/deploy/linode/compose.sh`, then
   `install -m 0644 <staging>/docker-compose-linode.yml /opt/shoonya/backend/docker-compose-linode.yml` and the same for
   `deploy/linode/Caddyfile` (also copy `deploy/linode/frontend-puller*`, so the tree matches the commit; then
   `rm -rf <staging>`). Then
   `cd /opt/shoonya/backend && deploy/linode/compose.sh config --quiet` and
   `deploy/linode/compose.sh up -d --force-recreate --no-deps caddy` (a `reload` would read the old file, see
   "Deploying a changed Caddyfile"). Check: `200`, the same `index.html` hash, the same `Content-Security-Policy`.
   **Undo (also after step 4):** first `sudo systemctl disable --now frontend-puller.timer` (otherwise the next release
   fails its post-swap check against the old directory and is skipped), then copy the two `.pre-puller` files back and run
   the same `up -d --force-recreate --no-deps caddy`. After switching forward again, `unskip` any tag `status` lists
   under `skips:` and enable the timer.
   **The undo does not stick by itself:** with the old compose file back, `compose.sh` lets `up` through, and the next
   full `rsync` brings the new files back, so the `up` after it switches Caddy forward again. Until you mean to switch
   forward, add the two excludes of "Deploy and update" to every `rsync`.
4. `sudo systemd-run --wait --pipe --collect --uid=shoonya-frontend --gid=shoonya-frontend
   -p EnvironmentFile=/etc/shoonya/frontend-puller.conf /usr/local/lib/shoonya/frontend-puller.sh pull --dry-run`
   says `would deploy <tag>`. Then `sudo systemctl enable --now frontend-puller.timer`. Within about six minutes the
   journal says `deployed <tag>`. This first run is also the first one inside the sandbox with real network access:
   check `systemctl --failed` and the journal.

### Commands

```
sudo systemd-run --wait --pipe --collect --uid=shoonya-frontend --gid=shoonya-frontend \
  -p EnvironmentFile=/etc/shoonya/frontend-puller.conf /usr/local/lib/shoonya/frontend-puller.sh status    # or: list
journalctl -u frontend-puller.service -n 50 --no-pager -o cat
systemctl list-timers frontend-puller.timer
sudo systemctl start frontend-puller.service                                  # check for a release now
```

`rollback [<tag>]`, `unskip <tag>` and `prune` run the same way (without the conf file `status` would report both
checks as off, and `rollback` would refuse):

```
sudo systemd-run --wait --pipe --collect --uid=shoonya-frontend --gid=shoonya-frontend \
  -p EnvironmentFile=/etc/shoonya/frontend-puller.conf /usr/local/lib/shoonya/frontend-puller.sh rollback
```

`rollback` switches to the previous release and skips the one it left, so the timer does not bring it back; `unskip
<tag>` undoes that. Its mail goes out with the next timer run (or `sudo /usr/local/lib/shoonya/frontend-puller-alert.sh`).
`touch /opt/shoonya/frontend-state/keep-<tag>` (as `shoonya-frontend`) keeps a release from being pruned. To stop all
automatic updates: `sudo systemctl disable --now frontend-puller.timer`.

`FRONTEND_ALLOW_PREPULLER_ROLLBACK` stays unset: release zero has a recorded digest, so `rollback` accepts it
without the flag.

### Exit codes and alerts

| Exit | Meaning | Mail (subject `Shoonya frontend deploy FAILED: ...`) |
|---|---|---|
| 0 | deployed, up to date, or ignored (draft, prerelease, skipped tag) | none |
| 1 | setup problem (unwritable directory, missing key or inspector) or crash: the unit fails | `crashed` (once a day) |
| 2 | usage, run as root, or a refused `rollback` / `unskip` / `prune` | `crashed` if it happens in the timer's run |
| 10 | verification failed: the tag is skipped | `verify-failed` |
| 11 | smoke check failed: skipped | `smoke-failed` |
| 12 | post-swap check failed: switched back, skipped | `rolled-back-after-check` |
| 13 | another run holds the lock | none |
| 14 | the release has not all its assets yet | none |
| 15 | download, checksum or fetch failed; retried | `fetch-stale` after 24 hours without a fetch |
| 16 | not enough free disk | `disk-low` (once a day) |
| 17 | the latest release is older than the live one | `older-tag` |

A rollback by hand mails `Shoonya frontend rolled back by hand`. The helper sends at most 20 mails a day (5 per
reason), then one `Shoonya frontend alerts suppressed`. Unsent alerts stay in the outbox for a day, then move to
`frontend-state/outbox-failed/`; `status` counts them. Check the mail path with `journalctl -t shoonya-backup -p err`.
The helper looks at 20000 outbox entries a run. If the outbox ever holds more, it removes the entries it looked at that
are not alerts (directories with content move to `outbox-failed/`), so that a later run can reach the alert, and says so in
the journal (`journalctl -t frontend-puller-alert`): find out what filled the outbox.

### Key rotation

The new public key goes to `deploy/linode/frontend-release.allowed_signers` by a reviewed pull request and the install
script is run again; the order of the steps on the release side is in the frontend repository,
`docs/handoff/RELEASE.md`.

### Uninstall

1. `sudo systemctl disable --now frontend-puller.timer`
2. Give the old directory the build that is live now:
   `sudo rsync -a --delete --chmod=u+w --chown=<deploy-user>:<deploy-user> /opt/shoonya/frontend-releases/current/ /opt/shoonya/frontend/`
3. Put the compose file and Caddyfile from before the puller back (the `.pre-puller` copies, or the `git show` commands
   of "First installation", step 1), run `deploy/linode/compose.sh up -d --force-recreate --no-deps caddy` and check that
   the app host answers `200`.
4. `sudo rm /etc/systemd/system/frontend-puller.service /etc/systemd/system/frontend-puller-failed.service /etc/systemd/system/frontend-puller.timer && sudo systemctl daemon-reload`
5. `sudo rm /usr/local/lib/shoonya/frontend-* /etc/shoonya/frontend-puller.conf /etc/shoonya/frontend-release.allowed_signers`
6. Once the site has been checked: `sudo rm -rf /opt/shoonya/frontend-releases /opt/shoonya/frontend-state /var/lib/frontend-puller-alert`
   and `sudo userdel shoonya-frontend`.

Then revert the change in the repository, or keep the two excludes on every `rsync`.

## hub-io (Hugging Face connection)

`hubio` is the only container that talks to Hugging Face (`hubio/README.md`): a small Celery worker on the queue
`hubio`, one job at a time, in its own image (`hubio/Dockerfile`). Two more services belong to it: `hubredis`, a Redis
of its own, and `celery-hub`, the Django worker that receives its messages. Its tasks: `ping`, and `inspect`, `preview`
and `fetch` (the import of a sample), and `push` (an export into a private dataset repository).

- **Off by default.** All three are in the compose profile `hub`: without it, `up` neither builds nor starts them and
  needs no `hub.env`.
- **hub-io is treated as possibly taken over** (it reads files from strangers). The only container it shares a network
  with is `hubredis`: it cannot connect to the platform's `redis`, to Postgres or to `web`. It has no database
  credentials and gets nothing from `.env.prod` except the password of `hubredis`.
- **What a taken-over hub-io can still do:** read and change everything on `hubredis`, send the messages of
  `hub-contract.json` with any values the contract allows, write anything into its job folders, and use the internet.
  `celery-hub` runs nothing but the handlers of those messages (and its own periodic tasks), checks the arguments
  against the contract, accepts JSON only and takes no remote control. `hubredis` refuses the commands that would
  reconfigure it or connect it elsewhere.
- **Limits:** `hubio` 512 MB memory (about 65 MB idle, measured on a test machine; a Parquet file is read by a process
  of its own, held to 288 MB of data) and 128 processes; `hubredis`
  128 MB (64 MB of data); `celery-hub` 768 MB. `hubio` and `hubredis` have a read-only image, all capabilities dropped,
  `no-new-privileges`; no published port.
- **Files:** job folders are on the volume `hubjobs` (`/var/lib/shoonya-hub`), shared by `hubio` and `celery-hub`. They
  are working files, as is `hubredisdata`: neither is backed up. A Docker volume has no size limit: hub-io's own disk
  budget holds only while hub-io behaves.

### Exports

The files of an export are built by `celery-hub`, which the web app wakes over `hubredis`; nothing is sent to
Hugging Face by the build. To let owners ask for exports, add to `.env.prod` the namespaces they may go into, the
first being the default: `HUB_EXPORT_NAMESPACES=your-organisation` (comma separated). Without it the route answers
503. A built export stays on the volume `hubjobs` for 7 days. The private copy of an export (who wrote what, with
names) and the confirmation of consent are in the database, and so are in its backups.

**Pushing.** A built export goes into a **private** dataset repository; a push never makes it public. `hubio` needs two more
lines in `hub.env` (see "Tokens"): `HUB_WRITE_TOKEN=` and `HUB_EXPORT_NAMESPACES=`, the same namespaces as in
`.env.prod` (each side checks its own). The routes are `POST /hub/exports/<id>/push/` (owner and Admin) and, to make a
pushed version gated or public, `POST /hub/exports/<id>/publish/` (the organisation's owner or a superuser, with the
repository's name typed and a statement confirmed; `hubio/README.md`, "Publishing a version"). Until there is a screen:

```
deploy/linode/compose.sh exec web python manage.py hub_push <export id> --as-user <owner or Admin user id>
```

It asks again whether the export may still go out, then prints the commit and the tag, or why nothing was pushed. A
push that fails can be asked for again while the built files are kept (7 days).

**Publishing** keeps the history of the repository, so a version that drops or changes anything an earlier one held is
not published: build it into a new repository name. To close a published repository again, do it on Hugging Face (its
settings, "Change visibility"); this platform does not unpublish.

### Switch it on

1. In `/opt/shoonya/.env.prod` add two lines: `HUB_REDIS_PASSWORD=` with the output of `openssl rand -hex 32`
   (hex: it goes into an address), and `COMPOSE_PROFILES=hub`.
2. `cd /opt/shoonya/backend && deploy/linode/compose.sh up -d --build`
3. `deploy/linode/compose.sh ps` lists `hubio`, `hubredis` and `celery-hub` as healthy (after about a minute), and
   `deploy/linode/compose.sh exec web python manage.py hub_ping` prints `hub-io answered in N ms`.

**Short outage:** every Django container reads `.env.prod`, so the `up` after a change to it recreates `web` and the
workers (the API is away for under a minute). `db` and `redis` are not recreated.

**Deploy Django and hubio together.** Both images hold a copy of `hub-contract.json`, and each refuses a message the
other's newer version adds to. `compose.sh up -d --build` builds both; never recreate `hubio` or `celery-hub` alone from
a tree that changed the contract.

**Limits.** An organisation imports at most 20,000 rows at once and 100,000 in 24 hours, asks for at most 20 imports in
24 hours (also ones that save nothing) and runs one at a time. hub-io does one job at a time, for all organisations.

**Importing without the screens.** `hub_import` checks a dataset and imports a sample of it into a
`DocumentRecord` dataset, as an organisation owner or Admin and within the same limits as the screens:

```
deploy/linode/compose.sh exec web python manage.py hub_import --as-user <user id> --dataset <dataset id> \
  --repo HuggingFaceFW/fineweb-2 --config trp_Latn --split train --rows 50 --seed 7 \
  --language Kokborok --external-id-column id
```

It stops after the check and prints the licence; add `--accept-license` to import.

For a dataset the viewer cannot show (a private one of a free account, or one without a viewer) the check also lists its
data files (`.parquet`, and `.jsonl`, `.json`, `.csv`, `.tsv`, also `.gz`). Name the ones to read, instead of
`--config` and `--split`. Parquet files are read in parts; when all the named files are Parquet, `--mode spread` or
`--mode random` samples them (`hubio/README.md`, "Parquet"):

```
deploy/linode/compose.sh exec web python manage.py hub_import --as-user <user id> --dataset <dataset id> \
  --repo <owner>/<name> --files data/train.jsonl --rows 100 --language Kokborok --accept-license
```

While hub-io runs a job, `hub_ping` can report no answer: the ping waits behind the job. A `COMPOSE_PROFILES` variable in
your shell overrides the one in `.env.prod`.

### Switch it off

1. `deploy/linode/compose.sh --profile hub rm -sf hubio celery-hub hubredis`
2. Delete the `COMPOSE_PROFILES=hub` line from `.env.prod`. Deleting the line alone leaves the containers running.

The next `up` recreates `web` and the workers (short outage, as above). Before rolling the tree back, see "Deploy and
update".

### Tokens

Optional: public datasets need none. Tokens live in `/opt/shoonya/hub.env` and nowhere else (not in `.env.prod`, the
database, git or a chat), and only `hubio` reads that file. The operator types them in. Compose reads the file as the user who runs
`compose.sh`, so it must be **owned by the deploy user, mode 600**: with a root-only file `up` fails with
"permission denied" while hub-io is on.

```
install -m 600 /dev/null /opt/shoonya/hub.env   # once, as the deploy user; then edit it
```

| Line in `hub.env` | What it is for |
|---|---|
| `HUB_READ_TOKEN=` | reading private and gated datasets |
| `HUB_WRITE_TOKEN=` | pushing and publishing exports; without it nothing is pushed or published |
| `HUB_EXPORT_NAMESPACES=` | the namespaces a push may go into, comma separated; without it nothing is pushed |

Create the read token on Hugging Face as a **fine-grained token with read access only**, limited to the repositories (or the one
organisation) whose data may be imported. Private repositories the token can read are checked, previewed and imported
by a superuser only; every organisation owner and Admin on this server can import any **gated** dataset the account of
the token has been given access to. A gated dataset needs its terms accepted by that account. After editing the file,
recreate `hubio` (the command below, without the revoking). A wrong or expired token can make public datasets fail too:
remove the line to go back to anonymous reading.

The write token is a second fine-grained token, with write access to the export namespace **only** (a push creates
repositories there, so it cannot be limited to one repository that already exists). It also has to be allowed to change
the settings of those repositories (gated access, visibility). It is used for pushes and publications and nothing else.

To rotate a token: create the new one on Hugging Face, put it in `hub.env`, run
`deploy/linode/compose.sh up -d --force-recreate --no-deps hubio`, check `hub_ping`, then revoke the old one on Hugging
Face. If a token may have leaked, revoke it first.

To rotate `HUB_REDIS_PASSWORD`: edit `.env.prod`, then `deploy/linode/compose.sh up -d` (short outage, as above).

### Logs

`deploy/linode/compose.sh logs --tail 100 hubio celery-hub hubredis`. Query strings and tokens are removed from
`hubio`'s log records (`hubio/hubio/redact.py`). A line "Received unregistered task" or "ContractError" in `celery-hub`
means hub-io sent something it must not: treat it as taken over (switch it off, revoke its tokens).

## Loading data

How to load a dataset file into a dataset instance (organisation owner or superuser, `POST /data/instances/<id>/upload/`,
file key `dataset`).

- **CSV for any file with a `metadata_json` column.** The column is read as text and parsed as JSON. A JSON or YAML
  upload hands the column over as an object, which cannot be parsed; the upload fails with a message that says so
  (CSV is the format to use). TSV, XLS and XLSX hold text cells too.
- **25 MB per file** (`DATASET_UPLOAD_MAX_MB`, default 25; larger files get HTTP 413). The file travels through the Redis
  broker, so split bigger datasets and upload the parts. Caddy additionally caps request bodies at 100 MB
  (`request_body max_size` in `deploy/linode/Caddyfile`); the 25 MB cap is the one you meet first.
- **The same file cannot be uploaded twice into one instance.** The platform has no row lookup: every upload creates
  new rows. The route computes the SHA-256 of the file's bytes; if that content was already imported into the instance
  it answers `409` with the date and the row count, and nothing is queued. Intentional repeats need the form field
  `force_duplicate=true`. A file is recorded only after a successful import, so a failed upload does not block the
  corrected file (or the same file again). Different files, and the same file in another instance, are fine. The
  history is `GET /data/instances/<id>/upload_history/` (file name, SHA-256, rows, date; no user data), owner or
  superuser only. When the instance's items are deleted until none are left (`delete_data_items`), its upload log is
  cleared too, so the same file is accepted again; if the items were removed another way (database, admin), the log
  stays and the repeat needs `force_duplicate=true` (a form field of the same request; there is no button for it in the
  UI, use `curl` or the API).
- **Reading a failed upload.** The import is one transaction: a failed upload saves nothing. Open the dataset's task
  history (logs, task `dataset.tasks.upload_data_to_data_instance`); the result is `DatasetUploadError` followed by a
  report with one line per problem, `row N, column C: message`. Row 1 is the first data row below the header (the
  header is not counted). At most 200 problems are listed (the report says when there may be more) and every message
  is cut to 200 characters (characters outside the Basic Multilingual Plane, for example Chakma or emoji, show as `?`
  in these messages). Row numbers count the rows of the file, also with `deduplicate=true`. Excel's "CSV UTF-8" (with a
  byte order mark) is accepted. A missing required column, an empty file and an unreadable file are reported on their own.
  Fix the file, then upload it again.
- **`deduplicate=true` only removes identical rows inside the uploaded file.** It does not compare with rows already in
  the instance. Deduplicate offline and send `deduplicate=false`.
- **Deploy order.** Restart the web container and the Celery workers **together** when you deploy this: the upload now
  passes extra task arguments, and a worker still running the old code rejects them with a `TypeError` (nothing is
  imported, nothing is damaged; upload again after the restart).
- **Random sampling seed.** A project made with random sampling stores `sampling_seed` in its sampling parameters (the
  project id unless the request gave one). The same seed on the same data gives the same sample. A seed written as
  digits only (`5`, `"5"` or `"05"`, at most 18 digits) is the number; any other text is its own seed (`"5x"` differs
  from `5`).
- **Recommended procedure.** (1) Dry run the exact files on a local stack (`docker-compose-local.yml`) and fix every
  reported row. (2) Take a backup first (see "Backup and restore"). (3) Upload into an **empty** instance, one part at a
  time, and compare the row counts with `upload_history`. (4) Never "fix" a half-loaded instance by uploading again:
  delete the instance's items or use a fresh instance.

## Logs

```
deploy/linode/compose.sh logs --tail 100 web          # gunicorn access and error log
deploy/linode/compose.sh logs --tail 100 celery celery-low celery-beat
deploy/linode/compose.sh logs --tail 100 caddy        # TLS issuance, proxy errors
deploy/linode/compose.sh logs --tail 100 hubio celery-hub hubredis   # Hugging Face connection, when switched on
journalctl -u shoonya-backup.service                  # nightly backup runs
journalctl -u frontend-puller.service                 # frontend releases (see "Frontend releases (pulled)")
sudo journalctl -u ssh -u fail2ban                    # SSH and bans
```

Docker keeps at most 5 x 10 MB per container. If SMTP is not configured, mails appear in the `web` log.

## Change the domain

Everything derives from two values, so moving to a real domain is one edit plus a rebuild of the frontend:

1. Point two DNS A records (for example `app.example.org` and `api.example.org`) at the server IP and wait for them to resolve.
2. Edit `APP_HOST` and `API_HOST` in `/opt/shoonya/.env.prod`.
3. `deploy/linode/compose.sh up -d` (recreates `web`, Celery and Caddy; Caddy fetches new certificates).
4. **First** run the puller's install script again (it rewrites `/etc/shoonya/frontend-puller.conf` from `.env.prod`).
   **Then** change the `REACT_APP_BASE_URL` secret of the frontend repository to `https://<api-host>` and publish a new
   release. The other order makes the puller check the new release against the old host names and skip it; if that
   happened, run `unskip <tag>` (see "Commands").
5. Check `curl -sI https://<app-host>/` and a login. Existing tokens keep working (same `SECRET_KEY`, same
   passwords).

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
prints `RESTORE TEST PASSED`, and drops the scratch database. The live database is not touched: like `restore.sh`, it
refuses a dump that would reach outside the scratch database. Do this after the first backup and now and then
afterwards.

**Real restore (disaster recovery, undoing a migration, or moving servers).** This replaces the live database: what
was written after the dump was taken is not in it.

```
cd /opt/shoonya/backend
sudo deploy/linode/restore.sh /var/backups/shoonya/shoonya-<stamp>.sql.gz
deploy/linode/compose.sh exec -T redis redis-cli FLUSHALL      # queued tasks of the replaced database, see below
deploy/linode/compose.sh up -d --build
```

`restore.sh`:

1. refuses, before loading anything, a dump that is cut short (broken gzip, or no closing line of `pg_dump`) or that
   reaches outside one database (`\connect`, `DROP DATABASE`, roles: `pg_dump --create` and `pg_dumpall` do that and
   would destroy the live database). Make dumps as `backup.sh` does: `pg_dump --clean --if-exists --no-owner`;
2. refuses if the disk has no room for a second copy (the larger of the live database and the unpacked dump, plus
   `RESTORE_MARGIN_MB`, default 1024);
3. creates an empty database `<db>_restore_<stamp>` and loads the dump into it, while the app keeps running; a load
   with no tables, migrations or users is refused;
4. stops `web`, the Celery services and `celery-hub`;
5. renames the live database to `<db>_before_restore_<stamp>` and the loaded one to `<db>`, both or neither.

**It leaves the app stopped.** Before starting it:

- **Clear the queued tasks.** Celery messages wait in Redis, which a restore does not touch. They name rows by id, and
  in the restored database an id can be missing or belong to something else. `redis-cli FLUSHALL` on the platform's
  `redis` drops the queues, the task locks and the rate-limit counters; nothing there needs keeping (the schedule of
  `celery-beat` is in Postgres). Queued work is lost: ask for it again. With hub-io on, its own Redis holds messages
  too (it refuses `FLUSHALL`):
  ```
  deploy/linode/compose.sh stop hubio
  deploy/linode/compose.sh exec -T hubredis sh -c 'export REDISCLI_AUTH="$HUB_REDIS_PASSWORD"; redis-cli --scan | while read -r k; do redis-cli del "$k"; done'
  ```
- **To go back to older code,** run `restore.sh` first (an older tree may not have the script), then put the older tree
  on the server, then `up -d --build`. Only that is safe: `compose.sh start`, and `up -d` without `--build`, run
  `migrate` from the newer image and upgrade the restored database again.

`up -d --build` runs `migrate` from the tree on the server, which brings a dump from an older version up to that tree.

- **If it prints `FAILED`**, the database in use was not changed. A failure before step 4 leaves the app running; after
  it, `deploy/linode/compose.sh start` brings the app back. A swap usually fails because something else is connected to
  the database (a shell, a running backup): close it and run the script again. If it says the swap **did** happen, or
  that it could not look, believe `psql -l` (`compose.sh exec -T db sh -c 'psql -U "$POSTGRES_USER" -l'`): a
  `<db>_before_restore_<stamp>` means the dump is now live.
- **A leftover `<db>_restore_<stamp>`** (the script was killed outright, or the server rebooted while it loaded) is an
  unfinished copy that nothing uses. It takes disk space; drop it:
  ```
  deploy/linode/compose.sh exec -T db sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE <db>_restore_<stamp>"'
  ```
- **Afterwards,** once the restored data has been checked, drop the old database the same way
  (`<db>_before_restore_<stamp>`, the script printed its name). Until then the server holds two copies.

**To undo a restore** while the old database is still there, swap the names back. `<db>` is `DB_NAME` of `.env.prod`
(leave `celery-hub` out if the tree on the server has no hub-io):

```
cd /opt/shoonya/backend
deploy/linode/compose.sh --profile hub stop web celery celery-low celery-beat celery-hub
deploy/linode/compose.sh exec -T db sh -c 'psql -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -d postgres' <<'SQL'
BEGIN;
ALTER DATABASE "<db>" RENAME TO "<db>_undone";
ALTER DATABASE "<db>_before_restore_<stamp>" RENAME TO "<db>";
COMMIT;
SQL
```

Then, as after a restore: clear the queued tasks, put the code that goes with that database on the server, and
`compose.sh up -d --build`. Drop `<db>_undone` when you are sure.

**Never load a dump into the database in use** (`gunzip -c ... | psql -d "$POSTGRES_DB"`). The `DROP ... IF EXISTS`
statements of a dump name only what was there when it was taken. A table added since, for example those of the `hub`
app, still points at the old tables, so dropping them fails and the load stops with the database half restored.

**On a fresh server** there is only an empty database and nothing queued. Start the database alone, restore, then start
everything (on a server without the puller yet, create `/opt/shoonya/frontend-releases` first, see "3. Frontend"):

```
cd /opt/shoonya/backend
deploy/linode/compose.sh up -d --wait db
sudo deploy/linode/restore.sh /var/backups/shoonya/shoonya-<stamp>.sql.gz
deploy/linode/compose.sh up -d --build
```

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
follow "Real restore" under "Backup and restore" (`restore.sh`, clear the queued tasks, `up -d --build`); delete the
copy afterwards. On a new
server first restore `.env.prod`, `smtp.env` and the other saved secrets, then follow "On a fresh server" there.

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

## Rotate secrets

- **`SECRET_KEY`**: edit `.env.prod`, then `deploy/linode/compose.sh up -d`. This invalidates every issued login
  token and session, so all users sign in again.
- **`SECRET_KEY_RESET_PASSWORD`**: same; only outstanding reset links stop working.
- **`DB_PASSWORD`**: the database keeps the password it was created with, so change both. Generate the new value
  on the server and keep it off the command line (this form reads it from a variable and sends the SQL on stdin):
  ```
  NEW=$(openssl rand -hex 24)
  printf "ALTER USER \"%s\" PASSWORD '%s';\n" "$(grep ^DB_USER= /opt/shoonya/.env.prod | cut -d= -f2)" "$NEW" |
    deploy/linode/compose.sh exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
  sed -i "s/^DB_PASSWORD=.*/DB_PASSWORD=$NEW/" /opt/shoonya/.env.prod && unset NEW
  deploy/linode/compose.sh up -d
  ```
  Take a backup first.
- **SMTP credentials**: edit `smtp.env`, then `deploy/linode/compose.sh up -d`.
- **Admin password**: change it in the app, or rerun the `create_admin.py` step after editing the credentials
  file *and* resetting the user with `manage.py changepassword`.
- **SSH key**: add the new key to `/home/<deploy-user>/.ssh/authorized_keys`, verify a new session, then remove the old one.

Never paste secrets into commands that other users can see in `ps`, into the repository, or into chat.

## Django admin access (SSH tunnel)

The admin is not on the public hostnames. From your own machine:

```
SHOONYA_HOST=<server-ip> SHOONYA_USER=<deploy-user> SHOONYA_KEY=<ssh-key> deploy/linode/admin-tunnel.sh
# then open http://localhost:8001/admin/ and sign in with a superuser; Ctrl-C closes the tunnel
```

The script finds the `web` container's address on the server and forwards `localhost:8001` to it over SSH
(`ssh -L`), so the admin never touches the internet. Without the script:
`ssh -N -L 8001:<web container ip>:8000 <deploy-user>@<server-ip>`, where the address comes from
`docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' shoonya-web-1`.
For shell-level admin tasks use `deploy/linode/compose.sh exec web python manage.py shell`.

## Tests

The authorization, tenancy, password-reset, throttling and export tests live in `backend/shoonya_backend/tests/`.
They create users and wipe rate-limit keys, so they run **only** on the throwaway stack in `docker-compose-test.yml`
(its own Postgres in tmpfs and Redis, no published ports, dummy credentials; it runs with `PROD_SECURITY=true` and
`NUM_PROXIES=1` like the live server). **Never** run them with `docker-compose-linode.yml`, `compose.sh` or on the
server: they would hit the live Postgres and Redis.

```
docker compose -f docker-compose-test.yml run --rm web python manage.py test shoonya_backend --noinput
docker compose -f docker-compose-test.yml run --rm hubio python -m pytest -q    # hub-io's own tests
docker compose -f docker-compose-test.yml down
```

Run them before every deploy. **CI:** the `backend-tests` workflow (`.github/workflows/backend-tests.yml`) runs exactly
this stack on every pull request and on pushes to `master`, in parallel jobs, each with its own stack, and no secret is used:
four `backend-tests-shard (N)` jobs build the image and each run a quarter of `manage.py test shoonya_backend --noinput
--verbosity 2` (whole test modules, balanced by `scripts/ci/shard-weights.txt`, through the test runner
`scripts/ci/ci_runner.py`); one `backend-tests-checks` job runs `makemigrations --check --dry-run` (a model change without
its migration fails the build), the inherited app tests (below), one `hub_ping` round trip from Django to a hub-io
worker and a whole import with only Hugging Face made up (`scripts/ci/hub_roundtrip.sh`); one `backend-tests-hubio` job runs the tests of `hubio/` without a network; the job named **`backend-tests`**, the required check,
runs last, always, and is green only when every one of those jobs succeeded and `scripts/ci/check_shards.py` finds in the
shard reports that every discovered test ran exactly once in exactly one shard and none failed (a shard that was skipped,
cancelled or never reported turns it red). The build and test steps have a time limit (25 minutes for a shard), the structure of the workflow (the gate's name, `needs`, `always()`, the matrix, no `continue-on-error` or `|| true` on a gating step, pinned actions, no path filters) is checked by `scripts/ci/check_workflow.py` in `test_ci_workflow`, a change to `.github/` or `scripts/ci/` needs its owner's review (`.github/CODEOWNERS`; it is enforced once branch protection requires code-owner review, planned 3.0-9; a pull request runs the workflow of its own commit, so the review is the control), and `--verbosity 2` prints each test name, so a hang
shows which test it is. A new test file needs no list entry (a file missing from `shard-weights.txt` gets a default
weight); to rebalance, re-measure with `--report` (see the header of `shard-weights.txt`). One test,
`test_wave4_body_sweep`, takes a quarter to a third of the suite and so sets the minimum time of the job. A second step runs the inherited app tests outside
the gate (`users`, `workspaces` and the apps whose `tests.py` is empty) and compares what fails with
`scripts/ci/known-failures.txt`: four tests fail on `master` today (`users.tests.UserTestcase` `test_invite_users` and
`test_sign_up_user`, `workspaces.tests.UserTestcase` `test_archive` and `test_assign_manager`). They are listed, not skipped:
a new failure, or a listed test that starts to pass, turns the job red (delete its line when you fix it). Tests of a **new Django app** run in CI only if the app is added to the label list of that step in
`.github/workflows/backend-tests.yml` (or if its tests live under `backend/shoonya_backend/tests`, which the gate
discovers); a floor on the number of tests the gate runs is a follow-up idea. The inherited `tests.yml` and `linters.yml`
(black on Python 3.7, which the hosted runners no longer carry; a repository-wide `black --check` would need a 75-95 file
reformat, a non-required job on changed files only is a possible follow-up) and upstream's `build-deploy.yaml` were removed. What they guard:

- `test_authorization`: an anonymous sweep over every URL; it fails if a route outside the short public list answers
  an anonymous request (catches the "decorator on a ViewSet method is ignored" mistake).
- `test_wave3_route_sweep`: the authenticated sweep. It walks every route, and for every route with an object id calls
  it, as an annotator, a workspace manager, the owner and the Admin role of one organisation, with the id of an object
  of another organisation written as `5`, `+5`, ` 5`, full-width digits, `05`, `5/`, `5.0` and `-5` (and, for projects,
  tasks, annotations and predictions, as a colleague who is not a member). Every answer must be 401/403/404/405 with none
  of the other organisation's data in the body, and the stored data must be unchanged. The build also fails when a
  **new route** appears that the sweep cannot classify: a ViewSet that does not use `ScopedViewSetMixin`, one with ids but
  no fixture in the test, or a plain view that is not listed (with a reason) in `NOT_ID_SCOPED`.
- `test_wave4_body_sweep`: the other half of the sweep. The id in the path is the caller's OWN object and every id in
  the body and the query string names an object of a third organisation, for every route (also those with no id in the
  path), as annotator, reviewer, super checker, workspace manager, owner and Admin role. Celery jobs are captured and
  mail is read from the outbox; the build fails on a foreign id in a queued job, a mail to a foreign address, any change
  to the third organisation's rows or a new link to them, a 500 answer, or a route the sweep never reached.
- `test_wave3_route_sweep` also lists every route that is not a ViewSet (all of `functions/*` one by one, no prefix
  exemption) and asserts the literal `[0-9]+` id pattern.
- `test_wave7_task_lists`, `test_wave7_analytics`, `test_wave7_creator`, `test_wave7_stage_guards`, `test_wave7_unassign`,
  `test_wave7_pages`, `test_wave7_mutation_gaps`: regression tests for the seventh review (names instead of e-mail addresses
  in the review and super check lists and a missing `page`, project reports by the right to edit, the organisation,
  project and workspace creator, the reviewer and super check stage rules, review creation, the notification order,
  held tasks of the unassign routes, junk page numbers, the two mutants that survived wave 6).
- `test_wave7b_findings`, `test_wave7b_mutation_gaps`: regression tests for the eighth review (the task list of a plain
  member who is a manager of another workspace, `req_user` text, the member list of a dataset, the frozen members of a
  project, the organisation-wide project report, and the three wave-7 mutants that survived: the creator cache is per
  person, the creator rule is contact details and not activity, a creator is slim without a request).
- `test_wave6_profile`, `test_wave6_patch_guard`, `test_wave6_deallocate`, `test_wave6_mutation_gaps`,
  `test_wave6_page_size`: regression tests for the sixth review (profile record, rewriting finished work, deallocation by
  task ids and the editor test, the three mutants that survived wave 5, page sizes).
- `test_wave5_downstream`, `test_wave5_members`, `test_wave5_member_privacy`, `test_wave5_label_config`,
  `test_wave5_layers`, `test_wave5_availability`, `test_wave5_minor`: regression tests for the fifth review (finished
  work and annotation delete, the `remove_*` ids, slim member records, the label config policy, one test per layer of the
  unassign routes, scheduled report recipients, the throttle, page size and id range, and the Minor items).
- `test_wave4_unassign`, `test_wave4_lookups`, `test_wave4_id_kinds`, `test_wave4_email_change`, `test_wave4_minor`:
  regression tests for the fourth review (unassign routes, the lookup whitelist, find-and-replace, update_email, and
  the smaller items: annotation reads, tokens that die with the password, bulk-delete limits, upload cap, invite
  limits, owner-only settings).
- `test_wave3_mass_assignment`: every writable relationship and identity field named in the third review (annotation
  task / author / type / parent, task project and people, project organisation / workspace / datasets, workspace
  organisation, dataset organisation / users / items, people added to projects, workspaces and datasets).
- `test_wave3_scope`: odd id forms on the routes the reviewer used, activity of other users, workspace-manager scope,
  datasets and the `schedule_*` jobs, bookmarks, within-project checks, audio files, e-mail change limit.
- `test_wave3_proxy`: login limits behind the proxy with `X-Forwarded-For` (a forged first entry does not reset the
  budget, two clients behind one proxy address do not share one).
- the wave 2 tests: tenancy matrix, role escalation, platform routes and the calls the annotation, review and
  super-check screens make.

## Who may do what (permission model)

All rules live in `backend/shoonya_backend/scope.py`; views use it instead of re-implementing checks.

- A **superuser** (Django `is_superuser`) is the platform operator and sees everything. It is never derived from a role
  and cannot be created through the API.
- **Organisation owner and the Admin role** act on everything in their own organisation only. Nobody can assign a role
  above their own; only a superuser can create an Admin; only a superuser or an Organisation Owner can give somebody the
  Organisation Owner role, and only they can demote, deactivate or reactivate an Organisation Owner (the Admin role can
  still edit the rest of an owner's record); nobody edits someone ranked above them.
- **Workspace managers** act on the workspaces they manage (and see the projects they are members of). They cannot read
  reports, member lists or analytics of another workspace of the same organisation, and see activity only of people
  who work in their workspaces. In a project of ANOTHER workspace that they were added to as annotator, reviewer or super
  checker they are a plain member, whatever their role. What is decided by the right to edit that project
  (`can_edit_project`: workspace manager of the project's workspace, owner, Admin, superuser) and not by the role: the
  project reports (`POST /projects/<id>/get_analytics/`, all three report types, with the e-mail address of every person;
  `test_wave7_analytics`), the full task list of the project (`get_project_tasks`) and every branch of `GET /task/`
  including `task_status` without `req_user` (`test_wave7b_findings.RV8_A_TaskStatusListByRole`); such a manager gets
  their own report and their own tasks only. `req_user` of `GET /task/` is a user id written in plain digits (anything
  else is a 400; `test_wave7b_findings.RV8_G_ReqUserIsAnId`). The report of a whole **organisation**
  (`POST /functions/schedule_project_reports_email` with `organization_id`, the statistics of every project of it) is for
  that organisation's owner / Admin (and a superuser); a workspace manager asks for the report of a workspace he runs
  (`workspace_id`), and an id that is empty or not plain digits is refused, not skipped
  (`test_wave7b_findings.RV8_D_OrgLevelProjectReportForAnyManager`). The member list of a dataset
  (`GET /data/instances/<id>/users/`, open to the managers who may see the dataset) gives e-mail address, role and
  accepted-invite flag only for the people whose contact details the caller may view, and id, user name and first and
  last name for the others, like the member lists of a project (`test_wave7b_findings.RV8_B_DatasetUsersList`); the
  frozen (removed) members in the project record follow the same rule
  (`test_wave7b_findings.RV8_C_ProjectFrozenUsers`). One list that carries e-mail addresses is open to every workspace manager of the
  organisation on purpose, and it is the only one: `GET /organizations/<id>/users/` (re-checked: the member lists of
  a workspace, `list-managers` and the project records are refused or slimmed for a manager who does not run that
  workspace or project) gives owner, Admin, superuser and every workspace manager (of any workspace) the id,
  user name, first and last name, e-mail address, role and accepted-invite flag of every person of the organisation
  (never phone number, pending e-mail or active flag). The dialogs that add people to a project, workspace or dataset, the
  Members tab and the Invites tab need those fields (the e-mail to pick a person, the role to offer only people who may
  review or super check); annotators, reviewers and super checkers get 403
  (`test_wave7_creator.OrganisationUserListIsDocumented`). Removing a person from a workspace (`removemembers`) freezes them in the projects of
  that workspace only, `export_project_tasks` and `change_task_language_field_to_project_target_language` need the
  right to edit that project, a manager can start a project only from datasets shared with them, and the export results
  of a project (`get_async_task_results`) are for the people who run it (`test_wave5_minor`).
- **Taking somebody off work** (deactivation, `removemembers`, the project's `remove_annotator`, `remove_reviewer` and
  `remove_superchecker`) releases all three roles they hold in the project and deletes only their own rows that were
  never submitted or given and that nothing is built on. Submitted work counts as submitted even if it was turned back
  into a draft or skipped since. Submitted, reviewed and sent-back work stays. Work sent back to a removed annotator
  returns to the review; a row that holds nothing to check (no answers, or a skipped return) is taken over by the next
  annotator who pulls the task. A task that waits for a removed reviewer or super checker is open to a pull again, and
  whoever pulls it takes their row over; a change of project stage does not hand it back. Nothing can be sent back to a
  removed annotator (`test_removal_keeps_work`). Deactivation reaches every project the person works in; the project
  editor's deallocate actions are unchanged and still delete what is built on the work.
- **Annotators, reviewers and super checkers** see the projects they were added to. What the tests pin down for them:
  they write only their own annotations (an annotator patches only annotations they wrote); the only task update they
  can make is skipping a task, they cannot delete tasks, create projects or write predictions
  (`test_wave2_tenancy`); `GET /annotation/<id>/` returns their own annotation, and another person's only to the
  reviewers, super checkers and managers of that project (`test_wave4_minor`); the unassign routes act only on their
  own work in that project, never on a co-worker's annotation (`test_wave4_unassign`), and a person gives back only
  work they have not submitted (`unlabeled`, `draft`, `skipped`; `unreviewed` / `unvalidated` for reviewers and super
  checkers) that nobody has built on and that is not past their stage: finished work is reset only by a project editor
  (workspace manager of the project, owner, Admin), and an annotation that has a review under it cannot be deleted
  through `DELETE /annotation/<id>/` by anybody (`test_wave5_downstream`). The same rule covers rewriting: `PATCH
  /annotation/<id>/` (also with `auto_save`) and the find-and-replace route answer 403 to a person who does not edit the
  project when the task is already past the annotation's stage (annotator work: `reviewed` and later; review: `super_checked`
  and later; super check: `exported` and `freezed`) or when the next stage is built on it (an annotation with a review that
  is not `to_be_revised`, a review with a super check that is not `rejected`), and a super check is written only on a task that
  has reached it (`reviewed` or `super_checked`); revising after `to_be_revised`, re-reviewing after a super check
  rejection and autosave while working still work (`test_wave6_patch_guard`, `test_wave7_stage_guards`). A review is
  created through `POST /annotation/` (`mode=review`) only on an `annotated` task. The unassign routes apply the same table
  to the tasks the caller holds without an annotation of theirs (for example after a project manager deleted the super check:
  `super_check_user` stays set), so a held `exported` task is not sent back (`test_wave7_unassign`). "Edits the project" means workspace manager *by role* of the project's workspace, owner, Admin
  or superuser: a manager who was demoted but is still listed in the workspace is not one (`test_wave6_deallocate`).
  A project editor deallocates tasks by id (`{"task_ids": [...]}` without naming a person: the tasks of whoever holds them
  in that project); anybody else only their own. Analytics and recent
  tasks of another user are refused (`test_wave3_scope`). Search and filter keys are limited to the fields of the data
  (`test_wave4_lookups`), so a search cannot be used to probe other tables. Reading what other members of the *same
  project* do (task lists) is allowed: they work on the same tasks, and the review list names the annotator and the
  super check list the reviewer and annotator **by user name** (`annotator_username`, `reviewer_username`); the e-mail
  address of those people (`annotator_mail`, `reviewer_mail`) is added only for the people who edit the project
  (`test_wave7_task_lists`; a person's own address, `user_mail`, is always in their own list). Of the other members of a
  project they get only the
  id, user name and first and last name (no e-mail, phone, pending e-mail, role or active flag); the people who run
  the project get the full record (`test_wave5_member_privacy`), except that the creator of a project or workspace
  (`created_by`) is shown in full only when the viewer may view that person's contact details (below): a workspace manager
  who has no business with the owner who made the project gets the owner's id and name only (`test_wave7_creator`).
  The creator of the organisation (on a hosted installation the platform operator) is nested in every profile and in
  `/organizations/` as `{id, username}`; the full record (e-mail, role) goes only to the organisation's owner and Admin
  and to a superuser. The profile route `GET /users/account/<id>/fetch/` follows
  the same rule: the full record (phone, e-mail, pending e-mail, role, active flag) goes only to the person, a superuser,
  the owner/Admin of the organisation and the workspace manager of a workspace the person belongs to or of a project of
  such a workspace they work in; everybody else gets name, photo, languages, participation type and the organisation
  title (`can_view_contact_details`, `test_wave6_profile`).
- **Every ViewSet uses `ScopedViewSetMixin`** (`scope.py`). Its URL id must be plain digits (`lookup_value_regex =
  "[0-9]+"`, and the id is re-checked in `initial()`), and before any action runs the id is looked up in the objects
  the caller may see (`scoped_objects()`: visible projects, tasks of those projects, the caller's own organisation,
  workspaces and datasets of that organisation, people of that organisation). An id outside that set, or not written as
  plain digits (`+5`, ` 5`, `５`, `5.0`), answers 404 whatever the action. `get_queryset()` is the same set. A ViewSet
  that forgets `scoped_objects()` fails with an error, and the route sweep fails the build for one that does not use the
  mixin at all. Exceptions with a reason: the invite code of the public sign-up call, the public login routes, and the
  public task counter `/organizations/public/<id>/cumulative_tasks_count/` (any organisation id; for another
  organisation only workspaces that opted in to public analytics are counted).
- What the id check does **not** do: which *role* may use an action inside the organisation is still decided by the
  decorators and checks of each action (owner-only actions answer 403 to a manager, and so on); body fields that name
  other objects (`user_id`, `dataset_id`, `workspace_id`, `organization_id`, `ids`, ...) are checked in each view and
  serializer, not by one general rule (people and datasets must belong to the object's own organisation).
  `remove_annotator`, `remove_reviewer`, `remove_superchecker` and `remove_frozen_user` resolve the ids through the
  caller's organisation and the project's members of that role, and change nothing when one id does not resolve
  (`test_wave5_members`). `test_wave4_body_sweep` is the safety net: it names ids of a third organisation, written as
  integers, text, floats, dicts and mixed lists, in the body and query of every route and fails on any change to that
  organisation, on its frozen users, notifications and reviewer / super check links, on a job queued with its ids and
  on any 500 answer. The Celery tasks that the web process queues trust the ids they were handed.
- Writable fields: relationship and identity fields are read-only on update (`TaskUpdateSerializer`,
  `AnnotationUpdateSerializer`, `PredictionUpdateSerializer`, `ProjectUpdateSerializer`, `WorkspaceUpdateSerializer`),
  and on create the people, datasets and data items named must belong to the organisation of the object being created.
- Tasks, annotations and predictions are scoped through their project; annotators patch only annotations they wrote.
- Anonymous routes are only login, reset password and accepting an invite. The language list and the task counter
  (`/organizations/public/<id>/cumulative_tasks_count/`) need a login.
- Celery control (`/tasks/get_celery_tasks`, `stopping_celery_tasks`, `resume_celery_task`, `delete_celery_task`) is
  superuser only. Reports and bulk downloads always run as the logged-in user. Task audio (`/task/get_audio_file/`) is
  off while no object storage is configured, and then only serves the audio of a task the caller can see.
- Web requests run with a 60 s PostgreSQL `statement_timeout` (`DB_STATEMENT_TIMEOUT_MS`); Celery workers have none.
- Task pulling takes a database lock per project and stage (`ProjectTaskRequestLock`, unique per project and stage, 5 s);
  a request releases only its own lock.
- Frontend changes the backend expects: all of them are merged in the frontend repository (not part of this repository, and
  whether they are live depends on the build that was deployed): the `access` / `refresh` tokens returned by
  `PATCH /users/account/<id>/update_my_password/` are stored and "Password changed" is shown (`ChangePassword.test.jsx`);
  the member tables (`MembersTable`, the project, workspace and dataset member lists) hide the e-mail and role columns when
  the records carry none (`MembersTable.test.jsx`), which is what people who do not run the project get (id, user name,
  first and last name); task values in the Conversation config generators are escaped (`xmlEscape`), `JsonTable` is
  replaced by `SafeJsonTable`, `image_url` is opened through `openSafeUrl`, and `new Function` / `eval` / `innerHTML`
  are ESLint errors (`securitySinks.test.js`).
- Users created through the Django admin or an import have `is_approved=False` (migration 0034) and cannot log in
  until an owner approves them (or you tick the box); superusers are exempt.

## What still leaves the server (owner decision: middle path)

Decision: keep the transliteration suggestion lookups to AI4Bharat, switch off the calls that send usage logs or
typed text to AI4Bharat's own backend. This is done in the frontend (`privacyGuard.js`, PR `privacy/no-ai4bharat-logging`
in the frontend repository); the details are in that repository's `FORK_NOTES.md`.

| Call | Status | What it sends |
|---|---|---|
| `POST https://backend.shoonya.ai4bharat.org/logs/transliteration_selection/` (made by the bundled `@ai4bharat/indic-transliterate` library) | **blocked in the frontend**, and no longer allowed by the CSP | would have sent the whole text of the input box, the language and the selection steps |
| Glossary writes `.../glossary-explorer/.../glossary/create` and `.../suggest` on `glossary-api.ai4bharat.org` | **blocked in the frontend** | text typed by the annotator |
| `GET https://xlit-api.ai4bharat.org/tl/<lang>/<word>` and `/languages` (library default API) | **kept** | the Latin text of the word being typed, and the language. Components that set `customApiURL` to our own API get no suggestions, because the backend has no such route; repoint `customApiURL` to `https://xlit-api.ai4bharat.org/tl/` to use AI4Bharat's service |
| Glossary reads on `glossary-api.ai4bharat.org`: domain list, votes, `sentence/phrases/search` | kept | the domain request nothing; votes the item hash and +1/-1; the sentence search the task's **source text** and target language when the glossary panel is opened on a translation task (dataset text, not text typed by the annotator; the requests no longer carry our access token) |
| Google Fonts (`fonts.googleapis.com`, `fonts.gstatic.com`) | kept | the visitor's IP address and browser, no annotation data |
| Task media on `*.e2enetworks.net` and `sosnm1.shakticloud.ai` | kept | nothing from our data; the browser downloads the project's audio |

The frontend with these changes is deployed and the Report-Only policy no longer lists
`https://backend.shoonya.ai4bharat.org` in `connect-src` (`https://xlit-api.ai4bharat.org` and
`https://glossary-api.ai4bharat.org` stay until the owner decides about the remaining calls). The built bundle still
contains the URL of that backend once, inside the vendored `@ai4bharat/indic-transliterate` library; the frontend's
`privacyGuard.js` answers any request to it locally, so the browser never sends it, and the policy would block it too.

## Patching routine

- **Server OS**: `unattended-upgrades` installs security updates nightly with no automatic reboot. Once a month run
  `sudo apt-get update && sudo apt-get upgrade`, then `[ -f /var/run/reboot-required ] && sudo reboot` (all containers
  come back by themselves; check with `compose.sh ps`).
- **Docker images**: Docker and the base images are not covered by unattended-upgrades. Monthly, pull the newer
  base images and rebuild: `compose.sh pull db redis caddy && compose.sh build --pull web && compose.sh up -d`. The
  application image is Python 3.7 (end of life), Django 3.2 (security support ends April 2024 for 3.2.x
  releases published by Django itself; 3.2.25 was the last) and Postgres 11 (end of life), pinned by upstream
  Shoonya; plan an upgrade of Python, Django and Postgres together. Until then, `backend/deploy/requirements-security.txt`
  holds the patched Django, requests and Pillow that `label-studio` pins down.
- **Python packages**: bump what you can in `requirements-security.txt` (label-studio pins the rest), rebuild, run the
  tests, deploy.
- **Backups**: take one before every upgrade (`sudo deploy/linode/backup.sh`).

## Monitoring and failures

- If the nightly backup fails, `shoonya-backup-failed.service` writes `/var/backups/shoonya/BACKUP_FAILED` and a
  journal line (`journalctl -t shoonya-backup -p err`); the next good backup removes the marker. Install the extra unit
  with the other two: `sudo install -m 644 deploy/linode/shoonya-backup-failed.service /etc/systemd/system/`.
- Docker does not restart a container that is merely `unhealthy`; `restart: unless-stopped` only covers crashes
  and reboots. Check `compose.sh ps` after deploys.
- Follow-up for the owner: an external uptime check on `https://<app-host>/` and `https://<api-host>/users/languages/fetch/`
  (any free monitor) with an email alert, and a monthly run of `restore-test.sh`.

## Troubleshooting

- Certificate not issued: `compose.sh logs caddy`. Check that both names resolve to the server IP
  (`dig +short <host>`), that ports 80/443 are open in the cloud firewall and `ufw`, and mind Let's Encrypt rate limits.
  `caddy_data` persists certificates across restarts; do not delete that volume.
- `web` unhealthy: `compose.sh logs web`; the usual cause is a missing or wrong value in `.env.prod`.
- Compose says a variable is missing: you ran `docker compose` directly; use `deploy/linode/compose.sh`.
- Disk usage: `docker system df` (read-only) and `du -sh /var/backups/shoonya`.

## Turning on email (SMTP)

`/opt/shoonya/smtp.env` is already filled in except for the password: Gmail host `smtp.gmail.com`, port 587, STARTTLS
on, SSL off, the username and from-address set to the sending account, and `SMTP_PASSWORD=` empty. Until a password is
added the stack runs normally; trying to send a mail is refused by the SMTP server and the error is logged (the
password-reset request still answers its usual message, and nothing crashes). Add the password from your own
terminal, with a Gmail **App Password** (Google account, Security, 2-Step Verification, App passwords), not the
account password:

```
ssh -t -i <ssh-key> <deploy-user>@<server-ip> 'nano /opt/shoonya/smtp.env'      # set SMTP_PASSWORD=<app password>, save
ssh -i <ssh-key> <deploy-user>@<server-ip> '/opt/shoonya/backend/deploy/linode/compose.sh up -d'
```

The second command recreates only the Django and Celery containers (they re-read the file). Keep the file at mode 600
(`ls -l /opt/shoonya/smtp.env`). Variable names read by `settings.py`: `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`,
`EMAIL_USE_SSL`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `DEFAULT_FROM_EMAIL`. Gmail rejects a From address other than the
sending account.

## Owner follow-ups

- Add the Gmail app password to `/opt/shoonya/smtp.env` (see "Turning on email"); until then mail is refused and logged, not delivered.
- Decide on the third-party calls above (transliteration logs, xlit API, glossary API).
- Set `REACT_APP_JOIN_EMAIL` at the next frontend build.
- Enforce the rest of the Content-Security-Policy (`media-src`, `connect-src`; `script-src 'self'` is already enforced) after a trial period (see Architecture).
- Move to a real domain, add an external uptime monitor and a monthly restore test (off-box encrypted backups are set up: see "Off-box backups").
- Restrict SSH (port 22) to your own addresses in the Linode cloud firewall; the server cannot do that for you.
- Plan the Python / Django / Postgres upgrade, and add token refresh to the frontend so access tokens can be short.
- The deploy user has passwordless sudo and Docker access, which is root-equivalent, so the backup script that root runs
  from `/opt/shoonya/backend/deploy/linode/` adds no exposure beyond that. Keep the SSH key private.
