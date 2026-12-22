# hub-io

The only part of the platform that talks to Hugging Face: a small Celery worker (queue `hubio`, one job at a time) in
its own image, with no database credentials. The service is off by default on the server (profile `hub`; switching it
on, limits and tokens: `docs/DEPLOY_LINODE.md`, "hub-io"). No token exists yet, and `ping` is its only task.

| File | What it holds |
|---|---|
| `hubio/egress.py` | the guard every request passes: allowed hosts, https only, public addresses only, token to the two Hub hosts only, timeouts, a 10-minute deadline, no compression, size caps, retries; `huggingface_hub` is put behind it too |
| `hubio/redact.py` | takes query strings (signed CDN addresses) and tokens out of every log record |
| `hubio/jobs.py` | job directories on the shared volume, disk budgets, chunk files, cancel flag |
| `hubio/contract.py` | checks messages against `../hub-contract.json`, which the Django side shares |
| `hubio/app.py`, `hubio/tasks.py` | the Celery app and `hubio.ping` |

Settings: `CELERY_BROKER_URL` (default `redis://redis:6379`), `HUB_JOBS_DIR` (default `/var/lib/shoonya-hub`). The
process runs as uid 10001 and needs a writable `HUB_JOBS_DIR` and `/tmp`.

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

## Tests

From the repository root; they run without a network (CI does the same):

```sh
docker build -f hubio/Dockerfile --target test -t shoonya-hubio-test .
docker run --rm --network none --read-only --tmpfs /tmp:size=64m shoonya-hubio-test
```

Or through the test stack: `docker compose -f docker-compose-test.yml run --rm hubio python -m pytest -q`.

Dependencies are locked with hashes; the commands are at the top of `requirements.in`.

## Known limits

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
