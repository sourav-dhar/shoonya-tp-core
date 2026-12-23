"""The real hub-io worker with only Hugging Face made up, for the round trip test (`scripts/ci/hub_roundtrip.sh`):

    docker compose -f docker-compose-test.yml run -d hubio python tests/fake_hub_worker.py

A dataset without a viewer (`fake/rawfiles`) is there too: two data files, one of them gzipped, downloaded through a
redirect to a made-up CDN.

A push goes to made-up repositories (`fake_hub_repos.py`) through the real `huggingface_hub`; the write token it
expects is the one in `HUB_WRITE_TOKEN`, a made-up one.

Everything else is what runs on the server: the Celery app and its tasks, the egress guard, the job volume and hub-io's
Redis. The guard's name resolver is made up too, so nothing has to resolve. Every `/rows` call is printed.

`FAKE_HANG_AT=<offset>`: the first call at or after that row never returns (the test then kills the worker).
"""

import gzip
import io
import json
import os
import sys
import time
from pathlib import Path

import httpx2
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hubio import egress, fetch, tasks  # noqa: E402
from hubio.app import app  # noqa: E402
from hubio.egress import HubHttp  # noqa: E402

from fake_hf import CDN, FILES_REPO, FakeFiles, FakeHf, value  # noqa: E402
from fake_hub_repos import FakeHubRepos  # noqa: E402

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


def jsonl(start, count):
    return "".join(
        json.dumps({"id": f"raw-{n}", "translation": {"trp": f"raw row {n}", "en": f"english {n}"}}) + "\n"
        for n in range(start, start + count)
    ).encode()


def parquet(start, count):
    out = io.BytesIO()
    table = pa.table({
        "id": [f"raw-{n}" for n in range(start, start + count)],
        "translation": [{"trp": f"raw row {n}", "en": f"english {n}"} for n in range(start, start + count)],
    })
    pq.write_table(table, out, row_group_size=40)
    return out.getvalue()


RAW_FILES = {
    "data/first.jsonl": jsonl(0, 700),
    "data/second.csv.gz": gzip.compress(
        ("id,translation_trp,translation_en\n" + "".join(f'raw-{n},"raw row, {n}",english {n}\n'
                                                          for n in range(700, 800))).encode()
    ),
    "data/third.parquet": parquet(800, 100),
}


def new_http():
    viewed = FakeHf(num_rows=NUM_ROWS, row=row, features=FEATURES, on_rows=on_rows)
    raw = FakeFiles(RAW_FILES)

    def handle(request):
        repo = request.url.params.get("dataset", request.url.path)
        return (raw if request.url.host == CDN or FILES_REPO in repo else viewed).handle(request)

    return HubHttp(transport=httpx2.MockTransport(handle), resolve=lambda host: ["1.1.1.1"])


tasks.new_http = new_http
# the library's calls, which only a push makes
repos = FakeHubRepos(os.environ.get("HUB_WRITE_TOKEN"))
egress.install_guard(transport=repos.transport, resolve=lambda host: ["1.1.1.1"])
# the made-up viewer has no rate limit; still slow enough for a cancel to arrive between two calls
fetch.PACE_SECONDS = float(os.environ.get("FAKE_PACE_SECONDS", "0.5"))

app.worker_main(["worker", "--queues=hubio", "--concurrency=1", "--loglevel=info", "--without-heartbeat"])
