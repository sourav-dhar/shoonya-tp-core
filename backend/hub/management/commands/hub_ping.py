import time

import redis
from django.core.management.base import BaseCommand, CommandError
from kombu.exceptions import OperationalError

from hub import broker, contract


class Command(BaseCommand):
    help = "Ask hub-io for a heartbeat over its Redis (docs/DEPLOY_LINODE.md, \"hub-io\")."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=10, help="seconds to wait (default 10)")

    def handle(self, *args, **options):
        timeout = options["timeout"]
        timeout = int(timeout) if timeout == int(timeout) else timeout
        key = contract.REDIS_KEYS["heartbeat"]
        try:
            client = broker.redis_client()
            client.delete(key)  # an earlier heartbeat lives for a minute and is not an answer to this ping
            start = time.monotonic()
            # expires: with hub-io down the ping must not wait in Redis until it comes back
            broker.send("hubio.ping", [], expires=timeout)
            while not client.exists(key):
                if time.monotonic() - start >= timeout:
                    raise CommandError(
                        f"no answer in {timeout} s. Is hub-io healthy? A running job also delays the answer."
                    )
                time.sleep(0.05)
        except broker.HubOff:
            raise CommandError("hub-io is switched off: HUB_BROKER_URL is not set")
        except (redis.RedisError, OperationalError) as error:
            raise CommandError(f"cannot talk to hub-io's Redis ({type(error).__name__}). Is hub-io switched on?")
        self.stdout.write(f"hub-io answered in {round((time.monotonic() - start) * 1000)} ms")
