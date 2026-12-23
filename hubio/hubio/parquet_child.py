"""Reads one Parquet file for `hubio.parquet`, in a process of its own: a stranger's file is parsed and unpacked here
and nowhere else, under a hard memory limit, so that what it does to the reader ends with the reader.

Run with `python -I` and nothing of the environment of hub-io (no token, no broker address): it imports only the
standard library and pyarrow. It does not open a file or a connection of its own; the bytes come from the parent.

On stdin the parent writes a line of JSON to begin with, `{"size", "needed", "limits"}`; then the bytes of every range
that is asked for; and, after `opened`, lines `{"ranges": [[first row, row after the last], ...]}`, each sorted, one
after `done` of the one before.

On stdout, a line of JSON a message:

* `{"read": [first byte, bytes]}`
* `{"opened": {"groups": [rows of each row group], "features": {column: feature}}}` (the features `datasets` wrote into
  the file, if any)
* `{"row": [row number, {column: value} or null]}`, every row of the ranges in turn; null: it cannot be passed on
* `{"error": code}` or `{"done": true}`
"""

import json
import os
import resource
import sys
from bisect import bisect_right
from itertools import accumulate

#: said without making anything, when there is no memory left
TOO_LARGE = b'{"error": "parquet_too_large"}\n'
#: of the metadata `datasets` writes
MAX_FEATURES_BYTES = 1024**2


class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def write(data):
    view = memoryview(data)
    while view:
        view = view[os.write(1, view) :]


def say(message):
    write(json.dumps(message).encode() + b"\n")


class Remote:
    """The file as pyarrow reads it: every read is a range the parent downloads."""

    closed = False

    def __init__(self, size, most):
        self.size, self.most, self.at = size, most, 0
        #: why a read was refused: pyarrow may pass the exception on under another type
        self.refused = None

    def read(self, count=-1):
        left = max(self.size - self.at, 0)
        count = left if count is None or count < 0 else min(count, left)
        if not count:
            return b""
        if count > self.most:
            self.refused = "parquet_too_large"
            raise Refused(self.refused)
        say({"read": [self.at, count]})
        data = sys.stdin.buffer.read(count)
        if len(data) != count:
            os._exit(0)  # the parent is gone
        self.at += count
        return data

    def seek(self, offset, whence=0):
        at = offset + (0, self.at, self.size)[whence]
        if at < 0:
            raise ValueError("a place before the start of the file")
        self.at = at
        return at

    def tell(self):
        return self.at

    def readable(self):
        return True

    def seekable(self):
        return True

    def writable(self):
        return False

    def close(self):
        pass


def confine(limits):
    if sys.platform != "linux":  # only a developer's machine
        return
    resource.setrlimit(resource.RLIMIT_DATA, (limits["memory"], limits["memory"]))
    resource.setrlimit(resource.RLIMIT_CPU, (limits["cpu"], limits["cpu"] + 5))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    try:  # if the container runs out of memory, this process is the one to go
        with open("/proc/self/oom_score_adj", "w") as score:
            score.write("1000")
    except OSError:
        pass


def open_file(source, limits):
    """The footer is measured before pyarrow parses it: parsed, it takes many times its size."""
    import pyarrow.parquet as pq

    if source.size < 12:
        raise Refused("bad_file")
    source.seek(source.size - 8)
    tail = source.read(8)
    footer = int.from_bytes(tail[:4], "little")
    # "PARE" is an encrypted footer
    if tail[4:] != b"PAR1" or not 0 < footer <= source.size - 12:
        raise Refused("bad_file")
    if footer > limits["footer"]:
        raise Refused("parquet_too_large")
    source.seek(0)
    file = pq.ParquetFile(
        source,
        pre_buffer=False,
        thrift_string_size_limit=limits["thrift_string"],
        thrift_container_size_limit=limits["thrift_container"],
        schema_depth_limit=limits["depth"],
        arrow_extensions_enabled=False,
    )
    metadata = file.metadata
    if metadata.num_columns > limits["columns"] or metadata.num_row_groups > limits["row_groups"]:
        raise Refused("parquet_too_large")
    return file


def chosen_columns(schema, needed):
    """The columns of the file that hold the wanted ones: a wanted name is a column, or `<column>_<field>` of a
    column that is a struct (as `hubio.files` flattens it)."""
    import pyarrow as pa

    names = schema.names
    known = set(names)
    wanted = []
    for name in needed:
        found = name if name in known else None
        at = name.find("_")
        while found is None and at >= 0:
            outer = name[:at]
            if outer in known and names.count(outer) == 1:
                kind = schema.field(outer).type
                if pa.types.is_struct(kind) and kind.get_field_index(name[at + 1 :]) >= 0:
                    found = outer
            at = name.find("_", at + 1)
        if found is None:
            raise Refused("bad_mapping")
        if names.count(found) != 1:
            raise Refused("bad_file")
        if found not in wanted:
            wanted.append(found)
    return wanted


def features_of(schema, wanted):
    """What `datasets` says about the columns (label names among it)."""
    try:
        raw = (schema.metadata or {}).get(b"huggingface")
        if not raw or len(raw) > MAX_FEATURES_BYTES:
            return {}
        features = json.loads(raw)["info"]["features"]
        found = {name: features[name] for name in wanted if name in features}
        json.dumps(found)
        return found
    except (ValueError, KeyError, TypeError, RecursionError):
        return {}


