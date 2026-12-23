"""A made-up Hugging Face: the Hub API's repository information and the dataset viewer's `/splits`, `/size` and
`/rows`, and a repository of raw files (tree listing, `/resolve/`, the CDN), as transports for httpx2. Used by the
tests of `hubio.fetch` and `hubio.files` and by the worker of the round trip test (`fake_hub_worker.py`), so it must
not import `conftest` (which blocks the network on import)."""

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
        if path == "/is-valid":
            body = {"preview": True, "viewer": True, "search": True, "filter": True, "statistics": True}
            return answer(body, revision=self.sha)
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


FILES_REPO = "fake/rawfiles"
CDN = "us.aws.cdn.hf.co"


class FakeFiles:
    """A dataset the viewer cannot show: `files` maps a path to its bytes. `/resolve/` redirects to the CDN, as the Hub
    does. With `token`, everything but the tree listing wants that token (the tree of a gated repository is public);
    `private` wants it for the tree and the repository information too."""

    def __init__(
        self, files, sha=SHA, token=None, private=False, gated=False, page_size=1000, sizes=None, on_resolve=None,
        on_cdn=None, on_range=None,
    ):
        self.files, self.sha, self.token, self.private, self.gated = dict(files), sha, token, private, gated
        #: sizes the tree and `x-linked-size` claim, where they are not the true ones
        self.sizes = sizes or {}
        self.page_size, self.on_resolve, self.on_cdn = page_size, on_resolve, on_cdn
        #: every request, the paths `/resolve/` was asked for, and the files the CDN served
        self.requests, self.resolved, self.served = [], [], []
        #: (file, first byte, bytes) of every range the CDN served; `on_range` may answer one itself
        self.ranges, self.on_range = [], on_range
        self.transport = httpx2.MockTransport(self.handle)

    def _size(self, path):
        return self.sizes.get(path, len(self.files[path]))

    def _allowed(self, request):
        return not self.token or request.headers.get("authorization") == f"Bearer {self.token}"

    def handle(self, request):
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == CDN:
            name = list(self.files)[int(path.rsplit("/", 1)[1])]
            self.served.append(name)
            made = self.on_cdn(name) if self.on_cdn else None
            if made is not None:
                return made
            if "range" in request.headers:
                return self._range(name, request.headers["range"])
            return httpx2.Response(200, content=self.files[name])
        if host == "datasets-server.huggingface.co":
            if (self.private or self.gated) and not self._allowed(request):
                return answer({"error": "not accessible"}, 401, revision=None)
            return answer({"error": "The dataset viewer is not available for this dataset."}, 501, revision=None)
        if "/tree/" in path:
            if self.private and not self._allowed(request):
                return answer({"error": "Repository not found"}, 404, revision=None)
            return self._tree(request)
        if "/resolve/" in path:
            name = path.split(f"/resolve/{self.sha}/", 1)[1]
            self.resolved.append(name)
            if not self._allowed(request):
                return httpx2.Response(401, headers={"x-error-code": "GatedRepo"}, content=b"Access is restricted.")
            made = self.on_resolve(name) if self.on_resolve else None
            if made is not None:
                return made
            if name not in self.files:
                return httpx2.Response(404, content=b"Entry not found")
            number = list(self.files).index(name)
            return httpx2.Response(
                302,
                headers={
                    "location": f"https://{CDN}/blob/{number}?X-Amz-Signature=signed-address-secret",
                    "x-linked-size": str(self._size(name)),
                    "x-repo-commit": self.sha,
                },
                content=b"Found. Redirecting.",
            )
        if self.private and not self._allowed(request):
            return answer({"error": "Repository not found"}, 401, revision=None)
        return answer(
            {
                "sha": self.sha,
                "private": self.private,
                "gated": "auto" if self.gated else False,
                "cardData": {"license": "odc-by"},
            },
            revision=None,
        )

    def _range(self, name, asked):
        data = self.files[name]
        first, last = (int(part) for part in asked.removeprefix("bytes=").split("-"))
        assert 0 <= first <= last < len(data), asked
        self.ranges.append((name, first, last - first + 1))
        made = self.on_range(name, first, last - first + 1) if self.on_range else None
        if made is not None:
            return made
        headers = {"content-range": f"bytes {first}-{last}/{len(data)}"}
        return httpx2.Response(206, headers=headers, content=data[first : last + 1])

    def _tree(self, request):
        start = int(request.url.params.get("cursor", "0"))
        names = list(self.files)
        entries = [{"type": "directory", "path": "data", "size": 0, "oid": "0" * 40}] if not start else []
        entries += [
            {"type": "file", "path": name, "size": self._size(name), "oid": "1" * 40}
            for name in names[start : start + self.page_size]
        ]
        headers = {"content-type": "application/json"}
        if start + self.page_size < len(names):
            following = f"https://huggingface.co{request.url.path}?recursive=true&cursor={start + self.page_size}"
            headers["link"] = f'<{following}>; rel="next"'
        return httpx2.Response(200, headers=headers, content=json.dumps(entries).encode())
