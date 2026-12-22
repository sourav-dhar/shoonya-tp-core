"""The real hub-io worker with only Hugging Face made up, for the round trip test (`scripts/ci/hub_roundtrip.sh`):

    docker compose -f docker-compose-test.yml run -d hubio python tests/fake_hub_worker.py

Everything else is what runs on the server: the Celery app and its tasks, the egress guard, the job volume and hub-io's
Redis. The guard's name resolver is made up too, so nothing has to resolve. Every `/rows` call is printed.

`FAKE_HANG_AT=<offset>`: the first call at or after that row never returns (the test then kills the worker).
"""

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hubio import fetch, tasks  # noqa: E402
from hubio.app import app  # noqa: E402
from hubio.egress import HubHttp  # noqa: E402

from fake_hf import FakeHf, value  # noqa: E402

FEATURES = [
    {"name": "id", "type": value("string")},
    {"name": "translation", "type": {"_type": "Translation", "languages": ["en", "trp"]}},
    {"name": "kind", "type": {"_type": "ClassLabel", "names": ["bad", "good"]}},
    {"name": "language_score", "type": value("float64")},
]
NUM_ROWS = 1300


def row(index):
    text = " ".join(f"w{index}-{n * 7919 % 997}" for n in range(30))
    if index == 1:
        text = "<script>alert(1)</script> a\x00b\ud800c " + text
    return {
        "id": f"doc-{index}",
        "translation": {"en": f"english {index}", "trp": text},
        "kind": index % 2,
        "language_score": (index % 10) / 10,
    }


def on_rows(offset, length):
    print(f"fake viewer: rows offset={offset} length={length}", flush=True)
    hang_at = os.environ.get("FAKE_HANG_AT")
    if hang_at and offset >= int(hang_at):
        print("fake viewer: hanging", flush=True)
        time.sleep(3600)


def new_http():
    fake = FakeHf(num_rows=NUM_ROWS, row=row, features=FEATURES, on_rows=on_rows)
    return HubHttp(transport=fake.transport, resolve=lambda host: ["1.1.1.1"])


tasks.new_http = new_http
# the made-up viewer has no rate limit; still slow enough for a cancel to arrive between two calls
fetch.PACE_SECONDS = float(os.environ.get("FAKE_PACE_SECONDS", "0.5"))

app.worker_main(["worker", "--queues=hubio", "--concurrency=1", "--loglevel=info", "--without-heartbeat"])
