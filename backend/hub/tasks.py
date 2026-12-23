"""The tasks of the hub worker (hub/worker.py): the handlers of hub-io's messages, and the hub's periodic tasks.

Register them with `hub.worker.task("hub.tasks.<name>")`, never with `shared_task` or the platform's `celery_app.task`:
only this worker may run them. Its beat schedule is `beat_schedule` in hub/worker.py.
"""

from hub import export_jobs, export_publish, export_push, results, worker


@worker.task("hub.tasks.inspect_ready")
def inspect_ready(job_id, inspect):
    results.save_inspect(job_id, inspect)


@worker.task("hub.tasks.preview_ready")
def preview_ready(job_id, preview):
    results.save_preview(job_id, preview)


@worker.task("hub.tasks.build_exports")
def build_exports():
    export_jobs.run_next()


@worker.task("hub.tasks.push_exports")
def push_exports():
    export_push.send_next()


@worker.task("hub.tasks.export_heartbeat")
def export_heartbeat(job_id):
    export_push.heartbeat(job_id)


@worker.task("hub.tasks.export_pushed")
def export_pushed(job_id, result):
    export_push.pushed(job_id, result)


@worker.task("hub.tasks.export_failed")
def export_failed(job_id, attempt, code, on_hub):
    export_push.failed(job_id, attempt, code, on_hub)


@worker.task("hub.tasks.publish_exports")
def publish_exports():
    export_publish.send_next()


@worker.task("hub.tasks.visibility_changed")
def visibility_changed(publication_id):
    export_publish.changed(publication_id)


@worker.task("hub.tasks.visibility_failed")
def visibility_failed(publication_id, code, may_be_public):
    export_publish.failed(publication_id, code, may_be_public)
