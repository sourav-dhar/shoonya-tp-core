"""The link to hub-io has its own Redis (HUB_BROKER_URL) and its own, minimal Celery app (hub/worker.py).

hub-io handles untrusted files with a modern library stack; it is treated as possibly taken over. What it can write into
its Redis must therefore never start anything but the handlers of the contract's messages, with arguments the contract
allows, and nothing of the platform's broker may be in its reach.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import redis
from celery import Celery, shared_task
from django.conf import settings
from django.test import SimpleTestCase
from kombu import Connection

from hub import contract, worker

BACKEND = Path(__file__).resolve().parents[2]
MAINTENANCE = {
    "hub.tasks.reap_stale_jobs",
    "hub.tasks.cleanup_job_dirs",
    "hub.tasks.build_exports",
    "hub.tasks.push_exports",
    "hub.tasks.publish_exports",
}


class BrokerTests(SimpleTestCase):
    def test_the_hub_app_connects_to_its_own_redis_although_the_environment_names_the_platforms(self):
        # Celery prefers the variable CELERY_BROKER_URL to any configuration of any app
        self.assertEqual(os.environ["CELERY_BROKER_URL"], "redis://redis:6379")
        for connection in (
            worker.app.connection_for_read(),
            worker.app.connection_for_write(),
            worker.app.connection(),
        ):
            self.assertEqual(connection.hostname, "hubredis")
        with worker.app.pool.acquire(block=True) as pooled:
            self.assertEqual(pooled.hostname, "hubredis")

    def test_without_a_hub_redis_there_is_no_fallback_to_another_broker(self):
        with self.settings(HUB_BROKER_URL=""):
            with self.assertRaisesRegex(worker.HubOff, "HUB_BROKER_URL"):
                worker.create_app().connection_for_write()

    def test_the_worker_accepts_json_only_and_no_remote_control(self):
        conf = worker.app.conf
        self.assertEqual(list(conf.accept_content), ["json"])
        self.assertFalse(conf.worker_enable_remote_control)
        self.assertTrue(conf.task_ignore_result)
        self.assertEqual(conf.task_default_queue, contract.QUEUES["to_django"])


class RegistryTests(SimpleTestCase):
    def test_only_the_names_of_the_contract_and_the_two_maintenance_tasks_can_register(self):
        import projects.tasks  # noqa: F401  (shared tasks of the platform register on every app)
        import shoonya_backend.tasks  # noqa: F401
        import users.tasks  # noqa: F401

        app = worker.create_app()
        app.loader.import_default_modules()
        app.finalize()

        @shared_task(name="hub_test.a_shared_task_of_the_platform")
        def late():
            pass

        def send_mail():
            pass

        app.task(name="send_mail_task", shared=False)(send_mail)
        self.assertEqual(set(app.tasks) - set(contract.TO_DJANGO) - MAINTENANCE, set())
        self.assertEqual(set(worker.app.tasks) - set(contract.TO_DJANGO) - MAINTENANCE, set())

    def test_the_decorator_refuses_another_name(self):
        for name in ("send_mail_task", "hub.tasks.unknown", "hubio.ping"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                worker.task(name)

    def test_a_handler_is_not_a_task_of_the_platform_app(self):
        from shoonya_backend.celery import celery_app

        def handler(job_id):
            pass

        app = worker.create_app()
        app.task(name="hub.tasks.heartbeat", shared=worker.SHARED)(handler)
        self.assertFalse(worker.SHARED)
        celery_app.finalize()
        for name in contract.TO_DJANGO:
            self.assertNotIn(name, celery_app.tasks)

    def test_every_task_gets_only_what_the_contract_allows(self):
        app = worker.create_app()
        seen = []
        def beat(job_id):
            seen.append(job_id)

        def clean():
            seen.append("cleanup")

        app.task(name="hub.tasks.heartbeat", shared=False)(beat)
        app.task(name="hub.tasks.cleanup_job_dirs", shared=False)(clean)
        heartbeat, cleanup = app.tasks["hub.tasks.heartbeat"], app.tasks["hub.tasks.cleanup_job_dirs"]
        heartbeat(7)
        cleanup()
        for task, args, kwargs in [
            (heartbeat, ["7"], {}),
            (heartbeat, [], {}),
            (heartbeat, [7, 8], {}),
            (heartbeat, [], {"job_id": 7}),
            (cleanup, ["/"], {}),
        ]:
            with self.subTest(task=task.name, args=args, kwargs=kwargs), self.assertRaises(contract.ContractError):
                task(*args, **kwargs)
        self.assertEqual(seen, [7, "cleanup"])


WORKER = """
import django, sys
django.setup()
from hub import worker
app = worker.create_app()
def heartbeat(job_id):
    sys.__stdout__.write(f"HANDLED {job_id}\\n")  # print would go through the worker's log
    sys.__stdout__.flush()
