# Same, with pyarrow imported only inside the Parquet task (spec C.2: "pyarrow is imported only for Parquet work").
from celery import Celery
import huggingface_hub  # noqa
import requests  # noqa

app = Celery("hubio", broker="redis://p02redis:6379/0")
app.conf.update(
    task_acks_late=True, worker_concurrency=1, broker_connection_retry_on_startup=True
)


@app.task
def ping():
    return "pong"
