<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/hero-dark.svg">
    <img src="docs/assets/readme/hero-light.svg" width="100%" alt="Shoonya TP Core, the annotation backend. A survey sheet of land plots that fill in as languages are annotated, with the names Kokborok, Chakma and Bishnupriya written in their own scripts.">
  </picture>
</p>

<p align="center">
  <img alt="Django 3.2" src="https://img.shields.io/badge/Django-3.2-0F4C3A?logo=django&logoColor=white">
  <img alt="Django REST framework 3.13" src="https://img.shields.io/badge/DRF-3.13-0F4C3A">
  <img alt="Python 3.7" src="https://img.shields.io/badge/Python-3.7-0F4C3A?logo=python&logoColor=white">
  <img alt="PostgreSQL 11" src="https://img.shields.io/badge/PostgreSQL-11-0F4C3A?logo=postgresql&logoColor=white">
  <img alt="Redis 7" src="https://img.shields.io/badge/Redis-7-0F4C3A?logo=redis&logoColor=white">
  <img alt="Celery 5.2" src="https://img.shields.io/badge/Celery-5.2-0F4C3A?logo=celery&logoColor=white">
  <img alt="Docker Compose" src="https://img.shields.io/badge/Docker-Compose-0F4C3A?logo=docker&logoColor=white">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-E6A532"></a>
</p>

# Shoonya TP Core

**The backend of Shoonya TP: a self-hosted annotation and dataset platform for building datasets of Kokborok and the other languages of Tripura, and of the Bengali dialects spoken there.**

