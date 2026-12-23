"""`hubio.fetch`: the sampled rows of one split, written as chunk files that Django loads (hubio/README.md).

* The commit is checked first (`source_changed`), and `x-revision` of every viewer answer after that.
* The calls come from `sampling.plan`, stored as `plan.json`; filters are applied to what comes back.
* Calls are paced (`PACE_SECONDS`) and counted (`CALL_BUDGET`). At the budget or at the time limit the job ends
  normally with what it found.
* `progress.json` records, after every chunk, where the next one starts. A job that starts again after a crash goes on
  there and writes the same chunks.
* The cancel flag is looked at before every call.

Rows are a stranger's: a row hub-io cannot pass on (too many values, too large, a line Django would refuse) is left
out and counted, never cut silently.
"""

import json
import logging
import math
import time

from hubio import columns, contract, egress, sampling, viewer
from hubio.app import SOFT_TIME_LIMIT
from hubio.jobs import line as chunk_line

logger = logging.getLogger(__name__)

# the viewer answers 429 after about 30 calls in a burst, and none at one call every 2.5 s (card P0-2)
PACE_SECONDS = 2.5
CALL_BUDGET = 3000
# end normally before the task is stopped: a call that starts just in time may take its whole deadline
TIME_BUDGET_SECONDS = SOFT_TIME_LIMIT - egress.REQUEST_DEADLINE_SECONDS - 600
# 100 rows of long documents; a larger answer is asked for again in halves. The container has 512 MB
MAX_RESPONSE_BYTES = 16 * 1024**2
# waits between tries when the connection fails (429 and 5xx are tried again inside HubHttp)
NETWORK_WAITS = (5, 30, 120)

MAX_ROWS_PER_CHUNK = contract.MAX_ROWS_PER_CHUNK
#: a chunk is closed before it passes this (Django reads at most 64 MiB of one)
CHUNK_BYTES = 16 * 1024**2
#: and after this many calls, so that rows that come slowly are seen
CALLS_PER_CHUNK = 100

# what Django refuses (backend/hub/jobfiles.py and ingest.py)
MAX_LINE_BYTES = 8 * 1024**2
MAX_LINE_VALUES = 200_000
MAX_NUMBER = 10**100
#: one character more than Django keeps of a cell (dataset.document_records), so that it sees that the cell was cut
MAX_CELL_CHARS = 100_000 + 1

#: replaced in tests
sleep = time.sleep
clock = time.monotonic


class _Spent(Exception):
    """The call budget or the time of the job is used up."""


def _clean(value):
    """`(value, replaced characters)` as it may be written into a chunk."""
    if isinstance(value, str):
        cleaned, replaced = viewer.SURROGATE_OR_NUL.subn("�", value)
        return cleaned[:MAX_CELL_CHARS], replaced
    if type(value) is int and abs(value) >= MAX_NUMBER:
        return str(value), 0
    if type(value) is float and not math.isfinite(value):
        return None, 0
    return value, 0


def _passes(value, op, wanted):
    number = type(value) in (int, float)
    if op in ("min", "max"):
        # a whole number can be too large to become a float, which isfinite would try
        if not number or (type(value) is float and not math.isfinite(value)):
            return False
        return value >= wanted if op == "min" else value <= wanted
    if op in ("len_min", "len_max"):
        if not isinstance(value, str):
            return False
        return len(value) >= wanted if op == "len_min" else len(value) <= wanted
    if isinstance(wanted, str):
        return isinstance(value, str) and value == wanted
    return number and value == wanted


