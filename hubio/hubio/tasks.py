"""Tasks hub-io runs: `ping`, `inspect`, `preview`, `fetch`, `push` and `set_visibility`.

The server's read token, when there is one, is read from `HUB_READ_TOKEN` each time a job starts and goes into the
HTTP client only (owner decision D2): never into a message, a file or a log line.

A job task answers with a heartbeat when it starts and every minute while it works, then with its result or
`hub.tasks.job_failed(job_id, code, message)`. The message is one of `viewer.MESSAGES`: the text of an error never
leaves this container. The cancel flag of the job is looked at before every call to Hugging Face.

A push (`hubio/export.py`) sends `hub.tasks.export_heartbeat` when it starts and every minute, and answers with `export_pushed` or `export_failed(job_id, attempt, code, on_hub)`. It uses the write
token, `HUB_WRITE_TOKEN`, and no other. It may be handed out again: it then finds its own files in the repository.

Publishing (`hubio/publish.py`) answers with `visibility_changed` or `visibility_failed(publication_id, code,
may_be_public)`. It changes the repository with the write token and asks the source datasets without any token. It is
a few calls only, so it sends no heartbeat.

A fetch keeps its last answer in Redis for a day. Its message can be handed out again (the Django side sends a silent
job once more, and Redis restores a message whose worker died): the answer is then repeated and nothing is read again,
also after Django has removed the job's folder.
"""

import json
import logging
import os
import threading
import time
from contextlib import contextmanager

import redis
from celery.exceptions import SoftTimeLimitExceeded

from hubio import contract, egress, export, fetch, files, jobs, publish, viewer
from hubio.app import app, send_back

logger = logging.getLogger(__name__)

#: the Django side takes a job without a heartbeat for 10 minutes for lost
HEARTBEAT_SECONDS = 60

# hub-io's own key: Django does not read it
ANSWER_KEY = "hubjob:{job_key}:answer"
ANSWER_SECONDS = 24 * 3600


def redis_client():
    return redis.Redis.from_url(app.conf.broker_url)


def read_token():
    """The read token of the server's settings, or None: everything public works without one."""
    try:
        return egress.clean_token(os.environ.get("HUB_READ_TOKEN"))
    except egress.EgressRefused:
        logger.warning("HUB_READ_TOKEN holds characters a token cannot have: reading without it")
        return None


def new_http():
    return egress.HubHttp(token=read_token())


def new_anonymous_http():
    return egress.HubHttp()


def new_job_dirs():
    return jobs.JobDirs()


@app.task(name="hubio.ping")
def ping():
    contract.validate("hubio.ping", [])
    redis_client().set(contract.REDIS_KEYS["heartbeat"], str(time.time()), ex=contract.HEARTBEAT_TTL)


def _code(error):
    if isinstance(error, viewer.Failure):
        return error.code
    if isinstance(error, SoftTimeLimitExceeded):
        return "timeout"
    if isinstance(error, (jobs.BudgetExceeded, jobs.NotEnoughDisk)):
        return "storage"
    if isinstance(error, egress.ResponseTooLarge):
        return "too_large"
    if isinstance(error, egress.HubCallError):
        return "internal"
    if isinstance(error, egress.EgressError):
        return "network"
    return "internal"


@contextmanager
def heartbeats(job_id, name="hub.tasks.heartbeat"):
    """Send `name` for the job until the block ends: a few slow calls can take longer than the Django
    side waits."""
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                send_back(name, [job_id])
            except Exception as error:  # the work goes on; its answer is what counts
                logger.warning("hub job %s: no heartbeat (%s)", job_id, type(error).__name__)

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _cancel_check(job_key):
    """Raises when the cancel flag of the job is set."""
    flag = jobs.CancelFlag(redis_client())

    def check():
        try:
            cancelled = flag.is_set(job_key)
        except redis.RedisError as error:  # the work goes on; Django still records the job as cancelled
            logger.warning("hub job: cancel flag not read (%s)", type(error).__name__)
            return
        if cancelled:
            raise viewer.Failure("cancelled")

    return check


