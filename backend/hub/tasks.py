"""The tasks of the hub worker (hub/worker.py): the handlers of hub-io's messages, and the hub's periodic tasks.

Register them with `hub.worker.task("hub.tasks.<name>")`, never with `shared_task` or the platform's `celery_app.task`:
only this worker may run them. Its beat schedule is `beat_schedule` in hub/worker.py. None yet (card P4-1).
"""
