"""The Django end of the link to hub-io: a Celery app of its own, on a Redis of its own (HUB_BROKER_URL, the service
`hubredis`), run by the service `celery-hub` as `celery -A hub.worker worker -B`.

hub-io is treated as possibly taken over: whatever it writes into its Redis must not start anything of the platform.
So this app
- knows only the names of the contract's messages to Django and the two maintenance tasks below; nothing else can
  register on it, neither the platform's shared tasks nor Celery's own;
- checks the arguments of every task against the contract before the task runs;
- accepts JSON only, keeps no results and takes no remote control;
- never connects anywhere but HUB_BROKER_URL.
The platform's app (shoonya_backend.celery) and its Redis are not reachable from hub-io at all. A handler that needs a
platform task sends it with `shoonya_backend.celery.celery_app.send_task`, never with `.delay` of a shared task (in this
worker that would not reach the platform).
"""

import os

from celery import Celery, Task
from celery.schedules import crontab
from django.conf import settings

from hub import contract

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "shoonya_backend.settings")

# Tasks of this app that are not messages of hub-io, all without arguments: its own beat schedule sends them, and the
# web app sends build_exports, push_exports and publish_exports to have what is waiting done at once. (hub-io could send
# them too, so they must stay harmless to run at any time: what they do is in the database.)
MAINTENANCE = frozenset(
    {
        "hub.tasks.reap_stale_jobs",
        "hub.tasks.cleanup_job_dirs",
        "hub.tasks.build_exports",
        "hub.tasks.push_exports",
        "hub.tasks.publish_exports",
    }
)
ALLOWED = frozenset(contract.TO_DJANGO) | MAINTENANCE
# never True: a shared task would register on the platform's app as well
SHARED = False


class HubOff(RuntimeError):
    """There is no HUB_BROKER_URL."""


class ContractTask(Task):
    def __call__(self, *args, **kwargs):
        if kwargs:
            raise contract.ContractError(f"{self.name} takes no keyword arguments")
        if self.name in contract.TO_DJANGO:
            contract.validate(self.name, list(args))
        elif args:
            raise contract.ContractError(f"{self.name} takes no arguments")
        return super().__call__(*args)


class HubCelery(Celery):
    def _task_from_fun(self, fun, name=None, **options):
        # every way of registering a function ends here, also the shared tasks of modules imported later
        if name in ALLOWED:
            return super()._task_from_fun(fun, name=name, **options)
        return None

    def register_task(self, task, **options):
        raise TypeError("the hub app takes no class based tasks")

    def _connection(self, url, *args, **kwargs):
        # Not the configuration: Celery prefers the variable CELERY_BROKER_URL, which names the platform's Redis, to
        # any configuration. Every connection of the app is made here.
        if not settings.HUB_BROKER_URL:
            raise HubOff("HUB_BROKER_URL is not set")
        return super()._connection(settings.HUB_BROKER_URL, *args, **kwargs)


def create_app():
    app = HubCelery("hub", set_as_current=False, include=["hub.tasks", "hub.import_tasks"], task_cls=ContractTask)
    app.conf.update(
        task_default_queue=contract.QUEUES["to_django"],
        task_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
        result_expires=None,  # else beat schedules Celery's clean-up of a result backend
        worker_enable_remote_control=False,
        worker_prefetch_multiplier=1,
        task_time_limit=30 * 60,
        broker_connection_retry_on_startup=True,
        timezone="Asia/Kolkata",
        # the periodic tasks of the hub (MAINTENANCE), run by the beat of the service celery-hub
        beat_schedule={
            "reap-stale-hub-jobs": {"task": "hub.tasks.reap_stale_jobs", "schedule": crontab(minute="*/10")},
            # in case the message that wakes the worker for an export was lost
            "build-queued-hub-exports": {"task": "hub.tasks.build_exports", "schedule": crontab(minute="*/5")},
            "send-waiting-hub-pushes": {"task": "hub.tasks.push_exports", "schedule": crontab(minute="*/5")},
            "send-waiting-hub-publications": {"task": "hub.tasks.publish_exports", "schedule": crontab(minute="*/5")},
            "cleanup-hub-job-folders": {
                "task": "hub.tasks.cleanup_job_dirs",
                "schedule": crontab(hour=3, minute=40),
            },
        },
    )
    return app


app = create_app()


def task(name, **options):
    """Register a task of the hub worker; `name` is a message of the contract to Django, or one of MAINTENANCE."""
    if name not in ALLOWED:
        raise ValueError(f"{name!r} is neither a message of hub-io's contract nor a maintenance task of the hub")
    return app.task(name=name, shared=SHARED, **options)
