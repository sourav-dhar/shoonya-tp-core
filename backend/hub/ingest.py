"""Loading one chunk of fetched rows into the job's ``DocumentRecord`` dataset (card P4-1b, design spec C.5).

A line is ``{"row_index": n, "cells": {source column: value}}`` (``chunk_row`` of hub-contract.json), in an import of
files with ``"file"``, which of the job's files the row is from; ``row_index`` is then its number in that file. The keys, the
language and the limits come from the job in the database, never from the file. A row is skipped when

* the same row of the same source is in a dataset already (``source_key``, counted in ``already_imported``): a
  repeated chunk saves nothing twice;
* its text is in the dataset already (``dedupe.exact``) or almost is (``dedupe.near``: the SimHashes differ in at most
  ``near_distance`` bits);
* it cannot be a record (counted in ``errors``).
"""

import hashlib
import json
import re

import jsonschema

from dataset import document_records
from dataset.models import DocumentRecord

from . import contract, jobfiles, limits
from .payload import DEFAULT_NEAR_DISTANCE, TEXT_KEY

_DEFS = contract.load()["$defs"]
_ROW = jsonschema.Draft7Validator({"$defs": _DEFS, **_DEFS["chunk_row"]})
#: what clean_cell replaces with U+FFFD
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
MAX_EXTERNAL_ID = 255
#: parsed JSON takes many times its size, so the values of a line are bounded before it is parsed (as hubio/viewer.py
#: does). Commas and brackets inside texts count too: a cell of 100,000 characters has a few thousand
MAX_LINE_VALUES = 200000
#: a row is an object of cells; far below Python's recursion limit. Python 3.7 cannot always come back from the
#: recursion a deeply nested line takes: a finalizer that happens to run down there ends the process
MAX_DEPTH = 100
#: a JSON string (also one that is not closed), once the escapes are taken out of the line, or a bracket. No pattern
#: that repeats a group here: it keeps a state per repetition, over a GB for 8 MiB of escapes
_STRING_OR_BRACKET = re.compile(rb'"[^"]*"?|[\[\]{}]')
_QUOTE, _OPENING = ord('"'), b"[{"
#: reading a number takes time that grows with the square of its length; no real one has this many digits
MAX_DIGITS = 100
MASK = (1 << 64) - 1


