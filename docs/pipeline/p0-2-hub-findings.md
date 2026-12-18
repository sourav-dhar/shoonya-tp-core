# P0-2 findings: Hugging Face read behaviour, sizes and memory

Spike, 2026-12-18. Measurements only: nothing in the application changed. Anonymous requests (no token, a generic
User-Agent), nothing uploaded, nothing that identifies the project in any request. Scripts: `docs/pipeline/p0-2/scripts/`;
recorded public responses (34 JSON files, row text replaced by synthetic placeholders): `docs/pipeline/p0-2/fixtures/` (sources and licences: `SOURCES.md`; the untrimmed copy is kept outside the repository).

## Method and limits of the evidence

- The HTTP measurements ran from a laptop on a home connection (Python `urllib`, sequential calls, 0.2-4 s pauses),
  not from the Linode server: latencies and bandwidth are indicative, and the rate limits are per client address, so
  the server's address has its own budget.
- The Parquet, memory and Celery measurements ran in a throwaway container (`python:3.12-slim`, Docker Desktop, limits
  set with `--memory`): Python 3.12.16, `pyarrow` 26.0.1, `huggingface_hub` 2.8.0, `celery` 5.7.0, `redis` 8.2.1,
  `requests` 2.34.2, `fsspec` 2026.9.0 (what `pip` resolved on the day; image: `docs/pipeline/p0-2/scripts/Dockerfile`).
  Peak RSS is the process's `ru_maxrss`; container figures are the cgroup's.
- Download volume from the Hub in the whole spike: about 235 MB (budget 300 MB); no single range above 64 MB.

## The card's table

