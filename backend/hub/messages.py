"""What Django tells hub-io: a task message with ids and a small spec, and the cancel flag. Never a token, an
address or anything about a user (``hub-contract.json``)."""

import redis
from django.conf import settings

from shoonya_backend.celery import celery_app

from . import contract
from .models import HubImportJob

TASKS = {
    HubImportJob.INSPECT: "hubio.inspect",
    HubImportJob.PREVIEW: "hubio.preview",
    HubImportJob.IMPORT: "hubio.fetch",
}
#: the options of an import that hub-io needs; the others are Django's
FETCH_OPTIONS = ("row_cap", "mode", "seed", "block_size", "filters")
FETCH_MAPPING = ("columns", "text_column", "external_id_column")
#: longer than any job may wait and run
CANCEL_FLAG_SECONDS = 7 * 24 * 3600
#: a request must not hang when the broker is down (without these a silent address held a web worker for 75 seconds)
BROKER_TIMEOUTS = {"socket_connect_timeout": 2, "socket_timeout": 5}
PUBLISH_RETRY = {
    "max_retries": 2,
    "interval_start": 0,
    "interval_step": 0.5,
    "interval_max": 1,
}


def spec_for(job):
    spec = {"job_id": job.pk, "job_key": job.job_key, "repo_id": job.repo_id}
    if job.kind == HubImportJob.INSPECT:
        if job.revision_requested:
            spec["revision"] = job.revision_requested
        return spec
    spec.update(revision_sha=job.revision_sha, config=job.config, split=job.split)
    if job.kind == HubImportJob.IMPORT:
        spec["mapping"] = {
            key: job.mapping_json[key]
            for key in FETCH_MAPPING
            if key in job.mapping_json
        }
        spec["options"] = {key: job.options_json[key] for key in FETCH_OPTIONS}
    return spec


def send(job):
    name, args = TASKS[job.kind], [spec_for(job)]
    contract.validate(name, args)
    # its own connection: the timeouts are for this request, not for every task of the platform
    with celery_app.connection_for_write(
        transport_options=BROKER_TIMEOUTS
    ) as connection:
        celery_app.send_task(
            name,
            args=args,
            queue=contract.QUEUES["to_hubio"],
            connection=connection,
            retry=True,
            retry_policy=PUBLISH_RETRY,
            ignore_result=True,
        )


def redis_client():
    # the broker's Redis: the one hub-io reads
    return redis.Redis.from_url(
        settings.CELERY_BROKER_URL, socket_timeout=2, socket_connect_timeout=2
    )


def set_cancel_flag(job):
    key = contract.REDIS_KEYS["cancel"].format(job_key=job.job_key)
    redis_client().set(key, "1", ex=CANCEL_FLAG_SECONDS)
