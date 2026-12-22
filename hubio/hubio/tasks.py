"""Tasks hub-io runs. Only `ping` so far; inspect, preview and fetch come with card P4-2."""

import time

import redis

from hubio import contract
from hubio.app import app


def redis_client():
    return redis.Redis.from_url(app.conf.broker_url)


@app.task(name="hubio.ping")
def ping():
    contract.validate("hubio.ping", [])
    redis_client().set(contract.REDIS_KEYS["heartbeat"], str(time.time()), ex=contract.HEARTBEAT_TTL)
