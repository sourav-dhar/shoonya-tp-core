# Shoonya TP Core (fork notes)

Shoonya TP Core is a fork of [AI4Bharat/Shoonya-Backend](https://github.com/AI4Bharat/Shoonya-Backend) (MIT licence, original copyright retained), customised for building
datasets for the languages of Tripura (Kokborok, Bengali and others). Keep `upstream` as the AI4Bharat repo
and merge from it periodically.

## Changes vs upstream
- **Kokborok** added to `LANG_CHOICES` (`backend/utils/constants.py`) with migrations
  `dataset/0049`, `projects/0055`, `users/0035`. Machine-translation language maps are intentionally *not*
  extended: no MT/ASR service supports Kokborok, so annotation is manual.
- **Tripura languages** added to `LANG_CHOICES` (migrations `dataset/0050`, `projects/0057`, `users/0036`): Chakma, Mog,
  Mizo, Garo, Bishnupriya (Bishnupriya Manipuri, shortened because `language` fields are capped at 15 chars), Halam,
  Reang, Jamatia, Noatia, Darlong, Kuki, Orang, Uchai. Bengali, Manipuri, Hindi, Santali and English already existed.
- **Bengali dialects** added to `LANG_CHOICES` (migrations `dataset/0054`, `projects/0061`, `users/0037`) for written-Bengali to dialect
  datasets: Khas Bangla (the Agartala variety), Sylheti, Noakhali, Chittagonian, Cumilla (stored exactly as
  written here, all within the 15-character cap). `EXPECTED_SCRIPTS` accepts only Bengali script for each.
  Mymensingh and Dhakaiya were offered too and are not any more (owner decision): they are left out of
  `OFFERED_LANG_CHOICES` and of new imports, and stay in `LANG_CHOICES` so that what already holds one can still be read,
  edited and exported. No MT/ASR service
  supports them, so annotation is manual. `scripts/create_language_projects.py --dialects` creates one project per dialect: on
  rows tagged with the dialect (TextAuditing, QuestionAnswerEditing, ...) it filters on `language=<dialect>`; for written-Bengali to
  dialect translation (`TranslationEditing`, `ContextualTranslationEditing`, `MonolingualTranslation`) it sets `src_language=Bengali`
  and `tgt_language=<dialect>` and selects `input_language=Bengali&output_language=<dialect>` pairs (or the `language=Bengali`
  sentences, with `variable_parameters.output_language=<dialect>`, for `MonolingualTranslation`).
- **Question-answer and summarization editing** (new task types; migrations `dataset/0051`, `projects/0058`):
  - `QuestionAnswerEditing`: annotators review/edit a question-answer pair (dataset type `QuestionAnswer`: `language`,
    `question`, `answer`, optional `context`; outputs `corrected_question`, `corrected_answer`, `quality_status`).
  - `SummarizationEditing`: annotators edit a draft summary of a passage (dataset type `Summarization`: `language`,
    `text`, `summary`; outputs `corrected_summary`, `quality_status`).
  - Both save in place, are language-agnostic (the `language` column) and are defined in `projects/project_registry.yaml`
    with Label Studio screens under `projects/label_studio_jsx_files/{qa,summarization}/`. Project types are served by the
    API, so the frontend needs no change. Tested end to end: import, project creation, assign, annotate, export, CSV download.
- **Text auditing** (`TextAuditing` project type, dataset type `TextAudit`; migrations `dataset/0052-0053`, `projects/0059`):
  auditors review a paragraph in any language. On import, `dataset/text_audit.py` pre-scans every paragraph and stores a summary
  in `auto_flags` ("Other script: Latin x18", "Digits: 6", "Junk: replacement character x2", "Possible garbled encoding").
  Allowed scripts per language are configured in `EXPECTED_SCRIPTS` (Kokborok allows Bengali + Latin; tighten once you pick one).
  The auditor ticks issues (mixed languages, wrong script, digits, junk, truncated, ...), sets a verdict (Pass / Needs fixing /
  Reject) and can edit the text. `issues` exports as a comma-separated list.
- **Project bookmarks**: the frontend calls `/projects/user-projects/`, `/projects/<id>/bookmark/` and
  `/projects/<id>/unbookmark/`, which upstream `master` doesn't implement (profile page failed with 404).
  Implemented in `projects/bookmark_views.py` with a `ProjectBookmark` model (migration `projects/0056`),
  restricted to projects in the caller's organization.
- `urllib3` pinned to `1.26.20` in `backend/deploy/requirements.txt`: upstream pinned `2.5.0`, which needs
  Python >= 3.9 while the Dockerfile uses `python:3.7`, so the image failed to build.
- `docker-compose-local.yml`: host ports are overridable with `WEB_PORT` / `REDIS_PORT` (defaults 8000 / 6379).

## Local setup
1. `cp .env.example backend/.env`, then set `SECRET_KEY`, `DB_HOST=db`, `DB_NAME=main`, `DB_USER=postgres`,
   `ENV=dev`, `LOGGING=false` (file logging needs a `/logs` volume that only the prod compose provides).
2. `docker compose -f docker-compose-local.yml up -d --build`
3. `docker compose exec web python manage.py migrate`, then create a superuser.
4. A user needs an **organization** (and Organization Owner role) before the dashboard and profile work.

## Custom questions demo (local stack only)
`CustomAnnotation` projects ask questions the owner defines (a JSON schema, design spec in the data-pipeline notes). The type is hidden
from the old project-creation page (`GET /projects/types/?include_hidden=1` shows it). To try one on a local stack, with a
workspace and an organisation owner in place:
`docker compose exec web python manage.py pipeline_demo --preset web_text_keep_drop` (other presets:
`python manage.py pipeline_render_preset --list`; `--workspace`, `--annotator`, `--name` are optional). It makes a dataset of 20
made-up records, the project and its tasks, and prints the project page to open (`#/projects/<id>`, then "Start labelling").
It refuses to run when `PROD_SECURITY` is set.

### Getting the answers out
Both are for the organisation's owner and Admin, as for every project type.
- `/projects/<id>/download/?export_type=JSONL` (default; `JSON` means the same) or `CSV`: one normalised row per finished
  task, with the question codes and user ids, never e-mail addresses. Finished means the status of the project's stage
  (`annotated`, `reviewed`, `super_checked`) or `exported`; `task_status=` narrows that. Response headers
  `X-Export-Rows`, `-Without-Final-Answer`, `-Withdrawn`, `-Without-Record` (counted just before) say what is written
  and left out; with no row at all the answer is 404 with the same counts. Rows are sent as they are read, so there is
  no size limit; a download that fails on the way ends as a broken transfer, not as a complete file. CSV is UTF-8 with a byte order mark; a cell that starts like a
  formula gets a leading apostrophe, so span offsets are to be read from JSONL.
- "Export" (`/projects/<id>/project_export/`) writes `answers_json["p<id>"]` of each dataset record and marks the tasks
  `exported`. Running it again changes only what changed; it never removes an entry, so a task sent back after an export
  keeps its old entry until it is finished and exported again.
- With two or more annotators per task at the annotation stage the server keeps no final answer: such tasks are
  counted, not exported.

## Importing Hugging Face datasets
`scripts/hf_to_shoonya.py` downloads a file from a Hugging Face dataset (or reads a local file), maps its columns to
Shoonya's `TranslationPair` / `SentenceText` fields, writes an import CSV, and can upload it (`--upload`, token from
`$SHOONYA_TOKEN`). See the examples at the top of the script. Always check the dataset's licence first.