class Fetch:
    def __init__(self, http, spec, dirs, send):
        self.http, self.spec, self.dirs, self.send = http, spec, dirs, send
        self.job_id, self.key = spec["job_id"], spec["job_key"]
        options, mapping = spec["options"], spec["mapping"]
        self.cap = int(options["row_cap"])
        self.options = options
        self.filters = options.get("filters", [])
        external = mapping.get("external_id_column")
        #: the columns a chunk line carries
        self.written = list(dict.fromkeys([*mapping["columns"], *([external] if external else [])]))
        self.needed = set(self.written) | {entry["column"] for entry in self.filters}
        self.columns = None
        self.deadline = clock() + TIME_BUDGET_SECONDS
        self.last_call = None

    # ---- calls ----

    def _paced(self, call):
        """`call()`, no sooner than `PACE_SECONDS` after the last one; tried again when the connection fails."""
        for wait in (*NETWORK_WAITS, None):
            if self.last_call is not None:
                pause = self.last_call + PACE_SECONDS - clock()
                if pause > 0:
                    sleep(pause)
            self.last_call = clock()
            try:
                return call()
            except (egress.RequestFailed, egress.DeadlineExceeded):
                if wait is None or clock() + wait > self.deadline:
                    raise
                sleep(wait)

    def _viewer(self, endpoint, query, max_bytes):
        def call():
            return viewer._viewer(self.http, endpoint, query, self.spec["revision_sha"], max_bytes)

        return self._paced(call)

    def _size(self):
        """`(rows that can be read, whether that is only a part of the split)`."""
        query = [("dataset", self.spec["repo_id"]), ("config", self.spec["config"])]
        counts, estimates, partial = viewer._sizes(self._viewer("size", query, viewer.MAX_JSON_BYTES))
        pair = (self.spec["config"], self.spec["split"])
        if pair not in counts:
            raise viewer.Failure("viewer_unavailable")
        return counts[pair], viewer._partly_read(pair, estimates, partial)

    def _page(self, offset, length):
        """The entries of one `/rows` answer."""
        if self.progress["requests"] >= CALL_BUDGET or clock() > self.deadline:
            raise _Spent
        query = [
            ("dataset", self.spec["repo_id"]),
            ("config", self.spec["config"]),
            ("split", self.spec["split"]),
            ("offset", offset),
            ("length", length),
        ]
        self.progress["requests"] += 1
        body = self._viewer("rows", query, MAX_RESPONSE_BYTES)
        entries = body.get("rows")
        # rows that are left out would be missing from the sample without a word
        if not isinstance(entries, list) or len(entries) != length:
            raise viewer.Failure("bad_response")
        if self.columns is None:
            self._plan_columns(body.get("features"))
        for index, entry in enumerate(entries, offset):
            # the row number is how Django knows a row it has saved before
            if not isinstance(entry, dict) or entry.get("row_idx") != index or not isinstance(entry.get("row"), dict):
                raise viewer.Failure("bad_response")
        return entries

    def _rows(self, offset, length):
        """`(row number, row)` of a range, or `(row number, None)` for a row too large to be read even on its own."""
        try:
            entries = self._page(offset, length)
        except egress.ResponseTooLarge:
            entries = None
        except viewer.Failure as failure:
            if failure.code != "too_large":
                raise
            entries = None
        if entries is None:
            if length == 1:
                yield offset, None
                return
            half = length // 2
            yield from self._rows(offset, half)
            yield from self._rows(offset + half, length - half)
            return
        for index, entry in enumerate(entries, offset):
            yield index, entry["row"]

    def _plan_columns(self, features):
        try:
            planned = columns.plan(features)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise viewer.Failure("bad_response") from None
        if not self.needed <= {column.name for column in planned}:
            raise viewer.Failure("bad_mapping")
        # only these are flattened: a large column nobody asked for does not count against a row
        self.columns = [column for column in planned if column.name in self.needed]

    # ---- rows ----

    def _take(self, index, row):
        """Add one row to the open chunk or to its counts."""
        self.counts["fetched"] += 1
        line = self._line(index, row)
        if line is None:
            self.counts["errors"] += 1
        elif line is False:
            self.counts["filtered_out"] += 1
        else:
            self._append(*line)

    def _line(self, index, row):
        """The chunk line of a row as `(line, what it says, replaced characters)`; False when a filter drops the row,
        None when it cannot be passed on."""
        if row is None:
            return None
        try:
            flat = self._flatten(row)
            if not self._kept(flat):
                return False
            cells, replaced = {}, 0
            for name in self.written:
                cells[name], found = _clean(flat.get(name))
                replaced += found
            made = self._made(index, cells)
            data = chunk_line(made).encode("utf-8")
        except (columns.RowTooLarge, TypeError, ValueError, RecursionError):
            return None
        if len(data) > MAX_LINE_BYTES or data.count(b",") + data.count(b"[") + data.count(b"{") > MAX_LINE_VALUES:
            return None
        return data, made, replaced

    def _append(self, data, made, replaced):
        """Put a line into the open chunk; its row is already counted as fetched."""
        if self.buffer and self.buffered + len(data) > CHUNK_BYTES:
            # the row in hand belongs to the next chunk
            self.counts["fetched"] -= 1
            self._flush(self.position)
            self.counts["fetched"] += 1
        self.buffer.append(made)
        self.buffered += len(data)
        self.counts["replaced_characters"] += replaced
        self.progress["found"] += 1

    def _flatten(self, row):
        return columns.flatten(self.columns, row)

    def _kept(self, flat):
        return all(_passes(flat.get(f["column"]), f["op"], f["value"]) for f in self.filters)

    def _made(self, index, cells):
        return {"row_index": index, "cells": cells}

    def _empty_chunk(self):
        self.buffer, self.buffered = [], 0
        self.counts = {"fetched": 0, "filtered_out": 0, "errors": 0, "replaced_characters": 0}

    def _flush(self, position):
        """Close the open chunk: the file, then its message, then the record that the next one starts at `position`
        (a call of the plan and a row inside it). After a crash in between, the same chunk is written again."""
        if self.buffer or self.counts["fetched"]:
            number = self.progress["chunks"]
            self.dirs.write_chunk(self.key, number, self.buffer)
            message = {"rows": len(self.buffer), "fetched": self.counts["fetched"],
                       "filtered_out": self.counts["filtered_out"]}
            message.update({key: self.counts[key] for key in ("errors", "replaced_characters") if self.counts[key]})
            self.send("hub.tasks.ingest_chunk", [self.job_id, number, message])
            self.progress["chunks"] = number + 1
        self.progress["next_call"], self.progress["next_row"] = position
        self.dirs.write_state(self.key, "progress", self.progress)
        # counted from the last chunk on, so that a job that starts again closes its chunks at the same rows
        self.since = position[0]
        self._empty_chunk()

    # ---- the job ----

    def _start(self):
        """The plan and the progress: those the job left behind, or new ones."""
        self.dirs.create(self.key)
        plan = self.dirs.read_state(self.key, "plan")
        progress = self.dirs.read_state(self.key, "progress")
        if plan is None:
            num_rows, partial = self._size()
            plan = {"num_rows": num_rows, "partial": partial,
                    "calls": sampling.plan(self.options, num_rows, CALL_BUDGET)}
            self.dirs.write_state(self.key, "plan", plan)
        if progress is None:
            progress = {"next_call": 0, "next_row": 0, "chunks": 0, "found": 0, "requests": 0}
        self.plan, self.progress = plan, progress
        self._empty_chunk()

    def _sample(self):
        calls = self.plan["calls"]
        number, done = self.position
        self.since = number
        while number < len(calls) and self.progress["found"] < self.cap:
            offset, length = calls[number]
            if done < length:
                for index, row in self._rows(offset + done, length - done):
                    self._take(index, row)
                    self.position = (number, index - offset + 1)
                    if self.progress["found"] >= self.cap:
                        break
                    if len(self.buffer) >= MAX_ROWS_PER_CHUNK:
                        self._flush(self.position)
            number, done = number + 1, 0
            self.position = (number, 0)
            if number - self.since >= CALLS_PER_CHUNK:
                self._flush(self.position)

    def _check_source(self):
        sha = viewer.current_sha(self.http, self.spec["repo_id"])
        if sha != self.spec["revision_sha"]:
            raise viewer.Failure("source_changed")

    def run(self):
        """Fetch, and return the summary of `hub.tasks.fetch_finished`."""
        self._check_source()
        self._start()
        self.position = (self.progress["next_call"], self.progress["next_row"])
        try:
            self._sample()
        except _Spent:
            logger.warning("hub job %s: call budget or time used up", self.job_id)
        except (viewer.Failure, egress.EgressError) as error:
            if getattr(error, "code", None) != "cancelled":
                # what was read is kept: Django has these rows even though the job fails
                self._flush(self.position)
            raise
        self._flush(self.position)
        summary = {"requested": self.cap, "found": self.progress["found"], "chunks": self.progress["chunks"]}
        if self.plan.get("partial"):
            summary["partial"] = True
        return summary
