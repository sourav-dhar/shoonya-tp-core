"""The data files of a dataset repository (cards P4-4a and P4-4b), for datasets the dataset viewer cannot show: private
ones of free accounts, and those without a viewer.

* `listing` names the files of the pinned commit that can be read; `inspect` returns it when the viewer has nothing.
* `FileFetch` reads the chosen files from their start, one after the other (mode `head`), and writes the chunk files of
  `hubio.fetch`. A chunk line says the file (its number in the job's list) and the row in it.
* Parquet files are read by byte ranges (`hubio.parquet`), so only those count against the budget. Their rows can be
  reached by number: when every chosen file is Parquet, the modes `spread` and `random` of `hubio.sampling` work too,
  over the rows of all of them one after the other. With a filter, a row group gives a share of the row cap, taken by
  chance from its rows that pass (`FileFetch._sample_filtered`).

Sizes are checked before anything is downloaded, bodies are read as a stream, a `.gz` file may only grow so far, and
nothing of a file is executed or unpickled. The files are a stranger's.

A row is: a line of `.jsonl` (an object), an element of the array of a `.json` file, a record of `.csv` or `.tsv` after
its header, a row of `.parquet`. A `.tsv` has no quoting: every character of it is text.
"""

import codecs
import csv
import hashlib
import heapq
import json
import math
import re
import zlib
from bisect import bisect_right
from collections import Counter
from functools import partial
from itertools import accumulate
from urllib.parse import unquote

from hubio import columns, contract, egress, fetch, parquet, sampling, viewer

MIB = 1024**2
#: the bytes one import may download: text files as they are stored, the ranges of Parquet files that are read
MAX_DOWNLOAD_BYTES = 512 * MIB
#: row groups of one Parquet file a sample reads before it turns to the next file
GROUPS_A_TURN = 8
#: a filtered sample spreads its row cap over this many row groups (all of them, when there are fewer)
SPREAD_GROUPS = 20
#: of the rows of one row group a filtered sample holds back while it reads the group, as chunk lines
HELD_BYTES = 16 * MIB
#: of the Parquet footers kept in memory, so that they are not downloaded again
FOOTER_CACHE_BYTES = 32 * MIB
#: and what the `.gz` ones among them may unpack to
MAX_PLAIN_BYTES = 1024 * MIB
#: one row: a line, a CSV record or an element of a JSON array
MAX_LINE_BYTES = 1 * MIB
#: of a `.json` file, as it is read (unpacked)
MAX_JSON_FILE_BYTES = 50 * MIB
#: of a CSV or TSV header: naming repeated columns takes time that grows with the square of their number
MAX_TABLE_COLUMNS = 1000
#: of one `.gz` file: each member costs a copy of what follows it
MAX_GZIP_MEMBERS = 100_000
#: the listing: pages of 1,000 entries, and the files kept of them (hub-contract.json)
MAX_TREE_PAGES = 10
MAX_LISTED_FILES = 500
MAX_TREE_BYTES = 4 * MIB
#: rows looked at after which a chunk is closed also when it is not full, so that progress is seen
ROWS_LOOKED_PER_CHUNK = 10_000
#: how long to wait for Django to load chunks while the folder of the job is half full
ROOM_WAIT_SECONDS = 2

_PATH_RULES = contract.load()["$defs"]["file_path"]
_PATH = re.compile(_PATH_RULES["pattern"])
_NEXT = re.compile(r'<([^<>]*)>\s*;\s*rel="next"')
_CURSOR = re.compile(r"[?&]cursor=([^&#]+)")

_SPACE = re.compile(r"[ \t\r\n]*")

# a CSV field may be as long as a whole row
csv.field_size_limit(MAX_LINE_BYTES)


def readable(path):
    """Whether this is the path of a file that can be read: the pattern of the contract."""
    if not isinstance(path, str) or len(path) > _PATH_RULES["maxLength"] or not _PATH.search(path):
        return False
    try:
        path.encode("utf-8")
    except UnicodeError:
        return False
    return True


