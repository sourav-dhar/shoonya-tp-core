# hub-io

The only part of the platform that talks to Hugging Face: a small Celery worker (queue `hubio`, one job at a time) in
its own image, with no database credentials. Not yet part of any compose file, and no token exists yet (card P4-0b
adds the service and the Django side).

| File | What it holds |
|---|---|
| `hubio/egress.py` | the guard every request passes: allowed hosts, https only, public addresses only, token to the two Hub hosts only, size caps, retries; `huggingface_hub` is put behind it too |
| `hubio/jobs.py` | job directories on the shared volume, disk budgets, chunk files, cancel flag |
| `hubio/contract.py` | checks messages against `../hub-contract.json`, which the Django side shares |
| `hubio/app.py`, `hubio/tasks.py` | the Celery app and `hubio.ping` |

Settings: `CELERY_BROKER_URL` (default `redis://redis:6379`), `HUB_JOBS_DIR` (default `/var/lib/shoonya-hub`). The
process runs as uid 10001 and needs a writable `HUB_JOBS_DIR` and `/tmp`.

## Tests

From the repository root; they run without a network (CI does the same):

```sh
docker build -f hubio/Dockerfile --target test -t shoonya-hubio-test .
docker run --rm --network none --read-only --tmpfs /tmp:size=64m shoonya-hubio-test
```

Dependencies are locked with hashes; the commands are at the top of `requirements.in`.

## Known limits

- Xet transfers are switched off: `hf_xet` is native code and would not pass the guard.
- The guard is in-process. It stops mistakes and hostile redirects, not code that opens its own sockets; a host
  firewall rule would be a second layer.
- Uploads of large files through `huggingface_hub` go to storage hosts outside the allowed list. The export cards
  (P5-0, P5-3) have to measure which and decide.