class NearIndex:
    """SimHashes looked up by bands: two values at most ``distance`` bits apart agree in at least one of
    ``distance + 1`` bands (there is not a differing bit for every band), so no near duplicate is missed."""

    def __init__(self, distance, values=()):
        self.distance = distance
        edges = [64 * n // (distance + 1) for n in range(distance + 2)]
        self.bands = [(low, (1 << (high - low)) - 1) for low, high in zip(edges, edges[1:])]
        self.tables = [{} for _ in self.bands]
        for value in values:
            self.add(value)

    def add(self, value):
        for table, (shift, mask) in zip(self.tables, self.bands):
            table.setdefault(((value & MASK) >> shift) & mask, []).append(value)

    def has_near(self, value):
        return any(
            document_records.hamming(value, other) <= self.distance
            for table, (shift, mask) in zip(self.tables, self.bands)
            for other in table.get(((value & MASK) >> shift) & mask, ())
        )


def source_key(dataset_id, job, row_index, path=None):
    """The same row of the same source for the same dataset has the same key. ``path`` is that of the file of an import
    of files: whichever other files are chosen with it, its rows keep their keys."""
    if path is None:
        kind, name = "hf:", [dataset_id, job.repo_id, job.revision_sha, job.config, job.split, row_index]
    else:
        kind, name = "hf-file:", [dataset_id, job.repo_id, job.revision_sha, path, row_index]
    return hashlib.sha256((kind + json.dumps(name)).encode("utf-8")).hexdigest()


def _path_of(job, row):
    """``(whether the row fits the job, the path of its file)``. The path comes from the job in the database: hub-io
    only says which of them."""
    files = job.options_json.get("files")
    if not files:
        return "file" not in row, None
    number = row.get("file")
    if type(number) is not int or not 0 <= number < len(files):
        return False, None
    return True, files[number]


def _whole_number(digits):
    if len(digits) > MAX_DIGITS:
        raise ValueError("a number is too long")
    return int(digits)


def _too_deep(line):
    """Whether objects and lists are nested deeper than ``MAX_DEPTH``, or close more often than they open."""
    depth = 0
    # escaped backslashes first: every quote that is then left opens or closes a string
    bare = line.replace(b"\\\\", b"").replace(b'\\"', b"")
    # one match at a time, and only its first byte is looked at: nothing is collected or copied
    for match in _STRING_OR_BRACKET.finditer(bare):
        first = bare[match.start()]
        if first == _QUOTE:
            continue
        depth += 1 if first in _OPENING else -1
        if not 0 <= depth <= MAX_DEPTH:
            return True
    return False


def _parse(line):
    """The row of a line, or None when it is not one."""
    if line is None or line.count(b",") + line.count(b"[") + line.count(b"{") > MAX_LINE_VALUES:
        return None
    if _too_deep(line):
        return None
    try:
        row = json.loads(line.decode("utf-8"), parse_int=_whole_number)
        # not isinstance: true is not a row number
        if _ROW.is_valid(row) and type(row["row_index"]) is int:
            return row
    except (ValueError, RecursionError):
        pass
    return None


def _unstorable(value):
    """How many characters of a cell ``clean_cell`` replaces."""
    if isinstance(value, str):
        return len(_UNSTORABLE.findall(value))
    if isinstance(value, (dict, list)):
        return len(_UNSTORABLE.findall(json.dumps(value, ensure_ascii=False)))
    return 0


def _record(job, dataset, row):
    """``(unsaved record, replaced characters, cells cut)`` for a row, or None when it cannot be a record."""
    mapping, cells = job.mapping_json, row["cells"]
    fits, path = _path_of(job, row)
    if not fits:
        return None
    fields, cleaned = {}, {}
    replaced = cut = 0
    try:
        for column, key in mapping["columns"].items():
            value, flags = document_records.clean_cell(cells.get(column))
            if key == TEXT_KEY and value is not None and not isinstance(value, str):
                value = str(value)
            fields[key] = value
            if flags:
                cleaned[key] = list(flags)
                replaced += _unstorable(cells.get(column))
                cut += "truncated" in flags
        external_id, _ = document_records.clean_cell(cells.get(mapping.get("external_id_column")))
    except RecursionError:
        return None
    text = fields.get(TEXT_KEY)
    if not text or not text.strip() or document_records.fields_problems(fields):
        return None
    where = {"config": job.config, "split": job.split} if path is None else {"file": path}
    source = {
        "kind": "hf",
        "repo_id": job.repo_id,
        "revision_sha": job.revision_sha,
        **where,
        "row_index": row["row_index"],
        "license": job.source_license,
        "job_id": job.pk,
    }
    if cleaned:
        source["cleaned"] = cleaned
    record = DocumentRecord(
        instance_id=dataset,
        language=mapping["language"],
        fields_json=fields,
        external_id="" if external_id is None else str(external_id)[:MAX_EXTERNAL_ID],
        source_key=source_key(dataset.pk, job, row["row_index"], path),
        source_json=source,
    )
    return record, replaced, cut


def load(job, handle):
    """Save the rows of one open chunk and return what happened to them, as counts. The caller holds the lock of the
    job and the transaction: ``job.rows_accepted`` never passes the job's row cap."""
    dataset = job.dataset_instance
    options = job.options_json
    dedupe = options.get("dedupe") or {}
    cap = min(options.get("row_cap", limits.default_rows()), limits.max_rows())
    mine = DocumentRecord.objects.filter(instance_id=dataset)
    near = None
    if dedupe.get("near"):
        # read for every chunk, not kept by the worker: rows of a chunk that was rolled back must not count
        # bounded also when the dataset grew while the job ran: then only the newest records are compared
        newest = mine.exclude(simhash=None).order_by("-pk").values_list("simhash", flat=True)
        near = NearIndex(
            dedupe.get("near_distance", DEFAULT_NEAR_DISTANCE),
            newest[: limits.NEAR_INDEX_MAX_ROWS].iterator(),
        )
    done = dict.fromkeys(
        (
            "lines",
            "accepted",
            "already_imported",
            "duplicates_exact",
            "duplicates_near",
            "cut_long",
            "replaced_characters",
            "errors",
        ),
        0,
    )
    for number, line in enumerate(jobfiles.lines(handle)):
        if number >= contract.MAX_ROWS_PER_CHUNK:
            done["errors"] += 1
            break
        if job.rows_accepted >= cap:
            break
        done["lines"] += 1
        row = _parse(line)
        made = None if row is None else _record(job, dataset, row)
        if made is None:
            done["errors"] += 1
            continue
        record, replaced, cut = made
        if DocumentRecord.objects.filter(source_key=record.source_key).exists():
            done["already_imported"] += 1
            continue
        if dedupe.get("exact", True) and mine.filter(
            content_hash=document_records.content_hash(record.fields_json)
        ).exists():
            done["duplicates_exact"] += 1
            continue
        if near is not None:
            value = document_records.simhash64(record.fields_json[TEXT_KEY])
            if near.has_near(value):
                done["duplicates_near"] += 1
                continue
        record.save(force_insert=True)
        if near is not None:
            near.add(record.simhash)
        job.rows_accepted += 1
        done["accepted"] += 1
        done["replaced_characters"] += replaced
        done["cut_long"] += cut
    return done
