"""What Django says to hub-io, all of it over hub-io's own Redis: task messages and the keys both sides know."""

import redis
from django.conf import settings

from hub import contract
from hub.worker import MAINTENANCE, HubOff, app

#: a request must not hang when the broker is down (without these a silent address holds a web worker for over a minute)
TIMEOUTS = {"socket_connect_timeout": 2, "socket_timeout": 5}
PUBLISH_RETRY = {"max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1}


def redis_client():
    """hub-io's Redis, for the heartbeat and the cancel flag (contract.REDIS_KEYS)."""
    if not settings.HUB_BROKER_URL:
        raise HubOff("HUB_BROKER_URL is not set")
    return redis.Redis.from_url(settings.HUB_BROKER_URL, **TIMEOUTS)


def send(name, args, **options):
    """Send a task to hub-io, after checking it against the contract."""
    if name not in contract.TO_HUBIO:
        raise contract.ContractError(f"{name!r} is not a task of hub-io")
    contract.validate(name, args)
    _publish(name, args, contract.QUEUES["to_hubio"], **options)


def send_to_worker(name):
    """Wake ``celery-hub`` for one of its own tasks, which take no arguments (``hub.worker.MAINTENANCE``)."""
    if name not in MAINTENANCE:
        raise contract.ContractError(f"{name!r} is not a task of the hub worker")
    _publish(name, [], contract.QUEUES["to_django"])


def _publish(name, args, queue, **options):
    # its own connection: the timeouts are for this message
    with app.connection_for_write(transport_options=TIMEOUTS) as connection:
        app.send_task(
            name,
            args=list(args),
            queue=queue,
            connection=connection,
            retry=True,
            retry_policy=PUBLISH_RETRY,
            ignore_result=True,
            **options,
        )
