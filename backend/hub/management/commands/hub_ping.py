import time

import redis
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from hub import contract
from shoonya_backend.celery import celery_app


class Command(BaseCommand):
    help = "Ask hub-io for a heartbeat over the broker (docs/DEPLOY_LINODE.md, \"hub-io\")."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=10, help="seconds to wait (default 10)")

    def handle(self, *args, **options):
        timeout = options["timeout"]
        timeout = int(timeout) if timeout == int(timeout) else timeout
        key = contract.REDIS_KEYS["heartbeat"]
        client = redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_connect_timeout=5, socket_timeout=5)
        try:
            client.delete(key)  # an earlier heartbeat lives for a minute and is not an answer to this ping
            start = time.monotonic()
            # expires: with hub-io switched off the ping must not wait in Redis until somebody switches it on
            celery_app.send_task(
                "hubio.ping", args=[], queue=contract.QUEUES["to_hubio"], expires=timeout, ignore_result=True
            )
            while not client.exists(key):
                if time.monotonic() - start >= timeout:
                    raise CommandError(
                        f"no answer in {timeout} s. Is hub-io switched on and healthy? A running job also delays the answer."
                    )
                time.sleep(0.05)
        except redis.RedisError as error:
            raise CommandError(f"cannot talk to Redis: {type(error).__name__}")
        self.stdout.write(f"hub-io answered in {round((time.monotonic() - start) * 1000)} ms")
