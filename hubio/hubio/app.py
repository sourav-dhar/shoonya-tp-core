"""The Celery worker of hub-io: queue `hubio`, one job at a time, no result backend (the project's result backend is
the Django database, which this container cannot reach). It answers by sending named tasks to the Django queue."""

import os

from celery import Celery

from hubio import contract

# above the longest job (2 hours, the soft limit of an import)
VISIBILITY_TIMEOUT = 3 * 3600


def broker_url(environ):
    return environ.get("CELERY_BROKER_URL", "redis://redis:6379")


app = Celery("hubio", include=["hubio.tasks"])
app.conf.update(
    broker_url=broker_url(os.environ),
    broker_connection_retry_on_startup=True,
    # With acks_late an unfinished job stays "unacknowledged"; the Redis transport would hand it out again after one
    # hour, and any worker on the same Redis restores what it finds under the shared key names. Own names, longer time.
    broker_transport_options={
        "visibility_timeout": VISIBILITY_TIMEOUT,
        "unacked_key": "hubio_unacked",
        "unacked_index_key": "hubio_unacked_index",
        "unacked_mutex_key": "hubio_unacked_mutex",
    },
    task_default_queue=contract.QUEUES["to_hubio"],
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=1,
    task_ignore_result=True,
    result_backend=None,
    accept_content=["json"],
    task_serializer="json",
)


def send_back(name, args):
    """Send a named task to the Django worker, after checking it against the contract."""
    if name not in contract.TO_DJANGO:
        raise contract.ContractError(f"{name!r} is not a task of the Django side")
    contract.validate(name, args)
    app.send_task(name, args=list(args), queue=contract.QUEUES["to_django"])
