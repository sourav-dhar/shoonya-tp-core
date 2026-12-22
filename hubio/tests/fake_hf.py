"""A made-up Hugging Face: the Hub API's repository information and the dataset viewer's `/splits`, `/size` and
`/rows`, as a transport for httpx2. Used by the tests of `hubio.fetch` and by the worker of the round trip test
(`fake_hub_worker.py`), so it must not import `conftest` (which blocks the network on import)."""

import json

import httpx2

REPO = "fake/kokborok"
SHA = "c" * 40
CONFIG = "trp_Latn"
SPLIT = "train"


def value(dtype):
    return {"dtype": dtype, "_type": "Value"}


FEATURES = [
    {"name": "id", "type": value("string")},
    {"name": "text", "type": value("string")},
    {"name": "url", "type": value("string")},
    {"name": "language_score", "type": value("float64")},
]


def default_row(index):
    """Row `index` of the made-up split. `language_score` is 0.9 for every tenth row and below it for the others."""
    return {
        "id": f"doc-{index}",
        "text": f"row {index} " + " ".join(f"w{index}-{n * 7919 % 997}" for n in range(12)),
        "url": f"https://example.org/{index}",
        "language_score": (index % 10) / 10,
    }


def answer(body, status=200, revision=SHA):
    headers = {"content-type": "application/json"}
    if revision:
        headers["x-revision"] = revision
    return httpx2.Response(status, headers=headers, content=json.dumps(body).encode())


class FakeHf:
    """`row(index)` gives a row; `on_rows(offset, length)` may answer a `/rows` call itself (or raise)."""

    def __init__(
        self, num_rows=222, row=default_row, features=None, sha=SHA, partial=False, estimated=None, gated=False,
        on_rows=None, cut_elsewhere=None,
    ):
        self.num_rows, self.row, self.sha = num_rows, row, sha
        self.features = features or FEATURES
        self.partial, self.estimated, self.gated = partial, estimated, gated
        #: the estimated rows of another split of the config that the viewer reads only in part
        self.cut_elsewhere = cut_elsewhere
        self.on_rows = on_rows
        #: the path of every request, and (offset, length) of every `/rows` call
        self.paths, self.calls = [], []
        self.transport = httpx2.MockTransport(self.handle)

    def handle(self, request):
        path = request.url.path
        self.paths.append(path)
        if path.startswith("/api/datasets/"):
            return answer(
                {
                    "sha": self.sha,
                    "private": False,
                    "gated": "auto" if self.gated else False,
                    "cardData": {"license": "odc-by"},
                },
                revision=None,
            )
        if self.gated:
            return answer({"error": "The dataset does not exist, or is not accessible"}, 401, revision=None)
        if path == "/splits":
            listed = [{"dataset": REPO, "config": CONFIG, "split": SPLIT}]
            return answer({"splits": listed, "pending": [], "failed": []}, revision=self.sha)
        if path == "/size":
            entry = {"dataset": REPO, "config": CONFIG, "split": SPLIT, "num_rows": self.num_rows}
            entry["estimated_num_rows"] = self.estimated
            listed, partial = [entry], self.partial
            if self.cut_elsewhere:
                listed.append(dict(entry, split="other", num_rows=10, estimated_num_rows=self.cut_elsewhere))
                partial = True  # the viewer says it of the whole answer
            return answer({"size": {"splits": listed}, "partial": partial}, revision=self.sha)
        assert path == "/rows", path
        query = request.url.params
        offset, length = int(query["offset"]), int(query["length"])
        assert 1 <= length <= 100, length
        self.calls.append((offset, length))
        if self.on_rows:
            made = self.on_rows(offset, length)
            if made is not None:
                return made
        rows = [
            {"row_idx": index, "row": self.row(index), "truncated_cells": []}
            for index in range(offset, min(offset + length, self.num_rows))
        ]
        features = [dict(entry, feature_idx=number) for number, entry in enumerate(self.features)]
        return answer(
            {"features": features, "rows": rows, "num_rows_total": self.num_rows, "partial": self.partial},
            revision=self.sha,
        )
