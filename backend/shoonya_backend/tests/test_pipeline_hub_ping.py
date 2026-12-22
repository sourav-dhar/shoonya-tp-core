"""`manage.py hub_ping`: asks hub-io for a heartbeat over hub-io's own Redis (card P4-0b). The send is patched or read back
here; the real round trip with a hub-io worker is a step of the backend-tests workflow."""

import json
from io import StringIO
from unittest import mock

import redis
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

KEY = "hubio:heartbeat"
SEND = "hub.broker.send"


class HubPingTests(SimpleTestCase):
    def setUp(self):
        # a database of hubredis no worker listens on: a hub-io started on this test stack must not answer these pings
        aside = self.settings(HUB_BROKER_URL=settings.HUB_BROKER_URL + "/15")
        aside.enable()
        self.addCleanup(aside.disable)
        self.redis = redis.Redis.from_url(settings.HUB_BROKER_URL)
        self.platform = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        for client in (self.redis, self.platform):
            client.delete(KEY, "hubio")
            self.addCleanup(client.delete, KEY, "hubio")

    def ping(self, *args):
        out = StringIO()
        call_command("hub_ping", *args, stdout=out)
        return out.getvalue()

    def test_the_ping_goes_to_hubios_queue_on_hubios_redis_and_nowhere_else(self):
        with self.assertRaises(CommandError):
            self.ping("--timeout", "1")
        self.assertEqual(self.platform.llen("hubio"), 0)
        (message,) = self.redis.lrange("hubio", 0, -1)
        headers = json.loads(message)["headers"]
        self.assertEqual(headers["task"], "hubio.ping")
        self.assertIsNotNone(headers["expires"])

    def test_it_reports_the_answer(self):
        def answer(*args, **options):
            self.redis.set(KEY, "1", ex=60)

        with mock.patch(SEND, side_effect=answer) as send:
            out = self.ping()
        self.assertRegex(out, r"^hub-io answered in \d+ ms\n$")
        send.assert_called_once_with("hubio.ping", [], expires=10)

    def test_an_old_heartbeat_is_not_an_answer(self):
        self.redis.set(KEY, "1", ex=60)
        with mock.patch(SEND), self.assertRaisesRegex(CommandError, "no answer in 0.3 s"):
            self.ping("--timeout", "0.3")

    def test_a_ping_nobody_took_expires(self):
        with mock.patch(SEND) as send, self.assertRaises(CommandError):
            self.ping("--timeout", "0.3")
        self.assertEqual(send.call_args[1]["expires"], 0.3)

    def test_a_broker_that_is_down_is_an_error_not_a_traceback(self):
        with self.settings(HUB_BROKER_URL="redis://127.0.0.1:1"):
            with self.assertRaisesRegex(CommandError, "Redis"):
                self.ping("--timeout", "0.3")

    def test_hub_io_switched_off_is_said_in_words(self):
        with self.settings(HUB_BROKER_URL=""):
            with self.assertRaisesRegex(CommandError, "switched off"):
                self.ping()


class SendTests(SimpleTestCase):
    def test_only_a_message_of_the_contract_is_sent(self):
        from hub import broker, contract

        for name, args in (("send_mail_task", []), ("hub.tasks.heartbeat", [1]), ("hubio.ping", [1])):
            with self.subTest(name=name, args=args), self.assertRaises(contract.ContractError):
                broker.send(name, args)
