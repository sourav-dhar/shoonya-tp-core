"""Looking at a dataset: `inspect` (commit, licence, gated, splits) through the Hub API and the dataset viewer,
and `preview` (the first rows). Only GET requests, all through the egress guard, with the server's read token when it has one.

The viewer serves only the current `main` of a repository and ignores `?revision=` (card P0-2). Every one of its
answers names the commit it was made from (`x-revision`); an answer from another commit than the pinned one, or
without that header, is not used.
"""

import json
import math
import re

from hubio import columns, egress

MIB = 1024**2
# the container has 512 MB, and parsed JSON takes many times its size: the answers and the number of values in them
# are both limited
MAX_JSON_BYTES = 4 * MIB
MAX_ROWS_BYTES = 8 * MIB
MAX_JSON_ELEMENTS = 1_000_000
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
    "not_accessible": "Hugging Face does not serve this dataset without access rights: check the name. A private or "
    "gated dataset needs the server's read token, and that token needs access to it.",
    "no_such_file": "A chosen file is not in this dataset. Check the repository again.",
    "files_too_large": "The chosen files are larger than one import may read. Choose fewer or smaller files.",
    "bad_file": "A chosen file cannot be read as the kind its name says.",
    "parquet_too_large": "A chosen Parquet file has a part too large to read here: a footer over 16 MiB, more than "
    "1,000 columns, or a row group over 64 MiB unpacked. Write it again with smaller row groups.",
    "not_found": "Hugging Face has no such dataset or revision.",
    "rate_limited": "Hugging Face asked to slow down. Try again in a few minutes.",
    "unavailable": "Hugging Face could not answer. Try again later.",
    "viewer_unavailable": "The dataset viewer of Hugging Face cannot show this dataset.",
    "source_changed": "The dataset changed on Hugging Face since it was checked. Check the repository again.",
    "viewer_behind": "The dataset viewer of Hugging Face has not caught up with the latest commit of this dataset. "
    "Try again later.",
    "bad_response": "Hugging Face gave an answer that could not be read.",
    "too_large": "The answer of Hugging Face is too large.",
    "bad_mapping": "A column named in the mapping or in a filter is not in this dataset. Preview the dataset again.",
    "storage": "The storage for imports is full. Try again later.",
    "cancelled": "The job was cancelled.",
    "network": "Hugging Face could not be reached. Try again later.",
    "timeout": "The job took too long and was stopped.",
    "internal": "The job failed unexpectedly.",
}
#: the revisions the viewer serves: it has no other than the current main
MAIN = (None, "main", "refs/heads/main")


class Failure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.message = MESSAGES[code]


def _get(http, base, path, query, max_bytes):
    # tasks.py hangs the cancel flag of the job here: it is looked at before every call
    check = getattr(http, "check", None)
    if check:
        check()
    with egress.hub_errors():
        response = http.get(base, path, query, max_bytes=max_bytes)
    if response.status == 429:
        raise Failure("rate_limited")
    return response


def _body(response):
    content = response.content
    # counts commas and brackets inside strings too: far below the limit for any dataset seen
    if content.count(b",") + content.count(b"[") + content.count(b"{") > MAX_JSON_ELEMENTS:
        raise Failure("too_large")
    try:
        body = json.loads(content)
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


def _sizes(body):
    """`(rows that can be read, estimated rows, partial)` of a `/size` answer, the first two by (config, split). Only a
    split the viewer reads in part has an estimate; `partial` is said of the answer as a whole."""
    counts, estimates = {}, {}
    sizes = body.get("size")
    for pair, entry in _listed(sizes.get("splits") if isinstance(sizes, dict) else None):
        for found, key in ((counts, "num_rows"), (estimates, "estimated_num_rows")):
            number = entry.get(key)
            if type(number) is int and number >= 0:
                found[pair] = number
    return counts, estimates, body.get("partial") is True


def _partly_read(pair, estimates, partial):
    """Whether only a part of this split can be read. `partial` counts for it when no split has an estimate to say which
    ones are cut."""
    return pair in estimates or (partial and not estimates)


def _splits(http, repo_id, sha, closed, main):
    """The configs and splits the viewer can read at commit `sha`, with their row counts; none if it cannot.

    "Cannot" is stored with the job, so it is only reported when it will stay so: the viewer has nothing for this
    dataset, says it cannot read its rows (`/is-valid`), refuses a `closed` one (gated or private) or was asked about
    a revision that is not `main`. A viewer that is behind `main`, or refuses an open dataset, fails the job: it can
    be tried again.
    """

    def read(endpoint):
        try:
            return _viewer(http, endpoint, [("dataset", repo_id)], sha, MAX_JSON_BYTES)
        except Failure as failure:
            if failure.code == "viewer_unavailable" or (failure.code == "not_accessible" and closed):
                return None
            if failure.code == "source_changed":
                if not main:
                    return None
                raise Failure("viewer_behind") from None
            raise

    listed = read("splits")
    if listed is None:
        return []
    names = [pair for pair, _ in _listed(listed.get("splits"))][:MAX_SPLITS]
    if not names:
        return []
    size = read("size")
    # /splits also names the splits of datasets of which /rows cannot read a row: `viewer` false, whatever `preview`
    # (that of /first-rows) says. Their files are the only way in, and they are listed only when there are no splits
    works = read("is-valid")
    if works is not None and works.get("viewer") is False:
        return []
    counts, estimates, partial = ({}, {}, False) if size is None else _sizes(size)
    splits = []
    for pair in names:
        split = {"config": pair[0], "split": pair[1], "num_rows": counts.get(pair)}
        # `num_rows` is what can be read. The viewer converts only the start of a large split and estimates the rest
        if _partly_read(pair, estimates, partial):
            split["partial"] = True
            if pair in estimates:
                split["estimated_num_rows"] = estimates[pair]
        splits.append(split)
    return splits


def _info(http, repo_id, revision, expand):
    """The Hub API's information about a dataset repository, and its commit."""
    path = ["api", "datasets", *repo_id.split("/")]
    if revision:
        path += ["revision", revision]
    response = _get(http, egress.HUB, path, [("expand", name) for name in expand], MAX_JSON_BYTES)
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
    return info, sha


def public_source(http, repo_id):
    """`(private, gated, licence)` of a dataset repository as it is now."""
    info, _ = _info(http, repo_id, None, ("sha", "private", "gated", "cardData"))
    return info.get("private"), info.get("gated"), _license(info.get("cardData"))


def current_sha(http, repo_id):
    """The commit of the repository's `main`, the only one the viewer serves."""
    return _info(http, repo_id, None, ("sha",))[1]


def inspect(http, spec):
    """The `inspect` object of hub-contract.json."""
    expand = ("sha", "private", "gated", "cardData")
    info, sha = _info(http, spec["repo_id"], spec.get("revision"), expand)
    private, gated = bool(info.get("private")), bool(info.get("gated"))  # gated: false, "auto" or "manual"
    splits = _splits(http, spec["repo_id"], sha, private or gated, spec.get("revision") in MAIN)
    return {
        "revision_sha": sha,
        "private": private,
        "gated": gated,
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
    code = "bad_response"
    try:
        planned = columns.plan(body["features"])
        rows = []
        for entry in body["rows"][:PREVIEW_ROWS]:
            # cut row by row: only one row is ever held at its full size
            flat = columns.flatten(planned, entry["row"])
            rows.append({name: _cell(value) for name, value in flat.items()})
        return {"columns": [{"name": column.name, "type": column.type} for column in planned], "rows": rows}
    except columns.RowTooLarge:
        code = "too_large"
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        pass
    raise Failure(code)