| # | What | Result |
|---|---|---|
| 1 | `/rows` latency and errors (`fineweb-2` `ben_Beng` `train`, `length=100`, random offsets) | **Works, but rate-limited, and the limit is invisible.** Polite run (2.5 s pause, 60 sequential calls): 60 x 200; **p50 1,061 ms, p95 1,745 ms**, min 685 ms, max 18,188 ms (one outlier); response body 522 KB-1.28 MB, **median 667 KB per 100 rows** (`ben_Beng` documents are long: 6.7 KB per row), 41.6 MB for 60 calls. With the card's pace (0.5 s pause, about 1.3 s per call, 0.75 calls/s) the same run got **33 x 200 and 27 x 429**; two more bursts: 36 and 29 consecutive calls in 49 s, then 429 from then on; one run recovered **57 s** after the first 429. At 2.0 s and 4.0 s pauses (30 and 20 calls) no 429. A 429 is an **HTML error page from CloudFront** (`content-type: text/html`, `x-cache: Error from cloudfront`), with **no `Retry-After` and no `RateLimit` header**; a JSON client must treat a non-JSON 429 body as the signal. No 5xx from `/rows` in about 290 calls. Sustained safe pace measured: about 0.3-0.4 calls/s (one per 2.5-3 s); a burst of about 30 calls is tolerated once per minute or two. |
| 2 | `/rows` revision behaviour | **The viewer serves only the current `main` and ignores `revision`.** Every response (`/rows`, `/splits`, `/info`, `/size`, `/first-rows`, `/is-valid`, `/parquet`) carries `x-revision: <commit sha>`, equal to the Hub API's `sha` for the dataset (`af9c1333...` on the day). A `revision` of the current sha, an older sha, `refs/convert/parquet`, `main`, a sha that does not exist (`000...0`) and a branch that does not exist all answered 200 with the same rows and the same `x-revision`. Rows at the same offset were identical twice, and the Hub `sha` did not change during the run. Spec C.5 ("serves only the current `main` [U]") is confirmed, and gives P4-2 a better check than comparing shas before and after: compare `x-revision` of **every** response with the pinned sha and stop on a difference. |
| 3 | `/first-rows`, `/info`, `/size`, `/is-valid` | Recorded for `fineweb-2/trp_Latn` and for `fka/prompts.chat` (CC0-1.0, one 12 MB CSV, 3,259 rows, 5 columns). All answered 200 in 0.4-0.7 s (`/splits` of the big dataset 1.2 s). `trp_Latn`: 226 rows (train 222, test 4), 11 columns, `num_bytes_parquet_files` 283,168; `is-valid` `{"preview":true,"viewer":true,"search":true,"filter":true,"statistics":true}`. `/info` gives `features` with dtypes (`string`, `float64`, `int64`, `bool`) and an **empty `license`** (the licence is only on the Hub API / the card: `cardData.license`). `/first-rows` answers with `"truncated": true` at the top level (the first rows were cut to fit a size cap; use `/rows` for content). `/splits` of `fineweb-2` without `config` lists every config of the dataset (a 1.6 MB body): always pass `config`. |
| 4 | `/filter` (`"language_score">0.99`) | **Unreliable.** `"language_score">0.99` on `trp_Latn` answered **503 `{"error":"the dataset index is loading, this may take longer than usual"}`** on the first 3 calls and again on a 4th, each after **20.5 s** (a server-side wait); the next call 50 s later answered 200 in 19.6 s (`num_rows_total` 98, `partial` false, 98 rows, `truncated_cells` empty although a text was 5,677 characters); the call right after that answered 503 again, and a third later answered 200 again (the index flips between ready and loading, probably per replica). A second where-clause `"language_script"='Latn'` answered 200 (`num_rows_total` 222) and `"minhash_cluster_size">1` answered 503. On `ben_Beng` (24 GB; the index covers only the first 5 GB, spec C.3) all 4 calls over about 7 minutes answered 503 (message `...this can take a minute` on the latest); the index had not finished building. So `/filter` is slow (20 s), intermittent, and unusable for large datasets: filter after fetching, as spec C.5 already plans. |
| 5 | A gated dataset without a token | `bigcode/the-stack` and `ILSVRC/imagenet-1k` (both `gated: "auto"`). **`GET /api/datasets/<id>` answers 200 without a token** with `gated`, `private`, `sha`, `cardData.license` and the file list. **Viewer endpoints answer 401** `{"error":"The dataset does not exist, or is not accessible without authentication (private or gated). Please check the spelling..."}`: the same body as for a name that does not exist, so the viewer cannot tell "gated" from "missing"; the Hub API's `gated` field can. `GET /api/datasets/<id>/tree/main` also answers 200 (file names and sizes of a gated repository are public). `/resolve/` of a data file answers **401** with `x-error-code: GatedRepo` and `x-error-message: Access to dataset <id> is restricted. You must have access to it and be authenticated...`; the README (not LFS) resolves with 200. |
| 6 | Hub tree listing | `GET /api/datasets/<id>/tree/<sha>/<path>?recursive=true`: **1,000 entries per page**, paging by a `Link: <...cursor...>; rel="next"` header (absent on the last page). Entry fields: `type`, `oid`, `size`, `path`; files stored through LFS add `lfs: {oid, size, pointerSize}` and **`xetHash`** (every Parquet file of `fineweb-2` is Xet-backed). `data/trp_Latn` recursive: 4 entries (train and test shards, 0.3 MB); `data/ben_Beng`: 8 entries, 6 files, 23,989 MB (first shard 4.84 GB); `data` (1,320 configs) needs at least 3 pages (3,000 entries read, all directories). Responses carry `RateLimit: "api";r=...` and `RateLimit-Policy: "fixed window";"api";q=500;w=300`. |
| 7 | Parquet metadata over HTTP ranges (FineWeb `sample/10BT/000_00000.parquet`) | **1,049 row groups of 996-1,000 rows** (1,048,581 rows, 9 columns), written by `parquet-cpp-arrow 18.0.0-SNAPSHOT`, Snappy, dictionary encoded, format 2.6. Uncompressed `total_byte_size` per row group: min 2.8 MB, median 3.3 MB, max 4.5 MB; compressed `text`+`id`+`url`: min 1.7, median 2.0, max 2.7 MB. Opening the file costs **2 range requests, 4.04 MB** (the 64 KB tail guess, then the 3,971,883-byte footer), 6.4 s on this connection. Spec C.5 "FineWeb row-group sizes are [U]" is now measured. A second file, `fineweb-2` `ben_Beng/train/000_00000.parquet` (4.84 GB, 2,912,000 rows): **2,912 row groups of exactly 1,000 rows**, 5.6-8.9 MB uncompressed (median 6.8), 1.4-2.2 MB compressed; footer 10.2 MB (2 requests, 6.1 s). |
| 8 | Reading one row group (`iter_batches(row_groups=[i], columns=[text,id,url], batch_size=1000)`) | One row group: **1 request, 1.7 MB, 1.2 s**, 1,000 rows, 2.58 M characters; **peak RSS 97 MB** (the interpreter alone is 56 MB). 20 random row groups in one process: 19,990 rows, 61.6 M characters, 44.5 MB transferred, 1.5 s median / 2.6 s p95 per group (0.5 s pause between), **peak RSS 137 MB**, pyarrow memory-pool maximum 19 MB. Eight consecutive row groups materialised as one table (8,000 rows, 26.8 MB of Arrow data): peak RSS 157 MB. `ben_Beng` smallest row group: 1.4 MB, 1.2 s, peak 144 MB. All inside a 512 MB cgroup limit. |
| 9 | `hub-io` idle memory (Python 3.12, Celery 5.7, `huggingface_hub` 2.8, `requests`, `pyarrow`) | A real `celery worker --concurrency=1` against a Redis broker (no result backend), in a container limited to 512 MB, 25 s after start: **pyarrow imported lazily: parent 58 MB + child 48 MB RSS, cgroup anon 62 MiB (83 MiB with page cache); pyarrow and `pyarrow.parquet` imported at start: parent 88 MB + child 54 MB, cgroup anon 65 MiB.** The prefork child shares most pages with its parent, so the container's real footprint is about 65-85 MB idle. |
| 10 | Redirect hosts | Plain `/resolve/` requests (what the spike's range reader used): every LFS or Xet file (`fineweb-2` shards, the viewer's `refs/convert/parquet` conversion, a CSV, the FineWeb sample shard) answers **302 from `huggingface.co` to `us.aws.cdn.hf.co`** (signed query string; the CDN answers 200 or 206). A small non-LFS file (README) answers 307 within `huggingface.co`. The 302 carries `x-linked-size`, `x-repo-commit` and `RateLimit` headers; the CDN's own response carries only `content-length`. The 302 also carries a `Link` header naming Xet endpoints (`rel="xet-auth"` on `huggingface.co/api/.../xet-read-token/<sha>` and `rel="xet-reconstruction-info"` on **`cas-server.xethub.hf.co`**). The real client behaves differently: `huggingface_hub` 2.8.0 installs `hf-xet` 1.8.2 and, for an Xet-backed file, sends a HEAD (`content-type: application/vnd.xet-fileinfo+json`, `x-xet-hash`) and a token request to `huggingface.co`, then downloads through **`cas-server.xethub.hf.co`** (host seen in the client's debug log; the data transfer host behind it was not observed). **Allow-list seen: `huggingface.co`, `datasets-server.huggingface.co`, `us.aws.cdn.hf.co` (plain redirects), `cas-server.xethub.hf.co` (Xet client).** The spec's rule (`huggingface.co`, `*.huggingface.co`, `*.hf.co` over https) covers all of them; a worker that follows redirects by hand never needs the Xet hosts, one that uses the stock client does (`HF_HUB_DISABLE_XET=1` keeps it on plain redirects). |

