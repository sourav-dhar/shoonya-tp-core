"""The tasks of the hub worker (hub/worker.py): the handlers of hub-io's messages, and the hub's periodic tasks.

Register them with `hub.worker.task("hub.tasks.<name>")`, never with `shared_task` or the platform's `celery_app.task`:
only this worker may run them. Its beat schedule is `beat_schedule` in hub/worker.py.
"""

from hub import export_jobs, results, worker


@worker.task("hub.tasks.inspect_ready")
def inspect_ready(job_id, inspect):
    results.save_inspect(job_id, inspect)


@worker.task("hub.tasks.preview_ready")
def preview_ready(job_id, preview):
    results.save_preview(job_id, preview)


@worker.task("hub.tasks.build_exports")
def build_exports():
    export_jobs.run_next()
