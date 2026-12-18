# What hub-io would import at start-up: Celery, the Hub client, requests, and (eagerly) pyarrow.parquet.
from celery import Celery
import huggingface_hub  # noqa
import requests  # noqa
import pyarrow  # noqa
import pyarrow.parquet  # noqa

app = Celery("hubio", broker="redis://p02redis:6379/0")
app.conf.update(
    task_acks_late=True, worker_concurrency=1, broker_connection_retry_on_startup=True
)


@app.task
def ping():
    return "pong"