## Celery interoperability (extra, for P4-0)

Through one Redis broker, no result backend: a Python 3.7 / Celery 5.2.2 / kombu 5.2.4 / redis-py 5.0.0 process (the Django image) sent a named
task (`send_task`) to a Python 3.12 / Celery 5.7.0 worker on another queue, which ran it (`succeeded`); and a Python 3.12 / Celery 5.7.0
process sent a named task to a Celery 5.2.2 worker on the `default` queue, which ran it. So the design in spec C.2 (Django sends
`hubio.*` tasks, `hub-io` answers with `hub.tasks.*` tasks) works across the two versions (`docs/pipeline/p0-2/scripts/m9b_interop.sh`).

## Python 3.7 ceilings re-verified (PyPI metadata, 2026-12-18)

| Package | Last release that admits Python 3.7 | First one that does not | Current |
|---|---|---|---|
| `huggingface_hub` | 0.16.4 (`>=3.7.0`) | 0.17.0 (`>=3.8.0`) | 2.8.0 (`>=3.10`) |
| `datasets` | 2.13.2 (`>=3.7.0`) | 2.14.0 (`>=3.8.0`) | 5.2.0 (`>=3.10`) |
| `pyarrow` | 12.0.1 (`>=3.7`, `cp37` wheels) | 13.0.0 (`>=3.8`, no `cp37`) | 26.0.1 (`>=3.11`) |
| `fsspec` | 2023.1.0 (`>=3.7`) | 2023.3.0 (`>=3.8`) | 2026.9.0 (`>=3.10`) |
| `celery` | 5.3.0 (`>=3.7`) | | 5.7.0 (`>=3.10`) |
| `hf-xet` | none | | 1.8.2 (`>=3.8`) |