def file_format(path):
    """`(format, gzipped)` of a readable path."""
    name = path.removesuffix(".gz")
    return name.rsplit(".", 1)[1], name != path


def _refuse_status(status):
    if status == 200:
        return
    if status >= 500:
        raise viewer.Failure("unavailable")
    codes = {401: "not_accessible", 403: "not_accessible", 404: "not_found", 429: "rate_limited"}
    raise viewer.Failure(codes.get(status, "bad_response"))


# ---- the listing ----


def _cursor(headers):
    """The cursor of the next page. Only the cursor is taken from the address the Hub gives: the request is built
    here, on the Hub's own host."""
    following = _NEXT.search(headers.get("link", ""))
    found = _CURSOR.search(following.group(1)) if following else None
    return unquote(found.group(1)) if found else None


def _size_of(entry):
    large = entry.get("lfs")
    sizes = [entry.get("size"), large.get("size") if isinstance(large, dict) else None]
    sizes = [size for size in sizes if type(size) is int and size >= 0]
    return max(sizes) if sizes else None


def listing(http, repo_id, sha):
    """`(files, truncated)`: `{path, size}` of the readable files of commit `sha`, in the order of the Hub."""
    path = ["api", "datasets", *repo_id.split("/"), "tree", sha]
    found, cursor = [], None
    for _ in range(MAX_TREE_PAGES):
        query = [("recursive", "true")] + ([("cursor", cursor)] if cursor else [])
        response = viewer._get(http, egress.HUB, path, query, MAX_TREE_BYTES)
        _refuse_status(response.status)
        try:
            entries = json.loads(response.content)
        except (ValueError, RecursionError):
            entries = None
        if not isinstance(entries, list):
            raise viewer.Failure("bad_response")
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "file" or not readable(entry.get("path")):
                continue
            size = _size_of(entry)
            if size is None:
                continue
            if len(found) >= MAX_LISTED_FILES:
                return found, True
            found.append({"path": entry["path"], "size": size})
        cursor = _cursor(response.headers)
        if not cursor:
            return found, False
    return found, True


# ---- rows out of bytes ----


class _TooLong:
    """A line over `MAX_LINE_BYTES`, which is not kept. `quoted`: it held a `"`."""

    def __init__(self, quoted):
        self.quoted = quoted


def _lines(blocks):
    """The lines of a byte stream without their `\\n`; `_TooLong` for one that is too long."""
    held, dropped = bytearray(), None
    for block in blocks:
        start = 0
        while True:
            end = block.find(b"\n", start)
            piece = block[start:] if end < 0 else block[start:end]
            if dropped:
                dropped.quoted = dropped.quoted or b'"' in piece
            else:
                held += piece
                if len(held) > MAX_LINE_BYTES:
                    dropped = _TooLong(b'"' in held)
                    held.clear()
            if end < 0:
                break
            yield dropped or bytes(held)
            held.clear()
            dropped, start = None, end + 1
    if dropped:
        yield dropped
    elif held:
        yield bytes(held)


def _unpacked(blocks, budget):
    """The content of a gzip stream (one member or several). `budget` is a list of one number: the bytes that may still
    be unpacked."""
    step = 64 * 1024
    unpacker, started, members = zlib.decompressobj(wbits=31), False, 0
    for data in blocks:
        while True:
            if not started:
                # zero bytes may pad the end of a member
                data = data.lstrip(b"\0") if members else data
                if not data:
                    break
                if members >= MAX_GZIP_MEMBERS:
                    raise viewer.Failure("bad_file")
                started = True
            try:
                piece = unpacker.decompress(data, step)
            except zlib.error:
                raise viewer.Failure("bad_file") from None
            budget[0] -= len(piece)
            if budget[0] < 0:
                raise viewer.Failure("files_too_large")
            if piece:
                yield piece
            if unpacker.eof:
                data, members = unpacker.unused_data, members + 1
                unpacker, started = zlib.decompressobj(wbits=31), False
                continue
            data = unpacker.unconsumed_tail
            if not data and len(piece) < step:
                break
    if started or not members:
        raise viewer.Failure("bad_file")


