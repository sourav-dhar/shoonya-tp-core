# hub-io

The only part of the platform that talks to Hugging Face: a small Celery worker (queue `hubio`, one job at a time) in
its own image, with no database credentials. The service is off by default on the server (profile `hub`; switching it
on, limits and tokens: `docs/DEPLOY_LINODE.md`, "hub-io"). No token exists yet, so only public datasets can be read.
Tasks: `ping`, `inspect`, `preview`.

| File | What it holds |
|---|---|
| `hubio/egress.py` | the guard every request passes: allowed hosts, https only, public addresses only, token to the two Hub hosts only, timeouts, a 10-minute deadline, no compression, size caps, retries; `huggingface_hub` is put behind it too |
| `hubio/redact.py` | takes query strings (signed CDN addresses) and tokens out of every log record |
| `hubio/jobs.py` | job directories on the shared volume, disk budgets, chunk files, cancel flag |
| `hubio/contract.py` | checks messages against `../hub-contract.json`, which the Django side shares |
| `hubio/viewer.py` | `inspect` (commit, licence, gated, splits) and `preview` (first 20 rows) through the Hub API and the dataset viewer; an answer from another commit than the pinned one is not used |
| `hubio/columns.py` | the columns of a dataset from its `features`: label numbers as names, one level of nested columns flattened (`translation.en` to `translation_en`), name clashes suffixed; a row that would grow too large raises `RowTooLarge`. A fetch of rows must use it too |
| `hubio/app.py`, `hubio/tasks.py` | the Celery app and its tasks |

Settings: `CELERY_BROKER_URL` (in compose: `hubredis`, the worker's own Redis), `HUB_JOBS_DIR` (default
`/var/lib/shoonya-hub`). The process runs as uid 10001 and needs a writable `HUB_JOBS_DIR` and `/tmp`.

## Django treats this container as possibly taken over

The only container it shares a network with is `hubredis`. On the Django side, `backend/hub/worker.py` is a Celery app
of its own that runs only the handlers of the contract's messages (and the hub's periodic tasks) and checks their
arguments; `backend/hub/broker.py` sends to this worker. Code that reads what this container leaves behind must assume
the worst:

- **Job folders (card P4-1b, the chunk reader and the clean-up).** Anything can be in the volume. Open a chunk without
  following links (`O_NOFOLLOW`, also for the job directory itself), read it only if `fstat` says it is a regular file
  (no link, pipe or device), cap the size and the line length before parsing, build the path from the job's own key and
  a chunk number (never from a name found in the folder), and remove folders without following links.
- **Volume size.** A Docker volume has no size limit, and it shares the disk with Postgres. The budgets of
  `jobs.py` are inside this container, so they hold only while it behaves. The Django side should measure the folder
  before it starts a job and stop when it is over the budget; a hard limit needs a filesystem of its own.
- **Redis keys and messages.** The heartbeat, the cancel flag and every message can be forged or removed: take states
  and limits from the database, never from what arrives.

## Rules for new tasks

- Call `huggingface_hub` only inside `with egress.hub_errors():`. The library's exceptions quote URLs and headers; the
  helper raises `HubCallError` (kind, HTTP status, redacted message) instead. Send only that to Django.
- Load a token with `egress.clean_token()`. It strips it and refuses anything a token cannot hold, without quoting it.
- A job gets `SoftTimeLimitExceeded` after 2 hours and is killed 10 minutes later: report `job_failed` on the former.
  `hub_errors()` lets it through.

## The contract

`../hub-contract.json` holds the messages in both directions. The Django image is built from `./backend`, so
`backend/hub/hub-contract.json` is a copy: after a change, `cp hub-contract.json backend/hub/` (a test compares them).
The Django side validates with JSON Schema draft 7: a test there refuses newer keywords.

## Chunk files and messages of an import

What the Django side (`backend/hub/import_tasks.py`) expects of `hubio.fetch`:

- `chunk-<n>.jsonl`, numbered from 0, at most 500 lines, one `chunk_row` of the contract a line:
  `{"row_index": <number of the row in the split>, "cells": {<source column>: <value>}}`, the columns being those of
  `mapping.columns` and `mapping.external_id_column`. Django maps, cleans and de-duplicates; a row index is how it
  knows a row it has saved before, so it must not depend on the run.
- After each file, `hub.tasks.ingest_chunk(job_id, n, counts)`; the counts (`rows`, `fetched`, `filtered_out`) are
  those of that chunk. At the end `hub.tasks.fetch_finished` with `chunks` = the number of chunk files; a number with
  neither a message nor a file makes the job fail.
- `hub.tasks.heartbeat` when a job starts and then at least every few minutes, also while waiting out a rate limit
  (`hubio.tasks.heartbeats` does this around a piece of work): a job without one for 10 minutes is sent again once and
  then failed, and every job ends 24 hours after it was asked for.
- One job at a time, in the order they arrive (concurrency 1, one queue): Django takes a queued job for lost when it
  hears about one sent after it.
- A line may hold at most 8 MiB, 200,000 values (commas and brackets are counted) and whole numbers of at most 100
  digits; a longer or larger one is counted as an error.
- After a cancel flag: `hub.tasks.job_failed(job_id, "cancelled", ...)`, which ends the job as cancelled.

## Tests

From the repository root; they run without a network (CI does the same):

```sh
docker build -f hubio/Dockerfile --target test -t shoonya-hubio-test .
docker run --rm --network none --read-only --tmpfs /tmp:size=64m shoonya-hubio-test
```

Or through the test stack: `docker compose -f docker-compose-test.yml run --rm hubio python -m pytest -q`.

Dependencies are locked with hashes; the commands are at the top of `requirements.in`.

## Known limits

- `inspect` and `preview` take an answer of at most 4 MiB (`/splits`, `/size`, repository information) or 8 MiB
  (rows), with at most a million values; one row may grow to 200,000 values or 8 MiB of text (`hubio/columns.py`).
  Past that the job fails with `too_large`, so a preview of very long documents can fail.
- A split the viewer converted only in part has `partial: true` and, when known, `estimated_num_rows`; `num_rows`
  is what can be read.
- Xet transfers are switched off: `hf_xet` is native code and would not pass the guard.
- The guard is in-process. It stops mistakes and hostile redirects, not code that opens its own sockets; a host
  firewall rule would be a second layer.
- The name is resolved by the guard and again by the socket layer. Rebinding in between would still need a
  certificate for an allowed name.
- Response headers that trickle are not covered by the 10-minute deadline (it is checked when they have arrived and
  while the body is read); the task time limit ends such a job.
- The deadline is counted from the start of a request, so an upload that takes longer than 10 minutes fails when the
  answer arrives. Uploads through `huggingface_hub` also go to storage hosts outside the allowed list. The export
  cards (P5-0, P5-3) have to measure both and decide.
- A library response is limited to 64 MiB (`LIBRARY_MAX_BYTES`). Larger files are read with `HubHttp`, whose caller
  states a cap, or the cap is raised on purpose.
- Redaction covers logging, not `print`, and knows tokens by `Bearer` and the `hf_` prefix.
- The contract accepts ASCII config and split names only (`config`: letters, digits, `. _ + = -`). A dataset with
  other names cannot be imported until the pattern is widened.
