"""Parquet files of a repository, read by byte ranges (card P4-4b).

The file is a stranger's. It is parsed and unpacked in a process of its own (`parquet_child.py`) with a hard memory
limit and none of hub-io's settings; this module starts it, downloads the ranges it asks for, and takes its rows. Only
the footer and the chunks of the wanted columns in the row groups that hold a wanted row are downloaded.

The limits below: a footer and a row group are measured before they are read (card P0-2: real datasets have a footer of
up to 10 MiB and row groups of 3-9 MiB unpacked). What the footer does not tell truly runs into the memory limit of the
reader, which leaves room for the worker in the container's 512 MiB.
"""

import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from hubio import columns, viewer

MIB = 1024**2
MAX_FOOTER_BYTES = 16 * MIB
#: leaf columns of a file
MAX_COLUMNS = 1000
MAX_ROW_GROUPS = 100_000
MAX_SCHEMA_DEPTH = 64
MAX_THRIFT_STRING_BYTES = 16 * MIB
MAX_THRIFT_ITEMS = 200_000
#: the wanted columns of one row group, unpacked and as stored
MAX_ROW_GROUP_BYTES = 64 * MIB
#: and their values, repeated ones included
MAX_ROW_GROUP_VALUES = 8_000_000
#: one download
MAX_RANGE_BYTES = 64 * MIB
#: rows made into Python objects at a time
BATCH_ROWS = 100
#: one row as JSON, and the values in it (commas and brackets): as much as a chunk line may hold
MAX_ROW_BYTES = 8 * MIB
MAX_ROW_VALUES = 200_000
#: the data segment of the reader (RLIMIT_DATA), and its processor time
CHILD_MEMORY_BYTES = 288 * MIB
CHILD_CPU_SECONDS = 1800
#: a reader that says nothing for this long is stuck
CHILD_SILENCE_SECONDS = 120
#: how often the cancel flag is looked at while the reader is silent
POLL_SECONDS = 1.0
#: ranges one job asks for (the Hub allows 3,000 resolves in 5 minutes), and the pause between two
MAX_RANGE_REQUESTS = 3000
RANGE_PACE_SECONDS = 0.2
#: the runs of neighbouring rows a sample of `spread` or `random` is planned in
MAX_PLANNED_CALLS = 20_000

_CHILD = Path(__file__).with_name("parquet_child.py")
_ERRORS = ("bad_file", "bad_mapping", "parquet_too_large")
#: how a reader ends that ran out of memory or processor time: killed, or aborted by the C++ library
_OUT_OF_ROOM = (-signal.SIGKILL, -signal.SIGABRT, -signal.SIGXCPU)


def child_command():
    return [sys.executable, "-I", str(_CHILD)]


def child_env():
    """Nothing of hub-io's own environment: no token, no broker address."""
    return {"ARROW_DEFAULT_MEMORY_POOL": "system", "MALLOC_ARENA_MAX": "2", "OMP_NUM_THREADS": "1"}


def _limits():
    return {
        "memory": CHILD_MEMORY_BYTES,
        "cpu": CHILD_CPU_SECONDS,
        "footer": MAX_FOOTER_BYTES,
        "columns": MAX_COLUMNS,
        "row_groups": MAX_ROW_GROUPS,
        "depth": MAX_SCHEMA_DEPTH,
        "thrift_string": MAX_THRIFT_STRING_BYTES,
        "thrift_container": MAX_THRIFT_ITEMS,
        "group_bytes": MAX_ROW_GROUP_BYTES,
        "group_values": MAX_ROW_GROUP_VALUES,
        "range_bytes": MAX_RANGE_BYTES,
        "batch": BATCH_ROWS,
        "row_bytes": MAX_ROW_BYTES,
        "row_values": MAX_ROW_VALUES,
    }


def _bad():
    return viewer.Failure("bad_file")


def _whole(value):
    return type(value) is int and value >= 0


def _shapes(features):
    """The shapes of the columns `datasets` described, to turn label numbers into names as for the viewer."""
    found = {}
    if isinstance(features, dict):
        for name, feature in features.items():
            try:
                found[name] = columns._shape(feature)
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                pass
    return found


