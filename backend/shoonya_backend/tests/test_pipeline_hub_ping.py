"""`manage.py hub_ping`: asks hub-io for a heartbeat over the broker (card P4-0b). The send is patched here; the real
round trip with a hub-io worker is a step of the backend-tests workflow."""

from io import StringIO
from unittest import mock

import redis
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

KEY = "hubio:heartbeat"
SEND = "shoonya_backend.celery.celery_app.send_task"


class HubPingTests(SimpleTestCase):
    def setUp(self):
        self.redis = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        self.redis.delete(KEY)
        self.addCleanup(self.redis.delete, KEY)

    def ping(self, *args):
        out = StringIO()
        call_command("hub_ping", *args, stdout=out)
        return out.getvalue()

    def test_it_sends_the_ping_to_the_hubio_queue_and_reports_the_answer(self):
        def answer(*args, **options):
            self.redis.set(KEY, "1", ex=60)

        with mock.patch(SEND, side_effect=answer) as send:
            out = self.ping()
        self.assertRegex(out, r"^hub-io answered in \d+ ms\n$")
        send.assert_called_once_with(
            "hubio.ping", args=[], queue="hubio", expires=10, ignore_result=True
        )

    def test_an_old_heartbeat_is_not_an_answer(self):
        self.redis.set(KEY, "1", ex=60)
        with mock.patch(SEND), self.assertRaisesRegex(CommandError, "no answer in 0.3 s"):
            self.ping("--timeout", "0.3")

    def test_a_ping_nobody_took_expires(self):
        with mock.patch(SEND) as send, self.assertRaises(CommandError):
            self.ping("--timeout", "0.3")
        self.assertEqual(send.call_args.kwargs["expires"], 0.3)

    def test_a_broker_that_is_down_is_an_error_not_a_traceback(self):
        with self.settings(CELERY_BROKER_URL="redis://127.0.0.1:1"), mock.patch(SEND):
            with self.assertRaisesRegex(CommandError, "Redis"):
                self.ping("--timeout", "0.3")