def _object(text):
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _jsonl(blocks):
    for number, line in enumerate(_lines(blocks)):
        if isinstance(line, _TooLong):
            yield None
            continue
        if not number and line.startswith(codecs.BOM_UTF8):
            line = line[len(codecs.BOM_UTF8) :]
        if not line.strip():
            continue
        try:
            text = line.decode("utf-8")
        except UnicodeError:
            yield None
            continue
        yield _object(text)


def _characters(blocks):
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    try:
        for block in blocks:
            yield decoder.decode(block)
        yield decoder.decode(b"", True)
    except UnicodeError:
        raise viewer.Failure("bad_file") from None


def _array(blocks):
    """The elements of a top-level JSON array, one at a time; None for one that is not an object. Only the element in
    hand is kept, so a file does not take many times its size in memory. Anything that is not such an array ends the
    file: there is no finding the next element after it."""
    pieces = _characters(blocks)
    decoder = json.JSONDecoder()
    text, at, ended = "", 0, False

    def more():
        """At least as much again as is held: an element is then parsed a few times at most, however small the pieces
        it comes in."""
        nonlocal text, at, ended
        wanted, got, size = max(64 * 1024, len(text) - at), [], 0
        while size < wanted and not ended:
            piece = next(pieces, None)
            if piece is None:
                ended = True
            else:
                got.append(piece)
                size += len(piece)
        text, at = text[at:] + "".join(got), 0

    def peek():
        """The next character that is not white space; "" at the end."""
        nonlocal at
        while True:
            at = _SPACE.match(text, at).end()
            if at < len(text):
                return text[at]
            if ended:
                return ""
            more()

    if peek() != "[":
        raise viewer.Failure("bad_file")
    at += 1
    first = True
    while True:
        character = peek()
        if character == "]" and first:
            break
        first = False
        while True:
            try:
                value, end = decoder.raw_decode(text, at)
                # an element ends where `,` or `]` follows: a number cut in two would else read as a shorter one
                complete = ended or _SPACE.match(text, end).end() < len(text)
            except (ValueError, RecursionError):
                complete = False
            if complete:
                break
            if ended or len(text) - at > MAX_LINE_BYTES:
                raise viewer.Failure("bad_file")
            more()
        if end - at > MAX_LINE_BYTES:
            raise viewer.Failure("bad_file")
        at = end
        yield value if isinstance(value, dict) else None
        character = peek()
        if character == "]":
            break
        if character != ",":
            raise viewer.Failure("bad_file")
        at += 1
    at += 1
    if peek():
        raise viewer.Failure("bad_file")


def _records(blocks, delimiter, quoting):
    """The records of a CSV or TSV file as lists of fields, the header first; None for one that cannot be read."""
    held = {"bytes": 0, "lines": 0, "bad": False}

    def feed():
        for line in _lines(blocks):
            held["lines"] += 1
            if isinstance(line, _TooLong):
                # outside quotes a long line is one row that is left out; else where it ends cannot be told
                if held["lines"] > 1 or (line.quoted and quoting != csv.QUOTE_NONE):
                    raise viewer.Failure("bad_file")
                held["bad"] = True
                yield "\x00\n"  # stands for the row that is left out
                continue
            held["bytes"] += len(line) + 1
            if held["bytes"] > MAX_LINE_BYTES + 1:
                raise viewer.Failure("bad_file")
            try:
                yield line.decode("utf-8") + "\n"
            except UnicodeError:
                held["bad"] = True
                yield line.decode("utf-8", "replace") + "\n"

    reader = csv.reader(feed(), delimiter=delimiter, quoting=quoting, strict=True)
    while True:
        try:
            record = next(reader)
        except StopIteration:
            return
        except csv.Error:
            # a quoted field that ran over several lines took rows with it: they must not be lost without a word
            if held["lines"] > 1:
                raise viewer.Failure("bad_file") from None
            record, held["bad"] = None, True
        bad = held["bad"]
        held.update(bytes=0, lines=0, bad=False)
        if bad:
            yield None
        elif record:  # an empty line is not a row
            yield record