## hub-io (Hugging Face connection, first piece)
`hubio/` is a separate image for all Hugging Face traffic (no database access, egress guard); `hub-contract.json` holds
the messages between it and Django. The services `hubio`, `hubredis` (its own Redis) and `celery-hub` are in
`docker-compose-linode.yml`, off unless the `hub` profile is chosen (`docs/DEPLOY_LINODE.md`, "hub-io"). `hubio` is
treated as possibly taken over: it shares a network with `hubredis` only, and `celery-hub` runs `hub/worker.py`, a
minimal Celery app for the contract's messages. The Django app `backend/hub` has only `manage.py hub_ping` so far. The
Django image is built from `./backend`, so `backend/hub/hub-contract.json` is a copy of the root file (a test keeps them
identical). See `hubio/README.md`. Exports: a built export is pushed to a **private** dataset repository by hub-io with a
write token only that container has (`hub/export_push.py`, `hubio/export.py`, `manage.py hub_push`), and a pushed
version can be made gated or public by the organisation's owner (`POST /hub/exports/<id>/publish/`;
`hub/export_publish.py`, `hubio/publish.py`); contract version 7 (Django and hub-io are deployed together), migration
`hub.0005_export_publish`.

## Known issues
### "Mail all projects" (`POST /functions/download_all_projects`) does not work, and must not be fixed alone
- **Crash:** the worker task `schedule_mail_to_download_all_projects` (`functions/tasks.py`) calls `get_proj_objs`
  without its `language` argument and fails with `TypeError`. The request still answers that an email will follow, and
  the task's lock stays until it times out.
- **Reactivation risk:** adding that one argument turns on a bulk export of every project of a workspace or dataset, of
  all project types, uploaded to Azure storage and mailed as a link. Nobody has reviewed who may get which projects, or
  what the files hold (the generic download includes annotators' e-mail addresses). Review both first. A test
  (`test_the_task_stays_dormant`) fails when the task starts to run.
- **Error text mailed as a link:** `upload_all_projects_to_blob_and_get_url` returns its error messages as text (no
  connection string, failed connection, failed zip or URL), and the task mails any non-empty text as "the link".

## Scripts
- `deploy/linode/frontend-puller.sh` pulls signed frontend releases (verify, atomic switch, post-swap check, rollback, retention);
  `deploy/linode/frontend-puller-alert.sh` is the root helper that mails the puller's alert files. Runbook:
  `docs/DEPLOY_LINODE.md`, "Frontend releases (pulled)" (3.0-8b1); tests: `deploy/linode/tests/` (Ubuntu 24.04 in Docker, CI job `deploy-scripts`).
  `deploy/linode/frontend-puller-install.sh` installs it with its three systemd units; Caddy serves `frontend-releases/current`.
- `scripts/hf_to_shoonya.py` also converts `QuestionAnswer` (`--question-col/--answer-col/--context-col`, `--strip-prefix`)
  and `Summarization` (`--text-col/--summary-col`) data. Deduplicates on upload.
- `scripts/create_language_projects.py` creates one project per language from a mixed-language dataset using the
  `language=<Language>` filter (`--tripura` for the default Tripura list, `--dialects` for the five Bengali dialects,
  `--dry-run` to preview). Translation project types are built as `--src-language` (default Bengali) to the language: they set
  the project's source and target language and filter on `input_language`/`output_language` instead (see the script's docstring).