class Reader:
    """One file of `size` bytes, as a context manager. `serve(first, length, opening)` yields the bytes of a range;
    `check()` raises when the job is to stop. `needed` are the wanted columns, flattened names included."""

    def __init__(self, size, needed, serve, check):
        self.size, self.needed, self.serve, self.check = size, sorted(needed), serve, check
        self.process, self.held, self.opened = None, bytearray(), False
        #: the rows of the file and of each of its row groups
        self.rows, self.groups, self.shapes = 0, [], {}

    def __enter__(self):
        self.process = subprocess.Popen(
            child_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_env()
        )
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            self._line({"size": self.size, "needed": self.needed, "limits": _limits()})
            opened = self._next().get("opened")
            groups = opened.get("groups") if isinstance(opened, dict) else None
            if not isinstance(groups, list) or len(groups) > MAX_ROW_GROUPS or not all(map(_whole, groups)):
                raise _bad()
            self.opened, self.groups, self.rows = True, groups, sum(groups)
            self.shapes = _shapes(opened.get("features"))
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *error):
        self.close()

    def close(self):
        if self.process:
            self.process.kill()
            self.process.wait()
            for pipe in (self.process.stdin, self.process.stdout):
                pipe.close()
            self.process = None

    def read(self, ranges):
        """`(row number, row)` of the rows of `ranges` ([first, after the last], sorted), in turn; None for a row
        that cannot be passed on. May be called again once it has ended."""
        self._line({"ranges": ranges})
        # the numbers that must come, so that a row is never taken for another
        expected = (number for first, stop in ranges for number in range(first, min(stop, self.rows)))
        while True:
            message = self._next()
            if message.get("done") is True:
                if next(expected, None) is not None:
                    raise _bad()
                return
            entry = message.get("row")
            if not isinstance(entry, list) or len(entry) != 2 or entry[0] != next(expected, None):
                raise _bad()
            number, row = entry
            yield number, self._named(row) if isinstance(row, dict) else None

    def _named(self, row):
        # one budget for the whole row, as for the viewer: a name is repeated for every number that stands for it
        budget = columns._Budget()
        try:
            for name, shape in self.shapes.items():
                if name in row:
                    row[name] = columns._named(row[name], shape, budget)
        except (columns.RowTooLarge, TypeError, ValueError, AttributeError, RecursionError):
            return None
        return row

    # ---- the pipes ----

    def _next(self):
        """The next message of the reader that is not a wish for bytes: those are served here."""
        while True:
            message = self._message()
            if "read" in message:
                self._serve(message["read"])
            elif "error" in message:
                raise viewer.Failure(message["error"] if message["error"] in _ERRORS else "bad_file")
            else:
                return message

    def _serve(self, asked):
        if not (isinstance(asked, list) and len(asked) == 2 and all(map(_whole, asked))):
            raise _bad()
        first, length = asked
        if not 0 < length <= MAX_RANGE_BYTES or first + length > self.size:
            raise _bad()
        for block in self.serve(first, length, not self.opened):
            self._write(block)

    def _quiet(self, since):
        self.check()
        if time.monotonic() - since > CHILD_SILENCE_SECONDS:
            raise _bad()

    def _write(self, data):
        """A reader that has ended is not written to: what it said last, or how it ended, is read next."""
        view, pipe, since = memoryview(data), self.process.stdin.fileno(), time.monotonic()
        while view:
            if not select.select([], [pipe], [], POLL_SECONDS)[1]:
                self._quiet(since)
                continue
            try:
                view = view[os.write(pipe, view) :]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                return
            since = time.monotonic()

    def _line(self, message):
        self._write(json.dumps(message).encode() + b"\n")

    def _message(self):
        pipe, since = self.process.stdout.fileno(), time.monotonic()
        while True:
            end = self.held.find(b"\n")
            if end >= 0:
                line = bytes(self.held[:end])
                del self.held[: end + 1]
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    message = None
                if not isinstance(message, dict):
                    raise _bad()
                return message
            if len(self.held) > MAX_ROW_BYTES + 64 * 1024:
                raise _bad()
            if not select.select([pipe], [], [], POLL_SECONDS)[0]:
                self._quiet(since)
                continue
            data = os.read(pipe, 64 * 1024)
            if not data:
                status = self.process.wait()
                raise viewer.Failure("parquet_too_large" if status in _OUT_OF_ROOM else "bad_file")
            self.held += data
            since = time.monotonic()