def check_group(group, wanted, limits):
    """Refuse a row group whose wanted columns are too large, by what the footer says, before any of it is asked
    for. A footer that says less than is true runs into the memory limit instead."""
    unpacked = stored = values = 0
    missing = set(wanted)
    for number in range(group.num_columns):
        column = group.column(number)
        path = column.path_in_schema
        owners = {name for name in wanted if path == name or path.startswith(name + ".")}
        if not owners:
            continue
        missing -= owners
        sizes = column.total_uncompressed_size, column.total_compressed_size, column.num_values
        if min(sizes) < 0:
            raise Refused("bad_file")
        unpacked, stored, values = unpacked + sizes[0], stored + sizes[1], values + sizes[2]
    if missing:
        raise Refused("bad_file")
    if (
        unpacked > limits["group_bytes"]
        or stored > limits["group_bytes"]
        or max(values, group.num_rows) > limits["group_values"]
    ):
        raise Refused("parquet_too_large")


_BAD = object()


def values_of(column):
    try:
        return column.to_pylist()
    except (ValueError, OverflowError):  # text that is not UTF-8, a date Python cannot hold
        found = []
        for value in column:
            try:
                found.append(value.as_py())
            except (ValueError, OverflowError):
                found.append(_BAD)
        return found


def plain(value):
    """What JSON has no type for: bytes that are text become text, dates and decimals are written out."""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if type(value).__module__ in ("datetime", "decimal", "pandas._libs.tslibs.timestamps"):
        return str(value)
    raise TypeError("a value that cannot be passed on")


def emit(batch, first, wanted, limits):
    columns = [values_of(batch.column(batch.schema.get_field_index(name))) for name in wanted]
    for number, values in enumerate(zip(*columns), first):
        line = None
        if not any(value is _BAD for value in values):
            try:
                line = json.dumps(
                    {"row": [number, dict(zip(wanted, values))]}, ensure_ascii=False, default=plain
                ).encode("utf-8")
            except (ValueError, TypeError, OverflowError, RecursionError):
                line = None
        if (
            line is None
            or len(line) > limits["row_bytes"]
            # parsed, a value takes many times its place in the line: the parent has little room
            or line.count(b",") + line.count(b"[") + line.count(b"{") > limits["row_values"]
        ):
            say({"row": [number, None]})
        else:
            write(line + b"\n")


def read(file, wanted, starts, ranges, limits):
    """The rows of `ranges`, one row group at a time; groups without one are not asked for. `starts`: the first row
    of every group, and the number of rows."""
    metadata = file.metadata
    at = 0
    # from the group of the first wanted row on
    for number in range(bisect_right(starts, ranges[0][0]) - 1 if ranges else 0, metadata.num_row_groups):
        if at >= len(ranges):
            return
        group = metadata.row_group(number)
        start, stop = starts[number], starts[number + 1]
        pieces, scan = [], at
        while scan < len(ranges) and ranges[scan][0] < stop:
            low, high = max(ranges[scan][0], start), min(ranges[scan][1], stop)
            if low < high:
                pieces.append((low, high))
            if ranges[scan][1] > stop:
                break
            scan += 1
        at = scan
        if pieces:
            check_group(group, wanted, limits)
            offset, first = start, 0
            batches = file.iter_batches(
                batch_size=limits["batch"], row_groups=[number], columns=wanted, use_threads=False
            )
            for batch in batches:
                # both are in order: the pieces before this batch are not looked at again
                while first < len(pieces) and pieces[first][1] <= offset:
                    first += 1
                piece = first
                while piece < len(pieces) and pieces[piece][0] < offset + batch.num_rows:
                    low, high = max(pieces[piece][0], offset), min(pieces[piece][1], offset + batch.num_rows)
                    if low < high:
                        emit(batch.slice(low - offset, high - low), low, wanted, limits)
                    piece += 1
                offset += batch.num_rows
                if offset >= pieces[-1][1]:
                    break
            if offset < pieces[-1][1]:
                raise Refused("bad_file")  # fewer rows than the footer says


def run(source, needed, limits):
    file = open_file(source, limits)
    wanted = chosen_columns(file.schema_arrow, needed)
    counts = [file.metadata.row_group(number).num_rows for number in range(file.metadata.num_row_groups)]
    if any(count < 0 for count in counts):
        raise Refused("bad_file")
    say({"opened": {"groups": counts, "features": features_of(file.schema_arrow, wanted)}})
    starts = list(accumulate(counts, initial=0))
    for command in iter(sys.stdin.buffer.readline, b""):
        read(file, wanted, starts, json.loads(command)["ranges"], limits)
        say({"done": True})


def main():
    init = json.loads(sys.stdin.buffer.readline())
    limits = init["limits"]
    confine(limits)
    source = Remote(init["size"], limits["range_bytes"])
    try:
        run(source, init["needed"], limits)
    except MemoryError:  # pyarrow's ArrowMemoryError is one
        write(TOO_LARGE)
    except Exception as error:
        code = getattr(error, "code", None) if isinstance(error, Refused) else source.refused
        if code is None:
            text = str(error)[:2000]
            over = ("size limit", "Out of memory", "malloc of size", "Capacity error", "bad_alloc")
            code = "parquet_too_large" if any(word in text for word in over) else "bad_file"
        say({"error": code})


if __name__ == "__main__":
    main()