def _table(blocks, delimiter, quoting, needed, check):
    """The rows of a CSV or TSV file as {column: text}."""
    records = _records(blocks, delimiter, quoting)
    header = next(records, None)
    if header is None or len(header) > MAX_TABLE_COLUMNS:
        raise viewer.Failure("bad_file")
    taken, names = set(), []
    for number, name in enumerate(header):
        if not number % 100:
            check()
        names.append(columns._free(columns._clean_name(name.lstrip("\ufeff")), taken))
    if not needed <= taken:
        raise viewer.Failure("bad_mapping")
    for record in records:
        yield dict(zip(names, record)) if record is not None and len(record) == len(names) else None


def _watched(blocks, check):
    for block in blocks:
        check()
        yield block


def _capped(blocks, most):
    for block in blocks:
        most -= len(block)
        if most < 0:
            raise viewer.Failure("files_too_large")
        yield block


def rows(blocks, path, needed, budget, check):
    """The rows of one file as dicts; None for a row that cannot be read. `check` is called for every piece of the
    file's content, also of one that yields no row."""
    kind, gzipped = file_format(path)
    if gzipped:
        blocks = _unpacked(blocks, budget)
    blocks = _watched(blocks, check)
    if kind == "jsonl":
        return _jsonl(blocks)
    if kind == "json":
        return _array(_capped(blocks, MAX_JSON_FILE_BYTES))
    delimiter, quoting = (",", csv.QUOTE_MINIMAL) if kind == "csv" else ("\t", csv.QUOTE_NONE)
    return _table(blocks, delimiter, quoting, needed, check)


# ---- the job ----


def _found(row, names):
    """`{name: value}` of the wanted columns a row has. One level of nested objects is flattened as for the viewer
    (`translation.en` is `translation_en`); a column of the row itself comes first."""
    found = {}
    for name in names:
        if name in row:
            found[name] = row[name]
            continue
        # by the places the name can be cut, not through the keys of the row, of which there can be very many
        at = name.find("_")
        while at >= 0:
            inner, rest = row.get(name[:at]), name[at + 1 :]
            if isinstance(inner, dict) and rest in inner:
                found[name] = inner[rest]
                break
            at = name.find("_", at + 1)
    return found


def _picked(row, names):
    """The wanted columns of a row, what is still nested as JSON text."""
    found = _found(row, names)
    for name, value in found.items():
        if isinstance(value, (dict, list)):
            found[name] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return found


