"""``celery-hub`` stays up when hub-io's Redis restarts (real import test, defect 7).

kombu 5.2.4 runs the callbacks its event loop has before every wait straight off the set that holds them. A Redis
connection that is dropped inside one of them takes that callback out of the set; when the callback then returns
normally (redis-py has connected again), the walk raises "Set changed size during iteration" and the worker ends.
"""
import os
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from kombu import Connection
from kombu.asynchronous import Hub

from hub.worker import app


class ReconnectInTheLoop(SimpleTestCase):
    def test_a_connection_lost_while_the_loop_prepares_to_wait_does_not_end_the_worker(self):
        hub = Hub()
        self.addCleanup(hub.close)
        worker = SimpleNamespace(hub=hub)
        for step in app.steps["worker"]:  # what the worker adds to Celery's own start
            step(worker).create(worker)

        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        os.write(write, b"x")  # the loop's wait returns at once

        connection = Connection("redis://redis.invalid")  # never opened
        transport = connection.transport
        transport.on_readable = mock.Mock()
        cycle = transport.cycle
        cycle._fd_to_chan[read] = (None, "BRPOP")  # something is being waited for
        calls = []

        def on_poll_start():
            calls.append(1)
            # what redis-py does with a dead connection before it connects again and carries on
            cycle._on_connection_disconnect(SimpleNamespace(_sock=None))

        cycle.on_poll_start = on_poll_start
        transport.register_with_event_loop(SimpleNamespace(client=connection), hub)

        next(hub.loop)

        self.assertEqual(calls, [1])
        self.assertEqual(len(hub.on_tick), 0)  # kombu took the callback out, as before

    def test_a_worker_without_an_event_loop_is_left_alone(self):
        worker = SimpleNamespace(hub=None)
        for step in app.steps["worker"]:
            step(worker).create(worker)
        self.assertIsNone(worker.hub)