app.task(name="hub.tasks.heartbeat", shared=False)(heartbeat)
app.worker_main(["worker", "--pool=solo", "--without-gossip", "--without-mingle", "--without-heartbeat", "--loglevel=info"])
"""


class RealWorkerTests(SimpleTestCase):
    """A worker of the hub app on the test stack's hubredis, fed as a taken-over hub-io could feed it."""

    def setUp(self):
        self.hub = redis.Redis.from_url(settings.HUB_BROKER_URL)
        self.platform = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        self.hub.delete("default", "unacked", "unacked_index")

    def test_nothing_but_a_valid_message_of_the_contract_runs(self):
        before = self.platform.llen("default")
        attacker = Celery("attacker")
        heartbeat = "hub.tasks.heartbeat"
        with Connection(settings.HUB_BROKER_URL) as connection:

            def send(name, args, **options):
                attacker.send_task(name, args=args, queue="default", connection=connection, ignore_result=True, **options)

            send("send_mail_task", [])
            send("celery.backend_cleanup", [])
            send("hub.tasks.unknown", [1])
            send(heartbeat, ["6"])
            send(heartbeat, [5], serializer="pickle")
            send(heartbeat, [3], link=attacker.signature("send_mail_task", queue="default"))
            send(heartbeat, [7])

        process = subprocess.Popen(
            [sys.executable, "-c", WORKER], cwd=BACKEND, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        output = []
        reader = threading.Thread(target=lambda: output.extend(iter(process.stdout.readline, "")), daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + 60
            # "send_mail_task" appears twice: sent directly, and as the callback of message 3
            while time.monotonic() < deadline and process.poll() is None:
                text = "".join(output)
                if "HANDLED 7" in text and text.count("unregistered task of type 'send_mail_task'") == 2:
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            process.wait(timeout=30)
            reader.join(timeout=10)
        text = "".join(output)
        handled = [line.split()[1] for line in text.splitlines() if line.startswith("HANDLED ")]
        self.assertEqual(handled, ["3", "7"], text)
        self.assertEqual(text.count("unregistered task of type 'send_mail_task'"), 2, text)
        self.assertIn("unregistered task of type 'celery.backend_cleanup'", text)
        self.assertIn("unregistered task of type 'hub.tasks.unknown'", text)
        self.assertIn("ContractError", text)
        self.assertIn("ContentDisallowed", text)
        self.assertNotIn("redis://redis:", text)
        self.assertEqual(self.platform.llen("default"), before, "something reached the platform's queue")


class HubRedisTests(SimpleTestCase):
    def test_a_password_is_needed_and_the_server_cannot_be_reconfigured_over_the_link(self):
        with self.assertRaises(redis.AuthenticationError):
            redis.Redis(host="hubredis").ping()
        client = redis.Redis.from_url(settings.HUB_BROKER_URL)
        self.assertTrue(client.ping())
        for command in (
            ("CONFIG", "GET", "*"),
            ("REPLICAOF", "redis", "6379"),
            ("MIGRATE", "redis", "6379", "key", "0", "100"),
            ("MODULE", "LIST"),
            ("ACL", "LIST"),
            ("FLUSHALL",),
            ("SHUTDOWN",),
        ):
            with self.subTest(command=command[0]), self.assertRaises(redis.exceptions.NoPermissionError):
                client.execute_command(*command)