class FileFetch(fetch.Fetch):
    """`hubio.fetch` of files. The position of `progress.json` is (file, rows of it that are done)."""

    #: a mapped column that none of this many rows has is a mistake in the mapping
    ROWS_TO_SEE_COLUMNS = 100

    def __init__(self, http, spec, dirs, send):
        super().__init__(http, spec, dirs, send)
        self.paths = spec["files"]
        self.seen, self.good_rows, self.looked = set(), 0, 0
        self.head = self.options.get("mode", "head") == "head"
        #: what was read to open Parquet files, and the room left for it
        self.footers, self.footer_room = {}, FOOTER_CACHE_BYTES
        self.last_range = None
        self.plain_left = MAX_PLAIN_BYTES
        #: the chunks written when room was last looked for
        self.chunks_seen = 0
        self.file_no, self.table = 0, False

    def _check_source(self):
        """Nothing: the files are read at the pinned commit, wherever `main` is now."""

    def _start(self):
        self.dirs.create(self.key)
        plan = self.dirs.read_state(self.key, "plan")
        progress = self.dirs.read_state(self.key, "progress")
        if plan is None:
            plan = {"sizes": self._sizes()}
            self.dirs.write_state(self.key, "plan", plan)
        if progress is None:
            progress = {"next_call": 0, "next_row": 0, "chunks": 0, "found": 0}
        # a job that was begun before Parquet files could be read has neither
        progress.setdefault("downloaded", 0)
        progress.setdefault("ranges", 0)
        self.plan, self.progress = plan, progress
        self._empty_chunk()

    def _sizes(self):
        """The sizes of the chosen files, all of them within the budget: before anything is downloaded."""
        if not self.head and not all(file_format(path)[0] == "parquet" for path in self.paths):
            raise viewer.Failure("internal")  # Django does not ask for it: a text file has no row numbers
        listed, _ = self._paced(lambda: listing(self.http, self.spec["repo_id"], self.spec["revision_sha"]))
        sizes = {entry["path"]: entry["size"] for entry in listed}
        if not all(path in sizes for path in self.paths):
            raise viewer.Failure("no_such_file")
        chosen = [sizes[path] for path in self.paths]
        if self._text_bytes(chosen) > MAX_DOWNLOAD_BYTES or any(
            size > MAX_JSON_FILE_BYTES and file_format(path) == ("json", False)
            for path, size in zip(self.paths, chosen)
        ):
            raise viewer.Failure("files_too_large")
        return chosen

    def _text_bytes(self, sizes):
        """What the files that are downloaded whole take of the budget."""
        return sum(size for path, size in zip(self.paths, sizes) if file_format(path)[0] != "parquet")

    def _sample(self):
        if not self.head:
            self._sample_planned()
            return
        number, done = self.position
        while number < len(self.paths) and self.progress["found"] < self.cap:
            self.position = (number, done)
            # a dropped connection is tried again: the rows that are done are passed over
            again = self._resumed if file_format(self.paths[number])[0] == "parquet" else self._paced
            again(partial(self._read, number))
            if self.progress["found"] < self.cap:
                number, done = number + 1, 0
                self.position = (number, 0)
        self._check_columns()

    def _resumed(self, read):
        """`_paced(read)`, with its tries counted anew when rows were taken meanwhile: a drop now and then, over
        thousands of ranges, does not add up to the end of the job."""
        while True:
            before = self.position
            try:
                return self._paced(read)
            except (egress.RequestFailed, egress.DeadlineExceeded):
                if self.position == before:
                    raise

    def _check(self):
        check = getattr(self.http, "check", None)
        if check:
            check()
        if fetch.clock() > self.deadline:
            raise fetch._Spent

    def _read(self, number):
        """Take the rows of one file from the position on."""
        self._check()
        self.file_no = number
        path, size = self.paths[number], self.plan["sizes"][number]
        kind = file_format(path)[0]
        self.table = kind in ("csv", "tsv")
        if kind == "parquet":
            with self._parquet(number) as reader:
                for index, row in reader.read([[self.position[1], reader.rows]]):
                    if self._one(index, row, (number, index + 1)):
                        break
            return
        budget = [self.plain_left]
        with self.http.stream(egress.HUB, self._parts(number), size=size) as stream:
            _refuse_status(stream.status)
            for index, row in enumerate(rows(stream.blocks, path, self.needed, budget, self._check)):
                if not index % 500:
                    self._check()
                self._see(row)
                if index < self.position[1]:
                    continue
                if self._one(index, row, (number, index + 1), stream):
                    break
        self.plain_left = budget[0]

    def _parts(self, number):
        repo, path = self.spec["repo_id"], self.paths[number]
        return ["datasets", *repo.split("/"), "resolve", self.spec["revision_sha"], *path.split("/")]

    def _one(self, index, row, position, stream=None):
        """Take one row; True when there are enough. `stream`: the download that stands still meanwhile."""
        if not self.looked % 500:
            self._check()
        self._take(index, row)
        self.position = position
        self.looked += 1
        if self.progress["found"] >= self.cap:
            return True
        self._after_row(stream)
        return False

    def _after_row(self, stream=None):
        """Close the chunk when it is full, and wait for Django when it is behind."""
        if len(self.buffer) >= fetch.MAX_ROWS_PER_CHUNK or self.looked >= ROWS_LOOKED_PER_CHUNK:
            self._flush(self.position)
        # after every chunk, also one that `_take` closed for its size
        if self.progress["chunks"] != self.chunks_seen:
            self.chunks_seen = self.progress["chunks"]
            started = fetch.clock()
            self._wait_for_room()
            if stream:
                stream.allow(fetch.clock() - started)

    # ---- parquet ----

    def _parquet(self, number):
        size = self.plan["sizes"][number]
        return parquet.Reader(size, self.needed, partial(self._range, number), self._check)

    def _range(self, number, first, length, opening):
        """The bytes of one range of a file, within the budget of the job; at its end the job stops with what it
        has. What is read to open a file (its footer) is kept, as far as there is room."""
        self._check()
        key = (number, first, length)
        if key in self.footers:
            yield self.footers[key]
            return
        left = MAX_DOWNLOAD_BYTES - self._text_bytes(self.plan["sizes"]) - self.progress["downloaded"]
        if self.progress["ranges"] >= parquet.MAX_RANGE_REQUESTS or length > left:
            raise fetch._Spent
        if self.last_range is not None:
            pause = self.last_range + parquet.RANGE_PACE_SECONDS - fetch.clock()
            if pause > 0:
                fetch.sleep(pause)
        self.last_range = fetch.clock()
        self.progress["ranges"] += 1
        self.progress["downloaded"] += length
        kept = bytearray() if opening and length <= self.footer_room else None
        size = self.plan["sizes"][number]
        with self.http.stream(egress.HUB, self._parts(number), size=size, part=(first, length)) as stream:
            if stream.status != 206:
                _refuse_status(stream.status)
                raise viewer.Failure("bad_response")  # the whole file instead of the range
            if stream.headers.get("content-range") != f"bytes {first}-{first + length - 1}/{size}":
                raise viewer.Failure("bad_response")
            for block in stream.blocks:
                self._check()
                if kept is not None:
                    kept += block
                started = fetch.clock()
                yield block
                stream.allow(fetch.clock() - started)
        if kept is not None:
            self.footers[key] = bytes(kept)
            self.footer_room -= length

    def _count_rows(self):
        """The row groups of every file, from their footers, and the calls of the sample over all of their rows."""
        groups = []

        def count(number):
            with self._parquet(number) as reader:
                groups.append(reader.groups)

        try:
            for number in range(len(self.paths)):
                self._paced(partial(count, number))
                if sum(map(len, groups)) > parquet.MAX_ROW_GROUPS:
                    raise viewer.Failure("parquet_too_large")
        except fetch._Spent:
            raise viewer.Failure("timeout" if fetch.clock() > self.deadline else "files_too_large") from None
        total = sum(map(sum, groups))
        calls = sampling.plan(self.options, total, parquet.MAX_PLANNED_CALLS) if total else []
        self.plan.update(groups=groups, calls=calls)
        self.dirs.write_state(self.key, "plan", self.plan)

    def _units(self):
        """`(file, ranges)`: the planned rows of one row group, a unit, in the order the units are read. That is the
        order in which the plan, which is random, comes to the groups, a few of one file and then a few of the next."""
        groups = self.plan["groups"]
        files_at = list(accumulate(map(sum, groups), initial=0))
        groups_at = [list(accumulate(counts, initial=0)) for counts in groups]
        units = {}
        for offset, length in self.plan["calls"]:
            end = offset + length
            while offset < end:
                number = bisect_right(files_at, offset) - 1
                first = offset - files_at[number]
                group = bisect_right(groups_at[number], first) - 1
                stop = min(end - files_at[number], groups_at[number][group + 1])
                units.setdefault((number, group), []).append([first, stop])
                offset = files_at[number] + stop
        turns, ranks, ordered = {}, Counter(), []
        for (number, _), ranges in units.items():
            turn = turns.setdefault(number, len(turns))
            ordered.append(((ranks[number] // GROUPS_A_TURN, turn), number, sorted(ranges)))
            ranks[number] += 1
        ordered.sort(key=lambda entry: entry[0])
        return [(number, ranges) for _, number, ranges in ordered]

    def _sample_planned(self):
        """`spread` and `random`. The planned rows are read unit by unit (`_units`), so that a row group is
        downloaded once a job. The position of `progress.json` is (unit, rows of it that are done)."""
        if "calls" not in self.plan:
            self._count_rows()
        units = self._units()
        if self.filters:
            self._sample_filtered(units)
            return
        at = self.position[0]
        while at < len(units) and self.progress["found"] < self.cap:
            end = at + 1
            while end < len(units) and units[end][0] == units[at][0]:
                end += 1
            self._resumed(partial(self._read_units, units, end))
            at = end

    def _read_units(self, units, end):
        """The units of one file from the position on, up to the unit `end`."""
        number = units[self.position[0]][0]
        self.file_no = number
        with self._parquet(number) as reader:
            for at in range(self.position[0], end):
                ranges, done = [], self.position[1]
                for first, stop in units[at][1]:
                    passed = min(done, stop - first)  # done before: not read again
                    first, done = first + passed, done - passed
                    if first < stop:
                        ranges.append([first, stop])
                for index, row in reader.read(ranges):
                    if self._one(index, row, (at, self.position[1] + 1)):
                        return
                self.position = (at + 1, 0)

    # ---- a filtered sample ----

    def _sample_filtered(self, units):
        """The planned rows are far more than the cap, and which of them pass is not known before they are read.
        Taking them as they come would fill the cap with the first that pass of the first groups. So every group gives
        at most a share of the cap, taken by chance (`_priority`) from its rows that pass, after it is read whole.

        A look over the groups that does not reach the cap is followed by another over those that had more to give.
        `progress.json`: `sample` holds the groups of this look (None: all), its share, the groups of the next look and,
        for a group, the highest priority taken from it; the position is (group in this look, rows of it sent)."""
        share = math.ceil(self.cap / max(1, min(len(units), SPREAD_GROUPS)))
        state = self.progress.setdefault("sample", {"units": None, "quota": share, "surplus": [], "marks": {}})
        while self.progress["found"] < self.cap:
            todo = range(len(units)) if state["units"] is None else state["units"]
            at = self.position[0]
            if at >= len(todo):
                more = state["surplus"]
                if not more:
                    return
                quota = math.ceil((self.cap - self.progress["found"]) / len(more))
                state.update(units=more, surplus=[], quota=quota)
                self.position = (0, 0)
                continue
            end = at + 1
            while end < len(todo) and units[todo[end]][0] == units[todo[at]][0]:
                end += 1
            self._resumed(partial(self._read_chosen, units, todo, end))

    def _priority(self, number, index):
        """The place of a row in the order of chance: the same every time for the same seed."""
        name = f"{self.options['seed']} {number} {index}".encode()
        return int.from_bytes(hashlib.blake2b(name, digest_size=8).digest(), "big")

    def _choose(self, reader, number, ranges, mark, take):
        """Read the rows of one group and hold back `take` of those that pass, the first in the order of chance after
        `mark`, and no more than `HELD_BYTES` of them: `(held, rows read, filtered out, errors, whether more pass)`."""
        held, size, ceiling, more = [], 0, None, False  # a heap, the last in the order of chance first
        read = dropped = errors = 0
        for index, row in reader.read(ranges):
            if not read % 500:
                self._check()
            read += 1
            line = self._line(index, row)
            if line is None:
                errors += 1
                continue
            if line is False:
                dropped += 1
                continue
            priority = self._priority(number, index)
            if priority <= mark:
                continue  # taken in an earlier look
            # behind a row that was let go: taking it would leave a hole that a later look passes over
            if ceiling is not None and priority >= ceiling:
                more = True
                continue
            data, _, replaced = line
            heapq.heappush(held, (-priority, index, data, replaced))
            size += len(data)
            while len(held) > take or (size > HELD_BYTES and len(held) > 1):
                worst = heapq.heappop(held)
                size -= len(worst[2])
                ceiling, more = -worst[0], True
        return held, read, dropped, errors, more

    def _read_chosen(self, units, todo, end):
        """The groups of one file of this look, from the position on, up to `todo[end]`."""
        state = self.progress["sample"]
        number = units[todo[self.position[0]]][0]
        self.file_no = number
        with self._parquet(number) as reader:
            while self.position[0] < end and self.progress["found"] < self.cap:
                at, sent = self.position
                unit, first_look = todo[at], state["units"] is None
                take = min(state["quota"], self.cap - self.progress["found"] + sent)
                held, read, dropped, errors, more = self._choose(
                    reader, number, units[unit][1], state["marks"].get(str(unit), -1), take
                )
                for _, _, data, replaced in sorted(held, key=lambda entry: entry[1])[sent:]:
                    self.counts["fetched"] += 1
                    self._append(data, json.loads(data), replaced)
                    if not first_look:
                        self.counts["fetched"] -= 1  # counted when the group was first read
                    self.position = (at, self.position[1] + 1)
                    self._after_row()
                # the group is done: what is noted of it and the position change together
                if first_look:
                    self.counts["fetched"] += read - len(held)
                    self.counts["filtered_out"] += dropped
                    self.counts["errors"] += errors
                    self.looked += read
                if held:
                    state["marks"][str(unit)] = -min(held)[0]
                if more:
                    state["surplus"].append(unit)
                self.position = (at + 1, 0)
                if self.looked >= ROWS_LOOKED_PER_CHUNK:
                    self._after_row()

    def _see(self, row):
        """A table says which columns it has in its header; the rows of the other formats show it."""
        if row is None or self.table or self.good_rows >= self.ROWS_TO_SEE_COLUMNS:
            return
        self.seen.update(_found(row, self.needed))
        self.good_rows += 1
        if self.good_rows == self.ROWS_TO_SEE_COLUMNS:
            self._check_columns()

    def _check_columns(self):
        if self.good_rows and not self.needed <= self.seen:
            self._empty_chunk()  # nothing of a wrong mapping is passed on
            raise viewer.Failure("bad_mapping")

    def _wait_for_room(self):
        """A file is read faster than Django loads it: wait while the folder of the job is half full."""
        while self.dirs.used(self.key) > self.dirs.job_budget // 2:
            self._check()
            fetch.sleep(ROOM_WAIT_SECONDS)

    def _flush(self, position):
        self.looked = 0
        super()._flush(position)

    def _flatten(self, row):
        return _picked(row, self.needed)

    def _kept(self, flat):
        for entry in self.filters:
            value, op, wanted = flat.get(entry["column"]), entry["op"], entry["value"]
            # every cell of a table is text: a filter on numbers reads it as one
            if self.table and isinstance(value, str) and op in ("min", "max", "equals") and type(wanted) is not str:
                try:
                    value = float(value)
                except ValueError:
                    pass
            if not fetch._passes(value, op, wanted):
                return False
        return True

    def _made(self, index, cells):
        return {"file": self.file_no, "row_index": index, "cells": cells}
