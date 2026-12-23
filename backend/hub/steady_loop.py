"""Keeps ``celery-hub`` up when hub-io's Redis restarts.

kombu 5.2.4 (the backend's pinned version) runs the callbacks its event loop has before every wait straight off the set
that holds them. A Redis connection that is dropped inside one of them takes that callback out of the set; when the
callback then returns normally (redis-py has connected again), the walk raises "Set changed size during iteration" and
the worker ends. Newer kombu walks a copy of the set (``Hub.create_loop``). This makes the set of this
worker's loop hand out a copy, to the same effect; it can go once the backend's kombu walks a copy itself.
"""

from celery import bootsteps


class _CopiedWhenWalked(set):
    def __iter__(self):
        return iter(list(set.__iter__(self)))


class SteadyLoop(bootsteps.Step):
    """Added to the worker of the hub app only (``hub.worker``)."""

    requires = ("celery.worker.components:Hub",)

    def create(self, worker):
        if worker.hub is not None:
            worker.hub.on_tick = _CopiedWhenWalked(worker.hub.on_tick)