Shoonya TP Core is a fork of [AI4Bharat/Shoonya-Backend](https://github.com/AI4Bharat/Shoonya-Backend), the open annotation platform from AI4Bharat. It keeps upstream's organisation, workspace, project and task model and its review pipeline, and adds the languages of Tripura, new task types (question-answer, summarization and text-audit editing), a hardened permission and security layer, and a one-server deployment kit with encrypted off-box backups. The web interface lives in a separate repository, [shoonya-tp-studio](https://github.com/sourav-dhar/shoonya-tp-studio).

> [!NOTE]
> Everything marked **Planned** below is a design intention and is **not** in the code today. Everything else describes what is in this repository.

**Jump to:** [Getting started locally](#getting-started-locally) · [Architecture](#architecture) · [Security model](#security-model) · [Deployment](#deployment) · [Roadmap](#roadmap-planned)

## Contents

1. [What it is](#what-it-is)
2. [Languages](#languages)
3. [Architecture](#architecture)
4. [Request lifecycle](#request-lifecycle)
5. [Security model](#security-model)
6. [Data model](#data-model)
7. [Task types and datasets](#task-types-and-datasets)
8. [API overview](#api-overview)
9. [Getting started locally](#getting-started-locally)
10. [Deployment](#deployment)
11. [Testing](#testing)
12. [Roadmap (Planned)](#roadmap-planned)
13. [Repository map](#repository-map)
14. [Contributing](#contributing)
15. [Credits and licence](#credits-and-licence)

## What it is

A dataset for a low-resource language is built from many small human decisions: is this translation right, is this answer correct, did the annotator transcribe what was said. Shoonya TP Core is the service that hands those decisions out, records them, checks them and turns them back into a dataset.

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/readme/data-lifecycle-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/readme/data-lifecycle-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/data-lifecycle-dark.svg">
  <img src="docs/assets/readme/data-lifecycle-light.svg" width="100%" alt="Seven stages from dataset import, project creation and task allocation through annotation, optional review and super-check, to export, with a loop from review back to the annotator. Below it, a six-step ladder of roles from annotator to admin, and the superuser outside the ladder.">
</picture>

- **Import** a dataset file (CSV, TSV, JSON, YAML or Excel) into a dataset instance of one dataset type.
- **Create a project** of one of the registered types. The annotation screen (a Label Studio label config) is derived by the server from the project type; it is never taken from a request.
- **Allocate tasks.** Annotators, reviewers and super checkers pull their next task; a per-project, per-stage database lock stops two people being handed the same one.
- **Annotate, review, super-check.** Review and super-check are optional per project (`Annotation Only`, `Review Enabled`, `Supercheck Enabled`).
- **Export** the finished tasks back onto the dataset (in place, or as new records, depending on the project type), then download the dataset or the project data as CSV, TSV or JSON.

The task status follows the stages (simplified: stages a project does not enable are skipped):

```mermaid
stateDiagram-v2
    [*] --> incomplete
    incomplete --> annotated: annotator submits
    annotated --> reviewed: reviewer accepts
    reviewed --> super_checked: super checker accepts
    annotated --> incomplete: reviewer sends back (to_be_revised)
    reviewed --> annotated: super checker rejects
    super_checked --> exported: export
```

**Roles** are numbers on `users.User.role`: `1` Annotator, `2` Reviewer, `3` Super Checker, `4` Workspace Manager, `5` Organization Owner, `6` Admin. A role is never global: an organisation owner or Admin acts inside their own organisation only. The one global power is Django's `is_superuser` flag (the platform operator), which is never derived from a role and cannot be created through the API.

### What this fork adds to upstream

| Area | Addition |
|---|---|
| Languages | Kokborok and thirteen more Tripura languages in the language list (see [Languages](#languages)) |
| Task types | `QuestionAnswerEditing`, `SummarizationEditing`, `TextAuditing` (with an automatic script, digit and junk pre-scan on import) |
| Profile | Project bookmarks (`/projects/user-projects/`, `bookmark`, `unbookmark`) |
| Security | Default-deny permissions, organisation-scoped querysets, per-account tokens, rate limits and more (see [Security model](#security-model)) |
| Operations | Single-server deployment kit, encrypted off-box backups, a throwaway Docker test stack |

The full list of changes against upstream is in [`FORK_NOTES.md`](FORK_NOTES.md).

## Languages

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/languages-dark.svg">
  <img src="docs/assets/readme/languages-light.svg" width="100%" alt="Survey sheet of language plots. Kokborok is the anchor plot, next to Chakma and Bishnupriya written in their own scripts and eleven more Tripura languages. A second panel shows Bengali and seven dialects of Tripura drawn as solid plots because they are live in the language list.">
</picture>

The language list is `LANG_CHOICES` in [`backend/utils/constants.py`](backend/utils/constants.py). Kokborok is the anchor language; the other Tripura languages were added alongside it. The machine-translation and speech services Shoonya integrates do not support these languages, so annotation is manual by design and the machine-translation language maps were deliberately not extended.

| Language | Native-script name | Status on `master` |
|---|---|---|
| Kokborok | ককবরক | In the language list |
| Chakma | 𑄌𑄋𑄴𑄟𑄳𑄦 | In the language list |
| Mog (Marma), Mizo, Garo | | In the language list |
| Bishnupriya | বিষ্ণুপ্রিয়া | In the language list (stored as `Bishnupriya`: language fields are capped at 15 characters) |
| Halam, Reang, Jamatia, Noatia, Darlong, Kuki, Orang, Uchai | | In the language list |
| Bengali, Manipuri, Hindi, Santali, English and the other languages upstream ships | | In the language list |
| **Bengali dialects of Tripura**: Khas Bangla (Agartala), Sylheti, Noakhali, Chittagonian, Cumilla, Mymensingh, Dhakaiya | | **Live**: in the language list (migrations `dataset/0054`, `projects/0061`, `users/0037`) |

## Architecture

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/readme/architecture-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/readme/architecture-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/architecture-dark.svg">
  <img src="docs/assets/readme/architecture-light.svg" width="100%" alt="Architecture: the browser talks to Caddy, which serves the static frontend build and proxies the API host to gunicorn running Django and DRF. Django uses PostgreSQL and Redis. Redis feeds two Celery workers and a scheduler. Optional SMTP and an encrypted off-box backup hang off the side. Ochre dots travel along the flow lines.">
</picture>

Everything below exists in [`docker-compose-linode.yml`](docker-compose-linode.yml) and [`deploy/linode/Caddyfile`](deploy/linode/Caddyfile):

| Service | What it does |
|---|---|
| `caddy` | The only published service (ports 80 and 443). Automatic TLS, compression, security headers, and a set of edge guards in front of the API. Serves the built frontend and Django's static files. |
| `web` | `gunicorn` with the `gthread` worker class (3 workers, 4 threads), running Django 3.2 and Django REST framework. |
| `db` | PostgreSQL 11 on a named volume. |
| `redis` | Redis 7: Celery broker and the shared counters behind the rate limits. |
| `celery` | Worker for the `default` queue. |
| `celery-low` | Worker for the low-priority `functions` queue. |
| `celery-beat` | Scheduler (`django_celery_beat`, schedule stored in Postgres). |
| `migrate` | One-shot service: `migrate` and `collectstatic` on every `up`. |

Label Studio is not a server here. The annotation screens run in the browser (they ship with the frontend), and this API serves each project's label config.

Email is optional: with no SMTP server configured, outgoing mail (password resets, invites) is written to the `web` log instead.

## Request lifecycle

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/readme/request-lifecycle-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/readme/request-lifecycle-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/request-lifecycle-dark.svg">
  <img src="docs/assets/readme/request-lifecycle-light.svg" width="100%" alt="The eight checks every API request passes in order: edge, authentication, permission, throttle, scope, role and object checks, serializer and response, each with the status code returned if it fails: 401, 403, 429, 404 and 400.">
</picture>

The order is the order DRF runs things in. In [`ScopedViewSetMixin.initial()`](backend/shoonya_backend/scope.py) authentication, permissions and throttles run first, then the scope check, so an unauthenticated caller learns nothing about which ids exist.

| Step | Where | Behaviour |
|---|---|---|
| Authenticate | [`users/authentication.py`](backend/users/authentication.py) | `Authorization: JWT <access token>`. A token carries a keyed fingerprint of the password it was issued for, so a password change or reset ends every earlier token. |
| Permission | [`shoonya_backend/access.py`](backend/shoonya_backend/access.py) | `IsAuthenticated` by default. A view opts specific actions out (login, password reset, accepting an invite); a new route is private unless it says otherwise. |
| Throttle | [`shoonya_backend/throttling.py`](backend/shoonya_backend/throttling.py) | Counted in Redis so all workers share the budget. Login, reset and sign-up are limited per client address; every other route per logged-in account. Over the limit: `429` with `Retry-After`. |
| Scope | [`shoonya_backend/scope.py`](backend/shoonya_backend/scope.py) | The id in the URL must be plain ASCII digits and must be inside `scoped_objects()` for this caller, otherwise `404` (not `403`, so other organisations' ids are never confirmed). |
| Role and object checks | `scope.require_*`, per-view decorators | Which role may do this action to this object. Nobody can assign a role above their own. |
| Serializer | `*/serializers.py` | Identity and relationship fields are read-only on update; on create, the people, datasets and items named must belong to the object's own organisation. |
| Response | [`shoonya_backend/pagination.py`](backend/shoonya_backend/pagination.py), [`utils/csv_safe.py`](backend/utils/csv_safe.py) | JSON only in production, pages of at most 200 rows, spreadsheet-formula-safe CSV and TSV cells. |

## Security model

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/readme/security-layers-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/readme/security-layers-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/security-layers-dark.svg">
  <img src="docs/assets/readme/security-layers-light.svg" width="100%" alt="Eight horizontal layers lighting up in order from the edge to recovery: edge, network, identity, throttling, authorisation, input handling, output handling and backups, each listing its controls.">
</picture>

The platform is multi-tenant (every project, dataset and workspace belongs to one organisation) and the design assumes that any single layer can be wrong. The controls that exist today:

| Layer | Controls | In the code |
|---|---|---|
| Edge | TLS with HSTS, security headers, a restrictive Content-Security-Policy (the full script policy is being rolled out in report-only mode first), the admin site and API docs not served on public hosts, a 100 MB request body cap | [`deploy/linode/Caddyfile`](deploy/linode/Caddyfile) |
| Network | Only Caddy publishes ports; Postgres, Redis and gunicorn are internal; the long-running Django containers (`web`, `celery`, `celery-low`, `celery-beat`) run as an unprivileged user with all capabilities dropped and `no-new-privileges`, and every long-running service has a memory limit; the one-shot `migrate` service runs as root to prepare the static-files volume and then exits | [`docker-compose-linode.yml`](docker-compose-linode.yml) |
| Identity | JWT bound to the password fingerprint; reset tokens bound to the account, single use and valid for two hours; login and reset give no hints about which emails exist; accounts must be approved and active | [`users/authentication.py`](backend/users/authentication.py), [`users/models.py`](backend/users/models.py) |
| Throttling | Per-client-address limits on login, reset and sign-up; per-account limits on the global rate, password change, e-mail change and invitations; a 60 s PostgreSQL statement timeout for web requests | [`shoonya_backend/throttling.py`](backend/shoonya_backend/throttling.py), [`settings.py`](backend/shoonya_backend/settings.py) |
| Authorisation | Default-deny `IsAuthenticated`; `ScopedViewSetMixin` on every ViewSet, so an object outside the caller's scope does not exist for them; organisation tenancy; a role ceiling on who can grant what | [`shoonya_backend/access.py`](backend/shoonya_backend/access.py), [`scope.py`](backend/shoonya_backend/scope.py) |
| Input | Ids normalised to `[0-9]+` (no `+5`, full-width digits or floats); read-only identity and relationship fields (no mass assignment); search and filter keys limited to the fields of the data, so a search cannot reach other tables; bounded bulk id lists and ranges; the label config is derived by the server and checked against a policy that refuses script, style and markup tags | [`utils/search.py`](backend/utils/search.py), [`projects/label_config_policy.py`](backend/projects/label_config_policy.py) |
| Output | CSV and TSV formula-injection guard; slim records for fellow project members; JSON-only renderer in production | [`utils/csv_safe.py`](backend/utils/csv_safe.py) |
| Recovery | Nightly dump, local copy kept 14 days, then encrypted with [age](https://age-encryption.org) to a public key and uploaded off the box; the server cannot decrypt what it uploaded; size and checksum are verified after upload; a restore-test script | [`deploy/linode/backup.sh`](deploy/linode/backup.sh), [`backup-offsite.sh`](deploy/linode/backup-offsite.sh), [`restore-test.sh`](deploy/linode/restore-test.sh) |

The platform has been through repeated independent security reviews. Fixes are pinned by regression tests (see [Testing](#testing)), and the test suite fails if a new route appears that the permission sweep cannot classify (`test_wave3_route_sweep`). The findings themselves are not published here. Please report suspected vulnerabilities privately to the repository owner through GitHub rather than in a public issue.

The permission model, rate limits and token lifetimes are written out in full in [`docs/DEPLOY_LINODE.md`](docs/DEPLOY_LINODE.md#who-may-do-what-permission-model).

## Data model

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/data-model-dark.svg">
  <img src="docs/assets/readme/data-model-light.svg" width="100%" alt="Entity diagram. An organisation has users and workspaces; a workspace has projects; a project has tasks and is linked to dataset instances; a dataset instance has dataset items; a task points at one input item and has annotations and predictions; annotations are written by users.">
</picture>

| Entity | Notes |
|---|---|
| `Organization` | The tenant. Created by a user; users, workspaces, projects and dataset instances belong to one. |
| `User` | Email is the login. `role` is `1` to `6`. `is_approved` gates sign-in. Belongs to one organisation. |
| `Workspace` | Groups projects inside an organisation. Has `members`, `managers` and `frozen_users`. |
| `Project` | A registered `project_type`, a `project_stage` (`1` annotation, `2` review, `3` supercheck), and separate member lists for annotators, reviewers and super checkers. The label config is derived, read-only. |
| `DatasetInstance` | A named dataset of one `dataset_type`, with `users` and a `public_to_managers` flag. |
| Dataset items | One table per dataset type: `SentenceText`, `TranslationPair`, `QuestionAnswer`, `Summarization`, `TextAudit`, `OCRDocument`, `BlockText`, `Conversation`, `SpeechConversation`. |
| `Task` | One unit of work in a project, pointing at an input item, with `task_status` and the assigned annotator, reviewer and super checker. |
| `Annotation` | One person's answer to a task. `annotation_type` is `1` annotator, `2` reviewer or `3` super checker; reviews point at the annotation they review. |
| `Prediction` | A machine-generated suggestion stored with a task (the registry can name a prediction field, which some audio project types use). |

Notifications, invites, project bookmarks and scheduled-report records sit alongside these.

## Task types and datasets

Project types are defined in [`backend/projects/project_registry.yaml`](backend/projects/project_registry.yaml), grouped into domains. Each names its input dataset type, its output dataset type, whether results are saved in place or as new records, and a Label Studio screen under [`backend/projects/label_studio_jsx_files/`](backend/projects/label_studio_jsx_files). The API serves the list (`GET /projects/types/`), so the frontend needs no change when one is added.

| Domain | Project types | Dataset type |
|---|---|---|
| Translation | `MonolingualTranslation`, `TranslationEditing`, `ContextualTranslationEditing`, `SemanticTextualSimilarity_Scale5` | `SentenceText`, `TranslationPair` |
| Question answering | `QuestionAnswerEditing` (fork addition) | `QuestionAnswer` |
| Summarization | `SummarizationEditing` (fork addition) | `Summarization` |
| Data auditing | `TextAuditing` (fork addition) | `TextAudit` |
| Audio (speech transcription) | `AudioTranscription`, `AudioSegmentation`, `AudioTranscriptionEditing`, `AcousticNormalisedTranscriptionEditing`, `VerbatimTranscriptionCharacterTagging`, `StandardizedTranscriptionEditing` | `SpeechConversation` |
| OCR | `OCRTranscription`, `OCRTranscriptionEditing`, `OCRSegmentCategorization`, `OCRSegmentCategorizationEditing`, `OCRSegmentCategorisationRelationMappingEditing` | `OCRDocument` |
| Monolingual | `MonolingualCollection` (a collection project, not annotation), `SentenceSplitting`, `ContextualSentenceVerification`, `ContextualSentenceVerificationAndDomainClassification` | `BlockText`, `SentenceText` |
| Conversation | `ConversationTranslation`, `ConversationTranslationEditing`, `ConversationVerification` | `Conversation` |
| Custom schemas | Project owners define their own questions per project (**Planned**, see [Roadmap](#roadmap-planned)) | |

The Tripura work so far uses translation editing, question-answer, summarization, text audit and speech transcription. Everything in the registry other than the three fork additions is inherited from upstream.

**Text auditing** pre-scans every paragraph on import (`dataset/text_audit.py`) and stores a summary such as "Other script: Latin x18" or "Possible garbled encoding". Allowed scripts per language are configured in `EXPECTED_SCRIPTS`. The auditor ticks issues, sets a verdict (Pass, Needs fixing, Reject) and can edit the text.

## API overview

All routes are served from the root of the API host (there is no `/api` prefix):

| Prefix | App | What is there |
|---|---|---|
| `/users/` | `users` | `auth/jwt/create` (login), `auth/reset_password`, `account/` (profile, password and e-mail change), `invite/`, `languages/fetch`, per-user analytics |
| `/organizations/` | `organizations` | Organisation detail, members, quality reports, analytics, the public task counter |
| `/workspaces/` | `workspaces` | Workspaces, members and managers, per-workspace projects and analytics |
| `/projects/` | `projects` | Projects, types, stages, members, task assignment per stage, analytics, exports, bookmarks |
| `/data/` | `dataset` | `instances/` (upload, download, dedupe, members), `dataitems/`, `dataset_fields/<type>/` |
| `/task/`, `/annotation/`, `/prediction/`, `/sentenceoperation/` | `tasks` | Tasks, annotations (annotator, review, super-check), predictions, edit-distance and BLEU helpers |
| `/tasks/` | `tasks` | Celery inspection and control (superuser only) |
| `/notifications/` | `notifications` | List and mark-seen |
| `/functions/` | `functions` | Scheduled and bulk jobs |
| `/logs/` | `loging` | Logging endpoints |

- **Authentication.** `POST /users/auth/jwt/create` with an email and password returns `access` and `refresh` tokens. Send `Authorization: JWT <access>`. The access token lives one day and the refresh token seven (`JWT_ACCESS_DAYS`, `JWT_REFRESH_DAYS`).
- **Pagination.** List routes take `?page=` and `?records=` (default 10, at most 200).
- **Errors.** `401` unauthenticated, `403` not allowed, `404` not found or out of scope, `429` rate limited (with `Retry-After`).
- **Interactive docs.** `/swagger/` and `/redoc/` exist for staff (Django admin session) and are not served on the public hosts of the deployment kit.

```bash
curl -s -X POST https://api.<host>/users/auth/jwt/create \
  -H 'Content-Type: application/json' \
  -d '{"email": "<your-email>", "password": "<your-password>"}'

curl -s https://api.<host>/projects/types/ -H 'Authorization: JWT <access>'
```

## Getting started locally

You need Docker with Compose v2. The local stack is for development only: it runs Django's `runserver` with `DEBUG` on, and its Postgres accepts connections without a password, so never expose it to a network.

**1. Clone and configure.**

```bash
git clone https://github.com/sourav-dhar/shoonya-tp-core.git
cd shoonya-tp-core
cp .env.example backend/.env
```

Edit `backend/.env` and set at least:

```ini
SECRET_KEY='any-long-random-string-for-local-use'
DB_HOST=db
DB_NAME=main
DB_USER=postgres
ENV=dev
LOGGING=false
REDIS_HOST=redis
```

`LOGGING=false` matters: file logging needs a `/logs` volume that only the production compose files provide. The template line `STORAGE_ACCOUNT_CONNECTION_STRING='` has an unbalanced quote; make it `''`.

**2. Start the stack.**

```bash
docker compose -f docker-compose-local.yml up -d --build
```

This starts `web` (the API on `http://localhost:8000`), Postgres, Redis, two Celery workers and the scheduler. If port 8000 or 6379 is taken, set `WEB_PORT` or `REDIS_PORT` first, for example `WEB_PORT=18000 docker compose ...`.

**3. Create the tables.**

```bash
docker compose -f docker-compose-local.yml exec web python manage.py migrate
```

**4. Create the first organisation and an owner.** A user needs an organisation and the Organization Owner role before the dashboard works. Use throwaway values:

```bash
docker compose -f docker-compose-local.yml exec -T web python manage.py shell -c '
from organizations.models import Organization
from users.models import User
u = User.objects.create_superuser(email="dev@example.test", password="dev-only-password", username="dev")
org = Organization.objects.create(title="Local", email_domain_name="", created_by=u)
u.organization, u.role, u.is_approved, u.has_accepted_invite = org, User.ORGANIZATION_OWNER, True, True
u.save()
'
```

**5. Try it.**

```bash
TOKEN=$(curl -s -X POST localhost:8000/users/auth/jwt/create \
  -H 'Content-Type: application/json' \
  -d '{"email": "dev@example.test", "password": "dev-only-password"}' \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["access"])')

curl -s localhost:8000/projects/types/ -H "Authorization: JWT $TOKEN"
```

To use the web interface, run the [frontend](https://github.com/sourav-dhar/shoonya-tp-studio) and point its API base URL at `http://localhost:8000`.

<details>
<summary>Troubleshooting</summary>

- **`celery-beat` exited right after start.** It can start before Postgres accepts connections. Run `docker compose -f docker-compose-local.yml up -d` again.
- **`container name "/redis" is already in use`.** The local compose file gives Redis and the two Celery services fixed container names, so an old stack blocks a new one. Remove it with `docker rm redis` (and `docker rm celery-default celery-low-priority` if they exist), or stop the other stack.
- **Changed a model.** Run `docker compose -f docker-compose-local.yml exec web python manage.py makemigrations` and commit the migration.
- **Start clean.** `docker compose -f docker-compose-local.yml down`, then delete the `postgres_data/` directory (it is git-ignored).
- **Without Docker.** Python 3.7, the packages in [`backend/deploy/requirements.txt`](backend/deploy/requirements.txt), a PostgreSQL 11 and a Redis you run yourself, and the same `backend/.env` with `DB_HOST` and `REDIS_HOST` pointing at them. Run the Celery workers with `celery -A shoonya_backend.celery worker -Q default` and `... -Q functions`, and the scheduler with `celery -A shoonya_backend.celery beat`.

</details>

### Loading data

[`scripts/hf_to_shoonya.py`](scripts/hf_to_shoonya.py) converts a file from a Hugging Face dataset (or a local file) to Shoonya's import format for `TranslationPair`, `SentenceText`, `QuestionAnswer` and `Summarization`, and can upload it with a token taken from `$SHOONYA_TOKEN`. [`scripts/create_language_projects.py`](scripts/create_language_projects.py) creates one project per language from a mixed-language dataset. Check a dataset's licence before importing it.

## Deployment

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/deployment-dark.svg">
  <img src="docs/assets/readme/deployment-light.svg" width="100%" alt="Single-server topology: users reach a cloud firewall and then ufw on one small virtual machine. Inside it a compose network runs Caddy, web, Postgres, Redis, two Celery workers, the scheduler and a one-shot migrate service. A systemd timer dumps the database nightly, encrypts it and uploads it to a private bucket off the box; the age private key is held offline by the owner.">
</picture>

The reference deployment is a small VM (Ubuntu LTS) running the compose stack in [`docker-compose-linode.yml`](docker-compose-linode.yml), written for Linode but with nothing provider-specific in it. The complete runbook, with the hardening order, secrets, updates, domain changes, backups and restores, is [`docs/DEPLOY_LINODE.md`](docs/DEPLOY_LINODE.md). Addresses in it are placeholders (`<server-ip>`, `<bucket>`); keep the real ones private.

| File | Purpose |
|---|---|
| [`docker-compose-linode.yml`](docker-compose-linode.yml) | The production stack: Caddy, web, Celery x3, Postgres, Redis, migrate. |
| [`deploy/linode/compose.sh`](deploy/linode/compose.sh) | Runs compose with the right project directory and env file. |
| [`deploy/linode/Caddyfile`](deploy/linode/Caddyfile) | TLS, security headers, edge guards, the two virtual hosts (app and API). |
| [`.env.prod.example`](.env.prod.example) | Template for the server's secrets file. The real file is never committed. |
| [`deploy/linode/backup.sh`](deploy/linode/backup.sh), `backup-offsite.sh` | Nightly dump, then age encryption and upload; verifies size and checksum. |
| [`deploy/linode/restore-test.sh`](deploy/linode/restore-test.sh) | Restores the newest dump into a scratch database and reports. |
| [`deploy/linode/restore.sh`](deploy/linode/restore.sh) | Replaces the live database with a dump: loads it into a new database, then swaps the names. |
| `deploy/linode/shoonya-backup*.{service,timer}` | systemd units for the nightly run, failure mail and a freshness check. |
| [`deploy/linode/sshd-hardening.conf`](deploy/linode/sshd-hardening.conf) | Key-only SSH, no root login. |
| [`deploy/linode/create_admin.py`](deploy/linode/create_admin.py) | Creates the first organisation and owner from a credentials file on the server. |

Posture in one paragraph: a cloud firewall and `ufw` allow only SSH, HTTP and HTTPS; only Caddy publishes ports; SSH is key-only; the Django admin is reached through an SSH tunnel; secrets live in mode-600 files on the server and in no image or repository; the database is dumped nightly, encrypted to a public key whose private half is never on the server, and copied to a private bucket.

## Testing

The suites need a database and a Redis and they create users and wipe rate-limit counters, so they run **only** on a throwaway stack, [`docker-compose-test.yml`](docker-compose-test.yml): its own Postgres in tmpfs and Redis, no published ports, dummy credentials, and the same security settings as production.

```bash
docker compose -f docker-compose-test.yml run --rm web python manage.py test shoonya_backend --noinput
docker compose -f docker-compose-test.yml down
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/tests-map-dark.svg">
  <img src="docs/assets/readme/tests-map-light.svg" width="100%" alt="Nine groups of test modules and what each protects: anonymous access, foreign ids in URLs and in request bodies, roles and tenancy, accounts and tokens, rate limits, finished work, content safety, and legitimate flows that must keep working.">
</picture>

> [!WARNING]
> Never point the tests at a real database or at `docker-compose-linode.yml`.

The full run takes a few minutes. The suites live in [`backend/shoonya_backend/tests/`](backend/shoonya_backend/tests) and cover:

- **Route sweeps.** Every URL is called anonymously and as each role, with ids of another organisation written in many forms; every answer must be a refusal with none of that organisation's data in it. The test suite fails when a new route appears that the sweep cannot classify (`test_wave3_route_sweep`).
- **Tenancy and privileges.** Cross-organisation access, role escalation, workspace-manager scope, members seeing only what they should.
- **Mass assignment and body sweeps.** Every writable relationship or identity field, and foreign ids placed in request bodies and query strings.
- **Authentication.** Login and reset throttling (including behind the proxy's `X-Forwarded-For`), password reset tokens, tokens that die with the password, e-mail change.
- **Label config policy**, search lookups, bulk-delete limits, exports and the CSV formula guard.

At the time of writing the whole suite passes on `master`; there are no known failing tests to list. `.github/workflows/tests.yml` and `linters.yml` are inherited from upstream and have not run on this fork (`tests.yml` installs a requirements file that no longer exists), so the Docker stack above is the only check. Format with [`black`](https://black.readthedocs.io) before opening a pull request (`black ./backend/`).

## Roadmap (Planned)

> [!IMPORTANT]
> **Planned. None of this is in the code yet.** These are the directions under consideration, roughly in the order they would be built. The research behind the AI items is kept outside this repository.

| Planned feature | What it would be |
|---|---|
| **Hugging Face Hub import and export** | Pick a dataset on the Hub, map its columns to a dataset type's fields and import it as tasks through a Celery job. In the other direction, publish approved annotations to the Hub with a generated dataset card: private by default, triggered by the owner, with the Hub token kept on the server as a secret. Today [`scripts/hf_to_shoonya.py`](scripts/hf_to_shoonya.py) does the import conversion offline. |
| **Configurable annotation schemas** | Project owners define their own questions for a project: single choice, multiple choice, rating, free text, span labels and, where the screen supports it, ranking, with custom options and codes. The server renders them into a Label Studio config from validated JSON; users would never send raw XML, because the platform ignores client-supplied label configs for security. Different data kinds get different forms (for example keep or drop with reasons for web-text quality filtering; correct or not, how correct, and an edit for translation). Today project types are fixed templates in [`project_registry.yaml`](backend/projects/project_registry.yaml). |
| **`/voice` dictation** | Dictate a draft into a task with a pending-draft step, so that a human accepts or corrects it before it is saved. Framed first as recording audio attached to the task (data collection) rather than as recognition for languages without models. |
| **Dialect-aware pair collection** | Collect and tag parallel pairs between standard Bengali and the Tripura dialects, once the dialect languages land. |
| **Translation-memory and glossary suggestions** | Fuzzy-match earlier translations and a project glossary, with retrieval-augmented drafting, as the model-free first step before any neural model. |
| **Language, script and duplicate flags** | Extend the text-audit pre-scan with language identification and near-duplicate detection. |
| **TTS read-back** | Listen to a sentence while reviewing. |
| **Model-in-the-loop pre-annotation** | Machine drafts stored as predictions for annotators to correct, for the languages where a usable model exists. |
| **Read-only admin MCP server** | A Model Context Protocol server for reporting and administration, read-only first, treating all task text as untrusted input. |
| **Offline-friendly mobile PWA** | Annotate on a phone with a queue that flushes when the app is open. |
| **Platform upgrade** | Move off Python 3.7, Django 3.2 and PostgreSQL 11, which are past upstream support, in staged steps with the test stack as the safety net. |

## Repository map

```text
.
├── backend/                     Django project (runs in the Docker image)
│   ├── shoonya_backend/         settings, urls, celery, scope.py, access.py, throttling.py, tests/
│   ├── users/                   User model, roles, JWT auth, invites, password reset
│   ├── organizations/           tenants, invites, organisation analytics
│   ├── workspaces/              workspaces, members, managers
│   ├── projects/                projects, project_registry.yaml, label_studio_jsx_files/, exports
│   ├── dataset/                 dataset instances and item models, import and download, text_audit.py
│   ├── tasks/                   tasks, annotations, predictions
│   ├── functions/               scheduled and bulk jobs
│   ├── notifications/           in-app notifications
│   ├── loging/                  logging endpoints
│   ├── filters/, utils/         query filters, search whitelist, CSV guard, helpers
│   └── deploy/                  requirements files
├── deploy/linode/               Caddyfile, compose.sh, backup and restore scripts, systemd units
├── docs/
│   ├── DEPLOY_LINODE.md         the single-server runbook
│   └── assets/readme/           the artwork in this file, with SOURCES.md
├── scripts/                     hf_to_shoonya.py, create_language_projects.py, readme-assets/
├── docker-compose-local.yml     development stack
├── docker-compose-test.yml      throwaway test stack
├── docker-compose-linode.yml    production stack for one server
├── docker-compose-dev.yml, docker-compose-prod.yml
│                                upstream's nginx and certbot stacks (kept, unused by the Linode deployment)
├── nginx/, certbot/, cron/, elasticsearch/, logstash_*.conf   inherited from upstream
├── FORK_NOTES.md                what differs from upstream
└── LICENSE                      MIT
```

## Contributing

Issues and pull requests are welcome. For a change:

1. Branch from `master`, make the change, and add or update tests in `backend/shoonya_backend/tests/`. A new route must use `ScopedViewSetMixin` and implement `scoped_objects()`; the route sweep in the test suite fails otherwise.
2. Run the [test stack](#testing) and `black ./backend/`.
3. Open the pull request against this repository's `master`. If you use the GitHub CLI, pass `--repo sourav-dhar/shoonya-tp-core`: a bare `gh pr create` in a fork can resolve to the upstream AI4Bharat repository.

Changes that are useful to every Shoonya user and are not specific to the languages of Tripura are better offered upstream as well.

## Credits and licence

- **[AI4Bharat](https://ai4bharat.iitm.ac.in/)** created Shoonya and the original backend this repository forks, [AI4Bharat/Shoonya-Backend](https://github.com/AI4Bharat/Shoonya-Backend). The organisation, workspace, project, task and review model, the project registry and the Label Studio screens are theirs.
- Built on [Django](https://www.djangoproject.com/), [Django REST framework](https://www.django-rest-framework.org/), [Celery](https://docs.celeryq.dev/), [PostgreSQL](https://www.postgresql.org/) and [Redis](https://redis.io/); annotation screens use the [Label Studio](https://labelstud.io/) label config format.
- Deployment tooling: [Caddy](https://caddyserver.com/), [Docker](https://www.docker.com/), [age](https://age-encryption.org) and [rclone](https://rclone.org/).
- The native-script names in the artwork are outlined from Anek Bangla and Noto Sans Chakma (SIL Open Font License 1.1). How each image was made is in [`docs/assets/readme/SOURCES.md`](docs/assets/readme/SOURCES.md).

Released under the **MIT License**: see [`LICENSE`](LICENSE). The original copyright notice (Copyright (c) 2023 AI4Bhārat) is retained, as the licence requires.
