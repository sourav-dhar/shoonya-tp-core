# hub-io

The only part of the platform that talks to Hugging Face: a small Celery worker (queue `hubio`, one job at a time) in
its own image, with no database credentials. The service is off by default on the server (profile `hub`; switching it
on, limits and tokens: `docs/DEPLOY_LINODE.md`, "hub-io"). Public datasets need no token; private and gated ones need
the server's read token (`HUB_READ_TOKEN` in `hub.env`); a push of an export needs the write token (`HUB_WRITE_TOKEN`).
Tasks: `ping`, `inspect`, `preview`, `fetch`, `push`, `set_visibility`.

| File | What it holds |
|---|---|
| `hubio/egress.py` | the guard every request passes: allowed hosts, https only, public addresses only, token to the two Hub hosts only, timeouts, a 10-minute deadline, no compression, size caps, retries, streamed downloads; `huggingface_hub` is put behind it too |
| `hubio/redact.py` | takes query strings (signed CDN addresses) and tokens out of every log record |
| `hubio/jobs.py` | job directories on the shared volume, disk budgets, chunk files, cancel flag |
| `hubio/contract.py` | checks messages against `../hub-contract.json`, which the Django side shares |
| `hubio/viewer.py` | `inspect` (commit, licence, gated, splits) and `preview` (first 20 rows) through the Hub API and the dataset viewer; an answer from another commit than the pinned one is not used. A dataset whose `/is-valid` says `viewer: false` (no `/rows`, even with a preview) has no splits here (and so has its files listed), whatever `/splits` names |
| `hubio/columns.py` | the columns of a dataset from its `features`: label numbers as names, one level of nested columns flattened (`translation.en` to `translation_en`), name clashes suffixed; a row that would grow too large raises `RowTooLarge`. A fetch of rows must use it too |
| `hubio/sampling.py` | which rows a fetch asks for: `head`, `spread` (random blocks) or `random`, from the seed and the row count alone |
| `hubio/fetch.py` | the fetch of an import: paced calls within a budget, filters, chunk files, resume |
| `hubio/files.py` | raw data files, for datasets the viewer cannot show: the file list of a commit, and the fetch of chosen files |
| `hubio/export.py` | the push of a built export into a private dataset repository ("Pushing an export") |
| `hubio/publish.py` | making a pushed version's repository gated or public ("Publishing a version") |
| `hubio/parquet.py`, `hubio/parquet_child.py` | Parquet files by byte ranges: the file is parsed in a process of its own with a memory limit |
| `hubio/app.py`, `hubio/tasks.py` | the Celery app and its tasks; `tasks.py` reads the token |

Settings: `CELERY_BROKER_URL` (in compose: `hubredis`, the worker's own Redis), `HUB_JOBS_DIR` (default
`/var/lib/shoonya-hub`). The process runs as uid 10001 and needs a writable `HUB_JOBS_DIR` and `/tmp`.

## The read token

Private repositories are for superusers only (`backend/hub`): the check of one by anyone else fails like that of a name
that is not there, their preview or import is refused whoever checked it, and what a superuser's job found in it is
shown to superusers. Gated public repositories stay open to organisation owners and Admins.

`HUB_READ_TOKEN` is read from the environment when a job starts (`tasks.new_http`) and handed to `HubHttp` only. It goes
to `huggingface.co` and `datasets-server.huggingface.co`, never along a redirect to the CDN, and never into a message, a
file of a job or a log line. Django has no token and no setting for one. Without a token, everything public works.
Tests use made-up tokens only.

## Pushing an export

`push` puts an export that `celery-hub` built (card P5-1) into a dataset repository. Django checks that it may go out,
writes the card (`README.md`) into the job folder and names the sha256 and size of each file; hub-io turns `rows.jsonl`
into `data/train-<n>-of-<m>.parquet` (zstd; shards of at most 256 MB, row groups of at most 10,000 rows or 16 MiB of
JSON; columns typed by `schema.json`, a column of mixed values being text) and commits those, `schema.json`,
`export_manifest.json` and the card.