Spec C.1 is confirmed. The backend image pins `celery==5.2.2`, `numpy==1.21.6`, `pandas==1.3.5`, `requests==2.27.1`; none of
`huggingface_hub`, `datasets`, `pyarrow`, `fsspec` is installed there today. `hf-xet` (the Xet client) has no Python 3.7
build, so a Python 3.7 worker could only use the legacy LFS path.

## What the numbers mean for the design

1. **Row-level random sampling is expensive; block sampling is cheap.** The viewer's `/rows` returns at most 100
   consecutive rows per call and the Parquet files are laid out in row groups of 1,000 rows. A uniform random sample of
   20,000 single rows needs one viewer call per row (`length=1`) or touches nearly every row group (2,912 groups x
   2 MB = about 6 GB for one `ben_Beng` shard). "Random blocks of N consecutive rows" (spec C.4 "spread blocks") costs one call per
   100 rows, or one row group (1.4-2.5 MB, about 1.5 s) per 1,000 rows: 20,000 rows = 20 row groups = 40 MB and about
   30 s plus the footer, or 200 viewer calls. The wizard should default to blocks and mark "uniform random" as slow
   and capped.
2. **The viewer's rate limit is real and invisible**: see row 1. The spec's call budget of 3,000 calls (C.5) cannot be spent
   in a burst; at a sustained 0.4 call/s it takes 2 hours, the same as the job's soft limit. Parquet range reads use the much larger
   `resolvers` bucket (3,000 per 5 minutes, `RateLimit` headers present) and need about 22 requests for a 20,000-row sample.
3. **`/filter` cannot be relied on**: row 4.
4. **Memory**: a row group of FineWeb-like text (3-9 MB uncompressed) is a non-issue (peak 97-157 MB). The danger is a
   dataset whose row groups are huge. A synthetic worst case (offline, one row group of 2,000 documents, mixed Bengali
   and Latin text) shows how pyarrow behaves: **a 67 MB (uncompressed) row group read with `iter_batches(batch_size=1000)`
   peaks at 341 MB RSS (374 MB with `read_row_group`); a 134 MB one peaks at 602 MB (666 MB) and is killed by a 384 MB and by a 512 MB
   limit** (exit 137). The column chunk is decompressed whole before batches are cut, so a smaller `batch_size` does not help. Peak
   is about 4.3x the uncompressed row group plus 55 MB for the interpreter.

## Recommendations

- **Per-job row-group memory budget: refuse a row group whose uncompressed `total_byte_size` is above 64 MB** (read it
  from the footer before reading the data), read one row group at a time, columns projected, `batch_size` 1,000. Measured
  worst case at the limit: 341 MB. Real datasets seen: 3-9 MB (14x-7x below the budget). Also refuse a file whose footer
  is above 32 MB (10 MB seen) and a single range above 64 MB.
