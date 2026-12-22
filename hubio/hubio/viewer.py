"""Looking at a public dataset: `inspect` (commit, licence, gated, splits) through the Hub API and the dataset viewer,
and `preview` (the first rows). Only GET requests, all through the egress guard. No token yet (card P4-4).

The viewer serves only the current `main` of a repository and ignores `?revision=` (card P0-2). Every one of its
answers names the commit it was made from (`x-revision`); an answer from another commit than the pinned one, or
without that header, is not used.
"""

import json
import math
import re

from hubio import columns, egress

MIB = 1024**2
MAX_JSON_BYTES = 16 * MIB
MAX_ROWS_BYTES = 32 * MIB
PREVIEW_ROWS = 20
PREVIEW_CHARS = 1000
# the limits of hub-contract.json
MAX_SPLITS = 5000
MAX_LICENSE = 100
NAME = re.compile("[^\x00-\x1f\x7f\ud800-\udfff]{1,200}")
SHA = re.compile("[0-9a-f]{40}")
SURROGATE_OR_NUL = re.compile("[\x00\ud800-\udfff]")
# every JSON reader keeps whole numbers exact up to here
MAX_EXACT = 2**53 - 1

#: what a person is told, by code; never the text of an error, which can quote addresses
MESSAGES = {
    "not_accessible": "Hugging Face does not serve this dataset without access rights: check the name. Private and "
    "gated datasets cannot be read yet.",
    "not_found": "Hugging Face has no such dataset or revision.",
    "rate_limited": "Hugging Face asked to slow down. Try again in a few minutes.",
    "unavailable": "Hugging Face could not answer. Try again later.",
    "viewer_unavailable": "The dataset viewer of Hugging Face cannot show this dataset.",
    "source_changed": "The dataset changed on Hugging Face since it was checked. Check the repository again.",
    "bad_response": "Hugging Face gave an answer that could not be read.",
    "too_large": "The answer of Hugging Face is too large.",
    "network": "Hugging Face could not be reached. Try again later.",
    "timeout": "The job took too long and was stopped.",
    "internal": "The job failed unexpectedly.",
}
#: a viewer failure that says nothing about the dataset: try again, rather than report that it cannot be viewed
TEMPORARY = ("rate_limited", "unavailable")


class Failure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.message = MESSAGES[code]


def _get(http, base, path, query, max_bytes):
    with egress.hub_errors():
        response = http.get(base, path, query, max_bytes=max_bytes)
    if response.status == 429:
        raise Failure("rate_limited")
    return response


def _body(response):
    try:
        body = json.loads(response.content)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise Failure("bad_response")
    return body


def _viewer(http, endpoint, query, sha, max_bytes):
    """A viewer answer made from commit `sha`."""
    response = _get(http, egress.VIEWER, [endpoint], query, max_bytes)
    if response.status in (502, 503, 504):
        raise Failure("unavailable")
    if response.status in (401, 403):
        raise Failure("not_accessible")
    if response.status != 200:
        raise Failure("viewer_unavailable")
    if response.headers.get("x-revision") != sha:
        raise Failure("source_changed")
    return _body(response)


def _license(card):
    value = card.get("license") if isinstance(card, dict) else None
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        value = ", ".join(value)
    if not isinstance(value, str) or not value:
        return None
    return SURROGATE_OR_NUL.sub("�", value)[:MAX_LICENSE]


def _listed(entries):
    """The (config, split) pairs of a viewer list whose names can be carried on."""
    if not isinstance(entries, list):
        raise Failure("bad_response")
    for entry in entries:
        if not isinstance(entry, dict):
            raise Failure("bad_response")
        names = (entry.get("config"), entry.get("split"))
        if all(isinstance(name, str) and NAME.fullmatch(name) for name in names):
            yield names, entry


def _splits(http, repo_id, sha):
    """The configs and splits the viewer can read at commit `sha`, with their row counts; none if it cannot."""
    query = [("dataset", repo_id)]
    try:
        listed = _viewer(http, "splits", query, sha, MAX_JSON_BYTES)
    except Failure as failure:
        if failure.code in TEMPORARY or failure.code == "bad_response":
            raise
        return []
    names = [pair for pair, _ in _listed(listed.get("splits"))][:MAX_SPLITS]
    counts = {}
    if names:
        try:
            size = _viewer(http, "size", query, sha, MAX_JSON_BYTES).get("size")
        except Failure as failure:
            if failure.code in TEMPORARY or failure.code == "bad_response":
                raise
            size = {"splits": []}
        for pair, entry in _listed(size.get("splits") if isinstance(size, dict) else None):
            rows = entry.get("num_rows")
            if type(rows) is int and rows >= 0:
                counts[pair] = rows
    return [{"config": config, "split": split, "num_rows": counts.get((config, split))} for config, split in names]


def inspect(http, spec):
    """The `inspect` object of hub-contract.json."""
    path = ["api", "datasets", *spec["repo_id"].split("/")]
    if "revision" in spec:
        path += ["revision", spec["revision"]]
    query = [("expand", name) for name in ("sha", "private", "gated", "cardData")]
    response = _get(http, egress.HUB, path, query, MAX_JSON_BYTES)
    if response.status >= 500:
        raise Failure("unavailable")
    if response.status != 200:
        raise Failure(
            {401: "not_accessible", 403: "not_accessible", 404: "not_found"}.get(response.status, "bad_response")
        )
    info = _body(response)
    sha = info.get("sha")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise Failure("bad_response")
    splits = _splits(http, spec["repo_id"], sha)
    return {
        "revision_sha": sha,
        "private": bool(info.get("private")),
        "gated": bool(info.get("gated")),  # false, "auto" or "manual"
        "license": _license(info.get("cardData")),
        "viewer": bool(splits),
        "splits": splits,
    }


def _cell(value):
    if isinstance(value, str):
        return SURROGATE_OR_NUL.sub("�", value[:PREVIEW_CHARS])
    if type(value) is int and abs(value) > MAX_EXACT:
        return str(value)
    if type(value) is float and not math.isfinite(value):
        return None
    return value


def preview(http, spec):
    """The `preview` object of hub-contract.json: the first rows, cells cut, as `hubio.columns` sees them."""
    query = [
        ("dataset", spec["repo_id"]),
        ("config", spec["config"]),
        ("split", spec["split"]),
        ("offset", 0),
        ("length", PREVIEW_ROWS),
    ]
    body = _viewer(http, "rows", query, spec["revision_sha"], MAX_ROWS_BYTES)
    try:
        planned = columns.plan(body["features"])
        rows = [columns.flatten(planned, entry["row"]) for entry in body["rows"][:PREVIEW_ROWS]]
        return {
            "columns": [{"name": column.name, "type": column.type} for column in planned],
            "rows": [{name: _cell(value) for name, value in row.items()} for row in rows],
        }
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        pass
    raise Failure("bad_response")