- **Only** in a namespace of `HUB_EXPORT_NAMESPACES` (hub-io's own setting, in `hub.env`), and only with
  `HUB_WRITE_TOKEN`, which goes to `huggingface.co` and nowhere else. The read token is never used to write.
- **Private.** A repository that is not there is created private. A public one is refused, and a push never changes a
  repository's visibility. For texts written by the community, manual gating is turned on **before** any data goes up
  (and the push fails if the Hub does not turn it on).
- **Ours.** An existing repository is written into only when it still has this name, and is empty, or its head is the
  commit of the last push Django heard of, or was left by an earlier push whose answer never came: it carries that
  version's tag, or (no tag made yet) that version's commit title and the manifest that was sent.
- **One commit** with `parent_commit` set to the head that was checked, which also removes the previous version's
  Parquet files, then the tag `shoonya-export-<version>`. Other files of the repository are left alone.
- **Again.** A push that runs a second time finds its files at the head, turns the gate on again if a community
  export lost it, and only makes the missing tag.
- **Not late.** A message is committed only within 30 minutes of Django's checks (`not_after`).
- **Upload.** Parquet files go by the Git LFS protocol (Xet is off), whose storage is on Amazon S3: while a push runs,
  and only then, `PUT` requests may go to the hosts of `egress.UPLOAD_HOSTS`, without any credential. One upload has 30
  minutes. Every other request that is not a `GET` or a `HEAD` goes to `huggingface.co` or the dataset viewer only.
  An address the guard refuses ends the push with `upload_host`, and the log names the host (never the address).
- `export_heartbeat` when a push starts and every minute, so that an import waiting behind it is not taken for lost.
- The answer is `export_pushed` (commit, tag, the files and their hashes) or `export_failed(job_id, attempt, code, on_hub)`;
  `on_hub` says that the commit may have been made. Django has the words for each code.

## Publishing a version

`set_visibility` makes the repository of a **pushed** version gated or public. Django (`backend/hub/export_publish.py`)
has checked that the organisation's owner (or a superuser) asked and typed the repository's name, that they confirmed
the statement and saw the scrub report, that the licence is the card's and allowed for every source, that the version
is the latest and not stale, and that the history of the repository holds nothing the version does not.

- The head has to be the pushed commit and carry the version's tag.
- The source datasets are asked again **without a token**: still public, not gated, the same licence as at the build.
- The gate first: `manual` (public: off) is set and read back while the repository is private; only then is it made
  public, and visibility, gate and head are read back. Community texts never go out without the gate.
- When a change cannot be read back, or gets no answer, the repository is made private again. `visibility_failed` says
  in `may_be_public` when that could not be seen done, or the repository was open already.
- Nothing is done for a message older than 10 minutes (`not_after`); a repository that is as asked for already is
  reported done.
- **History.** Hugging Face keeps every commit, and whoever may see a repository may see its history. Nothing here
  rewrites or removes history: Django refuses to publish a version when an earlier one held something it does not, and
  the owner builds into a new repository name.

## Raw files

When the viewer has no split of a dataset, `inspect` also returns `files`: `{path, size}` of the files of the pinned
commit ending in `.parquet`, `.jsonl`, `.json`, `.csv`, `.tsv` or one of the last four with `.gz` (lower case; at most 500 files and 10
pages of the tree; `files_truncated` says there are more). An import of files (`options.source: files`, `options.files`,
or `hub_import --files`) reads them from their start, in the order given, until the row cap:

- At most 50 files. An import downloads at most 512 MiB: text files count whole, checked from the tree listing before
  the first download; of Parquet files only the ranges that are read count. The download
  is refused when `x-linked-size` or the body is larger than listed, and a shorter body counts as a broken connection.
- `.gz` files may unpack to 1 GiB per job and hold 100,000 members each. A line, record or array element may be 1 MiB;
  a `.json` file 50 MiB unpacked, and it must be an array (read element by element, never as a whole). A CSV or TSV
  header may name 1,000 columns.
- A line that cannot be read is left out and counted (`errors`). A JSON array or a quoted CSV record that cannot be
  followed any further fails the job (`bad_file`); the rows before it are kept.
- A `.tsv` has no quoting: a `"` is part of the text. CSV is read strictly. UTF-8 only.
- One level of nested objects is flattened (`translation.en` is `translation_en`), the rest stays JSON text. A mapped
  column that the header, or the first 100 rows, do not have fails the job (`bad_mapping`).
- There is no preview of files. A filter on numbers reads the text of a CSV cell as a number.

## Parquet

Only the footer and the chunks of the mapped (and filtered) columns in the row groups that hold a wanted row are
downloaded, by `Range` requests of the pinned commit (`resolve`, then the CDN; the token goes to the Hub only). An
answer must be 206 with exactly the range asked for.

- **Sampling.** Rows have numbers, so when every chosen file is Parquet, `spread` and `random` work as well as `head`,
  over the rows of all the files one after the other. The planned rows are read one row group at a time, each group
  once a job, in the (random) order in which the plan comes to them, 8 groups of a file and then 8 of the next.
- **Sampling with a filter.** A row group gives at most `cap / min(groups, 20)` rows (rounded up), taken by chance
  (from the seed) among those of its planned rows that pass, after the group is read whole; at most 16 MiB of chunk
  lines are held back meanwhile. When all groups are done and the cap is not reached, the groups that had more are read
  again (their bytes count again), with what is missing shared among them. So one group or file does not fill the cap
  while others have rows, and the cap is reached when the planned rows hold enough of them.
- **A process of its own.** `parquet_child.py` parses and unpacks the file; `parquet.py` starts it for each file, with
  none of hub-io's environment (no token, no broker address), downloads the ranges it asks for and takes its rows. It
  has a data segment of 288 MiB (`RLIMIT_DATA`), 30 minutes of processor time, and is first in line if the container
  runs out of memory. A crash, an abort or a kill fails the job, not the worker. It is stopped after 120 s of silence
  and when the job is cancelled. It is a wall against what a file does to the reader, not a sandbox against code that
  runs in it (it has the worker's user).
- **Limits.** Footer 16 MiB (measured before it is parsed); 1,000 leaf columns; 100,000 row groups; schema depth 64;
  the wanted columns of one row group 64 MiB, unpacked and stored, and 8 million values (by what the footer says; where
  it says less than is true, the memory limit holds); one download 64 MiB; one row 8 MiB or 200,000 values as JSON
  (else left out and counted). Real datasets seen (card P0-2): footers up to 10 MiB, row groups of 3-9 MiB.
- **Budgets of a job.** 512 MiB downloaded (footers included), 3,000 ranges, 0.2 s between two, and the time of a
  fetch. At the first three the job ends normally with what it found.
- **Rows.** Columns as for the other files (one level of a struct flattened). Label numbers become their names when
  `datasets` wrote the names into the file. Dates, times and decimals are written as text; bytes that are UTF-8 become
  text, a row with other bytes in a mapped column is left out.
- Encrypted files and codecs pyarrow does not have are `bad_file`.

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

Written by `hubio/fetch.py` and `hubio/files.py`, read by `backend/hub/import_tasks.py`:

- `<HUB_JOBS_DIR>/<job_key>/chunk-<n>.jsonl`, numbered from 0, at most 500 lines, UTF-8, one `chunk_row` of the
  contract a line: `{"row_index": <number of the row in the split>, "cells": {<source column>: <value>}}`, the columns
  being those of `mapping.columns` and `mapping.external_id_column`. A cell is null, a boolean, a number or a string;
  A line of an import of files also has `"file"`, the number of its file in the job's list, and `row_index` is then the
  number of the row in that file. Django takes the path from its own job, and keys the row by it.
  NUL and lone surrogates are replaced by U+FFFD; a string is cut at 100,001 characters (Django keeps 100,000 and counts
  the cut). Django maps, cleans and de-duplicates; a row index is how it knows a row it has saved before.
- After each file, `hub.tasks.ingest_chunk(job_id, n, counts)`; the counts are those of that chunk: `rows` (lines),
  `fetched` (rows looked at), `filtered_out`, and when not zero `errors` (rows left out: too many values, a line over
  8 MiB or 200,000 values, or too large to be read at all) and `replaced_characters`. A chunk may have no line and
  only counts. A chunk is closed at 500 rows, at 16 MiB or after 100 calls.
- At the end `hub.tasks.fetch_finished(job_id, {requested, found, chunks, partial?})`; `partial` when the viewer can
  read only a part of the split. The call budget (3,000 `/rows` calls) and the time budget (1 h 40 min) also end a job
  this way, with `found` below `requested`.
- `plan.json` and `progress.json` lie beside the chunks. A job that starts again takes the plan, goes on where the last
  chunk ended and writes the same chunks; it keeps its call count.
- The message of a finished or failed fetch is kept in Redis (`hubjob:<job_key>:answer`, a day) and repeated when the
  job is handed out again.
- Calls are 2.5 s apart. The cancel flag is looked at before every call, of a check and a preview too; after it:
  `hub.tasks.job_failed(job_id, "cancelled", ...)`, which ends the job as cancelled.
- `hub.tasks.heartbeat` when a job starts and every minute: a job without one for 10 minutes is sent again once and
  then failed, and every job ends 24 hours after it was asked for.
- One job at a time, in the order they arrive (concurrency 1, one queue): Django takes a queued job for lost when it
  hears about one sent after it.

## Tests

From the repository root; they run without a network (CI does the same):

```sh
docker build -f hubio/Dockerfile --target test -t shoonya-hubio-test .
docker run --rm --network none --read-only --tmpfs /tmp:size=64m shoonya-hubio-test
```

Or through the test stack: `docker compose -f docker-compose-test.yml run --rm hubio python -m pytest -q`.

A whole import on the test stack, with only Hugging Face made up (`tests/fake_hub_worker.py`): `sh
scripts/ci/hub_roundtrip.sh`, then `docker compose -f docker-compose-test.yml down -v`. CI runs it.

Dependencies are locked with hashes; the commands are at the top of `requirements.in`.

## Known limits

- A fetch takes a `/rows` answer of at most 16 MiB and asks again in halves for a larger one; a single row over that
  is left out and counted.
- Rows are read through the viewer, one call for up to 100 neighbouring rows: `random` mode costs about one call a
  row, so more than about 2,400 rows of it do not fit into the time of one job. `spread` is the cheap mode.
- `inspect` and `preview` take an answer of at most 4 MiB (`/splits`, `/size`, repository information) or 8 MiB
  (rows), with at most a million values; one row may grow to 200,000 values or 8 MiB of text (`hubio/columns.py`).
  Past that the job fails with `too_large`, so a preview of very long documents can fail.
- A split the viewer converted only in part has `partial: true` and, when known, `estimated_num_rows`; `num_rows`
  is what can be read.
- A file that takes more than 10 minutes to download fails the job after its retries (the guard's deadline; the time
  hub-io waits for Django to load chunks is not counted).
- Sampled Parquet with a filter: the plan of `random` holds at most 20,000 runs of rows (of `spread`, 20,000 blocks),
  so with a filter that few rows pass, `random` over a large dataset can end below the cap although more rows would
  pass. A job stopped by its time limit inside a row group takes nothing of that group.
- Footers are kept in memory up to 32 MiB a job; past that (many files with large footers) a footer is downloaded again
  when a file is opened again, and counts against the download budget.
- The bytes and ranges a job has used are noted with each chunk: a job that starts again after a crash gets back what
  it used after the last chunk.
- The file list of an import holds the first 500 files the Hub names: a Parquet file of a very large repository that
  is not among them cannot be chosen.
- Xet transfers are switched off: `hf_xet` is native code and would not pass the guard.
- The guard is in-process. It stops mistakes and hostile redirects, not code that opens its own sockets; a host
  firewall rule would be a second layer.
- The name is resolved by the guard and again by the socket layer. Rebinding in between would still need a
  certificate for an allowed name.
- Response headers that trickle are not covered by the 10-minute deadline (it is checked when they have arrived and
  while the body is read); the task time limit ends such a job.
- The deadline is counted from the start of a request: 10 minutes, and 30 for one upload to storage.
- The push and the publication have been tested against a made-up Hub only. Not yet seen with a real write token: the
  storage hosts the Hub hands out to an LFS client, whether it gates a private repository (a push of community texts
  and a gated publication both need that, and fail closed without it), whether a fine-grained token may change a
  repository's settings, and the timings.
- A library response is limited to 64 MiB (`LIBRARY_MAX_BYTES`). Larger files are read with `HubHttp`, whose caller
  states a cap, or the cap is raised on purpose.
- The history of a repository keeps earlier versions; removing them is the owner's action on Hugging Face. After a
  history squash the head is no longer the commit Django knows, and the next push is refused.
- Redaction covers logging, not `print`, and knows tokens by `Bearer` and the `hf_` prefix.
- The contract accepts ASCII config and split names only (`config`: letters, digits, `. _ + = -`). A dataset with
  other names cannot be imported until the pattern is widened.
