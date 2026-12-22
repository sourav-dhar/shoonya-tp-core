"""Tasks hub-io runs: `ping`, `inspect` and `preview`; `fetch` comes with card P4-2b.

A job task answers with a heartbeat when it starts, then with its result or `hub.tasks.job_failed(job_id, code,
message)`. The message is one of `viewer.MESSAGES`: the text of an error never leaves this container.
"""

import logging
import time

import redis
from celery.exceptions import SoftTimeLimitExceeded

from hubio import contract, egress, viewer
from hubio.app import app, send_back

logger = logging.getLogger(__name__)


def redis_client():
    return redis.Redis.from_url(app.conf.broker_url)


def new_http():
    """No token: only public datasets can be read (card P4-4 adds the read token)."""
    return egress.HubHttp()


@app.task(name="hubio.ping")
def ping():
    contract.validate("hubio.ping", [])
    redis_client().set(contract.REDIS_KEYS["heartbeat"], str(time.time()), ex=contract.HEARTBEAT_TTL)


def _code(error):
    if isinstance(error, viewer.Failure):
        return error.code
    if isinstance(error, SoftTimeLimitExceeded):
        return "timeout"
    if isinstance(error, egress.ResponseTooLarge):
        return "too_large"
    if isinstance(error, egress.HubCallError):
        return "internal"
    if isinstance(error, egress.EgressError):
        return "network"
    return "internal"


def _answer(name, spec, work, reply):
    contract.validate(name, [spec])
    job_id = spec["job_id"]
    send_back("hub.tasks.heartbeat", [job_id])
    try:
        http = new_http()
        try:
            result = work(http, spec)
        finally:
            http.close()
        send_back(reply, [job_id, result])
    except Exception as error:  # SoftTimeLimitExceeded is one too
        code = _code(error)
        # only the kind of an unforeseen error: its text can quote what was read
        logger.warning("hub job %s failed: %s (%s)", job_id, code, type(error).__name__)
        send_back("hub.tasks.job_failed", [job_id, code, viewer.MESSAGES[code]])


@app.task(name="hubio.inspect")
def inspect(spec):
    _answer("hubio.inspect", spec, viewer.inspect, "hub.tasks.inspect_ready")


@app.task(name="hubio.preview")
def preview(spec):
    _answer("hubio.preview", spec, viewer.preview, "hub.tasks.preview_ready")