def _answer(name, spec, work, reply, keep=False):
    """Run `work(http, spec)` and send `reply` with what it returns, or `job_failed`. With `keep`, the answer is
    remembered and repeated when the same job is handed out again."""
    contract.validate(name, [spec])
    job_id, key = spec["job_id"], ANSWER_KEY.format(job_key=spec["job_key"])
    if keep:
        kept = redis_client().get(key)
        if kept:
            send_back(*json.loads(kept))
            return
    send_back("hub.tasks.heartbeat", [job_id])
    try:
        http = new_http()
        try:
            http.check = _cancel_check(spec["job_key"])
            with heartbeats(job_id):
                result = work(http, spec)
        finally:
            http.close()
        answer = [reply, [job_id, result]]
        send_back(*answer)
    except Exception as error:  # SoftTimeLimitExceeded is one too
        code = _code(error)
        # only the kind of an unforeseen error: its text can quote what was read
        logger.warning("hub job %s failed: %s (%s)", job_id, code, type(error).__name__)
        answer = ["hub.tasks.job_failed", [job_id, code, viewer.MESSAGES[code]]]
        send_back(*answer)
    if keep:
        redis_client().set(key, json.dumps(answer), ex=ANSWER_SECONDS)


def _inspect(http, spec):
    found = viewer.inspect(http, spec)
    if not found["viewer"]:  # its data files can be read instead
        found["files"], truncated = files.listing(http, spec["repo_id"], found["revision_sha"])
        if truncated:
            found["files_truncated"] = True
    return found


def _fetch(http, spec):
    kind = files.FileFetch if "files" in spec else fetch.Fetch
    return kind(http, spec, new_job_dirs(), send_back).run()


@app.task(name="hubio.inspect")
def inspect(spec):
    _answer("hubio.inspect", spec, _inspect, "hub.tasks.inspect_ready")


@app.task(name="hubio.preview")
def preview(spec):
    _answer("hubio.preview", spec, viewer.preview, "hub.tasks.preview_ready")


@app.task(name="hubio.fetch")
def fetch_rows(spec):
    _answer("hubio.fetch", spec, _fetch, "hub.tasks.fetch_finished", keep=True)


@app.task(name="hubio.push")
def push(spec):
    contract.validate("hubio.push", [spec])
    job_id = spec["job_id"]
    send_back("hub.tasks.export_heartbeat", [job_id])
    try:
        with heartbeats(job_id, "hub.tasks.export_heartbeat"):
            result = export.push(spec, new_job_dirs())
        answer = ["hub.tasks.export_pushed", [job_id, result]]
    except Exception as error:  # SoftTimeLimitExceeded is one too
        code, on_hub = export.failure(error)
        # only the kind of the error: its text can quote what was read or sent
        logger.warning("hub export %s failed: %s (%s)", job_id, code, type(error).__name__)
        answer = ["hub.tasks.export_failed", [job_id, spec["attempt"], code, on_hub]]
    send_back(*answer)


def redelivered(task):
    """Whether the broker hands the message of `task` out again (its Redis transport marks what it restores)."""
    return bool((task.request.delivery_info or {}).get("redelivered"))


@app.task(name="hubio.set_visibility", bind=True)
def set_visibility(self, spec):
    contract.validate("hubio.set_visibility", [spec])
    publication_id = spec["publication_id"]
    journal = publish.Journal(redis_client(), publication_id)
    try:
        publish.set_visibility(spec, new_anonymous_http, journal, redelivered(self))
        answer = ["hub.tasks.visibility_changed", [publication_id]]
    except publish.PublishFailed as failed:
        logger.warning("hub publication %s failed: %s", publication_id, failed.code)
        answer = ["hub.tasks.visibility_failed", [publication_id, failed.code, failed.may_be_public]]
    send_back(*answer)
    # only now: until there is an answer, a message delivered again has to know that a change had begun
    journal.clear()