- **`hub-io` memory limit: keep 512 MB** (idle 65-85 MB; typical Parquet job 100-160 MB; budget worst case 341 MB with 170 MB
  to spare for Celery, the Hub client and a viewer page of 1.3 MB). 384 MB would also hold the budget's worst case (341 MB) but with
  almost no margin, so 512 MB stays. Concurrency 1.
- **Server sizing (8 GB, 2 GB swap)**: the compose limits in `docker-compose-linode.yml` add up to 6,656 MB (db 1,536, web 1,536,
  celery-low 1,536, celery 1,024, beat 512, redis 256, caddy 256). `hub-io` at 512 MB makes **7,168 MB of limits, 88 % of 8,192 MB**, but limits are not use:
  measured use of `hub-io` is 65-85 MB idle and at most about 160 MB for FineWeb-like data, so the expected extra pressure
  is under 200 MB. The remaining risk is the other containers' real use, which this spike did not measure (spec I still
  lists it). A hard cap that fits even on a full machine would be 384 MB.
- **Pace the viewer**: at most 1 call every 2.5 s (0.4 call/s) with exponential back-off on 429 (the body is an HTML page and
  has no `Retry-After`); count calls; prefer Parquet row-group reads when the file is public and the footer is small.
- **Check `x-revision`** of every viewer response against the pinned sha (row 2).
- **Do not depend on `/filter`**: apply filters after fetching (spec C.5 already does).
- **Gated datasets**: inspect through the Hub API first (`gated`, `private`, `cardData.license`, `sha`, file list); the viewer gives the same
  401 for gated and missing names.

## What contradicts or sharpens the plan and the spec

- Spec C.3 says the viewer "sends no rate-limit headers; its limits are unpublished [U]": confirmed, and limits exist
  (row 1), which the call budget of 3,000 (C.5) ignores.
- Spec C.5 "[U] whether the viewer serves only `main`": answered, with a better mechanism (`x-revision`).
- Spec C.5 "FineWeb row-group sizes are [U]": 1,000 rows, 3-9 MB uncompressed.
- Spec C.4 "uniform random with a seed" is far costlier than "spread blocks" (finding 1): the wizard defaults and the call-budget
  arithmetic in P4-2 should follow that.
- Spec C.2 says "512 MB limit (pyarrow is imported only for Parquet work)": the lazy import saves about 30 MB of parent RSS; the limit
  stays.
- Plan cards P4-0 to P4-2 assume one `hub-io` image on Python 3.12: it installs and runs (`celery` 5.7, `huggingface_hub` 2.8, `pyarrow` 26), and exchanges named tasks with the Python 3.7 / Celery 5.2.2 Django worker in both directions (below).

## Reproduce

All scripts are in `docs/pipeline/p0-2/scripts/`; the HTTP ones use only the standard library, take no token and keep to the
budgets (no range above 64 MB, 300 MB in total per process). Run the Python ones with `python3 -I` from an empty directory
(they write fixtures to `$FIXTURE_DIR`).

| Row | Script |
|---|---|
| 1 | `m1_rows.py` (card pace), `m1d_rows_polite.py` (`PAUSE=2.5`), `m1b_pacing.py` and `m1c_recover.py` (when 429 starts and how long it lasts) |
| 2-5 | `m2_to_m6.py`, `m4b_filter_retry.py`, `m_fixtures_extra.py` |
| 6, 10 | `m6_m10.py`; `m10b_hosts.py` (the real client's hosts) |
| 7-8 | `m7_m8_parquet.py`, `m8b_more.py` (`many`, `ben`), `m8c_synthetic.py` (offline worst case) |
| 9 | `m9_idle.sh app_lazy` / `app_full` (`hubio_app/`), `m9b_interop.sh` |
| 3.7 ceilings | `m_pypi.py` |
| repository fixtures | `trim_for_repo.py` |

The container scripts run in the image built from `scripts/Dockerfile` (`docker build -t p0-2-spike:local docs/pipeline/p0-2/scripts`),
for example `docker run --rm --memory 512m -v "$PWD/docs/pipeline/p0-2/scripts:/s:ro" p0-2-spike:local python -I /s/m7_m8_parquet.py`.
